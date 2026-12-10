#!/bin/sh
# 5.10 Thin POSIX shell guard hook for xxn-lite-loop.
# Normal path delegates directly to `loop guard` with outer process-tree timeout
# and buffered stdout/stderr. Fallback path (missing/crashed/timed-out `loop`)
# allows outside-Loop workspaces by `pwd -P` prefix and fails closed inside Loop
# home or when an explicit session root is present.

CR=$(printf '\r')
TAB=$(printf '\t')
LF='
'

DECISION_JSON_ALLOW='{"decision":"allow"}'
DECISION_JSON_DENY='{"decision":"deny","reason":"LOOP GUARD FAIL-CLOSED: guard execution failed; check stderr"}'
CLI_ALLOW='{"allowed":true,"outside_loop_home":true,"reason":"loop unavailable outside loop home"}'
CLI_DENY='{"allowed":false,"reason":"LOOP GUARD FAIL-CLOSED: guard execution failed; check stderr"}'

REQ_PROTO="auto"
HOOK_TIMEOUT_SECONDS="8"
TIMEOUT_INVALID=0
HAS_JSON=0
HAS_STDIN_JSON=0
HAS_SHELL=0
HAS_SESSION_ROOT=0
HAS_REQUIRE_SR=0
HAS_PRINT_PATHS=0
HAS_CMD_ARGS=0
NEED_DDASH=0

is_valid_protocol() {
    case "$1" in
        auto|cli|exit-code|decision-json) return 0 ;;
        *) return 1 ;;
    esac
}

is_valid_timeout_seconds() {
    _tv=$1
    [ -n "$_tv" ] || return 1
    case "$_tv" in
        *[!0-9.]*|*.*.*|.|.*|*.) return 1 ;;
        *[1-9]*) return 0 ;;
        *) return 1 ;;
    esac
}

emit_allow() {
    case "$1" in
        decision-json) printf '%s\n' "$DECISION_JSON_ALLOW" ;;
        cli) printf '%s\n' "$CLI_ALLOW" ;;
        exit-code) ;;
    esac
    exit 0
}

emit_fail_closed() {
    _fc_proto=$1
    _fc_msg=$2
    printf 'LOOP GUARD FAIL-CLOSED: %s\n' "$_fc_msg" >&2
    case "$_fc_proto" in
        decision-json)
            printf '%s\n' "$DECISION_JSON_DENY"
            exit 0
            ;;
        cli)
            printf '%s\n' "$CLI_DENY"
            exit 2
            ;;
        *)
            exit 2
            ;;
    esac
}

# 1. Inspect leading guard options (preserving original "$@" untouched).
_proto_err=""
_skip_next=0
_after_ddash=0
_opt_count=0
for _arg in "$@"; do
    if [ "$_after_ddash" -eq 1 ]; then
        HAS_CMD_ARGS=1
        break
    fi
    if [ "$_skip_next" -eq 1 ]; then
        _skip_next=0
        _opt_count=$((_opt_count + 1))
        continue
    fi
    if [ "$_skip_next" -eq 2 ]; then
        REQ_PROTO=$_arg
        _skip_next=0
        _opt_count=$((_opt_count + 1))
        continue
    fi
    case "$_arg" in
        --) _after_ddash=1 ;;
        --protocol) _skip_next=2; _opt_count=$((_opt_count + 1)) ;;
        --protocol=*) REQ_PROTO=${_arg#--protocol=}; _opt_count=$((_opt_count + 1)) ;;
        --shell) HAS_SHELL=1; _skip_next=1; _opt_count=$((_opt_count + 1)) ;;
        --shell=*) HAS_SHELL=1; _opt_count=$((_opt_count + 1)) ;;
        --session-root) HAS_SESSION_ROOT=1; _skip_next=1; _opt_count=$((_opt_count + 1)) ;;
        --session-root=*) HAS_SESSION_ROOT=1; _opt_count=$((_opt_count + 1)) ;;
        --require-session-root) HAS_REQUIRE_SR=1; _opt_count=$((_opt_count + 1)) ;;
        --config|--store) _skip_next=1; _opt_count=$((_opt_count + 1)) ;;
        --config=*|--store=*) _opt_count=$((_opt_count + 1)) ;;
        --json) HAS_JSON=1; _opt_count=$((_opt_count + 1)) ;;
        --stdin-json) HAS_STDIN_JSON=1; _opt_count=$((_opt_count + 1)) ;;
        --print-hook-paths) HAS_PRINT_PATHS=1; _opt_count=$((_opt_count + 1)) ;;
        *)
            HAS_CMD_ARGS=1
            NEED_DDASH=1
            break
            ;;
    esac
