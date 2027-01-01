"""Lifecycle classification, D1 completion checks, current-stage selection, and non-current session stop rules."""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any, NamedTuple

from ..follow_session import obsolete_follows, open_follows
from ..forge import HostSessionSnapshot
from ..paths import encode_repo_path
from ..schema import MAINLINE_ASK_KEY_RE, is_fix_batch_unit
from .policies import (
    outdated_verification, verification_route_gap,
    _handover_trigger,
    _review_limit_trigger_key,
    _attempt_done_order,
    _completion_basis_info,
    _conflict_repair_confirm,
    _conflict_replans,
    _consecutive_lost_streak,
    review_limit_exceeded,
    ruling_policy_for_unit,
    _has_fix_batch_done_after,
    _host_running_briefs_for_issue,
    _prefix_cutoff,
    _stage4_has_problems_ready,
    design_reconfirm_needed,
    is_attempt_invalidated_by_design,
    is_mainline_confirm_valid,
    is_unit_done,
    latest_valid_mainline_ask,
    latest_valid_mainline_confirm,
    mainline_confirm_context,
    mainline_targets_drifted,
    next_mainline_ask_key,
)
from .state import (
    _unit_has_delivery,
    CLOSE_CHOICES,
    FoldedIssue,
    UnitAttempt,
    _ruling_unit_parent,
    _valid_patrols_for_attempt,
    _pending_ruling_unit_for_parent,
    _latest_ruling_for_parent,
    all_unstopped_briefs,
    collect_merge_evidence_errors,
    is_mainline_unit,
    is_merge_unit,
    is_retro_on,
    is_session_running,
    is_stage_unit,
    plan_has_stage3_or_later,
)

def requires_mainline_landing(folded: FoldedIssue) -> bool:
    """Return True iff the effective plan includes stage 5 or `mainline_merge: True`."""
    plan = folded.plan
    if not isinstance(plan, dict):
        return False
    if plan.get("mainline_merge") is True:
        return True
    return any(str(st.get("id")) == "5" for st in (plan.get("stages") or []) if isinstance(st, dict))


def check_mainline_landing_status(folded: FoldedIssue) -> tuple[bool, str]:
    """Return `(landed_verified, reason)` for D1-A completion gate."""
    if not requires_mainline_landing(folded):
        return True, ""
    status = folded.issue.get("mainline_status")
    if isinstance(status, dict):
        if status.get("verified") is True:
            return True, ""
        errs = status.get("errors")
        if isinstance(errs, list) and errs:
            return False, "；".join(str(e) for e in errs if e)
        reason = str(status.get("reason") or status.get("error") or "").strip()
        return False, reason or "远端默认分支尚未核实已真实合入落盘"
    return False, "缺少主干合入落盘核验状态（未核实远端默认分支已真实落盘）"


def _resolve_host_snapshot(host_snapshot: HostSessionSnapshot | dict[str, Any] | None) -> tuple[bool, dict[str, Any]]:
    if isinstance(host_snapshot, HostSessionSnapshot):
        if bool(host_snapshot.trusted) and isinstance(host_snapshot.sessions, dict):
            return True, host_snapshot.sessions
        return False, {}
    if isinstance(host_snapshot, dict):
        return True, host_snapshot
    return False, {}


def _unresolved_reconcile_bell(folded: FoldedIssue) -> dict[str, Any] | None:
    """R4-I3 / R5-R7: Any unvoided bell:reconcile-mismatch:... halts progression until voided."""
    return folded.reconcile_bells[-1] if folded.reconcile_bells else None


