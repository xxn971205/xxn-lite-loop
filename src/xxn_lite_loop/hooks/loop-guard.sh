#!/bin/sh
# 5.10 Thin POSIX shell guard hook for xxn-lite-loop.
# Fallback path (missing/crashed/timed-out `loop`) fails closed inside Loop home,
# claimed worktrees (`<gitdir>/xxn-loop.json`), explicit roots, or uncertain scope.

CR=$(printf '\r')
TAB='	'
BOM=""
LF='
'

DECISION_JSON_ALLOW='{"decision":"allow"}'
DECISION_JSON_DENY='{"decision":"deny","reason":"LOOP GUARD FAIL-CLOSED: guard execution failed; check stderr"}'
CLI_ALLOW='{"allowed":true,"outside_loop_home":true,"reason":"loop unavailable outside loop home"}'
CLI_DENY='{"allowed":false,"reason":"LOOP GUARD FAIL-CLOSED: guard execution failed; check stderr"}'

REQ_PROTO="auto"; HOOK_TIMEOUT_SECONDS="8"; TIMEOUT_INVALID=0
HAS_JSON=0; HAS_STDIN_JSON=0; HAS_SHELL=0; HAS_SESSION_ROOT=0
HAS_REQUIRE_SR=0; HAS_PRINT_PATHS=0; HAS_CMD_ARGS=0; NEED_DDASH=0

_LOOP_HOME_INIT=0; _LOOP_HOME_REAL=""; _LOOP_HOME_ERR=""; _DIR_FAIL_REASON=""
_PWD_CHECKED=0; _PWD_MANAGED=0; _PWD_REAL=""; _PAYLOAD_INSPECTED=0; _PAYLOAD_MANAGED=0; _PAYLOAD_UNCERTAIN=0; _WP_UNCERTAIN=0; _SCOPE_SIGNAL=0
_STDIN_READ=0; _STDIN_OVER=0; _STDIN_NUL=0; _STDIN_TO=0; _RAW_IN=""; _need_py=0
_tmp_dir=""; _child_pid=""; _wd_pid=""; _tmp_done=""

is_valid_timeout_seconds() {
    case "$1" in
        *[!0-9.]*|*.*.*|.|.*|*.) return 1 ;;
        *[1-9]*) return 0 ;;
        *) return 1 ;;
    esac
}

sys_bin() {
    _sb=""
    if [ -x "/bin/$1" ]; then _sb="/bin/$1"
    elif [ -x "/usr/bin/$1" ]; then _sb="/usr/bin/$1"
    else _sb=$(command -v "$1" 2>/dev/null || true); fi
}

sys_bin cat; _CAT_BIN=$_sb; sys_bin rm; _RM_BIN=$_sb; sys_bin mktemp; _MKTEMP_BIN=$_sb
sys_bin sleep; _SLEEP_BIN=$_sb; sys_bin dd; _DD_BIN=$_sb; sys_bin pgrep; _PGREP_BIN=$_sb
sys_bin ps; _PS_BIN=$_sb; sys_bin tr; _TR_BIN=$_sb; sys_bin wc; _WC_BIN=$_sb; sys_bin awk; _AWK_BIN=$_sb

emit_allow() {
    case "$1" in
        decision-json) printf '%s\n' "$DECISION_JSON_ALLOW" ;;
        cli) printf '%s\n' "$CLI_ALLOW" ;;
        exit-code) ;;
    esac
    exit 0
}

emit_fail_closed() {
    printf 'LOOP GUARD FAIL-CLOSED: %s\n' "$2" >&2
    case "$1" in
        decision-json) printf '%s\n' "$DECISION_JSON_DENY"; exit 0 ;;
        cli) printf '%s\n' "$CLI_DENY"; exit 2 ;;
        *) exit 2 ;;
    esac
}

# 1. Inspect leading guard options (preserving original "$@" untouched).
_skip_next=0; _after_ddash=0; _opt_count=0
for _arg in "$@"; do
    if [ "$_after_ddash" -eq 1 ]; then HAS_CMD_ARGS=1; break; fi
    if [ "$_skip_next" -eq 1 ]; then _skip_next=0; _opt_count=$((_opt_count + 1)); continue; fi
    if [ "$_skip_next" -eq 2 ]; then REQ_PROTO=$_arg; _skip_next=0; _opt_count=$((_opt_count + 1)); continue; fi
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
        *) HAS_CMD_ARGS=1; NEED_DDASH=1; break ;;
    esac
