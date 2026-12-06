# Design: Claude hook commands fall back to user-scope hooks (#577)

## Problem

The `autonomous-dev` / `autonomous-review` skill frontmatter and the Claude
settings that `install-claude-hooks.sh` generates run every hook as
`"$CLAUDE_PROJECT_DIR"/hooks/<name>`. When a skill is activated in a directory
with no `hooks/` (a non-git workspace, or a consumer repository whose
`hooks` symlink is dangling), `/bin/sh` reports `not found` and exits 127 on
every matching tool call (PreToolUse/PostToolUse on Bash, Write, Edit) and on
every Stop. The checks themselves never run.

## Resolution order

Each command resolves its hook at run time:

1. `$CLAUDE_PROJECT_DIR/hooks/<name>` — the repository's hook, when the file
   exists (a dangling symlink counts as missing).
2. `$HOME/.agents/skills/autonomous-common/hooks/<name>` — the user-scope
   install, only when `HOME` is absolute.
3. Neither — exit 0 with no output.

The selected hook is started with `exec`, so stdin (the hook JSON), the
original arguments and the exit status reach Claude Code unchanged. A repo
hook file that exists is always the one selected; if it is not executable the
command fails (126, a non-blocking error) instead of falling through, so the
fallback never bypasses it.

## Command shape

```sh
h="$CLAUDE_PROJECT_DIR/hooks/<name>"; [ -f "$h" ] || case "$HOME" in /*) h="$HOME/.agents/skills/autonomous-common/hooks/<name>" ;; esac; [ ! -f "$h" ] || exec "$h" <args>
```

POSIX `sh` only (Claude Code runs hook commands through `/bin/sh`). No
separate resolver script: a resolver would itself need to be found, which is
the same problem.

## Where the shape is produced

- `claude-settings.template.json` stays the canonical intent
  (`"$CLAUDE_PROJECT_DIR"/hooks/<name> <args>`). Other installers (Codex,
  Kiro, Gemini, …) translate that form and are unchanged.
- `lib-installer.sh` gains `CLAUDE_HOOK_FALLBACK_JQ`, a jq rewrite of every
  canonical command into the fallback shape, and `render_claude_hook_fallbacks
  <template>`, which prints the rendering. Arguments must be literal words
  (`[A-Za-z0-9._-]+`); any other command is an error, so a template edit cannot
  ship an unresolved command or a shell suffix.
- `install-claude-hooks.sh` passes the program to `merge_hooks_settings` as a
  new optional transform. The first-time write and the merge both require
  exactly one JSON object that passes the caller's check; otherwise the target
  is left untouched. A first-time file is created by the same `cp` of the
  template as before and rewritten in place with the rendering.
- The two SKILL.md frontmatters, and this repository's own
  `.claude/settings.json`, carry the rendered commands literally (YAML
  single-quoted in the frontmatter). A unit test pins the expected hook list
  and checks each command is exactly the rendering of its canonical form.

## Out of scope

- Other agents' installers and Claude Code's settings merge semantics.
- Other user-scope locations (`~/.claude/skills/…`): only the documented
  `~/.agents/skills` layout is searched.
- An unset `CLAUDE_PROJECT_DIR` behaves as today for step 1 (`/hooks/<name>`).
- Portable path resolution for `check-session-knowledge.sh` /
  `session-knowledge.sh` (they need `readlink -f`, missing on macOS before
  12.3). Since the fallback runs them in arbitrary directories, they now stop
  instead of resolving to `.` and loading files from the working directory.
