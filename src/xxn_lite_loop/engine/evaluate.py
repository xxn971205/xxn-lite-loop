"""Issue-level and multi-issue scheduler evaluation (`evaluate_issue`, `loop_next`)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
import hashlib
from typing import Any

from ..config_schema import ConcurrencyPreferences, resolve_issue_owner
from ..body_hash import issue_body_matches_hash, issue_body_sha256
from ..schema import CorruptedRecord
from ..repo_scope import QuotaBucket, RepoScope, resolve_quota_buckets
from ..forge import format_fq_key, issue_assignees

from .derived import DerivedIssueState, derive_issue_state
from .state import (
    FoldedIssue,
    UnitAttempt,
    _latest_ruling_for_parent,
    _ruling_unit_parent,
    is_confirm_node_off,
    is_delivered_unstopped,
    is_inflight_delivered,
    is_mainline_unit,
    is_retro_on,
    collect_merge_evidence_errors,
)
from .policies import (
    _host_contradictions_for_issue,
    _host_running_briefs_for_issue,
)
from .lifecycle import (
    _follow_needs_stop_record,
    _follow_needs_stop_session,
    _has_active_stop_fail,
    _is_retro_ended,
    _non_current_running_stop_reason,
    _unresolved_reconcile_bell,
)
from .actions import (
    _apply_i8_mainline_gate,
    _ask_action,
    _auto_confirm_action,
    _bell_action,
    _close_step_action,
    _emit_or_wait_stop,
    _ensure_running_sessions_in_waiting,
    _follow_stop_record_action,
    _open_action_readiness,
    _open_unit_action,
    parse_concurrency_limits,
)
from .mainline import _evaluate_mainline
from .unit_eval import _collect_ruling_units_for_stage, _evaluate_unit
from .fold import fold_issue, resolve_issue_participating_repos

def _append_inflight_delivered_wait(
    waiting: list[dict[str, Any]], ref: str, unit_id: str, att: UnitAttempt
) -> None:
    assert att.brief is not None
    bkey = att.brief["key"]
    waiting.append(
        {
            "issue": ref,
            "unit": unit_id,
            "attempt": att.attempt,
            "on": "会话",
            "ref": format_fq_key(ref, bkey),
            "brief": bkey,
            "why": "回执在途待确认或补账",
        }
    )


def _stop_all_unstopped_first(
    folded: FoldedIssue, derived: DerivedIssueState, reason: str, trigger_refs: list[str],
    actions: list[dict[str, Any]], waiting: list[dict[str, Any]], host_sessions: dict[str, Any] | None,
) -> bool:
    """I4 & D2=A: Stop all unstopped sessions one by one (or wait if all remaining have stop-fail)."""
    unstopped = derived.unstopped_briefs
    if not unstopped:
        return False
    for unit_id, att in unstopped:
        if att.stop_fail_bell is None:
            _emit_or_wait_stop(
                folded, unit_id, att, reason=reason, trigger_refs=trigger_refs, actions=actions, waiting=waiting
            )
            _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
            return True
    _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
    return True


def active_pending_ruling_replan_asks(folded: FoldedIssue) -> list[str]:
    derived = derive_issue_state(folded)
    candidates = {
        ask_key: format_fq_key(folded.ref, answer["key"])
        for ask_key, answer in derived.confirmations.answers_by_ask.items()
        if ask_key.startswith("ask:待您裁决:")
        and answer.get("choice") in {"改计划", "回需求规划"}
        and folded.plan_referencing_ask(ask_key) is None
    }
    if not candidates:
        return []
    _, waiting = evaluate_issue(folded, {}, derived=derived)
    partner_refs = {item.get("ref") for item in waiting if item.get("on") == "搭档"}
    return [ask for ask, confirm_ref in candidates.items() if confirm_ref in partner_refs]


def evaluate_issue(
    folded: FoldedIssue,
    config: dict[str, Any],
    host_sessions: dict[str, Any] | None = None,
    *,
    takeover_pending: bool = False,
    derived: DerivedIssueState | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Evaluate a single issue strictly following 5.2 Table A (A1–A9) & Invariants I1–I8 & R5 rules."""
    ref = folded.ref
    actions: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []

    derived = derived or derive_issue_state(folded, host_sessions=host_sessions)
    lifecycle = derived.lifecycle

    # Ruling D1.1: 除「已结束」外，takeover_pending 高于一切（包括坏记录、外部关单、正文摘要不符和宿主矛盾）
    if lifecycle != "已结束" and (takeover_pending or getattr(folded, "takeover_pending", False)):
        intake_key = folded.intake["key"] if isinstance(folded.intake, dict) and folded.intake.get("key") else "intake"
        why_parts = [
            f"本机写入日志无该单记录（待接管），请确认旧机已停止写入并由搭档执行 `loop sync --adopt-log --issue {ref}`"
            "（或从旧机 write-log.jsonl 整体拷入该需求的全部条目）"
        ]
        if folded.corrupted:
            why_parts.append(
                f"；存在 {len(folded.corrupted)} 条未作废坏记录（首条评论 #{folded.corrupted[0].comment_id}，"
                "须先处理才能接管，接管命令会给出办法）"
            )
        anomalies: list[str] = []
        if lifecycle == "被外部关闭":
            anomalies.append("issue 已被外部关闭")
        if folded.design is not None:
            raw_body = str(folded.issue.get("body") or "")
            if not issue_body_matches_hash(raw_body, folded.design.get("hash")):
                anomalies.append(
                    f"正文摘要（{issue_body_sha256(raw_body)[:12]}）与设计记录（{folded.design.get('hash')}）不符"
                )
        contradictions = _host_contradictions_for_issue(folded, host_sessions)
        if contradictions:
            anomalies.append(f"宿主状态矛盾（{contradictions[0][2]}）")
        if folded.intake is None:
            anomalies.append("缺少有效 intake（接管后再由搭档补录）")
        if anomalies:
            why_parts.append("；检测到异常（接管后再处理）：" + "；".join(anomalies))
        waiting.append(
            {
                "issue": ref,
                "on": "搭档",
                "ref": format_fq_key(ref, intake_key),
                "why": "".join(why_parts),
            }
        )
        return actions, waiting

    if folded.intake is None:
        return actions, waiting

    # A1: 有没被作废的坏记录；I4 先逐个结束所有未 stopped 会话，全部结束后再记门铃敲搭档
    if folded.corrupted:
        first_bad = folded.corrupted[0]
        if _stop_all_unstopped_first(
            folded, derived, f"发现坏记录（评论 #{first_bad.comment_id}），需求暂停，结束会话", [], actions, waiting, host_sessions
        ):
            return actions, waiting
        act_key = f"corrupt:{ref}:{first_bad.comment_id}"
        if folded.has_bell_for(act_key):
            waiting.append({
                "issue": ref, "on": "搭档", "ref": format_fq_key(ref, f"bell:{act_key}"),
                "why": f"评论 #{first_bad.comment_id} 损坏，等搭档经用户确认后作废",
            })
        else:
            actions.append(_bell_action(
                folded, action_key=act_key, to="搭档", unit_id="", refs=[],
                message=f"评论 #{first_bad.comment_id} 坏记录（{first_bad.error}），请经用户确认后用 loop void 作废",
            ))
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    # A6: 已结束 -> 无
    if lifecycle == "已结束":
        return actions, waiting

    # A2: 被外部关闭；I4 先逐个结束所有未 stopped 会话，全部结束后再记“对账不符”门铃敲搭档
    if lifecycle == "被外部关闭":
        closed_at = folded.issue.get("closed_at") or "unknown"
        if _stop_all_unstopped_first(
            folded, derived, "需求已被外部关闭（对账不符），结束会话", [], actions, waiting, host_sessions
        ):
            return actions, waiting
        act_key = f"external-close:{ref}:{closed_at}"
        if folded.has_bell_for(act_key):
            waiting.append(
                {
                    "issue": ref,
                    "on": "搭档",
                    "ref": format_fq_key(ref, f"bell:{act_key}"),
                    "why": "issue 被外部关闭（对账不符），等搭档重开 issue 或补记收尾",
                }
            )
        else:
            actions.append(
                _bell_action(
                    folded,
                    action_key=act_key,
                    to="搭档",
                    unit_id="",
                    refs=[],
                    message="对账不符：issue 已被外部关闭但无收尾记录，请重开 issue 或补记收尾",
                )
            )
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    # R5-S2: 宿主状态与 Git 记录矛盾 -> 立即暂停推进，发 host-contradict 门铃敲搭档并 waiting(on="搭档")
    contradictions = _host_contradictions_for_issue(folded, host_sessions)
    if contradictions:
        c_u, c_a, c_msg = contradictions[0]
        act_key = f"host-contradict:{ref}:{c_u}#{c_a}"
        bkey = f"brief:{c_u}#{c_a}"
        if folded.has_bell_for(act_key):
            waiting.append(
                {
                    "issue": ref,
                    "unit": c_u,
                    "attempt": c_a,
                    "on": "搭档",
                    "ref": format_fq_key(ref, f"bell:{act_key}"),
                    "why": f"宿主状态与 Git 记录矛盾：{c_msg}",
                }
            )
        else:
            actions.append(
                _bell_action(
                    folded,
                    action_key=act_key,
                    to="搭档",
                    unit_id=c_u,
                    attempt=c_a,
                    refs=[bkey] if folded.record(bkey) is not None else [],
                    message=f"宿主状态与 Git 记录矛盾：{c_msg}，已暂停推进，请搭档排查处理",
                )
            )
        return actions, waiting

    # R5-S2, R5-R7 & D2=A: 未作废的对账不符巡检发现或对账不符门铃 -> 先结束全部可停运行中会话，停妥后再敲/等搭档
    if folded.reconcile_patrols:
        latest_rp = folded.reconcile_patrols[-1]
        if _stop_all_unstopped_first(
            folded, derived, f"对账不符（{latest_rp['key']}），需求暂停，结束会话", [latest_rp["key"]], actions, waiting, host_sessions
        ):
            return actions, waiting
        act_key = f"reconcile-mismatch:{ref}:{latest_rp['key']}"
        if folded.has_bell_for(act_key):
            waiting.append({"issue": ref, "on": "搭档", "ref": format_fq_key(ref, f"bell:{act_key}"), "why": "巡检发现对账不符，已敲搭档"})
        else:
            actions.append(_bell_action(
                folded, action_key=act_key, to="搭档", unit_id="", refs=[latest_rp["key"]],
                message=f"对账不符（{latest_rp['key']}）：{latest_rp.get('evidence')}，已暂停推进，请搭档核查并在用户确认后作废异常记录",
            ))
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    rec_bell_top = _unresolved_reconcile_bell(folded)
    if rec_bell_top is not None:
        if _stop_all_unstopped_first(
            folded, derived, f"对账不符（{rec_bell_top['key']}），需求暂停，结束会话", [rec_bell_top["key"]], actions, waiting, host_sessions
        ):
            return actions, waiting
        waiting.append({"issue": ref, "on": "搭档", "ref": format_fq_key(ref, rec_bell_top["key"]), "why": "本机写入日志对账不符，已敲搭档"})
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    # B1: Unambiguous merge evidence required ("拿不准就停")
    merge_errs = folded.merge_evidence_errors or collect_merge_evidence_errors(folded)
    if merge_errs:
        first_err = merge_errs[0]
        err_ua = first_err["ua_key"]
        act_key = f"merge-evidence:{ref}:{err_ua}"
        if folded.has_bell_for(act_key):
            waiting.append(
                {
                    "issue": ref,
                    "unit": first_err.get("unit", ""),
                    "attempt": first_err.get("attempt"),
                    "on": "搭档",
                    "ref": format_fq_key(ref, f"bell:{act_key}"),
                    "why": f"合并证据异常（{first_err['reason']}），已敲搭档",
                }
            )
        else:
            bkey = f"brief:{err_ua}"
            actions.append(
                _bell_action(
                    folded,
                    action_key=act_key,
                    to="搭档",
                    unit_id=first_err.get("unit", ""),
                    attempt=first_err.get("attempt"),
                    refs=[bkey] if folded.record(bkey) is not None else [],
                    message=f"拿不准就停（{err_ua}）：{first_err['reason']}，已暂停推进，请搭档核查 PR 与合并证据后处理",
                )
            )
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    has_active_stop_fail = _has_active_stop_fail(folded)

    # A3: issue 的 assignee 不止本人一个 -> 记门铃敲搭档；其余照常（存在未解除 stop-fail 时暂停非停动作）
    assignees = issue_assignees(folded.issue)
    if len(assignees) > 1 and not has_active_stop_fail:
        act_key = f"multi-assignee:{ref}:{','.join(sorted(assignees))}"
        if not folded.has_bell_for(act_key):
            actions.append(
                _bell_action(
                    folded,
                    action_key=act_key,
                    to="搭档",
                    unit_id="",
                    refs=[],
                    message=f"对账提醒：issue 有多个负责人 {assignees}（第 40 条规定一个需求一个负责人）",
                )
            )

    # A4: 收尾中
    # ① 收尾前开出尚未 stopped 的会话（及复盘已结束尚未 stopped 的会话）：跟进先记 follow(停)，再逐个由调度结束会话并记 stopped
    # ② 关 issue
    # ③ retro 开着、复盘没结束、还没打 loop:待复盘 -> 打 loop:待复盘
    # ④ 还有会话没结束（Git 未 stopped 或宿主仍在运行）-> 等搭档和该会话
    # ⑤ 以上都满足 -> 去掉 loop:待复盘，打 loop:已结束
    if lifecycle == "收尾中":
        retro_ended = _is_retro_ended(folded)
        target_unstopped: list[tuple[str, UnitAttempt]] = []
        for unit_id, att in derived.unstopped_briefs:
            assert att.brief is not None
            if is_inflight_delivered(folded, unit_id, att):
                _append_inflight_delivered_wait(waiting, ref, unit_id, att)
                continue
            b_idx = folded.record_index.get(att.brief["key"], att.first_idx)
            if b_idx >= folded.close_index and is_retro_on(folded.plan) and not retro_ended:
                continue
            target_unstopped.append((unit_id, att))

        if target_unstopped:
            for unit_id, att in target_unstopped:
                assert att.brief is not None
                if unit_id == "跟进" and _follow_needs_stop_record(folded):
                    if has_active_stop_fail:
                        continue
                    toggle = folded.latest_follow_toggle()
                    grp = toggle.get("group", "") if toggle else ""
                    actions.append(_follow_stop_record_action(folded, grp, att.brief["key"]))
                    _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
                    return actions, waiting
                if att.stop_fail_bell is None:
                    c_key = folded.close["key"] if folded.close else "close"
                    if unit_id == "跟进":
                        toggle = folded.latest_follow_toggle()
                        t_refs = ([toggle["key"]] if toggle else []) + ([c_key] if folded.close else [])
                        reason = "需求已收尾，结束跟进会话"
                    elif is_delivered_unstopped(unit_id, att):
                        dkey = att.ruling["key"] if (unit_id.startswith("裁决:") and att.ruling) else (att.receipt["key"] if att.receipt else c_key)
                        t_refs = [dkey]
                        reason = "会话已交回，结束宿主会话完成收尾"
                    else:
                        t_refs = [c_key] if folded.close else []
                        reason = "需求已收尾，结束在跑会话"
                    _emit_or_wait_stop(
                        folded,
                        unit_id,
                        att,
                        reason=reason,
                        trigger_refs=t_refs,
                        actions=actions,
                        waiting=waiting,
                    )
                    _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
                    return actions, waiting
            # All target_unstopped sessions failed to stop -> wait on partner & sessions, block step ②/⑤
            _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
            return actions, waiting

        if has_active_stop_fail:
            _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
            return actions, waiting

        # Step ②: Close issue
        if folded.issue.get("state") != "closed":
            actions.append(_close_step_action(folded, "close_issue", "关闭需求 issue"))
            _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
            return actions, waiting

        # Step ③: If retro on & not ended & no loop:待复盘 -> add loop:待复盘
        labels = set(folded.issue.get("labels", []))
        if is_retro_on(folded.plan) and not retro_ended:
            if "loop:待复盘" not in labels:
                actions.append(
                    _close_step_action(folded, "label_retro", "给 issue 打上 loop:待复盘 标签", label_add="loop:待复盘")
                )
                _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
                return actions, waiting

        # Step ④: Still have sessions unstopped on Git OR running on host -> wait (I4)
        unstopped_now = derived.unstopped_briefs
        host_running = _host_running_briefs_for_issue(folded, host_sessions)
        if unstopped_now or host_running:
            _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
            present_refs = {w.get("ref") for w in waiting if w.get("on") in {"会话", "巡检"}}
            for fq_key, h_unit, h_att_n in host_running:
                if fq_key not in present_refs:
                    waiting.append(
                        {
                            "issue": ref,
                            "unit": h_unit,
                            "attempt": h_att_n,
                            "on": "会话",
                            "ref": fq_key,
                            "brief": f"brief:{h_unit}#{h_att_n}",
                            "why": "宿主上该会话仍在运行",
                        }
                    )
                    present_refs.add(fq_key)
            return actions, waiting

        # Step ⑤: All satisfied -> remove loop:待复盘 (if present), add loop:已结束
        actions.append(
            _close_step_action(
                folded,
                "label_done",
                "收尾与复盘步骤全部完成且所有会话已结束，去掉 loop:待复盘 并打上 loop:已结束",
                label_add="loop:已结束",
                label_remove="loop:待复盘" if "loop:待复盘" in labels else None,
            )
        )
        return actions, waiting

    # A5: 复盘中 -> 复盘单元按表 B、表 C（含超出授权和待您裁决）; I4 通用结束会话 + R5-H2 交回先结束 + I8 单主线会话
    if lifecycle == "复盘中":
        retro_stops: list[dict[str, Any]] = []
        has_stop_fail = False
        for unit_id, att in derived.unstopped_briefs:
            if is_inflight_delivered(folded, unit_id, att):
                _append_inflight_delivered_wait(waiting, ref, unit_id, att)
                continue
            if is_delivered_unstopped(unit_id, att):
                dkey = att.ruling["key"] if (unit_id.startswith("裁决:") and att.ruling) else (att.receipt["key"] if att.receipt else "")
                if not _emit_or_wait_stop(
                    folded,
                    unit_id,
                    att,
                    reason="会话已交回，先结束宿主会话再推进",
                    trigger_refs=[dkey] if dkey else [],
                    actions=retro_stops,
                    waiting=waiting,
                ):
                    has_stop_fail = True
                continue
            stop_info = _non_current_running_stop_reason(folded, unit_id, att, in_retro=True)
            if stop_info is not None:
                _, reason, s_refs = stop_info
                if not _emit_or_wait_stop(folded, unit_id, att, reason=reason, trigger_refs=s_refs, actions=retro_stops, waiting=waiting):
                    has_stop_fail = True
        if retro_stops:
            actions.extend(retro_stops)
            _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
            return actions, waiting
        if has_stop_fail or has_active_stop_fail:
            dummy_ru_retro: list[tuple[str, str]] = []
            for uid in sorted(derived.units):
                au, wu = _evaluate_unit(
                    folded, derived,
                    config,
                    uid,
                    paused=True,
                    spawned_ruling_units=dummy_ru_retro,
                    in_retro=True,
                    host_sessions=host_sessions,
                )
                actions.extend(a for a in au if a.get("type") == "结束会话")
                waiting.extend(wu)
            _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
            return actions, waiting

        spawned_ru: list[tuple[str, str]] = []
        a6, w6 = _evaluate_unit(
            folded, derived, config, "6", paused=False, spawned_ruling_units=spawned_ru, in_retro=True, host_sessions=host_sessions
        )
        actions.extend(a6)
        waiting.extend(w6)
        ru_seen: set[str] = set()
        for ru_id in _collect_ruling_units_for_stage(folded, derived, "6", spawned_ru):
            if ru_id in ru_seen:
                continue
            ru_seen.add(ru_id)
            ar, wr = _evaluate_unit(
                folded, derived, config, ru_id, paused=False, spawned_ruling_units=spawned_ru, in_retro=True, host_sessions=host_sessions
            )
            actions.extend(ar)
            waiting.extend(wr)
        actions = _apply_i8_mainline_gate(folded, actions, host_sessions=host_sessions)
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    # A8: 未开工或已停 -> 不开新会话、不发新 ask；照常处理全部强制结束会话（已交回/换新/失联/二次偏离/停跟/删阶段/redo）；waiting 等搭档开工 + 在跑会话
    if lifecycle == "未开工/已停":
        ref_key = folded.run["key"] if folded.run else (folded.intake["key"] if folded.intake else "intake")
        waiting.append(
            {
                "issue": ref,
                "on": "搭档",
                "ref": format_fq_key(ref, ref_key),
                "why": (
                    f"需求未开工或已停，等搭档开工（确认路线后由搭档执行 "
                    f"`loop record run --issue {ref} --file <含 state: on 的 JSON/YAML 文件> --json`，详见 `loop record --help`）"
                ),
            }
        )
        # First stop any delivered-unstopped or non-current (deleted stage / redo / superseded) unstopped sessions!
        paused_stops: list[dict[str, Any]] = []
        for unit_id, att in derived.unstopped_briefs:
            if is_inflight_delivered(folded, unit_id, att):
                _append_inflight_delivered_wait(waiting, ref, unit_id, att)
                continue
            if is_delivered_unstopped(unit_id, att):
                dkey = att.ruling["key"] if (unit_id.startswith("裁决:") and att.ruling) else (att.receipt["key"] if att.receipt else "")
                _emit_or_wait_stop(
                    folded,
                    unit_id,
                    att,
                    reason="会话已交回，先结束宿主会话",
                    trigger_refs=[dkey] if dkey else [],
                    actions=paused_stops,
                    waiting=waiting,
                )
                continue
            stop_info = _non_current_running_stop_reason(folded, unit_id, att, in_retro=False)
            if stop_info is not None:
                _, reason, s_refs = stop_info
                _emit_or_wait_stop(folded, unit_id, att, reason=reason, trigger_refs=s_refs, actions=paused_stops, waiting=waiting)
        if paused_stops:
            actions.extend(paused_stops)
            _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
            return actions, waiting

        dummy_ru: list[tuple[str, str]] = []
        for uid in sorted(derived.units):
            au, wu = _evaluate_unit(
                folded, derived, config, uid, paused=True, spawned_ruling_units=dummy_ru, host_sessions=host_sessions
            )
            actions.extend(au)
            waiting.extend(wu)
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    # A7: run 为 on，但没有有效路线 -> 记门铃敲搭档；waiting 等搭档
    if folded.plan is None:
        if has_active_stop_fail:
            _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
            return actions, waiting
        act_key = f"no-plan:{ref}:{folded.run['key'] if folded.run else 'run'}"
        if folded.has_bell_for(act_key):
            waiting.append(
                {
                    "issue": ref,
                    "on": "搭档",
                    "ref": format_fq_key(ref, f"bell:{act_key}"),
                    "why": "run=on 但尚未有有效路线，已敲搭档",
                }
            )
        else:
            actions.append(
                _bell_action(
                    folded,
                    action_key=act_key,
                    to="搭档",
                    unit_id="",
                    refs=[folded.run["key"]] if folded.run else [],
                    message="需求已开工（run=on）但尚未有有效路线（plan），请搭档补记路线",
                )
            )
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    # A9: 在跑
    # First (R5-H2 + I4 通用结束会话规则):
    # 1) 任何非跟进工作会话已交回执/裁决但尚未记 stopped -> 必须先结束会话（若有 stop-fail 则等搭档，严禁继续推进）
    # 2) 不再属于当前单元仍在跑的会话（含 R5-R11 旧设计会话）-> 先结束会话
    i4_stop_actions: list[dict[str, Any]] = []
    blocking_stop_fail = False
    for unit_id, att in derived.unstopped_briefs:
        if is_inflight_delivered(folded, unit_id, att):
            _append_inflight_delivered_wait(waiting, ref, unit_id, att)
            continue
        if is_delivered_unstopped(unit_id, att):
            dkey = att.ruling["key"] if (unit_id.startswith("裁决:") and att.ruling) else (att.receipt["key"] if att.receipt else "")
            if not _emit_or_wait_stop(
                folded,
                unit_id,
                att,
                reason="会话已交回，先结束宿主会话再推进",
                trigger_refs=[dkey] if dkey else [],
                actions=i4_stop_actions,
                waiting=waiting,
            ):
                blocking_stop_fail = True
            continue
        stop_info = _non_current_running_stop_reason(folded, unit_id, att, in_retro=False)
        if stop_info is not None:
            _, reason, s_refs = stop_info
            if not _emit_or_wait_stop(
                folded,
                unit_id,
                att,
                reason=reason,
                trigger_refs=s_refs,
                actions=i4_stop_actions,
                waiting=waiting,
            ):
                blocking_stop_fail = True
    if i4_stop_actions:
        actions.extend(i4_stop_actions)
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    # I4 & R5-S2: 存在未作废且尚未记 stopped 的 stop-fail 门铃时，暂停本需求一切推进动作，
    # 仅允许对本需求其他尚未失败的待停会话发出「结束会话」，严禁发出开会话（含跟进）/合并/确认/收尾等动作。
    if blocking_stop_fail or has_active_stop_fail:
        dummy_ru_sf: list[tuple[str, str]] = []
        for uid in sorted(derived.units):
            au, wu = _evaluate_unit(
                folded, derived,
                config,
                uid,
                paused=True,
                spawned_ruling_units=dummy_ru_sf,
                host_sessions=host_sessions,
            )
            actions.extend(a for a in au if a.get("type") == "结束会话")
            waiting.extend(wu)
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    # Second (R5-R11): 基准已建后新版设计改了 design_hash 或 te_hash -> 按开关发重新确认或自动确认，未通过前暂停推进
    reconf_nodes = derived.confirmations.design_reconfirm_nodes
    if reconf_nodes and folded.design is not None:
        dkey = folded.design["key"]
        for node in reconf_nodes:
            if is_confirm_node_off(folded.plan, node):
                auto_key = f"confirm:自动:{node}:{dkey}"
                if folded.record(auto_key) is None:
                    actions.append(
                        _auto_confirm_action(
                            folded,
                            confirm_key=auto_key,
                            unit_id="",
                            attempt=None,
                            refs=[dkey],
                            topic=node,
                        )
                    )
            else:
                ask_key = f"ask:{node}:{dkey}"
                if ask_key not in derived.confirmations.ask_keys:
                    actions.append(
                        _ask_action(
                            folded,
                            ask_key=ask_key,
                            unit_id="",
                            attempt=None,
                            topic=node,
                            options=[],
                            recommendation="同意",
                            refs=[dkey],
                            summary=f"设计已更新为 {dkey}，请重新确认「{node}」",
                        )
                    )
                else:
                    conf = derived.confirmations.answers_by_ask.get(ask_key)
                    if conf is None:
                        waiting.append(
                            {
                                "issue": ref,
                                "on": "用户",
                                "ref": format_fq_key(ref, ask_key),
                                "ask": ask_key,
                            }
                        )
                    elif conf.get("decision") == "拒绝":
                        waiting.append(
                            {
                                "issue": ref,
                                "on": "搭档",
                                "ref": format_fq_key(ref, conf["key"]),
                                "why": f"新版设计 {dkey} 的「{node}」确认被拒绝，等搭档修改并记新版 design",
                            }
                        )
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    spawned_ru = []

    # 1. Mainline (Table D)
    ad, wd = _evaluate_mainline(folded, derived, config, spawned_ru)
    actions.extend(ad)
    waiting.extend(wd)

    # 2. Active units list
    units_to_eval: list[str] = []
    seen_units: set[str] = set()

    def _add_unit(uid: str) -> None:
        if uid not in seen_units:
            seen_units.add(uid)
            units_to_eval.append(uid)

    plan_stage_ids = {str(s.get("id", "")) for s in (folded.plan.get("stages") or [])} if folded.plan else set()
    unfinished_fix_batches = derived.conflicts.active_fix_batches
    suppress_stage_for_nostage4_fix = ("4" not in plan_stage_ids) and (
        bool(derived.problems.pending) or bool(unfinished_fix_batches)
    )

    cur_st = derived.current_stage
    if cur_st is not None and not suppress_stage_for_nostage4_fix:
        _add_unit(cur_st["id"])

    for uid in unfinished_fix_batches:
        _add_unit(uid)

    latest_toggle = folded.latest_follow_toggle()
    if (latest_toggle and latest_toggle["action"] == "开始") or _follow_needs_stop_session(folded):
        _add_unit("跟进")
    else:
        # Also evaluate follow if its latest attempt has a ruling unit (e.g., 2nd lost -> 待您裁决 停跟)
        f_att = derived.unit("跟进").latest_attempt
        if f_att is not None and _latest_ruling_for_parent(folded, "跟进", f_att.attempt) is not None:
            _add_unit("跟进")

    for uid in list(units_to_eval):
        au, wu = _evaluate_unit(
            folded, derived, config, uid, paused=False, spawned_ruling_units=spawned_ru, host_sessions=host_sessions
        )
        actions.extend(au)
        waiting.extend(wu)

    # Collect all active (non-obsolete) ruling units to evaluate
    ruling_units_to_eval: list[str] = []
    seen_ru: set[str] = set()
    for uid in sorted(derived.units):
        if not uid.startswith("裁决:"):
            continue
        ru_att = derived.unit(uid).latest_attempt
        if ru_att is None:
            continue
        if derived.unit(uid).is_obsolete_ruling:
            continue
        is_standalone = _ruling_unit_parent(folded, uid) is None
        if not derived.unit(uid).done or (is_standalone and ru_att.ruling is not None and not ru_att.late_delivery and ru_att.ruling.get("outcome") == "超出授权"):
            if uid not in seen_ru:
                seen_ru.add(uid)
                ruling_units_to_eval.append(uid)
    for ru_id, _ in spawned_ru:
        if ru_id not in seen_ru:
            seen_ru.add(ru_id)
            ruling_units_to_eval.append(ru_id)

    for ru_id in ruling_units_to_eval:
        ar, wr = _evaluate_unit(
            folded, derived, config, ru_id, paused=False, spawned_ruling_units=spawned_ru, host_sessions=host_sessions
        )
        actions.extend(ar)
        waiting.extend(wr)

    # I4 priority: if any 结束会话 action was emitted for this issue in this tick, emit only 结束会话 first
    stop_actions_now = [a for a in actions if a.get("type") == "结束会话"]
    if stop_actions_now:
        actions = stop_actions_now

    # I8: 开主线会话的动作只在没有别的主线会话在跑时给出
    actions = _apply_i8_mainline_gate(folded, actions, host_sessions=host_sessions)
    _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)

    # I1 self-check: non-已结束 issue MUST NOT have both actions and waiting empty!
    if not actions and not waiting:
        state_summary = f"{ref}:{lifecycle}:{derived.history.total_records}:{derived.history.last_key or 'empty'}"
        digest = hashlib.sha256(state_summary.encode("utf-8")).hexdigest()[:8]
        ru_id = f"裁决:认不出:{digest}"
        existing_ru = derived.unit(ru_id).latest_attempt
        if existing_ru is None:
            actions.append(_open_unit_action(folded, config, ru_id, 1, refs=[], reason_label=f"认不出 {digest}"))
            actions = _apply_i8_mainline_gate(folded, actions, host_sessions=host_sessions)
        else:
            # 5.2 输出: 这个裁决单元已经结束仍认不出，记门铃敲搭档，waiting 等搭档
            act_key = f"unrecognized:{ref}:{digest}"
            if folded.has_bell_for(act_key):
                waiting.append(
                    {
                        "issue": ref,
                        "unit": ru_id,
                        "on": "搭档",
                        "ref": format_fq_key(ref, f"bell:{act_key}"),
                        "why": "裁决单元已结束仍认不出，已敲搭档",
                    }
                )
            else:
                actions.append(
                    _bell_action(
                        folded,
                        action_key=act_key,
                        to="搭档",
                        unit_id=ru_id,
                        refs=[existing_ru.ruling["key"]] if existing_ru.ruling else [],
                        message=f"需求处于无法识别的状态（{digest}），裁决单元已结束仍无法推进，请搭档介入",
                    )
                )

    return actions, waiting


