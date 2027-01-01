"""Session & scheduler CLI subcommands: brief, ruling, forbidden session cmds, close, stop."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Any, Mapping

from .action_recheck import (
    _is_late_before_delivery, _recheck_action, _resolve_action_or_issue_ref,
    _resolve_fq_record, recheck_close_all_steps_state,
)
from .baseline_integrity import evaluate_issue_baseline_integrity
from .claim_auth import resolve_unit_caller_context, verify_active_claim_for_attempt
from .claim_store import (
    find_claim_indices_for_brief,
    is_claim_marker_owned_by,
    purge_claim_indices_for_issue,
    release_claim_local,
)
from .config_schema import discover_mapped_repo_dirs
from .engine.verification import freeze_verification
from .engine import (
    _batch_problems_for_unit, _is_retro_ended, check_d1_completion_conditions, is_retro_on,
    compute_branch_lineage, current_stage_obj, default_work_branch,
    is_merge_unit, render_brief_body, resolve_issue_participating_repos,
)
from .engine.actions import _batch_target_repo
from .engine.state import FoldedIssue, is_valid_issue_baseline_branch, resolve_brief_repos
from .forge import BaselineBranchResult, ForgeError, ForgeNetworkError, ForgeRateLimitError, HostSessionSnapshot
from .follow_session import require_clear_follow, require_running_issue
from .host_sessions import ENV_HOST_REFRESH_CMD, FileHostSessionStore, _parse_iso_utc
from .paths import brief_legacy_workdir, is_cwd_within_brief_workdir, parse_loop_workdir, workdir_matches_attempt
from .pr_hydration import (
    cleanup_obsolete_prs_for_unit, emit_obsolete_pr_warnings,
    record_pre_close_mainline_observations,
    resolve_carry_over_pr, resolve_expected_base_branch, resolve_target_repo,
)
from .redact_vocab import outbound_guard
from .remote_path_guard import assert_no_remote_local_path_leaks
from .reconcile import commit_pending_duplicates, reconcile_issue
from .schema import (
    ValidationError,
    evaluate_void_chain,
    is_fix_batch_unit,
    parse_comment_record,
    parse_markdown_frontmatter,
    unit_to_session_role,
)
from .wakeup import build_wakeup_signals, handoff_wakeup
from .forge import parse_fq_key
from .worktree_gc import reclaim_worktrees
from .write_log import WriteLogStore, canonicalize_issue_ref, content_digest
from .write_ops import (
    CommitStageError, _append_write_log, _issue_lock_for, _record_reconcile_mismatch_bell,
    _require_management_ctx, _require_workdir_ctx, _resolve_fallback_dir, _resolve_write_log,
    _try_nonfatal_sync, hydrate_and_fold_issue, record_entry,
    require_issue_has_intake, require_issue_not_takeover_pending,
    require_issue_owner,
)

__all__ = [
    "cmd_brief", "cmd_close",
    "cmd_forbidden_session_cmd", "cmd_ruling", "cmd_stop",
]


def _resolve_brief_hints_repo_dir(
    config: dict[str, Any],
    folded: Any,
    unit_id: str,
    main_repo: str,
    batch_repo: str | None = None,
) -> Path | None:
    mapped = dict(discover_mapped_repo_dirs(config))
    if not mapped:
        return None
    target_repo = batch_repo or resolve_target_repo(folded, unit_id, None)
    if target_repo and target_repo in mapped:
        return mapped[target_repo]
    if main_repo and main_repo in mapped:
        return mapped[main_repo]
    return None


def _brief_retry_command(args: argparse.Namespace) -> str:
    command = ["loop", "brief"]
    if args.action:
        return shlex.join([*command, "--action", args.action])
    for name in ("issue", "stage", "attempt", "session", "key", "refs", "title", "workdir"):
        value = getattr(args, name, None)
        if value is not None:
            command.extend([f"--{name}", str(value)])
    return shlex.join(command)


def _baseline_repos(folded: Any, unit: str, attempt: int, repos: list[str], batch_repo: str | None) -> list[str]:
    if batch_repo:
        return [batch_repo]
    att = folded.unit_attempts.get(unit, {}).get(attempt)
    plan = folded.plan_effective_at(att.first_idx) if att else folded.plan
    if plan and plan.get("repo_tracks"):
        return list(folded.plan_repos(plan).values())
    return list(dict.fromkeys([*repos, resolve_target_repo(folded, unit, att)]))


def _baseline_fields(
    forge: Any, branch: str, repos: list[str], results: dict[str, BaselineBranchResult] | None = None,
) -> dict[str, Any]:
    if not results:
        results = {}
        for repo in repos:
            sha = forge.get_branch_head(repo, branch)
            if sha is None:
                raise ValidationError(f"remote_missing: 仓库 {repo} 不存在基线分支 {branch!r}")
            results[repo] = BaselineBranchResult(f"refs/heads/{branch}", sha, False)
    if len(results) == 1:
        result = next(iter(results.values()))
        return {"baseline_branch": branch, "baseline_ref": result.ref, "baseline_sha": result.sha}
    return {
        "baseline_branch": branch,
        "baseline_ref": {repo: result.ref for repo, result in results.items()},
        "baseline_sha": {repo: result.sha for repo, result in results.items()},
    }


def _replay_brief(forge: Any, folded: FoldedIssue, info: dict[str, Any]) -> int:
    issue_ref = folded.ref
    rec = info["record"]
    fq_brief = f"{issue_ref}:{info['key']}"
    unit = str(rec.get("stage") or "")
    output: dict[str, Any] = {
        "status": "已存在",
        "url": info["url"],
        "key": info["key"],
        "fq_key": fq_brief,
        "dedup": True,
        "title": rec.get("title", ""),
        "repos": resolve_brief_repos(folded, rec),
        "workspace_mode": "worktree" if is_merge_unit(unit) else "light",
        "claim_command": f"loop claim --brief {fq_brief}",
        "done_when": rec.get("done_when", []),
        "brief": info.get("body", ""),
    }
    if unit == "跟进":
        output["follow_mode"] = rec.get("follow_mode", "native")
    if rec.get("workdir") is not None:
        output["workdir"] = rec["workdir"]
    if is_merge_unit(unit):
        repos = _baseline_repos(
            folded, unit, rec["attempt"], output["repos"], rec.get("repo"),
        )
        output.update(_baseline_fields(forge, resolve_expected_base_branch(folded.issue), repos))
    if rec.get("branch"):
        output["branch"] = rec["branch"]
    if rec.get("problems"):
        output["problems"] = rec["problems"]
    print(json.dumps(output, ensure_ascii=False))
    return 0


def cmd_brief(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
) -> int:
    cwd = os.getcwd()
    ctx, _ = _require_management_ctx(cwd, config=config, command="brief", action_label="loop brief")
    if ctx.role != "调度":
        raise ValidationError(f"loop brief 只能由调度执行，当前目录角色为 {ctx.role!r}（I5）")

    lock_issue_ref = _resolve_action_or_issue_ref(args.action, args.issue)
    owner = require_issue_owner(config, lock_issue_ref, forge)
    wl_store = _resolve_write_log(write_log, forge=forge)
    hstore = host_store if host_store is not None else forge

    with _issue_lock_for(lock_issue_ref, write_log=wl_store, forge=forge):
        wl_store.verify_writable()
        forge.refresh()
        if hstore is not forge and hasattr(hstore, "refresh"):
            hstore.refresh()
        pre_brief_raw = forge.get_issue(lock_issue_ref)
        require_issue_not_takeover_pending(
            pre_brief_raw, owner, issue_ref=lock_issue_ref, write_log=wl_store, forge=forge, action_label="开会话"
        )
        _, pre_brief_folded = hydrate_and_fold_issue(
            forge, pre_brief_raw, owner, write_log=wl_store
        )
        require_issue_has_intake(lock_issue_ref, pre_brief_folded, action_label="开会话")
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
                return _replay_brief(forge, pre_brief_folded, info)
            assert info is not None
            unit_id = info["unit"]
            attempt = info["attempt"]
            session = info["session"]
            refs = info.get("refs", [])
            workdir = ""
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
            if not workdir and key == f"brief:{unit_id}#{attempt}" and key in pre_brief_folded.by_key:
                return _replay_brief(forge, pre_brief_folded, {
                    "key": key, "record": pre_brief_folded.by_key[key],
                    "url": pre_brief_folded.comment_url_by_key[key],
                    "body": pre_brief_folded.comment_body_by_key.get(key, ""),
                })

        issue, folded = hydrate_and_fold_issue(forge, forge.get_issue(issue_ref), owner, write_log=wl_store)
        require_issue_has_intake(issue_ref, folded, action_label="创建简报")
        if (session == "跟进") != (unit_id == "跟进"):
            raise ValidationError("跟进简报的单元与角色必须一致")
        if unit_id == "跟进":
            require_running_issue(folded)
            require_clear_follow(folded, forge, wl_store, hstore)
            toggle = folded.latest_follow_toggle()
            if not toggle or toggle["action"] != "开始" or attempt != folded.max_attempt_num("跟进") + 1:
                raise ValidationError("跟进简报须对应当前开始及下一次尝试")
            if toggle["key"] not in refs:
                refs = [*refs, toggle["key"]]
        brief_repos = resolve_brief_repos(folded)
        batch_problems = _batch_problems_for_unit(folded, unit_id, problems_override) if is_fix_batch_unit(unit_id) else None
        batch_repo = _batch_target_repo(folded, batch_problems)
        if batch_repo:
            if batch_repo not in resolve_issue_participating_repos(folded):
                raise ValidationError(f"修复目标仓 {batch_repo} 不在参与仓中")
            brief_repos = [batch_repo]
        if workdir and not args.action:
            work_ctx = parse_loop_workdir(workdir, allow_tilde_logical=True)
            if work_ctx is None or not workdir_matches_attempt(
                work_ctx, unit_id, attempt, issue_ref=folded.ref, repos=brief_repos,
            ):
                raise ValidationError(
                    f"--workdir 的工作目录单元/尝试、需求或参与仓与简报（{issue_ref}:{unit_id}#{attempt}）不一致（I5）"
                )
            if batch_repo and batch_repo not in resolve_brief_repos(folded):
                raise ValidationError(
                    f"旧式 --workdir 仅支持接单时登记的仓库。请用 loop brief --action 创建 {batch_repo} 的修复简报"
                )

        # R5-R5 & R5-R8: Branch lineage & open PR carry-over
        lineage_round, should_carry_over, prev_att_num = compute_branch_lineage(folded, unit_id, attempt)
        branch = branch_override or default_work_branch(issue, unit_id, lineage_round)
        previous = (folded.unit_attempts.get(unit_id) or {}).get(prev_att_num)
        unverified_stop = previous if previous is not None and previous.stop_unverified else None
        carried_over_pr, target_repo, prev_branch = (
            resolve_carry_over_pr(forge, issue, issue_ref, folded, unit_id, prev_att_num, branch)
            if (is_merge_unit(unit_id) and should_carry_over and prev_att_num is not None)
            else (None, "", "")
        )

        hints_repo_dir = _resolve_brief_hints_repo_dir(config, folded, unit_id, issue["repo"], batch_repo)
        title, brief_body, done_when = render_brief_body(
            folded,
            session,
            unit_id,
            attempt,
            refs,
            problems=batch_problems,
            branch=branch,
            carried_over_pr=carried_over_pr,
            repo_dir=hints_repo_dir,
            unverified_stop=unverified_stop,
        )
        if title_override:
            title = title_override

        baseline = ""
        baseline_repos: list[str] = []
        if is_merge_unit(unit_id) and key not in folded.by_key:
            baseline = resolve_expected_base_branch(issue)
            baseline_repos = _baseline_repos(folded, unit_id, attempt, brief_repos, batch_repo)
            if hasattr(forge, "assert_configured_write_repo"):
                for repo in baseline_repos:
                    forge.assert_configured_write_repo(repo, "ensure_baseline_branch", case_insensitive=ctx.is_windows)

            for repo in baseline_repos:
                source = folded.repo_track(repo).get("base_branch")
                if source and forge.get_branch_head(repo, source) is None:
                    raise ValidationError(f"仓库 {repo} 起点分支 {source!r} 不存在，未创建需求基线")

        pending_anchors = {}
        if is_merge_unit(unit_id):
            from .baseline_integrity import BASELINE_ANCHOR_REF_PREFIX, BaselineAnchorStore, extract_trusted_remote_anchors

            bl_branch = resolve_expected_base_branch(issue)
            a_store = BaselineAnchorStore(fallback_dir=_resolve_fallback_dir(wl_store, forge=forge))
            remote_anchors = extract_trusted_remote_anchors(issue, folded)
            cfg_anchors = config.get("baseline_anchors") if isinstance(config.get("baseline_anchors"), dict) else {}
            for r_name in brief_repos:
                if not isinstance(r_name, str) or not r_name.strip():
                    continue
                eff_anchor = a_store.get_anchor(issue_ref, r_name, baseline_branch=bl_branch) or remote_anchors.get(r_name)
                if not eff_anchor and isinstance(cfg_anchors.get(r_name), str) and cfg_anchors[r_name].strip():
                    eff_anchor = pending_anchors[r_name] = cfg_anchors[r_name].strip()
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
            "repos": brief_repos,
            "done_when": done_when,
        }
        if verification := freeze_verification(folded, unit_id):
            fields["verification"] = verification
        if unit_id == "跟进":
            fields["follow_mode"] = toggle.get("mode", "native")
        if workdir:
            fields["workdir"] = workdir
        if branch:
            fields["branch"] = branch
        if batch_repo:
            fields["repo"] = batch_repo
        if batch_problems is not None:
            fields["problems"] = batch_problems
        if baseline_repos or pending_anchors:
            record_entry(
                forge, config, issue_ref, "brief", fields, brief_body, cwd=cwd,
                write_log=wl_store, pre_folded=(issue, folded), dry_run=True,
                management_command=("brief", None),
            )

        for name, anchor in pending_anchors.items():
            a_store.record_anchor_immutable(issue_ref, name, bl_branch, anchor)

        results: dict[str, BaselineBranchResult] = {}
        created_repos: list[str] = []
        current_repo = ""
        try:
            for current_repo in baseline_repos:
                result = forge.ensure_baseline_branch_result(
                    current_repo, baseline, base_branch=folded.repo_track(current_repo).get("base_branch"),
                )
                results[current_repo] = result
                if result.created:
                    created_repos.append(current_repo)
            res = record_entry(
                forge, config, issue_ref, "brief", fields, brief_body, cwd=cwd,
                write_log=wl_store, management_command=("brief", None),
            )
        except (ForgeError, CommitStageError, OSError, ValidationError, ValueError) as exc:
            unknown = isinstance(exc, ForgeError) and exc.code == "branch_create_unknown"
            if not created_repos and not unknown:
                raise
            recovery = f"核对基线分支后重跑 `{_brief_retry_command(args)}`"
            details = {"baseline_branch": baseline, "created_repos": created_repos}
            if unknown:
                details["unconfirmed_repo"] = current_repo
            landed_ids = None
            if isinstance(exc, CommitStageError):
                details.update(exc.details)
                landed_ids = exc.landed_comment_ids
                if exc.recovery:
                    recovery = f"{exc.recovery}。随后{recovery}"
            raise CommitStageError(
                f"阶段 B 准备需求基线或写入简报时中断：{exc}",
                exit_code=4, stage="B", issue_ref=issue_ref, landed_comment_ids=landed_ids,
                recovery=recovery, details=details, cause=exc,
            ) from exc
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
                    fresh_issue, fresh_folded = hydrate_and_fold_issue(
                        forge, forge.get_issue(issue_ref), owner, write_log=wl_store
                    )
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
        persisted_brief = brief_body.strip()
        existing_rec: dict[str, Any] | None = None
        if res["dedup"]:
            if res["key"] in folded.by_key:
                existing_rec = folded.by_key[res["key"]]
            if res["key"] in folded.comment_body_by_key:
                persisted_brief = folded.comment_body_by_key[res["key"]]
            else:
                _, post_folded = hydrate_and_fold_issue(
                    forge, forge.get_issue(issue_ref), owner, write_log=wl_store
                )
                if existing_rec is None and res["key"] in post_folded.by_key:
                    existing_rec = post_folded.by_key[res["key"]]
                if res["key"] in post_folded.comment_body_by_key:
                    persisted_brief = post_folded.comment_body_by_key[res["key"]]
        fq_brief_out = f"{issue_ref}:{res['key']}"
        out_repos = resolve_brief_repos(folded, existing_rec or fields)
        eff_unit_out = str(existing_rec.get("stage") or unit_id) if existing_rec else unit_id
        out_new: dict[str, Any] = {
            "status": res["status"],
            "url": res["url"],
            "key": res["key"],
            "fq_key": fq_brief_out,
            "dedup": res["dedup"],
            "title": existing_rec.get("title", title) if existing_rec else title,
            "repos": out_repos,
            "workspace_mode": "worktree" if is_merge_unit(eff_unit_out) else "light",
            "claim_command": f"loop claim --brief {fq_brief_out}",
            "done_when": existing_rec.get("done_when", done_when) if existing_rec else done_when,
            "brief": persisted_brief,
        }
        if eff_unit_out == "跟进":
            out_new["follow_mode"] = (existing_rec or fields).get("follow_mode", "native")
        if existing_rec is not None:
            if existing_rec.get("workdir") is not None:
                out_new["workdir"] = existing_rec["workdir"]
        elif workdir:
            out_new["workdir"] = workdir
        if is_merge_unit(eff_unit_out):
            if existing_rec:
                baseline_repos = _baseline_repos(
                    folded, eff_unit_out, existing_rec["attempt"], out_repos, existing_rec.get("repo"),
                )
            out_new.update(_baseline_fields(forge, resolve_expected_base_branch(issue), baseline_repos, results))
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
    claim_arg = getattr(args, "claim", None)
    sess_ctx, eff_claim_id = resolve_unit_caller_context(cwd, claim_arg=claim_arg, action_label="loop ruling")
    using_claim_ctx = sess_ctx.kind == "claimed_worktree" or (
        sess_ctx.kind == "unclaimed_outside" and eff_claim_id is not None
    )
    legacy_ctx = sess_ctx.workdir_ctx if sess_ctx.kind in {"legacy_role", "legacy_unit"} else None
    if not using_claim_ctx and legacy_ctx is None:
        legacy_ctx = _require_workdir_ctx(cwd)
    if legacy_ctx is not None and legacy_ctx.role != "裁决":
        raise ValidationError(f"loop ruling 只能由裁决会话执行，当前目录角色为 {legacy_ctx.role!r}（I5/R5-S1）")
    if sess_ctx.kind == "claimed_worktree" and sess_ctx.role != "裁决":
        raise ValidationError(f"loop ruling 只能由裁决会话执行，当前认领角色为 {sess_ctx.role!r}（I5/R5-S1）")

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

        owner = require_issue_owner(config, issue_ref, forge)
        pre_ruling_raw = forge.get_issue(issue_ref)
        if legacy_ctx is not None:
            if legacy_ctx.issue_ref:
                issue_mismatch = (
                    legacy_ctx.issue_ref.lower() != issue_ref.lower()
                    if legacy_ctx.is_windows
                    else legacy_ctx.issue_ref != issue_ref
                )
                if issue_mismatch:
                    raise ValidationError(
                        f"单元会话工作目录所属需求为 {legacy_ctx.issue_ref!r}，不能写入目标需求 {issue_ref!r}（I5 R4-N12）"
                    )
            expected_workdir = brief_legacy_workdir(pre_ruling_raw, brief_rec)
            if not is_cwd_within_brief_workdir(cwd, expected_workdir):
                raise ValidationError(
                    f"当前工作目录 {cwd!r} 不在简报 {args.brief} 的 workdir {expected_workdir!r} 内（I5）"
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
        require_issue_not_takeover_pending(
            pre_ruling_raw, owner, issue_ref=issue_ref, write_log=wl_store, forge=forge, action_label="提交裁决"
        )
        _, pre_folded = hydrate_and_fold_issue(
            forge, pre_ruling_raw, owner, write_log=wl_store
        )
        require_issue_has_intake(issue_ref, pre_folded, action_label="提交裁决")
        pre_att = (pre_folded.unit_attempts.get(unit_id) or {}).get(attempt)
        if using_claim_ctx:
            assert eff_claim_id is not None and attempt is not None
            claim_rec = verify_active_claim_for_attempt(
                pre_folded,
                issue_ref=issue_ref,
                unit_id=unit_id,
                attempt=int(attempt),
                claim_id=eff_claim_id,
                ctx=sess_ctx,
                write_log=wl_store,
                forge=forge,
            )
            if claim_rec["by"] != "裁决":
                raise ValidationError(f"loop ruling 只能由裁决会话执行，当前认领角色为 {claim_rec['by']!r}（I5/R5-S1）")
        elif eff_claim_id is not None:
            assert attempt is not None
            verify_active_claim_for_attempt(
                pre_folded,
                issue_ref=issue_ref,
                unit_id=unit_id,
                attempt=int(attempt),
                claim_id=eff_claim_id,
                ctx=sess_ctx,
                write_log=wl_store,
                forge=forge,
            )
        elif pre_att is not None and getattr(pre_att, "had_any_claim", False):
            raise ValidationError(
                f"简报 {brief_rec['key']} 已有认领记录，必须通过当前有效认领（--claim 或已标记 worktree）提交裁决（I5）"
            )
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
            claim_id=eff_claim_id,
            verified_brief_rec=brief_rec,
            write_log=wl_store,
        )

    wakeup_fields = handoff_wakeup(
        event="ruling", issue_ref=issue_ref, brief_key=brief_rec["key"], record_key=res["key"],
        url=res["url"], late=bool(meta.get("late")), config=config,
    )
    if getattr(args, "json", False):
        out_rul: dict[str, Any] = {
            **wakeup_fields,
            "url": res["url"],
            "status": res["status"],
            "key": res["key"],
            "fq_key": f"{issue_ref}:{res['key']}",
            "brief": args.brief,
            "dedup": bool(res.get("dedup", False)),
            "late": bool(meta.get("late", False)),
        }
        if res.get("sync_warning"):
            out_rul["sync_warning"] = res["sync_warning"]
        print(json.dumps(out_rul, ensure_ascii=False))
    else:
        print(f"{res['url']}\t{res['status']}")
    return 0


def cmd_forbidden_session_cmd(cmd_name: str) -> int:
    """R5-S1: `loop problem` and `loop ask` are removed/forbidden."""
    if cmd_name == "problem":
        raise ValidationError("工作会话禁止直接调用 loop problem；阶段 4 请在 loop receipt 的 problems 列表中一次提交，搭档请用 loop record problem（R5-S1/I5）")
    raise ValidationError("工作会话与裁决会话禁止直接调用 loop ask；待您裁决统一由调度按裁决记录代记（R5-S1/I5）")


_WIN_CMD_META_CHARS = frozenset(' \t\r\n"&|<>^()%!')


def _quote_windows_cmd_arg(arg: str) -> str:
    if not arg:
        return '""'
    if not any(ch in _WIN_CMD_META_CHARS for ch in arg):
        return arg
    buf = ['"']
    bs_count = 0
    for ch in arg:
        if ch == "\\":
            bs_count += 1
        elif ch == '"':
            buf.append("\\" * (bs_count * 2 + 1))
            buf.append('"')
            bs_count = 0
        else:
            if bs_count:
                buf.append("\\" * bs_count)
                bs_count = 0
            buf.append(ch)
    if bs_count:
        buf.append("\\" * (bs_count * 2))
    buf.append('"')
    return "".join(buf)


def _format_cli_command(command: list[str]) -> str:
    if os.name == "nt":
        return " ".join(_quote_windows_cmd_arg(arg) for arg in command)
    return shlex.join(command)


def _retry_command_prefix(args: argparse.Namespace) -> list[str]:
    command = ["loop"]
    if getattr(args, "forge", None):
        command.extend(["--forge", str(args.forge)])
    if getattr(args, "_store_explicit", False) and getattr(args, "store", None):
        command.extend(["--store", str(args.store)])
    if getattr(args, "_config_explicit", False) and getattr(args, "config", None):
        command.extend(["--config", str(args.config)])
    if getattr(args, "host_sessions", None):
        command.extend(["--host-sessions", str(args.host_sessions)])
    if getattr(args, "host_terminate_cmd", None):
        command.extend(["--host-terminate-cmd", str(args.host_terminate_cmd)])
    return command


def _close_retry_command(args: argparse.Namespace, issue_ref: str) -> str:
    command = [*_retry_command_prefix(args), "close"]
    if args.action:
        command.extend(["--action", args.action])
    else:
        command.extend(["--issue", issue_ref])
        if args.result:
            command.extend(["--result", args.result])
        if args.reason:
            command.extend(["--reason", args.reason])
        if args.at_stage is not None:
            command.extend(["--at-stage", args.at_stage])
    if getattr(args, "all_steps", False):
        command.append("--all-steps")
    if getattr(args, "json", False):
        command.append("--json")
    return _format_cli_command(command)


_STOPLOSS_CLOSE_RESULTS = frozenset({"暂停", "放弃"})
_NON_BASELINE_RECONCILE_TAG_EXACT = frozenset(
    {"body", "host", "receipt-intents", "issue", "view", "write_log"}
)
_NON_BASELINE_RECONCILE_TAG_PREFIXES = ("brief_", "worktree_", "claim_", "patrol_")
_BASELINE_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_BASELINE_UNIT_ATTEMPT_RE = re.compile(r"^(?:\d+(?:\.\d+)?|fix-[1-9]\d*)#[1-9]\d*$")


def _is_stoploss_result(result_val: str | None) -> bool:
    return str(result_val or "") in _STOPLOSS_CLOSE_RESULTS


def _collect_stoploss_baseline_warnings(
    issue: dict[str, Any],
    folded: Any,
    *,
    forge: Any,
    wl_store: WriteLogStore,
) -> list[dict[str, Any]]:
    """Run read-only Check #2 baseline probe as a non-blocking warning snapshot for stoploss close."""
    try:
        bl_status, bl_mismatches = evaluate_issue_baseline_integrity(
            issue,
            folded,
            forge=forge,
            fallback_dir=_resolve_fallback_dir(wl_store, forge=forge),
        )
    except ForgeError as exc:
        bl_status = "unavailable"
        bl_mismatches = [
            {
                "category": "baseline_commits",
                "target": "baseline",
                "reason": f"止损收尾旁路基线完整性核验失败（已降级告警）：{exc}",
            }
        ]
    if bl_status == "pass" and not bl_mismatches:
        return []
    raw_items = bl_mismatches or [
        {
            "category": "baseline_commits",
            "target": "baseline",
            "reason": f"基线完整性旁路核验状态为 {bl_status}",
        }
    ]
    warnings: list[dict[str, Any]] = []
    for item in raw_items:
        entry = dict(item)
        entry.setdefault("category", "baseline_commits")
        entry["status"] = bl_status
        warnings.append(entry)
    return warnings


