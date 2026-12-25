# Cross-Agent Hook Support

Reference for installing the autonomous-dev-team workflow hooks across coding agents that support hook-style enforcement (a shell command runs before/after a tool call, with the option to block).

## Canonical hook intent (agent-agnostic)

The hooks themselves live in `skills/autonomous-common/hooks/` and are
agent-portable: they read JSON from stdin and exit `0` to allow or `2` to
block. Installers render agent-specific command paths; shared scripts resolve
the repository from the hook payload or git when an agent does not provide
`$CLAUDE_PROJECT_DIR`.

What differs between agents is **how to declare which script runs when** — i.e. the per-agent config file path, schema, event names, and tool-name matchers.

## Per-agent matrix

| CLI | Config path | Schema flavor | Tool-name matchers | Block exit | Installer |
|---|---|---|---|---|---|
| **Claude Code** | `.claude/settings.json` | Reference (JSON, `PreToolUse`, …) | `Bash`, `Write`, `Edit` | `2` | `install-claude-hooks.sh` (PR-5) |
| **Qoder** | `.qoder/settings.json` | Identical to Claude Code | `Bash`, `Write`, `Edit` | `2` | `install-qoder-hooks.sh` (PR-11a) |
| **Antigravity** | `.antigravity/hooks.json` | Identical to Claude Code (undocumented) | `Bash` | `2` | `install-antigravity-hooks.sh` (PR-11a) |
| **Cursor** | `.cursor/hooks.json` | Claude-style, camelCase events, `version: 1` envelope | `Shell` (or pipe regex on cmd) | `2` | `install-cursor-hooks.sh` (PR-11b) |
| **Kiro CLI / Amazon Q** | `.kiro/agents/<name>.json` | Agent definition; `hooks` is a list of `{name, trigger, matcher?, action, timeout}` entries, timeout in seconds. Tested with Kiro CLI 3.14.0 | `execute_bash`, `write` (Write+Edit unified) | `2` | `install-kiro-hooks.sh` (PR-11b) |
| **Gemini CLI** ⚠️ retired | `.gemini/settings.json` | `BeforeTool`/`AfterTool` events; provides `$CLAUDE_PROJECT_DIR` env compat alias | `run_shell_command`, `write_file`, `replace` | `2` | `install-gemini-hooks.sh` (PR-11b) — kept for historical installs; Gemini CLI has been discontinued upstream, use Antigravity CLI (`agy`) instead |
| **Codex CLI** | `.codex/hooks.json` + `[features] hooks = true` in `config.toml` | Official Claude-compatible event schema | `Bash`, `apply_patch` (`Write`/`Edit` aliases are also supported) | `2` | `install-codex-hooks.sh` |
| **Windsurf** | `.windsurf/hooks.json` | snake_case events that fold matcher info; **no matcher field** on entries | event encodes the kind: `pre_run_command` (Bash) / `pre_write_code` (Write+Edit merged) / etc. | `2` | `install-windsurf-hooks.sh` (PR-11c) |
| **Kimi CLI** | `~/.kimi/config.toml` (or `.kimi/config.toml` with `--project`) | TOML, `[[hooks]]` array of tables | exact / regex (`RunShell`, `WriteFile`, `StrReplaceFile`) | `2` | `install-kimi-hooks.sh` (PR-11c) |

## Per-agent installation

After `npx skills add zxkane/autonomous-dev-team`, run **one** of these from the project root:

```bash
# Claude Code
bash .claude/skills/autonomous-common/scripts/install-claude-hooks.sh

# Qoder
bash .claude/skills/autonomous-common/scripts/install-qoder-hooks.sh

# Antigravity (undocumented contract — see caveat below)
bash .claude/skills/autonomous-common/scripts/install-antigravity-hooks.sh

# Cursor
bash .claude/skills/autonomous-common/scripts/install-cursor-hooks.sh

# Kiro CLI / Amazon Q (default agent name is "default"; override with --agent <name>)
bash .claude/skills/autonomous-common/scripts/install-kiro-hooks.sh

# Gemini CLI (retired upstream — see the matrix note above; use Antigravity instead)
bash .claude/skills/autonomous-common/scripts/install-gemini-hooks.sh

# Codex CLI (also writes canonical [features] hooks = true)
# Requires Python 3.11+ for standard-library tomllib validation.
bash .claude/skills/autonomous-common/scripts/install-codex-hooks.sh

# Windsurf (folds Bash/Write/Edit matchers into pre_run_command / pre_write_code events)
bash .claude/skills/autonomous-common/scripts/install-windsurf-hooks.sh

# Kimi CLI (default: ~/.kimi/config.toml; --project for .kimi/config.toml)
bash .claude/skills/autonomous-common/scripts/install-kimi-hooks.sh
```

