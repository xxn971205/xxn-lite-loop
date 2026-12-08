"""Real OS process-backed H6/H9/E1/E6 host session bridge for Phase 3 drills."""

from __future__ import annotations

import hashlib
import os
import re
import signal
import subprocess
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from xxn_lite_loop.file_locks import file_lock
from xxn_lite_loop.write_log_reconcile import canonical_issue_lock_key

from drill.host_bridge._proc import (
    append_timeline_event,
    load_bridge_state,
    make_timeline_event,
    next_monotonic_iso,
    probe_process_state,
    save_bridge_state,
    terminate_pid,
    write_h6_snapshot,
)
from drill.sandbox_io import format_cmd_arg

TERMINATE_CLI_SCRIPT = Path(__file__).resolve().with_name("terminate_cli.py")

DEFAULT_SUPPORT_SESSIONS: tuple[tuple[str, str], ...] = (
    ("support-partner", "Loop·搭档"),
    ("support-scheduler", "Loop·调度"),
    ("support-patrol", "Loop·巡检"),
    ("support-sim-user", "Loop·模拟用户"),
)

_WORKER_CODE = (
    "import signal, sys, time\n"
    "def _stop(signum, frame):\n"
    "    sys.exit(0)\n"
    "for _name in ('SIGTERM', 'SIGINT'):\n"
    "    _sig = getattr(signal, _name, None)\n"
    "    if _sig is not None:\n"
    "        try:\n"
    "            signal.signal(_sig, _stop)\n"
    "        except (OSError, ValueError):\n"
    "            pass\n"
    "while True:\n"
    "    time.sleep(0.5)\n"
)


@dataclass(frozen=True)
class HostSessionRecord:
    """Immutable snapshot of a process-backed host session entry."""

    session_id: str
    brief_key: str
    title: str
    pid: int
    state: str
    started_at: str
    observed_at: str
    context_pct: int = 10
    turns: int = 1
    exit_reason: str | None = None
    exit_code: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id, "brief_key": self.brief_key, "title": self.title,
            "pid": self.pid, "state": self.state, "started_at": self.started_at,
            "observed_at": self.observed_at, "context_pct": self.context_pct, "turns": self.turns,
            "exit_reason": self.exit_reason, "exit_code": self.exit_code,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HostSessionRecord:
        return cls(
            session_id=str(data["session_id"]), brief_key=str(data["brief_key"]),
            title=str(data["title"]), pid=int(data["pid"]), state=str(data["state"]),
            started_at=str(data["started_at"]), observed_at=str(data["observed_at"]),
            context_pct=int(data.get("context_pct", 10)), turns=int(data.get("turns", 1)),
            exit_reason=data.get("exit_reason"), exit_code=data.get("exit_code"),
        )


def parse_brief_identity(fq_brief_key: str) -> tuple[str, str]:
    """Return `(issue_ref, unit)` from `<issue_ref>:brief:<unit>#<attempt>`."""
    issue_ref, sep, rest = fq_brief_key.partition(":brief:")
    if not sep or not issue_ref.strip() or not rest.strip():
        raise ValueError(f"非法 fq_brief_key（需包含 ':brief:'）: {fq_brief_key!r}")
    unit = rest.rsplit("#", 1)[0] if "#" in rest else rest
    return issue_ref, unit


def canonicalize_brief_issue_ref(issue_ref: str) -> str:
    """Canonicalize an issue reference identically to protocol-layer `canonical_issue_lock_key`."""
    return canonical_issue_lock_key(issue_ref)


def _canonical_brief_identity(fq_brief_key: str) -> tuple[str, str, str]:
    issue_ref, unit = parse_brief_identity(fq_brief_key)
    _, _, rest = fq_brief_key.partition(":brief:")
    return canonicalize_brief_issue_ref(issue_ref), unit, rest.strip()


def is_mainline_brief(fq_brief_key: str) -> bool:
    """Return True when the brief belongs to a mainline role (not `跟进`)."""
    _, unit = parse_brief_identity(fq_brief_key)
    return unit != "跟进"


def _default_bridge_state_dir(loop_home: Path) -> Path:
    digest = hashlib.sha256(str(loop_home).encode("utf-8")).hexdigest()[:12]
    return (loop_home.parent / f".xxn-host-bridge-{digest}").resolve()


