"""Proposal flow: which issues to create, update or re-review, and the
bookkeeping around them. Pure decisions; the session itself is session.py."""
import dataclasses
import datetime
import logging
import os
import re
import string
from typing import Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from . import guard
from .github import normalize_login, parse_time
from .model import Finding
from .review import MAX_ROUNDS, REVIEW_RE
from .state import Record, ReviewFailure, State, local_day

logger = logging.getLogger("inspector.proposals")

CVE_PREFIX = "cveissue:"
SUGGESTION_PREFIX = "suggestion:"  # the key of a weekly suggestion
PIPELINE_LABELS = ("autonomous", "in-progress", "pending-review", "reviewing",
                   "pending-dev", "stalled")
OPEN_PROPOSAL_LABELS = ("proposal", "proposal-reviewed")
REVIEW_RETRY_DAYS = 7
UNREVIEWED_COMMENT = (
    "Closed by the inspector: this issue has no passing review record. Proposals are "
    "filed only after their review passes; the finding will be proposed again through review.")
# The daily job does not propose a weekly suggestion again (it does not
# collect them); only a later weekly report may suggest it again, through
# review. So its close says that and names the owner's override.
UNREVIEWED_SUGGESTION_COMMENT = (
    "Closed by the inspector: this issue has no passing review record. Proposals are "
    "filed only after their review passes. The daily job does not propose a weekly "
    "suggestion again; a later weekly report may suggest it again, through review. To go "
    "ahead with it now, reopen it and replace its proposal label with autonomous.")
# A duplicate's close: its finding stays with the other issue, so neither
# text above fits, and for a suggestion the advice to relabel it would put a
# second issue for the suggestion into the pipeline.
DUPLICATE_COMMENT = ("Closed by the inspector as a duplicate: this issue has no passing review "
                     "record, and %s carries the same finding.")
PROMPT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts", "proposal.md")
# The length the prompt asks a new issue's body to stay under. Only the
# prompt says it: a longer body is not refused (MAX_BODY is the hard limit).
DRAFT_TARGET_CHARS = 5000
PUBLIC_RULE = ('- $repo is public: write only facts about this repository. Call any other '
               'project "a downstream project". Never mention private repository names, '
               'hostnames, account, instance or channel IDs, email addresses or internal links.')


class CiLog(NamedTuple):
    """A CI finding's failed run log: the file in the session's work directory
    that holds the whole cleaned log, and the excerpt the panel also sees."""
    path: str
    excerpt: str


@dataclasses.dataclass
class Action:
    # "create" | "update" | "rereview" | "promote" (a label swap, no session)
    # | "close" (a proposal without a passing review, no session)
    kind: str
    repo: str
    key: str
    findings: List[Finding] = dataclasses.field(default_factory=list)
    issue_no: Optional[int] = None
    others: Tuple[int, ...] = ()  # a close: the other open issues with the same key

    @property
    def duplicate(self) -> bool:
        """A close of one of several open issues with the same key."""
        return bool(self.others)


def cve_issue_key(repo: str) -> str:
    return CVE_PREFIX + repo


def unreviewed_comment(key: str) -> str:
    """The comment that says why a proposal without a passing review was closed."""
    if key.startswith(SUGGESTION_PREFIX):
        return UNREVIEWED_SUGGESTION_COMMENT
    return UNREVIEWED_COMMENT


def duplicate_comment(number: Optional[int]) -> str:
    """The comment that says why a duplicate without a passing review was
    closed. `number` is the issue that the ledger ties the key to, in the
    same repository, or None when the ledger names none."""
    return DUPLICATE_COMMENT % ("#%d" % number if number is not None else "another issue")


def _ref(repo: str, n: int) -> str:
    return "%s#%d" % (repo, n)


def issue_number(ref: Optional[str]) -> Optional[int]:
    """N of an "owner/repo#N" ref, or None. Only ASCII digits count:
    str.isdigit() also accepts digits such as "²", which int() refuses."""
    _, _, tail = (ref or "").rpartition("#")
    return int(tail) if tail.isascii() and tail.isdigit() else None


