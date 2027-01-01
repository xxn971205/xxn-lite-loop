"""Receipt submission command (`loop receipt`) with write-log-derived resume,
single immediate read-back, strict design->body->receipt ordering, and 3-stage commit boundaries."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
from contextlib import ExitStack
from typing import Any, NoReturn

from .body_hash import issue_body_matches_hash, issue_body_matches_sha256
from .claim_auth import UnitWriteAuth, resolve_unit_caller_context, verify_active_claim_for_attempt
from .design_convert import write_companion_file
from .engine import fold_issue
from .engine.policies import verification_history
from .forge import (
    ForgeAuthorMismatchError,
    ForgeError,
    ForgeNetworkError,
    ForgeRateLimitError,
    parse_fq_key,
)
from .paths import brief_legacy_workdir, is_cwd_within_brief_workdir
from .pr_hydration import hydrate_issue_prs
from .receipt_bundle import (
    _PlannedBundle, _build_planned_bundle, _collect_unit_attempt_comments, verify_landed_review_timestamps,
)
from .schema import (
    ValidationError,
    parse_comment_record,
    render_record_comment,
)
from .wakeup import handoff_wakeup
from .write_log import (
    WriteLogStore,
    comment_semantic_hash,
    content_digest,
    exact_brief_key_matches,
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
    require_issue_has_intake,
    require_issue_owner,
    require_issue_not_takeover_pending,
    require_no_residual_receipt_intents,
)

__all__ = ["cmd_receipt"]


def _format_receipt_retry_cmd(args: Any) -> str:
    """Format a POSIX shell-quoted `loop receipt` retry command with `--refs` passthrough."""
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
    if getattr(args, "claim", None):
        parts.extend(["--claim", shlex.quote(str(args.claim))])
    return " ".join(parts)


def _compute_plan_hash(planned: _PlannedBundle) -> str:
    """Compute a deterministic SHA-256 over the full planned bundle (keys, semantic hashes, body hash, late flag)."""
    fields = {
        "planned_keys": planned.planned_keys,
        "planned_semantic_hashes": planned.planned_semantic_hashes,
        "target_body_sha256": planned.target_body_sha256,
        "is_late": planned.is_late,
    }
    if planned.explicit_review_timestamps:
        fields["explicit_review_timestamps"] = planned.explicit_review_timestamps
    payload = json.dumps(
        fields,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _format_deleted_comment_recovery(
    issue_ref: str,
    deleted_cids: list[int],
    *,
    remaining_cids: list[int] | None = None,
) -> str:
    """Format the ordered manual recovery steps when logged comment(s) were deleted from the platform."""
    q_ref = shlex.quote(issue_ref)
    del_sorted = sorted(set(deleted_cids))
    cids_label = "、".join(f"#{c}" for c in del_sorted)
    rem = sorted(set(remaining_cids or []) - set(del_sorted))
    extra_void = f"（其余仍在平台的已落盘评论请先 {format_void_recovery(issue_ref, rem)}）" if rem else ""
    return (
        f"已入账评论 {cids_label} 已被平台删除，无法对其执行 loop void；请按以下顺序处理："
        f"(1) 核查需求 {issue_ref} 平台评论历史并经用户确认；"
        f"(2) 备份本机 write-log.jsonl，只移除需求 {issue_ref} 下评论 {cids_label} 的记录；"
        f"(3) 若删的是设计评论且正文已更新，先恢复到上一版有效设计的正文，或由搭档用 `loop design --issue {q_ref} --file <设计文件>` 重记当前正文；"
        f"(4) 最后执行 `loop close --issue {q_ref} --result 暂停 --reason <原因>`{extra_void}"
    )


def _logged_entry_matches_comment(
    entry: dict[str, Any] | None,
    comment: dict[str, Any],
    rec: dict[str, Any],
    *,
    issue_ref: str,
    bkey: str,
    owner: str,
) -> bool:
    if not isinstance(entry, dict) or entry.get("duplicate_delivery") is True:
        return False
    if entry.get("digest") != content_digest(str(comment.get("body", ""))):
        return False
    if not exact_brief_key_matches(entry.get("brief_key"), issue_ref, bkey):
        return False
    if "author" in entry and entry["author"] != owner:
        return False
    if "key" in entry and entry["key"] != rec.get("key"):
        return False
    if "kind" in entry and entry["kind"] != rec.get("kind"):
        return False
    if "semantic_hash" in entry and entry["semantic_hash"] != comment_semantic_hash(comment):
        return False
    return True


def _immediate_readback_match(
    forge: Any,
    issue_ref: str,
    owner: str,
    *,
    key: str,
    sem_hash: str,
    pre_max: int,
    logged_entries: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, list[int]]:
    """Single read-back after uncertain POST timeout or rate-limit.

    Returns `(matched_owner_comment, author_mismatch_cids)`.
    Retryable network/rate-limit read-back errors return `(None, [])`; non-retryable ForgeError propagates.
    """
    try:
        forge.refresh()
        fresh = forge.get_issue(issue_ref)
    except (ForgeNetworkError, ForgeRateLimitError):
        return None, []

    voided, _ = resolve_trusted_voided_ids(fresh, owner, logged_entries, require_logged=True)
    owner_matches: list[dict[str, Any]] = []
    mismatch_cids: list[int] = []
    for c in sorted(fresh.get("comments", []), key=lambda x: int(x.get("id", 0))):
        cid = c.get("id")
        if not isinstance(cid, int) or isinstance(cid, bool) or cid <= pre_max or cid in voided:
            continue
        rec = parse_comment_record(c)
        if not isinstance(rec, dict) or rec.get("key") != key:
            continue
        if comment_semantic_hash(c) != sem_hash:
            continue
        if c.get("author") == owner:
            owner_matches.append(c)
        else:
            mismatch_cids.append(cid)
    if owner_matches:
        return owner_matches[0], []
    return None, mismatch_cids


def _print_receipt_output(
    url: str,
    *,
    status_label: str,
    planned: _PlannedBundle,
    written_comp: str | None,
    as_json: bool,
    issue_ref: str,
    receipt_key: str,
    brief_key: str,
    config: dict[str, Any],
) -> None:
    wakeup_fields = handoff_wakeup(
        event="receipt", issue_ref=issue_ref, brief_key=brief_key, record_key=receipt_key,
        url=url, late=planned.is_late, config=config,
    )
    if as_json:
        payload: dict[str, Any] = {
            "url": url,
            "status": status_label,
            "key": receipt_key,
            "fq_key": f"{issue_ref}:{receipt_key}",
            "brief": f"{issue_ref}:{brief_key}",
            **wakeup_fields,
            "late": bool(planned.is_late),
        }
        if not planned.is_late and planned.oversized_split is not None:
            payload["oversized_split"] = {**planned.oversized_split, "companion_out": written_comp}
        print(json.dumps(payload, ensure_ascii=False))
    elif not planned.is_late and planned.oversized_split is not None:
        print(
            json.dumps(
                {
                    "url": url,
                    "status": status_label,
                    "oversized_split": {**planned.oversized_split, "companion_out": written_comp},
                },
                ensure_ascii=False,
            )
        )
    else:
        print(f"{url}\t{status_label}")


def cmd_receipt(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
) -> int:
    """`loop receipt` with write-log-derived in-flight resume, single immediate read-back,
    strict design -> body -> receipt write order, and 3-stage commit exit codes (0/1/3/4)."""
    cwd = os.getcwd()
    claim_arg = getattr(args, "claim", None)
    sess_ctx, eff_claim_id = resolve_unit_caller_context(cwd, claim_arg=claim_arg, action_label="loop receipt")
    using_claim_ctx = sess_ctx.kind == "claimed_worktree" or (
        sess_ctx.kind == "unclaimed_outside" and eff_claim_id is not None
    )
    legacy_ctx = sess_ctx.workdir_ctx if sess_ctx.kind in {"legacy_role", "legacy_unit"} else None
    if not using_claim_ctx and legacy_ctx is None:
        legacy_ctx = _require_workdir_ctx(cwd)
    if legacy_ctx is not None and legacy_ctx.role not in {"阶段", "修复", "复盘"}:
        raise ValidationError(f"loop receipt 只能由阶段/修复/复盘会话执行，当前目录角色为 {legacy_ctx.role!r}（I5/R5-S1）")
    if sess_ctx.kind == "claimed_worktree" and sess_ctx.role not in {"阶段", "修复", "复盘"}:
        raise ValidationError(f"loop receipt 只能由阶段/修复/复盘会话执行，当前认领角色为 {sess_ctx.role!r}（I5/R5-S1）")
    try:
        lock_issue_ref, _ = parse_fq_key(args.brief)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    wl_store = _resolve_write_log(write_log, forge=forge)
    hstore = host_store if host_store is not None else forge
    fb_dir = _resolve_fallback_dir(wl_store, forge=forge)
    retry_cmd = _format_receipt_retry_cmd(args)

    with ExitStack() as issue_lock:
        issue_lock.enter_context(_issue_lock_for(lock_issue_ref, write_log=wl_store, forge=forge))
        require_no_residual_receipt_intents(fallback_dir=fb_dir, issue_ref=lock_issue_ref, write_log=wl_store)
        all_entries = wl_store.load_all_entries()

        forge.refresh()
        if hstore is not forge and hasattr(hstore, "refresh"):
            hstore.refresh()

        issue_ref, brief_rec = _resolve_fq_record(
            forge, config, args.brief, write_log=wl_store, write_log_entries=all_entries
        )
        if brief_rec["kind"] != "brief":
            raise ValidationError(f"--brief 指向的 {args.brief!r} 不是 brief 记录")
        owner, raw_issue = require_issue_owner(config, issue_ref, forge), forge.get_issue(issue_ref)
        if legacy_ctx is not None:
            if legacy_ctx.issue_ref and (
                legacy_ctx.issue_ref.lower() != issue_ref.lower()
                if legacy_ctx.is_windows
                else legacy_ctx.issue_ref != issue_ref
            ):
                raise ValidationError(
                    f"单元会话工作目录所属需求为 {legacy_ctx.issue_ref!r}，不能写入目标需求 {issue_ref!r}（I5 R4-N12）"
                )
            expected_workdir = brief_legacy_workdir(raw_issue, brief_rec)
            if not is_cwd_within_brief_workdir(cwd, expected_workdir):
                raise ValidationError(f"当前工作目录 {cwd!r} 不在简报 {args.brief} 的 workdir {expected_workdir!r} 内（I5）")

        require_issue_not_takeover_pending(
            raw_issue,
            owner,
            issue_ref=issue_ref,
            write_log=wl_store,
            forge=forge,
            write_log_entries=all_entries,
            action_label="提交回执",
        )
        logged = index_issue_entries(issue_ref, all_entries)
        voided_ids, untrusted_voids = resolve_trusted_voided_ids(raw_issue, owner, logged, require_logged=True)
        verified_dups = find_verified_duplicate_cids(raw_issue, owner, all_entries, voided_ids=voided_ids)
        issue = hydrate_issue_prs(
            forge,
            raw_issue,
            owner,
            write_log=wl_store,
            verified_dup_cids=verified_dups,
            untrusted_void_cids=untrusted_voids,
        )

        unit_id, attempt, bkey = brief_rec.get("stage") or "", brief_rec.get("attempt"), brief_rec["key"]
        fq_brief, receipt_key = f"{issue_ref}:{bkey}", f"receipt:{unit_id}#{attempt}"

        full_folded = fold_issue(issue, owner, exclude_comment_ids=(verified_dups | untrusted_voids) or None, write_log_entries=all_entries)
        require_issue_has_intake(issue_ref, full_folded, action_label="提交回执")

        existing_partials, existing_receipts = _collect_unit_attempt_comments(
            issue, owner, unit_id, attempt, voided_ids=voided_ids, verified_dups=verified_dups
        )
        # Allow Case-1 pure write-log backfill & rc=4 stopped-with-landed-comments paths below
        # to enforce their exact freeze/backfill/rc=4 semantics after claim ownership is verified.
        allow_recovery_delivered = bool(existing_receipts)
        allow_recovery_stopped = bool(existing_receipts or existing_partials)

        ctx: Any
        if using_claim_ctx:
            assert eff_claim_id is not None and attempt is not None
            claim_rec = verify_active_claim_for_attempt(
                full_folded,
                issue_ref=issue_ref,
                unit_id=unit_id,
                attempt=int(attempt),
                claim_id=eff_claim_id,
                ctx=sess_ctx,
                allow_delivered=allow_recovery_delivered,
                allow_stopped=allow_recovery_stopped,
                write_log=wl_store,
                forge=forge,
            )
            if claim_rec["by"] not in {"阶段", "修复", "复盘"}:
                raise ValidationError(
                    f"loop receipt 只能由阶段/修复/复盘会话执行，当前认领角色为 {claim_rec['by']!r}（I5/R5-S1）"
                )
            ctx = UnitWriteAuth(
                source="claimed_worktree" if sess_ctx.kind == "claimed_worktree" else "light_claim",
                role=str(claim_rec["by"]),
                unit_id=unit_id,
                attempt=int(attempt),
                issue_ref=issue_ref,
                repo=str(claim_rec["repo"]),
                claim_id=eff_claim_id,
                claim_rec=claim_rec,
                worktree_root=sess_ctx.worktree.worktree_root if sess_ctx.worktree else None,
                is_windows=sess_ctx.is_windows,
            )
        else:
            assert legacy_ctx is not None
            ua_check = (full_folded.unit_attempts.get(unit_id) or {}).get(attempt)
            if eff_claim_id is not None:
                assert attempt is not None
                verify_active_claim_for_attempt(
                    full_folded,
                    issue_ref=issue_ref,
                    unit_id=unit_id,
                    attempt=int(attempt),
                    claim_id=eff_claim_id,
                    ctx=sess_ctx,
                    allow_delivered=allow_recovery_delivered,
                    allow_stopped=allow_recovery_stopped,
                    write_log=wl_store,
                    forge=forge,
                )
            elif ua_check is not None and getattr(ua_check, "had_any_claim", False):
                raise ValidationError(
                    f"简报 {bkey} 已有认领记录，必须通过当前有效认领（--claim 或已标记 worktree）提交回执（I5）"
                )
            ctx = legacy_ctx

        # Verify integrity of ALL non-voided write-log entries for this attempt BEFORE branching,
        # catching deleted, de-structured (plain-text), or tampered logged comments even if
        # `_collect_unit_attempt_comments` can no longer parse them.
        comments_by_id = {
            int(c["id"]): c
            for c in issue.get("comments", [])
            if isinstance(c.get("id"), int) and not isinstance(c.get("id"), bool)
        }
        for cid_log, entry_log in sorted(logged.items()):
            if cid_log in voided_ids or entry_log.get("duplicate_delivery") is True:
                continue
            if not exact_brief_key_matches(entry_log.get("brief_key"), issue_ref, bkey):
                continue
            if entry_log.get("kind") not in {"design", "review", "problem", "receipt"}:
                continue
            c_log = comments_by_id.get(cid_log)
            if c_log is None:
                rec_msg = _format_deleted_comment_recovery(issue_ref, [cid_log])
                raise CommitStageError(
                    f"已入账评论 #{cid_log}（{entry_log.get('key')}）已从平台丢失或删除，需人工介入核查需求 {issue_ref}：{rec_msg}",
                    exit_code=4,
                    stage="B",
                    issue_ref=issue_ref,
                    landed_comment_ids=[cid_log],
                    recovery=rec_msg,
                )
            rec_log = parse_comment_record(c_log)
            if (
                c_log.get("author") != owner
                or not isinstance(rec_log, dict)
                or not _logged_entry_matches_comment(
                    entry_log, c_log, rec_log, issue_ref=issue_ref, bkey=bkey, owner=owner
                )
            ):
                rec_msg = format_void_recovery(issue_ref, [cid_log])
                raise CommitStageError(
                    f"已入账评论 #{cid_log}（{entry_log.get('key')}）内容、结构或元数据遭篡改，需人工介入：{rec_msg}",
                    exit_code=4,
                    stage="B",
                    issue_ref=issue_ref,
                    landed_comment_ids=[cid_log],
                    recovery=rec_msg,
                )

        has_logged_terminal = any(
            (rc_e := logged.get(int(c_rc["id"]))) is not None
            and rc_e.get("duplicate_delivery") is not True
            and rc_e.get("digest") == content_digest(str(c_rc.get("body", "")))
            for c_rc, _ in existing_receipts
        )
        if f"stopped:{bkey}" in full_folded.by_key:
            if not has_logged_terminal:
                logged_partial_cids = [int(c["id"]) for c, _ in existing_partials if int(c["id"]) in logged]
                unlogged_receipt_cids = [int(c["id"]) for c, _ in existing_receipts if int(c["id"]) not in logged]
                manual_cids = sorted(set(logged_partial_cids) | set(unlogged_receipt_cids))
                if manual_cids:
                    rec_msg = format_void_recovery(issue_ref, manual_cids)
                    raise CommitStageError(
                        f"简报 {bkey} 已记 stopped 且存在未封口/未入账已落盘评论 {manual_cids}，"
                        f"I4 禁止单元会话继续写入或补账，需人工介入：{rec_msg}",
                        exit_code=4,
                        stage="B",
                        issue_ref=issue_ref,
                        landed_comment_ids=manual_cids,
                        recovery=rec_msg,
                        details={
                            "aborted_by_stop_trigger": True,
                            "unlogged_terminal": bool(unlogged_receipt_cids),
                        },
                    )
            raise ValidationError("该简报已记 stopped，不再收任何回执或记录（I4/I5/R5-H1）")

        # Validate any existing partial sub-comments before branching:
        # unlogged foreign orphans reject rc=1; tampered logged sub-comments require manual intervention rc=4.
        for c_part, rec_part in existing_partials:
            p_cid = int(c_part["id"])
            p_entry = logged.get(p_cid)
            if p_entry is None:
                raise ValidationError(
                    f"检测到未入账的外来孤儿评论 #{p_cid}（{rec_part.get('key')}），拒绝洗白写入（B3/R5-S1）"
                )
            if not _logged_entry_matches_comment(p_entry, c_part, rec_part, issue_ref=issue_ref, bkey=bkey, owner=owner):
                rec_msg = format_void_recovery(issue_ref, [p_cid])
                raise CommitStageError(
                    f"已入账子评论 #{p_cid}（{rec_part.get('key')}）内容或元数据遭篡改，需人工介入：{rec_msg}",
                    exit_code=4,
                    stage="B",
                    issue_ref=issue_ref,
                    landed_comment_ids=[p_cid],
                    recovery=rec_msg,
                )

        landed_review_timestamps = {
            rec["key"]: rec["at"] for _, rec in existing_partials if rec["kind"] == "review"
        }

        # Case 1: Terminal receipt comment already exists on platform.
        # - Already logged -> R5-H1 freeze (rc=1, zero writes).
        # - Unlogged -> strict single-layer pure log backfill (0 remote comments, 0 body changes).
        if existing_receipts:
            for c_rc, _ in existing_receipts:
                rc_cid = int(c_rc["id"])
                rc_entry = logged.get(rc_cid)
                if (
                    rc_entry is not None
                    and rc_entry.get("duplicate_delivery") is not True
                    and rc_entry.get("digest") == content_digest(str(c_rc.get("body", "")))
                ):
                    raise ValidationError(f"简报 {bkey} 已提交过回执，写权限已冻结，禁止二次提交（R5-H1/R5-S1）")

            if len(existing_receipts) != 1:
                bad_ids = [int(c["id"]) for c, _ in existing_receipts]
                rec_msg = format_void_recovery(issue_ref, bad_ids)
                raise CommitStageError(
                    f"简报 {bkey} 存在多条未入账终结回执 {bad_ids}，需人工介入：{rec_msg}",
                    exit_code=4,
                    stage="B",
                    issue_ref=issue_ref,
                    landed_comment_ids=bad_ids,
                    recovery=rec_msg,
                )

            rc_comment, rc_rec = existing_receipts[0]
            rc_cid = int(rc_comment["id"])
            if rc_cid in logged:
                rec_msg = format_void_recovery(issue_ref, [rc_cid])
                raise CommitStageError(
                    f"终结回执 #{rc_cid}（{receipt_key}）与本机 write-log.jsonl 摘要不符，需人工介入：{rec_msg}",
                    exit_code=4,
                    stage="B",
                    issue_ref=issue_ref,
                    landed_comment_ids=[rc_cid],
                    recovery=rec_msg,
                )

            own_cids = {int(c["id"]) for c, _ in [*existing_partials, *existing_receipts]}
            base_folded = fold_issue(
                issue,
                owner,
                exclude_comment_ids=(own_cids | verified_dups | untrusted_voids) or None,
                write_log_entries=all_entries,
            )
            was_late = bool(rc_rec.get("late") is True)
            delivery_fields = {"delivery_pr": rc_rec["delivery_pr"]} if "delivery_pr" in rc_rec else None
            planned_bf = _build_planned_bundle(
                args=args,
                forge=forge,
                config=config,
                issue=issue,
                issue_ref=issue_ref,
                base_folded=base_folded,
                brief_rec=brief_rec,
                ctx=ctx,
                cwd=cwd,
                wl_store=wl_store,
                is_late=was_late,
                validate_live=False,
                delivery_fields=delivery_fields,
                observe_delivery=False,
                claim_id=eff_claim_id,
                require_delivery_review=False,
                landed_review_timestamps=landed_review_timestamps,
            )

            verify_landed_review_timestamps(planned_bf, existing_partials, brief_rec, rc_rec)
            plan_hash = _compute_plan_hash(planned_bf)
            expected_sub_keys = set(planned_bf.planned_keys[:-1])
            seen_sub_keys: set[str] = set()
            for c_part, rec_part in existing_partials:
                pkey = str(rec_part.get("key") or "")
                if pkey not in expected_sub_keys or pkey in seen_sub_keys:
                    raise ValidationError(f"纯补账核对已入账子评论 #{c_part['id']}（{pkey}）与重算计划不符，拒绝补账（rc=1）")
                if comment_semantic_hash(c_part) != planned_bf.planned_semantic_hashes.get(pkey):
                    raise ValidationError(f"纯补账核对已入账子评论 #{c_part['id']}（{pkey}）语义哈希不符，拒绝补账（rc=1）")
                saved_hash = logged[int(c_part["id"])].get("plan_hash")
                if rec_part["kind"] == "review" and isinstance(saved_hash, str) and saved_hash != plan_hash:
                    raise ValidationError(f"纯补账核对评审 {pkey} 的计划哈希不符，拒绝补账（rc=1）")
                seen_sub_keys.add(pkey)
            if seen_sub_keys != expected_sub_keys:
                raise ValidationError("纯补账核对缺失计划内前置子评论，拒绝补账（rc=1）")

            rc_sem = comment_semantic_hash(rc_comment)
            if not rc_sem or rc_sem != planned_bf.planned_semantic_hashes.get(receipt_key):
                raise ValidationError(f"未入账终结回执 #{rc_cid}（{receipt_key}）与当前输入语义哈希不一致，拒绝补账（rc=1）")
            if not planned_bf.is_late and planned_bf.target_body_sha256 is not None:
                if not issue_body_matches_sha256(issue.get("body"), planned_bf.target_body_sha256):
                    raise ValidationError("未入账终结回执对应的需求正文摘要与设计文档不符，拒绝补账（rc=1）")

            written_comp_bf = (
                write_companion_file(planned_bf.companion_doc, getattr(args, "companion_out", None), cwd=cwd)
                if (not planned_bf.is_late and planned_bf.oversized_split is not None)
                else None
            )

            part_pre_maxes = [
                logged[int(c["id"])]["pre_write_max_comment_id"]
                for c, _ in existing_partials
                if isinstance(logged[int(c["id"])].get("pre_write_max_comment_id"), int)
                and not isinstance(logged[int(c["id"])].get("pre_write_max_comment_id"), bool)
                and int(logged[int(c["id"])]["pre_write_max_comment_id"]) < rc_cid
            ]
            pre_max_bf = (
                min(part_pre_maxes)
                if part_pre_maxes
                else max(
                    (
                        int(c["id"])
                        for c in issue.get("comments", [])
                        if isinstance(c.get("id"), int) and not isinstance(c.get("id"), bool) and int(c["id"]) < rc_cid
                    ),
                    default=0,
                )
            )
            extra_bf = {
                "pre_write_max_comment_id": pre_max_bf,
                "semantic_hash": rc_sem,
                "brief_key": fq_brief,
            }
            try:
                _append_write_log(issue_ref, rc_comment, rc_rec, write_log=wl_store, extra=extra_bf)
            except OSError as exc:
                raise CommitStageError(
                    f"阶段 B 终结回执 #{rc_cid} 补记 write-log.jsonl 失败：{exc}",
                    exit_code=3,
                    stage="B",
                    issue_ref=issue_ref,
                    landed_comment_ids=[rc_cid],
                    recovery=f"修复磁盘后请在原工作目录原样重跑 `{retry_cmd}` 补记日志",
                    cause=exc,
                ) from exc

            _try_nonfatal_sync(forge, issue_ref, owner, config=config, write_log=wl_store)
            issue_lock.close()
            _print_receipt_output(
                str(rc_comment.get("url", "")),
                status_label="已恢复",
                planned=planned_bf,
                written_comp=written_comp_bf,
                as_json=bool(getattr(args, "json", False)),
                issue_ref=issue_ref,
                receipt_key=receipt_key,
                brief_key=bkey,
                config=config,
            )
            return 0

        # Case 2: Fresh submission or verbatim resume from logged in-flight sub-comments.
        own_partial_cids = {int(c["id"]) for c, _ in existing_partials}
        base_folded = fold_issue(
            issue,
            owner,
            exclude_comment_ids=(own_partial_cids | verified_dups | untrusted_voids) or None,
            write_log_entries=all_entries,
        )
        att_obj = (base_folded.unit_attempts.get(unit_id) or {}).get(attempt)
        stop_triggered = (
            att_obj is None
            or att_obj.stopped is not None
            or _is_late_before_delivery(forge, config, base_folded, unit_id, attempt, att_obj, host_store=hstore)
        )
        if stop_triggered and existing_partials:
            landed_sorted = sorted(own_partial_cids)
            rec_msg = format_void_recovery(issue_ref, landed_sorted)
            raise CommitStageError(
                f"在途回执续写前检测到叫停/坏记录/外部关单/状态变更，已中止封口（禁止补写 late=True）：{rec_msg}",
                exit_code=4,
                stage="B",
                issue_ref=issue_ref,
                landed_comment_ids=landed_sorted,
                recovery=rec_msg,
                details={"aborted_by_stop_trigger": True},
            )

        saved_delivery_fields: dict[str, Any] | None = None
        for c_part, _ in existing_partials:
            p_entry = logged.get(int(c_part["id"]))
            if isinstance(p_entry, dict) and "delivery_pr" in p_entry:
                saved_delivery_fields = {"delivery_pr": p_entry["delivery_pr"]}
                break

        if brief_rec.get("verification") and not existing_partials:
            if base_folded.corrupted:
                raise ValidationError(base_folded.corrupted[0].error)
            if unit_id == "4":
                events, gaps = verification_history(base_folded)
                if gaps:
                    raise ValidationError(gaps[0])
                frozen = brief_rec["verification"]
                if any(m["unit"] not in base_folded.merged_prs for m in frozen["merges"]):
                    raise ValidationError("原合入见证缺失，请补查平台记录")
        is_late = stop_triggered
        planned = _build_planned_bundle(
            args=args,
            forge=forge,
            config=config,
            issue=issue,
            issue_ref=issue_ref,
            base_folded=base_folded,
            brief_rec=brief_rec,
            ctx=ctx,
            cwd=cwd,
            wl_store=wl_store,
            is_late=is_late,
            landed_review_timestamps=landed_review_timestamps,
            delivery_fields=None if is_late else saved_delivery_fields,
            observe_delivery=(not is_late and saved_delivery_fields is None),
            claim_id=eff_claim_id,
        )

        if existing_partials:
            verify_landed_review_timestamps(planned, existing_partials, brief_rec)
        plan_hash = _compute_plan_hash(planned)
        logged_partials_by_key: dict[str, dict[str, Any]] = {}
        for c_part, rec_part in existing_partials:
            pkey = str(rec_part.get("key") or "")
            if pkey not in planned.planned_semantic_hashes or pkey == receipt_key:
                raise ValidationError(
                    f"已入账子评论 #{c_part['id']}（{pkey}）不在当前重算回执计划中，输入与中断前不一致，拒绝续写（B3）"
                )
            if pkey in logged_partials_by_key:
                raise ValidationError(f"检测到重复的已入账子评论 {pkey}，拒绝续写（B3）")
            if comment_semantic_hash(c_part) != planned.planned_semantic_hashes[pkey]:
                raise ValidationError(
                    f"重试输入与已入账子评论 #{c_part['id']}（{pkey}）语义哈希不一致，拒绝改输入续写（B3）"
                )
            p_entry = logged.get(int(c_part["id"]))
            if isinstance(p_entry, dict) and isinstance(p_entry.get("plan_hash"), str) and p_entry["plan_hash"] != plan_hash:
                raise ValidationError(
                    f"重试输入（含待发回执内容）与中断前已入账子评论 #{c_part['id']}（{pkey}）的计划哈希不一致，拒绝改输入续写（B3）"
                )
            logged_partials_by_key[pkey] = c_part

        brief_cid = int(base_folded.comment_id_by_key.get(bkey, 0))
        wrong_author_cids: list[int] = []
        for c_any in sorted(issue.get("comments", []), key=lambda x: int(x.get("id", 0))):
            cid_any = c_any.get("id")
            if (
                not isinstance(cid_any, int)
                or isinstance(cid_any, bool)
                or cid_any <= brief_cid
                or cid_any in voided_ids
                or c_any.get("author") == owner
            ):
                continue
            rec_any = parse_comment_record(c_any)
            if not isinstance(rec_any, dict):
                continue
            key_any = str(rec_any.get("key") or "")
            if key_any in planned.planned_semantic_hashes and comment_semantic_hash(c_any) == planned.planned_semantic_hashes[key_any]:
                wrong_author_cids.append(cid_any)
        if wrong_author_cids:
            raise_stage_b_author_mismatch_error(
                issue_ref,
                f"检测到作者与负责人不符的已落盘回执评论 {wrong_author_cids}，拒绝盲目重发，请先作废后重试",
                bad_comment_ids=wrong_author_cids,
                landed_comment_ids=sorted(own_partial_cids | set(wrong_author_cids)),
                details={"author_mismatch_comment_ids": wrong_author_cids},
            )

        if not planned.is_late and planned.design_content is not None and planned.target_body_sha256 is not None:
            if base_folded.design is not None:
                raw_body = str(issue.get("body") or "")
                matches_old = issue_body_matches_hash(raw_body, base_folded.design.get("hash"))
                matches_new = issue_body_matches_sha256(raw_body, planned.target_body_sha256)
                if not matches_old and not matches_new:
                    if existing_partials:
                        landed_sorted = sorted(own_partial_cids)
                        rec_msg = format_void_recovery(issue_ref, landed_sorted)
                        raise CommitStageError(
                            f"续写设计回执前检测到需求正文被外部篡改（与当前有效设计及在途设计均不符）：{rec_msg}",
                            exit_code=4,
                            stage="B",
                            issue_ref=issue_ref,
                            landed_comment_ids=landed_sorted,
                            recovery=rec_msg,
                        )
                    raise ValidationError("提交设计回执前检测到需求正文与当前有效设计不符，拒绝覆写（B3/B5）")

        render_title = str(issue.get("title") or "")

        written_comp = (
            write_companion_file(planned.companion_doc, getattr(args, "companion_out", None), cwd=cwd)
            if (not planned.is_late and planned.oversized_split is not None)
            else None
        )

        part_pre_maxes = [
            logged[int(c["id"])]["pre_write_max_comment_id"]
            for c, _ in existing_partials
            if isinstance(logged[int(c["id"])].get("pre_write_max_comment_id"), int)
            and not isinstance(logged[int(c["id"])].get("pre_write_max_comment_id"), bool)
        ]
        pre_max = (
            min(part_pre_maxes)
            if part_pre_maxes
            else max(
                (int(c["id"]) for c in issue.get("comments", []) if isinstance(c.get("id"), int) and not isinstance(c.get("id"), bool)),
                default=0,
            )
        )

        landed_cids: list[int] = [int(c["id"]) for c, _ in existing_partials]
        landed_by_key: dict[str, int] = {k: int(c["id"]) for k, c in logged_partials_by_key.items()}
        mutated_body = bool(
            not planned.is_late
            and planned.target_body_sha256 is not None
            and any(k.startswith("design:") for k in logged_partials_by_key)
            and issue_body_matches_sha256(issue.get("body"), planned.target_body_sha256)
        )

        def _raise_stage_b_forge_error(exc: ForgeError, *, context_msg: str) -> NoReturn:
            if isinstance(exc, (ForgeNetworkError, ForgeRateLimitError)):
                raise CommitStageError(
                    f"阶段 B {context_msg}遇到可重试平台错误：{exc}",
                    exit_code=3,
                    stage="B",
                    issue_ref=issue_ref,
                    landed_comment_ids=landed_cids,
                    recovery=f"请稍后在原工作目录原样重跑 `{retry_cmd}`",
                    details={"mutated_body": mutated_body} if mutated_body else None,
                    cause=exc,
                ) from exc
            body_rec = (
                f"请先核查需求 {issue_ref} 平台状态，再由搭档介入处理（原命令：`{retry_cmd}`）"
                if not landed_cids
                else f"请排查需求 {issue_ref} 平台状态后在原工作目录重跑 `{retry_cmd}`，或 {format_void_recovery(issue_ref, landed_cids)}"
            )
            landed_parts = []
            if mutated_body:
                landed_parts.append("已更新需求正文")
            if landed_cids:
                landed_parts.append("已落盘评论 " + ", ".join(f"#{c}" for c in landed_cids))
            landed_suffix = f"（{'、'.join(landed_parts)}）" if landed_parts else ""
            raise CommitStageError(
                f"阶段 B {context_msg}遇到不可重试平台错误{landed_suffix}：{exc}。补救路径：{body_rec}",
                exit_code=4,
                stage="B",
                issue_ref=issue_ref,
                landed_comment_ids=landed_cids,
                recovery=body_rec,
                details={"mutated_body": mutated_body} if mutated_body else None,
                cause=exc,
            ) from exc

        def _post_and_log_comment(rec_obj: dict[str, Any], rec_body: str, *, is_terminal: bool) -> dict[str, Any]:
            key = rec_obj["key"]
            sem_hash = planned.planned_semantic_hashes[key]
            rendered = render_record_comment(render_title, rec_obj, rec_body)

            def _readback(trigger_exc: ForgeError) -> dict[str, Any] | None:
                try:
                    cur_entries = wl_store.load_all_entries()
                except OSError as log_exc:
                    raise CommitStageError(
                        f"阶段 B 发送 {key} 后响应未确认且读取本机 write-log.jsonl 失败：{log_exc}",
                        exit_code=4,
                        stage="B",
                        issue_ref=issue_ref,
                        landed_comment_ids=landed_cids,
                        recovery=f"修复磁盘或权限后请核查平台状态再由搭档处理（原命令：`{retry_cmd}`）",
                        details={"key": key, "mutated_body": mutated_body, "trigger_error": str(trigger_exc)},
                        cause=log_exc,
                    ) from log_exc
                try:
                    matched_c, mismatch_cids = _immediate_readback_match(
                        forge,
                        issue_ref,
                        owner,
                        key=key,
                        sem_hash=sem_hash,
                        pre_max=pre_max,
                        logged_entries=cur_entries,
                    )
                except ForgeError as read_exc:
                    raise CommitStageError(
                        f"阶段 B 发送 {key} 后响应未确认且即时回读遭遇不可重试平台错误：{read_exc}",
                        exit_code=4,
                        stage="B",
                        issue_ref=issue_ref,
                        landed_comment_ids=landed_cids,
                        recovery=f"请排查需求 {issue_ref} 权限或平台状态后人工介入（原命令：`{retry_cmd}`）",
                        details={"key": key, "mutated_body": mutated_body, "trigger_error": str(trigger_exc)},
                        cause=read_exc,
                    ) from read_exc
                if mismatch_cids:
                    for bad_cid in mismatch_cids:
                        if bad_cid not in landed_cids:
                            landed_cids.append(bad_cid)
                    raise_stage_b_author_mismatch_error(
                        issue_ref,
                        f"阶段 B 即时回读 {key} 检测到作者与负责人不符的评论 {mismatch_cids}",
                        bad_comment_ids=mismatch_cids,
                        landed_comment_ids=landed_cids,
                        details={"key": key, "author_mismatch_comment_ids": mismatch_cids, "mutated_body": mutated_body},
                    )
                return matched_c

            posted_comment: dict[str, Any] | None = None
            try:
                posted_comment = forge.add_comment(issue_ref, rendered, author=owner)
            except ForgeAuthorMismatchError as exc:
                cid_bad = exc.landed_comment_id
                bad_cids: list[int] = []
                if isinstance(cid_bad, int) and not isinstance(cid_bad, bool):
                    bad_cids.append(cid_bad)
                    if cid_bad not in landed_cids:
                        landed_cids.append(cid_bad)
                raise_stage_b_author_mismatch_error(
                    issue_ref,
                    f"阶段 B 发送 {key} 后检测到平台返回作者与 owner 不符：{exc}",
                    bad_comment_ids=bad_cids,
                    landed_comment_ids=landed_cids,
                    details={"key": key, "author_mismatch_comment_ids": bad_cids, "mutated_body": mutated_body},
                    cause=exc,
                )
            except ForgeNetworkError as exc:
                if exc.sent is False:
                    raise CommitStageError(
                        f"阶段 B 连接前传输失败（{key} 未发出）：{exc}",
                        exit_code=3,
                        stage="B",
                        issue_ref=issue_ref,
                        landed_comment_ids=landed_cids,
                        recovery=f"网络恢复后可在原工作目录原样重跑 `{retry_cmd}`",
                        details={"key": key, "mutated_body": mutated_body},
                        cause=exc,
                    ) from exc
                posted_comment = _readback(exc)
                if posted_comment is None:
                    raise CommitStageError(
                        f"阶段 B 发送 {key} 后响应未确认（单次即时回读未见已落盘评论）：{exc}",
                        exit_code=3,
                        stage="B",
                        issue_ref=issue_ref,
                        landed_comment_ids=landed_cids,
                        recovery=f"请稍后在原工作目录原样重跑 `{retry_cmd}`（勿修改输入文件）",
                        details={"key": key, "mutated_body": mutated_body},
                        cause=exc,
                    ) from exc
            except ForgeRateLimitError as exc:
                posted_comment = _readback(exc)
                if posted_comment is None:
                    raise CommitStageError(
                        f"阶段 B 发送 {key} 触发限流（单次即时回读未见已落盘评论）：{exc}",
                        exit_code=3,
                        stage="B",
                        issue_ref=issue_ref,
                        landed_comment_ids=landed_cids,
                        recovery=f"请稍后在原工作目录原样重跑 `{retry_cmd}`",
                        details={"key": key, "mutated_body": mutated_body},
                        cause=exc,
                    ) from exc
            except ForgeError as exc:
                if not landed_cids and not mutated_body:
                    raise
                _raise_stage_b_forge_error(exc, context_msg=f"发送 {key}")

            assert posted_comment is not None
            cid = int(posted_comment["id"])
            extra: dict[str, Any] = {
                "pre_write_max_comment_id": pre_max,
                "semantic_hash": sem_hash,
                "brief_key": fq_brief,
            }
            if not is_terminal:
                extra["plan_hash"] = plan_hash
                if "delivery_pr" in planned.comments[-1][0]:
                    extra["delivery_pr"] = planned.comments[-1][0]["delivery_pr"]
            try:
                _append_write_log(issue_ref, posted_comment, rec_obj, write_log=wl_store, extra=extra)
            except OSError as exc:
                if cid not in landed_cids:
                    landed_cids.append(cid)
                if is_terminal:
                    raise CommitStageError(
                        f"阶段 B 终结回执 #{cid} 已落盘但写入本机 write-log.jsonl 失败：{exc}",
                        exit_code=3,
                        stage="B",
                        issue_ref=issue_ref,
                        landed_comment_ids=landed_cids,
                        recovery=f"修复磁盘后请先在原工作目录原样重跑 `{retry_cmd}` 补记日志（请勿先执行 stop；若已记 stopped 需由搭档核查并作废）",
                        details={"key": key, "unlogged_terminal": True},
                        cause=exc,
                    ) from exc
                rec_msg = format_void_recovery(issue_ref, landed_cids)
                raise CommitStageError(
                    f"阶段 B 子评论 #{cid}（{key}）已落盘但写入本机 write-log.jsonl 失败，无法自动续写：{exc}；{rec_msg}",
                    exit_code=4,
                    stage="B",
                    issue_ref=issue_ref,
                    landed_comment_ids=landed_cids,
                    recovery=rec_msg,
                    details={"key": key, "unlogged_subcomment": True},
                    cause=exc,
                ) from exc

            if cid not in landed_cids:
                landed_cids.append(cid)
            landed_by_key[key] = cid
            return posted_comment

        def _recheck_before_seal() -> None:
            nonlocal issue, planned
            if planned.is_late:
                return
            try:
                forge.refresh()
                if hstore is not forge and hasattr(hstore, "refresh"):
                    hstore.refresh()
                issue = forge.get_issue(issue_ref)
            except ForgeError as exc:
                if landed_cids or mutated_body:
                    _raise_stage_b_forge_error(exc, context_msg="封口前复核")
                raise

            if planned.target_body_sha256 is not None:
                if not issue_body_matches_sha256(issue.get("body"), planned.target_body_sha256):
                    rec_msg = format_void_recovery(issue_ref, landed_cids) if landed_cids else f"请核对需求 {issue_ref} 正文并由搭档处理"
                    raise CommitStageError(
                        f"在途回执封口前检测到需求正文被外部篡改，已中止封口：{rec_msg}",
                        exit_code=4,
                        stage="B",
                        issue_ref=issue_ref,
                        landed_comment_ids=landed_cids,
                        recovery=rec_msg,
                        details={"mutated_body": mutated_body},
                    )

            cur_all_entries = wl_store.load_all_entries()
            cur_logged = index_issue_entries(issue_ref, cur_all_entries)
            fresh_voided, fresh_untrusted_voids = resolve_trusted_voided_ids(issue, owner, cur_logged, require_logged=True)
            comments_by_id = {
                int(c["id"]): c
                for c in issue.get("comments", [])
                if isinstance(c.get("id"), int) and not isinstance(c.get("id"), bool)
            }
            for s_key, s_cid in landed_by_key.items():
                if s_key == receipt_key:
                    continue
                c_obj = comments_by_id.get(s_cid)
                s_rec = parse_comment_record(c_obj) if c_obj is not None else None
                if c_obj is None:
                    deleted_cids = sorted(
                        cid for k, cid in landed_by_key.items() if k != receipt_key and comments_by_id.get(cid) is None
                    )
                    remaining_cids = sorted(
                        cid for cid in landed_cids if cid not in set(deleted_cids) and comments_by_id.get(cid) is not None
                    )
                    rec_msg = _format_deleted_comment_recovery(
                        issue_ref, deleted_cids, remaining_cids=remaining_cids
                    )
                    raise CommitStageError(
                        f"在途回执封口前检测到已入账子评论 #{s_cid}（{s_key}）已被平台删除，已中止封口：{rec_msg}",
                        exit_code=4,
                        stage="B",
                        issue_ref=issue_ref,
                        landed_comment_ids=landed_cids,
                        recovery=rec_msg,
                        details={"mutated_body": mutated_body, "deleted_comment_ids": deleted_cids},
                    )
                if (
                    s_cid in fresh_voided
                    or c_obj.get("author") != owner
                    or not isinstance(s_rec, dict)
                    or s_rec.get("key") != s_key
                    or not _logged_entry_matches_comment(
                        cur_logged.get(s_cid), c_obj, s_rec, issue_ref=issue_ref, bkey=bkey, owner=owner
                    )
                    or comment_semantic_hash(c_obj) != planned.planned_semantic_hashes.get(s_key)
                ):
                    rec_msg = format_void_recovery(issue_ref, landed_cids)
                    raise CommitStageError(
                        f"在途回执封口前检测到已入账子评论 #{s_cid}（{s_key}）被外部修改、删除或作废，已中止封口：{rec_msg}",
                        exit_code=4,
                        stage="B",
                        issue_ref=issue_ref,
                        landed_comment_ids=landed_cids,
                        recovery=rec_msg,
                        details={"mutated_body": mutated_body},
                    )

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
                if landed_cids or mutated_body:
                    _raise_stage_b_forge_error(exc, context_msg="封口前复核")
                raise
            except (ValidationError, OSError) as exc:
                if landed_cids or mutated_body:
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

            fresh_base = fold_issue(issue, owner, exclude_comment_ids=(set(landed_cids) | cur_dups | fresh_untrusted_voids) or None)
            fresh_att = (fresh_base.unit_attempts.get(unit_id) or {}).get(attempt)
            try:
                seal_stopped = (
                    fresh_att is None
                    or fresh_att.stopped is not None
                    or _is_late_before_delivery(forge, config, fresh_base, unit_id, attempt, fresh_att, host_store=hstore)
                )
            except ForgeError as exc:
                if landed_cids or mutated_body:
                    _raise_stage_b_forge_error(exc, context_msg="封口前复核叫停状态")
                raise
            if not seal_stopped:
                return
            if not landed_cids and not mutated_body:
                planned = _build_planned_bundle(
                    args=args,
                    forge=forge,
                    config=config,
                    issue=issue,
                    issue_ref=issue_ref,
                    base_folded=fresh_base,
                    brief_rec=brief_rec,
                    ctx=ctx,
                    cwd=cwd,
                    wl_store=wl_store,
                    is_late=True,
                    render_title=render_title,
                )
                return
            rec_msg = format_void_recovery(issue_ref, landed_cids) if landed_cids else f"需求 {issue_ref} 封口前发生叫停，请由搭档介入处理"
            raise CommitStageError(
                f"在途回执封口前检测到叫停/坏记录/外部关单/状态变更，已中止封口（禁止补写 late=True）：{rec_msg}",
                exit_code=4,
                stage="B",
                issue_ref=issue_ref,
                landed_comment_ids=landed_cids,
                recovery=rec_msg,
                details={"aborted_by_stop_trigger": True, "mutated_body": mutated_body},
            )

        # Step B1: Write sub-comments first (design -> reviews -> problems), skipping already-logged matches.
        for rec_obj, rec_body in planned.comments[:-1]:
            if rec_obj["key"] in logged_partials_by_key:
                continue
            _post_and_log_comment(rec_obj, rec_body, is_terminal=False)

        # Step B2: Update issue body AFTER design comment is posted & logged (D4-A #3).
        if not planned.is_late and planned.design_content is not None and planned.target_body_sha256 is not None:
            if issue_body_matches_sha256(issue.get("body"), planned.target_body_sha256):
                mutated_body = True
            else:
                try:
                    forge.update_issue(issue_ref, body=planned.design_content)
                except ForgeError as exc:
                    _raise_stage_b_forge_error(exc, context_msg="更新需求正文")
                mutated_body = True

        # Step B3: Re-check stop triggers, body integrity, and sub-comments right before terminal receipt.
        _recheck_before_seal()

        # Step B4: Post terminal receipt comment last.
        term_rec, term_body = planned.comments[-1]
        terminal_comment = _post_and_log_comment(term_rec, term_body, is_terminal=True)

        # Step C: Non-fatal derived sync (labels + ledger view).
        _try_nonfatal_sync(forge, issue_ref, owner, config=config, write_log=wl_store)

    _print_receipt_output(
        str(terminal_comment.get("url", "")),
        status_label="新记",
        planned=planned,
        written_comp=written_comp,
        as_json=bool(getattr(args, "json", False)),
        issue_ref=issue_ref,
        receipt_key=receipt_key,
        brief_key=bkey,
        config=config,
    )
    return 0
