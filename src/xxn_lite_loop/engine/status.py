"""Pure read-only status projection (`loop status --json`, Schema v1) sharing `evaluate_all_issues` with `loop_next`."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from ..forge import HostSessionSnapshot, format_fq_key
from ..repo_scope import RepoScope
from ..paths import FIX_BATCH_RE, is_fix_batch_unit
from ..telemetry_metrics import compute_issue_telemetry
from .actions import _unit_task_and_done_when
from .evaluate import evaluate_all_issues
from .fold import _claim_participating_repos_from_context
from .policies import (
    _completion_basis_info,
    _host_contradictions_for_issue,
    _host_running_briefs_for_issue,
    _merged_pr_order,
    _review_limit_trigger_key,
    _valid_merge_confirm_for_attempt,
    design_reconfirm_needed,
    is_attempt_invalidated_by_design,
    is_unit_done,
    review_limit_exceeded,
)
from .lifecycle import (
    _is_obsolete_ruling_unit,
    _unresolved_reconcile_bell,
    current_stage_obj,
    issue_lifecycle,
)
from .render import compute_labels
from .state import (
    FoldedIssue,
    UnitAttempt,
    _design_hash_of,
    _latest_ruling_for_parent,
    _te_hash_of,
    _unit_has_delivery,
    all_unstopped_briefs,
    collect_merge_evidence_errors,
    is_delivered_unstopped,
    is_inflight_delivered,
    is_merge_unit,
    is_retro_on,
    is_session_running,
    is_session_unstopped,
    resolve_brief_repos,
)

STATUS_SCHEMA_VERSION = 1

LIFECYCLE_VALUES: tuple[str, ...] = (
    "未开工/已停",
    "在跑",
    "收尾中",
    "复盘中",
    "被外部关闭",
    "已结束",
)


def _fix_batch_sort_key(unit_id: str) -> tuple[int, str]:
    m = FIX_BATCH_RE.match(unit_id)
    return (int(m.group(1)), unit_id) if m else (10**9, unit_id)


def _unit_kind(unit_id: str) -> str:
    if unit_id == "6":
        return "retro"
    if unit_id.startswith("裁决:"):
        return "ruling"
    if is_fix_batch_unit(unit_id):
        return "fix_batch"
    if unit_id == "跟进":
        return "follow"
    return "stage"


def _host_state_for_brief(fq_brief_key: str, host_sessions: dict[str, Any] | None) -> str:
    if host_sessions is None:
        return "unknown"
    sess = host_sessions.get(fq_brief_key)
    if not isinstance(sess, dict):
        return "missing"
    return "running" if sess.get("state") == "running" else "exited"


def _collect_blockers(
    folded: FoldedIssue,
    lifecycle: str,
    actions: list[dict[str, Any]],
    waiting: list[dict[str, Any]],
    host_sessions: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    blockers: list[dict[str, Any]] = []
    ref = folded.ref

    # 1. corrupted_record (A1 takes precedence even before lifecycle checks)
    for bad in folded.corrupted:
        blockers.append(
            {
                "kind": "corrupted_record",
                "summary": f"评论 #{bad.comment_id} 坏记录：{bad.error}",
                "ref": format_fq_key(ref, f"comment:{bad.comment_id}"),
            }
        )

    if lifecycle == "已结束":
        return blockers

    # 2. external_close
    if lifecycle == "被外部关闭":
        closed_at = folded.issue.get("closed_at") or "unknown"
        act_key = f"external-close:{ref}:{closed_at}"
        blk_ref = format_fq_key(ref, f"bell:{act_key}") if folded.has_bell_for(act_key) else ref
        blockers.append(
            {
                "kind": "external_close",
                "summary": "需求已被外部关闭但无收尾记录（对账不符）",
                "ref": blk_ref,
            }
        )

    # 3. host_contradiction
    for c_u, c_a, c_msg in _host_contradictions_for_issue(folded, host_sessions):
        blockers.append(
            {
                "kind": "host_contradiction",
                "summary": c_msg,
                "ref": format_fq_key(ref, f"brief:{c_u}#{c_a}"),
            }
        )

    # 4. reconcile_mismatch
    if folded.reconcile_patrols:
        latest_rp = folded.reconcile_patrols[-1]
        blockers.append(
            {
                "kind": "reconcile_mismatch",
                "summary": f"对账不符（{latest_rp['key']}）：{latest_rp.get('evidence', '')}",
                "ref": format_fq_key(ref, latest_rp["key"]),
            }
        )
    else:
        rec_bell = _unresolved_reconcile_bell(folded)
        if rec_bell is not None:
            blockers.append(
                {
                    "kind": "reconcile_mismatch",
                    "summary": f"本机写入日志对账不符（{rec_bell['key']}）",
                    "ref": format_fq_key(ref, rec_bell["key"]),
                }
            )

    # 5. merge_evidence
    merge_errs = folded.merge_evidence_errors or collect_merge_evidence_errors(folded)
    for err in merge_errs:
        ua_key = str(err["ua_key"])
        bkey = f"brief:{ua_key}"
        err_ref = format_fq_key(ref, bkey) if bkey in folded.by_key else format_fq_key(ref, ua_key)
        blockers.append(
            {
                "kind": "merge_evidence",
                "summary": f"合并证据异常（{ua_key}）：{err['reason']}",
                "ref": err_ref,
            }
        )

    # 6. stop_fail
    for u_id, att in all_unstopped_briefs(folded):
        if att.stop_fail_bell is not None and att.stopped is None:
            blockers.append(
                {
                    "kind": "stop_fail",
                    "summary": f"宿主结束会话失败（{u_id}#{att.attempt}），等搭档处理",
                    "ref": format_fq_key(ref, att.stop_fail_bell["key"]),
                }
            )

    # 7. missing_plan (A7: run=on without effective plan)
    if lifecycle == "在跑" and folded.plan is None:
        blockers.append(
            {
                "kind": "missing_plan",
                "summary": "需求已开工（run=on）但尚未有有效路线（plan）",
                "ref": format_fq_key(ref, folded.run["key"]) if folded.run else None,
            }
        )

    # 8. design_reconfirm
    if lifecycle == "在跑":
        reconf_nodes = design_reconfirm_needed(folded)
        if reconf_nodes and folded.design is not None:
            blockers.append(
                {
                    "kind": "design_reconfirm",
                    "summary": f"设计已更新为 {folded.design['key']}，需重新确认：{'、'.join(reconf_nodes)}",
                    "ref": format_fq_key(ref, folded.design["key"]),
                }
            )

    # 9 & 10. review_limit_locked & unit_stuck on active non-ended units
    if lifecycle != "收尾中":
        candidate_units: list[str] = []
        if lifecycle == "复盘中":
            candidate_units.append("6")
        else:
            cur_st = current_stage_obj(folded)
            if cur_st is not None:
                candidate_units.append(str(cur_st["id"]))
            for uid in sorted(folded.unit_attempts.keys(), key=_fix_batch_sort_key):
                if is_fix_batch_unit(uid) and not is_unit_done(folded, uid):
                    candidate_units.append(uid)

        seen_cand: set[str] = set()
        for uid in candidate_units:
            if uid in seen_cand or is_unit_done(folded, uid):
                continue
            seen_cand.add(uid)
            att = folded.effective_latest_attempt(uid)
            if att is None:
                continue
            if review_limit_exceeded(folded.plan, att):
                trig_key = _review_limit_trigger_key(folded.plan, att)
                blockers.append(
                    {
                        "kind": "review_limit_locked",
                        "summary": f"单元 {uid}#{att.attempt} 评审轮次达到上限已锁死",
                        "ref": format_fq_key(ref, trig_key),
                    }
                )
            if (
                att.receipt is not None
                and not att.late_delivery
                and att.receipt.get("status") == "卡住"
                and _latest_ruling_for_parent(folded, uid, att.attempt) is None
            ):
                reason = str(att.receipt.get("reason") or "单元卡住")
                blockers.append(
                    {
                        "kind": "unit_stuck",
                        "summary": f"单元 {uid}#{att.attempt} 卡住：{reason}",
                        "ref": format_fq_key(ref, att.receipt["key"]),
                    }
                )

    # 11. mainline partner-bell blockers & unrecognized_state
    _MAINLINE_BELL_BLOCKERS: tuple[tuple[str, str, str], ...] = (
        ("design-missing:", "design_missing", "进入阶段交付前缺少设计或设计缺失必填项"),
        ("placeholder-3:", "placeholder_3", "阶段 3 仍为占位，需补第二版路线展开子阶段"),
        ("plan-incomplete:", "plan_incomplete", "路线缺少阶段 3 及之后内容，需补充新版路线"),
    )
    seen_bell_blockers: set[tuple[str, str]] = set()
    for act in actions:
        if act.get("type") != "记门铃并敲门铃":
            continue
        k = str(act.get("key") or "")
        for prefix, bkind, default_summary in _MAINLINE_BELL_BLOCKERS:
            if k.startswith(prefix):
                dedup_id = (bkind, k)
                if dedup_id not in seen_bell_blockers:
                    seen_bell_blockers.add(dedup_id)
                    blockers.append(
                        {
                            "kind": bkind,
                            "summary": str(act.get("message") or default_summary),
                            "ref": format_fq_key(ref, str(act.get("bell_key") or f"bell:{k}")),
                        }
                    )
                break
    for w in waiting:
        if w.get("on") != "搭档":
            continue
        wref = str(w.get("ref") or "")
        marker = f"{ref}:bell:"
        bell_body = wref[len(marker):] if wref.startswith(marker) else ""
        if not bell_body:
            continue
        for prefix, bkind, default_summary in _MAINLINE_BELL_BLOCKERS:
            if bell_body.startswith(prefix):
                dedup_id = (bkind, bell_body)
                if dedup_id not in seen_bell_blockers:
                    seen_bell_blockers.add(dedup_id)
                    blockers.append(
                        {
                            "kind": bkind,
                            "summary": str(w.get("why") or default_summary),
                            "ref": wref,
                        }
                    )
                break

    seen_unrec: set[str] = set()
    for act in actions:
        u = str(act.get("unit") or "")
        k = str(act.get("key") or "")
        if u.startswith("裁决:认不出:") or k.startswith(f"unrecognized:{ref}:"):
            ru_tag = u or k
            if ru_tag not in seen_unrec:
                seen_unrec.add(ru_tag)
                blockers.append(
                    {
                        "kind": "unrecognized_state",
                        "summary": f"需求处于无法识别的状态（{ru_tag}）",
                        "ref": act.get("fq_brief_key") or format_fq_key(ref, k),
                    }
                )
    for w in waiting:
        u = str(w.get("unit") or "")
        wref = str(w.get("ref") or "")
        if u.startswith("裁决:认不出:") or f":bell:unrecognized:{ref}:" in wref:
            ru_tag = u or wref
            if ru_tag not in seen_unrec:
                seen_unrec.add(ru_tag)
                blockers.append(
                    {
                        "kind": "unrecognized_state",
                        "summary": f"需求处于无法识别的状态（{ru_tag}）",
                        "ref": wref or None,
                    }
                )

    return blockers


def _select_current_unit_id(
    folded: FoldedIssue,
    lifecycle: str,
    actions: list[dict[str, Any]],
    waiting: list[dict[str, Any]],
) -> str | None:
    if lifecycle in {"已结束", "收尾中"}:
        return None

    # ② Active non-ended mainline ruling unit
    active_rulings: set[str] = set()
    for uid in sorted(folded.unit_attempts.keys()):
        if not uid.startswith("裁决:"):
            continue
        ru_att = folded.effective_latest_attempt(uid)
        if ru_att is None or _is_obsolete_ruling_unit(folded, uid):
            continue
        if (
            not is_unit_done(folded, uid)
            or is_session_unstopped(uid, ru_att)
            or any(a.get("stage") == uid for a in folded.active_unanswered_asks)
        ):
            active_rulings.add(uid)
    for act in actions:
        u = str(act.get("unit") or "")
        if u.startswith("裁决:") and not _is_obsolete_ruling_unit(folded, u):
            active_rulings.add(u)
    for w in waiting:
        u = str(w.get("unit") or "")
        if u.startswith("裁决:") and not _is_obsolete_ruling_unit(folded, u):
            active_rulings.add(u)
    if active_rulings:
        return sorted(active_rulings)[0]

    # ③ Retro stage 6
    if lifecycle == "复盘中":
        return "6"

    # ④ Unfinished fix batch 3.修-B<k>
    fix_batches: set[str] = set()
    for uid in folded.unit_attempts.keys():
        if is_fix_batch_unit(uid) and folded.effective_latest_attempt(uid) is not None and not is_unit_done(folded, uid):
            fix_batches.add(uid)
    for act in actions:
        u = str(act.get("unit") or "")
        if is_fix_batch_unit(u) and not is_unit_done(folded, u):
            fix_batches.add(u)
    for w in waiting:
        u = str(w.get("unit") or "")
        if is_fix_batch_unit(u) and not is_unit_done(folded, u):
            fix_batches.add(u)
    if fix_batches:
        return sorted(fix_batches, key=_fix_batch_sort_key)[0]

    # ⑤ Current stage in effective plan
    cur_st = current_stage_obj(folded)
    if cur_st is not None:
        return str(cur_st["id"])

    return None


def _compute_unit_status(
    folded: FoldedIssue,
    lifecycle: str,
    unit_id: str,
    att: UnitAttempt | None,
    actions: list[dict[str, Any]],
    waiting: list[dict[str, Any]],
    blockers: list[dict[str, Any]],
) -> str:
    has_unanswered_ask = any(a.get("stage") == unit_id for a in folded.active_unanswered_asks)
    has_user_wait = any(w.get("on") == "用户" and w.get("unit") == unit_id for w in waiting)
    has_ask_action = any(a.get("type") == "记待您确认并敲搭档" and a.get("unit") == unit_id for a in actions)
    has_open_or_queue = any(a.get("type") == "开会话" and a.get("unit") == unit_id for a in actions) or any(
        w.get("why") == "等名额" and w.get("unit") == unit_id for w in waiting
    )
    has_partner_wait = any(w.get("on") == "搭档" and w.get("unit") == unit_id for w in waiting)

    if att is None or att.brief is None:
        if has_unanswered_ask or has_user_wait or has_ask_action:
            return "waiting_confirm"
        if has_open_or_queue:
            return "pending_open"
        if has_partner_wait or blockers:
            return "blocked"
        return "pending_open"

    if att.stop_fail_bell is not None and att.stopped is None:
        return "blocked"
    if is_inflight_delivered(folded, unit_id, att) or is_delivered_unstopped(unit_id, att):
        return "delivered_unstopped"
    if is_session_running(unit_id, att):
        return "running"

    if not is_unit_done(folded, unit_id):
        if blockers or lifecycle == "被外部关闭":
            return "blocked"
        if review_limit_exceeded(folded.plan, att):
            return "blocked"
        if (
            att.receipt is not None
            and not att.late_delivery
            and att.receipt.get("status") == "卡住"
            and _latest_ruling_for_parent(folded, unit_id, att.attempt) is None
        ):
            return "blocked"

    if is_attempt_invalidated_by_design(folded, unit_id, att):
        return "blocked" if design_reconfirm_needed(folded) else "pending_open"

    if lifecycle == "未开工/已停":
        if has_unanswered_ask:
            return "waiting_confirm"
        if is_unit_done(folded, unit_id):
            return "done"
        return "pending_open"

    if lifecycle == "在跑" and not blockers and is_merge_unit(unit_id):
        if any(a.get("type") == "合进基线" and a.get("unit") == unit_id and a.get("attempt") == att.attempt for a in actions):
            return "ready_to_merge"
        if (
            _completion_basis_info(folded, unit_id, att) is not None
            and _valid_merge_confirm_for_attempt(folded, unit_id, att, folded.plan) is not None
            and _merged_pr_order(folded, unit_id, att) is None
            and att.merge_failure is None
        ):
            return "ready_to_merge"

    if has_unanswered_ask or has_user_wait or has_ask_action:
        return "waiting_confirm"
    if has_open_or_queue:
        return "pending_open"
    if is_unit_done(folded, unit_id):
        if has_partner_wait:
            return "blocked"
        return "done"
    if att.stopped is not None and not _unit_has_delivery(unit_id, att):
        return "pending_open"
    return "blocked"


def _build_current_unit(
    folded: FoldedIssue,
    lifecycle: str,
    actions: list[dict[str, Any]],
    waiting: list[dict[str, Any]],
    blockers: list[dict[str, Any]],
) -> dict[str, Any] | None:
    uid = _select_current_unit_id(folded, lifecycle, actions, waiting)
    if uid is None:
        return None
    _, _, name = _unit_task_and_done_when(folded, uid)
    att = folded.effective_latest_attempt(uid)
    brief = att.brief if att is not None else None
    bkey = str(brief["key"]) if brief is not None else None
    fq_bkey = format_fq_key(folded.ref, bkey) if bkey is not None else None
    branch = brief.get("branch") if (brief is not None and isinstance(brief.get("branch"), str)) else None
    workdir = brief.get("workdir") if brief is not None else None
    return {
        "id": uid,
        "name": name,
        "kind": _unit_kind(uid),
        "attempt": att.attempt if att is not None else None,
        "status": _compute_unit_status(folded, lifecycle, uid, att, actions, waiting, blockers),
        "branch": branch,
        "workdir": workdir,
        "brief_key": bkey,
        "fq_brief_key": fq_bkey,
        "design_invalidated": bool(is_attempt_invalidated_by_design(folded, uid, att)),
        "review_limit_locked": bool(review_limit_exceeded(folded.plan, att)),
    }


def build_issue_status(
    folded: FoldedIssue,
    actions: list[dict[str, Any]],
    waiting: list[dict[str, Any]],
    *,
    host_sessions: dict[str, Any] | None = None,
    host_snapshot: HostSessionSnapshot | None = None,
) -> dict[str, Any]:
    """Build Schema v1 status object for a single folded issue."""
    ref = folded.ref
    eff_sessions = (
        host_sessions
        if host_sessions is not None
        else (host_snapshot.sessions if (host_snapshot is not None and host_snapshot.trusted) else None)
    )
    eff_snapshot = (
        host_snapshot
        if host_snapshot is not None
        else (HostSessionSnapshot(trusted=True, sessions=host_sessions) if host_sessions is not None else None)
    )
    lifecycle = issue_lifecycle(folded)
    blockers = _collect_blockers(folded, lifecycle, actions, waiting, eff_sessions)
    telemetry = compute_issue_telemetry(folded, eff_snapshot)

    plan_info: dict[str, Any] | None = None
    if folded.plan is not None:
        raw_rl = folded.plan.get("review_limit")
        plan_info = {
            "version": int(folded.plan["version"]),
            "tier": str(folded.effective_plan_tier),
            "review_limit": int(raw_rl) if raw_rl is not None else None,
            "retro": bool(is_retro_on(folded.plan)),
            "follow_group": str(folded.plan.get("follow_group") or ""),
            "redo": [str(x) for x in (folded.plan.get("redo") or [])],
            "ineffective_plans": [
                {"version": int(pl["version"]), "waiting_on": [str(w) for w in waiting_asks]}
                for pl, waiting_asks in folded.ineffective_plans
            ],
        }

    design_info: dict[str, Any] | None = None
    if folded.design is not None:
        design_info = {
            "version": int(folded.design["version"]),
            "key": str(folded.design["key"]),
            "hash": str(folded.design["hash"]),
            "design_hash": _design_hash_of(folded.design),
            "te_hash": _te_hash_of(folded.design),
            "missing": [str(m) for m in (folded.design.get("missing") or [])],
            "baseline_established": bool(folded.design_baseline_established),
            "reconfirm_needed": list(design_reconfirm_needed(folded)),
        }

    cur_st = current_stage_obj(folded)
    cur_st_id = str(cur_st["id"]) if cur_st is not None else None
    stages: list[dict[str, Any]] = []
    if folded.plan is not None:
        for st in folded.plan.get("stages") or []:
            sid = str(st["id"])
            stages.append(
                {
                    "id": sid,
                    "name": str(st.get("name") or ""),
                    "done": bool(is_unit_done(folded, sid)),
                    "current": (cur_st_id == sid and lifecycle not in {"已结束", "收尾中", "复盘中"}),
                    "attempts": len(folded.unit_attempts.get(sid) or {}),
                    "redo_cutoff": sid in folded.redo_cutoff,
                }
            )

    participating = _claim_participating_repos_from_context(
        folded.issue, ref, {}, folded.plan, folded.intake
    )
    active_sessions: list[dict[str, Any]] = []
    for u_id, att in all_unstopped_briefs(folded):
        assert att.brief is not None
        bkey = str(att.brief["key"])
        plan_at_brief = folded.plan_effective_at(folded.record_index.get(bkey, att.first_idx))
        brief = att.brief
        if isinstance(brief.get("workdir"), list):
            brief = {**brief, "workdir": None}
        participating.update(_claim_participating_repos_from_context(
            folded.issue, ref, brief, plan_at_brief, folded.intake
        ))
        fq_bkey = format_fq_key(ref, bkey)
        if is_inflight_delivered(folded, u_id, att):
            git_state = "inflight_delivered"
        elif is_delivered_unstopped(u_id, att):
            git_state = "delivered_unstopped"
        else:
            git_state = "running"
        active_sessions.append(
            {
                "unit": u_id,
                "attempt": int(att.attempt),
                "session": str(att.brief.get("session") or ""),
                "brief_key": bkey,
                "fq_brief_key": fq_bkey,
                "git_state": git_state,
                "host_state": _host_state_for_brief(fq_bkey, eff_sessions),
                "stop_fail": bool(att.stop_fail_bell is not None and att.stopped is None),
                "workdir": att.brief.get("workdir"),
                "branch": att.brief.get("branch") if isinstance(att.brief.get("branch"), str) else None,
            }
        )

    waiting_out = [
        {
            "on": str(w["on"]),
            "unit": str(w["unit"]) if w.get("unit") else None,
            "attempt": int(w["attempt"]) if w.get("attempt") is not None else None,
            "ref": str(w.get("ref") or ""),
            "why": str(w["why"]) if w.get("why") is not None else None,
            "ask": str(w["ask"]) if w.get("ask") is not None else None,
            "brief": str(w["brief"]) if w.get("brief") is not None else None,
            "session": str(w["session"]) if w.get("session") is not None else None,
        }
        for w in waiting
    ]

    pending_actions_out = [
        {
            "type": str(a["type"]),
            "key": str(a["key"]),
            "unit": str(a["unit"]) if a.get("unit") else None,
            "attempt": int(a["attempt"]) if a.get("attempt") is not None else None,
            "session": str(a["session"]) if a.get("session") else None,
            "to": str(a["to"]) if a.get("to") else None,
            "step": str(a["step"]) if a.get("step") else None,
        }
        for a in actions
    ]

    unanswered_asks_out = [
        {
            "key": str(a["key"]),
            "fq_key": format_fq_key(ref, str(a["key"])),
            "topic": str(a.get("topic") or ""),
            "stage": str(a.get("stage") or ""),
            "attempt": int(a["attempt"]) if a.get("attempt") is not None else None,
            "options": [str(o) for o in (a.get("options") or [])],
            "recommendation": str(a["recommendation"]) if a.get("recommendation") is not None else None,
            "pr": str(a["pr"]) if a.get("pr") is not None else None,
            "head": str(a["head"]) if a.get("head") is not None else None,
            "summary": str(folded.comment_body_by_key.get(a["key"]) or a.get("topic") or ""),
        }
        for a in folded.active_unanswered_asks
    ]

    pending_probs = folded.pending_problems()
    open_problems_out = [
        {
            "pid": p.pid,
            "key": str(p.latest_record["key"]),
            "triage": str(p.triage),
            "state": str(p.state),
            "baseline": str(p.baseline),
            "repro": str(p.repro or ""),
            "unfixed_streak": int(p.unfixed_streak),
        }
        for p in pending_probs
    ]

    by_triage = {"修": 0, "不修": 0, "有争议": 0, "改设计": 0}
    by_state = {"待修": 0, "已修": 0, "已复测": 0, "关闭": 0}
    for p in folded.problems.values():
        if p.triage in by_triage:
            by_triage[p.triage] += 1
        if p.state in by_state:
            by_state[p.state] += 1

    closed_info: dict[str, Any] | None = None
    if folded.close is not None:
        closed_info = {
            "result": str(folded.close["result"]),
            "reason": str(folded.close.get("reason") or ""),
            "at_stage": str(folded.close.get("at_stage") or ""),
            "key": str(folded.close["key"]),
        }

    latest_toggle = folded.latest_follow_toggle()
    has_unstopped_follow = any(u_id == "跟进" for u_id, _ in all_unstopped_briefs(folded))
    follow_active = bool(
        has_unstopped_follow
        or (
            latest_toggle is not None
            and latest_toggle.get("action") == "开始"
            and folded.close is None
            and lifecycle != "已结束"
        )
    )
    follow_group = ""
    if latest_toggle and latest_toggle.get("group"):
        follow_group = str(latest_toggle["group"])
    elif folded.plan and folded.plan.get("follow_group"):
        follow_group = str(folded.plan["follow_group"])

    history = {
        "total_records": len(folded.records),
        "voided_comments": len(folded.voided_comment_ids),
        "design_versions": sum(1 for r in folded.records if r.get("kind") == "design"),
        "plan_versions": sum(1 for r in folded.records if r.get("kind") == "plan"),
        "redo_units": sorted(folded.redo_cutoff.keys()),
        "unit_attempts_total": sum(len(atts) for atts in folded.unit_attempts.values()),
        "reopen_count": sum(max(0, len(atts) - 1) for atts in folded.unit_attempts.values()),
        "review_rounds": sum(1 for r in folded.records if r.get("kind") == "review"),
        "review_blocking_rounds": sum(
            1
            for r in folded.records
            if r.get("kind") == "review" and (int(r.get("blocking", 0)) > 0 or not bool(r.get("pass", False)))
        ),
        "rulings_count": sum(1 for r in folded.records if r.get("kind") == "ruling"),
        "merge_failures_count": sum(1 for r in folded.records if r.get("kind") == "merge"),
        "patrol_findings_count": len(folded.patrols),
        "merged_prs": [
            {
                "unit_attempt": str(ua_key),
                "pr": str(info.get("pr") or ""),
                "repo": str(info.get("repo") or folded.issue["repo"]),
                "head": str(info.get("head") or ""),
                "base_branch": str(info.get("base_branch") or ""),
            }
            for ua_key, info in sorted(folded.merged_prs.items())
            if isinstance(info, dict)
        ],
        "follow": {
            "active": follow_active,
            "group": follow_group,
            "summaries_count": sum(1 for f in folded.follows if f.get("action") == "摘要"),
            "commitments_count": sum(1 for f in folded.follows if f.get("action") == "新承诺"),
        },
    }

    return {
        "issue": ref,
        "repos": list(dict.fromkeys([*resolve_brief_repos(folded), *sorted(participating)])),
        "repo": str(folded.issue["repo"]),
        "number": int(folded.issue["number"]),
        "title": str(folded.issue.get("title") or ""),
        "state": str(folded.issue.get("state") or "open"),
        "lifecycle": lifecycle,
        "labels": [str(lb) for lb in (folded.issue.get("labels") or [])],
        "derived_labels": compute_labels(folded),
        "run": str(folded.run["state"]) if folded.run else None,
        "blocked": len(blockers) > 0,
        "blockers": blockers,
        "plan": plan_info,
        "design": design_info,
        "current_unit": _build_current_unit(folded, lifecycle, actions, waiting, blockers),
        "stages": stages,
        "active_sessions": active_sessions,
        "waiting": waiting_out,
        "pending_actions": pending_actions_out,
        "unanswered_asks": unanswered_asks_out,
        "open_problems": open_problems_out,
        "problems_summary": {
            "total": len(folded.problems),
            "open": len(open_problems_out),
            "by_triage": by_triage,
            "by_state": by_state,
        },
        "closed": closed_info,
        "history": history,
        "cost_breakdown": telemetry["cost_breakdown"],
        "duration_breakdown": telemetry["duration_breakdown"],
    }


def loop_status(
    issues: list[dict[str, Any]],
    config: dict[str, Any],
    *,
    issue_filter: str | None = None,
    host_sessions: dict[str, Any] | None = None,
    host_snapshot: HostSessionSnapshot | None = None,
    inflight_by_issue: dict[str, dict[str, Any]] | None = None,
    include_ended: bool = False,
    incomplete_repos: Collection[str] | None = None,
    scope: RepoScope = RepoScope(),
) -> dict[str, Any]:
    """Pure function: (issues, config, host_sessions) -> Schema v1 JSON status output."""
    eff_sessions = (
        host_sessions
        if host_sessions is not None
        else (host_snapshot.sessions if (host_snapshot is not None and host_snapshot.trusted) else None)
    )
    ordered_refs, folded_map, lc_map, eval_actions, eval_waiting = evaluate_all_issues(
        issues,
        config,
        host_sessions=eff_sessions,
        inflight_by_issue=inflight_by_issue,
        incomplete_repos=incomplete_repos,
    )

    target_refs = [
        ref
        for ref in ordered_refs
        if (issue_filter is None or ref == issue_filter)
        and scope.contains(ref)
        and folded_map[ref].intake is not None
        and (include_ended or issue_filter is not None or lc_map[ref] != "已结束")
    ]

    by_lifecycle = {lc: 0 for lc in LIFECYCLE_VALUES}
    issue_items: list[dict[str, Any]] = []
    total_actions = 0
    all_target_waiting: list[dict[str, Any]] = []
    any_non_ended_has_action = False
    any_session_running = False

    for ref in target_refs:
        folded = folded_map[ref]
        lc = lc_map[ref]
        iss_actions = eval_actions[ref]
        iss_waiting = eval_waiting[ref]
        item = build_issue_status(
            folded,
            iss_actions,
            iss_waiting,
            host_sessions=eff_sessions,
            host_snapshot=host_snapshot,
        )
        issue_items.append(item)
        if lc in by_lifecycle:
            by_lifecycle[lc] += 1
        total_actions += len(iss_actions)
        all_target_waiting.extend(iss_waiting)
        if lc != "已结束" and folded.intake is not None:
            if iss_actions:
                any_non_ended_has_action = True
            if all_unstopped_briefs(folded):
                any_session_running = True
            elif eff_sessions is not None and _host_running_briefs_for_issue(folded, eff_sessions):
                any_session_running = True

    any_patrol_wait = any(w.get("on") == "巡检" for w in all_target_waiting)
    if any(w.get("on") == "会话" for w in all_target_waiting):
        any_session_running = True

    idle = (total_actions == 0) and (not any_session_running) and (not any_patrol_wait)
    patrol_needed = any_session_running or any_non_ended_has_action or any_patrol_wait

    return {
        "schema_version": STATUS_SCHEMA_VERSION,
        "owner": str(config["owner"]),
        "filter": {
            "issue": issue_filter,
            "include_ended": bool(include_ended),
            **({"repos": list(scope.repos)} if scope.repos and not scope.group else {}),
            **({"group": scope.group} if scope.group else {}),
        },
        "incomplete_repos": sorted(incomplete_repos or ()),
        "summary": {
            "incomplete_repos": sorted(incomplete_repos or ()),
            "total_issues": len(issue_items),
            "by_lifecycle": by_lifecycle,
            "blocked_issues": sum(1 for it in issue_items if it["blocked"]),
            "waiting_user_issues": sum(1 for it in issue_items if any(w["on"] == "用户" for w in it["waiting"])),
            "active_session_count": sum(len(it["active_sessions"]) for it in issue_items),
            "pending_action_count": total_actions,
            "idle": idle,
            "patrol_needed": patrol_needed,
        },
        "issues": issue_items,
    }