def _ensure_record(state: State, key: str, kind: str, findings: List[Finding], repo: str,
                   now: datetime.datetime) -> Record:
    rec = state.findings.get(key)
    if rec is None:
        first = findings[0] if findings else None
        rec = Record(
            kind=kind, project=first.project if first else "", repo=repo, status="active",
            first_seen=now, last_seen=now, status_changed=now,
            ids=first.ids if first and kind != "cveissue" else frozenset(),
            severity=first.severity if first and kind != "cveissue" else None,
            title=first.title if first and kind != "cveissue" else "")
        state.findings[key] = rec
    return rec


def _names(body: str, advisory_id: str) -> bool:
    """True when `body` names `advisory_id` as a whole token: in any case, with
    no ASCII letter or digit right before or after it. An empty ID names nothing."""
    if not advisory_id:
        return False
    pattern = r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % re.escape(advisory_id)
    return re.search(pattern, body, re.IGNORECASE | re.ASCII) is not None


def in_body(findings: List[Finding], body: str) -> List[Finding]:
    """The findings with at least one advisory ID in `body` (see _names), so
    that CVE-2026-10001 does not name CVE-2026-1000: the ones an issue with
    that body proposes."""
    return [f for f in findings if any(_names(body, i) for i in f.ids)]


def _fold(state: State, findings: List[Finding], ref: str) -> None:
    for f in findings:
        if f.kind == "cve" and f.key in state.findings:
            state.set_issue(f.key, ref)


def record_created(state: State, action: Action, issue_ref: str,
                   now: datetime.datetime, *, body: Optional[str] = None) -> None:
    """Record a verified new issue. A CVE batch issue claims only the findings
    with at least one advisory ID in its `body`, and none when the body could
    not be read (None): the others stay unattached, and the next daily run's
    update adds them to the same issue. The day's cap was counted when the
    session began (proposal_flow), not here."""
    kind = "cveissue" if action.key.startswith(CVE_PREFIX) else (
        action.findings[0].kind if action.findings else "ci")
    _ensure_record(state, action.key, kind, action.findings, action.repo, now)
    state.set_issue(action.key, issue_ref)
    if kind == "cveissue":
        claimed = in_body(action.findings, body or "")
        if len(claimed) < len(action.findings):
            logger.warning("%s: %d of %d advisories not found in the body; left for an "
                           "update", issue_ref, len(action.findings) - len(claimed),
                           len(action.findings))
        _fold(state, claimed, issue_ref)
    state.attempts.pop(action.key, None)
    state.review_failures.pop(action.key, None)


def record_updated(state: State, action: Action, issue_ref: str) -> None:
    _fold(state, action.findings, issue_ref)
    state.review_failures.pop(action.key, None)


def record_failure(state: State, key: str, retry_limit: int) -> bool:
    state.attempts[key] = state.attempts.get(key, 0) + 1
    return state.attempts[key] >= retry_limit


def record_reviewed(state: State, key: str) -> None:
    state.attempts.pop(key, None)
    state.review_failures.pop(key, None)


def record_review_failure(state: State, key: str, ids: Iterable[str],
                          now: datetime.datetime) -> None:
    """Remember a draft that did not pass review, with the evidence it covered."""
    state.review_failures[key] = ReviewFailure(now, tuple(sorted(set(ids))))


def review_waiting(state: State, key: str, ids: Iterable[str], now: datetime.datetime,
                   tz: str, *, edited: Optional[datetime.datetime] = None) -> bool:
    """True while a failed review for `key` blocks another try: on the day of
    the failure always; later not when a CVE key has an ID the failed draft did
    not cover, nor when the issue body was edited after the failure (new
    evidence waits for the next local day); otherwise until REVIEW_RETRY_DAYS
    local days have passed."""
    failure = state.review_failures.get(key)
    if failure is None:
        return False
    days = (local_day(now, tz) - local_day(failure.at, tz)).days
    if days < 1:
        return True
    if key.startswith(CVE_PREFIX) and set(ids) - set(failure.ids):
        return False
    if edited is not None and edited > failure.at:
        return False
    return days < REVIEW_RETRY_DAYS


