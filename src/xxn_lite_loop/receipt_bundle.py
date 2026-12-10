"""Stage A receipt bundle planning, digest computation, and in-flight intent construction."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .body_hash import issue_body_sha256
from .design_convert import expected_repos_for_issue, prepare_design_submission
from .design_validate import compute_design_hashes
from .engine import FoldedIssue, evaluate_reviews_against_limit, is_merge_unit, review_limit_exceeded
from .forge import now_iso
from .paths import WorkdirContext, _extract_loop_rel_with_platform, active_loop_home, parse_loop_workdir
from .pr_hydration import resolve_target_repo
from .receipt_intent import verify_intent_body_integrity, verify_intent_bound_items
from .schema import (
    ValidationError,
    is_valid_pid,
    parse_comment_record,
    parse_markdown_frontmatter,
    render_record_comment,
    validate_receipt_against_context,
    validate_record,
)
from .write_log import WriteLogStore, comment_semantic_hash, content_digest
from .write_ops import record_entry


@dataclass
class _PlannedBundle:
    comments: list[tuple[dict[str, Any], str]]
    design_content: str | None
    design_short_hash: str | None
    expected_old_body_sha256: str
    target_body_sha256: str | None
    expected_old_body_raw_sha256: str
    target_body_raw_sha256: str | None
    planned_keys: list[str]
    planned_semantic_hashes: dict[str, str]
    bundle_digest: str
    is_late: bool
    extra_refs: list[str]
    raw_input_sha256: str = ""
    companion_doc: str | None = None
    oversized_split: dict[str, Any] | None = None


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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


def _verify_delivery_head(receipt: dict[str, Any], brief: dict[str, Any], folded: FoldedIssue, ctx: WorkdirContext) -> None:
    bound = receipt.get("delivery_pr")
    if not bound or receipt.get("late") or not (
        receipt["status"] == "完成" or (receipt["status"] == "待确认" and receipt.get("after_confirm") == "完成")
    ):
        return

    unit_id, attempt = receipt["stage"], receipt["attempt"]
    att = (folded.unit_attempts.get(unit_id) or {}).get(attempt)
    repo = resolve_target_repo(folded, unit_id, att)
    workdir = brief.get("workdir")
    if isinstance(workdir, dict):
        candidates = [raw for name, raw in workdir.items() if os.path.normcase(name) == os.path.normcase(repo)]
    else:
        candidates = workdir if isinstance(workdir, list) else [workdir]
    session_dir = os.path.normcase("/".join(ctx.rel_path.split("/")[:3]))
    for raw in candidates:
        if not isinstance(raw, str):
            continue
        extracted = _extract_loop_rel_with_platform(raw, allow_tilde_logical=True)
        if extracted is None:
            continue
        path = Path(active_loop_home()).joinpath(*extracted[0].split("/"))
        target_ctx = parse_loop_workdir(str(path))
        if target_ctx is None or not target_ctx.part_repo:
            continue
        target_session = os.path.normcase("/".join(target_ctx.rel_path.split("/")[:3]))
        if target_session == session_dir and os.path.normcase(target_ctx.part_repo) == os.path.normcase(repo):
            break
    else:
        raise ValidationError(f"简报工作目录中找不到目标仓 {repo!r}，请在当前会话工作目录检出目标仓后重新交回")

    env = {
        key: value for key, value in os.environ.items()
        if key.upper() not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"}
    }
    try:
        if not (path / ".git").exists():
            raise ValidationError(f"简报工作目录 {str(path)!r} 中找不到目标仓 {repo!r} 的 Git 检出，请检出后重新交回")
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel", "--verify", "HEAD^{commit}"], cwd=path,
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValidationError(f"无法读取目标仓 {repo!r} 的 Git HEAD（{path}）：{exc}") from exc
    top, _, head = result.stdout.strip().rpartition("\n")
    if result.returncode or not head:
        raise ValidationError(f"无法读取目标仓 {repo!r} 的 Git HEAD（{path}）：{result.stderr.strip()}")
    if Path(top).resolve() != path.resolve():
        raise ValidationError(f"简报工作目录 {str(path)!r} 中找不到目标仓 {repo!r} 的 Git 检出，请检出后重新交回")
    if head != bound["head"]:
        raise ValidationError(
            f"目标仓 {repo!r} 的 Git HEAD {head} 与 PR {bound['pr']} 的提交 {bound['head']} 不一致，"
            "请先拉取并核对远端新提交，重新审稿后再交回"
        )


def _observe_delivery_pr(issue: dict[str, Any], unit_id: str, attempt: int) -> dict[str, Any]:
    if not is_merge_unit(unit_id):
        return {}
    pr = (issue.get("prs") or {}).get(f"{unit_id}#{attempt}")
    if pr is None:
        return {"delivery_pr": None}
    if pr.get("error"):
        raise ValidationError(f"查询 {unit_id}#{attempt} 的 PR 失败：{pr['error']}。请解决后重新交回")
    if not pr.get("pr") or not pr.get("head"):
        raise ValidationError(f"查询 {unit_id}#{attempt} 的 PR 缺少编号或提交，请核对后重新交回")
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
    legacy_raw_body_hash: bool = False,
    delivery_fields: dict[str, Any] | None = None,
    observe_delivery: bool = False,
) -> _PlannedBundle:
    """Parse input files, plan all comments for this receipt bundle, and run Stage A validation."""
    unit_id, attempt, bkey = brief_rec.get("stage") or "", brief_rec.get("attempt"), brief_rec["key"]
    raw_file_text = Path(args.file).read_text(encoding="utf-8")
    meta, body = parse_markdown_frontmatter(raw_file_text)
    if "by" in meta:
        raise ValidationError("公共字段 by 由脚本按工作目录推断，不允许手动填写（I5）")
    if "delivery_pr" in meta:
        raise ValidationError("receipt.delivery_pr 由 Loop 读取平台 PR 填写")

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

    pre_folded = (issue, base_folded)
    design_content: str | None = None
    design_fields: dict[str, Any] | None = None
    design_short_hash: str | None = None
    design_body_msg = ""
    companion_doc: str | None = None
    oversized_split: dict[str, Any] | None = None
    raw_design_file_text: str | None = None
    if has_design:
        if design_file_cli or design_file_fm:
            raw_df = str(design_file_cli or design_file_fm)
            p_df = Path(raw_df) if Path(raw_df).is_absolute() else Path(cwd) / raw_df
            design_content, origin_val = p_df.read_text(encoding="utf-8"), raw_df
            raw_design_file_text = design_content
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
        if legacy_raw_body_hash:
            raw_full = _sha256_text(design_content)[:12]
            prev_d = base_folded.design
            if prev_d is not None and raw_full == prev_d.get("hash"):
                full_hash = raw_full
                d_hash = str(prev_d.get("design_hash") or prep.design_hash)
                t_hash = str(prev_d.get("te_hash") or prep.te_hash)
            else:
                _, d_hash, t_hash = compute_design_hashes(design_content)
                full_hash = raw_full
        else:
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
            record_entry(
                forge, config, issue_ref, "design", design_fields, design_body_msg,
                cwd=cwd, verified_brief_rec=brief_rec, dry_run=True, write_log=wl_store, pre_folded=pre_folded,
            )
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
                    r_summary, cwd=cwd, verified_brief_rec=brief_rec, dry_run=True, write_log=wl_store, pre_folded=pre_folded,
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
                    p_body, cwd=cwd, verified_brief_rec=brief_rec, dry_run=True, write_log=wl_store, pre_folded=pre_folded,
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
    elif observe_delivery:
        meta.update(_observe_delivery_pr(issue, unit_id, attempt))
    elif delivery_fields is not None:
        meta.update(delivery_fields)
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
    if observe_delivery:
        _verify_delivery_head(receipt_rec, brief_rec, base_folded, ctx)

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

    expected_old_body_raw_sha256 = _sha256_text(str(issue.get("body") or ""))
    target_body_raw_sha256 = _sha256_text(design_content) if (design_content is not None and not is_late) else None
    if legacy_raw_body_hash:
        expected_old_body_sha256 = expected_old_body_raw_sha256
        target_body_sha256 = target_body_raw_sha256
    else:
        expected_old_body_sha256 = issue_body_sha256(issue.get("body"))
        target_body_sha256 = issue_body_sha256(design_content) if (design_content is not None and not is_late) else None
    bundle_digest = _compute_bundle_digest(comments=comments, target_body_sha256=target_body_sha256, extra_refs=extra_refs, is_late=is_late)
    raw_input_sha256 = _sha256_text(
        json.dumps(
            {
                "file": raw_file_text,
                "design_file": raw_design_file_text,
                "extra_refs": list(extra_refs),
                "max_chars": max_chars,
                "detail_link": detail_link,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return _PlannedBundle(
        comments=comments,
        design_content=None if is_late else design_content,
        design_short_hash=None if is_late else design_short_hash,
        expected_old_body_sha256=expected_old_body_sha256,
        target_body_sha256=target_body_sha256,
        expected_old_body_raw_sha256=expected_old_body_raw_sha256,
        target_body_raw_sha256=target_body_raw_sha256,
        planned_keys=planned_keys,
        planned_semantic_hashes=planned_sem_hashes,
        bundle_digest=bundle_digest,
        is_late=is_late,
        extra_refs=extra_refs,
        raw_input_sha256=raw_input_sha256,
        companion_doc=None if is_late else companion_doc,
        oversized_split=None if is_late else oversized_split,
    )


def _build_planned_bundle_for_existing_intent(existing_intent: dict[str, Any], **kwargs: Any) -> _PlannedBundle:
    """Build planned bundle for an existing intent, falling back to pre-hotfix raw body hashing only when
    the legacy bundle_digest matches verbatim (preserves cross-version resume and cleanup verification)."""
    delivery_fields = {"delivery_pr": existing_intent["delivery_pr"]} if "delivery_pr" in existing_intent else None
    planned = _build_planned_bundle(**kwargs, delivery_fields=delivery_fields)
    if (
        planned.bundle_digest != existing_intent.get("bundle_digest")
        and planned.design_content is not None
        and isinstance(existing_intent.get("target_body_sha256"), str)
        and existing_intent["target_body_sha256"]
    ):
        legacy_planned = _build_planned_bundle(**kwargs, legacy_raw_body_hash=True, delivery_fields=delivery_fields)
        if legacy_planned.bundle_digest == existing_intent.get("bundle_digest"):
            return legacy_planned
    return planned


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
    receipt = planned.comments[-1][0]
    return {
        **({"delivery_pr": receipt["delivery_pr"]} if "delivery_pr" in receipt else {}),
        "fq_brief": fq_brief, "issue": issue_ref, "issue_title": issue_title, "unit": unit_id, "attempt": attempt,
        "by": role, "workdir": workdir, "bundle_digest": planned.bundle_digest, "raw_input_sha256": planned.raw_input_sha256,
        "pre_write_max_comment_id": pre_max,
        "expected_old_body_sha256": planned.expected_old_body_sha256, "target_body_sha256": planned.target_body_sha256,
        "expected_old_body_raw_sha256": planned.expected_old_body_raw_sha256, "target_body_raw_sha256": planned.target_body_raw_sha256,
        "design_short_hash": planned.design_short_hash, "body_updated": False, "planned_keys": list(planned.planned_keys),
        "planned_semantic_hashes": dict(planned.planned_semantic_hashes),
        "items": {k: {"state": "unsent", "attempted_at": None, "comment_id": None, "resend_of": None} for k in planned.planned_keys},
        "created_at": now_iso(), "aborted_by_stop_trigger": False, "is_late": planned.is_late,
    }
