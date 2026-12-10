"""5.10 Host-neutral hook protocol adapter, payload classifier, scope resolver, and internal deadline guard."""

from __future__ import annotations

import json
import math
import ntpath
import os
import re
import signal
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal, TextIO

from .paths import (
    WorkdirClassification,
    _is_valid_abs_session_root_syntax,
    active_loop_home,
    canonicalize_posix_path,
    classify_loop_workdir,
    is_windows_style_path,
    normalize_windows_abs_path,
)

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
_ARGS_CWD_KEYS: tuple[str, ...] = ("Cwd", "cwd")
_DECISION_JSON_MARKER_KEYS: frozenset[str] = frozenset(
    {"toolCall", "hookEventName", "conversationId", "workspacePaths"}
)
_DECISION_JSON_RAW_MARKERS: tuple[str, ...] = (
    '"toolCall"',
    '"hookEventName"',
    '"conversationId"',
    '"workspacePaths"',
    '"CommandLine"',
)
_EXIT_CODE_MARKER_KEYS: frozenset[str] = frozenset({"hook_event_name", "tool_name"})
_WIN_DRIVE_RELATIVE_RE = re.compile(r"^[A-Za-z]:(?![\\/])")
_WIN_DEVICE_PREFIX_RE = re.compile(r"^(?:\\\\|//)[?.][\\/]")
_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400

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
    state: Literal["outside_loop_home", "in_loop_home_invalid_role", "valid_role"] = "outside_loop_home"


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
    if "XXN_LOOP_GUARD_TIMEOUT_SECONDS" in env_map:
        wrapper_budget = _parse_positive_seconds(
            env_map["XXN_LOOP_GUARD_TIMEOUT_SECONDS"], "XXN_LOOP_GUARD_TIMEOUT_SECONDS"
        )
    else:
        wrapper_budget = DEFAULT_GUARD_TIMEOUT_SECONDS

    if "XXN_LOOP_GUARD_INTERNAL_TIMEOUT_SECONDS" in env_map:
        internal = _parse_positive_seconds(
            env_map["XXN_LOOP_GUARD_INTERNAL_TIMEOUT_SECONDS"],
            "XXN_LOOP_GUARD_INTERNAL_TIMEOUT_SECONDS",
        )
        if internal >= wrapper_budget:
            internal = max(0.05, wrapper_budget * 0.75)
        return wrapper_budget, internal

    if wrapper_budget >= 3.0:
        internal = wrapper_budget - 1.5
    else:
        internal = max(0.05, wrapper_budget * 0.6)
    return wrapper_budget, internal


def get_remaining_deadline_seconds() -> float | None:
    deadline: float | None = getattr(_DEADLINE_LOCAL, "deadline", None)
    if deadline is None:
        return None
    return deadline - time.monotonic()


def check_deadline_exceeded() -> None:
    rem = get_remaining_deadline_seconds()
    if rem is not None and rem <= 0:
        raise GuardTimeoutError("guard 内部截止时间已到，触发 fail-closed 拦截")


@contextmanager
def defer_deadline_alarm() -> Iterator[None]:
    """Keep the alarm from interrupting child cleanup; re-check the deadline once the child is reaped.

    Only for calls that already bound themselves by `get_remaining_deadline_seconds()`.
    """
    _DEADLINE_LOCAL.alarm_deferred = True
    try:
        yield
    finally:
        _DEADLINE_LOCAL.alarm_deferred = False
    check_deadline_exceeded()


class InternalDeadlineGuard:
    """Layer-1 internal timeout guard shorter than the wrapper's kill budget."""

    def __init__(
        self,
        seconds: float,
        *,
        hard_timeout_callback: Callable[[], None] | None = None,
    ) -> None:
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


