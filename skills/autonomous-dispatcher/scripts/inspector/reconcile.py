"""Decide which observed findings are posted and proposed, and keep the
ledger consistent with what GitHub and the collectors report."""
import dataclasses
import datetime
from typing import Dict, List, Optional, Set, Tuple

from .model import LEDGER_KINDS, Finding, IssueStatus, Limits
from .state import Record, State

SUGGESTION_TTL_DAYS = 7
RESOLVED_TTL_DAYS = 30


@dataclasses.dataclass
class Plan:
    post: List[Finding] = dataclasses.field(default_factory=list)
    propose: List[Finding] = dataclasses.field(default_factory=list)


def sync_issue_status(state: State, statuses: Dict[str, IssueStatus],
                      now: datetime.datetime) -> None:
    """Apply the close state of tracked issues ("owner/repo#N") to the ledger."""
    for key in list(state.findings):
        rec = state.findings[key]
        st = statuses.get(rec.issue) if rec.issue else None
        if st is None or st.state != "CLOSED":
            continue
        if rec.kind == "cveissue":
            del state.findings[key]
        elif st.state_reason == "NOT_PLANNED":
            if rec.status in ("active", "resolved"):
                # declined/expired keep their clock (the CVE re-raise measures from it)
                rec.status = "declined"
                rec.status_changed = now
        elif st.state_reason == "COMPLETED":
            rec.posted = False
            rec.issue = None
            if rec.status in ("declined", "expired"):
                rec.status, rec.status_changed = "resolved", now


def _find_record(state: State, f: Finding) -> Optional[str]:
    if f.key in state.findings:
        return f.key
    if f.kind == "cve" and f.ids:
        for key, rec in state.findings.items():
            if rec.kind == "cve" and rec.repo == f.repo and rec.ids & f.ids:
                return key
    return None


def reconcile(state: State, observed: List[Finding],
              collected: Set[Tuple[str, str]], now: datetime.datetime,
              limits: Limits) -> Plan:
    """Update state in place. Never sets posted or issue: the caller does that
    after a successful post / verified issue create. Plan.propose holds every
    active observed needs_proposal finding whose record has no issue yet; the
    retry limit is applied by the caller."""
    plan = Plan()
    seen: Set[str] = set()
    reraise = datetime.timedelta(days=limits.cve_reraise_days)
    for f in observed:
        key = _find_record(state, f)
        if key is None:
            key = f.key
            state.findings[key] = Record(
                kind=f.kind, project=f.project, repo=f.repo, status="active",
                first_seen=now, last_seen=now, status_changed=now,
                ids=f.ids, severity=f.severity, title=f.title)
        rec = state.findings[key]
        seen.add(key)
        ids = rec.ids | f.ids
        rec.ids, rec.severity, rec.title, rec.last_seen = ids, f.severity, f.title, now
        item = dataclasses.replace(f, key=key, ids=ids)
        if rec.status == "resolved":
            rec.status, rec.status_changed, rec.posted = "active", now, False
        elif rec.status in ("declined", "expired"):
            if rec.kind == "cve" and now - rec.status_changed >= reraise:
                rec.status, rec.status_changed, rec.posted, rec.issue = "active", now, False, None
            else:
                continue
        if not rec.posted and item.key not in {p.key for p in plan.post}:
            plan.post.append(item)
        if item.needs_proposal and rec.issue is None and item.key not in {p.key for p in plan.propose}:
            plan.propose.append(item)
    for key, rec in list(state.findings.items()):
        if key in seen:
            continue
        if rec.kind not in LEDGER_KINDS and rec.status == "active" \
                and (rec.project, rec.kind) in collected:
            rec.status, rec.status_changed = "resolved", now
        if rec.kind == "suggestion" and rec.issue is None \
                and now - rec.first_seen >= datetime.timedelta(days=SUGGESTION_TTL_DAYS):
            del state.findings[key]
        elif rec.status == "resolved" \
                and now - rec.status_changed >= datetime.timedelta(days=RESOLVED_TTL_DAYS):
            del state.findings[key]
    return plan
