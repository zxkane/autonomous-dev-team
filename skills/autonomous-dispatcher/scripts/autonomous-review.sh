#!/bin/bash
# autonomous-review.sh — Wrapper for autonomous review agent tasks.
#
# Reviews a PR linked to an issue, then either merges (pass) or sends back (fail).
# Uses a lighter model by default to avoid quota contention with dev tasks.
# Called by dispatcher via SSM or manually.
#
# Usage:
#   scripts/autonomous-review.sh --issue <number>
#
# Exit codes:
#   0 — Review completed (pass or fail)
#   1 — Review process error

set -euo pipefail

# [INV-65] Two-dir resolution. SCRIPT_DIR (the conf dir) is the dirname of the
# UNRESOLVED ${BASH_SOURCE[0]:-$0} so a project-side symlink at
# <project>/scripts/autonomous-review.sh keeps it pointed at the project's
# scripts/ — lib-agent.sh's load_autonomous_conf then finds autonomous.conf
# via tier-2 (same dir) [INV-14]. LIB_DIR is the dirname of the REAL path
# (readlink -f) so the dozen sibling lib-review-*.sh source from the skill
# tree regardless of whether the project symlinks each one — kills the
# missing-lib-symlink crash class (#227, the drift sibling of #153). On a real
# (non-symlink) invocation the two are identical.
_SELF="${BASH_SOURCE[0]:-$0}"
SCRIPT_DIR="$(cd "$(dirname "$_SELF")" && pwd)"
LIB_DIR="$(cd "$(dirname "$(readlink -f "$_SELF")")" && pwd)"
# Hand the project-side conf dir to the sourced libs: their own BASH_SOURCE now
# points into the skill tree (we source via LIB_DIR), so they cannot recover the
# project's scripts/ on their own. AUTONOMOUS_CONF_DIR keeps their conf lookup
# (and lib-auth's project-side `gh` wrapper) anchored on the project [INV-65].
export AUTONOMOUS_CONF_DIR="$SCRIPT_DIR"
# [INV-72] Operator error envelope. Sourced FIRST (self-contained, only needs
# jq) so lib-agent.sh's own startup config guards (INV-38) can call it.
source "${LIB_DIR}/lib-error.sh"
source "${LIB_DIR}/lib-agent.sh"
source "${LIB_DIR}/lib-auth.sh"
source "${LIB_DIR}/lib-session-knowledge.sh"
# [#421] provider_prompt_fragment — sourced BEFORE lib-review-bots.sh, whose
# render_bot_review_section() calls it, and before build_review_prompt's own
# call sites below. Every call site renders load-bearing agent instruction
# text, so sourced UNGUARDED (a missing lib must crash the wrapper loudly).
# shellcheck source=lib-provider-prompts.sh
source "${LIB_DIR}/lib-provider-prompts.sh"
# shellcheck source=lib-review-bots.sh
source "${LIB_DIR}/lib-review-bots.sh"
# shellcheck source=lib-review-verdict.sh
source "${LIB_DIR}/lib-review-verdict.sh"
# shellcheck source=lib-review-disposition.sh
# INV-147: strict HEAD-bound pre-fan-out disposition evidence shared with the
# dispatcher. lib-review-mergeable.sh consumes the renderer for required writes.
source "${LIB_DIR}/lib-review-disposition.sh"
# shellcheck source=lib-review-aggregate.sh
# INV-40 (#166): unanimous-PASS aggregation over multiple verdict-reaching
# agents. Inert for the single-agent default; only consumed when
# AGENT_REVIEW_AGENTS lists more than one CLI.
source "${LIB_DIR}/lib-review-aggregate.sh"
# shellcheck source=lib-review-resolve.sh
# INV-41 (#168): per-agent model / extra-args resolution for the fan-out.
# Inert for the all-unset default (resolves to the shared AGENT_REVIEW_MODEL /
# AGENT_REVIEW_EXTRA_ARGS); only diverges when a per-agent
# AGENT_REVIEW_MODEL_<AGENT> / AGENT_REVIEW_EXTRA_ARGS_<AGENT> key is set.
source "${LIB_DIR}/lib-review-resolve.sh"
# shellcheck source=lib-review-poll.sh
# INV-43 (#172): command-mode-aware verdict-poll budget. The verdict poll loop
# below scales its attempt count with E2E_COMMAND_TIMEOUT_SECONDS when
# E2E_MODE=command, so a review agent that faithfully runs the (slow)
# command-mode E2E is not dropped as `unavailable` for taking as long as the
# E2E it was asked to run. Inert (legacy 30 s window) for every non-command mode.
source "${LIB_DIR}/lib-review-poll.sh"
# shellcheck source=lib-review-mergeable.sh
# INV-44 (#176): wrapper-enforced mergeable hard gate. After verdict
# aggregation and before acting on a PASS, the wrapper re-checks the PR's
# `mergeable` status; a CONFLICTING (or persistently-UNKNOWN) PR can never reach
# `approved`, regardless of whether the review agent ran its Step-0 pre-review
# rebase prompt. The library owns the classifiers, bounded provider polling,
# HEAD validation, and canonical conflict writes; this wrapper selects the
# preflight and post-fan-out phases. The post-fan-out gate remains inert on FAIL.
source "${LIB_DIR}/lib-review-mergeable.sh"
# shellcheck source=lib-review-ci-rollup.sh
# INV-134 (#489): reviewed-HEAD CI-rollup hard gate. Runs immediately after
# the INV-44 mergeable gate, before the `passed` trailer / chp_approve — a
# red API-visible check on the reviewed HEAD can never reach `approved`.
# SIBLING of the E2E (INV-46) and mergeable (INV-44) gates, NOT a
# replacement for either: chp_ci_status's SKIPPED→pending mapping (used for
# green-corroboration elsewhere) stays untouched. _classify_ci_rollup_gate
# is the pure decision half; the chp_ci_rollup verb call + head-pinning +
# bounded-wait loop stay in the wrapper.
source "${LIB_DIR}/lib-review-ci-rollup.sh"
# shellcheck source=lib-code-host.sh
# [INV-87] (#282): Code-Host Provider dispatch. The mergeable / approve / merge
# leaves below — and submit_request_changes (lib-review-request-changes.sh) — route
# their innermost `gh pr *` primitive through the `chp_*` shims
# (`chp_<verb>` → `chp_${CODE_HOST}_<verb>`). The INV-44/INV-54 classifiers
# (lib-review-mergeable.sh) and the INV-52/INV-79 wrapper-owns-approve/merge
# ownership are UNCHANGED — only the gh leaf moves. Guarded + idempotent.
source "${LIB_DIR}/lib-code-host.sh"
# shellcheck source=lib-review-e2e.sh
# INV-46 (#182): run E2E ONCE in a dedicated lane, sequentially, BEFORE the
# review fan-out — not once per fan-out review agent. The command-mode lane is a
# pure shell subshell (setsid+timeout, token-free); browser-mode stays ONE
# LLM-driven lane. _classify_e2e_gate is the pure dual-signal decision; the lane
# helpers (_run_command_e2e_lane / _fetch_sha_evidence) live there so they are
# unit-testable in isolation. Inert when E2E_MODE=none.
source "${LIB_DIR}/lib-review-e2e.sh"
# shellcheck source=lib-review-severity.sh
# Issue #449 (R1): severity-aware blocking ratchet. shouldBlockFinding +
# severity-tag extraction, consumed by the pre-aggregation filter below.
source "${LIB_DIR}/lib-review-severity.sh"
# shellcheck source=lib-review-round.sh
# Issue #449 (R1): the review-round counter feeding the ratchet, independent
# of REVIEW_RETRY_LIMIT and INV-105's dev-resume-round counter.
source "${LIB_DIR}/lib-review-round.sh"
# shellcheck source=lib-review-cap.sh
# Issue #449 (R2): INV-127 review-round-cap escalation breaker.
source "${LIB_DIR}/lib-review-cap.sh"
# shellcheck source=lib-review-unavailable-cap.sh
# INV-144 (#525): independent consecutive all-unavailable review breaker.
source "${LIB_DIR}/lib-review-unavailable-cap.sh"
# shellcheck source=lib-review-codex.sh
# INV-62 (#218): codex-specific review path. The codex review member runs the
# purpose-built `codex review "<prompt>"` subcommand (_run_codex_review) — natively
# multi-step, auto-scopes the diff to the PR merge target — instead of `codex exec`
# + the old resume loop (#189 INV-51) / JSONL verdict parser (#198 INV-53) /
# inline-diff prompt (INV-55), all of which only existed to work around single-turn
# `codex exec`. The wrapper parses codex review's stdout (`[P1]` → FAIL) as a
# verdict fallback and posts on codex's behalf if codex did not self-post. Only the
# codex fan-out branch calls these; every other CLI keeps the bare run_agent path.
# The codex DEV path (run_agent/resume_agent) stays on `codex exec`, unchanged.
source "${LIB_DIR}/lib-review-codex.sh"
# shellcheck source=lib-review-agy.sh
# INV-58 (#205): agy (Antigravity CLI) quota/auth drop-reason detector. When an
# agy fan-out member hits the consumer quota wall (429 RESOURCE_EXHAUSTED,
# "Individual quota reached") or an auth failure, agy exits rc 0 with empty
# stdout and posts no verdict, so the wrapper drops it as an opaque `unavailable`
# (INV-40). _classify_agy_drop_reason scrapes agy's own --log-file for the 429 /
# auth signal so the wrapper can surface a distinct, actionable reason (with the
# "Resets in <dur>" recovery window) in the WARN log + the dropped-agent comment.
# Observability only — does NOT change the INV-40 vote (a quota agy stays dropped,
# not a deciding FAIL). Inert unless a fan-out agent is agy AND it was dropped.
source "${LIB_DIR}/lib-review-agy.sh"
# shellcheck source=lib-review-smoke.sh
# INV-64 (#224): pre-fan-out agent-smoke gate (Phase A.5). After the INV-46 E2E
# lane and before the fan-out, smoke every REVIEW_AGENTS_LIST member via
# smoke_agent (INV-63, #222) and apply three-state semantics: PASS proceeds,
# UNAVAILABLE drops the member from the vote (existing INV-40 machinery), FAIL
# aborts the whole review loudly (operator-side config breakage, not a PR defect).
# Default-off (REVIEW_SMOKE_ENABLED=false) → the Phase A.5 block is not entered
# and the wrapper is byte-for-byte unchanged. _classify_smoke_gate /
# _classify_smoke_state / _smoke_evidence_reason are the pure decision halves;
# the parallel-subshell orchestration stays in the wrapper (it owns
# REVIEW_AGENTS_LIST + the resolvers). Inert when REVIEW_SMOKE_ENABLED!=true.
# [INV-65] sourced from the real skill tree via LIB_DIR (no project symlink).
source "${LIB_DIR}/lib-review-smoke.sh"
# shellcheck source=lib-review-kiro.sh
# INV-61 (#215): kiro (Kiro CLI) auth/login-failure drop-reason detector. When a
# kiro fan-out member has an expired OAuth/login token on the execution host, the
# CLI tries to open a browser for device-flow re-auth — impossible in the headless
# SSM-spawned shell — so it exits at launch with no verdict and the wrapper drops
# it as an opaque `unavailable` (INV-40). _classify_kiro_drop_reason scrapes kiro's
# OWN generic per-agent log for the browser/login signal so the wrapper can surface
# a distinct, actionable reason (naming `kiro-cli login --use-device-flow`) in the
# WARN log + the dropped-agent comment. The kiro-shaped sibling of INV-58 (agy
# quota) / INV-59 (codex stream-error). Observability only — does NOT change the
# INV-40 vote (an auth-failed kiro stays dropped, not a deciding FAIL). Inert
# unless a fan-out agent is kiro AND it was dropped.
source "${LIB_DIR}/lib-review-kiro.sh"
# shellcheck source=lib-review-postfail.sh
# INV-69 (#247): CLI-AGNOSTIC post-failed verdict drop-reason detector. Every
# review CLI posts its verdict through the SAME deterministic helper post-verdict.sh
# (INV-56). When that helper's `gh issue comment` returns non-zero it exits 1 — but
# it runs INSIDE the agent's session, so the wrapper never sees that exit; a verdict
# whose post failed at `gh` time collapses into the same opaque `unavailable`
# (INV-40) as an agent that never reviewed. post-verdict.sh now drops a session-keyed
# breadcrumb (verdict-postfail-<session_id> under pid_dir_for_project()) on a failed
# post; _classify_postfail_drop_reason reconstructs that path from the agent's own
# session id so the wrapper can surface a distinct, actionable `post-failed` reason.
# CLI-agnostic — keys on a session id, not a per-CLI log — so it is evaluated FIRST,
# before the per-CLI agy/codex/kiro scrapers (a confirmed post failure is the most
# specific cause). Both helpers ALWAYS `return 0` (lib-review-postfail.sh). Observability
# only — does NOT change the INV-40 vote (a post-failed agent stays dropped, not a
# deciding FAIL). [INV-65] sourced from the real skill tree via LIB_DIR (no project
# symlink).
source "${LIB_DIR}/lib-review-postfail.sh"
# shellcheck source=lib-review-artifact.sh
# INV-78 (#233): the verdict-artifact channel. Each review agent writes its
# verdict as a schema-validated JSON file (the #229 verdict-artifact.schema.json)
# to the per-agent path the wrapper provisions (_verdict_artifact_path); the
# wrapper reads + validates it FIRST (_classify_verdict_artifact → valid /
# malformed / absent, §4.3) and only falls back to comment scraping — with a
# logged `verdict-source=comment-fallback` marker — when no artifact landed. An
# artifact has no actor ambiguity and no propagation lag, and a malformed artifact
# is a LOUD, distinct state (an error envelope, never a silent absent — Clause V1).
# This moves the verdict CHANNEL, not the absence model: a no-artifact agent keeps
# today's bounded-retry/drop semantics via the comment fallback + post-window
# sweep. [INV-65] sourced from the real skill tree via LIB_DIR (no project symlink).
source "${LIB_DIR}/lib-review-artifact.sh"
# shellcheck source=lib-review-claude.sh
# Claude review-lane verdict delivery: narrow auto-mode grants for the wrapper's
# per-run directories and deterministic helper scripts, plus the session-bound
# stream-json final-text fallback. Inert for dev launches and non-Claude members.
source "${LIB_DIR}/lib-review-claude.sh"
# shellcheck source=lib-review-permmode.sh
# Review-startup guard for Claude fleets that have no wrapper-provided
# unattended verdict-reporting path. The decision/fingerprint helpers are pure;
# config resolution and issue-comment I/O remain in this wrapper because the
# effective fleet exists only after the AGENT_REVIEW_CMD rebind below.
source "${LIB_DIR}/lib-review-permmode.sh"
# shellcheck source=lib-review-classify.sh
# INV-92 (#298): per-finding actionability classification — the deterministic
# protected-paths matcher + token-scope probe + the aggregate dev-actionability
# derivation the wrapper folds into the verdict trailer. Pure config-var probes
# (no API, no sidecar). [INV-65] sourced from the real skill tree via LIB_DIR.
source "${LIB_DIR}/lib-review-classify.sh"
# shellcheck source=lib-review-diffcap.sh
# INV-124 (#452): PR-diff-size (over-reach) soft signal — the deterministic
# threshold-comparison + prompt-note pure functions. No I/O here; the
# provider-seam read (chp_pr_diffstat) and metrics_emit call stay wrapper-side.
source "${LIB_DIR}/lib-review-diffcap.sh"
# shellcheck source=lib-review-request-changes.sh
# INV-52 (#193): the wrapper OWNS the GitHub-native PR review action — `--approve`
# on a PASS and `--request-changes` on a SUBSTANTIVE FAIL — so the PR's
# `reviewDecision` reflects the blocking verdict (CHANGES_REQUESTED) for humans,
# branch protection, the dispatcher, and the dev-resume agent. submit_request_changes
# is the FAIL-side helper (best-effort, always returns 0 so a 403/transient can't
# strand the issue). The review AGENT posts verdict comments only and never runs
# `gh pr review`/`gh pr merge` itself. Inert on the PASS path.
source "${LIB_DIR}/lib-review-request-changes.sh"
# shellcheck source=lib-pr-linkage.sh
# INV-86 (#277): authoritative PR↔issue resolution. The PR-discovery block below
# binds the issue to the PR that *closes* it (GitHub's parsed
# `closingIssuesReferences`) via resolve_pr_for_issue, NOT to any open PR whose
# body merely mentions `#N` (which bound the review to a cross-referencing
# sibling PR and submitted REQUEST_CHANGES against a foreign PR). verify_pr_closes_issue
# is the hard linkage guard asserted before the resolved PR is handed downstream
# to any mutation (request-changes / approve / merge / label flip). Lives in its
# own lib so the dispatcher (lib-dispatch.sh::fetch_pr_for_issue) resolves PRs
# identically. [INV-65] sourced from the real skill tree via LIB_DIR.
source "${LIB_DIR}/lib-pr-linkage.sh"
# shellcheck source=lib-review-resolve-author.sh
# [#495] resolve_pr_author_mention — PR-scoped escalation-comment mention
# target (bot-detection + HUMAN_ESCALATION_LOGIN/REPO_OWNER fallback). Lives
# in its own lib so the dispatcher (lib-dispatch.sh) resolves the SAME target
# identically. [INV-65] sourced from the real skill tree via LIB_DIR.
source "${LIB_DIR}/lib-review-resolve-author.sh"
# [INV-70] Observe-only metrics emitter. Sourced from LIB_DIR (skill tree);
# provides metrics_emit/metrics_dir. Guarded so a load failure never aborts the
# review wrapper.
# shellcheck source=lib-metrics.sh
source "${LIB_DIR}/lib-metrics.sh" 2>/dev/null || true
# [INV-81] Observe-only run-artifacts: durable per-run dir + run-id threading +
# comment footer + per-agent drop recording. Same best-effort contract as
# lib-metrics — a load failure never aborts the review wrapper.
# shellcheck source=lib-run-artifacts.sh
source "${LIB_DIR}/lib-run-artifacts.sh" 2>/dev/null || true
# [INV-109] Lane identity + durable registry (Lane-GC PR-2). Guarded — every
# lane_* call site below is declare -F-gated, so a load failure degrades to
# "no lane registry this run" rather than aborting the review wrapper.
# shellcheck source=lib-lane.sh
source "${LIB_DIR}/lib-lane.sh" 2>/dev/null || true
# [INV-87]/[INV-89] Issue-Tracker Provider dispatch. The review wrapper's own
# issue-level machine markers (verdict/progress/diagnostic comments) post through
# itp_post_comment (the marker_channel choke-point), so a non-GitHub / text-channel
# provider routes them through the seam too. lib-review-e2e.sh self-sources this lib,
# but source it explicitly here so the verbs do not depend on that side effect or on
# source ordering. Guarded + idempotent (the shims/.caps reader guard redefinition).
if ! declare -F itp_post_comment >/dev/null 2>&1; then
  # shellcheck source=lib-issue-provider.sh
  source "${LIB_DIR}/lib-issue-provider.sh"
fi
# [INV-140] Durable terminal-intent cleanup override. Load-bearing on the
# crash path; an empty intent read delegates the original reviewing ->
# pending-dev transition unchanged.
# shellcheck source=lib-terminal-control.sh
source "${LIB_DIR}/lib-terminal-control.sh"
# [INV-141] Strict token accounting and post-run budget decisions.
# shellcheck source=lib-accounting.sh
source "${LIB_DIR}/lib-accounting.sh"
# shellcheck source=lib-token-budget.sh
source "${LIB_DIR}/lib-token-budget.sh"
# [INV-142] Adapter-aware per-member turn observation and fan-out control.
# shellcheck source=lib-turn-limit.sh
source "${LIB_DIR}/lib-turn-limit.sh"
# Per-side AGENT_CMD override (INV-37). See autonomous-dev.sh for the
# matching dev-side override. Together they let one project run dev
# and review on different agent CLIs (e.g. claude for dev, agy for
# review). Default (no operator override) is byte-for-byte unchanged.
#
# MUST come AFTER `source lib-auth.sh` — lib-auth.sh transitively sources
# lib-config.sh::load_autonomous_conf which re-sources autonomous.conf,
# and conf's unconditional `AGENT_CMD="claude"` line would otherwise
# overwrite this rebind. Same ordering is applied in autonomous-dev.sh.
AGENT_CMD="$AGENT_REVIEW_CMD"
# Per-side AGENT_LAUNCHER override (INV-38). Mirrors the dev-side
# rebind in autonomous-dev.sh. Default (operator hasn't set
# AGENT_REVIEW_LAUNCHER) is byte-identical to AGENT_LAUNCHER.
AGENT_LAUNCHER_ARGV=("${AGENT_REVIEW_LAUNCHER_ARGV[@]}")
# Internal turn-control context is invocation-owned. Never trust values inherited
# from an operator shell or a previous nested wrapper.
TURN_CONTROL_FILE=""
TURN_CONTROL_FANOUT_TRIP_FILE=""
TURN_CONTROL_OBSERVE_ACTIVE=0
TURN_CONTROL_HARD_ACTIVE=0
export TURN_CONTROL_FILE TURN_CONTROL_FANOUT_TRIP_FILE
export TURN_CONTROL_OBSERVE_ACTIVE TURN_CONTROL_HARD_ACTIVE

# Per-side review wall-clock timeout (INV-48, #185). AGENT_TIMEOUT (INV-13,
# default 4h) is shared by dev and review; a silently-hung review CLI holds a
# wrapper PID slot for the full 4h. Cap the REVIEW side at 1h by default
# (operator-overridable via AGENT_REVIEW_TIMEOUT) so a hung review CLI is reaped
# ~3h sooner. The dev side (autonomous-dev.sh) is untouched and keeps 4h.
#
# MUST come AFTER `source lib-auth.sh` (same reason as the AGENT_CMD rebind
# above): lib-auth.sh re-sources the conf, whose unconditional `AGENT_TIMEOUT="4h"`
# would otherwise clobber this rebind. _run_with_timeout reads the LIVE
# AGENT_TIMEOUT at call time (lib-agent.sh), and agy reads it via
# `--print-timeout "$AGENT_TIMEOUT"`, so rebinding here applies to every review
# fan-out agent with no change to lib-agent.sh's invocation sites.
#
# Capture the original (conf) value FIRST — it is the default for the browser-E2E
# cap below (a slow preview deploy must not be killed at the aggressive 1h review
# cap). E2E_BROWSER_TIMEOUT_SECONDS is symmetric with command-mode's
# E2E_COMMAND_TIMEOUT_SECONDS; the browser lane (one run_agent LLM lane, INV-46
# Phase A) rebinds AGENT_TIMEOUT to it locally and restores afterward.
#
# Capture the RAW operator-supplied E2E_BROWSER_TIMEOUT_SECONDS before folding in
# the default — startup validation below validates the RAW value, NOT the resolved
# default. The default is `_ORIG_AGENT_TIMEOUT` (the conf's AGENT_TIMEOUT), which
# the dev side accepts UNVALIDATED; GNU `timeout` also accepts fractional /
# `infinity` durations that _is_positive_timeout_value rejects, so validating the
# resolved default would crash the review wrapper on a conf the dev side runs fine
# (e.g. AGENT_TIMEOUT="1.5h"). Validate only what the operator opted into.
# AGENT_REVIEW_TIMEOUT needs no raw-capture: line below leaves it unmodified.
_ORIG_AGENT_TIMEOUT="$AGENT_TIMEOUT"
_E2E_BROWSER_TIMEOUT_RAW="${E2E_BROWSER_TIMEOUT_SECONDS:-}"
AGENT_TIMEOUT="${AGENT_REVIEW_TIMEOUT:-1h}"
E2E_BROWSER_TIMEOUT_SECONDS="${E2E_BROWSER_TIMEOUT_SECONDS:-$_ORIG_AGENT_TIMEOUT}"

# Multi-agent review fan-out list (INV-40, #166). AGENT_REVIEW_AGENTS is a
# space-separated list of verdict-reaching CLIs (e.g. "agy kiro"). When
# empty/unset, REVIEW_AGENTS_LIST collapses to ("$AGENT_CMD") — exactly one
# element equal to the already-rebound per-side review CLI ($AGENT_REVIEW_CMD)
# — so the N=1 path is byte-for-byte the legacy single-agent behavior.
#
# This is DISTINCT from REVIEW_BOTS: REVIEW_BOTS triggers external GitHub
# bots (/q review, /codex review) whose comments are read as INPUT by the
# verdict agent(s); AGENT_REVIEW_AGENTS runs N independent verdict-reaching
# agents and gates the merge on their unanimous agreement.
declare -a REVIEW_AGENTS_LIST
# shellcheck disable=SC2206 # intentional word-splitting of the space-separated list
REVIEW_AGENTS_LIST=(${AGENT_REVIEW_AGENTS:-})
# Collapse empty OR whitespace-only AGENT_REVIEW_AGENTS to the N=1 default.
# Word-splitting a value of only spaces yields a zero-length array, so guard
# on the resolved element count (not just `-n`) — that keeps the N=1 path
# byte-for-byte legacy even for a stray `AGENT_REVIEW_AGENTS=" "`.
if [[ ${#REVIEW_AGENTS_LIST[@]} -eq 0 ]]; then
  REVIEW_AGENTS_LIST=("$AGENT_CMD")
fi

# [INV-72] Early, non-destructive scan for `--issue <N>` so the config
# validations below can surface their envelope ON THE ISSUE (not just a
# dispatcher-alert) when the wrapper was launched for one. The authoritative
# arg-parse loop further down stays the single source of truth for usage errors
# / --validate-config-only / unknown options; this only pre-populates the issue
# context for surfacing. `-` (dispatcher-alert sentinel) when no valid --issue.
ISSUE_NUMBER="$(error_peek_issue_arg "$@")"

# [INV-81] Provision the durable per-run artifact dir + mint RUN_ID AS EARLY AS
# POSSIBLE — BEFORE the config/auth/E2E/PID error_surface calls below — so a
# startup-failure error-envelope comment carries the run-id footer + has a durable
# run dir (#235 review [P1]). Conf is already loaded (lib-agent.sh sourced it), so
# PROJECT_ID is known here unless it is the missing key — then run_artifacts_init
# no-ops (mint needs PROJECT_ID) and that single `ADT_CFG_MISSING_KEY` envelope has
# no run dir to point at, which is correct. Guarded on a numeric peeked issue so the
# `-` dispatcher-alert sentinel never mints a bogus run-id. The tee + wrapper_start
# further down reuse this RUN_DIR/RUN_ID. (Moved here from after PID setup — #235 review.)
# Set LOG_FILE first (only needs PROJECT_ID + ISSUE_NUMBER) so the run-dir's
# meta.json `log_pointer` + run.log `tmp-log:` first-line pointer are accurate; the
# canonical assignment later is byte-identical (harmless idempotent re-set).
if [[ "$ISSUE_NUMBER" =~ ^[0-9]+$ ]] && declare -F run_artifacts_init >/dev/null 2>&1; then
  LOG_FILE="/tmp/agent-${PROJECT_ID:-}-review-${ISSUE_NUMBER}.log"
  run_artifacts_init review "${ISSUE_NUMBER}" || true
fi

# Validate required config (loaded by lib-agent.sh from autonomous.conf).
# [INV-72] config-class failure → surface on the issue when known, else
# dispatcher-alert. NOTE: this runs before setup_github_auth, so the gh proxy
# may not be ready yet — error_surface degrades to log-only in that case.
for _req in PROJECT_ID REPO REPO_OWNER REPO_NAME PROJECT_DIR; do
  if [[ -z "${!_req:-}" ]]; then
    error_surface "$ISSUE_NUMBER" ADT_CFG_MISSING_KEY \
      "Required autonomous.conf key '${_req}' is unset (review wrapper)" \
      "${_req} is empty/unset in the project's scripts/autonomous.conf" \
      "Set ${_req} in scripts/autonomous.conf (see autonomous.conf.example), then re-dispatch" \
      "docs/pipeline/errors.md#configuration-class-class-config"
    echo "Error: Set ${_req} in autonomous.conf" >&2
    exit 1
  fi
done

# [INV-141] Refuse malformed budget configuration and hard-mode adapters that
# cannot produce metrics_parse_tokens usage before auth setup, E2E, smoke, or
# review fan-out can launch. This path performs no label mutation; a corrected
# configuration is retried by the next dispatcher tick.
token_budget_validate_config || exit 1
turn_limit_validate_config review || exit 1
if token_budget_enabled && [[ "$(token_budget_effective_mode)" == "hard" ]]; then
  for _budget_agent in "${REVIEW_AGENTS_LIST[@]}"; do
    if ! token_budget_adapter_accountable "$_budget_agent"; then
      echo "token-budget: adapter '${_budget_agent}' has no accountable usage format; hard mode refuses the review launch" >&2
      exit 1
    fi
  done
fi

# [INV-142] The execution host validates every configured verdict member before
# E2E, smoke, or fan-out work. Browser-E2E and smoke remain outside turn control.
TURN_REVIEW_ENABLED=false
TURN_REVIEW_LIMIT=""
TURN_REVIEW_MODE="disabled"
declare -A TURN_REVIEW_ADAPTER_VERSIONS=()
if turn_limit_enabled review; then
  : "turn-control-branch: B063"
  for _turn_review_agent in "${REVIEW_AGENTS_LIST[@]}"; do
    if [[ -z "${TURN_REVIEW_ADAPTER_VERSIONS[$_turn_review_agent]+set}" ]]; then
      _turn_probe_saved_launcher=("${AGENT_LAUNCHER_ARGV[@]}")
      _bind_review_agent_launcher_argv "$_turn_review_agent" \
        "turn-capability probe"
      turn_limit_validate_launches \
        "$_turn_review_agent" review review-member || {
          AGENT_LAUNCHER_ARGV=("${_turn_probe_saved_launcher[@]}")
          exit 1
        }
      TURN_REVIEW_ADAPTER_VERSIONS["$_turn_review_agent"]="$TURN_LIMIT_ADAPTER_VERSION"
      AGENT_LAUNCHER_ARGV=("${_turn_probe_saved_launcher[@]}")
    fi
  done
  unset _turn_review_agent
  unset _turn_probe_saved_launcher
  TURN_REVIEW_LIMIT="$(turn_limit_effective_limit review)"
  TURN_REVIEW_MODE="$(turn_limit_effective_mode review)"
  TURN_REVIEW_ENABLED=true
fi

# Resolve + export the effective base branch ONCE, right after conf is loaded
# (issue #478, [INV-131]). `export` so the agent CLI subprocess (and its
# hooks — check-rebase-before-push.sh / verify-completion.sh) inherit it.
# resolve_base_branch (lib-config.sh) implements the BASE_BRANCH →
# DEFAULT_BRANCH (deprecated) → "main" chain + validation; with neither var
# set this echoes "main" with no stderr output (byte-identical default).
BASE_BRANCH="$(resolve_base_branch)"
export BASE_BRANCH
# NOTE: `log()` is not defined until later in the file — bare `echo >&2`
# (matching its format) so logging the resolved value can't abort the
# wrapper under `set -e` before `log` exists.
if [[ "$BASE_BRANCH" != "main" ]]; then
  echo "[autonomous-review] $(date -u +%H:%M:%S) Effective base branch: ${BASE_BRANCH}" >&2
fi

# [INV-148] Export the project anchor for block-push-to-main.sh — see the
# matching block in autonomous-dev.sh for why the hook cannot anchor on its own
# cwd. Both wrappers export it so a review session that pushes (e.g. a conflict
# rebase) evaluates the same destination comparison as a dev session.
export AUTONOMOUS_PROJECT_DIR="$PROJECT_DIR"
if [[ -n "${PUSH_ALLOWED_REMOTE_URLS:-}" ]]; then
  export PUSH_ALLOWED_REMOTE_URLS
fi

# Validate REVIEW_BOTS at startup so a typo (e.g. REVIEW_BOTS="q codx")
# fails fast with a clear error instead of silently dropping the bot.
# Empty REVIEW_BOTS is allowed — the bot-review section is omitted from
# the prompt entirely and the review agent proceeds without bot
# enforcement.
if ! REVIEW_BOTS_VALIDATED=$(parse_review_bots "${REVIEW_BOTS:-}"); then
  # [INV-72] config-class failure → surface on the issue when known (runs before
  # setup_github_auth, so may degrade to log-only if the proxy isn't ready).
  error_surface "$ISSUE_NUMBER" ADT_CFG_REVIEW_BOTS_INVALID \
    "REVIEW_BOTS contains an unrecognized bot short-name (review wrapper)" \
    "A REVIEW_BOTS token is not a known bot short-name (q / codex / claude / a configured custom bot)" \
    "Fix REVIEW_BOTS in scripts/autonomous.conf to a space-separated list of known bot short-names (or empty), then re-dispatch" \
    "docs/pipeline/errors.md#configuration-class-class-config"
  exit 1
fi

# [INV-87]/§4.2 review_bots capability gate (#282 review [P1]): slash-command
# review-bot triggers are only meaningful when the code host has a custom-slash
# registry. On a `review_bots=0` backend (e.g. GitLab; the degraded fake fixture)
# chp_trigger_bot is a no-op, so the bots can NEVER review — telling the agent (in
# the prompt) to trigger/wait for them would FAIL or REQUEUE an otherwise-clean
# review forever. Blank the effective bot set at the SOURCE so EVERY consumer
# suppresses bot enforcement uniformly: the prompt's `render_bot_review_section`
# (emits nothing) and its Step-8 line (prints the "disabled" note), the
# `bot_trigger_allowlist` broker feed (nothing brokered), and the wrapper-side
# mandatory-bot-review wait gate (guard fails). GitHub (review_bots=1) keeps the
# configured set verbatim. The cap reader degrades to "1" when chp_caps is
# unavailable, so a lib-load failure leaves the legacy path intact. (This is the
# prompt-side half the wrapper-side gate alone missed — #282 review round 3.)
if [[ -n "$REVIEW_BOTS_VALIDATED" ]] && declare -F chp_caps >/dev/null 2>&1 \
   && [[ "$(chp_caps review_bots 2>/dev/null || echo 1)" != "1" ]]; then
  # NOTE: `log()` is not defined until later in the file, so this runs at top
  # level under `set -euo pipefail` BEFORE it exists — use a bare `echo >&2`
  # (matching log()'s format) so a missing `log` can't `command not found` →
  # abort the wrapper.
  echo "[autonomous-review] Code host review_bots=0 — disabling bot-review enforcement (REVIEW_BOTS='${REVIEW_BOTS_VALIDATED}' has no effect: the backend has no slash-command registry, so the prompt's bot-review section, the trigger broker, and the post-run wait are all suppressed)." >&2
  REVIEW_BOTS_VALIDATED=""
fi

# ---------------------------------------------------------------------------
# [INV-109] Lane identity + atomic registry mint (Lane-GC PR-2).
#
# MUST run BEFORE setup_github_auth below — the token daemon it spawns is one
# of the two background-child classes the invariant explicitly names ("before
# ANY background child is spawned, including token daemons at
# lib-auth.sh:128,:255-258, heartbeat, and pre-agent utilities"). PROJECT_ID is
# guaranteed non-empty here (the required-config loop above already validated
# it). Guarded on lane_mint existing so a lib-lane.sh source failure above
# degrades to "no registry" rather than aborting the wrapper.
# ---------------------------------------------------------------------------
ADT_LANE_DIR=""
if declare -F lane_mint >/dev/null 2>&1; then
  ADT_LANE_ID="$(lane_mint "$PROJECT_ID" review "$ISSUE_NUMBER")"
  ADT_LANE_DIR="$(lane_install "$PROJECT_ID" "$ADT_LANE_ID" "$PROJECT_DIR")" || ADT_LANE_DIR=""
  if [[ -n "$ADT_LANE_DIR" ]]; then
    export ADT_LANE_ID ADT_LANE_DIR
  else
    # NOTE: `log()` is not defined until later in the file — bare `echo >&2`
    # (matching its format) so a missing `log` can't abort the wrapper.
    echo "[autonomous-review] WARNING: lane_install failed — proceeding without a lane registry entry for this run (review-side reap/tagging degrades to the pre-Lane-GC behavior)." >&2
  fi
fi

# ---------------------------------------------------------------------------
# [Lane-GC PR-5 / INV-118] Guardian sidecar install (design §4-C3). Same
# contract as the dev side (autonomous-dev.sh) — see that file's comment
# block for the full install-order rationale and the setsid-degradation
# decision. Kept byte-for-byte structurally identical between both wrappers
# so a future doc/test change to one obviously applies to the other.
# ---------------------------------------------------------------------------
ADT_GUARD_FD=""
if [[ -n "$ADT_LANE_DIR" ]]; then
  if ! command -v setsid >/dev/null 2>&1; then
    echo "[autonomous-review] ERROR: setsid (util-linux) is missing — the guardian sidecar cannot be installed for this run. On macOS: brew install util-linux. Proceeding WITHOUT a guardian; the periodic GC (adt-gc.sh) remains the backstop reaper for this lane (degraded but not a hard abort)." >&2
  elif ! mkfifo "${ADT_LANE_DIR}/guard.fifo" 2>/dev/null; then
    echo "[autonomous-review] WARNING: mkfifo failed for the guardian's FIFO — proceeding without a guardian for this run (GC remains the backstop)." >&2
  else
    exec {ADT_GUARD_FD}<>"${ADT_LANE_DIR}/guard.fifo"
    export ADT_GUARD_FD
    setsid bash -c '[[ -n "${ADT_GUARD_FD:-}" ]] && exec {ADT_GUARD_FD}>&-; exec bash "$1" --lane-dir "$2"' \
      _ "${LIB_DIR}/lib-guardian.sh" "$ADT_LANE_DIR" \
      </dev/null >>"${ADT_LANE_DIR}/guardian.log" 2>&1 &
    ADT_GUARDIAN_PID=$!
    disown "$ADT_GUARDIAN_PID" 2>/dev/null || true
    if declare -F lane_set >/dev/null 2>&1; then
      ADT_GUARDIAN_IDENTITY="$(proc_identity "$ADT_GUARDIAN_PID" 2>/dev/null)" || ADT_GUARDIAN_IDENTITY="-"
      # Identity first, PID second: a concurrent GC can observe either the
      # old "-" PID or the complete pair, never a new PID with stale identity.
      lane_set "$ADT_LANE_DIR" GUARDIAN_IDENTITY "$ADT_GUARDIAN_IDENTITY" || true
      lane_set "$ADT_LANE_DIR" GUARDIAN_PID "$ADT_GUARDIAN_PID" || true
    fi
  fi
fi

# ---------------------------------------------------------------------------
# GitHub authentication
# ---------------------------------------------------------------------------
# [#416 R2 P1-2] Wrapper-level app-mode credential FATAL gated on the shared
# `github_seam_active` predicate (lib-auth.sh). SAME shape as autonomous-dev.sh
# — see that file for the design rationale. A `gitlab`/`gitlab` topology
# skips the entire block; mixed topologies still run it.
if github_seam_active; then
  if [[ "$GH_AUTH_MODE" == "app" ]]; then
    if [[ -z "${REVIEW_AGENT_APP_ID:-}" || -z "${REVIEW_AGENT_APP_PEM:-}" ]]; then
      # [INV-72] auth-class config failure → surface on the issue when known.
      error_surface "$ISSUE_NUMBER" ADT_AUTH_APP_CREDS_MISSING \
        "GH_AUTH_MODE=app but the review agent's App credentials are unset" \
        "REVIEW_AGENT_APP_ID and/or REVIEW_AGENT_APP_PEM is empty in autonomous.conf" \
        "Set REVIEW_AGENT_APP_ID and REVIEW_AGENT_APP_PEM (see docs/github-app-setup.md), then re-dispatch" \
        "docs/pipeline/errors.md#authentication-class-class-auth" auth
      echo "Error: GH_AUTH_MODE=app requires REVIEW_AGENT_APP_ID and REVIEW_AGENT_APP_PEM" >&2
      exit 1
    fi
    if ! setup_github_auth "${REVIEW_AGENT_APP_ID}" "${REVIEW_AGENT_APP_PEM}"; then
      # [INV-72] token-mint failure (auth-class) → surface on the issue when known
      # (the proxy may have no valid token, so this likely degrades to log-only —
      # the correct best-effort behavior).
      error_surface "$ISSUE_NUMBER" ADT_AUTH_TOKEN_MINT_FAILED \
        "The review agent's GitHub App installation token could not be minted" \
        "The token-refresh daemon never wrote an initial token (see lib-auth.sh FATAL above)" \
        "Verify REVIEW_AGENT_APP_ID, the installation id, and REVIEW_AGENT_APP_PEM on the execution host and that the App has the required repo permissions; check the token-daemon log, then re-dispatch" \
        "docs/pipeline/errors.md#authentication-class-class-auth" auth
      exit 1
    fi
    # [INV-79] Mint the SECOND, scoped token for the review-agent subtree (reuses
    # the review App credentials). Review agents only READ the PR + post comments /
    # the E2E report — none need pull_requests:write, so the same scoped profile
    # fits. Best-effort: a mint failure WARNs and leaves agents on the full-write
    # credential (no scrub) rather than blocking the review.
    setup_agent_token "${REVIEW_AGENT_APP_ID}" "${REVIEW_AGENT_APP_PEM}"
  else
    setup_github_auth
    # [INV-79] PAT mode: no second token possible — logs a one-time WARN.
    setup_agent_token
  fi
else
  # [#416 R2] gitlab/gitlab (or any non-github topology): no GitHub App
  # identity needed. Call setup_agent_token so the GitLab PAT-posture WARN
  # still fires; setup_agent_token is a no-op past that WARN when the github
  # seam is inactive.
  setup_agent_token
fi

# ---------------------------------------------------------------------------
# E2E config validation (issue #161)
#
# E2E_MODE accepts: none (default), browser (existing), command (new).
# E2E_ENABLED=true requires E2E_MODE to be set explicitly — projects must
# opt into a specific mode rather than implicitly inheriting "browser".
# ---------------------------------------------------------------------------
validate_e2e_config() {
  local mode="${E2E_MODE:-none}"

  # E2E_ENABLED=true with no mode set is the most common upgrade footgun:
  # projects that were on the old wrapper had only E2E_ENABLED. Fail loud
  # with the three accepted values listed.
  if [[ "${E2E_ENABLED:-false}" == "true" ]] && [[ -z "${E2E_MODE:-}" ]]; then
    error_surface "$ISSUE_NUMBER" ADT_CFG_E2E_MODE_REQUIRED \
      "E2E_ENABLED=true but E2E_MODE is unset" \
      "E2E is enabled without an explicit E2E_MODE" \
      "Set E2E_MODE to none, browser, or command in scripts/autonomous.conf, then re-dispatch" \
      "docs/pipeline/errors.md#configuration-class-class-config"
    echo "Error: E2E_ENABLED=true requires E2E_MODE to be set explicitly." >&2
    echo "  Accepted values for E2E_MODE: none, browser, command" >&2
    echo "  - none:    no E2E section in review prompt (equivalent to E2E_ENABLED=false)" >&2
    echo "  - browser: existing Chrome DevTools MCP UI smoke test (set E2E_PREVIEW_URL_PATTERN, E2E_TEST_USER_EMAIL, E2E_TEST_USER_PASSWORD)" >&2
    echo "  - command: project-supplied command for backend / CLI / pipeline projects (set E2E_COMMAND, E2E_COMMAND_EVIDENCE_PARSER)" >&2
    return 1
  fi

  case "$mode" in
    none|browser)
      # In the non-command modes the command-mode fields must NOT be
      # set. Catches the "operator filled in E2E_COMMAND but forgot to
      # set E2E_MODE=command" footgun — without this guard the fields
      # would be silently ignored and the operator would think
      # command-mode was wired up.
      if [[ -n "${E2E_COMMAND:-}" || -n "${E2E_COMMAND_EVIDENCE_PARSER:-}" || -n "${E2E_COMMAND_PRE_HOOKS:-}" ]]; then
        error_surface "$ISSUE_NUMBER" ADT_CFG_E2E_MODE_MISMATCH \
          "E2E_COMMAND* fields are set but E2E_MODE is not 'command'" \
          "Command-mode E2E config is present under E2E_MODE='${mode}'" \
          "Set E2E_MODE=command (or clear the E2E_COMMAND* fields) in scripts/autonomous.conf, then re-dispatch" \
          "docs/pipeline/errors.md#configuration-class-class-config"
        echo "Error: E2E_COMMAND* fields are set but E2E_MODE='${mode}', not 'command'." >&2
        echo "  Either set E2E_MODE=command or unset E2E_COMMAND / E2E_COMMAND_PRE_HOOKS / E2E_COMMAND_EVIDENCE_PARSER." >&2
        return 1
      fi
      ;;
    command)
      if [[ -z "${E2E_COMMAND:-}" ]]; then
        error_surface "$ISSUE_NUMBER" ADT_CFG_E2E_COMMAND_MISSING \
          "E2E_MODE=command but E2E_COMMAND is unset" \
          "Command-mode E2E selected without a command" \
          "Set E2E_COMMAND in scripts/autonomous.conf (e.g. 'bash scripts/e2e-pr-stage.sh \${PR_NUMBER}'), then re-dispatch" \
          "docs/pipeline/errors.md#configuration-class-class-config"
        echo "Error: E2E_MODE=command requires E2E_COMMAND to be set." >&2
        echo "  Example: E2E_COMMAND='bash scripts/e2e-pr-stage.sh \${PR_NUMBER}'" >&2
        return 1
      fi
      if [[ -z "${E2E_COMMAND_EVIDENCE_PARSER:-}" ]]; then
        error_surface "$ISSUE_NUMBER" ADT_CFG_E2E_PARSER_MISSING \
          "E2E_MODE=command but E2E_COMMAND_EVIDENCE_PARSER is unset" \
          "Command-mode E2E selected without an evidence parser" \
          "Set E2E_COMMAND_EVIDENCE_PARSER in scripts/autonomous.conf (see references/e2e-command-mode.md), then re-dispatch" \
          "docs/pipeline/errors.md#configuration-class-class-config"
        echo "Error: E2E_MODE=command requires E2E_COMMAND_EVIDENCE_PARSER to be set." >&2
        echo "  The parser MUST output a markdown evidence block ending with the" >&2
        echo "  literal marker: <!-- e2e-evidence: complete sha=\"<HEAD>\" -->" >&2
        echo "  See references/e2e-command-mode.md for the contract." >&2
        return 1
      fi
      # Reject unbraced $PR_NUMBER in command-mode fields. The wrapper only
      # substitutes the BRACED form ${PR_NUMBER}; a bare $PR_NUMBER would
      # silently render as empty (PR_NUMBER is not exported), potentially
      # targeting the wrong stage or the prod stage. This guard catches
      # the typo at config-validation time. Match \$PR_NUMBER NOT followed
      # by '{' or alphanum (so we don't false-fire on `${PR_NUMBER}` or
      # `$PR_NUMBER_FOO`).
      for _field in E2E_COMMAND E2E_COMMAND_PRE_HOOKS E2E_COMMAND_EVIDENCE_PARSER; do
        local _value="${!_field:-}"
        if [[ "$_value" =~ \$PR_NUMBER([^A-Za-z0-9_{]|$) ]]; then
          error_surface "$ISSUE_NUMBER" ADT_CFG_E2E_PR_NUMBER_UNBRACED \
            "An E2E_COMMAND* field contains an unbraced \$PR_NUMBER" \
            "${_field} uses \$PR_NUMBER instead of \${PR_NUMBER} (ambiguous expansion)" \
            "Use \${PR_NUMBER} (with braces) in ${_field} in scripts/autonomous.conf, then re-dispatch" \
            "docs/pipeline/errors.md#configuration-class-class-config"
          echo "Error: ${_field} contains unbraced \$PR_NUMBER." >&2
          echo "  Use \${PR_NUMBER} (with braces) so the wrapper can substitute it." >&2
          echo "  Found in: ${_field}=${_value}" >&2
          return 1
        fi
      done
      ;;
    *)
      error_surface "$ISSUE_NUMBER" ADT_CFG_E2E_MODE_INVALID \
        "E2E_MODE has an unrecognized value" \
        "E2E_MODE='${mode}' is not one of none / browser / command" \
        "Set E2E_MODE to none, browser, or command in scripts/autonomous.conf, then re-dispatch" \
        "docs/pipeline/errors.md#configuration-class-class-config"
      echo "Error: invalid E2E_MODE='${mode}'." >&2
      echo "  Accepted values for E2E_MODE: none, browser, command" >&2
      return 1
      ;;
  esac
  return 0
}

validate_e2e_config || exit 1

# ---------------------------------------------------------------------------
# Review-timeout config validation (INV-48, #185)
#
# Fail loud at startup (mirrors validate_e2e_config) if AGENT_REVIEW_TIMEOUT or
# E2E_BROWSER_TIMEOUT_SECONDS is not a positive coreutils-`timeout` value. The
# zero case is called out explicitly: GNU `timeout 0` DISABLES the wall-clock
# bound, so a stray `AGENT_REVIEW_TIMEOUT=0` would silently un-cap the review
# side — the exact opposite of this feature's intent.
#
# Both are validated ONLY for the value the OPERATOR supplied — never the resolved
# default. AGENT_REVIEW_TIMEOUT is its own raw var (the rebind left it untouched);
# the browser cap uses the raw-captured _E2E_BROWSER_TIMEOUT_RAW. The resolved
# defaults are trusted-by-construction: the review default is the literal `1h`,
# and the browser default is `_ORIG_AGENT_TIMEOUT` (the conf's AGENT_TIMEOUT) —
# which the dev side honors UNVALIDATED and which GNU `timeout` may legitimately
# accept in forms this stricter predicate rejects (fractional, `infinity`).
# Validating the resolved browser default would hard-fail the review wrapper on a
# conf the dev side runs fine — a back-compat regression. So validate intent only.
validate_review_timeout_config() {
  if [[ -n "${AGENT_REVIEW_TIMEOUT:-}" ]] && ! _is_positive_timeout_value "$AGENT_REVIEW_TIMEOUT"; then
    error_surface "$ISSUE_NUMBER" ADT_CFG_REVIEW_TIMEOUT_INVALID \
      "AGENT_REVIEW_TIMEOUT is not a valid positive timeout (INV-48)" \
      "AGENT_REVIEW_TIMEOUT='${AGENT_REVIEW_TIMEOUT}' is not a positive coreutils-timeout value" \
      "Set AGENT_REVIEW_TIMEOUT to a positive coreutils-timeout value (e.g. 3600, 90m, 2h) in scripts/autonomous.conf, then re-dispatch" \
      "docs/pipeline/errors.md#configuration-class-class-config"
    echo "Error: AGENT_REVIEW_TIMEOUT='${AGENT_REVIEW_TIMEOUT}' is not a positive coreutils-timeout value." >&2
    echo "  Accepted: a positive integer optionally suffixed s/m/h/d (e.g. 3600, 90m, 2h, 1d)." >&2
    echo "  Rejected: 0 (GNU 'timeout 0' DISABLES the cap), fractions, negatives, other units." >&2
    return 1
  fi
  if [[ -n "${_E2E_BROWSER_TIMEOUT_RAW:-}" ]] && ! _is_positive_timeout_value "$_E2E_BROWSER_TIMEOUT_RAW"; then
    error_surface "$ISSUE_NUMBER" ADT_CFG_E2E_BROWSER_TIMEOUT_INVALID \
      "E2E_BROWSER_TIMEOUT_SECONDS is not a valid positive timeout" \
      "E2E_BROWSER_TIMEOUT_SECONDS='${_E2E_BROWSER_TIMEOUT_RAW}' is not a positive coreutils-timeout value" \
      "Set E2E_BROWSER_TIMEOUT_SECONDS to a positive value (e.g. 900) in scripts/autonomous.conf, then re-dispatch" \
      "docs/pipeline/errors.md#configuration-class-class-config"
    echo "Error: E2E_BROWSER_TIMEOUT_SECONDS='${_E2E_BROWSER_TIMEOUT_RAW}' is not a positive coreutils-timeout value." >&2
    echo "  Accepted: a positive integer optionally suffixed s/m/h/d (e.g. 3600, 90m, 2h, 4h)." >&2
    echo "  Rejected: 0 (GNU 'timeout 0' DISABLES the cap), fractions, negatives, other units." >&2
    return 1
  fi
  # INV-64 (#224): the per-member Phase-A.5 smoke cap. Validated ONLY when the
  # operator set it (the resolved default 120 is trusted-by-construction). A
  # garbage value would otherwise reach smoke_agent's 3rd arg; smoke_agent
  # re-validates and falls back to its own default, but failing loud here mirrors
  # the sibling timeout knobs so a typo is surfaced at startup, not silently
  # ignored. Inert unless the smoke gate is enabled, but validated unconditionally
  # so a misconfigured value is caught regardless of the enable flag.
  if [[ -n "${REVIEW_SMOKE_TIMEOUT_SECONDS:-}" ]] && ! _is_positive_timeout_value "$REVIEW_SMOKE_TIMEOUT_SECONDS"; then
    error_surface "$ISSUE_NUMBER" ADT_CFG_SMOKE_TIMEOUT_INVALID \
      "REVIEW_SMOKE_TIMEOUT_SECONDS is not a valid positive timeout (INV-64)" \
      "REVIEW_SMOKE_TIMEOUT_SECONDS='${REVIEW_SMOKE_TIMEOUT_SECONDS}' is not a positive coreutils-timeout value" \
      "Set REVIEW_SMOKE_TIMEOUT_SECONDS to a positive value in scripts/autonomous.conf, then re-dispatch" \
      "docs/pipeline/errors.md#configuration-class-class-config"
    echo "Error: REVIEW_SMOKE_TIMEOUT_SECONDS='${REVIEW_SMOKE_TIMEOUT_SECONDS}' is not a positive coreutils-timeout value." >&2
    echo "  Accepted: a positive integer optionally suffixed s/m/h/d (e.g. 120, 90, 2m)." >&2
    echo "  Rejected: 0 (GNU 'timeout 0' DISABLES the cap), fractions, negatives, other units." >&2
    return 1
  fi
  return 0
}

# Validate the OPERATOR-SUPPLIED values (the raw vars captured BEFORE the rebind
# block folded in defaults), so an invalid value never reaches a fan-out agent
# (or the browser lane) because we exit — while a previously-valid conf whose
# AGENT_TIMEOUT only flows through to the browser DEFAULT is never re-validated.
validate_review_timeout_config || exit 1

# Derived flag: true when E2E_MODE is one of {browser, command}. Used by
# downstream blocks that need to know whether E2E is producing output
# (for the decision-gate language and env-var export). The legacy
# E2E_ENABLED toggle is preserved for back-compat in autonomous.conf
# but the wrapper internally drives off E2E_MODE — that's the source
# of truth.
case "${E2E_MODE:-none}" in
  browser|command) E2E_ACTIVE="true" ;;
  *)               E2E_ACTIVE="false" ;;
esac

# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------
ISSUE_NUMBER=""
VALIDATE_CONFIG_ONLY=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --issue)
      [[ $# -ge 2 ]] || { echo "Error: --issue requires argument" >&2; exit 1; }
      ISSUE_NUMBER="$2"; shift 2 ;;
    --validate-config-only)
      # Exit cleanly after config validation; used by tests/unit/test-e2e-mode-command.sh.
      VALIDATE_CONFIG_ONLY=1; shift ;;
    *)
      echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

if [[ "$VALIDATE_CONFIG_ONLY" -eq 1 ]]; then
  cleanup_github_auth
  exit 0
fi

if [[ -z "$ISSUE_NUMBER" ]]; then
  echo "Usage: $0 --issue <number>" >&2
  exit 1
fi

# Validate ISSUE_NUMBER is a positive integer (prevents injection in jq regex/file paths)
if ! [[ "$ISSUE_NUMBER" =~ ^[0-9]+$ ]]; then
  echo "Error: --issue must be a positive integer, got '$ISSUE_NUMBER'" >&2
  exit 1
fi

# Ensure we're in the project directory (needed when called directly, not just via SSM)
# [INV-72] config-class failure; ISSUE_NUMBER is known → surface on the issue.
if ! cd "$PROJECT_DIR"; then
  error_surface "$ISSUE_NUMBER" ADT_CFG_PROJECT_DIR_INVALID \
    "The review wrapper cannot enter PROJECT_DIR" \
    "cd '$PROJECT_DIR' failed (path missing or not a directory on the execution host)" \
    "Fix PROJECT_DIR in scripts/autonomous.conf so it points at the project checkout on the execution host, then re-dispatch" \
    "docs/pipeline/errors.md#configuration-class-class-config"
  echo "Error: cannot cd to $PROJECT_DIR" >&2
  exit 1
fi

# Bot identity for downstream telemetry / cost attribution.
# Picked up by AGENT_LAUNCHER (e.g. user's `cc` shell function) when set;
# harmless extra env when AGENT_LAUNCHER is empty.
export CC_USER="${CC_USER:-autonomous-review-bot}"
export CC_ROLE_KIND="${CC_ROLE_KIND:-review}"

LOG_FILE="/tmp/agent-${PROJECT_ID}-review-${ISSUE_NUMBER}.log"
# PID file lives in the per-user PID dir (closes #72). pid_dir_for_project
# is in lib-config.sh, sourced transitively via lib-agent.sh.
PID_DIR=$(pid_dir_for_project) || {
  # [INV-72] config-class failure; ISSUE_NUMBER is known → surface on the issue.
  error_surface "$ISSUE_NUMBER" ADT_CFG_PID_DIR_UNWRITABLE \
    "The review wrapper cannot resolve its per-user PID directory" \
    "pid_dir_for_project could not create/chmod the run-state dir (XDG_RUNTIME_DIR / ~/.local/state unwritable)" \
    "Ensure the execution user can write its XDG runtime dir (or ~/.local/state); inspect the pid_dir_for_project diagnostics in the log, then re-dispatch" \
    "docs/pipeline/errors.md#configuration-class-class-config"
  echo "ERROR: cannot resolve PID dir" >&2
  exit 1
}
PID_FILE="${PID_DIR}/review-${ISSUE_NUMBER}.pid"

# [INV-81] The per-run artifact dir + RUN_ID were already provisioned EARLY (right
# after the `--issue` peek, before the config/auth/E2E/PID error_surface calls) so
# startup failures footer correctly. RUN_DIR/RUN_ID persist to here; we only set up
# the tee now so it captures the run's body to the durable run.log.
# Tee the wrapper's own stdout/stderr into the durable run.log. dispatch-local.sh
# ALSO redirects fd1/fd2 to the legacy /tmp/agent-*-review-*.log (unchanged);
# this tee is additive and also covers a direct `bash autonomous-review.sh` run.
if [[ -n "${RUN_DIR:-}" ]] && [[ -d "${RUN_DIR}" ]]; then
  # [Lane-GC PR-5 / INV-118 FD hygiene] Same as the dev side: tee (a forked
  # process-substitution child) inherits ADT_GUARD_FD and would hold the
  # guard fifo's write end past a SIGKILLed wrapper — close it FIRST inside
  # the substitution (review round-1 [P1]).
  exec > >([[ -n "${ADT_GUARD_FD:-}" ]] && exec {ADT_GUARD_FD}>&- 2>/dev/null; exec tee -a "${RUN_DIR}/run.log") 2>&1 || true
fi

# Create log file with restrictive permissions (sensitive agent output)
# Note: log file is created by nohup redirect in dispatch-local.sh.
# Do NOT truncate it here (install -m 600 /dev/null would destroy nohup output).

# Forward dispatcher TERM to the agent's process group (#109).
# Without this, the timeout/agent subtree gets reparented to PID 1 when
# the wrapper exits and the next tick can't reach it through PID_FILE.
# install_agent_sigterm_trap (lib-agent.sh) sets RECEIVED_SIGTERM=1 and
# group-kills via _AGENT_RUN_PID. Review doesn't read RECEIVED_SIGTERM
# anywhere (no INV-15 equivalent here), but the contract is shared with
# autonomous-dev.sh so the trap is identical.
install_agent_sigterm_trap

# PID guard: prevent duplicate instances for the same issue.
# acquire_pid_guard writes $$ as a placeholder; _run_with_timeout
# rewrites the file with the agent's session-leader PID (== PGID).
acquire_pid_guard "$PID_FILE" "autonomous-review" "$ISSUE_NUMBER"
export AGENT_PID_FILE="$PID_FILE"

# [INV-79] Bot-trigger broker file (review side). GH_USER_PAT is scrubbed from the
# review-agent subtree, so a scoped review agent cannot post the real-user
# bot-trigger comments (`/q review` etc.) itself. Instead it writes the trigger
# phrase(s) here and the WRAPPER posts them via gh-as-user.sh in cleanup
# (drain_agent_bot_triggers, which has GH_USER_PAT in the wrapper shell). Exported
# so it survives the agent env scrub; placed inside the per-run GH_WRAPPER_DIR
# (mode 700) when available, else a private mktemp file. Harmless when scoping is
# off (the broker no-ops unless AGENT_GH_TOKEN_FILE is set, and render_bot_review_
# section then keeps the direct gh-as-user.sh instruction).
if [[ -n "${GH_WRAPPER_DIR:-}" && -d "${GH_WRAPPER_DIR}" ]]; then
  AGENT_BOT_TRIGGER_FILE="${GH_WRAPPER_DIR}/agent-bot-triggers"
else
  AGENT_BOT_TRIGGER_FILE="$(mktemp "/tmp/agent-bot-triggers-review-${ISSUE_NUMBER}-XXXXXX")"
fi
export AGENT_BOT_TRIGGER_FILE

# Heartbeat: refresh PID-file mtime on a timer so the dispatcher's
# pid_alive mtime fallback (#111 Part B) can distinguish a transient
# `kill -0` race from a genuinely dead wrapper. Disabled when
# HEARTBEAT_INTERVAL_SECONDS=0.
install_agent_heartbeat

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
log() { echo "[autonomous-review] $(date -u +%H:%M:%S) $*"; }

# [INV-81] _append_run_footer_to_file <body-file> — append the run-id/artifacts
# footer to a WRAPPER-OWNED verdict-comment body before it is handed to
# post-verdict.sh, so a PASS/FAIL verdict comment leads (via its footer) to the
# durable run dir (issue #235 AC1). Best-effort + observe-only: a missing
# run_footer / unset RUN_ID / unwritable file is a silent no-op that NEVER
# changes the body or the post (run_footer itself echoes nothing when RUN_ID is
# unset, so the `>>` appends nothing). Only the WRAPPER's own posts call this —
# an AGENT's self-posted verdict runs in the scrubbed agent subtree where RUN_DIR
# is not set, and footering that is out of scope.
_append_run_footer_to_file() {
  local _body_file="$1"
  [[ -n "$_body_file" && -f "$_body_file" ]] || return 0
  declare -F run_footer >/dev/null 2>&1 || return 0
  local _footer
  _footer="$(run_footer)" || return 0
  [[ -n "$_footer" ]] || return 0
  printf '%s\n' "$_footer" >> "$_body_file" 2>/dev/null || true
  return 0
}

# Track whether normal result parsing completed (set at end of script)
RESULT_PARSED=false
# INV-147 can select a non-substantive pending-review cleanup target before an
# explicit transition attempt. If that transition fails, cleanup retries the
# same target instead of manufacturing an evidence-free pending-dev route.
REVIEW_CRASH_RETRY_STATE="pending-dev"
REVIEW_CRASH_RETRY_CAUSE=""
REVIEW_CRASH_RETRY_EMIT_VERDICT="true"

cleanup() {
  local exit_code=$?

  # [Lane-GC PR-3 / INV-114] Reap-first ordering, same contract as the dev
  # side: acquire reap.lock, STATE=cleaning, reap every registry-recorded
  # pgid FIRST. This is the review side's CRASH-PATH reap (design §9 PR-3:
  # "review gains the crash-path reap") — the existing graceful-verdict-path
  # reap (`_reap_fanout_processes` / `_reap_fanout_recorded_descendants`,
  # INV-43/INV-104) already runs later in THIS script's main body (after
  # verdict resolution) and is UNCHANGED by this PR; `lane_reap` here covers
  # the case that reap never reaches — a wrapper that dies (SIGTERM, SIGKILL,
  # uncaught error) before the main body gets there, including mid-fan-out.
  # Since PR-2 already records every fan-out/E2E/smoke PGID into
  # `${ADT_LANE_DIR}/pgids` regardless of which shell spawned it, this ONE
  # call reaches all of them. Idempotent with the graceful path: a pgid
  # `_reap_fanout_processes` already reaped is simply already-dead by the
  # time `lane_reap` gets here — no double-kill, no error. Best-effort:
  # `lane_reap` no-ops cleanly on a missing lane dir/lib.
  if [[ -n "${ADT_LANE_DIR:-}" ]] && declare -F lane_reap >/dev/null 2>&1; then
    lane_reap "$ADT_LANE_DIR" 5 || true
  elif [[ -n "${ADT_LANE_DIR:-}" ]] && declare -F lane_set_state >/dev/null 2>&1; then
    # Degrade path: lane_reap unavailable (stale lib-lane.sh predating PR-3)
    # but lane_set_state is — still record the STATE transition even though
    # no reap can run. Matches PR-2's original (reap-less) behavior exactly.
    lane_set_state "$ADT_LANE_DIR" cleaning || true
  fi

  # [Lane-GC PR-3 / INV-114] Bounded network calls: every GitHub-API call
  # below this point routes through `_teardown_call` (60s bound via
  # `_bounded_call`, lib-lane.sh) so a hung `gh` invocation can never leave
  # this EXIT trap parked indefinitely while it still holds lane state.
  _teardown_call() {
    if declare -F _bounded_call >/dev/null 2>&1; then
      _bounded_call 60 "$@"
    else
      "$@"
    fi
  }

  # Tear down the heartbeat loop fast (parent-pid watchdog would also
  # take it down within HEARTBEAT_INTERVAL_SECONDS, but explicit is
  # cheaper). The kill is allowed to fail — the loop may already have
  # exited on its own.
  if [[ -n "${_AGENT_HEARTBEAT_PID:-}" ]]; then
    command kill "$_AGENT_HEARTBEAT_PID" 2>/dev/null || true
  fi

  # Cleanup PID file and heartbeat sibling (INV-29) always.
  rm -f "$PID_FILE" "${PID_FILE%.pid}.heartbeat" 2>/dev/null || true

  # [Lane-GC PR-5 / INV-118] Guardian clean-exit handshake — same contract
  # as the dev side (autonomous-dev.sh::cleanup()); see that file's comment
  # block for the full rationale. Sent after the reap-first block above and
  # before any network work below.
  if [[ -n "${ADT_GUARD_FD:-}" ]]; then
    { printf 'done\n' >&"$ADT_GUARD_FD"; } 2>/dev/null || true
    exec {ADT_GUARD_FD}>&- 2>/dev/null || true
  fi

  # [INV-70] Metrics: wrapper_end. Fires once for BOTH the normal (RESULT_PARSED)
  # and crash paths — placed before the early return. Best-effort, observe-only.
  if declare -F metrics_emit >/dev/null 2>&1; then
    local _now _dur=0
    _now=$(date +%s 2>/dev/null || echo 0)
    [[ "${METRICS_START_TS:-0}" -gt 0 && "$_now" -ge "${METRICS_START_TS:-0}" ]] 2>/dev/null \
      && _dur=$((_now - METRICS_START_TS))
    metrics_emit wrapper_end side=review "rc=${exit_code}" "duration_s=${_dur}" \
      "issue=${ISSUE_NUMBER:-}" "agent=${AGENT_CMD:-claude}" "run_id=${RUN_ID:-}" || true
    # [INV-70] Retention built into the collector: prune once per review run
    # (default 90d). Best-effort — metrics_prune always returns 0, so it can
    # never affect the wrapper rc or the crash-path label transitions below.
    metrics_prune "${METRICS_RETENTION_DAYS:-90}" 2>/dev/null || true
  fi

  # [INV-79] Bot-trigger broker drain (review side). The scoped review agent cannot
  # post the real-user `/q review` etc. itself (GH_USER_PAT scrubbed) — it writes the
  # trigger phrase(s) to AGENT_BOT_TRIGGER_FILE and we post them here via gh-as-user.sh
  # (the wrapper shell has GH_USER_PAT). Runs on EVERY exit path (before the
  # RESULT_PARSED early-return) so the trigger posts even when this round's review
  # FAILs awaiting the bot — the next review tick then sees the bot's review present.
  # No-op when scoping is off / no triggers / no PR. app-mode token refresh keeps the
  # helper's `gh pr list` working (the crash path's own refresh happens later, but
  # the drain is before it, so refresh here best-effort).
  if declare -F drain_agent_bot_triggers >/dev/null 2>&1; then
    if [[ "$GH_AUTH_MODE" == "app" ]] && command -v get_gh_app_token &>/dev/null; then
      GH_TOKEN=$(_teardown_call get_gh_app_token "${REVIEW_AGENT_APP_ID}" "${REVIEW_AGENT_APP_PEM}" "$REPO_OWNER" "$REPO_NAME" 2>/dev/null) \
        && { export GH_TOKEN; export GITHUB_PERSONAL_ACCESS_TOKEN="$GH_TOKEN"; } || true
    fi
    # Allow-list (#234 review [P1]): only EXACT configured REVIEW_BOTS triggers may
    # be brokered. Empty/undefined → fail-closed (nothing posted).
    local _bot_allowlist=""
    if declare -F bot_trigger_allowlist >/dev/null 2>&1; then
      _bot_allowlist=$(bot_trigger_allowlist "${REVIEW_BOTS_VALIDATED:-}" 2>/dev/null || true)
    fi
    _teardown_call drain_agent_bot_triggers "$ISSUE_NUMBER" "$REPO" "$_bot_allowlist" || true
  fi

  # [INV-81] Write the run end marker (rc + timing) to meta.json. Fires for BOTH
  # the normal (RESULT_PARSED) and crash paths — placed before the early return,
  # like wrapper_end. Best-effort, observe-only.
  if declare -F run_artifacts_finalize >/dev/null 2>&1; then
    run_artifacts_finalize "${RUN_DIR:-}" "$exit_code" || true
  fi

  # [INV-109] STATE=clean-exit: fires for BOTH the normal (RESULT_PARSED) and
  # crash paths, same placement rationale as wrapper_end/run_artifacts_finalize
  # above — cleanup() reaching this line (as opposed to never running, i.e. a
  # non-graceful SIGKILL/OOM death) always means the lane completed its
  # lifecycle. A future GC pass (later Lane-GC PR) age-collects terminal-state
  # lane dirs after 24h; PR-2 only wires the marker.
  if [[ -n "${ADT_LANE_DIR:-}" ]] && declare -F lane_set_state >/dev/null 2>&1; then
    lane_set_state "$ADT_LANE_DIR" clean-exit || true
  fi

  # If result was already parsed by the main script, labels are handled there
  if [[ "$RESULT_PARSED" == "true" ]]; then
    cleanup_github_auth
    return
  fi

  # Crash path: review agent died before parsing results — transition labels
  if [[ $exit_code -ne 0 ]]; then
    log "Review process crashed (exit $exit_code). Updating issue labels..."

    # Refresh token for cleanup (app mode)
    if [[ "$GH_AUTH_MODE" == "app" ]]; then
      if command -v get_gh_app_token &>/dev/null; then
        GH_TOKEN=$(_teardown_call get_gh_app_token "${REVIEW_AGENT_APP_ID}" "${REVIEW_AGENT_APP_PEM}" "$REPO_OWNER" "$REPO_NAME") || {
          log "WARNING: Failed to refresh GitHub App token for cleanup"
        }
        export GH_TOKEN
        export GITHUB_PERSONAL_ACCESS_TOKEN="$GH_TOKEN"
      fi
    fi

    if [[ "$REVIEW_CRASH_RETRY_STATE" == "pending-review" ]]; then
      # Cleanup diagnostics are best-effort; the guarded transition below owns recovery.
      _teardown_call itp_post_comment "$ISSUE_NUMBER" \
        "Review preflight retry transition failed (exit code: ${exit_code}). Retrying the non-substantive pending-review route; no pending-dev route is permitted without complete HEAD-bound evidence.$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null || true
      # The retry trailer is advisory when teardown transport is unavailable.
      _teardown_call emit_verdict_trailer "$ISSUE_NUMBER" "$REPO" \
        "failed-non-substantive" "${REVIEW_CRASH_RETRY_CAUSE:-preflight-write-failed}" \
        2>/dev/null || true
      # Terminal intent may override this best-effort cleanup movement.
      _teardown_call terminal_intent_cleanup_transition \
        "$ISSUE_NUMBER" "reviewing" "reviewing" "pending-review" \
        2>/dev/null || true
      log "Issue #${ISSUE_NUMBER} re-queued to pending-review after a preflight retry transition failure."
    else
      _teardown_call itp_post_comment "$ISSUE_NUMBER" \
        "Review process crashed (exit code: ${exit_code}). Moving back to development for retry.$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null || true
      # Normal wrapper crashes remain substantive/dev-actionable. INV-147 may
      # override this intent after a durable mergeable-unknown route whose
      # pending-dev transition alone failed.
      if [[ "$REVIEW_CRASH_RETRY_EMIT_VERDICT" == "true" ]]; then
        _teardown_call emit_verdict_trailer "$ISSUE_NUMBER" "$REPO" \
          "failed-substantive" "$REVIEW_CRASH_RETRY_CAUSE" "true" \
          2>/dev/null || true
      fi
      _teardown_call terminal_intent_cleanup_transition "$ISSUE_NUMBER" "reviewing" "reviewing" "pending-dev" 2>/dev/null || true

      log "Issue #${ISSUE_NUMBER} moved to pending-dev due to crash."
    fi
  fi

  cleanup_github_auth
}
trap cleanup EXIT

# BEGIN REVIEW PERMISSION-MODE WARNING
# This check belongs here, not in lib-config.sh: AGENT_CMD has been rebound to
# AGENT_REVIEW_CMD and REVIEW_AGENTS_LIST is the effective verdict fleet. It is
# intentionally warning-only because settings files and launcher overlays can
# grant the complete reporting sequence through surfaces this wrapper cannot
# inspect. CONF_PERMMODE_WARN=false skips predicate evaluation and all comment
# reads/writes. It runs after the cleanup trap is installed because marker
# deduplication performs provider I/O.
if [[ "${CONF_PERMMODE_WARN:-true}" != "false" ]]; then
  _permmode_claude_extra_args="$(_resolve_review_agent_extra_args "claude")"
  _permmode_decision="$(_review_permmode_warning_decision \
    "${AGENT_PERMISSION_MODE:-auto}" \
    "$_permmode_claude_extra_args" \
    "${REVIEW_CLAUDE_PERMISSION_INJECTION:-true}" \
    "${REVIEW_FINAL_TEXT_VERDICT_FALLBACK:-true}" \
    "${REVIEW_AGENTS_LIST[@]}")"
  if [[ "$_permmode_decision" == "warn" ]]; then
    _permmode_fingerprint="$(_review_permmode_warning_fingerprint \
      "${AGENT_PERMISSION_MODE:-auto}" \
      "${REVIEW_CLAUDE_PERMISSION_INJECTION:-true}" \
      "${REVIEW_FINAL_TEXT_VERDICT_FALLBACK:-true}" \
      "${REVIEW_AGENTS_LIST[@]}")"
    _permmode_marker="$(_review_permmode_warning_marker "$_permmode_fingerprint")"
    _permmode_fleet="$(IFS=,; printf '%s' "${REVIEW_AGENTS_LIST[*]}")"
    _permmode_warning="WARNING: Review fleet '${_permmode_fleet}' includes Claude with AGENT_PERMISSION_MODE='${AGENT_PERMISSION_MODE:-auto}' but has no wrapper-provided unattended verdict-reporting path. This is the #524 silent-loop class (reviewing -> pending-dev -> pending-review). Remediation: for auto enable REVIEW_CLAUDE_PERMISSION_INJECTION=true, enable REVIEW_FINAL_TEXT_VERDICT_FALLBACK=true for any non-plan mode, or move off plan; use bypassPermissions only in a trusted sandbox. If a settings file or AGENT_REVIEW_LAUNCHER_* overlay already grants the complete reporting sequence, set CONF_PERMMODE_WARN=false to suppress this warning."
    log "$_permmode_warning"
    _permmode_footer=""
    if declare -F run_footer >/dev/null 2>&1; then
      if ! _permmode_footer="$(run_footer)"; then
        _permmode_footer=""
      fi
    fi

    _permmode_comment=$(cat <<COMMENT
## Review configuration warning (#524 class)

${_permmode_warning}

Resolved configuration: mode=\`${AGENT_PERMISSION_MODE:-auto}\`, fleet=\`${_permmode_fleet}\`, permission injection=\`${REVIEW_CLAUDE_PERMISSION_INJECTION:-true}\`, final-text fallback=\`${REVIEW_FINAL_TEXT_VERDICT_FALLBACK:-true}\`.

Operator-provided \`--allowedTools\` values are not treated as an escape hatch because static grants cannot prove access to the complete per-run verdict-body, artifact, and helper sequence.

Deduplication note: safe runs intentionally post no marker, so unsafe -> safe -> the same unsafe fingerprint is indistinguishable from a repeated unsafe run and will not post a second warning.

${_permmode_marker}${_permmode_footer}
COMMENT
)
    if ! _permmode_comments="$(ITP_REQUIRE_SELF_AUTHOR=1 \
        itp_list_comments "$ISSUE_NUMBER" 2>/dev/null)"; then
      log "WARNING: Could not read issue comments to deduplicate permission-mode warning fingerprint ${_permmode_fingerprint}; skipped the issue comment to avoid duplicate warning spam."
    elif _review_permmode_warning_seen \
        "$_permmode_comments" "$_permmode_fingerprint"; then
      log "Permission-mode warning comment already exists for fingerprint ${_permmode_fingerprint}; no new issue comment posted."
    else
      _permmode_seen_rc=$?
      if [[ "$_permmode_seen_rc" -eq 2 ]]; then
        log "WARNING: Issue comments were not a normalized array while deduplicating permission-mode warning fingerprint ${_permmode_fingerprint}; skipped the issue comment to avoid duplicate warning spam."
      elif ! itp_post_comment "$ISSUE_NUMBER" "$_permmode_comment" >/dev/null 2>&1; then
        log "WARNING: Failed to post permission-mode warning comment for fingerprint ${_permmode_fingerprint}; review startup continues."
      fi
    fi
  fi
fi
# END REVIEW PERMISSION-MODE WARNING

# ---------------------------------------------------------------------------
# Find PR linked to this issue
# ---------------------------------------------------------------------------
# Resolved review wall-clock cap (INV-48): the rebound AGENT_TIMEOUT applies to
# every review fan-out agent; the browser-E2E lane runs under its own
# (typically larger) cap so a slow preview deploy is not killed at the review
# cap. Logged once at startup for operator visibility.
# Source of the resolved review cap, for the operator-facing log only: an
# explicit AGENT_REVIEW_TIMEOUT, or the 1h default when unset/empty. Computed
# separately (not inline `:+`/`:-`, which both fire when the var is set and
# double-print the value).
if [[ -n "${AGENT_REVIEW_TIMEOUT:-}" ]]; then
  _review_cap_source="AGENT_REVIEW_TIMEOUT=${AGENT_REVIEW_TIMEOUT}"
else
  _review_cap_source="AGENT_REVIEW_TIMEOUT unset → 1h default"
fi
log "Review CLI wall-clock cap: ${AGENT_TIMEOUT} (${_review_cap_source}); browser-E2E cap: ${E2E_BROWSER_TIMEOUT_SECONDS}; dev side unaffected (${_ORIG_AGENT_TIMEOUT})."
# [INV-86] No-valid-PR abort. BOTH the "no PR resolved" and the "resolved PR is
# not linked" (foreign-PR guard) cases route here — a single physical
# `reviewing → pending-dev` write site so the close-linkage guard does not add a
# new label-write site to the spec manifest (Check C.4 counts physical sites,
# not transition rows). The cause is fixed: `no-pr-found` is non-substantive
# (INV-35) — the prior dev session may have completed cleanly but its PR-create
# failed, so the dispatcher should re-route to review on the next tick
# rather than burning a dev retry.
_review_abort_no_valid_pr() {
  local _comment_body="$1"
  itp_post_comment "$ISSUE_NUMBER" \
    "${_comment_body}$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null || true
  emit_verdict_trailer "$ISSUE_NUMBER" "$REPO" "failed-non-substantive" "no-pr-found" 2>/dev/null || true
  # [INV-129 [P3]] round=0 second reset channel (see the R3 comment near the AGGREGATE=="pass" branch).
  itp_post_comment "$ISSUE_NUMBER" "$(_review_round_marker "$ISSUE_NUMBER" "${PR_HEAD_SHA:-}" 0)" 2>/dev/null || true
  itp_transition_state "$ISSUE_NUMBER" "reviewing" "pending-dev" 2>/dev/null || true
  # The wrapper has fully HANDLED this exit: it posted the non-substantive
  # `no-pr-found` verdict and flipped the label itself. Mark RESULT_PARSED=true
  # and exit 0 — otherwise the EXIT trap's `RESULT_PARSED != true && exit_code
  # != 0` crash branch would ALSO fire, posting a duplicate "Review process
  # crashed" comment and emitting a `failed-substantive` trailer that overrides
  # this `failed-non-substantive` verdict (sending the issue down the wrong
  # recovery path — #277 review [P1]). Mirrors the INV-46 E2E-gate handled-abort
  # idiom (RESULT_PARSED=true; exit 0). `exit 0` does not abort `RESULT_PARSED`
  # assignment under `set -e` because the assignment runs first.
  RESULT_PARSED=true
  exit 0
}

log "Finding PR for issue #${ISSUE_NUMBER}..."

# [INV-86] Authoritative discovery: bind the issue to the PR that *closes* it
# (GitHub's parsed `closingIssuesReferences`), with a deterministic branch-name
# fallback for close-keyword-less partial-fix PRs. NEVER a bare `#N` body
# mention — that bound the review to a cross-referencing sibling PR (issue #277:
# a PR-B whose body carried a good-practice `- related to #A` line was reviewed,
# and REQUEST_CHANGES was submitted against it, under issue A). resolve_pr_for_issue
# lives in lib-pr-linkage.sh and is the SAME resolver the dispatcher's
# fetch_pr_for_issue delegates to (the issue's "fix both sites" requirement).
# The old Method 2 (loose `PR #N` comment scrape) and Method 3 (`gh search
# "issue N"`) are removed — they shared the same loose-match weakness and the
# close-linkage resolver + branch-name fallback supersede them.
PR_NUMBER=$(resolve_pr_for_issue "$ISSUE_NUMBER" number 2>/dev/null | jq -r '.number // empty' 2>/dev/null || true)

if [[ -z "$PR_NUMBER" ]]; then
  log "ERROR: No PR found for issue #${ISSUE_NUMBER} (no open PR closes it and no branch matches issue-${ISSUE_NUMBER})"
  _review_abort_no_valid_pr "Review failed: no PR found linked to this issue. Please ensure the PR description contains 'Closes #${ISSUE_NUMBER}' (or push from an \`issue-${ISSUE_NUMBER}\`-named branch)."
fi

# [INV-86] Hard linkage guard before ANY PR mutation. resolve_pr_for_issue
# returns a close-linked or branch-matched PR; this guard re-asserts the linkage
# independently (defense in depth) before PR_NUMBER is handed to the downstream
# review / submit_request_changes / approve / merge / label-flip path. Discovery
# and the guard share the SAME branch-tier predicate — a branch-name match is
# accepted only when the PR carries NO close linkage at all (a PR on an `issue-N`
# branch that actually `Closes #OTHER` is in neither tier), so resolve never
# returns a PR the guard would reject (#277 review [P1] finding 1). The guard
# remains as defense-in-depth: any future discovery drift that surfaced a foreign
# PR is refused here and routes through the SAME no-valid-PR abort above (no
# GitHub review action is ever taken against a PR not linked to this issue).
if ! verify_pr_closes_issue "$PR_NUMBER" "$ISSUE_NUMBER"; then
  log "ERROR: resolved PR #${PR_NUMBER} does not close issue #${ISSUE_NUMBER} (linkage guard) — refusing to review/mutate a foreign PR"
  _review_abort_no_valid_pr "Review failed: the PR discovered for this issue (#${PR_NUMBER}) does not close issue #${ISSUE_NUMBER} (GitHub close-linkage / branch name). Refusing to review or mutate an unrelated PR. Ensure the PR for this issue contains 'Closes #${ISSUE_NUMBER}'."
fi

log "Found PR #${PR_NUMBER} for issue #${ISSUE_NUMBER}"

# ---------------------------------------------------------------------------
# Mergeability preflight (INV-147, issue #540)
# ---------------------------------------------------------------------------
# Pin one open provider-normalized HEAD around the bounded mergeability poll.
# Confirmed conflicts and persistent UNKNOWN/empty results are handled before
# either INV-46 E2E lane can start. INV-44 remains after fan-out to close races.
_review_finish_required_pending_dev_route() {
  local route_rc="$1" success_message="$2" write_failure_message="$3"

  case "$route_rc" in
    0)
      log "$success_message"
      RESULT_PARSED=true
      return 0
      ;;
    20)
      REVIEW_CRASH_RETRY_STATE="pending-review"
      REVIEW_CRASH_RETRY_CAUSE="preflight-write-failed"
      if _review_requeue_preflight \
          "$ISSUE_NUMBER" "preflight-write-failed" "$write_failure_message"; then
        RESULT_PARSED=true
        return 0
      fi
      return 1
      ;;
    21)
      # All routing evidence is durable; cleanup may retry only the intended
      # pending-dev transition and must not emit a second verdict.
      REVIEW_CRASH_RETRY_STATE="pending-dev"
      REVIEW_CRASH_RETRY_CAUSE=""
      REVIEW_CRASH_RETRY_EMIT_VERDICT="false"
      return 1
      ;;
    *)
      log "ERROR: required pending-dev route returned unexpected rc=${route_rc}"
      REVIEW_CRASH_RETRY_STATE="pending-review"
      REVIEW_CRASH_RETRY_CAUSE="preflight-write-failed"
      return 1
      ;;
  esac
}

PR_STATE=""
PR_BRANCH=""
PR_HEAD_SHA=""
PREFLIGHT_MERGEABLE=""
PREFLIGHT_ACTION=""
review_mergeability_preflight "$PR_NUMBER" \
  PR_STATE PR_HEAD_SHA PR_BRANCH PREFLIGHT_MERGEABLE PREFLIGHT_ACTION
log "Mergeability preflight: PR #${PR_NUMBER} state=${PR_STATE:-UNKNOWN} head=${PR_HEAD_SHA:0:7} mergeable=${PREFLIGHT_MERGEABLE:-<empty>} action=${PREFLIGHT_ACTION}"

case "$PREFLIGHT_ACTION" in
  proceed)
    ;;
  closed)
    log "PR #${PR_NUMBER} closed or merged during mergeability preflight; applying INV-54 remove-only cleanup."
    # Best-effort INV-54 cleanup: the PR is already terminal, so no retry route is added.
    itp_transition_state "$ISSUE_NUMBER" "reviewing" "" 2>/dev/null || true
    RESULT_PARSED=true
    exit 0
    ;;
  head-changed|read-failed)
    _preflight_retry_cause="mergeable-read-failed"
    _preflight_retry_message="Review preflight could not obtain two stable PR state/HEAD snapshots; re-queuing non-substantively without emitting stale-HEAD disposition evidence."
    if [[ "$PREFLIGHT_ACTION" == "head-changed" ]]; then
      _preflight_retry_cause="head-changed"
      _preflight_retry_message="PR #${PR_NUMBER} HEAD changed during mergeability preflight; re-queuing review so the new HEAD is evaluated without stale evidence."
    fi
    REVIEW_CRASH_RETRY_STATE="pending-review"
    REVIEW_CRASH_RETRY_CAUSE="$_preflight_retry_cause"
    if _review_requeue_preflight \
        "$ISSUE_NUMBER" "$_preflight_retry_cause" "$_preflight_retry_message"; then
      RESULT_PARSED=true
      exit 0
    fi
    # RESULT_PARSED remains false so cleanup retries the selected pending-review
    # target. No HEAD-bound routing evidence exists, so pending-dev would
    # recreate the issue #540 orphan.
    exit 1
    ;;
  conflict-rebase)
    # Fail-safe before the first durable write. An abrupt exit between writes
    # must retry review, never let cleanup manufacture partial pending-dev
    # routing evidence.
    REVIEW_CRASH_RETRY_STATE="pending-review"
    REVIEW_CRASH_RETRY_CAUSE="preflight-write-failed"
    _preflight_route_rc=0
    _review_route_conflict \
      "$ISSUE_NUMBER" "$PR_NUMBER" "$PR_HEAD_SHA" "$PR_BRANCH" "$BASE_BRANCH" \
      "pre-fanout" || _preflight_route_rc=$?
    if _review_finish_required_pending_dev_route \
        "$_preflight_route_rc" \
        "Issue #${ISSUE_NUMBER} moved to pending-dev for conflict rebase before E2E/fan-out." \
        "Conflict preflight could not persist every required routing input; re-queuing review to retry the missing idempotent write."; then
      exit 0
    fi
    exit 1
    ;;
  mergeable-unknown)
    # Arm the safe retry target before either required write starts.
    REVIEW_CRASH_RETRY_STATE="pending-review"
    REVIEW_CRASH_RETRY_CAUSE="preflight-write-failed"
    _preflight_route_rc=0
    _review_route_mergeable_unknown "$ISSUE_NUMBER" "$PR_HEAD_SHA" \
      || _preflight_route_rc=$?
    if _review_finish_required_pending_dev_route \
        "$_preflight_route_rc" \
        "Issue #${ISSUE_NUMBER} moved to pending-dev after persistent preflight UNKNOWN; dispatcher retry caps own convergence." \
        "Mergeability preflight could not persist every required UNKNOWN routing input; re-queuing review to retry the missing idempotent write."; then
      exit 0
    fi
    exit 1
    ;;
  *)
    log "ERROR: mergeability preflight returned unknown action '${PREFLIGHT_ACTION}'"
    exit 1
    ;;
esac

log "PR branch: ${PR_BRANCH:-UNKNOWN} (HEAD: ${PR_HEAD_SHA:0:7})"

# ---------------------------------------------------------------------------
# Extract PR preview URL (conditional on E2E config)
# ---------------------------------------------------------------------------
PREVIEW_URL=""

if [[ "${E2E_ACTIVE:-false}" == "true" && -n "${E2E_PREVIEW_URL_PATTERN:-}" ]]; then
  log "Extracting preview URL for PR #${PR_NUMBER}..."

  # Build expected URL from config, replacing {N} with PR number
  PREVIEW_URL="${E2E_PREVIEW_URL_PATTERN//\{N\}/$PR_NUMBER}"

  # Also try to extract from PR comments (may contain a more specific URL).
  # [INV-87]/[W1c2]: chp_pr_view <PR> "comments" (normalized-shape contract per
  # #398) returns `{comments:[{id,author,body,createdAt}]}` ascending; caller
  # runs plain jq over that shape (`-q` no longer crosses the seam). The URL
  # scrape (`grep -oP … | head -1`) stays caller-side; fail-soft `|| true` is
  # preserved.
  COMMENT_URL=$(chp_pr_view "$PR_NUMBER" "comments" 2>/dev/null \
    | jq -r '[.comments[].body | select(contains("Preview"))] | last' 2>/dev/null \
    | grep -oP 'https://[^\s"]+' | head -1 || true)
  PREVIEW_URL="${COMMENT_URL:-$PREVIEW_URL}"

  if [[ -n "$PREVIEW_URL" ]]; then
    log "Found preview URL: ${PREVIEW_URL}"
  else
    log "WARNING: No preview URL found"
  fi
else
  log "E2E verification disabled or no preview URL pattern configured."
fi

# ---------------------------------------------------------------------------
# Screenshot upload availability
# ---------------------------------------------------------------------------
if [[ "${E2E_SCREENSHOT_UPLOAD:-false}" == "true" && -x "${PROJECT_DIR}/skills/autonomous-review/scripts/upload-screenshot.sh" ]]; then
  SCREENSHOT_UPLOAD_AVAILABLE="true"
  log "Screenshot upload script available"
else
  SCREENSHOT_UPLOAD_AVAILABLE="false"
  if [[ "${E2E_ACTIVE:-false}" == "true" ]]; then
    log "WARNING: Screenshot upload not available (set E2E_SCREENSHOT_UPLOAD=true and ensure upload-screenshot.sh is executable)"
  fi
fi

# ---------------------------------------------------------------------------
# Build review prompt
# ---------------------------------------------------------------------------
# PR state, branch, and full HEAD were resolved and pinned by INV-147 before
# preview/E2E setup. Do not refresh them here: all downstream evidence belongs
# to that preflight-confirmed HEAD.

# ---------------------------------------------------------------------------
# Issue #449 (R1), redefined head-agnostic by issue #475 [INV-129]:
# review-round counter — feeds the severity-aware blocking ratchet's floor
# (lib-review-severity.sh::shouldBlockFinding) and the round-1-vs-round>1
# prompt wording below. REVIEW_ROUND is the length of the current series of
# consecutive decided `failed-substantive` rounds (plus 1), accumulating
# ACROSS head changes — the original (issue #449) head-scoped
# reset-on-every-push semantics never let the floor loosen in an ACTIVE
# dev↔review loop (a new fix commit every round), so a loop sustained by a
# new P2/P3 finding each round was bounded by no mechanism at all. `head` is
# now forensic-only (recorded in the marker, not a reset key) — resets happen
# via explicit channels: a `passed`/`failed-non-substantive` `review-verdict`
# trailer, an INV-127 trip report, or an explicit `round=0` marker (R3,
# posted on every PASS round). See `_review_round_prior_marker`
# (lib-review-round.sh) for the cutoff-then-scan algorithm, mirroring
# INV-127's own `_review_cap_prior_marker`.
#
# Unlike the pre-#475 code, an empty PR_HEAD_SHA (a transient chp_pr_view
# failure) no longer forces round=1/skips the marker — that guard existed
# solely to prevent head-KEY contamination, which no longer applies now that
# the head is forensic-only (`_review_round_marker` renders an empty head as
# the literal placeholder "unknown", mirroring `_review_cap_marker`). An
# empty-head round both counts normally and posts its marker.
_rr_comments_json=$(itp_list_comments "$ISSUE_NUMBER" 2>/dev/null || echo "[]")
_rr_prior_marker=$(_review_round_prior_marker "$_rr_comments_json")
REVIEW_ROUND=$(_review_round_next_count "$_rr_prior_marker")
# Human-readable floor label for the log line only — the authoritative
# per-round floor lives in shouldBlockFinding (lib-review-severity.sh).
if [[ "$REVIEW_ROUND" -le 2 ]]; then
  _rr_floor_label="P0-P3"
elif [[ "$REVIEW_ROUND" -le 4 ]]; then
  _rr_floor_label="P0-P2"
else
  _rr_floor_label="P0-P1"
fi
log "Issue #449: review round ${REVIEW_ROUND} for HEAD ${PR_HEAD_SHA:0:7} (severity-ratchet floor: ${_rr_floor_label})."
# [P1] #2 (#449 review): the marker is intentionally NOT posted here. Posting
# it this early — before the E2E gate, the pre-fan-out smoke gate, or the
# review fan-out have even run — means a crash/no-verdict round (malformed
# output, an unavailable agent, an E2E-gate short-circuit) still advances the
# counter that feeds the severity ratchet's floor: a couple of infra retries
# on the SAME head could put the very first COMPLETED review at round 3+,
# silently demoting P2/P3 findings before any real review ever ran. The
# marker is posted instead right after `AGGREGATE` is computed below, gated
# on a DECIDED verdict (pass/fail) — see that site for the persistence
# rationale (mirrors INV-122's own "must persist every round" fix, but only
# once a round has genuinely completed).

# Verdict-detection bindings: actor + time window + body-trailer
# presence. Replaces the prior session-id-only binding (which depended
# on the agent echoing the wrapper's UUID verbatim).
#
# WRAPPER_START_TS — ISO-8601 UTC captured BEFORE run_agent. Verdict
# comments older than this are stale (prior tick) and ignored.
WRAPPER_START_TS=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
# [INV-70] Metrics: epoch start (for wrapper_end duration) + wrapper_start event.
# Best-effort, observe-only — never affects review behavior.
METRICS_START_TS=$(date +%s 2>/dev/null || echo 0)
if declare -F metrics_emit >/dev/null 2>&1; then
  metrics_emit wrapper_start side=review "issue=${ISSUE_NUMBER}" \
    "agent=${AGENT_CMD:-claude}" "run_id=${RUN_ID:-}" || true
fi
# BOT_LOGIN — the bot identity this wrapper authenticates as. We need
# the diagnostic on failure (token expired, GH App perms reduced, rate
# limit, etc.) so the operator can debug, but we deliberately limit
# what we log: a 200-char head of stderr only, no full body. `gh api`
# stderr is a JSON error body which is generally safe to log, but
# truncation is defense-in-depth against a future gh release that
# might surface request-context headers.
_bot_login_raw=$(gh api user --jq '.login' 2>&1) && BOT_LOGIN="$_bot_login_raw" || {
  log "WARNING: gh api user failed; verdict detector falling back to session-id binding. stderr (truncated): ${_bot_login_raw:0:200}"
  BOT_LOGIN=""
}
# A literal "null" string can come back from `--jq '.login'` if /user
# returns null (rare App-token misconfig). Treat as failure.
if [[ "$BOT_LOGIN" == "null" || -z "$BOT_LOGIN" ]]; then
  [[ "$BOT_LOGIN" == "null" ]] && log "WARNING: gh api user returned null login; falling back to session-id binding"
  BOT_LOGIN=""
fi
if [[ -n "$BOT_LOGIN" ]]; then
  log "Verdict will bind to actor=${BOT_LOGIN}, createdAt >= ${WRAPPER_START_TS}, body must contain 'Review Session'"
fi

# E2E_MODE=command: substitute the literal `${PR_NUMBER}` placeholder in
# command-mode fields so the agent receives a fully-resolved command
# string. Operators write the placeholder in autonomous.conf with single
# quotes to defer expansion (e.g.
# E2E_COMMAND='bash scripts/e2e.sh pr-${PR_NUMBER}').
#
# `:-` defaults are required: under `set -u`, `${VAR//pat/repl}` against
# an unset VAR aborts the wrapper. E2E_COMMAND_PRE_HOOKS is documented
# as optional; without the default an operator who simply omits the
# line crashes the wrapper before the agent ever runs.
E2E_COMMAND_RENDERED=""
E2E_COMMAND_PRE_HOOKS_RENDERED=""
E2E_COMMAND_EVIDENCE_PARSER_RENDERED=""
if [[ "${E2E_MODE:-none}" == "command" ]]; then
  if [[ -z "$PR_NUMBER" ]]; then
    log "ERROR: E2E_MODE=command but PR_NUMBER is empty — refusing to render"
    log "       a placeholder-substituted command that would target the wrong PR."
    exit 1
  fi
  E2E_COMMAND_RENDERED="${E2E_COMMAND:-}"
  E2E_COMMAND_RENDERED="${E2E_COMMAND_RENDERED//\$\{PR_NUMBER\}/${PR_NUMBER}}"
  E2E_COMMAND_PRE_HOOKS_RENDERED="${E2E_COMMAND_PRE_HOOKS:-}"
  E2E_COMMAND_PRE_HOOKS_RENDERED="${E2E_COMMAND_PRE_HOOKS_RENDERED//\$\{PR_NUMBER\}/${PR_NUMBER}}"
  E2E_COMMAND_EVIDENCE_PARSER_RENDERED="${E2E_COMMAND_EVIDENCE_PARSER:-}"
  E2E_COMMAND_EVIDENCE_PARSER_RENDERED="${E2E_COMMAND_EVIDENCE_PARSER_RENDERED//\$\{PR_NUMBER\}/${PR_NUMBER}}"
fi

# build_review_prompt <agent_name> <agent_session_id>
#
# Renders the full review prompt for ONE review agent. Echoes the prompt on
# stdout. Parameterized (INV-40, #166) so each agent in a multi-agent fan-out
# gets:
#   - its OWN Review Session UUID (the second arg) — distinct per agent so
#     verdict comments don't collapse under a shared GitHub identity;
#   - a `Review Agent: <agent_name>` discriminator instruction so the wrapper
#     can attribute that agent's verdict comment via a per-agent jq query
#     (INV-40 / amended INV-20);
#   - the correct checklist branch for ITS CLI (the kiro branch keys on the
#     per-agent name, not the global $AGENT_CMD, so a mixed "agy kiro" list
#     gives kiro the kiro checklist and agy the full checklist).
#
# For the single-agent default (REVIEW_AGENTS_LIST=("$AGENT_CMD")), this is
# called once with the wrapper's lone agent + session id.
#
# INV-46 (#182): the prompt NO LONGER contains any E2E EXECUTION block. The
# wrapper runs E2E ONCE in a dedicated lane before the fan-out (Phase A) and
# posts the evidence as a PR comment; this prompt instead tells the agent to READ
# that posted evidence as input. Review agents are PURE code reviewers — they do
# not run, and are not told to run, E2E.
build_review_prompt() {
  local _agent_name="$1"
  local _agent_session_id="$2"
  # INV-78 (#233): the per-agent verdict-artifact path the wrapper provisioned.
  # Optional 3rd arg so the existing 2-arg test callers (build_review_prompt
  # <name> <sid>) keep working — when empty the artifact section is omitted and
  # the prompt is byte-for-byte the legacy comment-only flow.
  local _verdict_artifact_path="${3:-}"
  # [INV-100] (#355): the LITERAL comment-fallback verdict-body path inside the
  # per-lane scratch dir the fan-out loop provisioned for THIS agent
  # (`LANE_DIR=$(mktemp -d "/tmp/review-${PROJECT_ID}-${agent}-${ISSUE_NUMBER}-XXXXXX")`,
  # `${LANE_DIR}/verdict.md`) — supersedes #354's
  # `/tmp/verdict-${_agent_name}-${ISSUE_NUMBER}-${_agent_session_id}.md` form.
  # The mktemp suffix removes the dependency on session-id availability at
  # RENDER time: codex/opencode mint their thread/session id AFTER launch, so
  # #354's `${_agent_session_id}` token could still be EMPTY here for those
  # CLIs, collapsing the path back to the cross-project-collidable
  # `/tmp/verdict-codex-<issue>-.md` shape. Optional 4th arg so 2/3-arg legacy
  # test callers keep working — when empty, self-provision a lane dir with the
  # SAME mechanism (not a session-id-keyed literal), so every caller still gets
  # a collision-free, render-time-independent path.
  local _verdict_body_path="${4:-}"
  if [[ -z "$_verdict_body_path" ]]; then
    _verdict_body_path="$(_verdict_body_lane_dir "${PROJECT_ID:-}" "${_agent_name}" "${ISSUE_NUMBER:-}")/verdict.md"
  fi
  # [INV-60] (#208): resolve THIS agent's review model for the verdict trailer
  # exactly as the `Reviewed HEAD:` trailer (~`_REVIEW_HEAD_MODEL` below) and the
  # INV-58 fan-out label do — and interpolate it as the 6th `post-verdict.sh` arg
  # in every verdict-post example so the verdict comment shows the model that
  # produced it. Use the HONESTY-aware label resolver (`_resolve_review_agent_model_label`,
  # issue #220), NOT the bare launch resolver: for an `agy` member whose resolved
  # id is dropped by INV-50 (agy validates `--model` against `agy models` and
  # silently runs its default), the label renders the agy default rather than the
  # dropped id — so the verdict comment doesn't assert a model agy never ran.
  # claude/kiro/codex (which honor `--model`) are unaffected — their resolved id
  # is shown verbatim. The helper is a pure env+`agy models`-cache lookup, fail-safe
  # under `set -euo pipefail`, so it is safe in the prompt-render context.
  local _agent_model
  _agent_model=$(_resolve_review_agent_model_label "${_agent_name}")
  _agent_model="${_agent_model:-sonnet}"
  local _knowledge_prompt=""
  # Extracted prompt fixtures can omit the library; real wrappers source it above.
  if declare -F render_session_knowledge_prompt >/dev/null 2>&1; then
    _knowledge_prompt="$(render_session_knowledge_prompt review "review-${_agent_session_id}")"
  fi
  cat <<EOF
You are reviewing PR #${PR_NUMBER} for issue #${ISSUE_NUMBER} in the ${REPO} project.
PR branch: ${PR_BRANCH:-UNKNOWN}
${_knowledge_prompt}
$(if [[ "${_agent_name}" == "codex" ]]; then
  # INV-62 (#218): the codex review lane runs the purpose-built \`codex review\`
  # subcommand (lib-review-codex.sh::_run_codex_review), which AUTO-SCOPES the diff
  # to the PR's merge target and fetches it itself — natively multi-step, no
  # one-turn budget. So this prompt does NOT inline the diff (the old INV-55
  # DIFF_START/DIFF_END block, the resume loop, and the JSONL verdict parser are
  # all DELETED — that machinery only existed to work around single-turn
  # \`codex exec\`). The prompt only carries the decision-gate rules + the verdict
  # format + the post-verdict instruction. It also asks codex to prefix each
  # blocking finding with \`[P1]\` so the wrapper's stdout fallback can classify a
  # FAIL even if codex's review output never reaches a self-posted verdict comment.
  cat <<CODEX_REVIEW_NOTE

## You are running inside \`codex review\` (INV-62)

The PR diff is already SCOPED to this PR's merge target and available to you —
\`codex review\` fetches it for you. You do NOT need to run \`git diff\` or
$(provider_prompt_fragment review.codex_gh_pr_diff_reconstruct)

$(_review_severity_prompt_block "$REVIEW_ROUND")

After your analysis, post your verdict via \`bash scripts/post-verdict.sh\`
(the helper described in the Decision section
$(provider_prompt_fragment review.codex_do_not_hand_roll)
you raised a finding at or above the configured blocking floor, a PASS otherwise.
Keep lower-severity findings visible as non-blocking notes.
CODEX_REVIEW_NOTE
fi)

## Step 0: Merge Conflict Resolution — MANDATORY PRE-REVIEW

Before doing anything else, check the PR mergeable status and rebase if needed.

Quick reference:
$(provider_prompt_fragment review.check_mergeable "${PR_NUMBER}" "${REPO}")
2. If "MERGEABLE" — proceed to the review checklist below
3. If "CONFLICTING" — rebase the PR branch onto ${BASE_BRANCH}:
   \`\`\`bash
   git fetch origin ${BASE_BRANCH} ${PR_BRANCH}
   # [INV-100] (#355): idempotent pre-clean — a crashed prior lane (this
   # project, this agent, this PR) can leave this exact dir behind; remove it
   # BEFORE \`git worktree add\` so a retry never wedges on a stale worktree.
   git worktree remove --force /tmp/rebase-${PROJECT_ID}-${_agent_name}-pr-${PR_NUMBER} 2>/dev/null || rm -rf /tmp/rebase-${PROJECT_ID}-${_agent_name}-pr-${PR_NUMBER}
   git worktree add /tmp/rebase-${PROJECT_ID}-${_agent_name}-pr-${PR_NUMBER} ${PR_BRANCH}
   cd /tmp/rebase-${PROJECT_ID}-${_agent_name}-pr-${PR_NUMBER}
   git rebase origin/${BASE_BRANCH}
   # If rebase succeeds:
   git push --force-with-lease origin ${PR_BRANCH}
   cd -
   git worktree remove /tmp/rebase-${PROJECT_ID}-${_agent_name}-pr-${PR_NUMBER}
   # Wait for CI to restart
   sleep 10
   $(provider_prompt_fragment review.watch_ci_checks "${PR_NUMBER}")
   \`\`\`
4. If rebase fails (conflicts) — FAIL the review with "[BLOCKING] Merge conflict with ${BASE_BRANCH}".
   Include the list of conflicting files and step-by-step instructions for the dev agent:
   \`git fetch origin ${BASE_BRANCH}\`, \`git rebase origin/${BASE_BRANCH}\`, resolve conflicts, \`git rebase --continue\`,
   \`git push --force-with-lease origin ${PR_BRANCH}\`. Then exit.
5. If "UNKNOWN" — wait 10s and retry up to 3 times

## Step 0.5: Requirement Drift Detection — MANDATORY PRE-REVIEW

$(provider_prompt_fragment review.requirement_drift_gh_issue_view "${ISSUE_NUMBER}" "${ISSUE_NUMBER}" "${REPO}")

Look for:
- Scope changes ("remove", "no longer", "drop", "don't support", "instead of")
- New requirements added after the original issue
- Corrections or clarifications from the repo owner (@${REPO_OWNER})
- Explicit instructions to the dev agent that may not yet be reflected in the PR code

**If any requirement change is found that the PR code does NOT reflect, this is a [BLOCKING] Requirement drift finding.** Quote the comment and list the specific code that needs updating.

## Review Checklist
Verify ALL of the following were completed:

1. [ ] Design canvas created when required by change scope or repository policy
2. [ ] Git worktree used (branch name starts with feat/, fix/, etc.)
3. [ ] Required test cases documented; existing regression tests may cover a small fix
4. [ ] Unit tests written and passing
5. [ ] E2E tests written/updated if UI changes
6. [ ] CI checks all passing
$(if [[ "${_agent_name:-claude}" != "kiro" ]]; then cat <<'CHECKLIST_EXTRA'
7. [ ] code-simplifier review passed
8. [ ] PR review agent review passed
9. [ ] Reviewer bot findings addressed
10. [ ] PR description follows template
CHECKLIST_EXTRA
else cat <<'CHECKLIST_KIRO'
7. [ ] Reviewer bot findings addressed
8. [ ] PR description follows template
CHECKLIST_KIRO
fi)

## Acceptance Criteria Verification — MANDATORY
Read the issue body for an \`## Acceptance Criteria\` section. For EACH criterion:
1. Verify whether the PR implementation satisfies it (check code, tests, build output)
2. If verified, mark the checkbox as complete using the mark-issue-checkbox script:
   \`\`\`bash
   bash scripts/mark-issue-checkbox.sh ${REPO_OWNER} ${REPO_NAME} ${ISSUE_NUMBER} "the exact checkbox text"
   \`\`\`
3. If NOT verified, leave unchecked and include it in your review findings

## Review Process
1. Read the issue body to understand requirements
2. Read ALL issue comments to detect requirement changes (Step 0.5 above)
3. $(if [[ "${_agent_name}" == "codex" ]]; then provider_prompt_fragment review.codex_diff_step; else echo "Read the PR diff to verify implementation"; fi)
4. Verify acceptance criteria (see above)
$(provider_prompt_fragment review.check_ci_checks "${PR_NUMBER}")
6. Verify test coverage and quality
7. Check for security issues, code quality, and best practices
8. Trigger and verify configured review bots (see below)$(if [[ -z "$REVIEW_BOTS_VALIDATED" ]]; then printf '\n   (REVIEW_BOTS is empty — bot-review enforcement is disabled for this project.)'; fi)

$(render_bot_review_section "$REVIEW_BOTS_VALIDATED" "$PR_NUMBER" "$REPO")

$(if [[ "${E2E_ACTIVE:-false}" == "true" ]]; then
  # INV-49 (#183): when the command-mode E2E lane produced a VALIDATED structured
  # AC-coverage artifact, prefer the DETERMINISTIC map over LLM-parsing the
  # free-form markdown table — the latter is the weak link (re-worded header /
  # merged cell / truncated row → a missed failing criterion). An empty/absent/
  # rejected sidecar (parser didn't emit one, or it was malformed, or the lane
  # disarmed it) yields the exact #182 free-form double-check below — no change.
  #
  # TOCTOU defense (INV-49 sub-rule 5): the sidecar is a predictable, exported
  # /tmp path that PR-controlled E2E/parser code could overwrite AFTER the lane
  # validated it. So DO NOT trust its bytes with a plain `cat` — re-run the SAME
  # jq validation here, at prompt-read time, and interpolate only the freshly
  # re-validated, canonicalized object. _revalidate_ac_coverage_file echoes EMPTY
  # for an unset var / missing-empty file / now-malformed-or-replaced content.
  _ac_map=$(_revalidate_ac_coverage_file)
  if [[ -n "$_ac_map" ]]; then cat <<E2E_AC_STRUCTURED
## E2E Evidence — READ AS INPUT (the wrapper already ran E2E once, INV-46)

**You do NOT run E2E.** The wrapper ran the project's E2E verification ONCE in a
dedicated lane BEFORE this review and posted the evidence as a PR comment. Your
job is to double-check acceptance-criteria coverage — not to re-run any build,
deploy, verify command, or browser flow.

### Structured AC-coverage map (INV-49) — PREFER THIS over the markdown table

The wrapper's evidence parser emitted a machine-readable AC-coverage map. Verify
each acceptance criterion from THIS map (deterministic) — do NOT LLM-parse the
free-form markdown table for criteria the map already covers:

\`\`\`json
${_ac_map}
\`\`\`

1. For EACH \`## Acceptance Criteria\` item in the issue body, find its entry in
   the map (match by criterion id or text). A value of \`"fail"\` is a review
   finding; \`"pass"\` is covered.
2. If an acceptance criterion is NOT present as a key in the map, fall back to
   cross-checking it against the posted free-form evidence comment:
   $(provider_prompt_fragment review.e2e_fetch_comment "${PR_NUMBER}" "${REPO}")
3. Do NOT FAIL the review merely because you cannot re-run E2E yourself — the
   wrapper's E2E hard gate (INV-46) already decided pass/fail, and a gate FAIL
   would have prevented this review from running. Treat the map + evidence as
   authoritative input; raise findings only for a \`"fail"\` entry, an
   uncovered-and-contradicted criterion, or code-quality / requirement-drift.
E2E_AC_STRUCTURED
  else cat <<E2E_EVIDENCE_INPUT
## E2E Evidence — READ AS INPUT (the wrapper already ran E2E once, INV-46)

**You do NOT run E2E.** The wrapper ran the project's E2E verification ONCE in a
dedicated lane BEFORE this review and posted the evidence as a PR comment. Your
job is to READ that posted evidence and double-check it against the issue's
acceptance criteria — not to re-run any build, deploy, verify command, or
browser flow.

1. Fetch the posted E2E evidence comment from the PR:
   $(provider_prompt_fragment review.e2e_fetch_comment "${PR_NUMBER}" "${REPO}")
2. Cross-check the evidence's results table against EACH \`## Acceptance Criteria\`
   item in the issue body. If a criterion that names a verifiable artifact
   (file path, S3 key, DDB row state, log line, count, screenshot) is NOT
   covered by — or is contradicted by — the evidence, that is a review finding.
3. Do NOT FAIL the review merely because you cannot re-run E2E yourself — the
   wrapper's E2E hard gate (INV-46) already decided pass/fail on the lane's exit
   code + the posted evidence, and a gate FAIL would have prevented this review
   from running at all. Treat the evidence as authoritative input; raise
   findings only for genuine gaps between the evidence and the acceptance
   criteria, or for code-quality / requirement-drift issues.
E2E_EVIDENCE_INPUT
  fi
fi)
${_DIFF_CAP_PROMPT_NOTE:-}

## Decision
After thorough review:
$(if [[ "${_agent_name}" != "codex" ]]; then _review_severity_prompt_block "$REVIEW_ROUND"; fi)
$(if [[ -n "${_verdict_artifact_path}" ]]; then cat <<VERDICT_ARTIFACT_INSTRUCTION

**PRIMARY — write the verdict artifact (INV-78, #233)**: the wrapper now reads
your verdict from a typed JSON FILE, not from your comment. Write a
schema-validated verdict artifact (conforming to
\`docs/pipeline/schemas/verdict-artifact.schema.json\`) to:

  ${_verdict_artifact_path}

Write it through the deterministic artifact helper. The helper reads stdin,
writes a private temp file in the same directory, and atomically renames it to
\`\$VERDICT_ARTIFACT_PATH\`, so the wrapper never sees a torn half-written file:

\`\`\`bash
bash scripts/write-verdict-artifact.sh <<'VERDICT_JSON'
  {
    "schema_version": 1,
    "verdict": "<PASS|FAIL>",
    "blockingFindings": [
      {
        "title": "...",
        "detail": "...",
        "file": "...",
        "line": 0,
        "severity": "P1",
        "actionable_by_dev_agent": true,
        "requires_human": false,
        "requires_privileged_token": false,
        "blocking_for_merge": true,
        "recommended_next_owner": "dev_agent"
      }
    ],
    "nonBlockingFindings": [],
    "runId": "${_agent_session_id}",
    "agent": "${_agent_name}",
    "model": "${_agent_model}"
  }
VERDICT_JSON
\`\`\`

Schema rules the wrapper ENFORCES (a malformed artifact is surfaced LOUDLY on the
issue, NOT silently ignored):
- \`schema_version\` MUST be \`1\`; \`verdict\` MUST be \`"PASS"\` or \`"FAIL"\`.
- \`verdict: "FAIL"\` MUST carry at least one entry in \`blockingFindings\`; a PASS
  MUST have \`blockingFindings\` empty/absent. (FAIL ⇔ ≥1 blocking finding.)
- \`runId\` MUST be \`${_agent_session_id}\` and \`agent\` MUST be \`${_agent_name}\`.

**Severity tagging (issue #449, R1) — set \`severity\` on EVERY blocking finding**:
use exactly one of \`"P0"\`, \`"P1"\`, \`"P2"\`, or \`"P3"\` (the vocabulary defined
above) so the wrapper's configured blocking policy can score this finding correctly. A
finding with \`severity\` OMITTED is treated as UNSCOREABLE and ALWAYS blocks —
so omitting it is never a way to make a low-severity finding non-blocking; only
an HONEST \`"P2"\`/\`"P3"\` tag can do that when below the configured floor.
Put advisory findings in \`nonBlockingFindings\`; a review with only advisory
findings is PASS, with an empty \`blockingFindings\` array.

**Per-finding actionability classification ([INV-92], #298)** — for EACH blocking
finding, classify WHO can fix it so the dispatcher does not re-dispatch the dev
agent on a finding it provably cannot act on (these five fields are OPTIONAL; omit
them and the wrapper defaults each finding to dev-actionable, i.e. today's
behavior):
- \`actionable_by_dev_agent\` (boolean) — \`true\` iff the autonomous dev agent can
  fix it by editing code and pushing a commit. Set it \`false\` ONLY when the
  finding requires a HUMAN or a token scope the dev agent's scoped token lacks.
- \`requires_human\` (boolean), \`requires_privileged_token\` (boolean),
  \`blocking_for_merge\` (boolean), \`recommended_next_owner\`
  (\`"dev_agent"\`|\`"human"\`|\`"maintainer"\`).
$(review_protected_paths_prompt_rule)
- The wrapper RE-DERIVES the aggregate routing signal from this validated JSON
  (it does NOT trust a self-reported summary), so classify each finding HONESTLY.

Write the artifact FIRST, then ALSO post the human-facing verdict comment via
\`post-verdict.sh\` below (the comment stays for humans + as a fallback channel).
VERDICT_ARTIFACT_INSTRUCTION
fi)

**CRITICAL — verdict phrasing**: the wrapper script polls for your
verdict comment by matching specific keywords. If your comment doesn't
contain one of the recognized phrasings, the wrapper falls through to
the FAILED branch and the dispatcher will eventually mark the issue
\`stalled\` after \`MAX_RETRIES\` (closes #95). Use the EXACT prefix
shown below — alternative phrasings like "APPROVED FOR MERGE" or "LGTM"
also work, but stick to the canonical form when possible.

**CRITICAL — how to post the verdict (INV-56)**: post your verdict comment
**only** through the deterministic helper \`bash scripts/post-verdict.sh\`.
$(provider_prompt_fragment review.verdict_no_bare_issue_comment)
multi-line \`--body\` is mis-escaped by some CLIs and the comment silently
never lands, which makes the wrapper drop you as \`unavailable\`. The helper
forms the \`gh\` call itself from a body FILE, so multi-line findings with
backticks/quotes can't be mangled. The helper also APPENDS the two
load-bearing trailer lines for you — so you do NOT hand-write them:

  > Review Session: \`${_agent_session_id}\`
  > Review Agent: ${_agent_name} (model: ${_agent_model})

The \`Review Agent: ${_agent_name}\` line is load-bearing — when more than
one review agent runs against this same PR under the same GitHub identity,
the wrapper attributes each verdict to its agent by matching the
\`Review Agent: <name>\` discriminator (INV-40). The helper writes it from
the arguments you pass, so it is always correct — pass the agent name
\`${_agent_name}\`, the session id \`${_agent_session_id}\`, and the model
\`${_agent_model}\` exactly (the model is the 6th arg; the helper folds it into
the \`Review Agent:\` line as \`(model: …)\` so the verdict comment records which
model produced it — INV-60).

**IMPORTANT — use this EXACT path, do not substitute your own**: \`${_verdict_body_path}\`
is the path the wrapper rendered for THIS run (also exported as \`\$VERDICT_BODY_FILE\`
in your environment). \`post-verdict.sh\` REJECTS any other body-file path when that
variable is set — copy the concrete path below verbatim, never a template with
\`\${...}\` tokens in it.

Helper usage (verdict comment ONLY — keep using bare \`gh\` for reads like
$(provider_prompt_fragment review.gh_pr_view_checks_parenthetical)
\`\`\`bash
# Write your verdict body to a file (a FILE avoids shell-quoting mangling):
bash scripts/write-verdict-body.sh <<'VERDICT'
<your one-line PASS summary, or the numbered findings list>
VERDICT
# Then post it (the helper prepends the canonical first line + appends the trailer):
bash scripts/post-verdict.sh ${ISSUE_NUMBER} <pass|fail> ${_verdict_body_path} ${_agent_name} ${_agent_session_id} '${_agent_model}'
\`\`\`

- If ALL checklist items pass AND code quality is good$(if [[ "${E2E_ACTIVE:-false}" == "true" ]]; then echo " AND the wrapper-posted E2E evidence covers the acceptance criteria"; fi) AND no requirement drift detected:
  Post your verdict via the helper with the **\`pass\`** argument. Your body
  should read like
  **\`Review PASSED - All checklist items verified, code quality good.$(if [[ "${E2E_ACTIVE:-false}" == "true" ]]; then echo " E2E evidence reviewed (run once by the wrapper, INV-46)."; fi) No requirement drift.\`**
  (a body that doesn't already start with \`Review PASSED\` gets that exact
  prefix prepended by the helper). Concretely:
  \`\`\`bash
  bash scripts/write-verdict-body.sh <<'VERDICT'
  All checklist items verified, code quality good. No requirement drift.
  VERDICT
  bash scripts/post-verdict.sh ${ISSUE_NUMBER} pass ${_verdict_body_path} ${_agent_name} ${_agent_session_id} '${_agent_model}'
  \`\`\`
  Then exit.

- If ANY item fails$(if [[ "${E2E_ACTIVE:-false}" == "true" ]]; then echo " OR the posted E2E evidence does NOT cover an acceptance criterion"; fi) OR requirement drift is detected:
  Post your verdict via the helper with the **\`fail\`** argument. Your body
  is a numbered list of each failing item, EACH TAGGED with its severity
  (\`[P0]\`-\`[P3]\`, see above) with specific remediation
  instructions (a body that doesn't already start with \`Review findings:\`
  gets that exact prefix prepended by the helper).$(if [[ "${E2E_ACTIVE:-false}" == "true" ]]; then echo "
  For any E2E gap, quote the relevant row of the posted evidence comment (the wrapper ran E2E once — do NOT re-run it)."; fi) Concretely:
  \`\`\`bash
  bash scripts/write-verdict-body.sh <<'VERDICT'
  1. [P1] <first finding + remediation>
  2. [P3] <second finding + remediation>
  VERDICT
  bash scripts/post-verdict.sh ${ISSUE_NUMBER} fail ${_verdict_body_path} ${_agent_name} ${_agent_session_id} '${_agent_model}'
  \`\`\`
  Then exit.

The helper exits non-zero if the post fails — if it does, the comment did
NOT land; surface that, do not pretend the verdict was posted.

IMPORTANT: Work autonomously. Be thorough but fair. Focus on correctness and compliance.
$(if [[ "${E2E_ACTIVE:-false}" == "true" ]]; then echo "Reviewing the wrapper-posted E2E evidence against the acceptance criteria is MANDATORY — do NOT skip it, do NOT treat it as optional. You do NOT re-run E2E (the wrapper ran it once, INV-46)."; fi)
EOF
}

# ---------------------------------------------------------------------------
# Run review agent(s) — multi-agent fan-out (INV-40, #166)
# ---------------------------------------------------------------------------
# REVIEW_AGENTS_LIST is ("$AGENT_CMD") in the single-agent default (N=1) and
# the full list (e.g. agy kiro) when AGENT_REVIEW_AGENTS is set. We fan out
# one parallel subshell per agent, each with its OWN minted SESSION_ID, its
# OWN per-agent AGENT_CMD override, its OWN log, and (INV-38) the launcher
# neutralized for non-claude members. The single shared review-N.pid file and
# the `reviewing` label are NOT touched by the fan-out — they remain the
# wrapper's, so the dispatcher's PID model and the state machine are unchanged.
#
# Export E2E credentials as env vars (not in prompt) for agent to read at runtime
if [[ "${E2E_ACTIVE:-false}" == "true" ]]; then
  export E2E_TEST_USER_EMAIL="${E2E_TEST_USER_EMAIL:-}"
  export E2E_TEST_USER_PASSWORD="${E2E_TEST_USER_PASSWORD:-}"
fi

# Command-mode: export PR_NUMBER and PR_HEAD_SHA so the project's
# E2E_COMMAND / parser scripts can read them. This is required by the
# evidence-block contract (parser must embed PR_HEAD_SHA in the marker
# for stale-evidence guard) and convenient for verify commands that use
# the unbraced shell form `$PR_NUMBER` after a future opt-in. Today
# unbraced is rejected at config-validation time, but parsers commonly
# read these.
if [[ "${E2E_MODE:-none}" == "command" ]]; then
  export PR_NUMBER="${PR_NUMBER}"
  export PR_HEAD_SHA="${PR_HEAD_SHA:-}"
  # INV-49 (#183): the command-mode E2E lane writes the OPTIONAL structured
  # AC-coverage artifact (validated JSON, or empty when the parser doesn't emit
  # one / it's malformed) to this per-round sidecar. The review fan-out reads it
  # to verify acceptance criteria DETERMINISTICALLY instead of LLM-parsing the
  # free-form evidence comment; an empty/absent sidecar falls back to the #182
  # free-form double-check. Browser mode does not set this (free-form by nature).
  # [INV-100] (#355): keyed by PROJECT_ID + PR_NUMBER + this wrapper run's
  # RUN_ID (INV-81) — the bare PR-number-only form collided across projects,
  # and a same-PR RETRY on a later dispatcher tick could rewrite the file a
  # still-reading prior-round lane held open. Agents read this path via the
  # exported var (never construct it themselves), so the extra components cost
  # nothing caller-side. RUN_ID falls back to "run" on the rare tick where
  # run_artifacts_init did not mint one (e.g. a non-numeric ISSUE_NUMBER
  # sentinel) — still collision-free per (project, PR) for that one tick.
  export E2E_AC_COVERAGE_FILE="/tmp/e2e-ac-coverage-${PROJECT_ID}-${PR_NUMBER}-${RUN_ID:-run}.json"
fi

# ---------------------------------------------------------------------------
# PHASE A: run E2E ONCE, sequentially, before the review fan-out (INV-46, #182)
# ---------------------------------------------------------------------------
# Pre-#182 the E2E execution block lived in EVERY review agent's prompt, so an
# AGENT_REVIEW_AGENTS fan-out of N CLIs ran the full E2E N times (N× pre-hooks,
# N× verify, N× evidence) racing each other on shared stage state. Now the
# WRAPPER runs the E2E lane once — the command-mode lane is a pure shell subshell
# (token-free, setsid+timeout), browser-mode is ONE LLM lane — computes a hard
# gate from the result, and only fans out the PURE code-review agents on a gate
# pass. A gate FAIL short-circuits to the FAIL route WITHOUT spawning the N
# review agents (saves N review runs on a known-bad PR).
#
# The lane runs synchronously here, before the fan-out below. Its setsid PGID
# (_E2E_LANE_PGID, set by the lane) is added to the _reap_fanout_processes arg
# list so a lingering verify subtree is group-killed when verdicts resolve,
# exactly like a fan-out agent's PGID. During Phase A itself the SIGTERM trap
# (install_agent_sigterm_trap) also reaches the lane's setsid child via its
# `pkill -TERM -P $$` fallback (the lane's `setsid … &` is a direct child of the
# wrapper shell), so a dispatcher SIGTERM mid-E2E is forwarded promptly.
#
# E2E_GATE ∈ { pass | fail | block-nonsubstantive | inactive }:
#   inactive             — E2E_ACTIVE=false (E2E_MODE=none); no lane, no gate.
#   pass                 — fan out the review agents (Phase B).
#   fail                 — substantive E2E failure; route −reviewing +pending-dev
#                          WITHOUT fan-out.
#   block-nonsubstantive — rc==0 but no SHA-matching evidence visible after the
#                          bounded re-fetch (crash-after-parser / transient
#                          GitHub); re-queue non-substantive (NOT a dev bounce).
E2E_GATE="inactive"
# Set to the E2E lane's setsid PGID (command-mode verify subtree, or the browser
# lane's run_agent group) so the post-fan-out reaper and SIGTERM trap can group-
# kill a lingering verify subtree. Empty when E2E is inactive or no PGID was set.
_AGENT_PGIDS_E2E=""
if [[ "${E2E_ACTIVE:-false}" == "true" ]]; then
  _E2E_LANE_DIR=$(mktemp -d "/tmp/agent-review-e2e-${ISSUE_NUMBER}-XXXXXX")
  _E2E_RC_FILE="${_E2E_LANE_DIR}/e2e.rc"
  # Optional integration-owned classification for a non-zero lane result.
  # Both command and browser lanes inherit this wrapper-private path. Producers
  # should atomically rename a complete regular file into place.
  export E2E_FAILURE_CLASSIFICATION_FILE="${_E2E_LANE_DIR}/e2e-failure-classification"
  log "INV-46: running the E2E lane ONCE before the review fan-out (mode=${E2E_MODE})."
  case "${E2E_MODE:-none}" in
    command)
      _run_command_e2e_lane "$_E2E_RC_FILE"
      ;;
    browser)
      # ONE LLM-driven browser lane (NOT replicated across review agents). The
      # wrapper stamps the SHA marker after the lane posts its report.
      _e2e_session_id=$(uuidgen)
      _e2e_log="/tmp/agent-${PROJECT_ID}-review-${ISSUE_NUMBER}-e2e-browser.log"
      # [INV-79] E2E report broker: the agent WRITES its report to this file and
      # the wrapper posts it (the credential-split delivery path). Exported so it
      # survives the agent env scrub (`env -u …` only unsets the credential vars).
      export E2E_REPORT_FILE="${_E2E_LANE_DIR}/e2e-report.md"
      _e2e_prompt=$(build_browser_e2e_prompt)
      _e2e_rc=0
      # Browser lane runs under run_agent; its setsid PGID lands in
      # _AGENT_RUN_PID. Point AGENT_PID_FILE at a private sidecar so it does NOT
      # rewrite the shared review-N.pid, then capture the PGID for the reaper.
      #
      # INV-48 (#185): the browser lane is an LLM run_agent lane, so it would
      # inherit the (aggressive 1h) review AGENT_TIMEOUT. A real browser smoke
      # test against a freshly-deployed preview can legitimately exceed 1h (slow
      # preview build / cold start), so rebind AGENT_TIMEOUT to the browser cap
      # for THIS lane only. The rebind is inside the lane's subshell, so it is
      # naturally scoped — the parent's review cap is unchanged for the fan-out
      # below (no manual restore needed). Symmetric with command-mode, whose
      # verify already runs under timeout ${E2E_COMMAND_TIMEOUT_SECONDS}.
      (
        AGENT_TIMEOUT="$E2E_BROWSER_TIMEOUT_SECONDS"
        AGENT_PID_FILE="${_E2E_LANE_DIR}/e2e.pgid"
        # [INV-110] Sub-lane role tag (diagnostic only — ADT_LANE_ID/
        # ADT_LANE_DIR are already inherited from the wrapper's top-level
        # export).
        export ADT_LANE_ROLE="e2e:browser"
        # [INV-110] TMPDIR lane-scratch redirect: Chrome mains clobber their own
        # environ region (0 readable env lines post-launch), so env-tag matching
        # cannot reach a Chrome process directly — argv is the only channel.
        # Redirecting TMPDIR under the lane's own dir means puppeteer/Chrome
        # DevTools MCP's `--user-data-dir` (which defaults under $TMPDIR) lands
        # at a lane-unique path, so Chrome's OWN argv carries a matchable marker
        # for a future GC pass. CHROME_PROFILE_HINT is recorded into the
        # registry (best-effort) so that future pass doesn't have to reverse-
        # engineer the exact puppeteer subpath from TMPDIR alone.
        if [[ -n "${ADT_LANE_DIR:-}" ]]; then
          mkdir -p "${ADT_LANE_DIR}/tmp" 2>/dev/null && export TMPDIR="${ADT_LANE_DIR}/tmp"
          if declare -F lane_set >/dev/null 2>&1; then
            lane_set "$ADT_LANE_DIR" CHROME_PROFILE_HINT "${TMPDIR:-}/puppeteer_dev_chrome_profile-" || true
          fi
        fi
        run_agent "$_e2e_session_id" "$_e2e_prompt" "${AGENT_REVIEW_MODEL:-sonnet}" \
          "review-e2e-pr-${PR_NUMBER}-issue-${ISSUE_NUMBER}" >>"$_e2e_log" 2>&1
      ) || _e2e_rc=$?
      # [INV-79] Broker the agent-written report onto the PR (no-op if the agent's
      # direct issues:write fallback already posted, or no file was written). Done
      # BEFORE the SHA-marker stamp so the stamp finds the report comment.
      _post_brokered_e2e_report
      # Wrapper-stamp the SHA marker ONTO the lane's posted '## E2E Verification
      # Report' comment so the gate anchor is deterministic (the LLM never
      # transcribes the SHA) AND the gate's evidence-present signal resolves to
      # the REAL report (tables/screenshots/AC), not a marker-only comment. Stamp
      # ONLY when the lane exited clean. If the lane exited 0 but posted no
      # report comment to stamp (_stamp_browser_evidence_marker returns 1), force
      # _e2e_rc non-zero so the gate fails closed — a clean exit with no evidence
      # report must NOT pass on a fabricated marker (codex review, #182).
      if [[ "$_e2e_rc" -eq 0 && -n "${PR_HEAD_SHA:-}" ]]; then
        if ! _stamp_browser_evidence_marker; then
          log "INV-46: browser lane exited 0 but had no stampable E2E report comment — forcing E2E FAIL (no marker-only pass)."
          _e2e_rc=1
        fi
      fi
      printf '%s\n' "$_e2e_rc" > "$_E2E_RC_FILE"
      [[ -f "${_E2E_LANE_DIR}/e2e.pgid" ]] && _E2E_LANE_PGID=$(head -n1 "${_E2E_LANE_DIR}/e2e.pgid" 2>/dev/null || true)
      ;;
  esac

  # Read the lane's composite rc, then re-fetch the SHA-matching evidence comment
  # (bounded retry — the post may still be propagating) for the dual-signal gate.
  _e2e_lane_rc=$(head -n1 "$_E2E_RC_FILE" 2>/dev/null || echo 1)
  [[ "$_e2e_lane_rc" =~ ^[0-9]+$ ]] || _e2e_lane_rc=1
  _e2e_evidence=$(_fetch_sha_evidence 3 5)
  _e2e_evidence_present=0
  [[ -n "$_e2e_evidence" ]] && _e2e_evidence_present=1
  # [#449] R3: evidence-freshness pre-check. Only consulted when the lane
  # itself ran clean (rc==0) but no SHA-matching evidence is visible yet —
  # i.e. exactly the case _classify_e2e_gate would otherwise route to
  # `block-nonsubstantive` (a propagation-lag re-queue, not a lane failure).
  # A rc!=0 lane failure is untouched — it always routes to `fail` regardless
  # of CI status, so a red/pending CI never changes existing fail semantics.
  if [[ "$_e2e_lane_rc" -eq 0 ]] && [[ "$_e2e_evidence_present" -eq 0 ]]; then
    if _e2e_ci_green_precheck "$PR_NUMBER"; then
      log "INV-46/#449: E2E lane ran clean but no SHA-matching evidence is visible yet on HEAD ${PR_HEAD_SHA:0:7} — PR's overall CI status is green, accepting that as satisfying the evidence requirement rather than forcing a wait for a fresh evidence post."
      _e2e_evidence_present=1
    fi
  fi
  E2E_GATE=$(_classify_e2e_gate "$_e2e_lane_rc" "$_e2e_evidence_present")
  _e2e_dev_actionable="true"
  if [[ "$_e2e_lane_rc" -ne 0 ]]; then
    _e2e_dev_actionable=$(_e2e_failure_actionability \
      "$_E2E_LANE_DIR" "$E2E_FAILURE_CLASSIFICATION_FILE")
  fi
  log "INV-46: E2E hard gate: lane_rc=${_e2e_lane_rc}, evidence_present=${_e2e_evidence_present} → gate=${E2E_GATE}"

  # Capture the lane PGID for the reaper / SIGTERM trap (alongside fan-out PGIDs).
  if [[ "${_E2E_LANE_PGID:-}" =~ ^[0-9]+$ ]] && [[ "${_E2E_LANE_PGID}" -gt 0 ]]; then
    _AGENT_PGIDS_E2E="${_E2E_LANE_PGID}"
  fi
  rm -rf "$_E2E_LANE_DIR" 2>/dev/null || true

  # -------------------------------------------------------------------------
  # PR-still-open guard (INV-54 extension, #195) — gates the E2E block exits.
  # -------------------------------------------------------------------------
  # Both E2E block branches below (`fail`, `block-nonsubstantive`) end in
  # `−reviewing +pending-dev; exit 0`. The INV-54 hoisted guard only covers the
  # `PASSED_VERDICT == true` chain, which is DOWNSTREAM of (and never reached by)
  # this gate — so a PR merged/closed out-of-band while the E2E lane ran (a
  # concurrent review, a manual merge, or the #191 agent self-merge) would flip
  # its already-closed issue to `pending-dev` here. Re-check PR state ONCE before
  # the cascade, reusing the same `_pr_open_gate` helper (lib-review-mergeable.sh).
  # Only the block exits write `pending-dev`; `pass`/`inactive` fall through to
  # the fan-out below before this point is reached, so the check is wedged here —
  # after `_classify_e2e_gate`, before the cascade — to gate the block exits only.
  # Best-effort / non-fatal: a failed `gh` query → "UNKNOWN" → skip (conservative;
  # we never add pending-dev when PR state is in doubt, matching the INV-54 guard).
  if [[ "$E2E_GATE" == "fail" || "$E2E_GATE" == "block-nonsubstantive" ]]; then
    # [INV-87]/[W1c2] normalized-shape (#398): chp_pr_view <PR> "state" returns
    # `{state:"OPEN"|"CLOSED"|"MERGED"}`; _pr_open_gate consumes the raw
    # OPEN-token semantics unchanged (vocabulary state values match gh's).
    E2E_PR_STATE=$(chp_pr_view "$PR_NUMBER" "state" 2>/dev/null | jq -r '.state' 2>/dev/null || echo "UNKNOWN")
    if [[ "$(_pr_open_gate "$E2E_PR_STATE")" == "skip" ]]; then
      log "PR #${PR_NUMBER} is no longer open (state: ${E2E_PR_STATE}) at the E2E hard gate. Skipping the pending-dev flip — another review/merge likely completed first."
      itp_transition_state "$ISSUE_NUMBER" "reviewing" "" 2>/dev/null || true
      RESULT_PARSED=true
      exit 0
    fi
  fi

  # E2E gate fail / block → route WITHOUT fanning out the review agents.
  if [[ "$E2E_GATE" == "fail" ]]; then
    log "INV-46: E2E hard gate FAIL — overriding to FAIL WITHOUT review fan-out (saves ${#REVIEW_AGENTS_LIST[@]} review run(s))."

    # ---------------------------------------------------------------------
    # [#453] Same-HEAD E2E-gate circuit breaker. A repeated E2E-gate `fail`
    # against an UNCHANGED (head, rc) pair is a fixed-point repetition, not
    # divergent findings — left unbroken, the dispatcher re-dispatches review
    # indefinitely against a HEAD the dev agent never touches (observed: 21
    # rounds before an operator intervened). Mirrors INV-105's marker /
    # threshold / report shape, but for a DIFFERENT trigger and a DIFFERENT
    # label movement (reviewing -> stalled, not pending-dev -> stalled).
    # Must run BEFORE the existing itp_post_comment/emit_verdict_trailer/
    # submit_request_changes/pending-dev routing below — a trip short-
    # circuits ALL of it via `exit 0`.
    # ---------------------------------------------------------------------
    # [#453 codex review, P1] The marker must be computed and PERSISTED on
    # EVERY round (embedded in the normal-path comment below when the trip
    # does not fire), not only on the trip itself — otherwise the very first
    # failure never leaves a marker for the SECOND failure to find, and
    # count() can never advance past 1 in normal operation.
    _gf_already_stalled=$(itp_read_task "$ISSUE_NUMBER" labels \
      | jq -r '.labels | any(. == "stalled")' 2>/dev/null || echo "false")
    # [#453 codex review, P2] `authorKind != "human"` — same authenticity
    # filter INV-105's own marker read uses (lib-dispatch.sh). Without it, any
    # repo collaborator able to comment on the issue could pre-seed a forged
    # marker at a high count and force the NEXT genuine failure to trip the
    # breaker prematurely.
    _gf_prior_marker=$(itp_list_comments "$ISSUE_NUMBER" 2>/dev/null \
      | jq -r '[.[] | select(.authorKind != "human") | select(.body | contains("dispatcher-gate-fail-breaker:"))] | sort_by(.createdAt) | last | .body // ""' \
      2>/dev/null || echo "")
    _gf_next_count=$(_gate_breaker_next_count "$_gf_prior_marker" "$PR_HEAD_SHA" "$_e2e_lane_rc")
    _gf_threshold=$(_gate_breaker_threshold)
    _gf_marker=$(_gate_breaker_marker "$ISSUE_NUMBER" "$PR_HEAD_SHA" "$_e2e_lane_rc" "$_gf_next_count")
    # [#453 codex review round-2, P1] NO may_stall_now / lib-dispatch.sh
    # liveness pre-gate here (unlike INV-105's dispatcher-side call). That
    # predicate's dispatch-marker-freshness check exists so the DISPATCHER
    # can ask "might some OTHER process be alive for this issue" before it
    # mutates labels from outside. This breaker instead runs SYNCHRONOUSLY
    # INSIDE the very review wrapper the dispatcher just launched — the
    # marker `may_stall_now` would inspect is this process's OWN fresh
    # `review` dispatch marker, so it would see the marker as
    # cold-starting and defer for its full TTL (default 600s) on every
    # invocation, silently defeating the breaker for any E2E failure that
    # completes within that window (the common case). The safety property
    # `may_stall_now` provides elsewhere — "don't stall out from under a
    # wrapper that's still alive and making progress" — already holds here
    # for free: we ARE that wrapper, executing right now, and the
    # `reviewing`-label single-writer invariant (flock-guarded PID-file
    # guard) rules out a second one running concurrently.
    #
    # [#453 codex review round-3, P2] Require a non-empty PR_HEAD_SHA before
    # tripping. PR_HEAD_SHA is read with `|| true` (line ~1089) and can be
    # empty on a chp_pr_view failure. An empty head is not "the same head" —
    # it's "we don't know the head" — so a fingerprint keyed on it must never
    # satisfy the same-HEAD safety condition this breaker exists to enforce.
    if [[ "$_gf_already_stalled" != "true" ]] && [[ -n "$PR_HEAD_SHA" ]] && [[ "$_gf_next_count" -ge "$_gf_threshold" ]]; then
      log "[#453] same-HEAD gate-fail breaker TRIPPED: head=${PR_HEAD_SHA} rc=${_e2e_lane_rc} count=${_gf_next_count} (threshold=${_gf_threshold}) — halting re-dispatch, transitioning to stalled."
      # Transition FIRST, atomically — mirrors INV-105's TOCTOU fix (a
      # failed transition aborts under set -euo pipefail BEFORE RESULT_PARSED
      # is set, so the crash-cleanup EXIT trap correctly treats it as a
      # genuine crash rather than masking a landed stall).
      itp_transition_state "$ISSUE_NUMBER" "reviewing" "stalled"
      # [#453 codex review, P1] Set RESULT_PARSED=true IMMEDIATELY after the
      # transition lands, BEFORE the report post — a transient failure in the
      # report post below must not make the crash-cleanup EXIT trap re-add
      # pending-dev on top of an already-landed stall.
      RESULT_PARSED=true
      # class=transient is log-only by contract (lib-error.sh Clause E2) —
      # error_surface would never post it. Call error_envelope directly to
      # RENDER the canonical classification text and splice it into this
      # breaker's own report (best-effort local heuristic: no E2E evidence
      # posted is the only available "E2E likely never ran" signal without
      # a new GitHub Actions API call).
      _gf_envelope=$(error_envelope ADT_TRANSIENT_E2E_DEPLOY_FAIL \
        "The E2E gate failed repeatedly on an unchanged PR head" \
        "lane rc=${_e2e_lane_rc}, evidence_present=${_e2e_evidence_present} — consistent with the E2E job never actually running (e.g. a preview deploy failed on an out-of-band prerequisite)" \
        "An operator must fix the external prerequisite (e.g. grant a missing deploy-role permission), then push a new commit to re-arm review" \
        "docs/pipeline/errors.md#transient-class-class-transient-best-effort-not-operator-actionable" \
        transient 2>/dev/null || true)
      itp_post_comment "$ISSUE_NUMBER" "$(cat <<GATEBREAKREPORT
${_gf_marker}
## ⛔ Same-HEAD E2E-gate circuit-breaker tripped — halting repeated re-dispatch (\`reason=same-head-gate-failure\`, [#453])

The E2E hard gate (INV-46) has failed **${_gf_next_count}** times in a row
against the SAME PR head \`${PR_HEAD_SHA}\` with the SAME lane exit code
\`${_e2e_lane_rc}\` (>= threshold ${_gf_threshold}). Re-dispatching review
against this unchanged head would only repeat the identical failure —
nothing the dev agent can fix without a new commit.

**Dispatcher actions taken** (this loop is now HALTED):
- Transitioned the issue to \`stalled\` (autonomy halted; \`autonomous\` is
  retained) — REMOVING the \`stalled\` label is the operator's explicit
  opt-in to resume.
- Posted this one-time report.

**Best-effort classification**
${_gf_envelope}

**Evidence**
- PR: #${PR_NUMBER:-<none>}
- Frozen PR head: \`${PR_HEAD_SHA}\`
- E2E lane exit code: \`${_e2e_lane_rc}\` (evidence_present=${_e2e_evidence_present})
- Repeated-failure count on this frozen (head, rc) pair: **${_gf_next_count}**

**Human action needed** — pick one, then push a new commit to resume:
- [ ] Fix the external/environment prerequisite the E2E gate depends on
      (e.g. deploy the missing IAM grant), OR
- [ ] Fix a genuine code defect the E2E gate is correctly catching, OR
- [ ] Close the issue if the feature is no longer wanted.

**To resume: fix per the checklist above, then push a new commit and REMOVE
the \`stalled\` label (the \`autonomous\` label is retained; removal re-arms
the pipeline).**
$(resolve_escalation_mention "$ISSUE_NUMBER" "$PR_NUMBER")
GATEBREAKREPORT
)" 2>/dev/null || true
      exit 0
    fi

    itp_post_comment "$ISSUE_NUMBER" \
      "Review findings:

Findings->Decision Gate: 1 blocking finding(s) -- FAIL.

1. **[BLOCKING] E2E verification failed** — the wrapper ran the project E2E once before review (INV-46) and it did NOT pass (lane exit code ${_e2e_lane_rc}). See the E2E failure comment on PR #${PR_NUMBER}. The review agents were NOT run because a failing E2E is a hard gate. Fix the failure and push; the next review round re-runs E2E.$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)

${_gf_marker}" 2>/dev/null || true
    # Persist strict same-HEAD routing evidence and the authoritative INV-92
    # actionability trailer before pending-dev becomes observable. Either write
    # failing aborts this route closed; cleanup must not fabricate a dispatchable
    # pending-dev state without the evidence its consumer requires.
    # INV-52: a failed E2E hard gate is a substantive blocking FAIL — assert
    # it on the PR's GitHub-native state too (reviewDecision → CHANGES_REQUESTED),
    # symmetric with the agent-findings and CONFLICTING substantive routes.
    # Best-effort; the E2E `block-nonsubstantive` (evidence-missing) re-queue
    # below deliberately does NOT request changes (transient, not a code defect).
    submit_request_changes "$PR_NUMBER" \
      "E2E verification failed (lane exit code ${_e2e_lane_rc}): the wrapper ran the project E2E once before review (INV-46) and it did NOT pass. See the E2E failure comment on PR #${PR_NUMBER}; reviewDecision is set to CHANGES_REQUESTED until a new review with a passing E2E (INV-52)." \
      || log "WARNING: submit_request_changes returned non-zero (best-effort); continuing the E2E FAIL route."

    _e2e_route_rc=0
    _review_route_e2e_failure \
      "$ISSUE_NUMBER" "$PR_HEAD_SHA" "$_e2e_dev_actionable" \
      || _e2e_route_rc=$?
    if [[ "$_e2e_route_rc" -ne 0 ]]; then
      log "ERROR: required E2E failure route failed (rc=${_e2e_route_rc}); refusing to report a pending-dev transition."
      RESULT_PARSED=true
      exit 1
    fi
    log "Issue #${ISSUE_NUMBER} moved to pending-dev (E2E hard gate fail — no fan-out)."
    RESULT_PARSED=true
    exit 0
  elif [[ "$E2E_GATE" == "block-nonsubstantive" ]]; then
    log "INV-46: E2E lane exited clean but no SHA-matching evidence visible after re-fetch — re-queuing (non-substantive), NO fan-out."
    itp_post_comment "$ISSUE_NUMBER" \
      "Review held: the wrapper ran E2E once (INV-46) and it exited clean, but no SHA-matching e2e-evidence comment for HEAD \`${PR_HEAD_SHA:0:7}\` is visible (likely transient — comment-post or GitHub propagation). The PR is NOT auto-reviewed while the evidence is missing; it will be re-reviewed on the next dispatch tick.$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null || true
    emit_verdict_trailer "$ISSUE_NUMBER" "$REPO" "failed-non-substantive" "e2e-evidence-missing" 2>/dev/null || true
    # [INV-129 [P3]] round=0 second reset channel (see the R3 comment near the AGGREGATE=="pass" branch).
    itp_post_comment "$ISSUE_NUMBER" "$(_review_round_marker "$ISSUE_NUMBER" "$PR_HEAD_SHA" 0)" 2>/dev/null || true
    itp_transition_state "$ISSUE_NUMBER" "reviewing" "pending-dev" 2>/dev/null || true
    log "Issue #${ISSUE_NUMBER} moved to pending-dev (E2E evidence missing — re-queue, no fan-out)."
    RESULT_PARSED=true
    exit 0
  fi
  # gate == pass → fall through to Phase B (review fan-out) below.
fi

# ---------------------------------------------------------------------------
# PHASE A.5: pre-fan-out agent-smoke gate (INV-64, #224)
# ---------------------------------------------------------------------------
# After the INV-46 E2E lane (Phase A) and BEFORE the INV-40 review fan-out
# (Phase B), smoke every REVIEW_AGENTS_LIST member via smoke_agent (INV-63, #222)
# and apply three-state semantics. This separates "operator broke the config"
# (FAIL → abort) from "quota wall" (UNAVAILABLE → drop) BEFORE any expensive
# review run starts, instead of after a misconfigured member burns a full round
# and surfaces as an opaque `unavailable`.
#
#   PASS        → the member proceeds to the fan-out.
#   UNAVAILABLE → the member is removed from REVIEW_AGENTS_LIST (the surviving set
#                 fans out and votes); the drop is surfaced with a `smoke: <reason>`
#                 breadcrumb. ALL members unavailable → leave the original list
#                 unchanged and run the full fan-out; a resulting all-unavailable
#                 aggregate counts toward the INV-144 retry/stall breaker.
#   FAIL        → ABORT the whole review loudly: no fan-out, no verdict, issue
#                 stays `reviewing`; post a comment naming the failed agent(s) +
#                 the SMOKE evidence; emit a heartbeat-consistent verdict trailer;
#                 set RESULT_PARSED=true so the crash EXIT trap does NOT override
#                 the deliberate stay-`reviewing` decision; exit non-zero.
#
# Default-off: REVIEW_SMOKE_ENABLED must be exactly `true` to enter the block, so
# the wrapper is byte-for-byte unchanged for every project that has not opted in.
# The smoke runs strictly before the fan-out clock and posts NO verdict comment,
# so it counts toward neither the INV-40 verdict-attribution window nor the poll
# window.
_smoke_reasons=""
if [[ "${REVIEW_SMOKE_ENABLED:-false}" == "true" ]]; then
  _SMOKE_TIMEOUT="${REVIEW_SMOKE_TIMEOUT_SECONDS:-120}"
  log "INV-64: smoking ${#REVIEW_AGENTS_LIST[@]} review agent(s) before the fan-out (timeout=${_SMOKE_TIMEOUT}/member): ${REVIEW_AGENTS_LIST[*]}"

  # Per-run temp dir for the parallel smoke sidecars (state + evidence per
  # member). Mode 700; cleaned up after collection. Keyed by issue so concurrent
  # review wrappers for different issues never collide.
  _SMOKE_DIR=$(mktemp -d "/tmp/agent-review-smoke-${ISSUE_NUMBER}-XXXXXX")

  declare -a _smoke_pids=()        # collected subshell PIDs — wait on THESE only
  declare -a _smoke_state_files=() # rc sidecar per member index (parallel to LIST)
  declare -a _smoke_evidence_files=()

  for _si in "${!REVIEW_AGENTS_LIST[@]}"; do
    _smoke_agent="${REVIEW_AGENTS_LIST[$_si]}"
    _smoke_state_file="${_SMOKE_DIR}/${_si}.state"
    _smoke_evidence_file="${_SMOKE_DIR}/${_si}.evidence"
    _smoke_state_files+=("$_smoke_state_file")
    _smoke_evidence_files+=("$_smoke_evidence_file")
    # Resolve THIS member's model + launcher EXACTLY as the fan-out will (so the
    # smoke exercises the same launch path the real review run uses): the INV-41
    # per-agent model, and the INV-38/INV-42 launcher treatment — a per-agent
    # AGENT_REVIEW_LAUNCHER_<AGENT> opt-in, else the INV-38 rule (non-claude →
    # neutralized; claude → keeps the rebound AGENT_LAUNCHER_ARGV).
    _smoke_model=$(_resolve_review_agent_model "$_smoke_agent")
    (
      # [Lane-GC PR-5 / INV-118] FD hygiene: close this subshell's inherited
      # copy of the guardian write-fd. This subshell outlives the wrapper's
      # normal `wait` only in a non-graceful (SIGKILLed-wrapper) scenario;
      # closing here means a SIGKILL of just the wrapper's own PID (not a
      # full group kill) doesn't leave this fan-out member holding the fifo
      # open and deferring the guardian's EOF for the member's own
      # (bounded, but non-zero) remaining runtime.
      [[ -n "${ADT_GUARD_FD:-}" ]] && exec {ADT_GUARD_FD}>&-
      # Scope ALL of this member's env to the subshell — never leaks to a sibling
      # smoke or to the fan-out below (mirrors the fan-out subshell).
      AGENT_CMD="$_smoke_agent"
      _bind_review_agent_launcher_argv "$_smoke_agent" "INV-64 smoke"
      # INV-41 (#224 review): resolve THIS member's per-agent review EXTRA-ARGS and
      # apply them BEFORE the smoke, exactly as the fan-out subshell does below
      # (AGENT_REVIEW_EXTRA_ARGS_<AGENT> override → shared AGENT_REVIEW_EXTRA_ARGS).
      # smoke_agent drives run_agent, which tokenizes AGENT_DEV_EXTRA_ARGS
      # (lib-agent.sh::run_agent → _parse_extra_args AGENT_DEV_EXTRA_ARGS); without
      # this rebind the smoke would run with the STALE dev args (or the conf-default
      # review args), NOT the resolved per-agent review args the fan-out will use —
      # so the smoke could abort a healthy review agent (the dev args carry a flag
      # the review CLI rejects) or PASS a member whose review-specific flags later
      # fail the real review. Assign BOTH vars (run_agent reads AGENT_DEV_EXTRA_ARGS;
      # the AGENT_REVIEW_EXTRA_ARGS alias is belt-and-suspenders for any
      # resume-bearing path), matching the fan-out's extra-args handling. Scope is
      # THIS subshell only — never leaks to a sibling smoke or to the fan-out.
      _smoke_extra_args=$(_resolve_review_agent_extra_args "$_smoke_agent")
      AGENT_DEV_EXTRA_ARGS="$_smoke_extra_args"
      AGENT_REVIEW_EXTRA_ARGS="$_smoke_extra_args"
      # No PID file for a smoke — it is a transient probe, not a dispatched
      # wrapper. AGENT_PID_FILE stays unset so smoke_agent's run_agent skips the
      # PID write and the shared review-N.pid is untouched.
      unset AGENT_PID_FILE
      # [INV-110] Smoke probes previously carried zero lane marker (design
      # §4-C2's explicit gap). ADT_LANE_ID/ADT_LANE_DIR are already inherited
      # from the wrapper's top-level export; tag the role only so a smoke
      # probe's pgids-file entry is diagnostically distinguishable from a real
      # fan-out member's.
      export ADT_LANE_ROLE="smoke:${_smoke_agent}"
      _classify_smoke_state "$_smoke_agent" "$_smoke_model" "$_SMOKE_TIMEOUT" \
        "$_smoke_state_file" "$_smoke_evidence_file"
    ) &
    # Collect THIS subshell's PID. We MUST `wait` these specific PIDs — NEVER a
    # bare `wait`, which also blocks on the gh-token-refresh-daemon and the
    # heartbeat loop (neither exits) and would hang the wrapper forever (the
    # #167-class hang; INV-40 sub-rule 1).
    _smoke_pids+=("$!")
  done

  # Wait for the parallel smokes by their COLLECTED PIDs only. `|| true`: a
  # single-PID `wait` propagates the subshell rc, which under `set -e` would abort
  # before collection if the subshell exited non-zero — but _classify_smoke_state
  # always returns 0 and writes the state to a sidecar, so suppress and read the
  # sidecars (a missing sidecar → treated as FAIL below).
  wait "${_smoke_pids[@]}" || true

  # Collect per-member states + evidence from the sidecars (the subshells cannot
  # mutate the parent's arrays).
  declare -a _smoke_states=()
  declare -a _smoke_evidence=()
  for _si in "${!REVIEW_AGENTS_LIST[@]}"; do
    _sf="${_smoke_state_files[$_si]}"
    _ef="${_smoke_evidence_files[$_si]}"
    if [[ -f "$_sf" ]]; then
      _smoke_states+=("$(head -n1 "$_sf" 2>/dev/null || echo fail)")
    else
      # Subshell never wrote a sidecar (crashed before _classify_smoke_state's
      # write) — conservatively treat as FAIL (a smoke that can't even record its
      # state is gate-worthy, not a silent drop).
      _smoke_states+=("fail")
    fi
    if [[ -f "$_ef" ]]; then
      _smoke_evidence+=("$(head -n1 "$_ef" 2>/dev/null || true)")
    else
      _smoke_evidence+=("")
    fi
    log "INV-64: smoke '${REVIEW_AGENTS_LIST[$_si]}' → ${_smoke_states[$_si]} (${_smoke_evidence[$_si]:-no evidence})"
  done
  rm -rf "$_SMOKE_DIR" 2>/dev/null || true

  # [INV-70] Metrics for smoke outcomes: members that smoke UNAVAILABLE and are
  # then DROPPED in the `pass` gate branch below are recorded there (a
  # review_agent_run + agent_drop, before REVIEW_AGENTS_LIST shrinks). Members that
  # survive the smoke, or the all-unavailable branch (which leaves the list
  # unchanged and falls through to the fan-out), are recorded by the post-fan-out
  # per-member metrics loop. So every member reaches the metrics stream exactly
  # once regardless of smoke outcome — no separate emit is needed here.

  _SMOKE_GATE=$(_classify_smoke_gate "${_smoke_states[@]}")
  log "INV-64: smoke gate over [${_smoke_states[*]}] → ${_SMOKE_GATE}"

  case "$_SMOKE_GATE" in
    fail)
      # Operator-side config breakage — ABORT the review loudly. Build the
      # naming clause from each FAILed member + its SMOKE evidence line.
      _smoke_failed_agents=""
      _smoke_fail_clause=""
      for _si in "${!REVIEW_AGENTS_LIST[@]}"; do
        if [[ "${_smoke_states[$_si]}" == "fail" ]]; then
          _smoke_failed_agents+="${REVIEW_AGENTS_LIST[$_si]} "
          # The full SMOKE evidence line names the actionable reason (e.g.
          # `reason=config-error:--bad-flag` / `reason=auth-failed`), so the
          # naming clause quotes it verbatim rather than re-extracting a reason.
          _smoke_fail_clause+="- \`${REVIEW_AGENTS_LIST[$_si]}\`: ${_smoke_evidence[$_si]:-(no evidence line)}"$'\n'
        fi
      done
      log "INV-64: smoke FAIL — aborting the review WITHOUT fan-out. Failed agent(s): ${_smoke_failed_agents%% }"
      itp_post_comment "$ISSUE_NUMBER" \
        "Review aborted: pre-fan-out agent smoke FAILED (INV-64).

The following review agent(s) failed a one-token smoke before the review fan-out — this is an operator-side **configuration/launch error** (wrong model id, expired auth, region drift, or a launcher that does not fit the CLI), **not a PR defect**:

${_smoke_fail_clause}
The review was NOT run and the PR was NOT evaluated. The issue stays \`reviewing\` (it is NOT bounced to development — there is no PR problem for the dev agent to fix). Fix the agent configuration in \`autonomous.conf\`; the next dispatch tick re-runs the review once the smoke passes.$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null || true
      # Heartbeat-consistent verdict trailer (INV-24): a config-error abort is
      # operator-side and non-substantive (no code change will fix it), so the
      # dispatcher re-routes to review, not a dev retry. The cause token matches
      # the trailer cause whitelist (^[a-z0-9-]+$).
      emit_verdict_trailer "$ISSUE_NUMBER" "$REPO" "failed-non-substantive" "smoke-config-error" 2>/dev/null || true
      # [INV-129 [P3]] round=0 second reset channel (see the R3 comment near the AGGREGATE=="pass" branch).
      itp_post_comment "$ISSUE_NUMBER" "$(_review_round_marker "$ISSUE_NUMBER" "${PR_HEAD_SHA:-}" 0)" 2>/dev/null || true
      # Stay `reviewing` — do NOT add pending-dev. RESULT_PARSED=true so the crash
      # EXIT trap (which would flip reviewing→pending-dev on a non-zero exit) does
      # NOT override this deliberate decision.
      RESULT_PARSED=true
      log "Issue #${ISSUE_NUMBER} stays reviewing (INV-64 smoke config-error abort); self-heals on the next tick once the operator fixes the config."
      exit 1
      ;;
    all-unavailable)
      # Every member smoked UNAVAILABLE (quota/capacity). Rather than shrinking
      # REVIEW_AGENTS_LIST to empty (which would skip the fan-out entirely and
      # leave the downstream all-unavailable path's parallel arrays unpopulated),
      # leave the list UNCHANGED and fall through so each member runs the full
      # fan-out. If capacity remains unavailable, the poller resolves every
      # member `unavailable` and INV-40 aggregates all-unavailable; if capacity
      # recovers, a real fan-out verdict remains authoritative. Surface the smoke
      # reasons in the log + a single issue comment so the cause isn't opaque.
      _smoke_reasons=""
      for _si in "${!REVIEW_AGENTS_LIST[@]}"; do
        _sm_reason=$(_smoke_evidence_reason "${_smoke_evidence[$_si]:-}")
        _review_unavailable_add_smoke_reason \
          "${REVIEW_AGENTS_LIST[$_si]}" "$_sm_reason"
      done
      log "INV-64: ALL ${#REVIEW_AGENTS_LIST[@]} review agent(s) smoked UNAVAILABLE — driving the existing all-unavailable fallback (no fan-out shrink needed).${_smoke_reasons:+ Reason(s): ${_smoke_reasons%; }}"
      # This comment is ADVISORY: it reflects the smoke outcome, not the final
      # verdict. We still run the full fan-out below (see the fall-through note),
      # so in the rare case capacity recovers between the smoke and the fan-out a
      # member could post a real verdict and the aggregate could become PASS/FAIL
      # — a more-correct outcome than this comment claims. The comment never
      # over-blocks (it changes no label and casts no verdict); it only narrates
      # why the round looked unavailable at smoke time.
      itp_post_comment "$ISSUE_NUMBER" \
        "Multi-agent review: all review agent(s) \`${REVIEW_AGENTS_LIST[*]}\` were UNAVAILABLE at the pre-fan-out smoke (INV-64) — quota/capacity, not a config error. The smoke did not evaluate the PR; the full fan-out still runs. Retries remain automatic below \`REVIEW_UNAVAILABLE_CAP\`; a persistent outage transitions the issue to \`stalled\` for operator intervention.${_smoke_reasons:+ Reason(s): ${_smoke_reasons%; }}$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null || true
      # Fall through to the fan-out with the list unchanged. We keep the list
      # rather than emptying it so the downstream aggregate path, which reads
      # AGENT_LAUNCH_RC and related arrays, remains populated even if every
      # member is still unavailable.
      ;;
    pass)
      # At least one PASS; drop any UNAVAILABLE members from the fan-out set so a
      # quota-walled member does not burn a review run. Rebuild REVIEW_AGENTS_LIST
      # to the PASSed members only. The dropped members are surfaced with a
      # `smoke:` breadcrumb (consistent with the INV-58/61/62 drop-reason wording).
      _smoke_survivors=()
      _smoke_dropped=""
      for _si in "${!REVIEW_AGENTS_LIST[@]}"; do
        if [[ "${_smoke_states[$_si]}" == "unavailable" ]]; then
          _smoke_dropped+="${REVIEW_AGENTS_LIST[$_si]} "
          _sm_reason=$(_smoke_evidence_reason "${_smoke_evidence[$_si]:-}")
          [[ -n "$_sm_reason" ]] || _sm_reason="unavailable"
          _review_unavailable_add_smoke_reason \
            "${REVIEW_AGENTS_LIST[$_si]}" "$_sm_reason"
        else
          _smoke_survivors+=("${REVIEW_AGENTS_LIST[$_si]}")
        fi
      done
      if [[ -n "$_smoke_dropped" ]]; then
        # Preserve partial-smoke evidence for INV-144. If every surviving
        # fan-out member later drops, the aggregate is all-unavailable and the
        # breaker report must still name the members removed before fan-out.
        log "INV-64: dropping smoke-UNAVAILABLE review agent(s) before the fan-out: ${_smoke_dropped%% } — reason(s): ${_smoke_reasons%; }; fanning out: ${_smoke_survivors[*]}"
        itp_post_comment "$ISSUE_NUMBER" \
          "Multi-agent review: dropped (unavailable) at the pre-fan-out smoke (INV-64): \`${_smoke_dropped%% }\`. Fanning out the rest: \`${_smoke_survivors[*]}\`. (UNAVAILABLE = quota/capacity, not a config error — the dropped agent does not block the vote.) Drop reason(s): ${_smoke_reasons%; }.$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null || true
        # [INV-70] Metrics: a smoke-dropped member is removed from REVIEW_AGENTS_LIST
        # BELOW, so the post-fan-out review_agent_run/agent_drop loop (which iterates
        # AGENT_NAMES = the SURVIVING set) never records it — its quota/auth drop
        # would be invisible to the quota-failure rate + incident counts (#228 review
        # finding 1). Emit the per-member run + drop HERE, before the list shrinks,
        # mapping the smoke reason token onto the failure-class taxonomy. Best-effort,
        # observe-only — guarded on declare -F, every call `|| true`.
        if declare -F metrics_emit >/dev/null 2>&1; then
          for _si in "${!REVIEW_AGENTS_LIST[@]}"; do
            [[ "${_smoke_states[$_si]}" == "unavailable" ]] || continue
            _sm_tok=$(_smoke_evidence_reason "${_smoke_evidence[$_si]:-}")
            _sm_class=$(metrics_map_drop_reason "unavailable" "$_sm_tok")
            metrics_emit review_agent_run side=review "agent_name=${REVIEW_AGENTS_LIST[$_si]}" \
              state=unavailable phase=smoke "issue=${ISSUE_NUMBER:-}" "pr=${PR_NUMBER:-}" "run_id=${RUN_ID:-}" || true
            metrics_emit agent_drop side=review "agent_name=${REVIEW_AGENTS_LIST[$_si]}" \
              "reason=${_sm_class}" phase=smoke "issue=${ISSUE_NUMBER:-}" "pr=${PR_NUMBER:-}" "run_id=${RUN_ID:-}" || true
            # [INV-81] Record the smoke-phase drop in the run dir too. Best-effort.
            if declare -F run_artifacts_record_drop >/dev/null 2>&1; then
              run_artifacts_record_drop "${RUN_DIR:-}" "${REVIEW_AGENTS_LIST[$_si]}" "smoke:${_sm_class}" || true
            fi
          done
        fi
        REVIEW_AGENTS_LIST=("${_smoke_survivors[@]}")
      fi
      ;;
  esac
fi

# Per-agent state captured for the collection step.
declare -a AGENT_NAMES=()        # CLI name per index (parallel arrays)
declare -a AGENT_SESSION_IDS=()  # minted SESSION_ID per index
declare -A AGENT_LAUNCH_RC=()    # CLI exit code per session id (sidecar-read)
# INV-58 (#205): for an `agy` fan-out member, the path of agy's own --log-file
# (pid_dir_for_project()/agy-log-<session_id>.log), keyed by index. Empty for a
# non-agy agent. Read AFTER verdict resolution by _classify_agy_drop_reason when
# an agy agent was dropped `unavailable`, to scrape the 429/quota or auth signal.
# Captured here in the parent (NOT the subshell) — the path is deterministic from
# the agent's session id + project, so no sidecar plumbing is needed.
declare -a AGENT_AGY_LOGS=()
# INV-62 (#218): for a `codex` fan-out member, the path of codex's `codex review`
# CLEAN stdout capture (written by lib-review-codex.sh::_run_codex_review), keyed
# by index. Empty for a non-codex agent. Read AFTER verdict resolution for (a) the
# stdout→verdict fallback (the wrapper posts on codex's behalf when codex did not
# self-post — _codex_review_classify_stdout + _codex_review_compose_body) and
# (b) _classify_codex_drop_reason (scrape a sustained stream-error signal). Replaces
# the pre-#218 JSONL event-stream log (codex review is human-readable text, not
# JSONL). Deterministic path, captured in the parent (no sidecar plumbing) — mirrors
# AGENT_AGY_LOGS.
declare -a AGENT_CODEX_LOGS=()
# INV-61 (#215): for a `kiro` fan-out member, the path of kiro's GENERIC per-agent
# log ($_agent_log — the same file the kiro invocation writes to; kiro has no
# separate --log-file like agy), keyed by index. Empty for a non-kiro agent. Read
# AFTER verdict resolution by _classify_kiro_drop_reason when a kiro agent was
# dropped `unavailable`, to scrape the browser/device-flow auth-failure signal.
# Deterministic path, captured in the parent (no sidecar plumbing) — mirrors
# AGENT_CODEX_LOGS.
declare -a AGENT_KIRO_LOGS=()
# [INV-70] (#228 round-8): the GENERIC per-agent log path ($_agent_log) for EVERY
# member, regardless of CLI — this is where the agent's stdout (claude
# `--output-format json` usage block, codex `tokens used` line) is captured. The
# post-fan-out metrics loop passes it to metrics_parse_tokens to emit review-side
# token_usage (review cost was previously dev-side-only, undercounting fleet cost).
declare -a AGENT_GENERIC_LOGS=()
# Controller tee logs remain separate from AGENT_GENERIC_LOGS because codex
# token parsing uses its clean stdout capture. The controller path is persisted
# into run artifacts for every member.
declare -a AGENT_CONTROLLER_LOGS=()
# [INV-141] Strict accounting identity and commit result for every started
# fan-out member. These arrays remain parallel to AGENT_NAMES; codex internal
# reruns stay inside the member's single invocation.
declare -a AGENT_ACCOUNTING_IDS=()
declare -a AGENT_ACCOUNTING_RESULTS=()
declare -a AGENT_TURN_RECORDS=()
TOKEN_REVIEW_MEMBER_BUDGET_EVALUATED=false
TOKEN_REVIEW_MEMBER_BUDGET_RC=0

_token_review_evaluate_members_once() {
  if [[ "$TOKEN_REVIEW_MEMBER_BUDGET_EVALUATED" == "true" ]]; then
    return "$TOKEN_REVIEW_MEMBER_BUDGET_RC"
  fi
  TOKEN_REVIEW_MEMBER_BUDGET_EVALUATED=true
  TOKEN_REVIEW_MEMBER_BUDGET_RC=0
  token_budget_evaluate_review_members "$ISSUE_NUMBER" \
    AGENT_ACCOUNTING_IDS AGENT_ACCOUNTING_RESULTS \
    || TOKEN_REVIEW_MEMBER_BUDGET_RC=$?
  return "$TOKEN_REVIEW_MEMBER_BUDGET_RC"
}

TOKEN_REVIEW_LAUNCH_REFUSED=false
TURN_REVIEW_LAUNCH_REFUSED=false
TURN_REVIEW_TRIP_FILE=""
if [[ "$TURN_REVIEW_ENABLED" == "true" && -n "${RUN_DIR:-}" ]]; then
  TURN_REVIEW_TRIP_FILE="${RUN_DIR}/turn-control/fanout-trip.json"
fi
# INV-78 (#233): the per-agent verdict-artifact FILE path, keyed by index. The
# wrapper provisions it (_verdict_artifact_path under the per-run state dir),
# exports it into the agent's subshell as VERDICT_ARTIFACT_PATH, and reads it back
# after the fan-out join — artifact FIRST, comment scraping only as a logged
# fallback. Deterministic from PROJECT_ID + the agent's session id + name, so the
# provisioner and the post-join reader can never diverge.
declare -a AGENT_ARTIFACT_PATHS=()
# INV-78 (#233 review round-5, [P1] #2): the per-agent FROZEN snapshot path —
# `<artifact>.landed`. The observe loop copies the artifact's bytes here the FIRST
# time it observes the final file land. The snapshot is consumed by BOTH the observe
# gate (`_observe_agent_resolved` classifies it for the INV-84 early-exit signal,
# #271) and the post-loop resolution (validates THIS frozen copy, not a re-read of
# the live path). This closes the gap between the early-exit signal and the later
# `_classify_verdict_artifact` read: a duplicate `mv` that lands in that window
# replaces the live file but NOT the frozen snapshot, so the first-landed bytes win
# (Clause VA5) and the rewrite is logged as a duplicate. Parallel-indexed to
# AGENT_ARTIFACT_PATHS.
declare -a AGENT_ARTIFACT_SNAPSHOTS=()
# [INV-100] (#355): the per-lane scratch DIR the wrapper mktemp'd for THIS
# agent's comment-fallback verdict body — `/tmp/review-${PROJECT_ID}-${agent}-
# ${ISSUE_NUMBER}-XXXXXX`. Removed by the lane-cleanup reaper alongside the
# INV-78 artifact run-dir, after verdict resolution. Parallel-indexed to
# AGENT_NAMES / AGENT_SESSION_IDS.
declare -a AGENT_VERDICT_LANE_DIRS=()
# PIDs of the backgrounded per-agent subshells. We MUST `wait` these specific
# PIDs — never a bare `wait`. A bare `wait` blocks on ALL background jobs of
# this shell, which includes the long-lived gh-token-refresh-daemon (started
# by lib-auth.sh) and the heartbeat sleep loop (_AGENT_HEARTBEAT_PID); neither
# ever exits, so a bare `wait` would hang the wrapper FOREVER after the agents
# finish — stranding the issue in `reviewing` with no aggregation, no verdict
# trailer, and no label transition. See INV-40.
declare -a _fanout_pids=()
# PGIDs of each agent's setsid process group (INV-43, #172) — the value
# _run_with_timeout writes to the per-agent PGID sidecar. Read out of the
# sidecars before _FANOUT_DIR is removed, then consumed by
# _reap_fanout_processes to group-kill any agent still running after its
# verdict can no longer count. Empty when no sidecar was written (agent died
# pre-spawn).
declare -a _AGENT_PGIDS=()
# A per-run temp dir holds each subshell's launch-rc sidecar AND its PGID
# sidecar (the subshell cannot mutate the parent's variables). Mode 700;
# cleaned up after collection.
_FANOUT_DIR=$(mktemp -d "/tmp/agent-review-fanout-${ISSUE_NUMBER}-XXXXXX")

# _reap_fanout_processes is defined in lib-review-poll.sh (INV-43, #172) so it
# can be unit-tested in isolation against real setsid process groups. It takes
# the agents' setsid PGIDs as positional args and group-kills any still alive.
# We pass the collected _AGENT_PGIDS — see the call site after verdict
# resolution and the array's declaration above.

# INV-58 (#205): report each agent's PER-AGENT RESOLVED model, not the shared
# AGENT_REVIEW_MODEL default. A fleet with per-agent overrides (e.g.
# AGENT_REVIEW_MODEL_AGY="Gemini 3.5 Flash (High)") previously printed
# `(shared model: sonnet)` here, which actively misled the operator into
# suspecting a model-pin bug when the per-agent model was in fact resolved
# correctly. _review_fanout_model_label (lib-review-resolve.sh) renders
# `model: <id>` when all agents resolve to the same id, else
# `models: <agent>=<id>, …` so every member's effective model is visible.
log "Fanning out ${#REVIEW_AGENTS_LIST[@]} review agent(s): ${REVIEW_AGENTS_LIST[*]} ($(_review_fanout_model_label "${REVIEW_AGENTS_LIST[@]}"))"

# ---------------------------------------------------------------------------
# INV-124 (#452): PR-diff-size (over-reach) soft signal — computed ONCE per
# review round, HERE (before the fan-out loop below), NOT once per fan-out
# member. build_review_prompt() is called once per member; computing this
# per-member would redundantly re-read the provider seam and re-log, and
# would emit a duplicate pr_diff_soft_cap metrics row per member.
#
# Both caps unset (the default) ⇒ _DIFF_CAP_DIMENSIONS is empty ⇒ NO
# chp_pr_diffstat call, NO prompt note, NO metrics event — zero behavior
# change from pre-#452. _DIFF_CAP_PROMPT_NOTE is referenced (not
# re-computed) inside build_review_prompt()'s heredoc below.
# ---------------------------------------------------------------------------
_DIFF_CAP_FILES_CAP=$(_diff_cap_normalize "${PR_DIFF_SOFT_CAP_FILES:-}")
_DIFF_CAP_LINES_CAP=$(_diff_cap_normalize "${PR_DIFF_SOFT_CAP_LINES:-}")
_DIFF_CAP_DIMENSIONS=$(review_diff_soft_cap_dimensions_needed "$_DIFF_CAP_FILES_CAP" "$_DIFF_CAP_LINES_CAP")
_DIFF_CAP_CHANGED_FILES=""
_DIFF_CAP_CHANGED_LINES=""
_DIFF_CAP_OVER_REACH="false"
_DIFF_CAP_PROMPT_NOTE=""
if [[ -n "$_DIFF_CAP_DIMENSIONS" ]]; then
  _diffstat_json=$(chp_pr_diffstat "$PR_NUMBER" "$_DIFF_CAP_DIMENSIONS" 2>/dev/null || true)
  if [[ -n "$_diffstat_json" ]]; then
    _DIFF_CAP_CHANGED_FILES=$(jq -r '.changed_files // empty' <<<"$_diffstat_json" 2>/dev/null || true)
    _DIFF_CAP_CHANGED_LINES=$(jq -r '.changed_lines // empty' <<<"$_diffstat_json" 2>/dev/null || true)
  else
    log "INV-124: chp_pr_diffstat read failed or returned empty for PR #${PR_NUMBER} — over_reach will be false for every configured dimension (fail-open)."
  fi
  # A read failure (rc≠0, empty, unparseable) leaves both empty — fail-open:
  # review_diff_over_reach never fabricates a warning from an unreadable stat.
  _DIFF_CAP_OVER_REACH=$(review_diff_over_reach "$_DIFF_CAP_CHANGED_FILES" "$_DIFF_CAP_CHANGED_LINES" "$_DIFF_CAP_FILES_CAP" "$_DIFF_CAP_LINES_CAP")
  _DIFF_CAP_PROMPT_NOTE=$(review_diff_soft_cap_prompt_note "$_DIFF_CAP_OVER_REACH" "$_DIFF_CAP_CHANGED_FILES" "$_DIFF_CAP_CHANGED_LINES" "$_DIFF_CAP_FILES_CAP" "$_DIFF_CAP_LINES_CAP")
  log "INV-124: PR-diff-soft-cap over_reach=${_DIFF_CAP_OVER_REACH} (changed_files=${_DIFF_CAP_CHANGED_FILES:-n/a}/${_DIFF_CAP_FILES_CAP:-unset}, changed_lines=${_DIFF_CAP_CHANGED_LINES:-n/a}/${_DIFF_CAP_LINES_CAP:-unset})"
  # Emit exactly once per enabled review round (NOT once per fan-out member —
  # distinct from the per-member review_agent_run event below).
  if declare -F metrics_emit >/dev/null 2>&1; then
    metrics_emit pr_diff_soft_cap side=review "issue=${ISSUE_NUMBER:-}" "pr=${PR_NUMBER:-}" "run_id=${RUN_ID:-}" \
      "over_reach=${_DIFF_CAP_OVER_REACH}" \
      ${_DIFF_CAP_CHANGED_FILES:+"changed_files=${_DIFF_CAP_CHANGED_FILES}"} \
      ${_DIFF_CAP_CHANGED_LINES:+"changed_lines=${_DIFF_CAP_CHANGED_LINES}"} \
      ${_DIFF_CAP_FILES_CAP:+"files_cap=${_DIFF_CAP_FILES_CAP}"} \
      ${_DIFF_CAP_LINES_CAP:+"lines_cap=${_DIFF_CAP_LINES_CAP}"} || true
  fi
fi

# INV-46 (#182): these are PURE code-review agents. The E2E ran ONCE in Phase A
# above and its evidence is already posted as a PR comment; the review prompt
# tells each agent to READ that posted evidence as input (it no longer contains
# any E2E execution instructions). The old multi-agent sibling-evidence re-check
# (INV-43 "duplicated pre-hook shrink") is therefore gone — the wrapper's
# single-run E2E lane is the strong guarantee that supersedes it.

for _agent in "${REVIEW_AGENTS_LIST[@]}"; do
  if [[ "$TURN_REVIEW_ENABLED" == "true" ]] \
      && turn_fanout_trip_active "$TURN_REVIEW_TRIP_FILE"; then
    : "turn-control-branch: B064"
    log "Turn-cap fan-out trip is active; suppressing remaining review-member launches."
    break
  fi

  _agent_session_id=$(uuidgen)
  _agent_accounting_id=""
  _agent_turn_begin_id=""
  _agent_turn_record=""
  if token_budget_enabled; then
    if ! _agent_accounting_id="$(token_accounting_begin "$ISSUE_NUMBER" "${RUN_ID:-}" review "$_agent_session_id" 1 "$_agent")"; then
      echo "token-budget: accounting_start failed for review member '${_agent}' (${_agent_session_id}); hard mode refuses this launch" >&2
      TOKEN_REVIEW_LAUNCH_REFUSED=true
      break
    fi
  fi
  if [[ "$TURN_REVIEW_ENABLED" == "true" ]]; then
    _agent_turn_canonical_id="$(turn_accounting_identity \
      "${RUN_ID:-}" review "$_agent_session_id" 1)" || {
      TURN_REVIEW_LAUNCH_REFUSED=true
      break
    }
    [[ -n "$_agent_accounting_id" ]] \
      || _agent_accounting_id="$_agent_turn_canonical_id"
    if ! _agent_turn_begin_id="$(turn_accounting_begin \
        "$ISSUE_NUMBER" "${RUN_ID:-}" review "$_agent_session_id" 1 \
        "$TURN_REVIEW_MODE" "$_agent_accounting_id")"; then
      : "turn-control-branch: B065"
      if [[ -n "$_agent_accounting_id" ]]; then
        _turn_review_init_commit_result=""
        for _turn_review_init_commit_attempt in 1 2; do
          _turn_review_init_commit_result="$(token_accounting_commit \
            "$ISSUE_NUMBER" "$_agent_accounting_id" /dev/null 0 \
            turn-accounting-init-failed 2>/dev/null)" \
            || _turn_review_init_commit_result=""
          turn_accounting_commit_succeeded "$_turn_review_init_commit_result" && break
        done
        AGENT_ACCOUNTING_IDS+=("$_agent_accounting_id")
        AGENT_ACCOUNTING_RESULTS+=("$_turn_review_init_commit_result")
      fi
      TURN_REVIEW_LAUNCH_REFUSED=true
      break
    fi
    _agent_accounting_id="$_agent_turn_begin_id"
    TURN_CONTROL_FANOUT_TRIP_FILE="$TURN_REVIEW_TRIP_FILE"
    if ! turn_control_init "$ISSUE_NUMBER" review "${RUN_ID:-}" \
        "$_agent_accounting_id" "$_agent" "$_agent" \
        "${TURN_REVIEW_ADAPTER_VERSIONS[$_agent]:-unknown}" \
        "$TURN_REVIEW_LIMIT" "$TURN_REVIEW_MODE"; then
      : "turn-control-branch: B066"
      if token_budget_enabled || [[ "$TURN_REVIEW_MODE" == "hard" ]]; then
        _turn_review_init_commit_result=""
        for _turn_review_init_commit_attempt in 1 2; do
          _turn_review_init_commit_result="$(token_accounting_commit \
            "$ISSUE_NUMBER" "$_agent_accounting_id" /dev/null 0 \
            turn-control-init-failed 2>/dev/null)" || _turn_review_init_commit_result=""
          turn_accounting_commit_succeeded "$_turn_review_init_commit_result" && break
        done
        if ! turn_accounting_commit_succeeded "$_turn_review_init_commit_result"; then
          echo "turn-limit: failed to close accounting after review turn-control initialization failure (${_agent_accounting_id})" >&2
        fi
        AGENT_ACCOUNTING_IDS+=("$_agent_accounting_id")
        AGENT_ACCOUNTING_RESULTS+=("$_turn_review_init_commit_result")
      fi
      TURN_REVIEW_LAUNCH_REFUSED=true
      break
    fi
    : "turn-control-branch: B067"
    _agent_turn_record="$TURN_CONTROL_FILE"
  fi
  AGENT_NAMES+=("$_agent")
  AGENT_SESSION_IDS+=("$_agent_session_id")
  AGENT_ACCOUNTING_IDS+=("$_agent_accounting_id")
  AGENT_TURN_RECORDS+=("$_agent_turn_record")
  # INV-78 (#233): provision THIS agent's verdict-artifact path + run dir. The
  # path is deterministic from PROJECT_ID + the session id (the `Review Session:`
  # UUID, INV-20 — one run-dir per agent run, no collision across a multi-codex
  # fleet) + the agent name. mkdir the run dir mode 0700 (it can hold a findings
  # body) BEFORE launch so the agent's atomic write (tmp + rename) has a target;
  # the path is exported into the subshell as VERDICT_ARTIFACT_PATH and read back
  # after the join. Best-effort dir create — a mkdir failure (full disk, perms)
  # just means the artifact never lands → `absent` → comment fallback, never a
  # crash (the `|| true` keeps the loop alive under `set -e`).
  _agent_artifact_path=$(_verdict_artifact_path "$PROJECT_ID" "$_agent_session_id" "$_agent")
  ( umask 077; mkdir -p "$(dirname "$_agent_artifact_path")" ) 2>/dev/null || true
  AGENT_ARTIFACT_PATHS+=("$_agent_artifact_path")
  # [INV-100] (#355): provision THIS agent's per-lane scratch DIR for the
  # comment-fallback verdict body — keyed by PROJECT_ID + agent name +
  # ISSUE_NUMBER, with a random mktemp suffix for collision-freedom that does
  # NOT depend on the session id being non-empty at render time (the codex/
  # opencode gap #354 left open — those CLIs mint their thread/session id AFTER
  # launch). `_verdict_body_lane_dir` (lib-review-artifact.sh) is the single
  # source of truth for this path shape — shared with build_review_prompt's
  # legacy-caller self-provisioning fallback so the two can never diverge.
  _agent_verdict_lane_dir=$(_verdict_body_lane_dir "$PROJECT_ID" "$_agent" "$ISSUE_NUMBER")
  AGENT_VERDICT_LANE_DIRS+=("$_agent_verdict_lane_dir")
  # [P1] #2: the frozen-at-first-land snapshot path (same dir → same fs + 0700
  # parent). The agent NEVER writes here; only the observe loop copies into it.
  AGENT_ARTIFACT_SNAPSHOTS+=("${_agent_artifact_path}.landed")
  # Claude always gets a session-bound stream-json capture. Its final-text
  # fallback must never inspect the append-only reusable log from a prior round.
  # Other agents retain the reusable path unless token/turn control already
  # requires a session suffix.
  _agent_log=$(_claude_review_log_path "/tmp" "$PROJECT_ID" "$ISSUE_NUMBER" "$_agent" "$_agent_session_id")
  if [[ "$_agent" != "claude" ]] \
      && { token_budget_enabled || [[ "$TURN_REVIEW_ENABLED" == "true" ]]; }; then
    _agent_log="/tmp/agent-${PROJECT_ID}-review-${ISSUE_NUMBER}-${_agent}-${_agent_session_id}.log"
  fi
  AGENT_CONTROLLER_LOGS+=("$_agent_log")
  # INV-58 (#205): capture agy's OWN --log-file path for an `agy` member so the
  # post-resolution drop-reason scrape can read it. The path is deterministic
  # from the session id (`_agy_log_file` in lib-agent.sh writes there). Guard the
  # call so a pid-dir failure (rc 1) cannot abort the loop under `set -e`; an
  # empty entry just means "no agy log to scrape" (the bare `unavailable` path).
  _agent_agy_log=""
  if [[ "$_agent" == "agy" ]]; then
    _agent_agy_log=$(_agy_log_file "$_agent_session_id" 2>/dev/null || true)
  fi
  AGENT_AGY_LOGS+=("$_agent_agy_log")
  # INV-62 (#218): for a `codex` member, record its `codex review` CLEAN stdout
  # capture path. `_run_codex_review` writes codex's review output (only the
  # review text, NOT the wrapper's log noise) here; the wrapper reads it for BOTH
  # (a) the stdout→verdict fallback (post on codex's behalf if it didn't self-post,
  # below) AND (b) the post-resolution drop-reason scan (a sustained stream 5xx
  # leaves a `stream disconnected` / `Reconnecting...` line in this capture). The
  # path is deterministic from the session id — no sidecar needed (the codex
  # subshell writes to it directly). Empty for a non-codex agent.
  _agent_codex_stdout=""
  [[ "$_agent" == "codex" ]] && _agent_codex_stdout="/tmp/agent-${PROJECT_ID}-review-${ISSUE_NUMBER}-codex-stdout-${_agent_session_id}.txt"
  AGENT_CODEX_LOGS+=("$_agent_codex_stdout")
  # INV-61 (#215): for a `kiro` member, record its generic per-agent log path so
  # the post-resolution drop-reason scrape can read the browser/device-flow
  # auth-failure signal. This is the SAME $_agent_log the kiro invocation writes
  # to — deterministic, no sidecar needed (mirrors the codex capture above; kiro
  # has no separate --log-file like agy).
  _agent_kiro_log=""
  [[ "$_agent" == "kiro" ]] && _agent_kiro_log="$_agent_log"
  AGENT_KIRO_LOGS+=("$_agent_kiro_log")
  # [INV-70] (#228 round-8): record the generic per-agent log for token parsing.
  # For codex the token line is in its CLEAN stdout capture (AGENT_CODEX_LOGS),
  # not the noisy generic log, so prefer that; every other CLI writes its usage
  # block to $_agent_log.
  if [[ "$_agent" == "codex" && -n "$_agent_codex_stdout" ]]; then
    AGENT_GENERIC_LOGS+=("$_agent_codex_stdout")
  else
    AGENT_GENERIC_LOGS+=("$_agent_log")
  fi
  _agent_verdict_body_path="${_agent_verdict_lane_dir}/verdict.md"
  _agent_prompt=$(build_review_prompt "$_agent" "$_agent_session_id" "$_agent_artifact_path" "$_agent_verdict_body_path")
  _agent_rc_file="${_FANOUT_DIR}/${_agent_session_id}.rc"

  # Re-check after prompt/accounting setup, immediately before creating the
  # member controller. `_run_with_timeout` also serializes its final process
  # spawn against this trip, closing the remaining child-side race.
  if [[ "$TURN_REVIEW_ENABLED" == "true" ]] \
      && turn_fanout_trip_active "$TURN_REVIEW_TRIP_FILE"; then
    : "turn-control-branch: B068"
    TURN_CONTROL_FILE="$_agent_turn_record"
    TURN_CONTROL_FANOUT_TRIP_FILE="$TURN_REVIEW_TRIP_FILE"
    export TURN_CONTROL_FILE TURN_CONTROL_FANOUT_TRIP_FILE
    if ! turn_control_sync_fanout_trip >/dev/null 2>&1; then
      TURN_REVIEW_LAUNCH_REFUSED=true
    fi
    log "Turn-cap fan-out trip became active during member setup; suppressing this and remaining launches."
    break
  fi

  (
    # [Lane-GC PR-5 / INV-118] FD hygiene: close this fan-out member's
    # inherited copy of the guardian write-fd — same rationale as the smoke
    # probe subshell above; a fan-out member can run for the agent's full
    # timeout, so leaving the fd open here would defer the guardian's EOF
    # by up to that timeout on a SIGKILLed-wrapper-only (not full-group)
    # death.
    [[ -n "${ADT_GUARD_FD:-}" ]] && exec {ADT_GUARD_FD}>&-
    # Per-subshell AGENT_CMD override so run_agent dispatches to THIS CLI.
    AGENT_CMD="$_agent"
    begin_session_knowledge review "review-${_agent_session_id}"
    # INV-78 (#233): export this agent's verdict-artifact path into its
    # environment so a CLI (or a future adapter) can read it from the env in
    # addition to the prompt. Scope is THIS subshell only — never leaks to a
    # sibling agent's subshell or the dev side.
    export VERDICT_ARTIFACT_PATH="$_agent_artifact_path"
    # [INV-100] (#355): export THIS agent's rendered comment-fallback verdict
    # body path so `post-verdict.sh` can enforce it read-side (D2) — closing
    # the hole where a RESUMED agent session still holds an OLD prompt (pre-
    # #355 or pre-#354) and would otherwise write a stale/bare path with a
    # fresh mtime. Scope is THIS subshell only.
    export VERDICT_BODY_FILE="$_agent_verdict_body_path"
    # [INV-43 hardened, #360/302a]: record this agent's fan-out lane on a
    # marker env var BEFORE launch. setsid does not clear the environment, so
    # this survives into every descendant — including one that itself calls
    # setsid and escapes the leader's process group (the case the plain PGID
    # group-kill above cannot reach). `_reap_fanout_recorded_descendants`
    # (lib-review-poll.sh) sweeps by this exact marker after verdict
    # resolution. Scope is THIS subshell only — never leaks to a sibling
    # agent's subshell or the dev side.
    export ADT_FANOUT_LANE_MARKER="$_agent_session_id"
    # [INV-110] Sub-lane role tag for THIS fan-out member. ADT_LANE_ID/
    # ADT_LANE_DIR are already inherited from the wrapper's top-level export
    # (Lane-GC PR-2) — every descendant of this subshell, including the CLI
    # and any MCP children it spawns, carries the SAME lane id as the review
    # wrapper itself; ADT_LANE_ROLE is diagnostic-only (distinguishes which
    # spawner recorded a given pgids-file line). _run_with_timeout
    # (lib-agent.sh) reads it when appending to the registry's pgids file.
    export ADT_LANE_ROLE="fanout:${_agent}"
    if [[ "$TURN_REVIEW_ENABLED" == "true" ]]; then
      TURN_CONTROL_FILE="$_agent_turn_record"
      TURN_CONTROL_FANOUT_TRIP_FILE="$TURN_REVIEW_TRIP_FILE"
      TURN_CONTROL_OBSERVE_ACTIVE=1
      [[ "$TURN_REVIEW_MODE" == "hard" ]] \
        && TURN_CONTROL_HARD_ACTIVE=1 \
        || TURN_CONTROL_HARD_ACTIVE=0
      export TURN_CONTROL_FILE TURN_CONTROL_FANOUT_TRIP_FILE
      export TURN_CONTROL_OBSERVE_ACTIVE TURN_CONTROL_HARD_ACTIVE
    fi
    # INV-42 (#173): per-agent launcher resolution. If the operator set an
    # AGENT_REVIEW_LAUNCHER_<AGENT> key (suffix = uppercased name with every
    # non-alphanumeric char → `_`, same transform as the model/extra-args
    # keys), apply it as THIS agent's launcher — tokenized with `eval` (the
    # same trust model lib-agent.sh uses for AGENT_LAUNCHER). Setting the key
    # is the operator asserting "this launcher fits THIS CLI", so it bypasses
    # the INV-38 claude-only guard for this agent specifically (the guard
    # still governs the SHARED AGENT_REVIEW_LAUNCHER default at startup — see
    # lib-agent.sh). A tokenize failure logs a clear line and falls back to
    # naked rather than crashing the subshell.
    #
    # When no per-agent key is set, _resolve_review_agent_launcher returns
    # empty and we fall through to the INV-38 behavior: a claude-only launcher
    # (cc bridge etc.) must not wrap a non-claude CLI, so neutralize the
    # launcher for non-claude members; a claude member keeps its rebound
    # AGENT_LAUNCHER_ARGV. Scope is THIS subshell only — never leaks across
    # fan-out members or to the dev side.
    _bind_review_agent_launcher_argv "$_agent" "review fan-out"
    # The wrapper owns the single review-N.pid; per-agent run_agent must NOT
    # rewrite it (the _run_with_timeout PID-file write is keyed on
    # AGENT_PID_FILE). Point AGENT_PID_FILE at a PRIVATE per-agent PGID sidecar
    # (NOT the shared review-N.pid) so each agent's setsid PGID — the
    # _AGENT_RUN_PID captured in _run_with_timeout — is recorded for
    # _reap_fanout_processes (INV-43, #172) WITHOUT thrashing the dispatcher's
    # liveness model. The subshell PID is NOT a process-group leader (no `set
    # -m` here), so the reaper must group-kill THIS PGID, not the subshell PID.
    AGENT_PID_FILE="${_FANOUT_DIR}/${_agent_session_id}.pgid"
    # INV-41 (#168): per-agent model + extra-args resolution. Each resolves
    # the per-agent override key (AGENT_REVIEW_MODEL_<AGENT> /
    # AGENT_REVIEW_EXTRA_ARGS_<AGENT>, suffix = uppercased name with
    # non-alphanumeric→`_`) else the shared AGENT_REVIEW_MODEL /
    # AGENT_REVIEW_EXTRA_ARGS. Scope is THIS subshell only — never leaks to
    # the dev side or to a sibling agent's subshell. With no per-agent key
    # set, _agent_model == AGENT_REVIEW_MODEL so the run_agent model arg below
    # is identical to the legacy `${AGENT_REVIEW_MODEL:-sonnet}`.
    _agent_model=$(_resolve_review_agent_model "$_agent")
    # Plumb the RESOLVED per-agent review extra-args to BOTH vars the agent
    # primitives read, so the per-agent override is applied regardless of launch
    # path (#212):
    #   - run_agent (every non-codex member) tokenizes AGENT_DEV_EXTRA_ARGS
    #     (lib-agent.sh::run_agent → _parse_extra_args AGENT_DEV_EXTRA_ARGS);
    #   - the codex REVIEW lane (lib-review-codex.sh::_run_codex_review → its
    #     _codex_review_argv) ALSO tokenizes AGENT_DEV_EXTRA_ARGS, so the per-agent
    #     override reaches `codex review`'s argv too.
    # INV-62 (#218): the codex review lane no longer RESUMES (`codex review` has
    # no resume — it is a fresh re-run each time), so the original #212 hazard —
    # `resume_agent` reading the SHARED AGENT_REVIEW_EXTRA_ARGS and inheriting
    # kiro's `--trust-all-tools`, which `codex exec resume` rejected with exit 2 —
    # is GONE. We still assign BOTH vars: AGENT_DEV_EXTRA_ARGS is the one both
    # run_agent and `codex review` read; the AGENT_REVIEW_EXTRA_ARGS alias is kept
    # as belt-and-suspenders for any future resume-bearing path. Scope is THIS
    # subshell only — neither write leaks to the parent fan-out loop or a sibling
    # agent's subshell. The resolver reads the operator-facing review knobs, so
    # operators still configure AGENT_REVIEW_EXTRA_ARGS[_<AGENT>].
    _resolved_review_extra_args=$(_resolve_review_agent_extra_args "$_agent")
    AGENT_DEV_EXTRA_ARGS="$_resolved_review_extra_args"
    AGENT_REVIEW_EXTRA_ARGS="$_resolved_review_extra_args"
    # Issue #526: only the Claude REVIEW member in permission mode `auto`
    # receives per-run filesystem roots and the three deterministic verdict
    # helper grants. Append after operator args so configuration composes
    # predictably; both aliases stay identical for any future resume path.
    _claude_review_apply_permission_injection \
      "$_agent" "${AGENT_PERMISSION_MODE:-auto}" \
      "$_agent_artifact_path" "$_agent_verdict_lane_dir" \
      AGENT_DEV_EXTRA_ARGS AGENT_REVIEW_EXTRA_ARGS
    _agent_session_name="review-pr-${PR_NUMBER}-issue-${ISSUE_NUMBER}-${_agent}"
    # Capture the rc explicitly: the subshell inherits `set -e`, so a non-zero
    # run_agent (the exact case the sidecar records — a CLI launch failure)
    # would abort the subshell BEFORE the printf if we read `$?` on the next
    # line. `|| _rc=$?` suppresses set -e and preserves the true exit code
    # (124 timeout / 137 kill / real launch error) for forensic logging.
    _rc=0
    if [[ "$AGENT_CMD" == "codex" ]]; then
      # INV-62 (#218): the codex REVIEW lane runs the purpose-built `codex review`
      # subcommand (lib-review-codex.sh::_run_codex_review), NOT `codex exec` + a
      # resume loop. `codex review` is natively multi-step and auto-scopes the diff
      # to the PR's merge target, so it never strands mid-review on a large diff —
      # which retires the INV-51 resume loop, the INV-53 JSONL verdict parser, and
      # the INV-55 inline-diff prompt. `_run_codex_review` writes codex's CLEAN
      # review stdout to $_agent_codex_stdout (for the wrapper's stdout→verdict
      # fallback + the stream-error drop-reason scan), re-runs a fresh review on a
      # transient non-zero exit (bounded by CODEX_REVIEW_MAX_RERUNS — subsumes
      # #209), and propagates a sticky 124/137 for the INV-48 timeout-veto. Codex's
      # review TEXT lands in $_agent_codex_stdout (the per-agent stdout capture);
      # the controller's own diagnostics tee to $_agent_log (the `>>"$_agent_log"`
      # below). The codex DEV path (run_agent/resume_agent) stays on `codex exec` —
      # unchanged. Every other CLI keeps the bare run_agent path (else branch) —
      # byte-for-byte unchanged.
      #
      # #218 finding 3 (PR-branch context): `codex review` auto-scopes its diff
      # against the CURRENT checkout's merge-base, but this wrapper runs from
      # PROJECT_DIR (kept on `main` by the dispatcher). Running `codex review` there
      # would review main's (empty) diff, not the PR's — a regression from the
      # deleted INV-55 `gh pr diff <PR_NUMBER>`. So prepare a throwaway PR-branch
      # worktree and run `codex review` FROM it, so the auto-scope resolves to the
      # PR's real diff. The worktree is per-agent (session-id-keyed → no collision
      # across a multi-codex fleet) and torn down right after, regardless of rc.
      #
      # #218 review finding 1 — FAIL CLOSED: if the PR-branch worktree cannot be
      # prepared (no PR_BRANCH, or fetch/add failure), codex MUST NOT cast a vote.
      # An earlier draft "failed open" — it ran `codex review` from PROJECT_DIR with
      # only a warning, but that review can still exit 0 and self-post / wrapper-post
      # a PASS for `main`'s wrong/empty diff, reintroducing the exact safety hole the
      # worktree fix closed (a vote for a non-PR diff). Instead we SKIP the
      # vote-producing review entirely and set a non-(0/124/137) sentinel rc
      # (CODEX_REVIEW_NO_WORKTREE_RC=70) so the post-window sweep resolves codex
      # `unavailable` (dropped from the vote — NOT a deciding FAIL; an infra
      # inability to scope the diff is not a code rejection). The stdout fallback's
      # rc-0 gate also refuses a non-zero rc, so no fabricated verdict can leak.
      _cx_pr_workdir="/tmp/codex-review-wt-${ISSUE_NUMBER}-${_agent_session_id}"
      _cx_wt_ready=false
      if [[ -z "${PR_BRANCH:-}" ]]; then
        log "ERROR: INV-62/#218 PR_BRANCH is empty — cannot scope codex review to the PR. FAILING CLOSED: skipping the codex review (resolves \`unavailable\`, not a vote on the wrong diff)."
      elif _codex_review_prepare_worktree "$PR_BRANCH" "$_cx_pr_workdir"; then
        _cx_wt_ready=true
      else
        log "ERROR: INV-62/#218 could not prepare a PR-branch worktree for codex review (branch '${PR_BRANCH}'). FAILING CLOSED: skipping the codex review (resolves \`unavailable\`) rather than voting on PROJECT_DIR's wrong/empty diff."
      fi
      if [[ "$_cx_wt_ready" == true ]]; then
        # #406 (Layer 3, defense-in-depth): pass the wrapper's fan-out scratch
        # dir as the liveness dir. `_run_codex_review`'s re-run loop re-checks
        # this dir exists before EVERY re-run launch (not just the first run)
        # and breaks instead of spawning once the wrapper has removed it (i.e.
        # verdict resolution + reap already happened — see the `rm -rf
        # "$_FANOUT_DIR"` below). This is a no-op for a fresh/never-re-run
        # invocation; it only matters for a re-run iteration that fires after
        # this agent's own controller has outlived the observe loop's INV-84
        # early exit.
        _run_codex_review "$_agent_prompt" "${_agent_model:-sonnet}" "$_agent_codex_stdout" "$_cx_pr_workdir" "$_FANOUT_DIR" \
          >>"$_agent_log" 2>&1 || _rc=$?
        _codex_review_cleanup_worktree "$_cx_pr_workdir"
      else
        # Fail-closed sentinel: a non-zero, non-timeout rc → `unavailable` (dropped),
        # never a vote. 70 (EX_SOFTWARE) is distinct from a CLI launch failure (1),
        # a timeout (124/137), and a stream error, so the drop-reason path can name
        # it. No `codex review` is launched, so there is no stdout capture to post.
        _rc="${CODEX_REVIEW_NO_WORKTREE_RC:-70}"
      fi
    else
      run_agent "$_agent_session_id" "$_agent_prompt" "${_agent_model:-sonnet}" "$_agent_session_name" \
        >>"$_agent_log" 2>&1 || _rc=$?
    fi
    # #406 (Layer 3b): guard the rc-sidecar write on the fan-out dir still
    # existing. The wrapper `rm -rf`s `_FANOUT_DIR` (see below) once it has
    # read every agent's sidecar — for an agent whose subshell is STILL
    # RUNNING at that point (the INV-84 early-exit race this issue is about),
    # a late write here would otherwise hit "No such file or directory" and
    # print a loud, spurious error to the agent's log for a value nobody will
    # ever read again (the wrapper already resolved this agent's rc from the
    # sidecar-missing default). A deleted dir now produces silence, not noise.
    # `2>/dev/null` MUST precede `>` here: bash opens redirects left-to-right,
    # so `> file 2>/dev/null` still opens `>` first and lets that open's ENOENT
    # error hit the (still stdout-pointed) stderr before the dup2 to /dev/null
    # ever applies — it does NOT suppress it. Putting `2>/dev/null` first (or
    # equivalently wrapping the whole command in `{ ...; } 2>/dev/null`) makes
    # stderr point at /dev/null before the `>` open is attempted, which is what
    # actually silences the TOCTOU race window between the `[[ -d ]]` check and
    # this write (the dir can vanish in between — see the wrapper's `rm -rf
    # "$_FANOUT_DIR"` below).
    [[ -d "$_FANOUT_DIR" ]] && printf '%s\n' "$_rc" 2>/dev/null > "$_agent_rc_file"
  ) &
  # Collect THIS subshell's PID so we wait only the fan-out agents below —
  # not the token-refresh daemon / heartbeat (which never exit). See the
  # _fanout_pids declaration above and INV-40.
  _fanout_pids+=("$!")
done

# No member was launched, so there is no fan-out state to resolve or commit.
# Suppress the crash cleanup transition: a hard accounting-start refusal is a
# retryable launch refusal and must leave the issue in its current state.
if [[ "$TOKEN_REVIEW_LAUNCH_REFUSED" == "true" && ${#AGENT_NAMES[@]} -eq 0 ]]; then
  emit_verdict_trailer "$ISSUE_NUMBER" "$REPO" "failed-non-substantive" \
    "token-budget-launch-refused" 2>/dev/null \
    || log "WARNING: token-budget launch-refusal trailer failed for issue #${ISSUE_NUMBER}"
  # [INV-129 [P3]] round=0 second reset channel (see the aggregate PASS branch).
  itp_post_comment "$ISSUE_NUMBER" "$(_review_round_marker "$ISSUE_NUMBER" "${PR_HEAD_SHA:-}" 0)" 2>/dev/null || true
  rm -rf "$_FANOUT_DIR" 2>/dev/null || true # Temp cleanup failure must not replace launch-refusal routing.
  RESULT_PARSED=true
  exit 1
fi
if [[ "$TURN_REVIEW_LAUNCH_REFUSED" == "true" && ${#AGENT_NAMES[@]} -eq 0 ]]; then
  log "Turn-control record initialization failed before any review member launched; leaving reviewing unchanged."
  # No member launched, so stale scratch cleanup must not mask the refusal.
  rm -rf "$_FANOUT_DIR" 2>/dev/null || true
  RESULT_PARSED=true
  exit 1
fi

# Wait for the fanned-out review agents to finish — by their COLLECTED PIDs
# only. A bare `wait` here would also block on the gh-token-refresh-daemon and
# the heartbeat loop and hang forever (the bug this guards against).
#
# [P1] #2 (#233 review round-4): bounded COMPLETION-OBSERVE loop instead of an
# unconditional `wait`. A landed verdict artifact must NOT be held hostage by an
# agent that hangs in post-verdict.sh / teardown until the wall-clock cap — the
# rename-LAND of the artifact is the completion signal. The loop breaks on EITHER:
#   (a) every fan-out PID has exited (`kill -0` miss for all) — the legacy
#       completion, which inherits each agent's `_run_with_timeout` 124/137 cap, so
#       a genuinely-stuck agent still terminates and its launch rc is preserved
#       (INV-48 timeout-veto intact); OR
#   (b) every agent slot has a RESOLVED FIRST VERDICT (`_all_first_verdicts_resolved`,
#       INV-84, #271) — the EARLY exit. A slot is resolved when its artifact's
#       first-land frozen snapshot exists OR (for a comment-only agent that never
#       writes an artifact file) its verdict comment is observable via the comment
#       poll. This REPLACES the pre-#271 `_all_artifacts_landed` file-only gate,
#       which was permanently DEAD on a MIXED panel (an artifact-writer + a
#       comment-only agent): the comment-only slot never created a file, so the
#       all-files-exist check never held and a single lingering PID pinned the loop
#       to the 6h ceiling (#271). INV-48 is preserved by construction: a slot we
#       early-exit past is ALREADY resolved (its verdict wins over its rc, INV-40),
#       and any unresolved slot (no artifact, no comment) keeps this gate false → we
#       keep waiting on PIDs so that agent still gets its real 124/137 rc for the
#       timeout-veto. `_all_artifacts_landed ⟹ _all_first_verdicts_resolved`, so the
#       all-artifact-writer panel keeps its exact prior behavior.
# A still-running agent we early-exit past is reaped by _reap_fanout_processes
# (its PGID sidecar is written at spawn by _run_with_timeout, before the agent
# body) after verdict resolution. The token-refresh daemon / heartbeat are NOT in
# `_fanout_pids`, so they are never observed here (unchanged from the bare wait).
#
# Defensive: when NO agents resolve (a degraded run with no artifacts and no
# comments), the loop reduces to the legacy "wait until all PIDs exit" behavior. An
# absolute ceiling (VERDICT_ARTIFACT_OBSERVE_TIMEOUT_SECONDS, default 6h — well
# above the per-agent cap) guards against an un-reapable PID; on expiry we break to
# the reaper. The per-round sleep is the shared verdict-poll cadence.
#
# Verdict-keyword regex (closes #95): canonical phrasings plus drift variants.
# Read by _fetch_agent_verdict_body (lib-review-poll.sh) when building the jq
# finder. Keep in sync with _classify_verdict_body — this is the UNION of its
# fail-bucket and pass-bucket patterns (the finder must match anything the
# classifier can bucket). DEFINED HERE (before the observe loop), not at the later
# comment-poll block: INV-84 (#271) makes the observe loop's early-exit gate call
# _fetch_agent_verdict_body for a comment-only agent, which references _VERDICT_RE;
# under `set -u` an unbound _VERDICT_RE would silently kill that `$(...)` fetch
# (condition context suppresses the abort) → the comment branch would resolve
# nothing → the mixed-panel early-exit would stay dead (the very bug #271 fixes).
_VERDICT_RE='Review PASSED|Review APPROVED|APPROVED FOR MERGE|LGTM|Review PASS|Review findings:|Review FAILED|Review REJECTED|Changes requested'
_observe_deadline=$(( SECONDS + ${VERDICT_ARTIFACT_OBSERVE_TIMEOUT_SECONDS:-21600} ))
_observe_interval="${_VERDICT_POLL_INTERVAL_SECONDS:-5}"
# [P1] #2: per-agent "duplicate already warned" flags so a post-land rewrite is
# logged at most once per agent (not once per observe round).
declare -a _ARTIFACT_DUP_WARNED=()
for _i in "${!AGENT_NAMES[@]}"; do _ARTIFACT_DUP_WARNED+=("0"); done
# _freeze_pass — Clause VA5 first-land freeze for every agent (called each round +
# once after the loop so an artifact that lands in the final interval is still
# frozen before resolution). FREEZES the bytes the moment the final file appears,
# so a duplicate `mv` that lands later replaces the live file but NOT the frozen
# snapshot the resolution loop validates. A `duplicate` result is logged once.
_freeze_pass() {
  local _j _res
  for _j in "${!AGENT_NAMES[@]}"; do
    _res=$(_freeze_landed_artifact "${AGENT_ARTIFACT_PATHS[$_j]:-}" "${AGENT_ARTIFACT_SNAPSHOTS[$_j]:-}")
    if [[ "$_res" == "duplicate" && "${_ARTIFACT_DUP_WARNED[$_j]:-0}" != "1" ]]; then
      _ARTIFACT_DUP_WARNED[$_j]="1"
      log "WARNING: INV-78 Clause VA5: a duplicate/late verdict-artifact write landed for '${AGENT_NAMES[$_j]}' AFTER first-land; the first-landed bytes are authoritative and the rewrite is IGNORED (path ${AGENT_ARTIFACT_PATHS[$_j]:-})."
    fi
  done
}
while :; do
  # (a) all fan-out PIDs exited?
  _any_alive=0
  for _fp in "${_fanout_pids[@]}"; do
    if kill -0 "$_fp" 2>/dev/null; then _any_alive=1; break; fi
  done
  # Freeze any newly-landed artifact at FIRST land, BEFORE the resolved check — so
  # the bytes the early-exit signal certifies are exactly the bytes resolved, and
  # so _observe_agent_resolved's artifact branch (snapshot-present) sees a slot
  # whose artifact landed this round.
  _freeze_pass
  [[ "$_any_alive" -eq 0 ]] && break
  # (b) every slot has a RESOLVED FIRST VERDICT? (early exit — INV-48-safe + mixed-
  # panel-aware, INV-84 #271, see above). Artifact frozen-snapshot OR comment
  # observed per slot; the comment fetch runs only for a slot whose artifact has
  # not landed, so an all-artifact-writer panel makes zero extra comment-list calls.
  if [[ "$TURN_REVIEW_MODE" != "hard" ]] && _all_first_verdicts_resolved; then
    log "INV-84: every fan-out review agent (${#AGENT_NAMES[@]}) has a resolved first verdict (artifact landed or comment observed) — proceeding to resolve without waiting on a possibly-hung agent (mixed-panel completion signal). Lingering agent(s) are reaped after resolution."
    break
  fi
  [[ "$TURN_REVIEW_MODE" != "hard" ]] \
    || : "turn-control-branch: B069"
  # Absolute safety ceiling.
  if [[ "$SECONDS" -ge "$_observe_deadline" ]]; then
    log "WARNING: INV-78/INV-84 fan-out observe loop hit the absolute ceiling (${VERDICT_ARTIFACT_OBSERVE_TIMEOUT_SECONDS:-21600}s) with agent(s) still alive and not all first verdicts resolved — proceeding to reap + resolve."
    break
  fi
  sleep "$_observe_interval"
done
# Final freeze pass: covers an artifact that landed in the very last interval
# (between the last sleep and a break), uniformly for all three break paths.
_freeze_pass

# Read each agent's launch exit code AND its setsid PGID from the sidecars
# (INV-43: the PGID must be captured before _FANOUT_DIR is removed below — the
# reaper runs later, after verdict resolution).
for _i in "${!AGENT_NAMES[@]}"; do
  _sid="${AGENT_SESSION_IDS[$_i]}"
  _rc_file="${_FANOUT_DIR}/${_sid}.rc"
  if [[ -f "$_rc_file" ]]; then
    AGENT_LAUNCH_RC["$_sid"]=$(head -n1 "$_rc_file" 2>/dev/null || echo 1)
  else
    # Subshell never wrote a sidecar (crashed before the printf) — treat as
    # a launch failure.
    AGENT_LAUNCH_RC["$_sid"]=1
  fi
  if [[ "$TURN_REVIEW_MODE" == "hard" \
      && "${AGENT_LAUNCH_RC[$_sid]}" == "$TURN_CONTROL_ERROR_RC" ]]; then
    TURN_REVIEW_LAUNCH_REFUSED=true
  fi
  # PGID sidecar (written by run_agent → _run_with_timeout via AGENT_PID_FILE).
  # Missing/empty/non-numeric → no PGID to reap for this agent (it may have
  # died before the setsid spawn).
  _pgid_file="${_FANOUT_DIR}/${_sid}.pgid"
  if [[ -f "$_pgid_file" ]]; then
    _pgid_val=$(head -n1 "$_pgid_file" 2>/dev/null || true)
    [[ "$_pgid_val" =~ ^[0-9]+$ ]] && [[ "$_pgid_val" -gt 0 ]] && _AGENT_PGIDS+=("$_pgid_val")
  fi
  log "Review agent '${AGENT_NAMES[$_i]}' (session ${_sid}) exited with code: ${AGENT_LAUNCH_RC[$_sid]}"
done
rm -rf "$_FANOUT_DIR" 2>/dev/null || true

# ---------------------------------------------------------------------------
# Collect per-agent verdicts and aggregate (INV-40)
# ---------------------------------------------------------------------------
log "Parsing review results from issue comments (per agent)..."

# Verdict-keyword regex (_VERDICT_RE) is defined ABOVE, before the fan-out observe
# loop (INV-84, #271) — the observe-loop early-exit's comment branch references it,
# so it must be in scope by then. It is still the same UNION-of-buckets regex
# _fetch_agent_verdict_body builds its jq finder from here.

# The verdict classifier (_classify_verdict_body, pass|fail FAIL-first, #95), the
# per-round decision (_classify_unresolved_agent, #180), the per-agent verdict
# fetch (_fetch_agent_verdict_body), and the poll loop itself
# (_run_verdict_poll_loop) all live in lib-review-poll.sh (sourced above) so the
# single verdict-classification + polling rule is shared and unit-testable in
# isolation.

# Per-agent verdict polling. The authenticity binding (INV-20) is unchanged —
# actor (BOT_LOGIN) + time window (WRAPPER_START_TS) + the `Review Session`
# trailer presence — EXCEPT we add a per-agent discriminator so N verdict
# comments posted under the SAME GitHub identity don't collapse to one
# (INV-40). The discriminator is the `Review Agent: <name>` line each agent's
# prompt instructs it to emit; the wrapper takes `last` per agent.
#
# Fallback (BOT_LOGIN empty): drop the actor layer, keep the time window, and
# narrow on that agent's own `Review Session.*<session-id>` UUID.
#
# Poll budget (INV-43, #172): the attempt count is resolved from
# _resolve_verdict_poll_attempts — the legacy 6 (30s) for every non-command
# mode, and max(6, ceil(E2E_COMMAND_TIMEOUT_SECONDS/5)) when E2E_MODE=command,
# so a review agent that faithfully runs the (slow) command-mode E2E is not
# dropped as `unavailable` for taking as long as the E2E it was asked to run.
# The loop still stops EARLY once every agent has a verdict, so the happy path
# settles in one round (~5s) regardless of budget.
#
# No early non-zero-rc drop (INV-43 sibling clarification, #180): this loop runs
# AFTER the fan-out `wait`, so every agent CLI has already exited and
# AGENT_LAUNCH_RC is fully populated before round 1. A non-zero CLI exit must
# NOT, by itself, drop an agent while the poll window is still open — the verify
# command can exit non-zero on a soft path, the CLI can exit non-zero just after
# the agent posted its `Review PASSED` verdict, or the verdict comment is still
# propagating to the comments API. So a no-verdict agent keeps being polled
# REGARDLESS of rc (_classify_unresolved_agent returns `keep`) for the full
# INV-43-scaled window — the window IS the propagation grace (#180 Fix 2: no
# separate post-exit grace timer). A verdict the agent DID post wins over the rc
# (INV-40). An agent with no verdict when the window expires is resolved
# `unavailable` by the post-window sweep below — same terminal outcome as before
# #180, just no longer pre-empted on round 1.
_VERDICT_POLL_ATTEMPTS=$(_resolve_verdict_poll_attempts)
log "Verdict-poll budget: ${_VERDICT_POLL_ATTEMPTS} attempt(s) × 5s (E2E_MODE=${E2E_MODE:-none}, command-timeout=${E2E_COMMAND_TIMEOUT_SECONDS:-n/a})"
declare -a AGENT_VERDICTS=()        # pass | fail | unavailable, per index
declare -a AGENT_VERDICT_BODIES=()  # the matched comment body (or empty)
# INV-78 (#233): per-agent verdict SOURCE — `artifact` (resolved from the typed
# JSON file), `artifact-malformed` (file present but schema-fail → treated as
# absent for the vote, surfaced loudly), or `comment-fallback` (no artifact →
# the legacy comment poll / codex stdout path resolved it). Empty until resolved.
# Logged so #228 metrics can measure fallback frequency per CLI.
declare -a AGENT_VERDICT_SOURCES=()
# INV-92 (#298): per-agent EFFECTIVE aggregate dev-actionability, computed from
# the agent's VALIDATED verdict artifact (`_art_json`) DURING the resolution loop
# below — while `_art_json` is still live and BEFORE the per-run artifact dir is
# `rm -rf`'d. A SURVIVING global (sibling of AGENT_VERDICT_BODIES): the
# substantive-FAIL emit site reads THIS array, NOT the deleted snapshot file (a
# re-read at the emit site would always see `absent` → the feature would be
# inert). "true" (the default) iff the artifact is absent/legacy or ≥1 blocking
# finding is dev-actionable; "false" only when EVERY blocking finding is
# non-actionable.
declare -a AGENT_DEV_ACTIONABLE=()
declare -a AGENT_ARTIFACT_SEVERITIES=()
# INV-136 (#488) D4: per-agent sorted/unique REVIEW_PROTECTED_PATHS pattern(s)
# matched by this agent's blocking findings — a sibling of AGENT_DEV_ACTIONABLE,
# computed from the SAME live `_art_json` for the SAME reason (the per-run
# artifact dir is `rm -rf`'d before the emit site runs). Empty string when no
# blocking finding of this agent matched a protected pattern.
declare -a AGENT_MATCHED_PATTERNS=()
for _i in "${!AGENT_NAMES[@]}"; do
  AGENT_VERDICTS+=("")        # filled in below
  AGENT_VERDICT_BODIES+=("")
  AGENT_VERDICT_SOURCES+=("")
  AGENT_DEV_ACTIONABLE+=("true")   # zero-regression default until derived below
  AGENT_MATCHED_PATTERNS+=("")
done

# INV-78 (#233): the verdict-artifact channel — resolve verdicts from the typed
# artifact FILE the agent wrote, BEFORE any comment scraping. For each agent we
# classify its provisioned artifact path (§4.3 verdict.state):
#   - valid     → seed AGENT_VERDICTS from the artifact (PASS→pass / FAIL→fail).
#                 The poll loop below skips agents whose verdict is already set
#                 (`[[ -n … ]] && continue`), so a `valid` seed both gives
#                 artifact>comment precedence AND — when EVERY agent produced an
#                 artifact — makes the loop's first round find everything resolved
#                 and break with ZERO `gh issue view --json comments` calls (the
#                 AC: no comment polling on the all-artifact path).
#   - malformed → surface a LOUD operator error envelope (#231) naming the agent +
#                 the schema error, and leave the agent UNRESOLVED so it flows into
#                 the comment fallback / terminal sweep as `absent` (Clause V1 —
#                 a malformed artifact is NEVER coerced into a silent PASS). We do
#                 NOT read the agent's comment to override a malformed artifact:
#                 the loud envelope + the terminal `unavailable`/`timed-out`
#                 resolution is the contract. (A malformed artifact means the
#                 agent's own machine output is untrustworthy.)
#   - absent    → leave UNRESOLVED; the comment poll loop below resolves it and we
#                 mark its source `comment-fallback` afterward.
# Reading is fail-safe: _classify_verdict_artifact only stats/cats the final
# path (a half-written `.tmp` is never the target → no torn read, Clause VA5) and
# reads ONCE, so a duplicate/late write that lands after this read is ignored.
for _i in "${!AGENT_NAMES[@]}"; do
  _art_path="${AGENT_ARTIFACT_PATHS[$_i]:-}"
  [[ -n "$_art_path" ]] || continue
  # [P1] #2 (#233 review round-5): validate the FROZEN first-land snapshot, not a
  # re-read of the live path. The observe loop copied the artifact to its `.landed`
  # snapshot the moment it first landed, so a duplicate `mv` that arrived in the
  # gap between the land-signal and here replaced the live file but NOT the
  # snapshot — the first-landed bytes are what we resolve (Clause VA5). Fall back
  # to the live path when no snapshot was taken (a degraded no-provisioned-path run
  # or a copy that failed) — never a crash, just today's behavior for that agent.
  _art_read="${AGENT_ARTIFACT_SNAPSHOTS[$_i]:-}"
  [[ -n "$_art_read" && -f "$_art_read" ]] || _art_read="$_art_path"
  # Identity binding (#233 round-2): the artifact's `.runId` MUST equal the
  # session UUID the wrapper minted for THIS slot and `.agent` MUST equal this
  # agent's CLI name — else a buggy adapter that copied example JSON or wrote
  # another agent's identifiers would cast a vote for this slot. A mismatch is
  # classified `malformed` (loud, treated absent), not a silent `valid`.
  _art_out=$(_classify_verdict_artifact "$_art_read" "${AGENT_SESSION_IDS[$_i]}" "${AGENT_NAMES[$_i]}")
  _art_state="${_art_out%%$'\n'*}"
  case "$_art_state" in
    valid)
      _art_json="${_art_out#*$'\n'}"
      _art_json=$(_review_apply_artifact_policy "$_art_json" "$REVIEW_ROUND")
      _art_verdict=$(_verdict_from_artifact_json "$_art_json")
      if [[ "$_art_verdict" == "pass" || "$_art_verdict" == "fail" ]]; then
        AGENT_VERDICTS[$_i]="$_art_verdict"
        AGENT_VERDICT_SOURCES[$_i]="artifact"
        AGENT_ARTIFACT_SEVERITIES[$_i]=$(_review_artifact_highest_severity "$_art_json")
        # [P1] #1 (#233 review round-4): derive the HUMAN-FACING verdict body from
        # the artifact so the wrapper's own rendering paths work when the artifact
        # is the ONLY successful channel (the agent's post-verdict.sh comment
        # failed/never landed). Populating AGENT_VERDICT_BODIES makes LATEST_COMMENT
        # non-empty downstream → the Reviewed-HEAD trailer (INV-04) posts and the
        # FAIL branch takes the SUBSTANTIVE path (not the empty-comment crash path).
        # Pure string render (no API, no _fetch) — preserves the zero-comment-poll
        # AC. The actual wrapper-rendered comment (when the agent's own post failed)
        # is posted later, breadcrumb-gated (see the artifact-render block below).
        AGENT_VERDICT_BODIES[$_i]="$(_verdict_body_from_artifact_json "$_art_json")"
        # INV-92 (#298): derive this agent's EFFECTIVE aggregate dev-actionability
        # from the SAME live `_art_json` (TOCTOU-safe, mirrors INV-49) and stash it
        # into the surviving AGENT_DEV_ACTIONABLE global — the substantive-FAIL
        # emit reads that, NOT the per-run file which is `rm -rf`'d before the emit.
        # Aggregate-OR over blocking findings: "false" only when EVERY blocking
        # finding is non-actionable; "true" otherwise (incl. absent/legacy fields).
        if declare -F review_classify_artifact_dev_actionable >/dev/null 2>&1; then
          AGENT_DEV_ACTIONABLE[$_i]="$(review_classify_artifact_dev_actionable "$_art_json")"
        fi
        # INV-136 (#488) D4: stash this agent's matched protected-path pattern(s)
        # from the SAME live `_art_json`, mirroring AGENT_DEV_ACTIONABLE above —
        # the stall-notice diagnostics need the pattern text, not just the bit.
        if declare -F review_classify_artifact_matched_patterns >/dev/null 2>&1; then
          AGENT_MATCHED_PATTERNS[$_i]="$(review_classify_artifact_matched_patterns "$_art_json")"
        fi
        log "INV-78: resolved review agent '${AGENT_NAMES[$_i]}' verdict-source=artifact verdict=${_art_verdict} (path ${_art_path}) dev-actionable=${AGENT_DEV_ACTIONABLE[$_i]:-true}"
      else
        # A `valid`-classified artifact whose verdict field is neither PASS nor
        # FAIL is impossible under the schema, but never silently approve — leave
        # unresolved for the comment fallback / terminal sweep.
        log "WARNING: INV-78: artifact for '${AGENT_NAMES[$_i]}' classified valid but verdict field unmappable; leaving unresolved (will fall back to comment / terminal sweep)."
      fi
      ;;
    malformed)
      # Loud, distinct state (#231 envelope) — NEVER a silent absent (Clause V1).
      # AGENT_VERDICT_SOURCES[$_i]="artifact-malformed" is the DURABLE record the
      # terminal AGENT_EXIT scan keys on (a malformed prompt-echo exits rc 0, so
      # the launch-rc scan would miss it — same hazard INV-73 documents). We set
      # the source here, NOT an `_any_nonsubstantive_drop=true` flag: that flag is
      # (re-)initialized to false LATER (after this loop), so an early set here
      # would be clobbered. The terminal scan ORs-in any `artifact-malformed`
      # source instead.
      AGENT_VERDICT_SOURCES[$_i]="artifact-malformed"
      # Read the SAME frozen snapshot the classifier used (so the operator-facing
      # error names the first-landed bytes, not a later rewrite).
      _art_err=$(_artifact_schema_error "$_art_read" "${AGENT_SESSION_IDS[$_i]}" "${AGENT_NAMES[$_i]}")
      log "INV-78: review agent '${AGENT_NAMES[$_i]}' wrote a MALFORMED verdict artifact (verdict-source=artifact-malformed; schema/identity error: ${_art_err}); treating as absent for the vote (Clause V1) and surfacing a loud envelope. Path ${_art_path}"
      error_surface "${ISSUE_NUMBER:-}" "VERDICT_ARTIFACT_MALFORMED" \
        "Review agent '${AGENT_NAMES[$_i]}' produced a malformed verdict artifact" \
        "The verdict artifact at ${_art_path} failed schema validation (verdict-artifact.schema.json, INV-78): ${_art_err}" \
        "The agent's verdict was dropped from the vote (treated as absent — never a silent PASS, Clause V1). Re-run the review; if the agent repeatedly emits a malformed artifact, inspect its verdict-writing path against docs/pipeline/schemas/verdict-artifact.schema.json." \
        "docs/pipeline/invariants.md#inv-78" "config" 2>/dev/null || true
      # Left UNRESOLVED: flows into the terminal no-verdict sweep below
      # (rc 124/137 → timed-out veto, else unavailable drop). We deliberately do
      # NOT consult the comment for a malformed-artifact agent.
      ;;
    absent|*)
      : # leave unresolved; comment fallback resolves it and tags the source below
      ;;
  esac
done

# The loop body lives in lib-review-poll.sh (_run_verdict_poll_loop) so the
# round-by-round behavior — not just the per-round decision — is unit-testable
# (#180 regression test stubs the per-agent verdict fetch to return a passing
# verdict only on round ≥2 and asserts a non-zero-rc agent is still counted
# `pass`). It reads AGENT_NAMES / AGENT_SESSION_IDS / AGENT_LAUNCH_RC /
# _VERDICT_POLL_ATTEMPTS and fills AGENT_VERDICTS / AGENT_VERDICT_BODIES.
_run_verdict_poll_loop

# INV-62 (#218): codex review stdout→verdict FALLBACK (double-insurance). The
# codex review prompt asks codex to self-post via post-verdict.sh, but `codex
# review` has its own review-output orchestration and may emit findings to stdout
# WITHOUT honoring the self-post instruction. So for any `codex` member the poll
# loop did NOT resolve to a verdict, the WRAPPER derives the verdict from codex's
# CLEAN review stdout (any `[P1]` → FAIL else PASS) and posts the canonical body
# itself via post-verdict.sh (agent `codex`) — then re-fetches that agent's
# verdict so the comment poller (still the AUTHORITATIVE gate) classifies it. This
# guarantees EXACTLY ONE verdict per codex review: codex self-posted (then this is
# a no-op — the agent already has a verdict and is skipped) OR the wrapper posts
# from parsed stdout — never zero, never two. The SOLE eligibility gate for the
# stdout fallback is a clean exit (rc 0 — a COMPLETED review); see the rc-0 gate
# inside the loop. A genuine stream failure exits NON-ZERO (the CLI exhausts its
# SSE reconnects and `turn.failed`s), so it is filtered by that gate and left
# `unavailable` for the drop-reason path below (a transient 5xx is an infra
# condition, not a code verdict) — it never reaches the stdout fallback. There is
# NO stream-error skip on the rc-0 path: a completed review whose text merely
# MENTIONS `stream disconnected`/`Reconnecting...` (e.g. reviewing this PR's own
# stream-error detector) is a valid clean review and posts a verdict like any
# other (#218 review finding 5).
for _i in "${!AGENT_NAMES[@]}"; do
  [[ "${AGENT_NAMES[$_i]}" == "codex" ]] || continue
  [[ -n "${AGENT_VERDICTS[$_i]}" ]] && continue   # poll loop already classified it pass/fail
  [[ -n "${AGENT_VERDICT_BODIES[$_i]}" ]] && continue
  # INV-78 (#233): a codex member whose verdict ARTIFACT was MALFORMED must NOT be
  # rescued by its stdout — the loud envelope + the terminal `unavailable`/
  # `timed-out` sweep is the contract (Clause V1: a malformed artifact means the
  # agent's machine output is untrustworthy; deriving a vote from its stdout would
  # re-introduce exactly the silent-PASS path the artifact channel forbids). The
  # comment poll loop already skips an `artifact-malformed` agent; this is the
  # SAME guard for the codex stdout fallback (which the poll-loop guard does not
  # cover — it is a separate resolution path). Leave it unresolved for the
  # terminal sweep → dropped `unavailable`.
  if [[ "${AGENT_VERDICT_SOURCES[$_i]:-}" == "artifact-malformed" ]]; then
    log "INV-78: codex member '${AGENT_NAMES[$_i]}' wrote a malformed verdict artifact — NOT deriving a stdout-fallback verdict (Clause V1); leaving unresolved for the terminal sweep (→ unavailable)."
    continue
  fi
  # INV-62 (#218 review finding 2): the stdout fallback may ONLY derive a verdict
  # from a codex review that EXITED CLEANLY (rc 0 — a COMPLETED review). A non-zero
  # exit from _run_codex_review is NOT a review verdict; it is a CLI failure:
  #   - 124/137 → the per-run wall-clock cap killed it (a STICKY rc). Such a run may
  #     have streamed PARTIAL review text before the cap; classifying that truncated
  #     stdout would convert the INV-48 `timed-out` deciding-FAIL (merge VETO) into a
  #     pass/fail vote — silently letting a cap-truncated review merge.
  #   - any OTHER non-zero rc (a usage/auth/config error, a broken invocation that
  #     exhausted CODEX_REVIEW_MAX_RERUNS, …) → codex printed `error: …` to the
  #     capture with NO `[P1]`, so _codex_review_classify_stdout would read it as
  #     PASS and the wrapper would post a FALSE PASS for a review that never ran.
  # In BOTH cases leave the agent UNRESOLVED for the terminal sweep below: a 124/137
  # resolves `timed-out` (veto), any other non-zero resolves `unavailable` (dropped,
  # with the stream-error drop-reason path naming a transient 5xx). Only a clean rc 0
  # run — codex actually completed a review — is eligible for the stdout fallback.
  _cx_launch_rc="${AGENT_LAUNCH_RC[${AGENT_SESSION_IDS[$_i]}]:-1}"
  [[ "$_cx_launch_rc" -eq 0 ]] || {
    log "INV-62: codex review exited non-zero (rc ${_cx_launch_rc}) — NOT a completed review; leaving unresolved for the terminal sweep (timed-out / unavailable), no stdout-fallback verdict."
    continue
  }
  _cx_stdout="${AGENT_CODEX_LOGS[$_i]:-}"
  # #218 review findings 2 + 5: we reach here ONLY for a COMPLETED review (rc 0,
  # the gate above). A COMPLETED review is ALWAYS eligible for the stdout fallback —
  # the wrapper classifies its capture (`_codex_review_classify_stdout`: `[P1]` →
  # fail, else pass; empty → pass) and posts. There is NO stream-error skip on this
  # path:
  #   - A genuine stream failure exits NON-ZERO (the CLI exhausts its SSE reconnects
  #     and `turn.failed`s) and is therefore already filtered by the rc-0 gate above
  #     → it resolves `unavailable` via the terminal sweep + the stream-error
  #     drop-reason path, never reaching here.
  #   - On an rc-0 capture, `_codex_review_has_stream_error` is a BROAD substring
  #     scan (`stream disconnected before completion` / `Reconnecting... N/M`) — a
  #     LEGITIMATE completed review that merely MENTIONS those phrases (e.g. reviewing
  #     this PR's stream-error fixtures / the stream-error detector itself) with no
  #     `[P1]` would falsely match a "pure stream error" skip and get dropped
  #     `unavailable` instead of posting the default PASS — a false negative that
  #     violates INV-62's "exactly one verdict" guarantee (#218 review finding 5).
  # So the rc-0 gate is the SOLE gate: every completed review (empty capture, clean
  # text, or text that happens to mention stream-error strings) posts exactly one
  # verdict. An empty/missing capture is a valid clean review (classifier → pass,
  # body composer → default pass body) and is NOT dropped.
  _cx_verdict=$(_codex_review_classify_stdout "$_cx_stdout")
  # INV-73 (#252): a `malformed` classification means codex echoed its prompt /
  # startup trace instead of a review (an rc-0 run with NO verdict — re-run to
  # exhaustion by _run_codex_review, still malformed). The prompt text contains the
  # literal `[P1]` (the "Prefix EACH blocking finding" instruction + quoted prior
  # findings), so deriving a verdict from it would post a PHANTOM blocking FAIL that
  # vetoes an otherwise-clean PR. So do NOT classify it pass/fail and do NOT compose
  # a `Review findings:` body from it: leave the agent UNRESOLVED for the terminal
  # sweep, which resolves it `unavailable` (dropped — contributes no INV-40 vote,
  # the "absent ⇒ not a deciding vote" semantics) with a `malformed-output` drop
  # reason (the same per-CLI drop-reason path as stream-error / config-error).
  if [[ "$_cx_verdict" == "malformed" ]]; then
    log "INV-73: codex review stdout is a prompt-echo / startup-trace (no verdict) — NOT deriving a phantom verdict; leaving codex unresolved for the terminal sweep (→ unavailable, malformed-output drop reason)."
    continue
  fi
  log "INV-62: codex did not self-post a verdict — wrapper deriving '${_cx_verdict}' from codex review stdout and posting on its behalf."
  # [INV-132] (#481, R1): record that THIS agent's verdict came from the
  # legacy stdout-classify route (_codex_review_classify_stdout supplied
  # `$_cx_verdict`) — a real, branchable flag the severity-scoring call site
  # below consults, NOT a log line. This is the ONLY route where the raw
  # capture (AGENT_CODEX_LOGS[i]) may be scored for severity (after
  # stripping); an artifact-resolved or ordinary comment-poll-resolved codex
  # verdict is NEVER tagged this way and always scores AGENT_VERDICT_BODIES[i]
  # like every other agent. Set BEFORE the post so a failed post (the `else`
  # branch below) still records the route accurately for its own retry.
  AGENT_VERDICT_SOURCES[$_i]="codex-stdout-fallback"
  _cx_body_file=$(mktemp "/tmp/codex-review-fallback-${ISSUE_NUMBER}-XXXXXX.md")
  _codex_review_compose_body "$_cx_verdict" "$_cx_stdout" > "$_cx_body_file" 2>/dev/null || true
  # [INV-81] AC1: this is a WRAPPER-owned verdict post (codex didn't self-post) —
  # append the run footer so the comment links to the durable run dir.
  _append_run_footer_to_file "$_cx_body_file"
  _cx_fb_model=$(_resolve_review_agent_model "codex")
  _cx_fb_model="${_cx_fb_model:-sonnet}"
  if bash "${SCRIPT_DIR}/post-verdict.sh" "$ISSUE_NUMBER" "$_cx_verdict" "$_cx_body_file" \
       codex "${AGENT_SESSION_IDS[$_i]}" "$_cx_fb_model" >/dev/null 2>&1; then
    # Re-fetch this agent's verdict so the AUTHORITATIVE poller classifies the
    # comment the wrapper just posted (INV-40 precedence: a posted verdict wins).
    _cx_refetched=$(_fetch_agent_verdict_body "codex" "${AGENT_SESSION_IDS[$_i]}")
    if [[ -n "$_cx_refetched" ]]; then
      AGENT_VERDICT_BODIES[$_i]="$_cx_refetched"
      AGENT_VERDICTS[$_i]=$(_classify_verdict_body "$_cx_refetched")
      log "INV-62: wrapper-posted codex verdict classified as '${AGENT_VERDICTS[$_i]}' by the comment poller."
    else
      # The post SUCCEEDED (rc 0), but the GitHub comments API has not surfaced the
      # just-posted comment yet — the same propagation lag _run_verdict_poll_loop
      # polls across rounds to absorb. Do NOT leave the agent unresolved: the
      # post-window sweep below would then drop a successfully-posted verdict as
      # `unavailable` (spuriously removing codex from the unanimous vote). The
      # wrapper KNOWS the verdict it composed + posted, and the poller would
      # classify that comment IDENTICALLY (post-verdict.sh prepends the canonical
      # `Review PASSED` / `Review findings:` first line keyed off the same
      # pass/fail arg), so resolve from the wrapper's own composed body — never
      # zero verdicts for a comment that did land.
      AGENT_VERDICT_BODIES[$_i]=$(cat "$_cx_body_file" 2>/dev/null || true)
      AGENT_VERDICTS[$_i]="$_cx_verdict"
      log "INV-62: codex verdict comment posted but the re-fetch lagged (API propagation); resolving '${_cx_verdict}' from the wrapper's composed body so the landed verdict is not dropped."
    fi
  else
    log "WARNING: INV-62 codex stdout-fallback post failed (post-verdict.sh non-zero); codex remains unresolved → unavailable."
  fi
  rm -f "$_cx_body_file" 2>/dev/null || true
done

# INV-143 (#526): Claude final-text verdict fallback. Artifact and comment
# resolution have already run, so this loop only sees a truly unresolved Claude
# member. The source is the wrapper's own session-bound stream-json capture,
# never GitHub-visible prose. Eligibility is deliberately narrow: rc 0, feature
# knob enabled, and no malformed artifact (INV-78 Clause V1). The recognizer has
# a `none` state and accepts only canonical first-line grammar from the last
# valid, non-error result record.
for _i in "${!AGENT_NAMES[@]}"; do
  _claude_apply_final_text_fallback "$_i"
done

# INV-78 (#233): tag the verdict SOURCE for every agent the artifact-first pass
# did NOT already resolve. Any agent that now has a verdict but an empty source
# was resolved by the comment poll loop or the codex stdout fallback — i.e. it
# produced NO artifact and we fell back to today's comment channel. Logging
# `verdict-source=comment-fallback agent=<a>` makes the per-CLI fallback frequency
# measurable by #228 metrics (the signal that gates eventual comment-fallback
# removal). Agents resolved from a `valid` artifact already carry source=artifact;
# `artifact-malformed` agents are still unresolved here (they fall through to the
# terminal sweep). A still-unresolved agent (absent artifact, no comment) is
# tagged `none` by the post-terminal-sweep loop further below (it gets no verdict
# from EITHER channel) — so #228 metrics see a complete per-CLI denominator.
for _i in "${!AGENT_NAMES[@]}"; do
  if [[ -n "${AGENT_VERDICTS[$_i]}" && -z "${AGENT_VERDICT_SOURCES[$_i]}" ]]; then
    AGENT_VERDICT_SOURCES[$_i]="comment-fallback"
    log "INV-78: resolved review agent '${AGENT_NAMES[$_i]}' verdict-source=comment-fallback verdict=${AGENT_VERDICTS[$_i]} (no artifact; comment channel)"
  fi
done

# [P1] #1 (#233 review round-5): the wrapper-rendered human-facing verdict comment
# is now ONE AGGREGATE comment posted from `AGGREGATE` (see the block right after
# `_aggregate_review_verdicts` below), NOT a per-agent breadcrumb-gated re-post.
# The old per-agent loop had two defects the aggregate post fixes: (a) an agent
# that landed a valid artifact but was reaped BEFORE it ever called post-verdict.sh
# left no breadcrumb → no rendered comment at all; (b) multiple breadcrumb-leaving
# artifact agents could emit CONTRADICTORY per-agent PASS+FAIL comments. The single
# aggregate post emits exactly one comment matching the INV-40 aggregate, gated so
# it never double-posts on the pure comment-channel path (where agents already
# posted their own). AGENT_VERDICT_BODIES is still populated from the artifact in
# the resolution loop above — it feeds LATEST_COMMENT, which the aggregate post
# renders.

# Any agent still unresolved after the poll window is terminally resolved here
# (no verdict comment within the window). This is the SINGLE terminal resolution
# point for a no-verdict agent (#180): whether the CLI exited clean (rc 0) or
# non-zero, the loop kept polling it for the full budget; only here, at window
# expiry, is it resolved.
#
# INV-48 (#185) splits that resolution by launch rc via _classify_noverdict_agent:
#   - rc 124 (timeout) / 137 (kill-after KILL) → `timed-out` → a DECIDING FAIL
#     in _aggregate_review_verdicts (the merge is VETOED). A review agent reaped
#     by the 1h review cap must be loud, not silently dropped — otherwise a 1h
#     cap could turn a slow-but-legit review (e.g. a >1h CI queue) into a pass.
#   - any other no-verdict rc (0 clean-but-silent, 1 launch failure, …) →
#     `unavailable` → dropped from the vote, exactly as before #185.
# A verdict the agent DID post already won in the poll loop (INV-40 precedence),
# so this sweep only ever runs for genuinely no-verdict agents.
for _i in "${!AGENT_NAMES[@]}"; do
  [[ -n "${AGENT_VERDICTS[$_i]}" ]] && continue
  AGENT_VERDICTS[$_i]=$(_classify_noverdict_agent "${AGENT_LAUNCH_RC[${AGENT_SESSION_IDS[$_i]}]:-1}")
done

# INV-78 (#233): tag the verdict SOURCE for every agent STILL without one after
# the terminal sweep — an `absent` artifact with no comment either (the genuine
# no-verdict drop, resolved `unavailable`/`timed-out` above). It produced no
# verdict via EITHER channel, so it is `none` (distinct from `comment-fallback`,
# which means a verdict WAS resolved off the comment). This gives #228 metrics a
# complete per-CLI denominator — a dropped no-artifact agent is no longer source-
# less. `artifact-malformed` agents keep that source (set in the artifact-first
# pass); only a truly empty source is filled here.
for _i in "${!AGENT_NAMES[@]}"; do
  if [[ -z "${AGENT_VERDICT_SOURCES[$_i]}" ]]; then
    AGENT_VERDICT_SOURCES[$_i]="none"
    log "INV-78: review agent '${AGENT_NAMES[$_i]}' produced no verdict via either channel (verdict-source=none; resolved ${AGENT_VERDICTS[$_i]})"
  fi
done

# INV-43 (#172): reap any fan-out agent process group that is still alive now
# that verdicts are resolved — a dropped/undecided agent's CLI must not outlive
# its review round (orphaned-process side effect). No-op when every agent
# already exited (the common case, since the fan-out `wait` returned above).
# Pass the collected setsid PGIDs (NOT the subshell PIDs — those are not group
# leaders without job control; see _reap_fanout_processes in lib-review-poll.sh).
# INV-46 (#182): also pass the E2E lane's PGID so a lingering command-mode
# verify subtree (e.g. a long `--watch`) is group-killed here too — the lane ran
# synchronously in Phase A, so it has normally already exited (no-op), but a
# subtree the lane backgrounded and orphaned is reaped on this pass.
_reap_fanout_processes "${_AGENT_PGIDS[@]:-}" "${_AGENT_PGIDS_E2E:-}"

# [INV-43 hardened, #360/302a]: best-effort sweep for a fan-out child that
# re-parented out of its leader's process group (e.g. it called setsid
# itself) and so survived the group-kill above. Matches on the
# ADT_FANOUT_LANE_MARKER exported into each agent's subshell before launch
# (AGENT_SESSION_IDS[*] are the recorded values) — reaches any descendant
# that still carries that marker in its environment. A truly detached
# grandchild with no identifying env state is explicitly out of scope (see
# lib-review-poll.sh::_reap_fanout_recorded_descendants doc comment) — this
# sweep does not claim to reach it.
_reap_fanout_recorded_descendants "ADT_FANOUT_LANE_MARKER" "${AGENT_SESSION_IDS[@]:-}"

# [#406 defense-in-depth]: TERM->KILL each fan-out CONTROLLER SUBSHELL PID
# directly. Neither reap above reaches it: `_reap_fanout_processes` kills the
# AGENT's setsid PGID (one level below the controller); the marker sweep
# cannot see it (the marker is exported inside this ALREADY-RUNNING subshell,
# which never rewrites its own /proc/<pid>/environ). Layer 1 (the adapter's
# rc>=128 terminal break) is the PRIMARY fix for the observed incidents — once
# `_reap_fanout_processes` above SIGTERMs a still-running `codex review`, the
# adapter's re-run loop now breaks on that 143 and the controller subshell
# runs off its own end. This sweep is the belt-and-suspenders backstop for a
# path where the recorded-PGID kill missed (e.g. the `.pgid` sidecar was never
# written) and the controller subshell is consequently still alive here.
# Direct PID kill ONLY (never a group form `kill -- -$pid`) — see
# lib-review-poll.sh::_reap_fanout_controller_subshells for why a group kill
# here would target the WRAPPER's own pgid, and why these PIDs are never
# lane_record_pgid'd (a later Lane-GC lane_kill on this pgid would kill the
# live wrapper).
_reap_fanout_controller_subshells "${_fanout_pids[@]:-}"

# [#406 review finding, round 2]: repeat the marker sweep AFTER killing the
# controllers. A controller that passed its liveness-dir check and had
# already committed to `_one_codex_review_run`'s launch (i.e. it is between
# the check and the actual `_run_with_timeout` spawn) can still fork ONE more
# marked `codex review` child in the window between the FIRST marker sweep
# above and this section's controller-PID kill — that child is born with the
# marker (it inherits the subshell's exported env) but landed too late for
# the first sweep to see it, and its PGID was never sidecar-recorded (the
# fan-out dir is already gone by this point). Re-running the same sweep here
# catches exactly that child: idempotent against every PID the first pass
# already reaped (already dead → silent skip) and reaches the late-spawned
# one the first pass structurally could not see yet.
_reap_fanout_recorded_descendants "ADT_FANOUT_LANE_MARKER" "${AGENT_SESSION_IDS[@]:-}"

# [INV-142] A hard member trip or unpublished cap is resolved only after each
# live member had the opportunity to terminate through its own watchdog and the
# existing INV-43 post-resolution reapers ran as last-resort containment.
# Prefer the shared trip's selected trigger; if publication failed, recover the
# durable cap winner directly from member records. The shared orchestration also
# records natural completion and handles a partial launch refusal. Its terminal
# return codes bypass verdict aggregation, approval, and merge.
_turn_review_post_fanout_decision() {
  local post_rc="${1:-1}"
  case "$post_rc" in
    0)
      # Return 2 exclusively for the non-terminal "continue aggregation" path.
      return 2
      ;;
    "$TURN_CONTROL_REVIEW_ROUTED_RC")
      RESULT_PARSED=true
      return 0
      ;;
    "$TURN_CONTROL_REVIEW_REFUSED_RC")
      : "turn-control-branch: B074"
      log "Turn-control initialization failed after a partial review launch; refusing verdict aggregation and leaving reviewing unchanged."
      RESULT_PARSED=true
      return 1
      ;;
    *)
      log "ERROR: review post-fan-out turn control could not complete; refusing aggregation and leaving any live intent for recovery."
      RESULT_PARSED=true
      return 1
      ;;
  esac
}

if [[ "$TURN_REVIEW_ENABLED" == "true" ]]; then
  _turn_review_accounting_required=false
  if token_budget_enabled || [[ "$TURN_REVIEW_MODE" == "hard" ]]; then
    _turn_review_accounting_required=true
  fi
  _turn_review_post_rc=0
  turn_control_review_post_fanout \
    "$ISSUE_NUMBER" "$TURN_REVIEW_TRIP_FILE" \
    AGENT_TURN_RECORDS AGENT_ACCOUNTING_IDS \
    AGENT_GENERIC_LOGS AGENT_ACCOUNTING_RESULTS \
    "$TURN_REVIEW_LAUNCH_REFUSED" "$_turn_review_accounting_required" \
    "$TURN_REVIEW_MODE" \
    || _turn_review_post_rc=$?
  if [[ "$_turn_review_post_rc" == "$TURN_CONTROL_REVIEW_REFUSED_RC" ]] \
      && token_budget_enabled; then
    _turn_review_partial_budget_rc=0
    _token_review_evaluate_members_once || _turn_review_partial_budget_rc=$?
    case "$_turn_review_partial_budget_rc" in
      10)
        if ! terminal_intent_cleanup_transition \
            "$ISSUE_NUMBER" "reviewing" "reviewing" "pending-dev"; then
          log "ERROR: token-budget member terminal transition failed during partial turn-control refusal; leaving the live intent for dispatcher recovery."
          RESULT_PARSED=true
          exit 1
        fi
        RESULT_PARSED=true
        exit 0
        ;;
      0) ;;
      21)
        log "ERROR: token-budget member violation could not persist its terminal intent during partial turn-control refusal."
        RESULT_PARSED=true
        exit 1
        ;;
      *)
        log "ERROR: token-budget member evaluation failed during partial turn-control refusal (rc=${_turn_review_partial_budget_rc})."
        RESULT_PARSED=true
        exit 1
        ;;
    esac
  fi
  _turn_review_wrapper_rc=0
  _turn_review_post_fanout_decision "$_turn_review_post_rc" \
    || _turn_review_wrapper_rc=$?
  if [[ "$_turn_review_wrapper_rc" -ne 2 ]]; then
    exit "$_turn_review_wrapper_rc"
  fi
fi

# ---------------------------------------------------------------------------
# Issue #449 (R1): pre-aggregation severity-aware blocking ratchet.
# ---------------------------------------------------------------------------
# Runs AFTER per-agent pass/fail classification (the terminal no-verdict sweep
# above) and BEFORE _aggregate_review_verdicts below — the exact hook point
# the issue specifies. For each agent classified `fail`, extract the highest
# severity tag from its findings text and demote to `pass` (non-blocking for
# THIS round) when `shouldBlockFinding` says the round's floor doesn't reach
# it. `unavailable`/`timed-out` agents pass through unchanged (no findings
# text to score).
#
# [INV-132] (#481): the text scored is chosen by RESOLUTION CHANNEL — a real,
# branchable value in AGENT_VERDICT_SOURCES[i], NOT agent identity and NOT a
# parsed log line. An artifact-resolved (source=="artifact") or ordinary
# comment-poll-resolved (source=="comment-fallback") codex verdict scores
# AGENT_VERDICT_BODIES[i] — identical to every other agent's path. ONLY a
# verdict resolved via the legacy stdout-classify route
# (source=="codex-stdout-fallback", set at the exact call site where
# `_codex_review_classify_stdout` supplied the verdict, above) scores the raw
# AGENT_CODEX_LOGS[i] capture — and even then, only after stripping the
# echoed prompt (`_codex_review_strip_prompt_echo`, adapters/codex.sh).
#
# Pre-fix, a codex member with a captured stdout file was ALWAYS scored from
# its RAW stdout regardless of resolution channel — even an artifact-resolved
# verdict, whose clean rendered body sat unused in AGENT_VERDICT_BODIES[i].
# The raw capture always starts with build_review_prompt's own echoed prompt
# (a large block of UNTAGGED numbered checklist/instruction lines), which
# _review_extract_highest_severity's per-finding fail-safe scan (correctly)
# collapses to `none`. `none` always blocks (shouldBlockFinding's fail-safe
# default) AND counts as P0/P1-class for _aggregate_has_p0p1_fail, so R1's
# ratchet never demoted a codex verdict and INV-127's round-cap counter
# advanced even on a P2-only round, eventually tripping a false "P0/P1 floor
# is still failing" report.
declare -a AGENT_HIGHEST_SEVERITY=()
# [P1] #2 (#449 review round 5): tracks whether ANY agent's verdict was
# demoted by the severity ratchet this round, independent of
# `_any_deciding_artifact`. The demotion rewrites AGENT_VERDICT_BODIES[i] in
# memory, but that corrected body was previously posted ONLY when
# `_any_deciding_artifact` was true — on a comment-only/fallback run (e.g. the
# codex stdout fallback, or any agent resolved via `_classify_verdict_body`
# rather than the verdict-artifact channel) `_any_deciding_artifact` is
# false, so the wrapper skipped posting and the agent's ORIGINAL, now-STALE
# "Review findings: ... [BLOCKING] ..." comment remained the only visible
# verdict — misleading a human reader and the dev-resume prompt's
# `[P1]`/`BLOCKING` scan (autonomous-mode.md), which would treat an
# internally-demoted PASS as still having outstanding blocking feedback.
_any_severity_demotion=false
for _i in "${!AGENT_NAMES[@]}"; do
  # Artifacts have already been normalized from typed fields. Rescanning their
  # prose would allow a quoted [P3] to mask an untagged or mandatory blocker.
  if [[ "${AGENT_VERDICT_SOURCES[$_i]:-}" == artifact ]]; then
    AGENT_HIGHEST_SEVERITY[$_i]="${AGENT_ARTIFACT_SEVERITIES[$_i]:-none}"
    continue
  fi
  _sev_text=""
  _sev_region_text=""
  _is_codex_stdout_fallback=false
  if [[ "${AGENT_VERDICT_SOURCES[$_i]:-}" == "codex-stdout-fallback" && -n "${AGENT_CODEX_LOGS[$_i]:-}" && -f "${AGENT_CODEX_LOGS[$_i]}" ]]; then
    # [INV-132] (#481 R1): the ONLY branch that scores the raw capture — a
    # verdict resolved via the legacy stdout-classify route
    # (_codex_review_classify_stdout supplied it, tagged at that exact call
    # site above), which never rendered a findings BODY the way the artifact
    # or comment-poll channels do. Strip the echoed prompt before scoring —
    # the raw capture always leads with build_review_prompt's own echoed
    # checklist, which would otherwise fail-safe-collapse to `none`.
    _is_codex_stdout_fallback=true
    _sev_text=$(_codex_review_strip_prompt_echo "${AGENT_CODEX_LOGS[$_i]}")
    # [INV-133] (#490): the WIDER corroboration region (FIRST codex-role
    # turn marker to EOF, adapters/codex.sh) a quoted-marker hijack of the
    # LAST-marker tail above cannot exclude a genuine finding from — see
    # `_review_apply_severity_filter_corroborated`'s call below.
    _sev_region_text=$(_codex_review_full_response_region "${AGENT_CODEX_LOGS[$_i]}")
  else
    # Every other resolution channel — artifact, comment-fallback, or a
    # codex agent that self-posted via the ordinary poll loop — scores
    # AGENT_VERDICT_BODIES[i], identical to the non-codex path (R1).
    _sev_text="${AGENT_VERDICT_BODIES[$_i]:-}"
  fi
  _pre_filter_verdict="${AGENT_VERDICTS[$_i]}"
  if [[ "$_is_codex_stdout_fallback" == true ]]; then
    # [INV-133] (#490): corroborate a would-be demotion against the wider
    # region before trusting it — a quoted turn-marker line inside the
    # final response can hijack the narrow LAST-marker tail search
    # (`_sev_text`) and discard a genuine [P0]/[P1] finding that precedes
    # it, silently reducing the scored severity. Every other resolution
    # channel is unaffected (no region concept applies to a rendered body).
    #
    # [pr-test-analyzer finding]: AGENT_HIGHEST_SEVERITY MUST be computed
    # via the matching `_review_highest_severity_corroborated` helper, not
    # a bare `_review_extract_highest_severity` on either text alone.
    # AGENT_HIGHEST_SEVERITY feeds `_aggregate_has_p0p1_fail` below —
    # INV-127's own terminal-floor gate for the round-cap breaker. Scoring
    # only the tail would report P2 even on a refused demotion (the region
    # held the real P1), silently defeating that breaker for the hijack
    # scenario this fix exists for and turning the documented "eventually
    # stalls to an operator" residual into an unbounded loop. Scoring the
    # region with the full per-finding extractor is ALSO wrong (a
    # different, sibling bug the corroboration filter itself avoids via
    # `_review_region_has_terminal_tag`'s bare-tag scan): the region
    # includes reasoning/tool-call turns, which routinely contain ordinary
    # untagged numbered prose that would collapse the region's own
    # extraction to `none` for many ORDINARY clean reviews. The dedicated
    # helper mirrors the filter's own branch structure so the two never
    # disagree about which text drove a given round's decision.
    AGENT_HIGHEST_SEVERITY[$_i]=$(_review_highest_severity_corroborated "$_sev_text" "$_sev_region_text" "$REVIEW_ROUND")
    AGENT_VERDICTS[$_i]=$(_review_apply_severity_filter_corroborated "${AGENT_VERDICTS[$_i]}" "$_sev_text" "$_sev_region_text" "$REVIEW_ROUND")
  else
    AGENT_HIGHEST_SEVERITY[$_i]=$(_review_extract_highest_severity "$_sev_text")
    AGENT_VERDICTS[$_i]=$(_review_apply_severity_filter "${AGENT_VERDICTS[$_i]}" "$_sev_text" "$REVIEW_ROUND")
  fi
  if [[ "$_pre_filter_verdict" == "fail" && "${AGENT_VERDICTS[$_i]}" == "pass" ]]; then
    _any_severity_demotion=true
    log "Issue #449: severity ratchet demoted '${AGENT_NAMES[$_i]}' fail→pass at round ${REVIEW_ROUND} (highest severity: ${AGENT_HIGHEST_SEVERITY[$_i]}, below this round's blocking floor)."
    # Re-render AGENT_VERDICT_BODIES[i] on demotion. It still holds the
    # ORIGINAL "Review findings:" / "[BLOCKING]" text, which would otherwise
    # flow unchanged into LATEST_COMMENT and get posted as
    # "Review PASSED - Review findings: ... [BLOCKING] ..." — not just
    # confusing to a human reader, but a LIVE parsing hazard: the dev-resume
    # prompt (autonomous-mode.md) explicitly scans issue comments for
    # "Review findings:" as an actionable-feedback signal, so a demoted PASS
    # comment that still contains that literal substring could make a future
    # dev-resume session treat an ALREADY-PASSED review as still having
    # outstanding blocking feedback. Strip the two load-bearing substrings
    # (`Review findings:` prefix line, `[BLOCKING]` per-finding marker) while
    # KEEPING the rest of the original findings text for transparency (the
    # operator can still see what was found and why it no longer blocks).
    _demoted_body="${AGENT_VERDICT_BODIES[$_i]:-}"
    _demoted_body="${_demoted_body#Review findings:}"
    _demoted_body="${_demoted_body//\[BLOCKING\]/[non-blocking]}"
    # Also de-fang the decision-gate summary line (still says "-- FAIL." and
    # "blocking finding(s)" verbatim, both load-bearing tokens the dev-resume
    # prompt's [P1]/BLOCKING scan and lib-review-poll.sh's FAIL classifier
    # key on — a regex substitution, not a literal replace, since N varies).
    _demoted_body=$(printf '%s' "$_demoted_body" | sed -E 's/Findings->Decision Gate: ([0-9]+) blocking finding\(s\) -- FAIL\./Findings->Decision Gate: \1 finding(s) below this round'"'"'s severity floor -- non-blocking./')
    AGENT_VERDICT_BODIES[$_i]="Non-blocking note (severity ratchet, round ${REVIEW_ROUND}, issue #449): '${AGENT_NAMES[$_i]}' found only ${AGENT_HIGHEST_SEVERITY[$_i]}-severity finding(s), below this round's blocking floor. Recorded for visibility, not blocking this review.
${_demoted_body}"
  fi
done

# Aggregate under the unanimous-PASS rule (INV-40). Map the aggregate onto the
# existing PASSED_VERDICT / LATEST_COMMENT / AGENT_EXIT variables so the
# downstream PASS / FAIL / crash branches and the six emit_verdict_trailer
# call sites run UNCHANGED — exactly ONE aggregated INV-35 trailer and ONE
# INV-04 Reviewed-HEAD trailer per review run.
# Hard turn control started strict accounting for every member. Close those
# records before aggregate computation so a timeout/control-plane run cannot
# advance toward approval with usage left in a nonterminal state.
if [[ "$TURN_REVIEW_MODE" == "hard" ]] \
    && ! _turn_control_commit_review_results \
      "$ISSUE_NUMBER" AGENT_ACCOUNTING_IDS AGENT_GENERIC_LOGS \
      AGENT_VERDICTS AGENT_ACCOUNTING_RESULTS; then
  log "ERROR: hard review usage accounting did not reach a durable terminal state; refusing verdict aggregation."
  RESULT_PARSED=true
  exit 1
fi

AGGREGATE=$(_aggregate_review_verdicts "${AGENT_VERDICTS[@]}")
log "Per-agent verdicts: ${AGENT_VERDICTS[*]} → aggregate: ${AGGREGATE}"

# [P1] #1/#2 (#449 codex review round 4): a `fail` aggregate can be produced
# EITHER by a genuine per-agent `fail` (a real, severity-scored blocking
# finding survived the ratchet) OR by an INV-48 `timed-out` veto with NO
# findings text at all — `_aggregate_review_verdicts` correctly folds both
# into the same merge-blocking `fail` (a hung reviewer still blocks the
# merge), but neither R1's round counter nor INV-127's cap should advance on
# a round where EVERY deciding fail was a bare timeout: no agent actually
# scored a severity, so there is no evidence the ratchet's own floor is
# "still failing". `_aggregate_has_substantive_fail` (lib-review-aggregate.sh)
# makes this narrower distinction available to both gates below.
_AGGREGATE_SUBSTANTIVE_FAIL=$(_aggregate_has_substantive_fail "${AGENT_VERDICTS[@]}")

# [P1] (#449 codex review round 7; R5 re-documented by issue #475, INV-129):
# `_AGGREGATE_SUBSTANTIVE_FAIL` only tells INV-127 that a REAL (non-timeout)
# fail survived the severity filter — not WHICH severity survived. INV-127's
# own fingerprint requires the ratchet's TERMINAL floor (P0/P1) to still be
# failing, not merely "a fail survived at THIS round's possibly-low floor" —
# a P2 finding blocks at rounds 1-4. This gate (`_aggregate_has_p0p1_fail`,
# lib-review-aggregate.sh) and its call site below are UNCHANGED by INV-129
# — byte-identical to the #449-era code — but its original justification no
# longer carries load: it was written when R1's `review-round-counter` was
# head-SCOPED (reset to 1 on every new push), so a PR surfacing only P2
# findings across a run of new heads would keep re-entering the round 1-4
# floor and never actually reach a P0/P1, yet would still advance INV-127's
# head-AGNOSTIC counter under a mere-substantive gate. Under INV-129 the
# round counter is ITSELF head-agnostic and accumulates every consecutive
# substantive fail, so a P2-only round is demoted to `pass` by the severity
# ratchet BEFORE aggregation once the round reaches 5+ (`shouldBlockFinding`)
# and never reaches this counting branch as a `fail` at all — this gate is
# now harmless defense-in-depth, not the mechanism preventing INV-127's false
# stall. Kept (rather than removed) because it is still correct and a future
# reader — or a review agent — should not "fix" it by deleting it; a
# regression pin (`tests/unit/test-review-convergence-rules.sh`) asserts its
# output is unchanged. `_aggregate_has_p0p1_fail` makes the narrower
# distinction available to the INV-127 cap gate below; the review-round-
# counter marker gate above/below intentionally keeps using the broader
# `_AGGREGATE_SUBSTANTIVE_FAIL` (it feeds "how many rounds have run", not
# "is the terminal floor failing").
_AGGREGATE_VERDICT_SEVERITY_PAIRS=()
for _i in "${!AGENT_NAMES[@]}"; do
  _AGGREGATE_VERDICT_SEVERITY_PAIRS+=("${AGENT_VERDICTS[$_i]}" "${AGENT_HIGHEST_SEVERITY[$_i]:-none}")
done
# Fixed P2/P3 policies extend the cap to their selected floor; adaptive keeps
# the legacy P0/P1 terminal-floor behavior described above.
_AGGREGATE_HAS_CAP_FAIL=$(_review_cap_has_blocking_fail "${_AGGREGATE_VERDICT_SEVERITY_PAIRS[@]}")

# [P1] #2 (#449 review): post the review-round-counter marker HERE — only
# once a genuine verdict has landed (AGGREGATE is a DECIDED pass/fail, per
# R1's own "how many times has the review fan-out actually run" definition),
# not on every wrapper invocation. `all-unavailable` (every agent crashed or
# posted nothing at all — no findings, no severity to score) does NOT count
# as a completed round and must not advance the counter; posting here instead
# of unconditionally at prompt-render time (the pre-fix location) stops a
# crash/malformed-output retry on the SAME head from silently inflating
# REVIEW_ROUND before any real review ever completed. Still leaves a marker
# on EVERY decided round (mirrors INV-122's own "must persist every round"
# fix) — a PASS round has no other FAIL-only comment path to embed it in, so
# it is posted as its own small comment exactly as before.
#
# [P1] #1 (#449 codex review round 4): a `fail` aggregate ALSO requires
# `_AGGREGATE_SUBSTANTIVE_FAIL == true` — an all-timeout-veto `fail` (no
# agent posted findings text, nothing for the severity ratchet to score) must
# not advance REVIEW_ROUND, or a run of transient timeouts on the same head
# could prematurely narrow the blocking floor before any real review round
# ever completed against it.
#
# [INV-129, issue #475 R3] A `pass` aggregate posts an explicit `round=0`
# reset marker instead of the (already-incremented) `$REVIEW_ROUND` — a
# SECOND, independent reset channel alongside the `passed` trailer cutoff
# (`_review_round_prior_marker` above): the trailer post uses `|| true` and
# can silently fail, and without this marker-side reset a LATER
# failed-substantive round would read the stale pre-reset marker back
# through the ordinary parse path and inherit a high round, prematurely
# widening the floor (the unsafe direction). `round=0` independently yields
# `next_count = 1` on the next read regardless of whether the trailer cutoff
# landed. A substantive fail posts the incremented round exactly as before.
#
# [INV-129 codex review round-1 [P3]] Every `failed-non-substantive` exit
# path in this wrapper ALSO posts its own `round=0` marker right after its
# own non-substantive verdict-trailer call, for the identical reason: that
# trailer is already a reset cutoff (channel 1), but the post can silently
# fail too, and a `failed-non-substantive` round is NOT itself decided as
# `$AGGREGATE == "pass"` here (it short-circuits out of one of several
# earlier gates), so this `if` never runs for it — each of those gates
# carries its own `round=0` post inline.
if [[ "$AGGREGATE" == "pass" ]]; then
  itp_post_comment "$ISSUE_NUMBER" "$(_review_round_marker "$ISSUE_NUMBER" "$PR_HEAD_SHA" 0)" 2>/dev/null || true
elif [[ "$AGGREGATE" == "fail" ]] && [[ "$_AGGREGATE_SUBSTANTIVE_FAIL" == "true" ]]; then
  itp_post_comment "$ISSUE_NUMBER" "$(_review_round_marker "$ISSUE_NUMBER" "$PR_HEAD_SHA" "$REVIEW_ROUND")" 2>/dev/null || true
fi

# INV-144 uses an independent durable reset channel. Every DECIDED aggregate
# resets the all-unavailable streak, including a FAIL and a decided round whose
# PR head could not be resolved (`head=unknown`). Verdict / Reviewed-HEAD posts
# are not reset evidence because they are best-effort or absent on relevant
# routes.
_review_unavailable_reset_if_decided "$AGGREGATE" "$ISSUE_NUMBER" "$PR_HEAD_SHA"

# [INV-70] Metrics: aggregated verdict. Best-effort, observe-only — emitted
# AFTER the decision is made, never gating it.
if declare -F metrics_emit >/dev/null 2>&1; then
  metrics_emit verdict side=review "verdict=${AGGREGATE}" "issue=${ISSUE_NUMBER:-}" "pr=${PR_NUMBER:-}" "run_id=${RUN_ID:-}" || true
fi

# A representative SESSION_ID for the Reviewed-HEAD trailer (INV-04) and the
# BOT_LOGIN-empty fallback predicate downstream. Use the first agent's id; in
# the N=1 case this IS the lone agent's session.
SESSION_ID="${AGENT_SESSION_IDS[0]}"

# [P1] #1 (#233 review round-5): did at least one DECIDING agent resolve from an
# ARTIFACT? Drives whether the wrapper posts its own aggregate verdict comment
# below. If the deciding surface came entirely from the comment channel, the
# agents already posted their own `Review PASSED`/`Review findings:` comment (the
# rendered surface, exactly as before this PR) — so the wrapper must NOT post a
# duplicate. If ANY deciding agent was artifact-sourced, its human surface may be
# missing (it may never have posted a comment, or was reaped before post-verdict.sh)
# so the wrapper renders the authoritative aggregate. A `timed-out`/`unavailable`
# agent is never artifact-sourced (artifact-malformed is its own source), so a
# deciding-artifact is exactly source==artifact with a pass/fail verdict.
_any_deciding_artifact=false
for _i in "${!AGENT_NAMES[@]}"; do
  if [[ "${AGENT_VERDICT_SOURCES[$_i]:-}" == "artifact" ]] \
     && { [[ "${AGENT_VERDICTS[$_i]:-}" == "pass" ]] || [[ "${AGENT_VERDICTS[$_i]:-}" == "fail" ]]; }; then
    _any_deciding_artifact=true
    break
  fi
done

# Identify deciding (verdict-producing OR timed-out-veto) vs dropped
# (unavailable) agents for the human-visible summary on partial unavailability.
# A `timed-out` agent (INV-48) is DECIDING — it cast a veto — so it lands in
# _deciding_agents, NOT _dropped_agents, and is also tracked separately for the
# loud veto breadcrumb below.
_dropped_agents=""
_deciding_agents=""
_timed_out_agents=""
# INV-73 (#252 5th-round [P1] #1): set true when a dropped agent's reason is an
# rc-0 NON-substantive infra drop (codex `malformed-output`) that the all-unavailable
# AGENT_EXIT scan would otherwise miss (it keys on launch rc, and a malformed
# prompt-echo exits rc 0). Routes the all-unavailable terminal path to
# `failed-non-substantive` instead of the rc-0 `failed-substantive` legacy branch.
# INV-78 (#233): a MALFORMED verdict ARTIFACT is the same shape of rc-0
# non-substantive infra drop — the agent exited cleanly but its machine output is
# unparseable (Clause V1). OR-in any `artifact-malformed` source recorded by the
# artifact-first resolution loop above so an all-malformed-artifact fleet routes
# to `failed-non-substantive` too (re-dispatchable), not the rc-0
# `failed-substantive` blocking branch. Initialized HERE (after the artifact loop)
# so the source array is fully populated.
_any_nonsubstantive_drop=false
for _i in "${!AGENT_NAMES[@]}"; do
  if [[ "${AGENT_VERDICT_SOURCES[$_i]:-}" == "artifact-malformed" ]]; then
    _any_nonsubstantive_drop=true
    break
  fi
done
# INV-58 (#205) / INV-59 (#209) / INV-61 (#215): per-dropped-agent reason
# breadcrumbs (e.g. "agy: quota-exhausted (Antigravity 429: …; resets in
# 33h48m45s)", "codex: stream-error (upstream 5xx; exhausted 5/5 SSE reconnects,
# turn.failed)", or "kiro: auth-failed (browser/device-flow login required …)").
# Built for `agy` members whose own --log-file shows a 429/auth signal (INV-58),
# `codex` members whose JSONL log shows a turn.failed stream error (INV-59), and
# `kiro` members whose generic per-agent log shows a browser/device-flow login
# failure (INV-61); other agents and signal-free drops add nothing here, keeping
# the bare `unavailable` wording. Surfaced in the WARN log line + the dropped-agent
# comment so an operator reading only the wrapper log can tell WHY the agent was
# dropped — without digging into the CLI's separate per-agent log.
_dropped_reasons=""
for _i in "${!AGENT_NAMES[@]}"; do
  case "${AGENT_VERDICTS[$_i]}" in
    unavailable)
      _dropped_agents+="${AGENT_NAMES[$_i]} "
      # INV-69 (#247): CLI-AGNOSTIC post-failed check, evaluated FIRST. If this
      # dropped agent left a post-failed breadcrumb (its verdict post failed at `gh`
      # time, INV-56 helper exited 1), that is the most specific reason — surface it
      # and SKIP the per-CLI scrapers (no double-attribution). _classify_postfail_drop_reason
      # ALWAYS `return 0` (lib-review-postfail.sh) and is fail-safe on a missing /
      # unreadable breadcrumb (empty token) — load-bearing under `set -e`: a non-zero
      # `$(…)` in this append would abort the wrapper mid-loop and strand the issue
      # in `reviewing`. With no breadcrumb the token is empty → fall through to the
      # per-CLI agy/codex/kiro branches unchanged.
      _postfail_reason_token=$(_classify_postfail_drop_reason "${AGENT_SESSION_IDS[$_i]:-}")
      if [[ -n "$_postfail_reason_token" ]]; then
        _dropped_reasons+="${AGENT_NAMES[$_i]}: $(_postfail_drop_reason_phrase "$_postfail_reason_token"); "
      # Scrape the agy log for a quota/auth signal when this dropped agent is agy.
      # Both helpers ALWAYS `return 0` (lib-review-agy.sh) — load-bearing here: an
      # append-assignment whose embedded `$(…)` returns non-zero aborts under
      # `set -e`, so a non-zero phrase helper would crash the wrapper mid-loop and
      # strand the issue in `reviewing`. Keep them rc-0-always.
      elif [[ "${AGENT_NAMES[$_i]}" == "agy" ]]; then
        _agy_reason_token=$(_classify_agy_drop_reason "${AGENT_AGY_LOGS[$_i]:-}")
        if [[ -n "$_agy_reason_token" ]]; then
          _dropped_reasons+="${AGENT_NAMES[$_i]}: $(_agy_drop_reason_phrase "$_agy_reason_token"); "
        fi
      # INV-62 (#218, re-scoped from INV-59 #209): codex-shaped drop reason. A codex
      # `codex review` member whose model stream died with an upstream 5xx (the CLI
      # exhausts its reconnect ladder and exits non-zero with no verdict) is dropped
      # `unavailable` here too — scrape its `codex review` STDOUT CAPTURE (not a JSONL
      # log; codex review emits human-readable text) for the `stream disconnected` /
      # `Reconnecting...` signal so the dropped-agent line names a SPECIFIC reason
      # rather than a bare opaque `unavailable`. Both helpers ALWAYS `return 0`
      # (lib-review-codex.sh) — same load-bearing rc-0-always contract as the agy
      # branch: a non-zero `$(…)` in this append would abort under `set -e` and
      # strand the issue in `reviewing`. A clean review / signal-free capture yields
      # an empty token → the bare `unavailable` wording is unchanged (no over-claim).
      #
      # #223 + PR #225 finding: pass the agent's LAUNCH RC as the 2nd arg so the
      # `config-error` bucket is gated on the clap parse-error exit code (rc 2). A
      # transient rc-1 drop whose capture merely QUOTES the clap usage string (codex
      # echoed a reviewed-diff hunk) must NOT be mislabeled config-error — at a non-2
      # rc the classifier falls through to the stream-error scan, so the real
      # transient cause is named instead. The `:-1` default matches the sibling
      # AGENT_LAUNCH_RC reads + the fan-out loop's "missing sidecar → 1" convention
      # (the entry is always populated before this loop, so the default is a belt-and-
      # suspenders fallback): an unknown rc reads as a launch failure (non-2 → falls
      # through to stream-error), NOT the classifier's omitted-rc config-error path.
      elif [[ "${AGENT_NAMES[$_i]}" == "codex" ]]; then
        _codex_launch_rc="${AGENT_LAUNCH_RC[${AGENT_SESSION_IDS[$_i]}]:-1}"
        _codex_reason_token=$(_classify_codex_drop_reason "${AGENT_CODEX_LOGS[$_i]:-}" "$_codex_launch_rc")
        if [[ -n "$_codex_reason_token" ]]; then
          _dropped_reasons+="${AGENT_NAMES[$_i]}: $(_codex_drop_reason_phrase "$_codex_reason_token"); "
        fi
        # INV-73 (#252 5th-round [P1] #1; broadened #254 6th-round [P1]): an rc-0 codex
        # infra drop (a prompt-echo / startup-trace, no verdict) is NON-substantive, NOT
        # a code finding. But because it exits rc 0, the all-unavailable terminal path
        # (which keys `AGENT_EXIT` on launch rc) would route a single-agent-codex fleet
        # through the rc-0 `failed-substantive` legacy branch — turning the dropped infra
        # output back into a blocking request-changes FAIL. Flag it here so the
        # all-unavailable branch routes it `failed-non-substantive` (re-dispatchable), the
        # same terminal class as a non-zero stream-error drop.
        #
        # 6th-round [P1] (#254, session 5732e287): the original check was the EXACT string
        # `malformed-output`, but `_classify_codex_drop_reason` scans for stream-error
        # BEFORE the malformed check, so a malformed rc-0 prompt-echo whose echoed
        # issue/comment text contains `Reconnecting... N/M` / `stream disconnected`
        # tokenizes `stream-error:*` and the exact-match check MISSED it → re-routed to
        # `failed-substantive` again. The fix keys on ANY non-empty token at launch rc 0:
        # the classifier emits a token ONLY for a genuine codex infra drop (config-error /
        # stream-error / malformed-output); a substantive "ran clean but no verdict" drop
        # yields an EMPTY token, so a non-empty token at rc 0 is unambiguously a
        # non-substantive infra drop. (A non-zero launch rc is already handled by the rc
        # scan in the all-unavailable branch, so this only needs to cover rc 0.)
        [[ "$_codex_launch_rc" == "0" && -n "$_codex_reason_token" ]] && _any_nonsubstantive_drop=true
      # INV-61 (#215): kiro-shaped drop reason. A kiro member whose stored
      # OAuth/login token expired tries to open a browser for device-flow re-auth
      # — impossible in the headless SSM-spawned shell — and exits at launch with
      # no verdict, dropped `unavailable` here too. Scrape its generic per-agent
      # log for the browser/login signal so the dropped-agent line names a SPECIFIC
      # reason (the `kiro-cli login --use-device-flow` remedy) rather than a bare
      # opaque `unavailable`. Both helpers ALWAYS `return 0` (lib-review-kiro.sh) —
      # same load-bearing rc-0-always contract as the agy/codex branches: a
      # non-zero `$(…)` in this append would abort under `set -e` and strand the
      # issue in `reviewing`. A signal-free / clean no-verdict kiro turn yields an
      # empty token → the bare `unavailable` wording is unchanged (no over-claim).
      elif [[ "${AGENT_NAMES[$_i]}" == "kiro" ]]; then
        _kiro_reason_token=$(_classify_kiro_drop_reason "${AGENT_KIRO_LOGS[$_i]:-}")
        if [[ -n "$_kiro_reason_token" ]]; then
          _dropped_reasons+="${AGENT_NAMES[$_i]}: $(_kiro_drop_reason_phrase "$_kiro_reason_token"); "
        fi
      fi
      ;;
    timed-out)
      _deciding_agents+="${AGENT_NAMES[$_i]}(timed-out) "
      _timed_out_agents+="${AGENT_NAMES[$_i]} "
      ;;
    *)
      _deciding_agents+="${AGENT_NAMES[$_i]}(${AGENT_VERDICTS[$_i]}) "
      ;;
  esac
done

# [INV-141] Strict usage commit is independent of INV-70 metrics emission and
# runs for every started member. Pass/fail members parse the same generic log
# as metrics_parse_tokens; dropped/timed-out members commit member-dropped.
if [[ "$TURN_REVIEW_MODE" != "hard" ]] && token_budget_enabled; then
  for _mi in "${!AGENT_NAMES[@]}"; do
    _mstate="${AGENT_VERDICTS[$_mi]}"
    _munknown=""
    if [[ "$_mstate" == "unavailable" || "$_mstate" == "timed-out" ]]; then
      _munknown="member-dropped"
    fi
    # shellcheck disable=SC2034 # consumed later through a nameref array name
    AGENT_ACCOUNTING_RESULTS[$_mi]="$(token_accounting_commit \
      "$ISSUE_NUMBER" "${AGENT_ACCOUNTING_IDS[$_mi]:-}" \
      "${AGENT_GENERIC_LOGS[$_mi]:-}" 0 "$_munknown")"
  done
fi

# [INV-70] Metrics: per-fan-out-member events. Best-effort, observe-only — a
# separate loop so it cannot perturb the load-bearing set -e append logic above.
# For EVERY member emit a `review_agent_run` (state = pass|fail|unavailable|
# timed-out) — this is the PER-CLI denominator the quota-rate report needs.
# `wrapper_end side=review` carries only the wrapper's default AGENT_CMD, so in a
# multi-agent fan-out (AGENT_REVIEW_AGENTS="codex claude") it under-counts the
# non-default CLIs and inflates/voids their quota rate (#228 review finding 3).
# For dropped/timed-out members ALSO emit an `agent_drop` with the failure-class
# reason (re-derived via the same rc-0-always classifiers).
if declare -F metrics_emit >/dev/null 2>&1; then
  for _mi in "${!AGENT_NAMES[@]}"; do
    _mstate="${AGENT_VERDICTS[$_mi]}"
    metrics_emit review_agent_run side=review "agent_name=${AGENT_NAMES[$_mi]}" \
      "state=${_mstate}" "issue=${ISSUE_NUMBER:-}" "pr=${PR_NUMBER:-}" "run_id=${RUN_ID:-}" || true

    # [INV-81] Persist THIS member's raw per-agent log(s) into the DURABLE run dir
    # (agent-logs/<agent>.log) so the footer-linked run dir still holds the raw
    # evidence — dropped agents, codex fallback verdicts, stream/auth failures —
    # after a /tmp wipe or reboot (#235 review [P1]). Runs for EVERY member (before
    # the unavailable/timed-out `continue` below) so pass/fail logs are kept too.
    #
    # ALWAYS persist the CONTROLLER log `_agent_log` as `<agent>.log` — this is the
    # deterministic /tmp path EVERY CLI's invocation tee's into (PR-worktree setup,
    # stream/auth failures, the wrapper's own per-agent diagnostics). For codex,
    # AGENT_GENERIC_LOGS aliases the CLEAN stdout capture (token-parse convenience),
    # NOT the controller log — so persisting the generic log would store stdout
    # twice and LOSE the controller evidence for a codex that fails before emitting
    # stdout (#235 review [P1] r16). Read the captured controller-log path
    # here, and persist codex CLEAN stdout separately as `<agent>-stdout.log`.
    if declare -F run_artifacts_persist_log >/dev/null 2>&1; then
      _m_controller_log="${AGENT_CONTROLLER_LOGS[$_mi]:-}"
      run_artifacts_persist_log "${RUN_DIR:-}" "${AGENT_NAMES[$_mi]}" "$_m_controller_log" || true
      [[ "${AGENT_NAMES[$_mi]}" == "codex" ]] \
        && run_artifacts_persist_log "${RUN_DIR:-}" "${AGENT_NAMES[$_mi]}-stdout" "${AGENT_CODEX_LOGS[$_mi]:-}" || true
    fi

    # [INV-70] (#228 round-8): review-side token usage. Parse THIS member's
    # generic per-agent log (claude `--output-format json` usage / codex `tokens
    # used` line) and emit token_usage side=review keyed by issue/pr/agent_name —
    # cost-per-merged-PR was previously dev-side only, undercounting fleet cost.
    # Only for members that actually ran (a dropped/timed-out member produced no
    # usable token output). Best-effort: parse failure → no emit.
    if [[ "$_mstate" == "pass" || "$_mstate" == "fail" ]]; then
      _mtok="$(metrics_parse_tokens "${AGENT_GENERIC_LOGS[$_mi]:-}" 2>/dev/null)" || _mtok=""
      if [[ -n "$_mtok" ]]; then
        # shellcheck disable=SC2086  # intentional word-split of the k=v fields
        metrics_emit token_usage side=review "agent=${AGENT_NAMES[$_mi]}" \
          "issue=${ISSUE_NUMBER:-}" "pr=${PR_NUMBER:-}" "run_id=${RUN_ID:-}" $_mtok || true
      fi
    fi

    [[ "$_mstate" == "unavailable" || "$_mstate" == "timed-out" ]] || continue
    _mtoken=""
    if [[ "$_mstate" == "unavailable" ]]; then
      case "${AGENT_NAMES[$_mi]}" in
        agy)   _mtoken=$(_classify_agy_drop_reason "${AGENT_AGY_LOGS[$_mi]:-}" 2>/dev/null) || _mtoken="" ;;
        codex) _mtoken=$(_classify_codex_drop_reason "${AGENT_CODEX_LOGS[$_mi]:-}" "${AGENT_LAUNCH_RC[${AGENT_SESSION_IDS[$_mi]}]:-1}" 2>/dev/null) || _mtoken="" ;;
        kiro)  _mtoken=$(_classify_kiro_drop_reason "${AGENT_KIRO_LOGS[$_mi]:-}" 2>/dev/null) || _mtoken="" ;;
      esac
    fi
    _mreason=$(metrics_map_drop_reason "$_mstate" "$_mtoken")
    metrics_emit agent_drop side=review "agent_name=${AGENT_NAMES[$_mi]}" \
      "reason=${_mreason}" "issue=${ISSUE_NUMBER:-}" "pr=${PR_NUMBER:-}" "run_id=${RUN_ID:-}" || true
    # [INV-81] Also record the drop in the run dir's drops.jsonl so `status.sh`
    # can answer "last drop reasons" from durable per-run state (not just the
    # project-wide metrics log). Best-effort, observe-only.
    if declare -F run_artifacts_record_drop >/dev/null 2>&1; then
      run_artifacts_record_drop "${RUN_DIR:-}" "${AGENT_NAMES[$_mi]}" "${_mreason}" || true
    fi
  done
fi

# _timeout_veto_finding — the INV-48 timeout-veto `Review findings:` body. SINGLE
# SOURCE OF TRUTH for both the standalone post (when no deciding artifact) and the
# folded aggregate body (#233 review round-6) — the two were verbatim-duplicated,
# which is a desync hazard precisely because they are mutually exclusive at runtime
# (no test ever sees both), so a wording tweak to one would silently diverge.
# Reads `_timed_out_agents` + `AGENT_TIMEOUT` from the enclosing scope.
_timeout_veto_finding() {
  printf '%s' "Review findings:

Findings->Decision Gate: 1 blocking finding(s) -- FAIL.

1. **[BLOCKING] Review agent timed out** — agent(s) \`${_timed_out_agents%% }\` were killed by the review wall-clock cap (\`${AGENT_TIMEOUT}\`, INV-48) before posting a verdict (CLI exit 124/137). A timed-out reviewer VETOES the merge rather than being dropped from the vote. Raise \`AGENT_REVIEW_TIMEOUT\` if reviews legitimately need longer, or investigate why the agent hung (e.g. a >1h CI queue the agent watched). The PR was NOT approved."
}

# Loud timeout-veto breadcrumb (INV-48): a review agent reaped by its wall-clock
# cap (rc 124/137) with no verdict VETOES the merge. Post ONE human-visible
# finding so the FAIL is attributable to the timeout (not a silent drop) — this
# also guarantees LATEST_COMMENT is non-empty below even when EVERY deciding
# agent was a timeout (no posted bodies), so the run routes as a substantive
# FAIL with an explanatory comment rather than the empty-comment crash branch.
#
# #233 review round-6: SKIP this standalone post when the wrapper-owned aggregate
# comment will fire (`_any_deciding_artifact` true) — that aggregate now FOLDS the
# timeout finding into its body (see LATEST_COMMENT synthesis below), so it is the
# single newest authoritative comment and a standalone here would just duplicate
# it. When NO deciding agent was artifact-sourced (the aggregate is skipped), this
# standalone IS the timeout surface, so it still fires.
#
# [P1] #2 (#449 review round 5) ALSO skips when `_any_severity_demotion` is
# true — that condition now ALSO makes the aggregate comment below fire (see
# its gate), and that aggregate folds in the SAME `_timeout_veto_finding` via
# LATEST_COMMENT unconditionally whenever `_timed_out_agents` is set. Without
# this, a round with both a severity demotion AND a timeout veto would post
# the timeout finding TWICE: once here standalone, once folded into the
# aggregate.
if [[ -n "$_timed_out_agents" ]]; then
  log "INV-48: review agent(s) timed out (rc 124/137, no verdict) — VETO (deciding FAIL): ${_timed_out_agents%% }"
fi
if [[ -n "$_timed_out_agents" ]] \
   && [[ "$_any_deciding_artifact" != "true" ]] && [[ "$_any_severity_demotion" != "true" ]]; then
  itp_post_comment "$ISSUE_NUMBER" \
    "$(_timeout_veto_finding)$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null || true
fi

# LATEST_COMMENT drives (a) the Reviewed-HEAD trailer gate (post only when a
# verdict exists) and (b) the FAIL-vs-crash branch below. Synthesize it from
# the deciding agents' bodies so multi-agent FAIL findings flow to dev. For
# all-unavailable, LATEST_COMMENT stays empty.
LATEST_COMMENT=""
for _i in "${!AGENT_NAMES[@]}"; do
  if [[ -n "${AGENT_VERDICT_BODIES[$_i]}" ]]; then
    LATEST_COMMENT+="${AGENT_VERDICT_BODIES[$_i]}"$'\n\n'
  fi
done
# INV-48: a timed-out agent posts no body, but its veto is a deciding FAIL. FOLD
# the timeout-veto finding INTO LATEST_COMMENT whenever any agent timed out —
# ALWAYS, not only when LATEST_COMMENT is empty (#233 review round-6, [P1]). The
# aggregate verdict comment below renders LATEST_COMMENT; in a MIXED fleet (one
# agent resolved a PASS artifact, another timed out → aggregate FAIL via the veto)
# the prior "append only when empty" left LATEST_COMMENT holding ONLY the PASS body,
# so the newest wrapper-rendered comment showed a PASS body and OMITTED the blocking
# timeout reason. Folding it in unconditionally guarantees the newest aggregate
# `Review findings:` comment always states why the run failed. Use the SAME full
# blocking-finding wording the standalone INV-48 comment uses (kept in sync).
if [[ -n "$_timed_out_agents" ]]; then
  LATEST_COMMENT+="$(_timeout_veto_finding)"$'\n\n'
fi

# [P1] #1 (#233 review round-5): post EXACTLY ONE wrapper-owned AGGREGATE verdict
# comment, rendered from `AGGREGATE` + the deciding bodies (LATEST_COMMENT),
# independent of per-agent breadcrumbs. This replaces the old per-agent
# breadcrumb-gated re-post (which missed reaped-before-post agents and could emit
# contradictory per-agent PASS+FAIL comments).
#
# Gate (avoids double-posting on the legacy comment-channel path):
#   - fires when at least one DECIDING agent was ARTIFACT-sourced
#     (`_any_deciding_artifact`) — an artifact-sourced surface may have NO
#     landed comment, so the wrapper must render the authoritative aggregate.
#   - [P1] #2 (#449 review round 5) ALSO fires when the severity ratchet
#     DEMOTED any agent's verdict this round (`_any_severity_demotion`),
#     REGARDLESS of `_any_deciding_artifact`. On a pure comment-channel
#     round, each agent already posted its own `Review findings:`/`[BLOCKING]`
#     comment BEFORE the ratchet ran — that comment is now STALE (the
#     in-memory AGENT_VERDICT_BODIES[i] was re-rendered as a non-blocking
#     note, but nothing else re-posts it), so skipping here (the pre-fix
#     behavior) left the original blocking comment as the only visible
#     verdict. This is not a duplicate-post risk: the ratchet unconditionally
#     changed at least one agent's rendered body, so this comment is NEW
#     content the agent never posted itself.
#   - only for a decided aggregate (pass/fail). `all-unavailable` has no rendered
#     surface (its branch handles its own messaging + empties LATEST_COMMENT).
#   - only when LATEST_COMMENT is non-empty (something to render).
# Posted via post-verdict.sh (INV-56 sole-poster); it prepends the canonical
# `Review PASSED`/`Review findings:` first line keyed on the pass/fail arg — and
# LATEST_COMMENT already starts with that line (the rendered artifact body), so
# it is NOT double-prefixed. SESSION_ID (=AGENT_SESSION_IDS[0]) + AGENT_NAMES[0]
# are the representative identity for the aggregate trailer. The dispatcher's
# INV-35 `<!-- review-verdict: … -->` trailer is still emitted separately in the
# PASS/FAIL branches below — unchanged. Best-effort: a non-zero post is logged,
# never fatal (the aggregate verdict already drives the label transition).
if [[ ( "$_any_deciding_artifact" == "true" || "$_any_severity_demotion" == "true" ) && -n "$LATEST_COMMENT" ]] \
   && { [[ "$AGGREGATE" == "pass" ]] || [[ "$AGGREGATE" == "fail" ]]; }; then
  log "INV-78: posting ONE wrapper-owned aggregate verdict comment (verdict=${AGGREGATE}; artifact-sourced=${_any_deciding_artifact}, severity-demoted=${_any_severity_demotion}) so the comment-format consumers have an authoritative rendered surface."
  _agg_body_file=$(mktemp "/tmp/aggregate-verdict-${ISSUE_NUMBER}-XXXXXX.md" 2>/dev/null) || _agg_body_file=""
  if [[ -n "$_agg_body_file" ]]; then
    printf '%s' "$LATEST_COMMENT" > "$_agg_body_file" 2>/dev/null || true
    # [INV-81] AC1: a wrapper-owned verdict comment must carry the run footer so
    # the operator can navigate from the PASS/FAIL comment to the durable run dir.
    _append_run_footer_to_file "$_agg_body_file"
    _agg_model=$(_resolve_review_agent_model "${AGENT_NAMES[0]}" 2>/dev/null || true)
    _agg_model="${_agg_model:-sonnet}"
    if bash "${SCRIPT_DIR}/post-verdict.sh" "$ISSUE_NUMBER" "$AGGREGATE" "$_agg_body_file" \
         "${AGENT_NAMES[0]}" "$SESSION_ID" "$_agg_model" >/dev/null 2>&1; then
      log "INV-78: wrapper-owned aggregate verdict comment posted (verdict=${AGGREGATE}, agent=${AGENT_NAMES[0]}, session=${SESSION_ID})."
    else
      log "WARNING: INV-78 aggregate verdict-comment post failed (post-verdict.sh non-zero); the aggregate verdict still drives the label transition + the INV-35 trailer, but no wrapper-rendered comment landed."
    fi
    rm -f "$_agg_body_file" 2>/dev/null || true
  else
    log "WARNING: INV-78 mktemp failed for the aggregate verdict comment; skipping the wrapper post (the aggregate verdict still counts)."
  fi
fi

# [INV-141] Verdict publication precedes budget routing: a token violation
# bounds future spend but never rewrites a member verdict. The first hard
# member violation writes its invocation-keyed terminal intent; this explicit
# cleanup call is required because normal review exits bypass crash teardown.
_token_review_member_gate_rc=0
_token_review_evaluate_members_once || _token_review_member_gate_rc=$?
if [[ "$_token_review_member_gate_rc" -eq 10 ]]; then
  if ! terminal_intent_cleanup_transition "$ISSUE_NUMBER" "reviewing" "reviewing" "pending-dev"; then
    log "ERROR: token-budget member terminal transition failed for issue #${ISSUE_NUMBER}; leaving the live intent for dispatcher recovery."
    RESULT_PARSED=true
    exit 1
  fi
  RESULT_PARSED=true
  exit 0
elif [[ "$_token_review_member_gate_rc" -eq 21 ]]; then
  log "ERROR: token-budget member violation could not persist its terminal intent; refusing approval and leaving reviewing unchanged."
  RESULT_PARSED=true
  exit 1
elif [[ "$_token_review_member_gate_rc" -ne 0 ]]; then
  log "ERROR: token-budget member evaluation failed (rc=${_token_review_member_gate_rc}); refusing approval and leaving reviewing unchanged."
  RESULT_PARSED=true
  exit 1
fi

# A later member's hard accounting-start failure may occur after earlier
# members were already launched. Evaluate those members above before recording
# this retryable refusal; a real member violation must win and route terminal.
if [[ "$TOKEN_REVIEW_LAUNCH_REFUSED" == "true" ]]; then
  log "Token-budget accounting start failed in hard mode; leaving review ownership unchanged for a review retry."
  emit_verdict_trailer "$ISSUE_NUMBER" "$REPO" "failed-non-substantive" \
    "token-budget-launch-refused" 2>/dev/null \
    || log "WARNING: token-budget launch-refusal trailer failed for issue #${ISSUE_NUMBER}"
  # [INV-129 [P3]] round=0 second reset channel (see the aggregate PASS branch).
  itp_post_comment "$ISSUE_NUMBER" "$(_review_round_marker "$ISSUE_NUMBER" "${PR_HEAD_SHA:-}" 0)" 2>/dev/null || true
  RESULT_PARSED=true
  exit 1
fi

# [P1] #2 follow-up (#233 review round-5): clean up each agent's per-run artifact
# dir (`runs/<run-id>/` holding `verdict-<agent>.json` + the `.landed` snapshot)
# now that every artifact has been classified, the body rendered, and the
# aggregate comment posted — nothing reads these files past this point (the
# aggregate post used the in-memory LATEST_COMMENT). Without this the per-run dirs
# accumulate one set per review run. Best-effort: any `rm` failure is swallowed and
# never affects the verdict. The dir is the dirname of the artifact path; each
# agent has its OWN run-id subdir (keyed on its session UUID), so remove each.
for _i in "${!AGENT_ARTIFACT_PATHS[@]}"; do
  _art_run_dir=$(dirname "${AGENT_ARTIFACT_PATHS[$_i]:-/nonexistent}" 2>/dev/null || true)
  # Only remove a `runs/<run-id>` leaf — never a parent — by requiring the dir
  # name to sit under a `.../runs/` path (defensive: never rm a misresolved root).
  if [[ -n "$_art_run_dir" && "$_art_run_dir" == */runs/* && -d "$_art_run_dir" ]]; then
    rm -rf "$_art_run_dir" 2>/dev/null || true
  fi
done

# [INV-100] (#355): clean up each agent's per-lane verdict-body scratch dir
# (`/tmp/review-${PROJECT_ID}-${agent}-${ISSUE_NUMBER}-XXXXXX`) — every agent's
# verdict has already been resolved (artifact or comment) by this point, so
# nothing reads the rendered body file past this point. Best-effort; only
# removes a dir matching the mktemp naming convention (defensive: never rm a
# misresolved root, e.g. the bare "/tmp" fallback used when mktemp itself fails).
for _i in "${!AGENT_VERDICT_LANE_DIRS[@]}"; do
  _lane_dir="${AGENT_VERDICT_LANE_DIRS[$_i]:-}"
  if [[ -n "$_lane_dir" && "$_lane_dir" == /tmp/review-*-*-*-?????? && -d "$_lane_dir" ]]; then
    rm -rf "$_lane_dir" 2>/dev/null || true
  fi
done

# [INV-100] (#355 review finding): the E2E command-mode AC-coverage sidecar is
# now RUN_ID-keyed (D4) rather than truncated-in-place per PR, so a fresh file
# is minted every wrapper run with nothing removing the PREVIOUS run's file —
# an unbounded /tmp accumulation the pre-#355 PR-number-only path never had
# (it truncated-in-place, self-bounding at one file per PR). Every review
# agent's prompt has already read it (via _revalidate_ac_coverage_file, called
# from build_review_prompt before the fan-out `wait` above), so it is safe to
# remove now. Best-effort; a no-op when E2E_MODE != command (var unset/empty).
if [[ -n "${E2E_AC_COVERAGE_FILE:-}" ]]; then
  rm -f "$E2E_AC_COVERAGE_FILE" 2>/dev/null || true
fi

case "$AGGREGATE" in
  pass)
    PASSED_VERDICT=true
    AGENT_EXIT=0
    ;;
  fail)
    PASSED_VERDICT=false
    AGENT_EXIT=0  # the agent(s) ran and produced a verdict — not a crash
    ;;
  all-unavailable)
    # No deciding agent. Preserve the legacy single-agent FAIL classification
    # for sub-threshold rounds. INV-144 may instead stall and exit below.
    # The legacy wrapper distinguished two no-verdict cases by AGENT_EXIT:
    #   - any agent's CLI actually crashed (rc != 0) → AGENT_EXIT=1 → the
    #     crash-fallback comment + `failed-non-substantive other` trailer
    #     (genuine transport/mid-stream crash).
    #   - every agent exited cleanly (rc == 0) but posted no verdict comment
    #     → AGENT_EXIT=0 → no crash comment, `failed-substantive` trailer
    #     (the agent ran fine but didn't reach a verdict — a code-side miss,
    #     matching legacy single-agent semantics exactly).
    PASSED_VERDICT=false
    LATEST_COMMENT=""
    AGENT_EXIT=0
    for _i in "${!AGENT_NAMES[@]}"; do
      if [[ "${AGENT_LAUNCH_RC[${AGENT_SESSION_IDS[$_i]}]:-1}" -ne 0 ]]; then
        AGENT_EXIT=1
        break
      fi
    done
    # INV-73 (#252 5th-round [P1] #1; broadened #254 6th-round [P1]): an rc-0 codex
    # infra drop (a prompt-echo / startup-trace, not a code finding) is NON-substantive
    # but exits rc 0, so the rc scan above leaves AGENT_EXIT=0 → the rc-0
    # `failed-substantive` legacy branch would turn the dropped infra output back into a
    # blocking request-changes FAIL (the exact loop the single-agent codex fleet hit).
    # Raise AGENT_EXIT=1 so it routes `failed-non-substantive` (re-dispatchable) — the
    # same terminal class as a non-zero stream-error drop. `_any_nonsubstantive_drop`
    # was set in the drop-classification loop above when a dropped codex agent had ANY
    # non-empty infra-drop reason token at launch rc 0 (malformed-output OR a
    # stream-error:* the classifier matched first from echoed text — the classifier
    # only emits a token for a genuine infra drop; a substantive no-verdict drop is
    # EMPTY). A non-zero-rc drop is already caught by the rc scan just above.
    [[ "$_any_nonsubstantive_drop" == true ]] && AGENT_EXIT=1
    log "All ${#REVIEW_AGENTS_LIST[@]} review agent(s) unavailable — evaluating INV-144 before the sub-threshold single-agent FAIL fallback (AGENT_EXIT=${AGENT_EXIT})."
    # INV-58 (#205): surface any agy quota/auth drop reason even on the
    # all-unavailable path, so a single-agy fleet that hit the quota wall is
    # diagnosable from the wrapper log alone (not just agy's separate --log-file).
    [[ -n "$_dropped_reasons" ]] && log "Drop reason(s): ${_dropped_reasons%; }"
    # INV-144: every all-unavailable aggregate advances its own head-agnostic
    # streak, including smoke-driven capacity failures. A trip handles the run
    # completely and exits before the ordinary failed/inconclusive route can
    # flip the issue to pending-dev. Sibling stalls are respected the same way.
    _review_unavailable_terminal_route \
      "$ISSUE_NUMBER" "$PR_HEAD_SHA" "$PR_NUMBER" \
      "$_dropped_reasons" "$_smoke_reasons"
    if [[ "$REVIEW_UNAVAILABLE_BREAKER_ACTION" != "continue" ]]; then
      exit 0
    fi
    ;;
esac

# Partial unavailability (some but not all dropped): post ONE human-visible
# summary comment listing dropped vs deciding agents and log a WARN. The
# decision was made on the deciding agents under the unanimous-PASS rule.
if [[ -n "$_dropped_agents" && "$AGGREGATE" != "all-unavailable" ]]; then
  # INV-58 (#205): append any agy quota/auth drop reason to the WARN line and the
  # posted comment so an opaque `unavailable` is no longer the only signal. A
  # signal-free drop leaves `_dropped_reasons` empty → the wording is unchanged.
  _reason_suffix=""
  [[ -n "$_dropped_reasons" ]] && _reason_suffix=" — reason(s): ${_dropped_reasons%; }"
  log "WARNING: review agent(s) dropped (unavailable): ${_dropped_agents%% }; decided on: ${_deciding_agents%% }${_reason_suffix}"
  _comment_reason=""
  [[ -n "$_dropped_reasons" ]] && _comment_reason=" Drop reason(s): ${_dropped_reasons%; }."
  itp_post_comment "$ISSUE_NUMBER" \
    "Multi-agent review: dropped (unavailable) agent(s): \`${_dropped_agents%% }\`. Decision made on: \`${_deciding_agents%% }\`. (INV-40: unavailable = CLI launch failure or no verdict within the poll window.)${_comment_reason}$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null || true
fi

# Post a "Reviewed HEAD" trailer comment so the dispatcher can detect whether
# new commits have landed since the last review. The dispatcher uses this to
# decide between routing a dead-with-PR transition to pending-review (new code
# to review) vs. pending-dev (no new code, retry dev).
# Only emitted when the agent produced a verdict comment — a missing verdict
# already routes to pending-dev via the FAILED branch below.
if [[ -n "$LATEST_COMMENT" && -n "$PR_HEAD_SHA" ]]; then
  # Capture stderr so token/permission/rate-limit failures are diagnosable.
  # If this post fails persistently the dispatcher cannot detect SHA-match,
  # so the WARNING is the only operator-visible breadcrumb (see SKILL.md
  # Step 5 empty-trailer fallthrough).
  # Trailer carries `agent` / `model` for forensic attribution in
  # multi-CLI deployments where AGENT_CMD is rotated between rounds
  # (#128). The dispatcher's last_reviewed_head parser anchors only on the
  # leading `Reviewed HEAD: \`<sha>\`` (INV-04), so the trailing
  # parenthesised metadata is purely human-attribution.
  #
  # INV-58 (#205): render the REPRESENTATIVE (first) fan-out agent's RESOLVED
  # model + CLI name, not the shared ${AGENT_REVIEW_MODEL} / ${AGENT_CMD}. For a
  # per-agent-overridden fleet (e.g. AGENT_REVIEW_MODEL_AGY) the shared default
  # misattributed the model in the forensic trailer. SESSION_ID is already the
  # first agent's session, so the trailer's session/agent/model now describe ONE
  # agent consistently.
  #
  # issue #220: use the HONESTY-aware label resolver (`_resolve_review_agent_model_label`)
  # so that when the representative agent is `agy` and its resolved id is dropped
  # by INV-50 (agy runs its settings.json default instead), the trailer renders
  # the agy default rather than the dropped id — it never asserts a model agy
  # never ran. The helper already applies the `:-sonnet` launch default and is
  # never empty; the `:-${AGENT_REVIEW_MODEL:-sonnet}` below stays as a defensive
  # belt-and-suspenders fallback.
  _REVIEW_HEAD_AGENT="${AGENT_NAMES[0]:-${AGENT_CMD:-claude}}"
  _REVIEW_HEAD_MODEL="$(_resolve_review_agent_model_label "$_REVIEW_HEAD_AGENT")"
  _REVIEW_HEAD_MODEL="${_REVIEW_HEAD_MODEL:-${AGENT_REVIEW_MODEL:-sonnet}}"
  _trailer_err=$(itp_post_comment "$ISSUE_NUMBER" \
    "Reviewed HEAD: \`${PR_HEAD_SHA}\` (issue #${ISSUE_NUMBER}, session \`${SESSION_ID}\`, agent \`${_REVIEW_HEAD_AGENT}\`, model \`${_REVIEW_HEAD_MODEL}\`)" \
    2>&1 >/dev/null) \
    || log "WARNING: Failed to post Reviewed HEAD trailer (non-fatal): ${_trailer_err}"
fi

# ---------------------------------------------------------------------------
# Mergeable hard gate (INV-44, #176)
# ---------------------------------------------------------------------------
# A CONFLICTING PR can never reach `approved`, regardless of whether the review
# agent ran its Step-0 pre-review rebase prompt. This is the WRAPPER-level
# enforcement of "mergeable != MERGEABLE → blocking finding → FAIL"; the agent's
# Step-0 prompt is best-effort, this gate is mechanical.
#
# This gate reads the `mergeable` field — a MERGE-CONFLICT signal (byte-
# unchanged by issue #489), NOT a CI-status signal. It is deliberately blind
# to red checks; the sibling CI-rollup hard gate (INV-134, immediately below
# this block) is the CI-status counterpart that runs after this gate proceeds.
#
# Runs ONLY when the aggregate was PASS — a FAIL / all-unavailable aggregate
# already routes to pending-dev below, so re-checking mergeable there would be
# redundant work and an extra gh call on the failure path.
#
# The gate queries `mergeable` (retrying while GitHub reports UNKNOWN, since the
# field is computed asynchronously), then calls the pure
# _classify_mergeable_gate helper (lib-review-mergeable.sh). On a block it is
# self-contained — posts its own finding/marker, emits its own INV-35 trailer,
# flips the label, and exits — so every existing PASS/FAIL/crash branch stays
# byte-for-byte unchanged.
if [[ "$PASSED_VERDICT" == "true" ]]; then
  # -------------------------------------------------------------------------
  # PR-still-open guard (INV-54, #196) — HOISTED to the top of the gate chain.
  # -------------------------------------------------------------------------
  # A concurrent review (e.g. manual `/q review` + dispatcher), an out-of-band
  # manual merge, or an agent self-merge (the #191 incident) may have already
  # merged/closed the PR while this review ran. The open-check used to live ONLY
  # in the PASS branch below, AFTER the mergeable gate — so a merged-out-of-band
  # PR that reached the INV-44 block-substantive / block-nonsubstantive branch
  # flipped its already-closed issue to `pending-dev`, which the dispatcher could
  # then re-dispatch dev against. Hoisting the check here makes ALL three exits
  # (block-substantive, block-nonsubstantive, PASS) honor it with one query.
  # Best-effort / non-fatal: a failed `gh` query → "UNKNOWN" → skip (conservative;
  # we never add pending-dev when PR state is in doubt — matches the prior PASS
  # guard which treated a failed query as non-OPEN).
  # [INV-87]/[W1c2] normalized-shape (#398): see the E2E-lane sibling above.
  PR_STATE=$(chp_pr_view "$PR_NUMBER" "state" 2>/dev/null | jq -r '.state' 2>/dev/null || echo "UNKNOWN")
  if [[ "$(_pr_open_gate "$PR_STATE")" == "skip" ]]; then
    log "PR #${PR_NUMBER} is no longer open (state: ${PR_STATE}). Skipping mergeable gate + approve/merge — another review/merge likely completed first."
    itp_transition_state "$ISSUE_NUMBER" "reviewing" "" 2>/dev/null || true
    RESULT_PARSED=true
    exit 0
  fi

  # -------------------------------------------------------------------------
  # Mandatory-bot-review hard gate (#234 review [P1] 37450359).
  # -------------------------------------------------------------------------
  # Under the [INV-79] scoped scrub the review agent BROKERS the bot trigger and is
  # told NOT to FAIL on a not-yet-present bot review (the trigger posts post-run via
  # drain_agent_bot_triggers in cleanup). So the AGENT's PASS can arrive before a
  # mandatory REVIEW_BOTS review exists. The WRAPPER must therefore block the
  # approve/merge while any configured bot review is still missing — otherwise we'd
  # merge without the mandatory bot review. This is a transient RE-QUEUE (stay
  # `reviewing`, NOT a dev bounce): the trigger fires in cleanup, and a later review
  # tick sees the bot review present (COUNT > 0) and proceeds. Only active when
  # REVIEW_BOTS is configured AND scoping is armed (in PAT/no-scope mode the agent
  # triggers + polls in-run, so its FAIL already covers a missing bot review). Best-
  # effort: missing_bot_reviews counts a gh failure as MISSING (fail-closed → block).
  #
  # [INV-87]/§4.2 review_bots capability gate (#282 review [P1]): on a
  # `review_bots=0` code host (e.g. GitLab; the degraded fake fixture) the trigger
  # broker (drain_agent_bot_triggers) is a no-op, so a bot review can NEVER arrive —
  # waiting for one here would loop pending-review ⇄ reviewing forever. Skip the
  # whole mandatory-bot-review wait when review_bots != 1. GitHub (review_bots=1)
  # takes the unchanged path; the cap reader degrades to "1" when chp_caps is
  # unavailable, so the legacy path is intact under any lib-load failure.
  _review_bots_cap=1
  if declare -F chp_caps >/dev/null 2>&1; then
    _review_bots_cap="$(chp_caps review_bots 2>/dev/null || echo 1)"
  fi
  if [[ -n "${REVIEW_BOTS_VALIDATED:-}" && -n "${AGENT_GH_TOKEN_FILE:-}" && "$_review_bots_cap" == "1" ]] \
     && declare -F missing_bot_reviews >/dev/null 2>&1; then
    MISSING_BOTS=$(missing_bot_reviews "$REVIEW_BOTS_VALIDATED" "$PR_NUMBER" "$REPO" 2>/dev/null | tr '\n' ' ')
    MISSING_BOTS="${MISSING_BOTS%"${MISSING_BOTS##*[![:space:]]}"}"
    if [[ -n "$MISSING_BOTS" ]]; then
      # Bound the re-queue: a permanently-broken/unconfigured bot must not loop
      # pending-review ⇄ reviewing forever. Count prior "awaiting bot review" hold
      # markers on the issue; after BOT_REVIEW_WAIT_MAX (default 3) holds, give up
      # waiting and route to pending-dev as a substantive FAIL so a human/dev
      # investigates the missing bot.
      _wait_marker="<!-- bot-review-wait sha=\"${PR_HEAD_SHA:-unknown}\" -->"
      # [INV-87]/[W1c2] normalized-shape (#398): chp_pr_view <PR> "comments"
      # returns `{comments:[{id,author,body,createdAt}]}` ascending; caller
      # runs plain jq (no `-q`/`--jq` crosses the seam). `.comments[]` iterates
      # the normalized array (same access-path as gh's `.comments[]`).
      _wait_count=$(chp_pr_view "$PR_NUMBER" "comments" 2>/dev/null \
        | jq -r "[.comments[] | select(.body | contains(\"bot-review-wait sha=\\\"${PR_HEAD_SHA:-unknown}\\\"\"))] | length" 2>/dev/null || echo 0)
      [[ "$_wait_count" =~ ^[0-9]+$ ]] || _wait_count=0
      if [[ "$_wait_count" -ge "${BOT_REVIEW_WAIT_MAX:-3}" ]]; then
        log "Mandatory-bot-review gate: bot review(s) [${MISSING_BOTS}] still missing after ${_wait_count} wait(s) on HEAD ${PR_HEAD_SHA:0:7} — giving up, routing to pending-dev (substantive)."
        itp_post_comment "$ISSUE_NUMBER" \
          "Review findings:

Findings->Decision Gate: 1 blocking finding(s) -- FAIL.

1. **[BLOCKING] Mandatory review bot(s) [${MISSING_BOTS}] did not review PR #${PR_NUMBER}** after ${_wait_count} brokered trigger attempt(s) on this HEAD. The bot may be misconfigured, rate-limited, or down. Investigate the bot integration (REVIEW_BOTS) — a maintainer can re-trigger once the bot is healthy, or remove it from REVIEW_BOTS. ([INV-79])$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null || true
        # INV-92 (#298): a missing-bot give-up is dev-actionable (the dev side can
        # surface the issue / a re-push re-triggers) — fail-open, never escalate here.
        emit_verdict_trailer "$ISSUE_NUMBER" "$REPO" "failed-substantive" "" "true" 2>/dev/null || true
        submit_request_changes "$PR_NUMBER" \
          "Mandatory review bot(s) [${MISSING_BOTS}] did not review this PR after ${_wait_count} trigger attempt(s) (INV-79). Investigate the bot integration; reviewDecision is CHANGES_REQUESTED until the bot review is present." \
          || log "WARNING: submit_request_changes returned non-zero (best-effort); continuing the FAIL route."
        itp_transition_state "$ISSUE_NUMBER" "reviewing" "pending-dev" 2>/dev/null || true
        RESULT_PARSED=true
        exit 0
      fi

      log "Mandatory-bot-review gate: configured bot review(s) still missing on PR #${PR_NUMBER}: ${MISSING_BOTS} (wait ${_wait_count}/${BOT_REVIEW_WAIT_MAX:-3}). Brokering the trigger(s) in cleanup and re-queuing for re-review (no approve/merge this tick)."
      itp_post_comment "$ISSUE_NUMBER" \
        "Review held — the agent verdict is PASS, but the mandatory configured review bot(s) [${MISSING_BOTS}] have not posted a review on PR #${PR_NUMBER} yet. The trigger(s) are being posted as a real user; the next review tick will evaluate the PR once the bot review is present. (No approve/merge this tick — [INV-79].) ${_wait_marker}$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null || true
      # Non-substantive re-queue (transient/awaiting), NOT a dev bounce. Route to
      # pending-review (NOT pending-dev): the code is fine — we are only waiting for
      # the async bot review. pending-dev's #106 stale-verdict guard would otherwise
      # STALL here (PR HEAD == last Reviewed HEAD, no new commits to push), never
      # re-reviewing. pending-review → the dispatcher Step 3 re-dispatches a fresh
      # REVIEW on the next tick, which sees the (now-posted) bot review and proceeds.
      # emit a non-substantive trailer so INV-24 dead-detection stays heartbeat-
      # consistent. ([INV-79]; documented as a reviewing→pending-review edge.) The
      # SHA-bound wait marker bounds the loop (BOT_REVIEW_WAIT_MAX) and resets when
      # dev pushes a new HEAD.
      emit_verdict_trailer "$ISSUE_NUMBER" "$REPO" "failed-non-substantive" "awaiting-bot-review" 2>/dev/null || true
      # [INV-129 [P3]] round=0 second reset channel (see the R3 comment near the AGGREGATE=="pass" branch).
      itp_post_comment "$ISSUE_NUMBER" "$(_review_round_marker "$ISSUE_NUMBER" "$PR_HEAD_SHA" 0)" 2>/dev/null || true
      itp_transition_state "$ISSUE_NUMBER" "reviewing" "pending-review" 2>/dev/null || true
      RESULT_PARSED=true
      exit 0
    fi
  fi

  # Poll mergeable while UNKNOWN (GitHub computes it asynchronously). The
  # tightened UNKNOWN handling (#176): a value that never settles out of
  # UNKNOWN is NOT treated as MERGEABLE — it routes to pending-dev as a
  # non-substantive re-queue, closing the stale-UNKNOWN pass-through.
  MERGEABLE_RETRIES="${MERGEABLE_RETRIES:-3}"
  MERGEABLE_STATUS=""
  _review_poll_mergeable "$PR_NUMBER" MERGEABLE_STATUS

  POST_MERGEABLE_STATE=""
  POST_MERGEABLE_HEAD=""
  POST_MERGEABLE_BRANCH=""
  POST_MERGEABLE_ACTION=""
  review_validate_pinned_pr "$PR_NUMBER" "$PR_HEAD_SHA" \
    POST_MERGEABLE_STATE POST_MERGEABLE_HEAD POST_MERGEABLE_BRANCH \
    POST_MERGEABLE_ACTION
  case "$POST_MERGEABLE_ACTION" in
    proceed)
      PR_BRANCH="$POST_MERGEABLE_BRANCH"
      ;;
    closed)
      log "PR #${PR_NUMBER} closed or merged during the post-fan-out mergeability poll; applying INV-54 remove-only cleanup."
      # Best-effort INV-54 cleanup: the PR is already terminal, so no retry route is added.
      itp_transition_state "$ISSUE_NUMBER" "reviewing" "" 2>/dev/null || true
      RESULT_PARSED=true
      exit 0
      ;;
    head-changed|read-failed)
      _post_mergeable_cause="mergeable-read-failed"
      _post_mergeable_message="Post-fan-out mergeability gate could not re-read the pinned PR state and HEAD; re-queuing review without emitting conflict evidence."
      if [[ "$POST_MERGEABLE_ACTION" == "head-changed" ]]; then
        _post_mergeable_cause="head-changed"
        _post_mergeable_message="PR #${PR_NUMBER} HEAD changed during the post-fan-out mergeability poll; re-queuing review without binding conflict evidence to the stale reviewed HEAD."
      fi
      REVIEW_CRASH_RETRY_STATE="pending-review"
      REVIEW_CRASH_RETRY_CAUSE="$_post_mergeable_cause"
      if _review_requeue_preflight \
          "$ISSUE_NUMBER" "$_post_mergeable_cause" "$_post_mergeable_message"; then
        RESULT_PARSED=true
        exit 0
      fi
      exit 1
      ;;
    *)
      log "ERROR: post-fan-out mergeability HEAD validation returned unknown action '${POST_MERGEABLE_ACTION}'"
      exit 1
      ;;
  esac

  MERGEABLE_GATE=$(_classify_mergeable_gate "$MERGEABLE_STATUS")
  log "Mergeable hard gate: PR #${PR_NUMBER} mergeable='${MERGEABLE_STATUS:-<empty>}' → gate=${MERGEABLE_GATE}"

  if [[ "$MERGEABLE_GATE" == "block-substantive" ]]; then
    # Real conflict — use the same required-write route as the preflight.
    log "BLOCKING: PR #${PR_NUMBER} is CONFLICTING — overriding PASS verdict, routing to pending-dev for rebase."
    REVIEW_CRASH_RETRY_STATE="pending-review"
    REVIEW_CRASH_RETRY_CAUSE="preflight-write-failed"
    _conflict_route_rc=0
    _review_route_conflict \
      "$ISSUE_NUMBER" "$PR_NUMBER" "$POST_MERGEABLE_HEAD" "$PR_BRANCH" "$BASE_BRANCH" \
      "post-fanout" || _conflict_route_rc=$?
    if _review_finish_required_pending_dev_route \
        "$_conflict_route_rc" \
        "Issue #${ISSUE_NUMBER} moved to pending-dev (merge conflict — dev must rebase)." \
        "Post-fan-out conflict gate could not persist every required routing input; re-queuing review to retry the missing idempotent write."; then
      exit 0
    fi
    exit 1
  elif [[ "$MERGEABLE_GATE" == "block-nonsubstantive" ]]; then
    # mergeable never settled out of UNKNOWN (or the gh query failed). Do NOT
    # auto-approve — GitHub may still be computing, and an actual conflict that
    # is still being computed must not be silently treated as mergeable. Route
    # back as a non-substantive re-queue so the next dispatcher tick re-reviews
    # once the status settles. No PR rebase marker: there may be no real
    # conflict, so we must not trigger an unnecessary rebase.
    log "BLOCKING: PR #${PR_NUMBER} mergeable is UNKNOWN past the retry budget — re-queuing (not auto-approving)."

    itp_post_comment "$ISSUE_NUMBER" \
      "Review held: PR #${PR_NUMBER} mergeable status is \`${MERGEABLE_STATUS:-UNKNOWN}\` (GitHub has not finished computing mergeability after ${MERGEABLE_RETRIES} attempts). Per the mergeable hard gate (INV-44) the PR is NOT auto-approved while mergeability is unresolved; it will be re-reviewed on the next dispatch tick.$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null || true

    # INV-35: not a code issue — GitHub-side transient. Re-route through review.
    emit_verdict_trailer "$ISSUE_NUMBER" "$REPO" "failed-non-substantive" "mergeable-unknown" 2>/dev/null || true
    # [INV-129 [P3]] round=0 second reset channel (see the R3 comment near the AGGREGATE=="pass" branch).
    itp_post_comment "$ISSUE_NUMBER" "$(_review_round_marker "$ISSUE_NUMBER" "$PR_HEAD_SHA" 0)" 2>/dev/null || true

    itp_transition_state "$ISSUE_NUMBER" "reviewing" "pending-dev" 2>/dev/null || true

    log "Issue #${ISSUE_NUMBER} moved to pending-dev (mergeable UNKNOWN — re-queue)."
    RESULT_PARSED=true
    exit 0
  fi
  # gate == proceed → fall through to the CI-rollup gate below.
fi

# ---------------------------------------------------------------------------
# CI-rollup hard gate (INV-134, issue #489)
# ---------------------------------------------------------------------------
# A red API-visible check on the reviewed HEAD can never reach `approved`.
# Runs ONLY when the aggregate was PASS AND the mergeable gate above
# proceeded — the FAIL / mergeable-block paths already routed to
# pending-dev/pending-review and exited, so re-checking here would be
# redundant work on the failure path. Order in the PASS chain: PR-open
# guard (INV-54) → mandatory-bot-review gate (INV-79) → mergeable hard gate
# (INV-44) → this CI-rollup gate → `passed` trailer → chp_approve.
#
# Head-pinning (D2): `chp_ci_rollup` (like `gh pr checks`) reads the PR's
# CURRENT head, but the gate must judge the REVIEWED head (PR_HEAD_SHA).
# _cir_head_matches confirms chp_pr_view's headRefOid == PR_HEAD_SHA both
# BEFORE and AFTER the chp_ci_rollup call; either mismatch (including an
# empty PR_HEAD_SHA, which can never truthfully match) routes to
# failed-non-substantive cause head-changed, never approves.
if [[ "$PASSED_VERDICT" == "true" ]]; then
  _cir_head_matches() {
    local reviewed="${1:-}"
    [[ -n "$reviewed" ]] || return 1
    local current
    # A failed/empty query → current="" → never matches "$reviewed" below
    # (fail-closed: an unreadable current head is treated as drift, never approve).
    current=$(chp_pr_view "$PR_NUMBER" "headRefOid" 2>/dev/null | jq -r '.headRefOid' 2>/dev/null || true)
    [[ -n "$current" && "$current" == "$reviewed" ]]
  }

  _cir_head_changed() {
    log "CI-rollup hard gate: HEAD drift detected on PR #${PR_NUMBER} (reviewed ${PR_HEAD_SHA:-<empty>}) — requeuing without approval, never calling chp_ci_rollup/chp_approve on a stale HEAD."
    itp_post_comment "$ISSUE_NUMBER" \
      "Review held: PR #${PR_NUMBER}'s HEAD changed since this review round started (reviewed \`${PR_HEAD_SHA:-<empty>}\`). Per the CI-rollup hard gate (INV-134) the PR is NOT auto-approved against a stale HEAD; it will be re-reviewed on the next dispatch tick.$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null || true
    # Best-effort comment: a failed post never blocks the head-changed re-queue below.
    emit_verdict_trailer "$ISSUE_NUMBER" "$REPO" "failed-non-substantive" "head-changed" 2>/dev/null || true
    # [INV-129 [P3]] round=0 second reset channel (see the R3 comment near the AGGREGATE=="pass" branch).
    itp_post_comment "$ISSUE_NUMBER" "$(_review_round_marker "$ISSUE_NUMBER" "$PR_HEAD_SHA" 0)" 2>/dev/null || true
    itp_transition_state "$ISSUE_NUMBER" "reviewing" "pending-review" 2>/dev/null \
      || log "WARNING: itp_transition_state reviewing→pending-review failed for issue #${ISSUE_NUMBER} (CI-rollup gate, head-changed) — label may not reflect the posted verdict."
    RESULT_PARSED=true
    exit 0
  }

  if ! _cir_head_matches "${PR_HEAD_SHA:-}"; then
    _cir_head_changed
  fi

  # [INV-87]/[D1] chp_ci_rollup owns the FULL check-run query AND the
  # per-check → {token,failed_checks} projection — no gh flags, no jq
  # programs cross the seam (D5: provider-neutral, GitHub/GitLab both
  # implement it). Leaf rc≠0 (transport/parse failure) → empty stdout,
  # handled as CI_ROLLUP_TOKEN="" below (never treated as none/green).
  CI_ROLLUP_RAW=$(chp_ci_rollup "$PR_NUMBER" 2>/dev/null || true)
  CI_ROLLUP_TOKEN=""
  CI_ROLLUP_FAILED_CHECKS="[]"
  # (.failed_checks | type) == "array" is required too — a provider leaf that
  # returns the right keys but the wrong .failed_checks TYPE (e.g. a bare
  # string) must degrade to block-nonsubstantive here, not crash the
  # CI_ROLLUP_NAMES join below under `set -e`.
  if [[ -n "$CI_ROLLUP_RAW" ]] && jq -e 'type == "object" and has("token") and has("failed_checks") and (.failed_checks | type) == "array"' >/dev/null 2>&1 <<<"$CI_ROLLUP_RAW"; then
    CI_ROLLUP_TOKEN=$(jq -r '.token' <<<"$CI_ROLLUP_RAW" 2>/dev/null)
    CI_ROLLUP_FAILED_CHECKS=$(jq -c '.failed_checks' <<<"$CI_ROLLUP_RAW" 2>/dev/null)
  fi

  if ! _cir_head_matches "${PR_HEAD_SHA:-}"; then
    _cir_head_changed
  fi

  CI_ROLLUP_GATE=$(_classify_ci_rollup_gate "$CI_ROLLUP_TOKEN")
  log "CI-rollup hard gate: PR #${PR_NUMBER} token='${CI_ROLLUP_TOKEN:-<empty>}' → gate=${CI_ROLLUP_GATE}"

  if [[ "$CI_ROLLUP_GATE" == "block-substantive" ]]; then
    # `failed` — a real, dev-actionable finding naming every failed check.
    # A re-push re-triggers CI (mirrors the bot-gate give-up rationale) —
    # never infer protected-path ownership from check names.
    CI_ROLLUP_NAMES=$(jq -r 'if length > 0 then map(. // "(unnamed)") | join(", ") else "(unnamed)" end' <<<"$CI_ROLLUP_FAILED_CHECKS" 2>/dev/null)
    log "BLOCKING: PR #${PR_NUMBER} has failed CI check(s) [${CI_ROLLUP_NAMES}] — overriding PASS verdict, routing to pending-dev."

    itp_post_comment "$ISSUE_NUMBER" \
      "Review findings:

Findings->Decision Gate: 1 blocking finding(s) -- FAIL.

1. **[BLOCKING] CI check(s) failed on the reviewed HEAD of PR #${PR_NUMBER}: ${CI_ROLLUP_NAMES}** — the review agent's PASS verdict is overridden by the wrapper-enforced CI-rollup hard gate (INV-134). A red check on the PR blocks approval regardless of the fan-out agents' verdict. Fix the failing check(s) and push — a new commit re-triggers CI.$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null || true

    # INV-92 (#298): a re-push re-triggers CI — dev-actionable.
    emit_verdict_trailer "$ISSUE_NUMBER" "$REPO" "failed-substantive" "" "true" 2>/dev/null || true

    # INV-52: a red check is a blocking finding — assert it on the PR's
    # GitHub-native state too (reviewDecision → CHANGES_REQUESTED).
    submit_request_changes "$PR_NUMBER" \
      "CI check(s) failed on the reviewed HEAD: ${CI_ROLLUP_NAMES} (CI-rollup hard gate, INV-134). Fix the failing check(s) before re-review — see the \`Review findings:\` comment on issue #${ISSUE_NUMBER}." \
      || log "WARNING: submit_request_changes returned non-zero (best-effort); continuing the FAIL route."

    # Best-effort label flip: the FAIL verdict trailer above already recorded
    # the decision; a failed transition here is non-fatal but IS logged below.
    itp_transition_state "$ISSUE_NUMBER" "reviewing" "pending-dev" 2>/dev/null \
      || log "WARNING: itp_transition_state reviewing→pending-dev failed for issue #${ISSUE_NUMBER} (CI-rollup gate, failed check) — label may not reflect the posted verdict."

    log "Issue #${ISSUE_NUMBER} moved to pending-dev (failed CI check — dev must fix and push)."
    RESULT_PARSED=true
    exit 0
  elif [[ "$CI_ROLLUP_GATE" == "block-nonsubstantive" ]]; then
    # `pending`, empty (leaf rc≠0), or any unrecognized token. Bounded
    # SHA-scoped wait — mirrors the INV-79 bot-review-wait mechanics
    # exactly: a new head resets the count by construction (markers are
    # SHA-bound). Below the cap: non-substantive re-queue to
    # pending-review (NOT pending-dev — no new commits exist yet, so
    # pending-dev's stale-verdict guard would stall). At the cap: give up
    # as a substantive dev-actionable FAIL.
    if [[ -z "$CI_ROLLUP_TOKEN" ]]; then
      CI_ROLLUP_CAUSE="ci-status-unavailable"
      CI_ROLLUP_REASON="the wrapper could not read the CI-rollup status for PR #${PR_NUMBER} (transport/parse failure)"
    else
      CI_ROLLUP_CAUSE="awaiting-ci"
      # D3: the wait-cap give-up finding must name the still-pending checks
      # (mirrors the `failed` branch's CI_ROLLUP_NAMES) — the leaf populates
      # failed_checks for `pending` too (the still-unresolved check names),
      # not only for `failed`.
      CI_ROLLUP_PENDING_NAMES=$(jq -r 'if length > 0 then map(. // "(unnamed)") | join(", ") else "(unnamed)" end' <<<"$CI_ROLLUP_FAILED_CHECKS" 2>/dev/null)
      CI_ROLLUP_REASON="CI checks on PR #${PR_NUMBER} have not completed yet (token=\`${CI_ROLLUP_TOKEN}\`, pending: ${CI_ROLLUP_PENDING_NAMES})"
    fi

    CI_ROLLUP_WAIT_MARKER=$(_ci_rollup_wait_marker "$ISSUE_NUMBER" "${PR_HEAD_SHA:-unknown}")
    CI_ROLLUP_WAIT_MAX_VAL=$(_ci_rollup_wait_max)
    # [INV-87]/[W1c2] normalized-shape (#398): mirrors the bot-review-wait
    # count read verbatim (chp_pr_view <PR> "comments" + jq contains()).
    # `.body` is chp_pr_view's own null→"" normalization (never null), so no
    # separate `type == "string"` guard is needed here.
    #
    # A read failure here (chp_pr_view or jq) is NOT the same thing as a
    # true zero-prior-waits count: this counter is the ONLY state the
    # bounded-wait cap has across ticks (no persistent storage outside PR
    # comments), so defaulting a read failure to 0 would let a SUSTAINED
    # chp_pr_view outage reset the clock every tick and loop pending-review
    # forever — the exact failure mode the cap exists to bound. Fail closed:
    # treat an unreadable count as already-at-cap, not as "zero waits so far".
    if CI_ROLLUP_WAIT_RAW=$(chp_pr_view "$PR_NUMBER" "comments" 2>/dev/null) \
        && CI_ROLLUP_WAIT_COUNT=$(jq -r "[.comments[] | select(.body | contains(\"ci-rollup-wait: issue=${ISSUE_NUMBER} head=${PR_HEAD_SHA:-unknown}\"))] | length" <<<"$CI_ROLLUP_WAIT_RAW" 2>/dev/null) \
        && [[ "$CI_ROLLUP_WAIT_COUNT" =~ ^[0-9]+$ ]]; then
      :
    else
      log "WARNING: CI-rollup hard gate could not read prior wait markers for issue #${ISSUE_NUMBER} — treating as already at the wait cap (fail-closed) rather than resetting to 0."
      CI_ROLLUP_WAIT_COUNT="$CI_ROLLUP_WAIT_MAX_VAL"
    fi

    if [[ "$CI_ROLLUP_WAIT_COUNT" -ge "$CI_ROLLUP_WAIT_MAX_VAL" ]]; then
      log "CI-rollup hard gate: ${CI_ROLLUP_REASON} — still not clear after ${CI_ROLLUP_WAIT_COUNT} wait(s) on HEAD ${PR_HEAD_SHA:0:7} — giving up, routing to pending-dev (substantive)."
      # Best-effort comment: the give-up decision itself is recorded via the
      # trailer/transition below regardless of whether the post lands.
      itp_post_comment "$ISSUE_NUMBER" \
        "Review findings:

Findings->Decision Gate: 1 blocking finding(s) -- FAIL.

1. **[BLOCKING] ${CI_ROLLUP_REASON^}** after ${CI_ROLLUP_WAIT_COUNT} wait(s) on this HEAD (CI-rollup hard gate, INV-134). Investigate the PR's Checks tab — a stuck/misconfigured check must be fixed or the workflow re-triggered before this PR can be approved.$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null || true
      # Best-effort trailer emit — a failed post never blocks the pending-dev exit below.
      emit_verdict_trailer "$ISSUE_NUMBER" "$REPO" "failed-substantive" "" "true" 2>/dev/null || true
      submit_request_changes "$PR_NUMBER" \
        "${CI_ROLLUP_REASON^} after ${CI_ROLLUP_WAIT_COUNT} wait(s) (CI-rollup hard gate, INV-134). reviewDecision is CHANGES_REQUESTED until CI resolves." \
        || log "WARNING: submit_request_changes returned non-zero (best-effort); continuing the FAIL route."
      # Best-effort label flip: the FAIL verdict trailer above already recorded
      # the decision; a failed transition here is non-fatal but IS logged below.
      itp_transition_state "$ISSUE_NUMBER" "reviewing" "pending-dev" 2>/dev/null \
        || log "WARNING: itp_transition_state reviewing→pending-dev failed for issue #${ISSUE_NUMBER} (CI-rollup gate, wait-cap give-up) — label may not reflect the posted verdict."
      RESULT_PARSED=true
      exit 0
    fi

    log "CI-rollup hard gate: ${CI_ROLLUP_REASON} (wait ${CI_ROLLUP_WAIT_COUNT}/${CI_ROLLUP_WAIT_MAX_VAL}) — re-queuing for re-review (no approve/merge this tick)."
    # Best-effort comment: the wait/re-queue decision itself is recorded via
    # the trailer/transition below regardless of whether the post lands.
    itp_post_comment "$ISSUE_NUMBER" \
      "Review held — the agent verdict is PASS, but ${CI_ROLLUP_REASON}. The next review tick will evaluate the PR once CI resolves. (No approve/merge this tick — [INV-134].) ${CI_ROLLUP_WAIT_MARKER}$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null || true
    # Best-effort trailer emit — a failed post never blocks the pending-review re-queue below.
    emit_verdict_trailer "$ISSUE_NUMBER" "$REPO" "failed-non-substantive" "$CI_ROLLUP_CAUSE" 2>/dev/null || true
    # [INV-129 [P3]] round=0 second reset channel (see the R3 comment near the AGGREGATE=="pass" branch).
    itp_post_comment "$ISSUE_NUMBER" "$(_review_round_marker "$ISSUE_NUMBER" "$PR_HEAD_SHA" 0)" 2>/dev/null || true
    itp_transition_state "$ISSUE_NUMBER" "reviewing" "pending-review" 2>/dev/null \
      || log "WARNING: itp_transition_state reviewing→pending-review failed for issue #${ISSUE_NUMBER} (CI-rollup gate, bounded wait) — label may not reflect the posted verdict."
    RESULT_PARSED=true
    exit 0
  fi
  # gate == proceed (green/none) → fall through to the existing PASS branch unchanged.
fi

# ---------------------------------------------------------------------------
# Token-budget cumulative hard gate (INV-141, issue #506)
# ---------------------------------------------------------------------------
# Runs only on the approval path, after the existing mergeable/CI gates and
# immediately before the PASS branch can call chp_approve. Completed usage
# uses strict `>` semantics. A transient projection failure mirrors INV-134's
# bounded-wait hold shape but does not create a terminal intent.
if [[ "$PASSED_VERDICT" == "true" ]]; then
  _token_review_issue_gate_rc=0
  token_budget_evaluate_issue "$ISSUE_NUMBER" review "${RUN_ID:-}" \
    || _token_review_issue_gate_rc=$?
  if [[ "$_token_review_issue_gate_rc" -eq 10 ]]; then
    if ! terminal_intent_cleanup_transition "$ISSUE_NUMBER" "reviewing" "reviewing" "pending-dev"; then
      log "ERROR: token-budget issue terminal transition failed for issue #${ISSUE_NUMBER}; leaving the live intent for dispatcher recovery."
      RESULT_PARSED=true
      exit 1
    fi
    RESULT_PARSED=true
    exit 0
  elif [[ "$_token_review_issue_gate_rc" -eq 21 ]]; then
    log "ERROR: token-budget issue violation could not persist its terminal intent; refusing approval and leaving reviewing unchanged."
    RESULT_PARSED=true
    exit 1
  elif [[ "$_token_review_issue_gate_rc" -eq 20 ]]; then
    log "Token-budget issue projection unavailable — re-queuing for re-review (no approve/merge this tick)."
    # Footer enrichment is optional; its failure must not replace the bounded hold.
    itp_post_comment "$ISSUE_NUMBER" \
      "Review held — the agent verdict is PASS, but cumulative token usage is unavailable. The next review tick will retry the strict projection. No approve/merge this tick (INV-141).$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null \
      || log "WARNING: token-budget unavailable hold note failed for issue #${ISSUE_NUMBER}"
    _token_hold_trailer_ok=true
    if ! emit_verdict_trailer "$ISSUE_NUMBER" "$REPO" "failed-non-substantive" \
        "token-budget-unavailable" 2>/dev/null; then
      _token_hold_trailer_ok=false
      log "WARNING: token-budget unavailable hold trailer failed for issue #${ISSUE_NUMBER}"
    fi
    # [INV-129 [P3]] round=0 second reset channel (see the aggregate PASS branch).
    itp_post_comment "$ISSUE_NUMBER" "$(_review_round_marker "$ISSUE_NUMBER" "$PR_HEAD_SHA" 0)" 2>/dev/null || true
    if ! itp_transition_state "$ISSUE_NUMBER" "reviewing" "pending-review" 2>/dev/null; then
      if [[ "$_token_hold_trailer_ok" == "true" ]]; then
        log "ERROR: itp_transition_state reviewing→pending-review failed for issue #${ISSUE_NUMBER} (token-budget unavailable hold); dispatcher recovery will honor the durable hold trailer."
      else
        log "ERROR: token-budget unavailable hold could persist neither its trailer nor reviewing→pending-review transition for issue #${ISSUE_NUMBER}; budget-aware Step 5 recovery must retry review ownership."
      fi
      RESULT_PARSED=true
      exit 1
    fi
    RESULT_PARSED=true
    exit 0
  elif [[ "$_token_review_issue_gate_rc" -ne 0 ]]; then
    log "ERROR: token-budget issue evaluation failed (rc=${_token_review_issue_gate_rc}); refusing approval and leaving reviewing unchanged."
    RESULT_PARSED=true
    exit 1
  fi
fi

# PASSED_VERDICT was set by the unanimous-PASS aggregation above (INV-40).
# Per-agent FAIL-first classification (#95) lives in _classify_verdict_body,
# and the aggregate (`_aggregate_review_verdicts`) collapses the per-agent
# verdicts under the unanimous rule. The downstream PASS / FAIL / crash
# branches below are byte-for-byte the single-agent paths.
if [[ "$PASSED_VERDICT" == "true" ]]; then
  log "Review PASSED for PR #${PR_NUMBER}."
  # INV-35: emit `passed` trailer; dispatcher's Step 4b.5.1 treats it as a
  # race window if the issue subsequently reappears as `pending-dev`
  # (no-op + WARN, Step 0 hygiene reconciles).
  emit_verdict_trailer "$ISSUE_NUMBER" "$REPO" "passed" "" 2>/dev/null || true

  # PR-still-open guard already ran at the top of the gate chain (INV-54, #196):
  # the hoisted `_pr_open_gate` check above exited cleanly (`-reviewing`, no
  # `pending-dev`) if the PR was no longer OPEN, so by here it is guaranteed
  # open. No re-query needed — the old duplicate guard was removed for DRY.

  # Formal PR approval from review agent
  if ! refresh_token_env; then
    log "ERROR: Token refresh failed — token daemon may have crashed. Attempting approval with current token..."
  fi
  log "Submitting PR approval for PR #${PR_NUMBER}..."
  # [INV-87] (#282, W1e-abstracted #400) the `gh pr review --approve` leaf moves
  # behind chp_approve — the verb takes TWO POSITIONALS `<pr> <body>` (W1e
  # abstract contract, #347/#400); the GitHub leaf owns the `--approve --body`
  # flags internally. The INV-52/INV-79 wrapper-owns-approve ownership + PASS-
  # gate chain stay caller-side. rc-only contract: gh rc≠0 → leaf rc≠0 drives
  # the manual-review-notification + reviewing→approved + exit 0 fallback below.
  if chp_approve "$PR_NUMBER" \
    "All acceptance criteria verified.$(if [[ "${E2E_ACTIVE:-false}" == "true" ]]; then echo " E2E verification passed."; fi)" 2>&1; then
    log "PR #${PR_NUMBER} approved successfully."
  else
    log "ERROR: Failed to submit PR approval for PR #${PR_NUMBER}."
    log "Falling back to manual review notification."
    itp_post_comment "$ISSUE_NUMBER" \
      "Review PASSED but formal PR approval failed (permission issue?). $(resolve_operator_mention) please approve and merge PR #${PR_NUMBER} manually.$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null || true
    itp_transition_state "$ISSUE_NUMBER" "reviewing" "approved" 2>/dev/null || true
    log "Issue #${ISSUE_NUMBER} marked as approved. Manual merge required due to approval failure."
    exit 0
  fi

  # Check if issue has the 'no-auto-close' label.
  # [INV-87] via itp_read_task (#296 B7; [W1b] #396) — the ABSTRACT contract:
  # `labels` is normalized to an array of NAME strings (no `.name` projection
  # needed); the caller-side jq derives the boolean. The trailing
  # `2>/dev/null || echo "false"` guard is unchanged.
  HAS_NO_AUTO_CLOSE=$(itp_read_task "$ISSUE_NUMBER" labels \
    | jq -r '.labels | any(. == "no-auto-close")' 2>/dev/null || echo "false")

  if [[ "$HAS_NO_AUTO_CLOSE" == "true" ]]; then
    log "Issue has 'no-auto-close' label — skipping auto-merge."

    # Notify project owner to merge manually
    itp_post_comment "$ISSUE_NUMBER" \
      "Review PASSED — this issue has the 'no-auto-close' label. $(resolve_operator_mention) please review and merge PR #${PR_NUMBER} when ready.$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null || true

    # Update labels: remove reviewing, add approved (keep no-auto-close and autonomous)
    itp_transition_state "$ISSUE_NUMBER" "reviewing" "approved" 2>/dev/null || true

    log "Issue #${ISSUE_NUMBER} marked as approved. Awaiting manual merge."
  else
    log "Merging PR #${PR_NUMBER}..."

    # Capture merge stdout+stderr so the failure-path PR comment can
    # surface the merge error to the dev re-dispatch (#145).
    set +e
    # [INV-87] (#282, W1e-abstracted #400) the `gh pr merge` leaf moves behind
    # chp_merge — the verb takes ONE POSITIONAL `<pr>` (W1e abstract contract,
    # #347/#400); the merge strategy (squash + delete source branch) is CONTRACT-
    # FIXED, not a caller option (a future strategy is a spec amendment, not a
    # flag pass-through). The GitHub leaf emits `--squash --delete-branch`
    # internally; the emitted gh argv is IDENTICAL to the pre-#400 line. INV-52/
    # INV-79 ownership unchanged. Provider diagnostics are surfaced through the
    # seam (no leaf-side redirects), so the `2>&1` capture into MERGE_OUT (used
    # as the first-500-chars auto-merge-failure PR-comment excerpt, #145) is
    # unchanged. [M4]/[INV-33]: merge_closes_issue=1 (GitHub) means the
    # `Closes #N` PR body auto-transitions the issue on merge — the wrapper MUST NOT
    # call itp_transition_state after merge (it does not; see the INV-33 note below).
    MERGE_OUT=$(chp_merge "$PR_NUMBER" 2>&1)
    MERGE_RC=$?
    set -e
    [[ -n "$MERGE_OUT" ]] && log "chp_merge output: ${MERGE_OUT}"

    if [[ $MERGE_RC -eq 0 ]]; then
      log "PR #${PR_NUMBER} merged successfully."

      # [INV-70] Metrics: successful auto-merge. Also the TTHW labeled→merged
      # endpoint. Best-effort, observe-only.
      if declare -F metrics_emit >/dev/null 2>&1; then
        metrics_emit merge "result=success" "pr=${PR_NUMBER:-}" "issue=${ISSUE_NUMBER:-}" "run_id=${RUN_ID:-}" || true
      fi

      # INV-33: never close the issue directly — GitHub auto-closes it
      # via the PR's `Closes #N` keyword on merge. See docs/pipeline/invariants.md.
      # [INV-97] CSV multi-remove: route the atomic 2-remove+1-add approved-flip
      # through the ITP verb (REMOVE is a comma-separated list). Byte-identical edit.
      itp_transition_state "$ISSUE_NUMBER" "reviewing,autonomous" "approved" 2>/dev/null || true

      # [INV-87]/[M4]/§4.2 merge_closes_issue capability gate (#282 review [P1]):
      # INV-33's "GitHub auto-closes on merge" is a CODE-HOST capability, not a
      # universal truth. On a `merge_closes_issue=0` backend the merged MR/PR does
      # NOT transition its linked issue, so the wrapper MUST close it explicitly
      # (the terminal transition GitHub's `Closes #N` would otherwise perform) —
      # else the relabeled issue lingers OPEN forever. GitHub (merge_closes_issue=1)
      # takes the unchanged no-op path (INV-33: no explicit close). The cap reader
      # degrades to "1" when chp_caps is unavailable, so the legacy GitHub path is
      # intact under any lib-load failure.
      #
      # Transition routing ([M4], #282 review rounds 6-7 [P1] #2): the terminal
      # transition is an ITP-seam concern (`itp_transition_state`). That verb is the
      # downstream itp-writes issue's to migrate (#282 Out-of-Scope: "NO ITP
      # verbs … itp_transition_state … those are itp-writes"), and the review
      # wrapper does not yet source the ITP seam. Three-way, provider-correct:
      #   1. `itp_transition_state` DEFINED → use it (provider-neutral; guard on
      #      `declare -F`, NOT a blind call — a bodyless shim would dispatch to an
      #      undefined leaf and abort under set -e);
      #   2. verb absent AND ISSUE_PROVIDER=github → `gh issue close` (the
      #      GitHub-rendered terminal transition INV-33 sanctions as the single
      #      interim close — correct ONLY because the tracker IS GitHub);
      #   3. verb absent AND a NON-GitHub tracker → loud ERROR + leave it (no
      #      provider-neutral primitive exists here; a GitHub close would be wrong).
      # When itp-writes lands (and wires the seam in), branch 1 engages — no change.
      _merge_closes=1
      if declare -F chp_caps >/dev/null 2>&1; then
        _merge_closes="$(chp_caps merge_closes_issue 2>/dev/null || echo 1)"
      fi
      if [[ "$_merge_closes" != "1" ]]; then
        if declare -F itp_transition_state >/dev/null 2>&1; then
          # Provider-neutral path: route through the ITP-seam verb (engages once
          # itp-writes migrates it + wires the seam into this wrapper).
          log "code host merge_closes_issue=0 — transitioning issue #${ISSUE_NUMBER} to its terminal state via itp_transition_state (merge does not auto-transition it)."
          itp_transition_state "$ISSUE_NUMBER" "reviewing" "approved" 2>/dev/null \
            || log "WARNING: itp_transition_state failed for #${ISSUE_NUMBER} (merge_closes_issue=0 backend) — issue may remain in a non-terminal state."
        elif [[ "${ISSUE_PROVIDER:-github}" == "github" ]]; then
          # itp_transition_state not yet migrated AND the issue tracker IS GitHub:
          # `gh issue close` is the correct GitHub-rendered terminal transition
          # (INV-33's single sanctioned interim close). This branch is GitHub-only
          # BY GUARD now (#282 review round 7 [P1] #2) — a non-GitHub tracker no
          # longer gets a wrong GitHub-specific close.
          log "code host merge_closes_issue=0, GitHub issue tracker — closing issue #${ISSUE_NUMBER} explicitly (itp_transition_state not yet migrated → GitHub-rendered close)."
          gh issue close "$ISSUE_NUMBER" --repo "$REPO" --reason completed 2>/dev/null \
            || log "WARNING: explicit issue close failed for #${ISSUE_NUMBER} (merge_closes_issue=0 backend) — issue may remain open."
        else
          # Non-GitHub issue tracker without a migrated itp_transition_state: there
          # is NO provider-neutral primitive to transition the task here, and a
          # GitHub `gh issue close` would be wrong (the task lives in another
          # system). Surface it loudly and leave the transition to the operator /
          # the downstream itp-writes verb — never silently mis-transition.
          log "ERROR: code host merge_closes_issue=0 on a non-GitHub issue tracker (ISSUE_PROVIDER='${ISSUE_PROVIDER:-github}') but itp_transition_state is not migrated — CANNOT transition issue #${ISSUE_NUMBER} to its terminal state. The PR merged; a maintainer (or the itp-writes verb once it lands) must complete the issue transition."
        fi
      fi

      log "Issue #${ISSUE_NUMBER} marked approved; auto-close handled by GitHub via 'Closes #N' resolution (merge_closes_issue=${_merge_closes})."
      if ! postmerge_session_knowledge "$ISSUE_NUMBER" "$PR_NUMBER"; then
        log "WARNING: Feature merge succeeded; optional session knowledge writeback remains pending. Retry scripts/distill-knowledge.sh before deleting its private receipts."
      fi
    else
      # Auto-merge failed (#145). Post the marker on the PR (dev re-dispatch
      # detects it via /issues/<n>/comments to trigger rebase), then flip the
      # issue to pending-dev while keeping `autonomous` so the dispatcher's
      # Step 4 selector picks it up next tick. Never close, never approve.
      _err_excerpt="${MERGE_OUT:0:500}"
      log "WARNING: Auto-merge failed (rc=${MERGE_RC}): ${_err_excerpt}"

      # [INV-70] Metrics: failed auto-merge — failure class `infra`. Best-effort.
      if declare -F metrics_emit >/dev/null 2>&1; then
        metrics_emit merge "result=failure" failure_class=infra "pr=${PR_NUMBER:-}" "issue=${ISSUE_NUMBER:-}" "run_id=${RUN_ID:-}" || true
      fi

      _auto_merge_failure_marker=""
      if ! _auto_merge_failure_marker=$(
        _review_auto_merge_failure_marker "$ISSUE_NUMBER" "$PR_HEAD_SHA"
      ); then
        log "ERROR: Cannot render the INV-33 auto-merge-failure marker for issue #${ISSUE_NUMBER} at HEAD '${PR_HEAD_SHA:-<empty>}'; refusing to route an unbound rebase attempt."
        exit 1
      fi

      if ! _comment_err=$(chp_pr_comment "$PR_NUMBER" \
        --body "Auto-merge failed: ${_err_excerpt}

Re-dispatching dev agent to rebase onto ${BASE_BRANCH}.$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)

${_auto_merge_failure_marker}" 2>&1 >/dev/null); then
        log "WARNING: Failed to post the required auto-merge-failure marker on PR #${PR_NUMBER}; re-queuing review instead of dispatching dev without rebase context: ${_comment_err}"
        REVIEW_CRASH_RETRY_STATE="pending-review"
        REVIEW_CRASH_RETRY_CAUSE="auto-merge-marker-write-failed"
        if _review_requeue_preflight "$ISSUE_NUMBER" \
            "auto-merge-marker-write-failed" \
            "Auto-merge failed, but the required current-HEAD PR recovery marker could not be persisted; re-queuing review to retry the write before any dev rebase dispatch."; then
          RESULT_PARSED=true
          exit 0
        fi
        exit 1
      fi
      # INV-35: auto-merge-failure is a non-substantive cause; the dev
      # session's code is fine, only the merge step couldn't complete.
      # Routes back through review on the next tick once the rebase lands.
      emit_verdict_trailer "$ISSUE_NUMBER" "$REPO" "failed-non-substantive" "merge-conflict-unresolvable" 2>/dev/null || true
      # [INV-129 [P3]] round=0 second reset channel (see the R3 comment near the AGGREGATE=="pass" branch).
      itp_post_comment "$ISSUE_NUMBER" "$(_review_round_marker "$ISSUE_NUMBER" "$PR_HEAD_SHA" 0)" 2>/dev/null || true

      # Capture stderr so a failed label transition is diagnosable from logs —
      # otherwise the issue would silently stick in `reviewing` and the next
      # dispatcher tick wouldn't re-dispatch dev.
      # [INV-97] single-remove via the unchanged 3-positional verb; the caller-side
      # stderr-capture `if ! _err=$(… 2>&1 >/dev/null)` framing is preserved so the
      # failed-transition diagnostic still lands in the log.
      if ! _edit_err=$(itp_transition_state "$ISSUE_NUMBER" "reviewing" "pending-dev" 2>&1 >/dev/null); then
        log "WARNING: Failed to flip issue #${ISSUE_NUMBER} to pending-dev (issue may stay stuck in reviewing): ${_edit_err}"
      else
        log "Issue #${ISSUE_NUMBER} flipped to pending-dev for rebase re-dispatch (autonomous label retained)."
      fi
    fi
  fi
else
  log "Review FAILED or inconclusive. Sending back to dev."

  # If agent crashed without posting a comment, add a fallback
  if [[ $AGENT_EXIT -ne 0 ]] && [[ -z "$LATEST_COMMENT" ]]; then
    itp_post_comment "$ISSUE_NUMBER" \
      "Review process encountered an error (agent exit code: ${AGENT_EXIT}). Moving back to development for investigation.$(declare -F run_footer >/dev/null 2>&1 && run_footer || true)" 2>/dev/null || true
    # INV-35: agent crash without verdict comment — non-substantive
    # (transport / mid-stream failure, not a code issue identified by the
    # agent). Cause `other` because we don't have a more specific signal.
    emit_verdict_trailer "$ISSUE_NUMBER" "$REPO" "failed-non-substantive" "other" 2>/dev/null || true
    # [INV-129 [P3]] round=0 second reset channel (see the R3 comment near the AGGREGATE=="pass" branch).
    itp_post_comment "$ISSUE_NUMBER" "$(_review_round_marker "$ISSUE_NUMBER" "$PR_HEAD_SHA" 0)" 2>/dev/null || true
  else
    # INV-35: agent posted a verdict comment but the verdict was FAILED
    # (or pattern-matched only fail keywords). This is a substantive
    # finding — agent identified code issues to address.
    #
    # INV-92 (#298): derive the AGGREGATE dev-actionability for the trailer from
    # the SURVIVING AGENT_DEV_ACTIONABLE global (computed in the resolution loop
    # while each `_art_json` was live, BEFORE the per-run artifact dirs were
    # rm -rf'd). Cross-agent aggregate-OR over the agents that voted `fail`: the
    # token is `true` if ANY FAILing agent has ≥1 dev-actionable blocking finding
    # (a dev-resume can still make progress), and `false` ONLY when EVERY FAILing
    # agent classified ALL its blocking findings non-actionable. Fail-open: if no
    # agent voted `fail` (defensive) or no artifact was resolved, the default stays
    # `true` → today's dispatcher behavior (dev-new). A buggy agent cannot forge
    # `true` on a protected-path finding — the aggregate was computed from the
    # schema-validated artifact, not an agent-emitted summary (TOCTOU-safe).
    _AGG_DEV_ACTIONABLE="false"
    _any_fail_seen="false"
    for _i in "${!AGENT_NAMES[@]}"; do
      [[ "${AGENT_VERDICTS[$_i]:-}" == "fail" ]] || continue
      _any_fail_seen="true"
      if [[ "${AGENT_DEV_ACTIONABLE[$_i]:-true}" != "false" ]]; then
        _AGG_DEV_ACTIONABLE="true"
        break
      fi
    done
    # No FAILing agent resolved an artifact (e.g. comment-only fallback) → fail-open.
    [[ "$_any_fail_seen" == "true" ]] || _AGG_DEV_ACTIONABLE="true"
    log "INV-92: aggregate dev-actionable=${_AGG_DEV_ACTIONABLE} for the substantive FAIL trailer (any-fail-seen=${_any_fail_seen})."

    # INV-136 (#488) D4: collect the sorted/unique matched
    # REVIEW_PROTECTED_PATHS pattern(s) across every FAILing agent's
    # AGENT_MATCHED_PATTERNS (a sibling of AGENT_DEV_ACTIONABLE) so the findings
    # comment below can name WHICH pattern forced a finding non-actionable —
    # the dispatcher's own stall comment (lib-dispatch.sh) only ever sees the
    # coarse trailer bit, never the per-finding path. Deliberately INDEPENDENT
    # of the aggregate `_AGG_DEV_ACTIONABLE` derivation above (codex review
    # round-1 finding #2, #488 PR #498): a MIXED failure — one blocking finding
    # forced non-actionable by a protected-path match, plus a second, ordinary
    # actionable finding — has `_AGG_DEV_ACTIONABLE=true` (the aggregate is an
    # OR: "true" iff ANY blocking finding is actionable), but D4's own contract
    # is "whenever the derivation forces ≥1 blocking finding non-actionable",
    # not "whenever EVERY blocking finding was". Gating this on
    # aggregate=false silently dropped the diagnostic for every mixed case.
    _AGG_MATCHED_PATTERNS=""
    _agg_pat_tmp=""
    for _i in "${!AGENT_NAMES[@]}"; do
      [[ "${AGENT_VERDICTS[$_i]:-}" == "fail" ]] || continue
      [[ -n "${AGENT_MATCHED_PATTERNS[$_i]:-}" ]] || continue
      _agg_pat_tmp+="${AGENT_MATCHED_PATTERNS[$_i]}"$'\n'
    done
    if [[ -n "$_agg_pat_tmp" ]]; then
      _AGG_MATCHED_PATTERNS="$(printf '%s' "$_agg_pat_tmp" | sort -u)"
    fi

    # INV-136 (#488) D4: post the machine-readable marker comment NOW (rather
    # than folding it into the already-posted aggregate verdict comment above,
    # or deferring to a later branch that may `exit 0` early, e.g. the
    # round-cap breaker below) — a dedicated, idempotent-per-round comment,
    # mirroring how `emit_verdict_trailer` posts the routing trailer as its
    # own separate comment rather than editing an earlier one. The dispatcher
    # (lib-dispatch.sh) only ever reads the coarse `dev-actionable` trailer
    # bit; this comment is the ONLY place the matched pattern text lives, so
    # the dispatcher's stall notice greps for the `inv92-matched-patterns:`
    # marker across issue comments when it needs to surface it.
    #
    # (codex review round-2, PR #498): the marker embeds `head=${PR_HEAD_SHA}`
    # so a LATER dispatcher read can bind it to the head under review at read
    # time (`_inv92_matched_patterns <issue> <head>`, lib-dispatch.sh) instead
    # of blindly taking the newest issue-wide marker. Without the head field, a
    # marker posted on round N (protected-path match) would be misattributed
    # to a LATER round N+1 whose own `dev-actionable=false` came from a
    # DIFFERENT, non-protected-path cause (e.g. the agent self-reported
    # `false`) — the dispatcher would name a stale, unrelated pattern instead
    # of falling back to the generic wording. An empty/unresolved
    # `PR_HEAD_SHA` renders as the literal `unknown` (never an empty field),
    # mirroring `_review_round_marker`'s own placeholder rationale.
    if [[ -n "$_AGG_MATCHED_PATTERNS" ]]; then
      # Read line-by-line into an array — NEVER word-split the raw string
      # (an unquoted expansion would pathname-expand a glob pattern like
      # `.github/workflows/**` against this checkout's real filesystem).
      _agg_pat_arr=()
      while IFS= read -r _agg_pat_line; do
        [[ -n "$_agg_pat_line" ]] && _agg_pat_arr+=("$_agg_pat_line")
      done <<<"$_AGG_MATCHED_PATTERNS"
      _agg_pat_oneline="${_agg_pat_arr[*]}"
      _agg_pat_list_md=""
      for _agg_pat_line in "${_agg_pat_arr[@]}"; do
        _agg_pat_list_md+="\`${_agg_pat_line}\`, "
      done
      _agg_pat_list_md="${_agg_pat_list_md%, }"
      # The lead sentence depends on the AGGREGATE outcome (which the matched
      # patterns above no longer gate on): when aggregate=false EVERY blocking
      # finding is non-actionable (the escalation-to-stalled case, [INV-92]
      # Branch B′); when aggregate=true this is the MIXED case — at least one
      # OTHER blocking finding is still actionable, so a dev-new IS dispatched,
      # and the wording must not claim the whole FAIL is unactionable.
      if [[ "$_AGG_DEV_ACTIONABLE" == "false" ]]; then
        _agg_pat_lead="This substantive FAIL was classified **not dev-agent-actionable** ([INV-92]/[INV-136]): every blocking finding either matched a \`REVIEW_PROTECTED_PATHS\` pattern or was self-reported non-actionable by the agent."
      else
        _agg_pat_lead="This substantive FAIL includes at least one blocking finding matched against a \`REVIEW_PROTECTED_PATHS\` pattern ([INV-92]/[INV-136]); the dev agent will still be re-dispatched for the remaining actionable finding(s), but cannot resolve this one."
      fi
      itp_post_comment "$ISSUE_NUMBER" \
        "${_agg_pat_lead} Matched protected-path pattern(s): ${_agg_pat_list_md}. If the dev agent's token can actually edit these paths in this deployment, adjust the \`REVIEW_PROTECTED_PATHS\` conf lever (or, for \`.github/workflows/**\` specifically under \`GH_AUTH_MODE=app\`, add \`workflows\` to \`AGENT_TOKEN_PERMISSIONS\` so the capability-aware default applies).
<!-- inv92-matched-patterns: head=${PR_HEAD_SHA:-unknown} ${_agg_pat_oneline} -->" 2>/dev/null || true
    fi

    # -----------------------------------------------------------------------
    # [#449] INV-127: review-round-cap escalation breaker.
    # -----------------------------------------------------------------------
    # A NEW, independent breaker (does not touch INV-105's or INV-122's own
    # fingerprint/trigger) — halts re-dispatch once R1's severity-ratchet
    # floor (P0/P1) is STILL failing after too many rounds, on a substantive
    # FAIL where the dev agent DID push new commits (INV-105's dev-side
    # zero-commit-inaction fingerprint would not catch this; INV-122's
    # same-HEAD E2E-gate fingerprint would not either — this is a review-side
    # divergent-findings signal). Runs BEFORE this round's `emit_verdict_trailer
    # "failed-substantive"` call below — mirroring INV-122's insertion shape
    # relative to its own E2E_GATE=="fail" branch.
    #
    # Gated on `$AGGREGATE == "fail"` — this substantive sub-path is ALSO
    # reached by `all-unavailable` with AGENT_EXIT=0 (every agent exited
    # clean but posted no verdict at all — no findings text, no severity to
    # score, no evidence the ratchet's floor is "still failing"). Only a
    # genuine deciding FAIL (a real P0/P1 finding, per R1's filter) counts
    # toward the round cap; per the issue's own R2 spec, only
    # `failed-substantive` rounds count and `failed-non-substantive` is out
    # of scope (already governed by REVIEW_RETRY_LIMIT). The entire breaker —
    # counter read, trip decision, and marker persistence — is skipped
    # wholesale for a non-`fail` aggregate.
    #
    # [P1] #2 (#449 codex review round 4): ALSO requires
    # `_AGGREGATE_SUBSTANTIVE_FAIL == true` (computed right after AGGREGATE,
    # lib-review-aggregate.sh::_aggregate_has_substantive_fail). A `fail`
    # produced entirely by INV-48 timeout vetoes (no agent posted findings
    # text — nothing for the severity ratchet to score) is not evidence the
    # P0/P1 floor is "still failing"; without this, a run of transient
    # per-agent timeouts could advance the SAME head-agnostic counter this
    # breaker uses and eventually stall a PR no review agent ever actually
    # found a live P0/P1 in.
    #
    # [P1] (#449 codex review round 7; R5 re-documented by issue #475,
    # INV-129): ALSO requires `_AGGREGATE_HAS_P0P1_FAIL == true`
    # (lib-review-aggregate.sh::_aggregate_has_p0p1_fail), byte-identical to
    # the #449-era gate. `_AGGREGATE_SUBSTANTIVE_FAIL` alone only confirms a
    # REAL (non-timeout) fail survived the severity filter at THIS round's
    # floor — a P2 finding survives as `fail` at rounds 1-4. At the time this
    # gate was written, R1's `review-round-counter` was head-SCOPED (reset to
    # 1 on every new push), so a PR surfacing only P2 findings across a run
    # of new heads (this breaker's own head-agnostic, new-head-every-round
    # motivating scenario) would keep re-entering the round 1-4 floor and
    # never actually have a live P0/P1, yet would still advance and
    # eventually trip THIS counter without the narrower check. Under INV-129
    # the round counter is itself head-agnostic, so that exact scenario now
    # gets demoted to `pass` by the severity ratchet at round 5+ before ever
    # reaching this `if` as a `fail` — this check is harmless defense-in-depth
    # now, not the load-bearing fix it originally was; see the R5 comment
    # above `_AGGREGATE_HAS_P0P1_FAIL`'s computation for the full account.
    if [[ "$AGGREGATE" == "fail" ]] && [[ "$_AGGREGATE_SUBSTANTIVE_FAIL" == "true" ]] \
       && [[ "$_AGGREGATE_HAS_CAP_FAIL" == "true" ]]; then
      _rc_already_stalled=$(itp_read_task "$ISSUE_NUMBER" labels \
        | jq -r '.labels | any(. == "stalled")' 2>/dev/null || echo "false")

      # [P1] #1 (#449 review round 5): if a SIBLING breaker (INV-105/INV-122)
      # has ALREADY moved this issue to `stalled` since this review run
      # started, do not merely skip the trip REPORT below — short-circuit the
      # ENTIRE ordinary failed-substantive routing (marker persist,
      # `emit_verdict_trailer`, `submit_request_changes`, and critically
      # `itp_transition_state "reviewing" "pending-dev"`). Falling through to
      # that routing (the pre-fix behavior) would clobber the sibling
      # breaker's stall with a COMPETING pending-dev flip, silently re-arming
      # the very loop the other breaker just halted — the issue would bounce
      # `stalled` -> `pending-dev` on the next label read despite an operator
      # never having removed `stalled`. Exiting here (RESULT_PARSED=true, no
      # transition call at all) leaves the sibling's `stalled` label as the
      # sole, uncontested terminal state — same "respect an existing halt"
      # contract [INV-127]'s own trip branch already applies to itself.
      if [[ "$_rc_already_stalled" == "true" ]]; then
        log "[#449] INV-127: issue #${ISSUE_NUMBER} is already stalled (tripped by a sibling breaker) — skipping the round-cap counter AND the ordinary failed-substantive routing to avoid a competing pending-dev flip."
        RESULT_PARSED=true
        log "Review complete."
        exit 0
      fi

      # [P1] #3 (#449 review): cutoff-then-scan, mirroring [INV-05]'s
      # "Marking as stalled" cutoff convention (lib-dispatch.sh's
      # count_retries family). Without a cutoff, `_review_cap_next_count`
      # always increments the LATEST marker ever posted — including the
      # marker embedded in a PAST trip's own report comment — so after an
      # operator removes `stalled` to resume (this breaker's own documented
      # "removal re-arms the pipeline" contract), the very next
      # failed-substantive round reads that old trip-report marker back,
      # computes round=(threshold+1), and immediately re-trips before a
      # fresh series can ever accumulate. Delegated to
      # `_review_cap_prior_marker` (lib-review-cap.sh) — a pure function over
      # the full comments JSON — so the cutoff-then-scan behavior is
      # fixture-testable, not just wiring-greppable (see its own doc comment
      # for the two-step algorithm and the authenticity/type guards).
      _rc_comments_json=$(itp_list_comments "$ISSUE_NUMBER" 2>/dev/null || echo "[]")
      _rc_prior_marker=$(_review_cap_prior_marker "$_rc_comments_json")
      _rc_next_count=$(_review_cap_next_count "$_rc_prior_marker")
      _rc_threshold=$(_review_cap_threshold)
      _rc_marker=$(_review_cap_marker "$ISSUE_NUMBER" "$PR_HEAD_SHA" "$_rc_next_count")

      # `_rc_already_stalled` is guaranteed "false" here (the check above
      # already exited on "true") — the trip decision below is now a plain
      # threshold compare, unchanged from the issue's own R2 spec.
      if [[ "$_rc_next_count" -ge "$_rc_threshold" ]]; then
        log "[#449] INV-127 review-round-cap breaker TRIPPED: round=${_rc_next_count} (threshold=${_rc_threshold}) — the severity ratchet's own P0/P1 floor is still failing; halting re-dispatch, transitioning to stalled."
        # Transition FIRST, atomically — mirrors INV-105/INV-122's TOCTOU fix (a
        # failed transition aborts under set -euo pipefail BEFORE RESULT_PARSED
        # is set, so the crash-cleanup EXIT trap correctly treats it as a
        # genuine crash rather than masking a landed stall).
        itp_transition_state "$ISSUE_NUMBER" "reviewing" "stalled"
        # Set RESULT_PARSED=true IMMEDIATELY after the transition lands, BEFORE
        # the report post — a transient failure in the report post must not
        # make the crash-cleanup EXIT trap re-add pending-dev on top of an
        # already-landed stall.
        RESULT_PARSED=true
        itp_post_comment "$ISSUE_NUMBER" "$(cat <<ROUNDCAPREPORT
${_rc_marker}
## ⛔ Review-round-cap circuit-breaker tripped — halting repeated re-dispatch (\`reason=review-round-cap\`, [#449])

This PR has reached **${_rc_next_count}** consecutive \`failed-substantive\`
review rounds (>= threshold ${_rc_threshold}) and the review still finds a
blocking finding at the configured terminal floor ($(_review_blocking_severity 5)), which always
blocks at any round. Every fix so far has legitimately created the surface
for the next finding without the review converging.

**Dispatcher actions taken** (this loop is now HALTED):
- Transitioned the issue to \`stalled\` (autonomy halted; \`autonomous\` is
  retained) — REMOVING the \`stalled\` label is the operator's explicit
  opt-in to resume.
- Posted this one-time report.

**Evidence**
- PR: #${PR_NUMBER:-<none>}
- Current PR head: \`${PR_HEAD_SHA:-<unknown>}\`
- Consecutive failed-substantive rounds: **${_rc_next_count}**
- Still-open blocking findings: see the latest \`Review findings:\` comment
  on this issue.

**Human action needed** — review the accumulated findings directly, then
either fix the remaining P0/P1 issue(s) yourself or push a targeted commit,
and REMOVE the \`stalled\` label (the \`autonomous\` label is retained;
removal re-arms the pipeline).
$(resolve_escalation_mention "$ISSUE_NUMBER" "$PR_NUMBER")
ROUNDCAPREPORT
)" 2>/dev/null || true
        log "Issue #${ISSUE_NUMBER} moved to stalled (INV-127 review-round-cap breaker)."
        log "Review complete."
        exit 0
      fi

      # Non-trip fall-through: embed the marker in the ordinary FAIL comment so
      # the counter persists every round (mirrors INV-122's "computed and
      # posted on EVERY round" fix — the very first failure must leave a marker
      # for the next round to find, or the counter can never advance). Reached
      # only on a genuine deciding FAIL (this whole block is gated on
      # `$AGGREGATE == "fail"`), so `_rc_marker` is always non-empty here.
      itp_post_comment "$ISSUE_NUMBER" "${_rc_marker}" 2>/dev/null || true
    fi

    emit_verdict_trailer "$ISSUE_NUMBER" "$REPO" "failed-substantive" "" "$_AGG_DEV_ACTIONABLE" 2>/dev/null || true

    # INV-52: assert the blocking verdict on the PR's GitHub-native state so
    # `reviewDecision` becomes CHANGES_REQUESTED — authoritative for humans,
    # branch protection, the dispatcher, and the dev-resume agent. The helper
    # is best-effort (always returns 0); `|| log` is belt-and-suspenders so a
    # future non-zero return can never trip `set -e` and strand the issue.
    # Only the SUBSTANTIVE sub-path requests changes; the crash-without-verdict
    # sub-path above is a transport failure, not a dev-actionable finding.
    if [[ -n "${PR_NUMBER:-}" ]]; then
      submit_request_changes "$PR_NUMBER" \
        "Review reached a blocking FAIL verdict — see the \`Review findings:\` comment on issue #${ISSUE_NUMBER} for the full list of blocking findings and remediation steps. This PR is sent back to development; reviewDecision is set to CHANGES_REQUESTED until the findings are addressed and a new review passes (INV-52)." \
        || log "WARNING: submit_request_changes returned non-zero (unexpected — helper is best-effort); continuing the FAIL route."
    fi
  fi

  itp_transition_state "$ISSUE_NUMBER" "reviewing" "pending-dev" 2>/dev/null || true

  log "Issue #${ISSUE_NUMBER} moved to pending-dev."
fi

RESULT_PARSED=true
log "Review complete."
exit 0
