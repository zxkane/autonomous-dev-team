"""The daily inspection: collect, reconcile, propose, post.

One run holds the state lock from start to finish. Everything it learns is
collected deterministically; the model only ever runs inside a proposal
session (session.py), one session per action.
"""
import contextlib
import copy
import dataclasses
import datetime
import json
import logging
import os
import shutil
import tempfile
from typing import Dict, List, Optional, Set, Tuple

from . import checks, messages, osv, proposals, reconcile, session, slack
from .cli import EXIT_FAILURE, EXIT_LOCK_TIMEOUT, EXIT_OK
from .github import GhError, GitHub
from .messages import Item
from .model import Finding, Project
from .runner import Deps
from .state import LockTimeout, Record, State, StateStore

logger = logging.getLogger("inspector.daily")

TICK_TAIL_BYTES = 64 * 1024
WORK_KEEP = datetime.timedelta(days=7)
WORK_STAMP = "%Y%m%dT%H%M%SZ"
LOG_FILE = os.path.join("logs", "daily.log")
CRONTAB_TIMEOUT = 30
ERROR_MAX = 200
SESSION_LABELS = ["proposal"]


def log_path(cfg) -> str:
    return os.path.join(cfg.state_dir, LOG_FILE)


def configure_logging(cfg, dry_run: bool) -> None:
    """Log to stderr and, outside a dry run, to the run log; every handler
    masks registered secrets."""
    root = logging.getLogger("inspector")
    root.setLevel(logging.INFO)
    handlers = [logging.StreamHandler()]
    if not dry_run:
        path = log_path(cfg)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        handlers.append(logging.FileHandler(path, encoding="utf-8"))
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    for handler in handlers:
        handler.setFormatter(fmt)
        handler.addFilter(slack.Redactor())
        root.addHandler(handler)


def _issue_number(ref: Optional[str]) -> Optional[int]:
    _, _, tail = (ref or "").rpartition("#")
    return int(tail) if tail.isdigit() else None


def make_item(finding: Finding, ref: Optional[str], code: Optional[str]) -> Optional[Item]:
    """The Slack item for one finding, or None when it cannot be rendered
    faithfully (R17: no idle item without hours, no link without a number).
    `ref` is the "owner/repo#N" of its proposal, `code` the R5 state."""
    kind = finding.kind
    if kind == "idle" and finding.hours is None:
        return None
    if kind not in ("ci", "cve"):
        return Item(kind, finding.project, finding)
    number = _issue_number(ref)
    if number is None or code in ("create-retry", "create-stuck", "update-retry", "update-stuck"):
        return Item(kind, finding.project, finding, state=code)
    return Item(kind, finding.project, finding,
                issue_url="https://github.com/%s/issues/%d" % (finding.repo, number),
                issue_no=number, state=code)


def _action_key(finding: Finding) -> str:
    return proposals.cve_issue_key(finding.repo) if finding.kind == "cve" else finding.key


def _inside(path: str, directory: str) -> bool:
    path, directory = os.path.realpath(path), os.path.realpath(directory)
    return path == directory or path.startswith(directory.rstrip(os.sep) + os.sep)


