#!/bin/bash
# test-hook-command-fallback.sh — Claude hook commands resolve the repo hook,
# then the user-scope hook, then do nothing (#577).
#
# Every command runs through `/bin/sh -c` with a clean environment, the way
# Claude Code runs hook commands, against temporary HOME and
# CLAUDE_PROJECT_DIR directories. Test IDs: docs/test-cases/hook-command-fallback.md.
#
# Run: bash tests/unit/test-hook-command-fallback.sh
#
# shellcheck disable=SC2016  # $CLAUDE_PROJECT_DIR / $h / $* are literal command text.

set -uo pipefail

PASS=0
FAIL=0
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
COMMON="$PROJECT_ROOT/skills/autonomous-common"
LIB="$COMMON/scripts/lib-installer.sh"
TEMPLATE="$COMMON/scripts/claude-settings.template.json"
INSTALLER="$COMMON/scripts/install-claude-hooks.sh"
USER_HOOKS_REL=".agents/skills/autonomous-common/hooks"
BARE_PREFIX='"$CLAUDE_PROJECT_DIR"/hooks/'

TMPDIR=$(mktemp -d)
trap 'rm -rf "$TMPDIR"' EXIT

pass() { echo "  PASS: $1"; PASS=$((PASS + 1)); }
fail() { echo "  FAIL: $1"; FAIL=$((FAIL + 1)); }
check() { if [[ "$1" == "$2" ]]; then pass "$3"; else fail "$3 (expected [$2], got [$1])"; fi; }

# render <template-file> — the fallback rendering, on stdout.
render() {
  bash -c 'source "$1" && render_claude_hook_fallbacks "$2"' _ "$LIB" "$1"
}

# fallback_for <canonical-command> — the rendering of one canonical command.
fallback_for() {
  local f="$TMPDIR/one.json"
  jq -n --arg c "$1" '{hooks: {Stop: [{hooks: [{type: "command", command: $c}]}]}}' > "$f"
  render "$f" | jq -r '.hooks.Stop[0].hooks[0].command'
}

# run_cmd <command> <project-dir> <home> <stdin> — sets OUT, ERR, RC.
run_cmd() {
  printf '%s' "$4" > "$TMPDIR/stdin"
  (cd "$2" && env -i PATH="$PATH" HOME="$3" CLAUDE_PROJECT_DIR="$2" \
    /bin/sh -c "$1" < "$TMPDIR/stdin" > "$TMPDIR/out" 2> "$TMPDIR/err")
  RC=$?
  OUT=$(cat "$TMPDIR/out")
  ERR=$(cat "$TMPDIR/err")
}

# stub_hook <path> <label> — prints label, args and stdin, then exits 7.
stub_hook() {
  mkdir -p "$(dirname "$1")"
  printf '#!/bin/sh\nprintf "%%s|%%s|%%s" "%s" "$*" "$(cat)"\nexit 7\n' "$2" > "$1"
  chmod +x "$1"
}

# merge <template> <target> <transform> — merge_hooks_settings, output discarded.
merge() {
  bash -c 'source "$1" && merge_hooks_settings "$2" "$3" ".hooks.PreToolUse | length > 0" "$4"' \
    _ "$LIB" "$@" >/dev/null 2>&1
}

CMD=$(fallback_for "${BARE_PREFIX}post-git-action-clear.sh commit code-simplifier" 2>/dev/null)
if [[ -z "$CMD" ]]; then
  echo "FAIL: render_claude_hook_fallbacks is missing or broken in $LIB"
  exit 1
fi
FALLBACK_JQ=$(bash -c 'source "$1"; printf %s "$CLAUDE_HOOK_FALLBACK_JQ"' _ "$LIB")
RENDERED_HOOKS=$(render "$TEMPLATE" | jq -S '.hooks')

echo "=== TC-HCF-001: neither hook exists → silent exit 0 ==="
p1="$TMPDIR/p1"; h1="$TMPDIR/h1"; mkdir -p "$p1" "$h1"
run_cmd "$CMD" "$p1" "$h1" '{}'
check "$RC|$OUT|$ERR" "0||" "no hook: rc 0, no stdout, no stderr"

echo "=== TC-HCF-002: only the user-scope hook exists ==="
p2="$TMPDIR/p2"; h2="$TMPDIR/h2"; mkdir -p "$p2"
stub_hook "$h2/$USER_HOOKS_REL/post-git-action-clear.sh" user
run_cmd "$CMD" "$p2" "$h2" '{"k":1}'
check "$RC" 7 "user hook exit status is propagated"
check "$OUT" 'user|commit code-simplifier|{"k":1}' "user hook ran with args and stdin"
check "$ERR" "" "no stderr"

