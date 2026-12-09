"""Fail-closed read-only `lark-cli` guard for all roles inside Loop home (5.6 / 5.12)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

__all__ = [
    "check_forbidden_follow_transport_env",
    "evaluate_lark_cli",
    "evaluate_loop_follow_cli",
]

_FORBIDDEN_FOLLOW_TRANSPORT_ENVS: tuple[str, ...] = (
    "XXN_LOOP_FOLLOW_TRANSPORT_CMD",
    "XXN_LOOP_FOLLOW_LARK_READ_CMD",
)

_LARK_BLOCK_HINT = (
    "Loop 根目录内禁止通过终端直接调用 lark-cli 写消息或变更群，"
    "请改用受控命令 `loop follow send --expected-sha256`"
)

_LARK_VALUE_LONG = frozenset({
    "--profile",
    "--as",
    "--format",
    "--jq",
    "--config",
    "--base-url",
    "--domain",
    "--app-id",
    "--tenant",
    "--user-access-token",
    "--tenant-access-token",
    "--timeout",
    "--proxy",
    "--log-level",
    "--env",
    "--region",
    "--lang",
})
_LARK_VALUE_SHORT = frozenset({"-p", "-f", "-c", "-t", "-q"})

_LARK_FILE_WRITE_LONG = frozenset({
    "--output",
    "--output-file",
    "--out",
    "--out-file",
    "--save",
    "--write",
    "--download",
    "--download-resources",
    "--log-file",
})
_LARK_FILE_WRITE_SHORT = frozenset({"o"})

_LARK_HELP_OR_VERSION = frozenset({"-h", "--help", "-v", "--version"})
_LARK_READONLY_TOP_SINGLE = frozenset({"help", "version"})
_LARK_READONLY_SKILLS = frozenset({"list", "ls", "show", "get", "info", "search", "view", "help"})

_LARK_READONLY_TWO_WORD: Mapping[str, frozenset[str]] = {
    "auth": frozenset({"status"}),
    "im": frozenset({
        "+chat-list",
        "+chat-info",
        "+chat-members-list",
        "+chat-messages-list",
        "+chat-search",
        "+messages-list",
        "+messages-get",
        "+messages-mget",
        "+messages-read-status",
        "+messages-search",
        "+message-read-users",
        "+threads-messages-list",
        "+feed-group-list",
        "+feed-group-list-item",
        "+feed-group-query-item",
        "+feed-shortcut-list",
        "+flag-list",
    }),
    "contact": frozenset({
        "+user-get",
        "+user-search",
    }),
}

_LARK_READONLY_THREE_WORD: Mapping[tuple[str, str], frozenset[str]] = {
    ("im", "chats"): frozenset({"list", "get"}),
    ("im", "chat.join_requests"): frozenset({"list"}),
    ("im", "chat.members"): frozenset({"get", "bots"}),
    ("im", "chat.moderation"): frozenset({"get"}),
    ("im", "chat.nickname"): frozenset({"get"}),
    ("im", "chat.user_setting"): frozenset({"batch_query"}),
    ("im", "feed.groups"): frozenset({"batch_query"}),
    ("im", "messages"): frozenset({"list", "get", "read_status", "read_users"}),
    ("im", "pins"): frozenset({"list"}),
    ("im", "reactions"): frozenset({"list", "batch_query"}),
    ("contact", "users"): frozenset({"get", "list", "search"}),
}

_API_FORBIDDEN_LONG = frozenset({
    "--data",
    "--data-raw",
    "--data-binary",
    "--data-urlencode",
    "--body",
    "--body-file",
    "--json",
    "--method",
    "--request",
    "--form",
    "--file",
    "--upload",
    "--input",
})
_API_FORBIDDEN_SHORT = frozenset({"d", "X", "F"})


def _find_flag_before_ddash(
    args: Sequence[str],
    *,
    long_flags: frozenset[str],
    short_chars: frozenset[str],
) -> str | None:
    for tok in args:
        if tok == "--":
            break
        if tok in long_flags:
            return tok
        for lf in long_flags:
            if tok.startswith(f"{lf}="):
                return lf
        if tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
            for ch in tok[1:]:
                if ch in short_chars:
                    return f"-{ch}"
    return None


def _is_bare_or_help(args: Sequence[str]) -> bool:
    return all(tok in _LARK_HELP_OR_VERSION for tok in args)


def _next_positional(
    args: Sequence[str],
    start: int,
) -> tuple[str | None, int]:
    """Advance past known global options to the next positional subcommand token."""
    i, n = start, len(args)
    while i < n:
        tok = args[i]
        if tok == "--":
            if i + 1 < n:
                return args[i + 1].lower(), i + 2
            return None, n
        if tok in _LARK_VALUE_LONG or tok in _LARK_VALUE_SHORT:
            i += 2 if i + 1 < n else 1
            continue
        if any(tok.startswith(f"{lf}=") for lf in _LARK_VALUE_LONG):
            i += 1
            continue
        if len(tok) > 2 and not tok.startswith("--") and tok[:2] in _LARK_VALUE_SHORT:
            i += 1
            continue
        if tok.startswith("-") and tok != "-":
            i += 1
            continue
        return tok.lower(), i + 1
    return None, n


def _block(reason: str, role: str | None) -> tuple[bool, str, str]:
    who = f"{role}会话" if role else "Loop 根目录内会话"
    return False, f"{who}拦截 lark-cli：{reason}", _LARK_BLOCK_HINT


def _evaluate_lark_api(args: Sequence[str], idx1: int, *, role: str | None) -> tuple[bool, str, str]:
    sub2, _ = _next_positional(args, idx1)
    if sub2 is None and _is_bare_or_help(args[idx1:]):
        return True, "放行", ""
    if sub2 != "get":
        target = f"api {sub2}" if sub2 else "api"
        return _block(f"禁止调用写/未授权子命令 {target}", role)
    bad_flag = _find_flag_before_ddash(
        args,
        long_flags=_API_FORBIDDEN_LONG,
        short_chars=_API_FORBIDDEN_SHORT,
    )
    if bad_flag is not None:
        return _block(f"禁止在 lark-cli api GET 中携带写请求参数 {bad_flag}", role)
    return True, "放行", ""


def evaluate_lark_cli(args: Sequence[str], *, role: str | None = None) -> tuple[bool, str, str]:
    """Evaluate `lark-cli` arguments with a fail-closed read-only allowlist."""
    if not args or _is_bare_or_help(args):
        return True, "放行", ""

    write_flag = _find_flag_before_ddash(
        args,
        long_flags=_LARK_FILE_WRITE_LONG,
        short_chars=_LARK_FILE_WRITE_SHORT,
    )
    if write_flag is not None:
        return _block(f"禁止携带写文件参数 {write_flag}", role)

    sub1, idx1 = _next_positional(args, 0)
    if sub1 is None:
        if _is_bare_or_help(args):
            return True, "放行", ""
        return _block("未识别到受允许的只读子命令", role)

    if sub1 in _LARK_READONLY_TOP_SINGLE:
        return True, "放行", ""

    if sub1 == "skills":
        sub2, _ = _next_positional(args, idx1)
        if sub2 is None and _is_bare_or_help(args[idx1:]):
            return True, "放行", ""
        if sub2 in _LARK_READONLY_SKILLS:
            return True, "放行", ""
        return _block(f"禁止调用非只读子命令 skills {sub2 or ''}".strip(), role)

    if sub1 == "api":
        return _evaluate_lark_api(args, idx1, role=role)

    allowed_two = _LARK_READONLY_TWO_WORD.get(sub1)
    if allowed_two is not None:
        sub2, idx2 = _next_positional(args, idx1)
        if sub2 is None and _is_bare_or_help(args[idx1:]):
            return True, "放行", ""
        if sub2 in allowed_two:
            return True, "放行", ""
        if sub2 is not None and (sub1, sub2) in _LARK_READONLY_THREE_WORD:
            sub3, _ = _next_positional(args, idx2)
            if sub3 is None and _is_bare_or_help(args[idx2:]):
                return True, "放行", ""
            if sub3 in _LARK_READONLY_THREE_WORD[(sub1, sub2)]:
                return True, "放行", ""
            return _block(f"禁止调用写/非白名单子命令 {sub1} {sub2} {sub3 or ''}".strip(), role)
        return _block(f"禁止调用写/非白名单子命令 {sub1} {sub2 or ''}".strip(), role)

    return _block(f"禁止调用未在只读白名单内的子命令 {sub1}", role)


def _has_flag_token(cmd_tokens: Sequence[str], flag: str) -> bool:
    return any(tok == flag or tok.startswith(f"{flag}=") for tok in cmd_tokens)


def evaluate_loop_follow_cli(rest: Sequence[str], role: str | None) -> tuple[bool, str, str]:
    """Evaluate `loop follow <subcmd>` role permissions inside Loop home."""
    subarg = rest[0] if rest else ""
    if not rest or (subarg in {"-h", "--help"} and len(rest) == 1):
        return True, "放行", ""
    if subarg == "cursor":
        if _has_flag_token(rest[1:], "--save-poll-cursor") and role not in {"跟进", "搭档"}:
            return (
                False,
                f"{role or '未识别角色'}会话禁止执行 loop follow --save-poll-cursor",
                "仅跟进会话或搭档会话允许更新本地拉取水位缓存",
            )
        return True, "放行", ""
    if subarg == "check-reply":
        return True, "放行", ""
    if subarg == "poll":
        if _has_flag_token(rest[1:], "--save-empty-cursor") and role not in {"跟进", "搭档"}:
            return (
                False,
                f"{role or '未识别角色'}会话禁止执行 loop follow poll --save-empty-cursor",
                "仅跟进会话或搭档会话允许更新本地拉取水位缓存",
            )
        return True, "放行", ""
    if subarg == "send":
        if role not in {"跟进", "搭档"}:
            return (
                False,
                f"{role or '未识别角色'}会话禁止执行 loop follow send",
                "仅跟进会话或搭档会话允许经受控通道发送群回复",
            )
        return True, "放行", ""
    if subarg == "fetch-media":
        if role not in {"跟进", "搭档"}:
            return (
                False,
                f"{role or '未识别角色'}会话禁止执行 loop follow fetch-media",
                "仅跟进会话或搭档会话允许经受控通道拉取群图片资源",
            )
        return True, "放行", ""
    return False, f"禁止执行未知的 loop follow 子命令 {subarg!r}", "仅允许 cursor / check-reply / send / poll / fetch-media"


def check_forbidden_follow_transport_env(
    env_set: Sequence[tuple[str, str]],
    *,
    tokens: Sequence[str] = (),
    exe: str = "",
    is_loop_cmd: bool = False,
    role: str | None = None,
) -> tuple[bool, str, str] | None:
    """Block setting follow transport override env vars for `loop` inside Loop home (B2)."""
    who = f"{role}会话" if role else "Loop 根目录内会话"
    for target_upper in _FORBIDDEN_FOLLOW_TRANSPORT_ENVS:
        hint = f"Loop 根目录内禁止通过 {target_upper} 替换受控群跟进传输器"
        if is_loop_cmd and any(k.upper() == target_upper for k, _ in env_set):
            return False, f"{who}拦截为 loop 设置 {target_upper}", hint
        if exe in {"export", "declare", "typeset", "set"}:
            for tok in tokens[1:]:
                up = tok.lstrip("-").upper()
                if up == target_upper or up.startswith(f"{target_upper}="):
                    return False, f"{who}拦截通过 {exe} 设置 {target_upper}", hint
        if tokens and tokens[0].upper().startswith(f"$ENV:{target_upper}"):
            return False, f"{who}拦截通过 PowerShell 环境变量设置 {target_upper}", hint
    return None
