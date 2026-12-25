#!/bin/bash
# Real containment is conditional on an existing user manager; never alter
# linger or pretend that unavailable kernel coverage passed.
set -uo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)

# Keep pipeline state below this test's own temp dir, also when run directly
# (#609). The wrapped e2e keeps its normal XDG_RUNTIME_DIR default so its
# real-user-manager scope cases behave exactly as they do under the runner.
_TSTATE_DIR="$(mktemp -d)"
trap 'rm -rf "$_TSTATE_DIR"' EXIT
# shellcheck source=lib-state-isolation.sh
source "$ROOT/tests/unit/lib-state-isolation.sh" "$_TSTATE_DIR"

out=$(bash "$ROOT/tests/e2e/run-agent-wrapper-scope-e2e.sh")
rc=$?
printf '%s\n' "$out"
if [[ "$rc" == 77 ]]; then
  echo 'SKIP: real scope containment unavailable on this host'
  exit 0
fi
[[ "$rc" == 0 ]] && grep -q 'WRAPPER-SCOPE-E2E-SUMMARY pass=9 fail=0' <<< "$out"
