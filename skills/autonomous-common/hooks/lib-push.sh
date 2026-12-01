#!/bin/bash
# lib-push.sh — pure parsing helpers for git-push hook scripts.
#
# Used by block-push-to-main.sh (Claude PreToolUse hook, Layer 1 trunk
# protection). The emitted Layer 2 git pre-push hook is self-contained.
#
# Parser functions reuse the sibling lib.sh tokenizer when the caller has not
# already sourced it. URL normalization helpers remain self-contained.
#
# This file is sourced, not executed. No `set -e` (caller controls exit
# semantics).
#
# Bash 3.2 compatible: macOS runs these `#!/bin/bash` hooks with its system
# bash 3.2, so no extglob patterns, `${v,,}`, `local -n`, `mapfile`, negative
# subscripts, or associative arrays ([INV-154]; guarded by
# tests/unit/test-hooks-bash32.sh).

# _push_lower <text> — set _PUSH_LOWER to <text> with ASCII letters in lower
# case (git config keys and host names fold ASCII only). The `x` sentinel
# keeps trailing newlines that command substitution would strip; LC_ALL=C
# makes GNU and BSD tr agree and stops BSD tr rejecting invalid UTF-8.
_push_lower() {
  _PUSH_LOWER=$(printf '%sx' "$1" | LC_ALL=C tr '[:upper:]' '[:lower:]')
  _PUSH_LOWER="${_PUSH_LOWER%x}"
}

# ---------------------------------------------------------------------------
# parse_push_target_refspec <command>
#
# Given shell command text, echoes every destination ref-name written by each
# executable `git push`, one per line. Returns 0 when all matched pushes were
# parsed, 1 when no executable push was found, and 2 when a possible executable
# push or one of its destinations could not be determined.
#
# Handles (<current_branch> and remapping are read in the directory each push
# runs in — `cd <literal> &&`, `git -C <literal>` — see [INV-152]):
#   git push                                → <current_branch> (or push.default's target)
#   git push origin                         → <current_branch>
#   git push origin HEAD / @ / +HEAD        → <current_branch>
#   git push origin +main                   → main
#   git push origin : / +:                  → __ALL__ (matching push)
#   git push origin feat/foo                → feat/foo
#   git push -u origin feat/foo             → feat/foo
#   git push origin feat/foo:bar            → bar
#   git push origin HEAD:refs/heads/main    → refs/heads/main
#   git push origin :main                   → :main (delete; caller decides)
#   git push origin tag v1                  → refs/tags/v1
#   git push --all origin                   → __ALL__
#   git push --mirror origin                → __MIRROR__
#   git push --tags origin                  → __TAGS__
#
# Bulk markers (__ALL__, __MIRROR__) are returned uppercase-bracketed so
# callers can branch without ambiguity vs. a real ref named "all".
#
# Prepare one structured token stream for both push parsers. The hook sources
# lib.sh first, so its bounded tokenizer is available and large commands are
# scanned only once. If a copied standalone lib-push.sh cannot find lib.sh, its
# minimal split is marked malformed so target parsing fails closed rather than
# treating the first physical line as authoritative.
_push_prepare_command_tokens() {
  local command="$1"
  local token library_dir

  if [[ "${_PUSH_PREPARED_COMMAND+x}" == "x" &&
    "$_PUSH_PREPARED_COMMAND" == "$command" ]]; then
    return 0
  fi

  _PUSH_TOKEN_TYPES=()
  _PUSH_TOKEN_VALUES=()
  _PUSH_TOKEN_QUOTES=()
  _PUSH_TOKEN_ANSI=()
  _PUSH_TOKEN_UNSAFE=()
  _PUSH_TOKEN_MALFORMED=0
  _PUSH_STAGE_TABLE_READY=0
  _PUSH_STAGE_BY_TOKEN=()
  _PUSH_STAGE_NEXT_PIPES=()
  _PUSH_STAGE_PROCESS_SUBS=()
  _PUSH_STAGE_RESULTS=()
  _PUSH_PIPE_RESULT_LIMITS=()
  _PUSH_PIPE_RESULTS=()
  _PUSH_PIPE_SCAN_ENDS=()
  _PUSH_PROCESS_SUB_RESULTS=()

  if ! declare -F _resolve_git_command_tokenize >/dev/null 2>&1; then
    library_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
    if [[ -r "$library_dir/lib.sh" ]]; then
      # shellcheck source=lib.sh
      source "$library_dir/lib.sh"
    fi
  fi

  if declare -F _resolve_git_command_tokenize >/dev/null 2>&1; then
    _resolve_git_command_tokenize "$command" 1
    _PUSH_TOKEN_TYPES=("${_RGCC_TOKEN_TYPES[@]}")
    _PUSH_TOKEN_VALUES=("${_RGCC_TOKEN_VALUES[@]}")
    _PUSH_TOKEN_QUOTES=("${_RGCC_TOKEN_QUOTES[@]}")
    _PUSH_TOKEN_ANSI=("${_RGCC_TOKEN_ANSI[@]}")
    _PUSH_TOKEN_UNSAFE=("${_RGCC_TOKEN_UNQUOTED_UNSAFE[@]}")
    _PUSH_TOKEN_MALFORMED="${_RGCC_MALFORMED:-0}"
  else
    read -ra _PUSH_TOKEN_VALUES <<<"$command"
    _PUSH_TOKEN_MALFORMED=1
    for token in "${_PUSH_TOKEN_VALUES[@]}"; do
      _PUSH_TOKEN_TYPES+=("word")
      _PUSH_TOKEN_QUOTES+=("unquoted")
      _PUSH_TOKEN_ANSI+=("0")
      case "$token" in
        *['$`\\']*) _PUSH_TOKEN_UNSAFE+=("1") ;;
        *) _PUSH_TOKEN_UNSAFE+=("0") ;;
      esac
    done
  fi

  _PUSH_PREPARED_COMMAND="$command"
}

_push_token_static_value() {
  local index="$1"
  local value="${_PUSH_TOKEN_VALUES[index]:-}"
  local quote_kind="${_PUSH_TOKEN_QUOTES[index]:-}"

  [[ "${_PUSH_TOKEN_TYPES[index]:-}" == "word" ]] || return 1
  [[ "${_PUSH_TOKEN_ANSI[index]:-0}" == "0" ]] || return 1
  [[ "${_PUSH_TOKEN_UNSAFE[index]:-0}" == "0" ]] || return 1
  [[ "$quote_kind" != "mixed" ]] || return 1
  [[ "$value" != *'$'* && "$value" != *'`'* &&
    "$value" != *$'\n'* && "$value" != *$'\r'* &&
    "$value" != *$'\t'* ]] || return 1
  _PUSH_STATIC_VALUE="$value"
}

_push_token_unquoted_static_value() {
  [[ "${_PUSH_TOKEN_QUOTES[$1]:-}" == "unquoted" ]] || return 1
  _push_token_static_value "$1"
}

_push_token_is_assignment() {
  local index="$1"
  local value="${_PUSH_TOKEN_VALUES[index]:-}"

  [[ "${_PUSH_TOKEN_TYPES[index]:-}" == "word" ]] || return 1
  [[ "${_PUSH_TOKEN_ANSI[index]:-0}" == "0" ]] || return 1
  [[ "${_PUSH_TOKEN_UNSAFE[index]:-0}" == "0" ]] || return 1
  [[ "$value" != *'$'* && "$value" != *'`'* ]] || return 1
  [[ "$value" =~ ^[A-Za-z_][A-Za-z0-9_]*= ]]
}

_push_token_raw_unquoted_is() {
  [[ "${_PUSH_TOKEN_TYPES[$1]:-}" == "word" ]] &&
    [[ "${_PUSH_TOKEN_QUOTES[$1]:-}" == "unquoted" ]] &&
    [[ "${_PUSH_TOKEN_VALUES[$1]:-}" == "$2" ]]
}

_push_token_is_redirection() {
  local index="$1"
  local value="${_PUSH_TOKEN_VALUES[index]:-}"
  local exact_re='^([0-9]+|\{[A-Za-z_][A-Za-z0-9_]*\})?(>>|>\||>|<<-|<<<|<<|<>|<|>&|<&|&>>|&>)$'
  local attached_re='^([0-9]+|\{[A-Za-z_][A-Za-z0-9_]*\})?(>>|>\||>|<<-|<<<|<<|<>|<|>&|<&|&>>|&>).+$'

  [[ "${_PUSH_TOKEN_TYPES[index]:-}" == "word" ]] || return 1
  [[ "${_PUSH_TOKEN_QUOTES[index]:-}" == "unquoted" ]] || return 1
  if [[ "$value" =~ $exact_re ]]; then
    _PUSH_REDIRECTION_CONSUMES_NEXT=1
    return 0
  fi
  if [[ "$value" =~ $attached_re ]]; then
    _PUSH_REDIRECTION_CONSUMES_NEXT=0
    return 0
  fi
  return 1
}

_push_token_has_executable_expansion() {
  local value="${_PUSH_TOKEN_VALUES[$1]:-}"
  local without_arithmetic="${value//\$\(\(/}"
  [[ "$without_arithmetic" == *'$('* || "$value" == *'`'* ||
    "$value" == *'<('* || "$value" == *'>('* ]]
}

_push_skip_redirection() {
  local index="$1" end="$2"

  _push_token_is_redirection "$index" || return 1
  _PUSH_AFTER_REDIRECTION=$((index + 1))
  if (( _PUSH_REDIRECTION_CONSUMES_NEXT == 1 )); then
    (( index + 1 < end )) || return 2
    _push_token_is_redirection "$((index + 1))" && return 2
    _push_token_has_executable_expansion "$((index + 1))" && return 2
    _PUSH_AFTER_REDIRECTION=$((index + 2))
  elif _push_token_has_executable_expansion "$index"; then
    return 2
  fi
  return 0
}

_push_shell_command_name_executes_input() {
  case "$1" in
    sh|*/sh|ash|*/ash|bash|*/bash|csh|*/csh|dash|*/dash|fish|*/fish|\
      hush|*/hush|ksh|*/ksh|mksh|*/mksh|posh|*/posh|tcsh|*/tcsh|\
      yash|*/yash|zsh|*/zsh|\
      eval|source|'.'|python|python[0-9]*|*/python|*/python[0-9]*|\
      node|*/node|ruby|*/ruby|perl|*/perl)
      return 0
      ;;
  esac
  return 1
}

_push_shell_command_name_is_data_only() {
  case "$1" in
    ':'|'['|'[['|base32|base64|cat|cd|cksum|column|comm|cut|dd|diff|echo|\
      expand|false|fmt|fold|gh|grep|egrep|fgrep|head|hexdump|iconv|jq|\
      md5sum|nl|od|paste|printf|read|rev|sha1sum|sha224sum|sha256sum|\
      sha384sum|sha512sum|sort|strings|tac|tail|tee|test|tr|true|\
      unexpand|uniq|wc|xxd)
      return 0
      ;;
  esac
  return 1
}

_push_static_command_text_executes_input() {
  local command="$1"
  local n
  local _PUSH_PREPARED_COMMAND=""
  local _PUSH_TOKEN_MALFORMED=0
  local -a _PUSH_TOKEN_TYPES=()
  local -a _PUSH_TOKEN_VALUES=()
  local -a _PUSH_TOKEN_QUOTES=()
  local -a _PUSH_TOKEN_ANSI=()
  local -a _PUSH_TOKEN_UNSAFE=()
  local _PUSH_STAGE_TABLE_READY=0
  local -a _PUSH_STAGE_BY_TOKEN=()
  local -a _PUSH_STAGE_NEXT_PIPES=()
  local -a _PUSH_STAGE_PROCESS_SUBS=()
  local -a _PUSH_STAGE_RESULTS=()
  local -a _PUSH_PIPE_RESULT_LIMITS=()
  local -a _PUSH_PIPE_RESULTS=()
  local -a _PUSH_PIPE_SCAN_ENDS=()
  local -a _PUSH_PROCESS_SUB_RESULTS=()

  _push_prepare_command_tokens "$command"
  n=${#_PUSH_TOKEN_VALUES[@]}
  (( n > 0 )) || return 1
  _push_command_executes_standard_input 0 "$n"
}

_push_env_split_command_text() {
  local split_text="$1" start="$2" end="$3"
  local i quoted

  _PUSH_ENV_SPLIT_COMMAND="$split_text"
  for ((i = start; i < end; i++)); do
    _push_token_static_value "$i" || return 1
    printf -v quoted '%q' "$_PUSH_STATIC_VALUE"
    _PUSH_ENV_SPLIT_COMMAND+=" $quoted"
  done
}

_push_env_split_option_command() {
  local index="$1" end="$2"
  local option="${_PUSH_TOKEN_VALUES[index]:-}"
  local body prefix split_text start

  [[ "${_PUSH_TOKEN_TYPES[index]:-}" == "word" &&
    "${_PUSH_TOKEN_ANSI[index]:-0}" == "0" &&
    "${_PUSH_TOKEN_UNSAFE[index]:-0}" == "0" &&
    "$option" != *'$'* && "$option" != *'`'* ]] || return 2

  start=$((index + 1))
  case "$option" in
    --split-string=*)
      split_text="${option#*=}"
      ;;
    -S|--split-string)
      (( start < end )) || return 2
      _push_token_static_value "$start" || return 2
      split_text="$_PUSH_STATIC_VALUE"
      ((start++))
      ;;
    -?*)
      [[ "$option" != --* ]] || return 1
      body="${option#-}"
      [[ "$body" == *S* ]] || return 1
      prefix="${body%%S*}"
      [[ "$prefix" != *[!i0v]* ]] || return 1
      split_text="${body#*S}"
      if [[ -z "$split_text" ]]; then
        (( start < end )) || return 2
        _push_token_static_value "$start" || return 2
        split_text="$_PUSH_STATIC_VALUE"
        ((start++))
      fi
      ;;
    *)
      return 1
      ;;
  esac

  _push_env_split_command_text "$split_text" "$start" "$end" || return 2
}

_push_sed_command_executes_standard_input() {
  local j="$1" end="$2"
  local value script
  local program_supplied=0

  ((j++))
  while (( j < end )); do
    _push_token_static_value "$j" || return 0
    value="$_PUSH_STATIC_VALUE"
    case "$value" in
      -e|--expression)
        (( j + 1 < end )) || return 0
        _push_token_static_value "$((j + 1))" || return 0
        script="$_PUSH_STATIC_VALUE"
        # sed's lowercase e command/flag executes generated shell text.
        [[ "$script" != *e* ]] || return 0
        program_supplied=1
        j=$((j + 2))
        ;;
      --expression=*)
        script="${value#*=}"
        [[ "$script" != *e* ]] || return 0
        program_supplied=1
        ((j++))
        ;;
      -f|--file|-f?*|--file=*)
        return 0
        ;;
      -l|--line-length)
        (( j + 1 < end )) || return 0
        _push_token_static_value "$((j + 1))" || return 0
        j=$((j + 2))
        ;;
      -i|--in-place)
        return 0
        ;;
      -l?*|--line-length=*|-n|--quiet|--silent|-E|-r|\
        --regexp-extended|-s|--separate|-u|--unbuffered|-z|--null-data|\
        --debug|--sandbox|-i?*|--in-place=*)
        ((j++))
        ;;
      --)
        ((j++))
        if (( program_supplied == 0 )); then
          (( j < end )) || return 0
          _push_token_static_value "$j" || return 0
          script="$_PUSH_STATIC_VALUE"
          [[ "$script" != *e* ]] || return 0
          program_supplied=1
          ((j++))
        fi
        ;;
      -*)
        return 0
        ;;
      *)
        if (( program_supplied == 0 )); then
          script="$value"
          [[ "$script" != *e* ]] || return 0
          program_supplied=1
        fi
        ((j++))
        ;;
    esac
  done
  (( program_supplied == 1 )) || return 0
  return 1
}

_push_awk_command_executes_standard_input() {
  local j="$1" end="$2"
  local value program
  local options=1

  ((j++))
  while (( j < end )); do
    if _push_token_static_value "$j"; then
      value="$_PUSH_STATIC_VALUE"
    elif [[ "${_PUSH_TOKEN_QUOTES[j]:-}" == "single" &&
      "${_PUSH_TOKEN_ANSI[j]:-0}" == "0" ]]; then
      value="${_PUSH_TOKEN_VALUES[j]:-}"
    else
      return 0
    fi

    if (( options == 1 )); then
      case "$value" in
        -F|--field-separator|-v|--assign)
          (( j + 1 < end )) || return 0
          _push_token_static_value "$((j + 1))" || return 0
          j=$((j + 2))
          continue
          ;;
        -F?*|-v?*|--field-separator=*|--assign=*)
          ((j++))
          continue
          ;;
        --)
          options=0
          ((j++))
          continue
          ;;
        -*)
          return 0
          ;;
      esac
    fi

    program="$value"
    [[ "$program" != *@include* && "$program" != *@load* ]] || return 0
    [[ ! "$program" =~ system[[:space:]]*\( && "$program" != *'|'* ]] ||
      return 0
    return 1
  done
  return 0
}

_push_static_command_text_contains_push() {
  if declare -F _shell_static_code_contains_git_operation >/dev/null 2>&1; then
    _shell_static_code_contains_git_operation "push" "$1"
    return
  fi
  _conservative_shell_text_contains_git_operation "push" "$1"
}

