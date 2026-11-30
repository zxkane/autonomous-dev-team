#!/bin/bash
# test-block-push-target-context.sh — issue #569 regression tests.
#
# A push whose destination depends on its repository (no refspec, HEAD/@, or a
# source-only refspec that config can remap) must be judged against the
# directory the push runs in (`git -C`, `cd … &&`), never the hook's own cwd,
# and must fail closed when that directory or its state cannot be proven.
# Also pins refspec forms that wrote the trunk unseen: `+main`, `HEAD`, `@`,
# `:`, wildcards, `--branches`.
#
# Run: bash tests/unit/test-block-push-target-context.sh

set -uo pipefail

PASS=0
FAIL=0
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
HOOK="$PROJECT_ROOT/skills/autonomous-common/hooks/block-push-to-main.sh"
TMPDIR=$(mktemp -d) && [[ -d "$TMPDIR" ]] || { echo "mktemp failed" >&2; exit 1; }
trap 'rm -rf "$TMPDIR"' EXIT

unset CLAUDE_PROJECT_DIR AUTONOMOUS_PROJECT_DIR BASE_BRANCH TRUNK_BRANCH \
  PUSH_ALLOWED_REMOTE_URLS GIT_DIR GIT_WORK_TREE
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 \
  GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.com \
  GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.com

PROJECT_URL="https://github.com/example-owner/example-project.git"
MAIN="$TMPDIR/repo"
WT="$TMPDIR/repo/.worktrees/feat-x"
OUT="$TMPDIR/outside"

# A main checkout on `main` and a linked worktree on `feat/x` whose upstream is
# origin/feat/x — the layout the issue reproduces.
setup_pair() {
  rm -rf "${MAIN:?}" "${OUT:?}"
  git init -q -b main "$MAIN"
  git -C "$MAIN" commit -q --allow-empty -m init
  git -C "$MAIN" remote add origin "$PROJECT_URL"
  git -C "$MAIN" worktree add -q "$WT" -b feat/x
  git -C "$MAIN" config branch.feat/x.remote origin
  git -C "$MAIN" config branch.feat/x.merge refs/heads/feat/x
}

hook_rc() {
  local cmd="$1" cwd="$2"
  (cd "$cwd" && jq -nc --arg c "$cmd" '{tool_input:{command:$c}}' |
    CLAUDE_PROJECT_DIR="$MAIN" bash "$HOOK" >/dev/null 2>&1)
  echo $?
}

expect() {
  local want="$1" cwd="$2" cmd="$3" got shown
  got=$(hook_rc "$cmd" "$cwd")
  shown="${cmd//$TMPDIR/\$T}"
  if [[ "$got" == "$want" ]]; then
    echo "  PASS: [cwd=${cwd//$TMPDIR/\$T}] $shown → $want"
    PASS=$((PASS + 1))
  else
    echo "  FAIL: [cwd=${cwd//$TMPDIR/\$T}] $shown → $got, expected $want"
    FAIL=$((FAIL + 1))
  fi
}

allow() { expect 0 "$@"; }
block() { expect 2 "$@"; }

echo "=== TC-PTC-01: refspec-less push from a feature worktree named by -C / cd → allow ==="
setup_pair
allow "$MAIN" "git -C $WT push -q"
allow "$MAIN" "cd $WT && git push -q"
allow "$MAIN" "git -C $WT push -q 2>&1 | tail -2"
allow "$MAIN" "git -C $WT push -q; echo done"
allow "$MAIN" "cd $WT && git push -q 2>&1 | tail -2"
allow "$MAIN" "(cd $WT && git push -q)"
allow "$MAIN" "git -C $WT push origin HEAD"
allow "$MAIN" "cd $MAIN/.worktrees && cd feat-x && git push"
allow "$MAIN" "git -C $MAIN/.worktrees -C feat-x push"

echo "=== TC-PTC-02: refspec-less push from a checkout on main named by -C / cd → block ==="
setup_pair
block "$WT" "git -C $MAIN push -q"
block "$WT" "cd $MAIN && git push -q"
block "$WT" "cd $MAIN; git push"
block "$WT" "(cd $MAIN && git push)"
block "$WT" "git -C $MAIN push -q 2>&1 | tail -2"
block "$WT" "cd $MAIN && git push 2>&1 | tail -2"
block "$WT" "git -C $MAIN push origin HEAD"
block "$WT" "git -C $MAIN push origin @"
block "$MAIN" "git push -q"

