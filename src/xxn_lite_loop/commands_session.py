"""Session, scheduler & patrol CLI subcommands: brief, ruling, forbidden session cmds, close, stop, patrol."""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .action_recheck import (
    _is_late_before_delivery, _recheck_action, _resolve_action_or_issue_ref,
    _resolve_fq_record, query_host_sessions_for_eval,
)
from .engine import (
    _batch_problems_for_unit, all_running_briefs, check_d1_completion_conditions,
    compute_branch_lineage, current_stage_obj, default_work_branch, default_workdir,
    fold_issue, is_merge_unit, render_brief_body,
)
from .forge import ForgeError, ForgeNetworkError, ForgeRateLimitError
from .paths import is_cwd_within_brief_workdir
from .pr_hydration import (
    cleanup_obsolete_prs_for_unit, emit_obsolete_pr_warnings,
    hydrate_issue_prs, resolve_carry_over_pr,
)
from .receipt_intent import ReceiptIntentStore
from .reconcile import commit_pending_duplicates, reconcile_issue, reconcile_issue_with_state
from .schema import ValidationError, is_fix_batch_unit, parse_markdown_frontmatter, unit_to_session_role
from .store import issue_visible_to_owner, parse_fq_key
from .write_log import (
    WriteLogCorruptedError, WriteLogStore, canonicalize_issue_ref, find_verified_duplicate_cids,
)
from .write_ops import (
    CommitStageError, _issue_lock_for, _record_reconcile_mismatch_bell,
    _require_workdir_ctx, _resolve_fallback_dir, _resolve_write_log,
    _try_nonfatal_sync, fold_issue_for_command, hydrate_and_fold_issue, record_entry,
)

__all__ = [
    "_elapsed_seconds_since", "cmd_brief", "cmd_close",
    "cmd_forbidden_session_cmd", "cmd_patrol", "cmd_ruling", "cmd_stop",
]