Each installer is idempotent and preserves any other top-level keys you have in the agent's config file. They also install a per-worktree git pre-push hook (closes #65); pass `--no-git-hook` to skip.

## Caveats

- **Antigravity**: Google has not documented hook support. Community evidence shows the Claude Code schema works in practice, but it could change without notice. Treat as best-effort.
- **Kiro CLI**: `install-kiro-hooks.sh` writes the universal format that Kiro
  CLI 3.14.0 loads on both the V2 and V3 engines (tested with 3.14.0).
  `hooks` is a list; each entry has a `name`, a `trigger`, a `matcher`
  (omitted for `stop`), an `action: {type: "command", command}` and a
  `timeout` in seconds. Kiro does not set `$CLAUDE_PROJECT_DIR` and starts
  hooks in the project directory, so commands are `hooks/<name>.sh` plus
  their arguments; the installer warns when `hooks/block-push-to-main.sh` is
  missing. A new agent gets the `tools`, `allowedTools` and `permissions`
  fields Kiro 3.14.0 writes, so Kiro does not rewrite it on the first run,
  and gets `prompt` only when the project has a `CLAUDE.md`. On an existing
  agent the installer replaces only `hooks`, `_managed_by` and
  `_managed_note`; other keys such as `permissions` and `kiroUpgrade` stay.
  Older agent files in the nested or `timeout_ms` format are rewritten by a
  V3 session, which saves the original as `<name>.json.bak`; if your
  repository tracks the agent file, commit the rewritten version (not the
  `.bak` file) after checking that its `hooks` list is not empty.
- **Codex CLI**: hooks are stable and enabled by default in current releases;
  the installer records canonical `[features] hooks = true`.
  `codex_hooks` remains a deprecated alias and is migrated only when doing so
  cannot override an explicit disable. The installer requires Python 3.11+
  (`tomllib`) and refuses noncanonical TOML forms when migration would require
  unsafe textual rewriting. Project hook layers and each changed hook
  definition must be trusted with `/hooks`. Vetted unattended automation can
  pass `--dangerously-bypass-hook-trust`. See the official
  [Codex hooks documentation](https://developers.openai.com/codex/hooks/).
  **`.codex/hooks.json` schema is strict**: Codex's parser only accepts
  top-level `description` and `hooks` — any other top-level key (e.g. the
  `_managed_by`/`_managed_note` markers other installers extract from the
  canonical template) makes it reject the file wholesale and silently
  disables every project hook for the session (#501). `render_codex_hooks`
  therefore deletes those two keys and puts the provenance note in the
  legal `description` field instead; a render-time validation refuses to
  emit any other top-level key. See
  `tests/unit/test-install-codex-hooks.sh` (TC-CDCR-002A/B/C).
- **Windsurf**: no per-tool matcher field — `pre_run_command` fires for every shell command, `pre_write_code` for every file write/edit. Hooks must self-filter inside the script (e.g., `block-push-to-main.sh` already inspects the command). The installer folds Claude's `(event, matcher)` pairs into Windsurf's tool-specific events.
- **Kimi CLI**: TOML config, beta feature upstream. Tool names differ (`WriteFile`/`StrReplaceFile`/`RunShell` rather than Claude's `Write`/`Edit`/`Bash`). Default install target is user-level (`~/.kimi/config.toml`); `--project` writes `.kimi/config.toml` (experimental — Kimi may only read user-level).

## Hook-script portability

Scripts under `skills/autonomous-common/hooks/` use the canonical contract:

```
stdin: {"hook_event_name": "...", "tool_name": "...", "tool_input": {...}, "cwd": "...", ...}
exit 0: allow (stdout added to agent context)
exit 2: block (stderr fed back to LLM as the reason)
root:  use the agent-specific rendered command or git worktree root
```

For edit-sensitive hooks, Claude `Write`/`Edit` provides
`tool_input.file_path`. Codex provides `tool_name: "apply_patch"` and the
structured patch in `tool_input.command`; `parse_edit_file_operations`
normalizes both forms into `operation<TAB>path` records.
`parse_edit_file_paths` remains the path-only compatibility projection.

## Adding a new agent

If you want to support an agent not yet in the matrix:

1. Verify the agent supports hooks at all (check official docs).
2. Document the schema in this file's matrix.
3. Add an `install-<agent>-hooks.sh` under `skills/autonomous-common/scripts/`. Use `lib-installer.sh` helpers (`require_jq`, `merge_hooks_settings`, `write_hooks_only_settings`, `install_per_worktree_pre_push`).
4. Update `skills/autonomous-common/SKILL.md` Setup section.
5. Add a unit test under `tests/unit/`.

The canonical template at `skills/autonomous-common/scripts/claude-settings.template.json` is the single source of truth — your installer translates it to the agent's flavor at install time.
