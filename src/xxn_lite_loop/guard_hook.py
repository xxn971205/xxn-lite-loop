"""5.10 Host-neutral hook protocol adapter, payload classifier, scope resolver, and internal deadline guard."""

from __future__ import annotations

import json
import math
import ntpath
import os
import re
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal, TextIO

from .paths import (
    _is_valid_abs_session_root_syntax,
    active_loop_home,
    canonicalize_posix_path,
    is_windows_style_path,
    normalize_windows_abs_path,
)
from .session_context import SessionContext, classify_path_context

__all__ = [
    "DECISION_JSON_FALLBACK_REASON",
    "DEFAULT_GUARD_TIMEOUT_SECONDS",
    "EffectiveProtocol",
    "GuardDecision",
    "GuardProtocol",
    "GuardScope",
    "GuardTimeoutError",
    "InternalDeadlineGuard",
    "ParsedHookPayload",
    "VALID_PROTOCOLS",
    "canonicalize_hook_dir",
    "check_deadline_exceeded",
    "defer_deadline_alarm",
    "emit_guard_allow",
    "emit_guard_block",
    "emit_guard_fail_closed",
    "extract_guard_protocol_from_argv",
    "get_remaining_deadline_seconds",
    "parse_hook_stdin_payload",
    "resolve_effective_protocol",
    "resolve_guard_scope",
    "resolve_requested_protocol",
    "resolve_timeout_budgets",
    "sniff_decision_json_from_raw",
]

GuardProtocol = Literal["auto", "cli", "exit-code", "decision-json"]
EffectiveProtocol = Literal["cli", "exit-code", "decision-json"]

VALID_PROTOCOLS: frozenset[str] = frozenset({"auto", "cli", "exit-code", "decision-json"})
DEFAULT_GUARD_TIMEOUT_SECONDS: float = 8.0
DECISION_JSON_FALLBACK_REASON: str = "LOOP GUARD FAIL-CLOSED: guard execution failed; check stderr"

_COMMAND_ALIAS_KEYS: tuple[str, ...] = ("CommandLine", "commandLine", "command_line", "command", "cmd")
_ARGS_CWD_KEYS: tuple[str, ...] = ("Cwd", "cwd", "workdir", "working_directory")
_TOP_ARGS_CWD_KEYS = ("Cwd", "workdir", "working_directory")
_DECISION_JSON_MARKER_KEYS: frozenset[str] = frozenset({"toolCall", "hookEventName", "conversationId", "workspacePaths"})
_DECISION_JSON_RAW_MARKERS: tuple[str, ...] = ('"toolCall"', '"hookEventName"', '"conversationId"', '"workspacePaths"', '"CommandLine"')
_EXIT_CODE_MARKER_KEYS: frozenset[str] = frozenset({"hook_event_name", "tool_name"})
_WIN_DRIVE_RELATIVE_RE = re.compile(r"^[A-Za-z]:(?![\\/])")
_WIN_DEVICE_PREFIX_RE = re.compile(r"^(?:\\\\|//)[?.][\\/]")
_DEADLINE_LOCAL = threading.local()


class GuardTimeoutError(TimeoutError):
    """Raised when `loop guard` exceeds its internal fail-closed deadline."""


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
    non_command_tool: bool = False

    def to_dict(self) -> dict[str, Any]:
        if self.non_command_tool:
            return {
                "allowed": True,
                "non_command_tool": True,
                "outside_loop_home": self.outside_loop_home,
                "session_root_source": self.session_root_source,
                "reason": self.reason,
            }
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
    state: Literal[
        "outside_loop_home",
        "in_loop_home_invalid_role",
        "valid_role",
        "claimed_worktree",
        "corrupt_claim_marker",
    ] = "outside_loop_home"
    claim_id: str | None = None
    error: str | None = None
    main_checkout: str | None = None
    part_repo: str | None = None


@dataclass(frozen=True)
class ParsedHookPayload:
    kind: Literal["command", "non_command_tool"]
    command: str | None
    stdin_session_root: Any
    stdin_has_session_root: bool
    top_cwd: str | None
    args_cwd: str | None
    workspace_paths: tuple[str, ...]
    stdin_shell: str | None
    inferred_protocol: EffectiveProtocol


