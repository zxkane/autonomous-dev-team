# Test cases: Claude hook command fallback (#577)

Suite: `tests/unit/test-hook-command-fallback.sh`. Commands run through
`/bin/sh -c`, as Claude Code runs them, with temporary `HOME` and
`CLAUDE_PROJECT_DIR`.

| ID | Scenario | Expected |
|----|----------|----------|
| TC-HCF-001 | Neither repo nor user-scope hook exists (non-git dir, no `hooks/`) | exit 0, no stdout, no stderr |
| TC-HCF-002 | Only the user-scope hook exists | user hook runs; arguments, stdin and its exit status (7) are forwarded |
| TC-HCF-003 | Both exist | repo hook runs, user hook does not |
| TC-HCF-004 | Repo `hooks` is a dangling symlink | user hook runs |
| TC-HCF-005 | Repo hook exists but is not executable | repo hook is still selected (exit 126, non-blocking; no fall-through), user hook does not run |
| TC-HCF-006 | `install-claude-hooks.sh` output | every command is the fallback rendering of the template command; none starts with `"$CLAUDE_PROJECT_DIR"/hooks/`; hook count equals the template's; also on merge into an existing file; this repository's `.claude/settings.json` hooks equal the rendering |
| TC-HCF-007 | Renderer given a non-canonical command | fails, no output file written |
| TC-HCF-008 | `autonomous-dev` / `autonomous-review` frontmatter | the (event, matcher, command) list under the top-level `hooks:` key equals a pinned expected list, each command the fallback rendering of its canonical form |
| TC-HCF-009 | CLI-level: generated Stop commands and Bash PreToolUse/PostToolUse commands (each with its own event JSON) with the real hooks installed only at user scope, non-git `CLAUDE_PROJECT_DIR`; the settings and frontmatter `block-push-to-main.sh` commands given a trunk push | each exits 0 with empty stderr; the trunk push is blocked (exit 2) |
| TC-HCF-010 | Regression: the old bare command in the same setup | exits non-zero with `not found` (documents the bug) |
| TC-HCF-011 | `merge_hooks_settings` with a transform producing no object or two objects; first-time install of a 0644 template under umask 002 | first-time: non-zero exit, no settings file; merge into a symlinked settings file: exit 1, still the same symlink with the same content, no backup left; first-time file is 0644; a dangling `settings.json` symlink: exit 1, link unchanged; a rewrite that fails part-way: exit 1, file byte-identical to the template |
| TC-HCF-012 | Frontmatter Stop commands, user-scope marker stubs | both Stop hooks run and receive the hook JSON |
| TC-HCF-013 | Empty `HOME`, and a relative `HOME` with a matching hook under the working directory | no hook runs, silent exit 0 |
| TC-HCF-014 | `readlink` rejects `-f` (macOS < 12.3), git working directory containing `lib.sh` and `session-knowledge.py` | `check-session-knowledge.sh` exits 0 silently without sourcing `./lib.sh`; `session-knowledge.sh` exits 1 with a message without running `./session-knowledge.py` |
