"""Command-boundary PR/merge snapshot hydration (B1) and pending atomic merge store (B2)."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .engine import (
    FoldedIssue,
    UnitAttempt,
    compute_branch_lineage,
    default_baseline_branch,
    default_work_branch,
    fold_issue,
    is_merge_unit,
    is_valid_issue_baseline_branch,
)
from .file_locks import atomic_write_json, resolve_compat_fallback_dir
from .forge import AMBIGUOUS_PR_ERROR, ForgeError, extract_pr_repo, now_iso, pr_identity
from .pr_ownership import provenance_line, resolve_unit_target_repo, verify_pr_ownership
from .schema import ValidationError, parse_comment_record
from .write_log import (
    WriteLogStore,
    canonical_issue_lock_key,
    find_verified_duplicate_cids,
    iter_issue_entries,
    load_write_log_entries,
    resolve_loop_storage_dir,
    resolve_trusted_voided_ids,
)


def _resolve_hydration_fold(
    issue: dict[str, Any],
    owner: str,
    *,
    forge: Any | None = None,
    write_log: WriteLogStore | None = None,
    verified_dup_cids: Iterable[int] | None = None,
    untrusted_void_cids: Iterable[int] | None = None,
    ignore_corrupt_log: bool = False,
) -> tuple[FoldedIssue, set[int]]:
    entries: list[dict[str, Any]] | None = None
    if verified_dup_cids is None:
        entries = load_write_log_entries(write_log=write_log, forge=forge, ignore_corrupt_log=ignore_corrupt_log)
        dup_cids = find_verified_duplicate_cids(issue, owner, entries)
    else:
        dup_cids = set(verified_dup_cids)

    if untrusted_void_cids is not None:
        untrusted_voids = set(untrusted_void_cids)
    elif any(
        c.get("author") == owner and isinstance(r := parse_comment_record(c), dict) and r.get("kind") == "void"
        for c in issue.get("comments", [])
    ):
        if entries is None and (write_log is not None or forge is not None):
            entries = load_write_log_entries(write_log=write_log, forge=forge, ignore_corrupt_log=ignore_corrupt_log)
        issue_ref = str(issue.get("ref") or f"{issue['repo']}#{issue['number']}")
        issue_entries = list(iter_issue_entries(issue_ref, entries or []))
        untrusted_voids = resolve_trusted_voided_ids(issue, owner, issue_entries, require_logged=True)[1] if issue_entries else set()
    else:
        untrusted_voids = set()

    exclude_ids = dup_cids | untrusted_voids
    return fold_issue(issue, owner, exclude_comment_ids=exclude_ids or None), exclude_ids


def resolve_expected_base_branch(issue: dict[str, Any]) -> str:
    """Resolve the required `loop/*` demand baseline branch for an issue."""
    explicit = issue.get("baseline_branch")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    return default_baseline_branch(issue)


def resolve_target_repo(folded: FoldedIssue, unit_id: str, att: UnitAttempt | None) -> str:
    """Determine target repository for a merge unit attempt using brief metadata or the plan effective at `att`."""
    return resolve_unit_target_repo(folded, unit_id, att)


def resolve_carry_over_pr(
    forge: Any,
    issue: dict[str, Any],
    issue_ref: str,
    folded: FoldedIssue,
    unit_id: str,
    prev_att_num: int,
    fallback_branch: str,
) -> tuple[dict[str, Any] | None, str, str]:
    """Look up an open PR from `prev_att_num` with explicit repo, branch, expected base_branch, and ownership check."""
    prev_att = (folded.unit_attempts.get(unit_id) or {}).get(prev_att_num)
    target_repo = resolve_target_repo(folded, unit_id, prev_att)
    expected_base = resolve_expected_base_branch(issue)
    raw_prev_branch = (
        prev_att.brief.get("branch")
        if prev_att is not None and isinstance(prev_att.brief, dict)
        else None
    )
    prev_branch = str(raw_prev_branch or fallback_branch or "")
    prev_pr = forge.get_pr(
        issue_ref,
        f"{unit_id}#{prev_att_num}",
        repo=target_repo or None,
        branch=prev_branch or None,
        base_branch=expected_base or None,
    )
    if isinstance(prev_pr, dict) and not prev_pr.get("error") and prev_pr.get("state") == "open":
        own = verify_pr_ownership(
            prev_pr,
            issue=issue,
            issue_ref=issue_ref,
            folded=folded,
            unit_id=unit_id,
            attempt=prev_att_num,
            expected_repo=target_repo,
            expected_head_branch=prev_branch or None,
            expected_base_branch=expected_base or None,
            require_exact_head=False,
        )
        if not own.ok:
            raise ValidationError(f"返工沿用旧 PR 归属核验失败（{unit_id}#{prev_att_num}）：{own.reason}")
        return prev_pr, target_repo, prev_branch
    return None, target_repo, prev_branch


def _parse_iso_with_precision(raw: Any) -> tuple[datetime, bool] | None:
    """Parse an ISO-8601 timestamp into UTC datetime and whether subsecond precision was explicitly provided."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    has_subsecond = "." in text.split("T", 1)[-1]
    iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt, has_subsecond


def _timestamps_same_second_ambiguous(
    ts_a: tuple[datetime, bool],
    ts_b: tuple[datetime, bool],
) -> bool:
    """Return True if two timestamps fall in the same whole second without provable strict subsecond ordering."""
    dt_a, sub_a = ts_a
    dt_b, sub_b = ts_b
    if int(dt_a.timestamp()) != int(dt_b.timestamp()):
        return False
    if sub_a and sub_b and dt_a != dt_b:
        return False
    return True


