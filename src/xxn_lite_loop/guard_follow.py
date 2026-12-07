"""Follow-session (`跟进`) five-nos (`五不红线`) read-only guard checks for `loop guard`.

Two-layer security boundary (honest contract):
- True data/environment isolation is enforced by the project's read-only database
  accounts, read-only replicas, and read-only troubleshooting entrypoints.
- This hook layer operates strictly on `guard.py`'s already-unwrapped tokens to:
  1) block filesystem mutators, write redirections, and in-place edits;
  2) allowlist read-only subcommands (incl. two-word subcommands) for `kubectl`,
     `helm`, `docker`, and `podman` while blocking mutating subcommands;
  3) statically catch explicit write verbs on database/env query CLIs to prevent
     accidental writes without rewriting a general shell lexer or chasing contrived
     obfuscation.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence

from .guard_shell import (
    _SHELL_WORD_BREAKS,
    ShellDialect,
    ShellSyntaxAmbiguousError,
    _scan_backtick_body,
    _scan_paren_body,
    get_shell_dialect,
    step_shell_atom,
)

FOLLOW_FS_WRITE_EXES = frozenset({
    "touch", "rm", "rmdir", "mv", "cp", "mkdir", "chmod", "chown", "chgrp",
    "ln", "dd", "truncate", "tee", "install", "mktemp",
    "set-content", "add-content", "out-file", "new-item", "remove-item",
    "move-item", "copy-item", "clear-content", "rename-item",
})


def _read_redir_target(seg: str, pos: int, dialect: ShellDialect) -> tuple[str, int]:
    n = len(seg)
    while pos < n and seg[pos] in (" ", "\t"):
        pos += 1
    buf: list[str] = []
    quote: str | None = None
    while pos < n:
        ch = seg[pos]
        if quote is None and ch in _SHELL_WORD_BREAKS:
            break
        stepped = step_shell_atom(seg, pos, quote, dialect)
        if stepped is not None:
            pos, quote, piece = stepped
            if piece:
                buf.append(piece)
            continue
        buf.append(ch)
        pos += 1
    if quote is not None:
        raise ShellSyntaxAmbiguousError("重定向目标包含未闭合引号")
    return "".join(buf), pos


def _is_safe_null_target(target: str, dialect: ShellDialect) -> bool:
    if not target:
        return False
    low = target.lower()
    if low in dialect.null_sinks:
        return True
    return dialect.windows_path_aware and os.name == "nt" and low in {"nul", "nul:"}


def find_write_redirection(seg: str, shell: str = "auto") -> str | None:
    """Detect unquoted shell output redirections (`>`, `>>`, `>|`, `<>`, `&>`, `1>`, `2>`) except null sinks and fd dups."""
    d = get_shell_dialect(shell)
    quote: str | None = None
    i, n = 0, len(seg)
    word_start = 0
    while i < n:
        ch = seg[i]
        if quote is None and d.backslash_escape and ch == "\\" and i + 1 < n:
            if i == word_start and seg[i + 1] == "\n":
                word_start = i + 2
            i += 2
            continue
        if quote is None and d.backtick_escape and ch == "`" and i + 1 < n:
            i += 2
            continue
        if quote is None and d.caret_escape and ch == "^" and i + 1 < n and seg[i + 1] in (">", "<"):
            i += 2
            continue
        if quote != "'" and ch == "$" and i + 1 < n and seg[i + 1] == "(":
            end = _scan_paren_body(seg, i + 2, d)
            if end is None:
                raise ShellSyntaxAmbiguousError("未闭合的 $(...) 命令替换")
            i = end + 1
            continue
        if quote != "'" and d.backtick_subst and ch == "`":
            parsed = _scan_backtick_body(seg, i + 1, in_double_quotes=quote == '"')
            if parsed is None:
                raise ShellSyntaxAmbiguousError("未闭合的反引号命令替换")
            i = parsed[1] + 1
            continue
        stepped = step_shell_atom(seg, i, quote, d, word_start=word_start)
        if stepped is not None:
            i, quote, _ = stepped
            continue
        if ch == "#" and d.hash_comment and i == word_start:
            nl = seg.find("\n", i)
            if nl < 0:
                break
            i = nl
            continue
        if ch in _SHELL_WORD_BREAKS:
            word_start = i + 1

        op: str | None = None
        op_end = i
        if ch == "<":
            if i + 1 < n and seg[i + 1] == ">":
                op, op_end = "<>", i + 2
            elif i + 1 < n and seg[i + 1] == "<":
                i += 3 if (i + 2 < n and seg[i + 2] == "<") else 2
                continue
            else:
                i += 1
                continue
        elif ch == "&" and i + 1 < n and seg[i + 1] == ">":
            if i + 2 < n and seg[i + 2] == ">":
                op, op_end = "&>>", i + 3
            else:
                op, op_end = "&>", i + 2
        elif ch == ">":
            if i + 1 < n and seg[i + 1] == ">":
                op, op_end = ">>", i + 2
            elif i + 1 < n and seg[i + 1] == "|":
                op, op_end = ">|", i + 2
            elif i + 1 < n and seg[i + 1] == "&":
                op, op_end = ">&", i + 2
            else:
                op, op_end = ">", i + 1

        if op is not None:
            target, next_i = _read_redir_target(seg, op_end, d)
            if op == ">&" and (target == "-" or target.isdigit()):
                i = next_i
                continue
            if _is_safe_null_target(target, d):
                i = next_i
                continue
            return f"{op} {target}".strip()
        i += 1
    if quote is not None:
        raise ShellSyntaxAmbiguousError("命令包含未闭合引号")
    return None


def is_inplace_sed_or_perl(exe: str, args: Sequence[str]) -> bool:
    """Return True if `sed` or `perl` is invoked with `-i` / `--in-place`."""
    if exe == "sed":
        val_long = {"--expression", "--file"}
        val_short = {"e", "f"}
        i, n = 0, len(args)
        while i < n:
            tok = args[i]
            if tok == "--":
                break
            if tok == "--in-place" or tok.startswith("--in-place="):
                return True
            if tok in val_long:
                i += 2 if i + 1 < n else 1
                continue
            if any(tok.startswith(f"{o}=") for o in val_long):
                i += 1
                continue
            if tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
                consumed_next = False
                for ci, ch in enumerate(tok[1:], start=1):
                    if ch == "i":
                        return True
                    if ch in val_short:
                        if ci == len(tok) - 1 and i + 1 < n:
                            consumed_next = True
                        break
                i += 2 if consumed_next else 1
                continue
            i += 1
        return False

    if exe == "perl":
        val_short = {"e", "E", "I", "M", "m", "F", "x", "d", "D"}
        i, n = 0, len(args)
        while i < n:
            tok = args[i]
            if tok == "--":
                break
            if tok == "--in-place" or tok.startswith("--in-place="):
                return True
            if not tok.startswith("-") or tok == "-":
                break
            if tok.startswith("--"):
                i += 1
                continue
            consumed_next = False
            ci = 1
            while ci < len(tok):
                ch = tok[ci]
                if ch == "i":
                    return True
                if ch == "0":
                    ci += 1
                    while ci < len(tok) and tok[ci] in "01234567":
                        ci += 1
                    continue
                if ch in val_short:
                    if ci == len(tok) - 1 and i + 1 < n:
                        consumed_next = True
                    break
                ci += 1
            i += 2 if consumed_next else 1
        return False

    return False


def is_readonly_patch(args: Sequence[str]) -> bool:
    """Return True if `patch` runs strictly in `--dry-run`/`--check`/`-C` mode without writing output/reject files."""
    has_dry_run = False
    val_short = {"p", "d", "i", "F", "B", "Y", "z", "V", "g", "D"}
    val_long = {
        "--strip", "--directory", "--input", "--fuzz", "--prefix", "--basename-prefix",
        "--suffix", "--version-control", "--get", "--ifdef", "--quoting-style", "--reject-format",
    }
    i, n = 0, len(args)
    while i < n:
        tok = args[i]
        if tok == "--":
            break
        if tok in {"--dry-run", "--check"}:
            has_dry_run = True
            i += 1
            continue
        if tok in {"-o", "--output", "-r", "--reject-file"}:
            target = args[i + 1] if i + 1 < n else ""
            if target != "/dev/null":
                return False
            i += 2 if i + 1 < n else 1
            continue
        if tok.startswith("--output=") or tok.startswith("--reject-file="):
            if tok.partition("=")[2] != "/dev/null":
                return False
            i += 1
            continue
        if tok in val_long:
            i += 2 if i + 1 < n else 1
            continue
        if any(tok.startswith(f"{o}=") for o in val_long):
            i += 1
            continue
        if tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
            consumed_next = False
            for ci, ch in enumerate(tok[1:], start=1):
                if ch == "C":
                    has_dry_run = True
                elif ch in {"o", "r"}:
                    attached = tok[ci + 1 :]
                    target = attached if attached else (args[i + 1] if i + 1 < n else "")
                    if target != "/dev/null":
                        return False
                    if not attached and i + 1 < n:
                        consumed_next = True
                    break
                elif ch in val_short:
                    if ci == len(tok) - 1 and i + 1 < n:
                        consumed_next = True
                    break
            i += 2 if consumed_next else 1
            continue
        i += 1
    return has_dry_run


# ---------------------------------------------------------------------------
# Container / Kubernetes / Helm read-only subcommand allowlists (fail-closed)
# ---------------------------------------------------------------------------

_FOLLOW_ENV_HINT = (
    "跟进会话严守五不红线（只读、不写代码、不改环境数据、不改计划、不私自承诺），"
    "仅允许只读排查子命令；真实隔离由工程只读账号/只读从库/只读排查入口兜底"
)

_KUBECTL_VALUE_LONG = frozenset({
    "--as", "--as-group", "--as-uid", "--cache-dir", "--certificate-authority",
    "--client-certificate", "--client-key", "--cluster", "--context",
    "--kubeconfig", "--log-backtrace-at", "--log-dir", "--log-file",
    "--log-file-max-size", "--log-flush-frequency", "--namespace", "--password",
    "--profile", "--profile-output", "--request-timeout", "--server",
    "--tls-server-name", "--token", "--user", "--username", "--v", "--vmodule",
})
_KUBECTL_VALUE_SHORT = frozenset({"-n", "-s", "-v"})
_KUBECTL_FILE_WRITE_FLAGS = frozenset({"--profile-output", "--log-file", "--log-dir"})
_KUBECTL_READONLY_SINGLE = frozenset({
    "get", "describe", "logs", "top", "explain",
    "api-resources", "api-versions", "version", "events", "diff", "help",
})
_KUBECTL_READONLY_TWO_WORD: Mapping[str, frozenset[str]] = {
    "rollout": frozenset({"status", "history"}),
    "config": frozenset({"view", "get-contexts", "current-context", "get-clusters", "get-users"}),
    "auth": frozenset({"can-i", "whoami"}),
}

_HELM_VALUE_LONG = frozenset({
    "--namespace", "--kubeconfig", "--kube-context", "--kube-apiserver",
    "--kube-as-user", "--kube-as-group", "--kube-ca-file", "--kube-token",
    "--kube-tls-server-name", "--registry-config", "--repository-cache",
    "--repository-config", "--burst-limit", "--qps", "--content-cache",
})
_HELM_VALUE_SHORT = frozenset({"-n"})
_HELM_READONLY_SINGLE = frozenset({
    "list", "ls", "status", "history", "version", "env", "help", "lint", "verify", "template",
})
_HELM_READONLY_TWO_WORD: Mapping[str, frozenset[str]] = {
    "get": frozenset({"all", "hooks", "manifest", "metadata", "notes", "values"}),
    "show": frozenset({"all", "chart", "crds", "readme", "values"}),
    "inspect": frozenset({"all", "chart", "crds", "readme", "values"}),
    "search": frozenset({"hub", "repo"}),
    "repo": frozenset({"list", "ls"}),
    "plugin": frozenset({"list", "ls"}),
    "dependency": frozenset({"list", "ls"}),
    "dep": frozenset({"list", "ls"}),
}

_CONTAINER_VALUE_LONG = frozenset({
    "--host", "--context", "--config", "--log-level", "--tlscacert", "--tlscert",
    "--tlskey", "--connection", "--url", "--identity", "--root", "--runroot",
    "--runtime", "--storage-driver", "--storage-opt", "--cgroup-manager",
    "--events-backend", "--tmpdir", "--network-cmd-path", "--conmon",
    "--hooks-dir", "--module", "--ssh", "--log-driver", "--machine",
})
_CONTAINER_VALUE_SHORT = frozenset({"-H", "-c", "-l", "-u"})
_CONTAINER_READONLY_SINGLE = frozenset({
    "ps", "logs", "inspect", "images", "stats", "top", "port",
    "diff", "events", "history", "info", "version", "search", "help",
})
_CONTAINER_READONLY_TWO_WORD: Mapping[str, frozenset[str]] = {
    "container": frozenset({"ls", "list", "ps", "inspect", "logs", "stats", "top", "port", "diff"}),
    "image": frozenset({"ls", "list", "inspect", "history"}),
    "volume": frozenset({"ls", "list", "inspect"}),
    "network": frozenset({"ls", "list", "inspect"}),
    "system": frozenset({"info", "df", "events"}),
    "context": frozenset({"ls", "list", "inspect", "show"}),
    "pod": frozenset({"ps", "ls", "list", "inspect", "logs", "stats", "top"}),
    "manifest": frozenset({"inspect"}),
    "service": frozenset({"ls", "list", "ps", "inspect", "logs"}),
    "stack": frozenset({"ls", "list", "ps", "services"}),
    "node": frozenset({"ls", "list", "ps", "inspect"}),
}
_COMPOSE_VALUE_LONG = frozenset({
    "--file", "--project-name", "--project-directory", "--env-file",
    "--profile", "--ansi", "--progress", "--parallel",
})
_COMPOSE_VALUE_SHORT = frozenset({"-f", "-p"})
_COMPOSE_READONLY_SUBCMDS = frozenset({
    "ps", "logs", "config", "images", "ls", "top", "port", "version", "events", "help",
})


def _find_flag_before_ddash(
    args: Sequence[str],
    *,
    long_flags: frozenset[str] = frozenset(),
    short_flags: frozenset[str] = frozenset(),
) -> str | None:
    for tok in args:
        if tok == "--":
            break
        if tok in long_flags or tok in short_flags:
            return tok
        for lf in long_flags:
            if tok.startswith(f"{lf}="):
                return lf
        for sf in short_flags:
            if len(tok) > 2 and tok.startswith(sf) and not tok.startswith("--"):
                return sf
    return None


def _next_positional(
    args: Sequence[str],
    start: int,
    *,
    value_long: frozenset[str],
    value_short: frozenset[str],
) -> tuple[str | None, int]:
    """Advance past global options to the next positional subcommand token."""
    i, n = start, len(args)
    while i < n:
        tok = args[i]
        if tok == "--":
            if i + 1 < n:
                return args[i + 1].lower(), i + 2
            return None, n
        if tok in value_long or tok in value_short:
            i += 2 if i + 1 < n else 1
            continue
        if any(tok.startswith(f"{lf}=") for lf in value_long):
            i += 1
            continue
        if len(tok) > 2 and not tok.startswith("--") and tok[:2] in value_short:
            i += 1
            continue
        if tok.startswith("-") and tok != "-":
            i += 1
            continue
        return tok.lower(), i + 1
    return None, n


def _is_bare_or_help(args: Sequence[str]) -> bool:
    return all(tok in {"-h", "--help", "-v", "--version"} for tok in args)


def _find_kubectl_profile_flag(args: Sequence[str]) -> str | None:
    """Return `--profile` if kubectl profiling is enabled (any value other than `none`)."""
    i, n = 0, len(args)
    while i < n:
        tok = args[i]
        if tok == "--":
            break
        if tok == "--profile":
            val = args[i + 1].strip().lower() if i + 1 < n else ""
            if val != "none":
                return "--profile"
            i += 2
            continue
        if tok.startswith("--profile="):
            val = tok.partition("=")[2].strip().lower()
            if val != "none":
                return "--profile"
        i += 1
    return None


def _is_bool_flag_enabled(args: Sequence[str], flag_name: str) -> bool:
    """Return True if a long boolean flag appears before `--` with truthy (or bare) value."""
    prefix = f"{flag_name}="
    for tok in args:
        if tok == "--":
            break
        if tok == flag_name:
            return True
        if tok.startswith(prefix):
            val = tok[len(prefix) :].strip().lower()
            if val not in {"false", "0", "no", "off"}:
                return True
    return False


def _evaluate_two_word_subcommand(
    exe_label: str,
    sub1: str,
    args: Sequence[str],
    idx1: int,
    *,
    allowed_subs: frozenset[str],
    value_long: frozenset[str],
    value_short: frozenset[str],
) -> tuple[bool, str, str]:
    sub2, _ = _next_positional(args, idx1, value_long=value_long, value_short=value_short)
    if sub2 is None and _is_bare_or_help(args[idx1:]):
        return True, "放行", ""
    if sub2 in allowed_subs:
        return True, "放行", ""
    shown = f"{sub1} {sub2}".strip() if sub2 else sub1
    return False, f"跟进会话禁止执行变更或非只读 {exe_label} 子命令（{exe_label} {shown}）", _FOLLOW_ENV_HINT


def _evaluate_kubectl(args: Sequence[str]) -> tuple[bool, str, str]:
    bad_flag = _find_flag_before_ddash(args, long_flags=_KUBECTL_FILE_WRITE_FLAGS)
    if bad_flag is None:
        bad_flag = _find_kubectl_profile_flag(args)
    if bad_flag is not None:
        return False, f"跟进会话禁止 kubectl 写文件参数（{bad_flag}）", _FOLLOW_ENV_HINT

    sub1, idx1 = _next_positional(args, 0, value_long=_KUBECTL_VALUE_LONG, value_short=_KUBECTL_VALUE_SHORT)
    if sub1 is None:
        return True, "放行", ""
    if sub1 in _KUBECTL_READONLY_SINGLE:
        return True, "放行", ""
    if sub1 == "cluster-info":
        rest = args[idx1:]
        if _find_flag_before_ddash(rest, long_flags=frozenset({"--output-directory"})) is not None:
            return False, "跟进会话禁止 kubectl cluster-info --output-directory 写本地文件", _FOLLOW_ENV_HINT
        sub2, _ = _next_positional(args, idx1, value_long=_KUBECTL_VALUE_LONG, value_short=_KUBECTL_VALUE_SHORT)
        if sub2 is None or sub2 == "dump":
            return True, "放行", ""
        return False, f"跟进会话禁止执行变更或未知 kubectl 子命令（kubectl cluster-info {sub2}）", _FOLLOW_ENV_HINT
    if sub1 in _KUBECTL_READONLY_TWO_WORD:
        return _evaluate_two_word_subcommand(
            "kubectl",
            sub1,
            args,
            idx1,
            allowed_subs=_KUBECTL_READONLY_TWO_WORD[sub1],
            value_long=_KUBECTL_VALUE_LONG,
            value_short=_KUBECTL_VALUE_SHORT,
        )
    return False, f"跟进会话禁止执行变更或非只读 kubectl 子命令（kubectl {sub1}）", _FOLLOW_ENV_HINT


def _evaluate_helm(args: Sequence[str]) -> tuple[bool, str, str]:
    sub1, idx1 = _next_positional(args, 0, value_long=_HELM_VALUE_LONG, value_short=_HELM_VALUE_SHORT)
    if sub1 is None:
        return True, "放行", ""
    if sub1 in _HELM_READONLY_SINGLE:
        if sub1 == "template":
            rest = args[idx1:]
            if _find_flag_before_ddash(rest, long_flags=frozenset({"--output-dir"})) is not None:
                return False, "跟进会话禁止 helm template --output-dir 写本地文件", _FOLLOW_ENV_HINT
            if _is_bool_flag_enabled(rest, "--dependency-update"):
                return False, "跟进会话禁止 helm template --dependency-update 写入本地 charts/ 或 Chart.lock", _FOLLOW_ENV_HINT
        return True, "放行", ""
    if sub1 in _HELM_READONLY_TWO_WORD:
        return _evaluate_two_word_subcommand(
            "helm",
            sub1,
            args,
            idx1,
            allowed_subs=_HELM_READONLY_TWO_WORD[sub1],
            value_long=_HELM_VALUE_LONG,
            value_short=_HELM_VALUE_SHORT,
        )
    return False, f"跟进会话禁止执行变更或非只读 helm 子命令（helm {sub1}）", _FOLLOW_ENV_HINT


def _evaluate_compose_cli(exe_label: str, args: Sequence[str], start: int = 0) -> tuple[bool, str, str]:
    sub, idx = _next_positional(args, start, value_long=_COMPOSE_VALUE_LONG, value_short=_COMPOSE_VALUE_SHORT)
    if sub is None:
        if _is_bare_or_help(args[start:]):
            return True, "放行", ""
        return False, f"跟进会话禁止执行非只读 {exe_label} 子命令", _FOLLOW_ENV_HINT
    if sub in _COMPOSE_READONLY_SUBCMDS:
        if sub == "config":
            out_flag = _find_flag_before_ddash(
                args[idx:],
                long_flags=frozenset({"--output"}),
                short_flags=frozenset({"-o"}),
            )
            if out_flag is not None:
                return False, f"跟进会话禁止 {exe_label} config {out_flag} 写本地文件", _FOLLOW_ENV_HINT
        return True, "放行", ""
    return False, f"跟进会话禁止执行变更或非只读 {exe_label} 子命令（{exe_label} {sub}）", _FOLLOW_ENV_HINT


def _evaluate_container_cli(exe: str, args: Sequence[str]) -> tuple[bool, str, str]:
    sub1, idx1 = _next_positional(args, 0, value_long=_CONTAINER_VALUE_LONG, value_short=_CONTAINER_VALUE_SHORT)
    if sub1 is None:
        return True, "放行", ""
    if sub1 in _CONTAINER_READONLY_SINGLE:
        return True, "放行", ""
    if sub1 == "compose":
        return _evaluate_compose_cli(f"{exe} compose", args, start=idx1)
    if sub1 in _CONTAINER_READONLY_TWO_WORD:
        return _evaluate_two_word_subcommand(
            exe,
            sub1,
            args,
            idx1,
            allowed_subs=_CONTAINER_READONLY_TWO_WORD[sub1],
            value_long=_CONTAINER_VALUE_LONG,
            value_short=_CONTAINER_VALUE_SHORT,
        )
    return False, f"跟进会话禁止执行变更或非只读 {exe} 子命令（{exe} {sub1}）", _FOLLOW_ENV_HINT


# ---------------------------------------------------------------------------
# Database & environment query CLIs (honest two-layer static write-verb guard)
# ---------------------------------------------------------------------------

_DB_GUARD_HINT = (
    "跟进会话禁止执行显式写库/改环境命令（Hook 仅做静态显式写动词防误撞，"
    "真实数据安全边界须由工程只读账号、只读从库或只读排查入口保证）"
)

_SQL_CLI_EXES = frozenset({
    "mysql", "mariadb", "psql", "sqlite3", "clickhouse-client",
    "sqlcmd", "sqlplus", "duckdb", "mycli", "pgcli", "mssql-cli", "usql",
})
_SQL_QUERY_FLAGS_LONG = frozenset({"--execute", "--command", "--query"})
_SQL_QUERY_FLAGS_SHORT_BY_EXE: Mapping[str, frozenset[str]] = {
    "mysql": frozenset({"-e"}),
    "mariadb": frozenset({"-e"}),
    "mycli": frozenset({"-e"}),
    "psql": frozenset({"-c"}),
    "pgcli": frozenset({"-c"}),
    "usql": frozenset({"-c"}),
    "clickhouse-client": frozenset({"-q"}),
    "sqlcmd": frozenset({"-Q", "-q"}),
    "sqlite3": frozenset({"-cmd"}),
    "duckdb": frozenset({"-c", "-cmd"}),
}
_SQL_OUTPUT_FLAGS_BY_EXE: Mapping[str, tuple[frozenset[str], frozenset[str]]] = {
    "psql": (frozenset({"--output", "--log-file"}), frozenset({"-o", "-L"})),
    "mysql": (frozenset({"--tee"}), frozenset()),
    "mariadb": (frozenset({"--tee"}), frozenset()),
    "mycli": (frozenset({"--tee"}), frozenset()),
    "sqlcmd": (frozenset(), frozenset({"-o"})),
    "clickhouse-client": (frozenset({"--output-file", "--log-file"}), frozenset()),
}
_SQLITE_DUCKDB_VALUE_FLAGS = frozenset({
    "-init", "-separator", "-newline", "-nullvalue", "-cmd", "-c",
    "-maxrows", "-unsafe-testing", "-s",
})
_SQL_LINE_COMMENT_RE = re.compile(r"--[^\n]*")
_SQL_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_SQL_SINGLE_QUOTED_RE = re.compile(r"'(?:''|[^'])*'")
_SQL_WRITE_VERB_RE = re.compile(
    r"(?:^|[;(])\s*(?P<verb>"
    r"INSERT(?!\s*\()|"
    r"UPDATE|"
    r"DELETE|"
    r"DROP|"
    r"ALTER|"
    r"TRUNCATE|"
    r"CREATE|"
    r"REPLACE\s+(?:(?:LOW_PRIORITY|DELAYED)\s+)?INTO|"
    r"MERGE\s+INTO|"
    r"UPSERT|"
    r"GRANT|"
    r"REVOKE|"
    r"RENAME|"
    r"VACUUM|"
    r"ATTACH|"
    r"DETACH|"
    r"LOAD\s+(?:DATA|XML)|"
    r"LOCK\s+TABLES|"
    r"UNLOCK\s+TABLES|"
    r"SET\s+(?:GLOBAL|PERSIST|PERSIST_ONLY)|"
    r"FLUSH|"
    r"PURGE|"
    r"RESET|"
    r"CALL|"
    r"EXEC(?:UTE)?|"
    r"REINDEX|"
    r"CLUSTER|"
    r"REFRESH\s+MATERIALIZED"
    r")\b",
    re.IGNORECASE,
)
_SQL_WRITE_CLAUSE_RE = re.compile(
    r"\b(?P<clause>INTO\s+(?:OUTFILE|DUMPFILE)|FOR\s+(?:UPDATE|NO\s+KEY\s+UPDATE))\b",
    re.IGNORECASE,
)
_PSQL_WRITE_META_RE = re.compile(r"(?:^|\s)(\\(?:copy|o|w)\b|\\g[ \t]+(?![;|])[^ \t\r\n]+)", re.IGNORECASE)
_SQLITE_WRITE_DOT_RE = re.compile(
    r"(?:^|\n)\s*(\.(?:output|once|backup|restore|save|import|clone)\b)",
    re.IGNORECASE,
)

_REDIS_VALUE_FLAGS = frozenset({
    "-h", "-p", "-s", "-a", "--pass", "--user", "-n", "-r", "-i", "-u",
    "--cacert", "--cacertdir", "--cert", "--key", "--sni", "--pattern",
    "--count", "--ldb-sync-mode", "-d", "-D", "--eval", "--eval-ro",
})
_REDIS_CLUSTER_READONLY = frozenset({"check", "info", "help"})
_REDIS_WRITE_VERBS = frozenset({
    "SET", "SETEX", "PSETEX", "SETNX", "SETRANGE", "MSET", "MSETNX", "GETSET", "GETDEL",
    "APPEND", "INCR", "INCRBY", "INCRBYFLOAT", "DECR", "DECRBY",
    "DEL", "UNLINK", "EXPIRE", "EXPIREAT", "PEXPIRE", "PEXPIREAT", "PERSIST",
    "RENAME", "RENAMENX", "COPY", "MOVE", "RESTORE", "MIGRATE",
    "HSET", "HSETNX", "HMSET", "HDEL", "HINCRBY", "HINCRBYFLOAT",
    "LPUSH", "LPUSHX", "RPUSH", "RPUSHX", "LPOP", "RPOP", "LSET", "LREM",
    "LTRIM", "LINSERT", "LMOVE", "RPOPLPUSH", "BLPOP", "BRPOP", "BLMOVE", "LMPOP", "BLMPOP",
    "SADD", "SREM", "SPOP", "SMOVE", "SDIFFSTORE", "SINTERSTORE", "SUNIONSTORE",
    "ZADD", "ZREM", "ZINCRBY", "ZPOPMIN", "ZPOPMAX", "BZPOPMIN", "BZPOPMAX",
    "ZREMRANGEBYRANK", "ZREMRANGEBYSCORE", "ZREMRANGEBYLEX", "ZUNIONSTORE", "ZINTERSTORE",
    "ZMPOP", "BZMPOP", "ZDIFFSTORE",
    "XADD", "XDEL", "XTRIM", "XACK", "XGROUP", "XCLAIM", "XAUTOCLAIM", "XSETID",
    "PFADD", "PFMERGE", "GEOADD", "GEOSEARCHSTORE", "PUBLISH", "SPUBLISH",
    "FLUSHDB", "FLUSHALL", "SWAPDB", "SAVE", "BGSAVE", "BGREWRITEAOF",
    "SHUTDOWN", "SLAVEOF", "REPLICAOF", "FAILOVER", "EVAL", "EVALSHA", "FCALL",
    "SETBIT", "BITOP", "BITFIELD",
})
_REDIS_ADMIN_READONLY_SUBS: Mapping[str, frozenset[str]] = {
    "CONFIG": frozenset({"GET", "HELP"}),
    "ACL": frozenset({"LIST", "WHOAMI", "USERS", "GETUSER", "CAT", "LOG", "HELP", "DRYRUN"}),
    "SCRIPT": frozenset({"EXISTS", "HELP"}),
    "CLIENT": frozenset({"LIST", "ID", "INFO", "GETNAME", "GETREDIR", "TRACKINGINFO", "HELP"}),
    "CLUSTER": frozenset({
        "INFO", "NODES", "SLOTS", "SHARDS", "KEYSLOT", "COUNTKEYSINSLOT",
        "GETKEYSINSLOT", "LINKS", "MYID", "MYSHARDID", "REPLICAS", "SLAVES", "HELP",
    }),
    "MODULE": frozenset({"LIST", "HELP"}),
    "FUNCTION": frozenset({"LIST", "STATS", "HELP"}),
    "SLOWLOG": frozenset({"GET", "LEN", "HELP"}),
    "LATENCY": frozenset({"LATEST", "HISTORY", "GRAPH", "DOCTOR", "HELP"}),
}

_MONGO_STRING_LITERAL_RE = re.compile(r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|`(?:\\.|[^`\\])*`", re.DOTALL)
_MONGO_METHOD_WRITE_RE = re.compile(
    r"\.\s*(?:"
    r"insert(?:One|Many)?|update(?:One|Many)?|replaceOne|delete(?:One|Many)|remove|"
    r"findOneAnd(?:Update|Replace|Delete)|findAndModify|bulkWrite|"
    r"drop(?:Database|Index|Indexes)?|create(?:Collection|Index|Indexes|User)|"
    r"renameCollection|save|updateUser|dropUser|grantRolesToUser|revokeRolesFromUser"
    r")\s*\(",
    re.IGNORECASE,
)
_MONGO_STAGE_WRITE_RE = re.compile(r"[{,]\s*(?:[\"']?\$(?:out|merge)[\"']?)\s*:", re.IGNORECASE)


def _strip_parenthesized_text(stmt: str) -> str:
    """Return top-level text of a SQL statement with balanced `(...)` regions collapsed to spaces."""
    out: list[str] = []
    depth = 0
    for ch in stmt:
        if ch == "(":
            depth += 1
            out.append(" ")
        elif ch == ")":
            if depth > 0:
                depth -= 1
            out.append(" ")
        elif depth == 0:
            out.append(ch)
    return "".join(out)


def _has_mutating_sql_copy(cleaned_sql: str) -> bool:
    """Allow read-only `COPY ... TO STDOUT`; block `COPY ... FROM` and `COPY ... TO <file/PROGRAM>`."""
    for stmt in cleaned_sql.split(";"):
        stripped = stmt.strip()
        if not re.match(r"^COPY\b", stripped, re.IGNORECASE):
            continue
        top_level = _strip_parenthesized_text(stripped)
        if re.search(r"\bFROM\b", top_level, re.IGNORECASE):
            return True
        if not re.search(r"\bTO\s+STDOUT\b", top_level, re.IGNORECASE):
            return True
    return False


def _detect_sql_write_verb(sql_text: str) -> str | None:
    cleaned = _SQL_BLOCK_COMMENT_RE.sub(" ", sql_text)
    cleaned = _SQL_LINE_COMMENT_RE.sub(" ", cleaned)
    cleaned = _SQL_SINGLE_QUOTED_RE.sub("''", cleaned)
    m = _SQL_WRITE_VERB_RE.search(cleaned)
    if m is not None:
        return " ".join(m.group("verb").upper().split())
    if _has_mutating_sql_copy(cleaned):
        return "COPY"
    m2 = _SQL_WRITE_CLAUSE_RE.search(cleaned)
    if m2 is not None:
        return " ".join(m2.group("clause").upper().split())
    return None


def _collect_sql_queries(exe: str, args: Sequence[str]) -> list[str]:
    queries: list[str] = []
    short_flags = _SQL_QUERY_FLAGS_SHORT_BY_EXE.get(exe, frozenset())
    i, n = 0, len(args)
    positionals: list[str] = []
    while i < n:
        tok = args[i]
        if tok == "--":
            positionals.extend(args[i + 1 :])
            break
        if tok in _SQL_QUERY_FLAGS_LONG or tok in short_flags:
            if i + 1 < n:
                queries.append(args[i + 1])
                i += 2
            else:
                i += 1
            continue
        matched_eq = False
        for lf in _SQL_QUERY_FLAGS_LONG:
            if tok.startswith(f"{lf}="):
                queries.append(tok[len(lf) + 1 :])
                matched_eq = True
                break
        if matched_eq:
            i += 1
            continue
        matched_short = False
        if exe not in {"sqlite3", "duckdb"}:
            for sf in short_flags:
                if len(sf) == 2 and len(tok) > 2 and tok.startswith(sf) and not tok.startswith("--"):
                    queries.append(tok[2:])
                    matched_short = True
                    break
        if matched_short:
            i += 1
            continue
        if exe in {"sqlite3", "duckdb"}:
            if tok in _SQLITE_DUCKDB_VALUE_FLAGS:
                i += 2 if i + 1 < n else 1
                continue
            if tok.startswith("-") and tok != "-":
                i += 1
                continue
            positionals.append(tok)
        i += 1
    if exe in {"sqlite3", "duckdb"} and len(positionals) >= 2:
        queries.extend(positionals[1:])
    return queries


def _evaluate_sql_cli(exe: str, args: Sequence[str]) -> tuple[bool, str, str]:
    out_long, out_short = _SQL_OUTPUT_FLAGS_BY_EXE.get(exe, (frozenset(), frozenset()))
    if out_long or out_short:
        bad_out = _find_flag_before_ddash(args, long_flags=out_long, short_flags=out_short)
        if bad_out is not None:
            return False, f"跟进会话禁止 {exe} 写文件输出参数（{bad_out}）", _DB_GUARD_HINT

    for q in _collect_sql_queries(exe, args):
        if exe in {"psql", "pgcli"}:
            m_meta = _PSQL_WRITE_META_RE.search(q)
            if m_meta is not None:
                return False, f"跟进会话禁止 {exe} 写元命令（{m_meta.group(1).strip()}）", _DB_GUARD_HINT
        if exe in {"sqlite3", "duckdb"}:
            m_dot = _SQLITE_WRITE_DOT_RE.search(q)
            if m_dot is not None:
                return False, f"跟进会话禁止 {exe} 写点命令（{m_dot.group(1).strip()}）", _DB_GUARD_HINT
        verb = _detect_sql_write_verb(q)
        if verb is not None:
            return False, f"跟进会话禁止数据库显式写动词（{exe}: {verb}）", _DB_GUARD_HINT
    return True, "放行", ""


def _evaluate_redis_cli(args: Sequence[str]) -> tuple[bool, str, str]:
    i, n = 0, len(args)
    positionals: list[str] = []
    while i < n:
        tok = args[i]
        low = tok.lower()
        if tok == "--":
            positionals.extend(args[i + 1 :])
            break
        if low in {"--rdb", "--pipe", "--eval"} or low.startswith("--rdb=") or low.startswith("--eval="):
            return False, f"跟进会话禁止 redis-cli 写/脚本参数（{tok.partition('=')[0]}）", _DB_GUARD_HINT
        if low == "--cluster":
            sub = args[i + 1].lower() if i + 1 < n else ""
            if sub not in _REDIS_CLUSTER_READONLY:
                return False, f"跟进会话禁止 redis-cli --cluster 变更子命令（{sub or '未指定'}）", _DB_GUARD_HINT
            i += 2 if i + 1 < n else 1
            continue
        if low in _REDIS_VALUE_FLAGS:
            i += 2 if i + 1 < n else 1
            continue
        if any(low.startswith(f"{vf}=") for vf in _REDIS_VALUE_FLAGS if vf.startswith("--")):
            i += 1
            continue
        if tok.startswith("-") and tok != "-":
            i += 1
            continue
        positionals.append(tok)
        i += 1

    if not positionals:
        return True, "放行", ""
    cmd = positionals[0].upper()
    if cmd in _REDIS_WRITE_VERBS:
        return False, f"跟进会话禁止 redis-cli 显式写命令（{cmd}）", _DB_GUARD_HINT
    if cmd in _REDIS_ADMIN_READONLY_SUBS:
        sub = positionals[1].upper() if len(positionals) > 1 else ""
        if sub not in _REDIS_ADMIN_READONLY_SUBS[cmd]:
            shown = f"{cmd} {sub}".strip()
            return False, f"跟进会话禁止 redis-cli 变更管理命令（{shown}）", _DB_GUARD_HINT
    return True, "放行", ""


def _evaluate_mongo_cli(exe: str, args: Sequence[str]) -> tuple[bool, str, str]:
    scripts: list[str] = []
    i, n = 0, len(args)
    while i < n:
        tok = args[i]
        if tok == "--":
            break
        if tok in {"--eval", "-e"}:
            if i + 1 < n:
                scripts.append(args[i + 1])
                i += 2
            else:
                i += 1
            continue
        if tok.startswith("--eval="):
            scripts.append(tok[len("--eval=") :])
        i += 1
    for script in scripts:
        cleaned = _MONGO_STRING_LITERAL_RE.sub("''", script)
        m = _MONGO_METHOD_WRITE_RE.search(cleaned)
        if m is not None:
            return False, f"跟进会话禁止 {exe} 显式写操作（{m.group(0).strip()}）", _DB_GUARD_HINT
        m_stage = _MONGO_STAGE_WRITE_RE.search(script)
        if m_stage is not None:
            return False, f"跟进会话禁止 {exe} 显式写聚合阶段（{m_stage.group(0).strip()}）", _DB_GUARD_HINT
    return True, "放行", ""


def evaluate_follow_command(exe: str, args: Sequence[str]) -> tuple[bool, str, str]:
    """Evaluate follow-session (`跟进`) token-level five-nos read-only rules after wrapper unwrapping."""
    if exe in FOLLOW_FS_WRITE_EXES:
        return (
            False,
            f"跟进会话禁止执行写文件系统命令（{exe}）",
            "跟进会话严格只读，只允许只读排查命令与 loop record follow",
        )
    if exe == "patch" and not is_readonly_patch(args):
        return (
            False,
            "跟进会话禁止执行写文件系统命令（patch）",
            "跟进会话严格只读，patch 仅允许带 --dry-run/--check/-C 的只读预检且不得写输出文件",
        )
    if exe in {"sed", "perl"} and is_inplace_sed_or_perl(exe, args):
        return (
            False,
            f"跟进会话禁止执行原地修改文件命令（{exe} -i/--in-place）",
            "跟进会话严格只读，禁止使用 -i/--in-place 修改文件",
        )
    if exe == "kubectl":
        return _evaluate_kubectl(args)
    if exe == "helm":
        return _evaluate_helm(args)
    if exe in {"docker", "podman"}:
        return _evaluate_container_cli(exe, args)
    if exe in {"docker-compose", "podman-compose"}:
        return _evaluate_compose_cli(exe, args)
    if exe in _SQL_CLI_EXES:
        return _evaluate_sql_cli(exe, args)
    if exe == "redis-cli":
        return _evaluate_redis_cli(args)
    if exe in {"mongosh", "mongo"}:
        return _evaluate_mongo_cli(exe, args)
    return True, "放行", ""
