"""The weekly report: expire old proposals, collect a week of numbers, let a
model write the report from them, then post it.

Everything in metrics.json is collected deterministically, and only text that
trusted authors wrote is read (and then only as tokens: verdict values, causes
and error codes). The model gets the Read and Write tools and no GitHub token.
Its suggestions that change code go through the same proposal session flow as
the daily job's (proposal_flow).
"""
import contextlib
import copy
import dataclasses
import datetime
import glob
import json
import logging
import os
import re
import shutil
import statistics
import string
from typing import Callable, Dict, List, Optional, Tuple

from . import checks, guard, jobs, messages, proposals, session
from . import slack as slack_mod
from .cli import EXIT_FAILURE, EXIT_LOCK_TIMEOUT, EXIT_OK
from .github import GhError, GitHub, normalize_login, parse_time
from .jobs import error_text, write_json
from .messages import Item
from .model import LEDGER_KINDS, Finding
from .proposal_flow import (Outcome, ProposalRunner, issue_number, make_item,
                            private_patterns)
from .runner import Deps
from .state import RUNS_FILE, LockTimeout, State, StateStore

logger = logging.getLogger("inspector.weekly")

LOG_FILE = os.path.join("logs", "weekly.log")
PROMPT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts", "weekly.md")
SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# {days} is limits.proposal_expiry_days. Reopening alone would not help: expiry
# counts from the latest review marker or body edit, so only leaving the
# proposal labels (for autonomous) keeps the issue out of the next weekly run's
# expiry.
EXPIRY_COMMENT = ("No owner response in {days} days; closed by the inspector. "
                  "To go ahead, reopen it and replace its proposal or proposal-reviewed "
                  "label with autonomous.")
REPORT_TOOLS = "Read,Write"
GIT_TIMEOUT = 30
METRICS_REPORT_TIMEOUT = 120
METRICS_REPORT_MAX = 8000
SUMMARY_MAX = 8
FILE_MAX = 256 * 1024
CVE_MAX = 20
TITLE_MAX = 200
RATIONALE_MAX = 4000
SLUG_MAX = 40
EVENTS = ("dispatch_retry", "agent_drop", "dispatch_stale")
SEVERITY_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1}

_TOKEN = re.compile(r"^[a-z0-9_.-]{1,64}$")
_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_VERDICT = re.compile(r"<!--\s*review-verdict:\s*([^\s>]+)([^>]*?)-->")
_VERDICT_MARK = re.compile(r"<!--\s*review-verdict:")
_CAUSE = re.compile(r"(?:^|\s)cause=(\S+)")
_HEADING = re.compile(r"^##\s+(\S.*?)\s*$")


def log_path(cfg) -> str:
    return jobs.log_path(cfg, LOG_FILE)


def configure_logging(cfg, dry_run: bool) -> None:
    jobs.configure_logging(cfg, dry_run, LOG_FILE)


def _date(when: datetime.datetime) -> str:
    return when.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d")


def _label(value) -> str:
    """A token that is safe to count and show: anything else is `other`."""
    return value if isinstance(value, str) and _TOKEN.match(value) else "other"


def _time(text) -> Optional[datetime.datetime]:
    """An ISO time as UTC; None when it is missing or unreadable."""
    try:
        when = parse_time(text) if isinstance(text, str) else None
    except ValueError:
        return None
    if when is not None and when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    return when


def _repos(cfg) -> List[str]:
    repos = [p.repo for p in cfg.projects]
    if cfg.pipeline_repo.repo:
        repos.append(cfg.pipeline_repo.repo)
    return list(dict.fromkeys(repos))


# -- expiry ------------------------------------------------------------------


def _open_proposal(st) -> bool:
    """True for an open issue with a proposal label and none of the pipeline labels."""
    labels = set(st.labels)
    return (st.state == "OPEN" and bool(labels & set(proposals.OPEN_PROPOSAL_LABELS))
            and not labels & set(proposals.PIPELINE_LABELS))


def _period_over(reviewed: Optional[datetime.datetime], st, now: datetime.datetime,
                 limit: datetime.timedelta) -> bool:
    """True when an issue's expiry period is over. It starts at the later of its
    latest review marker (`reviewed`; its creation when it has none) and its
    latest body edit; an issue with neither time does not expire."""
    times = [t for t in (reviewed or st.created_at, st.last_edited_at) if t is not None]
    return bool(times) and now - max(times) >= limit