_push_simple_command_executes_standard_input() {
  local j="$1" end="$2"
  local value command_name option rc

  while (( j < end )); do
    if _push_skip_redirection "$j" "$end"; then
      j="$_PUSH_AFTER_REDIRECTION"
      continue
    else
      rc=$?
      (( rc != 2 )) || return 0
    fi
    if _push_token_is_assignment "$j"; then
      ((j++))
      continue
    fi
    _push_token_static_value "$j" || return 0
    value="$_PUSH_STATIC_VALUE"
    command_name="${value##*/}"
    case "$command_name" in
      '!'|if|then|elif|else|do|while|until|'{')
        ((j++))
        ;;
      command)
        ((j++))
        while (( j < end )); do
          _push_token_static_value "$j" || return 0
          case "$_PUSH_STATIC_VALUE" in
            -p|--) ((j++)) ;;
            -v|-V) return 1 ;;
            *) break ;;
          esac
        done
        ;;
      exec)
        ((j++))
        while (( j < end )); do
          _push_token_static_value "$j" || return 0
          case "$_PUSH_STATIC_VALUE" in
            -a)
              (( j + 1 < end )) || return 0
              j=$((j + 2))
              ;;
            -c|-l|--) ((j++)) ;;
            *) break ;;
          esac
        done
        ;;
      nohup|time)
        ((j++))
        while (( j < end )); do
          _push_token_static_value "$j" || return 0
          option="$_PUSH_STATIC_VALUE"
          [[ "$option" == -* ]] || break
          case "$option" in
            -o|--output|-f|--format)
              (( j + 1 < end )) || return 0
              j=$((j + 2))
              ;;
            *) ((j++)) ;;
          esac
        done
        ;;
      timeout)
        ((j++))
        while (( j < end )); do
          _push_token_static_value "$j" || return 0
          option="$_PUSH_STATIC_VALUE"
          [[ "$option" == -* ]] || break
          case "$option" in
            -k|-s|--kill-after|--signal)
              (( j + 1 < end )) || return 0
              j=$((j + 2))
              ;;
            *) ((j++)) ;;
          esac
        done
        (( j < end )) || return 0
        ((j++))
        ;;
      stdbuf)
        ((j++))
        while (( j < end )); do
          _push_token_static_value "$j" || return 0
          option="$_PUSH_STATIC_VALUE"
          case "$option" in
            -i|-o|-e|--input|--output|--error)
              (( j + 1 < end )) || return 0
              j=$((j + 2))
              ;;
            -i*|-o*|-e*|--input=*|--output=*|--error=*|--) ((j++)) ;;
            *) break ;;
          esac
        done
        ;;
      env)
        ((j++))
        while (( j < end )); do
          if _push_token_is_assignment "$j"; then
            ((j++))
            continue
          fi
          if _push_env_split_option_command "$j" "$end"; then
            _push_static_command_text_executes_input "$_PUSH_ENV_SPLIT_COMMAND"
            return
          else
            rc=$?
            (( rc != 2 )) || return 0
          fi
          _push_token_static_value "$j" || return 0
          option="$_PUSH_STATIC_VALUE"
          case "$option" in
            -u|-C|-a|-f|--unset|--chdir|--argv0|--file)
              (( j + 1 < end )) || return 0
              j=$((j + 2))
              ;;
            -u?*|-C?*|-a?*|-f?*|--unset=*|--chdir=*|--argv0=*|--file=*|\
              -i|--ignore-environment|\
              -0|--null|-v|--debug|--)
              ((j++))
              ;;
            *) break ;;
          esac
        done
        ;;
      sudo)
        ((j++))
        while (( j < end )); do
          _push_token_static_value "$j" || return 0
          option="$_PUSH_STATIC_VALUE"
          case "$option" in
            -u|-g|-h|-p|-C|-T|-r|-t|--user|--group|--host|--prompt|\
              --chdir|--command-timeout|--role|--type)
              (( j + 1 < end )) || return 0
              j=$((j + 2))
              ;;
            --*=*|-u*|-g*|-h*|-p*|-C*|-T*|-r*|-t*|--) ((j++)) ;;
            -*) ((j++)) ;;
            *) break ;;
          esac
        done
        ;;
      ssh)
        ((j++))
        while (( j < end )); do
          _push_token_static_value "$j" || return 0
          option="$_PUSH_STATIC_VALUE"
          [[ "$option" == -* ]] || break
          case "$option" in
            -B|-b|-c|-D|-E|-e|-F|-I|-i|-J|-L|-l|-m|-O|-o|-p|-Q|-R|-S|-W|-w)
              (( j + 1 < end )) || return 0
              j=$((j + 2))
              ;;
            -*) ((j++)) ;;
          esac
        done
        (( j < end )) || return 0
        ((j++))
        (( j < end )) || return 0
        if (( j + 1 == end )) &&
          _push_token_static_value "$j" &&
          [[ "$_PUSH_STATIC_VALUE" == *[[:space:]]* ]]; then
          _push_static_command_text_executes_input "$_PUSH_STATIC_VALUE"
          return
        fi
        _push_command_executes_standard_input "$j" "$end"
        return
        ;;
      xargs)
        ((j++))
        while (( j < end )); do
          _push_token_static_value "$j" || return 0
          option="$_PUSH_STATIC_VALUE"
          [[ "$option" == -* ]] || break
          case "$option" in
            -a|-E|-I|-L|-n|-P|-s|-d|--arg-file|--eof|--replace|\
              --max-lines|--max-args|--max-procs|--max-chars|--delimiter|\
              --process-slot-var)
              (( j + 1 < end )) || return 0
              j=$((j + 2))
              ;;
            -a*|-E*|-I*|-L*|-n*|-P*|-s*|-d*|--*=*|--) ((j++)) ;;
            -*) ((j++)) ;;
          esac
        done
        (( j < end )) || return 1
        local _PUSH_XARGS_APPENDS_ARGS=1
        _push_command_executes_standard_input "$j" "$end"
        return
        ;;
      nice)
        ((j++))
        while (( j < end )); do
          _push_token_static_value "$j" || return 0
          option="$_PUSH_STATIC_VALUE"
          case "$option" in
            -n|--adjustment)
              (( j + 1 < end )) || return 0
              j=$((j + 2))
              ;;
            -n?*|--adjustment=*|-[0-9]*|--) ((j++)) ;;
            -*) ((j++)) ;;
            *) break ;;
          esac
        done
        (( j < end )) || return 1
        _push_command_executes_standard_input "$j" "$end"
        return
        ;;
      setsid)
        ((j++))
        while (( j < end )); do
          _push_token_static_value "$j" || return 0
          option="$_PUSH_STATIC_VALUE"
          case "$option" in
            -c|-f|-w|--ctty|--fork|--wait|--) ((j++)) ;;
            -*) ((j++)) ;;
            *) break ;;
          esac
        done
        (( j < end )) || return 1
        _push_command_executes_standard_input "$j" "$end"
        return
        ;;
      ionice)
        ((j++))
        while (( j < end )); do
          _push_token_static_value "$j" || return 0
          option="$_PUSH_STATIC_VALUE"
          case "$option" in
            -c|-n|-p|-P|-u|--class|--classdata|--pid|--pgid|--uid)
              (( j + 1 < end )) || return 0
              j=$((j + 2))
              ;;
            -c?*|-n?*|-p?*|-P?*|-u?*|--*=*|-t|--ignore|--) ((j++)) ;;
            -*) ((j++)) ;;
            *) break ;;
          esac
        done
        (( j < end )) || return 1
        _push_command_executes_standard_input "$j" "$end"
        return
        ;;
      busybox)
        ((j++))
        (( j < end )) || return 1
        _push_command_executes_standard_input "$j" "$end"
        return
        ;;
      sed)
        _push_sed_command_executes_standard_input "$j" "$end"
        return
        ;;
      awk|gawk|mawk|nawk)
        _push_awk_command_executes_standard_input "$j" "$end"
        return
        ;;
      *)
        _push_shell_command_name_executes_input "$command_name" && return 0
        _push_shell_command_name_is_data_only "$command_name" && return 1
        return 0
        ;;
    esac
  done
  [[ "${_PUSH_XARGS_APPENDS_ARGS:-0}" == "1" ]] && return 0
  return 1
}

_push_command_executes_standard_input() {
  local start="$1" end="$2"
  local i="$start" simple_end value
  local command_position=1
  local loop_header=0
  local case_depth=0
  local case_pattern=0

  while (( i < end )); do
    if [[ "${_PUSH_TOKEN_TYPES[i]:-}" == "operator" ]]; then
      value="${_PUSH_TOKEN_VALUES[i]:-}"
      if (( case_pattern == 1 )); then
        if [[ "$value" == ")" ]]; then
          case_pattern=0
          command_position=1
        fi
        ((i++))
        continue
      fi
      case "$value" in
        '('|'&&'|'||'|'|'|'|&'|'&')
          command_position=1
          ;;
        ')')
          command_position=0
          ;;
        ';')
          if (( case_depth > 0 && i + 1 < end )) &&
            [[ "${_PUSH_TOKEN_TYPES[i+1]:-}" == "operator" &&
              "${_PUSH_TOKEN_VALUES[i+1]:-}" == ";" ]]; then
            case_pattern=1
            command_position=0
            i=$((i + 2))
            continue
          fi
          command_position=1
          ;;
      esac
      ((i++))
      continue
    fi

    if (( case_pattern == 1 )); then
      if _push_token_static_value "$i" &&
        [[ "$_PUSH_STATIC_VALUE" == "esac" ]]; then
        (( case_depth > 0 )) && ((case_depth--))
        case_pattern=0
      fi
      command_position=0
      ((i++))
      continue
    fi

    if (( loop_header == 1 )); then
      if _push_token_static_value "$i" &&
        [[ "$_PUSH_STATIC_VALUE" == "do" ]]; then
        loop_header=0
        command_position=1
      fi
      ((i++))
      continue
    fi

    (( command_position == 1 )) || {
      ((i++))
      continue
    }
    if _push_token_raw_unquoted_is "$i" "{"; then
      command_position=1
      ((i++))
      continue
    fi
    if _push_token_raw_unquoted_is "$i" "}"; then
      command_position=0
      ((i++))
      continue
    fi
    _push_token_static_value "$i" || return 0
    value="$_PUSH_STATIC_VALUE"
    case "$value" in
      for|select)
        loop_header=1
        command_position=0
        ((i++))
        ;;
      case)
        ((case_depth++))
        case_pattern=1
        command_position=0
        ((i++))
        ;;
      '!'|if|then|elif|else|do|while|until)
        command_position=1
        ((i++))
        ;;
      fi|done|'esac')
        if (( case_depth > 0 )) && [[ "$value" == "esac" ]]; then
          ((case_depth--))
        fi
        command_position=0
        ((i++))
        ;;
      *)
        simple_end=$((i + 1))
        while (( simple_end < end )) &&
          [[ "${_PUSH_TOKEN_TYPES[simple_end]:-}" != "operator" ]]; do
          ((simple_end++))
        done
        _push_simple_command_executes_standard_input \
          "$i" "$simple_end" && return 0
        i="$simple_end"
        command_position=0
        ;;
    esac
  done
  return 1
}

_push_process_substitution_executes_input_uncached() {
  local opener_index="$1"
  local paren_index=$((opener_index + 1))
  local body_start=$((opener_index + 2))
  local i depth=1 n=${#_PUSH_TOKEN_VALUES[@]}
  local start end next_pipe

  [[ "${_PUSH_TOKEN_TYPES[opener_index]:-}" == "word" &&
    "${_PUSH_TOKEN_VALUES[opener_index]:-}" == ">" ]] || return 1
  [[ "${_PUSH_TOKEN_TYPES[paren_index]:-}" == "operator" &&
    "${_PUSH_TOKEN_VALUES[paren_index]:-}" == "(" ]] || return 1

  for ((i = body_start; i < n; i++)); do
    [[ "${_PUSH_TOKEN_TYPES[i]:-}" == "operator" ]] || continue
    case "${_PUSH_TOKEN_VALUES[i]:-}" in
      '(') ((depth++)) ;;
      ')')
        ((depth--))
        if (( depth == 0 )); then
          (( body_start < i )) || return 0
          _push_pipeline_stage_bounds "$((body_start - 1))" "$i"
          start="$_PUSH_PIPELINE_STAGE_START"
          end="$_PUSH_PIPELINE_STAGE_END"
          next_pipe="$_PUSH_PIPELINE_NEXT_PIPE"
          (( start < end )) || return 0
          _push_command_executes_standard_input "$start" "$end" && return 0
          if (( next_pipe >= 0 )); then
            _push_pipeline_consumer_executes_input "$next_pipe" "$i"
            return
          fi
          return 1
        fi
        ;;
    esac
  done
  return 0
}

_push_process_substitution_executes_input() {
  local opener_index="$1"
  local cached="${_PUSH_PROCESS_SUB_RESULTS[opener_index]:--1}"
  local result

  if (( cached >= 0 )); then
    return "$cached"
  fi
  if _push_process_substitution_executes_input_uncached "$opener_index"; then
    result=0
  else
    result=1
  fi
  _PUSH_PROCESS_SUB_RESULTS[opener_index]="$result"
  return "$result"
}

_push_pipeline_has_executing_process_substitution() {
  local pipe_index="$1"
  local n="${2:-${#_PUSH_TOKEN_VALUES[@]}}"
  local i

  for ((i = pipe_index + 1; i + 1 < n; i++)); do
    if _push_process_substitution_executes_input "$i"; then
      return 0
    fi
    if [[ "${_PUSH_TOKEN_TYPES[i]:-}" == "operator" ]]; then
      case "${_PUSH_TOKEN_VALUES[i]:-}" in
        '|'|'|&'|'&&'|'||'|';'|'&') return 1 ;;
      esac
    fi
  done
  return 1
}