def _latest_bound_merge_confirm(
    folded: FoldedIssue,
    att: UnitAttempt,
) -> tuple[str | None, str | None]:
    """Return `(pr_id, head)` from the latest approved merge confirmation for `att`, if any."""
    candidates: list[tuple[int, str, str]] = []
    for ac in att.merge_auto_confirms.values():
        if ac.get("decision") == "同意" and ac.get("pr") and ac.get("head"):
            cid = folded.comment_id_by_key.get(ac["key"], -1)
            candidates.append((cid, str(ac["pr"]), str(ac["head"])))
    for ask_rec in att.merge_asks.values():
        conf = folded.confirms_by_ask.get(ask_rec["key"])
        if conf is not None and conf.get("decision") == "同意" and conf.get("pr") and conf.get("head"):
            cid = folded.comment_id_by_key.get(conf["key"], -1)
            candidates.append((cid, str(conf["pr"]), str(conf["head"])))
    if not candidates:
        return None, None
    candidates.sort(key=lambda item: item[0])
    _, pr_id, head = candidates[-1]
    return pr_id, head


def _is_order_critical_comment_for_attempt(
    parsed: dict[str, Any],
    unit_id: str,
    attempt: int,
    ua_key: str,
) -> bool:
    kind = parsed.get("kind")
    if kind == "design":
        return True
    key = str(parsed.get("key") or "")
    if kind in {"brief", "receipt"} and parsed.get("stage") == unit_id and parsed.get("attempt") == attempt:
        return True
    if kind == "confirm" and (
        key.startswith(f"confirm:ask:合并进基线:{ua_key}:")
        or key.startswith(f"confirm:自动:合并进基线:{ua_key}:")
    ):
        return True
    return False


def _is_approved_merge_confirm_for_attempt(
    parsed: dict[str, Any],
    ua_key: str,
    pr_id: str,
    head: str,
) -> bool:
    if parsed.get("kind") != "confirm" or parsed.get("decision") != "同意":
        return False
    key = str(parsed.get("key") or "")
    if not (
        key.startswith(f"confirm:ask:合并进基线:{ua_key}:")
        or key.startswith(f"confirm:自动:合并进基线:{ua_key}:")
    ):
        return False
    return str(parsed.get("pr") or "") == pr_id and str(parsed.get("head") or "") == head


def _witness_matches_pr(
    witness: Mapping[str, Any] | None,
    *,
    issue_ref: str,
    ua_key: str,
    repo: str,
    pr_id: str,
    head: str,
    base_branch: str,
    pr_merged_at: Any,
) -> int | None:
    """Return witness `confirm_cid` iff local witness matches every locked PR field and optional `merged_at`."""
    if not isinstance(witness, Mapping):
        return None
    w_issue = witness.get("issue")
    w_ua = witness.get("unit_attempt")
    w_repo = witness.get("repo")
    w_pr = witness.get("pr_id")
    w_head = witness.get("head")
    w_base = witness.get("base_branch")
    w_cid = witness.get("confirm_cid")
    if not all(isinstance(v, str) and v for v in (w_issue, w_ua, w_repo, w_pr, w_head, w_base)):
        return None
    if isinstance(w_cid, bool) or not isinstance(w_cid, int) or w_cid <= 0:
        return None
    if canonical_issue_lock_key(str(w_issue)) != canonical_issue_lock_key(issue_ref):
        return None
    if str(w_ua).strip() != ua_key.strip():
        return None
    if str(w_repo) != repo or str(w_pr) != pr_id or str(w_head) != head or str(w_base) != base_branch:
        return None
    w_merged_at = witness.get("merged_at")
    if w_merged_at is not None:
        if not isinstance(w_merged_at, str) or not w_merged_at:
            return None
        if str(pr_merged_at or "") != w_merged_at:
            return None
    return w_cid


