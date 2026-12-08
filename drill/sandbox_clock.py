"""Deterministic virtual UTC clock and isolated CLI runner for local drill sandboxes."""

from __future__ import annotations

import importlib
import io
import os
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_NOW_ISO_MODULES: tuple[str, ...] = (
    "xxn_lite_loop.forge",
    "xxn_lite_loop.store",
    "xxn_lite_loop.write_ops",
    "xxn_lite_loop.write_log",
    "xxn_lite_loop.write_log_reconcile",
    "xxn_lite_loop.ledger_sync",
    "xxn_lite_loop.receipt",
    "xxn_lite_loop.receipt_bundle",
    "xxn_lite_loop.receipt_intent",
    "xxn_lite_loop.pr_hydration",
    "xxn_lite_loop.baseline_integrity",
    "xxn_lite_loop.doctor",
    "xxn_lite_loop.retro_preflight",
    "xxn_lite_loop.commands_partner",
)

_NOW_UTC_Z_MODULES: tuple[str, ...] = (
    "xxn_lite_loop.follow_state",
    "xxn_lite_loop.follow",
    "xxn_lite_loop.follow_send",
)

_DATETIME_MODULES: tuple[str, ...] = (
    "xxn_lite_loop.forge",
    "xxn_lite_loop.patrol",
    "xxn_lite_loop.patrol_runtime",
    "xxn_lite_loop.host_sessions",
    "xxn_lite_loop.receipt_intent",
    "xxn_lite_loop.follow_state",
)

_AMBIENT_ENV_TO_CLEAR: tuple[str, ...] = (
    "XXN_LOOP_SESSION_ROOT",
    "XXN_LOOP_DRILL_SCOPE",
    "XXN_LOOP_FOLLOW_TRANSPORT_CMD",
    "XXN_LOOP_HOST_SESSIONS",
    "XXN_LOOP_HOST_TERMINATE_CMD",
    "LOOP_STORE",
    "LOOP_CONFIG",
    "LOOP_FORGE",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "GH_HOST",
    "GITLAB_TOKEN",
    "GITLAB_ACCESS_TOKEN",
    "GITLAB_HOST",
)


class VirtualClock:
    """Monotonic virtual UTC clock patched cleanly into xxn_lite_loop without modifying src/."""

    def __init__(self, start: datetime | None = None) -> None:
        base = start or datetime(2026, 12, 8, 9, 0, 0, tzinfo=timezone.utc)
        if base.tzinfo is None:
            base = base.replace(tzinfo=timezone.utc)
        self._current: datetime = base.astimezone(timezone.utc).replace(microsecond=0)

    def now(self, tz: Any = None) -> datetime:
        if tz is None:
            return self._current
        return self._current.astimezone(tz)

    def now_iso(self) -> str:
        return self._current.isoformat(timespec="seconds")

    def now_utc_z(self) -> str:
        return self._current.isoformat(timespec="seconds").replace("+00:00", "Z")

    def advance(self, *, seconds: int = 1, minutes: int = 0) -> datetime:
        delta = timedelta(seconds=seconds, minutes=minutes)
        if delta.total_seconds() < 0:
            raise ValueError("VirtualClock cannot move backwards")
        self._current = self._current + delta
        return self._current

    @contextmanager
    def patched(self) -> Iterator[None]:
        """Patch `now_iso`, `_now_utc_iso`, and `datetime.now` across xxn_lite_loop modules."""
        clock = self

        class _VirtualDatetime(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
                return clock.now(tz)

        def _fake_now_iso() -> str:
            return clock.now_iso()

        def _fake_now_utc_z() -> str:
            return clock.now_utc_z()

        saved: list[tuple[Any, str, Any]] = []
        try:
            for mod_name in _NOW_ISO_MODULES:
                mod = importlib.import_module(mod_name)
                if hasattr(mod, "now_iso"):
                    saved.append((mod, "now_iso", getattr(mod, "now_iso")))
                    setattr(mod, "now_iso", _fake_now_iso)
            for mod_name in _NOW_UTC_Z_MODULES:
                mod = importlib.import_module(mod_name)
                if hasattr(mod, "_now_utc_iso"):
                    saved.append((mod, "_now_utc_iso", getattr(mod, "_now_utc_iso")))
                    setattr(mod, "_now_utc_iso", _fake_now_utc_z)
            for mod_name in _DATETIME_MODULES:
                mod = importlib.import_module(mod_name)
                if hasattr(mod, "datetime"):
                    saved.append((mod, "datetime", getattr(mod, "datetime")))
                    setattr(mod, "datetime", _VirtualDatetime)
            yield
        finally:
            for mod, attr, orig in reversed(saved):
                setattr(mod, attr, orig)


def run_cli_isolated(
    argv: Sequence[str],
    *,
    cwd: Path | str,
    loop_home: Path | str,
    fake_home: Path | str,
    clock: VirtualClock,
    extra_env: Mapping[str, str] | None = None,
) -> tuple[int, str, str]:
    """Run real `xxn_lite_loop.cli:main(argv)` under isolated env, cwd, and VirtualClock."""
    from xxn_lite_loop import cli as loop_cli

    prev_cwd = os.getcwd()
    prev_env = os.environ.copy()
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    rc = 0
    try:
        for key in _AMBIENT_ENV_TO_CLEAR:
            os.environ.pop(key, None)
        os.environ["HOME"] = str(fake_home)
        os.environ["USERPROFILE"] = str(fake_home)
        os.environ["XXN_LOOP_HOME"] = str(loop_home)
        os.environ["PYTHONUTF8"] = "1"
        os.environ["PYTHONIOENCODING"] = "utf-8"
        if extra_env:
            for k, v in extra_env.items():
                os.environ[k] = v

        os.chdir(str(cwd))
        with clock.patched(), redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
            try:
                rc = int(loop_cli.main(list(argv)))
            except SystemExit as exc:
                code = exc.code
                rc = int(code) if isinstance(code, int) else (0 if code is None else 1)
    finally:
        os.chdir(prev_cwd)
        os.environ.clear()
        os.environ.update(prev_env)

    return rc, stdout_buf.getvalue(), stderr_buf.getvalue()
