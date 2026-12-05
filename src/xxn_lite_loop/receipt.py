"""Receipt submission command (`loop receipt`) with B4 per-issue locking and 3-stage commit boundaries.

Note: Phase 4 PR 4A will extend this module with the full Astra B3 4-state receipt-resume engine.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any

from .engine import (
    evaluate_reviews_against_limit,
    fold_issue,
    is_merge_unit,
    review_limit_exceeded,
)
from .forge import ForgeError
from .schema import (
    ValidationError,
    check_design_sections,
    compute_design_hashes,
    is_cwd_within_brief_workdir,
    is_valid_pid,
    parse_markdown_frontmatter,
    render_record_comment,
    validate_receipt_against_context,
    validate_record,
)
from .store import now_iso, parse_fq_key
from .write_log import WriteLogStore
from .write_ops import (
    _append_write_log,
    _is_late_before_delivery,
    _issue_lock_for,
    _require_workdir_ctx,
    _resolve_fq_record,
    _resolve_write_log,
    _try_nonfatal_sync,
    raise_stage_b_partial_remote_error,
    raise_stage_b_write_log_error,
    record_entry,
)

__all__ = ["cmd_receipt"]


def cmd_receipt(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
) -> int:
    """R5-S1, R5-H1, R5-H4, R5-R3, R5-R4 & B4: Single atomic `loop receipt` submission for 阶段/修复/复盘 sessions.
    Acquires per-issue lock (refresh -> validate -> commit) and enforces 3-stage exit codes."""
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
    if ctx.role not in {"阶段", "修复", "复盘"}:
        raise ValidationError(f"loop receipt 只能由阶段/修复/复盘会话执行，当前目录角色为 {ctx.role!r}（I5/R5-S1）")

    try:
        lock_issue_ref, _ = parse_fq_key(args.brief)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    wl_store = _resolve_write_log(write_log, forge=forge)
    hstore = host_store if host_store is not None else forge

    with _issue_lock_for(lock_issue_ref, write_log=wl_store, forge=forge):
        forge.refresh()
        if hstore is not forge and hasattr(hstore, "refresh"):
            hstore.refresh()

        issue_ref, brief_rec = _resolve_fq_record(forge, config, args.brief)
        if brief_rec["kind"] != "brief":
            raise ValidationError(f"--brief 指向的 {args.brief!r} 不是 brief 记录")

        if ctx.issue_ref:
            issue_mismatch = (
                ctx.issue_ref.lower() != issue_ref.lower()
                if ctx.is_windows
                else ctx.issue_ref != issue_ref
            )
            if issue_mismatch:
                raise ValidationError(
                    f"单元会话工作目录所属需求为 {ctx.issue_ref!r}，不能写入目标需求 {issue_ref!r}（I5 R4-N12）"
                )

        if not is_cwd_within_brief_workdir(cwd, brief_rec.get("workdir")):
            raise ValidationError(
                f"当前工作目录 {cwd!r} 不在简报 {args.brief} 的 workdir {brief_rec.get('workdir')!r} 内（I5）"
            )

        owner = config["owner"]
        issue = forge.get_issue(issue_ref)
        owner_folded = fold_issue(issue, owner)

        unit_id = brief_rec.get("stage") or ""
        attempt = brief_rec.get("attempt")
        bkey = brief_rec["key"]

        # R5-H1: Freeze check BEFORE reading/writing anything
        if f"stopped:{bkey}" in owner_folded.by_key:
            raise ValidationError("该简报已记 stopped，不再收任何回执或记录（I4/I5/R5-H1）")
        if f"receipt:{unit_id}#{attempt}" in owner_folded.by_key:
            raise ValidationError(
                f"简报 {bkey} 已提交过回执，写权限已冻结，禁止二次提交（R5-H1/R5-S1）"
            )

        raw = Path(args.file).read_text(encoding="utf-8")
        meta, body = parse_markdown_frontmatter(raw)
        if "by" in meta:
            raise ValidationError("公共字段 by 由脚本按工作目录推断，不允许手动填写（I5）")

        # Pop bundled fields (R5-S1)
        design_obj = meta.pop("design", None)
        design_file_fm = meta.pop("design_file", None)
        design_file_cli = getattr(args, "design_file", None)
        reviews_raw = meta.pop("reviews", None)
        problems_raw = meta.pop("problems", None)

        # Check stage eligibility for bundled fields
        has_design = design_obj is not None or design_file_fm is not None or design_file_cli is not None
        if has_design and unit_id not in {"1", "2"}:
            raise ValidationError(f"只有阶段 1/2 的回执允许携带 design / --design-file，当前单元为 {unit_id!r}（R5-S1）")
        if reviews_raw is not None and not is_merge_unit(unit_id):
            raise ValidationError(f"只有交付小阶段（3.x）和修复批次（3.修-B<k>）允许携带 reviews，当前单元为 {unit_id!r}（R5-S1）")
        if problems_raw is not None and unit_id != "4":
            raise ValidationError(f"只有阶段 4 的回执允许携带 problems，当前单元为 {unit_id!r}（R5-S1）")

        # 1. Pre-validate bundled design (stages 1 / 2)
        design_content: str | None = None
        design_fields: dict[str, Any] | None = None
        design_body_msg: str = ""
        if has_design:
            origin_val: str | None = None
            if design_file_cli:
                p_df = Path(design_file_cli)
                if not p_df.is_absolute():
                    p_df = Path(cwd) / p_df
                design_content = p_df.read_text(encoding="utf-8")
                origin_val = str(design_file_cli)
            elif design_file_fm:
                p_df = Path(str(design_file_fm))
                if not p_df.is_absolute():
                    p_df = Path(cwd) / p_df
                design_content = p_df.read_text(encoding="utf-8")
                origin_val = str(design_file_fm)
            elif isinstance(design_obj, dict):
                if not isinstance(design_obj.get("body"), str) or not design_obj["body"].strip():
                    raise ValidationError("回执 design 字段必须为含非空 body 字符串的对象（R5-S1）")
                design_content = design_obj["body"]
                origin_val = str(design_obj.get("origin") or args.file)
            else:
                raise ValidationError("回执 design 字段格式非法，需为 {body, origin?} 对象或使用 --design-file（R5-S1）")

            next_ver = (owner_folded.design["version"] + 1) if owner_folded.design else 1
            full_hash, d_hash, t_hash = compute_design_hashes(design_content)
            missing = check_design_sections(design_content)
            design_fields = {
                "key": f"design:v{next_ver}",
                "stage": unit_id,
                "attempt": attempt,
                "refs": [bkey],
                "version": next_ver,
                "hash": full_hash,
                "design_hash": d_hash,
                "te_hash": t_hash,
                "origin": origin_val or args.file,
                "missing": missing,
            }
            design_body_msg = f"随阶段 {unit_id} 回执更新设计文档 v{next_ver}（hash={full_hash}，missing={missing}）"
            record_entry(
                forge, config, issue_ref, "design", design_fields, design_body_msg,
                cwd=cwd, verified_brief_rec=brief_rec, dry_run=True, write_log=wl_store,
            )

        # 2. Pre-validate bundled reviews (3.x / 3.修-B<k>); P-6 allows full 1..k history with status="卡住"
        eff_limit = (
            int(owner_folded.plan["review_limit"])
            if (owner_folded.plan and owner_folded.plan.get("review_limit"))
            else None
        )
        review_items: list[tuple[dict[str, Any], str]] = []
        if reviews_raw is not None:
            if not isinstance(reviews_raw, list):
                raise ValidationError("回执 reviews 必须为列表（R5-S1）")
            expected_round = 1
            for idx_r, item in enumerate(reviews_raw):
                if not isinstance(item, dict):
                    raise ValidationError(f"回执 reviews[{idx_r}] 必须为对象（R5-S1）")
                rnd = item.get("round")
                if not isinstance(rnd, int) or isinstance(rnd, bool) or rnd != expected_round:
                    raise ValidationError(
                        f"回执 reviews[{idx_r}].round={rnd!r} 非法：轮次必须从 1 起连续递增（期望 {expected_round}）（R5-S1）"
                    )
                expected_round += 1
                r_pass = item.get("pass")
                r_blocking = item.get("blocking")
                r_summary = str(item.get("summary") or f"第 {rnd} 轮代码评审")
                r_fields: dict[str, Any] = {
                    "v": 1,
                    "kind": "review",
                    "key": f"review:{unit_id}#{attempt}-r{rnd}",
                    "by": ctx.role,
                    "stage": unit_id,
                    "attempt": attempt,
                    "refs": [bkey],
                    "round": rnd,
                    "pass": r_pass,
                    "blocking": r_blocking,
                    "at": now_iso(),
                }
                record_entry(
                    forge, config, issue_ref, "review",
                    {k: v for k, v in r_fields.items() if k not in {"v", "kind", "by", "at"}},
                    r_summary,
                    cwd=cwd, verified_brief_rec=brief_rec, dry_run=True, write_log=wl_store,
                )
                review_items.append((r_fields, r_summary))

        # 3. Pre-validate bundled problems (stage 4)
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
                prev_cnt = seq_counts.get(pid, sum(1 for r in owner_folded.records if r["kind"] == "problem" and r.get("pid") == pid))
                seq_counts[pid] = prev_cnt + 1
                p_fields: dict[str, Any] = {
                    "v": 1,
                    "kind": "problem",
                    "key": f"problem:{pid}:{prev_cnt + 1}",
                    "by": ctx.role,
                    "stage": unit_id,
                    "attempt": attempt,
                    "refs": [bkey],
                    "pid": pid,
                    "triage": item.get("triage"),
                    "state": item.get("state"),
                    "baseline": item.get("baseline"),
                    "at": now_iso(),
                }
                if item.get("repro") is not None:
                    p_fields["repro"] = str(item["repro"])
                p_body = str(item.get("body") or item.get("repro") or f"阶段 4 登记/更新问题 {pid}")
                record_entry(
                    forge, config, issue_ref, "problem",
                    {k: v for k, v in p_fields.items() if k not in {"v", "kind", "by", "at"}},
                    p_body,
                    cwd=cwd, verified_brief_rec=brief_rec, dry_run=True, write_log=wl_store,
                )
                problem_items.append((p_fields, p_body))

        # Check R5-H4 & P-1 late_delivery BEFORE committing bundled items
        att_obj = (owner_folded.unit_attempts.get(unit_id) or {}).get(attempt)
        is_late = _is_late_before_delivery(forge, config, owner_folded, unit_id, attempt, att_obj, host_store=hstore)

        # 4. Prepare receipt record & run full contextual validation (R5-R3 & R5-R4)
        extra_refs = [r for r in (getattr(args, "refs", None) or "").split(",") if r]
        base_refs = [bkey]
        for er in extra_refs:
            if er not in base_refs:
                base_refs.append(er)
        if design_fields is not None and not is_late:
            if design_fields["key"] not in base_refs:
                base_refs.append(design_fields["key"])

        meta.pop("late", None)
        if is_late:
            meta["late"] = True
        meta["stage"] = unit_id
        meta["attempt"] = attempt
        meta["refs"] = base_refs
        meta.setdefault("key", f"receipt:{unit_id}#{attempt}")

        receipt_check_rec = dict(meta)
        receipt_check_rec["v"] = 1
        receipt_check_rec["kind"] = "receipt"
        receipt_check_rec["by"] = ctx.role
        receipt_check_rec.setdefault("at", now_iso())
        validate_record(receipt_check_rec, body)

        if not is_late:
            overlaid_reviews = [rf for rf, _ in review_items]
            rev_lim_hit, _ = evaluate_reviews_against_limit(overlaid_reviews, eff_limit)
            if att_obj and review_limit_exceeded(owner_folded.plan, att_obj):
                rev_lim_hit = True
            latest_rev = overlaid_reviews[-1] if overlaid_reviews else (att_obj.reviews[-1] if (att_obj and att_obj.reviews) else None)

            eff_probs: dict[str, tuple[str, str]] = {
                pid: (fp.triage, fp.state) for pid, fp in owner_folded.problems.items()
            }
            for pf, _ in problem_items:
                eff_probs[pf["pid"]] = (pf["triage"], pf["state"])
            overlaid_pending = [
                {"pid": pid, "triage": tr, "state": st}
                for pid, (tr, st) in sorted(eff_probs.items())
                if st != "关闭" and ((tr == "修" and st == "待修") or tr in {"有争议", "改设计"})
            ]
            validate_receipt_against_context(
                receipt_check_rec,
                brief_rec,
                overlaid_pending,
                latest_review=latest_rev,
                review_limit_hit=rev_lim_hit,
            )

        # 5. Stage B commit: acquire write-log lock & track landed mutations for exact rc=3/rc=4
        wl_store.verify_writable()
        mutated_body = False
        landed_cids: list[int] = []

        def _commit_comment(rec_obj: dict[str, Any], rec_body: str) -> dict[str, Any]:
            try:
                c = forge.add_comment(issue_ref, owner, render_record_comment(issue["title"], rec_obj, rec_body))
            except ForgeError as exc:
                if mutated_body or landed_cids:
                    receipt_body_recovery: str | None = None
                    if mutated_body and not landed_cids:
                        df_flag = f" --design-file {design_file_cli}" if design_file_cli else ""
                        receipt_body_recovery = (
                            f"需求 {issue_ref} 正文已更新但回执/设计评论未落盘，请核对正文后在原工作目录重跑 "
                            f"`loop receipt --brief {args.brief} --file {args.file}{df_flag}`"
                        )
                    raise_stage_b_partial_remote_error(
                        issue_ref,
                        landed_cids,
                        exc,
                        mutated_body=mutated_body,
                        recovery_override=receipt_body_recovery,
                    )
                raise
            landed_cids.append(c["id"])
            try:
                _append_write_log(issue_ref, c, rec_obj, write_log=wl_store)
            except OSError as exc:
                raise_stage_b_write_log_error(issue_ref, landed_cids, exc)
            return c

        with wl_store.write_session():
            issue = forge.get_issue(issue_ref)
            if not is_late:
                if design_fields is not None and design_content is not None:
                    forge.update_issue(issue_ref, body=design_content)
                    mutated_body = True
                    d_rec = {"v": 1, "kind": "design", "by": ctx.role, "at": now_iso(), **design_fields}
                    _commit_comment(d_rec, design_body_msg)
                for rf, r_summary in review_items:
                    _commit_comment(rf, r_summary)
                for pf, p_body in problem_items:
                    _commit_comment(pf, p_body)

            comment = _commit_comment(receipt_check_rec, body)

        # Stage C: Non-fatal derived view refresh
        _try_nonfatal_sync(forge, issue_ref, owner)
        print(f"{comment['url']}\t新记")
        return 0
