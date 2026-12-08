#!/usr/bin/env python3
"""Standalone H9 termination CLI implementing `XXN_LOOP_HOST_TERMINATE_CMD` contract.

Reads `{"v": 1, "op": "terminate", "brief_key": "<fq_brief_key>"}` from stdin,
terminates the real OS process tracked in `bridge-state.json` under cross-process
file lock, verifies real exit, and atomically refreshes H6 `host-sessions.json`
and `host_sessions_timeline.jsonl`.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC_DIR = _REPO_ROOT / "src"
for _p in (str(_REPO_ROOT), str(_SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from xxn_lite_loop.file_locks import file_lock  # noqa: E402

from drill.host_bridge._proc import (  # noqa: E402
    append_timeline_event,
    load_bridge_state,
    make_timeline_event,
    next_monotonic_iso,
    probe_process_state,
    resolve_state_max_age_seconds,
    save_bridge_state,
    terminate_pid,
    write_h6_snapshot,
)


def _parse_stdin_payload(raw_text: str) -> str:
    try:
        payload: Any = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid H9 stdin JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("H9 stdin payload must be a JSON object")
    version = payload.get("v")
    if isinstance(version, bool) or version != 1:
        raise ValueError(f"unsupported H9 protocol version: {version!r}")
    if payload.get("op") != "terminate":
        raise ValueError(f"unsupported H9 op: {payload.get('op')!r}")
    brief_key = payload.get("brief_key")
    if not isinstance(brief_key, str) or not brief_key.strip():
        raise ValueError("H9 brief_key must be a non-empty string")
    return brief_key.strip()


def run_terminate(
    *,
    state_file: Path,
    snapshot_path: Path,
    timeline_path: Path,
    brief_key: str,
    lock_file: Path | None = None,
    max_age_seconds: int | None = None,
    timeout: float = 2.0,
) -> int:
    resolved_state = Path(state_file).expanduser().resolve()
    resolved_snapshot = Path(snapshot_path).expanduser().resolve()
    resolved_timeline = Path(timeline_path).expanduser().resolve()
    effective_lock = (
        Path(lock_file).expanduser().resolve()
        if lock_file is not None
        else resolved_state.with_suffix(".lock")
    )
    with file_lock(effective_lock):
        state = load_bridge_state(resolved_state)
        entry = state["sessions"].get(brief_key)
        snapshot_loop_home = (
            entry.get("loop_home")
            if isinstance(entry, dict) and isinstance(entry.get("loop_home"), str) and entry.get("loop_home")
            else (state.get("loop_home") if isinstance(state.get("loop_home"), str) and state.get("loop_home") else None)
        )
        effective_max_age = resolve_state_max_age_seconds(
            state, loop_home=snapshot_loop_home, explicit=max_age_seconds
        )

        if entry is None or entry.get("state") == "exited":
            # Idempotent: preserve prior exit_reason (e.g. E1 `crashed`) without duplicate timeline lines.
            now_ts = datetime.now(timezone.utc).isoformat(timespec="microseconds")
            write_h6_snapshot(
                resolved_snapshot,
                state,
                updated_at=now_ts,
                max_age_seconds=effective_max_age,
                loop_home=snapshot_loop_home,
            )
            return 0

        pid = int(entry.get("pid", 0))
        alive_before, exit_code_before = probe_process_state(pid)
        if not alive_before:
            ts = next_monotonic_iso(state)
            pending = entry.get("pending_exit_reason")
            reason = pending if (isinstance(pending, str) and pending) else (
                "exited_normally" if exit_code_before == 0 else "crashed"
            )
            entry.update(state="exited", exit_reason=reason, exit_code=exit_code_before, observed_at=ts, pending_exit_reason=None)
            append_timeline_event(resolved_timeline, make_timeline_event(entry, state_override="exited"))
            save_bridge_state(resolved_state, state)
            write_h6_snapshot(
                resolved_snapshot,
                state,
                updated_at=ts,
                max_age_seconds=effective_max_age,
                loop_home=snapshot_loop_home,
            )
            return 0

        terminated, exit_code = terminate_pid(pid, timeout=timeout, force=False)
        if not terminated:
            return 1

        ts = next_monotonic_iso(state)
        entry.update(
            state="exited",
            exit_reason="terminated_by_scheduler",
            exit_code=exit_code,
            observed_at=ts,
            pending_exit_reason=None,
        )
        append_timeline_event(resolved_timeline, make_timeline_event(entry, state_override="exited"))
        save_bridge_state(resolved_state, state)
        write_h6_snapshot(
            resolved_snapshot,
            state,
            updated_at=ts,
            max_age_seconds=effective_max_age,
            loop_home=snapshot_loop_home,
        )
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="H9 host session termination delegate CLI")
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--timeline", required=True)
    parser.add_argument("--lock-file", default=None)
    parser.add_argument("--max-age-seconds", type=int, default=None)
    parser.add_argument("--timeout", type=float, default=2.0)
    args = parser.parse_args(argv)

    try:
        brief_key = _parse_stdin_payload(sys.stdin.read())
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    return run_terminate(
        state_file=Path(args.state_file),
        snapshot_path=Path(args.snapshot),
        timeline_path=Path(args.timeline),
        brief_key=brief_key,
        lock_file=Path(args.lock_file) if args.lock_file else None,
        max_age_seconds=args.max_age_seconds,
        timeout=args.timeout,
    )


if __name__ == "__main__":
    raise SystemExit(main())