done
if [ "$_skip_next" -eq 2 ]; then
    _proto_err="missing value for --protocol"
fi
if [ "$REQ_PROTO" = "auto" ] && [ "${XXN_LOOP_GUARD_PROTOCOL+x}" = "x" ]; then
    REQ_PROTO=$XXN_LOOP_GUARD_PROTOCOL
fi
if [ -n "$_proto_err" ] || ! is_valid_protocol "$REQ_PROTO"; then
    emit_fail_closed "exit-code" "${_proto_err:-invalid guard protocol: $REQ_PROTO}"
fi

if [ "${XXN_LOOP_GUARD_TIMEOUT_SECONDS+x}" = "x" ]; then
    if is_valid_timeout_seconds "$XXN_LOOP_GUARD_TIMEOUT_SECONDS"; then
        HOOK_TIMEOUT_SECONDS=$XXN_LOOP_GUARD_TIMEOUT_SECONDS
    else
        TIMEOUT_INVALID=1
    fi
fi

USE_STDIN=0
USE_ENV_CMD=0
if [ "$HAS_PRINT_PATHS" -eq 0 ] && [ "$HAS_CMD_ARGS" -eq 0 ] && [ "$_after_ddash" -eq 0 ]; then
    if [ "$HAS_STDIN_JSON" -eq 1 ]; then
        USE_STDIN=1
    elif [ -n "${XXN_LOOP_GUARD_COMMAND:-}" ]; then
        USE_ENV_CMD=1
    else
        USE_STDIN=1
    fi
fi

resolve_fallback_proto() {
    _rfp_no_stdin=${1:-0}
    if [ "$REQ_PROTO" != "auto" ]; then
        printf '%s' "$REQ_PROTO"
        return 0
    fi
    if [ "$HAS_JSON" -eq 1 ] || [ "$USE_STDIN" -eq 0 ]; then
        printf '%s' "cli"
        return 0
    fi
    if [ "$_rfp_no_stdin" -eq 1 ]; then
        printf '%s' "exit-code"
        return 0
    fi
    _raw_in=""
    if [ ! -t 0 ]; then
        _raw_in=$(cat 2>/dev/null || true)
    fi
    case "$_raw_in" in
        *'"toolCall"'*|*'"hookEventName"'*|*'"conversationId"'*|*'"workspacePaths"'*|*'"CommandLine"'*)
            printf '%s' "decision-json"
            ;;
        *)
            printf '%s' "exit-code"
            ;;
    esac
}

