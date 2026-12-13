"""PreToolUse guard for the inspector's unattended model sessions.

The guard stops model mistakes; it is not a sandbox against a determined
adversary (host credentials stay readable, Bash redirections can write
anywhere, and scripts and interpreters are not inspected). Code stored in a
variable's value runs when bash evaluates the value as a number (`$((x))`,
`[[ $x -eq 0 ]]`, with x holding `a[$(...)]`): as with scripts, the guard
judged the assignment as data. Aliases and functions that the session host's
`~/.bashrc` defines reach the session through Claude Code's shell snapshot;
the guard judges the names as written. So it does where a PATH entry or a
symbolic link that the session creates makes a name run another program, and
where bash expands a host alias among the elements of NAME=(...) (while the
command holds only redirections, two tokens after coproc, as in
`coproc ( a=(...) )`, and after a host alias whose value ends in a blank):
the alias can expand to an operator, and bash then discards the rest of the
line and runs the next line. A command can define an alias of its own only
as a number: the guard refuses `alias NAME=VALUE` and every way in which a
command assigns BASH_ALIASES by name (R28.5, R33.1) but one. In an operand
of `[[ ... -eq ... ]]`, which bash evaluates as arithmetic, it does not check
a name in the text that a `${...}` default supplies, so
`[[ ${x:-BASH_ALIASES=7} -eq 7 ]]` sets an element to a number
(`alias 0='7'`), and sets PS4 or another name to a number the same way. What
it does not inspect still can: a script, a sourced file, and a variable's
value that bash evaluates as a number, as above. Git is not followed either,
like an interpreter: a repository that the session writes carries its own
configuration and hooks, so the guard judges git by its subcommand and by the
options and variables that configure it, not by the programs that its
configuration, hooks or options such as `--upload-pack`, `grep -O` and
`rebase --exec` run (R30.1); `rg --pre` runs the program it names in the same
way. Nor does it follow script text that reaches bash
other than through the words it reads: a script path that is a symbolic link
to standard input; /proc/self/environ named by a script path known only at
run time, when the call gives an exported variable a value with a newline
that bash places first (export, set -a, or an inherited variable such as
PWD; R33.2); and the command's own output named by such a path (/dev/stdout,
/dev/stderr, /proc/self/fd/1, or /dev/fd/N of a descriptor open for writing),
from which bash reads back what the command wrote to a file or to a pipe
whose reader has not taken it yet (R33a.3). Each amounts to writing the
script to a file and running it. Three more such routes are known and still
open:
- a descriptor opened on /dev whose number a name receives, by a `{NAME}`
  redirection (`exec {HOME}</dev`) or by arithmetic
  (`((HOME=10)); exec 10</dev`), with a script path under /dev/fd: after
  `cd /dev/fd`, `~/stdin` names /dev/stdin (R33.2's check of a HOME that the
  call may change reads only the command's words, which hold neither);
- `shopt -s autocd` in a nested interactive bash (`bash -i -c`), where a
  directory written as a command changes the directory, so that a relative
  script path such as `stdin` names /dev/stdin after `/dev` (the guard expects
  a directory change only from cd, pushd and find -execdir);
- trap text that sources a script path (DEBUG, ERR, or RETURN under set -T),
  which runs before the last command of a pipeline under `shopt -s lastpipe`
  with the pipe as its input (the guard treats only function bodies as code
  that runs elsewhere).
The real boundary is trusted input plus a per-repository, issues-only token.
Whatever the guard cannot judge statically it denies, with a reason the model
can act on.

The guard models GNU bash: the scanner was checked against bash 5.1.16 and
5.3.9, and guard_hook.py denies every Bash call unless the session's shell is
bash (R28).

A Bash command is judged in four steps:

1. `_Scanner` reads the raw text the way bash does. Unquoted newlines become
   `;`; comments, line continuations between words, fd numbers and
   here-document bodies are dropped (the `<<` stays, as a redirection with a
   fixed word), and so is a `{NAME}` right before a
   redirection, which names the variable that receives the file descriptor
   (the name is checked as the target of an assignment); punctuation and glob
   characters inside quotes are protected from shlex; every expansion whose
   value is only known at run time becomes the marker `_DYN`, and a word that
   bash may turn into several words or other words (an unquoted expansion,
   `"$@"`, a quoted `${...}` that holds `$@` or `NAME[@]` at any depth, a glob
   pattern, a brace expansion) also gets `_SPLIT`. The bodies of `$(...)` and
   backticks are judged as commands too, wherever bash runs them: unquoted,
   inside double quotes and in unquoted here-documents; so are the bodies of
   `<(...)` and `>(...)` outside quotes. A backtick body first
   loses the backslashes that bash removes at its place (`_BQ_PLAIN`). `${...}`
   and arithmetic (`$((...))`, `((...))`) hold no code: the scanner accepts
   the few forms of R26 there and denies anything else, as it denies `$[...]`
   and a line continuation inside a word or an operator; a name that
   `${NAME:=...}`, `${NAME=...}` or arithmetic may assign is checked as a
   target (R33.1). Inside `[[ ... ]]` it
   marks the brackets and denies parentheses, which bash reads as part of a
   pattern, and a `#` right after `|`; it reads a `[[` so wherever it is a word
   of its own, also where bash does not, which only denies more. Text that
   becomes no word must not name GH_TOKEN; a word may name it only as a literal
   argument of grep, egrep, fgrep, rg or git grep (R25). Inside an array
   assignment NAME=(...) it accepts only words, blanks, newlines (as blanks)
   and comments, and a blank or an operator right after the `)`: at any other
   token bash discards the rest of the line and runs the next line (R31.1).
   An unquoted reserved word (`{`, `in`, `if`, ...) is such a token wherever
   the tokens before the assignment make bash read it as one (after a
   function header, a for, select or case header, or coproc), so it is no
   element at any place (R32.1).
2. `shlex` splits the flattened text into words and operators.
3. `_segments` cuts the words into simple commands at the separators and sets
   redirections aside with their targets. It marks the words that bash reads
   as case patterns, where a glob is no command name: one word ending at `|`
   or `)` right after `;;`, `;&` or `;;&`, after an unquoted `case WORD in`
   (the scanner marks reserved words), or after such a pattern and `|`. The
   elements of an array assignment NAME=(...) (the scanner marks the `(`) are
   a segment of their own, where a glob is no command name either; NAME=( at
   a place where bash reads no such array is refused (R31.1). A subscript
   there or in an assignment word that may hold code is refused, also one
   that bash reads up to its matching ] across blanks and operators
   (`a[ y ]=1`; R27.1).
4. `_judge_command` skips keywords and the wrappers (command, builtin, exec,
   env, nohup, timeout, time, nice, xargs), refuses the assignment words and
   variable names that configure git or that bash evaluates
   (`_check_assignment`, `_check_name`, `_check_conditionals`; R27), by
   whatever route the command assigns them: an assignment word, a for or
   select variable, the names that read, printf -v, mapfile, getopts, wait -p
   and compgen -V take, and coproc NAME (R33.1; set -a is not followed). It
   judges the command word: nested shells (bash only), source and `.` (the
   script must not be text of the command itself: no path under /dev or
   /proc, no process substitution, and no path that is known only at run
   time (as is a ~/ path that climbs out of the home directory; R33a.1), or
   that rests on a directory, HOME or PATH that the call may change, while
   the command gives it input or sets what /proc shows of a nested bash;
   R33.2), eval, gh, git, find's
   -exec commands, launchers and privilege tools, the options and aliases that
   change how bash reads text (R28.5), the values that declare, typeset, local,
   readonly and export -a or -A may read again as a list (R29.1, R31.3), what
   makes a name run another program (hash -p, enable -f, BASH_CMDS; R29.2),
   and the forms that print the environment. In the argument lists it reads as
   options, values or code, and among a wrapper's options, a word marked
   `_SPLIT` is refused, and a word known only at run time is judged as each
   option it could be (R29.3).
   A word right after a closing `]]` is refused (bash 5.3 reads keywords
   there, bash 5.1 does not).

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
# dispatcher's bot, so these must never appear in anything it writes. Derived
# from the pipeline's sources under skills/ (P7): the HTML comment markers they
# write, the record tokens of the dispatcher's notices, and the phrases its
# comment readers match or count, with the case those readers match. Each is
# reserved in the form every reader matches, so a family's name alone (without
# its colon) and a suggestion slug that contains one stay writable; knowledge
# is an ordinary word, so only its marker form is reserved. The inspector-key
# and inspector-review markers are not reserved here: only the inspector program
# writes them (sessions have no GitHub write), and check_post refuses model
# text that carries either.
# The review wrapper's other verdict words (_VERDICT_RE in autonomous-review.sh,
# such as LGTM and Changes requested) are not reserved either: their finder
# (_fetch_agent_verdict_body in lib-review-poll.sh) reads only comments bound to
# the review bot's login or to a session ID, which no inspector write can carry.
# test_guard.MarkerDriftTests fails when the sources write a marker or token, or
# their comment-body predicates read a phrase, that is neither here nor exempt.
RESERVED_MARKERS = (
    # marker families
    "INV-25-hygiene:",
    "ac-coverage:",
    "adt-error-envelope:",
    "auto-merge-conflict:",
    "auto-merge-failure:",
    "bot-review-wait sha=",
    "ci-rollup-wait:",
    "dep-block:",
    "dev-blocked-403:",
    "dev-conflict-context-read-failed:",
    "dispatcher-convergence-breaker:",
    "dispatcher-gate-fail-breaker:",
    "dispatcher-liveness-watchdog:",
    "dispatcher-review-cap-breaker:",
    "dispatcher-review-unavailable-breaker:",
    "dispatcher-token:",
    "e2e-evidence:",
    "inv92-matched-patterns:",
    "merge-conflict-finding:",
    "no-progress-substantive-attempt:",
    "resource-terminal-intent-clear-v1:",
    "resource-terminal-intent-consume-v1:",
    "resource-terminal-intent-v1:",
    "review-aware-flip:",
    "review-disposition:",
    "review-permmode-warning:",
    "review-round-counter:",
    "review-verdict:",
    "same-head-mergeability-head-changed:",
    "same-head-mergeability-requeue:",
    "same-head-mergeability-requeue-limit:",
    "token-budget-intent-pending-v1:",
    "token-budget-intent-resolved-v1:",
    "token-budget-launch-refused-v1:",
    "token-budget-stop-v1:",
    "token-budget-warn-v1:",
    "<!-- knowledge:",
    # record tokens of the dispatcher's notices
    "INV-12-completed:",
    "INV-12-no-pr-fresh-dev:",
    "INV-12-prompt-too-long:",
    "INV-26-stall-deferral:",
    "INV-35-fresh-dev:",
    "crashed-session-non-actionable:",
    "crashed-session-retry:",
    "dev-conflict-context-stall:",
    "no-progress-substantive:",
    "non-actionable-finding:",
    "self-heal-lost-session:",
    "self-heal-non-actionable:",
    "self-heal-non-substantive:",
    "stale-verdict:",
    "reason=liveness-no-progress",
    "reason=liveness-timeout",
    # phrases the dispatcher's comment readers match or count
    "Agent Session Report",
    "Agent exited successfully but no PR was created",
    "Auto-merge failed:",
    "Dev Session ID:",
    "## E2E Verification Report",
    "Marking as stalled",
    "Review Agent:",
    "Review PASSED",
    "Review Session",
    "Review findings",
    "Review process appears to have crashed",
    "Review-round-cap circuit-breaker tripped",
    "Review-unavailable-cap circuit-breaker tripped",
    "Reviewed HEAD:",
    "Task appears to have crashed (no PR found)",
    "process not found",
)

# Where these patterns need a word boundary they use _BEFORE and _AFTER, not
# \b: \w and \b count Chinese, Japanese and Korean letters as word characters,
# so \b never holds between such a letter and an ID or a token written right
# next to it. Only an ASCII letter or digit next to one blocks a match (as in
# proposal_flow._bounded), so an underscore next to one no longer does.
_BEFORE, _AFTER = r"(?<![A-Za-z0-9])", r"(?![A-Za-z0-9])"

# Private details that must not reach a public repository, always applied
# together with the config's deny_patterns (R24, R24a, R24b). The built-ins are
# searched through _BUILTIN_SEARCH, case-insensitively except the Slack ID;
# deny_patterns are case-insensitive. Only the account ID is searched in a copy
# of the text whose GitHub Actions run and job IDs read N.
PUBLIC_PATTERNS = (
    r"issuecomment-\d+",
    _BEFORE + r"\d{12}" + _AFTER,
    r"arn:aws[\w-]*:[^\s]*:\d{12}:",
    # not pkg@1.2.3 or action@v4.1.0
    r"[\w.+-]+@[a-z0-9][\w-]*(?:\.[\w-]+)*\.[a-z]{2,}" + _AFTER,
    # Slack channel (C, and G for a private one), direct-message (D) and user
    # (U, W) IDs; upper case only: c0ffee1234 is a short commit SHA
    _BEFORE + r"[CDGUW]0[A-Z0-9]{8,10}" + _AFTER,
    _BEFORE + r"i-[0-9a-f]{8,17}" + _AFTER,
)
_ACCOUNT_ID = PUBLIC_PATTERNS[1]
_BUILTIN_SEARCH = {pattern: re.compile(pattern, re.IGNORECASE) for pattern in PUBLIC_PATTERNS}
# The e-mail pattern backtracks quadratically on a long word. This search finds
# a match exactly when it does (one local-part character before the @ is
# enough) in linear time; scan_public still reports the pattern itself.
_BUILTIN_SEARCH[PUBLIC_PATTERNS[3]] = re.compile(
    r"[\w.+-]@[a-z0-9][\w-]*(?:\.[\w-]+)*\.[a-z]{2,}" + _AFTER, re.IGNORECASE)
_BUILTIN_SEARCH[PUBLIC_PATTERNS[4]] = re.compile(PUBLIC_PATTERNS[4])
# A GitHub Actions run or job URL. Its run and job IDs are not account IDs; the
# owner, the repository and the attempt number may be (R24b).
_ACTIONS_URL = re.compile(r"(https://github\.com/[\w.-]+/[\w.-]+/actions/runs/)\d+"
                          r"((?:/attempts/\d+)?)(?:(/jobs?/)\d+)?", re.IGNORECASE)

# A GitHub token in any form; a gh write must not post one, and mask_tokens
# keeps it out of reasons and logs.
_GITHUB_TOKEN = re.compile(
    _BEFORE + r"(gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})")

# Other credential shapes a gh write must not post (R34a): (kind, detect, mask).
# A Slack webhook URL is a credential in itself: whoever has it can post. Its
# scheme and host may be written in any case; the mask takes the whole path.
_SLACK_WEBHOOK = re.compile(
    r"https://hooks\.slack\.com/(?:services|workflows|triggers)/[A-Za-z0-9_/-]+", re.IGNORECASE)
_CREDENTIAL_SHAPES = (
    ("private key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
     re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
                r"(?:.*?-----END [A-Z0-9 ]*PRIVATE KEY-----|.*)", re.S)),
    ("Slack token", re.compile(_BEFORE + r"(?:xox[abeoprs]|xapp)-[A-Za-z0-9-]+"),
     re.compile(_BEFORE + r"(?:xox[abeoprs]|xapp)-[A-Za-z0-9-]+")),
    ("Slack webhook URL", _SLACK_WEBHOOK, _SLACK_WEBHOOK),
    ("AWS access key ID", re.compile(_BEFORE + r"(?:AKIA|ASIA)[0-9A-Z]{16}" + _AFTER),
     re.compile(_BEFORE + r"(?:AKIA|ASIA)[0-9A-Z]{16}" + _AFTER)),
)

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
# text the shell computes at run time, followed by _OPAQUE where the guard does
# not see that text (a substitution, a backtick, $'...' or $"..."); _SPLIT marks
# a word that bash may turn into several words or other words (an unquoted
# expansion, "$@", a glob pattern or a brace expansion; R29.3); the protected
# characters keep quoted punctuation from shlex, which would return it as
# operators, and quoted glob characters from _items; _COND_START and _COND_END
# are the [[ and ]] that bash reads as a conditional expression (R27.4);
# _RESERVED follows an unquoted case and the reserved words that may come
# before it, and _COMPOUND a NAME= or NAME+= right before a `(` (_segments);
# _PROCESS follows the _DYN and _OPAQUE of a <(...) or >(...), which names a
# file that holds what the body prints or reads (R33.2).
# Words lose the other markers in _items; the closing ]] keeps its own
# (_judge_command).
_DYN = "\ue000"
_PUNCT = "();<>|&"
_PROTECTED = _PUNCT + "{}!" + "*?[]"
_PROTECT = str.maketrans({c: chr(0xE001 + k) for k, c in enumerate(_PROTECTED)})
_OPAQUE, _COND_OPEN, _COND_CLOSE, _SPLIT = "\ue00f", "\ue010", "\ue011", "\ue012"
_RESERVED, _COMPOUND, _PROCESS = "\ue013", "\ue014", "\ue015"
_COND_START, _COND_END = "[[" + _COND_OPEN, "]]" + _COND_CLOSE
_RESTORE = str.maketrans({**{chr(0xE001 + k): c for k, c in enumerate(_PROTECTED)},
                          _COND_OPEN: None, _RESERVED: None, _COMPOUND: None})
_UNMARK = str.maketrans({_DYN: None, _OPAQUE: None, _SPLIT: None, _COND_CLOSE: None,
                         _PROCESS: None})
_RESERVED_CHARS = re.compile("[\ue000-\ue01f]")

_SEPARATORS = {";", ";;", ";&", ";;&", "&&", "||", "|", "|&", "&", "(", ")",
               "{", "}", "!"}
_REDIRECTS = {"<", ">", ">>", ">|", "<>", "<&", ">&", "&>", "&>>", "<<<", "<<"}
_OUTPUT_REDIRECTS = {">", ">>", ">|", "<>", "&>", "&>>", ">&"}
# What gives a command input that a script path could name (R33.2): these
# redirections (the scanner drops their fd numbers, and writes a here-document
# as << with the word _HEREDOC_WORD), but for a literal < /dev/null, and a pipe.
_INPUT_REDIRECTS = {"<", "<<", "<<<", "<&", "<>"}
_HEREDOC_WORD = "-"
_INPUT = re.compile(r"<(?!\s*/dev/null(?:[\s;&|()<>]|\Z))|(?<!\|)\|(?!\|)")
_FUNCTION = re.compile(r"\([ \t]*\)|\bfunction\b")  # a function definition, or more
# Where an input redirection or a pipe feeds every command of a compound
# command: on the word that closes one (or on no word, after } or `)`), and
# into the word that starts one.
_COMPOUND_ENDS = {"", "done", "fi", "esac"}
_OPERATORS = _SEPARATORS | _REDIRECTS

_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\[[^\]]*\])?\+?=")
# A name and a [ start a subscript, which may hold ] after quote removal.
_SUBSCRIPTED = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\[")
# A name whose subscript, if any, holds no code (R27.1).
_PLAIN_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\[(?:[0-9]+|[@*])\])?")
# The text before the `(` of an array assignment NAME=(...), NAME+=(...) or
# NAME[SUBSCRIPT]=(...), and the start of an element [SUBSCRIPT]=VALUE that
# holds no code (R27.1).
_COMPOUND_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\[.*\])?\+?=", re.S)
_PLAIN_ELEMENT = re.compile(r"\[(?:[0-9]+|[@*])\]\+?=")
_ELEMENT_SUBSCRIPT = re.compile(r"\]\+?=")
_DIGITS = re.compile(r"[0-9]*")
_PARAM = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-]")
_SIMPLE_PARAM = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")
# The forms of ${...} that the scanner accepts (R26.1). P is a name with an
# optional literal subscript, a positional parameter or a special parameter.
_P = r"(?:[A-Za-z_][A-Za-z0-9_]*(?:\[(?:[0-9]+|[@*])\])?|[0-9]+|[@*#?$!-])"
_PARAM_NAME = re.compile(_P)
_PARAM_BARE = re.compile(r"\$\{#?" + _P + r"\}")  # ${P} or ${#P}
_PARAM_OPERATOR = re.compile(r":?[-=+?]|##?|%%?|/[/#%]?|\^\^?|,,?")
_PARAM_SUBSTRING = re.compile(r":[ \t]*-?[0-9]+(?::[ \t]*-?[0-9]+)?\}")
_PARAM_TRANSFORM = re.compile(r"@[QEAaUuLKk]\}")
# What arithmetic may hold besides parentheses, parameters and # (R26.2).
_ARITH_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_"
                         " \t\n+-*/%<>=&|^~!?:,")
_MAX_ARITH_DEPTH = 8
_CONTINUED_PAREN = re.compile(r"(?:\\\n)+\(")
_META = ";&|()<>"
_BREAKS = " \t\n;&|()"  # what a word starts after (with a blank)
_WORD_ENDS = " \t\n" + _META  # what a word ends at, for _Scanner.word
_COND_FOLLOW = frozenset(("", " ", "\t", "\n") + tuple(_META))  # what may follow [[ or ]]
_HOME_PREFIX = re.compile("^" + _DYN + r"\$(?:HOME|\{HOME\})(?=/)")  # a quoted "$HOME"/...
_BRACE_EXPANSION = re.compile(r"\{[^{}]*(?:,|\.\.)[^{}]*\}")
# $@ and NAME[@] become several words even when quoted (R29.3), and so does a
# ${...} that holds them at any depth, as in "${x:-$@}" (R31.4). ${#P} is a number.
_ALL_ELEMENTS = re.compile(r"\$\{?(?:@|[A-Za-z_][A-Za-z0-9_]*\[@\])")
_HOLDS_ELEMENTS = re.compile(r"\$@|\$\{@|\[@\]|\$\{![A-Za-z_][A-Za-z0-9_]*@")
_LENGTH = re.compile(r"\$\{#" + _P + r"\}")
# What may follow the ) of an array assignment: anything else continues the
# word, which makes it a plain string assignment (R31.1).
_ARRAY_FOLLOW = frozenset(("", " ", "\t", "\n", ";", "&", "|", ")", "<", ">"))
# A backslash before one of these inside NAME=(...) is read differently by
# bash 5.1 and 5.3 inside $(...), <(...) and >(...) (R31.1).
_ARRAY_ESCAPED = frozenset(" \t;&|<>()")
# bash's reserved words (word_token_alist in parse.y). bash reads the elements
# of NAME=(...) with its normal lexer, and the tokens before the assignment
# decide which of these words it reads as reserved there; its array reader
# rejects such a word (R32.1). A word is one of them only unquoted and whole:
# it ends at a blank, an operator or the end, after any line continuations;
# <( and >( go on with the word.
_RESERVED_WORDS = ("!", "[[", "]]", "{", "}", "case", "coproc", "do", "done", "elif", "else",
                   "esac", "fi", "for", "function", "if", "in", "select", "then", "time",
                   "until", "while")
_RESERVED_ELEMENT = re.compile("(%s)" % "|".join(re.escape(word) for word in _RESERVED_WORDS)
                               + r"(?:\\\n)*(?=[ \t\n;&|()]|[<>](?!\()|\Z)")
_TILDE_WORD = re.compile(r"~[^/]*")  # ~, ~+, ~- or ~USER: a directory known at run time
_ENVIRON = re.compile(r"environb?(?![a-z])", re.IGNORECASE)
_GLOB = re.compile(r"[*?\[]")
_ISSUE_NUMBER = re.compile(r"[0-9]+")

# { } and ! are keywords only in front of a command; elsewhere they are words
# (`find . ! -name x -exec ...`, `test ! -v x`), which _segments keeps.
_KEYWORDS = {"if", "then", "elif", "else", "fi", "while", "until", "do", "done",
             "esac", "in", "{", "}", "!"}
_NO_COMMAND_KEYWORDS = {"for", "select", "case"}
# The words that start a compound command: after `coproc NAME` they make NAME
# the coprocess's name, not a command.
_COMPOUND_STARTS = {"{", "if", "while", "until", "for", "select", "case", "[["}
# The reserved words that may come before case in one segment, and case itself:
# the scanner marks them where they are unquoted words of their own.
_CASE_LEADERS = {"then", "else", "elif", "do", "if", "while", "until"}
_MARKED_WORDS = ("case",) + tuple(sorted(_CASE_LEADERS))
_CASE_ITEM_ENDS = (";;", ";&", ";;&")
# Nested shells: bash text is judged; the others read text in their own way
# (sh is dash on Ubuntu, and zsh runs `=gh ...` as gh), so they are denied (R28.4).
_BASH_NAMES = {"bash", "rbash"}
_OTHER_SHELLS = {"sh", "dash", "ash", "zsh", "ksh", "mksh"}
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
_MAX_FIND_RUN_TIME = 32  # words known only at run time that one find may have (R29.3)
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
# git -c); the pagers only as cat or empty. No other route may assign them or
# the sets below either, whatever the value (_check_name with target; R33.1): a
# for or select variable, the := and = forms of ${...}, the names that read,
# printf -v, mapfile, readarray, getopts, wait -p and compgen -V take, coproc
# NAME, {NAME} before a redirection, and a name in arithmetic. Not followed:
# set -a, which exports what later commands assign.
_GIT_ENV_NAMES = {"GIT_SSH", "GIT_SSH_COMMAND", "GIT_EXEC_PATH", "GIT_ASKPASS",
                  "SSH_ASKPASS", "GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "GIT_EXTERNAL_DIFF",
                  "GIT_PROXY_COMMAND", "GIT_TEMPLATE_DIR"}
_PAGER_NAMES = {"GIT_PAGER", "PAGER"}
# Variables whose value bash runs as code: PS4 when it traces, BASH_ENV and ENV
# when a shell starts; an environment entry BASH_FUNC_<name>%% defines a function.
_SHELL_CODE_NAMES = {"PS4", "BASH_ENV", "ENV"}
# Variables that change how bash reads text: its options (R28.5) and its aliases.
_READING_NAMES = {"BASHOPTS", "SHELLOPTS", "BASH_ALIASES"}
# Variables with the integer attribute, whose assignments bash evaluates as
# numbers (declare -p in bash 5.1.16 and 5.3.9; BASHPID, EUID, PPID and UID
# ignore or refuse assignments).
_INTEGER_NAMES = {"RANDOM", "SRANDOM", "OPTIND", "HISTCMD"}
_ASSIGNERS = {"export", "declare", "typeset", "local", "readonly"}
# Commands whose arguments the guard reads as options, values or code; there a
# word that bash may turn into several words or other words is refused (R29.3),
# as it is among the options of the wrappers (_find_command).
_ARGUMENT_LISTS = _BASH_NAMES | _ASSIGNERS | {"find", "git", "gh", "eval", "trap", "set",
                                              "shopt", "alias", "hash", "enable"}
# Builtins with variable names among their operands or option values (R27.1),
# with the option letters that take a value.
_NAME_BUILTINS = {"read": "adinNptu", "printf": "v", "mapfile": "dnOsuCc",
                  "readarray": "dnOsuCc", "getopts": "", "wait": "p", "unset": "",
                  "compgen": "AGWFCXPSoV", "test": None, "[": None}
# The option values among them that name a variable to assign (compgen -V: bash 5.3).
_NAME_OPTIONS = {("read", "a"), ("printf", "v"), ("wait", "p"), ("compgen", "V")}
_ARITH_TESTS = {"-eq", "-ne", "-lt", "-le", "-gt", "-ge"}
# A name that bash reads or assigns in arithmetic: not after $ or ${ (R33.1).
_ARITH_NAME = re.compile(r"(?<![$\w{])[A-Za-z_][A-Za-z0-9_]*")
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
               "auth status, api (GET only), version or --version alone")
# gh version and gh --version, with no other argument: they only print.
_GH_VERSION_CALLS = (["version"], ["--version"])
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
_TOO_DEEP = "the command nests shells or substitutions too deeply to check; split it up"
_PARAM_FORM = ("this ${...} form is not allowed in this session; compute the value in its own "
               "command first, then use ${name}")
_ARITH_FORM = ("this arithmetic form is not allowed in this session; compute the value in "
               "its own command first")
_OLD_ARITHMETIC = "use $((...)) instead of $[...]"
_DOLLAR_SUBSHELL = ("a $(( that bash reads as a command substitution cannot be checked; for "
                    "a subshell write $( ( with a space")
_CONTINUATION = ("a line continuation inside a word or an operator cannot be checked; join "
                 "the lines")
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
_SUBSCRIPT = ("an array subscript other than digits, @ or * cannot be checked (bash "
              "evaluates it, and it can run commands); write the index as digits, as in "
              "a[0]=x")
_LET = "use (( ... )) instead of let"
_INTEGER_ATTRIBUTE = ("%s -i makes bash evaluate every value as a number, which can run "
                      "commands; compute the number with $((...)) instead")
_NAMEREF = ("%s -n (a reference to another variable) is not allowed in this session; use "
            "the variable's own name instead")
_INTEGER_VALUE = ("%s is evaluated as a number, which can run commands; assign it digits "
                  "only, as in OPTIND=1")
_INTEGER_TARGET = ("%s is evaluated as a number, which can run commands; read into another "
                   "variable")
_QUOTED_COMPOUND = ("%s reads a quoted value that starts with ( again as a list, which can "
                    "run commands; write the list unquoted, as in %s -a a=(x y)")
_ARRAY_TOKEN = ("the %s inside an array assignment NAME=(...) makes bash discard the rest of "
                "the line and run the next line; write the elements as plain words (quote an "
                "operator character), or assign them one at a time, as in a[0]=x")
_ARRAY_RESERVED = ("the reserved word %s as an unquoted element of an array assignment "
                   "NAME=(...) can make bash discard the rest of the line and run the next "
                   "line; quote it, as in '%s', or assign the elements one at a time, as in "
                   "a[0]=x")
_ARRAY_ESCAPE = ("a backslash before a blank or one of ; & | < > ( ) inside an array "
                 "assignment NAME=(...) is read differently by bash 5.1 and 5.3; write the "
                 "elements as plain words in single quotes, or assign them one at a time")
_ARRAY_END = ("a word goes on right after the ) of an array assignment NAME=(...), which "
              "makes it a plain string; put a blank or ; after the )")
_ARRAY_HEREDOC = ("a here-document cannot start on the line where a multi-line array "
                  "assignment NAME=(...) starts; end the array first, or write it on one line")
_ARRAY_POSITION = ("an array assignment NAME=(...) may only start a command, follow other "
                   "assignments, a keyword, time or coproc, or be an operand of export, "
                   "declare, typeset, local or readonly; write it there, or assign the "
                   "elements one at a time, as in a[0]=x")
_MAPFILE_CALLBACK = ("mapfile -C and readarray -C run a command the guard cannot follow; read "
                     "the lines first, then loop over them")
_READING = ("%s changes how bash reads commands, which the guard cannot follow; run the "
            "command directly")
_DYNAMIC_OPTION = ("the shell options or aliases are computed at run time and cannot be "
                   "checked; write them literally")
_NOT_BASH = ("%s does not read commands the way bash does, so the guard cannot judge them; "
             "run it with bash -c instead")
_PROCESS_SUBSHELL = ("a <(( or >(( cannot be checked (bash finds its end without "
                     "here-documents); for a subshell write <( ( with a space")
_COND_PAREN = ("parentheses inside [[ ]] cannot be checked (bash reads them as part of a "
               "pattern or a regular expression); put the pattern in a variable first, as in "
               "re='^(a|b)$'; [[ $x =~ $re ]]")
_COND_HEREDOC = "a << inside [[ ]] cannot be checked; end the [[ ]] first"
_COND_UNCLOSED = _PARSE % "a [[ has no closing ]]"
_COND_COMMENT = ("a # right after | cannot be checked after [[ (bash reads it as text in a "
                 "[[ ]] expression and as a comment after a pipe); quote the #")
_COND_AFTER = ("end the [[ ]] with ; or a newline before the next word (bash 5.1 and 5.3 "
               "read a word right after ]] differently)")
_LOOKUP = "%s makes a name run another program; run the program by its own name"
_RUN_TIME_VALUE = ("%s reads a value with $, a substitution, a backtick or ~ again as a list "
                   "when the name is an array, which can run commands; assign the value first "
                   "(NAME=VALUE), then run %s on the name alone")
_SPLIT_WORD = ("%s in the arguments of %s can become several words or other words at run "
               "time (an unquoted $, substitution, backtick, glob or brace expansion, or "
               "\"$@\"); quote it, write the option literally or write the words out")
_RUN_TIME_OPTIONS = ("the options of %s are computed at run time and cannot be checked; "
                     "write them literally")
_RUN_TIME_SHELL_OPTION = ("a word computed at run time in %s's options could be an option "
                          "such as -c, which makes the next word code; write the options "
                          "literally and put -- before a script name")
_SCRIPT_FILE = "write the script to a file and run it by its literal path"
_DEVICE_SCRIPT = ("%s cannot read a script from %s: a path under /dev or /proc can name "
                  "standard input or a file descriptor, whose text the guard cannot check; "
                  + _SCRIPT_FILE)
_PROCESS_SCRIPT = ("%s cannot read a script from a process substitution <(...), whose text "
                   "the guard cannot check; " + _SCRIPT_FILE)
_FED_SCRIPT = ("%s reads a script whose path %s, while the command gives it text that the "
               "path could name: input (a here-document, a here-string, <, a pipe or a "
               "process substitution), or what /proc shows of it (exec -a, exec -c, env -i, "
               "or a variable set for the command with a newline or a run-time value); "
               + _SCRIPT_FILE)
_RUN_TIME_PATH = "is known only at run time"
_MOVING_PATH = "rests on %s, which this call may change"
_DIRECTORY = "the directory"
_SOURCE_OPTION = "%s with an option is not supported here; give it the script's literal path"
_XARGS_REPLACE = ("the xargs replace string is computed at run time and cannot be checked; "
                  "write it literally")
_FIND_WORD = ("%s in the arguments of find could be an action such as -exec, which runs "
              "the next words as a command, and %s")
_FIND_RUN_TIME = ("this find has more than %d words computed at run time to check; write "
                  "them out or split the command" % _MAX_FIND_RUN_TIME)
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
    text = _GITHUB_TOKEN.sub("***", text)
    for _, _, mask in _CREDENTIAL_SHAPES:
        text = mask.sub("***", text)
    return text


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
                if tool_input.get("run_in_background"):
                    raise _Deny("run the command in the foreground: a background Bash "
                                "call outlives the guard's check of what it does")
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
    # R33.2 (_judge_script, _check_scripts): fed while the commands being
    # judged get input of their own; feeds, inputs and functions once the call
    # holds input that later commands inherit, any input, a function definition.
    fed: bool = False
    feeds: bool = False
    inputs: bool = False
    functions: bool = False
    named: Set[str] = dataclasses.field(default_factory=set)  # of HOME and PATH (_named)
    scripts: List[Tuple[str, bool, Tuple[str, ...]]] = dataclasses.field(default_factory=list)


def _judge_bash(command, cfg, cwd, secrets):
    if not isinstance(command, str) or not command.strip():
        raise _Deny("the Bash call has no command")
    if len(command) > _MAX_COMMAND_CHARS:
        raise _Deny("the command is too long to check; write large files with the Write tool")
    ctx = _Ctx(cfg, cwd, command, secrets)
    verdict = None
    try:
        _judge_shell(command, ctx, 0)
        _check_scripts(ctx)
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
        raise _Deny(_TOO_DEEP)
    if _RESERVED_CHARS.search(text):
        raise _Deny("the command contains private-use Unicode characters; remove them")
    scanner = _Scanner(text)
    flat = scanner.scan()
    if len(flat) > _MAX_WORD_TEXT_CHARS:
        raise _Deny("the command is too long to check outside here-documents; put long "
                    "text in a file (Write tool or a quoted here-document)")
    if _INPUT.search(flat) or _PROCESS in flat:
        # A substitution's body inherits the input of the command it is in, a
        # {NAME}< keeps its file descriptor open for later commands, and a
        # process substitution (which has a body) is a file that a variable
        # or a parameter may come to name.
        ctx.inputs = True
        ctx.feeds = ctx.feeds or bool(scanner.bodies) or scanner.named_input
    ctx.functions = ctx.functions or bool(_FUNCTION.search(flat))
    for body in scanner.bodies:
        _judge_shell(body, ctx, depth + 1)
    tokens = _words(flat)
    _check_conditionals(tokens)
    fed = ctx.fed  # of the command whose text this is (eval, bash -c, trap)
    for segment in _segments(tokens):
        ctx.fed = fed or segment.fed
        ctx.feeds = ctx.feeds or segment.feeds
        _judge_segment(segment, ctx, depth)
    ctx.fed = fed


def _check_scripts(ctx):
    """R33.2, once the whole call is read: a script path that is not fixed
    must not go with text of the call that it could name. Not fixed is a path
    known only at run time, and one that rests on something the call changes
    (_judge_script): the directory, or HOME or PATH when a word names them.
    Such text is the input of the path's own command, input that the call
    hands on to later commands (`feeds`: a redirection on a compound command
    or a subshell, a pipe into one, exec with one, {NAME}<, coproc, a process
    substitution, and any input next to a substitution), and any input at all
    once the call defines a function, which gets its input where it is
    called."""
    feeds = ctx.feeds or (ctx.functions and ctx.inputs)
    for name, fed, rests_on in ctx.scripts:
        changed = [what for what in rests_on
                   if what in ctx.named or (what == _DIRECTORY and ctx.changes_dir)]
        if (fed or feeds) and (changed or not rests_on):
            how = _MOVING_PATH % changed[0] if changed else _RUN_TIME_PATH
            raise _Deny(_FED_SCRIPT % (name, how))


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
    """Text for a reason or log: without the scanner's markers."""
    return text.translate(_UNMARK)


