"""R4 scenarios: I8 single-session, batch fix (3.修-B<k>), I5 write-log/SHA, and all R3 Astra & Carbon probes.

Imported and executed by run_scenarios.py under the unconditional independent checker hook.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from unittest import mock

from gate.scenarios.run_scenarios import (
    FULL_DESIGN_MD,
    OWNER,
    ROLE_PARTNER,
    ROLE_PATROL,
    ROLE_SCHED,
    BlockedDocError,
    Harness,
    _confirm_md,
    _plan_md,
    _receipt_done_md,
    _receipt_fix_md,
    _receipt_stuck_md,
    _run_md,
    _skip_indep_checker,
)
from xxn_lite_loop.engine import fold_issue
from xxn_lite_loop.schema import pr_token


def _open_stage32(h: Harness, title: str, **plan_kw: Any) -> tuple[str, dict[str, Any]]:
    """Open stage 3.2#1 cleanly (completes 3.1#1 first so delivery[0] is done)."""
    iss = h.new_issue(title, with_design_record=True)
    gates = {"进入阶段交付": "自动", "进入环境验证": "自动", **(plan_kw.pop("gates", {}) or {})}
    confirm = {"确认开工": "关", **(plan_kw.pop("confirm", {}) or {})}
    stages = plan_kw.pop("stages", [("3.1", "阶段交付 1/2"), ("3.2", "阶段交付 2/2"), ("4", "环境验证")])
    h.record("plan", iss, _plan_md(1, stages, gates=gates, confirm=confirm, **plan_kw), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b31 = h.drain_auto_open(iss)
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"])
    if confirm.get("合并进基线") == "开":
        h.ensure_pr(iss, "3.1#1")
        ak = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
        h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak], cwd_role=ROLE_PARTNER)
        m_res = h.execute_action(h.next(iss)["actions"][0])
        assert m_res["merged"] is True, m_res
    else:
        h.drain_merge_auto_confirm(iss, "3.1", 1)
    b32 = h.execute_action(h.next(iss)["actions"][0])
    assert b32["key"] == "brief:3.2#1", b32
    return iss, b32


def _unit_from_brief(b: dict[str, Any]) -> str:
    return b["key"][len("brief:"):].rsplit("#", 1)[0]


