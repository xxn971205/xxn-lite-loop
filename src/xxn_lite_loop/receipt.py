"""Receipt submission command (`loop receipt`) with Astra B3 4-state resume engine,
B4 per-issue locking, 3-stage commit boundaries, and shlex-quoted recovery guidance."""

from __future__ import annotations

import argparse
import json
import os
import shlex
from typing import Any, NoReturn

from .body_hash import issue_body_matches_sha256
from .design_convert import write_companion_file
from .engine import fold_issue, is_merge_unit
from .forge import ForgeAuthorMismatchError, ForgeError, ForgeNetworkError, ForgeRateLimitError, now_iso, parse_fq_key
from .paths import is_cwd_within_brief_workdir
from .pr_hydration import hydrate_issue_prs
from .receipt_bundle import (
    _PlannedBundle,
    _build_new_intent,
    _build_planned_bundle,
    _build_planned_bundle_for_existing_intent,
    _collect_unit_attempt_comments,
    _compute_bundle_digest,
    _validate_existing_intent_and_partials,
)
from .receipt_intent import (
    ReceiptIntentStore,
    _format_receipt_retry_cmd,
    find_logged_terminal_receipt,
    immediate_readback_match,
    intent_body_mutated,
    mark_author_mismatch_on_intent,
    resolve_post_settle_seconds,
    settle_pending_intent,
    verify_intent_body_integrity,
    verify_intent_bound_items,
)
from .schema import (
    ValidationError,
    parse_comment_record,
    render_record_comment,
)
from .write_log import (
    WriteLogStore,
    comment_semantic_hash,
    find_verified_duplicate_cids,
    index_issue_entries,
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
    raise_stage_b_author_mismatch_error,
    raise_stage_b_partial_remote_error,
)

__all__ = ["cmd_receipt"]


