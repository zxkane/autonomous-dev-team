#!/bin/bash
# test-install-inspector-timer.sh — the inspector's cron installer.
# Hermetic: a fake `crontab` first on PATH keeps the table in a temp file, and
# HOME is a temp dir. The real crontab is never read or written.
#
# Run: bash tests/unit/test-install-inspector-timer.sh

set -uo pipefail

PASS=0
FAIL=0
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
SCRIPTS="$PROJECT_ROOT/skills/autonomous-dispatcher/scripts"
INSTALLER="$SCRIPTS/install-inspector-timer.sh"
RUN_PY="$SCRIPTS/inspector/run.py"
EXAMPLE="$SCRIPTS/inspector/inspector.example.json"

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

export HOME="$TMPDIR_T/home"
mkdir -p "$HOME" "$TMPDIR_T/bin"
export FAKE_CRONTAB_FILE="$TMPDIR_T/crontab.table"
export FAKE_CRONTAB_WRITES="$TMPDIR_T/crontab.writes"
unset FAKE_CRONTAB_FAIL FAKE_CRONTAB_FAIL_AFTER_WRITE FAKE_CRONTAB_CHANGE_AFTER_READ

# Fake crontab: `-l` prints the table (exit 1 and "no crontab for" when there
# is none, or a different error when FAKE_CRONTAB_FAIL is set, or once a table
# was written while FAKE_CRONTAB_FAIL_AFTER_WRITE is set); `crontab FILE`
# installs FILE as the table and adds a line to FAKE_CRONTAB_WRITES. It first
# lifts the file-size limit that TC-IIT-17 puts on the installer, so the table
# is always read whole and only the installer's own writes are limited. With
# FAKE_CRONTAB_CHANGE_AFTER_READ set, the first `-l` that prints a table then
# appends that line to it, as another writer would between two reads.
cat > "$TMPDIR_T/bin/crontab" <<'FAKE'
#!/bin/bash
ulimit -S -f unlimited 2>/dev/null
if [[ "${1:-}" == "-l" ]]; then
  if [[ -n "${FAKE_CRONTAB_FAIL:-}" ]] ||
     [[ -n "${FAKE_CRONTAB_FAIL_AFTER_WRITE:-}" && -e "$FAKE_CRONTAB_FILE.written" ]]; then
    echo "crontab: cannot read the spool directory: Permission denied" >&2
    exit 1
  fi
  if [[ ! -e "$FAKE_CRONTAB_FILE" ]]; then
    echo "no crontab for $(id -un)" >&2
    exit 1
  fi
  cat "$FAKE_CRONTAB_FILE"
  if [[ -n "${FAKE_CRONTAB_CHANGE_AFTER_READ:-}" && ! -e "$FAKE_CRONTAB_FILE.changed" ]]; then
    printf '%s\n' "$FAKE_CRONTAB_CHANGE_AFTER_READ" >> "$FAKE_CRONTAB_FILE"
    : > "$FAKE_CRONTAB_FILE.changed"
  fi
  exit 0
fi
printf '%s\n' "$1" >> "$FAKE_CRONTAB_WRITES"
cp "$1" "$FAKE_CRONTAB_FILE"
if [[ -n "${FAKE_CRONTAB_FAIL_AFTER_WRITE:-}" ]]; then
  : > "$FAKE_CRONTAB_FILE.written"
fi
FAKE
chmod 755 "$TMPDIR_T/bin/crontab"
export PATH="$TMPDIR_T/bin:$PATH"

if [[ "$(command -v crontab)" != "$TMPDIR_T/bin/crontab" ]]; then
  echo "ABORT: crontab does not resolve to the fake ($(command -v crontab)); refusing to run" >&2
  exit 2
fi

PYTHON3="$(command -v python3)"