def _parse_positive_seconds(raw: str, label: str) -> float:
    if not isinstance(raw, str) or not raw or raw != raw.strip():
        raise ValueError(f"{label} 必须为正数秒数，收到: {raw!r}")
    try:
        val = float(raw)
    except ValueError as exc:
        raise ValueError(f"{label} 必须为正数秒数，收到: {raw!r}") from exc
    if not math.isfinite(val) or val <= 0:
        raise ValueError(f"{label} 必须为正数秒数，收到: {raw!r}")
    return val


def resolve_timeout_budgets(env: Mapping[str, str] | None = None) -> tuple[float, float]:
    """Return (wrapper_budget_seconds, internal_deadline_seconds) where internal < wrapper."""
    env_map = os.environ if env is None else env
    wrapper_budget = (
        _parse_positive_seconds(env_map["XXN_LOOP_GUARD_TIMEOUT_SECONDS"], "XXN_LOOP_GUARD_TIMEOUT_SECONDS")
        if "XXN_LOOP_GUARD_TIMEOUT_SECONDS" in env_map
        else DEFAULT_GUARD_TIMEOUT_SECONDS
    )
    if "XXN_LOOP_GUARD_INTERNAL_TIMEOUT_SECONDS" in env_map:
        internal = _parse_positive_seconds(
            env_map["XXN_LOOP_GUARD_INTERNAL_TIMEOUT_SECONDS"],
            "XXN_LOOP_GUARD_INTERNAL_TIMEOUT_SECONDS",
        )
        return wrapper_budget, (max(0.05, wrapper_budget * 0.75) if internal >= wrapper_budget else internal)
    internal = (wrapper_budget - 1.5) if wrapper_budget >= 3.0 else max(0.05, wrapper_budget * 0.6)
    return wrapper_budget, internal


def get_remaining_deadline_seconds() -> float | None:
    deadline: float | None = getattr(_DEADLINE_LOCAL, "deadline", None)
    return None if deadline is None else (deadline - time.monotonic())


def check_deadline_exceeded() -> None:
    rem = get_remaining_deadline_seconds()
    if rem is not None and rem <= 0:
        raise GuardTimeoutError("guard 内部截止时间已到，触发 fail-closed 拦截")


@contextmanager
def defer_deadline_alarm() -> Iterator[None]:
    """Keep the alarm from interrupting child cleanup; re-check the deadline once the child is reaped."""
    _DEADLINE_LOCAL.alarm_deferred = True
    try:
        yield
    finally:
        _DEADLINE_LOCAL.alarm_deferred = False
    check_deadline_exceeded()


class InternalDeadlineGuard:
    """Layer-1 internal timeout guard shorter than the wrapper's kill budget."""

    def __init__(self, seconds: float, *, hard_timeout_callback: Callable[[], None] | None = None) -> None:
        self._seconds = max(0.05, float(seconds))
        self._hard_timeout_callback = hard_timeout_callback
        self._prev_deadline: float | None = None
        self._prev_handler: Any = None
        self._prev_itimer: tuple[float, float] | None = None
        self._installed_sigalrm = False
        self._timer: threading.Timer | None = None

    def __enter__(self) -> InternalDeadlineGuard:
        self._prev_deadline = getattr(_DEADLINE_LOCAL, "deadline", None)
        _DEADLINE_LOCAL.deadline = time.monotonic() + self._seconds
        if (
            os.name != "nt"
            and hasattr(signal, "SIGALRM")
            and hasattr(signal, "setitimer")
            and threading.current_thread() is threading.main_thread()
        ):
            def _handle_alarm(_signum: int, _frame: Any) -> None:
                if getattr(_DEADLINE_LOCAL, "alarm_deferred", False):
                    return
                raise GuardTimeoutError(f"guard 超过内部超时预算（{self._seconds:.2f}s）")

            self._prev_itimer = signal.getitimer(signal.ITIMER_REAL)
            self._prev_handler = signal.signal(signal.SIGALRM, _handle_alarm)
            signal.setitimer(signal.ITIMER_REAL, self._seconds)
            self._installed_sigalrm = True
        elif self._hard_timeout_callback is not None:
            self._timer = threading.Timer(self._seconds, self._hard_timeout_callback)
            self._timer.daemon = True
            self._timer.start()
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._installed_sigalrm:
            signal.setitimer(signal.ITIMER_REAL, 0.0)
            signal.signal(signal.SIGALRM, self._prev_handler)
            if self._prev_itimer and self._prev_itimer[0] > 0:
                signal.setitimer(signal.ITIMER_REAL, self._prev_itimer[0], self._prev_itimer[1])
            self._installed_sigalrm = False
        _DEADLINE_LOCAL.deadline = self._prev_deadline


