"""Partner & general CLI subcommands: new, record, reask, ask-downgrade, void, design, sync, status, next."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from .action_recheck import (
    _expected_record_key_for_action,
    _recheck_action,
    _resolve_action_or_issue_ref,
    _resolve_fq_record,
)
from .claim_auth import normalize_claim_arg, resolve_unit_caller_context
from .claim_marker import main_checkout_hint
from .config_schema import CONFIG_LOCATION_HINT
from .claim_store import parse_local_claim_key
from .commands_query import _issue_eligible_for_sync, cmd_next, cmd_status, cmd_sync
from .design_convert import expected_repos_for_issue, prepare_design_submission, write_companion_file
from .design_validate import build_design_cli_summary
from .engine import (
    ENTRY_ASK_RE,
    FoldedIssue,
    all_running_briefs,
    check_d1_completion_conditions,
    is_mainline_confirm_valid,
    latest_valid_mainline_ask,
    latest_valid_mainline_confirm,
    mainline_targets_drifted,
    next_mainline_ask_key,
)
from .forge import (
    ForgeError,
    now_iso,
    parse_fq_key,
)
from .engine.actions import mainline_routes
from .engine.lifecycle import _session_already_pending_stop
from .engine.derived import DerivedIssueState, derive_issue_state
from .pr_hydration import record_pre_close_mainline_observations, resolve_expected_base_branch
from .redact_vocab import outbound_guard
from .remote_path_guard import assert_no_remote_local_path_leaks, normalize_design_origin
from .schema import (
    MAINLINE_ASK_KEY_RE,
    VALID_TIERS,
    ValidationError,
    is_valid_mainline_targets,
    is_valid_pid,
    parse_markdown_frontmatter,
    parse_record_file_content,
    validate_confirm_against_ask,
    validate_record,
)
from .wakeup import build_wakeup_signals
from .write_log import WriteLogStore
from .write_ops import (
    CommitStageError,
    _issue_lock_for,
    _require_management_ctx,
    _require_workdir_ctx,
    _resolve_write_log,
    _try_nonfatal_sync,
    _try_nonfatal_sync_detail,
    _validate_delegated_mainline_confirm_replay,
    create_demand_issue_with_intake,
    fold_issue_for_command,
    hydrate_and_fold_issue,
    raise_stage_b_partial_remote_error,
    raise_stage_b_write_log_error,
    record_entry,
    require_issue_has_intake,
    require_issue_owner,
    require_issue_not_takeover_pending,
)

__all__ = [
    "_issue_eligible_for_sync",
    "cmd_new",
    "cmd_record",
    "cmd_reask",
    "cmd_ask_downgrade",
    "cmd_void",
    "cmd_design",
    "cmd_sync",
    "cmd_status",
    "cmd_next",
]


def cmd_new(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    cwd = os.getcwd()
    raw = Path(args.file).read_text(encoding="utf-8")
    out = create_demand_issue_with_intake(
        forge,
        config,
        repo=args.repo,
        title=args.title,
        raw_markdown=raw,
        cwd=cwd,
        write_log=write_log,
    )
    out = dict(out)
    out["wakeup"] = build_wakeup_signals(
        config=config,
        cwd=cwd,
        scheduler_needed=True,
        scheduler_reason="新建需求已落账，需推进调度与巡检",
        issue_ref=str(out.get("issue") or "") or None,
        record_key=str(out.get("key") or "intake"),
    )
    print(json.dumps(out, ensure_ascii=False))
    return 0


def _prepare_conflict_repair(meta: dict[str, Any], folded: FoldedIssue, derived: DerivedIssueState) -> None:
    asks = [folded.asks[r] for r in meta.get("refs", []) if r in folded.asks]
    if len(asks) != 1 or asks[0].get("topic") != "主干合并冲突":
        raise ValidationError("冲突直修确认必须且只能引用一个主干合并冲突提问")
    ask = asks[0]
    key = ask["key"]
    if not key.startswith("ask:主干合并冲突:") or meta.get("decision", "拒绝") != "拒绝":
        raise ValidationError("冲突直修需要拒绝当前主干合并")
    meta["decision"] = "拒绝"
    meta.setdefault("key", f"confirm:{key}")
    if meta["key"] in folded.by_key:
        return
    current = derived.conflicts.mainline_conflict
    if (not current or current.ask_key != key or current.repo != ask.get("repo")
            or (ask.get("stage"), ask.get("attempt")) != (current.stage, current.source.attempt)
            or key in derived.confirmations.answers_by_ask):
        raise ValidationError("冲突提问已失效，请重新查看当前主干合并状态")
    repo = current.repo
    att4 = derived.unit("4").latest_attempt if any(s["id"] == "4" for s in folded.plan["stages"]) else None
    meta["stage"], meta["attempt"] = ("4", att4.attempt) if att4 else (ask["stage"], ask["attempt"])
    tip = folded.issue["mainline_targets"][repo]["head"]
    baseline = f"{resolve_expected_base_branch(folded.issue)}@{tip[:8]}"
    if "problems" not in meta:
        number = 1
        while f"CONFLICT-{number}" in folded.problems:
            number += 1
        meta["problems"] = [{"pid": f"CONFLICT-{number}", "repro": f"在 {repo} 修复分支合入主干，解决代码冲突，保留双亲合回需求基线"}]
    problems = meta["problems"]
    if not isinstance(problems, list) or not problems:
        raise ValidationError("冲突直修需提供非空问题列表")
    for item in problems:
        if not isinstance(item, dict) or item.get("repo", repo) != repo:
            raise ValidationError(f"冲突直修批次只能包含仓库 {repo} 的问题")
        item["repo"] = repo
        item.setdefault("baseline", baseline)


def cmd_record(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
) -> int:
    cwd = os.getcwd()
    claim_arg = getattr(args, "claim", None)
    sess_ctx, eff_claim_id = resolve_unit_caller_context(
        cwd, claim_arg=claim_arg, action_label=f"loop record {args.kind}"
    )
    using_claim_ctx = sess_ctx.kind == "claimed_worktree" or (
        sess_ctx.kind == "unclaimed_outside" and eff_claim_id is not None
    )
    legacy_ctx = sess_ctx.workdir_ctx if sess_ctx.kind in {"legacy_role", "legacy_unit"} else None
    if not using_claim_ctx and legacy_ctx is None:
        legacy_ctx, _ = _require_management_ctx(
            cwd,
            config=config,
            command="record",
            kind=args.kind,
            action=args.action,
            claim=claim_arg,
            action_label=f"loop record {args.kind}",
        )
    record_mgmt_cmd: tuple[str, str | None] | None = (
        None if using_claim_ctx else ("record", "action" if args.action else args.kind)
    )

    if using_claim_ctx:
        assert eff_claim_id is not None
        ck = parse_local_claim_key(eff_claim_id)
        inferred_role = sess_ctx.role if sess_ctx.role else (
            "跟进" if (ck is not None and ck[0] == "跟进") else "阶段"
        )
        if inferred_role != "跟进" or args.kind != "follow":
            hint_suffix = (
                f"；{main_checkout_hint(sess_ctx.main_checkout)}"
                if sess_ctx.kind == "claimed_worktree"
                else ""
            )
            if inferred_role in {"阶段", "修复", "复盘", "裁决"}:
                raise ValidationError(
                    f"{inferred_role}会话禁止直接调用 loop record {args.kind}，工作会话全周期只允许调用一次 loop receipt / loop ruling（R5-S1/I5）{hint_suffix}"
                )
            raise ValidationError(
                f"跟进会话只允许调用 loop record follow，禁止写入 kind={args.kind!r}（R5-S1/I5）{hint_suffix}"
            )
        caller_role = "跟进"
    else:
        assert legacy_ctx is not None
        caller_role = legacy_ctx.role
        # R5-S1: Work sessions & ruling sessions are FORBIDDEN from calling `loop record` directly!
        if caller_role in {"阶段", "修复", "复盘", "裁决"}:
            raise ValidationError(
                f"{caller_role}会话禁止直接调用 loop record {args.kind}，工作会话全周期只允许调用一次 loop receipt / loop ruling（R5-S1/I5）"
            )
        if caller_role == "跟进" and args.kind != "follow":
            raise ValidationError(f"跟进会话只允许调用 loop record follow，禁止写入 kind={args.kind!r}（R5-S1/I5）")

    raw = Path(args.file).read_text(encoding="utf-8") if args.file else ""
    meta, body = parse_record_file_content(raw) if raw else ({}, "")
    if args.body is not None:
        body = args.body
    if "by" in meta:
        raise ValidationError("公共字段 by 由脚本按工作目录推断，不允许手动填写（I5）")

    issue_hint = args.issue
    if not issue_hint and not args.action:
        if claim_arg:
            scoped_iss, _ = normalize_claim_arg(claim_arg)
            issue_hint = scoped_iss
        if not issue_hint and sess_ctx.issue_ref:
            issue_hint = sess_ctx.issue_ref
    lock_issue_ref = _resolve_action_or_issue_ref(args.action, issue_hint)
    wl_store = _resolve_write_log(write_log, forge=forge)

    with _issue_lock_for(lock_issue_ref, write_log=wl_store, forge=forge):
        forge.refresh()
        issue_ref = lock_issue_ref
        allow_auto_pref = False
        owner = require_issue_owner(config, issue_ref, forge)
        pre_issue_gate = forge.get_issue(issue_ref)
        require_issue_not_takeover_pending(
            pre_issue_gate,
            owner,
            issue_ref=issue_ref,
            write_log=wl_store,
            forge=forge,
            action_label=f"写入 {args.kind}",
        )

        as_json = bool(getattr(args, "json", False))

        def _validate_action_existing_confirm(
            existing_act_rec: dict[str, Any],
            folded_for_ask: Any,
        ) -> None:
            if existing_act_rec.get("kind") != args.kind:
                raise ValidationError(
                    f"--action {args.action!r} 对应已落账记录类型为 {existing_act_rec.get('kind')!r}，与命令 kind={args.kind!r} 不匹配"
                )
            if args.kind != "confirm":
                return
            if existing_act_rec.get("delegate_merge") is not True and meta.get("delegate_merge") is not True:
                return
            if caller_role != "搭档":
                raise ValidationError(
                    f"受控主干确认（delegate_merge=true）仅允许搭档执行，当前目录角色为 {caller_role!r}（I5）"
                )
            cand_meta = dict(meta)
            has_probs = "problems" in cand_meta
            if has_probs:
                raise ValidationError("受控主干确认（delegate_merge=true）禁止附带 problems 冒充幂等重放")
            if args.key:
                cand_meta["key"] = args.key
            if args.stage is not None:
                cand_meta["stage"] = args.stage
            if args.attempt is not None:
                cand_meta["attempt"] = args.attempt
            if args.refs is not None:
                cand_meta["refs"] = [r for r in args.refs.split(",") if r]
            if cand_meta.get("key") is not None and cand_meta["key"] != existing_act_rec.get("key"):
                raise ValidationError(
                    f"--key={cand_meta['key']!r} 与 --action 指向的已落账确认记录 {existing_act_rec.get('key')!r} 不一致"
                )
            cand_rec: dict[str, Any] = dict(cand_meta)
            cand_rec["v"] = 1
            cand_rec["kind"] = "confirm"
            cand_rec["key"] = str(existing_act_rec["key"])
            cand_rec["by"] = str(existing_act_rec.get("by") or "用户")
            cand_rec.setdefault("stage", existing_act_rec.get("stage", ""))
            if existing_act_rec.get("attempt") is not None:
                cand_rec.setdefault("attempt", existing_act_rec["attempt"])
            cand_rec.setdefault("refs", list(existing_act_rec.get("refs") or []))
            cand_rec.setdefault("at", now_iso())
            validate_record(cand_rec, body)
            target_ask = None
            for rkey in cand_rec.get("refs") or []:
                if rkey in folded_for_ask.asks:
                    target_ask = folded_for_ask.asks[rkey]
                    break
            validate_confirm_against_ask(cand_rec, target_ask)
            _validate_delegated_mainline_confirm_replay(existing_act_rec, cand_rec, has_problems=has_probs)

        if args.action:
            exp_action_rec_key = _expected_record_key_for_action(args.action)
            if exp_action_rec_key is not None:
                pre_act_folded = fold_issue_for_command(
                    pre_issue_gate, owner, write_log=wl_store, forge=forge
                )
                if exp_action_rec_key in pre_act_folded.by_key:
                    existing_pre_act = pre_act_folded.by_key[exp_action_rec_key]
                    if existing_pre_act.get("kind") != args.kind:
                        raise ValidationError(
                            f"--action {args.action!r} 对应已落账记录类型为 {existing_pre_act.get('kind')!r}，与命令 kind={args.kind!r} 不匹配"
                        )
                    if args.kind == "confirm" and (
                        existing_pre_act.get("delegate_merge") is True or meta.get("delegate_merge") is True
                    ):
                        _validate_action_existing_confirm(existing_pre_act, pre_act_folded)
                        existing_url = pre_act_folded.comment_url_by_key[exp_action_rec_key]
                        if as_json:
                            print(json.dumps({"url": existing_url, "status": "已存在", "action": args.action}, ensure_ascii=False))
                        else:
                            print(f"{existing_url}\t已存在")
                        return 0
            st, resolved_issue, act = _recheck_action(
                forge, config, args.action, args.issue, host_store=host_store, write_log=wl_store
            )
            issue_ref = resolved_issue
            if st == "已失效":
                if as_json:
                    print(json.dumps({"url": "", "status": "已失效", "action": args.action}, ensure_ascii=False))
                else:
                    print("\t已失效")
                return 0
            if st == "已存在":
                if isinstance(act, dict) and isinstance(act.get("record"), dict):
                    pre_act_folded_fb = fold_issue_for_command(
                        pre_issue_gate, owner, write_log=wl_store, forge=forge
                    )
                    _validate_action_existing_confirm(act["record"], pre_act_folded_fb)
                if as_json:
                    print(json.dumps({"url": act["url"], "status": "已存在", "action": args.action}, ensure_ascii=False))
                else:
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
                elif "targets" in act and act.get("targets") is not None:
                    meta.setdefault("options", [])
                if act.get("recommendation"):
                    meta.setdefault("recommendation", act["recommendation"])
                if act.get("pr"):
                    meta.setdefault("pr", act["pr"])
                if act.get("head"):
                    meta.setdefault("head", act["head"])
                if act.get("targets") is not None:
                    meta.setdefault("targets", act["targets"])
                meta.setdefault("stage", act.get("stage", ""))
                if act.get("attempt") is not None:
                    meta.setdefault("attempt", act["attempt"])
                meta.setdefault("refs", act.get("refs", []))
                if not body:
                    body = act.get("summary") or act["topic"]
            elif args.kind == "confirm":
                meta.setdefault("key", act["confirm_key"])
                meta.setdefault("decision", act["decision"])
                meta.setdefault("answer", act.get("answer", "按当前路线自动通过（该确认节点已关闭）"))
                meta.setdefault("stage", act.get("stage", ""))
                if act.get("attempt") is not None:
                    meta.setdefault("attempt", act["attempt"])
                meta.setdefault("refs", act.get("refs", []))
                if act.get("pr"):
                    meta.setdefault("pr", act["pr"])
                if act.get("head"):
                    meta.setdefault("head", act["head"])
                if not body:
                    body = act.get("answer", "按当前路线自动通过（该确认节点已关闭）")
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

        if args.key:
            meta["key"] = args.key
        if args.stage is not None:
            meta["stage"] = args.stage
        if args.attempt is not None:
            meta["attempt"] = args.attempt
        if args.refs is not None:
            meta["refs"] = [r for r in args.refs.split(",") if r]

        if args.action and args.kind == "ask" and act.get("topic") == "主干合并冲突":
            for field in ("key", "stage", "attempt", "repo", "topic", "options", "recommendation", "refs"):
                expected = act["local_ask_key"] if field == "key" else act[field]
                if meta.setdefault(field, expected) != expected:
                    raise ValidationError(f"冲突提问 {field} 与调度动作不一致")

        # R5-R9: Partner logging user-acceptance problems directly via `loop record problem`
        if caller_role == "搭档" and args.kind == "problem":
            meta.setdefault("triage", "修")
            meta.setdefault("state", "待修")
            meta.setdefault("stage", "")

        # Align `loop record intake` defaults with `loop new` so recovery with the original intake file succeeds
        if caller_role == "搭档" and args.kind == "intake":
            meta.setdefault("key", "intake")
            meta["owner"] = owner
            meta.setdefault("source", "用户")
            repo_from_ref = issue_ref.rsplit("#", 1)[0]
            meta.setdefault("repos", [repo_from_ref])
            meta.setdefault(
                "brought",
                {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            )
            if not body:
                body = f"新建需求 {issue_ref}"

        resumable_briefs = []
        if as_json and args.kind == "run" and meta.get("state") == "on":
            before = fold_issue_for_command(pre_issue_gate, owner, write_log=wl_store, forge=forge)
            if before.run and before.run["state"] == "off" and all_running_briefs(before):
                _, before = hydrate_and_fold_issue(forge, pre_issue_gate, owner, write_log=wl_store)
                resumable_briefs = [
                    f"{before.ref}:{att.brief['key']}"
                    for unit, att in all_running_briefs(before)
                    if att.brief and not _session_already_pending_stop(before, unit, att)
                ]

        if caller_role == "搭档" and args.kind == "plan":
            from .config_layers import maybe_apply_plan_preferences
            pre_plan_folded = fold_issue_for_command(
                pre_issue_gate, owner, write_log=wl_store, forge=forge
            )
            inherited_tier = (
                pre_plan_folded.effective_plan_tier
                if pre_plan_folded.plan is not None
                else None
            )
            meta, _ = maybe_apply_plan_preferences(
                meta,
                config=config,
                issue_ref=issue_ref,
                repo_dir=getattr(args, "repo_dir", None),
                no_apply_preferences=bool(getattr(args, "no_apply_preferences", False)),
                inherited_tier=inherited_tier,
            )

        if args.kind == "close" and meta.get("result") == "完成":
            hstore = host_store if host_store is not None else forge
            if hstore is not forge and hasattr(hstore, "refresh"):
                hstore.refresh()
            hydrated_iss, folded_close = hydrate_and_fold_issue(
                forge,
                forge.get_issue(issue_ref),
                owner,
                write_log=wl_store,
                force_mainline_check=True,
            )
            require_issue_has_intake(issue_ref, folded_close, action_label="记收尾")
            replay_key = meta.get("key")
            if not (isinstance(replay_key, str) and replay_key in folded_close.by_key):
                host_snapshot = hstore.query_sessions() if hasattr(hstore, "query_sessions") else None
                d1_errs = check_d1_completion_conditions(folded_close, host_snapshot)
                if d1_errs:
                    raise ValidationError(
                        "不满足完成收尾（D1 / R5-R1）前置条件，拒收 result=完成（中途收尾只允许 暂停 或 放弃）："
                        + "；".join(d1_errs)
                    )
                dry_close_res = record_entry(
                    forge,
                    config,
                    issue_ref,
                    args.kind,
                    meta,
                    body,
                    cwd=cwd,
                    allow_auto_pref=allow_auto_pref,
                    dry_run=True,
                    write_log=wl_store,
                    pre_folded=(hydrated_iss, folded_close),
                    management_command=record_mgmt_cmd,
                )
                wl_store.verify_writable()
                if dry_close_res["key"] not in folded_close.by_key:
                    record_pre_close_mainline_observations(hydrated_iss, folded_close, forge=forge, write_log=wl_store)

        # R5-R9 & P-5: Partner attaching `problems: [...]` on reject confirm -> check parent confirm
        # idempotency FIRST (zero writes on replay!), then atomically validate & split before confirm!
        bundled_problems: list[tuple[dict[str, Any], str]] = []
        confirm_had_problems = False
        refs = meta.get("refs", [])
        if args.kind == "confirm" and (not isinstance(refs, list) or not all(isinstance(r, str) for r in refs)):
            raise ValidationError("confirm.refs 必须为字符串列表")
        repair = args.kind == "confirm" and meta.get("choice") == "转入3.修解冲突" and any(
            r.startswith("ask:主干合并冲突:") for r in refs
        )
        if caller_role == "搭档" and args.kind == "confirm" and ("problems" in meta or repair):
            confirm_had_problems = True
            if repair:
                _, owner_folded = hydrate_and_fold_issue(forge, forge.get_issue(issue_ref), owner, write_log=wl_store)
            else:
                owner_folded = fold_issue_for_command(forge.get_issue(issue_ref), owner, write_log=wl_store, forge=forge)
            derived = derive_issue_state(owner_folded)
            if repair:
                _prepare_conflict_repair(meta, owner_folded, derived)
            raw_probs = meta.pop("problems", None)
            require_issue_has_intake(issue_ref, owner_folded, action_label="记确认")
            target_confirm_key = meta.get("key")
            if not target_confirm_key:
                for rk in meta.get("refs") or []:
                    if rk in owner_folded.asks:
                        target_confirm_key = f"confirm:{rk}"
                        break
            if target_confirm_key and target_confirm_key in owner_folded.by_key:
                _validate_delegated_mainline_confirm_replay(
                    owner_folded.by_key[target_confirm_key],
                    meta,
                    has_problems=True,
                )
                wl_store.verify_writable()
                existing_url = owner_folded.comment_url_by_key[target_confirm_key]
                if as_json:
                    print(
                        json.dumps(
                            {
                                "url": existing_url,
                                "key": target_confirm_key,
                                "status": "已存在",
                                "wakeup": build_wakeup_signals(
                                    config=config,
                                    cwd=cwd,
                                    scheduler_needed=True,
                                    scheduler_reason="确认记录已存在，可按需补唤醒调度与巡检",
                                    issue_ref=issue_ref,
                                    record_key=target_confirm_key,
                                ),
                            },
                            ensure_ascii=False,
                        )
                    )
                else:
                    print(f"{existing_url}\t已存在")
                return 0
            if meta.get("delegate_merge") is True:
                raise ValidationError("受控主干确认（delegate_merge=true）禁止附带 problems")
            if raw_probs is not None:
                if meta.get("decision") != "拒绝":
                    raise ValidationError("confirm.problems 只能附带在拒绝确认（decision='拒绝'）中（R5-R9）")
                if not isinstance(raw_probs, list) or not raw_probs:
                    raise ValidationError("confirm.problems 必须为非空列表（R5-R9）")
                seq_counts = dict(derived.history.problem_seq_by_pid)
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
                    prev_cnt = seq_counts.get(pid, 0)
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
                    for field in ("smoke_repro", "repo"):
                        if field in item:
                            p_fields[field] = item[field]
                    repro_v = item.get("repro")
                    if repro_v is not None:
                        p_fields["repro"] = str(repro_v)
                    p_body = str(repro_v or f"用户验收发现问题 {pid}")
                    record_entry(
                        forge,
                        config,
                        issue_ref,
                        "problem",
                        p_fields,
                        p_body,
                        cwd=cwd,
                        dry_run=True,
                        write_log=wl_store,
                        management_command=("record", "problem"),
                    )
                    bundled_problems.append((p_fields, p_body))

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
                    write_log=wl_store,
                    management_command=record_mgmt_cmd,
                )

        if bundled_problems:
            landed_cids: list[int] = []
            with wl_store.write_session():
                for p_fields, p_body in bundled_problems:
                    try:
                        p_res = record_entry(
                            forge,
                            config,
                            issue_ref,
                            "problem",
                            p_fields,
                            p_body,
                            cwd=cwd,
                            skip_sync=True,
                            write_log=wl_store,
                            management_command=("record", "problem"),
                        )
                    except CommitStageError as exc:
                        merged_cids = landed_cids + [c for c in exc.landed_comment_ids if c not in landed_cids]
                        if merged_cids != exc.landed_comment_ids:
                            raise_stage_b_write_log_error(issue_ref, merged_cids, exc.cause or exc)
                        raise
                    except ForgeError as exc:
                        if landed_cids:
                            raise_stage_b_partial_remote_error(issue_ref, landed_cids, exc)
                        raise
                    if p_res.get("comment_id") is not None and not p_res.get("dedup"):
                        landed_cids.append(int(p_res["comment_id"]))
                try:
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
                        management_command=record_mgmt_cmd,
                    )
                except CommitStageError as exc:
                    merged_cids = landed_cids + [c for c in exc.landed_comment_ids if c not in landed_cids]
                    if merged_cids != exc.landed_comment_ids:
                        raise_stage_b_write_log_error(issue_ref, merged_cids, exc.cause or exc)
                    raise
                except ForgeError as exc:
                    if landed_cids:
                        raise_stage_b_partial_remote_error(issue_ref, landed_cids, exc)
                    raise
            _try_nonfatal_sync(forge, issue_ref, owner, config=config)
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
                claim_id=eff_claim_id,
                write_log=wl_store,
                management_command=record_mgmt_cmd,
                confirm_had_problems=confirm_had_problems,
                host_store=host_store,
            )
        if as_json:
            out_rec: dict[str, Any] = {
                "url": res["url"],
                "key": res["key"],
                "status": res["status"],
            }
            if resumable_briefs and not res.get("dedup"):
                out_rec["resumable_briefs"] = resumable_briefs
            if args.kind == "plan" and res["record"].get("repo_tracks"):
                out_rec["repo_tracks"] = res["record"]["repo_tracks"]
            if res.get("sync_warning"):
                out_rec["sync_warning"] = res["sync_warning"]
            if caller_role == "搭档" and not args.action:
                out_rec["wakeup"] = build_wakeup_signals(
                    config=config,
                    cwd=cwd,
                    scheduler_needed=True,
                    scheduler_reason=f"已落账 {args.kind}（{res['status']}），需推进调度与巡检",
                    issue_ref=issue_ref,
                    record_key=str(res.get("key") or "") or None,
                )
            print(json.dumps(out_rec, ensure_ascii=False))
        else:
            print(f"{res['url']}\t{res['status']}")
        return 0


def cmd_reask(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    """5.1 I5/I6, 5.2 Table C & B4: loop reask --ask <全限定 ask key> (仅搭档)."""
    cwd = os.getcwd()
    ctx, _ = _require_management_ctx(cwd, config=config, command="reask", action_label="loop reask")
    if ctx.role != "搭档":
        raise ValidationError(f"loop reask 只能由搭档执行，当前目录角色为 {ctx.role!r}（I5）")

    try:
        lock_issue_ref, _ = parse_fq_key(args.ask)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    wl_store = _resolve_write_log(write_log, forge=forge)
    with _issue_lock_for(lock_issue_ref, write_log=wl_store, forge=forge):
        forge.refresh()
        issue_ref, old_ask = _resolve_fq_record(forge, config, args.ask, write_log=wl_store)
        if old_ask["kind"] != "ask":
            raise ValidationError(f"{args.ask!r} 不是 ask 记录")
        m_entry = ENTRY_ASK_RE.match(old_ask["key"])
        m_mainline = MAINLINE_ASK_KEY_RE.fullmatch(old_ask["key"])
        if not m_entry and not m_mainline:
            raise ValidationError(
                f"loop reask 仅适用于入口卡点（ask:入口:<阶段>:p<版本>:r<轮次>）或主干合并确认（ask:合并主分支:...），收到 {old_ask['key']!r}"
            )

        owner = require_issue_owner(config, issue_ref, forge)
        reask_issue = forge.get_issue(issue_ref)
        require_issue_not_takeover_pending(
            reask_issue,
            owner,
            issue_ref=issue_ref,
            write_log=wl_store,
            forge=forge,
            action_label="重问确认节点",
        )
        if m_mainline:
            hyd_issue, owner_folded = hydrate_and_fold_issue(
                forge,
                reask_issue,
                owner,
                write_log=wl_store,
                force_mainline_check=True,
            )
            require_issue_has_intake(issue_ref, owner_folded, action_label="重问主干合并确认")
            if owner_folded.plan is None:
                raise ValidationError(f"需求 {issue_ref} 缺少有效路线，无法重问主干合并确认")
            plan_ver = int(owner_folded.plan.get("version") or 1)
            route = m_mainline.group(1) or "mainline"
            live_targets_raw = hyd_issue.get("mainline_targets")
            live_targets = live_targets_raw if is_valid_mainline_targets(live_targets_raw) else None
            ms = hyd_issue.get("mainline_status")
            if (
                route == "mainline"
                and isinstance(ms, dict)
                and ms.get("legacy_exempt") is not True
                and ms.get("verified") is not True
                and live_targets is None
            ):
                ms_errs = "; ".join(str(e) for e in (ms.get("errors") or []) if e)
                raise ValidationError(
                    f"无法获取完整主干合并目标快照（{ms_errs or '基线分支或默认分支读取失败'}），请排查远端仓库状态后重试 loop reask"
                )
            conf = owner_folded.confirms_by_ask.get(old_ask["key"])
            accepted = latest_valid_mainline_confirm(owner_folded)
            still_valid_approval = (
                accepted is not None
                and accepted[0].get("key") == old_ask["key"]
                and is_mainline_confirm_valid(owner_folded, accepted[1])
            )
            if still_valid_approval:
                raise ValidationError(f"主干合并确认 {old_ask['key']} 当前仍然有效，无需 reask")
            if conf is None and not mainline_targets_drifted(owner_folded, old_ask):
                latest_active = latest_valid_mainline_ask(owner_folded)
                if latest_active is not None and latest_active.get("key") == old_ask["key"]:
                    raise ValidationError(f"主干合并提问 {old_ask['key']} 尚未答复且未失效，无需 reask")
            new_key = next_mainline_ask_key(owner_folded, route=route, plan_version=plan_ver)
            meta = {
                "key": new_key,
                "topic": "合并主分支",
                "options": [],
                "recommendation": old_ask.get("recommendation", "同意"),
                "stage": old_ask.get("stage", "5" if route.startswith("5#") else ""),
                "refs": [old_ask["key"]],
            }
            if old_ask.get("attempt") is not None:
                meta["attempt"] = old_ask["attempt"]
            if live_targets is not None:
                meta["targets"] = live_targets
            reask_body = (
                "重新确认合并主分支：可选 ① 同意（默认人工合入主分支）或 ② 同意并授权 Loop 按当前快照受控代合"
                f"（确认需 delegate_merge: true，目标仓需 allow_mainline_merge: true）。{CONFIG_LOCATION_HINT}"
                if live_targets is not None
                else f"重新确认：{old_ask['topic']}"
            )
            if live_targets and (routes := mainline_routes(owner_folded, list(live_targets))):
                reask_body += "\n" + routes
            wakeup_reason = "已重问主干合并确认"
        else:
            assert m_entry is not None
            owner_folded = fold_issue_for_command(reask_issue, owner, write_log=wl_store, forge=forge)
            require_issue_has_intake(issue_ref, owner_folded, action_label="重问入口卡点")
            conf = owner_folded.confirms_by_ask.get(old_ask["key"])
            if conf is None or conf.get("decision") != "拒绝":
                raise ValidationError(f"入口卡点 {old_ask['key']} 尚未被拒绝，无需 reask")

            stage_id, p_ver, old_round = m_entry.group(1), int(m_entry.group(2)), int(m_entry.group(3))
            new_key = f"ask:入口:{stage_id}:p{p_ver}:r{old_round + 1}"
            meta = {
                "key": new_key,
                "topic": old_ask["topic"],
                "recommendation": old_ask.get("recommendation", "同意"),
                "stage": stage_id,
                "refs": [old_ask["key"]],
            }
            if old_ask.get("attempt") is not None:
                meta["attempt"] = old_ask["attempt"]
            reask_body = f"第 {old_round + 1} 轮入口确认：{old_ask['topic']}"
            wakeup_reason = "已重问入口卡点"
        res = record_entry(
            forge,
            config,
            issue_ref,
            "ask",
            meta,
            reask_body,
            cwd=cwd,
            allow_reask_cmd=True,
            write_log=wl_store,
            management_command=("reask", None),
        )
        out: dict[str, Any] = {
            "url": res["url"],
            "key": res["key"],
            "fq_key": f"{issue_ref}:{res['key']}",
            "status": res["status"],
            "wakeup": build_wakeup_signals(
                config=config,
                cwd=cwd,
                scheduler_needed=True,
                scheduler_reason=f"{wakeup_reason}（{res['status']}），需推进调度与巡检",
                issue_ref=issue_ref,
                record_key=str(res.get("key") or "") or None,
            ),
        }
        if res.get("sync_warning"):
            out["sync_warning"] = res["sync_warning"]
        print(json.dumps(out, ensure_ascii=False))
        return 0


def cmd_ask_downgrade(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    """R5-P3 & B4: loop ask-downgrade --issue <仓#号> --to <直行|定型|实证> (仅搭档)."""
    cwd = os.getcwd()
    ctx, _ = _require_management_ctx(cwd, config=config, command="ask-downgrade", action_label="loop ask-downgrade")
    if ctx.role != "搭档":
        raise ValidationError(f"loop ask-downgrade 只能由搭档执行，当前目录角色为 {ctx.role!r}（I5）")

    to_tier = args.to
    if to_tier not in VALID_TIERS:
        raise ValidationError(f"非法的目标档位 {to_tier!r}，允许值：{sorted(VALID_TIERS)}")

    wl_store = _resolve_write_log(write_log, forge=forge)
    with _issue_lock_for(args.issue, write_log=wl_store, forge=forge):
        forge.refresh()
        owner = require_issue_owner(config, args.issue, forge)
        issue = forge.get_issue(args.issue)
        require_issue_not_takeover_pending(
            issue,
            owner,
            issue_ref=args.issue,
            write_log=wl_store,
            forge=forge,
            action_label="发起降档确认",
        )
        folded = fold_issue_for_command(issue, owner, write_log=wl_store, forge=forge)
        require_issue_has_intake(args.issue, folded, action_label="发起降档确认")
        existing_seq = derive_issue_state(folded).history.downgrade_ask_seq_by_tier.get(to_tier, 0)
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
            write_log=wl_store,
            management_command=("ask-downgrade", None),
        )
        out: dict[str, Any] = {
            "url": res["url"],
            "key": res["key"],
            "fq_key": f"{args.issue}:{res['key']}",
            "status": res["status"],
            "wakeup": build_wakeup_signals(
                config=config,
                cwd=cwd,
                scheduler_needed=True,
                scheduler_reason=f"已发起降档确认（{res['status']}），需推进调度与巡检",
                issue_ref=args.issue,
                record_key=str(res.get("key") or "") or None,
            ),
        }
        if res.get("sync_warning"):
            out["sync_warning"] = res["sync_warning"]
        print(json.dumps(out, ensure_ascii=False))
        return 0