def _is_open_session_action(act: dict[str, Any]) -> bool:
    return act.get("type") == "开会话" or str(act.get("key", "")).startswith("open:")


def _resolve_valid_record_key(folded: FoldedIssue, derived: DerivedIssueState, act: dict[str, Any]) -> str:
    _, trig_key = _open_action_readiness(folded, act, derived=derived)
    if folded.record(trig_key) is not None:
        return trig_key
    if folded.intake is not None:
        intake_key = str(folded.intake.get("key") or "")
        if folded.record(intake_key) is not None:
            return intake_key
    if derived.history.last_key:
        return derived.history.last_key
    return trig_key


_OpenCandidate = tuple[int, str, str, int, str, dict[str, Any]]


SessionKey = tuple[str, str, int]


@dataclass
class SessionUsage:
    """Occupied seats before admitting any candidates in this evaluation."""

    main: set[SessionKey] = field(default_factory=set)
    follow: set[SessionKey] = field(default_factory=set)
    host_only: set[SessionKey] = field(default_factory=set)
    buckets: dict[str, tuple[QuotaBucket, ...]] = field(default_factory=dict)
    group_used: Counter[QuotaBucket] = field(default_factory=Counter)


def _collect_usage(
    usage: SessionUsage, folded_map: dict[str, FoldedIssue], snapshots: dict[str, DerivedIssueState],
    host_sessions: dict[str, Any] | None, config: dict[str, Any], *, need_buckets: bool,
) -> None:
    for ref, folded in folded_map.items():
        derived = snapshots[ref]
        if need_buckets:
            usage.buckets[ref] = resolve_quota_buckets(resolve_issue_participating_repos(folded), config)
        if derived.lifecycle == "已结束" or folded.intake is None:
            continue
        ledger = {(ref, unit, att.attempt) for unit, att in derived.unstopped_briefs}
        running = {(ref, unit, n) for _, unit, n in _host_running_briefs_for_issue(folded, host_sessions)}
        usage.host_only.update(running - ledger)
        for key in ledger | running:
            pool = usage.main if is_mainline_unit(key[1]) else usage.follow
            pool.add(key)
    if need_buckets:
        for ref, _, _ in usage.main:
            usage.group_used.update(usage.buckets[ref])


