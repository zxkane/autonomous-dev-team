#!/bin/bash
# test-hooks-bash32.sh — the workflow hooks run under macOS's /bin/bash 3.2
# (issue #575, [INV-154]).
#
# TC-B32-001  static guard: no bash-4-only syntax in the hook files, and no
#             extglob pattern unless the file enables extglob itself. Checked
#             against fixtures first so a broken pattern cannot pass vacuously.
# TC-B32-002+ runtime: every hook runs under $HOOK_BASH (default `bash`) with
#             non-push and push-to-trunk payloads, and the code paths that
#             used bash-4 features give the bash-5 answers with no interpreter
#             error on stderr.
#
# Under the normal unit suite this runs on the host bash. CI also runs it
# inside the bash:3.2 image (tests/e2e/run-hooks-bash32.sh) with
# REQUIRE_BASH32=1, so a wrong image fails instead of silently testing bash 5.
#
# This file itself must stay bash-3.2 compatible.
#
# Run: bash tests/unit/test-hooks-bash32.sh

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
HOOKS_DIR="$PROJECT_ROOT/skills/autonomous-common/hooks"
HOOK_BASH="${HOOK_BASH:-bash}"

PASS=0
FAIL=0
pass() { PASS=$((PASS + 1)); echo "  PASS: $1"; }
fail() { FAIL=$((FAIL + 1)); echo "  FAIL: $1"; }

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

# Messages bash prints when it meets syntax or a builtin option it lacks.
INTERPRETER_ERRORS='syntax error|bad substitution|invalid option|unbound variable|bad array subscript|not a valid identifier|unexpected token|conditional binary operator expected'

# ---------------------------------------------------------------------------
# TC-B32-001: static guard
# ---------------------------------------------------------------------------
# bash 3.2 lacks: extglob in [[ ]] without `shopt -s extglob` (bash >= 4.1
# enables it implicitly), case-modifying expansions, namerefs, associative
# arrays, `declare -l/-u/-g`, mapfile/readarray, negative subscripts and
# substring lengths, `-v` tests, `read -N` / fractional `read -t`, `wait -n`,
# `${v@Q}`-style transforms, `{fd}>` redirections, `$'\u…'`, globstar,
# `%(…)T`, and the BASHPID / EPOCH* variables. Parse-time-only syntax (`|&`,
# `;&`) is left to the `bash -n` check of TC-B32-002 under bash 3.2.
BASH4_RE='\$\{[#!]?[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?(,,?|\^\^?|~~?)\}'
BASH4_RE+='|(^|[;&|[:space:]])(local|declare|typeset)[[:space:]]+(-[a-zA-Z]*[nAlug][a-zA-Z]*)'
BASH4_RE+='|(^|[;&|({[:space:]])(mapfile|readarray)[[:space:]]'
BASH4_RE+='|\[-[0-9]+\]'
BASH4_RE+='|\$\{[A-Za-z_][A-Za-z0-9_]*:[^}:]*:[[:space:]]*-[0-9]'
BASH4_RE+='|(\[\[?|(^|[;&|[:space:]])test)[[:space:]]+-v[[:space:]]'
BASH4_RE+='|(^|[;&|[:space:]])read[[:space:]]+(-[a-zA-Z]*N|.*-t[[:space:]]*[0-9]*\.[0-9])'
BASH4_RE+="|\\\$'[^']*\\\\[uU][0-9a-fA-F]"
BASH4_RE+='|(^|[;&|[:space:]])wait[[:space:]]+-n'
BASH4_RE+='|\$\{[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?@[QEPAaKkUuL]\}'
BASH4_RE+='|\{[A-Za-z_][A-Za-z0-9_]*\}[<>]'
BASH4_RE+='|globstar|%\([^)]*\)T|\$\{?(BASHPID|EPOCHSECONDS|EPOCHREALTIME)'
# An extglob group: ?( *( +( @( !( not opened by `$` (command or arithmetic
# substitution) or a backslash, and closed on the same line. Regular
# expressions use the same characters, so `=~` tests, awk `~ /…/` matches and
# `*_re=` regex variables are not glob contexts.
EXTGLOB_RE='(^|[^$\\])[?*+@!]\([^)]*\)'
REGEX_LINE_RE='=~|[[:space:]]~[[:space:]]*/|_re=|_regex='