done
[ "$_skip_next" -eq 2 ] && emit_fail_closed "exit-code" "missing value for --protocol"
[ "$REQ_PROTO" = "auto" ] && [ "${XXN_LOOP_GUARD_PROTOCOL+x}" = "x" ] && REQ_PROTO=$XXN_LOOP_GUARD_PROTOCOL
case "$REQ_PROTO" in auto|cli|exit-code|decision-json) ;; *) emit_fail_closed "exit-code" "invalid guard protocol: $REQ_PROTO" ;; esac
if [ "${XXN_LOOP_GUARD_TIMEOUT_SECONDS+x}" = "x" ]; then
    if is_valid_timeout_seconds "$XXN_LOOP_GUARD_TIMEOUT_SECONDS"; then HOOK_TIMEOUT_SECONDS=$XXN_LOOP_GUARD_TIMEOUT_SECONDS
    else TIMEOUT_INVALID=1; fi
fi

USE_STDIN=0; USE_ENV_CMD=0
if [ "$HAS_PRINT_PATHS" -eq 0 ] && [ "$HAS_CMD_ARGS" -eq 0 ] && [ "$_after_ddash" -eq 0 ]; then
    if [ "$HAS_STDIN_JSON" -eq 1 ]; then USE_STDIN=1
    elif [ -n "${XXN_LOOP_GUARD_COMMAND:-}" ]; then USE_ENV_CMD=1
    else USE_STDIN=1; fi
fi

collect_tree_pids() {
    _kt_root=$1; TREE_PIDS=""; [ -n "$_kt_root" ] || return 0; _kt_order="$_kt_root"
    if [ -n "$_PGREP_BIN" ]; then
        _kt_queue="$_kt_root"
        while [ -n "$_kt_queue" ]; do
            case "$_kt_queue" in *" "*) _kt_cur=${_kt_queue%%" "*}; _kt_queue=${_kt_queue#*" "} ;; *) _kt_cur=$_kt_queue; _kt_queue="" ;; esac
            [ -n "$_kt_cur" ] || continue
            _kt_kids=$("$_PGREP_BIN" -P "$_kt_cur" 2>/dev/null || true)
            while [ -n "$_kt_kids" ]; do
                case "$_kt_kids" in *"$LF"*) _kt_c=${_kt_kids%%"$LF"*}; _kt_kids=${_kt_kids#*"$LF"} ;; *) _kt_c=$_kt_kids; _kt_kids="" ;; esac
                [ -n "$_kt_c" ] || continue
                case " $_kt_order " in *" $_kt_c "*) ;; *) _kt_order="$_kt_c $_kt_order"; _kt_queue="${_kt_queue:+$_kt_queue }$_kt_c" ;; esac
            done
        done
    elif [ -n "$_PS_BIN" ]; then
        _kt_table=$("$_PS_BIN" -eo pid=,ppid= 2>/dev/null || true); _kt_queue=" $_kt_root "
        while [ -n "$_kt_queue" ]; do
            _kt_next=""
            while read -r _kt_p _kt_pp; do
                [ -n "$_kt_p" ] && [ -n "$_kt_pp" ] || continue
                case "$_kt_queue" in *" $_kt_pp "*) case " $_kt_order " in *" $_kt_p "*) ;; *) _kt_order="$_kt_p $_kt_order"; _kt_next="$_kt_next $_kt_p " ;; esac ;; esac
            done <<EOF_KT
$_kt_table
EOF_KT
            _kt_queue=$_kt_next
        done
    fi
    TREE_PIDS=$_kt_order
}

kill_pid_list() {
    _kl_rem=$1; _kl_sig=$2
    while [ -n "$_kl_rem" ]; do
        case "$_kl_rem" in *" "*) _kl_p=${_kl_rem%%" "*}; _kl_rem=${_kl_rem#*" "} ;; *) _kl_p=$_kl_rem; _kl_rem="" ;; esac
        [ -n "$_kl_p" ] && kill "-$_kl_sig" "$_kl_p" 2>/dev/null || true
    done
}

kill_tree() { collect_tree_pids "$1"; kill_pid_list "$TREE_PIDS" "$2"; }

