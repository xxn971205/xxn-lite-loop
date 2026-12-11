"""Black-box scenarios for `loop status --json` (V3-STATUS-1, V3-STATUS-2).

Imported and executed by run_scenarios.py under the unconditional independent checker hook.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from gate.scenarios.run_scenarios import (
    FULL_DESIGN_MD,
    OWNER,
    REPO,
    ROLE_PARTNER,
    ROLE_SCHED,
    Harness,
    _confirm_md,
    _plan_md,
    _receipt_done_md,
    _receipt_stuck_md,
    _run_md,
)
from gate.tests.test_status_json import assert_status_matches_next, assert_valid_status_v1


def _read_bytes_or_none(path: Path) -> bytes | None:
    return path.read_bytes() if path.is_file() else None


def _status_json_verified(
    h: Harness,
    *,
    issue: str | None = None,
    include_ended: bool = False,
    cross_check_next: bool = True,
    env_extra: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run real CLI `loop status --json`, verify Schema v1, zero disk writes, and exact `loop next` equivalence."""
    wl_path = h.loop_home / "write-log.jsonl"
    pre_store = _read_bytes_or_none(h.store)
    pre_wl = _read_bytes_or_none(wl_path)

    args = ["status", "--json"]
    if issue is not None:
        args += ["--issue", issue]
    if include_ended:
        args.append("--include-ended")

    proc = h.cli(*args, env_extra=env_extra)
    assert _read_bytes_or_none(h.store) == pre_store, "loop status --json mutated store file!"
    assert _read_bytes_or_none(wl_path) == pre_wl, "loop status --json mutated write-log.jsonl!"

    payload = json.loads(proc.stdout)
    assert_valid_status_v1(payload)
    if cross_check_next:
        nx = h.next(issue)
        assert_status_matches_next(payload, nx)
    return payload


def _drain_single(h: Harness, issue: str, expected_type: str) -> dict[str, Any]:
    out = h.next(issue)
    matches = [a for a in out["actions"] if a["type"] == expected_type]
    assert len(matches) == 1, f"Expected 1 {expected_type}, got: {out}"
    return h.execute_action(matches[0])


# ===========================================================================
# V3-STATUS-1: End-to-end full-lifecycle black-box status tracking
# ===========================================================================