echo "=== TC-PTC-03: a cd that may not run leaves the old directory possible → block ==="
setup_pair
block "$MAIN" "cd $WT; git push"
block "$MAIN" "false || cd $WT && git push"
block "$MAIN" "cd $WT || git push"
block "$MAIN" "cd $WT | cat; git push"
block "$MAIN" "cd $WT && git status; git push"
block "$MAIN" "(cd $WT) && git push"
allow "$WT" "(cd $MAIN) && git push"

echo "=== TC-PTC-04: directory or branch not provable → block ==="
setup_pair
block "$MAIN" 'cd "$WT" && git push'
block "$MAIN" 'git -C "$WT" push'
block "$MAIN" "pushd $WT && git push"
block "$MAIN" "cd $TMPDIR/missing && git push"
block "$MAIN" "cd && git push"
block "$WT" "env -C $MAIN git push"
block "$WT" "GIT_DIR=$MAIN/.git git push"
block "$WT" "git --git-dir=$MAIN/.git push"
block "$WT" "git -c push.default=matching push"
block "$WT" "git checkout main && git push"
block "$WT" "git switch main && git push origin HEAD"
block "$WT" "git branch -m main && git push"
block "$WT" "gh pr checkout 1 && git push"
block "$MAIN" "for d in 1; do cd $WT && git push; done"
block "$WT" "f() { cd $MAIN; }; f; git push"

echo "=== TC-PTC-05: explicit feature destinations stay allowed ==="
setup_pair
# The directory is unknown, so its configuration could remap feat/x.
block "$MAIN" 'cd "$WT" && git push origin feat/x'
allow "$WT" "git checkout -b feat/y && git push -u origin feat/y"
allow "$WT" "git add -A && git commit -m x && git push"
allow "$WT" "git rebase origin/main && git push --force-with-lease"
allow "$WT" "git push -u origin feat/x"
allow "$WT" "git push origin HEAD:refs/heads/feat/x"
allow "$WT" "for d in 1; do git push origin feat/x; done"

echo "=== TC-PTC-06: refspec forms that write the trunk → block ==="
setup_pair
for spec in "+main" "+refs/heads/main" "HEAD" "@" "+HEAD" ":" "+:" \
  "refs/heads/*:refs/heads/*" "+refs/heads/*:refs/heads/*" "feat/x:refs/heads/ma*"; do
  block "$MAIN" "git push origin $spec"
done
block "$WT" "git push --branches origin"
allow "$MAIN" "git push origin 'refs/heads/feat/*:refs/heads/feat/*'"
# Unquoted, the shell may expand the glob before git sees it.
block "$MAIN" "git push origin refs/heads/feat/*:refs/heads/feat/*"
block "$MAIN" "git push origin ma?n"
allow "$MAIN" "git push origin ^refs/heads/main feat/x"

echo "=== TC-PTC-07: repository config that remaps the destination → block ==="
setup_pair
git -C "$MAIN" config branch.feat/x.merge refs/heads/main
allow "$WT" "git push"
allow "$WT" "git push origin feat/x"
git -C "$MAIN" config push.default upstream
block "$WT" "git push"
block "$WT" "git push origin feat/x"
block "$WT" "git -C $WT push origin feat/x"
block "$MAIN" "cd $WT && git push"
allow "$WT" "git push origin feat/x:feat/x"
setup_pair
git -C "$MAIN" config push.default matching
block "$WT" "git push"
setup_pair
git -C "$MAIN" config remote.origin.push refs/heads/feat/x:refs/heads/main
block "$WT" "git push origin feat/x"
block "$WT" "git push"
block "$WT" 'git push "$R" feat/x'
allow "$WT" "git push origin feat/x:feat/x"
setup_pair
git -C "$MAIN" config remote.origin.mirror true
block "$WT" "git push"
setup_pair
block "$WT" "git config remote.origin.push refs/heads/feat/x:refs/heads/main && git push origin feat/x"

echo "=== TC-PTC-08: detached HEAD ==="
setup_pair
git -C "$WT" checkout -q --detach
block "$WT" "git push"
block "$WT" "git push origin HEAD"
allow "$WT" "git push origin HEAD:refs/heads/feat/x"

