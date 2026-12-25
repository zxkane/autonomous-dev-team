# Test Cases: Kiro credit usage (issue #607)

`kiro-cli chat --no-interactive` ends each run with a stderr trailer
`▸ Credits: <number> • Time: …`. The dev wrapper parses that trailer into an
observe-only `credit_usage` metrics event and `metrics-report.sh` reports
credits per merged PR. Credits are **not tokens**: the token-budget and
accounting lanes keep treating a Kiro run as `usage-unknown` /
`no-usage-in-log`.

ID format: `TC-KCREDIT-NNN`.

## Unit — parser (`lib-metrics.sh::metrics_parse_credits`)

| ID | Scenario | Expected |
|---|---|---|
| TC-KCREDIT-001 | Log contains the real kiro 3.14.0 line ` ▸ Credits: 12.65 • Time: 19m 30s` | prints `12.65`, rc 0 |
| TC-KCREDIT-002 | Two trailer lines in one log | prints the number from the LAST line |
| TC-KCREDIT-003 | Trailer exists only before the byte offset; post-offset bytes have no trailer | prints nothing, rc 0 (never falls back to the whole file); zero-padded offsets are base 10 and an over-long offset cannot wrap into a whole-file scan |
| TC-KCREDIT-004 | Prose `Credits: 5 were used`, or the marker without the `• Time:` suffix | prints nothing |
| TC-KCREDIT-005 | No trailer, missing file, or unreadable bytes (directory path) | prints nothing, rc 0 |

## Unit — emitter (`lib-metrics.sh::metrics_emit`)

| ID | Scenario | Expected |
|---|---|---|
| TC-KCREDIT-010 | `credits=12.65` | JSON number `12.65` |
| TC-KCREDIT-011 | `credits=not-a-number` | stays a JSON string; existing integer-only keys keep their integer coercion |

## Unit — dev wrapper (`autonomous-dev.sh::_emit_dev_end`)

| ID | Scenario | Expected |
|---|---|---|
| TC-KCREDIT-020 | `AGENT_CMD=kiro`, log contains the trailer | exactly one `credit_usage` event with `side=dev`, `issue`, `agent=kiro`, `run_id`, numeric `credits` |
| TC-KCREDIT-021 | `AGENT_CMD=kiro`, log has no trailer | no `credit_usage` event (never a zero) |
| TC-KCREDIT-022 | `AGENT_CMD=claude`, log quotes the trailer | no `credit_usage` event — the claude token_usage path is unchanged |

## Unit — token-budget isolation (`lib-token-budget.sh`)

| ID | Scenario | Expected |
|---|---|---|
| TC-KCREDIT-030 | Warn-mode Kiro invocation commits a log containing the credits trailer | `token_accounting_commit` still normalizes to `usage-unknown` with reason `no-usage-in-log`; no credit value enters accounting |

## Unit — report (`metrics-report.sh` block 2)

| ID | Scenario | Expected |
|---|---|---|
| TC-KCREDIT-040 | Four merged issues, Kiro dev credits on three, Claude review tokens on all four | token lines keep their exact text; credits block prints `merged PRs: 4; with credit data: 3` and `avg=14.92 credits  p50=12.65  p90=20.00`; credits are never added to token sums |

## E2E — `tests/e2e/run-metrics-report.sh`

| ID | Scenario | Expected |
|---|---|---|
| TC-KCREDIT-050 | Separate credits fixture (Kiro credits on the dev side, Claude tokens on the review side) in the same script | credits and token lines asserted independently; the case does not change the ten-check `pass=10 fail=0` summary and exits non-zero if a credits line differs |

## CI acceptance

- `tests/unit/test-kiro-credit-usage.sh` runs in the CI step **Run all unit
  tests**. Removing `metrics_parse_credits` makes the parser cases fail.
- The **metrics-report E2E fixture self-test** step still greps
  `METRICS-E2E-SUMMARY pass=10 fail=0` with no `.github/workflows/ci.yml`
  change; removing the report's credits line makes
  `tests/e2e/run-metrics-report.sh` exit non-zero.