def cmd_void(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    """5.1 I5 & B4: loop void --issue <ref> --comment <ID> --reason <reason> (仅搭档)."""
    cwd = os.getcwd()
    ctx, _ = _require_management_ctx(cwd, config=config, command="void", action_label="loop void")
    if ctx.role != "搭档":
        raise ValidationError(f"loop void 只能由搭档执行，当前目录角色为 {ctx.role!r}（I5）")

    wl_store = _resolve_write_log(write_log, forge=forge)
    with _issue_lock_for(args.issue, write_log=wl_store, forge=forge):
        forge.refresh()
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
            write_log=wl_store,
            management_command=("void", None),
        )
        if getattr(args, "json", False):
            out_void: dict[str, Any] = {
                "url": res["url"],
                "key": res["key"],
                "status": res["status"],
                "wakeup": build_wakeup_signals(
                    config=config,
                    cwd=cwd,
                    scheduler_needed=True,
                    scheduler_reason=f"已作废评论 #{cid}（{res['status']}），需推进调度与巡检",
                    issue_ref=args.issue,
                    record_key=str(res.get("key") or "") or None,
                ),
            }
            if res.get("sync_warning"):
                out_void["sync_warning"] = res["sync_warning"]
            print(json.dumps(out_void, ensure_ascii=False))
        else:
            print(f"{res['url']}\t{res['status']}")
        return 0


