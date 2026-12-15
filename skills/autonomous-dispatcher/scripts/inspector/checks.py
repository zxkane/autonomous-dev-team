"""Deterministic daily checks: CI, stuck pipeline issues, dispatcher health."""
import datetime
import json
import re
from typing import List, Optional

from inspector.guard import mask_tokens
from inspector.github import parse_time
from inspector.model import Finding

BAD_CONCLUSIONS = ("failure", "timed_out", "startup_failure")
ACTIVE_STATE_LABELS = ("in-progress", "pending-review", "reviewing", "pending-dev")
DETAIL_MAX = 160

_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
_ENVELOPE = re.compile(r"<!--\s*adt-error-envelope:\s*(\{.*?\})\s*-->", re.S)
_TICK_COMPLETE = re.compile(r"^\[dispatcher-tick\] (\d\d):(\d\d):(\d\d) Tick complete\.")
_TICK_ERROR = re.compile(r"\b(ERROR|FATAL)\b")


def _cut(text: str) -> str:
    """`text` with tokens masked, in at most DETAIL_MAX characters; a cut ends
    with an ellipsis. Masking comes first: a cut could leave too little of a
    token for the mask to match."""
    text = mask_tokens(text)
    if len(text) <= DETAIL_MAX:
        return text
    return text[:DETAIL_MAX - 1] + chr(0x2026)


def _label_names(issue) -> List[str]:
    return [x["name"] for x in issue.get("labels", [])]


def counts_for_main(run) -> bool:
    """Whether a workflow run says something about the default branch's
    health. A run that a pull request triggered (pull_request,
    pull_request_target, ...) checks the pull request, not main."""
    return not str(run.get("event") or "").startswith("pull_request")


def ci_findings(project, runs) -> List[Finding]:
    """One finding per workflow whose latest completed run failed. Runs that a
    pull request triggered (pull_request, pull_request_target, ...) are left
    out, whichever branch they are listed under: they check the pull request,
    whose author, a fork's included, picks what they run (for pull_request
    even the workflow file, and so its name) and how they end. They are not
    the health of main."""
    latest: dict[str, dict] = {}
    for run in runs:
        if run.get("status") != "completed":
            continue
        if not counts_for_main(run):
            continue
        name = run["workflowName"]
        if name not in latest or run["createdAt"] > latest[name]["createdAt"]:
            latest[name] = run
    out = []
    for name in sorted(latest):
        run = latest[name]
        if run.get("conclusion") not in BAD_CONCLUSIONS:
            continue
        out.append(Finding(
            key="ci:%s:%s" % (project.repo, name), kind="ci",
            project=project.id, repo=project.repo,
            title="CI failing on main: %s" % name,
            detail="%s (%s) at %s" % (run["conclusion"], run.get("event", ""),
                                      run["createdAt"]),
            url=run.get("url", ""), needs_proposal=True))
    return out


def envelope_code(body) -> Optional[str]:
    """The `code` of the first error envelope in a comment body, or None when
    there is no envelope, it is not JSON or it has no code."""
    m = _ENVELOPE.search(body or "")
    if not m:
        return None
    try:
        code = json.loads(m.group(1)).get("code")
    except (ValueError, AttributeError):
        return None
    return str(code) if code else None


def pipeline_reason(comments, trusted) -> str:
    """First visible line of the last trusted comment, led by the latest envelope code."""
    mine = [c for c in comments if (c.get("user") or {}).get("login") in trusted]
    if not mine:
        return ""
    body = mine[-1].get("body") or ""
    text = ""
    for line in _HTML_COMMENT.sub("", body).splitlines():
        if line.strip():
            text = line.strip()
            break
    code = None
    for c in reversed(mine):
        if _ENVELOPE.search(c.get("body") or ""):
            code = envelope_code(c.get("body"))
            break
    if code:
        text = "%s: %s" % (code, text) if text else str(code)
    return _cut(text)


