"""Stage A receipt bundle planning and validation."""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .body_hash import issue_body_sha256
from .design_convert import expected_repos_for_issue, prepare_design_submission
from .engine import (
    resolve_issue_participating_repos,
    compute_branch_lineage,
    default_work_branch,
    evaluate_reviews_against_limit,
    is_carry_over_rework_attempt,
    is_merge_unit,
    review_limit_exceeded,
)
from .messages import preflight_receipt_input, receipt_bundle_now, validate_review_timestamps
from .pr_hydration import resolve_expected_base_branch, resolve_target_repo
from .pr_ownership import verify_pr_ownership
from .redact_vocab import outbound_guard
from .remote_path_guard import assert_rendered_records_no_local_path_leaks
from .schema import (
    ValidationError,
    parse_comment_record,
    render_record_comment,
    validate_receipt_against_context,
    validate_record,
)
from .write_log import WriteLogStore, comment_semantic_hash
from .write_ops import record_entry


@dataclass
class _PlannedBundle:
    comments: list[tuple[dict[str, Any], str]]
    design_content: str | None
    design_short_hash: str | None
    target_body_sha256: str | None
    planned_keys: list[str]
    planned_semantic_hashes: dict[str, str]
    explicit_review_timestamps: dict[str, str]
    is_late: bool
    extra_refs: list[str]
    companion_doc: str | None = None
    oversized_split: dict[str, Any] | None = None


def verify_landed_review_timestamps(
    planned: _PlannedBundle,
    existing_partials: list[tuple[dict[str, Any], dict[str, Any]]],
    brief_rec: dict[str, Any],
    rc_rec: dict[str, Any] | None = None,
) -> None:
    landed = {rec["key"]: rec.get("at") for _, rec in existing_partials if rec.get("kind") == "review"}
    explicit = planned.explicit_review_timestamps
    for key, stamp in landed.items():
        if key in explicit and stamp != explicit[key]:
            raise ValidationError(f"已落盘的 {key} 时间与显式评审时间不一致")
    reviews = [rec for rec, _ in planned.comments if rec["kind"] == "review"]
    receipt = rc_rec if rc_rec is not None else planned.comments[-1][0]
    validate_review_timestamps(
        [landed.get(rec["key"], rec["at"]) for rec in reviews], receipt.get("at"),
        first_explicit=bool(reviews and reviews[0]["key"] in explicit), brief_at=brief_rec.get("at"),
    )


def _collect_unit_attempt_comments(
    issue: dict[str, Any], owner: str, unit_id: str, attempt: int, *, voided_ids: set[int], verified_dups: set[int]
) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], list[tuple[dict[str, Any], dict[str, Any]]]]:
    partials: list[tuple[dict[str, Any], dict[str, Any]]] = []
    receipts: list[tuple[dict[str, Any], dict[str, Any]]] = []
    receipt_key = f"receipt:{unit_id}#{attempt}"
    for c in sorted(issue.get("comments", []), key=lambda x: int(x.get("id", 0))):
        cid = c.get("id")
        if not isinstance(cid, int) or isinstance(cid, bool) or cid in voided_ids or cid in verified_dups or c.get("author") != owner:
            continue
        rec = parse_comment_record(c)
        if not isinstance(rec, dict) or (str(rec.get("stage") or ""), rec.get("attempt")) != (unit_id, attempt):
            continue
        if rec.get("by") in {"阶段", "修复"} and rec.get("kind") in {"design", "review", "problem"}:
            partials.append((c, rec))
        elif rec.get("kind") == "receipt" and rec.get("key") == receipt_key:
            receipts.append((c, rec))
    return partials, receipts


