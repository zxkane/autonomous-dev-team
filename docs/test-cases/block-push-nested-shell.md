# Test cases: pushes inside command text a shell or eval runs

Issue #573, [INV-153](../pipeline/invariants.md). Test file:
`tests/unit/test-block-push-nested-shell.sh`.

**Fixture**: a repository on `main` with `origin` set and a linked worktree
`.worktrees/feat-x` on `feat/x`; the anchor is the main checkout. "allow" =
hook exit 0, "block" = exit 2.

| ID | Cases | Expected |
|---|---|---|
| TC-NSP-01 | From main: `bash -c`, `sh -c`, `bash -lc`, `zsh -c`, `dash -c`, `bash -ec`, `bash -o pipefail -c`, quoted and unquoted `eval`, `timeout` / `nohup` / `env` / `sudo -u` wrappers, here-strings, `su -c`, `su --command=`, `runuser -u … -- sh -c`, `xargs sh -c`, `watch`, `flock -c`, `script -qc`, `+main` and `HEAD:main` inside, two levels of nesting, after `echo ok &&`; `zsh -c 'git push'` on main | block |
| TC-NSP-02 | From feat/x: `bash -c "echo git push origin main"`, `bash -c "git status"`, `sh -c 'npm test'`, `eval "echo hi"`, nested feature pushes, `printf` of push text inside, `watch -n 5 git status`, `bash <<< 'echo hi'`, `bash script.sh`, `bash -x ./build.sh --target main`, `bash -c 'git push'` | allow |
| TC-NSP-03 | Nested text runs in the walk's directory: `bash -c 'cd <wt> && git push'` from main allows, the reverse blocks; `cd <main> && bash -c 'git push'` blocks; a branch switch before; `env -C <main>`; `su -` | as listed |
| TC-NSP-04 | `bash -c "$CMD"`, `eval "$X"`, `sh -c "git push origin $B"`, `bash -c "echo hi; $CMD"`, `eval $X`, four levels of nesting | block; `bash -c "echo $HOME"` allows |
| TC-NSP-05 | 40 sibling `bash -c 'echo N'` segments before a feature push | allow within 5 s |
| TC-NSP-06 | `"/bin/bash" -c`, `/bin/sh -c '/usr/bin/git push …'`, top-level `/usr/bin/git push origin main`, `bash<<<'…'`, `<<< '…' bash`, `0<<<'…' sh`, `bash -c -- '…'`, `bash -c -e '…'`, `fish -C '…'`, ANSI-C `$'…'` | block; `bash -c 'cat' <<< '…'`, `bash -n -c '…'`, `printf '%s\n' bash -c '…'`, `echo bash -c '…'`, a commented-out push inside allow |
| TC-NSP-07 | `bash -c '$1' _ '…'`, `bash -c '"$@"' _ …`, `xargs -I{} sh -c '{}'`, `bash -c 'X=1; $CMD'` | block |
| TC-NSP-08 | `bash -c 'gh pr checkout 1' && git push`, `bash -c 'git checkout main' && git push`, `env -i` / `env -u GIT_DIR`, a loop with a nested push and a `cd`, mixed nested and top-level pushes in both orders | block; a nested and a top-level feature push allow |
| TC-NSP-09 | `parse_push_target_refspec` on `timeout 60 bash -c 'git push origin main'` and on `bash -c "$CMD"` | `refs/heads/main` rc 0; rc 2 |

Against the hooks before this change: 26 pass, 60 fail. With the fix: 86 pass.
