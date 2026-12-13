"""Headless model session: mint the per-repo GitHub token, run the launcher."""
import dataclasses
import json
import logging
import os
import posixpath
import shlex
import sys
from typing import List, Optional

from . import guard, slack

logger = logging.getLogger("inspector.session")

PROPOSAL_TOOLS = "Bash,Read,Write,Edit,Glob,Grep,Skill"
OUTPUT_FILE = "session-output.txt"
TAIL_LINES = 40
TOKEN_TIMEOUT = 60
TOKEN_PERMISSIONS = '{"issues":"write","metadata":"read"}'
# The model session only reads GitHub; the inspector program writes with TOKEN_PERMISSIONS.
SESSION_PERMISSIONS = '{"issues":"read","metadata":"read"}'
# One Bash call may run a review panel (up to 900 s), so the default 120 s is too short.
BASH_TIMEOUT_MS = "1200000"
CC_USER = "adt-inspector"
SESSION_SHELL = "/bin/bash"
# The guard judges these tools; the matcher names the ones no tool list has
# yet, so that adding one later cannot bypass the guard.
WRITE_TOOLS = ("Bash", "Write", "Edit", "MultiEdit", "NotebookEdit")
HOOK_MATCHER = "|".join(WRITE_TOOLS)
GUARD_HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "guard_hook.py")
_TIMEOUT_RC = 124
_UNSAFE_HOMES = ("/", "/dev", "/proc")
# gh resolves a repository named without a host through GH_HOST and GH_REPO,
# and the enterprise tokens authenticate on such a host; a session works on
# github.com only.
GH_HOST_NAMES = ("GH_HOST", "GH_REPO", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")


class SessionError(Exception):
    """Message is a short code; it never carries a token or command output."""


@dataclasses.dataclass(frozen=True)
class SessionOutcome:
    ok: bool
    timed_out: bool
    output_tail: str


def mint_token(runner, app, repo: str, permissions: str = TOKEN_PERMISSIONS) -> str:
    owner, _, name = repo.partition("/")
    res = runner.run(
        ["bash", "-c", 'source "$1" && get_gh_app_token "$2" "$3" "$4" "$5" "$6"', "_",
         app.token_script, app.app_id, app.pem_path, owner, name, permissions],
        timeout=TOKEN_TIMEOUT)
    token = res.stdout.strip() if res.returncode == 0 else ""
    if not token:
        raise SessionError("token_mint_failed")
    slack.register_secret(token)
    return token


def _inside(path: str, directory: str) -> bool:
    path, directory = os.path.realpath(path), os.path.realpath(directory)
    return path == directory or path.startswith(directory.rstrip(os.sep) + os.sep)


def _check_home(home: Optional[str]) -> None:
    if not home or not os.path.isabs(home):
        raise SessionError("bad_home")
    for candidate in (posixpath.normpath(home), os.path.realpath(home)):
        for root in _UNSAFE_HOMES:
            if candidate == root or (root != "/" and candidate.startswith(root + "/")):
                raise SessionError("bad_home")


def _session_env(cfg, gh_token: Optional[str]) -> dict:
    env = dict(os.environ)
    _check_home(env.get("HOME"))
    names, prefixes = guard.configuring_names()
    for name in list(env):
        if name in names or name.startswith(prefixes):
            del env[name]
    assert not CC_USER.startswith("autonomous-")
    env.pop("CC_USAGE", None)
    env.pop("GITHUB_TOKEN", None)
    for name in GH_HOST_NAMES:
        env.pop(name, None)
    env["CC_PROJECT"] = cfg.model.cc_project
    env["CC_USER"] = CC_USER
    if gh_token:
        env["GH_TOKEN"] = gh_token
    else:
        env.pop("GH_TOKEN", None)
    env["BASH_DEFAULT_TIMEOUT_MS"] = BASH_TIMEOUT_MS
    env["BASH_MAX_TIMEOUT_MS"] = BASH_TIMEOUT_MS
    env["CLAUDE_CODE_SHELL"] = SESSION_SHELL
    env["SHELL"] = SESSION_SHELL
    return env


def _tail(text: str) -> str:
    return "\n".join(text.splitlines()[-TAIL_LINES:])


def _check_tools(tools) -> None:
    """tools must be a comma-separated list of tool names. An empty name or
    one with whitespace in it is refused, and so is `default`, which gives the
    session every built-in tool."""
    if not isinstance(tools, str) or not tools:
        raise ValueError("tools must be a non-empty comma-separated list of tool names")
    for name in tools.split(","):
        if not name or any(c.isspace() for c in name) or name.lower() == "default":
            raise ValueError("tools %r is not a comma-separated list of tool names" % tools)


def run_session(runner, cfg, *, prompt: str, workdir: str, tools: str,
                gh_token: Optional[str], guard_cfg_path: str,
                add_dirs: List[str]) -> SessionOutcome:
    """Run one headless session in workdir. Every session runs under the
    guard, so a guard config outside its directories is required."""
    if guard_cfg_path is None:
        raise ValueError("every session needs a guard config")
    _check_tools(tools)
    for directory in [workdir] + list(add_dirs):
        if _inside(guard_cfg_path, directory):
            raise ValueError("the guard config must be outside the session's directories")
    env = _session_env(cfg, gh_token)
    argv = list(cfg.model.launcher) + [
        "-p", prompt, "--model", cfg.model.model, "--output-format", "text",
        "--no-session-persistence", "--strict-mcp-config",
        "--permission-mode", "bypassPermissions", "--tools", tools]
    command = shlex.join([sys.executable, "-I", GUARD_HOOK, os.path.abspath(guard_cfg_path)])
    argv += ["--settings", json.dumps({"hooks": {"PreToolUse": [
        {"matcher": HOOK_MATCHER, "hooks": [{"type": "command", "command": command}]}]}})]
    for directory in add_dirs:
        argv += ["--add-dir", directory]
    out_path = os.path.join(workdir, OUTPUT_FILE)
    res = runner.run(argv, timeout=cfg.limits.session_timeout_seconds, env=env,
                     cwd=workdir, stdout_path=out_path)
    try:
        with open(out_path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        text = ""
    tail = _tail(text) or _tail(res.stderr or "")
    tail = slack.redact(tail)
    logger.info("session finished rc=%d; output tail:\n%s", res.returncode, tail)
    return SessionOutcome(ok=res.returncode == 0,
                          timed_out=res.returncode == _TIMEOUT_RC, output_tail=tail)