# mkcfg OUT STATE_DIR — the example config with an absolute state_dir and
# review paths that name real files (daily and weekly check them), made next
# to OUT.
mkcfg() {
  python3 -I -c '
import json, os, sys
with open(sys.argv[1], encoding="utf-8") as fh:
    data = json.load(fh)
data["state_dir"] = sys.argv[3]
for key, name in (("llm_team", "llm_team.sh"), ("team_config", "team.yaml")):
    path = os.path.join(os.path.dirname(sys.argv[2]), name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("# test double\n")
    data["review"][key] = path
with open(sys.argv[2], "w", encoding="utf-8") as fh:
    json.dump(data, fh)
' "$EXAMPLE" "$1" "$2"
}

reset_table() { rm -f "$FAKE_CRONTAB_FILE"; }
table() { cat "$FAKE_CRONTAB_FILE" 2>/dev/null; }
marker_count() { grep -c -F " # adt-inspector:$1" "$FAKE_CRONTAB_FILE" 2>/dev/null; }

run_installer() { bash "$INSTALLER" "$@" >"$TMPDIR_T/out" 2>"$TMPDIR_T/err"; }

# limited_installer ARGS — run_installer under a 2 KiB file-size limit, with
# SIGXFSZ ignored so a write past the limit fails (EFBIG) instead of killing
# the installer. The fake crontab lifts the limit for itself.
limited_installer() {
  (
    trap '' XFSZ
    ulimit -S -f 2
    run_installer "$@"
  )
}

# filler N — N comment lines of 32 bytes each.
filler() {
  local i
  for ((i = 1; i <= $1; i++)); do printf '# filler line %017d\n' "$i"; done
}

# start_from FILE — FILE as the table, no `crontab FILE` call recorded yet (see
# refused), and FAKE_CRONTAB_CHANGE_AFTER_READ's change not yet made.
start_from() {
  cp "$1" "$FAKE_CRONTAB_FILE"
  rm -f "$FAKE_CRONTAB_WRITES" "$FAKE_CRONTAB_FILE.changed"
}

# refused LABEL RC MESSAGE — the run exited 1 with MESSAGE on stderr, made no
# `crontab FILE` call and left the table equal to $TMPDIR_T/want.table.
refused() {
  assert_eq "$1: exit" "1" "$2"
  if grep -q -F -- "$3" "$TMPDIR_T/err"; then pass "$1: says why"; else fail "$1: stderr lacks '$3': $(cat "$TMPDIR_T/err")"; fi
  if [[ -e "$FAKE_CRONTAB_WRITES" ]]; then fail "$1: crontab written"; else pass "$1: no write call"; fi
  if cmp -s "$TMPDIR_T/want.table" "$FAKE_CRONTAB_FILE"; then pass "$1: table kept"; else fail "$1: table changed"; fi
}

CFG="$TMPDIR_T/inspector.json"
STATE="$TMPDIR_T/state"
mkcfg "$CFG" "$STATE"

echo "=== TC-IIT-01: installing twice leaves one line ==="
reset_table
run_installer --job daily --schedule "0 1 * * *" --config "$CFG"
assert_eq "first install exit" "0" "$?"
run_installer --job daily --schedule "0 1 * * *" --config "$CFG"
assert_eq "second install exit" "0" "$?"
assert_eq "one daily line" "1" "$(marker_count daily)"
assert_eq "table has one line" "1" "$(table | wc -l | tr -d ' ')"

echo "=== TC-IIT-02: the line holds absolute paths, single quotes and the exact marker ==="
expected="0 1 * * * PATH=\$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin '$PYTHON3' -I '$RUN_PY' daily --config '$CFG' >> '$STATE/logs/cron.log' 2>&1 # adt-inspector:daily"
assert_eq "line" "$expected" "$(table)"

echo "=== TC-IIT-03: re-install with a new schedule replaces the line ==="
run_installer --job daily --schedule "15 2 * * *" --config "$CFG"
assert_eq "exit" "0" "$?"
assert_eq "still one line" "1" "$(marker_count daily)"
assert_eq "new schedule" "15 2 * * *" "$(table | cut -d' ' -f1-5)"

echo "=== TC-IIT-04: different jobs coexist; uninstall removes only its own ==="
reset_table
run_installer --job daily --schedule "0 1 * * *" --config "$CFG"
run_installer --job weekly --schedule "30 1 * * 1" --config "$CFG"
run_installer --job watchdog --schedule "0 * * * *" --config "$CFG"
assert_eq "three lines" "3" "$(table | wc -l | tr -d ' ')"
run_installer --job weekly --uninstall
assert_eq "uninstall exit" "0" "$?"
assert_eq "daily kept" "1" "$(marker_count daily)"
assert_eq "weekly gone" "0" "$(marker_count weekly)"
assert_eq "watchdog kept" "1" "$(marker_count watchdog)"

echo "=== TC-IIT-05: other lines survive install and uninstall byte for byte ==="
reset_table
printf '%s\n' '# a comment' 'MAILTO=nobody@example.com' '*/10 * * * * /usr/bin/true # adt-inspector:daily-not' \
  '5 5 * * * echo "a  b"  # keep   spacing' > "$FAKE_CRONTAB_FILE"
cp "$FAKE_CRONTAB_FILE" "$TMPDIR_T/orig.table"
run_installer --job daily --schedule "0 1 * * *" --config "$CFG"
assert_eq "install exit" "0" "$?"
assert_eq "originals kept" "$(cat "$TMPDIR_T/orig.table")" "$(table | head -n 4)"
assert_eq "one daily line" "1" "$(grep -c -E ' # adt-inspector:daily$' "$FAKE_CRONTAB_FILE")"
run_installer --job daily --uninstall
assert_eq "uninstall exit" "0" "$?"
if cmp -s "$TMPDIR_T/orig.table" "$FAKE_CRONTAB_FILE"; then pass "table restored byte for byte"; else fail "table differs after uninstall"; fi

echo "=== TC-IIT-06: an invalid config exits 1 and leaves the crontab unchanged ==="
reset_table
printf '%s\n' '# keep me' > "$FAKE_CRONTAB_FILE"
cp "$FAKE_CRONTAB_FILE" "$TMPDIR_T/orig.table"
BAD="$TMPDIR_T/bad.json"
printf '%s\n' '{"state_dir": "'"$TMPDIR_T/badstate"'"}' > "$BAD"
run_installer --job daily --schedule "0 1 * * *" --config "$BAD"
assert_eq "exit" "1" "$?"
if cmp -s "$TMPDIR_T/orig.table" "$FAKE_CRONTAB_FILE"; then pass "crontab unchanged"; else fail "crontab changed"; fi
if [[ -e "$TMPDIR_T/badstate" ]]; then fail "no state dir may be created"; else pass "no state dir created"; fi
run_installer --job daily --schedule "0 1 * * *" --config "$TMPDIR_T/missing.json"
assert_eq "missing config exit" "1" "$?"

echo "=== TC-IIT-07: a bad schedule is refused ==="
reset_table
bad_schedules=("0 1 * * *
0 2 * * *" "0 1 * * * %" "0 1 * *" "0 1 * * * *" "@daily" "0 1 * * \$(id)" "0 1 * * *;ls")
for s in "${bad_schedules[@]}"; do
  run_installer --job daily --schedule "$s" --config "$CFG"
  rc=$?
  label="$(printf '%s' "$s" | tr '\n' '|')"
  assert_eq "refused (${label})" "1" "$rc"
done
if [[ -e "$FAKE_CRONTAB_FILE" ]]; then fail "crontab written"; else pass "crontab untouched"; fi

echo "=== TC-IIT-08: an unknown job is refused ==="
run_installer --job hourly --schedule "0 1 * * *" --config "$CFG"
assert_eq "exit" "1" "$?"
run_installer --schedule "0 1 * * *" --config "$CFG"
assert_eq "no job exit" "1" "$?"

echo "=== TC-IIT-09: a crontab read failure other than 'no crontab' exits 1, table unchanged ==="
reset_table
printf '%s\n' '# precious' > "$FAKE_CRONTAB_FILE"
cp "$FAKE_CRONTAB_FILE" "$TMPDIR_T/orig.table"
export FAKE_CRONTAB_FAIL=1
run_installer --job daily --schedule "0 1 * * *" --config "$CFG"
assert_eq "install exit" "1" "$?"
run_installer --job daily --uninstall
assert_eq "uninstall exit" "1" "$?"
unset FAKE_CRONTAB_FAIL
if cmp -s "$TMPDIR_T/orig.table" "$FAKE_CRONTAB_FILE"; then pass "table unchanged"; else fail "table changed"; fi

echo "=== TC-IIT-10: a config path with a single quote is refused ==="
reset_table
QCFG="$TMPDIR_T/it's.json"
cp "$CFG" "$QCFG"
run_installer --job daily --schedule "0 1 * * *" --config "$QCFG"
assert_eq "exit" "1" "$?"
if [[ -e "$FAKE_CRONTAB_FILE" ]]; then fail "crontab written"; else pass "crontab untouched"; fi
PCFG="$TMPDIR_T/50%.json"
cp "$CFG" "$PCFG"
run_installer --job daily --schedule "0 1 * * *" --config "$PCFG"
assert_eq "percent exit" "1" "$?"

echo "=== TC-IIT-11: --uninstall with no crontab exits 0 and writes nothing ==="
reset_table
run_installer --job daily --uninstall
assert_eq "exit" "0" "$?"
if [[ -e "$FAKE_CRONTAB_FILE" ]]; then fail "crontab written"; else pass "crontab untouched"; fi
printf '%s\n' '# only a comment' > "$FAKE_CRONTAB_FILE"
touch -d '2001-01-01 00:00:00' "$FAKE_CRONTAB_FILE"
run_installer --job daily --uninstall
assert_eq "no marker exit" "0" "$?"
assert_eq "no marker: not rewritten" "2001-01-01" "$(date -r "$FAKE_CRONTAB_FILE" +%F)"

echo "=== TC-IIT-12: the logs dir is created with mode 700 ==="
reset_table
STATE2="$TMPDIR_T/state2/deep"
CFG2="$TMPDIR_T/inspector2.json"
mkcfg "$CFG2" "$STATE2"
run_installer --job watchdog --schedule "0 * * * *" --config "$CFG2"
assert_eq "exit" "0" "$?"
assert_eq "logs mode" "700" "$(stat -c %a "$STATE2/logs")"
assert_eq "new state dir mode" "700" "$(stat -c %a "$STATE2")"
assert_eq "new state dir parent mode" "700" "$(stat -c %a "$TMPDIR_T/state2")"

echo "=== TC-IIT-13: a relative config path is stored absolute ==="
reset_table
(cd "$TMPDIR_T" && bash "$INSTALLER" --job daily --schedule "0 1 * * *" --config inspector.json >/dev/null 2>&1)
assert_eq "exit" "0" "$?"
if table | grep -q -F -- "--config '$CFG' "; then pass "absolute config path"; else fail "config path not absolute: $(table)"; fi

echo "=== TC-IIT-14: -h prints usage and exits 0 ==="
run_installer -h
assert_eq "exit" "0" "$?"
if grep -q -F -- '[--uninstall] [-h|--help]' "$TMPDIR_T/err"; then
  pass "usage names -h|--help"
else
  fail "usage lacks -h|--help: $(cat "$TMPDIR_T/err")"
fi

echo "=== TC-IIT-15: an existing state dir keeps its mode; an existing logs dir becomes 700 ==="
reset_table
STATE3="$TMPDIR_T/state3/deep"
mkdir -p "$STATE3/logs"
chmod 755 "$TMPDIR_T/state3" "$STATE3" "$STATE3/logs"
CFG3="$TMPDIR_T/inspector3.json"
mkcfg "$CFG3" "$STATE3"
run_installer --job watchdog --schedule "0 * * * *" --config "$CFG3"
assert_eq "exit" "0" "$?"
assert_eq "existing logs mode" "700" "$(stat -c %a "$STATE3/logs")"
assert_eq "existing state dir mode" "755" "$(stat -c %a "$STATE3")"
assert_eq "existing state dir parent mode" "755" "$(stat -c %a "$TMPDIR_T/state3")"

echo "=== TC-IIT-16: a read-back failure exits 1 with the new line already in place ==="
reset_table
rm -f "$FAKE_CRONTAB_FILE.written"
export FAKE_CRONTAB_FAIL_AFTER_WRITE=1
run_installer --job daily --schedule "0 2 * * *" --config "$CFG"
assert_eq "exit" "1" "$?"
unset FAKE_CRONTAB_FAIL_AFTER_WRITE
rm -f "$FAKE_CRONTAB_FILE.written"
assert_eq "line in place" "1" "$(marker_count daily)"
if table | grep -q -F -- "0 2 * * * PATH="; then pass "the new schedule"; else fail "not the new line: $(table)"; fi

echo "=== TC-IIT-17: a failed staging write exits 1 before the crontab is written ==="
STAGE_ERR="cannot stage the new crontab"
# 3,250 bytes: the copy without the daily line runs past the 2 KiB limit.
reset_table
{ filler 10; printf '%s\n' '0 3 * * * /usr/bin/true # adt-inspector:daily'; filler 90; } > "$TMPDIR_T/want.table"
start_from "$TMPDIR_T/want.table"
limited_installer --job daily --uninstall
refused "uninstall, the copy fails" "$?" "$STAGE_ERR"
start_from "$TMPDIR_T/want.table"
limited_installer --job daily --schedule "0 1 * * *" --config "$CFG"
refused "install, the copy fails" "$?" "$STAGE_ERR"
# 2,016 bytes: the copy fits under the limit, the appended job line does not.
filler 63 > "$TMPDIR_T/want.table"
start_from "$TMPDIR_T/want.table"
limited_installer --job daily --schedule "0 1 * * *" --config "$CFG"
refused "install, the final append fails" "$?" "$STAGE_ERR"

echo "=== TC-IIT-18: a table that changes between the two reads is kept, not overwritten ==="
CHANGED_ERR="crontab changed while installing; run again"
CHANGE='15 4 * * * /usr/bin/true # added by another writer'
reset_table
printf '%s\n' '# mine' '0 3 * * * /usr/bin/true # adt-inspector:daily' > "$TMPDIR_T/start.table"
{ cat "$TMPDIR_T/start.table"; printf '%s\n' "$CHANGE"; } > "$TMPDIR_T/want.table"
export FAKE_CRONTAB_CHANGE_AFTER_READ="$CHANGE"
start_from "$TMPDIR_T/start.table"
run_installer --job daily --schedule "0 1 * * *" --config "$CFG"
refused "install" "$?" "$CHANGED_ERR"
start_from "$TMPDIR_T/start.table"
run_installer --job daily --uninstall
refused "uninstall" "$?" "$CHANGED_ERR"
unset FAKE_CRONTAB_CHANGE_AFTER_READ
rm -f "$FAKE_CRONTAB_FILE.changed"

echo
echo "Results: ${PASS} passed, ${FAIL} failed"
[[ "$FAIL" -eq 0 ]]