# Review round 1 found each of the following allowed while pushing main.
echo "=== TC-PTC-09: a failure path after a cd restores the old directory ==="
setup_pair
block "$MAIN" "cd $WT && git push || git push"
block "$MAIN" "cd $WT && git status || git push"
block "$MAIN" "cd / && git status || git push"
block "$MAIN" "(case x in x) true;; esac; cd $WT && true) && git push"

echo "=== TC-PTC-10: config overrides on the push itself ==="
setup_pair
block "$WT" "git -c remote.origin.push=refs/heads/feat/x:refs/heads/main push origin feat/x"
block "$WT" "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.origin.push GIT_CONFIG_VALUE_0=refs/heads/feat/x:refs/heads/main git push origin feat/x"
block "$WT" "git -c push.default=upstream push origin feat/x"
block "$WT" "HOME=$TMPDIR git push origin feat/x"

echo "=== TC-PTC-11: hidden command names, loops, eval and exports ==="
setup_pair
for cmd in "\"cd\" $MAIN && git push" "'cd' $MAIN && git push" "\\cd $MAIN && git push" \
  "\"git\" checkout main && git push" "\\git checkout main && git push" \
  'g=git; $g checkout main && git push' \
  "{ for d in 1 2; do git push; cd $MAIN; done; }" \
  "if true; then for d in 1 2; do git push; cd $MAIN; done; fi" \
  "eval \"cd $MAIN\" && git push" "export GIT_DIR=$MAIN/.git; git push" \
  "set -a; GIT_DIR=$MAIN/.git; git push" "declare -x GIT_DIR=$MAIN/.git; git push" \
  "GIT_DIR=$MAIN/.git; git push" "source /dev/null && git push"; do
  block "$WT" "$cmd"
done

echo "=== TC-PTC-12: shorthand refs and abbreviated options ==="
setup_pair
block "$MAIN" "git push origin heads/main"
block "$MAIN" "git push origin feat/x:heads/main"
block "$WT" "git push --mir origin"
block "$WT" "git push --bran origin"
allow "$WT" "git push -uf origin feat/x"
allow "$WT" "git push --force-with-lease=feat/x origin feat/x"

echo "=== TC-PTC-13: logical directory through a symlink ==="
setup_pair
git -C "$MAIN" worktree add -q "$OUT/wt" -b feat/out
ln -s "$OUT/wt" "$MAIN/wtlink"
block "$MAIN/wtlink" "cd .. && git push"
allow "$MAIN/wtlink" "git push origin HEAD"
CDPATH="$MAIN" block "$WT" "cd .worktrees && git push"

echo "=== TC-PTC-14: queries and unrelated commands stay allowed ==="
setup_pair
for cmd in "git checkout -b feat/y && git push -u origin HEAD" \
  "git switch -c feat/y && git push -u origin HEAD" \
  "git config user.email a@b.c && git commit -am x && git push origin feat/x" \
  "git remote -v && git push" \
  "git submodule update --init && git push origin feat/x" \
  "printf %s cd && git push" \
  "git symbolic-ref --short HEAD && git push origin HEAD" \
  "git config --get user.name && git push origin HEAD" \
  "npm test && git push" "FOO=1 make check && git push"; do
  allow "$WT" "$cmd"
done
block "$WT" "git checkout -b main && git push -u origin HEAD"
block "$WT" "git checkout -b feat/y || true; git push -u origin HEAD"
block "$WT" "git config remote.origin.push x:y && git push origin feat/x"
mkdir -p "$TMPDIR/plain"
# A directory outside every repository now may become one before the push
# runs (`cp -r …/.git`): a named source still writes its own name there, a
# refspec-less push is unknown. The proof walks up for `.git`, so skip the
# allow case when the temp root has one above it.
under_git=0
d="$TMPDIR"
while [[ -n "$d" ]]; do
  [[ -f "$d/.git/HEAD" || -f "$d/.git" ]] && under_git=1
  d="${d%/*}"
done
[[ -f /.git/HEAD || -f /.git ]] && under_git=1
block "$MAIN" "cd $TMPDIR/plain && git push"
block "$MAIN" "cp -r $MAIN/.git $TMPDIR/plain/ && cd $TMPDIR/plain && git push"
if (( under_git == 0 )); then
  allow "$MAIN" "cd $TMPDIR/plain && git push origin feat/x"
else
  echo "  SKIP: $TMPDIR has a .git above it; non-repository case not provable here"
