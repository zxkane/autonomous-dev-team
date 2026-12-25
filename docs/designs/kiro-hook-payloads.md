# Design: Kiro hook payload normalization

Issue #612. Scope: `skills/autonomous-common/hooks/lib.sh` only; the blocking
hooks already work on both Kiro engines.

## Recorded shapes

kiro-cli 3.14.0 sends different payloads on its two engines:

| Engine | Command result | File write |
|---|---|---|
| V3 | `tool_response` text plus `tool_response_details.result.exit_code` (number) | `fs_write` with `{path, text}` and no `command` key |
| V2 | `tool_response.items[].Json.exit_status` = `"exit status: N"` | `write` with `{command: create\|strReplace\|insert, path, content}` |

## Exit-code precedence

`parse_exit_code` checks, in order:

1. `tool_response_details.result.exit_code` when it is a number.
2. `tool_response.items[].Json.exit_status` when it is exactly
   `exit status: N` for a non-negative integer `N`.
3. The existing Claude/Codex object and string shapes.

The Kiro checks come before output-text parsing so a V3 result whose text
says `Exit Code: 0` cannot override `exit_code: 3`. Each check is strict about
JSON types; an unrecognized shape falls through to the existing rules, and a
payload with no recognized shape still yields `1`.

## Edit operations

For `fs_write` / `write` / `fsWrite`:

- A `command` key that is present must be a nonempty string and must be known:
  `create` → `add`; `str_replace`, `strReplace`, `insert`, `append` → `edit`.
  A present non-string or unknown command fails closed.
- With no `command` key, `path` must be a nonempty string and `text` must be a
  string (an empty file body is valid). That is the V3 write shape and maps to
  `add`, including when it overwrites an existing file. `check-test-plan.sh`
  already filters existing files with `-f`, so the operation label does not
  turn an overwrite into a new-file reminder.

The key-presence test is separate from the string parser because
`parse_json_string_field` cannot distinguish a missing key from a present
`null` or non-string value.

## Compatibility

The change uses jq and the same bash constructs as the rest of `lib.sh`; no
bash 4 features are introduced. Unknown tools remain a successful no-op, and
Claude/Codex payload handling is unchanged.