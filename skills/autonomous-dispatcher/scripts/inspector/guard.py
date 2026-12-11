"""PreToolUse guard for the inspector's unattended model sessions.

The guard stops model mistakes; it is not a sandbox against a determined
adversary (host credentials stay readable, Bash redirections can write
anywhere, and scripts and interpreters are not inspected). The real boundary
is trusted input plus a per-repository, issues-only token. Whatever the guard
cannot judge statically it denies, with a reason the model can act on.

A Bash command is judged in four steps:

1. `_Scanner` reads the raw text the way bash does. Unquoted newlines become
   `;`; comments, line continuations, fd numbers and here-document bodies are
   dropped; punctuation inside quotes is protected from shlex; every expansion
   whose value is only known at run time becomes the marker `_DYN`. The bodies
   of `$(...)` and backticks are judged as commands too, wherever bash runs
   them: unquoted, inside double quotes, unquoted here-documents, `${...}` and
   `$((...))`, and inside the '...' that bash expands there; so are the bodies
   of `<(...)` and `>(...)` outside quotes, also in the parts of a `${...}`
   that bash expands like an unquoted word. A backtick body first loses the
   backslashes that bash removes at its place (`_BQ_PLAIN`). What bash rereads
   before it expands -- a `$'...'` or `$[...]` inside these, a line
   continuation inside `$`, `${...}` or `<(` -- is denied. Text that becomes
   no word must not name GH_TOKEN; a word may name it only as a literal
   argument of grep, egrep, fgrep, rg or git grep (R25).
2. `shlex` splits the flattened text into words and operators.
3. `_segments` cuts the words into simple commands at the separators and sets
   redirections aside with their targets.
4. `_judge_command` skips keywords and the wrappers (command, builtin, exec,
   env, nohup, timeout, time, nice, xargs), refuses the assignments that
   configure git through the environment (`_check_assignment`), and judges the
   command word: nested shells, eval, gh, git, find's -exec commands, launchers
   and privilege tools, and the forms that print the environment.

A call that runs gh issue create/comment/edit may run only a few other
commands (`_WRITE_CALL_COMMANDS`), and the text it posts must not carry a
GitHub token; no reason or log line repeats a token (`mask_tokens`).
"""
import dataclasses
import datetime
import json
import os
import re
import shlex
import stat
from typing import Dict, List, Optional, Sequence, Set, Tuple

# Text that the dispatcher reads as its own records. The session posts as the
# dispatcher's bot, so these must never appear in anything it writes.
RESERVED_MARKERS = (
    "review-verdict:",
    "dispatcher-token:",
    "adt-error-envelope:",
    "dispatcher-liveness-watchdog",
    "Agent Session Report",
    "Marking as stalled",
    "Review process appears to have crashed",
)

# Private details that must not reach a public repository, always applied
# together with the config's deny_patterns (R24, R24a, R24b). The built-ins are
# searched through _BUILTIN_SEARCH, case-insensitively except the Slack ID;
# deny_patterns are case-insensitive. Only the account ID is searched in a copy
# of the text whose GitHub Actions run and job IDs read N.
PUBLIC_PATTERNS = (
    r"issuecomment-\d+",
    r"\b\d{12}\b",
    r"arn:aws[\w-]*:[^\s]*:\d{12}:",
    r"[\w.+-]+@[a-z0-9][\w-]*(?:\.[\w-]+)*\.[a-z]{2,}\b",  # not pkg@1.2.3 or action@v4.1.0
    r"\b[CUW]0[A-Z0-9]{8,10}\b",  # upper case only: c0ffee1234 is a short commit SHA
    r"\bi-[0-9a-f]{8,17}\b",
)
_ACCOUNT_ID = PUBLIC_PATTERNS[1]
_BUILTIN_SEARCH = {pattern: re.compile(pattern, re.IGNORECASE) for pattern in PUBLIC_PATTERNS}
# The e-mail pattern backtracks quadratically on a long word. This search finds
# a match exactly when it does (one local-part character before the @ is
# enough) in linear time; scan_public still reports the pattern itself.
_BUILTIN_SEARCH[PUBLIC_PATTERNS[3]] = re.compile(
    r"[\w.+-]@[a-z0-9][\w-]*(?:\.[\w-]+)*\.[a-z]{2,}\b", re.IGNORECASE)
_BUILTIN_SEARCH[PUBLIC_PATTERNS[4]] = re.compile(PUBLIC_PATTERNS[4])
# A GitHub Actions run or job URL. Its run and job IDs are not account IDs; the
# owner, the repository and the attempt number may be (R24b).
_ACTIONS_URL = re.compile(r"(https://github\.com/[\w.-]+/[\w.-]+/actions/runs/)\d+"
                          r"((?:/attempts/\d+)?)(?:(/jobs?/)\d+)?", re.IGNORECASE)

# A GitHub token in any form; a gh write must not post one, and mask_tokens
# keeps it out of reasons and logs.
_GITHUB_TOKEN = re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})")

DRY_RUN_LOG = "guard-dry-run.log"

_FIELDS = ("write_dirs", "write_repos", "public_repos", "deny_patterns",
           "allowed_labels", "dry_run")
_MAX_DEPTH = 8
_MAX_BODY_BYTES = 1 << 20
# shlex is quadratic on long words; these bounds keep a decision well inside
# the hook timeout (whose expiry would not deny the call).
_MAX_COMMAND_CHARS = 1_000_000
_MAX_WORD_TEXT_CHARS = 100_000

# Scanner output markers, all in the Unicode private use area. _DYN stands for
# text the shell computes at run time; the others protect quoted punctuation,
# which shlex would otherwise return as operators.
_DYN = "\ue000"
_PUNCT = "();<>|&"
_PROTECTED = _PUNCT + "{}!"
_PROTECT = str.maketrans({c: chr(0xE001 + k) for k, c in enumerate(_PROTECTED)})
_RESTORE = str.maketrans({chr(0xE001 + k): c for k, c in enumerate(_PROTECTED)})
_RESERVED_CHARS = re.compile("[\ue000-\ue00f]")

_SEPARATORS = {";", ";;", ";&", ";;&", "&&", "||", "|", "|&", "&", "(", ")",
               "{", "}", "!"}
_REDIRECTS = {"<", ">", ">>", ">|", "<>", "<&", ">&", "&>", "&>>", "<<<", "<<"}
_OUTPUT_REDIRECTS = {">", ">>", ">|", "<>", "&>", "&>>", ">&"}
_OPERATORS = _SEPARATORS | _REDIRECTS

_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\[[^\]]*\])?\+?=")
_PARAM = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-]")
_SIMPLE_PARAM = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")
# What follows ${: an optional # (length) or ! (indirection), then the name.
_PARAM_HEAD = re.compile(r"[#!]?(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+|[@*#?$!-])")
_NAME_REST = re.compile(r"[A-Za-z0-9_]*")
_CONTINUED_PAREN = re.compile(r"(?:\\\n)+\(")
_HOME_PREFIX = re.compile("^" + _DYN + r"\$(?:HOME|\{HOME\})(?=/)")
_BRACE_EXPANSION = re.compile(r"\{[^{}]*(?:,|\.\.)[^{}]*\}")
_ENVIRON = re.compile(r"environb?(?![a-z])", re.IGNORECASE)
_GLOB = re.compile(r"[*?\[]")
_ISSUE_NUMBER = re.compile(r"[0-9]+")

_KEYWORDS = {"if", "then", "elif", "else", "fi", "while", "until", "do", "done",
             "esac", "in", "coproc"}
_NO_COMMAND_KEYWORDS = {"for", "select", "case"}
_SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "mksh", "ash"}
_SHELL_FLAGS = {"--login", "--noprofile", "--norc", "--posix", "--noediting",
                "--restricted", "--verbose", "--debugger", "--debug",
                "--dump-strings", "--dump-po-strings", "--pretty-print"}
_SHELL_VALUE_OPTIONS = {"--rcfile", "--init-file"}
# Commands that run another command with other privileges or in a way the
# guard does not follow; no session needs them.
_LAUNCHERS = {"sudo", "su", "doas", "setsid", "stdbuf", "unbuffer", "flock", "ionice",
              "chrt", "taskset", "watch", "script", "parallel", "runuser", "unshare",
              "nsenter", "chroot", "strace", "ltrace", "gdb", "busybox", "systemd-run",
              "ssh", "sg", "newgrp", "at", "batch", "expect", "tmux", "screen"}
# Interpreters (python, perl, node, ruby, awk, ...) are left alone on purpose:
# like scripts, the code they run is outside the guard's reach, and no rule
# here tries to recognize it.

