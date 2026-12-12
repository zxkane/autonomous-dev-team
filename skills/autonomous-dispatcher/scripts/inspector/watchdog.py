"""The watchdog: is the daily job still succeeding on the inspector host?

It runs hourly on a second host. Over AWS SSM it reads the modification time
of the daily job's last-success file, and alerts the Slack channel when that
file is stale, missing or unreadable, or when its time lies more than
CLOCK_SKEW_SECONDS ahead of this host's clock (the two hosts' clocks differ).
One alert per situation; it is repeated only after `realert_hours`, and the
alert state is cleared on recovery.
"""
import datetime
import json
import logging
import os
import re
import shlex
from typing import Optional, Tuple, Union

from . import jobs, messages, slack
from .cli import EXIT_FAILURE, EXIT_OK
from .runner import Deps

logger = logging.getLogger("inspector.watchdog")

LOG_FILE = os.path.join("logs", "watchdog.log")
STATE_FILE = "watchdog.json"
SSM_TIMEOUT = 60
POLL_INTERVAL = 5
POLL_LIMIT = 24  # 24 polls, 5 s apart: the 120 s the SSM answer may take
PENDING = ("Pending", "InProgress", "Delayed")
# How far the last success may lie ahead of this host's clock and still count as
# fresh; further ahead, the two hosts' clocks differ, and fresh would clear an
# alert while the inspector may have stopped.
CLOCK_SKEW_SECONDS = 600

# situation kinds
FRESH, STALE, MISSING, UNREACHABLE = "fresh", "stale", "missing", "unreachable"
FUTURE = "future"
READ = "read"  # _read_epoch got an epoch; _situation decides fresh, stale or future


def configure_logging(cfg, dry_run: bool) -> None:
    jobs.configure_logging(cfg, dry_run, LOG_FILE)


def _first_line(text: str) -> str:
    lines = text.strip().splitlines()
    return jobs.short_text(lines[0] if lines else "")


