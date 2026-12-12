#!/bin/bash
# install-inspector-timer.sh — add, replace or remove one inspector job's line
# in the current user's crontab (docs/pipeline/inspector.md).
#
# Usage:
#   install-inspector-timer.sh --job daily|weekly|watchdog \
#       --schedule "<five cron fields>" --config <path> [--uninstall] [-h|--help]
#
# --uninstall needs only --job; it ignores --schedule and --config.
#
# The line ends with the marker "# adt-inspector:<job>", so a re-run replaces
# the job's own line and no other line is touched. cron reads the schedule in
# the host's local time zone.
#
# Exit codes: 0 success (incl. nothing to do); 1 error. A failure before the
# new table is written leaves the crontab unchanged. Right before the write the
# table is read again; if it changed since the first read, the run exits 1 and
# writes nothing. A change between that check and the write is still lost, so
# run one installer at a time. A failure of the read-back after the write exits
# 1 with the new table already installed, so the job's line may already be in
# place: check `crontab -l`, or run the installer again, which replaces that
# line.

set -uo pipefail

_SELF="${BASH_SOURCE[0]:-$0}"
SCRIPT_DIR="$(cd "$(dirname "$_SELF")" && pwd)"
RUN_PY="${SCRIPT_DIR}/inspector/run.py"
MARKER_PREFIX="# adt-inspector:"
JOBS=(daily weekly watchdog)

die() {
  echo "install-inspector-timer.sh: $*" >&2
  exit 1
}

usage() {
  echo 'Usage: install-inspector-timer.sh --job daily|weekly|watchdog --schedule "<cron>" --config <path> [--uninstall] [-h|--help]' >&2
}

JOB=""
SCHEDULE=""
CONFIG=""
UNINSTALL=false
while [[ $# -gt 0 ]]; do
  case "$1" in
    --job) [[ $# -ge 2 ]] || die "--job needs a value"; JOB="$2"; shift ;;
    --schedule) [[ $# -ge 2 ]] || die "--schedule needs a value"; SCHEDULE="$2"; shift ;;
    --config) [[ $# -ge 2 ]] || die "--config needs a value"; CONFIG="$2"; shift ;;
    --uninstall) UNINSTALL=true ;;
    -h|--help) usage; exit 0 ;;
    *) usage; die "unknown argument: $1" ;;
  esac
  shift
done

valid_job=false
for j in "${JOBS[@]}"; do
  [[ "$JOB" == "$j" ]] && valid_job=true
done
[[ "$valid_job" == true ]] || die "--job must be one of: ${JOBS[*]}"

MARKER="${MARKER_PREFIX}${JOB}"

TMP="$(mktemp -d)" || die "cannot create a temporary directory"
trap 'rm -rf "$TMP"' EXIT

# reject_unsafe LABEL VALUE — a newline, % (cron's stdin separator) or a single
# quote (it would end the quoting below) cannot be put into a cron line safely.
reject_unsafe() {
  if [[ "$2" == *$'\n'* || "$2" == *"%"* || "$2" == *"'"* ]]; then
    die "$1 contains a newline, '%' or a single quote; refusing: $2"
  fi
}

# read_crontab FILE — the current table into FILE (empty when there is none).
# Fails closed: only the "no crontab for" answer means an empty table; any
# other failure stops the run, since treating it as empty would replace the
# user's whole crontab.
read_crontab() {
  local out="$1" err="$TMP/crontab.err"
  if crontab -l >"$out" 2>"$err"; then
    return 0
  fi
  if grep -q -F "no crontab for" "$err"; then
    : >"$out"
    return 0
  fi
  die "cannot read the crontab: $(head -n 1 "$err")"
}

# drop_marker IN OUT — copy IN to OUT without this job's line(s); every other
# line is kept as it is. Sets REMOVED to the number of lines dropped. Returns 1
# when a write to OUT fails (a full disk, say): the partial copy must never be
# installed, since it would delete the lines that did not make it.
REMOVED=0
drop_marker() {
  local line
  REMOVED=0
  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ "$line" == *" ${MARKER}" ]]; then
      REMOVED=$((REMOVED + 1))
      continue
    fi
    printf '%s\n' "$line" || return 1
  done <"$1" >"$2"
}

stage_failed() {
  die "cannot stage the new crontab in ${TMP}; the crontab is unchanged"
}