def _queue_mainline_candidates(
    candidates: list[_OpenCandidate],
    usage: SessionUsage,
    limits: ConcurrencyPreferences,
) -> dict[str, tuple[str, str]]:
    """Map queued action keys to their trigger and reason. Only admitted actions consume seats."""
    max_mainline = limits.max_mainline_sessions
    max_group = limits.max_group_mainline_sessions
    if max_mainline is None and max_group is None:
        return {}

    queued_info: dict[str, tuple[str, str]] = {}
    bucket_used = usage.group_used.copy()

    global_used = len(usage.main)
    candidates.sort(key=lambda item: item[:4])
    for _, ref, _, _, trig_key, act in candidates:
        buckets = usage.buckets.get(ref, ())
        if max_group is not None:
            saturated = [b.display_name for b in buckets if bucket_used[b] >= max_group]
            if saturated:
                why = f"等名额（{'、'.join(saturated)} 并发已达上限 {max_group}/{max_group}）"
                queued_info[act["key"]] = (trig_key, why)
                continue
        if max_mainline is not None and global_used >= max_mainline:
            why = "等名额"
            if max_group is not None:
                why = f"等名额（全机主线并发已达上限 {max_mainline}/{max_mainline}）"
            queued_info[act["key"]] = (trig_key, why)
            continue
        global_used += 1
        bucket_used.update(buckets)
    return queued_info


