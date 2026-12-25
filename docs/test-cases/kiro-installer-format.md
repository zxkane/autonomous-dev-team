# Test Cases — Kiro installer format

Feature: `install-kiro-hooks.sh` renders Kiro CLI 3.14.0's universal agent format
Implementation: `tests/unit/test-install-kiro-hooks.sh`, `tests/unit/test-session-knowledge.sh`

## Format and command rendering

| ID | Scenario | Expected result |
|---|---|---|
| TC-KINST-001 | First install in a project with `CLAUDE.md` | `.kiro/agents/default.json` exists; `hooks` is a list of 16 entries; no nested event object remains. |
| TC-KINST-002 | Compare every rendered hook with `claude-settings.template.json` | Sorted tuples of trigger, matcher, full command with arguments, and timeout are identical; Write and Edit collapse to one entry, so the 17 template entries become 16. |
| TC-KINST-003 | Inspect matchers | Bash hooks use `execute_bash`; the shared Write/Edit command uses one `write` entry; no `fs_write` matcher remains; names are unique and follow `<trigger>-<index>`. |
| TC-KINST-004 | Inspect timeout fields | Every hook has numeric `timeout` in seconds and no `timeout_ms` field. |
| TC-KINST-005 | Inspect a new agent's Kiro fields | `tools` is `read`, `write`, `shell`; `allowedTools` is `fs_read`, `fs_write`, `execute_bash`; permission rules allow `fs_read`, `fs_write`, `shell`, and `skill`; `prompt` is present with `CLAUDE.md`. |
| TC-KINST-006 | First install without `CLAUDE.md` | The agent has no `prompt` key. |

## Merge and idempotence

| ID | Scenario | Expected result |
|---|---|---|
| TC-KINST-007 | Existing agent in the old nested format | The 16-entry list replaces the old hooks; `_managed_by` and `_managed_note` come from the template; every other top-level key is unchanged. |
| TC-KINST-008 | Existing agent already in the new list format, including `permissions` and `kiroUpgrade` | The 16-entry list replaces the old hooks; `_managed_by` and `_managed_note` are refreshed; every other top-level key, including `permissions` and `kiroUpgrade`, is unchanged. |
| TC-KINST-009 | Run the installer again twice on a new agent | Both re-runs leave the agent file byte-identical to the first install, and each re-run leaves one backup. |
| TC-KINST-010 | Run with no `hooks/block-push-to-main.sh` | Exit status is 0 and stderr says the project's hook scripts are missing. |
| TC-KINST-011 | Run with `hooks/block-push-to-main.sh` present | The missing-hook-scripts warning is absent. |
| TC-KINST-012 | `--agent autonomous-dev` | The installer writes `.kiro/agents/autonomous-dev.json`. |
| TC-KINST-016 | Template command not in the `"$CLAUDE_PROJECT_DIR"/hooks/<name>` form | The installer exits non-zero and writes no agent file, instead of dropping that hook. |

## Cross-suite and manual verification

| ID | Scenario | Expected result |
|---|---|---|
| TC-KINST-013 | `test_installers_register_the_stop_gate` reads the Kiro agent | It finds `check-session-knowledge.sh` in the list entries whose trigger is `stop`. |
| TC-KINST-014 | `kiro-cli agent validate --path` on four dev-host fixtures | Exit 0 for new with `CLAUDE.md`, new without it, updated from the old format, and updated from the new format. Tested with Kiro CLI 3.14.0. |
| TC-KINST-015 | Run the new-format cases with the installer from `main` | They fail, proving the suite covers the regression rather than only the new fixture shape. |
| TC-KINST-017 | `kiro-cli chat --no-interactive` with stub hooks that record calls | All 16 distinct hook commands run, including the three `post-git-action-clear.sh` argument variants, and Kiro leaves the agent file unchanged. Tested with Kiro CLI 3.14.0. |
