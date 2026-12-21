"""Acyclic shared telemetry accounting (3-bucket cost & 4-segment duration breakdowns).
H6 input_tokens includes cache_read_tokens and cache_write_tokens. output_tokens includes
reasoning_tokens. Producers using separate counts must supply nonnegative integer tokens.


Shared by both `engine/status.py` and `retro_metrics.py` without circular imports.
Zero host, model, or pricing-table bindings (Decision #18).
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from .forge import HostSessionSnapshot
from .paths import is_fix_batch_unit

__all__ = [
    "extract_session_total_tokens",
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
    "session_repos",
]

NOT_PROVIDED = "未提供"

MANAGEMENT_ROLES: tuple[str, ...] = ("partner", "scheduler", "patrol")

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
_REPO_PATTERN = r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+"
_ISSUE_REF_RE = re.compile(_REPO_PATTERN + r"#[1-9]\d*$")
_VALID_MGMT_STATES: frozenset[str] = frozenset({"running", "exited"})
_CI_MERGE_FAILURE_REASONS: frozenset[str] = frozenset({"CI 不过", "缺必需的 CI 结果", "CI 运行中"})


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
                return "*" if len(raw) == 1 else None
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
    for key in ("active_spans", "round_usage", "usage_windows"):
        if isinstance(out.get(key), list):
            out[key] = [dict(s) if isinstance(s, Mapping) else s for s in out[key]]
    for key in ("issue_scope", "repos"):
        if isinstance(out.get(key), list):
            out[key] = list(out[key])
    return out


_ROLE_NAMES = dict(zip(("搭档", "调度", "巡检"), MANAGEMENT_ROLES))
_ROLE_NAMES.update({role: role for role in MANAGEMENT_ROLES})


def _normalize_repos(raw: Any) -> list[str] | None:
    values = [raw] if isinstance(raw, str) else raw
    if not isinstance(values, list) or not values:
        return None
    if any(not isinstance(r, str) or not re.fullmatch(_REPO_PATTERN, r.strip()) for r in values):
        return None
    return list(dict.fromkeys(r.strip() for r in values))


def sanitize_session_telemetry(
    entry: Mapping[str, Any], *, session_key: str | None = None, require_management_role: bool = False,
) -> dict[str, Any] | None:
    """Normalize optional fields while preserving evidence of invalid scope or state."""
    out = clone_session_entry(entry)
    role = _ROLE_NAMES.get(str(out.pop("role", "")).strip().lower())
    key = (session_key or "").lower()
    if not role and ":" in key:
        role = _ROLE_NAMES.get(key.removeprefix("role:").partition(":")[0])
    if role:
        out["role"] = role
        state = out.get("state")
        if "state" in out and (not isinstance(state, str) or state not in _VALID_MGMT_STATES):
            out.pop("state")
            out["_state_unknown"] = True
    elif require_management_role:
        return None

    raw_scope = out.pop("issue_scope", None)
    if raw_scope is not None:
        scope = _sanitize_issue_scope(raw_scope)
        if scope is None:
            out["_scope_invalid"] = True
        else:
            out["issue_scope"] = scope

    for field, aliases in (("group", ("group", "group_scope")), ("repos", ("repos", "repo", "repo_scope"))):
        values = [out.pop(alias) for alias in aliases if alias in out]
        for value in values:
            if value is None:
                continue
            if field == "group":
                norm = value.strip() if isinstance(value, str) else None
            else:
                norm = _normalize_repos(value)
            if not norm or (field in out and out[field] != norm):
                out["_scope_invalid"] = True
            else:
                out[field] = norm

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
        sanitized = sanitize_session_telemetry(val, session_key=key, require_management_role=True)
        if sanitized is None:
            continue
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


def extract_session_total_tokens(entry: Mapping[str, Any]) -> int | None:
    if _is_nonneg_strict_int(entry.get("tokens")):
        return int(entry["tokens"])
    if _is_nonneg_strict_int(entry.get("input_tokens")) and _is_nonneg_strict_int(entry.get("output_tokens")):
        return int(entry["input_tokens"]) + int(entry["output_tokens"])
    return None


def _scope_matches_any_issue(scope: Any, target_issues_low: set[str]) -> bool:
    norm = _sanitize_issue_scope(scope)
    if norm is None or not target_issues_low:
        return False
    if norm == "*":
        return True
    if isinstance(norm, str):
        return norm.lower() in target_issues_low
    return any(ref.lower() in target_issues_low for ref in norm)


def _scope_contained_in_issues(scope: Any, target_issues_low: set[str]) -> bool:
    """Return True iff the session's scope is strictly a subset of `target_issues_low` (exact attribution)."""
    norm = _sanitize_issue_scope(scope)
    if norm is None or norm == "*" or not target_issues_low:
        return False
    if isinstance(norm, str):
        return norm.lower() in target_issues_low
    refs_low = {ref.lower() for ref in norm}
    return bool(refs_low) and refs_low.issubset(target_issues_low)


def _classify_attempt(unit_id: str, att: Any) -> str:
    """Classify an attempt as `'rework'`, `'mixed_r2'`, or `'effective'`."""
    if unit_id.startswith("裁决:") or is_fix_batch_unit(unit_id):
        return "rework"
    if getattr(att, "attempt", 1) >= 2:
        return "rework"
    for rev in getattr(att, "reviews", ()) or ():
        if isinstance(rev, Mapping):
            rnd = rev.get("round")
            if isinstance(rnd, int) and not isinstance(rnd, bool) and rnd >= 2:
                return "mixed_r2"
    return "effective"


