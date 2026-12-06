"""Phase 3 deterministic R5 black-box contract scenarios (V3-M7, V3-B2, V3-P12).

Imported and executed by run_scenarios.py under the unconditional independent checker hook.
"""

from __future__ import annotations

from typing import Any

from gate.scenarios.run_scenarios import (
    OWNER,
    ROLE_PARTNER,
    ROLE_SCHED,
    Harness,
    _plan_md,
    _receipt_done_md,
    _receipt_stuck_md,
    _run_md,
)
from xxn_lite_loop.engine import fold_issue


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
    is_stage_role: bool = False,
) -> dict[str, Any]:
    """Verify Opus Note 7 for one role:
    1) stage-only config -> stage gets stage model, all other 4 roles get None (NEVER stage fallback).
    2) empty / whitespace / None values -> None.
    3) all 5 roles independently configured -> exact per-role model.
    Returns the positive-control action so the scenario can execute it.
    """
    # 1) Stage-only config (no fallback to models.stage for non-stage roles)
    h.update_config(models={"stage": "only-stage-model"})
    out_stage_only = h.next(iss)
    act_stage_only = _find_open_action(out_stage_only, unit_prefix=unit_prefix, session=role)
    expected_stage_only = "only-stage-model" if is_stage_role else None
    assert act_stage_only["model"] == expected_stage_only, (
        f"role={role}: stage-only config expected model={expected_stage_only!r}, got {act_stage_only['model']!r}"
    )

    # 2) Blank / whitespace / None values -> None
    h.update_config(
        models={
            "stage": "   ",
            "fix": "",
            "ruling": None,
            "follow": "\t ",
            "retro": "",
        }
    )
    out_blank = h.next(iss)
    act_blank = _find_open_action(out_blank, unit_prefix=unit_prefix, session=role)
    assert act_blank["model"] is None, f"role={role}: blank/None config expected model=None, got {act_blank['model']!r}"

    # 3) All five roles independently configured -> exact positive control
    h.update_config(
        models={
            "stage": "m-stage",
            "fix": "m-fix",
            "ruling": "m-ruling",
            "follow": "m-follow",
            "retro": "m-retro",
        }
    )
    out_pos = h.next(iss)
    act_pos = _find_open_action(out_pos, unit_prefix=unit_prefix, session=role)
    assert act_pos["model"] == expected_configured, (
        f"role={role}: full models config expected {expected_configured!r}, got {act_pos['model']!r}"
    )
    return act_pos


# ===========================================================================
# V3-M7: Opus Note 7 — Unconfigured role model falls back to host default (None)
# ===========================================================================

