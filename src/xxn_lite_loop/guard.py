"""5.10 `loop guard` security evaluator, session-root scope resolver, and CLI handler."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .guard_git import GitContext, evaluate_git_command, resolve_git_context
from .guard_http import (
    _HTTP_CLIENT_EXES,
    collect_forge_hosts,
    evaluate_forge_cli,
    extract_host_from_url,
    is_loopback_host,
    is_platform_http_url,
    parse_http_client_requests,
)
from .guard_follow import (
    evaluate_follow_command,
    find_write_redirection,
)
from .guard_lark import check_forbidden_follow_transport_env, evaluate_lark_cli
from .guard_wrappers import unwrap_process_wrapper
from .guard_shell import (
    ShellSyntaxAmbiguousError,
    _deescape_shell_text,
    _normalize_exe_name,
    _split_shell_segments,
    _split_shell_segments_with_seps,
    _tokenize_segment,
    extract_command_substitutions,
    find_python_loop_sub_idx,
    get_shell_dialect,
    is_balanced_outer_parens,
    is_python_exe,
    parse_start_process,
    resolve_relative_dir,
    unwrap_env_tokens,
    unwrap_powershell_command,
    unwrap_sudo_tokens,
    unwrap_uv_run_tokens,
    unwrap_xargs_tokens,
)
from .paths import (
    _is_valid_abs_session_root_syntax,
    active_loop_home,
    canonicalize_posix_path,
    classify_loop_workdir,
    is_windows_style_path,
    normalize_windows_abs_path,
)

__all__ = [
    "GitContext",
    "GuardDecision",
    "GuardScope",
    "_DESIGN_WRITE_FLAGS",
    "_LOOP_READONLY_CMDS",
    "_deescape_shell_text",
    "_normalize_exe_name",
    "_split_shell_segments",
    "_tokenize_segment",
    "cmd_guard",
    "discover_forge_hosts",
    "evaluate_guard_command",
    "hook_script_paths",
    "resolve_git_context",
    "resolve_guard_scope",
]

_MAX_WRAPPER_DEPTH = 8
_VALID_SHELLS = frozenset({"auto", "posix", "powershell", "cmd"})
_ENV_CLEAR_PRESERVE_KEYS = frozenset(
    {"PATH", "SYSTEMROOT", "COMSPEC", "PATHEXT", "TEMP", "TMP", "HOME", "USERPROFILE"}
)
_UNSET = object()

_LOOP_READONLY_CMDS = {
    "next", "status", "where", "reconcile", "doctor", "guard", "config", "follow", "retro",
    "design-check", "design-convert", "design-split", "template",
    "--help", "-h", "help",
}
_LOOP_GLOBAL_VALUE_FLAGS = frozenset(
    {"--store", "--config", "--forge", "--host-sessions", "--host-terminate-cmd"}
)
_DESIGN_WRITE_FLAGS = ("--out", "--out-body", "--out-companion", "--companion-out")


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    reason: str
    hint: str = ""
    role: str | None = None
    unit_id: str | None = None
    shell: str = "auto"
    outside_loop_home: bool = False
    session_root_source: str = "cwd_fallback"

    def to_dict(self) -> dict[str, Any]:
        if self.outside_loop_home:
            return {
                "allowed": True,
                "outside_loop_home": True,
                "session_root_source": self.session_root_source,
                "reason": self.reason,
            }
        return {
            "allowed": self.allowed,
            "role": self.role,
            "unit": self.unit_id,
            "shell": self.shell,
            "session_root_source": self.session_root_source,
            "reason": self.reason,
            "hint": self.hint,
        }


@dataclass(frozen=True)
class GuardScope:
    effective_root: str
    session_root_source: Literal["arg", "env", "stdin", "cwd_fallback"]
    outside_loop_home: bool
    role: str | None = None
    unit_id: str | None = None
    attempt: int | None = None
    issue_ref: str | None = None
    state: Literal["outside_loop_home", "in_loop_home_invalid_role", "valid_role"] = "outside_loop_home"


def hook_script_paths() -> dict[str, Any]:
    """Return canonical paths and existence flags for packaged POSIX & PowerShell guard hooks."""
    hooks_dir = (Path(__file__).resolve().parent / "hooks").resolve()
    posix_path = hooks_dir / "loop-guard.sh"
    ps_path = hooks_dir / "loop-guard.ps1"
    return {
        "posix": str(posix_path),
        "powershell": str(ps_path),
        "posix_exists": posix_path.is_file(),
        "powershell_exists": ps_path.is_file(),
    }


def _normalize_explicit_session_root(raw: Any, label: str) -> tuple[str, str]:
    if not isinstance(raw, str) or not _is_valid_abs_session_root_syntax(raw):
        raise ValueError(f"{label} 必须为合法规范绝对路径且不能留空或含首尾空白，收到: {raw!r}")
    if is_windows_style_path(raw):
        norm = normalize_windows_abs_path(raw)
        if norm is None:
            raise ValueError(f"{label} Windows 路径非法: {raw!r}")
        return norm, norm.lower()
    norm = canonicalize_posix_path(raw)
    return norm, norm


def resolve_guard_scope(
    *,
    cwd: str | None = None,
    arg_session_root: str | None = None,
    stdin_session_root: Any = None,
    stdin_has_session_root: bool = False,
    require_session_root: bool = False,
    env: Mapping[str, str] | None = None,
) -> GuardScope:
    """Resolve effective session root & Loop role scope per Blueprint §1.2 and §3.2.2."""
    active_loop_home()
    env_map = os.environ if env is None else env

    has_explicit_session_root = (
        arg_session_root is not None
        or "XXN_LOOP_SESSION_ROOT" in env_map
        or stdin_has_session_root
    )
    if has_explicit_session_root and env_map.get("XXN_LOOP_HOME") == "":
        raise ValueError("已提供会话启动根目录时，XXN_LOOP_HOME 不得为空字符串")

    explicit: list[tuple[Literal["arg", "env", "stdin"], str, str]] = []
    if arg_session_root is not None:
        norm, key = _normalize_explicit_session_root(arg_session_root, "--session-root")
        explicit.append(("arg", norm, key))
    if "XXN_LOOP_SESSION_ROOT" in env_map:
        norm, key = _normalize_explicit_session_root(env_map["XXN_LOOP_SESSION_ROOT"], "XXN_LOOP_SESSION_ROOT")
        explicit.append(("env", norm, key))
    if stdin_has_session_root:
        norm, key = _normalize_explicit_session_root(stdin_session_root, "stdin.session_root")
        explicit.append(("stdin", norm, key))

    if len(explicit) > 1:
        first_src, first_norm, first_key = explicit[0]
        for other_src, other_norm, other_key in explicit[1:]:
            if other_key != first_key:
                raise ValueError(
                    f"显式会话启动根目录冲突：{first_src}={first_norm!r} 与 {other_src}={other_norm!r} 不一致"
                )

    if explicit:
        source, effective_root, _ = explicit[0]
    else:
        if require_session_root:
            raise ValueError(
                "启用了 --require-session-root 但未提供显式会话启动根目录（--session-root / XXN_LOOP_SESSION_ROOT / stdin.session_root）"
            )
        source = "cwd_fallback"
        effective_root = cwd if cwd is not None else os.getcwd()

    cls = classify_loop_workdir(effective_root)
    if cls.state == "outside_loop_home":
        return GuardScope(effective_root=effective_root, session_root_source=source, outside_loop_home=True, state="outside_loop_home")
    if cls.state == "valid_role" and cls.context is not None:
        ctx = cls.context
        return GuardScope(
            effective_root=effective_root,
            session_root_source=source,
            outside_loop_home=False,
            role=ctx.role,
            unit_id=ctx.unit_id,
            attempt=ctx.attempt,
            issue_ref=ctx.issue_ref,
            state="valid_role",
        )
    return GuardScope(
        effective_root=effective_root,
        session_root_source=source,
        outside_loop_home=False,
        role=None,
        unit_id=None,
        state="in_loop_home_invalid_role",
    )


def _has_design_write_flag(cmd_tokens: Sequence[str]) -> bool:
    return any(tok in _DESIGN_WRITE_FLAGS or any(tok.startswith(f"{f}=") for f in _DESIGN_WRITE_FLAGS) for tok in cmd_tokens)


def _has_doctor_write_flag(cmd_tokens: Sequence[str]) -> bool:
    return any(tok == "--write-host-yaml" or tok.startswith("--write-host-yaml=") for tok in cmd_tokens)


def _has_follow_poll_cache_write_flag(cmd_tokens: Sequence[str]) -> bool:
    return any(tok == "--save-poll-cursor" or tok.startswith("--save-poll-cursor=") for tok in cmd_tokens)


def _has_retro_redact_write_flag(cmd_tokens: Sequence[str]) -> bool:
    return any(tok == "--out" or tok.startswith("--out=") for tok in cmd_tokens)


def _evaluate_loop_cli(tokens: Sequence[str], sub_start_idx: int, role: str | None) -> tuple[bool, str, str]:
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

    if subcmd == "doctor":
        if _has_doctor_write_flag(rest) and role != "搭档":
            return False, f"{role or '未识别角色'}会话禁止执行 loop doctor --write-host-yaml", "仅搭档会话或 Loop 根目录外终端允许写入 host.yaml"
        return True, "放行", ""

    if subcmd == "follow":
        if not rest or (subarg in {"-h", "--help"} and len(rest) == 1):
            return True, "放行", ""
        if subarg == "cursor":
            if _has_follow_poll_cache_write_flag(rest[1:]) and role not in {"跟进", "搭档"}:
                return False, f"{role or '未识别角色'}会话禁止执行 loop follow --save-poll-cursor", "仅跟进会话或搭档会话允许更新本地拉取水位缓存"
            return True, "放行", ""
        if subarg == "check-reply":
            return True, "放行", ""
        if subarg == "send":
            if role not in {"跟进", "搭档"}:
                return False, f"{role or '未识别角色'}会话禁止执行 loop follow send", "仅跟进会话或搭档会话允许经受控通道发送群回复"
            return True, "放行", ""
        return False, f"禁止执行未知的 loop follow 子命令 {subarg!r}", "仅允许 cursor / check-reply / send"

    if subcmd == "retro":
        if not rest or (subarg in {"-h", "--help"} and len(rest) == 1):
            return True, "放行", ""
        if subarg in {"metrics", "validate"}:
            return True, "放行", ""
        if subarg == "redact":
            if _has_retro_redact_write_flag(rest[1:]) and role not in {"复盘", "搭档"}:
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
        return False, f"禁止执行未知的 loop retro 子命令 {subarg!r}", "仅允许 metrics / validate / redact / apply"

    if subcmd in {"design-convert", "design-split"} and _has_design_write_flag(rest) and role == "跟进":
        return False, f"跟进会话禁止执行带写文件参数的 loop {subcmd}", f"跟进会话只允许只读预览 `loop {subcmd}` 或调用 `loop record follow --issue <仓#号>`"

    if subcmd in _LOOP_READONLY_CMDS:
        return True, "放行", ""

    if role in {"阶段", "修复", "复盘"}:
        if subcmd != "receipt":
            return False, f"{role}会话禁止执行 loop {subcmd}（R5-S1/I5）", "工作会话全周期只允许调用一次 loop receipt --brief <全限定key> --file <文件>"
    elif role == "裁决":
        if subcmd != "ruling":
            return False, f"裁决会话禁止执行 loop {subcmd}（R5-S1/I5）", "裁决会话全周期只允许调用一次 loop ruling --brief <全限定key> --file <文件>"
    elif role == "跟进":
        if not (subcmd == "record" and subarg == "follow"):
            return False, f"跟进会话禁止执行 loop {subcmd} {subarg}".strip(), "跟进会话只允许调用 loop record follow --issue <仓#号>"
    elif role == "巡检":
        if not (subcmd == "patrol" or (subcmd == "record" and subarg == "patrol")):
            return False, f"巡检禁止执行 loop {subcmd}", "巡检只允许调用 loop patrol 或 loop record patrol"
    elif role == "调度":
        if subcmd not in ("brief", "stop", "merge", "close", "sync", "record"):
            return False, f"调度禁止执行 loop {subcmd}", "请由对应角色执行该命令"
        if subcmd == "record" and subarg not in ("ask", "confirm", "bell", "follow"):
            return False, f"调度禁止执行 loop record {subarg}", "调度只允许记 ask/confirm/bell/follow"
    elif role == "搭档":
        if subcmd not in ("init", "new", "design", "reask", "ask-downgrade", "void", "close", "sync", "record"):
            return False, f"搭档禁止执行 loop {subcmd}", "请由调度或对应工作会话执行该命令"
        if subcmd == "sync" and any(tok == "--cleanup-obsolete-prs" or tok.startswith("--cleanup-obsolete-prs=") for tok in rest):
            return False, "搭档禁止执行 loop sync --cleanup-obsolete-prs（I5）", "废弃旧 PR 清理补偿仅允许由调度执行"
        if subcmd == "record" and subarg not in ("plan", "run", "confirm", "follow", "problem"):
            return False, f"搭档禁止执行 loop record {subarg}", "搭档只允许记 plan/run/confirm/follow/problem"
    else:
        return False, f"未识别的 Loop 角色目录，禁止执行 loop {subcmd}", "请在合法角色或工作目录下运行"
    return True, "放行", ""


def _build_effective_env(
    env_set: Sequence[tuple[str, str]],
    env_unset: frozenset[str],
    env_clear: bool,
) -> dict[str, str] | None:
    if not env_set and not env_unset and not env_clear:
        return None
    if env_clear:
        env = {k: v for k, v in os.environ.items() if k.upper() in _ENV_CLEAR_PRESERVE_KEYS}
    else:
        env = os.environ.copy()
    if env_unset:
        if os.name == "nt":
            unset_upper = {k.upper() for k in env_unset}
            for k in list(env):
                if k.upper() in unset_upper:
                    env.pop(k, None)
        else:
            for k in env_unset:
                env.pop(k, None)
    for k, v in env_set:
        env[k] = v
    return env


def discover_forge_hosts(
    *,
    cwd: str | None = None,
    session_root: str | None = None,
    env_git_dir: str | None = None,
    git_context_resolver: Callable[..., GitContext] | None = None,
    extra_forge_hosts: Collection[str] | None = None,
    config_path: str | Path | None = None,
    env_override: Mapping[str, str] | None = None,
) -> frozenset[str]:
    """Merge read-only forge hosts from built-ins, env, config, cwd repo, and session_root repo(s)."""
    remote_hosts: set[str] = set()
    seen_dirs: dict[str, GitContext] = {}

    def _query_dir(target_dir: str | None, git_dir: str | None, *, ignore_env_git_dir: bool = False) -> GitContext:
        key = f"{target_dir or ''}|{git_dir or ''}|{int(ignore_env_git_dir)}"
        if key in seen_dirs:
            return seen_dirs[key]
        if git_context_resolver is None:
            ctx = resolve_git_context(
                target_dir,
                git_dir,
                None,
                env_override=env_override,
                ignore_env_git_dir=ignore_env_git_dir,
            )
        else:
            ctx = git_context_resolver(target_dir, git_dir, None)
        seen_dirs[key] = ctx
        remote_hosts.update(ctx.remote_hosts)
        return ctx

    _query_dir(cwd, env_git_dir, ignore_env_git_dir=False)
    if session_root:
        sr_ctx = _query_dir(session_root, None, ignore_env_git_dir=True)
        if not sr_ctx.is_git_repo and os.path.isdir(session_root):
            try:
                children = sorted(Path(session_root).iterdir(), key=lambda p: p.name)
            except OSError:
                children = []
            for child in children:
                if child.is_dir() and (child / ".git").exists():
                    _query_dir(str(child), None, ignore_env_git_dir=True)

    return collect_forge_hosts(
        remote_hosts=remote_hosts,
        extra_forge_hosts=extra_forge_hosts,
        config_path=config_path,
    )


@dataclass(frozen=True)
class _EvalCtx:
    role: str | None
    unit_id: str | None
    shell: str
    cwd: str | None
    session_root: str | None
    env_git_dir: str | None
    depth: int
    git_context_resolver: Callable[..., GitContext] | None
    extra_forge_hosts: Collection[str] | None
    extra_protected_branches: Collection[str] | None
    config_path: str | Path | None
    env_set: tuple[tuple[str, str], ...] = ()
    env_unset: frozenset[str] = frozenset()
    env_clear: bool = False

    def next(
        self,
        *,
        shell: str | None = None,
        cwd: str | None = None,
        env_git_dir: Any = _UNSET,
        env_set: tuple[tuple[str, str], ...] | None = None,
        env_unset: frozenset[str] | None = None,
        env_clear: bool | None = None,
        inc_depth: bool = True,
    ) -> _EvalCtx:
        return _EvalCtx(
            role=self.role,
            unit_id=self.unit_id,
            shell=self.shell if shell is None else shell,
            cwd=self.cwd if cwd is None else cwd,
            session_root=self.session_root,
            env_git_dir=self.env_git_dir if env_git_dir is _UNSET else env_git_dir,
            depth=self.depth + (1 if inc_depth else 0),
            git_context_resolver=self.git_context_resolver,
            extra_forge_hosts=self.extra_forge_hosts,
            extra_protected_branches=self.extra_protected_branches,
            config_path=self.config_path,
            env_set=self.env_set if env_set is None else env_set,
            env_unset=self.env_unset if env_unset is None else env_unset,
            env_clear=self.env_clear if env_clear is None else env_clear,
        )


def _ambiguous_syntax_block(exc: ShellSyntaxAmbiguousError) -> tuple[bool, str, str]:
    return (
        False,
        f"拦截未闭合或歧义命令语法（{exc}）",
        "命令包含未闭合引号或方言歧义转义，请改写为明确的静态参数",
    )


def _evaluate_tokens(tokens: list[str], ctx: _EvalCtx) -> tuple[bool, str, str]:
    if ctx.depth > _MAX_WRAPPER_DEPTH:
        return False, f"拦截过深嵌套命令（超过最大递归层数 {_MAX_WRAPPER_DEPTH}）", "请简化命令，勿多层嵌套包装执行"
    if not tokens:
        return True, "放行", ""

    idx, env_git_dir = 0, ctx.env_git_dir
    cur_set = dict(ctx.env_set)
    cur_unset = set(ctx.env_unset)
    while idx < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[idx]):
        k, _, v = tokens[idx].partition("=")
        cur_set[k] = v
        cur_unset.discard(k)
        if k == "GIT_DIR":
            env_git_dir = v if v else None
        idx += 1
    if idx >= len(tokens):
        return True, "放行", ""
    tokens = tokens[idx:]
    new_set = tuple(cur_set.items())
    new_unset = frozenset(cur_unset)
    if env_git_dir != ctx.env_git_dir or new_set != ctx.env_set or new_unset != ctx.env_unset:
        ctx = ctx.next(env_git_dir=env_git_dir, env_set=new_set, env_unset=new_unset, inc_depth=False)
    exe = _normalize_exe_name(tokens[0])

    if exe == "eval":
        return False, "拦截 eval 动态执行", "禁止使用 eval 绕过守门，请直接调用授权 loop 命令"
    if exe in {"invoke-expression", "iex"}:
        return False, "拦截 PowerShell 动态执行（Invoke-Expression/iex）", "禁止绕过守门动态拼接执行，请直接调用授权 loop 命令"
    if exe in {"&", "."} and len(tokens) > 1 and tokens[1].lstrip("(").startswith("$"):
        return False, f"拦截 PowerShell 变量间接调用（{exe} $var）", "请直接执行明确的只读或授权 loop 命令"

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
        return _evaluate_tokens(rest, ctx.next())

    if exe == "env":
        try:
            rest, cur_cwd, cur_git_dir, env_set, env_unset, env_clear = unwrap_env_tokens(
                tokens,
                ctx.cwd,
                ctx.env_git_dir,
                env_set=dict(ctx.env_set),
                env_unset=set(ctx.env_unset),
                env_clear=ctx.env_clear,
            )
        except ShellSyntaxAmbiguousError as exc:
            return _ambiguous_syntax_block(exc)
        return _evaluate_tokens(
            rest,
            ctx.next(
                cwd=cur_cwd,
                env_git_dir=cur_git_dir,
                env_set=tuple(env_set.items()),
                env_unset=env_unset,
                env_clear=env_clear,
            ),
        )

    if exe == "command":
        j = 1
        while j < len(tokens):
            tok = tokens[j]
            if tok == "--":
                j += 1
                break
            if tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
                if "v" in tok[1:] or "V" in tok[1:]:
                    return True, "放行", ""
                j += 1
                continue
            break
        return _evaluate_tokens(tokens[j:], ctx.next())

    env_block = check_forbidden_follow_transport_env(ctx.env_set, tokens=tokens, exe=exe, role=ctx.role)
    if env_block is not None:
        return env_block

    unwrapped_proc = unwrap_process_wrapper(exe, tokens)
    if unwrapped_proc is not None:
        return _evaluate_tokens(unwrapped_proc, ctx.next())

    if exe == "sudo":
        rest, cur_cwd = unwrap_sudo_tokens(tokens, ctx.cwd)
        return _evaluate_tokens(rest, ctx.next(cwd=cur_cwd))

    if exe == "xargs":
        rem = unwrap_xargs_tokens(tokens)
        return _evaluate_tokens(rem, ctx.next())

    if exe == "cmd":
        for i, tok in enumerate(tokens[1:], start=1):
            if tok.lower() in {"/c", "/k"}:
                inner = " ".join(tokens[i + 1 :])
                return _evaluate_command(inner, ctx.next(shell="cmd")) if inner else (True, "放行", "")
        return True, "放行", ""

    if exe in {"sh", "bash", "zsh"}:
        j = 1
        while j < len(tokens):
            tok = tokens[j]
            if tok == "--":
                break
            if tok in {"-o", "+o", "--rcfile", "--init-file"}:
                j += 2 if j + 1 < len(tokens) else 1
            elif re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", tok):
                return _evaluate_command(tokens[j + 1], ctx.next(shell="posix")) if j + 1 < len(tokens) else (True, "放行", "")
            elif tok.startswith(("-", "+")):
                j += 1
            else:
                break
        return True, "放行", ""

    if exe in {"powershell", "pwsh"}:
        is_encoded, inner, cur_cwd = unwrap_powershell_command(tokens, ctx.cwd)
        if is_encoded:
            return False, "拦截 PowerShell 编码命令执行（-EncodedCommand）", "禁止使用 -EncodedCommand/-enc/-ec/-e 绕过守门，请直接执行明文授权命令"
        return _evaluate_command(inner, ctx.next(shell="powershell", cwd=cur_cwd)) if inner else (True, "放行", "")

    if exe in {"start-process", "saps"}:
        cur_cwd, prog, arg_str, raw_args = parse_start_process(tokens, ctx.cwd)
        if "$" in prog:
            return False, "拦截 Start-Process 变量目标", "禁止动态目标执行，请使用静态命令参数"
        if any("$" in a for a in raw_args):
            return False, "拦截 Start-Process 变量参数", "禁止动态参数拼接执行，请使用静态命令参数"
        return _evaluate_command(f"{prog} {arg_str}".strip(), ctx.next(shell="powershell", cwd=cur_cwd)) if prog else (True, "放行", "")

    if exe == "uv":
        unwrapped, cur_cwd = unwrap_uv_run_tokens(tokens, ctx.cwd)
        return _evaluate_tokens(unwrapped, ctx.next(cwd=cur_cwd)) if unwrapped is not None else (True, "放行", "")

    if is_python_exe(exe):
        sub_idx = find_python_loop_sub_idx(tokens)
        if sub_idx is not None:
            loop_env_block = check_forbidden_follow_transport_env(ctx.env_set, is_loop_cmd=True, role=ctx.role)
            return loop_env_block if loop_env_block is not None else _evaluate_loop_cli(tokens, sub_idx, ctx.role)
        return True, "放行", ""

    if exe in _HTTP_CLIENT_EXES:
        base_hosts: frozenset[str] | None = None
        all_hosts: frozenset[str] | None = None
        for method, is_write, urls in parse_http_client_requests(exe, tokens):
            if not is_write:
                continue
            if ctx.role == "跟进":
                return False, f"跟进会话禁止执行写 HTTP 请求（{exe} {method}）", "跟进会话严禁写环境数据或直连写平台接口，只允许只读排查"
            if base_hosts is None:
                base_hosts = collect_forge_hosts(extra_forge_hosts=ctx.extra_forge_hosts, config_path=ctx.config_path)
            if any(is_platform_http_url(u, base_hosts) for u in urls):
                return False, f"拦截直连托管平台写 HTTP 请求（{exe} {method}）", "请勿直连托管平台 API，改用对应 loop 命令"
            non_loopback_urls = [u for u in urls if not is_loopback_host(extract_host_from_url(u))]
            if non_loopback_urls:
                if all_hosts is None:
                    all_hosts = discover_forge_hosts(
                        cwd=ctx.cwd,
                        session_root=ctx.session_root,
                        env_git_dir=ctx.env_git_dir,
                        git_context_resolver=ctx.git_context_resolver,
                        extra_forge_hosts=ctx.extra_forge_hosts,
                        config_path=ctx.config_path,
                        env_override=_build_effective_env(ctx.env_set, ctx.env_unset, ctx.env_clear),
                    )
                if any(is_platform_http_url(u, all_hosts) for u in non_loopback_urls):
                    return False, f"拦截直连托管平台写 HTTP 请求（{exe} {method}）", "请勿直连托管平台 API，改用对应 loop 命令"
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
            effective_env=_build_effective_env(ctx.env_set, ctx.env_unset, ctx.env_clear),
        )

    if exe == "loop":
        loop_env_block = check_forbidden_follow_transport_env(ctx.env_set, is_loop_cmd=True, role=ctx.role)
        return loop_env_block if loop_env_block is not None else _evaluate_loop_cli(tokens, 1, ctx.role)

    if exe == "lark-cli":
        return evaluate_lark_cli(tokens[1:], role=ctx.role)

    if ctx.role == "跟进":
        return evaluate_follow_command(exe, tokens[1:])

    return True, "放行", ""


def _evaluate_command(cmd_text: str, ctx: _EvalCtx) -> tuple[bool, str, str]:
    if ctx.depth > _MAX_WRAPPER_DEPTH:
        return False, f"拦截过深嵌套命令（超过最大递归层数 {_MAX_WRAPPER_DEPTH}）", "请简化命令，勿多层嵌套包装执行"
    if not cmd_text or not cmd_text.strip():
        return True, "空命令放行", ""

    cur_ctx = ctx
    try:
        for raw_seg, trailing_sep in _split_shell_segments_with_seps(cmd_text, shell=cur_ctx.shell):
            stripped_raw = raw_seg.strip()
            if is_balanced_outer_parens(stripped_raw, cur_ctx.shell):
                ok, reason, hint = _evaluate_command(stripped_raw[1:-1].strip(), cur_ctx.next())
                if not ok:
                    return False, reason, hint
                continue

            for inner in extract_command_substitutions(raw_seg, cur_ctx.shell):
                ok, reason, hint = _evaluate_command(inner, cur_ctx.next())
                if not ok:
                    return False, reason, hint

            if cur_ctx.role == "跟进":
                redir = find_write_redirection(raw_seg, cur_ctx.shell)
                if redir is not None:
                    return (
                        False,
                        f"跟进会话禁止输出重定向写文件（{redir}）",
                        "跟进会话严格只读，禁止通过重定向写入文件（仅允许 /dev/null、NUL 或文件描述符复制如 2>&1）",
                    )

            seg = _deescape_shell_text(raw_seg, cur_ctx.shell)
            if not seg:
                continue
            if is_balanced_outer_parens(seg, cur_ctx.shell):
                ok, reason, hint = _evaluate_command(seg[1:-1].strip(), cur_ctx.next())
                if not ok:
                    return False, reason, hint
                continue
            if re.match(r"^(?:&|\.)\s*(?:\$|\(\s*\$)", seg):
                return False, "拦截 PowerShell 变量间接调用（& $var / . $var）", "请直接执行明确的只读或授权 loop 命令"
            if re.match(r"^(?:invoke-expression|iex)\b", seg, re.IGNORECASE):
                return False, "拦截 PowerShell 动态执行（Invoke-Expression/iex）", "禁止绕过守门动态拼接执行，请直接调用授权 loop 命令"

            m_call = re.match(r"^&\s*(.+)$", seg)
            if m_call:
                ok, reason, hint = _evaluate_command(m_call.group(1).strip(), cur_ctx.next())
                if not ok:
                    return False, reason, hint
                continue

            tokens = _tokenize_segment(seg, cur_ctx.shell)
            if not tokens:
                continue

            if _normalize_exe_name(tokens[0]) in {"cd", "set-location", "sl", "pushd"}:
                if not (trailing_sep == "&" and get_shell_dialect(cur_ctx.shell).name != "cmd"):
                    target = next((t for t in tokens[1:] if not t.startswith("-")), None)
                    if target:
                        cur_ctx = cur_ctx.next(cwd=resolve_relative_dir(cur_ctx.cwd, target), inc_depth=False)
                continue

            ok, reason, hint = _evaluate_tokens(tokens, cur_ctx)
            if not ok:
                return False, reason, hint
    except ShellSyntaxAmbiguousError as exc:
        return _ambiguous_syntax_block(exc)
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
) -> tuple[bool, str, str]:
    """Evaluate shell text or an argument vector. Returns (allowed, reason, hint)."""
    ctx = _EvalCtx(
        role=role,
        unit_id=unit_id,
        shell=shell,
        cwd=cwd,
        session_root=session_root if session_root is not None else cwd,
        env_git_dir=None,
        depth=0,
        git_context_resolver=git_context_resolver,
        extra_forge_hosts=extra_forge_hosts,
        extra_protected_branches=extra_protected_branches,
        config_path=config_path,
    )
    if isinstance(cmd_text, str):
        return _evaluate_command(cmd_text, ctx)
    return _evaluate_tokens(cmd_text, ctx)


def _parse_stdin_json_payload(raw_text: str) -> tuple[str, Any, bool, str | None, str | None]:
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"--stdin-json 输入不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("--stdin-json 输入必须是 JSON 对象")

    cmd_val: Any = None
    found_cmd = False
    if "command" in data:
        cmd_val, found_cmd = data["command"], True
    elif "cmd" in data:
        cmd_val, found_cmd = data["cmd"], True
    elif isinstance(data.get("tool_input"), dict) and "command" in data["tool_input"]:
        cmd_val, found_cmd = data["tool_input"]["command"], True
    if not found_cmd or not isinstance(cmd_val, str):
        raise ValueError("--stdin-json 缺少有效的字符串命令字段（command / cmd / tool_input.command）")

    has_sr = "session_root" in data
    sr_val = data.get("session_root") if has_sr else None

    stdin_cwd: str | None = None
    if "cwd" in data and data["cwd"] is not None:
        if not isinstance(data["cwd"], str) or not data["cwd"].strip():
            raise ValueError("--stdin-json 中 cwd 字段必须为非空字符串")
        stdin_cwd = data["cwd"]

    stdin_shell: str | None = None
    if "shell" in data and data["shell"] is not None:
        if not isinstance(data["shell"], str) or data["shell"] not in _VALID_SHELLS:
            raise ValueError(f"--stdin-json 中 shell 字段非法: {data['shell']!r}")
        stdin_shell = data["shell"]

    return cmd_val, sr_val, has_sr, stdin_cwd, stdin_shell


def cmd_guard(args: argparse.Namespace) -> int:
    """5.10 `loop guard` CLI handler (read-only; rc=0 allow, rc=2 block, rc=1 invalid input/env)."""
    if getattr(args, "print_hook_paths", False):
        print(json.dumps(hook_script_paths(), ensure_ascii=False))
        return 0

    eff_shell = getattr(args, "shell", "auto") or "auto"
    stdin_sr: Any = None
    stdin_has_sr = False
    stdin_cwd: str | None = None
    command: str | list[str]

    try:
        if getattr(args, "stdin_json", False):
            command, stdin_sr, stdin_has_sr, stdin_cwd, stdin_shell = _parse_stdin_json_payload(sys.stdin.read())
            if eff_shell == "auto" and stdin_shell is not None:
                eff_shell = stdin_shell
        else:
            cmd_parts = list(getattr(args, "command", None) or [])
            if cmd_parts and cmd_parts[0] == "--":
                cmd_parts = cmd_parts[1:]
            command = cmd_parts if len(cmd_parts) > 1 else (cmd_parts[0] if cmd_parts else "")

        eval_cwd = stdin_cwd if stdin_cwd is not None else os.getcwd()
        scope = resolve_guard_scope(
            cwd=eval_cwd,
            arg_session_root=getattr(args, "session_root", None),
            stdin_session_root=stdin_sr,
            stdin_has_session_root=stdin_has_sr,
            require_session_root=bool(getattr(args, "require_session_root", False)),
        )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if scope.outside_loop_home:
        decision = GuardDecision(
            allowed=True,
            reason="工作目录在 Loop 根目录外，直接放行",
            outside_loop_home=True,
            session_root_source=scope.session_root_source,
        )
        print(json.dumps(decision.to_dict(), ensure_ascii=False))
        return 0

    allowed, reason, hint = evaluate_guard_command(
        command,
        scope.role,
        scope.unit_id,
        shell=eff_shell,
        cwd=eval_cwd,
        session_root=scope.effective_root,
        config_path=getattr(args, "config", None),
    )
    decision = GuardDecision(
        allowed=allowed,
        reason=reason,
        hint=hint,
        role=scope.role,
        unit_id=scope.unit_id,
        shell=eff_shell,
        outside_loop_home=False,
        session_root_source=scope.session_root_source,
    )
    print(json.dumps(decision.to_dict(), ensure_ascii=False))
    if not allowed:
        print(f"GUARD BLOCKED: {reason}（{hint}）", file=sys.stderr)
        return 2
    return 0
