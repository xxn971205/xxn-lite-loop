#!/bin/sh
# 5.10 Thin POSIX shell guard hook for xxn-lite-loop.
# Pure POSIX /bin/sh (compatible with macOS /bin/sh, dash, ash, bash, zsh).
# Delegates command inspection to `loop guard` and fails closed inside Loop
# sessions (or whenever Loop scope cannot be disproven) if `loop` is missing.

CR=$(printf '\r')
TAB=$(printf '\t')
LF='
'

HOOK_PROTOCOL="auto"
FAIL_PROTOCOL="exit-code"
DECISION_JSON_FALLBACK='{"decision":"deny","reason":"LOOP GUARD FAIL-CLOSED: guard execution failed; check stderr"}'

find_sys_bin() {
    _fb_name=$1
    if [ -x "/bin/${_fb_name}" ]; then
        printf '%s' "/bin/${_fb_name}"
        return 0
    fi
    if [ -x "/usr/bin/${_fb_name}" ]; then
        printf '%s' "/usr/bin/${_fb_name}"
        return 0
    fi
    command -v "$_fb_name" 2>/dev/null || true
}

_CAT_BIN=$(find_sys_bin cat)
_RM_BIN=$(find_sys_bin rm)
_MKTEMP_BIN=$(find_sys_bin mktemp)
_SLEEP_BIN=$(find_sys_bin sleep)
_PS_BIN=$(find_sys_bin ps)
_PGREP_BIN=$(find_sys_bin pgrep)
_GREP_BIN=$(find_sys_bin grep)
_DD_BIN=$(find_sys_bin dd)
_TR_BIN=$(find_sys_bin tr)
_WC_BIN=$(find_sys_bin wc)

fail_closed() {
    printf 'LOOP GUARD FAIL-CLOSED: %s\n' "$1" >&2
    if [ "$FAIL_PROTOCOL" = "decision-json" ]; then
        printf '%s\n' "$DECISION_JSON_FALLBACK"
        exit 0
    fi
    exit 2
}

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
        *[!0-9.]*) return 1 ;;
        *.*.*) return 1 ;;
        .|.*|*.) return 1 ;;
        *[1-9]*) return 0 ;;
        *) return 1 ;;
    esac
}

collect_tree_pids() {
    _kt_root=$1
    TREE_PIDS=""
    [ -n "$_kt_root" ] || return 0
    _kt_order="$_kt_root"
    if [ -n "$_PGREP_BIN" ]; then
        _kt_queue="$_kt_root"
        while [ -n "$_kt_queue" ]; do
            case "$_kt_queue" in
                *" "*)
                    _kt_cur=${_kt_queue%%" "*}
                    _kt_queue=${_kt_queue#*" "}
                    ;;
                *)
                    _kt_cur=$_kt_queue
                    _kt_queue=""
                    ;;
            esac
            [ -n "$_kt_cur" ] || continue
            _kt_kids=$("$_PGREP_BIN" -P "$_kt_cur" 2>/dev/null || true)
            while [ -n "$_kt_kids" ]; do
                case "$_kt_kids" in
                    *"$LF"*)
                        _kt_c=${_kt_kids%%"$LF"*}
                        _kt_kids=${_kt_kids#*"$LF"}
                        ;;
                    *)
                        _kt_c=$_kt_kids
                        _kt_kids=""
                        ;;
                esac
                [ -n "$_kt_c" ] || continue
                case " $_kt_order " in
                    *" $_kt_c "*) ;;
                    *)
                        _kt_order="$_kt_c $_kt_order"
                        if [ -n "$_kt_queue" ]; then
                            _kt_queue="$_kt_queue $_kt_c"
                        else
                            _kt_queue="$_kt_c"
                        fi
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
                            *)
                                _kt_order="$_kt_p $_kt_order"
                                _kt_next="$_kt_next $_kt_p "
                                ;;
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
            *" "*)
                _kl_p=${_kl_rem%%" "*}
                _kl_rem=${_kl_rem#*" "}
                ;;
            *)
                _kl_p=$_kl_rem
                _kl_rem=""
                ;;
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
                case "$_js_pre" in
                    *'"'*) return 1 ;;
                esac
                _js_after=${_js_rest#*'\'}
                [ -n "$_js_after" ] || return 1
                case "$_js_after" in
                    '"'*|'\'*|'/'*|b*|f*|n*|r*|t*)
                        _js_rest=${_js_after#?}
                        ;;
                    u[0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F]*)
                        _js_rest=${_js_after#?????}
                        ;;
                    *)
                        return 1
                        ;;
                esac
                ;;
            *)
                case "$_js_rest" in
                    *'"'*) return 1 ;;
                esac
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
        trim_ws "$_dj_nuls"
        [ "$TRIM_OUT" = "0" ] || return 1
    fi
    _dj_count=0
    _dj_line=""
    while IFS= read -r _dj_cur || [ -n "$_dj_cur" ]; do
        _dj_count=$((_dj_count + 1))
        if [ "$_dj_count" -gt 1 ]; then
            return 1
        fi
        _dj_line=${_dj_cur%"$CR"}
    done < "$_dj_file"
    [ "$_dj_count" -eq 1 ] || return 1
    case "$_dj_line" in
        '{"decision":"allow"}'|'{"decision": "allow"}')
            return 0
            ;;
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
        *)
            return 1
            ;;
    esac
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