def check_d1_completion_conditions(
    folded: FoldedIssue,
    host_snapshot: HostSessionSnapshot | dict[str, Any] | None = None,
) -> list[str]:
    """R5-R1 / Astra B2: Unified D1 completion check shared by `cmd_close(result='完成')` and `_evaluate_mainline`."""
    errors: list[str] = []
    if folded.corrupted:
        errors.append(f"存在 {len(folded.corrupted)} 条未作废坏记录")
    if folded.reconcile_patrols or _unresolved_reconcile_bell(folded) is not None:
        errors.append("存在未解决的对账不符异常")
    merge_errs = folded.merge_evidence_errors or collect_merge_evidence_errors(folded)
    if merge_errs:
        errors.append("存在未解决的合并证据异常：" + "；".join(f"{e['ua_key']}（{e['reason']}）" for e in merge_errs))
    if gap := verification_route_gap(folded, folded.plan):
        errors.append(gap)
    if folded.plan is None:
        errors.append("缺少有效路线 plan")
    else:
        if not plan_has_stage3_or_later(folded.plan):
            errors.append("有效路线缺少阶段 3 及之后内容")
        for st in folded.plan.get("stages") or []:
            if not is_unit_done(folded, st["id"]):
                errors.append(f"阶段 {st['id']}（{st.get('name', '')}）尚未做完或确认节点未全通过")
    reconf = design_reconfirm_needed(folded)
    if reconf:
        errors.append(f"新版设计变更尚未重新确认：{reconf}")
    pending = folded.pending_problems()
    if pending:
        errors.append(f"有效问题台账仍有未结待处理问题：{[p.pid for p in pending]}")
    for uid in sorted(folded.unit_attempts.keys()):
        if is_fix_batch_unit(uid) and folded.effective_latest_attempt(uid) is not None and not is_unit_done(folded, uid):
            errors.append(f"修复批次 {uid} 尚未完成并合进基线")
    unstopped_mainline = [f"{u}#{a.attempt}" for u, a in all_unstopped_briefs(folded) if is_mainline_unit(u)]
    if unstopped_mainline:
        errors.append(f"存在尚未停妥（未记 stopped）的主线会话：{unstopped_mainline}")
    trusted, sessions = _resolve_host_snapshot(host_snapshot)
    if trusted:
        host_mainline = [fq for fq, h_u, _ in _host_running_briefs_for_issue(folded, sessions) if is_mainline_unit(h_u)]
        if host_mainline:
            errors.append(f"宿主上仍有运行中的主线会话：{host_mainline}")
    if requires_mainline_landing(folded):
        plan_stage_ids = {str(st.get("id")) for st in ((folded.plan or {}).get("stages") or []) if isinstance(st, dict)}
        if "5" not in plan_stage_ids:
            accepted_ml = latest_valid_mainline_confirm(folded)
            if accepted_ml is None or not is_mainline_confirm_valid(folded, accepted_ml[1]):
                errors.append("缺少最新一轮有效合并主分支确认")
        landed, landed_why = check_mainline_landing_status(folded)
        if not landed:
            errors.append(f"主干分支尚未核实真实落盘：{landed_why}")
    return errors


def is_unit_pending_open(folded: FoldedIssue, unit_id: str) -> bool:
    if unit_id == "跟进":
        latest_toggle = folded.latest_follow_toggle()
        if not latest_toggle or latest_toggle["action"] != "开始":
            return False
        start_idx = folded.record_index.get(latest_toggle["key"], -1)
        att = folded.effective_latest_attempt("跟进")
        return att is None or att.first_idx < start_idx

    att = folded.effective_latest_attempt(unit_id)
    return att is None


def current_stage_obj(folded: FoldedIssue) -> dict[str, Any] | None:
    if not folded.plan:
        return None
    for st in folded.plan["stages"]:
        if not is_unit_done(folded, st["id"]):
            return st
    return None


def _running_follow_attempt(folded: FoldedIssue) -> UnitAttempt | None:
    """Return latest follow attempt if its session is still running (has brief, no stopped)."""
    att = folded.effective_latest_attempt("跟进")
    if att is None or att.brief is None:
        return None
    if not is_session_running("跟进", att):
        return None
    return att