def _derive_merge_order(
    issue: dict[str, Any],
    owner: str,
    unit_id: str,
    attempt: int,
    ua_key: str,
    pr_entry: dict[str, Any],
    expected_base: str,
    *,
    voided_ids: set[int] | None = None,
    witness: Mapping[str, Any] | None = None,
    expected_repo: str | None = None,
) -> tuple[int | None, str | None]:
    """Derive `after_comment_id` for a merged PR without guessing on missing/same-second timestamps.

    Returns `(after_comment_id, unknown_reason)`.
    """
    pr_base = str(pr_entry.get("base_branch") or "")
    if pr_base and not is_valid_issue_baseline_branch(issue, pr_base):
        return None, f"{ua_key} 已合并 PR 的目标基线为 {pr_base!r}，与期望基线 {expected_base!r} 不符"

    explicit_after = pr_entry.get("after_comment_id")
    if isinstance(explicit_after, int) and not isinstance(explicit_after, bool):
        return explicit_after, None

    merged_ts = _parse_iso_with_precision(pr_entry.get("merged_at"))
    if merged_ts is None:
        return None, f"{ua_key} 已合并 PR 缺少可解析的 merged_at，无法确定相对评论顺序"

    skip_voided = voided_ids or set()
    strictly_before_cid = 0
    same_second_critical: list[tuple[int, dict[str, Any]]] = []
    for c in issue.get("comments", []):
        cid = c.get("id")
        if not isinstance(cid, int) or isinstance(cid, bool):
            continue
        if cid in skip_voided:
            continue
        parsed = parse_comment_record(c) if c.get("author") == owner else None
        raw_ts = c.get("created_at") or (parsed.get("at") if isinstance(parsed, dict) else None)
        c_ts = _parse_iso_with_precision(raw_ts)
        if c_ts is None:
            if isinstance(parsed, dict) and _is_order_critical_comment_for_attempt(parsed, unit_id, attempt, ua_key):
                return None, f"{ua_key} 关键评论 #{cid} 缺少可解析时间戳，无法确定与合并的先后顺序"
            continue
        if _timestamps_same_second_ambiguous(c_ts, merged_ts):
            if isinstance(parsed, dict) and _is_order_critical_comment_for_attempt(parsed, unit_id, attempt, ua_key):
                same_second_critical.append((cid, parsed))
            continue
        if c_ts[0] < merged_ts[0] and cid > strictly_before_cid:
            strictly_before_cid = cid

    if not same_second_critical:
        return strictly_before_cid, None

    issue_ref = str(issue.get("ref") or f"{issue['repo']}#{issue['number']}")
    pr_id = str(pr_entry.get("pr") or "")
    pr_head = str(pr_entry.get("head") or "")
    pr_repo = str(pr_entry.get("repo") or extract_pr_repo(pr_id) or expected_repo or issue.get("repo") or "")
    witness_confirm_cid = _witness_matches_pr(
        witness,
        issue_ref=issue_ref,
        ua_key=ua_key,
        repo=pr_repo,
        pr_id=pr_id,
        head=pr_head,
        base_branch=pr_base,
        pr_merged_at=pr_entry.get("merged_at"),
    )
    if witness_confirm_cid is None:
        first_cid = same_second_critical[0][0]
        return (
            None,
            f"{ua_key} 合并时间 {pr_entry.get('merged_at')!r} 与关键评论 #{first_cid} 处于同一秒且无更细顺序证据，拿不准就停",
        )

    matched_confirm_cid: int | None = None
    for cid, parsed in same_second_critical:
        if cid == witness_confirm_cid and _is_approved_merge_confirm_for_attempt(parsed, ua_key, pr_id, pr_head):
            matched_confirm_cid = cid
        else:
            return (
                None,
                f"{ua_key} 合并时间 {pr_entry.get('merged_at')!r} 与关键评论 #{cid} 处于同一秒且无更细顺序证据，拿不准就停",
            )
    if matched_confirm_cid is None:
        first_cid = same_second_critical[0][0]
        return (
            None,
            f"{ua_key} 合并时间 {pr_entry.get('merged_at')!r} 与关键评论 #{first_cid} 处于同一秒且无更细顺序证据，拿不准就停",
        )
    return max(strictly_before_cid, matched_confirm_cid), None


def _apply_pending_merge_guards(
    forge: Any,
    issue: dict[str, Any],
    owner: str,
    *,
    pending_store: MergePendingStore | None = None,
    write_log: WriteLogStore | None = None,
    base_folded: FoldedIssue | None = None,
    verified_dup_cids: Iterable[int] | None = None,
    untrusted_void_cids: Iterable[int] | None = None,
    ignore_corrupt_log: bool = False,
) -> dict[str, Any]:
    """Ensure unresolved local pending merge drift blocks next/close identically to cmd_merge (B2)."""
    store = pending_store
    if store is None:
        store = MergePendingStore(fallback_dir=resolve_compat_fallback_dir(forge=forge))

    issue_ref = str(issue.get("ref") or f"{issue['repo']}#{issue['number']}")
    if base_folded is None:
        base_folded, _ = _resolve_hydration_fold(
            issue, owner, forge=forge, write_log=write_log,
            verified_dup_cids=verified_dup_cids, untrusted_void_cids=untrusted_void_cids,
            ignore_corrupt_log=ignore_corrupt_log,
        )
    mutated_prs: dict[str, dict[str, Any]] | None = None
    mutated_merged: dict[str, dict[str, Any]] | None = None

    for unit_id in sorted(base_folded.unit_attempts.keys()):
        if not is_merge_unit(unit_id):
            continue
        att = base_folded.effective_latest_attempt(unit_id)
        if att is None or att.merge_failure is not None:
            continue
        ua_key = f"{unit_id}#{att.attempt}"
        pending = store.load(issue_ref, ua_key)
        if pending is None:
            continue

        prs_src = mutated_prs if mutated_prs is not None else (issue.get("prs") or {})
        pr_entry = prs_src.get(ua_key)
        p_head = str(pending["expected_head"])
        p_base = str(pending["expected_base_branch"])
        p_pr_id = str(pending["pr_id"])
        is_drift = str(pending.get("status") or "") == "merged_drift"

        if not is_drift and isinstance(pr_entry, dict) and pr_entry.get("state") == "merged" and bool(pr_entry.get("merged")):
            r_head = str(pr_entry.get("head") or "")
            r_base = str(pr_entry.get("base_branch") or "")
            r_pr_id = str(pr_entry.get("pr") or "")
            base_ok = (r_base == p_base and r_base.startswith("loop/")) if r_base else (
                getattr(forge, "self_hydrated_prs", False) is True and p_base.startswith("loop/")
            )
            if r_head != p_head or r_pr_id != p_pr_id or not base_ok:
                is_drift = True

        if is_drift:
            if mutated_prs is None:
                mutated_prs = {k: dict(v) if isinstance(v, dict) else v for k, v in (issue.get("prs") or {}).items()}
            if mutated_merged is None:
                mutated_merged = dict(issue.get("merged_prs") or {})
            entry_copy = dict(mutated_prs.get(ua_key) or {"pr": p_pr_id, "repo": str(pending["repo"])})
            entry_copy["merge_order_unknown"] = True
            pending_detail = str(pending.get("detail") or "") if str(pending.get("status") or "") == "merged_drift" else ""
            entry_copy["detail"] = (
                pending_detail
                or f"{p_pr_id} 待决合并四元组发生漂移（head/base 与锁定确认不符），阻断推进与收尾"
            )
            mutated_prs[ua_key] = entry_copy
            mutated_merged.pop(ua_key, None)

    if mutated_prs is None:
        return issue
    guarded = dict(issue)
    guarded["prs"] = mutated_prs
    guarded["merged_prs"] = mutated_merged if mutated_merged is not None else dict(issue.get("merged_prs") or {})
    return guarded


