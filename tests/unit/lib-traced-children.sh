#!/bin/bash
# Sourced helper (not a test): run traced child suites one at a time and
# report each by name. Bash 3.2 compatible.
#
#   traced_child_run <outdir> <name> <command> [args...]
#   traced_children_status
#
# traced_child_run sends the child's output and status to <outdir>/<name>.out
# and prints one pass line, or for a failure its name, status, FAIL lines and a
# short tail; it returns the child's status and records the failure. A caller
# runs every child, then ends with traced_children_status, which returns 1 when
# any child run in this shell failed and 0 otherwise.

TRACED_CHILDREN_FAILED=0

traced_child_run() {
  local outdir="$1" name="$2"
  shift 2
  local out="$outdir/$name.out" rc
  "$@" >"$out" 2>&1
  rc=$?
  if [[ "$rc" -eq 0 ]]; then
    printf 'PASS: traced child %s\n' "$name"
    return 0
  fi
  TRACED_CHILDREN_FAILED=$((TRACED_CHILDREN_FAILED + 1))
  printf 'FAIL: traced child %s (status %s)\n' "$name" "$rc"
  grep -a 'FAIL' "$out" | head -20
  printf -- '--- tail of %s ---\n' "$name"
  tail -15 "$out"
  return "$rc"
}

traced_children_status() {
  [[ "$TRACED_CHILDREN_FAILED" -eq 0 ]]
}
