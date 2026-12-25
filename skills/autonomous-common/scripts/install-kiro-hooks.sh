#!/usr/bin/env bash
# install-kiro-hooks.sh — bootstrap project-scoped Kiro CLI / Amazon Q
# Developer CLI hooks from the canonical template.
#
# Kiro CLI uses agent definitions at `.kiro/agents/<name>.json`. Each
# agent has a top-level shape with `name`, `prompt`, `tools`, `hooks`,
# etc. We merge into the agent's `hooks` field, preserving everything
# else.
#
# Kiro CLI 3.14.0 uses a universal hook list:
#   {name, trigger, matcher?, action: {type: "command", command}, timeout}
# The list is grouped by trigger and names are `<trigger>-<index>`. Stop
# entries omit `matcher`; timeout stays in seconds.
#
# Schema reference: kiro.dev/docs/cli/hooks
#
# Translation from Claude:
#   Event names:  PreToolUse → preToolUse, PostToolUse → postToolUse,
#                 Stop → stop, UserPromptSubmit → userPromptSubmit (camelCase).
#   Tool matchers: Bash → execute_bash, Write/Edit → write (Kiro's unified
#                 write matcher; the shared Write/Edit command runs once).
#   Timeout unit: seconds in `timeout` (Claude uses the same unit).
#
# Kiro starts hook commands in the project directory and does not set
# CLAUDE_PROJECT_DIR. Commands are therefore rendered as `hooks/<name>.sh`
# with their original arguments, not as `$CLAUDE_PROJECT_DIR/hooks/<name>.sh`.
#
# Default agent: `default`. Override with --agent <name>.
#
# Usage:
#   bash skills/autonomous-common/scripts/install-kiro-hooks.sh
#   bash skills/autonomous-common/scripts/install-kiro-hooks.sh --agent autonomous-dev
#
# Idempotent. --no-git-hook to skip the per-worktree git pre-push (#65).

set -euo pipefail