def resolve_requested_protocol(cli_protocol: str | None, env: Mapping[str, str] | None = None) -> GuardProtocol:
    """Resolve requested protocol (CLI --protocol > XXN_LOOP_GUARD_PROTOCOL > auto)."""
    if cli_protocol is not None:
        if cli_protocol not in VALID_PROTOCOLS:
            raise ValueError(f"--protocol 值非法: {cli_protocol!r}（仅支持 auto / cli / exit-code / decision-json）")
        return cli_protocol  # type: ignore[return-value]
    env_map = os.environ if env is None else env
    if "XXN_LOOP_GUARD_PROTOCOL" in env_map:
        raw = env_map["XXN_LOOP_GUARD_PROTOCOL"]
        if raw not in VALID_PROTOCOLS:
            raise ValueError(f"XXN_LOOP_GUARD_PROTOCOL 值非法: {raw!r}（仅支持 auto / cli / exit-code / decision-json）")
        return raw  # type: ignore[return-value]
    return "auto"


def sniff_decision_json_from_raw(raw_text: str) -> bool:
    return any(marker in raw_text for marker in _DECISION_JSON_RAW_MARKERS)


def resolve_effective_protocol(
    requested: GuardProtocol,
    *,
    stdin_json: bool,
    json_flag: bool,
    inferred_from_payload: EffectiveProtocol | None = None,
    raw_stdin: str = "",
) -> EffectiveProtocol:
    if requested != "auto":
        return requested
    if json_flag or not stdin_json:
        return "cli"
    if inferred_from_payload is not None:
        return inferred_from_payload
    if raw_stdin and sniff_decision_json_from_raw(raw_stdin):
        return "decision-json"
    return "exit-code"


def extract_guard_protocol_from_argv(argv: Sequence[str], env: Mapping[str, str] | None = None) -> EffectiveProtocol:
    """Best-effort protocol extraction before/when argparse fails on `loop guard`."""
    cli_proto: str | None = None
    json_flag = stdin_json = False
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            break
        if tok == "--protocol" and i + 1 < len(argv):
            cli_proto = argv[i + 1]
            i += 2
            continue
        if tok.startswith("--protocol="):
            cli_proto = tok.split("=", 1)[1]
        elif tok == "--json":
            json_flag = True
        elif tok == "--stdin-json":
            stdin_json = True
        i += 1
    if cli_proto in VALID_PROTOCOLS:
        requested: GuardProtocol = cli_proto  # type: ignore[assignment]
    else:
        env_proto = (os.environ if env is None else env).get("XXN_LOOP_GUARD_PROTOCOL")
        requested = env_proto if env_proto in VALID_PROTOCOLS else "auto"  # type: ignore[assignment]
    return resolve_effective_protocol(requested, stdin_json=stdin_json, json_flag=json_flag)


def _decode_mapping_container(raw: Any, label: str) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            raise ValueError(f"--stdin-json 中 {label} 不得为空字符串")
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"--stdin-json 中 {label} 不是合法 JSON 对象: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError(f"--stdin-json 中 {label} 必须解码为 JSON 对象")
        return parsed
    raise ValueError(f"--stdin-json 中 {label} 必须为对象或 JSON 对象字符串")


def _extract_str_aliases(
    container: Mapping[str, Any], label: str, keys: tuple[str, ...], *, require_non_empty: bool = False
) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for key in keys:
        if key not in container:
            continue
        val = container[key]
        if require_non_empty and val is None:
            continue
        if not isinstance(val, str) or (require_non_empty and not val.strip()):
            raise ValueError(f"--stdin-json 中 {label}.{key} 必须为{'非空' if require_non_empty else ''}字符串")
        found.append((f"{label}.{key}", val))
    return found


