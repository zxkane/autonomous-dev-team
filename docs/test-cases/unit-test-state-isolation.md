# Unit-test state isolation — test cases

Issue: #609. The runner (`tests/run-unit-tests.sh`) gives every test file its
own empty `HOME` and fails it when it leaves an `autonomous-*` entry in that
`HOME`'s `.local/state`. Tests that drive the real wrappers or source the real
libraries redirect their state directories into their own temporary directory.

Automated cases TC-TSTATE-001..006 live in `tests/unit/test-run-unit-tests.sh`.
TC-TSTATE-007 is the direct-run acceptance sweep recorded in the PR.

| ID | Scenario | Expected result |
|----|----------|-----------------|
| TC-TSTATE-001 | A fixture test exits 0 after creating `$HOME/.local/state/autonomous-x`. | Runner prints `FAIL <file>`, prints `autonomous-x`, summary is `pass=0 fail=1`, runner exits non-zero. This case fails against the pre-#609 runner, which reports PASS. |
| TC-TSTATE-002 | A fixture test creates only `$HOME/.local/state/not-autonomous` and exits 0. | Runner prints `PASS <file>`, summary is `pass=1 fail=0`, runner exits 0. |
| TC-TSTATE-003 | Two fixture tests run concurrently and each records `$HOME`. | The two recorded values differ, and neither is the caller's `HOME`. |
| TC-TSTATE-004 | The runner executes a fixture directory with the caller's `HOME` pointed at a temporary directory. | The temporary `HOME` is still empty after the runner returns. The clean fixture writes `$HOME/.local/state/not-autonomous`, so the case fails if the runner or a test ignores the per-test `HOME`; comparing the caller shell's `HOME` variable cannot detect that. |
| TC-TSTATE-005 | A fixture test runs `python3 -m site --user-base`; compare with the same command outside the runner. | Both paths are identical, so pip user-site packages (for example `jsonschema`) remain importable with the per-test `HOME`. |
| TC-TSTATE-006 | The caller exports all seven state variables (`ADT_STATE_ROOT`, `AUTONOMOUS_PID_DIR`, `AUTONOMOUS_METRICS_DIR`, `AUTONOMOUS_RUN_DIR_BASE`, `AUTONOMOUS_ACCOUNTING_DIR`, `XDG_STATE_HOME`, `XDG_RUNTIME_DIR`) to a sentinel path; a fixture test reports whether each is set. | All seven are unset inside the test. |
| TC-TSTATE-007 | Each affected test file is run directly with `env -i HOME=<fresh> PATH=<caller PATH> bash tests/unit/<file>`: the 18 files named in the issue, plus the lane-GC wrappers/tests the runner reports (`test-lane-gc-p4-gc.sh`, `test-lane-gc-p5-guardian-e2e.sh`, `test-lane-gc-p6-gate-e2e.sh`, `test-lane-gc-p6-gate.sh`, `test-lane-gc-p8-enforcement.sh`). | Every file exits 0 and leaves no `autonomous-*` entry in `$HOME/.local/state`. |
| TC-TSTATE-008 | Inspect the diff for the PR. | No script under `skills/` changes its default state directory. |