INSTALL_GIT_HOOK=1
AGENT_NAME="default"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-git-hook) INSTALL_GIT_HOOK=0; shift ;;
    --agent)
      [[ $# -ge 2 ]] || { echo "ERROR: --agent requires a value" >&2; exit 2; }
      AGENT_NAME="$2"; shift 2 ;;
    -h|--help)
      sed -n '2,/^$/p' "$0" | sed 's/^# \?//'
      exit 0
      ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

if ! [[ "$AGENT_NAME" =~ ^[a-zA-Z0-9_-]+$ ]]; then
  echo "ERROR: --agent name must be alphanumeric, dash, or underscore: '$AGENT_NAME'" >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"

# shellcheck source=lib-installer.sh
source "$SCRIPT_DIR/lib-installer.sh"
# shellcheck source=lib-installer-translate.sh
source "$SCRIPT_DIR/lib-installer-translate.sh"

require_jq

TEMPLATE="$SCRIPT_DIR/claude-settings.template.json"
if [[ ! -f "$TEMPLATE" ]]; then
  echo "ERROR: canonical template not found at: $TEMPLATE" >&2
  exit 1
fi

target_root="$(project_root)"
target="$target_root/.kiro/agents/${AGENT_NAME}.json"

# Translate Claude names and combine the Write/Edit entries that name the same
# command. Kiro's universal format keeps the canonical seconds, unlike the
# old `timeout_ms` format.
AGENT_EVENT_MAP="PreToolUse:preToolUse PostToolUse:postToolUse Stop:stop UserPromptSubmit:userPromptSubmit"
AGENT_TOOL_MAP="Bash:execute_bash Write:write Edit:write"
export AGENT_EVENT_MAP AGENT_TOOL_MAP

translated_hooks=$(translate_template_hooks "$TEMPLATE")

# Flatten the translated event object into Kiro's universal list. Kiro starts
# hooks in the project directory, so the command path is project-relative; a
# command in any other form is an error rather than a silently dropped hook.
# `group_by(.trigger)` gives Kiro's canonical trigger order; names are assigned
# within each trigger in template order. translate_template_hooks has already
# merged the Write/Edit entries that name the same command.
kiro_hooks=$(jq '
  def kiro_command:
    (capture("^\"\\$CLAUDE_PROJECT_DIR\"/(?<path>hooks/[^\"]+)$")
      // error("non-canonical hook command: \(.)"))
    | .path;

  [to_entries[]
    | .key as $trigger
    | .value[]
    | (.matcher // null) as $matcher
    | .hooks[]
    | {
        trigger: $trigger,
        matcher: $matcher,
        action: {type: (.type // "command"), command: (.command | kiro_command)},
        timeout: .timeout
      }
  ]
  | group_by(.trigger)
  | map(
      to_entries
      | map(
          .key as $index
          | .value
          | {name: "\(.trigger)-\($index)", trigger: .trigger}
            + (if .matcher == null then {} else {matcher: .matcher} end)
            + {action: .action, timeout: .timeout}
        )
    )
  | add
' <<<"$translated_hooks")

managed_meta=$(jq '{_managed_by, _managed_note}' "$TEMPLATE")

# Kiro agent files have many top-level keys (name, prompt, tools, ...) that
# the operator owns. We merge ONLY the hooks field + management annotations.
# A new file gets the tool/permission fields Kiro 3.14.0 needs to load and run
# it without rewriting it on the first run. The prompt is added only when its
# target exists; Kiro rejects a file URI that points at a missing CLAUDE.md.
mkdir -p "$(dirname "$target")"

if [[ ! -f "$target" ]]; then
  if [[ -f "$target_root/CLAUDE.md" ]]; then
    with_prompt=true
  else
    with_prompt=false
  fi
  jq -n --argjson meta "$managed_meta" --argjson hooks "$kiro_hooks" \
    --arg name "$AGENT_NAME" --argjson with_prompt "$with_prompt" \
    '$meta + {
       name: $name,
       description: "autonomous-dev workflow agent"
     }
     + (if $with_prompt then {prompt: "file://../../CLAUDE.md"} else {} end)
     + {
       tools: ["read", "write", "shell"],
       allowedTools: ["fs_read", "fs_write", "execute_bash"],
       hooks: $hooks,
       permissions: {
         rules: [
           {capability: "fs_read", effect: "allow"},
           {capability: "fs_write", effect: "allow"},
           {capability: "shell", effect: "allow"},
           {capability: "skill", effect: "allow"}
         ]
       }
     }' > "$target"
  echo "Created: $target (Kiro universal agent format)" >&2
else
  backup="$(backup_path "$target")"
  cp "$target" "$backup"

  tmp=$(mktemp)
  # shellcheck disable=SC2064  # we want $tmp expanded NOW, not at trap fire
  trap "rm -f '$tmp'" EXIT
  jq --argjson meta "$managed_meta" --argjson hooks "$kiro_hooks" \
    '. + $meta + {hooks: $hooks}' "$target" > "$tmp"

  # Verify before commit. The universal format stores hooks in a list.
  if ! jq -e '
       (.hooks | type == "array" and length > 0)
       and (.hooks | any(.[]; .trigger == "preToolUse"))
       and (._managed_by == "autonomous-common")
     ' "$tmp" >/dev/null; then
    mv "$backup" "$target"
    echo "ERROR: merge produced an unexpected result; restored backup" >&2
    exit 1
  fi

  mv "$tmp" "$target"
  trap - EXIT
  echo "Updated: $target (backup at $backup)" >&2
fi

# Kiro runs `hooks/<name>.sh` from the project directory. Warn when the
# project has not installed its hook scripts, otherwise every hook would fail
# with "not found".
if [[ ! -f "$target_root/hooks/block-push-to-main.sh" ]]; then
  echo "WARN: the project's hook scripts are missing: $target_root/hooks/block-push-to-main.sh not found" >&2
  echo "      Install the project hooks with install-project-hooks.sh or restore the hooks/ symlink." >&2
fi

if (( INSTALL_GIT_HOOK == 1 )); then
  install_per_worktree_pre_push
fi

ensure_dispatcher_scripts_executable

echo "Done. Project-scoped Kiro hooks installed at $target." >&2
