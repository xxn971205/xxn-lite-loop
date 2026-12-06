"""Receipt submission command (`loop receipt`) with Astra B3 4-state resume engine,
B4 per-issue locking, 3-stage commit boundaries, and shlex-quoted recovery guidance."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from .design_doc import expected_repos_for_issue, prepare_design_submission, write_companion_file
from .engine import evaluate_reviews_against_limit, fold_issue, is_merge_unit, review_limit_exceeded
from .forge import ForgeError, ForgeNetworkError, ForgeRateLimitError
from .receipt_intent import (
    ReceiptIntentStore,
    find_logged_terminal_receipt,
    immediate_readback_match,
    resolve_post_settle_seconds,
    settle_pending_intent,
    verify_intent_body_integrity,
    verify_intent_bound_items,
)
from .schema import (
    ValidationError,
    is_cwd_within_brief_workdir,
    is_valid_pid,
    parse_comment_record,
    parse_markdown_frontmatter,
    render_record_comment,
    validate_receipt_against_context,
    validate_record,
)
from .store import now_iso, parse_fq_key
from .write_log import (
    WriteLogStore,
    comment_semantic_hash,
    content_digest,
    find_verified_duplicate_cids,
    resolve_trusted_voided_ids,
)
from .write_ops import (
    CommitStageError,
    _append_write_log,
    _is_late_before_delivery,
    _issue_lock_for,
    _require_workdir_ctx,
    _resolve_fallback_dir,
    _resolve_fq_record,
    _resolve_write_log,
    _try_nonfatal_sync,
    format_void_recovery,
    raise_stage_b_partial_remote_error,
    record_entry,
)

__all__ = ["cmd_receipt"]


@dataclass
class _PlannedBundle:
    comments: list[tuple[dict[str, Any], str]]
    design_content: str | None
    design_short_hash: str | None
    expected_old_body_sha256: str
    target_body_sha256: str | None
    planned_keys: list[str]
    planned_semantic_hashes: dict[str, str]
    bundle_digest: str
    is_late: bool
    extra_refs: list[str]
    companion_doc: str | None = None
    oversized_split: dict[str, Any] | None = None


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _format_receipt_retry_cmd(args: argparse.Namespace) -> str:
    """Format a POSIX shell-quoted `loop receipt` retry command with shlex.quote and `--refs` passthrough."""
    parts = ["loop", "receipt", "--brief", shlex.quote(str(args.brief)), "--file", shlex.quote(str(args.file))]
    if getattr(args, "design_file", None):
        parts.extend(["--design-file", shlex.quote(str(args.design_file))])
    if getattr(args, "max_chars", None) is not None:
        parts.extend(["--max-chars", str(args.max_chars)])
    if getattr(args, "detail_link", None):
        parts.extend(["--detail-link", shlex.quote(str(args.detail_link))])
    if getattr(args, "companion_out", None):
        parts.extend(["--companion-out", shlex.quote(str(args.companion_out))])
    if getattr(args, "refs", None):
        parts.extend(["--refs", shlex.quote(str(args.refs))])
    return " ".join(parts)


def _intent_body_mutated(intent: dict[str, Any] | None, issue: dict[str, Any]) -> bool:
    if not intent:
        return False
    if intent.get("body_updated") is True:
        return True
    target_sha = intent.get("target_body_sha256")
    old_sha = intent.get("expected_old_body_sha256")
    return bool(
        target_sha
        and old_sha
        and target_sha != old_sha
        and _sha256_text(str(issue.get("body") or "")) == target_sha
    )


def _compute_bundle_digest(
    *, comments: list[tuple[dict[str, Any], str]], target_body_sha256: str | None, extra_refs: list[str], is_late: bool
) -> str:
    canonical_items = [{"record": {k: v for k, v in rec.items() if k != "at"}, "body": body} for rec, body in comments]
    payload = json.dumps(
        {"comments": canonical_items, "target_body_sha256": target_body_sha256, "extra_refs": list(extra_refs), "is_late": bool(is_late)},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return _sha256_text(payload)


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
) -> _PlannedBundle:
    """Parse input files, plan all comments for this receipt bundle, and run Stage A validation."""
    unit_id, attempt, bkey = brief_rec.get("stage") or "", brief_rec.get("attempt"), brief_rec["key"]
    meta, body = parse_markdown_frontmatter(Path(args.file).read_text(encoding="utf-8"))
    if "by" in meta:
        raise ValidationError("公共字段 by 由脚本按工作目录推断，不允许手动填写（I5）")

    design_obj = meta.pop("design", None)
    design_file_fm = meta.pop("design_file", None)
    design_file_cli = getattr(args, "design_file", None)
    reviews_raw = meta.pop("reviews", None)
    problems_raw = meta.pop("problems", None)

    has_design = design_obj is not None or design_file_fm is not None or design_file_cli is not None
    if has_design and unit_id not in {"1", "2"}:
        raise ValidationError(f"只有阶段 1/2 的回执允许携带 design / --design-file，当前单元为 {unit_id!r}（R5-S1）")
    if reviews_raw is not None and not is_merge_unit(unit_id):
        raise ValidationError(f"只有交付小阶段（3.x）和修复批次（3.修-B<k>）允许携带 reviews，当前单元为 {unit_id!r}（R5-S1）")
    if problems_raw is not None and unit_id != "4":
        raise ValidationError(f"只有阶段 4 的回执允许携带 problems，当前单元为 {unit_id!r}（R5-S1）")

    max_chars = getattr(args, "max_chars", None)
    detail_link = getattr(args, "detail_link", None)
    companion_out = getattr(args, "companion_out", None)
    if max_chars is not None and not (detail_link or "").strip():
        raise ValidationError("指定 --max-chars 时必须同时提供非空 --detail-link（5.8）")

    design_content: str | None = None
    design_fields: dict[str, Any] | None = None
    design_short_hash: str | None = None
    design_body_msg = ""
    companion_doc: str | None = None
    oversized_split: dict[str, Any] | None = None
    if has_design:
        if design_file_cli or design_file_fm:
            raw_df = str(design_file_cli or design_file_fm)
            p_df = Path(raw_df) if Path(raw_df).is_absolute() else Path(cwd) / raw_df
            design_content, origin_val = p_df.read_text(encoding="utf-8"), raw_df
        elif isinstance(design_obj, dict):
            if not isinstance(design_obj.get("body"), str) or not design_obj["body"].strip():
                raise ValidationError("回执 design 字段必须为含非空 body 字符串的对象（R5-S1）")
            design_content, origin_val = design_obj["body"], str(design_obj.get("origin") or args.file)
        else:
            raise ValidationError("回执 design 字段格式非法，需为 {body, origin?} 对象或使用 --design-file（R5-S1）")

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
            "origin": origin_val or args.file, "missing": missing,
        }
        design_body_msg = f"随阶段 {unit_id} 回执更新设计文档 v{next_ver}（hash={full_hash}，missing={missing}）"
        if validate_live:
            record_entry(forge, config, issue_ref, "design", design_fields, design_body_msg, cwd=cwd, verified_brief_rec=brief_rec, dry_run=True, write_log=wl_store)
        else:
            validate_record({"v": 1, "kind": "design", "by": ctx.role, "at": now_iso(), **design_fields}, design_body_msg)

    eff_limit = int(base_folded.plan["review_limit"]) if (base_folded.plan and base_folded.plan.get("review_limit")) else None
    review_items: list[tuple[dict[str, Any], str]] = []
    if reviews_raw is not None:
        if not isinstance(reviews_raw, list):
            raise ValidationError("回执 reviews 必须为列表（R5-S1）")
        for idx_r, item in enumerate(reviews_raw, start=1):
            if not isinstance(item, dict):
                raise ValidationError(f"回执 reviews[{idx_r - 1}] 必须为对象（R5-S1）")
            rnd = item.get("round")
            if not isinstance(rnd, int) or isinstance(rnd, bool) or rnd != idx_r:
                raise ValidationError(f"回执 reviews[{idx_r - 1}].round={rnd!r} 非法：轮次必须从 1 起连续递增（期望 {idx_r}）（R5-S1）")
            r_summary = str(item.get("summary") or f"第 {rnd} 轮代码评审")
            r_fields: dict[str, Any] = {
                "v": 1, "kind": "review", "key": f"review:{unit_id}#{attempt}-r{rnd}", "by": ctx.role,
                "stage": unit_id, "attempt": attempt, "refs": [bkey], "round": rnd,
                "pass": item.get("pass"), "blocking": item.get("blocking"), "at": now_iso(),
            }
            if validate_live:
                record_entry(
                    forge, config, issue_ref, "review",
                    {k: v for k, v in r_fields.items() if k not in {"v", "kind", "by", "at"}},
                    r_summary, cwd=cwd, verified_brief_rec=brief_rec, dry_run=True, write_log=wl_store,
                )
            else:
                validate_record(r_fields, r_summary)
            review_items.append((r_fields, r_summary))

    problem_items: list[tuple[dict[str, Any], str]] = []
    if problems_raw is not None:
        if not isinstance(problems_raw, list):
            raise ValidationError("回执 problems 必须为列表（R5-S1）")
        seq_counts: dict[str, int] = {}
        for idx_p, item in enumerate(problems_raw):
            if not isinstance(item, dict):
                raise ValidationError(f"回执 problems[{idx_p}] 必须为对象（R5-S1）")
            pid = item.get("pid")
            if not is_valid_pid(pid):
                raise ValidationError(f"回执 problems[{idx_p}].pid={pid!r} 非法（5.1/R5-S1）")
            prev_cnt = seq_counts.get(pid, sum(1 for r in base_folded.records if r["kind"] == "problem" and r.get("pid") == pid))
            seq_counts[pid] = prev_cnt + 1
            p_fields: dict[str, Any] = {
                "v": 1, "kind": "problem", "key": f"problem:{pid}:{prev_cnt + 1}", "by": ctx.role,
                "stage": unit_id, "attempt": attempt, "refs": [bkey], "pid": pid,
                "triage": item.get("triage"), "state": item.get("state"), "baseline": item.get("baseline"), "at": now_iso(),
            }
            if item.get("repro") is not None:
                p_fields["repro"] = str(item["repro"])
            p_body = str(item.get("body") or item.get("repro") or f"阶段 4 登记/更新问题 {pid}")
            if validate_live:
                record_entry(
                    forge, config, issue_ref, "problem",
                    {k: v for k, v in p_fields.items() if k not in {"v", "kind", "by", "at"}},
                    p_body, cwd=cwd, verified_brief_rec=brief_rec, dry_run=True, write_log=wl_store,
                )
            else:
                validate_record(p_fields, p_body)
            problem_items.append((p_fields, p_body))

    extra_refs = [r for r in (getattr(args, "refs", None) or "").split(",") if r]
    base_refs = [bkey] + [er for er in extra_refs if er != bkey]
    if design_fields is not None and not is_late and design_fields["key"] not in base_refs:
        base_refs.append(design_fields["key"])

    meta.pop("late", None)
    if is_late:
        meta["late"] = True
    meta.update({"stage": unit_id, "attempt": attempt, "refs": base_refs})
    meta.setdefault("key", f"receipt:{unit_id}#{attempt}")

    receipt_rec = {**meta, "v": 1, "kind": "receipt", "by": ctx.role}
    receipt_rec.setdefault("at", now_iso())
    validate_record(receipt_rec, body)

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
        validate_receipt_against_context(receipt_rec, brief_rec, overlaid_pending, latest_review=latest_rev, review_limit_hit=rev_lim_hit)

    comments: list[tuple[dict[str, Any], str]] = []
    if not is_late:
        if design_fields is not None and design_content is not None:
            comments.append(({"v": 1, "kind": "design", "by": ctx.role, "at": now_iso(), **design_fields}, design_body_msg))
        comments.extend(review_items)
        comments.extend(problem_items)
    comments.append((receipt_rec, body))

    planned_keys = [rec["key"] for rec, _ in comments]
    title_for_render = render_title if render_title is not None else str(issue.get("title") or "")
    planned_sem_hashes: dict[str, str] = {}
    for rec_obj, rec_body in comments:
        sh = comment_semantic_hash({"body": render_record_comment(title_for_render, rec_obj, rec_body)})
        if not sh:
            raise ValidationError(f"无法计算记录 {rec_obj['key']!r} 的语义哈希")
        planned_sem_hashes[rec_obj["key"]] = sh

    expected_old_body_sha256 = _sha256_text(str(issue.get("body") or ""))
    target_body_sha256 = _sha256_text(design_content) if (design_content is not None and not is_late) else None
    bundle_digest = _compute_bundle_digest(comments=comments, target_body_sha256=target_body_sha256, extra_refs=extra_refs, is_late=is_late)
    return _PlannedBundle(
        comments=comments,
        design_content=None if is_late else design_content,
        design_short_hash=None if is_late else design_short_hash,
        expected_old_body_sha256=expected_old_body_sha256,
        target_body_sha256=target_body_sha256,
        planned_keys=planned_keys,
        planned_semantic_hashes=planned_sem_hashes,
        bundle_digest=bundle_digest,
        is_late=is_late,
        extra_refs=extra_refs,
        companion_doc=None if is_late else companion_doc,
        oversized_split=None if is_late else oversized_split,
    )


def _validate_existing_intent_and_partials(
    *,
    intent: dict[str, Any],
    planned: _PlannedBundle,
    issue: dict[str, Any],
    owner: str,
    brief_rec: dict[str, Any],
    partials: list[tuple[dict[str, Any], dict[str, Any]]],
    receipts: list[tuple[dict[str, Any], dict[str, Any]]],
    logged: dict[int, dict[str, Any]],
    voided_ids: set[int],
) -> None:
    if intent.get("aborted_by_stop_trigger") is True:
        raise ValidationError(f"简报 {brief_rec['key']} 的在途回执已因叫停或状态变更中止，无法继续续写（B3/I4）")
    if intent.get("workdir") != brief_rec.get("workdir"):
        raise ValidationError("在途意图记录的 workdir 与简报不一致，拒绝续写（I5/B3）")
    if planned.bundle_digest != intent.get("bundle_digest"):
        raise ValidationError("重试输入与首次中断时记录的回执/设计内容不一致，拒绝续写（B3）")

    require_target = bool(intent.get("body_updated") is True or partials or receipts)
    ok_body, body_err = verify_intent_body_integrity(intent, issue, require_target=require_target)
    if not ok_body:
        raise ValidationError(f"{body_err}，拒绝续写（B3/B5）")

    verify_intent_bound_items(intent, issue, owner, logged, voided_ids)

    pre_max = int(intent.get("pre_write_max_comment_id", 0))
    planned_key_set = set(intent.get("planned_keys") or [])
    planned_hashes = intent.get("planned_semantic_hashes") or {}
    items = intent.get("items") or {}
    for c, rec in [*partials, *receipts]:
        cid, rkey = int(c["id"]), rec.get("key")
        if cid <= pre_max or rkey not in planned_key_set:
            raise ValidationError(f"检测到不属于本在途意图的孤儿评论 #{cid}（{rkey}），拒绝洗白（B3）")
        if comment_semantic_hash(c) != planned_hashes.get(rkey):
            raise ValidationError(f"在途评论 #{cid}（{rkey}）语义内容与意图不符，拒绝续写（B3）")
        istate = (items.get(rkey) or {}).get("state")
        is_logged = cid in logged and logged[cid].get("digest") == content_digest(str(c.get("body", "")))
        if not is_logged and istate not in {"delivery_unknown", "landed_unlogged"}:
            raise ValidationError(f"检测到未经本机发送的孤儿评论 #{cid}（{rkey}，状态={istate!r}），拒绝洗白（B3）")


def _build_new_intent(
    *,
    fq_brief: str,
    issue_ref: str,
    issue_title: str,
    unit_id: str,
    attempt: int,
    role: str,
    workdir: Any,
    pre_max: int,
    planned: _PlannedBundle,
) -> dict[str, Any]:
    return {
        "fq_brief": fq_brief, "issue": issue_ref, "issue_title": issue_title, "unit": unit_id, "attempt": attempt,
        "by": role, "workdir": workdir, "bundle_digest": planned.bundle_digest, "pre_write_max_comment_id": pre_max,
        "expected_old_body_sha256": planned.expected_old_body_sha256, "target_body_sha256": planned.target_body_sha256,
        "design_short_hash": planned.design_short_hash, "body_updated": False, "planned_keys": list(planned.planned_keys),
        "planned_semantic_hashes": dict(planned.planned_semantic_hashes),
        "items": {k: {"state": "unsent", "attempted_at": None, "comment_id": None, "resend_of": None} for k in planned.planned_keys},
        "created_at": now_iso(), "aborted_by_stop_trigger": False, "is_late": planned.is_late,
    }


def cmd_receipt(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
) -> int:
    """Astra B3 4-state resumable `loop receipt` with B4 per-issue lock and 3-stage commit boundaries."""
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
    if ctx.role not in {"阶段", "修复", "复盘"}:
        raise ValidationError(f"loop receipt 只能由阶段/修复/复盘会话执行，当前目录角色为 {ctx.role!r}（I5/R5-S1）")
    resolve_post_settle_seconds(config)
    try:
        lock_issue_ref, _ = parse_fq_key(args.brief)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    wl_store = _resolve_write_log(write_log, forge=forge)
    hstore = host_store if host_store is not None else forge
    intent_store = ReceiptIntentStore(fallback_dir=_resolve_fallback_dir(wl_store, forge=forge))
    retry_cmd = _format_receipt_retry_cmd(args)

    with _issue_lock_for(lock_issue_ref, write_log=wl_store, forge=forge):
        pre_intent = intent_store.load(args.brief)
        pre_intent_has_remote = False
        pre_intent_body_mutated = False
        pre_intent_landed: list[int] = []
        if isinstance(pre_intent, dict) and is_cwd_within_brief_workdir(cwd, pre_intent.get("workdir")):
            pre_intent_body_mutated = bool(pre_intent.get("body_updated") is True)
            pre_items = pre_intent.get("items") or {}
            if isinstance(pre_items, dict):
                for k in pre_intent.get("planned_keys") or []:
                    it = pre_items.get(k)
                    if isinstance(it, dict):
                        cid_v = it.get("comment_id")
                        if isinstance(cid_v, int) and not isinstance(cid_v, bool):
                            pre_intent_landed.append(cid_v)
                        if it.get("state") in {"committed", "landed_unlogged", "delivery_unknown"} or bool(it.get("resend_of")):
                            pre_intent_has_remote = True
            if pre_intent_body_mutated or pre_intent_landed:
                pre_intent_has_remote = True

        try:
            forge.refresh()
            if hstore is not forge and hasattr(hstore, "refresh"):
                hstore.refresh()

            issue_ref, brief_rec = _resolve_fq_record(forge, config, args.brief, write_log=wl_store)
            if brief_rec["kind"] != "brief":
                raise ValidationError(f"--brief 指向的 {args.brief!r} 不是 brief 记录")
            if ctx.issue_ref and (ctx.issue_ref.lower() != issue_ref.lower() if ctx.is_windows else ctx.issue_ref != issue_ref):
                raise ValidationError(f"单元会话工作目录所属需求为 {ctx.issue_ref!r}，不能写入目标需求 {issue_ref!r}（I5 R4-N12）")
            if not is_cwd_within_brief_workdir(cwd, brief_rec.get("workdir")):
                raise ValidationError(f"当前工作目录 {cwd!r} 不在简报 {args.brief} 的 workdir {brief_rec.get('workdir')!r} 内（I5）")

            owner, issue = config["owner"], forge.get_issue(issue_ref)
        except ForgeError as exc:
            if pre_intent_has_remote and not isinstance(exc, (ForgeNetworkError, ForgeRateLimitError)):
                entry_recovery = (
                    f"需求 {lock_issue_ref} 已有在途回执写入，排查权限或平台状态后请在原工作目录重跑 `{retry_cmd}` "
                    f"或由搭档或调度执行 `loop sync --issue {shlex.quote(lock_issue_ref)}`"
                )
                raise_stage_b_partial_remote_error(
                    lock_issue_ref, pre_intent_landed, exc, mutated_body=pre_intent_body_mutated, recovery_override=entry_recovery
                )
            raise
        unit_id, attempt, bkey = brief_rec.get("stage") or "", brief_rec.get("attempt"), brief_rec["key"]
        fq_brief, receipt_key = f"{issue_ref}:{bkey}", f"receipt:{unit_id}#{attempt}"

        wl_store.verify_writable()
        all_entries = wl_store.load_all_entries()
        logged = {
            int(e["comment_id"]): e for e in all_entries
            if e.get("issue") == issue_ref and isinstance(e.get("comment_id"), int) and not isinstance(e.get("comment_id"), bool)
        }
        voided_ids, untrusted_voids = resolve_trusted_voided_ids(issue, owner, logged, require_logged=True)
        verified_dups = find_verified_duplicate_cids(issue, owner, all_entries, voided_ids=voided_ids)
        existing_intent = intent_store.load(fq_brief)

        if existing_intent is not None and existing_intent.get("aborted_by_stop_trigger") is not True:
            logged_rc = find_logged_terminal_receipt(issue, owner, receipt_key, existing_intent, logged, voided_ids)
            if logged_rc is not None:
                pre_max = int(existing_intent.get("pre_write_max_comment_id", 0))
                pre_issue = {**issue, "comments": [c for c in issue.get("comments", []) if isinstance(c.get("id"), int) and c["id"] <= pre_max]}
                pre_folded = fold_issue(pre_issue, owner, exclude_comment_ids=(verified_dups | untrusted_voids) or None)
                was_late = bool(existing_intent.get("is_late")) or bool((parse_comment_record(logged_rc) or {}).get("late") is True)
                cleanup_bundle = _build_planned_bundle(
                    args=args, forge=forge, config=config, issue=issue, issue_ref=issue_ref, base_folded=pre_folded,
                    brief_rec=brief_rec, ctx=ctx, cwd=cwd, wl_store=wl_store, is_late=was_late, validate_live=False,
                    render_title=existing_intent.get("issue_title") or str(issue.get("title") or ""),
                )
                if existing_intent.get("workdir") != brief_rec.get("workdir") or cleanup_bundle.bundle_digest != existing_intent.get("bundle_digest"):
                    raise ValidationError("清理残留回执意图时核对原输入或 workdir 不符，拒绝清理（I5/B3）")
                ok_clean_body, clean_body_err = verify_intent_body_integrity(
                    existing_intent, issue, require_target=bool(existing_intent.get("target_body_sha256"))
                )
                if not ok_clean_body:
                    raise ValidationError(f"清理残留回执意图时核对正文摘要失败（{clean_body_err}），拒绝清理（B3/B5）")
                w_comp = (
                    write_companion_file(cleanup_bundle.companion_doc, getattr(args, "companion_out", None), cwd=cwd)
                    if (not cleanup_bundle.is_late and cleanup_bundle.oversized_split is not None)
                    else None
                )
                intent_store.delete(fq_brief)
                if not cleanup_bundle.is_late and cleanup_bundle.oversized_split is not None:
                    print(json.dumps({"url": logged_rc["url"], "status": "已恢复", "oversized_split": {**cleanup_bundle.oversized_split, "companion_out": w_comp}}, ensure_ascii=False))
                else:
                    print(f"{logged_rc['url']}\t已恢复")
                return 0

        full_folded = fold_issue(issue, owner, exclude_comment_ids=(verified_dups | untrusted_voids) or None)
        if f"stopped:{bkey}" in full_folded.by_key:
            raise ValidationError("该简报已记 stopped，不再收任何回执或记录（I4/I5/R5-H1）")

        existing_partials, existing_receipts = _collect_unit_attempt_comments(
            issue, owner, unit_id, attempt, voided_ids=voided_ids, verified_dups=verified_dups
        )
        if existing_intent is None:
            if receipt_key in full_folded.by_key:
                raise ValidationError(f"简报 {bkey} 已提交过回执，写权限已冻结，禁止二次提交（R5-H1/R5-S1）")
            if existing_partials:
                raise ValidationError(f"检测到无在途意图的孤儿工作会话子评论 {[int(c['id']) for c, _ in existing_partials]}，拒绝洗白写入（B3/R5-S1）")

        resend_ready_keys: set[str] = set()
        written_comp: str | None = None
        if existing_intent is not None:
            own_cids = {int(c["id"]) for c, _ in [*existing_partials, *existing_receipts]}
            base_folded = fold_issue(issue, owner, exclude_comment_ids=(own_cids | verified_dups | untrusted_voids) or None)
            frozen_title = str(existing_intent.get("issue_title") or issue.get("title") or "")
            planned = _build_planned_bundle(
                args=args, forge=forge, config=config, issue=issue, issue_ref=issue_ref, base_folded=base_folded,
                brief_rec=brief_rec, ctx=ctx, cwd=cwd, wl_store=wl_store, is_late=bool(existing_intent.get("is_late")),
                validate_live=not bool(existing_receipts), render_title=frozen_title,
            )
            _validate_existing_intent_and_partials(
                intent=existing_intent, planned=planned, issue=issue, owner=owner, brief_rec=brief_rec,
                partials=existing_partials, receipts=existing_receipts, logged=logged, voided_ids=voided_ids,
            )
            # Settlement can write both the log and the intent.
            if not planned.is_late and planned.oversized_split is not None:
                written_comp = write_companion_file(planned.companion_doc, getattr(args, "companion_out", None), cwd=cwd)
            pre_body_mutated = _intent_body_mutated(existing_intent, issue)
            pre_landed = [
                int(it["comment_id"]) for k in planned.planned_keys
                if isinstance(it := (existing_intent.get("items") or {}).get(k), dict) and isinstance(it.get("comment_id"), int)
            ]
            pre_has_remote = bool(
                pre_body_mutated
                or pre_landed
                or any(
                    isinstance(it := (existing_intent.get("items") or {}).get(k), dict)
                    and (it.get("state") in {"committed", "landed_unlogged", "delivery_unknown"} or bool(it.get("resend_of")))
                    for k in planned.planned_keys
                )
            )
            try:
                settle_res = settle_pending_intent(forge, wl_store, intent_store, existing_intent, issue, owner, config, allow_resend=True)
            except OSError as exc:
                cur_landed = [
                    int(it["comment_id"]) for k in planned.planned_keys
                    if isinstance(it := (existing_intent.get("items") or {}).get(k), dict) and isinstance(it.get("comment_id"), int)
                ]
                raise CommitStageError(
                    f"阶段 B 结算在途回执补记 write-log.jsonl 失败：{exc}", exit_code=3, stage="B", issue_ref=issue_ref,
                    landed_comment_ids=cur_landed,
                    recovery=f"修复磁盘后在原工作目录重跑 `{retry_cmd}` 或由搭档或调度执行 `loop sync --issue {shlex.quote(issue_ref)}` 补账",
                    cause=exc,
                ) from exc
            except ForgeError as exc:
                if not pre_has_remote:
                    raise
                body_rec = (
                    f"需求 {issue_ref} 正文已更新但回执/设计评论未落盘，请核对正文后在原工作目录重跑 `{retry_cmd}`"
                    if (pre_body_mutated and not pre_landed)
                    else f"请先核查需求 {issue_ref} 平台状态，再按需在原工作目录重跑 `{retry_cmd}` 或由搭档或调度执行 `loop sync --issue {shlex.quote(issue_ref)}`"
                )
                raise_stage_b_partial_remote_error(issue_ref, pre_landed, exc, mutated_body=pre_body_mutated, recovery_override=body_rec)
            issue, intent = settle_res.issue, settle_res.intent
            resend_ready_keys = set(settle_res.resend_allowed_keys)
            if settle_res.exhausted_resend_keys:
                raise CommitStageError(
                    f"在途回执项 {settle_res.exhausted_resend_keys} 已重发一次仍未在平台确认，停止自动重发，请人工核查平台评论",
                    exit_code=4, stage="B", issue_ref=issue_ref,
                    recovery=f"请先核查需求 {issue_ref} 平台评论是否已落盘，再按需由搭档或调度执行 `loop sync --issue {shlex.quote(issue_ref)}` 或人工介入",
                    details={"exhausted_resend_keys": settle_res.exhausted_resend_keys},
                )
            if settle_res.network_retry_keys or settle_res.settle_wait_keys:
                raise CommitStageError(
                    f"在途回执项尚未超过确认等待窗口或回读暂不可用（settle_wait={settle_res.settle_wait_keys}, retry={settle_res.network_retry_keys}），本次零 POST",
                    exit_code=3, stage="B", issue_ref=issue_ref, recovery=f"请稍后在原工作目录原样重跑 `{retry_cmd}`",
                    details={"settle_wait_keys": settle_res.settle_wait_keys, "network_retry_keys": settle_res.network_retry_keys},
                )
            if settle_res.all_committed:
                rc_cid = int(intent["items"][receipt_key]["comment_id"])
                rc_url = next((str(c.get("url", "")) for c in issue.get("comments", []) if c.get("id") == rc_cid), "")
                intent_store.delete(fq_brief)
                _try_nonfatal_sync(forge, issue_ref, owner, write_log=wl_store)
                if not planned.is_late and planned.oversized_split is not None:
                    print(json.dumps({"url": rc_url, "status": "已恢复", "oversized_split": {**planned.oversized_split, "companion_out": written_comp}}, ensure_ascii=False))
                else:
                    print(f"{rc_url}\t已恢复")
                return 0
            was_resumed = True
        else:
            att_obj = (full_folded.unit_attempts.get(unit_id) or {}).get(attempt)
            is_late = _is_late_before_delivery(forge, config, full_folded, unit_id, attempt, att_obj, host_store=hstore)
            planned = _build_planned_bundle(
                args=args, forge=forge, config=config, issue=issue, issue_ref=issue_ref, base_folded=full_folded,
                brief_rec=brief_rec, ctx=ctx, cwd=cwd, wl_store=wl_store, is_late=is_late,
            )
            if not planned.is_late and planned.oversized_split is not None:
                written_comp = write_companion_file(planned.companion_doc, getattr(args, "companion_out", None), cwd=cwd)
            pre_max = max((int(c["id"]) for c in issue.get("comments", []) if isinstance(c.get("id"), int) and not isinstance(c.get("id"), bool)), default=0)
            intent = _build_new_intent(
                fq_brief=fq_brief, issue_ref=issue_ref, issue_title=str(issue.get("title") or ""), unit_id=unit_id,
                attempt=attempt, role=ctx.role, workdir=brief_rec.get("workdir"), pre_max=pre_max, planned=planned,
            )
            try:
                intent_store.save(intent)
            except OSError as exc:
                raise CommitStageError(
                    f"阶段 B 持久化回执在途意图文件失败：{exc}", exit_code=4, stage="B", issue_ref=issue_ref,
                    recovery=f"请修复本机磁盘权限或空间后在原工作目录重试 `{retry_cmd}`", cause=exc,
                ) from exc
            was_resumed = False

        mutated_body = _intent_body_mutated(existing_intent, issue) if was_resumed else False
        landed_cids: list[int] = [
            int(it["comment_id"]) for k in planned.planned_keys
            if isinstance(it := intent["items"].get(k), dict) and isinstance(it.get("comment_id"), int)
        ]

        def _has_any_side_effect_or_inflight() -> bool:
            return bool(
                mutated_body
                or _intent_body_mutated(intent, issue)
                or landed_cids
                or any(
                    isinstance(it := intent["items"].get(k), dict)
                    and (it.get("state") in {"committed", "landed_unlogged", "delivery_unknown"} or bool(it.get("resend_of")))
                    for k in planned.planned_keys
                )
            )

        def _raise_stage_b_forge_error(exc: ForgeError, *, context_msg: str) -> NoReturn:
            body_rec = (
                f"需求 {issue_ref} 正文已更新但回执/设计评论未落盘，请核对正文后在原工作目录重跑 `{retry_cmd}`"
                if (mutated_body and not landed_cids)
                else f"请先核查需求 {issue_ref} 平台状态，再按需在原工作目录重跑 `{retry_cmd}` 或由搭档或调度执行 `loop sync --issue {shlex.quote(issue_ref)}`"
            )
            if isinstance(exc, (ForgeNetworkError, ForgeRateLimitError)):
                raise CommitStageError(
                    f"阶段 B {context_msg}遇到可重试平台错误：{exc}",
                    exit_code=3, stage="B", issue_ref=issue_ref, landed_comment_ids=landed_cids,
                    recovery=f"请稍后在原工作目录原样重跑 `{retry_cmd}`",
                    details={"mutated_body": mutated_body} if mutated_body else None,
                    cause=exc,
                ) from exc
            raise_stage_b_partial_remote_error(
                issue_ref, landed_cids, exc, mutated_body=mutated_body, recovery_override=body_rec
            )

        def _abort_with_stop_trigger(reason_msg: str) -> NoReturn:
            intent["aborted_by_stop_trigger"] = True
            try:
                intent_store.save(intent)
            except OSError:
                pass
            recovery_msg = (
                format_void_recovery(issue_ref, landed_cids) if landed_cids
                else f"需求 {issue_ref} 正文已更新或在途项已发出期间发生叫停/状态变更，请核对平台状态并由搭档介入处理"
            )
            raise CommitStageError(
                f"{reason_msg}：{recovery_msg}",
                exit_code=4, stage="B", issue_ref=issue_ref, landed_comment_ids=landed_cids, recovery=recovery_msg,
                details={"aborted_by_stop_trigger": True, "mutated_body": mutated_body},
            )

        def _recheck_stop_trigger_before_commit(*, sealing_terminal: bool = False) -> None:
            nonlocal issue, planned
            if planned.is_late:
                return
            try:
                forge.refresh()
                if hstore is not forge and hasattr(hstore, "refresh"):
                    hstore.refresh()
                issue = forge.get_issue(issue_ref)
            except ForgeError as exc:
                if _has_any_side_effect_or_inflight():
                    _raise_stage_b_forge_error(exc, context_msg="封口前复核")
                raise
            require_target = bool(sealing_terminal or mutated_body or _intent_body_mutated(intent, issue))
            ok_body, body_err = verify_intent_body_integrity(intent, issue, require_target=require_target)
            if not ok_body:
                if _has_any_side_effect_or_inflight():
                    _abort_with_stop_trigger(f"在途回执封口前检测到需求正文被外部篡改（{body_err}），已中止封口")
                raise ValidationError(f"{body_err}，拒绝提交（B3/B5）")
            cur_all_entries = wl_store.load_all_entries()
            cur_logged = {
                int(e["comment_id"]): e
                for e in cur_all_entries
                if e.get("issue") == issue_ref and isinstance(e.get("comment_id"), int) and not isinstance(e.get("comment_id"), bool)
            }
            fresh_voided, fresh_untrusted_voids = resolve_trusted_voided_ids(issue, owner, cur_logged, require_logged=True)
            try:
                verify_intent_bound_items(
                    intent, issue, owner,
                    logged=cur_logged,
                    voided_ids=fresh_voided,
                )
            except ValidationError as exc:
                if _has_any_side_effect_or_inflight():
                    _abort_with_stop_trigger(f"在途回执封口前检测到已绑定评论被外部修改或作废（{exc}），已中止封口")
                raise
            cur_dups = find_verified_duplicate_cids(issue, owner, cur_all_entries, voided_ids=fresh_voided)
            p_list, r_list = _collect_unit_attempt_comments(issue, owner, unit_id, attempt, voided_ids=fresh_voided, verified_dups=cur_dups)
            own_cids = {int(c["id"]) for c, _ in [*p_list, *r_list] if int(c["id"]) > int(intent["pre_write_max_comment_id"])}
            fresh_base = fold_issue(issue, owner, exclude_comment_ids=(own_cids | cur_dups | fresh_untrusted_voids) or None)
            fresh_att = (fresh_base.unit_attempts.get(unit_id) or {}).get(attempt)
            try:
                stop_triggered = fresh_att is None or fresh_att.stopped is not None or _is_late_before_delivery(forge, config, fresh_base, unit_id, attempt, fresh_att, host_store=hstore)
            except ForgeError as exc:
                if _has_any_side_effect_or_inflight():
                    _raise_stage_b_forge_error(exc, context_msg="封口前复核叫停状态")
                raise
            if not stop_triggered:
                return
            if not _has_any_side_effect_or_inflight():
                late_planned = _build_planned_bundle(
                    args=args, forge=forge, config=config, issue=issue, issue_ref=issue_ref, base_folded=fresh_base,
                    brief_rec=brief_rec, ctx=ctx, cwd=cwd, wl_store=wl_store, is_late=True,
                    render_title=str(intent.get("issue_title") or issue.get("title") or ""),
                )
                planned = late_planned
                intent.update({
                    "bundle_digest": late_planned.bundle_digest, "target_body_sha256": None, "design_short_hash": None,
                    "planned_keys": list(late_planned.planned_keys), "planned_semantic_hashes": dict(late_planned.planned_semantic_hashes),
                    "items": {k: {"state": "unsent", "attempted_at": None, "comment_id": None, "resend_of": None} for k in late_planned.planned_keys},
                    "is_late": True,
                })
                intent_store.save(intent)
                return
            _abort_with_stop_trigger("在途回执封口前检测到叫停/坏记录/外部关单/状态变更，已中止封口（解除 trusted_inflight，禁止补写 late=True）")

        if was_resumed:
            _recheck_stop_trigger_before_commit(sealing_terminal=False)

        if not planned.is_late and planned.design_content is not None and planned.target_body_sha256 is not None:
            if _sha256_text(str(issue.get("body") or "")) != planned.target_body_sha256:
                try:
                    forge.update_issue(issue_ref, body=planned.design_content)
                except (ForgeNetworkError, ForgeRateLimitError) as exc:
                    raise CommitStageError(
                        f"阶段 B 更新需求正文时遇到可重试错误：{exc}", exit_code=3, stage="B", issue_ref=issue_ref,
                        landed_comment_ids=landed_cids, recovery=f"请稍后在原工作目录原样重跑 `{retry_cmd}`", cause=exc,
                    ) from exc
                except ForgeError as exc:
                    if not _has_any_side_effect_or_inflight():
                        intent_store.delete(fq_brief)
                        raise
                    _raise_stage_b_forge_error(exc, context_msg="更新需求正文")
                mutated_body = True
                intent["body_updated"] = True
                try:
                    intent_store.save(intent)
                except OSError as exc:
                    raise CommitStageError(
                        f"阶段 B 更新需求正文后落盘在途意图失败：{exc}", exit_code=4, stage="B", issue_ref=issue_ref,
                        landed_comment_ids=landed_cids,
                        recovery=f"需求 {issue_ref} 正文已更新，请修复磁盘后在原工作目录重跑 `{retry_cmd}`",
                        details={"mutated_body": True}, cause=exc,
                    ) from exc
                try:
                    issue = forge.get_issue(issue_ref)
                except ForgeError as exc:
                    _raise_stage_b_forge_error(exc, context_msg="更新需求正文后回读需求")

        terminal_comment: dict[str, Any] | None = None
        for rec_obj, rec_body in planned.comments:
            key = rec_obj["key"]
            item, sem_hash = intent["items"][key], intent["planned_semantic_hashes"][key]
            state = item.get("state")
            if state == "committed":
                if key == receipt_key and isinstance(item.get("comment_id"), int):
                    terminal_comment = next((c for c in issue.get("comments", []) if c.get("id") == item["comment_id"]), None)
                continue

            is_sendable = (
                state == "unsent"
                or (state == "not_delivered" and not item.get("resend_of"))
                or (state == "delivery_unknown" and key in resend_ready_keys and not item.get("resend_of"))
            )
            if not is_sendable:
                raise CommitStageError(
                    f"在途回执项 {key} 当前状态为 {state!r}（resend_of={item.get('resend_of')!r}），禁止再次发送 POST，请核查平台状态",
                    exit_code=4, stage="B", issue_ref=issue_ref, landed_comment_ids=landed_cids,
                    recovery=f"请先核查需求 {issue_ref} 平台评论是否已落盘，再按需由搭档或调度执行 `loop sync --issue {shlex.quote(issue_ref)}` 或人工介入",
                    details={"state": state, "key": key, "resend_of": item.get("resend_of")},
                )

            if key == receipt_key:
                _recheck_stop_trigger_before_commit(sealing_terminal=True)
                if planned.is_late:
                    rec_obj, rec_body = planned.comments[-1]
                    item, sem_hash = intent["items"][key], intent["planned_semantic_hashes"][key]

            render_title = str(intent.get("issue_title") or issue.get("title") or "")
            rendered = render_record_comment(render_title, rec_obj, rec_body)
            actual_render_sem = comment_semantic_hash({"body": rendered})
            if actual_render_sem != sem_hash:
                if _has_any_side_effect_or_inflight():
                    raise CommitStageError(
                        f"发送 {key} 前核对渲染语义哈希与在途意图不一致（expected={sem_hash}, actual={actual_render_sem}），拒绝发送",
                        exit_code=4, stage="B", issue_ref=issue_ref, landed_comment_ids=landed_cids,
                        recovery=f"请核对需求 {issue_ref} 平台状态与原输入后人工处理",
                    )
                raise ValidationError(f"发送 {key} 前核对渲染语义哈希与在途意图不一致，拒绝发送（B3）")

            orig_state = item.get("state")
            orig_attempted = item.get("attempted_at")
            orig_resend_of = item.get("resend_of")
            orig_outcome = item.get("attempt_outcome")
            if orig_state == "delivery_unknown" and orig_attempted and orig_outcome != "rejected":
                item["resend_of"] = orig_attempted
            item.pop("nonretryable_error", None)
            item.pop("attempt_outcome", None)
            item["state"], item["attempted_at"] = "delivery_unknown", now_iso()
            try:
                intent_store.save(intent)
            except OSError as exc:
                raise CommitStageError(
                    f"阶段 B 发送 {key} 前落盘在途意图失败：{exc}", exit_code=4, stage="B", issue_ref=issue_ref,
                    landed_comment_ids=landed_cids, recovery=f"修复磁盘后在原工作目录重跑 `{retry_cmd}`", cause=exc,
                ) from exc

            def _readback_after_uncertain(trigger_exc: ForgeError) -> dict[str, Any] | None:
                try:
                    cur_entries = wl_store.load_all_entries()
                except OSError as log_exc:
                    raise CommitStageError(
                        f"阶段 B 发送 {key} 后响应未确认且读取本机 write-log.jsonl 失败：{log_exc}",
                        exit_code=4, stage="B", issue_ref=issue_ref, landed_comment_ids=landed_cids,
                        recovery=(
                            f"修复磁盘或权限后请在原工作目录重跑 `{retry_cmd}` "
                            f"或由搭档或调度执行 `loop sync --issue {shlex.quote(issue_ref)}`"
                        ),
                        details={"state": "delivery_unknown", "key": key, "mutated_body": mutated_body, "trigger_error": str(trigger_exc)},
                        cause=log_exc,
                    ) from log_exc
                try:
                    return immediate_readback_match(
                        forge, issue_ref, owner, key=key, sem_hash=sem_hash,
                        pre_max=int(intent["pre_write_max_comment_id"]), logged_entries=cur_entries,
                    )
                except ForgeError as read_exc:
                    raise CommitStageError(
                        f"阶段 B 发送 {key} 后响应未确认且即时回读遭遇不可重试平台错误：{read_exc}",
                        exit_code=4, stage="B", issue_ref=issue_ref, landed_comment_ids=landed_cids,
                        recovery=(
                            f"请排查需求 {issue_ref} 权限或平台状态后在原工作目录重跑 `{retry_cmd}` "
                            f"或由搭档或调度执行 `loop sync --issue {shlex.quote(issue_ref)}`"
                        ),
                        details={"state": "delivery_unknown", "key": key, "mutated_body": mutated_body, "trigger_error": str(trigger_exc)},
                        cause=read_exc,
                    ) from read_exc

            posted_comment: dict[str, Any] | None = None
            try:
                posted_comment = forge.add_comment(issue_ref, owner, rendered)
            except ForgeNetworkError as exc:
                if exc.sent is False:
                    if orig_state == "delivery_unknown":
                        item["state"], item["attempted_at"], item["resend_of"] = "delivery_unknown", orig_attempted, orig_resend_of
                        if orig_outcome:
                            item["attempt_outcome"] = orig_outcome
                    else:
                        item["state"], item["attempted_at"], item["resend_of"] = "not_delivered", None, None
                    try:
                        intent_store.save(intent)
                    except OSError:
                        pass
                    raise CommitStageError(
                        f"阶段 B 连接前传输失败（{key} 未发出，已标记 {item['state']}）：{exc}", exit_code=3, stage="B",
                        issue_ref=issue_ref, landed_comment_ids=landed_cids,
                        recovery=f"网络恢复后可在原工作目录立即重跑 `{retry_cmd}`",
                        details={"state": item["state"], "key": key, "mutated_body": mutated_body}, cause=exc,
                    ) from exc
                posted_comment = _readback_after_uncertain(exc)
                if posted_comment is None:
                    raise CommitStageError(
                        f"阶段 B 发送 {key} 后响应未确认（已持久化 delivery_unknown）：{exc}", exit_code=3, stage="B",
                        issue_ref=issue_ref, landed_comment_ids=landed_cids,
                        recovery=f"请稍后在原工作目录原样重跑 `{retry_cmd}`（勿修改输入文件）",
                        details={"state": "delivery_unknown", "key": key, "mutated_body": mutated_body}, cause=exc,
                    ) from exc
            except ForgeRateLimitError as exc:
                posted_comment = _readback_after_uncertain(exc)
                if posted_comment is None:
                    raise CommitStageError(
                        f"阶段 B 发送 {key} 触发限流（已持久化 delivery_unknown）：{exc}", exit_code=3, stage="B",
                        issue_ref=issue_ref, landed_comment_ids=landed_cids,
                        recovery=f"请稍后在原工作目录原样重跑 `{retry_cmd}`",
                        details={"state": "delivery_unknown", "key": key, "mutated_body": mutated_body}, cause=exc,
                    ) from exc
            except ForgeError as exc:
                if not mutated_body and not landed_cids and not was_resumed and orig_state == "unsent" and not orig_resend_of:
                    intent_store.delete(fq_brief)
                    raise
                item["nonretryable_error"] = str(exc)
                if not item.get("resend_of"):
                    item["attempt_outcome"] = "rejected"
                try:
                    intent_store.save(intent)
                except OSError:
                    pass
                if item.get("resend_of"):
                    raise CommitStageError(
                        f"在途回执项 {key} 唯一一次重发遭遇不可重试平台错误：{exc}，停止自动重发，请人工核查平台评论",
                        exit_code=4, stage="B", issue_ref=issue_ref, landed_comment_ids=landed_cids,
                        recovery=(
                            f"请先核查需求 {issue_ref} 平台评论是否已落盘，再按需由搭档或调度执行 "
                            f"`loop sync --issue {shlex.quote(issue_ref)}` 或人工介入（原命令：`{retry_cmd}`）"
                        ),
                        details={"state": "delivery_unknown", "key": key, "resend_of": item["resend_of"], "mutated_body": mutated_body},
                        cause=exc,
                    ) from exc
                body_recovery = (
                    f"需求 {issue_ref} 正文已更新但回执/设计评论未落盘，请核对正文后在原工作目录重跑 `{retry_cmd}`"
                    if (mutated_body and not landed_cids)
                    else f"请先核查需求 {issue_ref} 平台状态，再按需在原工作目录重跑 `{retry_cmd}` 或由搭档或调度执行 `loop sync --issue {shlex.quote(issue_ref)}`"
                )
                raise_stage_b_partial_remote_error(issue_ref, landed_cids, exc, mutated_body=mutated_body, recovery_override=body_recovery)

            assert posted_comment is not None
            cid = int(posted_comment["id"])
            extra: dict[str, Any] = {
                "pre_write_max_comment_id": int(intent["pre_write_max_comment_id"]),
                "semantic_hash": sem_hash,
                "brief_key": fq_brief,
            }
            if item.get("resend_of"):
                extra["resend_of"] = item["resend_of"]
            try:
                _append_write_log(issue_ref, posted_comment, rec_obj, write_log=wl_store, extra=extra)
            except OSError as exc:
                if cid not in landed_cids:
                    landed_cids.append(cid)
                item["state"], item["comment_id"] = "landed_unlogged", cid
                try:
                    intent_store.save(intent)
                except OSError:
                    raise CommitStageError(
                        f"阶段 B 本机 write-log.jsonl 与意图文件均持久化失败（远端评论 #{cid} 已落盘于 {issue_ref}）：{exc}",
                        exit_code=4, stage="B", issue_ref=issue_ref, landed_comment_ids=landed_cids,
                        recovery=f"修复磁盘后请在原工作目录重跑 `{retry_cmd}` 或由搭档或调度执行 `loop sync --issue {shlex.quote(issue_ref)}` 补账；若无法恢复则 {format_void_recovery(issue_ref, landed_cids)}",
                        details={"state": "landed_unlogged", "key": key}, cause=exc,
                    ) from exc
                raise CommitStageError(
                    f"阶段 B 本机 write-log.jsonl 持久化失败（远端评论 #{cid} 已落盘并记入在途意图）：{exc}",
                    exit_code=3, stage="B", issue_ref=issue_ref, landed_comment_ids=landed_cids,
                    recovery=f"修复磁盘后请在原工作目录重跑 `{retry_cmd}` 或由搭档或调度执行 `loop sync --issue {shlex.quote(issue_ref)}` 补记日志",
                    details={"state": "landed_unlogged", "key": key}, cause=exc,
                ) from exc

            if cid not in landed_cids:
                landed_cids.append(cid)
            item["state"], item["comment_id"] = "committed", cid
            if key == receipt_key:
                terminal_comment = posted_comment
            try:
                intent_store.save(intent)
            except OSError as exc:
                if key != receipt_key:
                    raise CommitStageError(
                        f"阶段 B 评论 #{cid} 已入账但更新意图文件失败：{exc}", exit_code=4, stage="B",
                        issue_ref=issue_ref, landed_comment_ids=landed_cids, recovery=f"请修复磁盘后在原工作目录重跑 `{retry_cmd}`", cause=exc,
                    ) from exc

        intent_store.delete(fq_brief)
        _try_nonfatal_sync(forge, issue_ref, owner, write_log=wl_store)
        rc_url_final = str(terminal_comment["url"]) if terminal_comment is not None else ""
        if not planned.is_late and planned.oversized_split is not None:
            print(json.dumps({"url": rc_url_final, "status": "新记", "oversized_split": {**planned.oversized_split, "companion_out": written_comp}}, ensure_ascii=False))
        else:
            print(f"{rc_url_final}\t新记")
        return 0
