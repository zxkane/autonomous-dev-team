#!/bin/bash
# test-kiro-credit-usage.sh — issue #607.
#
# Covers Kiro's `▸ Credits: N • Time: …` trailer: the observe-only parser,
# decimal-capable metrics_emit, the dev-wrapper credit_usage event, the
# token-budget lane's deliberate blindness to credits, and the
# metrics-report.sh credits-per-merged-PR lines.
#
# Test IDs: TC-KCREDIT-001..040 (docs/test-cases/kiro-credit-usage.md).
#
# Run: bash tests/unit/test-kiro-credit-usage.sh

set -uo pipefail

PASS=0
FAIL=0
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
SCRIPTS="$PROJECT_ROOT/skills/autonomous-dispatcher/scripts"
LIB="$SCRIPTS/lib-metrics.sh"
WRAPPER="$SCRIPTS/autonomous-dev.sh"
REPORT="$SCRIPTS/metrics-report.sh"
ACCOUNTING_LIB="$SCRIPTS/lib-accounting.sh"
TOKEN_BUDGET_LIB="$SCRIPTS/lib-token-budget.sh"

RED='\033[0;31m'
GREEN='\033[0;32m'
NC='\033[0m'

assert_eq() {
  local desc="$1" want="$2" got="$3"
  if [[ "$want" == "$got" ]]; then
    echo -e "  ${GREEN}PASS${NC}: $desc"; PASS=$((PASS + 1))
  else
    echo -e "  ${RED}FAIL${NC}: $desc"; echo "      want='$want'"; echo "      got ='$got'"; FAIL=$((FAIL + 1))
  fi
}
assert_contains() {
  local desc="$1" needle="$2" hay="$3"
  if [[ "$hay" == *"$needle"* ]]; then
    echo -e "  ${GREEN}PASS${NC}: $desc"; PASS=$((PASS + 1))
  else
    echo -e "  ${RED}FAIL${NC}: $desc"; echo "      needle='$needle'"; echo "      hay   ='$hay'"; FAIL=$((FAIL + 1))
  fi
}

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=../../skills/autonomous-dispatcher/scripts/lib-metrics.sh
source "$LIB"

# ---------------------------------------------------------------------------
# metrics_parse_credits
# ---------------------------------------------------------------------------
echo "== metrics_parse_credits =="

KLOG="$WORK/kiro.log"
printf 'noise line\n ▸ Credits: 12.65 • Time: 19m 30s\n' > "$KLOG"
assert_eq "TC-KCREDIT-001 real Kiro trailer parsed" "12.65" "$(metrics_parse_credits "$KLOG")"

TWO="$WORK/two.log"
printf ' ▸ Credits: 1.00 • Time: 1m 0s\n ▸ Credits: 20.50 • Time: 2m 0s\n' > "$TWO"
assert_eq "TC-KCREDIT-002 last trailer wins" "20.50" "$(metrics_parse_credits "$TWO")"

OFFLOG="$WORK/offset.log"
printf ' ▸ Credits: 3.00 • Time: 1m 0s\n' > "$OFFLOG"
_off="$(wc -c < "$OFFLOG" | tr -d '[:space:]')"
printf 'second run: no trailer here\n' >> "$OFFLOG"
assert_eq "TC-KCREDIT-003 line only before offset → nothing" "" \
  "$(metrics_parse_credits "$OFFLOG" "$_off")"
_koff="$(wc -c < "$KLOG" | tr -d '[:space:]')"
assert_eq "TC-KCREDIT-003 zero-padded offset still means post-offset only" "" \
  "$(metrics_parse_credits "$KLOG" "000${_koff}")"
assert_eq "TC-KCREDIT-003 over-long offset cannot wrap to a whole-file scan" "" \
  "$(metrics_parse_credits "$KLOG" "999999999999999999999999")"

PROSE="$WORK/prose.log"
printf 'Credits: 5 were used\n' > "$PROSE"
assert_eq "TC-KCREDIT-004 prose is not a trailer" "" "$(metrics_parse_credits "$PROSE")"
printf ' ▸ Credits: 5 were used\n' > "$PROSE"
assert_eq "TC-KCREDIT-004 marker without the Time suffix is not a trailer" "" \
  "$(metrics_parse_credits "$PROSE")"

NONE="$WORK/none.log"
printf 'just logs, no trailer\n' > "$NONE"
assert_eq "TC-KCREDIT-005 no trailer → nothing" "" "$(metrics_parse_credits "$NONE")"
_missing_out="$(metrics_parse_credits "$WORK/does-not-exist.log")"; _missing_rc=$?
assert_eq "TC-KCREDIT-005 missing file → nothing" "" "$_missing_out"
assert_eq "TC-KCREDIT-005 missing file → rc 0" "0" "$_missing_rc"
_dir_out="$(metrics_parse_credits "$WORK")"; _dir_rc=$?
assert_eq "TC-KCREDIT-005 unreadable bytes (directory) → nothing" "" "$_dir_out"
assert_eq "TC-KCREDIT-005 unreadable bytes (directory) → rc 0" "0" "$_dir_rc"

