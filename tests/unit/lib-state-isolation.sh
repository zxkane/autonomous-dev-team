#!/bin/bash
# tests/unit/lib-state-isolation.sh — per-test pipeline state isolation (#609).
#
# Source this from a test file, after creating its own temp dir:
#
#   source "$SCRIPT_DIR/lib-state-isolation.sh" "$TMPDIR"
#
# It redirects the six state-dir variables the dispatcher libraries read below
# the given temp dir and unsets XDG_RUNTIME_DIR, so a direct
# `bash tests/unit/<file>` run leaves nothing in $HOME/.local/state and uses
# the same lane backend defaults as tests/run-unit-tests.sh (which also unsets
# it). The caller's EXIT trap must remove the temp dir; this helper
# deliberately installs no trap of its own so it cannot clobber a test's
# existing cleanup.

_tstate_root="$1"

export ADT_STATE_ROOT="$_tstate_root/state"
export AUTONOMOUS_PID_DIR="$_tstate_root/pids"
export AUTONOMOUS_METRICS_DIR="$_tstate_root/metrics"
export AUTONOMOUS_RUN_DIR_BASE="$_tstate_root/runs"
export AUTONOMOUS_ACCOUNTING_DIR="$_tstate_root/accounting"
export XDG_STATE_HOME="$_tstate_root/xdg-state"

mkdir -p "$ADT_STATE_ROOT" "$AUTONOMOUS_PID_DIR" "$AUTONOMOUS_METRICS_DIR" \
  "$AUTONOMOUS_RUN_DIR_BASE" "$AUTONOMOUS_ACCOUNTING_DIR" "$XDG_STATE_HOME"

# Do not force a private runtime dir: lib-lane's backend selection would
# change (e.g. from systemd-scope to pgid), making direct runs behave
# differently from the runner, which unsets this too.
unset XDG_RUNTIME_DIR

unset _tstate_root