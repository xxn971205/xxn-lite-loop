#!/bin/sh
# 5.10 Thin POSIX shell guard hook for xxn-lite-loop.
# Pure POSIX /bin/sh (compatible with macOS /bin/sh, dash, ash, bash, zsh).
# Delegates command inspection to `loop guard` and fails closed inside Loop
# sessions (or whenever Loop scope cannot be disproven) if `loop` is missing.

CR=$(printf '\r')
TAB=$(printf '\t')
LF='
'

fail_closed() {
    printf 'LOOP GUARD FAIL-CLOSED: %s\n' "$1" >&2
    exit 1
}

has_outer_ws() {
    _w_raw=$1
    case "$_w_raw" in
        ""|" "*|*" "|"${TAB}"*|*"${TAB}"|"${CR}"*|*"${CR}"|"${LF}"*|*"${LF}")
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

IS_DARWIN="0"
_os_name=""
if [ -x /usr/bin/uname ]; then
    _os_name=$(/usr/bin/uname -s 2>/dev/null || true)
elif [ -x /bin/uname ]; then
    _os_name=$(/bin/uname -s 2>/dev/null || true)
else
    _os_name=$(uname -s 2>/dev/null || true)
fi
if [ "$_os_name" = "Darwin" ]; then
    IS_DARWIN="1"
fi

norm_cmp_path() {
    if [ "$IS_DARWIN" = "1" ]; then
        if [ -x /usr/bin/tr ]; then
            printf '%s' "$1" | LC_ALL=C /usr/bin/tr 'ABCDEFGHIJKLMNOPQRSTUVWXYZ' 'abcdefghijklmnopqrstuvwxyz'
        elif [ -x /bin/tr ]; then
            printf '%s' "$1" | LC_ALL=C /bin/tr 'ABCDEFGHIJKLMNOPQRSTUVWXYZ' 'abcdefghijklmnopqrstuvwxyz'
        else
            printf '%s' "$1" | LC_ALL=C tr 'ABCDEFGHIJKLMNOPQRSTUVWXYZ' 'abcdefghijklmnopqrstuvwxyz' 2>/dev/null || printf '%s' "$1"
        fi
    else
        printf '%s' "$1"
    fi
}