def cmd_brief(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
) -> int:
    owner = config["owner"]
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
    if ctx.role != "调度":
        raise ValidationError(f"loop brief 只能由调度执行，当前目录角色为 {ctx.role!r}（I5）")

    lock_issue_ref = _resolve_action_or_issue_ref(args.action, args.issue)
    wl_store = _resolve_write_log(write_log, forge=forge)
    hstore = host_store if host_store is not None else forge
    from .host_sessions import require_full_scheduling_host_store

    require_full_scheduling_host_store(hstore, command="brief")

    with _issue_lock_for(lock_issue_ref, write_log=wl_store, forge=forge):
        wl_store.verify_writable()
        forge.refresh()
        if hstore is not forge and hasattr(hstore, "refresh"):
            hstore.refresh()
        issue_ref = lock_issue_ref
        problems_override: list[str] | None = None
        branch_override: str | None = None
        if args.action:
            st, resolved_issue, info = _recheck_action(
                forge, config, args.action, args.issue, host_store=host_store, write_log=wl_store
            )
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
            unit_id = args.stage or ""
            attempt = args.attempt if args.attempt is not None else 1
            session = args.session or unit_to_session_role(unit_id)
            refs = [r for r in (args.refs or "").split(",") if r]
            workdir = args.workdir or ""
            key = args.key or f"brief:{unit_id}#{attempt}"
            title_override = args.title

        issue = forge.get_issue(issue_ref)
        folded = fold_issue_for_command(issue, owner, write_log=wl_store, forge=forge)
        repos = (folded.intake or {}).get("repos")
        if not workdir:
            workdir = default_workdir(issue, unit_id, attempt, repos=repos)
        batch_problems = _batch_problems_for_unit(folded, unit_id, problems_override) if is_fix_batch_unit(unit_id) else None

        # R5-R5 & R5-R8: Branch lineage & open PR carry-over
        lineage_round, should_carry_over, prev_att_num = compute_branch_lineage(folded, unit_id, attempt)
        branch = branch_override or default_work_branch(issue, unit_id, lineage_round)
        carried_over_pr, target_repo, prev_branch = (
            resolve_carry_over_pr(forge, issue, issue_ref, folded, unit_id, prev_att_num, branch)
            if (is_merge_unit(unit_id) and should_carry_over and prev_att_num is not None)
            else (None, "", "")
        )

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

        if is_merge_unit(unit_id):
            from .baseline_integrity import BASELINE_ANCHOR_REF_PREFIX, BaselineAnchorStore, extract_trusted_remote_anchors
            from .engine import default_baseline_branch

            bl_branch = default_baseline_branch(issue)
            a_store = BaselineAnchorStore(fallback_dir=_resolve_fallback_dir(wl_store, forge=forge))
            remote_anchors = extract_trusted_remote_anchors(issue, folded)
            cfg_anchors = config.get("baseline_anchors") if isinstance(config.get("baseline_anchors"), dict) else {}
            for r_name in (repos or [issue["repo"]]):
                if not isinstance(r_name, str) or not r_name.strip():
                    continue
                eff_anchor = a_store.get_anchor(issue_ref, r_name, baseline_branch=bl_branch) or remote_anchors.get(r_name)
                if not eff_anchor and isinstance(cfg_anchors.get(r_name), str) and cfg_anchors[r_name].strip():
                    eff_anchor, _ = a_store.record_anchor_immutable(issue_ref, r_name, bl_branch, cfg_anchors[r_name].strip())
                if eff_anchor:
                    ref_tok = f"{BASELINE_ANCHOR_REF_PREFIX}{r_name}:{eff_anchor}"
                    if ref_tok not in refs:
                        refs = list(refs) + [ref_tok]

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
        res = record_entry(forge, config, issue_ref, "brief", fields, brief_body, cwd=cwd, write_log=wl_store)
        closed_obsolete_prs: list[dict[str, Any]] = []
        obsolete_pr_close_warnings: list[dict[str, Any]] = []
        if not res["dedup"]:
            hstore = host_store if host_store is not None else forge
            if hasattr(hstore, "register_session"):
                hstore.register_session(f"{issue_ref}:{res['key']}")
            if carried_over_pr is not None and prev_att_num is not None:
                forge.carry_over_pr(
                    issue_ref, f"{unit_id}#{prev_att_num}", f"{unit_id}#{attempt}",
                    repo=str(carried_over_pr.get("repo") or target_repo or "") or None,
                    branch=str(carried_over_pr.get("head_branch") or prev_branch or branch or "") or None,
                )
            elif is_merge_unit(unit_id) and not should_carry_over and prev_att_num is not None:
                try:
                    fresh_issue = forge.get_issue(issue_ref)
                    fresh_folded = fold_issue_for_command(fresh_issue, owner, write_log=wl_store, forge=forge)
                except ForgeError as exc:
                    obsolete_pr_close_warnings = [
                        {
                            "issue": issue_ref,
                            "stage": "lookup",
                            "unit_attempt": f"{unit_id}#{prev_att_num}",
                            "repo": str(issue.get("repo") or ""),
                            "branch": "",
                            "pr": "",
                            "error": f"清理废弃旧 PR 前刷新需求失败：{exc}",
                            "recovery": f"loop sync --issue {issue_ref} --cleanup-obsolete-prs",
                        }
                    ]
                else:
                    closed_obsolete_prs, obsolete_pr_close_warnings = cleanup_obsolete_prs_for_unit(
                        forge,
                        fresh_issue,
                        fresh_folded,
                        unit_id,
                        current_attempt=attempt,
                        current_branch=branch or "",
                        reason=f"新血统 {unit_id}#{attempt}（分支 {branch}）已开启，关闭废弃旧 PR",
                    )
                emit_obsolete_pr_warnings(obsolete_pr_close_warnings, label="关闭废弃旧 PR 告警")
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
        if closed_obsolete_prs:
            out_new["closed_obsolete_prs"] = closed_obsolete_prs
        if obsolete_pr_close_warnings:
            out_new["obsolete_pr_close_warnings"] = obsolete_pr_close_warnings
        if batch_problems is not None:
            out_new["problems"] = batch_problems
        if res.get("sync_warning"):
            out_new["sync_warning"] = res["sync_warning"]
        print(json.dumps(out_new, ensure_ascii=False))
        return 0