def _resolve_r1_split_dt(
    att: Any,
    b_dt: datetime | None,
    att_end_dt: datetime | None,
    usage_windows: Any = None,
) -> datetime | None:
    """Return a provable R1 review boundary timestamp for splitting a single mixed attempt, or None."""
    r1_dts: list[datetime] = []
    r2_dts: list[datetime] = []
    for rev in getattr(att, "reviews", ()) or ():
        if not isinstance(rev, Mapping):
            continue
        rnd = rev.get("round")
        if not (isinstance(rnd, int) and not isinstance(rnd, bool)):
            continue
        dt = parse_iso_dt_tz(rev.get("at"))
        if dt is None:
            continue
        if rnd == 1:
            r1_dts.append(dt)
        elif rnd >= 2:
            r2_dts.append(dt)
    if not r1_dts:
        return None
    split_dt = max(r1_dts)
    if b_dt is not None and split_dt < b_dt:
        return None
    rcpt_dt = parse_iso_dt_tz(att.receipt.get("at")) if getattr(att, "receipt", None) else None
    later_bounds = [*r2_dts]
    if rcpt_dt is not None:
        later_bounds.append(rcpt_dt)
    if att_end_dt is not None:
        later_bounds.append(att_end_dt)
    split_dt = _align_ledger_split(split_dt, usage_windows)
    if split_dt is None or not later_bounds or any(split_dt >= bound for bound in later_bounds):
        return None
    return split_dt


def _round_boundary(rows: Any, *, windows: bool = False) -> datetime | None:
    if not isinstance(rows, list):
        return None
    ends, starts = [], []
    for row in rows:
        if not isinstance(row, Mapping) or not _is_nonneg_strict_int(row.get("round")) or not row["round"]:
            return None
        if windows:
            start, end = parse_iso_dt_tz(row.get("start")), parse_iso_dt_tz(row.get("end"))
            if start is None or end is None or end < start:
                return None
        first = row["round"] == 1
        field = "end" if first else "start"
        if field in row:
            stamp = parse_iso_dt_tz(row[field])
            if stamp is None:
                return None
            (ends if first else starts).append(stamp)
    if not ends or (windows and not starts):
        return None
    return max(ends) if not starts or max(ends) <= min(starts) else None


def _tagged_windows(rows: Any) -> bool:
    return isinstance(rows, list) and any(isinstance(row, Mapping) and "round" in row for row in rows)


def _snapshot_r1_split(entry: Mapping[str, Any]) -> datetime | None:
    return (
        parse_iso_dt_tz(entry.get("r1_split_at"))
        or _round_boundary(entry.get("round_usage"))
        or _round_boundary(entry.get("usage_windows"), windows=True)
    )


def _align_ledger_split(split: datetime | None, rows: Any) -> datetime | None:
    if split is None or not isinstance(rows, list) or not rows:
        return split
    if _tagged_windows(rows):
        return None
    intervals = []
    for row in rows:
        if not isinstance(row, Mapping):
            return None
        start, end = parse_iso_dt_tz(row.get("start")), parse_iso_dt_tz(row.get("end"))
        if start is None or end is None or end < start:
            return None
        intervals.append((start, end))
    if split.microsecond or not any(0 <= (end - split).total_seconds() < 1 for _, end in intervals):
        return split

    intervals.sort()
    last_end = intervals[0][1]
    candidates = set()
    gap_at_split = False
    for start, end in intervals[1:]:
        if last_end < split <= start and end > split:
            gap_at_split = True
        if last_end <= start and last_end < end and 0 <= (last_end - split).total_seconds() < 1:
            candidates.add(last_end)
            if (start - split).total_seconds() >= 1:
                gap_at_split = False
        last_end = max(last_end, end)
    if gap_at_split:
        candidates.add(split)
    return candidates.pop() if len(candidates) == 1 else None


