"""Mainline stage state machine (5.2 Table D: D1-D7) and pending-problem D6 dispatch."""

from __future__ import annotations

from typing import Any

from ..config_schema import CONFIG_LOCATION_HINT
from ..forge import format_fq_key
from ..schema import is_fix_batch_unit, is_valid_mainline_targets
from .actions import (
    _ask_action,
    _auto_confirm_action,
    _bell_action,
    _close_record_action,
    _open_unit_action,
)
from .lifecycle import (
    _stage4_needs_fix_or_retest,
    _unresolved_reconcile_bell,
    check_d1_completion_conditions,
    check_mainline_landing_status,
    current_stage_obj,
    is_mainline_confirm_valid,
    latest_valid_mainline_ask,
    latest_valid_mainline_confirm,
    mainline_targets_drifted,
    mainline_conflict,
    next_mainline_ask_key,
    pending_conflict_choice,
    requires_mainline_landing,
)
from .policies import (
    _conflict_repair_confirm,
    _has_fix_batch_done_after,
    _valid_merge_confirm_for_attempt,
    is_unit_done,
)
from .state import (
    CLOSE_CHOICES,
    ENTRY_ASK_RE,
    FoldedIssue,
    _entry_stage_group,
    _pid_sort_key,
    is_confirm_node_off,
    max_fix_batch_num,
    plan_gate_value,
    plan_has_stage3_or_later,
    stage_entry_spec,
)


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
    has_stage5 = "5" in plan_stage_ids

    st_obj = current_stage_obj(folded)
    att5 = folded.effective_latest_attempt("5")
    added_four_during_repair = (
        st_obj is not None and st_obj["id"] == "4" and not folded.effective_latest_attempt("4")
        and att5 is not None and _conflict_repair_confirm(folded, att5) is not None
    )
    if not has_stage4 or added_four_during_repair:
        for uid in sorted(folded.unit_attempts.keys()):
            if is_fix_batch_unit(uid) and folded.effective_latest_attempt(uid) is not None and not is_unit_done(folded, uid):
                return actions, waiting
        if folded.pending_problems():
            a_d6, w_d6, handled = _dispatch_pending_problems_d6(folded, config, spawned_ruling_units, ask_unit="", ask_attempt=None)
            if handled:
                return a_d6, w_d6

    conflict = (mainline_conflict(folded) if st_obj is None or st_obj["id"] == "5"
                else pending_conflict_choice(folded))
    if conflict:
        stage, source, repo, key = conflict
        if key not in folded.asks:
            actions.append(_ask_action(
                folded, key, stage, source.attempt, "主干合并冲突",
                ["转入3.修解冲突", "改计划", "收尾（暂停）", "收尾（放弃）"],
                "转入3.修解冲突", refs=[source.receipt["key"]], repo=repo,
                summary=f"{repo} 的需求基线与主干冲突，建议转入 3.修 解冲突后复测。",
            ))
        elif not (answer := folded.confirms_by_ask.get(key)):
            waiting.append({"issue": ref, "unit": stage, "on": "用户", "ref": format_fq_key(ref, key), "ask": key})
        elif answer.get("choice") in CLOSE_CHOICES:
            result = "暂停" if answer["choice"] == "收尾（暂停）" else "放弃"
            actions.append(_close_record_action(folded, result, "主干合并冲突，用户选择收尾", refs=[answer["key"]]))
        else:
            waiting.append({"issue": ref, "unit": stage, "on": "搭档", "ref": format_fq_key(ref, answer["key"]),
                            "why": "主干合并冲突，等待搭档更新路线"})
        return actions, waiting

    # D1: 路线里的阶段全部做完（统一复用 check_d1_completion_conditions，含主线会话与可信 H6 校验）
    if st_obj is None:
        if plan_has_stage3_or_later(folded.plan):
            rec_bell = _unresolved_reconcile_bell(folded)
            if rec_bell is not None:
                waiting.append({"issue": ref, "on": "搭档", "ref": format_fq_key(ref, rec_bell["key"]), "why": "本机写入日志对账不符，已敲搭档"})
                return actions, waiting

            # B07 guard: regardless of whether stage 4 is in plan, never advance to mainline confirm or close
            # while any fix batch is unfinished or any pending problems remain unresolved.
            for uid in sorted(folded.unit_attempts.keys()):
                if is_fix_batch_unit(uid) and folded.effective_latest_attempt(uid) is not None and not is_unit_done(folded, uid):
                    return actions, waiting
            if folded.pending_problems():
                a_d6, w_d6, handled = _dispatch_pending_problems_d6(
                    folded, config, spawned_ruling_units, ask_unit="", ask_attempt=None
                )
                if handled:
                    return a_d6, w_d6

            # D4.2: No-stage-5 `mainline_merge: true` 7-path closed loop
            if not has_stage5 and folded.plan is not None and folded.plan.get("mainline_merge") is True:
                latest_ml_ask = latest_valid_mainline_ask(folded)
                live_targets_raw = folded.issue.get("mainline_targets")
                live_targets = live_targets_raw if is_valid_mainline_targets(live_targets_raw) else None
                plan_ver = int(folded.plan.get("version") or 1)
                landed, landed_why = check_mainline_landing_status(folded)

                # Path 1 / Path 5 / Path 6: Emit fresh mainline ask when none exists after cutoff or targets drifted.
                if latest_ml_ask is None or mainline_targets_drifted(folded, latest_ml_ask):
                    ms = folded.issue.get("mainline_status")
                    snapshot_required = isinstance(ms, dict) and ms.get("legacy_exempt") is not True and not landed
                    if snapshot_required and live_targets is None:
                        waiting.append(
                            {
                                "issue": ref,
                                "on": "搭档",
                                "ref": format_fq_key(ref, folded.plan["key"]),
                                "why": (
                                    f"无法获取完整主干合并目标快照（{landed_why or '基线分支或默认分支读取失败'}），"
                                    "请排查远端仓库状态后重试"
                                ),
                            }
                        )
                        return actions, waiting
                    ml_ask_key = next_mainline_ask_key(folded, route="mainline", plan_version=plan_ver)
                    ml_refs = [folded.plan["key"]]
                    if latest_ml_ask is not None and latest_ml_ask["key"] not in ml_refs:
                        ml_refs.append(latest_ml_ask["key"])
                    ml_summary = (
                        "路线阶段已全部完成，请确认「合并主分支」：可选 ① 同意（默认人工合入主分支）或 ② 同意并授权 Loop 按当前快照受控代合"
                        f"（确认需 delegate_merge: true，目标仓需 allow_mainline_merge: true）。{CONFIG_LOCATION_HINT}"
                        if live_targets is not None
                        else "路线阶段已全部完成，请确认「合并主分支」"
                    )
                    actions.append(
                        _ask_action(
                            folded,
                            ask_key=ml_ask_key,
                            unit_id="",
                            attempt=None,
                            topic="合并主分支",
                            options=[],
                            recommendation="同意",
                            refs=ml_refs,
                            summary=ml_summary,
                            targets=live_targets,
                        )
                    )
                    return actions, waiting

                ask_key = str(latest_ml_ask["key"])
                ask_cid = folded.comment_id_by_key.get(ask_key, -1)
                conf = folded.confirms_by_ask.get(ask_key)
                conf_cid = folded.comment_id_by_key.get(conf["key"], -1) if isinstance(conf, dict) else -1

                # Path 2: Waiting for user response
                if conf is None or conf_cid <= ask_cid:
                    waiting.append(
                        {
                            "issue": ref,
                            "on": "用户",
                            "ref": format_fq_key(ref, ask_key),
                            "ask": ask_key,
                        }
                    )
                    return actions, waiting

                # Path 3: Rejected without attached problems (or non-valid approval) -> wait on partner / loop reask
                if not is_mainline_confirm_valid(folded, conf):
                    waiting.append(
                        {
                            "issue": ref,
                            "on": "搭档",
                            "ref": format_fq_key(ref, ask_key),
                            "why": (
                                f"主干合并确认 {ask_key} 被拒绝且未附待修问题，等搭档补充问题、改路线或用 loop reask 重问"
                                if conf.get("decision") == "拒绝"
                                else f"主干合并确认 {ask_key} 未获有效用户同意，等搭档处理或用 loop reask 重问"
                            ),
                        }
                    )
                    return actions, waiting

                # Path 7: Approved -> wait on partner until remote default branch landing is verified
                if not landed:
                    waiting.append(
                        {
                            "issue": ref,
                            "on": "搭档",
                            "ref": format_fq_key(ref, conf["key"]),
                            "why": f"用户已同意合并主分支，等待远端默认分支真实合入落盘（{landed_why}）",
                        }
                    )
                    return actions, waiting

            d1_errs = check_d1_completion_conditions(folded, host_sessions)
            if not d1_errs:
                actions.append(_close_record_action(folded, "完成", "路线里的阶段全部做完"))
            elif requires_mainline_landing(folded):
                landed, why = check_mainline_landing_status(folded)
                accepted = latest_valid_mainline_confirm(folded)
                if not landed and accepted is not None:
                    waiting.append(
                        {
                            "issue": ref,
                            "on": "搭档",
                            "ref": format_fq_key(ref, accepted[1]["key"]),
                            "why": f"用户已同意合并主分支，等待远端默认分支真实合入落盘（{why}）",
                        }
                    )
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

        for uid in sorted(folded.unit_attempts.keys()):
            if is_fix_batch_unit(uid) and folded.effective_latest_attempt(uid) is not None and not is_unit_done(folded, uid):
                return actions, waiting

        sorted_pids = sorted(folded.problems.keys(), key=_pid_sort_key)

        r4_order = folded.record_order(att.receipt["key"])
        fix_done_after = _has_fix_batch_done_after(folded, r4_order)

        if not fix_done_after:
            a_d6, w_d6, handled = _dispatch_pending_problems_d6(
                folded, config, spawned_ruling_units, ask_unit="4", ask_attempt=att.attempt
            )
            if handled:
                return a_d6, w_d6

        triage_changed_after = any(p.last_triage_change_order > r4_order for p in folded.problems.values())

        if fix_done_after or triage_changed_after:
            next_att = folded.max_attempt_num("4") + 1
            retest_refs = [att.receipt["key"]] + [
                folded.problems[pid].latest_record["key"] for pid in sorted_pids
            ]
            for uid in folded.unit_attempts:
                if is_fix_batch_unit(uid) and (fix := folded.effective_latest_attempt(uid)):
                    confirm = _valid_merge_confirm_for_attempt(folded, uid, fix, folded.plan)
                    if confirm and folded.record_order(confirm["key"]) > r4_order:
                        retest_refs.append(confirm["key"])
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

    # D3: 第一个交付单元（占位 3 或 3.1），先校验设计记录完整再进入 D2「确认开工」与入口卡点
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
                        message=f"进入阶段交付前设计缺失必填项：{missing_list}，请先询问用户「自己补还是让 Loop 补」，补齐后记新版 design",
                    )
                )
            return actions, waiting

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