# write_crontab NEW — install NEW as the table, unless the table changed since
# it was read into $TMP/current (another installer, a `crontab -e`): then exit 1
# and write nothing. crontab has no compare-and-swap, so a change between this
# check and the write is still lost; run one installer at a time.
write_crontab() {
  read_crontab "$TMP/again"
  cmp -s "$TMP/current" "$TMP/again" || die "crontab changed while installing; run again"
  crontab "$1" || die "cannot write the crontab"
}

if [[ "$UNINSTALL" == true ]]; then
  read_crontab "$TMP/current"
  drop_marker "$TMP/current" "$TMP/new" || stage_failed
  if [[ "$REMOVED" -eq 0 ]]; then
    echo "install-inspector-timer.sh: no ${JOB} line in the crontab; nothing to remove"
    exit 0
  fi
  write_crontab "$TMP/new"
  echo "install-inspector-timer.sh: removed the ${JOB} line"
  exit 0
fi

[[ -n "$SCHEDULE" ]] || die "--schedule is required"
[[ -n "$CONFIG" ]] || die "--config is required"

# Five fields of digits, '*', '/', ',' and '-': refuses a newline, '%', '@daily'
# and anything else that is not a plain numeric schedule.
[[ "$SCHEDULE" != *$'\n'* ]] || die "the schedule must be a single line"
read -r -a FIELDS <<<"$SCHEDULE"
[[ "${#FIELDS[@]}" -eq 5 ]] || die "the schedule must have exactly five fields: ${SCHEDULE}"
FIELD_RE='^[0-9*/,-]+$'
for field in "${FIELDS[@]}"; do
  [[ "$field" =~ $FIELD_RE ]] || die "bad schedule field '${field}'; use digits, '*', '/', ',' and '-' only"
done
SCHEDULE="${FIELDS[*]}"

[[ -f "$CONFIG" ]] || die "config file not found: ${CONFIG}"
CONFIG_ABS="$(cd "$(dirname "$CONFIG")" && pwd)/$(basename "$CONFIG")"

PYTHON3="$(command -v python3)" || die "python3 not found on PATH"
[[ "$PYTHON3" == /* ]] || die "python3 does not resolve to an absolute path: ${PYTHON3}"
[[ -f "$RUN_PY" ]] || die "run.py not found: ${RUN_PY}"

reject_unsafe "python3 path" "$PYTHON3"
reject_unsafe "run.py path" "$RUN_PY"
reject_unsafe "config path" "$CONFIG_ABS"

STATE_DIR="$("$PYTHON3" -I "$RUN_PY" config-check --config "$CONFIG_ABS" --job "$JOB")" \
  || die "config-check failed for job ${JOB}; the crontab is unchanged"
[[ -n "$STATE_DIR" && "$STATE_DIR" == /* ]] || die "config-check printed no absolute state_dir: ${STATE_DIR}"
reject_unsafe "state_dir" "$STATE_DIR"

# A missing state dir and its missing parents are created 0700 (umask 077);
# an existing state dir and its parents are left as they are. logs is set to
# 0700 even when it already exists (mkdir -p -m would set the mode of the
# deepest directory only, and only when it creates it).
(umask 077 && mkdir -p "${STATE_DIR}/logs") || die "cannot create ${STATE_DIR}/logs"
chmod 700 "${STATE_DIR}/logs" || die "cannot set mode 700 on ${STATE_DIR}/logs"

LINE="${SCHEDULE} PATH=\$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin '${PYTHON3}' -I '${RUN_PY}' ${JOB} --config '${CONFIG_ABS}' >> '${STATE_DIR}/logs/cron.log' 2>&1 ${MARKER}"

read_crontab "$TMP/current"
drop_marker "$TMP/current" "$TMP/new" || stage_failed
printf '%s\n' "$LINE" >>"$TMP/new" || stage_failed
write_crontab "$TMP/new"

# Read it back: exactly one line carries the marker, and it is the one above.
read_crontab "$TMP/after"
matches=0
while IFS= read -r line || [[ -n "$line" ]]; do
  if [[ "$line" == *" ${MARKER}" ]]; then
    matches=$((matches + 1))
    [[ "$line" == "$LINE" ]] || die "the installed ${JOB} line differs from the intended one"
  fi
done <"$TMP/after"
[[ "$matches" -eq 1 ]] || die "expected one ${JOB} line after install, found ${matches}"

echo "install-inspector-timer.sh: installed the ${JOB} line (${SCHEDULE}, host local time)"