def _apply_self_hydrated_ownership_checks(
    issue: dict[str, Any],
    base_folded: FoldedIssue,
) -> dict[str, Any]:
    """Enforce PR ownership on self-hydrated test doubles without silently dropping unowned or merged PRs."""
    raw_prs = issue.get("prs")
    if not isinstance(raw_prs, dict) or not raw_prs or base_folded.intake is None:
        return issue

    issue_ref = str(issue.get("ref") or f"{issue['repo']}#{issue['number']}")
    expected_base = resolve_expected_base_branch(issue)
    mutated_prs: dict[str, Any] | None = None
    mutated_merged: dict[str, Any] | None = None

    for unit_id in sorted(base_folded.unit_attempts.keys()):
        if not is_merge_unit(unit_id):
            continue
        for attempt, att in sorted(base_folded.unit_attempts[unit_id].items()):
            ua_key = f"{unit_id}#{attempt}"
            pr_entry = raw_prs.get(ua_key)
            if not isinstance(pr_entry, dict) or pr_entry.get("error"):
                continue
            merged_by_other = bool(pr_entry.get("merged_by")) and pr_entry.get("merged_by") != ua_key
            if merged_by_other:
                continue
            target_repo = resolve_target_repo(base_folded, unit_id, att)
            work_branch = str((att.brief or {}).get("branch") or "")
            if not work_branch:
                lineage_round, _, _ = compute_branch_lineage(base_folded, unit_id, attempt)
                work_branch = default_work_branch(issue, unit_id, lineage_round)
            is_merged = pr_entry.get("state") == "merged" and bool(pr_entry.get("merged"))
            _, bound_head = _latest_bound_merge_confirm(base_folded, att)
            own = verify_pr_ownership(
                pr_entry,
                issue=issue,
                issue_ref=issue_ref,
                folded=base_folded,
                unit_id=unit_id,
                attempt=attempt,
                expected_repo=target_repo,
                expected_head_branch=work_branch,
                expected_base_branch=expected_base,
                check_base_branch=is_merged,
                require_exact_head=is_merged,
                expected_head=bound_head if is_merged else None,
            )
            if not own.ok:
                if mutated_prs is None:
                    mutated_prs = {k: dict(v) if isinstance(v, dict) else v for k, v in raw_prs.items()}
                if mutated_merged is None:
                    mutated_merged = dict(issue.get("merged_prs") or {})
                entry_copy = dict(mutated_prs[ua_key])
                entry_copy["error"] = own.reason
                entry_copy["ownership_error"] = own.reason
                if is_merged:
                    entry_copy["merge_order_unknown"] = True
                    entry_copy["detail"] = own.reason
                    mutated_merged.pop(ua_key, None)
                mutated_prs[ua_key] = entry_copy

    if mutated_prs is None:
        return issue
    guarded = dict(issue)
    guarded["prs"] = mutated_prs
    guarded["merged_prs"] = mutated_merged if mutated_merged is not None else dict(issue.get("merged_prs") or {})
    return guarded