def evaluate_all_issues(
    issues: list[dict[str, Any]],
    config: dict[str, Any],
    *,
    host_sessions: dict[str, Any] | None = None,
    inflight_by_issue: dict[str, dict[str, Any]] | None = None,
    incomplete_repos: Collection[str] | None = None,
    snapshots: dict[str, DerivedIssueState] | None = None,
    usage: SessionUsage | None = None,
) -> tuple[
    list[str],
    dict[str, FoldedIssue],
    dict[str, str],
    dict[str, list[dict[str, Any]]],
    dict[str, list[dict[str, Any]]],
]:
    """Fold and evaluate all provided issues with global R5-R10 concurrency quota queuing."""
    limits = parse_concurrency_limits(config)
    max_follow = limits.max_follow_sessions

    if snapshots is None:
        snapshots = {}
    folded_map: dict[str, FoldedIssue] = {}
    lc_map: dict[str, str] = {}
    eval_actions: dict[str, list[dict[str, Any]]] = {}
    eval_waiting: dict[str, list[dict[str, Any]]] = {}

    # Evaluate ALL visible issues so global concurrency quotas & FIFO ordering work even with issue_filter!
    ordered_refs: list[str] = []
    for issue in issues:
        ref = issue.get("ref") or f"{issue['repo']}#{issue['number']}"
        if ref in folded_map:
            continue
        inf_entry = (inflight_by_issue or {}).get(ref)
        bound_owner = inf_entry.get("owner") if isinstance(inf_entry, dict) else None
        owner = bound_owner or resolve_issue_owner(config, issue)
        if not owner:
            continue
        ordered_refs.append(ref)
        exclude_cids = inf_entry.get("exclude_cids") if isinstance(inf_entry, dict) else None
        inflight = inf_entry.get("inflight_briefs") if isinstance(inf_entry, dict) else None
        folded = fold_issue(issue, owner, exclude_comment_ids=exclude_cids, inflight_briefs=inflight)
        if isinstance(inf_entry, dict):
            folded.takeover_pending = bool(inf_entry.get("takeover_pending", False))
            existing_bad = {c.comment_id for c in folded.corrupted}
            comments_by_cid = {c.get("id"): c for c in issue.get("comments", []) if isinstance(c.get("id"), int)}
            for bad_cid in sorted(inf_entry.get("tampered_cids") or ()):
                if bad_cid not in existing_bad:
                    c_obj = comments_by_cid.get(bad_cid) or {}
                    folded.corrupted.append(
                        CorruptedRecord(
                            comment_id=bad_cid,
                            url=str(c_obj.get("url", "")),
                            error="在途评论标记或语义内容被篡改",
                        )
                    )
        derived = derive_issue_state(folded, host_sessions=host_sessions)
        snapshots[ref] = derived
        folded_map[ref] = folded
        lc_map[ref] = derived.lifecycle
        iss_actions, iss_waiting = evaluate_issue(folded, config, host_sessions=host_sessions, derived=derived)
        eval_actions[ref] = iss_actions
        eval_waiting[ref] = iss_waiting

    norm_incomplete = sorted({str(r).strip() for r in (incomplete_repos or ()) if str(r).strip()})
    limited = any(limits.to_dict().values())
    if usage is not None or (limited and not norm_incomplete):
        collect_groups = usage is not None or limits.max_group_mainline_sessions is not None
        usage = usage or SessionUsage()
        _collect_usage(usage, folded_map, snapshots, host_sessions, config, need_buckets=collect_groups)
    if limited:
        if norm_incomplete:
            for ref in ordered_refs:
                folded = folded_map[ref]
                own_repo = ref.rsplit("#", 1)[0]
                sibling_faults = [r for r in norm_incomplete if r != own_repo]
                effective_faults = sibling_faults + ([own_repo] if own_repo in norm_incomplete else [])
                scope_label = "兄弟仓" if (sibling_faults and own_repo not in norm_incomplete) else "仓库"
                why_msg = (
                    f"{scope_label}（{'、'.join(effective_faults)}）查询失败，"
                    "并发名额暂不可核实，已暂停开会话，请搭档排查故障仓后重试"
                )
                kept_actions: list[dict[str, Any]] = []
                for act in eval_actions[ref]:
                    if _is_open_session_action(act):
                        valid_rec_key = _resolve_valid_record_key(folded, snapshots[ref], act)
                        eval_waiting[ref].append(
                            {
                                "issue": ref,
                                "unit": act["unit"],
                                "attempt": act["attempt"],
                                "on": "搭档",
                                "ref": format_fq_key(ref, valid_rec_key),
                                "why": why_msg,
                            }
                        )
                    else:
                        kept_actions.append(act)
                eval_actions[ref] = kept_actions
        else:
            assert usage is not None
            mainline_candidates: list[_OpenCandidate] = []
            follow_candidates: list[_OpenCandidate] = []
            for ref in ordered_refs:
                folded = folded_map[ref]
                for act in eval_actions[ref]:
                    if act.get("type") != "开会话":
                        continue
                    ready_cid, trig_key = _open_action_readiness(folded, act, derived=snapshots[ref])
                    item = (ready_cid, ref, str(act.get("unit", "")), int(act.get("attempt", 1)), trig_key, act)
                    if is_mainline_unit(str(act.get("unit", ""))):
                        mainline_candidates.append(item)
                    else:
                        follow_candidates.append(item)

            queued_info = _queue_mainline_candidates(mainline_candidates, usage, limits)
            if max_follow is not None:
                rem_fol = max(0, max_follow - len(usage.follow))
                follow_candidates.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
                for _, ref, _, _, trig_key, act in follow_candidates[rem_fol:]:
                    queued_info[act["key"]] = (trig_key, "等名额")

            if queued_info:
                for ref in ordered_refs:
                    kept_actions = []
                    for act in eval_actions[ref]:
                        if act["key"] in queued_info:
                            trig_key, why = queued_info[act["key"]]
                            eval_waiting[ref].append(
                                {
                                    "issue": ref,
                                    "unit": act["unit"],
                                    "attempt": act["attempt"],
                                    "on": "会话",
                                    "session": act["session"],
                                    "ref": format_fq_key(ref, trig_key),
                                    "why": why,
                                }
                            )
                        else:
                            kept_actions.append(act)
                    eval_actions[ref] = kept_actions

    return ordered_refs, folded_map, lc_map, eval_actions, eval_waiting