def _emit_stoploss_baseline_warnings(
    issue_ref: str,
    result_val: str,
    warnings: list[dict[str, Any]],
    *,
    seen: set[str] | None = None,
) -> list[dict[str, Any]]:
    added: list[dict[str, Any]] = []
    for item in warnings:
        sig = json.dumps(item, ensure_ascii=False, sort_keys=True)
        if seen is not None:
            if sig in seen:
                continue
            seen.add(sig)
        added.append(item)
        target = str(item.get("target") or "baseline")
        reason = str(item.get("reason") or "")
        print(
            f"WARNING: 需求 {issue_ref} 止损收尾（{result_val}）已降级基线完整性告警（{target}）：{reason}",
            file=sys.stderr,
        )
    return added


def _is_pure_baseline_reconcile_patrol(rec: dict[str, Any]) -> bool:
    if rec.get("kind") != "patrol" or rec.get("finding") != "对账不符":
        return False
    evidence = rec.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        return False
    return all(isinstance(item, dict) and item.get("category") == "baseline_commits" for item in evidence)


def _participating_repos_for_reconcile_match(issue: dict[str, Any], folded: Any) -> tuple[str, ...]:
    repos: list[str] = []

    def _add(val: Any) -> None:
        if isinstance(val, str):
            clean = val.strip().replace(":", "_")
            if clean and clean not in repos:
                repos.append(clean)

    _add(issue.get("repo"))
    for r in resolve_brief_repos(folded):
        _add(r)
    for r in (folded.intake or {}).get("repos") or []:
        _add(r)
    for st in (folded.plan or {}).get("stages") or []:
        if isinstance(st, dict):
            _add(st.get("repo"))
    return tuple(repos)