def _observe_delivery_pr(
    issue: dict[str, Any],
    unit_id: str,
    attempt: int,
    *,
    completing: bool,
    folded: Any | None = None,
    issue_ref: str = "",
) -> dict[str, Any]:
    if not is_merge_unit(unit_id):
        return {}
    pr = (issue.get("prs") or {}).get(f"{unit_id}#{attempt}")
    if pr is None:
        return {"delivery_pr": None}
    if pr.get("ownership_error"):
        raise ValidationError(f"核验 {unit_id}#{attempt} 的 PR 归属失败：{pr['ownership_error']}")
    error = pr.get("error")
    if error or not pr.get("pr") or not pr.get("head"):
        if completing:
            detail = f"失败：{error}" if error else "缺少编号或提交"
            raise ValidationError(f"查询 {unit_id}#{attempt} 的 PR {detail}。请核对后重新交回")
        return {"delivery_pr": None}
    if folded is not None:
        ref = issue_ref or str(issue.get("ref") or f"{issue['repo']}#{issue['number']}")
        att_obj = (folded.unit_attempts.get(unit_id) or {}).get(attempt)
        target_repo = resolve_target_repo(folded, unit_id, att_obj)
        expected_base = resolve_expected_base_branch(issue)
        work_branch = str((att_obj.brief or {}).get("branch") or "") if att_obj is not None else ""
        if not work_branch:
            lineage_round, _, _ = compute_branch_lineage(folded, unit_id, attempt)
            work_branch = default_work_branch(issue, unit_id, lineage_round)
        own = verify_pr_ownership(
            pr,
            issue=issue,
            issue_ref=ref,
            folded=folded,
            unit_id=unit_id,
            attempt=attempt,
            expected_repo=target_repo,
            expected_head_branch=work_branch or None,
            expected_base_branch=expected_base or None,
            require_exact_head=False,
        )
        if not own.ok:
            raise ValidationError(f"核验 {unit_id}#{attempt} 的 PR 归属失败：{own.reason}")
    return {"delivery_pr": {"pr": str(pr["pr"]), "head": str(pr["head"])}}


