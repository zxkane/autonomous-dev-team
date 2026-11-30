# Test cases: repository-dependent push destinations (Layer-1 trunk protection)

Issue #569, [INV-152](../pipeline/invariants.md). Test file:
`tests/unit/test-block-push-target-context.sh`. The existing
`tests/unit/test-block-push-regex.sh` (410 assertions) stays green unchanged.

**Fixture**: a repository on `main` with `origin` set, and a linked worktree
`.worktrees/feat-x` on `feat/x` whose upstream is `origin/feat/x`. The project
anchor (`CLAUDE_PROJECT_DIR`) is the main checkout. "allow" = hook exit 0,
"block" = exit 2.

| ID | Cases | Expected |
|---|---|---|
| TC-PTC-01 | From main: refspec-less / `HEAD` push into the feature worktree via `git -C`, `cd … &&`, piped, `; echo`, subshell, chained `cd`, chained `-C` | allow |
| TC-PTC-02 | From the feature worktree: the same forms aimed at the main checkout; bare `git push -q` from main | block |
| TC-PTC-03 | A `cd` that may fail or be skipped (`;`, `\|\|` before it, pipeline, list end, subshell exit) | block; `(cd <main>) && git push` from feat/x allows |
| TC-PTC-04 | Dynamic `cd` / `-C`, `pushd`, missing dir, bare `cd`, `env -C`, `GIT_DIR=`, `--git-dir=`, `-c`, a branch switch before the push, `cd` inside a loop or function | block |
| TC-PTC-05 | Explicit feature destinations (`checkout -b` then named push, add/commit/rebase then push, `HEAD:refs/heads/feat/x`, loop without `cd`) | allow; `cd "$WT" && git push origin feat/x` blocks (directory unknown) |
| TC-PTC-06 | `+main`, `+refs/heads/main`, `HEAD`, `@`, `+HEAD`, `:`, `+:`, full-heads wildcards, `feat/x:refs/heads/ma*`, `--branches`, an unquoted `refs/heads/feat/*` wildcard or `ma?n` (shell may expand them) | block; a quoted `'refs/heads/feat/*:…'` and a negative refspec allow |
| TC-PTC-07 | Upstream `main` under default `push.default` | allow |
| TC-PTC-07 | `push.default=upstream` / `matching`, `remote.origin.push`, `remote.origin.mirror`, `git config remote.… && git push` | block; explicit `feat/x:feat/x` allows |
| TC-PTC-08 | Detached HEAD: `git push`, `git push origin HEAD` | block; `HEAD:refs/heads/feat/x` allows |
| TC-PTC-09 | `cd X && git push \|\| git push`, `cd X && git status \|\| git push`, `cd / && … \|\| git push`, a `case` pattern inside a subshell | block |
| TC-PTC-10 | `git -c remote.origin.push=…`, `GIT_CONFIG_COUNT=…`, `git -c push.default=upstream`, `HOME=…` on the push | block |
| TC-PTC-11 | Quoted / escaped / dynamic `cd` and `git`, loops inside `{ }` and `if`, `eval`, `export` / `set -a` / `declare -x` / bare `GIT_DIR=`, `source` | block |
| TC-PTC-12 | `heads/main`, `feat/x:heads/main`, `--mir`, `--bran` | block; `-uf`, `--force-with-lease=…` allow |
| TC-PTC-13 | Session cwd is a symlink into another worktree: `cd .. && git push`; relative `cd` with `CDPATH` set | block; `git push origin HEAD` there allows |
| TC-PTC-14 | `checkout -b` / `switch -c` then `push -u origin HEAD`, `config user.email`, `remote -v`, `submodule update`, `printf %s cd`, `symbolic-ref --short HEAD`, `config --get`, `npm test`, `FOO=1 make` before the push | allow; `checkout -b main`, a `checkout -b` that may not have run, a `remote.*` config write block; from a directory outside every repository a refspec-less push (and one after `cp -r …/.git` into it) blocks, a named source allows (skipped when the temp root has a `.git` above it) |
| TC-PTC-15 | 30 distinct `cd` targets before a push | block within 5 s |
| TC-PTC-16 | A remote whose second push URL is the project; a `pushInsteadOf` rewrite of a literal decoy URL; a push to a URL that is the anchor's own second push URL; `--push-opt ext origin main` with an external remote `ext` | block; an unrelated remote allows, a mixed URL set allows when the project URL is in `PUSH_ALLOWED_REMOTE_URLS`, `--` and `-o<value>` allow |
| TC-PTC-17 | `cd <main> && false && cd <wt> && true \|\| git push`, the same ending in `; git push` | block |
| TC-PTC-18 | A `checkout -b` branch used for a push in another directory (`git -C <wt> checkout -b …` then push in main, `checkout -b` then `cd` / `-C` / subshell to main), and with `includeIf.onbranch:` configured | block; `checkout -b feat/y && git push -u origin HEAD` allows |
| TC-PTC-19 | Session cwd is a symlink into a subdirectory of the main checkout: `git push`, `git push origin HEAD`; `cd <link> && git push` from the worktree | block |
| TC-PTC-20 | `push.default=upstream` with `GIT_CONFIG=/dev/null` in the hook's environment | block |
| TC-PTC-21 | git run through `timeout` / `env` / `nice` / `nohup` / `stdbuf` / `time` / `xargs`; `time cd`; loops whose keyword sits in a push segment; `git -c core.fsmonitor=…`; `stash branch`; `remote -v set-url`; `set -P`; `printf -v`; `env -u HOME` / `--ignore-environment` on the push | block; `git -c color.ui=… status`, `stash list`, `timeout 60 npm test` before the push allow |
| TC-PTC-22 | `parse_push_target_refspec` called directly under `set -eu` | completes and prints the destination |
| TC-PTC-23 | Quoted `GIT_DIR="…"` / `GIT_CONFIG_*="…"` / `HOME="…"` prefixes, `GIT_SSH_COMMAND` running git, `--upload-pack`, `ls-remote -u`, `grep -O`, `submodule foreach`, `rebase -x`, `bash -c "git checkout main"`, `sh -c 'git switch main'`, `> .git/HEAD`, `timeout 9 $G checkout`, `/usr/bin/git checkout`, `export GIT_DIR=…` | block; `GIT_TERMINAL_PROMPT=0`, `GIT_TRACE=1`, `export CI=true`, `GIT_SSH_COMMAND="ssh -i k"`, `git fetch`, `bash -c "echo hi"`, `--no-tags`, `-c color.ui=never` on the push allow |
| TC-PTC-26 | `--upload-pack='…'`, `--upload=`, `--upload-pa=`, `grep -O'…'`, `grep --open=`, `>.git/HEAD`, `1>.git/HEAD`, `cd .git && … > HEAD` | block; `git grep -n`, `git ls-remote origin` allow |
| TC-PTC-27 | `GIT_SSH_COMMAND` with `-F`, `ProxyCommand`, `LocalCommand`; `export PATH=…`, `PATH=… git push`, `export BASH_ENV=…`; a command before `cd <non-repo> && git push origin feat/x` | block; `GIT_SSH_COMMAND="ssh -i k -o IdentitiesOnly=yes -p 22"` allows |
| TC-PTC-28 | `--upl\oad-pack=`, `grep -nO…`, `ls-remote -qu`, `\.git/HEAD`, `.gi?/HEAD`, `.*/HEAD`, a dynamic word after `submodule` | block; `rm -f *.log`, `ls *` before a named push allow |
| TC-PTC-29 | `rebase --root main`, `.{git,y}/HEAD`, `2>.gi?/HEAD`, `--{upload-pack,x}=y`, `symbolic-ref` / `update-ref` of `refs/heads/alias` in the command, a push of an existing symbolic-ref branch or tag (by any lookup spelling), `ORIG_HEAD`, `FETCH_HEAD`, `main-worktree/HEAD`, `worktrees/feat-x/HEAD`, `feat/x~1`, a not-yet-existing branch after `npm test`, after `git branch x`, or after the `checkout -b` chain ended | block; `mkdir -p a/b` before a named push, a not-yet-existing plain branch pushed first or created by `checkout -b` in the same `&&` chain, `heads/feat/x` allow |
| TC-PTC-25 | `PUSH_ALLOWED_REMOTE_URLS="/"` (canonicalizes to nothing) with a direct trunk push | block (exit 2, not 1) |
| TC-PTC-24 | `push.default=nothing`: named source; `remote.origin.mirror=false`; `mirror=2` | allow, refspec-less blocks; allow; block |

Against the hooks before this change: 99 pass, 153 fail. With the fix: 252 pass.

The `push.default=upstream` behavior was verified on git 2.53 against a local
bare remote: `git push origin feat` moved `main` when `feat` tracked
`origin/main`, while `git push origin HEAD` wrote `feat`.
