#!/bin/bash
# test-block-push-nested-shell.sh — issue #573 regression tests.
#
# A push in command text that a shell or `eval` executes — `bash -c "…"`,
# `su -c`, `flock -c`, `script -c`, `watch '…'`, `eval '…'`, a here-string on
# a shell's stdin — must be judged exactly as if it were written at the top
# level. Data-only text stays allowed; unreadable text that could push fails
# closed.
#
# Run: bash tests/unit/test-block-push-nested-shell.sh

set -uo pipefail

# HOOK_BUDGET_SCALE multiplies the wall-clock budgets below (default 1). The
# bash 3.2 lane (tests/e2e/run-hooks-bash32.sh) sets it, since bash 3.2 runs
# the hooks 2-3x slower; the decisions asserted are unchanged.
BUDGET_SCALE="${HOOK_BUDGET_SCALE:-1}"
[[ "$BUDGET_SCALE" =~ ^[1-9][0-9]*$ ]] || BUDGET_SCALE=1

PASS=0
FAIL=0
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
HOOK="$PROJECT_ROOT/skills/autonomous-common/hooks/block-push-to-main.sh"
TMPDIR=$(mktemp -d) && [[ -d "$TMPDIR" ]] || { echo "mktemp failed" >&2; exit 1; }
trap 'rm -rf "$TMPDIR"' EXIT

unset CLAUDE_PROJECT_DIR AUTONOMOUS_PROJECT_DIR BASE_BRANCH TRUNK_BRANCH \
  PUSH_ALLOWED_REMOTE_URLS GIT_DIR GIT_WORK_TREE
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 \
  GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.com \
  GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.com

PROJECT_URL="https://github.com/example-owner/example-project.git"
MAIN="$TMPDIR/repo"
WT="$TMPDIR/repo/.worktrees/feat-x"

setup_pair() {
  rm -rf "${MAIN:?}"
  git init -q -b main "$MAIN"
  git -C "$MAIN" commit -q --allow-empty -m init
  git -C "$MAIN" remote add origin "$PROJECT_URL"
  git -C "$MAIN" worktree add -q "$WT" -b feat/x
  git -C "$MAIN" config branch.feat/x.remote origin
  git -C "$MAIN" config branch.feat/x.merge refs/heads/feat/x
}

hook_rc() {
  local cmd="$1" cwd="$2"
  (cd "$cwd" && jq -nc --arg c "$cmd" '{tool_input:{command:$c}}' |
    CLAUDE_PROJECT_DIR="$MAIN" timeout "$((10 * BUDGET_SCALE))" bash "$HOOK" >/dev/null 2>&1)
  echo $?
}

expect() {
  local want="$1" cwd="$2" cmd="$3" got
  got=$(hook_rc "$cmd" "$cwd")
  if [[ "$got" == "$want" ]]; then
    echo "  PASS: [${cwd##*/}] ${cmd//$TMPDIR/\$T} → $want"
    PASS=$((PASS + 1))
  else
    echo "  FAIL: [${cwd##*/}] ${cmd//$TMPDIR/\$T} → $got, expected $want"
    FAIL=$((FAIL + 1))
  fi
}
allow() { expect 0 "$@"; }
block() { expect 2 "$@"; }

echo "=== TC-NSP-01: trunk pushes in executed command text → block ==="
setup_pair
for cmd in 'bash -c "git push origin main"' "sh -c 'git push origin main'" \
  'bash -lc "git push origin main"' "zsh -c 'git push origin main'" \
  "dash -c 'git push origin main'" "bash -ec 'git push origin main'" \
  "bash -o pipefail -c 'git push origin main'" "bash -- -c 'x'; sh -c 'git push origin main'" \
  "eval 'git push origin main'" 'eval "git push origin main"' "eval git push origin 'main'" \
  "timeout 60 bash -c 'git push origin main'" "nohup sh -c 'git push origin main'" \
  "env FOO=1 bash -c 'git push origin main'" "sudo -u nobody sh -c 'git push origin main'" \
  "bash <<< 'git push origin main'" "sh <<<'git push origin main'" \
  "su -c 'git push origin main' someone" "su --command='git push origin main' someone" \
  "runuser -u someone -- sh -c 'git push origin main'" \
  "xargs -I{} sh -c 'git push origin main' <<< x" \
  "watch 'git push origin main'" "watch -n 5 git push origin main" \
  "flock /tmp/l -c 'git push origin main'" "script -qc 'git push origin main' /dev/null" \
  "bash -c 'git push origin +main'" "bash -c 'git add . && git push origin HEAD:main'" \
  "bash -c \"sh -c 'git push origin main'\"" "echo ok && bash -c 'git push origin main'"; do
  block "$MAIN" "$cmd"
