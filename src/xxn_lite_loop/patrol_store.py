"""Locked atomic JSON state store for patrol view-sync digests and reminder dedup."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .file_locks import atomic_write_json, file_lock
from .write_log import canonicalize_issue_ref, resolve_loop_storage_dir

PATROL_RUNTIME_FILENAME = "patrol-runtime.json"


class PatrolRuntimeStore:
    """Locked atomic JSON state for view-sync digests & reminder dedup (`<loop_home>/state/patrol-runtime.json`)."""

    def __init__(self, *, fallback_dir: Path | None = None, path: Path | None = None) -> None:
        self._fallback_dir = Path(fallback_dir) if fallback_dir is not None else None
        self._explicit_path = Path(path) if path is not None else None

    @property
    def path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        return resolve_loop_storage_dir(fallback_dir=self._fallback_dir) / "state" / PATROL_RUNTIME_FILENAME

    @property
    def lock_path(self) -> Path:
        p = self.path
        return p.parent / f".{p.name}.lock"

    def load_all(self, *, strict: bool = False) -> dict[str, Any]:
        p = self.path
        if not strict and not p.is_file():
            return {"v": 1, "issues": {}, "reminded_bells": {}, "reminded_user_waits": {}}
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw = {}
        except (OSError, json.JSONDecodeError):
            if strict:
                raise
            return {"v": 1, "issues": {}, "reminded_bells": {}, "reminded_user_waits": {}}
        if strict and (not isinstance(raw, dict) or any(
            not isinstance(raw.get(field, {}), dict) for field in ("issues", "reminded_bells", "reminded_user_waits")
        )):
            raise ValueError("巡检运行状态损坏")
        if not isinstance(raw, dict):
            return {"v": 1, "issues": {}, "reminded_bells": {}, "reminded_user_waits": {}}
        return {
            "v": 1,
            "issues": dict(raw.get("issues") or {}) if isinstance(raw.get("issues"), dict) else {},
            "reminded_bells": dict(raw.get("reminded_bells") or {}) if isinstance(raw.get("reminded_bells"), dict) else {},
            "reminded_user_waits": dict(raw.get("reminded_user_waits") or {}) if isinstance(raw.get("reminded_user_waits"), dict) else {},
        }

    def get_issue(self, issue_ref: str) -> dict[str, Any]:
        canon = canonicalize_issue_ref(issue_ref)
        entry = self.load_all()["issues"].get(canon)
        return dict(entry) if isinstance(entry, dict) else {}

    def update(
        self,
        *,
        issue_updates: Mapping[str, Mapping[str, Any]] | None = None,
        reminded_bells: Mapping[str, str] | None = None,
        reminded_user_waits: Mapping[str, str] | None = None,
    ) -> None:
        p = self.path
        p.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self.lock_path):
            state = self.load_all()
            if issue_updates:
                for ref, patch in issue_updates.items():
                    canon = canonicalize_issue_ref(ref)
                    cur = dict(state["issues"].get(canon) or {})
                    for pk, pv in patch.items():
                        if pv is None:
                            cur.pop(pk, None)
                        else:
                            cur[pk] = pv
                    state["issues"][canon] = cur
            if reminded_bells:
                state["reminded_bells"].update(dict(reminded_bells))
            if reminded_user_waits:
                state["reminded_user_waits"].update(dict(reminded_user_waits))
            atomic_write_json(p, state, prefix=".patrol-runtime.", suffix=".tmp")
