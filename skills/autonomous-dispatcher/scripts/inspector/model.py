"""Data model shared across the inspector."""
import dataclasses
import datetime
from typing import FrozenSet, List, Optional, Tuple


@dataclasses.dataclass(frozen=True)
class Project:
    id: str
    repo: str
    public: bool
    local_dir: str
    tick_log: str
    cron_marker: str
    metrics_path: Optional[str] = None
    exclude_head_prefixes: List[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass(frozen=True)
class Limits:
    new_proposals_per_day: int = 3
    idle_hours: int = 6
    tick_fresh_minutes: int = 15
    proposal_expiry_days: int = 14
    cve_reraise_days: int = 30
    root_message_lines: int = 10
    weekly_suggestions: int = 3
    weekly_window_days: int = 7
    session_timeout_seconds: int = 1800
    lock_wait_seconds: int = 7200
    retry_limit: int = 2


OBSERVED_KINDS = ("ci", "stalled", "idle", "dispatcher", "cve")
LEDGER_KINDS = ("cveissue", "suggestion")


@dataclasses.dataclass(frozen=True)
class Finding:
    key: str
    kind: str
    project: str
    repo: str
    title: str
    detail: str
    url: str
    severity: Optional[str] = None
    ids: FrozenSet[str] = frozenset()
    needs_proposal: bool = False
    hours: Optional[int] = None  # idle findings: whole hours since last activity


@dataclasses.dataclass(frozen=True)
class IssueStatus:
    """Close state of one issue, as the GitHub client reports it."""
    state: str  # "OPEN" | "CLOSED"
    state_reason: Optional[str]  # "COMPLETED" | "NOT_PLANNED" | None
    labels: Tuple[str, ...] = ()
    last_edited_at: Optional[datetime.datetime] = None
    created_at: Optional[datetime.datetime] = None