def _validate_spawn_command(command: Sequence[str] | None) -> list[str]:
    if command is None:
        return [sys.executable, "-u", "-c", _WORKER_CODE]
    if isinstance(command, (str, bytes, bytearray)) or not isinstance(command, Sequence):
        raise ValueError("command must be a non-empty sequence of strings")
    argv = [tok for tok in command if isinstance(tok, str) and tok]
    if not argv or len(argv) != len(command):
        raise ValueError("command must contain only non-empty strings")
    return argv


class HostSessionBridge:
    """Process-backed host session manager implementing H6, H9, I8, E1, and E6."""

    def __init__(
        self,
        *,
        loop_home: Path | str,
        bridge_state_dir: Path | str | None = None,
        timeline_path: Path | str | None = None,
        snapshot_path: Path | str | None = None,
        max_age_seconds: int = 3600,
    ) -> None:
        if isinstance(max_age_seconds, bool) or int(max_age_seconds) <= 0:
            raise ValueError(f"max_age_seconds must be a positive integer, got {max_age_seconds!r}")
        self.loop_home = Path(loop_home).expanduser().resolve()
        self.bridge_state_dir = (
            Path(bridge_state_dir).expanduser().resolve()
            if bridge_state_dir is not None
            else _default_bridge_state_dir(self.loop_home)
        )
        self.state_file = (self.bridge_state_dir / "bridge-state.json").resolve()
        self.lock_file = (self.bridge_state_dir / "bridge-state.lock").resolve()
        self.snapshot_path = (
            Path(snapshot_path).expanduser().resolve()
            if snapshot_path is not None
            else (self.loop_home / "host-sessions.json").resolve()
        )
        self.timeline_path = (
            Path(timeline_path).expanduser().resolve()
            if timeline_path is not None
            else (self.bridge_state_dir / "host_sessions_timeline.jsonl").resolve()
        )
        self.max_age_seconds = int(max_age_seconds)
        self._procs: dict[str, subprocess.Popen[bytes]] = {}
        self._owned_session_ids: set[str] = set()

    def __enter__(self) -> HostSessionBridge:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.cleanup()

    def _ensure_state_metadata(self, state: dict[str, Any]) -> None:
        home_str = str(self.loop_home)
        if not state.get("loop_home"):
            state["loop_home"] = home_str
        if state.get("loop_home") == home_str or state.get("max_age_seconds") is None:
            state["max_age_seconds"] = self.max_age_seconds

    def _is_owned_entry(self, entry: Mapping[str, Any], state: Mapping[str, Any]) -> bool:
        sid = entry.get("session_id")
        if isinstance(sid, str) and sid in self._owned_session_ids:
            return True
        entry_home = entry.get("loop_home")
        if isinstance(entry_home, str) and entry_home:
            return entry_home == str(self.loop_home)
        state_home = state.get("loop_home")
        return state_home in (None, str(self.loop_home))

    def _snapshot_updated_at(self, state: Mapping[str, Any], *, now_iso: str | None = None) -> str:
        if now_iso is not None:
            return now_iso
        now_str = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        last_raw = state.get("last_observed_at")
        return max(now_str, last_raw) if isinstance(last_raw, str) and last_raw else now_str

    def _probe_and_reconcile_locked(
        self,
        state: dict[str, Any],
        *,
        now_iso: str | None = None,
    ) -> tuple[bool, list[dict[str, Any]]]:
        dirty = False
        exited_events: list[dict[str, Any]] = []
        for fq_key, entry in sorted(state["sessions"].items()):
            if not self._is_owned_entry(entry, state):
                continue
            proc = self._procs.get(fq_key)
            if entry["state"] == "exited":
                if proc is not None:
                    rc = proc.poll()
                    if rc is not None:
                        if entry.get("exit_code") is None:
                            entry["exit_code"] = int(rc)
                            dirty = True
                        self._procs.pop(fq_key, None)
                continue

            alive, exit_code = probe_process_state(int(entry["pid"]), proc=proc)
            if alive:
                continue

            if proc is not None and proc.poll() is not None:
                self._procs.pop(fq_key, None)
            ts = next_monotonic_iso(state, floor_iso=now_iso)
            pending = entry.get("pending_exit_reason")
            exit_reason = (
                pending
                if isinstance(pending, str) and pending
                else ("exited_normally" if exit_code == 0 else "crashed")
            )
            entry.update(
                state="exited",
                exit_reason=exit_reason,
                exit_code=exit_code,
                observed_at=ts,
                pending_exit_reason=None,
            )
            exited_events.append(make_timeline_event(entry, state_override="exited"))
            dirty = True
        return dirty, exited_events

    def _reconcile_and_persist_locked(
        self,
        state: dict[str, Any],
        *,
        now_iso: str | None = None,
        force_snapshot: bool = False,
    ) -> dict[str, Any] | None:
        dirty, exited_events = self._probe_and_reconcile_locked(state, now_iso=now_iso)
        if not (dirty or exited_events or force_snapshot):
            return None
        save_bridge_state(self.state_file, state)
        snap = write_h6_snapshot(
            self.snapshot_path,
            state,
            updated_at=self._snapshot_updated_at(state, now_iso=now_iso),
            max_age_seconds=self.max_age_seconds,
            loop_home=str(self.loop_home),
        )
        for ev in exited_events:
            append_timeline_event(self.timeline_path, ev)
        return snap

    def _validate_registration_locked(
        self,
        state: Mapping[str, Any],
        fq_brief_key: str,
        *,
        title: str,
    ) -> None:
        if not isinstance(title, str) or not title.strip():
            raise ValueError("session title must be a non-empty string")
        canon_issue, unit, rest = _canonical_brief_identity(fq_brief_key)
        if fq_brief_key in state["sessions"]:
            raise RuntimeError(f"会话 {fq_brief_key} 已登记，禁止重复启动或重开")
        for existing in state["sessions"].values():
            if not self._is_owned_entry(existing, state):
                continue
            ex_issue, ex_unit, ex_rest = _canonical_brief_identity(existing["brief_key"])
            if ex_issue == canon_issue and ex_rest == rest:
                raise RuntimeError(
                    f"会话 {fq_brief_key} 与已登记别名 {existing['brief_key']} 重复，禁止重复启动或重开"
                )
            if (
                unit != "跟进"
                and existing["state"] == "running"
                and ex_unit != "跟进"
                and ex_issue == canon_issue
            ):
                raise RuntimeError(
                    f"I8 主线并发护栏拦截：需求 {canon_issue} 已有在跑主线会话 "
                    f"{existing['brief_key']}（pid={existing['pid']}），拒绝启动 {fq_brief_key}"
                )

    def _register_session_locked(
        self,
        state: dict[str, Any],
        fq_brief_key: str,
        *,
        title: str,
        pid: int,
        observed_at: str | None,
        context_pct: int,
        turns: int,
    ) -> HostSessionRecord:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", fq_brief_key).strip("-")
        session_id = f"sess-{slug}-{uuid.uuid4().hex[:8]}"
        ts = next_monotonic_iso(state, floor_iso=observed_at)
        entry: dict[str, Any] = {
            "session_id": session_id, "brief_key": fq_brief_key, "title": title,
            "pid": int(pid), "state": "running", "started_at": ts, "observed_at": ts,
            "context_pct": int(context_pct), "turns": int(turns),
            "exit_reason": None, "exit_code": None, "pending_exit_reason": None,
            "loop_home": str(self.loop_home),
        }
        self._owned_session_ids.add(session_id)
        state["sessions"][fq_brief_key] = entry
        save_bridge_state(self.state_file, state)
        write_h6_snapshot(
            self.snapshot_path,
            state,
            updated_at=ts,
            max_age_seconds=self.max_age_seconds,
            loop_home=str(self.loop_home),
        )
        append_timeline_event(self.timeline_path, make_timeline_event(entry, state_override="running"))
        return HostSessionRecord.from_dict(entry)

    def start_support_sessions(
        self,
        *,
        sessions: tuple[tuple[str, str], ...] = DEFAULT_SUPPORT_SESSIONS,
        observed_at: str | None = None,
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        with file_lock(self.lock_file):
            state = load_bridge_state(self.state_file)
            self._ensure_state_metadata(state)
            support = state["support_sessions"]
            for sid, title in sessions:
                existing = support.get(sid)
                if existing is not None:
                    if existing.get("state") == "running":
                        continue
                    raise RuntimeError(f"辅助会话 {sid} 已结束，不允许重新打开")
                ts = next_monotonic_iso(state, floor_iso=observed_at)
                ev = {
                    "brief_key": None,
                    "session_id": sid,
                    "state": "running",
                    "title": title,
                    "observed_at": ts,
                }
                support[sid] = dict(ev)
                events.append(ev)
            save_bridge_state(self.state_file, state)
            for ev in events:
                append_timeline_event(self.timeline_path, ev)
        return events

    def stop_support_sessions(
        self,
        *,
        exit_reason: str = "drill_finished",
        observed_at: str | None = None,
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        with file_lock(self.lock_file):
            state = load_bridge_state(self.state_file)
            self._ensure_state_metadata(state)
            for sid, info in state["support_sessions"].items():
                if info.get("state") != "running":
                    continue
                ts = next_monotonic_iso(state, floor_iso=observed_at)
                ev = {
                    "brief_key": None,
                    "session_id": sid,
                    "state": "exited",
                    "exit_reason": exit_reason,
                    "title": info["title"],
                    "observed_at": ts,
                }
                info.update(state="exited", exit_reason=exit_reason, observed_at=ts)
                events.append(ev)
            save_bridge_state(self.state_file, state)
            for ev in events:
                append_timeline_event(self.timeline_path, ev)
        return events

    def spawn_session(
        self,
        fq_brief_key: str,
        *,
        title: str,
        observed_at: str | None = None,
        context_pct: int = 10,
        turns: int = 1,
        command: Sequence[str] | None = None,
        cwd: Path | str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> HostSessionRecord:
        parse_brief_identity(fq_brief_key)
        if not isinstance(title, str) or not title.strip():
            raise ValueError("session title must be a non-empty string")
        cmd_argv = _validate_spawn_command(command)
        popen_cwd = str(Path(cwd).expanduser().resolve()) if cwd is not None else None
        popen_env = dict(env) if env is not None else None

        with file_lock(self.lock_file):
            state = load_bridge_state(self.state_file)
            self._ensure_state_metadata(state)
            self._reconcile_and_persist_locked(state)
            self._validate_registration_locked(state, fq_brief_key, title=title)

            proc = subprocess.Popen(
                cmd_argv,
                cwd=popen_cwd,
                env=popen_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if proc.poll() is not None:
                raise RuntimeError(f"拉起演练会话子进程失败（rc={proc.returncode}）")

            self._procs[fq_brief_key] = proc
            return self._register_session_locked(
                state,
                fq_brief_key,
                title=title,
                pid=int(proc.pid),
                observed_at=observed_at,
                context_pct=context_pct,
                turns=turns,
            )

    def attach_session(
        self,
        fq_brief_key: str,
        *,
        title: str,
        pid: int,
        observed_at: str | None = None,
        context_pct: int = 10,
        turns: int = 1,
    ) -> HostSessionRecord:
        """Attach an already-running external host process PID to H6/H9/E1 tracking."""
        parse_brief_identity(fq_brief_key)
        if not isinstance(title, str) or not title.strip():
            raise ValueError("session title must be a non-empty string")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise ValueError(f"pid must be a positive integer, got {pid!r}")

        with file_lock(self.lock_file):
            state = load_bridge_state(self.state_file)
            self._ensure_state_metadata(state)
            self._reconcile_and_persist_locked(state)
            self._validate_registration_locked(state, fq_brief_key, title=title)

            alive, _ = probe_process_state(pid)
            if not alive:
                raise RuntimeError(f"外部进程 pid={pid} 未存活，拒绝登记会话 {fq_brief_key}")

            return self._register_session_locked(
                state,
                fq_brief_key,
                title=title,
                pid=pid,
                observed_at=observed_at,
                context_pct=context_pct,
                turns=turns,
            )

    def sync_snapshot(self, *, now_iso: str | None = None) -> dict[str, Any]:
        with file_lock(self.lock_file):
            state = load_bridge_state(self.state_file)
            self._ensure_state_metadata(state)
            snap = self._reconcile_and_persist_locked(state, now_iso=now_iso, force_snapshot=True)
            assert snap is not None
            return snap

    def inject_crash(self, fq_brief_key: str, *, turns: int | None = None) -> dict[str, Any]:
        """E1 real crash injection: force-kill live OS process and persist atomically under lock."""
        with file_lock(self.lock_file):
            state = load_bridge_state(self.state_file)
            self._ensure_state_metadata(state)
            self._reconcile_and_persist_locked(state)
            entry = state["sessions"].get(fq_brief_key)
            if entry is None or not self._is_owned_entry(entry, state):
                raise RuntimeError(f"未知会话，无法注入崩溃: {fq_brief_key}")
            proc = self._procs.get(fq_brief_key)
            pid = int(entry["pid"])
            alive, _ = probe_process_state(pid, proc=proc)
            if entry["state"] != "running" or not alive:
                raise RuntimeError(f"目标会话 {fq_brief_key} 已非运行态，无法注入崩溃")

            exit_code: int | None
            if proc is not None:
                if os.name != "nt":
                    os.kill(pid, signal.SIGKILL)
                else:
                    proc.kill()
                exit_code = int(proc.wait(timeout=5.0))
                self._procs.pop(fq_brief_key, None)
            else:
                terminated, exit_code = terminate_pid(pid, timeout=5.0, force=True)
                if not terminated:
                    raise RuntimeError(f"强杀进程 pid={pid} 超时未退出")

            if exit_code == 0:
                raise RuntimeError(f"强杀进程 pid={pid} 后返回了意外的 0 退出码")

            ts = next_monotonic_iso(state)
            if turns is not None:
                entry["turns"] = int(turns)
            entry.update(
                state="exited",
                exit_reason="crashed",
                exit_code=exit_code,
                observed_at=ts,
                pending_exit_reason=None,
            )
            ev = make_timeline_event(entry, state_override="exited")
            save_bridge_state(self.state_file, state)
            write_h6_snapshot(
                self.snapshot_path,
                state,
                updated_at=ts,
                max_age_seconds=self.max_age_seconds,
                loop_home=str(self.loop_home),
            )
            append_timeline_event(self.timeline_path, ev)
            return ev

    def report_context_usage(
        self,
        fq_brief_key: str,
        *,
        context_pct: int,
        turns: int | None = None,
        observed_at: str | None = None,
    ) -> dict[str, Any]:
        """E6 context-usage report: requires real OS process to still be alive."""
        with file_lock(self.lock_file):
            state = load_bridge_state(self.state_file)
            self._ensure_state_metadata(state)
            self._reconcile_and_persist_locked(state)
            entry = state["sessions"].get(fq_brief_key)
            if entry is None or not self._is_owned_entry(entry, state):
                raise RuntimeError(f"未知会话，无法上报上下文: {fq_brief_key}")
            proc = self._procs.get(fq_brief_key)
            alive, _ = probe_process_state(int(entry["pid"]), proc=proc)
            if entry["state"] != "running" or not alive:
                raise RuntimeError(f"会话 {fq_brief_key} 已退出，拒绝上报上下文占用")

            ts = next_monotonic_iso(state, floor_iso=observed_at)
            entry["context_pct"] = int(context_pct)
            if turns is not None:
                entry["turns"] = int(turns)
            entry["observed_at"] = ts
            ev = make_timeline_event(entry, state_override="running")
            save_bridge_state(self.state_file, state)
            write_h6_snapshot(
                self.snapshot_path,
                state,
                updated_at=ts,
                max_age_seconds=self.max_age_seconds,
                loop_home=str(self.loop_home),
            )
            append_timeline_event(self.timeline_path, ev)
            return ev

    def build_terminate_cmd(
        self,
        *,
        python_exe: str | None = None,
        is_windows: bool | None = None,
    ) -> str:
        tokens = [
            python_exe or sys.executable, str(TERMINATE_CLI_SCRIPT),
            "--state-file", str(self.state_file),
            "--snapshot", str(self.snapshot_path),
            "--timeline", str(self.timeline_path),
        ]
        return " ".join(format_cmd_arg(tok, is_windows=is_windows) for tok in tokens)

    def cleanup(self) -> None:
        for fq_key, proc in list(self._procs.items()):
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
                except OSError:
                    pass
            self._procs.pop(fq_key, None)

        if self.state_file.is_file():
            try:
                with file_lock(self.lock_file, timeout_seconds=5.0):
                    state = load_bridge_state(self.state_file)
                    for entry in state["sessions"].values():
                        if not self._is_owned_entry(entry, state):
                            continue
                        if entry.get("state") == "running":
                            pid = int(entry.get("pid", 0))
                            if pid > 0 and pid != os.getpid():
                                terminate_pid(pid, timeout=1.0, force=False)
            except OSError:
                pass