def hydrate_issue_prs(
    forge: Any,
    issue: dict[str, Any],
    owner: str,
    *,
    pending_store: MergePendingStore | None = None,
    witness_store: MergeWitnessStore | None = None,
    write_log: WriteLogStore | None = None,
    verified_dup_cids: Iterable[int] | None = None,
    untrusted_void_cids: Iterable[int] | None = None,
    ignore_corrupt_log: bool = False,
) -> dict[str, Any]:
    """B1/B2: Assemble `prs` and `merged_prs` snapshot at command boundary and apply pending-merge drift guards.

    - Self-hydrated test doubles (`forge.self_hydrated_prs is True`, e.g. FakeForge) keep their snapshots,
      enforce unified PR ownership checks, and apply unresolved local pending-merge drift guards.
    - Non-self-hydrated adapters resolve bound `(repo, pr_id)` first, enforce unified PR ownership checks,
      skip stale superseded/failed attempts when checking merge attribution, refuse to guess on unbound
      multi-candidates or same-second timestamps, and never fabricate `(0, 1)` fallback ordering.
    """
    base_folded, excluded_cids = _resolve_hydration_fold(
        issue, owner, forge=forge, write_log=write_log,
        verified_dup_cids=verified_dup_cids, untrusted_void_cids=untrusted_void_cids,
        ignore_corrupt_log=ignore_corrupt_log,
    )
    if getattr(forge, "self_hydrated_prs", False) is True:
        checked_issue = _apply_self_hydrated_ownership_checks(issue, base_folded)
        return _apply_pending_merge_guards(
            forge, checked_issue, owner, pending_store=pending_store, write_log=write_log, base_folded=base_folded,
        )

    issue_ref = str(issue.get("ref") or f"{issue['repo']}#{issue['number']}")
    expected_base = resolve_expected_base_branch(issue)

    hydrated = dict(issue)
    prs: dict[str, dict[str, Any]] = {}
    merged_prs: dict[str, dict[str, Any]] = {}

    if base_folded.intake is None:
        hydrated["prs"] = prs
        hydrated["merged_prs"] = merged_prs
        return hydrated

    w_store = (
        witness_store
        if witness_store is not None
        else MergeWitnessStore(fallback_dir=resolve_compat_fallback_dir(forge=forge, write_log=write_log))
    )

    for unit_id in sorted(base_folded.unit_attempts.keys()):
        if not is_merge_unit(unit_id):
            continue
        latest_att = base_folded.effective_latest_attempt(unit_id)
        for attempt, att in sorted(base_folded.unit_attempts[unit_id].items()):
            ua_key = f"{unit_id}#{attempt}"
            is_active_latest = latest_att is not None and att.attempt == latest_att.attempt and att.merge_failure is None
            target_repo = resolve_target_repo(base_folded, unit_id, att)
            work_branch = (att.brief or {}).get("branch")
            if not work_branch:
                lineage_round, _, _ = compute_branch_lineage(base_folded, unit_id, attempt)
                work_branch = default_work_branch(issue, unit_id, lineage_round)
            bound_pr_id, bound_head = _latest_bound_merge_confirm(base_folded, att)

            pr_entry: dict[str, Any] | None = None
            if bound_pr_id:
                lookup_repo = extract_pr_repo(bound_pr_id) or target_repo
                pr_entry = forge.get_pr(issue_ref, ua_key, repo=lookup_repo, pr_id=bound_pr_id)
                if pr_entry is None and work_branch:
                    # Bound PR disappeared/replaced: fall back to branch lookup so cmd_merge detects replacement
                    pr_entry = forge.get_pr(
                        issue_ref, ua_key, repo=target_repo, branch=work_branch, base_branch=expected_base
                    )
            else:
                pr_entry = forge.get_pr(issue_ref, ua_key, repo=target_repo, branch=work_branch, base_branch=expected_base)
                if (
                    isinstance(pr_entry, dict) and not pr_entry.get("error") and work_branch
                    and hasattr(forge, "find_prs") and not getattr(forge, "_get_pr_checks_ambiguity", False)
                ):
                    all_cands = forge.find_prs(target_repo, head_branch=work_branch, base_branch=expected_base, state="all")
                    if len(all_cands) > 1:
                        pr_entry = {"error": AMBIGUOUS_PR_ERROR, "candidates": list(all_cands)}

            if not isinstance(pr_entry, dict):
                continue

            entry_copy = dict(pr_entry)
            merged_by_other = bool(entry_copy.get("merged_by")) and entry_copy.get("merged_by") != ua_key
            is_merged = (
                not entry_copy.get("error")
                and entry_copy.get("state") == "merged"
                and bool(entry_copy.get("merged"))
                and not merged_by_other
            )
            if not entry_copy.get("error") and not merged_by_other:
                own = verify_pr_ownership(
                    entry_copy,
                    issue=issue,
                    issue_ref=issue_ref,
                    folded=base_folded,
                    unit_id=unit_id,
                    attempt=attempt,
                    expected_repo=target_repo,
                    expected_head_branch=work_branch,
                    expected_base_branch=expected_base,
                    require_exact_head=is_merged,
                    expected_head=bound_head if is_merged else None,
                )
                if not own.ok:
                    entry_copy["error"] = own.reason
                    entry_copy["ownership_error"] = own.reason
                    if is_merged:
                        entry_copy["merge_order_unknown"] = True
                        entry_copy["detail"] = own.reason
            if (
                not entry_copy.get("error")
                and entry_copy.get("state") == "merged"
                and bool(entry_copy.get("merged"))
                and not merged_by_other
                and is_active_latest
            ):
                if bound_pr_id and bound_head and str(entry_copy.get("pr") or "") == bound_pr_id:
                    if str(entry_copy.get("head") or "") != bound_head:
                        entry_copy["merge_order_unknown"] = True
                        entry_copy["detail"] = (
                            f"{ua_key} 已合并 PR {bound_pr_id} 的 head {entry_copy.get('head')!r} "
                            f"与绑定确认 {bound_head!r} 不符，拿不准就停"
                        )
                if not entry_copy.get("merge_order_unknown"):
                    after_cid, unknown_reason = _derive_merge_order(
                        issue,
                        owner,
                        unit_id,
                        attempt,
                        ua_key,
                        entry_copy,
                        expected_base,
                        voided_ids=base_folded.voided_comment_ids | excluded_cids,
                        witness=w_store.load(issue_ref, ua_key),
                        expected_repo=target_repo,
                    )
                    if unknown_reason is not None or after_cid is None:
                        entry_copy["merge_order_unknown"] = True
                        entry_copy["detail"] = unknown_reason or f"{ua_key} 缺少可信合并顺序证据"
                    else:
                        merged_prs[ua_key] = {
                            "pr": str(entry_copy.get("pr") or ""),
                            "repo": str(entry_copy.get("repo") or target_repo),
                            "head": str(entry_copy.get("head") or ""),
                            "base_branch": str(entry_copy.get("base_branch") or expected_base),
                            "merged_at": entry_copy.get("merged_at"),
                            "after_comment_id": after_cid,
                        }
            prs[ua_key] = entry_copy

    hydrated["prs"] = prs
    hydrated["merged_prs"] = merged_prs
    return _apply_pending_merge_guards(
        forge,
        hydrated,
        owner,
        pending_store=pending_store,
        write_log=write_log,
        base_folded=base_folded,
    )


# ---------------------------------------------------------------------------
# B2 Pending Atomic Merge Store (<loop_home>/merge-pending/<hash>.json)
# ---------------------------------------------------------------------------