def drop_waiting(findings: List[Finding], state: State, now: datetime.datetime,
                 tz: str) -> Tuple[List[Finding], List[Finding]]:
    """(kept, waiting): the findings whose proposal is not blocked by a failed
    review, and those that are. A repo's CVE findings share one key and are
    judged together by the union of their IDs."""
    cve_ids: Dict[str, set] = {}
    for f in findings:
        if f.kind == "cve":
            cve_ids.setdefault(f.repo, set()).update(f.ids)
    kept: List[Finding] = []
    waiting: List[Finding] = []
    for f in findings:
        if f.kind == "cve":
            key, ids = cve_issue_key(f.repo), cve_ids[f.repo]
        else:
            key, ids = f.key, f.ids
        (waiting if review_waiting(state, key, ids, now, tz) else kept).append(f)
    return kept, waiting


def _rank(action: Action) -> int:
    if action.key.startswith(CVE_PREFIX):
        return 0 if any(f.severity == "critical" for f in action.findings) else 1
    return 2


def _holds(labels) -> bool:
    """True when an open CVE proposal with these labels must not be updated:
    it is in the pipeline, or it is not a proposal we own."""
    labels = set(labels)
    return bool(labels & set(PIPELINE_LABELS)) or not labels & set(OPEN_PROPOSAL_LABELS)


def _hands_off(st) -> bool:
    """True when the inspector must leave an issue alone: it is closed, or it
    has entered the pipeline (any of PIPELINE_LABELS)."""
    return st.state != "OPEN" or bool(set(st.labels) & set(PIPELINE_LABELS))


def _awaits_review(st) -> bool:
    """True while an issue is a proposal waiting for its review: open, out of
    the pipeline and labelled `proposal`. Only such an issue is re-reviewed,
    promoted or closed for want of a review."""
    return not _hands_off(st) and "proposal" in st.labels


def plan_actions(propose: List[Finding], state: State,
                 marked: Dict[str, Dict[str, int]],
                 cve_issue_labels: Dict[str, List[str]], created_today: int, cap: int,
                 *, retry_limit: int = 2, now: Optional[datetime.datetime] = None
                 ) -> Tuple[List[Action], List[Finding], List[Finding], List[Finding]]:
    """Returns (actions, deferred, held, stuck) findings. stuck holds the
    candidates skipped because their key reached retry_limit, in input order
    (all of a repo's CVE findings for a CVE key). Adopting a marked issue
    records its number in `state`; `now` stamps a record created then."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    updates: List[Action] = []
    creates: List[Action] = []
    held: List[Finding] = []
    stuck_keys = set()
    cve_by_repo = {}  # type: Dict[str, List[Finding]]
    other = []  # type: List[Finding]
    for f in propose:
        if f.kind == "cve":
            cve_by_repo.setdefault(f.repo, []).append(f)
        else:
            other.append(f)

    for repo, findings in cve_by_repo.items():
        key = cve_issue_key(repo)
        if state.attempts.get(key, 0) >= retry_limit:
            stuck_keys.update(f.key for f in findings)
            continue
        rec = state.findings.get(key)
        issue_no = issue_number(rec.issue) if rec else None
        adopted = marked.get(repo, {}).get(key)
        if issue_no is None and adopted is not None:
            _ensure_record(state, key, "cveissue", findings, repo, now)
            state.set_issue(key, _ref(repo, adopted))
            issue_no = adopted
        if issue_no is None:
            creates.append(Action("create", repo, key, findings, None))
            continue
        if _holds(cve_issue_labels.get(repo, [])):
            held.extend(findings)
        else:
            updates.append(Action("update", repo, key, findings, issue_no))

    for f in other:
        if state.attempts.get(f.key, 0) >= retry_limit:
            stuck_keys.add(f.key)
            continue
        adopted = marked.get(f.repo, {}).get(f.key)
        if adopted is not None:
            _ensure_record(state, f.key, f.kind, [f], f.repo, now)
            state.set_issue(f.key, _ref(f.repo, adopted))
            continue
        creates.append(Action("create", f.repo, f.key, [f], None))

    creates.sort(key=_rank)  # stable: input order within a class
    slots = max(0, cap - created_today)
    deferred = [f for a in creates[slots:] for f in a.findings]
    stuck = [f for f in propose if f.key in stuck_keys]
    return creates[:slots] + updates, deferred, held, stuck


def _comment_time(comment) -> Optional[datetime.datetime]:
    """The comment's `created_at`, or None when it is missing or cannot be read."""
    raw = comment.get("created_at")
    try:
        return parse_time(raw) if isinstance(raw, str) else None
    except ValueError:
        return None