def expire(cfg, deps: Deps, state: State, now: datetime.datetime, *,
           dry_run: bool = False) -> List[str]:
    """Close the open proposals nobody answered for the whole expiry period.

    Returns the refs it closed (in a dry run: would close, with no write). It
    acts only on an issue that is open, carries a proposal label and none of
    the pipeline labels. The age counts from the later of the app's latest
    review marker (or the issue's creation when there is none) and the latest
    body edit: any edit restarts the period, so an edited body waiting for its
    re-review is not closed, and one whose re-review never succeeds expires
    once the period after the edit has passed.

    Right before the close it reads the status again and closes only when
    that fresh status passes the same test, so an issue the owner approved,
    edited or closed meanwhile is skipped and not reported. It closes first
    and then posts the expiry comment, so the comment never claims an expiry
    that did not happen; a failed comment is logged, and the issue still
    counts as expired."""
    gh, login = GitHub(deps.runner), cfg.session_app.login
    limit = datetime.timedelta(days=cfg.limits.proposal_expiry_days)
    closed: List[str] = []
    for repo in _repos(cfg):
        try:
            numbers = sorted({n for found in gh.marked_issue_numbers(repo, login).values()
                              for n in found})
        except GhError as exc:
            logger.warning("cannot list the proposals of %s: %s", repo, error_text(exc))
            continue
        for number in numbers:
            ref = "%s#%d" % (repo, number)
            try:
                st = gh.issue_status(repo, number)
                if not _open_proposal(st):
                    continue
                reviewed = proposals.last_review_at(gh, repo, number, login)
                if not _period_over(reviewed, st, now, limit):
                    continue
                if not dry_run:
                    fresh = gh.issue_status(repo, number)
                    if not (_open_proposal(fresh) and _period_over(reviewed, fresh, now, limit)):
                        logger.info("%s changed while it was checked; not expired", ref)
                        continue
                    gh.close_not_planned(repo, number)
            except GhError as exc:
                logger.warning("cannot expire %s: %s", ref, error_text(exc))
                continue
            closed.append(ref)
            if dry_run:
                continue
            try:
                gh.comment(repo, number, EXPIRY_COMMENT.format(
                    days=cfg.limits.proposal_expiry_days))
            except GhError as exc:
                logger.warning("%s is closed; its expiry comment failed: %s", ref,
                               error_text(exc))
            for rec in state.findings.values():
                if rec.issue == ref:
                    rec.status, rec.status_changed = "expired", now
    return closed


# -- collection --------------------------------------------------------------


def _try(errors: List[str], name: str, call: Callable):
    """The result of call(), or None after recording the failed stage."""
    try:
        return call()
    except Exception as exc:  # noqa: BLE001 - one source must not stop the rest
        logger.warning("weekly %s failed: %s", name, error_text(exc), exc_info=True)
        if name not in errors:
            errors.append(name)
        return None


def _same_repo(ref: dict, repo: str) -> bool:
    info = ref.get("repository")
    if isinstance(info, dict):
        owner = (info.get("owner") or {}).get("login")
        return "%s/%s" % (owner, info.get("name")) == repo
    url = ref.get("url")
    if isinstance(url, str):
        return ("github.com/%s/issues/" % repo) in url
    return True


def _merged(gh: GitHub, project, since: datetime.datetime) -> dict:
    """Counts of the merged PRs and, per issue they close, the earliest merge."""
    out = {"dev": 0, "dependabot": 0, "excluded": 0, "closing": {}}
    for pr in gh.merged_prs(project.repo, since):
        merged_at = _time(pr.get("mergedAt"))
        if merged_at is None or merged_at < since:
            continue
        login = normalize_login((pr.get("author") or {}).get("login", ""))
        head = pr.get("headRefName") or ""
        if login == "dependabot[bot]":
            out["dependabot"] += 1
        elif any(head.startswith(prefix) for prefix in project.exclude_head_prefixes):
            out["excluded"] += 1
            continue
        else:
            out["dev"] += 1
        for ref in pr.get("closingIssuesReferences") or []:
            number = ref.get("number") if isinstance(ref, dict) else None
            if isinstance(number, int) and not isinstance(number, bool) \
                    and _same_repo(ref, project.repo):
                previous = out["closing"].get(number)
                out["closing"][number] = merged_at if previous is None else min(previous, merged_at)
    return out


def _events(history: List[Tuple[str, str]], label: str) -> List[datetime.datetime]:
    times = [_time(at) for name, at in history if name == label]
    return [t for t in times if t is not None]


def _median_hours(completed: Dict[int, datetime.datetime],
                  first_label: Dict[int, datetime.datetime]) -> Optional[float]:
    hours = [(merged - first_label[n]).total_seconds() / 3600 for n, merged in completed.items()]
    hours = [h for h in hours if h >= 0]
    return round(statistics.median(hours), 1) if hours else None


