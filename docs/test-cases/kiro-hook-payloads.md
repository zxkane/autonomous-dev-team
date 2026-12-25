# Test cases: Kiro hook payload normalization

Issue #612. Test files: `tests/unit/test-hook-exit-code.sh` and
`tests/unit/test-hook-edit-paths.sh`. Both suites also run in the bash 3.2
lane (`tests/e2e/run-hooks-bash32.sh`), whose 16-suite count is unchanged.

The fixtures are the shapes kiro-cli 3.14.0 sends on its V3 and V2 engines:

- V3 command result: `tool_response` is text, and
  `tool_response_details.result.exit_code` is the number.
- V2 command result: `tool_response.items[].Json.exit_status` is
  `"exit status: N"`.
- V3 file write: `{path, text}` with no `command` key.
- V2 file write: `command: create|strReplace|insert`, `path`, and `content`.

| ID | Scenario | Expected |
|---|---|---|
| TC-KPAY-001 | `parse_exit_code` receives V3 success, V3 exit code 3, a V3 payload whose text says `Exit Code: 0` but whose `exit_code` is 3, a non-number `exit_code`, and missing `exit_code` | `0`, `3`, `3`, `1`, `1`; the structured details are read before output text |
| TC-KPAY-002 | `parse_exit_code` receives V2 success, V2 exit code 3, a signal status, a missing `exit_status`, and an empty `items` array | `0`, `3`, `1`, `1`, `1` |
| TC-KPAY-003 | `post-git-push.sh` and `post-git-action-clear.sh commit design-canvas` receive V3 and V2 successful and failed command results | A successful push prints the verification reminder and a successful commit clears `design-canvas`; failed commands do neither |
| TC-KPAY-004 | `parse_edit_file_operations` receives V3 `{path, text}` writes for `fs_write`, `write`, and `fsWrite`, including empty `text` | `add<TAB><path>` |
| TC-KPAY-005 | `parse_edit_file_operations` receives V2 `command: "strReplace"` for `fs_write`, `write`, and `fsWrite` | `edit<TAB><path>` |
| TC-KPAY-006 | Kiro payloads are malformed: missing/non-string `path`, present non-string or unknown `command`, V3 write with missing/non-string `text`, and `command: null` beside valid `text` | Parser fails closed with no operation output; existing malformed cases remain unchanged |
| TC-KPAY-007 | `check-test-plan.sh` receives a V3 write for a new `src/new.ts`, then the same payload after that file exists | Reminder and exit `0` for the new file; no reminder for the overwrite |
| TC-KPAY-008 | Existing Claude Code `Write`/`Edit`, Codex `apply_patch`, Codex string trailer, Claude object `exitCode`/`exit_code`, and unknown-tool cases | Results are unchanged from before the Kiro support |
| TC-KPAY-009 | CI runs `tests/run-unit-tests.sh` and `tests/e2e/run-hooks-bash32.sh` | Unit tests pass; the bash 3.2 lane reports `HOOKS-BASH32-SUMMARY pass=16 fail=0` with no `.github/workflows/ci.yml` change |

Against `lib.sh` from `main`, TC-KPAY-001/002/003's success paths,
TC-KPAY-004/005, and TC-KPAY-007's new-file case fail; the failure-path and
V2 new-file cases pass on both revisions.