_cleanup_run_tmp() {
    if [ -n "$_wd_pid" ]; then
        [ -n "$_tmp_done" ] && : >"$_tmp_done" 2>/dev/null || true; kill_tree "$_wd_pid" TERM
        wait "$_wd_pid" 2>/dev/null || true
    fi
    if [ -n "$_child_pid" ]; then
        collect_tree_pids "$_child_pid"
        kill_pid_list "$TREE_PIDS" TERM
        kill_pid_list "$TREE_PIDS" KILL
    fi
    [ -n "$_tmp_dir" ] && [ -n "$_RM_BIN" ] && "$_RM_BIN" -rf "$_tmp_dir" 2>/dev/null || true
    _wd_pid=""; _child_pid=""; _tmp_dir=""
}
trap '_cleanup_run_tmp' EXIT
trap '_cleanup_run_tmp; trap - HUP; kill -HUP $$' HUP
trap '_cleanup_run_tmp; trap - INT; kill -INT $$' INT
trap '_cleanup_run_tmp; trap - TERM; kill -TERM $$' TERM

ensure_tmp_dir() {
    [ -n "$_tmp_dir" ] && return 0
    [ -n "$_MKTEMP_BIN" ] || return 1
    _tmp_dir=$("$_MKTEMP_BIN" -d "${TMPDIR:-/tmp}/xxn-lg.XXXXXX" 2>/dev/null || true)
    [ -n "$_tmp_dir" ]
}

init_loop_home() {
    [ "$_LOOP_HOME_INIT" -eq 1 ] && { [ -z "$_LOOP_HOME_ERR" ]; return $?; }
    _LOOP_HOME_INIT=1
    _raw_home=${XXN_LOOP_HOME:-}
    if [ -z "$_raw_home" ]; then
        [ -n "${HOME:-}" ] || { _LOOP_HOME_ERR="HOME unset"; return 1; }
        _raw_home="${HOME%/}/.xxn-loop"
    fi
    case "$_raw_home" in
        "~") _raw_home=${HOME:-} ;;
        "~/"*) _raw_home="${HOME%/}/${_raw_home#"~/"}" ;;
    esac
    [ -n "$_raw_home" ] || { _LOOP_HOME_ERR="empty loop home"; return 1; }
    if [ -L "$_raw_home" ] && [ ! -d "$_raw_home" ]; then _LOOP_HOME_ERR="dangling XXN_LOOP_HOME"; return 1; fi
    if [ -e "$_raw_home" ]; then
        _LOOP_HOME_REAL=$(CDPATH='' cd -P -- "$_raw_home" 2>/dev/null && pwd -P) || { _LOOP_HOME_ERR="cannot resolve XXN_LOOP_HOME"; return 1; }
        [ "$_LOOP_HOME_REAL" != "/" ] && _LOOP_HOME_REAL=${_LOOP_HOME_REAL%/}
    fi
    return 0
}

