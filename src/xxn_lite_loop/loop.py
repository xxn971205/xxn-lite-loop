#!/usr/bin/env python3
"""CLI entrypoint for loop-proto-scratch (aligned to ch5-r4.md: Invariants I1–I8 + 5.1/5.2/5.3/5.8/5.10)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .engine import (
    ENTRY_ASK_RE,
    _batch_problems_for_unit,
    _completion_basis_info,
    _host_contradictions_for_issue,
    _host_running_briefs_for_issue,
    _latest_review_has_blocking,
    _valid_merge_confirm_for_attempt,
    all_running_briefs,
    all_unstopped_briefs,
    check_d1_completion_conditions,
    compute_branch_lineage,
    compute_labels,
    current_stage_obj,
    default_work_branch,
    default_workdir,
    design_reconfirm_needed,
    evaluate_issue,
    evaluate_reviews_against_limit,
    fold_issue,
    has_release_override,
    has_stop_trigger_before_delivery,
    is_attempt_invalidated_by_design,
    is_mainline_unit,
    is_merge_unit,
    issue_lifecycle,
    load_methods_for_unit,
    loop_next,
    parse_session_limit,
    plan_supports_back_to_planning,
    render_brief_body,
    render_ledger_body,
    review_limit_exceeded,
    ruling_policy_for_unit,
)
from .forge import (
    ForgeConflictError,
    ForgeError,
    ForgeNetworkError,
    ForgeNotFoundError,
    ForgeRateLimitError,
    extract_pr_repo,
)
from .schema import (
    AUTO_CLOSE_RE,
    DOWNGRADE_ASK_KEY_RE,
    MERGE_ASK_KEY_RE,
    TIER_ORDER,
    VALID_TIERS,
    ValidationError,
    active_loop_home,
    canonicalize_posix_path,
    check_design_sections,
    compute_design_hashes,
    extract_loop_rel_path,
    is_cwd_within_brief_workdir,
    is_delivery_substage,
    is_fix_batch_unit,
    is_valid_pid,
    is_windows_style_path,
    parse_comment_record,
    parse_loop_workdir,
    parse_markdown_frontmatter,
    render_record_comment,
    resolve_ctx_unit_against_briefs,
    to_windows_extended_path,
    unit_to_session_role,
    validate_confirm_against_ask,
    validate_receipt_against_context,
    validate_record,
)
from .store import FakeForge, issue_visible_to_owner, now_iso, parse_fq_key
from .write_log import (
    JsonlWriteLogStore,
    WriteLogCorruptedError,
    WriteLogStore,
    comment_semantic_hash,
    content_digest as _content_digest,
    issue_lock,
    issue_lock_path,
    reconcile_issue_write_log,
    resolve_loop_storage_dir,
    write_log_path,
)
from .write_ops import (
    MergePendingStore,
    hydrate_issue_prs,
    resolve_expected_base_branch,
    resolve_target_repo,
)


def load_config(config_path: str | Path) -> dict[str, Any]:
    p = Path(config_path)
    if not p.exists():
        raise FileNotFoundError(f"config file not found: {p}")
    return json.loads(p.read_text(encoding="utf-8"))


def _require_workdir_ctx(cwd: str) -> Any:
    """5.1 I5 & 5.10 (R4-N9/N11): 工作目录只取真实 os.getcwd()（先 realpath），必须在 Loop 根目录内。"""
    ctx = parse_loop_workdir(cwd)
    if ctx is None:
        raise ValidationError(
            f"工作目录 {cwd!r} 不在 ~/.xxn-loop/ 合法角色（roles/搭档、roles/调度、roles/巡检）或单元（work/...）目录下，拒绝写入（I5）"
        )
    return ctx


# ---------------------------------------------------------------------------
# Local Write Log & Pre-Action Reconciliation (re-exported from write_log.py)
# ---------------------------------------------------------------------------

def _resolve_write_log(
    write_log: WriteLogStore | None = None,
    *,
    forge: Any | None = None,
    fallback_dir: Path | None = None,
) -> WriteLogStore:
    if write_log is not None:
        return write_log
    resolved_fallback = fallback_dir
    if resolved_fallback is None and forge is not None:
        getter = getattr(forge, "local_fallback_dir", None)
        if callable(getter):
            candidate = getter()
            if candidate is not None:
                resolved_fallback = Path(candidate)
    return JsonlWriteLogStore(fallback_dir=resolved_fallback)


def _write_log_path(*, fallback_dir: Path | None = None) -> Path:
    return write_log_path(fallback_dir=fallback_dir)


def _append_write_log(
    issue_ref: str,
    comment: dict[str, Any],
    rec: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    fallback_dir: Path | None = None,
    forge: Any | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    store = _resolve_write_log(write_log, forge=forge, fallback_dir=fallback_dir)
    return store.append(issue_ref, comment, rec, extra=extra)


def _load_write_log(
    issue_ref: str,
    *,
    write_log: WriteLogStore | None = None,
    fallback_dir: Path | None = None,
    forge: Any | None = None,
) -> dict[int, dict[str, Any]]:
    store = _resolve_write_log(write_log, forge=forge, fallback_dir=fallback_dir)
    return store.load_issue_entries(issue_ref)


def _sync_labels_and_ledger(forge: FakeForge, issue_ref: str, owner: str) -> None:
    issue = hydrate_issue_prs(forge, forge.get_issue(issue_ref), owner)
    folded = fold_issue(issue, owner)

    new_labels = compute_labels(folded)
    forge.update_issue(issue_ref, labels=new_labels)

    body_hash = hashlib.sha256((issue.get("body") or "").encode("utf-8")).hexdigest()[:12]
    ledger_record = {
        "v": 1,
        "kind": "ledger",
        "key": "ledger",
        "by": "调度",
        "stage": "",
        "refs": [],
        "labels": new_labels,
        "body_hash": body_hash,
        "at": now_iso(),
    }
    ledger_body = render_ledger_body(folded)
    rendered = render_record_comment(issue["title"], ledger_record, ledger_body)
    if folded.ledger_comment_id is not None:
        forge.update_comment(issue_ref, folded.ledger_comment_id, rendered)
    else:
        forge.add_comment(issue_ref, owner, rendered)


def _deterministic_key(kind: str, rec: dict[str, Any], folded: Any) -> str:
    """5.1 deterministic key generation."""
    stage = rec.get("stage") or ""
    attempt = rec.get("attempt")
    if kind == "intake":
        return "intake"
    if kind == "design":
        return f"design:v{rec.get('version')}"
    if kind == "plan":
        return f"plan:v{rec.get('version')}"
    if kind == "run":
        existing = sum(1 for r in folded.records if r["kind"] == "run")
        return f"run:{existing + 1}"
    if kind == "brief":
        if not stage or attempt is None:
            raise ValidationError("brief 缺少 stage 或 attempt，无法生成 key")
        return f"brief:{stage}#{attempt}"
    if kind == "receipt":
        if not stage or attempt is None:
            raise ValidationError("receipt 缺少 stage 或 attempt，无法生成 key")
        return f"receipt:{stage}#{attempt}"
    if kind == "review":
        if not stage or attempt is None:
            raise ValidationError("review 缺少 stage 或 attempt，无法生成 key")
        return f"review:{stage}#{attempt}-r{rec.get('round')}"
    if kind == "problem":
        pid = rec.get("pid")
        if not pid:
            raise ValidationError("problem 缺少 pid，无法生成 key")
        existing = sum(1 for r in folded.records if r["kind"] == "problem" and r.get("pid") == pid)
        return f"problem:{pid}:{existing + 1}"
    if kind == "ruling":
        if not stage or attempt is None:
            raise ValidationError("ruling 缺少裁决单元 stage 或 attempt，无法生成 key")
        return f"ruling:{stage}#{attempt}"
    if kind == "ask":
        topic = rec.get("topic") or ""
        if stage and attempt is not None:
            return f"ask:{topic}:{stage}#{attempt}"
        raise ValidationError("ask 必须提供合法 key 或 (stage, attempt, topic)")
    if kind == "confirm":
        refs = rec.get("refs") or []
        for rk in refs:
            if rk in folded.asks:
                return f"confirm:{rk}"
        raise ValidationError("confirm 必须通过 refs 指向对应的 ask key 或显式提供 key")
    if kind == "follow":
        action = rec.get("action") or ""
        cursor = rec.get("cursor")
        if cursor:
            return f"follow:{action}:{cursor}"
        existing = sum(1 for r in folded.records if r["kind"] == "follow")
        return f"follow:{action}:{existing + 1}"
    if kind == "patrol":
        target = rec.get("target") or ""
        finding = rec.get("finding") or ""
        existing = sum(
            1
            for r in folded.records
            if r["kind"] == "patrol" and r.get("target") == target and r.get("finding") == finding
        )
        return f"patrol:{target}:{finding}:{existing + 1}"
    if kind == "bell":
        return f"bell:{rec.get('for')}"
    if kind == "merge":
        return f"merge:{rec.get('unit')}#{attempt}:失败"
    if kind == "stopped":
        return f"stopped:{rec.get('brief')}"
    if kind == "void":
        return f"void:{rec.get('comment')}"
    if kind == "close":
        existing = sum(1 for r in folded.records if r["kind"] == "close")
        return f"close:{existing + 1}"
    raise ValidationError(f"无法为 kind={kind!r} 生成确定性 key")


def _resolve_fq_record(
    forge: FakeForge,
    config: dict[str, Any],
    fq_key: str,
) -> tuple[str, dict[str, Any]]:
    """5.1 & 5.2 I6: Strictly parse `<repo>#<num>:<local_key>` and look up ONLY on that issue.
    Never guesses issue from cwd or scans repositories."""
    try:
        issue_ref, local_key = parse_fq_key(fq_key)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    iss = forge.get_issue(issue_ref)
    folded = fold_issue(iss, config["owner"])
    if local_key not in folded.by_key:
        raise KeyError(f"在 {issue_ref} 中未找到记录 {local_key}")
    return issue_ref, folded.by_key[local_key]


def _extract_issue_from_action_key(action_key: str) -> str | None:
    """Action keys embed `<issue>` as the 2nd colon-delimited segment, e.g. `open:o/r#1:3.2#1`."""
    parts = action_key.split(":", 2)
    if len(parts) >= 2 and "#" in parts[1]:
        return parts[1]
    return None


def _expected_record_key_for_action(action_key: str) -> str | None:
    parts = action_key.split(":", 2)
    if len(parts) < 3:
        return None
    prefix, _, rest = parts
    if prefix == "open":
        return f"brief:{rest}"
    if prefix == "stop":
        return f"stopped:brief:{rest}"
    if prefix == "ask":
        return rest
    if prefix == "auto-confirm":
        return rest
    if prefix in {
        "stop-fail",
        "corrupt",
        "external-close",
        "multi-assignee",
        "no-plan",
        "design-missing",
        "placeholder-3",
        "plan-incomplete",
        "ruling-lost",
        "patrol-warn",
        "unrecognized",
        "host-contradict",
        "reconcile-mismatch",
        "merge-evidence",
    }:
        return f"bell:{action_key}"
    return None


def _recheck_action(
    forge: FakeForge,
    config: dict[str, Any],
    action_key: str,
    issue_hint: str | None = None,
) -> tuple[str, str, dict[str, Any] | None]:
    """5.1 #8 & 5.2 #5 pre-execution re-check:
    Reload Git, check if already recorded ('已存在'), else recompute loop next ('新记' / '已失效')."""
    forge.refresh()
    owner = config["owner"]
    parsed_issue = _extract_issue_from_action_key(action_key)
    if issue_hint and parsed_issue and issue_hint != parsed_issue:
        raise ValidationError(f"--issue {issue_hint!r} 与 --action {action_key!r} 中的需求 {parsed_issue!r} 不一致（I6）")
    issue_ref = parsed_issue or issue_hint
    if not issue_ref:
        raise ValidationError(f"无法从 --action {action_key!r} 解析需求 issue（I6）")

    issue = hydrate_issue_prs(forge, forge.get_issue(issue_ref), owner)
    folded = fold_issue(issue, owner)

    # 1. Check if this action's record / platform effect ALREADY exists -> "已存在"
    rec_key = _expected_record_key_for_action(action_key)
    if rec_key is not None and rec_key in folded.by_key:
        return (
            "已存在",
            issue_ref,
            {"url": folded.comment_url_by_key[rec_key], "key": rec_key, "record": folded.by_key[rec_key]},
        )

    if action_key.startswith(f"merge:{issue_ref}:"):
        ua_key = action_key.split(":", 2)[2]
        pr_entry = (issue.get("prs") or {}).get(ua_key)
        merged_by_other = (
            isinstance(pr_entry, dict)
            and bool(pr_entry.get("merged_by"))
            and pr_entry.get("merged_by") != ua_key
        )
        has_evidence_error = isinstance(pr_entry, dict) and (
            bool(pr_entry.get("error")) or pr_entry.get("merge_order_unknown") is True
        )
        merged_info = (issue.get("merged_prs") or {}).get(ua_key)
        has_trusted_order = (
            isinstance(merged_info, dict)
            and isinstance(merged_info.get("after_comment_id"), int)
            and not isinstance(merged_info.get("after_comment_id"), bool)
        )
        if not merged_by_other and not has_evidence_error and has_trusted_order:
            if isinstance(pr_entry, dict) and pr_entry.get("state") == "merged" and bool(pr_entry.get("merged")):
                return "已存在", issue_ref, {"merged": True, "unit_attempt": ua_key}
        fail_key = f"merge:{ua_key}:失败"
        if fail_key in folded.by_key:
            return (
                "已存在",
                issue_ref,
                {"merged": False, "url": folded.comment_url_by_key[fail_key], "key": fail_key, "record": folded.by_key[fail_key]},
            )

    if action_key.startswith(f"close:{issue_ref}:") and folded.close is not None:
        ck = folded.close["key"]
        return (
            "已存在",
            issue_ref,
            {"url": folded.comment_url_by_key.get(ck, ""), "key": ck, "record": folded.close},
        )

    if action_key.startswith(f"follow-stop-rec:{issue_ref}:"):
        toggle = folded.latest_follow_toggle()
        if toggle and toggle["action"] == "停":
            tk = toggle["key"]
            return (
                "已存在",
                issue_ref,
                {"url": folded.comment_url_by_key.get(tk, ""), "key": tk, "record": toggle},
            )

    if action_key.startswith(f"close-step:{issue_ref}:"):
        step = action_key.split(":", 2)[2]
        labels = set(issue.get("labels", []))
        if step == "close_issue" and issue.get("state") == "closed":
            return "已存在", issue_ref, {"step": step}
        if step == "label_retro" and ("loop:待复盘" in labels or "loop:已结束" in labels):
            return "已存在", issue_ref, {"step": step}
        if step == "label_done" and "loop:已结束" in labels and "loop:待复盘" not in labels:
            return "已存在", issue_ref, {"step": step}

    # 2. Recompute loop next -> if action still present: "新记", else: "已失效"
    if not issue_visible_to_owner(issue, owner):
        return "已失效", issue_ref, None

    all_issues = [hydrate_issue_prs(forge, i, owner) for i in forge.list_loop_issues(config.get("repos", []), owner)]
    if not any((i.get("ref") or f"{i['repo']}#{i['number']}") == issue_ref for i in all_issues):
        all_issues = list(all_issues) + [issue]
    host_sessions = forge.data.get("sessions") if "sessions" in forge.data else None
    next_out = loop_next(
        all_issues,
        config,
        issue_filter=issue_ref,
        host_sessions=host_sessions,
    )
    for act in next_out["actions"]:
        if act["key"] == action_key:
            return "新记", issue_ref, act

    return "已失效", issue_ref, None


def record_entry(
    forge: FakeForge,
    config: dict[str, Any],
    issue_ref: str,
    kind: str,
    fields: dict[str, Any],
    body: str,
    *,
    cwd: str,
    allow_auto_pref: bool = False,
    allow_merge_cmd: bool = False,
    allow_reask_cmd: bool = False,
    allow_downgrade_ask_cmd: bool = False,
    allow_stop_cmd: bool = False,
    verified_brief_rec: dict[str, Any] | None = None,
    skip_sync: bool = False,
    dry_run: bool = False,
    write_log: WriteLogStore | None = None,
) -> dict[str, Any]:
    """Validate (I3, I5, R5-S1/H1, schema + contextual), dedup by key, append comment, log digest, sync labels & ledger."""
    if kind == "ledger":
        raise ValidationError("ledger 由脚本自动重建，不对任何角色开放命令（5.1）")
    if kind == "merge" and not allow_merge_cmd:
        raise ValidationError("merge 失败记录只能由调度经 loop merge 写入（5.1 I5）")
    if kind == "stopped" and not allow_stop_cmd:
        raise ValidationError("stopped 记录只能由调度经 loop stop --action 写入（5.1 I5）")

    ctx = _require_workdir_ctx(cwd)
    if "by" in fields and fields["by"] is not None:
        raise ValidationError("公共字段 by 由脚本按工作目录推断，不允许手动填写（I5）")

    owner = config["owner"]
    issue = forge.get_issue(issue_ref)
    owner_folded = fold_issue(issue, owner)

    rec: dict[str, Any] = dict(fields)
    rec["v"] = 1
    rec["kind"] = kind

    # Resolve `by` strictly from workdir role (5.1 I5)
    if kind == "confirm":
        if ctx.role == "搭档":
            rec["by"] = "模拟用户" if config.get("drill") else "用户"
        elif ctx.role == "调度" and allow_auto_pref:
            rec["by"] = "偏好"
        else:
            raise ValidationError(
                f"confirm 只能由搭档（by=用户/模拟用户）或调度自动通过（by=偏好）写入，当前目录角色为 {ctx.role!r}（I5）"
            )
    else:
        rec["by"] = ctx.role

    if kind == "ask" and ctx.role == "搭档" and not (allow_reask_cmd or allow_downgrade_ask_cmd):
        raise ValidationError("搭档只能用 loop reask 重问入口卡点或用 loop ask-downgrade 发起降档确认（5.1 I5 / R5-P3）")
    if kind == "ask" and ctx.role == "裁决":
        raise ValidationError("裁决会话禁止自写 ask，待您裁决统一由调度按裁决内容代记（R5-S1 / I5）")

    rec.setdefault("stage", "")
    rec.setdefault("refs", [])
    rec.setdefault("at", now_iso())

    # Enforce unit-session issue_ref, stage == workdir unit (R4-N10/N12) & brief ownership (I5) & R5-H1 freeze
    if ctx.unit_id is not None:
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
        canonical_unit, matched_brief = resolve_ctx_unit_against_briefs(ctx, owner_folded.by_key)
        assert canonical_unit is not None
        if verified_brief_rec is not None:
            vb_stage = verified_brief_rec.get("stage") or ""
            vb_mismatch = (
                vb_stage.lower() != ctx.unit_id.lower()
                if ctx.is_windows
                else vb_stage != ctx.unit_id
            )
            if vb_stage and vb_mismatch:
                raise ValidationError(
                    f"单元会话工作目录所属单元为 {ctx.unit_id!r}，与简报 stage={vb_stage!r} 不匹配（I5 R4-N10）"
                )
            if vb_stage:
                canonical_unit = vb_stage
        if rec.get("stage"):
            stage_mismatch = (
                rec["stage"].lower() != canonical_unit.lower()
                if ctx.is_windows
                else rec["stage"] != canonical_unit
            )
            if stage_mismatch:
                raise ValidationError(
                    f"单元会话工作目录所属单元为 {canonical_unit!r}，记录 stage={rec['stage']!r} 必须等于工作目录所属单元（I5 R4-N10）"
                )
        if rec.get("attempt") is not None and int(rec["attempt"]) != ctx.attempt:
            raise ValidationError(
                f"单元会话工作目录所属 attempt 为 {ctx.attempt}，记录 attempt={rec['attempt']} 不匹配（I5）"
            )
        rec["stage"] = canonical_unit
        rec["attempt"] = ctx.attempt

        # 5.1 & 5.2 I4 & R5-H1: 简报已记 stopped 或（非跟进会话）已交 receipt/ruling 后，立即冻结全部写权限
        own_stopped_key = f"stopped:brief:{canonical_unit}#{ctx.attempt}"
        if own_stopped_key in owner_folded.by_key:
            raise ValidationError("该简报已记 stopped，不再收任何回执或记录（I4/I5/R5-H1）")
        if ctx.role != "跟进":
            if (
                f"receipt:{canonical_unit}#{ctx.attempt}" in owner_folded.by_key
                or f"ruling:{canonical_unit}#{ctx.attempt}" in owner_folded.by_key
            ):
                raise ValidationError(
                    f"简报 brief:{canonical_unit}#{ctx.attempt} 已交回执/裁决，写权限已冻结，拒收任何后续写入（R5-H1/R5-S1）"
                )

        if kind in {"receipt", "review", "problem", "ruling"}:
            if verified_brief_rec is None:
                verified_brief_rec = matched_brief
                if verified_brief_rec is None or verified_brief_rec.get("kind") != "brief":
                    bkey = f"brief:{canonical_unit}#{ctx.attempt}"
                    raise ValidationError(f"在 {issue_ref} 中未找到对应简报 {bkey}，拒绝写入（I5）")
            if not is_cwd_within_brief_workdir(cwd, verified_brief_rec.get("workdir")):
                raise ValidationError(
                    f"当前工作目录 {cwd!r} 不在简报 {verified_brief_rec['key']} 的 workdir {verified_brief_rec.get('workdir')!r} 内（I5）"
                )
        elif kind == "design" and ctx.role == "阶段":
            bkey = f"brief:{canonical_unit}#{ctx.attempt}"
            b_rec = verified_brief_rec or matched_brief or owner_folded.by_key.get(bkey)
            if b_rec is None or not is_cwd_within_brief_workdir(cwd, b_rec.get("workdir")):
                raise ValidationError(f"阶段会话写 design 时工作目录必须在自己简报 {bkey} 的 workdir 内（I5）")
        elif kind == "follow" and ctx.role == "跟进":
            bkey = f"brief:跟进#{ctx.attempt}"
            b_rec = matched_brief or owner_folded.by_key.get(bkey)
            if b_rec is None or not is_cwd_within_brief_workdir(cwd, b_rec.get("workdir")):
                raise ValidationError(f"跟进会话写 follow 时工作目录必须在自己简报 {bkey} 的 workdir 内（I5）")

    if not rec.get("key"):
        rec["key"] = _deterministic_key(kind, rec, owner_folded)

    # Inherit stage & attempt from referenced ask on user confirm (so unit/attempt linkage is preserved)
    if kind == "confirm":
        for rkey in rec.get("refs") or []:
            if rkey in owner_folded.asks:
                ref_ask = owner_folded.asks[rkey]
                if not rec.get("stage") and ref_ask.get("stage"):
                    rec["stage"] = ref_ask["stage"]
                if rec.get("attempt") is None and ref_ask.get("attempt") is not None:
                    rec["attempt"] = ref_ask["attempt"]
                break

    # R5-R6: Bind pr & head on user confirm for ask:合并进基线:<unit>#<att>:<pr_tok>:<head8> strictly from target_ask!
    if kind == "confirm" and rec.get("by") in {"用户", "模拟用户"}:
        for rkey in rec.get("refs") or []:
            m_ma = MERGE_ASK_KEY_RE.match(rkey)
            if m_ma:
                target_ask = owner_folded.asks.get(rkey)
                if target_ask is not None:
                    ask_pr = target_ask.get("pr")
                    ask_head = target_ask.get("head")
                    if ask_pr:
                        if not rec.get("pr"):
                            rec["pr"] = str(ask_pr)
                        elif str(rec["pr"]) != str(ask_pr):
                            raise ValidationError(
                                f"confirm.pr={rec['pr']!r} 与所答提问 {rkey} 绑定的 pr={ask_pr!r} 不一致（R5-R6）"
                            )
                    if ask_head:
                        if not rec.get("head"):
                            rec["head"] = str(ask_head)
                        elif str(rec["head"]) != str(ask_head):
                            raise ValidationError(
                                f"confirm.head={rec['head']!r} 与所答提问 {rkey} 绑定的 head={ask_head!r} 不一致（R5-R6）"
                            )
                break

    # R5-P3 & P-3: Inherit previous effective plan tier when optional `tier` is omitted on subsequent plans
    if kind == "plan" and owner_folded.plan is not None and rec.get("tier") is None:
        rec["tier"] = owner_folded.effective_plan_tier

    # Schema + I5 role validation
    validate_record(rec, body)

    # Contextual validation (I3 & 5.1/5.3)
    if kind == "confirm":
        target_ask = None
        for rkey in rec.get("refs") or []:
            if rkey in owner_folded.asks:
                target_ask = owner_folded.asks[rkey]
                break
        validate_confirm_against_ask(rec, target_ask)

    elif kind == "receipt":
        brief_rec = verified_brief_rec
        if brief_rec is None:
            for rkey in rec.get("refs") or []:
                if rkey in owner_folded.by_key and owner_folded.by_key[rkey]["kind"] == "brief":
                    brief_rec = owner_folded.by_key[rkey]
                    break
        if brief_rec is None and rec.get("stage") and rec.get("attempt") is not None:
            brief_rec = owner_folded.by_key.get(f"brief:{rec['stage']}#{rec['attempt']}")
        st = rec.get("stage") or ""
        att_n = rec.get("attempt")
        att_obj = (owner_folded.unit_attempts.get(st) or {}).get(att_n) if att_n is not None else None
        latest_rev = att_obj.reviews[-1] if (att_obj and att_obj.reviews) else None
        rev_lim_hit = review_limit_exceeded(owner_folded.plan, att_obj)
        validate_receipt_against_context(
            rec,
            brief_rec,
            owner_folded.pending_problems(),
            latest_review=latest_rev,
            review_limit_hit=rev_lim_hit,
        )

    elif kind == "ruling":
        # 5.2 I3 & R5-S1: 按“裁决能交什么”校验 outcome、recommendation 和问题分诊覆盖范围
        ru_id = rec.get("stage") or ""
        policy = ruling_policy_for_unit(owner_folded, ru_id)
        if rec["outcome"] not in policy["allowed_outcomes"]:
            raise ValidationError(
                f"裁决越权（I3）：{ru_id} 只允许提交 {sorted(policy['allowed_outcomes'])}，收到 outcome={rec['outcome']!r}"
            )
        if rec["outcome"] == "问题分诊":
            tpid = policy["target_pid"]
            triage = rec.get("triage") or {}
            if tpid and tpid not in triage:
                raise ValidationError(f"问题分诊必须覆盖触发问题 {tpid}（收到 {sorted(triage.keys())}）（I3）")
        if rec.get("recommendation") is not None and rec["outcome"] == "超出授权":
            if rec["recommendation"] not in policy["ask_options"]:
                raise ValidationError(
                    f"ruling.recommendation={rec['recommendation']!r} 不在脚本固定选项 {policy['ask_options']} 中（R5-S1/I3）"
                )

    elif kind == "plan":
        # R5-R2: 回需求规划的新路线须同时满足 redo 含 2 和 4，且 stages 含 2 和 4 且 2 在 4 前
        approved_downgrade_tiers: set[str] = set()
        for rkey in rec.get("refs") or []:
            m_dg = DOWNGRADE_ASK_KEY_RE.match(rkey)
            if m_dg:
                conf = owner_folded.confirms_by_ask.get(rkey)
                if conf and (conf.get("choice") == "同意降档" or conf.get("decision") == "同意"):
                    approved_downgrade_tiers.add(m_dg.group(1))
                continue
            needs_2_4 = False
            if rkey.startswith("ask:改设计:"):
                conf = owner_folded.confirms_by_ask.get(rkey)
                if conf is None or conf.get("choice") == "回需求规划":
                    needs_2_4 = True
            elif rkey.startswith("ask:待您裁决:"):
                conf = owner_folded.confirms_by_ask.get(rkey)
                if conf and conf.get("choice") == "回需求规划":
                    needs_2_4 = True
            if needs_2_4:
                ok_bp, bp_err = plan_supports_back_to_planning(rec)
                if not ok_bp:
                    raise ValidationError(bp_err)

        # R5-P3 & P-3: 路线档位自动只升不降（初版省略按定型计；新版省略已继承上一版有效档位），显式降档须先经用户同意
        if owner_folded.plan is not None:
            old_tier = owner_folded.effective_plan_tier
            new_tier = rec.get("tier")
            if old_tier in TIER_ORDER and new_tier in TIER_ORDER and TIER_ORDER[new_tier] < TIER_ORDER[old_tier]:
                if new_tier not in approved_downgrade_tiers:
                    raise ValidationError(
                        f"路线档位自动只升不降（当前 {old_tier!r} -> {new_tier!r}），降档必须先由用户同意 ask:降档:{new_tier}:*（R5-P3）"
                    )

    wl_store = _resolve_write_log(write_log, forge=forge)

    if dry_run:
        wl_store.verify_writable()
        return {"url": "", "key": rec["key"], "status": "校验通过", "dedup": False, "record": rec}

    with wl_store.write_session():
        # Dedup by key among existing non-voided owner records
        if rec["key"] in owner_folded.by_key:
            existing_url = owner_folded.comment_url_by_key[rec["key"]]
            return {
                "url": existing_url,
                "key": rec["key"],
                "status": "已存在",
                "dedup": True,
                "record": owner_folded.by_key[rec["key"]],
            }

        rendered = render_record_comment(issue["title"], rec, body)
        comment = forge.add_comment(issue_ref, owner, rendered)
        _append_write_log(issue_ref, comment, rec, write_log=wl_store)

    # R5-H5: DO NOT auto-mark host session as exited on receipt/ruling! Host stays "running" until `loop stop`.
    if not skip_sync:
        _sync_labels_and_ledger(forge, issue_ref, owner)

    return {
        "url": comment["url"],
        "key": rec["key"],
        "status": "新记",
        "dedup": False,
        "record": rec,
    }


# ---------------------------------------------------------------------------
# Subcommand Handlers (5.1 & R5)
# ---------------------------------------------------------------------------

def cmd_new(
    args: argparse.Namespace,
    forge: FakeForge,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    owner = config["owner"]
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
    if ctx.role != "搭档":
        raise ValidationError(f"loop new 只能由搭档执行，当前目录角色为 {ctx.role!r}（I5）")

    raw = Path(args.file).read_text(encoding="utf-8")
    meta, body = parse_markdown_frontmatter(raw)
    if "by" in meta:
        raise ValidationError("公共字段 by 由脚本按工作目录推断，不允许手动填写（I5）")

    intake_fields = {
        "v": 1,
        "kind": "intake",
        "key": meta.get("key") or "intake",
        "by": "搭档",
        "stage": "",
        "refs": [],
        "at": now_iso(),
        "owner": meta.get("owner", owner),
        "source": meta.get("source", "用户"),
        "repos": meta.get("repos", [args.repo]),
        "brought": meta.get(
            "brought",
            {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
        ),
    }
    # Pre-validate atomically before creating issue (acquire write-log lock & check integrity first)
    wl_store = _resolve_write_log(write_log, forge=forge)
    validate_record(dict(intake_fields), f"新建需求 {args.repo}")

    with wl_store.write_session():
        issue = forge.create_issue(
            repo=args.repo,
            title=args.title,
            body=body,
            assignee=owner,
            labels=["loop"],
        )
        intake_payload = {
            "key": intake_fields["key"],
            "owner": intake_fields["owner"],
            "source": intake_fields["source"],
            "repos": intake_fields["repos"],
            "brought": intake_fields["brought"],
        }
        res = record_entry(
            forge,
            config,
            issue["ref"],
            "intake",
            intake_payload,
            f"新建需求 {issue['ref']}",
            cwd=cwd,
            skip_sync=True,
            write_log=wl_store,
        )
    _sync_labels_and_ledger(forge, issue["ref"], owner)
    print(json.dumps({"issue": issue["ref"], "intake_url": res["url"]}, ensure_ascii=False))
    return 0


def cmd_record(
    args: argparse.Namespace,
    forge: FakeForge,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)

    # R5-S1: Work sessions & ruling sessions are FORBIDDEN from calling `loop record` directly!
    if ctx.role in {"阶段", "修复", "复盘", "裁决"}:
        raise ValidationError(
            f"{ctx.role}会话禁止直接调用 loop record {args.kind}，工作会话全周期只允许调用一次 loop receipt / loop ruling（R5-S1/I5）"
        )
    if ctx.role == "跟进" and args.kind != "follow":
        raise ValidationError(f"跟进会话只允许调用 loop record follow，禁止写入 kind={args.kind!r}（R5-S1/I5）")

    raw = Path(args.file).read_text(encoding="utf-8") if args.file else ""
    meta, body = parse_markdown_frontmatter(raw) if raw else ({}, "")
    if args.body is not None:
        body = args.body
    if "by" in meta:
        raise ValidationError("公共字段 by 由脚本按工作目录推断，不允许手动填写（I5）")

    issue_ref = args.issue
    allow_auto_pref = False

    if args.action:
        st, resolved_issue, act = _recheck_action(forge, config, args.action, issue_ref)
        issue_ref = resolved_issue
        if st == "已失效":
            print("\t已失效")
            return 0
        if st == "已存在":
            print(f"{act['url']}\t已存在")
            return 0
        assert act is not None
        if args.kind == "ask":
            local_ask_key = act.get("local_ask_key") or (
                act["ask_key"].split(":", 1)[1] if act["ask_key"].startswith(issue_ref + ":") else act["ask_key"]
            )
            meta.setdefault("key", local_ask_key)
            meta.setdefault("topic", act["topic"])
            if act.get("options"):
                meta.setdefault("options", act["options"])
            if act.get("recommendation"):
                meta.setdefault("recommendation", act["recommendation"])
            if act.get("pr"):
                meta.setdefault("pr", act["pr"])
            if act.get("head"):
                meta.setdefault("head", act["head"])
            meta.setdefault("stage", act.get("stage", ""))
            if act.get("attempt") is not None:
                meta.setdefault("attempt", act["attempt"])
            meta.setdefault("refs", act.get("refs", []))
            if not body:
                body = act.get("summary") or act["topic"]
        elif args.kind == "confirm":
            meta.setdefault("key", act["confirm_key"])
            meta.setdefault("decision", act["decision"])
            meta.setdefault("answer", act.get("answer", "按个人偏好自动通过"))
            meta.setdefault("stage", act.get("stage", ""))
            if act.get("attempt") is not None:
                meta.setdefault("attempt", act["attempt"])
            meta.setdefault("refs", act.get("refs", []))
            if act.get("pr"):
                meta.setdefault("pr", act["pr"])
            if act.get("head"):
                meta.setdefault("head", act["head"])
            if not body:
                body = act.get("answer", "按个人偏好自动通过")
            allow_auto_pref = True
        elif args.kind == "bell":
            meta.setdefault("key", act["bell_key"])
            meta.setdefault("to", act["to"])
            meta.setdefault("for", act["for"])
            meta.setdefault("stage", act.get("stage", ""))
            if act.get("attempt") is not None:
                meta.setdefault("attempt", act["attempt"])
            meta.setdefault("refs", act.get("refs", []))
            if not body:
                body = act.get("message", "")
        elif args.kind == "follow":
            meta.setdefault("key", act["follow_key"])
            meta.setdefault("action", "停")
            meta.setdefault("group", act.get("group", ""))
            meta.setdefault("refs", act.get("refs", []))
            if not body:
                body = "需求收尾或裁决停跟，停止跟进"

    if not issue_ref:
        raise ValidationError("必须提供 --issue 或可解析 issue 的 --action")

    if args.key:
        meta["key"] = args.key
    if args.stage is not None:
        meta["stage"] = args.stage
    if args.attempt is not None:
        meta["attempt"] = args.attempt
    if args.refs is not None:
        meta["refs"] = [r for r in args.refs.split(",") if r]

    # R5-R9: Partner logging user-acceptance problems directly via `loop record problem`
    if ctx.role == "搭档" and args.kind == "problem":
        meta.setdefault("triage", "修")
        meta.setdefault("state", "待修")
        meta.setdefault("stage", "")

    # R5-R9 & P-5: Partner attaching `problems: [...]` on reject confirm -> check parent confirm
    # idempotency FIRST (zero writes on replay!), then atomically validate & split before confirm!
    bundled_problems: list[tuple[dict[str, Any], str]] = []
    if ctx.role == "搭档" and args.kind == "confirm" and "problems" in meta:
        raw_probs = meta.pop("problems")
        owner_folded = fold_issue(forge.get_issue(issue_ref), config["owner"])
        target_confirm_key = meta.get("key")
        if not target_confirm_key:
            for rk in meta.get("refs") or []:
                if rk in owner_folded.asks:
                    target_confirm_key = f"confirm:{rk}"
                    break
        if target_confirm_key and target_confirm_key in owner_folded.by_key:
            existing_url = owner_folded.comment_url_by_key[target_confirm_key]
            print(f"{existing_url}\t已存在")
            return 0
        if raw_probs is not None:
            if meta.get("decision") != "拒绝":
                raise ValidationError("confirm.problems 只能附带在拒绝确认（decision='拒绝'）中（R5-R9）")
            if not isinstance(raw_probs, list) or not raw_probs:
                raise ValidationError("confirm.problems 必须为非空列表（R5-R9）")
            seq_counts: dict[str, int] = {}
            for idx_p, item in enumerate(raw_probs):
                if not isinstance(item, dict):
                    raise ValidationError(f"confirm.problems[{idx_p}] 必须为对象（R5-R9）")
                pid = item.get("pid")
                if not is_valid_pid(pid):
                    raise ValidationError(f"confirm.problems[{idx_p}].pid={pid!r} 非法（5.1/R5-R9）")
                triage_v = item.get("triage", "修")
                state_v = item.get("state", "待修")
                if triage_v != "修" or state_v != "待修":
                    raise ValidationError(
                        f"搭档代记 confirm.problems[{idx_p}] 必须固定为 triage='修' 且 state='待修'（R5-R9）"
                    )
                baseline_v = item.get("baseline")
                if not isinstance(baseline_v, str) or not baseline_v.strip():
                    raise ValidationError(f"confirm.problems[{idx_p}] 缺少非空 baseline（R5-R9）")
                prev_cnt = seq_counts.get(pid, sum(1 for r in owner_folded.records if r["kind"] == "problem" and r.get("pid") == pid))
                seq_counts[pid] = prev_cnt + 1
                p_fields: dict[str, Any] = {
                    "key": f"problem:{pid}:{prev_cnt + 1}",
                    "stage": "",
                    "refs": list(meta.get("refs") or []),
                    "pid": pid,
                    "triage": "修",
                    "state": "待修",
                    "baseline": baseline_v,
                }
                repro_v = item.get("repro")
                if repro_v is not None:
                    p_fields["repro"] = str(repro_v)
                p_body = str(repro_v or f"用户验收发现问题 {pid}")
                # Dry-run validate every problem before writing anything
                record_entry(forge, config, issue_ref, "problem", p_fields, p_body, cwd=cwd, dry_run=True, write_log=write_log)
                bundled_problems.append((p_fields, p_body))

            # Dry-run validate confirm itself before writing any problem!
            record_entry(
                forge,
                config,
                issue_ref,
                args.kind,
                meta,
                body,
                cwd=cwd,
                allow_auto_pref=allow_auto_pref,
                dry_run=True,
                write_log=write_log,
            )

    wl_store = _resolve_write_log(write_log, forge=forge)
    if bundled_problems:
        with wl_store.write_session():
            for p_fields, p_body in bundled_problems:
                record_entry(
                    forge,
                    config,
                    issue_ref,
                    "problem",
                    p_fields,
                    p_body,
                    cwd=cwd,
                    skip_sync=True,
                    write_log=wl_store,
                )
            res = record_entry(
                forge,
                config,
                issue_ref,
                args.kind,
                meta,
                body,
                cwd=cwd,
                allow_auto_pref=allow_auto_pref,
                skip_sync=True,
                write_log=wl_store,
            )
        _sync_labels_and_ledger(forge, issue_ref, config["owner"])
    else:
        res = record_entry(
            forge,
            config,
            issue_ref,
            args.kind,
            meta,
            body,
            cwd=cwd,
            allow_auto_pref=allow_auto_pref,
            write_log=wl_store,
        )
    print(f"{res['url']}\t{res['status']}")
    return 0


def cmd_brief(
    args: argparse.Namespace,
    forge: FakeForge,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    owner = config["owner"]
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
    if ctx.role != "调度":
        raise ValidationError(f"loop brief 只能由调度执行，当前目录角色为 {ctx.role!r}（I5）")

    issue_ref = args.issue
    problems_override: list[str] | None = None
    branch_override: str | None = None
    if args.action:
        st, resolved_issue, info = _recheck_action(forge, config, args.action, issue_ref)
        issue_ref = resolved_issue
        if st == "已失效":
            print(json.dumps({"status": "已失效", "action": args.action}, ensure_ascii=False))
            return 0
        if st == "已存在":
            rec = info["record"]
            out_exist: dict[str, Any] = {
                "status": "已存在",
                "url": info["url"],
                "key": info["key"],
                "fq_key": f"{issue_ref}:{info['key']}",
                "dedup": True,
                "title": rec.get("title", ""),
                "workdir": rec.get("workdir", ""),
                "done_when": rec.get("done_when", []),
            }
            if rec.get("branch"):
                out_exist["branch"] = rec["branch"]
            if rec.get("problems"):
                out_exist["problems"] = rec["problems"]
            print(json.dumps(out_exist, ensure_ascii=False))
            return 0
        assert info is not None
        unit_id = info["unit"]
        attempt = info["attempt"]
        session = info["session"]
        refs = info.get("refs", [])
        workdir = info.get("workdir", "")
        key = info.get("local_brief_key") or (
            info["brief_key"].split(":", 1)[1] if info["brief_key"].startswith(issue_ref + ":") else info["brief_key"]
        )
        title_override = info.get("title")
        branch_override = info.get("branch")
        if info.get("problems"):
            problems_override = list(info["problems"])
    else:
        if not issue_ref:
            raise ValidationError("loop brief 需要 --action 或 --issue")
        unit_id = args.stage or ""
        attempt = args.attempt if args.attempt is not None else 1
        session = args.session or unit_to_session_role(unit_id)
        refs = [r for r in (args.refs or "").split(",") if r]
        workdir = args.workdir or ""
        key = args.key or f"brief:{unit_id}#{attempt}"
        title_override = args.title

    issue = forge.get_issue(issue_ref)
    folded = fold_issue(issue, owner)
    repos = (folded.intake or {}).get("repos")
    if not workdir:
        workdir = default_workdir(issue, unit_id, attempt, repos=repos)
    batch_problems = _batch_problems_for_unit(folded, unit_id, problems_override) if is_fix_batch_unit(unit_id) else None

    # R5-R5 & R5-R8: Branch lineage & open PR carry-over
    lineage_round, should_carry_over, prev_att_num = compute_branch_lineage(folded, unit_id, attempt)
    branch = branch_override or default_work_branch(issue, unit_id, lineage_round)
    carried_over_pr: dict[str, Any] | None = None
    if is_merge_unit(unit_id) and should_carry_over and prev_att_num is not None:
        prev_pr = forge.get_pr(issue_ref, f"{unit_id}#{prev_att_num}")
        if isinstance(prev_pr, dict) and prev_pr.get("state") == "open":
            carried_over_pr = prev_pr

    title, brief_body, done_when = render_brief_body(
        folded,
        session,
        unit_id,
        attempt,
        refs,
        workdir=workdir,
        problems=batch_problems,
        branch=branch,
        carried_over_pr=carried_over_pr,
    )
    if title_override:
        title = title_override

    fields: dict[str, Any] = {
        "key": key,
        "stage": unit_id,
        "attempt": attempt,
        "refs": refs,
        "title": title,
        "session": session,
        "workdir": workdir,
        "done_when": done_when,
    }
    if branch:
        fields["branch"] = branch
    if batch_problems is not None:
        fields["problems"] = batch_problems
    res = record_entry(forge, config, issue_ref, "brief", fields, brief_body, cwd=cwd, write_log=write_log)
    if not res["dedup"]:
        forge.register_session(f"{issue_ref}:{res['key']}")
        if carried_over_pr is not None and prev_att_num is not None:
            forge.carry_over_pr(issue_ref, f"{unit_id}#{prev_att_num}", f"{unit_id}#{attempt}")
    out_new: dict[str, Any] = {
        "status": res["status"],
        "url": res["url"],
        "key": res["key"],
        "fq_key": f"{issue_ref}:{res['key']}",
        "dedup": res["dedup"],
        "title": title,
        "workdir": workdir,
        "done_when": done_when,
        "brief": brief_body,
    }
    if branch:
        out_new["branch"] = branch
    if carried_over_pr is not None:
        out_new["carried_over_pr"] = carried_over_pr.get("pr")
    if batch_problems is not None:
        out_new["problems"] = batch_problems
    print(json.dumps(out_new, ensure_ascii=False))
    return 0


def _is_late_before_delivery(
    forge: FakeForge,
    config: dict[str, Any],
    owner_folded: Any,
    unit_id: str,
    attempt: int | None,
    att_obj: Any,
) -> bool:
    """P-1: Single-source pre-write late-delivery check aligned with `evaluate_issue` & `running_session_stop_reason`.
    Covers all stop triggers including transient A2 external close and A1 unvoided corrupted records,
    without misclassifying plain `run=off` pause (which does not emit 结束会话 for undelivered sessions)."""
    if has_stop_trigger_before_delivery(owner_folded, unit_id, att_obj):
        return True
    if attempt is None:
        return False
    host_sessions = forge.data.get("sessions") if "sessions" in forge.data else None
    actions, _ = evaluate_issue(owner_folded, config, host_sessions=host_sessions)
    target_stop_key = f"stop:{owner_folded.ref}:{unit_id}#{attempt}"
    return any(
        act.get("type") == "结束会话" and act.get("key") == target_stop_key
        for act in actions
    )


def cmd_receipt(
    args: argparse.Namespace,
    forge: FakeForge,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    """R5-S1, R5-H1, R5-H4, R5-R3, R5-R4: Single atomic `loop receipt` submission for 阶段/修复/复盘 sessions.
    Validates ALL bundled design/reviews/problems + receipt BEFORE mutating issue body or writing any comment."""
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
    if ctx.role not in {"阶段", "修复", "复盘"}:
        raise ValidationError(f"loop receipt 只能由阶段/修复/复盘会话执行，当前目录角色为 {ctx.role!r}（I5/R5-S1）")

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
            cwd=cwd, verified_brief_rec=brief_rec, dry_run=True, write_log=write_log,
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
                cwd=cwd, verified_brief_rec=brief_rec, dry_run=True, write_log=write_log,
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
                cwd=cwd, verified_brief_rec=brief_rec, dry_run=True, write_log=write_log,
            )
            problem_items.append((p_fields, p_body))

    # Check R5-H4 & P-1 late_delivery BEFORE committing bundled items
    att_obj = (owner_folded.unit_attempts.get(unit_id) or {}).get(attempt)
    is_late = _is_late_before_delivery(forge, config, owner_folded, unit_id, attempt, att_obj)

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

    # Validate receipt schema + role
    receipt_check_rec = dict(meta)
    receipt_check_rec["v"] = 1
    receipt_check_rec["kind"] = "receipt"
    receipt_check_rec["by"] = ctx.role
    receipt_check_rec.setdefault("at", now_iso())
    validate_record(receipt_check_rec, body)

    # Contextual validation against overlaid reviews (R5-R3) & overlaid effective problem ledger (R5-R4)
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

    # 5. Atomic commit: acquire write-log lock & verify integrity BEFORE any platform mutation
    wl_store = _resolve_write_log(write_log, forge=forge)
    with wl_store.write_session():
        issue = forge.get_issue(issue_ref)
        if not is_late:
            if design_fields is not None and design_content is not None:
                forge.update_issue(issue_ref, body=design_content)
                d_rec = {"v": 1, "kind": "design", "by": ctx.role, "at": now_iso(), **design_fields}
                c_d = forge.add_comment(issue_ref, owner, render_record_comment(issue["title"], d_rec, design_body_msg))
                _append_write_log(issue_ref, c_d, d_rec, write_log=wl_store)
            for rf, r_summary in review_items:
                c_r = forge.add_comment(issue_ref, owner, render_record_comment(issue["title"], rf, r_summary))
                _append_write_log(issue_ref, c_r, rf, write_log=wl_store)
            for pf, p_body in problem_items:
                c_p = forge.add_comment(issue_ref, owner, render_record_comment(issue["title"], pf, p_body))
                _append_write_log(issue_ref, c_p, pf, write_log=wl_store)

        comment = forge.add_comment(issue_ref, owner, render_record_comment(issue["title"], receipt_check_rec, body))
        _append_write_log(issue_ref, comment, receipt_check_rec, write_log=wl_store)
    _sync_labels_and_ledger(forge, issue_ref, owner)
    print(f"{comment['url']}\t新记")
    return 0


def cmd_ruling(
    args: argparse.Namespace,
    forge: FakeForge,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    """R5-S1 & R5-H1: Single `loop ruling` submission for 裁决 sessions."""
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
    if ctx.role != "裁决":
        raise ValidationError(f"loop ruling 只能由裁决会话执行，当前目录角色为 {ctx.role!r}（I5/R5-S1）")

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

    raw = Path(args.file).read_text(encoding="utf-8")
    meta, body = parse_markdown_frontmatter(raw)
    if "by" in meta:
        raise ValidationError("公共字段 by 由脚本按工作目录推断，不允许手动填写（I5）")

    unit_id = brief_rec.get("stage") or ""
    attempt = brief_rec.get("attempt")
    extra_refs = [r for r in (getattr(args, "refs", None) or "").split(",") if r]
    base_refs = [brief_rec["key"]]
    for er in extra_refs:
        if er not in base_refs:
            base_refs.append(er)

    meta.pop("late", None)
    meta["stage"] = unit_id
    meta["attempt"] = attempt
    meta["refs"] = base_refs

    # P-1: Pre-write late-delivery check shares the same single predicate as cmd_receipt / fold_issue / evaluate_issue
    pre_folded = fold_issue(forge.get_issue(issue_ref), config["owner"])
    pre_att = (pre_folded.unit_attempts.get(unit_id) or {}).get(attempt)
    if _is_late_before_delivery(forge, config, pre_folded, unit_id, attempt, pre_att):
        meta["late"] = True

    res = record_entry(
        forge,
        config,
        issue_ref,
        "ruling",
        meta,
        body,
        cwd=cwd,
        verified_brief_rec=brief_rec,
        write_log=write_log,
    )
    print(f"{res['url']}\t{res['status']}")
    return 0


def cmd_forbidden_session_cmd(cmd_name: str) -> int:
    """R5-S1: `loop problem` and `loop ask` are removed/forbidden."""
    if cmd_name == "problem":
        raise ValidationError("工作会话禁止直接调用 loop problem；阶段 4 请在 loop receipt 的 problems 列表中一次提交，搭档请用 loop record problem（R5-S1/I5）")
    raise ValidationError("工作会话与裁决会话禁止直接调用 loop ask；待您裁决统一由调度按裁决记录代记（R5-S1/I5）")


def cmd_reask(
    args: argparse.Namespace,
    forge: FakeForge,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    """5.1 I5/I6 & 5.2 Table C: loop reask --ask <全限定 ask key> (仅搭档)."""
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
    if ctx.role != "搭档":
        raise ValidationError(f"loop reask 只能由搭档执行，当前目录角色为 {ctx.role!r}（I5）")

    issue_ref, old_ask = _resolve_fq_record(forge, config, args.ask)
    if old_ask["kind"] != "ask":
        raise ValidationError(f"{args.ask!r} 不是 ask 记录")
    m = ENTRY_ASK_RE.match(old_ask["key"])
    if not m:
        raise ValidationError(f"loop reask 仅适用于入口卡点 ask（ask:入口:<阶段>:p<版本>:r<轮次>），收到 {old_ask['key']!r}")

    owner_folded = fold_issue(forge.get_issue(issue_ref), config["owner"])
    conf = owner_folded.confirms_by_ask.get(old_ask["key"])
    if conf is None or conf.get("decision") != "拒绝":
        raise ValidationError(f"入口卡点 {old_ask['key']} 尚未被拒绝，无需 reask")

    stage_id, p_ver, old_round = m.group(1), int(m.group(2)), int(m.group(3))
    new_key = f"ask:入口:{stage_id}:p{p_ver}:r{old_round + 1}"
    meta: dict[str, Any] = {
        "key": new_key,
        "topic": old_ask["topic"],
        "recommendation": old_ask.get("recommendation", "同意"),
        "stage": stage_id,
        "refs": [old_ask["key"]],
    }
    if old_ask.get("attempt") is not None:
        meta["attempt"] = old_ask["attempt"]
    res = record_entry(
        forge,
        config,
        issue_ref,
        "ask",
        meta,
        f"第 {old_round + 1} 轮入口确认：{old_ask['topic']}",
        cwd=cwd,
        allow_reask_cmd=True,
        write_log=write_log,
    )
    print(
        json.dumps(
            {"url": res["url"], "key": res["key"], "fq_key": f"{issue_ref}:{res['key']}", "status": res["status"]},
            ensure_ascii=False,
        )
    )
    return 0


def cmd_ask_downgrade(
    args: argparse.Namespace,
    forge: FakeForge,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    """R5-P3: loop ask-downgrade --issue <仓#号> --to <直行|定型|实证> (仅搭档)."""
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
    if ctx.role != "搭档":
        raise ValidationError(f"loop ask-downgrade 只能由搭档执行，当前目录角色为 {ctx.role!r}（I5）")

    to_tier = args.to
    if to_tier not in VALID_TIERS:
        raise ValidationError(f"非法的目标档位 {to_tier!r}，允许值：{sorted(VALID_TIERS)}")

    issue = forge.get_issue(args.issue)
    folded = fold_issue(issue, config["owner"])
    existing_seq = sum(
        1 for k in folded.asks.keys() if k.startswith(f"ask:降档:{to_tier}:")
    )
    new_key = f"ask:降档:{to_tier}:{existing_seq + 1}"
    cur_tier = folded.effective_plan_tier
    meta: dict[str, Any] = {
        "key": new_key,
        "topic": f"降档至{to_tier}",
        "options": ["同意降档", "维持原档位"],
        "recommendation": "维持原档位",
        "stage": "",
        "refs": [folded.plan["key"]] if folded.plan else [],
    }
    res = record_entry(
        forge,
        config,
        args.issue,
        "ask",
        meta,
        f"请确认是否将路线档位从「{cur_tier}」降档至「{to_tier}」",
        cwd=cwd,
        allow_downgrade_ask_cmd=True,
        write_log=write_log,
    )
    print(
        json.dumps(
            {"url": res["url"], "key": res["key"], "fq_key": f"{args.issue}:{res['key']}", "status": res["status"]},
            ensure_ascii=False,
        )
    )
    return 0


