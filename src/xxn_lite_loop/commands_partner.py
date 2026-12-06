"""Partner & general CLI subcommands: new, record, reask, ask-downgrade, void, design, sync, status, next."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from .action_recheck import collect_eval_inputs
from .design_doc import build_design_cli_summary, expected_repos_for_issue, prepare_design_submission, write_companion_file
from .engine import (
    ENTRY_ASK_RE,
    check_d1_completion_conditions,
    current_stage_obj,
    issue_lifecycle,
    loop_next,
    loop_status,
)
from .forge import ForgeError, ForgeNetworkError, ForgeRateLimitError
from .pr_hydration import cleanup_obsolete_prs_for_issue, emit_obsolete_pr_warnings
from .receipt_intent import (
    ReceiptIntentStore,
    settle_pending_intent,
    verify_intent_body_integrity,
)
from .schema import (
    VALID_TIERS,
    ValidationError,
    is_valid_pid,
    parse_markdown_frontmatter,
    validate_record,
)
from .store import issue_assignees, issue_visible_to_owner, now_iso, parse_fq_key
from .write_log import (
    WriteLogStore,
    load_write_log_entries,
    reconcile_issue_write_log,
)
from .write_ops import (
    CommitStageError,
    _issue_lock_for,
    _recheck_action,
    _require_workdir_ctx,
    _resolve_action_or_issue_ref,
    _resolve_fallback_dir,
    _resolve_fq_record,
    _resolve_write_log,
    _sync_labels_and_ledger,
    _try_nonfatal_sync,
    fold_issue_for_command,
    hydrate_and_fold_issue,
    raise_stage_b_partial_remote_error,
    raise_stage_b_write_log_error,
    record_entry,
)

__all__ = [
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
    wl_store = _resolve_write_log(write_log, forge=forge)
    validate_record(dict(intake_fields), f"新建需求 {args.repo}")
    wl_store.verify_writable()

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
        try:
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
        except ForgeError as exc:
            raise_stage_b_partial_remote_error(issue["ref"], [], exc, created_issue=True)

    sync_warn = _try_nonfatal_sync(forge, issue["ref"], owner)
    out: dict[str, Any] = {"issue": issue["ref"], "intake_url": res["url"]}
    if sync_warn:
        out["sync_warning"] = sync_warn
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_record(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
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

    lock_issue_ref = _resolve_action_or_issue_ref(args.action, args.issue)
    wl_store = _resolve_write_log(write_log, forge=forge)

    with _issue_lock_for(lock_issue_ref, write_log=wl_store, forge=forge):
        forge.refresh()
        issue_ref = lock_issue_ref
        allow_auto_pref = False

        if args.action:
            st, resolved_issue, act = _recheck_action(
                forge, config, args.action, args.issue, host_store=host_store, write_log=wl_store
            )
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

        # Align `loop record intake` defaults with `loop new` so recovery with the original intake file succeeds
        if ctx.role == "搭档" and args.kind == "intake":
            meta.setdefault("key", "intake")
            meta.setdefault("owner", config["owner"])
            meta.setdefault("source", "用户")
            repo_from_ref = issue_ref.rsplit("#", 1)[0] if "#" in issue_ref else (config.get("repos") or [""])[0]
            meta.setdefault("repos", [repo_from_ref])
            meta.setdefault(
                "brought",
                {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            )
            if not body:
                body = f"新建需求 {issue_ref}"

        if args.kind == "close" and meta.get("result") == "完成":
            hstore = host_store if host_store is not None else forge
            if hstore is not forge and hasattr(hstore, "refresh"):
                hstore.refresh()
            hydrated_iss, folded_close = hydrate_and_fold_issue(
                forge, forge.get_issue(issue_ref), config["owner"], write_log=wl_store
            )
            replay_key = meta.get("key")
            if not (isinstance(replay_key, str) and replay_key in folded_close.by_key):
                host_snapshot = hstore.query_sessions() if hasattr(hstore, "query_sessions") else None
                d1_errs = check_d1_completion_conditions(folded_close, host_snapshot, require_host_snapshot=True)
                if d1_errs:
                    raise ValidationError(
                        "不满足完成收尾（D1 / R5-R1）前置条件，拒收 result=完成（中途收尾只允许 暂停 或 放弃）："
                        + "；".join(d1_errs)
                    )

        # R5-R9 & P-5: Partner attaching `problems: [...]` on reject confirm -> check parent confirm
        # idempotency FIRST (zero writes on replay!), then atomically validate & split before confirm!
        bundled_problems: list[tuple[dict[str, Any], str]] = []
        if ctx.role == "搭档" and args.kind == "confirm" and "problems" in meta:
            raw_probs = meta.pop("problems")
            owner_folded = fold_issue_for_command(forge.get_issue(issue_ref), config["owner"], write_log=wl_store, forge=forge)
            target_confirm_key = meta.get("key")
            if not target_confirm_key:
                for rk in meta.get("refs") or []:
                    if rk in owner_folded.asks:
                        target_confirm_key = f"confirm:{rk}"
                        break
            if target_confirm_key and target_confirm_key in owner_folded.by_key:
                wl_store.verify_writable()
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
                    record_entry(forge, config, issue_ref, "problem", p_fields, p_body, cwd=cwd, dry_run=True, write_log=wl_store)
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
            _try_nonfatal_sync(forge, issue_ref, config["owner"])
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


def cmd_reask(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    """5.1 I5/I6, 5.2 Table C & B4: loop reask --ask <全限定 ask key> (仅搭档)."""
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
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
        m = ENTRY_ASK_RE.match(old_ask["key"])
        if not m:
            raise ValidationError(f"loop reask 仅适用于入口卡点 ask（ask:入口:<阶段>:p<版本>:r<轮次>），收到 {old_ask['key']!r}")

        owner_folded = fold_issue_for_command(forge.get_issue(issue_ref), config["owner"], write_log=wl_store, forge=forge)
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
            write_log=wl_store,
        )
        out: dict[str, Any] = {
            "url": res["url"],
            "key": res["key"],
            "fq_key": f"{issue_ref}:{res['key']}",
            "status": res["status"],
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
    ctx = _require_workdir_ctx(cwd)
    if ctx.role != "搭档":
        raise ValidationError(f"loop ask-downgrade 只能由搭档执行，当前目录角色为 {ctx.role!r}（I5）")

    to_tier = args.to
    if to_tier not in VALID_TIERS:
        raise ValidationError(f"非法的目标档位 {to_tier!r}，允许值：{sorted(VALID_TIERS)}")

    wl_store = _resolve_write_log(write_log, forge=forge)
    with _issue_lock_for(args.issue, write_log=wl_store, forge=forge):
        forge.refresh()
        issue = forge.get_issue(args.issue)
        folded = fold_issue_for_command(issue, config["owner"], write_log=wl_store, forge=forge)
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
            write_log=wl_store,
        )
        out: dict[str, Any] = {
            "url": res["url"],
            "key": res["key"],
            "fq_key": f"{args.issue}:{res['key']}",
            "status": res["status"],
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
    ctx = _require_workdir_ctx(cwd)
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
        )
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
    owner = config["owner"]
    cwd = os.getcwd()
    ctx = _require_workdir_ctx(cwd)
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
        issue = forge.get_issue(args.issue)
        folded = fold_issue_for_command(issue, owner, write_log=wl_store, forge=forge)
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
            "origin": args.origin or args.file, "missing": missing,
        }
        body_msg = f"更新设计文档 v{next_ver}（hash={full_hash}，missing={missing}）"

        # Atomicity: dry-run validate + write companion file BEFORE mutating issue["body"]!
        record_entry(forge, config, args.issue, "design", fields, body_msg, cwd=cwd, dry_run=True, write_log=wl_store)
        written_comp = write_companion_file(prep.companion_doc, companion_out, cwd=cwd)

        with wl_store.write_session():
            forge.update_issue(args.issue, body=prep.content)
            try:
                res = record_entry(
                    forge, config, args.issue, "design", fields, body_msg, cwd=cwd, skip_sync=True, write_log=wl_store,
                )
            except ForgeError as exc:
                raise_stage_b_partial_remote_error(args.issue, [], exc, mutated_body=True)

        sync_warn = _try_nonfatal_sync(forge, args.issue, owner)
        out: dict[str, Any] = {
            "url": res["url"], "key": res["key"], "hash": full_hash,
            "design_hash": d_hash, "te_hash": t_hash, "missing": missing,
            **build_design_cli_summary(prep.report),
        }
        if prep.oversized_split is not None:
            out["oversized_split"] = {**prep.oversized_split, "companion_out": written_comp}
        if sync_warn:
            out["sync_warning"] = sync_warn
        print(json.dumps(out, ensure_ascii=False))
        return 0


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
                        warn_msg = _try_nonfatal_sync(forge, ref, owner, write_log=wl_store)
                        if warn_msg:
                            sync_warnings.append(warn_msg)
                    else:
                        _sync_labels_and_ledger(forge, ref, owner, write_log=wl_store)
                synced.append(ref)
        except TimeoutError as exc:
            if synced or recovered_intents or logged_duplicates:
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
                raise CommitStageError(
                    f"sync 已完成 {len(synced)} 个需求（{synced}）后等待需求 {ref} 锁超时：{exc}",
                    exit_code=3,
                    stage="B",
                    issue_ref=ref,
                    recovery=f"请由{'调度' if cleanup_obsolete else '搭档或调度'}重试 `{cmd_hint}`",
                    details=details,
                    cause=exc,
                ) from exc
            raise
        except (ForgeNetworkError, ForgeRateLimitError) as exc:
            if synced or recovered_intents or logged_duplicates:
                cmd_hint = f"loop sync --issue {ref}" + (" --cleanup-obsolete-prs" if cleanup_obsolete else "")
                details = (
                    {"closed_obsolete_prs": closed_obsolete_prs, "obsolete_pr_close_warnings": obsolete_pr_close_warnings}
                    if cleanup_obsolete
                    else {}
                )
                if recovered_intents:
                    details["recovered_intents"] = list(recovered_intents)
                if logged_duplicates:
                    details["logged_duplicates"] = list(logged_duplicates)
                raise CommitStageError(
                    f"sync 已完成 {len(synced)} 个需求（{synced}）后在 {ref} 遇到可重试平台错误：{exc}",
                    exit_code=3,
                    stage="B",
                    issue_ref=ref,
                    recovery=f"请由{'调度' if cleanup_obsolete else '搭档或调度'}重试 `{cmd_hint}`",
                    details=details,
                    cause=exc,
                ) from exc
            raise
        except ForgeError as exc:
            if synced or recovered_intents or logged_duplicates:
                cmd_hint = f"loop sync --issue {ref}" + (" --cleanup-obsolete-prs" if cleanup_obsolete else "")
                details = (
                    {"closed_obsolete_prs": closed_obsolete_prs, "obsolete_pr_close_warnings": obsolete_pr_close_warnings}
                    if cleanup_obsolete
                    else {}
                )
                if recovered_intents:
                    details["recovered_intents"] = list(recovered_intents)
                if logged_duplicates:
                    details["logged_duplicates"] = list(logged_duplicates)
                raise CommitStageError(
                    f"sync 已完成 {len(synced)} 个需求（{synced}）后在 {ref} 遇到不可重试平台错误：{exc}",
                    exit_code=4,
                    stage="B",
                    issue_ref=ref,
                    recovery=f"请排查权限或状态后由{'调度' if cleanup_obsolete else '搭档或调度'}运行 `{cmd_hint}`",
                    details=details,
                    cause=exc,
                ) from exc
            raise

    out_sync: dict[str, Any] = {"synced": synced}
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

    has_ro_flag = hasattr(forge, "read_only")
    prev_ro = getattr(forge, "read_only", False) if has_ro_flag else False
    if has_ro_flag:
        forge.read_only = True
    try:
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
            issues = [iss] if issue_visible_to_owner(iss, owner) else []
        else:
            issues = forge.list_loop_issues(config.get("repos", []), owner)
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
    finally:
        if has_ro_flag:
            forge.read_only = prev_ro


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