fallback_decide() {
    _fb_reason=$1
    _fb_no_stdin=${2:-0}
    _fb_proto=$(resolve_fallback_proto "$_fb_no_stdin")
    if [ "$HAS_SESSION_ROOT" -eq 1 ] || [ "$HAS_REQUIRE_SR" -eq 1 ] || [ "${XXN_LOOP_SESSION_ROOT+x}" = "x" ]; then
        emit_fail_closed "$_fb_proto" "$_fb_reason (explicit session root)"
    fi
    _raw_home=${XXN_LOOP_HOME:-}
    if [ -z "$_raw_home" ]; then
        if [ -z "${HOME:-}" ]; then
            emit_fail_closed "$_fb_proto" "$_fb_reason (HOME unset)"
        fi
        _raw_home="${HOME%/}/.xxn-loop"
    fi
    case "$_raw_home" in
        "~") _raw_home=${HOME:-} ;;
        "~/"*) _raw_home="${HOME%/}/${_raw_home#"~/"}" ;;
    esac
    if [ -z "$_raw_home" ]; then
        emit_fail_closed "$_fb_proto" "$_fb_reason (empty loop home)"
    fi
    if [ -L "$_raw_home" ] && [ ! -d "$_raw_home" ]; then
        emit_fail_closed "$_fb_proto" "$_fb_reason (dangling XXN_LOOP_HOME)"
    fi
    if [ ! -e "$_raw_home" ]; then
        emit_allow "$_fb_proto"
    fi
    _real_home=$(cd -P "$_raw_home" 2>/dev/null && pwd -P) || emit_fail_closed "$_fb_proto" "$_fb_reason (cannot resolve XXN_LOOP_HOME)"
    _real_pwd=$(pwd -P 2>/dev/null) || emit_fail_closed "$_fb_proto" "$_fb_reason (cannot resolve pwd)"
    [ "$_real_home" != "/" ] && _real_home=${_real_home%/}
    [ "$_real_pwd" != "/" ] && _real_pwd=${_real_pwd%/}
    case "$_real_pwd" in
        "$_real_home"|"$_real_home"/*)
            emit_fail_closed "$_fb_proto" "$_fb_reason (inside Loop home)"
            ;;
        *)
            emit_allow "$_fb_proto"
            ;;
    esac
}

if [ "$TIMEOUT_INVALID" -eq 1 ]; then
    fallback_decide "invalid XXN_LOOP_GUARD_TIMEOUT_SECONDS" 0
fi

# 2. Locate `loop` executable (XXN_LOOP_BIN > PATH > sibling repo .venv).
LOOP_BIN=""
if [ "${XXN_LOOP_BIN+x}" = "x" ]; then
    if [ -n "$XXN_LOOP_BIN" ] && [ -x "$XXN_LOOP_BIN" ] && [ ! -d "$XXN_LOOP_BIN" ]; then
        LOOP_BIN=$XXN_LOOP_BIN
    else
        fallback_decide "XXN_LOOP_BIN is not executable" 0
    fi
else
    LOOP_BIN=$(command -v loop 2>/dev/null || true)
    if [ -z "$LOOP_BIN" ] || [ ! -x "$LOOP_BIN" ] || [ -d "$LOOP_BIN" ]; then
        _script_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" 2>/dev/null && pwd -P)
        _venv_bin="${_script_dir}/../../../.venv/bin/loop"
        if [ -n "$_script_dir" ] && [ -x "$_venv_bin" ] && [ ! -d "$_venv_bin" ]; then
            LOOP_BIN=$_venv_bin
        else
            fallback_decide "loop CLI not found" 0
        fi
    fi
fi

# 3. System utilities & process-tree helpers (only resolved when running `loop`).
find_sys_bin() {
    if [ -x "/bin/$1" ]; then printf '%s' "/bin/$1"; return 0; fi
    if [ -x "/usr/bin/$1" ]; then printf '%s' "/usr/bin/$1"; return 0; fi
    command -v "$1" 2>/dev/null || true
}

_CAT_BIN=$(find_sys_bin cat)
_RM_BIN=$(find_sys_bin rm)
_MKTEMP_BIN=$(find_sys_bin mktemp)
_SLEEP_BIN=$(find_sys_bin sleep)
_PGREP_BIN=$(find_sys_bin pgrep)
_PS_BIN=$(find_sys_bin ps)
_TR_BIN=$(find_sys_bin tr)
_WC_BIN=$(find_sys_bin wc)

collect_tree_pids() {
    _kt_root=$1
    TREE_PIDS=""
    [ -n "$_kt_root" ] || return 0
    _kt_order="$_kt_root"
    if [ -n "$_PGREP_BIN" ]; then
        _kt_queue="$_kt_root"
        while [ -n "$_kt_queue" ]; do
            case "$_kt_queue" in
                *" "*) _kt_cur=${_kt_queue%%" "*}; _kt_queue=${_kt_queue#*" "} ;;
                *) _kt_cur=$_kt_queue; _kt_queue="" ;;
            esac
            [ -n "$_kt_cur" ] || continue
            _kt_kids=$("$_PGREP_BIN" -P "$_kt_cur" 2>/dev/null || true)
            while [ -n "$_kt_kids" ]; do
                case "$_kt_kids" in
                    *"$LF"*) _kt_c=${_kt_kids%%"$LF"*}; _kt_kids=${_kt_kids#*"$LF"} ;;
                    *) _kt_c=$_kt_kids; _kt_kids="" ;;
                esac
                [ -n "$_kt_c" ] || continue
                case " $_kt_order " in
                    *" $_kt_c "*) ;;
                    *)
                        _kt_order="$_kt_c $_kt_order"
                        _kt_queue="${_kt_queue:+$_kt_queue }$_kt_c"
                        ;;
                esac
            done
        done
    elif [ -n "$_PS_BIN" ]; then
        _kt_table=$("$_PS_BIN" -eo pid=,ppid= 2>/dev/null || true)
        _kt_queue=" $_kt_root "
        while [ -n "$_kt_queue" ]; do
            _kt_next=""
            while read -r _kt_p _kt_pp; do
                [ -n "$_kt_p" ] && [ -n "$_kt_pp" ] || continue
                case "$_kt_queue" in
                    *" $_kt_pp "*)
                        case " $_kt_order " in
                            *" $_kt_p "*) ;;
                            *) _kt_order="$_kt_p $_kt_order"; _kt_next="$_kt_next $_kt_p " ;;
                        esac
                        ;;
                esac
            done <<EOF_KT
$_kt_table
EOF_KT
            _kt_queue=$_kt_next
        done
    fi
    TREE_PIDS=$_kt_order
}

kill_pid_list() {
    _kl_rem=$1
    _kl_sig=$2
    while [ -n "$_kl_rem" ]; do
        case "$_kl_rem" in
            *" "*) _kl_p=${_kl_rem%%" "*}; _kl_rem=${_kl_rem#*" "} ;;
            *) _kl_p=$_kl_rem; _kl_rem="" ;;
        esac
        [ -n "$_kl_p" ] && kill "-$_kl_sig" "$_kl_p" 2>/dev/null || true
    done
}

kill_tree() {
    collect_tree_pids "$1"
    kill_pid_list "$TREE_PIDS" "$2"
}

is_valid_json_string_body() {
    _js_rest=$1
    if [ -n "$_TR_BIN" ]; then
        _js_clean=$(printf '%s' "$_js_rest" | LC_ALL=C "$_TR_BIN" -d '\001-\037' 2>/dev/null) || return 1
        [ "$_js_clean" = "$_js_rest" ] || return 1
    else
        case "$_js_rest" in
            *"${TAB}"*|*"${CR}"*) return 1 ;;
        esac
    fi
    while :; do
        case "$_js_rest" in
            *'\'*)
                _js_pre=${_js_rest%%'\'*}
                case "$_js_pre" in *'"'*) return 1 ;; esac
                _js_after=${_js_rest#*'\'}
                [ -n "$_js_after" ] || return 1
                case "$_js_after" in
                    '"'*|'\'*|'/'*|b*|f*|n*|r*|t*) _js_rest=${_js_after#?} ;;
                    u[0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F]*) _js_rest=${_js_after#?????} ;;
                    *) return 1 ;;
                esac
                ;;
            *)
                case "$_js_rest" in *'"'*) return 1 ;; esac
                return 0
                ;;
        esac
    done
}

is_valid_decision_json_file() {
    _dj_file=$1
    [ -f "$_dj_file" ] && [ -r "$_dj_file" ] || return 1
    if [ -n "$_TR_BIN" ] && [ -n "$_WC_BIN" ]; then
        _dj_nuls=$(LC_ALL=C "$_TR_BIN" -cd '\000' < "$_dj_file" 2>/dev/null | "$_WC_BIN" -c 2>/dev/null || echo 1)
        case "$_dj_nuls" in *[!0\ ]*) return 1 ;; esac
    fi
    _dj_count=0
    _dj_line=""
    while IFS= read -r _dj_cur || [ -n "$_dj_cur" ]; do
        _dj_count=$((_dj_count + 1))
        [ "$_dj_count" -le 1 ] || return 1
        _dj_line=${_dj_cur%"$CR"}
    done < "$_dj_file"
    [ "$_dj_count" -eq 1 ] || return 1
    case "$_dj_line" in
        '{"decision":"allow"}'|'{"decision": "allow"}') return 0 ;;
        '{"decision":"deny","reason":"'*'"}')
            _dj_body=${_dj_line#'{"decision":"deny","reason":"'}
            _dj_body=${_dj_body%'"}'}
            is_valid_json_string_body "$_dj_body"
            return $?
            ;;
        '{"decision": "deny", "reason": "'*'"}')
            _dj_body=${_dj_line#'{"decision": "deny", "reason": "'}
            _dj_body=${_dj_body%'"}'}
            is_valid_json_string_body "$_dj_body"
            return $?
            ;;
        *) return 1 ;;
    esac
}

# 4. Build pass-through args (insert `--` before bare command args so argparse never consumes flags).
if [ "$NEED_DDASH" -eq 1 ]; then
    _total=$#
    _idx=0
    while [ "$_idx" -lt "$_total" ]; do
        _cur=$1
        shift
        if [ "$_idx" -eq "$_opt_count" ]; then
            set -- "$@" -- "$_cur"
        else
            set -- "$@" "$_cur"
        fi
        _idx=$((_idx + 1))
    done
fi
if [ "$HAS_PRINT_PATHS" -eq 0 ] && [ "$HAS_SHELL" -eq 0 ]; then
    set -- --shell posix "$@"
fi
if [ "$USE_STDIN" -eq 1 ] && [ "$HAS_STDIN_JSON" -eq 0 ]; then
    set -- --stdin-json "$@"
elif [ "$USE_ENV_CMD" -eq 1 ]; then
    set -- "$@" -- "$XXN_LOOP_GUARD_COMMAND"
fi
set -- guard "$@"

# 5. Supervised execution with buffered stdout/stderr and outer process-tree timeout.
_tmp_out=""
_tmp_err=""
_tmp_to=""
_child_pid=""
_wd_pid=""

_cleanup_run_tmp() {
    if [ -n "$_wd_pid" ]; then
        kill_tree "$_wd_pid" TERM
        wait "$_wd_pid" 2>/dev/null || true
    fi
    if [ -n "$_child_pid" ]; then
        collect_tree_pids "$_child_pid"
        kill_pid_list "$TREE_PIDS" TERM
        kill_pid_list "$TREE_PIDS" KILL
    fi
    [ -n "$_tmp_out" ] && [ -n "$_RM_BIN" ] && "$_RM_BIN" -f "$_tmp_out" 2>/dev/null || true
    [ -n "$_tmp_err" ] && [ -n "$_RM_BIN" ] && "$_RM_BIN" -f "$_tmp_err" 2>/dev/null || true
    [ -n "$_tmp_to" ] && [ -n "$_RM_BIN" ] && "$_RM_BIN" -f "$_tmp_to" 2>/dev/null || true
    _wd_pid=""
    _child_pid=""
    _tmp_out=""
    _tmp_err=""
    _tmp_to=""
}
trap '_cleanup_run_tmp' EXIT
trap '_cleanup_run_tmp; trap - HUP; kill -HUP $$' HUP
trap '_cleanup_run_tmp; trap - INT; kill -INT $$' INT
trap '_cleanup_run_tmp; trap - TERM; kill -TERM $$' TERM

if [ -n "$_MKTEMP_BIN" ]; then
    _tmp_out=$("$_MKTEMP_BIN" "${TMPDIR:-/tmp}/xxn-loop-guard-out.XXXXXX" 2>/dev/null || true)
    _tmp_err=$("$_MKTEMP_BIN" "${TMPDIR:-/tmp}/xxn-loop-guard-err.XXXXXX" 2>/dev/null || true)
    _tmp_to=$("$_MKTEMP_BIN" "${TMPDIR:-/tmp}/xxn-loop-guard-to.XXXXXX" 2>/dev/null || true)
fi
if [ -z "$_tmp_out" ] || [ -z "$_tmp_err" ] || [ -z "$_tmp_to" ]; then
    _cleanup_run_tmp
    fallback_decide "cannot allocate temp buffers for loop guard" 0
fi
[ -n "$_RM_BIN" ] && "$_RM_BIN" -f "$_tmp_to" 2>/dev/null || true

if [ "$USE_STDIN" -eq 1 ]; then
    exec 3<&0
    XXN_LOOP_GUARD_HARD_DEADLINE=1 "$LOOP_BIN" "$@" <&3 >"$_tmp_out" 2>"$_tmp_err" &
    _child_pid=$!
    exec 3<&-
else
    XXN_LOOP_GUARD_HARD_DEADLINE=1 "$LOOP_BIN" "$@" </dev/null >"$_tmp_out" 2>"$_tmp_err" &
    _child_pid=$!
fi

if [ -n "$_SLEEP_BIN" ]; then
    (
        _slp_pid=""
        trap '[ -n "$_slp_pid" ] && kill -TERM "$_slp_pid" 2>/dev/null || true; exit 0' TERM INT HUP
        "$_SLEEP_BIN" "$HOOK_TIMEOUT_SECONDS" </dev/null >/dev/null 2>&1 &
        _slp_pid=$!
        wait "$_slp_pid" 2>/dev/null || exit 0
        collect_tree_pids "$_child_pid"
        _wd_snap=$TREE_PIDS
        printf '%s\n' "$_wd_snap" >"$_tmp_to" 2>/dev/null || true
        kill_pid_list "$_wd_snap" TERM
        "$_SLEEP_BIN" 0.2 2>/dev/null || "$_SLEEP_BIN" 1 2>/dev/null || true
        kill_pid_list "$_wd_snap" KILL
        kill_tree "$_child_pid" KILL
    ) </dev/null >/dev/null 2>&1 &
    _wd_pid=$!
fi

_rc=0
wait "$_child_pid" || _rc=$?
_child_pid=""
if [ -n "$_wd_pid" ]; then
    kill_tree "$_wd_pid" TERM
    wait "$_wd_pid" 2>/dev/null || true
    _wd_pid=""
fi

if [ -f "$_tmp_to" ]; then
    _to_snap=""
    IFS= read -r _to_snap <"$_tmp_to" 2>/dev/null || true
    [ -n "$_to_snap" ] && kill_pid_list "$_to_snap" KILL
    _cleanup_run_tmp
    fallback_decide "loop guard timed out (${HOOK_TIMEOUT_SECONDS}s)" 1
fi

if [ "$REQ_PROTO" = "decision-json" ]; then
    if [ "$_rc" -eq 0 ] && is_valid_decision_json_file "$_tmp_out"; then
        [ -n "$_CAT_BIN" ] && "$_CAT_BIN" "$_tmp_out"
        [ -n "$_CAT_BIN" ] && [ -s "$_tmp_err" ] && "$_CAT_BIN" "$_tmp_err" >&2
        _cleanup_run_tmp
        exit 0
    fi
    _cleanup_run_tmp
    fallback_decide "loop guard failed (rc=$_rc)" 1
fi

if [ "$REQ_PROTO" = "exit-code" ]; then
    if [ "$_rc" -eq 0 ]; then
        _cleanup_run_tmp
        exit 0
    fi
    if [ "$_rc" -eq 2 ]; then
        [ -n "$_CAT_BIN" ] && [ -s "$_tmp_err" ] && "$_CAT_BIN" "$_tmp_err" >&2
        _cleanup_run_tmp
        exit 2
    fi
    _cleanup_run_tmp
    fallback_decide "loop guard exited unexpectedly (rc=$_rc)" 1
fi

if [ "$_rc" -eq 0 ] || [ "$_rc" -eq 2 ]; then
    [ -n "$_CAT_BIN" ] && [ -s "$_tmp_out" ] && "$_CAT_BIN" "$_tmp_out"
    [ -n "$_CAT_BIN" ] && [ -s "$_tmp_err" ] && "$_CAT_BIN" "$_tmp_err" >&2
    _cleanup_run_tmp
    exit "$_rc"
fi
_cleanup_run_tmp
fallback_decide "loop guard exited unexpectedly (rc=$_rc)" 1