done
# Refspec-less push of the current branch while on main.
block "$MAIN" "zsh -c 'git push'"

echo "=== TC-NSP-02: data-only or feature command text → allow ==="
setup_pair
for cmd in 'bash -c "echo git push origin main"' 'bash -c "git status"' "sh -c 'npm test'" \
  'eval "echo hi"' "bash -c 'git push origin feat/x'" "eval 'git push origin feat/x'" \
  "bash -c 'printf %s \"git push origin main\"'" "watch -n 5 git status" \
  "bash <<< 'echo hi'" "bash script.sh" "bash -x ./build.sh --target main"; do
  allow "$WT" "$cmd"
done
allow "$WT" "bash -c 'git push'"

echo "=== TC-NSP-03: nested text runs in the walk's directory ==="
setup_pair
allow "$MAIN" "bash -c 'cd $WT && git push'"
block "$WT" "bash -c 'cd $MAIN && git push'"
block "$WT" "cd $MAIN && bash -c 'git push'"
allow "$MAIN" "cd $WT && bash -c 'git push'"
block "$WT" "git checkout main && bash -c 'git push'"
block "$WT" "env -C $MAIN bash -c 'git push'"
block "$WT" "su - someone -c 'git push origin feat/x'"

echo "=== TC-NSP-04: unreadable or too deep → block ==="
setup_pair
for cmd in 'bash -c "$CMD"' 'eval "$X"' 'sh -c "git push origin $B"' \
  'bash -c "echo hi; $CMD"' 'eval $X' \
  "bash -c \"bash -c \\\"bash -c 'bash -c \\\\\\\"git push origin feat/x\\\\\\\"'\\\"\""; do
  block "$WT" "$cmd"
done
allow "$WT" 'bash -c "echo $HOME"'

# Design review (Codex) cases.
echo "=== TC-NSP-06: executable spellings, here-string layouts, option grammar ==="
setup_pair
for cmd in "\"/bin/bash\" -c 'git push origin main'" "/bin/sh -c '/usr/bin/git push origin main'" \
  "/usr/bin/git push origin main" "bash<<<'git push origin main'" \
  "/bin/bash<<<'git push origin main'" \
  "<<< 'git push origin main' bash" "0<<<'git push origin main' sh" \
  "bash -c -- 'git push origin main'" "bash -c -e 'git push origin main'" \
  "fish -C 'git push origin main'" "bash -c \$'git push origin main'"; do
  block "$MAIN" "$cmd"
done
# `-n` is not an exemption: an interactive shell ignores it.
block "$MAIN" "bash -n -c 'git push origin main'"
for cmd in "bash -c 'cat' <<< 'git push origin main'" \
  "printf '%s\\n' bash -c 'git push origin main'" "echo bash -c 'git push origin main'" \
  "bash -c 'echo ok # example; git push origin main'"; do
  allow "$MAIN" "$cmd"
done

echo "=== TC-NSP-07: expansions the child shell evaluates ==="
setup_pair
for cmd in "bash -c '\$1' _ 'git push origin main'" "bash -c '\"\$@\"' _ git push origin main" \
  "echo x | xargs -I{} sh -c '{}'" "bash -c 'X=1; \$CMD'"; do
  block "$WT" "$cmd"
done

echo "=== TC-NSP-08: effects and context carry across the boundary ==="
setup_pair
block "$WT" "bash -c 'gh pr checkout 1' && git push"
block "$WT" "bash -c 'git checkout main' && git push"
block "$WT" "env -i bash -c 'git push origin feat/x'"
block "$WT" "env -u GIT_DIR sh -c 'git push'"
block "$WT" "for i in 1 2; do bash -c 'git push'; cd $MAIN; done"
block "$WT" "bash -c 'git push origin feat/x'; git push origin main"
block "$WT" "git push origin feat/x && bash -c 'git push origin main'"
allow "$WT" "bash -c 'git push origin feat/x' && git push origin feat/x"

