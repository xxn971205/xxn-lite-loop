"""R5 black-box contract scenarios covering every R5 ID:
R5-S1, R5-S2 (incl. exhaustive counterexample fixes), R5-H1..H5, R5-R1..R11, R5-P1..P4.

Imported and executed by run_scenarios.py under the unconditional independent checker hook.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from gate.scenarios.run_scenarios import (
    FULL_DESIGN_MD,
    OWNER,
    ROLE_PARTNER,
    ROLE_PATROL,
    ROLE_SCHED,
    Harness,
    _confirm_md,
    _plan_md,
    _receipt_done_md,
    _receipt_fix_md,
    _receipt_stuck_md,
    _ruling_md,
    _run_md,
)
from xxn_lite_loop.engine import fold_issue, is_unit_done
from xxn_lite_loop.engine.policies import is_merge_ask_superseded
from xxn_lite_loop.paths import canonicalize_posix_path, to_windows_extended_path
from xxn_lite_loop.schema import pr_token
from xxn_lite_loop.write_log import reconcile_issue_write_log


def _open_stage31(h: Harness, title: str, **plan_kw: Any) -> tuple[str, dict[str, Any]]:
    iss = h.new_issue(title, with_design_record=True)
    gates = {"进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动", **(plan_kw.pop("gates", {}) or {})}
    confirm = {"确认开工": "关", **(plan_kw.pop("confirm", {}) or {})}
    stages = plan_kw.pop("stages", [("3.1", "阶段交付 1/1")])
    h.record("plan", iss, _plan_md(1, stages, gates=gates, confirm=confirm, **plan_kw), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b = h.drain_auto_open(iss)
    return iss, b


# ===========================================================================
# R5-S1: Single delivery interface for work/ruling sessions + Fold Pass 2b
# ===========================================================================

def scenario_r5_s1_single_delivery_and_fold_pass2b(h: Harness) -> None:
    """R5-S1: 工作会话全周期只允许调用一次 loop receipt/ruling（原子拆出 design/reviews/problems），禁私调独立写命令，折叠拦截孤儿记录与裁决 ask"""
    iss = h.new_issue("R5-S1-单一交回入口", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(
            1,
            [("2", "需求规划"), ("3.1", "阶段交付 1/1"), ("4", "环境验证")],
            gates={"进入需求规划": "自动", "进入阶段交付": "自动", "进入环境验证": "自动"},
            confirm={"需求设计": "关", "测试期望": "关", "确认开工": "关", "合并进基线": "关"},
            review_limit=3,
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    # 1) Stage 2: work session cannot call loop design / loop problem / loop ask / loop record design directly
    b2 = h.execute_action(h.next(iss)["actions"][0])
    assert b2["key"] == "brief:2#1"
    updated_design = FULL_DESIGN_MD + "\n- AC-3 阶段2随回执补充的验收标准\n"
    df = h.write_md("stage2_design", updated_design)
    h.record_design(iss, updated_design, cwd_role=b2["workdir"], expect_ok=False)
    h.record("design", iss, updated_design, stage="2", attempt=1, cwd_role=b2["workdir"], expect_ok=False)
    h.submit_problem(b2["fq_key"], "---\npid: P1\ntriage: 修\nstate: 待修\nbaseline: s1\n---\nx", workdir=b2["workdir"], expect_ok=False)
    h.submit_ask(b2["fq_key"], "---\ntopic: 待您裁决\nrecommendation: 返工\n---\nx", workdir=b2["workdir"], expect_ok=False)

    # Stage 2 delivers atomically via `loop receipt --design-file ...`
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"], design_file=df)
    assert "AC-3" in h.issue_data(iss)["body"], h.issue_data(iss)["body"]
    folded = fold_issue(h.issue_data(iss), OWNER)
    assert folded.design is not None and folded.design["version"] == 2 and folded.design["by"] == "阶段", folded.design

    # Drain auto-confirms for stage 2 + open 3.1#1
    h.drain_actions(iss)
    b31_wd = h.legacy_workdir(iss, "3.1", 1)
    b31_fq = f"{iss}:brief:3.1#1"

    # 2) Stage 3.1: bundled reviews (r1 fail -> r2 pass) + forbids direct loop record review
    h.record("review", iss, "---\nround: 1\npass: false\nblocking: 1\n---\nx", stage="3.1", attempt=1, cwd_role=b31_wd, expect_ok=False)
    h.submit_receipt(
        b31_fq,
        _receipt_done_md(
            reviews=[
                {
                    "round": 1,
                    "pass": False,
                    "blocking": 1,
                    "blocking_items": [{"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial"}],
                    "summary": "首轮阻塞",
                },
                {"round": 2, "pass": True, "blocking": 0, "summary": "二轮清零"},
            ]
        ),
        workdir=b31_wd,
    )
    h.drain_merge_auto_confirm(iss, "3.1", 1)

    # 3) Stage 4: bundled problems + ruling recommendation carried into scheduler ask:待您裁决
    b4 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(result="有问题", problems=[{"pid": "P1", "triage": "有争议", "state": "待修", "baseline": "s1", "body": "争议"}]),
        workdir=b4["workdir"],
    )
    rb = h.execute_action(h.next(iss)["actions"][0])
    h.submit_ruling(
        rb["fq_key"],
        '---\noutcome: 超出授权\ninstructions: "建议选不修"\nrecommendation: 不修\n---\n超权',
        workdir=rb["workdir"],
    )
    out_ask = h.next(iss)
    assert out_ask["actions"][0]["type"] == "记待您确认并敲搭档" and out_ask["actions"][0]["recommendation"] == "不修", out_ask
    ak = h.execute_action(out_ask["actions"][0])["ask_key"]
    assert fold_issue(h.issue_data(iss), OWNER).asks[ak]["recommendation"] == "不修"

    # 4) Fold Pass 2b: orphan review without subsequent receipt & forged by=裁决 ask caught as CorruptedRecord -> A1
    iss2, b31_2 = _open_stage31(h, "R5-S1-孤儿评审与裁决ask拦截", retro=False)
    orphan_rev = {
        "v": 1, "kind": "review", "key": "review:3.1#1-r1", "by": "阶段",
        "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"],
        "round": 1, "pass": True, "blocking": 0, "at": "2026-12-05T00:00:00+08:00",
    }
    h.inject_external_comment(iss2, OWNER, f"<!-- loop:v1\n{json.dumps(orphan_rev, ensure_ascii=False)}\n-->")
    f2 = fold_issue(h.issue_data(iss2), OWNER)
    assert f2.corrupted, "孤儿 review 必须被 Pass 2b 判为坏记录"
    a_stop = h.next(iss2)["actions"][0]
    assert a_stop["type"] == "结束会话", a_stop
    h.execute_action(a_stop)
    a_bell = h.next(iss2)["actions"][0]
    assert a_bell["type"] == "记门铃并敲门铃" and a_bell["to"] == "搭档" and "corrupt" in a_bell["for"], a_bell

    iss3, b31_3 = _open_stage31(h, "R5-S1-裁决自记ask判坏", retro=False)
    h.submit_receipt(b31_3["fq_key"], _receipt_stuck_md("争议"), workdir=b31_3["workdir"])
    rb3 = h.execute_action(h.next(iss3)["actions"][0])
    h.submit_ruling(rb3["fq_key"], '---\noutcome: 超出授权\ninstructions: "请决定"\n---\n', workdir=rb3["workdir"])
    forged_ask = {
        "v": 1, "kind": "ask", "key": f"ask:待您裁决:裁决:receipt:3.1#1#1", "by": "裁决",
        "stage": "裁决:receipt:3.1#1", "attempt": 1, "refs": [rb3["key"]],
        "topic": "待您裁决", "options": ["返工", "放行", "改计划", "收尾（暂停）", "收尾（放弃）"],
        "recommendation": "返工", "at": "2026-12-05T00:00:00+08:00",
    }
    h.inject_external_comment(iss3, OWNER, f"<!-- loop:v1\n{json.dumps(forged_ask, ensure_ascii=False)}\n-->")
    f3 = fold_issue(h.issue_data(iss3), OWNER)
    assert f3.corrupted, "by=裁决 的 ask 必须被判为坏记录"
    out3 = h.next(iss3)
    assert out3["actions"][0]["type"] == "记门铃并敲门铃" and out3["actions"][0]["to"] == "搭档", out3


# ===========================================================================
# R5-S2: Halt on contradiction + exhaustive report counterexample fixes
# ===========================================================================

def scenario_r5_s2_contradiction_and_exhaustive_fixes(h: Harness) -> None:
    """R5-S2: 宿主与Git矛盾立即停下敲搭档；run=off不掩盖强制结束；强制结束优先于1次偏离提醒；跟进停跟无活锁"""
    # 1) Host contradiction A: stopped in Git, still running on host -> host-contradict bell, halts progression
    iss1, b1 = _open_stage31(h, "R5-S2-stopped后宿主仍在跑", retro=False)
    h.submit_receipt(b1["fq_key"], _receipt_done_md(), workdir=b1["workdir"])
    # Simulate host still running after stopped was recorded
    h.set_host_session(b1["fq_key"], state="running")
    out1 = h.next(iss1)
    assert len(out1["actions"]) == 1 and out1["actions"][0]["type"] == "记门铃并敲门铃" and "host-contradict" in out1["actions"][0]["for"], out1
    h.execute_action(out1["actions"][0])
    out1_w = h.next(iss1)
    assert out1_w["actions"] == [] and any(w["on"] == "搭档" for w in out1_w["waiting"]), out1_w
    # Clear host contradiction -> resumes cleanly
    h.set_host_session(b1["fq_key"], state="exited", exit_reason="cleaned")
    h.drain_merge_auto_confirm(iss1, "3.1", 1)

    # 2) Host contradiction B: host has running session without brief in Git -> host-contradict bell
    iss2 = h.new_issue("R5-S2-宿主无简报幽灵会话", with_design_record=True)
    h.record("plan", iss2, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss2, _run_md("on"), cwd_role=ROLE_PARTNER)
    h.set_host_session(f"{iss2}:brief:3.1#1", state="running")
    out2 = h.next(iss2)
    assert len(out2["actions"]) == 1 and out2["actions"][0]["type"] == "记门铃并敲门铃" and "host-contradict" in out2["actions"][0]["for"], out2

    # 3) Exhaustive fix 1: run=off MUST NOT mask forced 结束会话 (delivered-unstopped & 2nd drift & deleted stage)
    iss3, b3 = _open_stage31(h, "R5-S2-停工不掩盖强制结束", retro=False)
    h.record("run", iss3, _run_md("off"), cwd_role=ROLE_PARTNER)
    h.submit_receipt(b3["fq_key"], _receipt_done_md(), workdir=b3["workdir"], auto_stop=False)
    out3 = h.next(iss3)
    assert len(out3["actions"]) == 1 and out3["actions"][0]["type"] == "结束会话" and out3["actions"][0]["key"] == f"stop:{iss3}:3.1#1", out3
    h.execute_action(out3["actions"][0])
    assert h.next(iss3)["actions"] == []  # paused -> no merge/confirm while run=off

    # 4) Exhaustive fix 2: forced stop takes priority over 1st-drift patrol-warn
    iss4, b4 = _open_stage31(h, "R5-S2-强制结束优先于偏离提醒", retro=False)
    h.record("patrol", iss4, f'---\nfinding: 偏离\ntarget: {b4["key"]}\nevidence: "1次偏离"\n---\n偏离', stage="3.1", attempt=1, cwd_role=ROLE_PATROL)
    h.record("patrol", iss4, f'---\nfinding: 上下文过长\ntarget: {b4["key"]}\nevidence: "85%"\n---\n超限', stage="3.1", attempt=1, cwd_role=ROLE_PATROL)
    out4 = h.next(iss4)
    assert len(out4["actions"]) == 1 and out4["actions"][0]["type"] == "结束会话", out4

    # 5) Exhaustive fix 3: follow 停跟 does NOT livelock when partner already recorded follow(停)
    iss5 = h.new_issue("R5-S2-停跟不活锁", with_design_record=True)
    h.record("plan", iss5, _plan_md(1, [("4", "环境验证")], gates={"进入环境验证": "停"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss5, _run_md("on"), cwd_role=ROLE_PARTNER)
    h.record("follow", iss5, '---\naction: 开始\ngroup: "G"\n---\n开跟进', cwd_role=ROLE_PARTNER)
    # Execute gate ask + open follow#1
    out5_init = h.next(iss5)
    for a in out5_init["actions"]:
        h.execute_action(a)
    for att in (1, 2):
        fk = f"{iss5}:brief:跟进#{att}"
        h.crash_host_session(fk)
        h.record("patrol", iss5, f'---\nfinding: 失联\ntarget: brief:跟进#{att}\nevidence: "lost{att}"\n---\n', stage="跟进", attempt=att, cwd_role=ROLE_PATROL)
        h.execute_action([a for a in h.next(iss5)["actions"] if a["type"] == "结束会话"][0])
        if att == 1:
            h.execute_action([a for a in h.next(iss5)["actions"] if a["type"] == "开会话"][0])
    # Open follow ruling
    rb5 = h.execute_action([a for a in h.next(iss5)["actions"] if a.get("session") == "裁决"][0])
    h.submit_ruling(rb5["fq_key"], '---\noutcome: 超出授权\ninstructions: "建议停跟"\nrecommendation: 停跟\n---\n', workdir=rb5["workdir"])
    ak5 = h.execute_action([a for a in h.next(iss5)["actions"] if a.get("topic") == "待您裁决"][0])["ask_key"]
    # Partner already recorded follow(停) BEFORE user answers 停跟
    h.record("follow", iss5, '---\naction: 停\ngroup: "G"\n---\n提前停跟', cwd_role=ROLE_PARTNER)
    h.record("confirm", iss5, _confirm_md(choice="停跟"), refs=[ak5], cwd_role=ROLE_PARTNER)
    # Next MUST NOT emit follow_stop_record again (no livelock!)
    out5_after = h.next(iss5)
    assert not any(a.get("step") == "follow_stop_record" for a in out5_after["actions"]), out5_after


# ===========================================================================
# R5-H1: Atomic writes (0 writes on rc!=0) & Post-delivery write freeze
# ===========================================================================

def scenario_r5_h1_atomic_and_freeze(h: Harness) -> None:
    """R5-H1: 交回即冻结（二次交回拒收 rc=1 非幂等）、校验失败零半截写入（含 issue body 不变）"""
    iss = h.new_issue("R5-H1-原子性与交回冻结", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(1, [("2", "需求规划", ["检查1", "检查2"])], gates={"进入需求规划": "自动"}, confirm={"需求设计": "关", "测试期望": "关"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b2 = h.execute_action(h.next(iss)["actions"][0])

    orig_body = h.issue_data(iss)["body"]
    orig_comments = len(h.issue_data(iss)["comments"])
    new_design = FULL_DESIGN_MD + "\n- AC-BAD 不应写入正文\n"
    df = h.write_md("bad_design", new_design)

    # Atomic failure: valid design file + INVALID receipt (missing C2) -> rc=1, body unchanged, 0 comments written!
    h.submit_receipt(b2["fq_key"], _receipt_done_md(num_checks=1), workdir=b2["workdir"], design_file=df, expect_ok=False)
    assert h.issue_data(iss)["body"] == orig_body
    assert len(h.issue_data(iss)["comments"]) == orig_comments

    # Valid receipt -> succeeds
    h.submit_receipt(b2["fq_key"], _receipt_done_md(num_checks=2), workdir=b2["workdir"], auto_stop=False)
    # Second receipt on same brief -> MUST fail with rc=1 (NO idempotent 已存在!)
    proc_dup = h.submit_receipt(b2["fq_key"], _receipt_done_md(num_checks=2), workdir=b2["workdir"], auto_stop=False, expect_ok=False)
    assert proc_dup.returncode != 0 and "已存在" not in proc_dup.stdout, (proc_dup.stdout, proc_dup.stderr)

    # Same for ruling: second ruling returns rc=1
    iss2, b31 = _open_stage31(h, "R5-H1-裁决二次交回拒收", retro=False)
    h.submit_receipt(b31["fq_key"], _receipt_stuck_md("争议"), workdir=b31["workdir"])
    rb = h.execute_action(h.next(iss2)["actions"][0])
    h.submit_ruling(rb["fq_key"], '---\noutcome: 返工\ninstructions: "返工"\n---\n', workdir=rb["workdir"], auto_stop=False)
    proc_r2 = h.submit_ruling(rb["fq_key"], '---\noutcome: 返工\ninstructions: "返工"\n---\n', workdir=rb["workdir"], auto_stop=False, expect_ok=False)
    assert proc_r2.returncode != 0 and "已存在" not in proc_r2.stdout, (proc_r2.stdout, proc_r2.stderr)


# ===========================================================================
# R5-H2 & R5-H5: Explicit loop stop after delivery + I8 + stop-fail
# ===========================================================================

def scenario_r5_h2_h5_explicit_stop_after_delivery(h: Harness) -> None:
    """R5-H2/R5-H5: 交回后宿主仍 running，必须先 loop stop 记 stopped 再推进/开下个主线；stop 竞态仍为新记；stop-fail 挡推进"""
    iss, b31 = _open_stage31(h, "R5-H2-交回后显式停会话", stages=[("3.1", "交付1"), ("3.2", "交付2")], retro=False)
    # 1) Submit receipt WITHOUT auto_stop -> host MUST still be running!
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"], auto_stop=False)
    h.forge.reload()
    assert h.forge.get_session(b31["fq_key"])["state"] == "running"

    # loop next MUST emit 结束会话 FIRST (NOT auto-confirm / merge / open 3.2!)
    out1 = h.next(iss)
    assert len(out1["actions"]) == 1 and out1["actions"][0]["type"] == "结束会话" and out1["actions"][0]["key"] == f"stop:{iss}:3.1#1", out1
    assert not any(w.get("on") == "会话" for w in out1["waiting"]), out1

    # 2) Simulate stop_fail=True on delivered-unstopped session -> blocks progression & waits on BOTH 搭档 and 会话
    h.set_host_session(b31["fq_key"], stop_fail=True)
    res_fail = h.execute_action(out1["actions"][0])
    assert res_fail["stopped"] is False and res_fail["stop_fail"] is True, res_fail
    out_w = h.next(iss)
    assert out_w["actions"] == [] and out_w["idle"] is False and out_w["patrol_needed"] is True, out_w
    assert any(w["on"] == "搭档" for w in out_w["waiting"]) and any(w["on"] == "会话" for w in out_w["waiting"]), out_w

    # Fix host + void bell:stop-fail -> stop succeeds -> merges -> opens 3.2#1
    h.set_host_session(b31["fq_key"], stop_fail=False)
    bell_cid = fold_issue(h.issue_data(iss), OWNER).comment_id_by_key[f"bell:stop-fail:{iss}:3.1#1"]
    h.cli("void", "--issue", iss, "--comment", str(bell_cid), "--reason", "修复宿主", cwd_role=ROLE_PARTNER)
    assert h.execute_action(h.next(iss)["actions"][0])["stopped"] is True
    h.drain_merge_auto_confirm(iss, "3.1", 1)

    # 3) R5-H5 race: patrol triggers stop action, then session races to submit receipt BEFORE loop stop executes ->
    #    `loop stop --action` MUST STILL execute as 新记 (NOT 已失效!)
    b32 = h.execute_action(h.next(iss)["actions"][0])
    h.set_preferences(patrol={"unit_context_pct": 70})
    h.set_host_session(b32["fq_key"], context_pct=85)
    h.patrol(iss)
    stop_act = h.next(iss)["actions"][0]
    assert stop_act["type"] == "结束会话", stop_act
    # Race: session submits receipt before scheduler runs stop_act
    h.submit_receipt(b32["fq_key"], _receipt_done_md(), workdir=b32["workdir"], auto_stop=False)
    res_race_stop = h.execute_action(stop_act)
    assert res_race_stop["status"] == "新记" and res_race_stop["stopped"] is True, res_race_stop


# ===========================================================================
# R5-H3: Brief without host session -> waiting(on="巡检") + grace window
# ===========================================================================

def scenario_r5_h3_missing_host_session_and_grace(h: Harness) -> None:
    """R5-H3: 简报存在但宿主未见运行中会话→next 报 waiting(on=巡检) 不傻等；patrol 遵循宽限期与 --ignore-grace"""
    iss, b1 = _open_stage31(h, "R5-H3-宿主缺失等巡检与宽限期", retro=False)
    # Remove host session completely (simulating scheduler crash between loop brief and host launch)
    h.forge.reload()
    h.forge.delete_session(b1["fq_key"])

    out = h.next(iss)
    assert out["actions"] == [] and out["patrol_needed"] is True and out["idle"] is False, out
    assert len(out["waiting"]) == 1 and out["waiting"][0]["on"] == "巡检" and out["waiting"][0]["brief"] == "brief:3.1#1", out

    # Configure grace window = 300s -> normal patrol respects grace (0 findings)
    h.set_preferences(patrol={"grace_seconds": 300})
    p_grace = h.patrol(iss)
    assert p_grace["findings"] == [], p_grace

    # --ignore-grace immediately records patrol(失联)
    p_force = h.patrol(iss, ignore_grace=True)
    assert any(r["finding"] == "失联" and r["target"] == "brief:3.1#1" for r in p_force["findings"]), p_force
    a_stop = h.next(iss)["actions"][0]
    assert a_stop["type"] == "结束会话", a_stop
    h.execute_action(a_stop)
    assert h.next(iss)["actions"][0]["attempt"] == 2


# ===========================================================================
# R5-H4: Late delivery after stop trigger -> discarded, original disposition wins
# ===========================================================================

def scenario_r5_h4_late_delivery_discarded(h: Harness) -> None:
    """R5-H4: 停止触发条件已存在后的迟到回执仅留痕并冻结，不写附带 design/reviews/problems，不推进单元，停会话后执行原定处置"""
    # Case A: 上下文过长 before stage 2 receipt with --design-file
    iss1 = h.new_issue("R5-H4-上下文过长后迟到回执", with_design_record=True)
    h.record("plan", iss1, _plan_md(1, [("2", "需求规划")], gates={"进入需求规划": "自动"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss1, _run_md("on"), cwd_role=ROLE_PARTNER)
    b2 = h.execute_action(h.next(iss1)["actions"][0])
    orig_body = h.issue_data(iss1)["body"]

    h.record("patrol", iss1, f'---\nfinding: 上下文过长\ntarget: {b2["key"]}\nevidence: "85%"\n---\n超限', stage="2", attempt=1, cwd_role=ROLE_PATROL)
    df = h.write_md("late_design", FULL_DESIGN_MD + "\n- AC-LATE 不应落库\n")
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"], design_file=df, auto_stop=False)

    # Late receipt MUST NOT mutate issue body or write design:v2!
    assert h.issue_data(iss1)["body"] == orig_body
    folded1 = fold_issue(h.issue_data(iss1), OWNER)
    assert folded1.design["version"] == 1
    assert folded1.unit_attempts["2"][1].late_delivery is True
    # Session is frozen after late receipt
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"], auto_stop=False, expect_ok=False)
    # After loop stop -> original handover opens 2#2 (NOT 需求设计 ask!)
    h.stop_delivered(b2["fq_key"])
    act_next = h.next(iss1)["actions"][0]
    assert act_next["type"] == "开会话" and act_next["unit"] == "2" and act_next["attempt"] == 2, act_next

    # Case B: 2nd 偏离 before stage 3.1 receipt with reviews -> reviews NOT written, opens ruling after stop
    iss2, b31 = _open_stage31(h, "R5-H4-二次偏离后迟到回执", retro=False)
    h.record("patrol", iss2, f'---\nfinding: 偏离\ntarget: {b31["key"]}\nevidence: "1"\n---\n', stage="3.1", attempt=1, cwd_role=ROLE_PATROL)
    h.execute_action(h.next(iss2)["actions"][0])  # warn bell
    h.record("patrol", iss2, f'---\nfinding: 偏离\ntarget: {b31["key"]}\nevidence: "2"\n---\n', stage="3.1", attempt=1, cwd_role=ROLE_PATROL)
    h.submit_receipt(
        b31["fq_key"],
        _receipt_done_md(reviews=[{"round": 1, "pass": True, "blocking": 0, "summary": "迟到评审"}]),
        workdir=b31["workdir"],
    )
    folded2 = fold_issue(h.issue_data(iss2), OWNER)
    assert folded2.unit_attempts["3.1"][1].reviews == []
    assert folded2.unit_attempts["3.1"][1].late_delivery is True
    act_r = h.next(iss2)["actions"][0]
    assert act_r["type"] == "开会话" and act_r["session"] == "裁决" and act_r["unit"].startswith("裁决:patrol:"), act_r


# ===========================================================================
# R5-R1: loop close --result 完成 strict D1 precondition check
# ===========================================================================

def scenario_r5_r1_close_done_preconditions(h: Harness) -> None:
    """R5-R1: loop close --result 完成 对搭档与调度一律强校验 D1 全部前置条件（阶段做完/无待修问题/设计无未确认变更/无坏记录与对账不符），暂停/放弃不受限"""
    iss, b31 = _open_stage31(h, "R5-R1-结单前置条件强校验", stages=[("3.1", "交付"), ("4", "环境验证")], retro=False)
    # 1) Unfinished stage -> result=完成 rejected for partner
    h.cli("close", "--issue", iss, "--result", "完成", "--reason", "提前完成", cwd_role=ROLE_PARTNER, expect_ok=False)

    # Complete 3.1, enter 4, report pending problem P1 -> result=完成 rejected
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"])
    h.drain_merge_auto_confirm(iss, "3.1", 1)
    b4 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(result="有问题", problems=[{"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "p1"}]),
        workdir=b4["workdir"],
    )
    h.cli("close", "--issue", iss, "--result", "完成", "--reason", "有待修问题", cwd_role=ROLE_PARTNER, expect_ok=False)

    # Fix P1, pass 4#2 -> now edit design (unconfirmed R5-R11 change) -> result=完成 rejected!
    fb = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(fb["fq_key"], _receipt_fix_md({"P1": "修好"}), workdir=fb["workdir"])
    h.drain_merge_auto_confirm(iss, "3.修-B1", 1)
    b4_2 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(
        b4_2["fq_key"],
        _receipt_done_md(result="通过", problems=[{"pid": "P1", "triage": "修", "state": "已复测", "baseline": "s2", "body": "ok"}]),
        workdir=b4_2["workdir"],
    )
    h.record_design(iss, FULL_DESIGN_MD + "\n- AC-99 未确认设计变更\n")
    h.cli("close", "--issue", iss, "--result", "完成", "--reason", "设计未确认", cwd_role=ROLE_PARTNER, expect_ok=False)

    for a in h.next(iss)["actions"]:
        ak = h.execute_action(a)["ask_key"]
        h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak], cwd_role=ROLE_PARTNER)
    refused = h.cli("close", "--issue", iss, "--result", "完成", "--reason", "只确认了新版设计",
                    cwd_role=ROLE_PARTNER, expect_ok=False)
    assert refused.returncode == 1 and "阶段 4" in refused.stderr, refused
    b4_3 = h.drain_auto_open(iss)
    assert b4_3["key"] == "brief:4#3", b4_3
    checks = {c["id"]: c["verify_from"] for c in b4_3["done_when"] if isinstance(c, dict) and "verify_from" in c}
    assert checks == {"TE-1": "", "TE-2": ""}, checks
    h.submit_receipt(b4_3["fq_key"], _receipt_done_md(result="通过"), workdir=b4_3["workdir"])
    res_cl = json.loads(h.cli("close", "--issue", iss, "--result", "完成", "--reason", "全部验收通过", cwd_role=ROLE_PARTNER).stdout)
    assert res_cl["status"] == "新记" and fold_issue(h.issue_data(iss), OWNER).close["result"] == "完成", res_cl

    # 2) Mid-flight 暂停 / 放弃 still allowed on another issue
    iss2, _ = _open_stage31(h, "R5-R1-中途暂停允许", retro=False)
    res_p = json.loads(h.cli("close", "--issue", iss2, "--result", "暂停", "--reason", "临时暂停", cwd_role=ROLE_PARTNER).stdout)
    assert res_p["status"] == "新记" and fold_issue(h.issue_data(iss2), OWNER).close["result"] == "暂停", res_p


# ===========================================================================
# R5-R2: 回需求规划 requires stages to contain 2 before 4 AND redo >= {2, 4}
# ===========================================================================

def scenario_r5_r2_back_to_planning_stages_order(h: Harness) -> None:
    """R5-R2: 回需求规划新路线不仅要求 redo 含 2/4，还强校验 stages 必须含 2 和 4 且 2 在 4 之前（CLI 与折叠生效复查双重校验）"""
    iss = h.new_issue("R5-R2-回需求规划顺序强校验", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("2", "需求规划"), ("4", "环境验证")], gates={"进入需求规划": "自动", "进入环境验证": "自动"}, confirm={"需求设计": "关", "测试期望": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b2 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"])
    h.drain_actions(iss)  # auto-confirms + opens 4#1
    b4_wd = h.legacy_workdir(iss, "4", 1)
    h.submit_receipt(
        f"{iss}:brief:4#1",
        _receipt_done_md(result="有问题", problems=[{"pid": "P1", "triage": "改设计", "state": "待修", "baseline": "s1", "body": "需改设计"}]),
        workdir=b4_wd,
    )
    ak = h.execute_action(h.next(iss)["actions"][0])["ask_key"]

    # Pre-write a bad plan v2 with stages [("4",...), ("2",...)] BEFORE user answers 回需求规划 -> CLI rejects early;
    # and even if injected directly into Git, fold late activation check STILL rejects it!
    h.record(
        "plan",
        iss,
        _plan_md(2, [("4", "环境验证"), ("2", "需求规划")], gates={"进入需求规划": "自动", "进入环境验证": "自动"}, confirm={"需求设计": "关", "测试期望": "关"}, retro=False, redo=["2", "4"]),
        refs=[ak],
        cwd_role=ROLE_PARTNER,
        expect_ok=False,
    )
    raw_bad_plan = {
        "v": 1, "kind": "plan", "key": "plan:v2", "by": "搭档", "refs": [ak], "version": 2,
        "stages": [
            {"id": "4", "name": "环境验证", "task": "t", "done_when": ["ok"]},
            {"id": "2", "name": "需求规划", "task": "t", "done_when": ["ok"]},
        ],
        "gates": {"进入需求规划": "自动", "进入阶段交付": "停", "进入环境验证": "自动", "进入上线准备": "停"},
        "confirm": {"承接": "开", "需求设计": "关", "测试期望": "关", "确认开工": "开", "合并进基线": "关", "合并主分支": "开"},
        "retro": False, "prod_verify": False, "redo": ["2", "4"],
        "at": "2026-12-05T00:00:00+08:00",
    }
    h.inject_external_comment(iss, OWNER, f"<!-- loop:v1\n{json.dumps(raw_bad_plan, ensure_ascii=False)}\n-->")
    h.record("confirm", iss, _confirm_md(choice="回需求规划"), refs=[ak], cwd_role=ROLE_PARTNER)
    out_w = h.next(iss)
    assert out_w["actions"] == [] and out_w["waiting"][0]["on"] == "搭档", out_w
    assert fold_issue(h.issue_data(iss), OWNER).plan["version"] == 1

    # Direct CLI rejections after confirm: missing 2, missing 4, or 4 before 2
    h.record("plan", iss, _plan_md(3, [("4", "环境验证")], retro=False, redo=["2", "4"]), refs=[ak], cwd_role=ROLE_PARTNER, expect_ok=False)
    h.record("plan", iss, _plan_md(3, [("2", "需求规划")], retro=False, redo=["2", "4"]), refs=[ak], cwd_role=ROLE_PARTNER, expect_ok=False)
    h.record("plan", iss, _plan_md(3, [("4", "环境验证"), ("2", "需求规划")], retro=False, redo=["2", "4"]), refs=[ak], cwd_role=ROLE_PARTNER, expect_ok=False)

    # Valid plan v3 with 2 before 4 and redo=["2", "4"] -> succeeds & opens 2#2!
    h.record(
        "plan",
        iss,
        _plan_md(3, [("2", "需求规划"), ("4", "环境验证")], gates={"进入需求规划": "自动", "进入环境验证": "自动"}, confirm={"需求设计": "关", "测试期望": "关"}, retro=False, redo=["2", "4"]),
        refs=[ak],
        cwd_role=ROLE_PARTNER,
    )
    act = h.next(iss)["actions"][0]
    assert act["unit"] == "2" and act["attempt"] == 2, act


# ===========================================================================
# R5-R3: review_limit evaluated at write time & permanent attempt lock
# ===========================================================================

def scenario_r5_r3_review_limit_permanent_lock(h: Harness) -> None:
    """R5-R3: review_limit 永久绑定 attempt；首轮(attempt=1)锁死禁放行/改计划但允许裁决返工，次轮(attempt>=2)再次锁死仅允许超出授权"""
    iss, b1 = _open_stage31(h, "R5-R3-评审超限永久锁死", review_limit=2, retro=False)
    h.submit_receipt(
        b1["fq_key"],
        _receipt_stuck_md(
            "卡住",
            reviews=[
                {"round": 1, "pass": True, "blocking": 0, "summary": "r1过"},
                {
                    "round": 2,
                    "pass": False,
                    "blocking": 1,
                    "blocking_items": [{"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_unfixed"}],
                    "summary": "r2阻塞达上限",
                },
            ],
        ),
        workdir=b1["workdir"],
    )
    assert fold_issue(h.issue_data(iss), OWNER).unit_attempts["3.1"][1].review_limit_locked is True

    # Raise review_limit to 5 in plan v2, then remove review_limit in plan v3!
    h.record("plan", iss, _plan_md(2, [("3.1", "阶段交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, review_limit=5, retro=False), cwd_role=ROLE_PARTNER)
    h.record("plan", iss, _plan_md(3, [("3.1", "阶段交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, review_limit=None, retro=False), cwd_role=ROLE_PARTNER)

    # Attempt 3.1#1 MUST remain locked -> rejects 放行 and 改计划, but attempt=1 ALLOWS 返工!
    assert fold_issue(h.issue_data(iss), OWNER).unit_attempts["3.1"][1].review_limit_locked is True
    rb = h.execute_action(h.next(iss)["actions"][0])
    assert rb["key"].startswith("brief:裁决:")
    h.submit_ruling(rb["fq_key"], '---\noutcome: 放行\ninstructions: "试图越权"\n---\n', workdir=rb["workdir"], expect_ok=False)
    h.submit_ruling(rb["fq_key"], '---\noutcome: 改计划\ninstructions: "试图越权"\n---\n', workdir=rb["workdir"], expect_ok=False)
    h.submit_ruling(rb["fq_key"], '---\noutcome: 返工\ninstructions: "首轮触限允许返工一次"\n---\n', workdir=rb["workdir"])

    # Re-enable review_limit=1 in plan v4 -> 3.1#2 hits review_limit again -> attempt>=2 rejects 返工, ONLY allows 超出授权!
    h.record("plan", iss, _plan_md(4, [("3.1", "阶段交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, review_limit=1, retro=False), cwd_role=ROLE_PARTNER)
    b2 = h.execute_action(h.next(iss)["actions"][0])
    assert b2["key"] == "brief:3.1#2", b2
    h.submit_receipt(
        b2["fq_key"],
        _receipt_stuck_md(
            "卡住",
            reviews=[{
                "round": 1,
                "pass": False,
                "blocking": 1,
                "blocking_items": [{"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_unfixed"}],
                "summary": "返工再次达上限",
            }],
        ),
        workdir=b2["workdir"],
    )
    assert fold_issue(h.issue_data(iss), OWNER).unit_attempts["3.1"][2].review_limit_locked is True
    rb2 = h.execute_action(h.next(iss)["actions"][0])
    assert rb2["key"].startswith("brief:裁决:")
    h.submit_ruling(rb2["fq_key"], '---\noutcome: 返工\ninstructions: "二次触限禁返工"\n---\n', workdir=rb2["workdir"], expect_ok=False)
    h.submit_ruling(rb2["fq_key"], '---\noutcome: 放行\ninstructions: "二次触限禁放行"\n---\n', workdir=rb2["workdir"], expect_ok=False)
    h.submit_ruling(rb2["fq_key"], '---\noutcome: 超出授权\ninstructions: "二次触限交用户"\nrecommendation: 返工\n---\n', workdir=rb2["workdir"])


# ===========================================================================
# R5-R4: Stage 4 validates against effective problem ledger (incl. legacy pending)
# ===========================================================================

def scenario_r5_r4_stage4_legacy_pending_problems(h: Harness) -> None:
    """R5-R4: 阶段 4 按全量有效问题台账校验：遗留未闭环待修问题存在时拒收 result=通过；交 result=有问题 允许直接引用遗留待修问题"""
    iss = h.new_issue("R5-R4-遗留待修问题校验", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("4", "环境验证"), ("5", "上线准备")], gates={"进入环境验证": "自动", "进入上线准备": "自动"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b4_1 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(
        b4_1["fq_key"],
        _receipt_done_md(
            result="有问题",
            problems=[
                {"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "p1"},
                {"pid": "P2", "triage": "修", "state": "待修", "baseline": "s1", "body": "p2"},
            ],
        ),
        workdir=b4_1["workdir"],
    )
    # Fix batch 1 fixes ONLY P1; P2 stays 待修
    fb1 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(fb1["fq_key"], _receipt_fix_md({"P1": "修好", "P2": "没修好"}), workdir=fb1["workdir"])
    h.drain_merge_auto_confirm(iss, "3.修-B1", 1)

    # Retest 4#2: legacy P2 is still 待修 in ledger!
    b4_2 = h.execute_action(h.next(iss)["actions"][0])
    assert b4_2["key"] == "brief:4#2"
    # Trying to pass 4#2 while P2 is still 待修 -> REJECTED!
    h.submit_receipt(
        b4_2["fq_key"],
        _receipt_done_md(result="通过", problems=[{"pid": "P1", "triage": "修", "state": "已复测", "baseline": "s2", "body": "p1 ok"}]),
        workdir=b4_2["workdir"],
        expect_ok=False,
    )
    # Submitting result=有问题 updating only P1 -> ACCEPTED because legacy P2 is still 待修!
    h.submit_receipt(
        b4_2["fq_key"],
        _receipt_done_md(result="有问题", problems=[{"pid": "P1", "triage": "修", "state": "已复测", "baseline": "s2", "body": "p1 ok"}]),
        workdir=b4_2["workdir"],
    )
    act_b2 = h.next(iss)["actions"][0]
    assert act_b2["unit"] == "3.修-B2" and act_b2["problems"] == ["P2"], act_b2


# ===========================================================================
# R5-R5 & R5-R8: Branch isolation + PR carry-over + reset lineage increment
# ===========================================================================

def scenario_r5_r5_r8_branch_isolation_and_pr_carryover(h: Harness) -> None:
    """R5-R5/R5-R8: 不同仓同号分支不碰撞；常规换新/返工沿用 -r1 并自动继承未关 PR；redo 或 reset/推倒重来 递增 -r2 不继承旧 PR"""
    h.update_config(repos=["team-a/api", "team-b/api"])
    iss_a = h.new_issue("仓A需求", with_design_record=True, repo="team-a/api")
    iss_b = h.new_issue("仓B需求", with_design_record=True, repo="team-b/api")
    for iss in (iss_a, iss_b):
        h.record("plan", iss, _plan_md(1, [("3.1", "交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关", "合并进基线": "开"}, retro=False), cwd_role=ROLE_PARTNER)
        h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    ba1 = h.drain_auto_open(iss_a)
    bb1 = h.drain_auto_open(iss_b)
    assert ba1["branch"] == "loopwork/team-a+api-1-3.1-r1", ba1
    assert bb1["branch"] == "loopwork/team-b+api-1-3.1-r1", bb1
    assert ba1["branch"] != bb1["branch"]

    # Normal rework (待确认 -> 继续): keeps -r1 AND carries over open PR #51!
    h.ensure_pr(iss_a, "3.1#1", pr="PR #51", head="5151aaaa1111bbbb")
    h.submit_receipt(
        ba1["fq_key"],
        '---\nstatus: 待确认\nchecks:\n  - {id: C1, ok: false, evidence: "待确认"}\nquestion: "怎么继续？"\noptions: ["小改", "推倒重来"]\nafter_confirm: 继续\n---\n',
        workdir=ba1["workdir"],
    )
    ak1 = h.execute_action(h.next(iss_a)["actions"][0])["ask_key"]
    h.record("confirm", iss_a, _confirm_md(choice="小改", answer="继续在原分支改"), refs=[ak1], cwd_role=ROLE_PARTNER)
    ba2 = h.execute_action(h.next(iss_a)["actions"][0])
    assert ba2["key"] == "brief:3.1#2" and ba2["branch"] == "loopwork/team-a+api-1-3.1-r1", ba2
    assert ba2.get("carried_over_pr") == "PR #51" and "PR #51" in ba2["brief"], ba2
    h.forge.reload()
    assert h.forge.get_pr(iss_a, "3.1#2")["pr"] == "PR #51"

    # Explicit reset=True ("推倒重来"): increments lineage to -r2 and does NOT carry over PR #51!
    h.submit_receipt(
        ba2["fq_key"],
        '---\nstatus: 待确认\nchecks:\n  - {id: C1, ok: false, evidence: "待确认"}\nquestion: "是否重写？"\noptions: ["小改", "推倒重来"]\nafter_confirm: 继续\n---\n',
        workdir=ba2["workdir"],
    )
    ak2 = h.execute_action(h.next(iss_a)["actions"][0])["ask_key"]
    h.record("confirm", iss_a, _confirm_md(choice="推倒重来", answer="换方案重做", reset=True), refs=[ak2], cwd_role=ROLE_PARTNER)
    ba3 = h.execute_action(h.next(iss_a)["actions"][0])
    assert ba3["key"] == "brief:3.1#3" and ba3["branch"] == "loopwork/team-a+api-1-3.1-r2", ba3
    assert "carried_over_pr" not in ba3, ba3
    h.forge.reload()
    assert h.forge.get_pr(iss_a, "3.1#3") is None

    # redo=["3.1"] increments lineage to -r3 and does NOT carry over open PR!
    h.ensure_pr(iss_a, "3.1#3", pr="PR #53", head="5353aaaa1111bbbb")
    h.record("plan", iss_a, _plan_md(2, [("3.1", "交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关", "合并进基线": "开"}, retro=False, redo=["3.1"]), cwd_role=ROLE_PARTNER)
    h.execute_action(h.next(iss_a)["actions"][0])  # stop 3.1#3
    ba4 = h.drain_auto_open(iss_a)
    assert ba4["key"] == "brief:3.1#4" and ba4["branch"] == "loopwork/team-a+api-1-3.1-r3", ba4
    assert "carried_over_pr" not in ba4, ba4
    h.forge.reload()
    assert h.forge.get_pr(iss_a, "3.1#4") is None


# ===========================================================================
# R5-R6: Merge confirmation binds BOTH PR number and full head SHA
# ===========================================================================

def scenario_r5_r6_merge_confirm_binds_pr_and_head(h: Harness) -> None:
    """R5-R6: 同 SHA 换 PR 号仍须重新交回；答复旧 ask 绑定旧 PR 号"""
    iss, b1 = _open_stage31(h, "R5-R6-合并确认同时绑定PR与SHA", confirm={"合并进基线": "开"}, retro=False)
    same_sha = "deadbeef12345678"
    h.ensure_pr(iss, "3.1#1", pr="PR #32", head=same_sha)
    h.submit_receipt(b1["fq_key"], _receipt_done_md(), workdir=b1["workdir"])

    # 1) Ask for PR #32 + same_sha
    act1 = h.next(iss)["actions"][0]
    pt32 = pr_token("PR #32")
    pt33 = pr_token("PR #33")
    assert pt32 != pt33
    assert act1["ask_key"] == f"{iss}:ask:合并进基线:3.1#1:{pt32}:{same_sha[:8]}", act1
    ak1 = h.execute_action(act1)["ask_key"]

    # Before user answers ak1, PR is replaced with PR #33 at the EXACT SAME head SHA!
    h.set_pr_state(iss, "3.1#1", pr="PR #33", head=same_sha)
    # User answers the OLD ask ak1 -> confirm MUST bind PR #32 (from target_ask), NOT PR #33!
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak1], cwd_role=ROLE_PARTNER)
    conf1 = fold_issue(h.issue_data(iss), OWNER).confirms_by_ask[ak1]
    assert conf1["pr"] == "PR #32" and conf1["head"] == same_sha, conf1

    rejected = h.execute_action(h.next(iss)["actions"][0])
    assert rejected["merged"] is False and rejected["reason"] == "PR 状态被改", rejected

    retry = h.drain_auto_open(iss)
    assert retry["carried_over_pr"] == "PR #33", retry
    h.submit_receipt(retry["fq_key"], _receipt_done_md(), workdir=retry["workdir"])
    ak2 = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    assert ak2 == f"ask:合并进基线:3.1#2:{pt33}:{same_sha[:8]}", ak2
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak2], cwd_role=ROLE_PARTNER)
    assert h.execute_action(h.next(iss)["actions"][0])["merged"] is True


# ===========================================================================
# R5-R7: Bidirectional write-log reconciliation & patrol body/log mismatch
# ===========================================================================

def scenario_r5_r7_bidirectional_reconcile_and_patrol(h: Harness) -> None:
    """R5-R7: 双向写入日志对账检出平台缺失评论；巡检检出对账不符与正文哈希不符并停推进，修复 void 后恢复"""
    iss, b1 = _open_stage31(h, "R5-R7-双向对账与巡检", retro=False)
    h.submit_receipt(b1["fq_key"], _receipt_done_md(), workdir=b1["workdir"])

    # 1) Delete a logged platform comment (design:v1) directly on forge
    saved_comment: list[dict[str, Any]] = []
    def _delete_design_comment(d: dict[str, Any]) -> None:
        for idx, c in enumerate(d["comments"]):
            if '"key":"design:v1"' in c["body"]:
                saved_comment.append(d["comments"].pop(idx))
                return
        raise AssertionError("design:v1 not found")
    h.mutate_issue(iss, _delete_design_comment)

    h.forge.reload()
    prev_home = os.environ.get("XXN_LOOP_HOME")
    os.environ["XXN_LOOP_HOME"] = str(h.loop_home)
    try:
        mismatches = reconcile_issue_write_log(h.forge.get_issue(iss), OWNER, forge=h.forge)
    finally:
        if prev_home is None:
            os.environ.pop("XXN_LOOP_HOME", None)
        else:
            os.environ["XXN_LOOP_HOME"] = prev_home
    assert any("平台上缺失本机已记录的评论" in m["reason"] for m in mismatches), mismatches

    # loop patrol detects reconcile mismatch and writes patrol(对账不符)
    p1 = h.patrol(iss)
    assert any(r["finding"] == "对账不符" for r in p1["findings"]), p1
    # loop next halts with reconcile-mismatch bell (does NOT auto-confirm/merge!)
    out_halt = h.next(iss)
    assert len(out_halt["actions"]) == 1 and out_halt["actions"][0]["type"] == "记门铃并敲门铃" and "reconcile-mismatch" in out_halt["actions"][0]["for"], out_halt
    h.execute_action(out_halt["actions"][0])
    assert h.next(iss)["actions"] == []

    # Restore comment + void patrol(对账不符) AND reconcile-mismatch bell -> resumes!
    patrol_cid = [c["id"] for c in h.issue_data(iss)["comments"] if '"finding":"对账不符"' in c["body"]][0]
    bell_cid = [c["id"] for c in h.issue_data(iss)["comments"] if "bell:reconcile-mismatch:" in c["body"]][-1]
    h.mutate_issue(iss, lambda d: d["comments"].insert(1, saved_comment[0]))
    h.cli("void", "--issue", iss, "--comment", str(patrol_cid), "--reason", "已恢复缺失评论", cwd_role=ROLE_PARTNER)
    h.cli("void", "--issue", iss, "--comment", str(bell_cid), "--reason", "对账不符门铃已处理", cwd_role=ROLE_PARTNER)
    h.drain_merge_auto_confirm(iss, "3.1", 1)

    # 2) Tamper issue["body"] directly on platform -> patrol detects body hash mismatch!
    # D2=A: running session `b2` must be stopped FIRST before reconcile-mismatch bell is emitted.
    iss2, b2 = _open_stage31(h, "R5-R7-正文篡改巡检检出", retro=False)
    h.mutate_issue(iss2, lambda d: d.__setitem__("body", d["body"] + "\n私自篡改正文\n"))
    p2 = h.patrol(iss2)
    assert any(r["finding"] == "对账不符" for r in p2["findings"]), p2
    out2_stop = h.next(iss2)
    assert len(out2_stop["actions"]) == 1 and out2_stop["actions"][0]["type"] == "结束会话", out2_stop
    h.execute_action(out2_stop["actions"][0])
    out2_bell = h.next(iss2)
    assert len(out2_bell["actions"]) == 1 and out2_bell["actions"][0]["type"] == "记门铃并敲门铃" and "reconcile-mismatch" in out2_bell["actions"][0]["for"], out2_bell


# ===========================================================================
# R5-R9: User acceptance rejection with problems -> fix batch -> retest -> stage 5
# ===========================================================================

def scenario_r5_r9_user_acceptance_fix_loop(h: Harness) -> None:
    """R5-R9: 用户在合并主分支拒绝并登记问题：有阶段4走 3.修-B1→4#2复测→5#2；无阶段4走 3.修-B1→5#2；无问题直接开 5#2"""
    # Part 1: Route WITH stage 4 + bundled problems on confirm
    iss1 = h.new_issue("R5-R9-含阶段4用户验收走修复", with_design_record=True)
    h.record("plan", iss1, _plan_md(1, [("4", "环境验证"), ("5", "上线准备")], gates={"进入环境验证": "自动", "进入上线准备": "自动"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss1, _run_md("on"), cwd_role=ROLE_PARTNER)
    b4 = h.execute_action(h.next(iss1)["actions"][0])
    h.submit_receipt(b4["fq_key"], _receipt_done_md(result="通过"), workdir=b4["workdir"])
    b5 = h.execute_action(h.next(iss1)["actions"][0])
    h.submit_receipt(b5["fq_key"], _receipt_done_md(), workdir=b5["workdir"])
    ak5 = h.execute_action(h.next(iss1)["actions"][0])["ask_key"]
    assert ak5 == "ask:合并主分支:5#1"

    # Reject with bundled problem P1
    h.record(
        "confirm",
        iss1,
        _confirm_md(decision="拒绝", answer="验收发现导出少一列", problems=[{"pid": "P1", "baseline": "rel-1", "repro": "导出少列"}]),
        refs=[ak5],
        cwd_role=ROLE_PARTNER,
    )
    # Must open 3.修-B1#1 (NOT 5#2!)
    act_fix = h.next(iss1)["actions"][0]
    assert act_fix["unit"] == "3.修-B1" and act_fix["problems"] == ["P1"], act_fix
    fb1 = h.execute_action(act_fix)
    h.submit_receipt(fb1["fq_key"], _receipt_fix_md({"P1": "修好"}), workdir=fb1["workdir"])
    h.drain_merge_auto_confirm(iss1, "3.修-B1", 1)

    # Retest 4#2 -> passes -> opens 5#2 -> ask:合并主分支:5#2 -> approve -> close 完成!
    act_42 = h.next(iss1)["actions"][0]
    assert act_42["unit"] == "4" and act_42["attempt"] == 2, act_42
    b4_2 = h.execute_action(act_42)
    h.submit_receipt(
        b4_2["fq_key"],
        _receipt_done_md(result="通过", problems=[{"pid": "P1", "triage": "修", "state": "已复测", "baseline": "rel-2", "body": "ok"}]),
        workdir=b4_2["workdir"],
    )
    b5_2 = h.execute_action(h.next(iss1)["actions"][0])
    assert b5_2["key"] == "brief:5#2"
    h.submit_receipt(b5_2["fq_key"], _receipt_done_md(), workdir=b5_2["workdir"])
    ak5_2 = h.execute_action(h.next(iss1)["actions"][0])["ask_key"]
    assert ak5_2 == "ask:合并主分支:5#2"
    h.record("confirm", iss1, _confirm_md(decision="同意"), refs=[ak5_2], cwd_role=ROLE_PARTNER)
    assert h.next(iss1)["actions"][0]["type"] == "记收尾"

    # Part 2: Route WITHOUT stage 4 + partner `loop record problem` directly
    iss2 = h.new_issue("R5-R9-无阶段4用户验收走修复", with_design_record=True)
    h.record("plan", iss2, _plan_md(1, [("5", "上线准备")], gates={"进入上线准备": "自动"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss2, _run_md("on"), cwd_role=ROLE_PARTNER)
    b5_a = h.execute_action(h.next(iss2)["actions"][0])
    h.submit_receipt(b5_a["fq_key"], _receipt_done_md(), workdir=b5_a["workdir"])
    ak5_a = h.execute_action(h.next(iss2)["actions"][0])["ask_key"]
    h.record("problem", iss2, "---\npid: P2\ntriage: 修\nstate: 待修\nbaseline: rel-1\nrepro: 按钮错位\n---\n验收问题", cwd_role=ROLE_PARTNER)
    h.record("confirm", iss2, _confirm_md(decision="拒绝", answer="先修按钮"), refs=[ak5_a], cwd_role=ROLE_PARTNER)
    fb2 = h.execute_action(h.next(iss2)["actions"][0])
    assert fb2["key"] == "brief:3.修-B1#1"
    h.submit_receipt(fb2["fq_key"], _receipt_fix_md({"P2": "修好"}), workdir=fb2["workdir"])
    h.drain_merge_auto_confirm(iss2, "3.修-B1", 1)
    # Directly opens 5#2 (no stage 4 in plan!)
    b5_b = h.execute_action(h.next(iss2)["actions"][0])
    assert b5_b["key"] == "brief:5#2"


# ===========================================================================
# R5-R10: Global concurrency limits (max_mainline_sessions / max_follow_sessions)
# ===========================================================================

def scenario_r5_r10_global_concurrency_limits(h: Harness) -> None:
    """R5-R10: 跨全量可见需求限主线与跟进会话并发数（FIFO 排队与等名额），单需求 --issue 过滤同样服从全局上限，非法值报错"""
    h.set_preferences(concurrency={"max_mainline_sessions": 1, "max_follow_sessions": 1})
    iss1 = h.new_issue("R5-R10-需求1", with_design_record=True)
    iss2 = h.new_issue("R5-R10-需求2", with_design_record=True)
    for iss in (iss1, iss2):
        h.record("plan", iss, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
        h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    # Auto-confirm both (confirm is NOT subject to session limits!)
    out_ac = h.next()
    assert len(out_ac["actions"]) == 2 and all(a["type"] == "记确认（自动通过）" for a in out_ac["actions"]), out_ac
    for a in out_ac["actions"]:
        h.execute_action(a)

    # Both 3.1#1 ready -> FIFO opens iss1 ONLY; iss2 waits with why="等名额"
    out_fifo = h.next()
    open_acts = [a for a in out_fifo["actions"] if a["type"] == "开会话"]
    assert len(open_acts) == 1 and open_acts[0]["issue"] == iss1, out_fifo
    q_waits = [w for w in out_fifo["waiting"] if w.get("why") == "等名额"]
    assert len(q_waits) == 1 and q_waits[0]["issue"] == iss2 and q_waits[0]["on"] == "会话", out_fifo

    b1 = h.execute_action(open_acts[0])
    # Single-issue query `--issue iss2` MUST still obey global limit!
    out_single = h.next(iss2)
    assert out_single["actions"] == [] and out_single["waiting"][0]["why"] == "等名额", out_single

    # Follow sessions have separate limit=1: iss1 follow opens alongside iss1 mainline; iss2 follow waits with 等名额
    h.record("follow", iss1, '---\naction: 开始\ngroup: "G1"\n---\n', cwd_role=ROLE_PARTNER)
    h.record("follow", iss2, '---\naction: 开始\ngroup: "G2"\n---\n', cwd_role=ROLE_PARTNER)
    out_f = h.next()
    f_opens = [a for a in out_f["actions"] if a["type"] == "开会话" and a["session"] == "跟进"]
    assert len(f_opens) == 1 and f_opens[0]["issue"] == iss1, out_f
    assert any(w["issue"] == iss2 and w["session"] == "跟进" and w["why"] == "等名额" for w in out_f["waiting"]), out_f
    h.execute_action(f_opens[0])

    # Finish iss1 mainline (结束会话 is NOT blocked by limit!) -> iss2 mainline opens!
    h.submit_receipt(b1["fq_key"], _receipt_done_md(), workdir=b1["workdir"], auto_stop=False)
    out_stop = h.next(iss1)
    assert out_stop["actions"][0]["type"] == "结束会话", out_stop
    h.execute_action(out_stop["actions"][0])
    out_iss2_open = h.next(iss2)
    assert len(out_iss2_open["actions"]) == 1 and out_iss2_open["actions"][0]["type"] == "开会话" and out_iss2_open["actions"][0]["issue"] == iss2, out_iss2_open

    # Invalid non-positive limit -> CLI error (rc=1)
    h.set_preferences(yaml_text="concurrency:\n  max_mainline_sessions: 0\n")
    h.cli("next", "--json", expect_ok=False)
    h.clear_preferences()


# ===========================================================================
# R5-R11: Design change after confirmation triggers targeted re-confirmation
# ===========================================================================

def scenario_r5_r11_design_change_reconfirm(h: Harness) -> None:
    """R5-R11: 确认后改设计（单一需求设计开关）：仅改 TE 或仅改正文均重问需求设计；运行中阶段3+先停会话；拒绝等搭档；关开关自动确认"""
    iss = h.new_issue("R5-R11-改设计重新确认", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(
            1,
            [("2", "需求规划"), ("3.1", "交付")],
            gates={"进入需求规划": "自动", "进入阶段交付": "自动"},
            confirm={"需求设计": "开", "确认开工": "关"},
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b2 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"])
    for a in h.next(iss)["actions"]:
        ak = h.execute_action(a)["ask_key"]
        h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak], cwd_role=ROLE_PARTNER)
    b31 = h.drain_auto_open(iss)
    assert b31["key"] == "brief:3.1#1"

    # 1) Change ONLY 测试期望 -> stops 3.1#1 FIRST, then asks single ask:需求设计:design:v2!
    te_only = FULL_DESIGN_MD.replace("AC-2 |", "AC-2 |\n| TE-3 | 边界用例 | 空门店 | 返回空表 | 单测 | AC-1 |")
    h.record_design(iss, te_only)
    a_stop1 = h.next(iss)["actions"][0]
    assert a_stop1["type"] == "结束会话" and a_stop1["key"] == f"stop:{iss}:3.1#1", a_stop1
    h.execute_action(a_stop1)

    out_te = h.next(iss)
    assert len(out_te["actions"]) == 1 and out_te["actions"][0]["ask_key"] == f"{iss}:ask:需求设计:design:v2", out_te
    ak_te = h.execute_action(out_te["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak_te], cwd_role=ROLE_PARTNER)
    b31_2 = h.execute_action(h.next(iss)["actions"][0])
    assert b31_2["key"] == "brief:3.1#2"

    # 2) Change ONLY 验收标准 (design_hash) -> stops 3.1#2, asks ONLY ask:需求设计:design:v3; reject -> waits on 搭档!
    ac_only = te_only.replace("- AC-2 导出手机号中间四位脱敏", "- AC-2 导出手机号中间四位脱敏\n- AC-3 支持筛选状态")
    h.record_design(iss, ac_only)
    h.execute_action(h.next(iss)["actions"][0])  # stop 3.1#2
    out_ac = h.next(iss)
    assert len(out_ac["actions"]) == 1 and out_ac["actions"][0]["ask_key"] == f"{iss}:ask:需求设计:design:v3", out_ac
    ak_ac = h.execute_action(out_ac["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="拒绝", answer="AC-3 不要"), refs=[ak_ac], cwd_role=ROLE_PARTNER)
    out_wait = h.next(iss)
    assert out_wait["actions"] == [] and out_wait["waiting"][0]["on"] == "搭档", out_wait

    # 3) Switch 需求设计=关 -> new design v4 auto-confirms single 需求设计!
    h.record(
        "plan",
        iss,
        _plan_md(
            2,
            [("2", "需求规划"), ("3.1", "交付")],
            gates={"进入需求规划": "自动", "进入阶段交付": "自动"},
            confirm={"需求设计": "关", "确认开工": "关"},
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    both_changed = ac_only.replace("AC-3 支持筛选状态", "AC-3 导出含表头").replace("空门店", "空门店v2")
    h.record_design(iss, both_changed)
    out_auto = h.next(iss)
    assert {a["confirm_key"] for a in out_auto["actions"]} == {
        "confirm:自动:需求设计:design:v4",
    }, out_auto


# ===========================================================================
# R5-P1: Methodology injection, user override & optional models (None)
# ===========================================================================

def scenario_r5_p1_methods_and_optional_models(h: Harness) -> None:
    """R5-P1: 只读随包方法论并忽略历史覆盖、4 层优先级与让位声明写入简报；models 留空时 model=None 绝不输出假占位名"""
    h.clear_preferences()
    iss = h.new_issue("R5-P1-方法论与空模型配置", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, tier="实证", retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    h.execute_action(h.next(iss)["actions"][0])  # auto-confirm

    act_open = h.next(iss)["actions"][0]
    assert act_open["type"] == "开会话" and act_open["model"] is None, act_open
    b1 = h.execute_action(act_open)
    brief = b1["brief"]
    assert "规则优先级（四层）：Loop 规范 > 工程规范 > 随包方法论 > 提示词。" in brief, brief
    assert "方法论覆盖规则" not in brief, brief
    assert "实证" in brief and "全局个人规则若与 Loop 规范" in brief and "只允许提交一次" in brief, brief
    assert "`loop help --method delivery --bundle`" in brief, brief
    assert "`loop help --method common`" in brief and "`loop help --method delivery`" in brief, brief
    assert "可选读" not in brief, brief
    assert "default-stage-model" not in brief

    user_methods = h.loop_home / "methods"
    user_methods.mkdir(parents=True, exist_ok=True)
    (user_methods / "delivery.md").write_text("# 自定义阶段交付方法论\n\nCUSTOM_OVERRIDE_MARKER_R5P1\n", encoding="utf-8")
    h.record("plan", iss, _plan_md(2, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, tier="实证", retro=False, redo=["3.1"]), cwd_role=ROLE_PARTNER)
    h.execute_action(h.next(iss)["actions"][0])  # stop 3.1#1
    b2 = h.drain_auto_open(iss)
    assert "CUSTOM_OVERRIDE_MARKER_R5P1" not in b2["brief"], b2["brief"]
    assert "`loop help --method delivery --bundle`" in b2["brief"], b2["brief"]
    method_out = h.cli("help", "--method", "delivery").stdout
    assert "Loop 硬协议" in method_out and "CUSTOM_OVERRIDE_MARKER_R5P1" not in method_out, method_out
    bundle_out = h.cli("help", "--method", "delivery", "--bundle").stdout
    assert "common.md" in bundle_out and method_out.strip() in bundle_out and "CUSTOM_OVERRIDE_MARKER_R5P1" not in bundle_out, bundle_out


# ===========================================================================
# R5-P2: loop guard (POSIX/PowerShell/cmd), loop where, loop doctor, Win long path
# ===========================================================================

def scenario_r5_p2_guard_where_doctor_and_longpath(h: Harness) -> None:
    """R5-P2: loop guard 双平台全模式拦截/放行、loop where、loop doctor 与 Windows 扩展长路径转换"""
    iss, b1 = _open_stage31(h, "R5-P2-工具链与守卫", retro=False)

    # 1) Outside loop_home -> guard ALWAYS passes (rc=0)
    assert h.guard("gh pr merge 1", shell="posix").returncode == 0
    assert h.guard("git push -f origin main", shell="posix").returncode == 0

    # 2) Inside stage workdir (POSIX)
    wd = b1["workdir"]
    for blocked_cmd in (
        "gh issue comment 1 --body hi",
        "glab mr create --title x",
        "git push -f origin loopwork/x",
        "git push origin main",
        "git push origin loop/team-a-1",
        'git commit -m "Closes #1"',
        "loop close --issue xiet0104/demo#1 --result 完成",
        "loop record confirm --issue xiet0104/demo#1 --file a.md",
        "echo ok && gh pr merge 1",
        "rtk gh pr merge 1",
        "lark-cli im +messages-send --chat-id oc_1 --text hi",
    ):
        p = h.guard(blocked_cmd, shell="posix", cwd_role=wd)
        assert p.returncode == 2, f"Expected rc=2 for POSIX {blocked_cmd!r}, got rc={p.returncode}"

    for allowed_cmd in (
        f"loop receipt --brief {b1['fq_key']} --file r.md",
        f"git push origin {b1['branch']}",
        "pytest -q",
    ):
        p = h.guard(allowed_cmd, shell="posix", cwd_role=wd)
        assert p.returncode == 0, f"Expected rc=0 for POSIX {allowed_cmd!r}, got rc={p.returncode}: {p.stderr}"

    # 3) PowerShell & cmd .exe/.cmd/.bat suffixes
    for ps_blocked in (
        "gh.exe issue comment 1 --body x",
        "git.exe push --force origin main",
        "loop.exe close --issue xiet0104/demo#1 --result 完成",
    ):
        p = h.guard(ps_blocked, shell="powershell", cwd_role=wd)
        assert p.returncode == 2, f"Expected rc=2 for PS {ps_blocked!r}, got rc={p.returncode}"

    for cmd_blocked in (
        "gh.exe issue comment 1",
        "git.bat push --force origin main",
        "loop.cmd record plan --issue xiet0104/demo#1 --file p.md",
    ):
        p = h.guard(cmd_blocked, shell="cmd", cwd_role=wd)
        assert p.returncode == 2, f"Expected rc=2 for cmd {cmd_blocked!r}, got rc={p.returncode}"

    # 5) loop where & loop doctor
    w_info = h.where(iss)
    assert w_info["issue"] == iss and len(w_info["unstopped_briefs"]) == 1 and w_info["unstopped_briefs"][0]["brief_key"] == "brief:3.1#1", w_info
    d_info = h.doctor()
    assert d_info["ok"] is True and any(c["name"] == "methods" and c["ok"] is True for c in d_info["checks"]), d_info

    # 6) Windows extended long path helper
    assert to_windows_extended_path(r"C:\Users\Alice\.xxn-loop\work\long") == r"\\?\C:\Users\Alice\.xxn-loop\work\long"
    assert to_windows_extended_path(r"\\filesrv\share\loop\work") == r"\\?\UNC\filesrv\share\loop\work"
    assert to_windows_extended_path(r"\\?\C:\already\extended") == r"\\?\C:\already\extended"
    bad_posix = False
    try:
        to_windows_extended_path("/Users/alice/.xxn-loop")
    except ValueError:
        bad_posix = True
    assert bad_posix, "非 Windows 绝对路径应抛出 ValueError"


# ===========================================================================
# R5-P3: Plan tier enum, automatic upgrade-only & explicit downgrade confirm
# ===========================================================================

def scenario_r5_p3_plan_tier_upgrade_and_downgrade(h: Harness) -> None:
    """R5-P3: plan.tier 枚举校验；自动只升不降（直行→定型→实证自由升级）；降档须经 loop ask-downgrade 用户同意降档"""
    iss = h.new_issue("R5-P3-档位自动只升不降", with_design_record=True)
    # Invalid tier rejected
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")], tier="超神", retro=False), cwd_role=ROLE_PARTNER, expect_ok=False)

    # Start at 直行 -> upgrade to 定型 -> upgrade to 实证 (all allowed without ask!)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")], tier="直行", retro=False), cwd_role=ROLE_PARTNER)
    h.record("plan", iss, _plan_md(2, [("3.1", "交付")], tier="定型", retro=False), cwd_role=ROLE_PARTNER)
    h.record("plan", iss, _plan_md(3, [("3.1", "交付")], tier="实证", retro=False), cwd_role=ROLE_PARTNER)

    # Unapproved downgrade 实证 -> 定型 rejected!
    h.record("plan", iss, _plan_md(4, [("3.1", "交付")], tier="定型", retro=False), cwd_role=ROLE_PARTNER, expect_ok=False)

    # Ask downgrade -> user picks 维持原档位 -> downgrade STILL rejected!
    ad1 = h.ask_downgrade(iss, "定型")
    assert ad1["key"] == "ask:降档:定型:1", ad1
    assert fold_issue(h.issue_data(iss), OWNER).asks[ad1["key"]]["options"] == ["同意降档", "维持原档位"]
    h.record("confirm", iss, _confirm_md(choice="维持原档位"), refs=[ad1["key"]], cwd_role=ROLE_PARTNER)
    h.record("plan", iss, _plan_md(4, [("3.1", "交付")], tier="定型", retro=False), refs=[ad1["key"]], cwd_role=ROLE_PARTNER, expect_ok=False)

    # Second ask downgrade -> user picks 同意降档 -> downgraded plan succeeds!
    ad2 = h.ask_downgrade(iss, "定型")
    assert ad2["key"] == "ask:降档:定型:2", ad2
    h.record("confirm", iss, _confirm_md(choice="同意降档"), refs=[ad2["key"]], cwd_role=ROLE_PARTNER)
    h.record("plan", iss, _plan_md(4, [("3.1", "交付")], tier="定型", retro=False), refs=[ad2["key"]], cwd_role=ROLE_PARTNER)
    assert fold_issue(h.issue_data(iss), OWNER).plan["tier"] == "定型"


# ===========================================================================
# R5-P4: macOS case-insensitive path canonicalization
# ===========================================================================

def scenario_r5_p4_macos_case_canonicalization(h: Harness) -> None:
    """R5-P4: macOS 大小写不敏感文件系统 XXN_LOOP_HOME 大小写不一致时自动校准磁盘真实大小写，CLI 与检查器双通过"""
    iss = h.new_issue("R5-P4-macOS大小写校准", with_design_record=True)
    # Build uppercase-mismatched XXN_LOOP_HOME pointing to the same directory on case-insensitive APFS/HFS+
    mismatched_home = str(h.loop_home.parent / "LOOP-HOME")
    if sys.platform == "darwin" and os.path.exists(mismatched_home) and os.path.samefile(mismatched_home, str(h.loop_home)):
        canon = canonicalize_posix_path(mismatched_home)
        assert canon == os.path.realpath(str(h.loop_home)), (canon, os.path.realpath(str(h.loop_home)))
        # Write via CLI with mismatched XXN_LOOP_HOME and real lowercase cwd -> succeeds AND passes check_after_write!
        f_plan = h.write_md("p4_plan", _plan_md(1, [("3.1", "交付")], retro=False))
        h.cli(
            "record", "plan", "--issue", iss, "--file", str(f_plan),
            real_cwd=h.loop_home / "roles" / "搭档",
            env_extra={"XXN_LOOP_HOME": mismatched_home},
        )
        doc = h.doctor(env_extra={"XXN_LOOP_HOME": mismatched_home})
        lh_chk = [c for c in doc["checks"] if c["name"] == "loop_home"][0]
        assert doc["ok"] is True and lh_chk["case_normalized"] is True, doc
    else:
        # On non-macOS filesystems, canonicalize_posix_path returns forward-slash realpath cleanly
        canon = canonicalize_posix_path(str(h.loop_home))
        expected_real = os.path.realpath(str(h.loop_home)).replace("\\", "/").rstrip("/")
        assert canon == expected_real, (canon, expected_real)


# ===========================================================================
# Exhaustive Counterexample Regressions
# ===========================================================================

def scenario_r5_exhaustive_1_stop_fail_blocks_follow_open(h: Harness) -> None:
    """I4 / R5-S2: 存在未解除 bell:stop-fail 时禁止发出任何开会话（含跟进）或其他推进动作；修好宿主并 void 且停完后恢复开跟进"""
    iss, b1 = _open_stage31(h, "R5-Exhaustive-1-stop-fail拦开跟进", retro=False)

    # Trigger stop condition (上下文过长) and inject stop_fail=True -> bell:stop-fail:<iss>:3.1#1
    h.set_preferences(patrol={"unit_context_pct": 70})
    h.set_host_session(b1["fq_key"], stop_fail=True, context_pct=86)
    h.patrol(iss)
    stop_act = h.next(iss)["actions"][0]
    assert stop_act["type"] == "结束会话" and stop_act["key"] == f"stop:{iss}:3.1#1", stop_act
    res_fail = h.execute_action(stop_act)
    assert res_fail["stopped"] is False and res_fail["stop_fail"] is True, res_fail

    # Partner writes follow(action="开始") while 3.1#1 still has active bell:stop-fail
    h.record("follow", iss, '---\naction: 开始\ngroup: "G"\n---\n开启跟进', cwd_role=ROLE_PARTNER)

    # loop next MUST emit NO actions (strictly NO 开会话 including 跟进) and wait on BOTH 搭档(stop-fail) and 会话(3.1#1)
    out_blocked = h.next(iss)
    assert out_blocked["actions"] == [], out_blocked
    assert out_blocked["idle"] is False and out_blocked["patrol_needed"] is True, out_blocked
    assert any(
        w.get("on") == "搭档" and w.get("ref") == f"{iss}:bell:stop-fail:{iss}:3.1#1"
        for w in out_blocked["waiting"]
    ), out_blocked
    assert any(w.get("on") == "会话" and w.get("brief") == "brief:3.1#1" for w in out_blocked["waiting"]), out_blocked

    # Partner fixes host and voids bell:stop-fail -> I4 stops 3.1#1 first, THEN opens 3.1#2 & 跟进#1
    h.set_host_session(b1["fq_key"], stop_fail=False)
    bell_cid = fold_issue(h.issue_data(iss), OWNER).comment_id_by_key[f"bell:stop-fail:{iss}:3.1#1"]
    h.cli("void", "--issue", iss, "--comment", str(bell_cid), "--reason", "修复宿主后解除 stop-fail", cwd_role=ROLE_PARTNER)

    out_retry = h.next(iss)
    assert len(out_retry["actions"]) == 1 and out_retry["actions"][0]["type"] == "结束会话", out_retry
    assert h.execute_action(out_retry["actions"][0])["stopped"] is True

    out_resume = h.next(iss)
    open_units = {(a["unit"], a["attempt"]) for a in out_resume["actions"] if a["type"] == "开会话"}
    assert ("跟进", 1) in open_units and ("3.1", 2) in open_units, out_resume
    follow_open = [a for a in out_resume["actions"] if a["type"] == "开会话" and a["unit"] == "跟进"][0]
    fb = h.execute_action(follow_open)
    assert fb["key"] == "brief:跟进#1", fb


def scenario_r5_exhaustive_2_stale_merge_pr_swap_status(h: Harness) -> None:
    """R5-R6: PR 号或 head 变更后执行旧 loop merge --action 记失败并要求重新交回；无关过时动作仍返回已失效"""
    # Part A: Auto-confirm on (PR #1, headA), then swap to (PR #2, headA) -> stale loop merge records drift
    iss1, b1 = _open_stage31(h, "R5-Exhaustive-2A-自动确认换PR号", confirm={"合并进基线": "关"}, retro=False)
    head_a = "aaaa1111bbbb2222"
    h.ensure_pr(iss1, "3.1#1", pr="PR #1", head=head_a)
    h.submit_receipt(b1["fq_key"], _receipt_done_md(), workdir=b1["workdir"], auto_stop=False)
    h.stop_delivered(b1["fq_key"])

    ac1 = h.next(iss1)["actions"][0]
    assert ac1["type"] == "记确认（自动通过）", ac1
    h.execute_action(ac1)

    m_act1 = h.next(iss1)["actions"][0]
    assert m_act1["type"] == "合进基线" and m_act1["key"] == f"merge:{iss1}:3.1#1", m_act1

    # Swap PR #1 -> PR #2 with identical head_a
    h.set_pr_state(iss1, "3.1#1", pr="PR #2", head=head_a)
    m_res1 = json.loads(h.cli("merge", "--action", m_act1["key"], cwd_role=ROLE_SCHED).stdout)
    assert m_res1["reason"] == "PR 状态被改" and m_res1["merged"] is False, m_res1
    assert m_res1["unit"] == "3.1" and m_res1["attempt"] == 1 and m_res1["pr"] == "PR #2", m_res1
    h.forge.reload()
    assert not h.forge.is_pr_merged(iss1, "3.1#1")
    retry1 = h.drain_auto_open(iss1)
    h.submit_receipt(retry1["fq_key"], _receipt_done_md(), workdir=retry1["workdir"])
    h.drain_merge_auto_confirm(iss1, "3.1", 2, ensure_pr=False)

    # Part B: Manual confirm + run=off returns 已失效 (unchanged PR), then head change records drift
    iss2, b2 = _open_stage31(h, "R5-Exhaustive-2B-人工确认换head", confirm={"合并进基线": "开"}, retro=False)
    head_1 = "1111aaaa2222bbbb"
    h.ensure_pr(iss2, "3.1#1", pr="PR #10", head=head_1)
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"], auto_stop=False)
    h.stop_delivered(b2["fq_key"])
    head_2 = "3333cccc4444dddd"

    ak1 = h.execute_action(h.next(iss2)["actions"][0])["ask_key"]
    h.record("confirm", iss2, _confirm_md(decision="同意"), refs=[ak1], cwd_role=ROLE_PARTNER)
    m_act2 = h.next(iss2)["actions"][0]
    assert m_act2["type"] == "合进基线", m_act2

    # Unrelated staleness (run=off with unchanged PR/head) MUST still return 已失效
    h.record("run", iss2, _run_md("off"), cwd_role=ROLE_PARTNER)
    m_off = json.loads(h.cli("merge", "--action", m_act2["key"], cwd_role=ROLE_SCHED).stdout)
    assert m_off["status"] == "已失效" and m_off["merged"] is False, m_off

    # Resume run=on, change head to head_2 -> stale merge must reject the changed head
    h.record("run", iss2, _run_md("on"), cwd_role=ROLE_PARTNER)
    h.set_pr_state(iss2, "3.1#1", pr="PR #10", head=head_2)
    m_res2 = json.loads(h.cli("merge", "--action", m_act2["key"], cwd_role=ROLE_SCHED).stdout)
    assert m_res2["reason"] == "PR 状态被改" and m_res2["merged"] is False and m_res2["pr"] == "PR #10", m_res2

    retry2 = h.drain_auto_open(iss2)
    h.submit_receipt(retry2["fq_key"], _receipt_done_md(), workdir=retry2["workdir"])
    ak2 = h.execute_action(h.next(iss2)["actions"][0])["ask_key"]
    assert head_2[:8] in ak2, ak2
    h.record("confirm", iss2, _confirm_md(decision="同意"), refs=[ak2], cwd_role=ROLE_PARTNER)
    assert h.execute_action(h.next(iss2)["actions"][0])["merged"] is True


# ===========================================================================
# R5 收口补丁回归场景（方案 A：P-1 ～ P-7）
# ===========================================================================

def scenario_r5_patch_p1a_late_delivery(h: Harness) -> None:
    # Part 1: 3.1#1 在跑时改设计要求停旧，3.1#1 抢交回执（附 reviews）-> 判迟到不合并旧 PR，新设计确认后重开 3.1#2（-r1 + 沿用 PR #10）
    iss1, b31 = _open_stage31(
        h,
        "P1-改设计竞态迟到回执",
        confirm={"确认开工": "关", "合并进基线": "关", "需求设计": "开", "测试期望": "开"},
        retro=False,
    )
    h.ensure_pr(iss1, "3.1#1", pr="PR #10", head="1010aaaa1111bbbb")
    design_v2 = FULL_DESIGN_MD.replace("- 手机号字段脱敏处理", "- 删除手机号列")
    h.record_design(iss1, design_v2)
    stop_act1 = h.next(iss1)["actions"][0]
    assert stop_act1["type"] == "结束会话" and stop_act1["key"] == f"stop:{iss1}:3.1#1", stop_act1

    # Race: 3.1#1 submits receipt with reviews BEFORE stop executes
    h.submit_receipt(
        b31["fq_key"],
        _receipt_done_md(reviews=[{"round": 1, "pass": True, "blocking": 0, "summary": "按旧设计通过"}]),
        workdir=b31["workdir"],
        auto_stop=False,
    )
    f1 = fold_issue(h.issue_data(iss1), OWNER)
    assert f1.unit_attempts["3.1"][1].late_delivery is True
    assert f1.unit_attempts["3.1"][1].receipt.get("late") is True
    assert f1.unit_attempts["3.1"][1].reviews == []
    # Execute stop -> ask design reconfirm -> approve -> MUST reopen 3.1#2 (NOT merge 3.1#1!)
    assert h.execute_action(stop_act1)["stopped"] is True
    out_reconf1 = h.next(iss1)
    assert len(out_reconf1["actions"]) == 1 and out_reconf1["actions"][0]["ask_key"] == f"{iss1}:ask:需求设计:design:v2", out_reconf1
    ak_d1 = h.execute_action(out_reconf1["actions"][0])["ask_key"]
    h.record("confirm", iss1, _confirm_md(decision="同意"), refs=[ak_d1], cwd_role=ROLE_PARTNER)
    open_31_2 = h.next(iss1)["actions"][0]
    assert open_31_2["type"] == "开会话" and open_31_2["unit"] == "3.1" and open_31_2["attempt"] == 2, open_31_2
    b31_2 = h.execute_action(open_31_2)
    assert b31_2["branch"] == "loopwork/xiet0104+demo-1-3.1-r1", b31_2
    assert b31_2.get("carried_over_pr") == "PR #10", b31_2
    h.forge.reload()
    assert not h.forge.is_pr_merged(iss1, "3.1#1")

    # Part 2a: 5#1 在跑（含阶段 4）时搭档代记问题，5#1 抢交回执 -> 判迟到，修复与 4#2 复测闭环后重开 5#2（不发 ask:合并主分支:5#1）
    iss2 = h.new_issue("P1-阶段5含4竞态迟到", with_design_record=True)
    h.record(
        "plan",
        iss2,
        _plan_md(1, [("4", "环境验证"), ("5", "上线准备")], gates={"进入环境验证": "自动", "进入上线准备": "自动"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss2, _run_md("on"), cwd_role=ROLE_PARTNER)
    b4 = h.execute_action(h.next(iss2)["actions"][0])
    h.submit_receipt(b4["fq_key"], _receipt_done_md(result="通过"), workdir=b4["workdir"])
    b5 = h.execute_action(h.next(iss2)["actions"][0])
    assert b5["key"] == "brief:5#1"
    h.record("problem", iss2, "---\npid: P1\ntriage: 修\nstate: 待修\nbaseline: rel-1\nrepro: 按钮错位\n---\n验收问题", cwd_role=ROLE_PARTNER)
    stop_5_1 = h.next(iss2)["actions"][0]
    assert stop_5_1["type"] == "结束会话" and stop_5_1["key"] == f"stop:{iss2}:5#1", stop_5_1
    h.submit_receipt(b5["fq_key"], _receipt_done_md(), workdir=b5["workdir"], auto_stop=False)
    assert fold_issue(h.issue_data(iss2), OWNER).unit_attempts["5"][1].late_delivery is True
    assert h.execute_action(stop_5_1)["stopped"] is True
    fb2 = h.execute_action(h.next(iss2)["actions"][0])
    assert fb2["key"] == "brief:3.修-B1#1", fb2
    h.submit_receipt(fb2["fq_key"], _receipt_fix_md({"P1": "修好"}), workdir=fb2["workdir"])
    h.drain_merge_auto_confirm(iss2, "3.修-B1", 1)
    b4_2 = h.execute_action(h.next(iss2)["actions"][0])
    assert b4_2["key"] == "brief:4#2", b4_2
    h.submit_receipt(
        b4_2["fq_key"],
        _receipt_done_md(result="通过", problems=[{"pid": "P1", "triage": "修", "state": "已复测", "baseline": "rel-2", "body": "ok"}]),
        workdir=b4_2["workdir"],
    )
    act_after_42 = h.next(iss2)["actions"][0]
    assert act_after_42["type"] == "开会话" and act_after_42["unit"] == "5" and act_after_42["attempt"] == 2, act_after_42

    # Part 2b: 5#1 在跑（不含阶段 4）时搭档代记问题，5#1 抢交回执 -> 判迟到，修复合入后重开 5#2
    iss3 = h.new_issue("P1-阶段5无4竞态迟到", with_design_record=True)
    h.record("plan", iss3, _plan_md(1, [("5", "上线准备")], gates={"进入上线准备": "自动"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss3, _run_md("on"), cwd_role=ROLE_PARTNER)
    b5_n4 = h.execute_action(h.next(iss3)["actions"][0])
    h.record("problem", iss3, "---\npid: P1\ntriage: 修\nstate: 待修\nbaseline: rel-1\nrepro: 缺列\n---\n验收问题", cwd_role=ROLE_PARTNER)
    stop_5_n4 = h.next(iss3)["actions"][0]
    assert stop_5_n4["type"] == "结束会话" and stop_5_n4["key"] == f"stop:{iss3}:5#1", stop_5_n4
    h.submit_receipt(b5_n4["fq_key"], _receipt_done_md(), workdir=b5_n4["workdir"], auto_stop=False)
    assert fold_issue(h.issue_data(iss3), OWNER).unit_attempts["5"][1].late_delivery is True
    assert h.execute_action(stop_5_n4)["stopped"] is True
    fb3 = h.execute_action(h.next(iss3)["actions"][0])
    assert fb3["key"] == "brief:3.修-B1#1", fb3
    h.submit_receipt(fb3["fq_key"], _receipt_fix_md({"P1": "修好"}), workdir=fb3["workdir"])
    h.drain_merge_auto_confirm(iss3, "3.修-B1", 1)
    act_5_2_n4 = h.next(iss3)["actions"][0]
    assert act_5_2_n4["type"] == "开会话" and act_5_2_n4["unit"] == "5" and act_5_2_n4["attempt"] == 2, act_5_2_n4


def scenario_r5_patch_p1b_design_invalidation(h: Harness) -> None:
    design_v2 = FULL_DESIGN_MD.replace("- 手机号字段脱敏处理", "- 删除手机号列")
    # Part 3a (确认前): 3.1#1 正常交回并 stopped、已发合并提问但尚未答复时改设计 -> 旧合并提问作废，确认新设计后重开 3.1#2（沿用 -r1 与 PR #10）
    iss4, b4_31 = _open_stage31(
        h,
        "P1-未合入确认前改设计作废",
        confirm={"确认开工": "关", "合并进基线": "开", "需求设计": "开", "测试期望": "开"},
        retro=False,
    )
    h.ensure_pr(iss4, "3.1#1", pr="PR #10", head="4444aaaa1111bbbb")
    h.submit_receipt(b4_31["fq_key"], _receipt_done_md(), workdir=b4_31["workdir"])
    ak_m4 = h.execute_action(h.next(iss4)["actions"][0])["ask_key"]
    assert ak_m4.startswith("ask:合并进基线:3.1#1:"), ak_m4
    h.record_design(iss4, design_v2)
    f4_pre = fold_issue(h.issue_data(iss4), OWNER)
    assert is_merge_ask_superseded(f4_pre, ak_m4) is True
    assert all(a["key"] != ak_m4 for a in f4_pre.active_unanswered_asks)
    out4_d = h.next(iss4)
    assert len(out4_d["actions"]) == 1 and out4_d["actions"][0]["ask_key"] == f"{iss4}:ask:需求设计:design:v2", out4_d
    ak_d4 = h.execute_action(out4_d["actions"][0])["ask_key"]
    h.record("confirm", iss4, _confirm_md(decision="同意"), refs=[ak_d4], cwd_role=ROLE_PARTNER)
    b4_31_2 = h.execute_action(h.next(iss4)["actions"][0])
    assert b4_31_2["key"] == "brief:3.1#2" and b4_31_2["branch"].endswith("-3.1-r1") and b4_31_2.get("carried_over_pr") == "PR #10", b4_31_2

    # Part 3b (Opus 注记 5 已确认未 merge): 3.1#1 已过合并确认并拿到合进基线动作，但未 merge 前改设计 -> 重放旧 merge 拒并返回已失效，新设计确认后重开 3.1#2；已合入单元不受后续无 redo 改设计推翻
    iss5, b5_31 = _open_stage31(
        h,
        "P1-已确认未合并改设计作废",
        stages=[("3.1", "交付1"), ("3.2", "交付2")],
        confirm={"确认开工": "关", "合并进基线": "关", "需求设计": "开", "测试期望": "开"},
        retro=False,
    )
    h.ensure_pr(iss5, "3.1#1", pr="PR #20")
    h.submit_receipt(b5_31["fq_key"], _receipt_done_md(), workdir=b5_31["workdir"])
    h.execute_action(h.next(iss5)["actions"][0])  # auto-confirm merge 3.1#1
    stale_merge_act = h.next(iss5)["actions"][0]
    assert stale_merge_act["type"] == "合进基线" and stale_merge_act["unit"] == "3.1", stale_merge_act

    # Change design before executing merge
    h.record_design(iss5, design_v2)
    m_before_reconf = json.loads(h.cli("merge", "--action", stale_merge_act["key"], cwd_role=ROLE_SCHED).stdout)
    assert m_before_reconf["merged"] is False and m_before_reconf["status"] == "已失效", m_before_reconf
    assert "merge:3.1#1:失败" not in fold_issue(h.issue_data(iss5), OWNER).by_key

    # Approve new design -> replaying old merge STILL returns 已失效; next reopens 3.1#2 with -r1 & PR #20
    ak_d5 = h.execute_action(h.next(iss5)["actions"][0])["ask_key"]
    h.record("confirm", iss5, _confirm_md(decision="同意"), refs=[ak_d5], cwd_role=ROLE_PARTNER)
    m_after_reconf = json.loads(h.cli("merge", "--action", stale_merge_act["key"], cwd_role=ROLE_SCHED).stdout)
    assert m_after_reconf["merged"] is False and m_after_reconf["status"] == "已失效", m_after_reconf
    b5_31_2 = h.execute_action(h.next(iss5)["actions"][0])
    assert b5_31_2["key"] == "brief:3.1#2" and b5_31_2["branch"].endswith("-3.1-r1") and b5_31_2.get("carried_over_pr") == "PR #20", b5_31_2

    # Finish & merge 3.1#2, open 3.2#1, then change design again -> already-merged 3.1 stays DONE!
    h.submit_receipt(b5_31_2["fq_key"], _receipt_done_md(), workdir=b5_31_2["workdir"])
    h.drain_merge_auto_confirm(iss5, "3.1", 2)
    b5_32 = h.execute_action(h.next(iss5)["actions"][0])
    assert b5_32["key"] == "brief:3.2#1"
    h.record_design(iss5, design_v2 + "\n- AC-3 二次改设计\n")
    h.execute_action(h.next(iss5)["actions"][0])  # stop 3.2#1
    ak_d5_2 = h.execute_action(h.next(iss5)["actions"][0])["ask_key"]
    h.record("confirm", iss5, _confirm_md(decision="同意"), refs=[ak_d5_2], cwd_role=ROLE_PARTNER)
    assert is_unit_done(fold_issue(h.issue_data(iss5), OWNER), "3.1") is True
    b5_32_2 = h.execute_action(h.next(iss5)["actions"][0])
    assert b5_32_2["key"] == "brief:3.2#2", b5_32_2


def scenario_r5_patch_p1c_late_recovery(h: Harness) -> None:
    # Part 4a (P-1 A2 外部误关单瞬态边界): 3.1#1 带开放 PR 在跑 -> 外部误关单 -> loop next 给 stop:...:3.1#1 ->
    # 3.1#1 抢交完成回执 -> 落盘 late=True 且 late_delivery=True -> 执行 stop 与 external-close 门铃 ->
    # 搭档重开 issue.state="open" -> 绝不自动确认/合入 3.1#1，重开 3.1#2 沿用 -r1 与原开放 PR 并走完合并
    iss6, b6_31 = _open_stage31(
        h,
        "P1-A2外部误关单抢交回执",
        confirm={"确认开工": "关", "合并进基线": "关", "需求设计": "开", "测试期望": "开"},
        retro=False,
    )
    h.ensure_pr(iss6, "3.1#1", pr="PR #30", head="6666aaaa1111bbbb")
    h.external_close(iss6)
    stop_a2 = h.next(iss6)["actions"][0]
    assert stop_a2["type"] == "结束会话" and stop_a2["key"] == f"stop:{iss6}:3.1#1", stop_a2

    # Race: 3.1#1 submits receipt BEFORE stop executes while issue is externally closed
    h.submit_receipt(
        b6_31["fq_key"],
        _receipt_done_md(reviews=[{"round": 1, "pass": True, "blocking": 0, "summary": "A2 期间抢交评审"}]),
        workdir=b6_31["workdir"],
        auto_stop=False,
    )
    f6_closed = fold_issue(h.issue_data(iss6), OWNER)
    assert f6_closed.unit_attempts["3.1"][1].receipt.get("late") is True
    assert f6_closed.unit_attempts["3.1"][1].late_delivery is True
    assert f6_closed.unit_attempts["3.1"][1].reviews == []

    # Execute stop & external-close bell
    assert h.execute_action(stop_a2)["stopped"] is True
    bell_a2 = h.next(iss6)["actions"][0]
    assert bell_a2["type"] == "记门铃并敲门铃" and bell_a2["to"] == "搭档" and "external-close" in bell_a2["for"], bell_a2
    h.execute_action(bell_a2)

    # Partner reopens issue -> MUST NOT auto-confirm/merge 3.1#1; MUST reopen 3.1#2 carrying over -r1 & PR #30
    h.mutate_issue(iss6, lambda d: (d.__setitem__("state", "open"), d.__setitem__("closed_at", None)))
    f6_reopened = fold_issue(h.issue_data(iss6), OWNER)
    assert f6_reopened.unit_attempts["3.1"][1].late_delivery is True
    assert is_unit_done(f6_reopened, "3.1") is False
    open_6_31_2 = h.next(iss6)["actions"][0]
    assert open_6_31_2["type"] == "开会话" and open_6_31_2["unit"] == "3.1" and open_6_31_2["attempt"] == 2, open_6_31_2
    b6_31_2 = h.execute_action(open_6_31_2)
    assert b6_31_2["branch"].endswith("-3.1-r1"), b6_31_2
    assert b6_31_2.get("carried_over_pr") == "PR #30", b6_31_2
    h.forge.reload()
    assert not h.forge.is_pr_merged(iss6, "3.1#1")

    # 3.1#2 delivers normally (no `late` field!) and merges cleanly
    h.submit_receipt(b6_31_2["fq_key"], _receipt_done_md(), workdir=b6_31_2["workdir"])
    f6_norm = fold_issue(h.issue_data(iss6), OWNER)
    assert "late" not in f6_norm.unit_attempts["3.1"][2].receipt
    assert f6_norm.unit_attempts["3.1"][2].late_delivery is False
    h.drain_merge_auto_confirm(iss6, "3.1", 2)
    assert is_unit_done(fold_issue(h.issue_data(iss6), OWNER), "3.1") is True

    # Part 4b (P-1 A1 坏记录期间抢交回执): 坏记录触发 stop 期间 3.1#1 抢交回执 -> late=True -> stop -> corrupt 门铃 ->
    # loop void 作废坏记录后重开 3.1#2 沿用 -r1 与开放 PR 并走完合并
    iss7, b7_31 = _open_stage31(
        h,
        "P1-A1坏记录抢交回执",
        confirm={"确认开工": "关", "合并进基线": "关", "需求设计": "开", "测试期望": "开"},
        retro=False,
    )
    h.ensure_pr(iss7, "3.1#1", pr="PR #40", head="7777aaaa1111bbbb")
    bad_comment = h.inject_external_comment(iss7, OWNER, "<!-- loop:v1\n{broken json\n-->")
    bad_cid = bad_comment["id"]
    stop_a1 = h.next(iss7)["actions"][0]
    assert stop_a1["type"] == "结束会话" and stop_a1["key"] == f"stop:{iss7}:3.1#1", stop_a1

    # Race: 3.1#1 submits receipt BEFORE stop executes while unvoided corrupted record exists
    h.submit_receipt(
        b7_31["fq_key"],
        _receipt_done_md(reviews=[{"round": 1, "pass": True, "blocking": 0, "summary": "A1 期间抢交评审"}]),
        workdir=b7_31["workdir"],
        auto_stop=False,
    )
    f7_bad = fold_issue(h.issue_data(iss7), OWNER)
    assert f7_bad.unit_attempts["3.1"][1].receipt.get("late") is True
    assert f7_bad.unit_attempts["3.1"][1].late_delivery is True
    assert f7_bad.unit_attempts["3.1"][1].reviews == []

    # Execute stop & corrupt bell -> partner voids bad record -> reopens 3.1#2 carrying over -r1 & PR #40
    assert h.execute_action(stop_a1)["stopped"] is True
    bell_a1 = h.next(iss7)["actions"][0]
    assert bell_a1["type"] == "记门铃并敲门铃" and bell_a1["to"] == "搭档" and "corrupt" in bell_a1["for"], bell_a1
    h.execute_action(bell_a1)
    h.cli("void", "--issue", iss7, "--comment", str(bad_cid), "--reason", "作废损坏评论", cwd_role=ROLE_PARTNER)

    f7_voided = fold_issue(h.issue_data(iss7), OWNER)
    assert not f7_voided.corrupted
    assert f7_voided.unit_attempts["3.1"][1].late_delivery is True
    open_7_31_2 = h.next(iss7)["actions"][0]
    assert open_7_31_2["type"] == "开会话" and open_7_31_2["unit"] == "3.1" and open_7_31_2["attempt"] == 2, open_7_31_2
    b7_31_2 = h.execute_action(open_7_31_2)
    assert b7_31_2["branch"].endswith("-3.1-r1"), b7_31_2
    assert b7_31_2.get("carried_over_pr") == "PR #40", b7_31_2
    h.forge.reload()
    assert not h.forge.is_pr_merged(iss7, "3.1#1")

    h.submit_receipt(b7_31_2["fq_key"], _receipt_done_md(), workdir=b7_31_2["workdir"])
    assert "late" not in fold_issue(h.issue_data(iss7), OWNER).unit_attempts["3.1"][2].receipt
    h.drain_merge_auto_confirm(iss7, "3.1", 2)
    assert is_unit_done(fold_issue(h.issue_data(iss7), OWNER), "3.1") is True

    # Part 4c (P-1 A2 裁决单元抢交 ruling): 裁决#1 在跑时遇外部误关单抢交放行裁决 -> late=True -> stop -> 重开后重开裁决#2（绝不按迟到裁决放行）
    iss8, b8_31 = _open_stage31(
        h,
        "P1-A2裁决抢交迟到",
        confirm={"确认开工": "关", "合并进基线": "关", "需求设计": "开", "测试期望": "开"},
        retro=False,
    )
    h.ensure_pr(iss8, "3.1#1", pr="PR #50", head="8888aaaa1111bbbb")
    h.submit_receipt(b8_31["fq_key"], _receipt_stuck_md("争议"), workdir=b8_31["workdir"])
    rb8 = h.execute_action(h.next(iss8)["actions"][0])
    ru8_id = rb8["key"].split("brief:", 1)[1].rsplit("#", 1)[0]
    h.external_close(iss8)
    stop_ru8 = h.next(iss8)["actions"][0]
    assert stop_ru8["type"] == "结束会话" and stop_ru8["key"] == f"stop:{iss8}:{ru8_id}#1", stop_ru8
    h.submit_ruling(
        rb8["fq_key"],
        '---\noutcome: 放行\ninstructions: "A2 期间抢交放行"\n---\n抢交放行',
        workdir=rb8["workdir"],
        auto_stop=False,
    )
    f8_closed = fold_issue(h.issue_data(iss8), OWNER)
    assert f8_closed.unit_attempts[ru8_id][1].ruling.get("late") is True
    assert f8_closed.unit_attempts[ru8_id][1].late_delivery is True
    assert h.execute_action(stop_ru8)["stopped"] is True
    h.execute_action(h.next(iss8)["actions"][0])  # external-close bell
    h.mutate_issue(iss8, lambda d: (d.__setitem__("state", "open"), d.__setitem__("closed_at", None)))
    open_ru8_2 = h.next(iss8)["actions"][0]
    assert open_ru8_2["type"] == "开会话" and open_ru8_2["unit"] == ru8_id and open_ru8_2["attempt"] == 2, open_ru8_2


def scenario_r5_patch_p2_stage5_running_partner_problem(h: Harness) -> None:
    """P-2: 阶段 5 运行中搭档代记验收问题（含阶段 4 与不含阶段 4 两条非竞态路径）正常先停 5#1 -> 3.修-B1 -> (4#2) -> 5#2 -> 收尾"""
    # Path 1: WITH stage 4
    iss1 = h.new_issue("P2-阶段5在跑代记问题含4", with_design_record=True)
    h.record(
        "plan",
        iss1,
        _plan_md(1, [("4", "环境验证"), ("5", "上线准备")], gates={"进入环境验证": "自动", "进入上线准备": "自动"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss1, _run_md("on"), cwd_role=ROLE_PARTNER)
    b4 = h.execute_action(h.next(iss1)["actions"][0])
    h.submit_receipt(b4["fq_key"], _receipt_done_md(result="通过"), workdir=b4["workdir"])
    b5 = h.execute_action(h.next(iss1)["actions"][0])
    assert b5["key"] == "brief:5#1"
    h.record("problem", iss1, "---\npid: P1\ntriage: 修\nstate: 待修\nbaseline: rel-1\nrepro: 样式错位\n---\n验收问题", cwd_role=ROLE_PARTNER)
    stop1 = h.next(iss1)["actions"][0]
    assert stop1["type"] == "结束会话" and stop1["key"] == f"stop:{iss1}:5#1", stop1
    assert h.execute_action(stop1)["stopped"] is True
    fb1 = h.execute_action(h.next(iss1)["actions"][0])
    assert fb1["key"] == "brief:3.修-B1#1", fb1
    h.submit_receipt(fb1["fq_key"], _receipt_fix_md({"P1": "修好"}), workdir=fb1["workdir"])
    h.drain_merge_auto_confirm(iss1, "3.修-B1", 1)
    b4_2 = h.execute_action(h.next(iss1)["actions"][0])
    assert b4_2["key"] == "brief:4#2"
    h.submit_receipt(
        b4_2["fq_key"],
        _receipt_done_md(result="通过", problems=[{"pid": "P1", "triage": "修", "state": "已复测", "baseline": "rel-2", "body": "ok"}]),
        workdir=b4_2["workdir"],
    )
    b5_2 = h.execute_action(h.next(iss1)["actions"][0])
    assert b5_2["key"] == "brief:5#2"
    h.submit_receipt(b5_2["fq_key"], _receipt_done_md(), workdir=b5_2["workdir"])
    ak5_2 = h.execute_action(h.next(iss1)["actions"][0])["ask_key"]
    h.record("confirm", iss1, _confirm_md(decision="同意"), refs=[ak5_2], cwd_role=ROLE_PARTNER)
    h.drain_actions(iss1)
    assert "loop:已结束" in h.issue_data(iss1)["labels"]

    # Path 2: WITHOUT stage 4
    iss2 = h.new_issue("P2-阶段5在跑代记问题无4", with_design_record=True)
    h.record("plan", iss2, _plan_md(1, [("5", "上线准备")], gates={"进入上线准备": "自动"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss2, _run_md("on"), cwd_role=ROLE_PARTNER)
    b5_a = h.execute_action(h.next(iss2)["actions"][0])
    assert b5_a["key"] == "brief:5#1"
    h.record("problem", iss2, "---\npid: P2\ntriage: 修\nstate: 待修\nbaseline: rel-1\nrepro: 接口超时\n---\n验收问题", cwd_role=ROLE_PARTNER)
    stop2 = h.next(iss2)["actions"][0]
    assert stop2["type"] == "结束会话" and stop2["key"] == f"stop:{iss2}:5#1", stop2
    assert h.execute_action(stop2)["stopped"] is True
    fb2 = h.execute_action(h.next(iss2)["actions"][0])
    assert fb2["key"] == "brief:3.修-B1#1", fb2
    h.submit_receipt(fb2["fq_key"], _receipt_fix_md({"P2": "修好"}), workdir=fb2["workdir"])
    h.drain_merge_auto_confirm(iss2, "3.修-B1", 1)
    b5_b = h.execute_action(h.next(iss2)["actions"][0])
    assert b5_b["key"] == "brief:5#2"
    h.submit_receipt(b5_b["fq_key"], _receipt_done_md(), workdir=b5_b["workdir"])
    ak5_b = h.execute_action(h.next(iss2)["actions"][0])["ask_key"]
    h.record("confirm", iss2, _confirm_md(decision="同意"), refs=[ak5_b], cwd_role=ROLE_PARTNER)
    h.drain_actions(iss2)
    assert "loop:已结束" in h.issue_data(iss2)["labels"]


def scenario_r5_patch_p3_plan_tier_inheritance(h: Harness) -> None:
    """P-3: 新版路线省略可选 tier 自动继承上一版有效档位（不静默降成定型），后续无确认显式降档被拒；初版省略默认定型后无确认降直行被拒"""
    # Case 1: v1(实证) -> v2(省略 tier) inherits 实证 -> brief shows 实证 -> v3(定型) without confirm rejected
    iss1 = h.new_issue("P3-省略tier自动继承实证", with_design_record=True)
    h.record(
        "plan",
        iss1,
        _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, tier="实证", retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record(
        "plan",
        iss1,
        _plan_md(2, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关", "合并进基线": "开"}, tier=None, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    f1 = fold_issue(h.issue_data(iss1), OWNER)
    assert f1.plan["version"] == 2 and f1.plan.get("tier") == "实证" and f1.effective_plan_tier == "实证", f1.plan
    h.record("run", iss1, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss1)
    assert "| 档位：实证" in b1["brief"].splitlines()[0], b1["brief"]
    assert "三档：直行 / 定型 / 实证" not in b1["brief"], b1["brief"]
    h.record(
        "plan",
        iss1,
        _plan_md(3, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, tier="定型", retro=False),
        cwd_role=ROLE_PARTNER,
        expect_ok=False,
    )

    # Case 2: Raw-injected omitted-tier v2 in Git still folds as effective_plan_tier="实证" and blocks unapproved downgrade
    iss2 = h.new_issue("P3-折叠原始省略tier继承", with_design_record=True)
    h.record("plan", iss2, _plan_md(1, [("3.1", "交付")], tier="实证", retro=False), cwd_role=ROLE_PARTNER)
    raw_v2 = {
        "v": 1, "kind": "plan", "key": "plan:v2", "by": "搭档", "refs": [], "version": 2,
        "stages": [{"id": "3.1", "name": "交付", "task": "t", "done_when": ["ok"]}],
        "gates": {"进入需求规划": "自动", "进入阶段交付": "自动", "进入环境验证": "停", "进入上线准备": "停"},
        "confirm": {"确认开工": "关", "合并进基线": "关"},
        "retro": False, "prod_verify": False,
        "at": "2026-12-05T00:00:00+08:00",
    }
    h.inject_external_comment(iss2, OWNER, f"<!-- loop:v1\n{json.dumps(raw_v2, ensure_ascii=False)}\n-->")
    f2 = fold_issue(h.issue_data(iss2), OWNER)
    assert f2.plan["version"] == 2 and f2.plan.get("tier") is None and f2.effective_plan_tier == "实证"
    h.record("plan", iss2, _plan_md(3, [("3.1", "交付")], tier="定型", retro=False), cwd_role=ROLE_PARTNER, expect_ok=False)

    # Case 3: v1 omits tier (defaults to 定型) -> explicit v2(直行) without downgrade confirm rejected
    iss3 = h.new_issue("P3-初版省略默认定型降直行被拒", with_design_record=True)
    h.record("plan", iss3, _plan_md(1, [("3.1", "交付")], tier=None, retro=False), cwd_role=ROLE_PARTNER)
    assert fold_issue(h.issue_data(iss3), OWNER).effective_plan_tier == "定型"
    h.record("plan", iss3, _plan_md(2, [("3.1", "交付")], tier="直行", retro=False), cwd_role=ROLE_PARTNER, expect_ok=False)


def scenario_r5_patch_p4_no_chinese_substring_reset(h: Harness) -> None:
    """P-4: 删除「推倒重来」自由文本子串匹配，否定句保持 -r1 与开放 PR #10，仅结构化 reset=true 切 -r2"""
    iss, b1 = _open_stage31(
        h,
        "P4-仅结构化reset切新血统",
        confirm={"确认开工": "关", "合并进基线": "开"},
        retro=False,
    )
    h.ensure_pr(iss, "3.1#1", pr="PR #10", head="aaaa1111bbbb2222")
    h.submit_receipt(b1["fq_key"], _receipt_done_md(), workdir=b1["workdir"])

    # Reject #1: answer & body contain "不要推倒重来，请在原 PR 修正。", reset omitted -> MUST keep -r1 & PR #10!
    ak1 = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    h.record(
        "confirm",
        iss,
        _confirm_md(decision="拒绝", answer="不要推倒重来，请在原 PR 修正。"),
        refs=[ak1],
        cwd_role=ROLE_PARTNER,
    )
    b2 = h.execute_action(h.next(iss)["actions"][0])
    assert b2["key"] == "brief:3.1#2" and b2["branch"].endswith("-3.1-r1") and b2.get("carried_over_pr") == "PR #10", b2

    # Reject #2: explicit reset=False with "不要推倒重来" -> MUST still keep -r1 & PR #10!
    h.set_pr_state(iss, "3.1#2", pr="PR #10", head="cccc3333dddd4444")
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"])
    ak2 = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    # Non-bool reset must be rejected by schema
    h.record(
        "confirm",
        iss,
        '---\ndecision: 拒绝\nanswer: "测试"\nreset: "true"\n---\n非法 reset',
        refs=[ak2],
        cwd_role=ROLE_PARTNER,
        expect_ok=False,
    )
    h.record(
        "confirm",
        iss,
        _confirm_md(decision="拒绝", answer="不要推倒重来，请在原 PR 修正。", reset=False),
        refs=[ak2],
        cwd_role=ROLE_PARTNER,
    )
    b3 = h.execute_action(h.next(iss)["actions"][0])
    assert b3["key"] == "brief:3.1#3" and b3["branch"].endswith("-3.1-r1") and b3.get("carried_over_pr") == "PR #10", b3

    # Reject #3 (control): explicit reset=True -> switches to -r2 and does NOT carry over PR #10!
    h.set_pr_state(iss, "3.1#3", pr="PR #10", head="eeee5555ffff6666")
    h.submit_receipt(b3["fq_key"], _receipt_done_md(), workdir=b3["workdir"])
    ak3 = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    h.record(
        "confirm",
        iss,
        _confirm_md(decision="拒绝", answer="换方案重做", reset=True),
        refs=[ak3],
        cwd_role=ROLE_PARTNER,
    )
    b4 = h.execute_action(h.next(iss)["actions"][0])
    assert b4["key"] == "brief:3.1#4" and b4["branch"].endswith("-3.1-r2") and "carried_over_pr" not in b4, b4


def scenario_r5_patch_p5_confirm_with_problems_replay_idempotent(h: Harness) -> None:
    """P-5: 阶段 5 拒绝确认附 P1，修完进 5#2 后原样重放同一条拒绝确认 -> 已存在、零新增评论、不产生 problem:P1:2、不误开 3.修-B2"""
    iss = h.new_issue("P5-附问题拒绝确认重放幂等", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(1, [("4", "环境验证"), ("5", "上线准备")], gates={"进入环境验证": "自动", "进入上线准备": "自动"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b4 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b4["fq_key"], _receipt_done_md(result="通过"), workdir=b4["workdir"])
    b5 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b5["fq_key"], _receipt_done_md(), workdir=b5["workdir"])
    ak5 = h.execute_action(h.next(iss)["actions"][0])["ask_key"]

    reject_md = _confirm_md(
        decision="拒绝",
        answer="验收发现导出少一列",
        problems=[{"pid": "P1", "baseline": "rel-1", "repro": "导出少列"}],
    )
    h.record("confirm", iss, reject_md, refs=[ak5], cwd_role=ROLE_PARTNER)
    fb1 = h.execute_action(h.next(iss)["actions"][0])
    assert fb1["key"] == "brief:3.修-B1#1"
    h.submit_receipt(fb1["fq_key"], _receipt_fix_md({"P1": "修好"}), workdir=fb1["workdir"])
    h.drain_merge_auto_confirm(iss, "3.修-B1", 1)
    b4_2 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b4_2["fq_key"], _receipt_done_md(result="通过"), workdir=b4_2["workdir"])
    b5_2 = h.execute_action(h.next(iss)["actions"][0])
    assert b5_2["key"] == "brief:5#2"

    # Replay the EXACT same reject confirm with bundled P1 -> MUST return 已存在 with ZERO new comments!
    pre_comments = len(h.issue_data(iss)["comments"])
    proc_replay = h.record("confirm", iss, reject_md, refs=[ak5], cwd_role=ROLE_PARTNER)
    assert "已存在" in proc_replay.stdout, proc_replay.stdout
    assert len(h.issue_data(iss)["comments"]) == pre_comments, (
        len(h.issue_data(iss)["comments"]),
        pre_comments,
    )
    f_after = fold_issue(h.issue_data(iss), OWNER)
    assert "problem:P1:2" not in f_after.by_key, sorted(k for k in f_after.by_key if k.startswith("problem:"))
    assert f_after.pending_problems() == [], f_after.pending_problems()
    out_after = h.next(iss)
    assert out_after["actions"] == [] and not any(a.get("unit") == "3.修-B2" for a in out_after["actions"]), out_after


def scenario_r5_patch_p6_review_limit_stuck_history_and_anchor(h: Harness) -> None:
    """P-6: review_limit=2 下 3 轮未过允许交卡住带全量 3 轮评审并锁死转裁决（拒收完成/待确认）；历史已交回尝试不受后续调低 review_limit 回溯推翻"""
    # Part 1: review_limit=2 with 3 failing rounds -> reject 完成 & 待确认, accept 卡住 with full 3 rounds -> lock & ruling
    iss1, b1 = _open_stage31(h, "P6-超上限交卡住保留全量评审", review_limit=2, retro=False)
    three_reviews = [
        {
            "round": 1,
            "pass": False,
            "blocking": 2,
            "blocking_items": [
                {"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial"},
                {"anchor": "AC-2", "trigger_surface": "normal_repo_workflow", "scope_origin": "r1_initial"},
            ],
            "summary": "第1轮阻塞",
        },
        {
            "round": 2,
            "pass": False,
            "blocking": 1,
            "blocking_items": [{"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_unfixed"}],
            "summary": "第2轮阻塞",
        },
        {
            "round": 3,
            "pass": False,
            "blocking": 1,
            "blocking_items": [{"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_unfixed"}],
            "summary": "第3轮仍阻塞",
        },
    ]
    pre_c = len(h.issue_data(iss1)["comments"])
    # Status=完成 rejected (0 writes)
    h.submit_receipt(b1["fq_key"], _receipt_done_md(reviews=three_reviews), workdir=b1["workdir"], auto_stop=False, expect_ok=False)
    assert len(h.issue_data(iss1)["comments"]) == pre_c
    # Status=待确认 (after_confirm=继续 & 完成) rejected (0 writes)
    wait_cont_md = (
        "---\nstatus: 待确认\nquestion: \"要不要继续？\"\noptions: [\"继续\", \"放弃\"]\nafter_confirm: 继续\n"
        f"reviews: {json.dumps(three_reviews, ensure_ascii=False)}\n---\n提问"
    )
    h.submit_receipt(b1["fq_key"], wait_cont_md, workdir=b1["workdir"], auto_stop=False, expect_ok=False)
    assert len(h.issue_data(iss1)["comments"]) == pre_c

    # Status=卡住 with full 3 reviews -> ACCEPTED, all 3 reviews persisted, review_limit_locked=True!
    h.submit_receipt(b1["fq_key"], _receipt_stuck_md("卡住", reviews=three_reviews), workdir=b1["workdir"])
    f1 = fold_issue(h.issue_data(iss1), OWNER)
    att1 = f1.unit_attempts["3.1"][1]
    assert len(att1.reviews) == 3 and att1.review_limit_locked is True, att1
    rb = h.execute_action(h.next(iss1)["actions"][0])
    assert rb["key"] == "brief:裁决:receipt:3.1#1#1", rb
    h.submit_ruling(rb["fq_key"], '---\noutcome: 放行\ninstructions: "超限不可放行"\n---\n', workdir=rb["workdir"], expect_ok=False)
    h.submit_ruling(rb["fq_key"], '---\noutcome: 改计划\ninstructions: "超限不可改计划"\n---\n', workdir=rb["workdir"], expect_ok=False)
    h.submit_ruling(rb["fq_key"], '---\noutcome: 超出授权\ninstructions: "请用户拍板"\nrecommendation: 返工\n---\n', workdir=rb["workdir"])

    # Part 2: plan v1 (review_limit=3) -> r1 fail, r2 pass -> 完成 & stopped -> plan v2 lowers review_limit=1 (no redo) -> merges cleanly!
    iss2, b2 = _open_stage31(h, "P6-调低上限不回溯推翻旧尝试", review_limit=3, retro=False)
    h.submit_receipt(
        b2["fq_key"],
        _receipt_done_md(
            reviews=[
                {
                    "round": 1,
                    "pass": False,
                    "blocking": 1,
                    "blocking_items": [{"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial"}],
                    "summary": "r1阻塞",
                },
                {"round": 2, "pass": True, "blocking": 0, "summary": "r2通过"},
            ]
        ),
        workdir=b2["workdir"],
    )
    h.record(
        "plan",
        iss2,
        _plan_md(2, [("3.1", "阶段交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, review_limit=1, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    f2 = fold_issue(h.issue_data(iss2), OWNER)
    assert f2.unit_attempts["3.1"][1].review_limit_locked is False
    # MUST confirm & merge 3.1#1 normally (NOT open ruling!)
    h.drain_merge_auto_confirm(iss2, "3.1", 1)
    assert is_unit_done(fold_issue(h.issue_data(iss2), OWNER), "3.1") is True


def scenario_r5_no_host_late_push(h: Harness) -> None:
    """无宿主交回后拒绝迟到推送，新分支合并并收尾。"""
    h.forge.data["host_unavailable"] = True
    h.forge.save()
    iss, first = _open_stage31(h, "无宿主交付后重做", retro=False)
    old = h.ensure_pr(iss, "3.1#1", head="a" * 40)
    h.set_pr_state(iss, "3.1#1", head_branch=first["branch"])
    h.submit_receipt(first["fq_key"], _receipt_done_md(), workdir=first["workdir"], auto_stop=False)
    stopped = h.stop_delivered(first["fq_key"])
    assert stopped["stopped"], stopped
    h.set_pr_state(iss, "3.1#1", head="b" * 40)
    merge, = h.next(iss)["actions"]
    assert merge["type"] == "合进基线", merge
    rejected = h.execute_action(merge)
    assert rejected["merged"] is False and rejected["reason"] == "PR 状态被改", rejected

    second = h.drain_auto_open(iss)
    assert second["branch"] == first["branch"].removesuffix("-r1") + "-r2", second
    assert "carried_over_pr" not in second, second
    assert old["pr"] in second["brief"] and old["head"] in second["brief"], second
    assert any(c.get("pr") == old["pr"] for c in (second.get("closed_obsolete_prs") or [])), second
    assert "已关闭旧 PR" not in second["brief"] and "逐条处理" in second["brief"], second
    assert h.issue_data(iss)["prs"]["3.1#1"]["state"] == "closed"

    new = h.ensure_pr(iss, "3.1#2", head="c" * 40)
    assert new["pr"] != old["pr"]
    h.set_pr_state(iss, "3.1#2", head_branch=second["branch"])
    h.set_pr_state(iss, "3.1#1", head="d" * 40)
    h.submit_receipt(second["fq_key"], _receipt_done_md(), workdir=second["workdir"])
    h.set_pr_state(iss, "3.1#1", state="open")
    confirm, = h.next(iss)["actions"]
    assert confirm["type"] == "记确认（自动通过）", confirm
    assert (confirm["pr"], confirm["head"]) == (new["pr"], new["head"]), confirm
    h.execute_action(confirm)
    h.set_pr_state(iss, "3.1#1", head="e" * 40)
    merge, = h.next(iss)["actions"]
    assert merge["type"] == "合进基线" and merge["attempt"] == 2, merge
    merged = h.execute_action(merge)
    assert merged["merged"], merged
    data = h.issue_data(iss)
    assert data["prs"]["3.1#1"]["state"] == "open", data["prs"]
    entry = data["merged_prs"]["3.1#2"]
    assert (entry["pr"], entry["head"]) == (new["pr"], new["head"]), entry

    h.cli("sync", "--issue", iss, "--cleanup-obsolete-prs", cwd_role=ROLE_SCHED)
    assert h.issue_data(iss)["prs"]["3.1#1"]["state"] == "closed"
    h.drain_actions(iss)
    data = h.issue_data(iss)
    assert data["state"] == "closed" and "loop:已结束" in data["labels"], data


def scenario_r5_patch_p7_brief_four_layer_priority(h: Harness) -> None:
    """P-7: 逐字断言简报四层规则优先级为 Loop 规范 > 工程规范 > 随包方法论 > 提示词，保留冲突让位声明且不含旧第四层文案"""
    iss, b1 = _open_stage31(h, "P7-四层规则优先级文案", retro=False)
    brief = b1["brief"]
    expected_line = "规则优先级（四层）：Loop 规范 > 工程规范 > 随包方法论 > 提示词。"
    assert expected_line in brief, brief
    assert "方法论覆盖规则" not in brief, brief
    assert "全局个人规则若与 Loop 规范或工程规范冲突，一律以 Loop 规范和工程规范为准" in brief, brief
    assert "Loop 硬协议不可覆盖" in brief and "默认内环实践自动让位" in brief, brief


R5_SCENARIOS = [
    ("R5-No-Host-Late-Push", "无宿主交回、停会话、拒绝迟到推送、关旧 PR 并换新分支、合并、收尾", scenario_r5_no_host_late_push),
    ("R5-S1", "R5-S1: 单一交回入口原子拆出 design/reviews/problems、禁私调独立写命令与折叠 Pass 2b 拦截孤儿/裁决 ask", scenario_r5_s1_single_delivery_and_fold_pass2b),
    ("R5-S2", "R5-S2: 宿主与Git矛盾立即停下敲搭档；run=off不掩盖强制结束；强制结束>偏离提醒；停跟无活锁", scenario_r5_s2_contradiction_and_exhaustive_fixes),
    ("R5-H1", "R5-H1: 交回即冻结（二次交回拒收 rc=1）与校验失败零半截写入（含 issue body 原子性）", scenario_r5_h1_atomic_and_freeze),
    ("R5-H2-H5", "R5-H2/H5: 交回后宿主仍 running、必须显式 loop stop 再推进/过 I8、stop 竞态仍新记与 stop-fail 拦推进", scenario_r5_h2_h5_explicit_stop_after_delivery),
    ("R5-H3", "R5-H3: 简报缺宿主会话时 next 报 waiting(on=巡检) 不傻等，patrol 遵循宽限期与 --ignore-grace", scenario_r5_h3_missing_host_session_and_grace),
    ("R5-H4", "R5-H4: 停止触发条件已存在后的迟到回执仅留痕冻结、丢弃附带记录与推进效力、停会话后执行原定处置", scenario_r5_h4_late_delivery_discarded),
    ("R5-R1", "R5-R1: loop close --result 完成对搭档与调度一律强校验 D1 全部前置条件，中途暂停/放弃允许", scenario_r5_r1_close_done_preconditions),
    ("R5-R2", "R5-R2: 回需求规划新路线强校验 stages 含 2 和 4 且 2 在 4 之前（CLI 与折叠生效复查双重校验）", scenario_r5_r2_back_to_planning_stages_order),
    ("R5-R3", "R5-R3: review_limit 永久绑定 attempt，调高或取消上限不解锁，attempt=1 禁放行和改计划，仅允许返工或超出授权，attempt>=2 仅允许超出授权", scenario_r5_r3_review_limit_permanent_lock),
    ("R5-R4", "R5-R4: 阶段 4 按有效问题台账校验（遗留待修阻断通过回执；交有问题允许直接引用遗留待修）", scenario_r5_r4_stage4_legacy_pending_problems),
    ("R5-R5-R8", "R5-R5/R8: 跨仓同号分支不碰撞；常规返工沿用 -r1 并自动继承 PR；redo/reset 递增 -r2 不继承旧 PR", scenario_r5_r5_r8_branch_isolation_and_pr_carryover),
    ("R5-R6", "R5-R6: 合并确认同时绑定 PR 号与完整 head SHA，同 SHA 换 PR 确认作废且答复旧 ask 不错绑新 PR", scenario_r5_r6_merge_confirm_binds_pr_and_head),
    ("R5-R7", "R5-R7: 双向写入日志对账检出平台缺失评论；巡检检出对账不符与正文哈希不符并停推进", scenario_r5_r7_bidirectional_reconcile_and_patrol),
    ("R5-R9", "R5-R9: 用户验收拒绝登记问题走修复批次（含阶段 4 复测闭环与无阶段 4 直接重开 5#2）", scenario_r5_r9_user_acceptance_fix_loop),
    ("R5-R10", "R5-R10: 全局主线/跟进会话并发上限（FIFO 排队与等名额，单需求过滤服从全局上限，非法值拒收）", scenario_r5_r10_global_concurrency_limits),
    ("R5-R11", "R5-R11: 确认后改测试期望或正文均按需求设计开关重问，运行中阶段 3+ 先停会话，关开关自动确认", scenario_r5_r11_design_change_reconfirm),
    ("R5-P1", "R5-P1: 只读随包方法论并忽略历史覆盖、4 层优先级与让位声明写入简报，空 models 输出 model=None", scenario_r5_p1_methods_and_optional_models),
    ("R5-P2", "R5-P2: loop guard 双平台（POSIX/PowerShell/cmd）拦截与放行、loop where、loop doctor 与 Windows 长路径", scenario_r5_p2_guard_where_doctor_and_longpath),
    ("R5-P3", "R5-P3: plan.tier 枚举校验、自动只升不降与 loop ask-downgrade 经用户同意降档", scenario_r5_p3_plan_tier_upgrade_and_downgrade),
    ("R5-P4", "R5-P4: macOS 大小写不敏感文件系统 XXN_LOOP_HOME 磁盘大小写规范化", scenario_r5_p4_macos_case_canonicalization),
    ("R5-Exhaustive-1-stop-fail-blocks-follow-open", "I4/R5-S2: 未解除 bell:stop-fail 暂停本需求一切推进动作（含禁开跟进），修复 void 且停完后恢复", scenario_r5_exhaustive_1_stop_fail_blocks_follow_open),
    ("R5-Exhaustive-2-stale-merge-pr-swap-status", "R5-R6: PR 号或 head 变更后旧合并动作记失败并要求重新交回，无关过时仍返回已失效", scenario_r5_exhaustive_2_stale_merge_pr_swap_status),
    ("R5-Patch-P1a", "改设计与阶段 5 搭档代记问题后识别迟到回执", scenario_r5_patch_p1a_late_delivery),
    ("R5-Patch-P1b", "改设计后作废重开未合入单元，保留已合入单元", scenario_r5_patch_p1b_design_invalidation),
    ("R5-Patch-P1c", "外部关单、损坏记录与裁决会话的迟到交回及恢复", scenario_r5_patch_p1c_late_recovery),
    ("R5-Patch-P2", "P-2: 阶段 5 运行中搭档代记验收问题（含/不含阶段 4 非竞态路径）正常停 5#1→3.修-B1→(4#2)→5#2→收尾", scenario_r5_patch_p2_stage5_running_partner_problem),
    ("R5-Patch-P3", "P-3: 新版路线省略 tier 自动继承上一版有效档位（CLI 与折叠对齐），初版省略默认定型后无确认降直行被拒", scenario_r5_patch_p3_plan_tier_inheritance),
    ("R5-Patch-P4", "P-4: 删除「推倒重来」自由文本子串匹配，否定句沿用 -r1 与开放 PR，仅结构化 reset=true 切 -r2", scenario_r5_patch_p4_no_chinese_substring_reset),
    ("R5-Patch-P5", "P-5: 附带 problems 的拒绝确认原样重放严格幂等（已存在、零新增评论、不生 problem:P1:2、不开 3.修-B2）", scenario_r5_patch_p5_confirm_with_problems_replay_idempotent),
    ("R5-Patch-P6", "P-6: 评审超限允许交卡住带全量连续评审并锁死转裁决（拒完成/待确认）；历史已交回尝试不受后续降上限回溯", scenario_r5_patch_p6_review_limit_stuck_history_and_anchor),
    ("R5-Patch-P7", "P-7: 简报四层规则优先级逐字断言（Loop 规范 > 工程规范 > 随包方法论 > 提示词）", scenario_r5_patch_p7_brief_four_layer_priority),
]