def _open_stage4(h: Harness, title: str, **plan_kw: Any) -> tuple[str, dict[str, Any]]:
    iss = h.new_issue(title, with_design_record=True)
    gates = {"进入环境验证": "自动", "进入需求规划": "自动", **(plan_kw.pop("gates", {}) or {})}
    stages = plan_kw.pop("stages", [("4", "环境验证")])
    h.record("plan", iss, _plan_md(1, stages, gates=gates, **plan_kw), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b4 = h.execute_action(h.next(iss)["actions"][0])
    assert b4["key"] == "brief:4#1", b4
    return iss, b4


# ===========================================================================
# R4 Single-Session / I8 / I4 / B2 / B6 / B7 Scenarios
# ===========================================================================

def scenario_r4_single_1_handover_wait(h: Harness) -> None:
    """R4-Single-1 (rev 1146): 换新 B1→调度调 loop stop 结束旧会话记 stopped→B2 开#2，不并发开"""
    iss, b32 = _open_stage32(h, "R4-换新先停再开", retro=False)
    h.record(
        "patrol",
        iss,
        f'---\nfinding: 上下文过长\ntarget: {b32["key"]}\nevidence: "85%"\n---\n超限',
        stage="3.2",
        attempt=1,
        cwd_role=ROLE_PATROL,
    )
    # B1: 调度结束旧会话（不得并发开 3.2#2）
    out_stop = h.next(iss)
    assert len(out_stop["actions"]) == 1, out_stop
    a_stop = out_stop["actions"][0]
    assert a_stop["type"] == "结束会话" and a_stop["key"] == f"stop:{iss}:3.2#1" and a_stop["local_brief_key"] == "brief:3.2#1", a_stop
    res_stop = h.execute_action(a_stop)
    assert res_stop["stopped"] is True and res_stop["status"] == "新记", res_stop

    # Old session stopped -> B2 opens 3.2#2!
    act_open = h.next(iss)["actions"][0]
    assert act_open["type"] == "开会话" and act_open["unit"] == "3.2" and act_open["attempt"] == 2, act_open
    b32_2 = h.execute_action(act_open)
    assert b32_2["key"] == "brief:3.2#2"


def scenario_r4_single_2_b6_stop_before_ruling(h: Harness) -> None:
    """R4-Single-2 (rev 1146): 运行中第 2 次偏离/轮数过多(B4)→先调 loop stop 结束会话记 stopped→再开裁决，绝不与原会话并发 # Covers R3-C-Probe3b"""
    iss, b32 = _open_stage32(h, "R4-B4先停再裁", retro=False)
    h.record("patrol", iss, f'---\nfinding: 偏离\ntarget: {b32["key"]}\nevidence: "1"\n---\n', stage="3.2", attempt=1, cwd_role=ROLE_PATROL)
    w1 = h.next(iss)["actions"][0]
    assert w1["type"] == "记门铃并敲门铃"
    h.execute_action(w1)

    h.record("patrol", iss, f'---\nfinding: 轮数过多\ntarget: {b32["key"]}\nevidence: "2"\n---\n', stage="3.2", attempt=1, cwd_role=ROLE_PATROL)
    # B4: 结束会话 first, MUST NOT open ruling concurrently!
    out_stop = h.next(iss)
    assert len(out_stop["actions"]) == 1, out_stop
    a_stop = out_stop["actions"][0]
    assert a_stop["type"] == "结束会话" and a_stop["key"] == f"stop:{iss}:3.2#1", a_stop
    h.execute_action(a_stop)

    act_r = h.next(iss)["actions"][0]
    assert act_r["type"] == "开会话" and act_r["session"] == "裁决", act_r


def scenario_r4_single_3_b7_stop_before_ruling(h: Harness) -> None:
    """R4-Single-3 (R5-S1/R5-H2): 随回执上报达 review_limit 失败→先调 loop stop 结束会话记 stopped→再开裁决 # Covers R3-C-Probe3a"""
    iss, b32 = _open_stage32(h, "R4-B5先停再裁", review_limit=1, retro=False)
    h.submit_receipt(
        b32["fq_key"],
        _receipt_stuck_md(
            "卡住",
            reviews=[{
                "round": 1,
                "pass": False,
                "blocking": 2,
                "blocking_items": [
                    {"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial"},
                    {"anchor": "AC-2", "trigger_surface": "normal_repo_workflow", "scope_origin": "r1_initial"},
                ],
                "summary": "阻塞",
            }],
        ),
        workdir=b32["workdir"],
        auto_stop=False,
    )

    out_stop = h.next(iss)
    assert len(out_stop["actions"]) == 1, out_stop
    a_stop = out_stop["actions"][0]
    assert a_stop["type"] == "结束会话" and a_stop["key"] == f"stop:{iss}:3.2#1", a_stop
    h.execute_action(a_stop)

    act_r = h.next(iss)["actions"][0]
    assert act_r["type"] == "开会话" and act_r["session"] == "裁决", act_r


def scenario_r4_single_4_general_i4_deleted_stage(h: Harness) -> None:
    """R4-Single-4 (rev 1146): 通用 I4：plan v2 删掉运行中的 3.2 → 先发结束会话动作，I8 挡住 4#1 直到 3.2#1 记 stopped # Covers R3-C-Probe3c"""
    iss, b32 = _open_stage32(h, "R4-I4删阶段先停旧", retro=False)
    # plan v2 drops 3.2 without redo
    h.record(
        "plan",
        iss,
        _plan_md(2, [("3.1", "阶段交付 1/1"), ("4", "环境验证")], gates={"进入阶段交付": "自动", "进入环境验证": "自动"}, confirm={"确认开工": "关"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    out_stop = h.next(iss)
    # I8 blocks opening 4#1 while 3.2#1 is still running; only 结束会话 is emitted!
    assert len(out_stop["actions"]) == 1, out_stop
    a_stop = out_stop["actions"][0]
    assert a_stop["type"] == "结束会话" and a_stop["key"] == f"stop:{iss}:3.2#1", a_stop
    h.execute_action(a_stop)

    act_4 = h.next(iss)["actions"][0]
    assert act_4["type"] == "开会话" and act_4["unit"] == "4" and act_4["attempt"] == 1, act_4


def scenario_r4_single_5_late_receipt(h: Harness) -> None:
    """R4-Single-5 (rev 1146): 记了 stopped 之后晚到的回执被 CLI 拒收；绕过 CLI 强写进 Git 的也被折成坏记录(A1)，绝不推进单元 # Covers R3-A-4"""
    iss, b4 = _open_stage4(h, "R4-停后晚到回执拒收", stages=[("4", "环境验证"), ("5", "上线准备")], gates={"进入上线准备": "自动"}, retro=False)
    h.record("patrol", iss, f'---\nfinding: 上下文过长\ntarget: {b4["key"]}\nevidence: "90%"\n---\n超限', stage="4", attempt=1, cwd_role=ROLE_PATROL)
    a_stop = h.next(iss)["actions"][0]
    assert a_stop["type"] == "结束会话" and a_stop["key"] == f"stop:{iss}:4#1", a_stop
    h.execute_action(a_stop)

    # Late receipt(status=完成, result=通过) via CLI AFTER stopped -> REJECTED!
    h.submit_receipt(b4["fq_key"], _receipt_done_md(result="通过"), workdir=b4["workdir"], expect_ok=False)
    # MUST open 4#2 (handover B2), MUST NOT advance to stage 5!
    out_next = h.next(iss)
    assert len(out_next["actions"]) == 1 and out_next["actions"][0]["unit"] == "4" and out_next["actions"][0]["attempt"] == 2, out_next

    # Also verify bypassed late receipt written directly to Git after stopped -> folded as corrupted (A1), NEVER advances to stage 5!
    iss2, b4_2 = _open_stage4(h, "R4-停后绕过CLI晚到回执按坏记录", stages=[("4", "环境验证"), ("5", "上线准备")], gates={"进入上线准备": "自动"}, retro=False)
    h.record("patrol", iss2, f'---\nfinding: 上下文过长\ntarget: {b4_2["key"]}\nevidence: "90%"\n---\n超限', stage="4", attempt=1, cwd_role=ROLE_PATROL)
    h.execute_action(h.next(iss2)["actions"][0])  # loop stop -> stopped
    bypassed_rec = {
        "v": 1, "kind": "receipt", "key": "receipt:4#1", "by": "阶段", "stage": "4", "attempt": 1,
        "refs": ["brief:4#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
        "result": "通过", "at": "2026-12-05T00:00:00+08:00",
    }
    h.mutate_issue(
        iss2,
        lambda d: d["comments"].append(
            {"id": 9899, "author": OWNER, "body": f"<!-- loop:v1\n{json.dumps(bypassed_rec, ensure_ascii=False)}\n-->", "created_at": "2026-12-05T00:00:00+08:00", "url": "u"}
        ),
    )
    out_a1 = h.next(iss2)
    assert len(out_a1["actions"]) == 1 and out_a1["actions"][0]["type"] == "记门铃并敲门铃" and out_a1["actions"][0]["to"] == "搭档", out_a1
    assert "corrupt" in out_a1["actions"][0]["for"], out_a1


def scenario_r4_single_6_follow_parallel_with_mainline(h: Harness) -> None:
    """R4-Single-6 跟进不算主线会话：可与主线阶段会话并行开跑，互不违反 I8"""
    iss, b4 = _open_stage4(h, "R4-跟进与主线并行", stages=[("4", "环境验证"), ("5", "上线准备")], gates={"进入上线准备": "自动"}, retro=False)
    h.record("follow", iss, '---\naction: 开始\ngroup: "项目群"\n---\n开始跟进', cwd_role=ROLE_PARTNER)
    # While 4#1 (mainline) is running, 跟进#1 opens freely!
    bfol = h.execute_action(h.next(iss)["actions"][0])
    assert bfol["key"] == "brief:跟进#1", bfol

    out_both = h.next(iss)
    assert not out_both["actions"] and {w["unit"] for w in out_both["waiting"]} == {"4", "跟进"}, out_both

    # Finishing 4#1 allows opening 5#1 even while 跟进#1 is STILL running!
    h.submit_receipt(b4["fq_key"], _receipt_done_md(result="通过"), workdir=b4["workdir"])
    b5 = h.execute_action(h.next(iss)["actions"][0])
    assert b5["key"] == "brief:5#1", b5


def scenario_r4_single_7_ruling_done_on_record_not_blocking_i8(h: Harness) -> None:
    """R4-Single-7 (R5-S1/R5-H2): 裁决会话交出超出授权后先由调度停会话，再由调度统一记待您裁决，裁决会话不得调 loop ask"""
    iss, b4 = _open_stage4(h, "R4-裁决交差不挡I8", retro=False)
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(result="有问题", problems=[{"pid": "P1", "triage": "有争议", "state": "待修", "baseline": "s1", "body": "p1"}]),
        workdir=b4["workdir"],
    )
    rb = h.execute_action(h.next(iss)["actions"][0])
    h.submit_ruling(
        rb["fq_key"],
        '---\noutcome: 超出授权\ninstructions: "需用户决定"\nrecommendation: 修\n---\n超出授权',
        workdir=rb["workdir"],
        auto_stop=False,
    )

    # R5-H2: Must stop ruling session BEFORE emitting ask:待您裁决
    out_stop = h.next(iss)
    assert len(out_stop["actions"]) == 1 and out_stop["actions"][0]["type"] == "结束会话", out_stop
    h.execute_action(out_stop["actions"][0])

    # After stopped: scheduler emits ask:待您裁决 with recommendation from ruling
    out = h.next(iss)
    assert out["actions"][0]["type"] == "记待您确认并敲搭档" and out["actions"][0]["ask_key"] == f"{iss}:ask:待您裁决:裁决:problem:P1:1#1", out
    assert not any(w.get("on") == "会话" for w in out["waiting"]), out

    res1 = h.execute_action(out["actions"][0])
    assert res1["status"] == "新记"
    # R5-S1: Ruling session calling loop ask is forbidden (rc=1)
    h.submit_ask(rb["fq_key"], '---\ntopic: 待您裁决\nrecommendation: 修\n---\n补记同key', workdir=rb["workdir"], expect_ok=False)


# ===========================================================================
# R4 Batch Fix (3.修-B<k>, D6, D7) Scenarios
# ===========================================================================

def scenario_r4_batch_1_all_fixed(h: Harness) -> None:
    """R4-Batch-1 两个待修问题合成一个批次 3.修-B1，全修好合基线后双折叠已修并开 4#2"""
    iss, b4 = _open_stage4(h, "R4-批量修全修好", retro=False)
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(
            result="有问题",
            problems=[
                {"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "p1"},
                {"pid": "P2", "triage": "修", "state": "待修", "baseline": "s1", "body": "p2"},
            ],
        ),
        workdir=b4["workdir"],
    )

    act = h.next(iss)["actions"][0]
    assert act["unit"] == "3.修-B1" and act["problems"] == ["P1", "P2"], act
    fb = h.execute_action(act)
    assert fb["key"] == "brief:3.修-B1#1"

    h.submit_receipt(fb["fq_key"], _receipt_fix_md({"P1": "修好", "P2": "修好"}), workdir=fb["workdir"])
    h.drain_merge_auto_confirm(iss, "3.修-B1", 1)

    folded = fold_issue(h.issue_data(iss), OWNER)
    assert folded.problems["P1"].state == "已修" and folded.problems["P2"].state == "已修"
    out_retest = h.next(iss)
    assert out_retest["actions"][0]["unit"] == "4" and out_retest["actions"][0]["attempt"] == 2, out_retest


def scenario_r4_batch_2_partial_fix_and_validation(h: Harness) -> None:
    """R4-Batch-2 (rev 1134) 部分修好({P1:修好, P2:没修好})→校验缺项/全没修好交完成均被拒→合基线后先开 4#2 复测，复测回执后未修好的 P2 与新发现的 P3 一起进 3.修-B2"""
    iss, b4 = _open_stage4(h, "R4-批量修部分修好", retro=False)
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(
            result="有问题",
            problems=[
                {"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "p1"},
                {"pid": "P2", "triage": "修", "state": "待修", "baseline": "s1", "body": "p2"},
            ],
        ),
        workdir=b4["workdir"],
    )

    fb1 = h.execute_action(h.next(iss)["actions"][0])
    # Missing P2 in fixes -> rejected
    h.submit_receipt(fb1["fq_key"], _receipt_fix_md({"P1": "修好"}), workdir=fb1["workdir"], expect_ok=False)
    # All 没修好 with status=完成 -> rejected
    h.submit_receipt(fb1["fq_key"], _receipt_fix_md({"P1": "没修好", "P2": "没修好"}), workdir=fb1["workdir"], expect_ok=False)
    # Partial fix {P1: 修好, P2: 没修好} -> accepted
    h.submit_receipt(fb1["fq_key"], _receipt_fix_md({"P1": "修好", "P2": "没修好"}), workdir=fb1["workdir"])
    h.drain_merge_auto_confirm(iss, "3.修-B1", 1)

    folded = fold_issue(h.issue_data(iss), OWNER)
    assert folded.problems["P1"].state == "已修" and folded.problems["P2"].state == "待修"
    assert folded.problems["P2"].unfixed_streak == 1

    # rev 1134 D7: 一批做完先复测 (4#2)，而不是直接开 3.修-B2！
    act_retest = h.next(iss)["actions"][0]
    assert act_retest["unit"] == "4" and act_retest["attempt"] == 2, act_retest
    b4_2 = h.execute_action(act_retest)
    # Retest verifies P1 and discovers new P3; P2 remains 待修
    h.submit_receipt(
        b4_2["fq_key"],
        _receipt_done_md(
            result="有问题",
            problems=[
                {"pid": "P1", "triage": "修", "state": "已复测", "baseline": "s2", "body": "p1 ok"},
                {"pid": "P3", "triage": "修", "state": "待修", "baseline": "s2", "body": "p3 new"},
            ],
        ),
        workdir=b4_2["workdir"],
    )

    # D6 ③ now opens 3.修-B2 combining unfixed P2 + newly discovered P3!
    act2 = h.next(iss)["actions"][0]
    assert act2["unit"] == "3.修-B2" and act2["problems"] == ["P2", "P3"], act2


def scenario_r4_batch_3_two_unfixed_ruling_and_monotonic_k(h: Harness) -> None:
    """R4-Batch-3 (rev 1134) 同问题连续两批没修好（每批做完先复测）→D6 ①开裁决 裁决:receipt:3.修-B2#1:P2；redo 后批次号递增至 B3"""
    iss, b4 = _open_stage4(h, "R4-连续两批没修好转裁决", retro=False)
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(
            result="有问题",
            problems=[
                {"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "p1"},
                {"pid": "P2", "triage": "修", "state": "待修", "baseline": "s1", "body": "p2"},
                {"pid": "P3", "triage": "修", "state": "待修", "baseline": "s1", "body": "p3"},
            ],
        ),
        workdir=b4["workdir"],
    )

    # Batch 1: P1 fixed, P2 & P3 unfixed -> merges -> D7 opens 4#2 retest!
    fb1 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(fb1["fq_key"], _receipt_fix_md({"P1": "修好", "P2": "没修好", "P3": "没修好"}), workdir=fb1["workdir"])
    h.drain_merge_auto_confirm(iss, "3.修-B1", 1)

    b4_2 = h.execute_action(h.next(iss)["actions"][0])
    assert b4_2["key"] == "brief:4#2", b4_2
    h.submit_receipt(
        b4_2["fq_key"],
        _receipt_done_md(
            result="有问题",
            problems=[{"pid": "P2", "triage": "修", "state": "待修", "baseline": "s2", "body": "p2 复测仍未修好"}],
        ),
        workdir=b4_2["workdir"],
    )

    # Batch 2: P3 fixed, P2 unfixed 2nd consecutive time -> merges -> D7 opens 4#3 retest!
    fb2 = h.execute_action(h.next(iss)["actions"][0])
    assert fb2["key"] == "brief:3.修-B2#1", fb2
    h.submit_receipt(fb2["fq_key"], _receipt_fix_md({"P2": "没修好", "P3": "修好"}), workdir=fb2["workdir"])
    h.drain_merge_auto_confirm(iss, "3.修-B2", 1)

    b4_3 = h.execute_action(h.next(iss)["actions"][0])
    assert b4_3["key"] == "brief:4#3", b4_3
    h.submit_receipt(
        b4_3["fq_key"],
        _receipt_done_md(
            result="有问题",
            problems=[{"pid": "P2", "triage": "修", "state": "待修", "baseline": "s3", "body": "p2 连续两批仍未修好"}],
        ),
        workdir=b4_3["workdir"],
    )

    # After 4#3 receipt, D6 ① triggers ruling with key 裁决:receipt:3.修-B2#1:P2
    act_r = h.next(iss)["actions"][0]
    assert act_r["session"] == "裁决" and act_r["unit"] == "裁决:receipt:3.修-B2#1:P2", act_r
    rb = h.execute_action(act_r)
    h.submit_ruling(rb["fq_key"], '---\noutcome: 问题分诊\ninstructions: "P2 暂不修"\ntriage:\n  P2: 不修\n---\n', workdir=rb["workdir"])

    # D7 opens 4#4
    b4_4 = h.execute_action(h.next(iss)["actions"][0])
    assert b4_4["key"] == "brief:4#4", b4_4
    # redo=['4'] -> 4#5 reports new P4 -> batch number MUST continue at 3.修-B3 (NOT B1)!
    h.record("plan", iss, _plan_md(2, [("4", "环境验证")], gates={"进入环境验证": "自动"}, retro=False, redo=["4"]), cwd_role=ROLE_PARTNER)
    a_stop = h.next(iss)["actions"][0]
    assert a_stop["type"] == "结束会话" and a_stop["key"] == f"stop:{iss}:4#4", a_stop
    h.execute_action(a_stop)
    b4_5 = h.execute_action(h.next(iss)["actions"][0])
    assert b4_5["key"] == "brief:4#5", b4_5
    h.submit_receipt(
        b4_5["fq_key"],
        _receipt_done_md(
            result="有问题",
            problems=[{"pid": "P4", "triage": "修", "state": "待修", "baseline": "s2", "body": "p4"}],
        ),
        workdir=b4_5["workdir"],
    )
    act_b3 = h.next(iss)["actions"][0]
    assert act_b3["unit"] == "3.修-B3" and act_b3["problems"] == ["P4"], act_b3


def scenario_r4_batch_4_serial_disputed_rulings(h: Harness) -> None:
    """R4-Batch-4 D6 ①按 pid 顺序串行裁决争议问题（P1→P2），全部裁完才开 3.修-B1 # Covers R3-C-Probe5a"""
    iss, b4 = _open_stage4(h, "R4-争议串行裁决", retro=False)
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(
            result="有问题",
            problems=[
                {"pid": "P2", "triage": "有争议", "state": "待修", "baseline": "s1", "body": "p2"},
                {"pid": "P1", "triage": "有争议", "state": "待修", "baseline": "s1", "body": "p1"},
                {"pid": "P3", "triage": "修", "state": "待修", "baseline": "s1", "body": "p3"},
            ],
        ),
        workdir=b4["workdir"],
    )

    # ONLY P1 ruling opens first (sorted by pid!)
    out1 = h.next(iss)
    assert len(out1["actions"]) == 1 and out1["actions"][0]["unit"] == "裁决:problem:P1:1", out1
    rb1 = h.execute_action(out1["actions"][0])
    h.submit_ruling(rb1["fq_key"], '---\noutcome: 问题分诊\ninstructions: "P1修"\ntriage:\n  P1: 修\n---\n', workdir=rb1["workdir"])

    # Next ONLY P2 ruling opens
    out2 = h.next(iss)
    assert len(out2["actions"]) == 1 and out2["actions"][0]["unit"] == "裁决:problem:P2:1", out2
    rb2 = h.execute_action(out2["actions"][0])
    h.submit_ruling(rb2["fq_key"], '---\noutcome: 问题分诊\ninstructions: "P2不修"\ntriage:\n  P2: 不修\n---\n', workdir=rb2["workdir"])

    # Now D6 ③ opens 3.修-B1 with ["P1", "P3"]
    out3 = h.next(iss)
    assert len(out3["actions"]) == 1 and out3["actions"][0]["unit"] == "3.修-B1" and out3["actions"][0]["problems"] == ["P1", "P3"], out3


def scenario_r4_batch_5_redesign_all_answered_before_batch(h: Harness) -> None:
    """R4-Batch-5 D6 ②多个改设计同时问出，全部答完才开 3.修-B1"""
    iss, b4 = _open_stage4(h, "R4-改设计全答完才开修复", retro=False)
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(
            result="有问题",
            problems=[
                {"pid": "P1", "triage": "改设计", "state": "待修", "baseline": "s1", "body": "p1"},
                {"pid": "P2", "triage": "改设计", "state": "待修", "baseline": "s1", "body": "p2"},
                {"pid": "P3", "triage": "修", "state": "待修", "baseline": "s1", "body": "p3"},
            ],
        ),
        workdir=b4["workdir"],
    )

    out_asks = h.next(iss)
    assert len(out_asks["actions"]) == 2 and all(a["topic"] == "改设计" for a in out_asks["actions"]), out_asks
    aks = [h.execute_action(a)["ask_key"] for a in out_asks["actions"]]

    # Answer ONLY P1 -> MUST wait for P2, NOT open 3.修-B1 yet!
    h.record("confirm", iss, _confirm_md(choice="改为修"), refs=[aks[0]], cwd_role=ROLE_PARTNER)
    out_mid = h.next(iss)
    assert out_mid["actions"] == [] and out_mid["waiting"][0]["on"] == "用户", out_mid

    # Answer P2 -> now D6 ③ opens 3.修-B1 with ["P1", "P2", "P3"]!
    h.record("confirm", iss, _confirm_md(choice="改为修"), refs=[aks[1]], cwd_role=ROLE_PARTNER)
    out_fix = h.next(iss)
    assert len(out_fix["actions"]) == 1 and out_fix["actions"][0]["unit"] == "3.修-B1" and out_fix["actions"][0]["problems"] == ["P1", "P2", "P3"], out_fix


# ===========================================================================
# R4 I5 Minimal Fix: R4-I2 (Confirm Bound to Head SHA) & R4-I3 (Write-Log Reconcile)
# ===========================================================================

def scenario_r4_i2_sha_change_reconfirm(h: Harness) -> None:
    """R4-I2 合并确认绑定 pr 与 head SHA：确认后 PR 换提交→loop merge 拒合并→新一轮交回后才确认新 SHA"""
    iss, b32 = _open_stage32(h, "R4-I2确认绑定SHA", stages=[("3.1", "交付1"), ("3.2", "交付2")], confirm={"合并进基线": "开"}, retro=False)
    sha_a = "aaaa1111bbbb2222"
    h.ensure_pr(iss, "3.2#1", pr="PR #32", head=sha_a)
    h.submit_receipt(b32["fq_key"], _receipt_done_md(), workdir=b32["workdir"])
    sha_b = "cccc3333dddd4444"

    # B9 asks for pr_tok + sha_a[:8]
    pt32 = pr_token("PR #32")
    a_ask1 = h.next(iss)["actions"][0]
    assert a_ask1["ask_key"] == f"{iss}:ask:合并进基线:3.2#1:{pt32}:{sha_a[:8]}", a_ask1
    ak1 = h.execute_action(a_ask1)["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak1], cwd_role=ROLE_PARTNER)

    # Check confirm record bound pr & head=sha_a
    conf1 = fold_issue(h.issue_data(iss), OWNER).confirms_by_ask[ak1]
    assert conf1.get("pr") == "PR #32" and conf1.get("head") == sha_a, conf1

    # Before loop merge runs, someone pushes a new commit (head changes to sha_b)!
    m_act = h.next(iss)["actions"][0]
    assert m_act["type"] == "合进基线", m_act
    h.forge.reload()
    h.forge.update_pr_head(iss, "3.2#1", sha_b)

    # The new head requires a new delivery even though the previous one was confirmed.
    m_res = json.loads(h.cli("merge", "--action", m_act["key"], cwd_role=ROLE_SCHED).stdout)
    assert m_res["merged"] is False and m_res["reason"] == "PR 状态被改", m_res
    h.forge.reload()
    assert not h.forge.is_pr_merged(iss, "3.2#1")

    b32_retry = h.drain_auto_open(iss)
    assert b32_retry["key"] == "brief:3.2#2", b32_retry
    h.submit_receipt(b32_retry["fq_key"], _receipt_done_md(), workdir=b32_retry["workdir"])
    a_ask2 = h.next(iss)["actions"][0]
    assert a_ask2["ask_key"] == f"{iss}:ask:合并进基线:3.2#2:{pt32}:{sha_b[:8]}", a_ask2
    ak2 = h.execute_action(a_ask2)["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak2], cwd_role=ROLE_PARTNER)

    m_res2 = h.execute_action(h.next(iss)["actions"][0])
    assert m_res2["merged"] is True, m_res2
    assert h.next(iss)["actions"][0]["type"] == "记收尾"


def scenario_r4_i3_writelog_merge(h: Harness) -> None:
    """R4-I3 写入日志对账：绕过脚本直接注入/篡改本人评论→loop merge 拒合、记对账不符门铃敲搭档→void 后恢复合并"""
    iss, b32 = _open_stage32(h, "R4-I3合并前对账不符", stages=[("3.1", "交付1"), ("3.2", "交付2")], confirm={"合并进基线": "开"}, retro=False)
    h.ensure_pr(iss, "3.2#1", pr="PR #32", head="1111222233334444")
    h.submit_receipt(b32["fq_key"], _receipt_done_md(), workdir=b32["workdir"])

    ak = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak], cwd_role=ROLE_PARTNER)

    # Inject an unlogged comment authored by OWNER directly into forge (simulating script bypass!)
    unlogged_rec = {
        "v": 1, "kind": "bell", "key": "bell:forged:unlogged", "by": "调度",
        "to": "搭档", "for": "forged", "at": "2026-12-05T00:00:00+08:00",
    }
    h.mutate_issue(
        iss,
        lambda d: d["comments"].append(
            {"id": 9801, "author": OWNER, "body": f"**【Loop】未入账评论**\n\n<!-- loop:v1\n{json.dumps(unlogged_rec, ensure_ascii=False)}\n-->", "created_at": "2026-12-05T00:00:00+08:00", "url": "u"}
        ),
    )

    m_act = h.next(iss)["actions"][0]
    assert m_act["type"] == "合进基线", m_act
    m_res = json.loads(h.cli("merge", "--action", m_act["key"], cwd_role=ROLE_SCHED).stdout)
    assert m_res["merged"] is False and m_res.get("status") == "对账不符", m_res
    h.forge.reload()
    assert not h.forge.is_pr_merged(iss, "3.2#1")

    # Next waits on 搭档 due to reconcile mismatch bell
    out_w = h.next(iss)
    assert out_w["actions"] == [] and any(w["on"] == "搭档" for w in out_w["waiting"]), out_w

    # Partner voids unlogged comment AND reconcile-mismatch bell -> merge proceeds cleanly!
    bell_cid = [c["id"] for c in h.issue_data(iss)["comments"] if "bell:reconcile-mismatch:" in c["body"]][-1]
    h.cli("void", "--issue", iss, "--comment", "9801", "--reason", "未入账评论作废", cwd_role=ROLE_PARTNER)
    h.cli("void", "--issue", iss, "--comment", str(bell_cid), "--reason", "对账不符门铃已处理", cwd_role=ROLE_PARTNER)
    m_res2 = h.execute_action(h.next(iss)["actions"][0])
    assert m_res2["merged"] is True, m_res2


def scenario_r4_i3_writelog_close(h: Harness) -> None:
    """R4-I3 记收尾前对账：存在未入写入日志的本人评论→loop close --action 拒记收尾、记对账不符门铃敲搭档→void 后恢复"""
    iss, b4 = _open_stage4(h, "R4-I3收尾前对账不符", retro=False)
    h.submit_receipt(b4["fq_key"], _receipt_done_md(result="通过"), workdir=b4["workdir"])

    # Tamper with an existing owner comment's human-readable line directly on forge (JSON block stays valid!)
    def _tamper(d: dict[str, Any]) -> None:
        for c in reversed(d["comments"]):
            if '"kind":"receipt"' in c["body"]:
                c["body"] = c["body"].replace("回执", "已篡改回执", 1)
                return
        raise AssertionError("receipt comment not found")
    h.mutate_issue(iss, _tamper)

    act_cl = h.next(iss)["actions"][0]
    assert act_cl["type"] == "记收尾", act_cl
    cl_res = json.loads(h.cli("close", "--action", act_cl["key"], cwd_role=ROLE_SCHED).stdout)
    assert cl_res.get("status") == "对账不符" and cl_res.get("closed") is False, cl_res
    assert fold_issue(h.issue_data(iss), OWNER).close is None

    out_w = h.next(iss)
    assert out_w["actions"] == [] and any(w["on"] == "搭档" for w in out_w["waiting"]), out_w


# ===========================================================================
# R3 Astra Probes (R3-A-1..R3-A-7)
# ===========================================================================

def scenario_r3_a1a_pr_vanished_at_merge(h: Harness) -> None:
    """R3-A-1a (Astra fix): PR 在 B9 确认后但在 B10 loop merge 前消失→记 merge(找不到 PR) 换新，问题保持待修不误折叠已修"""
    iss, b4 = _open_stage4(h, "R3-A1a-合并时找不到PR", confirm={"合并进基线": "开"}, retro=False)
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(result="有问题", problems=[{"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "p1"}]),
        workdir=b4["workdir"],
    )

    fb = h.execute_action(h.next(iss)["actions"][0])
    h.ensure_pr(iss, "3.修-B1#1", pr="PR #91", head="9191aaaa2222bbbb")
    h.submit_receipt(fb["fq_key"], _receipt_fix_md({"P1": "修好"}), workdir=fb["workdir"])

    ak = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak], cwd_role=ROLE_PARTNER)
    m_act = h.next(iss)["actions"][0]
    assert m_act["type"] == "合进基线"

    # PR vanishes before B10 merge
    h.forge.reload()
    h.forge.delete_pr(iss, "3.修-B1#1")

    m_res = json.loads(h.cli("merge", "--action", m_act["key"], cwd_role=ROLE_SCHED).stdout)
    assert m_res["merged"] is False and m_res["reason"] == "找不到 PR", m_res
    assert fold_issue(h.issue_data(iss), OWNER).problems["P1"].state == "待修"

    # Handover to 3.修-B1#2
    act2 = h.next(iss)["actions"][0]
    assert act2["type"] == "开会话" and act2["unit"] == "3.修-B1" and act2["attempt"] == 2, act2


def scenario_r3_a1b_missing_required_ci(h: Harness) -> None:
    """R3-A-1b (Astra fix): PR 缺少必需的 CI 结果→loop merge 拒合、记 merge(缺必需的 CI 结果) 并换新"""
    h.set_preferences(patrol={"ci_pending_grace_seconds": 0})
    iss, b32 = _open_stage32(h, "R3-A1b-缺必需CI结果", stages=[("3.1", "交付1"), ("3.2", "交付2")], confirm={"合并进基线": "开"}, retro=False)
    h.ensure_pr(iss, "3.2#1", pr="PR #92", head="9292aaaa2222bbbb", required_ci={"build": "pass", "test": None})
    h.submit_receipt(b32["fq_key"], _receipt_done_md(), workdir=b32["workdir"])

    ak = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak], cwd_role=ROLE_PARTNER)
    m_act = h.next(iss)["actions"][0]
    m_res = json.loads(h.cli("merge", "--action", m_act["key"], cwd_role=ROLE_SCHED).stdout)
    assert m_res["merged"] is False and m_res["reason"] == "缺必需的 CI 结果", m_res

    act2 = h.next(iss)["actions"][0]
    assert act2["type"] == "开会话" and act2["unit"] == "3.2" and act2["attempt"] == 2, act2