def _is_valid_direct_reconcile_scope(scope: str) -> bool:
    if scope == "close":
        return True
    if scope.startswith("close-step:"):
        step = scope[len("close-step:") :]
        return bool(step) and ":" not in step
    if scope.startswith("merge:"):
        ua = scope[len("merge:") :]
        return bool(ua) and ":" not in ua
    return False


def _is_pure_baseline_repo_target_suffix(
    issue: dict[str, Any],
    repo: str,
    suffix: str,
    expected_baseline: str,
) -> bool:
    if not suffix:
        return False
    if suffix == expected_baseline or (suffix.startswith("loop/") and is_valid_issue_baseline_branch(issue, suffix)):
        return True
    if _BASELINE_HEX_SHA_RE.fullmatch(suffix):
        return True
    if _BASELINE_UNIT_ATTEMPT_RE.fullmatch(suffix):
        return True
    if suffix == f"mainline_{repo}":
        return True
    for sep in ("#", "!"):
        prefix = f"{repo}{sep}"
        if suffix.startswith(prefix):
            num = suffix[len(prefix) :]
            if num.isdigit() and int(num) > 0:
                return True
    return False


def _is_pure_baseline_cids_tag(
    issue: dict[str, Any],
    cids_tag: str,
    participating_repos: tuple[str, ...],
) -> bool:
    if not cids_tag:
        return False
    expected_baseline = resolve_expected_base_branch(issue)
    for tok in cids_tag.split(","):
        if not tok or tok != tok.strip():
            return False
        if tok.isdigit():
            return False
        if tok in _NON_BASELINE_RECONCILE_TAG_EXACT:
            return False
        if tok.startswith(_NON_BASELINE_RECONCILE_TAG_PREFIXES):
            return False
        if tok == "baseline":
            continue
        matched_repo = False
        for repo in participating_repos:
            prefix = f"{repo}_"
            if tok.startswith(prefix) and _is_pure_baseline_repo_target_suffix(
                issue, repo, tok[len(prefix) :], expected_baseline
            ):
                matched_repo = True
                break
        if matched_repo:
            continue
        return False
    return True


def _resolve_patrol_for_bell(
    issue: dict[str, Any],
    owner: str,
    patrol_key: str,
    *,
    bell_cid: int,
    logged_entries: Mapping[int, Mapping[str, Any]],
) -> dict[str, Any] | None:
    """Resolve the unique active, write-log-verified patrol matching `patrol_key` strictly prior to `bell_cid`."""
    owner_comments_by_cid: dict[int, dict[str, Any]] = {}
    parsed_before_bell: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    trusted_void_pairs_all: list[tuple[int, int]] = []
    trusted_void_pairs_before_bell: list[tuple[int, int]] = []
    untrusted_voids_before_bell: list[tuple[int, int | None]] = []

    def _digest_verified(
        cid: int, comment: dict[str, Any], expected_kind: str, expected_key: str | None = None
    ) -> bool:
        entry = logged_entries.get(cid)
        return (
            isinstance(entry, Mapping)
            and entry.get("kind") == expected_kind
            and (expected_key is None or entry.get("key") == expected_key)
            and entry.get("digest") == content_digest(str(comment.get("body", "")))
        )

    for comment in issue.get("comments") or []:
        if not isinstance(comment, dict):
            continue
        cid = comment.get("id")
        if isinstance(cid, bool) or not isinstance(cid, int) or cid <= 0 or comment.get("author") != owner:
            continue
        owner_comments_by_cid[cid] = comment
        parsed = parse_comment_record(comment)
        if not isinstance(parsed, dict):
            continue
        if cid < bell_cid:
            parsed_before_bell.append((cid, comment, parsed))
        if parsed.get("kind") == "void" and parsed.get("by") == "搭档":
            raw_target = parsed.get("comment")
            target = (
                raw_target
                if (not isinstance(raw_target, bool) and isinstance(raw_target, int) and raw_target > 0)
                else None
            )
            if target is not None and _digest_verified(cid, comment, "void"):
                trusted_void_pairs_all.append((cid, target))
                if cid < bell_cid:
                    trusted_void_pairs_before_bell.append((cid, target))
            elif cid < bell_cid:
                untrusted_voids_before_bell.append((cid, target))

    relevant_cids: set[int] = {
        cid
        for cid, _, parsed in parsed_before_bell
        if parsed.get("kind") == "patrol" and parsed.get("key") == patrol_key
    }
    void_edges_before_bell: list[tuple[int, int]] = [
        *trusted_void_pairs_before_bell,
        *((cid, target) for cid, target in untrusted_voids_before_bell if target is not None),
    ]
    for cid, entry in logged_entries.items():
        if isinstance(cid, bool) or not isinstance(cid, int) or cid <= 0 or cid >= bell_cid or not isinstance(entry, Mapping):
            continue
        ekind, ekey = entry.get("kind"), entry.get("key")
        if ekind == "patrol" and ekey == patrol_key:
            relevant_cids.add(cid)
        elif ekind == "void":
            raw = ekey[5:] if isinstance(ekey, str) and ekey.startswith("void:") else ""
            if raw.isascii() and raw.isdigit() and not raw.startswith("0"):
                void_edges_before_bell.append((cid, int(raw)))
            else:
                relevant_cids.add(cid)

    while True:
        added = {
            v_cid
            for v_cid, target_cid in void_edges_before_bell
            if target_cid in relevant_cids and v_cid not in relevant_cids
        }
        if not added:
            break
        relevant_cids.update(added)

    for cid in relevant_cids:
        entry = logged_entries.get(cid)
        if isinstance(entry, Mapping):
            comment = owner_comments_by_cid.get(cid)
            if comment is None or entry.get("digest") != content_digest(str(comment.get("body", ""))):
                return None

    voided_before_bell, _ = evaluate_void_chain(trusted_void_pairs_before_bell)
    voided_global, _ = evaluate_void_chain(trusted_void_pairs_all)
    for v_cid, target in untrusted_voids_before_bell:
        if v_cid in voided_global and (
            v_cid in voided_before_bell or (target is not None and target not in relevant_cids)
        ):
            continue
        return None

    active_matches = [
        (cid, comment, parsed)
        for cid, comment, parsed in parsed_before_bell
        if cid not in voided_before_bell
        and parsed.get("kind") == "patrol"
        and parsed.get("key") == patrol_key
    ]
    if len(active_matches) != 1:
        return None
    match_cid, match_comment, match_parsed = active_matches[0]
    return match_parsed if _digest_verified(match_cid, match_comment, "patrol", patrol_key) else None


def _find_pure_baseline_reconcile_void_targets(
    issue: dict[str, Any],
    folded: Any,
    owner: str,
    *,
    wl_store: WriteLogStore,
) -> list[tuple[int, str, str]]:
    """Return ordered `(comment_id, record_key, kind)` targets strictly limited to pure `baseline_commits`
    reconcile bells and patrols (bells ordered BEFORE patrols for crash-safe idempotent retry)."""
    unvoided_patrols = list(getattr(folded, "reconcile_patrols", None) or [])
    unvoided_bells = list(getattr(folded, "reconcile_bells", None) or [])
    if not unvoided_patrols and not unvoided_bells:
        return []

    logged_entries = wl_store.load_issue_entries(folded.ref)
    pure_patrol_keys = {
        str(p["key"])
        for p in unvoided_patrols
        if p.get("key") and _is_pure_baseline_reconcile_patrol(p)
    }
    participating_repos = _participating_repos_for_reconcile_match(issue, folded)
    prefix = f"reconcile-mismatch:{folded.ref}:"

    def _bell_patrol_is_pure(pkey: str, *, bell_cid: int) -> bool:
        resolved = _resolve_patrol_for_bell(
            issue, owner, pkey, bell_cid=bell_cid, logged_entries=logged_entries
        )
        return resolved is not None and _is_pure_baseline_reconcile_patrol(resolved)

    def _bell_is_pure_baseline(bell: dict[str, Any], *, bell_cid: int) -> bool:
        for_val = str(bell.get("for") or "")
        if not for_val.startswith(prefix):
            return False
        bell_refs = bell.get("refs")
        if isinstance(bell_refs, list):
            for ref_item in bell_refs:
                if (
                    isinstance(ref_item, str)
                    and ref_item.startswith("patrol:")
                    and not _bell_patrol_is_pure(ref_item, bell_cid=bell_cid)
                ):
                    return False
        rest = for_val[len(prefix) :]
        if rest.startswith("patrol:"):
            return _bell_patrol_is_pure(rest, bell_cid=bell_cid)
        if ":" not in rest:
            return False
        scope, cids_tag = rest.rsplit(":", 1)
        if not _is_valid_direct_reconcile_scope(scope):
            return False
        return _is_pure_baseline_cids_tag(issue, cids_tag, participating_repos)

    targets: list[tuple[int, str, str]] = []
    seen_cids: set[int] = set()

    for bell in unvoided_bells:
        bkey = str(bell.get("key") or "")
        if not bkey:
            continue
        cid = folded.comment_id_by_key.get(bkey)
        if isinstance(cid, bool) or not isinstance(cid, int) or cid <= 0 or cid in seen_cids:
            continue
        if not _bell_is_pure_baseline(bell, bell_cid=cid):
            continue
        seen_cids.add(cid)
        targets.append((cid, bkey, "bell"))

    for patrol in unvoided_patrols:
        pkey = str(patrol.get("key") or "")
        if not pkey or pkey not in pure_patrol_keys:
            continue
        cid = folded.comment_id_by_key.get(pkey)
        if isinstance(cid, bool) or not isinstance(cid, int) or cid <= 0 or cid in seen_cids:
            continue
        seen_cids.add(cid)
        targets.append((cid, pkey, "patrol"))

    return targets


def _issue_max_comment_id(issue: dict[str, Any]) -> int:
    return max(
        (
            int(c["id"])
            for c in issue.get("comments", [])
            if isinstance(c, dict) and isinstance(c.get("id"), int) and not isinstance(c.get("id"), bool)
        ),
        default=0,
    )