# Which backslashes bash 5.1 removes from a backtick body, by where the
# backtick sits. It always removes the one in \$, \` and \\ (_BQ_PLAIN:
# unquoted, and in an unquoted here-document, between double quotes there
# too). Inside "..." it also removes the one in \" (_BQ_DQUOTE). A backtick
# inside ${...} or arithmetic is denied (R26).
_BQ_PLAIN, _BQ_DQUOTE = range(2)


class _Scanner:
    """One pass over shell text, the way bash reads it (see the module docstring).

    scan() returns the text for shlex and fills `bodies` with the command and
    process substitutions to judge. With in_subst=True the scanner reads the
    body of a `$(`, `<(` or `>(` and stops after its closing `)`; skip_subst()
    returns that position. It reads that body the way bash 5.1 finds its end,
    which knows no (( ... )): its here-documents, comments and `case` count
    there. Where bash 5.1 finds the end without here-documents, at a `$((`,
    `<((` or `>((` that it reads as arithmetic first, the text is denied
    (R26, R28.6), as is `case` in a body, which bash 5.3's full parser reads
    otherwise. `memo` caches substitution ends per position, so text that bash
    would reread is not rescanned exponentially. Inside `[[ ... ]]` (`cond`)
    bash reads parentheses as part of a pattern, where `<<` means nothing, and
    a `|#` in a regular expression is text but a comment after a pipe
    (`_cond_bracket`). Unquoted expansions get _SPLIT, and so does `"$@"`.
    Inside an array assignment NAME=(...) (`array`) bash reads only words,
    blanks, newlines and comments; `_array_char` denies anything else, since
    bash discards the rest of the line there and runs the next one (R31.1).
    That includes an unquoted reserved word as an element (R32.1).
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
        self.cond = False  # inside [[ ... ]]
        self.array = False  # inside the elements of NAME=(...)
        self.named_input = False  # a {NAME}< was read: its descriptor stays open (R33.2)
        self.word = (start, 0)  # where the current word began: in the text and in out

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
            if self.array and self._array_char(c):
                continue
            if self._word_start(_WORD_ENDS):
                self.word = (self.i, len(self.out))
            elif c in "<>" and not s.startswith("(", self.i + 1):
                self._redirect_word()
            elif (c == "(" and not self.cond
                  and _COMPOUND_WORD.fullmatch(s, self.word[0], self.i)):
                self._put(_COMPOUND + c, 1)  # NAME=( starts an array's elements
                self.array = True
                continue
            if c == "\\":
                self._escape()
            elif c == "'":
                self._single_quoted()
            elif c == '"':
                self._double_quoted()
            elif c == "`":
                self._backquoted(_BQ_PLAIN)
                self.out.append(_SPLIT)
            elif c == "$":
                self._dollar(quoted=False)
            elif c in "<>" and s.startswith("(", self.i + 1):
                if s.startswith("((", self.i + 1):
                    raise _Deny(_PROCESS_SUBSHELL)
                self.i += 2
                self._substitution()
                self.out.append(_PROCESS)
            elif s.startswith("<<<", self.i):
                self._put("<<<", 3)
            elif s.startswith("<<", self.i):
                if self.cond:
                    raise _Deny(_COND_HEREDOC)
                self._heredoc_operator()
            elif c == "\n":
                self._put(" ; ", 1)
                self._heredoc_bodies()
            elif c == "#" and self._word_start():
                if self.cond and self._word_start("|"):
                    raise _Deny(_COND_COMMENT)
                end = s.find("\n", self.i)
                end = len(s) if end < 0 else end
                _check_dropped(s[self.i:end])
                self.i = end
            elif c in "0123456789" and self._word_start():
                self._fd_number()
            elif c in "()" and self.cond:
                raise _Deny(_COND_PAREN)
            elif c == "(" and not self.in_subst and s.startswith("((", self.i):
                if not self._arithmetic(self.i + 2, command=True):
                    self._put(c, 1)  # two subshells: ( (
            elif self.in_subst and c == "(":
                self.parens += 1
                self._put(c, 1)
            elif self.in_subst and c == ")":
                if not self.parens:
                    if self.heredocs:
                        raise _Deny(_NO_TERMINATOR % self.heredocs[0][0])
                    if self.cond:
                        raise _Deny(_COND_UNCLOSED)
                    self.i += 1
                    return
                self.parens -= 1
                self._put(c, 1)
            elif self.in_subst and self._at_word("case"):
                raise _Deny("case ... esac inside $(...) cannot be checked; use if/elif "
                            "instead, or quote the word ('case') where it is only an argument")
            elif c in "[]" and not self.array and self._cond_bracket():
                pass
            elif (c in "cdeituw" and not (self.in_subst or self.cond or self.array)
                  and self._reserved()):
                pass
            else:
                self._put(c, 1)
        if self.array:
            raise _Deny(_PARSE % "an array assignment NAME=( has no closing )")
        if self.in_subst:
            raise _Deny(_PARSE % "a $(, <( or >( has no closing )")
        if self.heredocs:
            raise _Deny(_NO_TERMINATOR % self.heredocs[0][0])
        if self.cond:
            raise _Deny(_COND_UNCLOSED)

    def _array_char(self, c):
        """Read c inside the elements of NAME=(...), where bash's reader takes
        only words, blanks, newlines and comments (R31.1). At any other token
        bash reports an error, discards the rest of the line and goes on with
        the next line, so a here-document or a quote later on that line never
        takes effect: such a token is denied, as is a backslash that bash 5.3
        reads differently there inside $(...). A newline is a blank there, not
        a `;`. A ) ends the elements; a word that goes on right after it makes
        the whole word a plain string assignment, which runs the next words as
        a command. An element that is an unquoted reserved word is denied too:
        the tokens before the assignment decide whether bash reads it as one
        (`{` after a function header, `in` in bash 5.1 while a for, select or
        case header waits for it, nearly all of them two tokens after coproc
        or function), and the reader rejects a reserved word like any other
        token (R32.1). Returns True when c was read here."""
        s, i = self.s, self.i
        nxt = s[i + 1:i + 2]
        reserved = self._word_start(_WORD_ENDS) and _RESERVED_ELEMENT.match(s, i)
        if reserved:
            raise _Deny(_ARRAY_RESERVED % (reserved.group(1), reserved.group(1)))
        if c == ")":
            if nxt not in _ARRAY_FOLLOW or (nxt in ("<", ">") and s.startswith("(", i + 2)):
                raise _Deny(_ARRAY_END)
            self.array = False
            self._put(c, 1)
            return True
        if c in ";&|(" or (c in "<>" and nxt != "("):
            raise _Deny(_ARRAY_TOKEN % c)
        if c == "\\" and nxt in _ARRAY_ESCAPED:
            raise _Deny(_ARRAY_ESCAPE)
        if c == "\n":
            if self.heredocs:  # its body would start inside the elements
                raise _Deny(_ARRAY_HEREDOC)
            self._put(" ", 1)
            return True
        return False

    def _word_start(self, breaks=_BREAKS):
        """True when the next character starts a word: at the start or after one
        of `breaks` (bash starts a comment at a # right after `)` too). An
        escaped blank (`a\\ #b`) is part of the word before it, like any
        escaped character."""
        for piece in reversed(self.out):
            if piece:
                escaped = len(piece) == 2 and piece[0] == "\\"  # from _escape
                return not escaped and piece[-1] in breaks
        return True

    def _cond_bracket(self):
        """[[ or ]] as a word of its own starts or ends a conditional expression.
        bash reads [[ so only where a command starts; the scanner does wherever
        [[ is such a word (`echo [[`, `x=1 [[`), and there it only denies more
        than outside: parentheses, << and a # right after | are denied, and the
        rest is read as outside."""
        s, word = self.s, "]]" if self.cond else "[["
        if not (s.startswith(word, self.i) and self._word_start()):
            return False
        end = self.i + 2
        while s.startswith("\\\n", end):  # bash joins the lines first
            end += 2
        if s[end:end + 1] not in _COND_FOLLOW:
            return False
        self._put(_COND_END if self.cond else _COND_START, 2)
        self.cond = not self.cond
        return True

    def _redirect_word(self):
        """A {NAME} or {NAME[SUBSCRIPT]} right before < or > is no word: bash
        stores the redirection's file descriptor in that variable and runs the
        words after it as the command. It is dropped, and the name is checked
        as the target of an assignment (R27.1, R33.1); bash evaluates the
        subscript."""
        begin, at = self.word
        raw = self.s[begin:self.i]
        if not (raw.startswith("{") and raw.endswith("}") and self.out[-1:] == ["}"]):
            return
        name = raw[1:-1]
        if _PLAIN_NAME.fullmatch(name) or (_SUBSCRIPTED.match(name) and name.endswith("]")):
            _check_word(name)
            _check_name(name, target=True)
            self.named_input = self.named_input or self.s[self.i] == "<"
            del self.out[at:]
            self.out.append(" ")

    def _reserved(self):
        """Mark an unquoted case, or a reserved word that may come before it,
        as a word of its own (_MARKED_WORDS): a quoted one is no reserved word."""
        for word in _MARKED_WORDS:
            if self._at_word(word):
                self._put(word + _RESERVED, len(word))
                return True
        return False

    def _at_word(self, word):
        end = self.i + len(word)
        while self.s.startswith("\\\n", end):  # bash joins the lines first
            end += 2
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
        s, i = self.s, self.i
        nxt = s[i + 1:i + 2]
        if not nxt:
            raise _Deny(_PARSE % "it ends with a lone backslash")
        if nxt != "\n":
            self.out.append("\\" + nxt.translate(_PROTECT))
            self.i += 2
            return
        # A line continuation. bash joins the lines before it reads the text,
        # while the scanner reads words and operators in the raw text (R26.5):
        # allowed between words and after | & ; or ( in front of a word.
        j = i
        while s.startswith("\\\n", j):
            j += 2
        before, after = s[i - 1:i], s[j:j + 1]  # "" at either end of the text
        if not (before in " \t\n" or after in " \t\n"
                or (before in "|&;(" and after not in _META)):
            raise _Deny(_CONTINUATION)
        self.i = j

    def _single_quoted(self):
        end = self.s.find("'", self.i + 1)
        if end < 0:
            raise _Deny(_PARSE % "a single quote is not closed")
        self.out.append(self.s[self.i:end + 1].translate(_PROTECT))
        self.i = end + 1

    def _double_quoted(self):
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
                self._backquoted(_BQ_DQUOTE)
            else:
                self._put(c.translate(_PROTECT), 1)

    def _backquoted(self, rule):
        """`...` runs to the next unescaped backtick; `rule` (see _BQ_PLAIN) says
        which backslashes bash removes from the body."""
        s, j, body = self.s, self.i + 1, []
        while j < len(s) and s[j] != "`":
            if s[j] == "\\" and j + 1 < len(s):
                nxt = s[j + 1]
                if nxt in "$`\\" or (nxt == '"' and rule == _BQ_DQUOTE):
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
        self.out.append(_DYN + _OPAQUE)
        self.i = j + 1

    def _dollar(self, quoted):
        s, i = self.s, self.i
        nxt = s[i + 1:i + 2]
        if s.startswith("\\\n", i + 1) or (nxt == "(" and _CONTINUED_PAREN.match(s, i + 2)):
            raise _Deny(_CONTINUATION)  # bash joins the lines before it reads the $
        elements = _ALL_ELEMENTS.match(s, i)
        if s.startswith("$((", i):
            self._arithmetic(i + 3)
        elif nxt == "(":
            self.i = i + 2
            self._substitution()
        elif nxt == "[":
            raise _Deny(_OLD_ARITHMETIC)
        elif nxt == "{":
            end = self._parameter_end(i)
            raw = s[i:end]
            _check_dropped(raw)
            self.out.append(_DYN + raw if _SIMPLE_PARAM.fullmatch(raw) else _DYN)
            self.i = end
            # "${x:-$@}" and "${x:-${a[@]}}" become several words too (R31.4)
            elements = _HOLDS_ELEMENTS.search(raw) and not _LENGTH.fullmatch(raw)
        elif nxt in ("'", '"') and not quoted:
            if nxt == "'":
                self._ansi_c()
            else:
                self._put(_DYN + _OPAQUE, 1)  # $"..." is translated text; the string follows
            return  # quoting: one word
        elif _PARAM.match(s, i + 1):
            match = _PARAM.match(s, i + 1)
            self.out.append(_DYN + "$" + match.group(0))
            self.i = match.end()
        else:
            self._put("$", 1)
            return
        if not quoted or elements:
            self.out.append(_SPLIT)  # word splitting and globbing, or "$@" (R29.3)

    def _substitution(self):
        """$(, <( or >(: self.i is just after the `(`; the body is judged as commands."""
        start = self.i
        end = self._substitution_end(start)
        self.bodies.append(self.s[start:end - 1])
        self.out.append(_DYN + _OPAQUE)
        self.i = end

    def _substitution_end(self, start):
        """Where the $(, <( or >( whose body starts at `start` ends."""
        end = self.memo.get(start)
        if end is None:
            end = _Scanner(self.s, start, True, self.memo).skip_subst()
            self.memo[start] = end
        return end

    def _arithmetic(self, j, command=False):
        """The text of $((...)) from j, or of the (( command (`command`), which
        bash evaluates as a number. Only what R26.2 lists is accepted; text
        that could hold code is denied, not judged.

        bash decides at the ) that closes the second (: with another ) after
        it, the text is arithmetic. A (( that is not is two subshells, and
        False is returned with nothing consumed; a $(( that is not is denied.
        When bash expands $((...)) it reads a # after a blank as a comment and
        counts the parentheses inside a ${...}, so neither is accepted.
        """
        s, start = self.s, self.i
        semicolons = command and _after_for(s, start)
        depth, bad = 0, False
        while True:
            if j >= len(s):
                raise _Deny(_PARSE % "an arithmetic expansion is not closed")
            c = s[j]
            if c == "$":
                j = self._arithmetic_dollar(j)
                continue
            if c == "(":
                depth += 1
                if depth > _MAX_ARITH_DEPTH:
                    raise _Deny(_TOO_DEEP)
            elif c == ")" and depth:
                depth -= 1
            elif c == ")":
                if s.startswith(")", j + 1):
                    break
                if command:
                    return False
                raise _Deny(_DOLLAR_SUBSHELL)
            elif c in "\\'\"`" or (c == "#" and s[j - 1] in " \t\n"):
                raise _Deny(_ARITH_FORM)
            elif not (c in _ARITH_CHARS or c == "#" or (c == ";" and semicolons)):
                bad = True  # [ ] { } and the like: the closing ) decides what this is
            j += 1
        if bad:
            raise _Deny(_ARITH_FORM)
        end = j + 2
        _check_arithmetic_names(s[start:end])
        _check_dropped(s[start:end])
        self.out.append(" ; " if command else _DYN)
        self.i = end
        return True

    def _arithmetic_dollar(self, j):
        """A $ in arithmetic at j: a plain parameter or an accepted ${...}."""
        s = self.s
        if s.startswith("${", j):
            return self._parameter_end(j, arith=True)
        if s.startswith("$[", j):
            raise _Deny(_OLD_ARITHMETIC)
        match = _PARAM.match(s, j + 1)
        if not match:
            raise _Deny(_ARITH_FORM)  # $( $(( $' $" or a lone $
        return match.end()

    def _parameter_end(self, i, arith=False):
        """Where the ${...} at i ends. Only the forms of R26.1 are accepted: bash
        rereads the text of the others, which may hold code. With `arith` the
        ${...} sits in arithmetic (see _arithmetic)."""
        s, j = self.s, i + 2
        if s.startswith("!", j) and not s.startswith("!}", j):
            raise _Deny(_PARAM_FORM)  # indirection; ${!} is the special parameter
        if s.startswith("#", j):
            length = _PARAM_NAME.match(s, j + 1)
            if length and s.startswith("}", length.end()):
                return length.end() + 1
        name = _PARAM_NAME.match(s, j)
        if not name:
            raise _Deny(_PARAM_FORM)
        j = name.end()
        if s.startswith("}", j):
            return j + 1
        operator = _PARAM_OPERATOR.match(s, j)
        if operator:
            if operator.group().endswith("="):  # ${NAME:=WORD} and ${NAME=WORD} assign
                _check_name(name.group(), target=True)
            return self._parameter_text(operator.end(), arith)
        form = _PARAM_SUBSTRING.match(s, j) or _PARAM_TRANSFORM.match(s, j)
        if not form:
            raise _Deny(_PARAM_FORM)
        return form.end()

    def _parameter_text(self, j, arith):
        """The text after a ${...} operator, from j to the }: literal characters
        and plain parameters only. Returns the position after the }."""
        s = self.s
        while True:
            if j >= len(s):
                raise _Deny(_PARSE % "a ${ has no closing }")
            c = s[j]
            if c == "}":
                return j + 1
            if c == "$":
                if s.startswith("$[", j):
                    raise _Deny(_OLD_ARITHMETIC)
                if s.startswith("${", j):
                    nested = _PARAM_BARE.match(s, j)
                    if not nested:
                        raise _Deny(_PARAM_FORM)
                    j = nested.end()
                    continue
                if s[j + 1:j + 2] in ("(", "'", '"'):
                    raise _Deny(_PARAM_FORM)
            elif c in "\\'\"`" or (c in "<>" and s.startswith("(", j + 1)):
                raise _Deny(_PARAM_FORM)
            elif arith and (c in "()" or (c == "#" and s[j - 1] in " \t\n")):
                raise _Deny(_ARITH_FORM)
            j += 1

    def _ansi_c(self):
        s, j = self.s, self.i + 2
        while j < len(s) and s[j] != "'":
            j += 2 if s[j] == "\\" else 1
        if j >= len(s):
            raise _Deny(_PARSE % "a $'...' string is not closed")
        _check_dropped(s[self.i:j + 1])
        self.out.append(_DYN + _OPAQUE)
        self.i = j + 1

    def _heredoc_operator(self):
        """<<WORD or <<-WORD: the body starts after the current line. The
        operator stays, with a fixed word, as a redirection of its command."""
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
        self.out.append(" << %s " % _HEREDOC_WORD)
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

    def _expanded(self, text):
        """An unquoted here-document body, which bash expands like the inside of
        "..." without its quotes: only its $..., `...` and \\ parts matter."""
        sub = _Scanner(text)
        while sub.i < len(text):
            c = text[sub.i]
            if c == "\\":
                sub.i += 2
            elif c == "$":
                sub._dollar(quoted=True)
            elif c == "`":
                sub._backquoted(_BQ_PLAIN)
            else:
                sub.i += 1
        self.bodies.extend(sub.bodies)


def _after_for(s, i):
    """True when the (( at i follows the keyword for: bash splits the text of
    an arithmetic for loop at its two semicolons."""
    j = i
    while j and s[j - 1] in " \t":
        j -= 1
    return j >= 3 and s[j - 3:j] == "for" and (j == 3 or s[j - 4] in " \t\n;&|(){}")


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
    """One simple command: its words and its (operator, target) redirections.
    reserved tells which words the scanner marked; pattern is set when the one
    word is a case pattern, and elements when the words are the elements of
    an array assignment NAME=(...) in the command, which go to arrays.
    subscript is set when a subscript there or in an assignment word may hold
    code (R27.1; _segments). fed is set when the command gets input of its
    own, and feeds when its input reaches other commands too (R33.2; _feed)."""
    words: List[str] = dataclasses.field(default_factory=list)
    redirects: List[Tuple[str, str]] = dataclasses.field(default_factory=list)
    reserved: List[bool] = dataclasses.field(default_factory=list)
    pattern: bool = False
    elements: bool = False
    subscript: bool = False
    arrays: List["_Segment"] = dataclasses.field(default_factory=list)
    fed: bool = False
    feeds: bool = False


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
    """(is_operator, text, token) per token, with the token as the scanner wrote
    it. Quoted punctuation still holds its placeholders here, so only unquoted
    punctuation becomes an operator, and the token tells which marks a word has
    and whether it starts with an unquoted [."""
    for token in tokens:
        if token and all(c in _PUNCT for c in token):
            for op in _split_operators(token):
                yield True, op, op
        elif token in ("{", "}", "!"):
            yield True, token, token
        else:
            word = token.translate(_RESTORE)
            # Unquoted brace expansion and globbing make words the guard does not see.
            if _BRACE_EXPANSION.search(token):
                word = _DYN + _SPLIT + word
            yield False, word + _SPLIT if _unquoted_glob(token) else word, token


def _case_head(segment):
    """How many words follow `case WORD in` in the segment, or None when it is no
    such head: bash reads case as a reserved word only unquoted (the scanner
    marks it) and first, or after unquoted then, else, elif, do, if, while or
    until."""
    words, reserved = segment.words, segment.reserved
    k = 0
    while k < len(words) and reserved[k] and words[k] in _CASE_LEADERS:
        k += 1
    if words[k:k + 1] == ["case"] and reserved[k] and words[k + 2:k + 3] == ["in"]:
        return len(words) - k - 3
    return None


def _unquoted_glob(token):
    """True when bash would read the token as a pattern: an unquoted * or ?, or an
    unquoted [ with an unquoted ] after it. Quoted ones are still protected here.
    A leading NAME[digits], NAME[@] or NAME[*] counts as no pattern: it can only
    match NAME and one digit, @ or *, which is a plain name or no name at all."""
    plain = _PLAIN_NAME.match(token)
    bracket = False
    for c in token[plain.end() if plain and "[" in plain.group() else 0:]:
        if c in "*?" or (c == "]" and bracket):
            return True
        bracket = bracket or c == "["
    return False


def _segments(tokens):
    """The simple commands in tokens. bash reads a case pattern after `;;`, `;&`
    or `;;&` and after `case WORD in`, where newlines and the optional `(` may
    come first, and after a pattern and `|`; a segment there is marked as a
    pattern when it is one word that ends at `|` or `)`. Outside a case, `;;`
    is a syntax error, and bash runs nothing after one. The elements of an
    array assignment NAME=(...) are a segment of their own, marked as elements,
    which follows the simple command that the assignment is in; that command
    goes on after the `)`. The scanner read the elements (it marks the `(`),
    with newlines as blanks, so NAME=( where bash reads no array, such as in a
    redirection's target or after a command name, is refused, not read as a
    subshell (R31.1)."""
    segments, current, pending = [], _Segment(), None
    pattern_next = keep = False  # keep: newlines and ( may come before the pattern
    outer = None  # while the elements of NAME=(...) are read: the command it is in
    compound = False  # the last item was a NAME= right before a ( (_COMPOUND)
    piped = into = False  # a pipe leads to the next command; to a ( or { (_feed)
    for is_op, text, token in _items(tokens):
        after_name, compound = compound, False
        if outer is not None:  # an element or the closing )
            if is_op and text == ")":
                outer.arrays.append(current)
                current, outer = outer, None
            elif not is_op or text in ("{", "}", "!"):  # only with an empty quote, as in {""
                current.subscript = current.subscript or _code_subscript(text, token)
                current.words.append(text)
                current.reserved.append(False)
            else:  # the scanner refuses every other operator there
                raise _Deny(_ARRAY_TOKEN % text)
            continue
        if after_name and is_op and text == "(":
            if not _assignment_position(current.words[:-1]):
                raise _Deny(_ARRAY_POSITION)
            outer, current = current, _Segment(elements=True)
            continue
        if pending:
            if is_op:
                raise _Deny(_PARSE % ("%s has no target" % pending))
            if _COMPOUND in token:  # > a=( ... ): bash reads no array there
                raise _Deny(_ARRAY_POSITION)
            current.redirects.append((pending, text))
            pending = None
        elif is_op and text in _REDIRECTS:
            pending = text
        elif is_op and text in ("{", "}", "!") and current.words:
            current.words.append(text)
            current.reserved.append(False)
        elif is_op:
            if current.words or current.redirects:
                _feed(current, piped, into)
                piped, into = text in ("|", "|&"), False
                segments += [current] + current.arrays
                current.pattern = (pattern_next and text in ("|", ")") and not current.redirects
                                   and len(current.words) == 1 and current.words[0] != "esac")
                head = _case_head(current)
                if current.pattern or head == 1:  # case WORD in PATTERN
                    pattern_next, keep = text == "|", False
                elif head == 0:  # case WORD in
                    pattern_next, keep = True, True
                else:
                    pattern_next, keep = text in _CASE_ITEM_ENDS, True
            else:
                piped = piped or text in ("|", "|&")  # after } or `)`
                into = into or (piped and text in ("(", "{"))
                if not (pattern_next and keep and text in (";", "(")):
                    pattern_next, keep = text in _CASE_ITEM_ENDS, True
            current = _Segment()
        else:
            current.words.append(text)
            current.reserved.append(_RESERVED in token)
            compound = _COMPOUND in token
            name = _SUBSCRIPTED.match(token)
            current.subscript = current.subscript or bool(
                name and _open_bracket(token, name.end() - 1))
    if pending:
        raise _Deny(_PARSE % ("%s has no target" % pending))
    if outer is not None:
        raise _Deny(_PARSE % "an array assignment NAME=( has no closing )")
    if current.words or current.redirects:
        _feed(current, piped, into)
        segments += [current] + current.arrays
    return segments


def _feed(segment, piped, into):
    """Set what R33.2 needs of a simple command. fed: it gets input of its
    own, from a redirection (but a literal < /dev/null) or from a pipe; a
    newline, which the scanner writes as `;`, may follow the pipe. feeds: that
    input reaches other commands too, since the redirection stands on the end
    of a compound command or a subshell (done, fi, esac, or no word at all
    after } or `)`) or goes with exec, the pipe leads into a compound command
    (`piped` with its first word, or `into` a ( or {), or the command is a
    coprocess, whose input is a pipe from the shell."""
    inputs = any(op in _INPUT_REDIRECTS and (op, target) != ("<", "/dev/null")
                 for op, target in segment.redirects)
    first = segment.words[0] if segment.words else ""
    segment.fed = piped or inputs
    segment.feeds = (into or "coproc" in segment.words
                     or inputs and (first in _COMPOUND_ENDS or "exec" in segment.words)
                     or piped and first in _COMPOUND_STARTS)


def _assignment_position(words):
    """True when NAME=( after these words of a simple command is read as an
    array assignment of that command: after keywords, other assignments,
    time, time -p and coproc, and among the operands of export, declare,
    typeset, local and readonly (R31.1). Where bash reads no array, the ( is
    a syntax error, or after `function NAME=` a function. After `coproc NAME`
    and `function NAME` the word is an argument or a syntax error, so False
    is returned there too, as for `builtin declare`, eval, alias and let,
    which the guard does not follow. True does not say that bash reads every
    element as a plain word: the tokens before the assignment, also those of
    earlier commands (a function header, a for, select or case header,
    coproc), decide which reserved words it reads among the elements, so the
    scanner refuses every unquoted reserved word there (`_array_char`,
    R32.1)."""
    k = 0
    while k < len(words):
        word = words[k]
        if word in _ASSIGNERS:
            return True
        if word == "coproc":
            return k == len(words) - 1
        if word == "time":
            k += 1
            k += words[k:k + 1] == ["-p"]
            k += words[k:k + 1] == ["--"]
            continue
        if not (word in _KEYWORDS or _ASSIGNMENT.match(word)
                or (_SUBSCRIPTED.match(word) and "=" in word)):
            return False
        k += 1
    return True


def _code_subscript(element, token):
    """True for an element [SUBSCRIPT]=VALUE of NAME=(...) whose subscript is not
    digits, @ or *. bash reads the form only with an unquoted [, and evaluates
    the subscript as a number, as in NAME[SUBSCRIPT]=VALUE (R27.1)."""
    if not token.startswith("["):
        return False
    return _open_bracket(token, 0) or bool(not _PLAIN_ELEMENT.match(element)
                                           and _ELEMENT_SUBSCRIPT.search(element))


def _open_bracket(token, start):
    """True when the unquoted [ at token[start] has no matching ] in the token.
    Where an assignment may stand (NAME[...]) and in the elements of
    NAME=(...) ([...]), bash reads a subscript up to its matching ], across
    blanks, newlines and operators, which split the guard's words: so
    `a[ y ]=1` and `a[y|1]=1` evaluate y."""
    depth = 0
    for c in token[start:]:
        if c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if not depth:
                return False
    return True


def _judge_segment(segment, ctx, depth):
    for op, target in segment.redirects:
        if op in _OUTPUT_REDIRECTS and not (op == ">&" and (target.isdigit() or target == "-")):
            ctx.written.append(target)
    searched = (_search_arguments(segment.words)
                if any("GH_TOKEN" in word for word in segment.words) else ())
    for k, word in enumerate(segment.words):
        _check_word(word, k in searched)
        ctx.named |= _named(word)
    for _, target in segment.redirects:
        _check_word(target)
    if segment.subscript:
        raise _Deny(_SUBSCRIPT)
    words = segment.words
    if segment.pattern or segment.elements:
        # bash runs neither as a command: it matches a case pattern, and it
        # stores an array's elements, so a word that may become several or
        # other words is no command there. Both are judged as one, as before.
        words = [word.replace(_SPLIT, "") for word in words]
    _judge_command(words, ctx, depth)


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


def _check_name(word, target=False):
    """Return the variable that a name or an assignment word names, after the
    checks every such word gets: no run-time part in the name, which could be
    anything; not a variable that changes how bash reads text (R28.5); no
    subscript but [digits], [@] or [*], which bash evaluates (R27.1). A
    target receives a value at run time, which a variable with the integer
    attribute would evaluate as a number, and which is not known here: so no
    variable that _check_assignment refuses for some value may be a target
    (R33.1). A glob pattern in the name could match a
    file whose name holds a subscript (R29.3); BASH_CMDS makes a name run
    another program (R29.2)."""
    name = word.split("=", 1)[0].rstrip("+").split("[", 1)[0]
    if name in _READING_NAMES:
        raise _Deny(_READING % ("setting " + name))
    if name == "BASH_CMDS":
        raise _Deny(_LOOKUP % name)
    plain = _PLAIN_NAME.match(word)
    if plain and word.startswith("[", plain.end()):
        raise _Deny(_SUBSCRIPT)
    if _DYN in name or (_SPLIT in word and not _PLAIN_NAME.fullmatch(
            _show(word).split("=", 1)[0].rstrip("+"))):
        shown = _show(word)
        raise _Deny(_DYNAMIC_NAME % (" in " + shown if shown else ""))
    if target and name in _INTEGER_NAMES:
        raise _Deny(_INTEGER_TARGET % name)
    if target and _configures(name):
        raise _Deny(_GIT_ENV % name)
    return name


def _configures(name):
    """True for a variable that configures git or names a program it runs, a
    pager, and a variable whose value bash runs as code."""
    return (name.startswith(("GIT_CONFIG", "BASH_FUNC_")) or name in _GIT_ENV_NAMES
            or name in _PAGER_NAMES or name in _SHELL_CODE_NAMES)


def configuring_names():
    """(names, prefixes) of the variables whose assignment this guard refuses
    because they run code or configure a program; a caller that starts a
    session removes them from its environment."""
    return (frozenset(_GIT_ENV_NAMES | _PAGER_NAMES | _SHELL_CODE_NAMES | _READING_NAMES),
            ("GIT_CONFIG", "BASH_FUNC_"))


def _check_arithmetic_names(text):
    """In arithmetic bash assigns to a name (`((NAME=1))`, `NAME++`), if only
    numbers: no name there may be one that _check_name refuses as a target
    (R33.1), but for those with the integer attribute, which hold numbers
    anyway (`$((RANDOM % 5))`). A name after $ is expanded first."""
    for name in _ARITH_NAME.findall(text):
        if name not in _INTEGER_NAMES:
            _check_name(name, target=True)


def _check_assignment(word, builtin=None):
    """Refuse an assignment word, or a name that export or declare takes, that
    bash would run code from or that configures git (_check_name; the R23
    addendum, like git -c; the pagers only as cat or empty). builtin is the
    declare, typeset, local or readonly (or export -a or -A; R31.3) that takes
    the word: it reads a quoted value that starts with ( again as a list."""
    name = _check_name(word)
    _, eq, value = word.partition("=")
    append = word.split("=", 1)[0].endswith("+")
    if _configures(name) and not (name in _PAGER_NAMES and eq and not append
                                  and value in ("cat", "")):
        raise _Deny(_GIT_ENV % name)
    if name in _INTEGER_NAMES and not _DIGITS.fullmatch(value):
        raise _Deny(_INTEGER_VALUE % name)
    if builtin and value.startswith("("):
        raise _Deny(_QUOTED_COMPOUND % (builtin, builtin))


def _check_conditionals(tokens):
    """In [[ ... ]], bash evaluates the operands of -eq, -ne, -lt, -le, -gt
    and -ge as numbers (R27.4) and the operand of -v as a name (R27.1), so a
    subscript there runs code; the scanner marks the [[ and ]] of each."""
    inside = False
    for k, token in enumerate(tokens):
        if token in (_COND_START, _COND_END):
            inside = token == _COND_START
        elif inside and token == "-v" and k + 1 < len(tokens):
            _check_name(tokens[k + 1].translate(_RESTORE))
        elif inside and token in _ARITH_TESTS:
            for operand in tokens[k - 1:k] + tokens[k + 1:k + 2]:
                text = operand.translate(_RESTORE)
                if _OPAQUE in text or "[" in text:
                    raise _Deny(_ARITH_FORM)
                _check_arithmetic_names(_show(text))


def _judge_command(words, ctx, depth, feeder=None):
    """Judge the command that words run. feeder names what adds words at run time
    (xargs, find -exec); the commands they run get stricter rules."""
    readings = []
    found = _find_command(words, feeder, readings)
    for other, other_feeder in readings:  # where a wrapper's command may also start
        _judge_command(other, ctx, depth, other_feeder)
    if found is None:
        return
    name, args, feeder = found
    ctx.commands.append(name)
    if name in _LAUNCHERS:
        raise _Deny(_LAUNCHER % name)
    if name in _OTHER_SHELLS:
        raise _Deny(_NOT_BASH % name)
    if name == "let":
        raise _Deny(_LET)
    if name == "[[" and _COND_END in args[:-1]:
        raise _Deny(_COND_AFTER)  # bash 5.3 reads then, do, else, { and } there
    if name in _ASSIGNERS:
        _judge_declaration(name, args)
    elif name in _NAME_BUILTINS:
        _judge_names(name, args)
    if name in _BASH_NAMES:
        ctx.fed = ctx.fed or _sets_process_text(words[:len(words) - len(args)])
        _judge_nested_shell(name, args, ctx, depth)
    elif name in ("source", "."):
        _judge_source(name, args, ctx)
    elif name == "eval":
        _judge_nested("eval", " ".join(args[1:] if args[:1] == ["--"] else args), ctx, depth)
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
    elif name == "shopt":
        _judge_shopt(args)
    elif name == "alias":
        _judge_alias(args)
    elif name in ("hash", "enable"):
        _judge_lookup(name, args, "p" if name == "hash" else "f")
    elif name in _DUMPERS:
        if name == "set":
            _judge_set(args)
        _judge_dumper(name, args, feeder)
    elif name in ("cd", "pushd", "popd"):
        ctx.changes_dir = True
    if name in _ARGUMENT_LISTS:
        _check_arguments(name, args)


def _run_time(word):
    """True when the word's text is known only at run time, so it may be an
    option: an expansion or a substitution, a glob or brace expansion, or a
    tilde word other than ~/..."""
    return _DYN in word or _SPLIT in word or bool(_TILDE_WORD.fullmatch(word))


def _may_be_option(word):
    """True when bash may read a word known only at run time as one of its
    options (R30.2): the word does not start with a literal character other
    than - and +, as "./$name.sh" does. An expansion, a tilde word, a brace
    expansion and a glob (which may match a file named -s) start no literal."""
    if not word or word[0] in ("-", "+", _DYN, _SPLIT) or _TILDE_WORD.fullmatch(word):
        return True
    return word[0] in "*?[" and _SPLIT in word


def _check_arguments(name, words):
    """R29.3: in words that the guard reads as name's options, values or code,
    refuse a word that bash may turn into several words or other words, and an
    option whose letters or name are known only at run time."""
    for word in words:
        if _SPLIT in word:
            raise _Deny(_SPLIT_WORD % (_show(word) or "a word", name))
        if word[:1] in ("-", "+") and _DYN in word.split("=", 1)[0]:
            raise _Deny(_RUN_TIME_OPTIONS % name)


# ---------------------------------------------------------------- command word

def _find_command(words, feeder=None, readings=None):
    """(name, args, feeder) of the command a simple command runs, or None. A
    timeout DURATION known only at run time may be an option (R29.3): the
    (words, feeder) where the command would then start go to `readings`."""
    i = 0
    while i < len(words):
        word = words[i]
        if _ASSIGNMENT.match(word) or (_SUBSCRIPTED.match(word) and "=" in word):
            _check_assignment(word)  # a statement of its own or a prefix of the command
            i += 1
            continue
        if word in _KEYWORDS:
            i += 1
            continue
        if word in ("for", "select") and words[i + 1:i + 2]:
            _check_name(words[i + 1], target=True)  # the loop assigns it (R33.1)
        if word in ("for", "select") and words[i + 2:i + 3] == ["do"]:
            i += 3  # `for NAME do COMMAND`: bash needs no `;` before do
            continue
        if word in _NO_COMMAND_KEYWORDS:
            return None  # `for NAME in WORDS`, `case WORD in PATTERN`: data only
        if word == "function":
            i += 2
            continue
        if word == "coproc":
            # coproc NAME COMPOUND assigns NAME (R33.1). The compound command
            # may be a ( or a ((, which end this simple command: then NAME is
            # its last word, and is judged as a command name as well.
            named = bool(words[i + 2:i + 3]) and words[i + 2] in _COMPOUND_STARTS
            if named or (words[i + 1:] and not words[i + 2:]
                         and _PLAIN_NAME.fullmatch(words[i + 1])):
                _check_name(words[i + 1], target=True)
            i += 2 if named else 1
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
            if (name == "timeout" and readings is not None and nxt <= len(words)
                    and _run_time(words[nxt - 1])):
                for value in (0, 1):  # an option without or with a value
                    start = _unwrap_timeout(words, nxt + value)
                    if start < len(words):
                        readings.append((words[start:], feeder))
        else:
            return name, words[i + 1:], feeder
        _check_arguments(name, words[i + 1:nxt])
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
    if (_DYN in rest or _SPLIT in rest or "$" in rest or "`" in rest
            or _TILDE_WORD.fullmatch(rest)):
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
    "builtin": lambda words, i: i + (words[i:i + 1] == ["--"]),  # bash skips one --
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
    if replace is not None and _run_time(replace):
        raise _Deny(_XARGS_REPLACE)  # it could replace any word, the command name too
    return i, replace


# ---------------------------------------------------------------- shells

def _judge_nested_shell(name, args, ctx, depth):
    """bash -c TEXT: TEXT is judged. A shell reading standard input cannot be.
    Among the options, a word known only at run time may be one, such as -s
    or -c, also as the last word (R29.3, R30.2): it is refused unless a literal
    -- or - comes before it (bash -- "$script") or it starts with a literal
    character that no option starts with (bash "./$name.sh"); it is then the
    script name. The script, like the file of --rcfile and --init-file, must
    not be one whose text the command itself can supply (R33.2,
    _judge_script)."""
    command_mode = read_stdin = False
    i = 0
    while i < len(args):
        arg = args[i]
        if _run_time(arg):
            if _may_be_option(arg):
                raise _Deny(_RUN_TIME_SHELL_OPTION % name)
            break
        if arg in ("--", "-"):
            i += 1
            break
        if arg in ("--help", "--version"):
            return
        if arg.startswith("--"):
            if arg in _SHELL_VALUE_OPTIONS:
                if i + 1 < len(args):
                    _judge_script("%s %s" % (name, arg), args[i + 1], ctx)
                i += 2
            elif arg in _SHELL_FLAGS:
                i += 1
            else:
                raise _Deny(_WRAPPER_OPTION % (name, arg))
            continue
        if arg[:1] in ("-", "+") and len(arg) > 1:
            sign, letters = arg[0], arg[1:]
            command_mode = command_mode or "c" in letters
            read_stdin = read_stdin or "s" in letters
            i += 1
            for ch in letters:
                if ch in "oO":  # -o NAME, -O NAME: the next words, in order
                    option = args[i] if i < len(args) else ""
                    i += 1
                    _check_shell_option(option, sign == "-", ch == "o", either_way=True)
                elif ch == "k" and sign == "-":
                    _check_shell_option("keyword", True, True)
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
    else:
        _judge_script(name, operands[0], ctx)


def _judge_source(name, args, ctx):
    """source FILE and . FILE run the text of FILE in this shell: FILE must
    not be one whose text the command itself can supply (R33.2,
    _judge_script). bash 5.3 takes an option, -p PATH, which names the
    directories to search; a first word known only at run time is judged as
    the file, which it is unless it is that option."""
    if args[:1] == ["--"]:
        args = args[1:]
    if not args:
        return
    if args[0].startswith("-") and len(args[0]) > 1:
        raise _Deny(_SOURCE_OPTION % name)
    _judge_script(name, args[0], ctx)


def _judge_script(name, word, ctx):
    """R33.2: the script that bash, source or . reads from the file `word`
    must not be text of the command itself. Refused at once: a process
    substitution, and a path under /dev or /proc (/dev/stdin, /dev/fd/N,
    /proc/self/fd/N), also when only its literal start lies there. Any other
    path that is not absolute and literal is kept for _check_scripts, with
    `fed`, whether its command gets input of its own, and with what the path
    rests on: the directory for a relative path, also PATH for a name without
    a slash (bash searches PATH for it), HOME for ~/x and a quoted "$HOME"/x,
    and nothing for a path known only at run time, which is any other path
    with a run-time part or a tilde, a relative path when the session
    directory is unknown, and a ~/x or "$HOME"/x whose remainder climbs out
    of the home directory (~/../../dev/stdin; R33a.1): with HOME two levels
    deep that is /dev/stdin, and the guard does not resolve HOME."""
    if _PROCESS in word:
        raise _Deny(_PROCESS_SCRIPT % name)
    word = _HOME_PREFIX.sub("~", word, count=1)
    literal = re.split("[%s%s]" % (_DYN, _SPLIT), word, maxsplit=1)[0]
    known = ctx.cwd and os.path.isabs(ctx.cwd)
    path = literal if literal.startswith("/") or not known else os.path.join(ctx.cwd, literal)
    if path.startswith("/") and literal and not word.startswith("~"):
        path = "/" + os.path.normpath(path).lstrip("/")
        if path in ("/dev", "/proc") or path.startswith(("/dev/", "/proc/")):
            raise _Deny(_DEVICE_SCRIPT % (name, _show(word)))
    if literal != word or (word.startswith("~") and not word.startswith("~/")):
        ctx.scripts.append((name, ctx.fed, ()))
    elif word.startswith("~/"):
        rest = os.path.normpath(word[1:].lstrip("/") or ".")
        climbs = rest == ".." or rest.startswith("../")
        ctx.scripts.append((name, ctx.fed, () if climbs else ("HOME",)))
    elif not word.startswith("/"):
        rests_on = (_DIRECTORY,) if "/" in word else (_DIRECTORY, "PATH")
        ctx.scripts.append((name, ctx.fed, rests_on if known else ()))


def _sets_process_text(prefix):
    """True when the words that start a nested bash (assignments, the wrappers
    with their options, and the command word last) set its zeroth argument
    (exec -a, or a command word that holds a newline), replace its environment
    (exec -c, env -i, env -) or give it a variable whose value holds a newline
    or is known only at run time, which bash puts first: /proc/self/cmdline or
    /proc/self/environ then starts with a line of the call's own text, and a
    script path known only at run time could name that file, as it could name
    input (R33.2)."""
    names = {os.path.basename(word) for word in prefix}
    short = [word[1:] for word in prefix if word.startswith("-") and not word.startswith("--")]
    given = [word for word in prefix if "=" in word and not word.startswith("-")]
    return ("\n" in prefix[-1]
            or "exec" in names and any(set(letters) & set("ac") for letters in short)
            or "env" in names and ("--ignore-environment" in prefix
                                   or any(not letters or "i" in letters for letters in short))
            or any("\n" in word or _DYN in word for word in given))


def _named(word):
    """Which of HOME and PATH a word names other than right after $ or ${:
    only such a word lets the call assign or unset the variable, by whatever
    route (an assignment word, a loop variable, an operand of read or unset)."""
    return {name for name in ("HOME", "PATH") if re.search(r"(?<![$\w{])%s\b" % name, word)}


def _judge_nested(name, text, ctx, depth):
    if _DYN in text:
        raise _Deny("the commands given to %s are computed at run time and cannot be "
                    "checked; write them literally" % name)
    _judge_shell(text, ctx, depth + 1)


def _check_shell_option(name, on, set_option, either_way=False):
    """A shell option that set, shopt or a nested bash turns on (`on`) or off,
    named as for set -o (`set_option`) or for shopt: refuse a run-time name
    and the options that change how bash reads text (R28.5): extglob on (for
    bash -O and +O either way), keyword on (set -k) and comments off."""
    if _DYN in name:
        raise _Deny(_DYNAMIC_OPTION)
    if set_option:
        reads = name == ("keyword" if on else "interactive-comments")
    else:
        reads = (name == "extglob" and (on or either_way)
                 or name == "interactive_comments" and not on)
    if reads:
        raise _Deny(_READING % ("the shell option " + name))


def _judge_set(args):
    """set -k (-o keyword) and set +o interactive-comments; set's options end
    at the first word that is not one, which a run-time word might be."""
    i = 0
    while i < len(args):
        word = args[i]
        i += 1
        if word.startswith(_DYN) or (word[:1] in ("-", "+") and _DYN in word):
            raise _Deny(_DYNAMIC_OPTION)
        if word[:1] not in ("-", "+") or word in ("-", "--"):
            return
        for ch in word[1:]:
            if ch == "o":
                option = args[i] if i < len(args) else ""
                i += 1
                _check_shell_option(option, word[0] == "-", True)
            elif ch == "k" and word[0] == "-":
                _check_shell_option("keyword", True, True)


def _judge_shopt(args):
    """shopt -s/-u NAME..., with -o for the names of set -o (_check_shell_option)."""
    letters, names = "", []
    for word in args:
        if _DYN in word:
            raise _Deny(_DYNAMIC_OPTION)
        if word.startswith("-") and not names:
            letters += word[1:]
        else:
            names.append(word)
    for name in names:
        if "s" in letters:
            _check_shell_option(name, True, "o" in letters)
        if "u" in letters:
            _check_shell_option(name, False, "o" in letters)


def _judge_alias(args):
    """alias NAME=VALUE defines an alias, which bash expands as it reads the
    following lines (R28.5); alias and alias NAME only print."""
    for word in args:
        if _DYN in word:
            raise _Deny(_DYNAMIC_OPTION)
        if "=" in word:
            raise _Deny(_READING % "defining an alias")


def _judge_lookup(name, args, letter):
    """hash -p and enable -f make a name run another program (R29.2); a word
    known only at run time among the options could be either."""
    for arg in args:
        if arg == "--":
            return
        if _run_time(arg):
            raise _Deny(_RUN_TIME_OPTIONS % name)
        if not arg.startswith("-") or arg == "-":
            return
        if letter in arg[1:]:
            raise _Deny(_LOOKUP % ("%s -%s" % (name, letter)))


def _judge_trap(args, ctx, depth):
    if args[:1] == ["--"]:
        args = args[1:]
    if args and not args[0].startswith("-"):  # trap -p, trap -l, trap - SIGNAL
        _judge_nested("trap", args[0], ctx, depth)


def _judge_declaration(name, args):
    """export, declare, typeset, local and readonly: every operand is checked
    as an assignment word or a name; declare, typeset and local may not give
    the integer or nameref attribute (R27.3), which export -n does not. A
    value may hold no $, substitution, backtick or tilde (R29.1), and may not
    start with a quoted ( (_check_assignment): bash reads the value again as a
    list when the name is, or becomes, an array, which the guard cannot know.
    export is exempt from both unless an option of it holds a or A (export -a
    or -A, also in a cluster such as -na; R31.3), which make it assign arrays."""
    lists = name != "export" or any(
        arg[:1] in ("-", "+") and ("a" in arg[1:] or "A" in arg[1:]) for arg in args)
    for arg in args:
        if not arg.startswith(("-", "+")):
            _check_assignment(arg, name if lists else None)
            _, eq, value = arg.partition("=")
            if eq and lists and (_DYN in value or value.startswith("~") or ":~" in value):
                raise _Deny(_RUN_TIME_VALUE % (name, name))
        elif _DYN in arg:
            raise _Deny(_RUN_TIME_OPTIONS % name)
        elif name in ("declare", "typeset", "local"):
            if "i" in arg[1:]:
                raise _Deny(_INTEGER_ATTRIBUTE % name)
            if "n" in arg[1:]:
                raise _Deny(_NAMEREF % name)


def _builtin_options(args, values):
    """Split a builtin's args the way bash reads its options: return the
    operands and the (letter, value) pairs of the options in `values`, whose
    value is the rest of the word or the next word."""
    found, i = [], 0
    while i < len(args) and args[i].startswith("-") and args[i] != "-":
        word = args[i]
        i += 1
        if word == "--":
            break
        for k, ch in enumerate(word[1:], 1):
            if ch in values:
                value = word[k + 1:]
                if not value and i < len(args):
                    value = args[i]
                    i += 1
                found.append((ch, value))
                break
    return args[i:], found


def _judge_names(name, args):
    """The variable names among the operands of read, mapfile, readarray,
    getopts and unset, the values of read -a, printf -v, wait -p and compgen
    -V, and the operand after -v of test and [ (R27.1, R33.1, _check_name).
    Other option values are not names; mapfile -C runs a command."""
    if _NAME_BUILTINS[name] is None:  # test, [
        for k, arg in enumerate(args[:-1]):
            if arg == "-v":
                _check_name(args[k + 1])
        return
    operands, options = _builtin_options(args, _NAME_BUILTINS[name])
    for letter, value in options:
        if letter == "C" and name != "compgen":
            raise _Deny(_MAPFILE_CALLBACK)
        if (name, letter) in _NAME_OPTIONS:
            _check_name(value, target=True)
    if name in ("printf", "wait", "compgen"):
        return
    for word in operands[1:2] if name == "getopts" else operands:
        _check_name(word, target=name != "unset")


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
    command under xargs; it runs up to `;`, or up to a `+` right after `{}`.
    A word known only at run time may be any of these (R29.3): the words after
    it are judged as such a command too, and where it may end a command, the
    words after it are read as find's expression again."""
    if feeder:
        raise _Deny("find cannot run under %s, which could add -exec actions at run "
                    "time; run find directly" % feeder)
    if sum(map(_run_time, args)) > _MAX_FIND_RUN_TIME:
        raise _Deny(_FIND_RUN_TIME)
    starts, read = [0], set()
    while starts:
        i = starts.pop()
        while i < len(args) and i not in read:  # i is where find reads its expression
            read.add(i)
            action = args[i]
            i += 1
            run_time = _run_time(action)
            if action not in _FIND_ACTIONS and not run_time:
                continue
            end = i
            while end < len(args) and args[end] != ";" and not (
                    args[end] == "+" and args[end - 1] == "{}"):
                end += 1
            command = [word.replace("{}", _DYN) for word in args[i:end]]
            if action not in ("-exec", "-ok"):  # -execdir runs it in the file's directory
                ctx.changes_dir = True
            try:
                _judge_command(command, ctx, depth, "find " + (_show(action) or "-exec"))
            except _Deny as deny:
                if not run_time:
                    raise
                raise _Deny(_FIND_WORD % (_show(action) or "a word", deny.reason)) from None
            starts.extend(k + 1 for k in range(i, end) if _run_time(args[k]))
            if not run_time:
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
    if list(args) in _GH_VERSION_CALLS:
        return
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
        if not values.get("label"):
            raise _Deny(_create_label_reason(ctx.cfg.allowed_labels))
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


def _create_label_reason(allowed):
    """Why a gh issue create without --label is denied: the inspector finds its
    proposals by their label, so a create must carry one of the allowed labels."""
    if not allowed:
        return "gh issue create needs at least one --label, and this session may add no label"
    return ("gh issue create needs at least one --label; add %s"
            % " or ".join("--label " + label for label in allowed))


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
    _scan_text(what, text, repo, public, ctx.cfg.deny_patterns, ctx.secrets)


def _scan_text(what, text, repo, public, deny_patterns, secrets):
    for marker in RESERVED_MARKERS:
        if marker in text:
            raise _Deny("%s contains %r, which the dispatcher would read as its own record; "
                        "leave it out" % (what, marker))
    if _GITHUB_TOKEN.search(text) or any(secret in text for secret in secrets):
        raise _Deny("%s contains a GitHub token; leave it out" % what)
    for kind, found, _ in _CREDENTIAL_SHAPES:
        if found.search(text):
            raise _Deny("%s contains what looks like a credential (%s); leave it out"
                        % (what, kind))
    if public:
        pattern = scan_public(text, deny_patterns)
        if pattern:
            raise _Deny("%s matches the private-detail pattern %s and %s is public; remove "
                        "that detail" % (what, pattern, repo))


# Written only by the inspector program; text a model wrote must not carry them.
PROGRAM_MARKERS = ("inspector-key", "inspector-review")


def check_post(what: str, text: str, *, repo: str, public: bool, deny_patterns: List[str],
               secrets: Sequence[str] = ()) -> Optional[str]:
    """Why the program must not post model-written text to GitHub, or None.

    Denies what a session's own gh write is denied (the dispatcher's reserved
    markers, GitHub tokens and credential shapes, private details in a public
    repository), the inspector-key and inspector-review markers, and any of
    secrets. The reason never contains a secret or a token.
    """
    secrets = tuple(s for s in secrets if isinstance(s, str) and s.strip())
    try:
        lowered = text.lower()
        for marker in PROGRAM_MARKERS:
            if marker in lowered:
                raise _Deny("%s contains %r, which only the inspector program writes; "
                            "leave it out" % (what, marker))
        _scan_text(what, text, repo, public, deny_patterns, secrets)
    except _Deny as deny:
        return mask_tokens(deny.reason, secrets)
    return None