def _split_mixed_usage(
    entry: Mapping[str, Any], split_dt: datetime | None,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    rows = entry.get("round_usage")
    by_round = isinstance(rows, list) and any(
        isinstance(row, Mapping) and any(k in row for k in (*TELEMETRY_INT_FIELDS, *TELEMETRY_FLOAT_FIELDS))
        for row in rows
    )
    if not by_round:
        rows = entry.get("usage_windows")
        if _tagged_windows(rows):
            if _round_boundary(rows, windows=True) is None:
                return None
            by_round = True
    if not isinstance(rows, list):
        return None

    before, after = [], []
    for row in rows:
        if not isinstance(row, Mapping):
            return None
        if by_round:
            rnd = row.get("round")
            if not _is_nonneg_strict_int(rnd) or rnd < 1:
                return None
            first = rnd == 1
        else:
            start = parse_iso_dt_tz(row.get("start"))
            end = parse_iso_dt_tz(row.get("end"))
            if split_dt is None or start is None or end is None or end < start or start < split_dt < end:
                return None
            first = end <= split_dt
        (before if first else after).append(row)
    if not before or not after:
        return None

    ordered = before + after
    cut = len(before)
    left, right = {}, {}
    for field in TELEMETRY_INT_FIELDS:
        if field == "tokens":
            total = extract_session_total_tokens(entry)
            values = [extract_session_total_tokens(row) for row in ordered]
        else:
            total = entry.get(field)
            values = [row.get(field) for row in ordered]
        if field == "child_sessions_count" and any(v is None for v in values):
            continue
        if total is None or all(v is None for v in values):
            continue
        if not all(_is_nonneg_strict_int(v) for v in values) or sum(values) != total:
            return None
        left[field] = sum(values[:cut])
        right[field] = total - left[field]

    total_cost = _extract_session_cost_usd(entry)
    if total_cost is not None:
        costs = [_extract_session_cost_usd(row) for row in ordered]
        if any(c is None for c in costs):
            return None
        a, b = sum(costs[:cut]), sum(costs[cut:])
        if abs(a + b - total_cost) > 1e-5 + math.ulp(total_cost):
            return None
        smaller = min(a, b, total_cost)
        larger = total_cost - smaller
        left["cost_usd"], right["cost_usd"] = (smaller, larger) if a <= b else (larger, smaller)
    return left, right


def _split_intervals_at(
    intervals: Sequence[tuple[datetime, datetime]],
    split_dt: datetime,
) -> tuple[list[tuple[datetime, datetime]], list[tuple[datetime, datetime]]]:
    before: list[tuple[datetime, datetime]] = []
    after: list[tuple[datetime, datetime]] = []
    for s, e in intervals:
        if e < s:
            continue
        if s < split_dt:
            before.append((s, min(e, split_dt)))
        if e > split_dt:
            after.append((max(s, split_dt), e))
    return before, after


def _has_cost_or_token_telemetry(entry: Mapping[str, Any]) -> bool:
    return _extract_session_cost_usd(entry) is not None or extract_session_total_tokens(entry) is not None


def _summarize_cost_bucket(
    session_count: int,
    entries: Sequence[Mapping[str, Any]],
    *,
    force_unavailable: bool = False,
) -> dict[str, Any]:
    covered = sum(1 for e in entries if _has_cost_or_token_telemetry(e))

    def _sum_complete_int_field(field_name: str) -> int | str:
        if force_unavailable or session_count <= 0:
            return NOT_PROVIDED
        vals = [int(e[field_name]) for e in entries if _is_nonneg_strict_int(e.get(field_name))]
        return sum(vals) if len(vals) == session_count else NOT_PROVIDED

    if force_unavailable or session_count <= 0:
        total_tokens: int | str = NOT_PROVIDED
        cost_usd: float | str = NOT_PROVIDED
    else:
        tot_tokens_vals = [
            tok for e in entries if (tok := extract_session_total_tokens(e)) is not None
        ]
        cost_vals = [c for e in entries if (c := _extract_session_cost_usd(e)) is not None]
        total_tokens = sum(tot_tokens_vals) if len(tot_tokens_vals) == session_count else NOT_PROVIDED
        cost_usd = round(sum(cost_vals), 6) if len(cost_vals) == session_count else NOT_PROVIDED

    return {
        "sessions": session_count,
        "covered_sessions": covered,
        "child_sessions_count": _sum_complete_int_field("child_sessions_count"),
        "turns": _sum_complete_int_field("turns"),
        "input_tokens": _sum_complete_int_field("input_tokens"),
        "cache_read_tokens": _sum_complete_int_field("cache_read_tokens"),
        "cache_write_tokens": _sum_complete_int_field("cache_write_tokens"),
        "output_tokens": _sum_complete_int_field("output_tokens"),
        "reasoning_tokens": _sum_complete_int_field("reasoning_tokens"),
        "total_tokens": total_tokens,
        "cost_usd": cost_usd,
    }


def _summarize_role_cost(
    entries: Sequence[Mapping[str, Any]],
    *,
    force_unavailable: bool = False,
) -> dict[str, Any]:
    n = len(entries)
    if force_unavailable or n == 0:
        return {
            "sessions": n,
            "turns": NOT_PROVIDED,
            "total_tokens": NOT_PROVIDED,
            "cost_usd": NOT_PROVIDED,
        }
    turns_vals = [int(e["turns"]) for e in entries if _is_nonneg_strict_int(e.get("turns"))]
    tok_vals = [tok for e in entries if (tok := extract_session_total_tokens(e)) is not None]
    cost_vals = [c for e in entries if (c := _extract_session_cost_usd(e)) is not None]
    return {
        "sessions": n,
        "turns": sum(turns_vals) if len(turns_vals) == n else NOT_PROVIDED,
        "total_tokens": sum(tok_vals) if len(tok_vals) == n else NOT_PROVIDED,
        "cost_usd": round(sum(cost_vals), 6) if len(cost_vals) == n else NOT_PROVIDED,
    }


def session_repos(
    session: Mapping[str, Any], repo_groups: Mapping[str, Iterable[str]] | None = None,
) -> set[str] | None:
    """Return all declared repositories, an empty set for global scope, or None for unknown scope."""
    if session.get("_scope_invalid"):
        return None
    repos = {repo.casefold() for repo in session.get("repos", ())}
    refs = session.get("issue_scope")
    if refs and refs != "*":
        repos.update(ref.partition("#")[0].casefold() for ref in ([refs] if isinstance(refs, str) else refs))
    if group := session.get("group"):
        members = next((v for k, v in (repo_groups or {}).items() if k.casefold() == group.casefold()), None)
        if not members:
            return None
        repos.update(repo.casefold() for repo in members)
    return repos


def _collect_matching_management_map(
    host_snapshot: HostSessionSnapshot | None,
    target_issues: Sequence[str],
    *,
    repo_groups: Mapping[str, Sequence[str]] | None = None,
    allowed_repos: Sequence[str] | None = None,
    allow_global: bool = False,
) -> dict[str, dict[str, Any]]:
    if host_snapshot is None or not host_snapshot.trusted:
        return {}
    targets = {ref.strip().casefold() for ref in target_issues if ref.strip()}
    if not targets:
        return {}
    target_repos = {ref.partition("#")[0] for ref in targets}
    allowed = None if allowed_repos is None else {r.casefold() for r in allowed_repos}
    if allowed is None and len(targets) > 1:
        allowed = target_repos

    entries: dict[str, dict[str, Any]] = {}
    live = sanitize_management_sessions(host_snapshot.sessions)
    management = sanitize_management_sessions(host_snapshot.management_sessions)
    for source, other in ((live, management), (management, live)):
        for key, entry in source.items():
            sid = entry.get("session_id") or other.get(key, {}).get("session_id")
            identity = sid.strip() if isinstance(sid, str) and sid.strip() else key
            entries.setdefault(identity, {}).update(entry)
    matched = {}
    for key, entry in entries.items():
        scope = entry.get("issue_scope")
        if entry.get("_scope_invalid") or (scope and not _scope_matches_any_issue(scope, targets)):
            continue
        if allowed is None:
            if not scope or (entry.get("repos") and target_repos.isdisjoint(r.casefold() for r in entry["repos"])):
                continue
        else:
            repos = session_repos(entry, repo_groups)
            if repos is None or not repos <= allowed or (not repos and not (allow_global and scope == "*")):
                continue
        matched[key] = entry
    return matched


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_strict_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _sum_complete_bucket_ints(buckets: Sequence[Mapping[str, Any]], field: str) -> int | str:
    active = [b for b in buckets if int(b.get("sessions", 0)) > 0]
    if not active:
        return NOT_PROVIDED
    vals = [int(b[field]) for b in active if _is_strict_int(b.get(field))]
    return sum(vals) if len(vals) == len(active) else NOT_PROVIDED


def _sum_complete_bucket_floats(
    buckets: Sequence[Mapping[str, Any]], field: str, *, digits: int = 6
) -> float | str:
    active = [b for b in buckets if int(b.get("sessions", 0)) > 0]
    if not active:
        return NOT_PROVIDED
    vals = [float(b[field]) for b in active if _is_strict_num(b.get(field))]
    return round(sum(vals), digits) if len(vals) == len(active) else NOT_PROVIDED


def _sum_strict_floats(values: Sequence[Any], *, digits: int = 3) -> float | str:
    if not values:
        return NOT_PROVIDED
    if any(not _is_strict_num(v) for v in values):
        return NOT_PROVIDED
    return round(sum(float(v) for v in values), digits)


def _extract_provable_ci_intervals(
    folded: Any,
    att: Any,
    unit_id: str,
    att_n: int,
    rcpt_dt: datetime | None,
    close_dt: datetime | None,
) -> list[tuple[datetime, datetime]]:
    """Extract only provable CI wait intervals (never attributing conflict or missing-PR failures to CI)."""
    out: list[tuple[datetime, datetime]] = []
    if rcpt_dt is not None and att.merge_failure is not None:
        raw_reason = att.merge_failure.get("reason")
        if isinstance(raw_reason, str) and raw_reason in _CI_MERGE_FAILURE_REASONS:
            fail_dt = parse_iso_dt_tz(att.merge_failure.get("at"))
            if fail_dt is not None and fail_dt >= rcpt_dt and (close_dt is None or fail_dt <= close_dt):
                out.append((rcpt_dt, fail_dt))

    ua_key = f"{unit_id}#{att_n}"
    pr_candidates: list[Mapping[str, Any]] = []
    merged_info = folded.merged_prs.get(ua_key)
    if isinstance(merged_info, Mapping):
        pr_candidates.append(merged_info)
    prs_map = folded.issue.get("prs") if isinstance(folded.issue.get("prs"), Mapping) else None
    pr_info = prs_map.get(ua_key) if isinstance(prs_map, Mapping) else None
    if isinstance(pr_info, Mapping):
        pr_candidates.append(pr_info)
    for info in pr_candidates:
        ci_s = parse_iso_dt_tz(info.get("ci_started_at"))
        ci_e = parse_iso_dt_tz(info.get("ci_finished_at"))
        if ci_s is not None and ci_e is not None and ci_e >= ci_s and (close_dt is None or ci_e <= close_dt):
            out.append((ci_s, ci_e))
            break
    return out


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
    mixed_unit_brief_count = 0
    effective_entries: list[dict[str, Any]] = []
    rework_entries: list[dict[str, Any]] = []
    mixed_entries: list[dict[str, Any]] = []
    mixed_effective: list[dict[str, Any]] = []
    mixed_rework: list[dict[str, Any]] = []

    effective_ledger_iv: list[tuple[datetime, datetime]] = []
    rework_ledger_iv: list[tuple[datetime, datetime]] = []
    effective_ledger_expected = 0
    effective_ledger_covered = 0
    rework_ledger_expected = 0
    rework_ledger_covered = 0

    effective_active_iv: list[tuple[datetime, datetime]] = []
    rework_active_iv: list[tuple[datetime, datetime]] = []
    effective_span_expected = 0
    effective_span_covered = 0
    rework_span_expected = 0
    rework_span_covered = 0
    effective_unsplit = False
    rework_unsplit = False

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
            kind = _classify_attempt(unit_id, att)
            sess_entry = trusted_sessions.get(fq_key)
            spans = _parse_spans_from_entry(sess_entry) if sess_entry is not None else None

            b_dt = parse_iso_dt_tz(att.brief.get("at"))
            att_end_dt = (
                parse_iso_dt_tz(att.ruling.get("at"))
                if (unit_id.startswith("裁决:") and att.ruling)
                else (parse_iso_dt_tz(att.receipt.get("at")) if att.receipt else None)
            ) or (parse_iso_dt_tz(att.stopped.get("at")) if att.stopped else None)
            has_ledger_iv = b_dt is not None and att_end_dt is not None and att_end_dt >= b_dt

            if kind == "rework":
                rework_unit_brief_count += 1
                rework_span_expected += 1
                rework_ledger_expected += 1
                if sess_entry is not None:
                    rework_entries.append(sess_entry)
                if spans is not None:
                    rework_span_covered += 1
                    rework_active_iv.extend(spans)
                if has_ledger_iv:
                    rework_ledger_covered += 1
                    assert b_dt is not None and att_end_dt is not None
                    rework_ledger_iv.append((b_dt, att_end_dt))
            elif kind == "effective":
                effective_unit_brief_count += 1
                effective_span_expected += 1
                effective_ledger_expected += 1
                if sess_entry is not None:
                    effective_entries.append(sess_entry)
                if spans is not None:
                    effective_span_covered += 1
                    effective_active_iv.extend(spans)
                if has_ledger_iv:
                    effective_ledger_covered += 1
                    assert b_dt is not None and att_end_dt is not None
                    effective_ledger_iv.append((b_dt, att_end_dt))
            else:
                mixed_unit_brief_count += 1
                entry = sess_entry or {}
                split_dt = _snapshot_r1_split(entry) or _resolve_r1_split_dt(
                    att, b_dt, att_end_dt, entry.get("usage_windows"),
                )
                if sess_entry is not None:
                    mixed_entries.append(sess_entry)
                    split = _split_mixed_usage(sess_entry, split_dt)
                    if split is not None:
                        mixed_effective.append(split[0])
                        mixed_rework.append(split[1])
                effective_span_expected += 1
                rework_span_expected += 1
                effective_ledger_expected += 1
                rework_ledger_expected += 1
                if split_dt is None:
                    effective_unsplit = True
                    rework_unsplit = True
                    if has_ledger_iv:
                        assert b_dt is not None and att_end_dt is not None
                        effective_ledger_iv.append((b_dt, att_end_dt))
                else:
                    if spans is not None:
                        effective_span_covered += 1
                        rework_span_covered += 1
                        sp_eff, sp_rew = _split_intervals_at(spans, split_dt)
                        effective_active_iv.extend(sp_eff)
                        rework_active_iv.extend(sp_rew)
                    if has_ledger_iv:
                        effective_ledger_covered += 1
                        rework_ledger_covered += 1
                        assert b_dt is not None and att_end_dt is not None
                        lg_eff, lg_rew = _split_intervals_at([(b_dt, att_end_dt)], split_dt)
                        effective_ledger_iv.extend(lg_eff)
                        rework_ledger_iv.extend(lg_rew)

            rcpt_dt = parse_iso_dt_tz(att.receipt.get("at")) if att.receipt else None
            ci_wait_iv.extend(_extract_provable_ci_intervals(folded, att, unit_id, att_n, rcpt_dt, close_dt))

    issue_scope_target = {folded.ref.strip().lower()}
    mgmt_map = _collect_matching_management_map(host_snapshot, [folded.ref])
    mgmt_entries = list(mgmt_map.values())
    mgmt_has_shared_overflow = any(
        not _scope_contained_in_issues(e.get("issue_scope"), issue_scope_target)
        for e in mgmt_entries
    )
    mgmt_active_iv: list[tuple[datetime, datetime]] = []
    mgmt_spans_covered = 0
    for entry in mgmt_entries:
        spans = _parse_spans_from_entry(entry)
        if spans is not None:
            mgmt_spans_covered += 1
            mgmt_active_iv.extend(spans)
    mgmt_spans_complete = (
        bool(mgmt_entries)
        and mgmt_spans_covered == len(mgmt_entries)
        and not mgmt_has_shared_overflow
    )

    human_wait_iv: list[tuple[datetime, datetime]] = []
    unparseable_wait = False
    has_open_ask = False
    for ask_key, ask_rec in folded.asks.items():
        conf_rec = folded.confirms_by_ask.get(ask_key)
        if conf_rec is None:
            has_open_ask = True
            continue
        a_dt = parse_iso_dt_tz(ask_rec.get("at"))
        c_dt = parse_iso_dt_tz(conf_rec.get("at"))
        if a_dt is None or c_dt is None or c_dt < a_dt:
            unparseable_wait = True
            continue
        human_wait_iv.append((a_dt, c_dt))

    human_wait_unknown = has_open_ask or unparseable_wait
    pure_ci_iv = _subtract_intervals(ci_wait_iv, human_wait_iv)
    all_external_wait_iv = _merge_intervals([*human_wait_iv, *pure_ci_iv])

    window_iv: list[tuple[datetime, datetime]] = []
    window_s: float | str = NOT_PROVIDED
    if (
        not human_wait_unknown
        and start_dt is not None
        and end_dt is not None
        and end_dt >= start_dt
    ):
        occupied_iv = [*effective_ledger_iv, *rework_ledger_iv, *all_external_wait_iv]
        window_iv = _subtract_intervals([(start_dt, end_dt)], occupied_iv)
        window_s = merge_intervals_seconds(window_iv)

    if effective_unsplit:
        eff_ledger_s: float | str = NOT_PROVIDED
        eff_active_s: float | str = NOT_PROVIDED
    else:
        if effective_ledger_expected == 0:
            eff_ledger_s = 0.0
        elif effective_ledger_covered == effective_ledger_expected:
            eff_ledger_s = merge_intervals_seconds(effective_ledger_iv)
        else:
            eff_ledger_s = NOT_PROVIDED
        eff_active_s = (
            merge_intervals_seconds(effective_active_iv)
            if (effective_span_expected > 0 and effective_span_covered == effective_span_expected)
            else NOT_PROVIDED
        )
    eff_seconds: float | str = eff_active_s if eff_active_s != NOT_PROVIDED else eff_ledger_s

    if rework_unsplit:
        rew_ledger_s: float | str = NOT_PROVIDED
        rew_active_s: float | str = NOT_PROVIDED
    else:
        if rework_ledger_expected == 0:
            rew_ledger_s = 0.0
        elif rework_ledger_covered == rework_ledger_expected:
            rew_ledger_s = merge_intervals_seconds(rework_ledger_iv)
        else:
            rew_ledger_s = NOT_PROVIDED
        rew_active_s = (
            merge_intervals_seconds(rework_active_iv)
            if (rework_span_expected > 0 and rework_span_covered == rework_span_expected)
            else NOT_PROVIDED
        )
    rew_seconds: float | str = rew_active_s if rew_active_s != NOT_PROVIDED else rew_ledger_s

    ctrl_active_s: float | str = (
        merge_intervals_seconds(mgmt_active_iv) if mgmt_spans_complete else NOT_PROVIDED
    )
    if mgmt_spans_complete and window_s != NOT_PROVIDED:
        silent_iv = _subtract_intervals(window_iv, mgmt_active_iv)
        ctrl_silent_s: float | str = merge_intervals_seconds(silent_iv)
    else:
        ctrl_silent_s = NOT_PROVIDED
    ctrl_seconds: float | str = ctrl_active_s if ctrl_active_s != NOT_PROVIDED else window_s

    if human_wait_unknown:
        human_wait_s: float | str = NOT_PROVIDED
    elif human_wait_iv:
        human_wait_s = merge_intervals_seconds(human_wait_iv)
    else:
        human_wait_s = 0.0
    ci_wait_s: float | str = merge_intervals_seconds(pure_ci_iv) if pure_ci_iv else 0.0
    if human_wait_unknown:
        ext_wait_s: float | str = NOT_PROVIDED
    elif all_external_wait_iv:
        ext_wait_s = merge_intervals_seconds(all_external_wait_iv)
    else:
        ext_wait_s = 0.0

    unsplit = len(mixed_effective) != mixed_unit_brief_count
    if unsplit:
        mixed_effective = mixed_rework = mixed_entries
    eff_bucket = _summarize_cost_bucket(
        effective_unit_brief_count + mixed_unit_brief_count,
        [*effective_entries, *mixed_effective],
        force_unavailable=unsplit,
    )
    rew_bucket = _summarize_cost_bucket(
        rework_unit_brief_count + mixed_unit_brief_count,
        [*rework_entries, *mixed_rework],
        force_unavailable=unsplit,
    )
    ctrl_bucket = _summarize_cost_bucket(
        len(mgmt_entries),
        mgmt_entries,
        force_unavailable=mgmt_has_shared_overflow,
    )
    by_role: dict[str, dict[str, Any]] = {}
    for role in MANAGEMENT_ROLES:
        r_entries = [e for e in mgmt_entries if e.get("role") == role]
        r_overflow = any(
            not _scope_contained_in_issues(e.get("issue_scope"), issue_scope_target)
            for e in r_entries
        )
        by_role[role] = _summarize_role_cost(r_entries, force_unavailable=r_overflow)
    ctrl_bucket["by_role"] = by_role

    unit_entries = [*effective_entries, *rework_entries, *mixed_entries]
    unit_session_count = effective_unit_brief_count + rework_unit_brief_count + mixed_unit_brief_count
    unit_total_bucket = _summarize_cost_bucket(unit_session_count, unit_entries)

    all_entries = [*unit_entries, *mgmt_entries]
    total_bucket = _summarize_cost_bucket(
        unit_session_count + len(mgmt_entries),
        all_entries,
        force_unavailable=mgmt_has_shared_overflow,
    )

    return {
        "cost_breakdown": {
            "有效交付": eff_bucket,
            "审稿返工": rew_bucket,
            "控制面": ctrl_bucket,
            "total": total_bucket,
        },
        "unit_cost_total": unit_total_bucket,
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
        "child_sessions_count": _sum_complete_bucket_ints(buckets, "child_sessions_count"),
        "turns": _sum_complete_bucket_ints(buckets, "turns"),
        "input_tokens": _sum_complete_bucket_ints(buckets, "input_tokens"),
        "cache_read_tokens": _sum_complete_bucket_ints(buckets, "cache_read_tokens"),
        "cache_write_tokens": _sum_complete_bucket_ints(buckets, "cache_write_tokens"),
        "output_tokens": _sum_complete_bucket_ints(buckets, "output_tokens"),
        "reasoning_tokens": _sum_complete_bucket_ints(buckets, "reasoning_tokens"),
        "total_tokens": _sum_complete_bucket_ints(buckets, "total_tokens"),
        "cost_usd": _sum_complete_bucket_floats(buckets, "cost_usd", digits=6),
    }


def _combine_disjoint_cost_buckets(buckets: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Sum disjoint cost buckets (e.g. effective + rework + deduped control plane) preserving completeness."""
    return _aggregate_cost_bucket(buckets)


def _derive_unit_cost_bucket(breakdown: Mapping[str, Any]) -> dict[str, Any]:
    """Derive a non-double-counted per-issue unit cost bucket when `unit_cost_total` was not supplied."""
    eff_b = breakdown.get("有效交付") if isinstance(breakdown.get("有效交付"), Mapping) else {}
    rew_b = breakdown.get("审稿返工") if isinstance(breakdown.get("审稿返工"), Mapping) else {}
    ctrl_b = breakdown.get("控制面") if isinstance(breakdown.get("控制面"), Mapping) else {}
    tot_b = breakdown.get("total") if isinstance(breakdown.get("total"), Mapping) else {}

    eff_s = int(eff_b.get("sessions", 0))
    rew_s = int(rew_b.get("sessions", 0))
    ctrl_s = int(ctrl_b.get("sessions", 0))
    tot_s = int(tot_b.get("sessions", 0))

    if ctrl_s == 0 and tot_b:
        return dict(tot_b)
    if eff_s + rew_s + ctrl_s == tot_s:
        return _combine_disjoint_cost_buckets([eff_b, rew_b])

    unit = _aggregate_cost_bucket([eff_b, rew_b])
    unit["sessions"] = max(0, tot_s - ctrl_s)
    unit["covered_sessions"] = max(
        0, int(tot_b.get("covered_sessions", 0)) - int(ctrl_b.get("covered_sessions", 0))
    )
    return unit


def aggregate_cost_breakdowns(
    breakdowns: Sequence[Mapping[str, Any] | None],
    *,
    host_snapshot: HostSessionSnapshot | None = None,
    issue_refs: Sequence[str] | None = None,
    unit_totals: Sequence[Mapping[str, Any] | None] | None = None,
    repo_groups: Mapping[str, Sequence[str]] | None = None,
    allowed_repos: Sequence[str] | None = None,
    allow_global: bool = False,
) -> dict[str, Any]:
    """Pool 3-bucket `cost_breakdown` dicts across multiple issues with management-session deduplication."""
    valid_pairs: list[tuple[Mapping[str, Any], Mapping[str, Any] | None]] = []
    for idx, b in enumerate(breakdowns):
        if not isinstance(b, Mapping):
            continue
        u_tot = unit_totals[idx] if (unit_totals is not None and idx < len(unit_totals)) else None
        valid_pairs.append((b, u_tot if isinstance(u_tot, Mapping) else None))

    valid = [b for b, _ in valid_pairs]
    eff = _aggregate_cost_bucket([b["有效交付"] for b in valid if isinstance(b.get("有效交付"), Mapping)])
    rew = _aggregate_cost_bucket([b["审稿返工"] for b in valid if isinstance(b.get("审稿返工"), Mapping)])
    ctrl_list = [b["控制面"] for b in valid if isinstance(b.get("控制面"), Mapping)]

    if host_snapshot is not None and host_snapshot.trusted and issue_refs:
        target_low = {r.strip().lower() for r in issue_refs if isinstance(r, str) and r.strip()}
        dedup_mgmt = list(_collect_matching_management_map(
            host_snapshot, issue_refs, repo_groups=repo_groups, allowed_repos=allowed_repos, allow_global=allow_global,
        ).values())
        strict = allowed_repos is None and len(target_low) == 1
        mgmt_overflow = strict and any(
            not _scope_contained_in_issues(e.get("issue_scope"), target_low)
            for e in dedup_mgmt
        )
        ctrl = _summarize_cost_bucket(len(dedup_mgmt), dedup_mgmt, force_unavailable=mgmt_overflow)
        by_role: dict[str, dict[str, Any]] = {}
        for role in MANAGEMENT_ROLES:
            r_entries = [e for e in dedup_mgmt if e.get("role") == role]
            r_overflow = strict and any(
                not _scope_contained_in_issues(e.get("issue_scope"), target_low)
                for e in r_entries
            )
            by_role[role] = _summarize_role_cost(r_entries, force_unavailable=r_overflow)
        ctrl["by_role"] = by_role
        unit_buckets = [
            u_tot if u_tot is not None else _derive_unit_cost_bucket(b)
            for b, u_tot in valid_pairs
        ]
        unit_pool = _aggregate_cost_bucket(unit_buckets)
        total = _combine_disjoint_cost_buckets([unit_pool, ctrl])
    else:
        ctrl = _aggregate_cost_bucket(ctrl_list)
        by_role = {}
        for role in MANAGEMENT_ROLES:
            r_list = [
                c["by_role"][role]
                for c in ctrl_list
                if isinstance(c.get("by_role"), Mapping) and isinstance(c["by_role"].get(role), Mapping)
            ]
            by_role[role] = {
                "sessions": sum(int(r.get("sessions", 0)) for r in r_list),
                "turns": _sum_complete_bucket_ints(r_list, "turns"),
                "total_tokens": _sum_complete_bucket_ints(r_list, "total_tokens"),
                "cost_usd": _sum_complete_bucket_floats(r_list, "cost_usd", digits=6),
            }
        ctrl["by_role"] = by_role
        total = _aggregate_cost_bucket([b["total"] for b in valid if isinstance(b.get("total"), Mapping)])

    return {
        "有效交付": eff,
        "审稿返工": rew,
        "控制面": ctrl,
        "total": total,
    }


def aggregate_duration_breakdowns(
    breakdowns: Sequence[Mapping[str, Any] | None],
    *,
    host_snapshot: HostSessionSnapshot | None = None,
    issue_refs: Sequence[str] | None = None,
    repo_groups: Mapping[str, Sequence[str]] | None = None,
    allowed_repos: Sequence[str] | None = None,
    allow_global: bool = False,
) -> dict[str, Any]:
    """Pool 4-segment `duration_breakdown` dicts across multiple issues with management-session deduplication."""
    valid = [b for b in breakdowns if isinstance(b, Mapping)]
    eff_list = [b["有效施工"] for b in valid if isinstance(b.get("有效施工"), Mapping)]
    rew_list = [b["审稿返工"] for b in valid if isinstance(b.get("审稿返工"), Mapping)]
    ctrl_list = [b["控制面调度"] for b in valid if isinstance(b.get("控制面调度"), Mapping)]
    ext_list = [b["外部 CI 与人工等待"] for b in valid if isinstance(b.get("外部 CI 与人工等待"), Mapping)]

    ctrl_window_s = _sum_strict_floats([x.get("window_seconds") for x in ctrl_list], digits=3)
    if host_snapshot is not None and host_snapshot.trusted and issue_refs:
        target_low = {r.strip().lower() for r in issue_refs if isinstance(r, str) and r.strip()}
        dedup_mgmt = list(_collect_matching_management_map(
            host_snapshot, issue_refs, repo_groups=repo_groups, allowed_repos=allowed_repos, allow_global=allow_global,
        ).values())
        strict = allowed_repos is None and len(target_low) == 1
        mgmt_overflow = strict and any(
            not _scope_contained_in_issues(e.get("issue_scope"), target_low)
            for e in dedup_mgmt
        )
        mgmt_iv: list[tuple[datetime, datetime]] = []
        covered = 0
        for e in dedup_mgmt:
            spans = _parse_spans_from_entry(e)
            if spans is not None:
                covered += 1
                mgmt_iv.extend(spans)
        if dedup_mgmt and covered == len(dedup_mgmt) and not mgmt_overflow:
            ctrl_active_s: float | str = merge_intervals_seconds(mgmt_iv)
        else:
            ctrl_active_s = NOT_PROVIDED
        has_any_multi_issue_mgmt = any(
            not e.get("issue_scope") or e["issue_scope"] == "*"
            or (isinstance(e["issue_scope"], list) and len(e["issue_scope"]) > 1)
            for e in dedup_mgmt
        )
        ctrl_silent_s: float | str = (
            NOT_PROVIDED
            if has_any_multi_issue_mgmt
            else _sum_strict_floats([x.get("silent_idle_seconds") for x in ctrl_list], digits=3)
        )
        ctrl_seconds: float | str = ctrl_active_s if ctrl_active_s != NOT_PROVIDED else ctrl_window_s
    else:
        ctrl_active_s = _sum_strict_floats([x.get("active_seconds") for x in ctrl_list], digits=3)
        ctrl_silent_s = _sum_strict_floats([x.get("silent_idle_seconds") for x in ctrl_list], digits=3)
        ctrl_seconds = _sum_strict_floats([x.get("seconds") for x in ctrl_list], digits=3)

    return {
        "有效施工": {
            "seconds": _sum_strict_floats([x.get("seconds") for x in eff_list], digits=3),
            "active_seconds": _sum_strict_floats([x.get("active_seconds") for x in eff_list], digits=3),
            "ledger_seconds": _sum_strict_floats([x.get("ledger_seconds") for x in eff_list], digits=3),
        },
        "审稿返工": {
            "seconds": _sum_strict_floats([x.get("seconds") for x in rew_list], digits=3),
            "active_seconds": _sum_strict_floats([x.get("active_seconds") for x in rew_list], digits=3),
            "ledger_seconds": _sum_strict_floats([x.get("ledger_seconds") for x in rew_list], digits=3),
        },
        "控制面调度": {
            "seconds": ctrl_seconds,
            "active_seconds": ctrl_active_s,
            "silent_idle_seconds": ctrl_silent_s,
            "window_seconds": ctrl_window_s,
        },
        "外部 CI 与人工等待": {
            "seconds": _sum_strict_floats([x.get("seconds") for x in ext_list], digits=3),
            "human_wait_seconds": _sum_strict_floats([x.get("human_wait_seconds") for x in ext_list], digits=3),
            "ci_wait_seconds": _sum_strict_floats([x.get("ci_wait_seconds") for x in ext_list], digits=3),
        },
    }
