"""The daily inspection: collect, reconcile, propose, post.

One run holds the state lock from start to finish. Everything it learns is
collected deterministically; the model only ever runs inside a proposal
session (session.py), one session per action.
"""
import contextlib
import copy
import dataclasses
import datetime
import logging
import os
import shutil
import tempfile
from typing import Dict, List, Optional, Set, Tuple

from . import checks, guard, jobs, messages, osv, proposals, reconcile, slack
from .cli import EXIT_FAILURE, EXIT_LOCK_TIMEOUT, EXIT_OK
from .github import GhError, GitHub
from .jobs import error_text, write_json
from .messages import Item
from .model import Finding, Project
from .proposal_flow import Outcome, ProposalRunner, issue_number, make_item
from .runner import Deps
from .state import LockTimeout, Record, State, StateStore

logger = logging.getLogger("inspector.daily")

TICK_TAIL_BYTES = 64 * 1024
LOG_FILE = os.path.join("logs", "daily.log")
CRONTAB_TIMEOUT = 30


def log_path(cfg) -> str:
    return jobs.log_path(cfg, LOG_FILE)


def configure_logging(cfg, dry_run: bool) -> None:
    jobs.configure_logging(cfg, dry_run, LOG_FILE)


def _action_key(finding: Finding) -> str:
    return proposals.cve_issue_key(finding.repo) if finding.kind == "cve" else finding.key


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
        self.trees: List[Tuple[str, str]] = []
        self.outcome = Outcome()
        self.posted_items = 0
        self.crontab_text: Optional[str] = None
        # A real run's work directory is made in execute, after the old ones
        # are pruned.
        self.work: Optional[str] = (tempfile.mkdtemp(prefix="inspector-dry-") if dry_run
                                    else None)

    # -- top level ---------------------------------------------------------

    def execute(self) -> int:
        try:
            if not self.dry_run:
                jobs.prune_work(self.cfg, self.now)
                self.work = jobs.make_work_dir(self.cfg, self.now)
            self._run()
        except Exception as exc:  # noqa: BLE001 - reported below, never swallowed
            logger.error("daily run failed at %s: %s", self.stage, error_text(exc),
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
            text = messages.failure(self.stage, error_text(exc), log_path(self.cfg))
            with contextlib.suppress(Exception):
                self.slack.post(self.cfg.slack.channel, text, thread_ts=self.root_ts)
        with contextlib.suppress(Exception):
            self.store.append_run(self._run_record(False, self.stage, error_text(exc)))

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

    def _sync_status(self) -> None:
        statuses = {}
        for ref in sorted({r.issue for r in self.state.findings.values() if r.issue}):
            repo, _, number = ref.rpartition("#")
            try:
                statuses[ref] = self.gh.issue_status(repo, int(number))
            except (GhError, ValueError) as exc:
                logger.warning("cannot read the status of %s: %s", ref, error_text(exc))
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
                                   error_text(exc), exc_info=True)
                    self.failures.append(Item("fetch_failed", project.id, stage=name))
                else:
                    collected.update((project.id, kind) for kind in kinds)
        return observed, collected

    def _ci(self, project: Project) -> List[Finding]:
        return checks.ci_findings(project, self.gh.main_runs(project.repo))

    def _issues(self, project: Project) -> List[Finding]:
        issues = self.gh.open_issues(project.repo)
        prs = self.gh.open_prs(project.repo)
        watched = {"stalled"} | set(checks.ACTIVE_STATE_LABELS)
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
        self.trees.append((project.repo, base))
        archive = os.path.join(base, "source.tar")
        self.gh.tarball(project.repo, archive)
        code_dir = osv.extract_tarball(archive, os.path.join(base, "src"))
        self.code_dirs[project.repo] = code_dir
        report = osv.scan(self.deps.runner, self.cfg.osv_binary, code_dir)
        findings, rest = osv.cve_findings(project, osv.advisories(report))
        if not self.dry_run:
            write_json(os.path.join(self.cfg.state_dir, "osv", project.id + ".json"),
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
                logger.warning("cannot list the marked issues of %s: %s", repo, error_text(exc))
                unreadable.add(repo)
        for project in cfg.projects:
            if project.repo in unreadable:
                out.failed.append(Item("fetch_failed", project.id, stage="proposals"))
        propose = [f for f in plan.propose if f.repo not in unreadable]
        # A finding whose draft failed its review waits; it was posted the day it appeared.
        propose, waiting = proposals.drop_waiting(propose, state, self.now, cfg.timezone)
        if waiting:
            logger.info("waiting after a failed review: %s", guard.mask_tokens(
                ", ".join(dict.fromkeys(_action_key(f) for f in waiting))))
        actions, deferred, held, stuck = proposals.plan_actions(
            propose, state, marked, self._cve_labels(propose, marked),
            state.created_today(self.now, cfg.timezone), cfg.limits.new_proposals_per_day,
            retry_limit=cfg.limits.retry_limit, now=self.now)
        out.deferred_actions = len({_action_key(f) for f in deferred})
        out.held = {f.key for f in held}
        out.stuck = list(dict.fromkeys(_action_key(f) for f in stuck))
        todo = list(actions)
        updating = {(a.repo, a.issue_no) for a in actions if a.kind == "update"}
        found = []
        for project in cfg.projects:
            found.extend(self._rereviews(project.repo, project.id))
        # The pipeline repo takes proposals too (the weekly suggestions); an edit
        # to one is reviewed again like any other.
        pipeline = cfg.pipeline_repo.repo
        if pipeline and pipeline not in {p.repo for p in cfg.projects}:
            found.extend(self._rereviews(pipeline, pipeline))
        after_updates = []
        for action in found:
            if (action.repo, action.issue_no) in updating:
                # An update's review is that issue's review for this run. A
                # close waits for the update; its own read of the issue then
                # leaves alone an issue that the update reviewed.
                if action.kind == "close":
                    after_updates.append(action)
            elif action.kind == "promote":
                self._promote(action)
            elif action.kind == "close":
                self._close_unreviewed(action)
            else:
                todo.append(action)
        runner = ProposalRunner(cfg, self.deps, self.gh, state, self.now, self.work, out,
                                self.code_dirs, self.trees)
        # A project repo's source comes from its OSV stage; any other repo needs a download.
        project_repos = {p.repo for p in cfg.projects}
        for repo in runner.fetch_sources(a.repo for a in todo if a.repo not in project_repos):
            out.failed.append(Item("fetch_failed", repo, stage="source"))
        runner.run(todo)
        for action in after_updates:
            self._close_unreviewed(action)

    def _promote(self, action: proposals.Action) -> None:
        """Make the label swap that an earlier run could not make after a
        passing review, without a session, and report it as a review result.
        Any other outcome is not reported and counts no attempt."""
        n = action.issue_no
        try:
            review = proposals.apply_review(self.gh, action.repo, n, self.cfg.session_app.login)
        except GhError as exc:
            logger.warning("cannot promote %s#%d: %s", action.repo, n, error_text(exc))
            return
        if review == "reviewed":
            # Only the attempts go. A review failure recorded since the review
            # that passed (an update's draft that did not pass) keeps its wait.
            self.state.attempts.pop(action.key, None)
            self.outcome.rereviews.append(("%s#%d" % (action.repo, n), n, review))

    def _close_unreviewed(self, action: proposals.Action) -> None:
        """Close a proposal that has no passing review record as not planned,
        unbind its findings so that they are proposed again through review (a
        weekly suggestion is not, and its comment says so), count one failed
        attempt, then say why in a comment.

        The issue is read again first. One that is closed, in the pipeline, no
        longer labelled `proposal`, or whose latest review marker now passes,
        or that cannot be read, is left alone and nothing is counted. When the
        close fails, the status is read once more: an issue that is closed all
        the same counts as closed; otherwise nothing changes and the next run
        tries again. The comment comes last and a failed one is only logged,
        so it never claims a close that failed, and a closed issue is never
        left bound, where the next run would take it for a decline. A
        duplicate that is not the ledger's issue for its key is closed without
        touching the key's attempts, which belong to the ledger's issue, and
        its comment and Slack line say it is a duplicate."""
        repo, n = action.repo, action.issue_no
        ref = "%s#%d" % (repo, n)
        try:
            if not proposals.still_unreviewed(self.gh, repo, n, self.cfg.session_app.login):
                logger.info("%s changed since it was planned for closing; left alone", ref)
                return
        except GhError as exc:
            logger.warning("cannot read the unreviewed proposal %s again: %s", ref,
                           error_text(exc))
            return
        try:
            self.gh.close_not_planned(repo, n)
        except GhError as exc:
            if not self._closed_all_the_same(repo, n):
                logger.warning("cannot close the unreviewed proposal %s: %s", ref,
                               error_text(exc))
                return
            logger.warning("closing %s reported an error, but it is closed: %s", ref,
                           error_text(exc))
        rec = self.state.findings.get(action.key)
        ledger = rec.issue if rec is not None else None
        counted = not action.duplicate or ledger == ref
        self.state.detach_issue(ref)
        if counted:
            # Restart the count: earlier attempts were the closed issue's own
            # review, and keeping them would leave the key stuck instead of
            # proposed again.
            self.state.attempts.pop(action.key, None)
            proposals.record_failure(self.state, action.key, self.cfg.limits.retry_limit)
            suggestion = action.key.startswith(proposals.SUGGESTION_PREFIX)
            review = "closed-suggestion" if suggestion else "closed"
            comment = proposals.unreviewed_comment(action.key)
        else:
            same_repo = ledger is not None and ledger.startswith(repo + "#")
            review = "closed-duplicate"
            comment = proposals.duplicate_comment(issue_number(ledger) if same_repo else None)
        self.outcome.rereviews.append((ref, n, review))
        try:
            self.gh.comment(repo, n, comment)
        except GhError as exc:
            logger.warning("closed %s but cannot say why in a comment: %s", ref,
                           error_text(exc))

    def _closed_all_the_same(self, repo: str, n: int) -> bool:
        """After a close that reported an error: True when the issue is closed
        as not planned now (the close took effect and only its reply was
        lost). One closed otherwise in the meantime, as completed by the
        owner, was not closed by the inspector: that is logged and False."""
        try:
            st = self.gh.issue_status(repo, n)
        except GhError as exc:
            logger.warning("cannot read %s#%d after its close failed: %s", repo, n,
                           error_text(exc))
            return False
        if st.state == "OPEN":
            return False
        if st.state_reason != "NOT_PLANNED":
            logger.info("%s#%d was closed meanwhile, as %s; left alone", repo, n,
                        st.state_reason)
            return False
        return True

    def _rereviews(self, repo: str, label: str) -> list:
        """Re-review, promote and close actions for `repo`; a failed lookup is
        recorded as a fetch failure under `label`."""
        try:
            return proposals.find_rereviews(
                self.gh, repo, self.cfg.session_app.login, self.state, self.now,
                retry_limit=self.cfg.limits.retry_limit, tz=self.cfg.timezone)
        except GhError as exc:
            logger.warning("%s: cannot look for re-reviews: %s", label, error_text(exc))
            self.outcome.failed.append(Item("fetch_failed", label, stage="rereview"))
            return []

    def _cve_labels(self, propose: List[Finding],
                    marked: Dict[str, Dict[str, int]]) -> Dict[str, List[str]]:
        labels: Dict[str, List[str]] = {}
        for repo in dict.fromkeys(f.repo for f in propose if f.kind == "cve"):
            key = proposals.cve_issue_key(repo)
            rec = self.state.findings.get(key)
            number = issue_number(rec.issue if rec else None) or marked.get(repo, {}).get(key)
            if number is None:
                continue
            try:
                status = self.gh.issue_status(repo, number)
                labels[repo] = list(status.labels) if status.state == "OPEN" else []
            except GhError as exc:
                logger.warning("cannot read %s#%d: %s", repo, number, error_text(exc))
                labels[repo] = []  # unknown: plan_actions holds the repo's findings
        return labels

    # -- messages ----------------------------------------------------------

    def _items(self, shown: List[Finding]) -> List[Item]:
        out, items = self.outcome, []
        for f in shown:
            key = _action_key(f)
            if f.kind == "cve" and f.key in out.held:
                shared = self.state.findings.get(key)
                if shared and issue_number(shared.issue):
                    items.append(Item("cve_held", f.project, f,
                                      issue_no=issue_number(shared.issue)))
                    continue
            # Link only what was folded: the finding's own record holds the
            # issue ref once the proposal covers it.
            own: Optional[Record] = self.state.findings.get(f.key)
            ref, code = (own.issue if own else None), out.states.get(key)
            if code == "unchanged" and not ref:
                # The update did not pass its review: link the issue it was for.
                shared = self.state.findings.get(key)
                ref = shared.issue if shared else None
            item = make_item(f, ref, code, note=out.root_notes.get(key))
            if item is None:
                logger.warning("no message line for %s", guard.mask_tokens(f.key))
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
        notes = [text for _, text in self.outcome.thread_notes]
        for text in [root, overflow] + [line for _, line in threaded] + notes:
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
        for ref, text in self.outcome.thread_notes:
            ts = (self.state.threads.get(ref) if ref else None) or self.root_ts
            if ts:
                self.slack.post(channel, text, thread_ts=ts)
            else:
                logger.warning("no thread for a review note of %s", ref or "a new proposal")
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