_push_pipeline_stage_bounds() {
  local pipe_index="$1"
  local n="${2:-${#_PUSH_TOKEN_VALUES[@]}}"
  local start=$((pipe_index + 1))
  local i
  local value top_end top_index
  local paren_depth=0
  local command_position=1
  local has_executing_process_sub=0
  local -a compound_ends=()

  _PUSH_PIPELINE_STAGE_START="$start"
  _PUSH_PIPELINE_STAGE_END="$n"
  _PUSH_PIPELINE_NEXT_PIPE=-1
  _PUSH_PIPELINE_STAGE_PROCESS_SUB=0

  for ((i = start; i < n; i++)); do
    if [[ "${_PUSH_TOKEN_TYPES[i]:-}" == "operator" ]]; then
      value="${_PUSH_TOKEN_VALUES[i]:-}"
      case "$value" in
        '(')
          ((paren_depth++))
          command_position=1
          continue
          ;;
        ')')
          if (( paren_depth > 0 )); then
            ((paren_depth--))
            continue
          fi
          if (( ${#compound_ends[@]} == 0 )); then
            _PUSH_PIPELINE_STAGE_END="$i"
            _PUSH_PIPELINE_STAGE_PROCESS_SUB="$has_executing_process_sub"
            return 0
          fi
          ;;
      esac
      (( paren_depth == 0 )) || continue
      if (( ${#compound_ends[@]} == 0 )); then
        case "$value" in
          '|'|'|&')
            _PUSH_PIPELINE_STAGE_END="$i"
            _PUSH_PIPELINE_NEXT_PIPE="$i"
            _PUSH_PIPELINE_STAGE_PROCESS_SUB="$has_executing_process_sub"
            return 0
            ;;
          '&&'|'||'|';'|'&')
            _PUSH_PIPELINE_STAGE_END="$i"
            _PUSH_PIPELINE_STAGE_PROCESS_SUB="$has_executing_process_sub"
            return 0
            ;;
        esac
      fi
      command_position=1
      continue
    fi

    if (( paren_depth == 0 && ${#compound_ends[@]} == 0 )); then
      if _push_process_substitution_executes_input "$i"; then
        has_executing_process_sub=1
      fi
      # The nested scan reuses these output globals; restore this stage before
      # continuing its boundary walk.
      _PUSH_PIPELINE_STAGE_START="$start"
      _PUSH_PIPELINE_STAGE_END="$n"
      _PUSH_PIPELINE_NEXT_PIPE=-1
    fi
    (( paren_depth == 0 && command_position == 1 )) || {
      command_position=0
      continue
    }
    if _push_token_raw_unquoted_is "$i" "{"; then
      compound_ends+=("}")
      command_position=1
      continue
    fi
    if _push_token_raw_unquoted_is "$i" "}"; then
      if (( ${#compound_ends[@]} > 0 )); then
        top_index=$((${#compound_ends[@]} - 1))
        top_end="${compound_ends[top_index]}"
        if [[ "$top_end" == "}" ]]; then
          unset 'compound_ends[top_index]'
        fi
      fi
      command_position=0
      continue
    fi
    if _push_token_static_value "$i"; then
      value="$_PUSH_STATIC_VALUE"
      if (( ${#compound_ends[@]} > 0 )); then
        top_index=$((${#compound_ends[@]} - 1))
        top_end="${compound_ends[top_index]}"
        if [[ "$value" == "$top_end" ]]; then
          unset 'compound_ends[top_index]'
          command_position=0
          continue
        fi
      fi
      case "$value" in
        while|until|for|select) compound_ends+=("done") ;;
        if) compound_ends+=("fi") ;;
        case) compound_ends+=("esac") ;;
      esac
    fi
    command_position=0
  done
  _PUSH_PIPELINE_STAGE_PROCESS_SUB="$has_executing_process_sub"
}

_push_pipeline_consumer_executes_input() {
  local pipe_index="$1"
  local limit="${2:-${#_PUSH_TOKEN_VALUES[@]}}"
  local start end next_pipe result=1 scan_end="$limit"
  local cached_limit="${_PUSH_PIPE_RESULT_LIMITS[pipe_index]:--1}"
  local cached_result="${_PUSH_PIPE_RESULTS[pipe_index]:--1}"

  # Each pipe token belongs to one pipeline. Memoizing its transitive consumer
  # result keeps both top-level and grouped pipelines linear.
  if (( cached_limit == limit && cached_result >= 0 )); then
    _PUSH_PIPELINE_SCAN_END="${_PUSH_PIPE_SCAN_ENDS[pipe_index]:-$limit}"
    return "$cached_result"
  fi
  _PUSH_PIPELINE_SCAN_END="$limit"
  _push_pipeline_stage_bounds "$pipe_index" "$limit"
  start="$_PUSH_PIPELINE_STAGE_START"
  end="$_PUSH_PIPELINE_STAGE_END"
  next_pipe="$_PUSH_PIPELINE_NEXT_PIPE"

  if _push_pipeline_has_executing_process_substitution \
    "$pipe_index" "$limit"; then
    result=0
  elif (( start >= end )); then
    result=0
  elif _push_command_executes_standard_input "$start" "$end"; then
    result=0
  elif (( next_pipe >= 0 )); then
    if _push_pipeline_consumer_executes_input "$next_pipe" "$limit"; then
      result=0
    fi
    scan_end="$_PUSH_PIPELINE_SCAN_END"
  else
    scan_end="$end"
  fi

  _PUSH_PIPE_RESULT_LIMITS[pipe_index]="$limit"
  _PUSH_PIPE_RESULTS[pipe_index]="$result"
  _PUSH_PIPE_SCAN_ENDS[pipe_index]="$scan_end"
  _PUSH_PIPELINE_SCAN_END="$scan_end"
  return "$result"
}

_push_prepare_pipeline_stage_table() {
  local n="${#_PUSH_TOKEN_VALUES[@]}"
  local boundary=-1 start end next_pipe process_sub
  local stage_index=0 i

  (( ${_PUSH_STAGE_TABLE_READY:-0} == 0 )) || return 0

  while (( boundary < n )); do
    _push_pipeline_stage_bounds "$boundary" "$n"
    start="$_PUSH_PIPELINE_STAGE_START"
    end="$_PUSH_PIPELINE_STAGE_END"
    next_pipe="$_PUSH_PIPELINE_NEXT_PIPE"
    process_sub="${_PUSH_PIPELINE_STAGE_PROCESS_SUB:-0}"
    (( end > boundary )) || break
    _PUSH_STAGE_NEXT_PIPES[stage_index]="$next_pipe"
    _PUSH_STAGE_PROCESS_SUBS[stage_index]="$process_sub"
    _PUSH_STAGE_RESULTS[stage_index]=-1
    for ((i = start; i < end; i++)); do
      _PUSH_STAGE_BY_TOKEN[i]="$stage_index"
    done
    ((stage_index++))
    boundary="$end"
  done
  _PUSH_STAGE_TABLE_READY=1
}

_push_enclosing_pipeline_consumer_executes_input() {
  local segment_start="$1"
  local n="${#_PUSH_TOKEN_VALUES[@]}"
  local stage_index result next_pipe

  _push_prepare_pipeline_stage_table
  stage_index="${_PUSH_STAGE_BY_TOKEN[segment_start]:--1}"
  (( stage_index >= 0 )) || return 1
  result="${_PUSH_STAGE_RESULTS[stage_index]:--1}"
  if (( result >= 0 )); then
    return "$result"
  fi

  result=1
  if (( ${_PUSH_STAGE_PROCESS_SUBS[stage_index]:-0} == 1 )); then
    result=0
  else
    next_pipe="${_PUSH_STAGE_NEXT_PIPES[stage_index]:--1}"
    if (( next_pipe >= 0 )) &&
      _push_pipeline_consumer_executes_input "$next_pipe" "$n"; then
      result=0
    fi
  fi
  _PUSH_STAGE_RESULTS[stage_index]="$result"
  return "$result"
}

_push_next_token_is_definite_other_operation() {
  local index="$1" end="$2"
  local i candidate rc

  (( index < end )) || return 1
  for ((i = index; i < end; i++)); do
    _push_token_static_value "$i" || continue
    [[ "$_PUSH_STATIC_VALUE" == "push" ]] && return 1
  done

  i="$index"
  while (( i < end )); do
    if _push_skip_redirection "$i" "$end"; then
      i="$_PUSH_AFTER_REDIRECTION"
      continue
    else
      rc=$?
      (( rc != 2 )) || return 1
    fi
    _push_token_static_value "$i" || return 1
    candidate="$_PUSH_STATIC_VALUE"
    case "$candidate" in
      -c|-C|--git-dir|--work-tree|--namespace|--super-prefix)
        (( i + 1 < end )) || return 1
        i=$((i + 2))
        ;;
      --*=*|--*|-*) ((i++)) ;;
      *) break ;;
    esac
  done
  (( i < end )) || return 1
  [[ -n "$candidate" && "$candidate" != "push" ]] || return 1
  return 0
}

_push_data_segment_is_safe() {
  local start="$1" end="$2" terminator="${3:-}"
  local i rc value

  _PUSH_DATA_SEGMENT_DYNAMIC_INPUT=0
  case "$terminator" in
    '|'|'|&')
      if _push_pipeline_consumer_executes_input "$end"; then
        _PUSH_DATA_SEGMENT_DYNAMIC_INPUT=1
        return 1
      fi
      ;;
    '(')
      if (( end > start + 1 )) &&
        _push_process_substitution_executes_input "$((end - 1))"; then
        _PUSH_DATA_SEGMENT_DYNAMIC_INPUT=1
        return 1
      fi
      ;;
  esac
  if _push_enclosing_pipeline_consumer_executes_input "$start"; then
    _PUSH_DATA_SEGMENT_DYNAMIC_INPUT=1
    return 1
  fi

  for ((i = start + 1; i < end; i++)); do
    if _push_skip_redirection "$i" "$end"; then
      i=$((_PUSH_AFTER_REDIRECTION - 1))
      continue
    else
      rc=$?
      (( rc != 2 )) || return 1
    fi
    value="${_PUSH_TOKEN_VALUES[i]:-}"
    if _push_token_has_executable_expansion "$i"; then
      return 1
    fi
    [[ "$value" != *$'\n'* && "$value" != *$'\r'* ]] || return 1
  done
  return 0
}

_push_data_segment_contains_possible_push() {
  local start="$1" end="$2"
  local i text=""

  for ((i = start + 1; i < end; i++)); do
    text+="${text:+ }${_PUSH_TOKEN_VALUES[i]:-}"
  done
  [[ -n "$text" ]] || return 1
  [[ "${_PUSH_DATA_SEGMENT_DYNAMIC_INPUT:-0}" == "1" ]] || return 1
  if [[ "$text" == *'$'* || "$text" == *'`'* ]]; then
    return 0
  fi
  if declare -F _conservative_shell_text_contains_git_operation \
    >/dev/null 2>&1; then
    _conservative_shell_text_contains_git_operation "push" "$text"
    return
  fi
  text="${text//[\(\)\{\}\[\]]/ }"
  local -a words
  read -ra words <<<"$text"
  for ((i = 0; i + 1 < ${#words[@]}; i++)); do
    if [[ "${words[i]}" == "git" && "${words[i+1]}" == "push" ]]; then
      return 0
    fi
  done
  return 1
}

_push_shell_text_may_contain_executable_push_data() {
  local command="$1"
  local i n pipeline_scanned_until=-1

  _PUSH_EXECUTABLE_DATA_HAS_EXPANSION=0
  _PUSH_EXECUTABLE_DATA_HAS_PIPELINE=0
  _push_prepare_command_tokens "$command"
  n=${#_PUSH_TOKEN_VALUES[@]}
  for ((i = 0; i < n; i++)); do
    if [[ "${_PUSH_TOKEN_TYPES[i]:-}" == "operator" ]]; then
      case "${_PUSH_TOKEN_VALUES[i]:-}" in
        '|'|'|&')
          (( i < pipeline_scanned_until )) && continue
          if _push_pipeline_consumer_executes_input "$i"; then
            _PUSH_EXECUTABLE_DATA_HAS_PIPELINE=1
            return 0
          fi
          pipeline_scanned_until="$_PUSH_PIPELINE_SCAN_END"
          ;;
      esac
      continue
    fi
    if _push_token_has_executable_expansion "$i"; then
      _PUSH_EXECUTABLE_DATA_HAS_EXPANSION=1
    fi
  done
  (( _PUSH_EXECUTABLE_DATA_HAS_EXPANSION == 0 )) || return 0
  return 1
}

_push_git_operation_index() {
  local git_index="$1" end="$2"
  local j=$((git_index + 1)) option rc

  _push_token_static_value "$git_index" || return 1
  # git by any path (`/usr/bin/git`), [INV-153].
  [[ "${_PUSH_STATIC_VALUE##*/}" == "git" ]] || return 1

  while (( j < end )); do
    if _push_skip_redirection "$j" "$end"; then
      j="$_PUSH_AFTER_REDIRECTION"
      continue
    else
      rc=$?
      (( rc != 2 )) || return 2
    fi
    if ! _push_token_static_value "$j"; then
      if [[ "${_PUSH_TOKEN_VALUES[j]:-}" == "push" ]]; then
        return 2
      fi
      if _push_next_token_is_definite_other_operation "$((j + 1))" "$end"; then
        return 1
      fi
      return 2
    fi
    option="$_PUSH_STATIC_VALUE"
    case "$option" in
      -c|-C|--git-dir|--work-tree|--namespace|--super-prefix)
        (( j + 1 < end )) || return 2
        if ! _push_token_static_value "$((j + 1))"; then
          if _push_next_token_is_definite_other_operation \
            "$((j + 2))" "$end"; then
            return 1
          fi
          return 2
        fi
        j=$((j + 2))
        ;;
      --*=*|--*|-*) ((j++)) ;;
      *) break ;;
    esac
  done

  (( j < end )) || return 1
  _push_token_static_value "$j" || return 2
  [[ "$_PUSH_STATIC_VALUE" == "push" ]] || return 1
  _PUSH_OPERATION_INDEX="$j"
}

_push_segment_contains_possible_push() {
  local start="$1" end="$2"
  local i rc value next

  for ((i = start; i < end; i++)); do
    [[ "${_PUSH_TOKEN_TYPES[i]:-}" == "word" ]] || continue
    if _push_git_operation_index "$i" "$end"; then
      return 0
    else
      rc=$?
      (( rc == 2 )) && return 0
    fi
    value="${_PUSH_TOKEN_VALUES[i]}"
    if [[ "${_PUSH_TOKEN_UNSAFE[i]:-0}" == "1" ||
      "$value" == *'$'* || "$value" == *'`'* ]]; then
      next=$((i + 1))
      if (( next < end )) && _push_token_static_value "$next" &&
        [[ "$_PUSH_STATIC_VALUE" == "push" ]]; then
        return 0
      fi
    fi
  done
  return 1
}

# Locate an executable git command in one control-operator-delimited segment.
# Known shell keywords, assignments, and command wrappers are traversed.
# Unknown prefixes that still contain a possible git push are rc=2 (unknown);
# trusted data-only echo/printf segments are rc=1 (no executable push).
_push_segment_git_start() {
  local start="$1" end="$2" terminator="${3:-}"
  local j="$start" value option rc

  while (( j < end )); do
    if _push_token_raw_unquoted_is "$j" "{"; then
      ((j++))
      continue
    fi
    if _push_token_raw_unquoted_is "$j" "}"; then
      return 1
    fi
    if _push_skip_redirection "$j" "$end"; then
      j="$_PUSH_AFTER_REDIRECTION"
      continue
    else
      rc=$?
      (( rc != 2 )) || return 2
    fi
    if _push_token_is_assignment "$j"; then
      ((j++))
      continue
    fi
    if ! _push_token_static_value "$j"; then
      _push_segment_contains_possible_push "$start" "$end" && return 2
      return 1
    fi
    value="$_PUSH_STATIC_VALUE"
    case "$value" in
      '!'|if|then|elif|else|do|while|until|'{')
        ((j++))
        ;;
      git|*/git)
        if _push_git_operation_index "$j" "$end"; then
          _PUSH_GIT_INDEX="$j"
          return 0
        else
          return $?
        fi
        ;;
      echo|printf)
        if [[ "$(type -t "$value" 2>/dev/null)" == "builtin" ]]; then
          if _push_data_segment_is_safe "$j" "$end" "$terminator"; then
            return 1
          fi
          _push_data_segment_contains_possible_push "$j" "$end" && return 2
        fi
        _push_segment_contains_possible_push "$start" "$end" && return 2
        return 1
        ;;
      command)
        ((j++))
        while (( j < end )); do
          _push_token_static_value "$j" || return 2
          case "$_PUSH_STATIC_VALUE" in
            -p|--) ((j++)) ;;
            -v|-V) return 1 ;;
            *) break ;;
          esac
        done
        ;;
      exec)
        ((j++))
        while (( j < end )); do
          _push_token_static_value "$j" || return 2
          case "$_PUSH_STATIC_VALUE" in
            -a)
              (( j + 1 < end )) || return 2
              j=$((j + 2))
              ;;
            -c|-l|--) ((j++)) ;;
            *) break ;;
          esac
        done
        ;;
      nohup|time)
        ((j++))
        while (( j < end )); do
          _push_token_static_value "$j" || return 2
          [[ "$_PUSH_STATIC_VALUE" == -* ]] || break
          case "$_PUSH_STATIC_VALUE" in
            -o|--output|-f|--format)
              (( j + 1 < end )) || return 2
              j=$((j + 2))
              ;;
            *) ((j++)) ;;
          esac
        done
        ;;
      timeout)
        ((j++))
        while (( j < end )); do
          _push_token_static_value "$j" || return 2
          option="$_PUSH_STATIC_VALUE"
          [[ "$option" == -* ]] || break
          case "$option" in
            -k|-s|--kill-after|--signal)
              (( j + 1 < end )) || return 2
              j=$((j + 2))
              ;;
            *) ((j++)) ;;
          esac
        done
        (( j < end )) || return 2
        ((j++))
        ;;
      stdbuf)
        ((j++))
        while (( j < end )); do
          _push_token_static_value "$j" || return 2
          option="$_PUSH_STATIC_VALUE"
          case "$option" in
            -i|-o|-e|--input|--output|--error)
              (( j + 1 < end )) || return 2
              j=$((j + 2))
              ;;
            -i*|-o*|-e*|--input=*|--output=*|--error=*|--) ((j++)) ;;
            *) break ;;
          esac
        done
        ;;
      env)
        ((j++))
        while (( j < end )); do
          if _push_token_is_assignment "$j"; then
            ((j++))
            continue
          fi
          if _push_env_split_option_command "$j" "$end"; then
            _push_static_command_text_contains_push \
              "$_PUSH_ENV_SPLIT_COMMAND" && return 2
            return 1
          else
            rc=$?
            (( rc != 2 )) || return 2
          fi
          _push_token_static_value "$j" || return 2
          option="$_PUSH_STATIC_VALUE"
          case "$option" in
            -u|-C|-a|-f|--unset|--chdir|--argv0|--file)
              (( j + 1 < end )) || return 2
              j=$((j + 2))
              ;;
            -u?*|-C?*|-a?*|-f?*|--unset=*|--chdir=*|--argv0=*|--file=*|\
              -i|--ignore-environment|\
              -0|--null|-v|--debug|--)
              ((j++))
              ;;
            *) break ;;
          esac
        done
        ;;
      sudo)
        ((j++))
        while (( j < end )); do
          _push_token_static_value "$j" || return 2
          option="$_PUSH_STATIC_VALUE"
          case "$option" in
            -u|-g|-h|-p|-C|-T|-r|-t|--user|--group|--host|--prompt|\
              --chdir|--command-timeout|--role|--type)
              (( j + 1 < end )) || return 2
              j=$((j + 2))
              ;;
            --*=*|-u*|-g*|-h*|-p*|-C*|-T*|-r*|-t*|--) ((j++)) ;;
            -*) ((j++)) ;;
            *) break ;;
          esac
        done
        ;;
      *)
        _push_segment_contains_possible_push "$start" "$end" && return 2
        return 1
        ;;
    esac
  done
  return 1
}

_push_token_is_single_shell_word() {
  local index="$1"
  if _push_token_static_value "$index"; then
    return 0
  fi
  [[ "${_PUSH_TOKEN_TYPES[index]:-}" == "word" ]] &&
    { [[ "${_PUSH_TOKEN_QUOTES[index]:-}" == "single" ]] ||
      [[ "${_PUSH_TOKEN_QUOTES[index]:-}" == "double" ]]; }
}

# ---------------------------------------------------------------------------
# Push context (issue #569, [INV-152]). Some destinations depend on the
# repository a push runs in: a push with no refspec, a `HEAD` / `@` source,
# and a source-only refspec (no `:dst`), which repository configuration can
# remap. Those are resolved against the directory that push segment runs in,
# never the hook's own cwd.
#
# The walk is an allowlist. The directories (and branch) stay known only
# through forms it models: a plain `cd <literal>`, a git invocation with no
# effect on the branch or push configuration, `git checkout -b` / `git switch
# -c` with a literal name (bound to the directories it ran in), and ordinary
# external commands that run no git (they cannot change the shell's directory
# or environment). Anything else that could — a shell builtin that changes
# state, a quoted or dynamic command name, a loop, `case` or function together
# with a directory or branch change — makes the state unknown, and every
# repository-dependent destination then fails closed. Every directory a push
# may run in is tracked: a `cd` that can fail or be skipped leaves the earlier
# directories possible.
#
# Repository configuration is not modelled. A non-default `push.default`, any
# `remote.<name>.push` or `remote.<name>.mirror`, or legacy `remotes/` /
# `branches/` files make such a destination unknown; with default
# configuration git writes the source's own name and a refspec-less push
# writes the current branch.

_PUSH_CTX_MAX_DIRS=8

