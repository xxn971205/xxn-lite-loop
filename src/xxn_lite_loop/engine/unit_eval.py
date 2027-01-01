"""Single-unit evaluation and standalone ruling outcomes."""

from __future__ import annotations

import hashlib
from typing import Any

from ..schema import MAINLINE_ASK_KEY_RE, is_fix_batch_unit, is_valid_mainline_targets, pr_token
from ..config_schema import CONFIG_LOCATION_HINT
from ..forge import format_fq_key

from .derived import DerivedIssueState
from .state import (
    MERGE_RELEASE_NOTICE,
    delivery_pr_problem,
    FoldedIssue,
    UNFIXED_PROBLEM_TRIGGER_RE,
    UnitAttempt,
    _latest_ruling_for_parent,
    _pending_ruling_unit_for_parent,
    _ruling_unit_parent,
    _valid_patrols_for_attempt,
    is_confirm_node_off,
    is_delivered_unstopped,
    is_inflight_delivered,
    is_merge_unit,
    is_session_running,
    is_session_unstopped,
    is_stage_unit,
    session_title,
)
from .policies import (
    _handover_trigger,
    _ask_has_any_confirm,
    _ask_matches_confirm_node,
    _consecutive_lost_streak,
    _formal_node_rejection,
    _is_formal_rejection,
    _latest_review_has_blocking,
    _latest_unit_ask_answer,
    _merge_failures_since_last_ruling,
    _review_limit_trigger_key,
    _session_waiting_item,
    _unit_node_confirmed_record,
    is_merge_ask_superseded,
    mainline_targets_drifted,
    next_mainline_ask_key,
    ruling_policy_for_unit,
)
from ..follow_session import obsolete_follows
from .lifecycle import (
    _running_follow_attempt,
    _unresolved_reconcile_bell,
    is_unit_pending_open,
)
from .actions import (
    _ask_action,
    _auto_confirm_action,
    _batch_problems_for_unit,
    _bell_action,
    _close_record_action,
    _emit_or_wait_stop,
    _follow_stop_record_action,
    _merge_action,
    _open_unit_action,
)

def _has_unanswered_node_ask(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt,
    node: str,
) -> bool:
    for a in att.asks.values():
        if folded.is_ask_voided_by_redo(a) or is_merge_ask_superseded(folded, a["key"]):
            continue
        if not _ask_matches_confirm_node(a, node, unit_id, att.attempt):
            continue
        if not _ask_has_any_confirm(folded, a):
            return True
    return False