# scan_file <file> — print offending non-comment lines as `file:line: text`.
scan_file() {
  local file="$1" rel="${1#"$PROJECT_ROOT"/}"
  grep -nE "$BASH4_RE" "$file" | grep -vE '^[0-9]+:[[:space:]]*#' | sed "s|^|$rel:|"
  if ! grep -qE '^[[:space:]]*shopt[[:space:]]+-s[[:space:]]+extglob' "$file"; then
    grep -nE "$EXTGLOB_RE" "$file" | grep -vE '^[0-9]+:[[:space:]]*#' |
      grep -vE "$REGEX_LINE_RE" |
      sed "s|^|$rel:|;s|\$| (extglob without shopt -s extglob)|"
  fi
}

echo "=== TC-B32-001: static guard ==="
FIX="$TMP/fixtures"
mkdir -p "$FIX"
# Each line of bad.sh must be reported; good.sh must stay clean.
cat >"$FIX/bad.sh" <<'EOF'
[[ "$x" == +([0-9]) ]]
y="${x,,}"
y="${x^^}"
local -n ref="$name"
declare -A seen=()
mapfile -t lines <<<"$x"
unset 'arr[-1]'
[[ -v name ]]
[ -v name ]
y="${x:0:-1}"
read -N 1 c
read -t 0.5 line
y="${x~~}"
y=$'\u006f'
EOF
cat >"$FIX/good.sh" <<'EOF'
# [[ "$x" == +([0-9]) ]] in a comment is fine
[[ -n "$x" && "$x" != *[!0-9]* ]]
y=$(printf '%s' "$x" | tr '[:upper:]' '[:lower:]')
n=$(( ${#arr[@]} - 1 )); unset "arr[$n]"
case "$w" in mapfile|readarray|getopts) ;; esac
z="$(date)" ; w=$((1 + 2))
EOF
cat >"$FIX/scoped.sh" <<'EOF'
shopt -s extglob
[[ "$x" == +([0-9]) ]]
EOF
# Compare the reported line numbers, not a count, so a line reported twice
# cannot hide one that was missed.
bad_lines=$(wc -l <"$FIX/bad.sh" | tr -d ' ')
want=$(seq 1 "$bad_lines" | tr '\n' ' ')
found=$(scan_file "$FIX/bad.sh" | cut -d: -f2 | sort -nu | tr '\n' ' ')
[[ "$found" == "$want" ]] && pass "guard flags each of $bad_lines bash-4 fixture lines" ||
  fail "guard flagged lines '$found', want '$want': $(scan_file "$FIX/bad.sh")"
out=$(scan_file "$FIX/good.sh")
[[ -z "$out" ]] && pass "guard accepts bash-3.2 equivalents" || fail "guard false positive: $out"
out=$(scan_file "$FIX/scoped.sh")
[[ -z "$out" ]] && pass "guard accepts extglob in a file that enables it" || fail "scoped extglob flagged: $out"

# The hook files, plus the script check-session-knowledge.sh runs.
offenders=""
for f in "$HOOKS_DIR"/*.sh "$HOOKS_DIR/../scripts/session-knowledge.sh"; do
  offenders+="$(scan_file "$f")"$'\n'
done
[[ -z "${offenders//$'\n'/}" ]] && pass "no bash-4-only syntax in the hooks or the scripts they run" ||
  fail "bash-4-only syntax in hooks:"$'\n'"$offenders"

# ---------------------------------------------------------------------------
# Runtime setup
# ---------------------------------------------------------------------------
version=$("$HOOK_BASH" -c 'echo "${BASH_VERSINFO[0]}.${BASH_VERSINFO[1]}"')
echo ""
echo "=== runtime under $HOOK_BASH (bash $version) ==="
if [[ "${REQUIRE_BASH32:-0}" == "1" ]]; then
  [[ "$version" == "3.2" ]] && pass "REQUIRE_BASH32: running under bash 3.2" ||
    fail "REQUIRE_BASH32=1 but $HOOK_BASH is bash $version"
fi

PROJECT_URL="https://github.com/zxkane/autonomous-dev-team.git"
new_repo() {
  git init -q "$1"
  git -C "$1" symbolic-ref HEAD refs/heads/main
  git -C "$1" -c user.email=t@t -c user.name=t commit -q --allow-empty -m init
  git -C "$1" remote add origin "$2"
}
REPO="$TMP/repo"
new_repo "$REPO" "$PROJECT_URL"
git -C "$REPO" checkout -q -b feat/x
new_repo "$TMP/dots" "https://github.com/zxkane/../zxkane/autonomous-dev-team.git"
new_repo "$TMP/wiki" "git@github.com:zxkane/autonomous-dev-team.wiki.git"

# run_hook <hook> <command> — run a hook with a Bash PreToolUse payload from
# inside $REPO; sets RC and ERR (stderr).
run_hook() {
  local payload
  payload=$(jq -cn --arg c "$2" --arg d "$REPO" \
    '{hook_event_name:"PreToolUse",tool_name:"Bash",tool_input:{command:$c},cwd:$d}')
  ERR=$(cd "$REPO" && printf '%s' "$payload" |
    CLAUDE_PROJECT_DIR="$REPO" "$HOOK_BASH" "$HOOKS_DIR/$1" 2>&1 >/dev/null)
  RC=$?
}

# expect_hook <hook> <command> <rc>
expect_hook() {
  run_hook "$1" "$2"
  local label="$1 [$2]"
  if printf '%s' "$ERR" | grep -qE "$INTERPRETER_ERRORS"; then
    fail "$label: interpreter error: $(printf '%s' "$ERR" | grep -E "$INTERPRETER_ERRORS" | head -2)"
  elif [[ "$RC" -ne "$3" ]]; then
    fail "$label: expected rc=$3, got $RC"
  else
    pass "$label → rc=$RC"
  fi
}

# ---------------------------------------------------------------------------
# TC-B32-002: every hook parses and handles both payloads
# ---------------------------------------------------------------------------
echo ""
echo "=== TC-B32-002: every hook, non-push and push-to-trunk payloads ==="
for f in "$HOOKS_DIR"/*.sh; do
  if "$HOOK_BASH" -n "$f" 2>"$TMP/n.err"; then
    pass "parses: ${f##*/}"
  else
    fail "parse error: ${f##*/}: $(head -2 "$TMP/n.err")"
  fi
done
for f in "$HOOKS_DIR"/*.sh; do
  hook="${f##*/}"
  case "$hook" in
    lib*.sh|state-manager.sh|install-git-pre-push.sh) continue ;; # not payload hooks
  esac
  for cmd in "ls" "git push origin main"; do
    run_hook "$hook" "$cmd"
    if printf '%s' "$ERR" | grep -qE "$INTERPRETER_ERRORS"; then
      fail "$hook [$cmd]: interpreter error: $(printf '%s' "$ERR" | grep -E "$INTERPRETER_ERRORS" | head -2)"
    elif [[ "$RC" -ne 0 && "$RC" -ne 2 ]]; then
      fail "$hook [$cmd]: rc=$RC (hooks exit 0 or 2): $(printf '%s' "$ERR" | head -2)"
    else
      pass "$hook [$cmd] → rc=$RC"
    fi
  done
