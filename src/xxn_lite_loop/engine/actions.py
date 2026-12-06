"""Action constructors, D6 problem dispatch, mainline evaluation, and readiness helpers."""

from __future__ import annotations

from typing import Any

from ..schema import ValidationError, is_fix_batch_unit, unit_to_session_role
from ..store import format_fq_key

from .state import (
    ENTRY_ASK_RE,
    FoldedIssue,
    UnitAttempt,
    _entry_stage_group,
    _pid_sort_key,
    all_running_briefs,
    all_unstopped_briefs,
    compute_branch_lineage,
    default_work_branch,
    default_workdir,
    is_confirm_node_off,
    is_mainline_unit,
    is_stage_unit,
    max_fix_batch_num,
    plan_gate_value,
    plan_has_stage3_or_later,
    session_title,
    stage_entry_spec,
    stage_to_label,
)
from .policies import (
    _has_fix_batch_done_after,
    _host_running_briefs_for_issue,
    _resolve_host_snapshot,
    _session_waiting_item,
    _stage4_needs_fix_or_retest,
    _unresolved_reconcile_bell,
    check_d1_completion_conditions,
    current_stage_obj,
    is_unit_done,
)

def _batch_problems_for_unit(folded: FoldedIssue, unit_id: str, problems_override: list[str] | None = None) -> list[str]:
    """5.2 工作单元表 (R4-S2): 修复批次的问题清单在开单元时冻结，同一批次换新时清单不变。"""
    if problems_override:
        return list(problems_override)
    atts = folded.unit_attempts.get(unit_id) or {}
    for _, att in sorted(atts.items()):
        if att.brief and att.brief.get("problems"):
            return list(att.brief["problems"])
    return [
        pid
        for pid in sorted(folded.problems.keys(), key=_pid_sort_key)
        if folded.problems[pid].triage == "修"
        and folded.problems[pid].state == "待修"
        and folded.problems[pid].unfixed_streak < 2
    ]


def _unit_task_and_done_when(
    folded: FoldedIssue,
    unit_id: str,
    problems_override: list[str] | None = None,
) -> tuple[str, list[str], str]:
    """Return (task, done_when, stage_name) for any of the 5 unit types (5.2 工作单元表, R4)."""
    if folded.plan:
        for st in folded.plan["stages"]:
            if st["id"] == unit_id:
                return st["task"], list(st["done_when"]), st["name"]
    if is_fix_batch_unit(unit_id):
        batch_tag = unit_id.split("3.修-", 1)[1]
        pids = _batch_problems_for_unit(folded, unit_id, problems_override)
        parts = []
        for pid in pids:
            prob = folded.problems.get(pid)
            repro_note = f"（复现：{prob.repro}）" if (prob and prob.repro) else ""
            parts.append(f"{pid}{repro_note}")
        list_str = "、".join(parts) if parts else "本批待修问题"
        # 5.2 工作单元表 (R4-S2): 判定：PR 可合、相关测试期望通过；回执逐个问题写修好没有
        return (
            f"一次修完本批清单里的全部问题，一个 PR：{list_str}",
            ["PR 可合", "相关测试期望通过"],
            f"修复 {batch_tag}",
        )
    if unit_id.startswith("裁决:"):
        trigger = unit_id.split("裁决:", 1)[1]
        return f"裁决 {trigger} 指向的事项", ["交回裁决记录"], "裁决"
    if unit_id == "跟进":
        return "按 5.6 规则跟进群消息并记账", ["按 5.6 规则跟进群消息并记账"], "群跟进"
    if unit_id == "6":
        return "按 5.11 采集数据、分析异常并输出复盘建议", ["完成过程数据采集与复盘建议"], "采集分析复盘"
    return f"执行单元 {unit_id}", [f"完成 {unit_id}"], stage_to_label(unit_id)


def _model_for_role(config: dict[str, Any], role: str) -> str | None:
    """Opus Note 7 / R5-P1: Return configured non-blank string model for role, or None (host default)."""
    models = config.get("models")
    if not isinstance(models, dict) or not models:
        return None
    mapping = {"阶段": "stage", "修复": "fix", "裁决": "ruling", "跟进": "follow", "复盘": "retro"}
    key = mapping.get(role)
    if key is None:
        return None
    val = models.get(key)
    if not isinstance(val, str):
        return None
    text = val.strip()
    return text or None


