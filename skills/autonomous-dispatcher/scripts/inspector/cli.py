"""Command line: config-check, daily, weekly, watchdog."""
import argparse
import datetime
import math
import sys
from typing import Callable, Dict, List, Optional

from . import config as config_mod

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CONFIG = 2
EXIT_LOCK_TIMEOUT = 75

def _deps():
    """The real collaborators: subprocesses, Slack over HTTPS, the UTC clock."""
    from . import slack
    from .runner import Deps, SubprocessRunner

    def clock() -> datetime.datetime:
        return datetime.datetime.now(datetime.timezone.utc)

    return Deps(SubprocessRunner(), slack.urllib_post, clock)


def _daily(cfg: config_mod.Config, args: argparse.Namespace) -> int:
    from . import daily

    daily.configure_logging(cfg, args.dry_run)
    deps = _deps()
    return daily.run_daily(cfg, deps, deps.clock(), args.dry_run)


def _weekly(cfg: config_mod.Config, args: argparse.Namespace) -> int:
    from . import weekly

    weekly.configure_logging(cfg, args.dry_run)
    deps = _deps()
    return weekly.run_weekly(cfg, deps, deps.clock(), args.dry_run)


def _watchdog(cfg: config_mod.Config, args: argparse.Namespace) -> int:
    from . import watchdog

    watchdog.configure_logging(cfg, args.dry_run)
    deps = _deps()
    return watchdog.run_watchdog(cfg, deps, deps.clock(), args.stale_hours, args.dry_run)


# job name -> handler(cfg, args) -> exit code; one for every job in config.JOBS.
HANDLERS: Dict[str, Callable[[config_mod.Config, argparse.Namespace], int]] = {
    "daily": _daily,
    "weekly": _weekly,
    "watchdog": _watchdog,
}


def _positive_hours(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("%r is not a number" % text) from None
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("must be a finite number greater than 0, not %r" % text)
    return value


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="inspector")
    sub = p.add_subparsers(dest="command", required=True)

    chk = sub.add_parser("config-check", help="validate the config for a job; print state_dir")
    chk.add_argument("--config", required=True)
    chk.add_argument("--job", required=True, choices=config_mod.JOBS)

    for name in ("daily", "weekly"):
        s = sub.add_parser(name)
        s.add_argument("--config", required=True)
        s.add_argument("--dry-run", action="store_true")

    wd = sub.add_parser("watchdog")
    wd.add_argument("--config", required=True)
    wd.add_argument("--stale-hours", type=_positive_hours, default=None)
    wd.add_argument("--dry-run", action="store_true")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = _parser().parse_args(argv)
    job = args.job if args.command == "config-check" else args.command
    try:
        cfg = config_mod.load_config(args.config)
        cfg.require(job)
    except config_mod.ConfigError as exc:
        print("config error: %s" % exc, file=sys.stderr)
        return EXIT_CONFIG
    if args.command == "config-check":
        print(cfg.state_dir)
        return EXIT_OK
    return HANDLERS[job](cfg, args)