class MergePendingStore:
    """Atomic persistence for locked `(repo, pr_id, expected_head, expected_base_branch)` pending merges (B2)."""

    def __init__(self, *, fallback_dir: Path | None = None) -> None:
        self.fallback_dir = Path(fallback_dir) if fallback_dir is not None else None

    def path_for(self, issue_ref: str, ua_key: str) -> Path:
        canonical = f"{canonical_issue_lock_key(issue_ref)}:{ua_key.strip()}"
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
        return resolve_loop_storage_dir(fallback_dir=self.fallback_dir) / "merge-pending" / f"{digest}.json"

    def load(self, issue_ref: str, ua_key: str) -> dict[str, Any] | None:
        target = self.path_for(issue_ref, ua_key)
        if not target.is_file():
            return None
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValidationError(f"待决合并记录 {target} 已损坏，无法读取：{exc}") from exc
        if not isinstance(raw, dict):
            raise ValidationError(f"待决合并记录 {target} 格式非法")
        for req in ("repo", "pr_id", "expected_head", "expected_base_branch"):
            if not isinstance(raw.get(req), str) or not raw[req]:
                raise ValidationError(f"待决合并记录 {target} 缺少必填字段 {req}")
        return raw

    def save(
        self,
        issue_ref: str,
        ua_key: str,
        *,
        unit: str,
        attempt: int,
        repo: str,
        pr_id: str,
        expected_head: str,
        expected_base_branch: str,
        status: str,
        detail: str = "",
    ) -> dict[str, Any]:
        target = self.path_for(issue_ref, ua_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "issue": issue_ref,
            "unit_attempt": ua_key,
            "unit": unit,
            "attempt": attempt,
            "repo": repo,
            "pr_id": pr_id,
            "expected_head": expected_head,
            "expected_base_branch": expected_base_branch,
            "status": status,
            "detail": detail,
            "recorded_at": now_iso(),
        }
        atomic_write_json(
            target,
            payload,
            prefix=".merge-pending-",
            sort_keys=False,
            trailing_newline=True,
        )
        return payload

    def clear(self, issue_ref: str, ua_key: str) -> bool:
        target = self.path_for(issue_ref, ua_key)
        try:
            target.unlink()
            return True
        except FileNotFoundError:
            return False


class MergeWitnessStore:
    """Local-only causal merge witness store (`<loop_storage_dir>/merge-witness/<digest>.json`).

    Never written to ledger `refs`; read errors degrade to `None` so hydration/merge never crashes.
    """

    def __init__(self, *, fallback_dir: Path | None = None) -> None:
        self.fallback_dir = Path(fallback_dir) if fallback_dir is not None else None

    def path_for(self, issue_ref: str, ua_key: str) -> Path:
        canonical = f"{canonical_issue_lock_key(issue_ref)}:{ua_key.strip()}"
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
        return resolve_loop_storage_dir(fallback_dir=self.fallback_dir) / "merge-witness" / f"{digest}.json"

    def load(self, issue_ref: str, ua_key: str) -> dict[str, Any] | None:
        target = self.path_for(issue_ref, ua_key)
        try:
            if not target.is_file():
                return None
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict):
            return None
        for req in ("issue", "unit_attempt", "repo", "pr_id", "head", "base_branch"):
            if not isinstance(raw.get(req), str) or not raw[req]:
                return None
        cid = raw.get("confirm_cid")
        if isinstance(cid, bool) or not isinstance(cid, int) or cid <= 0:
            return None
        merged_at = raw.get("merged_at")
        if merged_at is not None and (not isinstance(merged_at, str) or not merged_at):
            return None
        if canonical_issue_lock_key(raw["issue"]) != canonical_issue_lock_key(issue_ref):
            return None
        if raw["unit_attempt"].strip() != ua_key.strip():
            return None
        return raw

    def save(
        self,
        issue_ref: str,
        ua_key: str,
        *,
        repo: str,
        pr_id: str,
        head: str,
        base_branch: str,
        confirm_cid: int,
        merged_at: str | None = None,
        recorded_at: str | None = None,
    ) -> dict[str, Any]:
        if isinstance(confirm_cid, bool) or not isinstance(confirm_cid, int) or confirm_cid <= 0:
            raise ValueError(f"confirm_cid must be a positive int, got {confirm_cid!r}")
        target = self.path_for(issue_ref, ua_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "issue": issue_ref,
            "unit_attempt": ua_key,
            "repo": repo,
            "pr_id": pr_id,
            "head": head,
            "base_branch": base_branch,
            "confirm_cid": confirm_cid,
            "merged_at": merged_at,
            "recorded_at": recorded_at or now_iso(),
        }
        atomic_write_json(
            target,
            payload,
            prefix=".merge-witness-",
            sort_keys=False,
            trailing_newline=True,
        )
        return payload

    def update_merged_at(
        self,
        issue_ref: str,
        ua_key: str,
        *,
        repo: str,
        pr_id: str,
        head: str,
        base_branch: str,
        merged_at: str,
    ) -> dict[str, Any] | None:
        existing = self.load(issue_ref, ua_key)
        if existing is None:
            return None
        if (
            existing["repo"] != repo
            or existing["pr_id"] != pr_id
            or existing["head"] != head
            or existing["base_branch"] != base_branch
        ):
            return None
        if existing.get("merged_at") == merged_at:
            return existing
        return self.save(
            issue_ref,
            ua_key,
            repo=repo,
            pr_id=pr_id,
            head=head,
            base_branch=base_branch,
            confirm_cid=int(existing["confirm_cid"]),
            merged_at=merged_at,
            recorded_at=str(existing.get("recorded_at") or "") or None,
        )

    def clear(self, issue_ref: str, ua_key: str) -> bool:
        target = self.path_for(issue_ref, ua_key)
        try:
            target.unlink()
            return True
        except FileNotFoundError:
            return False


# ---------------------------------------------------------------------------
# Opus Note 12 / B7: Fault-tolerant obsolete open PR cleanup on new lineage
# ---------------------------------------------------------------------------

