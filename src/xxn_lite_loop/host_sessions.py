"""Neutral local host session store (5.4 H6 snapshot + optional H9 terminate bridge).

Strictly separates:
  - Read-only H6 snapshot mode (`terminate_cmd=None` and `terminate_callback=None`):
    Serves diagnostic commands (`reconcile`, `status`, `patrol --dry-run`).
    `terminate_session()` always returns False; full scheduling (`next`, `brief`) refuses to run.
  - Full H6+H9 delegated mode (`terminate_cmd` or `terminate_callback` configured):
    Invokes the host-neutral termination command/callback, refreshes H6 snapshot, and only
    returns True after verifying the target session is no longer running in a trusted snapshot.

Zero host-specific bindings or invocation tables live in this protocol layer (Decision #18).
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from .forge import HostSessionSnapshot, HostSessionStore, UnavailableHostSessionStore
from .paths import active_loop_home
from .schema import ValidationError
from .write_log import resolve_loop_storage_dir

__all__ = [
    "DEFAULT_HOST_SESSIONS_FILENAME",
    "DEFAULT_MAX_AGE_SECONDS",
    "ENV_HOST_SESSIONS",
    "ENV_HOST_TERMINATE_CMD",
    "FileHostSessionStore",
    "is_readonly_h6_only",
    "require_full_scheduling_host_store",
    "resolve_host_session_store",
]

DEFAULT_HOST_SESSIONS_FILENAME = "host-sessions.json"
DEFAULT_MAX_AGE_SECONDS = 300.0
MAX_FUTURE_SKEW_SECONDS = 60.0
ENV_HOST_SESSIONS = "XXN_LOOP_HOST_SESSIONS"
ENV_HOST_TERMINATE_CMD = "XXN_LOOP_HOST_TERMINATE_CMD"
VALID_HOST_SESSION_STATES = frozenset({"running", "exited"})


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def _split_windows_command_line(text: str) -> list[str]:
    """Split a Windows command string per CommandLineToArgvW rules, stripping wrapping quotes cleanly."""
    args: list[str] = []
    buf: list[str] = []
    in_quotes = False
    i = 0
    n = len(text)
    token_started = False
    while i < n:
        ch = text[i]
        if ch in " \t\r\n" and not in_quotes:
            if token_started:
                args.append("".join(buf))
                buf.clear()
                token_started = False
            i += 1
            continue
        token_started = True
        if ch == "\\":
            bs_count = 0
            while i < n and text[i] == "\\":
                bs_count += 1
                i += 1
            if i < n and text[i] == '"':
                buf.append("\\" * (bs_count // 2))
                if bs_count % 2 == 1:
                    buf.append('"')
                else:
                    in_quotes = not in_quotes
                i += 1
            else:
                buf.append("\\" * bs_count)
            continue
        if ch == '"':
            if in_quotes and i + 1 < n and text[i + 1] == '"':
                buf.append('"')
                i += 2
            else:
                in_quotes = not in_quotes
                i += 1
            continue
        buf.append(ch)
        i += 1
    if in_quotes:
        raise ValueError("unclosed double quote in Windows command string")
    if token_started:
        args.append("".join(buf))
    return args


def _split_command_string(text: str, *, is_windows: bool | None = None) -> list[str]:
    win = (os.name == "nt") if is_windows is None else bool(is_windows)
    if win:
        return _split_windows_command_line(text)
    return shlex.split(text, posix=True)


def _normalize_terminate_cmd(
    raw: Sequence[str] | str | None, *, is_windows: bool | None = None
) -> tuple[str, ...] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            parts = _split_command_string(text, is_windows=is_windows)
        except ValueError as exc:
            raise ValidationError(f"宿主停机委托命令解析失败（H9）：{exc}") from exc
        cleaned = tuple(p for p in parts if p)
        return cleaned or None
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        parts_list = [str(p) for p in raw if isinstance(p, str) and p.strip()]
        return tuple(parts_list) or None
    raise ValidationError("宿主停机委托命令（H9）必须是命令字符串或参数列表")


def _default_subprocess_runner(
    cmd: Sequence[str],
    *,
    input_text: str,
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        input=input_text,
        text=True,
        capture_output=True,
        timeout=timeout,
        shell=False,
        check=False,
    )


class FileHostSessionStore:
    """Host-neutral HostSessionStore backed by a local H6 JSON snapshot and optional H9 delegate."""

    def __init__(
        self,
        snapshot_path: str | Path,
        *,
        terminate_cmd: Sequence[str] | str | None = None,
        terminate_callback: Callable[[str], bool] | None = None,
        timeout_seconds: float = 30.0,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError(f"timeout_seconds must be > 0, got {timeout_seconds}")
        self._snapshot_path = Path(snapshot_path)
        self._terminate_cmd = _normalize_terminate_cmd(terminate_cmd)
        self._terminate_callback = terminate_callback
        self._timeout_seconds = float(timeout_seconds)
        self._runner = runner or _default_subprocess_runner
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._cached_snapshot: HostSessionSnapshot | None = None

    @property
    def snapshot_path(self) -> Path:
        return self._snapshot_path

    @property
    def supports_termination(self) -> bool:
        return self._terminate_cmd is not None or self._terminate_callback is not None

    @property
    def mode(self) -> Literal["readonly_h6", "full_h6_h9"]:
        return "full_h6_h9" if self.supports_termination else "readonly_h6"

    def _read_snapshot_from_disk(self) -> HostSessionSnapshot:
        path = self._snapshot_path
        if not path.is_file():
            return HostSessionSnapshot(
                trusted=False,
                sessions={},
                error=f"H6 宿主会话快照不存在：{path}",
            )
        try:
            raw_text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            return HostSessionSnapshot(
                trusted=False,
                sessions={},
                error=f"读取 H6 宿主会话快照失败（需 UTF-8 编码）：{exc}",
            )
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            return HostSessionSnapshot(
                trusted=False,
                sessions={},
                error=f"H6 宿主会话快照 JSON 损坏：{exc}",
            )
        if not isinstance(data, dict):
            return HostSessionSnapshot(
                trusted=False,
                sessions={},
                error="H6 宿主会话快照根节点必须是 JSON 对象",
            )
        version = data.get("v")
        if version != 1 or isinstance(version, bool):
            return HostSessionSnapshot(
                trusted=False,
                sessions={},
                error=f"H6 宿主会话快照协议版本不受支持：v={version!r}",
            )
        if data.get("trusted") is not True:
            err_detail = str(data.get("error") or "trusted 不为 true")
            return HostSessionSnapshot(
                trusted=False,
                sessions={},
                error=f"H6 宿主会话快照未标记为可信：{err_detail}",
            )
        updated_at = _parse_iso_utc(data.get("updated_at"))
        if updated_at is None:
            return HostSessionSnapshot(
                trusted=False,
                sessions={},
                error="H6 宿主会话快照缺少有效的带时区 updated_at 时间戳",
            )
        raw_max_age = data.get("max_age_seconds", DEFAULT_MAX_AGE_SECONDS)
        if isinstance(raw_max_age, bool) or not isinstance(raw_max_age, (int, float)) or raw_max_age <= 0:
            return HostSessionSnapshot(
                trusted=False,
                sessions={},
                error=f"H6 宿主会话快照 max_age_seconds 非法：{raw_max_age!r}",
            )
        now = self._now_fn()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        age = (now.astimezone(timezone.utc) - updated_at).total_seconds()
        if age > float(raw_max_age):
            return HostSessionSnapshot(
                trusted=False,
                sessions={},
                error=f"H6 宿主会话快照已过期（age={age:.1f}s > max_age_seconds={float(raw_max_age):.1f}s）",
            )
        if age < -MAX_FUTURE_SKEW_SECONDS:
            return HostSessionSnapshot(
                trusted=False,
                sessions={},
                error=f"H6 宿主会话快照时间戳超前本机时钟过多（skew={-age:.1f}s）",
            )

        raw_sessions = data.get("sessions")
        if not isinstance(raw_sessions, dict):
            return HostSessionSnapshot(
                trusted=False,
                sessions={},
                error="H6 宿主会话快照 sessions 字段必须是对象",
            )
        sessions: dict[str, dict[str, Any]] = {}
        for k, v in raw_sessions.items():
            if not isinstance(k, str) or not k or not isinstance(v, dict):
                return HostSessionSnapshot(
                    trusted=False,
                    sessions={},
                    error=f"H6 宿主会话快照包含非法会话项：{k!r}",
                )
            st = v.get("state")
            if not isinstance(st, str) or st not in VALID_HOST_SESSION_STATES:
                return HostSessionSnapshot(
                    trusted=False,
                    sessions={},
                    error=f"H6 宿主会话快照项 {k!r} 缺少合法 state（要求 running 或 exited，收到 {st!r}）",
                )
            sessions[k] = dict(v)
        return HostSessionSnapshot(trusted=True, sessions=sessions)

    def refresh(self) -> None:
        self._cached_snapshot = self._read_snapshot_from_disk()

    def query_sessions(self) -> HostSessionSnapshot:
        if self._cached_snapshot is None:
            self._cached_snapshot = self._read_snapshot_from_disk()
        snap = self._cached_snapshot
        return HostSessionSnapshot(
            trusted=snap.trusted,
            sessions={k: dict(v) for k, v in snap.sessions.items()},
            error=snap.error,
        )

    def get_session(self, fq_brief_key: str) -> dict[str, Any] | None:
        snap = self.query_sessions()
        if not snap.trusted:
            return None
        sess = snap.sessions.get(fq_brief_key)
        return dict(sess) if isinstance(sess, dict) else None

    def is_session_running_on_host(self, fq_brief_key: str) -> bool:
        sess = self.get_session(fq_brief_key)
        return bool(isinstance(sess, dict) and sess.get("state") == "running")

    def terminate_session(self, fq_brief_key: str) -> bool:
        """H9 neutral termination: returns False in read-only H6 mode, or verifies exit via H6 reread."""
        if not self.supports_termination:
            return False
        if not isinstance(fq_brief_key, str) or not fq_brief_key.strip():
            return False

        dispatched_ok = False
        if self._terminate_callback is not None:
            try:
                dispatched_ok = bool(self._terminate_callback(fq_brief_key))
            except Exception:
                return False
        elif self._terminate_cmd is not None:
            payload = json.dumps(
                {"v": 1, "op": "terminate", "brief_key": fq_brief_key},
                ensure_ascii=False,
            )
            try:
                proc = self._runner(
                    self._terminate_cmd,
                    input_text=payload,
                    timeout=self._timeout_seconds,
                )
            except (OSError, subprocess.TimeoutExpired):
                return False
            dispatched_ok = proc.returncode == 0

        if not dispatched_ok:
            return False

        # Re-read H6 snapshot and verify target is absent or explicitly `exited` in a trusted snapshot (5.4 H6/H9)
        self.refresh()
        snap = self.query_sessions()
        if not snap.trusted:
            return False
        entry = snap.sessions.get(fq_brief_key)
        if entry is None:
            return True
        return entry.get("state") == "exited"


def is_readonly_h6_only(host_store: Any) -> bool:
    """Return True if `host_store` is configured for read-only H6 diagnostics without H9 termination."""
    return isinstance(host_store, FileHostSessionStore) and not host_store.supports_termination


def require_full_scheduling_host_store(host_store: Any, *, command: str) -> None:
    """Fail-closed guard refusing full scheduling (`next`/`brief`) when only read-only H6 is configured."""
    if is_readonly_h6_only(host_store):
        raise ValidationError(
            f"已接入只读 H6 快照（{host_store.snapshot_path}），未配置 H9 停机委托（{ENV_HOST_TERMINATE_CMD} / --host-terminate-cmd），"
            f"仅开放诊断模式（reconcile / status / patrol --dry-run），拒绝开放完整调度（loop {command}）"
        )


def resolve_host_session_store(
    args: Any,
    config: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    home_dir: Path | None = None,
) -> HostSessionStore:
    """Resolve neutral HostSessionStore for real-forge mode.

    Precedence for H6 snapshot path:
      1. CLI `--host-sessions`
      2. Env `XXN_LOOP_HOST_SESSIONS`
      3. Config `host_sessions_path`
      4. Default `<loop_home>/host-sessions.json` (auto-attached only if file exists)

    Precedence for H9 termination bridge:
      1. CLI `--host-terminate-cmd`
      2. Env `XXN_LOOP_HOST_TERMINATE_CMD`
      3. Config `host_terminate_cmd`
    """
    eff_env = env if env is not None else os.environ
    cli_path = getattr(args, "host_sessions", None)
    env_path = (eff_env.get(ENV_HOST_SESSIONS) or "").strip()
    cfg_path = str(config.get("host_sessions_path") or "").strip()

    explicit_path = (
        str(cli_path).strip()
        if isinstance(cli_path, str) and cli_path.strip()
        else (env_path or cfg_path)
    )

    cli_term = getattr(args, "host_terminate_cmd", None)
    env_term = (eff_env.get(ENV_HOST_TERMINATE_CMD) or "").strip()
    cfg_term = config.get("host_terminate_cmd")
    term_cmd: Sequence[str] | str | None
    if isinstance(cli_term, str) and cli_term.strip():
        term_cmd = cli_term.strip()
    elif env_term:
        term_cmd = env_term
    elif cfg_term:
        term_cmd = cfg_term
    else:
        term_cmd = None

    if home_dir is None:
        resolved_home = (
            resolve_loop_storage_dir()
            if (env is None or env is os.environ)
            else Path(active_loop_home(env=eff_env))
        )
    else:
        resolved_home = Path(home_dir)

    default_path = resolved_home / DEFAULT_HOST_SESSIONS_FILENAME
    if explicit_path:
        return FileHostSessionStore(Path(explicit_path), terminate_cmd=term_cmd)
    if default_path.is_file() or term_cmd is not None:
        return FileHostSessionStore(default_path, terminate_cmd=term_cmd)

    return UnavailableHostSessionStore(
        "真实 Forge 模式未配置本机宿主会话注册表（H6 不可验证，按 fail-closed 停机）"
    )
