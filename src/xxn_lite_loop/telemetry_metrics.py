"""Acyclic shared telemetry accounting (3-bucket cost & 4-segment duration breakdowns).

Shared by both `engine/status.py` and `retro_metrics.py` without circular imports.
Zero host, model, or pricing-table bindings (Decision #18).
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from .forge import HostSessionSnapshot
from .paths import is_fix_batch_unit

__all__ = [
    "COST_BUCKETS",
    "DURATION_SEGMENTS",
    "MANAGEMENT_ROLES",
    "NOT_PROVIDED",
    "TELEMETRY_FLOAT_FIELDS",
    "TELEMETRY_INT_FIELDS",
    "aggregate_cost_breakdowns",
    "aggregate_duration_breakdowns",
    "clone_session_entry",
    "compute_issue_telemetry",
    "merge_intervals_seconds",
    "parse_iso_dt_tz",
    "sanitize_management_sessions",
    "sanitize_session_telemetry",
]

NOT_PROVIDED = "未提供"

MANAGEMENT_ROLES: tuple[str, ...] = ("partner", "scheduler", "patrol")
MANAGEMENT_ROLE_SET: frozenset[str] = frozenset(MANAGEMENT_ROLES)

COST_BUCKETS: tuple[str, ...] = ("有效交付", "审稿返工", "控制面")
DURATION_SEGMENTS: tuple[str, ...] = ("有效施工", "审稿返工", "控制面调度", "外部 CI 与人工等待")

TELEMETRY_INT_FIELDS: tuple[str, ...] = (
    "turns",
    "tokens",
    "input_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
    "child_sessions_count",
)
TELEMETRY_FLOAT_FIELDS: tuple[str, ...] = ("cost_usd", "cost")
_TOKEN_COMPONENT_FIELDS: tuple[str, ...] = (
    "input_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
)
_GLOBAL_SCOPE_TOKENS: frozenset[str] = frozenset({"*", "global", "all"})
_ISSUE_REF_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+#[1-9]\d*$")


def parse_iso_dt_tz(value: Any) -> datetime | None:
    """Parse timezone-aware ISO-8601 timestamp into UTC datetime, rejecting naive/invalid values."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    try:
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _is_nonneg_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _to_nonneg_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        fval = float(value)
    except OverflowError:
        return None
    if not math.isfinite(fval) or fval < 0.0:
        return None
    return fval


def _sanitize_active_spans(raw: Any) -> list[dict[str, str]] | None:
    """Validate `active_spans`: list of `{start, end}` with tz-aware ISO strings and `end >= start`.

    Returns `None` (strip field) if malformed or containing any invalid span so corrupt partial data
    never fabricates a misleading active duration.
    """
    if not isinstance(raw, list):
        return None
    cleaned: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            return None
        raw_s = item.get("start")
        raw_e = item.get("end")
        dt_s = parse_iso_dt_tz(raw_s)
        dt_e = parse_iso_dt_tz(raw_e)
        if dt_s is None or dt_e is None or dt_e < dt_s:
            return None
        cleaned.append({"start": str(raw_s).strip(), "end": str(raw_e).strip()})
    return cleaned


def _sanitize_issue_scope(raw: Any) -> str | list[str] | None:
    """Normalize `issue_scope` to `'*'`, a single `'owner/repo#N'`, or a deduplicated list of refs."""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if text.lower() in _GLOBAL_SCOPE_TOKENS:
            return "*"
        if _ISSUE_REF_RE.match(text):
            return text
        return None
    if isinstance(raw, list):
        if not raw:
            return None
        refs: list[str] = []
        seen: set[str] = set()
        for item in raw:
            if not isinstance(item, str):
                return None
            t = item.strip()
            if not t:
                return None
            if t.lower() in _GLOBAL_SCOPE_TOKENS:
                return "*"
            if not _ISSUE_REF_RE.match(t):
                return None
            low = t.lower()
            if low not in seen:
                seen.add(low)
                refs.append(t)
        return refs or None
    return None


def clone_session_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    """Shallow-copy a session entry while safely copying nested mutable telemetry containers."""
    out = dict(entry)
    if isinstance(out.get("active_spans"), list):
        out["active_spans"] = [dict(s) if isinstance(s, Mapping) else s for s in out["active_spans"]]
    if isinstance(out.get("issue_scope"), list):
        out["issue_scope"] = list(out["issue_scope"])
    return out


