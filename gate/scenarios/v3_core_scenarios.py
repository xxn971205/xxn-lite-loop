"""Phase 3 & Phase 4 R5 black-box contract scenarios (V3-M7, V3-B2, V3-P12, V3-B3-1, V3-B3-2).

Imported and executed by run_scenarios.py under the unconditional independent checker hook.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from gate.scenarios.run_scenarios import (
    FULL_DESIGN_MD,
    OWNER,
    REPO,
    ROLE_PARTNER,
    ROLE_SCHED,
    Harness,
    _plan_md,
    _receipt_done_md,
    _receipt_stuck_md,
    _run_md,
)
from xxn_lite_loop.engine import default_baseline_branch, fold_issue
from xxn_lite_loop.schema import parse_comment_record, render_record_comment
from xxn_lite_loop.write_log import JsonlWriteLogStore, comment_semantic_hash, reconcile_issue_write_log


def _find_open_action(out: dict[str, Any], unit_prefix: str | None = None, session: str | None = None) -> dict[str, Any]:
    matches = [
        a
        for a in out.get("actions", [])
        if a.get("type") == "开会话"
        and (unit_prefix is None or str(a.get("unit", "")).startswith(unit_prefix))
        and (session is None or a.get("session") == session)
    ]
    assert len(matches) == 1, f"Expected single 开会话 (unit_prefix={unit_prefix!r}, session={session!r}), got: {out}"
    return matches[0]


def _assert_role_model_matrix(
    h: Harness,
    iss: str,
    *,
    role: str,
    unit_prefix: str,
    expected_configured: str,
    expected_candidates: list[dict[str, str]] | None = None,
    is_stage_role: bool = False,
) -> dict[str, Any]:
    """Verify per-role model isolation & candidate pool passthrough:
    1) stage + substage pools configured -> stage gets stage pool, all non-stage roles get None (zero fallback, zero pool leak).
    2) empty / whitespace / None values -> None without model_candidates.
    3) all roles independently configured (scalar or pool with use) -> exact per-role model & model_candidates.
    Returns the positive-control action so the scenario can execute it.
    """
    stage_pool_cfg: dict[str, Any] = {
        "stage": ["only-stage-1", "only-stage-2"],
        "intake": [{"model": "only-intake", "use": "承接"}],
        "planning": "only-planning",
        "verification": "only-verify",
        "release": ["only-release"],
    }
    if not is_stage_role:
        stage_pool_cfg["delivery"] = [{"model": "only-delivery", "use": "交付"}]
    h.set_preferences(models=stage_pool_cfg)
    out_stage_only = h.next(iss)
    act_stage_only = _find_open_action(out_stage_only, unit_prefix=unit_prefix, session=role)
    if is_stage_role:
        assert act_stage_only["model"] == "only-stage-1", act_stage_only
        assert act_stage_only.get("model_candidates") == [
            {"model": "only-stage-1"},
            {"model": "only-stage-2"},
        ], act_stage_only
    else:
        assert act_stage_only["model"] is None, (
            f"role={role}: stage/substage pools expected model=None, got {act_stage_only['model']!r}"
        )
        assert "model_candidates" not in act_stage_only, (
            f"role={role}: stage/substage pools must not leak model_candidates: {act_stage_only}"
        )

    h.set_preferences(
        models={
            "stage": "   ",
            "delivery": "",
            "fix": "",
            "ruling": None,
            "follow": "\t ",
            "retro": "",
        }
    )
    out_blank = h.next(iss)
    act_blank = _find_open_action(out_blank, unit_prefix=unit_prefix, session=role)
    assert act_blank["model"] is None and "model_candidates" not in act_blank, (
        f"role={role}: blank/None config expected model=None without pool, got {act_blank!r}"
    )

    h.set_preferences(
        models={
            "stage": ["m-stage-1", "m-stage-2"],
            "delivery": [{"model": "m-delivery-1", "use": "常规交付"}, "m-delivery-2"],
            "verification": "m-verify",
            "fix": [{"model": "m-fix-1", "use": "问题修复"}, "m-fix-2"],
            "ruling": [{"model": "m-ruling-1", "use": "争议裁决"}],
            "follow": "m-follow",
            "retro": "m-retro",
            "subagent": "private-inner",
        }
    )
    out_pos = h.next(iss)
    assert "private-inner" not in str(out_pos)
    act_pos = _find_open_action(out_pos, unit_prefix=unit_prefix, session=role)
    assert act_pos["model"] == expected_configured, (
        f"role={role}: full models config expected {expected_configured!r}, got {act_pos['model']!r}"
    )
    if expected_candidates is None:
        assert "model_candidates" not in act_pos, f"role={role}: scalar slot leaked model_candidates: {act_pos}"
    else:
        assert act_pos.get("model_candidates") == expected_candidates, (
            f"role={role}: expected model_candidates={expected_candidates!r}, got {act_pos.get('model_candidates')!r}"
        )
    return act_pos


# ===========================================================================
# ===========================================================================

def scenario_v3_m7_models_no_stage_fallback(h: Harness) -> None:
    iss = h.new_issue("V3-M7-模型回退宿主默认", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(
            1,
            [("3.1", "阶段交付 1/1"), ("4", "环境验证")],
            gates={"进入阶段交付": "自动", "进入环境验证": "自动"},
            confirm={"确认开工": "关", "合并进基线": "关"},
            retro=True,
            follow_group="grp-m7",
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    # Drain entry auto-confirm before stage 3.1 opens
    out0 = h.next(iss)
    for act in out0["actions"]:
        if act["type"] == "记确认（自动通过）":
            h.execute_action(act)

    h.set_preferences(models={"stage": ["m-stage-1", "m-stage-2"], "delivery": "m-delivery-scalar"})
    act_scalar_override = _find_open_action(h.next(iss), unit_prefix="3.1", session="阶段")
    assert act_scalar_override["model"] == "m-delivery-scalar" and "model_candidates" not in act_scalar_override, (
        act_scalar_override
    )

    delivery_cands = [{"model": "m-delivery-1", "use": "常规交付"}, {"model": "m-delivery-2"}]
    act_stage = _assert_role_model_matrix(
        h,
        iss,
        role="阶段",
        unit_prefix="3.1",
        expected_configured="m-delivery-1",
        expected_candidates=delivery_cands,
        is_stage_role=True,
    )
    b31 = h.execute_action(act_stage)
    assert "model_candidates" not in b31, b31
    latest_brief_body = h.issue_data(iss)["comments"][-1]["body"]
    assert "private-inner" not in latest_brief_body
    assert "model_candidates" not in latest_brief_body and "常规交付" not in latest_brief_body and "m-delivery-1" not in latest_brief_body, (
        latest_brief_body
    )

    # 2) Role 跟进 (follow) — trigger follow(开始) while 3.1 runs
    h.record(
        "follow",
        iss,
        "---\naction: 开始\ngroup: grp-m7\n---\n开始群跟进",
        cwd_role=ROLE_PARTNER,
    )
    act_follow = _assert_role_model_matrix(
        h, iss, role="跟进", unit_prefix="跟进", expected_configured="m-follow"
    )
    h.execute_action(act_follow)

    # 3) Role 裁决 (ruling) — 3.1#1 submits 卡住 -> triggers 裁决:卡住:3.1#1
    h.submit_receipt(b31["fq_key"], _receipt_stuck_md(), workdir=b31["workdir"])
    act_ruling = _assert_role_model_matrix(
        h,
        iss,
        role="裁决",
        unit_prefix="裁决:",
        expected_configured="m-ruling-1",
        expected_candidates=[{"model": "m-ruling-1", "use": "争议裁决"}],
    )
    b_rul = h.execute_action(act_ruling)
    h.submit_ruling(
        b_rul["fq_key"],
        "---\noutcome: 返工\ninstructions: 按要求直接返工一次\n---\n直接返工一次",
        workdir=b_rul["workdir"],
    )

    # Complete 3.1#2 and merge into baseline -> advance to stage 4
    b31_2 = h.execute_action(_find_open_action(h.next(iss), unit_prefix="3.1", session="阶段"))
    h.submit_receipt(b31_2["fq_key"], _receipt_done_md(), workdir=b31_2["workdir"])
    h.drain_merge_auto_confirm(iss, "3.1", 2)

    out_before_4 = h.next(iss)
    for act in out_before_4["actions"]:
        if act["type"] == "记确认（自动通过）":
            h.execute_action(act)
    act_stage4 = _find_open_action(h.next(iss), unit_prefix="4", session="阶段")
    assert act_stage4["model"] == "m-verify" and "model_candidates" not in act_stage4, act_stage4
    b4 = h.execute_action(act_stage4)
    stage4_problem_md = """---
