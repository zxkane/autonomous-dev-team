#!/usr/bin/env bash
# test-install-kiro-hooks.sh — Tests for the Kiro installer.
#
# Kiro CLI 3.14.0 uses a universal agent format: `.hooks` is a list of
# {name, trigger, matcher?, action, timeout} entries. Commands are relative
# to the project directory. The tests compare every rendered hook against
# the canonical Claude template so a dropped argument or a wrong timeout
# cannot hide behind a shape-only check.
#
# Run: bash tests/unit/test-install-kiro-hooks.sh
# Set INSTALLER_UNDER_TEST to test another copy (for example, main's script).

set -uo pipefail

PASS=0
FAIL=0
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
INSTALLER="${INSTALLER_UNDER_TEST:-$PROJECT_ROOT/skills/autonomous-common/scripts/install-kiro-hooks.sh}"
TEMPLATE="$PROJECT_ROOT/skills/autonomous-common/scripts/claude-settings.template.json"

RED='\033[0;31m'
GREEN='\033[0;32m'
NC='\033[0m'

TMPDIR=$(mktemp -d)
trap 'rm -rf "$TMPDIR"' EXIT

pass() { echo -e "  ${GREEN}PASS${NC}: $1"; PASS=$((PASS + 1)); }
fail() { echo -e "  ${RED}FAIL${NC}: $1"; FAIL=$((FAIL + 1)); }

# ---------------------------------------------------------------------------
echo "=== TC-KIRO-01: first-time install creates .kiro/agents/default.json ==="
# ---------------------------------------------------------------------------
mkdir -p "$TMPDIR/repo1/hooks"
git -C "$TMPDIR/repo1" init --quiet --initial-branch=main
echo '# Project guidance' > "$TMPDIR/repo1/CLAUDE.md"
echo '#!/bin/sh' > "$TMPDIR/repo1/hooks/block-push-to-main.sh"
(cd "$TMPDIR/repo1" && bash "$INSTALLER" --no-git-hook >/dev/null 2>&1)

target="$TMPDIR/repo1/.kiro/agents/default.json"
if [[ -f "$target" ]]; then
  pass "default.json created"
else
  fail "default.json NOT created"
fi

if jq -e '.name == "default" and (.tools | length > 0)' "$target" >/dev/null 2>&1; then
  pass "agent has name and tools"
else
  fail "agent missing name or tools"
fi

# ---------------------------------------------------------------------------
echo ""
echo "=== TC-KIRO-02: hooks is the universal list, not Claude nested objects ==="
# ---------------------------------------------------------------------------
if jq -e '.hooks | type == "array" and length == 16' "$target" >/dev/null 2>&1; then
  pass "hooks is a 16-entry list"
else
  fail "hooks is not a 16-entry list"
fi

if jq -e '
  .hooks | all(.[];
    has("name") and has("trigger") and has("action") and has("timeout")
    and (.action | type == "object" and .type == "command" and has("command"))
  )
' "$target" >/dev/null 2>&1; then
  pass "every entry has name, trigger, action, and timeout"
else
  fail "one or more entries are not universal hook entries"
fi