def _follow_needs_stop_record(folded: FoldedIssue) -> bool:
    if not open_follows(folded):
        return False
    toggle = folded.latest_follow_toggle()
    return bool(toggle and toggle["action"] == "开始")


def _follow_needs_stop_session(folded: FoldedIssue) -> bool:
    return bool(obsolete_follows(folded))


def _is_retro_ended(folded: FoldedIssue) -> bool:
    """5.2 生命周期 & A5 & I7: 复盘单元做完，或在复盘的待您裁决/改计划里选了收尾，即算结束。"""
    if is_unit_done(folded, "6"):
        return True
    for (p_unit, _), ru_ids in folded.ruling_units_by_parent.items():
        if p_unit != "6":
            continue
        for ru_id in ru_ids:
            ru_att = folded.effective_latest_attempt(ru_id)
            if ru_att is None or ru_att.ruling is None or ru_att.late_delivery:
                continue
            for topic in ("待您裁决", "改计划"):
                ak = f"ask:{topic}:{ru_id}#{ru_att.attempt}"
                conf = folded.confirms_by_ask.get(ak)
                if conf and conf.get("choice") in CLOSE_CHOICES:
                    return True
    if folded.close is not None:
        for ru_id in folded.unrecognized_ruling_units:
            ru_att = folded.effective_latest_attempt(ru_id)
            if ru_att is None or ru_att.ruling is None or ru_att.late_delivery or ru_att.first_idx <= folded.close_index:
                continue
            ak = f"ask:待您裁决:{ru_id}#{ru_att.attempt}"
            conf = folded.confirms_by_ask.get(ak)
            if conf and conf.get("choice") in CLOSE_CHOICES:
                return True
    return False


def _a4_step12_done(folded: FoldedIssue) -> bool:
    """A4 ①② done: all pre-close sessions have been stopped (R5-H2) & issue closed."""
    for unit_id, att in all_unstopped_briefs(folded):
        assert att.brief is not None
        b_idx = folded.record_index.get(att.brief["key"], att.first_idx)
        if b_idx < folded.close_index:
            return False
    if folded.issue.get("state") != "closed":
        return False
    return True


def issue_lifecycle(folded: FoldedIssue) -> str:
    """5.2 需求的生命周期（自上而下，第一条成立的就是当前状态）."""
    labels = set(folded.issue.get("labels", []))
    # 1. 已结束: 只认 loop:已结束 标签
    if "loop:已结束" in labels:
        return "已结束"

    # 2. 复盘中 / 3. 收尾中
    if folded.close is not None:
        if (
            _a4_step12_done(folded)
            and is_retro_on(folded.plan)
            and "loop:待复盘" in labels
            and not _is_retro_ended(folded)
        ):
            return "复盘中"
        return "收尾中"

    # 4. 被外部关闭
    if folded.issue.get("state") == "closed":
        return "被外部关闭"

    # 5. 未开工 / 已停
    if folded.run is None or folded.run.get("state") == "off":
        return "未开工/已停"

    # 6. 在跑
    return "在跑"


class MainlineConflict(NamedTuple):
    stage: str
    source: UnitAttempt
    repo: str
    ask_key: str


def pending_conflict_choice(folded: FoldedIssue) -> dict[str, Any] | None:
    for key, ask in reversed(folded.asks.items()):
        if ask.get("stage") not in ("4", "5") or ask.get("topic") != "主干合并冲突" or not ask.get("repo"):
            continue
        answer = folded.confirms_by_ask.get(key)
        if not answer:
            continue
        choice = answer.get("choice")
        if choice in CLOSE_CHOICES or (choice == "改计划" and not folded.plan_referencing_ask(key)):
            return ask
    return None