def _known_pr_id_for_attempt(folded: FoldedIssue, unit_id: str, att: UnitAttempt) -> str | None:
    """Return known repo-qualified or legacy PR id bound to `att` (confirm > merged_prs > merge ask)."""
    bound_pr, _ = _latest_bound_merge_confirm(folded, att)
    if bound_pr:
        return bound_pr
    ua_key = f"{unit_id}#{att.attempt}"
    merged_info = folded.merged_prs.get(ua_key)
    if isinstance(merged_info, dict) and merged_info.get("pr"):
        return str(merged_info["pr"])
    ask_cands: list[tuple[int, str]] = []
    for ask_rec in att.merge_asks.values():
        if isinstance(ask_rec, dict) and ask_rec.get("pr"):
            cid = folded.comment_id_by_key.get(ask_rec["key"], -1)
            ask_cands.append((cid, str(ask_rec["pr"])))
    if ask_cands:
        ask_cands.sort(key=lambda item: item[0])
        return ask_cands[-1][1]
    return None


def _collect_merged_pr_identities(issue: dict[str, Any], folded: FoldedIssue) -> set[tuple[str, str]]:
    """Collect normalized `(repo, pr_id)` identities of all merged PRs on `issue` for unconditional protection."""
    default_repo = str(issue.get("repo") or "")
    merged_ids: set[tuple[str, str]] = set()
    for src in (folded.merged_prs, issue.get("merged_prs") or {}):
        if not isinstance(src, dict):
            continue
        for info in src.values():
            if not isinstance(info, dict) or not info.get("pr"):
                continue
            pr_id = str(info["pr"])
            repo = str(info.get("repo") or extract_pr_repo(pr_id) or default_repo)
            merged_ids.add(pr_identity(repo, pr_id))
    for entry in (issue.get("prs") or {}).values():
        if not isinstance(entry, dict) or not entry.get("pr"):
            continue
        if entry.get("state") == "merged" or entry.get("merged") is True:
            pr_id = str(entry["pr"])
            repo = str(entry.get("repo") or extract_pr_repo(pr_id) or default_repo)
            merged_ids.add(pr_identity(repo, pr_id))
    return merged_ids


def emit_obsolete_pr_warnings(warnings: list[dict[str, Any]], *, label: str = "关闭废弃旧 PR 告警") -> None:
    """Print standardized non-fatal obsolete PR cleanup warnings to stderr."""
    for warn in warnings:
        issue_tag = f"{warn.get('issue')} " if warn.get("issue") else ""
        print(
            f"WARNING: {label}（{issue_tag}{warn.get('stage')} / {warn.get('unit_attempt')}）："
            f"{warn.get('error')}；恢复：{warn.get('recovery')}",
            file=sys.stderr,
        )