done

# ---------------------------------------------------------------------------
# TC-B32-003: block-push-to-main decisions (issue #575 acceptance criteria)
# ---------------------------------------------------------------------------
echo ""
echo "=== TC-B32-003: block-push-to-main decisions ==="
expect_hook block-push-to-main.sh "ls" 0
expect_hook block-push-to-main.sh "git push origin main" 2
expect_hook block-push-to-main.sh "git push origin feat/x" 0
expect_hook block-push-to-main.sh "git push" 0
# Subshell restores the saved directory state (formerly mapfile).
expect_hook block-push-to-main.sh "(cd $REPO && git push origin main)" 2
# `||` unions the directory sets (formerly a `local -n` nameref).
expect_hook block-push-to-main.sh "git status || git push origin feat/x" 0
# One-shot config keys are compared in lower case (formerly `${v,,}`).
expect_hook block-push-to-main.sh "git -c USER.NAME=x push origin feat/x" 0
expect_hook block-push-to-main.sh "git -c Core.HooksPath=/x push origin feat/x" 2
# Dot segments resolve before comparison (formerly `unset 'a[-1]'`); a wiki
# stays a separate destination.
expect_hook block-push-to-main.sh "git -C $TMP/dots push origin main" 2
expect_hook block-push-to-main.sh "git -C $TMP/wiki push origin main" 0
git -C "$REPO" config push.default UPSTREAM
expect_hook block-push-to-main.sh "git push" 2
git -C "$REPO" config --unset push.default