def pending_conflict_repair(folded: FoldedIssue) -> bool:
    pending = {p.pid for p in folded.pending_problems()}
    if not pending:
        return False
    conflicts: dict[str, tuple[int, int]] = {}
    for rec in folded.records[folded.cutoff_for("4") + 1:]:
        if rec["kind"] != "problem" or rec["pid"] not in pending:
            continue
        pid = rec["pid"]
        if rec["by"] == "阶段":
            conflicts.pop(pid, None)
        elif any(
            folded.asks.get(key, {}).get("topic") == "主干合并冲突"
            and folded.confirms_by_ask.get(key, {}).get("choice") == "转入3.修解冲突"
            for key in rec.get("refs") or []
        ):
            conflicts[pid] = folded.record_order(rec["key"])

    for uid in folded.unit_attempts:
        if not conflicts:
            break
        if not is_fix_batch_unit(uid):
            continue
        fix = folded.effective_latest_attempt(uid)
        if not fix or not fix.receipt:
            continue
        done = _attempt_done_order(folded, uid, fix)
        if done is None:
            continue
        for pid, result in (fix.receipt.get("fixes") or {}).items():
            if result == "修好" and pid in conflicts and done > conflicts[pid]:
                del conflicts[pid]
    return bool(conflicts)


def _conflict_needs_ruling(folded: FoldedIssue, stage: str, att: UnitAttempt) -> bool:
    assert att.receipt is not None
    return (att.receipt.get("reason") in {"争议", "失败"} or review_limit_exceeded(folded.plan, att)
            or _pending_ruling_unit_for_parent(folded, stage, att.attempt) is not None
            or _latest_ruling_for_parent(folded, stage, att.attempt) is not None
            or _consecutive_lost_streak(folded, stage) >= 2
            or sum(p["finding"] in {"偏离", "轮数过多"} for p in _valid_patrols_for_attempt(stage, att)) >= 2)


def unit_stuck(folded: FoldedIssue, uid: str, att: UnitAttempt | None,
               conflict: MainlineConflict | None, pending_choice: dict[str, Any] | None) -> bool:
    if not att or att.late_delivery or not att.receipt or att.receipt["status"] != "卡住":
        return False
    if _latest_ruling_for_parent(folded, uid, att.attempt) is not None:
        return False
    if conflict and conflict.stage == uid and conflict.source is att:
        return False
    if uid != "5" or _conflict_needs_ruling(folded, uid, att):
        return True
    # Dispatch asks only after stop and until disposition. The receipt outlives that window.
    if not att.stopped and att.receipt.get("mainline_conflict") is True:
        return False
    if pending_choice and pending_choice["key"] in att.asks:
        return False
    return not (_conflict_repair_confirm(folded, att) or _conflict_replans(folded, att))


def mainline_conflict(folded: FoldedIssue) -> MainlineConflict | None:
    if not requires_mainline_landing(folded) or folded.pending_problems():
        return None
    stages = {s["id"] for s in folded.plan["stages"]}
    if "4" in stages and not is_unit_done(folded, "4"):
        return None
    att4 = folded.effective_latest_attempt("4") if "4" in stages else None
    att5 = folded.effective_latest_attempt("5") if "5" in stages else None
    stage, att = ("5", att5) if att5 and (not att4 or att5.first_idx > att4.first_idx) else ("4", att4)
    if not att or not att.receipt or att.late_delivery or not att.stopped:
        return None
    rec = att.receipt
    if (_conflict_needs_ruling(folded, stage, att)
            or _has_fix_batch_done_after(folded, folded.record_order(rec["key"]))):
        return None
    if stage == "5" and rec.get("status") != "卡住" and not _completion_basis_info(folded, stage, att):
        return None
    replans = _conflict_replans(folded, att)
    targets = folded.issue.get("mainline_targets") or {}
    probes = folded.issue.get("mainline_merge_probe") or {}
    conflicts = {repo for repo, probe in probes.items()
                 if probe.get("merge_state") == "conflict" and repo in targets}
    if rec.get("mainline_conflict") is True:
        repo = rec.get("conflict_repo")
        if not repo and not conflicts and not replans:
            repo = next(iter(targets)) if len(targets) == 1 else folded.issue["repo"]
        if repo in targets and not any(att.asks[key]["repo"] == repo for key in replans):
            conflicts.add(repo)
    if not conflicts:
        return None
    repo = min(conflicts)
    tip = targets[repo]["head"]
    route = f"{stage}#{att.attempt}"
    target = f"{encode_repo_path(repo)}:{tip[:8]}"
    key = f"ask:主干合并冲突:{route}:{target}"
    for previous, plan in replans.items():
        if previous == key:
            key = f"ask:主干合并冲突:{route}:p{plan['version']}:{target}"
    return MainlineConflict(stage, att, repo, key)