fold_posix_abs() {
    _f_in=$1
    case "$_f_in" in
        /*) ;;
        *) return 1 ;;
    esac
    _f_rest=${_f_in#/}
    _f_out=""
    while [ -n "$_f_rest" ]; do
        case "$_f_rest" in
            */*)
                _f_seg=${_f_rest%%/*}
                _f_rest=${_f_rest#*/}
                ;;
            *)
                _f_seg=$_f_rest
                _f_rest=""
                ;;
        esac
        case "$_f_seg" in
            ""|".")
                continue
                ;;
            "..")
                if [ -n "$_f_out" ]; then
                    _f_out=${_f_out%/*}
                fi
                ;;
            *)
                _f_out="${_f_out}/${_f_seg}"
                ;;
        esac
    done
    if [ -z "$_f_out" ]; then
        CANON_OUT="/"
    else
        CANON_OUT="$_f_out"
    fi
    return 0
}

canon_posix_once() {
    _c_raw=$1
    case "$_c_raw" in
        /*) ;;
        *) return 1 ;;
    esac
    case "$_c_raw" in
        "//./"*|"//?/"*|"//."|"//?") return 1 ;;
    esac

    _c_cur=$_c_raw
    while [ "$_c_cur" != "/" ]; do
        case "$_c_cur" in
            */) _c_cur=${_c_cur%/} ;;
            *) break ;;
        esac
    done

    _c_tail=""
    _c_base=""
    while :; do
        if [ -d "$_c_cur" ]; then
            _c_base=$(cd -P -- "$_c_cur" 2>/dev/null && pwd -P) || return 1
            [ -n "$_c_base" ] || return 1
            break
        elif [ -L "$_c_cur" ]; then
            return 1
        fi
        if [ "$_c_cur" = "/" ] || [ -z "$_c_cur" ]; then
            _c_base="/"
            break
        fi
        _c_seg=${_c_cur##*/}
        _c_parent=${_c_cur%/*}
        [ -n "$_c_parent" ] || _c_parent="/"
        if [ -n "$_c_tail" ]; then
            _c_tail="${_c_seg}/${_c_tail}"
        else
            _c_tail="${_c_seg}"
        fi
        _c_cur=$_c_parent
    done

    if [ -n "$_c_tail" ]; then
        if [ "$_c_base" = "/" ]; then
            fold_posix_abs "/${_c_tail}" || return 1
        else
            fold_posix_abs "${_c_base}/${_c_tail}" || return 1
        fi
    else
        fold_posix_abs "$_c_base" || return 1
    fi
    return 0
}

canon_posix_path() {
    _cp_raw=$1
    canon_posix_once "$_cp_raw" || return 1
    _cp_first=$CANON_OUT
    if [ "$_cp_first" != "$_cp_raw" ]; then
        canon_posix_once "$_cp_first" || return 1
    fi
    return 0
}

is_same_or_within() {
    _sw_target=$(norm_cmp_path "$1")
    _sw_root=$(norm_cmp_path "$2")
    if [ "$_sw_target" = "$_sw_root" ]; then
        return 0
    fi
    case "$_sw_target" in
        "${_sw_root}/"*) return 0 ;;
        *) return 1 ;;
    esac
}

trim_ws() {
    _tw=$1
    _tw=${_tw%"$CR"}
    while :; do
        case "$_tw" in
            " "*) _tw=${_tw#" "} ;;
            "${TAB}"*) _tw=${_tw#"$TAB"} ;;
            *) break ;;
        esac
    done
    while :; do
        case "$_tw" in
            *" ") _tw=${_tw%" "} ;;
            *"${TAB}") _tw=${_tw%"$TAB"} ;;
            *) break ;;
        esac
    done
    TRIM_OUT=$_tw
}

pyproject_is_xxn_lite_loop() {
    _py_dir=$1
    [ -n "$_py_dir" ] || return 1
    _py_file="${_py_dir}/pyproject.toml"
    [ -f "$_py_file" ] && [ -r "$_py_file" ] || return 1
    [ -f "${_py_dir}/src/xxn_lite_loop/cli.py" ] || return 1

    _py_dq='"'
    _py_sq="'"
    _py_tq='"""'
    _py_ts="'''"
    _py_bs='\'
    _py_in_project="0"
    _py_ml=""

    while IFS= read -r _py_raw || [ -n "$_py_raw" ]; do
        _py_raw=${_py_raw%"$CR"}
        _py_started_ml=$_py_ml
        _py_code=""
        _py_rest=$_py_raw

        while [ -n "$_py_rest" ]; do
            if [ "$_py_ml" = "$_py_tq" ]; then
                case "$_py_rest" in
                    *"$_py_tq"*)
                        _py_pre=${_py_rest%%"$_py_tq"*}
                        _py_after=${_py_rest#*"$_py_tq"}
                        _py_bs_odd="0"
                        _py_tmp=$_py_pre
                        while :; do
                            case "$_py_tmp" in
                                *"$_py_bs")
                                    if [ "$_py_bs_odd" = "0" ]; then
                                        _py_bs_odd="1"
                                    else
                                        _py_bs_odd="0"
                                    fi
                                    _py_tmp=${_py_tmp%"$_py_bs"}
                                    ;;
                                *)
                                    break
                                    ;;
                            esac
                        done
                        if [ "$_py_bs_odd" = "1" ]; then
                            _py_rest="${_py_dq}${_py_dq}${_py_after}"
                        else
                            while :; do
                                case "$_py_after" in
                                    "$_py_dq"*) _py_after=${_py_after#"$_py_dq"} ;;
                                    *) break ;;
                                esac
                            done
                            _py_ml=""
                            _py_rest=$_py_after
                        fi
                        ;;
                    *)
                        _py_rest=""
                        ;;
                esac
            elif [ "$_py_ml" = "$_py_ts" ]; then
                case "$_py_rest" in
                    *"$_py_ts"*)
                        _py_after=${_py_rest#*"$_py_ts"}
                        while :; do
                            case "$_py_after" in
                                "$_py_sq"*) _py_after=${_py_after#"$_py_sq"} ;;
                                *) break ;;
                            esac
                        done
                        _py_ml=""
                        _py_rest=$_py_after
                        ;;
                    *)
                        _py_rest=""
                        ;;
                esac
            else
                case "$_py_rest" in
                    *"#"*|*"$_py_tq"*|*"$_py_ts"*)
                        _py_p1=${_py_rest%%"#"*}
                        _py_p2=${_py_rest%%"$_py_dq"*}
                        _py_p3=${_py_rest%%"$_py_sq"*}
                        _py_l1=${#_py_p1}
                        _py_l2=${#_py_p2}
                        _py_l3=${#_py_p3}
                        _py_lr=${#_py_rest}

                        if [ "$_py_l1" -lt "$_py_lr" ] && [ "$_py_l1" -le "$_py_l2" ] && [ "$_py_l1" -le "$_py_l3" ]; then
                            _py_code="${_py_code}${_py_p1}"
                            _py_rest=""
                        elif [ "$_py_l2" -lt "$_py_lr" ] && [ "$_py_l2" -le "$_py_l3" ]; then
                            _py_code="${_py_code}${_py_p2}"
                            _py_rest=${_py_rest#"$_py_p2"}
                            case "$_py_rest" in
                                "$_py_tq"*)
                                    _py_ml=$_py_tq
                                    _py_code="${_py_code}${_py_tq}"
                                    _py_rest=${_py_rest#"$_py_tq"}
                                    ;;
                                *)
                                    _py_code="${_py_code}${_py_dq}"
                                    _py_rest=${_py_rest#"$_py_dq"}
                                    while [ -n "$_py_rest" ]; do
                                        case "$_py_rest" in
                                            *"$_py_dq"*)
                                                _py_pre=${_py_rest%%"$_py_dq"*}
                                                _py_after=${_py_rest#*"$_py_dq"}
                                                _py_bs_odd="0"
                                                _py_tmp=$_py_pre
                                                while :; do
                                                    case "$_py_tmp" in
                                                        *"$_py_bs")
                                                            if [ "$_py_bs_odd" = "0" ]; then
                                                                _py_bs_odd="1"
                                                            else
                                                                _py_bs_odd="0"
                                                            fi
                                                            _py_tmp=${_py_tmp%"$_py_bs"}
                                                            ;;
                                                        *)
                                                            break
                                                            ;;
                                                    esac
                                                done
                                                _py_code="${_py_code}${_py_pre}${_py_dq}"
                                                _py_rest=$_py_after
                                                if [ "$_py_bs_odd" = "0" ]; then
                                                    break
                                                fi
                                                ;;
                                            *)
                                                _py_code="${_py_code}${_py_rest}"
                                                _py_rest=""
                                                ;;
                                        esac
                                    done
                                    ;;
                            esac
                        elif [ "$_py_l3" -lt "$_py_lr" ]; then
                            _py_code="${_py_code}${_py_p3}"
                            _py_rest=${_py_rest#"$_py_p3"}
                            case "$_py_rest" in
                                "$_py_ts"*)
                                    _py_ml=$_py_ts
                                    _py_code="${_py_code}${_py_ts}"
                                    _py_rest=${_py_rest#"$_py_ts"}
                                    ;;
                                *)
                                    _py_code="${_py_code}${_py_sq}"
                                    _py_rest=${_py_rest#"$_py_sq"}
                                    case "$_py_rest" in
                                        *"$_py_sq"*)
                                            _py_pre=${_py_rest%%"$_py_sq"*}
                                            _py_code="${_py_code}${_py_pre}${_py_sq}"
                                            _py_rest=${_py_rest#*"$_py_sq"}
                                            ;;
                                        *)
                                            _py_code="${_py_code}${_py_rest}"
                                            _py_rest=""
                                            ;;
                                    esac
                                    ;;
                            esac
                        else
                            _py_code="${_py_code}${_py_rest}"
                            _py_rest=""
                        fi
                        ;;
                    *)
                        _py_code="${_py_code}${_py_rest}"
                        _py_rest=""
                        ;;
                esac
            fi
        done

        [ -z "$_py_started_ml" ] || continue
        trim_ws "$_py_code"
        _py_line=$TRIM_OUT
        [ -n "$_py_line" ] || continue
        case "$_py_line" in
            "["*"]")
                _py_sec=${_py_line#"["}
                _py_sec=${_py_sec%"]"}
                trim_ws "$_py_sec"
                if [ "$TRIM_OUT" = "project" ]; then
                    _py_in_project="1"
                else
                    _py_in_project="0"
                fi
                continue
                ;;
        esac
        if [ "$_py_in_project" = "1" ]; then
            _py_key=""
            _py_val=""
            case "$_py_line" in
                name=*)
                    _py_key="name"
                    _py_val=${_py_line#name=}
                    ;;
                name" "*|name"${TAB}"*)
                    _py_after=${_py_line#name}
                    trim_ws "$_py_after"
                    case "$TRIM_OUT" in
                        "="*)
                            _py_key="name"
                            _py_val=${TRIM_OUT#"="}
                            ;;
                    esac
                    ;;
            esac
            if [ "$_py_key" = "name" ]; then
                trim_ws "$_py_val"
                if [ "$TRIM_OUT" = '"xxn-lite-loop"' ] || [ "$TRIM_OUT" = "'xxn-lite-loop'" ]; then
                    return 0
                fi
            fi
        fi
    done < "$_py_file"
    return 1
}

resolve_loop_home() {
    if [ "${XXN_LOOP_HOME+x}" = "x" ]; then
        _lh_raw=$XXN_LOOP_HOME
        if has_outer_ws "$_lh_raw"; then
            return 1
        fi
        case "$_lh_raw" in
            "~")
                if [ "${HOME+x}" != "x" ] || has_outer_ws "$HOME"; then
                    return 1
                fi
                case "$HOME" in
                    /*) _lh_raw=$HOME ;;
                    *) return 1 ;;
                esac
                ;;
            "~/"*)
                if [ "${HOME+x}" != "x" ] || has_outer_ws "$HOME"; then
                    return 1
                fi
                case "$HOME" in
                    /*)
                        _lh_rest=${_lh_raw#"~/"}
                        _lh_raw="${HOME%/}/${_lh_rest}"
                        ;;
                    *) return 1 ;;
                esac
                ;;
            /*)
                ;;
            *)
                return 1
                ;;
        esac
    else
        if [ "${HOME+x}" != "x" ] || has_outer_ws "$HOME"; then
            return 1
        fi
        case "$HOME" in
            /*) _lh_raw="${HOME%/}/.xxn-loop" ;;
            *) return 1 ;;
        esac
    fi

    canon_posix_path "$_lh_raw" || return 1
    if [ "$CANON_OUT" = "/" ]; then
        return 1
    fi
    CANON_LOOP_HOME=$CANON_OUT
    return 0
}

# 1. Parse leading hook options only; stop at `--` or first non-hook token.
HOOK_SHELL="posix"
HAS_SESSION_ROOT="0"
HOOK_SESSION_ROOT=""
REQUIRE_SESSION_ROOT="0"

while [ "$#" -gt 0 ]; do
    case "$1" in
        --)
            shift
            break
            ;;
        --require-session-root)
            REQUIRE_SESSION_ROOT="1"
            shift
            ;;
        --session-root)
            if [ "$#" -lt 2 ]; then
                fail_closed "参数 --session-root 缺少目录值"
            fi
            if has_outer_ws "$2"; then
                fail_closed "参数 --session-root 不能为空或含首尾空白"
            fi
            if [ "$HAS_SESSION_ROOT" = "1" ] && [ "$HOOK_SESSION_ROOT" != "$2" ]; then
                fail_closed "重复传入了不一致的 --session-root 参数"
            fi
            HAS_SESSION_ROOT="1"
            HOOK_SESSION_ROOT=$2
            shift 2
            ;;
        --session-root=*)
            _opt_val=${1#--session-root=}
            if has_outer_ws "$_opt_val"; then
                fail_closed "参数 --session-root 不能为空或含首尾空白"
            fi
            if [ "$HAS_SESSION_ROOT" = "1" ] && [ "$HOOK_SESSION_ROOT" != "$_opt_val" ]; then
                fail_closed "重复传入了不一致的 --session-root 参数"
            fi
            HAS_SESSION_ROOT="1"
            HOOK_SESSION_ROOT=$_opt_val
            shift
            ;;
        --shell)
            if [ "$#" -lt 2 ]; then
                fail_closed "参数 --shell 缺少值"
            fi
            case "$2" in
                auto|posix|powershell|cmd) HOOK_SHELL=$2 ;;
                *) fail_closed "参数 --shell 值非法: $2" ;;
            esac
            shift 2
            ;;
        --shell=*)
            _opt_val=${1#--shell=}
            case "$_opt_val" in
                auto|posix|powershell|cmd) HOOK_SHELL=$_opt_val ;;
                *) fail_closed "参数 --shell 值非法: $_opt_val" ;;
            esac
            shift
            ;;
        *)
            break
            ;;
    esac
done

# 2. Classify input forwarding mode (argv > XXN_LOOP_GUARD_COMMAND > stdin-json).
if [ "$#" -gt 0 ]; then
    INPUT_MODE="argv"
elif [ "${XXN_LOOP_GUARD_COMMAND+x}" = "x" ] && [ -n "$XXN_LOOP_GUARD_COMMAND" ]; then
    INPUT_MODE="env"
else
    INPUT_MODE="stdin"
fi

# 3. Locate `loop` executable (XXN_LOOP_BIN > PATH loop > scoped uv run).
LOOP_MODE="missing"
LOOP_BIN=""
UV_BIN=""
LOOP_PROJECT_ROOT=""

if [ "${XXN_LOOP_BIN+x}" = "x" ]; then
    if [ -n "$XXN_LOOP_BIN" ] && [ -f "$XXN_LOOP_BIN" ] && [ -x "$XXN_LOOP_BIN" ]; then
        LOOP_MODE="bin"
        case "$XXN_LOOP_BIN" in
            */*) LOOP_BIN=$XXN_LOOP_BIN ;;
            *) LOOP_BIN="./$XXN_LOOP_BIN" ;;
        esac
    fi