fi

echo "=== TC-PTC-15: many cd candidates stay bounded and fail closed ==="
setup_pair
chain=""
for i in $(seq 1 30); do
  mkdir -p "$TMPDIR/d$i"
  chain+="cd $TMPDIR/d$i; "
done
rc=$(cd "$WT" && jq -nc --arg c "${chain}git push origin feat/x" '{tool_input:{command:$c}}' |
  CLAUDE_PROJECT_DIR="$MAIN" timeout 5 bash "$HOOK" >/dev/null 2>&1; echo $?)
if [[ "$rc" == 2 ]]; then
  echo "  PASS: 30 distinct cd targets → unknown, blocked within 5 s"
  PASS=$((PASS + 1))
else
  echo "  FAIL: 30 distinct cd targets → rc=$rc (want 2 within 5 s)"
  FAIL=$((FAIL + 1))
fi

echo "=== TC-PTC-16: destination scoping sees every push URL and URL rewriting ==="
setup_pair
git init -q -b main "$OUT/other"
git -C "$OUT/other" commit -q --allow-empty -m init
git -C "$OUT/other" remote add origin https://github.com/other-owner/other.git
allow "$MAIN" "git -C $OUT/other push origin main"
git -C "$OUT/other" remote set-url --add --push origin https://github.com/other-owner/other.git
git -C "$OUT/other" remote set-url --add --push origin "$PROJECT_URL"
block "$MAIN" "git -C $OUT/other push origin main"
git -C "$OUT/other" config "url.$PROJECT_URL.pushInsteadOf" https://example.com/decoy.git
block "$MAIN" "git -C $OUT/other push https://example.com/decoy.git main"
# Each URL may be exempt for its own reason: out of scope, or allowlisted.
PUSH_ALLOWED_REMOTE_URLS="$PROJECT_URL" allow "$MAIN" "git -C $OUT/other push origin main"
# The anchor's own second push URL is still this project.
setup_pair
git -C "$MAIN" remote set-url --add --push origin "$PROJECT_URL"
git -C "$MAIN" remote set-url --add --push origin https://github.com/example-owner/mirror.git
git init -q -b main "$OUT/other"
git -C "$OUT/other" commit -q --allow-empty -m init
git -C "$OUT/other" remote add origin https://github.com/example-owner/mirror.git
block "$MAIN" "git -C $OUT/other push origin main"
# An abbreviated option makes the remote operand unreadable for both parsers.
setup_pair
git -C "$MAIN" remote add ext https://github.com/other-owner/ext.git
block "$MAIN" "git push --push-opt ext origin main"
allow "$WT" "git push --dry-run -- origin HEAD:refs/heads/feat/x"
allow "$WT" "git push -oissue=1 origin HEAD:refs/heads/feat/x"

# Review round 2 found each of the following allowed while pushing main.
echo "=== TC-PTC-17: every directory a failed && chain reached stays possible ==="
setup_pair
block "$WT" "cd $MAIN && false && cd $WT && true || git push"
block "$WT" "cd $MAIN && false && cd $WT; git push"

echo "=== TC-PTC-18: a checkout -b branch is bound to where it ran ==="
setup_pair
block "$MAIN" "git -C $WT checkout -b feat/y && git push"
block "$MAIN" "git -C $WT checkout -b feat/y && git push origin HEAD"
block "$WT" "git checkout -b feat/y && cd $MAIN && git push"
block "$WT" "git checkout -b feat/y && git -C $MAIN push"
block "$WT" "git checkout -b feat/y && (cd $MAIN && git push)"
allow "$WT" "git checkout -b feat/y && git push -u origin HEAD"
git -C "$MAIN" config includeIf.onbranch:feat/y.path "$TMPDIR/inc"
block "$WT" "git checkout -b feat/y && git push -u origin HEAD"

echo "=== TC-PTC-19: a symlink into a repository subdirectory ==="
setup_pair
mkdir -p "$MAIN/sub"
ln -s "$MAIN/sub" "$TMPDIR/link"
block "$TMPDIR/link" "git push"
block "$TMPDIR/link" "git push origin HEAD"
block "$WT" "cd $TMPDIR/link && git push"

echo "=== TC-PTC-20: probes read the configuration the push reads ==="
setup_pair
git -C "$MAIN" config push.default upstream
GIT_CONFIG=/dev/null block "$WT" "git push origin feat/x"