# 0. Determine protocol & timeout budget BEFORE parsing remaining options so all errors fail closed per protocol.
PROTO_EXPLICIT="0"
_proto_from_cli="0"
_proto_err=""
if [ "${XXN_LOOP_GUARD_PROTOCOL+x}" = "x" ]; then
    if is_valid_protocol "$XXN_LOOP_GUARD_PROTOCOL"; then
        HOOK_PROTOCOL=$XXN_LOOP_GUARD_PROTOCOL
        PROTO_EXPLICIT="1"
    else
        _proto_err="环境变量 XXN_LOOP_GUARD_PROTOCOL 值非法: $XXN_LOOP_GUARD_PROTOCOL"
    fi
fi

_scan_skip="0"
_scan_expect_proto="0"
for _scan_arg in "$@"; do
    if [ "$_scan_expect_proto" = "1" ]; then
        _scan_expect_proto="0"
        if ! is_valid_protocol "$_scan_arg"; then
            _proto_err="参数 --protocol 值非法: $_scan_arg"
            break
        fi
        if [ "$_proto_from_cli" = "1" ] && [ "$HOOK_PROTOCOL" != "$_scan_arg" ]; then
            _proto_err="重复传入了不一致的 --protocol 参数"
            break
        fi
        HOOK_PROTOCOL=$_scan_arg
        PROTO_EXPLICIT="1"
        _proto_from_cli="1"
        _proto_err=""
        continue
    fi
    if [ "$_scan_skip" = "1" ]; then
        _scan_skip="0"
        continue
    fi
    case "$_scan_arg" in
        --) break ;;
        --require-session-root) ;;
        --session-root|--shell) _scan_skip="1" ;;
        --session-root=*|--shell=*) ;;
        --protocol) _scan_expect_proto="1" ;;
        --protocol=*)
            _sp_val=${_scan_arg#--protocol=}
            if ! is_valid_protocol "$_sp_val"; then
                _proto_err="参数 --protocol 值非法: $_sp_val"
                break
            fi
            if [ "$_proto_from_cli" = "1" ] && [ "$HOOK_PROTOCOL" != "$_sp_val" ]; then
                _proto_err="重复传入了不一致的 --protocol 参数"
                break
            fi
            HOOK_PROTOCOL=$_sp_val
            PROTO_EXPLICIT="1"
            _proto_from_cli="1"
            _proto_err=""
            ;;
        *) break ;;
    esac
done
if [ "$_scan_expect_proto" = "1" ]; then
    _proto_err="参数 --protocol 缺少值"
fi
if [ "$HOOK_PROTOCOL" = "decision-json" ] && [ -z "$_proto_err" ]; then
    FAIL_PROTOCOL="decision-json"
else
    FAIL_PROTOCOL="exit-code"
fi
if [ -n "$_proto_err" ]; then
    FAIL_PROTOCOL="exit-code"
    fail_closed "$_proto_err"
fi

HOOK_TIMEOUT_SECONDS="8"
if [ "${XXN_LOOP_GUARD_TIMEOUT_SECONDS+x}" = "x" ]; then
    if ! is_valid_timeout_seconds "$XXN_LOOP_GUARD_TIMEOUT_SECONDS"; then
        fail_closed "环境变量 XXN_LOOP_GUARD_TIMEOUT_SECONDS 值非法: $XXN_LOOP_GUARD_TIMEOUT_SECONDS"
    fi
    HOOK_TIMEOUT_SECONDS=$XXN_LOOP_GUARD_TIMEOUT_SECONDS