_push_ctx_reset() {
  local physical i
  if (( ${_PUSH_NEST_INHERIT:-0} == 1 )); then
    # Command text run by a shell or eval ([INV-153]) starts from the outer
    # walk's directories, branch and configuration state (this runs in the
    # subshell that parses the nested text, so the outer state is a copy).
    _PUSH_CTX_SEEN=("${_PUSH_CTX_DIRS[@]}")
    _PUSH_CTX_OR=0
    _PUSH_CTX_STACK_DIRS=()
    _PUSH_CTX_STACK_SEEN=()
    _PUSH_CTX_STACK_OR=()
    _PUSH_CTX_USED=0
    (( ${_PUSH_NEST_DIR_UNKNOWN:-0} == 0 )) || _push_ctx_set_unknown
    (( ${_PUSH_NEST_CONFIG_UNKNOWN:-0} == 0 )) || _PUSH_CTX_CONFIG_CHANGED=1
    _push_ctx_scan_loops
    return 0
  fi
  _PUSH_CTX_DIRS=()
  _PUSH_CTX_UNKNOWN=0
  physical=$(pwd -P 2>/dev/null) || physical=""
  # Track the shell's logical $PWD so `cd ..` after a symlinked `cd` resolves
  # like bash does; fall back to the physical path when $PWD is stale.
  if [[ -n "${PWD:-}" && "$PWD" == /* && -n "$physical" ]] &&
    [[ "$(builtin cd -P -- "$PWD" 2>/dev/null && builtin pwd -P)" == "$physical" ]]; then
    _PUSH_CTX_DIRS=("$PWD")
  elif [[ -n "$physical" ]]; then
    _PUSH_CTX_DIRS=("$physical")
  else
    _PUSH_CTX_UNKNOWN=1
  fi
  [[ "${_PUSH_CTX_DIRS[0]:-}" != *$'\n'* ]] || _push_ctx_set_unknown
  _PUSH_CTX_SEEN=("${_PUSH_CTX_DIRS[@]}")
  _PUSH_CTX_OR=0
  _PUSH_CTX_STACK_DIRS=()
  _PUSH_CTX_STACK_SEEN=()
  _PUSH_CTX_STACK_OR=()
  _PUSH_CTX_HEAD_CHANGED=0
  _PUSH_CTX_CONFIG_CHANGED=0
  _PUSH_CTX_BRANCH=""
  _PUSH_CTX_BRANCH_DIRS=()
  _PUSH_CTX_EVENT=0
  _PUSH_CTX_USED=0
  _PUSH_CTX_RAN_COMMAND=0
  _PUSH_FACT_DIR=""
  _PUSH_FACT_RC=2
  _push_ctx_scan_loops
}

# A loop, `case` or function body may run again after a later `cd` or branch
# switch, wherever its keyword sits (push segments included).
_push_ctx_scan_loops() {
  local i
  _PUSH_CTX_HAS_LOOP=0
  for ((i = 0; i < ${#_PUSH_TOKEN_VALUES[@]}; i++)); do
    _push_token_unquoted_static_value "$i" || continue
    case "$_PUSH_STATIC_VALUE" in
      for|while|until|select|case|function)
        _PUSH_CTX_HAS_LOOP=1
        break
        ;;
    esac
  done
  for ((i = 0; i + 1 < ${#_PUSH_TOKEN_VALUES[@]}; i++)); do
    # `f()` defines a function.
    if [[ "${_PUSH_TOKEN_TYPES[i]}" == "operator" && "${_PUSH_TOKEN_VALUES[i]}" == "(" &&
      "${_PUSH_TOKEN_TYPES[i + 1]}" == "operator" && "${_PUSH_TOKEN_VALUES[i + 1]}" == ")" ]]; then
      _PUSH_CTX_HAS_LOOP=1
      break
    fi
  done
}

_push_ctx_set_unknown() {
  _PUSH_CTX_UNKNOWN=1
  _PUSH_CTX_DIRS=()
  _PUSH_CTX_SEEN=()
}

# _push_ctx_union <array-name> <dir>... — add directories to the named array,
# skipping duplicates. Past the cap the state becomes unknown. Bash 3.2 has
# no `local -n`, so the array is copied in and written back by name; the
# names are fixed internal identifiers, never caller input.
_push_ctx_union() {
  local name="$1" dir have
  local -a _arr=()
  shift
  case "$name" in
    _PUSH_CTX_DIRS|_PUSH_CTX_SEEN) ;;
    *) return 1 ;;
  esac
  (( _PUSH_CTX_UNKNOWN == 0 )) || return 0
  eval '_arr=(${'"$name"'[@]+"${'"$name"'[@]}"})'
  for dir in "$@"; do
    for have in ${_arr[@]+"${_arr[@]}"}; do
      [[ "$have" == "$dir" ]] && continue 2
    done
    _arr+=("$dir")
    if (( ${#_arr[@]} > _PUSH_CTX_MAX_DIRS )); then
      _push_ctx_set_unknown
      return 0
    fi
  done
  eval "$name"'=(${_arr[@]+"${_arr[@]}"})'
}

# A branch created by `checkout -b` holds only while its and-or list is
# certain to have run and the directory set is unchanged; afterwards the
# checkout may or may not have happened.
_push_ctx_forget_branch() {
  if [[ -n "$_PUSH_CTX_BRANCH" ]]; then
    _PUSH_CTX_BRANCH=""
    _PUSH_CTX_BRANCH_DIRS=()
    _PUSH_CTX_HEAD_CHANGED=1
  fi
}

# Apply one shell operator. Within an and-or list a directory change holds
# only while every operator so far is `&&`. After `||`, a pipe, or the end of
# the list, every directory the list has been in is possible again: any
# earlier command may have failed and skipped the rest, and a pipeline element
# runs in a subshell. A `( … )` subshell restores the state it was entered
# with. A `)` with no open `(` belongs to a `case` pattern.
_push_ctx_operator() {
  local op="$1" top line
  case "$op" in
    '&&') ;;
    '||'|'|'|'|&')
      _PUSH_CTX_OR=1
      _push_ctx_union _PUSH_CTX_DIRS "${_PUSH_CTX_SEEN[@]}"
      _push_ctx_forget_branch
      ;;
    '(')
      _PUSH_CTX_STACK_DIRS+=("$(printf '%s\n' "${_PUSH_CTX_DIRS[@]}")")
      _PUSH_CTX_STACK_SEEN+=("$(printf '%s\n' "${_PUSH_CTX_SEEN[@]}")")
      _PUSH_CTX_STACK_OR+=("$_PUSH_CTX_OR")
      _PUSH_CTX_SEEN=("${_PUSH_CTX_DIRS[@]}")
      _PUSH_CTX_OR=0
      ;;
    ')')
      _push_ctx_forget_branch
      top=$(( ${#_PUSH_CTX_STACK_OR[@]} - 1 ))
      (( top >= 0 )) || return 0
      if (( _PUSH_CTX_UNKNOWN == 0 )); then
        _PUSH_CTX_DIRS=()
        _PUSH_CTX_SEEN=()
        while IFS= read -r line; do
          _PUSH_CTX_DIRS+=("$line")
        done <<<"${_PUSH_CTX_STACK_DIRS[top]}"
        while IFS= read -r line; do
          _PUSH_CTX_SEEN+=("$line")
        done <<<"${_PUSH_CTX_STACK_SEEN[top]}"
      fi
      _PUSH_CTX_OR="${_PUSH_CTX_STACK_OR[top]}"
      unset '_PUSH_CTX_STACK_DIRS[top]' '_PUSH_CTX_STACK_SEEN[top]' \
        '_PUSH_CTX_STACK_OR[top]'
      ;;
    *)
      _push_ctx_union _PUSH_CTX_DIRS "${_PUSH_CTX_SEEN[@]}"
      _PUSH_CTX_SEEN=("${_PUSH_CTX_DIRS[@]}")
      _PUSH_CTX_OR=0
      _push_ctx_forget_branch
      ;;
  esac
}

# Resolve the literal directory operand at <index> against <base>. `cd` is
# resolved logically (the result stays a logical path, like bash's $PWD);
# `git -C` physically. Fails for a dynamic, globbed, or missing path, and for
# a relative `cd` that CDPATH could redirect.
_push_ctx_literal_dir() {
  local index="$1" base="$2" mode="$3" value candidate
  declare -F _canonical_existing_directory >/dev/null || return 1
  declare -F _resolve_git_logical_absolute_path >/dev/null || return 1
  _push_token_static_value "$index" || return 1
  value="$_PUSH_STATIC_VALUE"
  [[ -n "$value" ]] || return 1
  if [[ "${_PUSH_TOKEN_QUOTES[index]:-}" == "unquoted" ]]; then
    case "$value" in
      \~) [[ -n "${HOME:-}" ]] || return 1; value="$HOME" ;;
      \~/*) [[ -n "${HOME:-}" ]] || return 1; value="${HOME}${value:1}" ;;
      \~*) return 1 ;;
    esac
    [[ "$value" != *[\*\?\[\]]* ]] || return 1
  fi
  if [[ "$mode" == "logical" && -n "${CDPATH:-}" ]]; then
    case "$value" in
      /*|.|..|./*|../*) ;;
      *) return 1 ;;
    esac
  fi
  if [[ "$value" == /* ]]; then
    candidate="$value"
  else
    candidate="$base/$value"
  fi
  if [[ "$mode" == "logical" ]]; then
    candidate=$(_resolve_git_logical_absolute_path "$candidate") || return 1
    [[ -d "$candidate" ]] || return 1
    printf '%s\n' "$candidate"
    return 0
  fi
  _canonical_existing_directory "$candidate"
}

# Record a git invocation's effect: <head> and <config> are 0/1.
_push_ctx_git_changes() {
  local head="$1" config="$2"
  _PUSH_CTX_EVENT=1
  if (( head == 1 )); then
    _PUSH_CTX_HEAD_CHANGED=1
    _PUSH_CTX_BRANCH=""
    _PUSH_CTX_BRANCH_DIRS=()
  fi
  (( config == 0 )) || _PUSH_CTX_CONFIG_CHANGED=1
}

# Record what a non-push git invocation at <index> may change before a later
# push: the branch (HEAD_CHANGED) or push configuration (CONFIG_CHANGED).
# <terminator> and the and-or state decide whether a `checkout -b <name>` is
# certain; <command_position> says git is the segment's own command (not run
# through a wrapper). An unknown subcommand may be an alias, so it may do both.
_push_ctx_git_effect() {
  local index="$1" end="$2" terminator="$3" command_position="$4"
  local j=$((index + 1)) sub="" tok key positional=0 created="" head=0 config=0
  local redirected=0
  while (( j < end )); do
    _push_token_unquoted_static_value "$j" || break
    case "$_PUSH_STATIC_VALUE" in
      -C|--git-dir|--work-tree|--namespace|--super-prefix|--exec-path)
        redirected=1
        j=$((j + 2))
        continue
        ;;
      --git-dir=*|--work-tree=*|--namespace=*|--exec-path=*)
        redirected=1
        j=$((j + 1))
        continue
        ;;
      -c|--config-env)
        # A one-shot override is inert only for display/identity keys; others
        # (core.fsmonitor, diff.external, …) can run commands.
        key=""
        _push_token_static_value "$((j + 1))" && _push_lower "$_PUSH_STATIC_VALUE" &&
          key="$_PUSH_LOWER"
        case "$key" in
          color.*|user.*|advice.*|i18n.*) ;;
          *) head=1; config=1 ;;
        esac
        j=$((j + 2))
        continue
        ;;
      -*) j=$((j + 1)); continue ;;
    esac
    sub="$_PUSH_STATIC_VALUE"
    break
  done
  if [[ -z "$sub" ]]; then
    if (( j < end )); then
      # A quoted or dynamic word stands where the subcommand belongs: it may be
      # anything.
      head=1
      config=1
    fi
    (( head + config == 0 )) || _push_ctx_git_changes "$head" "$config"
    return 0
  fi
  case "$sub" in
    add|am|apply|blame|bundle|cat-file|check-ignore|cherry-pick|clean|\
      commit|count-objects|describe|diff|fetch|for-each-ref|format-patch|\
      fsck|gc|grep|help|log|ls-files|ls-remote|ls-tree|merge|merge-base|mv|\
      name-rev|notes|pull|push|range-diff|reflog|reset|restore|revert|\
      rev-list|rev-parse|rm|shortlog|show|show-ref|status|submodule|\
      tag|verify-commit|verify-tag|version|whatchanged|worktree)
      # Options that make git run a command taken from its arguments. Match
      # the word with quotes and backslashes removed, so `--upload-pack='…'`
      # and `--upl\oad-pack` count, with every unambiguous abbreviation
      # (`--upl` … `--upload-pack`, `--op` …) and bundled short options
      # (`-nO`, `-qu`). A dynamic word in these subcommands could be one.
      for ((j = j + 1; j < end; j++)); do
        _push_ctx_plain_word "${_PUSH_TOKEN_VALUES[j]:-}"
        tok="$_PUSH_PLAIN_WORD"
        case "$sub" in
          fetch|pull|ls-remote|grep|submodule)
            if [[ "${_PUSH_TOKEN_QUOTES[j]:-}" != "single" ]] &&
              { [[ "${_PUSH_TOKEN_VALUES[j]:-}" == *[\$\`\{\}\*\?\[]* ]] ||
                [[ "${_PUSH_TOKEN_UNSAFE[j]:-0}" != "0" ]]; }; then
              head=1
              config=1
              break
            fi
            ;;
        esac
        case "$sub:$tok" in
          fetch:--upl*|pull:--upl*|ls-remote:--upl*|\
            ls-remote:-u|ls-remote:-u?*|ls-remote:-[!-]*u*|grep:-O*|\
            grep:-[!-]*O*|grep:--op*|submodule:foreach)
            head=1
            config=1
            break
            ;;
        esac
      done
      ;;
    stash)
      # `git stash branch <name>` creates and checks out a branch.
      if _push_token_static_value "$((j + 1))" && [[ "$_PUSH_STATIC_VALUE" == "branch" ]]; then
        head=1
      elif (( j + 1 < end )) && ! _push_token_static_value "$((j + 1))"; then
        head=1
      fi
      ;;
    rebase)
      # `git rebase <upstream> <branch>` (or `--root <branch>`) checks out
      # <branch> first.
      local root=0
      for ((j = j + 1; j < end; j++)); do
        _push_token_static_value "$j" || { positional=2; break; }
        case "$_PUSH_STATIC_VALUE" in
          -x|--exec|-x?*|--exec=*) head=1; config=1; break ;;
          --onto|-s|--strategy|-X|--strategy-option) j=$((j + 1)) ;;
          --root) root=1 ;;
          -*) ;;
          *) positional=$((positional + 1)) ;;
        esac
      done
      (( positional + root < 2 )) || head=1
      ;;
    branch)
      for ((j = j + 1; j < end; j++)); do
        _push_token_static_value "$j" || { head=1; break; }
        case "$_PUSH_STATIC_VALUE" in
          -m|-M|--move|-c|-C|--copy) head=1; break ;;
        esac
      done
      ;;
    symbolic-ref)
      # One operand reads HEAD; two set it.
      for ((j = j + 1; j < end; j++)); do
        _push_token_static_value "$j" || { positional=2; break; }
        [[ "$_PUSH_STATIC_VALUE" == -* ]] || positional=$((positional + 1))
      done
      (( positional < 2 )) || { head=1; config=1; }
      ;;
    config)
      # Reads have no effect; so does setting a key no push depends on
      # (`git config user.email …`). Anything else may remap a push.
      config=1
      for ((j = j + 1; j < end; j++)); do
        _push_token_static_value "$j" || break
        tok="$_PUSH_STATIC_VALUE"
        case "$tok" in
          --get|--get-all|--get-regexp|--get-urlmatch|--list|-l|get|list)
            config=0
            break
            ;;
          --local|--worktree|--global|--system|set|--add|--replace-all) ;;
          -*) break ;;
          *)
            _push_lower "$tok"
            case "$_PUSH_LOWER" in
              color.*|user.*|advice.*|i18n.*|commit.*|format.*|log.*|merge.*|\
                pull.*|rerere.*|status.*|diff.*) config=0 ;;
            esac
            [[ "$_PUSH_LOWER" == diff.external || "$_PUSH_LOWER" == diff.*.command ]] &&
              config=1
            break
            ;;
        esac
      done
      ;;
    remote)
      # Only `git remote`, `git remote -v`, `show` and `get-url` read.
      if (( j + 1 < end )); then
        config=1
        if _push_token_static_value "$((j + 1))"; then
          case "$_PUSH_STATIC_VALUE" in
            -v|--verbose) (( j + 2 < end )) || config=0 ;;
            show|get-url) config=0 ;;
          esac
        fi
      fi
      ;;
    checkout|switch)
      # `checkout -b <name>` / `switch -c <name>` leave HEAD on <name>.
      for ((j = j + 1; j < end; j++)); do
        _push_token_static_value "$j" || break
        tok="$_PUSH_STATIC_VALUE"
        case "$sub:$tok" in
          checkout:-b|checkout:-B|switch:-c|switch:-C|switch:--create|\
            switch:--force-create)
            _push_token_static_value "$((j + 1))" &&
              created="$_PUSH_STATIC_VALUE"
            break
            ;;
          *:-*) ;;
          *) break ;;
        esac
      done
      if [[ -n "$created" && "$created" != -* ]] &&
        (( command_position == 1 && redirected == 0 && head + config == 0 )) &&
        (( _PUSH_CTX_OR == 0 && _PUSH_CTX_UNKNOWN == 0 )) &&
        [[ "$terminator" == "&&" ]]; then
        local dir phys
        _PUSH_CTX_BRANCH="$created"
        _PUSH_CTX_BRANCH_DIRS=()
        for dir in "${_PUSH_CTX_DIRS[@]}"; do
          phys=$(_canonical_existing_directory "$dir") || { head=1; break; }
          _PUSH_CTX_BRANCH_DIRS+=("$phys")
        done
        if (( head == 0 )); then
          _PUSH_CTX_EVENT=1
          return 0
        fi
      fi
      head=1
      ;;
    bisect)
      head=1
      ;;
    update-ref)
      # May create a symbolic or moved ref a named source then resolves to.
      head=1
      config=1
      ;;
    *)
      head=1
      config=1
      ;;
  esac
  (( head + config == 0 )) || _push_ctx_git_changes "$head" "$config"
  return 0
}

# Is <name>=… an assignment whose effect outlives the segment and can redirect
# git (repository, configuration, home) or cd (CDPATH)?
_push_ctx_sensitive_assignment() {
  local raw="$1" name value
  [[ "$raw" =~ ^([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]] || return 1
  name="${BASH_REMATCH[1]}"
  value="${BASH_REMATCH[2]}"
  case "$name" in
    # Inert for where a push goes: prompts, tracing, identity.
    GIT_TERMINAL_PROMPT|GIT_TRACE|GIT_TRACE_*|GIT_PROGRESS_DELAY|GIT_FLUSH|\
      GIT_CURL_VERBOSE|GIT_REDACT_COOKIES|GIT_AUTHOR_*|GIT_COMMITTER_*|\
      GIT_MERGE_AUTOEDIT|GIT_OPTIONAL_LOCKS|GIT_ADVICE)
      return 1
      ;;
    GIT_SSH_COMMAND|GIT_SSH)
      # A plain `ssh` with safe options is inert; anything else (`-F`,
      # ProxyCommand, LocalCommand, another program) can run a command.
      _push_ctx_ssh_command_is_inert "$value" && return 1
      return 0
      ;;
    # Names that change which program runs or what a shell executes.
    GIT_*|HOME|XDG_CONFIG_HOME|CDPATH|PWD|OLDPWD|PATH|BASH_ENV|ENV|\
      LD_PRELOAD|LD_LIBRARY_PATH|DYLD_*|IFS|SHELLOPTS|BASHOPTS|PROMPT_COMMAND)
      return 0
      ;;
  esac
  return 1
}

# Is <value> (a GIT_SSH_COMMAND value, possibly quoted) `ssh` with only
# options that cannot run a command?
_push_ctx_ssh_command_is_inert() {
  local value="$1" word expect="" key
  local -a words
  value="${value#[\"\']}"
  value="${value%[\"\']}"
  [[ "$value" != *[\;\&\|\`\$\(\)\<\>\"\'\\]* ]] || return 1
  read -r -a words <<<"$value"
  [[ "${words[0]:-}" == "ssh" ]] || return 1
  for word in "${words[@]:1}"; do
    case "$expect" in
      value) expect=""; continue ;;
      option)
        key="${word%%=*}"
        _push_lower "$key"
        case "$_PUSH_LOWER" in
          identitiesonly|stricthostkeychecking|userknownhostsfile|batchmode|\
            connecttimeout|identityfile|port|user|serveraliveinterval|\
            serveralivecountmax|loglevel|connectionattempts) expect=""; continue ;;
        esac
        return 1
        ;;
    esac
    case "$word" in
      -i|-p|-l) expect=value ;;
      -o) expect=option ;;
      -[46qvTxaCAk]*) [[ "$word" =~ ^-[46qvTxaCAk]+$ ]] || return 1 ;;
      *) return 1 ;;
    esac
  done
  [[ -z "$expect" ]]
}

# Set _PUSH_PLAIN_WORD to <raw> with quote characters and backslashes
# removed: the spelling that option and path checks compare against. (No
# subshell: this runs for every word of every segment.)
_push_ctx_plain_word() {
  _PUSH_PLAIN_WORD="${1//\\/}"
  _PUSH_PLAIN_WORD="${_PUSH_PLAIN_WORD//\"/}"
  _PUSH_PLAIN_WORD="${_PUSH_PLAIN_WORD//\'/}"
}

# Is the raw token at <index> an assignment word (any quoting)?
_push_token_is_assignment_word() {
  [[ "${_PUSH_TOKEN_TYPES[$1]:-}" == "word" &&
    "${_PUSH_TOKEN_VALUES[$1]:-}" =~ ^[A-Za-z_][A-Za-z0-9_]*= ]]
}

# Update the walk state for one segment that is not a git push.
_push_ctx_segment() {
  local start="$1" end="$2" terminator="$3" nested_effects="${4:-}"
  local i word dir resolved keyword=0 command_index
  local -a moved=()

  (( _PUSH_CTX_UNKNOWN == 0 )) || return 0

  # Find the command word, skipping leading keywords and assignments.
  i="$start"
  while (( i < end )); do
    if _push_token_is_assignment_word "$i"; then
      if _push_ctx_sensitive_assignment "${_PUSH_TOKEN_VALUES[i]}"; then
        _PUSH_CTX_EVENT=1
        _push_ctx_set_unknown
        return 0
      fi
      i=$((i + 1))
      continue
    fi
    _push_token_unquoted_static_value "$i" || break
    case "$_PUSH_STATIC_VALUE" in
      '!'|'{'|'}'|'if'|'then'|'elif'|'else'|'fi'|'do'|'done'|'while'|'until'|\
        'esac'|'time')
        keyword=1
        i=$((i + 1))
        continue
        ;;
    esac
    break
  done
  (( i < end )) || return 0
  command_index="$i"
  # Any command but `cd` may create a repository before a later push runs.
  _push_token_unquoted_static_value "$i" && [[ "$_PUSH_STATIC_VALUE" == "cd" ]] ||
    _PUSH_CTX_RAN_COMMAND=1

  if ! _push_token_unquoted_static_value "$i"; then
    # A quoted, escaped or expanded command name may be `cd`, `git`, …
    _PUSH_CTX_EVENT=1
    _push_ctx_set_unknown
    return 0
  fi
  word="$_PUSH_STATIC_VALUE"

  case "$word" in
    cd)
      _PUSH_CTX_EVENT=1
      if (( keyword == 1 || i != start || end - start != 2 )) ||
        ! _push_token_static_value "$((start + 1))" ||
        [[ "$_PUSH_STATIC_VALUE" == -* ]]; then
        _push_ctx_set_unknown
        return 0
      fi
      for dir in "${_PUSH_CTX_DIRS[@]}"; do
        if ! resolved=$(_push_ctx_literal_dir "$((start + 1))" "$dir" logical); then
          _push_ctx_set_unknown
          return 0
        fi
        # Inside a `.git` directory, any later write may rewrite HEAD or
        # the configuration through a relative path.
        if [[ "$resolved" =~ /\.git(/|$) ]]; then
          _push_ctx_set_unknown
          return 0
        fi
        moved+=("$resolved")
      done
      _push_ctx_forget_branch
      if (( _PUSH_CTX_OR == 0 )) && [[ "$terminator" == "&&" ]]; then
        _PUSH_CTX_DIRS=()
      fi
      _push_ctx_union _PUSH_CTX_DIRS "${moved[@]}"
      _push_ctx_union _PUSH_CTX_SEEN "${_PUSH_CTX_DIRS[@]}"
      return 0
      ;;
    export)
      # Exporting a name nothing here depends on is inert.
      for ((i = i + 1; i < end; i++)); do
        if _push_token_is_assignment_word "$i"; then
          _push_ctx_sensitive_assignment "${_PUSH_TOKEN_VALUES[i]}" || continue
        elif _push_token_unquoted_static_value "$i" &&
          [[ "$_PUSH_STATIC_VALUE" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] &&
          ! _push_ctx_sensitive_assignment "$_PUSH_STATIC_VALUE="; then
          continue
        fi
        _PUSH_CTX_EVENT=1
        _push_ctx_set_unknown
        return 0
      done
      return 0
      ;;
    pushd|popd|eval|source|.|declare|typeset|readonly|local|unset|\
      shopt|enable|builtin|command|exec|alias|unalias|hash|trap|let|read|\
      mapfile|readarray|getopts)
      _PUSH_CTX_EVENT=1
      _push_ctx_set_unknown
      return 0
      ;;
    set)
      # `set -a` exports later assignments; `set -P` makes `cd` physical.
      for ((i = i + 1; i < end; i++)); do
        _push_token_static_value "$i" || { _push_ctx_set_unknown; return 0; }
        case "$_PUSH_STATIC_VALUE" in
          -*a*|-*P*|+*|allexport|physical)
            _PUSH_CTX_EVENT=1
            _push_ctx_set_unknown
            return 0
            ;;
        esac
      done
      return 0
      ;;
    printf)
      # `printf -v NAME` assigns a shell variable.
      for ((i = i + 1; i < end; i++)); do
        _push_token_static_value "$i" || break
        [[ "$_PUSH_STATIC_VALUE" == -v* ]] && { _push_ctx_set_unknown; return 0; }
        [[ "$_PUSH_STATIC_VALUE" == -* ]] || break
      done
      ;;
  esac

  # A command the walk cannot see into may still run git or rewrite git's
  # files: a quoted string naming git (`bash -c "git checkout main"`), a path
  # into a `.git` directory (`> .git/HEAD`), or a dynamic word under a
  # wrapper (`timeout 9 $G checkout main`).
  local wrapper=0 data_only=0
  case "${word##*/}" in
    git|gh|echo|printf|grep|egrep|fgrep|rg|jq|yq|test|'['|cat|head|tail|wc|ls|\
      mkdir|touch|tee|diff|cut|sort|uniq|basename|dirname|true|false|:)
      data_only=1
      ;;
  esac
  case "${word##*/}" in
    timeout|env|nice|nohup|stdbuf|xargs|sudo|ionice|chrt|taskset|flock|\
      watch|unbuffer|doas|setsid|strace|ltrace|su|runuser|script|busybox|\
      coproc|python*|perl|ruby|node|php|lua)
      wrapper=1
      ;;
  esac
  _push_nested_is_shell "${word##*/}" && wrapper=1
  if [[ -n "$nested_effects" ]]; then
    # The command text this segment runs was parsed in full ([INV-153]).
    local nested_head nested_config
    read -r nested_head nested_config <<<"$nested_effects"
    (( nested_head + nested_config == 0 )) ||
      _push_ctx_git_changes "$nested_head" "$nested_config"
  fi
  for ((i = command_index + 1; i < end; i++)); do
    if ! _push_token_static_value "$i"; then
      (( wrapper == 0 )) || { _push_ctx_git_changes 1 1; return 0; }
      continue
    fi
    [[ -n "$nested_effects" ]] && continue
    # Quoted text naming git is treated as code unless the command is known
    # to take it as data (`git commit -m "…git…"`, `gh pr create --body …`,
    # `echo`); an unknown command keeps the fail-safe.
    (( data_only == 0 )) || continue
    if [[ "${_PUSH_TOKEN_QUOTES[i]:-}" != "unquoted" &&
      ( "$_PUSH_STATIC_VALUE" =~ (^|[^A-Za-z0-9_.-])git([^A-Za-z0-9_-]|$) ||
        "$_PUSH_STATIC_VALUE" =~ (^|[^A-Za-z0-9_.-])gh[[:space:]]+pr[[:space:]]+checkout ) ]]; then
      _push_ctx_git_changes 1 1
      return 0
    fi
  done
  # A path into a `.git` directory, also with an attached redirection
  # (`>.git/HEAD`, `1>.git/HEAD`), escaped (`\.git`), or as a glob the shell
  # may expand to it (`.gi?/HEAD`, `.*/HEAD`).
  local plain component
  local -a components
  for ((i = command_index + 1; i < end; i++)); do
    _push_ctx_plain_word "${_PUSH_TOKEN_VALUES[i]:-}"
    plain="$_PUSH_PLAIN_WORD"
    if [[ "$plain" =~ (^|[^A-Za-z0-9_.-])\.git(/|$) ]]; then
      _push_ctx_git_changes 1 1
      return 0
    fi
    # Brace expansion (`.{git,x}/HEAD`) may produce any name.
    if [[ "${_PUSH_TOKEN_QUOTES[i]:-}" != "single" && "$plain" == *'{'*'}'* ]] &&
      [[ "$plain" == *'{'*,*'}'* || "$plain" == *'{'*..*'}'* ]]; then
      _push_ctx_git_changes 1 1
      return 0
    fi
    [[ "$plain" == *[\*\?\[]* ]] || continue
    IFS='/' read -r -a components <<<"${plain//[<>=&|:]//}"
    for component in "${components[@]}"; do
      # A shell glob matches a leading dot only when written literally.
      # shellcheck disable=SC2053 # deliberate glob match against the word
      if [[ "$component" == .* && .git == $component ]]; then
        _push_ctx_git_changes 1 1
        return 0
      fi
    done
  done

  # git run directly or through any wrapper (`timeout`, `env`, `xargs`, …),
  # by any path (`/usr/bin/git`).
  for ((i = command_index; i < end; i++)); do
    _push_token_unquoted_static_value "$i" || continue
    case "${_PUSH_STATIC_VALUE##*/}" in
      git)
        local at_command=0
        (( i == command_index )) && at_command=1
        _push_ctx_git_effect "$i" "$end" "$terminator" "$at_command"
        return 0
        ;;
      gh)
        if _push_token_static_value "$((i + 1))" &&
          [[ "$_PUSH_STATIC_VALUE" == "pr" ]] &&
          _push_token_static_value "$((i + 2))" &&
          [[ "$_PUSH_STATIC_VALUE" == "checkout" ]]; then
          _push_ctx_git_changes 1 0
        fi
        return 0
        ;;
    esac
  done
  return 0
}