def scenario_v3_status_1_full_lifecycle(h: Harness) -> None:
    """V3-STATUS-1: 空需求→未开工→在跑→等确认→改设计重审与redo→问题与修复→卡住裁决→收尾→复盘→已结束，全程与 next 等价且零写入"""
    # 1. Empty repo
    st0 = _status_json_verified(h)
    assert st0["summary"]["total_issues"] == 0, st0
    assert st0["summary"]["idle"] is True and st0["summary"]["patrol_needed"] is False

    # 2. New issue -> 未开工/已停
    iss = h.new_issue("V3-STATUS-1-全生命周期追踪", with_design_record=True)
    st_new = _status_json_verified(h, issue=iss)
    it_new = st_new["issues"][0]
    assert it_new["lifecycle"] == "未开工/已停", it_new
    assert it_new["plan"] is None and it_new["current_unit"] is None and it_new["blocked"] is False

    # 3. Record plan v1 & run=on
    h.record(
        "plan",
        iss,
        _plan_md(
            1,
            [("2", "需求规划"), ("3.1", "阶段交付 1/1"), ("4", "环境验证")],
            gates={"进入需求规划": "自动", "进入阶段交付": "停", "进入环境验证": "自动"},
            confirm={"需求设计": "开", "测试期望": "开", "确认开工": "开", "合并进基线": "关"},
            retro=True,
            follow_group="grp-st1",
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    _status_json_verified(h, issue=iss)

    # 4. Open stage 2#1 -> running
    b2 = _drain_single(h, iss, "开会话")
    st_s2 = _status_json_verified(h, issue=iss)
    it_s2 = st_s2["issues"][0]
    assert it_s2["lifecycle"] == "在跑"
    assert it_s2["current_unit"]["id"] == "2" and it_s2["current_unit"]["status"] == "running"
    assert len(it_s2["active_sessions"]) == 1
    assert it_s2["active_sessions"][0]["git_state"] == "running"
    assert it_s2["active_sessions"][0]["host_state"] == "running"

    # 5. Submit 2#1 receipt without stopping -> delivered_unstopped, then stop
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"], auto_stop=False)
    st_du = _status_json_verified(h, issue=iss)
    assert st_du["issues"][0]["current_unit"]["status"] == "delivered_unstopped"
    assert st_du["issues"][0]["active_sessions"][0]["git_state"] == "delivered_unstopped"
    h.stop_delivered(b2["fq_key"])

    # 6. Drain asks (需求设计 & 测试期望) -> waiting_confirm
    h.drain_actions(iss)
    st_wait2 = _status_json_verified(h, issue=iss)
    assert st_wait2["summary"]["waiting_user_issues"] == 1
    assert st_wait2["issues"][0]["current_unit"]["status"] == "waiting_confirm"
    ask_keys = [a["key"] for a in st_wait2["issues"][0]["unanswered_asks"]]
    assert "ask:需求设计:2#1" in ask_keys and "ask:测试期望:2#1" in ask_keys, ask_keys

    # Confirm 需求设计 & 测试期望 -> baseline established, entry gate asks 确认开工
    for ak in ("ask:需求设计:2#1", "ask:测试期望:2#1"):
        h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak], cwd_role=ROLE_PARTNER)
    h.drain_actions(iss)
    st_entry = _status_json_verified(h, issue=iss)
    assert st_entry["issues"][0]["design"]["baseline_established"] is True
    assert st_entry["issues"][0]["current_unit"]["id"] == "3.1"
    assert st_entry["issues"][0]["current_unit"]["status"] == "waiting_confirm"
    entry_ask = st_entry["issues"][0]["unanswered_asks"][0]["key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[entry_ask], cwd_role=ROLE_PARTNER)

    # 7. Open 3.1#1 -> update design v2 -> design_reconfirm blocker!
    b31_1 = _drain_single(h, iss, "开会话")
    _status_json_verified(h, issue=iss)
    design_v2_md = FULL_DESIGN_MD.replace("供店长核对库存。", "供店长与财务共同核对库存。")
    h.record_design(iss, design_v2_md)
    st_reconf = _status_json_verified(h, issue=iss)
    assert st_reconf["issues"][0]["blocked"] is True
    assert "design_reconfirm" in [b["kind"] for b in st_reconf["issues"][0]["blockers"]]
    assert st_reconf["issues"][0]["design"]["reconfirm_needed"] == ["需求设计"]

    # Stop old 3.1#1 & confirm new design v2
    h.drain_actions(iss)
    st_reconf_ask = _status_json_verified(h, issue=iss)
    reconf_ask_key = st_reconf_ask["issues"][0]["unanswered_asks"][0]["key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[reconf_ask_key], cwd_role=ROLE_PARTNER)

    # Record plan v2 with redo=["3.1"]
    h.record(
        "plan",
        iss,
        _plan_md(
            2,
            [("2", "需求规划"), ("3.1", "阶段交付 1/1"), ("4", "环境验证")],
            gates={"进入需求规划": "自动", "进入阶段交付": "自动", "进入环境验证": "自动"},
            confirm={"需求设计": "开", "测试期望": "开", "确认开工": "关", "合并进基线": "关"},
            retro=True,
            follow_group="grp-st1",
            redo=["3.1"],
        ),
        cwd_role=ROLE_PARTNER,
    )
    st_redo = _status_json_verified(h, issue=iss)
    assert st_redo["issues"][0]["plan"]["version"] == 2
    assert st_redo["issues"][0]["history"]["redo_units"] == ["3.1"]
    assert st_redo["issues"][0]["history"]["design_versions"] == 2
    assert st_redo["issues"][0]["history"]["plan_versions"] == 2
    s31_stage = [s for s in st_redo["issues"][0]["stages"] if s["id"] == "3.1"][0]
    assert s31_stage["redo_cutoff"] is True

    # 8. Open 3.1#2 -> stuck -> ruling -> rework -> 3.1#3 done & merged
    b31_2 = h.drain_auto_open(iss)
    h.submit_receipt(b31_2["fq_key"], _receipt_stuck_md(), workdir=b31_2["workdir"])
    st_stuck = _status_json_verified(h, issue=iss)
    assert "unit_stuck" in [b["kind"] for b in st_stuck["issues"][0]["blockers"]]
    assert st_stuck["issues"][0]["current_unit"]["kind"] == "ruling"

    b_rul = _drain_single(h, iss, "开会话")
    st_rul_run = _status_json_verified(h, issue=iss)
    assert st_rul_run["issues"][0]["current_unit"]["kind"] == "ruling"
    assert st_rul_run["issues"][0]["current_unit"]["status"] == "running"

    h.submit_ruling(
        b_rul["fq_key"],
        "---\noutcome: 返工\ninstructions: 补齐默认参数后重新交付\n---\n返工一次",
        workdir=b_rul["workdir"],
    )
    b31_3 = _drain_single(h, iss, "开会话")
    h.submit_receipt(b31_3["fq_key"], _receipt_done_md(), workdir=b31_3["workdir"])
    h.drain_merge_auto_confirm(iss, "3.1", 3)

    st_after_31 = _status_json_verified(h, issue=iss)
    assert st_after_31["issues"][0]["history"]["rulings_count"] == 1
    assert st_after_31["issues"][0]["history"]["reopen_count"] >= 2
    assert any(m["unit_attempt"] == "3.1#3" for m in st_after_31["issues"][0]["history"]["merged_prs"])

    # 9. Stage 4 reports problem P1 -> fix batch 3.修-B1 -> retest 4#2 pass
    b4_1 = h.drain_auto_open(iss)
    stage4_prob_md = """---
status: 完成
result: 有问题
checks:
  - id: C1
    ok: true
    evidence: 环境验证发现 P1
problems:
  - pid: P1
    triage: 修
    state: 待修
    baseline: b1
    repro: 导出表头缺列
---
发现 P1 需修复。
"""
    h.submit_receipt(b4_1["fq_key"], stage4_prob_md, workdir=b4_1["workdir"])
    st_p1 = _status_json_verified(h, issue=iss)
    assert [p["pid"] for p in st_p1["issues"][0]["open_problems"]] == ["P1"]
    assert st_p1["issues"][0]["problems_summary"]["open"] == 1
    assert st_p1["issues"][0]["current_unit"]["kind"] == "fix_batch"

    bfix = _drain_single(h, iss, "开会话")
    st_fix_run = _status_json_verified(h, issue=iss)
    assert st_fix_run["issues"][0]["current_unit"]["id"] == "3.修-B1"
    assert st_fix_run["issues"][0]["current_unit"]["status"] == "running"

    fix_done_md = """---
status: 完成
checks:
  - id: C1
    ok: true
    evidence: PR 可合
  - id: C2
    ok: true
    evidence: 相关测试期望通过
fixes:
  P1: 修好
---
P1 已修好。
"""
    h.submit_receipt(bfix["fq_key"], fix_done_md, workdir=bfix["workdir"])
    h.drain_merge_auto_confirm(iss, "3.修-B1", 1)

    b4_2 = _drain_single(h, iss, "开会话")
    stage4_pass_md = """---
status: 完成
result: 通过
checks:
  - id: C1
    ok: true
    evidence: P1 复测通过
problems:
  - pid: P1
    triage: 修
    state: 关闭
    baseline: b2
    repro: 导出表头已恢复
---
阶段 4 复测通过。
"""
    h.submit_receipt(b4_2["fq_key"], stage4_pass_md, workdir=b4_2["workdir"])

    # 10. Close (完成) -> 收尾中 -> 复盘中 -> 已结束
    _drain_single(h, iss, "记收尾")
    st_closing = _status_json_verified(h, issue=iss)
    assert st_closing["issues"][0]["lifecycle"] == "收尾中"
    assert st_closing["issues"][0]["current_unit"] is None
    assert st_closing["issues"][0]["closed"]["result"] == "完成"

    # Execute A4 close_issue & label_retro -> 复盘中
    for _ in range(5):
        out_a4 = h.next(iss)
        if any(a.get("type") == "开会话" and a.get("unit") == "6" for a in out_a4["actions"]):
            break
        for a in out_a4["actions"]:
            h.execute_action(a)

    st_retro = _status_json_verified(h, issue=iss)
    assert st_retro["issues"][0]["lifecycle"] == "复盘中"
    assert st_retro["issues"][0]["current_unit"]["id"] == "6"
    assert st_retro["issues"][0]["current_unit"]["kind"] == "retro"

    b6 = _drain_single(h, iss, "开会话")
    h.submit_receipt(b6["fq_key"], _receipt_done_md(), workdir=b6["workdir"])
    h.drain_actions(iss)

    # 11. Ended -> excluded from default list, visible via --issue and --include-ended
    st_done_default = _status_json_verified(h)
    assert st_done_default["summary"]["total_issues"] == 0
    assert st_done_default["summary"]["idle"] is True and st_done_default["summary"]["patrol_needed"] is False

    st_done_issue = _status_json_verified(h, issue=iss, cross_check_next=False)
    assert st_done_issue["summary"]["total_issues"] == 1
    assert st_done_issue["summary"]["by_lifecycle"]["已结束"] == 1
    assert st_done_issue["issues"][0]["lifecycle"] == "已结束"
    assert st_done_issue["issues"][0]["blocked"] is False
    assert st_done_issue["issues"][0]["current_unit"] is None
    assert st_done_issue["issues"][0]["closed"]["result"] == "完成"

    st_done_inc = _status_json_verified(h, include_ended=True, cross_check_next=False)
    assert st_done_inc["summary"]["total_issues"] == 1
    assert st_done_inc["issues"][0]["issue"] == iss
    assert st_done_inc["issues"][0]["lifecycle"] == "已结束"


# ===========================================================================
# V3-STATUS-2: Zero personal config, concurrency quota, blockers, isolation, --include-ended
# ===========================================================================


def scenario_v3_status_2_zero_config_quota_blockers_and_isolation(h: Harness) -> None:
    """V3-STATUS-2: 零个人配置（最小 config+空 XXN_LOOP_HOME）+ 并发名额排队 + 坏记录/宿主矛盾/stop-fail 阻塞 + 隔离 + --include-ended"""
    # Infrastructure-only config + personal preferences.yaml setting max_mainline_sessions=1
    h.config.write_text(
        json.dumps({"owner": OWNER, "repos": [REPO]}, ensure_ascii=False),
        encoding="utf-8",
    )
    h.set_preferences(concurrency={"max_mainline_sessions": 1})

    # Issue A & B: concurrency quota test (max_mainline_sessions=1)
    iss_a = h.new_issue("V3-STATUS-2-A-占用名额", with_design_record=True)
    iss_b = h.new_issue("V3-STATUS-2-B-排队等名额", with_design_record=True)
    for iss in (iss_a, iss_b):
        h.record(
            "plan",
            iss,
            _plan_md(
                1,
                [("3.1", "交付1")],
                gates={"进入阶段交付": "自动"},
                confirm={"确认开工": "关", "合并进基线": "关"},
                retro=False,
            ),
            cwd_role=ROLE_PARTNER,
        )
        h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    h.drain_auto_open(iss_a)
    # Drain B's entry auto-confirm so B is ready to open 3.1#1 and hits quota queue
    out_b = h.next(iss_b)
    for act in out_b["actions"]:
        if act["type"] == "记确认（自动通过）":
            h.execute_action(act)

    # Issue C: corrupted record blocker
    iss_c = h.new_issue("V3-STATUS-2-C-坏记录", with_design_record=True)
    h.inject_external_comment(iss_c, OWNER, "<!-- loop:v1\n{broken json\n-->")

    # Issue D: host contradiction blocker
    iss_d = h.new_issue("V3-STATUS-2-D-宿主矛盾", with_design_record=True)
    h.record(
        "plan",
        iss_d,
        _plan_md(1, [("3.1", "交付1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss_d, _run_md("on"), cwd_role=ROLE_PARTNER)
    h.set_host_session(f"{iss_d}:brief:3.1#1", state="running")

    # Issue E: stop-fail blocker (start session then fail stop)
    iss_e = h.new_issue("V3-STATUS-2-E-停会话失败", with_design_record=True)
    h.set_preferences(concurrency={"max_mainline_sessions": 10})
    h.record(
        "plan",
        iss_e,
        _plan_md(1, [("3.1", "交付1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss_e, _run_md("on"), cwd_role=ROLE_PARTNER)
    be = h.drain_auto_open(iss_e)
    h.submit_receipt(be["fq_key"], _receipt_done_md(), workdir=be["workdir"], auto_stop=False)
    h.set_host_session(be["fq_key"], state="running", stop_fail=True)
    _drain_single(h, iss_e, "结束会话")
    # Restore personal concurrency limit max_mainline_sessions=1
    h.set_preferences(concurrency={"max_mainline_sessions": 1})

    # Issue F: ended issue (loop:已结束)
    iss_f = h.new_issue("V3-STATUS-2-F-已结束", with_design_record=True)
    h.cli("close", "--issue", iss_f, "--result", "放弃", "--reason", "测试结束态", cwd_role=ROLE_PARTNER)
    h.drain_actions(iss_f)

    # Other owner & non-loop issues -> isolated
    h.forge.reload()
    other_iss = h.forge.create_issue(REPO, "他人需求", "body", "other_user", ["loop"])["ref"]
    non_loop_iss = h.forge.create_issue(REPO, "普通Issue", "body", OWNER, ["enhancement"])["ref"]

    # Verify quota queueing on iss_b (both global and --issue) with personal preferences.yaml
    st_quota = _status_json_verified(h)
    by_ref = {it["issue"]: it for it in st_quota["issues"]}
    assert set(by_ref.keys()) == {iss_a, iss_b, iss_c, iss_d, iss_e}, by_ref.keys()
    assert iss_f not in by_ref
    assert other_iss not in by_ref and non_loop_iss not in by_ref

    assert any(w["why"] == "等名额" for w in by_ref[iss_b]["waiting"]), by_ref[iss_b]["waiting"]
    st_b_only = _status_json_verified(h, issue=iss_b)
    assert any(w["why"] == "等名额" for w in st_b_only["issues"][0]["waiting"])

    # Verify blockers on C, D, E
    assert "corrupted_record" in [b["kind"] for b in by_ref[iss_c]["blockers"]]
    assert "host_contradiction" in [b["kind"] for b in by_ref[iss_d]["blockers"]]
    assert "stop_fail" in [b["kind"] for b in by_ref[iss_e]["blockers"]]
    assert st_quota["summary"]["blocked_issues"] == 3

    # Run status --json under a completely empty, non-existent XXN_LOOP_HOME (zero personal config)
    empty_home = h.dir / "zero-personal-home"
    assert not empty_home.exists()
    env_zero = {"XXN_LOOP_HOME": str(empty_home)}

    st_all = _status_json_verified(h, cross_check_next=False, env_extra=env_zero)
    assert not empty_home.exists(), "status --json must not create empty XXN_LOOP_HOME!"
    assert {it["issue"] for it in st_all["issues"]} == {iss_a, iss_b, iss_c, iss_d, iss_e}
    assert st_all["summary"]["blocked_issues"] == 3
    cold_by_ref = {it["issue"]: it for it in st_all["issues"]}
    for cold_ref in (iss_a, iss_b):
        assert cold_by_ref[cold_ref]["pending_actions"] == [], cold_by_ref[cold_ref]["pending_actions"]
        assert len(cold_by_ref[cold_ref]["waiting"]) == 1, cold_by_ref[cold_ref]["waiting"]
        w_cold = cold_by_ref[cold_ref]["waiting"][0]
        assert w_cold["on"] == "搭档" and w_cold["ref"] == f"{cold_ref}:intake" and "待接管" in (w_cold["why"] or ""), w_cold

    # Verify isolation on explicit --issue
    st_other = _status_json_verified(h, issue=other_iss, cross_check_next=False, env_extra=env_zero)
    assert st_other["issues"] == []
    st_nonloop = _status_json_verified(h, issue=non_loop_iss, cross_check_next=False, env_extra=env_zero)
    assert st_nonloop["issues"] == []

    # Verify --include-ended surfaces iss_f cleanly without creating empty_home
    st_inc = _status_json_verified(h, include_ended=True, cross_check_next=False, env_extra=env_zero)
    assert not empty_home.exists()
    inc_by_ref = {it["issue"]: it for it in st_inc["issues"]}
    assert inc_by_ref[iss_f]["lifecycle"] == "已结束"
    assert inc_by_ref[iss_f]["pending_actions"] == []
    assert inc_by_ref[iss_f]["waiting"] == []
    assert st_inc["summary"]["by_lifecycle"]["已结束"] == 1


STATUS_SCENARIOS: list[tuple[str, str, Any]] = [
    (
        "V3-STATUS-1",
        "V3-STATUS-1: 全生命周期黑盒状态追踪，每步 Schema v1 校验、与 loop next 完全一致且字节级零写入",
        scenario_v3_status_1_full_lifecycle,
    ),
    (
        "V3-STATUS-2",
        "V3-STATUS-2: 零个人配置+并发名额排队+坏记录/宿主矛盾/stop-fail 阻塞+隔离+include-ended",
        scenario_v3_status_2_zero_config_quota_blockers_and_isolation,
    ),
]