_FIND_ACTIONS = {"-exec", "-execdir", "-ok", "-okdir"}
# ps options whose value is the next word (UNIX/GNU and BSD style).
_PS_UNIX_VALUES = set("CGgpqstuUoO")
_PS_LONG_VALUES = {"--format", "--sort", "--pid", "--ppid", "--quick-pid", "--sid",
                   "--tty", "--user", "--User", "--group", "--Group", "--cols",
                   "--columns", "--width", "--rows", "--lines"}
_PS_BSD_VALUES = set("oOpqtUk")
# The only other commands a Bash call that runs gh issue create/comment/edit
# may run: none of them can rewrite the body file after the guard read it.
_WRITE_CALL_COMMANDS = {"cd", "pushd", "popd", "pwd", "true", "false", "test", "[",
                        "echo", "printf", "cat", "head", "tail", "grep", "wc", "ls",
                        "sleep", "gh"}
_DUMPERS = {"printenv", "set", "export", "declare", "typeset", "compgen"}
# Commands whose arguments may name GH_TOKEN, with git grep (R25); a word with
# $, a backtick or a run-time part may not.
_SEARCHERS = {"grep", "egrep", "fgrep", "rg"}
_NOT_LITERAL = "$`" + _DYN
# Variables that configure git or name a program it runs (R23 addendum, like
# git -c); the pagers only as cat or empty. Not followed: builtins that assign
# to a variable named by an operand (read, printf -v, mapfile, getopts), loop
# variables, namerefs (declare -n) and set -a.
_GIT_ENV_NAMES = {"GIT_SSH", "GIT_SSH_COMMAND", "GIT_EXEC_PATH", "GIT_ASKPASS",
                  "SSH_ASKPASS", "GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "GIT_EXTERNAL_DIFF",
                  "GIT_PROXY_COMMAND", "GIT_TEMPLATE_DIR"}
_PAGER_NAMES = {"GIT_PAGER", "PAGER"}
_ASSIGNERS = {"export", "declare", "typeset", "local", "readonly"}
_XARGS_SHORT_FLAGS = "0prtxo"
_XARGS_SHORT_VALUES = "adEILnPs"  # -e, -i, -l take an optional attached value
_XARGS_LONG_VALUES = {"--arg-file", "--delimiter", "--max-args", "--max-procs",
                      "--max-chars", "--process-slot-var"}
_XARGS_LONG_OPTIONAL = {"--eof", "--max-lines"}  # --replace is handled on its own
_XARGS_LONG_FLAGS = {"--null", "--interactive", "--no-run-if-empty", "--verbose",
                     "--exit", "--open-tty", "--show-limits", "--help", "--version"}

_GH_READS = {
    "issue": {"view", "list"},
    "search": {"issues", "prs"},
    "pr": {"view", "list", "diff", "checks"},
    "run": {"view", "list"},
    "repo": {"view"},
    "label": {"list"},
    "auth": {"status"},
}
_GH_ALLOWED = ("issue create/comment/edit/view/list, search issues/prs, "
               "pr view/list/diff/checks, run view/list, repo view, label list, "
               "auth status, api (GET only)")
_SHORT_FLAGS = {"-t": "title", "-b": "body", "-F": "body-file", "-l": "label",
                "-R": "repo"}
_SHORT_OF = {name: short for short, name in _SHORT_FLAGS.items()}
_WRITE_FLAGS = {
    "create": ("title", "body", "body-file", "label", "repo"),
    "comment": ("body", "body-file", "repo"),
    "edit": ("title", "body", "body-file", "repo"),
}
_API_VALUE_OPTIONS = {"--method", "--header", "--jq", "--template", "--preview",
                      "--cache", "--hostname"}
_API_FLAGS = {"--include", "--paginate", "--slurp", "--silent", "--verbose"}

_GIT_VALUE_OPTIONS = {"-C", "--git-dir", "--work-tree", "--namespace", "--super-prefix",
                      "--attr-source"}
_GIT_EQUALS_OPTIONS = _GIT_VALUE_OPTIONS | {"--list-cmds"}
_GIT_FLAGS = {"--no-pager", "-P", "-p", "--paginate", "--bare",
              "--no-replace-objects", "--no-lazy-fetch", "--no-optional-locks",
              "--no-advice", "--literal-pathspecs", "--glob-pathspecs",
              "--noglob-pathspecs", "--icase-pathspecs", "--html-path",
              "--man-path", "--info-path", "-v", "--version", "-h", "--help"}

_FILE_TOOLS = {"Write": ("file_path",), "Edit": ("file_path",),
               "MultiEdit": ("file_path",),
               "NotebookEdit": ("notebook_path", "file_path")}

_PARSE = "cannot parse the command (%s); simplify it"
_UNCHECKABLE = "%s cannot be checked; write the command another way"
# Where bash expands what a '...' holds and decodes a $'...' before it expands.
_EXPANDING = ("$((...)), $[...], a ${...} subscript or offset, or a ${...} inside double "
              "quotes, a here-document or $((...))")
_ANSI_C_INSIDE = _UNCHECKABLE % ("$'...' inside " + _EXPANDING)
_QUOTE_IN_REGION = _UNCHECKABLE % ("a \" inside '...' in " + _EXPANDING)
_PROC_IN_PARAM = _UNCHECKABLE % ("a <(...) or >(...) in a ${...} that holds a } or ends "
                                 "inside quotes")
_CONTINUATION = ("a line continuation inside $, ${...}, $( or <( cannot be checked; join "
                 "the lines")
_OLD_ARITHMETIC = ("$[...] inside double quotes, ${...}, $((...)), $[...] or a here-document "
                   "cannot be checked; use $((...))")
_NO_TERMINATOR = ("a here-document has no terminator line; end it with a line "
                  "that is exactly %s")
_TOKEN_REASON = ("the command mentions GH_TOKEN; the token must never be printed or passed "
                 "on (grep, egrep, fgrep, rg and git grep may search for the name, written "
                 "literally)")
_DUMP_REASON = ("printing the environment is not allowed; print only the variable "
                "you need (for example: printenv HOME)")
_ENVIRON_REASON = ("reading the process environment is not allowed; print only "
                   "the variable you need")
_PROC_GLOB = ("a /proc/ path with *, ? or [ can reach a process environment; write "
              "the exact path")
_PS_ENVIRONMENT = ("ps with the BSD-style e option prints every process's environment; "
                   "leave out the e (ps -ef or ps aux is fine)")
_LAUNCHER = "%s is not allowed in this session; run the command directly"
_SAME_CALL = ("run gh issue %s in its own Bash call; prepare the body file with Write "
              "or Edit first")
_GIT_CONFIG = ("git -c and --config-env are not allowed here (configuration can run "
               "programs); run git without them")
_GIT_EXEC_PATH = ("git --exec-path with a directory is not allowed here (it picks the "
                  "programs git runs); run git without it")
_GIT_ENV = "setting %s is not allowed in this session"
_DYNAMIC_NAME = ("the variable name%s is computed at run time and cannot be checked; "
                 "write it literally")
_WRAPPER_OPTION = "%s option %s is not supported here; run the command directly"
_API_READ_ONLY = "gh api may only read: use GET and no -f/-F/--field/--raw-field/--input"
_SHOW_TOKEN = ("gh auth status --show-token would print the token; run gh auth "
               "status without it")
_DRY_RUN_REASON = ("dry run: GitHub writes are disabled, so the command was logged "
                   "to guard-dry-run.log instead of running")
_DYNAMIC_TEXT = {
    "title": "the --title text is computed at run time and cannot be checked; "
             "write it literally",
    "body": "the --body text is computed at run time and cannot be checked; write "
            "it to a file in the work directory and use --body-file",
}


class GuardConfigError(Exception):
    pass