def _open_unit_action(
    folded: FoldedIssue,
    config: dict[str, Any],
    unit_id: str,
    attempt: int,
    refs: list[str] | None = None,
    reason_label: str = "",
    note: str = "",
    problems: list[str] | None = None,
) -> dict[str, Any]:
    ref = folded.ref
    role = unit_to_session_role(unit_id)
    batch_problems = _batch_problems_for_unit(folded, unit_id, problems) if is_fix_batch_unit(unit_id) else None
    _, done_when, st_name = _unit_task_and_done_when(folded, unit_id, problems_override=batch_problems)
    repos = (folded.intake or {}).get("repos")
    wd = default_workdir(folded.issue, unit_id, attempt, repos=repos)
    title = session_title(folded.issue["title"], unit_id, attempt, stage_name=st_name, reason_label=reason_label)
    brief_key = f"brief:{unit_id}#{attempt}"
    fq_brief = format_fq_key(ref, brief_key)
    action_key = f"open:{ref}:{unit_id}#{attempt}"
    act: dict[str, Any] = {
        "key": action_key,
        "brief_key": fq_brief,
        "local_brief_key": brief_key,
        "fq_brief_key": fq_brief,
        "type": "开会话",
        "session": role,
        "issue": ref,
        "unit": unit_id,
        "stage": unit_id,
        "attempt": attempt,
        "refs": list(refs or []),
        "done_when": done_when,
        "title": title,
        "workdir": wd,
        "model": _model_for_role(config, role),
        "record": f"loop brief --action {action_key}",
        "then": note or "用 record 打印的简报全文开一个顶层会话，标题和工作目录如上",
    }
    lineage_round, _, _ = compute_branch_lineage(folded, unit_id, attempt)
    branch = default_work_branch(folded.issue, unit_id, lineage_round)
    if branch:
        act["branch"] = branch
    if batch_problems is not None:
        act["problems"] = list(batch_problems)
    return act


def _ask_action(
    folded: FoldedIssue,
    ask_key: str,
    unit_id: str,
    attempt: int | None,
    topic: str,
    options: list[str],
    recommendation: str,
    refs: list[str] | None = None,
    summary: str = "",
    pr: str | None = None,
    head: str | None = None,
) -> dict[str, Any]:
    ref = folded.ref
    fq_ask = format_fq_key(ref, ask_key)
    action_key = f"ask:{ref}:{ask_key}"
    act: dict[str, Any] = {
        "key": action_key,
        "ask_key": fq_ask,
        "local_ask_key": ask_key,
        "fq_ask_key": fq_ask,
        "type": "记待您确认并敲搭档",
        "issue": ref,
        "unit": unit_id,
        "stage": unit_id,
        "attempt": attempt,
        "topic": topic,
        "options": list(options),
        "recommendation": recommendation,
        "refs": list(refs or []),
        "summary": summary or topic,
        "record": f"loop record ask --action {action_key}",
        "then": f"记待您确认（{topic}）后敲搭档：{_format_bell_text(folded.issue['title'], unit_id, f'待您确认（{topic}）')}",
    }
    if pr is not None:
        act["pr"] = pr
    if head is not None:
        act["head"] = head
    return act


def _auto_confirm_action(
    folded: FoldedIssue,
    confirm_key: str,
    unit_id: str,
    attempt: int | None,
    refs: list[str],
    topic: str,
    pr: str | None = None,
    head: str | None = None,
) -> dict[str, Any]:
    ref = folded.ref
    action_key = f"auto-confirm:{ref}:{confirm_key}"
    act: dict[str, Any] = {
        "key": action_key,
        "confirm_key": confirm_key,
        "type": "记确认（自动通过）",
        "issue": ref,
        "unit": unit_id,
        "stage": unit_id,
        "attempt": attempt,
        "by": "偏好",
        "decision": "同意",
        "answer": "按个人偏好自动通过",
        "refs": list(refs),
        "topic": topic,
        "record": f"loop record confirm --action {action_key}",
        "then": f"路线中确认节点「{topic}」已关闭，按偏好记自动通过确认",
    }
    if pr is not None:
        act["pr"] = pr
    if head is not None:
        act["head"] = head
    return act


def _merge_action(
    folded: FoldedIssue,
    unit_id: str,
    attempt: int,
    refs: list[str],
) -> dict[str, Any]:
    ref = folded.ref
    action_key = f"merge:{ref}:{unit_id}#{attempt}"
    return {
        "key": action_key,
        "type": "合进基线",
        "issue": ref,
        "unit": unit_id,
        "stage": unit_id,
        "attempt": attempt,
        "refs": list(refs),
        "record": f"loop merge --action {action_key}",
        "then": f"由调度执行 loop merge 将 {unit_id}#{attempt} PR 合进基线分支（算同一次 attempt）",
    }


def _bell_action(
    folded: FoldedIssue,
    action_key: str,
    to: str,
    unit_id: str,
    refs: list[str],
    message: str,
    attempt: int | None = None,
) -> dict[str, Any]:
    ref = folded.ref
    bell_key = f"bell:{action_key}"
    return {
        "key": action_key,
        "bell_key": bell_key,
        "type": "记门铃并敲门铃",
        "issue": ref,
        "unit": unit_id,
        "stage": unit_id,
        "attempt": attempt,
        "to": to,
        "for": action_key,
        "refs": list(refs),
        "message": message,
        "bell_text": _format_bell_text(folded.issue["title"], unit_id, message),
        "record": f"loop record bell --action {action_key}",
        "then": f"先记门铃，再敲{to}：{_format_bell_text(folded.issue['title'], unit_id, message)}",
    }


