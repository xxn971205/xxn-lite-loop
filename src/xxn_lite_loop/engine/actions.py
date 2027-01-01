"""Action constructors, D6 problem dispatch, mainline evaluation, and readiness helpers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..config_schema import ConcurrencyPreferences, resolve_runtime_model_slot
from ..design_validate import validate_design_doc
from ..forge import format_fq_key
from ..messages import render_bell_message
from ..schema import ValidationError, is_delivery_substage, is_fix_batch_unit, unit_to_session_role
from .derived import DerivedIssueState, derive_issue_state, reusable_verification_sources, verification_baseline
from .state import (
    FoldedIssue,
    UnitAttempt,
    resolve_expected_base_branch,
    all_running_briefs,
    all_unstopped_briefs,
    compute_branch_lineage,
    default_work_branch,
    is_mainline_unit,
    is_merge_unit,
    is_stage_unit,
    resolve_brief_repos,
    session_title,
    stage_to_label,
)
from .policies import (
    _host_running_briefs_for_issue,
    _session_waiting_item,
)

def _batch_problems_for_unit(
    folded: FoldedIssue, unit_id: str, problems_override: list[str] | None = None,
    *, derived: DerivedIssueState | None = None,
) -> list[str]:
    if problems_override:
        return list(problems_override)
    derived = derived or derive_issue_state(folded)
    return list(derived.unit(unit_id).batch_pids or derived.problems.todo_pids)


def _batch_target_repo(folded: FoldedIssue, pids: list[str] | None) -> str | None:
    target = None
    for pid in pids or []:
        problem = folded.problem(pid)
        if not problem or not problem.repo or (target and problem.repo != target):
            return None
        target = problem.repo
    return target


def _unit_task_and_done_when(
    folded: FoldedIssue,
    unit_id: str,
    problems_override: list[str] | None = None,
    *, derived: DerivedIssueState | None = None,
) -> tuple[str, list[Any], str]:
    """Return (task, done_when, stage_name) for any of the 5 unit types (5.2 工作单元表, R4)."""
    if folded.plan:
        for st in folded.plan["stages"]:
            if st["id"] == unit_id:
                dw = list(st.get("done_when") or [])
                if unit_id == "4":
                    ids = validate_design_doc(folded.issue.get("body") or "").te_ids
                    snapshot = derived or derive_issue_state(folded)
                    sources = reusable_verification_sources(folded, snapshot, ids)
                    baseline = verification_baseline(folded, snapshot) if ids else ""
                    by_id = {c.get("id"): i for i, c in enumerate(dw) if isinstance(c, dict)}
                    for te in ids:
                        check = {"id": te, "verify_from": sources.get(te, "")}
                        if baseline != "":
                            check["verify_at"] = baseline
                        if te in by_id:
                            index = by_id[te]
                            dw[index] = {**dw[index], **check}
                        else:
                            dw.append(check)
                return (
                    str(st.get("task") or ""),
                    dw,
                    str(st.get("name") or ""),
                )
    if is_fix_batch_unit(unit_id):
        batch_tag = unit_id.split("3.修-", 1)[1]
        pids = _batch_problems_for_unit(folded, unit_id, problems_override, derived=derived)
        parts = []
        for pid in pids:
            prob = folded.problem(pid)
            if prob and prob.smoke_repro:
                repro_note = f"（仅跑最小冒烟：{prob.smoke_repro}）"
            else:
                repro_note = f"（复现：{prob.repro}）" if prob and prob.repro else ""
            parts.append(f"{pid}{repro_note}")
        list_str = "、".join(parts) if parts else "本批待修问题"
        checks: list[Any] = ["PR 已建且完成本地快检与非作者独立实证", "相关测试期望通过"]
        if any(st["id"] == "4" for st in (folded.plan or {}).get("stages", [])):
            ids = validate_design_doc(folded.issue.get("body") or "").te_ids
            if ids:
                checks.append({"id": "impact", "impact_ids": ids})
        return (
            f"一次修完本批清单里的全部问题，一个 PR：{list_str}",
            checks,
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


_STAGE_SUBSTAGE_MODEL_MAP: dict[str, str] = {
    "1": "intake",
    "2": "planning",
    "3": "delivery",
    "4": "verification",
    "5": "release",
}
_NON_STAGE_ROLE_MODEL_MAP: dict[str, str] = {
    "修复": "fix",
    "裁决": "ruling",
    "跟进": "follow",
    "复盘": "retro",
}


def _stage_substage_model_key(unit_id: Any) -> str | None:
    if not isinstance(unit_id, str):
        return None
    mapped = _STAGE_SUBSTAGE_MODEL_MAP.get(unit_id)
    if mapped is not None:
        return mapped
    if is_delivery_substage(unit_id):
        return "delivery"
    return None


def _model_spec_for_role(
    config: Mapping[str, Any],
    role: str,
    unit_id: str | None = None,
) -> tuple[str | None, list[dict[str, str]] | None]:
    models = config.get("models")
    if not isinstance(models, Mapping) or not models:
        return None, None
    if role == "阶段":
        sub_key = _stage_substage_model_key(unit_id)
        if sub_key is not None:
            sub_model, sub_candidates = resolve_runtime_model_slot(models.get(sub_key))
            if sub_model is not None:
                return sub_model, sub_candidates
        return resolve_runtime_model_slot(models.get("stage"))
    key = _NON_STAGE_ROLE_MODEL_MAP.get(role)
    if key is None:
        return None, None
    return resolve_runtime_model_slot(models.get(key))


def _model_for_role(config: Mapping[str, Any], role: str, unit_id: str | None = None) -> str | None:
    primary, _ = _model_spec_for_role(config, role, unit_id=unit_id)
    return primary


def _open_unit_action(
    folded: FoldedIssue,
    config: dict[str, Any],
    unit_id: str,
    attempt: int,
    refs: list[str] | None = None,
    reason_label: str = "",
    note: str = "",
    problems: list[str] | None = None,
    *, derived: DerivedIssueState | None = None,
) -> dict[str, Any]:
    ref = folded.ref
    role = unit_to_session_role(unit_id)
    batch_problems = _batch_problems_for_unit(folded, unit_id, problems, derived=derived) if is_fix_batch_unit(unit_id) else None
    _, done_when, st_name = _unit_task_and_done_when(folded, unit_id, problems_override=batch_problems, derived=derived)
    brief_repos = resolve_brief_repos(folded)
    title = session_title(folded.issue["title"], unit_id, attempt, stage_name=st_name, reason_label=reason_label)
    brief_key = f"brief:{unit_id}#{attempt}"
    fq_brief = format_fq_key(ref, brief_key)
    action_key = f"open:{ref}:{unit_id}#{attempt}"
    workspace_mode = "worktree" if is_merge_unit(unit_id) else "light"
    default_then = (
        "用 record 打印的简报全文开一个顶层会话，标题如上；会话先在参与仓执行简报中的认领命令再干活"
        if workspace_mode == "worktree"
        else "用 record 打印的简报全文开一个顶层会话，标题如上；非代码单元走轻量认领（workspace_mode=light），直接执行简报中的认领命令，禁止自造多余 worktree 或干活分支"
    )
    primary_model, model_candidates = _model_spec_for_role(config, role, unit_id=unit_id)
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
        "repos": brief_repos,
        "workspace_mode": workspace_mode,
        "claim_command": f"loop claim --brief {fq_brief}",
        "model": primary_model,
        "record": f"loop brief --action {action_key}",
        "then": note or default_then,
    }
    if unit_id == "跟进":
        toggle = folded.latest_follow_toggle() or {}
        act["follow_mode"] = toggle.get("mode", "native")
        if toggle.get("key") and toggle["key"] not in act["refs"]:
            act["refs"].append(toggle["key"])
        if act["follow_mode"] == "external":
            act["then"] = "仅原样投递外部宿主，按简报全键查重。投递未知时通知搭档，禁止启动原生跟进"
    if model_candidates is not None:
        act["model_candidates"] = model_candidates
    lineage_round, _, _ = compute_branch_lineage(folded, unit_id, attempt)
    branch = default_work_branch(folded.issue, unit_id, lineage_round)
    if branch:
        act["branch"] = branch
    if is_merge_unit(unit_id):
        act["baseline_branch"] = resolve_expected_base_branch(folded.issue)
    if batch_problems is not None:
        act["problems"] = list(batch_problems)
        if target_repo := _batch_target_repo(folded, batch_problems):
            act["repo"] = target_repo
            act["repos"] = [target_repo]
    return act


def mainline_routes(folded: FoldedIssue, repos: list[str]) -> str:
    if not (folded.plan or {}).get("repo_tracks"):
        return ""
    baseline = resolve_expected_base_branch(folded.issue)
    targets = folded.issue.get("mainline_targets") or {}
    routes = []
    for repo in repos:
        binding = folded.repo_track(repo)
        default = targets.get(repo, {}).get("base_branch") or "默认分支"
        start = binding.get("base_branch", default)
        end = binding.get("release_branch", default)
        routes.append(f"{repo}：{start} -> {baseline} -> {end}")
    return "；".join(routes)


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
    targets: dict[str, dict[str, str]] | None = None,
    repo: str | None = None,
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
        "options": [] if targets is not None else list(options),
        "recommendation": recommendation,
        "refs": list(refs or []),
        "summary": summary or topic,
        "record": f"loop record ask --action {action_key}",
        "then": f"记待您确认（{topic}）后敲搭档：{_format_bell_text(folded.issue['title'], unit_id, f'待您确认（{topic}）')}",
    }
    if repo is not None:
        act["repo"] = repo
    if pr is not None:
        act["pr"] = pr
    if head is not None:
        act["head"] = head
    if targets is not None:
        if routes := mainline_routes(folded, list(targets)):
            act["summary"] += "\n" + routes
        act["targets"] = {str(repo): dict(spec) for repo, spec in targets.items()}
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
        "answer": "按当前路线自动通过（该确认节点已关闭）",
        "refs": list(refs),
        "topic": topic,
        "record": f"loop record confirm --action {action_key}",
        "then": f"路线中确认节点「{topic}」已关闭，按当前路线自动通过",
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
        **({"follow_mode": att.brief.get("follow_mode", "native")} if unit_id == "跟进" else {}),
        "issue": ref,
        "unit": unit_id,
        "stage": unit_id,
        "attempt": att.attempt,
        "brief_key": fq_brief,
        "local_brief_key": bkey,
        "fq_brief_key": fq_brief,
        "title": att.brief.get("title") or session_title(folded.issue.get("title", ""), unit_id, att.attempt),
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
    """Emit `结束会话` action unless this attempt has an active `stop-fail` bell awaiting partner.

    Stop-fail waiting entries are emitted once by `_ensure_running_sessions_in_waiting` so
    global and unit-level checks never duplicate entries for the same brief.
    """
    del waiting
    if att.stop_fail_bell is not None and att.stopped is None:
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
        "follow_mode": (folded.latest_follow_toggle() or {}).get("mode", "native"),
        "issue": ref,
        "group": group,
        "refs": [follow_brief_key] + ([folded.close["key"]] if folded.close else []),
        "record": f"loop record follow --action {action_key}",
        "then": "记跟进“停”记录",
    }


def _format_bell_text(issue_title: str, unit_id: str, event: str, url: str = "<记录链接>") -> str:
    return render_bell_message(issue_title, unit_id, event, url=url)


def _ensure_running_sessions_in_waiting(
    folded: FoldedIssue,
    waiting: list[dict[str, Any]],
    host_sessions: dict[str, Any] | None = None,
) -> None:
    """I4 & R5-H3: Ensure EVERY active working session (and any active stop-fail bell) is reflected once in `waiting`."""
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


def parse_concurrency_limits(config: dict[str, Any]) -> ConcurrencyPreferences:
    total = parse_session_limit(config, "max_mainline_sessions")
    follow = parse_session_limit(config, "max_follow_sessions")
    group = parse_session_limit(config, "max_group_mainline_sessions")
    if total is not None and group is not None and group > total:
        raise ValidationError(
            f"单工程组或单仓上限 max_group_mainline_sessions={group} "
            f"不能大于全机主线上限 max_mainline_sessions={total}"
        )
    return ConcurrencyPreferences(total, follow, group)


def has_any_session_limit(config: dict[str, Any]) -> bool:
    return any(parse_concurrency_limits(config).to_dict().values())


def _open_action_readiness(
    folded: FoldedIssue, act: dict[str, Any], *, derived: DerivedIssueState | None = None,
) -> tuple[int, str]:
    """R5-R10: Compute (readiness_comment_id, real_trigger_record_key) for FIFO ordering of `开会话` actions."""
    derived = derived or derive_issue_state(folded)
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
            conf = derived.confirmations.answers_by_ask.get(rk)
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
    for key in derived.unit(unit_id).prior_keys:
        _add_key(key)

    def _add_completion(uid: str, att: UnitAttempt) -> None:
        if att.stopped:
            _add_key(att.stopped["key"])
        for ask_key in att.asks:
            if conf := derived.confirmations.answers_by_ask.get(ask_key):
                _add_key(conf["key"])
        for conf in (*att.auto_confirms.values(), *att.merge_auto_confirms.values()):
            _add_key(conf["key"])
        merged = folded.merged_prs.get(f"{uid}#{att.attempt}")
        if merged and merged.get("after_comment_id") is not None:
            extra_cids.append(int(merged["after_comment_id"]))

    if unit_id in {"4", "5"}:
        for uid in derived.units:
            if is_fix_batch_unit(uid):
                for att in folded.effective_attempts(uid):
                    _add_completion(uid, att)

    # Entry confirms & auto-confirms for this stage, plus previous stage completion/stopped/merged_prs
    if is_stage_unit(unit_id):
        for _, ask in derived.confirmations.entry_asks_by_stage.get(unit_id, ()):
            if conf := derived.confirmations.answers_by_ask.get(ask["key"]):
                _add_key(conf["key"])
        for key in derived.confirmations.auto_entry_keys:
            _add_key(key)
        if folded.plan:
            prev_st_id: str | None = None
            for st in folded.plan.get("stages") or []:
                if st["id"] == unit_id:
                    break
                prev_st_id = st["id"]
            if prev_st_id:
                p_att = derived.unit(prev_st_id).latest_attempt
                if p_att:
                    _add_completion(prev_st_id, p_att)
                    if p_att.receipt:
                        _add_key(p_att.receipt["key"])

    _add_key(derived.history.design_confirm_key)

    if not real_candidates:
        _add_key(derived.history.last_key)

    if real_candidates:
        best_cid, best_key = max(real_candidates, key=lambda x: x[0])
    else:
        best_cid, best_key = (0, folded.intake["key"] if folded.intake else "intake")

    ready_cid = max([best_cid] + extra_cids)
    return ready_cid, best_key