echo "=== TC-NSP-09: the parser reports the nested destination ==="
setup_pair
out=$(cd "$MAIN" && bash -c 'source "$1/lib.sh"; source "$1/lib-push.sh"
parse_push_target_refspec "timeout 60 bash -c '"'"'git push origin main'"'"'"; echo "rc=$?"' _ \
  "$PROJECT_ROOT/skills/autonomous-common/hooks" 2>/dev/null)
if [[ "$out" == $'refs/heads/main\nrc=0' ]]; then
  echo "  PASS: nested trunk push parsed as main (rc 0)"
  PASS=$((PASS + 1))
else
  echo "  FAIL: nested trunk push parse: $out"
  FAIL=$((FAIL + 1))
fi
out=$(cd "$MAIN" && bash -c 'source "$1/lib.sh"; source "$1/lib-push.sh"
parse_push_target_refspec "bash -c \"\$CMD\""; echo "rc=$?"' _ \
  "$PROJECT_ROOT/skills/autonomous-common/hooks" 2>/dev/null)
if [[ "$out" == *rc=2 ]]; then
  echo "  PASS: dynamic nested command parsed as unknown (rc 2)"
  PASS=$((PASS + 1))
else
  echo "  FAIL: dynamic nested command parse: $out"
  FAIL=$((FAIL + 1))
fi

# Implementation review cases.
echo "=== TC-NSP-10: wrappers, argv forms, stdin scripts, other shells ==="
setup_pair
for cmd in "timeout --signal KILL 10 bash -c 'git push origin main'" \
  "timeout -s KILL --kill-after 5 10 sh -c 'git push origin main'" \
  "watch -x git push origin main" "flock /tmp/l git push origin main" \
  "bash /dev/stdin <<< 'git push origin main'" "bash - <<< 'git push origin main'" \
  "bash -c 'bash' <<< 'git push origin main'" "bash -i -n -c 'git push origin main'" \
  "rbash -c 'git push origin main'" "busybox sh -c 'git push origin main'" \
  "/bin/ba?h -c 'git push origin main'" \
  "python3 -c \"import os; os.system('git push origin main')\"" \
  "exec -a x bash -c 'git push origin main'"; do
  block "$MAIN" "$cmd"
done
block "$WT" "bash -c 'set -a; git switch topic' && git push"
for cmd in 'bash -n -- "$script"' "flock -s /tmp/index.lock grep -c \"\$pattern\" index.txt" \
  "watch -x grep -F 'error; \$USER' build.log" "python3 -c 'print(1)' && git push origin feat/x" \
  "flock /tmp/l git status"; do
  allow "$WT" "$cmd"
done
many=""
for ((i = 0; i < 400; i++)); do many+="bash -c ':'; "; done
start=$(date +%s)
rc=$(hook_rc "${many}git push origin feat/x" "$WT")
elapsed=$(( $(date +%s) - start ))
if [[ "$rc" == 0 ]] && (( elapsed <= 5 * BUDGET_SCALE )); then
  echo "  PASS: 400 no-op nested shells → allowed in ${elapsed}s"
  PASS=$((PASS + 1))
else
  echo "  FAIL: 400 no-op nested shells → rc=$rc in ${elapsed}s (want 0 within 5 s)"
  FAIL=$((FAIL + 1))
fi

echo "=== TC-NSP-11: long wrapper options, attached xargs options, more shells ==="
setup_pair
for cmd in "timeout --kill-after 5 60 bash -c 'git push origin main'" \
  "nice --adjustment 5 bash -c 'git push origin main'" "env --unset FOO bash -c 'git push origin main'" \
  "xargs --max-args 1 sh -c 'git push origin main' <<< x" "xargs --delimiter , sh -c 'git push origin main' <<< x" \
  "ionice --class 2 bash -c 'git push origin main'" "stdbuf --output L bash -c 'git push origin main'" \
  "xargs -IX sh -c 'git push origin main' <<< a" "xargs --replace=X sh -c 'git push origin main' <<< a" \
  "xargs -i sh -c 'git push origin main' <<< a" '$SHELL -c "git push origin main"' \
  '"$BASH" -c "git push origin main"' "bash -s foo <<< 'git push origin main'" \
  "rzsh -c 'git push origin main'" "zsh5 -c 'git push origin main'" "static-sh -c 'git push origin main'" \
  "env -S \"bash -c 'git push origin main'\"" "coproc bash -c 'git push origin main'; wait"; do
  block "$MAIN" "$cmd"
done
block "$WT" "echo 'git checkout main' | sh && git push"
block "$MAIN" "bash -c \"g''it push origin main\""
block "$MAIN" "bash -c 'g\\it push origin main'"
block "$WT" "myrunner 'git checkout main' && git push"
block "$WT" "xargs -I{} sh -c 'eval {}' <<< x && git push origin feat/x"
block "$WT" "xargs -I{} sh -c 'bash -c {}' <<< x"

echo "=== TC-NSP-12: ordinary commands stay allowed ==="
setup_pair
for cmd in 'eval "$(ssh-agent -s)"' 'eval $(opam env)' \
  '/bin/bash -c "$(curl -fsSL https://example.com/install.sh)"' \
  '"$PYTHON" -m pytest -q && bash scripts/check.sh' '$(npm bin)/eslint . ; sh -n x.sh' \
  '"$JQ" -r .x <<< "$json"' 'ls | xargs -I{} sh -c "echo {}; wc -l {}"' \
  'git commit --allow-empty -m "switch to gh api" && git push origin feat/x' \
  'git add -A && git commit -m "docs: mention gh pr create and git checkout" && git push -u origin feat/x' \
  'echo "gh" && git push origin feat/x' "ssh -c aes128-ctr host 'git status'"; do
  allow "$WT" "$cmd"
done
cmdlist=""
for ((i = 0; i < 440; i++)); do cmdlist+="sh -c :; "; done
start=$(date +%s)
rc=$(hook_rc "${cmdlist}git push origin main" "$MAIN")
elapsed=$(( $(date +%s) - start ))
if [[ "$rc" == 2 ]] && (( elapsed <= 5 * BUDGET_SCALE )); then
  echo "  PASS: 440 no-op shells + trunk push → blocked in ${elapsed}s"
  PASS=$((PASS + 1))
else
  echo "  FAIL: 440 no-op shells + trunk push → rc=$rc in ${elapsed}s (want 2 within 5 s)"
  FAIL=$((FAIL + 1))
fi
cmdlist=""
for ((i = 0; i < 150; i++)); do cmdlist+='eval "$(echo true)"; '; done
start=$(date +%s)
rc=$(hook_rc "${cmdlist}git push origin main" "$MAIN")
elapsed=$(( $(date +%s) - start ))
if [[ "$rc" == 2 ]] && (( elapsed <= 5 * BUDGET_SCALE )); then
  echo "  PASS: 150 eval substitutions + trunk push → blocked in ${elapsed}s"
  PASS=$((PASS + 1))
else
  echo "  FAIL: 150 eval substitutions + trunk push → rc=$rc in ${elapsed}s (want 2 within 5 s)"
  FAIL=$((FAIL + 1))
fi

echo "=== TC-NSP-05: nested parsing stays within the hook budget ==="
setup_pair
long=""
for ((i = 0; i < 40; i++)); do long+="bash -c 'echo $i'; "; done
start=$(date +%s)
rc=$(hook_rc "${long}git push origin feat/x" "$WT")
elapsed=$(( $(date +%s) - start ))
if [[ "$rc" == 0 ]] && (( elapsed <= 5 * BUDGET_SCALE )); then
  echo "  PASS: 40 nested shells → allowed in ${elapsed}s"
  PASS=$((PASS + 1))
else
  echo "  FAIL: 40 nested shells → rc=$rc in ${elapsed}s (want 0 within 5 s)"
  FAIL=$((FAIL + 1))
fi

echo ""
echo "Total: $((PASS + FAIL)) tests, $PASS pass, $FAIL fail"
(( FAIL == 0 ))