def _build_planned_bundle(
    *,
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    issue: dict[str, Any],
    issue_ref: str,
    base_folded: Any,
    brief_rec: dict[str, Any],
    ctx: Any,
    cwd: str,
    wl_store: WriteLogStore,
    is_late: bool,
    validate_live: bool = True,
    render_title: str | None = None,
    delivery_fields: dict[str, Any] | None = None,
    observe_delivery: bool = False,
    claim_id: str | None = None,
    require_delivery_review: bool = True,
    landed_review_timestamps: dict[str, str] | None = None,
) -> _PlannedBundle:
    """Parse input files, plan all comments for this receipt bundle, and run Stage A validation."""
    unit_id, attempt, bkey = brief_rec.get("stage") or "", brief_rec.get("attempt"), brief_rec["key"]
    max_chars = getattr(args, "max_chars", None)
    detail_link = getattr(args, "detail_link", None)
    companion_out = getattr(args, "companion_out", None)
    parsed = preflight_receipt_input(
        Path(args.file).read_text(encoding="utf-8"), brief_rec=brief_rec, cwd=cwd, file_path=args.file,
        design_file=getattr(args, "design_file", None), is_late=is_late, require_evidence=validate_live,
        carry_over_rework=is_carry_over_rework_attempt(base_folded, unit_id, attempt),
        landed_review_timestamps=landed_review_timestamps, bundle_clock=receipt_bundle_now,
        max_chars=max_chars, detail_link=detail_link,
        problem_counts=Counter(r["pid"] for r in base_folded.records if r["kind"] == "problem"),
    )
    meta, body = parsed.receipt, parsed.body
    review_items, problem_items = parsed.reviews, parsed.problems
    explicit = parsed.explicit_review_timestamps

    bundle_now = parsed.bundle_now
    pre_folded = (issue, base_folded)
    design_content = parsed.design_content
    design_fields: dict[str, Any] | None = None
    design_short_hash: str | None = None
    design_body_msg = ""
    companion_doc: str | None = None
    oversized_split: dict[str, Any] | None = None
    if design_content is not None:
        next_ver = (base_folded.design["version"] + 1) if base_folded.design else 1
        prep = prepare_design_submission(
            design_content,
            prev_design=base_folded.design,
            expected_repos=expected_repos_for_issue(base_folded, issue),
            max_chars=max_chars,
            detail_link=detail_link,
            companion_out=companion_out,
            cwd=cwd,
        )
        design_content = prep.content
        full_hash, d_hash, t_hash = prep.full_hash, prep.design_hash, prep.te_hash
        design_short_hash = full_hash
        missing = list(prep.report.missing)
        companion_doc = prep.companion_doc
        oversized_split = prep.oversized_split
        design_fields = {
            "key": f"design:v{next_ver}", "stage": unit_id, "attempt": attempt, "refs": [bkey],
            "version": next_ver, "hash": full_hash, "design_hash": d_hash, "te_hash": t_hash,
            "origin": parsed.design_origin, "missing": missing,
        }
        design_body_msg = f"随阶段 {unit_id} 回执更新设计文档 v{next_ver}（hash={full_hash}，missing={missing}）"
        if validate_live:
            record_entry(
                forge, config, issue_ref, "design", design_fields, design_body_msg,
                cwd=cwd, claim_id=claim_id, verified_brief_rec=brief_rec, dry_run=True, write_log=wl_store, pre_folded=pre_folded,
            )
        else:
            validate_record({"v": 1, "kind": "design", "by": ctx.role, "at": bundle_now, **design_fields}, design_body_msg)

    eff_limit = int(base_folded.plan["review_limit"]) if (base_folded.plan and base_folded.plan.get("review_limit")) else None
    if validate_live:
        for fields, summary in [*review_items, *problem_items]:
            record_entry(
                forge, config, issue_ref, fields["kind"],
                {k: v for k, v in fields.items() if k not in {"v", "kind", "by", "at"}},
                summary, cwd=cwd, claim_id=claim_id, verified_brief_rec=brief_rec, dry_run=True,
                write_log=wl_store, pre_folded=pre_folded,
            )

    extra_refs = [r for r in (getattr(args, "refs", None) or "").split(",") if r]
    base_refs = [bkey] + [er for er in extra_refs if er != bkey]
    if design_fields is not None and not is_late and design_fields["key"] not in base_refs:
        base_refs.append(design_fields["key"])

    if not is_late and observe_delivery:
        status = meta.get("status")
        completing = status == "完成" or (status == "待确认" and meta.get("after_confirm") == "完成")
        meta.update(
            _observe_delivery_pr(
                issue,
                unit_id,
                attempt,
                completing=completing,
                folded=base_folded,
                issue_ref=issue_ref,
            )
        )
    elif not is_late and delivery_fields is not None:
        meta.update(delivery_fields)
    receipt_rec = {**meta, "by": ctx.role, "refs": base_refs}
    validate_review_timestamps(
        [rec["at"] for rec, _ in review_items], receipt_rec["at"],
        first_explicit=bool(review_items and review_items[0][0]["key"] in explicit), brief_at=brief_rec.get("at"),
    )
    validate_record(receipt_rec, body, require_receipt_evidence=validate_live)

    att_obj = (base_folded.unit_attempts.get(unit_id) or {}).get(attempt)
    if not is_late:
        overlaid_reviews = [rf for rf, _ in review_items]
        rev_lim_hit, _ = evaluate_reviews_against_limit(overlaid_reviews, eff_limit)
        if att_obj and review_limit_exceeded(base_folded.plan, att_obj):
            rev_lim_hit = True
        latest_rev = overlaid_reviews[-1] if overlaid_reviews else (att_obj.reviews[-1] if (att_obj and att_obj.reviews) else None)
        eff_probs = {pid: (fp.triage, fp.state) for pid, fp in base_folded.problems.items()}
        for pf, _ in problem_items:
            eff_probs[pf["pid"]] = (pf["triage"], pf["state"])
        overlaid_pending = [
            {"pid": pid, "triage": tr, "state": st}
            for pid, (tr, st) in sorted(eff_probs.items())
            if st != "关闭" and ((tr == "修" and st == "待修") or tr in {"有争议", "改设计"})
        ]
        validate_receipt_against_context(
            receipt_rec,
            brief_rec,
            overlaid_pending,
            latest_review=latest_rev,
            review_limit_hit=rev_lim_hit,
            require_delivery_review=require_delivery_review,
        )

    comments: list[tuple[dict[str, Any], str]] = []
    if not is_late:
        if design_fields is not None and design_content is not None:
            comments.append(({"v": 1, "kind": "design", "by": ctx.role, "at": bundle_now, **design_fields}, design_body_msg))
        comments.extend(review_items)
        comments.extend(problem_items)
    comments.append((receipt_rec, body))

    planned_keys = [rec["key"] for rec, _ in comments]
    title_for_render = render_title if render_title is not None else str(issue.get("title") or "")
    guard = outbound_guard(config, issue_ref, participants=resolve_issue_participating_repos(base_folded))
    assert_rendered_records_no_local_path_leaks(
        comments, render_title=title_for_render, design_content=None if is_late else design_content,
        guard=guard if validate_live else None,
        context=f"提交回执 {issue_ref}",
    )
    planned_sem_hashes: dict[str, str] = {}
    for rec_obj, rec_body in comments:
        sh = comment_semantic_hash({"body": render_record_comment(title_for_render, rec_obj, rec_body)})
        if not sh:
            raise ValidationError(f"无法计算记录 {rec_obj['key']!r} 的语义哈希")
        planned_sem_hashes[rec_obj["key"]] = sh

    target_body_sha256 = issue_body_sha256(design_content) if (design_content is not None and not is_late) else None
    return _PlannedBundle(
        comments=comments,
        design_content=None if is_late else design_content,
        design_short_hash=None if is_late else design_short_hash,
        target_body_sha256=target_body_sha256,
        planned_keys=planned_keys,
        explicit_review_timestamps=explicit,
        planned_semantic_hashes=planned_sem_hashes,
        is_late=is_late,
        extra_refs=extra_refs,
        companion_doc=None if is_late else companion_doc,
        oversized_split=None if is_late else oversized_split,
    )