def _bot_markers(gh, repo: str, n: int, app_login: str):
    """(created_at, round, eng_pass, team_pass) for every review marker the
    bot posted on issue n, oldest first. A comment without a `created_at`, or
    with one that cannot be read, is skipped, and nothing about it is logged:
    its markers cannot be ordered, and ordering them as the oldest would give
    weekly.expire a review time long past, closing the proposal at once."""
    want = normalize_login(app_login)
    found = []
    for c in gh.comments(repo, n):
        if normalize_login((c.get("user") or {}).get("login", "")) != want:
            continue
        created = _comment_time(c)
        if created is None:
            continue
        for m in REVIEW_RE.finditer(c.get("body") or ""):
            found.append((created, int(m.group(1)), m.group(2) == "pass",
                          m.group(3) == "pass"))
    found.sort(key=lambda t: t[0])
    return found


def last_review_at(gh, repo: str, n: int, app_login: str) -> Optional[datetime.datetime]:
    """When the app posted its latest review marker on issue n, or None. A
    marker in a comment without a readable time is not counted (see _bot_markers)."""
    markers = _bot_markers(gh, repo, n, app_login)
    return markers[-1][0] if markers else None


def _passed(markers) -> bool:
    """True when the latest of _bot_markers' markers passed both parts."""
    return bool(markers) and markers[-1][2] and markers[-1][3]


def still_unreviewed(gh, repo: str, n: int, app_login: str) -> bool:
    """Read issue n again, right before it is closed for want of a review:
    True only while find_rereviews would still close it, that is while it is
    open, out of the pipeline, labelled `proposal` and without a passing
    latest review marker of the app."""
    st = gh.issue_status(repo, n)
    if not _awaits_review(st):
        return False
    return not _passed(_bot_markers(gh, repo, n, app_login))


def find_rereviews(gh, repo: str, app_login: str, state: State, now: datetime.datetime,
                   *, retry_limit: int = 2, tz: str = "UTC") -> List[Action]:
    """For each open proposal of the app that carries `proposal` and is not
    in the pipeline: a close action when it has no passing review record (no
    marker, or the latest one did not pass), whatever its age and attempts.
    Every open issue of a key is looked at for that; a close of one of
    several issues with the same key names the others in `others`. Otherwise, for
    the key's first issue only and while the key is under retry_limit: a
    rereview action when its body was edited after the passing marker
    (unless a failed re-review is still being waited out, see
    review_waiting), or a promote action when no edit followed it. Then only
    the swap to `proposal-reviewed` is missing (it failed on an earlier run),
    and making it needs no session."""
    actions = []
    for key, numbers in gh.marked_issue_numbers(repo, app_login).items():
        for n in numbers:
            st = gh.issue_status(repo, n)
            if not _awaits_review(st):
                continue
            markers = _bot_markers(gh, repo, n, app_login)
            if not _passed(markers):
                actions.append(Action("close", repo, key, [], n,
                                      others=tuple(m for m in numbers if m != n)))
                continue
            if n != numbers[0] or state.attempts.get(key, 0) >= retry_limit:
                continue
            created = markers[-1][0]
            if st.last_edited_at is not None and st.last_edited_at > created:
                if not review_waiting(state, key, (), now, tz, edited=st.last_edited_at):
                    actions.append(Action("rereview", repo, key, [], n))
            else:
                actions.append(Action("promote", repo, key, [], n))
    return actions