else
    _found_loop=$(command -v loop 2>/dev/null || true)
    case "$_found_loop" in
        */*)
            if [ -f "$_found_loop" ] && [ -x "$_found_loop" ]; then
                LOOP_MODE="bin"
                LOOP_BIN=$_found_loop
            fi
            ;;
    esac
    if [ "$LOOP_MODE" = "missing" ]; then
        _found_uv=$(command -v uv 2>/dev/null || true)
        case "$_found_uv" in
            */*)
                if [ -f "$_found_uv" ] && [ -x "$_found_uv" ]; then
                    case "$0" in
                        */*) _script_dir=${0%/*} ;;
                        *) _script_dir="." ;;
                    esac
                    [ -n "$_script_dir" ] || _script_dir="/"
                    _hook_dir=$(cd -P -- "$_script_dir" 2>/dev/null && pwd -P) || _hook_dir=""
                    _cand_root=""
                    if [ -n "$_hook_dir" ]; then
                        _cand_root=$(cd -P -- "${_hook_dir}/../../.." 2>/dev/null && pwd -P) || _cand_root=""
                    fi
                    if [ -n "$_cand_root" ] && pyproject_is_xxn_lite_loop "$_cand_root"; then
                        LOOP_MODE="uv_project"
                        UV_BIN=$_found_uv
                        LOOP_PROJECT_ROOT=$_cand_root
                    elif pyproject_is_xxn_lite_loop "."; then
                        LOOP_MODE="uv_cwd"
                        UV_BIN=$_found_uv
                    fi
                fi
                ;;
        esac
    fi
fi

invoke_guard() {
    if [ "$LOOP_MODE" = "bin" ]; then
        PYTHONUTF8=1 PYTHONIOENCODING=utf-8 "$LOOP_BIN" guard "$@"
    elif [ "$LOOP_MODE" = "uv_project" ]; then
        PYTHONUTF8=1 PYTHONIOENCODING=utf-8 "$UV_BIN" run --quiet --project "$LOOP_PROJECT_ROOT" --no-sync loop guard "$@"
    elif [ "$LOOP_MODE" = "uv_cwd" ]; then
        PYTHONUTF8=1 PYTHONIOENCODING=utf-8 "$UV_BIN" run --quiet --no-sync loop guard "$@"
    else
        return 127
    fi
}

dispatch_guard_argv() {
    if [ "$HAS_SESSION_ROOT" = "1" ] && [ "$REQUIRE_SESSION_ROOT" = "1" ]; then
        invoke_guard --shell "$HOOK_SHELL" --session-root "$HOOK_SESSION_ROOT" --require-session-root -- "$@"
    elif [ "$HAS_SESSION_ROOT" = "1" ]; then
        invoke_guard --shell "$HOOK_SHELL" --session-root "$HOOK_SESSION_ROOT" -- "$@"
    elif [ "$REQUIRE_SESSION_ROOT" = "1" ]; then
        invoke_guard --shell "$HOOK_SHELL" --require-session-root -- "$@"
    else
        invoke_guard --shell "$HOOK_SHELL" -- "$@"
    fi
}

dispatch_guard_stdin() {
    if [ "$HAS_SESSION_ROOT" = "1" ] && [ "$REQUIRE_SESSION_ROOT" = "1" ]; then
        invoke_guard --shell "$HOOK_SHELL" --session-root "$HOOK_SESSION_ROOT" --require-session-root --stdin-json
    elif [ "$HAS_SESSION_ROOT" = "1" ]; then
        invoke_guard --shell "$HOOK_SHELL" --session-root "$HOOK_SESSION_ROOT" --stdin-json
    elif [ "$REQUIRE_SESSION_ROOT" = "1" ]; then
        invoke_guard --shell "$HOOK_SHELL" --require-session-root --stdin-json
    else
        invoke_guard --shell "$HOOK_SHELL" --stdin-json
    fi
}

# 4. When `loop` is available, delegate and preserve exact exit code (0/1/2; else fail-closed 1).
# For in-place `uv_project`/`uv_cwd` in CLI/env mode, fall back to Step 5 if `uv` itself failed before running `loop guard`.
if [ "$LOOP_MODE" != "missing" ]; then
    rc=0
    if [ "$INPUT_MODE" != "stdin" ] && { [ "$LOOP_MODE" = "uv_project" ] || [ "$LOOP_MODE" = "uv_cwd" ]; }; then
        _uv_out=""
        _uv_err=""
        _uv_pid=""
        _cleanup_uv_tmp() {
            [ -n "$_uv_pid" ] && kill -TERM "$_uv_pid" 2>/dev/null || true
            [ -n "$_uv_out" ] && rm -f "$_uv_out" 2>/dev/null || true
            [ -n "$_uv_err" ] && rm -f "$_uv_err" 2>/dev/null || true
        }
        trap '_cleanup_uv_tmp' EXIT
        trap '_cleanup_uv_tmp; trap - HUP; kill -HUP $$' HUP
        trap '_cleanup_uv_tmp; trap - INT; kill -INT $$' INT
        trap '_cleanup_uv_tmp; trap - TERM; kill -TERM $$' TERM
        _uv_out=$(mktemp "${TMPDIR:-/tmp}/xxn-loop-guard-out.XXXXXX" 2>/dev/null || true)
        _uv_err=$(mktemp "${TMPDIR:-/tmp}/xxn-loop-guard-err.XXXXXX" 2>/dev/null || true)
        if [ -n "$_uv_out" ] && [ -n "$_uv_err" ]; then
            if [ "$INPUT_MODE" = "argv" ]; then
                dispatch_guard_argv "$@" >"$_uv_out" 2>"$_uv_err" &
            else
                dispatch_guard_argv "$XXN_LOOP_GUARD_COMMAND" >"$_uv_out" 2>"$_uv_err" &
            fi
            _uv_pid=$!
            wait "$_uv_pid" || rc=$?
            _uv_pid=""
            if [ "$rc" -eq 0 ]; then
                cat "$_uv_out"
                cat "$_uv_err" >&2
                _cleanup_uv_tmp
                exit 0
            fi
            if grep -Fq '"allowed":' "$_uv_out" 2>/dev/null || grep -Fq 'GUARD BLOCKED:' "$_uv_err" 2>/dev/null || grep -Fq 'ERROR:' "$_uv_err" 2>/dev/null; then
                cat "$_uv_out"
                cat "$_uv_err" >&2
                _cleanup_uv_tmp
                case "$rc" in
                    1|2) exit "$rc" ;;
                    *) exit 1 ;;
                esac
            fi
            _cleanup_uv_tmp
            # Fall through to Step 5 when `uv` itself failed to launch `loop guard`.
        else
            _cleanup_uv_tmp
            if [ "$INPUT_MODE" = "argv" ]; then
                dispatch_guard_argv "$@" || rc=$?
            else
                dispatch_guard_argv "$XXN_LOOP_GUARD_COMMAND" || rc=$?
            fi
            case "$rc" in
                0|1|2) exit "$rc" ;;
                *) exit 1 ;;
            esac
        fi
    else
        if [ "$INPUT_MODE" = "argv" ]; then
            dispatch_guard_argv "$@" || rc=$?
        elif [ "$INPUT_MODE" = "env" ]; then
            dispatch_guard_argv "$XXN_LOOP_GUARD_COMMAND" || rc=$?
        else
            dispatch_guard_stdin || rc=$?
        fi
        case "$rc" in
            0|1|2) exit "$rc" ;;
            *) exit 1 ;;
        esac
    fi
fi

# 5. Missing `loop`: fail-closed evaluation across all promised entrypoints (Blueprint §4.2 #2).
if ! resolve_loop_home; then
    fail_closed "找不到可执行 loop，且无法解析合法的 Loop 根目录（XXN_LOOP_HOME / HOME）"
fi

# Entry 1: strict mode or --require-session-root
if [ "${XXN_LOOP_HOOK_STRICT:-}" = "1" ] || [ "$REQUIRE_SESSION_ROOT" = "1" ]; then
    fail_closed "找不到可执行 loop，已启用严格模式（XXN_LOOP_HOOK_STRICT=1 或 --require-session-root），拒绝放行"
fi

# Entry 2: explicit --session-root (carrying a Loop session root entrypoint always fails closed without `loop`)
if [ "$HAS_SESSION_ROOT" = "1" ]; then
    fail_closed "找不到可执行 loop，且显式传入了 --session-root（携带 Loop 会话根入口），拒绝放行"
fi

# Entry 3: environment XXN_LOOP_SESSION_ROOT (including empty or outside Loop home, always fails closed without `loop`)
if [ "${XXN_LOOP_SESSION_ROOT+x}" = "x" ]; then
    fail_closed "找不到可执行 loop，且已设置环境变量 XXN_LOOP_SESSION_ROOT（携带 Loop 会话根入口），拒绝放行"
fi

# Entry 4: stdin payload mode (cannot inspect JSON session_root/cwd without `loop`)
if [ "$INPUT_MODE" = "stdin" ]; then
    if [ ! -t 0 ]; then
        fail_closed "找不到可执行 loop，无法解析 stdin JSON 中的 session_root 与 cwd，拒绝放行"
    fi
    fail_closed "找不到可执行 loop，且未提供命令行参数或 XXN_LOOP_GUARD_COMMAND，拒绝放行"
fi

# Entry 5: physical current working directory
CURR_PWD=$(pwd -P 2>/dev/null || true)
if [ -z "$CURR_PWD" ]; then
    fail_closed "找不到可执行 loop，且无法获取当前物理工作目录，拒绝放行"
fi
if ! canon_posix_path "$CURR_PWD"; then
    fail_closed "找不到可执行 loop，且当前物理工作目录无法规范化，拒绝放行"
fi
if is_same_or_within "$CANON_OUT" "$CANON_LOOP_HOME"; then
    fail_closed "找不到可执行 loop，且当前工作目录位于 Loop 根目录内，拒绝放行"
fi

# Entry 6: confirmed non-Loop invocation in CLI/env command mode strictly outside Loop home
exit 0