# ---------------------------------------------------------------------------
echo ""
echo "=== TC-KIRO-03: all 16 trigger/matcher/command/timeout tuples match the template ==="
# ---------------------------------------------------------------------------
# Build the expected tuples independently from the canonical template. The
# Write and Edit entries are identical, so sort -u models their required
# deduplication. The actual side is not deduplicated: a duplicate would show
# up in the diff.
jq -r '
  .hooks | to_entries[]
  | .key as $event
  | .value[]
  | (.matcher // "") as $matcher
  | .hooks[]
  | [
      ($event | {"PreToolUse":"preToolUse", "PostToolUse":"postToolUse", "Stop":"stop"}[.] // .),
      (if $matcher == "" then "<none>"
       else ($matcher | {"Bash":"execute_bash", "Write":"write", "Edit":"write"}[.] // .)
       end),
      (.command | sub("^\"\\$CLAUDE_PROJECT_DIR\"/"; "")),
      (.timeout | tostring)
    ]
  | @tsv
' "$TEMPLATE" | awk '!seen[$0]++' > "$TMPDIR/template-order.tsv"

# Kiro orders the universal list by trigger and keeps template order within
# each trigger.
{
  awk -F '\t' '$1 == "postToolUse"' "$TMPDIR/template-order.tsv"
  awk -F '\t' '$1 == "preToolUse"' "$TMPDIR/template-order.tsv"
  awk -F '\t' '$1 == "stop"' "$TMPDIR/template-order.tsv"
} > "$TMPDIR/expected-hooks.tsv"

jq -r '
  .hooks[]
  | [.trigger, (.matcher // "<none>"), .action.command, (.timeout | tostring)]
  | @tsv
' "$target" 2>/dev/null > "$TMPDIR/actual-hooks.tsv"

if [[ $(wc -l < "$TMPDIR/expected-hooks.tsv") -eq 16 ]]; then
  pass "the canonical template yields 16 hooks after Write/Edit deduplication"
else
  fail "the canonical template should yield 16 hooks"
fi

if diff -u "$TMPDIR/expected-hooks.tsv" "$TMPDIR/actual-hooks.tsv" > "$TMPDIR/hooks.diff"; then
  pass "all trigger, matcher, command-with-arguments, and timeout tuples match"
else
  fail "rendered hook tuples differ from the template"
  cat "$TMPDIR/hooks.diff"
fi

# ---------------------------------------------------------------------------
echo ""
echo "=== TC-KIRO-04: matchers and per-trigger names follow Kiro's universal format ==="
# ---------------------------------------------------------------------------
if jq -e '
  ([.hooks[] | select(.trigger == "preToolUse" and .matcher == "execute_bash")] | length == 9)
  and ([.hooks[] | select(.trigger == "preToolUse" and .matcher == "write") | .action.command]
       == ["hooks/check-test-plan.sh"])
  and all(.hooks[]; .matcher != "fs_write")
  and ([.hooks[] | select(.trigger == "stop" and has("matcher"))] | length == 0)
' "$target" >/dev/null 2>&1; then
  pass "execute_bash/write matchers are correct and stop has no matcher"
else
  fail "matcher translation or Write/Edit deduplication is wrong"
fi

{
  for i in 0 1 2 3; do echo "postToolUse-$i"; done
  for i in 0 1 2 3 4 5 6 7 8 9; do echo "preToolUse-$i"; done
  for i in 0 1; do echo "stop-$i"; done
} | LC_ALL=C sort > "$TMPDIR/expected-names.txt"
jq -r '.hooks[].name' "$target" 2>/dev/null | LC_ALL=C sort > "$TMPDIR/actual-names.txt"
if diff -u "$TMPDIR/expected-names.txt" "$TMPDIR/actual-names.txt" >/dev/null; then
  pass "names are unique per trigger and numbered in template order"
else
  fail "hook names do not match the universal format"
fi

# ---------------------------------------------------------------------------
echo ""
echo "=== TC-KIRO-04b: timeouts stay in seconds and never use timeout_ms ==="
# ---------------------------------------------------------------------------
if jq -e '
  all(.hooks[]; (.timeout | type) == "number" and (has("timeout_ms") | not))
  and ([.hooks[].timeout] | index(15) != null and index(30) != null and all(.[]; . < 1000))
' "$target" >/dev/null 2>&1; then
  pass "timeout is seconds, including 15s shellcheck and 30s post-push"
else
  fail "timeout fields are missing or use the old millisecond unit"
fi

# ---------------------------------------------------------------------------
echo ""
echo "=== TC-KIRO-05: --agent <name> overrides default agent name ==="
# ---------------------------------------------------------------------------
mkdir -p "$TMPDIR/repo2"
git -C "$TMPDIR/repo2" init --quiet --initial-branch=main
(cd "$TMPDIR/repo2" && bash "$INSTALLER" --no-git-hook --agent autonomous-dev >/dev/null 2>&1)

target2="$TMPDIR/repo2/.kiro/agents/autonomous-dev.json"
if [[ -f "$target2" ]]; then
  pass "--agent autonomous-dev created the right file"
else
  fail "--agent autonomous-dev did NOT create the expected file"
fi

rc=0
(cd "$TMPDIR/repo2" && bash "$INSTALLER" --no-git-hook --agent "bad/name" >/dev/null 2>&1) || rc=$?
if [[ "$rc" -eq 2 ]]; then
  pass "--agent with slash exits 2"
else
  fail "--agent with slash should reject (rc=$rc)"
fi

# ---------------------------------------------------------------------------
echo ""
echo "=== TC-KIRO-06: new agents carry Kiro's tools, permissions, and prompt ==="
# ---------------------------------------------------------------------------
if jq -e '
  .tools == ["read", "write", "shell"]
  and .allowedTools == ["fs_read", "fs_write", "execute_bash"]
  and .prompt == "file://../../CLAUDE.md"
  and ([.permissions.rules[] | select(.effect == "allow") | .capability] | sort)
      == (["fs_read", "fs_write", "shell", "skill"] | sort)
' "$target" >/dev/null 2>&1; then
  pass "tools, allowedTools, permissions, and prompt match Kiro 3.14.0"
else
  fail "new-agent Kiro fields are incomplete or wrong"
fi

# ---------------------------------------------------------------------------
echo ""
echo "=== TC-KIRO-07: no CLAUDE.md means no prompt key ==="
# ---------------------------------------------------------------------------
mkdir -p "$TMPDIR/repo-no-prompt"
git -C "$TMPDIR/repo-no-prompt" init --quiet --initial-branch=main
(cd "$TMPDIR/repo-no-prompt" && bash "$INSTALLER" --no-git-hook >/dev/null 2>&1)
no_prompt="$TMPDIR/repo-no-prompt/.kiro/agents/default.json"
if jq -e 'has("prompt") | not' "$no_prompt" >/dev/null 2>&1; then
  pass "prompt is omitted when CLAUDE.md is absent"
else
  fail "prompt must not point at a missing CLAUDE.md"
fi

# ---------------------------------------------------------------------------
echo ""
echo "=== TC-KIRO-08: old nested agents keep every non-managed key ==="
# ---------------------------------------------------------------------------
mkdir -p "$TMPDIR/repo-old/.kiro/agents"
git -C "$TMPDIR/repo-old" init --quiet --initial-branch=main
cat > "$TMPDIR/repo-old/.kiro/agents/default.json" <<'JSON'
{
  "_managed_by": "old-owner",
  "_managed_note": "old note",
  "name": "legacy",
  "description": "keep me",
  "prompt": "file://../../CLAUDE.md",
  "tools": ["read", "write", "shell"],
  "allowedTools": ["fs_read", "fs_write", "execute_bash"],
  "resources": ["file://../../AGENTS.md"],
  "hooks": {"preToolUse": [{"matcher": "Bash", "hooks": []}]},
  "permissions": {"rules": [{"capability": "fs_read", "effect": "allow"}]},
  "kiroUpgrade": {"revision": 5, "fingerprint": "sha256:keep"},
  "custom": {"nested": true}
}
JSON
jq -S 'del(._managed_by, ._managed_note, .hooks)' \
  "$TMPDIR/repo-old/.kiro/agents/default.json" > "$TMPDIR/old-before-keys.json"
(cd "$TMPDIR/repo-old" && bash "$INSTALLER" --no-git-hook >/dev/null 2>&1)
old_target="$TMPDIR/repo-old/.kiro/agents/default.json"
jq -S 'del(._managed_by, ._managed_note, .hooks)' "$old_target" > "$TMPDIR/old-after-keys.json"
if diff -u "$TMPDIR/old-before-keys.json" "$TMPDIR/old-after-keys.json" >/dev/null \
   && jq -e '.hooks | type == "array" and length == 16' "$old_target" >/dev/null \
   && jq -e '._managed_by == "autonomous-common" and (._managed_note | length > 0)' "$old_target" >/dev/null; then
  pass "old format gets 16 hooks and keeps all non-managed keys"
else
  fail "old-format merge lost a key or did not refresh managed hooks"
fi

# ---------------------------------------------------------------------------
echo ""
echo "=== TC-KIRO-09: new-format agents keep permissions and kiroUpgrade ==="
# ---------------------------------------------------------------------------
mkdir -p "$TMPDIR/repo-new/.kiro/agents"
git -C "$TMPDIR/repo-new" init --quiet --initial-branch=main
cat > "$TMPDIR/repo-new/.kiro/agents/default.json" <<'JSON'
{
  "_managed_by": "old-owner",
  "_managed_note": "old note",
  "name": "universal",
  "prompt": "file://../../CLAUDE.md",
  "tools": ["read", "write", "shell"],
  "allowedTools": ["fs_read", "fs_write", "execute_bash"],
  "resources": ["file://../../AGENTS.md", "skill://../../skills/*/SKILL.md"],
  "hooks": [
    {
      "name": "stop-0",
      "trigger": "stop",
      "action": {"type": "command", "command": "hooks/old-stop.sh"},
      "timeout": 1
    }
  ],
  "permissions": {"rules": [{"capability": "fs_read", "effect": "allow"}]},
  "kiroUpgrade": {
    "revision": 5,
    "fingerprint": "sha256:keep-fingerprint",
    "source": "sha256:keep-source"
  },
  "custom": ["keep", "this"]
}
JSON
jq -S 'del(._managed_by, ._managed_note, .hooks)' \
  "$TMPDIR/repo-new/.kiro/agents/default.json" > "$TMPDIR/new-before-keys.json"
(cd "$TMPDIR/repo-new" && bash "$INSTALLER" --no-git-hook >/dev/null 2>&1)
new_target="$TMPDIR/repo-new/.kiro/agents/default.json"
jq -S 'del(._managed_by, ._managed_note, .hooks)' "$new_target" > "$TMPDIR/new-after-keys.json"
if diff -u "$TMPDIR/new-before-keys.json" "$TMPDIR/new-after-keys.json" >/dev/null \
   && jq -e '.hooks | type == "array" and length == 16' "$new_target" >/dev/null \
   && jq -e '.kiroUpgrade.fingerprint == "sha256:keep-fingerprint"' "$new_target" >/dev/null; then
  pass "new format gets 16 hooks and keeps kiroUpgrade, permissions, and custom keys"
else
  fail "new-format merge lost a key"
fi

# ---------------------------------------------------------------------------
echo ""
echo "=== TC-KIRO-10: a second run is byte-identical and still writes a backup ==="
# ---------------------------------------------------------------------------
cp "$target" "$TMPDIR/repo1-created.json"
(cd "$TMPDIR/repo1" && bash "$INSTALLER" --no-git-hook >/dev/null 2>&1)
cp "$target" "$TMPDIR/repo1-first-update.json"
first_backups=$(find "$TMPDIR/repo1/.kiro/agents" -maxdepth 1 -name 'default.json.bak.*' | wc -l)
(cd "$TMPDIR/repo1" && bash "$INSTALLER" --no-git-hook >/dev/null 2>&1)
second_backups=$(find "$TMPDIR/repo1/.kiro/agents" -maxdepth 1 -name 'default.json.bak.*' | wc -l)
if cmp -s "$TMPDIR/repo1-created.json" "$TMPDIR/repo1-first-update.json" \
   && cmp -s "$TMPDIR/repo1-created.json" "$target"; then
  pass "re-runs leave default.json byte-identical to the first install"
else
  fail "a re-run changed default.json"
fi
if [[ "$first_backups" -eq 1 && "$second_backups" -eq 2 ]]; then
  pass "each run writes its own backup"
else
  fail "expected one backup after each run (first=$first_backups second=$second_backups)"
fi

# ---------------------------------------------------------------------------
echo ""
echo "=== TC-KIRO-11: missing project hook scripts produce a warning ==="
# ---------------------------------------------------------------------------
mkdir -p "$TMPDIR/repo-no-hooks"
git -C "$TMPDIR/repo-no-hooks" init --quiet --initial-branch=main
rc=0
warn=$(cd "$TMPDIR/repo-no-hooks" && bash "$INSTALLER" --no-git-hook 2>&1 >/dev/null) || rc=$?
if [[ "$rc" -eq 0 ]] && grep -q "project's hook scripts are missing" <<<"$warn"; then
  pass "missing hooks/block-push-to-main.sh warns and still installs"
else
  fail "missing project hook scripts did not produce the required warning"
fi

mkdir -p "$TMPDIR/repo-with-hooks/hooks"
git -C "$TMPDIR/repo-with-hooks" init --quiet --initial-branch=main
echo '#!/bin/sh' > "$TMPDIR/repo-with-hooks/hooks/block-push-to-main.sh"
warn=$(cd "$TMPDIR/repo-with-hooks" && bash "$INSTALLER" --no-git-hook 2>&1 >/dev/null)
if grep -q "project's hook scripts are missing" <<<"$warn"; then
  fail "warning fired although hooks/block-push-to-main.sh exists"
else
  pass "no missing-hooks warning when the project hook is present"
fi

# ---------------------------------------------------------------------------
echo ""
echo "=== TC-KIRO-12: a non-canonical template command fails instead of dropping a hook ==="
# ---------------------------------------------------------------------------
cp -R "$(dirname "$INSTALLER")" "$TMPDIR/scripts-copy"
jq '.hooks.PreToolUse[0].hooks[0].command = "hooks/block-push-to-main.sh"' \
  "$TMPDIR/scripts-copy/claude-settings.template.json" > "$TMPDIR/template.json"
mv "$TMPDIR/template.json" "$TMPDIR/scripts-copy/claude-settings.template.json"
mkdir -p "$TMPDIR/repo-bad-template"
git -C "$TMPDIR/repo-bad-template" init --quiet --initial-branch=main
rc=0
(cd "$TMPDIR/repo-bad-template" \
  && bash "$TMPDIR/scripts-copy/install-kiro-hooks.sh" --no-git-hook >/dev/null 2>&1) || rc=$?
if [[ "$rc" -ne 0 && ! -f "$TMPDIR/repo-bad-template/.kiro/agents/default.json" ]]; then
  pass "non-canonical command exits non-zero and writes no agent file"
else
  fail "non-canonical command was accepted (rc=$rc)"
fi

# ---------------------------------------------------------------------------
echo ""
echo "=== Summary ==="
echo "  PASS: $PASS"
echo "  FAIL: $FAIL"
[[ $FAIL -eq 0 ]] || exit 1
