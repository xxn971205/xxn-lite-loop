"""Read-only query and crash-recovery sync CLI commands: `loop sync`, `loop status`, `loop next`."""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from .action_recheck import collect_eval_inputs
from .engine import current_stage_obj, issue_lifecycle, loop_next, loop_status
from .forge import (
    ForgeError,
    ForgeNetworkError,
    ForgeRateLimitError,
    is_owned_loop_issue,
    issue_assignees,
    issue_visible_to_owner,
    readonly_forge_guard,
)
from .pr_hydration import cleanup_obsolete_prs_for_issue, emit_obsolete_pr_warnings
from .schema import ValidationError
from .write_log import WriteLogStore, load_write_log_entries, reconcile_issue_write_log
from .write_ops import (
    CommitStageError,
    _issue_lock_for,
    _require_workdir_ctx,
    _resolve_fallback_dir,
    _resolve_write_log,
    _sync_labels_and_ledger,
    _try_nonfatal_sync_detail,
    fold_issue_for_command,
    hydrate_and_fold_issue,
    require_issue_has_intake,
    require_no_residual_receipt_intents,
)

__all__ = [
    "_issue_eligible_for_sync",
    "cmd_sync",
    "cmd_status",
    "cmd_next",
]


def _issue_eligible_for_sync(
    issue: dict[str, Any],
    owner: str,
    *,
    cleanup_obsolete: bool,
    explicit_issue: bool,
) -> bool:
    """Normal sync uses `issue_visible_to_owner`; explicit `--issue --cleanup-obsolete-prs` also allows
    closed/finished (`loop:已结束`) issues still owned by `owner` so post-close PR cleanup never silently skips."""
    if cleanup_obsolete and explicit_issue:
        return owner in issue_assignees(issue) and "loop" in set(issue.get("labels", []))
    return issue_visible_to_owner(issue, owner)


