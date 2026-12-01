# Test cases: workflow hooks under macOS's /bin/bash 3.2

Issue #575, [INV-154](../pipeline/invariants.md). Test files:
`tests/unit/test-hooks-bash32.sh` (host bash in the unit suite; bash 3.2 in CI)
and the CI runner `tests/e2e/run-hooks-bash32.sh`.

**Fixture**: a repository on `feat/x` whose `origin` is this project's URL,
plus two repositories whose `origin` is the same project spelled with a `..`
segment, and its wiki. "allow" = hook exit 0, "block" = exit 2. Every runtime
case also fails if stderr carries a bash interpreter error (`syntax error`,
`bad substitution`, `invalid option`, `unbound variable`, …).

| ID | Cases | Expected |
|---|---|---|
| TC-B32-001 | Static guard over `skills/autonomous-common/hooks/*.sh` and `scripts/session-knowledge.sh`: extglob groups (`+(…)`, `@(…)`, `!(…)`, `?(…)`, `*(…)`) in a file without `shopt -s extglob`, `${v,,}` / `${v^^}`, `local/declare -n/-A/-l/-u/-g`, `mapfile` / `readarray`, negative subscripts, `${v~~}`, negative substring lengths, `[[ -v` / `[ -v` / `test -v`, `read -N` / fractional `read -t`, `wait -n`, `${v@Q}`, `{fd}>`, `$'\u…'`, globstar, `%(…)T`, `BASHPID` / `EPOCH*`. Self-check: each of 14 bash-4 fixture lines is reported (compared by line number); bash-3.2 equivalents, comments, `case … mapfile|readarray)` patterns, and a file that enables extglob are not | no findings in the hooks |
| TC-B32-002 | Every hook file passes `bash -n`; every payload hook with `ls` and with `git push origin main` | rc 0 or 2, no interpreter error |
| TC-B32-003 | `block-push-to-main.sh`: `ls`; `git push origin main`; `git push origin feat/x`; `git push`; `(cd <repo> && git push origin main)`; `git status \|\| git push origin feat/x`; `git -c USER.NAME=x push origin feat/x`; `git -c Core.HooksPath=/x push origin feat/x`; `git -C <dots-repo> push origin main`; `git -C <wiki-repo> push origin main`; `git push` with `push.default=UPSTREAM` | 0, 2, 0, 0, 2, 0, 0, 2, 2, 0, 2 |
| TC-B32-004 | `canonical_remote_url` on SSH `host:path` and `host:/path`, numeric-looking path `host:123abc/r`, `host:port`, `host:`, `ssh://…:22/…`, `ssh://host:/…`, IPv6 `[::1]:2222` and `[::1]`, `[::1]:` with an empty port, upper-case host/path with credentials and a trailing dot, `..` segments, `..` above the root | the bash-5 results from main |
| TC-B32-005 | `parse_edit_file_operations` / `parse_edit_file_paths` under `set -u` on an `apply_patch` with a repeated operation and a repeated path | duplicates collapse, first-seen order kept |
| TC-B32-006 | `state-manager.sh mark code-simplifier` with two staged files, one with a space | state file lists both |

**CI lane** (`run-hooks-bash32.sh`, job `Hermetic / Hooks under bash 3.2`,
inside the digest-pinned `bash:3.2` image with `/bin/bash` pointed at its bash
3.2, a no-op `gh` on PATH, at most 4 suites at a time): this file with
`REQUIRE_BASH32=1` (fails if the image is not bash 3.2) and the hook suites
`test-block-push-regex`, `test-block-push-nested-shell`,
`test-block-push-target-context`, `test-block-commit-outside-worktree`
(including ANSI-C `$'\u006f'`), `test-is-git-command-non-executable-regions`,
`test-hook-edit-paths`, `test-hook-exit-code`,
`test-hook-state-manager-command`, `test-is-git-command`,
`test-is-git-command-quote-strip`, `test-install-git-pre-push`,
`test-state-manager-bsd-date-tz`, `test-pr-review-bypass`,
`test-verify-completion-pagination`, `test-session-knowledge`. bash 3.2 is 2–3×
slower, so `HOOK_BUDGET_SCALE=3` scales the 2–5 s budgets of the regex,
nested-shell and non-executable-region suites; they still fail on a hang.
With busybox awk (the image default) the large-input cases are quadratic
under any bash, so the lane installs gawk. Under bash 3.2 the regex suite's
TC-BP-38 / TC-BP-55 / TC-BP-60 (13–40 KB heredocs) also caught a real slowdown:
a 20 KB heredoc took 69 s in `block-push-to-main.sh` (`${v//x/ }` is quadratic
on bash 3.2) and takes 0.4 s after the fix.

Against the hooks before this change, under bash 3.2, `test-hooks-bash32.sh`
fails 31 of 78 checks (the first is the `lib-push.sh:3720` parse error), and
`test-block-push-target-context` (67), `test-hook-edit-paths` (10),
`test-hook-state-manager-command` (8), `test-state-manager-bsd-date-tz` (3),
`test-block-commit-outside-worktree` (2) and `test-pr-review-bypass` (2) fail;
`test-block-push-regex` also allowed a `..`-spelled trunk push. With the fix:
`HOOKS-BASH32-SUMMARY pass=16 fail=0`.