def sanitize_session_telemetry(entry: Mapping[str, Any], *, require_management_role: bool = False) -> dict[str, Any] | None:
    """Sanitize optional telemetry fields on one session entry, stripping invalid fields without failing.

    When `require_management_role=True`, returns `None` if `role` is missing or not in
    `partner | scheduler | patrol`.
    """
    out = clone_session_entry(entry)

    if "role" in out:
        raw_role = out.get("role")
        if isinstance(raw_role, str) and raw_role.strip().lower() in MANAGEMENT_ROLE_SET:
            out["role"] = raw_role.strip().lower()
        else:
            out.pop("role", None)
    if require_management_role and out.get("role") not in MANAGEMENT_ROLE_SET:
        return None

    if "issue_scope" in out:
        norm_scope = _sanitize_issue_scope(out.get("issue_scope"))
        if norm_scope is None:
            out.pop("issue_scope", None)
        else:
            out["issue_scope"] = norm_scope

    for key in TELEMETRY_INT_FIELDS:
        if key in out:
            val = out.get(key)
            if not _is_nonneg_strict_int(val):
                out.pop(key, None)

    for key in TELEMETRY_FLOAT_FIELDS:
        if key in out:
            fval = _to_nonneg_finite_float(out.get(key))
            if fval is None:
                out.pop(key, None)
            else:
                out[key] = fval

    if "active_spans" in out:
        spans = _sanitize_active_spans(out.get("active_spans"))
        if spans is None:
            out.pop("active_spans", None)
        else:
            out["active_spans"] = spans

    return out


def sanitize_management_sessions(raw: Any) -> dict[str, dict[str, Any]]:
    """Parse and sanitize optional top-level `management_sessions` (mapping or list), never raising."""
    items: list[tuple[str, Any]] = []
    if isinstance(raw, Mapping):
        items = [(str(k), v) for k, v in raw.items() if isinstance(k, str) and k.strip()]
    elif isinstance(raw, list):
        for idx, v in enumerate(raw):
            if isinstance(v, Mapping):
                raw_id = v.get("id") or v.get("session_id")
                key = str(raw_id).strip() if isinstance(raw_id, str) and raw_id.strip() else f"mgmt:{idx}"
                items.append((key, v))
    else:
        return {}

    cleaned: dict[str, dict[str, Any]] = {}
    for key, val in items:
        if not isinstance(val, Mapping):
            continue
        sanitized = sanitize_session_telemetry(val, require_management_role=True)
        if sanitized is None:
            continue
        if "state" in sanitized and sanitized["state"] not in {"running", "exited"}:
            sanitized.pop("state", None)
        cleaned[key] = sanitized
    return cleaned