def cmd_void(
    args: argparse.Namespace,
    forge: FakeForge,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    """5.1 I5: loop void --issue <ref> --comment <ID> --reason <reason> (仅搭档)."""
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
    if ctx.role != "搭档":
        raise ValidationError(f"loop void 只能由搭档执行，当前目录角色为 {ctx.role!r}（I5）")

    issue = forge.get_issue(args.issue)
    cid = int(args.comment)
    if not any(c.get("id") == cid for c in issue.get("comments", [])):
        raise KeyError(f"在 {args.issue} 中未找到评论 #{cid}")
    meta = {
        "key": f"void:{cid}",
        "comment": cid,
        "reason": args.reason,
        "stage": "",
        "refs": [],
    }
    res = record_entry(
        forge,
        config,
        args.issue,
        "void",
        meta,
        f"经用户确认作废评论 #{cid}：{args.reason}",
        cwd=cwd,
        write_log=write_log,
    )
    print(f"{res['url']}\t{res['status']}")
    return 0


def cmd_design(
    args: argparse.Namespace,
    forge: FakeForge,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    """R5-S1 & R5-R11: `loop design` is ONLY for 搭档; validates atomically BEFORE mutating issue body."""
    owner = config["owner"]
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
    if ctx.role != "搭档":
        raise ValidationError(
            f"loop design 只能由搭档执行（阶段 1/2 会话请随 loop receipt 携带 design 或 --design-file 提交），当前目录角色={ctx.role!r}（R5-S1/I5）"
        )

    content = Path(args.file).read_text(encoding="utf-8")
    issue = forge.get_issue(args.issue)
    folded = fold_issue(issue, owner)
    next_ver = (folded.design["version"] + 1) if folded.design else 1
    full_hash, d_hash, t_hash = compute_design_hashes(content)
    missing = check_design_sections(content)

    fields: dict[str, Any] = {
        "key": f"design:v{next_ver}",
        "stage": args.stage or "",
        "version": next_ver,
        "hash": full_hash,
        "design_hash": d_hash,
        "te_hash": t_hash,
        "origin": args.origin or args.file,
        "missing": missing,
    }
    body_msg = f"更新设计文档 v{next_ver}（hash={full_hash}，missing={missing}）"

    # Atomicity: dry-run validate + acquire write-log lock BEFORE mutating issue["body"]!
    wl_store = _resolve_write_log(write_log, forge=forge)
    record_entry(forge, config, args.issue, "design", fields, body_msg, cwd=cwd, dry_run=True, write_log=wl_store)

    with wl_store.write_session():
        forge.update_issue(args.issue, body=content)
        res = record_entry(
            forge,
            config,
            args.issue,
            "design",
            fields,
            body_msg,
            cwd=cwd,
            skip_sync=True,
            write_log=wl_store,
        )
    _sync_labels_and_ledger(forge, args.issue, owner)
    print(
        json.dumps(
            {
                "url": res["url"],
                "key": res["key"],
                "hash": full_hash,
                "design_hash": d_hash,
                "te_hash": t_hash,
                "missing": missing,
            },
            ensure_ascii=False,
        )
    )
    return 0


def _record_reconcile_mismatch_bell(
    forge: FakeForge,
    config: dict[str, Any],
    issue_ref: str,
    scope: str,
    mismatches: list[dict[str, Any]],
    cwd: str,
    *,
    write_log: WriteLogStore | None = None,
) -> dict[str, Any]:
    cids_tag = ",".join(str(m["comment_id"]) for m in mismatches)
    action_tag = f"reconcile-mismatch:{issue_ref}:{scope}:{cids_tag}"
    detail = "；".join(f"评论 #{m['comment_id']}：{m['reason']}" for m in mismatches)
    fields = {
        "key": f"bell:{action_tag}",
        "stage": "",
        "refs": [],
        "to": "搭档",
        "for": action_tag,
    }
    return record_entry(
        forge,
        config,
        issue_ref,
        "bell",
        fields,
        f"对账不符（{scope}）：{detail}，已中止执行并敲搭档处理",
        cwd=cwd,
        write_log=write_log,
    )


def _check_stale_merge_confirm_invalidated(
    forge: FakeForge,
    owner: str,
    issue_ref: str,
    action_key: str,
) -> dict[str, Any] | None:
    """R5-R6: If a merge action failed recheck because PR id or head changed after a prior approved merge
    confirmation, return the '确认作废' payload instead of generic '已失效'."""
    prefix = f"merge:{issue_ref}:"
    if not action_key.startswith(prefix):
        return None
    ua_key = action_key[len(prefix) :]
    if "#" not in ua_key:
        return None
    unit_id, att_s = ua_key.rsplit("#", 1)
    if not unit_id or not att_s.isdigit():
        return None
    attempt = int(att_s)

    issue = hydrate_issue_prs(forge, forge.get_issue(issue_ref), owner)
    if not issue_visible_to_owner(issue, owner):
        return None
    pr_info = (issue.get("prs") or {}).get(ua_key)
    if isinstance(pr_info, dict) and pr_info.get("state") == "merged" and bool(pr_info.get("merged")):
        if not pr_info.get("merged_by") or pr_info.get("merged_by") == ua_key:
            return None

    folded = fold_issue(issue, owner)
    if f"merge:{ua_key}:失败" in folded.by_key:
        return None
    att = (folded.unit_attempts.get(unit_id) or {}).get(attempt)
    if att is None or att.merge_failure is not None:
        return None
    if design_reconfirm_needed(folded) or is_attempt_invalidated_by_design(folded, unit_id, att):
        return None

    if not isinstance(pr_info, dict) and getattr(forge, "self_hydrated_prs", False):
        pr_info = forge.get_pr(issue_ref, ua_key)
    if not (isinstance(pr_info, dict) and not pr_info.get("error") and pr_info.get("pr") and pr_info.get("head")):
        return None
    cur_pr = str(pr_info["pr"])
    cur_head = str(pr_info["head"])

    basis = _completion_basis_info(folded, unit_id, att)
    basis_idx = folded.record_index.get(basis[1], -1) if basis else -1
    eff_plan = folded.plan_effective_at(basis_idx) if basis_idx >= 0 else folded.plan
    if _valid_merge_confirm_for_attempt(folded, unit_id, att, eff_plan) is not None:
        return None

    prior_approved: list[dict[str, Any]] = []
    for ac in att.merge_auto_confirms.values():
        if ac.get("decision") == "同意" and ac.get("pr") and ac.get("head"):
            prior_approved.append(ac)
    for ask_rec in att.merge_asks.values():
        conf = folded.confirms_by_ask.get(ask_rec["key"])
        if conf is not None and conf.get("decision") == "同意" and conf.get("pr") and conf.get("head"):
            prior_approved.append(conf)

    if any((str(c["pr"]), str(c["head"])) != (cur_pr, cur_head) for c in prior_approved):
        return {
            "status": "确认作废",
            "merged": False,
            "unit": unit_id,
            "attempt": attempt,
            "pr": cur_pr,
            "reason": "PR 标识或 head 已变更，确认作废，需重新确认",
        }
    return None


def _try_nonfatal_sync(forge: Any, issue_ref: str, owner: str) -> str | None:
    """Best-effort derived view refresh after a committed merge/write (never masks committed success)."""
    try:
        _sync_labels_and_ledger(forge, issue_ref, owner)
        return None
    except ForgeError as exc:
        msg = f"派生视图刷新失败（不影响已提交结果），请运行 `loop sync --issue {issue_ref}` 修复：{exc}"
        print(f"WARNING: {msg}", file=sys.stderr)
        return msg


def _resolve_pending_store(
    write_log: WriteLogStore | None = None,
    *,
    forge: Any | None = None,
) -> MergePendingStore:
    fallback_dir: Path | None = None
    if isinstance(write_log, JsonlWriteLogStore) and write_log.fallback_dir is not None:
        fallback_dir = write_log.fallback_dir
    elif forge is not None:
        getter = getattr(forge, "local_fallback_dir", None)
        if callable(getter):
            cand = getter()
            if cand is not None:
                fallback_dir = Path(cand)
    return MergePendingStore(fallback_dir=fallback_dir)


def _base_branch_matches(forge: Any, actual_base: str, expected_base: str) -> bool:
    if not expected_base.startswith("loop/"):
        return False
    if actual_base:
        return actual_base == expected_base and actual_base.startswith("loop/")
    return getattr(forge, "self_hydrated_prs", False) is True


def cmd_merge(
    args: argparse.Namespace,
    forge: FakeForge,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    """5.1, 5.2 B10, 5.10 & B2: Atomic loop merge with locked 4-tuple pending settlement (只有调度能跑)."""
    owner = config["owner"]
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
    if ctx.role != "调度":
        raise ValidationError(f"loop merge 只能由调度执行，当前目录角色为 {ctx.role!r}（I5）")

    wl_store = _resolve_write_log(write_log, forge=forge)
    pending_store = _resolve_pending_store(write_log, forge=forge)

    # Parse issue_ref & ua_key up front so Step 0 can settle any pending merge BEFORE open prechecks (B2)
    parsed_issue = _extract_issue_from_action_key(args.action)
    if args.issue and parsed_issue and args.issue != parsed_issue:
        raise ValidationError(f"--issue {args.issue!r} 与 --action {args.action!r} 中的需求 {parsed_issue!r} 不一致（I6）")
    hinted_issue_ref = parsed_issue or args.issue
    hinted_ua_key: str | None = None
    if hinted_issue_ref and args.action.startswith(f"merge:{hinted_issue_ref}:"):
        hinted_ua_key = args.action.split(":", 2)[2]

    def _write_merge_failure_for(
        target_issue_ref: str,
        target_unit_id: str,
        target_attempt: int,
        target_ua_key: str,
        target_pr_id: str,
        reason: str,
        detail: str,
        *,
        clear_pending: bool = False,
    ) -> int:
        fields = {
            "key": f"merge:{target_ua_key}:失败",
            "stage": target_unit_id,
            "attempt": target_attempt,
            "unit": target_unit_id,
            "pr": target_pr_id,
            "reason": reason,
            "refs": [f"brief:{target_ua_key}"],
        }
        res = record_entry(
            forge,
            config,
            target_issue_ref,
            "merge",
            fields,
            detail,
            cwd=cwd,
            allow_merge_cmd=True,
            write_log=wl_store,
        )
        if clear_pending:
            pending_store.clear(target_issue_ref, target_ua_key)
        print(
            json.dumps(
                {
                    "status": res["status"],
                    "merged": False,
                    "unit": target_unit_id,
                    "attempt": target_attempt,
                    "pr": target_pr_id,
                    "reason": reason,
                    "key": res["key"],
                    "url": res["url"],
                },
                ensure_ascii=False,
            )
        )
        return 0

    def _settle_locked_merge_outcome(
        target_issue_ref: str,
        target_unit_id: str,
        target_attempt: int,
        target_ua_key: str,
        *,
        repo: str,
        pr_id: str,
        expected_head: str,
        expected_base: str,
        trigger_status: str,
        trigger_detail: str,
        from_pending: bool,
    ) -> int:
        """B2 locked read-back loop: NEVER blindly write merge:失败 for queued/unknown/not_open outcomes."""
        reread: dict[str, Any] | None = None
        reread_err: str | None = None
        try:
            forge.refresh()
            reread = forge.get_pr(target_issue_ref, target_ua_key, repo=repo, pr_id=pr_id)
        except ForgeError as exc:
            reread_err = str(exc)

        if isinstance(reread, dict) and not reread.get("error"):
            r_state = str(reread.get("state") or "")
            r_merged = bool(reread.get("merged"))
            r_head = str(reread.get("head") or "")
            r_base = str(reread.get("base_branch") or "")
            if r_state == "merged" and r_merged:
                if r_head == expected_head and _base_branch_matches(forge, r_base, expected_base):
                    pending_store.clear(target_issue_ref, target_ua_key)
                    sync_warn = _try_nonfatal_sync(forge, target_issue_ref, owner)
                    out_ok: dict[str, Any] = {
                        "status": "新记",
                        "merged": True,
                        "unit": target_unit_id,
                        "attempt": target_attempt,
                        "pr": pr_id,
                        "head": expected_head,
                        "base_branch": expected_base,
                    }
                    if from_pending:
                        out_ok["settled_from_pending"] = True
                    if sync_warn:
                        out_ok["sync_warning"] = sync_warn
                    print(json.dumps(out_ok, ensure_ascii=False))
                    return 0
                drift_detail = (
                    f"{pr_id} 已合并但锁定四元组不符（head={r_head!r} vs {expected_head!r}, "
                    f"base={r_base!r} vs {expected_base!r}），阻断推进待人工核查"
                )
                pending_store.save(
                    target_issue_ref,
                    target_ua_key,
                    unit=target_unit_id,
                    attempt=target_attempt,
                    repo=repo,
                    pr_id=pr_id,
                    expected_head=expected_head,
                    expected_base_branch=expected_base,
                    status="merged_drift",
                    detail=drift_detail,
                )
                print(
                    json.dumps(
                        {
                            "status": "待确认",
                            "merged": False,
                            "pending": True,
                            "unit": target_unit_id,
                            "attempt": target_attempt,
                            "pr": pr_id,
                            "merge_status": "merged_drift",
                            "detail": drift_detail,
                        },
                        ensure_ascii=False,
                    )
                )
                return 3

            if r_state == "closed" and not r_merged:
                if from_pending:
                    issue_now = hydrate_issue_prs(forge, forge.get_issue(target_issue_ref), owner)
                    mismatches_now = reconcile_issue_write_log(
                        issue_now, owner, write_log=wl_store, record_duplicates=False
                    )
                    if mismatches_now:
                        bell_res = _record_reconcile_mismatch_bell(
                            forge,
                            config,
                            target_issue_ref,
                            f"merge:{target_ua_key}",
                            mismatches_now,
                            cwd,
                            write_log=wl_store,
                        )
                        print(
                            json.dumps(
                                {
                                    "status": "对账不符",
                                    "merged": False,
                                    "unit": target_unit_id,
                                    "attempt": target_attempt,
                                    "bell_key": bell_res["key"],
                                    "mismatches": mismatches_now,
                                },
                                ensure_ascii=False,
                            )
                        )
                        return 0
                return _write_merge_failure_for(
                    target_issue_ref,
                    target_unit_id,
                    target_attempt,
                    target_ua_key,
                    pr_id,
                    "PR 状态被改",
                    f"{pr_id} 回读确认已关闭且未合入",
                    clear_pending=True,
                )

            pending_detail = (
                f"{pr_id} 合并结果待确认（trigger={trigger_status}, state={r_state}, "
                f"queued={reread.get('queued', False)}, auto_merge={reread.get('auto_merge', False)}）"
            )
        else:
            pending_detail = (
                reread_err
                or (str(reread.get("error")) if isinstance(reread, dict) and reread.get("error") else "")
                or trigger_detail
                or f"{pr_id} 回读未获取到确定终态（trigger={trigger_status}）"
            )

        pending_store.save(
            target_issue_ref,
            target_ua_key,
            unit=target_unit_id,
            attempt=target_attempt,
            repo=repo,
            pr_id=pr_id,
            expected_head=expected_head,
            expected_base_branch=expected_base,
            status=trigger_status,
            detail=pending_detail,
        )
        print(
            json.dumps(
                {
                    "status": "待确认",
                    "merged": False,
                    "pending": True,
                    "unit": target_unit_id,
                    "attempt": target_attempt,
                    "pr": pr_id,
                    "merge_status": trigger_status,
                    "detail": pending_detail,
                },
                ensure_ascii=False,
            )
        )
        return 3

    # Step 0 (B2): Settle persisted pending 4-tuple read-only BEFORE regular open prechecks or new merge_pr
    if hinted_issue_ref and hinted_ua_key and "#" in hinted_ua_key:
        pending_rec = pending_store.load(hinted_issue_ref, hinted_ua_key)
        if pending_rec is not None:
            raw_u, raw_a = hinted_ua_key.rsplit("#", 1)
            p_unit = str(pending_rec.get("unit") or raw_u)
            p_att = int(pending_rec.get("attempt") or (int(raw_a) if raw_a.isdigit() else 1))
            return _settle_locked_merge_outcome(
                hinted_issue_ref,
                p_unit,
                p_att,
                hinted_ua_key,
                repo=str(pending_rec["repo"]),
                pr_id=str(pending_rec["pr_id"]),
                expected_head=str(pending_rec["expected_head"]),
                expected_base=str(pending_rec["expected_base_branch"]),
                trigger_status=str(pending_rec.get("status") or "pending"),
                trigger_detail=str(pending_rec.get("detail") or ""),
                from_pending=True,
            )

    st, issue_ref, act = _recheck_action(forge, config, args.action, args.issue)
    if st == "已失效":
        stale_confirm = _check_stale_merge_confirm_invalidated(forge, owner, issue_ref, args.action)
        if stale_confirm is not None:
            print(json.dumps(stale_confirm, ensure_ascii=False))
            return 0
        print(json.dumps({"status": "已失效", "merged": False, "action": args.action}, ensure_ascii=False))
        return 0
    if st == "已存在":
        print(json.dumps({"status": "已存在", "action": args.action, **(act or {})}, ensure_ascii=False))
        return 0
    assert act is not None and act["type"] == "合进基线"

    unit_id = act["unit"]
    attempt = int(act["attempt"])
    ua_key = f"{unit_id}#{attempt}"
    issue = hydrate_issue_prs(forge, forge.get_issue(issue_ref), owner)
    folded = fold_issue(issue, owner)
    att = (folded.unit_attempts.get(unit_id) or {}).get(attempt)
    if att is None:
        raise ValidationError(f"未找到单元 {ua_key} 的 attempt 记录")

    # Step 1 (B2): Compute target repo & assert expected_base starts with `loop/` (NEVER main/master)
    target_repo = resolve_target_repo(folded, unit_id, att)
    expected_base = resolve_expected_base_branch(issue)
    if not expected_base.startswith("loop/"):
        raise ValidationError(f"期望合并基线分支必须以 loop/ 开头，收到 {expected_base!r}（严禁合并到默认分支）")

    # 5.10 ① 本机写入日志与本需求记录对账（ID + 内容摘要）
    mismatches = reconcile_issue_write_log(issue, owner, write_log=wl_store)
    if mismatches:
        bell_res = _record_reconcile_mismatch_bell(
            forge,
            config,
            issue_ref,
            f"merge:{ua_key}",
            mismatches,
            cwd,
            write_log=wl_store,
        )
        print(
            json.dumps(
                {
                    "status": "对账不符",
                    "merged": False,
                    "unit": unit_id,
                    "attempt": attempt,
                    "bell_key": bell_res["key"],
                    "mismatches": mismatches,
                },
                ensure_ascii=False,
            )
        )
        return 0

    if getattr(forge, "self_hydrated_prs", False):
        pr_info = forge.get_pr(issue_ref, ua_key)
    else:
        pr_info = (issue.get("prs") or {}).get(ua_key)
        if pr_info is None:
            work_branch = (att.brief or {}).get("branch") or default_work_branch(issue, unit_id, 1)
            pr_info = forge.get_pr(issue_ref, ua_key, repo=target_repo, branch=work_branch, base_branch=expected_base)

    fail_reason: str | None = None
    fail_detail = ""
    pr_id = str(pr_info.get("pr") if isinstance(pr_info, dict) and pr_info.get("pr") else f"PR #{ua_key}")
    confirmed_head = ""

    if isinstance(pr_info, dict) and pr_info.get("error"):
        fail_reason = "其他"
        fail_detail = str(pr_info["error"])
    elif not (isinstance(pr_info, dict) and pr_info.get("pr") and pr_info.get("head")):
        # 5.2 B9/B10 & 5.10 ③ (rev 1134) 平台上找不到目标 PR -> 合并失败
        fail_reason = "找不到 PR"
        fail_detail = f"平台上找不到 {ua_key} 对应的目标 PR"
    else:
        # 5.10 ② 合并进基线确认已存在且 pr 与完整 head SHA 均等于 PR 现在的值（R5-R6）
        basis = _completion_basis_info(folded, unit_id, att)
        basis_idx = folded.record_index.get(basis[1], -1) if basis else -1
        eff_plan = folded.plan_effective_at(basis_idx) if basis_idx >= 0 else folded.plan
        valid_conf = _valid_merge_confirm_for_attempt(folded, unit_id, att, eff_plan)
        if (
            valid_conf is None
            or str(valid_conf.get("pr")) != str(pr_info.get("pr"))
            or str(valid_conf.get("head")) != str(pr_info.get("head"))
        ):
            print(
                json.dumps(
                    {
                        "status": "确认作废",
                        "merged": False,
                        "unit": unit_id,
                        "attempt": attempt,
                        "pr": pr_id,
                        "reason": "PR 标识或 head 已变更，确认作废，需回到 B9 重新确认",
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        confirmed_head = str(valid_conf["head"])

        # Step 2 (B2) & 5.10 ③: repo, loop/* base_branch, open state, draft/altered/auto_merge/queued, CI, conflict
        pr_repo = str(pr_info.get("repo") or extract_pr_repo(pr_id) or target_repo)
        pr_base = str(pr_info.get("base_branch") or "")
        if pr_repo != target_repo:
            fail_reason = "PR 状态被改"
            fail_detail = f"{pr_id} 所属仓库为 {pr_repo!r}，与期望目标仓库 {target_repo!r} 不符"
        elif not _base_branch_matches(forge, pr_base, expected_base):
            fail_reason = "PR 状态被改"
            fail_detail = f"{pr_id} 目标基线为 {pr_base!r}，与期望 {expected_base!r}（须为 loop/*）不符"
        elif (
            pr_info.get("state") != "open"
            or pr_info.get("draft") is True
            or pr_info.get("altered") is True
            or pr_info.get("auto_merge") is True
            or pr_info.get("queued") is True
        ):
            fail_reason = "PR 状态被改"
            fail_detail = str(
                pr_info.get("detail")
                or f"{pr_id} 状态异常（state={pr_info.get('state')}, draft={pr_info.get('draft', False)}, "
                f"auto_merge={pr_info.get('auto_merge', False)}, queued={pr_info.get('queued', False)}）"
            )
        else:
            ci_ok, ci_reason, ci_detail = forge.check_pr_required_ci(
                issue_ref, ua_key, repo=target_repo, pr_id=pr_id
            )
            if not ci_ok:
                fail_reason = ci_reason
                fail_detail = str(pr_info.get("detail") or ci_detail)
            elif pr_info.get("conflict") is True:
                fail_reason = "冲突"
                fail_detail = str(pr_info.get("detail") or f"{pr_id} 与基线分支存在冲突")

        # 5.10 ④ 评审无未结阻塞且未达上限（裁决/用户合法放行跳过）；不满足按合并失败处理 (R4-N5)
        if fail_reason is None and not has_release_override(folded, unit_id, att):
            if review_limit_exceeded(folded.plan, att):
                fail_reason = "评审仍有阻塞"
                fail_detail = f"单元 {ua_key} 评审已到上限仍未通过"
            elif _latest_review_has_blocking(att):
                fail_reason = "评审仍有阻塞"
                fail_detail = f"单元 {ua_key} 评审记录存在未结阻塞项或未通过"

    if fail_reason is not None:
        return _write_merge_failure_for(
            issue_ref, unit_id, attempt, ua_key, pr_id, fail_reason, fail_detail
        )

    # Step 3 (B2): Atomic merge_pr with locked repo, pr_id, full head SHA, loop/* base_branch, no auto/queue
    try:
        merge_res = forge.merge_pr(
            issue_ref,
            ua_key,
            repo=target_repo,
            pr_id=pr_id,
            expected_head=confirmed_head,
            expected_base_branch=expected_base,
            allow_auto_merge=False,
            allow_merge_queue=False,
        )
    except (ForgeNetworkError, ForgeRateLimitError) as exc:
        if getattr(exc, "sent", None) is False:
            print(
                json.dumps(
                    {
                        "status": "待重试",
                        "merged": False,
                        "unit": unit_id,
                        "attempt": attempt,
                        "pr": pr_id,
                        "detail": f"连接阶段失败（未发送合并请求）：{exc}",
                    },
                    ensure_ascii=False,
                )
            )
            return 3
        return _settle_locked_merge_outcome(
            issue_ref,
            unit_id,
            attempt,
            ua_key,
            repo=target_repo,
            pr_id=pr_id,
            expected_head=confirmed_head,
            expected_base=expected_base,
            trigger_status="unknown_outcome",
            trigger_detail=str(exc),
            from_pending=False,
        )
    except ForgeConflictError as exc:
        return _write_merge_failure_for(issue_ref, unit_id, attempt, ua_key, pr_id, "冲突", str(exc))
    except ForgeNotFoundError as exc:
        return _write_merge_failure_for(issue_ref, unit_id, attempt, ua_key, pr_id, "找不到 PR", str(exc))

    m_status = merge_res.status
    if m_status in {"head_mismatch", "pr_mismatch"}:
        print(
            json.dumps(
                {
                    "status": "确认作废",
                    "merged": False,
                    "unit": unit_id,
                    "attempt": attempt,
                    "pr": pr_id,
                    "reason": merge_res.detail or "PR 标识或 head 已变更，确认作废，需回到 B9 重新确认",
                },
                ensure_ascii=False,
            )
        )
        return 0
    if m_status in {"base_mismatch", "rejected_auto_merge_or_queue", "failed"}:
        return _write_merge_failure_for(
            issue_ref, unit_id, attempt, ua_key, pr_id, "PR 状态被改", merge_res.detail or f"{pr_id} 合并被拒绝（{m_status}）"
        )
    if m_status == "conflict":
        return _write_merge_failure_for(
            issue_ref, unit_id, attempt, ua_key, pr_id, "冲突", merge_res.detail or f"{pr_id} 与基线分支存在冲突"
        )
    if m_status == "not_found":
        return _write_merge_failure_for(
            issue_ref, unit_id, attempt, ua_key, pr_id, "找不到 PR", merge_res.detail or f"平台上找不到 {pr_id}"
        )
    if m_status in {"queued_or_deferred", "unknown_outcome", "not_open"}:
        return _settle_locked_merge_outcome(
            issue_ref,
            unit_id,
            attempt,
            ua_key,
            repo=target_repo,
            pr_id=pr_id,
            expected_head=confirmed_head,
            expected_base=expected_base,
            trigger_status=m_status,
            trigger_detail=merge_res.detail,
            from_pending=False,
        )

    # m_status == "merged": RE-READ platform to verify PR is actually merged (R4-N1 & B2)
    reread_after: dict[str, Any] | None = None
    try:
        forge.refresh()
        reread_after = forge.get_pr(issue_ref, ua_key, repo=target_repo, pr_id=pr_id)
        is_merged_now = forge.is_pr_merged(issue_ref, ua_key, repo=target_repo, pr_id=pr_id)
    except ForgeError as exc:
        return _settle_locked_merge_outcome(
            issue_ref,
            unit_id,
            attempt,
            ua_key,
            repo=target_repo,
            pr_id=pr_id,
            expected_head=confirmed_head,
            expected_base=expected_base,
            trigger_status="unknown_outcome",
            trigger_detail=f"合并后回读失败：{exc}",
            from_pending=False,
        )

    if is_merged_now and isinstance(reread_after, dict):
        r_head = str(reread_after.get("head") or "")
        r_base = str(reread_after.get("base_branch") or "")
        if r_head == confirmed_head and _base_branch_matches(forge, r_base, expected_base):
            pending_store.clear(issue_ref, ua_key)
            sync_warn = _try_nonfatal_sync(forge, issue_ref, owner)
            out_merged: dict[str, Any] = {
                "status": "新记",
                "merged": True,
                "unit": unit_id,
                "attempt": attempt,
                "pr": pr_id,
                "head": confirmed_head,
                "base_branch": expected_base,
            }
            if sync_warn:
                out_merged["sync_warning"] = sync_warn
            print(json.dumps(out_merged, ensure_ascii=False))
            return 0

    if (
        isinstance(reread_after, dict)
        and reread_after.get("state") == "open"
        and not reread_after.get("queued")
        and not reread_after.get("auto_merge")
    ):
        return _write_merge_failure_for(
            issue_ref, unit_id, attempt, ua_key, pr_id, "其他", f"{pr_id} 执行合并后重读平台未显示已合并"
        )

    return _settle_locked_merge_outcome(
        issue_ref,
        unit_id,
        attempt,
        ua_key,
        repo=target_repo,
        pr_id=pr_id,
        expected_head=confirmed_head,
        expected_base=expected_base,
        trigger_status="unknown_outcome",
        trigger_detail=f"{pr_id} 合并后回读处于非确定状态",
        from_pending=False,
    )


def cmd_close(
    args: argparse.Namespace,
    forge: FakeForge,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    """5.1: loop close 只记收尾一条记录；带 --action 时也可执行表 A4 的单个收尾步骤（关 issue / 打标签）。"""
    owner = config["owner"]
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
    if ctx.role not in {"搭档", "调度"}:
        raise ValidationError(f"loop close 只能由搭档或调度执行，当前目录角色为 {ctx.role!r}（I5）")

    issue_ref = args.issue
    if args.action:
        if ctx.role != "调度":
            raise ValidationError(f"带 --action 执行收尾动作只能由调度运行，当前目录角色为 {ctx.role!r}（I5）")
        st, resolved_issue, act = _recheck_action(forge, config, args.action, issue_ref)
        issue_ref = resolved_issue
        if st == "已失效":
            print(json.dumps({"status": "已失效", "action": args.action}, ensure_ascii=False))
            return 0
        if st == "已存在":
            print(json.dumps({"status": "已存在", "action": args.action}, ensure_ascii=False))
            return 0
        assert act is not None

        if act["type"] == "收尾步骤":
            step = act["step"]
            issue = forge.get_issue(issue_ref)
            if step == "close_issue":
                forge.update_issue(issue_ref, state="closed")
            else:
                labels = set(issue.get("labels", []))
                if act.get("label_remove"):
                    labels.discard(act["label_remove"])
                if act.get("label_add"):
                    labels.add(act["label_add"])
                forge.update_issue(issue_ref, labels=sorted(labels))
            _sync_labels_and_ledger(forge, issue_ref, owner)
            print(json.dumps({"status": "新记", "step": step, "issue": issue_ref}, ensure_ascii=False))
            return 0

        result_val = act["result"]
        reason_val = act["reason"]
        refs = act.get("refs", [])
    else:
        if not issue_ref or not args.result or not args.reason:
            raise ValidationError("loop close 需要 --action，或同时提供 --issue / --result / --reason")
        result_val = args.result
        reason_val = args.reason
        refs = []

    issue = hydrate_issue_prs(forge, forge.get_issue(issue_ref), owner)
    wl_store = _resolve_write_log(write_log, forge=forge)
    # 5.1/5.2 D1 (R4-I3): Read-only pre-check first so rc=1 rejections never mutate write-log.jsonl
    mismatches = reconcile_issue_write_log(issue, owner, write_log=wl_store, record_duplicates=False)
    if mismatches:
        if ctx.role == "调度":
            bell_res = _record_reconcile_mismatch_bell(
                forge,
                config,
                issue_ref,
                "close",
                mismatches,
                cwd,
                write_log=wl_store,
            )
            print(
                json.dumps(
                    {
                        "status": "对账不符",
                        "closed": False,
                        "bell_key": bell_res["key"],
                        "mismatches": mismatches,
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        raise ValidationError(f"本机写入日志对账不符，拒绝记收尾：{mismatches}")

    folded = fold_issue(issue, owner)
    # R5-R1: 无论搭档还是调度，写 close(result="完成") 必须满足 D1 全部条件，否则拒收
    if result_val == "完成":
        d1_errs = check_d1_completion_conditions(folded)
        if d1_errs:
            raise ValidationError(
                "不满足完成收尾（D1 / R5-R1）前置条件，拒收 result=完成（中途收尾只允许 暂停 或 放弃）："
                + "；".join(d1_errs)
            )

    # All pre-checks passed; hold write-log lock across duplicate_delivery mark + close record write
    with wl_store.write_session():
        reconcile_issue_write_log(issue, owner, write_log=wl_store, record_duplicates=True)

        cur = current_stage_obj(folded)
        at_stage = args.at_stage if args.at_stage is not None else (cur["id"] if cur else "")
        fields = {
            "stage": "",
            "refs": refs,
            "result": result_val,
            "reason": reason_val,
            "at_stage": at_stage,
        }
        res = record_entry(
            forge,
            config,
            issue_ref,
            "close",
            fields,
            f"收尾（{result_val}）：{reason_val}",
            cwd=cwd,
            skip_sync=True,
            write_log=wl_store,
        )
    _sync_labels_and_ledger(forge, issue_ref, owner)
    print(json.dumps({"status": res["status"], "url": res["url"], "key": res["key"]}, ensure_ascii=False))
    return 0


def cmd_sync(args: argparse.Namespace, forge: FakeForge, config: dict[str, Any]) -> int:
    owner = config["owner"]
    if args.issue:
        iss = forge.get_issue(args.issue)
        issues = [iss] if issue_visible_to_owner(iss, owner) else []
    else:
        issues = forge.list_loop_issues(config.get("repos", []), owner)
    synced = []
    for iss in issues:
        _sync_labels_and_ledger(forge, iss["ref"], owner)
        synced.append(iss["ref"])
    print(json.dumps({"synced": synced}, ensure_ascii=False))
    return 0


def cmd_status(args: argparse.Namespace, forge: FakeForge, config: dict[str, Any]) -> int:
    owner = config["owner"]
    if args.issue:
        iss = forge.get_issue(args.issue)
        issues = [iss] if issue_visible_to_owner(iss, owner) else []
    else:
        issues = forge.list_loop_issues(config.get("repos", []), owner)
    out = []
    for iss in issues:
        folded = fold_issue(hydrate_issue_prs(forge, iss, owner), owner)
        st = current_stage_obj(folded)
        out.append(
            {
                "issue": folded.ref,
                "title": iss["title"],
                "state": iss["state"],
                "lifecycle": issue_lifecycle(folded),
                "labels": iss["labels"],
                "run": folded.run["state"] if folded.run else None,
                "plan_version": folded.plan["version"] if folded.plan else None,
                "ineffective_plans": [pl["version"] for pl, _ in folded.ineffective_plans],
                "current_stage": st["id"] if st else None,
                "unanswered_asks": [a["key"] for a in folded.active_unanswered_asks],
                "problems": {
                    pid: {"triage": p.triage, "state": p.state}
                    for pid, p in sorted(folded.problems.items())
                },
                "closed": folded.close["result"] if folded.close else None,
            }
        )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_stop(
    args: argparse.Namespace,
    forge: FakeForge,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    """5.1, 5.2 I4 & 5.4 H6/H9 (R4 Task 1): loop stop --action <动作 key> (只有调度能跑)."""
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
    if ctx.role != "调度":
        raise ValidationError(f"loop stop 只能由调度执行，当前目录角色为 {ctx.role!r}（I5）")

    st, issue_ref, info = _recheck_action(forge, config, args.action, args.issue)
    if st == "已失效":
        print(json.dumps({"status": "已失效", "stopped": False, "action": args.action}, ensure_ascii=False))
        return 0
    if st == "已存在":
        assert info is not None
        print(
            json.dumps(
                {"status": "已存在", "stopped": True, "url": info["url"], "key": info["key"]},
                ensure_ascii=False,
            )
        )
        return 0

    assert info is not None
    if info.get("type") != "结束会话":
        raise ValidationError(f"--action {args.action!r} 不是结束会话动作（收到 type={info.get('type')!r}）")

    unit_id = info["unit"]
    attempt = int(info["attempt"])
    local_brief_key = info.get("local_brief_key") or f"brief:{unit_id}#{attempt}"
    fq_brief = info.get("fq_brief_key") or f"{issue_ref}:{local_brief_key}"
    reason = str(info.get("reason") or "调度结束会话")
    refs = list(info.get("refs") or [local_brief_key])
    if local_brief_key not in refs:
        refs = [local_brief_key] + refs

    # H9 结束会话 -> 重读并按 H6 查宿主会话状态确认已不在运行
    terminated = forge.terminate_session(fq_brief)
    forge.reload()
    host_snap = forge.query_sessions()
    if not terminated or not host_snap.trusted or forge.is_session_running_on_host(fq_brief):
        for_tag = f"stop-fail:{issue_ref}:{unit_id}#{attempt}"
        bell_fields = {
            "key": f"bell:{for_tag}",
            "stage": unit_id,
            "attempt": attempt,
            "refs": [local_brief_key],
            "to": "搭档",
            "for": for_tag,
        }
        fail_msg = (
            f"宿主不可用，无法确认结束会话 {fq_brief}（{host_snap.error or 'H6 不可用'}），请搭档排查处理后作废本门铃"
            if not host_snap.trusted
            else f"宿主结束会话 {fq_brief} 失败（查宿主状态仍在运行），请搭档排查处理后作废本门铃"
        )
        res = record_entry(
            forge,
            config,
            issue_ref,
            "bell",
            bell_fields,
            fail_msg,
            cwd=cwd,
            write_log=write_log,
        )
        print(
            json.dumps(
                {
                    "status": res["status"],
                    "stopped": False,
                    "stop_fail": True,
                    "bell_key": res["key"],
                    "url": res["url"],
                },
                ensure_ascii=False,
            )
        )
        return 0

    stopped_fields = {
        "key": f"stopped:{local_brief_key}",
        "stage": unit_id,
        "attempt": attempt,
        "brief": local_brief_key,
        "reason": reason,
        "refs": refs,
    }
    res = record_entry(
        forge,
        config,
        issue_ref,
        "stopped",
        stopped_fields,
        f"调度已结束会话 {fq_brief} 并查宿主状态确认已不在运行：{reason}",
        cwd=cwd,
        allow_stop_cmd=True,
        write_log=write_log,
    )
    print(
        json.dumps(
            {
                "status": res["status"],
                "stopped": True,
                "key": res["key"],
                "url": res["url"],
            },
            ensure_ascii=False,
        )
    )
    return 0


def _elapsed_seconds_since(iso_ts: str | None) -> float:
    if not iso_ts:
        return float("inf")
    try:
        dt = datetime.fromisoformat(iso_ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds()
    except ValueError:
        return float("inf")


def cmd_patrol(
    args: argparse.Namespace,
    forge: FakeForge,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    """5.4 H6 & 5.5 (R4 Task 1, R5-H3, R5-R7): loop patrol [--issue <仓#号>] [--ignore-grace] (只有巡检能跑)."""
    owner = config["owner"]
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
    if ctx.role != "巡检":
        raise ValidationError(f"loop patrol 只能由巡检执行，当前目录角色为 {ctx.role!r}（I5）")

    if args.issue:
        iss = forge.get_issue(args.issue)
        issues = [iss] if issue_visible_to_owner(iss, owner) else []
    else:
        issues = forge.list_loop_issues(config.get("repos", []), owner)

    grace_sec = 0 if getattr(args, "ignore_grace", False) else int(config.get("patrol_grace_seconds", 0) or 0)
    host_sessions = forge.data.get("sessions") if "sessions" in forge.data else None

    findings: list[dict[str, Any]] = []
    for iss in issues:
        iss = hydrate_issue_prs(forge, iss, owner)
        folded = fold_issue(iss, owner)

        # R5-R7: Patrol reuses bidirectional write-log reconciliation + body hash + host contradiction checks
        wl_store = _resolve_write_log(write_log, forge=forge)
        reconcile_issues: list[dict[str, Any]] = list(reconcile_issue_write_log(iss, owner, write_log=wl_store))
        if folded.design is not None:
            actual_body_hash = hashlib.sha256((iss.get("body") or "").encode("utf-8")).hexdigest()[:12]
            if actual_body_hash != folded.design.get("hash"):
                reconcile_issues.append(
                    {
                        "target": "body",
                        "reason": f"issue 正文摘要（{actual_body_hash}）与最新有效设计记录（{folded.design.get('hash')}）不符",
                    }
                )
        if host_sessions is not None:
            host_running = _host_running_briefs_for_issue(folded, host_sessions)
            running_mainline = [fq for fq, h_u, _ in host_running if is_mainline_unit(h_u)]
            if len(running_mainline) > 1:
                reconcile_issues.append(
                    {
                        "target": "host",
                        "reason": f"宿主同时运行多条主线会话：{running_mainline}",
                    }
                )
            for c_u, c_a, c_msg in _host_contradictions_for_issue(folded, host_sessions):
                reconcile_issues.append({"target": f"brief:{c_u}#{c_a}", "reason": c_msg})

        if reconcile_issues:
            ev_sig = json.dumps(reconcile_issues, ensure_ascii=False, sort_keys=True)
            already_reported = any(
                json.dumps(p.get("evidence"), ensure_ascii=False, sort_keys=True) == ev_sig
                for p in folded.reconcile_patrols
            )
            if not already_reported:
                fields = {
                    "stage": "",
                    "refs": [],
                    "finding": "对账不符",
                    "target": "issue",
                    "evidence": reconcile_issues,
                }
                res = record_entry(
                    forge,
                    config,
                    folded.ref,
                    "patrol",
                    fields,
                    f"巡检对账发现异常：{reconcile_issues}",
                    cwd=cwd,
                    write_log=write_log,
                )
                findings.append(
                    {
                        "issue": folded.ref,
                        "finding": "对账不符",
                        "target": "issue",
                        "evidence": reconcile_issues,
                        "key": res["key"],
                        "url": res["url"],
                    }
                )
                # Refresh folded after writing reconcile patrol
                iss = forge.get_issue(folded.ref)
                folded = fold_issue(iss, owner)

        # Session liveness & context checks (R5-H3)
        for unit_id, att in all_running_briefs(folded):
            assert att.brief is not None
            bkey = att.brief["key"]
            fq_brief = f"{folded.ref}:{bkey}"
            sess = forge.get_session(fq_brief)
            existing_findings = {
                p.get("finding") for p in att.patrols if p.get("target") == bkey
            }
            if sess is None:
                if host_sessions is None:
                    continue
                elapsed = _elapsed_seconds_since(att.brief.get("at"))
                if elapsed >= grace_sec and "失联" not in existing_findings:
                    evidence = {
                        "host_state": "missing",
                        "exit_reason": "not_registered_on_host",
                    }
                    fields = {
                        "stage": unit_id,
                        "attempt": att.attempt,
                        "refs": [bkey],
                        "finding": "失联",
                        "target": bkey,
                        "evidence": evidence,
                    }
                    res = record_entry(
                        forge,
                        config,
                        folded.ref,
                        "patrol",
                        fields,
                        f"查宿主状态未找到简报 {fq_brief} 对应运行中会话（已超宽限期 {grace_sec}s），判定失联",
                        cwd=cwd,
                        write_log=write_log,
                    )
                    findings.append(
                        {
                            "issue": folded.ref,
                            "unit": unit_id,
                            "attempt": att.attempt,
                            "finding": "失联",
                            "target": bkey,
                            "key": res["key"],
                            "url": res["url"],
                        }
                    )
            elif sess.get("state") != "running":
                if "失联" not in existing_findings:
                    evidence = {
                        "host_state": sess.get("state"),
                        "exit_reason": sess.get("exit_reason") or "exited",
                    }
                    fields = {
                        "stage": unit_id,
                        "attempt": att.attempt,
                        "refs": [bkey],
                        "finding": "失联",
                        "target": bkey,
                        "evidence": evidence,
                    }
                    res = record_entry(
                        forge,
                        config,
                        folded.ref,
                        "patrol",
                        fields,
                        f"查宿主状态发现会话 {fq_brief} 已不在运行（state={sess.get('state')}, exit_reason={evidence['exit_reason']}）",
                        cwd=cwd,
                        write_log=write_log,
                    )
                    findings.append(
                        {
                            "issue": folded.ref,
                            "unit": unit_id,
                            "attempt": att.attempt,
                            "finding": "失联",
                            "target": bkey,
                            "key": res["key"],
                            "url": res["url"],
                        }
                    )
            elif int(sess.get("context_pct") or 0) >= 70:
                if "上下文过长" not in existing_findings:
                    ctx_pct = int(sess.get("context_pct") or 0)
                    turns = int(sess.get("turns") or 0)
                    evidence = {"context_pct": ctx_pct, "turns": turns}
                    fields = {
                        "stage": unit_id,
                        "attempt": att.attempt,
                        "refs": [bkey],
                        "finding": "上下文过长",
                        "target": bkey,
                        "evidence": evidence,
                    }
                    res = record_entry(
                        forge,
                        config,
                        folded.ref,
                        "patrol",
                        fields,
                        f"查宿主状态发现会话 {fq_brief} 上下文占用 {ctx_pct}%（阈值 70%），已跑 {turns} 轮",
                        cwd=cwd,
                        write_log=write_log,
                    )
                    findings.append(
                        {
                            "issue": folded.ref,
                            "unit": unit_id,
                            "attempt": att.attempt,
                            "finding": "上下文过长",
                            "target": bkey,
                            "key": res["key"],
                            "url": res["url"],
                        }
                    )

    print(json.dumps({"findings": findings}, ensure_ascii=False))
    return 0


def cmd_next(args: argparse.Namespace, forge: FakeForge, config: dict[str, Any]) -> int:
    owner = config["owner"]
    # R5-R10: Always pass ALL visible issues so global session limits & FIFO queue order apply even with --issue!
    issues = [hydrate_issue_prs(forge, i, owner) for i in forge.list_loop_issues(config.get("repos", []), owner)]
    if args.issue:
        iss = hydrate_issue_prs(forge, forge.get_issue(args.issue), owner)
        if issue_visible_to_owner(iss, owner):
            if not any((i.get("ref") or f"{i['repo']}#{i['number']}") == args.issue for i in issues):
                issues = list(issues) + [iss]
        else:
            issues = [i for i in issues if (i.get("ref") or f"{i['repo']}#{i['number']}") != args.issue]
    host_sessions = forge.data.get("sessions") if "sessions" in forge.data else None
    result = loop_next(
        issues,
        config,
        issue_filter=args.issue,
        host_sessions=host_sessions,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


# ---------------------------------------------------------------------------
# R5-P2: `loop guard`, `loop where`, `loop doctor`
# ---------------------------------------------------------------------------

_GH_WRITE_SUBCMDS = {
    ("issue", "comment"), ("issue", "close"), ("issue", "create"), ("issue", "edit"), ("issue", "reopen"), ("issue", "delete"),
    ("pr", "merge"), ("pr", "close"), ("pr", "create"), ("pr", "edit"), ("pr", "comment"), ("pr", "review"), ("pr", "reopen"),
    ("release", "create"), ("release", "delete"),
}
_GLAB_WRITE_SUBCMDS = {
    ("issue", "note"), ("issue", "close"), ("issue", "create"), ("issue", "update"), ("issue", "reopen"), ("issue", "delete"),
    ("mr", "merge"), ("mr", "close"), ("mr", "create"), ("mr", "note"), ("mr", "update"), ("mr", "approve"), ("mr", "reopen"),
}
_LOOP_READONLY_CMDS = {"next", "status", "where", "doctor", "guard", "--help", "-h", "help"}


def _split_shell_segments(cmd_text: str) -> list[str]:
    """Split a command string on unquoted `;`, `&&`, `||`, `|`, and newlines."""
    segments: list[str] = []
    buf: list[str] = []
    in_quote: str | None = None
    i = 0
    n = len(cmd_text)
    while i < n:
        ch = cmd_text[i]
        if in_quote:
            buf.append(ch)
            if ch == in_quote:
                in_quote = None
            elif ch in ("\\", "`") and i + 1 < n:
                buf.append(cmd_text[i + 1])
                i += 1
            i += 1
            continue
        if ch in ('"', "'"):
            in_quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in (";", "\n"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue
        if ch == "&" and i + 1 < n and cmd_text[i + 1] == "&":
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 2
            continue
        if ch == "|":
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 2 if (i + 1 < n and cmd_text[i + 1] == "|") else 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _deescape_shell_text(seg: str, shell: str) -> str:
    s = seg.strip()
    if shell in ("cmd", "auto"):
        # Remove cmd caret escapes like g^h -> gh, g^i^t -> git
        s = re.sub(r"\^([A-Za-z0-9._:/\\-])", r"\1", s)
    if shell in ("powershell", "auto"):
        # Remove PowerShell backtick escapes like g`h -> gh, I`nvoke-RestMethod -> Invoke-RestMethod
        s = re.sub(r"`([A-Za-z0-9._:/\\-])", r"\1", s)
    return s


def _normalize_exe_name(token: str) -> str:
    t = token.strip().strip('"').strip("'")
    base = re.split(r"[\\/]", t)[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".ps1"):
        if base.endswith(ext):
            base = base[: -len(ext)]
            break
    return base


def _tokenize_segment(seg: str) -> list[str]:
    try:
        return shlex.split(seg, posix=True)
    except ValueError:
        return seg.split()


def evaluate_guard_command(
    cmd_text: str,
    role: str | None,
    unit_id: str | None = None,
    shell: str = "auto",
) -> tuple[bool, str, str]:
    """R5-P2: Pure string-level guard evaluator for POSIX, PowerShell, and cmd.
    Returns (allowed, reason, hint)."""
    if not cmd_text or not cmd_text.strip():
        return True, "空命令放行", ""

    for raw_seg in _split_shell_segments(cmd_text):
        seg = _deescape_shell_text(raw_seg, shell)
        if not seg:
            continue

        # Detect PowerShell dynamic call `& $var` or `iex` / `Invoke-Expression`
        if re.match(r"^&\s*\$", seg):
            return False, "拦截 PowerShell 变量间接调用（& $var）", "请直接执行明确的只读或授权 loop 命令"
        if re.match(r"^(?:invoke-expression|iex)\b", seg, re.IGNORECASE):
            return False, "拦截 PowerShell 动态执行（Invoke-Expression/iex）", "禁止绕过守门动态拼接执行，请直接调用授权 loop 命令"

        # Unwrap PowerShell `& <cmd> ...`
        if re.match(r"^&\s+", seg):
            inner = re.sub(r"^&\s+", "", seg, count=1).strip()
            ok, reason, hint = evaluate_guard_command(inner, role, unit_id, shell=shell)
            if not ok:
                return False, reason, hint
            continue

        tokens = _tokenize_segment(seg)
        if not tokens:
            continue

        # Skip leading POSIX env assignments (FOO=bar)
        idx = 0
        while idx < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[idx]):
            idx += 1
        if idx >= len(tokens):
            continue
        tokens = tokens[idx:]
        exe = _normalize_exe_name(tokens[0])

        # Block POSIX eval
        if exe == "eval":
            return False, "拦截 eval 动态执行", "禁止使用 eval 绕过守门，请直接调用授权 loop 命令"

        # Unwrap `cmd /c ...`, `sh -c ...`, `bash -c ...`, `zsh -c ...`, `powershell -Command ...`
        if exe == "cmd":
            for i, tok in enumerate(tokens[1:], start=1):
                if tok.lower() in ("/c", "/k"):
                    inner = " ".join(tokens[i + 1 :])
                    if inner:
                        ok, reason, hint = evaluate_guard_command(inner, role, unit_id, shell="cmd")
                        if not ok:
                            return False, reason, hint
                    break
            continue
        if exe in ("sh", "bash", "zsh"):
            for i, tok in enumerate(tokens[1:], start=1):
                if tok == "-c" and i + 1 < len(tokens):
                    ok, reason, hint = evaluate_guard_command(tokens[i + 1], role, unit_id, shell="posix")
                    if not ok:
                        return False, reason, hint
                    break
            continue
        if exe in ("powershell", "pwsh"):
            for i, tok in enumerate(tokens[1:], start=1):
                if tok.lower() in ("-c", "-command"):
                    inner = " ".join(tokens[i + 1 :])
                    if inner:
                        ok, reason, hint = evaluate_guard_command(inner, role, unit_id, shell="powershell")
                        if not ok:
                            return False, reason, hint
                    break
            continue
        if exe in ("start-process", "saps"):
            # Extract program + ArgumentList for Start-Process
            prog = ""
            arg_str = ""
            i = 1
            while i < len(tokens):
                tl = tokens[i].lower()
                if tl in ("-filepath", "-file") and i + 1 < len(tokens):
                    prog = tokens[i + 1]
                    i += 2
                elif tl in ("-argumentlist", "-args") and i + 1 < len(tokens):
                    arg_str = " ".join(tokens[i + 1 :])
                    break
                elif not prog and not tokens[i].startswith("-"):
                    prog = tokens[i]
                    i += 1
                else:
                    i += 1
            if prog.startswith("$"):
                return False, "拦截 Start-Process 变量目标", "禁止动态目标执行"
            if prog:
                ok, reason, hint = evaluate_guard_command(f"{prog} {arg_str}".strip(), role, unit_id, shell="powershell")
                if not ok:
                    return False, reason, hint
            continue

        # 1. Direct platform API calls via curl / Invoke-RestMethod / Invoke-WebRequest
        if exe in ("curl", "wget", "http", "invoke-restmethod", "irm", "invoke-webrequest", "iwr"):
            joined_low = seg.lower()
            is_platform_api = any(
                k in joined_low
                for k in ("api.github.com", "/api/v4/", "github.com/", "gitlab.com/", "/issues/", "/merge_requests", "/pulls")
            )
            is_write_http = bool(
                re.search(r"(?:-x|--request|-method)\s+(?:post|put|patch|delete)\b", joined_low)
                or re.search(r"(?:\s|^)(?:-d|--data|--data-raw|-body)\b", joined_low)
            )
            if is_platform_api or is_write_http:
                return (
                    False,
                    f"拦截直连平台/写 HTTP 请求（{exe}）",
                    "请勿直连托管平台 API，改用对应 loop 命令",
                )
            continue

        # 2. gh / glab write commands
        if exe == "gh":
            sub1 = tokens[1].lower() if len(tokens) > 1 else ""
            sub2 = tokens[2].lower() if len(tokens) > 2 else ""
            if AUTO_CLOSE_RE.search(seg):
                return False, "拦截自动关单关键词（Closes/Fixes/Resolves #n）", "请改用 Loop: <仓>#<号>"
            if sub1 == "api":
                joined_low = seg.lower()
                if re.search(r"(?:-x|--method)\s+(?:post|put|patch|delete)\b", joined_low) or re.search(
                    r"(?:\s|^)(?:-f|-F|--field|--raw-field|--input)\b", seg
                ):
                    return False, "拦截 gh api 写操作", "请改用对应 loop 命令"
            elif (sub1, sub2) in _GH_WRITE_SUBCMDS:
                return False, f"拦截 gh 写平台命令（gh {sub1} {sub2}）", "Git 平台写入只允许走 loop 命令"
            continue

        if exe == "glab":
            sub1 = tokens[1].lower() if len(tokens) > 1 else ""
            sub2 = tokens[2].lower() if len(tokens) > 2 else ""
            if AUTO_CLOSE_RE.search(seg):
                return False, "拦截自动关单关键词（Closes/Fixes/Resolves #n）", "请改用 Loop: <仓>#<号>"
            if sub1 == "api":
                joined_low = seg.lower()
                if re.search(r"(?:-x|--method)\s+(?:post|put|patch|delete)\b", joined_low) or re.search(
                    r"(?:\s|^)(?:-f|-F|--field|--raw-field)\b", seg
                ):
                    return False, "拦截 glab api 写操作", "请改用对应 loop 命令"
            elif (sub1, sub2) in _GLAB_WRITE_SUBCMDS:
                return False, f"拦截 glab 写平台命令（glab {sub1} {sub2}）", "Git 平台写入只允许走 loop 命令"
            continue

        # 3. git dangerous commands (force push, direct push to main/master/loop/*, auto-close keywords)
        if exe == "git":
            sub1 = tokens[1].lower() if len(tokens) > 1 else ""
            if sub1 in ("commit", "tag", "push") and AUTO_CLOSE_RE.search(seg):
                return False, "拦截自动关单关键词（Closes/Fixes/Resolves #n）", "请改用 Loop: <仓>#<号>"
            if sub1 == "push":
                for tok in tokens[2:]:
                    tl = tok.lower()
                    if tl in ("-f", "--force", "--force-with-lease") or tl.startswith("--force-with-lease="):
                        return False, "拦截 git 强推（--force/-f）", "禁止强推，请正常提交推送到干活分支 loopwork/*"
                    target_ref = tok.split(":", 1)[-1] if ":" in tok else tok
                    if target_ref in ("main", "master") or target_ref.startswith("loop/"):
                        return (
                            False,
                            f"拦截直推保护分支/基线分支（{target_ref}）",
                            "禁止直推默认分支或 loop/* 基线分支，请推送到干活分支 loopwork/*",
                        )
            continue

        # 4. loop CLI role subcommand checks (R5-S1 & I5)
        loop_sub_idx: int | None = None
        if exe == "loop":
            loop_sub_idx = 1
        elif exe in ("python", "python3") and len(tokens) >= 2 and _normalize_exe_name(tokens[1]) in ("loop.py", "loop"):
            loop_sub_idx = 2

        if loop_sub_idx is not None:
            # Skip global --store / --config flags
            j = loop_sub_idx
            while j < len(tokens):
                if tokens[j] in ("--store", "--config"):
                    j += 2
                elif tokens[j].startswith("--store=") or tokens[j].startswith("--config="):
                    j += 1
                else:
                    break
            if j >= len(tokens):
                continue
            subcmd = tokens[j]
            subarg = tokens[j + 1] if j + 1 < len(tokens) else ""
            if subcmd in _LOOP_READONLY_CMDS:
                continue
            if role in {"阶段", "修复", "复盘"}:
                if subcmd != "receipt":
                    return (
                        False,
                        f"{role}会话禁止执行 loop {subcmd}（R5-S1/I5）",
                        "工作会话全周期只允许调用一次 loop receipt --brief <全限定key> --file <文件>",
                    )
            elif role == "裁决":
                if subcmd != "ruling":
                    return (
                        False,
                        f"裁决会话禁止执行 loop {subcmd}（R5-S1/I5）",
                        "裁决会话全周期只允许调用一次 loop ruling --brief <全限定key> --file <文件>",
                    )
            elif role == "跟进":
                if not (subcmd == "record" and subarg == "follow"):
                    return (
                        False,
                        f"跟进会话禁止执行 loop {subcmd} {subarg}".strip(),
                        "跟进会话只允许调用 loop record follow --issue <仓#号>",
                    )
            elif role == "巡检":
                if not (subcmd == "patrol" or (subcmd == "record" and subarg == "patrol")):
                    return (
                        False,
                        f"巡检禁止执行 loop {subcmd}",
                        "巡检只允许调用 loop patrol 或 loop record patrol",
                    )
            elif role == "调度":
                if subcmd not in ("brief", "stop", "merge", "close", "sync", "record"):
                    return False, f"调度禁止执行 loop {subcmd}", "请由对应角色执行该命令"
                if subcmd == "record" and subarg not in ("ask", "confirm", "bell", "follow"):
                    return False, f"调度禁止执行 loop record {subarg}", "调度只允许记 ask/confirm/bell/follow"
            elif role == "搭档":
                if subcmd not in ("new", "design", "reask", "ask-downgrade", "void", "close", "sync", "record"):
                    return False, f"搭档禁止执行 loop {subcmd}", "请由调度或对应工作会话执行该命令"
                if subcmd == "record" and subarg not in ("plan", "run", "confirm", "follow", "problem"):
                    return False, f"搭档禁止执行 loop record {subarg}", "搭档只允许记 plan/run/confirm/follow/problem"
            else:
                return False, f"未识别的 Loop 角色目录，禁止执行 loop {subcmd}", "请在合法角色或工作目录下运行"

    return True, "放行", ""


def cmd_guard(args: argparse.Namespace) -> int:
    """R5-P2: `loop guard [--shell auto|posix|powershell|cmd] [--] <command...>` (只读，零写入)."""
    cwd = os.getcwd()
    rel = extract_loop_rel_path(cwd)
    if rel is None:
        print(json.dumps({"allowed": True, "outside_loop_home": True, "reason": "工作目录在 Loop 根目录外，直接放行"}, ensure_ascii=False))
        return 0

    ctx = parse_loop_workdir(cwd)
    role = ctx.role if ctx else None
    unit_id = ctx.unit_id if ctx else None

    cmd_parts = list(args.command or [])
    if cmd_parts and cmd_parts[0] == "--":
        cmd_parts = cmd_parts[1:]
    cmd_text = " ".join(cmd_parts) if len(cmd_parts) > 1 else (cmd_parts[0] if cmd_parts else "")

    allowed, reason, hint = evaluate_guard_command(cmd_text, role, unit_id, shell=args.shell)
    out = {
        "allowed": allowed,
        "role": role,
        "unit": unit_id,
        "shell": args.shell,
        "reason": reason,
        "hint": hint,
    }
    print(json.dumps(out, ensure_ascii=False))
    if not allowed:
        print(f"GUARD BLOCKED: {reason}（{hint}）", file=sys.stderr)
        return 2
    return 0


def cmd_where(args: argparse.Namespace, forge: FakeForge, config: dict[str, Any]) -> int:
    """R5-P2: `loop where --issue <仓#号>` (只读，零写入)."""
    owner = config["owner"]
    cwd = os.getcwd()
    ctx = parse_loop_workdir(cwd)
    issue = forge.get_issue(args.issue)
    folded = fold_issue(issue, owner)
    st = current_stage_obj(folded)
    unstopped = []
    for u_id, att in all_unstopped_briefs(folded):
        assert att.brief is not None
        unstopped.append(
            {
                "brief_key": att.brief["key"],
                "unit": u_id,
                "attempt": att.attempt,
                "workdir": att.brief.get("workdir"),
                "branch": att.brief.get("branch"),
            }
        )
    out = {
        "issue": folded.ref,
        "lifecycle": issue_lifecycle(folded),
        "current_stage": st["id"] if st else None,
        "plan_version": folded.plan["version"] if folded.plan else None,
        "plan_tier": folded.effective_plan_tier if folded.plan else None,
        "latest_design": folded.design["key"] if folded.design else None,
        "loop_home": active_loop_home(),
        "cwd": canonicalize_posix_path(cwd) if os.name != "nt" else cwd,
        "role": ctx.role if ctx else None,
        "unit_id": ctx.unit_id if ctx else None,
        "attempt": ctx.attempt if ctx else None,
        "unstopped_briefs": unstopped,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """R5-P2 & R5-P4: `loop doctor` environment & path health check (只读，零写入)."""
    checks: list[dict[str, Any]] = []
    ok_all = True

    raw_env_home = os.environ.get("XXN_LOOP_HOME")
    resolved_home: str | None = None
    try:
        resolved_home = active_loop_home()
        case_normalized = False
        if raw_env_home and os.name != "nt" and not is_windows_style_path(raw_env_home):
            raw_real = os.path.realpath(os.path.expanduser(raw_env_home)).rstrip("/")
            case_normalized = raw_real != resolved_home
        checks.append(
            {
                "name": "loop_home",
                "ok": True,
                "raw": raw_env_home,
                "resolved": resolved_home,
                "case_normalized": case_normalized,
            }
        )
    except ValueError as exc:
        ok_all = False
        checks.append({"name": "loop_home", "ok": False, "error": str(exc)})

    cwd = os.getcwd()
    ctx = parse_loop_workdir(cwd)
    checks.append(
        {
            "name": "cwd",
            "ok": True,
            "cwd": cwd,
            "role": ctx.role if ctx else None,
            "unit_id": ctx.unit_id if ctx else None,
            "attempt": ctx.attempt if ctx else None,
        }
    )

    cfg_path = Path(args.config)
    if cfg_path.exists():
        try:
            cfg = load_config(cfg_path)
            parse_session_limit(cfg, "max_mainline_sessions")
            parse_session_limit(cfg, "max_follow_sessions")
            checks.append(
                {
                    "name": "config",
                    "ok": True,
                    "path": str(cfg_path),
                    "owner": cfg.get("owner"),
                    "repos": cfg.get("repos", []),
                    "models_configured": bool(cfg.get("models")),
                    "max_mainline_sessions": cfg.get("max_mainline_sessions"),
                    "max_follow_sessions": cfg.get("max_follow_sessions"),
                }
            )
        except Exception as exc:
            ok_all = False
            checks.append({"name": "config", "ok": False, "path": str(cfg_path), "error": str(exc)})
    else:
        checks.append({"name": "config", "ok": True, "path": str(cfg_path), "exists": False})

    methods = load_methods_for_unit("阶段", "1", loop_home=resolved_home)
    methods_ok = bool(methods["common_text"])
    if not methods_ok:
        ok_all = False
    checks.append(
        {
            "name": "methods",
            "ok": methods_ok,
            "common_source": methods["common_source"],
            "common_path": methods["common_path"],
        }
    )

    sample_long = to_windows_extended_path("C:\\Users\\demo\\.xxn-loop\\work\\team+api-1\\3.1#1\\team+api")
    checks.append(
        {
            "name": "windows_long_path_helper",
            "ok": sample_long.startswith("\\\\?\\"),
            "sample": sample_long,
        }
    )

    print(
        json.dumps(
            {
                "ok": ok_all,
                "platform": sys.platform,
                "loop_home": resolved_home,
                "raw_loop_home": raw_env_home,
                "checks": checks,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if ok_all else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="loop", description="xxn-lite-loop R5 prototype CLI")
    p.add_argument("--store", default=os.environ.get("LOOP_STORE", ".fake-forge.json"))
    p.add_argument("--config", default=os.environ.get("LOOP_CONFIG", ".loop-config.json"))
    sub = p.add_subparsers(dest="cmd", required=True)

    p_new = sub.add_parser("new")
    p_new.add_argument("--repo", required=True)
    p_new.add_argument("--title", required=True)
    p_new.add_argument("--file", required=True)

    p_rec = sub.add_parser("record")
    p_rec.add_argument("kind")
    p_rec.add_argument("--issue")
    p_rec.add_argument("--action")
    p_rec.add_argument("--file")
    p_rec.add_argument("--body")
    p_rec.add_argument("--key")
    p_rec.add_argument("--stage")
    p_rec.add_argument("--attempt", type=int)
    p_rec.add_argument("--refs")

    p_rcpt = sub.add_parser("receipt")
    p_rcpt.add_argument("--brief", required=True, help="Fully-qualified brief key <repo>#<num>:brief:<unit>#<att>")
    p_rcpt.add_argument("--file", required=True)
    p_rcpt.add_argument("--design-file", dest="design_file")
    p_rcpt.add_argument("--refs")

    p_rul = sub.add_parser("ruling")
    p_rul.add_argument("--brief", required=True, help="Fully-qualified brief key <repo>#<num>:brief:裁决:...#<att>")
    p_rul.add_argument("--file", required=True)
    p_rul.add_argument("--refs")

    # R5-S1: Keep parsers for `problem` and `ask` so calling them produces clean rc=1 ValidationError
    for sub_kind in ("problem", "ask"):
        p_forb = sub.add_parser(sub_kind)
        p_forb.add_argument("--brief")
        p_forb.add_argument("--file")
        p_forb.add_argument("--refs")

    p_stop = sub.add_parser("stop")
    p_stop.add_argument("--action", required=True)
    p_stop.add_argument("--issue")

    p_pat = sub.add_parser("patrol")
    p_pat.add_argument("--issue")
    p_pat.add_argument("--ignore-grace", action="store_true")

    p_reask = sub.add_parser("reask")
    p_reask.add_argument("--ask", required=True, help="Fully-qualified ask key <repo>#<num>:ask:入口:...")

    p_dg = sub.add_parser("ask-downgrade")
    p_dg.add_argument("--issue", required=True)
    p_dg.add_argument("--to", required=True, choices=["直行", "定型", "实证"])

    p_void = sub.add_parser("void")
    p_void.add_argument("--issue", required=True)
    p_void.add_argument("--comment", required=True, type=int)
    p_void.add_argument("--reason", required=True)

    p_br = sub.add_parser("brief")
    p_br.add_argument("--action")
    p_br.add_argument("--issue")
    p_br.add_argument("--stage", default="")
    p_br.add_argument("--attempt", type=int, default=1)
    p_br.add_argument("--session", choices=["阶段", "修复", "裁决", "跟进", "复盘"])
    p_br.add_argument("--key")
    p_br.add_argument("--refs", default="")
    p_br.add_argument("--title")
    p_br.add_argument("--workdir")

    p_des = sub.add_parser("design")
    p_des.add_argument("--issue", required=True)
    p_des.add_argument("--file", required=True)
    p_des.add_argument("--origin")
    p_des.add_argument("--stage")

    p_mg = sub.add_parser("merge")
    p_mg.add_argument("--action", required=True)
    p_mg.add_argument("--issue")

    p_cl = sub.add_parser("close")
    p_cl.add_argument("--action")
    p_cl.add_argument("--issue")
    p_cl.add_argument("--result", choices=["完成", "暂停", "放弃"])
    p_cl.add_argument("--reason")
    p_cl.add_argument("--at-stage")

    p_sy = sub.add_parser("sync")
    p_sy.add_argument("--issue")

    p_st = sub.add_parser("status")
    p_st.add_argument("--issue")

    p_nx = sub.add_parser("next")
    p_nx.add_argument("--issue")
    p_nx.add_argument("--json", action="store_true")

    p_gd = sub.add_parser("guard")
    p_gd.add_argument("--shell", default="auto", choices=["auto", "posix", "powershell", "cmd"])
    p_gd.add_argument("command", nargs=argparse.REMAINDER)

    p_wh = sub.add_parser("where")
    p_wh.add_argument("--issue", required=True)

    sub.add_parser("doctor")

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.cmd == "guard":
            return cmd_guard(args)
        if args.cmd == "doctor":
            return cmd_doctor(args)
        if args.cmd in {"problem", "ask"}:
            return cmd_forbidden_session_cmd(args.cmd)

        config = load_config(args.config)
        forge = FakeForge(args.store)
        write_log = JsonlWriteLogStore(fallback_dir=Path(args.store).parent)

        if args.cmd == "new":
            return cmd_new(args, forge, config, write_log=write_log)
        if args.cmd == "record":
            return cmd_record(args, forge, config, write_log=write_log)
        if args.cmd == "receipt":
            return cmd_receipt(args, forge, config, write_log=write_log)
        if args.cmd == "ruling":
            return cmd_ruling(args, forge, config, write_log=write_log)
        if args.cmd == "stop":
            return cmd_stop(args, forge, config, write_log=write_log)
        if args.cmd == "patrol":
            return cmd_patrol(args, forge, config, write_log=write_log)
        if args.cmd == "reask":
            return cmd_reask(args, forge, config, write_log=write_log)
        if args.cmd == "ask-downgrade":
            return cmd_ask_downgrade(args, forge, config, write_log=write_log)
        if args.cmd == "void":
            return cmd_void(args, forge, config, write_log=write_log)
        if args.cmd == "brief":
            return cmd_brief(args, forge, config, write_log=write_log)
        if args.cmd == "design":
            return cmd_design(args, forge, config, write_log=write_log)
        if args.cmd == "merge":
            return cmd_merge(args, forge, config, write_log=write_log)
        if args.cmd == "close":
            return cmd_close(args, forge, config, write_log=write_log)
        if args.cmd == "sync":
            return cmd_sync(args, forge, config)
        if args.cmd == "status":
            return cmd_status(args, forge, config)
        if args.cmd == "next":
            return cmd_next(args, forge, config)
        if args.cmd == "where":
            return cmd_where(args, forge, config)
    except (ValidationError, WriteLogCorruptedError, TimeoutError, KeyError, ValueError, FileNotFoundError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