status: 完成
result: 有问题
checks:
  - {id: TE-1, ok: false, evidence: "导出缺列"}
  - {id: TE-2, ok: true, evidence: "实跑|b1|脱敏通过"}
  - id: C1
    ok: true
    evidence: 环境验证发现 1 处问题
problems:
  - pid: P1
    triage: 修
    state: 待修
    baseline: b1
    repro: 导出字段缺失
---
阶段 4 环境验证报出 P1 待修。
"""
    tip = h.issue_data(iss)["merged_prs"]["3.1#2"]["baseline_tip_sha"]
    h.submit_receipt(b4["fq_key"], stage4_problem_md.replace("|b1|", f"|{tip}|"), workdir=b4["workdir"])

    # 4) Role 修复 (fix)
    act_fix = _assert_role_model_matrix(
        h,
        iss,
        role="修复",
        unit_prefix="3.修-",
        expected_configured="m-fix-1",
        expected_candidates=[{"model": "m-fix-1", "use": "问题修复"}, {"model": "m-fix-2"}],
    )
    h.execute_action(act_fix)

    # 5) Role 复盘 (retro) — pause close with retro=True, finish A4 steps until stage 6 opens
    h.cli(
        "close",
        "--issue",
        iss,
        "--result",
        "暂停",
        "--reason",
        "进入复盘验证模型映射",
        cwd_role=ROLE_PARTNER,
    )
    # Drain A4 steps (stop sessions, close issue, label loop:待复盘) until 开会话(unit="6") appears
    for _ in range(12):
        out_a4 = h.next(iss)
        if any(a.get("type") == "开会话" and a.get("unit") == "6" for a in out_a4["actions"]):
            break
        assert out_a4["actions"], f"Stuck waiting for retro stage 6: {out_a4}"
        for a in out_a4["actions"]:
            h.execute_action(a)

    act_retro = _assert_role_model_matrix(
        h, iss, role="复盘", unit_prefix="6", expected_configured="m-retro"
    )
    h.execute_action(act_retro)


# ===========================================================================
# V3-B2: Astra B2 — D1 completion checks unstopped mainline sessions & trusted H6
# ===========================================================================

def scenario_v3_b2_close_completion_checks_mainline_and_h6(h: Harness) -> None:
    """V3-B2: 末阶段未 stop 拒收完成；stop 后允许；Git stopped 但宿主仍在跑拒收；H6 不可用时按台账放行；跟进在跑允许完成；暂停/放弃允许主线在跑收尾；收尾后 void 不破坏历史 D1"""
    # --- Issue 1: Full D1 positive/negative matrix + follow allowed + post-close void ---
    iss1 = h.new_issue("V3-B2-完成收尾核对主线与H6", with_design_record=True)
    h.record(
        "plan",
        iss1,
        _plan_md(
            1,
            [("3.1", "阶段交付 1/1"), ("4", "环境验证")],
            gates={"进入阶段交付": "自动", "进入环境验证": "自动"},
            confirm={"确认开工": "关", "合并进基线": "关"},
            retro=True,
            follow_group="grp-b2",
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss1, _run_md("on"), cwd_role=ROLE_PARTNER)
    b31 = h.drain_auto_open(iss1)
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"])
    h.drain_merge_auto_confirm(iss1, "3.1", 1)

    # Open final stage 4#1 and submit receipt WITHOUT stopping (auto_stop=False)
    b4 = h.drain_auto_open(iss1)
    assert b4["key"] == "brief:4#1", b4
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md("通过"),
        workdir=b4["workdir"],
        auto_stop=False,
    )

    # 1) Final stage done on Git, NOT stopped yet -> close(result="完成") MUST be rejected (rc=1, zero writes)
    pre_count = len(h.issue_data(iss1)["comments"])
    proc_unstopped = h.cli(
        "close",
        "--issue",
        iss1,
        "--result",
        "完成",
        "--reason",
        "未停末阶段尝试完成",
        cwd_role=ROLE_PARTNER,
        expect_ok=False,
    )
    assert proc_unstopped.returncode == 1, proc_unstopped
    assert len(h.issue_data(iss1)["comments"]) == pre_count

    # next() must emit 结束会话 for 4#1, NOT 记收尾(完成)
    out_need_stop = h.next(iss1)
    assert not any(a.get("type") == "记收尾" for a in out_need_stop["actions"]), out_need_stop
    assert any(
        a.get("type") == "结束会话" and a.get("local_brief_key") == "brief:4#1"
        for a in out_need_stop["actions"]
    ), out_need_stop

    # Now stop 4#1 cleanly
    h.stop_delivered(b4["fq_key"])

    # 2) Git has stopped:brief:4#1, but host still reports 4#1 running -> close(result="完成") MUST be rejected (rc=1)
    h.forge.reload()
    h.forge.set_session(b4["fq_key"], state="running")
    pre_count2 = len(h.issue_data(iss1)["comments"])
    proc_host_running = h.cli(
        "close",
        "--issue",
        iss1,
        "--result",
        "完成",
        "--reason",
        "宿主仍有主线在跑",
        cwd_role=ROLE_PARTNER,
        expect_ok=False,
    )
    assert proc_host_running.returncode == 1, proc_host_running
    assert len(h.issue_data(iss1)["comments"]) == pre_count2

    # Restore 4#1 exited on host
    h.forge.reload()
    h.forge.set_session(b4["fq_key"], state="exited")

    # A missing snapshot allows the completion action for a stopped mainline.
    h.forge.reload()
    saved_sessions = h.forge.data["sessions"]
    h.forge.data["sessions"] = None
    h.forge.save()
    out_h6_none = h.next(iss1)
    assert [(a["type"], a.get("result")) for a in out_h6_none["actions"]] == [("记收尾", "完成")], out_h6_none

    # Restore trusted H6 snapshot, then start a follow session and keep it running across completion close
    h.forge.reload()
    h.forge.data["sessions"] = saved_sessions
    h.forge.save()

    h.record("follow", iss1, "---\naction: 开始\ngroup: grp-b2\n---\n开始群跟进", cwd_role=ROLE_PARTNER)
    b_follow = h.execute_action(_find_open_action(h.next(iss1), unit_prefix="跟进", session="跟进"))
    assert b_follow["key"] == "brief:跟进#1"

    # 4) 跟进#1 is still running, all mainline sessions stopped -> next() emits 记收尾(完成) and close succeeds (rc=0)!
    out_ready = h.next(iss1)
    close_acts = [a for a in out_ready["actions"] if a.get("type") == "记收尾" and a.get("result") == "完成"]
    assert len(close_acts) == 1, f"Expected 记收尾(完成) with follow still running, got: {out_ready}"
    res_close = h.execute_action(close_acts[0])
    assert res_close.get("status") == "新记", res_close

    # 5) Table A4 stops follow, closes issue, labels loop:待复盘, opens retro 6#1; post-close void does NOT break historical D1
    for _ in range(12):
        out_a4 = h.next(iss1)
        if any(a.get("type") == "开会话" and a.get("unit") == "6" for a in out_a4["actions"]):
            break
        assert out_a4["actions"], f"Expected A4 actions toward retro: {out_a4}"
        for a in out_a4["actions"]:
            h.execute_action(a)

    b6 = h.execute_action(_find_open_action(h.next(iss1), unit_prefix="6", session="复盘"))
    assert b6["key"] == "brief:6#1"

    # Void a pre-close completion prerequisite (`confirm:自动:合并进基线:3.1#1:...`, no orphan review)
    # via confirmed `loop void` -> historical D1 (`state.before(close_cid + 1)`) stays intact through loop:已结束!
    folded_post = fold_issue(h.issue_data(iss1), OWNER)
    pre_close_confirm_cids = [
        cid
        for k, cid in folded_post.comment_id_by_key.items()
        if k.startswith("confirm:自动:合并进基线:3.1#1:")
    ]
    assert len(pre_close_confirm_cids) == 1, folded_post.comment_id_by_key
    h.cli(
        "void",
        "--issue",
        iss1,
        "--comment",
        str(pre_close_confirm_cids[0]),
        "--reason",
        "收尾后经确认作废收尾前自动合并确认，验证历史D1切片",
        cwd_role=ROLE_PARTNER,
    )
    out_after_void = h.next(iss1)
    assert any(w.get("brief") == "brief:6#1" for w in out_after_void["waiting"]), out_after_void

    # Finish retro 6#1 and mark loop:已结束 -> exercises _check_closed_label -> _d1(state, close_cid)
    h.submit_receipt(b6["fq_key"], _receipt_done_md(), workdir=b6["workdir"])
    h.drain_actions(iss1)
    out_ended = h.next(iss1)
    assert out_ended["actions"] == [] and out_ended["waiting"] == [], out_ended
    assert "loop:已结束" in h.issue_data(iss1)["labels"], h.issue_data(iss1)["labels"]

    # --- Issue 2 & Issue 3: 中途收尾 (暂停 / 放弃) MUST be allowed while mainline session is running ---
    for close_result in ("暂停", "放弃"):
        iss_mid = h.new_issue(f"V3-B2-主线在跑允许{close_result}", with_design_record=True)
        h.record(
            "plan",
            iss_mid,
            _plan_md(
                1,
                [("3.1", "阶段交付 1/1")],
                gates={"进入阶段交付": "自动"},
                confirm={"确认开工": "关", "合并进基线": "关"},
                retro=False,
            ),
            cwd_role=ROLE_PARTNER,
        )
        h.record("run", iss_mid, _run_md("on"), cwd_role=ROLE_PARTNER)
        b_mid = h.drain_auto_open(iss_mid)
        assert b_mid["key"] == "brief:3.1#1"

        proc_mid = h.cli(
            "close",
            "--issue",
            iss_mid,
            "--result",
            close_result,
            "--reason",
            f"测试主线在跑时允许{close_result}",
            cwd_role=ROLE_PARTNER,
            expect_ok=True,
        )
        assert proc_mid.returncode == 0, proc_mid
        out_mid = h.next(iss_mid)
        assert any(
            a.get("type") == "结束会话" and a.get("local_brief_key") == "brief:3.1#1"
            for a in out_mid["actions"]
        ), out_mid


# ===========================================================================
# V3-P12: Opus Note 12 — Close obsolete open PRs on new branch lineage + sync cleanup
# ===========================================================================

def scenario_v3_p12_new_lineage_closes_obsolete_open_prs(h: Harness) -> None:
    """V3-P12: 普通返工保留 PR；reset=True/redo 切新血统关旧开放 PR（含别名）；沿用后合并再 redo 禁误关；lookup_fail/close_fail/多开放 PR 歧义返 rc=0 + 精确告警；sync --cleanup-obsolete-prs 仅调度可跑、不写新评论、幂等补关且拒猜歧义"""
    # --- Issue 1: Normal rework preserves PR -> reset=True closes obsolete PR (incl. aliases) + replay zero side effect ---
    iss1 = h.new_issue("V3-P12-普通返工与reset关旧PR", with_design_record=True)
    h.record(
        "plan",
        iss1,
        _plan_md(
            1,
            [("3.1", "阶段交付 1/1")],
            gates={"进入阶段交付": "自动"},
            confirm={"确认开工": "关", "合并进基线": "关"},
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss1, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss1)
    assert b1["key"] == "brief:3.1#1"
    base1 = default_baseline_branch(h.issue_data(iss1))

    # Open PR #101 on 3.1#1's branch
    h.forge.reload()
    h.forge.set_pr(
        iss1,
        "3.1#1",
        pr_id=f"{REPO}#101",
        head="1" * 40,
        repo=REPO,
        branch=b1["branch"],
        base_branch=base1,
        required_ci={"fast": "pass"},
    )

    # Normal rework (stuck -> ruling 返工, no reset) -> MUST keep & carry over PR #101 open
    h.submit_receipt(b1["fq_key"], _receipt_stuck_md(), workdir=b1["workdir"])
    b_rul1 = h.execute_action(_find_open_action(h.next(iss1), unit_prefix="裁决:", session="裁决"))
    h.submit_ruling(
        b_rul1["fq_key"],
        "---\noutcome: 返工\ninstructions: 沿用原分支和PR继续修\n---\n普通返工",
        workdir=b_rul1["workdir"],
    )
    b2 = h.execute_action(_find_open_action(h.next(iss1), unit_prefix="3.1", session="阶段"))
    assert b2["key"] == "brief:3.1#2"
    assert b2["branch"] == b1["branch"], (b2["branch"], b1["branch"])
    assert b2.get("carried_over_pr") == f"{REPO}#101", b2
    assert not b2.get("closed_obsolete_prs"), b2
    h.forge.reload()
    assert h.forge.get_pr(iss1, "3.1#1")["state"] == "open"
    assert h.forge.get_pr(iss1, "3.1#2")["state"] == "open"

    # Now trigger explicit `reset: true` on 3.1#2 -> new lineage 3.1#3 MUST close PR #101 across BOTH aliases (3.1#1 & 3.1#2)
    h.submit_receipt(
        b2["fq_key"],
        "---\nstatus: 待确认\nafter_confirm: 继续\nquestion: 是否换新方案重来？\noptions:\n  - 换方案重来\n  - 继续小改\nchecks:\n  - id: C1\n    ok: false\n    evidence: 等待方案方向确认\n---\n需要确认是否换方案重来",
        workdir=b2["workdir"],
    )
    out_ask = h.next(iss1)
    ask_acts = [a for a in out_ask["actions"] if a["type"] == "记待您确认并敲搭档"]
    assert len(ask_acts) == 1, out_ask
    h.execute_action(ask_acts[0])
    h.record(
        "confirm",
        iss1,
        "---\nchoice: 换方案重来\nreset: true\n---\n换新方案重开新分支",
        refs=[ask_acts[0]["local_ask_key"]],
        cwd_role=ROLE_PARTNER,
    )
    open_b3_act = _find_open_action(h.next(iss1), unit_prefix="3.1", session="阶段")
    b3 = h.execute_action(open_b3_act)
    assert b3["key"] == "brief:3.1#3"
    assert b3["branch"] != b2["branch"], (b3["branch"], b2["branch"])
    closed_list = b3.get("closed_obsolete_prs") or []
    assert any(item.get("pr") == f"{REPO}#101" for item in closed_list), b3
    h.forge.reload()
    assert h.forge.get_pr(iss1, "3.1#1")["state"] == "closed"
    assert h.forge.get_pr(iss1, "3.1#2")["state"] == "closed"

    # Replay `brief --action` must return 已存在 with ZERO remote PR side effects (even if PR re-opened externally)
    h.forge.set_pr(
        iss1,
        "3.1#2",
        pr_id=f"{REPO}#101",
        head="1" * 40,
        repo=REPO,
        branch=b2["branch"],
        base_branch=base1,
        state="open",
    )
    replay_proc = h.cli("brief", "--action", open_b3_act["key"], cwd_role=ROLE_SCHED)
    replay_out = json.loads(replay_proc.stdout)
    assert replay_out["status"] == "已存在" and replay_out["dedup"] is True, replay_out
    h.forge.reload()
    assert h.forge.get_pr(iss1, "3.1#2")["state"] == "open", "Replayed brief --action must not close PRs"

    # --- Issue 2: Carry-over -> merged -> redo MUST protect merged PR (keep state=merged, never close) ---
    iss2 = h.new_issue("V3-P12-沿用合并再redo保护已合PR", with_design_record=True)
    h.record(
        "plan",
        iss2,
        _plan_md(
            1,
            [("3.1", "阶段交付 1/1"), ("4", "环境验证")],
            gates={"进入阶段交付": "自动", "进入环境验证": "自动"},
            confirm={"确认开工": "关", "合并进基线": "关"},
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss2, _run_md("on"), cwd_role=ROLE_PARTNER)
    m1 = h.drain_auto_open(iss2)
    base2 = default_baseline_branch(h.issue_data(iss2))
    h.forge.reload()
    h.forge.set_pr(
        iss2,
        "3.1#1",
        pr_id=f"{REPO}#201",
        head="2" * 40,
        repo=REPO,
        branch=m1["branch"],
        base_branch=base2,
        required_ci={"fast": "pass"},
    )
    # Normal rework -> carry over PR #201 -> merge PR #201 on 3.1#2
    h.submit_receipt(m1["fq_key"], _receipt_stuck_md(), workdir=m1["workdir"])
    m_rul = h.execute_action(_find_open_action(h.next(iss2), unit_prefix="裁决:", session="裁决"))
    h.submit_ruling(m_rul["fq_key"], "---\noutcome: 返工\ninstructions: 沿用PR修复\n---\n返工", workdir=m_rul["workdir"])
    m2 = h.execute_action(_find_open_action(h.next(iss2), unit_prefix="3.1", session="阶段"))
    assert m2.get("carried_over_pr") == f"{REPO}#201", m2
    h.submit_receipt(m2["fq_key"], _receipt_done_md(), workdir=m2["workdir"])
    h.drain_merge_auto_confirm(iss2, "3.1", 2)
    h.forge.reload()
    assert h.forge.get_pr(iss2, "3.1#1")["state"] == "merged"
    assert h.forge.get_pr(iss2, "3.1#2")["state"] == "merged"

    # Now redo=["3.1"] -> new lineage 3.1#3 MUST NOT close already-merged PR #201!
    h.record(
        "plan",
        iss2,
        _plan_md(
            2,
            [("3.1", "阶段交付 1/1"), ("4", "环境验证")],
            gates={"进入阶段交付": "自动", "进入环境验证": "自动"},
            confirm={"确认开工": "关", "合并进基线": "关"},
            redo=["3.1"],
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    m3 = h.drain_auto_open(iss2)
    assert m3["key"] == "brief:3.1#3" and m3["branch"] != m2["branch"], m3
    assert not m3.get("closed_obsolete_prs"), m3
    assert not m3.get("obsolete_pr_close_warnings"), m3
    h.forge.reload()
    assert h.forge.get_pr(iss2, "3.1#1")["state"] == "merged"
    assert h.forge.get_pr(iss2, "3.1#2")["state"] == "merged"

    # --- Issue 3: lookup_fail / close_fail / ambiguous multi-open PRs -> rc=0 + precise warnings + sync cleanup ---
    iss3 = h.new_issue("V3-P12-容错告警与sync幂等补偿", with_design_record=True)
    h.record(
        "plan",
        iss3,
        _plan_md(
            1,
            [("3.1", "阶段交付 1/1")],
            gates={"进入阶段交付": "自动"},
            confirm={"确认开工": "关", "合并进基线": "关"},
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss3, _run_md("on"), cwd_role=ROLE_PARTNER)
    f1 = h.drain_auto_open(iss3)
    base3 = default_baseline_branch(h.issue_data(iss3))

    # 3.1#1: lookup_fail=True -> redo -> 3.1#2 opens cleanly (rc=0) with stage="lookup" warning
    h.forge.reload()
    h.forge.set_pr(
        iss3,
        "3.1#1",
        pr_id=f"{REPO}#301",
        head="3" * 40,
        repo=REPO,
        branch=f1["branch"],
        base_branch=base3,
        lookup_fail=True,
    )
    h.record(
        "plan",
        iss3,
        _plan_md(
            2,
            [("3.1", "阶段交付 1/1")],
            gates={"进入阶段交付": "自动"},
            confirm={"确认开工": "关", "合并进基线": "关"},
            redo=["3.1"],
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    # Stop running 3.1#1 first, then open 3.1#2
    out_stop_f1 = h.next(iss3)
    for a in out_stop_f1["actions"]:
        if a["type"] == "结束会话":
            h.execute_action(a)
    f2 = h.drain_auto_open(iss3)
    assert f2["key"] == "brief:3.1#2" and f2["branch"] != f1["branch"], f2
    w_lookup = f2.get("obsolete_pr_close_warnings") or []
    assert any(w.get("stage") == "lookup" and w.get("unit_attempt") == "3.1#1" for w in w_lookup), f2

    # 3.1#2: close_fail=True -> redo -> 3.1#3 opens cleanly (rc=0) with stage="close" warning on 3.1#2 AND lookup on 3.1#1
    h.forge.reload()
    h.forge.set_pr(
        iss3,
        "3.1#2",
        pr_id=f"{REPO}#302",
        head="4" * 40,
        repo=REPO,
        branch=f2["branch"],
        base_branch=base3,
        close_fail=True,
    )
    h.record(
        "plan",
        iss3,
        _plan_md(
            3,
            [("3.1", "阶段交付 1/1")],
            gates={"进入阶段交付": "自动"},
            confirm={"确认开工": "关", "合并进基线": "关"},
            redo=["3.1"],
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    out_stop_f2 = h.next(iss3)
    for a in out_stop_f2["actions"]:
        if a["type"] == "结束会话":
            h.execute_action(a)
    f3 = h.drain_auto_open(iss3)
    assert f3["key"] == "brief:3.1#3" and f3["branch"] != f2["branch"], f3
    w_close = f3.get("obsolete_pr_close_warnings") or []
    assert any(w.get("stage") == "close" and w.get("unit_attempt") == "3.1#2" for w in w_close), f3
    assert any(w.get("stage") == "lookup" and w.get("unit_attempt") == "3.1#1" for w in w_close), f3

    # Clear lookup_fail on 3.1#1 & close_fail on 3.1#2, and seed TWO open PRs on 3.1#3's branch, then redo -> 3.1#4!
    h.forge.reload()
    h.forge.set_pr(
        iss3,
        "3.1#1",
        pr_id=f"{REPO}#301",
        head="3" * 40,
        repo=REPO,
        branch=f1["branch"],
        base_branch=base3,
    )
    h.forge.set_pr(
        iss3,
        "3.1#2",
        pr_id=f"{REPO}#302",
        head="4" * 40,
        repo=REPO,
        branch=f2["branch"],
        base_branch=base3,
    )
    # Two open PRs on f3["branch"] targeting base3 -> ambiguous_lookup warning, neither auto-closed!
    h.forge.set_pr(
        iss3,
        "3.1#3",
        pr_id=f"{REPO}#303",
        head="5" * 40,
        repo=REPO,
        branch=f3["branch"],
        base_branch=base3,
    )
    h.forge.add_repo_pr(
        REPO,
        pr_id=f"{REPO}#304",
        head="6" * 40,
        head_branch=f3["branch"],
        base_branch=base3,
        state="open",
    )
    # Re-enable close_fail on 3.1#2 once more so sync --cleanup-obsolete-prs has a real close recovery to perform!
    h.forge.set_pr(
        iss3,
        "3.1#2",
        pr_id=f"{REPO}#302",
        head="4" * 40,
        repo=REPO,
        branch=f2["branch"],
        base_branch=base3,
        close_fail=True,
    )
    h.record(
        "plan",
        iss3,
        _plan_md(
            4,
            [("3.1", "阶段交付 1/1")],
            gates={"进入阶段交付": "自动"},
            confirm={"确认开工": "关", "合并进基线": "关"},
            redo=["3.1"],
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    out_stop_f3 = h.next(iss3)
    for a in out_stop_f3["actions"]:
        if a["type"] == "结束会话":
            h.execute_action(a)
    f4 = h.drain_auto_open(iss3)
    assert f4["key"] == "brief:3.1#4", f4
    w_f4 = f4.get("obsolete_pr_close_warnings") or []
    assert any(w.get("stage") == "ambiguous_lookup" and w.get("unit_attempt") == "3.1#3" for w in w_f4), f4
    assert any(w.get("stage") == "close" and w.get("unit_attempt") == "3.1#2" for w in w_f4), f4
    assert any(c.get("pr") == f"{REPO}#301" for c in (f4.get("closed_obsolete_prs") or [])), f4

    # Partner calling `loop sync --cleanup-obsolete-prs` MUST be rejected (I5, rc=1)
    proc_partner_sync = h.cli(
        "sync", "--issue", iss3, "--cleanup-obsolete-prs", cwd_role=ROLE_PARTNER, expect_ok=False
    )
    assert proc_partner_sync.returncode == 1, proc_partner_sync

    # Clear close_fail on 3.1#2, then scheduler runs `loop sync --issue iss3 --cleanup-obsolete-prs`
    # -> closes #302, refuses to guess on ambiguous 3.1#3 (#303/#304 stay open + warning), writes ZERO new comments!
    h.forge.reload()
    h.forge.set_pr(
        iss3,
        "3.1#2",
        pr_id=f"{REPO}#302",
        head="4" * 40,
        repo=REPO,
        branch=f2["branch"],
        base_branch=base3,
    )
    pre_comment_count = len(h.issue_data(iss3)["comments"])
    proc_sync1 = h.cli("sync", "--issue", iss3, "--cleanup-obsolete-prs", cwd_role=ROLE_SCHED)
    sync_out1 = json.loads(proc_sync1.stdout)
    assert len(h.issue_data(iss3)["comments"]) == pre_comment_count, "sync --cleanup-obsolete-prs must not add comments"
    assert any(c.get("pr") == f"{REPO}#302" for c in sync_out1.get("closed_obsolete_prs") or []), sync_out1
    assert any(
        w.get("stage") == "ambiguous_lookup" and w.get("unit_attempt") == "3.1#3"
        for w in (sync_out1.get("obsolete_pr_close_warnings") or [])
    ), sync_out1
    h.forge.reload()
    assert h.forge.get_pr(iss3, "3.1#1")["state"] == "closed"
    assert h.forge.get_pr(iss3, "3.1#2")["state"] == "closed"
    assert h.forge.get_pr(iss3, "3.1#3", repo=REPO, pr_id=f"{REPO}#303")["state"] == "open"
    assert h.forge.get_pr(iss3, "3.1#3", repo=REPO, pr_id=f"{REPO}#304")["state"] == "open"

    # Idempotent second run -> closed_obsolete_prs == [], ambiguous warning still reported, zero new comments
    proc_sync2 = h.cli("sync", "--issue", iss3, "--cleanup-obsolete-prs", cwd_role=ROLE_SCHED)
    sync_out2 = json.loads(proc_sync2.stdout)
    assert sync_out2.get("closed_obsolete_prs") == [], sync_out2
    assert any(
        w.get("stage") == "ambiguous_lookup" and w.get("unit_attempt") == "3.1#3"
        for w in (sync_out2.get("obsolete_pr_close_warnings") or [])
    ), sync_out2
    assert len(h.issue_data(iss3)["comments"]) == pre_comment_count


def _receipt_with_reviews_md(reviews: int = 2) -> str:
    rev_lines: list[str] = []
    if reviews > 0:
        rev_lines.append("reviews:")
        for r in range(1, reviews + 1):
            is_last = r == reviews
            rev_lines.append(f"  - round: {r}")
            rev_lines.append(f"    pass: {'true' if is_last else 'false'}")
            rev_lines.append(f"    blocking: {0 if is_last else 1}")
            if not is_last:
                scope_origin = "r1_initial" if r == 1 else "r1_unfixed"
                rev_lines.append(
                    f"    blocking_items: [{{anchor: AC-1, trigger_surface: public_cli_or_api, scope_origin: {scope_origin}}}]"
                )
            rev_lines.append(f"    summary: 第 {r} 轮评审{'通过' if is_last else '发现阻塞项'}")
    rev_block = ("\n".join(rev_lines) + "\n") if rev_lines else ""
    return (
        f"---\nstatus: 完成\n{rev_block}"
        "checks:\n  - id: C1\n    ok: true\n    evidence: 全部通过\n---\n阶段交付完成说明\n"
    )


def _list_intents(h: Harness) -> list[Path]:
    d = h.loop_home / "receipt-intents"
    return sorted(d.glob("*.json")) if d.is_dir() else []


def _open_b3_stage31(
    h: Harness,
    title: str,
    *,
    with_stage4: bool = True,
    retro: bool = False,
) -> tuple[str, dict[str, Any]]:
    iss = h.new_issue(title, with_design_record=True)
    stages = [("3.1", "阶段交付 1/1")] + ([("4", "环境验证")] if with_stage4 else [])
    h.record(
        "plan",
        iss,
        _plan_md(
            1,
            stages,
            gates={"进入阶段交付": "自动", "进入环境验证": "自动"},
            confirm={"确认开工": "关", "合并进基线": "关"},
            retro=retro,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b31 = h.drain_auto_open(iss)
    assert b31["key"] == "brief:3.1#1", b31
    return iss, b31


def scenario_v3_b3_1_receipt_resume_faults_and_inflight_coop(h: Harness) -> None:
    """V3-B3-1: D4-A 修订版黑盒契约 — 单次即时回读、write-log 在途推导（含阶段 2 设计→正文→回执各点中断后 next/patrol/原样续写）、终结回执落盘未入账纯补账、迟到副本先 next 后 patrol 与完整闭环收尾、R5-H1 冻结与零 receipt-intents 落盘"""
    wl_path = h.loop_home / "write-log.jsonl"
    wl = JsonlWriteLogStore(wl_path)

    # 1) POST response dropped after persist -> immediate read-back converges in single call + R5-H1 freeze
    iss1, b1 = _open_b3_stage31(h, "V3-B3-1-故障1即时回读")
    rcpt1_file = h.write_md("b3_f1_rcpt", _receipt_with_reviews_md(reviews=1))
    h.forge.reload()
    h.forge.inject_fault(
        "add_comment",
        error="network",
        sent=True,
        persist_before_raise=True,
        match_issue=iss1,
        match_key="receipt:3.1#1",
        message="response dropped after persist",
    )
    p1 = h.cli("receipt", "--brief", b1["fq_key"], "--file", str(rcpt1_file), cwd_role=b1["workdir"])
    assert p1.returncode == 0, p1
    assert not _list_intents(h)
    assert reconcile_issue_write_log(h.issue_data(iss1), OWNER, write_log=wl) == []
    p1_dup = h.cli(
        "receipt", "--brief", b1["fq_key"], "--file", str(rcpt1_file), cwd_role=b1["workdir"], expect_ok=False
    )
    assert p1_dup.returncode == 1, p1_dup
    h.stop_delivered(b1["fq_key"])

    # 2) Partial review logged -> r2 network drop -> patrol/next wait cleanly -> verbatim resume -> late duplicate
    iss2, b2 = _open_b3_stage31(h, "V3-B3-1-子评论中断在途协同与迟到副本")
    h.ensure_pr(iss2, "3.1#1")
    rcpt2_file = h.write_md("b3_f2345_rcpt", _receipt_with_reviews_md(reviews=2))

    h.forge.reload()
    h.forge.inject_fault(
        "add_comment",
        error="network",
        sent=True,
        persist_before_raise=False,
        match_issue=iss2,
        match_key="review:3.1#1-r2",
        message="timeout sending review r2",
    )
    h.forge.inject_fault(
        "get_issue",
        error="network",
        sent=None,
        match_issue=iss2,
        after_calls=2,
        message="read-back timeout after review r2",
    )
    p2 = h.cli(
        "receipt", "--brief", b2["fq_key"], "--file", str(rcpt2_file), cwd_role=b2["workdir"], expect_ok=False
    )
    assert p2.returncode == 3, f"Expected rc=3 on dual drop, got {p2.returncode}: {p2.stderr}"
    h.forge.reload()
    assert all(r.get("remaining", 0) == 0 for r in h.forge.data.get("faults", [])), h.forge.data.get("faults")
    assert not _list_intents(h), "D4-A must never persist receipt-intents files"

    pat2 = h.patrol(iss2)
    assert pat2["findings"] == [], f"write-log in-flight review must not trigger patrol finding: {pat2}"
    nx2 = h.next(iss2)
    assert nx2["actions"] == [], f"write-log in-flight review must not emit stop/corrupt actions: {nx2}"
    assert nx2["patrol_needed"] is True and nx2["idle"] is False, nx2

    p4 = h.cli("receipt", "--brief", b2["fq_key"], "--file", str(rcpt2_file), cwd_role=b2["workdir"])
    assert p4.returncode == 0, p4
    assert not _list_intents(h)
    assert reconcile_issue_write_log(h.issue_data(iss2), OWNER, write_log=wl) == []

    h.stop_delivered(b2["fq_key"])
    h.drain_merge_auto_confirm(iss2, "3.1", 1)

    iss2_data = h.issue_data(iss2)
    r2_primary = next(
        c
        for c in iss2_data["comments"]
        if isinstance(parse_comment_record(c), dict) and parse_comment_record(c)["key"] == "review:3.1#1-r2"  # type: ignore[index]
    )
    r2_rec = parse_comment_record(r2_primary)
    assert isinstance(r2_rec, dict)
    dup_body = r2_primary["body"].replace(r2_rec["at"], "2026-04-20T00:00:05+00:00")
    h.forge.reload()
    dup_c = h.forge.add_comment(iss2, OWNER, dup_body)

    nx2_before_patrol = h.next(iss2)
    assert not any("corrupt" in str(a.get("key", "")) for a in nx2_before_patrol["actions"]), nx2_before_patrol
    assert any(a.get("type") == "开会话" and a.get("unit") == "4" for a in nx2_before_patrol["actions"]), nx2_before_patrol
    assert h.patrol(iss2)["findings"] == []
    entries2 = wl.load_issue_entries(iss2)
    assert entries2[dup_c["id"]].get("duplicate_delivery") is True
    assert entries2[dup_c["id"]].get("primary_comment_id") == r2_primary["id"]
    assert entries2[dup_c["id"]].get("semantic_hash") == comment_semantic_hash(r2_primary)

    # 3) Stage 2 strict write order (design:v2 -> update_issue body -> receipt:2#1):
    # interrupt after design:v2+body before receipt:2#1 -> patrol/next pass without false body_hash mismatch -> verbatim resume
    iss3 = h.new_issue("V3-B3-1-阶段2设计正文顺序中断与续写", with_design_record=True)
    h.record(
        "plan",
        iss3,
        _plan_md(
            1,
            [("2", "需求设计"), ("3.1", "阶段交付 1/1")],
            gates={"进入需求规划": "自动", "进入阶段交付": "自动"},
            confirm={"需求设计": "关", "测试期望": "关", "确认开工": "关", "合并进基线": "关"},
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss3, _run_md("on"), cwd_role=ROLE_PARTNER)
    b3 = h.drain_auto_open(iss3)
    assert b3["key"] == "brief:2#1", b3

    d3_file = h.write_md("b3_design_v2", FULL_DESIGN_MD + "\n## 补充变更\n阶段 2 细化。\n")
    rcpt3_file = h.write_md("b3_s2_rcpt", _receipt_done_md())

    h.forge.reload()
    h.forge.inject_fault(
        "add_comment",
        error="network",
        sent=False,
        persist_before_raise=False,
        match_issue=iss3,
        match_key="receipt:2#1",
    )
    p3_a = h.cli(
        "receipt",
        "--brief",
        b3["fq_key"],
        "--file",
        str(rcpt3_file),
        "--design-file",
        str(d3_file),
        cwd_role=b3["workdir"],
        expect_ok=False,
    )
    assert p3_a.returncode == 3, p3_a
    assert not _list_intents(h)
    assert h.patrol(iss3)["findings"] == []
    nx3_body = h.next(iss3)
    assert nx3_body["actions"] == [] and nx3_body["patrol_needed"] is True and nx3_body["idle"] is False, nx3_body

    p3_b = h.cli(
        "receipt",
        "--brief",
        b3["fq_key"],
        "--file",
        str(rcpt3_file),
        "--design-file",
        str(d3_file),
        cwd_role=b3["workdir"],
    )
    assert p3_b.returncode == 0, p3_b
    assert not _list_intents(h)
    assert reconcile_issue_write_log(h.issue_data(iss3), OWNER, write_log=wl) == []

    # 4) Terminal receipt landed unlogged (write-log read-only OSError) -> rc=3 -> verbatim retry pure backfill (0 new comments)
    iss3_retry, b3_retry = _open_b3_stage31(h, "V3-B3-1-终结回执已落盘未入账纯补账", with_stage4=False)
    rcpt3_retry_file = h.write_md(
        "b3_lu_retry_rcpt",
        "---\nstatus: 卡住\nreason: 争议\nchecks:\n  - {id: C1, ok: false, evidence: 终结回执纯补账验证}\n---\n卡住交回\n",
    )
    os.chmod(wl_path, 0o444)
    try:
        p3_lu = h.cli(
            "receipt", "--brief", b3_retry["fq_key"], "--file", str(rcpt3_retry_file),
            cwd_role=b3_retry["workdir"], expect_ok=False,
        )
    finally:
        os.chmod(wl_path, 0o644)
    assert p3_lu.returncode == 3, p3_lu
    assert not _list_intents(h)

    pre_lu_cids = [c["id"] for c in h.issue_data(iss3_retry)["comments"]]
    p3_lu_ok = h.cli(
        "receipt", "--brief", b3_retry["fq_key"], "--file", str(rcpt3_retry_file),
        cwd_role=b3_retry["workdir"],
    )
    assert p3_lu_ok.returncode == 0, p3_lu_ok
    assert "\t已恢复" in p3_lu_ok.stdout, p3_lu_ok.stdout
    post_lu_non_ledger = [
        c["id"] for c in h.issue_data(iss3_retry)["comments"]
        if not (isinstance(parse_comment_record(c), dict) and parse_comment_record(c).get("kind") == "ledger")  # type: ignore[union-attr]
    ]
    pre_lu_non_ledger = [
        c["id"] for c in h.issue_data(iss3_retry)["comments"]
        if c["id"] in pre_lu_cids and not (isinstance(parse_comment_record(c), dict) and parse_comment_record(c).get("kind") == "ledger")  # type: ignore[union-attr]
    ]
    assert post_lu_non_ledger == pre_lu_non_ledger
    assert reconcile_issue_write_log(h.issue_data(iss3_retry), OWNER, write_log=wl) == []

    p3_again = h.cli(
        "receipt", "--brief", b3_retry["fq_key"], "--file", str(rcpt3_retry_file),
        cwd_role=b3_retry["workdir"], expect_ok=False,
    )
    assert p3_again.returncode == 1, p3_again

    # 5) Retro 6#1 POST+readback dual drop -> rc=3 -> verbatim retry pure backfill rc=0
    iss4, b4 = _open_b3_stage31(h, "V3-B3-1-正常收尾复盘6#1双失联恢复", with_stage4=False, retro=True)
    h.cli("close", "--issue", iss4, "--result", "暂停", "--reason", "进入复盘测试在途恢复", cwd_role=ROLE_PARTNER)
    h.stop_delivered(b4["fq_key"])
    h.cli("close", "--action", f"close-step:{iss4}:close_issue", cwd_role=ROLE_SCHED)
    h.cli("close", "--action", f"close-step:{iss4}:label_retro", cwd_role=ROLE_SCHED)
    b6 = h.drain_auto_open(iss4)
    assert b6["key"] == "brief:6#1", b6

    rcpt6_file = h.write_md("b3_retro_6_rcpt", _receipt_done_md())
    h.forge.reload()
    h.forge.inject_fault(
        "add_comment",
        error="network",
        sent=True,
        persist_before_raise=True,
        match_issue=iss4,
        match_key="receipt:6#1",
        message="retro receipt response dropped after persist",
    )
    h.forge.inject_fault(
        "get_issue",
        error="network",
        sent=None,
        match_issue=iss4,
        after_calls=3,
        message="retro read-back failed",
    )
    p6_drop = h.cli(
        "receipt", "--brief", b6["fq_key"], "--file", str(rcpt6_file),
        cwd_role=b6["workdir"], expect_ok=False,
    )
    assert p6_drop.returncode == 3, p6_drop
    h.forge.reload()
    assert all(r.get("remaining", 0) == 0 for r in h.forge.data.get("faults", [])), h.forge.data.get("faults")

    p6_ok = h.cli("receipt", "--brief", b6["fq_key"], "--file", str(rcpt6_file), cwd_role=b6["workdir"])
    assert p6_ok.returncode == 0, p6_ok
    assert "\t已恢复" in p6_ok.stdout, p6_ok.stdout
    assert not _list_intents(h)
    assert reconcile_issue_write_log(h.issue_data(iss4), OWNER, write_log=wl) == []

    # 6) 迟到同语义副本经 patrol 归类后，stop -> merge -> close(完成) -> close_issue -> label_done 端到端闭环
    iss5, b5 = _open_b3_stage31(h, "V3-B3-1-迟到副本归类后完整闭环收尾", with_stage4=False, retro=False)
    h.ensure_pr(iss5, "3.1#1")
    rcpt5_file = h.write_md("b3_dup_close_rcpt", _receipt_with_reviews_md(reviews=2))
    h.forge.reload()
    h.forge.inject_fault(
        "add_comment",
        error="network",
        sent=True,
        persist_before_raise=False,
        match_issue=iss5,
        match_key="review:3.1#1-r2",
        message="timeout sending review r2 for closeout",
    )
    h.forge.inject_fault(
        "get_issue",
        error="network",
        sent=None,
        match_issue=iss5,
        after_calls=2,
        message="read-back timeout after review r2 for closeout",
    )
    p5_drop = h.cli(
        "receipt", "--brief", b5["fq_key"], "--file", str(rcpt5_file), cwd_role=b5["workdir"], expect_ok=False
    )
    assert p5_drop.returncode == 3, p5_drop
    assert not _list_intents(h)

    p5_resend = h.cli("receipt", "--brief", b5["fq_key"], "--file", str(rcpt5_file), cwd_role=b5["workdir"])
    assert p5_resend.returncode == 0, p5_resend

    iss5_data = h.issue_data(iss5)
    r2_primary5 = next(
        c
        for c in iss5_data["comments"]
        if isinstance(parse_comment_record(c), dict) and parse_comment_record(c)["key"] == "review:3.1#1-r2"  # type: ignore[index]
    )
    r2_rec5 = parse_comment_record(r2_primary5)
    assert isinstance(r2_rec5, dict)
    dup_body5 = r2_primary5["body"].replace(r2_rec5["at"], "2026-04-20T00:00:05+00:00")
    h.forge.reload()
    dup_c5 = h.forge.add_comment(iss5, OWNER, dup_body5)

    nx5_pre = h.next(iss5)
    assert not any("corrupt" in str(a.get("key", "")) for a in nx5_pre["actions"]), nx5_pre
    assert h.patrol(iss5)["findings"] == []
    entries5 = wl.load_issue_entries(iss5)
    assert entries5[dup_c5["id"]].get("duplicate_delivery") is True
    assert entries5[dup_c5["id"]].get("primary_comment_id") == r2_primary5["id"]

    h.stop_delivered(b5["fq_key"])
    h.drain_merge_auto_confirm(iss5, "3.1", 1)
    nx5_close = h.next(iss5)
    assert any(a["key"] == f"close:{iss5}:完成" for a in nx5_close["actions"]), nx5_close
    p5_cl = h.cli("close", "--action", f"close:{iss5}:完成", cwd_role=ROLE_SCHED)
    assert p5_cl.returncode == 0, p5_cl
    assert json.loads(p5_cl.stdout)["status"] == "新记" and json.loads(p5_cl.stdout)["key"] == "close:1", p5_cl.stdout
    p5_st_pre = json.loads(h.cli("status", "--issue", iss5, cwd_role=ROLE_SCHED).stdout)
    assert len(p5_st_pre) == 1 and p5_st_pre[0]["closed"] == "完成" and p5_st_pre[0]["lifecycle"] == "收尾中", p5_st_pre
    h.cli("close", "--action", f"close-step:{iss5}:close_issue", cwd_role=ROLE_SCHED)
    h.cli("close", "--action", f"close-step:{iss5}:label_done", cwd_role=ROLE_SCHED)
    final5 = h.issue_data(iss5)
    assert final5["state"] == "closed" and "loop:已结束" in final5["labels"], final5
    p5_st = h.cli("status", "--issue", iss5, cwd_role=ROLE_SCHED)
    assert json.loads(p5_st.stdout) == [], p5_st.stdout
    p5_wh = h.cli("where", "--issue", iss5, cwd_role=ROLE_SCHED)
    assert p5_wh.returncode == 0 and json.loads(p5_wh.stdout).get("issue") == iss5, p5_wh.stdout


def scenario_v3_b3_2_receipt_resume_tamper_stop_and_r5h4(h: Harness) -> None:
    """V3-B3-2: 中断后改输入返 rc=1；阶段 2 外部改正文返 rc=4；外部私塞孤儿评论返 rc=1 不洗白；在途子评论中断窗口夹入叫停/关单/redo 中止封口返 rc=4 零封口 POST；残留 receipt-intents/*.json 升级拦截；R5-H4 必跑回归；派生同步 403 返 rc=0+warning"""
    iss1 = h.new_issue("V3-B3-2-改输入与改正文拒收", with_design_record=True)
    h.record(
        "plan",
        iss1,
        _plan_md(
            1,
            [("2", "需求设计"), ("3.1", "阶段交付 1/1")],
            gates={"进入需求规划": "自动", "进入阶段交付": "自动"},
            confirm={"需求设计": "关", "测试期望": "关", "确认开工": "关", "合并进基线": "关"},
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss1, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss1)
    d1_file = h.write_md("b3_2_d1", FULL_DESIGN_MD + "\n## 补充设计\n阶段 2 新版\n")
    r1_file = h.write_md("b3_2_r1", _receipt_done_md())

    # Interrupt after design:v2 + body update, before receipt:2#1
    h.forge.reload()
    h.forge.inject_fault("add_comment", error="network", sent=False, match_issue=iss1, match_key="receipt:2#1")
    p_int = h.cli(
        "receipt",
        "--brief",
        b1["fq_key"],
        "--file",
        str(r1_file),
        "--design-file",
        str(d1_file),
        cwd_role=b1["workdir"],
        expect_ok=False,
    )
    assert p_int.returncode == 3, p_int

    # Modify design file -> semantic hash mismatch with logged design:v2 -> rc=1
    d1_mod = h.write_md("b3_2_d1_mod", FULL_DESIGN_MD + "\n## 补充设计\n额外修改设计\n")
    p_mod_d = h.cli(
        "receipt",
        "--brief",
        b1["fq_key"],
        "--file",
        str(r1_file),
        "--design-file",
        str(d1_mod),
        cwd_role=b1["workdir"],
        expect_ok=False,
    )
    assert p_mod_d.returncode == 1, p_mod_d

    # Keep design file identical, modify ONLY unsent receipt file -> plan_hash mismatch -> rc=1, 0 new comments
    pre_mod_r_cnt = len(h.issue_data(iss1)["comments"])
    r1_mod = h.write_md("b3_2_r1_mod", _receipt_done_md().replace("已完成", "偷偷改回执正文"))
    p_mod_r = h.cli(
        "receipt",
        "--brief",
        b1["fq_key"],
        "--file",
        str(r1_mod),
        "--design-file",
        str(d1_file),
        cwd_role=b1["workdir"],
        expect_ok=False,
    )
    assert p_mod_r.returncode == 1, p_mod_r
    assert len(h.issue_data(iss1)["comments"]) == pre_mod_r_cnt

    # External body tamper on Stage 2 -> matches neither design:v1 nor in-flight design:v2 -> rc=4
    h.forge.reload()
    h.forge.update_issue(iss1, body=FULL_DESIGN_MD + "\n外部私改正文\n")
    p_ext_body = h.cli(
        "receipt",
        "--brief",
        b1["fq_key"],
        "--file",
        str(r1_file),
        "--design-file",
        str(d1_file),
        cwd_role=b1["workdir"],
        expect_ok=False,
    )
    assert p_ext_body.returncode == 4, p_ext_body

    # Residual receipt-intents/*.json upgrade guard -> explicit rc=1
    legacy_dir = h.loop_home / "receipt-intents"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy_file = legacy_dir / "legacy-b3.json"
    legacy_file.write_text(json.dumps({"issue": iss1, "fq_brief": b1["fq_key"]}), encoding="utf-8")
    p_legacy = h.cli(
        "receipt",
        "--brief",
        b1["fq_key"],
        "--file",
        str(r1_file),
        "--design-file",
        str(d1_file),
        cwd_role=b1["workdir"],
        expect_ok=False,
    )
    assert p_legacy.returncode == 1 and "receipt-intents" in p_legacy.stderr, p_legacy
    legacy_file.unlink()

    # Design+body landed then external_close / patrol stop -> abort rc=4, 0 terminal receipt
    for body_stop_label, body_stop_kind in (("已写设计正文外部关单", "external_close"), ("已写设计正文巡检叫停", "patrol")):
        iss_bs = h.new_issue(f"V3-B3-2-{body_stop_label}", with_design_record=True)
        h.record(
            "plan",
            iss_bs,
            _plan_md(
                1,
                [("2", "需求设计"), ("3.1", "阶段交付 1/1")],
                gates={"进入需求规划": "自动", "进入阶段交付": "自动"},
                confirm={"需求设计": "关", "测试期望": "关", "确认开工": "关", "合并进基线": "关"},
                retro=False,
            ),
            cwd_role=ROLE_PARTNER,
        )
        h.record("run", iss_bs, _run_md("on"), cwd_role=ROLE_PARTNER)
        b_bs = h.drain_auto_open(iss_bs)
        h.forge.reload()
        h.forge.inject_fault("add_comment", error="network", sent=False, match_issue=iss_bs, match_key="receipt:2#1")
        p_bs_int = h.cli(
            "receipt", "--brief", b_bs["fq_key"], "--file", str(r1_file), "--design-file", str(d1_file),
            cwd_role=b_bs["workdir"], expect_ok=False,
        )
        assert p_bs_int.returncode == 3, p_bs_int
        if body_stop_kind == "external_close":
            h.forge.reload()
            h.forge.update_issue(iss_bs, state="closed")
        else:
            h.forge.reload()
            h.set_preferences(patrol={"unit_context_pct": 70})
            h.forge.set_session(b_bs["fq_key"], state="running", context_pct=88, turns=22)
            assert any(f.get("finding") == "上下文过长" for f in h.patrol(iss_bs)["findings"])

        pre_bs_cnt = len(h.issue_data(iss_bs)["comments"])
        p_bs_abort = h.cli(
            "receipt", "--brief", b_bs["fq_key"], "--file", str(r1_file), "--design-file", str(d1_file),
            cwd_role=b_bs["workdir"], expect_ok=False,
        )
        assert p_bs_abort.returncode == 4, p_bs_abort
        assert len(h.issue_data(iss_bs)["comments"]) == pre_bs_cnt
        assert "receipt:2#1" not in fold_issue(h.issue_data(iss_bs), OWNER).by_key

    # Foreign unlogged orphan review comment -> rejected rc=1
    iss_orp, b_orp = _open_b3_stage31(h, "V3-B3-2-外部孤儿评论拒收", with_stage4=False)
    orphan_rec = {
        "v": 1,
        "kind": "review",
        "key": "review:3.1#1-r1",
        "by": "阶段",
        "stage": "3.1",
        "attempt": 1,
        "refs": ["brief:3.1#1"],
        "round": 1,
        "pass": True,
        "blocking": 0,
        "at": "2026-04-20T00:00:00+00:00",
    }
    h.forge.reload()
    h.forge.add_comment(
        iss_orp,
        OWNER,
        render_record_comment(h.issue_data(iss_orp)["title"], orphan_rec, "外部私塞孤儿评审"),
    )
    r_orp_file = h.write_md("b3_2_orp_rcpt", _receipt_with_reviews_md(reviews=1))
    p_orp = h.cli(
        "receipt", "--brief", b_orp["fq_key"], "--file", str(r_orp_file), cwd_role=b_orp["workdir"], expect_ok=False
    )
    assert p_orp.returncode == 1, p_orp

    # Review sub-comment logged then patrol/external_close/redo -> abort rc=4, 0 terminal receipt
    for label, trigger_kind in (("patrol上下文过长", "patrol"), ("外部关单", "external_close"), ("plan_redo", "redo")):
        iss_s, b_s = _open_b3_stage31(h, f"V3-B3-2-中断叫停-{label}", with_stage4=False)
        rcpt_s = h.write_md(f"b3_2_stop_{trigger_kind}", _receipt_with_reviews_md(reviews=2))
        h.forge.reload()
        h.forge.inject_fault(
            "add_comment",
            error="network",
            sent=False,
            match_issue=iss_s,
            match_key="review:3.1#1-r2",
        )
        p_part = h.cli(
            "receipt", "--brief", b_s["fq_key"], "--file", str(rcpt_s), cwd_role=b_s["workdir"], expect_ok=False
        )
        assert p_part.returncode == 3, p_part

        if trigger_kind == "patrol":
            h.forge.reload()
            h.set_preferences(patrol={"unit_context_pct": 70})
            h.forge.set_session(b_s["fq_key"], state="running", context_pct=88, turns=25)
            pat_s = h.patrol(iss_s)
            assert any(f.get("finding") == "上下文过长" for f in pat_s["findings"]), pat_s
        elif trigger_kind == "external_close":
            h.forge.reload()
            h.forge.update_issue(iss_s, state="closed")
        elif trigger_kind == "redo":
            h.record(
                "plan",
                iss_s,
                _plan_md(
                    2,
                    [("3.1", "阶段交付重做")],
                    gates={"进入阶段交付": "自动"},
                    confirm={"确认开工": "关", "合并进基线": "关"},
                    redo=["3.1"],
                    retro=False,
                ),
                cwd_role=ROLE_PARTNER,
            )

        pre_comments = len(h.issue_data(iss_s)["comments"])
        p_abort = h.cli(
            "receipt", "--brief", b_s["fq_key"], "--file", str(rcpt_s), cwd_role=b_s["workdir"], expect_ok=False
        )
        assert p_abort.returncode == 4, f"{label} must abort with rc=4, got {p_abort.returncode}: {p_abort.stderr}"
        assert len(h.issue_data(iss_s)["comments"]) == pre_comments
        assert "receipt:3.1#1" not in fold_issue(h.issue_data(iss_s), OWNER).by_key

    # R5-H4 late delivery regression (0 partials -> late=True, rc=0)
    iss_h4, b_h4 = _open_b3_stage31(h, "V3-B3-2-R5H4迟到回执回归", with_stage4=False)
    h.forge.reload()
    h.set_preferences(patrol={"unit_context_pct": 70})
    h.forge.set_session(b_h4["fq_key"], state="running", context_pct=90, turns=30)
    assert any(f.get("finding") == "上下文过长" for f in h.patrol(iss_h4)["findings"])
    rcpt_h4 = h.write_md("b3_2_h4_rcpt", _receipt_with_reviews_md(reviews=2))
    p_h4 = h.cli("receipt", "--brief", b_h4["fq_key"], "--file", str(rcpt_h4), cwd_role=b_h4["workdir"])
    assert p_h4.returncode == 0, p_h4
    folded_h4 = fold_issue(h.issue_data(iss_h4), OWNER)
    att_h4 = folded_h4.unit_attempts["3.1"][1]
    assert att_h4.receipt is not None and att_h4.receipt.get("late") is True
    assert att_h4.reviews == []

    # Stage C derived sync 403 -> rc=0 + WARNING
    iss_c, b_c = _open_b3_stage31(h, "V3-B3-2-派生同步403告警", with_stage4=False)
    rcpt_c = h.write_md("b3_2_c_rcpt", _receipt_with_reviews_md(reviews=1))
    h.forge.reload()
    h.forge.inject_fault("update_issue", error="auth", match_issue=iss_c, message="403 label sync forbidden")
    p_c = h.cli("receipt", "--brief", b_c["fq_key"], "--file", str(rcpt_c), cwd_role=b_c["workdir"])
    assert p_c.returncode == 0, p_c
    assert "WARNING:" in p_c.stderr and f"loop sync --issue {iss_c}" in p_c.stderr, p_c.stderr


V3_CORE_SCENARIOS = [
    ("V3-M7", "V3-M7: 12 外环 + 1 可选内环槽位，子阶段覆盖、单串覆盖池型零泄漏、候选池/use 透传、非阶段零回退与 brief 零泄漏", scenario_v3_m7_models_no_stage_fallback),
    ("V3-B2", "V3-B2: Astra B2 — 完成收尾核对未停主线会话与可信 H6，放行跟进与暂停/放弃，收尾后 void 不破历史 D1", scenario_v3_b2_close_completion_checks_mainline_and_h6),
    ("V3-P12", "V3-P12: Opus 注记 12 — 切新血统关闭废弃旧开放 PR（含别名/已合保护/歧义告警）与 sync --cleanup-obsolete-prs 幂等补偿", scenario_v3_p12_new_lineage_closes_obsolete_open_prs),
    ("V3-B3-1", "V3-B3-1: Astra B3 — 5 类故障夹具、trusted_inflight（含 landed_unlogged）与 patrol/next/sync 协同、R5-H1 冻结", scenario_v3_b3_1_receipt_resume_faults_and_inflight_coop),
    ("V3-B3-2", "V3-B3-2: Astra B3 — 改输入/外部改正文/孤儿评论拒收、中断窗口叫停中止封口 rc=4、R5-H4 回归与派生同步 403", scenario_v3_b3_2_receipt_resume_tamper_stop_and_r5h4),
]