def _stage4_needs_fix_or_retest(folded: FoldedIssue, att: UnitAttempt | None) -> bool:
    """R5-R4 & R5-R9: Return True if stage 4 needs fix-batch dispatch or retest (either 4 reported 有问题
    and any 待确认 ask is answered, or user acceptance added pending problems / a fix batch completed
    after 4's last answered pass receipt)."""
    if _stage4_has_problems_ready(folded, att):
        return True
    if att is None or att.receipt is None or att.late_delivery:
        return False
    rec = att.receipt
    if rec.get("result") != "通过":
        return False
    st = rec.get("status")
    if st == "待确认":
        if rec.get("after_confirm") != "完成":
            return False
        ask_key = f"ask:回执提问:4#{att.attempt}"
        if ask_key not in folded.confirms_by_ask:
            return False
    elif st != "完成":
        return False
    r4_order = folded.record_order(rec["key"])
    return bool(folded.pending_problems()) or _has_fix_batch_done_after(folded, r4_order)


def _is_obsolete_ruling_unit(folded: FoldedIssue, ru_id: str) -> bool:
    """Return True if a ruling unit's parent stage/unit was dropped, completed, or superseded."""
    plan_stage_ids = {st["id"] for st in (folded.plan.get("stages") or [])} if folded.plan else set()
    cur_st = current_stage_obj(folded)
    cur_st_id = cur_st["id"] if cur_st is not None else None
    parent = _ruling_unit_parent(folded, ru_id)
    if parent is not None:
        p_unit, p_att_n = parent
        if is_stage_unit(p_unit) and p_unit not in plan_stage_ids:
            return True
        if is_unit_done(folded, p_unit):
            return True
        latest_p = folded.effective_latest_attempt(p_unit)
        if latest_p is not None and latest_p.attempt > p_att_n:
            return True
        p_att = (folded.unit_attempts.get(p_unit) or {}).get(p_att_n)
        if is_attempt_invalidated_by_design(folded, p_unit, p_att):
            return True
        return False
    trigger = ru_id.split("裁决:", 1)[1] if ru_id.startswith("裁决:") else ""
    if trigger and not trigger.startswith("认不出:"):
        if "4" in plan_stage_ids and cur_st_id != "4":
            return True
        if "4" not in plan_stage_ids and not folded.pending_problems():
            return True
    return False


def pending_ruling_replans(folded: FoldedIssue) -> list[str]:
    """Only check decisions here. Whether the ruling is current requires PR state."""
    return [
        key for key, answer in folded.confirms_by_ask.items()
        if key.startswith("ask:待您裁决:") and answer.get("choice") in {"改计划", "回需求规划"}
        and folded.plan_referencing_ask(key) is None
    ]