def cmd_design(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    """R5-S1, R5-R11 & B4: `loop design` is ONLY for 搭档; validates atomically BEFORE mutating issue body."""
    cwd = os.getcwd()
    ctx, _ = _require_management_ctx(cwd, config=config, command="design", action_label="loop design")
    if ctx.role != "搭档":
        raise ValidationError(
            f"loop design 只能由搭档执行（阶段 1/2 会话请随 loop receipt 携带 design 或 --design-file 提交），当前目录角色={ctx.role!r}（R5-S1/I5）"
        )

    content = Path(args.file).read_text(encoding="utf-8")
    wl_store = _resolve_write_log(write_log, forge=forge)
    max_chars = getattr(args, "max_chars", None)
    detail_link = getattr(args, "detail_link", None)
    companion_out = getattr(args, "companion_out", None)

    with _issue_lock_for(args.issue, write_log=wl_store, forge=forge):
        forge.refresh()
        owner = require_issue_owner(config, args.issue, forge)
        issue = forge.get_issue(args.issue)
        require_issue_not_takeover_pending(
            issue,
            owner,
            issue_ref=args.issue,
            write_log=wl_store,
            forge=forge,
            action_label="更新设计",
        )
        folded = fold_issue_for_command(issue, owner, write_log=wl_store, forge=forge)
        require_issue_has_intake(args.issue, folded, action_label="更新设计")
        next_ver = (folded.design["version"] + 1) if folded.design else 1
        prep = prepare_design_submission(
            content,
            prev_design=folded.design,
            expected_repos=expected_repos_for_issue(folded, issue),
            max_chars=max_chars,
            detail_link=detail_link,
            companion_out=companion_out,
            cwd=cwd,
        )
        full_hash, d_hash, t_hash = prep.full_hash, prep.design_hash, prep.te_hash
        missing = list(prep.report.missing)
        fields: dict[str, Any] = {
            "key": f"design:v{next_ver}", "stage": args.stage or "", "version": next_ver,
            "hash": full_hash, "design_hash": d_hash, "te_hash": t_hash,
            "origin": normalize_design_origin(args.origin, file_path=args.file, cwd=cwd), "missing": missing,
            "refs": [r.strip() for r in str(getattr(args, "refs", "") or "").split(",") if r.strip()],
        }
        body_msg = f"更新设计文档 v{next_ver}（hash={full_hash}，missing={missing}）"

        # Preflight issue body + design comment BEFORE writing companion file or mutating issue["body"]!
        assert_no_remote_local_path_leaks(
            {"design_body": prep.content},
            guard=outbound_guard(config, args.issue, participants=expected_repos_for_issue(folded, issue) or ()),
            context=f"更新设计正文 {args.issue}",
        )
        # Atomicity: dry-run validate + write companion file BEFORE mutating issue["body"]!
        record_entry(
            forge,
            config,
            args.issue,
            "design",
            fields,
            body_msg,
            cwd=cwd,
            dry_run=True,
            write_log=wl_store,
            management_command=("design", None),
        )
        written_comp = write_companion_file(prep.companion_doc, companion_out, cwd=cwd)

        with wl_store.write_session():
            forge.update_issue(args.issue, body=prep.content)
            try:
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
                    management_command=("design", None),
                )
            except ForgeError as exc:
                raise_stage_b_partial_remote_error(args.issue, [], exc, mutated_body=True)

        sync_warn, sync_status = _try_nonfatal_sync_detail(forge, args.issue, owner, config=config, write_log=wl_store)
        out: dict[str, Any] = {
            "url": res["url"], "key": res["key"], "hash": full_hash,
            "design_hash": d_hash, "te_hash": t_hash, "missing": missing,
            **build_design_cli_summary(prep.report),
            "wakeup": build_wakeup_signals(
                config=config,
                cwd=cwd,
                scheduler_needed=True,
                scheduler_reason=f"设计文档已更新落账（{res['status']}），需推进调度与巡检",
                issue_ref=args.issue,
                record_key=str(res.get("key") or "") or None,
            ),
        }
        if prep.oversized_split is not None:
            out["oversized_split"] = {**prep.oversized_split, "companion_out": written_comp}
        if sync_status.get("view_sync_skipped_due_to_anomaly"):
            out["view_sync_skipped_due_to_anomaly"] = True
        if sync_warn:
            out["sync_warning"] = sync_warn
        if missing:
            print(
                f"WARNING: 设计文档尚未通过完整性校验（missing={missing}），草稿已落盘；请补齐缺项后再确认进入后续阶段",
                file=sys.stderr,
            )
        print(json.dumps(out, ensure_ascii=False))
        return 0
