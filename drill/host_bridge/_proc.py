"""Cross-platform OS process probing/termination and locked bridge-state I/O primitives."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from xxn_lite_loop.file_locks import atomic_write_json


def parse_iso_utc(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError(f"ISO timestamp must include timezone: {raw!r}")
    return dt.astimezone(timezone.utc)


def next_monotonic_iso(state: dict[str, Any], *, floor_iso: str | None = None) -> str:
    """Return a strictly monotonic UTC ISO timestamp persisted in bridge-state.json."""
    candidate = parse_iso_utc(floor_iso) if floor_iso is not None else datetime.now(timezone.utc)
    last_raw = state.get("last_observed_at")
    if isinstance(last_raw, str) and last_raw.strip():
        last_dt = parse_iso_utc(last_raw)
        if candidate <= last_dt:
            candidate = last_dt + timedelta(microseconds=1)
    ts = candidate.isoformat(timespec="microseconds")
    state["last_observed_at"] = ts
    return ts


def _win_probe_pid(pid: int) -> tuple[bool, int | None]:
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return (ctypes.get_last_error() == 5), None  # ERROR_ACCESS_DENIED
    try:
        exit_code = ctypes.c_ulong(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False, None
        code = int(exit_code.value)
        return (True, None) if code == 259 else (False, code)  # STILL_ACTIVE = 259
    finally:
        kernel32.CloseHandle(handle)


def _posix_is_zombie(pid: int) -> bool:
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        try:
            text = proc_stat.read_text(encoding="utf-8", errors="replace")
            rparen = text.rfind(")")
            if rparen != -1:
                fields = text[rparen + 1 :].split()
                return bool(fields and fields[0] in {"Z", "X"})
        except OSError:
            return True
    res = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    return res.returncode != 0 or not res.stdout.strip() or res.stdout.strip().startswith("Z")


def probe_process_state(
    pid: int,
    *,
    proc: subprocess.Popen[bytes] | None = None,
) -> tuple[bool, int | None]:
    """Probe real OS process liveness; returns `(is_alive, exit_code_or_none)`."""
    if proc is not None:
        rc = proc.poll()
        return (True, None) if rc is None else (False, int(rc))
    if pid <= 0:
        return False, None
    if os.name == "nt":
        return _win_probe_pid(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False, None
    except PermissionError:
        return True, None
    try:
        wpid, status = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        return (not _posix_is_zombie(pid)), None
    if wpid == 0:
        return True, None
    return False, int(os.waitstatus_to_exitcode(status))


def _wait_pid_exit(pid: int, timeout: float) -> tuple[bool, int | None]:
    deadline = time.monotonic() + max(0.1, timeout)
    while time.monotonic() < deadline:
        alive, code = probe_process_state(pid)
        if not alive:
            return True, code
        time.sleep(0.02)
    alive, code = probe_process_state(pid)
    return (not alive), code


def terminate_pid(pid: int, *, timeout: float = 2.0, force: bool = False) -> tuple[bool, int | None]:
    """Terminate an OS process cleanly (or forcefully when `force=True`) on POSIX and Windows."""
    alive, code = probe_process_state(pid)
    if not alive:
        return True, code

    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x0001 | 0x00100000 | 0x1000, False, int(pid))
        if handle:
            try:
                kernel32.TerminateProcess(handle, 1)
                kernel32.WaitForSingleObject(handle, max(100, int(timeout * 1000)))
                exit_code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    val = int(exit_code.value)
                    if val != 259:
                        return True, val
            finally:
                kernel32.CloseHandle(handle)
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/F", "/T"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return _wait_pid_exit(pid, max(0.5, timeout))

    try:
        os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
    except ProcessLookupError:
        return True, None
    exited, code = _wait_pid_exit(pid, timeout)
    if exited or force:
        return exited, code
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True, None
    return _wait_pid_exit(pid, 2.0)


def load_bridge_state(state_file: Path) -> dict[str, Any]:
    if not state_file.is_file():
        return {
            "v": 1,
            "loop_home": None,
            "max_age_seconds": None,
            "last_observed_at": None,
            "support_sessions": {},
            "sessions": {},
        }
    data = json.loads(state_file.read_text(encoding="utf-8"))
    data.setdefault("v", 1)
    data.setdefault("loop_home", None)
    data.setdefault("max_age_seconds", None)
    data.setdefault("last_observed_at", None)
    data.setdefault("support_sessions", {})
    data.setdefault("sessions", {})
    return data


def resolve_state_max_age_seconds(
    state: Mapping[str, Any], *, explicit: int | None = None, default: int = 3600
) -> int:
    if explicit is not None:
        if isinstance(explicit, bool) or int(explicit) <= 0:
            raise ValueError(f"max_age_seconds must be a positive integer, got {explicit!r}")
        return int(explicit)
    saved = state.get("max_age_seconds")
    if isinstance(saved, int) and not isinstance(saved, bool) and saved > 0:
        return saved
    return int(default)


def save_bridge_state(state_file: Path, state: Mapping[str, Any]) -> None:
    atomic_write_json(state_file, state, indent=2, sort_keys=True, trailing_newline=True, newline="\n")


def append_timeline_event(timeline_path: Path, event: Mapping[str, Any]) -> None:
    timeline_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(event), ensure_ascii=False) + "\n"
    with timeline_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def make_timeline_event(entry: Mapping[str, Any], *, state_override: str | None = None) -> dict[str, Any]:
    st = state_override or str(entry["state"])
    ev: dict[str, Any] = {
        "brief_key": entry["brief_key"],
        "session_id": entry["session_id"],
        "state": st,
        "title": entry["title"],
        "pid": int(entry["pid"]),
        "context_pct": int(entry.get("context_pct", 10)),
        "turns": int(entry.get("turns", 1)),
        "observed_at": str(entry["observed_at"]),
    }
    if st == "exited":
        ev["exit_reason"] = entry.get("exit_reason") or "exited"
        ev["exit_code"] = entry.get("exit_code")
    return ev


def write_h6_snapshot(
    snapshot_path: Path,
    state: Mapping[str, Any],
    *,
    updated_at: str,
    max_age_seconds: int = 3600,
    loop_home: str | None = None,
) -> dict[str, Any]:
    sessions: dict[str, dict[str, Any]] = {}
    state_home = state.get("loop_home")
    for fq_key, raw in sorted(dict(state.get("sessions") or {}).items()):
        entry_home = raw.get("loop_home")
        effective_home = entry_home if (isinstance(entry_home, str) and entry_home) else state_home
        if loop_home is not None and isinstance(effective_home, str) and effective_home and effective_home != loop_home:
            continue
        sessions[fq_key] = {
            "session_id": str(raw["session_id"]),
            "brief_key": str(raw["brief_key"]),
            "title": str(raw["title"]),
            "pid": int(raw["pid"]),
            "state": str(raw["state"]),
            "started_at": str(raw["started_at"]),
            "observed_at": str(raw["observed_at"]),
            "context_pct": int(raw.get("context_pct", 10)),
            "turns": int(raw.get("turns", 1)),
            "exit_reason": raw.get("exit_reason"),
            "exit_code": raw.get("exit_code"),
        }
    snap = {
        "v": 1,
        "trusted": True,
        "updated_at": updated_at,
        "max_age_seconds": int(max_age_seconds),
        "sessions": sessions,
    }
    atomic_write_json(snapshot_path, snap, indent=2, sort_keys=True, trailing_newline=True, newline="\n")
    return snap
