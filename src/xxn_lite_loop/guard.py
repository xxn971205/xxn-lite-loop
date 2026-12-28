"""5.10 Lightweight `loop guard` evaluator, scope resolver, and CLI handler."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import shlex
import sys
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from .claim_marker import main_checkout_hint
from .desktop_protocol import PREVIEW_VERBS, READ_VERBS, VERBS, WRITE_VERB
from .guard_git import GitContext, TrackConfig, _join_dir, evaluate_git_command, resolve_git_context
from .guard_hook import (
    EffectiveProtocol,
    GuardDecision,
    GuardScope,
    GuardTimeoutError,
    InternalDeadlineGuard,
    VALID_PROTOCOLS,
    canonicalize_hook_dir,
    check_deadline_exceeded,
    emit_guard_allow,
    emit_guard_block,
    emit_guard_fail_closed,
    parse_hook_stdin_payload,
    resolve_effective_protocol,
    resolve_guard_scope,
    resolve_requested_protocol,
    resolve_timeout_budgets,
)
from .hook_assets import BUNDLED_HOOKS, HOOK_NAMES, hook_matches
from .paths import active_loop_home, is_merge_unit
from .schema_core import AUTO_CLOSE_RE

__all__ = [
    "GitContext",
    "GuardDecision",
    "GuardScope",
    "_DESIGN_WRITE_FLAGS",
    "_LOOP_READONLY_CMDS",
    "_normalize_exe_name",
    "_split_shell_segments",
    "_tokenize_segment",
    "cmd_guard",
    "evaluate_forge_cli",
    "evaluate_guard_command",
    "hook_script_paths",
    "resolve_git_context",
    "resolve_guard_scope",
]

_MAX_WRAPPER_DEPTH = 8
_VALID_SHELLS = frozenset({"auto", "posix", "powershell", "cmd"})

_LOOP_READONLY_CMDS = {
    "next", "status", "where", "reconcile", "doctor", "guard", "config", "follow", "retro",
    "design-check", "design-convert", "design-split", "template",
    "--help", "-h", "help",
}
_LOOP_PUBLIC_HELP_SUBCMDS = frozenset({
    "ask-downgrade", "brief", "claim", "close", "config", "design", "desktop",
    "design-check", "design-convert", "design-split", "doctor", "follow",
    "guard", "help", "init", "merge", "new", "next", "patrol", "pr",
    "reask", "receipt", "reconcile", "record", "retro", "ruling",
    "status", "stop", "sync", "template", "void", "where",
})
_LOOP_PUBLIC_HELP_SUBACTIONS: dict[str, frozenset[str]] = {
    "desktop": frozenset(VERBS),
    "pr": frozenset({"create"}),
    "follow": frozenset({"cursor", "check-reply", "poll", "send", "fetch-media"}),
    "retro": frozenset({"metrics", "validate", "redact", "apply", "notes"}),
    "config": frozenset({"show", "check", "plan-defaults", "template"}),
    "template": frozenset({"design", "brief", "receipt", "ruling", "bell", "plan", "confirm", "retro", "follow"}),
    "record": frozenset({"intake", "plan", "run", "confirm", "ask", "bell", "follow", "problem", "patrol"}),
}
_LOOP_GLOBAL_VALUE_FLAGS = frozenset(
    {"--store", "--config", "--forge", "--host-sessions", "--host-terminate-cmd"}
)
_DESIGN_WRITE_FLAGS = ("--out", "--out-body", "--out-companion", "--companion-out")

_GH_WRITE_SUBCMDS = {
    ("issue", "comment"), ("issue", "close"), ("issue", "create"),
    ("issue", "edit"), ("issue", "reopen"), ("issue", "delete"),
    ("issue", "lock"), ("issue", "unlock"), ("issue", "pin"), ("issue", "unpin"),
    ("issue", "transfer"),
    ("pr", "merge"), ("pr", "close"), ("pr", "create"), ("pr", "edit"),
    ("pr", "comment"), ("pr", "review"), ("pr", "reopen"),
    ("pr", "ready"), ("pr", "lock"), ("pr", "unlock"),
    ("pr", "update-branch"), ("pr", "revert"),
    ("release", "create"), ("release", "delete"),
    ("release", "edit"), ("release", "upload"), ("release", "delete-asset"),
    ("label", "create"), ("label", "edit"), ("label", "delete"), ("label", "clone"),
    ("repo", "delete"), ("repo", "edit"), ("repo", "archive"), ("repo", "rename"),
    ("workflow", "run"), ("workflow", "enable"), ("workflow", "disable"),
    ("run", "cancel"), ("run", "rerun"), ("run", "delete"),
}
_GLAB_WRITE_SUBCMDS = {
    ("issue", "note"), ("issue", "close"), ("issue", "create"),
    ("issue", "update"), ("issue", "reopen"), ("issue", "delete"),
    ("issue", "subscribe"), ("issue", "unsubscribe"), ("issue", "del"),
    ("mr", "merge"), ("mr", "close"), ("mr", "create"), ("mr", "note"),
    ("mr", "update"), ("mr", "approve"), ("mr", "reopen"),
    ("mr", "revoke"), ("mr", "todo"), ("mr", "subscribe"), ("mr", "unsubscribe"),
    ("mr", "rebase"), ("mr", "delete"), ("mr", "del"),
    ("release", "create"), ("release", "delete"), ("release", "del"), ("release", "upload"),
    ("label", "create"), ("label", "edit"), ("label", "delete"), ("label", "del"),
}
_GH_FOLLOW_BLOCKED_SUBCMDS = {("pr", "checkout"), ("repo", "clone")}
_GLAB_FOLLOW_BLOCKED_SUBCMDS = {("mr", "checkout"), ("repo", "clone")}

_UV_RUN_VALUE_OPTS = frozenset({
    "--directory", "--project", "--python", "-p", "--with", "--with-editable",
    "--with-requirements", "--from", "--env-file", "--extra", "--group",
    "--only-group", "--no-group", "--package", "--index", "--default-index",
    "--extra-index-url", "--index-url", "--find-links", "--color", "--cache-dir",
    "--config-file", "--python-preference", "--python-fetch", "--link-mode",
    "--resolution", "--prerelease", "--exclude-newer",
})
_LARK_GLOBAL_VALUE_OPTS = frozenset({
    "--profile", "--as", "--format", "--jq", "--config", "--base-url",
    "--domain", "--app-id", "--tenant", "--timeout", "--proxy",
    "--log-level", "--env", "--region", "--lang", "-p", "-f", "-c", "-t", "-q",
})
_LARK_SEND_SUBCMDS = frozenset({"+messages-send", "+messages-reply"})
_EXE_SUFFIXES = (".exe", ".cmd", ".bat", ".ps1", ".com")
_PYTHON_EXE_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)?)?|py(?:\d+(?:\.\d+)?)?)$")


def hook_script_paths(*, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Return selected posix/powershell entry points, both path sets and sync status."""
    try:
        home = active_loop_home(env=env)
    except ValueError:
        home = None
    bundled = {key: str(BUNDLED_HOOKS / name) for key, name in HOOK_NAMES.items()}
    stable = {key: str(Path(home) / "hooks" / name) for key, name in HOOK_NAMES.items()} if home else {}
    synced = bool(stable) and all(hook_matches(Path(bundled[k]), Path(stable[k])) for k in HOOK_NAMES)
    selected = stable if synced else bundled
    return {
        **selected,
        "bundled": bundled,
        "stable": stable,
        "bundled_scripts_ready": all(Path(path).is_file() for path in bundled.values()),
        "stable_hooks_synced": synced,
        "posix_exists": Path(selected["posix"]).is_file(),
        "powershell_exists": Path(selected["powershell"]).is_file(),
        "protocols": ["auto", "exit-code", "decision-json", "cli"],
    }


