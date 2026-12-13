"""Persistent inspector state: findings ledger, counters, run log, lock."""
import contextlib
import dataclasses
import datetime
import fcntl
import json
import os
import tempfile
import time
from typing import Dict, FrozenSet, Iterator, Optional, Tuple
from zoneinfo import ZoneInfo

STATE_FILE = "state.json"
RUNS_FILE = "runs.jsonl"
LAST_SUCCESS_FILE = "last-success"
LOCK_FILE = "lock"
STATUSES = ("active", "resolved", "declined", "expired")


class LockTimeout(Exception):
    """The state lock stayed busy for the whole timeout."""


@dataclasses.dataclass
class Record:
    kind: str
    project: str
    repo: str
    status: str
    first_seen: datetime.datetime
    last_seen: datetime.datetime
    status_changed: datetime.datetime
    posted: bool = False
    issue: Optional[str] = None  # "owner/repo#N"
    ids: FrozenSet[str] = frozenset()
    severity: Optional[str] = None
    title: str = ""


def _dump_record(r: Record) -> dict:
    d = dataclasses.asdict(r)
    for k in ("first_seen", "last_seen", "status_changed"):
        d[k] = d[k].isoformat()
    d["ids"] = sorted(r.ids)
    return d


def _load_record(d: dict) -> Record:
    d = dict(d)
    for k in ("first_seen", "last_seen", "status_changed"):
        d[k] = datetime.datetime.fromisoformat(d[k])
    d["ids"] = frozenset(d.get("ids") or ())
    return Record(**d)


@dataclasses.dataclass(frozen=True)
class ReviewFailure:
    """A draft that did not pass review: when, and the evidence ids it covered."""
    at: datetime.datetime
    ids: Tuple[str, ...] = ()


def local_day(now: datetime.datetime, tz_name: str) -> datetime.date:
    return now.astimezone(ZoneInfo(tz_name)).date()


class State:
    """findings: key -> Record; created: local date -> proposals created that
    day; threads: "owner/repo#N" -> Slack thread ts; attempts: key -> number
    of failed proposal creations or reviews; review_failures: key -> the last
    draft that did not pass review."""

    def __init__(self, findings=None, created=None, threads=None, attempts=None,
                 review_failures=None):
        self.findings: Dict[str, Record] = findings if findings is not None else {}
        self.created: Dict[str, int] = created if created is not None else {}
        self.threads: Dict[str, str] = threads if threads is not None else {}
        self.attempts: Dict[str, int] = attempts if attempts is not None else {}
        self.review_failures: Dict[str, ReviewFailure] = (
            review_failures if review_failures is not None else {})

    def detach_issue(self, ref: str) -> int:
        """Unbind every record from the issue `ref`: a cveissue record goes,
        the others keep their place with no issue. Threads stay, so a closing
        note still reaches the original thread. Returns the records handled."""
        n = 0
        for key in [k for k, r in self.findings.items() if r.issue == ref]:
            if self.findings[key].kind == "cveissue":
                del self.findings[key]
            else:
                self.findings[key].issue = None
            n += 1
        return n

    # reconcile never sets posted/issue; the daily flow does, through these.
    def mark_posted(self, key: str) -> None:
        self.findings[key].posted = True

    def set_issue(self, key: str, issue: str) -> None:
        self.findings[key].issue = issue

    @staticmethod
    def _day(now: datetime.datetime, tz_name: str) -> str:
        return local_day(now, tz_name).isoformat()

    def created_today(self, now: datetime.datetime, tz_name: str) -> int:
        return self.created.get(self._day(now, tz_name), 0)

    def add_created(self, now: datetime.datetime, tz_name: str, n: int = 1) -> None:
        day = self._day(now, tz_name)
        self.created[day] = self.created.get(day, 0) + n

    def to_json(self) -> dict:
        return {
            "findings": {k: _dump_record(r) for k, r in self.findings.items()},
            "created": self.created,
            "threads": self.threads,
            "attempts": self.attempts,
            "review_failures": {
                k: {"at": f.at.isoformat(), "ids": list(f.ids)}
                for k, f in self.review_failures.items()},
        }

    @classmethod
    def from_json(cls, d: dict) -> "State":
        failures = {
            k: ReviewFailure(datetime.datetime.fromisoformat(f["at"]), tuple(f.get("ids") or ()))
            for k, f in (d.get("review_failures") or {}).items()}
        return cls({k: _load_record(r) for k, r in d.get("findings", {}).items()},
                   dict(d.get("created", {})), dict(d.get("threads", {})),
                   dict(d.get("attempts", {})), failures)


class StateStore:
    def __init__(self, state_dir: str):
        self.dir = state_dir

    def _ensure_dir(self) -> None:
        os.makedirs(self.dir, mode=0o700, exist_ok=True)

    def _path(self, name: str) -> str:
        return os.path.join(self.dir, name)

    def load(self) -> State:
        try:
            with open(self._path(STATE_FILE), encoding="utf-8") as fh:
                return State.from_json(json.load(fh))
        except FileNotFoundError:
            return State()

    def _write_atomic(self, name: str, text: str) -> None:
        self._ensure_dir()
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=name + ".")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                os.fchmod(fh.fileno(), 0o600)
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path(name))
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def save(self, state: State) -> None:
        self._write_atomic(STATE_FILE, json.dumps(state.to_json(), indent=1, sort_keys=True) + "\n")

    def append_run(self, record: dict) -> None:
        self._ensure_dir()
        fd = os.open(self._path(RUNS_FILE), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")

    def write_last_success(self, now: datetime.datetime) -> None:
        self._write_atomic(LAST_SUCCESS_FILE, now.isoformat() + "\n")

    @contextlib.contextmanager
    def lock(self, timeout_s: float) -> Iterator[None]:
        """flock on a freshly opened descriptor, so two opens conflict even in
        one process."""
        self._ensure_dir()
        fd = os.open(self._path(LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            deadline = time.monotonic() + timeout_s
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise LockTimeout("state lock busy for %.1fs" % timeout_s)
                    time.sleep(0.05)
            yield
        finally:
            os.close(fd)  # closing releases the flock
