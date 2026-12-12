#!/bin/bash
# test-install-osv-scanner.sh — the pinned OSV-Scanner installer.
# Hermetic: a fake curl on PATH writes fixed bytes; nothing touches the network.
#
# Run: bash tests/unit/test-install-osv-scanner.sh

set -uo pipefail

# A curl function exported by the calling shell would win over the fake curl
# on PATH, in this shell and in every child bash, and could reach the network.
unset -f curl

PASS=0
FAIL=0
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
INSTALLER="$PROJECT_ROOT/skills/autonomous-dispatcher/scripts/install-osv-scanner.sh"

RED='\033[0;31m'
GREEN='\033[0;32m'
NC='\033[0m'

pass() { echo -e "  ${GREEN}PASS${NC}: $1"; PASS=$((PASS + 1)); }
fail() { echo -e "  ${RED}FAIL${NC}: $1"; FAIL=$((FAIL + 1)); }
assert_eq() {
  if [[ "$2" == "$3" ]]; then pass "$1"; else fail "$1 (expected '$2', got '$3')"; fi
}

TMPDIR_T=$(mktemp -d)
trap 'rm -rf "$TMPDIR_T"' EXIT

# Fake curl: records its argv, writes FAKE_BYTES to the -o file.
mkdir -p "$TMPDIR_T/bin"
cat > "$TMPDIR_T/bin/curl" <<'CURL'
#!/bin/bash
echo "$*" >> "$CURL_LOG"
out=""
while [[ $# -gt 0 ]]; do
  if [[ "$1" == "-o" ]]; then out="$2"; shift; fi
  shift
done
printf 'fake-osv-scanner-bytes' > "$out"
CURL
chmod 755 "$TMPDIR_T/bin/curl"
export CURL_LOG="$TMPDIR_T/curl.log"
: > "$CURL_LOG"
FAKE_SHA="$(printf 'fake-osv-scanner-bytes' | sha256sum | cut -d' ' -f1)"

echo "=== TC-OSV-01: SHA mismatch exits 1 and installs nothing ==="
d1="$TMPDIR_T/d1"
PATH="$TMPDIR_T/bin:$PATH" bash "$INSTALLER" --dest "$d1" >/dev/null 2>&1
assert_eq "exit code" "1" "$?"
if [[ -e "$d1/osv-scanner" ]]; then fail "target must not exist"; else pass "target absent"; fi
leftovers="$(find "$d1" -type f 2>/dev/null | wc -l | tr -d ' ')"
assert_eq "temp file removed" "0" "$leftovers"

echo "=== TC-OSV-02: matching SHA installs mode 755; second run downloads nothing ==="
d2="$TMPDIR_T/d2/nested"
: > "$CURL_LOG"
(
  export PATH="$TMPDIR_T/bin:$PATH"
  # shellcheck source=/dev/null
  source "$INSTALLER"
  _osv_expected_sha256() { echo "$FAKE_SHA"; }
  command -v curl > "$TMPDIR_T/curl_resolves"
  main --dest "$d2" >/dev/null 2>&1
  echo "$?" > "$TMPDIR_T/rc1"
  main --dest "$d2" >/dev/null 2>&1
  echo "$?" > "$TMPDIR_T/rc2"
)
assert_eq "curl resolves to the fixture" "$TMPDIR_T/bin/curl" "$(cat "$TMPDIR_T/curl_resolves")"
assert_eq "first run exit" "0" "$(cat "$TMPDIR_T/rc1")"
assert_eq "second run exit" "0" "$(cat "$TMPDIR_T/rc2")"
assert_eq "mode" "755" "$(stat -c %a "$d2/osv-scanner")"
assert_eq "content" "fake-osv-scanner-bytes" "$(cat "$d2/osv-scanner")"
assert_eq "curl called once" "1" "$(wc -l < "$CURL_LOG" | tr -d ' ')"
if grep -q 'github.com/google/osv-scanner/releases/download/v2.7.1/osv-scanner_linux_' "$CURL_LOG"; then
  pass "pinned release URL"
else
  fail "pinned release URL"
fi
assert_eq "no stray files" "1" "$(find "$d2" -type f | wc -l | tr -d ' ')"

echo "=== TC-OSV-03: unsupported architecture exits 1 ==="
d3="$TMPDIR_T/d3"
: > "$CURL_LOG"
(
  export PATH="$TMPDIR_T/bin:$PATH"
  # shellcheck source=/dev/null
  source "$INSTALLER"
  _osv_arch() { echo riscv64; }
  main --dest "$d3" >/dev/null 2>&1
  echo "$?" > "$TMPDIR_T/rc3"
)
assert_eq "exit code" "1" "$(cat "$TMPDIR_T/rc3")"
assert_eq "no download" "0" "$(wc -l < "$CURL_LOG" | tr -d ' ')"

echo "=== TC-OSV-04: _osv_arch accepts only Linux amd64/arm64 ==="
(
  # shellcheck source=/dev/null
  source "$INSTALLER"
  uname() { if [[ "$1" == "-s" ]]; then echo Linux; else echo "$FAKE_M"; fi; }
  FAKE_M=x86_64; a="$(_osv_arch)"; echo "$a" > "$TMPDIR_T/a1"
  FAKE_M=aarch64; a="$(_osv_arch)"; echo "$a" > "$TMPDIR_T/a2"
  FAKE_M=riscv64; _osv_arch >/dev/null 2>&1; echo "$?" > "$TMPDIR_T/a3"
  uname() { if [[ "$1" == "-s" ]]; then echo Darwin; else echo arm64; fi; }
  _osv_arch >/dev/null 2>&1; echo "$?" > "$TMPDIR_T/a4"
)
assert_eq "x86_64" "amd64" "$(cat "$TMPDIR_T/a1")"
assert_eq "aarch64" "arm64" "$(cat "$TMPDIR_T/a2")"
assert_eq "riscv64 rejected" "1" "$(cat "$TMPDIR_T/a3")"
assert_eq "Darwin rejected" "1" "$(cat "$TMPDIR_T/a4")"

echo "=== TC-OSV-05: pinned SHAs are the documented values ==="
(
  # shellcheck source=/dev/null
  source "$INSTALLER"
  _osv_expected_sha256 amd64 > "$TMPDIR_T/s1"
  _osv_expected_sha256 arm64 > "$TMPDIR_T/s2"
)
assert_eq "amd64" "fb7dab19a8bd9bbe5c3189f09d4b7ee1820c9553a23bac202648a56efd2f6ee8" "$(cat "$TMPDIR_T/s1")"
assert_eq "arm64" "983d22fbad9724514e3fcc6acc83b5fa64c5ffa6b0d9f510028f22c1b223ff81" "$(cat "$TMPDIR_T/s2")"

echo ""
echo "Results: $PASS passed, $FAIL failed"
[[ "$FAIL" -eq 0 ]]
