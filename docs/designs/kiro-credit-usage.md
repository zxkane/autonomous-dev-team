# Design: Kiro credit usage metrics (issue #607)

## Problem

`kiro-cli chat --no-interactive` ends each run with one stderr line:

```
 ▸ Credits: 12.65 • Time: 19m 30s
```

The dev wrapper already captures that line in its append-only per-issue log, but
`lib-metrics.sh` only parses Claude token JSON and Codex's `tokens used: N`, so
Kiro's cost never reaches `metrics.jsonl` or the baseline report.

## Goals / non-goals

- Record Kiro dev-run credits as an observe-only `credit_usage` event.
- Report credits per merged PR in `metrics-report.sh` block 2.
- Do **not** convert credits to tokens, add a credit budget, or change the
  token-budget/accounting lane. Kiro remains `usage-unknown` /
  `no-usage-in-log` there, and hard mode still refuses a Kiro launch.
- Out of scope: Kiro as a review fan-out member, smoke checks, and runs killed
  before Kiro prints the trailer.

## Data flow

```
kiro-cli stderr ──► shared per-issue LOG_FILE (append-only)
                        │
        _emit_dev_end:  │ metrics_parse_credits(LOG_FILE, METRICS_LOG_OFFSET)
                        ▼
        metrics_emit credit_usage side=dev issue=N agent=kiro run_id=R credits=12.65
                        │
                        ▼
        <metrics_dir>/metrics.jsonl ──► metrics-report.sh block 2
                                        (join credit_usage.credits on issue)
```

`METRICS_LOG_OFFSET` is the log's byte size captured before the run starts.
The parser scans only the bytes after it, so a resume that prints no trailer
cannot re-emit the previous run's credits. Unlike `metrics_parse_tokens`, a
read failure or an offset past EOF prints nothing and never falls back to the
whole file: an earlier run's cost is not this run's cost.

## Parser contract (`metrics_parse_credits <log> [byte-offset]`)

- Echo the number from the **last** line matching
  `^[[:space:]]*▸ Credits: [0-9]+(\.[0-9]+)? • Time: ` (the trailer may have
  leading spaces and any time text after the suffix).
- Prose such as `Credits: 5 were used`, or the marker without the `• Time:`
  suffix, does not count.
- Print nothing and return 0 when there is no trailer, the file is missing, or
  the post-offset bytes cannot be read.

## Emission and schema

`_emit_dev_end` emits `credit_usage` only when `AGENT_CMD=kiro` and the parser
printed a number. No trailer means no event, never `credits=0`. The event is
`side=dev, issue, agent=kiro, run_id, credits`; `credits` is the one
decimal-capable numeric key in `metrics_emit` (`credits=12.65` → JSON number,
malformed values stay strings).

## Report

Block 2 keeps its existing token lines byte-for-byte and adds, per merged issue
with numeric `credit_usage.credits`, a sum joined on `issue`. Issues without
credit data are excluded, never counted as zero. Output:

```
  merged PRs: 4; with token data: 4
  avg=2500 tokens  p50=2000  p90=4000
  merged PRs: 4; with credit data: 3
  avg=14.92 credits  p50=12.65  p90=20.00
```

`_avg` / `_percentile` gain an optional printf format; existing integer calls
pass no format and keep their exact output, while the credits calls pass
`%.2f`.

## Tests

- `tests/unit/test-kiro-credit-usage.sh` (`TC-KCREDIT-001..050`): parser,
  decimal emit, dev-wrapper event gating, token-budget isolation, report math.
- `tests/e2e/run-metrics-report.sh`: a separate credits fixture with Kiro dev
  credits and Claude review tokens. It does not change the ten-check
  `pass=10 fail=0` summary, but exits non-zero if either credits line differs.
- `docs/test-cases/kiro-credit-usage.md` is the acceptance-case index.