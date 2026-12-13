"""The proposal session flow that the daily and the weekly job share.

One action is one model session, and the session only drafts and reviews:
it gets a read-only App token, a guard that allows no GitHub write, and the
commands that run the team review. It leaves the draft, each round's panel
and its own rulings in its work directory. After the session the flow checks
those files (review.verify). Only a draft that passed is written, and the
program writes it: check_post on every text, then, as the App with a write
token minted for this, the issue itself and each round's review comment;
the host's own gh swaps the label. A draft that did not pass writes nothing
to GitHub: the flow records why and leaves a note for the run's Slack thread.

The flow also keeps the order that protects private source (private repos
first, then a purge before the first public session), so the two jobs
cannot drift apart on those rules.
"""
import dataclasses
import datetime
import json
import logging
import os
import re
import shlex
import shutil
import tempfile
import unicodedata
from typing import Dict, List, Optional, Sequence, Set, Tuple

from . import guard, messages, osv, proposals, review, session, slack
from .github import MARKER_RE, GhError, GitHub
from .jobs import error_text, write_json
from .messages import Item
from .model import Finding
from .proposals import issue_number
from .runner import Deps
from .state import State, local_day

logger = logging.getLogger("inspector.proposal_flow")

PROPOSAL_LABELS = ["proposal"]  # the labels of a new proposal
# R5 states that have no proposal to link
NO_LINK_CODES = ("create-retry", "create-stuck", "create-failed", "update-retry",
                 "update-stuck", "deferred", "review-failed")
TEAM_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "team_review.py")
# GitHub gives an issue's lastEditedAt in whole seconds, so a failed review of
# an issue is stamped this much before the clock reading taken just before
# the issue was read: an edit made after the read, in that same second, is
# still newer than the failure (review_waiting).
EDIT_TIME_STEP = datetime.timedelta(seconds=1)


def review_commands(panel_cfg_path: str) -> Tuple[str, str]:
    """The shell commands that run round 1 and round 2 of the team review."""
    one, two = ("python3 -I %s %s %d" % (shlex.quote(TEAM_SCRIPT), shlex.quote(panel_cfg_path), n)
                for n in (1, 2))
    return one, two


def inside(path: str, directory: str) -> bool:
    path, directory = os.path.realpath(path), os.path.realpath(directory)
    return path == directory or path.startswith(directory.rstrip(os.sep) + os.sep)


def make_item(finding: Finding, ref: Optional[str], code: Optional[str],
              note: Optional[str] = None) -> Optional[Item]:
    """The Slack item for one finding, or None when it cannot be rendered
    faithfully (R17: no idle item without hours, no link without a number).
    `ref` is the "owner/repo#N" of its proposal, `code` the R5 state and
    `note` what the line says about a draft that was not filed."""
    kind = finding.kind
    if kind == "idle" and finding.hours is None:
        return None
    if kind not in ("ci", "cve", "suggestion"):
        return Item(kind, finding.project, finding)
    number = issue_number(ref)
    if number is None or code in NO_LINK_CODES:
        return Item(kind, finding.project, finding, state=code, note=note)
    return Item(kind, finding.project, finding,
                issue_url="https://github.com/%s/issues/%d" % (finding.repo, number),
                issue_no=number, state=code, note=note)


class RunWide(Exception):
    """A session failure that every later session would repeat."""


@dataclasses.dataclass
class Outcome:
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
    # action key -> what the root line says about a draft that was not filed
    root_notes: Dict[str, str] = dataclasses.field(default_factory=dict)
    # (issue ref, or None for a new issue; text) per draft that was not written.
    # The text is messages.review_note's, already escaped for Slack: post it as it is.
    thread_notes: List[Tuple[Optional[str], str]] = dataclasses.field(default_factory=list)


def _bounded(name: str) -> str:
    # Only an ASCII letter or digit next to the name blocks a match, so the name
    # is found at the end of a sentence, inside a hyphen compound or a slug, and
    # next to Chinese text (\w would match Chinese characters).
    return r"(?<![A-Za-z0-9])" + re.escape(name) + r"(?![A-Za-z0-9])"