def _write_json(path: str, data) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=os.path.basename(path) + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), 0o600)
            json.dump(data, fh, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _read_tail(path: str) -> Tuple[Optional[str], Optional[datetime.datetime]]:
    """The last TICK_TAIL_BYTES of a log and its modification time (tz-aware),
    or (None, None) when the log does not exist."""
    try:
        with open(path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            fh.seek(max(0, size - TICK_TAIL_BYTES))
            data = fh.read()
            mtime = os.fstat(fh.fileno()).st_mtime
    except FileNotFoundError:
        return None, None
    return (data.decode("utf-8", "replace"),
            datetime.datetime.fromtimestamp(mtime, tz=datetime.timezone.utc))


def _error_text(exc: BaseException) -> str:
    return slack.redact(str(exc) or type(exc).__name__)[:ERROR_MAX]


class _RunWide(Exception):
    """A session failure that every later session would repeat."""


@dataclasses.dataclass
class _Outcome:
    states: Dict[str, str] = dataclasses.field(default_factory=dict)  # action key -> R5 code
    acted: List[Finding] = dataclasses.field(default_factory=list)
    created_refs: List[str] = dataclasses.field(default_factory=list)
    rereviews: List[Tuple[str, int, str]] = dataclasses.field(default_factory=list)
    held: Set[str] = dataclasses.field(default_factory=set)  # finding keys
    deferred_actions: int = 0
    stuck: List[str] = dataclasses.field(default_factory=list)
    failed: List[Item] = dataclasses.field(default_factory=list)
    session_error: Optional[str] = None
    updated: int = 0
    sessions: int = 0


class _Run:
    def __init__(self, cfg, deps: Deps, now: datetime.datetime, dry_run: bool):
        self.cfg, self.deps, self.now, self.dry_run = cfg, deps, now, dry_run
        self.store = StateStore(cfg.state_dir)
        self.gh = GitHub(deps.runner)
        self.slack: Optional[slack.Slack] = None
        self.state: Optional[State] = None
        self.stage = "start"
        self.reconciled = False
        self.root_ts: Optional[str] = None
        self.failures: List[Item] = []
        self.code_dirs: Dict[str, str] = {}
        self.outcome = _Outcome()
        self.posted_items = 0
        self.crontab_text: Optional[str] = None
        stamp = now.astimezone(datetime.timezone.utc).strftime(WORK_STAMP)
        self.work = (tempfile.mkdtemp(prefix="inspector-dry-") if dry_run
                     else os.path.join(cfg.state_dir, "work", stamp))

    # -- top level ---------------------------------------------------------

    def execute(self) -> int:
        try:
            if not self.dry_run:
                self._prune_work()
            os.makedirs(self.work, mode=0o700, exist_ok=True)
            self._run()
        except Exception as exc:  # noqa: BLE001 - reported below, never swallowed
            logger.error("daily run failed at %s: %s", self.stage, _error_text(exc),
                         exc_info=True)
            self._fail(exc)
            if self.dry_run:
                shutil.rmtree(self.work, ignore_errors=True)
            return EXIT_FAILURE
        shutil.rmtree(self.work, ignore_errors=True)
        return EXIT_OK

    def _run(self) -> None:
        cfg = self.cfg
        if not self.dry_run:
            self.stage = "token"
            token = slack.read_token(self.deps.runner, cfg.slack.token_ssm_parameter,
                                     cfg.slack.token_ssm_region)
            self.slack = slack.Slack(token, self.deps.http_post)
        self.stage = "state"
        self.state = self.store.load()
        if self.dry_run:
            self.state = copy.deepcopy(self.state)
        self._sync_status()
        self.stage = "collect"
        observed, collected = self._collect_all()
        self.stage = "reconcile"
        plan = reconcile.reconcile(self.state, observed, collected, self.now, cfg.limits)
        self.reconciled = True
        if self.dry_run:
            self._print(plan)
            return
        self.stage = "proposals"
        self._propose(plan)
        self.stage = "post"
        self._post(plan)
        self.stage = "save"
        self.store.save(self.state)
        self.store.append_run(self._run_record(True))
        self.store.write_last_success(self.deps.clock())

    def _fail(self, exc: BaseException) -> None:
        if self.dry_run:
            return
        if self.state is not None and self.reconciled:
            # Issues may exist already; keep their numbers and the counters.
            # Nothing was marked posted for a failed post, so it is retried.
            with contextlib.suppress(Exception):
                self.store.save(self.state)
        if self.slack is not None:
            text = messages.failure(self.stage, _error_text(exc), log_path(self.cfg))
            with contextlib.suppress(Exception):
                self.slack.post(self.cfg.slack.channel, text, thread_ts=self.root_ts)
        with contextlib.suppress(Exception):
            self.store.append_run(self._run_record(False, self.stage, _error_text(exc)))

    def _run_record(self, ok: bool, stage: Optional[str] = None,
                    error: Optional[str] = None) -> dict:
        out = self.outcome
        record = {
            "job": "daily", "at": self.now.isoformat(), "ok": ok,
            "posted": self.posted_items, "created": len(out.created_refs),
            "updated": out.updated, "sessions": out.sessions, "stuck": out.stuck,
            "fetch_failed": [(i.project, i.stage) for i in self.failures + out.failed],
        }
        if out.session_error:
            record["session_error"] = out.session_error
        if not ok:
            record["stage"], record["error"] = stage, error
        return record

    # -- housekeeping ------------------------------------------------------

    def _prune_work(self) -> None:
        root = os.path.join(self.cfg.state_dir, "work")
        try:
            names = os.listdir(root)
        except FileNotFoundError:
            return
        for name in names:
            try:
                stamp = datetime.datetime.strptime(name, WORK_STAMP).replace(
                    tzinfo=datetime.timezone.utc)
            except ValueError:
                continue
            if self.now - stamp > WORK_KEEP:
                shutil.rmtree(os.path.join(root, name), ignore_errors=True)

    def _sync_status(self) -> None:
        statuses = {}
        for ref in sorted({r.issue for r in self.state.findings.values() if r.issue}):
            repo, _, number = ref.rpartition("#")
            try:
                statuses[ref] = self.gh.issue_status(repo, int(number))
            except (GhError, ValueError) as exc:
                logger.warning("cannot read the status of %s: %s", ref, _error_text(exc))
        reconcile.sync_issue_status(self.state, statuses, self.now)

    # -- collection --------------------------------------------------------

    def _collect_all(self) -> Tuple[List[Finding], Set[Tuple[str, str]]]:
        observed: List[Finding] = []
        collected: Set[Tuple[str, str]] = set()
        for project in self.cfg.projects:
            stages = (("ci", self._ci, ("ci",)),
                      ("issues", self._issues, ("stalled", "idle")),
                      ("dispatcher", self._dispatcher, ("dispatcher",)),
                      ("osv", self._osv, ("cve",)))
            for name, collect, kinds in stages:
                try:
                    observed.extend(collect(project))
                except Exception as exc:  # noqa: BLE001 - one stage must not stop the rest
                    logger.warning("%s: %s collection failed: %s", project.id, name,
                                   _error_text(exc), exc_info=True)
                    self.failures.append(Item("fetch_failed", project.id, stage=name))
                else:
                    collected.update((project.id, kind) for kind in kinds)
        return observed, collected

    def _ci(self, project: Project) -> List[Finding]:
        return checks.ci_findings(project, self.gh.main_runs(project.repo))

    def _issues(self, project: Project) -> List[Finding]:
        issues = self.gh.open_issues(project.repo)
        prs = self.gh.open_prs(project.repo)
        watched = {"stalled"} | set(checks.PIPELINE_LABELS)
        comments = {i["number"]: self.gh.comments(project.repo, i["number"])
                    for i in issues if watched & set(x["name"] for x in i.get("labels", []))}
        return checks.issue_findings(project, issues, prs, comments,
                                     self.cfg.trusted_authors, self.now,
                                     self.cfg.limits.idle_hours)

    def _crontab(self) -> str:
        if self.crontab_text is None:
            res = self.deps.runner.run(["crontab", "-l"], timeout=CRONTAB_TIMEOUT)
            if res.returncode == 0:
                self.crontab_text = res.stdout
            elif "no crontab" in (res.stderr or "").lower():
                self.crontab_text = ""
            else:
                raise OSError("crontab -l failed with rc %d" % res.returncode)
        return self.crontab_text

    def _dispatcher(self, project: Project) -> List[Finding]:
        tail, mtime = _read_tail(project.tick_log)
        return checks.dispatcher_findings(project, self._crontab(), tail, mtime, self.now,
                                          self.cfg.limits.tick_fresh_minutes)

    def _osv(self, project: Project) -> List[Finding]:
        base = os.path.join(self.work, project.id)
        os.makedirs(base, mode=0o700, exist_ok=True)
        archive = os.path.join(base, "source.tar")
        self.gh.tarball(project.repo, archive)
        code_dir = osv.extract_tarball(archive, os.path.join(base, "src"))
        self.code_dirs[project.repo] = code_dir
        report = osv.scan(self.deps.runner, self.cfg.osv_binary, code_dir)
        findings, rest = osv.cve_findings(project, osv.advisories(report))
        if not self.dry_run:
            _write_json(os.path.join(self.cfg.state_dir, "osv", project.id + ".json"),
                        [dict(dataclasses.asdict(a), ids=sorted(a.ids)) for a in rest])
        return findings

    # -- proposals ---------------------------------------------------------

    def _propose(self, plan: reconcile.Plan) -> None:
        cfg, state, out = self.cfg, self.state, self.outcome
        login = cfg.session_app.login
        marked: Dict[str, Dict[str, int]] = {}
        unreadable: Set[str] = set()
        for repo in dict.fromkeys(f.repo for f in plan.propose):
            try:
                marked[repo] = self.gh.marked_issues(repo, login)
            except GhError as exc:
                logger.warning("cannot list the marked issues of %s: %s", repo, _error_text(exc))
                unreadable.add(repo)
        for project in cfg.projects:
            if project.repo in unreadable:
                out.failed.append(Item("fetch_failed", project.id, stage="proposals"))
        propose = [f for f in plan.propose if f.repo not in unreadable]
        actions, deferred, held, stuck = proposals.plan_actions(
            propose, state, marked, self._cve_labels(propose, marked),
            state.created_today(self.now, cfg.timezone), cfg.limits.new_proposals_per_day,
            retry_limit=cfg.limits.retry_limit, now=self.now)
        out.deferred_actions = len({_action_key(f) for f in deferred})
        out.held = {f.key for f in held}
        out.stuck = list(dict.fromkeys(_action_key(f) for f in stuck))
        todo = list(actions)
        updating = {(a.repo, a.issue_no) for a in actions if a.kind == "update"}
        for project in cfg.projects:
            try:
                # An update's review is that issue's review for this run.
                todo.extend(a for a in proposals.find_rereviews(
                    self.gh, project.repo, login, state, self.now,
                    retry_limit=cfg.limits.retry_limit)
                    if (a.repo, a.issue_no) not in updating)
            except GhError as exc:
                logger.warning("%s: cannot look for re-reviews: %s", project.id, _error_text(exc))
                out.failed.append(Item("fetch_failed", project.id, stage="rereview"))
        # Private repos first; before the first public session starts, the
        # private source trees are deleted, so a public session cannot read them.
        public = set(self._public_repos())
        todo.sort(key=lambda a: a.repo in public)  # stable within each group
        purged = False
        for index, action in enumerate(todo):
            try:
                if action.repo in public and not purged:
                    purged = True
                    self._purge_private(public, range(index))
                self._act(action, index)
            except _RunWide as exc:
                out.session_error = str(exc)
                logger.error("proposal sessions stopped: %s", exc)
                break

    def _purge_private(self, public: Set[str], private_indexes) -> None:
        """Delete everything this run made for non-public repos: unpacked
        source, session workdirs and guard configs. Fails closed."""
        paths = [os.path.join(self.work, p.id) for p in self.cfg.projects
                 if p.repo not in public]
        for i in private_indexes:
            paths += [os.path.join(self.work, "session-%d" % i),
                      os.path.join(self.work, "guard-%d.json" % i)]
        try:
            for path in paths:
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                elif os.path.lexists(path):
                    os.unlink(path)
        except OSError as exc:
            logger.error("cannot delete private files before public sessions: %s",
                         _error_text(exc))
            raise _RunWide("cleanup") from None
        left = [p for p in paths if os.path.lexists(p)]
        if left:
            logger.error("private files remain: %d path(s)", len(left))
            raise _RunWide("cleanup")
        for project in self.cfg.projects:
            if project.repo not in public:
                self.code_dirs.pop(project.repo, None)

    def _cve_labels(self, propose: List[Finding],
                    marked: Dict[str, Dict[str, int]]) -> Dict[str, List[str]]:
        labels: Dict[str, List[str]] = {}
        for repo in dict.fromkeys(f.repo for f in propose if f.kind == "cve"):
            key = proposals.cve_issue_key(repo)
            rec = self.state.findings.get(key)
            number = _issue_number(rec.issue if rec else None) or marked.get(repo, {}).get(key)
            if number is None:
                continue
            try:
                status = self.gh.issue_status(repo, number)
                labels[repo] = list(status.labels) if status.state == "OPEN" else []
            except GhError as exc:
                logger.warning("cannot read %s#%d: %s", repo, number, _error_text(exc))
                labels[repo] = []  # unknown: plan_actions holds the repo's findings
        return labels

    def _public_repos(self) -> List[str]:
        cfg = self.cfg
        public = [p.repo for p in cfg.projects if p.public]
        if cfg.pipeline_repo.public and cfg.pipeline_repo.repo:
            public.append(cfg.pipeline_repo.repo)
        return public

    def _guard_config(self, action, workdir: str, path: str) -> List[str]:
        cfg = self.cfg
        write_dirs = [workdir] + list(cfg.extra_write_dirs)
        _write_json(path, {
            "write_dirs": write_dirs, "write_repos": [action.repo], "public_repos": self._public_repos(),
            "deny_patterns": list(cfg.deny_patterns), "allowed_labels": SESSION_LABELS,
            "dry_run": False})
        os.chmod(path, 0o600)
        return write_dirs

    def _act(self, action: proposals.Action, index: int) -> None:
        out, cfg = self.outcome, self.cfg
        code_dir = self.code_dirs.get(action.repo)
        if code_dir is None:
            logger.warning("no source for %s this run; %s %s skipped, no failure counted",
                           action.repo, action.kind, action.key)
            return
        public = action.repo in self._public_repos()
        workdir = os.path.join(self.work, "session-%d" % index)
        os.makedirs(workdir, mode=0o700, exist_ok=True)
        guard_path = os.path.join(self.work, "guard-%d.json" % index)
        dependabot: List[dict] = []
        if action.key.startswith(proposals.CVE_PREFIX):
            try:
                dependabot = self.gh.dependabot_prs(action.repo)
            except GhError as exc:
                logger.warning("cannot list Dependabot PRs of %s: %s", action.repo,
                               _error_text(exc))
        try:
            token = session.mint_token(self.deps.runner, cfg.session_app, action.repo)
            with open(os.path.join(workdir, "input.json"), "w", encoding="utf-8") as fh:
                json.dump(proposals.session_input(action, public=public, dependabot_prs=dependabot,
                                                  code_dir=code_dir), fh, indent=1)
            write_dirs = self._guard_config(action, workdir, guard_path)
            for directory in [workdir, code_dir] + write_dirs:
                if _inside(guard_path, directory):
                    raise ValueError("the guard config must be outside the session's directories")
            prompt = proposals.render_prompt(action, workdir=workdir, code_dir=code_dir,
                                             public=public)
            if action.kind == "update":
                # Last step before the session: a setup failure changes no label.
                try:
                    if not proposals.begin_update(self.gh, action.repo, action.issue_no):
                        logger.info("%s is no longer open for an update; held", action.key)
                        out.held.update(f.key for f in action.findings)
                        return
                except GhError as exc:
                    logger.warning("cannot start the update of %s: %s", action.key,
                                   _error_text(exc))
                    return
            result = session.run_session(
                self.deps.runner, cfg, prompt=prompt, workdir=workdir,
                tools=session.PROPOSAL_TOOLS, gh_token=token, guard_cfg_path=guard_path,
                add_dirs=[code_dir])
        except session.SessionError as exc:
            raise _RunWide(str(exc)) from None
        except ValueError as exc:
            logger.error("session setup refused for %s: %s", action.key, _error_text(exc))
            raise _RunWide("config") from None
        out.sessions += 1
        if not result.ok:
            logger.warning("session for %s %s ended rc!=0 (timed out: %s)", action.kind,
                           action.key, result.timed_out)
        self._after_session(action)

    def _update_verified(self, action: proposals.Action) -> bool:
        """True when every finding of the update has an advisory ID in the
        issue body now; the body decides, not the session's exit code."""
        try:
            body = self.gh.issue_body(action.repo, action.issue_no).lower()
        except GhError as exc:
            logger.warning("cannot read the body of %s#%d: %s", action.repo, action.issue_no,
                           _error_text(exc))
            return False
        return all(any(i.lower() in body for i in f.ids) for f in action.findings)

    def _after_session(self, action: proposals.Action) -> None:
        out, state, cfg = self.outcome, self.state, self.cfg
        limit, login = cfg.limits.retry_limit, cfg.session_app.login
        number = action.issue_no
        if action.kind == "create":
            try:
                number = proposals.verify_created(self.gh, action.repo, action.key, login)
            except GhError as exc:
                logger.warning("cannot verify %s: %s", action.key, _error_text(exc))
                number = None
            out.acted.extend(action.findings)
            if number is None:
                stuck = proposals.record_failure(state, action.key, limit)
                out.states[action.key] = "create-stuck" if stuck else "create-retry"
                return
            ref = "%s#%d" % (action.repo, number)
            proposals.record_created(state, action, ref, self.now, cfg.timezone)
            out.created_refs.append(ref)
        elif action.kind == "update":
            out.acted.extend(action.findings)
            if self._update_verified(action):
                proposals.record_updated(state, action, "%s#%d" % (action.repo, number))
                out.updated += 1
            else:
                # Nothing was folded. Still let apply_review restore the label,
                # but its outcome does not count.
                stuck = proposals.record_failure(state, action.key, limit)
                out.states[action.key] = "update-stuck" if stuck else "update-retry"
                try:
                    proposals.apply_review(self.gh, action.repo, number, login)
                except GhError as exc:
                    logger.warning("cannot restore the label of %s#%d: %s", action.repo,
                                   number, _error_text(exc))
                return
        try:
            review = proposals.apply_review(self.gh, action.repo, number, login)
        except GhError as exc:
            logger.warning("cannot judge the review of %s#%d: %s", action.repo, number,
                           _error_text(exc))
            return
        if review == "reviewed":
            proposals.record_reviewed(state, action.key)
        elif review != "needs-decision":
            review = ("review-stuck" if proposals.record_failure(state, action.key, limit)
                      else "pending")
        if action.kind == "rereview":
            out.rereviews.append(("%s#%d" % (action.repo, number), number, review))
        else:
            out.states[action.key] = review

    # -- messages ----------------------------------------------------------

    def _items(self, shown: List[Finding]) -> List[Item]:
        out, items = self.outcome, []
        for f in shown:
            key = _action_key(f)
            if f.kind == "cve" and f.key in out.held:
                shared = self.state.findings.get(key)
                if shared and _issue_number(shared.issue):
                    items.append(Item("cve_held", f.project, f,
                                      issue_no=_issue_number(shared.issue)))
                    continue
            # Link only what was folded: the finding's own record holds the
            # issue ref once the proposal covers it.
            own: Optional[Record] = self.state.findings.get(f.key)
            item = make_item(f, own.issue if own else None, out.states.get(key))
            if item is None:
                logger.warning("no message line for %s", f.key)
            else:
                items.append(item)
        return items

    def _shown(self, plan: reconcile.Plan) -> List[Finding]:
        shown = list(plan.post)
        have = {f.key for f in shown}
        shown.extend(f for f in self.outcome.acted if f.key not in have)
        return shown

    def _texts(self, plan: reconcile.Plan):
        """(root, overflow, [(thread_ts, line)]) for this run."""
        cfg, out = self.cfg, self.outcome
        items = self._items(self._shown(plan)) + self.failures + out.failed
        note = (messages.cap_note(out.deferred_actions, cfg.limits.new_proposals_per_day)
                if out.deferred_actions else None)
        root, overflow = messages.daily(messages.date_label(self.now, cfg.timezone), items,
                                        note, cfg.limits.root_message_lines)
        self.posted_items = len(items)
        extra, threaded = [], []
        if out.session_error:
            extra.append(messages.sessions_stopped(out.session_error))
        for ref, number, review in out.rereviews:
            line = messages.rereview(number, review)
            ts = self.state.threads.get(ref)
            if ts:
                threaded.append((ts, line))
            else:
                extra.append(line)
        return (*_merge(root, overflow, extra, cfg.limits.root_message_lines), threaded)

    def _print(self, plan: reconcile.Plan) -> None:
        root, overflow, threaded = self._texts(plan)
        for text in [root, overflow] + [line for _, line in threaded]:
            if text:
                print(text)
                print("---")

    def _post(self, plan: reconcile.Plan) -> None:
        root, overflow, threaded = self._texts(plan)
        channel = self.cfg.slack.channel
        if root:
            self.root_ts = self.slack.post(channel, root)
            for ref in self.outcome.created_refs:
                self.state.threads[ref] = self.root_ts
            if overflow:
                self.slack.post(channel, overflow, thread_ts=self.root_ts)
        for ts, line in threaded:
            self.slack.post(channel, line, thread_ts=ts)
        for f in plan.post:
            self.state.mark_posted(f.key)


def _merge(root: Optional[str], overflow: Optional[str], extra: List[str],
           limit: int) -> Tuple[Optional[str], Optional[str]]:
    """Add one-line extras to the root message; lines past the limit go to the
    overflow reply."""
    if not extra:
        return root, overflow
    lines = root.split("\n") if root else []
    room = max(0, limit - len(lines))
    lines.extend(extra[:room])
    rest = extra[room:]
    if rest:
        overflow = "\n".join(([overflow] if overflow else []) + rest)
    return "\n".join(lines), overflow


def run_daily(cfg, deps: Deps, now: datetime.datetime, dry_run: bool) -> int:
    run = _Run(cfg, deps, now, dry_run)
    if dry_run:
        return run.execute()
    try:
        with run.store.lock(cfg.limits.lock_wait_seconds):
            return run.execute()
    except LockTimeout as exc:
        logger.error("another inspector run holds the lock: %s", exc)
        return EXIT_LOCK_TIMEOUT