def cmd_ruling(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
) -> int:
    """R5-S1, R5-H1 & B4: Single `loop ruling` submission for 裁决 sessions."""
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
    if ctx.role != "裁决":
        raise ValidationError(f"loop ruling 只能由裁决会话执行，当前目录角色为 {ctx.role!r}（I5/R5-S1）")

    try:
        lock_issue_ref, _ = parse_fq_key(args.brief)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    wl_store = _resolve_write_log(write_log, forge=forge)
    hstore = host_store if host_store is not None else forge

    with _issue_lock_for(lock_issue_ref, write_log=wl_store, forge=forge):
        wl_store.verify_writable()
        forge.refresh()
        if hstore is not forge and hasattr(hstore, "refresh"):
            hstore.refresh()

        issue_ref, brief_rec = _resolve_fq_record(forge, config, args.brief, write_log=wl_store)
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
        pre_folded = fold_issue_for_command(
            forge.get_issue(issue_ref), config["owner"], write_log=wl_store, forge=forge
        )
        pre_att = (pre_folded.unit_attempts.get(unit_id) or {}).get(attempt)
        if _is_late_before_delivery(forge, config, pre_folded, unit_id, attempt, pre_att, host_store=hstore):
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
            write_log=wl_store,
        )
        print(f"{res['url']}\t{res['status']}")
        return 0


def cmd_forbidden_session_cmd(cmd_name: str) -> int:
    """R5-S1: `loop problem` and `loop ask` are removed/forbidden."""
    if cmd_name == "problem":
        raise ValidationError("工作会话禁止直接调用 loop problem；阶段 4 请在 loop receipt 的 problems 列表中一次提交，搭档请用 loop record problem（R5-S1/I5）")
    raise ValidationError("工作会话与裁决会话禁止直接调用 loop ask；待您裁决统一由调度按裁决记录代记（R5-S1/I5）")