echo "=== TC-PTC-21: git run through a wrapper, and loops in push segments ==="
setup_pair
for cmd in "timeout 10 git checkout main && git push" "env git checkout main && git push" \
  "nice git checkout main && git push" "nohup git checkout main && git push" \
  "stdbuf -o0 git checkout main && git push" "time git checkout main && git push" \
  "echo main | xargs git checkout && git push" "time cd $MAIN && git push" \
  "while git push; do true; cd $MAIN; done" "until ! git push; do true; cd $MAIN; done" \
  "git -c core.fsmonitor=x status && git push" "git stash branch b && git push" \
  "git remote -v set-url origin x && git push origin feat/x" \
  "set -P && git push" "printf -v X %s y && git push" \
  "env -u HOME git push origin feat/x" "env --ignore-environment git push origin feat/x"; do
  block "$WT" "$cmd"
done
allow "$WT" "git -c color.ui=always status && git push"
allow "$WT" "git stash list && git push"
allow "$WT" "timeout 60 npm test && git push"

# Review round 3.
echo "=== TC-PTC-23: quoted assignments, git running commands, hidden git ==="
setup_pair
for cmd in "GIT_DIR=\"$MAIN/.git\" git push" "GIT_DIR='$MAIN/.git' git push" \
  "env GIT_DIR=\"$MAIN/.git\" git push" \
  "GIT_CONFIG_COUNT=\"1\" GIT_CONFIG_KEY_0=\"remote.origin.push\" GIT_CONFIG_VALUE_0=\"refs/heads/feat/x:refs/heads/main\" git push origin feat/x" \
  "HOME=\"$TMPDIR\" git push origin feat/x" \
  "GIT_SSH_COMMAND=\"git checkout main; ssh\" git push" \
  "git fetch -q --upload-pack=x origin && git push" "git ls-remote -u x origin && git push" \
  "git grep -Ox hello && git push" "git submodule foreach -q true && git push" \
  "git rebase -x make origin/main && git push" \
  "bash -c \"git checkout main\" && git push" "sh -c 'git switch main'; git push" \
  "echo 'ref: refs/heads/main' > .git/HEAD && git push" \
  'timeout 9 $G checkout main && git push' "/usr/bin/git checkout main && git push"; do
  block "$WT" "$cmd"
done
for cmd in "GIT_TERMINAL_PROMPT=0 git push origin feat/x" "GIT_TERMINAL_PROMPT=0 git push" \
  "GIT_TRACE=1 git push origin feat/x" "export CI=true && git push origin feat/x" \
  "GIT_SSH_COMMAND=\"ssh -i k\" git push" "git fetch origin && git push" \
  "bash -c \"echo hi\" && git push" "git push --no-tags origin HEAD:refs/heads/feat/x" \
  "git -c color.ui=never push origin HEAD"; do
  allow "$WT" "$cmd"
done
block "$WT" "export GIT_DIR=$MAIN/.git && git push origin feat/x"

echo "=== TC-PTC-24: push.default and mirror values that do not remap ==="
setup_pair
git -C "$MAIN" config push.default nothing
allow "$WT" "git push origin feat/x"
block "$WT" "git push"
setup_pair
git -C "$MAIN" config remote.origin.mirror false
allow "$WT" "git push origin HEAD"
git -C "$MAIN" config remote.origin.mirror 2
block "$WT" "git push origin HEAD"

echo "=== TC-PTC-25: an allowlist entry that canonicalizes to nothing still blocks ==="
setup_pair
PUSH_ALLOWED_REMOTE_URLS="/" block "$MAIN" "git push origin main"

echo "=== TC-PTC-26: quoted and abbreviated exec options, attached .git writes ==="
setup_pair
for cmd in "git fetch -q --upload-pack='x; y' origin && git push" \
  "git ls-remote --upload='x' origin && git push" "git fetch -q --upload-pa=x origin && git push" \
  "git pull -q --upload-pack='x' origin feat/x; git push" \
  "git grep -O'x #' hello && git push" "git grep --open='x' hello && git push" \
  "echo 'ref: refs/heads/main' >.git/HEAD && git push" \
  "echo 'ref: refs/heads/main' 1>.git/HEAD && git push" \
  "cd .git && echo 'ref: refs/heads/main' > HEAD && cd .. && git push"; do
  block "$MAIN" "$cmd"