def _count_reasons(comments_by_issue: Dict[int, List[dict]], pipeline: List[int],
                   trusted: set, since: datetime.datetime) -> Tuple[dict, dict]:
    """Verdict and envelope-code counts over the trusted comments of the
    pipeline issues made inside the window."""
    verdicts: Dict[str, int] = {}
    codes: Dict[str, int] = {}
    for number in pipeline:
        for comment in comments_by_issue.get(number, []):
            if not _trusted(comment, trusted):
                continue
            created = _time(comment.get("created_at"))
            if created is None or created < since:
                continue
            body = comment.get("body") or ""
            m = _VERDICT.search(body)
            if m:
                key = _label(m.group(1))
                cause = _CAUSE.search(m.group(2))
                if cause:
                    key += ":" + _label(cause.group(1))
                verdicts[key] = verdicts.get(key, 0) + 1
            code = checks.envelope_code(body)
            if code is not None:
                codes[_label(code)] = codes.get(_label(code), 0) + 1
    return verdicts, codes


def _trusted(comment: dict, trusted: set) -> bool:
    return normalize_login((comment.get("user") or {}).get("login", "")) in trusted


def _metrics_file(deps: Deps, project, since: datetime.datetime) -> Optional[dict]:
    """The event counts and report of the project's metrics log; None when it
    configures none. A configured log that is not a regular file raises (it is
    never opened, so a FIFO cannot block the job). A failed report keeps the
    counts and sets report_error; _project_metrics reports both as an error."""
    path = project.metrics_path
    if not path:
        return None
    if not os.path.isfile(path):
        raise OSError("the configured metrics file is missing or not a regular file")
    events = dict.fromkeys(EVENTS, 0)
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict) or entry.get("event") not in events:
                continue
            when = _time(entry.get("ts"))
            if when is not None and when >= since:
                events[entry["event"]] += 1
    res = deps.runner.run(
        ["bash", os.path.join(SCRIPTS_DIR, "metrics-report.sh"), "--since", _date(since),
         "--file", path], timeout=METRICS_REPORT_TIMEOUT)
    if res.returncode == 0:
        report, report_error = res.stdout[:METRICS_REPORT_MAX], None
    else:
        lines = (res.stderr or "").strip().splitlines()
        report = None
        report_error = error_text(lines[0] if lines else "exit %d" % res.returncode)
    return {"report": report, "report_error": report_error, "events": events}


def _ci(gh: GitHub, project, since: datetime.datetime) -> dict:
    runs = [r for r in gh.runs_since(project.repo, since)
            if (_time(r.get("createdAt")) or since) >= since]
    counted = [r for r in runs if r.get("status") == "completed" and checks.counts_for_main(r)
               and (r.get("conclusion") == "success" or r.get("conclusion") in checks.BAD_CONCLUSIONS)]
    created = sorted(r["createdAt"] for r in runs if _time(r.get("createdAt")))
    return {"runs": len(counted),
            "failed": sum(1 for r in counted if r["conclusion"] in checks.BAD_CONCLUSIONS),
            "first_run_at": created[0] if created else None}


def _dependabot(gh: GitHub, project, now: datetime.datetime) -> dict:
    prs = gh.dependabot_prs(project.repo)
    times = [t for t in (_time(p.get("created_at")) for p in prs) if t is not None]
    return {"count": len(prs),
            "oldest_days": max(0, (now - min(times)).days) if times else None}


