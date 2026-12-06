#!/usr/bin/env bash
# Stop backstop: assess an explicitly activated session; no forced distillation.
set -euo pipefail
# Without readlink -f (macOS before 12.3) skip the check rather than resolve
# to "." and source ./lib.sh from the session's working directory (#577).
knowledge_src="$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null)" || exit 0
[[ "$knowledge_src" == /* ]] || exit 0
KNOWLEDGE_HOOK_DIR="$(dirname "$knowledge_src")"
# shellcheck source=lib.sh
source "$KNOWLEDGE_HOOK_DIR/lib.sh"
input="$(read_hook_stdin)"
[[ -n "$input" ]] || input='{}'
# Clients can omit cwd; retain the active current worktree on absent/unparseable metadata.
knowledge_cwd="$(jq -r '.cwd // empty' <<<"$input" 2>/dev/null || true)"
knowledge_cwd="${knowledge_cwd:-$PWD}"
if ! git -C "$knowledge_cwd" rev-parse --show-toplevel >/dev/null 2>&1; then
  exit 0
fi
exec bash "$KNOWLEDGE_HOOK_DIR/../scripts/session-knowledge.sh" --repo "$knowledge_cwd" check