def _observe_delivery_pr(issue: dict[str, Any], unit_id: str, attempt: int) -> dict[str, Any]:
    if not is_merge_unit(unit_id):
        return {}
    pr = (issue.get("prs") or {}).get(f"{unit_id}#{attempt}")
    if pr and not pr.get("error") and pr.get("pr") and pr.get("head"):
        return {"delivery_pr": {"pr": str(pr["pr"]), "head": str(pr["head"])}}
    return {"delivery_pr": None}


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

        all_entries = wl_store.load_all_entries()
        try:
            forge.refresh()
            if hstore is not forge and hasattr(hstore, "refresh"):
                hstore.refresh()

            issue_ref, brief_rec = _resolve_fq_record(
                forge, config, args.brief, write_log=wl_store, write_log_entries=all_entries
            )
            if brief_rec["kind"] != "brief":
                raise ValidationError(f"--brief 指向的 {args.brief!r} 不是 brief 记录")
            if ctx.issue_ref and (ctx.issue_ref.lower() != issue_ref.lower() if ctx.is_windows else ctx.issue_ref != issue_ref):
                raise ValidationError(f"单元会话工作目录所属需求为 {ctx.issue_ref!r}，不能写入目标需求 {issue_ref!r}（I5 R4-N12）")
            if not is_cwd_within_brief_workdir(cwd, brief_rec.get("workdir")):
                raise ValidationError(f"当前工作目录 {cwd!r} 不在简报 {args.brief} 的 workdir {brief_rec.get('workdir')!r} 内（I5）")

            owner, raw_issue = config["owner"], forge.get_issue(issue_ref)
            if isinstance(pre_intent, dict) and is_cwd_within_brief_workdir(cwd, pre_intent.get("workdir")):
                if intent_body_mutated(pre_intent, raw_issue):
                    pre_intent_body_mutated = True
                    pre_intent_has_remote = True
            logged = index_issue_entries(issue_ref, all_entries)
            voided_ids, untrusted_voids = resolve_trusted_voided_ids(raw_issue, owner, logged, require_logged=True)
            verified_dups = find_verified_duplicate_cids(raw_issue, owner, all_entries, voided_ids=voided_ids)
            try:
                issue = hydrate_issue_prs(
                    forge,
                    raw_issue,
                    owner,
                    write_log=wl_store,
                    verified_dup_cids=verified_dups,
                    untrusted_void_cids=untrusted_voids,
                )
            except (ValidationError, OSError) as exc:
                if pre_intent_has_remote:
                    raise CommitStageError(
                        f"阶段 B 恢复在途回执前读取本地待决合并状态失败：{exc}",
                        exit_code=4,
                        stage="B",
                        issue_ref=lock_issue_ref,
                        landed_comment_ids=pre_intent_landed,
                        recovery=(
                            f"修复本地待决合并或磁盘权限状态后请在原工作目录重跑 `{retry_cmd}` "
                            f"或由搭档或调度执行 `loop sync --issue {shlex.quote(lock_issue_ref)}`"
                        ),
                        details={"mutated_body": True} if pre_intent_body_mutated else None,
                        cause=exc,
                    ) from exc
                raise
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

        existing_intent = intent_store.load(fq_brief)

        if existing_intent is not None and existing_intent.get("aborted_by_stop_trigger") is not True:
            logged_rc = find_logged_terminal_receipt(issue, owner, receipt_key, existing_intent, logged, voided_ids)
            if logged_rc is not None:
                pre_max = int(existing_intent.get("pre_write_max_comment_id", 0))
                pre_issue = {**issue, "comments": [c for c in issue.get("comments", []) if isinstance(c.get("id"), int) and c["id"] <= pre_max]}
                pre_folded = fold_issue(pre_issue, owner, exclude_comment_ids=(verified_dups | untrusted_voids) or None)
                was_late = bool(existing_intent.get("is_late")) or bool((parse_comment_record(logged_rc) or {}).get("late") is True)
                cleanup_bundle = _build_planned_bundle_for_existing_intent(
                    existing_intent,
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
            planned = _build_planned_bundle_for_existing_intent(
                existing_intent,
                args=args, forge=forge, config=config, issue=issue, issue_ref=issue_ref, base_folded=base_folded,
                brief_rec=brief_rec, ctx=ctx, cwd=cwd, wl_store=wl_store, is_late=bool(existing_intent.get("is_late")),
                validate_live=not bool(existing_receipts), render_title=frozen_title,
            )
            _validate_existing_intent_and_partials(
                intent=existing_intent, planned=planned, issue=issue, owner=owner, brief_rec=brief_rec,
                partials=existing_partials, receipts=existing_receipts, logged=logged, voided_ids=voided_ids,
            )
            pre_body_mutated = intent_body_mutated(existing_intent, issue)
            pre_landed = [
                int(it["comment_id"]) for k in planned.planned_keys
                if isinstance(it := (existing_intent.get("items") or {}).get(k), dict) and isinstance(it.get("comment_id"), int)
            ]
            pre_has_remote = bool(
                pre_body_mutated
                or pre_landed
                or existing_partials
                or existing_receipts
                or any(
                    isinstance(it := (existing_intent.get("items") or {}).get(k), dict)
                    and (it.get("state") in {"committed", "landed_unlogged", "delivery_unknown"} or bool(it.get("resend_of")))
                    for k in planned.planned_keys
                )
            )
            if planned.is_late and not pre_has_remote:
                base_att = (base_folded.unit_attempts.get(unit_id) or {}).get(attempt)
                if not _is_late_before_delivery(forge, config, base_folded, unit_id, attempt, base_att, host_store=hstore):
                    delivery_fields = (
                        {"delivery_pr": existing_intent["delivery_pr"]}
                        if "delivery_pr" in existing_intent
                        else _observe_delivery_pr(issue, unit_id, attempt)
                    )
                    migrated = _build_planned_bundle(
                        args=args, forge=forge, config=config, issue=issue, issue_ref=issue_ref, base_folded=base_folded,
                        brief_rec=brief_rec, ctx=ctx, cwd=cwd, wl_store=wl_store, is_late=False,
                        validate_live=True, render_title=frozen_title, delivery_fields=delivery_fields,
                    )
                    saved_raw_sha = existing_intent.get("raw_input_sha256")
                    if isinstance(saved_raw_sha, str) and saved_raw_sha:
                        if saved_raw_sha != migrated.raw_input_sha256:
                            raise ValidationError("重试输入与首次中断时记录的完整输入不一致，拒绝迁移未发送的晚到意图（B3）")
                    elif len(migrated.planned_keys) > 1 or migrated.design_content is not None:
                        raise ValidationError(
                            "旧版未发送晚到意图缺少附属项（design/reviews/problems）输入摘要，无法核验重试输入一致性，拒绝自动迁移（B3）"
                        )
                    planned = migrated
                    existing_intent.update({
                        **delivery_fields,
                        "bundle_digest": planned.bundle_digest,
                        "raw_input_sha256": planned.raw_input_sha256,
                        "expected_old_body_sha256": planned.expected_old_body_sha256,
                        "target_body_sha256": planned.target_body_sha256,
                        "expected_old_body_raw_sha256": planned.expected_old_body_raw_sha256,
                        "target_body_raw_sha256": planned.target_body_raw_sha256,
                        "design_short_hash": planned.design_short_hash,
                        "planned_keys": list(planned.planned_keys),
                        "planned_semantic_hashes": dict(planned.planned_semantic_hashes),
                        "items": {
                            k: {"state": "unsent", "attempted_at": None, "comment_id": None, "resend_of": None}
                            for k in planned.planned_keys
                        },
                        "is_late": False,
                    })
                    try:
                        intent_store.save(existing_intent)
                    except OSError as exc:
                        raise CommitStageError(
                            f"阶段 B 重算在途回执意图后持久化失败：{exc}", exit_code=4, stage="B", issue_ref=issue_ref,
                            recovery=f"请修复本机磁盘权限或空间后在原工作目录重试 `{retry_cmd}`", cause=exc,
                        ) from exc
            # Settlement can write both the log and the intent.
            if not planned.is_late and planned.oversized_split is not None:
                written_comp = write_companion_file(planned.companion_doc, getattr(args, "companion_out", None), cwd=cwd)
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
            if settle_res.author_mismatch_items:
                bad_cids = sorted({int(x["comment_id"]) for x in settle_res.author_mismatch_items})
                raise_stage_b_author_mismatch_error(
                    issue_ref, f"阶段 B 结算在途回执检测到作者不符的已落盘评论 {bad_cids}，拒绝重发，请先作废后重试",
                    bad_comment_ids=bad_cids, details={"author_mismatch_items": settle_res.author_mismatch_items},
                )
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
                delivery_fields=_observe_delivery_pr(issue, unit_id, attempt),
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

        mutated_body = intent_body_mutated(existing_intent, issue) if was_resumed else False
        landed_cids: list[int] = [
            int(it["comment_id"]) for k in planned.planned_keys
            if isinstance(it := intent["items"].get(k), dict) and isinstance(it.get("comment_id"), int)
        ]

        def _has_any_side_effect_or_inflight() -> bool:
            return bool(
                mutated_body
                or intent_body_mutated(intent, issue)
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
            require_target = bool(sealing_terminal or mutated_body or intent_body_mutated(intent, issue))
            ok_body, body_err = verify_intent_body_integrity(intent, issue, require_target=require_target)
            if not ok_body:
                if _has_any_side_effect_or_inflight():
                    _abort_with_stop_trigger(f"在途回执封口前检测到需求正文被外部篡改（{body_err}），已中止封口")
                raise ValidationError(f"{body_err}，拒绝提交（B3/B5）")
            cur_all_entries = wl_store.load_all_entries()
            cur_logged = index_issue_entries(issue_ref, cur_all_entries)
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
            try:
                issue = hydrate_issue_prs(
                    forge,
                    issue,
                    owner,
                    write_log=wl_store,
                    verified_dup_cids=cur_dups,
                    untrusted_void_cids=fresh_untrusted_voids,
                )
            except ForgeError as exc:
                if _has_any_side_effect_or_inflight():
                    _raise_stage_b_forge_error(exc, context_msg="封口前复核")
                raise
            except (ValidationError, OSError) as exc:
                if _has_any_side_effect_or_inflight():
                    raise CommitStageError(
                        f"阶段 B 封口前复核读取本地待决合并状态失败：{exc}",
                        exit_code=4,
                        stage="B",
                        issue_ref=issue_ref,
                        landed_comment_ids=landed_cids,
                        recovery=(
                            f"请修复本地待决合并或磁盘权限状态后在原工作目录重跑 `{retry_cmd}` "
                            f"或由搭档或调度执行 `loop sync --issue {shlex.quote(issue_ref)}`"
                        ),
                        details={"mutated_body": mutated_body} if mutated_body else None,
                        cause=exc,
                    ) from exc
                raise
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
                    "bundle_digest": late_planned.bundle_digest, "target_body_sha256": None,
                    "target_body_raw_sha256": None, "design_short_hash": None,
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
            already_on_platform = (
                intent.get("body_updated") is True
                or (was_resumed and issue_body_matches_sha256(issue.get("body"), planned.target_body_sha256))
                or str(issue.get("body") or "") == planned.design_content
            )
            if not already_on_platform:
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
                posted_comment = forge.add_comment(issue_ref, rendered, author=owner)
            except ForgeAuthorMismatchError as exc:
                cid = mark_author_mismatch_on_intent(intent_store, intent, item, landed_comment_id=exc.landed_comment_id, error_text=str(exc))
                if cid is not None and cid not in landed_cids:
                    landed_cids.append(cid)
                bad_cids = [cid] if cid is not None else []
                raise_stage_b_author_mismatch_error(
                    issue_ref, f"阶段 B 发送 {key} 后检测到平台返回作者与 owner 不符：{exc}",
                    bad_comment_ids=bad_cids, landed_comment_ids=landed_cids,
                    details={"state": item["state"], "key": key, "author_mismatch_comment_ids": bad_cids, "mutated_body": mutated_body}, cause=exc,
                )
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