# ---------------------------------------------------------------------------
# metrics_emit — credits is the decimal-capable numeric key
# ---------------------------------------------------------------------------
echo "== metrics_emit credits =="
EMIT_DIR="$WORK/emit"; mkdir -p "$EMIT_DIR"
(
  export AUTONOMOUS_METRICS_DIR="$EMIT_DIR" PROJECT_ID=kcredit
  metrics_emit credit_usage side=dev issue=607 agent=kiro run_id=r1 credits=12.65
  metrics_emit credit_usage side=dev issue=607 agent=kiro run_id=r1 credits=not-a-number
)
_line1="$(sed -n '1p' "$EMIT_DIR/metrics.jsonl")"
_line2="$(sed -n '2p' "$EMIT_DIR/metrics.jsonl")"
assert_eq "TC-KCREDIT-010 credits=12.65 is a JSON number" "number" \
  "$(printf '%s' "$_line1" | jq -r '.credits | type')"
assert_eq "TC-KCREDIT-010 credits=12.65 round-trips" "12.65" \
  "$(printf '%s' "$_line1" | jq -r '.credits')"
assert_eq "TC-KCREDIT-011 non-numeric credits stays a string" "string" \
  "$(printf '%s' "$_line2" | jq -r '.credits | type')"
assert_eq "TC-KCREDIT-011 non-numeric value preserved" "not-a-number" \
  "$(printf '%s' "$_line2" | jq -r '.credits')"

# ---------------------------------------------------------------------------
# Dev wrapper: _emit_dev_end emits credit_usage only for kiro + a trailer
# ---------------------------------------------------------------------------
echo "== dev wrapper credit_usage =="
FN_FILE="$WORK/emit-dev-end.sh"
awk '/^  _emit_dev_end\(\) \{/,/^  \}/' "$WRAPPER" > "$FN_FILE"
if [[ ! -s "$FN_FILE" ]]; then
  echo -e "  ${RED}FAIL${NC}: could not extract _emit_dev_end from $WRAPPER"
  FAIL=$((FAIL + 1))
fi

run_dev_end() {  # run_dev_end <agent> <log> <metrics-dir>
  local agent="$1" log="$2" dir="$3"
  mkdir -p "$dir"
  env AUTONOMOUS_METRICS_DIR="$dir" PROJECT_ID=kcredit ISSUE_NUMBER=607 \
      RUN_ID=run-kcredit LOG_FILE="$log" METRICS_LOG_OFFSET=0 \
      METRICS_START_TS=0 AGENT_CMD="$agent" \
    bash -c '
      set -uo pipefail
      source "$1"
      source "$2"
      _emit_dev_end 0
    ' _ "$LIB" "$FN_FILE" 2>/dev/null
}

DEV_KLOG="$WORK/dev-kiro.log"
printf 'kiro output\n ▸ Credits: 12.65 • Time: 19m 30s\n' > "$DEV_KLOG"
DEV_KDIR="$WORK/dev-kiro"
run_dev_end kiro "$DEV_KLOG" "$DEV_KDIR"
_credit_json="$(jq -c 'select(.event=="credit_usage")' "$DEV_KDIR/metrics.jsonl" 2>/dev/null)"
assert_eq "TC-KCREDIT-020 kiro trailer → one credit_usage event" "1" \
  "$(printf '%s\n' "$_credit_json" | grep -c .)"
assert_eq "TC-KCREDIT-020 event carries side=dev" "dev" \
  "$(printf '%s' "$_credit_json" | jq -r '.side')"
assert_eq "TC-KCREDIT-020 event carries issue" "607" \
  "$(printf '%s' "$_credit_json" | jq -r '.issue')"
assert_eq "TC-KCREDIT-020 event carries agent=kiro" "kiro" \
  "$(printf '%s' "$_credit_json" | jq -r '.agent')"
assert_eq "TC-KCREDIT-020 event carries run_id" "run-kcredit" \
  "$(printf '%s' "$_credit_json" | jq -r '.run_id')"
assert_eq "TC-KCREDIT-020 event credits is a number" "number" \
  "$(printf '%s' "$_credit_json" | jq -r '.credits | type')"
assert_eq "TC-KCREDIT-020 event credits value" "12.65" \
  "$(printf '%s' "$_credit_json" | jq -r '.credits')"

DEV_NOLOG="$WORK/dev-no-credit.log"
printf 'kiro output\nno trailer\n' > "$DEV_NOLOG"
DEV_NODIR="$WORK/dev-no-credit"
run_dev_end kiro "$DEV_NOLOG" "$DEV_NODIR"
assert_eq "TC-KCREDIT-021 kiro without a trailer → no credit_usage" "0" \
  "$(jq -c 'select(.event=="credit_usage")' "$DEV_NODIR/metrics.jsonl" 2>/dev/null | grep -c .)"