def _stop_session_action(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt,
    reason: str,
    trigger_refs: list[str] | None = None,
) -> dict[str, Any]:
    """5.2 I4 & task1-contract 3.1: 统一“结束会话”动作，由调度调 loop stop 执行。"""
    assert att.brief is not None
    ref = folded.ref
    bkey = att.brief["key"]
    fq_brief = format_fq_key(ref, bkey)
    action_key = f"stop:{ref}:{unit_id}#{att.attempt}"
    refs = [bkey]
    for r in trigger_refs or []:
        if r and r not in refs:
            refs.append(r)
    return {
        "key": action_key,
        "type": "结束会话",
        "issue": ref,
        "unit": unit_id,
        "stage": unit_id,
        "attempt": att.attempt,
        "brief_key": fq_brief,
        "local_brief_key": bkey,
        "fq_brief_key": fq_brief,
        "title": att.brief["title"],
        "refs": refs,
        "reason": reason or "调度结束会话",
        "record": f"loop stop --action {action_key}",
        "then": "调宿主结束该会话，查宿主状态确认已不在运行后运行 record 记下会话已结束",
    }


def _add_stop_fail_waiting(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt,
    waiting: list[dict[str, Any]],
) -> None:
    if att.stop_fail_bell is None or att.stopped is not None:
        return
    fq_bell = format_fq_key(folded.ref, att.stop_fail_bell["key"])
    if not any(w.get("on") == "搭档" and w.get("ref") == fq_bell for w in waiting):
        waiting.append(
            {
                "issue": folded.ref,
                "unit": unit_id,
                "on": "搭档",
                "ref": fq_bell,
                "why": "宿主结束会话失败，等搭档处理",
            }
        )
    if att.brief is not None:
        if not any(w.get("on") == "会话" and w.get("brief") == att.brief["key"] for w in waiting):
            waiting.append(_session_waiting_item(folded, unit_id, att))


def _emit_or_wait_stop(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt,
    reason: str,
    trigger_refs: list[str] | None,
    actions: list[dict[str, Any]],
    waiting: list[dict[str, Any]],
) -> bool:
    """Emit `结束会话` action unless this attempt has an active `stop-fail` bell awaiting partner."""
    if att.stop_fail_bell is not None and att.stopped is None:
        _add_stop_fail_waiting(folded, unit_id, att, waiting)
        return False
    actions.append(_stop_session_action(folded, unit_id, att, reason=reason, trigger_refs=trigger_refs))
    return True


def _close_record_action(
    folded: FoldedIssue,
    result: str,
    reason: str,
    refs: list[str] | None = None,
) -> dict[str, Any]:
    ref = folded.ref
    action_key = f"close:{ref}:{result}"
    return {
        "key": action_key,
        "type": "记收尾",
        "issue": ref,
        "result": result,
        "reason": reason,
        "refs": list(refs or []),
        "record": f"loop close --action {action_key}",
        "then": f"记收尾记录（{result}：{reason}），随后按表 A4 逐步收尾",
    }


def _close_step_action(
    folded: FoldedIssue,
    step: str,
    description: str,
    *,
    label_add: str | None = None,
    label_remove: str | None = None,
) -> dict[str, Any]:
    ref = folded.ref
    action_key = f"close-step:{ref}:{step}"
    return {
        "key": action_key,
        "type": "收尾步骤",
        "step": step,
        "issue": ref,
        "label_add": label_add,
        "label_remove": label_remove,
        "record": f"loop close --action {action_key}",
        "then": description,
    }


def _follow_stop_record_action(folded: FoldedIssue, group: Any, follow_brief_key: str) -> dict[str, Any]:
    ref = folded.ref
    next_n = len(folded.follows) + 1
    follow_key = f"follow:停:{next_n}"
    action_key = f"follow-stop-rec:{ref}:{follow_brief_key}"
    return {
        "key": action_key,
        "follow_key": follow_key,
        "type": "收尾步骤",
        "step": "follow_stop_record",
        "issue": ref,
        "group": group,
        "refs": [follow_brief_key] + ([folded.close["key"]] if folded.close else []),
        "record": f"loop record follow --action {action_key}",
        "then": "记跟进“停”记录",
    }


def _format_bell_text(issue_title: str, unit_id: str, event: str, url: str = "<记录链接>") -> str:
    if not issue_title:
        obj = "Loop"
    elif unit_id:
        obj = f"{issue_title}·{unit_id}"
    else:
        obj = issue_title
    if url:
        return f"【Loop】{obj}：{event}，见 {url}"
    return f"【Loop】{obj}：{event}"


