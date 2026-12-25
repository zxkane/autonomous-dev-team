#!/bin/bash
# Keep issue #507's hermetic E2E on the unit auto-discovery path.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

# Keep pipeline state below this test's own temp dir, also when run directly
# (#609).
_TSTATE_DIR="$(mktemp -d)"
trap 'rm -rf "$_TSTATE_DIR"' EXIT
# shellcheck source=lib-state-isolation.sh
source "$SCRIPT_DIR/lib-state-isolation.sh" "$_TSTATE_DIR"

OUT="$(bash "$PROJECT_ROOT/tests/e2e/run-turn-limit-control-e2e.sh")"
printf '%s\n' "$OUT"
grep -q 'TURN-LIMIT-E2E-SUMMARY pass=' <<<"$OUT"
grep -q 'fail=0' <<<"$OUT"