DEV_CDIR="$WORK/dev-claude"
run_dev_end claude "$DEV_KLOG" "$DEV_CDIR"
assert_eq "TC-KCREDIT-022 claude log quoting the trailer → no credit_usage" "0" \
  "$(jq -c 'select(.event=="credit_usage")' "$DEV_CDIR/metrics.jsonl" 2>/dev/null | grep -c .)"

# ---------------------------------------------------------------------------
# Token budget: credits are NOT tokens — Kiro stays no-usage-in-log
# ---------------------------------------------------------------------------
echo "== token budget ignores credits =="
ACCT_DIR="$WORK/accounting"; mkdir -p "$ACCT_DIR"
(
  export AUTONOMOUS_ACCOUNTING_DIR="$ACCT_DIR" PROJECT_ID=kcredit
  export AGENT_TOKEN_BUDGET=100 TOKEN_BUDGET_MODE=warn
  # lib-token-budget.sh is an ITP consumer; the seam-source meta-check requires
  # a COMPLETE stub set in this same shell context before the source.
  itp_list_comments() { printf '[]\n'; }
  itp_post_comment() { return 0; }
  itp_read_task() { printf '{"labels":[]}\n'; }
  itp_transition_state() { return 0; }
  source "$LIB"
  source "$ACCOUNTING_LIB"
  source "$TOKEN_BUDGET_LIB"
  _inv="$(token_accounting_begin 607 RUN-KCREDIT dev dev 1 kiro)" || exit 90
  [[ -n "$_inv" ]] || exit 91
  token_accounting_commit 607 "$_inv" "$DEV_KLOG" 0
) > "$WORK/commit.json" 2>/dev/null
_commit_rc=$?
assert_eq "TC-KCREDIT-030 token accounting commit runs for kiro" "0" "$_commit_rc"
assert_eq "TC-KCREDIT-030 kiro credits commit usage-unknown" "usage-unknown" \
  "$(jq -r '.state' "$WORK/commit.json" 2>/dev/null)"
assert_eq "TC-KCREDIT-030 reason is no-usage-in-log (not the credits)" "no-usage-in-log" \
  "$(jq -r '.reason' "$WORK/commit.json" 2>/dev/null)"

# ---------------------------------------------------------------------------
# metrics-report.sh block 2 — credits per merged PR, tokens untouched
# ---------------------------------------------------------------------------
echo "== metrics report credits =="
RFIX="$WORK/report.jsonl"
cat > "$RFIX" <<'EOF'
{"schema_version":1,"ts":"2026-06-01T00:00:00Z","project":"p","event":"merge","result":"success","issue":1,"pr":101}
{"schema_version":1,"ts":"2026-06-01T00:00:00Z","project":"p","event":"credit_usage","side":"dev","issue":1,"agent":"kiro","run_id":"r1","credits":12.65}
{"schema_version":1,"ts":"2026-06-01T00:00:00Z","project":"p","event":"token_usage","side":"review","issue":1,"agent":"claude","total_tokens":1000}
{"schema_version":1,"ts":"2026-06-02T00:00:00Z","project":"p","event":"merge","result":"success","issue":2,"pr":102}
{"schema_version":1,"ts":"2026-06-02T00:00:00Z","project":"p","event":"credit_usage","side":"dev","issue":2,"agent":"kiro","run_id":"r2","credits":12.10}
{"schema_version":1,"ts":"2026-06-02T00:00:00Z","project":"p","event":"token_usage","side":"review","issue":2,"agent":"claude","total_tokens":2000}
{"schema_version":1,"ts":"2026-06-03T00:00:00Z","project":"p","event":"merge","result":"success","issue":3,"pr":103}
{"schema_version":1,"ts":"2026-06-03T00:00:00Z","project":"p","event":"credit_usage","side":"dev","issue":3,"agent":"kiro","run_id":"r3","credits":20.00}
{"schema_version":1,"ts":"2026-06-03T00:00:00Z","project":"p","event":"token_usage","side":"review","issue":3,"agent":"claude","total_tokens":3000}
{"schema_version":1,"ts":"2026-06-04T00:00:00Z","project":"p","event":"merge","result":"success","issue":4,"pr":104}
{"schema_version":1,"ts":"2026-06-04T00:00:00Z","project":"p","event":"token_usage","side":"review","issue":4,"agent":"claude","total_tokens":4000}
EOF
ROUT="$(bash "$REPORT" --file "$RFIX" 2>&1)"
RNORM="$(printf '%s\n' "$ROUT" | sed -E 's/[[:space:]]+/ /g')"
assert_contains "TC-KCREDIT-040 4 merged, 3 with credit data" \
  "merged PRs: 4; with credit data: 3" "$ROUT"
assert_contains "TC-KCREDIT-040 avg/p50/p90 use two decimals" \
  "avg=14.92 credits p50=12.65 p90=20.00" "$RNORM"
assert_contains "TC-KCREDIT-040 token lines keep their exact text" \
  "avg=2500 tokens p50=2000 p90=4000" "$RNORM"

echo ""
echo "Results: ${PASS} passed, ${FAIL} failed"
[[ $FAIL -eq 0 ]] || exit 1