class _CaptureAddCommentForge:
    """Transparent proxy that captures the exact rendered comment body sent to `add_comment`."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.sent_body: str | None = None

    def add_comment(self, issue_ref: str, body: str, *args: Any, **kwargs: Any) -> Any:
        self.sent_body = body
        return self._inner.add_comment(issue_ref, body, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _probe_and_reconcile_sent_comment(
    forge: Any,
    issue_ref: str,
    owner: str,
    wl_store: WriteLogStore,
    *,
    pre_max_cid: int,
    sent_body: str | None,
) -> tuple[str, dict[str, Any] | None]:
    """After a `sent != False` POST timeout, re-read remote comments to prove landed vs absent.

    Compares the remote comment verbatim (modulo CRLF normalization) against the exact rendered
    body sent to `add_comment`, binding send-time title, `at`, `refs`, `stage`, and visible body.

    Returns:
      - `("recovered", res_dict)` when the exact newly-landed comment was found and appended to `write_log`.
      - `("absent", None)` when POST was never attempted or re-read confirmed zero new owner comments landed.
      - `("uncertain", None)` when re-read failed or found unexpected/ambiguous new owner comments.
    """
    if sent_body is None:
        return "absent", None

    try:
        forge.refresh()
        fresh_issue = forge.get_issue(issue_ref)
    except (ForgeError, OSError):
        return "uncertain", None

    new_owner_comments: list[tuple[int, dict[str, Any], dict[str, Any] | None]] = []
    for comment in fresh_issue.get("comments") or []:
        if not isinstance(comment, dict):
            continue
        cid = comment.get("id")
        if isinstance(cid, bool) or not isinstance(cid, int) or cid <= pre_max_cid:
            continue
        if comment.get("author") != owner:
            continue
        parsed = parse_comment_record(comment)
        new_owner_comments.append((cid, comment, parsed if isinstance(parsed, dict) else None))

    if not new_owner_comments:
        return "absent", None

    expected_norm = sent_body.replace("\r\n", "\n")
    matched = [
        (cid, c, p)
        for cid, c, p in new_owner_comments
        if p is not None
        and isinstance(c.get("body"), str)
        and c["body"].replace("\r\n", "\n") == expected_norm
    ]
    if len(matched) == 1 and len(new_owner_comments) == 1:
        cid, comment, parsed = matched[0]
        assert parsed is not None
        try:
            _append_write_log(issue_ref, comment, parsed, write_log=wl_store)
        except OSError as exc:
            raise CommitStageError(
                f"阶段 B 远端评论 #{cid} 已落盘但补记本机写入日志失败（{issue_ref}）：{exc}",
                exit_code=4,
                stage="B",
                issue_ref=issue_ref,
                landed_comment_ids=[cid],
                recovery=f"请核对平台评论 #{cid} 并修复本机写入日志后执行 `loop reconcile --issue {issue_ref}`",
                cause=exc,
            ) from exc
        return "recovered", {
            "url": str(comment.get("url") or ""),
            "key": str(parsed.get("key") or ""),
            "status": "新记",
            "dedup": False,
            "record": parsed,
            "comment_id": cid,
        }
    return "uncertain", None


def _record_close_with_sent_recovery(
    forge: Any,
    config: dict[str, Any],
    *,
    issue_ref: str,
    owner: str,
    fields: dict[str, Any],
    close_body: str,
    cwd: str,
    wl_store: WriteLogStore,
    close_mgmt_cmd: tuple[str, str | None],
    pre_close_max_cid: int,
    committed_duplicates: list[int],
    retry_cmd: str,
    all_steps: bool,
    completed_steps: list[str] | None = None,
    landed_comment_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Post a `close` record while capturing exact sent content for fail-closed timeout readback."""
    capture_forge = _CaptureAddCommentForge(forge)
    step_list = list(completed_steps) if completed_steps is not None else []
    landed_ids = list(landed_comment_ids) if landed_comment_ids is not None else []
    try:
        return record_entry(
            capture_forge,
            config,
            issue_ref,
            "close",
            fields,
            close_body,
            cwd=cwd,
            skip_sync=True,
            write_log=wl_store,
            management_command=close_mgmt_cmd,
        )
    except CommitStageError as exc:
        if all_steps:
            exc.details.setdefault("completed_steps", step_list)
            exc.details.setdefault("failed_step", "close_record")
            exc.details.setdefault("retry_cmd", retry_cmd)
            for cid in landed_ids:
                if cid not in exc.landed_comment_ids:
                    exc.landed_comment_ids.append(cid)
        if committed_duplicates:
            exc.details["committed_duplicate_ids"] = committed_duplicates
        raise
    except (ForgeNetworkError, ForgeRateLimitError) as exc:
        if getattr(exc, "sent", None) is False:
            if not all_steps:
                raise
            raise CommitStageError(
                f"阶段 B 收尾写入因网络/限流中断（{issue_ref}）：{exc}。补救路径：原样重跑 `{retry_cmd}`",
                exit_code=3,
                stage="B",
                issue_ref=issue_ref,
                landed_comment_ids=landed_ids,
                recovery=f"原样重跑 `{retry_cmd}`",
                details={"completed_steps": step_list, "failed_step": "close_record", "retry_cmd": retry_cmd},
                cause=exc,
            ) from exc
        probe_state, recovered_close = _probe_and_reconcile_sent_comment(
            forge,
            issue_ref,
            owner,
            wl_store,
            pre_max_cid=pre_close_max_cid,
            sent_body=capture_forge.sent_body,
        )
        if probe_state == "recovered" and recovered_close is not None:
            return recovered_close
        if probe_state == "absent":
            if not all_steps:
                raise
            raise CommitStageError(
                f"阶段 B 收尾写入因网络/限流中断（已确认远端未落盘，{issue_ref}）：{exc}。补救路径：原样重跑 `{retry_cmd}`",
                exit_code=3,
                stage="B",
                issue_ref=issue_ref,
                landed_comment_ids=landed_ids,
                recovery=f"原样重跑 `{retry_cmd}`",
                details={"completed_steps": step_list, "failed_step": "close_record", "retry_cmd": retry_cmd},
                cause=exc,
            ) from exc
        uncertain_recovery = (
            f"收尾记录远端写回状态未明（可能已落盘但未记本机写入日志），"
            f"请先核对远端评论再执行 `loop reconcile --issue {issue_ref}` 后处理"
        )
        uncertain_details: dict[str, Any] = (
            {"completed_steps": step_list, "failed_step": "close_record", "retry_cmd": retry_cmd}
            if all_steps
            else {"committed_duplicate_ids": committed_duplicates, "retry_cmd": retry_cmd}
        )
        raise CommitStageError(
            f"阶段 B 收尾写入响应超时且状态未明（{issue_ref}）：{exc}。补救路径：{uncertain_recovery}",
            exit_code=4,
            stage="B",
            issue_ref=issue_ref,
            landed_comment_ids=landed_ids,
            recovery=uncertain_recovery,
            details=uncertain_details,
            cause=exc,
        ) from exc
    except ForgeError as exc:
        if not all_steps:
            raise
        recovery = f"修复异常后核对远端状态并原样重跑 `{retry_cmd}`"
        raise CommitStageError(
            f"阶段 B 收尾写入失败（{issue_ref}）：{exc}。补救路径：{recovery}",
            exit_code=4,
            stage="B",
            issue_ref=issue_ref,
            landed_comment_ids=landed_ids,
            recovery=recovery,
            details={
                "completed_steps": step_list,
                "failed_step": "close_record",
                "retry_cmd": retry_cmd,
                "committed_duplicate_ids": committed_duplicates,
            },
            cause=exc,
        ) from exc
    except OSError as exc:
        recovery = (
            f"修复异常后核对远端状态并原样重跑 `{retry_cmd}`"
            if all_steps
            else f"修复磁盘或权限后执行 `loop sync --issue {issue_ref}` 核对写入，再原样重试收尾"
        )
        err_details: dict[str, Any] = (
            {
                "completed_steps": step_list,
                "failed_step": "close_record",
                "retry_cmd": retry_cmd,
                "committed_duplicate_ids": committed_duplicates,
            }
            if all_steps
            else {"committed_duplicate_ids": committed_duplicates}
        )
        raise CommitStageError(
            f"阶段 B 收尾写入失败（{issue_ref}）：{exc}。补救路径：{recovery}",
            exit_code=4,
            stage="B",
            issue_ref=issue_ref,
            landed_comment_ids=landed_ids,
            recovery=recovery,
            details=err_details,
            cause=exc,
        ) from exc


def _baseline_void(target_cid: int, target_key: str, result_val: str) -> tuple[dict[str, Any], str]:
    void_key = f"void:{target_cid}"
    void_reason = f"搭档止损收尾（{result_val}）自动消解历史纯基线对账异常记录（{target_key}）"
    meta = {
        "key": void_key,
        "comment": target_cid,
        "reason": void_reason,
        "stage": "",
        "refs": [],
    }
    body = f"经搭档止损收尾（{result_val}）自动作废历史纯基线对账异常评论 #{target_cid}（{target_key}）"
    return meta, body


def _preflight_voids(
    targets: list[tuple[int, str, str]], result_val: str, forge: Any, config: dict[str, Any],
    issue_ref: str, cwd: str, wl_store: WriteLogStore,
) -> None:
    for cid, key, _ in targets:
        meta, body = _baseline_void(cid, key, result_val)
        record_entry(forge, config, issue_ref, "void", meta, body, cwd=cwd, dry_run=True,
                     write_log=wl_store, management_command=("void", None))