def _normalize_exe_name(token: str) -> str:
    raw = token.strip().strip('"').strip("'")
    if not raw:
        return ""
    base = raw.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suf in _EXE_SUFFIXES:
        if base.endswith(suf) and len(base) > len(suf):
            base = base[: -len(suf)]
            break
    return base


def _split_shell_segments(cmd_text: str, shell: str = "auto") -> list[str]:
    """Split a shell command line into simple pipeline/list segments, honoring quotes and `#` comments."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    backslash_escape = shell in {"posix", "auto"}
    i, n = 0, len(cmd_text)
    while i < n:
        ch = cmd_text[i]
        if quote is not None:
            if quote == '"' and backslash_escape and ch == "\\" and i + 1 < n and cmd_text[i + 1] in {'"', "\\"}:
                buf.append(ch)
                buf.append(cmd_text[i + 1])
                i += 2
                continue
            buf.append(ch)
            if ch == quote:
                quote = None
            i += 1
            continue

        if backslash_escape and ch == "\\" and i + 1 < n:
            if cmd_text[i + 1] == "\n":
                i += 2
                continue
            buf.append(ch)
            buf.append(cmd_text[i + 1])
            i += 2
            continue

        if ch in {"'", '"'}:
            quote = ch
            buf.append(ch)
            i += 1
            continue

        if ch == "#" and shell != "cmd" and (not buf or buf[-1].isspace()):
            while i < n and cmd_text[i] != "\n":
                i += 1
            continue

        if ch in {";", "\n"}:
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue

        if ch in {"&", "|"}:
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 2 if (i + 1 < n and cmd_text[i + 1] == ch) else 1
            continue

        buf.append(ch)
        i += 1

    seg = "".join(buf).strip()
    if seg:
        segments.append(seg)
    return segments


def _tokenize_segment(seg: str, shell: str = "auto") -> list[str]:
    """Tokenize one command segment with stdlib `shlex`, preserving Windows path backslashes."""
    if not seg.strip():
        return []
    use_posix = shell == "posix" or (shell == "auto" and "\\" not in seg)
    if use_posix:
        try:
            return shlex.split(seg, comments=False, posix=True)
        except ValueError:
            # Fall back to tolerant split instead of raising; local guard is a typo nudge, not a sandbox.
            return seg.split()

    # Non-POSIX (powershell / cmd / auto containing backslashes): keep backslashes verbatim.
    tokens: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    in_tok = False
    i, n = 0, len(seg)
    while i < n:
        ch = seg[i]
        if quote is not None:
            if ch == quote:
                quote = None
            else:
                cur.append(ch)
            i += 1
            continue
        if ch in {"'", '"'}:
            quote = ch
            in_tok = True
            i += 1
            continue
        if ch.isspace():
            if in_tok:
                tokens.append("".join(cur))
                cur = []
                in_tok = False
            i += 1
            continue
        cur.append(ch)
        in_tok = True
        i += 1
    if in_tok:
        tokens.append("".join(cur))
    return tokens


def _unwrap_uv_run(tokens: Sequence[str], cwd: str | None) -> tuple[list[str] | None, str | None]:
    if len(tokens) < 2:
        return None, cwd
    j = 1
    cur_cwd = cwd
    while j < len(tokens) and tokens[j].startswith("-"):
        tok = tokens[j]
        if tok in {"--directory", "--project"} and j + 1 < len(tokens):
            cur_cwd = _join_dir(cur_cwd, tokens[j + 1])
            j += 2
            continue
        if tok.startswith(("--directory=", "--project=")):
            cur_cwd = _join_dir(cur_cwd, tok.split("=", 1)[1])
            j += 1
            continue
        if tok in _UV_RUN_VALUE_OPTS:
            j += 2 if j + 1 < len(tokens) else 1
            continue
        j += 1
    if j >= len(tokens) or tokens[j] != "run":
        return None, cur_cwd
    j += 1
    while j < len(tokens) and tokens[j].startswith("-"):
        tok = tokens[j]
        if tok == "--":
            j += 1
            break
        if tok in {"--directory", "--project"} and j + 1 < len(tokens):
            cur_cwd = _join_dir(cur_cwd, tokens[j + 1])
            j += 2
            continue
        if tok.startswith(("--directory=", "--project=")):
            cur_cwd = _join_dir(cur_cwd, tok.split("=", 1)[1])
            j += 1
            continue
        if tok in _UV_RUN_VALUE_OPTS:
            j += 2 if j + 1 < len(tokens) else 1
            continue
        j += 1
    return list(tokens[j:]), cur_cwd


def _find_python_loop_sub_idx(tokens: Sequence[str]) -> int | None:
    i, n = 1, len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "-m" and i + 1 < n:
            mod = tokens[i + 1]
            if mod in {"xxn_lite_loop", "xxn_lite_loop.loop", "xxn_lite_loop.cli"}:
                return i + 2
            return None
        if tok.startswith("-m") and len(tok) > 2:
            mod = tok[2:]
            if mod in {"xxn_lite_loop", "xxn_lite_loop.loop", "xxn_lite_loop.cli"}:
                return i + 1
            return None
        if tok in {"-W", "-X", "--check-hash-based-pycs"}:
            i += 2 if i + 1 < n else 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return None
    return None


def _has_flag_token(cmd_tokens: Sequence[str], flag: str) -> bool:
    return any(tok == flag or tok.startswith(f"{flag}=") for tok in cmd_tokens)


def _has_design_write_flag(cmd_tokens: Sequence[str]) -> bool:
    return any(_has_flag_token(cmd_tokens, flag) for flag in _DESIGN_WRITE_FLAGS)


def _is_pure_loop_help_or_version_invocation(subcmd: str, rest: Sequence[str]) -> bool:
    if subcmd == "--version":
        return len(rest) == 0
    if len(rest) == 1 and rest[0] in {"-h", "--help"}:
        return subcmd in _LOOP_PUBLIC_HELP_SUBCMDS
    if len(rest) == 2 and rest[1] in {"-h", "--help"}:
        allowed_sub = _LOOP_PUBLIC_HELP_SUBACTIONS.get(subcmd)
        return allowed_sub is not None and rest[0] in allowed_sub
    return False


def _evaluate_loop_follow_cli(rest: Sequence[str], role: str | None) -> tuple[bool, str, str]:
    subarg = rest[0] if rest else ""
    if not rest or (subarg in {"-h", "--help"} and len(rest) == 1):
        return True, "放行", ""
    if subarg == "cursor":
        if _has_flag_token(rest[1:], "--save-poll-cursor") and role not in {"跟进", "搭档"}:
            return False, f"{role or '未识别角色'}会话禁止执行 loop follow --save-poll-cursor", "仅跟进会话或搭档会话允许更新本地拉取水位缓存"
        return True, "放行", ""
    if subarg == "check-reply":
        return True, "放行", ""
    if subarg == "poll":
        if _has_flag_token(rest[1:], "--save-empty-cursor") and role not in {"跟进", "搭档"}:
            return False, f"{role or '未识别角色'}会话禁止执行 loop follow poll --save-empty-cursor", "仅跟进会话或搭档会话允许更新本地拉取水位缓存"
        return True, "放行", ""
    if subarg == "send":
        if role not in {"跟进", "搭档"}:
            return False, f"{role or '未识别角色'}会话禁止执行 loop follow send", "仅跟进会话或搭档会话允许经受控通道发送群回复"
        return True, "放行", ""
    if subarg == "fetch-media":
        if role not in {"跟进", "搭档"}:
            return False, f"{role or '未识别角色'}会话禁止执行 loop follow fetch-media", "仅跟进会话或搭档会话允许经受控通道拉取群图片资源"
        return True, "放行", ""
    return False, f"禁止执行未知的 loop follow 子命令 {subarg!r}", "仅允许 cursor / check-reply / send / poll / fetch-media"


def _evaluate_loop_cli(
    tokens: Sequence[str],
    sub_start_idx: int,
    role: str | None,
    unit_id: str | None = None,
    *,
    management_hint: str | None = None,
) -> tuple[bool, str, str]:
    j = sub_start_idx
    while j < len(tokens):
        tok = tokens[j]
        if tok in _LOOP_GLOBAL_VALUE_FLAGS:
            j += 2
        elif any(tok.startswith(f"{flag}=") for flag in _LOOP_GLOBAL_VALUE_FLAGS):
            j += 1
        else:
            break
    if j >= len(tokens):
        return True, "放行", ""

    subcmd = tokens[j]
    rest = list(tokens[j + 1 :])
    subarg = rest[0] if rest else ""

    if _is_pure_loop_help_or_version_invocation(subcmd, rest):
        return True, "放行", ""

    if subcmd == "merge" and _has_flag_token(rest, "--to-test"):
        if role not in {"调度", "搭档"}:
            return False, "单元会话与非管理角色禁止合入测试分支（I5）", "请由调度或搭档执行"
        if any(_has_flag_token(rest, flag) for flag in ("--mainline", "--action", "--update-branch", "--pr", "--merge-method")):
            return False, "--to-test 与其他合并参数互斥", "请单独执行 loop merge --to-test --issue <仓#号>"
        return True, "放行", ""

    if subcmd == "desktop":
        if subarg in READ_VERBS or subarg in PREVIEW_VERBS:
            return True, "放行", ""
        if subarg == WRITE_VERB:
            if role == "搭档":
                return True, "放行", ""
            return False, "非搭档会话禁止执行 loop desktop config-apply（I5）", "请由搭档核对配置目标与授权"
        return False, "未知的 loop desktop 子命令", "请查看 loop desktop --help"

    if subcmd == "follow":
        return _evaluate_loop_follow_cli(rest, role)

    if subcmd == "claim":
        if not rest or (subarg in {"-h", "--help"} and len(rest) == 1):
            return True, "放行", ""
        if _has_flag_token(rest, "--allow-main-checkout"):
            return False, "loop claim 已移除 --allow-main-checkout（D1.4）", "交付和修复只认 Git linked worktree"
        has_release = _has_flag_token(rest, "--release")
        has_resume = _has_flag_token(rest, "--resume-claim")
        has_join = _has_flag_token(rest, "--join")
        has_brief = _has_flag_token(rest, "--brief")
        if has_release:
            if has_resume or has_join:
                return False, "loop claim --release 不能与 --resume-claim 或 --join 组合使用", "请分开执行"
            if role in {"搭档", "调度"}:
                return True, "放行", ""
            return (
                False,
                f"{role or '未识别角色'}会话禁止执行 loop claim --release（I5）",
                "已认领单元与巡检禁止释放认领标记，请切回主检出或搭档/调度目录处理",
            )
        if not (has_brief or has_resume):
            return False, "loop claim 缺少 --brief / --resume-claim / --release", "请提供完整认领参数"
        if role in {"阶段", "修复", "复盘", "裁决", "跟进"}:
            return True, "放行", ""
        return (
            False,
            f"{role or '未识别角色'}会话禁止执行 loop claim（I5）",
            "不能从角色目录认领单元简报，请在单元工作区目录执行",
        )

    if subcmd == "patrol" and "--prescreen" in rest and (
        "--dry-run" not in rest or _has_flag_token(rest, "--record-finding")
    ):
        return False, "预筛只能只读扫描", "请使用 loop patrol --dry-run --prescreen"

    if subcmd == "pr":
        if not rest or (subarg in {"-h", "--help"} and len(rest) == 1):
            return True, "放行", ""
        if subarg == "create":
            if len(rest) == 2 and rest[1] in {"-h", "--help"}:
                return True, "放行", ""
            ci = os.name == "nt"
            if (role == "修复" and (unit_id is None or is_merge_unit(unit_id, case_insensitive=ci))) or (
                role == "阶段" and unit_id is not None and is_merge_unit(unit_id, case_insensitive=ci)
            ):
                return True, "放行", ""
            return (
                False,
                f"{role or '未识别角色'}会话（unit={unit_id or '缺失'}）禁止执行 loop pr create（I5）",
                "仅交付子阶段（3.<n>）和修复批次（3.修-B<k>）会话允许调用 loop pr create",
            )
        return False, f"禁止执行未知的 loop pr 子命令 {subarg!r}", "仅允许 loop pr create"

    if subcmd == "retro":
        if not rest or (subarg in {"-h", "--help"} and len(rest) == 1) or subarg in {"metrics", "validate"}:
            return True, "放行", ""
        if subarg == "redact":
            if _has_flag_token(rest[1:], "--out") and role not in {"复盘", "搭档"}:
                return (
                    False,
                    f"{role or '未识别角色'}会话禁止执行 loop retro redact --out",
                    "仅复盘会话（本会话目录内）、搭档会话（handoff 内）或根目录外终端允许写出脱敏草案",
                )
            return True, "放行", ""
        if subarg == "apply":
            if role != "搭档":
                return (
                    False,
                    f"{role or '未识别角色'}会话禁止执行 loop retro apply",
                    "复盘建议落地仅允许由搭档会话或 Loop 根目录外终端经用户确认审批单执行",
                )
            return True, "放行", ""
        if subarg == "notes":
            write_flags = ("--apply", "--add", "--set-watermark", "--pending-issue")
            flag_label = next((flag for flag in write_flags if _has_flag_token(rest[1:], flag)), None)
            if flag_label and role != "搭档":
                return (
                    False,
                    f"{role or '未识别角色'}会话禁止执行 loop retro notes {flag_label}（I5）",
                    "复盘笔记写入落盘（--add / --apply / 水位）仅允许由搭档会话或主检出/Loop 外终端执行；只读盘点请去掉写参数",
                )
            return True, "放行", ""
        return False, f"禁止执行未知的 loop retro 子命令 {subarg!r}", "仅允许 metrics / validate / redact / apply / notes"

    if subcmd in {"design-convert", "design-split"} and _has_design_write_flag(rest) and role == "跟进":
        return False, f"跟进会话禁止执行带写文件参数的 loop {subcmd}", f"跟进会话只允许只读预览 `loop {subcmd}` 或调用 `loop record follow --issue <仓#号>`"

    if subcmd in _LOOP_READONLY_CMDS:
        return True, "放行", ""

    hint_suffix = f"；{management_hint}" if management_hint else ""
    if role in {"阶段", "修复", "复盘"}:
        if subcmd != "receipt":
            return (
                False,
                f"{role}会话禁止执行 loop {subcmd}（R5-S1/I5）",
                f"工作会话全周期只允许调用一次 loop receipt --brief <全限定key> --file <文件>{hint_suffix}",
            )
    elif role == "裁决":
        if subcmd != "ruling":
            return (
                False,
                f"裁决会话禁止执行 loop {subcmd}（R5-S1/I5）",
                f"裁决会话全周期只允许调用一次 loop ruling --brief <全限定key> --file <文件>{hint_suffix}",
            )
    elif role == "跟进":
        if not (subcmd == "record" and subarg == "follow"):
            return (
                False,
                f"跟进会话禁止执行 loop {subcmd} {subarg}".strip(),
                f"跟进会话只允许调用 loop record follow --issue <仓#号>{hint_suffix}",
            )
    elif role == "巡检":
        if not (subcmd == "patrol" or (subcmd == "record" and subarg == "patrol")):
            return False, f"巡检禁止执行 loop {subcmd}", "巡检只允许调用 loop patrol 或 loop record patrol"
    elif role == "调度":
        if subcmd not in ("brief", "stop", "merge", "close", "sync", "record"):
            return False, f"调度禁止执行 loop {subcmd}", "请由对应角色执行该命令"
        if subcmd == "merge" and _has_flag_token(rest, "--mainline") and _has_flag_token(rest, "--action"):
            return False, "loop merge 的 --mainline 与 --action 互斥", "请分开指定 --action（阶段合基线）或 --mainline（受控合主干）"
        if subcmd == "merge" and _has_flag_token(rest, "--update-branch") and (
            not _has_flag_token(rest, "--mainline") or _has_flag_token(rest, "--action")
        ):
            return (
                False,
                "loop merge --update-branch 必须与 --mainline 同用且与 --action 互斥",
                "请使用 loop merge --mainline --update-branch --issue <仓#号>（禁止混用 --action）",
            )
        if subcmd == "sync" and _has_flag_token(rest, "--adopt-log"):
            return False, "调度禁止执行 loop sync --adopt-log（I5）", "冷机写入日志接管仅允许由搭档执行"
        if subcmd == "record" and subarg not in ("ask", "confirm", "bell", "follow"):
            return False, f"调度禁止执行 loop record {subarg}", "调度只允许记 ask/confirm/bell/follow"
    elif role == "搭档":
        if subcmd not in ("init", "new", "design", "reask", "ask-downgrade", "void", "merge", "close", "sync", "record"):
            return False, f"搭档禁止执行 loop {subcmd}", "请由调度或对应工作会话执行该命令"
        if subcmd == "merge":
            if _has_flag_token(rest, "--update-branch") and (
                not _has_flag_token(rest, "--mainline") or _has_flag_token(rest, "--action")
            ):
                return (
                    False,
                    "loop merge --update-branch 必须与 --mainline 同用且与 --action 互斥",
                    "请使用 loop merge --mainline --update-branch --issue <仓#号>（禁止混用 --action）",
                )
            if not _has_flag_token(rest, "--mainline") or _has_flag_token(rest, "--action"):
                return (
                    False,
                    "搭档仅允许执行 loop merge --mainline（禁止阶段合基线或混用 --action）（I5）",
                    "阶段合进基线由调度执行 loop merge --action；受控合主干请使用 loop merge --mainline",
                )
        if subcmd == "sync" and _has_flag_token(rest, "--cleanup-obsolete-prs"):
            return False, "搭档禁止执行 loop sync --cleanup-obsolete-prs（I5）", "废弃旧 PR 清理补偿仅允许由调度执行"
        if subcmd == "record" and subarg not in ("intake", "plan", "run", "confirm", "follow", "problem"):
            return False, f"搭档禁止执行 loop record {subarg}", "搭档只允许记 intake/plan/run/confirm/follow/problem"
    else:
        return False, f"未识别的 Loop 角色目录，禁止执行 loop {subcmd}", "请在合法角色或工作目录下运行"
    return True, "放行", ""


def _is_readonly_issue_develop(args: Sequence[str]) -> bool:
    list_mode = False
    read_value_opts = {"-i", "--issue-repo", "-R", "--repo", "-H", "--hostname"}
    remaining = iter(args)
    for tok in remaining:
        if tok == "--":
            break
        if not tok.startswith("-") or tok == "-":
            continue
        flag, sep, value = tok.partition("=")
        if flag in {"-l", "--list"}:
            if not sep or value in {"1", "t", "T", "true", "TRUE", "True"}:
                list_mode = True
            elif value in {"0", "f", "F", "false", "FALSE", "False"}:
                list_mode = False
            else:
                return False
        elif flag in read_value_opts:
            if not sep and next(remaining, None) is None:
                return False
        elif not tok.startswith(("-i", "-R", "-H")):
            return False
    return list_mode


def evaluate_forge_cli(exe: str, tokens: Sequence[str], *, role: str | None = None) -> tuple[bool, str, str]:
    """Evaluate `gh` / `glab` commands after skipping global flags (-R/--repo/-H/--hostname)."""
    write_subcmds = _GH_WRITE_SUBCMDS if exe == "gh" else _GLAB_WRITE_SUBCMDS
    follow_blocked = _GH_FOLLOW_BLOCKED_SUBCMDS if exe == "gh" else _GLAB_FOLLOW_BLOCKED_SUBCMDS
    pos: list[tuple[int, str]] = []
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            break
        if tok in {"-R", "--repo", "-H", "--hostname"}:
            i += 2 if i + 1 < len(tokens) else 1
            continue
        if tok.startswith(("--repo=", "--hostname=", "-R", "-H")) and tok not in {"-R", "-H"}:
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        pos.append((i, tok.lower()))
        if len(pos) >= 2:
            break
        i += 1

    if not pos:
        return True, "放行", ""
    sub1_idx, sub1 = pos[0]
    sub2 = pos[1][1] if len(pos) > 1 else ""

    if sub1 == "api":
        api_args = list(tokens[sub1_idx + 1 :])
        explicit_method: str | None = None
        has_input = has_field = False
        j = 0
        while j < len(api_args):
            tok = api_args[j]
            if tok in {"-X", "--method"}:
                if j + 1 < len(api_args):
                    explicit_method = api_args[j + 1].upper()
                    j += 2
                else:
                    j += 1
                continue
            if tok.startswith("--method="):
                explicit_method = tok.split("=", 1)[1].upper()
            elif tok.startswith("-X") and len(tok) > 2:
                explicit_method = tok[2:].upper()
            elif tok in {"--input", "--form"} or tok.startswith(("--input=", "--form=")):
                has_input = True
                if tok in {"--input", "--form"} and j + 1 < len(api_args):
                    j += 2
                    continue
            elif tok in {"-f", "-F", "--field", "--raw-field"}:
                has_field = True
                j += 2 if j + 1 < len(api_args) else 1
                continue
            elif tok.startswith(("--field=", "--raw-field=")) or (
                not tok.startswith("--") and len(tok) > 2 and tok[:2] in {"-f", "-F"}
            ):
                has_field = True
            j += 1

        is_write_api = has_input or (
            explicit_method not in {"GET", "HEAD"} if explicit_method is not None else has_field
        )
        if is_write_api:
            if AUTO_CLOSE_RE.search(" ".join(api_args)):
                return False, "拦截自动关单关键词（Closes/Fixes/Resolves #n）", "请改用 Loop: <仓>#<号>"
            return False, f"拦截 {exe} api 写操作", "请改用对应 loop 命令"
        return True, "放行", ""

    if exe == "gh" and (sub1, sub2) == ("issue", "develop"):
        sub2_idx = pos[1][0]
        dev_args = [*tokens[1:sub1_idx], *tokens[sub1_idx + 1 : sub2_idx], *tokens[sub2_idx + 1 :]]
        if _is_readonly_issue_develop(dev_args):
            return True, "放行", ""
        if AUTO_CLOSE_RE.search(" ".join(tokens[1:])):
            return False, "拦截自动关单关键词（Closes/Fixes/Resolves #n）", "请改用 Loop: <仓>#<号>"
        return False, "拦截 gh 写平台命令（gh issue develop）", "Git 平台写入只允许走 loop 命令（仅只读查询允许 gh issue develop --list/-l）"

    if (sub1, sub2) in write_subcmds:
        if AUTO_CLOSE_RE.search(" ".join(tokens[1:])):
            return False, "拦截自动关单关键词（Closes/Fixes/Resolves #n）", "请改用 Loop: <仓>#<号>"
        return False, f"拦截 {exe} 写平台命令（{exe} {sub1} {sub2}）", "Git 平台写入只允许走 loop 命令"
    if role == "跟进" and (sub1, sub2) in follow_blocked:
        return False, f"跟进会话禁止执行改写本地工作区的 {exe} 命令（{exe} {sub1} {sub2}）", "跟进会话只允许只读排查，禁止检出分支或克隆仓库"
    return True, "放行", ""


def _evaluate_lark_send_reminder(args: Sequence[str], role: str | None) -> tuple[bool, str, str]:
    """D1-A minimal nudge: block direct `lark-cli im +messages-send` / `+messages-reply`."""
    pos: list[str] = []
    i = 0
    while i < len(args) and len(pos) < 2:
        tok = args[i]
        if tok == "--":
            pos.extend(a.lower() for a in args[i + 1 : i + 1 + (2 - len(pos))])
            break
        if tok in _LARK_GLOBAL_VALUE_OPTS:
            i += 2 if i + 1 < len(args) else 1
            continue
        if tok.startswith("-") and tok != "-":
            i += 1
            continue
        pos.append(tok.lower())
        i += 1
    if len(pos) >= 2 and pos[0] == "im" and pos[1] in _LARK_SEND_SUBCMDS:
        who = f"{role}会话" if role else "Loop 根目录内会话"
        return (
            False,
            f"{who}拦截直接发群命令 lark-cli im {pos[1]}",
            "请改用受控命令 `loop follow send` 向已授权绑定群发送消息",
        )
    return True, "放行", ""


@dataclass(frozen=True)
class _EvalCtx:
    role: str | None
    unit_id: str | None
    shell: str
    cwd: str | None
    env_git_dir: str | None
    depth: int
    git_context_resolver: Callable[..., GitContext] | None
    extra_protected_branches: Collection[str] | None
    load_tracks: Callable[[], TrackConfig | None]
    management_hint: str | None = None


def _load_tracks(
    config_path: str | Path | None, session_root: str | None, part_repo: str | None,
) -> TrackConfig | None:
    from .track_rules import parse_repo_tracks

    path = config_path or os.environ.get("LOOP_CONFIG")
    config_file = Path(path) if path else Path(active_loop_home()) / ".loop-config.json"
    if not config_file.is_file() and not path:
        return None
    config = json.loads(config_file.read_text(encoding="utf-8"))
    entries = config.get("repos_config", {})
    repos = {}
    for name, entry in entries.items():
        key = name.strip().casefold()
        if not key or key in repos or not isinstance(entry, Mapping):
            raise ValueError(f"repos_config 仓库名重复或配置非法：{name}")
        repos[key] = parse_repo_tracks(entry, repo=name)
    if not any(r.tracks for r in repos.values()):
        return None
    paths = {}
    for name, entry in entries.items():
        for key in ("local_path", "path", "dir"):
            if entry.get(key):
                paths[Path(entry[key]).expanduser().resolve()] = name
    for name, directory in (config.get("repo_dirs") or {}).items():
        if directory:
            paths[Path(directory).expanduser().resolve()] = name
    return TrackConfig(repos, paths, session_root, part_repo)


def _evaluate_tokens(tokens: list[str], ctx: _EvalCtx) -> tuple[bool, str, str]:
    if ctx.depth > _MAX_WRAPPER_DEPTH:
        return False, f"拦截过深嵌套命令（超过最大递归层数 {_MAX_WRAPPER_DEPTH}）", "请简化命令，勿多层嵌套包装执行"
    if not tokens:
        return True, "放行", ""

    idx, env_git_dir = 0, ctx.env_git_dir
    while idx < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[idx]):
        k, _, v = tokens[idx].partition("=")
        if k == "GIT_DIR":
            env_git_dir = v if v else None
        idx += 1
    if idx >= len(tokens):
        return True, "放行", ""
    tokens = tokens[idx:]
    if env_git_dir != ctx.env_git_dir:
        ctx = dataclasses.replace(ctx, env_git_dir=env_git_dir)

    exe = _normalize_exe_name(tokens[0])

    if exe in {"env", "command", "exec"}:
        i = 1
        cwd = ctx.cwd
        while i < len(tokens) and tokens[i].startswith("-"):
            arg = tokens[i]
            i += 1
            if arg == "--":
                break
            if exe == "command" and re.fullmatch(r"-[pvV]*[vV][pvV]*", arg):
                return True, "放行", ""
            if exe == "env":
                if arg.startswith("--"):
                    option, sep, value = arg.partition("=")
                    attached = bool(sep)
                else:
                    prefix = re.match(r"-[i0v]*", arg).group()
                    if arg == "-" or "i" in prefix:
                        env_git_dir = None
                    rest = arg[len(prefix):]
                    option, value = "-" + rest[:1], rest[1:]
                    attached = bool(value)
                if option in {"-S", "--split-string"}:
                    return False, "无法静态检查 env 拆分命令", "请直接传入命令与参数"
                if option in {"-u", "--unset", "-C", "--chdir", "-P", "-a", "--argv0"} and not attached and i < len(tokens):
                    value = tokens[i]
                    i += 1
                if option in {"-C", "--chdir"}:
                    cwd = _join_dir(cwd, value, physical=True)
                elif option == "--ignore-environment" or (option in {"-u", "--unset"} and value == "GIT_DIR"):
                    env_git_dir = None
            elif exe == "exec" and re.fullmatch(r"-[cl]*a", arg):
                i += 1
        return _evaluate_tokens(tokens[i:], dataclasses.replace(
            ctx, cwd=cwd, env_git_dir=env_git_dir, depth=ctx.depth + 1,
        ))

    if exe == "rtk":
        rest = tokens[1:]
        if rest and rest[0] == "bypass":
            rest = rest[1:]
        else:
            j = 0
            while j < len(rest) and rest[j] in {"-v", "--verbose", "-q", "--quiet", "-u", "--ultra-compact", "--"}:
                stop = rest[j] == "--"
                j += 1
                if stop:
                    break
            rest = rest[j:]
        return _evaluate_tokens(rest, dataclasses.replace(ctx, depth=ctx.depth + 1))

    if exe == "uv":
        unwrapped, cur_cwd = _unwrap_uv_run(tokens, ctx.cwd)
        if unwrapped is not None:
            return _evaluate_tokens(unwrapped, dataclasses.replace(ctx, cwd=cur_cwd, depth=ctx.depth + 1))
        return True, "放行", ""

    if _PYTHON_EXE_RE.match(exe):
        sub_idx = _find_python_loop_sub_idx(tokens)
        if sub_idx is not None:
            return _evaluate_loop_cli(
                tokens, sub_idx, ctx.role, unit_id=ctx.unit_id, management_hint=ctx.management_hint
            )
        return True, "放行", ""

    if exe in {"gh", "glab"}:
        return evaluate_forge_cli(exe, tokens, role=ctx.role)

    if exe == "git":
        return evaluate_git_command(
            tokens,
            ctx.role,
            effective_cwd=ctx.cwd,
            env_git_dir=ctx.env_git_dir,
            git_context_resolver=ctx.git_context_resolver,
            extra_protected_branches=ctx.extra_protected_branches,
            load_tracks=ctx.load_tracks,
        )

    if exe == "loop":
        return _evaluate_loop_cli(
            tokens, 1, ctx.role, unit_id=ctx.unit_id, management_hint=ctx.management_hint
        )

    if exe == "lark-cli":
        return _evaluate_lark_send_reminder(tokens[1:], ctx.role)

    return True, "放行", ""


def _evaluate_command(cmd_text: str, ctx: _EvalCtx) -> tuple[bool, str, str]:
    if not cmd_text or not cmd_text.strip():
        return True, "空命令放行", ""
    cur_ctx = ctx
    for seg in _split_shell_segments(cmd_text, shell=cur_ctx.shell):
        tokens = _tokenize_segment(seg, cur_ctx.shell)
        if not tokens:
            continue
        if _normalize_exe_name(tokens[0]) in {"cd", "set-location", "sl", "pushd"}:
            physical = False
            args = iter(tokens[1:])
            for arg in args:
                if arg == "--":
                    arg = next(args, "")
                elif arg.startswith("-"):
                    if re.fullmatch(r"-[LP]+", arg):
                        physical = arg.endswith("P")
                    continue
                if arg:
                    cur_ctx = dataclasses.replace(cur_ctx, cwd=_join_dir(cur_ctx.cwd, arg, physical=physical))
                break
            continue
        ok, reason, hint = _evaluate_tokens(tokens, cur_ctx)
        if not ok:
            return False, reason, hint
    return True, "放行", ""


def evaluate_guard_command(
    cmd_text: str | list[str],
    role: str | None,
    unit_id: str | None = None,
    shell: str = "auto",
    *,
    cwd: str | None = None,
    session_root: str | None = None,
    git_context_resolver: Callable[..., GitContext] | None = None,
    extra_forge_hosts: Collection[str] | None = None,
    extra_protected_branches: Collection[str] | None = None,
    config_path: str | Path | None = None,
    part_repo: str | None = None,
    management_hint: str | None = None,
) -> tuple[bool, str, str]:
    """Evaluate shell text or an argument vector. Returns (allowed, reason, hint)."""
    del extra_forge_hosts

    @cache
    def load_tracks() -> TrackConfig | None:
        return _load_tracks(config_path, session_root, part_repo)

    ctx = _EvalCtx(
        role=role,
        unit_id=unit_id,
        shell=shell,
        cwd=cwd,
        env_git_dir=None,
        load_tracks=load_tracks,
        depth=0,
        git_context_resolver=git_context_resolver,
        extra_protected_branches=extra_protected_branches,
        management_hint=management_hint,
    )
    if isinstance(cmd_text, str):
        return _evaluate_command(cmd_text, ctx)
    return _evaluate_tokens(cmd_text, ctx)


def cmd_guard(args: argparse.Namespace) -> int:
    """5.10 `loop guard` CLI handler (read-only; protocol-aware fail-closed, never rc=1)."""
    if getattr(args, "print_hook_paths", False):
        print(json.dumps(hook_script_paths(), ensure_ascii=False))
        return 0

    stdin_json = bool(getattr(args, "stdin_json", False))
    json_flag = bool(getattr(args, "json", False))
    cli_protocol = getattr(args, "protocol", None)

    eff_protocol: EffectiveProtocol = "exit-code" if stdin_json and not json_flag else "cli"
    try:
        requested = resolve_requested_protocol(cli_protocol)
        eff_protocol = resolve_effective_protocol(requested, stdin_json=stdin_json, json_flag=json_flag)
        _, internal_timeout = resolve_timeout_budgets()
    except Exception as exc:
        if cli_protocol in VALID_PROTOCOLS:
            eff_protocol = resolve_effective_protocol(cli_protocol, stdin_json=stdin_json, json_flag=json_flag)
        return emit_guard_fail_closed(eff_protocol, str(exc))

    def _hard_timeout_exit() -> None:
        rc = emit_guard_fail_closed(eff_protocol, f"guard 超过内部超时预算（{internal_timeout:.2f}s）")
        os._exit(rc)

    hard_cb = _hard_timeout_exit if os.environ.get("XXN_LOOP_GUARD_HARD_DEADLINE") == "1" else None

    try:
        with InternalDeadlineGuard(internal_timeout, hard_timeout_callback=hard_cb):
            eff_shell = getattr(args, "shell", "auto") or "auto"
            if eff_shell not in _VALID_SHELLS:
                raise ValueError(f"--shell 值非法: {eff_shell!r}")

            stdin_sr: Any = None
            stdin_has_sr = False
            top_cwd: str | None = None
            args_cwd: str | None = None
            workspace_paths: tuple[str, ...] = ()
            non_command_tool = False
            command: str | list[str]

            if stdin_json:
                raw_stdin = sys.stdin.read()
                check_deadline_exceeded()
                eff_protocol = resolve_effective_protocol(requested, stdin_json=True, json_flag=json_flag, raw_stdin=raw_stdin)
                parsed = parse_hook_stdin_payload(raw_stdin, valid_shells=_VALID_SHELLS)
                eff_protocol = resolve_effective_protocol(
                    requested, stdin_json=True, json_flag=json_flag, inferred_from_payload=parsed.inferred_protocol, raw_stdin=raw_stdin
                )
                stdin_sr, stdin_has_sr = parsed.stdin_session_root, parsed.stdin_has_session_root
                top_cwd, args_cwd, workspace_paths = parsed.top_cwd, parsed.args_cwd, parsed.workspace_paths
                if eff_shell == "auto" and parsed.stdin_shell is not None:
                    eff_shell = parsed.stdin_shell
                if parsed.kind == "non_command_tool":
                    non_command_tool, command = True, ""
                else:
                    assert parsed.command is not None
                    command = parsed.command
            else:
                cmd_parts = list(getattr(args, "command", None) or [])
                if cmd_parts and cmd_parts[0] == "--":
                    cmd_parts = cmd_parts[1:]
                command = cmd_parts if len(cmd_parts) > 1 else (cmd_parts[0] if cmd_parts else "")

            check_deadline_exceeded()
            scope = resolve_guard_scope(
                cwd=os.getcwd(),
                top_cwd=top_cwd,
                args_cwd=args_cwd,
                workspace_paths=workspace_paths,
                arg_session_root=getattr(args, "session_root", None),
                stdin_session_root=stdin_sr,
                stdin_has_session_root=stdin_has_sr,
                require_session_root=bool(getattr(args, "require_session_root", False)),
            )

            if non_command_tool:
                return emit_guard_allow(
                    eff_protocol,
                    GuardDecision(True, "非命令工具调用放行", outside_loop_home=scope.outside_loop_home, session_root_source=scope.session_root_source, non_command_tool=True),
                )

            if scope.state == "corrupt_claim_marker":
                decision = GuardDecision(
                    allowed=False,
                    reason=f"检测到损坏的认领标记，fail-closed 拦截：{scope.error or 'xxn-loop.json 无效'}",
                    hint="请排查或清理该 worktree 的 <gitdir>/xxn-loop.json 后重试",
                    role=None,
                    unit_id=None,
                    shell=eff_shell,
                    outside_loop_home=False,
                    session_root_source=scope.session_root_source,
                )
                return emit_guard_block(eff_protocol, decision)

            if scope.outside_loop_home:
                return emit_guard_allow(
                    eff_protocol,
                    GuardDecision(True, "工作目录在 Loop 根目录外，直接放行", outside_loop_home=True, session_root_source=scope.session_root_source),
                )

            canon_top = canonicalize_hook_dir(top_cwd, label="stdin.cwd") if top_cwd is not None else None
            canon_args = canonicalize_hook_dir(args_cwd, base_dir=canon_top, label="args.Cwd") if args_cwd is not None else None
            eval_cwd = canon_args if canon_args is not None else (canon_top if canon_top is not None else os.getcwd())

            check_deadline_exceeded()
            allowed, reason, hint = evaluate_guard_command(
                command,
                scope.role,
                scope.unit_id,
                shell=eff_shell,
                cwd=eval_cwd,
                session_root=scope.effective_root,
                part_repo=scope.part_repo,
                config_path=args.config if getattr(args, "_config_explicit", False) else None,
                management_hint=main_checkout_hint(scope.main_checkout) if scope.state == "claimed_worktree" else None,
            )
            check_deadline_exceeded()
            decision = GuardDecision(
                allowed=allowed, reason=reason, hint=hint, role=scope.role, unit_id=scope.unit_id,
                shell=eff_shell, outside_loop_home=False, session_root_source=scope.session_root_source,
            )
            return emit_guard_allow(eff_protocol, decision) if allowed else emit_guard_block(eff_protocol, decision)
    except GuardTimeoutError as exc:
        return emit_guard_fail_closed(eff_protocol, str(exc), prefix="LOOP GUARD FAIL-CLOSED")
    except Exception as exc:
        return emit_guard_fail_closed(eff_protocol, str(exc))