def cmd_sync(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    owner = config["owner"]
    cleanup_obsolete = bool(getattr(args, "cleanup_obsolete_prs", False))
    explicit_issue = bool(args.issue)
    ctx = _require_workdir_ctx(os.getcwd())
    if cleanup_obsolete:
        if ctx.role != "调度":
            raise ValidationError(f"loop sync --cleanup-obsolete-prs 只能由调度执行，当前目录角色为 {ctx.role!r}（I5）")
    elif ctx.role not in {"搭档", "调度"}:
        raise ValidationError(f"loop sync 只能由搭档或调度执行，当前目录角色为 {ctx.role!r}（I5）")

    if args.issue:
        iss = forge.get_issue(args.issue)
        target_refs = (
            [str(iss.get("ref") or f"{iss['repo']}#{iss['number']}")]
            if _issue_eligible_for_sync(iss, owner, cleanup_obsolete=cleanup_obsolete, explicit_issue=True)
            else []
        )
    else:
        target_refs = [
            str(iss.get("ref") or f"{iss['repo']}#{iss['number']}")
            for iss in forge.list_loop_issues(config.get("repos", []), owner)
        ]

    synced: list[str] = []
    skipped_anomaly: list[dict[str, Any]] = []
    skipped_without_intake: list[str] = []
    logged_duplicates: list[dict[str, Any]] = []
    sync_warnings: list[str] = []
    closed_obsolete_prs: list[dict[str, Any]] = []
    obsolete_pr_close_warnings: list[dict[str, Any]] = []
    for ref in target_refs:
        try:
            with _issue_lock_for(ref, write_log=write_log, forge=forge):
                forge.refresh()
                fresh = forge.get_issue(ref)
                if not _issue_eligible_for_sync(
                    fresh, owner, cleanup_obsolete=cleanup_obsolete, explicit_issue=explicit_issue
                ):
                    continue
                folded_gate = fold_issue_for_command(fresh, owner, write_log=write_log, forge=forge)
                if folded_gate.intake is None:
                    if explicit_issue:
                        require_issue_has_intake(ref, folded_gate, action_label="同步")
                    skipped_without_intake.append(ref)
                    continue
                if cleanup_obsolete:
                    folded = folded_gate
                    c_prs, c_warns = cleanup_obsolete_prs_for_issue(forge, fresh, folded)
                    closed_obsolete_prs.extend(c_prs)
                    obsolete_pr_close_warnings.extend(c_warns)
                    emit_obsolete_pr_warnings(c_warns, label="补偿清理废弃旧 PR 告警")
                    synced.append(ref)
                else:
                    wl_store = _resolve_write_log(write_log, forge=forge)
                    require_no_residual_receipt_intents(
                        fallback_dir=_resolve_fallback_dir(wl_store, forge=forge),
                        issue_ref=ref,
                        write_log=wl_store,
                    )
                    issue_had_local_recovery = False
                    before_cids = set(wl_store.load_issue_entries(ref).keys())
                    reconcile_issue_write_log(fresh, owner, write_log=wl_store, record_duplicates=True)
                    after_entries = wl_store.load_issue_entries(ref)
                    for cid in sorted(set(after_entries.keys()) - before_cids):
                        if after_entries[cid].get("duplicate_delivery") is True:
                            issue_had_local_recovery = True
                            logged_duplicates.append({"issue": ref, "comment_id": cid})
                    if issue_had_local_recovery:
                        warn_msg, sync_status = _try_nonfatal_sync_detail(forge, ref, owner, write_log=wl_store)
                        if warn_msg:
                            sync_warnings.append(warn_msg)
                    else:
                        sync_status = _sync_labels_and_ledger(forge, ref, owner, write_log=wl_store)
                    if sync_status.get("view_sync_skipped_due_to_anomaly"):
                        skipped_anomaly.append({"issue": ref, "reason": str(sync_status.get("reason") or "")})
                    else:
                        synced.append(ref)
        except (TimeoutError, ForgeNetworkError, ForgeRateLimitError, ForgeError) as exc:
            if not (synced or logged_duplicates):
                raise
            is_timeout = isinstance(exc, TimeoutError)
            is_retryable = is_timeout or isinstance(exc, (ForgeNetworkError, ForgeRateLimitError))
            cmd_hint = f"loop sync --issue {ref}" + (" --cleanup-obsolete-prs" if cleanup_obsolete else "")
            details: dict[str, Any] = (
                {"closed_obsolete_prs": closed_obsolete_prs, "obsolete_pr_close_warnings": obsolete_pr_close_warnings}
                if cleanup_obsolete
                else {}
            )
            if logged_duplicates:
                details["logged_duplicates"] = list(logged_duplicates)
            role_hint = "调度" if cleanup_obsolete else "搭档或调度"
            if is_timeout:
                msg = f"sync 已完成 {len(synced)} 个需求（{synced}）后等待需求 {ref} 锁超时：{exc}"
                recovery = f"请由{role_hint}重试 `{cmd_hint}`"
            elif is_retryable:
                msg = f"sync 已完成 {len(synced)} 个需求（{synced}）后在 {ref} 遇到可重试平台错误：{exc}"
                recovery = f"请由{role_hint}重试 `{cmd_hint}`"
            else:
                msg = f"sync 已完成 {len(synced)} 个需求（{synced}）后在 {ref} 遇到不可重试平台错误：{exc}"
                recovery = f"请排查权限或状态后由{role_hint}运行 `{cmd_hint}`"
            raise CommitStageError(
                msg,
                exit_code=3 if is_retryable else 4,
                stage="B",
                issue_ref=ref,
                recovery=recovery,
                details=details,
                cause=exc,
            ) from exc

    out_sync: dict[str, Any] = {"synced": synced}
    if skipped_without_intake:
        out_sync["skipped_without_intake"] = skipped_without_intake
    if skipped_anomaly:
        out_sync["view_sync_skipped_due_to_anomaly"] = True
        out_sync["skipped_due_to_anomaly"] = skipped_anomaly
    if logged_duplicates:
        out_sync["logged_duplicates"] = logged_duplicates
    if sync_warnings:
        out_sync["sync_warning"] = "；".join(sync_warnings)
        out_sync["sync_warnings"] = sync_warnings
    if cleanup_obsolete:
        out_sync["closed_obsolete_prs"] = closed_obsolete_prs
        out_sync["obsolete_pr_close_warnings"] = obsolete_pr_close_warnings
    print(json.dumps(out_sync, ensure_ascii=False))
    return 0


def cmd_status(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
) -> int:
    owner = config["owner"]
    as_json = bool(getattr(args, "json", False))
    include_ended = bool(getattr(args, "include_ended", False))
    wl_store = _resolve_write_log(write_log, forge=forge)
    wl_entries = load_write_log_entries(write_log=wl_store, forge=forge, ignore_corrupt_log=(not as_json))

    with readonly_forge_guard(forge):
        if as_json:
            issues, inflight_by_issue, host_sessions = collect_eval_inputs(
                forge,
                config,
                issue_ref=args.issue,
                include_ended=include_ended,
                allow_ended_explicit=True,
                write_log=wl_store,
                write_log_entries=wl_entries,
                host_store=host_store,
                ignore_corrupt_log=True,
            )
            result = loop_status(
                issues,
                config,
                issue_filter=args.issue,
                host_sessions=host_sessions,
                inflight_by_issue=inflight_by_issue,
                include_ended=include_ended,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        if args.issue:
            iss = forge.get_issue(args.issue)
            visible = is_owned_loop_issue(iss, owner) if include_ended else issue_visible_to_owner(iss, owner)
            issues = [iss] if visible else []
        else:
            issues = forge.list_loop_issues(config.get("repos", []), owner, include_ended=include_ended)
        out = []
        for iss in issues:
            _, folded = hydrate_and_fold_issue(
                forge,
                iss,
                owner,
                write_log=wl_store,
                write_log_entries=wl_entries,
                ignore_corrupt_log=True,
            )
            if folded.intake is None:
                continue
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


def cmd_next(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
) -> int:
    issues, inflight_by_issue, host_sessions = collect_eval_inputs(
        forge,
        config,
        issue_ref=args.issue,
        include_ended=False,
        allow_ended_explicit=False,
        write_log=write_log,
        host_store=host_store,
        ignore_corrupt_log=False,
    )
    result = loop_next(
        issues,
        config,
        issue_filter=args.issue,
        host_sessions=host_sessions,
        inflight_by_issue=inflight_by_issue,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