def _dispatch_pending_problems_d6(
    folded: FoldedIssue,
    config: dict[str, Any],
    spawned_ruling_units: list[tuple[str, str]],
    *,
    ask_unit: str = "4",
    ask_attempt: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """D6 ①②③ shared by stage 4 and no-stage-4 R5-R9 fix loop. Returns (actions, waiting, handled)."""
    ref = folded.ref
    actions: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []
    sorted_pids = sorted(folded.problems.keys(), key=_pid_sort_key)

    # D6 ①: 有争议或连续两批没修好的问题 -> 按 pid 顺序取第一个，一次只开一个裁决单元
    ruling_candidates: list[tuple[str, str, str]] = []
    for pid in sorted_pids:
        prob = folded.problems[pid]
        if prob.state == "关闭":
            continue
        if prob.triage == "有争议":
            ruling_candidates.append((pid, f"裁决:{prob.latest_record['key']}", f"问题 {pid} 分诊争议"))
        elif prob.triage == "修" and prob.state == "待修" and prob.unfixed_streak >= 2 and prob.unfixed_trigger_receipt:
            ruling_candidates.append(
                (pid, f"裁决:{prob.unfixed_trigger_receipt}:{pid}", f"问题 {pid} 连续两批没修好")
            )
    if ruling_candidates:
        _, ru_id, r_lbl = ruling_candidates[0]
        spawned_ruling_units.append((ru_id, r_lbl))
        return actions, waiting, True

    # D6 ②: 改设计的问题 -> 记待您确认“改设计”，可以一次问多个，等全部答完
    redesign_pids = [
        pid
        for pid in sorted_pids
        if folded.problems[pid].state != "关闭" and folded.problems[pid].triage == "改设计"
    ]
    if redesign_pids:
        for pid in redesign_pids:
            prob = folded.problems[pid]
            ask_key = f"ask:改设计:{prob.latest_record['key']}"
            if ask_key not in folded.asks:
                actions.append(
                    _ask_action(
                        folded,
                        ask_key=ask_key,
                        unit_id=ask_unit,
                        attempt=ask_attempt,
                        topic="改设计",
                        options=["回需求规划", "改为修", "不修"],
                        recommendation="回需求规划",
                        refs=[prob.latest_record["key"]],
                        summary=f"问题 {pid} 需要改设计，请确认处理方式",
                    )
                )
            else:
                conf = folded.confirms_by_ask.get(ask_key)
                if conf is None:
                    waiting.append({"issue": ref, "unit": ask_unit, "on": "用户", "ref": format_fq_key(ref, ask_key), "ask": ask_key})
                elif conf.get("choice") == "回需求规划":
                    waiting.append(
                        {
                            "issue": ref,
                            "unit": ask_unit,
                            "on": "搭档",
                            "ref": format_fq_key(ref, conf["key"]),
                            "why": f"等待搭档记新路线（refs 需指向 {ask_key}，redo 至少含 2 和 4）",
                        }
                    )
        return actions, waiting, True

    # D6 ③: 以上都没有了，待修清单不为空 -> 开修复单元 3.修-B<k>，清单是此刻全部待修问题
    todo_pids = [
        pid
        for pid in sorted_pids
        if folded.problems[pid].state != "关闭"
        and folded.problems[pid].triage == "修"
        and folded.problems[pid].state == "待修"
    ]
    if todo_pids:
        next_k = max_fix_batch_num(folded) + 1
        batch_uid = f"3.修-B{next_k}"
        todo_refs = [folded.problems[pid].latest_record["key"] for pid in todo_pids]
        actions.append(
            _open_unit_action(
                folded,
                config,
                batch_uid,
                1,
                refs=todo_refs,
                problems=todo_pids,
            )
        )
        return actions, waiting, True

    return actions, waiting, False


def _evaluate_mainline(
    folded: FoldedIssue,
    config: dict[str, Any],
    spawned_ruling_units: list[tuple[str, str]],
    host_sessions: Any = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """5.2 Table D (D1–D7) for an issue in lifecycle '在跑'."""
    ref = folded.ref
    actions: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []

    plan_stage_ids = {str(s.get("id", "")) for s in (folded.plan.get("stages") or [])} if folded.plan else set()
    has_stage4 = "4" in plan_stage_ids

    # R5-R9 (plan without stage 4): If unfinished fix batch or pending problems exist, resolve via 3.修-B<k> first!
    if not has_stage4:
        for uid in sorted(folded.unit_attempts.keys()):
            if is_fix_batch_unit(uid) and folded.effective_latest_attempt(uid) is not None and not is_unit_done(folded, uid):
                return actions, waiting
        if folded.pending_problems():
            a_d6, w_d6, handled = _dispatch_pending_problems_d6(folded, config, spawned_ruling_units, ask_unit="", ask_attempt=None)
            if handled:
                return a_d6, w_d6

    st_obj = current_stage_obj(folded)

    # D1: 路线里的阶段全部做完（统一复用 check_d1_completion_conditions，含主线会话与可信 H6 校验）
    if st_obj is None:
        if plan_has_stage3_or_later(folded.plan):
            rec_bell = _unresolved_reconcile_bell(folded)
            if rec_bell is not None:
                waiting.append({"issue": ref, "on": "搭档", "ref": format_fq_key(ref, rec_bell["key"]), "why": "本机写入日志对账不符，已敲搭档"})
                return actions, waiting
            trusted_h6, _ = _resolve_host_snapshot(host_sessions)
            if not trusted_h6:
                h6_key = f"host-unavailable:{ref}:d1"
                existing_h6 = h6_key if folded.has_bell_for(h6_key) else (f"host-unavailable:{ref}" if folded.has_bell_for(f"host-unavailable:{ref}") else None)
                if existing_h6 is not None:
                    waiting.append({"issue": ref, "on": "搭档", "ref": format_fq_key(ref, f"bell:{existing_h6}"), "why": "宿主会话状态（H6）不可用，拿不准是否仍有运行中主线会话，已敲搭档"})
                else:
                    actions.append(_bell_action(folded, action_key=h6_key, to="搭档", unit_id="", refs=[], message="拿不准就停：宿主会话状态（H6）不可用，无法确认是否仍有运行中主线会话，请搭档排查宿主状态后再收尾"))
                return actions, waiting
            if not check_d1_completion_conditions(folded, host_sessions, require_host_snapshot=True):
                actions.append(_close_record_action(folded, "完成", "路线里的阶段全部做完"))
            return actions, waiting
        plan_key = folded.plan["key"] if folded.plan else "plan"
        act_key = f"plan-incomplete:{ref}:{plan_key}"
        if folded.has_bell_for(act_key):
            waiting.append(
                {
                    "issue": ref,
                    "on": "搭档",
                    "ref": format_fq_key(ref, f"bell:{act_key}"),
                    "why": "路线缺少阶段 3 及之后内容，已敲搭档",
                }
            )
        else:
            actions.append(
                _bell_action(
                    folded,
                    action_key=act_key,
                    to="搭档",
                    unit_id="",
                    refs=[plan_key],
                    message="路线里没有阶段 3 及之后的内容，请搭档补充新版路线",
                )
            )
        return actions, waiting

    st_id = st_obj["id"]
    att = folded.effective_latest_attempt(st_id)

    # D6 & D7: 当前阶段是 4，需要修复或复测 (R4-S2 批量修 & R4-S3 串行裁决再修 & R5-R9 用户验收问题)
    if st_id == "4" and _stage4_needs_fix_or_retest(folded, att) and not is_unit_done(folded, "4"):
        assert att is not None and att.receipt is not None

        # If a fix batch unit is already open and unfinished (after redo cutoff), let Table B finish it first.
        for uid in sorted(folded.unit_attempts.keys()):
            if is_fix_batch_unit(uid) and folded.effective_latest_attempt(uid) is not None and not is_unit_done(folded, uid):
                return actions, waiting

        sorted_pids = sorted(folded.problems.keys(), key=_pid_sort_key)

        # 5.2 D6/D7 (rev 1134): 这次环境验证回执之后已有修复批次做完 -> 直接进 D7 复测（没修好的问题和复测新发现的问题一起进下一批）
        r4_order = folded.record_order(att.receipt["key"])
        fix_done_after = _has_fix_batch_done_after(folded, r4_order)

        if not fix_done_after:
            a_d6, w_d6, handled = _dispatch_pending_problems_d6(
                folded, config, spawned_ruling_units, ask_unit="4", ask_attempt=att.attempt
            )
            if handled:
                return a_d6, w_d6

        # D7: 阶段 4 有问题，且这次回执之后已有修复批次做完，或已没有待修、有争议、改设计的问题
        triage_changed_after = any(p.last_triage_change_order > r4_order for p in folded.problems.values())

        if fix_done_after or triage_changed_after:
            next_att = folded.max_attempt_num("4") + 1
            retest_refs = [att.receipt["key"]] + [
                folded.problems[pid].latest_record["key"] for pid in sorted_pids
            ]
            actions.append(
                _open_unit_action(
                    folded,
                    config,
                    "4",
                    next_att,
                    refs=retest_refs,
                    note="修复批次或分诊已完成，开环境验证 attempt+1（复测）",
                )
            )
            return actions, waiting

        fail_ask_key = f"ask:验证未过:{att.receipt['key']}"
        if fail_ask_key not in folded.asks:
            actions.append(
                _ask_action(
                    folded,
                    ask_key=fail_ask_key,
                    unit_id="4",
                    attempt=att.attempt,
                    topic="环境验证未过",
                    options=["放行", "收尾（暂停）", "收尾（放弃）"],
                    recommendation="收尾（暂停）",
                    refs=[att.receipt["key"]],
                    summary="环境验证未过且无新修复或分诊变化，请决定放行或收尾",
                )
            )
            return actions, waiting
        conf = folded.confirms_by_ask.get(fail_ask_key)
        if conf is None:
            waiting.append({"issue": ref, "unit": "4", "on": "用户", "ref": format_fq_key(ref, fail_ask_key), "ask": fail_ask_key})
            return actions, waiting
        choice = conf.get("choice")
        if choice == "收尾（暂停）":
            actions.append(_close_record_action(folded, "暂停", "环境验证未过，用户选择暂停收尾", refs=[conf["key"]]))
        elif choice == "收尾（放弃）":
            actions.append(_close_record_action(folded, "放弃", "环境验证未过，用户选择放弃收尾", refs=[conf["key"]]))
        return actions, waiting

    # D2–D5: only when current stage unit is 待开
    if att is not None:
        return actions, waiting

    gate, confirm_node, requires_design = stage_entry_spec(st_id, folded.plan)
    gate_stop = bool(gate and plan_gate_value(folded.plan, gate) == "停")
    confirm_open = bool(confirm_node and not is_confirm_node_off(folded.plan, confirm_node))
    confirm_off = bool(confirm_node and is_confirm_node_off(folded.plan, confirm_node))
    p_ver = folded.entry_redo_version(st_id)
    st_group = _entry_stage_group(st_id, folded.plan)

    entry_asks: list[tuple[int, dict[str, Any]]] = []
    for k, a in folded.asks.items():
        m = ENTRY_ASK_RE.match(k)
        if m and m.group(1) in st_group and int(m.group(2)) == p_ver:
            entry_asks.append((int(m.group(3)), a))
    entry_asks.sort(key=lambda x: x[0])

    has_entry_auto_confirm = False
    if confirm_node:
        for c in folded.confirms:
            if c.get("by") == "偏好" and c.get("decision") == "同意":
                ck = c["key"]
                prefix = f"confirm:自动:{confirm_node}:ask:入口:"
                if ck.startswith(prefix):
                    m = ENTRY_ASK_RE.match(ck.split(f"confirm:自动:{confirm_node}:", 1)[1])
                    if m and m.group(1) in st_group and int(m.group(2)) == p_ver:
                        has_entry_auto_confirm = True
                        break

    # D2: Entry gate / confirm_node check
    entry_passed = False
    need_ask = gate_stop or confirm_open
    entry_next_att = folded.max_attempt_num(st_id) + 1
    if need_ask:
        if confirm_off and not has_entry_auto_confirm:
            ask_ref_key = entry_asks[-1][1]["key"] if entry_asks else f"ask:入口:{st_id}:p{p_ver}:r1"
            actions.append(
                _auto_confirm_action(
                    folded,
                    confirm_key=f"confirm:自动:{confirm_node}:{ask_ref_key}",
                    unit_id=st_id,
                    attempt=entry_next_att,
                    refs=[folded.plan["key"]] if folded.plan else [],
                    topic=confirm_node or "",
                )
            )
        if not entry_asks:
            topic = confirm_node if confirm_open else (gate or f"进入阶段 {st_id}")
            summary = f"请确认：{gate} + {confirm_node}" if (gate_stop and confirm_open) else topic
            actions.append(
                _ask_action(
                    folded,
                    ask_key=f"ask:入口:{st_id}:p{p_ver}:r1",
                    unit_id=st_id,
                    attempt=entry_next_att,
                    topic=topic,
                    options=[],
                    recommendation="同意",
                    refs=[folded.plan["key"]] if folded.plan else [],
                    summary=summary,
                )
            )
            return actions, waiting
        _, latest_ask = entry_asks[-1]
        conf = folded.confirms_by_ask.get(latest_ask["key"])
        if conf is None:
            waiting.append({"issue": ref, "unit": st_id, "on": "用户", "ref": format_fq_key(ref, latest_ask["key"]), "ask": latest_ask["key"]})
            return actions, waiting
        if conf.get("decision") == "拒绝":
            waiting.append(
                {
                    "issue": ref,
                    "unit": st_id,
                    "on": "搭档",
                    "ref": format_fq_key(ref, latest_ask["key"]),
                    "why": f"入口卡点 {latest_ask['key']} 被拒绝，等搭档后续用 loop reask 重发",
                }
            )
            return actions, waiting
        if conf.get("decision") == "同意":
            if actions:
                return actions, waiting
            entry_passed = True
    elif confirm_off:
        if not has_entry_auto_confirm:
            entry_ask_ref = f"ask:入口:{st_id}:p{p_ver}:r1"
            actions.append(
                _auto_confirm_action(
                    folded,
                    confirm_key=f"confirm:自动:{confirm_node}:{entry_ask_ref}",
                    unit_id=st_id,
                    attempt=entry_next_att,
                    refs=[folded.plan["key"]] if folded.plan else [],
                    topic=confirm_node or "",
                )
            )
            return actions, waiting
        entry_passed = True
    else:
        entry_passed = True

    if not entry_passed:
        return actions, waiting

    # D3: 第一个交付单元（占位 3 或 3.1），但没有设计记录，或最新设计记录的 missing 里有必填项
    if requires_design:
        if folded.design is None or bool(folded.design.get("missing")):
            missing_list = folded.design.get("missing") if folded.design else ["设计记录"]
            design_tag = folded.design["key"] if folded.design else "no-design"
            act_key = f"design-missing:{ref}:{st_id}:{design_tag}"
            if folded.has_bell_for(act_key):
                waiting.append(
                    {
                        "issue": ref,
                        "unit": st_id,
                        "on": "搭档",
                        "ref": format_fq_key(ref, f"bell:{act_key}"),
                        "why": f"进入阶段交付前设计缺失必填项 {missing_list}，已敲搭档",
                    }
                )
            else:
                actions.append(
                    _bell_action(
                        folded,
                        action_key=act_key,
                        to="搭档",
                        unit_id=st_id,
                        refs=[folded.design["key"]] if folded.design else [],
                        message=f"进入阶段交付前设计缺失必填项：{missing_list}，请补齐并记新版 design",
                    )
                )
            return actions, waiting

    # D4: 卡点和确认都过了，当前阶段仍是占位的“3”
    if st_id == "3":
        plan_key = folded.plan["key"] if folded.plan else "plan"
        act_key = f"placeholder-3:{ref}:{plan_key}"
        if folded.has_bell_for(act_key):
            waiting.append(
                {
                    "issue": ref,
                    "unit": "3",
                    "on": "搭档",
                    "ref": format_fq_key(ref, f"bell:{act_key}"),
                    "why": "阶段 3 仍为占位，已敲搭档补第二版路线",
                }
            )
        else:
            actions.append(
                _bell_action(
                    folded,
                    action_key=act_key,
                    to="搭档",
                    unit_id="3",
                    refs=[plan_key],
                    message="卡点和确认已过，阶段 3 仍为占位，请搭档记第二版路线（展开 3.1…3.N）",
                )
            )
        return actions, waiting

    # D5: 都过了 -> 开阶段会话
    next_att = folded.max_attempt_num(st_id) + 1
    open_refs: list[str] = []
    if folded.plan and folded.cutoff_for(st_id) >= 0:
        open_refs.append(folded.plan["key"])
    actions.append(_open_unit_action(folded, config, st_id, next_att, refs=open_refs))
    return actions, waiting


def _ensure_running_sessions_in_waiting(
    folded: FoldedIssue,
    waiting: list[dict[str, Any]],
    host_sessions: dict[str, Any] | None = None,
) -> None:
    """I4 & R5-H3: Ensure EVERY active working session (and any active stop-fail bell) is reflected once in `waiting`."""
    seen_session_briefs: set[str] = set()
    deduped: list[dict[str, Any]] = []
    for w in waiting:
        bkey = w.get("brief")
        if w.get("on") == "会话" and isinstance(bkey, str):
            if bkey in seen_session_briefs:
                continue
            seen_session_briefs.add(bkey)
        deduped.append(w)
    if len(deduped) != len(waiting):
        waiting[:] = deduped
    present_briefs = {w.get("brief") for w in waiting if w.get("on") in {"会话", "巡检"}}
    for unit_id, att in all_unstopped_briefs(folded):
        if att.stop_fail_bell is not None:
            _add_stop_fail_waiting(folded, unit_id, att, waiting)
            if att.brief:
                present_briefs.add(att.brief["key"])
    for unit_id, att in all_running_briefs(folded):
        if att.brief and att.brief["key"] not in present_briefs:
            waiting.append(_session_waiting_item(folded, unit_id, att, host_sessions=host_sessions))
            present_briefs.add(att.brief["key"])


def _apply_i8_mainline_gate(
    folded: FoldedIssue,
    actions: list[dict[str, Any]],
    host_sessions: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """5.2 I8 & R5-H2: 一个需求同一时刻最多一个主线会话（阶段/修复/裁决/复盘）在跑；跟进不算。
    只要存在未记 stopped 的主线简报，或宿主会话表中存在 state=='running' 的主线会话（含已交回尚未结束的），
    不给出任何开主线会话的动作；若没有在跑主线会话，同一轮也最多只给出一个开主线会话的动作。"""
    running_mainline = [u for u, _ in all_unstopped_briefs(folded) if is_mainline_unit(u)]
    if not running_mainline and host_sessions is not None:
        for _, h_unit, _ in _host_running_briefs_for_issue(folded, host_sessions):
            if is_mainline_unit(h_unit):
                running_mainline.append(h_unit)
                break
    filtered: list[dict[str, Any]] = []
    emitted_mainline_open = False
    for act in actions:
        if act.get("type") == "开会话" and is_mainline_unit(act.get("unit", "")):
            if running_mainline or emitted_mainline_open:
                continue
            emitted_mainline_open = True
        filtered.append(act)
    return filtered


def parse_session_limit(config: dict[str, Any], field_name: str) -> int | None:
    """R5-R10: Validate optional positive-integer concurrency limit in config."""
    if field_name not in config or config[field_name] is None:
        return None
    val = config[field_name]
    if not isinstance(val, int) or isinstance(val, bool) or val < 1:
        raise ValidationError(f"配置项 {field_name}={val!r} 非法：必须为正整数或 null（R5-R10）")
    return val


def _open_action_readiness(folded: FoldedIssue, act: dict[str, Any]) -> tuple[int, str]:
    """R5-R10: Compute (readiness_comment_id, real_trigger_record_key) for FIFO ordering of `开会话` actions."""
    real_candidates: list[tuple[int, str]] = []
    extra_cids: list[int] = []

    def _add_key(k: str | None) -> None:
        if k and k in folded.comment_id_by_key:
            real_candidates.append((int(folded.comment_id_by_key[k]), k))

    if folded.run:
        _add_key(folded.run["key"])
    if folded.plan:
        _add_key(folded.plan["key"])
        for rk in folded.plan.get("refs") or []:
            conf = folded.confirms_by_ask.get(rk)
            if conf:
                _add_key(conf["key"])
    for rk in act.get("refs") or []:
        _add_key(rk)

    unit_id = act.get("unit") or ""
    if unit_id == "跟进":
        toggle = folded.latest_follow_toggle()
        if toggle:
            _add_key(toggle["key"])
    elif unit_id == "6":
        if folded.close:
            _add_key(folded.close["key"])

    # Previous attempts stopped on this unit
    for prev_att in (folded.unit_attempts.get(unit_id) or {}).values():
        if prev_att.stopped:
            _add_key(prev_att.stopped["key"])
        if prev_att.receipt:
            _add_key(prev_att.receipt["key"])

    # Entry confirms & auto-confirms for this stage, plus previous stage completion/stopped/merged_prs
    if is_stage_unit(unit_id):
        p_ver = folded.entry_redo_version(unit_id)
        st_group = _entry_stage_group(unit_id, folded.plan)
        for ak, ask_rec in folded.asks.items():
            m = ENTRY_ASK_RE.match(ak)
            if m and m.group(1) in st_group and int(m.group(2)) == p_ver:
                conf = folded.confirms_by_ask.get(ak)
                if conf:
                    _add_key(conf["key"])
        for c in folded.confirms:
            if c.get("by") == "偏好" and c["key"].startswith("confirm:自动:"):
                if "ask:入口:" in c["key"]:
                    _add_key(c["key"])
        if folded.plan:
            prev_st_id: str | None = None
            for st in folded.plan.get("stages") or []:
                if st["id"] == unit_id:
                    break
                prev_st_id = st["id"]
            if prev_st_id:
                p_att = folded.effective_latest_attempt(prev_st_id)
                if p_att:
                    if p_att.stopped:
                        _add_key(p_att.stopped["key"])
                    if p_att.receipt:
                        _add_key(p_att.receipt["key"])
                    for ak in p_att.asks:
                        conf = folded.confirms_by_ask.get(ak)
                        if conf:
                            _add_key(conf["key"])
                    for ac in p_att.auto_confirms.values():
                        _add_key(ac["key"])
                    for mac in p_att.merge_auto_confirms.values():
                        _add_key(mac["key"])
                    ua_k = f"{prev_st_id}#{p_att.attempt}"
                    mp = folded.merged_prs.get(ua_k)
                    if mp and mp.get("after_comment_id") is not None:
                        extra_cids.append(int(mp["after_comment_id"]))

    if folded.design_confirmed_at_idx >= 0 and folded.design_confirmed_at_idx < len(folded.records):
        _add_key(folded.records[folded.design_confirmed_at_idx]["key"])

    if not real_candidates and folded.records:
        _add_key(folded.records[-1]["key"])

    if real_candidates:
        best_cid, best_key = max(real_candidates, key=lambda x: x[0])
    else:
        best_cid, best_key = (0, folded.intake["key"] if folded.intake else "intake")

    ready_cid = max([best_cid] + extra_cids)
    return ready_cid, best_key
