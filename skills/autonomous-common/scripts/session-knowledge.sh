#!/usr/bin/env bash
# Shared agent/hook entry point; Python uses only the standard library.
set -euo pipefail
# Refuse to run without an absolute path to this script: a failed readlink -f
# (macOS before 12.3) would otherwise run ./session-knowledge.py from $PWD.
knowledge_src="$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null)" || knowledge_src=""
if [[ "$knowledge_src" != /* ]]; then
  echo "session-knowledge.sh: cannot resolve its own path (needs readlink -f)" >&2
  exit 1
fi
KNOWLEDGE_SCRIPT_DIR="$(dirname "$knowledge_src")"
exec python3 "$KNOWLEDGE_SCRIPT_DIR/session-knowledge.py" "$@"
