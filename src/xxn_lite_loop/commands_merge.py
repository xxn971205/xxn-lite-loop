"""Atomic merge command (`loop merge`) with locked 4-tuple pending settlement (B2) and per-issue lock (B4)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from typing import Any

from .action_recheck import _recheck_action, _resolve_action_or_issue_ref
from .config_layers import resolve_ci_pending_grace_seconds_for_issue
from .config_schema import resolve_repo_bool_flag, validate_repos_config_flags
from .engine import (
    _completion_basis_info,
    _latest_review_has_blocking,
    _valid_merge_confirm_for_attempt,
    compute_branch_lineage,
    default_work_branch,
    design_reconfirm_needed,
    effective_plan_tier,
    has_release_override,
    is_attempt_invalidated_by_design,
    review_limit_exceeded,
)
from .engine.state import FoldedIssue, UnitAttempt, delivery_pr_problem, resolve_brief_repos
from .forge import (
    CI_PENDING_REASON,
    ForgeConflictError,
    ForgeError,
    ForgeNetworkError,
    ForgeNotFoundError,
    ForgeRateLimitError,
    extract_pr_repo,
    issue_visible_to_owner,
    is_full_commit_sha,
)
from .forge_http import PlatformKind
from .forge_merge import lookup_repo_config, normalize_merge_method, resolve_merge_method_policy
from .forge_remote import _infer_forge_from_host
from .paths import is_fix_batch_unit
from .pr_hydration import (
    _derive_merge_order,
    _parse_iso_with_precision,
    _resolve_hydration_fold,
    hydrate_issue_prs,
    check_test_ancestry,
    resolve_expected_base_branch,
    resolve_target_repo,
)
from .pr_ownership import verify_pr_ownership
from .reconcile import commit_pending_duplicates, reconcile_issue
from .schema import ValidationError
from .worktree_gc import reclaim_worktrees
from .write_log import WriteLogStore
from .write_ops import (
    CommitStageError,
    _issue_lock_for,
    _record_reconcile_mismatch_bell,
    _require_management_ctx,
    _require_workdir_ctx,
    _resolve_fallback_dir,
    _resolve_pending_store,
    _resolve_witness_store,
    _resolve_write_log,
    _sync_labels_and_ledger,
    _try_nonfatal_sync,
    hydrate_and_fold_issue,
    record_entry,
    require_issue_has_intake,
    require_issue_owner,
    require_issue_not_takeover_pending,
)

__all__ = [
    "_base_branch_matches",
    "_check_stale_merge_confirm_invalidated",
    "cmd_merge",
]


def _resolve_target_platform(forge: Any, config: dict[str, Any], target_repo: str) -> PlatformKind | None:
    """Resolve effective real platform ('github' | 'gitlab' | None) from runtime adapter and config."""
    repo_targets = getattr(forge, "_repo_targets", None)
    if isinstance(repo_targets, dict):
        rt = repo_targets.get(target_repo)
        if rt is None and target_repo:
            needle = target_repo.strip().lower()
            rt = next((v for k, v in repo_targets.items() if isinstance(k, str) and k.strip().lower() == needle), None)
        rt_forge = str(getattr(rt, "forge", "") or "").strip().lower()
        if rt_forge in {"github", "gitlab"}:
            return rt_forge  # type: ignore[return-value]

    adapter = getattr(forge, "main_adapter", forge)
    cls_name = type(adapter).__name__
    if cls_name == "GitLabForge":
        return "gitlab"
    if cls_name == "GitHubForge":
        return "github"

    repos_cfg = config.get("repos_config") if isinstance(config.get("repos_config"), dict) else {}
    repo_cfg = lookup_repo_config(repos_cfg, target_repo)
    raw_platform = str(repo_cfg.get("forge") or config.get("forge") or "").strip().lower()
    if raw_platform in {"github", "gitlab"}:
        return raw_platform  # type: ignore[return-value]

    raw_host = str(repo_cfg.get("host") or config.get("host") or "").strip()
    if raw_host:
        inferred = _infer_forge_from_host(raw_host)
        if inferred in {"github", "gitlab"}:
            return inferred
    return None


def _resolve_and_validate_merge_method(
    forge: Any, config: dict[str, Any], target_repo: str, cli_merge_method: str | None,
    *, preserve_dual_parent: bool = False,
) -> str | None:
    repos_cfg = config.get("repos_config") if isinstance(config.get("repos_config"), dict) else {}
    target_platform = _resolve_target_platform(forge, config, target_repo)
    return resolve_merge_method_policy(
        target_platform, target_repo, repos_cfg, cli_merge_method=cli_merge_method,
        preserve_dual_parent=preserve_dual_parent,
    )


def _check_stale_merge_confirm_invalidated(
    forge: Any,
    owner: str,
    issue_ref: str,
    action_key: str,
    *,
    write_log: WriteLogStore | None = None,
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

    issue, folded = hydrate_and_fold_issue(forge, forge.get_issue(issue_ref), owner, write_log=write_log)
    if not issue_visible_to_owner(issue, owner):
        return None
    pr_info = (issue.get("prs") or {}).get(ua_key)
    if isinstance(pr_info, dict) and pr_info.get("state") == "merged" and bool(pr_info.get("merged")):
        if not pr_info.get("merged_by") or pr_info.get("merged_by") == ua_key:
            return None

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
            "reason": delivery_pr_problem(att, pr_info) or "PR 或提交已变更，请运行 loop next 查看后续动作",
        }
    return None


def _base_branch_matches(forge: Any, actual_base: str, expected_base: str) -> bool:
    if not expected_base.startswith("loop/"):
        return False
    if actual_base:
        return actual_base == expected_base and actual_base.startswith("loop/")
    return getattr(forge, "self_hydrated_prs", False) is True


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _resolve_receipt_timestamp_utc(issue: dict[str, Any], folded: Any, att: Any) -> datetime | None:
    receipt = getattr(att, "receipt", None)
    if not isinstance(receipt, dict):
        return None
    ts = _parse_iso_with_precision(receipt.get("at"))
    if ts is not None:
        return ts[0]
    rkey = receipt.get("key")
    rcid = folded.comment_id_by_key.get(rkey) if isinstance(rkey, str) else None
    if isinstance(rcid, int) and not isinstance(rcid, bool):
        for c in issue.get("comments", []):
            if c.get("id") == rcid:
                cts = _parse_iso_with_precision(c.get("created_at"))
                if cts is not None:
                    return cts[0]
                break
    return None


def _is_single_hop_straight_merge_eligible(
    folded: FoldedIssue, *, unit_id: str, att: UnitAttempt,
    basis: tuple[tuple[int, int], str, bool] | None,
    eff_plan: dict[str, Any] | None, eff_plan_tier: str | None,
    target_repo: str, config: dict[str, Any],
) -> bool:
    if (
        unit_id != "3.1" or folded.effective_plan_tier != "直行" or eff_plan_tier != "直行"
        or basis is None or basis[2] is not False or has_release_override(folded, unit_id, att)
        or not att.reviews or folded.merged_prs or folded.problems
        or any(is_fix_batch_unit(unit) for unit in folded.unit_attempts)
    ):
        return False

    repos = [folded.issue["repo"], *resolve_brief_repos(folded), *resolve_brief_repos(folded, att.brief)]
    for plan in (folded.plan, eff_plan):
        if not plan or plan.get("mainline_merge") is not True:
            return False
        stages = plan["stages"]
        ids = [str(stage["id"]) for stage in stages]
        deliveries = [u for u in ids if u == "3" or u.startswith("3.")]
        if "4" in ids or "5" in ids or deliveries != [unit_id]:
            return False
        repos.extend(plan.get("repos") or [])
        repos.extend(stage["repo"] for stage in stages if stage.get("repo"))
    if any(not isinstance(repo, str) or repo.casefold() != target_repo.casefold() for repo in repos):
        return False
    if review_limit_exceeded(folded.plan, att) or _latest_review_has_blocking(att):
        return False
    try:
        validate_repos_config_flags(config)
        entry = lookup_repo_config(config.get("repos_config"), target_repo)
        return not resolve_repo_bool_flag(entry, "allow_no_ci", repo=target_repo)
    except ValidationError:
        return False


def _ci_wait_details(
    reason: str | None, config: dict[str, Any], issue: dict[str, Any], folded: FoldedIssue, att: UnitAttempt,
) -> dict[str, Any] | None:
    if reason == CI_PENDING_REASON:
        return {}
    if reason == "缺必需的 CI 结果":
        grace = resolve_ci_pending_grace_seconds_for_issue(config, issue["ref"])
        receipt_dt = _resolve_receipt_timestamp_utc(issue, folded, att) if grace > 0 else None
        if receipt_dt is not None and (_now_utc() - receipt_dt).total_seconds() < grace:
            return {"ci_grace_wait": True, "grace_seconds": grace}
    return None


def cmd_merge(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
) -> int:
    """5.1, 5.2 B10, 5.10, B2 & B4: Atomic loop merge (`--action` stage merge or `--mainline` controlled mainline merge)."""
    if getattr(args, "to_test", False):
        from .commands_merge_test import cmd_merge_to_test

        return cmd_merge_to_test(args, forge, config, write_log=write_log)
    if getattr(args, "update_branch", False):
        if not getattr(args, "mainline", False) or getattr(args, "action", None):
            raise ValidationError("loop merge --update-branch 必须与 --mainline 同用，且与 --action 互斥")
    if getattr(args, "mainline", False):
        from .commands_merge_mainline import cmd_merge_mainline

        return cmd_merge_mainline(args, forge, config, write_log=write_log, host_store=host_store)
    if not getattr(args, "action", None):
        raise ValidationError("loop merge 必须指定 --action <动作 key>、--to-test 或 --mainline")

    cli_merge_method = getattr(args, "merge_method", None)
    if cli_merge_method is not None:
        cli_merge_method = normalize_merge_method(cli_merge_method, field_desc="--merge-method")
    cwd = os.getcwd()
    ctx, _ = _require_management_ctx(cwd, config=config, command="merge", variant="action", action_label="loop merge")
    if ctx.role != "调度":
        raise ValidationError(f"loop merge --action 只能由调度执行，当前目录角色为 {ctx.role!r}（I5）")

    wl_store = _resolve_write_log(write_log, forge=forge)
    pending_store = _resolve_pending_store(write_log, forge=forge)
    witness_store = _resolve_witness_store(write_log, forge=forge)

    # Parse issue_ref & ua_key up front before acquiring per-issue lock (B4) and running Step 0 (B2)
    hinted_issue_ref = _resolve_action_or_issue_ref(args.action, args.issue)
    owner = require_issue_owner(config, hinted_issue_ref, forge)
    hinted_ua_key: str | None = None
    if args.action.startswith(f"merge:{hinted_issue_ref}:"):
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
            skip_sync=True,
            write_log=wl_store,
            management_command=("merge", None),
        )
        if clear_pending:
            pending_store.clear(target_issue_ref, target_ua_key)
        sync_warn = _try_nonfatal_sync(forge, target_issue_ref, owner, write_log=wl_store)
        out_fail: dict[str, Any] = {
            "status": res["status"],
            "merged": False,
            "unit": target_unit_id,
            "attempt": target_attempt,
            "pr": target_pr_id,
            "reason": reason,
            "detail": detail,
            "key": res["key"],
            "url": res["url"],
        }
        if sync_warn:
            out_fail["sync_warning"] = sync_warn
        print(json.dumps(out_fail, ensure_ascii=False))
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
        required_ancestor_sha: str,
        open_is_no_effect_failure: bool = False,
    ) -> int:
        """B2 locked read-back loop: unified verification for immediate merge, pending re-entry, and uncertain outcomes."""
        reread: dict[str, Any] | None = None
        reread_err: str | None = None
        try:
            forge.refresh()
            reread = forge.get_pr(target_issue_ref, target_ua_key, repo=repo, pr_id=pr_id)
        except ForgeError as exc:
            reread_err = str(exc)

        def _persist_pending_and_return(
            pending_status: str,
            detail: str,
            *,
            err_prefix: str,
            recovery: str,
        ) -> int:
            try:
                pending_store.save(
                    target_issue_ref,
                    target_ua_key,
                    unit=target_unit_id,
                    attempt=target_attempt,
                    repo=repo,
                    pr_id=pr_id,
                    expected_head=expected_head,
                    expected_base_branch=expected_base,
                    status=pending_status,
                    preserve_dual_parent=bool(required_ancestor_sha),
                    required_ancestor_sha=required_ancestor_sha,
                    detail=detail,
                )
            except OSError as exc:
                raise CommitStageError(
                    f"{err_prefix}（{pr_id}）：{exc}。补救路径：{recovery}",
                    exit_code=4,
                    stage="B",
                    issue_ref=target_issue_ref,
                    recovery=recovery,
                    details={"pr": pr_id, "merge_status": pending_status},
                    cause=exc,
                ) from exc
            print(
                json.dumps(
                    {
                        "status": "待确认",
                        "merged": False,
                        "pending": True,
                        "unit": target_unit_id,
                        "attempt": target_attempt,
                        "pr": pr_id,
                        "merge_status": pending_status,
                        "detail": detail,
                    },
                    ensure_ascii=False,
                )
            )
            return 3

        if isinstance(reread, dict) and not reread.get("error"):
            r_state = str(reread.get("state") or "")
            r_merged = bool(reread.get("merged"))
            r_head = str(reread.get("head") or "")
            r_base = str(reread.get("base_branch") or "")
            if r_state == "merged" and r_merged:
                if r_head == expected_head and _base_branch_matches(forge, r_base, expected_base):
                    issue_for_check = forge.get_issue(target_issue_ref)
                    folded_for_check, dup_cids = _resolve_hydration_fold(
                        issue_for_check, owner, forge=forge, write_log=wl_store
                    )
                    require_issue_has_intake(target_issue_ref, folded_for_check, action_label="结算待决合并")
                    att_for_check = (folded_for_check.unit_attempts.get(target_unit_id) or {}).get(target_attempt)
                    exp_branch_check = str((att_for_check.brief or {}).get("branch") or "") if att_for_check else ""
                    if not exp_branch_check:
                        lr_chk, _, _ = compute_branch_lineage(folded_for_check, target_unit_id, target_attempt)
                        exp_branch_check = default_work_branch(issue_for_check, target_unit_id, lr_chk)
                    own_reread = verify_pr_ownership(
                        reread,
                        issue=issue_for_check,
                        issue_ref=target_issue_ref,
                        folded=folded_for_check,
                        unit_id=target_unit_id,
                        attempt=target_attempt,
                        expected_repo=repo,
                        expected_head_branch=exp_branch_check or None,
                        expected_base_branch=expected_base,
                        require_exact_head=True,
                        expected_head=expected_head,
                    )
                    if not own_reread.ok:
                        return _persist_pending_and_return(
                            "merged_drift",
                            f"{pr_id} 待决回读归属核验失败：{own_reread.reason}",
                            err_prefix="阶段 B 待决合并归属漂移记录持久化失败",
                            recovery=f"请核查平台 PR {pr_id} 归属并按提示补齐溯源标记后重跑 `loop merge --action {args.action}`",
                        )
                    if required_ancestor_sha:
                        checks = [required_ancestor_sha]
                        if _resolve_target_platform(forge, config, repo) == "gitlab":
                            squashed = reread.get("squash") is True or bool(reread.get("squash_commit_sha"))
                            landed = reread.get("merge_commit_sha") or expected_head
                            checks.append("" if squashed else landed)
                        for sha in checks:
                            try:
                                proof = forge.inspect_unmerged_default_branch_ancestor(
                                    repo, head_sha=sha, base_branch=expected_base,
                                    upstream_branches=folded_for_check.upstream_branches(repo),
                                ) if sha else {}
                            except ForgeError:
                                proof = {}
                            if proof.get("head_in_base") is not True:
                                return _persist_pending_and_return(
                                    "ancestor_unverified",
                                    f"{pr_id} 已合并，但未核实 {sha or 'GitLab 非压缩合并提交'} 进入 {expected_base} 祖先链",
                                    err_prefix="合并祖先核验待决记录持久化失败",
                                    recovery=f"核实平台基线后重跑 loop merge --action {args.action}，勿重复合并",
                                )
                    if not getattr(forge, "self_hydrated_prs", False):
                        order_err: str | None = None
                        try:
                            after_cid, unknown_reason = _derive_merge_order(
                                issue_for_check,
                                owner,
                                target_unit_id,
                                target_attempt,
                                target_ua_key,
                                reread,
                                expected_base,
                                voided_ids=folded_for_check.voided_comment_ids | dup_cids,
                                witness=witness_store.load(target_issue_ref, target_ua_key),
                                expected_repo=repo,
                            )
                            if after_cid is None or unknown_reason is not None:
                                order_err = unknown_reason or f"{target_ua_key} 缺少可信合并顺序证据，拿不准就停"
                        except ForgeError as exc:
                            order_err = f"{pr_id} 合并顺序核验读取 issue 失败（拿不准就停）：{exc}"
                        if order_err is not None:
                            return _persist_pending_and_return(
                                "merge_order_unknown",
                                order_err,
                                err_prefix="阶段 B 待决合并顺序不明记录持久化失败",
                                recovery=f"修复本机磁盘/权限后核对平台 PR {pr_id} 合并时间顺序，勿重复合并，再重跑 `loop merge --action {args.action}`",
                            )
                    reread_merged_at = reread.get("merged_at")
                    reread_landed = str(
                        reread.get("landed_sha")
                        or (reread.get("squash_commit_sha") if reread.get("squash") is True else None)
                        or reread.get("squash_commit_sha")
                        or reread.get("merge_commit_sha")
                        or ""
                    ).strip() or None
                    reread_tip = str(
                        reread.get("baseline_tip_sha")
                        or reread.get("merge_commit_sha")
                        or reread.get("squash_commit_sha")
                        or reread_landed
                        or ""
                    ).strip() or None
                    if isinstance(reread_merged_at, str) and reread_merged_at.strip():
                        try:
                            witness_store.update_merged_at(
                                target_issue_ref,
                                target_ua_key,
                                repo=repo,
                                pr_id=pr_id,
                                head=expected_head,
                                base_branch=expected_base,
                                merged_at=reread_merged_at.strip(),
                                landed_sha=reread_landed,
                                baseline_tip_sha=reread_tip,
                            )
                        except OSError as exc:
                            print(
                                f"WARNING: 补写本机合并见证 merged_at 失败（不影响已确认合并）：{exc}",
                                file=sys.stderr,
                            )
                    pending_store.clear(target_issue_ref, target_ua_key)
                    sync_warn = _try_nonfatal_sync(forge, target_issue_ref, owner, write_log=wl_store)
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
                    warnings = reclaim_worktrees(
                        target_issue_ref, write_log=wl_store, brief=f"brief:{target_ua_key}",
                        merged_repo=repo, merged_head=expected_head,
                    )
                    if warnings:
                        out_ok["worktree_warnings"] = warnings
                    print(json.dumps(out_ok, ensure_ascii=False))
                    return 0
                drift_detail = (
                    f"{pr_id} 已合并但锁定四元组不符（head={r_head!r} vs {expected_head!r}, "
                    f"base={r_base!r} vs {expected_base!r}），阻断推进待人工核查"
                )
                return _persist_pending_and_return(
                    "merged_drift",
                    drift_detail,
                    err_prefix="阶段 B 待决合并漂移记录持久化失败",
                    recovery=f"修复本机磁盘/权限后核对平台 PR {pr_id} 状态，勿重复合并，再重跑 `loop merge --action {args.action}`",
                )

            if r_state == "closed" and not r_merged:
                if from_pending:
                    issue_now = hydrate_issue_prs(forge, forge.get_issue(target_issue_ref), owner, write_log=wl_store)
                    report_now = reconcile_issue(
                        issue_now,
                        owner,
                        write_log=wl_store,
                        forge=forge,
                        config=config,
                        check_body=True,
                        check_host=False,
                    )
                    if not report_now.ok:
                        bell_res = _record_reconcile_mismatch_bell(
                            forge,
                            config,
                            target_issue_ref,
                            f"merge:{target_ua_key}",
                            report_now.mismatches,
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
                                    "mismatches": report_now.mismatches,
                                },
                                ensure_ascii=False,
                            )
                        )
                        return 0
                    if report_now.pending_duplicates:
                        commit_pending_duplicates(wl_store, report_now.pending_duplicates, issue_ref=target_issue_ref)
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

            if (
                open_is_no_effect_failure
                and r_state == "open"
                and not reread.get("queued")
                and not reread.get("auto_merge")
            ):
                try:
                    witness_store.clear(target_issue_ref, target_ua_key)
                except OSError:
                    pass
                return _write_merge_failure_for(
                    target_issue_ref,
                    target_unit_id,
                    target_attempt,
                    target_ua_key,
                    pr_id,
                    "其他",
                    f"{pr_id} 执行合并后重读平台未显示已合并",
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

        return _persist_pending_and_return(
            trigger_status,
            pending_detail,
            err_prefix=f"阶段 B 待决合并四元组持久化失败（trigger={trigger_status}）",
            recovery=f"修复本机磁盘/权限后核对平台 PR {pr_id} 状态，勿重复发起合并，再重跑 `loop merge --action {args.action}`",
        )

    with _issue_lock_for(hinted_issue_ref, write_log=wl_store, forge=forge):
        # Fail closed on interior write-log corruption BEFORE pending-merge settlement or any state mutation.
        wl_store.verify_writable()
        forge.refresh()
        pre_raw_issue = forge.get_issue(hinted_issue_ref)
        require_issue_not_takeover_pending(
            pre_raw_issue, owner, issue_ref=hinted_issue_ref, write_log=wl_store, forge=forge, action_label="合并 PR"
        )
        _, pre_folded_gate = hydrate_and_fold_issue(forge, pre_raw_issue, owner, write_log=wl_store)
        require_issue_has_intake(hinted_issue_ref, pre_folded_gate, action_label="合并 PR")
        # Step 0 (B2): Settle persisted pending 4-tuple read-only BEFORE regular open prechecks or new merge_pr
        if hinted_ua_key and "#" in hinted_ua_key:
            pending_rec = pending_store.load(hinted_issue_ref, hinted_ua_key)
            if pending_rec is not None:
                pending_repo = str(pending_rec["repo"])
                _resolve_and_validate_merge_method(
                    forge, config, pending_repo, cli_merge_method,
                    preserve_dual_parent=pending_rec["preserve_dual_parent"],
                )
                raw_u, raw_a = hinted_ua_key.rsplit("#", 1)
                p_unit = str(pending_rec.get("unit") or raw_u)
                p_att = int(pending_rec.get("attempt") or (int(raw_a) if raw_a.isdigit() else 1))
                return _settle_locked_merge_outcome(
                    hinted_issue_ref,
                    p_unit,
                    p_att,
                    hinted_ua_key,
                    repo=pending_repo,
                    pr_id=str(pending_rec["pr_id"]),
                    expected_head=str(pending_rec["expected_head"]),
                    expected_base=str(pending_rec["expected_base_branch"]),
                    trigger_status=str(pending_rec.get("status") or "pending"),
                    trigger_detail=str(pending_rec.get("detail") or ""),
                    from_pending=True,
                    required_ancestor_sha=pending_rec["required_ancestor_sha"],
                )

        st, issue_ref, act = _recheck_action(
            forge, config, args.action, args.issue, host_store=host_store, write_log=wl_store
        )
        if st == "已失效":
            stale_confirm = _check_stale_merge_confirm_invalidated(
                forge, owner, issue_ref, args.action, write_log=wl_store
            )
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
        issue, folded = hydrate_and_fold_issue(forge, forge.get_issue(issue_ref), owner, write_log=wl_store)
        att = (folded.unit_attempts.get(unit_id) or {}).get(attempt)
        if att is None:
            raise ValidationError(f"未找到单元 {ua_key} 的 attempt 记录")

        # Step 1 (B2): Compute target repo & assert expected_base starts with `loop/` (NEVER main/master)
        target_repo = resolve_target_repo(folded, unit_id, att)
        expected_base = resolve_expected_base_branch(issue)
        if not expected_base.startswith("loop/"):
            raise ValidationError(f"期望合并基线分支必须以 loop/ 开头，收到 {expected_base!r}（严禁合并到默认分支）")

        required_ancestor_sha = ""
        repair = is_fix_batch_unit(unit_id)
        if not repair:
            resolved_merge_method = _resolve_and_validate_merge_method(forge, config, target_repo, cli_merge_method)

        report = reconcile_issue(
            issue,
            owner,
            write_log=wl_store,
            forge=forge,
            config=config,
            check_body=True,
            check_host=False,
        )
        if not report.ok:
            bell_res = _record_reconcile_mismatch_bell(
                forge,
                config,
                issue_ref,
                f"merge:{ua_key}",
                report.mismatches,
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
                        "mismatches": report.mismatches,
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
                lineage_round, _, _ = compute_branch_lineage(folded, unit_id, attempt)
                work_branch = (att.brief or {}).get("branch") or default_work_branch(issue, unit_id, lineage_round)
                pr_info = forge.get_pr(issue_ref, ua_key, repo=target_repo, branch=work_branch, base_branch=expected_base)

        def _wait_for_ci(reason: str | None, detail: str) -> bool:
            extra = _ci_wait_details(reason, config, issue, folded, att)
            if extra is None:
                return False
            print(json.dumps({
                "status": "等待CI", "merged": False, "ci_pending": True, "retryable": True,
                "unit": unit_id, "attempt": attempt, "pr": pr_id, "reason": reason, "detail": detail, **extra,
            }, ensure_ascii=False))
            return True

        single_hop_ci_bypassed = False
        fail_reason: str | None = None
        fail_detail = ""
        pr_id = str(pr_info.get("pr") if isinstance(pr_info, dict) and pr_info.get("pr") else f"PR #{ua_key}")
        confirmed_head = ""

        pr_problem = delivery_pr_problem(att, pr_info)
        if isinstance(pr_info, dict) and pr_info.get("ownership_error"):
            raise ValidationError(f"PR 归属核验失败，拒绝合并：{pr_info['ownership_error']}")
        if isinstance(pr_info, dict) and pr_info.get("error"):
            fail_reason = "其他"
            fail_detail = str(pr_info["error"])
        elif not (isinstance(pr_info, dict) and pr_info.get("pr") and pr_info.get("head")):
            fail_reason = "找不到 PR"
            fail_detail = pr_problem or f"平台上找不到 {ua_key} 对应的目标 PR"
        elif pr_problem:
            fail_reason = "PR 状态被改"
            fail_detail = pr_problem
        else:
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
                            "reason": "PR 或提交在确认后变更，请运行 loop next 查看后续动作",
                        },
                        ensure_ascii=False,
                    )
                )
                return 0
            confirmed_head = str(valid_conf["head"])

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
                lineage_round_own, _, _ = compute_branch_lineage(folded, unit_id, attempt)
                expected_branch_own = (
                    str((att.brief or {}).get("branch") or "")
                    or default_work_branch(issue, unit_id, lineage_round_own)
                )
                own = verify_pr_ownership(
                    pr_info,
                    issue=issue,
                    issue_ref=issue_ref,
                    folded=folded,
                    unit_id=unit_id,
                    attempt=attempt,
                    expected_repo=target_repo,
                    expected_head_branch=expected_branch_own or None,
                    expected_base_branch=expected_base,
                    require_exact_head=True,
                    expected_head=confirmed_head,
                )
                if not own.ok:
                    raise ValidationError(f"PR 归属核验失败，拒绝合并：{own.reason}")
                check_test_ancestry(forge, folded, target_repo, expected_base, head=confirmed_head)
                if pr_info.get("conflict") is True:
                    fail_reason = "冲突"
                    fail_detail = str(pr_info.get("detail") or f"{pr_id} 与基线分支存在冲突")

            if fail_reason is None and not has_release_override(folded, unit_id, att):
                if review_limit_exceeded(folded.plan, att):
                    fail_reason = "评审仍有阻塞"
                    fail_detail = f"单元 {ua_key} 评审已到上限仍未通过"
                elif _latest_review_has_blocking(att):
                    fail_reason = "评审仍有阻塞"
                    fail_detail = f"单元 {ua_key} 评审记录存在未结阻塞项或未通过"

            if fail_reason is None:
                ci_ok, ci_reason, ci_detail = forge.check_pr_required_ci(
                    issue_ref, ua_key, repo=target_repo, pr_id=pr_id
                )
                if not ci_ok and ci_reason in {CI_PENDING_REASON, "缺必需的 CI 结果"}:
                    basis_tier = None
                    for idx, plan in folded.plans:
                        if idx <= basis_idx:
                            basis_tier = effective_plan_tier(plan, basis_tier)
                    single_hop_ci_bypassed = _is_single_hop_straight_merge_eligible(
                        folded, unit_id=unit_id, att=att, basis=basis, eff_plan=eff_plan,
                        eff_plan_tier=basis_tier, target_repo=target_repo, config=config,
                    )
                if not ci_ok and not single_hop_ci_bypassed:
                    fail_detail = str(pr_info.get("detail") or ci_detail)
                    if _wait_for_ci(ci_reason, fail_detail):
                        return 3
                    fail_reason = ci_reason

        if repair and fail_reason is None:
            try:
                topology = forge.inspect_unmerged_default_branch_ancestor(
                    target_repo, head_sha=confirmed_head, base_branch=expected_base,
                    upstream_branches=folded.upstream_branches(target_repo),
                )
            except ForgeError:
                topology = {}
            if topology.get("status") == "confirmed":
                required_ancestor_sha = str(topology.get("ancestor_sha") or "")
            if topology.get("status") != "absent" and not is_full_commit_sha(required_ancestor_sha):
                print(json.dumps({"status": "待重试", "merged": False, "retryable": True, "pr": pr_id,
                                  "detail": "主干祖先探测不确定，可能比较截断或平台读取失败，未发起合并"}, ensure_ascii=False))
                return 3
            resolved_merge_method = _resolve_and_validate_merge_method(
                forge, config, target_repo, cli_merge_method, preserve_dual_parent=bool(required_ancestor_sha),
            )

        if report.pending_duplicates:
            commit_pending_duplicates(wl_store, report.pending_duplicates, issue_ref=issue_ref)

        if fail_reason is not None:
            return _write_merge_failure_for(
                issue_ref, unit_id, attempt, ua_key, pr_id, fail_reason, fail_detail
            )

        # Record immutable baseline start anchor ONLY before the first merge into `target_repo`
        # (never overwrite an existing local/trusted remote anchor or backfill legacy repos with prior merges).
        base_sha = str(pr_info.get("base_sha") or "").strip() if isinstance(pr_info, dict) else ""
        if base_sha:
            from .baseline_integrity import BaselineAnchorStore, _iter_hydrated_pr_entries, extract_trusted_remote_anchors

            main_repo_name = str(issue.get("repo") or "")
            repo_has_prior_merge = any(
                str(p.get("repo") or extract_pr_repo(str(p.get("pr") or "")) or main_repo_name) == target_repo
                and (map_key == "merged_prs" or p.get("state") == "merged" or p.get("merged") is True)
                for map_key in ("merged_prs", "prs")
                for raw_p in (issue.get(map_key) or {}).values()
                for p in _iter_hydrated_pr_entries(raw_p)
            )
            trusted_remote_anchors = extract_trusted_remote_anchors(issue, folded)
            if not repo_has_prior_merge and target_repo not in trusted_remote_anchors:
                anchor_store = BaselineAnchorStore(fallback_dir=_resolve_fallback_dir(wl_store, forge=forge))
                try:
                    anchor_sha = anchor_store.get_anchor(issue_ref, target_repo, baseline_branch=expected_base)
                    if anchor_sha is None:
                        anchor_sha, _ = anchor_store.record_anchor_immutable(issue_ref, target_repo, expected_base, base_sha)
                    _sync_labels_and_ledger(
                        forge, issue_ref, owner, write_log=wl_store, anchor_to_publish=(target_repo, anchor_sha)
                    )
                except (ForgeError, CommitStageError, OSError) as exc:
                    print(json.dumps(
                        {
                            "status": "待重试",
                            "merged": False,
                            "unit": unit_id,
                            "attempt": attempt,
                            "pr": pr_id,
                            "detail": f"首合前持久化基线锚点失败（未发送合并请求）：{exc}",
                        },
                        ensure_ascii=False,
                    ))
                    return 3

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
                merge_method=resolved_merge_method,
                preserve_dual_parent=bool(required_ancestor_sha),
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
                required_ancestor_sha=required_ancestor_sha,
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
                        "reason": f"{merge_res.detail or 'PR 或提交已变更'}。请运行 loop next 查看后续动作",
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        if m_status == "failed" and single_hop_ci_bypassed:
            detail = merge_res.detail or ci_detail
            if _wait_for_ci(ci_reason, detail):
                return 3
            return _write_merge_failure_for(issue_ref, unit_id, attempt, ua_key, pr_id, ci_reason, detail)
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
                required_ancestor_sha=required_ancestor_sha,
            )

        # m_status == "merged": persist local causal witness ONLY when merge_pr actually merged (D3.2)
        if m_status == "merged" and merge_res.merged is True:
            confirm_cid = folded.comment_id_by_key.get(valid_conf["key"])
            if isinstance(confirm_cid, int) and not isinstance(confirm_cid, bool) and confirm_cid > 0:
                try:
                    witness_store.save(
                        issue_ref,
                        ua_key,
                        repo=target_repo,
                        pr_id=pr_id,
                        head=confirmed_head,
                        base_branch=expected_base,
                        confirm_cid=confirm_cid,
                        landed_sha=merge_res.landed_sha or None,
                        baseline_tip_sha=merge_res.baseline_tip_sha or merge_res.landed_sha or None,
                        merge_method=merge_res.merge_method or resolved_merge_method or None,
                        confirm_key=str(valid_conf.get("key") or "") or None,
                    )
                except OSError as exc:
                    print(
                        f"WARNING: 本机合并见证落盘失败（不影响已发送合并）：{exc}",
                        file=sys.stderr,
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
            trigger_status="merged",
            trigger_detail=merge_res.detail,
            from_pending=False,
            required_ancestor_sha=required_ancestor_sha,
            open_is_no_effect_failure=True,
        )