def cmd_close(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
) -> int:
    """5.1 & B4: loop close 只记收尾一条记录；带 --action 时也可执行表 A4 的单个收尾步骤（关 issue / 打标签）。"""
    owner = config["owner"]
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
    if ctx.role not in {"搭档", "调度"}:
        raise ValidationError(f"loop close 只能由搭档或调度执行，当前目录角色为 {ctx.role!r}（I5）")

    if args.action and ctx.role != "调度":
        raise ValidationError(f"带 --action 执行收尾动作只能由调度运行，当前目录角色为 {ctx.role!r}（I5）")
    if not args.action and (not args.issue or not args.result or not args.reason):
        raise ValidationError("loop close 需要 --action，或同时提供 --issue / --result / --reason")

    lock_issue_ref = canonicalize_issue_ref(_resolve_action_or_issue_ref(args.action, args.issue))
    wl_store = _resolve_write_log(write_log, forge=forge)
    intent_store = ReceiptIntentStore(fallback_dir=_resolve_fallback_dir(wl_store, forge=forge))
    hstore = host_store if host_store is not None else forge

    with _issue_lock_for(lock_issue_ref, write_log=wl_store, forge=forge):
        wl_store.verify_writable()
        forge.refresh()
        if hstore is not forge and hasattr(hstore, "refresh"):
            hstore.refresh()
        issue_ref = lock_issue_ref
        if args.action:
            st, resolved_issue, act = _recheck_action(
                forge, config, args.action, args.issue, host_store=host_store, write_log=wl_store
            )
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
                issue, _ = hydrate_and_fold_issue(forge, forge.get_issue(issue_ref), owner, write_log=wl_store)
                is_mark_ended = step == "label_done" or act.get("label_add") == "loop:已结束"
                report_step = reconcile_issue(
                    issue,
                    owner,
                    write_log=wl_store,
                    forge=forge,
                    config=config,
                    intent_store=intent_store,
                    host_store=hstore,
                    check_body=True,
                    check_host=is_mark_ended,
                    fail_on_host_unavailable=is_mark_ended,
                    check_baseline=True,
                    check_worktrees=True,
                    require_all_worktrees_cleaned=is_mark_ended,
                )
                if not report_step.ok:
                    bell_res = _record_reconcile_mismatch_bell(
                        forge,
                        config,
                        issue_ref,
                        f"close-step:{step}",
                        report_step.mismatches,
                        cwd,
                        write_log=wl_store,
                    )
                    print(
                        json.dumps(
                            {
                                "status": "对账不符",
                                "closed": False,
                                "step": step,
                                "bell_key": bell_res["key"],
                                "mismatches": report_step.mismatches,
                            },
                            ensure_ascii=False,
                        )
                    )
                    return 0
                if report_step.pending_duplicates:
                    commit_pending_duplicates(wl_store, report_step.pending_duplicates, issue_ref=issue_ref)
                if step == "close_issue":
                    forge.update_issue(issue_ref, state="closed")
                else:
                    labels = set(issue.get("labels", []))
                    if act.get("label_remove"):
                        labels.discard(act["label_remove"])
                    if act.get("label_add"):
                        labels.add(act["label_add"])
                    forge.update_issue(issue_ref, labels=sorted(labels))
                sync_warn = _try_nonfatal_sync(forge, issue_ref, owner, write_log=wl_store)
                out_step: dict[str, Any] = {"status": "新记", "step": step, "issue": issue_ref}
                if sync_warn:
                    out_step["sync_warning"] = sync_warn
                print(json.dumps(out_step, ensure_ascii=False))
                return 0

            result_val = act["result"]
            reason_val = act["reason"]
            refs = act.get("refs", [])
        else:
            result_val = args.result
            reason_val = args.reason
            refs = []

        issue, folded = hydrate_and_fold_issue(forge, forge.get_issue(issue_ref), owner, write_log=wl_store)
        # R5-R1 / Astra B2: Check unified D1 (incl. unstopped mainline & trusted H6) BEFORE any reconciliation bell
        # write so invalid `close(result="完成")` always rejects rc=1 with zero Git/write-log mutations.
        if result_val == "完成":
            host_snapshot = hstore.query_sessions() if hasattr(hstore, "query_sessions") else None
            d1_errs = check_d1_completion_conditions(folded, host_snapshot, require_host_snapshot=True)
            if d1_errs:
                raise ValidationError(
                    "不满足完成收尾（D1 / R5-R1）前置条件，拒收 result=完成（中途收尾只允许 暂停 或 放弃）："
                    + "；".join(d1_errs)
                )

        report = reconcile_issue(
            issue,
            owner,
            write_log=wl_store,
            forge=forge,
            config=config,
            intent_store=intent_store,
            check_body=True,
            check_host=False,
        )
        if not report.ok:
            if ctx.role == "调度":
                bell_res = _record_reconcile_mismatch_bell(
                    forge,
                    config,
                    issue_ref,
                    "close",
                    report.mismatches,
                    cwd,
                    write_log=wl_store,
                )
                print(
                    json.dumps(
                        {
                            "status": "对账不符",
                            "closed": False,
                            "bell_key": bell_res["key"],
                            "mismatches": report.mismatches,
                        },
                        ensure_ascii=False,
                    )
                )
                return 0
            raise ValidationError(f"本机写入日志对账不符，拒绝记收尾：{report.mismatches}")

        committed_duplicates = commit_pending_duplicates(wl_store, report.pending_duplicates, issue_ref=issue_ref)

        cur = current_stage_obj(folded)
        at_stage = args.at_stage if args.at_stage is not None else (cur["id"] if cur else "")
        fields = {
            "stage": "",
            "refs": refs,
            "result": result_val,
            "reason": reason_val,
            "at_stage": at_stage,
        }
        try:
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
        except CommitStageError as exc:
            if committed_duplicates:
                exc.details["committed_duplicate_ids"] = committed_duplicates
            raise
        except OSError as exc:
            recovery = f"修复磁盘或权限后执行 `loop sync --issue {issue_ref}` 核对写入，再原样重试收尾"
            raise CommitStageError(
                f"阶段 B 收尾写入失败（{issue_ref}）：{exc}。补救路径：{recovery}",
                exit_code=4,
                stage="B",
                issue_ref=issue_ref,
                details={"committed_duplicate_ids": committed_duplicates},
                recovery=recovery,
                cause=exc,
            ) from exc
        sync_warn = _try_nonfatal_sync(forge, issue_ref, owner, write_log=wl_store)
        out_close: dict[str, Any] = {"status": res["status"], "url": res["url"], "key": res["key"]}
        if sync_warn:
            out_close["sync_warning"] = sync_warn
        print(json.dumps(out_close, ensure_ascii=False))
        return 0