def resolve_requested_protocol(
    cli_protocol: str | None,
    env: Mapping[str, str] | None = None,
) -> GuardProtocol:
    """Resolve requested protocol (CLI --protocol > XXN_LOOP_GUARD_PROTOCOL > auto)."""
    if cli_protocol is not None:
        if cli_protocol not in VALID_PROTOCOLS:
            raise ValueError(f"--protocol 值非法: {cli_protocol!r}（仅支持 auto / cli / exit-code / decision-json）")
        return cli_protocol  # type: ignore[return-value]
    env_map = os.environ if env is None else env
    if "XXN_LOOP_GUARD_PROTOCOL" in env_map:
        raw = env_map["XXN_LOOP_GUARD_PROTOCOL"]
        if raw not in VALID_PROTOCOLS:
            raise ValueError(
                f"XXN_LOOP_GUARD_PROTOCOL 值非法: {raw!r}（仅支持 auto / cli / exit-code / decision-json）"
            )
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
    if json_flag:
        return "cli"
    if not stdin_json:
        return "cli"
    if inferred_from_payload is not None:
        return inferred_from_payload
    if raw_stdin and sniff_decision_json_from_raw(raw_stdin):
        return "decision-json"
    return "exit-code"


def extract_guard_protocol_from_argv(
    argv: Sequence[str],
    env: Mapping[str, str] | None = None,
) -> EffectiveProtocol:
    """Best-effort protocol extraction before/when argparse fails on `loop guard`."""
    cli_proto: str | None = None
    json_flag = False
    stdin_json = False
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
            i += 1
            continue
        if tok == "--json":
            json_flag = True
        elif tok == "--stdin-json":
            stdin_json = True
        i += 1

    if cli_proto in VALID_PROTOCOLS:
        requested: GuardProtocol = cli_proto  # type: ignore[assignment]
    else:
        env_map = os.environ if env is None else env
        env_proto = env_map.get("XXN_LOOP_GUARD_PROTOCOL")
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


