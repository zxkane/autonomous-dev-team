# Design: unit-test state isolation (#609)

## Problem

Unit tests drive the real dispatcher wrappers and libraries. Those libraries
resolve state directories from `ADT_STATE_ROOT`, `AUTONOMOUS_PID_DIR`,
`AUTONOMOUS_METRICS_DIR`, `AUTONOMOUS_RUN_DIR_BASE`,
`AUTONOMOUS_ACCOUNTING_DIR`, `XDG_STATE_HOME`, and `XDG_RUNTIME_DIR`, falling
back to `$HOME/.local/state`. On a host that also runs the dispatcher, the lane
GC scans the resulting `autonomous-*` directories as if they were projects.

## Approach

**Runner enforcement.** `tests/run-unit-tests.sh` creates a per-test empty
`HOME` at `$RUN_DIR/home/<test-file>`, invokes the test through `env -u` for the
seven state variables, and sets `PYTHONUSERBASE` to the caller's
`python3 -m site --user-base` so pip user-site packages remain importable. After
the test exits, the runner looks for `autonomous-*` entries below
`$HOME/.local/state`. Any entry makes the file FAIL, and the entry names are
printed, even when the test exited 0.

**Test-side isolation.** A test must also be clean when run directly with
`bash tests/unit/<file>`. Each affected test sources
`tests/unit/lib-state-isolation.sh` with a `mktemp -d` directory. The helper
redirects the state-dir variables below that directory and unsets
`XDG_RUNTIME_DIR`; the test's existing EXIT trap removes the directory.
`test-agent-wrapper-scope-e2e.sh` sources the helper the same way: its wrapped
e2e then falls back to the normal `XDG_RUNTIME_DIR` default
(`/run/user/<uid>`), so the real-user-manager scope cases run exactly as they
do under the runner.

**No production change.** No script under `skills/` changes its default state
directory. The lane GC, the enforcement switch (#384), and the cleanup of
existing host directories are out of scope.

## Verification

- Meta-tests TC-TSTATE-001..006 in `tests/unit/test-run-unit-tests.sh`.
- Direct-run sweep of the 18 affected files with a fresh empty `HOME`
  (TC-TSTATE-007), recorded in the PR.
- Full CI "Run all unit tests" with the check active.