def private_patterns(cfg) -> List[str]:
    """cfg.deny_patterns plus, for every non-public project and a non-public
    pipeline repo, its owner/name, its bounded name and (projects) its bounded
    id. The guard applies them to writes to public repos only."""
    out = list(cfg.deny_patterns)
    named = [(p.repo, p.id) for p in cfg.projects if not p.public]
    pipeline = cfg.pipeline_repo
    if pipeline.repo and not pipeline.public:
        named.append((pipeline.repo, ""))
    for repo, ident in named:
        for pattern in (re.escape(repo), _bounded(repo.split("/")[-1]),
                        _bounded(ident) if ident else ""):
            if pattern and pattern not in out:
                out.append(pattern)
    return out


def key_refusal(key: str, *, repo: str, public: bool, deny_patterns: List[str],
                secrets: Sequence[str] = ()) -> Optional[str]:
    """Why `key` must not go into an issue's key line, or None.

    A key is made from outside data (a CI key holds the workflow's name), and
    the program adds the key line after the draft's texts were checked. So
    the key gets the checks of every posted text (check_post: private details
    in a public repo, tokens, markers; the key, not its line, or the line's
    own marker would be refused), and its line must read back as exactly this
    key: no control character, no "--", "<" or ">" (they could end the HTML
    comment and show the rest as text), and one line, for strip_key, from
    which MARKER_RE reads the whole key."""
    reason = guard.check_post("the key", key, repo=repo, public=public,
                              deny_patterns=deny_patterns, secrets=secrets)
    if reason:
        return reason
    if any(unicodedata.category(ch) == "Cc" for ch in key):
        return "the key contains a control character"
    for part in ("--", "<", ">"):
        if part in key:
            return "the key contains %r" % part
    line = review.key_line(key)
    if line.splitlines() != [line] or MARKER_RE.findall(line) != [key]:
        return "the key does not read back from its key line"
    return None


def _write_snapshot(workdir: str, snapshot: Tuple[str, str]) -> None:
    """Give an update or rereview session the issue as it is now, less its
    key line: the inspector adds that line itself when it writes the issue."""
    draft = os.path.join(workdir, review.DRAFT_DIR)
    os.makedirs(draft, mode=0o700, exist_ok=True)
    title, body = snapshot
    for name, text in ((review.TITLE_FILE, title), (review.BODY_FILE, review.strip_key(body))):
        with open(os.path.join(draft, name), "w", encoding="utf-8") as fh:
            fh.write(text)


def _normal(text: str) -> str:
    """`text` with \\r\\n line endings as \\n and no surrounding whitespace."""
    return text.replace("\r\n", "\n").strip()


# A line that Markdown renders as an "Owner feedback" heading of level 2 to 6:
# up to three spaces before it, any case, a colon, a closing run of # and
# trailing spaces allowed. _HEADING_RE matches any heading line.
_OWNER_FEEDBACK_RE = re.compile(
    r" {0,3}(#{2,6})[ \t]+owner[ \t]+feedback[ \t]*[:：]?(?:[ \t]+#+)?[ \t]*", re.I)
_HEADING_RE = re.compile(r" {0,3}(#{1,6})(?:[ \t]|$)")


def owner_feedback(body: str) -> List[str]:
    """The "Owner feedback" sections of `body`, in order. Each runs from its
    heading to the next heading with as many # or fewer, or to the end, and
    is given with \\r\\n line endings as \\n and no surrounding whitespace."""
    sections: List[str] = []
    current: Optional[List[str]] = None
    level = 0
    for line in body.replace("\r\n", "\n").split("\n"):
        heading = _HEADING_RE.match(line)
        if current is not None and heading and len(heading.group(1)) <= level:
            sections.append("\n".join(current).strip())
            current = None
        if current is None:
            match = _OWNER_FEEDBACK_RE.fullmatch(line)
            if match:
                current, level = [line], len(match.group(1))
            continue
        current.append(line)
    if current is not None:
        sections.append("\n".join(current).strip())
    return sections


def owner_feedback_refusal(kind: str, body: str, issue_body: Optional[str]) -> Optional[str]:
    """Why a draft's `body` must not be written, for its "Owner feedback"
    sections, or None. Only the owner writes such a section, and a rereview
    takes its instructions from it, so a draft never adds, changes or drops
    one: a create's body has none, and an update's or a rereview's has
    exactly those of the issue it was given (`issue_body`, whose key line
    does not count)."""
    sections = owner_feedback(body)
    if kind == "create":
        return "the body has an Owner feedback heading" if sections else None
    if sections != owner_feedback(review.strip_key(issue_body or "")):
        return "the body does not keep the issue's Owner feedback as it was"
    return None