check_dir_clean() {
    _DIR_FAIL_REASON=""
    if [ -n "$_PWD_REAL" ] && { [ "$1" = "$_PWD_REAL" ] || [ "$1" = "${PWD:-}" ]; }; then return 0; fi
    init_loop_home || { _DIR_FAIL_REASON=$_LOOP_HOME_ERR; return 1; }
    if [ "$1" = "." ]; then _d=$(pwd -P 2>/dev/null) || { _DIR_FAIL_REASON="cannot resolve pwd"; return 1; }
    else _d=$(CDPATH='' cd -P -- "$1" 2>/dev/null && pwd -P) || { _DIR_FAIL_REASON="cannot resolve dir"; return 1; }; fi
    [ "$_d" != "/" ] && _d=${_d%/}
    _d_orig=$_d
    if [ -n "$_LOOP_HOME_REAL" ]; then
        case "$_d" in "$_LOOP_HOME_REAL"|"${_LOOP_HOME_REAL%/}"/*) _DIR_FAIL_REASON="inside Loop home"; return 1 ;; esac
    fi
    while :; do
        [ -n "$_LOOP_HOME_REAL" ] && [ "$_d" -ef "$_LOOP_HOME_REAL" ] 2>/dev/null && { _DIR_FAIL_REASON="inside Loop home"; return 1; }
        _dg="${_d%/}/.git"
        if [ ! -d "$_dg" ] && { [ -e "$_dg" ] || [ -L "$_dg" ]; }; then
            [ -f "$_dg" ] && [ -r "$_dg" ] || { _DIR_FAIL_REASON="unreadable .git file"; return 1; }
            _gl=""
            IFS= read -r _gl < "$_dg" 2>/dev/null || [ -n "$_gl" ] || { _DIR_FAIL_REASON="empty .git file"; return 1; }
            [ -n "$BOM" ] || BOM=$(printf '\357\273\277')
            _gl=${_gl%"$CR"}; _gl=${_gl#"$BOM"}
            while :; do case "$_gl" in " "*|"$TAB"*) _gl=${_gl#?} ;; *) break ;; esac; done
            case "$_gl" in gitdir:*) _gd=${_gl#gitdir:} ;; *) _DIR_FAIL_REASON="invalid .git gitdir"; return 1 ;; esac
            while :; do case "$_gd" in " "*|"$TAB"*) _gd=${_gd#?} ;; *) break ;; esac; done
            while :; do case "$_gd" in *" "|*"$TAB") _gd=${_gd%?} ;; *) break ;; esac; done
            [ -n "$_gd" ] || { _DIR_FAIL_REASON="empty .git gitdir"; return 1; }
            case "$_gd" in /*) ;; *) _gd="${_d%/}/$_gd" ;; esac
            [ -d "$_gd" ] && [ -x "$_gd" ] || { _DIR_FAIL_REASON="unresolvable .git gitdir"; return 1; }
            if [ -e "$_gd/xxn-loop.json" ] || [ -L "$_gd/xxn-loop.json" ]; then
                _DIR_FAIL_REASON="claimed worktree marker"; return 1
            fi
        fi
        [ "$_d" = "/" ] && break
        _p=${_d%/*}; _d=${_p:-/}
    done
    [ "$1" = "." ] && _PWD_REAL=$_d_orig
    return 0
}

read_stdin_bounded() {
    [ "$_STDIN_READ" -eq 1 ] && return 0
    if [ -t 0 ]; then _STDIN_READ=1; _RAW_IN=""; return 0; fi
    [ -n "$_DD_BIN" ] && [ -n "$_TR_BIN" ] && [ -n "$_CAT_BIN" ] && [ -n "$_WC_BIN" ] && ensure_tmp_dir || return 1
    _in_file="$_tmp_dir/in"; _in_to="$_tmp_dir/in.to"; _in_done="$_tmp_dir/in.done"; exec 3<&0
    # Keep one output offset: reopening with >> lets uutils dd truncate at offset zero on EOF.
    (
        _n=0
        while [ "$_n" -lt 65537 ]; do
            "$_DD_BIN" bs=$((65537 - _n)) count=1 2>/dev/null || exit 1
            "$_WC_BIN" -c < "$_in_file" >"$_tmp_dir/size" || exit 1
            read -r _size <"$_tmp_dir/size" || exit 1
            [ "$_size" -gt "$_n" ] || break; _n=$_size
        done
    ) <&3 >"$_in_file" &
    _rp=$!; exec 3<&-; _rwp=""
    if [ -n "$_SLEEP_BIN" ]; then
        (
            _sp=""; trap '[ -n "$_sp" ] && kill -TERM "$_sp" 2>/dev/null || true; exit 0' TERM INT HUP
            [ -f "$_in_done" ] && exit 0
            "$_SLEEP_BIN" "$HOOK_TIMEOUT_SECONDS" </dev/null >/dev/null 2>&1 &
            _sp=$!; [ -f "$_in_done" ] && { kill -TERM "$_sp" 2>/dev/null || true; exit 0; }
            wait "$_sp" 2>/dev/null || exit 0
            [ -f "$_in_done" ] && exit 0; : >"$_in_to" 2>/dev/null || true
            kill_tree "$_rp" KILL
        ) </dev/null >/dev/null 2>&1 &
        _rwp=$!
    fi
    _read_rc=0; wait "$_rp" 2>/dev/null || _read_rc=$?
    : >"$_in_done" 2>/dev/null || true; if [ -n "$_rwp" ]; then kill -TERM "$_rwp" 2>/dev/null || true; wait "$_rwp" 2>/dev/null || true; fi
    [ -f "$_in_to" ] && _STDIN_TO=1
    [ "$_read_rc" -eq 0 ] || [ "$_STDIN_TO" -eq 1 ] || emit_fail_closed "$REQ_PROTO" "stdin read failed"
    _STDIN_READ=1; LC_ALL=C
    if [ "$_STDIN_TO" -eq 1 ]; then _sz=$("$_WC_BIN" -c < "$_in_file") || emit_fail_closed "$REQ_PROTO" "stdin size failed"
    else read -r _sz <"$_tmp_dir/size" || emit_fail_closed "$REQ_PROTO" "stdin size failed"; fi
    [ "$_sz" -gt 65536 ] && _STDIN_OVER=1
    _view=$( (LC_ALL=C "$_TR_BIN" -d '\000' <"$_in_file" && printf .) | LC_ALL=C "$_AWK_BIN" -F '"' '
        {OFS=FS; n+=length($0)+1
         if (length($0)>512 && $0 !~ /session_root|\\u|\\"(cwd|Cwd|workdir|working_directory|workspacePaths)\\"/)
             gsub(/"(CommandLine|commandLine|command_line|command|cmd)"[[:space:]]*:[[:space:]]*"([^"\\]|\\.)*"/, index($0,"\"CommandLine\"") ? "\"CommandLine\":\"\"" : "\"command\":\"\"")
         for (i=2; i<NF; i+=2)
             if (length($i)>512 && $(i-1) ~ /:[[:space:]]*$/ && $i !~ /^\/|[\\}]|session_root/) $i="#"
         print}
        END {print n-2}') || emit_fail_closed "$REQ_PROTO" "scope scan failed"
    [ "${_view##*"$LF"}" -eq "$_sz" ] || _STDIN_NUL=1
    _RAW_IN=${_view%"$LF"*}; _RAW_IN=${_RAW_IN%.}
    return 0
}

infer_proto() {
    if [ "$REQ_PROTO" != "auto" ]; then RESOLVED_PROTO=$REQ_PROTO; return 0; fi
    if [ "$HAS_JSON" -eq 1 ] || [ "$USE_STDIN" -eq 0 ]; then RESOLVED_PROTO="cli"; return 0; fi
    case "$_RAW_IN" in
        *'"toolCall"'*|*'"hookEventName"'*|*'"conversationId"'*|*'"workspacePaths"'*|*'"CommandLine"'*)
            RESOLVED_PROTO="decision-json"; return 0 ;;
        *'"hook_event_name"'*|*'"tool_name"'*)
            RESOLVED_PROTO="exit-code"; return 0 ;;
    esac
    if [ "$1" -eq 1 ]; then RESOLVED_PROTO="cli"; else RESOLVED_PROTO="exit-code"; fi
}

trim_lws() {
    while :; do case "$_s" in " "*|"$TAB"*|"$CR"*|"$LF"*) _s=${_s#?} ;; *) break ;; esac; done
}

# Read only the first field. A longest-suffix glob retries the entire payload at every byte.
read_path_value() {
    IFS='"' read -r _val _rest <<EOF_VALUE
$_s
EOF_VALUE
    case "$_s" in "$_val"'"'*) return 0 ;; *) return 1 ;; esac
}

inspect_payload_fast() {
    if [ "$_PAYLOAD_INSPECTED" -eq 1 ]; then
        [ "$_need_py" -eq 0 ] && [ "$_PAYLOAD_MANAGED" -eq 0 ] && [ "$_PAYLOAD_UNCERTAIN" -eq 0 ]
        return $?
    fi
    _PAYLOAD_INSPECTED=1; _need_py=0; _exp_clean=0; _exp_bad=0; _wp_managed=0; _cwd_count=0; _cwd_maybe_nested=0; _fail_reason=$_DIR_FAIL_REASON; _wp_reason=""
    case "$_RAW_IN" in *'session_root'*) _need_py=1; _PAYLOAD_MANAGED=1; _SCOPE_SIGNAL=1; _fail_reason="stdin session_root" ;; esac
    case "$_RAW_IN" in *'\u'*|*'\"cwd\"'*|*'\"Cwd\"'*|*'\"workdir\"'*|*'\"working_directory\"'*|*'\"workspacePaths\"'*) _need_py=1; _exp_bad=1; _SCOPE_SIGNAL=1 ;; esac
    case "$_RAW_IN" in *'"tool_input"'*'"toolCall"'*|*'"toolCall"'*'"tool_input"'*) _need_py=1 ;; esac
    for _k in '"cwd"' '"Cwd"' '"workdir"' '"working_directory"'; do
        _scan=$_RAW_IN; while :; do
            case "$_scan" in *"$_k"*) ;; *) break ;; esac
            _s=${_scan#*"$_k"}; _scan=$_s; trim_lws
            case "$_s" in :*) _s=${_s#:}; _SCOPE_SIGNAL=1 ;; *) continue ;; esac
            trim_lws
            case "$_s" in
                null|null,*|null\}*|null" "*|null"$TAB"*|null"$CR"*|null"$LF"*) continue ;;
                '"'*) _s=${_s#'"'} ;;
                *) _need_py=1; _exp_bad=1; continue ;;
            esac
            read_path_value || { _need_py=1; _exp_bad=1; continue; }
            case "$_val" in
                ""|*'\'*|*"$LF"*|*"$CR"*|*"$TAB"*|" "*|*" ") _need_py=1; _exp_bad=1; continue ;;
                /*) ;;
                *) _need_py=1; _exp_bad=1; continue ;;
            esac
            [ -d "$_val" ] || { _need_py=1; _exp_bad=1; continue; }
            if [ "$_k" = '"cwd"' ]; then
                _cwd_count=$((_cwd_count + 1)); _cwd_val=$_val
                case "$_RAW_IN" in *'"tool_input"'*'"cwd"'*|*'"toolCall"'*'"cwd"'*)
                    case "${_s#*\"}" in *'}'*'}'*) _cwd_maybe_nested=1 ;; esac ;;
                esac
            else _alias_val=$_val; fi
            if check_dir_clean "$_val"; then _exp_clean=$((_exp_clean + 1))
            else _need_py=1; _PAYLOAD_MANAGED=1; _exp_bad=1; [ -z "$_fail_reason" ] && _fail_reason=$_DIR_FAIL_REASON; fi
        done
    done
    case "$_exp_clean:$_cwd_count:$_cwd_maybe_nested" in
        0:*|1:*|2:1:0) ;;
        2:1:1) [ "$_cwd_val" = "$_alias_val" ] || { _need_py=1; _exp_bad=1; } ;;
        *) _need_py=1; _exp_bad=1 ;;
    esac
    _scan=$_RAW_IN; while :; do
        case "$_scan" in *'"workspacePaths"'*) ;; *) break ;; esac
        _s=${_scan#*'"workspacePaths"'}; _scan=$_s; trim_lws
        case "$_s" in :*) _s=${_s#:}; _SCOPE_SIGNAL=1 ;; *) continue ;; esac
        trim_lws
        case "$_s" in
            null|null,*|null\}*|null" "*|null"$TAB"*|null"$CR"*|null"$LF"*) continue ;;
            '['*) _s=${_s#'['} ;;
            *) _need_py=1; _WP_UNCERTAIN=1; continue ;;
        esac
        _wp_expect=0
        while :; do
            trim_lws
            case "$_s" in
                ']'*) [ "$_wp_expect" -eq 1 ] && { _need_py=1; _WP_UNCERTAIN=1; }; break ;;
                '"'*) _s=${_s#'"'}; _wp_expect=0 ;;
                *) _need_py=1; _WP_UNCERTAIN=1; break ;;
            esac
            read_path_value || { _need_py=1; _WP_UNCERTAIN=1; break; }
            _s=${_s#*'"'}
            case "$_val" in
                ""|*'\'*|*"$LF"*|*"$CR"*|*"$TAB"*|" "*|*" ") _need_py=1; _WP_UNCERTAIN=1 ;;
                /*) if [ ! -d "$_val" ]; then _need_py=1; _WP_UNCERTAIN=1
                    elif ! check_dir_clean "$_val"; then _need_py=1; _wp_managed=1; [ -z "$_wp_reason" ] && _wp_reason=$_DIR_FAIL_REASON; fi ;;
                *) _need_py=1; _WP_UNCERTAIN=1 ;;
            esac
            trim_lws
            case "$_s" in ','*) _s=${_s#','}; _wp_expect=1 ;; ']'*) break ;; *) _need_py=1; _WP_UNCERTAIN=1; break ;; esac
        done
    done
    [ "$_exp_bad" -eq 1 ] && _PAYLOAD_UNCERTAIN=1
    if [ "$_STDIN_TO" -eq 1 ] || [ "$_STDIN_OVER" -eq 1 ] || [ "$_exp_clean" -eq 0 ] || [ "$_exp_bad" -eq 1 ] || [ "$_PAYLOAD_MANAGED" -eq 1 ]; then
        [ "$_wp_managed" -eq 1 ] && { _PAYLOAD_MANAGED=1; [ -z "$_fail_reason" ] && _fail_reason=$_wp_reason; }
        [ "$_WP_UNCERTAIN" -eq 1 ] && _PAYLOAD_UNCERTAIN=1
    fi
    [ -n "$_fail_reason" ] && _DIR_FAIL_REASON=$_fail_reason
    [ "$_need_py" -eq 0 ] && [ "$_PAYLOAD_MANAGED" -eq 0 ] && [ "$_PAYLOAD_UNCERTAIN" -eq 0 ]
}

fallback_decide() {
    _fb_reason=$1; _fb_no_stdin=${2:-0}
    if [ "$_PWD_CHECKED" -eq 0 ]; then _PWD_CHECKED=1; check_dir_clean "." || _PWD_MANAGED=1; fi
    if [ "$USE_STDIN" -eq 1 ] && [ "$_fb_no_stdin" -eq 0 ] && [ "$_STDIN_READ" -eq 0 ]; then
        read_stdin_bounded || { _PAYLOAD_UNCERTAIN=1; [ -z "$_DIR_FAIL_REASON" ] && _DIR_FAIL_REASON="cannot read stdin"; }
    fi
    if [ "$_STDIN_READ" -eq 1 ]; then
        if [ "$_STDIN_OVER" -eq 1 ] || [ "$_STDIN_NUL" -eq 1 ]; then
            _PAYLOAD_UNCERTAIN=1; [ -z "$_DIR_FAIL_REASON" ] && _DIR_FAIL_REASON="stdin oversized or NUL"
        fi
        [ "$_STDIN_NUL" -eq 0 ] && [ -n "$_RAW_IN" ] && { inspect_payload_fast || true; }
        if [ "$_STDIN_TO" -eq 1 ] && [ "$_SCOPE_SIGNAL" -eq 1 ]; then
            _PAYLOAD_UNCERTAIN=1; [ -z "$_DIR_FAIL_REASON" ] && _DIR_FAIL_REASON="incomplete stdin with scope signal"
        fi
    fi
    infer_proto 0; _fb_proto=$RESOLVED_PROTO
    if [ "$HAS_SESSION_ROOT" -eq 1 ] || [ "$HAS_REQUIRE_SR" -eq 1 ] || [ "${XXN_LOOP_SESSION_ROOT+x}" = "x" ]; then
        emit_fail_closed "$_fb_proto" "$_fb_reason (explicit session root)"
    fi
    if [ "$_PWD_MANAGED" -eq 1 ] || [ "$_PAYLOAD_MANAGED" -eq 1 ] || [ "$_PAYLOAD_UNCERTAIN" -eq 1 ]; then
        emit_fail_closed "$_fb_proto" "$_fb_reason (${_DIR_FAIL_REASON:-managed or uncertain workspace})"
    fi
    emit_allow "$_fb_proto"
}

[ "$TIMEOUT_INVALID" -eq 1 ] && fallback_decide "invalid XXN_LOOP_GUARD_TIMEOUT_SECONDS" 0

_saved_lc=${LC_ALL-}; _had_lc=${LC_ALL+x}
# 2. Fast-path: (1) pwd -> (2) bounded stdin -> (3) payload dirs, before locating `loop`.
if [ "$USE_STDIN" -eq 1 ] && [ "$HAS_PRINT_PATHS" -eq 0 ] && [ "$HAS_SESSION_ROOT" -eq 0 ] && [ "$HAS_REQUIRE_SR" -eq 0 ] && [ "${XXN_LOOP_SESSION_ROOT+x}" != "x" ]; then
    _PWD_CHECKED=1
    if ! check_dir_clean "."; then
        _PWD_MANAGED=1
    elif ! read_stdin_bounded; then
        _PAYLOAD_UNCERTAIN=1; [ -z "$_DIR_FAIL_REASON" ] && _DIR_FAIL_REASON="cannot read stdin"
    else
        if [ "$_STDIN_TO" -eq 1 ]; then
            [ "$_STDIN_NUL" -eq 0 ] && [ -n "$_RAW_IN" ] && { inspect_payload_fast || true; }
            if [ "$_STDIN_OVER" -eq 1 ] || [ "$_STDIN_NUL" -eq 1 ] || [ "$_PAYLOAD_MANAGED" -eq 1 ] || [ "$_PAYLOAD_UNCERTAIN" -eq 1 ] || [ "$_SCOPE_SIGNAL" -eq 1 ]; then
                fallback_decide "stdin timed out (${HOOK_TIMEOUT_SECONDS}s)" 1
            fi
            infer_proto 0; emit_allow "$RESOLVED_PROTO"
        fi
        if [ "$_STDIN_OVER" -eq 0 ] && [ "$_STDIN_NUL" -eq 0 ] && inspect_payload_fast; then
            infer_proto 1; emit_allow "$RESOLVED_PROTO"
        fi
    fi
fi

if [ "$_had_lc" = x ]; then LC_ALL=$_saved_lc; else unset LC_ALL; fi
# 3. Locate `loop` executable (XXN_LOOP_BIN > PATH > sibling repo .venv).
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
    _total=$#; _idx=0
    while [ "$_idx" -lt "$_total" ]; do
        _cur=$1; shift
        if [ "$_idx" -eq "$_opt_count" ]; then set -- "$@" -- "$_cur"; else set -- "$@" "$_cur"; fi
        _idx=$((_idx + 1))
    done
fi
[ "$HAS_PRINT_PATHS" -eq 0 ] && [ "$HAS_SHELL" -eq 0 ] && set -- --shell posix "$@"
if [ "$USE_STDIN" -eq 1 ] && [ "$HAS_STDIN_JSON" -eq 0 ]; then set -- --stdin-json "$@"
elif [ "$USE_ENV_CMD" -eq 1 ]; then set -- "$@" -- "$XXN_LOOP_GUARD_COMMAND"; fi
set -- guard "$@"

# 5. Supervised execution with buffered stdout/stderr and outer process-tree timeout.
ensure_tmp_dir || fallback_decide "cannot allocate temp buffers for loop guard" 0
_tmp_out="$_tmp_dir/out"
_tmp_err="$_tmp_dir/err"
_tmp_to="$_tmp_dir/to"; _tmp_done="$_tmp_dir/done"

if [ "$USE_STDIN" -eq 1 ] && [ "$_STDIN_READ" -eq 1 ]; then
    if [ "$_STDIN_OVER" -eq 1 ]; then
        exec 3<&0
        ( "$_CAT_BIN" "$_tmp_dir/in" - <&3 | XXN_LOOP_GUARD_HARD_DEADLINE=1 "$LOOP_BIN" "$@" ) >"$_tmp_out" 2>"$_tmp_err" &
        _child_pid=$!
        exec 3<&-
    elif [ -f "$_tmp_dir/in" ]; then
        XXN_LOOP_GUARD_HARD_DEADLINE=1 "$LOOP_BIN" "$@" <"$_tmp_dir/in" >"$_tmp_out" 2>"$_tmp_err" &
        _child_pid=$!
    else
        XXN_LOOP_GUARD_HARD_DEADLINE=1 "$LOOP_BIN" "$@" </dev/null >"$_tmp_out" 2>"$_tmp_err" &
        _child_pid=$!
    fi
elif [ "$USE_STDIN" -eq 1 ]; then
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
        _slp_pid=""; trap '[ -n "$_slp_pid" ] && kill -TERM "$_slp_pid" 2>/dev/null || true; exit 0' TERM INT HUP
        [ -f "$_tmp_done" ] && exit 0
        "$_SLEEP_BIN" "$HOOK_TIMEOUT_SECONDS" </dev/null >/dev/null 2>&1 &
        _slp_pid=$!; [ -f "$_tmp_done" ] && { kill -TERM "$_slp_pid" 2>/dev/null || true; exit 0; }
        wait "$_slp_pid" 2>/dev/null || exit 0
        [ -f "$_tmp_done" ] && exit 0; collect_tree_pids "$_child_pid"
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
wait "$_child_pid" 2>/dev/null || _rc=$?
_child_pid=""
: >"$_tmp_done" 2>/dev/null || true
if [ -n "$_wd_pid" ]; then kill_tree "$_wd_pid" TERM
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
        _cleanup_run_tmp; exit 0
    fi
    _cleanup_run_tmp; fallback_decide "loop guard failed (rc=$_rc)" 1
fi

if [ "$REQ_PROTO" = "exit-code" ]; then
    [ "$_rc" -eq 0 ] && { _cleanup_run_tmp; exit 0; }
    if [ "$_rc" -eq 2 ]; then
        [ -n "$_CAT_BIN" ] && [ -s "$_tmp_err" ] && "$_CAT_BIN" "$_tmp_err" >&2
        _cleanup_run_tmp; exit 2
    fi
    _cleanup_run_tmp; fallback_decide "loop guard exited unexpectedly (rc=$_rc)" 1
fi

if [ "$_rc" -eq 0 ] || [ "$_rc" -eq 2 ]; then
    [ -n "$_CAT_BIN" ] && [ -s "$_tmp_out" ] && "$_CAT_BIN" "$_tmp_out"
    [ -n "$_CAT_BIN" ] && [ -s "$_tmp_err" ] && "$_CAT_BIN" "$_tmp_err" >&2
    _cleanup_run_tmp; exit "$_rc"
fi
_cleanup_run_tmp; fallback_decide "loop guard exited unexpectedly (rc=$_rc)" 1