fi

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
        --protocol)
            shift 2
            ;;
        --protocol=*)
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
        PYTHONUTF8=1 PYTHONIOENCODING=utf-8 XXN_LOOP_GUARD_HARD_DEADLINE=1 XXN_LOOP_GUARD_TIMEOUT_SECONDS="$HOOK_TIMEOUT_SECONDS" "$LOOP_BIN" guard "$@"
    elif [ "$LOOP_MODE" = "uv_project" ]; then
        PYTHONUTF8=1 PYTHONIOENCODING=utf-8 XXN_LOOP_GUARD_HARD_DEADLINE=1 XXN_LOOP_GUARD_TIMEOUT_SECONDS="$HOOK_TIMEOUT_SECONDS" "$UV_BIN" run --quiet --project "$LOOP_PROJECT_ROOT" --no-sync loop guard "$@"
    elif [ "$LOOP_MODE" = "uv_cwd" ]; then
        PYTHONUTF8=1 PYTHONIOENCODING=utf-8 XXN_LOOP_GUARD_HARD_DEADLINE=1 XXN_LOOP_GUARD_TIMEOUT_SECONDS="$HOOK_TIMEOUT_SECONDS" "$UV_BIN" run --quiet --no-sync loop guard "$@"
    else
        return 127
    fi
}

dispatch_guard_argv() {
    set -- --shell "$HOOK_SHELL" "$@"
    if [ "$PROTO_EXPLICIT" = "1" ]; then
        set -- --protocol "$HOOK_PROTOCOL" "$@"
    fi
    if [ "$REQUIRE_SESSION_ROOT" = "1" ]; then
        set -- --require-session-root "$@"
    fi
    if [ "$HAS_SESSION_ROOT" = "1" ]; then
        set -- --session-root "$HOOK_SESSION_ROOT" "$@"
    fi
    invoke_guard "$@"
}

dispatch_guard_stdin() {
    set -- --shell "$HOOK_SHELL" --stdin-json
    if [ "$PROTO_EXPLICIT" = "1" ]; then
        set -- --protocol "$HOOK_PROTOCOL" "$@"
    fi
    if [ "$REQUIRE_SESSION_ROOT" = "1" ]; then
        set -- --require-session-root "$@"
    fi
    if [ "$HAS_SESSION_ROOT" = "1" ]; then
        set -- --session-root "$HOOK_SESSION_ROOT" "$@"
    fi
    invoke_guard "$@"
}