def cmd_stop(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
) -> int:
    """5.1, 5.2 I4, 5.4 H6/H9 & B4: loop stop --action <动作 key> (只有调度能跑)."""
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
    if ctx.role != "调度":
        raise ValidationError(f"loop stop 只能由调度执行，当前目录角色为 {ctx.role!r}（I5）")

    lock_issue_ref = _resolve_action_or_issue_ref(args.action, args.issue)
    wl_store = _resolve_write_log(write_log, forge=forge)
    hstore = host_store if host_store is not None else forge
    from .host_sessions import require_full_scheduling_host_store

    require_full_scheduling_host_store(hstore, command="brief")

    with _issue_lock_for(lock_issue_ref, write_log=wl_store, forge=forge):
        wl_store.verify_writable()
        st, issue_ref, info = _recheck_action(
            forge, config, args.action, args.issue, host_store=hstore, write_log=wl_store
        )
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
        terminated = hstore.terminate_session(fq_brief)
        hstore.refresh()
        host_snap = hstore.query_sessions()
        if not terminated or not host_snap.trusted or hstore.is_session_running_on_host(fq_brief):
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
                write_log=wl_store,
            )
            out_fail: dict[str, Any] = {
                "status": res["status"],
                "stopped": False,
                "stop_fail": True,
                "bell_key": res["key"],
                "url": res["url"],
            }
            if res.get("sync_warning"):
                out_fail["sync_warning"] = res["sync_warning"]
            print(json.dumps(out_fail, ensure_ascii=False))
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
            write_log=wl_store,
        )
        out_ok: dict[str, Any] = {
            "status": res["status"],
            "stopped": True,
            "key": res["key"],
            "url": res["url"],
        }
        if res.get("sync_warning"):
            out_ok["sync_warning"] = res["sync_warning"]
        print(json.dumps(out_ok, ensure_ascii=False))
        return 0