# Directories one push segment runs in: the walk's directories with each
# `git -C <literal>` applied (physically). Sets _PUSH_SEG_DIRS. Returns 2 when
# the repository or its configuration cannot be determined: unknown walk
# state, a prefix that changes directory or the environment git reads
# (`env -C` / `-u` / `-i`, `sudo --chdir` / `-H` / `-i`, GIT_*=, HOME=), or a
# git global option that does (`--git-dir`, `--work-tree`, `-c`,
# `--config-env`, a dynamic `-C`).
_push_ctx_push_dirs() {
  local start="$1" git_index="$2" op_index="$3" j dir resolved rc
  local -a dirs next
  (( _PUSH_CTX_UNKNOWN == 0 )) || return 2
  for ((j = start; j < git_index; j++)); do
    if _push_token_is_assignment_word "$j"; then
      _push_ctx_sensitive_assignment "${_PUSH_TOKEN_VALUES[j]}" && return 2
      continue
    fi
    _push_token_static_value "$j" || continue
    case "$_PUSH_STATIC_VALUE" in
      -C|-C?*|--chdir|--chdir=*|-H|--set-home|-i|--login|-u|-u?*|--unset|\
        --unset=*|--ignore-environment|-E|--preserve-env|--preserve-env=*)
        return 2
        ;;
    esac
  done
  dirs=("${_PUSH_CTX_DIRS[@]}")
  j=$((git_index + 1))
  while (( j < op_index )); do
    if _push_skip_redirection "$j" "$op_index"; then
      j="$_PUSH_AFTER_REDIRECTION"
      continue
    else
      rc=$?
      (( rc != 2 )) || return 2
    fi
    _push_token_static_value "$j" || return 2
    case "$_PUSH_STATIC_VALUE" in
      -c)
        _push_token_static_value "$((j + 1))" || return 2
        _push_lower "$_PUSH_STATIC_VALUE"
        case "$_PUSH_LOWER" in
          color.*|user.*|advice.*|i18n.*) j=$((j + 2)); continue ;;
        esac
        return 2
        ;;
      -C)
        next=()
        for dir in "${dirs[@]}"; do
          resolved=$(_push_ctx_literal_dir "$((j + 1))" "$dir" physical) ||
            return 2
          next+=("$resolved")
        done
        dirs=("${next[@]}")
        j=$((j + 2))
        ;;
      -C?*|-c?*|--git-dir|--git-dir=*|--work-tree|--work-tree=*|\
        --namespace|--namespace=*|--config-env|--config-env=*|--exec-path|\
        --exec-path=*|--super-prefix|--super-prefix=*)
        return 2
        ;;
      *) j=$((j + 1)) ;;
    esac
  done
  (( ${#dirs[@]} > 0 )) || return 2
  _PUSH_SEG_DIRS=("${dirs[@]}")
}

# Is the physical directory <dir> provably outside every git repository?
# Walks up like git's discovery: a `.git` counts when it is a git directory or
# a `gitdir:` file, and a bare layout counts too. git itself would then refuse
# to push there, so such a directory writes nothing.
_push_dir_outside_repo() {
  local d="$1" line
  [[ -z "${GIT_DIR:-}" ]] || return 1
  while :; do
    if [[ -d "$d/.git" ]]; then
      [[ -f "$d/.git/HEAD" && -d "$d/.git/objects" && -d "$d/.git/refs" ]] &&
        return 1
    elif [[ -e "$d/.git" ]]; then
      line=""
      if IFS= read -r line <"$d/.git" 2>/dev/null; then
        [[ "$line" == "gitdir: "* ]] && return 1
      fi
      [[ -f "$d/.git" ]] || return 1
    fi
    [[ -f "$d/HEAD" && -d "$d/objects" && -d "$d/refs" ]] && return 1
    [[ "$d" == "/" || -z "$d" ]] && return 0
    d="${d%/*}"
    [[ -n "$d" ]] || d="/"
  done
}

# Read the repository facts a push destination depends on. Returns 0 for a
# readable repository without remote push mappings, 1 when <dir> is provably
# not a repository (a push there writes nothing), and 2 otherwise
# (unreadable, or a mapping that can remap the destination). Sets
# _PUSH_FACT_BRANCH (empty when HEAD is detached), _PUSH_FACT_PUSH_DEFAULT
# (lowercased, `simple` when unset) and _PUSH_FACT_ONBRANCH (configuration
# that depends on the checked-out branch).
_push_dir_facts() {
  local dir="$1" out rc common head push_default remap line physical
  # `git -C ""` means the current directory — never the one meant here.
  [[ -n "$dir" ]] || return 2
  if [[ "$dir" == "$_PUSH_FACT_DIR" ]]; then
    return "$_PUSH_FACT_RC"
  fi
  _PUSH_FACT_DIR="$dir"
  _PUSH_FACT_BRANCH=""
  _PUSH_FACT_ONBRANCH=0
  _PUSH_FACT_PUSH_DEFAULT="simple"
  _PUSH_FACT_RC=2
  # GIT_CONFIG changes only what `git config` reads, never what push uses.
  if ! out=$(env -u GIT_CONFIG git -C "$dir" rev-parse --git-common-dir \
    --symbolic-full-name HEAD 2>/dev/null); then
    # Only a directory provably outside every repository writes nothing.
    physical=$(_canonical_existing_directory "$dir") || return 2
    if _push_dir_outside_repo "$physical"; then
      _PUSH_FACT_RC=1
      return 1
    fi
    return 2
  fi
  common="${out%%$'\n'*}"
  head="${out#*$'\n'}"
  [[ -n "$common" && "$common" != "$out" ]] || return 2
  [[ "$common" == /* ]] || common="$dir/$common"
  [[ "$head" == refs/heads/* ]] && _PUSH_FACT_BRANCH="${head#refs/heads/}"
  # Legacy remote definitions can carry push mappings git still honors.
  if [[ -n "$(find "$common/remotes" "$common/branches" -mindepth 1 \
    -maxdepth 1 -print -quit 2>/dev/null)" ]]; then
    return 2
  fi
  if out=$(env -u GIT_CONFIG git -C "$dir" config --get-regexp \
    '^(push\.default|remote\..*\.(push|mirror)|includeif\.onbranch:.*)$' 2>/dev/null); then
    rc=0
  else
    rc=$?
  fi
  (( rc <= 1 )) || return 2
  remap=0
  while IFS= read -r line; do
    [[ -n "$line" ]] || continue
    case "${line%% *}" in
      push.default)
        push_default="${line#push.default}"
        push_default="${push_default# }"
        _push_lower "$push_default"
        _PUSH_FACT_PUSH_DEFAULT="$_PUSH_LOWER"
        ;;
      remote.*.mirror)
        # git booleans: only an explicit false value is not a mirror. A key
        # with no value (implicit true) prints no space, so `${line#* }` is
        # the whole line and falls through to remap.
        case "${line#* }" in
          [Ff][Aa][Ll][Ss][Ee]|[Nn][Oo]|[Oo][Ff][Ff]|0) ;;
          *) remap=1 ;;
        esac
        ;;
      includeif.onbranch:*) _PUSH_FACT_ONBRANCH=1 ;;
      *) remap=1 ;;
    esac
  done <<<"$out"
  (( remap == 0 )) || return 2
  _PUSH_FACT_RC=0
}

# Set _PUSH_RESOLVED_SPEC to the full ref a named push source <spec> writes
# in <dir>, as git's own ref lookup resolves it (`heads/x`, a symbolic ref, a
# case-folded name). Returns 0 with a refs/heads/* or refs/tags/* name; for a
# source that does not exist yet (`checkout -b x && git push origin x`) keeps
# <spec> when it is a plain branch name; returns 2 for anything else (a root
# ref like ORIG_HEAD, a worktree namespace, revision syntax, a remote ref).
_push_resolve_named_source() {
  local dir="$1" spec="$2" full
  _PUSH_RESOLVED_SPEC=""
  case "$spec" in
    worktrees/*|main-worktree/*) return 2 ;;
  esac
  if full=$(env -u GIT_CONFIG git -C "$dir" rev-parse --symbolic-full-name \
    "$spec" -- 2>/dev/null); then
    full="${full%%$'\n'*}"
    case "$full" in
      refs/heads/?*|refs/tags/?*) ;;
      *) return 2 ;;
    esac
    # A name that resolves through a symbolic ref follows state an earlier
    # command may have changed, exactly like HEAD.
    if [[ "$full" != "refs/heads/${spec#refs/heads/}" && "$full" != "refs/tags/${spec#refs/tags/}" &&
      "$full" != "refs/heads/${spec#heads/}" && "$full" != "refs/tags/${spec#tags/}" ]] &&
      (( _PUSH_CTX_HEAD_CHANGED == 1 || _PUSH_CTX_CONFIG_CHANGED == 1 || _PUSH_CTX_RAN_COMMAND == 1 )); then
      return 2
    fi
    _PUSH_RESOLVED_SPEC="$full"
    return 0
  fi
  # Not a ref yet: it keeps its own name only when nothing ran before the
  # push, or it is the branch the recorded `checkout -b` / `switch -c` of
  # this and-or list created in this directory.
  if (( _PUSH_CTX_RAN_COMMAND == 1 )); then
    [[ -n "$_PUSH_CTX_BRANCH" && "$_PUSH_CTX_BRANCH" == "${spec#refs/heads/}" ]] ||
      return 2
    _push_ctx_branch_applies "$dir" || return 2
  fi
  case "$spec" in
    refs/heads/?*|refs/tags/?*) ;;
    *[!A-Za-z0-9._/-]*|*..*|.*|*/.*|*/|-*|refs/*|heads/*|tags/*|worktrees/*|\
      main-worktree/*)
      return 2
      ;;
  esac
  [[ "$spec" =~ ^[A-Z_]+$ ]] && return 2
  _PUSH_RESOLVED_SPEC="$spec"
}

# Is the physical form of <dir> one the recorded `checkout -b` ran in?
_push_ctx_branch_applies() {
  local phys have
  phys=$(_canonical_existing_directory "$1") || return 1
  for have in "${_PUSH_CTX_BRANCH_DIRS[@]}"; do
    [[ "$have" == "$phys" ]] && return 0
  done
  return 1
}

# Print the destinations of one push segment that depend on its repository.
# Arguments: <refless> <source-only refspec>... (sources already stripped of
# a leading `+`). Uses _PUSH_SEG_DIRS (unset when the directory is unknown).
# Returns 2 when a destination cannot be proven.
_push_contextual_refs() {
  local refless="$1"
  shift
  local dir branch spec rc needs_branch=0
  _PUSH_CTX_USED=1
  [[ -n "${_PUSH_SEG_DIRS+x}" ]] || return 2
  (( _PUSH_CTX_CONFIG_CHANGED == 0 )) || return 2
  (( refless == 1 )) && needs_branch=1
  for spec in "$@"; do
    [[ "$spec" == "HEAD" || "$spec" == "@" ]] && needs_branch=1
  done
  if (( needs_branch == 1 && _PUSH_CTX_HEAD_CHANGED == 1 )) &&
    [[ -z "$_PUSH_CTX_BRANCH" ]]; then
    return 2
  fi

  for dir in "${_PUSH_SEG_DIRS[@]}"; do
    if _push_dir_facts "$dir"; then
      rc=0
    else
      rc=$?
    fi
    if (( rc == 1 )); then
      # Not a repository now, but an earlier command may make it one before
      # the push runs: a named source still writes its own name, anything
      # read from the repository's state is unknown.
      (( needs_branch == 0 && _PUSH_CTX_RAN_COMMAND == 0 )) || return 2
      for spec in "$@"; do
        printf '%s\n' "$spec"
      done
      continue
    fi
    (( rc == 0 )) || return 2
    branch="$_PUSH_FACT_BRANCH"
    if (( needs_branch == 1 )); then
      if [[ -n "$_PUSH_CTX_BRANCH" ]]; then
        # The recorded branch holds only where the checkout ran, and only when
        # no configuration depends on which branch is checked out.
        _push_ctx_branch_applies "$dir" || return 2
        (( _PUSH_FACT_ONBRANCH == 0 )) || return 2
        branch="$_PUSH_CTX_BRANCH"
      fi
      [[ -n "$branch" ]] || return 2
    fi
    case "$_PUSH_FACT_PUSH_DEFAULT" in
      simple|current) ;;
      matching|nothing) (( refless == 0 )) || return 2 ;;
      *) return 2 ;;
    esac
    (( refless == 1 )) && printf '%s\n' "$branch"
    for spec in "$@"; do
      if [[ "$spec" == "HEAD" || "$spec" == "@" ]]; then
        printf '%s\n' "$branch"
        continue
      fi
      _push_resolve_named_source "$dir" "$spec" || return 2
      printf '%s\n' "$_PUSH_RESOLVED_SPEC"
    done
  done
  return 0
}

# ---------------------------------------------------------------------------
# Command text a segment hands to a shell or `eval` ([INV-153], issue #573):
# `bash -c '…'` (any shell, bundled `-lc`, under any wrapper), `su` /
# `runuser` / `flock` / `script` `-c '…'`, `watch …` (run through `sh -c`),
# `eval …`, and a here-string that is a shell's script (`bash <<< '…'`). Such
# text is parsed like a top-level command, recursively, after the same
# comment / heredoc / substitution handling the hook applies at the top.
# Only the segment's own command — after keywords, assignments and wrapper
# commands — is considered, so `printf '%s' bash -c '…'` stays data. Heredocs
# and pipes into a shell are handled by the executable-data checks.

_PUSH_NEST_MAX_DEPTH=3
_PUSH_NEST_MAX_TEXTS=16
# Nested parses (one subshell each) per hook invocation; beyond that the
# destination is unknown, keeping the hook inside its time budget.
_PUSH_NEST_MAX_SPAWNS=24
# `git`, `push`, or either, as a whole word in text (used unquoted after =~).
_PUSH_NEST_GIT_WORD_RE='(^|[^A-Za-z0-9_-])git([^A-Za-z0-9_-]|$)'
_PUSH_NEST_PUSH_WORD_RE='(^|[^A-Za-z0-9_-])push([^A-Za-z0-9_-]|$)'
_PUSH_NEST_GIT_OR_PUSH_WORD_RE='(^|[^A-Za-z0-9_-])(git|push)([^A-Za-z0-9_-]|$)'

# Does the raw command mention anything that can run nested command text?
# A cheap gate so ordinary commands skip the per-segment scan, and so the
# hook does not exit early on text with no literal `push` in it.
_push_command_may_nest() {
  [[ "$1" == *'<<<'* ]] && return 0
  [[ "$1" =~ (^|[[:space:]])-[A-Za-z]*c([[:space:]]|$) ]] && return 0
  [[ "$1" =~ (^|[^A-Za-z0-9_.-])(r?(ba|z|k|mk|da|a|fi|tc|c|ya|po)?sh[0-9.]*|static-sh|busybox|eval|su|runuser|flock|script|watch|coproc)([^A-Za-z0-9_.-]|$) ]] &&
    return 0
  # Another interpreter's inline program matters only when it names a push.
  [[ "$1" =~ (^|[^A-Za-z0-9_.-])(python[0-9.]*|perl|ruby|node|php|lua)([^A-Za-z0-9_.-]|$) &&
    "$1" =~ $_PUSH_NEST_GIT_WORD_RE &&
    "$1" =~ $_PUSH_NEST_PUSH_WORD_RE ]]
}

# A word that is literal text: static, or entirely single-quoted (where `$`
# and backticks do not expand). Sets _PUSH_LITERAL_VALUE.
_push_token_literal_value() {
  local index="$1"
  if _push_token_static_value "$index"; then
    _PUSH_LITERAL_VALUE="$_PUSH_STATIC_VALUE"
    return 0
  fi
  if [[ "${_PUSH_TOKEN_TYPES[index]:-}" == "word" &&
    "${_PUSH_TOKEN_QUOTES[index]:-}" == "single" &&
    "${_PUSH_TOKEN_ANSI[index]:-0}" == "0" ]]; then
    _PUSH_LITERAL_VALUE="${_PUSH_TOKEN_VALUES[index]}"
    return 0
  fi
  return 1
}

# _push_nested_add <index>: record the word at <index> as nested command text.
# A word the parser cannot decode statically is recorded raw: its expansions
# stay non-static tokens in the nested parse, so an expansion in command
# position there is unknown.
_push_nested_add() {
  local index="$1"
  if _push_token_literal_value "$index"; then
    _PUSH_NESTED_TEXT+=("$_PUSH_LITERAL_VALUE")
  elif [[ "${_PUSH_TOKEN_ANSI[index]:-0}" != "0" ]]; then
    # ANSI-C quoting (`$'…\n…'`) is not decoded here: unknown.
    _PUSH_NESTED_UNREADABLE=1
  else
    _push_ctx_plain_word "${_PUSH_TOKEN_VALUES[index]:-}"
    _PUSH_NESTED_TEXT+=("$_PUSH_PLAIN_WORD")
    _PUSH_NESTED_EXPANDS=1
  fi
}

# Is <name> a shell (by basename): sh, bash, rbash, zsh, rzsh, zsh5, ksh,
# mksh, dash, ash, fish, csh, tcsh, yash, posh, static-sh, … (not ssh).
_push_nested_is_shell() {
  [[ "$1" =~ ^(r?(ba|z|k|mk|da|a|fi|tc|c|ya|po)?sh|static-sh)[0-9.]*$ ]]
}

# Executable name of the word at <index> (any quoting, by basename), or fail.
_push_nested_word() {
  local index="$1"
  [[ "${_PUSH_TOKEN_TYPES[index]:-}" == "word" ]] || return 1
  if _push_token_static_value "$index"; then
    if [[ "${_PUSH_TOKEN_QUOTES[index]:-}" == "unquoted" &&
      "$_PUSH_STATIC_VALUE" == *[\*\?\[\{]* ]]; then
      return 1
    fi
    _PUSH_NESTED_WORD="${_PUSH_STATIC_VALUE##*/}"
    return 0
  fi
  return 1
}

# _push_nested_add_argv <first> <end>: record words [first, end) as an argv
# command (flock, watch -x, runuser --), each word quoted so its boundaries
# survive the nested parse.
_push_nested_add_argv() {
  local j value="" word
  for ((j = $1; j < $2; j++)); do
    if _push_token_literal_value "$j"; then
      word="'${_PUSH_LITERAL_VALUE//\'/\'\\\'\'}'"
    else
      _push_ctx_plain_word "${_PUSH_TOKEN_VALUES[j]:-}"
      word="$_PUSH_PLAIN_WORD"
      _PUSH_NESTED_EXPANDS=1
    fi
    value+="${value:+ }$word"
  done
  [[ -n "$value" ]] && _PUSH_NESTED_TEXT+=("$value")
  return 0
}

# _push_nested_add_joined <first> <end>: record words [first, end) joined by
# spaces as one command text (eval, watch without -x).
_push_nested_add_joined() {
  local j value=""
  for ((j = $1; j < $2; j++)); do
    if _push_token_static_value "$j"; then
      value+="${value:+ }$_PUSH_STATIC_VALUE"
    else
      _push_ctx_plain_word "${_PUSH_TOKEN_VALUES[j]:-}"
      value+="${value:+ }$_PUSH_PLAIN_WORD"
      _PUSH_NESTED_EXPANDS=1
    fi
  done
  [[ -n "$value" ]] && _PUSH_NESTED_TEXT+=("$value")
  return 0
}

# _push_nested_skip_herestring <index>: is the word at <index> a here-string
# redirection? Sets _PUSH_AFTER_HERESTRING past it and its word (`<<< w`,
# `0<<< w`) or past the attached form alone (`<<<w`).
_push_nested_skip_herestring() {
  _push_ctx_plain_word "${_PUSH_TOKEN_VALUES[$1]:-}"
  case "$_PUSH_PLAIN_WORD" in
    '<<<'|0'<<<') _PUSH_AFTER_HERESTRING=$(($1 + 2)) ;;
    '<<<'*|0'<<<'*) _PUSH_AFTER_HERESTRING=$(($1 + 1)) ;;
    *) return 1 ;;
  esac
}

