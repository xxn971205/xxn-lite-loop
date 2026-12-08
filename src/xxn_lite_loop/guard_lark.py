"""Fail-closed read-only `lark-cli` guard for all roles inside Loop home (5.6 / 5.12)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

__all__ = ["evaluate_lark_cli"]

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
_LARK_VALUE_SHORT = frozenset({"-p", "-f", "-c", "-t"})

_LARK_FILE_WRITE_LONG = frozenset({
    "--output",
    "--output-file",
    "--out",
    "--out-file",
    "--save",
    "--write",
    "--download",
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
        "+chat-search",
        "+messages-list",
        "+messages-get",
        "+messages-search",
    }),
    "contact": frozenset({
        "+user-get",
        "+user-search",
    }),
}

_LARK_READONLY_THREE_WORD: Mapping[tuple[str, str], frozenset[str]] = {
    ("im", "chats"): frozenset({"list", "get"}),
    ("im", "messages"): frozenset({"list", "get"}),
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