echo "=== TC-HCF-003: both exist → repo hook wins ==="
p3="$TMPDIR/p3"; h3="$TMPDIR/h3"
stub_hook "$p3/hooks/post-git-action-clear.sh" repo
stub_hook "$h3/$USER_HOOKS_REL/post-git-action-clear.sh" user
run_cmd "$CMD" "$p3" "$h3" 'in'
check "$RC|$OUT" "7|repo|commit code-simplifier|in" "repo hook ran, user hook did not"

echo "=== TC-HCF-004: dangling repo hooks symlink → user hook ==="
p4="$TMPDIR/p4"; h4="$TMPDIR/h4"; mkdir -p "$p4"
ln -s "$TMPDIR/does-not-exist" "$p4/hooks"
stub_hook "$h4/$USER_HOOKS_REL/post-git-action-clear.sh" user
run_cmd "$CMD" "$p4" "$h4" ''
check "$RC|$OUT" "7|user|commit code-simplifier|" "user hook ran"

echo "=== TC-HCF-005: non-executable repo hook is not bypassed ==="
p5="$TMPDIR/p5"; h5="$TMPDIR/h5"
stub_hook "$p5/hooks/post-git-action-clear.sh" repo
chmod -x "$p5/hooks/post-git-action-clear.sh"
stub_hook "$h5/$USER_HOOKS_REL/post-git-action-clear.sh" user
run_cmd "$CMD" "$p5" "$h5" ''
# 126 is a non-blocking hook error; 2 would block the tool call.
check "$RC|$OUT" "126|" "repo hook selected (rc 126, non-blocking), user hook not run"

echo "=== TC-HCF-006: install-claude-hooks.sh writes fallback commands ==="
r6="$TMPDIR/r6"; mkdir -p "$r6"
git -C "$r6" init --quiet --initial-branch=main
(cd "$r6" && bash "$INSTALLER" --no-git-hook >/dev/null 2>&1)
settings="$r6/.claude/settings.json"
check "$(jq '[.hooks[][] | .hooks[]] | length' "$settings" 2>/dev/null)" \
  "$(jq '[.hooks[][] | .hooks[]] | length' "$TEMPLATE")" "same hook count as the template"
check "$(jq --arg p "$BARE_PREFIX" '[.. | .command? // empty | select(startswith($p))] | length' "$settings" 2>/dev/null)" \
  0 "no bare \$CLAUDE_PROJECT_DIR/hooks command"
check "$(jq -S '.hooks' "$settings" 2>/dev/null)" "$RENDERED_HOOKS" \
  "hooks equal the fallback rendering of the template"
# A merge into an existing settings.json renders too.
r6b="$TMPDIR/r6b"; mkdir -p "$r6b/.claude"
git -C "$r6b" init --quiet --initial-branch=main
echo '{"model":"m"}' > "$r6b/.claude/settings.json"
(cd "$r6b" && bash "$INSTALLER" --no-git-hook >/dev/null 2>&1)
check "$(jq -r '.model' "$r6b/.claude/settings.json")" m "existing keys kept on merge"
check "$(jq -S '.hooks' "$r6b/.claude/settings.json" 2>/dev/null)" "$RENDERED_HOOKS" \
  "merged hooks equal the fallback rendering"
check "$(jq -S '.hooks' "$PROJECT_ROOT/.claude/settings.json")" "$RENDERED_HOOKS" \
  "this repository's .claude/settings.json hooks equal the fallback rendering"

echo "=== TC-HCF-007: renderer refuses a non-canonical command ==="
for bad_cmd in "/opt/x.sh" "${BARE_PREFIX}x.sh ; echo done" "${BARE_PREFIX}x.sh \$(id)" "${BARE_PREFIX}x.sh a|b" \
  "${BARE_PREFIX}x.sh"$'\n'; do
  jq -n --arg c "$bad_cmd" '{hooks: {Stop: [{hooks: [{type: "command", command: $c}]}]}}' > "$TMPDIR/bad.json"
  bad_out=$(render "$TMPDIR/bad.json" 2>/dev/null); bad_rc=$?
  if [[ $bad_rc -ne 0 && -z "$bad_out" ]]; then pass "refused: ${bad_cmd//$'\n'/\\n}"; else fail "accepted: ${bad_cmd//$'\n'/\\n} (rc=$bad_rc)"; fi
done