def _extract_command_aliases(container: Mapping[str, Any], label: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for key in _COMMAND_ALIAS_KEYS:
        if key in container:
            val = container[key]
            if not isinstance(val, str):
                raise ValueError(f"--stdin-json 中 {label}.{key} 必须为字符串，收到: {type(val).__name__}")
            found.append((f"{label}.{key}", val))
    return found


def _extract_args_cwd(container: Mapping[str, Any], label: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for key in _ARGS_CWD_KEYS:
        if key in container and container[key] is not None:
            val = container[key]
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"--stdin-json 中 {label}.{key} 必须为非空字符串")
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
    args_cwd_entries: list[tuple[str, str]] = []

    if "toolCall" in data:
        tc = data["toolCall"]
        if not isinstance(tc, dict):
            raise ValueError("--stdin-json 中 toolCall 必须为 JSON 对象")
        has_args = "args" in tc
        tc_name = tc.get("name")
        has_valid_name = isinstance(tc_name, str) and bool(tc_name.strip())
        if not has_args and not has_valid_name:
            raise ValueError("--stdin-json 中 toolCall 结构无法识别（缺少 args 或有效 name）")
        recognized_tool_call = True
        if has_args and tc["args"] is not None:
            tc_args = _decode_mapping_container(tc["args"], "toolCall.args")
            cmd_entries.extend(_extract_command_aliases(tc_args, "toolCall.args"))
            args_cwd_entries.extend(_extract_args_cwd(tc_args, "toolCall.args"))
            if "CommandLine" in tc_args or "Cwd" in tc_args:
                inferred_protocol = "decision-json"

    if "tool_input" in data:
        ti = _decode_mapping_container(data["tool_input"], "tool_input")
        recognized_tool_call = True
        cmd_entries.extend(_extract_command_aliases(ti, "tool_input"))
        args_cwd_entries.extend(_extract_args_cwd(ti, "tool_input"))

    for key in _COMMAND_ALIAS_KEYS:
        if key in data:
            val = data[key]
            if not isinstance(val, str):
                raise ValueError(f"--stdin-json 中顶层 {key} 必须为字符串，收到: {type(val).__name__}")
            cmd_entries.append((key, val))

    if len(cmd_entries) > 1:
        first_src, first_cmd = cmd_entries[0]
        for other_src, other_cmd in cmd_entries[1:]:
            if other_cmd != first_cmd:
                raise ValueError(
                    f"--stdin-json 命令别名字段冲突：{first_src} 与 {other_src} 值不一致"
                )

    if len(args_cwd_entries) > 1:
        first_src, first_cwd = args_cwd_entries[0]
        for other_src, other_cwd in args_cwd_entries[1:]:
            if other_cwd != first_cwd:
                raise ValueError(
                    f"--stdin-json 工作目录别名冲突：{first_src} 与 {other_src} 值不一致"
                )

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

    args_cwd = args_cwd_entries[0][1] if args_cwd_entries else None

    if cmd_entries:
        return ParsedHookPayload(
            kind="command",
            command=cmd_entries[0][1],
            stdin_session_root=sr_val,
            stdin_has_session_root=has_sr,
            top_cwd=top_cwd,
            args_cwd=args_cwd,
            workspace_paths=tuple(workspace_paths),
            stdin_shell=stdin_shell,
            inferred_protocol=inferred_protocol,
        )

    if recognized_tool_call:
        return ParsedHookPayload(
            kind="non_command_tool",
            command=None,
            stdin_session_root=sr_val,
            stdin_has_session_root=has_sr,
            top_cwd=top_cwd,
            args_cwd=args_cwd,
            workspace_paths=tuple(workspace_paths),
            stdin_shell=stdin_shell,
            inferred_protocol=inferred_protocol,
        )

    raise ValueError("--stdin-json 结构无法识别且缺少有效命令字段")


def _has_dangling_link_posix(raw_abs: str) -> bool:
    if os.name == "nt" or not raw_abs.startswith("/"):
        return False
    cur = ""
    for seg in raw_abs.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            if cur and os.path.islink(cur) and not os.path.exists(cur):
                return True
            if cur:
                cur = os.path.dirname(cur)
                if cur == "/":
                    cur = ""
            continue
        cand = f"{cur}/{seg}" if cur else f"/{seg}"
        if os.path.islink(cand) and not os.path.exists(cand):
            return True
        cur = cand
    return False


def _has_dangling_reparse_win(norm_slash: str) -> bool:
    if os.name != "nt":
        return False
    win_path = norm_slash.replace("/", "\\")
    parts = norm_slash.split("/")
    if norm_slash.startswith("//"):
        if len(parts) < 4:
            return False
        prefix = f"\\\\{parts[2]}\\{parts[3]}"
        rest = parts[4:]
    else:
        prefix = parts[0] + "\\"
        rest = [p for p in parts[1:] if p]
    cur = prefix
    for seg in rest:
        cur = cur.rstrip("\\") + "\\" + seg
        try:
            st = os.lstat(cur)
        except OSError:
            continue
        is_reparse = bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT) or stat.S_ISLNK(
            st.st_mode
        )
        if is_reparse and not os.path.exists(cur):
            return True
    try:
        st_full = os.lstat(win_path)
    except OSError:
        return False
    is_reparse_full = bool(getattr(st_full, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT) or stat.S_ISLNK(
        st_full.st_mode
    )
    return is_reparse_full and not os.path.exists(win_path)


def canonicalize_hook_dir(raw: str, *, base_dir: str | None = None, label: str = "cwd") -> str:
    """Physically canonicalize a hook directory path, rejecting relative/drive-relative/device/dangling paths."""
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
        if _has_dangling_reparse_win(norm):
            raise ValueError(f"{label} 包含悬空符号链接或重解析点: {raw!r}")
        return norm

    if raw.startswith("/"):
        if _has_dangling_link_posix(raw):
            raise ValueError(f"{label} 包含悬空符号链接: {raw!r}")
        return canonicalize_posix_path(raw)

    # Relative path: only allowed when a validated base_dir (top_cwd) exists
    if base_dir is None:
        raise ValueError(f"{label} 为相对路径且缺少有效的顶层 cwd 基准: {raw!r}")
    if is_windows_style_path(base_dir):
        joined = ntpath.normpath(ntpath.join(base_dir.replace("/", "\\"), raw.replace("/", "\\")))
        norm = normalize_windows_abs_path(joined)
        if norm is None:
            raise ValueError(f"{label} 拼接后的 Windows 路径非法: {raw!r}")
        if _has_dangling_reparse_win(norm):
            raise ValueError(f"{label} 包含悬空符号链接或重解析点: {raw!r}")
        return norm
    joined_posix = os.path.join(base_dir, raw)
    if _has_dangling_link_posix(joined_posix):
        raise ValueError(f"{label} 包含悬空符号链接: {raw!r}")
    return canonicalize_posix_path(joined_posix)


def _normalize_explicit_session_root(raw: Any, label: str) -> tuple[str, str]:
    if not isinstance(raw, str) or not _is_valid_abs_session_root_syntax(raw):
        raise ValueError(f"{label} 必须为合法规范绝对路径且不能留空或含首尾空白，收到: {raw!r}")
    if is_windows_style_path(raw):
        norm = normalize_windows_abs_path(raw)
        if norm is None:
            raise ValueError(f"{label} Windows 路径非法: {raw!r}")
        if _has_dangling_reparse_win(norm):
            raise ValueError(f"{label} 包含悬空符号链接或重解析点: {raw!r}")
        return norm, norm.lower()
    if _has_dangling_link_posix(raw):
        raise ValueError(f"{label} 包含悬空符号链接: {raw!r}")
    norm = canonicalize_posix_path(raw)
    return norm, norm


def _ctx_identity(cls: WorkdirClassification) -> tuple[Any, ...] | None:
    if cls.state != "valid_role" or cls.context is None:
        return None
    ctx = cls.context
    ci = ctx.is_windows

    def _n(val: str | None) -> str | None:
        if val is None:
            return None
        return val.lower() if ci else val

    return (ctx.role, _n(ctx.issue_ref), _n(ctx.unit_id), ctx.attempt, _n(ctx.part_repo))


def _scope_from_classification(
    cls: WorkdirClassification,
    *,
    effective_root: str,
    source: Literal["arg", "env", "stdin", "cwd_fallback"],
) -> GuardScope:
    if cls.state == "outside_loop_home":
        return GuardScope(
            effective_root=effective_root,
            session_root_source=source,
            outside_loop_home=True,
            state="outside_loop_home",
        )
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
    """Resolve effective session root & Loop role scope per Blueprint §1.2, D3, and C8."""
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

    canon_top = canonicalize_hook_dir(top_cwd, label="stdin.cwd") if top_cwd is not None else None
    canon_args = (
        canonicalize_hook_dir(args_cwd, base_dir=canon_top, label="args.Cwd")
        if args_cwd is not None
        else None
    )

    if explicit:
        source, effective_root, _ = explicit[0]
        sr_cls = classify_loop_workdir(effective_root)
        sr_id = _ctx_identity(sr_cls)
        for label, d_path in (("stdin.cwd", canon_top), ("args.Cwd", canon_args)):
            if d_path is None:
                continue
            d_cls = classify_loop_workdir(d_path)
            if d_cls.state == "outside_loop_home":
                continue
            if sr_cls.state == "outside_loop_home":
                raise ValueError(f"显式会话根在 Loop 外，但 {label} 落入 Loop 目录内，拒绝执行")
            if sr_cls.state == "valid_role":
                if d_cls.state != "valid_role" or _ctx_identity(d_cls) != sr_id:
                    raise ValueError(f"{label} 指向与显式会话根冲突的 Loop 角色或单元目录，拒绝执行")
        return _scope_from_classification(sr_cls, effective_root=effective_root, source=source)

    if require_session_root:
        raise ValueError(
            "启用了 --require-session-root 但未提供显式会话启动根目录（--session-root / XXN_LOOP_SESSION_ROOT / stdin.session_root）"
        )

    # Branch 2a: At least one explicit cwd from payload (top_cwd / args.Cwd).
    # Per C8: when valid cwd is available, workspacePaths is NOT used to override outside verdict.
    if canon_top is not None or canon_args is not None:
        top_cls = classify_loop_workdir(canon_top) if canon_top is not None else None
        args_cls = classify_loop_workdir(canon_args) if canon_args is not None else None

        if top_cls is not None and top_cls.state != "outside_loop_home":
            assert canon_top is not None
            if top_cls.state == "in_loop_home_invalid_role":
                return _scope_from_classification(top_cls, effective_root=canon_top, source="cwd_fallback")
            if args_cls is not None and args_cls.state != "outside_loop_home":
                if args_cls.state != "valid_role" or _ctx_identity(args_cls) != _ctx_identity(top_cls):
                    return GuardScope(
                        effective_root=canon_top,
                        session_root_source="cwd_fallback",
                        outside_loop_home=False,
                        role=None,
                        unit_id=None,
                        state="in_loop_home_invalid_role",
                    )
            return _scope_from_classification(top_cls, effective_root=canon_top, source="cwd_fallback")

        if args_cls is not None and args_cls.state != "outside_loop_home":
            assert canon_args is not None
            return _scope_from_classification(args_cls, effective_root=canon_args, source="cwd_fallback")

        eff = canon_args if canon_args is not None else (canon_top if canon_top is not None else os.getcwd())
        return GuardScope(
            effective_root=eff,
            session_root_source="cwd_fallback",
            outside_loop_home=True,
            state="outside_loop_home",
        )

    # Branch 2b: No payload cwd (top_cwd / args.Cwd); consult process cwd, then workspacePaths clue (C8).
    fallback_cwd = cwd if cwd is not None else os.getcwd()
    cwd_cls = classify_loop_workdir(fallback_cwd)
    if cwd_cls.state != "outside_loop_home":
        return _scope_from_classification(cwd_cls, effective_root=fallback_cwd, source="cwd_fallback")

    if workspace_paths:
        for idx, wp in enumerate(workspace_paths):
            canon_wp = canonicalize_hook_dir(wp, label=f"workspacePaths[{idx}]")
            wp_cls = classify_loop_workdir(canon_wp)
            if wp_cls.state != "outside_loop_home":
                # workspacePaths NEVER grants a role; mark controlled with role=None
                return GuardScope(
                    effective_root=canon_wp,
                    session_root_source="cwd_fallback",
                    outside_loop_home=False,
                    role=None,
                    unit_id=None,
                    state="in_loop_home_invalid_role",
                )

    return GuardScope(
        effective_root=fallback_cwd,
        session_root_source="cwd_fallback",
        outside_loop_home=True,
        state="outside_loop_home",
    )


def emit_guard_allow(
    protocol: EffectiveProtocol,
    decision: GuardDecision,
    *,
    out: TextIO | None = None,
) -> int:
    stream = sys.stdout if out is None else out
    if protocol == "decision-json":
        print(json.dumps({"decision": "allow"}, ensure_ascii=False, separators=(",", ":")), file=stream, flush=True)
    elif protocol == "cli":
        print(json.dumps(decision.to_dict(), ensure_ascii=False), file=stream, flush=True)
    # protocol == "exit-code": strictly empty stdout and stderr
    return 0


def emit_guard_block(
    protocol: EffectiveProtocol,
    decision: GuardDecision,
    *,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    out_stream = sys.stdout if out is None else out
    err_stream = sys.stderr if err is None else err
    msg = f"GUARD BLOCKED: {decision.reason}（{decision.hint}）" if decision.hint else f"GUARD BLOCKED: {decision.reason}"
    if protocol == "decision-json":
        payload = {"decision": "deny", "reason": msg}
        print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), file=out_stream, flush=True)
        print(msg, file=err_stream, flush=True)
        return 0
    if protocol == "cli":
        print(json.dumps(decision.to_dict(), ensure_ascii=False), file=out_stream, flush=True)
        print(msg, file=err_stream, flush=True)
        return 2
    # protocol == "exit-code": empty stdout, reason on stderr, rc=2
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
