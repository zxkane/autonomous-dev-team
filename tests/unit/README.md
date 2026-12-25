# tests/unit/ — isolation contract

Every `test-*.sh` file in this directory can run **concurrently** with any other
file here, via `tests/run-unit-tests.sh` (bounded `xargs -P` worker pool; see that
script's header for `UNIT_TEST_DIR`/`UNIT_TEST_JOBS`). Both CI and local full-suite
verification use this runner. Legacy serial for-loops also still work.

## Rules for new tests

- **Namespaced paths only.** Any file the test creates outside its own directory
  must live under a fresh `mktemp` / `mktemp -d`, or be suffixed with `$$` (the
  test's own PID). Never write to a fixed literal path like `/tmp/foo.txt` — a
  concurrently-running sibling could read, write, or delete the same path.
- **Pipeline state lives under the test's own temp dir, and is removed.**
  Unit tests must not leave `autonomous-*` entries in `$HOME/.local/state`.
  `tests/run-unit-tests.sh` gives every test file a fresh empty `HOME` below its
  `RUN_DIR` and unsets `ADT_STATE_ROOT`, `AUTONOMOUS_PID_DIR`,
  `AUTONOMOUS_METRICS_DIR`, `AUTONOMOUS_RUN_DIR_BASE`,
  `AUTONOMOUS_ACCOUNTING_DIR`, `XDG_STATE_HOME`, and `XDG_RUNTIME_DIR`. After
  the file exits, the runner's **state-leak check** fails it when any
  `autonomous-*` entry remains below that `HOME`'s `.local/state`, even if the
  test itself exited 0, and prints the entry names. A test must behave the same
  way when run directly with `bash tests/unit/<file>`: source
  `tests/unit/lib-state-isolation.sh` with the test's own `mktemp -d` directory
  (or export those variables itself) and remove that directory from its EXIT
  trap. A `$$` suffix is not enough for pipeline state: it leaves a new
  `autonomous-*` directory on every run, which the lane GC then scans as a
  project.
- **No repo-level shared state.** Don't write to a tracked file in the repo tree,
  bind a fixed port, or otherwise touch anything another test might also touch.
- **`pgrep -f` / `pkill -f` patterns must be scoped to your own fixture.** Anchor
  the match pattern on your test's own `mktemp` path (project dir, PID file path,
  etc.) — never a bare command name or a pattern broad enough to match a sibling
  test's spawned fake/sleep processes.
- **Broad globs are a hazard even without a literal path.** A `for f in
  /tmp/agent-*-issue-1.log` or similar host-wide glob can pick up a sibling's file.
  Prefer a `$$`-scoped or `mktemp`-scoped selector instead of a plain wildcard.

## If a test genuinely cannot be made host-safe

Add it to the `SERIAL_TESTS` array at the top of `tests/run-unit-tests.sh` with a
one-line reason comment. It will run alone, after the parallel wave — never
concurrently with anything else. This should be rare: prefer fixing the test to
use a namespaced path. A `SERIAL_TESTS` entry is the exception, not the default.

See the #373 isolation audit in that issue's PR description for the full sweep of
the existing 167-file suite and the reasoning behind each disposition.