def _cves(cfg, project) -> Optional[dict]:
    path = os.path.join(cfg.state_dir, "osv", project.id + ".json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        mtime = os.stat(path).st_mtime
    except (OSError, ValueError):
        return None
    if not isinstance(data, list) or not all(isinstance(a, dict) for a in data):
        return None

    def severity(a: dict) -> str:
        value = a.get("severity")
        return value if value in SEVERITY_RANK else "unknown"

    def strings(value) -> List[str]:
        return [str(x)[:100] for x in value] if isinstance(value, list) else []

    by_severity: Dict[str, int] = {}
    for a in data:
        by_severity[severity(a)] = by_severity.get(severity(a), 0) + 1
    ranked = sorted(data, key=lambda a: -SEVERITY_RANK.get(severity(a), 0))[:CVE_MAX]
    return {
        "by_severity": by_severity,
        "advisories": [{"ids": strings(a.get("ids")), "package": str(a.get("package", ""))[:100],
                        "version": str(a.get("version", ""))[:100], "severity": severity(a),
                        "fixed": strings(a.get("fixed"))} for a in ranked],
        "scanned_at": datetime.datetime.fromtimestamp(mtime, tz=datetime.timezone.utc).isoformat()}


def _project_metrics(cfg, deps: Deps, gh: GitHub, project, since: datetime.datetime,
                     now: datetime.datetime) -> dict:
    repo = project.repo
    errors: List[str] = []
    trusted = {normalize_login(a) for a in cfg.trusted_authors}
    merged = _try(errors, "merged_prs", lambda: _merged(gh, project, since))
    issues = _try(errors, "issues_since", lambda: gh.issues_since(repo, since))
    issue_numbers = sorted({i["number"] for i in issues or []
                            if isinstance(i, dict) and isinstance(i.get("number"), int)})
    wanted = sorted(set(merged["closing"] if merged else ()) | set(issue_numbers))
    history = _try(errors, "labels", lambda: gh.label_history(repo, wanted)) if wanted else {}

    out: dict = {"id": project.id, "repo": repo, "public": project.public,
                 "merged_prs": None, "dependabot_merged": None, "excluded_merged": None,
                 "completed_issues": None, "median_hours_to_merge": None,
                 "review_rounds": None, "verdicts": None, "envelope_codes": None,
                 "stalled_labeled": None}
    completed: Optional[Dict[int, datetime.datetime]] = None
    first_label: Dict[int, datetime.datetime] = {}
    if merged is not None:
        out["merged_prs"], out["dependabot_merged"] = merged["dev"], merged["dependabot"]
        out["excluded_merged"] = merged["excluded"]
        if history is not None:
            completed = {}
            for number, merged_at in merged["closing"].items():
                autonomous = _events(history.get(number, []), "autonomous")
                if autonomous:
                    completed[number] = merged_at
                    first_label[number] = min(autonomous)
            out["completed_issues"] = sorted(completed)
            out["median_hours_to_merge"] = _median_hours(completed, first_label)
    pipeline: Optional[List[int]] = None
    if issues is not None and history is not None:
        pipeline = [n for n in issue_numbers if _events(history.get(n, []), "autonomous")]
        out["stalled_labeled"] = sum(
            1 for n in issue_numbers for t in _events(history.get(n, []), "stalled") if t >= since)
    needed = sorted(set(completed or ()) | set(pipeline or ()))
    comments = None
    if completed is not None or pipeline is not None:
        comments = _try(errors, "comments",
                        lambda: {n: gh.comments(repo, n) for n in needed})
    if comments is not None:
        if completed is not None:
            out["review_rounds"] = {
                str(n): sum(1 for c in comments.get(n, [])
                            if _trusted(c, trusted) and _VERDICT_MARK.search(c.get("body") or ""))
                for n in sorted(completed)}
        if pipeline is not None:
            out["verdicts"], out["envelope_codes"] = _count_reasons(
                comments, pipeline, trusted, since)
    metrics = _try(errors, "metrics", lambda: _metrics_file(deps, project, since))
    if metrics is not None and metrics["report_error"] is not None:
        # The counts were read and stay; only the report failed.
        logger.warning("weekly metrics report for %s failed: %s",
                       project.id, metrics["report_error"])
        errors.append("metrics")
    out["metrics"] = metrics
    out["ci"] = _try(errors, "ci", lambda: _ci(gh, project, since))
    out["dependabot_open"] = _try(errors, "dependabot", lambda: _dependabot(gh, project, now))
    out["cves"] = _cves(cfg, project)
    out["errors"] = errors
    return out


def _disk(path: str) -> Optional[float]:
    usage = shutil.disk_usage(path)
    total, used = usage[0], usage[1]
    return round(used / total * 100, 1) if total else None


def _worktrees(deps: Deps, project) -> dict:
    res = deps.runner.run(["git", "-C", project.local_dir, "worktree", "list", "--porcelain"],
                          timeout=GIT_TIMEOUT)
    if res.returncode != 0:
        raise OSError("git worktree list failed with rc %d" % res.returncode)
    entries = [block for block in res.stdout.split("\n\n") if block.strip()]
    prunable = sum(1 for block in entries
                   if any(line.startswith("prunable") for line in block.splitlines()))
    return {"project": project.id, "linked": max(0, len(entries) - 1), "prunable": prunable}


def _host(cfg, deps: Deps) -> dict:
    errors: List[str] = []
    disks = []
    for path in cfg.host.disk_paths:
        pct = _try(errors, "disk:%s" % path, lambda path=path: _disk(path))
        disks.append({"path": path, "used_pct": pct})
    state_dirs = None
    if cfg.host.state_glob:
        state_dirs = _try(errors, "state_dirs", lambda: sum(
            1 for p in glob.glob(cfg.host.state_glob) if os.path.isdir(p)))
    worktrees = []
    for project in cfg.projects:
        found = _try(errors, "worktrees:%s" % project.id, lambda project=project: _worktrees(deps, project))
        worktrees.append(found or {"project": project.id, "linked": None, "prunable": None})
    return {"disks": disks, "state_dirs": state_dirs, "worktrees": worktrees, "errors": errors}


def _daily_runs(cfg, since: datetime.datetime, now: datetime.datetime) -> Optional[dict]:
    counts = {"ok": 0, "failed": 0}
    try:
        with open(os.path.join(cfg.state_dir, RUNS_FILE), encoding="utf-8") as fh:
            lines = fh.readlines()
    except FileNotFoundError:
        return counts
    except OSError as exc:
        logger.warning("cannot read the run log: %s", error_text(exc))
        return None
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("job") != "daily":
            continue
        when = _time(entry.get("at"))
        if when is not None and since <= when < now:
            counts["ok" if entry.get("ok") else "failed"] += 1
    return counts


def _issue_url(ref: Optional[str]) -> Optional[str]:
    repo, _, _ = (ref or "").rpartition("#")
    number = issue_number(ref)
    return "https://github.com/%s/issues/%d" % (repo, number) if repo and number else None


def _ledger(state: State, since: datetime.datetime) -> Tuple[dict, dict]:
    items = [{"key": key, "kind": rec.kind, "project": rec.project, "status": rec.status,
              "url": _issue_url(rec.issue)}
             for key, rec in sorted(state.findings.items())
             if rec.kind not in LEDGER_KINDS and rec.status in ("declined", "expired")
             and rec.last_seen >= since]
    suggestions: Dict[str, list] = {"open": [], "declined": [], "expired": []}
    for key, rec in sorted(state.findings.items()):
        if rec.kind != "suggestion":
            continue
        entry = {"title": rec.title, "repo": rec.repo, "url": _issue_url(rec.issue)}
        if rec.status == "active" and rec.issue:
            suggestions["open"].append(entry)
        elif rec.status in ("declined", "expired"):
            suggestions[rec.status].append(entry)
    return {"count": len(items), "items": items}, suggestions


def collect(cfg, deps: Deps, now: datetime.datetime, state: State) -> dict:
    """The week's numbers as one JSON-ready dict. Read-only; a failing source
    leaves its keys null and is named in the `errors` of its project or the host."""
    since = now - datetime.timedelta(days=cfg.limits.weekly_window_days)
    gh = GitHub(deps.runner)
    repos = [{"repo": p.repo, "project": p.id, "public": p.public, "pipeline": False}
             for p in cfg.projects]
    pipeline = cfg.pipeline_repo.repo
    if pipeline:
        for entry in repos:
            if entry["repo"] == pipeline:
                entry["pipeline"] = True
                break
        else:
            repos.append({"repo": pipeline, "project": None,
                          "public": cfg.pipeline_repo.public, "pipeline": True})
    declined, suggestions = _ledger(state, since)
    return {
        "window": {"since": since.isoformat(), "until": now.isoformat()},
        "repos": repos,
        "projects": [_project_metrics(cfg, deps, gh, p, since, now) for p in cfg.projects],
        "host": _host(cfg, deps),
        "daily_runs": _daily_runs(cfg, since, now),
        "declined_or_expired": declined,
        "suggestions": suggestions,
        "stuck": sorted(k for k, n in state.attempts.items() if n >= cfg.limits.retry_limit),
        "expired_now": [],
    }


# -- the report session ------------------------------------------------------


@dataclasses.dataclass
class Report:
    summary: List[str]
    details: List[str]
    suggestions: List[dict]


def render_prompt(workdir: str, max_suggestions: int) -> str:
    with open(PROMPT_FILE, encoding="utf-8") as fh:
        template = string.Template(fh.read())
    return template.substitute(workdir=workdir, max_suggestions=str(max_suggestions),
                               summary_max=str(SUMMARY_MAX))


def _read_file(path: str) -> Optional[str]:
    """A small regular file the session wrote, or None. Never follows a link."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as fh:
        return fh.read(FILE_MAX).decode("utf-8", "replace")


def _section(text: str, title: str) -> Optional[List[str]]:
    """The non-empty lines under the `## title` heading, up to the next heading."""
    lines: Optional[List[str]] = None
    for line in text.splitlines():
        m = _HEADING.match(line)
        if m:
            if lines is not None:
                break
            if m.group(1) == title:
                lines = []
        elif lines is not None and line.strip():
            lines.append(line.strip())
    return lines


def parse_report(text: Optional[str]) -> Optional[Tuple[List[str], List[str]]]:
    """(summary lines, detail lines) of report.md, or None when it has no summary."""
    if not text:
        return None
    summary = _section(text, "摘要")
    if not summary:
        return None
    if len(summary) > SUMMARY_MAX:
        logger.warning("the summary has %d lines; keeping %d", len(summary), SUMMARY_MAX)
        for dropped in summary[SUMMARY_MAX:]:
            logger.warning("summary line dropped: %s", dropped)
    return summary[:SUMMARY_MAX], _section(text, "细节") or []


def parse_suggestions(raw: Optional[str], limit: int) -> List[dict]:
    """The first `limit` valid entries of suggestions.json."""
    if raw is None:
        logger.warning("the report session left no suggestions.json")
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        logger.warning("suggestions.json is not valid JSON")
        return []
    if not isinstance(data, list):
        logger.warning("suggestions.json is not a list")
        return []
    kept, seen = [], set()
    for entry in data:
        if len(kept) >= limit:
            break
        problem = _suggestion_problem(entry)
        if problem is None and (entry["repo"], entry["slug"]) in seen:
            problem = "duplicate"
        if problem:
            logger.warning("dropping a suggestion: %s", problem)
            continue
        seen.add((entry["repo"], entry["slug"]))
        kept.append({k: entry[k] for k in ("title", "kind", "repo", "rationale", "slug")})
    return kept


def _suggestion_problem(entry) -> Optional[str]:
    if not isinstance(entry, dict):
        return "not an object"
    title, rationale, slug = entry.get("title"), entry.get("rationale"), entry.get("slug")
    if not isinstance(title, str) or not title.strip() or len(title) > TITLE_MAX:
        return "bad title"
    if entry.get("kind") not in ("code", "config"):
        return "bad kind"
    if not isinstance(entry.get("repo"), str):
        return "bad repo"
    if not isinstance(rationale, str) or len(rationale) > RATIONALE_MAX:
        return "bad rationale"
    if not isinstance(slug, str) or len(slug) > SLUG_MAX or not _SLUG.match(slug):
        return "bad slug"
    return None


# -- the run -----------------------------------------------------------------


class _Run:
    def __init__(self, cfg, deps: Deps, now: datetime.datetime, dry_run: bool):
        self.cfg, self.deps, self.now, self.dry_run = cfg, deps, now, dry_run
        self.store = StateStore(cfg.state_dir)
        self.gh = GitHub(deps.runner)
        self.slack: Optional[slack_mod.Slack] = None
        self.state: Optional[State] = None
        self.stage = "start"
        self.outcome = Outcome()
        self.code_dirs: Dict[str, str] = {}
        self.trees: List[Tuple[str, str]] = []
        self.expired: List[str] = []
        self.stuck: List[str] = []
        self.suggestion_count = 0
        self.report_sessions = 0
        self.report_kind = "fallback"
        self.root_ts: Optional[str] = None
        self.work: Optional[str] = None  # made in execute, after the old ones are pruned

    def execute(self) -> int:
        try:
            if not self.dry_run:
                jobs.prune_work(self.cfg, self.now)
                self.work = jobs.make_work_dir(self.cfg, self.now)
            self._run()
        except Exception as exc:  # noqa: BLE001 - reported below, never swallowed
            logger.error("weekly run failed at %s: %s", self.stage, error_text(exc),
                         exc_info=True)
            self._fail(exc)
            return EXIT_FAILURE
        if self.work:
            shutil.rmtree(self.work, ignore_errors=True)
        return EXIT_OK

    def _run(self) -> None:
        cfg = self.cfg
        if not self.dry_run:
            self.stage = "token"
            token = slack_mod.read_token(self.deps.runner, cfg.slack.token_ssm_parameter,
                                         cfg.slack.token_ssm_region)
            self.slack = slack_mod.Slack(token, self.deps.http_post)
        self.stage = "state"
        self.state = self.store.load()
        if self.dry_run:
            self.state = copy.deepcopy(self.state)
        self.stage = "expire"
        self.expired = expire(cfg, self.deps, self.state, self.now, dry_run=self.dry_run)
        self.stage = "collect"
        metrics = collect(cfg, self.deps, self.now, self.state)
        self.stuck = list(metrics["stuck"])
        if self.dry_run:
            self._print(metrics)
            return
        metrics["expired_now"] = list(self.expired)
        self.state.attempts = {}  # R35: the weekly reset clears every count
        self.stage = "report"
        report = self._report(metrics)
        self.stage = "suggestions"
        items = self._suggest(report.suggestions if report else [], metrics)
        self.stage = "post"
        self._post(metrics, report, items)
        self.stage = "save"
        self.store.save(self.state)
        self.store.append_run(self._run_record(True))

    def _fail(self, exc: BaseException) -> None:
        if self.dry_run:
            return
        if self.state is not None:
            # Proposals may be closed or created already: keep the marks and refs.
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
            "job": "weekly", "at": self.now.isoformat(), "ok": ok,
            "expired": len(self.expired), "created": len(out.created_refs),
            "sessions": out.sessions + self.report_sessions,
            "suggestions": self.suggestion_count, "report": self.report_kind,
            "stuck": self.stuck}
        if out.session_error:
            record["session_error"] = out.session_error
        if not ok:
            record["stage"], record["error"] = stage, error
        return record

    # -- the report session ------------------------------------------------

    def _report(self, metrics: dict) -> Optional[Report]:
        """Run the model over metrics.json; None on any failure of it."""
        cfg = self.cfg
        workdir = os.path.join(self.work, "report")
        guard_path = os.path.join(self.work, "guard-report.json")
        os.makedirs(workdir, mode=0o700, exist_ok=True)
        write_json(os.path.join(workdir, "metrics.json"), metrics)
        try:
            write_json(guard_path, {
                "write_dirs": [workdir], "write_repos": [],
                "public_repos": self._runner().public_repos(),
                "deny_patterns": private_patterns(cfg), "allowed_labels": [],
                "dry_run": False})
            prompt = render_prompt(workdir, cfg.limits.weekly_suggestions)
            result = session.run_session(
                self.deps.runner, cfg, prompt=prompt, workdir=workdir, tools=REPORT_TOOLS,
                gh_token=None, guard_cfg_path=guard_path, add_dirs=[])
        except (session.SessionError, ValueError) as exc:
            logger.error("the report session was refused: %s", error_text(exc))
            return None
        self.report_sessions += 1
        # Read both files now: nothing the session leaves is read after the
        # proposal sessions have started.
        text = _read_file(os.path.join(workdir, "report.md"))
        raw = _read_file(os.path.join(workdir, "suggestions.json"))
        if not result.ok:
            logger.warning("the report session ended rc!=0 (timed out: %s)", result.timed_out)
            return None
        parsed = parse_report(text)
        if parsed is None:
            logger.warning("report.md has no summary")
            return None
        self.report_kind = "model"
        return Report(parsed[0], parsed[1],
                      parse_suggestions(raw, cfg.limits.weekly_suggestions))

    def _runner(self) -> ProposalRunner:
        return ProposalRunner(self.cfg, self.deps, self.gh, self.state, self.now, self.work,
                              self.outcome, self.code_dirs, self.trees)

    # -- suggestions --------------------------------------------------------

    def _suggest(self, entries: List[dict], metrics: dict) -> List[Item]:
        cfg, state, out = self.cfg, self.state, self.outcome
        self.suggestion_count = len(entries)
        projects = {r["repo"]: (r["project"] or r["repo"]) for r in metrics["repos"]}
        public = set(self._runner().public_repos())
        patterns = private_patterns(cfg)
        findings: Dict[str, Finding] = {}  # key -> finding, for the configured repos
        order: List[Tuple[str, Optional[Finding]]] = []  # (how to show it, finding)
        for e in entries:
            key = proposals.SUGGESTION_PREFIX + "%s:%s" % (e["repo"], e["slug"])
            finding = Finding(key=key, kind="suggestion", project=projects.get(e["repo"], ""),
                              repo=e["repo"], title=e["title"], detail=e["rationale"], url="",
                              needs_proposal=True)
            if e["kind"] == "config":
                order.append(("config", finding))
            elif e["repo"] not in projects:
                logger.info("suggestion %s names a repo that is not configured",
                            guard.mask_tokens(key))
                order.append(("plain", finding))
            else:
                rec = state.findings.get(key)
                if rec is not None and rec.status in ("declined", "expired"):
                    logger.info("suggestion %s was %s before; dropped", guard.mask_tokens(key),
                                rec.status)
                    continue
                hit = None
                if e["repo"] in public:
                    hit = guard.scan_public(
                        "\n".join((e["title"], e["rationale"], e["slug"])), patterns)
                if hit:
                    logger.warning("suggestion %s names private detail (pattern %s); not proposed",
                                   guard.mask_tokens(key), hit)
                    order.append(("plain", finding))
                    continue
                findings[key] = finding
                order.append(("code", finding))
        marked: Dict[str, Dict[str, int]] = {}
        unreadable = set()
        for repo in dict.fromkeys(f.repo for f in findings.values()):
            try:
                marked[repo] = self.gh.marked_issues(repo, cfg.session_app.login)
            except GhError as exc:
                logger.warning("cannot list the marked issues of %s: %s", repo, error_text(exc))
                unreadable.add(repo)
        plannable = [f for f in findings.values() if f.repo not in unreadable
                     and not (state.findings.get(f.key) and state.findings[f.key].issue)]
        # A suggestion whose draft failed its review waits; it still shows in the message.
        plannable, waiting = proposals.drop_waiting(plannable, state, self.now, cfg.timezone)
        if waiting:
            logger.info("waiting after a failed review: %s",
                        guard.mask_tokens(", ".join(f.key for f in waiting)))
        actions, deferred, _held, stuck = proposals.plan_actions(
            plannable, state, marked, {}, state.created_today(self.now, cfg.timezone),
            cfg.limits.new_proposals_per_day, retry_limit=cfg.limits.retry_limit, now=self.now)
        codes = {f.key: "deferred" for f in deferred}
        codes.update({f.key: "create-stuck" for f in stuck})
        failed_fetches: List[str] = []
        if actions:
            runner = self._runner()
            failed_fetches = runner.fetch_sources(a.repo for a in actions)
            runner.run(actions, extra_private=[
                os.path.join(self.work, "report"), os.path.join(self.work, "guard-report.json")])
        # A failed create is not retried by itself; a later weekly report may suggest it again.
        codes.update({k: "create-failed" if v in ("create-retry", "create-stuck") else v
                      for k, v in out.states.items()})
        items = []
        for how, finding in order:
            if how == "config":
                items.append(Item("suggestion_config", finding.project, finding))
            elif how == "plain" or finding.repo in unreadable:
                items.append(Item("suggestion", finding.project, finding))
            else:
                rec = state.findings.get(finding.key)
                item = make_item(finding, rec.issue if rec else None, codes.get(finding.key),
                                 note=out.root_notes.get(finding.key))
                if item is not None:
                    items.append(item)
        items.extend(Item("fetch_failed", repo, stage="source") for repo in failed_fetches)
        return items

    # -- messages -----------------------------------------------------------

    def _range_label(self) -> str:
        cfg = self.cfg
        since = self.now - datetime.timedelta(days=cfg.limits.weekly_window_days)
        return messages.range_label(since, self.now, cfg.timezone)

    def _texts(self, metrics: dict, report: Optional[Report], items: List[Item]):
        cfg, out = self.cfg, self.outcome
        label = self._range_label()
        extra = []
        if report is None:
            extra.append(messages.WEEKLY_MODEL_FAILED)
        if out.session_error:
            extra.append(messages.sessions_stopped(out.session_error))
        summary = report.summary if report else messages.weekly_fallback_lines(metrics)
        root, moved = messages.weekly_root(label, summary, items, extra,
                                           cfg.limits.root_message_lines)
        return root, messages.weekly_details(moved, report.details if report else [])

    def _print(self, metrics: dict) -> None:
        root, _ = messages.weekly_root(self._range_label(),
                                       messages.weekly_fallback_lines(metrics), [], [],
                                       self.cfg.limits.root_message_lines)
        print(root)
        print("---")
        print("\n".join(self.expired))
        print("---")
        print(json.dumps(metrics, indent=1, sort_keys=True))

    def _post(self, metrics: dict, report: Optional[Report], items: List[Item]) -> None:
        root, details = self._texts(metrics, report, items)
        channel = self.cfg.slack.channel
        self.root_ts = self.slack.post(channel, root)
        for ref in self.outcome.created_refs:
            self.state.threads[ref] = self.root_ts
        if details:
            self.slack.post(channel, details, thread_ts=self.root_ts)
        for _ref, text in self.outcome.thread_notes:
            self.slack.post(channel, text, thread_ts=self.root_ts)


def run_weekly(cfg, deps: Deps, now: datetime.datetime, dry_run: bool) -> int:
    run = _Run(cfg, deps, now, dry_run)
    if dry_run:
        return run.execute()
    try:
        with run.store.lock(cfg.limits.lock_wait_seconds):
            return run.execute()
    except LockTimeout as exc:
        logger.error("another inspector run holds the lock: %s", exc)
        return EXIT_LOCK_TIMEOUT
