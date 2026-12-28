"""Patrol runtime helpers: locked patrol-runtime.json store,
canonical view-sync lag/tamper evaluation, and 15m/24h reminders + global stop-patrol handoff."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
from typing import Any

from .body_hash import issue_body_sha256
from .config_schema import normalize_repo_groups
from .engine import (
    FoldedIssue,
    _is_retro_ended,
    _unresolved_reconcile_bell,
    all_running_briefs,
    all_unstopped_briefs,
    fold_issue,
    is_mainline_confirm_valid,
    issue_lifecycle,
    is_retro_on,
    loop_next,
    mainline_targets_drifted,
)
from .repo_scope import RepoScope
from .engine.state import _extract_comment_human_body, resolve_brief_repos
from .forge import ForgeError
from .pr_hydration import hydrate_issue_prs
from .schema import ValidationError, is_valid_mainline_targets, parse_comment_record
from .patrol_store import (
    PATROL_RUNTIME_FILENAME,
    PatrolRuntimeStore,
)
from .write_log import WriteLogStore, canonicalize_issue_ref, has_non_takeover_void_issue_log
from .ledger_sync import (
    _sync_labels_and_ledger,
    build_expected_ledger_view,
    canonical_ledger_view_digest,
)
from .commit_errors import CommitStageError

__all__ = [
    "ENDED_ANCHOR_TTL_SECONDS",
    "ENDED_ANCHOR_JITTER_SECONDS",
    "ended_anchor_ttl_seconds",
    "PATROL_RUNTIME_FILENAME",
    "PatrolRuntimeStore",
    "TAKEOVER_FINGERPRINT_TTL_SECONDS",
    "_build_issue_cache_fingerprint",
    "_collect_management_context_reminders",
    "_collect_time_based_reminders_and_handoff",
    "_collect_unverified_session_stale_reminders",
    "_elapsed_seconds_since",
    "_ended_anchor_matches",
    "_evaluate_view_sync_for_issue",
    "_has_host_running_session_for_issue",
    "_is_ended_label_legitimate",
    "_issue_write_log_sha256",
    "_parse_iso_dt",
    "_patrol_thresholds",
    "_takeover_fingerprint_matches",
]

_MANAGEMENT_ROLE_TOKENS = frozenset({"搭档", "调度", "巡检", "partner", "scheduler", "patrol"})
ENDED_ANCHOR_TTL_SECONDS = 7 * 24 * 3600
ENDED_ANCHOR_JITTER_SECONDS = 3 * 24 * 3600
TAKEOVER_FINGERPRINT_TTL_SECONDS = 24 * 3600
_CLOCK_SKEW_TOLERANCE_SECONDS = 60.0
_CACHE_FINGERPRINT_FIELDS: tuple[str, ...] = (
    "state",
    "labels",
    "updated_at",
    "comments_count",
    "body_sha256",
    "issue_write_log_sha256",
)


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


def _elapsed_seconds_since(iso_ts: Any, *, now_dt: datetime | None = None) -> float:
    dt = _parse_iso_dt(iso_ts)
    if dt is None:
        return float("inf")
    ref_now = now_dt if now_dt is not None else datetime.now(timezone.utc)
    return (ref_now - dt).total_seconds()


def _finite_minutes(seconds: float) -> float | None:
    return round(seconds / 60, 1) if math.isfinite(seconds) else None


def _finite_hours(seconds: float) -> float | None:
    return round(seconds / 3600, 2) if math.isfinite(seconds) else None


def _duration(value: float | None, unit: str) -> str:
    return f"{value} {unit}" if value is not None else "（耗时未知）"


def _patrol_thresholds(config: Mapping[str, Any]) -> dict[str, int | None]:
    pat = config.get("patrol") if isinstance(config.get("patrol"), Mapping) else {}

    def _int_or(key: str, default: int, *, min_val: int = 1, max_val: int | None = None) -> int:
        val = pat.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= min_val:
            if max_val is None or val <= max_val:
                return val
        return default

    return {
        "unit_context_pct": _int_or("unit_context_pct", 0, max_val=100) or None,
        "context_pct": _int_or("context_pct", 70, min_val=1, max_val=100),
        "max_turns": _int_or("max_turns", 60, min_val=1),
        "stale_minutes": _int_or("stale_minutes", 60, min_val=1),
        "bell_reminder_minutes": _int_or("bell_reminder_minutes", 15, min_val=1),
        "user_wait_reminder_hours": _int_or("user_wait_reminder_hours", 24, min_val=1),
        "interval_minutes": _int_or("interval_minutes", 15, min_val=5, max_val=120),
    }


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


def _has_host_running_session_for_issue(issue_ref: str, host_sessions: Mapping[str, Any] | None) -> bool:
    if not isinstance(host_sessions, Mapping):
        return False
    prefix = f"{issue_ref}:"
    return any(
        isinstance(skey, str)
        and skey.startswith(prefix)
        and isinstance(sess, Mapping)
        and sess.get("state") == "running"
        for skey, sess in host_sessions.items()
    )


def _is_ttl_fresh(verified_at: Any, *, ttl_seconds: int, now_dt: datetime) -> bool:
    vdt = _parse_iso_dt(verified_at)
    if vdt is None:
        return False
    age = (now_dt - vdt).total_seconds()
    return -_CLOCK_SKEW_TOLERANCE_SECONDS <= age < float(ttl_seconds)


def ended_anchor_ttl_seconds(issue_ref: str) -> int:
    """Stagger deep scans of issues verified in the same patrol run."""
    if ENDED_ANCHOR_JITTER_SECONDS <= 0:
        return ENDED_ANCHOR_TTL_SECONDS
    digest = hashlib.sha256(canonicalize_issue_ref(issue_ref).encode("utf-8")).digest()
    return ENDED_ANCHOR_TTL_SECONDS + int.from_bytes(digest[:8], "big") % ENDED_ANCHOR_JITTER_SECONDS


def _ended_anchor_matches(
    anchor: Any,
    fp: Mapping[str, Any],
    *,
    issue_ref: str,
    host_sessions: Mapping[str, Any] | None,
    now_dt: datetime,
) -> bool:
    """Return True iff `ended_anchor` matches all observable fields, is within its per-issue TTL, and has no live running session."""
    if not isinstance(anchor, Mapping):
        return False
    if fp.get("state") != "closed" or "loop:已结束" not in (fp.get("labels") or ()):
        return False
    cc = fp.get("comments_count")
    if isinstance(cc, bool) or not isinstance(cc, int):
        return False
    for key in _CACHE_FINGERPRINT_FIELDS:
        if anchor.get(key) != fp.get(key):
            return False
    if not _is_ttl_fresh(anchor.get("verified_at"), ttl_seconds=ended_anchor_ttl_seconds(issue_ref), now_dt=now_dt):
        return False
    if isinstance(host_sessions, Mapping):
        return not _has_host_running_session_for_issue(issue_ref, host_sessions)
    # Without H6 host_sessions snapshot, we cannot prove absence of orphan host sessions,
    # so retain the ledger-running-brief check recorded when the anchor was verified.
    return not bool(anchor.get("ledger_has_running_briefs", False))


def _takeover_fingerprint_matches(
    tfp: Any,
    fp: Mapping[str, Any],
    *,
    issue_ref: str,
    wl_entries: Sequence[Mapping[str, Any]],
    host_sessions: Mapping[str, Any] | None = None,
    now_dt: datetime,
) -> bool:
    """Return True iff cached `takeover_fingerprint` matches metadata/log, has no live host session, and is <24h fresh."""
    if not isinstance(tfp, Mapping):
        return False
    if "loop:已结束" in (fp.get("labels") or ()):
        return False
    if has_non_takeover_void_issue_log(issue_ref, wl_entries):
        return False
    if _has_host_running_session_for_issue(issue_ref, host_sessions):
        return False
    cc = fp.get("comments_count")
    if isinstance(cc, bool) or not isinstance(cc, int):
        return False
    for key in _CACHE_FINGERPRINT_FIELDS:
        if tfp.get(key) != fp.get(key):
            return False
    return _is_ttl_fresh(tfp.get("verified_at"), ttl_seconds=TAKEOVER_FINGERPRINT_TTL_SECONDS, now_dt=now_dt)


def _collect_unverified_session_stale_reminders(
    folded: FoldedIssue,
    *,
    folded_before_patrol_write: FoldedIssue,
    pending_stop_fn: Any,
    thresholds: Mapping[str, int],
    rt_all: Mapping[str, Any],
    now_dt: datetime,
    cooling_reminders: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Fallback when H6 `host_sessions is None`: never emit unverified `失联`, remind on stale running briefs."""
    stale_sec = int(thresholds["stale_minutes"]) * 60
    cooldown_sec = int(thresholds["bell_reminder_minutes"]) * 60
    prev_bells = rt_all.get("reminded_bells") if isinstance(rt_all.get("reminded_bells"), Mapping) else {}
    now_str = now_dt.isoformat()
    out: list[dict[str, Any]] = []
    new_reminded: dict[str, str] = {}
    for unit_id, att in all_running_briefs(folded):
        assert att.brief is not None
        pre_att = (folded_before_patrol_write.unit_attempts.get(unit_id) or {}).get(att.attempt)
        if pre_att is not None and pending_stop_fn(folded_before_patrol_write, unit_id, pre_att):
            continue
        elapsed = _elapsed_seconds_since(att.brief.get("at"), now_dt=now_dt)
        if elapsed < stale_sec:
            continue
        bkey = str(att.brief["key"])
        fq_brief = f"{folded.ref}:{bkey}"
        rkey = f"unverified-stale:{folded.ref}:{bkey}"
        if cooldown_sec > 0 and _elapsed_seconds_since(prev_bells.get(rkey), now_dt=now_dt) < cooldown_sec:
            if cooling_reminders is not None:
                cooling_reminders.append({"issue": folded.ref, "unit": unit_id, "attempt": att.attempt})
            continue
        elapsed_min = _finite_minutes(elapsed)
        out.append(
            {
                "type": "unverified_session_stale",
                "to": "搭档",
                "issue": folded.ref,
                "unit": unit_id,
                "attempt": att.attempt,
                "target": bkey,
                "fq_key": fq_brief,
                "brief_at": att.brief.get("at"),
                "elapsed_minutes": elapsed_min,
                "threshold_minutes": int(thresholds["stale_minutes"]),
                "host_snapshot_available": False,
                "message": (
                    f"无可信宿主会话快照，简报 {fq_brief} 已运行 {_duration(elapsed_min, '分钟')}"
                    f"（阈值 {thresholds['stale_minutes']} 分钟）仍无回执或停止记录，请核查会话状态"
                ),
            }
        )
        new_reminded[rkey] = now_str
    return out, new_reminded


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
    config: dict[str, Any] | None = None,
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
    host_sessions: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any], dict[str, Any], FoldedIssue]:
    """Compare expected vs actual labels/ledger view (tampering -> immediate mismatch; lag -> Round 1 refresh, Round 2 mismatch)."""
    expected_digest, actual_digest = _compute_expected_and_actual_view_digests(
        iss, folded, fallback_dir=fallback_dir
    )
    extra_mismatches: list[dict[str, Any]] = []
    rt_patch: dict[str, Any] = {}

    if "loop:已结束" in set(iss.get("labels") or []) and not _is_ended_label_legitimate(iss, folded, host_sessions):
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
                "reason": "需求未满足收尾与复盘完结条件却带有 loop:已结束 标签，判定派生标签被人工私改",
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

    # Round 1 occasional view lag: refresh BEFORE declaring mismatch or stopping running sessions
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
        sync_res = _sync_labels_and_ledger(forge, folded.ref, owner, config=config, write_log=wl_store)
    except (ForgeError, CommitStageError, ValidationError) as exc:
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


