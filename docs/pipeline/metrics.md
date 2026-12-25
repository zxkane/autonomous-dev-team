# Pipeline Metrics — event log + baseline aggregator (INV-70)

The metrics lane is the stability redesign's **measurement substrate**. It writes
an append-only JSONL event log (`lib-metrics.sh`) and reads it back into the four
baseline numbers the stop-rule and checkpoints consume (`metrics-report.sh`).

It is **observe-only** — see [INV-70](invariants.md#inv-70-metrics-emission-is-observe-only--silent-to-pipeline-loud-to-report). A metrics
failure can never change a wrapper/dispatcher exit code, label transition,
verdict, or merge decision. Nothing in the pipeline control flow ever reads a
metrics value back.

> **This lane is NOT the resource-accounting authority.** `metrics.jsonl`'s
> `token_usage` lines are a best-effort, swallow-all, 90-day-pruned MIRROR for
> dashboards/reports — nothing a hard gate can be built on. The authoritative,
> crash-consistent token-accounting store is **`lib-accounting.sh`**
> ([INV-139](invariants.md#inv-139-the-resource-accounting-store-lib-accountingsh-is-a-separate-mandatory-lock-crash-consistent-authority-metrics_emitmetrics_prune-remain-byte-unchanged-and-provably-cannot-reach-it)),
> a wholly separate library owning `<state_dir>/accounting/<issue>/` — a
> SIBLING directory this lane's `metrics_prune` provably never reaches. It is
> consumed by the INV-141 token-budget gates through `lib-token-budget.sh`.
> The two stores remain separate: strict numeric ingest reuses the unchanged
> `metrics_parse_tokens` parser, but no enforcement decision reads
> `metrics.jsonl`, and no accounting failure changes INV-70's swallow-all
> `metrics_emit`/`metrics_prune` behavior.

## Storage

| | |
|---|---|
| **File** | `<metrics_dir>/metrics.jsonl` |
| **Format** | one JSON object per line (JSONL), append-only (`>>` / O_APPEND) |
| **Writer** | `lib-metrics.sh::metrics_emit`. Appends serialize against `metrics_prune`'s read+rewrite via a best-effort `flock` on `<metrics.jsonl>.lock` (so a prune can't drop a concurrently-appended line); when `flock` is absent it falls back to an unlocked append |
| **`metrics_dir`** | `${AUTONOMOUS_METRICS_DIR}` → `${XDG_STATE_HOME}/autonomous-<project>` → `${HOME}/.local/state/autonomous-<project>`. The fallback resolves **directly** to `$HOME/.local/state` (the issue's `${XDG_STATE_HOME:-$HOME/.local/state}` contract) and deliberately does NOT defer to `pid_dir_for_project`, which prefers the volatile `${XDG_RUNTIME_DIR}` tmpfs — metrics need **durable** retention, PID files don't, so they resolve differently. |
| **Construction** | `jq -nc` only — never hand-rolled `echo` (values with quotes/newlines/`$()` stay valid JSON) |
| **Retention** | `metrics_prune [days]` (default `METRICS_RETENTION_DAYS`, 90) drops lines older than N days. **Built into the collector**: the dev + review wrappers prune once per run at `wrapper_end`, and the dispatcher prunes once per tick — all best-effort (`\|\| true`, never affects rc). `metrics-report.sh --prune-days` is an additional opt-in path for ad-hoc/report-time pruning. |

## Event envelope

Every line carries this common envelope plus event-specific fields:

```json
{ "schema_version": 1, "ts": "2026-06-13T12:00:00Z", "event": "<type>", "project": "<PROJECT_ID>", "issue": 228 }
```

- `schema_version` — currently `1`. Bumped only on an **incompatible** field change;
  additive fields do not bump it (the aggregator ignores unknown event types and
  unknown fields). This lets later redesign phases extend the schema freely.
- `ts` — ISO-8601 UTC, emit time.
- `issue` — integer when known; omitted otherwise. Numeric keys (`issue`, `pr`,
  `rc`, `duration_s`, `input_tokens`, `output_tokens`, `total_tokens`,
  `retry_count`) are emitted as JSON numbers; all other values are strings.
  `credits` (Kiro's `credit_usage`) is the one decimal-capable numeric key: a
  value matching `^-?[0-9]+(\.[0-9]+)?$` is a JSON number, anything else stays
  a string.
- `run_id` — the per-run correlation key
  (`<project>-<issue>-<dev|review>-<ts>`, [INV-81](invariants.md#inv-81-every-wrapper-run-mints-a-run-id-and-a-durable-per-run-artifact-dir-the-run-id-threads-through-logs-metrics-and-every-wrapper-posted-comment-footer-statussh-answers-pipeline-state-from-the-dispatchers-real-predicates-observe-only--never-changes-wrapper-rc-or-labels)).
  Carried by every wrapper-emitted event so a metrics line can be joined to its
  durable run dir (`runs/<run_id>/`). Additive string field — does **not** bump
  `schema_version` (empty when the run-artifacts lib failed to init).

## Event types

| `event` | Producer (file) | Fields (beyond envelope) | Meaning |
|---|---|---|---|
| `wrapper_start` | dev + review wrappers | `side` (dev\|review), `mode` (dev only: new\|resume), `agent` | a wrapper began its run |
| `wrapper_end` | dev + review cleanup trap | `side`, `rc`, `duration_s`, `agent` | a wrapper finished (FINAL rc, post SIGTERM-rewrite); duration in seconds |
| `token_usage` | dev wrapper (cleanup) **and** review wrapper (per fan-out member that ran) | `side` (dev\|review), `issue`, `agent`, `pr`? (review side), `input_tokens`?, `output_tokens`?, `total_tokens`? | tokens the CLI reported (claude JSON `usage` / codex `tokens used`); absent fields omitted. Keyed by `issue` — the join key for cost-per-merged-PR, which sums BOTH dev-side and review-side token_usage per issue (review cost was previously uncounted, undercounting fleet cost). Dev side is parsed from ONLY the current run's appended bytes (the wrapper records the shared per-issue log's byte-size at start as a parse offset) so a later run with no token line cannot re-emit a prior run's record; review side parses each fan-out member's generic per-agent log |
| `credit_usage` | dev wrapper (cleanup, `agent=kiro` only) | `side` (dev), `issue`, `agent` (kiro), `run_id`, `credits` (JSON number) | Kiro's run cost, parsed by `metrics_parse_credits` from the final `▸ Credits: <number> • Time: …` stderr trailer. Scans ONLY the current run's appended bytes; no trailer (or an unreadable tail) means no event, never a zero. Credits are a separate unit from tokens: this event is never added to `token_usage` sums and is never read by `lib-token-budget.sh` / `lib-accounting.sh`, so Kiro remains `usage-unknown` / `no-usage-in-log` for token budgets |
| `pr_opened` | dev wrapper (cleanup, PR present) | `side`, `pr_opened_at`? (the real PR `createdAt` from GitHub) | a PR exists for the issue — TTHW first-PR endpoint (earliest per issue wins). The event `ts` is the wrapper-cleanup instant, which OVERSTATES TTHW when the PR was opened earlier in the run (before tests finished) or on a prior run; the aggregator prefers `pr_opened_at` (best-effort fetched) when present so the endpoint is the real PR-creation time |
| `verdict` | review wrapper (post-aggregation) | `side`, `verdict` (pass\|fail\|all-unavailable), `pr` | the aggregated INV-40 review verdict |
| `review_agent_run` | review wrapper (per fan-out member) | `side`, `agent_name`, `state` (pass\|fail\|unavailable\|timed-out), `phase`? (`smoke` when dropped pre-fan-out), `pr` | one fan-out member ran — the **per-CLI denominator** for quota-failure rate. Emitted for EVERY member, so multi-agent fan-out (`AGENT_REVIEW_AGENTS`) counts non-default CLIs that `wrapper_end side=review` (default `AGENT_CMD` only) would miss. A member dropped at the pre-fan-out smoke (INV-64, `REVIEW_SMOKE_ENABLED=true`) is recorded here with `phase=smoke` BEFORE it leaves the fan-out set, so pre-fan-out drops still reach metrics |
| `agent_drop` | review wrapper (per dropped member) | `side`, `agent_name`, `reason` (failure-class), `phase`? (`smoke` when dropped pre-fan-out), `pr` | one fan-out agent dropped/timed-out, with its mapped failure class. Includes pre-fan-out smoke drops (`phase=smoke`) so quota/capacity drops removed before the fan-out are counted in the quota-failure rate + incidents. (An *auth/config* smoke is a FAIL that ABORTS the whole gate, not a per-member drop, so it has no `phase=smoke` agent_drop — only UNAVAILABLE-class smoke outcomes reach this path.) |
| `merge` | review wrapper (auto-merge) | `result` (success\|failure), `failure_class` (failure only: `infra`), `pr` | auto-merge outcome — TTHW merged endpoint on success |
| `issue_labeled` | dispatcher (Step 2 dev-new) | `labeled_at`? (ISO-8601, the real `autonomous`-label time, read via the `itp_label_event_ts` ITP verb — [INV-93], observe-only/non-blocking) | issue first picked up — TTHW "labeled" endpoint (first dispatch only). The event `ts` is the dispatch instant (can lag the label by ticks); the aggregator prefers `labeled_at` when present so queued wait is counted. The verb returns empty on any failure / leaf-absent, so `labeled_at` is simply omitted and the aggregator falls back to `ts` |
| `dispatch_stale` | dispatcher (Step 5b DEAD) | `kind` (in-progress\|reviewing), `failure_class` (`false-stall`) | dispatcher declared a wrapper DEAD after the near-success cross-check cleared |
| `dispatch_retry` | dispatcher (Step 4) | `retry_count`, `stalled` (bool) | emitted on EVERY below-limit pending-dev re-evaluation (`stalled=false`) so the event trail records full retry history, AND once at `retry_count >= MAX_RETRIES` when the issue is marked stalled (`stalled=true`) |
| `pr_diff_soft_cap` | review wrapper (once per enabled review round, BEFORE the fan-out — [INV-124], issue #452) | `side`, `pr`, `over_reach` (bool), `changed_files`?, `changed_lines`?, `files_cap`?, `lines_cap`? | the PR-diff-size (over-reach) soft signal. Emitted ONLY when at least one of `PR_DIFF_SOFT_CAP_FILES`/`PR_DIFF_SOFT_CAP_LINES` is configured (both unset ⇒ feature disabled ⇒ no event at all, zero behavior change). `over_reach` is the OR-across-dimensions strict-`>` comparison (`lib-review-diffcap.sh::review_diff_over_reach`); `changed_files`/`changed_lines` are the measured stats (omitted when the provider-seam read — `chp_pr_diffstat` — could not determine that dimension); `files_cap`/`lines_cap` are the configured thresholds (omitted when that key is unset). Exactly ONE event per review round regardless of fan-out size — distinct from the per-member `review_agent_run`/`agent_drop` events, which would duplicate the same PR-level value N times. **Observe-only, never a gate**: `over_reach` is never read by any verdict-aggregation code path (see [INV-124](invariants.md#inv-124-the-pr-diff-size-over-reach-signal-is-a-default-off-fail-open-soft-signal-never-read-by-verdict-aggregation)). |

## Failure-class taxonomy

One enum, aligned with the redesign's factory classification. The `reason` field
of `agent_drop` and the `failure_class` field of `merge` / `dispatch_stale` carry
one of these:

| Class | When |
|---|---|
| `verdict-absent` | review reached window-expiry with no parseable verdict (aggregator: an `all-unavailable` verdict) |
| `verdict-malformed` | a verdict comment was posted but did not classify (reserved; future emitters) |
| `agent-unavailable:quota` | a fan-out agent dropped on a quota wall (agy 429, etc.) |
| `agent-unavailable:auth` | a fan-out agent dropped on an auth/login failure (agy/kiro) |
| `agent-unavailable:config` | a fan-out agent dropped on a config/argv error (codex clap rc 2) |
| `agent-unavailable:transient` | a fan-out agent dropped on a transient cause (stream-error, timed-out, signal-free) |
| `false-stall` | dispatcher declared DEAD though the wrapper may have been progressing (INV-24 cross-check is the guard against this; a declaration that survives it is recorded here) |
| `label-race` | concurrent label mutation (reserved; future emitters) |
| `infra` | merge failure, transport/network/SSM failure, or a write failure surfaced at report time |

The mapping from each CLI's native drop token to the `agent-unavailable:*` class
is `lib-metrics.sh::metrics_map_drop_reason`: `quota-exhausted`→`:quota`,
`auth-failed`→`:auth`, `config-error`→`:config`, everything else
(`stream-error`, empty, `timed-out`)→`:transient`.

## Report — `metrics-report.sh`

```
metrics-report.sh [--since <YYYY-MM-DD>] [--project <id>] [--prune-days N] [--dir <path>] [--file <path>]
```

Input resolution: `--file` → `--dir`/metrics.jsonl → `--project` via `metrics_dir`
→ `$PROJECT_ID` via `metrics_dir`. Filters: `--since` (drops earlier events),
`--project` (matches the `project` field). `--prune-days` prunes the file before
aggregating (default: no prune — a read-only report never mutates data unless asked).

Prints four blocks (the redesign's baseline numbers):

1. **Incidents per month, by failure class** — every `agent_drop`, failed `merge`,
   `dispatch_stale`, and `all-unavailable` `verdict`, bucketed by calendar month
   (`ts[:7]`) × class, plus a total.
2. **Cost-per-merged-PR** — for each successfully-merged issue (one merged PR per
   issue via `Closes #N`), the sum of ALL its `token_usage.total_tokens` —
   **dev-side AND review-side** (each fan-out reviewer's tokens too) — **joined on
   `issue`** (the only key both `merge` and `token_usage` carry). Reported as avg /
   p50 / p90 over issues **with** numeric token data. Issues without token data are
   **excluded** (never counted as 0) and the "merged PRs: N; with token data: M"
   line surfaces the gap.
   Kiro credits are reported on their own lines under the token lines:
   `merged PRs: N; with credit data: M` and
   `avg=X credits  p50=Y  p90=Z` (two decimals). The credit sum joins
   `credit_usage.credits` on the same `issue` key; issues without numeric credit
   data are excluded, and credits are **never** added to the token sums.
3. **Quota-failure rate per CLI** — `agent_drop(agent-unavailable:quota)` count ÷
   **`review_agent_run` runs per `agent_name`** (NOT `wrapper_end side=review`,
   which carries only the wrapper's default `AGENT_CMD` and so under-counts
   non-default fan-out CLIs). Falls back to `wrapper_end side=review` only for
   pre-`review_agent_run` logs. A CLI with zero runs prints `n/a` (no division by
   zero).
4. **TTHW** — labeled→first-PR and labeled→merged, avg / p50 / p90 (nearest-rank
   percentile). Derived per issue from `issue_labeled` (earliest, using
   `labeled_at` when present else `ts`), `pr_opened` (earliest, using
   `pr_opened_at` — the real PR `createdAt` — when present else `ts`),
   `merge`(success) (earliest). An issue missing an endpoint (PR never opened /
   never merged) is excluded from the affected statistic only.

The report is the **loud** half of INV-70: gaps are `n/a` / explicit counts, never
a silent zero — so a broken emitter shows up at report time.

## Extending the schema

Add a new event type or field, bump `METRICS_SCHEMA_VERSION` only if the change is
incompatible, and teach `metrics-report.sh` to consume it. The aggregator already
ignores event types it doesn't recognize, so a new emitter is backward-safe: old
reports skip the new events; new reports read them.
