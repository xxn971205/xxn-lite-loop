"""Patrol runtime helpers: read-only H7 capability status, locked patrol-runtime.json store,
canonical view-sync lag/tamper evaluation, and 15m/24h reminders + global stop-patrol handoff."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .doctor import load_host_profile
from .engine import FoldedIssue, fold_issue, loop_next
from .engine.state import _extract_comment_human_body
from .forge import ForgeError
from .pr_hydration import hydrate_issue_prs
from .schema import ValidationError, parse_comment_record
from .write_log import WriteLogStore, canonicalize_issue_ref, file_lock, resolve_loop_storage_dir
from .write_ops import (
    CommitStageError,
    _sync_labels_and_ledger,
    build_expected_ledger_view,
    canonical_ledger_view_digest,
)

__all__ = [
    "PATROL_RUNTIME_FILENAME",
    "PatrolRuntimeStore",
    "_collect_management_context_reminders",
    "_collect_time_based_reminders_and_handoff",
    "_elapsed_seconds_since",
    "_evaluate_view_sync_for_issue",
    "_parse_iso_dt",
    "_patrol_thresholds",
    "read_host_h7_status",
]

PATROL_RUNTIME_FILENAME = "patrol-runtime.json"
_MANAGEMENT_ROLE_TOKENS = frozenset({"搭档", "调度", "巡检", "partner", "scheduler", "patrol"})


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
    return dt.astimezone(timezone.utc)


def _elapsed_seconds_since(iso_ts: Any, *, now_dt: datetime | None = None) -> float:
    dt = _parse_iso_dt(iso_ts)
    if dt is None:
        return float("inf")
    ref_now = now_dt if now_dt is not None else datetime.now(timezone.utc)
    return (ref_now - dt).total_seconds()


def _patrol_thresholds(config: Mapping[str, Any]) -> dict[str, int]:
    pat = config.get("patrol") if isinstance(config.get("patrol"), Mapping) else {}

    def _int_or(key: str, default: int, *, min_val: int = 1) -> int:
        val = pat.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= min_val:
            return val
        return default

    return {
        "context_pct": _int_or("context_pct", 70, min_val=1),
        "max_turns": _int_or("max_turns", 60, min_val=1),
        "stale_minutes": _int_or("stale_minutes", 60, min_val=1),
        "bell_reminder_minutes": _int_or("bell_reminder_minutes", 15, min_val=1),
        "user_wait_reminder_hours": _int_or("user_wait_reminder_hours", 24, min_val=1),
    }


def read_host_h7_status(loop_home: str | Path | None = None) -> dict[str, Any]:
    """Read-only H7 capability probe from `<loop_home>/host.yaml` (NEVER runs `run_doctor()` or writes disk)."""
    try:
        profile = load_host_profile(loop_home=loop_home)
    except ValidationError as exc:
        return {
            "host_profile_present": True,
            "host_profile_error": str(exc),
            "h7_supported": None,
            "h7_source": "invalid",
            "degradation_c_active": False,
            "subagent_check_mode": "unverified",
        }
    if not isinstance(profile, Mapping):
        return {
            "host_profile_present": False,
            "h7_supported": None,
            "h7_source": "unknown",
            "degradation_c_active": False,
            "subagent_check_mode": "unverified",
        }
    caps = profile.get("capabilities") if isinstance(profile.get("capabilities"), Mapping) else {}
    h7 = caps.get("H7") if isinstance(caps.get("H7"), Mapping) else {}
    sup = h7.get("supported")
    if sup is True:
        mode = "full_h7_history"
    elif sup is False:
        mode = "degraded_c_no_h7"
    else:
        sup = None
        mode = "unverified"
    return {
        "host_profile_present": True,
        "h7_supported": sup,
        "h7_source": str(h7.get("source") or "unknown"),
        "degradation_c_active": sup is False,
        "subagent_check_mode": mode,
    }


class PatrolRuntimeStore:
    """Locked atomic JSON state for view-sync digests & reminder dedup (`<loop_home>/state/patrol-runtime.json`)."""

    def __init__(self, *, fallback_dir: Path | None = None, path: Path | None = None) -> None:
        self._fallback_dir = Path(fallback_dir) if fallback_dir is not None else None
        self._explicit_path = Path(path) if path is not None else None

    @property
    def path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        base = resolve_loop_storage_dir(fallback_dir=self._fallback_dir)
        return base / "state" / PATROL_RUNTIME_FILENAME

    @property
    def lock_path(self) -> Path:
        p = self.path
        return p.parent / f".{p.name}.lock"

    def load_all(self) -> dict[str, Any]:
        p = self.path
        if not p.is_file():
            return {"v": 1, "issues": {}, "reminded_bells": {}, "reminded_user_waits": {}}
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"v": 1, "issues": {}, "reminded_bells": {}, "reminded_user_waits": {}}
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
                    cur.update(dict(patch))
                    state["issues"][canon] = cur
            if reminded_bells:
                state["reminded_bells"].update(dict(reminded_bells))
            if reminded_user_waits:
                state["reminded_user_waits"].update(dict(reminded_user_waits))
            fd, tmp_name = tempfile.mkstemp(prefix=".patrol-runtime.", suffix=".tmp", dir=str(p.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(state, fh, ensure_ascii=False, indent=2, sort_keys=True)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_name, p)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise


def _compute_expected_and_actual_view_digests(
    issue: Mapping[str, Any],
    folded: FoldedIssue,
    *,
    fallback_dir: Path | None,
) -> tuple[str, str]:
    """Return `(expected_digest, actual_digest)` using the shared `write_ops.build_expected_ledger_view`."""
    _, _, _, expected_digest, _ = build_expected_ledger_view(dict(issue), folded, fallback_dir=fallback_dir)

    actual_labels = list(issue.get("labels") or [])
    actual_meta: dict[str, Any] | None = None
    actual_body = ""
    ledger_cid = getattr(folded, "ledger_comment_id", None)
    if ledger_cid is not None:
        for c in issue.get("comments") or []:
            if isinstance(c, Mapping) and c.get("id") == ledger_cid:
                parsed = parse_comment_record(dict(c))
                if isinstance(parsed, dict) and parsed.get("kind") == "ledger":
                    actual_meta = parsed
                    actual_body = _extract_comment_human_body(str(c.get("body") or ""))
                break
    actual_digest = canonical_ledger_view_digest(actual_labels, actual_meta, actual_body)
    return expected_digest, actual_digest


def _evaluate_view_sync_for_issue(
    *,
    forge: Any,
    owner: str,
    wl_store: WriteLogStore,
    iss: dict[str, Any],
    folded: FoldedIssue,
    exclude_cids: set[int] | None,
    dup_cids: set[int] | None,
    has_existing_anomaly: bool,
    rt_issue: Mapping[str, Any],
    dry_run: bool,
    fallback_dir: Path | None,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any], dict[str, Any], FoldedIssue]:
    """Compare expected vs actual labels/ledger view (tampering -> immediate mismatch; lag -> Round 1 refresh, Round 2 mismatch)."""
    expected_digest, actual_digest = _compute_expected_and_actual_view_digests(
        iss, folded, fallback_dir=fallback_dir
    )
    extra_mismatches: list[dict[str, Any]] = []
    rt_patch: dict[str, Any] = {}

    if "loop:已结束" in set(iss.get("labels") or []) and (iss.get("state") != "closed" or folded.close is None):
        if has_existing_anomaly:
            return (
                {"issue": folded.ref, "status": "skipped_due_to_anomaly", "view_sync_skipped_due_to_anomaly": True},
                extra_mismatches,
                rt_patch,
                iss,
                folded,
            )
        extra_mismatches.append(
            {
                "category": "view_tamper",
                "target": "view",
                "reason": "需求未完成收尾却带有 loop:已结束 标签，判定派生标签被人工私改",
            }
        )
        return (
            {"issue": folded.ref, "status": "tampered", "expected": expected_digest, "actual": actual_digest},
            extra_mismatches,
            rt_patch,
            iss,
            folded,
        )

    if actual_digest == expected_digest:
        rt_patch = {
            "last_synced_view_digest": actual_digest,
            "pending_view_lag_rounds": 0,
            "pending_view_lag_expected_digest": "",
        }
        return {"issue": folded.ref, "status": "in_sync", "digest": actual_digest}, extra_mismatches, rt_patch, iss, folded

    if has_existing_anomaly:
        return (
            {"issue": folded.ref, "status": "skipped_due_to_anomaly", "view_sync_skipped_due_to_anomaly": True},
            extra_mismatches,
            rt_patch,
            iss,
            folded,
        )

    last_synced = str(rt_issue.get("last_synced_view_digest") or "")
    if last_synced and expected_digest == last_synced and actual_digest != last_synced:
        extra_mismatches.append(
            {
                "category": "view_tamper",
                "target": "view",
                "reason": "派生标签或台账评论被人工私改（状态机视图未变但远端视图偏离上次同步摘要）",
            }
        )
        return (
            {"issue": folded.ref, "status": "tampered", "expected": expected_digest, "actual": actual_digest},
            extra_mismatches,
            rt_patch,
            iss,
            folded,
        )

    prev_lag = int(rt_issue.get("pending_view_lag_rounds") or 0)
    if prev_lag >= 1:
        extra_mismatches.append(
            {
                "category": "view_sync_mismatch",
                "target": "view",
                "reason": "派生标签或台账连续两轮巡检仍与状态机视图不符，升级为对账不符",
            }
        )
        return (
            {"issue": folded.ref, "status": "mismatch_round2", "expected": expected_digest, "actual": actual_digest},
            extra_mismatches,
            rt_patch,
            iss,
            folded,
        )

    # Round 1 occasional view lag: refresh BEFORE declaring mismatch or stopping running sessions (DaBiaoshi Condition 2)
    if dry_run:
        return (
            {"issue": folded.ref, "status": "would_refresh_round1", "expected": expected_digest, "actual": actual_digest},
            extra_mismatches,
            rt_patch,
            iss,
            folded,
        )

    refresh_error = ""
    try:
        sync_res = _sync_labels_and_ledger(forge, folded.ref, owner, write_log=wl_store)
    except (ForgeError, CommitStageError) as exc:
        sync_res = {"synced": False}
        refresh_error = str(exc)

    if sync_res.get("view_sync_skipped_due_to_anomaly"):
        return (
            {"issue": folded.ref, "status": "skipped_due_to_anomaly", "view_sync_skipped_due_to_anomaly": True},
            extra_mismatches,
            rt_patch,
            iss,
            folded,
        )

    refreshed_iss = hydrate_issue_prs(
        forge, forge.get_issue(folded.ref), owner, write_log=wl_store, verified_dup_cids=dup_cids
    )
    refreshed_folded = fold_issue(refreshed_iss, owner, exclude_comment_ids=exclude_cids or None)
    exp_after, actual_after = _compute_expected_and_actual_view_digests(
        refreshed_iss, refreshed_folded, fallback_dir=fallback_dir
    )
    if actual_after == exp_after:
        rt_patch = {
            "last_synced_view_digest": actual_after,
            "pending_view_lag_rounds": 0,
            "pending_view_lag_expected_digest": "",
        }
        return (
            {"issue": folded.ref, "status": "refreshed_round1", "digest": actual_after},
            extra_mismatches,
            rt_patch,
            refreshed_iss,
            refreshed_folded,
        )

    rt_patch = {
        "pending_view_lag_rounds": 1,
        "pending_view_lag_expected_digest": expected_digest,
    }
    entry: dict[str, Any] = {
        "issue": folded.ref,
        "status": "lag_pending_round2",
        "expected": expected_digest,
        "actual": actual_after,
    }
    if refresh_error:
        entry["refresh_error"] = refresh_error
    return entry, extra_mismatches, rt_patch, refreshed_iss, refreshed_folded


def _collect_management_context_reminders(
    host_sessions: Mapping[str, Any] | None,
    *,
    context_pct_threshold: int,
) -> list[dict[str, Any]]:
    if not isinstance(host_sessions, Mapping):
        return []
    out: list[dict[str, Any]] = []
    for skey, sess in sorted(host_sessions.items()):
        if not isinstance(skey, str) or not isinstance(sess, Mapping) or sess.get("state") != "running":
            continue
        role_hint = str(sess.get("role") or "").strip().lower()
        key_low = skey.lower()
        is_mgmt = role_hint in _MANAGEMENT_ROLE_TOKENS or any(
            key_low == tok or key_low.startswith(f"{tok}:") or key_low.startswith(f"role:{tok}")
            for tok in _MANAGEMENT_ROLE_TOKENS
        )
        if not is_mgmt:
            continue
        pct = int(sess.get("context_pct") or 0)
        if pct >= context_pct_threshold:
            out.append(
                {
                    "type": "management_context_high",
                    "to": "搭档",
                    "session_key": skey,
                    "context_pct": pct,
                    "threshold": context_pct_threshold,
                    "message": f"管理会话 {skey} 上下文已达 {pct}%（阈值 {context_pct_threshold}%），提醒搭档换新会话",
                }
            )
    return out


def _record_timestamp_for_ref(folded: FoldedIssue, fq_or_local_ref: str) -> str | None:
    local = (
        fq_or_local_ref.split(":", 1)[1]
        if (":" in fq_or_local_ref and fq_or_local_ref.startswith(f"{folded.ref}:"))
        else fq_or_local_ref
    )
    rec = folded.by_key.get(local)
    return rec["at"] if isinstance(rec, Mapping) and isinstance(rec.get("at"), str) else None


def _action_waiting_since(folded: FoldedIssue, act: Mapping[str, Any]) -> str | None:
    times: list[tuple[datetime, str]] = []
    for rk in act.get("refs") or []:
        ts = _record_timestamp_for_ref(folded, str(rk))
        dt = _parse_iso_dt(ts)
        if dt is not None and ts is not None:
            times.append((dt, ts))
    if times:
        times.sort(key=lambda pair: pair[0])
        return times[-1][1]
    if folded.records:
        last_at = folded.records[-1].get("at")
        if isinstance(last_at, str):
            return last_at
    return None


def _collect_time_based_reminders_and_handoff(
    *,
    hydrated_issues: list[dict[str, Any]],
    folded_by_ref: Mapping[str, FoldedIssue],
    config: dict[str, Any],
    host_sessions: dict[str, Any] | None,
    thresholds: Mapping[str, int],
    rt_all: Mapping[str, Any],
    now_dt: datetime,
    scope: str,
    has_active_findings_or_suspects: bool,
) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, str], bool | None, list[dict[str, Any]]]:
    """Compute 15m bell reminders, 24h user-wait reminders, and global `patrol_should_stop` + partner handoff."""
    next_out = loop_next(hydrated_issues, config, host_sessions=host_sessions)
    bell_sec = int(thresholds["bell_reminder_minutes"]) * 60
    user_wait_sec = int(thresholds["user_wait_reminder_hours"]) * 3600
    prev_bells = rt_all.get("reminded_bells") if isinstance(rt_all.get("reminded_bells"), Mapping) else {}
    prev_waits = rt_all.get("reminded_user_waits") if isinstance(rt_all.get("reminded_user_waits"), Mapping) else {}

    reminders: list[dict[str, Any]] = []
    new_reminded_bells: dict[str, str] = {}
    new_reminded_waits: dict[str, str] = {}
    now_str = now_dt.isoformat()

    for act in next_out.get("actions") or []:
        iref = str(act.get("issue") or "")
        folded = folded_by_ref.get(iref)
        if folded is None:
            continue
        elapsed = _elapsed_seconds_since(_action_waiting_since(folded, act), now_dt=now_dt)
        if elapsed < bell_sec:
            continue
        rkey = f"action:{iref}:{act.get('key') or act.get('type')}"
        if _elapsed_seconds_since(prev_bells.get(rkey), now_dt=now_dt) < bell_sec:
            continue
        reminders.append(
            {
                "type": "bell_reminder",
                "to": "调度",
                "issue": iref,
                "action_key": str(act.get("key") or ""),
                "action_type": str(act.get("type") or ""),
                "elapsed_minutes": round(elapsed / 60.0, 1),
                "message": f"待执行动作 {act.get('key') or act.get('type')} 已等待 {round(elapsed / 60.0, 1)} 分钟无人接，补敲调度",
            }
        )
        new_reminded_bells[rkey] = now_str

    for w in next_out.get("waiting") or []:
        iref = str(w.get("issue") or "")
        folded = folded_by_ref.get(iref)
        if folded is None:
            continue
        if str(w.get("on") or "") != "搭档":
            continue
        wref = str(w.get("ref") or "")
        since_ts = _record_timestamp_for_ref(folded, wref)
        elapsed = _elapsed_seconds_since(since_ts, now_dt=now_dt)
        if elapsed < bell_sec:
            continue
        rkey = f"partner:{iref}:{wref}"
        if _elapsed_seconds_since(prev_bells.get(rkey), now_dt=now_dt) < bell_sec:
            continue
        reminders.append(
            {
                "type": "bell_reminder",
                "to": "搭档",
                "issue": iref,
                "ref": wref,
                "why": str(w.get("why") or ""),
                "elapsed_minutes": round(elapsed / 60.0, 1),
                "message": f"待搭档处理项 {wref} 已等待 {round(elapsed / 60.0, 1)} 分钟无人接，补敲搭档",
            }
        )
        new_reminded_bells[rkey] = now_str

    # Drive 15m ask bell nudges, 24h user-wait reminders, and global handoff directly from folded.active_unanswered_asks
    # so paused/anomaly branches never mask valid unanswered asks (R1-5 / Q1-3).
    user_waits_all: list[dict[str, Any]] = []
    for iref in sorted(folded_by_ref.keys()):
        folded = folded_by_ref[iref]
        for ask in folded.active_unanswered_asks:
            ask_key = str(ask.get("key") or "")
            if not ask_key:
                continue
            fq_key = f"{iref}:{ask_key}"
            asked_at = ask.get("at") if isinstance(ask.get("at"), str) else None
            asked_dt = _parse_iso_dt(asked_at)
            elapsed = _elapsed_seconds_since(asked_at, now_dt=now_dt)
            elapsed_hours = round(elapsed / 3600.0, 2) if elapsed != float("inf") else None

            u_rkey = f"user-wait:{iref}:{fq_key}"
            if elapsed >= user_wait_sec:
                if _elapsed_seconds_since(prev_waits.get(u_rkey), now_dt=now_dt) >= user_wait_sec:
                    reminders.append(
                        {
                            "type": "user_wait_24h_reminder",
                            "to": "搭档",
                            "issue": iref,
                            "fq_key": fq_key,
                            "ref": fq_key,
                            "ask": ask_key,
                            "elapsed_hours": elapsed_hours,
                            "message": f"等用户答复 {fq_key} 已满 {elapsed_hours} 小时（阈值 {thresholds['user_wait_reminder_hours']}h），提醒搭档转告用户",
                        }
                    )
                    new_reminded_waits[u_rkey] = now_str
            elif elapsed >= bell_sec:
                ask_bell_key = f"ask-bell:{iref}:{fq_key}"
                if ask_bell_key not in prev_bells:
                    reminders.append(
                        {
                            "type": "bell_reminder",
                            "to": "搭档",
                            "issue": iref,
                            "fq_key": fq_key,
                            "ref": fq_key,
                            "ask": ask_key,
                            "elapsed_minutes": round(elapsed / 60.0, 1),
                            "message": f"待您确认 {fq_key} 已落账 {round(elapsed / 60.0, 1)} 分钟无人答复，补敲搭档提醒转告",
                        }
                    )
                    new_reminded_bells[ask_bell_key] = now_str

            eff_last_reminded = new_reminded_waits.get(u_rkey) or prev_waits.get(u_rkey)
            anchor_dt = _parse_iso_dt(eff_last_reminded) or asked_dt or now_dt
            next_remind_at = (anchor_dt + timedelta(seconds=user_wait_sec)).isoformat()
            user_waits_all.append(
                {
                    "issue": iref,
                    "fq_key": fq_key,
                    "ref": fq_key,
                    "ask": ask_key,
                    "at": asked_at,
                    "asked_at": asked_at,
                    "next_remind_at": next_remind_at,
                    "elapsed_hours": elapsed_hours,
                    "reminder_interval_hours": int(thresholds["user_wait_reminder_hours"]),
                }
            )

    if scope != "global":
        return reminders, new_reminded_bells, new_reminded_waits, None, []

    should_stop = (not bool(next_out.get("patrol_needed"))) and (not has_active_findings_or_suspects)
    handoff = user_waits_all if should_stop else []
    return reminders, new_reminded_bells, new_reminded_waits, should_stop, handoff