def loop_next(
    issues: list[dict[str, Any]],
    config: dict[str, Any],
    issue_filter: str | None = None,
    host_sessions: dict[str, Any] | None = None,
    inflight_by_issue: dict[str, dict[str, Any]] | None = None,
    *,
    incomplete_repos: Collection[str] | None = None,
    offline_skipped_repos: Collection[str] | None = None,
    scope: RepoScope = RepoScope(),
) -> dict[str, Any]:
    """Pure function: (issues, config, host_sessions) -> 5.2 JSON output (with R5-R10 concurrency limits)."""
    snapshots: dict[str, DerivedIssueState] = {}
    ordered_refs, folded_map, lc_map, eval_actions, eval_waiting = evaluate_all_issues(
        issues,
        config,
        host_sessions=host_sessions,
        inflight_by_issue=inflight_by_issue,
        incomplete_repos=incomplete_repos,
        snapshots=snapshots,
    )

    target_refs = [ref for ref in ordered_refs if (issue_filter is None or ref == issue_filter) and scope.contains(ref)]

    actions: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []
    any_non_ended_has_action = False
    any_session_running = False

    for ref in target_refs:
        folded = folded_map[ref]
        lc = lc_map[ref]
        iss_actions = eval_actions[ref]
        iss_waiting = eval_waiting[ref]
        actions.extend(iss_actions)
        waiting.extend(iss_waiting)
        if lc != "已结束" and folded.intake is not None:
            if iss_actions:
                any_non_ended_has_action = True
            if snapshots[ref].unstopped_briefs:
                any_session_running = True
            elif host_sessions is not None and _host_running_briefs_for_issue(folded, host_sessions):
                any_session_running = True

    any_patrol_wait = any(w.get("on") == "巡检" for w in waiting)
    if any(w.get("on") == "会话" for w in waiting):
        any_session_running = True

    # 5.2 输出 & R5-H3:
    # - idle: 没有动作，没有任何会话在跑，也没有等巡检核实
    # - patrol_needed: 任何会话在跑、等巡检核实，或任何没结束的需求有动作，为真
    idle = (len(actions) == 0) and (not any_session_running) and (not any_patrol_wait)
    patrol_needed = any_session_running or any_non_ended_has_action or any_patrol_wait

    return {
        **({"incomplete_repos": sorted(incomplete_repos)} if incomplete_repos else {}),
        **({"offline_skipped_repos": sorted(offline_skipped_repos)} if offline_skipped_repos else {}),
        "actions": actions,
        "waiting": waiting,
        "idle": idle,
        "patrol_needed": patrol_needed,
    }
