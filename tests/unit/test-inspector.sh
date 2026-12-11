#!/bin/bash
# Unit tests for the project inspector package (skills/autonomous-dispatcher/scripts/inspector).
# Hermetic: stdlib unittest only, no network, no real gh/aws/cc/osv-scanner.
set -uo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/../.." && pwd)"
PYTHONPATH="$REPO/skills/autonomous-dispatcher/scripts" exec timeout --kill-after=5 600 python3 -B -m unittest discover -s "$SCRIPT_DIR/inspector" -t "$SCRIPT_DIR/inspector" -v
