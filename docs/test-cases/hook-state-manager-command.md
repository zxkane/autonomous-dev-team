# Test cases: runnable state-manager command in hook messages

Issue #570. Test file: `tests/unit/test-hook-state-manager-command.sh`.

**Fixture**: a consumer project at a path containing a space and a quote
(`consumer project's`), with `hooks/` as an untracked copy in the main
checkout and a linked worktree `.worktrees/feat-x` on `feat/x` that has no
`hooks/` and its own HEAD commit. Every hook runs from `.worktrees/feat-x/src`.

## TC-SMC-01 — printed command is the quoted absolute path

For each hook below, the `state-manager.sh … mark <action>` command in its
message equals `printf %q <project>/hooks/state-manager.sh` followed by
`mark <action>`.

| Hook | Trigger | Output | Exit | Action |
|---|---|---|---|---|
| `check-pr-review.sh` | `git push -u origin feat/x` | stderr | 2 | `pr-review` |
| `check-code-simplifier.sh` | `git commit` with staged `src/a.ts` | stderr | 2 | `code-simplifier` |
| `check-unit-tests.sh` | same | stderr | 0 | `unit-tests` |
| `check-design-canvas.sh` | same, branch `feat/x`, no design doc | stderr | 0 | `design-canvas` |
| `check-test-plan.sh` | `Write` of a new `src/new.ts` | stderr | 0 | `test-plan` |
| `verify-completion.sh` | stubbed `gh`: CI green, E2E check failing | stderr | 2 | `e2e-tests` |
| `post-git-push.sh` | successful push | stdout JSON `additionalContext` | 0 | `e2e-tests` |

## TC-SMC-02 — printed command runs from the worktree and marks its HEAD

Running the printed command with `bash -c` from the worktree subdirectory exits
0; `state-manager.sh check <action>` then passes from the worktree and fails
from the main checkout.

## TC-SMC-03 — the blocked push passes after the printed mark

After TC-SMC-02 for `pr-review`, `check-pr-review.sh` exits 0 for the same push.

## TC-SMC-04 — no relative command in hook sources

`grep 'hooks/state-manager\.sh mark' skills/autonomous-common/hooks/*.sh` finds
nothing.

All cases fail against the hooks at `1353fc6` (the command printed there is
`hooks/state-manager.sh mark <action>`, which exits 127 from the worktree).
