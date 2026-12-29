"""Locked atomic JSON state store for patrol view-sync digests and reminder dedup."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .body_hash import issue_body_sha256
from .engine import FoldedIssue, _is_retro_ended, all_unstopped_briefs, is_retro_on
from .file_locks import atomic_write_json, file_lock
from .write_log import canonicalize_issue_ref, resolve_loop_storage_dir

PATROL_RUNTIME_FILENAME = "patrol-runtime.json"
CLOSED_WATERMARK_LOOKBACK_SECONDS = 600


def _parse_iso_dt(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    try:
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _issue_write_log_sha256(issue_ref: str, wl_entries: Sequence[Mapping[str, Any]]) -> str:
    """Deterministic SHA-256 of ALL local write-log entries for `issue_ref` (including `takeover_void`)."""
    canon = canonicalize_issue_ref(issue_ref)
    items = [
        entry
        for entry in wl_entries
        if isinstance(entry, Mapping)
        and isinstance(entry.get("issue"), str)
        and canonicalize_issue_ref(entry["issue"]) == canon
    ]
    return log_digest(items)


def log_digest(items: Sequence[Mapping[str, Any]]) -> str:
    raw = json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _build_issue_cache_fingerprint(
    issue: Mapping[str, Any],
    issue_ref: str,
    wl_entries: Sequence[Mapping[str, Any]],
    *,
    comments_loaded: bool = False,
) -> dict[str, Any]:
    """Build observable issue + local-log fingerprint for ended/takeover early-exit screening."""
    if comments_loaded:
        raw_comments = issue.get("comments")
        comments_count: int | None = len(raw_comments) if isinstance(raw_comments, list) else 0
    else:
        raw_cc = issue.get("comments_count")
        if isinstance(raw_cc, int) and not isinstance(raw_cc, bool):
            comments_count = raw_cc
        else:
            comments_count = None
    return {
        "state": str(issue.get("state") or ""),
        "labels": sorted(str(lb) for lb in (issue.get("labels") or [])),
        "updated_at": str(issue.get("updated_at") or ""),
        "comments_count": comments_count,
        "body_sha256": issue_body_sha256(str(issue.get("body") or "")),
        "issue_write_log_sha256": _issue_write_log_sha256(issue_ref, wl_entries),
    }


def _is_ended_label_legitimate(
    issue: Mapping[str, Any],
    folded: FoldedIssue,
    host_sessions: Mapping[str, Any] | None = None,
) -> bool:
    """Return True iff `loop:已结束` satisfies A4 Step ⑤: closed + close record + retro complete + 0 unstopped/running sessions."""
    if issue.get("state") != "closed" or folded.close is None:
        return False
    if is_retro_on(folded.plan) and not _is_retro_ended(folded):
        return False
    if all_unstopped_briefs(folded):
        return False
    if isinstance(host_sessions, Mapping):
        prefix = f"{folded.ref}:"
        for skey, sess in host_sessions.items():
            if isinstance(skey, str) and skey.startswith(prefix) and isinstance(sess, Mapping) and sess.get("state") == "running":
                return False
    return True


def build_ended_anchor(
    issue: Mapping[str, Any], issue_ref: str, wl_entries: Sequence[Mapping[str, Any]], *, verified_at: str,
) -> dict[str, Any]:
    fp = _build_issue_cache_fingerprint(issue, issue_ref, wl_entries, comments_loaded=True)
    return {**fp, "verified_at": verified_at}


def valid_watermark(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    stamp = _parse_iso_dt(entry.get("closed_verified_watermark_at"))
    return (stamp is not None and stamp.year > 1
            and entry.get("lookback_seconds") == CLOSED_WATERMARK_LOOKBACK_SECONDS
            and type(entry.get("write_log_count")) is int and entry["write_log_count"] >= 0
            and isinstance(entry.get("write_log_prefix_sha256"), str)
            and re.fullmatch("[a-f0-9]{64}", entry["write_log_prefix_sha256"]) is not None)


def _empty_state() -> dict[str, Any]:
    return {"v": 1, "repos": {}, "issues": {}, "reminded_bells": {}, "reminded_user_waits": {}}


class PatrolRuntimeStore:
    """Locked atomic JSON state for view-sync digests & reminder dedup (`<loop_home>/state/patrol-runtime.json`)."""

    def __init__(self, *, fallback_dir: Path | None = None, path: Path | None = None) -> None:
        self.degraded = False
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

    def _read(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return _empty_state()
        if (not isinstance(raw, dict) or type(raw.get("v")) is not int
                or raw["v"] != 1 or "issues" not in raw):
            raise ValueError("运行状态格式不正确")
        state = {**_empty_state(), **raw}
        for key in ("issues", "reminded_bells", "reminded_user_waits", "repos"):
            if not isinstance(state[key], dict):
                raise ValueError(f"{key} 格式不正确")
        for name in ("reminded_bells", "reminded_user_waits"):
            if not all(isinstance(value, str) for value in state[name].values()):
                raise ValueError(f"{name} 提醒格式损坏")
        for item in state["issues"].values():
            if (not isinstance(item, dict) or type(item.get("pending_view_lag_rounds", 0)) is not int
                    or type(item.get("unsettled_closed", False)) is not bool):
                raise ValueError("单据状态损坏")
        for repo, entry in state["repos"].items():
            if not valid_watermark(entry):
                raise ValueError(f"{repo} 水位损坏")
        return state

    def _warn(self, error: Exception) -> None:
        self.degraded = True
        print(f"WARNING: {self.path} 不可用，跳过运行缓存更新：{error}", file=sys.stderr)

    def load_all(self, *, strict: bool = False) -> dict[str, Any]:
        try:
            return self._read()
        except (ValueError, OSError) as exc:
            self._warn(exc)
            return _empty_state()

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
        repo_updates: Mapping[str, dict[str, Any]] | None = None,
        prune_issues: set[str] | None = None,
        prune_reminder_issue_refs: set[str] | None = None,
    ) -> None:
        if self.degraded:
            return
        try:
            with file_lock(self.lock_path):
                state = self._read()
                state["repos"].update(repo_updates or {})
                for ref, patch in (issue_updates or {}).items():
                    item = state["issues"].setdefault(canonicalize_issue_ref(ref), {})
                    for key, value in patch.items():
                        if value is None:
                            item.pop(key, None)
                        else:
                            item[key] = value
                for ref in prune_issues or ():
                    state["issues"].pop(canonicalize_issue_ref(ref), None)
                state["reminded_bells"].update(reminded_bells or {})
                state["reminded_user_waits"].update(reminded_user_waits or {})
                if prune_reminder_issue_refs:
                    for name in ("reminded_bells", "reminded_user_waits"):
                        for key in list(state[name]):
                            if key.partition(":")[2].partition(":")[0] in prune_reminder_issue_refs:
                                del state[name][key]
                atomic_write_json(self.path, state, prefix=".patrol-runtime.", suffix=".tmp")
        except (OSError, ValueError) as exc:
            self._warn(exc)