def _merge_intervals(intervals: Sequence[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    valid = sorted((s, e) for s, e in intervals if e >= s)
    if not valid:
        return []
    merged: list[tuple[datetime, datetime]] = []
    cur_s, cur_e = valid[0]
    for s, e in valid[1:]:
        if s <= cur_e:
            if e > cur_e:
                cur_e = e
        else:
            merged.append((cur_s, cur_e))
            cur_s, cur_e = s, e
    merged.append((cur_s, cur_e))
    return merged


def merge_intervals_seconds(intervals: Sequence[tuple[datetime, datetime]]) -> float:
    merged = _merge_intervals(intervals)
    return round(sum((e - s).total_seconds() for s, e in merged), 3)


def _subtract_intervals(
    base: Sequence[tuple[datetime, datetime]],
    cut: Sequence[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    """Return `union(base) \\ union(cut)` as sorted disjoint intervals."""
    base_m = _merge_intervals(base)
    cut_m = _merge_intervals(cut)
    if not base_m or not cut_m:
        return base_m
    result: list[tuple[datetime, datetime]] = []
    j = 0
    for bs, be in base_m:
        cur = bs
        while j < len(cut_m) and cut_m[j][1] <= cur:
            j += 1
        k = j
        while k < len(cut_m) and cut_m[k][0] < be:
            cs, ce = cut_m[k]
            if cs > cur:
                result.append((cur, min(cs, be)))
            if ce >= be:
                cur = be
                break
            if ce > cur:
                cur = ce
            k += 1
        if cur < be:
            result.append((cur, be))
    return result


def _parse_spans_from_entry(entry: Mapping[str, Any]) -> list[tuple[datetime, datetime]] | None:
    if "active_spans" not in entry:
        return None
    spans = _sanitize_active_spans(entry.get("active_spans"))
    if spans is None:
        return None
    out: list[tuple[datetime, datetime]] = []
    for sp in spans:
        dt_s = parse_iso_dt_tz(sp["start"])
        dt_e = parse_iso_dt_tz(sp["end"])
        if dt_s is not None and dt_e is not None and dt_e >= dt_s:
            out.append((dt_s, dt_e))
    return out


def _extract_session_cost_usd(entry: Mapping[str, Any]) -> float | None:
    for key in ("cost_usd", "cost"):
        fval = _to_nonneg_finite_float(entry.get(key))
        if fval is not None:
            return fval
    return None


def _extract_session_total_tokens(entry: Mapping[str, Any]) -> int | None:
    if _is_nonneg_strict_int(entry.get("tokens")):
        return int(entry["tokens"])
    if _is_nonneg_strict_int(entry.get("input_tokens")) and _is_nonneg_strict_int(entry.get("output_tokens")):
        total = int(entry["input_tokens"]) + int(entry["output_tokens"])
        for extra in ("cache_read_tokens", "cache_write_tokens", "reasoning_tokens"):
            if _is_nonneg_strict_int(entry.get(extra)):
                total += int(entry[extra])
        return total
    return None


def _scope_matches_issue(scope: Any, issue_ref: str) -> bool:
    norm = _sanitize_issue_scope(scope)
    if norm is None:
        return False
    if norm == "*":
        return True
    target_low = issue_ref.strip().lower()
    if isinstance(norm, str):
        return norm.lower() == target_low
    return any(ref.lower() == target_low for ref in norm)


def _is_rework_attempt(unit_id: str, att: Any) -> bool:
    if unit_id.startswith("裁决:") or is_fix_batch_unit(unit_id):
        return True
    if getattr(att, "attempt", 1) >= 2:
        return True
    for rev in getattr(att, "reviews", ()) or ():
        if isinstance(rev, Mapping):
            rnd = rev.get("round")
            if isinstance(rnd, int) and not isinstance(rnd, bool) and rnd >= 2:
                return True
    return False


def _has_any_telemetry_value(entry: Mapping[str, Any]) -> bool:
    if _extract_session_cost_usd(entry) is not None:
        return True
    for key in TELEMETRY_INT_FIELDS:
        if _is_nonneg_strict_int(entry.get(key)):
            return True
    return False


def _summarize_cost_bucket(
    session_count: int,
    entries: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    covered = sum(1 for e in entries if _has_any_telemetry_value(e))

    def _sum_int_field(field_name: str) -> int | str:
        vals = [int(e[field_name]) for e in entries if _is_nonneg_strict_int(e.get(field_name))]
        return sum(vals) if vals else NOT_PROVIDED

    tot_tokens_vals = [
        tok for e in entries if (tok := _extract_session_total_tokens(e)) is not None
    ]
    cost_vals = [c for e in entries if (c := _extract_session_cost_usd(e)) is not None]

    return {
        "sessions": session_count,
        "covered_sessions": covered,
        "child_sessions_count": _sum_int_field("child_sessions_count"),
        "turns": _sum_int_field("turns"),
        "input_tokens": _sum_int_field("input_tokens"),
        "cache_read_tokens": _sum_int_field("cache_read_tokens"),
        "cache_write_tokens": _sum_int_field("cache_write_tokens"),
        "output_tokens": _sum_int_field("output_tokens"),
        "reasoning_tokens": _sum_int_field("reasoning_tokens"),
        "total_tokens": sum(tot_tokens_vals) if tot_tokens_vals else NOT_PROVIDED,
        "cost_usd": round(sum(cost_vals), 6) if cost_vals else NOT_PROVIDED,
    }


def _summarize_role_cost(entries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    turns_vals = [int(e["turns"]) for e in entries if _is_nonneg_strict_int(e.get("turns"))]
    tok_vals = [tok for e in entries if (tok := _extract_session_total_tokens(e)) is not None]
    cost_vals = [c for e in entries if (c := _extract_session_cost_usd(e)) is not None]
    return {
        "sessions": len(entries),
        "turns": sum(turns_vals) if turns_vals else NOT_PROVIDED,
        "total_tokens": sum(tok_vals) if tok_vals else NOT_PROVIDED,
        "cost_usd": round(sum(cost_vals), 6) if cost_vals else NOT_PROVIDED,
    }


def _collect_matching_management_entries(
    host_snapshot: HostSessionSnapshot | None,
    issue_ref: str,
) -> list[dict[str, Any]]:
    """Collect deduplicated management sessions (from top-level `management_sessions` and role-tagged `sessions`)."""
    if host_snapshot is None or not host_snapshot.trusted:
        return []

    by_key: dict[str, dict[str, Any]] = {}
    raw_mgmt = getattr(host_snapshot, "management_sessions", None)
    for key, entry in sanitize_management_sessions(raw_mgmt).items():
        if _scope_matches_issue(entry.get("issue_scope"), issue_ref):
            by_key[key] = entry

    raw_sessions = getattr(host_snapshot, "sessions", None)
    if isinstance(raw_sessions, Mapping):
        for key, val in raw_sessions.items():
            if not isinstance(key, str) or key in by_key or not isinstance(val, Mapping):
                continue
            sanitized = sanitize_session_telemetry(val, require_management_role=True)
            if sanitized is not None and _scope_matches_issue(sanitized.get("issue_scope"), issue_ref):
                by_key[key] = sanitized

    return [by_key[k] for k in sorted(by_key)]


def _sum_optional_ints(values: Sequence[Any]) -> int | str:
    nums = [int(v) for v in values if isinstance(v, int) and not isinstance(v, bool)]
    return sum(nums) if nums else NOT_PROVIDED


def _sum_optional_floats(values: Sequence[Any], *, digits: int = 6) -> float | str:
    nums = [float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return round(sum(nums), digits) if nums else NOT_PROVIDED


def compute_issue_telemetry(
    folded: Any,
    host_snapshot: HostSessionSnapshot | None = None,
) -> dict[str, Any]:
    """Compute unified 3-bucket `cost_breakdown` and 4-segment `duration_breakdown` for one folded issue."""
    trusted_sessions: dict[str, dict[str, Any]] = {}
    if host_snapshot is not None and host_snapshot.trusted and isinstance(host_snapshot.sessions, Mapping):
        for k, v in host_snapshot.sessions.items():
            if isinstance(k, str) and isinstance(v, Mapping):
                san = sanitize_session_telemetry(v, require_management_role=False)
                if san is not None:
                    trusted_sessions[k] = san

    effective_unit_brief_count = 0
    rework_unit_brief_count = 0
    effective_entries: list[dict[str, Any]] = []
    rework_entries: list[dict[str, Any]] = []

    effective_ledger_iv: list[tuple[datetime, datetime]] = []
    rework_ledger_iv: list[tuple[datetime, datetime]] = []
    effective_active_iv: list[tuple[datetime, datetime]] = []
    rework_active_iv: list[tuple[datetime, datetime]] = []
    effective_has_spans = False
    rework_has_spans = False
    ci_wait_iv: list[tuple[datetime, datetime]] = []

    dated = [dt for rec in folded.records if (dt := parse_iso_dt_tz(rec.get("at"))) is not None]
    start_dt = (parse_iso_dt_tz(folded.intake.get("at")) if folded.intake else None) or (dated[0] if dated else None)
    close_dt = parse_iso_dt_tz(folded.close.get("at")) if folded.close else None
    end_dt = close_dt or (dated[-1] if dated else None)

    for unit_id, by_att in sorted(folded.unit_attempts.items()):
        if unit_id == "跟进":
            continue
        for att_n in sorted(by_att):
            att = by_att[att_n]
            if att.brief is None:
                continue
            bkey = str(att.brief.get("key") or f"brief:{unit_id}#{att_n}")
            fq_key = f"{folded.ref}:{bkey}"
            is_rework = _is_rework_attempt(unit_id, att)
            if is_rework:
                rework_unit_brief_count += 1
            else:
                effective_unit_brief_count += 1

            sess_entry = trusted_sessions.get(fq_key)
            if sess_entry is not None:
                if is_rework:
                    rework_entries.append(sess_entry)
                else:
                    effective_entries.append(sess_entry)
                spans = _parse_spans_from_entry(sess_entry)
                if spans is not None:
                    if is_rework:
                        rework_has_spans = True
                        rework_active_iv.extend(spans)
                    else:
                        effective_has_spans = True
                        effective_active_iv.extend(spans)

            b_dt = parse_iso_dt_tz(att.brief.get("at"))
            att_end_dt = (
                parse_iso_dt_tz(att.ruling.get("at"))
                if (unit_id.startswith("裁决:") and att.ruling)
                else (parse_iso_dt_tz(att.receipt.get("at")) if att.receipt else None)
            ) or (parse_iso_dt_tz(att.stopped.get("at")) if att.stopped else None)
            if b_dt is not None and att_end_dt is not None and att_end_dt >= b_dt:
                if is_rework:
                    rework_ledger_iv.append((b_dt, att_end_dt))
                else:
                    effective_ledger_iv.append((b_dt, att_end_dt))

            # Optional external CI wait observable from ledger receipt -> merge failure / merged_at
            rcpt_dt = parse_iso_dt_tz(att.receipt.get("at")) if att.receipt else None
            if rcpt_dt is not None:
                ua_key = f"{unit_id}#{att_n}"
                ci_end_dt: datetime | None = None
                if att.merge_failure is not None:
                    ci_end_dt = parse_iso_dt_tz(att.merge_failure.get("at"))
                if ci_end_dt is None:
                    merged_info = folded.merged_prs.get(ua_key)
                    if isinstance(merged_info, Mapping):
                        cand = parse_iso_dt_tz(merged_info.get("merged_at"))
                        if cand is not None and (close_dt is None or cand <= close_dt):
                            ci_end_dt = cand
                if ci_end_dt is None:
                    prs_map = folded.issue.get("prs") if isinstance(folded.issue.get("prs"), Mapping) else None
                    pr_info = prs_map.get(ua_key) if isinstance(prs_map, Mapping) else None
                    if isinstance(pr_info, Mapping):
                        cand = parse_iso_dt_tz(pr_info.get("merged_at"))
                        if cand is not None and (close_dt is None or cand <= close_dt):
                            ci_end_dt = cand
                if ci_end_dt is not None and ci_end_dt >= rcpt_dt:
                    ci_wait_iv.append((rcpt_dt, ci_end_dt))

    mgmt_entries = _collect_matching_management_entries(host_snapshot, folded.ref)
    mgmt_active_iv: list[tuple[datetime, datetime]] = []
    mgmt_has_spans = False
    for entry in mgmt_entries:
        spans = _parse_spans_from_entry(entry)
        if spans is not None:
            mgmt_has_spans = True
            mgmt_active_iv.extend(spans)

    # Human wait intervals from ledger ask -> confirm
    human_wait_iv: list[tuple[datetime, datetime]] = []
    unparseable_wait = False
    for ask_key, ask_rec in folded.asks.items():
        conf_rec = folded.confirms_by_ask.get(ask_key)
        if conf_rec is None:
            continue
        a_dt = parse_iso_dt_tz(ask_rec.get("at"))
        c_dt = parse_iso_dt_tz(conf_rec.get("at"))
        if a_dt is None or c_dt is None or c_dt < a_dt:
            unparseable_wait = True
            continue
        human_wait_iv.append((a_dt, c_dt))

    # Exclude human-wait overlap from CI wait so human wait and CI wait partition cleanly
    pure_ci_iv = _subtract_intervals(ci_wait_iv, human_wait_iv)
    all_external_wait_iv = _merge_intervals([*human_wait_iv, *pure_ci_iv])

    window_iv: list[tuple[datetime, datetime]] = []
    window_s: float | str = NOT_PROVIDED
    if start_dt is not None and end_dt is not None and end_dt >= start_dt:
        occupied_iv = [*effective_ledger_iv, *rework_ledger_iv, *all_external_wait_iv]
        window_iv = _subtract_intervals([(start_dt, end_dt)], occupied_iv)
        window_s = merge_intervals_seconds(window_iv)

    eff_ledger_s: float | str = (
        merge_intervals_seconds(effective_ledger_iv)
        if effective_ledger_iv
        else (0.0 if effective_unit_brief_count == 0 else NOT_PROVIDED)
    )
    eff_active_s: float | str = merge_intervals_seconds(effective_active_iv) if effective_has_spans else NOT_PROVIDED
    eff_seconds: float | str = eff_active_s if eff_active_s != NOT_PROVIDED else eff_ledger_s

    rew_ledger_s: float | str = (
        merge_intervals_seconds(rework_ledger_iv)
        if rework_ledger_iv
        else (0.0 if rework_unit_brief_count == 0 else NOT_PROVIDED)
    )
    rew_active_s: float | str = merge_intervals_seconds(rework_active_iv) if rework_has_spans else NOT_PROVIDED
    rew_seconds: float | str = rew_active_s if rew_active_s != NOT_PROVIDED else rew_ledger_s

    ctrl_active_s: float | str = merge_intervals_seconds(mgmt_active_iv) if mgmt_has_spans else NOT_PROVIDED
    if mgmt_has_spans and window_s != NOT_PROVIDED:
        silent_iv = _subtract_intervals(window_iv, mgmt_active_iv)
        ctrl_silent_s: float | str = merge_intervals_seconds(silent_iv)
    else:
        ctrl_silent_s = NOT_PROVIDED
    ctrl_seconds: float | str = ctrl_active_s if ctrl_active_s != NOT_PROVIDED else window_s

    if human_wait_iv:
        human_wait_s: float | str = merge_intervals_seconds(human_wait_iv)
    elif unparseable_wait:
        human_wait_s = NOT_PROVIDED
    else:
        human_wait_s = 0.0
    ci_wait_s: float | str = merge_intervals_seconds(pure_ci_iv) if pure_ci_iv else 0.0
    if all_external_wait_iv:
        ext_wait_s: float | str = merge_intervals_seconds(all_external_wait_iv)
    elif unparseable_wait:
        ext_wait_s = NOT_PROVIDED
    else:
        ext_wait_s = 0.0

    # Cost 3-bucket breakdown
    eff_bucket = _summarize_cost_bucket(effective_unit_brief_count, effective_entries)
    rew_bucket = _summarize_cost_bucket(rework_unit_brief_count, rework_entries)
    ctrl_bucket = _summarize_cost_bucket(len(mgmt_entries), mgmt_entries)
    ctrl_bucket["by_role"] = {
        role: _summarize_role_cost([e for e in mgmt_entries if e.get("role") == role])
        for role in MANAGEMENT_ROLES
    }

    all_entries = [*effective_entries, *rework_entries, *mgmt_entries]
    total_bucket = _summarize_cost_bucket(
        effective_unit_brief_count + rework_unit_brief_count + len(mgmt_entries),
        all_entries,
    )

    return {
        "cost_breakdown": {
            "有效交付": eff_bucket,
            "审稿返工": rew_bucket,
            "控制面": ctrl_bucket,
            "total": total_bucket,
        },
        "duration_breakdown": {
            "有效施工": {
                "seconds": eff_seconds,
                "active_seconds": eff_active_s,
                "ledger_seconds": eff_ledger_s,
            },
            "审稿返工": {
                "seconds": rew_seconds,
                "active_seconds": rew_active_s,
                "ledger_seconds": rew_ledger_s,
            },
            "控制面调度": {
                "seconds": ctrl_seconds,
                "active_seconds": ctrl_active_s,
                "silent_idle_seconds": ctrl_silent_s,
                "window_seconds": window_s,
            },
            "外部 CI 与人工等待": {
                "seconds": ext_wait_s,
                "human_wait_seconds": human_wait_s,
                "ci_wait_seconds": ci_wait_s,
            },
        },
    }


def _aggregate_cost_bucket(buckets: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {
        "sessions": sum(int(b.get("sessions", 0)) for b in buckets),
        "covered_sessions": sum(int(b.get("covered_sessions", 0)) for b in buckets),
        "child_sessions_count": _sum_optional_ints([b.get("child_sessions_count") for b in buckets]),
        "turns": _sum_optional_ints([b.get("turns") for b in buckets]),
        "input_tokens": _sum_optional_ints([b.get("input_tokens") for b in buckets]),
        "cache_read_tokens": _sum_optional_ints([b.get("cache_read_tokens") for b in buckets]),
        "cache_write_tokens": _sum_optional_ints([b.get("cache_write_tokens") for b in buckets]),
        "output_tokens": _sum_optional_ints([b.get("output_tokens") for b in buckets]),
        "reasoning_tokens": _sum_optional_ints([b.get("reasoning_tokens") for b in buckets]),
        "total_tokens": _sum_optional_ints([b.get("total_tokens") for b in buckets]),
        "cost_usd": _sum_optional_floats([b.get("cost_usd") for b in buckets], digits=6),
    }


def aggregate_cost_breakdowns(breakdowns: Sequence[Mapping[str, Any] | None]) -> dict[str, Any]:
    """Pool 3-bucket `cost_breakdown` dicts across multiple issues."""
    valid = [b for b in breakdowns if isinstance(b, Mapping)]
    eff = _aggregate_cost_bucket([b["有效交付"] for b in valid if isinstance(b.get("有效交付"), Mapping)])
    rew = _aggregate_cost_bucket([b["审稿返工"] for b in valid if isinstance(b.get("审稿返工"), Mapping)])
    ctrl_list = [b["控制面"] for b in valid if isinstance(b.get("控制面"), Mapping)]
    ctrl = _aggregate_cost_bucket(ctrl_list)
    by_role: dict[str, dict[str, Any]] = {}
    for role in MANAGEMENT_ROLES:
        r_list = [
            c["by_role"][role]
            for c in ctrl_list
            if isinstance(c.get("by_role"), Mapping) and isinstance(c["by_role"].get(role), Mapping)
        ]
        by_role[role] = {
            "sessions": sum(int(r.get("sessions", 0)) for r in r_list),
            "turns": _sum_optional_ints([r.get("turns") for r in r_list]),
            "total_tokens": _sum_optional_ints([r.get("total_tokens") for r in r_list]),
            "cost_usd": _sum_optional_floats([r.get("cost_usd") for r in r_list], digits=6),
        }
    ctrl["by_role"] = by_role
    total = _aggregate_cost_bucket([b["total"] for b in valid if isinstance(b.get("total"), Mapping)])
    return {
        "有效交付": eff,
        "审稿返工": rew,
        "控制面": ctrl,
        "total": total,
    }


def aggregate_duration_breakdowns(breakdowns: Sequence[Mapping[str, Any] | None]) -> dict[str, Any]:
    """Pool 4-segment `duration_breakdown` dicts across multiple issues."""
    valid = [b for b in breakdowns if isinstance(b, Mapping)]
    eff_list = [b["有效施工"] for b in valid if isinstance(b.get("有效施工"), Mapping)]
    rew_list = [b["审稿返工"] for b in valid if isinstance(b.get("审稿返工"), Mapping)]
    ctrl_list = [b["控制面调度"] for b in valid if isinstance(b.get("控制面调度"), Mapping)]
    ext_list = [b["外部 CI 与人工等待"] for b in valid if isinstance(b.get("外部 CI 与人工等待"), Mapping)]

    return {
        "有效施工": {
            "seconds": _sum_optional_floats([x.get("seconds") for x in eff_list], digits=3),
            "active_seconds": _sum_optional_floats([x.get("active_seconds") for x in eff_list], digits=3),
            "ledger_seconds": _sum_optional_floats([x.get("ledger_seconds") for x in eff_list], digits=3),
        },
        "审稿返工": {
            "seconds": _sum_optional_floats([x.get("seconds") for x in rew_list], digits=3),
            "active_seconds": _sum_optional_floats([x.get("active_seconds") for x in rew_list], digits=3),
            "ledger_seconds": _sum_optional_floats([x.get("ledger_seconds") for x in rew_list], digits=3),
        },
        "控制面调度": {
            "seconds": _sum_optional_floats([x.get("seconds") for x in ctrl_list], digits=3),
            "active_seconds": _sum_optional_floats([x.get("active_seconds") for x in ctrl_list], digits=3),
            "silent_idle_seconds": _sum_optional_floats([x.get("silent_idle_seconds") for x in ctrl_list], digits=3),
            "window_seconds": _sum_optional_floats([x.get("window_seconds") for x in ctrl_list], digits=3),
        },
        "外部 CI 与人工等待": {
            "seconds": _sum_optional_floats([x.get("seconds") for x in ext_list], digits=3),
            "human_wait_seconds": _sum_optional_floats([x.get("human_wait_seconds") for x in ext_list], digits=3),
            "ci_wait_seconds": _sum_optional_floats([x.get("ci_wait_seconds") for x in ext_list], digits=3),
        },
    }