def active_pending_ruling_replan_asks(folded: FoldedIssue) -> list[str]:
    """Pauses and session stop actions hide scheduler waits but do not cancel decisions."""
    if not folded.plan or issue_lifecycle(folded) not in {"在跑", "未开工/已停"}:
        return []
    required = []
    for key in pending_ruling_replans(folded):
        ru_id, _, attempt = key.removeprefix("ask:待您裁决:").rpartition("#")
        att = folded.effective_latest_attempt(ru_id)
        if not att or str(att.attempt) != attempt or att.late_delivery or not att.ruling:
            continue
        if att.ruling["outcome"] != "超出授权" or _is_obsolete_ruling_unit(folded, ru_id):
            continue
        answer = folded.confirms_by_ask[key]
        policy = ruling_policy_for_unit(folded, ru_id)
        if answer["choice"] not in policy["ask_options"]:
            continue
        parent = policy["parent"]
        if parent:
            latest = _latest_ruling_for_parent(folded, *parent)
            if not latest or latest[0] != ru_id:
                continue
        required.append(key)
    return required


def _fix_prerequisites_changed(folded: FoldedIssue, brief_idx: int) -> bool:
    stages = [st["id"] for st in (folded.plan or {}).get("stages", [])]
    for anchor in ("4", "5"):
        if anchor in stages:
            stages = stages[:stages.index(anchor)]
            break
    pending = {uid for uid in stages if not is_unit_done(folded, uid)}
    if not pending:
        return False

    plan = folded.plan_effective_up_to(brief_idx)
    if not plan or pending.difference(st["id"] for st in plan["stages"]):
        return True

    opening = replace(
        folded, plan=plan, records=folded.records[:brief_idx + 1],
        redo_cutoff={uid: _prefix_cutoff(folded, uid, brief_idx) for uid in folded.redo_cutoff},
    )
    brief_order = folded.record_order(folded.records[brief_idx]["key"])
    for uid in pending:
        previous = next((a for a in reversed(opening.effective_attempts(uid)) if a.first_idx <= brief_idx), None)
        if previous is not None:
            done = _attempt_done_order(opening, uid, previous)
            if done is not None and done <= brief_order:
                return True
    return False


def _non_current_running_stop_reason(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt,
    *,
    in_retro: bool = False,
) -> tuple[str, str, list[str]] | None:
    """5.2 I4 通用结束会话规则 (R4 Task 1 & R5-R9/R11): 若在跑会话所属单元不再是当前单元，返回 (trigger_tag, reason, refs)。"""
    assert att.brief is not None
    if unit_id == "跟进":
        return None
    b_idx = folded.record_index.get(att.brief["key"], att.first_idx)

    if in_retro:
        if unit_id == "6":
            latest6 = folded.effective_latest_attempt("6")
            if latest6 is None or att.attempt != latest6.attempt:
                return f"noncurrent:{unit_id}#{att.attempt}", "旧复盘会话已换新，结束旧会话", []
            if _completion_basis_info(folded, "6", att) is not None:
                return f"done-basis:{unit_id}#{att.attempt}", "复盘已有完成依据，结束旧会话", []
            return None
        if unit_id.startswith("裁决:"):
            parent = _ruling_unit_parent(folded, unit_id)
            if parent is not None and parent[0] == "6" and not is_unit_done(folded, unit_id):
                latest_ru = folded.effective_latest_attempt(unit_id)
                if latest_ru is not None and att.attempt == latest_ru.attempt:
                    return None
        c_key = folded.close["key"] if folded.close else "close"
        return f"retro-noncurrent:{c_key}", "需求已进入复盘，旧会话不再是当前单元，结束旧会话", [c_key]

    cutoff = folded.cutoff_for(unit_id)
    if cutoff >= 0 and b_idx <= cutoff:
        p_refs = [folded.plan["key"]] if folded.plan else []
        return f"redo:{cutoff}", "路线 redo 截点作废了本单元旧会话，结束旧会话", p_refs

    latest_att = folded.effective_latest_attempt(unit_id)
    if latest_att is None or att.attempt != latest_att.attempt:
        return f"superseded:{unit_id}#{att.attempt}", "单元已换新，旧会话不再是当前 attempt，结束旧会话", []

    basis = _completion_basis_info(folded, unit_id, att)
    if basis is not None:
        return f"basis:{basis[1]}", "单元已有完成依据，结束旧会话", [basis[1]]

    if design_reconfirm_needed(folded) and folded.design is not None:
        d_idx = folded.record_index.get(folded.design["key"], -1)
        if b_idx < d_idx and (is_merge_unit(unit_id) or unit_id in {"3", "4", "5"}):
            return (
                f"design-changed:{folded.design['key']}",
                f"设计已更新为 {folded.design['key']} 需重新确认，先结束基于旧设计的会话",
                [folded.design["key"]],
            )

    if is_stage_unit(unit_id):
        plan_stage_ids = {st["id"] for st in (folded.plan.get("stages") or [])} if folded.plan else set()
        cur_st = current_stage_obj(folded)
        cur_st_id = cur_st["id"] if cur_st is not None else None
        p_refs = [folded.plan["key"]] if folded.plan else []
        if unit_id not in plan_stage_ids:
            return f"dropped:{folded.plan['key'] if folded.plan else 'plan'}", "该阶段已从有效路线删掉，结束旧会话", p_refs
        if outdated_verification(folded, unit_id, att):
            return f"noncurrent-stage:{unit_id}", "验收依据已变化，结束旧会话", p_refs
        if unit_id != cur_st_id:
            return f"noncurrent-stage:{unit_id}", "该阶段不再是当前阶段，结束旧会话", p_refs
        if "4" not in plan_stage_ids and folded.pending_problems():
            return f"pending-problems:{unit_id}", "存在用户验收待修问题需先走修复批次，结束旧会话", []
        return None

    if is_fix_batch_unit(unit_id):
        if is_unit_done(folded, unit_id) or _fix_prerequisites_changed(folded, b_idx):
            return f"noncurrent-fix:{unit_id}", "修复批次不再是当前单元，结束旧会话", []
        return None

    if unit_id.startswith("裁决:"):
        if is_unit_done(folded, unit_id):
            return f"done-ruling:{unit_id}", "裁决单元已结束，结束旧会话", []
        if _is_obsolete_ruling_unit(folded, unit_id):
            return f"obsolete-ruling:{unit_id}", "裁决目标已失效，结束旧会话", []
        return None

    return None


