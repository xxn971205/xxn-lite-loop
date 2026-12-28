"""Read-only query and crash-recovery sync CLI commands: `loop sync`, `loop status`, `loop next`."""

from __future__ import annotations

import argparse
import json
import os
import sys
from functools import partial
from typing import Any

from .config_schema import _unique_config_repos, resolve_issue_owner
from .redact_vocab import outbound_guard
from .repo_scope import resolve_repo_scope
from .action_recheck import RepoReadFaults, _bound_owner_forge, collect_eval_inputs_with_faults, query_trusted_host_snapshot
from .commit_errors import format_takeover_recovery_guidance
from .engine import FoldedIssue, current_stage_obj, fold_issue, issue_lifecycle, loop_next, loop_status
from .forge import (
    ForgeError,
    ForgeNetworkError,
    ForgeRateLimitError,
    is_owned_loop_issue,
    issue_assignees,
    issue_visible_to_owner,
    now_iso,
    readonly_forge_guard,
)
from .forge_http import run_readonly_bounded
from .host_sessions import FileHostSessionStore
from .http_etag_cache import readonly_etag_cache_scope
from .pr_hydration import cleanup_obsolete_prs_for_issue, emit_obsolete_pr_warnings, hydrate_issue_prs
from .schema import (
    CorruptedRecord,
    ValidationError,
    check_record_role_authorization,
    is_valid_pid,
    parse_comment_record,
    validate_record_core_schema,
    validate_unit_brief_refs,
)
from .telemetry_metrics import compute_issue_telemetry
from .wakeup import build_wakeup_signals
from .write_log import (
    WriteLogStore,
    _analyze_issue_write_log_entries,
    canonicalize_issue_ref,
    comment_semantic_hash,
    content_digest,
    derive_write_log_inflight,
    exact_brief_key_matches,
    find_verified_duplicate_cids,
    index_issue_entries,
    is_issue_takeover_pending,
    is_takeover_void_entry,
    iter_issue_entries,
    load_write_log_entries,
    reconcile_issue_write_log,
    resolve_trusted_voided_ids,
)
from .write_ops import (
    CommitStageError,
    _issue_lock_for,
    _require_management_ctx,
    _require_workdir_ctx,
    _resolve_fallback_dir,
    _resolve_write_log,
    _sync_labels_and_ledger,
    fold_issue_for_command,
    hydrate_and_fold_issue,
    require_issue_has_intake,
    require_issue_owner,
    require_issue_not_takeover_pending,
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


def _format_adopt_void_guidance(issue_ref: str, cids: list[int], *, has_intake: bool) -> str:
    return format_takeover_recovery_guidance(issue_ref, cids, has_intake=has_intake)


def _run_adopt_log(
    issue_arg: str,
    forge: Any,
    config: dict[str, Any],
    *,
    cwd: str | None = None,
    write_log: WriteLogStore | None = None,
) -> int:
    """Atomic cold-machine write-log adoption for one issue under `issue_lock` -> `write_session()` (Ruling D1.2-D1.6)."""
    owner = require_issue_owner(config, issue_arg, forge)
    wl_store = _resolve_write_log(write_log, forge=forge)
    lock_ref = canonicalize_issue_ref(issue_arg)

    with _issue_lock_for(lock_ref, write_log=wl_store, forge=forge):
        with wl_store.write_session():
            forge.refresh()
            fresh = forge.get_issue(lock_ref)
            canonical_ref = canonicalize_issue_ref(str(fresh.get("ref") or f"{fresh['repo']}#{fresh['number']}"))
            if not is_owned_loop_issue(fresh, owner):
                raise ValidationError(
                    f"需求 {canonical_ref} 未同时具备 `loop` 标签与负责人 {owner!r}，拒绝执行 --adopt-log"
                )
            if "loop:已结束" in (fresh.get("labels") or []):
                raise ValidationError(f"需求 {canonical_ref} 已结束（loop:已结束），无需执行 --adopt-log")

            require_no_residual_receipt_intents(
                fallback_dir=_resolve_fallback_dir(wl_store, forge=forge),
                issue_ref=canonical_ref,
                write_log=wl_store,
            )

            all_entries = wl_store.load_all_entries()
            issue_entries_list = list(iter_issue_entries(canonical_ref, all_entries))
            issue_logged = index_issue_entries(canonical_ref, all_entries)
            non_tv_entries = [e for e in issue_entries_list if not is_takeover_void_entry(e)]

            if non_tv_entries:
                cur_analysis = _analyze_issue_write_log_entries(fresh, owner, issue_logged)
                cur_inflight = derive_write_log_inflight(
                    fresh, owner, issue_entries_list, voided_ids=cur_analysis.trusted_voided_ids
                )
                cur_dups = find_verified_duplicate_cids(
                    fresh, owner, issue_entries_list, voided_ids=cur_analysis.trusted_voided_ids
                )
                hydrated_cur = hydrate_issue_prs(
                    forge,
                    fresh,
                    owner,
                    write_log=wl_store,
                    verified_dup_cids=cur_dups,
                    untrusted_void_cids=cur_analysis.untrusted_void_cids,
                )
                cur_exclude = cur_inflight.partial_cids | cur_dups | cur_analysis.untrusted_void_cids
                cur_folded = fold_issue(
                    hydrated_cur,
                    owner,
                    exclude_comment_ids=cur_exclude or None,
                    write_log_entries=issue_entries_list,
                )
                if (
                    not cur_analysis.mismatches
                    and not cur_analysis.untrusted_void_cids
                    and not cur_analysis.pending_duplicates
                    and not cur_folded.corrupted
                ):
                    print(
                        json.dumps(
                            {
                                "status": "已存在",
                                "issue": canonical_ref,
                                "adopted": 0,
                                "adopted_comment_ids": [],
                                "total_issue_entries": len(issue_entries_list),
                                "wakeup": build_wakeup_signals(
                                    config=config,
                                    cwd=cwd,
                                    scheduler_needed=True,
                                    scheduler_reason="本机写入日志已完成接管，可按需补唤醒调度与巡检",
                                    issue_ref=canonical_ref,
                                    record_key="adopt-log",
                                ),
                            },
                            ensure_ascii=False,
                        )
                    )
                    return 0
                raise ValidationError(
                    f"需求 {canonical_ref} 已有本机写入日志但对账不符或存在未处理异常，禁止用 --adopt-log 覆盖或洗白；"
                    "请排查平台改动，或从旧机 write-log.jsonl 整体拷入该需求的全部条目"
                )

            cold_folded_gate = fold_issue_for_command(
                fresh, owner, write_log=wl_store, forge=forge, write_log_entries=all_entries
            )
            has_valid_intake = cold_folded_gate.intake is not None

            cold_voided_ids, _ = resolve_trusted_voided_ids(fresh, owner, None, require_logged=False)

            comments_by_cid = {
                int(c["id"]): c
                for c in fresh.get("comments", [])
                if isinstance(c.get("id"), int) and not isinstance(c.get("id"), bool)
            }
            for tv_entry in issue_entries_list:
                if not is_takeover_void_entry(tv_entry):
                    continue
                tv_cid = tv_entry.get("comment_id")
                if not isinstance(tv_cid, int) or isinstance(tv_cid, bool):
                    raise ValidationError(
                        f"需求 {canonical_ref} 本机存在异常 takeover_void 日志条目（缺少合法 comment_id），拒绝接管"
                    )
                tv_comment = comments_by_cid.get(tv_cid)
                if tv_comment is None:
                    raise ValidationError(
                        f"需求 {canonical_ref} 本机已记录的 takeover_void 评论 #{tv_cid} 在平台上已删除，"
                        "原评论无法恢复，已停止接管，请交用户处理"
                    )
                if (
                    tv_comment.get("author") != owner
                    or tv_entry.get("digest") != content_digest(str(tv_comment.get("body", "")))
                ):
                    raise ValidationError(
                        f"需求 {canonical_ref} 本机已记录的 takeover_void 评论 #{tv_cid} 在平台上内容不符或被篡改，拒绝接管；"
                        f"请由用户本人在平台按编辑历史把评论 #{tv_cid} 恢复为原文，再重跑 `loop sync --adopt-log --issue {canonical_ref}`"
                    )
                if tv_cid not in cold_voided_ids:
                    tv_parsed = parse_comment_record(tv_comment)
                    if (
                        not isinstance(tv_parsed, dict)
                        or tv_parsed.get("kind") != "void"
                        or tv_entry.get("kind") != "void"
                        or tv_entry.get("key") != tv_parsed.get("key")
                    ):
                        raise ValidationError(
                            f"需求 {canonical_ref} 本机已记录的 takeover_void 评论 #{tv_cid} 与平台记录不符，拒绝接管；"
                            f"请由用户本人在平台按编辑历史把评论 #{tv_cid} 恢复为原文，再重跑 `loop sync --adopt-log --issue {canonical_ref}`"
                        )

            malformed_cids: list[int] = []
            active_items: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
            for comment in sorted(
                (c for c in fresh.get("comments", []) if isinstance(c.get("id"), int) and not isinstance(c.get("id"), bool)),
                key=lambda c: int(c["id"]),
            ):
                if comment.get("author") != owner:
                    continue
                cid = int(comment["id"])
                if cid in cold_voided_ids:
                    continue
                parsed = parse_comment_record(comment)
                if parsed is None:
                    continue
                if isinstance(parsed, CorruptedRecord):
                    malformed_cids.append(cid)
                    continue
                if parsed.get("kind") == "ledger":
                    continue
                active_items.append((cid, comment, parsed))

            if not active_items and not malformed_cids:
                raise ValidationError(
                    f"需求 {canonical_ref} 平台上没有可接管的本负责人 Loop 记录，无需接管；"
                    f"请由搭档直接执行 loop record intake --issue {canonical_ref} 登记需求"
                )

            if malformed_cids:
                raise ValidationError(
                    f"需求 {canonical_ref} 存在未作废坏记录评论 {malformed_cids}，拒绝接管；"
                    + _format_adopt_void_guidance(canonical_ref, malformed_cids, has_intake=has_valid_intake)
                )

            # Pre-construction explicit duplicate-key gate (Ruling D1.4: rejects duplicate review/sub-comments without old-log proof)
            cids_by_key: dict[str, list[int]] = {}
            for cid, _, rec in active_items:
                rec_key = rec.get("key")
                if not isinstance(rec_key, str) or not rec_key:
                    malformed_cids.append(cid)
                    continue
                cids_by_key.setdefault(rec_key, []).append(cid)
            if malformed_cids:
                raise ValidationError(
                    f"需求 {canonical_ref} 存在缺少合法 key 的评论 {malformed_cids}，拒绝接管；"
                    + _format_adopt_void_guidance(canonical_ref, malformed_cids, has_intake=has_valid_intake)
                )
            dup_keys = {k: cids for k, cids in cids_by_key.items() if len(cids) > 1}
            if dup_keys:
                dup_cids = [cid for cids in dup_keys.values() for cid in cids[1:]]
                detail = "；".join(f"{k}: {cids}" for k, cids in sorted(dup_keys.items()))
                raise ValidationError(
                    f"需求 {canonical_ref} 存在未作废的重复记录键（缺少旧机日志证明，可能为回执前重复投递）：{detail}；"
                    + _format_adopt_void_guidance(canonical_ref, dup_cids, has_intake=has_valid_intake)
                )

            active_briefs: dict[tuple[str, int], int] = {}
            for cid, _, rec in active_items:
                unit = str(rec.get("stage") or "")
                attempt = rec.get("attempt")
                if (
                    rec.get("kind") == "brief"
                    and rec.get("by") == "调度"
                    and unit
                    and type(attempt) is int
                    and attempt >= 1
                    and rec.get("key") == f"brief:{unit}#{attempt}"
                ):
                    active_briefs.setdefault((unit, attempt), cid)

            existing_tv_by_cid: dict[int, dict[str, Any]] = {}
            for cid, comment, rec in active_items:
                prev = issue_logged.get(cid)
                if (
                    prev is not None
                    and is_takeover_void_entry(prev)
                    and rec.get("kind") == "void"
                    and prev.get("kind") == "void"
                    and prev.get("key") == rec.get("key")
                    and prev.get("digest") == content_digest(str(comment.get("body", "")))
                ):
                    existing_tv_by_cid[cid] = prev

            # Keep valid existing `takeover_void` entries in place whenever at least one other active comment
            # will be adopted as a non-`takeover_void` entry; if ALL active comments are `takeover_void`,
            # promote them to adopted entries so the issue leaves `takeover_pending` cleanly.
            keep_issue_comment_ids: set[int] = (
                set(existing_tv_by_cid.keys())
                if len(existing_tv_by_cid) < len(active_items)
                else set()
            )

            active_by_key = {rec["key"]: rec for _, _, rec in active_items}
            active_briefs_by_key = {f"brief:{u}#{a}": True for (u, a) in active_briefs}
            now_ts = now_iso()
            new_entries: list[dict[str, Any]] = []
            for cid, comment, rec in active_items:
                if cid in keep_issue_comment_ids:
                    continue
                schema_err = validate_record_core_schema(rec, strict=True)
                if schema_err:
                    raise ValidationError(
                        f"需求 {canonical_ref} 的评论 #{cid}（{rec['key']}）未通过记录结构校验：{schema_err}；"
                        + _format_adopt_void_guidance(canonical_ref, [cid], has_intake=has_valid_intake)
                    )
                brief_ref_err = validate_unit_brief_refs(rec, canonical_ref, active_briefs_by_key)
                if brief_ref_err:
                    raise ValidationError(
                        f"需求 {canonical_ref} 的评论 #{cid}（{rec['key']}）简报引用非法：{brief_ref_err}；"
                        + _format_adopt_void_guidance(canonical_ref, [cid], has_intake=has_valid_intake)
                    )
                entry: dict[str, Any] = {
                    "issue": canonical_ref,
                    "comment_id": cid,
                    "key": rec["key"],
                    "kind": rec["kind"],
                    "digest": content_digest(str(comment.get("body", ""))),
                    "adopted": True,
                    "at": now_ts,
                }
                if rec.get("by") in {"阶段", "修复"} and rec.get("kind") in {"design", "review", "problem"}:
                    role_err = check_record_role_authorization(rec, active_by_key)
                    if role_err or (rec.get("kind") == "problem" and not is_valid_pid(rec.get("pid"))):
                        err_detail = role_err or f"problem 缺少合法 pid: {rec.get('pid')!r}"
                        raise ValidationError(
                            f"需求 {canonical_ref} 的子评论 #{cid}（{rec['key']}）未通过权限或格式校验：{err_detail}；"
                            + _format_adopt_void_guidance(canonical_ref, [cid], has_intake=has_valid_intake)
                        )
                    unit = str(rec.get("stage") or "")
                    attempt = rec.get("attempt")
                    local_bkey = f"brief:{unit}#{attempt}" if (unit and type(attempt) is int and attempt >= 1) else ""
                    brief_cid = active_briefs.get((unit, attempt)) if local_bkey else None
                    refs = rec.get("refs") or []
                    has_brief_ref = (
                        bool(local_bkey)
                        and isinstance(refs, list)
                        and any(exact_brief_key_matches(r, canonical_ref, local_bkey) for r in refs)
                    )
                    if not local_bkey or brief_cid is None or brief_cid >= cid or not has_brief_ref:
                        raise ValidationError(
                            f"需求 {canonical_ref} 的子评论 #{cid}（{rec['key']}）缺少有效前置简报或 refs 未指向 {local_bkey or 'brief'}，"
                            "无法重建 brief_key；"
                            + _format_adopt_void_guidance(canonical_ref, [cid], has_intake=has_valid_intake)
                        )
                    sem_hash = comment_semantic_hash(comment)
                    if not sem_hash:
                        raise ValidationError(
                            f"需求 {canonical_ref} 的子评论 #{cid}（{rec['key']}）无法计算 semantic_hash，拒绝接管；"
                            + _format_adopt_void_guidance(canonical_ref, [cid], has_intake=has_valid_intake)
                        )
                    entry["brief_key"] = f"{canonical_ref}:{local_bkey}"
                    entry["semantic_hash"] = sem_hash
                new_entries.append(entry)

            # Three mandatory pre-commit in-memory rehearsals (Ruling D1.4)
            candidate_issue_entries = [
                existing_tv_by_cid[cid] for cid in sorted(keep_issue_comment_ids)
            ] + new_entries
            candidate_logged = index_issue_entries(canonical_ref, candidate_issue_entries)

            # 1) Strict require_logged=True reconciliation: 0 mismatches, not takeover_pending
            sim_analysis = _analyze_issue_write_log_entries(fresh, owner, candidate_logged)
            if sim_analysis.takeover_pending or sim_analysis.mismatches or sim_analysis.untrusted_void_cids:
                bad_cids = [
                    int(m["comment_id"])
                    for m in sim_analysis.mismatches
                    if isinstance(m.get("comment_id"), int) and not isinstance(m.get("comment_id"), bool)
                ] + sorted(sim_analysis.untrusted_void_cids)
                guidance = _format_adopt_void_guidance(canonical_ref, bad_cids, has_intake=has_valid_intake)
                raise ValidationError(
                    f"接管提交前预演失败（严格对账未通过）：{sim_analysis.mismatches or sorted(sim_analysis.untrusted_void_cids)}；{guidance}"
                )

            # 2) Folded corrupted MUST be strictly 0 (Ruling D1.4)
            sim_inflight = derive_write_log_inflight(
                fresh, owner, candidate_issue_entries, voided_ids=sim_analysis.trusted_voided_ids
            )
            sim_dups = find_verified_duplicate_cids(
                fresh, owner, candidate_issue_entries, voided_ids=sim_analysis.trusted_voided_ids
            )
            hydrated_sim = hydrate_issue_prs(
                forge,
                fresh,
                owner,
                write_log=wl_store,
                verified_dup_cids=sim_dups,
                untrusted_void_cids=sim_analysis.untrusted_void_cids,
            )
            sim_exclude = sim_inflight.partial_cids | sim_dups | sim_analysis.untrusted_void_cids
            sim_folded = fold_issue(
                hydrated_sim,
                owner,
                exclude_comment_ids=sim_exclude or None,
                write_log_entries=candidate_issue_entries,
            )
            if sim_folded.corrupted:
                bad_cids = [int(c.comment_id) for c in sim_folded.corrupted]
                detail = "；".join(f"#{c.comment_id}({c.error})" for c in sim_folded.corrupted)
                raise ValidationError(
                    f"接管提交前预演失败（折叠后存在 {len(sim_folded.corrupted)} 条未作废坏记录）：{detail}；"
                    + _format_adopt_void_guidance(canonical_ref, bad_cids, has_intake=has_valid_intake)
                )

            # 3) Effective void set MUST match cold-machine void set
            if sim_analysis.trusted_voided_ids != cold_voided_ids:
                raise ValidationError(
                    f"接管提交前预演失败（有效作废集合与冷机不一致：pre={sorted(cold_voided_ids)}, post={sorted(sim_analysis.trusted_voided_ids)}）；"
                    + _format_adopt_void_guidance(canonical_ref, [], has_intake=has_valid_intake)
                )

            try:
                adopted_entries = wl_store.atomic_adopt_issue_entries(
                    canonical_ref,
                    new_entries,
                    keep_issue_comment_ids=keep_issue_comment_ids,
                )
            except OSError as exc:
                recovery = f"关闭占用进程或修复磁盘权限后重试 `loop sync --adopt-log --issue {canonical_ref}`"
                raise CommitStageError(
                    f"阶段 B 原子替换 write-log.jsonl 失败（原文件未变）：{exc}。补救路径：{recovery}",
                    exit_code=3,
                    stage="B",
                    issue_ref=canonical_ref,
                    recovery=recovery,
                    cause=exc,
                ) from exc

    out_adopt: dict[str, Any] = {
        "status": "新记",
        "issue": canonical_ref,
        "adopted": len(adopted_entries),
        "adopted_comment_ids": [int(e["comment_id"]) for e in adopted_entries],
        "kept_takeover_void_ids": sorted(keep_issue_comment_ids),
        "total_issue_entries": len(keep_issue_comment_ids) + len(adopted_entries),
        "wakeup": build_wakeup_signals(
            config=config,
            cwd=cwd,
            scheduler_needed=True,
            scheduler_reason="已完成冷机写入日志接管，需推进调度与巡检",
            issue_ref=canonical_ref,
            record_key="adopt-log",
        ),
    }
    print(json.dumps(out_adopt, ensure_ascii=False))
    return 0


def cmd_sync(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    cleanup_obsolete = bool(getattr(args, "cleanup_obsolete_prs", False))
    adopt_log = bool(getattr(args, "adopt_log", False))
    explicit_issue = bool(args.issue)
    if adopt_log and cleanup_obsolete:
        raise ValidationError("loop sync --adopt-log 与 --cleanup-obsolete-prs 互斥，禁止同时指定")
    cwd = os.getcwd()
    ctx, _ = _require_management_ctx(
        cwd,
        config=config,
        command="sync",
        cleanup_obsolete_prs=cleanup_obsolete,
        adopt_log=adopt_log,
        action_label="loop sync",
    )
    if adopt_log:
        if ctx.role != "搭档":
            raise ValidationError(f"loop sync --adopt-log 只能由搭档执行，当前目录角色为 {ctx.role!r}（I5）")
        if not explicit_issue:
            raise ValidationError("loop sync --adopt-log 必须显式指定 --issue <仓#号>，禁止批量接管")
        return _run_adopt_log(str(args.issue), forge, config, cwd=cwd, write_log=write_log)
    if cleanup_obsolete:
        if ctx.role != "调度":
            raise ValidationError(f"loop sync --cleanup-obsolete-prs 只能由调度执行，当前目录角色为 {ctx.role!r}（I5）")
    elif ctx.role not in {"搭档", "调度"}:
        raise ValidationError(f"loop sync 只能由搭档或调度执行，当前目录角色为 {ctx.role!r}（I5）")

    if args.issue:
        owner = require_issue_owner(config, args.issue, forge)
        iss = forge.get_issue(args.issue)
        target_refs = (
            [str(iss.get("ref") or f"{iss['repo']}#{iss['number']}")]
            if _issue_eligible_for_sync(iss, owner, cleanup_obsolete=cleanup_obsolete, explicit_issue=True)
            else []
        )
    else:
        target_refs = [
            str(iss.get("ref") or f"{iss['repo']}#{iss['number']}")
            for iss in forge.list_loop_issues(_unique_config_repos(config), config["owner"])
        ]

    if not cleanup_obsolete:
        repos = [args.issue] if args.issue else _unique_config_repos(config)
        for repo in repos or [""]:
            outbound_guard(config, repo)
        wl_store = _resolve_write_log(write_log, forge=forge)
        for ref in target_refs:
            owner = require_issue_owner(config, ref, forge)
            fresh = forge.get_issue(ref)
            if _issue_eligible_for_sync(fresh, owner, cleanup_obsolete=False, explicit_issue=explicit_issue):
                reconcile_issue_write_log(fresh, owner, write_log=wl_store, record_duplicates=False)
                _sync_labels_and_ledger(forge, ref, owner, config=config, write_log=wl_store, preflight_only=True)

    synced: list[str] = []
    skipped_anomaly: list[dict[str, Any]] = []
    skipped_without_intake: list[str] = []
    skipped_takeover_pending: list[str] = []
    logged_duplicates: list[dict[str, Any]] = []
    sync_warnings: list[str] = []
    closed_obsolete_prs: list[dict[str, Any]] = []
    obsolete_pr_close_warnings: list[dict[str, Any]] = []
    for ref in target_refs:
        try:
            with _issue_lock_for(ref, write_log=write_log, forge=forge):
                forge.refresh()
                owner = require_issue_owner(config, ref, forge)
                fresh = forge.get_issue(ref)
                if not _issue_eligible_for_sync(
                    fresh, owner, cleanup_obsolete=cleanup_obsolete, explicit_issue=explicit_issue
                ):
                    continue
                wl_store = _resolve_write_log(write_log, forge=forge)
                wl_entries = load_write_log_entries(write_log=wl_store, forge=forge, ignore_corrupt_log=False)
                if is_issue_takeover_pending(fresh, owner, wl_entries):
                    if explicit_issue:
                        require_issue_not_takeover_pending(
                            fresh,
                            owner,
                            issue_ref=ref,
                            write_log=wl_store,
                            forge=forge,
                            write_log_entries=wl_entries,
                            action_label="清理废弃 PR" if cleanup_obsolete else "同步",
                        )
                    skipped_takeover_pending.append(ref)
                    continue
                folded_gate = fold_issue_for_command(
                    fresh, owner, write_log=wl_store, forge=forge, write_log_entries=wl_entries
                )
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
                    try:
                        sync_status = _sync_labels_and_ledger(forge, ref, owner, config=config, write_log=wl_store)
                    except (ForgeError, CommitStageError) as exc:
                        if not issue_had_local_recovery:
                            raise
                        warning = f"已补记重复项，但派生视图刷新失败，请重试 loop sync --issue {ref}：{exc}"
                        print(f"WARNING: {warning}", file=sys.stderr)
                        sync_warnings.append(warning)
                        sync_status = {}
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
    if skipped_takeover_pending:
        out_sync["skipped_takeover_pending"] = skipped_takeover_pending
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


def status_payload(args, forge, config, scope, faults, wl_store, eff_host_store, *, usage=None, on_issue=None):
    """Build status.v1 inside the caller's read-only forge and cache scope."""
    include_ended = getattr(args, "include_ended", False)
    issue = getattr(args, "issue", None)
    wl_entries = load_write_log_entries(write_log=wl_store, forge=forge, ignore_corrupt_log=False)
    host_snapshot = query_trusted_host_snapshot(eff_host_store)
    issues, inflight_by_issue, host_sessions, incomplete_repos = collect_eval_inputs_with_faults(
        forge,
        config,
        issue_ref=issue,
        include_ended=include_ended,
        allow_ended_explicit=True,
        target_repos=scope.repos,
        faults=faults,
        write_log=wl_store,
        write_log_entries=wl_entries,
        host_store=eff_host_store,
        ignore_corrupt_log=True,
        readonly_skip_merged_prs=True,
    )
    return loop_status(
        issues,
        config,
        issue_filter=issue,
        host_sessions=host_sessions,
        host_snapshot=host_snapshot,
        inflight_by_issue=inflight_by_issue,
        include_ended=include_ended,
        incomplete_repos=incomplete_repos,
        offline_skipped_repos=faults.offline,
        scope=scope,
        usage=usage, on_issue=on_issue,
    )


def cmd_status(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
) -> int:
    scope = resolve_repo_scope(args, config)
    faults = RepoReadFaults(config)
    as_json = bool(getattr(args, "json", False))
    include_ended = bool(getattr(args, "include_ended", False))
    wl_store = _resolve_write_log(write_log, forge=forge)
    explicit_hs = getattr(args, "host_sessions", None)
    eff_host_store = (
        FileHostSessionStore(explicit_hs.strip())
        if isinstance(explicit_hs, str) and explicit_hs.strip()
        else (host_store if host_store is not None else forge)
    )
    with readonly_forge_guard(forge), readonly_etag_cache_scope():
        if as_json:
            result = status_payload(args, forge, config, scope, faults, wl_store, eff_host_store)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        wl_entries = load_write_log_entries(write_log=wl_store, forge=forge, ignore_corrupt_log=True)
        host_snapshot = query_trusted_host_snapshot(eff_host_store)
        if args.issue:
            iss = forge.get_issue(args.issue)
            owner = resolve_issue_owner(config, iss, forge=_bound_owner_forge(forge))
            visible = is_owned_loop_issue(iss, owner) if include_ended else issue_visible_to_owner(iss, owner)
            issues = [iss] if owner and visible else []
        else:
            issues = faults.list_issues(
                forge, config, list(scope.repos) or _unique_config_repos(config),
                strict={r.casefold() for r in scope.repos}, include_ended=include_ended,
            )

        fold_status = partial(
            hydrate_and_fold_issue, forge, write_log=wl_store, write_log_entries=wl_entries,
            ignore_corrupt_log=True, readonly_skip_merged_prs=True,
        )

        def read_issue(iss: dict[str, Any]) -> FoldedIssue | ForgeError | ValidationError:
            try:
                owner = resolve_issue_owner(config, iss, forge=_bound_owner_forge(forge))
                return fold_status(iss, owner)[1]
            except (ForgeError, ValidationError) as exc:
                if args.issue or scope.repos:
                    raise
                return exc

        results = run_readonly_bounded(issues, read_issue, enabled=not getattr(forge, "self_hydrated_prs", False))
        out = []
        for iss, folded in zip(issues, results):
            if isinstance(folded, (ForgeError, ValidationError)):
                faults.record(iss["repo"], folded)
                continue
            if folded.intake is None:
                continue
            st = current_stage_obj(folded)
            telemetry = compute_issue_telemetry(folded, host_snapshot)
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
                    "cost_breakdown": telemetry["cost_breakdown"],
                    "duration_breakdown": telemetry["duration_breakdown"],
                }
            )
        faults.check_global()
        for field, repos in (("incomplete_repos", faults.incomplete), ("offline_skipped_repos", faults.offline)):
            if repos:
                print(f"WARNING: 以下仓库未查全（{field}）：{'、'.join(sorted(repos))}", file=sys.stderr)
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
    scope = resolve_repo_scope(args, config)
    faults = RepoReadFaults(config)
    with readonly_etag_cache_scope():
        issues, inflight_by_issue, host_sessions, incomplete_repos = collect_eval_inputs_with_faults(
            forge,
            config,
            issue_ref=args.issue,
            include_ended=False,
            allow_ended_explicit=False,
            target_repos=scope.repos,
            faults=faults,
            write_log=write_log,
            host_store=host_store,
            ignore_corrupt_log=False,
            readonly_skip_merged_prs=True,
        )
    result = loop_next(
        issues,
        config,
        issue_filter=args.issue,
        scope=scope,
        host_sessions=host_sessions,
        inflight_by_issue=inflight_by_issue,
        incomplete_repos=incomplete_repos,
        offline_skipped_repos=faults.offline,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
