#!/usr/bin/env python3
"""PreToolUse hook for the inspector's model sessions.

    python3 -I guard_hook.py <guard-config.json>

Reads Claude Code's PreToolUse JSON on stdin and asks guard.decide. A denied
call prints the deny JSON on stdout and an allowed one prints nothing; both
exit 0. Every error (bad input, an unreadable config, a bug in the guard) is a
deny. The guard models bash, and Claude Code runs a Bash call in the shell it
detects, so a Bash call is denied unless this process's CLAUDE_CODE_SHELL is
an absolute path to bash (R28.2). Each decision is appended to
<first write_dir>/guard.log, best effort, with GitHub tokens and this
process's GH_TOKEN replaced by ***.

-I drops the script directory from sys.path, so the parent directory (the one
that contains the `inspector` package) is inserted explicitly.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from inspector import guard  # noqa: E402
except Exception as exc:  # a broken guard module must still deny
    guard = None
    _IMPORT_ERROR = type(exc).__name__

LOG_NAME = "guard.log"
SUBJECT_LIMIT = 500
NOT_BASH = "this session's shell is not bash; the guard can only judge bash commands"


def deny_json(reason):
    return json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}, separators=(",", ":"))


def _subject(tool_input):
    """The command or path the decision is about; never file contents."""
    if isinstance(tool_input, dict):
        for key in ("command", "file_path", "notebook_path"):
            if isinstance(tool_input.get(key), str):
                return tool_input[key]
    return ""


def _bash_session():
    shell = os.environ.get("CLAUDE_CODE_SHELL", "")
    return os.path.isabs(shell) and os.path.basename(shell) == "bash"


def main(argv):
    cfg, tool, subject = None, "", ""
    token = os.environ.get("GH_TOKEN", "").strip()
    secrets = (token,) if token else ()
    try:
        if guard is None:
            raise ImportError(_IMPORT_ERROR)
        if len(argv) != 1:
            raise ValueError("usage: guard_hook.py <guard-config.json>")
        cfg = guard.load(argv[0])
        payload = json.loads(sys.stdin.buffer.read())
        if not isinstance(payload, dict) or not isinstance(payload.get("tool_name"), str):
            raise ValueError("the hook input has no tool_name")
        tool, tool_input, cwd = payload["tool_name"], payload.get("tool_input"), payload.get("cwd")
        subject = _subject(tool_input)
        if tool == "Bash" and not _bash_session():
            allow, reason = False, NOT_BASH
        else:
            allow, reason = guard.decide(tool, tool_input, cfg, secrets=secrets,
                                         cwd=cwd if isinstance(cwd, str) else None)
    except Exception as exc:
        allow = False
        reason = "the guard hook failed (%s), so the call is denied" % type(exc).__name__
    if cfg is not None:
        try:
            # Mask before cutting, so no part of a token survives the cut.
            guard.append_log(os.path.join(cfg.write_dirs[0], LOG_NAME), {
                "tool": tool, "allow": allow, "reason": guard.mask_tokens(reason, secrets),
                "subject": guard.mask_tokens(subject, secrets)[:SUBJECT_LIMIT]})
        except Exception as exc:  # best effort: the decision stands
            print("guard_hook: cannot write %s (%s)" % (LOG_NAME, type(exc).__name__),
                  file=sys.stderr)
    if not allow:
        print(deny_json(reason))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception:
        # main() turns every error into a deny, so this means stdout failed.
        # Exit 2 makes Claude Code block the call instead of running it.
        print("guard_hook: unexpected failure; the call is blocked", file=sys.stderr)
        sys.exit(2)
