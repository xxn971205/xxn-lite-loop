"""Read-only query and crash-recovery sync CLI commands: `loop sync`, `loop status`, `loop next`."""

from __future__ import annotations

import argparse
import json
import os
import sys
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
from .receipt_intent import ReceiptIntentStore, settle_pending_intent, verify_intent_body_integrity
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
    recovered_intents: list[str] = []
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
                if cleanup_obsolete:
                    folded = fold_issue_for_command(fresh, owner, write_log=write_log, forge=forge)
                    c_prs, c_warns = cleanup_obsolete_prs_for_issue(forge, fresh, folded)
                    closed_obsolete_prs.extend(c_prs)
                    obsolete_pr_close_warnings.extend(c_warns)
                    emit_obsolete_pr_warnings(c_warns, label="补偿清理废弃旧 PR 告警")
                    synced.append(ref)
                else:
                    wl_store = _resolve_write_log(write_log, forge=forge)
                    intent_store = ReceiptIntentStore(fallback_dir=_resolve_fallback_dir(wl_store, forge=forge))
                    issue_had_local_recovery = False
                    for intent in intent_store.list_for_issue(ref):
                        if intent.get("aborted_by_stop_trigger") is True:
                            continue
                        fq_brief = str(intent.get("fq_brief") or "")
                        has_design_or_receipt = bool(
                            intent.get("body_updated") is True
                            or any(
                                (k.startswith("design:") or k.startswith("receipt:"))
                                and (intent.get("items") or {}).get(k, {}).get("state") in {"committed", "landed_unlogged"}
                                for k in (intent.get("planned_keys") or [])
                            )
                        )
                        ok_body, body_err = verify_intent_body_integrity(intent, fresh, require_target=has_design_or_receipt)
                        if not ok_body:
                            warn_msg = f"拒绝为在途回执 {fq_brief} 补账或清理意图：{body_err}"
                            print(f"WARNING: {warn_msg}", file=sys.stderr)
                            sync_warnings.append(warn_msg)
                            continue
                        try:
                            sres = settle_pending_intent(
                                forge, wl_store, intent_store, intent, fresh, owner, config, allow_resend=False
                            )
                        except ValidationError as exc:
                            warn_msg = f"拒绝为在途回执 {fq_brief} 补账或清理意图：{exc}"
                            print(f"WARNING: {warn_msg}", file=sys.stderr)
                            sync_warnings.append(warn_msg)
                            continue
                        except OSError as exc:
                            raise CommitStageError(
                                f"sync 结算在途回执补记 write-log.jsonl 失败（{ref}）：{exc}",
                                exit_code=4,
                                stage="B",
                                issue_ref=ref,
                                recovery=f"请修复磁盘后由搭档或调度重试 `loop sync --issue {ref}`",
                                cause=exc,
                            ) from exc
                        fresh = sres.issue
                        if sres.changed:
                            issue_had_local_recovery = True
                        if sres.all_committed:
                            ok_done_body, done_body_err = verify_intent_body_integrity(intent, fresh, require_target=True)
                            if not ok_done_body:
                                warn_msg = f"拒绝清理在途回执 {fq_brief} 意图：{done_body_err}"
                                print(f"WARNING: {warn_msg}", file=sys.stderr)
                                sync_warnings.append(warn_msg)
                                continue
                            intent_store.delete(fq_brief)
                            issue_had_local_recovery = True
                            if fq_brief not in recovered_intents:
                                recovered_intents.append(fq_brief)
                        elif sres.changed and fq_brief not in recovered_intents:
                            recovered_intents.append(fq_brief)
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
            if not (synced or recovered_intents or logged_duplicates):
                raise
            is_timeout = isinstance(exc, TimeoutError)
            is_retryable = is_timeout or isinstance(exc, (ForgeNetworkError, ForgeRateLimitError))
            cmd_hint = f"loop sync --issue {ref}" + (" --cleanup-obsolete-prs" if cleanup_obsolete else "")
            details: dict[str, Any] = (
                {"closed_obsolete_prs": closed_obsolete_prs, "obsolete_pr_close_warnings": obsolete_pr_close_warnings}
                if cleanup_obsolete
                else {}
            )
            if recovered_intents:
                details["recovered_intents"] = list(recovered_intents)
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
    if skipped_anomaly:
        out_sync["view_sync_skipped_due_to_anomaly"] = True
        out_sync["skipped_due_to_anomaly"] = skipped_anomaly
    if recovered_intents:
        out_sync["recovered_intents"] = recovered_intents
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
    from .host_sessions import require_full_scheduling_host_store

    require_full_scheduling_host_store(host_store if host_store is not None else forge, command="next")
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