def parse_hook_stdin_payload(raw_text: str, *, valid_shells: frozenset[str]) -> ParsedHookPayload:
    """Parse hook stdin JSON strictly by structure (C1: 3-way classification, zero tool-name branching)."""
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"--stdin-json 输入不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("--stdin-json 输入必须是 JSON 对象")

    if any(k in data for k in _DECISION_JSON_MARKER_KEYS):
        inferred_protocol: EffectiveProtocol = "decision-json"
    elif any(k in data for k in _EXIT_CODE_MARKER_KEYS):
        inferred_protocol = "exit-code"
    else:
        inferred_protocol = "cli"

    recognized_tool_call = False
    cmd_entries: list[tuple[str, str]] = []
    containers: list[tuple[str, Mapping[str, Any]]] = []

    if "toolCall" in data:
        tc = data["toolCall"]
        if not isinstance(tc, dict):
            raise ValueError("--stdin-json 中 toolCall 必须为 JSON 对象")
        has_args = "args" in tc
        has_valid_name = isinstance(tc.get("name"), str) and bool(tc["name"].strip())
        if not has_args and not has_valid_name:
            raise ValueError("--stdin-json 中 toolCall 结构无法识别（缺少 args 或有效 name）")
        recognized_tool_call = True
        if has_args and tc["args"] is not None:
            tc_args = _decode_mapping_container(tc["args"], "toolCall.args")
            cmd_entries.extend(_extract_str_aliases(tc_args, "toolCall.args", _COMMAND_ALIAS_KEYS))
            containers.append(("toolCall.args", tc_args))
            if "CommandLine" in tc_args or "Cwd" in tc_args:
                inferred_protocol = "decision-json"

    if "tool_input" in data:
        ti = _decode_mapping_container(data["tool_input"], "tool_input")
        recognized_tool_call = True
        cmd_entries.extend(_extract_str_aliases(ti, "tool_input", _COMMAND_ALIAS_KEYS))
        containers.append(("tool_input", ti))

    for key in _COMMAND_ALIAS_KEYS:
        if key in data:
            val = data[key]
            if not isinstance(val, str):
                raise ValueError(f"--stdin-json 中顶层 {key} 必须为字符串，收到: {type(val).__name__}")
            cmd_entries.append((key, val))

    for source, command in cmd_entries[1:]:
        if command != cmd_entries[0][1]:
            raise ValueError(f"--stdin-json 命令别名字段冲突：{cmd_entries[0][0]} 与 {source} 值不一致")

    has_sr = "session_root" in data
    sr_val = data.get("session_root") if has_sr else None

    top_cwd: str | None = None
    if "cwd" in data and data["cwd"] is not None:
        if not isinstance(data["cwd"], str) or not data["cwd"].strip():
            raise ValueError("--stdin-json 中 cwd 字段必须为非空字符串")
        top_cwd = data["cwd"]

    workspace_paths: list[str] = []
    if "workspacePaths" in data and data["workspacePaths"] is not None:
        raw_wps = data["workspacePaths"]
        if not isinstance(raw_wps, list):
            raise ValueError("--stdin-json 中 workspacePaths 必须为字符串数组")
        for idx, item in enumerate(raw_wps):
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"--stdin-json 中 workspacePaths[{idx}] 必须为非空字符串")
            workspace_paths.append(item)

    stdin_shell: str | None = None
    if "shell" in data and data["shell"] is not None:
        if not isinstance(data["shell"], str) or data["shell"] not in valid_shells:
            raise ValueError(f"--stdin-json 中 shell 字段非法: {data['shell']!r}")
        stdin_shell = data["shell"]

    if cmd_entries:
        directories = [
            entry
            for label, container in containers
            for entry in _extract_str_aliases(container, label, _ARGS_CWD_KEYS, require_non_empty=True)
        ]
        directories.extend(_extract_str_aliases(data, "顶层", _TOP_ARGS_CWD_KEYS, require_non_empty=True))
        args_cwd = _command_directory(directories, top_cwd)
        return ParsedHookPayload("command", cmd_entries[0][1], sr_val, has_sr, top_cwd, args_cwd, tuple(workspace_paths), stdin_shell, inferred_protocol)
    if recognized_tool_call:
        return ParsedHookPayload("non_command_tool", None, sr_val, has_sr, top_cwd, None, tuple(workspace_paths), stdin_shell, inferred_protocol)
    raise ValueError("--stdin-json 结构无法识别且缺少有效命令字段")


