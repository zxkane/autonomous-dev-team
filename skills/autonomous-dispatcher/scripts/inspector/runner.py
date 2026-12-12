"""Subprocess seam: every external command goes through a Runner."""
import dataclasses
import datetime
import os
import signal
import subprocess
import time
from typing import Callable, Dict, List, Optional

TIMEOUT_RC = 124
NOT_FOUND_RC = 127


@dataclasses.dataclass(frozen=True)
class Result:
    returncode: int
    stdout: str
    stderr: str


class Runner:
    """Interface; SubprocessRunner is the real one, tests use fakes.FakeRunner."""

    def run(self, argv: List[str], *, input: Optional[str] = None,
            timeout: Optional[float] = None,
            env: Optional[Dict[str, str]] = None, cwd: Optional[str] = None,
            stdout_path: Optional[str] = None) -> Result:
        raise NotImplementedError


@dataclasses.dataclass(frozen=True)
class Deps:
    """What a job needs from the outside: the subprocess seam, the HTTP post
    function for Slack, a clock returning a tz-aware time, and the sleep
    function the watchdog polls with (daily and weekly ignore it)."""
    runner: Runner
    http_post: Callable
    clock: Callable[[], datetime.datetime]
    sleep: Callable[[float], None] = time.sleep


class SubprocessRunner(Runner):
    """Runs argv in its own session; on timeout SIGTERM the group, then SIGKILL.

    env, when given, replaces the environment entirely. stdout_path redirects
    stdout to that file (Result.stdout is then empty).
    """

    def __init__(self, kill_grace: float = 10.0):
        self.kill_grace = kill_grace

    def run(self, argv, *, input=None, timeout=None, env=None, cwd=None,
            stdout_path=None):
        out_fh = open(stdout_path, "wb") if stdout_path else None
        try:
            try:
                proc = subprocess.Popen(
                    list(argv), stdin=subprocess.PIPE,
                    stdout=out_fh if out_fh else subprocess.PIPE,
                    stderr=subprocess.PIPE, env=env, cwd=cwd,
                    start_new_session=True)
            except OSError as exc:
                return Result(NOT_FOUND_RC, "", "cannot run %s: %s" % (argv[0], exc))
            data = input.encode("utf-8") if input is not None else None
            try:
                out, err = proc.communicate(data, timeout=timeout)
                rc = proc.returncode
            except subprocess.TimeoutExpired:
                out, err = self._terminate(proc)
                rc = TIMEOUT_RC
        finally:
            if out_fh:
                out_fh.close()
        return Result(rc, _text(out), _text(err))

    def _terminate(self, proc):
        _signal_group(proc, signal.SIGTERM)
        try:
            return proc.communicate(timeout=self.kill_grace)
        except subprocess.TimeoutExpired:
            _signal_group(proc, signal.SIGKILL)
        try:
            return proc.communicate(timeout=self.kill_grace)
        except subprocess.TimeoutExpired:
            # A grandchild that left the group still holds a pipe: stop waiting
            # for end-of-file, drop the pipes and reap the child.
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
            try:
                proc.wait(timeout=self.kill_grace)
            except subprocess.TimeoutExpired:
                pass
            return b"", b""


def _signal_group(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _text(b):
    return b.decode("utf-8", "replace") if b else ""