def scenario_r3_a1c_no_pr_at_b9(h: Harness) -> None:
    """R3-A-1c (Astra fix has=False, rev 1134): 平台上从未存在 PR 时，B9 不问合并进基线确认，直接走 B10 记 merge(找不到 PR) 并换新，问题保持待修"""
    iss, b4 = _open_stage4(h, "R3-A1c-无PR直走B10失败", confirm={"合并进基线": "开"}, retro=False)
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(result="有问题", problems=[{"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "p1"}]),
        workdir=b4["workdir"],
    )

    fb = h.execute_action(h.next(iss)["actions"][0])
    assert fb["key"] == "brief:3.修-B1#1", fb
    # Submit receipt WITHOUT any PR existing on platform (prs={})!
    h.submit_receipt(fb["fq_key"], _receipt_fix_md({"P1": "修好"}), workdir=fb["workdir"], prepare_pr=False)

    # rev 1134 B9: skips 合并进基线 confirmation, goes directly to B10 合进基线!
    out_m = h.next(iss)
    assert len(out_m["actions"]) == 1 and out_m["actions"][0]["type"] == "合进基线", out_m
    m_res = json.loads(h.cli("merge", "--action", out_m["actions"][0]["key"], cwd_role=ROLE_SCHED).stdout)
    assert m_res["merged"] is False and m_res["reason"] == "找不到 PR", m_res

    # Problem stays 待修 and unit hands over to 3.修-B1#2!
    assert fold_issue(h.issue_data(iss), OWNER).problems["P1"].state == "待修"
    act2 = h.next(iss)["actions"][0]
    assert act2["type"] == "开会话" and act2["unit"] == "3.修-B1" and act2["attempt"] == 2, act2


def scenario_r3_a2_plan_late_redo_validation(h: Harness) -> None:
    """R3-A-2 (Astra planexit): 提前写带 refs=[ask:改设计] 但缺 redo 4 的路线→选回需求规划后生效复查不合格，仍停旧路线等搭档 # Covers R3-C-Probe4"""
    iss = h.new_issue("R3-A2-路线生效时复查redo", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(1, [("2", "需求规划"), ("4", "环境验证")], gates={"进入需求规划": "自动", "进入环境验证": "自动"}, confirm={"需求设计": "关", "测试期望": "关"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b2 = h.execute_action(h.next(iss)["actions"][0])
    assert b2["key"] == "brief:2#1"
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"])
    h.drain_actions(iss)  # auto-confirms stage 2 + opens 4#1
    b4_wd = h.legacy_workdir(iss, "4", 1)
    h.submit_receipt(
        f"{iss}:brief:4#1",
        _receipt_done_md(result="有问题", problems=[{"pid": "P1", "triage": "有争议", "state": "待修", "baseline": "s1", "body": "p1"}]),
        workdir=b4_wd,
    )

    rb = h.execute_action(h.next(iss)["actions"][0])
    h.submit_ruling(rb["fq_key"], '---\noutcome: 超出授权\ninstructions: "交用户决定"\n---\n', workdir=rb["workdir"])
    ak = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    # Partner writes plan v2 referencing ak BEFORE user answers, with ONLY redo=["2"] (missing "4")!
    h.record(
        "plan",
        iss,
        _plan_md(2, [("2", "需求规划"), ("4", "环境验证")], gates={"进入需求规划": "自动", "进入环境验证": "自动"}, confirm={"需求设计": "关", "测试期望": "关"}, retro=False, redo=["2"]),
        refs=[ak],
        cwd_role=ROLE_PARTNER,
    )
    # User answers 回需求规划 -> plan v2 MUST fail late activation check (redo missing "4")!
    h.record("confirm", iss, _confirm_md(choice="回需求规划"), refs=[ak], cwd_role=ROLE_PARTNER)
    out_w = h.next(iss)
    assert out_w["actions"] == [] and out_w["waiting"][0]["on"] == "搭档", out_w
    assert fold_issue(h.issue_data(iss), OWNER).plan["version"] == 1

    # Partner posts valid plan v3 with redo=["2", "4"] -> takes effect and opens 2#2!
    h.record(
        "plan",
        iss,
        _plan_md(3, [("2", "需求规划"), ("4", "环境验证")], gates={"进入需求规划": "自动", "进入环境验证": "自动"}, confirm={"需求设计": "关", "测试期望": "关"}, retro=False, redo=["2", "4"]),
        refs=[ak],
        cwd_role=ROLE_PARTNER,
    )
    act_22 = h.next(iss)["actions"][0]
    assert act_22["unit"] == "2" and act_22["attempt"] == 2, act_22


def scenario_r3_a3_review_limit_early_pass_no_cancel(h: Harness) -> None:
    """R3-A-3 (Astra reviewpass / R5-S1): review_limit=2 时 r1 通过、r2 未通过仍锁死 attempt，r3 被拒，先停后裁"""
    iss, b32 = _open_stage32(h, "R3-A3-早轮通过不抵消上限轮失败", review_limit=2, retro=False)
    # Round 3 (> limit 2) bundled in receipt -> rejected (zero writes)
    h.submit_receipt(
        b32["fq_key"],
        _receipt_done_md(
            reviews=[
                {"round": 1, "pass": True, "blocking": 0, "summary": "通过"},
                {
                    "round": 2,
                    "pass": False,
                    "blocking": 1,
                    "blocking_items": [{"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_unfixed"}],
                    "summary": "新阻塞",
                },
                {"round": 3, "pass": True, "blocking": 0, "summary": "尝试翻盘"},
            ]
        ),
        workdir=b32["workdir"],
        expect_ok=False,
    )
    # Completion receipt with r1 pass + r2 fail -> rejected (R4-N5)
    h.submit_receipt(
        b32["fq_key"],
        _receipt_done_md(
            reviews=[
                {"round": 1, "pass": True, "blocking": 0, "summary": "通过"},
                {
                    "round": 2,
                    "pass": False,
                    "blocking": 1,
                    "blocking_items": [{"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_unfixed"}],
                    "summary": "新阻塞",
                },
            ]
        ),
        workdir=b32["workdir"],
        expect_ok=False,
    )
    # Valid stuck receipt with r1 pass + r2 fail -> locks attempt -> stop -> opens ruling
    h.submit_receipt(
        b32["fq_key"],
        _receipt_stuck_md(
            "卡住",
            reviews=[
                {"round": 1, "pass": True, "blocking": 0, "summary": "通过"},
                {
                    "round": 2,
                    "pass": False,
                    "blocking": 1,
                    "blocking_items": [{"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_unfixed"}],
                    "summary": "新阻塞",
                },
            ],
        ),
        workdir=b32["workdir"],
        auto_stop=False,
    )

    a_stop = h.next(iss)["actions"][0]
    assert a_stop["type"] == "结束会话" and a_stop["key"] == f"stop:{iss}:3.2#1", a_stop
    h.execute_action(a_stop)
    act_r = h.next(iss)["actions"][0]
    assert act_r["type"] == "开会话" and act_r["session"] == "裁决", act_r


def scenario_r3_a5_rejected_merge_blocking_review(h: Harness) -> None:
    """R3-A-5 (Astra rejected_merge / R5-S1): 随回执上报阻塞评审拒收完成回执；清零后可交回；交回后禁补记 review"""
    iss, b32 = _open_stage32(h, "R3-A5-阻塞评审拦截与合并前复查", stages=[("3.1", "交付1"), ("3.2", "交付2")], confirm={"合并进基线": "开"}, review_limit=4, retro=False)
    b1_item = [{"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial"}]
    # 1) Blocking review rejects status=完成 AND 待确认+after_confirm=完成 (zero writes!)
    h.submit_receipt(
        b32["fq_key"],
        _receipt_done_md(reviews=[{"round": 1, "pass": False, "blocking": 1, "blocking_items": b1_item, "summary": "阻塞1"}]),
        workdir=b32["workdir"],
        expect_ok=False,
    )
    h.submit_receipt(
        b32["fq_key"],
        '---\nstatus: 待确认\nchecks:\n  - {id: C1, ok: true, evidence: "ok"}\nreviews: [{"round": 1, "pass": false, "blocking": 1, "blocking_items": [{"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial"}], "summary": "阻塞1"}]\nquestion: "过？"\noptions: ["是"]\nafter_confirm: 完成\n---\n',
        workdir=b32["workdir"],
        expect_ok=False,
    )

    # 2) Round 2 clears blocking -> receipt accepted -> confirm 合并进基线
    h.ensure_pr(iss, "3.2#1", pr="PR #35", head="3535aaaa1111bbbb")
    h.submit_receipt(
        b32["fq_key"],
        _receipt_done_md(
            reviews=[
                {"round": 1, "pass": False, "blocking": 1, "blocking_items": b1_item, "summary": "阻塞1"},
                {"round": 2, "pass": True, "blocking": 0, "summary": "清零"},
            ]
        ),
        workdir=b32["workdir"],
    )
    ak = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak], cwd_role=ROLE_PARTNER)

    # 3) R5-S1/R5-H1: post-receipt record review is rejected (cannot sneak blocking review after freeze), merge succeeds!
    h.record("review", iss, "---\nround: 3\npass: false\nblocking: 1\n---\n合并前新发现阻塞", stage="3.2", attempt=1, cwd_role=b32["workdir"], expect_ok=False)
    m_act = h.next(iss)["actions"][0]
    assert m_act["type"] == "合进基线", m_act
    m_res = json.loads(h.cli("merge", "--action", m_act["key"], cwd_role=ROLE_SCHED).stdout)
    assert m_res["merged"] is True, m_res


def scenario_r3_a6_prefs_no_retroactive_confirm(h: Harness) -> None:
    """R3-A-6 (Astra prefs): 3.1 在 confirm.合并进基线=关 做完后，plan v2 改为开，3.1 不回头补确认，3.2 走人工确认"""
    iss = h.new_issue("R3-A6-改偏好不追溯已做完单元", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(1, [("3.1", "交付1"), ("3.2", "交付2")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关", "合并进基线": "关"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b31 = h.drain_auto_open(iss)
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"])
    h.drain_merge_auto_confirm(iss, "3.1", 1)

    # Now plan v2 flips 合并进基线 to 开!
    h.record(
        "plan",
        iss,
        _plan_md(2, [("3.1", "交付1"), ("3.2", "交付2")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关", "合并进基线": "开"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    # 3.1 stays done -> directly opens 3.2#1 (does NOT ask to re-confirm 3.1!)
    act32 = h.next(iss)["actions"][0]
    assert act32["type"] == "开会话" and act32["unit"] == "3.2" and act32["attempt"] == 1, act32
    b32 = h.execute_action(act32)
    h.ensure_pr(iss, "3.2#1", pr="PR #36", head="3636aaaa1111bbbb")
    h.submit_receipt(b32["fq_key"], _receipt_done_md(), workdir=b32["workdir"])

    # 3.2 DOES require user confirmation under plan v2
    ask32 = h.next(iss)["actions"][0]
    assert ask32["type"] == "记待您确认并敲搭档" and ask32["topic"] == "合并进基线", ask32


def scenario_r3_a7_cross_repo_workdir_isolation(h: Harness) -> None:
    """R3-A-7 (Astra cross): 新工作目录格式 work/<主仓>/<单元>#<att>/<参与仓>/ 使跨仓副仓与独立单彻底无路径碰撞"""
    cfg = json.loads(h.config.read_text(encoding="utf-8"))
    cfg["repos"] = ["org/backend", "org/frontend"]
    h.config.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    cross_design = FULL_DESIGN_MD.replace(
        "- 主仓：xiet0104/demo",
        "- 主仓：org/backend\n- 参与仓：org/frontend",
    ).replace("xiet0104/demo", "org/backend")
    f1 = h.write_md("req1", f'---\nrepos: ["org/backend", "org/frontend"]\n---\n{cross_design}')
    iss_cross = json.loads(h.cli("new", "--repo", "org/backend", "--title", "跨仓单", "--file", str(f1), cwd_role=ROLE_PARTNER).stdout)["issue"]
    h.record_design(iss_cross, cross_design)
    h.record("plan", iss_cross, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss_cross, _run_md("on"), cwd_role=ROLE_PARTNER)
    b_cross = h.drain_auto_open(iss_cross)

    front_design = FULL_DESIGN_MD.replace("xiet0104/demo", "org/frontend")
    f2 = h.write_md("req2", f'---\nrepos: ["org/frontend"]\n---\n{front_design}')
    iss_front = json.loads(h.cli("new", "--repo", "org/frontend", "--title", "前端独立单", "--file", str(f2), cwd_role=ROLE_PARTNER).stdout)["issue"]
    h.record_design(iss_front, front_design)
    h.record("plan", iss_front, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss_front, _run_md("on"), cwd_role=ROLE_PARTNER)
    b_front = h.drain_auto_open(iss_front)

    assert b_cross["repos"] == ["org/backend", "org/frontend"], b_cross
    assert b_front["repos"] == ["org/frontend"], b_front
    wd_cross_fe = b_cross["workdir"]["org/frontend"]
    wd_front_fe = b_front["workdir"]
    assert wd_cross_fe.endswith("/work/org+backend-1/3.1#1/org+frontend/"), wd_cross_fe
    assert wd_front_fe.endswith("/work/org+frontend-1/3.1#1/org+frontend/"), wd_front_fe
    assert wd_cross_fe != wd_front_fe

    # Submitting receipt for iss_front from iss_cross's frontend workdir MUST be rejected!
    h.submit_receipt(b_front["fq_key"], _receipt_done_md(), workdir=wd_cross_fe, expect_ok=False)
    # Submitting receipt for iss_cross from its own frontend workdir succeeds!
    h.submit_receipt(b_cross["fq_key"], _receipt_done_md(), workdir=wd_cross_fe)

    # Also verify rev 1121 GitLab subgroup (a/b/c -> a+b+c) & hyphenated repo name (o/c-1 #5 -> o+c-1-5)
    from xxn_lite_loop.paths import parse_loop_workdir
    cfg["repos"].extend(["a/b/c", "o/c-1"])
    h.config.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    gl_design = FULL_DESIGN_MD.replace("xiet0104/demo", "a/b/c")
    f_gl = h.write_md("req_gl", f'---\nrepos: ["a/b/c"]\n---\n{gl_design}')
    iss_gl = json.loads(h.cli("new", "--repo", "a/b/c", "--title", "GitLab子组", "--file", str(f_gl), cwd_role=ROLE_PARTNER).stdout)["issue"]
    h.record_design(iss_gl, gl_design)
    h.record("plan", iss_gl, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss_gl, _run_md("on"), cwd_role=ROLE_PARTNER)
    b_gl = h.drain_auto_open(iss_gl)
    assert b_gl["workdir"].endswith("/work/a+b+c-1/3.1#1/a+b+c/"), b_gl["workdir"]

    prev_home = os.environ.get("XXN_LOOP_HOME")
    os.environ["XXN_LOOP_HOME"] = str(h.loop_home)
    try:
        ctx_gl = parse_loop_workdir(b_gl["workdir"])
        assert ctx_gl and ctx_gl.issue_ref == "a/b/c#1" and ctx_gl.part_repo == "a/b/c", ctx_gl

        # Hyphenated repo name o/c-1 issue #5 -> o+c-1-5
        wd_hyph = h.loop_home / "work" / "o+c-1-5" / "3.1#1" / "o+c-1"
        wd_hyph.mkdir(parents=True, exist_ok=True)
        ctx_hyph = parse_loop_workdir(str(wd_hyph))
        assert ctx_hyph and ctx_hyph.issue_ref == "o/c-1#5" and ctx_hyph.part_repo == "o/c-1", ctx_hyph
        # Legacy dot format rejected
        wd_old = h.loop_home / "work" / "o.r-1" / "3.1#1" / "o.r"
        wd_old.mkdir(parents=True, exist_ok=True)
        assert parse_loop_workdir(str(wd_old)) is None
    finally:
        if prev_home is None:
            os.environ.pop("XXN_LOOP_HOME", None)
        else:
            os.environ["XXN_LOOP_HOME"] = prev_home


# ===========================================================================
# R3 Carbon Probes (R3-C-Probe1a..R3-C-Probe6)
# ===========================================================================

def scenario_r3_c_probe1a_no_cwd_author_env_spoof(h: Harness) -> None:
    """R3-C-Probe1a (R4-N9): 禁用 --cwd/--author 且忽略 LOOP_CWD 环境变量，阶段会话不能伪装搭档"""
    iss, b4 = _open_stage4(h, "R3-C-Probe1a-禁spoof", retro=False)
    Path(b4["workdir"]).mkdir(parents=True, exist_ok=True)
    f_run = h.write_md("run_off", _run_md("off"))

    # 1) --cwd flag rejected by CLI (routed through Harness.cli so checker inspects every call!)
    h.cli("--cwd", ROLE_PARTNER, "record", "run", "--issue", iss, "--file", str(f_run), real_cwd=Path(b4["workdir"]), expect_ok=False)

    # 2) --author flag rejected by CLI
    h.cli("record", "run", "--issue", iss, "--file", str(f_run), "--author", "other", cwd_role=ROLE_PARTNER, expect_ok=False)

    # 3) LOOP_CWD env var completely ignored when real os.getcwd() is stage 4#1 workdir!
    h.cli(
        "record",
        "run",
        "--issue",
        iss,
        "--file",
        str(f_run),
        real_cwd=Path(b4["workdir"]),
        env_extra={"LOOP_CWD": str(h.loop_home / "roles" / "搭档")},
        expect_ok=False,
    )


def _link_directory(link_path: Path, target_path: Path) -> None:
    try:
        link_path.symlink_to(target_path, target_is_directory=True)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path.resolve())],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if res.returncode != 0:
                raise AssertionError(
                    f"mklink /J failed (rc={res.returncode}): {res.stdout} {res.stderr}"
                ) from exc
        else:
            raise


def _unlink_directory_link(link_path: Path) -> None:
    if not os.path.lexists(link_path):
        return
    try:
        link_path.unlink()
    except OSError:
        if os.name == "nt":
            os.rmdir(link_path)
        else:
            raise


def scenario_r3_c_probe1c_realpath_symlink(h: Harness) -> None:
    """R3-C-Probe1c (R4-N11): 经软链指向 Loop 根目录时 realpath 校验通过；指向 Loop 外的逃逸软链被拒"""
    iss, b4 = _open_stage4(h, "R3-C-Probe1c-软链realpath校验", retro=False)
    Path(b4["workdir"]).mkdir(parents=True, exist_ok=True)
    # Symlink pointing to loop_home (like macOS /tmp -> /private/tmp; NTFS junction fallback on Windows)
    base_tmp = h.store.parent
    sym_home = base_tmp / "sym-home"
    outside_dir = base_tmp / "escape-target"
    outside_dir.mkdir(exist_ok=True)
    escape_link = h.loop_home / "work" / "xiet0104+demo-1" / "4#1" / "escape"

    _link_directory(sym_home, h.loop_home)
    _link_directory(escape_link, outside_dir)
    try:
        rel_b4 = Path(b4["workdir"]).resolve().relative_to(Path(h.real_home).resolve())
        sym_wd = sym_home / rel_b4

        # Escape symlink inside work/ pointing outside loop_home -> rejected (zero writes)!
        h.submit_receipt(
            b4["fq_key"],
            _receipt_done_md(result="有问题", problems=[{"pid": "P2", "triage": "修", "state": "待修", "baseline": "s1", "body": "p2"}]),
            real_cwd=escape_link,
            expect_ok=False,
        )

        # Real cwd via symlinked path succeeds!
        h.submit_receipt(
            b4["fq_key"],
            _receipt_done_md(result="有问题", problems=[{"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "p1"}]),
            real_cwd=sym_wd,
        )
    finally:
        _unlink_directory_link(escape_link)
        _unlink_directory_link(sym_home)


def scenario_r3_c_probe2a_ruling_record_ask_smuggle_merge(h: Harness) -> None:
    """R3-C-Probe2a (R4-N8): 合进基线 2 次失败裁决会话走 loop record ask 偷夹“放行”被拒"""
    iss, b32 = _open_stage32(h, "R3-C-Probe2a-record-ask禁偷放行", stages=[("3.1", "交付1"), ("3.2", "交付2")], retro=False)
    # 1st merge failure (conflict) -> 3.2#2
    h.ensure_pr(iss, "3.2#1", pr="PR #201", head="2010aaaa1111bbbb", conflict=True)
    h.submit_receipt(b32["fq_key"], _receipt_done_md(), workdir=b32["workdir"])
    h.execute_action(h.next(iss)["actions"][0])  # auto-confirm
    m1 = json.loads(h.cli("merge", "--action", h.next(iss)["actions"][0]["key"], cwd_role=ROLE_SCHED).stdout)
    assert m1["merged"] is False

    b32_2 = h.execute_action(h.next(iss)["actions"][0])
    # 2nd merge failure -> opens ruling 裁决:merge:3.2#2:失败
    h.ensure_pr(iss, "3.2#2", pr="PR #202", head="2020aaaa1111bbbb", conflict=True)
    h.submit_receipt(b32_2["fq_key"], _receipt_done_md(), workdir=b32_2["workdir"])
    h.execute_action(h.next(iss)["actions"][0])  # auto-confirm
    m2 = json.loads(h.cli("merge", "--action", h.next(iss)["actions"][0]["key"], cwd_role=ROLE_SCHED).stdout)
    assert m2["merged"] is False

    rb = h.execute_action(h.next(iss)["actions"][0])
    h.submit_ruling(rb["fq_key"], '---\noutcome: 超出授权\ninstructions: "连败两次"\nrecommendation: 返工\n---\n', workdir=rb["workdir"])

    # R5-S1: Ruling session calling `loop record ask` (whether smuggling 放行 or valid 4 options) is ALWAYS rejected!
    rb_unit = _unit_from_brief(rb)
    h.record(
        "ask",
        iss,
        '---\ntopic: 待您裁决\noptions: ["返工", "放行", "改计划", "收尾（暂停）", "收尾（放弃）"]\nrecommendation: 放行\n---\n偷放行',
        stage=rb_unit,
        attempt=1,
        refs=[rb["key"]],
        cwd_role=rb["workdir"],
        expect_ok=False,
    )
    h.record(
        "ask",
        iss,
        '---\ntopic: 待您裁决\noptions: ["返工", "改计划", "收尾（暂停）", "收尾（放弃）"]\nrecommendation: 返工\n---\n合法选项',
        stage=rb_unit,
        attempt=1,
        refs=[rb["key"]],
        cwd_role=rb["workdir"],
        expect_ok=False,
    )
    # Scheduler emits ask:待您裁决 with exact 4 options (NO 放行) and recommendation=返工
    out_ask = h.next(iss)
    assert out_ask["actions"][0]["options"] == ["返工", "改计划", "收尾（暂停）", "收尾（放弃）"], out_ask
    h.execute_action(out_ask["actions"][0])


def scenario_r3_c_probe2b_ruling_record_ask_tamper_problem(h: Harness) -> None:
    """R3-C-Probe2b (R4-N8/R5-S1): 问题分诊裁决走 loop record ask 篡改选项被拒"""
    iss, b4 = _open_stage4(h, "R3-C-Probe2b-问题裁决record-ask禁改选项", retro=False)
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(result="有问题", problems=[{"pid": "P1", "triage": "有争议", "state": "待修", "baseline": "s1", "body": "p1"}]),
        workdir=b4["workdir"],
    )
    rb = h.execute_action(h.next(iss)["actions"][0])
    h.submit_ruling(rb["fq_key"], '---\noutcome: 超出授权\ninstructions: "交用户"\n---\n', workdir=rb["workdir"])

    h.record(
        "ask",
        iss,
        '---\ntopic: 待您裁决\noptions: ["放行", "不修"]\nrecommendation: 放行\n---\n篡改选项',
        stage=_unit_from_brief(rb),
        attempt=1,
        refs=[rb["key"]],
        cwd_role=rb["workdir"],
        expect_ok=False,
    )


def scenario_r3_c_probe5b_follow_ruling_exits(h: Harness) -> None:
    """R3-C-Probe5b (rev 1146): 跟进 2 次连续失联(每次先由调度 loop stop 结束会话)开裁决→拒收放行、收重开跟进/超出授权(选项[重开跟进,停跟])；选停跟记 follow(停) 闭环"""
    # Part 1: ruling chooses 重开跟进 -> reopens 跟进#3
    iss1, _ = _open_stage4(h, "R3-C-Probe5b-跟进裁决重开", stages=[("4", "环境验证"), ("5", "上线准备")], gates={"进入上线准备": "停"}, retro=False)
    h.record("follow", iss1, '---\naction: 开始\ngroup: "G"\n---\n开始', cwd_role=ROLE_PARTNER)
    bf1 = h.execute_action(h.next(iss1)["actions"][0])
    h.record("patrol", iss1, f'---\nfinding: 失联\ntarget: {bf1["key"]}\nevidence: "1"\n---\n', stage="跟进", attempt=1, cwd_role=ROLE_PATROL)
    a_s1 = h.next(iss1)["actions"][0]
    assert a_s1["type"] == "结束会话" and a_s1["key"] == f"stop:{iss1}:跟进#1", a_s1
    h.execute_action(a_s1)
    bf2 = h.execute_action(h.next(iss1)["actions"][0])
    assert bf2["key"] == "brief:跟进#2", bf2
    h.record("patrol", iss1, f'---\nfinding: 失联\ntarget: {bf2["key"]}\nevidence: "2"\n---\n', stage="跟进", attempt=2, cwd_role=ROLE_PATROL)
    a_s2 = h.next(iss1)["actions"][0]
    assert a_s2["type"] == "结束会话" and a_s2["key"] == f"stop:{iss1}:跟进#2", a_s2
    h.execute_action(a_s2)
    # 4#1 is running mainline -> wait until 4#1 finishes before mainline ruling opens (I8!)
    b4_wd = h.legacy_workdir(iss1, "4", 1)
    h.submit_receipt(f"{iss1}:brief:4#1", _receipt_done_md(result="通过"), workdir=b4_wd)

    r_act1 = [a for a in h.next(iss1)["actions"] if a.get("session") == "裁决"][0]
    rb1 = h.execute_action(r_act1)
    assert _unit_from_brief(rb1).startswith("裁决:patrol:"), rb1
    # Rejects 放行 & 返工
    h.submit_ruling(rb1["fq_key"], '---\noutcome: 放行\ninstructions: "x"\n---\n', workdir=rb1["workdir"], expect_ok=False)
    h.submit_ruling(rb1["fq_key"], '---\noutcome: 返工\ninstructions: "x"\n---\n', workdir=rb1["workdir"], expect_ok=False)
    # Accepts 重开跟进 -> opens 跟进#3
    h.submit_ruling(rb1["fq_key"], '---\noutcome: 重开跟进\ninstructions: "继续盯群"\n---\n', workdir=rb1["workdir"])
    acts1 = h.next(iss1)["actions"]
    assert any(a["type"] == "开会话" and a["unit"] == "跟进" and a["attempt"] == 3 for a in acts1), acts1

    # Part 2: ruling chooses 超出授权 -> options ["重开跟进", "停跟"] -> user picks 停跟 -> follow(停) record!
    iss2, b4_2 = _open_stage4(h, "R3-C-Probe5b-跟进裁决停跟", stages=[("4", "环境验证"), ("5", "上线准备")], gates={"进入上线准备": "停"}, retro=False)
    h.record("follow", iss2, '---\naction: 开始\ngroup: "G"\n---\n开始', cwd_role=ROLE_PARTNER)
    f1 = h.execute_action(h.next(iss2)["actions"][0])
    h.record("patrol", iss2, f'---\nfinding: 失联\ntarget: {f1["key"]}\nevidence: "1"\n---\n', stage="跟进", attempt=1, cwd_role=ROLE_PATROL)
    a_f1 = h.next(iss2)["actions"][0]
    assert a_f1["type"] == "结束会话" and a_f1["key"] == f"stop:{iss2}:跟进#1", a_f1
    h.execute_action(a_f1)
    f2 = h.execute_action(h.next(iss2)["actions"][0])
    assert f2["key"] == "brief:跟进#2", f2
    h.record("patrol", iss2, f'---\nfinding: 失联\ntarget: {f2["key"]}\nevidence: "2"\n---\n', stage="跟进", attempt=2, cwd_role=ROLE_PATROL)
    a_f2 = h.next(iss2)["actions"][0]
    assert a_f2["type"] == "结束会话" and a_f2["key"] == f"stop:{iss2}:跟进#2", a_f2
    h.execute_action(a_f2)
    h.submit_receipt(b4_2["fq_key"], _receipt_done_md(result="通过"), workdir=b4_2["workdir"])

    r_act2 = [a for a in h.next(iss2)["actions"] if a.get("session") == "裁决"][0]
    rb2 = h.execute_action(r_act2)
    h.submit_ruling(rb2["fq_key"], '---\noutcome: 超出授权\ninstructions: "请决定是否停跟"\n---\n', workdir=rb2["workdir"])
    out_ask = h.next(iss2)
    ask_act = [a for a in out_ask["actions"] if a["topic"] == "待您裁决"][0]
    assert ask_act["options"] == ["重开跟进", "停跟"], ask_act
    ak = h.execute_action(ask_act)["ask_key"]
    h.record("confirm", iss2, _confirm_md(choice="停跟"), refs=[ak], cwd_role=ROLE_PARTNER)

    out_stop = h.next(iss2)
    stop_acts = [a for a in out_stop["actions"] if a.get("step") == "follow_stop_record"]
    assert len(stop_acts) == 1, out_stop
    h.execute_action(stop_acts[0])
    lf = fold_issue(h.issue_data(iss2), OWNER).latest_follow_toggle()
    assert lf is not None and lf.get("action") == "停", lf


def scenario_r3_c_probe5c_unrecognized_partner_wait(h: Harness) -> None:
    """R3-C-Probe5c (Carbon Note 2 记录): 认不出裁决选交搭档处理后进入等搭档（R4 已知不修项，已记入 DOC-GAPS.md）"""
    iss = h.new_issue("R3-C-Probe5c-认不出交搭档", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(
            1,
            [("3.1", "交付1"), ("4", "环境验证")],
            gates={"进入阶段交付": "自动", "进入环境验证": "自动"},
            confirm={"确认开工": "关", "合并进基线": "开"},
            review_limit=3,
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b31 = h.drain_auto_open(iss)
    raw_rev = {
        "v": 1, "kind": "review", "key": "review:3.1#1-r1", "by": "阶段",
        "stage": "3.1", "attempt": 1, "refs": [b31["key"]],
        "round": 1, "pass": False, "blocking": 1, "at": "2026-12-05T00:00:00+08:00",
    }
    raw_rec = {
        "v": 1, "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段",
        "stage": "3.1", "attempt": 1, "refs": [b31["key"]],
        "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
        "outputs": ["PR #10"], "at": "2026-12-05T00:00:01+08:00",
    }
    h.inject_external_comment(iss, OWNER, f"<!-- loop:v1\n{json.dumps(raw_rev, ensure_ascii=False)}\n-->")
    h.inject_external_comment(iss, OWNER, f"<!-- loop:v1\n{json.dumps(raw_rec, ensure_ascii=False)}\n-->")
    h.stop_delivered(b31["fq_key"])
    rb = h.execute_action(h.next(iss)["actions"][0])
    assert _unit_from_brief(rb).startswith("裁决:认不出:"), rb
    h.submit_ruling(rb["fq_key"], '---\noutcome: 超出授权\ninstructions: "交搭档"\n---\n', workdir=rb["workdir"])
    ask_u = h.next(iss)["actions"][0]
    assert ask_u["options"] == ["交搭档处理", "收尾（暂停）", "收尾（放弃）"], ask_u
    ak_u = h.execute_action(ask_u)["ask_key"]
    h.record("confirm", iss, _confirm_md(choice="交搭档处理"), refs=[ak_u], cwd_role=ROLE_PARTNER)
    out_w = h.next(iss)
    assert out_w["actions"] == [] and out_w["waiting"][0]["on"] == "搭档", out_w


def scenario_r3_c_probe6_redo_stops_fix_batch_before_stage2(h: Harness) -> None:
    """R3-C-Probe6 (rev 1146): 运行中修复批次 3.修-B1#1 遇 redo=['2','4']→A9 先发结束会话，I8 挡住 2#2 直到 loop stop 记 stopped"""
    iss = h.new_issue("R3-C-Probe6-redo先停修复再开2", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(1, [("2", "需求规划"), ("4", "环境验证")], gates={"进入需求规划": "自动", "进入环境验证": "自动"}, confirm={"需求设计": "关", "测试期望": "关"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b2 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"])
    h.drain_actions(iss)  # auto-confirms + opens 4#1
    b4_wd = h.legacy_workdir(iss, "4", 1)
    h.submit_receipt(
        f"{iss}:brief:4#1",
        _receipt_done_md(result="有问题", problems=[{"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "p1"}]),
        workdir=b4_wd,
    )

    fb1 = h.execute_action(h.next(iss)["actions"][0])
    assert fb1["key"] == "brief:3.修-B1#1", fb1

    # redo=['2','4'] arrives while 3.修-B1#1 is running!
    h.record(
        "plan",
        iss,
        _plan_md(2, [("2", "需求规划"), ("4", "环境验证")], gates={"进入需求规划": "自动", "进入环境验证": "自动"}, confirm={"需求设计": "关", "测试期望": "关"}, retro=False, redo=["2", "4"]),
        cwd_role=ROLE_PARTNER,
    )
    # A9 I4 结束会话 FIRST; I8 blocks opening 2#2 concurrently!
    out_stop = h.next(iss)
    assert len(out_stop["actions"]) == 1, out_stop
    a_stop = out_stop["actions"][0]
    assert a_stop["type"] == "结束会话" and a_stop["key"] == f"stop:{iss}:3.修-B1#1", a_stop
    h.execute_action(a_stop)

    act_22 = h.next(iss)["actions"][0]
    assert act_22["type"] == "开会话" and act_22["unit"] == "2" and act_22["attempt"] == 2, act_22


# ===========================================================================
# R4 Task 1 (rev 1146: H6/H9 Host State & Unified loop stop) New Scenarios
# ===========================================================================

def scenario_r4_task1_patrol_host_crash(h: Harness) -> None:
    """R4-Task1-patrol-host-crash: 宿主会话崩溃→loop patrol 按 H6 自动记失联(不算结束)→loop stop 确认已退出记 stopped→非失联打断连续失联计数→再连两失联转裁决"""
    iss = h.new_issue("R4-Task1-宿主崩溃与连续失联重置", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(1, [("3.1", "交付1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss)
    assert b1["key"] == "brief:3.1#1"
    h.forge.reload()
    assert h.forge.get_session(b1["fq_key"])["state"] == "running"

    # 1) 3.1#1 crashes on host -> loop patrol records 失联 (does NOT end session!)
    h.crash_host_session(b1["fq_key"], exit_reason="crashed")
    p1 = h.patrol(iss)
    assert any(r["finding"] == "失联" and r["target"] == "brief:3.1#1" for r in p1["findings"]), p1

    out1 = h.next(iss)
    assert len(out1["actions"]) == 1 and out1["actions"][0]["type"] == "结束会话" and out1["actions"][0]["key"] == f"stop:{iss}:3.1#1", out1
    s1 = h.execute_action(out1["actions"][0])
    assert s1["stopped"] is True and s1["status"] == "新记", s1

    # 2) Opens 3.1#2 -> context_pct=78 -> loop patrol records 上下文过长 -> loop stop -> opens 3.1#3 (resets consecutive lost streak!)
    b2 = h.execute_action(h.next(iss)["actions"][0])
    assert b2["key"] == "brief:3.1#2", b2
    h.set_preferences(patrol={"unit_context_pct": 70})
    h.set_host_session(b2["fq_key"], context_pct=78)
    p2 = h.patrol(iss)
    assert any(r["finding"] == "上下文过长" and r["target"] == "brief:3.1#2" for r in p2["findings"]), p2
    s2 = h.execute_action(h.next(iss)["actions"][0])
    assert s2["stopped"] is True, s2

    # 3) Opens 3.1#3 -> crashes -> 1st consecutive lost (streak was reset by non-lost 3.1#2) -> loop stop -> renews to 3.1#4 (NOT ruling!)
    b3 = h.execute_action(h.next(iss)["actions"][0])
    assert b3["key"] == "brief:3.1#3", b3
    h.crash_host_session(b3["fq_key"], exit_reason="crashed")
    p3 = h.patrol(iss)
    assert any(r["finding"] == "失联" and r["target"] == "brief:3.1#3" for r in p3["findings"]), p3
    h.execute_action(h.next(iss)["actions"][0])  # loop stop 3.1#3
    act4 = h.next(iss)["actions"][0]
    assert act4["type"] == "开会话" and act4["unit"] == "3.1" and act4["attempt"] == 4, act4
    b4 = h.execute_action(act4)

    # 4) 3.1#4 crashes -> 2nd consecutive lost -> loop stop -> opens ruling!
    h.crash_host_session(b4["fq_key"], exit_reason="crashed")
    p4 = h.patrol(iss)
    assert any(r["finding"] == "失联" and r["target"] == "brief:3.1#4" for r in p4["findings"]), p4
    h.execute_action(h.next(iss)["actions"][0])  # loop stop 3.1#4
    act_r = h.next(iss)["actions"][0]
    assert act_r["type"] == "开会话" and act_r["session"] == "裁决" and act_r["unit"].startswith("裁决:patrol:"), act_r


def scenario_r4_task1_stop_fail_escalation(h: Harness) -> None:
    """R4-Task1-stop-fail-escalation: H9 结束失败→不记 stopped、记 bell:stop-fail 敲搭档→I8/A4 拦住续跑与结单→搭档处理宿主并 void 后恢复"""
    # Part A: Handover + I8 blocking on stop_fail
    iss, b32 = _open_stage32(h, "R4-Task1-结束失败升级与恢复", retro=False)
    h.set_preferences(patrol={"unit_context_pct": 70})
    h.set_host_session(b32["fq_key"], stop_fail=True, context_pct=86)
    h.patrol(iss)

    a_stop = h.next(iss)["actions"][0]
    assert a_stop["type"] == "结束会话" and a_stop["key"] == f"stop:{iss}:3.2#1", a_stop
    res_fail = h.execute_action(a_stop)
    assert res_fail["stopped"] is False and res_fail["stop_fail"] is True and res_fail["bell_key"] == f"bell:stop-fail:{iss}:3.2#1", res_fail

    folded = fold_issue(h.issue_data(iss), OWNER)
    assert folded.unit_attempts["3.2"][1].stopped is None
    assert folded.unit_attempts["3.2"][1].stop_fail_bell is not None

    # Next MUST NOT repeat 结束会话 or open 3.2#2; waits on BOTH 搭档 and 会话, patrol_needed=True, idle=False!
    out_w = h.next(iss)
    assert out_w["actions"] == [] and out_w["idle"] is False and out_w["patrol_needed"] is True, out_w
    assert any(w["on"] == "搭档" for w in out_w["waiting"]), out_w
    assert any(w["on"] == "会话" and w.get("brief") == "brief:3.2#1" for w in out_w["waiting"]), out_w

    # Even if plan v2 drops 3.2, I8 MUST still block opening 4#1 while 3.2#1 is still running on host!
    h.record(
        "plan",
        iss,
        _plan_md(2, [("3.1", "阶段交付 1/1"), ("4", "环境验证")], gates={"进入阶段交付": "自动", "进入环境验证": "自动"}, confirm={"确认开工": "关"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    out_i8 = h.next(iss)
    assert out_i8["actions"] == [] and any(w["on"] == "搭档" for w in out_i8["waiting"]), out_i8

    # Partner fixes host and voids bell:stop-fail -> loop next re-emits 结束会话 -> succeeds -> opens 4#1!
    h.set_host_session(b32["fq_key"], stop_fail=False, state="exited", exit_reason="stopped")
    bell_cid = folded.comment_id_by_key[f"bell:stop-fail:{iss}:3.2#1"]
    h.cli("void", "--issue", iss, "--comment", str(bell_cid), "--reason", "已手动清理卡死宿主会话", cwd_role=ROLE_PARTNER)

    a_retry = h.next(iss)["actions"][0]
    assert a_retry["type"] == "结束会话" and a_retry["key"] == f"stop:{iss}:3.2#1", a_retry
    res_ok = h.execute_action(a_retry)
    assert res_ok["stopped"] is True, res_ok

    act_4 = h.next(iss)["actions"][0]
    assert act_4["type"] == "开会话" and act_4["unit"] == "4" and act_4["attempt"] == 1, act_4

    # Part B: A4 close stop_fail blocks loop:已结束 until recovered
    iss2, b4 = _open_stage4(h, "R4-Task1-A4收尾结束失败拦结单", retro=False)
    h.set_host_session(b4["fq_key"], stop_fail=True)
    h.record("close", iss2, '---\nresult: 放弃\nreason: "不做了"\nat_stage: "4"\n---\n放弃', cwd_role=ROLE_PARTNER)
    a_cl_stop = h.next(iss2)["actions"][0]
    assert a_cl_stop["type"] == "结束会话" and a_cl_stop["key"] == f"stop:{iss2}:4#1", a_cl_stop
    res_cl_fail = h.execute_action(a_cl_stop)
    assert res_cl_fail["stopped"] is False and res_cl_fail["stop_fail"] is True, res_cl_fail

    # Must NOT emit 打已结束标签 while 4#1 failed to stop!
    out_cl_w = h.next(iss2)
    assert out_cl_w["actions"] == [] and any(w["on"] == "搭档" for w in out_cl_w["waiting"]), out_cl_w

    h.set_host_session(b4["fq_key"], stop_fail=False)
    cl_bell_cid = fold_issue(h.issue_data(iss2), OWNER).comment_id_by_key[f"bell:stop-fail:{iss2}:4#1"]
    h.cli("void", "--issue", iss2, "--comment", str(cl_bell_cid), "--reason", "宿主已清理", cwd_role=ROLE_PARTNER)
    assert h.execute_action(h.next(iss2)["actions"][0])["stopped"] is True
    act_close = h.next(iss2)["actions"][0]
    assert act_close["type"] == "收尾步骤" and act_close["step"] == "close_issue", act_close
    h.execute_action(act_close)
    act_done = h.next(iss2)["actions"][0]
    assert act_done["type"] == "收尾步骤" and act_done["step"] == "label_done", act_done
    h.execute_action(act_done)
    assert "loop:已结束" in h.issue_data(iss2)["labels"]


def scenario_r4_task1_no_self_stop_or_late_write(h: Harness) -> None:
    """R4-Task1-no-self-stop-or-late-write: 无 loop stopped、禁非调度调 loop stop/record stopped、记 stopped 后该会话所有业务写入全拒"""
    iss = h.new_issue("R4-Task1-禁自停与停后全写入拒收", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(
            1,
            [("2", "需求规划"), ("3.1", "交付1"), ("4", "环境验证")],
            gates={"进入需求规划": "自动", "进入阶段交付": "自动", "进入环境验证": "自动"},
            confirm={"需求设计": "关", "测试期望": "关", "确认开工": "关"},
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b2 = h.execute_action(h.next(iss)["actions"][0])
    assert b2["key"] == "brief:2#1"

    # 1) No `loop stopped` command; no `loop record stopped`; non-scheduler cannot run `loop stop`
    f_st = h.write_md("stopped", '---\nbrief: brief:2#1\nreason: "自停"\n---\n')
    h.cli("stopped", "--brief", b2["fq_key"], "--file", str(f_st), cwd_role=b2["workdir"], expect_ok=False)
    h.record("stopped", iss, f'---\nbrief: {b2["key"]}\nreason: "自停"\n---\n', stage="2", attempt=1, refs=[b2["key"]], cwd_role=b2["workdir"], expect_ok=False)
    h.record("stopped", iss, f'---\nbrief: {b2["key"]}\nreason: "调度直写"\n---\n', stage="2", attempt=1, refs=[b2["key"]], cwd_role=ROLE_SCHED, expect_ok=False)
    h.cli("stop", "--action", f"stop:{iss}:2#1", cwd_role=b2["workdir"], expect_ok=False)
    h.cli("stop", "--action", f"stop:{iss}:2#1", cwd_role=ROLE_PARTNER, expect_ok=False)
    h.cli("stop", "--action", f"stop:{iss}:2#1", cwd_role=ROLE_PATROL, expect_ok=False)

    # 2) Stop 2#1 -> post-stopped `loop design` / `loop record design` / `loop receipt` all rejected!
    h.set_preferences(patrol={"unit_context_pct": 70})
    h.set_host_session(b2["fq_key"], context_pct=85)
    h.patrol(iss)
    assert h.execute_action(h.next(iss)["actions"][0])["stopped"] is True
    f_des = h.write_md("design", FULL_DESIGN_MD)
    h.cli("design", "--issue", iss, "--file", str(f_des), "--stage", "2", cwd_role=b2["workdir"], expect_ok=False)
    h.record("design", iss, FULL_DESIGN_MD, stage="2", attempt=1, cwd_role=b2["workdir"], expect_ok=False)
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"], expect_ok=False)

    # Advance 2#2 -> 3.1#1
    b2_2 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b2_2["fq_key"], _receipt_done_md(), workdir=b2_2["workdir"])
    h.drain_actions(iss)  # auto-confirms stage 2 + opens 3.1#1
    b31_wd = h.legacy_workdir(iss, "3.1", 1)
    b31_fq = f"{iss}:brief:3.1#1"

    # 3) Stop 3.1#1 -> post-stopped `loop record review` / `loop receipt` rejected!
    h.set_preferences(patrol={"unit_context_pct": 70})
    h.set_host_session(b31_fq, context_pct=85)
    h.patrol(iss)
    assert h.execute_action(h.next(iss)["actions"][0])["stopped"] is True
    h.record("review", iss, "---\nround: 1\npass: true\nblocking: 0\n---\n晚评审", stage="3.1", attempt=1, cwd_role=b31_wd, expect_ok=False)
    h.submit_receipt(b31_fq, _receipt_done_md(), workdir=b31_wd, expect_ok=False)

    # Advance 3.1#2 -> 4#1 + follow#1
    b31_2 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b31_2["fq_key"], _receipt_done_md(), workdir=b31_2["workdir"])
    h.drain_merge_auto_confirm(iss, "3.1", 2)
    b4 = h.execute_action(h.next(iss)["actions"][0])
    assert b4["key"] == "brief:4#1", b4
    h.record("follow", iss, '---\naction: 开始\ngroup: "G"\n---\n开始', cwd_role=ROLE_PARTNER)
    bf1 = h.execute_action(h.next(iss)["actions"][0])
    assert bf1["key"] == "brief:跟进#1", bf1

    # 4) Stop 4#1 -> post-stopped `loop problem` / `loop receipt` rejected!
    h.set_preferences(patrol={"unit_context_pct": 70})
    h.set_host_session(b4["fq_key"], context_pct=85)
    h.patrol(iss)
    assert h.execute_action(h.next(iss)["actions"][0])["stopped"] is True
    h.submit_problem(b4["fq_key"], "---\npid: P1\ntriage: 修\nstate: 待修\nbaseline: s1\n---\n晚问题", workdir=b4["workdir"], expect_ok=False)
    h.submit_receipt(b4["fq_key"], _receipt_done_md(result="通过"), workdir=b4["workdir"], expect_ok=False)

    # 5) Stop 跟进#1 -> post-stopped `loop record follow` rejected!
    h.record("follow", iss, '---\naction: 停\ngroup: "G"\n---\n停跟', cwd_role=ROLE_PARTNER)
    a_fstop = [a for a in h.next(iss)["actions"] if a["type"] == "结束会话"][0]
    assert h.execute_action(a_fstop)["stopped"] is True
    h.record("follow", iss, '---\naction: 开始\ngroup: "G"\n---\n停后偷写', stage="跟进", attempt=1, cwd_role=bf1["workdir"], expect_ok=False)

    # 6) Ruling session stopped -> post-stopped `loop ruling` / `loop ask` rejected!
    iss2, b4_s = _open_stage4(h, "R4-Task1-裁决停后拒写", retro=False)
    h.submit_receipt(b4_s["fq_key"], _receipt_stuck_md("卡住"), workdir=b4_s["workdir"])
    rb = h.execute_action(h.next(iss2)["actions"][0])
    h.set_preferences(patrol={"unit_context_pct": 70})
    h.set_host_session(rb["fq_key"], context_pct=85)
    h.patrol(iss2)
    assert h.execute_action(h.next(iss2)["actions"][0])["stopped"] is True
    h.submit_ruling(rb["fq_key"], '---\noutcome: 返工\ninstructions: "晚裁决"\n---\n', workdir=rb["workdir"], expect_ok=False)
    h.submit_ask(rb["fq_key"], '---\ntopic: 待您裁决\nrecommendation: 返工\n---\n晚提问', workdir=rb["workdir"], expect_ok=False)


def scenario_r4_task1_windows_paths_and_encoding(h: Harness) -> None:
    """R4-Task1-windows-paths-and-encoding (rev 1154): 单元目录名编码(:->+)、非交付单元无干活分支、pid 校验及纯字符串模拟 Windows 双平台路径"""
    from gate.checker.indep_checker import check_after_write
    from xxn_lite_loop.paths import (
        decode_unit_dir_segment,
        encode_unit_dir_segment,
        is_cwd_within_brief_workdir,
        parse_loop_workdir,
    )
    from xxn_lite_loop.schema import ValidationError
    from xxn_lite_loop.write_ops import load_config, record_entry

    # ------------------------------------------------------------------
    # Part 1: 端到端触发 裁决:receipt / 裁决:problem / 裁决:认不出
    # 验证 workdir 编码为 裁决+...、无非法 branch、全流程 ruling/ask 通过、非法 pid 被拒
    # ------------------------------------------------------------------
    iss1 = h.new_issue("R4-Task1-双平台目录编码与分支", with_design_record=True)
    h.record(
        "plan",
        iss1,
        _plan_md(
            1,
            [("3.1", "交付1"), ("4", "环境验证")],
            gates={"进入阶段交付": "自动", "进入环境验证": "自动"},
            confirm={"确认开工": "关", "合并进基线": "关"},
            review_limit=3,
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss1, _run_md("on"), cwd_role=ROLE_PARTNER)
    act_31 = h.next(iss1)["actions"][0]
    assert act_31["type"] == "记确认（自动通过）", act_31
    h.execute_action(act_31)
    act_open_31 = h.next(iss1)["actions"][0]
    assert act_open_31["type"] == "开会话" and act_open_31["unit"] == "3.1", act_open_31
    assert act_open_31.get("branch", "").startswith("loopwork/") and ":" not in act_open_31["branch"], act_open_31
    b31 = h.execute_action(act_open_31)

    # 1a) 触发 裁决:receipt:3.1#1 -> workdir 编码为 裁决+receipt+3.1#1#1，无 branch，正常执行 ruling + ask
    h.submit_receipt(b31["fq_key"], _receipt_stuck_md("卡住"), workdir=b31["workdir"])
    act_ru_rec = h.next(iss1)["actions"][0]
    assert act_ru_rec["type"] == "开会话" and act_ru_rec["unit"] == "裁决:receipt:3.1#1", act_ru_rec
    assert "branch" not in act_ru_rec, f"裁决单元不应带 branch: {act_ru_rec}"
    assert "workdir" not in act_ru_rec, f"开会话动作不应带 workdir: {act_ru_rec}"
    rb_rec = h.execute_action(act_ru_rec)
    assert "/裁决+receipt+3.1#1#1/" in rb_rec["workdir"], rb_rec
    wd_rec_body = re.sub(r"^[A-Za-z]:(?=[/\\])", "", rb_rec["workdir"])
    assert not any(ch in wd_rec_body for ch in ':*?"<>|'), rb_rec
    h.submit_ruling(rb_rec["fq_key"], '---\noutcome: 超出授权\ninstructions: "请拍板"\nrecommendation: 返工\n---\n', workdir=rb_rec["workdir"])
    ak_rec = h.execute_action(h.next(iss1)["actions"][0])["ask_key"]
    assert ak_rec == "ask:待您裁决:裁决:receipt:3.1#1#1", ak_rec
    h.record("confirm", iss1, _confirm_md(choice="返工"), refs=[ak_rec], cwd_role=ROLE_PARTNER)

    # 3.1#2 完成并合基线 -> 开阶段 4（非交付单元无 branch）
    b31_2 = h.execute_action(h.next(iss1)["actions"][0])
    h.submit_receipt(b31_2["fq_key"], _receipt_done_md(), workdir=b31_2["workdir"])
    h.drain_merge_auto_confirm(iss1, "3.1", 2)
    act_open_4 = h.next(iss1)["actions"][0]
    assert act_open_4["type"] == "开会话" and act_open_4["unit"] == "4", act_open_4
    assert "branch" not in act_open_4, f"阶段 4 不应带 branch: {act_open_4}"
    b4 = h.execute_action(act_open_4)

    # 1b) 非法 problem.pid 全部被拒（P:1, P+1, CON, nul, .P1, P1., P*1）
    for bad_pid in ("P:1", "P+1", "CON", "nul", "COM1", "lpt9", ".P1", "P1.", "P*1"):
        h.submit_receipt(
            b4["fq_key"],
            _receipt_done_md(
                result="有问题",
                problems=[{"pid": bad_pid, "triage": "修", "state": "待修", "baseline": "sha1", "body": "非法 pid"}],
            ),
            workdir=b4["workdir"],
            expect_ok=False,
        )

    # 1c) 合法 pid=P1（有争议）-> 触发 裁决:problem:P1:1，workdir 编码为 裁决+problem+P1+1#1，无 branch
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(
            result="有问题",
            problems=[{"pid": "P1", "triage": "有争议", "state": "待修", "baseline": "sha1", "body": "争议"}],
        ),
        workdir=b4["workdir"],
    )
    act_ru_prob = h.next(iss1)["actions"][0]
    assert act_ru_prob["unit"] == "裁决:problem:P1:1" and "branch" not in act_ru_prob, act_ru_prob
    assert "workdir" not in act_ru_prob, f"开会话动作不应带 workdir: {act_ru_prob}"
    rb_prob = h.execute_action(act_ru_prob)
    assert "/裁决+problem+P1+1#1/" in rb_prob["workdir"], rb_prob
    h.submit_ruling(
        rb_prob["fq_key"],
        '---\noutcome: 问题分诊\ninstructions: "归入修复批次"\ntriage: {P1: 修}\n---\n',
        workdir=rb_prob["workdir"],
    )
    act_fix = h.next(iss1)["actions"][0]
    assert act_fix["unit"] == "3.修-B1" and act_fix.get("branch", "").startswith("loopwork/"), act_fix
    assert "修B1-r1" in act_fix["branch"] and ":" not in act_fix["branch"], act_fix

    # 1d) 触发 裁决:认不出:<hash8> -> workdir 编码为 裁决+认不出+<hash8>#1，无 branch，执行 ruling + 调度 ask 通过
    iss2 = h.new_issue("R4-Task1-认不出编码", with_design_record=True)
    h.record(
        "plan",
        iss2,
        _plan_md(
            1,
            [("3.1", "交付1"), ("4", "环境验证")],
            gates={"进入阶段交付": "自动", "进入环境验证": "自动"},
            confirm={"确认开工": "关", "合并进基线": "开"},
            review_limit=3,
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss2, _run_md("on"), cwd_role=ROLE_PARTNER)
    b2_31 = h.drain_auto_open(iss2)
    raw_rev2 = {
        "v": 1, "kind": "review", "key": "review:3.1#1-r1", "by": "阶段",
        "stage": "3.1", "attempt": 1, "refs": [b2_31["key"]],
        "round": 1, "pass": False, "blocking": 1, "at": "2026-12-05T00:00:00+08:00",
    }
    raw_rec2 = {
        "v": 1, "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段",
        "stage": "3.1", "attempt": 1, "refs": [b2_31["key"]],
        "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
        "outputs": ["PR #10"], "at": "2026-12-05T00:00:01+08:00",
    }
    h.inject_external_comment(iss2, OWNER, f"<!-- loop:v1\n{json.dumps(raw_rev2, ensure_ascii=False)}\n-->")
    h.inject_external_comment(iss2, OWNER, f"<!-- loop:v1\n{json.dumps(raw_rec2, ensure_ascii=False)}\n-->")
    h.stop_delivered(b2_31["fq_key"])
    act_ru_unk = h.next(iss2)["actions"][0]
    assert act_ru_unk["unit"].startswith("裁决:认不出:") and "branch" not in act_ru_unk, act_ru_unk
    assert "workdir" not in act_ru_unk, f"开会话动作不应带 workdir: {act_ru_unk}"
    rb_unk = h.execute_action(act_ru_unk)
    wd_unk_body = re.sub(r"^[A-Za-z]:(?=[/\\])", "", rb_unk["workdir"])
    assert "/裁决+认不出+" in rb_unk["workdir"] and ":" not in wd_unk_body, rb_unk
    h.submit_ruling(rb_unk["fq_key"], '---\noutcome: 超出授权\ninstructions: "交搭档"\nrecommendation: 交搭档处理\n---\n', workdir=rb_unk["workdir"])
    h.execute_action(h.next(iss2)["actions"][0])

    # 1e) 编码/解码单元测试 + 手工构造含原始 ':' 或保留字符的目录被 parse_loop_workdir 拒绝
    assert encode_unit_dir_segment("裁决:receipt:3.2#1") == "裁决+receipt+3.2#1"
    assert decode_unit_dir_segment("裁决+receipt+3.2#1") == "裁决:receipt:3.2#1"
    assert decode_unit_dir_segment("裁决:receipt:3.2#1") is None
    assert decode_unit_dir_segment("bad*name") is None
    assert decode_unit_dir_segment("CON") is None

    prev_home = os.environ.get("XXN_LOOP_HOME")
    prev_userprofile = os.environ.get("USERPROFILE")
    try:
        os.environ["XXN_LOOP_HOME"] = str(h.loop_home)
        for bad_seg in (
            "裁决:receipt:3.1#1#1",
            "3.1*bad#1",
            "3.1?bad#1",
            '3.1"bad#1',
            "3.1<bad>#1",
            "3.1|bad#1",
            "CON#1",
        ):
            bad_wd = f"{h.loop_home}/work/xiet0104+demo-1/{bad_seg}/xiet0104+demo/"
            assert parse_loop_workdir(bad_wd) is None, f"非法目录段应被拒绝: {bad_wd}"
        assert parse_loop_workdir(f"{h.loop_home}/roles/搭档/CON") is None
        assert parse_loop_workdir(f"{h.loop_home}/roles/搭档/trailing.") is None
        assert parse_loop_workdir(f"{h.loop_home}/roles/搭档/trailing ") is None

        # ------------------------------------------------------------------
        # Part 2: Windows 路径解析与写入校验
        # 在非 Windows 平台使用纯字符串模拟 C:\Users\Alice\.xxn-loop；
        # 在真实 Windows 平台使用隔离临时目录，避免 write-log 污染宿主机盘符。
        # ------------------------------------------------------------------
        if os.name == "nt":
            win_profile_dir = h.dir.resolve() / "win-sim"
            win_home_dir = win_profile_dir / ".xxn-loop"
            win_home_dir.mkdir(parents=True, exist_ok=True)
            win_home = str(win_home_dir)
            os.environ["USERPROFILE"] = str(win_profile_dir)
        else:
            win_home = r"C:\Users\Alice\.xxn-loop"
            os.environ.pop("USERPROFILE", None)

        win_drive = win_home[0].upper()
        alt_drive = "D" if win_drive != "D" else "E"
        os.environ["XXN_LOOP_HOME"] = win_home

        ctx_p = parse_loop_workdir(win_home.lower() + r"\roles\搭档")
        assert ctx_p is not None and ctx_p.role == "搭档" and ctx_p.is_windows is True, ctx_p

        ctx_s = parse_loop_workdir("\\\\?\\" + win_home + r"\roles\调度")
        assert ctx_s is not None and ctx_s.role == "调度" and ctx_s.is_windows is True, ctx_s

        win_fix_brief_wd = win_home + r"\work\xiet0104+demo-1\3.修-B1#1\xiet0104+demo\\"
        win_fix_cwd_lower = win_home.lower() + r"\work\xiet0104+demo-1\3.修-b1#1\xiet0104+demo\sub"
        ctx_fix = parse_loop_workdir(win_fix_cwd_lower)
        assert ctx_fix is not None and ctx_fix.role == "修复" and ctx_fix.is_windows is True, ctx_fix
        assert ctx_fix.unit_id == "3.修-b1" and ctx_fix.attempt == 1, ctx_fix
        assert is_cwd_within_brief_workdir(win_fix_cwd_lower, win_fix_brief_wd) is True

        win_up_cwd = r"%USERPROFILE%\.xxn-loop\work\xiet0104+demo-1\3.修-b1#1\xiet0104+demo\sub"
        ctx_up = parse_loop_workdir(win_up_cwd)
        assert ctx_up is not None and ctx_up.role == "修复" and ctx_up.is_windows is True, ctx_up
        assert is_cwd_within_brief_workdir(win_up_cwd, r"%USERPROFILE%\.xxn-loop\work\xiet0104+demo-1\3.修-B1#1\xiet0104+demo") is True

        win_ru_cwd = r"%userprofile%\.xxn-loop\work\xiet0104+demo-1\裁决+problem+p1+1#1\xiet0104+demo"
        ctx_ru = parse_loop_workdir(win_ru_cwd)
        assert ctx_ru is not None and ctx_ru.role == "裁决" and ctx_ru.unit_id == "裁决:problem:p1:1" and ctx_ru.is_windows is True, ctx_ru

        # 拒绝：跨盘符、目录穿越、根目录外、相对路径、含原始 ':'
        for bad_win_cwd in (
            f"{alt_drive}:\\Users\\Alice\\.xxn-loop\\roles\\搭档",
            win_home + r"\roles\..\..\outside",
            f"{win_drive}:\\Projects\\demo",
            r"roles\搭档",
            f"{win_drive}:Users\\Alice\\.xxn-loop\\roles\\搭档",
            r"%USERPROFILE%\.xxn-loop\..\..\outside",
            win_home + r"\work\xiet0104+demo-1\裁决:problem:P1:1#1\xiet0104+demo",
        ):
            assert parse_loop_workdir(bad_win_cwd) is None, f"非法 Windows 路径应被拒绝: {bad_win_cwd}"
            assert is_cwd_within_brief_workdir(bad_win_cwd, win_fix_brief_wd) is False

        # UNC 路径识别 + 跨 UNC 拒绝
        os.environ["XXN_LOOP_HOME"] = r"\\filesrv\share\loop"
        unc_realpath_ctx = (
            mock.patch("xxn_lite_loop.paths.os.path.realpath", side_effect=lambda p: p)
            if os.name == "nt"
            else nullcontext()
        )
        with unc_realpath_ctx:
            ctx_unc = parse_loop_workdir(r"\\?\UNC\FILESRV\Share\loop\roles\巡检")
            assert ctx_unc is not None and ctx_unc.role == "巡检" and ctx_unc.is_windows is True, ctx_unc
            assert parse_loop_workdir(r"\\other\share\loop\roles\巡检") is None

        # 相对 XXN_LOOP_HOME 一律拒绝
        os.environ["XXN_LOOP_HOME"] = "relative/loop"
        assert parse_loop_workdir(win_home + r"\roles\搭档") is None

        # 结合 loop.record_entry + check_after_write 实跑 Windows 路径写入与大小写规范化
        os.environ["XXN_LOOP_HOME"] = win_home
        cfg = load_config(h.config)
        h.forge.reload()
        iss_win = h.forge.create_issue(
            repo="xiet0104/demo",
            title="Win-Sim-Test",
            body=FULL_DESIGN_MD,
            assignee=OWNER,
            labels=["loop"],
        )["ref"]
        assert iss_win == "xiet0104/demo#3", iss_win

        # 搭档在小写盘符路径写 intake + 调度在 \\?\ 路径写 3.修-B1#1 简报 + 修复会话在小写 3.修-b1#1 子目录写 receipt（自动归一为 3.修-B1）
        cwd_partner_win = win_home.lower() + r"\roles\搭档"
        r_in = record_entry(
            h.forge,
            cfg,
            iss_win,
            "intake",
            {"owner": OWNER, "source": "用户", "repos": ["xiet0104/demo"], "brought": {"需求说明": "无"}},
            "Windows 模拟登记",
            cwd=cwd_partner_win,
        )
        if not _skip_indep_checker():
            cid_in = int(r_in["url"].split("#issuecomment-")[1])
            check_after_write(
                h.forge,
                win_home,
                OWNER,
                ["loop", "record", "intake", "--issue", iss_win],
                cwd_partner_win,
                {"rc": 0, "stdout": "", "stderr": "", "written_records": [{"issue": iss_win, "comment_id": cid_in, "author": OWNER, "record": r_in["record"]}], "body_changed": False},
                "win-sim:intake",
                config=cfg,
            )

        win_fix_brief_wd3 = win_home + r"\work\xiet0104+demo-3\3.修-B1#1\xiet0104+demo\\"
        cwd_sched_win = "\\\\?\\" + win_home + r"\roles\调度"
        r_br = record_entry(
            h.forge,
            cfg,
            iss_win,
            "brief",
            {
                "stage": "3.修-B1",
                "attempt": 1,
                "title": "Win-Sim-Test·修复 B1",
                "session": "修复",
                "workdir": win_fix_brief_wd3,
                "done_when": ["PR 可合"],
                "problems": ["P1"],
            },
            "修复简报",
            cwd=cwd_sched_win,
        )
        if not _skip_indep_checker():
            cid_br = int(r_br["url"].split("#issuecomment-")[1])
            check_after_write(
                h.forge,
                win_home,
                OWNER,
                ["loop", "brief", "--issue", iss_win],
                cwd_sched_win,
                {"rc": 0, "stdout": "", "stderr": "", "written_records": [{"issue": iss_win, "comment_id": cid_br, "author": OWNER, "record": r_br["record"]}], "body_changed": False},
                "win-sim:brief",
                config=cfg,
            )

        cwd_fix_lower3 = win_home.lower() + r"\work\xiet0104+demo-3\3.修-b1#1\xiet0104+demo\sub"
        r_rec = record_entry(
            h.forge,
            cfg,
            iss_win,
            "receipt",
            {"status": "卡住", "reason": "争议", "checks": [{"id": "C1", "ok": False, "evidence": "ok"}], "fixes": {"P1": "没修好"}, "refs": ["brief:3.修-B1#1"]},
            "修复受阻",
            cwd=cwd_fix_lower3,
        )
        assert r_rec["record"]["stage"] == "3.修-B1", f"应归一为简报规范大小写 3.修-B1: {r_rec['record']}"
        assert r_rec["record"]["key"] == "receipt:3.修-B1#1", r_rec["record"]
        if not _skip_indep_checker():
            cid_rec = int(r_rec["url"].split("#issuecomment-")[1])
            check_after_write(
                h.forge,
                win_home,
                OWNER,
                ["loop", "receipt", "--brief", f"{iss_win}:brief:3.修-B1#1"],
                cwd_fix_lower3,
                {"rc": 0, "stdout": "", "stderr": "", "written_records": [{"issue": iss_win, "comment_id": cid_rec, "author": OWNER, "record": r_rec["record"]}], "body_changed": False},
                "win-sim:receipt-case-norm",
                config=cfg,
            )

        # 跨盘符 / 目录穿越 / 根目录外写操作一律抛出 ValidationError
        for bad_cwd in (
            f"{alt_drive}:\\Users\\Alice\\.xxn-loop\\roles\\搭档",
            win_home + r"\roles\..\..\outside",
            f"{win_drive}:\\Projects\\demo",
        ):
            failed = False
            try:
                record_entry(h.forge, cfg, iss_win, "run", {"state": "on"}, "应被拒", cwd=bad_cwd)
            except ValidationError:
                failed = True
            assert failed, f"非法 Windows cwd 未被 record_entry 拒绝: {bad_cwd}"
            if not _skip_indep_checker():
                check_after_write(
                    h.forge,
                    win_home,
                    OWNER,
                    ["loop", "record", "run", "--issue", iss_win],
                    bad_cwd,
                    {"rc": 1, "stdout": "", "stderr": "rejected", "written_records": [], "body_changed": False},
                    f"win-sim:reject:{bad_cwd}",
                    config=cfg,
                )
    finally:
        if prev_home is None:
            os.environ.pop("XXN_LOOP_HOME", None)
        else:
            os.environ["XXN_LOOP_HOME"] = prev_home
        if prev_userprofile is None:
            os.environ.pop("USERPROFILE", None)
        else:
            os.environ["USERPROFILE"] = prev_userprofile


R4_SCENARIOS = [
    # Single-session / I8 / I4 / B1 / B4 / B5 (rev 1146)
    ("R4-Single-1", "换新 B1→loop stop 记 stopped→B2 开 attempt+1，不并发开", scenario_r4_single_1_handover_wait),
    ("R4-Single-2", "运行中第 2 次偏离/轮数过多(B4)：先 loop stop 结束会话→再开裁决", scenario_r4_single_2_b6_stop_before_ruling),
    ("R4-Single-3", "运行中达 review_limit 失败(B5)：先 loop stop 结束会话→再开裁决", scenario_r4_single_3_b7_stop_before_ruling),
    ("R4-Single-4", "通用 I4：plan v2 删掉运行中 3.2 → 先结束会话，I8 挡住 4#1 直至 stopped", scenario_r4_single_4_general_i4_deleted_stage),
    ("R4-Single-5", "记 stopped 后晚到的回执被 CLI 拒收，绕过 CLI 的按坏记录(A1)处理不推进单元", scenario_r4_single_5_late_receipt),
    ("R4-Single-6", "跟进会话不算主线，可与主线阶段会话并行开跑(I8)", scenario_r4_single_6_follow_parallel_with_mainline),
    ("R4-Single-7", "rev 1118: 裁决记下超出授权即算交差不算在跑，B8 补记与会话自记同 key 幂等", scenario_r4_single_7_ruling_done_on_record_not_blocking_i8),
    # Batch fix (3.修-B<k>, D6, D7)
    ("R4-Batch-1", "多问题合成一批 3.修-B1，全修好合基线后双折叠已修并开 4#2", scenario_r4_batch_1_all_fixed),
    ("R4-Batch-2", "rev 1134: 部分修好({P1:修好,P2:没修好})先开 4#2 复测，复测后 P2 与新发现 P3 同进 3.修-B2", scenario_r4_batch_2_partial_fix_and_validation),
    ("R4-Batch-3", "rev 1134: 同问题连两批没修好(每批先复测)转裁决 裁决:receipt:3.修-B2#1:P2；redo 后递增至 B3", scenario_r4_batch_3_two_unfixed_ruling_and_monotonic_k),
    ("R4-Batch-4", "D6 ①按 pid 顺序串行裁决争议问题(P1→P2)，裁完再开 3.修-B1", scenario_r4_batch_4_serial_disputed_rulings),
    ("R4-Batch-5", "D6 ②多个改设计同时问出，全部答完后才开 3.修-B1", scenario_r4_batch_5_redesign_all_answered_before_batch),
    # I5 minimal fix (R4-I2 & R4-I3)
    ("R4-I2-SHA-Change", "合并确认绑定 pr/head SHA，PR 换提交后必须重新交回再确认新 SHA", scenario_r4_i2_sha_change_reconfirm),
    ("R4-I3-WriteLog-Merge", "合并前写入日志对账不符→拒合并记对账不符门铃敲搭档→void 后恢复", scenario_r4_i3_writelog_merge),
    ("R4-I3-WriteLog-Close", "收尾前写入日志对账不符→拒记收尾并记对账不符门铃敲搭档", scenario_r4_i3_writelog_close),
    # R3 Astra Probes
    ("R3-A-1a", "Astra fix: PR 在 B9 后消失→B10 记 merge(找不到 PR) 换新，问题保持待修", scenario_r3_a1a_pr_vanished_at_merge),
    ("R3-A-1b", "Astra fix: PR 缺必需 CI 结果→B10 记 merge(缺必需的 CI 结果) 换新", scenario_r3_a1b_missing_required_ci),
    ("R3-A-1c", "Astra fix(has=False, rev 1134): B9 时尚无 PR 时跳过确认直走 B10 记 merge(找不到 PR) 并换新", scenario_r3_a1c_no_pr_at_b9),
    ("R3-A-2", "Astra planexit: 提前写缺 redo 4 路线在选回需求规划后生效复查不合格，等搭档补合格路线", scenario_r3_a2_plan_late_redo_validation),
    ("R3-A-3", "Astra reviewpass: review_limit=2 早轮通过不抵消上限轮失败，锁死 attempt 并转裁决", scenario_r3_a3_review_limit_early_pass_no_cancel),
    ("R3-A-5", "Astra rejected_merge: 阻塞评审拒收完成回执；确认后新阻塞评审 B10 记 merge(评审仍有阻塞)", scenario_r3_a5_rejected_merge_blocking_review),
    ("R3-A-6", "Astra prefs: 改 confirm.合并进基线=开 不追溯已做完的 3.1，仅作用于后续 3.2", scenario_r3_a6_prefs_no_retroactive_confirm),
    ("R3-A-7", "Astra cross: 新 workdir 格式 work/<主仓>/<单元>#<att>/<参与仓>/ 彻底隔离跨仓与独立单", scenario_r3_a7_cross_repo_workdir_isolation),
    # R3 Carbon Probes
    ("R3-C-Probe1a", "Carbon Probe 1a: 禁用 --cwd/--author 且忽略 LOOP_CWD 环境变量", scenario_r3_c_probe1a_no_cwd_author_env_spoof),
    ("R3-C-Probe1c", "Carbon Probe 1c: 软链根目录 realpath 校验通过，逃逸软链被拒", scenario_r3_c_probe1c_realpath_symlink),
    ("R3-C-Probe2a", "Carbon Probe 2a: 合并 2 次失败裁决经 loop record ask 偷夹放行被拒", scenario_r3_c_probe2a_ruling_record_ask_smuggle_merge),
    ("R3-C-Probe2b", "Carbon Probe 2b: 问题分诊裁决经 loop record ask 篡改选项被拒", scenario_r3_c_probe2b_ruling_record_ask_tamper_problem),
    ("R3-C-Probe5b", "Carbon Probe 5b: 跟进 2 次连续失联裁决重开跟进/超出授权([重开跟进,停跟])及停跟闭环", scenario_r3_c_probe5b_follow_ruling_exits),
    ("R3-C-Probe5c", "Carbon Probe 5c: 认不出裁决选交搭档处理后等搭档（Note 2 已知不修项）", scenario_r3_c_probe5c_unrecognized_partner_wait),
    ("R3-C-Probe6", "Carbon Probe 6: 运行中修复批次 3.修-B1#1 遇 redo=['2','4'] 先结束会话再开 2#2", scenario_r3_c_probe6_redo_stops_fix_batch_before_stage2),
    # R4 Task 1 (rev 1146: H6/H9 Host State & Unified loop stop)
    ("R4-Task1-patrol-host-crash", "rev 1146: 宿主崩溃→loop patrol 记失联(不算结束)→loop stop 记 stopped→非失联重置连续失联计数→再连两失联转裁决", scenario_r4_task1_patrol_host_crash),
    ("R4-Task1-stop-fail-escalation", "rev 1146: H9 结束失败不记 stopped 记 bell:stop-fail 敲搭档，I8/A4 挡续跑与结单，搭档修宿主并 void 后恢复", scenario_r4_task1_stop_fail_escalation),
    ("R4-Task1-no-self-stop-or-late-write", "rev 1146: 无 loop stopped、禁非调度调 loop stop/record stopped、记 stopped 后该会话所有业务写入均被拒", scenario_r4_task1_no_self_stop_or_late_write),
    ("R4-Task1-windows-paths-and-encoding", "rev 1154: 单元目录名编码(:->+)、非交付单元无干活分支、pid 校验与纯字符串模拟 Windows 双平台路径", scenario_r4_task1_windows_paths_and_encoding),
]