def _void_pure_baseline_reconcile_comments(
    forge: Any,
    config: dict[str, Any],
    *,
    caller_role: str,
    issue_ref: str,
    result_val: str,
    targets: list[tuple[int, str, str]],
    cwd: str,
    wl_store: WriteLogStore,
    landed_comment_ids: list[int],
    initial_max_cid: int,
    completed_steps: list[str] | None = None,
    retry_cmd: str | None = None,
    wrote_so_far: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """Atomically record standard partner `void:<cid>` entries for pure-baseline reconcile alerts (I5 partner-only)."""
    if caller_role != "搭档" or not targets:
        return [], wrote_so_far
    owner = require_issue_owner(config, issue_ref, forge)
    voided: list[dict[str, Any]] = []
    wrote_any = wrote_so_far
    pre_max_cid = max([initial_max_cid, *landed_comment_ids], default=0)
    rec_hint = f"原样重跑 `{retry_cmd}`" if retry_cmd else f"核对远端评论后重试 `loop close --issue {issue_ref}`"
    for target_cid, target_key, target_kind in targets:
        void_key = f"void:{target_cid}"
        meta, body = _baseline_void(target_cid, target_key, result_val)
        capture_forge = _CaptureAddCommentForge(forge)
        try:
            v_res = record_entry(
                capture_forge,
                config,
                issue_ref,
                "void",
                meta,
                body,
                cwd=cwd,
                skip_sync=True,
                write_log=wl_store,
                management_command=("void", None),
            )
        except CommitStageError as exc:
            if completed_steps is not None:
                exc.details.setdefault("completed_steps", list(completed_steps))
            exc.details.setdefault("failed_step", "void_baseline_reconcile")
            if retry_cmd:
                exc.details.setdefault("retry_cmd", retry_cmd)
            for lcid in landed_comment_ids:
                if lcid not in exc.landed_comment_ids:
                    exc.landed_comment_ids.append(lcid)
            raise
        except (ForgeNetworkError, ForgeRateLimitError) as exc:
            details: dict[str, Any] = {"failed_step": "void_baseline_reconcile", "target_comment_id": target_cid}
            if completed_steps is not None:
                details["completed_steps"] = list(completed_steps)
            if retry_cmd:
                details["retry_cmd"] = retry_cmd
            if getattr(exc, "sent", None) is False:
                raise CommitStageError(
                    f"阶段 B 自动作废历史纯基线对账记录 #{target_cid} 在发送前中断（{issue_ref}）：{exc}。补救路径：{rec_hint}",
                    exit_code=3,
                    stage="B",
                    issue_ref=issue_ref,
                    landed_comment_ids=list(landed_comment_ids),
                    recovery=rec_hint,
                    details=details,
                    cause=exc,
                ) from exc
            try:
                probe_state, recovered_res = _probe_and_reconcile_sent_comment(
                    forge,
                    issue_ref,
                    owner,
                    wl_store,
                    pre_max_cid=pre_max_cid,
                    sent_body=capture_forge.sent_body,
                )
            except CommitStageError as rec_exc:
                if completed_steps is not None:
                    rec_exc.details.setdefault("completed_steps", list(completed_steps))
                rec_exc.details.setdefault("failed_step", "void_baseline_reconcile")
                if retry_cmd:
                    rec_exc.details.setdefault("retry_cmd", retry_cmd)
                for lcid in landed_comment_ids:
                    if lcid not in rec_exc.landed_comment_ids:
                        rec_exc.landed_comment_ids.append(lcid)
                raise
            if probe_state == "recovered" and recovered_res is not None:
                v_res = recovered_res
            elif probe_state == "absent":
                raise CommitStageError(
                    f"阶段 B 自动作废历史纯基线对账记录 #{target_cid} 写回失败（已确认远端未落盘，{issue_ref}）：{exc}。补救路径：{rec_hint}",
                    exit_code=3,
                    stage="B",
                    issue_ref=issue_ref,
                    landed_comment_ids=list(landed_comment_ids),
                    recovery=rec_hint,
                    details=details,
                    cause=exc,
                ) from exc
            else:
                uncertain_recovery = (
                    f"自动作废评论 #{target_cid} 的远端写回状态未明（可能已落盘但未记本机写入日志），"
                    f"请先核对远端评论确认 `{void_key}` 是否已落盘，再执行 `loop reconcile --issue {issue_ref}` 核对后处理"
                )
                raise CommitStageError(
                    f"阶段 B 自动作废历史纯基线对账记录 #{target_cid} 响应超时且状态未明（{issue_ref}）：{exc}。补救路径：{uncertain_recovery}",
                    exit_code=4,
                    stage="B",
                    issue_ref=issue_ref,
                    landed_comment_ids=list(landed_comment_ids),
                    recovery=uncertain_recovery,
                    details=details,
                    cause=exc,
                ) from exc
        except (ForgeError, OSError) as exc:
            exit_c = 4 if wrote_any else 3
            details = {"failed_step": "void_baseline_reconcile", "target_comment_id": target_cid}
            if completed_steps is not None:
                details["completed_steps"] = list(completed_steps)
            if retry_cmd:
                details["retry_cmd"] = retry_cmd
            raise CommitStageError(
                f"阶段 B 自动作废历史纯基线对账记录 #{target_cid} 失败（{issue_ref}）：{exc}。补救路径：{rec_hint}",
                exit_code=exit_c,
                stage="B",
                issue_ref=issue_ref,
                landed_comment_ids=list(landed_comment_ids),
                recovery=rec_hint,
                details=details,
                cause=exc,
            ) from exc
        if not v_res.get("dedup"):
            wrote_any = True
            if v_res.get("comment_id") is not None:
                new_cid = int(v_res["comment_id"])
                landed_comment_ids.append(new_cid)
                pre_max_cid = max(pre_max_cid, new_cid)
            if completed_steps is not None:
                completed_steps.append(void_key)
        voided.append(
            {
                "comment_id": target_cid,
                "target_key": target_key,
                "target_kind": target_kind,
                "void_key": str(v_res["key"]),
                "void_comment_id": v_res.get("comment_id"),
                "status": str(v_res["status"]),
            }
        )
    return voided, wrote_any


def _cmd_close_all_steps(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    ctx: Any,
    close_mgmt_cmd: tuple[str, str | None],
    cwd: str,
    issue_ref: str,
    wl_store: WriteLogStore,
    hstore: Any,
) -> int:
    """D4.3: Single-lock stepwise close execution reusing Table A4 evaluation at every step."""
    owner = require_issue_owner(config, issue_ref, forge)
    retry_cmd = _close_retry_command(args, issue_ref)
    completed_steps: list[str] = []
    landed_comment_ids: list[int] = []
    all_worktree_warnings: list[Any] = []
    all_baseline_warnings: list[dict[str, Any]] = []
    seen_baseline_warn_sigs: set[str] = set()
    voided_baseline_comments: list[dict[str, Any]] = []
    wrote_this_call = False

    pre_issue, pre_folded = hydrate_and_fold_issue(
        forge,
        forge.get_issue(issue_ref),
        owner,
        write_log=wl_store,
        force_mainline_check=(args.result == "完成" or bool(args.action and args.action.endswith(":完成"))),
    )
    require_issue_has_intake(issue_ref, pre_folded, action_label="收尾关闭")

    requested_result: str | None = None
    reason_val: str = ""
    refs: list[str] = []
    need_write_close_record = False
    close_status = "已存在"
    close_key = ""
    close_url = ""

    if args.action:
        if args.action.startswith(f"close:{issue_ref}:"):
            requested_result = args.action.split(":", 2)[2]
            if pre_folded.close is not None:
                existing_result = str(pre_folded.close.get("result") or "")
                if existing_result != requested_result:
                    raise ValidationError(
                        f"需求 {issue_ref} 已有收尾记录（result={existing_result!r}），与请求 {requested_result!r} 冲突，拒绝覆盖"
                    )
                close_key = str(pre_folded.close.get("key") or "")
                close_url = str(pre_folded.comment_url_by_key.get(close_key, ""))
            else:
                st, resolved_issue, act = _recheck_action(
                    forge, config, args.action, args.issue, host_store=hstore, write_log=wl_store
                )
                issue_ref = resolved_issue
                if st == "已失效":
                    print(json.dumps({"status": "已失效", "action": args.action, "all_steps": True}, ensure_ascii=False))
                    return 0
                if st == "已存在":
                    assert act is not None
                    rec_c = act.get("record") or {}
                    existing_result = str(rec_c.get("result") or "")
                    if existing_result != requested_result:
                        raise ValidationError(
                            f"需求 {issue_ref} 已有收尾记录（result={existing_result!r}），与请求 {requested_result!r} 冲突，拒绝覆盖"
                        )
                    close_key = str(act.get("key") or "")
                    close_url = str(act.get("url") or "")
                else:
                    assert act is not None
                    requested_result = str(act["result"])
                    reason_val = str(act["reason"])
                    refs = list(act.get("refs") or [])
                    need_write_close_record = True
        elif args.action.startswith(f"close-step:{issue_ref}:"):
            if pre_folded.close is None:
                print(json.dumps({"status": "已失效", "action": args.action, "all_steps": True}, ensure_ascii=False))
                return 0
            requested_result = str(pre_folded.close.get("result") or "")
            close_key = str(pre_folded.close.get("key") or "")
            close_url = str(pre_folded.comment_url_by_key.get(close_key, ""))
        else:
            st, resolved_issue, _ = _recheck_action(
                forge, config, args.action, args.issue, host_store=hstore, write_log=wl_store
            )
            issue_ref = resolved_issue
            if st == "已失效":
                print(json.dumps({"status": "已失效", "action": args.action, "all_steps": True}, ensure_ascii=False))
                return 0
            raise ValidationError(f"--action {args.action!r} 不是收尾动作，无法配合 --all-steps 执行")
    else:
        requested_result = str(args.result)
        reason_val = str(args.reason)
        if pre_folded.close is not None:
            existing_result = str(pre_folded.close.get("result") or "")
            if existing_result != requested_result:
                raise ValidationError(
                    f"需求 {issue_ref} 已有收尾记录（result={existing_result!r}），与请求的 result={requested_result!r} 冲突，拒绝覆盖"
                )
            close_key = str(pre_folded.close.get("key") or "")
            close_url = str(pre_folded.comment_url_by_key.get(close_key, ""))
        else:
            need_write_close_record = True

    result_val = requested_result or ""
    is_stoploss_close = _is_stoploss_result(result_val)

    if need_write_close_record:
        issue, folded = hydrate_and_fold_issue(
            forge,
            forge.get_issue(issue_ref),
            owner,
            write_log=wl_store,
            force_mainline_check=(result_val == "完成"),
        )
        require_issue_has_intake(issue_ref, folded, action_label="记收尾")
        if result_val == "完成":
            host_snapshot = hstore.query_sessions() if hasattr(hstore, "query_sessions") else None
            d1_errs = check_d1_completion_conditions(folded, host_snapshot)
            if d1_errs:
                raise ValidationError(
                    "不满足完成收尾（D1 / R5-R1）前置条件，拒收 result=完成（中途收尾只允许 暂停 或 放弃）："
                    + "；".join(d1_errs)
                )

        try:
            report = reconcile_issue(
                issue,
                owner,
                write_log=wl_store,
                forge=forge,
                config=config,
                check_body=True,
                check_host=False,
                check_baseline=not is_stoploss_close,
            )
        except CommitStageError as exc:
            exc.details.setdefault("completed_steps", list(completed_steps))
            exc.details.setdefault("failed_step", "close_record")
            exc.details.setdefault("retry_cmd", retry_cmd)
            raise
        except (ForgeNetworkError, ForgeRateLimitError) as exc:
            raise CommitStageError(
                f"阶段 B 收尾前对账因网络/限流中断（{issue_ref}）：{exc}。补救路径：原样重跑 `{retry_cmd}`",
                exit_code=3,
                stage="B",
                issue_ref=issue_ref,
                landed_comment_ids=landed_comment_ids,
                recovery=f"原样重跑 `{retry_cmd}`",
                details={"completed_steps": list(completed_steps), "failed_step": "close_record", "retry_cmd": retry_cmd},
                cause=exc,
            ) from exc
        except (ForgeError, OSError) as exc:
            raise CommitStageError(
                f"阶段 B 收尾前对账失败（{issue_ref}）：{exc}。补救路径：排查异常后原样重跑 `{retry_cmd}`",
                exit_code=3,
                stage="B",
                issue_ref=issue_ref,
                landed_comment_ids=landed_comment_ids,
                recovery=f"排查异常后原样重跑 `{retry_cmd}`",
                details={"completed_steps": list(completed_steps), "failed_step": "close_record", "retry_cmd": retry_cmd},
                cause=exc,
            ) from exc
        if not report.ok:
            raise ValidationError(f"本机写入日志对账不符，拒绝记收尾：{report.mismatches}")
        if report.warnings:
            all_worktree_warnings.extend(report.warnings)

        cur = current_stage_obj(folded)
        at_stage = args.at_stage if args.at_stage is not None else (cur["id"] if cur else "")
        fields = {
            "stage": "",
            "refs": refs,
            "result": result_val,
            "reason": reason_val,
            "at_stage": at_stage,
        }
        close_body = f"收尾（{result_val}）：{reason_val}"
        dry_res = record_entry(
            forge,
            config,
            issue_ref,
            "close",
            fields,
            close_body,
            cwd=cwd,
            skip_sync=True,
            dry_run=True,
            write_log=wl_store,
            pre_folded=(issue, folded),
            management_command=close_mgmt_cmd,
        )
        void_targets = (
            _find_pure_baseline_reconcile_void_targets(issue, folded, owner, wl_store=wl_store)
            if (
                ctx.role == "搭档"
                and not args.action
                and is_stoploss_close
                and (folded.close is None or str(folded.close.get("result") or "") == result_val)
            )
            else []
        )
        _preflight_voids(void_targets, result_val, forge, config, issue_ref, cwd, wl_store)
        if is_stoploss_close:
            bl_warns = _collect_stoploss_baseline_warnings(issue, folded, forge=forge, wl_store=wl_store)
            all_baseline_warnings.extend(
                _emit_stoploss_baseline_warnings(issue_ref, result_val, bl_warns, seen=seen_baseline_warn_sigs)
            )
        try:
            wl_store.verify_writable()
            committed_duplicates = commit_pending_duplicates(wl_store, report.pending_duplicates, issue_ref=issue_ref)
            if result_val == "完成" and dry_res["key"] not in folded.by_key:
                record_pre_close_mainline_observations(issue, folded, forge=forge, write_log=wl_store)
        except CommitStageError as exc:
            exc.details.setdefault("completed_steps", list(completed_steps))
            exc.details.setdefault("failed_step", "close_record")
            exc.details.setdefault("retry_cmd", retry_cmd)
            raise
        except (ForgeNetworkError, ForgeRateLimitError) as exc:
            raise CommitStageError(
                f"阶段 B 收尾前本地状态准备因网络/限流中断（{issue_ref}）：{exc}。补救路径：原样重跑 `{retry_cmd}`",
                exit_code=3,
                stage="B",
                issue_ref=issue_ref,
                landed_comment_ids=landed_comment_ids,
                recovery=f"原样重跑 `{retry_cmd}`",
                details={"completed_steps": list(completed_steps), "failed_step": "close_record", "retry_cmd": retry_cmd},
                cause=exc,
            ) from exc
        except (ForgeError, OSError) as exc:
            raise CommitStageError(
                f"阶段 B 收尾前本地状态准备失败（{issue_ref}）：{exc}。补救路径：排查异常后原样重跑 `{retry_cmd}`",
                exit_code=3,
                stage="B",
                issue_ref=issue_ref,
                landed_comment_ids=landed_comment_ids,
                recovery=f"排查异常后原样重跑 `{retry_cmd}`",
                details={"completed_steps": list(completed_steps), "failed_step": "close_record", "retry_cmd": retry_cmd},
                cause=exc,
            ) from exc
        pre_close_max_cid = _issue_max_comment_id(issue)
        res = _record_close_with_sent_recovery(
            forge,
            config,
            issue_ref=issue_ref,
            owner=owner,
            fields=fields,
            close_body=close_body,
            cwd=cwd,
            wl_store=wl_store,
            close_mgmt_cmd=close_mgmt_cmd,
            pre_close_max_cid=pre_close_max_cid,
            committed_duplicates=committed_duplicates,
            retry_cmd=retry_cmd,
            all_steps=True,
            completed_steps=completed_steps,
            landed_comment_ids=landed_comment_ids,
        )
        close_status = str(res["status"])
        close_key = str(res["key"])
        close_url = str(res["url"])
        if not res.get("dedup"):
            wrote_this_call = True
            completed_steps.append("close_record")
            if res.get("comment_id") is not None:
                landed_comment_ids.append(int(res["comment_id"]))
        # Persist `close` before auto-voiding pure-baseline alerts so an interrupted void never reopens scheduling.
        if void_targets:
            voided_now, wrote_this_call = _void_pure_baseline_reconcile_comments(
                forge,
                config,
                caller_role=ctx.role,
                issue_ref=issue_ref,
                result_val=result_val,
                targets=void_targets,
                cwd=cwd,
                wl_store=wl_store,
                landed_comment_ids=landed_comment_ids,
                initial_max_cid=pre_close_max_cid,
                completed_steps=completed_steps,
                retry_cmd=retry_cmd,
                wrote_so_far=wrote_this_call,
            )
            voided_baseline_comments.extend(voided_now)
    elif ctx.role == "搭档" and not args.action and is_stoploss_close:
        pre_void_targets = _find_pure_baseline_reconcile_void_targets(
            pre_issue, pre_folded, owner, wl_store=wl_store
        )
        if pre_void_targets:
            _preflight_voids(pre_void_targets, result_val, forge, config, issue_ref, cwd, wl_store)
            report_pre = reconcile_issue(
                pre_issue,
                owner,
                write_log=wl_store,
                forge=forge,
                config=config,
                check_body=True,
                check_host=False,
                check_baseline=False,
            )
            if not report_pre.ok:
                raise ValidationError(f"本机写入日志对账不符，拒绝自动消解历史基线对账异常：{report_pre.mismatches}")
            if report_pre.warnings:
                all_worktree_warnings.extend(report_pre.warnings)
            wl_store.verify_writable()
            if report_pre.pending_duplicates:
                commit_pending_duplicates(wl_store, report_pre.pending_duplicates, issue_ref=issue_ref)
            voided_now, wrote_this_call = _void_pure_baseline_reconcile_comments(
                forge,
                config,
                caller_role=ctx.role,
                issue_ref=issue_ref,
                result_val=result_val,
                targets=pre_void_targets,
                cwd=cwd,
                wl_store=wl_store,
                landed_comment_ids=landed_comment_ids,
                initial_max_cid=_issue_max_comment_id(pre_issue),
                completed_steps=completed_steps,
                retry_cmd=retry_cmd,
                wrote_so_far=wrote_this_call,
            )
            voided_baseline_comments.extend(voided_now)
            bl_pre_warns = _collect_stoploss_baseline_warnings(pre_issue, pre_folded, forge=forge, wl_store=wl_store)
            all_baseline_warnings.extend(
                _emit_stoploss_baseline_warnings(
                    issue_ref, result_val, bl_pre_warns, seen=seen_baseline_warn_sigs
                )
            )

    ended = False
    next_required: str | None = None
    pending_actions: list[dict[str, Any]] = []
    pending_waiting: list[dict[str, Any]] = []

    for _ in range(8):
        try:
            issue_cur, folded_cur, lifecycle, actions, waiting, _ = recheck_close_all_steps_state(
                forge,
                config,
                issue_ref,
                write_log=wl_store,
                host_store=hstore,
                force_mainline_check=(result_val == "完成"),
            )
        except CommitStageError as exc:
            exc.details.setdefault("completed_steps", list(completed_steps))
            exc.details.setdefault("failed_step", "recheck")
            exc.details.setdefault("retry_cmd", retry_cmd)
            for cid in landed_comment_ids:
                if cid not in exc.landed_comment_ids:
                    exc.landed_comment_ids.append(cid)
            raise
        except (ForgeNetworkError, ForgeRateLimitError) as exc:
            raise CommitStageError(
                f"阶段 B 收尾推进重检因网络/限流中断（{issue_ref}）：{exc}。补救路径：原样重跑 `{retry_cmd}`",
                exit_code=3,
                stage="B",
                issue_ref=issue_ref,
                landed_comment_ids=landed_comment_ids,
                recovery=f"原样重跑 `{retry_cmd}`",
                details={"completed_steps": list(completed_steps), "failed_step": "recheck", "retry_cmd": retry_cmd},
                cause=exc,
            ) from exc
        except (ForgeError, OSError) as exc:
            exit_c = 4 if wrote_this_call else 3
            raise CommitStageError(
                f"阶段 B 收尾推进重检失败（{issue_ref}）：{exc}。补救路径：原样重跑 `{retry_cmd}`",
                exit_code=exit_c,
                stage="B",
                issue_ref=issue_ref,
                landed_comment_ids=landed_comment_ids,
                recovery=f"原样重跑 `{retry_cmd}`",
                details={"completed_steps": list(completed_steps), "failed_step": "recheck", "retry_cmd": retry_cmd},
                cause=exc,
            ) from exc

        if lifecycle == "已结束":
            ended = True
            next_required = None
            break

        if lifecycle == "复盘中":
            ended = False
            next_required = "retro"
            pending_actions = actions
            pending_waiting = waiting
            break

        if lifecycle != "收尾中":
            ended = False
            next_required = "blocked"
            pending_actions = actions
            pending_waiting = waiting
            break

        step_act = next(
            (
                a
                for a in actions
                if a.get("type") == "收尾步骤" and a.get("step") in {"close_issue", "label_retro", "label_done"}
            ),
            None,
        )
        if step_act is None:
            has_stop_or_session_wait = any(
                a.get("type") == "结束会话" or a.get("step") == "follow_stop_record" for a in actions
            ) or any(w.get("on") in {"会话", "巡检"} for w in waiting)
            ended = False
            next_required = "stop_sessions" if has_stop_or_session_wait else "blocked"
            pending_actions = actions
            pending_waiting = waiting
            break

        step = str(step_act["step"])
        is_mark_ended = step == "label_done" or step_act.get("label_add") == "loop:已结束"
        step_result_val = str((folded_cur.close or {}).get("result") or result_val or "")
        step_is_stoploss = _is_stoploss_result(step_result_val)
        try:
            report_step = reconcile_issue(
                issue_cur,
                owner,
                write_log=wl_store,
                forge=forge,
                config=config,
                host_store=hstore,
                check_body=True,
                check_host=is_mark_ended,
                check_baseline=not step_is_stoploss,
                check_worktrees=True,
                require_all_worktrees_cleaned=is_mark_ended,
            )
        except CommitStageError as exc:
            exc.details.setdefault("completed_steps", list(completed_steps))
            exc.details.setdefault("failed_step", step)
            exc.details.setdefault("retry_cmd", retry_cmd)
            for cid in landed_comment_ids:
                if cid not in exc.landed_comment_ids:
                    exc.landed_comment_ids.append(cid)
            raise
        except (ForgeNetworkError, ForgeRateLimitError) as exc:
            raise CommitStageError(
                f"阶段 B 收尾步骤 {step} 对账因网络/限流中断（{issue_ref}）：{exc}。补救路径：原样重跑 `{retry_cmd}`",
                exit_code=3,
                stage="B",
                issue_ref=issue_ref,
                landed_comment_ids=landed_comment_ids,
                recovery=f"原样重跑 `{retry_cmd}`",
                details={"completed_steps": list(completed_steps), "failed_step": step, "retry_cmd": retry_cmd},
                cause=exc,
            ) from exc
        except (ForgeError, OSError) as exc:
            exit_c = 4 if wrote_this_call else 3
            raise CommitStageError(
                f"阶段 B 收尾步骤 {step} 对账失败（{issue_ref}）：{exc}。补救路径：排查异常后原样重跑 `{retry_cmd}`",
                exit_code=exit_c,
                stage="B",
                issue_ref=issue_ref,
                landed_comment_ids=landed_comment_ids,
                recovery=f"排查异常后原样重跑 `{retry_cmd}`",
                details={"completed_steps": list(completed_steps), "failed_step": step, "retry_cmd": retry_cmd},
                cause=exc,
            ) from exc
        if report_step.warnings:
            all_worktree_warnings.extend(report_step.warnings)
        if not report_step.ok:
            msg = f"收尾步骤 {step} 对账或清理核验未通过：{report_step.mismatches}"
            if not wrote_this_call:
                raise ValidationError(f"{msg}。处理后请原样重跑 `{retry_cmd}`")
            raise CommitStageError(
                f"{msg}。补救路径：处理上述对账/清理项后原样重跑 `{retry_cmd}`",
                exit_code=4,
                stage="B",
                issue_ref=issue_ref,
                landed_comment_ids=landed_comment_ids,
                recovery=f"处理对账/清理项后原样重跑 `{retry_cmd}`",
                details={
                    "completed_steps": list(completed_steps),
                    "failed_step": step,
                    "mismatches": list(report_step.mismatches),
                    "retry_cmd": retry_cmd,
                },
            )
        if step_is_stoploss:
            bl_step_warns = _collect_stoploss_baseline_warnings(
                issue_cur, folded_cur, forge=forge, wl_store=wl_store
            )
            all_baseline_warnings.extend(
                _emit_stoploss_baseline_warnings(
                    issue_ref, step_result_val, bl_step_warns, seen=seen_baseline_warn_sigs
                )
            )

        try:
            if report_step.pending_duplicates:
                commit_pending_duplicates(wl_store, report_step.pending_duplicates, issue_ref=issue_ref)
            if step == "close_issue":
                forge.update_issue(issue_ref, state="closed")
            else:
                labels = set(issue_cur.get("labels", []))
                if step_act.get("label_remove"):
                    labels.discard(step_act["label_remove"])
                if step_act.get("label_add"):
                    labels.add(step_act["label_add"])
                forge.update_issue(issue_ref, labels=sorted(labels))
                if is_mark_ended:
                    all_worktree_warnings.extend(reclaim_worktrees(issue_ref, write_log=wl_store, folded=folded_cur))
                    _, purge_errors = purge_claim_indices_for_issue(
                        issue_ref,
                        fallback_dir=_resolve_fallback_dir(wl_store, forge=forge),
                        write_log=wl_store,
                        forge=forge,
                    )
                    if purge_errors:
                        print(
                            f"WARNING: 需求 {issue_ref} 打上 loop:已结束 后清理本机认领索引部分失败：{'；'.join(purge_errors)}",
                            file=sys.stderr,
                        )
        except CommitStageError as exc:
            exc.details.setdefault("completed_steps", list(completed_steps))
            exc.details.setdefault("failed_step", step)
            exc.details.setdefault("retry_cmd", retry_cmd)
            for cid in landed_comment_ids:
                if cid not in exc.landed_comment_ids:
                    exc.landed_comment_ids.append(cid)
            raise
        except (ForgeNetworkError, ForgeRateLimitError) as exc:
            raise CommitStageError(
                f"阶段 B 执行收尾步骤 {step} 因网络/限流中断（{issue_ref}）：{exc}。补救路径：原样重跑 `{retry_cmd}`",
                exit_code=3,
                stage="B",
                issue_ref=issue_ref,
                landed_comment_ids=landed_comment_ids,
                recovery=f"原样重跑 `{retry_cmd}`",
                details={"completed_steps": list(completed_steps), "failed_step": step, "retry_cmd": retry_cmd},
                cause=exc,
            ) from exc
        except (ForgeError, OSError) as exc:
            exit_c = 4 if wrote_this_call else 3
            raise CommitStageError(
                f"阶段 B 执行收尾步骤 {step} 失败（{issue_ref}）：{exc}。补救路径：排查异常后原样重跑 `{retry_cmd}`",
                exit_code=exit_c,
                stage="B",
                issue_ref=issue_ref,
                landed_comment_ids=landed_comment_ids,
                recovery=f"排查异常后原样重跑 `{retry_cmd}`",
                details={"completed_steps": list(completed_steps), "failed_step": step, "retry_cmd": retry_cmd},
                cause=exc,
            ) from exc

        wrote_this_call = True
        completed_steps.append(step)

    sync_warn = _try_nonfatal_sync(forge, issue_ref, owner, config=config, write_log=wl_store) if wrote_this_call else None
    if ended:
        out_status = "已结束"
    elif next_required == "retro":
        out_status = "待复盘"
    elif next_required == "stop_sessions":
        out_status = "待停会话"
    else:
        out_status = close_status

    out_all: dict[str, Any] = {
        "status": out_status,
        "issue": issue_ref,
        "all_steps": True,
        "result": result_val,
        "key": close_key,
        "url": close_url,
        "completed_steps": completed_steps,
        "ended": ended,
        "next_required": next_required,
    }
    if not ended:
        out_all["retry_cmd"] = retry_cmd
        if pending_actions:
            out_all["pending_actions"] = pending_actions
        if pending_waiting:
            out_all["waiting"] = pending_waiting
    if ctx.role == "搭档" and not args.action:
        if ended:
            sched_needed = False
            sched_reason = f"需求 {issue_ref} 已完成全部收尾步骤并标记 loop:已结束"
        elif next_required == "retro":
            sched_needed = True
            sched_reason = f"需求 {issue_ref} 已打上 loop:待复盘，需调度推进复盘会话"
        elif next_required == "stop_sessions":
            sched_needed = True
            sched_reason = f"需求 {issue_ref} 尚有未停妥会话，需调度停会后继续收尾"
        else:
            sched_needed = True
            sched_reason = f"需求 {issue_ref} 收尾待继续推进（next_required={next_required}）"
        out_all["wakeup"] = build_wakeup_signals(
            config=config,
            cwd=cwd,
            scheduler_needed=sched_needed,
            scheduler_reason=sched_reason,
            issue_ref=issue_ref,
            record_key=close_key or None,
        )
    if all_worktree_warnings:
        out_all["worktree_warnings"] = all_worktree_warnings
    if all_baseline_warnings:
        out_all["baseline_warnings"] = all_baseline_warnings
    if voided_baseline_comments:
        out_all["voided_baseline_reconcile_comments"] = voided_baseline_comments
    if sync_warn:
        out_all["sync_warning"] = sync_warn
    print(json.dumps(out_all, ensure_ascii=False))
    return 0


def cmd_close(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
) -> int:
    """5.1 & B4: loop close 只记收尾一条记录；带 --action 时也可执行表 A4 的单个收尾步骤（关 issue / 打标签）。"""
    cwd = os.getcwd()
    ctx, _ = _require_management_ctx(
        cwd,
        config=config,
        command="close",
        action=args.action,
        result=args.result,
        action_label="loop close",
    )
    close_mgmt_cmd: tuple[str, str | None] = ("close", "action" if args.action else "result")
    if ctx.role not in {"搭档", "调度"}:
        raise ValidationError(f"loop close 只能由搭档或调度执行，当前目录角色为 {ctx.role!r}（I5）")

    if args.action and args.result:
        raise ValidationError("loop close 的 --action 与 --result 互斥，请勿同时提供")
    if args.action and ctx.role != "调度":
        raise ValidationError(f"带 --action 执行收尾动作只能由调度运行，当前目录角色为 {ctx.role!r}（I5）")
    if not args.action and (not args.issue or not args.result or not args.reason):
        raise ValidationError("loop close 需要 --action，或同时提供 --issue / --result / --reason")

    lock_issue_ref = canonicalize_issue_ref(_resolve_action_or_issue_ref(args.action, args.issue))
    owner = require_issue_owner(config, lock_issue_ref, forge)
    wl_store = _resolve_write_log(write_log, forge=forge)
    hstore = host_store if host_store is not None else forge

    with _issue_lock_for(lock_issue_ref, write_log=wl_store, forge=forge):
        wl_store.verify_writable()
        forge.refresh()
        if hstore is not forge and hasattr(hstore, "refresh"):
            hstore.refresh()
        pre_close_raw = forge.get_issue(lock_issue_ref)
        require_issue_not_takeover_pending(
            pre_close_raw, owner, issue_ref=lock_issue_ref, write_log=wl_store, forge=forge, action_label="收尾关闭"
        )
        _, pre_close_folded = hydrate_and_fold_issue(
            forge, pre_close_raw, owner, write_log=wl_store
        )
        require_issue_has_intake(lock_issue_ref, pre_close_folded, action_label="收尾关闭")
        guard = outbound_guard(config, lock_issue_ref, participants=resolve_issue_participating_repos(pre_close_folded))
        labels = set(pre_close_raw.get("labels") or [])
        needs_retro = is_retro_on(pre_close_folded.plan) and not _is_retro_ended(pre_close_folded)
        if needs_retro and "loop:待复盘" not in labels:
            assert_no_remote_local_path_leaks({"labels": sorted(labels | {"loop:待复盘"})}, guard=guard)
        final_labels = sorted((labels - {"loop:待复盘"}) | {"loop:已结束"})
        assert_no_remote_local_path_leaks({"labels": final_labels}, guard=guard)
        if getattr(args, "all_steps", False):
            return _cmd_close_all_steps(
                args,
                forge,
                config,
                ctx=ctx,
                close_mgmt_cmd=close_mgmt_cmd,
                cwd=cwd,
                issue_ref=lock_issue_ref,
                wl_store=wl_store,
                hstore=hstore,
            )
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
                issue, folded_step = hydrate_and_fold_issue(forge, forge.get_issue(issue_ref), owner, write_log=wl_store)
                require_issue_has_intake(issue_ref, folded_step, action_label="执行收尾步骤")
                is_mark_ended = step == "label_done" or act.get("label_add") == "loop:已结束"
                step_result_val = str((folded_step.close or {}).get("result") or "")
                step_is_stoploss = _is_stoploss_result(step_result_val)
                report_step = reconcile_issue(
                    issue,
                    owner,
                    write_log=wl_store,
                    forge=forge,
                    config=config,
                    host_store=hstore,
                    check_body=True,
                    check_host=is_mark_ended,
                    check_baseline=not step_is_stoploss,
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
                        write_log=wl_store, guard=guard,
                    )
                    out_mismatch: dict[str, Any] = {
                        "status": "对账不符",
                        "closed": False,
                        "step": step,
                        "bell_key": bell_res["key"],
                        "mismatches": report_step.mismatches,
                    }
                    if report_step.warnings:
                        out_mismatch["worktree_warnings"] = report_step.warnings
                    print(json.dumps(out_mismatch, ensure_ascii=False))
                    return 0
                step_baseline_warnings: list[dict[str, Any]] = []
                if step_is_stoploss:
                    bl_step_warns = _collect_stoploss_baseline_warnings(
                        issue, folded_step, forge=forge, wl_store=wl_store
                    )
                    step_baseline_warnings = _emit_stoploss_baseline_warnings(
                        issue_ref, step_result_val, bl_step_warns
                    )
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
                    if is_mark_ended:
                        report_step.warnings.extend(reclaim_worktrees(issue_ref, write_log=wl_store, folded=folded_step))
                        _, purge_errors = purge_claim_indices_for_issue(
                            issue_ref,
                            fallback_dir=_resolve_fallback_dir(wl_store, forge=forge),
                            write_log=wl_store,
                            forge=forge,
                        )
                        if purge_errors:
                            print(
                                f"WARNING: 需求 {issue_ref} 打上 loop:已结束 后清理本机认领索引部分失败：{'；'.join(purge_errors)}",
                                file=sys.stderr,
                            )
                sync_warn = _try_nonfatal_sync(forge, issue_ref, owner, config=config, write_log=wl_store)
                out_step: dict[str, Any] = {"status": "新记", "step": step, "issue": issue_ref}
                if report_step.warnings:
                    out_step["worktree_warnings"] = report_step.warnings
                if step_baseline_warnings:
                    out_step["baseline_warnings"] = step_baseline_warnings
                if sync_warn:
                    out_step["sync_warning"] = sync_warn
                print(json.dumps(out_step, ensure_ascii=False))
                return 0

            result_val = act["result"]
            reason_val = act["reason"]
            refs = list(act.get("refs") or [])
        else:
            result_val = args.result
            reason_val = args.reason
            refs = []

        issue, folded = hydrate_and_fold_issue(
            forge,
            forge.get_issue(issue_ref),
            owner,
            write_log=wl_store,
            force_mainline_check=(result_val == "完成"),
        )
        require_issue_has_intake(issue_ref, folded, action_label="记收尾")

        reuse_existing_close = False
        if not args.action and folded.close is not None:
            existing_result = str(folded.close.get("result") or "")
            if existing_result != result_val:
                raise ValidationError(
                    f"需求 {issue_ref} 已有收尾记录（result={existing_result!r}），与请求的 result={result_val!r} 冲突，拒绝覆盖"
                )
            reuse_existing_close = True

        # R5-R1 / Astra B2: Check unified D1 (incl. unstopped mainline & available H6) BEFORE any reconciliation bell
        # write so invalid `close(result="完成")` always rejects rc=1 with zero Git/write-log mutations.
        if result_val == "完成" and not reuse_existing_close:
            host_snapshot = hstore.query_sessions() if hasattr(hstore, "query_sessions") else None
            d1_errs = check_d1_completion_conditions(folded, host_snapshot)
            if d1_errs:
                raise ValidationError(
                    "不满足完成收尾（D1 / R5-R1）前置条件，拒收 result=完成（中途收尾只允许 暂停 或 放弃）："
                    + "；".join(d1_errs)
                )

        is_stoploss_close = _is_stoploss_result(result_val)
        report = reconcile_issue(
            issue,
            owner,
            write_log=wl_store,
            forge=forge,
            config=config,
            check_body=True,
            check_host=False,
            check_baseline=not is_stoploss_close,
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
                    write_log=wl_store, guard=guard,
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

        fields: dict[str, Any] | None = None
        close_body = ""
        dry_res: dict[str, Any] | None = None
        if not reuse_existing_close:
            cur = current_stage_obj(folded)
            at_stage = args.at_stage if args.at_stage is not None else (cur["id"] if cur else "")
            fields = {
                "stage": "",
                "refs": refs,
                "result": result_val,
                "reason": reason_val,
                "at_stage": at_stage,
            }
            close_body = f"收尾（{result_val}）：{reason_val}"
            dry_res = record_entry(
                forge,
                config,
                issue_ref,
                "close",
                fields,
                close_body,
                cwd=cwd,
                skip_sync=True,
                dry_run=True,
                write_log=wl_store,
                pre_folded=(issue, folded),
                management_command=close_mgmt_cmd,
            )

        close_baseline_warnings: list[dict[str, Any]] = []
        if is_stoploss_close:
            bl_warns = _collect_stoploss_baseline_warnings(issue, folded, forge=forge, wl_store=wl_store)
            close_baseline_warnings = _emit_stoploss_baseline_warnings(issue_ref, result_val, bl_warns)
        void_targets = (
            _find_pure_baseline_reconcile_void_targets(issue, folded, owner, wl_store=wl_store)
            if (ctx.role == "搭档" and not args.action and is_stoploss_close)
            else []
        )
        _preflight_voids(void_targets, result_val, forge, config, issue_ref, cwd, wl_store)
        landed_close_ids: list[int] = []
        voided_baseline_comments: list[dict[str, Any]] = []
        retry_cmd_single = _close_retry_command(args, issue_ref)
        pre_close_max_cid = _issue_max_comment_id(issue)

        if reuse_existing_close:
            assert folded.close is not None
            existing_close_key = str(folded.close.get("key") or "")
            res = {
                "status": "已存在",
                "url": str(folded.comment_url_by_key.get(existing_close_key, "")),
                "key": existing_close_key,
                "dedup": True,
                "record": folded.close,
                "comment_id": folded.comment_id_by_key.get(existing_close_key),
            }
            if void_targets:
                wl_store.verify_writable()
                commit_pending_duplicates(wl_store, report.pending_duplicates, issue_ref=issue_ref)
            wrote_close = False
        else:
            assert fields is not None and dry_res is not None
            wl_store.verify_writable()
            committed_duplicates = commit_pending_duplicates(wl_store, report.pending_duplicates, issue_ref=issue_ref)
            if result_val == "完成" and dry_res["key"] not in folded.by_key:
                record_pre_close_mainline_observations(issue, folded, forge=forge, write_log=wl_store)
            res = _record_close_with_sent_recovery(
                forge,
                config,
                issue_ref=issue_ref,
                owner=owner,
                fields=fields,
                close_body=close_body,
                cwd=cwd,
                wl_store=wl_store,
                close_mgmt_cmd=close_mgmt_cmd,
                pre_close_max_cid=pre_close_max_cid,
                committed_duplicates=committed_duplicates,
                retry_cmd=retry_cmd_single,
                all_steps=False,
            )
            wrote_close = not res.get("dedup")
            if wrote_close and res.get("comment_id") is not None:
                landed_close_ids.append(int(res["comment_id"]))
        # Persist `close` before auto-voiding pure-baseline alerts so an interrupted void never reopens scheduling.
        if void_targets:
            voided_baseline_comments, _ = _void_pure_baseline_reconcile_comments(
                forge,
                config,
                caller_role=ctx.role,
                issue_ref=issue_ref,
                result_val=result_val,
                targets=void_targets,
                cwd=cwd,
                wl_store=wl_store,
                landed_comment_ids=landed_close_ids,
                initial_max_cid=pre_close_max_cid,
                completed_steps=["close_record"] if wrote_close else [],
                retry_cmd=retry_cmd_single,
                wrote_so_far=wrote_close,
            )
        sync_warn = _try_nonfatal_sync(forge, issue_ref, owner, config=config, write_log=wl_store)
        out_close: dict[str, Any] = {"status": res["status"], "url": res["url"], "key": res["key"]}
        if ctx.role == "搭档" and not args.action:
            out_close["wakeup"] = build_wakeup_signals(
                config=config,
                cwd=cwd,
                scheduler_needed=True,
                scheduler_reason=f"需求已记收尾（{result_val}，{res['status']}），需调度执行关单与收尾步骤",
                issue_ref=issue_ref,
                record_key=str(res.get("key") or "") or None,
            )
        if report.warnings:
            out_close["worktree_warnings"] = report.warnings
        if close_baseline_warnings:
            out_close["baseline_warnings"] = close_baseline_warnings
        if voided_baseline_comments:
            out_close["voided_baseline_reconcile_comments"] = voided_baseline_comments
        if sync_warn:
            out_close["sync_warning"] = sync_warn
        print(json.dumps(out_close, ensure_ascii=False))
        return 0


def _stop_trigger_at(refs: list[str], brief: str, by_key: Mapping[str, Any]) -> str | None:
    times = (_parse_iso_utc(by_key.get(ref, {}).get("at")) for ref in refs if ref != brief)
    latest = max((at for at in times if at is not None), default=None)
    return latest.isoformat() if latest is not None else None


def _host_running(snap: HostSessionSnapshot, fq_brief: str) -> bool:
    return snap.trusted and snap.sessions.get(fq_brief, {}).get("state") == "running"


def _host_confirmed_stopped(snap: HostSessionSnapshot | None, fq_brief: str, attempt=None) -> bool:
    if not snap or not snap.trusted or _host_running(snap, fq_brief):
        return False
    if attempt and (attempt.brief or {}).get("follow_mode") == "external":
        entry = snap.sessions.get(fq_brief, {})
        return entry.get("state") == "exited" and not (
            entry.get("background_active") or entry.get("active_background_tasks")
        )
    return True


def _verify_stop_snapshot(
    store: Any, snap: HostSessionSnapshot, trigger_at: str | None, fq_brief: str,
) -> tuple[HostSessionSnapshot | None, dict[str, Any] | None]:
    if not isinstance(store, FileHostSessionStore):
        return snap, None
    def freshness(snapshot):
        result = store.is_snapshot_fresh_for_stop(snapshot, trigger_at=trigger_at)
        if result[0] and ":brief:跟进#" in fq_brief:
            return store.is_snapshot_fresh_for_stop(snapshot)
        return result

    fresh, age, reason = freshness(snap)
    if fresh and not (store.supports_refresh and _host_running(snap, fq_brief)):
        return snap, None
    diagnostic = reason or "快照仍显示会话运行中"
    if store.supports_refresh:
        ok, error = store.try_refresh_external_snapshot()
        if ok:
            snap = store.query_sessions()
            fresh, age, reason = freshness(snap)
            if fresh:
                return snap, None
            diagnostic = reason or "刷新后快照不可信"
        elif error:
            diagnostic += f"，{error}"
    if age is not None:
        diagnostic += f"，快照账龄 {age:.1f} 秒"
    return None, {
        "snapshot_stale": True, "snapshot_age_seconds": age,
        "snapshot_updated_at": snap.updated_at, "snapshot_diagnostic": diagnostic,
    }


def _apply_post_stop_claim_release(
    *,
    issue_ref: str,
    local_brief_key: str,
    fq_brief: str,
    unit_id: str,
    attempt: int | None,
    folded: Any,
    host_snap: Any,
    wl_store: WriteLogStore,
    forge: Any,
) -> dict[str, Any]:
    """D4.2/D4.3: After `stopped` is recorded, release local claim markers ONLY when host confirms exited;
    when host snapshot is untrusted, keep markers & Guard intact and emit `loop claim --release` hint."""
    fb_dir = _resolve_fallback_dir(wl_store, forge=forge)
    local_indices = find_claim_indices_for_brief(
        issue_ref, local_brief_key, fallback_dir=fb_dir, write_log=wl_store, forge=forge
    )
    ua = (getattr(folded, "unit_attempts", None) or {}).get(unit_id, {}).get(attempt) if attempt is not None else None
    had_platform_claim = bool(ua is not None and getattr(ua, "had_any_claim", False))
    if not local_indices and not had_platform_claim:
        return {
            "claim_release_required": False,
            "claim_release_hint": None,
        }

    trusted = bool(getattr(host_snap, "trusted", False))

    hint_cmd = f"loop claim --release --brief {fq_brief}"
    if _host_confirmed_stopped(host_snap, fq_brief, ua):
        released_claims: list[dict[str, Any]] = []
        release_warnings: list[str] = []
        for idx_p, data in local_indices:
            if data.get("released_at"):
                continue
            try:
                rel_info = release_claim_local(idx_p, data, allow_corrupt_marker=False)
            except (OSError, ValidationError) as exc:
                msg = f"释放认领 {data.get('claim_id')} 失败（不影响 stopped 收尾）：{exc}"
                release_warnings.append(msg)
                print(f"WARNING: {msg}；可手动执行 `{hint_cmd}`", file=sys.stderr)
                continue
            released_claims.append(
                {
                    "claim_id": data.get("claim_id"),
                    "fq_claim_id": f"{issue_ref}:{data.get('claim_id')}",
                    **rel_info,
                }
            )
        extra: dict[str, Any] = {
            "claim_release_required": bool(release_warnings),
            "claim_release_hint": hint_cmd if release_warnings else None,
        }
        gc_warnings = reclaim_worktrees(issue_ref, write_log=wl_store, brief=local_brief_key, folded=folded)
        if gc_warnings:
            extra["worktree_warnings"] = gc_warnings
        if released_claims:
            extra["released_claims"] = released_claims
        if release_warnings:
            extra["claim_release_warnings"] = release_warnings
        return extra

    has_unreleased_worktree = False
    has_unreleased_light = False
    if local_indices:
        for _, data in local_indices:
            mode_val = str(data.get("mode") or "")
            raw_mp = data.get("marker_path")
            if mode_val == "worktree":
                if not data.get("released_at"):
                    has_unreleased_worktree = True
                elif isinstance(raw_mp, str) and raw_mp.strip():
                    m_status, _ = is_claim_marker_owned_by(
                        Path(raw_mp),
                        issue_ref=issue_ref,
                        local_claim_id=str(data.get("claim_id") or ""),
                        worktree_root=data.get("worktree_root"),
                        main_checkout=data.get("main_checkout") if isinstance(data.get("main_checkout"), str) else None,
                    )
                    if m_status in {"owned", "corrupt"}:
                        has_unreleased_worktree = True
            elif not data.get("released_at"):
                has_unreleased_light = True
    elif had_platform_claim:
        platform_claims = getattr(ua, "claims", None) or ()
        if any(str(c.get("mode") or "") == "worktree" for c in platform_claims):
            has_unreleased_worktree = True
        else:
            has_unreleased_light = True

    if not has_unreleased_worktree and not has_unreleased_light:
        return {
            "claim_release_required": False,
            "claim_release_hint": None,
        }

    reason_prefix = "宿主状态不可信" if not trusted else "宿主显示会话仍在运行"
    if has_unreleased_worktree:
        print(
            f"提示：{reason_prefix}，已保留 {fq_brief} 的工作区认领标记与 Guard 拦截；"
            f"确认会话已停止后可执行 `{hint_cmd}` 释放标记。",
            file=sys.stderr,
        )
        return {
            "claim_marker_retained": True,
            "claim_release_required": True,
            "claim_release_hint": hint_cmd,
        }
    print(
        f"提示：{reason_prefix}，已保留 {fq_brief} 的本机认领缓存；"
        f"确认会话已停止后可执行 `{hint_cmd}` 释放。",
        file=sys.stderr,
    )
    return {
        "claim_release_required": True,
        "claim_release_hint": hint_cmd,
    }


_STOP_RECHECK_SECONDS = 0.2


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
    ctx, _ = _require_management_ctx(cwd, config=config, command="stop", action_label="loop stop")
    if ctx.role != "调度":
        raise ValidationError(f"loop stop 只能由调度执行，当前目录角色为 {ctx.role!r}（I5）")

    lock_issue_ref = _resolve_action_or_issue_ref(args.action, args.issue)
    owner = require_issue_owner(config, lock_issue_ref, forge)
    wl_store = _resolve_write_log(write_log, forge=forge)
    hstore = host_store if host_store is not None else forge

    with _issue_lock_for(lock_issue_ref, write_log=wl_store, forge=forge):
        wl_store.verify_writable()
        forge.refresh()
        pre_stop_raw = forge.get_issue(lock_issue_ref)
        require_issue_not_takeover_pending(
            pre_stop_raw, owner, issue_ref=lock_issue_ref, write_log=wl_store, forge=forge, action_label="结束会话"
        )
        _, stop_folded = hydrate_and_fold_issue(
            forge, pre_stop_raw, owner, write_log=wl_store
        )
        require_issue_has_intake(lock_issue_ref, stop_folded, action_label="结束会话")
        st, issue_ref, info = _recheck_action(
            forge, config, args.action, args.issue, host_store=hstore, write_log=wl_store
        )
        if st == "已失效":
            print(json.dumps({"status": "已失效", "stopped": False, "action": args.action}, ensure_ascii=False))
            return 0
        if st == "已存在":
            assert info is not None
            rec_exist = info.get("record") if isinstance(info.get("record"), dict) else {}
            out_exist: dict[str, Any] = {
                "status": "已存在",
                "stopped": True,
                "authority_revoked": True,
                "host_verified": rec_exist.get("host_verified") is not False,
                "claim_release_required": False,
                "claim_release_hint": None,
                "url": info["url"],
                "key": info["key"],
            }
            exist_brief = str(
                rec_exist.get("brief")
                or (info["key"][len("stopped:") :] if str(info.get("key") or "").startswith("stopped:") else "")
            )
            exist_unit = str(rec_exist.get("stage") or "")
            exist_att = rec_exist.get("attempt") if isinstance(rec_exist.get("attempt"), int) else None
            if exist_brief:
                fb_dir_exist = _resolve_fallback_dir(wl_store, forge=forge)
                has_local_exist = bool(
                    find_claim_indices_for_brief(
                        issue_ref, exist_brief, fallback_dir=fb_dir_exist, write_log=wl_store, forge=forge
                    )
                )
                ua_exist = (
                    (stop_folded.unit_attempts.get(exist_unit) or {}).get(exist_att)
                    if exist_unit and exist_att is not None
                    else None
                )
                if (isinstance(hstore, FileHostSessionStore) or has_local_exist
                        or (ua_exist is not None and getattr(ua_exist, "had_any_claim", False))):
                    if hstore is not forge and hasattr(hstore, "refresh"):
                        hstore.refresh()
                    exist_snap = hstore.query_sessions() if hasattr(hstore, "query_sessions") else None
                    exist_fq = f"{issue_ref}:{exist_brief}"
                    if exist_snap is not None:
                        exist_snap, diagnostic = _verify_stop_snapshot(hstore, exist_snap, rec_exist.get("at"), exist_fq)
                        if diagnostic:
                            out_exist.update(diagnostic)
                    out_exist["host_verified"] = _host_confirmed_stopped(exist_snap, exist_fq, ua_exist)
                    out_exist.update(
                        _apply_post_stop_claim_release(
                            issue_ref=issue_ref,
                            local_brief_key=exist_brief,
                            fq_brief=exist_fq,
                            unit_id=exist_unit,
                            attempt=exist_att,
                            folded=stop_folded,
                            host_snap=exist_snap,
                            wl_store=wl_store,
                            forge=forge,
                        )
                    )
            print(json.dumps(out_exist, ensure_ascii=False))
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

        for_tag = f"stop-fail:{issue_ref}:{unit_id}#{attempt}"
        bell_fields = {
            "key": f"bell:{for_tag}",
            "stage": unit_id,
            "attempt": attempt,
            "refs": [local_brief_key],
            "to": "搭档",
            "for": for_tag,
        }
        fail_msg = f"宿主结束会话 {fq_brief} 失败（查宿主状态仍在运行），请搭档排查处理后作废本门铃"
        stopped_fields = {
            "key": f"stopped:{local_brief_key}",
            "stage": unit_id,
            "attempt": attempt,
            "brief": local_brief_key,
            "reason": reason,
            "refs": refs,
        }
        verified_body = f"调度已结束会话 {fq_brief} 并查宿主状态确认已不在运行：{reason}"
        unverified_body = f"调度已撤销会话 {fq_brief} 的写权限（宿主状态未查）：{reason}"
        guard = outbound_guard(config, issue_ref, participants=resolve_issue_participating_repos(stop_folded))
        if guard.rules:
            for kind, fields, body in (
                ("stopped", stopped_fields, verified_body),
                ("stopped", {**stopped_fields, "host_verified": False}, unverified_body),
                ("bell", bell_fields, fail_msg),
            ):
                record_entry(forge, config, issue_ref, kind, fields, body, cwd=cwd, write_log=wl_store,
                             dry_run=True, allow_stop_cmd=True, pre_folded=(pre_stop_raw, stop_folded),
                             management_command=("stop", None))

        for retry in (False, True):
            if retry:
                time.sleep(_STOP_RECHECK_SECONDS)
            if not retry or getattr(hstore, "supports_termination", True):
                hstore.terminate_session(fq_brief)
            hstore.refresh()
            host_snap = hstore.query_sessions()
            if not _host_running(host_snap, fq_brief):
                break

        trigger_at = _stop_trigger_at(refs, local_brief_key, stop_folded.by_key)
        host_snap, stale = _verify_stop_snapshot(hstore, host_snap, trigger_at, fq_brief)
        if stale:
            print(
                f"{stale['snapshot_diagnostic']}。请刷新 --host-sessions 指向的快照后重试，"
                f"或设置 {ENV_HOST_REFRESH_CMD} / host_refresh_cmd 自动刷新。",
                file=sys.stderr,
            )
            retry_cmd = [*_retry_command_prefix(args), "stop", "--action", args.action]
            print(json.dumps({
                "status": "待刷新快照重试", "host_verified": False, "stopped": False, "authority_revoked": False,
                "retryable": True, "retry_after_seconds": 30, **stale,
                "recovery_cmd": _format_cli_command(retry_cmd),
            }, ensure_ascii=False))
            return 3

        if _host_running(host_snap, fq_brief):
            res = record_entry(
                forge,
                config,
                issue_ref,
                "bell",
                bell_fields,
                fail_msg,
                cwd=cwd,
                write_log=wl_store,
                management_command=("stop", None),
            )
            out_fail: dict[str, Any] = {
                "status": res["status"],
                "stopped": False,
                "authority_revoked": False,
                "host_verified": True,
                "claim_release_required": False,
                "claim_release_hint": None,
                "stop_fail": True,
                "bell_key": res["key"],
                "url": res["url"],
            }
            if res.get("sync_warning"):
                out_fail["sync_warning"] = res["sync_warning"]
            print(json.dumps(out_fail, ensure_ascii=False))
            return 0

        if unit_id == "跟进":
            target = stop_folded.unit_attempts[unit_id][attempt]
            if target.brief.get("follow_mode") == "external" and not _host_confirmed_stopped(host_snap, fq_brief, target):
                hint = "请确认宿主已退出并清空后台任务"
                if not target.had_any_claim:
                    hint += "；未接入时须先撤销投递，由宿主按原键报告 exited"
                print(json.dumps({
                    "status": "待核实退出", "stopped": False, "host_verified": False,
                    "authority_revoked": False, "retryable": True, "snapshot_diagnostic": hint,
                    "recovery_cmd": _format_cli_command([*_retry_command_prefix(args), "stop", "--action", args.action]),
                }, ensure_ascii=False))
                return 3
        stopped_body = verified_body if host_snap.trusted else unverified_body
        if not host_snap.trusted:
            stopped_fields["host_verified"] = False
        res = record_entry(
            forge,
            config,
            issue_ref,
            "stopped",
            stopped_fields,
            stopped_body,
            cwd=cwd,
            allow_stop_cmd=True,
            write_log=wl_store,
            management_command=("stop", None),
        )
        out_ok: dict[str, Any] = {
            "status": res["status"],
            "stopped": True,
            "authority_revoked": True,
            "host_verified": bool(host_snap.trusted),
            "key": res["key"],
            "url": res["url"],
        }
        out_ok.update(
            _apply_post_stop_claim_release(
                issue_ref=issue_ref,
                local_brief_key=local_brief_key,
                fq_brief=fq_brief,
                unit_id=unit_id,
                attempt=attempt,
                folded=stop_folded,
                host_snap=host_snap,
                wl_store=wl_store,
                forge=forge,
            )
        )
        if res.get("sync_warning"):
            out_ok["sync_warning"] = res["sync_warning"]
        print(json.dumps(out_ok, ensure_ascii=False))
        return 0
