from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import os
from typing import Any

from .baseline_integrity import collect_issue_anchors
from .config_schema import validate_repos_config_flags
from .engine import _unresolved_reconcile_bell, design_reconfirm_needed, is_merge_unit, is_unit_done
from .engine.policies import prior_landed_repairs
from .engine.state import FoldedIssue
from .forge import Forge, ForgeError
from .forge_test_merge import PushUnverified, TestMergeConflict
from .paths import is_fix_batch_unit
from .pr_hydration import resolve_expected_base_branch, resolve_target_repo
from .redact_vocab import outbound_guard
from .reconcile import reconcile_issue
from .record_validate import resolve_plan_tracks
from .schema import ValidationError
from .write_log import WriteLogStore
from .write_ops import (
    CommitStageError, _issue_lock_for, _require_management_ctx, _resolve_fallback_dir, _resolve_write_log,
    hydrate_and_fold_issue, require_issue_has_intake, require_issue_not_takeover_pending, require_issue_owner,
)


def _targets(folded: FoldedIssue, config: dict[str, Any], selected: str | None) -> list[tuple[str, str, bool]]:
    plan = folded.plan
    if not plan or folded.corrupted or folded.reconcile_patrols or _unresolved_reconcile_bell(folded):
        raise ValidationError("缺少有效路线或存在未解决的台账异常")
    if folded.merge_evidence_errors or design_reconfirm_needed(folded):
        raise ValidationError("存在合并证据异常或设计待重新确认")
    repos = folded.plan_repos(plan)
    resolve_plan_tracks(plan, repos, config.get("repos_config", {}))
    units = [stage["id"] for stage in plan["stages"] if is_merge_unit(stage["id"])]
    units.extend(uid for uid in folded.unit_attempts if is_fix_batch_unit(uid) and folded.effective_latest_attempt(uid))
    deliveries: dict[str, None] = {}
    for uid in units:
        if not is_unit_done(folded, uid):
            raise ValidationError(f"交付或修复单元 {uid} 尚未完成并合进基线")
        repo = resolve_target_repo(folded, uid, folded.effective_latest_attempt(uid))
        deliveries[repo.casefold()] = None
    for uid, att in prior_landed_repairs(folded):
        deliveries[resolve_target_repo(folded, uid, att).casefold()] = None

    keys = [selected.casefold()] if selected is not None else dict.fromkeys([*deliveries, *repos])
    targets = []
    for key in keys:
        if key not in repos:
            raise ValidationError(f"{key} 不是路线参与仓")
        repo = repos[key]
        branch = folded.repo_track(repo).get("test_branch")
        if branch:
            targets.append((repo, branch, key in deliveries))
    if not targets:
        raise ValidationError("所选范围未绑定 test_branch")
    return targets


def merge_test_batch(
    forge: Forge, issue_ref: str, source_branch: str, targets: list[tuple[str, str, str | None]], selected: str | None,
) -> tuple[int, dict[str, Any]]:
    completed = []
    results = []
    with ExitStack() as stack:
        try:
            pushes = {}
            for repo, branch, source in targets:
                if source:
                    pushes[repo] = stack.enter_context(forge.merge_branch_to_test(
                        repo, source_branch=source_branch, test_branch=branch, expected_source_sha=source,
                    ))
            for repo, branch, source in targets:
                row = {"repo": repo, "test_branch": branch, "status": "skipped_no_baseline"}
                if source:
                    sha = pushes[repo]()
                    row.update(source_sha=source, status="already_up_to_date")
                    if sha:
                        completed.append(repo)
                        row.update(status="merged", merge_sha=sha)
                results.append(row)
        except (ForgeError, OSError, ValueError) as exc:
            details = {"failed_repo": repo, "test_branch": branch, "completed_repos": completed,
                       "conflict_files": exc.files if isinstance(exc, TestMergeConflict) else []}
            if completed or isinstance(exc, PushUnverified) or getattr(exc, "retryable", False):
                recovery = f"loop merge --to-test --issue {issue_ref}" + (f" --repo {selected}" if selected else "")
                raise CommitStageError(
                    f"{repo} 合入 {branch} 失败：{exc}", stage="B", issue_ref=issue_ref,
                    exit_code=4 if completed or isinstance(exc, PushUnverified) else 3,
                    details=details, recovery=recovery + " --json", cause=exc,
                ) from exc
            return 1, {"status": "拒绝", "error": str(exc), **details}
    return 0, {"issue": issue_ref, "source_branch": source_branch, "results": results}


def cmd_merge_to_test(args: argparse.Namespace, forge: Forge, config: dict[str, Any], *, write_log: WriteLogStore | None) -> int:
    if args.mainline or args.update_branch or any(v is not None for v in (args.action, args.pr, args.merge_method)):
        raise ValidationError("--to-test 与 --action、--mainline、--update-branch、--pr、--merge-method 互斥")
    ref = (args.issue or "").strip()
    if not ref:
        raise ValidationError("loop merge --to-test 必须指定 --issue <仓#号>")
    label = "loop merge --to-test"
    ctx, _ = _require_management_ctx(os.getcwd(), config=config, command="merge", variant="to-test", action_label=label)
    if ctx.role not in {"调度", "搭档"}:
        raise ValidationError(f"{label} 仅允许调度或搭档执行（I5）")
    validate_repos_config_flags(config)
    owner = require_issue_owner(config, ref, forge)
    log = _resolve_write_log(write_log, forge=forge)
    with _issue_lock_for(ref, write_log=log, forge=forge):
        forge.refresh()
        raw = forge.get_issue(ref)
        require_issue_not_takeover_pending(raw, owner, issue_ref=ref, write_log=log, forge=forge, action_label=label)
        issue, folded = hydrate_and_fold_issue(forge, raw, owner, write_log=log)
        require_issue_has_intake(ref, folded, action_label=label)
        base = resolve_expected_base_branch(issue)
        anchors = collect_issue_anchors(issue, folded, fallback_dir=_resolve_fallback_dir(log, forge=forge))
        targets = []
        for repo, branch, required in _targets(folded, config, args.repo):
            outbound_guard(config, repo).check({"source_branch": base, "target_branch": branch})
            source = forge.get_branch_head(repo, base)
            if not source and required:
                raise ValidationError(f"{repo} 缺少远端需求基线 {base}")
            if source and not required and repo not in anchors:
                start = folded.repo_track(repo)["base_branch"]
                proof = forge.inspect_unmerged_default_branch_ancestor(
                    repo, head_sha=source, base_branch=start, upstream_branches=(start,),
                )
                if not proof.get("head_in_base"):
                    raise ValidationError(f"{repo} 无交付单元，无法确认未建锚点的基线来自 {start}")
            targets.append((repo, branch, source))
        report = reconcile_issue(issue, owner, write_log=log, forge=forge, config=config,
                                 check_body=True, check_baseline=True, check_host=False)
        if not report.ok or report.checks.get("baseline_commits") != "pass":
            raise ValidationError(f"测试合入前对账或基线校验失败：{report.mismatches}")
        rc, payload = merge_test_batch(forge, ref, base, targets, args.repo)
        print(json.dumps(payload, ensure_ascii=False))
        return rc