class _Deny(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclasses.dataclass(frozen=True)
class GuardConfig:
    write_dirs: List[str]
    write_repos: List[str]
    public_repos: List[str]
    deny_patterns: List[str]
    allowed_labels: List[str]
    dry_run: bool


def load(path: str) -> GuardConfig:
    """Read the guard config: a JSON object with exactly GuardConfig's fields."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise GuardConfigError("the guard config must be a JSON object")
    unknown, missing = sorted(set(data) - set(_FIELDS)), sorted(set(_FIELDS) - set(data))
    if unknown or missing:
        raise GuardConfigError("guard config keys: unknown %s, missing %s" % (unknown, missing))
    for key in _FIELDS[:-1]:
        value = data[key]
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise GuardConfigError("%s must be a list of strings" % key)
    if not isinstance(data["dry_run"], bool):
        raise GuardConfigError("dry_run must be true or false")
    dirs = [os.path.expanduser(d) for d in data["write_dirs"]]
    if not dirs or not all(os.path.isabs(d) for d in dirs):
        raise GuardConfigError("write_dirs must list at least one absolute directory")
    for pattern in data["deny_patterns"]:
        try:
            re.compile(pattern, re.IGNORECASE)
        except re.error as exc:
            raise GuardConfigError("deny pattern %r is not a valid regular expression (%s)"
                                   % (pattern, exc)) from None
    return GuardConfig(write_dirs=[os.path.realpath(d) for d in dirs],
                       write_repos=list(data["write_repos"]),
                       public_repos=list(data["public_repos"]),
                       deny_patterns=list(data["deny_patterns"]),
                       allowed_labels=list(data["allowed_labels"]),
                       dry_run=data["dry_run"])


def _hide_actions_ids(text: str) -> str:
    """text with the run and job IDs of each GitHub Actions URL replaced by N."""
    return _ACTIONS_URL.sub(
        lambda m: m.group(1) + "N" + m.group(2) + (m.group(3) + "N" if m.group(3) else ""),
        text)


def scan_public(text: str, patterns: List[str]) -> Optional[str]:
    """Return the first private-detail pattern that matches text (never the match)."""
    for pattern in PUBLIC_PATTERNS:
        searched = _hide_actions_ids(text) if pattern == _ACCOUNT_ID else text
        if _BUILTIN_SEARCH[pattern].search(searched):
            return pattern
    for pattern in patterns:
        if re.search(pattern, text, re.IGNORECASE):
            return pattern
    return None


def mask_tokens(text: str, secrets: Sequence[str] = ()) -> str:
    """text with every GitHub token and every secret value replaced by ***."""
    for secret in sorted((s for s in secrets if s), key=len, reverse=True):
        text = text.replace(secret, "***")
    return _GITHUB_TOKEN.sub("***", text)


def append_log(path: str, fields: Dict[str, object]) -> None:
    """Append {"time": <UTC ISO>, **fields} as one JSON line to a mode-600 file."""
    entry = {"time": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    entry.update(fields)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def decide(tool_name: str, tool_input: dict, cfg: GuardConfig, *,
           cwd: Optional[str] = None, secrets: Sequence[str] = ()) -> Tuple[bool, str]:
    """Return (allowed, reason) for one tool call; never raises.

    secrets are values (the session's GH_TOKEN) that a gh write must not post;
    a reason never contains them or anything token-shaped.
    """
    try:
        secrets = tuple(s for s in secrets if isinstance(s, str) and s)
        try:
            if not isinstance(tool_name, str) or not isinstance(tool_input, dict):
                raise _Deny("the tool call is malformed (no tool name or input object)")
            if tool_name == "Bash":
                _judge_bash(tool_input.get("command"), cfg, cwd, secrets)
            elif tool_name in _FILE_TOOLS:
                _judge_file_tool(tool_name, tool_input, cfg, cwd)
            return True, "allowed"
        except _Deny as deny:
            return False, mask_tokens(deny.reason, secrets)
    except Exception as exc:
        reason = "the guard could not check this call (%s), so it is denied"
        return False, reason % type(exc).__name__


# ---------------------------------------------------------------- file tools

def _judge_file_tool(tool_name, tool_input, cfg, cwd):
    paths = [tool_input[key] for key in _FILE_TOOLS[tool_name] if key in tool_input]
    if not paths:
        raise _Deny("%s has no file path" % tool_name)
    for path in paths:
        if not isinstance(path, str) or not path:
            raise _Deny("%s needs a file path" % tool_name)
        if not _inside(os.path.realpath(_absolute(path, cwd, "file path")), cfg.write_dirs):
            raise _Deny("%s may only write inside the work directory (%s)"
                        % (tool_name, ", ".join(cfg.write_dirs)))


def _absolute(path, cwd, what):
    """Resolve a relative path against the session's cwd, which must be known."""
    if path.startswith("~"):
        raise _Deny("write the absolute path instead of %s" % path)
    if os.path.isabs(path):
        return path
    if not (cwd and os.path.isabs(cwd)):
        raise _Deny("the %s %s is relative and the session directory is unknown; "
                    "use the absolute path" % (what, path))
    return os.path.join(cwd, path)


def _inside(path, dirs):
    return any(path == d or path.startswith(d.rstrip(os.sep) + os.sep) for d in dirs)


# ---------------------------------------------------------------- Bash

@dataclasses.dataclass
class _Write:
    """One gh issue create/comment/edit seen in the command."""
    argv: List[str]
    bodies: Dict[str, str] = dataclasses.field(default_factory=dict)
    body_names: Set[str] = dataclasses.field(default_factory=set)
    relative: bool = False


@dataclasses.dataclass
class _Ctx:
    cfg: GuardConfig
    cwd: Optional[str]
    command: str
    secrets: Tuple[str, ...] = ()
    writes: List[_Write] = dataclasses.field(default_factory=list)
    commands: List[str] = dataclasses.field(default_factory=list)  # every command run
    written: List[str] = dataclasses.field(default_factory=list)  # output redirect targets
    changes_dir: bool = False


def _judge_bash(command, cfg, cwd, secrets):
    if not isinstance(command, str) or not command.strip():
        raise _Deny("the Bash call has no command")
    if len(command) > _MAX_COMMAND_CHARS:
        raise _Deny("the command is too long to check; write large files with the Write tool")
    ctx = _Ctx(cfg, cwd, command, secrets)
    verdict = None
    try:
        _judge_shell(command, ctx, 0)
        _check_write_call(ctx)
    except _Deny as deny:
        verdict = deny.reason
    if cfg.dry_run and ctx.writes:
        note = ""
        try:
            _log_dry_run(ctx, verdict)
        except Exception as exc:
            note = "; guard-dry-run.log could not be written (%s)" % type(exc).__name__
        verdict = (verdict or _DRY_RUN_REASON) + note
    if verdict is not None:
        raise _Deny(verdict)


def _judge_shell(text, ctx, depth):
    if depth > _MAX_DEPTH:
        raise _Deny("the command nests shells or substitutions too deeply to check; split it up")
    if _RESERVED_CHARS.search(text):
        raise _Deny("the command contains private-use Unicode characters; remove them")
    scanner = _Scanner(text)
    flat = scanner.scan()
    if len(flat) > _MAX_WORD_TEXT_CHARS:
        raise _Deny("the command is too long to check outside here-documents; put long "
                    "text in a file (Write tool or a quoted here-document)")
    for body in scanner.bodies:
        _judge_shell(body, ctx, depth + 1)
    for segment in _segments(_words(flat)):
        _judge_segment(segment, ctx, depth)


def _check_write_call(ctx):
    """The body file was read now; nothing else in the call may rewrite it."""
    if not ctx.writes:
        return
    same_call = _SAME_CALL % ctx.writes[0].argv[2]
    if any(write.relative for write in ctx.writes) and ctx.changes_dir:
        raise _Deny("the --body-file path is relative and this command changes "
                    "directory; use the absolute path")
    for target in ctx.written:
        if _DYN in target or _GLOB.search(target):
            raise _Deny("%s (this call writes to %s, which is only known at run time)"
                        % (same_call, _show(target)))
    names = {os.path.basename(target) for target in ctx.written}
    for write in ctx.writes:
        rewritten = sorted(write.body_names & names)
        if rewritten:
            raise _Deny("%s (this call also writes %s)" % (same_call, rewritten[0]))
    others = [name for name in ctx.commands if name not in _WRITE_CALL_COMMANDS]
    if others:
        raise _Deny("%s (this call also runs %s)" % (same_call, others[0]))


def _log_dry_run(ctx, verdict):
    def hide(text):
        return mask_tokens(text, ctx.secrets)

    append_log(os.path.join(ctx.cfg.write_dirs[0], DRY_RUN_LOG), {
        "command": hide(ctx.command),
        "gh": [[hide(_show(arg)) for arg in write.argv] for write in ctx.writes],
        "body_files": {hide(path): hide(text) for write in ctx.writes
                       for path, text in write.bodies.items()},
        "verdict": hide(verdict or "allowed (not run: dry run)"),
    })


def _show(text):
    """Text for a reason or log: without the run-time marker."""
    return text.replace(_DYN, "")


# Which backslashes bash 5.1 removes from a backtick body, by where the
# backtick sits. It always removes the one in \$, \` and \\ (_BQ_PLAIN:
# unquoted; directly in a ${...}, $((...)) or $[...]; directly in a
# here-document, also between double quotes there; in a "..." in the offset of
# a ${...}). In any other "..." it also removes the one in \" (_BQ_DQUOTE),
# except in a "..." in the word of a ${...} that is itself in double quotes, a
# here-document or $((...)): bash drops those quotes first, keeps \" and
# removes the backslash before any other character but a newline (_BQ_STRIPPED).
_BQ_PLAIN, _BQ_DQUOTE, _BQ_STRIPPED = range(3)
# The parts of a ${...} (see _Scanner._parameter).
_NAME, _SUBSCRIPT, _OPERATOR, _WORD, _PATTERN, _SUBSTRING = range(6)


class _Scanner:
    """One pass over shell text, the way bash reads it (see the module docstring).

    scan() returns the text for shlex and fills `bodies` with the command and
    process substitutions to judge. With in_subst=True the scanner reads the
    body of a `$(` and stops after its closing `)`; skip_subst() returns that
    position. `memo` caches substitution ends and arithmetic decisions per
    position, so text that bash would reread is not rescanned exponentially.
    """

    def __init__(self, text, start=0, in_subst=False, memo=None):
        self.s = text
        self.i = start
        self.in_subst = in_subst
        self.memo = {} if memo is None else memo
        self.out: List[str] = []
        self.bodies: List[str] = []
        self.heredocs: List[Tuple[str, bool, bool]] = []  # (word, strip tabs, quoted)
        self.parens = 0

    def scan(self):
        self._read()
        return "".join(self.out)

    def skip_subst(self):
        self._read()
        return self.i

    def _put(self, text, advance):
        self.out.append(text)
        self.i += advance

    def _read(self):
        s = self.s
        while self.i < len(s):
            c = s[self.i]
            if c == "\\":
                self._escape()
            elif c == "'":
                self._single_quoted()
            elif c == '"':
                self._double_quoted()
            elif c == "`":
                self._backquoted(_BQ_PLAIN)
            elif c == "$":
                self._dollar(quoted=False)
            elif c in "<>" and s.startswith("(", self.i + 1):
                self.i += 2
                self._substitution()
            elif s.startswith("<<<", self.i):
                self._put("<<<", 3)
            elif s.startswith("<<", self.i):
                self._heredoc_operator()
            elif c == "\n":
                self._put(" ; ", 1)
                self._heredoc_bodies()
            elif c == "#" and self._word_start():
                end = s.find("\n", self.i)
                end = len(s) if end < 0 else end
                _check_dropped(s[self.i:end])
                self.i = end
            elif c in "0123456789" and self._word_start():
                self._fd_number()
            elif self.in_subst and c == "(":
                self.parens += 1
                self._put(c, 1)
            elif self.in_subst and c == ")":
                if not self.parens:
                    if self.heredocs:
                        raise _Deny(_NO_TERMINATOR % self.heredocs[0][0])
                    self.i += 1
                    return
                self.parens -= 1
                self._put(c, 1)
            elif self.in_subst and self._at_word("case"):
                raise _Deny("case ... esac inside $(...) cannot be checked; use if/elif instead")
            else:
                self._put(c, 1)
        if self.in_subst:
            raise _Deny(_PARSE % "a $(, <( or >( has no closing )")
        if self.heredocs:
            raise _Deny(_NO_TERMINATOR % self.heredocs[0][0])

    def _word_start(self):
        """True when the next character starts a word. An escaped blank (`a\\ #b`)
        is part of the word before it, like any escaped character."""
        for piece in reversed(self.out):
            if piece:
                escaped = len(piece) == 2 and piece[0] == "\\"  # from _escape
                return not escaped and piece[-1] in " \t\n;&|("
        return True

    def _at_word(self, word):
        end = self.i + len(word)
        return (self.s.startswith(word, self.i) and self._word_start()
                and self.s[end:end + 1] in (" ", "\t", "\n"))

    def _fd_number(self):
        """Drop an fd number written in front of a redirection (2>&1, 3<x)."""
        s, j = self.s, self.i
        while j < len(s) and s[j] in "0123456789":
            j += 1
        if not s.startswith(("<", ">"), j):
            self.out.append(s[self.i:j])
        self.i = j

    def _escape(self):
        nxt = self.s[self.i + 1:self.i + 2]
        if not nxt:
            raise _Deny(_PARSE % "it ends with a lone backslash")
        if nxt != "\n":  # backslash-newline is a line continuation
            self.out.append("\\" + nxt.translate(_PROTECT))
        self.i += 2

    def _single_quoted(self):
        end = self.s.find("'", self.i + 1)
        if end < 0:
            raise _Deny(_PARSE % "a single quote is not closed")
        self.out.append(self.s[self.i:end + 1].translate(_PROTECT))
        self.i = end + 1

    def _double_quoted(self, rule=_BQ_DQUOTE):
        """A "..." string; `rule` says how bash reads the backslashes of a backtick in it."""
        s = self.s
        self._put('"', 1)
        while True:
            if self.i >= len(s):
                raise _Deny(_PARSE % "a double quote is not closed")
            c = s[self.i]
            if c == '"':
                self._put('"', 1)
                return
            if c == "\\":
                nxt = s[self.i + 1:self.i + 2]
                if nxt == "\n":
                    self.i += 2
                elif nxt in ("$", "`"):  # shlex would keep the backslash
                    self._put(nxt, 2)
                else:
                    self._put("\\" + nxt.translate(_PROTECT), 2)
            elif c == "$":
                self._dollar(quoted=True)
            elif c == "`":
                self._backquoted(rule)
            else:
                self._put(c.translate(_PROTECT), 1)

    def _backquoted(self, rule):
        """`...` runs to the next unescaped backtick; `rule` (see _BQ_PLAIN) says
        which backslashes bash removes from the body."""
        s, j, body = self.s, self.i + 1, []
        while j < len(s) and s[j] != "`":
            if s[j] == "\\" and j + 1 < len(s):
                nxt = s[j + 1]
                if nxt == '"':
                    body.append(nxt if rule == _BQ_DQUOTE else s[j:j + 2])
                elif nxt in "$`\\" or (rule == _BQ_STRIPPED and nxt != "\n"):
                    body.append(nxt)
                else:
                    body.append(s[j:j + 2])
                j += 2
            else:
                body.append(s[j])
                j += 1
        if j >= len(s):
            raise _Deny(_PARSE % "a backtick is not closed")
        self.bodies.append("".join(body))
        self.out.append(_DYN)
        self.i = j + 1

    def _dollar(self, quoted):
        s, i = self.s, self.i
        nxt = s[i + 1:i + 2]
        if s.startswith("\\\n", i + 1) or (nxt == "(" and _CONTINUED_PAREN.match(s, i + 2)):
            raise _Deny(_CONTINUATION)  # bash joins the lines before it reads the $
        if s.startswith("$((", i) and self._arithmetic(i + 3, "(", ")"):
            return
        if nxt == "(":
            self.i = i + 2
            self._substitution()
        elif nxt == "[":
            if quoted:  # not followed: an enclosing ${...} may end inside it
                raise _Deny(_OLD_ARITHMETIC)
            self._arithmetic(i + 2, "[", "]")
        elif nxt == "{":
            self._parameter(quoted)
        elif nxt == "'" and not quoted:
            self._ansi_c()
        elif nxt == '"' and not quoted:
            self._put(_DYN, 1)  # $"..." is translated text; the string follows
        else:
            match = _PARAM.match(s, i + 1)
            if match:
                self.out.append(_DYN + "$" + match.group(0))
                self.i = match.end()
            else:
                self._put("$", 1)

    def _substitution(self):
        """$(, <( or >(: self.i is just after the `(`; the body is judged as commands."""
        start = self.i
        end = self._substitution_end(start)
        self.bodies.append(self.s[start:end - 1])
        self.out.append(_DYN)
        self.i = end

    def _substitution_end(self, start):
        """Where the $(, <( or >( whose body starts at `start` ends."""
        end = self.memo.get(start)
        if end is None:
            end = _Scanner(self.s, start, True, self.memo).skip_subst()
            self.memo[start] = end
        return end

    def _arithmetic(self, j, open_, close):
        """$((...)) or $[...] from j. Single quotes hide parentheses from the
        search for the end, but substitutions inside them run (`_region`).

        For $(( bash decides while reading: when the `)` matching the inner `(`
        is not directly followed by `)`, the text is a command substitution that
        starts with a subshell, and False is returned with nothing consumed.
        """
        key = ("arith", self.i)
        cached = self.memo.get(key, ())
        if cached is None:
            return False
        if cached:
            self.i, bodies = cached
            self.bodies.extend(bodies)
            self.out.append(_DYN)
            return True
        s, start, marks = self.s, self.i, (len(self.out), len(self.bodies))
        depth = 0
        while True:
            if j >= len(s):
                raise _Deny(_PARSE % "an arithmetic expansion is not closed")
            c = s[j]
            if c == open_:
                depth += 1
            elif c == close and depth:
                depth -= 1
            elif c == close:
                if close == "]":
                    j += 1
                    break
                if s.startswith(")", j + 1):
                    j += 2
                    break
                del self.out[marks[0]:]
                del self.bodies[marks[1]:]
                self.i = start
                self.memo[key] = None
                return False
            elif c == "\\":
                j += 1
            elif c == "'":
                j = self._region(j)
                continue
            elif c in "$`\"":
                if s.startswith("$'", j):  # bash decodes it, then expands the result
                    raise _Deny(_ANSI_C_INSIDE)
                self.i = j
                if c == "$":
                    self._dollar(quoted=True)
                elif c == "`":
                    self._backquoted(_BQ_PLAIN)
                else:
                    self._double_quoted()
                j = self.i
                continue
            j += 1
        _check_dropped(s[start:j])
        bodies = tuple(self.bodies[marks[1]:])
        del self.out[marks[0]:]
        self.out.append(_DYN)
        self.i = j
        self.memo[key] = (j, bodies)
        return True

    def _parameter(self, quoted, in_dq=False):
        """${...}: a name, maybe a [subscript], maybe an operator and its text.

        bash ends it at the first plain `}`, finding the end of each <(...) or
        >(...) on the way (`ends`). Substitutions inside run and backticks keep
        \\" (_BQ_PLAIN). How the rest is expanded depends on the part (bash
        5.1). The text of - = + (with or without :) is a word: unquoted, its
        '...' are real quotes and its <(...) and >(...) run; when the ${...} is
        `quoted` (inside double quotes, a here-document or $((...))), bash
        removes the word's quotes first, so what a '...' holds is expanded
        (`_region`), a "..." follows _BQ_STRIPPED and <(...) is plain text. The
        text of ? # % / ^ , @ is expanded like an unquoted word even then. The
        subscript and the :offset:length are arithmetic: '...' is expanded,
        <(...) is plain text, and a "..." in the offset keeps \\" too.
        `in_dq`: the ${...} sits, unquoted, inside a quoted ${...}; bash has
        already turned each $'...' in it into raw text, which then runs.
        """
        s, start, mark = self.s, self.i, len(self.out)
        head = _PARAM_HEAD.match(s, start + 2)
        if not head:
            raise _Deny(_PARSE % "bash cannot expand this ${...}")
        j, part, depth, ends = head.end(), _NAME, 0, []
        dq = quoted or in_dq
        while True:
            if j >= len(s):
                raise _Deny(_PARSE % "a ${ has no closing }")
            while ends and j >= ends[-1]:
                if j > ends[-1]:
                    raise _Deny(_PROC_IN_PARAM)
                ends.pop()
            c = s[j]
            if part in (_NAME, _OPERATOR) and s.startswith("\\\n", j):
                j += 2  # bash removes the line continuation; the name may go on
                if part == _NAME:
                    j = _NAME_REST.match(s, j).end()
                continue
            if part in (_NAME, _OPERATOR) and c != "}":
                if c == "[" and part == _NAME:
                    part, depth, j = _SUBSCRIPT, 1, j + 1
                else:
                    part, j = self._parameter_part(j, head.group(0).startswith("!"))
                continue
            if c == "}":
                if ends:
                    raise _Deny(_PROC_IN_PARAM)
                if part == _SUBSCRIPT:
                    raise _Deny(_PARSE % "a ${...} subscript has no closing ]")
                j += 1
                break
            expanded = (quoted and part == _WORD) or part in (_SUBSCRIPT, _SUBSTRING)
            if c == "\\":
                j += 2
            elif c == "'" and expanded:
                j = self._region(j)
            elif c == "'":
                end = s.find("'", j + 1)
                if end < 0:
                    raise _Deny(_PARSE % "a single quote is not closed")
                j = end + 1
            elif c in "<>" and _CONTINUED_PAREN.match(s, j + 1):
                raise _Deny(_CONTINUATION)
            elif c in "<>" and s.startswith("(", j + 1):
                end = self._substitution_end(j + 2)
                if not expanded:  # it runs
                    self.bodies.append(s[j + 2:end - 1])
                ends.append(end)
                j += 2
            elif part == _SUBSCRIPT and c in "[]":
                depth += 1 if c == "[" else -1
                j += 1
                if not depth:
                    part = _OPERATOR
            elif c == "$" and s.startswith("$[", j):  # bash ends the ${...} at a } in it
                raise _Deny(_OLD_ARITHMETIC)
            elif c == "$" and s.startswith("$'", j) and (dq or expanded):
                raise _Deny(_ANSI_C_INSIDE)  # bash decodes it, then expands the result
            elif c in "\"$`":
                self.i = j
                if c == '"':
                    self._double_quoted(_BQ_STRIPPED if quoted and part == _WORD else
                                        _BQ_PLAIN if part == _SUBSTRING else _BQ_DQUOTE)
                elif s.startswith("${", j):
                    self._parameter(expanded, in_dq=dq)
                elif c == "$":
                    self._dollar(expanded)
                else:
                    self._backquoted(_BQ_PLAIN)
                j = self.i
            else:
                j += 1
        del self.out[mark:]
        raw = s[start:j]
        _check_dropped(raw)
        self.out.append(_DYN + raw if _SIMPLE_PARAM.fullmatch(raw) else _DYN)
        self.i = j

    def _parameter_part(self, j, indirect):
        """The operator of a ${...} at j: (the part that follows, its start)."""
        c, nxt = self.s[j], self.s[j + 1:j + 2]
        if nxt == "\\" and self.s.startswith("\n", j + 2):
            raise _Deny(_CONTINUATION)
        if c == ":":
            if nxt and nxt in "-=+":
                return _WORD, j + 2
            return (_PATTERN, j + 2) if nxt == "?" else (_SUBSTRING, j + 1)
        if c in "-=+":
            return _WORD, j + 1
        if c in "?#%/^,@" or (c == "*" and indirect):
            return _PATTERN, j + 1
        raise _Deny(_PARSE % "bash cannot expand this ${...}")

    def _region(self, j):
        """'...' at j in $((...)), $[...], a ${...} subscript or offset, or the
        word of a quoted ${...}: it hides ) and } from bash's search for the
        end, yet what it holds is expanded. Returns the position after it."""
        end = self.s.find("'", j + 1)
        if end < 0:
            raise _Deny(_PARSE % "a single quote is not closed")
        self._expanded(self.s[j + 1:end], region=True)
        return end + 1

    def _ansi_c(self):
        s, j = self.s, self.i + 2
        while j < len(s) and s[j] != "'":
            j += 2 if s[j] == "\\" else 1
        if j >= len(s):
            raise _Deny(_PARSE % "a $'...' string is not closed")
        _check_dropped(s[self.i:j + 1])
        self.out.append(_DYN)
        self.i = j + 1

    def _heredoc_operator(self):
        """<<WORD or <<-WORD: the body starts after the current line."""
        s, j = self.s, self.i + 2
        strip = s.startswith("-", j)
        if strip:
            j += 1
        while j < len(s) and s[j] in " \t":
            j += 1
        word, quoted = [], False
        while j < len(s) and s[j] not in " \t\n;&|()<>":
            c = s[j]
            if c in "'\"":
                end = s.find(c, j + 1)
                if end < 0:
                    raise _Deny(_PARSE % "a quote in a here-document word is not closed")
                word.append(s[j + 1:end])
                quoted, j = True, end + 1
            elif c == "\\":
                word.append(s[j + 1:j + 2])
                quoted, j = True, j + 2
            else:
                word.append(c)
                j += 1
        if not word and not quoted:
            raise _Deny(_PARSE % "a << has no delimiter word")
        self.heredocs.append(("".join(word), strip, quoted))
        self.out.append(" ")
        self.i = j

    def _heredoc_bodies(self):
        """Skip the bodies of the here-documents opened on the line just ended."""
        s = self.s
        while self.heredocs:
            word, strip, quoted = self.heredocs.pop(0)
            start = self.i
            while True:
                if self.i >= len(s):
                    raise _Deny(_NO_TERMINATOR % word)
                line_start = self.i
                line = self._heredoc_line(quoted)
                if (line.lstrip("\t") if strip else line) == word:
                    break
            _check_dropped(s[start:self.i])
            if not quoted:
                self._expanded(s[start:line_start])

    def _heredoc_line(self, quoted):
        """Read one line; with an unquoted word, backslash-newline joins lines."""
        s, parts = self.s, []
        while True:
            end = s.find("\n", self.i)
            piece = s[self.i:] if end < 0 else s[self.i:end]
            self.i = len(s) if end < 0 else end + 1
            backslashes = len(piece) - len(piece.rstrip("\\"))
            if quoted or end < 0 or backslashes % 2 == 0:
                parts.append(piece)
                return "".join(parts)
            parts.append(piece[:-1])

    def _expanded(self, text, region=False):
        """Text that bash expands like the inside of "..." without its quotes: an
        unquoted here-document body, or what a '...' holds (`region`, see
        _region). Only its $..., `...` and \\ parts matter. A " in a region is
        refused: bash would read what follows it as quoted."""
        sub = _Scanner(text)
        while sub.i < len(text):
            c = text[sub.i]
            if c == "\\":
                sub.i += 2
            elif c == "$":
                sub._dollar(quoted=True)
            elif c == "`":
                sub._backquoted(_BQ_PLAIN)
            elif c == '"' and region:
                raise _Deny(_QUOTE_IN_REGION)
            else:
                sub.i += 1
        self.bodies.extend(sub.bodies)


def _words(flat):
    lexer = shlex.shlex(flat, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError as exc:
        raise _Deny(_PARSE % exc) from None


@dataclasses.dataclass
class _Segment:
    """One simple command: its words and its (operator, target) redirections."""
    words: List[str] = dataclasses.field(default_factory=list)
    redirects: List[Tuple[str, str]] = dataclasses.field(default_factory=list)


def _split_operators(run):
    """Split a run of operator characters such as `)|` or `;;&`, longest first."""
    k = 0
    while k < len(run):
        for n in (3, 2, 1):
            op = run[k:k + n]
            if len(op) == n and op in _OPERATORS:
                yield op
                k += n
                break


def _items(tokens):
    """(is_operator, text) per token. Quoted punctuation still holds its
    placeholders here, so only unquoted punctuation becomes an operator."""
    for token in tokens:
        if token and all(c in _PUNCT for c in token):
            for op in _split_operators(token):
                yield True, op
        elif token in ("{", "}", "!"):
            yield True, token
        else:
            word = token.translate(_RESTORE)
            # Unquoted brace expansion makes words the guard does not see.
            yield False, (_DYN + word if _BRACE_EXPANSION.search(token) else word)


def _segments(tokens):
    segments, current, pending = [], _Segment(), None
    for is_op, text in _items(tokens):
        if pending:
            if is_op:
                raise _Deny(_PARSE % ("%s has no target" % pending))
            current.redirects.append((pending, text))
            pending = None
        elif is_op and text in _REDIRECTS:
            pending = text
        elif is_op:
            if current.words or current.redirects:
                segments.append(current)
            current = _Segment()
        else:
            current.words.append(text)
    if pending:
        raise _Deny(_PARSE % ("%s has no target" % pending))
    if current.words or current.redirects:
        segments.append(current)
    return segments


def _judge_segment(segment, ctx, depth):
    for op, target in segment.redirects:
        if op in _OUTPUT_REDIRECTS and not (op == ">&" and (target.isdigit() or target == "-")):
            ctx.written.append(target)
    searched = (_search_arguments(segment.words)
                if any("GH_TOKEN" in word for word in segment.words) else ())
    for k, word in enumerate(segment.words):
        _check_word(word, k in searched)
    for _, target in segment.redirects:
        _check_word(target)
    _judge_command(segment.words, ctx, depth)


def _search_arguments(words):
    """Indexes of the words that grep, egrep, fgrep, rg or git grep takes as
    arguments, where GH_TOKEN may be searched for (R25). Empty when the search
    runs another program on what it finds (git grep -O, rg --pre)."""
    try:
        found = _find_command(words)
        if found is None:
            return ()
        name, args, _ = found
        start = len(words) - len(args)
        if name == "git":
            i = _git_subcommand(args)
            if i is None or args[i:i + 1] != ["grep"]:
                return ()
            start += i + 1
            if any(_git_grep_pager(word) for word in words[start:]):
                return ()
        elif name not in _SEARCHERS:
            return ()
        elif name == "rg" and any(word == "--pre" or word.startswith("--pre=") for word in args):
            return ()
    except _Deny:
        return ()  # the command is refused anyway; the word gets the token reason
    return range(start, len(words))


def _git_grep_pager(word):
    """git grep -O[PAGER] or --open-files-in-pager[=PAGER] (git accepts --op):
    git runs PAGER through the shell with the matching file names."""
    if word.startswith("--"):
        return word.startswith("--op")
    if word.startswith("-"):
        for ch in word[1:]:
            if ch == "O":
                return True
            if ch in "efABCm":  # the rest of the word is this option's value
                return False
    return False


def _check_dropped(text):
    """Text that becomes no word (a comment, a here-document with its terminator
    line, $((...)), ${...}, $'...') must not name GH_TOKEN (R25). Line continuations
    are removed first, since bash removes them inside most of these; in a quoted
    here-document, where bash keeps them, that only denies more."""
    if "GH_TOKEN" in text.replace("\\\n", ""):
        raise _Deny(_TOKEN_REASON)


def _check_word(word, searched=False):
    # R25: a word may name GH_TOKEN only as a search argument, and only literally.
    if "GH_TOKEN" in word and (not searched or any(c in word for c in _NOT_LITERAL)):
        raise _Deny(_TOKEN_REASON)
    if _ENVIRON.search(word):
        raise _Deny(_ENVIRON_REASON)
    if "/proc/" in word and _GLOB.search(word):
        raise _Deny(_PROC_GLOB)


def _check_assignment(word):
    """Refuse an assignment, or a name to export, that configures git."""
    name, eq, value = word.partition("=")
    append = name.endswith("+")
    name = name.rstrip("+").split("[", 1)[0]
    if _DYN in name:
        shown = _show(word)
        raise _Deny(_DYNAMIC_NAME % (" in " + shown if shown else ""))
    if (name.startswith("GIT_CONFIG") or name in _GIT_ENV_NAMES
            or name in _PAGER_NAMES and (not eq or append or value not in ("cat", ""))):
        raise _Deny(_GIT_ENV % name)


def _judge_command(words, ctx, depth, feeder=None):
    """Judge the command that words run. feeder names what adds words at run time
    (xargs, find -exec); the commands they run get stricter rules."""
    found = _find_command(words, feeder)
    if found is None:
        return
    name, args, feeder = found
    ctx.commands.append(name)
    if name in _LAUNCHERS:
        raise _Deny(_LAUNCHER % name)
    if name in _ASSIGNERS:
        for arg in args:
            if not arg.startswith(("-", "+")):
                _check_assignment(arg)
    if name in _SHELLS:
        _judge_nested_shell(name, args, ctx, depth)
    elif name == "eval":
        _judge_nested("eval", " ".join(args), ctx, depth)
    elif name == "trap":
        _judge_trap(args, ctx, depth)
    elif name == "gh":
        _judge_gh(args, ctx, feeder)
    elif name == "git":
        _judge_git(args, feeder)
    elif name == "find":
        _judge_find(args, ctx, depth, feeder)
    elif name == "ps":
        _judge_ps(args)
    elif name in _DUMPERS:
        _judge_dumper(name, args, feeder)
    elif name in ("cd", "pushd", "popd"):
        ctx.changes_dir = True


# ---------------------------------------------------------------- command word

def _find_command(words, feeder=None):
    """(name, args, feeder) of the command a simple command runs, or None."""
    i = 0
    while i < len(words):
        word = words[i]
        if _ASSIGNMENT.match(word):
            _check_assignment(word)  # a statement of its own or a prefix of the command
            i += 1
            continue
        if word in _KEYWORDS:
            i += 1
            continue
        if word in ("for", "select") and words[i + 2:i + 3] == ["do"]:
            i += 3  # `for NAME do COMMAND`: bash needs no `;` before do
            continue
        if word in _NO_COMMAND_KEYWORDS:
            return None  # `for NAME in WORDS`, `case WORD in PATTERN`: data only
        if word == "function":
            i += 2
            continue
        name = _command_name(word)
        if name == "xargs":
            nxt, replace = _unwrap_xargs(words, i + 1)
            if replace:
                words = words[:nxt] + [w.replace(replace, _DYN) for w in words[nxt:]]
            feeder = "xargs"
        elif name in _WRAPPERS:
            nxt = _WRAPPERS[name](words, i + 1)
            if nxt is None:  # command -v: a lookup, nothing runs
                return None
        else:
            return name, words[i + 1:], feeder
        if nxt >= len(words):
            if name == "env":
                raise _Deny(_DUMP_REASON)
            if feeder and name != "xargs":
                raise _Deny("%s would supply the command for %s; write the command out"
                            % (feeder, name))
            return None
        i = nxt
    return None


def _command_name(word):
    rest = _HOME_PREFIX.sub("", word, count=1)
    if _DYN in rest or "$" in rest or "`" in rest:
        shown = _show(word)
        raise _Deny("the command name%s is computed at run time and cannot be checked; "
                    "write it literally" % (" " + shown if shown else ""))
    return os.path.basename(rest).lower()


def _skip_options(name, words, i, short_flags, short_values, long_flags=(), long_values=()):
    """Skip a wrapper's options; return the index of its first operand."""
    while i < len(words) and words[i].startswith("-") and words[i] != "-":
        word = words[i]
        i += 1
        if word == "--":
            break
        if word.startswith("--"):
            option, eq, _ = word.partition("=")
            if option in long_values:
                i += 0 if eq else 1
            elif option not in long_flags or eq:
                raise _Deny(_WRAPPER_OPTION % (name, word))
            continue
        for k, ch in enumerate(word[1:], 1):
            if ch in short_values:  # its value is the rest of the word or the next word
                i += 1 if k == len(word) - 1 else 0
                break
            if ch not in short_flags:
                raise _Deny(_WRAPPER_OPTION % (name, word))
    return i


def _unwrap_command(words, i):
    while i < len(words) and words[i].startswith("-") and words[i] != "-":
        word = words[i]
        i += 1
        if word == "--":
            break
        if set(word[1:]) - set("pvV"):
            raise _Deny(_WRAPPER_OPTION % ("command", word))
        if "v" in word or "V" in word:
            return None
    return i


def _unwrap_env(words, i):
    # No -C/--chdir: a relative --body-file would then name another file.
    i = _skip_options("env", words, i, "i0v", "u",
                      ("--ignore-environment", "--null", "--debug"), ("--unset",))
    if i < len(words) and words[i] == "-":
        i += 1
    while i < len(words) and "=" in words[i] and not words[i].startswith("-"):
        _check_assignment(words[i])
        i += 1  # env takes every NAME=VALUE before the command
    return i


def _unwrap_timeout(words, i):
    i = _skip_options("timeout", words, i, "v", "ks",
                      ("--preserve-status", "--foreground", "--verbose"),
                      ("--kill-after", "--signal"))
    return i + 1  # the DURATION


def _unwrap_nice(words, i):
    if i < len(words) and re.fullmatch(r"-[+-]?[0-9]+", words[i]):
        return i + 1
    return _skip_options("nice", words, i, "", "n", (), ("--adjustment",))


_WRAPPERS = {
    "command": _unwrap_command,
    "builtin": lambda words, i: i,
    "exec": lambda words, i: _skip_options("exec", words, i, "cl", "a"),
    "env": _unwrap_env,
    "nohup": lambda words, i: _skip_options("nohup", words, i, "", ""),
    "timeout": _unwrap_timeout,
    # Only -p, like bash's time keyword: GNU time's -o/--output writes a file the
    # guard would not see (a gh write's --body-file, for one).
    "time": lambda words, i: _skip_options("time", words, i, "p", ""),
    "nice": _unwrap_nice,
}


def _unwrap_xargs(words, i):
    """Skip xargs's options; return (index of the command, replace string or None)."""
    replace = None
    while i < len(words) and words[i].startswith("-") and words[i] != "-":
        word = words[i]
        i += 1
        if word == "--":
            break
        if word.startswith("--"):
            option, eq, value = word.partition("=")
            if option in _XARGS_LONG_VALUES:
                i += 0 if eq else 1
            elif option == "--replace":
                replace = value if eq else "{}"
            elif option not in _XARGS_LONG_OPTIONAL and (eq or option not in _XARGS_LONG_FLAGS):
                raise _Deny(_WRAPPER_OPTION % ("xargs", word))
            continue
        for k, ch in enumerate(word[1:], 1):
            if ch in _XARGS_SHORT_FLAGS:
                continue
            if ch in _XARGS_SHORT_VALUES:  # the value is the rest of the word or the next word
                value = word[k + 1:]
                if not value:
                    value = words[i] if i < len(words) else ""
                    i += 1
                if ch == "I":
                    replace = value
            elif ch == "i":  # optional value, attached only
                replace = word[k + 1:] or "{}"
            elif ch not in "el":
                raise _Deny(_WRAPPER_OPTION % ("xargs", word))
            break
    return i, replace


# ---------------------------------------------------------------- shells

def _judge_nested_shell(name, args, ctx, depth):
    """sh -c TEXT: TEXT is judged. A shell reading standard input cannot be."""
    command_mode = read_stdin = False
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("--", "-"):
            i += 1
            break
        if arg in ("--help", "--version"):
            return
        if arg.startswith("--"):
            if arg in _SHELL_VALUE_OPTIONS:
                i += 2
            elif arg in _SHELL_FLAGS:
                i += 1
            else:
                raise _Deny(_WRAPPER_OPTION % (name, arg))
            continue
        if arg[:1] in ("-", "+") and len(arg) > 1:
            letters = arg[1:]
            command_mode = command_mode or "c" in letters
            read_stdin = read_stdin or "s" in letters
            i += 1 + letters.count("o") + letters.count("O")  # -o NAME, -O NAME
            continue
        break
    operands = args[i:]
    if command_mode:
        if not operands:
            raise _Deny("%s -c needs the command text" % name)
        _judge_nested(name, operands[0], ctx, depth)
    elif read_stdin or not operands:
        raise _Deny("%s reading commands from standard input cannot be checked; run the "
                    "commands directly or with %s -c '...'" % (name, name))


def _judge_nested(name, text, ctx, depth):
    if _DYN in text:
        raise _Deny("the commands given to %s are computed at run time and cannot be "
                    "checked; write them literally" % name)
    _judge_shell(text, ctx, depth + 1)


def _judge_trap(args, ctx, depth):
    if args[:1] == ["--"]:
        args = args[1:]
    if args and not args[0].startswith("-"):  # trap -p, trap -l, trap - SIGNAL
        _judge_nested("trap", args[0], ctx, depth)


def _judge_dumper(name, args, feeder):
    """Refuse the forms of printenv/set/export/declare/typeset/compgen that dump."""
    if feeder:
        raise _Deny(_DUMP_REASON)
    words = [a for a in args if not a.startswith(_DYN)]  # these may expand to nothing
    options = [a for a in words if a.startswith("-")]
    if name == "compgen":
        if "export" in words or any(set(a[1:]) & set("eCFW") for a in options):
            raise _Deny("compgen -e and -A export print the environment and -C/-F/-W run "
                        "commands; they are not allowed here")
        return
    if name == "set":
        dump = not words
    elif name in ("printenv", "export"):
        dump = len(options) == len(words)
    else:  # declare, typeset
        dump = not words or any(not a.startswith("--") and set(a[1:]) & set("px")
                                for a in options)
    if dump:
        raise _Deny(_DUMP_REASON)


def _judge_find(args, ctx, depth, feeder):
    """Each -exec/-execdir/-ok/-okdir command gets file names at run time, like a
    command under xargs; it runs up to `;`, or up to a `+` right after `{}`."""
    if feeder:
        raise _Deny("find cannot run under %s, which could add -exec actions at run "
                    "time; run find directly" % feeder)
    i = 0
    while i < len(args):
        action = args[i]
        i += 1
        if action not in _FIND_ACTIONS:
            continue
        end = i
        while end < len(args) and args[end] != ";" and not (
                args[end] == "+" and args[end - 1] == "{}"):
            end += 1
        command = [word.replace("{}", _DYN) for word in args[i:end]]
        _judge_command(command, ctx, depth, "find " + action)
        i = end + 1


def _judge_ps(args):
    """BSD-style `e` (ps e, ps eww) prints every process's environment."""
    value_next = False
    for word in args:
        if value_next:  # the value of the option before it
            value_next = False
        elif word.startswith("--"):
            value_next = word in _PS_LONG_VALUES
        elif word.startswith("-"):
            for k, ch in enumerate(word[1:], 1):
                if ch in _PS_UNIX_VALUES:
                    value_next = k == len(word) - 1
                    break
        elif _DYN in word:
            raise _Deny("the ps options are computed at run time and cannot be checked; "
                        "write them literally")
        elif not word[:1].isdigit():  # a BSD-style option word; a number is a PID
            if "e" in word:
                raise _Deny(_PS_ENVIRONMENT)
            value_next = word[-1:] in _PS_BSD_VALUES


def _git_subcommand(args):
    """Index of git's subcommand in args (len(args) or more without one), or
    None for a lone --exec-path, which prints git's exec path and exits."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        option, eq, _ = args[i].partition("=")
        if args[i] == "-c" or option == "--config-env":
            raise _Deny(_GIT_CONFIG)
        if option == "--exec-path":
            if eq or i + 1 < len(args):
                raise _Deny(_GIT_EXEC_PATH)
            return None
        if args[i] in _GIT_VALUE_OPTIONS:
            i += 2
        elif (eq and option in _GIT_EQUALS_OPTIONS) or args[i] in _GIT_FLAGS:
            i += 1
        else:
            raise _Deny("git option %s is not supported here; use only -C, --git-dir, "
                        "--work-tree or --no-pager before the subcommand" % _show(args[i]))
    return i


def _judge_git(args, feeder):
    i = _git_subcommand(args)
    if i is None:
        return
    if i >= len(args):
        if feeder:
            raise _Deny("%s would supply the git subcommand; write it out" % feeder)
        return
    sub = args[i]
    if _DYN in sub:
        raise _Deny("the git subcommand is computed at run time and cannot be checked; "
                    "write it literally")
    if sub.lower() in ("push", "commit"):
        raise _Deny("git %s is not allowed in this session" % sub.lower())


# ---------------------------------------------------------------- gh

def _judge_gh(args, ctx, feeder):
    if feeder:
        raise _Deny("gh cannot run under %s, which supplies arguments at run time; run "
                    "each gh command directly" % feeder)
    group = args[0] if args else ""
    sub = args[1] if len(args) > 1 else ""
    if group == "api":
        _judge_gh_api(args[1:])
    elif group.startswith("-") or sub.startswith("-"):
        raise _Deny("write the gh subcommand first (for example: gh issue view 12 -R owner/repo)")
    elif group == "issue" and sub in _WRITE_FLAGS:
        _judge_gh_write(sub, args[2:], ctx)
    elif sub in _GH_READS.get(group, ()):
        if group == "auth":
            _judge_auth_status(args[2:])
    else:
        raise _Deny("gh %s is not allowed here; allowed gh commands: %s"
                    % (_show(" ".join(args[:2])) or "with no subcommand", _GH_ALLOWED))


def _judge_auth_status(args):
    for arg in args:
        if _DYN in arg:
            raise _Deny("write the gh auth status arguments literally")
        if arg.startswith("--show-token"):
            raise _Deny(_SHOW_TOKEN)
        if arg.startswith("-") and not arg.startswith("--"):
            for ch in arg[1:]:
                if ch == "t":
                    raise _Deny(_SHOW_TOKEN)
                if ch in "hqT":  # the rest of the word is this option's value
                    break


def _judge_gh_api(args):
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if _DYN in arg:
            raise _Deny("write the gh api arguments literally so the method can be checked")
        if arg == "--":
            break
        if arg.startswith("--"):
            option, eq, value = arg.partition("=")
            if option in ("--field", "--raw-field", "--input"):
                raise _Deny(_API_READ_ONLY)
            if option in _API_VALUE_OPTIONS:
                if not eq:
                    value = args[i] if i < len(args) else ""
                    i += 1
                if option == "--method" and value.upper() != "GET":
                    raise _Deny(_API_READ_ONLY)
            elif option not in _API_FLAGS or eq:
                raise _Deny("gh api option %s is not supported here" % option)
        elif arg.startswith("-") and len(arg) > 1:
            for k, ch in enumerate(arg[1:], 1):
                if ch in "fF":
                    raise _Deny(_API_READ_ONLY)
                if ch in "XHqtp":  # the value is the rest of the word or the next word
                    value = arg[k + 1:]
                    if not value:
                        value = args[i] if i < len(args) else ""
                        i += 1
                    if ch == "X" and value.upper() != "GET":
                        raise _Deny(_API_READ_ONLY)
                    break
                if ch != "i":
                    raise _Deny("gh api option -%s is not supported here" % ch)


def _judge_gh_write(op, args, ctx):
    """gh issue create|comment|edit: flags, repository, number, labels and text."""
    write = _Write(["gh", "issue", op] + args)
    ctx.writes.append(write)
    values, positionals = _parse_write_flags(op, args)
    repos = values.get("repo", [])
    if len(repos) != 1:
        raise _Deny("gh issue %s needs exactly one -R/--repo naming the repository" % op)
    repo = repos[0]
    if _DYN in repo or repo.lower() not in {r.lower() for r in ctx.cfg.write_repos}:
        raise _Deny("this session may not write to %s; allowed: %s"
                    % (_show(repo), ", ".join(ctx.cfg.write_repos) or "none"))
    if op == "create":
        if positionals:
            raise _Deny("gh issue create takes no positional argument; pass everything as flags")
    elif len(positionals) != 1 or not _ISSUE_NUMBER.fullmatch(positionals[0]):
        raise _Deny("gh issue %s needs exactly one issue number (for example: gh issue %s 12 "
                    "-R %s --body-file FILE)" % (op, op, repo))
    for value in values.get("label", []):
        if _DYN in value:
            raise _Deny("the --label value is computed at run time and cannot be checked; "
                        "write it literally")
        for label in (part.strip() for part in value.split(",")):
            if label not in ctx.cfg.allowed_labels:
                raise _Deny("label %r is not allowed; this session may add only: %s"
                            % (label, ", ".join(ctx.cfg.allowed_labels) or "none"))
    public = repo.lower() in {r.lower() for r in ctx.cfg.public_repos}
    for option in ("title", "body"):
        for text in values.get(option, []):
            if _DYN in text:
                raise _Deny(_DYNAMIC_TEXT[option])
            _check_text("the --%s text" % option, text, repo, public, ctx)
    for path in values.get("body-file", []):
        text = _read_body_file(path, ctx, write)
        _check_text("the body file %s" % path, text, repo, public, ctx)


def _parse_write_flags(op, args):
    """Accept --long value, --long=value and -s value for op's flags only."""
    accepted = _WRITE_FLAGS[op]
    values: Dict[str, List[str]] = {}
    positionals = []
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg.startswith("--") and len(arg) > 2:
            option, eq, value = arg[2:].partition("=")
            shown = "--" + option
        elif arg in _SHORT_FLAGS:
            option, eq, value, shown = _SHORT_FLAGS[arg], "", "", arg
        elif arg.startswith("-") and len(arg) > 1 and arg != "--":
            short = arg[:2]
            if _SHORT_FLAGS.get(short) in accepted:
                raise _Deny("%s is not accepted; write %s %s as two words"
                            % (_show(arg), short, _show(arg[2:].lstrip("="))))
            raise _Deny(_flag_reason(op, _show(arg)))
        else:
            positionals.append(arg)
            continue
        if option not in accepted:
            raise _Deny(_flag_reason(op, _show(shown)))
        if not eq:
            if i >= len(args):
                raise _Deny("%s needs a value" % shown)
            value = args[i]
            i += 1
        values.setdefault(option, []).append(value)
    return values, positionals


def _flag_reason(op, flag):
    accepted = ", ".join("--%s/%s" % (name, _SHORT_OF[name]) for name in _WRITE_FLAGS[op])
    note = " (labels are changed by the inspector)" if op == "edit" else ""
    return "gh issue %s accepts only %s%s; %s is not allowed" % (op, accepted, note, flag)


def _read_body_file(path, ctx, write):
    """Read a --body-file that lies inside a write_dir; anything else is refused."""
    if _DYN in path:
        raise _Deny("the --body-file path is computed at run time; write the absolute path")
    if path == "-":
        raise _Deny("--body-file - (standard input) cannot be checked; write the body to a "
                    "file in the work directory")
    full = _absolute(path, ctx.cwd, "body file")
    write.relative = write.relative or full != path
    real = os.path.realpath(full)
    if not _inside(real, ctx.cfg.write_dirs):
        raise _Deny("the body file must be inside the work directory (%s)"
                    % ", ".join(ctx.cfg.write_dirs))
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NONBLOCK)  # a FIFO must not block
    except OSError:
        raise _Deny("cannot read the body file %s; write it first" % path) from None
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise _Deny("the body file %s is not a regular file" % path)
        data = fh.read(_MAX_BODY_BYTES + 1)
    if len(data) > _MAX_BODY_BYTES:
        raise _Deny("the body file %s is larger than 1 MiB" % path)
    text = data.decode("utf-8", errors="replace")
    write.bodies[real] = text
    write.body_names.update({os.path.basename(path), os.path.basename(real)})
    return text


def _check_text(what, text, repo, public, ctx):
    for marker in RESERVED_MARKERS:
        if marker in text:
            raise _Deny("%s contains %r, which the dispatcher would read as its own record; "
                        "leave it out" % (what, marker))
    if _GITHUB_TOKEN.search(text) or any(secret in text for secret in ctx.secrets):
        raise _Deny("%s contains a GitHub token; leave it out" % what)
    if public:
        pattern = scan_public(text, ctx.cfg.deny_patterns)
        if pattern:
            raise _Deny("%s matches the private-detail pattern %s and %s is public; remove "
                        "that detail" % (what, pattern, repo))