done
allow "$WT" "git grep -n hello && git push"
allow "$WT" "git ls-remote origin && git push origin feat/x"

echo "=== TC-PTC-27: ssh transports, program-selecting names, repo creation ==="
setup_pair
for cmd in "GIT_SSH_COMMAND=\"ssh -F $TMPDIR/cfg\" git push" \
  "GIT_SSH_COMMAND=\"ssh -o ProxyCommand=x\" git push" \
  "GIT_SSH_COMMAND=\"ssh -o LocalCommand=x\" git push" \
  "export PATH=$TMPDIR:/usr/bin && git push origin feat/x" \
  "PATH=$TMPDIR:/usr/bin git push origin feat/x" "export BASH_ENV=x && git push origin feat/x"; do
  block "$WT" "$cmd"
done
allow "$WT" "GIT_SSH_COMMAND=\"ssh -i k -o IdentitiesOnly=yes -p 22\" git push"

echo "=== TC-PTC-28: escaped, bundled and globbed spellings ==="
setup_pair
for cmd in 'git fetch -q --upl\oad-pack=x origin && git push' \
  "git grep -nOx hello && git push" "git ls-remote -qu x origin && git push" \
  'echo x > \.git/HEAD && git push' "echo x > .gi?/HEAD && git push" \
  "echo x > .*/HEAD && git push" 'git submodule $X && git push'; do
  block "$MAIN" "$cmd"
done
allow "$WT" "rm -f *.log && git push origin feat/x"
allow "$WT" "ls * && git push origin feat/x"

echo "=== TC-PTC-29: brace expansion, --root rebase, symbolic refs ==="
setup_pair
for cmd in "git rebase --root main && git push" "echo x > .{git,y}/HEAD && git push" \
  "echo x >&2 2>.gi?/HEAD && git push" "git fetch --{upload-pack,x}=y origin && git push" \
  "git symbolic-ref refs/heads/alias refs/heads/main && git push origin alias" \
  "git update-ref refs/heads/alias HEAD && git push origin alias"; do
  block "$WT" "$cmd"
done
git -C "$WT" symbolic-ref refs/heads/alias refs/heads/main
block "$WT" "git push origin alias"
block "$WT" "git push origin refs/heads/alias"
block "$WT" "git push origin heads/alias"
git -C "$WT" symbolic-ref refs/tags/talias refs/heads/main
block "$WT" "git push origin talias"
block "$WT" "git push origin tags/talias"
for spec in ORIG_HEAD FETCH_HEAD main-worktree/HEAD "feat/x~1"; do
  block "$WT" "git push origin $spec"
done
# A worktree's HEAD follows state an earlier command may change: refused.
block "$WT" "git push origin worktrees/feat-x/HEAD"
allow "$WT" "git push origin brand-new-branch"
# A name that does not exist yet is proven only when this command creates it
# with git, or nothing ran before the push.
block "$WT" "npm test && git push origin brand-new-branch"
block "$WT" "git branch brand-new && git push -u origin brand-new"
block "$WT" "git checkout -b brand-new && npm test; git push -u origin brand-new"
allow "$WT" "npm test && git checkout -b brand-new && git push -u origin brand-new"
allow "$WT" "git push origin heads/feat/x"
allow "$WT" "git push origin feat/x"
allow "$WT" "mkdir -p a/b && git push origin feat/x"
block "$MAIN" "touch $TMPDIR/plain/x && cd $TMPDIR/plain && git push origin feat/x"

echo "=== TC-PTC-22: the parser survives set -eu when called directly ==="
setup_pair
out=$(cd "$WT" && bash -c 'set -eu
source "$1/lib.sh"; source "$1/lib-push.sh"
parse_push_target_refspec "git symbolic-ref --short HEAD && git push origin feat/x"
echo "completed"' _ "$PROJECT_ROOT/skills/autonomous-common/hooks" 2>&1)
if [[ "$out" == *completed* && "$out" == *feat/x* ]]; then
  echo "  PASS: direct call under set -eu completes"
  PASS=$((PASS + 1))
else
  echo "  FAIL: direct call under set -eu aborted: $out"
  FAIL=$((FAIL + 1))
fi

echo ""
echo "Total: $((PASS + FAIL)) tests, $PASS pass, $FAIL fail"
(( FAIL == 0 ))