# frontmatter_hooks <SKILL.md> — one "EVENT MATCHER COMMAND" line per hook
# under the frontmatter's top-level `hooks:` key and a group's own `hooks:`
# list (MATCHER is "-" for Stop). Commands keep their YAML single quotes (the
# commands contain no ').
frontmatter_hooks() {
  awk 'NR == 1 && $0 == "---" {fm = 1; next} fm && $0 == "---" {exit} fm' "$1" | awk '
    /^[A-Za-z_-]+:/ {in_hooks = ($0 == "hooks:"); next}
    !in_hooks {next}
    /^  [A-Za-z]+:$/ {ev = $1; sub(":", "", ev); m = "-"; grp = 0; next}
    /^    - / {grp = 0}
    /^    - matcher:/ {m = $3; gsub("\"", "", m)}
    /^(    - |      )hooks:$/ {grp = 1; next}
    grp && /^        - / {ty = ""}
    grp && /^        (- |  )type:/ {ty = $NF}
    grp && ty == "command" && /^ *command:/ {c = $0; sub(/^ *command: */, "", c); print ev, m, c}'
}

echo "=== TC-HCF-008: skill frontmatter carries the expected fallback commands ==="
expected_dev="PreToolUse Bash block-push-to-main.sh
PreToolUse Bash block-commit-outside-worktree.sh
PreToolUse Bash check-design-canvas.sh
PreToolUse Bash check-code-simplifier.sh
PreToolUse Bash check-pr-review.sh
PreToolUse Bash check-unit-tests.sh
PreToolUse Bash warn-skip-verification.sh
PreToolUse Bash check-rebase-before-push.sh
PreToolUse Write check-test-plan.sh
PreToolUse Edit check-test-plan.sh
PostToolUse Bash post-git-action-clear.sh commit code-simplifier
PostToolUse Bash post-git-action-clear.sh commit design-canvas
PostToolUse Bash post-git-action-clear.sh push pr-review
PostToolUse Bash post-git-push.sh
Stop - verify-completion.sh
Stop - check-session-knowledge.sh"
expected_review="PreToolUse Bash block-push-to-main.sh
Stop - verify-completion.sh
Stop - check-session-knowledge.sh"
for skill in autonomous-dev autonomous-review; do
  if [[ "$skill" == autonomous-dev ]]; then expected="$expected_dev"; else expected="$expected_review"; fi
  # Expected command for each line: the rendering of its canonical form.
  want=""
  while read -r ev m canonical; do
    want+="$ev $m '$(fallback_for "${BARE_PREFIX}${canonical}")'"$'\n'
  done <<< "$expected"
  got="$(frontmatter_hooks "$PROJECT_ROOT/skills/$skill/SKILL.md")"$'\n'
  if [[ "$got" == "$want" ]]; then
    pass "$skill: $(wc -l <<< "$expected" | tr -d ' ') hooks, each the fallback rendering"
  else
    fail "$skill frontmatter differs:"
    diff <(printf '%s' "$want") <(printf '%s' "$got") | sed 's/^/    /' | cut -c1-160
  fi
done

echo "=== TC-HCF-009: generated Stop commands with user-scope hooks only (CLI-level) ==="
p9="$TMPDIR/p9"; h9="$TMPDIR/h9"; mkdir -p "$p9" "$h9/.agents/skills"
cp -R "$COMMON" "$h9/.agents/skills/autonomous-common"
stop_json=$(jq -nc --arg d "$p9" '{hook_event_name: "Stop", stop_hook_active: false, session_id: "t", cwd: $d, transcript_path: "/nonexistent"}')
n=0
while IFS= read -r cmd; do
  n=$((n + 1))
  run_cmd "$cmd" "$p9" "$h9" "$stop_json"
  check "$RC|$ERR" "0|" "Stop command $n exits 0 with no stderr"