def scenario_v3_m7_models_no_stage_fallback(h: Harness) -> None:
    """V3-M7: 五角色各自独立非空正对照 + 仅配 stage 其余四角色返 model=None + 空串/空白/None 返 None"""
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

    # 1) Role 阶段 (stage)
    act_stage = _assert_role_model_matrix(
        h, iss, role="阶段", unit_prefix="3.1", expected_configured="m-stage", is_stage_role=True
    )
    b31 = h.execute_action(act_stage)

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
        h, iss, role="裁决", unit_prefix="裁决:", expected_configured="m-ruling"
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

    # Open stage 4 and report a fixable problem P1 -> triggers 3.修-b1#1 (role 修复)
    out_before_4 = h.next(iss)
    for act in out_before_4["actions"]:
        if act["type"] == "记确认（自动通过）":
            h.execute_action(act)
    b4 = h.execute_action(_find_open_action(h.next(iss), unit_prefix="4", session="阶段"))
    stage4_problem_md = """---
status: 完成
result: 有问题
checks:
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
    h.submit_receipt(b4["fq_key"], stage4_problem_md, workdir=b4["workdir"])

    # 4) Role 修复 (fix)
    act_fix = _assert_role_model_matrix(
        h, iss, role="修复", unit_prefix="3.修-", expected_configured="m-fix"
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
    """V3-B2: 末阶段未 stop 拒收完成；stop 后允许；Git stopped 但宿主仍在跑拒收；H6 不可用拒收并发 host-unavailable；跟进在跑允许完成；暂停/放弃允许主线在跑收尾；收尾后 void 不破坏历史 D1"""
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
        "---\nstatus: 完成\nresult: 通过\nchecks:\n  - id: C1\n    ok: true\n    evidence: 全部通过\n---\n阶段 4 通过",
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

    # 3) H6 unavailable (sessions=None) -> close(result="完成") rejected (rc=1) AND next() emits host-unavailable bell (NOT 记收尾)
    h.forge.reload()
    saved_sessions = dict(h.forge.data.get("sessions") or {})
    h.forge.data["sessions"] = None
    h.forge.save()

    pre_count3 = len(h.issue_data(iss1)["comments"])
    proc_h6_none = h.cli(
        "close",
        "--issue",
        iss1,
        "--result",
        "完成",
        "--reason",
        "H6不可用尝试完成",
        cwd_role=ROLE_PARTNER,
        expect_ok=False,
    )
    assert proc_h6_none.returncode == 1, proc_h6_none
    assert len(h.issue_data(iss1)["comments"]) == pre_count3

    out_h6_none = h.next(iss1)
    assert not any(a.get("type") == "记收尾" for a in out_h6_none["actions"]), out_h6_none
    h6_bells = [
        a
        for a in out_h6_none["actions"]
        if a.get("type") == "记门铃并敲门铃" and str(a.get("for", "")).startswith("host-unavailable:")
    ]
    assert len(h6_bells) == 1, f"Expected host-unavailable bell when H6 is None, got: {out_h6_none}"
    # Execute host-unavailable bell once (新记), then replay the exact same --action (must return 已存在, NOT 已失效)
    bell_act_key = h6_bells[0]["key"]
    proc_bell1 = h.cli("record", "bell", "--action", bell_act_key, cwd_role=ROLE_SCHED)
    assert "\t新记" in proc_bell1.stdout, proc_bell1.stdout
    proc_bell2 = h.cli("record", "bell", "--action", bell_act_key, cwd_role=ROLE_SCHED)
    assert "\t已存在" in proc_bell2.stdout, proc_bell2.stdout
    out_h6_wait = h.next(iss1)
    assert out_h6_wait["actions"] == [], out_h6_wait
    assert any(
        w.get("on") == "搭档" and f"bell:{bell_act_key}" in str(w.get("ref", ""))
        for w in out_h6_wait["waiting"]
    ), out_h6_wait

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

    # Record a post-close bell and void it via confirmed `loop void` -> historical D1 stays intact
    bell_proc = h.record(
        "bell",
        iss1,
        "---\nto: 搭档\nfor: post-close-note\n---\n收尾后提醒",
        cwd_role=ROLE_SCHED,
    )
    assert bell_proc.returncode == 0
    folded_post = fold_issue(h.issue_data(iss1), OWNER)
    bell_cid = folded_post.comment_id_by_key["bell:post-close-note"]
    h.cli("void", "--issue", iss1, "--comment", str(bell_cid), "--reason", "确认作废收尾后无关提醒", cwd_role=ROLE_PARTNER)
    out_after_void = h.next(iss1)
    assert any(w.get("brief") == "brief:6#1" for w in out_after_void["waiting"]), out_after_void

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


V3_CORE_SCENARIOS = [
    ("V3-M7", "V3-M7: Opus 注记 7 — models 五角色独立正对照、仅配 stage 其余返 None、空串/空白/None 返 None", scenario_v3_m7_models_no_stage_fallback),
    ("V3-B2", "V3-B2: Astra B2 — 完成收尾核对未停主线会话与可信 H6，放行跟进与暂停/放弃，收尾后 void 不破历史 D1", scenario_v3_b2_close_completion_checks_mainline_and_h6),
]