def _canonical_reconcile_evidence_sig(evidence: Any) -> str:
    if isinstance(evidence, list):
        normalized = [
            {k: v for k, v in item.items() if k != "category"} if isinstance(item, dict) else item
            for item in evidence
        ]
        return json.dumps(normalized, ensure_ascii=False, sort_keys=True)
    return json.dumps(evidence, ensure_ascii=False, sort_keys=True)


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
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
) -> int:
    """5.4 H6, 5.5, B4 & PR 2A Qual R3-B2: loop patrol [--issue <仓#号>] [--ignore-grace] (只有巡检能跑)."""
    owner = config["owner"]
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
    if ctx.role != "巡检":
        raise ValidationError(f"loop patrol 只能由巡检执行，当前目录角色为 {ctx.role!r}（I5）")

    hstore = host_store if host_store is not None else forge
    if not bool(getattr(args, "dry_run", False)):
        from .host_sessions import require_full_scheduling_host_store

        require_full_scheduling_host_store(hstore, command="patrol")
    wl_store = _resolve_write_log(write_log, forge=forge)

    if args.issue:
        iss = forge.get_issue(args.issue)
        target_refs = (
            [str(iss.get("ref") or f"{iss['repo']}#{iss['number']}")] if issue_visible_to_owner(iss, owner) else []
        )
    else:
        target_refs = [
            str(iss.get("ref") or f"{iss['repo']}#{iss['number']}")
            for iss in forge.list_loop_issues(config.get("repos", []), owner)
        ]

    from .config_layers import resolve_patrol_grace_seconds_map
    grace_by_issue = resolve_patrol_grace_seconds_map(config, target_refs, ignore_grace=bool(getattr(args, "ignore_grace", False)))

    findings: list[dict[str, Any]] = []
    committed_entries: list[dict[str, Any]] = []
    sync_warnings: list[str] = []

    def _format_committed_summary() -> str:
        return "、".join(f"{e['issue']}#{e['comment_id']}({e['key']})" for e in committed_entries)

    def _raise_patrol_partial(target_ref: str, exc: BaseException, *, exit_code: int) -> None:
        summary = _format_committed_summary() or f"{len(findings)} 条发现"
        recovery = (
            f"已落盘并入账的巡检发现（{summary}）保持有效无需作废；"
            f"请排查 {target_ref} 后执行 `loop patrol --issue {target_ref}` 继续巡检"
        )
        details: dict[str, Any] = {"committed_entries": list(committed_entries), "findings": list(findings)}
        if sync_warnings:
            details["sync_warning"] = "；".join(sync_warnings)
            details["sync_warnings"] = list(sync_warnings)
        raise CommitStageError(
            f"巡检已提交 {len(findings)} 条发现（{summary}）后在需求 {target_ref} 失败：{exc}。补救路径：{recovery}",
            exit_code=exit_code,
            stage="B",
            issue_ref=target_ref,
            recovery=recovery,
            details=details,
            cause=exc,
        ) from exc

    def _record_patrol(target_ref: str, fields: dict[str, Any], body_msg: str) -> dict[str, Any]:
        try:
            res = record_entry(
                forge,
                config,
                target_ref,
                "patrol",
                fields,
                body_msg,
                cwd=cwd,
                write_log=wl_store,
            )
        except CommitStageError:
            raise
        except TimeoutError as exc:
            if committed_entries or findings:
                _raise_patrol_partial(target_ref, exc, exit_code=3)
            raise
        except ForgeError as exc:
            if committed_entries or findings:
                code = 3 if isinstance(exc, (ForgeNetworkError, ForgeRateLimitError)) else 4
                _raise_patrol_partial(target_ref, exc, exit_code=code)
            raise
        if res.get("sync_warning"):
            sync_warnings.append(str(res["sync_warning"]))
        if res.get("comment_id") is not None and not res.get("dedup"):
            committed_entries.append(
                {"issue": target_ref, "comment_id": int(res["comment_id"]), "key": res["key"], "logged": True}
            )
        return res

    for issue_ref in target_refs:
        try:
            lock_cm = _issue_lock_for(issue_ref, write_log=wl_store, forge=forge)
            lock_cm.__enter__()
        except TimeoutError as exc:
            if committed_entries or findings:
                _raise_patrol_partial(issue_ref, exc, exit_code=3)
            raise

        try:
            forge.refresh()
            if hstore is not forge and hasattr(hstore, "refresh"):
                hstore.refresh()

            iss = forge.get_issue(issue_ref)
            if not issue_visible_to_owner(iss, owner):
                continue
            wl_entries = wl_store.load_all_entries()
            dup_cids = find_verified_duplicate_cids(iss, owner, wl_entries)
            iss = hydrate_issue_prs(forge, iss, owner, write_log=wl_store, verified_dup_cids=dup_cids)
            intent_store = ReceiptIntentStore(fallback_dir=_resolve_fallback_dir(wl_store, forge=forge))
            host_sessions = query_host_sessions_for_eval(hstore)
            report, folded, exclude_cids = reconcile_issue_with_state(
                iss,
                owner,
                write_log=wl_store,
                forge=forge,
                config=config,
                intent_store=intent_store,
                host_sessions=host_sessions,
                check_body=True,
                check_host=True,
                write_log_entries=wl_entries,
                verified_dup_cids=dup_cids,
            )
            if report.ok and report.pending_duplicates:
                commit_pending_duplicates(wl_store, report.pending_duplicates, issue_ref=issue_ref)

            reconcile_issues = report.mismatches

            if reconcile_issues:
                ev_sig = _canonical_reconcile_evidence_sig(reconcile_issues)
                already_reported = any(
                    _canonical_reconcile_evidence_sig(p.get("evidence")) == ev_sig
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
                    res = _record_patrol(
                        folded.ref,
                        fields,
                        f"巡检对账发现异常：{reconcile_issues}",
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
                    iss = forge.get_issue(folded.ref)
                    folded = fold_issue(iss, owner, exclude_comment_ids=exclude_cids or None)

            grace_sec = grace_by_issue.get(folded.ref, grace_by_issue.get(issue_ref, 0))
            for unit_id, att in all_running_briefs(folded):
                assert att.brief is not None
                bkey = att.brief["key"]
                fq_brief = f"{folded.ref}:{bkey}"
                sess = hstore.get_session(fq_brief) if hasattr(hstore, "get_session") else None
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
                        res = _record_patrol(
                            folded.ref,
                            fields,
                            f"查宿主状态未找到简报 {fq_brief} 对应运行中会话（已超宽限期 {grace_sec}s），判定失联",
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
                        res = _record_patrol(
                            folded.ref,
                            fields,
                            f"查宿主状态发现会话 {fq_brief} 已不在运行（state={sess.get('state')}, exit_reason={evidence['exit_reason']}）",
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
                        res = _record_patrol(
                            folded.ref,
                            fields,
                            f"查宿主状态发现会话 {fq_brief} 上下文占用 {ctx_pct}%（阈值 70%），已跑 {turns} 轮",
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
        except CommitStageError:
            raise
        except (TimeoutError, ForgeNetworkError, ForgeRateLimitError) as exc:
            if committed_entries or findings:
                _raise_patrol_partial(issue_ref, exc, exit_code=3)
            raise
        except (ForgeError, ValidationError, WriteLogCorruptedError, OSError) as exc:
            if committed_entries or findings:
                _raise_patrol_partial(issue_ref, exc, exit_code=4)
            raise
        finally:
            lock_cm.__exit__(None, None, None)

    out_patrol: dict[str, Any] = {"findings": findings}
    if sync_warnings:
        out_patrol["sync_warning"] = "；".join(sync_warnings)
        out_patrol["sync_warnings"] = sync_warnings
    print(json.dumps(out_patrol, ensure_ascii=False))
    return 0
