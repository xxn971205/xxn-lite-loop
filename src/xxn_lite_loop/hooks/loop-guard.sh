#!/bin/sh
# 5.10 Thin POSIX shell guard hook for xxn-lite-loop.
# Normal path delegates directly to `loop guard` (Python `guard_hook.py` handles
# stdin JSON and C8 scope priority). Fallback path (only when `loop` is missing
# or crashes) allows outside-Loop workspaces by `pwd -P` prefix and fails closed
# inside Loop home or when an explicit session root is present.

DECISION_JSON_ALLOW='{"decision":"allow"}'
DECISION_JSON_DENY='{"decision":"deny","reason":"LOOP GUARD FAIL-CLOSED: guard execution failed; check stderr"}'
CLI_ALLOW='{"allowed":true,"outside_loop_home":true,"reason":"loop unavailable outside loop home"}'
CLI_DENY='{"allowed":false,"reason":"LOOP GUARD FAIL-CLOSED: guard execution failed; check stderr"}'

REQ_PROTO="auto"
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
    if [ "$REQ_PROTO" != "auto" ]; then
        printf '%s' "$REQ_PROTO"
        return 0
    fi
    if [ "$HAS_JSON" -eq 1 ] || [ "$USE_STDIN" -eq 0 ]; then
        printf '%s' "cli"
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
    _fb_proto=$(resolve_fallback_proto)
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

# 2. Locate `loop` executable (XXN_LOOP_BIN > PATH > sibling repo .venv).
LOOP_BIN=""
if [ "${XXN_LOOP_BIN+x}" = "x" ]; then
    if [ -n "$XXN_LOOP_BIN" ] && [ -x "$XXN_LOOP_BIN" ] && [ ! -d "$XXN_LOOP_BIN" ]; then
        LOOP_BIN=$XXN_LOOP_BIN
    else
        fallback_decide "XXN_LOOP_BIN is not executable"
    fi
else
    LOOP_BIN=$(command -v loop 2>/dev/null || true)
    if [ -z "$LOOP_BIN" ] || [ ! -x "$LOOP_BIN" ] || [ -d "$LOOP_BIN" ]; then
        _script_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" 2>/dev/null && pwd -P)
        _venv_bin="${_script_dir}/../../../.venv/bin/loop"
        if [ -n "$_script_dir" ] && [ -x "$_venv_bin" ] && [ ! -d "$_venv_bin" ]; then
            LOOP_BIN=$_venv_bin
        else
            fallback_decide "loop CLI not found"
        fi
    fi
fi

# 3. Build pass-through args (insert `--` before bare command args so argparse never consumes flags).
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

if [ "$REQ_PROTO" = "decision-json" ]; then
    _out=$("$LOOP_BIN" "$@")
    _rc=$?
    if [ "$_rc" -eq 0 ]; then
        case "$_out" in
            '{"decision":"allow"}'|'{"decision":"deny","reason":"'*'"}')
                case "$_out" in
                    *"
"*) ;;
                    *)
                        printf '%s\n' "$_out"
                        exit 0
                        ;;
                esac
                ;;
        esac
    fi
    fallback_decide "loop guard failed (rc=$_rc)"
fi

"$LOOP_BIN" "$@"
_rc=$?
if [ "$_rc" -eq 0 ] || [ "$_rc" -eq 2 ]; then
    exit "$_rc"
fi
fallback_decide "loop guard exited unexpectedly (rc=$_rc)"
