#!/bin/bash
# Issue #570: every hook message that tells the agent to run
# `state-manager.sh … mark …` must name a command that works from the cwd the
# agent is in. Fixture: a consumer project whose `hooks/` is an untracked copy
# in the main checkout (as `npx skills add` leaves it), so a linked worktree has
# no `hooks/`. Each hook runs from a subdirectory of that worktree; the printed
# command is then run from the same cwd and must mark the action for the
# worktree's HEAD, not the main checkout's. The project path contains a space
# and a quote so the printed command's quoting is tested.

set -uo pipefail

PASS=0
FAIL=0
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
HOOKS_SRC="$PROJECT_ROOT/skills/autonomous-common/hooks"
TMPDIR=$(mktemp -d)
trap 'rm -rf "$TMPDIR"' EXIT

ok() {
  echo "  PASS: $1"
  PASS=$((PASS + 1))
}

bad() {
  echo "  FAIL: $1"
  FAIL=$((FAIL + 1))
}

# Hermetic env: no inherited project/trunk overrides, git identity pinned.
unset CLAUDE_PROJECT_DIR AUTONOMOUS_PROJECT_DIR BASE_BRANCH TRUNK_BRANCH \
  GIT_DIR GIT_WORK_TREE
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.com \
  GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.com
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1

PROJ="$TMPDIR/consumer project's"
WT="$PROJ/.worktrees/feat-x"
WT_SUB="$WT/src"
SM="$PROJ/hooks/state-manager.sh"
mkdir -p "$PROJ"
git -C "$PROJ" init -q -b main
git -C "$PROJ" commit -q --allow-empty -m init
cp -R "$HOOKS_SRC" "$PROJ/hooks"
printf 'hooks/\n.worktrees/\n.agents/\n' > "$PROJ/.git/info/exclude"
git -C "$PROJ" worktree add -q "$WT" -b feat/x
git -C "$WT" commit -q --allow-empty -m feat
mkdir -p "$WT_SUB"
printf 'export const a = 1;\n' > "$WT_SUB/a.ts"
git -C "$WT" add src/a.ts

# gh stub for verify-completion: green CI, a PR, no review threads, and an E2E
# check that has not passed, so the hook reaches its E2E block message.
STUB_BIN="$TMPDIR/bin"
mkdir -p "$STUB_BIN"
cat > "$STUB_BIN/gh" <<'EOF'
#!/bin/bash
case "$1 $2" in
  "pr view") echo 7 ;;
  "run list") echo '[{"status":"completed","conclusion":"success"}]' ;;
  "pr checks") echo '[{"name":"e2e","state":"FAILURE"}]' ;;
  *) exit 1 ;;
esac
EOF
chmod +x "$STUB_BIN/gh"

if [[ ! -e "$WT/hooks" &&
  "$(git -C "$WT" rev-parse HEAD)" != "$(git -C "$PROJ" rev-parse HEAD)" ]]; then
  ok "fixture: worktree has no hooks/ and its own HEAD"
else
  bad "fixture: worktree has hooks/ or shares the main checkout's HEAD"
fi

payload_bash() {
  jq -nc --arg c "$1" \
    '{tool_name:"Bash",tool_input:{command:$c},tool_response:{exit_code:0}}'
}

# Extract the `… state-manager.sh mark <action>` command from hook output.
extract_command() {
  grep -m1 -E 'state-manager\.sh[^[:space:]]* mark ' |
    sed -E 's/^[[:space:]]*//; s/^.*: `//; s/`.*$//'
}

# run_hook <hook> <stream: stderr|context> <payload>; sets HOOK_OUT, HOOK_RC.
run_hook() {
  local hook="$1" stream="$2" payload="$3" out_file="$TMPDIR/hook.out"
  if [[ "$stream" == "context" ]]; then
    (cd "$WT_SUB" && printf '%s' "$payload" |
      PATH="$STUB_BIN:$PATH" bash "$PROJ/hooks/$hook" >"$out_file" 2>/dev/null)
    HOOK_RC=$?
    HOOK_OUT=$(jq -r '.hookSpecificOutput.additionalContext' "$out_file")
  else
    (cd "$WT_SUB" && printf '%s' "$payload" |
      PATH="$STUB_BIN:$PATH" bash "$PROJ/hooks/$hook" 2>"$out_file" >/dev/null)
    HOOK_RC=$?
    HOOK_OUT=$(cat "$out_file")
  fi
}

# check_hook <hook> <action> <stream> <expected rc> <payload>
check_hook() {
  local hook="$1" action="$2" stream="$3" want_rc="$4" payload="$5"
  local printed rc

  (cd "$WT_SUB" && "$SM" clear "$action" >/dev/null 2>&1) || true
  run_hook "$hook" "$stream" "$payload"
  if [[ "$HOOK_RC" != "$want_rc" ]]; then
    bad "$hook: exit code $HOOK_RC, expected $want_rc"
  fi
  printed=$(printf '%s\n' "$HOOK_OUT" | extract_command)
  if [[ -z "$printed" ]]; then
    bad "$hook: message names no state-manager mark command"
    return
  fi
  if [[ "$printed" != "$(printf '%q' "$SM") mark $action" ]]; then
    bad "$hook: printed command is not the quoted absolute path: $printed"
  fi
  (cd "$WT_SUB" && bash -c "$printed" >/dev/null 2>&1)
  rc=$?
  if (( rc != 0 )); then
    bad "$hook: printed command fails from the worktree (rc=$rc): $printed"
    return
  fi
  if (cd "$WT_SUB" && "$SM" check "$action" >/dev/null 2>&1); then
    ok "$hook: printed command marks $action for the worktree HEAD"
  else
    bad "$hook: $action not marked for the worktree HEAD after running: $printed"
  fi
  if (cd "$PROJ" && "$SM" check "$action" >/dev/null 2>&1); then
    bad "$hook: running the printed command also marked the main checkout"
  fi
}

echo "=== hook messages name a runnable state-manager command (#570) ==="
push_payload=$(payload_bash 'git push -u origin feat/x')
commit_payload=$(payload_bash 'git commit -m x')
check_hook check-pr-review.sh pr-review stderr 2 "$push_payload"
run_hook check-pr-review.sh stderr "$push_payload"
if [[ "$HOOK_RC" == 0 ]]; then
  ok "check-pr-review.sh: push allowed after the printed mark"
else
  bad "check-pr-review.sh: push still blocked after the printed mark (rc=$HOOK_RC)"
fi
check_hook check-code-simplifier.sh code-simplifier stderr 2 "$commit_payload"
check_hook check-unit-tests.sh unit-tests stderr 0 "$commit_payload"
check_hook check-design-canvas.sh design-canvas stderr 0 "$commit_payload"
check_hook check-test-plan.sh test-plan stderr 0 \
  "$(jq -nc --arg p "$WT_SUB/new.ts" \
    '{tool_name:"Write",tool_input:{file_path:$p,content:"x"}}')"
check_hook verify-completion.sh e2e-tests stderr 2 '{}'
check_hook post-git-push.sh e2e-tests context 0 "$push_payload"

echo "=== no hook hard-codes the relative command ==="
# Every hook file that names state-manager.sh in a message is covered above;
# this keeps a new message from reintroducing the relative form.
if grep -n 'hooks/state-manager\.sh mark' "$HOOKS_SRC"/*.sh; then
  bad "a hook still prints the relative hooks/state-manager.sh mark command"
else
  ok "no relative hooks/state-manager.sh mark command in hook sources"
fi

echo
echo "Results: $PASS passed, $FAIL failed"
(( FAIL == 0 ))
