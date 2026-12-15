#!/bin/bash
# Sourced helper (not a test): run one traced child suite on its own and report
# it by name. Bash 3.2 compatible.
#
#   traced_child_run <outdir> <name> <command> [args...]
#
# Output and status of the child go to <outdir>/<name>.out. Prints one pass
# line, or for a failure its name, status, FAIL lines and a short tail. The
# return value is the child's status, so a caller can run every child and
# fail afterwards (`traced_child_run ... || rc=1`).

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
  printf 'FAIL: traced child %s (status %s)\n' "$name" "$rc"
  grep -a 'FAIL' "$out" | head -20
  printf -- '--- tail of %s ---\n' "$name"
  tail -15 "$out"
  return "$rc"
}
