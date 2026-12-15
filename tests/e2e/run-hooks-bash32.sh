#!/bin/bash
# run-hooks-bash32.sh — run the hook test suites under bash 3.2 (issue #575,
# [INV-154]).
#
# macOS runs the `#!/bin/bash` hooks with its system bash 3.2.57. CI runs on
# bash 5, so this script starts the official bash:3.2 image, points /bin/bash
# at its bash 3.2 (as on macOS), and runs tests/unit/test-hooks-bash32.sh with
# REQUIRE_BASH32=1 plus the existing hook suites, at most BASH32_JOBS (4) at
# a time, the slowest suites first.
#
# bash 3.2 runs the hooks 2-3x slower and the suites share the runner's CPUs,
# so HOOK_BUDGET_SCALE=3 widens the wall-clock budgets of the suites that
# assert one (they still catch a hang); every decision they assert is
# unchanged. A no-op `gh` stands in for the GitHub CLI the CI runner
# has, which the heredoc / PR-body checks look for on PATH.
#
# Prints `HOOKS-BASH32-SUMMARY pass=N fail=M` and exits non-zero on any failure.
#
# Env: BASH32_IMAGE overrides the pinned image; BASH32_JOBS the parallelism.
#
# Run: bash tests/e2e/run-hooks-bash32.sh

set -uo pipefail

SUITES=(
  test-hooks-bash32.sh
  test-block-push-regex.sh
  test-block-push-nested-shell.sh
  test-block-push-target-context.sh
  test-block-commit-outside-worktree.sh
  test-is-git-command-non-executable-regions.sh
  test-hook-edit-paths.sh
  test-hook-exit-code.sh
  test-hook-state-manager-command.sh
  test-is-git-command.sh
  test-is-git-command-quote-strip.sh
  test-install-git-pre-push.sh
  test-state-manager-bsd-date-tz.sh
  test-pr-review-bypass.sh
  test-verify-completion-pagination.sh
  test-session-knowledge.sh
)

if [[ "${1:-}" == "--inside" ]]; then
  # Inside the container: /w is the repository. Each suite writes its own log;
  # results are reported in SUITES order once all have finished.
  cd /w || exit 1
  logs=$(mktemp -d)
  jobs="${BASH32_JOBS:-4}"
  [[ "$jobs" =~ ^[1-9][0-9]*$ ]] || jobs=4
  # Suite i writes its exit code to $logs/<suite>.rc; before starting suite i,
  # wait for suite i-jobs so at most $jobs run at once.
  pids=()
  i=0
  for suite in "${SUITES[@]}"; do
    (( i < jobs )) || wait "${pids[i - jobs]}"
    (
      REQUIRE_BASH32=1 HOOK_BUDGET_SCALE=3 HOOK_LATENCY_ASSERT=0 bash "tests/unit/$suite" \
        >"$logs/$suite.log" 2>&1
      echo "$?" >"$logs/$suite.rc"
    ) &
    pids+=("$!")
    i=$((i + 1))
  done
  wait
  pass=0
  fail=0
  for suite in "${SUITES[@]}"; do
    if [[ "$(cat "$logs/$suite.rc" 2>/dev/null)" == "0" ]]; then
      pass=$((pass + 1))
      echo "PASS: $suite"
    else
      fail=$((fail + 1))
      echo "FAIL: $suite"
      cat "$logs/$suite.log"
    fi
  done
  rm -rf "$logs"
  echo "HOOKS-BASH32-SUMMARY pass=$pass fail=$fail"
  [[ "$fail" -eq 0 ]]
  exit
fi

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
# bash:3.2 (3.2.57), pinned by multi-arch index digest. The Alpine packages
# below are not pinned: the lane tests bash 3.2, not particular git/jq builds.
IMAGE="${BASH32_IMAGE:-bash:3.2@sha256:2556c2da19c32c1614d318645c73a7bf64d38be21cf69e98e3ca51f053983719}"

if ! command -v docker >/dev/null 2>&1; then
  echo "HOOKS-BASH32-SUMMARY pass=0 fail=1 (docker is required)"
  exit 1
fi

# The image is Alpine: add the hooks' tools, then make /bin/bash the image's
# bash 3.2 so the hooks' `#!/bin/bash` shebang resolves to it, as on macOS.
# gawk replaces busybox awk, which is quadratic on the large-input cases
# (a 1 MB heredoc takes as long under bash 5 in this image).
# shellcheck disable=SC2016 # expanded inside the container
docker run --rm -v "$ROOT":/w:ro "$IMAGE" sh -c '
  set -e
  apk add --no-cache -q git jq python3 coreutils gawk >/dev/null
  ln -sf /usr/local/bin/bash /bin/bash
  printf "#!/bin/sh\nexit 0\n" >/usr/local/bin/gh
  chmod +x /usr/local/bin/gh
  git config --global user.email test@example.com
  git config --global user.name test
  git config --global init.defaultBranch main
  exec bash /w/tests/e2e/run-hooks-bash32.sh --inside
'
