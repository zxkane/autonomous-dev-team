#!/bin/bash
# Unit tests for tests/unit/lib-traced-children.sh (issue #596): each traced
# child is run on its own, so one failing child is named and reported even
# when a later child passes.

set -uo pipefail

PASS=0
FAIL=0
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
HELPER="$SCRIPT_DIR/lib-traced-children.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

pass() { printf 'PASS: %s\n' "$1"; PASS=$((PASS + 1)); }
fail() { printf 'FAIL: %s\n' "$1"; FAIL=$((FAIL + 1)); }
assert_eq() {
  if [[ "$2" == "$3" ]]; then pass "$1"; else fail "$1 (expected='$2' actual='$3')"; fi
}
assert_contains() {
  if [[ "$3" == *"$2"* ]]; then pass "$1"; else fail "$1 (missing='$2')"; fi
}

# shellcheck source=/dev/null
source "$HELPER"

make_stub() {
  local name="$1" rc="$2" fail_line="${3:-}"
  {
    printf '#!/bin/bash\n'
    printf 'echo "PASS: %s ran"\n' "$name"
    if [[ -n "$fail_line" ]]; then printf "printf '%%b\\\\n' '%s'\n" "$fail_line"; fi
    # more lines than the helper's tail, so only its FAIL scan can show the line
    printf 'i=0; while [ "$i" -lt 20 ]; do i=$((i + 1)); echo "more output $i"; done\n'
    printf 'echo "ran" >>"%s/ran"\n' "$WORK"
    printf 'exit %s\n' "$rc"
  } >"$WORK/$name.sh"
  chmod +x "$WORK/$name.sh"
}

# run_three <rc1> <rc2> <rc3>: run the stubs the way test-lib-turn-limit.sh
# runs its children: one call each, then traced_children_status
run_three() {
  : >"$WORK/ran"
  make_stub alpha "$1" '  \033[0;31mFAIL\033[0m: alpha broke'
  make_stub beta "$2" 'FAIL: beta broke'
  make_stub gamma "$3"
  (
    traced_child_run "$WORK/out" alpha "$WORK/alpha.sh"
    traced_child_run "$WORK/out" beta "$WORK/beta.sh"
    traced_child_run "$WORK/out" gamma "$WORK/gamma.sh"
    traced_children_status
  ) 2>&1
}

mkdir -p "$WORK/out"

echo "== all stubs pass =="
output="$(run_three 0 0 0)"
assert_eq "all passing children return 0" 0 "$?"
assert_contains "pass line names alpha" "PASS: traced child alpha" "$output"
assert_contains "pass line names gamma" "PASS: traced child gamma" "$output"

echo "== first stub fails =="
output="$(run_three 3 0 0)"
assert_eq "failing first child returns non-zero" 1 "$?"
assert_contains "names the failing child and status" "FAIL: traced child alpha (status 3)" "$output"
assert_contains "prints the child's FAIL line" "alpha broke" "$output"
assert_contains "later children still run" "PASS: traced child gamma" "$output"
assert_eq "all three children ran" 3 "$(wc -l <"$WORK/ran" | tr -d ' ')"

echo "== second stub fails =="
output="$(run_three 0 5 0)"
assert_eq "failing second child returns non-zero" 1 "$?"
assert_contains "names beta and status" "FAIL: traced child beta (status 5)" "$output"
assert_contains "prints beta's FAIL line" "FAIL: beta broke" "$output"
assert_contains "alpha still reported as passing" "PASS: traced child alpha" "$output"
assert_contains "gamma still runs after beta" "PASS: traced child gamma" "$output"

printf 'TRACED-CHILDREN-UNIT-SUMMARY pass=%s fail=%s\n' "$PASS" "$FAIL"
[[ "$FAIL" -eq 0 ]]
