# Design Canvas — Kiro installer agent format

Feature: Render the Kiro agent file that Kiro CLI 3.14.0 accepts and runs
Date: 2026-12-25
Status: Approved

## Problem

`install-kiro-hooks.sh` renders Claude's nested hook entries and absolute
`$CLAUDE_PROJECT_DIR` command paths into `.kiro/agents/<name>.json`. Kiro CLI
3.14.0 rejects that agent file. Even after a schema-only correction, Kiro does
not set `CLAUDE_PROJECT_DIR`, so those hook commands cannot start.

## Component architecture

The installer keeps the canonical template as the source of truth:

1. `lib-installer-translate.sh` maps Claude event names and tool matchers and
   combines the Write/Edit entries that name the same command.
2. A Kiro-specific jq projection flattens each hook into one array entry:
   `name`, `trigger`, optional `matcher`, `action`, and `timeout` in seconds.
   It removes `$CLAUDE_PROJECT_DIR` so Kiro runs `hooks/<name>.sh` from the
   project directory, which is Kiro's hook working directory.
3. The merge path replaces only `hooks`, `_managed_by`, and `_managed_note` in
   an existing agent. All other top-level keys, including `kiroUpgrade` and
   `permissions`, survive unchanged.

The list is ordered by trigger (`postToolUse`, `preToolUse`, `stop`) and named
`<trigger>-<index>` within each trigger. This matches the universal format
Kiro 3.14.0 writes, so loading the agent does not cause a first-run rewrite.

## First-install shape

A new agent carries:

- `tools: ["read", "write", "shell"]`
- `allowedTools: ["fs_read", "fs_write", "execute_bash"]`
- permission rules allowing `fs_read`, `fs_write`, `shell`, and `skill`
- `prompt: file://../../CLAUDE.md` only when the project has `CLAUDE.md`

The installer keeps its existing `name` and `description` fields. It warns when
`hooks/block-push-to-main.sh` is absent, because the rendered commands would
otherwise point at hook scripts the project has not installed.

## Data flow

```text
claude-settings.template.json
  -> event/matcher translation + same-command deduplication
  -> flat Kiro hook list, project-relative commands
  -> new agent defaults OR existing-agent merge
  -> .kiro/agents/<name>.json
```

## Failure modes and edge cases

- Write and Edit share `check-test-plan.sh`: one `write` entry remains.
- Stop entries have no `matcher` key.
- A second install must produce byte-identical JSON while still creating a
  backup on every run.
- An existing old-format agent is replaced in the same way as a new-format one.
- A project without `CLAUDE.md` must not get a dangling `prompt` file URI.
- The merge sanity check requires a non-empty hook list with a `preToolUse`
  entry, rather than reading the removed `.hooks.preToolUse` object.

## Verification

- Unit fixtures compare every rendered hook's trigger, matcher, full command,
  and timeout against the canonical template.
- Merge fixtures cover both old and new existing formats and key preservation.
- Kiro CLI 3.14.0 validates new agents with and without `CLAUDE.md`, plus
  agents updated from both existing formats.