done < <(jq -r '.hooks.Stop[].hooks[].command' "$settings")
[[ $n -gt 0 ]] || fail "no Stop commands in generated settings"
for ev in PreToolUse PostToolUse; do
  bash_json=$(jq -nc --arg d "$p9" --arg ev "$ev" '{hook_event_name: $ev, tool_name: "Bash", session_id: "t", cwd: $d, tool_input: {command: "ls -la"}}
    | if $ev == "PostToolUse" then .tool_response = {stdout: "", stderr: "", interrupted: false} else . end')
  n=0
  while IFS= read -r cmd; do
    n=$((n + 1))
    run_cmd "$cmd" "$p9" "$h9" "$bash_json"
    check "$RC|$ERR" "0|" "$ev Bash command $n exits 0 with no stderr"
  done < <(jq -r --arg ev "$ev" '.hooks[$ev][] | select(.matcher == "Bash") | .hooks[].command' "$settings")
  [[ $n -gt 0 ]] || fail "no $ev Bash commands in generated settings"
done
# The user-scope trunk guard really runs: a trunk push is blocked (exit 2).
for src in settings frontmatter; do
  if [[ "$src" == settings ]]; then
    guard=$(jq -r '.hooks.PreToolUse[] | .hooks[].command | select(contains("/block-push-to-main.sh\""))' "$settings")
  else
    guard=$(frontmatter_hooks "$PROJECT_ROOT/skills/autonomous-review/SKILL.md" | awk '$1 == "PreToolUse" {sub(/^[^ ]+ [^ ]+ /, ""); print}')
    guard="${guard:1:${#guard}-2}"
  fi
  push_json=$(jq -nc --arg d "$p9" '{hook_event_name: "PreToolUse", tool_name: "Bash", session_id: "t", cwd: $d, tool_input: {command: "git push origin HEAD:main"}}')
  run_cmd "$guard" "$p9" "$h9" "$push_json"
  check "$RC" 2 "$src block-push-to-main command blocks a trunk push from user scope"
done

echo "=== TC-HCF-010: the old bare command fails in the same setup (regression) ==="
run_cmd "${BARE_PREFIX}verify-completion.sh" "$p9" "$h9" "$stop_json"
if [[ "$RC" -ne 0 && ( "$ERR" == *"not found"* || "$ERR" == *"No such file"* ) ]]; then
  pass "bare command: rc $RC, not found"
else
  fail "bare command: rc=$RC err=[$ERR]"
fi

echo "=== TC-HCF-011: a failed rendering writes no settings file ==="
t11="$TMPDIR/r11/.claude/settings.json"
merge "$TEMPLATE" "$t11" empty; rc11=$?
if [[ $rc11 -ne 0 && ! -e "$t11" ]]; then pass "no output: non-zero exit, no file"; else fail "rc=$rc11, file exists: $([[ -e "$t11" ]] && echo yes || echo no)"; fi
merge "$TEMPLATE" "$t11" ". , ."; rc11=$?
if [[ $rc11 -ne 0 && ! -e "$t11" ]]; then pass "two objects: non-zero exit, no file"; else fail "two objects: rc=$rc11"; fi
# An existing settings.json that is a symlink stays the same symlink.
t11b="$TMPDIR/r11b/.claude/settings.json"; mkdir -p "$(dirname "$t11b")"
echo '{"model":"m"}' > "$TMPDIR/r11b/real.json"; ln -s "$TMPDIR/r11b/real.json" "$t11b"
merge "$TEMPLATE" "$t11b" ". , ."; rc11=$?
check "$rc11|$([[ -L "$t11b" ]] && echo link)|$(jq -c . "$t11b")" '1|link|{"model":"m"}' \
  "two objects on merge: exit 1, symlink and content unchanged"
check "$(find "$TMPDIR/r11b" -name '*.bak.*' | wc -l | tr -d ' ')" 0 "no backup left behind"
# A first-time file gets the template's mode, as plain cp gives it: a 0644
# template under umask 002 must not yield a group-writable settings.json.
r11c="$TMPDIR/r11c"; mkdir -p "$r11c/.claude"
cp "$TEMPLATE" "$TMPDIR/tmpl644.json"; chmod 644 "$TMPDIR/tmpl644.json"
(umask 002 && merge "$TMPDIR/tmpl644.json" "$r11c/.claude/settings.json" "$FALLBACK_JQ")
check "$(ls -l "$r11c/.claude/settings.json" | cut -c1-10)" "-rw-r--r--" "first-time file is 0644, not group-writable"
# A dangling settings.json symlink (target dir not mounted) fails and stays a link.
r11d="$TMPDIR/r11d/.claude"; mkdir -p "$r11d"; ln -s "$TMPDIR/unmounted/settings.json" "$r11d/settings.json"
merge "$TEMPLATE" "$r11d/settings.json" "$FALLBACK_JQ"; rc11=$?
check "$rc11|$(readlink "$r11d/settings.json")" "1|$TMPDIR/unmounted/settings.json" "dangling symlink: exit 1, link unchanged"
# A rewrite that fails part-way leaves the plain template copy, not torn JSON.
# The printf override writes a fragment and fails, as a quota error would.
r11e="$TMPDIR/r11e/.claude"; mkdir -p "$r11e"
bash -c 'source "$1"; printf() { builtin printf "{\"torn"; return 1; }
  merge_hooks_settings "$2" "$3" ".hooks.PreToolUse | length > 0" "$4"' \
  _ "$LIB" "$TEMPLATE" "$r11e/settings.json" "$FALLBACK_JQ" >/dev/null 2>&1; rc11=$?
if [[ $rc11 -ne 0 ]] && cmp -s "$TEMPLATE" "$r11e/settings.json"; then
  pass "failed rewrite: exit $rc11, file equals the template"
else
  fail "failed rewrite: rc=$rc11, content: $(head -c 40 "$r11e/settings.json" 2>/dev/null)"
fi

echo "=== TC-HCF-012: frontmatter Stop commands run the user-scope hooks ==="
for skill in autonomous-dev autonomous-review; do
  p12="$TMPDIR/p12-$skill"; h12="$TMPDIR/h12-$skill"; m12="$TMPDIR/m12-$skill"
  mkdir -p "$p12" "$m12" "$h12/$USER_HOOKS_REL"
  for name in verify-completion.sh check-session-knowledge.sh; do
    printf '#!/bin/sh\ncat > "%s/%s"\n' "$m12" "$name" > "$h12/$USER_HOOKS_REL/$name"
    chmod +x "$h12/$USER_HOOKS_REL/$name"
  done
  while read -r ev m quoted; do
    [[ "$ev" == Stop ]] || continue
    cmd="${quoted:1:${#quoted}-2}"
    run_cmd "$cmd" "$p12" "$h12" "$stop_json"
    [[ "$RC|$ERR" == "0|" ]] || fail "$skill Stop command: rc=$RC err=[$ERR]"
  done < <(frontmatter_hooks "$PROJECT_ROOT/skills/$skill/SKILL.md")
  if [[ "$(cat "$m12/verify-completion.sh" 2>/dev/null)" == "$stop_json" \
     && "$(cat "$m12/check-session-knowledge.sh" 2>/dev/null)" == "$stop_json" ]]; then
    pass "$skill: both Stop hooks ran with the hook JSON"
  else
    fail "$skill: markers: $(ls "$m12" | tr '\n' ' ')"
  fi
done

echo "=== TC-HCF-013: an empty or relative HOME never selects a user-scope path ==="
p13="$TMPDIR/p13"; mkdir -p "$p13"
# A hook at <cwd>/relhome/... would be picked by an unguarded relative HOME.
stub_hook "$p13/relhome/$USER_HOOKS_REL/post-git-action-clear.sh" relative
for home in relhome ""; do
  run_cmd "$CMD" "$p13" "$home" ''
  check "$RC|$OUT|$ERR" "0||" "HOME=[$home]: no hook run, silent exit 0"
done

echo "=== TC-HCF-014: without readlink -f nothing is loaded from the working directory ==="
fakebin="$TMPDIR/fakebin"; mkdir -p "$fakebin"
printf '#!/bin/sh\nif [ "$1" = -f ]; then echo "readlink: illegal option -- f" >&2; exit 1; fi\nexec %s "$@"\n' \
  "$(command -v readlink)" > "$fakebin/readlink"
chmod +x "$fakebin/readlink"
p14="$TMPDIR/p14"; mkdir -p "$p14"
git -C "$p14" init --quiet --initial-branch=main
printf 'touch "%s/lib-loaded"\n' "$p14" > "$p14/lib.sh"
printf 'open("%s/py-ran", "w")\n' "$p14" > "$p14/session-knowledge.py"
knowledge_cmd=$(jq -r '.hooks.Stop[].hooks[].command | select(contains("check-session-knowledge.sh"))' "$settings")
json14=$(jq -nc --arg d "$p14" '{hook_event_name: "Stop", session_id: "t", cwd: $d}')
PATH="$fakebin:$PATH" run_cmd "$knowledge_cmd" "$p14" "$h9" "$json14"
check "$RC|$ERR|$([[ -e "$p14/lib-loaded" ]] && echo loaded)" "0||" \
  "check-session-knowledge.sh: silent exit 0, ./lib.sh not sourced"
(cd "$p14" && PATH="$fakebin:$PATH" bash "$h9/.agents/skills/autonomous-common/scripts/session-knowledge.sh" check \
  >/dev/null 2>"$TMPDIR/err14"); rc14=$?
check "$rc14|$([[ -e "$p14/py-ran" ]] && echo ran)" "1|" "session-knowledge.sh: exit 1, ./session-knowledge.py not run"
grep -q 'cannot resolve its own path' "$TMPDIR/err14" && pass "session-knowledge.sh explains the failure" \
  || fail "session-knowledge.sh stderr: $(cat "$TMPDIR/err14")"

echo ""
echo "Total: $((PASS + FAIL)) tests, $PASS pass, $FAIL fail"
[[ $FAIL -eq 0 ]]