def _safe_nonneg_int(raw: Any) -> int:
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    return 0


def _collect_management_context_reminders(
    host_sessions: Mapping[str, Any] | None,
    *,
    context_pct_threshold: int,
    max_turns_threshold: int | None = None,
    rt_all: Mapping[str, Any] | None = None,
    now_dt: datetime | None = None,
    cooldown_seconds: int = 0,
    cooling_reminders: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    if not isinstance(host_sessions, Mapping):
        return [], {}
    eff_max_turns = (
        max_turns_threshold
        if isinstance(max_turns_threshold, int) and not isinstance(max_turns_threshold, bool) and max_turns_threshold >= 1
        else None
    )
    prev_bells = (
        rt_all.get("reminded_bells")
        if isinstance(rt_all, Mapping) and isinstance(rt_all.get("reminded_bells"), Mapping)
        else {}
    )
    eff_now = now_dt if now_dt is not None else datetime.now(timezone.utc)
    now_str = eff_now.isoformat()
    out: list[dict[str, Any]] = []
    new_reminded: dict[str, str] = {}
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
        raw_pct = sess.get("context_pct")
        if isinstance(raw_pct, bool) or raw_pct is None:
            pct = 0
        elif isinstance(raw_pct, (int, float)):
            pct = int(raw_pct)
        else:
            try:
                pct = int(raw_pct)
            except (TypeError, ValueError):
                pct = 0
        turns = _safe_nonneg_int(sess.get("turns"))
        pct_hit = pct >= context_pct_threshold
        turns_hit = eff_max_turns is not None and turns >= eff_max_turns
        if pct_hit or turns_hit:
            sid = str(sess.get("session_id") or sess.get("started_at") or "").strip()
            rkey = f"mgmt_context:{skey}:{sid}" if sid else f"mgmt_context:{skey}"
            reasons: list[str] = []
            if pct_hit:
                reasons.append(f"上下文已达 {pct}%（阈值 {context_pct_threshold}%）")
            if turns_hit:
                reasons.append(f"轮数已达 {turns} 轮（阈值 {eff_max_turns} 轮）")
            item: dict[str, Any] = {
                "type": "management_context_high",
                "to": "搭档",
                "session_key": skey,
                "context_pct": pct,
                "threshold": context_pct_threshold,
                "message": f"管理会话 {skey} {'且'.join(reasons)}，提醒搭档换新会话",
            }
            if sid:
                item["session_id"] = sid
            if cooldown_seconds > 0 and _elapsed_seconds_since(prev_bells.get(rkey), now_dt=eff_now) < cooldown_seconds:
                if cooling_reminders is not None:
                    cooling_reminders.append(item)
                continue
            if eff_max_turns is not None:
                item["turns"] = turns
                item["max_turns_threshold"] = eff_max_turns
            out.append(item)
            new_reminded[rkey] = now_str
    return out, new_reminded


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


def _local_key_for_ref(issue_ref: str, fq_or_local_ref: str) -> str:
    prefix = f"{issue_ref}:"
    return fq_or_local_ref[len(prefix) :] if fq_or_local_ref.startswith(prefix) else fq_or_local_ref


def _is_benign_unlanded_mainline_error(err: Any) -> bool:
    text = str(err or "").strip()
    return (not text) or ("尚未核实基线" in text and "已真实合入默认分支" in text)


def _is_healthy_mainline_wait_issue(folded: FoldedIssue) -> bool:
    """Return True iff the issue is anomaly-free and has valid hydrated mainline targets & matching evidence."""
    if folded.corrupted or folded.reconcile_patrols or _unresolved_reconcile_bell(folded) is not None:
        return False
    if folded.pending_problems():
        return False
    repos = resolve_brief_repos(folded)
    if not repos:
        fallback_repo = str(folded.issue.get("repo") or "").strip()
        repos = [fallback_repo] if fallback_repo else []
    if not repos:
        return False
    targets = folded.issue.get("mainline_targets")
    evidence = folded.issue.get("mainline_evidence")
    if not is_valid_mainline_targets(targets) or not isinstance(evidence, Mapping) or not evidence:
        return False
    ms = folded.issue.get("mainline_status")
    if isinstance(ms, Mapping):
        for err in ms.get("errors") or ():
            if not _is_benign_unlanded_mainline_error(err):
                return False
        ms_repos = ms.get("repos")
        if isinstance(ms_repos, Mapping):
            for repo in repos:
                r_st = ms_repos.get(repo)
                if isinstance(r_st, Mapping) and not _is_benign_unlanded_mainline_error(r_st.get("error")):
                    return False
    for repo in repos:
        spec = targets.get(repo)
        ev = evidence.get(repo)
        if not isinstance(spec, Mapping) or not isinstance(ev, Mapping):
            return False
        if ev.get("baseline_deleted") is True or ev.get("baseline_covers_required") is not True:
            return False
        live_default = str(ev.get("target_branch") or ev.get("default_branch") or "").strip()
        if live_default != folded.repo_track(repo).get("release_branch", live_default):
            return False
        live_tip = str(ev.get("baseline_tip") or "").strip()
        if live_default != str(spec.get("base_branch") or "").strip():
            return False
        if live_tip != str(spec.get("head") or "").strip():
            return False
    return True


def _has_active_or_indeterminate_scheduler_for_issue(
    iref: str,
    management_sessions: Mapping[str, Mapping[str, Any]],
    *,
    repo_groups: Mapping[str, Sequence[str]] | None = None,
) -> bool:
    issue = iref.casefold()
    repo = issue.partition("#")[0]
    for entry in management_sessions.values():
        if entry.get("role") != "scheduler":
            continue
        if entry.get("_scope_invalid"):
            return True
        repos = entry.get("repos", ())
        group = entry.get("group")
        if group:
            members = next((v for k, v in (repo_groups or {}).items() if k.casefold() == group.casefold()), ())
            repos = (*repos, *members)
        if (group or repos) and not any(r.casefold() == repo for r in repos):
            continue
        scope = entry.get("issue_scope", "*")
        if scope != "*":
            refs = [scope] if isinstance(scope, str) else scope
            if not any(ref.casefold() == issue for ref in refs):
                continue
        if (entry.get("_state_unknown") or entry.get("state") != "exited"
                or entry.get("background_active") is True or _safe_nonneg_int(entry.get("active_background_tasks"))):
            return True
    return False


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
    management_trusted: bool = False,
    management_sessions: Mapping[str, Mapping[str, Any]] | None = None,
    grace_by_issue: Mapping[str, int] | None = None,
    inflight_by_issue: dict[str, dict[str, Any]] | None = None,
    selection: RepoScope = RepoScope(),
    issue_filter: str | None = None,
    incomplete_repos: set[str] | None = None,
    cooling_reminders: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, str], bool | None, list[dict[str, Any]]]:
    """Compute 15m bell reminders, 24h user-wait reminders, and global `patrol_should_stop` + partner handoff."""
    next_out = loop_next(
        hydrated_issues,
        config,
        host_sessions=host_sessions,
        inflight_by_issue=inflight_by_issue,
        scope=selection,
        issue_filter=issue_filter,
        incomplete_repos=incomplete_repos,
    )
    bell_sec = int(thresholds["bell_reminder_minutes"]) * 60
    user_wait_sec = int(thresholds["user_wait_reminder_hours"]) * 3600
    prev_bells = rt_all.get("reminded_bells") if isinstance(rt_all.get("reminded_bells"), Mapping) else {}
    prev_waits = rt_all.get("reminded_user_waits") if isinstance(rt_all.get("reminded_user_waits"), Mapping) else {}

    reminders: list[dict[str, Any]] = []
    new_reminded_bells: dict[str, str] = {}
    new_reminded_waits: dict[str, str] = {}
    now_str = now_dt.isoformat()

    actions_list = list(next_out.get("actions") or [])
    has_any_running_brief = any(all_running_briefs(f) for f in folded_by_ref.values())
    quiet_mainline_wait_eligible = (
        (not has_active_findings_or_suspects)
        and (not actions_list)
        and (not has_any_running_brief)
    )
    healthy_mainline_cache: dict[str, bool] = {}

    def _is_healthy_mainline(iref: str, folded: FoldedIssue) -> bool:
        if iref not in healthy_mainline_cache:
            healthy_mainline_cache[iref] = _is_healthy_mainline_wait_issue(folded)
        return healthy_mainline_cache[iref]

    repo_groups = normalize_repo_groups(config)
    for act in actions_list:
        iref = str(act.get("issue") or "")
        folded = folded_by_ref.get(iref)
        if folded is None:
            continue
        elapsed = _elapsed_seconds_since(_action_waiting_since(folded, act), now_dt=now_dt)
        first_wait = bell_sec
        if management_trusted and not _has_active_or_indeterminate_scheduler_for_issue(
            iref, management_sessions or {}, repo_groups=repo_groups,
        ):
            first_wait = (grace_by_issue or {}).get(iref, 120)
        if elapsed < first_wait:
            continue
        rkey = f"action:{iref}:{act.get('key') or act.get('type')}"
        if _elapsed_seconds_since(prev_bells.get(rkey), now_dt=now_dt) < bell_sec:
            if cooling_reminders is not None:
                cooling_reminders.append({
                    "type": "bell_reminder", "issue": iref, "to": "调度", "action_key": act.get("key") or act.get("type"),
                })
            continue
        elapsed_min = _finite_minutes(elapsed)
        reminders.append(
            {
                "type": "bell_reminder",
                "to": "调度",
                "issue": iref,
                "action_key": str(act.get("key") or ""),
                "action_type": str(act.get("type") or ""),
                "elapsed_minutes": elapsed_min,
                "message": f"待执行动作 {act.get('key') or act.get('type')} 已等待 {_duration(elapsed_min, '分钟')}无人接，补敲调度",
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
        local_wref = _local_key_for_ref(iref, wref)
        if (issue_lifecycle(folded) == "未开工/已停" and not folded.takeover_pending
                and local_wref == (folded.run or folded.intake or {}).get("key")):
            continue
        if quiet_mainline_wait_eligible and local_wref.startswith("confirm:ask:合并主分支:"):
            conf_rec = folded.by_key.get(local_wref)
            if is_mainline_confirm_valid(folded, conf_rec) and _is_healthy_mainline(iref, folded):
                continue
        since_ts = _record_timestamp_for_ref(folded, wref)
        elapsed = _elapsed_seconds_since(since_ts, now_dt=now_dt)
        if elapsed < bell_sec:
            continue
        rkey = f"partner:{iref}:{wref}"
        if _elapsed_seconds_since(prev_bells.get(rkey), now_dt=now_dt) < bell_sec:
            if cooling_reminders is not None:
                cooling_reminders.append({"type": "bell_reminder", "issue": iref, "to": "搭档", "ref": wref})
            continue
        elapsed_min = _finite_minutes(elapsed)
        reminders.append(
            {
                "type": "bell_reminder",
                "to": "搭档",
                "issue": iref,
                "ref": wref,
                "why": str(w.get("why") or ""),
                "elapsed_minutes": elapsed_min,
                "message": f"待搭档处理项 {wref} 已等待 {_duration(elapsed_min, '分钟')}无人接，补敲搭档",
            }
        )
        new_reminded_bells[rkey] = now_str

    # Drive 15m ask bell nudges, 24h user-wait reminders, and global handoff directly from folded.active_unanswered_asks
    # so paused/anomaly branches never mask valid unanswered asks (R1-5 / Q1-3).
    user_waits_all: list[dict[str, Any]] = []
    for iref in sorted(folded_by_ref.keys()):
        folded = folded_by_ref[iref]
        paused = folded.run is not None and folded.run.get("state") == "off"
        for ask in folded.active_unanswered_asks:
            ask_key = str(ask.get("key") or "")
            if not ask_key:
                continue
            fq_key = f"{iref}:{ask_key}"
            asked_at = ask.get("at") if isinstance(ask.get("at"), str) else None
            asked_dt = _parse_iso_dt(asked_at)
            elapsed = _elapsed_seconds_since(asked_at, now_dt=now_dt)
            elapsed_hours = _finite_hours(elapsed)

            u_rkey = f"user-wait:{iref}:{fq_key}"
            if not paused and elapsed >= user_wait_sec:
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
                            "message": f"等用户答复 {fq_key} 已等待 {_duration(elapsed_hours, '小时')}（阈值 {thresholds['user_wait_reminder_hours']}h），提醒搭档转告用户",
                        }
                    )
                    new_reminded_waits[u_rkey] = now_str
            elif not paused and elapsed >= bell_sec:
                ask_is_quiet_mainline = (
                    quiet_mainline_wait_eligible
                    and ask_key.startswith("ask:合并主分支:")
                    and not mainline_targets_drifted(folded, ask)
                    and (
                        ask.get("targets") is None
                        or ask.get("targets") == folded.issue.get("mainline_targets")
                    )
                    and _is_healthy_mainline(iref, folded)
                )
                if not ask_is_quiet_mainline:
                    ask_bell_key = f"ask-bell:{iref}:{fq_key}"
                    if ask_bell_key not in prev_bells:
                        elapsed_min = _finite_minutes(elapsed)
                        reminders.append(
                            {
                                "type": "bell_reminder",
                                "to": "搭档",
                                "issue": iref,
                                "fq_key": fq_key,
                                "ref": fq_key,
                                "ask": ask_key,
                                "elapsed_minutes": elapsed_min,
                                "message": f"待您确认 {fq_key} 已落账 {_duration(elapsed_min, '分钟')}无人答复，补敲搭档提醒转告",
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

    if scope not in {"global", "repo", "group"}:
        return reminders, new_reminded_bells, new_reminded_waits, None, []

    should_stop = not (next_out.get("patrol_needed") or has_active_findings_or_suspects or incomplete_repos)
    handoff = user_waits_all if should_stop else []
    return reminders, new_reminded_bells, new_reminded_waits, should_stop, handoff