def cleanup_obsolete_prs_for_unit(
    forge: Any,
    issue: dict[str, Any],
    folded: FoldedIssue,
    unit_id: str,
    *,
    current_attempt: int,
    current_branch: str,
    reason: str,
    protected_pr_ids: set[tuple[str, str]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Opus Note 12 / B7: Scan superseded attempts (< `current_attempt`) in reverse order and close obsolete open PRs.

    - Passes `expected_base_branch` and bound `known_pr_id` to narrow lookup.
    - Preserves the current branch, merged PRs, and protected PRs.
    - Deduplicates by repo-qualified `(repo, pr_id)` across superseded attempts.
    - Surfaces lookup errors, ambiguous multi-PR sentinels (`stage="ambiguous_lookup"`), and close errors as
      per-target warnings without raising so callers stay fault-tolerant (`rc=0`).
    """
    issue_ref = folded.ref
    expected_base = resolve_expected_base_branch(issue)
    merged_ids = _collect_merged_pr_identities(issue, folded)
    protected = set(protected_pr_ids or ())
    seen_pr_ids: set[tuple[str, str]] = set()
    closed_prs: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    recovery_cmd = f"loop sync --issue {issue_ref} --cleanup-obsolete-prs"

    atts = folded.unit_attempts.get(unit_id) or {}
    for old_num in sorted((a for a in atts.keys() if a < current_attempt), reverse=True):
        old_att = atts[old_num]
        ua_key = f"{unit_id}#{old_num}"
        old_branch = str((old_att.brief or {}).get("branch") or "")
        if old_branch and old_branch == current_branch:
            continue

        target_repo = resolve_target_repo(folded, unit_id, old_att)
        known_pr_id = _known_pr_id_for_attempt(folded, unit_id, old_att)
        lookup_repo = (extract_pr_repo(known_pr_id) if known_pr_id else "") or target_repo

        try:
            pr = forge.get_pr(
                issue_ref,
                ua_key,
                repo=lookup_repo,
                branch=old_branch or None,
                base_branch=expected_base,
                pr_id=known_pr_id,
            )
            if pr is None and known_pr_id is not None and old_branch:
                pr = forge.get_pr(
                    issue_ref,
                    ua_key,
                    repo=target_repo,
                    branch=old_branch,
                    base_branch=expected_base,
                )
        except ForgeError as exc:
            warnings.append(
                {
                    "issue": issue_ref,
                    "stage": "lookup",
                    "unit_attempt": ua_key,
                    "repo": lookup_repo,
                    "branch": old_branch,
                    "pr": known_pr_id or "",
                    "error": str(exc),
                    "recovery": recovery_cmd,
                }
            )
            continue

        if not isinstance(pr, dict):
            continue

        if pr.get("error"):
            cands = [
                {
                    "pr": c.get("pr"),
                    "repo": c.get("repo"),
                    "state": c.get("state"),
                    "head_branch": c.get("head_branch"),
                    "base_branch": c.get("base_branch"),
                }
                for c in (pr.get("candidates") or [])
                if isinstance(c, dict)
            ]
            warnings.append(
                {
                    "issue": issue_ref,
                    "stage": "ambiguous_lookup",
                    "unit_attempt": ua_key,
                    "repo": lookup_repo,
                    "branch": old_branch,
                    "error": str(pr["error"]),
                    "candidates": cands,
                    "recovery": f"请人工消歧或手动关闭废弃 PR，消歧后可运行 `{recovery_cmd}`",
                }
            )
            continue

        pr_base = str(pr.get("base_branch") or "")
        if pr_base:
            if pr_base != expected_base:
                continue
        elif getattr(forge, "self_hydrated_prs", False) is not True:
            continue

        resolved_pr_id = str(pr.get("pr") or known_pr_id or "")
        pr_repo = str(pr.get("repo") or extract_pr_repo(resolved_pr_id) or target_repo)
        pid_key = pr_identity(pr_repo, resolved_pr_id) if resolved_pr_id else None
        if pid_key is not None:
            if pid_key in seen_pr_ids:
                continue
            seen_pr_ids.add(pid_key)
            if pid_key in protected:
                continue
            if pid_key in merged_ids:
                continue

        if pr.get("state") == "merged" or pr.get("merged") is True:
            continue
        if pr.get("state") != "open":
            continue

        own = verify_pr_ownership(
            pr,
            issue=issue,
            issue_ref=issue_ref,
            folded=folded,
            unit_id=unit_id,
            attempt=old_num,
            expected_repo=target_repo,
            expected_head_branch=old_branch or None,
            expected_base_branch=expected_base,
            require_exact_head=False,
        )
        if not own.ok:
            warnings.append(
                {
                    "issue": issue_ref,
                    "stage": "ownership_mismatch",
                    "unit_attempt": ua_key,
                    "repo": pr_repo,
                    "branch": old_branch,
                    "pr": resolved_pr_id,
                    "error": own.reason,
                    "recovery": f"请核对 PR 归属；如确属本需求请在 PR 正文补一行 `{provenance_line(issue_ref)}` 后再运行 `{recovery_cmd}`",
                }
            )
            continue

        try:
            close_res = forge.close_pr(
                issue_ref,
                ua_key,
                repo=pr_repo,
                pr_id=resolved_pr_id or None,
                branch=old_branch or None,
                reason=reason,
            )
        except ForgeError as exc:
            warnings.append(
                {
                    "issue": issue_ref,
                    "stage": "close",
                    "unit_attempt": ua_key,
                    "repo": pr_repo,
                    "branch": old_branch,
                    "pr": resolved_pr_id,
                    "error": str(exc),
                    "recovery": recovery_cmd,
                }
            )
            continue

        if close_res.closed:
            closed_prs.append(
                {
                    "issue": issue_ref,
                    "unit_attempt": ua_key,
                    "repo": close_res.repo or pr_repo,
                    "pr": close_res.pr_id or resolved_pr_id,
                    "branch": old_branch,
                }
            )

    return closed_prs, warnings


def cleanup_obsolete_prs_for_issue(
    forge: Any,
    issue: dict[str, Any],
    folded: FoldedIssue,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Idempotently clean up obsolete open PRs across all merge units that switched to a new lineage."""
    all_closed: list[dict[str, Any]] = []
    all_warnings: list[dict[str, Any]] = []
    expected_base = resolve_expected_base_branch(issue)

    for unit_id in sorted(folded.unit_attempts.keys()):
        if not is_merge_unit(unit_id):
            continue
        atts = folded.unit_attempts[unit_id]
        latest_new_att: int | None = None
        for att_num in sorted(atts.keys()):
            if atts[att_num].brief is None:
                continue
            _, should_carry, prev_num = compute_branch_lineage(folded, unit_id, att_num)
            if not should_carry and prev_num is not None:
                latest_new_att = att_num
        if latest_new_att is None:
            continue

        cur_branch = str((atts[latest_new_att].brief or {}).get("branch") or "")
        # Protect any PR already associated with the active lineage (>= latest_new_att)
        protected_ids: set[tuple[str, str]] = set()
        for active_num in sorted(a for a in atts.keys() if a >= latest_new_att):
            active_att = atts[active_num]
            active_repo = resolve_target_repo(folded, unit_id, active_att)
            active_branch = str((active_att.brief or {}).get("branch") or "")
            active_known = _known_pr_id_for_attempt(folded, unit_id, active_att)
            if active_known:
                protected_ids.add(pr_identity(extract_pr_repo(active_known) or active_repo, active_known))
            try:
                active_pr = forge.get_pr(
                    folded.ref,
                    f"{unit_id}#{active_num}",
                    repo=active_repo,
                    branch=active_branch or None,
                    base_branch=expected_base,
                    pr_id=active_known,
                )
            except ForgeError:
                active_pr = None
            if isinstance(active_pr, dict) and not active_pr.get("error") and active_pr.get("pr"):
                ap_id = str(active_pr["pr"])
                ap_repo = str(active_pr.get("repo") or extract_pr_repo(ap_id) or active_repo)
                protected_ids.add(pr_identity(ap_repo, ap_id))

        closed_u, warns_u = cleanup_obsolete_prs_for_unit(
            forge,
            issue,
            folded,
            unit_id,
            current_attempt=latest_new_att,
            current_branch=cur_branch,
            reason=f"补偿清理 {unit_id}#{latest_new_att}（分支 {cur_branch}）之前的废弃旧血统开放 PR",
            protected_pr_ids=protected_ids,
        )
        all_closed.extend(closed_u)
        all_warnings.extend(warns_u)

    return all_closed, all_warnings
