"""What the jobs share: run logs, work directories, error text, JSON files."""
import contextlib
import datetime
import json
import logging
import os
import shutil
import tempfile
from typing import Optional

from . import slack

WORK_KEEP = datetime.timedelta(days=7)
WORK_STAMP = "%Y%m%dT%H%M%SZ"
ERROR_MAX = 200


def short_text(text: str) -> str:
    """`text` with registered secrets masked, cut to ERROR_MAX characters."""
    return slack.redact(text)[:ERROR_MAX]


def error_text(exc: BaseException) -> str:
    return short_text(str(exc) or type(exc).__name__)


def write_json(path: str, data) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=os.path.basename(path) + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), 0o600)
            json.dump(data, fh, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def log_path(cfg, log_file: str) -> str:
    return os.path.join(cfg.state_dir, log_file)


def configure_logging(cfg, dry_run: bool, log_file: str) -> None:
    """Log to stderr and, outside a dry run, to `log_file` under the state
    directory; every handler masks registered secrets."""
    root = logging.getLogger("inspector")
    root.setLevel(logging.INFO)
    handlers = [logging.StreamHandler()]
    if not dry_run:
        path = log_path(cfg, log_file)
        # makedirs applies `mode` to the leaf only, so the state dir is made on
        # its own to get 0700 whatever the umask (existing ones are left alone).
        os.makedirs(cfg.state_dir, mode=0o700, exist_ok=True)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        handlers.append(logging.FileHandler(path, encoding="utf-8"))
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    for handler in handlers:
        handler.setFormatter(fmt)
        handler.addFilter(slack.Redactor())
        root.addHandler(handler)


def make_work_dir(cfg, now: datetime.datetime) -> str:
    """Create this run's work directory, state_dir/work/<stamp> named by the
    run's start time, and return it. It is always a new directory: when that
    name is taken (a run that started in the same second and failed keeps its
    directory), the run gets <stamp>-<random> instead, so none of its
    sessions can come upon another run's files."""
    root = os.path.join(cfg.state_dir, "work")
    os.makedirs(root, mode=0o700, exist_ok=True)
    stamp = now.astimezone(datetime.timezone.utc).strftime(WORK_STAMP)
    path = os.path.join(root, stamp)
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        return tempfile.mkdtemp(prefix=stamp + "-", dir=root)
    return path


def _work_stamp(name: str) -> Optional[datetime.datetime]:
    """The start time a work directory's name carries (<stamp> or
    <stamp>-<suffix>), or None when the name is not one of those."""
    try:
        return datetime.datetime.strptime(name.partition("-")[0], WORK_STAMP).replace(
            tzinfo=datetime.timezone.utc)
    except ValueError:
        return None


def prune_work(cfg, now: datetime.datetime) -> None:
    """Remove work directories older than WORK_KEEP, aged by the start time
    in their names (see make_work_dir)."""
    root = os.path.join(cfg.state_dir, "work")
    try:
        names = os.listdir(root)
    except FileNotFoundError:
        return
    for name in names:
        stamp = _work_stamp(name)
        if stamp is not None and now - stamp > WORK_KEEP:
            shutil.rmtree(os.path.join(root, name), ignore_errors=True)
