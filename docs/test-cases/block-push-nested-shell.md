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
| TC-NSP-06 | `"/bin/bash" -c`, `/bin/bash<<<'…'`, `/bin/sh -c '/usr/bin/git push …'`, top-level `/usr/bin/git push origin main`, `bash<<<'…'`, `<<< '…' bash`, `0<<<'…' sh`, `bash -c -- '…'`, `bash -c -e '…'`, `fish -C '…'`, ANSI-C `$'…'`, `bash -n -c '…'` | block; `bash -c 'cat' <<< '…'`, `printf '%s\n' bash -c '…'`, `echo bash -c '…'`, a commented-out push inside allow |
| TC-NSP-07 | `bash -c '$1' _ '…'`, `bash -c '"$@"' _ …`, `xargs -I{} sh -c '{}'`, `bash -c 'X=1; $CMD'` | block |
| TC-NSP-08 | `bash -c 'gh pr checkout 1' && git push`, `bash -c 'git checkout main' && git push`, `env -i` / `env -u GIT_DIR`, a loop with a nested push and a `cd`, mixed nested and top-level pushes in both orders | block; a nested and a top-level feature push allow |
| TC-NSP-10 | `timeout --signal KILL 10`, `timeout -s … --kill-after 5`, `watch -x git push`, `flock FILE git push`, `bash /dev/stdin <<<`, `bash - <<<`, `bash -c 'bash' <<<`, `bash -i -n -c`, `rbash -c`, `busybox sh -c`, `/bin/ba?h -c`, `python3 -c "…git push…"`, `exec -a x bash -c`; `bash -c 'set -a; git switch topic' && git push` | block; `bash -n -- "$script"`, `flock -s F grep -c …`, `watch -x grep -F 'error; $USER' …`, `python3 -c 'print(1)'`, `flock F git status`, 400 no-op shells within 5 s allow |
| TC-NSP-11 | Long wrapper options (`--kill-after`, `--adjustment`, `--unset`, `--max-args`, `--delimiter`, `--class`, `--output`), attached `xargs -IX` / `--replace=X` / `-i`, `$SHELL -c`, `"$BASH" -c`, `bash -s foo <<<`, `rzsh` / `zsh5` / `static-sh`, `env -S`, `coproc`; `echo 'git checkout main' \| sh && git push`; `g''it` / `g\it` re-spellings; an unknown command with quoted git text before a push; `xargs -I{} sh -c 'eval {}'` / `'bash -c {}'` | block |
| TC-NSP-12 | `eval "$(ssh-agent -s)"`, `eval $(opam env)`, `bash -c "$(curl …)"`, dynamic command words without push text, `"$JQ" … <<< "$json"`, `xargs -I{} sh -c "echo {}"`, commit messages mentioning `gh` / `git checkout` before a feature push, `ssh -c cipher host cmd`; 440 no-op shells and 150 `eval "$(echo true)"` before a trunk push | allow; the two long commands block within 5 s |
| TC-NSP-09 | `parse_push_target_refspec` on `timeout 60 bash -c 'git push origin main'` and on `bash -c "$CMD"` | `refs/heads/main` rc 0; rc 2 |

Against the hooks before this change: 49 pass, 95 fail. With the fix: 144 pass.