def _aws(deps: Deps, argv):
    """One aws call; (result, None) or (None, the unreachable text)."""
    try:
        res = deps.runner.run(argv, timeout=SSM_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - reported as unreachable
        return None, jobs.error_text(exc)
    return res, None


def _read_epoch(cfg, deps: Deps) -> Tuple[str, Union[int, str, None]]:
    """Ask the target host for the file's mtime through SSM.

    Returns (READ, epoch), (MISSING, None) when the file does not exist, or
    (UNREACHABLE, text)."""
    w = cfg.watchdog
    command = "stat -c %Y " + shlex.quote(w.last_success_path)
    res, err = _aws(deps, [
        "aws", "ssm", "send-command", "--region", w.target_region,
        "--instance-ids", w.target_instance_id, "--document-name", "AWS-RunShellScript",
        "--parameters", json.dumps({"commands": [command]}),
        "--query", "Command.CommandId", "--output", "text"])
    if err is not None:
        return UNREACHABLE, err
    command_id = res.stdout.strip()
    if res.returncode != 0 or not command_id:
        return UNREACHABLE, (_first_line(res.stderr) or
                             ("exit %d" % res.returncode if res.returncode else "no command id"))
    for _ in range(POLL_LIMIT):
        deps.sleep(POLL_INTERVAL)
        res, err = _aws(deps, [
            "aws", "ssm", "get-command-invocation", "--region", w.target_region,
            "--command-id", command_id, "--instance-id", w.target_instance_id,
            "--output", "json"])
        if err is not None:
            return UNREACHABLE, err
        if res.returncode != 0:
            if "InvocationDoesNotExist" in res.stderr:
                continue  # the invocation is not visible yet
            return UNREACHABLE, _first_line(res.stderr) or "exit %d" % res.returncode
        try:
            data = json.loads(res.stdout)
            status = data["Status"]
            code = data.get("ResponseCode")
            out = data.get("StandardOutputContent") or ""
            if not isinstance(status, str) or not isinstance(out, str):
                raise TypeError("fields")
        except (ValueError, KeyError, TypeError, AttributeError):
            return UNREACHABLE, "bad response"
        if status in PENDING:
            continue
        if status == "Success":
            out = out.strip()
            if re.fullmatch(r"[0-9]{1,15}", out):
                return READ, int(out)
            return UNREACHABLE, "bad output"
        if status == "Failed" and code == 1:
            return MISSING, None  # stat itself failed: no such file
        return UNREACHABLE, jobs.short_text(status)
    return UNREACHABLE, "timeout"


def _situation(cfg, deps: Deps, now: datetime.datetime, limit: float):
    """(kind, key, text): text is None when there is nothing to report."""
    label = cfg.watchdog.target_label
    kind, value = _read_epoch(cfg, deps)
    if kind == UNREACHABLE:
        return UNREACHABLE, UNREACHABLE, messages.watchdog_unreachable(value, label)
    if kind == MISSING:
        return MISSING, MISSING, messages.watchdog_missing(label)
    if value - now.timestamp() > CLOCK_SKEW_SECONDS:
        return (FUTURE, "%s:%d" % (FUTURE, value),
                messages.watchdog_future(_time_text(cfg, value), label))
    hours = (now.timestamp() - value) / 3600
    if hours <= limit:
        return FRESH, None, None
    return STALE, str(value), messages.watchdog_stale(int(hours), _time_text(cfg, value), label)


def _time_text(cfg, value: int) -> str:
    """The epoch as a local time label, or as the number when no date holds it
    (_read_epoch accepts up to 15 digits; datetime ends with the year 9999)."""
    try:
        last = datetime.datetime.fromtimestamp(value, tz=datetime.timezone.utc)
        return messages.time_label(last, cfg.timezone)
    except (OverflowError, ValueError, OSError):
        return str(value)


def _load_alert(path: str) -> Optional[Tuple[str, datetime.datetime]]:
    """The stored (key, time), or None for no file or one that cannot be used."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        key, at = data["alerted_for"], datetime.datetime.fromisoformat(data["alerted_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(key, str) or at.tzinfo is None:
        return None
    return key, at


def _suppressed(stored, key: str, now: datetime.datetime, realert_hours: float) -> bool:
    return (stored is not None and stored[0] == key
            and now - stored[1] < datetime.timedelta(hours=realert_hours))


def _post(cfg, deps: Deps, text: str) -> None:
    token = slack.read_token(deps.runner, cfg.slack.token_ssm_parameter,
                             cfg.slack.token_ssm_region)
    slack.Slack(token, deps.http_post).post(cfg.slack.channel, text)


def run_watchdog(cfg, deps: Deps, now: datetime.datetime,
                 stale_hours: Optional[float] = None, dry_run: bool = False) -> int:
    limit = cfg.watchdog.stale_hours if stale_hours is None else stale_hours
    path = os.path.join(cfg.state_dir, STATE_FILE)
    kind, key, text = _situation(cfg, deps, now, limit)
    if text is None:
        logger.info("the last success is fresh")
        if dry_run:
            print("watchdog: fresh, nothing to report")
        else:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                # A surviving record would silence the next episode.
                logger.error("cannot clear the alert state: %s", jobs.error_text(exc))
                return EXIT_FAILURE
        return EXIT_OK
    if _suppressed(_load_alert(path), key, now, cfg.watchdog.realert_hours):
        logger.info("%s: already alerted for this situation", kind)
        if dry_run:
            print("watchdog: %s, already alerted for this situation" % kind)
        return EXIT_OK
    if dry_run:
        print("watchdog: %s, would post: %s" % (kind, text))
        return EXIT_OK
    try:
        _post(cfg, deps, text)
    except Exception as exc:  # noqa: BLE001 - the next hourly run tries again
        logger.error("watchdog alert (%s) failed: %s", kind, jobs.error_text(exc))
        return EXIT_FAILURE
    try:
        jobs.write_json(path, {"alerted_for": key, "alerted_at": now.isoformat()})
    except Exception as exc:  # noqa: BLE001 - the next run alerts again
        logger.error("watchdog alert (%s) posted; cannot record it: %s", kind,
                     jobs.error_text(exc))
        return EXIT_FAILURE
    logger.warning("alerted: %s", kind)
    return EXIT_OK
