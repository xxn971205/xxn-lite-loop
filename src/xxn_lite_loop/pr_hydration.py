"""Command-boundary PR/merge snapshot hydration (B1) and pending atomic merge store (B2)."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .baseline_integrity import collect_issue_anchors, collect_known_merged_prs_by_repo
from .baseline_probe import _clean_sha, _is_full_sha40, _parse_iso_tz
from .engine.policies import prior_landed_repairs
from .engine.state import resolve_expected_base_branch
from .engine import (
    FoldedIssue,
    UnitAttempt,
    compute_branch_lineage,
    default_work_branch,
    fold_issue,
    is_merge_unit,
    is_valid_issue_baseline_branch,
    latest_valid_mainline_confirm,
    mainline_confirm_context,
    requires_mainline_landing,
)
from .file_locks import atomic_write_json, resolve_compat_fallback_dir
from .forge import AMBIGUOUS_PR_ERROR, ForgeError, extract_pr_repo, is_full_commit_sha, now_iso, pr_identity
from .forge_http import run_readonly_bounded
from .pr_ownership import _is_fork_pr, provenance_line, resolve_unit_target_repo, verify_pr_ownership
from .schema import (
    MERGE_ASK_KEY_RE,
    MERGE_AUTO_CONFIRM_KEY_RE,
    ValidationError,
    is_fix_batch_unit,
    is_valid_mainline_targets,
)
from .schema_core import parse_comment_record_readonly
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
        c.get("author") == owner and isinstance(r := parse_comment_record_readonly(c), dict) and r.get("kind") == "void"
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


def check_test_ancestry(
    forge: Any, folded: FoldedIssue, repo: str, baseline: str, *, head: str = "", branch: str = "",
) -> None:
    test = folded.repo_track(repo).get("test_branch")
    if not test or forge.get_branch_head(repo, test) is None:
        return
    candidate = forge.get_branch_head(repo, branch) if branch else head
    if not is_full_commit_sha(candidate):
        raise ValidationError(f"仓库 {repo} 无法核实候选提交，不能排除测试分支 {test} 污染")
    proof = forge.inspect_unmerged_default_branch_ancestor(
        repo, head_sha=candidate, base_branch=baseline,
        upstream_branches=(test,), accepted_branches=folded.upstream_branches(repo),
    )
    if proof.get("status") == "confirmed":
        raise ValidationError(f"仓库 {repo} 含测试分支 {test} 独有祖先 {proof['ancestor_sha']}，拒绝交付")
    if proof.get("status") != "absent":
        raise ValidationError(f"仓库 {repo} 无法核实与测试分支 {test} 的共同祖先，拒绝交付")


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


def _latest_bound_merge_confirm_with_cid(
    folded: FoldedIssue,
    att: UnitAttempt,
) -> tuple[int, str | None, str | None]:
    """Return `(confirm_cid, pr_id, head)` from the latest approved merge confirmation for `att`."""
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
        return -1, None, None
    candidates.sort(key=lambda item: item[0])
    cid, pr_id, head = candidates[-1]
    return cid, pr_id, head


def _latest_bound_merge_confirm(
    folded: FoldedIssue,
    att: UnitAttempt,
) -> tuple[str | None, str | None]:
    """Return `(pr_id, head)` from the latest approved merge confirmation for `att`, if any."""
    _, pr_id, head = _latest_bound_merge_confirm_with_cid(folded, att)
    return pr_id, head


def _is_merge_confirm_key_for_attempt(key: str, ua_key: str) -> bool:
    if key.startswith(f"confirm:ask:合并进基线:{ua_key}:") or key.startswith(
        f"confirm:自动:合并进基线:{ua_key}:"
    ):
        return True
    if key.startswith("confirm:ask:合并进基线:"):
        m_ask = MERGE_ASK_KEY_RE.match(key[len("confirm:") :])
        if m_ask and m_ask.group(1) == ua_key:
            return True
    m = MERGE_AUTO_CONFIRM_KEY_RE.match(key)
    return bool(m and m.group(1) == ua_key)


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
    if kind == "confirm" and _is_merge_confirm_key_for_attempt(key, ua_key):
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
    if not _is_merge_confirm_key_for_attempt(key, ua_key):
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
        parsed = parse_comment_record_readonly(c) if c.get("author") == owner else None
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
        store = MergePendingStore(fallback_dir=resolve_compat_fallback_dir(forge=forge, write_log=write_log))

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

    # PR 3B: Also scan `mainline:<repo>` pending merge records so `loop next` and `loop close`
    # cannot bypass unresolved mainline merge recovery.
    main_repo = str(issue.get("repo") or issue_ref.rsplit("#", 1)[0])
    candidate_repos: set[str] = {main_repo} if main_repo else set()
    if isinstance(base_folded.plan, dict):
        for st in base_folded.plan.get("stages") or []:
            if isinstance(st, dict) and isinstance(st.get("repo"), str) and st["repo"].strip():
                candidate_repos.add(st["repo"].strip())
    for raw_info in (issue.get("merged_prs") or {}).values():
        if isinstance(raw_info, dict) and isinstance(raw_info.get("repo"), str) and raw_info["repo"].strip():
            candidate_repos.add(raw_info["repo"].strip())
    for uid in base_folded.unit_attempts:
        att = base_folded.effective_latest_attempt(uid)
        if att is not None and isinstance(att.brief, dict):
            br_repo = att.brief.get("repo")
            if isinstance(br_repo, str) and br_repo.strip():
                candidate_repos.add(br_repo.strip())
    has_ml_confirm = latest_valid_mainline_confirm(base_folded) is not None
    for cand_repo in sorted(candidate_repos):
        ml_key = f"mainline:{cand_repo}"
        if not has_ml_confirm and not store.path_for(issue_ref, ml_key).is_file():
            continue
        ml_pending = store.load(issue_ref, ml_key)
        if ml_pending is None:
            continue
        if mutated_prs is None:
            mutated_prs = {k: dict(v) if isinstance(v, dict) else v for k, v in (issue.get("prs") or {}).items()}
        p_pr = str(ml_pending.get("pr_id") or "")
        p_phase = str(ml_pending.get("phase") or ml_pending.get("status") or "prepared")
        mutated_prs[ml_key] = {
            "pr": p_pr,
            "repo": str(ml_pending.get("repo") or cand_repo),
            "merge_order_unknown": True,
            "pending_phase": p_phase,
            "detail": (
                f"存在未决主干合并记录（{cand_repo} / {p_pr} / phase={p_phase}），"
                f"请先执行 `loop merge --mainline --issue {issue_ref} --repo {cand_repo} --pr {p_pr}` 恢复"
            ),
        }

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


def _resolve_stage_landed_and_tip(
    entry: Mapping[str, Any] | None,
    witness: Mapping[str, Any] | None,
) -> tuple[str | None, str | None]:
    """Resolve `(landed_sha, baseline_tip_sha)` for a merged stage PR from platform payload and local witness."""
    landed = ""
    tip = ""
    if isinstance(entry, Mapping):
        landed = _clean_sha(entry.get("landed_sha"))
        if not landed:
            if entry.get("squash") is True:
                landed = _clean_sha(entry.get("squash_commit_sha"))
            if not landed:
                landed = _clean_sha(entry.get("squash_commit_sha") or entry.get("merge_commit_sha"))
        tip = _clean_sha(entry.get("baseline_tip_sha"))
    if isinstance(witness, Mapping):
        if not landed:
            landed = _clean_sha(witness.get("landed_sha"))
        if not tip:
            tip = _clean_sha(witness.get("baseline_tip_sha"))
    # A source head alone cannot distinguish fast-forward from squash, rebase or merge.
    # Only the platform or a merge witness can establish the revision to verify.
    if not tip and isinstance(entry, Mapping):
        tip = _clean_sha(entry.get("merge_commit_sha") or entry.get("squash_commit_sha")) or landed
    return (landed or None), (tip or None)


class MainlineLandingObservationStore:
    """Local causal pre-close observation store (`<loop_storage_dir>/merge-witness/ml-obs-<digest>.json`).

    Persists pre-close verified mainline landing observations (both Path 1 PR same-second causal proof
    and Path 2 manual `direct_ancestry` observation) strictly BEFORE writing `close:完成`, so post-close
    hydration and `indep_checker` retain the pre-close comment boundary without mutating read-only queries.
    """

    def __init__(self, *, fallback_dir: Path | None = None) -> None:
        self.fallback_dir = Path(fallback_dir) if fallback_dir is not None else None

    def path_for(self, issue_ref: str, repo: str) -> Path:
        canonical = f"mainline-obs:{canonical_issue_lock_key(issue_ref)}:{repo.strip()}"
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
        return resolve_loop_storage_dir(fallback_dir=self.fallback_dir) / "merge-witness" / f"ml-obs-{digest}.json"

    def load(self, issue_ref: str, repo: str) -> dict[str, Any] | None:
        target = self.path_for(issue_ref, repo)
        try:
            if not target.is_file():
                return None
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict):
            return None
        if canonical_issue_lock_key(str(raw.get("issue") or "")) != canonical_issue_lock_key(issue_ref):
            return None
        if str(raw.get("repo") or "").strip() != repo.strip():
            return None
        obs_cid = raw.get("observed_after_comment_id")
        if isinstance(obs_cid, bool) or not isinstance(obs_cid, int) or obs_cid < 0:
            return None
        kind = str(raw.get("kind") or "")
        if kind not in {"pr", "direct_ancestry"}:
            return None
        return raw

    def save_if_absent(self, issue_ref: str, repo: str, payload: dict[str, Any]) -> dict[str, Any]:
        existing = self.load(issue_ref, repo)
        if existing is not None:
            if existing.get("kind") == payload.get("kind") and existing.get("baseline_branch") == payload.get("baseline_branch"):
                if payload.get("kind") == "direct_ancestry" and existing.get("baseline_tip") == payload.get("baseline_tip"):
                    return existing
                if (
                    payload.get("kind") == "pr"
                    and existing.get("pr_id") == payload.get("pr_id")
                    and existing.get("head") == payload.get("head")
                    and existing.get("landed_sha") == payload.get("landed_sha")
                ):
                    return existing
        target = self.path_for(issue_ref, repo)
        target.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "issue": issue_ref,
            "repo": repo,
            "recorded_at": now_iso(),
            **payload,
        }
        atomic_write_json(
            target,
            record,
            prefix=".ml-obs-",
            sort_keys=False,
            trailing_newline=True,
        )
        return record


def record_pre_close_mainline_observations(
    issue: Mapping[str, Any],
    folded: FoldedIssue,
    *,
    forge: Any | None = None,
    write_log: WriteLogStore | None = None,
    fallback_dir: Path | None = None,
) -> None:
    """Persist causal pre-close mainline observations (and clear 1s boundary for real-clock PR merges)."""
    if folded.close is not None:
        return
    ms = issue.get("mainline_status")
    ev_map = issue.get("mainline_evidence")
    if not isinstance(ms, Mapping) or ms.get("verified") is not True or ms.get("legacy_exempt") is True:
        return
    if not isinstance(ev_map, Mapping):
        return
    issue_ref = str(issue.get("ref") or folded.ref)
    resolved_fb = fallback_dir if fallback_dir is not None else resolve_compat_fallback_dir(forge=forge, write_log=write_log)
    obs_store = MainlineLandingObservationStore(fallback_dir=resolved_fb)
    max_cid = max(
        (
            int(c["id"])
            for c in (issue.get("comments") or [])
            if isinstance(c, Mapping) and isinstance(c.get("id"), int) and not isinstance(c.get("id"), bool)
        ),
        default=0,
    )
    repos_st = ms.get("repos") if isinstance(ms.get("repos"), Mapping) else {}
    max_pr_merged_sec: int | None = None

    for repo, raw_ev in ev_map.items():
        if not isinstance(repo, str) or not isinstance(raw_ev, Mapping):
            continue
        r_st = repos_st.get(repo) if isinstance(repos_st.get(repo), Mapping) else {}
        if r_st.get("verified") is not True:
            continue
        method = r_st.get("method")
        baseline_branch = str(raw_ev.get("baseline_branch") or "")
        if method == "direct_ancestry":
            direct = raw_ev.get("direct_ancestry")
            if isinstance(direct, Mapping):
                obs_cid = direct.get("observed_after_comment_id")
                eff_cid = obs_cid if (isinstance(obs_cid, int) and not isinstance(obs_cid, bool)) else max_cid
                obs_store.save_if_absent(
                    issue_ref,
                    repo,
                    {
                        "kind": "direct_ancestry",
                        "baseline_branch": baseline_branch,
                        "baseline_tip": str(direct.get("baseline_tip") or raw_ev.get("baseline_tip") or ""),
                        "anchor_sha": str(raw_ev.get("anchor_sha") or ""),
                        "observed_after_comment_id": eff_cid,
                    },
                )
        elif method == "pr":
            v_pr_id = str(r_st.get("verified_pr") or "")
            matched_pr = next(
                (p for p in (raw_ev.get("prs") or []) if isinstance(p, Mapping) and str(p.get("pr") or "") == v_pr_id),
                None,
            )
            if isinstance(matched_pr, Mapping):
                m_at = matched_pr.get("merged_at")
                m_dt = _parse_iso_tz(m_at)
                if m_dt is not None:
                    m_sec = int(m_dt.timestamp())
                    if max_pr_merged_sec is None or m_sec > max_pr_merged_sec:
                        max_pr_merged_sec = m_sec
                pr_after = matched_pr.get("after_comment_id")
                eff_cid = pr_after if (isinstance(pr_after, int) and not isinstance(pr_after, bool)) else max_cid
                obs_store.save_if_absent(
                    issue_ref,
                    repo,
                    {
                        "kind": "pr",
                        "baseline_branch": baseline_branch,
                        "pr_id": v_pr_id,
                        "head": str(matched_pr.get("head") or ""),
                        "landed_sha": str(matched_pr.get("landed_sha") or ""),
                        "merged_at": str(m_at or ""),
                        "observed_after_comment_id": eff_cid,
                    },
                )

    # Clear the 1-second boundary on real forges when wall-clock matches `pr.merged_at` so remote comment timestamps stay strictly later.
    if max_pr_merged_sec is not None and not getattr(forge, "self_hydrated_prs", False):
        now_s = time.time()
        delta = (max_pr_merged_sec + 1.05) - now_s
        if 0.0 < delta <= 2.5:
            time.sleep(delta)


def _derive_mainline_pr_after_comment_id(
    issue: Mapping[str, Any],
    owner: str,
    pr_entry: Mapping[str, Any],
    *,
    voided_ids: set[int] | None = None,
    witness: Mapping[str, Any] | None = None,
    observation: Mapping[str, Any] | None = None,
) -> int | None:
    explicit_after = pr_entry.get("after_comment_id")
    if isinstance(explicit_after, int) and not isinstance(explicit_after, bool):
        return explicit_after
    merged_ts = _parse_iso_with_precision(pr_entry.get("merged_at"))
    if merged_ts is None:
        return None
    skip_voided = voided_ids or set()
    strictly_before_cid = 0
    same_second_confirm_cid: int | None = None
    same_second_close_cids: list[int] = []
    w_cid = witness.get("confirm_cid") if isinstance(witness, Mapping) else None
    w_cid_int = w_cid if (isinstance(w_cid, int) and not isinstance(w_cid, bool) and w_cid > 0) else None

    for c in issue.get("comments", []):
        cid = c.get("id")
        if not isinstance(cid, int) or isinstance(cid, bool) or cid in skip_voided:
            continue
        parsed = parse_comment_record_readonly(c) if c.get("author") == owner else None
        raw_ts = c.get("created_at") or (parsed.get("at") if isinstance(parsed, dict) else None)
        c_ts = _parse_iso_with_precision(raw_ts)
        if c_ts is None:
            if isinstance(parsed, dict) and parsed.get("kind") == "close":
                return None
            continue
        if _timestamps_same_second_ambiguous(c_ts, merged_ts):
            if isinstance(parsed, dict) and parsed.get("kind") == "close":
                same_second_close_cids.append(cid)
                continue
            if w_cid_int is not None and cid == w_cid_int and isinstance(parsed, dict) and parsed.get("kind") == "confirm":
                same_second_confirm_cid = cid
            continue
        if c_ts[0] < merged_ts[0] and cid > strictly_before_cid:
            strictly_before_cid = cid

    if same_second_close_cids:
        # Same-second with `close`: only resolvable with a matching local pre-close causal observation.
        if (
            isinstance(observation, Mapping)
            and observation.get("kind") == "pr"
            and str(observation.get("pr_id") or "") == str(pr_entry.get("pr") or "")
            and str(observation.get("head") or "") == str(pr_entry.get("head") or "")
            and str(observation.get("landed_sha") or "") == str(pr_entry.get("landed_sha") or "")
            and str(observation.get("merged_at") or "") == str(pr_entry.get("merged_at") or "")
        ):
            obs_cid = observation.get("observed_after_comment_id")
            if (
                isinstance(obs_cid, int)
                and not isinstance(obs_cid, bool)
                and all(obs_cid < close_cid for close_cid in same_second_close_cids)
            ):
                base = max(strictly_before_cid, obs_cid)
                if same_second_confirm_cid is not None and all(same_second_confirm_cid < close_cid for close_cid in same_second_close_cids):
                    base = max(base, same_second_confirm_cid)
                return base
        return None

    if same_second_confirm_cid is not None:
        return max(strictly_before_cid, same_second_confirm_cid)
    return strictly_before_cid


def _enrich_self_hydrated_merged_prs(
    issue: dict[str, Any],
    base_folded: FoldedIssue,
    w_store: MergeWitnessStore,
) -> dict[str, Any]:
    raw_merged = issue.get("merged_prs")
    if not isinstance(raw_merged, dict) or not raw_merged:
        return issue
    raw_prs = issue.get("prs") if isinstance(issue.get("prs"), dict) else {}
    issue_ref = str(issue.get("ref") or f"{issue['repo']}#{issue['number']}")
    mutated: dict[str, Any] | None = None
    for ua_key, info in raw_merged.items():
        if not isinstance(info, dict):
            continue
        if info.get("landed_sha") and info.get("baseline_tip_sha"):
            continue
        pr_entry = raw_prs.get(ua_key) if isinstance(raw_prs.get(ua_key), dict) else None
        witness = w_store.load(issue_ref, str(ua_key))
        merged_view = {**(pr_entry or {}), **info}
        landed, tip = _resolve_stage_landed_and_tip(merged_view, witness)
        if (landed and not info.get("landed_sha")) or (tip and not info.get("baseline_tip_sha")):
            if mutated is None:
                mutated = {k: dict(v) if isinstance(v, dict) else v for k, v in raw_merged.items()}
            copy_info = dict(mutated[ua_key])
            if landed and not copy_info.get("landed_sha"):
                copy_info["landed_sha"] = landed
            if tip and not copy_info.get("baseline_tip_sha"):
                copy_info["baseline_tip_sha"] = tip
            mutated[ua_key] = copy_info
    if mutated is None:
        return issue
    out = dict(issue)
    out["merged_prs"] = mutated
    return out


def _resolve_locked_mainline_target(
    folded: FoldedIssue,
    repo: str,
    *,
    issue_ref: str,
    w_store: MergeWitnessStore,
    voided_all: set[int],
    max_stage_merge_cid: int,
) -> tuple[str | None, str | None]:
    """Resolve authorized `(locked_base, locked_head)` for `repo` from mainline confirm targets or local witness."""
    accepted = latest_valid_mainline_confirm(folded)
    if accepted is None:
        return None, None
    ask_rec, conf_rec = accepted
    ask_targets = ask_rec.get("targets")
    conf_targets = conf_rec.get("targets")
    if ask_targets is not None:
        if not is_valid_mainline_targets(ask_targets):
            return None, None
        if conf_rec.get("delegate_merge") is True:
            if not is_valid_mainline_targets(conf_targets) or conf_targets != ask_targets:
                return None, None
        elif conf_targets is not None:
            if not is_valid_mainline_targets(conf_targets) or conf_targets != ask_targets:
                return None, None
        repo_spec = ask_targets.get(repo)
        if isinstance(repo_spec, Mapping):
            lb = str(repo_spec.get("base_branch") or "").strip()
            lh = _clean_sha(repo_spec.get("head"))
            if lb and _is_full_sha40(lh):
                return lb, lh
        return None, None
    if conf_targets is not None:
        return None, None

    # Fallback: unvoided local MergeWitnessStore (`mainline:<repo>`) strictly bound to the latest valid mainline confirm.
    conf_cid = folded.comment_id_by_key.get(str(conf_rec.get("key") or ""), -1)
    ml_witness = w_store.load(issue_ref, f"mainline:{repo}")
    if not isinstance(ml_witness, Mapping):
        return None, None
    w_issue = str(ml_witness.get("issue") or "")
    if not w_issue or canonical_issue_lock_key(w_issue) != canonical_issue_lock_key(issue_ref):
        return None, None
    if str(ml_witness.get("repo") or "") != repo or str(ml_witness.get("unit_attempt") or "") != f"mainline:{repo}":
        return None, None
    w_cid = ml_witness.get("confirm_cid")
    if isinstance(w_cid, bool) or not isinstance(w_cid, int) or w_cid <= 0 or w_cid in voided_all:
        return None, None
    if w_cid != conf_cid or w_cid <= max_stage_merge_cid:
        return None, None
    ctx = mainline_confirm_context(folded)
    if ctx is not None and w_cid <= ctx[1]:
        return None, None
    w_ckey = ml_witness.get("confirm_key")
    if isinstance(w_ckey, str) and w_ckey and str(conf_rec.get("key") or "") != w_ckey:
        return None, None

    w_base = str(ml_witness.get("base_branch") or "").strip()
    w_exp_base = str(ml_witness.get("expected_base_branch") or "").strip()
    if w_exp_base and w_exp_base != w_base:
        return None, None
    w_head = _clean_sha(ml_witness.get("head"))
    w_exp_head = _clean_sha(ml_witness.get("expected_head"))
    if w_exp_head and w_exp_head.lower() != w_head.lower():
        return None, None
    if w_base and _is_full_sha40(w_head):
        return w_base, w_head
    return None, None


def _verify_sync_chain_to_stage_tip(
    sync_merges: Any,
    locked_head: str,
    stage_baseline_tip: str,
) -> bool:
    """Verify `locked_head` walks strictly via verified forward-sync first-parent hops back to `stage_baseline_tip`."""
    if not isinstance(sync_merges, Mapping) or not _is_full_sha40(locked_head) or not _is_full_sha40(stage_baseline_tip):
        return False
    norm_merges = {str(k).lower(): v for k, v in sync_merges.items() if isinstance(v, Mapping)}
    cur = locked_head.lower()
    target = stage_baseline_tip.lower()
    if cur == target:
        return False
    visited: set[str] = set()
    hops = 0
    while cur != target:
        if cur in visited or hops >= 256:
            return False
        visited.add(cur)
        edge = norm_merges.get(cur)
        if not isinstance(edge, Mapping):
            return False
        p1 = _clean_sha(edge.get("first_parent")).lower()
        if not _is_full_sha40(p1):
            return False
        cur = p1
        hops += 1
    return hops >= 1


def _mainline_merge_probe(
    forge: Any, issue_ref: str, repo: str, baseline: str, default_branch: str, tip: str,
) -> dict[str, Any] | None:
    def matches(pr: Mapping[str, Any]) -> bool:
        return (
            pr.get("repo") == repo and pr.get("same_repo", True) is True
            and not _is_fork_pr(pr, repo, case_insensitive_repo=False)
            and pr.get("state") == "open" and not pr.get("merged")
            and pr.get("head_branch") == baseline and pr.get("base_branch") == default_branch
            and pr.get("head") == tip and extract_pr_repo(pr.get("pr") or "") == repo
        )

    try:
        prs = forge.find_prs(repo, head_branch=baseline, base_branch=default_branch, state="open")
        candidates = [pr["pr"] for pr in prs if matches(pr)]
        if len(candidates) != 1:
            return None
        detail = forge.get_pr(issue_ref, f"mainline:{repo}", repo=repo, branch=baseline,
                              base_branch=default_branch, pr_id=candidates[0])
    except ForgeError:
        return None
    if not detail or detail.get("pr") != candidates[0] or not matches(detail):
        return None
    state = detail.get("merge_state")
    if state not in ("clean", "behind", "conflict"):
        state = "unknown"
    files = (detail.get("conflict_files") or []) if state == "conflict" else []
    return {"merge_state": state, "conflict_files": files, "head": tip, "pr": candidates[0]}


def _hydrate_mainline_landing(
    forge: Any,
    issue: dict[str, Any],
    owner: str,
    *,
    folded: FoldedIssue,
    excluded_cids: set[int],
    w_store: MergeWitnessStore,
    write_log: WriteLogStore | None = None,
    force_mainline_check: bool = False,
) -> dict[str, Any]:
    """Unified D1-A mainline landing hydration for BOTH self-hydrated and real adapters (PR 3A)."""
    if folded.intake is None or not requires_mainline_landing(folded):
        return issue
    # Historical receipt replay depends on PR state, which hydration can change.
    if any(issue.get(k) != folded.issue.get(k) for k in ("prs", "merged_prs")):
        folded, _ = _resolve_hydration_fold(
            issue, owner, verified_dup_cids=excluded_cids, untrusted_void_cids=(),
        )

    has_close_complete = folded.close is not None and folded.close.get("result") == "完成"
    has_confirm = latest_valid_mainline_confirm(folded) is not None
    att5 = folded.effective_latest_attempt("5")
    from .engine import (
        _completion_basis_info,
        current_stage_obj,
        is_unit_done,
        latest_valid_mainline_ask,
        plan_has_stage3_or_later,
    )
    mainline_ask = latest_valid_mainline_ask(folded)
    stage5_needs_ask = (
        att5 is not None
        and _completion_basis_info(folded, "5", att5) is not None
        and mainline_ask is None
    )
    plan_stage_ids = {
        str(st.get("id"))
        for st in ((folded.plan or {}).get("stages") or [])
        if isinstance(st, dict)
    }
    no_stage5_ready = (
        "5" not in plan_stage_ids
        and (folded.plan or {}).get("mainline_merge") is True
        and plan_has_stage3_or_later(folded.plan)
        and current_stage_obj(folded) is None
    )
    four_ready = "4" in plan_stage_ids and is_unit_done(folded, "4")
    awaiting_answer = mainline_ask and mainline_ask["key"] not in folded.confirms_by_ask
    probe_ready = not awaiting_answer and not folded.close and not folded.pending_problems() and (
        ("5" in plan_stage_ids and att5 is not None and att5.receipt is not None
         and ("4" not in plan_stage_ids or four_ready))
        or (four_ready and (att5 is None or att5.stopped is not None))
    )
    if not (probe_ready or force_mainline_check or has_close_complete or has_confirm or stage5_needs_ask or no_stage5_ready):
        return issue

    issue_ref = str(issue.get("ref") or f"{issue['repo']}#{issue['number']}")
    main_repo = str(issue.get("repo") or issue_ref.rsplit("#", 1)[0])
    baseline_branch = resolve_expected_base_branch(issue)
    plan = folded.plan or {}
    plan_stages = {
        str(st.get("id")): st
        for st in (plan.get("stages") or [])
        if isinstance(st, dict)
    }

    # Collect non-empty participating delivery repos R and per-repo required stage commits/timestamps/tips.
    participants: dict[str, list[dict[str, Any]]] = {}
    repo_missing_merges: set[str] = set()
    merged_prs_map = issue.get("merged_prs") if isinstance(issue.get("merged_prs"), dict) else {}

    for st_id, st_obj in plan_stages.items():
        if not is_merge_unit(st_id):
            continue
        stage_repo = str(st_obj.get("repo") or main_repo).strip() or main_repo
        participants.setdefault(stage_repo, [])
        att = folded.effective_latest_attempt(st_id)
        if att is None:
            repo_missing_merges.add(stage_repo)

    for uid in sorted(folded.unit_attempts.keys()):
        if not is_merge_unit(uid):
            continue
        if not is_fix_batch_unit(uid) and uid not in plan_stages:
            continue
        att = folded.effective_latest_attempt(uid)
        if att is None:
            continue
        target_repo = resolve_target_repo(folded, uid, att) or main_repo
        ua_key = f"{uid}#{att.attempt}"
        info = merged_prs_map.get(ua_key)
        if isinstance(info, dict) and info:
            participants.setdefault(target_repo, []).append(info)
        elif not (is_fix_batch_unit(uid) and att.stopped is not None):
            participants.setdefault(target_repo, [])
            repo_missing_merges.add(target_repo)

    for uid, att in prior_landed_repairs(folded):
        target_repo = resolve_target_repo(folded, uid, att) or main_repo
        participants.setdefault(target_repo, []).append(merged_prs_map[f"{uid}#{att.attempt}"])

    known_merged_prs_by_repo = collect_known_merged_prs_by_repo(
        issue,
        initial_repos=tuple(participants),
    )

    fallback_dir = resolve_compat_fallback_dir(forge=forge, write_log=write_log)
    anchors = collect_issue_anchors(issue, folded, fallback_dir=fallback_dir)
    max_cid = max(
        (int(c["id"]) for c in (issue.get("comments") or []) if isinstance(c, dict) and isinstance(c.get("id"), int) and not isinstance(c.get("id"), bool)),
        default=0,
    )
    voided_all = folded.voided_comment_ids | excluded_cids

    if not callable(getattr(forge, "inspect_mainline_landing", None)):
        out = dict(issue)
        out["mainline_status"] = {
            "verified": False,
            "repos": {},
            "errors": ["当前 Forge 未实现 inspect_mainline_landing（fail-closed）"],
        }
        return out

    probe_repos = sorted(participants.keys()) if participants else [main_repo]
    all_legacy_exempt = True
    evidence_by_repo: dict[str, dict[str, Any]] = {}
    status_by_repo: dict[str, dict[str, Any]] = {}
    live_targets_by_repo: dict[str, dict[str, str]] = {}
    errors: list[str] = []

    max_stage_merge_cid = max(
        (
            int(info["after_comment_id"])
            for info in merged_prs_map.values()
            if isinstance(info, Mapping)
            and isinstance(info.get("after_comment_id"), int)
            and not isinstance(info.get("after_comment_id"), bool)
        ),
        default=0,
    )

    repo_specs: list[tuple[str, list[str], str | None, str | None, str | None, str | None, bool]] = []
    for repo in probe_repos:
        infos = participants.get(repo, [])
        req_commits: list[str] = []
        seen_req: set[str] = set()
        stage_tips: list[str] = []
        stage_dts: list[tuple[datetime, str]] = []
        latest_tip_entry: tuple[int, float, str] | None = None
        missing_landed_sha = repo in repo_missing_merges or not infos

        for info in infos:
            ls = _clean_sha(info.get("landed_sha"))
            if _is_full_sha40(ls):
                if ls.lower() not in seen_req:
                    seen_req.add(ls.lower())
                    req_commits.append(ls)
            else:
                missing_landed_sha = True
            raw_at = info.get("merged_at")
            dt = _parse_iso_tz(raw_at)
            if dt is not None and isinstance(raw_at, str):
                stage_dts.append((dt, raw_at.strip()))
            tip_sha = _clean_sha(info.get("baseline_tip_sha"))
            if _is_full_sha40(tip_sha):
                if tip_sha not in stage_tips:
                    stage_tips.append(tip_sha)
                cid_ord = info.get("after_comment_id")
                ord_val = cid_ord if (isinstance(cid_ord, int) and not isinstance(cid_ord, bool)) else 0
                dt_ord = dt.timestamp() if dt is not None else 0.0
                if latest_tip_entry is None or (ord_val, dt_ord) > (latest_tip_entry[0], latest_tip_entry[1]):
                    latest_tip_entry = (ord_val, dt_ord, tip_sha)

        latest_stage_merged_at = max(stage_dts, key=lambda pair: pair[0])[1] if stage_dts else None
        stage_baseline_tip = latest_tip_entry[2] if latest_tip_entry is not None else None
        expected_baseline_tip = stage_baseline_tip
        promoted_locked_base: str | None = None

        locked_base, locked_head = _resolve_locked_mainline_target(
            folded,
            repo,
            issue_ref=issue_ref,
            w_store=w_store,
            voided_all=voided_all,
            max_stage_merge_cid=max_stage_merge_cid,
        )
        repo_anchor = anchors.get(repo)
        if (
            locked_base
            and _is_full_sha40(locked_head)
            and _is_full_sha40(stage_baseline_tip)
            and locked_head is not None
            and stage_baseline_tip is not None
            and locked_head.lower() != stage_baseline_tip.lower()
            and _is_full_sha40(repo_anchor)
            and callable(getattr(forge, "inspect_baseline_integrity", None))
        ):
            expected_landed_tuple = tuple(dict.fromkeys((*req_commits, *stage_tips)))
            try:
                bl_res = forge.inspect_baseline_integrity(
                    repo,
                    baseline_branch,
                    anchor_sha=repo_anchor,
                    expected_landed_commits=expected_landed_tuple,
                    known_merged_prs=tuple(known_merged_prs_by_repo.get(repo, ())),
                    require_anchor=True,
                    target_ref=locked_head,
                    base_branch=folded.repo_track(repo).get("base_branch"),
                    release_branch=folded.repo_track(repo).get("release_branch"),
                )
            except ForgeError:
                bl_res = None
            if (
                isinstance(bl_res, Mapping)
                and bl_res.get("status") == "ok"
                and bl_res.get("truncated") is not True
                and not bl_res.get("unlinked_commits")
                and not bl_res.get("missing_expected_commits")
                and _verify_sync_chain_to_stage_tip(bl_res.get("sync_merges"), locked_head, stage_baseline_tip)
                and str(bl_res.get("default_branch") or "").strip() == locked_base
            ):
                expected_baseline_tip = locked_head
                promoted_locked_base = locked_base

        repo_specs.append(
            (repo, req_commits, latest_stage_merged_at, stage_baseline_tip, expected_baseline_tip, promoted_locked_base, missing_landed_sha)
        )

    def _probe_mainline_repo(
        spec: tuple[str, list[str], str | None, str | None, str | None, str | None, bool],
    ) -> Any:
        repo, req_commits, latest_stage_merged_at, _, expected_baseline_tip, _, missing_landed_sha = spec
        result = forge.inspect_mainline_landing(
            repo,
            baseline_branch,
            anchor_sha=anchors.get(repo),
            target_branch=folded.repo_track(repo).get("release_branch"),
            required_stage_commits=tuple(req_commits),
            latest_stage_merged_at=latest_stage_merged_at,
            expected_baseline_tip=expected_baseline_tip,
        )

        if (probe_ready and isinstance(result, dict) and result.get("default_branch")
                and expected_baseline_tip and result.get("baseline_tip") == expected_baseline_tip
                and not result.get("baseline_deleted") and not missing_landed_sha):
            probe = _mainline_merge_probe(forge, issue_ref, repo, baseline_branch,
                                         result["default_branch"], expected_baseline_tip)
            if probe:
                result = dict(result, merge_probe=probe)
        return result

    probe_results = run_readonly_bounded(
        repo_specs,
        _probe_mainline_repo,
        enabled=not getattr(forge, "self_hydrated_prs", False),
    )

    for (
        repo,
        req_commits,
        latest_stage_merged_at,
        stage_baseline_tip,
        expected_baseline_tip,
        promoted_locked_base,
        missing_landed_sha,
    ), res in zip(repo_specs, probe_results):
        if isinstance(res, dict) and res.get("legacy_exempt") is True:
            status_by_repo[repo] = {"verified": True, "method": "legacy_exempt", "legacy_exempt": True}
            continue

        all_legacy_exempt = False
        if not isinstance(res, dict):
            msg = f"仓库 {repo} inspect_mainline_landing 返回非法结果"
            errors.append(msg)
            status_by_repo[repo] = {"verified": False, "error": msg}
            continue

        ml_witness = w_store.load(issue_ref, f"mainline:{repo}")
        obs_store = MainlineLandingObservationStore(fallback_dir=w_store.fallback_dir)
        ml_obs = obs_store.load(issue_ref, repo)
        enriched_prs: list[dict[str, Any]] = []
        for pr_item in res.get("prs") or []:
            if not isinstance(pr_item, dict):
                continue
            pr_copy = dict(pr_item)
            pr_copy["after_comment_id"] = _derive_mainline_pr_after_comment_id(
                issue,
                owner,
                pr_copy,
                voided_ids=voided_all,
                witness=ml_witness,
                observation=ml_obs,
            )
            enriched_prs.append(pr_copy)

        direct_copy: dict[str, Any] | None = None
        if isinstance(res.get("direct_ancestry"), dict):
            direct_copy = dict(res["direct_ancestry"])
            obs_cid = direct_copy.get("observed_after_comment_id")
            if not (isinstance(obs_cid, int) and not isinstance(obs_cid, bool)):
                if (
                    isinstance(ml_obs, Mapping)
                    and ml_obs.get("kind") == "direct_ancestry"
                    and str(ml_obs.get("baseline_branch") or "") == str(res.get("baseline_branch") or baseline_branch)
                    and str(ml_obs.get("baseline_tip") or "").lower() == str(direct_copy.get("baseline_tip") or "").lower()
                    and str(ml_obs.get("anchor_sha") or "").lower() == str(res.get("anchor_sha") or "").lower()
                ):
                    direct_copy["observed_after_comment_id"] = int(ml_obs["observed_after_comment_id"])
                elif not has_close_complete:
                    direct_copy["observed_after_comment_id"] = max_cid
                else:
                    direct_copy["observed_after_comment_id"] = None

        repo_verified = bool(res.get("verified") is True)
        repo_err = str(res.get("error") or "")
        default_br = str(res.get("default_branch") or "").strip()
        baseline_deleted = bool(res.get("baseline_deleted"))
        evidence_expected_tip = (
            stage_baseline_tip
            if (promoted_locked_base is not None and not baseline_deleted)
            else res.get("expected_baseline_tip")
        )
        if promoted_locked_base is not None and default_br != promoted_locked_base:
            repo_verified = False
            repo_err = f"仓库 {repo} 锁定主干分支 {promoted_locked_base!r} 与远端默认分支 {default_br!r} 不一致（fail-closed）"
            evidence_expected_tip = stage_baseline_tip
        if not participants:
            repo_verified = False
            repo_err = "有效路线缺少已合入的参与交付仓库，无法证明主干落盘（fail-closed）"
        elif missing_landed_sha:
            repo_verified = False
            repo_err = f"仓库 {repo} 存在未合入基线或缺少有效 40 位 landed_sha 的交付单元（fail-closed）"
        elif repo_verified and has_close_complete and folded.close is not None:
            close_cid = folded.comment_id_by_key.get(folded.close["key"])
            if isinstance(close_cid, int) and not isinstance(close_cid, bool):
                method = res.get("method")
                if method == "pr":
                    v_pr_id = str(res.get("verified_pr") or "")
                    matched_pre_close = any(
                        str(p.get("pr") or "") == v_pr_id
                        and isinstance(p.get("after_comment_id"), int)
                        and not isinstance(p.get("after_comment_id"), bool)
                        and p["after_comment_id"] < close_cid
                        for p in enriched_prs
                    )
                    if not matched_pre_close:
                        repo_verified = False
                        repo_err = f"仓库 {repo} 主干 PR 落盘时间无法证明早于收尾记录 #{close_cid}（fail-closed）"
                elif method == "direct_ancestry":
                    obs_cid = direct_copy.get("observed_after_comment_id") if isinstance(direct_copy, dict) else None
                    if not (isinstance(obs_cid, int) and not isinstance(obs_cid, bool) and obs_cid < close_cid):
                        repo_verified = False
                        repo_err = f"仓库 {repo} 主干直合观测时间无法证明早于收尾记录 #{close_cid}（fail-closed）"

        if not repo_verified and repo_err:
            errors.append(repo_err)

        b_tip = _clean_sha(res.get("baseline_tip"))
        if default_br and _is_full_sha40(b_tip) and not bool(res.get("baseline_deleted")):
            live_targets_by_repo[repo] = {"base_branch": default_br, "head": b_tip}

        evidence_by_repo[repo] = {
            "default_branch": default_br,
            "target_branch": default_br,
            "baseline_branch": str(res.get("baseline_branch") or baseline_branch),
            "baseline_deleted": bool(res.get("baseline_deleted")),
            "baseline_tip": res.get("baseline_tip"),
            "anchor_sha": res.get("anchor_sha"),
            "stage_baseline_tip": stage_baseline_tip,
            "expected_baseline_tip": evidence_expected_tip,
            "required_stage_commits": list(res.get("required_stage_commits") or req_commits),
            "latest_stage_merged_at": res.get("latest_stage_merged_at") or latest_stage_merged_at,
            "baseline_covers_required": bool(res.get("baseline_covers_required")),
            "prs": enriched_prs,
            "direct_ancestry": direct_copy,
        }
        status_by_repo[repo] = {
            "verified": repo_verified,
            "method": res.get("method") if repo_verified else None,
            "verified_baseline_tip": res.get("verified_baseline_tip") if repo_verified else None,
            "verified_pr": res.get("verified_pr") if repo_verified else None,
            "verified_landed_sha": res.get("verified_landed_sha") if repo_verified else None,
            "error": "" if repo_verified else repo_err,
        }

    out = dict(issue)
    if all_legacy_exempt:
        out["mainline_status"] = {"verified": True, "legacy_exempt": True, "repos": status_by_repo, "errors": []}
        return out

    all_verified = bool(participants) and bool(status_by_repo) and all(
        st.get("verified") is True for st in status_by_repo.values()
    )
    if probe_ready:
        out["mainline_merge_probe"] = {
            spec[0]: result["merge_probe"] for spec, result in zip(repo_specs, probe_results)
            if isinstance(result, dict) and result.get("merge_probe")
        }
    out["mainline_evidence"] = evidence_by_repo
    if participants and set(live_targets_by_repo.keys()) == set(probe_repos):
        out["mainline_targets"] = live_targets_by_repo
    out["mainline_status"] = {
        "verified": all_verified,
        "repos": status_by_repo,
        "errors": errors,
    }
    return out


@dataclass(frozen=True)
class _AttemptHydrationSpec:
    unit_id: str
    attempt: int
    ua_key: str
    include_witness: bool
    target_repo: str
    work_branch: str
    bound_cid: int
    bound_pr_id: str | None
    bound_head: str | None


def _try_readonly_merged_pr_shortcut(
    forge: Any,
    issue: dict[str, Any],
    owner: str,
    *,
    issue_ref: str,
    expected_base: str,
    base_folded: FoldedIssue,
    excluded_cids: set[int],
    spec: _AttemptHydrationSpec,
    p_store: MergePendingStore,
    w_store: MergeWitnessStore,
    readonly_skip_merged_prs: bool,
) -> tuple[dict[str, Any], dict[str, Any] | None] | None:
    """Return `(prs_entry, merged_prs_entry)` without calling `forge.get_pr` iff all 6 AC-3 guards pass."""
    if readonly_skip_merged_prs is not True or getattr(forge, "self_hydrated_prs", False) is not False:
        return None

    bound_cid = spec.bound_cid
    bound_pr_id = spec.bound_pr_id
    bound_head = spec.bound_head
    target_repo = spec.target_repo
    if (
        isinstance(bound_cid, bool)
        or not isinstance(bound_cid, int)
        or bound_cid <= 0
        or not isinstance(bound_pr_id, str)
        or not bound_pr_id.strip()
        or bound_pr_id != bound_pr_id.strip()
        or not isinstance(bound_head, str)
        or bound_head != bound_head.strip()
        or not _is_full_sha40(bound_head)
        or not target_repo
    ):
        return None
    pr_repo_prefix = extract_pr_repo(bound_pr_id)
    if pr_repo_prefix and pr_repo_prefix != target_repo:
        return None

    try:
        if p_store.load(issue_ref, spec.ua_key) is not None:
            return None
    except ValidationError:
        return None

    raw_merged_map = issue.get("merged_prs")
    raw_prefilled = raw_merged_map.get(spec.ua_key) if isinstance(raw_merged_map, Mapping) else None
    if raw_prefilled is not None and not isinstance(raw_prefilled, Mapping):
        return None
    witness_rec = w_store.load(issue_ref, spec.ua_key)
    if raw_prefilled is None and witness_rec is None:
        return None

    if witness_rec is not None:
        w_base = str(witness_rec.get("base_branch") or "")
        if (
            witness_rec.get("pr_id") != bound_pr_id
            or witness_rec.get("repo") != target_repo
            or witness_rec.get("head") != bound_head
            or w_base != expected_base
            or not is_valid_issue_baseline_branch(issue, w_base)
            or witness_rec.get("confirm_cid") != bound_cid
        ):
            return None
        w_exp_head = witness_rec.get("expected_head")
        if w_exp_head is not None and w_exp_head != bound_head:
            return None
        w_exp_base = witness_rec.get("expected_base_branch")
        if w_exp_base is not None and w_exp_base != expected_base:
            return None

    if raw_prefilled is not None:
        if (
            raw_prefilled.get("error")
            or raw_prefilled.get("merge_order_unknown") is True
            or (raw_prefilled.get("merged_by") and raw_prefilled.get("merged_by") != spec.ua_key)
        ):
            return None
        pref_pr = raw_prefilled.get("pr") if raw_prefilled.get("pr") is not None else raw_prefilled.get("pr_id")
        pref_repo = raw_prefilled.get("repo")
        pref_head = raw_prefilled.get("head")
        pref_base = raw_prefilled.get("base_branch")
        if (
            not isinstance(pref_pr, str)
            or pref_pr != bound_pr_id
            or not isinstance(pref_repo, str)
            or pref_repo != target_repo
            or not isinstance(pref_head, str)
            or pref_head != bound_head
            or not isinstance(pref_base, str)
            or pref_base != expected_base
            or not is_valid_issue_baseline_branch(issue, pref_base)
        ):
            return None
        if "confirm_cid" in raw_prefilled and raw_prefilled.get("confirm_cid") is not None:
            p_cid = raw_prefilled.get("confirm_cid")
            if isinstance(p_cid, bool) or not isinstance(p_cid, int) or p_cid != bound_cid:
                return None

    def _pick_consistent_str(field: str) -> tuple[bool, str | None]:
        p_val = raw_prefilled.get(field) if raw_prefilled is not None else None
        w_val = witness_rec.get(field) if witness_rec is not None else None
        if p_val is not None and not isinstance(p_val, str):
            return False, None
        if w_val is not None and not isinstance(w_val, str):
            return False, None
        p_clean = p_val.strip() if isinstance(p_val, str) else ""
        w_clean = w_val.strip() if isinstance(w_val, str) else ""
        if p_clean and w_clean and p_clean != w_clean:
            return False, None
        return True, (p_clean or w_clean or None)

    ok_m, merged_at = _pick_consistent_str("merged_at")
    ok_l, raw_landed = _pick_consistent_str("landed_sha")
    ok_t, raw_tip = _pick_consistent_str("baseline_tip_sha")
    if not (ok_m and ok_l and ok_t):
        return None
    if not merged_at or _parse_iso_with_precision(merged_at) is None:
        return None
    if not raw_landed or not _is_full_sha40(raw_landed):
        return None
    if raw_tip is not None and not _is_full_sha40(raw_tip):
        return None

    candidate_pr: dict[str, Any] = {
        "pr": bound_pr_id,
        "repo": target_repo,
        "state": "merged",
        "merged": True,
        "head": bound_head,
        "base_branch": expected_base,
        "merged_at": merged_at,
        "landed_sha": raw_landed,
    }
    if raw_tip:
        candidate_pr["baseline_tip_sha"] = raw_tip
    if raw_prefilled is not None:
        for opt_key in (
            "head_branch",
            "merge_commit_sha",
            "squash_commit_sha",
            "is_fork",
            "from_fork",
            "cross_repository",
            "head_repo",
            "source_project_id",
            "target_project_id",
        ):
            if raw_prefilled.get(opt_key) is not None:
                candidate_pr[opt_key] = raw_prefilled[opt_key]
        if isinstance(raw_prefilled.get("squash"), bool):
            candidate_pr["squash"] = raw_prefilled["squash"]

    own = verify_pr_ownership(
        candidate_pr,
        issue=issue,
        issue_ref=issue_ref,
        folded=base_folded,
        unit_id=spec.unit_id,
        attempt=spec.attempt,
        expected_repo=target_repo,
        expected_head_branch=spec.work_branch or None,
        expected_base_branch=expected_base,
        require_exact_head=True,
        expected_head=bound_head,
    )
    if not own.ok:
        return None

    after_cid, unknown_reason = _derive_merge_order(
        issue,
        owner,
        spec.unit_id,
        spec.attempt,
        spec.ua_key,
        candidate_pr,
        expected_base,
        voided_ids=base_folded.voided_comment_ids | excluded_cids,
        witness=witness_rec,
        expected_repo=target_repo,
    )
    if unknown_reason is not None or after_cid is None:
        return None

    resolved_landed, resolved_tip = _resolve_stage_landed_and_tip(candidate_pr, witness_rec)
    if not _is_full_sha40(resolved_landed) or not _is_full_sha40(resolved_tip):
        return None
    candidate_pr["landed_sha"] = resolved_landed
    candidate_pr["baseline_tip_sha"] = resolved_tip

    merged_entry: dict[str, Any] | None = None
    if spec.include_witness:
        merged_entry = {
            "pr": bound_pr_id,
            "repo": target_repo,
            "head": bound_head,
            "base_branch": expected_base,
            "merged_at": merged_at,
            "after_comment_id": after_cid,
            "landed_sha": resolved_landed,
            "baseline_tip_sha": resolved_tip,
        }
        if candidate_pr.get("merge_commit_sha"):
            merged_entry["merge_commit_sha"] = str(candidate_pr["merge_commit_sha"])
        if candidate_pr.get("squash_commit_sha"):
            merged_entry["squash_commit_sha"] = str(candidate_pr["squash_commit_sha"])
        if isinstance(candidate_pr.get("squash"), bool):
            merged_entry["squash"] = candidate_pr["squash"]
    return candidate_pr, merged_entry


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
    force_mainline_check: bool = False,
    readonly_skip_merged_prs: bool = False,
) -> dict[str, Any]:
    """B1/B2/D1-A: Assemble `prs`, `merged_prs`, and (when gated) mainline landing snapshots at command boundary."""
    base_folded, excluded_cids = _resolve_hydration_fold(
        issue, owner, forge=forge, write_log=write_log,
        verified_dup_cids=verified_dup_cids, untrusted_void_cids=untrusted_void_cids,
        ignore_corrupt_log=ignore_corrupt_log,
    )
    w_store = (
        witness_store
        if witness_store is not None
        else MergeWitnessStore(fallback_dir=resolve_compat_fallback_dir(forge=forge, write_log=write_log))
    )
    if getattr(forge, "self_hydrated_prs", False) is True:
        checked_issue = _apply_self_hydrated_ownership_checks(issue, base_folded)
        guarded_issue = _apply_pending_merge_guards(
            forge, checked_issue, owner, pending_store=pending_store, write_log=write_log, base_folded=base_folded,
        )
        enriched_issue = _enrich_self_hydrated_merged_prs(guarded_issue, base_folded, w_store)
        return _hydrate_mainline_landing(
            forge,
            enriched_issue,
            owner,
            folded=base_folded,
            excluded_cids=excluded_cids,
            w_store=w_store,
            write_log=write_log,
            force_mainline_check=force_mainline_check,
        )

    issue_ref = str(issue.get("ref") or f"{issue['repo']}#{issue['number']}")
    expected_base = resolve_expected_base_branch(issue)
    p_store = (
        pending_store
        if pending_store is not None
        else MergePendingStore(fallback_dir=resolve_compat_fallback_dir(forge=forge, write_log=write_log))
    )

    hydrated = dict(issue)
    prs: dict[str, dict[str, Any]] = {}
    merged_prs: dict[str, dict[str, Any]] = {}

    if base_folded.intake is None:
        hydrated["prs"] = prs
        hydrated["merged_prs"] = merged_prs
        return hydrated

    attempt_specs: list[_AttemptHydrationSpec] = []
    shortcut_hits: dict[str, tuple[dict[str, Any], dict[str, Any] | None]] = {}
    remote_specs: list[_AttemptHydrationSpec] = []

    for unit_id in sorted(base_folded.unit_attempts.keys()):
        if not is_merge_unit(unit_id):
            continue
        latest_att = base_folded.effective_latest_attempt(unit_id)
        for attempt, att in sorted(base_folded.unit_attempts[unit_id].items()):
            ua_key = f"{unit_id}#{attempt}"
            is_active_latest = latest_att is not None and att.attempt == latest_att.attempt and att.merge_failure is None
            target_repo = resolve_target_repo(base_folded, unit_id, att)
            work_branch = str((att.brief or {}).get("branch") or "")
            if not work_branch:
                lineage_round, _, _ = compute_branch_lineage(base_folded, unit_id, attempt)
                work_branch = str(default_work_branch(issue, unit_id, lineage_round) or "")
            bound_cid, bound_pr_id, bound_head = _latest_bound_merge_confirm_with_cid(base_folded, att)
            spec = _AttemptHydrationSpec(
                unit_id=unit_id,
                attempt=attempt,
                ua_key=ua_key,
                include_witness=is_active_latest or bool(bound_pr_id and bound_head and not att.merge_failure),
                target_repo=target_repo,
                work_branch=work_branch,
                bound_cid=bound_cid,
                bound_pr_id=bound_pr_id,
                bound_head=bound_head,
            )
            attempt_specs.append(spec)
            hit = _try_readonly_merged_pr_shortcut(
                forge,
                issue,
                owner,
                issue_ref=issue_ref,
                expected_base=expected_base,
                base_folded=base_folded,
                excluded_cids=excluded_cids,
                spec=spec,
                p_store=p_store,
                w_store=w_store,
                readonly_skip_merged_prs=readonly_skip_merged_prs,
            )
            if hit is not None:
                shortcut_hits[ua_key] = hit
            else:
                remote_specs.append(spec)

    def _fetch_attempt_pr(spec: _AttemptHydrationSpec) -> dict[str, Any] | None:
        if spec.bound_pr_id:
            lookup_repo = extract_pr_repo(spec.bound_pr_id) or spec.target_repo
            pr_entry = forge.get_pr(issue_ref, spec.ua_key, repo=lookup_repo, pr_id=spec.bound_pr_id)
            if pr_entry is None and spec.work_branch:
                # Bound PR disappeared/replaced: fall back to branch lookup so cmd_merge detects replacement
                pr_entry = forge.get_pr(
                    issue_ref, spec.ua_key, repo=spec.target_repo, branch=spec.work_branch, base_branch=expected_base
                )
            return pr_entry
        pr_entry = forge.get_pr(
            issue_ref, spec.ua_key, repo=spec.target_repo, branch=spec.work_branch or None, base_branch=expected_base
        )
        if (
            isinstance(pr_entry, dict) and not pr_entry.get("error") and spec.work_branch
            and hasattr(forge, "find_prs") and not getattr(forge, "_get_pr_checks_ambiguity", False)
        ):
            all_cands = forge.find_prs(
                spec.target_repo, head_branch=spec.work_branch, base_branch=expected_base, state="all"
            )
            if len(all_cands) > 1:
                return {"error": AMBIGUOUS_PR_ERROR, "candidates": list(all_cands)}
        return pr_entry

    fetched_list = run_readonly_bounded(
        remote_specs,
        _fetch_attempt_pr,
        enabled=not getattr(forge, "self_hydrated_prs", False),
    )
    fetched_by_ua: dict[str, dict[str, Any] | None] = {
        spec.ua_key: entry for spec, entry in zip(remote_specs, fetched_list)
    }

    for spec in attempt_specs:
        ua_key = spec.ua_key
        if ua_key in shortcut_hits:
            shortcut_pr, shortcut_merged = shortcut_hits[ua_key]
            prs[ua_key] = shortcut_pr
            if spec.include_witness and shortcut_merged is not None:
                merged_prs[ua_key] = shortcut_merged
            continue

        pr_entry = fetched_by_ua.get(ua_key)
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
                unit_id=spec.unit_id,
                attempt=spec.attempt,
                expected_repo=spec.target_repo,
                expected_head_branch=spec.work_branch or None,
                expected_base_branch=expected_base,
                require_exact_head=is_merged,
                expected_head=spec.bound_head if is_merged else None,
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
            and spec.include_witness
        ):
            if spec.bound_pr_id and spec.bound_head and str(entry_copy.get("pr") or "") == spec.bound_pr_id:
                if str(entry_copy.get("head") or "") != spec.bound_head:
                    entry_copy["merge_order_unknown"] = True
                    entry_copy["detail"] = (
                        f"{ua_key} 已合并 PR {spec.bound_pr_id} 的 head {entry_copy.get('head')!r} "
                        f"与绑定确认 {spec.bound_head!r} 不符，拿不准就停"
                    )
            if not entry_copy.get("merge_order_unknown"):
                witness_rec = w_store.load(issue_ref, ua_key)
                after_cid, unknown_reason = _derive_merge_order(
                    issue,
                    owner,
                    spec.unit_id,
                    spec.attempt,
                    ua_key,
                    entry_copy,
                    expected_base,
                    voided_ids=base_folded.voided_comment_ids | excluded_cids,
                    witness=witness_rec,
                    expected_repo=spec.target_repo,
                )
                if unknown_reason is not None or after_cid is None:
                    entry_copy["merge_order_unknown"] = True
                    entry_copy["detail"] = unknown_reason or f"{ua_key} 缺少可信合并顺序证据"
                else:
                    landed_sha, baseline_tip_sha = _resolve_stage_landed_and_tip(entry_copy, witness_rec)
                    merged_entry: dict[str, Any] = {
                        "pr": str(entry_copy.get("pr") or ""),
                        "repo": str(entry_copy.get("repo") or spec.target_repo),
                        "head": str(entry_copy.get("head") or ""),
                        "base_branch": str(entry_copy.get("base_branch") or expected_base),
                        "merged_at": entry_copy.get("merged_at"),
                        "after_comment_id": after_cid,
                    }
                    if landed_sha:
                        merged_entry["landed_sha"] = landed_sha
                    if baseline_tip_sha:
                        merged_entry["baseline_tip_sha"] = baseline_tip_sha
                    if entry_copy.get("merge_commit_sha"):
                        merged_entry["merge_commit_sha"] = str(entry_copy["merge_commit_sha"])
                    if entry_copy.get("squash_commit_sha"):
                        merged_entry["squash_commit_sha"] = str(entry_copy["squash_commit_sha"])
                    if isinstance(entry_copy.get("squash"), bool):
                        merged_entry["squash"] = entry_copy["squash"]
                    merged_prs[ua_key] = merged_entry
        prs[ua_key] = entry_copy

    hydrated["prs"] = prs
    hydrated["merged_prs"] = merged_prs
    guarded = _apply_pending_merge_guards(
        forge,
        hydrated,
        owner,
        pending_store=p_store,
        write_log=write_log,
        base_folded=base_folded,
    )
    return _hydrate_mainline_landing(
        forge,
        guarded,
        owner,
        folded=base_folded,
        excluded_cids=excluded_cids,
        w_store=w_store,
        write_log=write_log,
        force_mainline_check=force_mainline_check,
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
        if raw.get("kind") == "mainline" or ua_key.strip().startswith("mainline:"):
            phase = raw.get("phase")
            if phase not in {"prepared", "executed_verified", "platform_merged_unattributed"}:
                raise ValidationError(f"主干待决合并记录 {target} 缺少合法 phase（收到 {phase!r}）")
            if phase == "executed_verified":
                for req_v in ("landed_sha", "merged_at", "confirm_key", "merge_method"):
                    if not isinstance(raw.get(req_v), str) or not raw[req_v]:
                        raise ValidationError(f"主干已执行待决记录 {target} 缺少必填凭据字段 {req_v}")
                c_cid = raw.get("confirm_cid")
                if isinstance(c_cid, bool) or not isinstance(c_cid, int) or c_cid <= 0:
                    raise ValidationError(f"主干已执行待决记录 {target} 缺少合法 confirm_cid")
        else:
            preserve = raw.setdefault("preserve_dual_parent", False)
            ancestor = raw.setdefault("required_ancestor_sha", "")
            if not isinstance(preserve, bool) or (not is_full_commit_sha(ancestor) if preserve else ancestor != ""):
                raise ValidationError(f"待决合并记录 {target} 双亲祖先字段不匹配")
        return raw

    def save_mainline(
        self,
        issue_ref: str,
        *,
        repo: str,
        pr_id: str,
        expected_head: str,
        expected_base_branch: str,
        phase: str,
        confirm_key: str,
        confirm_cid: int,
        merge_method: str,
        landed_sha: str | None = None,
        merged_at: str | None = None,
        detail: str = "",
        allow_no_ci: bool = False,
        ci_detail: str | None = None,
    ) -> dict[str, Any]:
        if phase not in {"prepared", "executed_verified", "platform_merged_unattributed"}:
            raise ValueError(f"invalid mainline pending phase: {phase!r}")
        if isinstance(confirm_cid, bool) or not isinstance(confirm_cid, int) or confirm_cid <= 0:
            raise ValueError(f"confirm_cid must be a positive int, got {confirm_cid!r}")
        if phase == "executed_verified":
            if not isinstance(landed_sha, str) or not landed_sha.strip():
                raise ValueError("executed_verified mainline pending requires landed_sha")
            if not isinstance(merged_at, str) or not merged_at.strip():
                raise ValueError("executed_verified mainline pending requires merged_at")
        ua_key = f"mainline:{repo}"
        target = self.path_for(issue_ref, ua_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "kind": "mainline",
            "issue": issue_ref,
            "unit_attempt": ua_key,
            "repo": repo,
            "pr_id": pr_id,
            "expected_head": expected_head,
            "expected_base_branch": expected_base_branch,
            "phase": phase,
            "confirm_key": confirm_key,
            "confirm_cid": confirm_cid,
            "merge_method": merge_method,
            "detail": detail,
            "recorded_at": now_iso(),
        }
        if isinstance(landed_sha, str) and landed_sha.strip():
            payload["landed_sha"] = landed_sha.strip()
        if isinstance(merged_at, str) and merged_at.strip():
            payload["merged_at"] = merged_at.strip()
        if allow_no_ci:
            payload.update(allow_no_ci=True, ci_detail=ci_detail)
        atomic_write_json(
            target,
            payload,
            prefix=".merge-pending-",
            sort_keys=False,
            trailing_newline=True,
        )
        return payload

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
        preserve_dual_parent: bool = False,
        required_ancestor_sha: str = "",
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
            "preserve_dual_parent": preserve_dual_parent,
            "required_ancestor_sha": required_ancestor_sha,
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
        for opt in ("merged_at", "landed_sha", "baseline_tip_sha", "merge_method", "confirm_key", "expected_head", "expected_base_branch"):
            val = raw.get(opt)
            if val is not None and (not isinstance(val, str) or not val):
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
        landed_sha: str | None = None,
        baseline_tip_sha: str | None = None,
        merge_method: str | None = None,
        confirm_key: str | None = None,
        expected_head: str | None = None,
        expected_base_branch: str | None = None,
        allow_no_ci: bool = False,
        ci_detail: str | None = None,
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
        for opt_k, opt_v in (
            ("landed_sha", landed_sha),
            ("baseline_tip_sha", baseline_tip_sha),
            ("merge_method", merge_method),
            ("confirm_key", confirm_key),
            ("expected_head", expected_head),
            ("expected_base_branch", expected_base_branch),
        ):
            if isinstance(opt_v, str) and opt_v.strip():
                payload[opt_k] = opt_v.strip()
        if allow_no_ci:
            payload.update(allow_no_ci=True, ci_detail=ci_detail)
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
        landed_sha: str | None = None,
        baseline_tip_sha: str | None = None,
        merge_method: str | None = None,
        confirm_key: str | None = None,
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
        next_landed = (landed_sha.strip() if isinstance(landed_sha, str) and landed_sha.strip() else None) or existing.get("landed_sha")
        next_tip = (baseline_tip_sha.strip() if isinstance(baseline_tip_sha, str) and baseline_tip_sha.strip() else None) or existing.get("baseline_tip_sha")
        next_method = (merge_method.strip() if isinstance(merge_method, str) and merge_method.strip() else None) or existing.get("merge_method")
        next_ckey = (confirm_key.strip() if isinstance(confirm_key, str) and confirm_key.strip() else None) or existing.get("confirm_key")
        if (
            existing.get("merged_at") == merged_at
            and existing.get("landed_sha") == next_landed
            and existing.get("baseline_tip_sha") == next_tip
            and existing.get("merge_method") == next_method
            and existing.get("confirm_key") == next_ckey
        ):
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
            landed_sha=next_landed,
            baseline_tip_sha=next_tip,
            merge_method=next_method,
            confirm_key=next_ckey,
            expected_head=existing.get("expected_head"),
            expected_base_branch=existing.get("expected_base_branch"),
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