def _has_active_stop_fail(folded: FoldedIssue) -> bool:
    """I4 / R5-S2: True when any unstopped brief on this issue has an unvoided bell:stop-fail."""
    return any(att.stop_fail_bell is not None and att.stopped is None for _, att in all_unstopped_briefs(folded))


def _session_already_pending_stop(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt,
) -> bool:
    if unit_id == "跟进":
        valid_patrols = _valid_patrols_for_attempt(unit_id, att)
        has_patrol_stop = (
            any(p.get("finding") in {"失联", "上下文过长"} for p in valid_patrols)
            or sum(1 for p in valid_patrols if p.get("finding") in {"偏离", "轮数过多"}) >= 2
        )
        return bool(
            folded.corrupted
            or (folded.close is None and folded.issue.get("state") == "closed")
            or folded.reconcile_patrols
            or _unresolved_reconcile_bell(folded) is not None
            or att in obsolete_follows(folded)
            or getattr(att, "stop_fail_bell", None) is not None
            or has_patrol_stop
        )
    return running_session_stop_reason(folded, unit_id, att) is not None


def running_session_stop_reason(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt | None,
) -> tuple[str, str, list[str]] | None:
    """P-1: Single authoritative stop-reason predicate for an undelivered, unstopped non-follow brief.
    Reuses the exact same stop conditions as `evaluate_issue` & `_evaluate_unit` (close, stop-fail,
    `_non_current_running_stop_reason` incl. design-changed / noncurrent-stage / pending-problems / redo /
    dropped / obsolete-ruling, `_handover_trigger`, patrol 失联 / 2nd+ 偏离·轮数过多, and review_limit)."""
    if unit_id == "跟进" or att is None or att.brief is None:
        return None
    if att.stopped is not None or _unit_has_delivery(unit_id, att):
        return None

    b_idx = folded.record_index.get(att.brief["key"], att.first_idx)

    # 0a. A1: Unvoided corrupted record exists -> all running sessions must stop
    if folded.corrupted:
        first_bad = folded.corrupted[0]
        return (
            f"corrupt:{first_bad.comment_id}",
            f"发现坏记录（评论 #{first_bad.comment_id}），需求暂停，结束会话",
            [],
        )

    # 0b. A2: Externally closed issue without close record -> all running sessions must stop
    if folded.close is None and folded.issue.get("state") == "closed":
        closed_at = folded.issue.get("closed_at") or "unknown"
        return (
            f"external-close:{closed_at}",
            "需求已被外部关闭（对账不符），结束会话",
            [],
        )

    # 0c. D2=A: Unvoided reconcile-mismatch patrol or bell -> all running sessions must stop first
    if folded.reconcile_patrols:
        latest_rp = folded.reconcile_patrols[-1]
        return (
            f"reconcile-mismatch:{latest_rp['key']}",
            f"对账不符（{latest_rp['key']}），需求暂停，结束会话",
            [latest_rp["key"]],
        )
    rec_bell = _unresolved_reconcile_bell(folded)
    if rec_bell is not None:
        return (
            f"reconcile-mismatch:{rec_bell['key']}",
            f"对账不符（{rec_bell['key']}），需求暂停，结束会话",
            [rec_bell["key"]],
        )

    # 1. Close recorded (A4 / A5)
    in_retro = False
    if folded.close is not None:
        retro_ended = _is_retro_ended(folded)
        if b_idx < folded.close_index or not is_retro_on(folded.plan) or retro_ended:
            return ("close", "需求已收尾，结束在跑会话", [folded.close["key"]])
        in_retro = True

    # 2. Active stop-fail bell (I4 / R5-H4)
    if att.stop_fail_bell is not None:
        return ("stop-fail", "此前结束会话失败，会话已处于待结束状态", [att.stop_fail_bell["key"]])

    # 3. Non-current running session (redo, superseded, basis, design-changed, dropped,
    #    noncurrent-stage, pending-problems, obsolete-ruling, retro-noncurrent)
    nc = _non_current_running_stop_reason(folded, unit_id, att, in_retro=in_retro)
    if nc is not None:
        return nc

    # 4. Unit-level stop triggers shared with `_evaluate_unit`
    ho = _handover_trigger(folded, unit_id, att)
    if ho is not None:
        tkey, reason, _ = ho
        return (f"handover:{tkey}", f"{reason}，结束旧会话", [tkey])

    valid_patrols = _valid_patrols_for_attempt(unit_id, att)
    lost_patrols = [p for p in valid_patrols if p["finding"] == "失联"]
    if lost_patrols:
        p = lost_patrols[-1]
        return (f"lost:{p['key']}", "巡检报失联，结束会话确认已退出", [p["key"]])

    drift_patrols = [p for p in valid_patrols if p["finding"] in {"偏离", "轮数过多"}]
    if len(drift_patrols) >= 2:
        latest_p = drift_patrols[-1]
        return (
            f"drift:{latest_p['key']}",
            f"{latest_p['finding']}第 {len(drift_patrols)} 次，结束会话",
            [latest_p["key"]],
        )

    if review_limit_exceeded(folded.plan, att):
        tk = _review_limit_trigger_key(folded.plan, att)
        return (f"review-limit:{tk}", f"{unit_id}#{att.attempt} 评审已到上限仍未通过，结束会话", [tk])

    return None


def has_stop_trigger_before_delivery(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt | None,
) -> bool:
    """R5-H4 (option a) & P-1: Single-source late-delivery check on pre-delivery state `folded`.
    Returns True iff the undelivered & unstopped brief already satisfies `running_session_stop_reason`."""
    if att is None or att.brief is None:
        return False
    return running_session_stop_reason(folded, unit_id, att) is not None