def _same_text(draft: review.Draft, snapshot: Tuple[str, str]) -> bool:
    """True when a rereview's draft is the issue it was given: the same title,
    and the same body once the key line is gone, both stripped."""
    title, body = snapshot
    return (title.strip() == draft.title.strip()
            and review.strip_key(body).strip() == draft.body.strip())


class ProposalRunner:
    """Runs a list of proposal actions in the order that protects private source.

    `code_dirs` maps a repo to its extracted source; `trees` lists (repo, directory) pairs, one per tree made: the
    directory holds an archive and source (what a purge deletes)."""

    def __init__(self, cfg, deps: Deps, gh: GitHub, state: State, now: datetime.datetime,
                 work: str, outcome: Outcome, code_dirs: Dict[str, str],
                 trees: List[Tuple[str, str]]):
        self.cfg, self.deps, self.gh, self.state, self.now = cfg, deps, gh, state, now
        self.work, self.outcome = work, outcome
        self.code_dirs, self.trees = code_dirs, trees

    def public_repos(self) -> List[str]:
        cfg = self.cfg
        public = [p.repo for p in cfg.projects if p.public]
        if cfg.pipeline_repo.public and cfg.pipeline_repo.repo:
            public.append(cfg.pipeline_repo.repo)
        return public

    def fetch_sources(self, repos) -> List[str]:
        """Download and unpack the source of every repo that has none yet. A
        repo whose source cannot be had is left out: its actions are skipped
        and no failure is counted. Returns the repos that could not be had.
        Every directory is new, whichever runner makes it."""
        failed = []
        for repo in dict.fromkeys(repos):
            if repo in self.code_dirs:
                continue
            try:
                parent = os.path.join(self.work, "fetched")
                os.makedirs(parent, mode=0o700, exist_ok=True)
                base = tempfile.mkdtemp(dir=parent)
            except OSError as exc:
                logger.warning("cannot fetch the source of %s: %s", repo, error_text(exc))
                failed.append(repo)
                continue
            self.trees.append((repo, base))  # a purge also removes a partial one
            try:
                archive = os.path.join(base, "source.tar")
                self.gh.tarball(repo, archive)
                self.code_dirs[repo] = osv.extract_tarball(archive, os.path.join(base, "src"))
            except (GhError, osv.OsvError, OSError) as exc:
                logger.warning("cannot fetch the source of %s: %s", repo, error_text(exc))
                failed.append(repo)
        return failed

    def run(self, todo: List[proposals.Action], extra_private=()) -> None:
        """Run the actions, private repos first. Before the first public session
        starts, the private source trees, the earlier sessions' files and every
        path in `extra_private` are deleted, so a public session cannot read them."""
        out = self.outcome
        public = set(self.public_repos())
        todo = sorted(todo, key=lambda a: a.repo in public)  # stable within each group
        purged = False
        for index, action in enumerate(todo):
            try:
                if action.repo in public and not purged:
                    purged = True
                    self._purge_private(public, range(index), extra_private)
                self._act(action, index)
            except RunWide as exc:
                out.session_error = str(exc)
                logger.error("proposal sessions stopped: %s", exc)
                break

    def _purge_private(self, public: Set[str], private_indexes, extra_private=()) -> None:
        """Delete everything this run made for non-public repos: unpacked
        source, session workdirs, guard and panel configs, plus `extra_private`.
        Fails closed."""
        paths = [tree for repo, tree in self.trees if repo not in public]
        paths += list(extra_private)
        for i in private_indexes:
            paths += [os.path.join(self.work, "session-%d" % i),
                      os.path.join(self.work, "guard-%d.json" % i),
                      os.path.join(self.work, "panel-%d.json" % i)]
        try:
            for path in paths:
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                elif os.path.lexists(path):
                    os.unlink(path)
        except OSError as exc:
            logger.error("cannot delete private files before public sessions: %s",
                         error_text(exc))
            raise RunWide("cleanup") from None
        left = [p for p in paths if os.path.lexists(p)]
        if left:
            logger.error("private files remain: %d path(s)", len(left))
            raise RunWide("cleanup")
        for repo in list(self.code_dirs):
            if repo not in public:
                del self.code_dirs[repo]

    def _guard_config(self, workdir: str, path: str) -> List[str]:
        """The session writes files under its directories and nothing on GitHub."""
        cfg = self.cfg
        write_dirs = [workdir] + list(cfg.extra_write_dirs)
        write_json(path, {
            "write_dirs": write_dirs, "write_repos": [],
            "public_repos": self.public_repos(),
            "deny_patterns": private_patterns(cfg), "allowed_labels": [],
            "dry_run": False})
        os.chmod(path, 0o600)
        return write_dirs

    def _snapshot(self, action: proposals.Action) -> Optional[Tuple[str, str]]:
        """The (title, body) of the issue an update or a rereview starts from,
        read with the host's gh. None when no session runs: the update's issue
        is closed or held (its findings are held), the rereview's issue is no
        longer ours (nothing is reported), or GitHub cannot be read (a warning,
        and no failure is counted)."""
        repo, n = action.repo, action.issue_no
        try:
            st = self.gh.issue_status(repo, n)
            if action.kind == "update" and (st.state != "OPEN" or proposals._holds(st.labels)):
                logger.info("%s is no longer open for an update; held", action.key)
                self.outcome.held.update(f.key for f in action.findings)
                return None
            if action.kind == "rereview" and proposals._hands_off(st):
                logger.info("%s#%d is closed or in the pipeline; no re-review", repo, n)
                return None
            return self.gh.issue_text(repo, n)
        except GhError as exc:
            logger.warning("cannot read %s#%d before its %s session; skipped: %s", repo, n,
                           action.kind, error_text(exc))
            return None

    def _act(self, action: proposals.Action, index: int) -> None:
        out, cfg = self.outcome, self.cfg
        code_dir = self.code_dirs.get(action.repo)
        if code_dir is None:
            logger.warning("no source for %s this run; %s %s skipped, no failure counted",
                           action.repo, action.kind, action.key)
            return
        snapshot = None
        read_at = self.now  # a create reads no issue: a failed review keeps the run's time
        if action.kind in ("update", "rereview"):
            # Taken before the read, not at the job's start or the session's
            # end: an edit made while earlier sessions ran is in the snapshot
            # and reviewed now; only one made after the read ends the wait of
            # a failed review.
            read_at = self.deps.clock() - EDIT_TIME_STEP
            snapshot = self._snapshot(action)
            if snapshot is None:
                return
        public = action.repo in self.public_repos()
        refused = key_refusal(action.key, repo=action.repo, public=public,
                              deny_patterns=private_patterns(cfg),
                              secrets=slack.registered_secrets())
        if refused:
            # The key goes into the prompt, input.json and the issue's key
            # line: refuse it before a token, a slot or a session is spent.
            logger.warning("%s %r: %s; no session, nothing written", action.kind, action.key,
                           refused)
            held = self._failed(action, "check", self._fallback_title(action, snapshot))
            if action.kind in ("create", "update") and not held:
                out.acted.extend(action.findings)
            return
        workdir = os.path.join(self.work, "session-%d" % index)
        try:
            # Never one made before this session: verify would take the files
            # in it for this session's review.
            os.mkdir(workdir, 0o700)
        except FileExistsError:
            logger.error("session-%d exists already in the work directory; it is never reused",
                         index)
            raise RunWide("config") from None
        guard_path = os.path.join(self.work, "guard-%d.json" % index)
        panel_path = os.path.join(self.work, "panel-%d.json" % index)
        dependabot: List[dict] = []
        if action.key.startswith(proposals.CVE_PREFIX):
            try:
                dependabot = self.gh.dependabot_prs(action.repo)
            except GhError as exc:
                logger.warning("cannot list Dependabot PRs of %s: %s", action.repo,
                               error_text(exc))
        try:
            token = session.mint_token(self.deps.runner, cfg.session_app, action.repo,
                                       session.SESSION_PERMISSIONS)
            with open(os.path.join(workdir, "input.json"), "w", encoding="utf-8") as fh:
                json.dump(proposals.session_input(action, public=public, dependabot_prs=dependabot,
                                                  code_dir=code_dir), fh, indent=1)
            if snapshot is not None:
                _write_snapshot(workdir, snapshot)
            write_dirs = self._guard_config(workdir, guard_path)
            rc = cfg.review
            review.write_panel_config(panel_path, review.PanelConfig(
                workdir, rc.llm_team, rc.team_config, rc.team, rc.timeout_seconds,
                rc.min_responders, action.repo, action.kind))
            for directory in [workdir, code_dir] + write_dirs:
                if inside(guard_path, directory):
                    raise ValueError("the guard config must be outside the session's directories")
                if inside(panel_path, directory):
                    raise ValueError("the panel config must be outside the session's directories")
            prompt = proposals.render_prompt(action, workdir=workdir, code_dir=code_dir,
                                             public=public,
                                             review_commands=review_commands(panel_path))
            if action.kind == "create":
                # A create session takes one of the day's slots before it
                # starts, so a session that files nothing still counts.
                self.state.add_created(self.now, cfg.timezone)
            result = session.run_session(
                self.deps.runner, cfg, prompt=prompt, workdir=workdir,
                tools=session.PROPOSAL_TOOLS, gh_token=token, guard_cfg_path=guard_path,
                add_dirs=[code_dir])
        except session.SessionError as exc:
            raise RunWide(str(exc)) from None
        except ValueError as exc:
            logger.error("session setup refused for %s: %s", action.key, error_text(exc))
            raise RunWide("config") from None
        out.sessions += 1
        if not result.ok:
            logger.warning("session for %s %s ended rc!=0 (timed out: %s)", action.kind,
                           action.key, result.timed_out)
        self._after_session(action, workdir, token, snapshot, public, read_at)

    # -- after the session -------------------------------------------------

    def _ref(self, action: proposals.Action) -> str:
        return "%s#%d" % (action.repo, action.issue_no)

    def _after_session(self, action: proposals.Action, workdir: str, token: str,
                       snapshot: Optional[Tuple[str, str]], public: bool,
                       read_at: datetime.datetime) -> None:
        """Write a draft that passed its review; for any other verdict write
        nothing and say why. A create's or an update's findings are reported
        whatever happened, unless they are held. `read_at` stamps a failed
        review (see _review_failed)."""
        verdict = review.verify(workdir, min_responders=self.cfg.review.min_responders)
        if verdict.outcome == "pass":
            held = self._write(action, verdict, token, snapshot, public)
        else:
            held = self._not_passed(action, verdict, snapshot, read_at)
        if action.kind in ("create", "update") and not held:
            self.outcome.acted.extend(action.findings)

    def _fallback_title(self, action: proposals.Action,
                        snapshot: Optional[Tuple[str, str]]) -> str:
        """A note's title when the draft's cannot be used: the issue's for an
        update or a rereview, the first finding's for a create."""
        if snapshot is not None:
            return snapshot[0]
        return action.findings[0].title if action.findings else action.key

    def _note(self, action: proposals.Action, title: str, code: str, points=(),
              **values) -> None:
        created = action.kind == "create"
        self.outcome.thread_notes.append((None if created else self._ref(action),
                                          messages.review_note(title, created=created, code=code,
                                                               points=points, **values)))

    def _left_alone(self, action: proposals.Action) -> bool:
        """For an update or a rereview that writes nothing: True when its
        issue, read once more, is no longer the inspector's. That is closed or
        in the pipeline, or for an update a state begin_update would hold (its
        findings are then held). Nothing is then recorded or reported. A read
        error is a warning and gives False."""
        if action.kind not in ("update", "rereview"):
            return False
        try:
            st = self.gh.issue_status(action.repo, action.issue_no)
        except GhError as exc:
            logger.warning("cannot read %s again: %s", self._ref(action), error_text(exc))
            return False
        if action.kind == "update" and (st.state != "OPEN" or proposals._holds(st.labels)):
            logger.info("%s is no longer open for an update; held", action.key)
            self.outcome.held.update(f.key for f in action.findings)
            return True
        if action.kind == "rereview" and proposals._hands_off(st):
            logger.info("%s left the proposal flow during its re-review; left alone",
                        self._ref(action))
            return True
        return False

    def _failed(self, action: proposals.Action, code: str, title: str, **values) -> bool:
        """Nothing (more) is written: count a failed attempt and say why.
        Returns True, with nothing counted or said, when the issue of an update
        or a rereview is no longer the inspector's (see _left_alone)."""
        if self._left_alone(action):
            return True
        out = self.outcome
        stuck = proposals.record_failure(self.state, action.key, self.cfg.limits.retry_limit)
        if action.kind == "rereview":
            out.rereviews.append((self._ref(action), action.issue_no,
                                  "review-stuck" if stuck else "pending"))
        else:
            out.states[action.key] = "%s-%s" % (action.kind, "stuck" if stuck else "retry")
        self._note(action, title, code, **values)
        return False

    def _not_passed(self, action: proposals.Action, verdict: review.Verdict,
                    snapshot: Optional[Tuple[str, str]], read_at: datetime.datetime) -> bool:
        """Say why nothing is written. Returns True when the issue turned out
        to be no longer the inspector's (see _left_alone)."""
        if verdict.outcome == "fail":
            return self._review_failed(action, verdict, read_at)
        title = (verdict.draft.title if verdict.draft is not None
                 else self._fallback_title(action, snapshot))
        if verdict.outcome == "unavailable":
            panel = verdict.rounds[-1].panel
            logger.warning("%s %s: the review panel had %d of %d answers needed; nothing written",
                           action.kind, action.key, panel.responded, panel.min_responders)
            return self._failed(action, "unavailable", title, responded=panel.responded,
                                needed=panel.min_responders)
        logger.warning("%s %s: the review files are not usable (%s); nothing written",
                       action.kind, action.key, verdict.reason)
        return self._failed(action, "invalid", title)

    def _review_failed(self, action: proposals.Action, verdict: review.Verdict,
                       read_at: datetime.datetime) -> bool:
        """The draft did not pass: write nothing, remember the evidence it
        covered (review_waiting holds the key until it is worth another try)
        and say where it stuck, with the points of its last round. The failure
        is stamped `read_at`: for an update or a rereview a time just before
        its issue was read, so only a later edit is new evidence; for a create
        the run's start. Returns True, with nothing remembered or said, as
        _failed does."""
        if self._left_alone(action):
            return True
        out, cfg = self.outcome, self.cfg
        last = verdict.rounds[-1]
        cve = action.key.startswith(proposals.CVE_PREFIX)
        ids = {i for f in action.findings for i in f.ids} if cve else ()
        proposals.record_review_failure(self.state, action.key, ids, read_at)
        stage = messages.stage_text(not last.eng_pass, not last.team_pass)
        points = ["plan-eng-review: " + p for p in last.eng_points]
        points += ["[%s] %s" % (p.member, p.text) for p in last.confirmed_points]
        retry = (local_day(read_at, cfg.timezone)
                 + datetime.timedelta(days=proposals.REVIEW_RETRY_DAYS)).strftime("%m-%d")
        title = verdict.draft.title
        if action.kind == "create":
            out.states[action.key] = "review-failed"
            out.root_notes[action.key] = messages.stuck_at(title, stage)
            code = "review-cve" if cve else "review"
        elif action.kind == "update":
            # plan_actions makes update actions only for CVE keys (a new
            # advisory folded into the repo's open CVE proposal), so the CVE
            # note fits every update.
            out.states[action.key] = "unchanged"
            code = "review-cve"
        else:
            out.rereviews.append((self._ref(action), action.issue_no, "unchanged"))
            code = "review-edit"
        logger.info("%s %s: the draft did not pass its review (%s); nothing written",
                    action.kind, action.key, stage)
        self._note(action, title, code, points=points, stage=stage, retry=retry)
        return False

    def _write(self, action: proposals.Action, verdict: review.Verdict, token: str,
               snapshot: Optional[Tuple[str, str]], public: bool) -> bool:
        """File a draft that passed its review. Every text is checked before
        anything is written, and the write token is minted only then. Returns
        True when the issue turned out to be no longer the inspector's (an
        update's findings are then held)."""
        cfg, draft = self.cfg, verdict.draft
        unchanged = action.kind == "rereview" and _same_text(draft, snapshot)
        texts = [] if unchanged else [("the title", draft.title), ("the body", draft.body)]
        if action.kind == "update":
            if draft.update_comment is None:
                logger.warning("update %s: the draft has no update comment; nothing written",
                               action.key)
                return self._failed(action, "invalid", draft.title)
            texts.append(("the update comment", draft.update_comment))
        total = len(verdict.rounds)
        comments = [review.comment_body(rnd, total) for rnd in verdict.rounds]
        texts += [("the round %d review comment" % rnd.number, text)
                  for rnd, text in zip(verdict.rounds, comments)]
        deny = private_patterns(cfg)
        for what, text in texts:
            reason = guard.check_post(what, text, repo=action.repo, public=public,
                                      deny_patterns=deny, secrets=[token])
            if reason:
                logger.warning("%s %s: %s; nothing written", action.kind, action.key, reason)
                return self._failed(action, "check", self._fallback_title(action, snapshot))
        reason = owner_feedback_refusal(action.kind, draft.body,
                                        snapshot[1] if snapshot is not None else None)
        if reason:
            logger.warning("%s %s: %s; nothing written", action.kind, action.key, reason)
            return self._failed(action, "check", self._fallback_title(action, snapshot))
        if action.kind == "update" and (
                len(proposals.in_body(action.findings, draft.body)) < len(action.findings)):
            logger.warning("update %s: the draft leaves out a new advisory; nothing written",
                           action.key)
            return self._failed(action, "advisories", draft.title)
        try:
            write_token = session.mint_token(self.deps.runner, cfg.session_app, action.repo,
                                             session.TOKEN_PERMISSIONS)
        except session.SessionError as exc:
            raise RunWide(str(exc)) from None
        writer = GitHub(self.deps.runner, token=write_token)
        body = draft.body.rstrip() + "\n\n" + review.key_line(action.key)
        posts = [text + "\n\n" + review.marker(rnd) for rnd, text in zip(verdict.rounds, comments)]
        if action.kind == "create":
            self._file_new(action, writer, draft.title, body, posts)
            return False
        if action.kind == "update":
            return self._file_update(action, writer, draft, body, posts, snapshot)
        self._file_rereview(action, writer, draft, body, posts, snapshot, unchanged)
        return False

    def _file_new(self, action: proposals.Action, writer: GitHub, title: str, body: str,
                  posts: List[str]) -> None:
        out = self.outcome
        try:
            number = writer.create_issue(action.repo, title, body, PROPOSAL_LABELS)
        except GhError as exc:
            logger.warning("cannot create the issue of %s: %s", action.key, error_text(exc))
            number = self._find_new(action)
            if number is not None and not self._reads_as_draft(action.repo, number, title, body):
                # No review goes on text the panel did not see. The issue
                # keeps no passing marker, so the next daily run closes it.
                number = None
            if number is None:
                self._failed(action, "github", title)
                return
        ref = "%s#%d" % (action.repo, number)
        try:
            for text in posts:
                writer.comment(action.repo, number, text)
        except GhError as exc:
            logger.warning("cannot post the review of the new issue %s: %s", ref, error_text(exc))
            self._close_new(action, number)
            self._failed(action, "github", title)
            return
        proposals.record_created(self.state, action, ref, self.now, body=body)
        out.created_refs.append(ref)
        result = self._apply_review(action.repo, number)
        if result is not None:
            out.states[action.key] = result

    def _find_new(self, action: proposals.Action) -> Optional[int]:
        """The issue a failed `gh issue create` may have made all the same,
        found by its key line with the host's gh; None when there is none."""
        try:
            return proposals.verify_created(self.gh, action.repo, action.key,
                                            self.cfg.session_app.login)
        except GhError as exc:
            logger.warning("cannot look for the issue of %s: %s", action.key, error_text(exc))
            return None

    def _reads_as_draft(self, repo: str, number: int, title: str, body: str) -> bool:
        """True when the issue that _find_new found reads as the reviewed
        draft: the same title, and the same body without its key line, once
        line endings are \\n and surrounding whitespace is gone. A read error
        gives False."""
        ref = "%s#%d" % (repo, number)
        try:
            live_title, live_body = self.gh.issue_text(repo, number)
        except GhError as exc:
            logger.warning("cannot read %s, found after its create failed: %s", ref,
                           error_text(exc))
            return False
        if (_normal(live_title) == _normal(title)
                and _normal(review.strip_key(live_body)) == _normal(review.strip_key(body))):
            return True
        logger.warning("%s, found after its create failed, does not read as the reviewed "
                       "draft; no review is posted on it", ref)
        return False

    def _close_new(self, action: proposals.Action, number: int) -> None:
        """Close a new issue whose review comments are not all there, as not
        planned, then say why (the comment comes second, so it never claims a
        close that failed). Errors are only logged: an open issue without a
        passing review marker is closed by the next daily run."""
        repo = action.repo
        try:
            self.gh.close_not_planned(repo, number)
            self.gh.comment(repo, number, proposals.unreviewed_comment(action.key))
        except GhError as exc:
            logger.warning("cannot close the unreviewed issue %s#%d: %s", repo, number,
                           error_text(exc))

    def _changed(self, action: proposals.Action, snapshot: Tuple[str, str]) -> Optional[str]:
        """None when the issue still reads as the snapshot the session got;
        otherwise the note code: "changed", or "github" when it cannot be read."""
        try:
            current = self.gh.issue_text(action.repo, action.issue_no)
        except GhError as exc:
            logger.warning("cannot read %s again: %s", self._ref(action), error_text(exc))
            return "github"
        if tuple(current) != tuple(snapshot):
            logger.warning("%s changed during its review; nothing written", self._ref(action))
            return "changed"
        return None

    def _file_update(self, action: proposals.Action, writer: GitHub, draft: review.Draft,
                     body: str, posts: List[str], snapshot: Tuple[str, str]) -> bool:
        repo, n, out = action.repo, action.issue_no, self.outcome
        try:
            if not proposals.begin_update(self.gh, repo, n):
                logger.info("%s is no longer open for an update; held", action.key)
                out.held.update(f.key for f in action.findings)
                return True
            failure = self._changed(action, snapshot)
        except GhError as exc:
            logger.warning("cannot start the update of %s: %s", self._ref(action), error_text(exc))
            failure = "github"
        if failure is None:
            try:
                writer.edit_issue(repo, n, draft.title, body)
                writer.comment(repo, n, draft.update_comment)
                for text in posts:
                    writer.comment(repo, n, text)
            except GhError as exc:
                logger.warning("cannot write the update of %s: %s", self._ref(action),
                               error_text(exc))
                failure = "github"
        if failure is not None:
            # An edit without its new marker is reviewed again later; an issue
            # left as it was gets proposal-reviewed back when its review covers it.
            self._apply_review(repo, n)
            return self._failed(action, failure, draft.title)
        proposals.record_updated(self.state, action, self._ref(action))
        proposals.record_reviewed(self.state, action.key)
        out.updated += 1
        result = self._apply_review(repo, n)
        if result is not None:
            out.states[action.key] = result
        return False

    def _file_rereview(self, action: proposals.Action, writer: GitHub, draft: review.Draft,
                       body: str, posts: List[str], snapshot: Tuple[str, str],
                       unchanged: bool) -> None:
        repo, n = action.repo, action.issue_no
        try:
            hands_off = proposals._hands_off(self.gh.issue_status(repo, n))
        except GhError as exc:
            logger.warning("cannot read %s again: %s", self._ref(action), error_text(exc))
            self._failed(action, "github", draft.title)
            return
        if hands_off:
            # Closed or in the pipeline during the session: not ours to write
            # any more. No report line and no failed attempt.
            logger.info("%s left the proposal flow during its re-review; left alone",
                        self._ref(action))
            return
        failure = self._changed(action, snapshot)
        if failure is None:
            try:
                if not unchanged:
                    writer.edit_issue(repo, n, draft.title, body)
                for text in posts:
                    writer.comment(repo, n, text)
            except GhError as exc:
                logger.warning("cannot write the re-review of %s: %s", self._ref(action),
                               error_text(exc))
                failure = "github"
        if failure is not None:
            self._failed(action, failure, draft.title)
            return
        proposals.record_reviewed(self.state, action.key)
        result = self._apply_review(repo, n)
        if result is not None:
            self.outcome.rereviews.append((self._ref(action), n, result))

    def _apply_review(self, repo: str, n: int) -> Optional[str]:
        """Swap the label with the host's gh after the review just posted:
        "reviewed" or "pending". None when the issue is no longer ours or
        cannot be read; neither is reported."""
        try:
            result = proposals.apply_review(self.gh, repo, n, self.cfg.session_app.login)
        except GhError as exc:
            logger.warning("cannot judge the review of %s#%d: %s", repo, n, error_text(exc))
            return None
        return None if result == "hands-off" else result
