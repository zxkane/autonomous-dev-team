"""The proposal session flow that the daily and the weekly job share.

One action is one model session: mint the repo token, write the session
input and its guard config, run the session, check what it left on GitHub and
record the outcome. The flow also keeps the order that protects private
source (private repos first, then a purge before the first public session),
so the two jobs cannot drift apart on those rules.
"""
import dataclasses
import datetime
import json
import logging
import os
import re
import shutil
import tempfile
from typing import Dict, List, Optional, Set, Tuple

from . import osv, proposals, session
from .github import GhError, GitHub
from .jobs import error_text, write_json
from .messages import Item
from .model import Finding
from .proposals import issue_number
from .runner import Deps
from .state import State

logger = logging.getLogger("inspector.proposal_flow")

SESSION_LABELS = ["proposal"]
# R5 states that have no proposal to link
NO_LINK_CODES = ("create-retry", "create-stuck", "create-failed", "update-retry",
                 "update-stuck", "deferred")


def inside(path: str, directory: str) -> bool:
    path, directory = os.path.realpath(path), os.path.realpath(directory)
    return path == directory or path.startswith(directory.rstrip(os.sep) + os.sep)


def make_item(finding: Finding, ref: Optional[str], code: Optional[str]) -> Optional[Item]:
    """The Slack item for one finding, or None when it cannot be rendered
    faithfully (R17: no idle item without hours, no link without a number).
    `ref` is the "owner/repo#N" of its proposal, `code` the R5 state."""
    kind = finding.kind
    if kind == "idle" and finding.hours is None:
        return None
    if kind not in ("ci", "cve", "suggestion"):
        return Item(kind, finding.project, finding)
    number = issue_number(ref)
    if number is None or code in NO_LINK_CODES:
        return Item(kind, finding.project, finding, state=code)
    return Item(kind, finding.project, finding,
                issue_url="https://github.com/%s/issues/%d" % (finding.repo, number),
                issue_no=number, state=code)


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
        source, session workdirs and guard configs, plus `extra_private`.
        Fails closed."""
        paths = [tree for repo, tree in self.trees if repo not in public]
        paths += list(extra_private)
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
                         error_text(exc))
            raise RunWide("cleanup") from None
        left = [p for p in paths if os.path.lexists(p)]
        if left:
            logger.error("private files remain: %d path(s)", len(left))
            raise RunWide("cleanup")
        for repo in list(self.code_dirs):
            if repo not in public:
                del self.code_dirs[repo]

    def _guard_config(self, action, workdir: str, path: str) -> List[str]:
        cfg = self.cfg
        write_dirs = [workdir] + list(cfg.extra_write_dirs)
        write_json(path, {
            "write_dirs": write_dirs, "write_repos": [action.repo],
            "public_repos": self.public_repos(),
            "deny_patterns": private_patterns(cfg), "allowed_labels": SESSION_LABELS,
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
        public = action.repo in self.public_repos()
        workdir = os.path.join(self.work, "session-%d" % index)
        os.makedirs(workdir, mode=0o700, exist_ok=True)
        guard_path = os.path.join(self.work, "guard-%d.json" % index)
        dependabot: List[dict] = []
        if action.key.startswith(proposals.CVE_PREFIX):
            try:
                dependabot = self.gh.dependabot_prs(action.repo)
            except GhError as exc:
                logger.warning("cannot list Dependabot PRs of %s: %s", action.repo,
                               error_text(exc))
        try:
            token = session.mint_token(self.deps.runner, cfg.session_app, action.repo)
            with open(os.path.join(workdir, "input.json"), "w", encoding="utf-8") as fh:
                json.dump(proposals.session_input(action, public=public, dependabot_prs=dependabot,
                                                  code_dir=code_dir), fh, indent=1)
            write_dirs = self._guard_config(action, workdir, guard_path)
            for directory in [workdir, code_dir] + write_dirs:
                if inside(guard_path, directory):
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
                                   error_text(exc))
                    return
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
        self._after_session(action)

    def _body(self, repo: str, number: int) -> Optional[str]:
        """The body of issue `number`, or None when it cannot be read."""
        try:
            return self.gh.issue_body(repo, number)
        except GhError as exc:
            logger.warning("cannot read the body of %s#%d: %s", repo, number, error_text(exc))
            return None

    def _update_verified(self, action: proposals.Action) -> bool:
        """True when every finding of the update has an advisory ID in the
        issue body now; the body decides, not the session's exit code."""
        body = self._body(action.repo, action.issue_no)
        return body is not None and (
            len(proposals.in_body(action.findings, body)) == len(action.findings))

    def _after_session(self, action: proposals.Action) -> None:
        out, state, cfg = self.outcome, self.state, self.cfg
        limit, login = cfg.limits.retry_limit, cfg.session_app.login
        number = action.issue_no
        if action.kind == "create":
            try:
                number = proposals.verify_created(self.gh, action.repo, action.key, login)
            except GhError as exc:
                logger.warning("cannot verify %s: %s", action.key, error_text(exc))
                number = None
            out.acted.extend(action.findings)
            if number is None:
                stuck = proposals.record_failure(state, action.key, limit)
                out.states[action.key] = "create-stuck" if stuck else "create-retry"
                return
            ref = "%s#%d" % (action.repo, number)
            # A CVE batch issue claims only the advisories its body names.
            body = (self._body(action.repo, number)
                    if action.key.startswith(proposals.CVE_PREFIX) else None)
            proposals.record_created(state, action, ref, self.now, body=body)
            out.created_refs.append(ref)
        elif action.kind == "update":
            if self._update_verified(action):
                out.acted.extend(action.findings)
                proposals.record_updated(state, action, "%s#%d" % (action.repo, number))
                out.updated += 1
            else:
                # Nothing was folded. Still let apply_review restore the label,
                # but its outcome does not count. A hands-off issue (closed, or
                # in the pipeline) gets nothing, as below: no line and no failed
                # attempt, since no later run retries this update.
                try:
                    review = proposals.apply_review(self.gh, action.repo, number, login)
                except GhError as exc:
                    logger.warning("cannot restore the label of %s#%d: %s", action.repo,
                                   number, error_text(exc))
                    review = None
                if review == "hands-off":
                    return
                out.acted.extend(action.findings)
                stuck = proposals.record_failure(state, action.key, limit)
                out.states[action.key] = "update-stuck" if stuck else "update-retry"
                return
        try:
            review = proposals.apply_review(self.gh, action.repo, number, login)
        except GhError as exc:
            logger.warning("cannot judge the review of %s#%d: %s", action.repo, number,
                           error_text(exc))
            return
        if review == "hands-off":
            # Closed or in the pipeline: not ours to judge any more. No report
            # line and no failed attempt; a new proposal keeps only its link.
            return
        if review == "reviewed":
            proposals.record_reviewed(state, action.key)
        else:
            review = ("review-stuck" if proposals.record_failure(state, action.key, limit)
                      else "pending")
        if action.kind == "rereview":
            out.rereviews.append(("%s#%d" % (action.repo, number), number, review))
        else:
            out.states[action.key] = review