def _evaluate_standalone_ruling_outcome(
    folded: FoldedIssue,
    derived: DerivedIssueState,
    ru_id: str,
    ru_att: UnitAttempt,
    *,
    in_retro: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Evaluate B7/B10/Table C for problem-triggered (`裁决:problem:...`) and unrecognized (`裁决:认不出:...`) rulings."""
    ref = folded.ref
    actions: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []
    r_rec = ru_att.ruling
    if r_rec is None or ru_att.late_delivery:
        return actions, waiting

    policy = ruling_policy_for_unit(folded, ru_id)
    outcome = r_rec["outcome"]
    if outcome != "超出授权":
        return actions, waiting

    ask_key = f"ask:待您裁决:{ru_id}#{ru_att.attempt}"
    if ask_key not in derived.confirmations.ask_keys:
        rec_choice = r_rec.get("recommendation") if r_rec.get("recommendation") in policy["ask_options"] else policy["ask_options"][0]
        actions.append(
            _ask_action(
                folded,
                ask_key=ask_key,
                unit_id=ru_id,
                attempt=ru_att.attempt,
                topic="待您裁决",
                options=policy["ask_options"],
                recommendation=rec_choice,
                refs=[r_rec["key"]],
                summary=r_rec["instructions"],
            )
        )
        return actions, waiting

    conf = derived.confirmations.answers_by_ask.get(ask_key)
    if conf is None:
        waiting.append({"issue": ref, "unit": ru_id, "on": "用户", "ref": format_fq_key(ref, ask_key), "ask": ask_key})
        return actions, waiting

    choice = conf.get("choice")
    if policy["category"] == "problem":
        if choice in {"修", "不修"}:
            return actions, waiting
        if choice == "回需求规划":
            # Waiting for partner to record new plan with refs=[ask_key] and redo incl. 2 & 4
            waiting.append(
                {
                    "issue": ref,
                    "unit": ru_id,
                    "on": "搭档",
                    "ref": format_fq_key(ref, conf["key"]),
                    "why": f"等待搭档记新路线（refs 需指向 {ask_key}，redo 至少含 2 和 4）",
                }
            )
            return actions, waiting
        if choice == "收尾（暂停）":
            if not in_retro:
                actions.append(_close_record_action(folded, "暂停", "问题裁决超出授权，用户选择暂停收尾", refs=[conf["key"]]))
            return actions, waiting
        if choice == "收尾（放弃）":
            if not in_retro:
                actions.append(_close_record_action(folded, "放弃", "问题裁决超出授权，用户选择放弃收尾", refs=[conf["key"]]))
            return actions, waiting

    elif policy["category"] == "unrecognized":
        if choice == "交搭档处理":
            waiting.append(
                {
                    "issue": ref,
                    "unit": ru_id,
                    "on": "搭档",
                    "ref": format_fq_key(ref, conf["key"]),
                    "why": "认不出状态已交搭档处理，等待搭档记新记录",
                }
            )
            return actions, waiting
        if choice == "收尾（暂停）":
            if not in_retro:
                actions.append(_close_record_action(folded, "暂停", "认不出状态裁决，用户选择暂停收尾", refs=[conf["key"]]))
            return actions, waiting
        if choice == "收尾（放弃）":
            if not in_retro:
                actions.append(_close_record_action(folded, "放弃", "认不出状态裁决，用户选择放弃收尾", refs=[conf["key"]]))
            return actions, waiting

    return actions, waiting


def _evaluate_unit(
    folded: FoldedIssue,
    derived: DerivedIssueState,
    config: dict[str, Any],
    unit_id: str,
    *,
    paused: bool,
    spawned_ruling_units: list[tuple[str, str]],
    in_retro: bool = False,
    host_sessions: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Evaluate a single work unit strictly following 5.2 Table B (B1–B14) & Table C (R5)."""
    ref = folded.ref
    actions: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []

    unit = derived.unit(unit_id)

    # Follow unit special handling
    if unit_id == "跟进":
        running_follow = _running_follow_attempt(folded)
        for obsolete in obsolete_follows(folded):
            toggle = folded.latest_follow_toggle()
            stop_refs = [toggle["key"]] if toggle else []
            _emit_or_wait_stop(
                folded,
                "跟进",
                obsolete,
                reason="结束已停或与当前开始不符的跟进会话",
                trigger_refs=stop_refs,
                actions=actions,
                waiting=waiting,
            )
        if actions or waiting:
            return actions, waiting
        if paused:
            if running_follow is not None:
                ho = _handover_trigger(folded, "跟进", running_follow)
                if ho is not None:
                    tkey, reason, _ = ho
                    _emit_or_wait_stop(
                        folded,
                        "跟进",
                        running_follow,
                        reason=f"{reason}，结束旧会话",
                        trigger_refs=[tkey],
                        actions=actions,
                        waiting=waiting,
                    )
                    return actions, waiting
                valid_fp = _valid_patrols_for_attempt("跟进", running_follow)
                lost_f = [p for p in valid_fp if p["finding"] == "失联"]
                if lost_f:
                    _emit_or_wait_stop(
                        folded,
                        "跟进",
                        running_follow,
                        reason="巡检报失联，结束跟进会话确认已退出",
                        trigger_refs=[lost_f[-1]["key"]],
                        actions=actions,
                        waiting=waiting,
                    )
                    return actions, waiting
                drift_f = [p for p in valid_fp if p["finding"] in {"偏离", "轮数过多"}]
                if len(drift_f) >= 2:
                    _emit_or_wait_stop(
                        folded,
                        "跟进",
                        running_follow,
                        reason=f"跟进会话{drift_f[-1]['finding']}第 {len(drift_f)} 次，结束会话",
                        trigger_refs=[drift_f[-1]["key"]],
                        actions=actions,
                        waiting=waiting,
                    )
                    return actions, waiting
            return actions, waiting

    # Standalone ruling units (problem-triggered / unrecognized) with delivered ruling -> B7/B10/Table C
    parent = _ruling_unit_parent(folded, unit_id)
    if unit_id.startswith("裁决:") and parent is None:
        att_ru = unit.latest_attempt
        if att_ru is not None and att_ru.ruling is not None and not att_ru.late_delivery:
            if att_ru.stopped is None:
                _emit_or_wait_stop(
                    folded,
                    unit_id,
                    att_ru,
                    reason="裁决会话已交回，先结束宿主会话再推进",
                    trigger_refs=[att_ru.ruling["key"]],
                    actions=actions,
                    waiting=waiting,
                )
                return actions, waiting
            if paused:
                return actions, waiting
            return _evaluate_standalone_ruling_outcome(folded, derived, unit_id, att_ru, in_retro=in_retro)

    stage = parent[0] if parent else unit_id
    if is_stage_unit(stage) and (derived.conflicts.pending_choice_ask or derived.conflicts.pending_repair):
        return actions, waiting

    # B12: Done
    if unit.done:
        return actions, waiting

    # B14: Pending open
    if is_unit_pending_open(folded, unit_id):
        if paused:
            return actions, waiting
        if is_stage_unit(unit_id):
            return actions, waiting
        next_att = unit.max_attempt + 1
        open_refs: list[str] = []
        reason_label = ""
        if is_fix_batch_unit(unit_id):
            pids = _batch_problems_for_unit(folded, unit_id, derived=derived)
            open_refs = [prob.latest_record["key"] for p in pids if (prob := folded.problem(p))]
        elif unit_id.startswith("裁决:"):
            trigger = unit_id.split("裁决:", 1)[1]
            if not trigger.startswith("认不出:"):
                m_unf = UNFIXED_PROBLEM_TRIGGER_RE.match(trigger)
                open_refs = [m_unf.group(1)] if m_unf else [trigger]
            for ru_id, r_lbl in spawned_ruling_units:
                if ru_id == unit_id:
                    reason_label = r_lbl
                    break
        elif unit_id == "跟进":
            toggle = folded.latest_follow_toggle()
            if toggle:
                open_refs = [toggle["key"]]
        actions.append(_open_unit_action(folded, config, unit_id, next_att, refs=open_refs, reason_label=reason_label, derived=derived))
        return actions, waiting

    att = unit.latest_attempt
    if att is None:
        return actions, waiting

    next_att = unit.max_attempt + 1
    running_now = is_session_running(unit_id, att)
    unstopped_now = is_session_unstopped(unit_id, att)

    if is_inflight_delivered(folded, unit_id, att):
        return actions, waiting

    # R5-H2: Delivered non-follow session MUST be stopped before any further progression
    if is_delivered_unstopped(unit_id, att):
        dkey = att.ruling["key"] if (unit_id.startswith("裁决:") and att.ruling) else (att.receipt["key"] if att.receipt else "")
        _emit_or_wait_stop(
            folded,
            unit_id,
            att,
            reason="会话已交回，先结束宿主会话再推进",
            trigger_refs=[dkey] if dkey else [],
            actions=actions,
            waiting=waiting,
        )
        return actions, waiting

    if unit_id == "5" and derived.conflicts.mainline_conflict:
        return actions, waiting

    # B1: Handover (换新: 旧会话还在跑 -> 结束会话；旧会话已结束 -> 开 attempt+1)
    ho = _handover_trigger(folded, unit_id, att)
    if ho is not None:
        tkey, reason, extra_refs = ho
        if unstopped_now:
            _emit_or_wait_stop(
                folded,
                unit_id,
                att,
                reason=f"{reason}，结束旧会话",
                trigger_refs=[tkey],
                actions=actions,
                waiting=waiting,
            )
            return actions, waiting
        if paused:
            return actions, waiting
        actions.append(
            _open_unit_action(
                folded,
                config,
                unit_id,
                next_att,
                refs=extra_refs,
                derived=derived,
                note=f"{reason}，用 record 打印的简报全文开 attempt={next_att} 接手",
            )
        )
        return actions, waiting

    valid_patrols = _valid_patrols_for_attempt(unit_id, att)
    lost_patrols = [p for p in valid_patrols if p["finding"] == "失联"]
    drift_patrols = [p for p in valid_patrols if p["finding"] in {"偏离", "轮数过多"}]
    rev_exceeded = unit.review_limit_exceeded

    # Paused mode (Table A8 & R5-S2): no new sessions/asks; STILL stop lost / 2nd-drift / review-locked sessions!
    if paused:
        if unstopped_now and unit.stop_reason:
            _, reason, refs = unit.stop_reason
            _emit_or_wait_stop(folded, unit_id, att, reason=reason, trigger_refs=list(refs),
                               actions=actions, waiting=waiting)
        return actions, waiting

    # B2 (连续第 2 次起失联): 先按 I4 结束会话记 stopped，再开裁决单元（或裁决单元自身敲搭档）
    lost_streak = _consecutive_lost_streak(folded, unit_id)
    if lost_patrols and lost_streak >= 2:
        p = lost_patrols[-1]
        if unstopped_now:
            _emit_or_wait_stop(
                folded,
                unit_id,
                att,
                reason=f"连续第 {lost_streak} 次失联，先结束会话确认已退出",
                trigger_refs=[p["key"]],
                actions=actions,
                waiting=waiting,
            )
            return actions, waiting
        if unit_id.startswith("裁决:"):
            act_key = f"ruling-lost:{ref}:{p['key']}"
            if folded.has_bell_for(act_key):
                waiting.append(
                    {
                        "issue": ref,
                        "unit": unit_id,
                        "on": "搭档",
                        "ref": format_fq_key(ref, f"bell:{act_key}"),
                        "why": f"裁决单元连续第 {lost_streak} 次失联，已敲搭档",
                    }
                )
            else:
                actions.append(
                    _bell_action(
                        folded,
                        action_key=act_key,
                        to="搭档",
                        unit_id=unit_id,
                        attempt=att.attempt,
                        refs=[p["key"]],
                        message=f"裁决单元 {unit_id} 连续第 {lost_streak} 次失联，请搭档介入",
                    )
                )
            return actions, waiting
        ru_id = f"裁决:{p['key']}"
        if _pending_ruling_unit_for_parent(folded, unit_id, att.attempt) is None and _latest_ruling_for_parent(folded, unit_id, att.attempt) is None:
            spawned_ruling_units.append((ru_id, f"{unit_id} 连续失联第 {lost_streak} 次"))
            return actions, waiting

    # R5-S2 priority: Forced stop (review_limit_locked or 2nd+ drift) ALWAYS precedes 1st-drift patrol-warn bell!
    ruling_info = _latest_ruling_for_parent(folded, unit_id, att.attempt)
    if rev_exceeded and ruling_info is None and unstopped_now:
        trigger_key = att.receipt["key"] if (att.receipt is not None and not att.late_delivery) else _review_limit_trigger_key(folded.plan, att)
        _emit_or_wait_stop(
            folded,
            unit_id,
            att,
            reason=f"{unit_id}#{att.attempt} 评审已到上限仍未通过，需转裁决，先结束会话",
            trigger_refs=[trigger_key],
            actions=actions,
            waiting=waiting,
        )
        return actions, waiting

    # B4: 偏离 / 轮数过多（合在一起按同一 attempt 累计; 第 2 次先按 I4 结束会话记 stopped，再开裁决）
    if drift_patrols:
        total_drift = len(drift_patrols)
        latest_p = drift_patrols[-1]
        if total_drift == 1:
            warn_key = f"patrol-warn:{ref}:{latest_p['key']}"
            if not folded.has_bell_for(warn_key):
                target_title = (att.brief.get("title") if att.brief else None) or session_title(folded.issue.get("title", ""), unit_id, att.attempt)
                actions.append(
                    _bell_action(
                        folded,
                        action_key=warn_key,
                        to=target_title,
                        unit_id=unit_id,
                        attempt=att.attempt,
                        refs=[latest_p["key"]],
                        message=f"巡检提醒（{latest_p['finding']}）：{latest_p['evidence']}",
                    )
                )
                return actions, waiting
        else:
            if _pending_ruling_unit_for_parent(folded, unit_id, att.attempt) is None and ruling_info is None:
                if unstopped_now:
                    _emit_or_wait_stop(
                        folded,
                        unit_id,
                        att,
                        reason=f"{latest_p['finding']}第 {total_drift} 次，需转裁决，先结束会话",
                        trigger_refs=[latest_p["key"]],
                        actions=actions,
                        waiting=waiting,
                    )
                    return actions, waiting
                ru_id = f"裁决:{latest_p['key']}"
                spawned_ruling_units.append((ru_id, f"{unit_id}#{att.attempt} {latest_p['finding']}第 {total_drift} 次"))
                return actions, waiting

    # B8: Attached ruling unit delivered a ruling (改计划 / 超出授权; 返工/重开跟进 handled above, 放行 flows into B9/B10!)
    if ruling_info is not None:
        ru_id, ru_att_n, r_rec = ruling_info
        outcome = r_rec["outcome"]
        if outcome == "改计划":
            ask_key = f"ask:改计划:{ru_id}#{ru_att_n}"
            if ask_key not in derived.confirmations.ask_keys:
                actions.append(
                    _ask_action(
                        folded,
                        ask_key=ask_key,
                        unit_id=unit_id,
                        attempt=att.attempt,
                        topic="改计划",
                        options=["按裁决改计划", "按原计划返工", "收尾（暂停）", "收尾（放弃）"],
                        recommendation="按裁决改计划",
                        refs=[r_rec["key"]],
                        summary=r_rec["instructions"],
                    )
                )
                return actions, waiting
            conf = derived.confirmations.answers_by_ask.get(ask_key)
            if conf is None:
                waiting.append({"issue": ref, "unit": unit_id, "on": "用户", "ref": format_fq_key(ref, ask_key), "ask": ask_key})
                return actions, waiting
            choice = conf.get("choice")
            if choice == "按裁决改计划":
                waiting.append(
                    {
                        "issue": ref,
                        "unit": unit_id,
                        "on": "搭档",
                        "ref": format_fq_key(ref, conf["key"]),
                        "why": f"等待搭档记新路线（refs 需指向 {ask_key}）",
                    }
                )
                return actions, waiting
            if choice == "收尾（暂停）":
                if not in_retro and unit_id != "6":
                    actions.append(_close_record_action(folded, "暂停", "用户对改计划裁决选择暂停收尾", refs=[conf["key"]]))
                return actions, waiting
            if choice == "收尾（放弃）":
                if not in_retro and unit_id != "6":
                    actions.append(_close_record_action(folded, "放弃", "用户对改计划裁决选择放弃收尾", refs=[conf["key"]]))
                return actions, waiting

        if outcome == "超出授权":
            ask_key = f"ask:待您裁决:{ru_id}#{ru_att_n}"
            policy = ruling_policy_for_unit(folded, ru_id)
            if ask_key not in derived.confirmations.ask_keys:
                rec_choice = r_rec.get("recommendation") if r_rec.get("recommendation") in policy["ask_options"] else policy["ask_options"][0]
                summary = r_rec["instructions"]
                if is_merge_unit(unit_id) and "放行" in policy["ask_options"]:
                    summary = f"{summary}\n\n{MERGE_RELEASE_NOTICE}"
                actions.append(
                    _ask_action(
                        folded,
                        ask_key=ask_key,
                        unit_id=ru_id,
                        attempt=ru_att_n,
                        topic="待您裁决",
                        options=policy["ask_options"],
                        recommendation=rec_choice,
                        refs=[r_rec["key"]],
                        summary=summary,
                    )
                )
                return actions, waiting
            conf = derived.confirmations.answers_by_ask.get(ask_key)
            if conf is None:
                waiting.append({"issue": ref, "unit": unit_id, "on": "用户", "ref": format_fq_key(ref, ask_key), "ask": ask_key})
                return actions, waiting
            choice = conf.get("choice")
            if unit_id == "跟进" and choice == "停跟":
                # R5-S2 (exhaustive livelock fix): If latest_follow_toggle() is ALREADY "停", do NOT re-emit follow-stop-rec!
                toggle = folded.latest_follow_toggle()
                if not (toggle and toggle["action"] == "停"):
                    grp = toggle.get("group", "") if toggle else ""
                    bkey = att.brief["key"] if att.brief else f"brief:跟进#{att.attempt}"
                    act = _follow_stop_record_action(folded, grp, bkey)
                    act["refs"] = [conf["key"], bkey]
                    actions.append(act)
                return actions, waiting
            if choice == "改计划":
                waiting.append(
                    {
                        "issue": ref,
                        "unit": unit_id,
                        "on": "搭档",
                        "ref": format_fq_key(ref, conf["key"]),
                        "why": f"等待搭档记新路线（refs 需指向 {ask_key}）",
                    }
                )
                return actions, waiting
            if choice == "收尾（暂停）":
                if not in_retro and unit_id != "6":
                    actions.append(_close_record_action(folded, "暂停", "用户对超出授权裁决选择暂停收尾", refs=[conf["key"]]))
                return actions, waiting
            if choice == "收尾（放弃）":
                if not in_retro and unit_id != "6":
                    actions.append(_close_record_action(folded, "放弃", "用户对超出授权裁决选择放弃收尾", refs=[conf["key"]]))
                return actions, waiting
            # Note: choice == "放行" falls through into B9/B10 below (I2)!

    # If a ruling unit for this (unit_id, att.attempt) is already open/running, wait for it
    if _pending_ruling_unit_for_parent(folded, unit_id, att.attempt) is not None:
        return actions, waiting

    # B10 (2nd+ merge failure since last ruling -> open ruling unit 裁决:<merge_fail_key>)
    if att.merge_failure is not None:
        failures = _merge_failures_since_last_ruling(folded, unit_id)
        if len(failures) >= 2 and ruling_info is None:
            mf = att.merge_failure
            ru_id = f"裁决:{mf['key']}"
            spawned_ruling_units.append((ru_id, f"{unit_id} 合并失败第 {len(failures)} 次（{mf['reason']}）"))
            return actions, waiting

    # B5: 交回·卡住；或评审记录已到上限仍未通过（不论回执怎么写）；且还没有它的裁决单元
    # 会话还在跑（跑中到评审上限）-> 先按 I4 结束会话记 stopped，再开裁决单元
    is_stuck = att.receipt is not None and not att.late_delivery and att.receipt["status"] == "卡住"
    if (is_stuck or rev_exceeded) and ruling_info is None:
        trigger_key = att.receipt["key"] if (att.receipt is not None and not att.late_delivery) else _review_limit_trigger_key(folded.plan, att)
        if unstopped_now:
            _emit_or_wait_stop(
                folded,
                unit_id,
                att,
                reason=f"{unit_id}#{att.attempt} 评审已到上限仍未通过，需转裁决，先结束会话",
                trigger_refs=[trigger_key],
                actions=actions,
                waiting=waiting,
            )
            return actions, waiting
        ru_id = f"裁决:{trigger_key}"
        reason_lbl = (
            f"{unit_id}#{att.attempt} 卡住（{att.receipt.get('reason', '')}）"
            if is_stuck
            else f"{unit_id}#{att.attempt} 评审超上限"
        )
        spawned_ruling_units.append((ru_id, reason_lbl))
        return actions, waiting

    if unit.needs_new_brief:
        return actions, waiting

    # B13: Stage 4 需要修复或复测（result=有问题，或用户验收新增问题 / 修复批次待复测）-> 交给主线 D6/D7
    if unit_id == "4" and unit.stage4_needs_fix_or_retest and unit.completion_basis is None:
        return actions, waiting

    # B9: 有完成依据但确认节点还有没过的；或交回·待确认且带提问
    basis = unit.completion_basis
    basis_idx = folded.record_index.get(basis[1], -1) if basis is not None else -1
    eff_plan = folded.plan_effective_at(basis_idx) if basis_idx >= 0 else folded.plan
    has_pending_receipt_q = (
        att.receipt is not None
        and not att.late_delivery
        and att.receipt["status"] == "待确认"
        and f"ask:回执提问:{unit_id}#{att.attempt}" not in derived.confirmations.ask_keys
    )
    need_unit_nodes = basis is not None
    active_plan = folded.plan or eff_plan

    ua_key = f"{unit_id}#{att.attempt}"
    pr_info = (folded.issue.get("prs") or {}).get(ua_key)
    pr_problem = delivery_pr_problem(att, pr_info) if is_merge_unit(unit_id) else None

    if need_unit_nodes or (att.receipt is not None and not att.late_delivery and att.receipt["status"] == "待确认"):
        b9_actions: list[dict[str, Any]] = []
        basis_ref = basis[1] if basis is not None else (att.receipt["key"] if att.receipt else (att.brief["key"] if att.brief else ""))
        if need_unit_nodes:
            for node in unit.effective_confirm_nodes:
                if node == "合并进基线":
                    if unit.basis_merge_confirm is not None:
                        continue
                    if _formal_node_rejection(folded, "合并进基线", unit_id, att.attempt, basis_idx=basis_idx) is not None:
                        continue
                    if unit.merged_pr_order is not None:
                        continue
                    if pr_problem or not (isinstance(pr_info, dict) and pr_info.get("pr") and pr_info.get("head")):
                        continue
                    pr_id = str(pr_info["pr"])
                    head_full = str(pr_info["head"])
                    ptok = pr_token(pr_id)
                    h8 = head_full[:8]
                    if is_confirm_node_off(active_plan, "合并进基线"):
                        auto_merge_key = f"confirm:自动:合并进基线:{ua_key}:{ptok}:{h8}"
                        if folded.record(auto_merge_key) is not None:
                            ev_cid = folded.comment_id_by_key.get(basis_ref, -1)
                            ev_tag = ev_cid if ev_cid > 0 else max(basis_idx, 0)
                            auto_merge_key = f"confirm:自动:合并进基线:b{ev_tag}:{ua_key}:{ptok}:{h8}"
                        if folded.record(auto_merge_key) is None:
                            b9_actions.append(
                                _auto_confirm_action(
                                    folded,
                                    confirm_key=auto_merge_key,
                                    unit_id=unit_id,
                                    attempt=att.attempt,
                                    refs=[basis_ref] if basis_ref else [],
                                    topic="合并进基线",
                                    pr=pr_id,
                                    head=head_full,
                                )
                            )
                    else:
                        if _has_unanswered_node_ask(folded, unit_id, att, "合并进基线"):
                            continue
                        ask_key = f"ask:合并进基线:{ua_key}:{ptok}:{h8}"
                        if ask_key in derived.confirmations.ask_keys:
                            plan_ver = int((active_plan or {}).get("version") or 1)
                            ev_cid = folded.comment_id_by_key.get(basis_ref, -1)
                            ev_tag = ev_cid if ev_cid > 0 else max(basis_idx, 0)
                            ask_key = f"ask:合并进基线:p{plan_ver}:b{ev_tag}:{ua_key}:{ptok}:{h8}"
                        if ask_key not in derived.confirmations.ask_keys:
                            b9_actions.append(
                                _ask_action(
                                    folded,
                                    ask_key=ask_key,
                                    unit_id=unit_id,
                                    attempt=att.attempt,
                                    topic="合并进基线",
                                    options=[],
                                    recommendation="同意",
                                    refs=[basis_ref] if basis_ref else [],
                                    summary=f"请确认单元 {unit_id} 的「合并进基线」节点（{pr_id} @ {h8}）",
                                    pr=pr_id,
                                    head=head_full,
                                )
                            )
                    continue
                if node == "合并主分支" and unit_id == "5":
                    latest_ml_ask = derived.confirmations.latest_mainline_ask
                    if latest_ml_ask is not None:
                        m_ml = MAINLINE_ASK_KEY_RE.fullmatch(str(latest_ml_ask.get("key") or ""))
                        if m_ml and m_ml.group(1) == f"5#{att.attempt}" and not mainline_targets_drifted(folded, latest_ml_ask):
                            continue
                    live_targets_raw = folded.issue.get("mainline_targets")
                    live_targets = live_targets_raw if is_valid_mainline_targets(live_targets_raw) else None
                    active_plan = folded.plan or eff_plan
                    plan_ver = int((active_plan or {}).get("version") or 1)
                    ml_ask_key = next_mainline_ask_key(folded, route=f"5#{att.attempt}", plan_version=plan_ver)
                    ml_summary = (
                        f"请确认单元 5 的「合并主分支」节点：可选 ① 同意（默认人工合入主分支）或 ② 同意并授权 Loop 按当前快照受控代合"
                        f"（确认需 delegate_merge: true，目标仓需 allow_mainline_merge: true）。{CONFIG_LOCATION_HINT}"
                        if live_targets is not None
                        else f"请确认单元 {unit_id} 的「{node}」节点"
                    )
                    b9_actions.append(
                        _ask_action(
                            folded,
                            ask_key=ml_ask_key,
                            unit_id=unit_id,
                            attempt=att.attempt,
                            topic="合并主分支",
                            options=[],
                            recommendation="同意",
                            refs=[basis_ref] if basis_ref else [],
                            summary=ml_summary,
                            targets=live_targets,
                        )
                    )
                    continue
                ask_key = f"ask:{node}:{ua_key}"
                if _formal_node_rejection(folded, node, unit_id, att.attempt, basis_idx=basis_idx) is not None:
                    continue
                if _unit_node_confirmed_record(
                    folded, unit_id, att, node, eff_plan, basis_idx=basis_idx
                ) is not None:
                    continue
                can_auto_confirm = node != "合并主分支" and is_confirm_node_off(active_plan, node)
                if can_auto_confirm:
                    auto_key = f"confirm:自动:{node}:{ua_key}"
                    if folded.record(auto_key) is not None:
                        ev_cid = folded.comment_id_by_key.get(basis_ref, -1)
                        ev_tag = ev_cid if ev_cid > 0 else max(basis_idx, 0)
                        auto_key = f"confirm:自动:{node}:{ua_key}:b{ev_tag}"
                    if folded.record(auto_key) is None:
                        b9_actions.append(
                            _auto_confirm_action(
                                folded,
                                confirm_key=auto_key,
                                unit_id=unit_id,
                                attempt=att.attempt,
                                refs=[basis_ref] if basis_ref else [],
                                topic=node,
                            )
                        )
                else:
                    if _has_unanswered_node_ask(folded, unit_id, att, node):
                        continue
                    if ask_key in derived.confirmations.ask_keys:
                        plan_ver = int((active_plan or {}).get("version") or 1)
                        ev_cid = folded.comment_id_by_key.get(basis_ref, -1)
                        ev_tag = ev_cid if ev_cid > 0 else max(basis_idx, 0)
                        ask_key = f"ask:{node}:{ua_key}:p{plan_ver}:b{ev_tag}"
                    if ask_key in derived.confirmations.ask_keys:
                        continue
                    b9_actions.append(
                        _ask_action(
                            folded,
                            ask_key=ask_key,
                            unit_id=unit_id,
                            attempt=att.attempt,
                            topic=node,
                            options=[],
                            recommendation="同意",
                            refs=[basis_ref] if basis_ref else [],
                            summary=f"请确认单元 {unit_id} 的「{node}」节点",
                        )
                    )
        if has_pending_receipt_q and att.receipt is not None:
            q_ask_key = f"ask:回执提问:{ua_key}"
            opts = list(att.receipt.get("options") or [])
            b9_actions.append(
                _ask_action(
                    folded,
                    ask_key=q_ask_key,
                    unit_id=unit_id,
                    attempt=att.attempt,
                    topic="回执提问",
                    options=opts,
                    recommendation=opts[0] if opts else "",
                    refs=[att.receipt["key"]],
                    summary=att.receipt.get("question") or "请确认回执提问",
                )
            )
        if b9_actions:
            actions.extend(b9_actions)
            return actions, waiting

        # B11: 有未答的待您确认（排除已被新 head 取代的旧合并确认 ask 与旧轮主干确认 ask）
        _latest_ml_ask_obj = derived.confirmations.latest_mainline_ask if unit_id == "5" else None
        latest_ml_ask_key = str(_latest_ml_ask_obj.get("key") or "") if isinstance(_latest_ml_ask_obj, dict) else None
        unanswered_unit_asks = [
            a
            for a in att.asks.values()
            if not _ask_has_any_confirm(folded, a)
            and not folded.is_ask_voided_by_redo(a)
            and not is_merge_ask_superseded(folded, a["key"])
            and not (pr_problem and a.get("topic") == "合并进基线")
            and not (
                unit_id == "5"
                and MAINLINE_ASK_KEY_RE.fullmatch(str(a.get("key") or ""))
                and a["key"] != latest_ml_ask_key
            )
        ]
        if unanswered_unit_asks:
            for a in unanswered_unit_asks:
                waiting.append(
                    {
                        "issue": ref,
                        "unit": unit_id,
                        "on": "用户",
                        "ref": format_fq_key(ref, a["key"]),
                        "ask": a["key"],
                    }
                )
            return actions, waiting

        # B12: 待您确认都答了 -> Table C 出口（承接拒绝 -> 记收尾 放弃/不承接）
        if unit_id == "1":
            intake_ask_key = f"ask:承接:1#{att.attempt}"
            intake_conf = _latest_unit_ask_answer(folded, folded.record(intake_ask_key), "1", att.attempt)
            if not _is_formal_rejection(intake_conf):
                intake_conf = _formal_node_rejection(folded, "承接", "1", att.attempt, basis_idx=basis_idx)
            if intake_conf is not None:
                actions.append(_close_record_action(folded, "放弃", "不承接", refs=[intake_conf["key"]]))
                return actions, waiting

    # B10: 交付小阶段或修复单元：有完成依据，确认节点都过了，PR 还没合进基线；
    # 或平台上查不到这次 attempt 的 PR（rev 1134 B9：跳过合并确认直接按 B10 记“找不到 PR”失败）；
    # 或确认后新增阻塞评审（R4-N5 / 5.10 ④：由 loop merge 记“评审仍有阻塞”）。
    pr_missing = not (isinstance(pr_info, dict) and pr_info.get("pr") and pr_info.get("head"))
    post_confirm_blocking_merge = (
        is_merge_unit(unit_id)
        and basis is None
        and att.receipt is not None
        and not att.late_delivery
        and att.receipt["status"] == "完成"
        and _latest_review_has_blocking(att)
        and not rev_exceeded
        and unit.merge_confirm is not None
    )
    if (
        is_merge_unit(unit_id)
        and (
            (basis is not None and (pr_problem or pr_missing or unit.confirm_nodes_approved))
            or post_confirm_blocking_merge
        )
        and unit.merged_pr_order is None
        and att.merge_failure is None
    ):
        rec_bell = _unresolved_reconcile_bell(folded)
        if rec_bell is not None:
            waiting.append(
                {
                    "issue": ref,
                    "unit": unit_id,
                    "on": "搭档",
                    "ref": format_fq_key(ref, rec_bell["key"]),
                    "why": "本机写入日志对账不符，已敲搭档",
                }
            )
            return actions, waiting
        b_ref = basis[1] if basis is not None else (att.receipt["key"] if att.receipt else f"brief:{unit_id}#{att.attempt}")
        action = _merge_action(folded, unit_id, att.attempt, refs=[b_ref])
        if pr_problem:
            action["then"] = f"记合并失败并安排新一轮交回：{pr_problem}"
        actions.append(action)
        return actions, waiting

    # B15: 在跑 -> 等会话（或 R5-H3 宿主缺失/退出 -> 等巡检）
    if running_now:
        waiting.append(_session_waiting_item(folded, unit_id, att, host_sessions=host_sessions))
        return actions, waiting

    # Fallback: valid records but unrecognized unit state -> 裁决:认不出:<8-char-hash> (5.2, no '/')
    digest = hashlib.sha256(f"{unit_id}#{att.attempt}:{att.receipt}:{att.ruling}:{att.merge_failure}".encode("utf-8")).hexdigest()[:8]
    ru_id = f"裁决:认不出:{digest}"
    existing_ru = derived.unit(ru_id).latest_attempt
    if existing_ru is None:
        spawned_ruling_units.append((ru_id, f"认不出 {unit_id}#{att.attempt}"))
    return actions, waiting


def _collect_ruling_units_for_stage(
    folded: FoldedIssue,
    derived: DerivedIssueState,
    stage_id: str,
    spawned_ru: list[tuple[str, str]],
) -> list[str]:
    out: list[str] = []
    for (p_unit, _), ru_ids in folded.ruling_units_by_parent.items():
        if p_unit == stage_id:
            for ru_id in ru_ids:
                if not derived.unit(ru_id).done:
                    out.append(ru_id)
    for ru_id in folded.unrecognized_ruling_units:
        ru_att = derived.unit(ru_id).latest_attempt
        if ru_att is not None and (not derived.unit(ru_id).done or (ru_att.ruling and not ru_att.late_delivery and ru_att.ruling.get("outcome") == "超出授权")):
            if ru_id not in out:
                out.append(ru_id)
    for ru_id, _ in spawned_ru:
        if ru_id not in out:
            out.append(ru_id)
    return out
