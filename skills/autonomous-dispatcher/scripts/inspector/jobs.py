"""What the daily and the weekly job share: run logs and work directories."""
import datetime
import logging
import os
import shutil

from . import slack

WORK_KEEP = datetime.timedelta(days=7)
WORK_STAMP = "%Y%m%dT%H%M%SZ"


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
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        handlers.append(logging.FileHandler(path, encoding="utf-8"))
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    for handler in handlers:
        handler.setFormatter(fmt)
        handler.addFilter(slack.Redactor())
        root.addHandler(handler)


def work_path(cfg, now: datetime.datetime) -> str:
    return os.path.join(cfg.state_dir, "work",
                        now.astimezone(datetime.timezone.utc).strftime(WORK_STAMP))


def prune_work(cfg, now: datetime.datetime) -> None:
    """Remove work directories (named by their start time) older than WORK_KEEP."""
    root = os.path.join(cfg.state_dir, "work")
    try:
        names = os.listdir(root)
    except FileNotFoundError:
        return
    for name in names:
        try:
            stamp = datetime.datetime.strptime(name, WORK_STAMP).replace(
                tzinfo=datetime.timezone.utc)
        except ValueError:
            continue
        if now - stamp > WORK_KEEP:
            shutil.rmtree(os.path.join(root, name), ignore_errors=True)