# _push_nested_shell_options <first> <end> <shell>: after a shell word, find
# the `-c` command text: the first operand after all options (`bash -c -e
# 'cmd'`, `bash -c -- 'cmd'`). Also fish `-C` / `--init-command`. With no `-c`
# the first operand is a script file and stdin is not read; with neither, a
# here-string on stdin is the script. `-n` (no execution) runs nothing.
# Sets _PUSH_NESTED_SHELL_STDIN=1 when stdin is the script.
_push_nested_shell_options() {
  local j="$1" end="$2" shell="$3" tok cflag=0 sflag=0 done_opts=0
  _PUSH_NESTED_SHELL_STDIN=0
  _PUSH_NESTED_SHELL_CTEXT=0
  while (( j < end )); do
    if _push_nested_skip_herestring "$j"; then
      j="$_PUSH_AFTER_HERESTRING"
      continue
    fi
    if _push_skip_redirection "$j" "$end"; then
      j="$_PUSH_AFTER_REDIRECTION"
      continue
    fi
    if ! _push_token_static_value "$j"; then
      if (( cflag == 1 )); then
        _push_nested_add "$j"
        _PUSH_NESTED_SHELL_CTEXT=1
      elif (( done_opts == 0 && j + 1 < end )); then
        # A dynamic word in option position could be `-c`.
        _PUSH_NESTED_UNREADABLE=1
      fi
      return 0
    fi
    tok="$_PUSH_STATIC_VALUE"
    if (( done_opts == 0 )); then
      case "$tok" in
        --) done_opts=1; j=$((j + 1)); continue ;;
        --command=*|--init-command=*)
          _PUSH_NESTED_TEXT+=("${tok#*=}")
          _PUSH_NESTED_SHELL_CTEXT=1
          j=$((j + 1)); continue
          ;;
        --command|--init-command|-C)
          if [[ "$shell" == fish ]]; then
            (( j + 1 < end )) && _push_nested_add "$((j + 1))"
            _PUSH_NESTED_SHELL_CTEXT=1
            j=$((j + 2)); continue
          fi
          ;;
        -o|+o|-O|+O|--rcfile|--init-file) j=$((j + 2)); continue ;;
        --*) j=$((j + 1)); continue ;;
        -*|+*)
          [[ "$tok" == -*c* ]] && cflag=1
          [[ "$tok" == -*s* && "$tok" != --* ]] && sflag=1
          j=$((j + 1)); continue
          ;;
      esac
    fi
    # First operand: the command text with -c, else a script file — which
    # may itself be stdin; with -s the operands are positional parameters.
    if (( sflag == 1 && cflag == 0 )); then
      _PUSH_NESTED_SHELL_STDIN=1
      return 0
    fi
    if (( cflag == 1 )); then
      _push_nested_add "$j"
      _PUSH_NESTED_SHELL_CTEXT=1
    else
      case "$tok" in
        -|/dev/stdin|/dev/fd/0|/proc/self/fd/0) _PUSH_NESTED_SHELL_STDIN=1 ;;
      esac
    fi
    return 0
  done
  (( cflag == 1 )) || _PUSH_NESTED_SHELL_STDIN=1
  return 0
}

# _push_nested_flock_script <first> <end> <flock|script>: options first (`-c`
# / `--command` give the command text, also bundled `-qc`); then flock's lock
# file is followed by either `-c text` or an argv command, and script's first
# operand is its typescript file.
_push_nested_flock_script() {
  local j="$1" end="$2" kind="$3" tok
  while (( j < end )); do
    if ! _push_token_static_value "$j"; then
      _PUSH_NESTED_UNREADABLE=1
      return 0
    fi
    tok="$_PUSH_STATIC_VALUE"
    case "$kind:$tok" in
      *:--command=*) _PUSH_NESTED_TEXT+=("${tok#*=}"); return 0 ;;
      *:-c|*:--command|script:-[!-]*c)
        (( j + 1 < end )) && _push_nested_add "$((j + 1))"
        return 0
        ;;
      flock:-w|flock:--timeout|flock:-E|flock:--conflict-exit-code|\
        script:-E|script:--echo|script:-I|script:--log-in|script:-O|\
        script:--log-out|script:-B|script:--log-io|script:-T|\
        script:--log-timing|script:-m|script:--logging-format)
        j=$((j + 2)); continue
        ;;
      *:--) j=$((j + 1)); break ;;
      *:-*) j=$((j + 1)); continue ;;
    esac
    break
  done
  [[ "$kind" == flock ]] || return 0
  # flock <file> -c text | flock <file> command [args...]
  j=$((j + 1))
  (( j < end )) || return 0
  if _push_token_static_value "$j" &&
    [[ "$_PUSH_STATIC_VALUE" == -c || "$_PUSH_STATIC_VALUE" == --command ]]; then
    (( j + 1 < end )) && _push_nested_add "$((j + 1))"
    return 0
  fi
  _push_nested_add_argv "$j" "$end"
}