# 4. When `loop` is available, delegate with timeout supervision, process-tree reaping, and protocol validation.
if [ "$LOOP_MODE" != "missing" ]; then
    ALLOW_UV_FALLBACK="0"
    if [ "$INPUT_MODE" != "stdin" ] && { [ "$LOOP_MODE" = "uv_project" ] || [ "$LOOP_MODE" = "uv_cwd" ]; }; then
        if [ "$HOOK_PROTOCOL" = "auto" ] || [ "$HOOK_PROTOCOL" = "cli" ]; then
            ALLOW_UV_FALLBACK="1"
        fi
    fi

    _tmp_out=""
    _tmp_err=""
    _tmp_to=""
    _child_pid=""
    _wd_pid=""
    _cleanup_run_tmp() {
        [ -n "$_wd_pid" ] && kill -TERM "$_wd_pid" 2>/dev/null || true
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
        fail_closed "无法创建临时缓冲文件以安全监督 loop guard 执行"
    fi
    [ -n "$_RM_BIN" ] && "$_RM_BIN" -f "$_tmp_to" 2>/dev/null || true

    if [ "$INPUT_MODE" = "argv" ]; then
        dispatch_guard_argv -- "$@" </dev/null >"$_tmp_out" 2>"$_tmp_err" &
    elif [ "$INPUT_MODE" = "env" ]; then
        dispatch_guard_argv -- "$XXN_LOOP_GUARD_COMMAND" </dev/null >"$_tmp_out" 2>"$_tmp_err" &
    else
        exec 3<&0
        dispatch_guard_stdin <&3 >"$_tmp_out" 2>"$_tmp_err" &
        exec 3<&-
    fi
    _child_pid=$!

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

    rc=0
    wait "$_child_pid" || rc=$?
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
        if [ -n "$_CAT_BIN" ] && [ -s "$_tmp_err" ]; then
            "$_CAT_BIN" "$_tmp_err" >&2
        fi
        _cleanup_run_tmp
        fail_closed "loop guard 执行超过 ${HOOK_TIMEOUT_SECONDS}s 超时预算，已强制回收子进程并按 fail-closed 拦截"
    fi

    if [ "$HOOK_PROTOCOL" = "decision-json" ]; then
        if [ "$rc" -eq 0 ] && is_valid_decision_json_file "$_tmp_out"; then
            [ -n "$_CAT_BIN" ] && "$_CAT_BIN" "$_tmp_out"
            [ -n "$_CAT_BIN" ] && [ -s "$_tmp_err" ] && "$_CAT_BIN" "$_tmp_err" >&2
            _cleanup_run_tmp
            exit 0
        fi
        [ -n "$_CAT_BIN" ] && [ -s "$_tmp_err" ] && "$_CAT_BIN" "$_tmp_err" >&2
        _cleanup_run_tmp
        fail_closed "decision-json 模式下 loop guard 返回非法响应或异常退出（rc=${rc}）"
    fi

    if [ "$HOOK_PROTOCOL" = "exit-code" ]; then
        if [ "$rc" -eq 0 ]; then
            _cleanup_run_tmp
            exit 0
        fi
        if [ "$rc" -eq 2 ]; then
            [ -n "$_CAT_BIN" ] && [ -s "$_tmp_err" ] && "$_CAT_BIN" "$_tmp_err" >&2
            _cleanup_run_tmp
            exit 2
        fi
        [ -n "$_CAT_BIN" ] && [ -s "$_tmp_err" ] && "$_CAT_BIN" "$_tmp_err" >&2
        _cleanup_run_tmp
        fail_closed "exit-code 模式下 loop guard 异常退出（rc=${rc}）"
    fi

    # `auto` or `cli` mode
    if [ "$rc" -eq 0 ]; then
        [ -n "$_CAT_BIN" ] && "$_CAT_BIN" "$_tmp_out"
        [ -n "$_CAT_BIN" ] && [ -s "$_tmp_err" ] && "$_CAT_BIN" "$_tmp_err" >&2
        _cleanup_run_tmp
        exit 0
    fi

    _has_guard_sig="0"
    if [ -n "$_GREP_BIN" ]; then
        if "$_GREP_BIN" -Fq '"allowed":' "$_tmp_out" 2>/dev/null \
            || "$_GREP_BIN" -Fq 'GUARD BLOCKED:' "$_tmp_err" 2>/dev/null \
            || "$_GREP_BIN" -Fq 'ERROR:' "$_tmp_err" 2>/dev/null \
            || "$_GREP_BIN" -Fq 'LOOP GUARD FAIL-CLOSED:' "$_tmp_err" 2>/dev/null; then
            _has_guard_sig="1"
        fi
    fi

    if [ "$ALLOW_UV_FALLBACK" = "1" ] && [ "$_has_guard_sig" = "0" ]; then
        _cleanup_run_tmp
        # Fall through to Step 5 when `uv` itself failed to launch `loop guard` in legacy CLI/env mode.
    else
        [ -n "$_CAT_BIN" ] && [ -s "$_tmp_out" ] && "$_CAT_BIN" "$_tmp_out"
        [ -n "$_CAT_BIN" ] && [ -s "$_tmp_err" ] && "$_CAT_BIN" "$_tmp_err" >&2
        _cleanup_run_tmp
        exit 2
    fi
fi

# 5. Missing `loop`: fail-closed evaluation across all promised entrypoints (Blueprint §4.2 #2).
# In `auto` + missing `loop` + redirected stdin, sniff camelCase decision-json markers for fallback formatting.
if [ "$HOOK_PROTOCOL" = "auto" ] && [ "$INPUT_MODE" = "stdin" ] && [ ! -t 0 ]; then
    _sniff_in=""
    if [ -n "$_DD_BIN" ]; then
        _sniff_in=$("$_DD_BIN" bs=4096 count=16 2>/dev/null || true)
    else
        IFS= read -r _sniff_in || true
    fi
    case "$_sniff_in" in
        *'"toolCall"'*|*'"hookEventName"'*|*'"conversationId"'*|*'"workspacePaths"'*|*'"CommandLine"'*)
            FAIL_PROTOCOL="decision-json"
            ;;
    esac
fi

# Entry 0: formal hook protocols (`exit-code` / `decision-json`) always fail closed when `loop` is missing
if [ "$HOOK_PROTOCOL" = "exit-code" ] || [ "$HOOK_PROTOCOL" = "decision-json" ]; then
    fail_closed "找不到可执行 loop，正式 Hook 协议（${HOOK_PROTOCOL}）下拒绝放行"
fi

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
if [ "$HOOK_PROTOCOL" = "decision-json" ]; then
    printf '{"decision":"allow"}\n'
fi
exit 0
