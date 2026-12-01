# Workflow Enforcement Hooks

These hooks enforce the autonomous-dev TDD workflow across supported coding
agents. They ensure that every code change follows the mandatory steps: design
canvas, git worktree isolation, test-first development, code review, PR
review, CI verification, and E2E testing.

## Claude Code Setup

Claude Code hooks are already configured in `.claude/settings.json`. No additional setup is needed — the hooks run automatically when Claude Code executes tool calls.

### Required Plugins

The following plugins must be enabled (configured via `enabledPlugins` in `.claude/settings.json`):

- `code-simplifier@claude-plugins-official` — Reviews code for simplification opportunities before commit
- `pr-review-toolkit@claude-plugins-official` — Performs PR-level review before push

### Hook Configuration

The `.claude/settings.json` file defines three hook lifecycle events:

- **PreToolUse** — Runs before a tool executes. Used to block or warn about disallowed actions.
- **PostToolUse** — Runs after a tool executes. Used to clear state and show reminders.
- **Stop** — Runs when the agent attempts to finish. Used to verify all workflow steps are complete.

Each hook entry specifies a `matcher` (the tool name it applies to), the shell command to run, and a timeout in seconds. See `.claude/settings.json` for the full configuration.

## Kiro CLI Setup

Kiro CLI supports hooks. Adapt the Claude Code hook configuration for Kiro's hook format. See Kiro CLI documentation for details.

## Codex CLI Setup

Run `install-codex-hooks.sh` from the project root. It writes
`.codex/hooks.json`, uses canonical `[features] hooks = true`, and renders
commands that resolve the active git worktree without
`$CLAUDE_PROJECT_DIR`. The installer requires Python 3.11+ so `tomllib` can
validate the complete existing config before migration. Codex project hooks
and changed hook definitions must be reviewed and trusted with `/hooks`;
vetted unattended automation may use `--dangerously-bypass-hook-trust`.

## Other IDEs

IDEs without hook support (Cursor, Windsurf, etc.) rely on skill instructions for workflow enforcement. Follow each step in the autonomous-dev skill manually.

## Hook Reference

| Hook | Type | Trigger | Purpose |
|------|------|---------|---------|
| `block-push-to-main.sh` | PreToolUse | Bash | Blocks direct pushes to main branch |
| `block-commit-outside-worktree.sh` | PreToolUse | Bash | Blocks commits outside git worktrees |
| `check-design-canvas.sh` | PreToolUse | Bash | Reminds about design canvas before coding |
| `check-code-simplifier.sh` | PreToolUse | Bash | Blocks commits until code-simplifier review |
| `check-pr-review.sh` | PreToolUse | Bash | Blocks pushes until PR review complete |
| `check-test-plan.sh` | PreToolUse | Write/Edit or Codex apply_patch | Reminds about a test plan before creating implementation files; checks every add in a multi-file patch without treating updates/moves as creates |
| `check-shellcheck.sh` | PreToolUse | Bash | Blocks commits if staged .sh files have shellcheck errors |
| `check-unit-tests.sh` | PreToolUse | Bash | Warns about unrun unit tests |
| `warn-skip-verification.sh` | PreToolUse | Bash | Warns about --no-verify usage |
| `check-rebase-before-push.sh` | PreToolUse | Bash | Blocks push if branch is behind origin/main |
| `post-git-action-clear.sh` | PostToolUse | Bash | Clears state after git actions |
| `post-git-push.sh` | PostToolUse | Bash | Post-push reminder for CI/E2E |
| `verify-completion.sh` | Stop | All | Blocks task completion until CI/E2E pass and review threads resolve; fails closed on >100-thread PRs (single-page read cannot verify completeness, #412) |
| `check-session-knowledge.sh` | Stop | Activated dev/review sessions | Checks a current assessment; explicit no-update is valid. Does not parse transcripts or require lessons. |
| `lib.sh` | Library | N/A | Shared utility functions |
| `state-manager.sh` | Library | N/A | Workflow state management |

The hooks are `#!/bin/bash` scripts and must run under macOS's system bash
3.2: no extglob without `shopt -s extglob`, `${v,,}`, `local -n`, `mapfile`,
associative arrays, or negative subscripts (INV-154). CI runs the hook suites
inside a `bash:3.2` image (`tests/e2e/run-hooks-bash32.sh`), and
`tests/unit/test-hooks-bash32.sh` rejects these constructs statically.

## Optional Session Knowledge

The separate `session-knowledge.sh` helper uses private receipts under the common
Git directory, shared across linked worktrees. An explicit `begin` or wrapper
activation scopes Stop to the task; unrelated sessions exit silently. Assessment
receipts bind to the current source HEAD and have no arbitrary time expiry.
Record only verified candidates or a no-update reason. After an actual merge,
the wrapper applies useful updates in a documentation worktree and opens a
separate PR. See the
[recording and retry reference](../references/session-knowledge.md).

## State Manager Usage

The state manager tracks which workflow steps have been completed in the current session:

```bash
hooks/state-manager.sh list          # View current states
hooks/state-manager.sh mark <action> # Mark action as complete
hooks/state-manager.sh clear <action> # Clear state
```

These examples assume the cwd is the project root and `hooks/` is present
there. A linked worktree may have no `hooks/` (consumer projects keep it
untracked in the main checkout), so blocking hook messages print the
state manager's absolute path instead; run that command from the worktree so
the mark binds to the worktree's HEAD.