def issue_findings(project, issues, prs, comments_by_issue, trusted, now,
                   idle_hours) -> List[Finding]:
    repo = project.repo
    cutoff = now - datetime.timedelta(hours=idle_hours)
    pr_updates: dict[int, List[datetime.datetime]] = {}
    for pr in prs:
        stamp = parse_time(pr.get("updatedAt"))
        for ref in pr.get("closingIssuesReferences") or []:
            pr_updates.setdefault(ref["number"], []).append(stamp)
    out = []
    for issue in sorted(issues, key=lambda i: i["number"]):
        n = issue["number"]
        labels = _label_names(issue)
        reason = None

        def detail():
            nonlocal reason
            if reason is None:
                reason = pipeline_reason(comments_by_issue.get(n, []), trusted)
            return reason

        if "stalled" in labels:
            out.append(Finding(
                key="stalled:%s#%d" % (repo, n), kind="stalled",
                project=project.id, repo=repo,
                title="#%d stalled: %s" % (n, issue.get("title", "")),
                detail=detail(), url=issue.get("url", "")))
        active = max([parse_time(issue["updatedAt"])] + pr_updates.get(n, []))
        if active >= cutoff:
            continue
        idle_for = int((now - active).total_seconds() // 3600)
        for label in ACTIVE_STATE_LABELS:
            if label in labels:
                out.append(Finding(
                    key="idle:%s#%d:%s" % (repo, n, label), kind="idle",
                    project=project.id, repo=repo,
                    title="#%d idle in %s: %s" % (n, label, issue.get("title", "")),
                    detail=detail(), url=issue.get("url", ""),
                    hours=idle_for))
    return out


def _tick_time(now_utc, hms) -> datetime.datetime:
    h, m, s = hms
    t = now_utc.replace(hour=h, minute=m, second=s, microsecond=0)
    return t - datetime.timedelta(days=1) if t > now_utc else t


def dispatcher_findings(project, crontab_text, tick_tail, tick_mtime, now,
                        fresh_minutes) -> List[Finding]:
    pid = project.id
    out = []

    def finding(kind, title, detail):
        out.append(Finding(key="dispatcher:%s:%s" % (pid, kind), kind="dispatcher",
                           project=pid, repo=project.repo, title=title,
                           detail=detail, url=""))

    lines = [l.strip() for l in (crontab_text or "").splitlines()]
    if not any(l and not l.startswith("#") and project.cron_marker in l for l in lines):
        finding("cron_missing", "Dispatcher cron entry missing", project.cron_marker)

    now_utc = now.astimezone(datetime.timezone.utc)
    cutoff = now_utc - datetime.timedelta(minutes=fresh_minutes)
    if tick_tail is None or tick_mtime is None:
        finding("tick_stale", "Dispatcher tick log missing", "missing")
        return out

    tail_lines = tick_tail.splitlines()
    completes = [i for i, l in enumerate(tail_lines) if _TICK_COMPLETE.match(l)]
    if not completes:
        finding("tick_stale", "Dispatcher tick never completes", "no-complete")
        return out
    ages = []
    if tick_mtime < cutoff:
        ages.append(now_utc - tick_mtime)
    m = _TICK_COMPLETE.match(tail_lines[completes[-1]])
    # The run reads its clock before the log, so a tick that completes in between
    # is later than now_utc. No line is later than the log's last write: date the
    # line against whichever of the two is later.
    anchor = max(now_utc, tick_mtime.astimezone(datetime.timezone.utc))
    done = _tick_time(anchor, tuple(int(g) for g in m.groups()))
    if done < cutoff:
        ages.append(now_utc - done)
    if ages:
        minutes = int(max(ages).total_seconds() // 60)
        finding("tick_stale", "Dispatcher tick is stale", str(minutes))

    start = completes[-2] + 1 if len(completes) > 1 else 0
    for l in tail_lines[start:completes[-1]]:
        if _TICK_ERROR.search(l):
            finding("tick_error", "Dispatcher tick logged an error", _cut(l.strip()))
            break
    return out