# ---------------------------------------------------------------------------
# TC-B32-004: canonical_remote_url (formerly extglob + `${v,,}`)
# ---------------------------------------------------------------------------
echo ""
echo "=== TC-B32-004: canonical_remote_url ==="
expect_url() {
  local got
  got=$("$HOOK_BASH" -c 'source "$1"; canonical_remote_url "$2"' _ \
    "$HOOKS_DIR/lib-push.sh" "$1" 2>&1)
  [[ "$got" == "$2" ]] && pass "$1 → $2" || fail "$1: expected '$2', got '$got'"
}
expect_url "git@github.com:zxkane/autonomous-dev-team.git" "github.com/zxkane/autonomous-dev-team"
expect_url "git@github.com:/zxkane/x" "github.com/zxkane/x"
expect_url "git@host:123abc/r" "host/123abc/r"
expect_url "github.com:2222" "github.com"
expect_url "host:" "host"
expect_url "ssh://git@github.com:22/zxkane/autonomous-dev-team.git" "github.com/zxkane/autonomous-dev-team"
expect_url "ssh://host:/o/r" "host/o/r"
expect_url "ssh://git@[::1]:2222/o/r.git" "[::1]/o/r"
expect_url "ssh://[::1]/o/r.git" "[::1]/o/r"
expect_url "https://[::1]:/o/r" "[::1]:/o/r"
expect_url "https://user:tok@GitHub.COM./Zxkane/Repo.GIT" "github.com/zxkane/repo"
expect_url "https://github.com/zxkane/../zxkane/autonomous-dev-team.git" "github.com/zxkane/autonomous-dev-team"
expect_url "https://github.com/../../x/y" "github.com/x/y"

# ---------------------------------------------------------------------------
# TC-B32-005: lib.sh edit-path dedup under `set -u` (formerly `declare -A`)
# ---------------------------------------------------------------------------
echo ""
echo "=== TC-B32-005: edit-path parsing under set -u ==="
patch_payload=$(jq -cn --arg command '*** Begin Patch
*** Add File: a.md
+x
*** Update File: b name.ts
*** Update File: b name.ts
*** Move to: a.md
*** End Patch' '{tool_name:"apply_patch",tool_input:{command:$command}}')
got=$("$HOOK_BASH" -c 'set -u; source "$1"; parse_edit_file_operations "$2"' _ \
  "$HOOKS_DIR/lib.sh" "$patch_payload" 2>&1)
want=$'add\ta.md\nedit\tb name.ts\nmove\ta.md'
[[ "$got" == "$want" ]] && pass "duplicate patch operations collapse, order kept" ||
  fail "operations: expected '$want', got '$got'"
got=$("$HOOK_BASH" -c 'set -u; source "$1"; parse_edit_file_paths "$2"' _ \
  "$HOOKS_DIR/lib.sh" "$patch_payload" 2>&1)
want=$'a.md\nb name.ts'
[[ "$got" == "$want" ]] && pass "duplicate paths collapse, order kept" ||
  fail "paths: expected '$want', got '$got'"

# ---------------------------------------------------------------------------
# TC-B32-006: state-manager records staged files (formerly mapfile)
# ---------------------------------------------------------------------------
echo ""
echo "=== TC-B32-006: state-manager mark with staged files ==="
printf 'x\n' >"$REPO/one file.txt"
printf 'y\n' >"$REPO/two.txt"
git -C "$REPO" add "one file.txt" two.txt
ERR=$(cd "$REPO" && CLAUDE_PROJECT_DIR="$REPO" "$HOOK_BASH" "$HOOKS_DIR/state-manager.sh" \
  mark code-simplifier 2>&1 >/dev/null)
RC=$?
state=$(find "$REPO" -path '*/state/code-simplifier.json' 2>/dev/null | head -1)
files=""
[[ -n "$state" ]] && files=$(jq -r '.files | join(",")' "$state")
if [[ "$RC" -eq 0 && "$files" == "one file.txt,two.txt" ]]; then
  pass "state lists staged files: $files"
else
  fail "state-manager rc=$RC files='$files' err=$ERR"
fi

echo ""
echo "==============================================="
echo "Total: $((PASS + FAIL)) tests, $PASS pass, $FAIL fail"
echo "==============================================="
[[ "$FAIL" -eq 0 ]]