def canonicalize_hook_dir(raw: str, *, base_dir: str | None = None, label: str = "cwd") -> str:
    """Canonicalize a hook directory path, rejecting control chars, drive-relative, and bare relative paths."""
    if not isinstance(raw, str) or not raw or raw != raw.strip():
        raise ValueError(f"{label} 必须为非空规范路径且不能含首尾空白，收到: {raw!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError(f"{label} 包含非法控制字符: {raw!r}")
    if _WIN_DRIVE_RELATIVE_RE.match(raw):
        raise ValueError(f"{label} 禁止使用 Windows 盘符相对路径: {raw!r}")
    if not is_windows_style_path(raw) and _WIN_DEVICE_PREFIX_RE.match(raw):
        raise ValueError(f"{label} 禁止使用设备路径前缀: {raw!r}")

    if is_windows_style_path(raw):
        norm = normalize_windows_abs_path(raw)
        if norm is None:
            raise ValueError(f"{label} Windows 路径非法: {raw!r}")
        return norm
    if raw.startswith("/"):
        return canonicalize_posix_path(raw)
    if base_dir is None:
        raise ValueError(f"{label} 为相对路径且缺少有效的顶层 cwd 基准: {raw!r}")
    if is_windows_style_path(base_dir):
        joined = ntpath.normpath(ntpath.join(base_dir.replace("/", "\\"), raw.replace("/", "\\")))
        norm = normalize_windows_abs_path(joined)
        if norm is None:
            raise ValueError(f"{label} 拼接后的 Windows 路径非法: {raw!r}")
        return norm
    return canonicalize_posix_path(os.path.join(base_dir, raw))


def _command_directory(entries: list[tuple[str, str]], top_cwd: str | None) -> str | None:
    if not entries:
        return None
    first_source, first_value = entries[0]
    if len(entries) > 1:
        base = canonicalize_hook_dir(top_cwd, label="stdin.cwd") if top_cwd is not None else None

        def path_key(source: str, value: str) -> str:
            path = canonicalize_hook_dir(value, base_dir=base, label=source)
            return path.lower() if is_windows_style_path(path) else path

        first_key = path_key(first_source, first_value)
        for source, value in entries[1:]:
            if path_key(source, value) != first_key:
                raise ValueError(f"--stdin-json 工作目录别名冲突：{first_source} 与 {source} 路径不一致")
    return first_value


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


def _is_guard_outside(ctx: SessionContext) -> bool:
    return ctx.kind in {"unclaimed_outside", "unclaimed_linked_worktree"}


def _is_guard_valid_role(ctx: SessionContext) -> bool:
    return ctx.kind in {"legacy_role", "legacy_unit", "claimed_worktree"}


def _ctx_identity(ctx: SessionContext) -> tuple[Any, ...] | None:
    if ctx.kind in {"legacy_role", "legacy_unit"}:
        ci = ctx.is_windows
        norm = (lambda v: None if v is None else (v.lower() if ci else v))
        return ("legacy", ctx.role, norm(ctx.issue_ref), norm(ctx.unit_id), ctx.attempt, norm(ctx.part_repo))
    if ctx.kind == "claimed_worktree":
        return ("claimed", ctx.claim_id, ctx.role, ctx.issue_ref, ctx.unit_id, ctx.attempt, ctx.part_repo)
    return None


def _scope_from_context(
    ctx: SessionContext, *, effective_root: str, source: Literal["arg", "env", "stdin", "cwd_fallback"]
) -> GuardScope:
    if _is_guard_outside(ctx):
        return GuardScope(effective_root, source, True, state="outside_loop_home")
    if ctx.kind == "claimed_worktree":
        return GuardScope(
            effective_root,
            source,
            False,
            ctx.role,
            ctx.unit_id,
            ctx.attempt,
            ctx.issue_ref,
            state="claimed_worktree",
            claim_id=ctx.claim_id,
            main_checkout=ctx.main_checkout,
            part_repo=ctx.part_repo,
        )
    if ctx.kind == "corrupt_claim_marker":
        return GuardScope(
            effective_root,
            source,
            False,
            None,
            None,
            state="corrupt_claim_marker",
            error=ctx.error,
        )
    if ctx.kind in {"legacy_role", "legacy_unit"}:
        return GuardScope(effective_root, source, False, ctx.role, ctx.unit_id, ctx.attempt, ctx.issue_ref, "valid_role",
                          part_repo=ctx.part_repo)
    return GuardScope(effective_root, source, False, None, None, state="in_loop_home_invalid_role")


def resolve_guard_scope(
    *,
    cwd: str | None = None,
    top_cwd: str | None = None,
    args_cwd: str | None = None,
    workspace_paths: Sequence[str] | None = None,
    arg_session_root: str | None = None,
    stdin_session_root: Any = None,
    stdin_has_session_root: bool = False,
    require_session_root: bool = False,
    env: Mapping[str, str] | None = None,
) -> GuardScope:
    """Resolve effective session root & Loop role scope per C8 priority (with claimed worktree support)."""
    active_loop_home()
    env_map = os.environ if env is None else env

    has_explicit = arg_session_root is not None or "XXN_LOOP_SESSION_ROOT" in env_map or stdin_has_session_root
    if has_explicit and env_map.get("XXN_LOOP_HOME") == "":
        raise ValueError("已提供会话启动根目录时，XXN_LOOP_HOME 不得为空字符串")

    explicit: list[tuple[Literal["arg", "env", "stdin"], str, str]] = []
    if arg_session_root is not None:
        explicit.append(("arg", *_normalize_explicit_session_root(arg_session_root, "--session-root")))
    if "XXN_LOOP_SESSION_ROOT" in env_map:
        explicit.append(("env", *_normalize_explicit_session_root(env_map["XXN_LOOP_SESSION_ROOT"], "XXN_LOOP_SESSION_ROOT")))
    if stdin_has_session_root:
        explicit.append(("stdin", *_normalize_explicit_session_root(stdin_session_root, "stdin.session_root")))

    if len(explicit) > 1:
        first_src, first_norm, first_key = explicit[0]
        for other_src, other_norm, other_key in explicit[1:]:
            if other_key != first_key:
                raise ValueError(f"显式会话启动根目录冲突：{first_src}={first_norm!r} 与 {other_src}={other_norm!r} 不一致")

    canon_top = canonicalize_hook_dir(top_cwd, label="stdin.cwd") if top_cwd is not None else None
    canon_args = canonicalize_hook_dir(args_cwd, base_dir=canon_top, label="args.Cwd") if args_cwd is not None else None

    if explicit:
        source, effective_root, _ = explicit[0]
        sr_ctx = classify_path_context(effective_root)
        if sr_ctx.kind == "corrupt_claim_marker":
            return _scope_from_context(sr_ctx, effective_root=effective_root, source=source)
        sr_id = _ctx_identity(sr_ctx)
        for label, d_path in (("stdin.cwd", canon_top), ("args.Cwd", canon_args)):
            if d_path is None:
                continue
            d_ctx = classify_path_context(d_path)
            if d_ctx.kind == "corrupt_claim_marker":
                return _scope_from_context(d_ctx, effective_root=d_path, source=source)
            if _is_guard_outside(d_ctx):
                continue
            if _is_guard_outside(sr_ctx):
                raise ValueError(f"显式会话根在 Loop 外，但 {label} 落入受管目录内，拒绝执行")
            if _is_guard_valid_role(sr_ctx) and (not _is_guard_valid_role(d_ctx) or _ctx_identity(d_ctx) != sr_id):
                raise ValueError(f"{label} 指向与显式会话根冲突的 Loop 角色或单元目录，拒绝执行")
        return _scope_from_context(sr_ctx, effective_root=effective_root, source=source)

    if require_session_root:
        raise ValueError("启用了 --require-session-root 但未提供显式会话启动根目录（--session-root / XXN_LOOP_SESSION_ROOT / stdin.session_root）")

    if canon_top is not None or canon_args is not None:
        top_ctx = classify_path_context(canon_top) if canon_top is not None else None
        args_ctx = classify_path_context(canon_args) if canon_args is not None else None
        if top_ctx is not None and top_ctx.kind == "corrupt_claim_marker":
            assert canon_top is not None
            return _scope_from_context(top_ctx, effective_root=canon_top, source="cwd_fallback")
        if args_ctx is not None and args_ctx.kind == "corrupt_claim_marker":
            assert canon_args is not None
            return _scope_from_context(args_ctx, effective_root=canon_args, source="cwd_fallback")
        if top_ctx is not None and not _is_guard_outside(top_ctx):
            assert canon_top is not None
            if _is_guard_valid_role(top_ctx) and args_ctx is not None and not _is_guard_outside(args_ctx):
                if not _is_guard_valid_role(args_ctx) or _ctx_identity(args_ctx) != _ctx_identity(top_ctx):
                    return GuardScope(canon_top, "cwd_fallback", False, None, None, state="in_loop_home_invalid_role")
            return _scope_from_context(top_ctx, effective_root=canon_top, source="cwd_fallback")
        if args_ctx is not None and not _is_guard_outside(args_ctx):
            assert canon_args is not None
            return _scope_from_context(args_ctx, effective_root=canon_args, source="cwd_fallback")
        eff = canon_args if canon_args is not None else (canon_top if canon_top is not None else os.getcwd())
        return GuardScope(eff, "cwd_fallback", True, state="outside_loop_home")

    fallback_cwd = cwd if cwd is not None else os.getcwd()
    cwd_ctx = classify_path_context(fallback_cwd)
    if not _is_guard_outside(cwd_ctx):
        return _scope_from_context(cwd_ctx, effective_root=fallback_cwd, source="cwd_fallback")

    first_corrupt: tuple[str, SessionContext] | None = None
    first_managed: str | None = None
    for idx, wp in enumerate(workspace_paths or ()):
        canon_wp = canonicalize_hook_dir(wp, label=f"workspacePaths[{idx}]")
        wp_ctx = classify_path_context(canon_wp)
        if wp_ctx.kind == "corrupt_claim_marker" and first_corrupt is None:
            first_corrupt = (canon_wp, wp_ctx)
        elif not _is_guard_outside(wp_ctx) and first_managed is None:
            first_managed = canon_wp
    if first_corrupt is not None:
        return _scope_from_context(first_corrupt[1], effective_root=first_corrupt[0], source="cwd_fallback")
    if first_managed is not None:
        return GuardScope(first_managed, "cwd_fallback", False, None, None, state="in_loop_home_invalid_role")

    return GuardScope(fallback_cwd, "cwd_fallback", True, state="outside_loop_home")


def emit_guard_allow(protocol: EffectiveProtocol, decision: GuardDecision, *, out: TextIO | None = None) -> int:
    stream = sys.stdout if out is None else out
    if protocol == "decision-json":
        print(json.dumps({"decision": "allow"}, ensure_ascii=False, separators=(",", ":")), file=stream, flush=True)
    elif protocol == "cli":
        print(json.dumps(decision.to_dict(), ensure_ascii=False), file=stream, flush=True)
    return 0


def emit_guard_block(
    protocol: EffectiveProtocol, decision: GuardDecision, *, out: TextIO | None = None, err: TextIO | None = None
) -> int:
    out_stream = sys.stdout if out is None else out
    err_stream = sys.stderr if err is None else err
    msg = f"GUARD BLOCKED: {decision.reason}（{decision.hint}）" if decision.hint else f"GUARD BLOCKED: {decision.reason}"
    if protocol == "decision-json":
        print(json.dumps({"decision": "deny", "reason": msg}, ensure_ascii=False, separators=(",", ":")), file=out_stream, flush=True)
        print(msg, file=err_stream, flush=True)
        return 0
    if protocol == "cli":
        print(json.dumps(decision.to_dict(), ensure_ascii=False), file=out_stream, flush=True)
        print(msg, file=err_stream, flush=True)
        return 2
    print(msg, file=err_stream, flush=True)
    return 2


def emit_guard_fail_closed(
    protocol: EffectiveProtocol,
    reason: str,
    *,
    out: TextIO | None = None,
    err: TextIO | None = None,
    prefix: str = "ERROR",
) -> int:
    out_stream = sys.stdout if out is None else out
    err_stream = sys.stderr if err is None else err
    full_msg = f"{prefix}: {reason}"
    if protocol == "decision-json":
        payload = {"decision": "deny", "reason": f"LOOP GUARD FAIL-CLOSED: {reason}"}
        print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), file=out_stream, flush=True)
        print(full_msg, file=err_stream, flush=True)
        return 0
    print(full_msg, file=err_stream, flush=True)
    return 2