# _push_nested_cflag_options <first> <end>: `su` / `runuser` take their
# command text from `-c` / `--command` (`--command=…`) anywhere (su passes
# arguments after the user to the shell); `runuser -u USER -- command…`
# runs an argv command.
_push_nested_cflag_options() {
  local j="$1" end="$2" tok
  for ((; j < end; j++)); do
    if ! _push_token_static_value "$j"; then
      _push_ctx_plain_word "${_PUSH_TOKEN_VALUES[j]:-}"
      case "$_PUSH_PLAIN_WORD" in
        --command=*|--session-command=*)
          _PUSH_NESTED_TEXT+=("${_PUSH_PLAIN_WORD#*=}")
          [[ "${_PUSH_TOKEN_VALUES[j]:-}" == *[\$\`]* ]] && _PUSH_NESTED_EXPANDS=1
          ;;
      esac
      continue
    fi
    tok="$_PUSH_STATIC_VALUE"
    case "$tok" in
      --command=*|--session-command=*) _PUSH_NESTED_TEXT+=("${tok#*=}") ;;
      --command|--session-command|-c)
        (( j + 1 < end )) && _push_nested_add "$((j + 1))"
        j=$((j + 1))
        ;;
      --) _push_nested_add_argv "$((j + 1))" "$end"; return 0 ;;
      --*) ;;
      -*c*) (( j + 1 < end )) && _push_nested_add "$((j + 1))"; j=$((j + 1)) ;;
    esac
  done
}

# Collect the command text segment [start, end) executes into
# _PUSH_NESTED_TEXT, with _PUSH_NESTED_DIR_FLAG (directory unknown) and
# _PUSH_NESTED_CONFIG_FLAG (environment or configuration unknown) for the
# context it runs in, and _PUSH_NESTED_UNREADABLE when it cannot be decoded.
_push_nested_collect() {
  local start="$1" end="$2" i j word value herestring="" herestring_dynamic=0
  local xargs_replace="" wrapped=0 glued
  _PUSH_NESTED_TEXT=()
  _PUSH_NESTED_EXPANDS=0
  _PUSH_NESTED_UNREADABLE=0
  _PUSH_NESTED_DIR_FLAG=0
  _PUSH_NESTED_CONFIG_FLAG=0
  _PUSH_NESTED_SHELL_STDIN=0
  _PUSH_NESTED_SHELL_CTEXT=0

  # A here-string anywhere in the segment is the shell's stdin: `<<< w`,
  # `0<<< w`, attached `<<<w` or `bash<<<w`.
  for ((i = start; i < end; i++)); do
    value="${_PUSH_TOKEN_VALUES[i]:-}"
    [[ "$value" == *'<<<'* ]] || continue
    _push_ctx_plain_word "$value"
    case "$_PUSH_PLAIN_WORD" in
      '<<<'|0'<<<')
        if (( i + 1 < end )); then
          if _push_token_static_value "$((i + 1))"; then
            herestring="$_PUSH_STATIC_VALUE"
          else
            _push_ctx_plain_word "${_PUSH_TOKEN_VALUES[i + 1]:-}"
            herestring="$_PUSH_PLAIN_WORD"
            herestring_dynamic=1
          fi
        fi
        ;;
      *'<<<'*)
        herestring="${_PUSH_PLAIN_WORD#*<<<}"
        [[ "$value" == *[\$\`]* ]] && herestring_dynamic=1
        # `bash<<<w`, `/bin/bash<<<w`: the command word is glued to the
        # redirection.
        glued="${_PUSH_PLAIN_WORD%%<<<*}"
        _push_nested_is_shell "${glued##*/}" && _PUSH_NESTED_SHELL_STDIN=1
        ;;
    esac
  done

  # Walk to the segment's command, through keywords, assignments, leading
  # redirections and wrapper commands.
  i="$start"
  while (( i < end )); do
    if [[ "${_PUSH_TOKEN_VALUES[i]:-}" == *'<<<'* ]] &&
      _push_nested_skip_herestring "$i"; then
      i="$_PUSH_AFTER_HERESTRING"
      continue
    fi
    if _push_skip_redirection "$i" "$end"; then
      i="$_PUSH_AFTER_REDIRECTION"
      continue
    fi
    if _push_token_is_assignment_word "$i"; then
      if _push_ctx_sensitive_assignment "${_PUSH_TOKEN_VALUES[i]}"; then
        _PUSH_NESTED_DIR_FLAG=1
        _PUSH_NESTED_CONFIG_FLAG=1
      fi
      i=$((i + 1))
      continue
    fi
    _push_nested_word "$i" || break
    word="$_PUSH_NESTED_WORD"
    case "$word" in
      '!'|'{'|'}'|if|then|elif|else|do|while|until|time|nohup|setsid|unbuffer|\
        builtin|command|exec|busybox|coproc)
        [[ "$word" == busybox ]] && wrapped=1
        i=$((i + 1))
        while (( i < end )) && _push_token_static_value "$i" &&
          [[ "$_PUSH_STATIC_VALUE" == -* ]]; do
          case "$word:$_PUSH_STATIC_VALUE" in
            exec:-a|time:-f|time:-o|time:--format|time:--output) i=$((i + 2)) ;;
            *) i=$((i + 1)) ;;
          esac
        done
        continue
        ;;
      env|sudo|doas|nice|ionice|stdbuf|timeout|chrt|taskset|xargs|strace|ltrace)
        wrapped=1
        [[ "$word" == sudo || "$word" == doas ]] && _PUSH_NESTED_CONFIG_FLAG=1
        i=$((i + 1))
        while (( i < end )); do
          if _push_token_is_assignment_word "$i"; then
            if _push_ctx_sensitive_assignment "${_PUSH_TOKEN_VALUES[i]}"; then
              _PUSH_NESTED_DIR_FLAG=1
              _PUSH_NESTED_CONFIG_FLAG=1
            fi
            i=$((i + 1))
            continue
          fi
          if _push_token_static_value "$i"; then
            value="$_PUSH_STATIC_VALUE"
          elif [[ "${_PUSH_TOKEN_VALUES[i]:-}" == -* ]]; then
            # An option word with braces or quotes (`-I{}`) is still an option.
            _push_ctx_plain_word "${_PUSH_TOKEN_VALUES[i]}"
            value="$_PUSH_PLAIN_WORD"
          else
            break
          fi
          case "$word:$value" in
            *:-C|*:-C?*|*:--chdir|*:--chdir=*|*:-D|*:--chdir*|*:-i|*:--login|\
              *:-H|*:--set-home|*:--ignore-environment|*:-u|*:-u?*|*:--unset|\
              *:--unset=*|*:-E|*:--preserve-env*)
              [[ "$word" == xargs ]] || { _PUSH_NESTED_DIR_FLAG=1; _PUSH_NESTED_CONFIG_FLAG=1; }
              ;;
          esac
          case "$word:$value" in
            xargs:-I)
              (( i + 1 < end )) && _push_token_static_value "$((i + 1))" &&
                xargs_replace="$_PUSH_STATIC_VALUE"
              i=$((i + 2)); continue
              ;;
            xargs:-I?*|xargs:--replace=*)
              xargs_replace="${value#-I}"
              xargs_replace="${xargs_replace#--replace=}"
              i=$((i + 1)); continue
              ;;
            xargs:-i|xargs:--replace) xargs_replace="{}"; i=$((i + 1)); continue ;;
            env:-S|env:--split-string)
              # `env -S 'cmd args'` splits its value into a command line.
              (( i + 1 < end )) && _push_nested_add "$((i + 1))"
              i=$((i + 2)); continue
              ;;
            env:-S?*|env:--split-string=*)
              _PUSH_NESTED_TEXT+=("${value#-S}")
              i=$((i + 1)); continue
              ;;
            env:-u|env:-C|env:--unset|env:--chdir|\
              sudo:-u|sudo:-g|sudo:-C|sudo:-D|sudo:-h|sudo:-p|sudo:-r|sudo:-t|\
              sudo:-U|sudo:--user|sudo:--group|sudo:--chdir|sudo:--host|\
              sudo:--prompt|sudo:--role|sudo:--type|sudo:--close-from|\
              sudo:--other-user|doas:-u|nice:-n|nice:--adjustment|ionice:-c|\
              ionice:-n|ionice:--class|ionice:--classdata|stdbuf:-i|stdbuf:-o|\
              stdbuf:-e|stdbuf:--input|stdbuf:--output|stdbuf:--error|\
              timeout:-k|timeout:-s|timeout:--kill-after|timeout:--signal|\
              xargs:-n|xargs:-P|xargs:-d|xargs:-E|xargs:-L|xargs:-s|xargs:-a|\
              xargs:--max-args|xargs:--max-procs|xargs:--delimiter|xargs:--eof|\
              xargs:--max-lines|xargs:--max-chars|xargs:--arg-file|\
              strace:-o|strace:-e|strace:-p)
              i=$((i + 2)); continue
              ;;
            *:-*) i=$((i + 1)); continue ;;
          esac
          # A wrapper's own positional (timeout DURATION, chrt PRIO,
          # taskset MASK) precedes the command.
          case "$word" in
            timeout|chrt|taskset) i=$((i + 1)) ;;
          esac
          break
        done
        continue
        ;;
    esac
    break
  done
  # `bash<<<'…'`: the shell and its here-string script are one word.
  if (( _PUSH_NESTED_SHELL_STDIN == 1 )); then
    _PUSH_NESTED_TEXT+=("$herestring")
    (( herestring_dynamic == 0 )) || _PUSH_NESTED_EXPANDS=1
    return 0
  fi
  (( i < end )) || return 0
  if ! _push_nested_word "$i"; then
    # The command word cannot be decoded: it may be a shell. Unknown when
    # the rest of the segment could hand it a push.
    for ((j = i + 1; j < end; j++)); do
      _push_ctx_plain_word "${_PUSH_TOKEN_VALUES[j]:-}"
      if [[ "$_PUSH_PLAIN_WORD" =~ $_PUSH_NEST_GIT_OR_PUSH_WORD_RE ||
        "$_PUSH_PLAIN_WORD" =~ ^-[A-Za-z]*c$ ]]; then
        _PUSH_NESTED_UNREADABLE=1
        break
      fi
    done
    return 0
  fi
  word="$_PUSH_NESTED_WORD"
  if _push_nested_is_shell "$word"; then
    _push_nested_shell_options "$((i + 1))" "$end" "$word"
    word="<shell>"
  fi
  case "$word" in
    '<shell>') ;;
    su|runuser)
      _PUSH_NESTED_CONFIG_FLAG=1
      for ((j = i + 1; j < end; j++)); do
        _push_token_static_value "$j" || continue
        case "$_PUSH_STATIC_VALUE" in
          -|-l|--login) _PUSH_NESTED_DIR_FLAG=1 ;;
        esac
      done
      _push_nested_cflag_options "$((i + 1))" "$end"
      ;;
    flock|script)
      _push_nested_flock_script "$((i + 1))" "$end" "$word"
      ;;
    watch)
      # watch runs its operands through `sh -c`, or execs them as an argv
      # with -x / --exec.
      local watch_exec=0
      for ((j = i + 1; j < end; j++)); do
        _push_token_static_value "$j" || break
        case "$_PUSH_STATIC_VALUE" in
          -x|--exec) watch_exec=1 ;;
          -n|--interval|-q|--equexit) j=$((j + 1)) ;;
          --) j=$((j + 1)); break ;;
          -*) ;;
          *) break ;;
        esac
      done
      if (( watch_exec == 1 )); then
        _push_nested_add_argv "$j" "$end"
      else
        _push_nested_add_joined "$j" "$end"
      fi
      ;;
    python*|perl|ruby|node|php|lua)
      # Another interpreter's inline program is not parsed; one naming both
      # git and push is unknown.
      for ((j = i + 1; j < end; j++)); do
        _push_ctx_plain_word "${_PUSH_TOKEN_VALUES[j]:-}"
        if [[ "$_PUSH_PLAIN_WORD" =~ $_PUSH_NEST_GIT_WORD_RE &&
          "$_PUSH_PLAIN_WORD" =~ $_PUSH_NEST_PUSH_WORD_RE ]]; then
          _PUSH_NESTED_UNREADABLE=1
          break
        fi
      done
      ;;
    eval)
      # eval joins its operands with spaces and runs the result here.
      # `eval $(cmd)` unmasked: the segment ends at the `(` of a command
      # substitution, whose output — another program's — is the text: a
      # residual unless the substitution names git or push.
      if (( end == i + 2 )) && [[ "${_PUSH_TOKEN_VALUES[i + 1]:-}" == '$' &&
        "${_PUSH_TOKEN_TYPES[end]:-}" == "operator" && "${_PUSH_TOKEN_VALUES[end]:-}" == "(" ]]; then
        local depth_paren=0
        for ((j = end; j < ${#_PUSH_TOKEN_VALUES[@]}; j++)); do
          if [[ "${_PUSH_TOKEN_TYPES[j]}" == "operator" ]]; then
            [[ "${_PUSH_TOKEN_VALUES[j]}" == "(" ]] && depth_paren=$((depth_paren + 1))
            [[ "${_PUSH_TOKEN_VALUES[j]}" == ")" ]] && depth_paren=$((depth_paren - 1))
            (( depth_paren > 0 )) || break
          elif [[ "${_PUSH_TOKEN_VALUES[j]}" =~ $_PUSH_NEST_GIT_OR_PUSH_WORD_RE ]]; then
            _PUSH_NESTED_UNREADABLE=1
            break
          fi
        done
        return 0
      fi
      _push_nested_add_joined "$((i + 1))" "$end"
      ;;
    *)
      # A wrapper option of unknown arity may have hidden the real command:
      # a later word that runs command text is unknown.
      if (( wrapped == 1 )); then
        for ((j = i + 1; j < end; j++)); do
          _push_token_static_value "$j" || continue
          if _push_nested_is_shell "${_PUSH_STATIC_VALUE##*/}"; then
            _PUSH_NESTED_UNREADABLE=1
            break
          fi
          case "${_PUSH_STATIC_VALUE##*/}" in
            eval|su|runuser|flock|script|watch)
              _PUSH_NESTED_UNREADABLE=1
              break
              ;;
          esac
        done
      fi
      ;;
  esac
  if [[ -n "$herestring" ]]; then
    # The here-string is the shell's script, or may be read as one by the
    # -c text (`bash -c 'bash' <<< …`, `bash -c 'source /dev/stdin' <<< …`).
    if (( _PUSH_NESTED_SHELL_STDIN == 0 && ${_PUSH_NESTED_SHELL_CTEXT:-0} == 1 )); then
      for value in "${_PUSH_NESTED_TEXT[@]}"; do
        if [[ "$value" =~ (^|[^A-Za-z0-9_.-])(bash|sh|zsh|dash|ksh|mksh|ash|fish|rbash|yash|posh|csh|tcsh|eval|source|\.)([^A-Za-z0-9_.-]|$) ||
          "$value" == */dev/stdin* || "$value" == */dev/fd/0* || "$value" == */proc/self/fd/0* ]]; then
          _PUSH_NESTED_SHELL_STDIN=1
          break
        fi
      done
    fi
    if (( _PUSH_NESTED_SHELL_STDIN == 1 )); then
      _PUSH_NESTED_TEXT+=("$herestring")
      (( herestring_dynamic == 0 )) || _PUSH_NESTED_EXPANDS=1
    fi
  fi
  # `xargs -I R sh -c '…R…'` substitutes its input into the command text.
  # The input substituted for R is data from another program (a residual),
  # except where it becomes the command or the text already names a push.
  if [[ -n "$xargs_replace" ]]; then
    for value in "${_PUSH_NESTED_TEXT[@]}"; do
      [[ "$value" == *"$xargs_replace"* ]] || continue
      if [[ "$value" =~ $_PUSH_NEST_GIT_OR_PUSH_WORD_RE ]] ||
        [[ "${value#"${value%%[![:space:]]*}"}" == "$xargs_replace"* ]] ||
        [[ "$value" =~ [\;\&\|\(][[:space:]]*"$xargs_replace" ]] ||
        [[ "$value" =~ (^|[^A-Za-z0-9_.-])(eval|source|\.|-c|[A-Za-z0-9_-]*sh)[[:space:]]+[\"\']?"$xargs_replace" ]]; then
        _PUSH_NESTED_UNREADABLE=1
      fi
    done
  fi
  return 0
}

# Emit the destinations of the command text segment [start, end) runs, and
# set _PUSH_NESTED_RC: 0 a nested push was parsed, 1 none, 2 unknown.
# Runs in the caller's shell (it advances the lazy walk); each nested parse
# runs in a subshell so its tokens and walk state stay separate.
_push_nested_segment_refs() {
  local start="$1" end="$2" k text out rc strip_rc depth="${_PUSH_NEST_DEPTH:-0}"
  local record effect_head effect_config effect_unknown spawns
  _PUSH_NESTED_RC=1
  _PUSH_NESTED_PARSED=0
  _push_nested_collect "$start" "$end"
  (( _PUSH_NESTED_UNREADABLE == 0 )) || _PUSH_NESTED_RC=2
  (( ${#_PUSH_NESTED_TEXT[@]} > 0 )) || return 0
  if (( depth >= _PUSH_NEST_MAX_DEPTH || ${#_PUSH_NESTED_TEXT[@]} > _PUSH_NEST_MAX_TEXTS )); then
    _PUSH_NESTED_RC=2
    return 0
  fi
  _push_ctx_catch_up
  _PUSH_NESTED_EFFECT_HEAD=0
  _PUSH_NESTED_EFFECT_CONFIG=0
  # Text with an expansion the child resolves, or a word that could not be
  # decoded, was not parsed in full: the outer walk keeps its opaque rule.
  _PUSH_NESTED_PARSED=1
  (( _PUSH_NESTED_UNREADABLE == 0 && _PUSH_NESTED_EXPANDS == 0 )) || _PUSH_NESTED_PARSED=0
  for ((k = 0; k < ${#_PUSH_NESTED_TEXT[@]}; k++)); do
    text="${_PUSH_NESTED_TEXT[k]}"
    # The same preprocessing the hook applies at the top level.
    if out=$(_strip_shell_non_executable_regions "$text"); then
      text="$out"
    else
      strip_rc=$?
      (( strip_rc == 2 )) && text="$out"
    fi
    # Text that names no git or gh and cannot itself run command text can
    # neither push nor switch a branch: no subshell needed.
    if (( _PUSH_NESTED_EXPANDS == 0 )) && [[ "$text" != *[\$\`\'\"\\\*\?\[\{]* ]] &&
      ! [[ "$text" =~ (^|[^A-Za-z0-9_.-])(git|gh)([^A-Za-z0-9_-]|$) ]] &&
      ! _push_command_may_nest "$text"; then
      continue
    fi
    _PUSH_NEST_SPAWNS=$(( ${_PUSH_NEST_SPAWNS:-0} + 1 ))
    if (( _PUSH_NEST_SPAWNS > _PUSH_NEST_MAX_SPAWNS )); then
      _PUSH_NESTED_RC=2
      _PUSH_NESTED_PARSED=0
      continue
    fi
    if [[ "$text" == *'$('* || "$text" == *'`'* || "$text" == *'<('* || "$text" == *'>('* ]]; then
      # Substitution bodies are not walked for their effects.
      _PUSH_NESTED_PARSED=0
      if _shell_substitutions_contain_git_operation "push" "$text"; then
        _PUSH_NESTED_RC=2
        continue
      fi
    fi
    # The subshell prints the nested destinations, then one record line:
    # <US>rc head-changed config-changed.
    out=$(
      _PUSH_NEST_DEPTH=$((depth + 1))
      _PUSH_NEST_INHERIT=1
      _PUSH_NEST_DIR_UNKNOWN="$_PUSH_NESTED_DIR_FLAG"
      _PUSH_NEST_CONFIG_UNKNOWN="$_PUSH_NESTED_CONFIG_FLAG"
      unset _PUSH_PREPARED_COMMAND
      if parse_push_target_refspec "$text"; then
        rc=0
      else
        rc=$?
      fi
      _push_ctx_catch_up
      printf '\037%s %s %s %s %s\n' "$rc" "$_PUSH_CTX_HEAD_CHANGED" \
        "$_PUSH_CTX_CONFIG_CHANGED" "$_PUSH_CTX_UNKNOWN" "${_PUSH_NEST_SPAWNS:-0}"
    )
    record="${out##*$'\037'}"
    out="${out%$'\037'*}"
    out="${out%$'\n'}"
    read -r rc effect_head effect_config effect_unknown spawns <<<"$record"
    [[ "$rc" =~ ^[0-2]$ ]] || { _PUSH_NESTED_RC=2; _PUSH_NESTED_PARSED=0; continue; }
    [[ "${spawns:-}" =~ ^[0-9]+$ ]] && (( spawns > _PUSH_NEST_SPAWNS )) && _PUSH_NEST_SPAWNS="$spawns"
    # A nested walk that lost track of its state (`set -a`, `eval`, …) may
    # have done anything to the branch and configuration.
    if (( ${effect_unknown:-1} != 0 )); then
      effect_head=1
      effect_config=1
    fi
    (( ${effect_head:-1} == 0 )) || _PUSH_NESTED_EFFECT_HEAD=1
    (( ${effect_config:-1} == 0 )) || _PUSH_NESTED_EFFECT_CONFIG=1
    if (( rc == 0 || rc == 2 )); then
      [[ -n "$out" ]] && printf '%s\n' "$out"
      # The nested push may read the walk's state; a later loop iteration
      # could change it.
      _PUSH_CTX_USED=1
      if (( rc == 2 )); then
        _PUSH_NESTED_RC=2
      elif (( _PUSH_NESTED_RC == 1 )); then
        _PUSH_NESTED_RC=0
      fi
    fi
  done
}

# Is the command word of segment [start, end) — after keywords, assignments
# and redirections — an expansion or otherwise not a static word?
_push_segment_command_is_dynamic() {
  local i="$1" end="$2" raw
  while (( i < end )); do
    if _push_skip_redirection "$i" "$end"; then
      i="$_PUSH_AFTER_REDIRECTION"
      continue
    fi
    if _push_token_is_assignment_word "$i"; then
      i=$((i + 1))
      continue
    fi
    if ! _push_token_static_value "$i"; then
      raw="${_PUSH_TOKEN_VALUES[i]:-}"
      # `eval "$(ssh-agent -s)"`: the command is another program's output, a
      # residual like any program — unless the text names a push. Unmasked,
      # the tokenizer splits `$(` into a `$` word and a `(` operator.
      if [[ "$raw" == '$' && "${_PUSH_TOKEN_TYPES[i + 1]:-}" == "operator" &&
        "${_PUSH_TOKEN_VALUES[i + 1]:-}" == "(" ]] ||
        [[ "$raw" == *'$('* || "$raw" == *'`'* ]]; then
        local k
        for ((k = i; k < end; k++)); do
          [[ "${_PUSH_TOKEN_VALUES[k]:-}" =~ $_PUSH_NEST_GIT_OR_PUSH_WORD_RE ]] &&
            return 0
        done
        return 1
      fi
      return 0
    fi
    case "$_PUSH_STATIC_VALUE" in
      '!'|'{'|'}'|'if'|'then'|'elif'|'else'|'fi'|'do'|'done'|'while'|'until'|'time'|'esac') i=$((i + 1)) ;;
      *) return 1 ;;
    esac
  done
  return 1
}

# The walk is lazy: parse_push_target_refspec queues each non-push segment
# and operator, and the queue is replayed only when a push actually needs a
# directory (and, at the end, to finish the loop check). Commands with no
# such push pay nothing for it — the hook has a time budget.
_push_ctx_queue_reset() {
  _PUSH_CTXQ_KIND=()
  _PUSH_CTXQ_START=()
  _PUSH_CTXQ_END=()
  _PUSH_CTXQ_TERM=()
  _PUSH_CTXQ_NESTED=()
  _PUSH_CTXQ_NEXT=0
  _PUSH_CTX_READY=0
}

# _push_ctx_enqueue <seg|op> <start> <end> <terminator> [<nested-effects>]
# <nested-effects> ("<head> <config>") marks a segment whose executed command
# text was parsed in full: the walk applies those effects instead of treating
# its quoted git text as opaque.
_push_ctx_enqueue() {
  _PUSH_CTXQ_KIND+=("$1")
  _PUSH_CTXQ_START+=("$2")
  _PUSH_CTXQ_END+=("$3")
  _PUSH_CTXQ_TERM+=("$4")
  _PUSH_CTXQ_NESTED+=("${5:-}")
}

# Bring the walk state up to date with everything queued so far.
_push_ctx_catch_up() {
  local k
  if (( _PUSH_CTX_READY == 0 )); then
    _push_ctx_reset
    _PUSH_CTX_READY=1
  fi
  for ((k = _PUSH_CTXQ_NEXT; k < ${#_PUSH_CTXQ_KIND[@]}; k++)); do
    if [[ "${_PUSH_CTXQ_KIND[k]}" == "seg" ]]; then
      _push_ctx_segment "${_PUSH_CTXQ_START[k]}" "${_PUSH_CTXQ_END[k]}" \
        "${_PUSH_CTXQ_TERM[k]}" "${_PUSH_CTXQ_NESTED[k]:-}"
    else
      _push_ctx_operator "${_PUSH_CTXQ_TERM[k]}"
    fi
  done
  _PUSH_CTXQ_NEXT=${#_PUSH_CTXQ_KIND[@]}
}

# Long and short `git push` options the parsers understand. Git accepts any
# unambiguous prefix of a long option (`--mir` is `--mirror`), so an option
# outside this list could be a bulk push or take a value, and is unknown.
_push_option_is_known() {
  case "$1" in
    --all|--branches|--mirror|--tags|--no-tags|--follow-tags|--no-follow-tags|\
      --no-verbose|--no-quiet|--no-dry-run|--no-porcelain|\
      --delete|--dry-run|--porcelain|--force|--no-force|\
      --force-with-lease|--force-with-lease=*|--no-force-with-lease|\
      --force-if-includes|--no-force-if-includes|--atomic|--no-atomic|\
      --signed|--signed=*|--no-signed|--set-upstream|--no-set-upstream|\
      --thin|--no-thin|--quiet|--verbose|--progress|--no-progress|\
      --prune|--no-prune|--verify|--no-verify|--ipv4|--ipv6|\
      --recurse-submodules|--recurse-submodules=*|--no-recurse-submodules|\
      --push-option=*|--receive-pack=*|--exec=*|--repo=*|--all=*|--mirror=*|\
      --tags=*|-o?*)
      return 0
      ;;
    --*) return 1 ;;
    -*)
      # Bundled short flags without values.
      [[ "$1" =~ ^-[nfuqvd46]+$ ]]
      return
      ;;
  esac
  return 1
}

parse_push_target_refspec() {
  local command="$1"
  local tok decoded r src dst terminator
  local segment_start=0 segment_end i j n rc redirect_rc
  local found_remote saw_all saw_mirror saw_tags_flag refless options_done dispatch
  local matched=0 unknown=0 may_nest=0 nested_effects
  local -a refspecs src_only
  _push_prepare_command_tokens "$command"
  _push_ctx_queue_reset
  _push_command_may_nest "$command" && may_nest=1
  n=${#_PUSH_TOKEN_VALUES[@]}

  for ((segment_end = 0; segment_end <= n; segment_end++)); do
    if (( segment_end < n )) &&
      [[ "${_PUSH_TOKEN_TYPES[segment_end]}" != "operator" ]]; then
      continue
    fi
    terminator=""
    (( segment_end < n )) &&
      terminator="${_PUSH_TOKEN_VALUES[segment_end]}"
    if (( segment_start < segment_end )); then
      if _push_segment_git_start \
        "$segment_start" "$segment_end" "$terminator"; then
        rc=0
      else
        rc=$?
      fi
      if (( rc == 2 )); then
        unknown=1
      elif (( rc == 1 )); then
        if (( ${_PUSH_NEST_DEPTH:-0} > 0 )) &&
          _push_segment_command_is_dynamic "$segment_start" "$segment_end"; then
          # In text a shell runs, `$1` / `"$@"` / `$CMD` in command position
          # is whatever the child expands it to ([INV-153]).
          matched=1
          unknown=1
        fi
        nested_effects=""
        if (( may_nest == 1 )); then
          _push_nested_segment_refs "$segment_start" "$segment_end"
          case "$_PUSH_NESTED_RC" in
            0) matched=1 ;;
            2) matched=1; unknown=1 ;;
          esac
          if (( _PUSH_NESTED_PARSED == 1 && ${#_PUSH_NESTED_TEXT[@]} > 0 )); then
            nested_effects="$_PUSH_NESTED_EFFECT_HEAD $_PUSH_NESTED_EFFECT_CONFIG"
          elif (( _PUSH_NESTED_SHELL_STDIN == 1 && ${#_PUSH_NESTED_TEXT[@]} == 0 )); then
            # `… | sh`, `sh < file`: the script comes from elsewhere.
            nested_effects="1 1"
          fi
        fi
        _push_ctx_enqueue seg "$segment_start" "$segment_end" "$terminator" \
          "$nested_effects"
      else
      i="$_PUSH_GIT_INDEX"
      j=$((_PUSH_OPERATION_INDEX + 1))
      matched=1
      found_remote=0
      options_done=0
      saw_all=0
      saw_mirror=0
      saw_tags_flag=0
      refspecs=()

      while (( j < segment_end )); do
        if _push_skip_redirection "$j" "$segment_end"; then
          j="$_PUSH_AFTER_REDIRECTION"
          continue
        else
          redirect_rc=$?
          if (( redirect_rc == 2 )); then
            unknown=1
            break
          fi
        fi
        if ! _push_token_static_value "$j"; then
          if (( found_remote == 0 )); then
            found_remote=1
            _push_token_is_single_shell_word "$j" || unknown=1
          else
            unknown=1
          fi
          ((j++))
          continue
        fi
        tok="$_PUSH_STATIC_VALUE"
        if (( options_done == 0 )) && [[ "$tok" == "--" ]]; then
          options_done=1
          j=$((j + 1))
          continue
        fi
        # An unquoted glob character may be expanded by the shell before git
        # sees it, so the parsed text is not the ref git receives.
        if [[ "${_PUSH_TOKEN_QUOTES[j]:-}" == "unquoted" && "$tok" == *[\*\?\[]* ]]; then
          unknown=1
        fi
        # After `--` every token is an operand, whatever it looks like.
        dispatch="$tok"
        (( options_done == 0 )) || dispatch="operand:$tok"
        case "$dispatch" in
          --all|--all=*|--branches|--branches=*) saw_all=1 ;;
          --mirror|--mirror=*) saw_mirror=1 ;;
          --tags|--tags=*) saw_tags_flag=1 ;;
          --no-tags) saw_tags_flag=0 ;;
          --delete|-d) ;;
          --repo|-o|--push-option|--receive-pack|--exec)
            (( j + 1 < segment_end )) || { unknown=1; break; }
            j=$((j + 2))
            continue
            ;;
          -*)
            # [INV-152]: an abbreviated or unknown option may be a bulk push.
            _push_option_is_known "$tok" || unknown=1
            ;;
          *)
            if (( found_remote == 0 )); then
              found_remote=1
              if ! _push_token_is_single_shell_word "$j"; then
                unknown=1
              fi
              ((j++))
              continue
            fi
            if ! _push_token_static_value "$j"; then
              unknown=1
              ((j++))
              continue
            fi
            decoded="$_PUSH_STATIC_VALUE"
            if [[ "$decoded" == "tag" ]] && (( j + 1 < segment_end )); then
              if _push_token_static_value "$((j + 1))"; then
                refspecs+=("refs/tags/${_PUSH_STATIC_VALUE}")
              else
                unknown=1
              fi
              ((j++))
            else
              refspecs+=("$decoded")
            fi
            ;;
        esac
        ((j++))
      done

      if (( saw_all == 1 )); then
        printf '%s\n' "__ALL__"
      elif (( saw_mirror == 1 )); then
        printf '%s\n' "__MIRROR__"
      elif (( saw_tags_flag == 1 && ${#refspecs[@]} == 0 )); then
        printf '%s\n' "__TAGS__"
      else
        src_only=()
        for r in "${refspecs[@]}"; do
          # A leading `+` only forces the update; the destination is the same.
          r="${r#+}"
          # A negative refspec only excludes refs.
          [[ "$r" == ^* ]] && continue
          if [[ "$r" == ":" ]]; then
            # `:` pushes every matching branch, the trunk included.
            printf '%s\n' "__ALL__"
          elif [[ "$r" == *:* ]]; then
            dst="${r#*:}"
            src="${r%%:*}"
            [[ -z "$src" ]] && printf ':%s\n' "$dst" || printf '%s\n' "$dst"
          else
            src_only+=("$r")
          fi
        done
        if (( ${#refspecs[@]} == 0 || ${#src_only[@]} > 0 )); then
          refless=0
          (( ${#refspecs[@]} == 0 )) && refless=1
          _push_ctx_catch_up
          unset _PUSH_SEG_DIRS
          _push_ctx_push_dirs "$segment_start" "$i" "$_PUSH_OPERATION_INDEX" ||
            unset _PUSH_SEG_DIRS
          _push_contextual_refs "$refless" \
            ${src_only[@]+"${src_only[@]}"} || unknown=1
        fi
      fi
      fi
    fi
    if (( segment_end < n )); then
      _push_ctx_enqueue op "" "" "$terminator"
    fi
    segment_start=$((segment_end + 1))
  done

  # A loop or function body may run again after a later `cd` or branch switch,
  # so a destination read from the walk's state is not proven. Events after
  # the last push count too, so finish the walk first.
  if (( _PUSH_CTX_READY == 1 )); then
    _push_ctx_catch_up
    if (( _PUSH_CTX_HAS_LOOP == 1 && _PUSH_CTX_EVENT == 1 && _PUSH_CTX_USED == 1 )); then
      unknown=1
    fi
  fi
  (( _PUSH_TOKEN_MALFORMED == 0 )) || unknown=1
  (( unknown == 0 )) || return 2
  (( matched == 1 )) || return 1
  return 0
}

# ---------------------------------------------------------------------------
# is_trunk_ref <ref> [<trunk_name>]
#
# Returns 0 if <ref> targets the trunk branch, 1 otherwise. <trunk_name>
# defaults to "main" if omitted; pass an explicit name (e.g. "master") to
# match repos with a different trunk.
#
# Recognized forms (all return 0):
#   main
#   refs/heads/main
#   refs/heads/main^         (rev-spec suffix; rare but valid in push)
#
# A leading `:` (delete-push) is stripped before matching, so
#   :main, :refs/heads/main  also return 0
#
# The bulk markers __ALL__ / __MIRROR__ return 0 (they target trunk among
# others). __TAGS__ returns 1 (tags-only push, doesn't write the trunk
# branch ref).
is_trunk_ref() {
  local ref="$1"
  local trunk="${2:-main}"

  case "$ref" in
    __ALL__|__MIRROR__) return 0 ;;
    __TAGS__) return 1 ;;
  esac

  # Strip leading `:` (delete form).
  ref="${ref#:}"

  # A wildcard destination (`refs/heads/*`) writes the trunk when it matches
  # it. Ref names cannot contain `?`, `[` or `\`, so `*` is the only special
  # character and the unquoted glob below mirrors git's refspec match.
  if [[ "$ref" == *'*'* ]]; then
    # shellcheck disable=SC2053 # deliberate glob match against the pattern
    [[ "refs/heads/$trunk" == $ref || "$trunk" == $ref ]] && return 0
    return 1
  fi

  # `heads/<trunk>` is git's `refs/%s` shorthand for refs/heads/<trunk>
  # ([INV-152]); normalize it before the comparisons below.
  [[ "$ref" == heads/* ]] && ref="refs/$ref"

  # Bare trunk
  [[ "$ref" == "$trunk" ]] && return 0

  # Fully-qualified
  [[ "$ref" == "refs/heads/$trunk" ]] && return 0

  # Allow rev-spec suffix on either form (e.g. main^, refs/heads/main~3)
  [[ "$ref" == "$trunk"[\^~]* ]] && return 0
  [[ "$ref" == "refs/heads/$trunk"[\^~]* ]] && return 0

  return 1
}

# ---------------------------------------------------------------------------
# parse_push_remote_operand <command>
#
# Echoes the effective repository operand of a git-push command — a `--repo`
# value, or the first positional remote name / literal URL that overrides it —
# and returns 0. Echoes nothing and returns 0 when the push has no repository
# operand (bare `git push`, which targets the current branch's configured
# remote — a resolvable destination, not an unknown).
#
# Returns 1 for anything this helper cannot confidently read, so callers can
# treat "1" as UNKNOWN and fail closed:
#   - no `git push` invocation on the line
#   - MORE THAN ONE `git push` on the line (`git push a x && git push b y`) —
#     a single answer cannot describe two destinations, and the trunk-ref
#     parser reads refspecs from the whole line, so answering for only the
#     first push would let the second one through unexamined
#   - a quoted or expansion-bearing operand — repository scoping requires an
#     unquoted static token; uncertainty leaves the trunk check armed
#
# Trunk protection compares push DESTINATIONS ([INV-148]), so it must ask which
# remote the push writes to, not assume `origin`. Flag/value skipping mirrors
# parse_push_target_refspec's walk so both helpers agree on what counts as a
# positional.
parse_push_remote_operand() {
  local command="$1"
  local operand="" decoded option terminator options_done=0
  local n segment_start=0 segment_end i j rc pushes=0 found=0 redirect_rc
  _push_prepare_command_tokens "$command"
  n=${#_PUSH_TOKEN_VALUES[@]}

  for ((segment_end = 0; segment_end <= n; segment_end++)); do
    if (( segment_end < n )) &&
      [[ "${_PUSH_TOKEN_TYPES[segment_end]}" != "operator" ]]; then
      continue
    fi
    if (( segment_start < segment_end )); then
      terminator=""
      (( segment_end < n )) &&
        terminator="${_PUSH_TOKEN_VALUES[segment_end]}"
      if _push_segment_git_start \
        "$segment_start" "$segment_end" "$terminator"; then
        rc=0
      else
        rc=$?
      fi
      (( rc != 2 )) || return 1
      if (( rc == 0 )); then
      i="$_PUSH_GIT_INDEX"
      j=$((_PUSH_OPERATION_INDEX + 1))
      pushes=$((pushes + 1))
      (( pushes <= 1 )) || return 1
      while (( j < segment_end )); do
        if _push_skip_redirection "$j" "$segment_end"; then
          j="$_PUSH_AFTER_REDIRECTION"
          continue
        else
          redirect_rc=$?
          (( redirect_rc != 2 )) || return 1
        fi
        _push_token_static_value "$j" || return 1
        option="$_PUSH_STATIC_VALUE"
        if (( options_done == 0 )) && [[ "$option" == "--" ]]; then
          options_done=1
          j=$((j + 1))
          continue
        fi
        (( options_done == 0 )) || option="operand:$option"
        case "$option" in
          --repo)
            (( j + 1 < segment_end )) || return 1
            _push_token_unquoted_static_value "$((j + 1))" || return 1
            operand="$_PUSH_STATIC_VALUE"
            found=1
            j=$((j + 2))
            continue
            ;;
          --repo=*)
            _push_token_unquoted_static_value "$j" || return 1
            operand="${_PUSH_STATIC_VALUE#*=}"
            found=1
            ((j++))
            continue
            ;;
          -o|--push-option|--receive-pack|--exec)
            (( j + 1 < segment_end )) || return 1
            j=$((j + 2))
            continue
            ;;
          -*)
            # [INV-152]: an unknown or abbreviated option may consume the
            # next token, so the remote operand would be misread.
            _push_option_is_known "$option" || return 1
            ;;
          *)
            _push_token_unquoted_static_value "$j" || return 1
            decoded="$_PUSH_STATIC_VALUE"
            operand="$decoded"
            found=1
            break
            ;;
        esac
        ((j++))
      done
      fi
    fi
    segment_start=$((segment_end + 1))
  done

  (( pushes == 1 && _PUSH_TOKEN_MALFORMED == 0 )) || return 1

  if (( found == 1 )); then
    printf '%s\n' "$operand"
  fi
  return 0
}

# ---------------------------------------------------------------------------
# canonical_remote_url <url>
#
# Echoes a comparable form of a git remote URL and returns 0; returns 1 (empty
# output) when nothing comparable remains, so a caller can distinguish
# "canonicalized" from "cannot canonicalize" and fail closed.
#
# Normalized away: scheme, userinfo, port, SSH shorthand's `host:path` colon,
# repeated/leading/trailing slashes in the path, a trailing `.git`, and case.
# Host and path are normalized SEPARATELY, so a `@`, `:`, or `//` inside the
# path can never be mistaken for host syntax.
#
# Purpose is EQUALITY of two URLs naming the same repository, not validation.
# `.wiki` is deliberately never stripped, so `<project>.git` and
# `<project>.wiki.git` stay distinct — that is what makes a wiki's push
# destination recognizably different from its parent project's ([INV-148]).
canonical_remote_url() {
  local url="$1"
  [[ -n "$url" ]] || return 1

  # Strip scheme (https://, git://, ssh://, file://, ...).
  url="${url#*://}"

  # Split host segment from path ONCE, then normalize each independently. Doing
  # this by hand (rather than repeated whole-string edits) is what keeps a `@`,
  # `:`, or `//` inside the PATH from being mistaken for host syntax.
  local host_segment="${url%%/*}" path=""
  [[ "$url" == */* ]] && path="${url#*/}"

  # SSH shorthand `git@host:owner/repo` — the `:` separates host from path, so
  # everything after it belongs to the path. A purely numeric tail is a port,
  # not a path, and is handled by the port strip below.
  # Userinfo (`git@`, `user:token@`) FIRST — it may itself contain a `:`, which
  # must not be mistaken for the SSH host:path separator or a port.
  host_segment="${host_segment##*@}"

  # An IPv6 literal's colons live inside brackets and are not this separator.
  if [[ "$host_segment" == *:* && "$host_segment" != *]* ]]; then
    local after_colon="${host_segment#*:}"
    if [[ -z "$after_colon" || "$after_colon" == *[!0-9]* ]]; then
      # `host:/path` and `host:path` address the same repository — the slash
      # normalization below removes the difference.
      path="${after_colon}/${path}"
      host_segment="${host_segment%%:*}"
    fi
  fi

  # Port (`host:2222`) — host segment only. An IPv6 literal keeps its brackets,
  # so its inner colons are never confused with a port separator. Digit
  # checks use `*[!0-9]*`, not extglob, which bash 3.2 cannot parse here.
  local port="${host_segment##*:}" before_port="${host_segment%:*}"
  if [[ "$host_segment" == *:* && -n "$port" && "$port" != *[!0-9]* ]] &&
    [[ "$before_port" == *"]" || "$host_segment" != *"]"* ]]; then
    host_segment="${host_segment%:*}"
  fi

  # A trailing dot on a hostname is DNS-equivalent (`github.com.` resolves to
  # `github.com`), so it must not make two spellings compare unequal.
  while [[ "$host_segment" == *. ]]; do host_segment="${host_segment%.}"; done

  # Collapse repeated slashes and strip leading/trailing ones: `//a//b/` and
  # `a/b` address the same repository.
  while [[ "$path" == *//* ]]; do path="${path//\/\//\/}"; done
  while [[ "$path" == /* ]]; do path="${path#/}"; done
  while [[ "$path" == */ ]]; do path="${path%/}"; done

  # Resolve `.` / `..` segments — `a/../a/b` and `a/b` name the same repository
  # on the server. Pure string work; no filesystem is consulted. A `..` that
  # would escape the root is dropped rather than retained, so no traversal
  # remains in the comparison key.
  if [[ "$path" == *.* ]]; then
    local -a _segs=() _out=()
    IFS='/' read -ra _segs <<<"$path"
    local _s
    for _s in "${_segs[@]}"; do
      case "$_s" in
        .|"") ;;
        ..) [[ ${#_out[@]} -gt 0 ]] && unset "_out[$((${#_out[@]} - 1))]" ;;
        *) _out+=("$_s") ;;
      esac
    done
    path=""
    for _s in ${_out[@]+"${_out[@]}"}; do path="${path:+$path/}$_s"; done
  fi

  # Lowercase BEFORE stripping `.git` so `.GIT` is removed too. `.wiki` is never
  # touched — that is what keeps a wiki a distinct destination ([INV-148]).
  _push_lower "${host_segment}${path:+/${path}}"
  url="$_PUSH_LOWER"
  url="${url%.git}"
  while [[ "$url" == */ ]]; do url="${url%/}"; done

  [[ -n "$url" ]] || return 1
  printf '%s\n' "$url"
}

# ---------------------------------------------------------------------------
# push_destination_url <repo-dir> <remote-operand>
#
# Echoes the canonical push-destination URL(s) for a push issued from
# <repo-dir> with <remote-operand> (a remote name, a literal URL, or empty for
# bare `git push`), one per line, and returns 0. A remote with several push
# URLs is pushed to all of them, so every one is printed ([INV-152]). Returns
# 1 when any destination cannot be determined — callers MUST treat that as
# "unknown" and fail closed.
#
# Resolution order mirrors git's own:
#   1. an operand that looks like a URL is the destination verbatim, unless
#      `url.<base>.insteadOf` / `pushInsteadOf` could rewrite it (unknown)
#   2. a named remote resolves via `git remote get-url --push` (which honors
#      `remote.<name>.pushurl`)
#   3. no operand → `branch.<b>.pushRemote`, else `remote.pushDefault`, else
#      `branch.<b>.remote`, else `origin` — git's documented push precedence,
#      which is NOT the same as its fetch precedence
#
# Only read-only `git -C` probes are used; no command text is ever executed.
push_destination_url() {
  local repo_dir="$1" operand="${2:-}"
  local remote_name="" url=""

  [[ -n "$repo_dir" ]] || return 1

  if [[ -n "$operand" ]]; then
    # A literal URL (scheme form, or SSH shorthand `host:path`) is used as-is.
    if [[ "$operand" == *://* || "$operand" == *@*:* ]]; then
      # A rewrite rule, or config that cannot be read, leaves it unknown.
      local rewrite_rc=0
      env -u GIT_CONFIG git -C "$repo_dir" config --get-regexp \
        '^url\..*\.(push)?insteadof$' >/dev/null 2>&1 || rewrite_rc=$?
      (( rewrite_rc == 1 )) || return 1
      canonical_remote_url "$operand"
      return
    fi
    remote_name="$operand"
  else
    local branch
    branch=$(git -C "$repo_dir" symbolic-ref --quiet --short HEAD 2>/dev/null) || branch=""
    if [[ -n "$branch" ]]; then
      remote_name=$(env -u GIT_CONFIG git -C "$repo_dir" config --get "branch.${branch}.pushRemote" 2>/dev/null) || remote_name=""
    fi
    if [[ -z "$remote_name" ]]; then
      remote_name=$(env -u GIT_CONFIG git -C "$repo_dir" config --get remote.pushDefault 2>/dev/null) || remote_name=""
    fi
    if [[ -z "$remote_name" && -n "$branch" ]]; then
      remote_name=$(env -u GIT_CONFIG git -C "$repo_dir" config --get "branch.${branch}.remote" 2>/dev/null) || remote_name=""
    fi
    [[ -n "$remote_name" ]] || remote_name="origin"
  fi

  # A local path configured as a remote is still a distinct destination; it is
  # normalized like any other URL so comparison stays defined.
  local urls canonical
  urls=$(git -C "$repo_dir" remote get-url --push --all "$remote_name" 2>/dev/null) ||
    return 1
  [[ -n "$urls" ]] || return 1
  while IFS= read -r url; do
    [[ -n "$url" ]] || return 1
    canonical=$(canonical_remote_url "$url") || return 1
    printf '%s\n' "$canonical"
  done <<<"$urls"
}

# ---------------------------------------------------------------------------
# anchor_owns_destination <anchor-dir> <canonical-destination>
#
# Returns 0 when <canonical-destination> matches ANY remote configured in
# <anchor-dir> (fetch or push URL). Returns 1 ONLY when the anchor was read
# successfully and owns no such remote. Returns 2 when the anchor cannot be
# read at all — not a git repo, no remotes, unreadable `.git` (cross-user
# permissions, a `safe.directory` refusal) — which is UNKNOWN, not "not mine".
# Callers MUST treat 2 as unknown and fail closed: a guard whose protected set
# is unknown must protect everything, or an unreadable anchor becomes a blanket
# opt-out ([INV-148]).
#
# The anchor's *bare-push* destination alone is not a safe definition of "this
# project": `remote.pushDefault` or `branch.<b>.pushRemote` in the project
# checkout would silently redefine which trunk is protected and switch the guard
# off. Checking every remote the project knows about means ordinary local config
# cannot shrink the protected set.
anchor_owns_destination() {
  local anchor_dir="$1" destination="$2"
  local name url canon remotes seen=0

  [[ -n "$anchor_dir" && -n "$destination" ]] || return 2

  remotes=$(git -C "$anchor_dir" remote 2>/dev/null) || return 2

  local urls
  while IFS= read -r name; do
    [[ -n "$name" ]] || continue
    # Every fetch and push URL ([INV-152]): a project remote's second push URL
    # is as much "this project" as its first. An unreadable one leaves the
    # protected set unknown.
    urls=$(git -C "$anchor_dir" remote get-url --push --all "$name" 2>/dev/null) ||
      return 2
    urls+=$'\n'
    urls+=$(git -C "$anchor_dir" remote get-url --all "$name" 2>/dev/null) ||
      return 2
    while IFS= read -r url; do
      [[ -n "$url" ]] || continue
      canon=$(canonical_remote_url "$url") || continue
      seen=1
      [[ "$canon" != "$destination" ]] || return 0
    done <<<"$urls"
  done <<<"$remotes"

  # Zero readable remote URLs means the protected set is undetermined.
  (( seen == 1 )) || return 2
  return 1
}