def apply_review(gh, repo: str, n: int, app_login: str) -> str:
    """"reviewed" (after swapping `proposal` for `proposal-reviewed`) or
    "pending", from the latest review marker of the app: it must have passed
    both parts and no body edit may follow it. "hands-off" when the issue is
    closed or has entered the pipeline: no label edit, and the caller reports
    nothing and counts no attempt."""
    markers = _bot_markers(gh, repo, n, app_login)
    st = gh.issue_status(repo, n)
    if _hands_off(st):
        return "hands-off"
    if not markers:
        return "pending"
    created, _, eng, team = markers[-1]
    edited = st.last_edited_at
    if edited is not None and edited > created:
        return "pending"  # the marker reviewed an older body
    if eng and team:
        gh.edit_labels(repo, n, add=["proposal-reviewed"], remove=["proposal"])
        return "reviewed"
    return "pending"


def begin_update(gh, repo: str, n: int) -> bool:
    """Right before the program writes an update whose draft passed its
    review: False when the issue is closed or in a state plan_actions would
    hold; otherwise make sure it carries `proposal`, not `proposal-reviewed`,
    so no label claims a review the new body lacks."""
    st = gh.issue_status(repo, n)
    if st.state != "OPEN" or _holds(st.labels):
        return False
    if "proposal-reviewed" in st.labels:
        gh.edit_labels(repo, n, add=["proposal"], remove=["proposal-reviewed"])
    return True


def verify_created(gh, repo: str, key: str, app_login: str) -> Optional[int]:
    numbers = gh.marked_issue_numbers(repo, app_login).get(key)
    if not numbers:
        return None
    if len(numbers) > 1:
        logger.warning("several open issues carry %s: %s; using %d", guard.mask_tokens(key),
                       ", ".join(str(x) for x in sorted(numbers)), min(numbers))
    return min(numbers)


def render_prompt(action: Action, *, workdir: str, code_dir: str, public: bool,
                  review_commands: Sequence[str]) -> str:
    """The proposal session's prompt. review_commands are the shell commands
    that run the rounds of the team review, one per round, round 1 first."""
    if len(review_commands) != MAX_ROUNDS:
        raise ValueError("%d review commands for %d rounds" % (len(review_commands), MAX_ROUNDS))
    with open(PROMPT_FILE, encoding="utf-8") as fh:
        template = string.Template(fh.read())
    public_rule = string.Template(PUBLIC_RULE).substitute(repo=action.repo) if public else ""
    reports = ["%s/review/eng-review-%d.md in round %d" % (workdir, n, n)
               for n in range(1, MAX_ROUNDS + 1)]
    return template.substitute(
        repo=action.repo, workdir=workdir, code_dir=code_dir, key=action.key,
        issue=str(action.issue_no) if action.issue_no is not None else "none",
        action=action.kind, public_rule=public_rule, draft_chars=DRAFT_TARGET_CHARS,
        max_rounds=MAX_ROUNDS, eng_reports=", ".join(reports[:-1]) + " and " + reports[-1],
        review_rounds="\n".join("   round %d: %s" % (n, command)
                                for n, command in enumerate(review_commands, 1)))


def session_input(action: Action, *, public: bool, dependabot_prs: List[dict],
                  code_dir: str, owner_feedback_tail: Optional[str],
                  ci_logs: Optional[Mapping[str, CiLog]] = None) -> dict:
    """The session's input.json. An update's or a rereview's also holds
    owner_feedback_tail: the text its draft's body must end with, the
    issue's from its first owner-feedback heading on as the program
    compares it, or None when the issue has none. A create starts from no
    issue and has no such field. ci_logs maps a CI finding's key to its
    failed run log: that finding also holds log_file and log_excerpt."""
    ci_logs = ci_logs or {}
    findings = []
    for f in action.findings:
        item = {"kind": f.kind, "key": f.key, "title": f.title, "detail": f.detail,
                "url": f.url, "severity": f.severity, "ids": sorted(f.ids)}
        log = ci_logs.get(f.key)
        if log is not None:
            item["log_file"], item["log_excerpt"] = log.path, log.excerpt
        findings.append(item)
    data = {
        "action": action.kind, "repo": action.repo, "public": public, "key": action.key,
        "issue": action.issue_no,
        "findings": findings,
        "dependabot_prs": [{"number": p["number"], "title": p["title"], "url": p["url"]}
                           for p in dependabot_prs],
        "code_dir": code_dir,
    }
    if action.kind in ("update", "rereview"):
        data["owner_feedback_tail"] = owner_feedback_tail
    return data
