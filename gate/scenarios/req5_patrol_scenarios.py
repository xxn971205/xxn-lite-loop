"""5.5 Patrol black-box scenarios (`REQ5-PATROL-1` through `REQ5-PATROL-4`):
--dry-run zero-disk-write, D1=A 120s grace (missing vs exited), Step 1B/2 observed_at anti-false-kill,
sunk anomaly view write-protection, 1st-round lag refresh vs 2nd-round mismatch (Condition 2),
D2=A reconcile-mismatch stop-first without failure counting + void resume on -r1 (Condition 1),
and 15m/24h reminders + complete-repo global patrol_should_stop handoff."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from gate.scenarios.run_scenarios import (
    ROLE_PARTNER,
    ROLE_PATROL,
    Harness,
    _plan_md,
    _run_md,
)


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    if not root.exists():
        return snap
    for cur, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for d in dirnames:
            p = Path(cur) / d
            snap[str(p.relative_to(root)) + "/"] = (-1, 0)
        for f in sorted(filenames):
            p = Path(cur) / f
            st = p.stat()
            snap[str(p.relative_to(root))] = (st.st_size, st.st_mtime_ns)
    return snap


def _open_stage31(h: Harness, title: str, *, retro: bool = False) -> tuple[str, dict[str, Any]]:
    iss = h.new_issue(title, with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(
            1,
            [("3.1", "实现核心")],
            gates={"进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
            confirm={"确认开工": "关"},
            retro=retro,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss)
    return iss, b1


def scenario_req5_patrol_1_dry_run_and_d1a_grace(h: Harness) -> None:
    """REQ5-PATROL-1: --dry-run 锁前零写盘 + D1=A 默认 120s 仅限 missing、exited 立即报失联"""
    iss_m, b_m = _open_stage31(h, "REQ5-PATROL-1-missing宽限期")
    iss_e, b_e = _open_stage31(h, "REQ5-PATROL-1-exited立即失联")

    # Delete missing session completely; mark exited session state='exited'
    h.forge.reload()
    h.forge.delete_session(b_m["fq_key"])
    h.forge.set_session(b_e["fq_key"], state="exited", exit_reason="oom_killed")

    # Clean locks/ & state/ under a fresh temporary XXN_LOOP_HOME to prove byte-level zero disk writes on --dry-run
    with tempfile.TemporaryDirectory() as clean_tmp:
        dry_home = Path(clean_tmp) / "dry-home"
        (dry_home / "roles" / "巡检").mkdir(parents=True)
        # Copy write-log so reconciliation passes read-only without needing writes
        src_wl = h.loop_home / "write-log.jsonl"
        if src_wl.is_file():
            (dry_home / "write-log.jsonl").write_bytes(src_wl.read_bytes())
        before_tree = _snapshot_tree(dry_home)

        prev_home = h.loop_home
        h.loop_home = dry_home
        try:
            proc_dry = h.cli("patrol", "--dry-run", cwd_role=ROLE_PATROL)
        finally:
            h.loop_home = prev_home
        after_tree = _snapshot_tree(dry_home)
        assert before_tree == after_tree, f"--dry-run mutated disk! before={before_tree} after={after_tree}"
        assert not (dry_home / "locks").exists(), "--dry-run must NOT create locks/"
        assert not (dry_home / "state").exists(), "--dry-run must NOT create state/"

        dry_out = json.loads(proc_dry.stdout)
        assert dry_out["dry_run"] is True, dry_out
        assert dry_out["findings"] == [], dry_out
        assert "host_capabilities" not in dry_out, dry_out
        # D1=A in dry-run: exited session WOULD record 失联 immediately; missing session is within 120s grace!
        would = dry_out["would_record"]
        assert any(w["issue"] == iss_e and w["finding"] == "失联" for w in would), would
        assert not any(w["issue"] == iss_m and w["finding"] == "失联" for w in would), would

    # 2) Live patrol: exited reports 失联 IMMEDIATELY; missing stays protected by default 120s grace
    p_live = h.patrol()
    assert any(f["issue"] == iss_e and f["finding"] == "失联" for f in p_live["findings"]), p_live
    assert not any(f["issue"] == iss_m and f["finding"] == "失联" for f in p_live["findings"]), p_live
    assert "host_capabilities" not in p_live, p_live

    # 3) --ignore-grace overrides missing 120s grace to 0s and immediately records 失联
    p_force = h.patrol(iss_m, ignore_grace=True)
    assert any(f["issue"] == iss_m and f["finding"] == "失联" for f in p_force["findings"]), p_force


def scenario_req5_patrol_2_step1b_suspects_and_step2_watermark(h: Harness) -> None:
    """REQ5-PATROL-2: Step 1B 轮数/静默嫌疑筛查与 activity_unavailable + Step 2 锁内复核与二次偏离防误杀水位校验"""
    iss, b1 = _open_stage31(h, "REQ5-PATROL-2-Step1B与Step2水位")
    old_ts = (datetime.now(timezone.utc) - timedelta(minutes=90)).isoformat()
    h.set_host_session(b1["fq_key"], state="running", turns=65, last_activity_at=old_ts, context_pct=40)

    p1 = h.patrol(iss)
    suspects = p1["suspects"]
    assert any(s["kind"] == "excessive_turns" and s["target"] == "brief:3.1#1" for s in suspects), suspects
    assert any(s["kind"] == "silent_too_long" and s["target"] == "brief:3.1#1" for s in suspects), suspects

    # Remove last_activity_at with turns > 0 -> MUST NOT emit false silent_too_long; reports activity_unavailable
    h.set_host_session(b1["fq_key"], state="running", turns=10, last_activity_at="", context_pct=40)
    p_unavail = h.patrol(iss)
    assert not any(s["kind"] == "silent_too_long" for s in p_unavail["suspects"]), p_unavail
    assert any(d.get("activity_unavailable") is True for d in p_unavail.get("session_diagnostics", [])), p_unavail

    # R1-3: JSON list --evidence with same --obs-id MUST dedup as 已存在
    r1_list = json.loads(
        h.cli(
            "patrol", "--issue", iss, "--record-finding", "偏离", "--target", "brief:3.1#1",
            "--obs-id", "obs-list-1", "--evidence", '["line1","line2"]',
            cwd_role=ROLE_PATROL,
        ).stdout
    )
    assert r1_list["status"] == "新记" and r1_list["recorded"] is True, r1_list
    r1_list_dup = json.loads(
        h.cli(
            "patrol", "--issue", iss, "--record-finding", "偏离", "--target", "brief:3.1#1",
            "--obs-id", "obs-list-1", "--evidence", '["line1","line2"]',
            cwd_role=ROLE_PATROL,
        ).stdout
    )
    assert r1_list_dup["status"] == "已存在" and r1_list_dup["recorded"] is False, r1_list_dup

    # Anti-false-kill 1: BEFORE 1st patrol-warn bell is emitted, 2nd 偏离 MUST be rejected as 已失效!
    future_ts = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    r2_early = json.loads(
        h.cli(
            "patrol", "--issue", iss, "--record-finding", "偏离", "--target", "brief:3.1#1",
            "--obs-id", "obs-drift-2", "--observed-at", future_ts,
            cwd_role=ROLE_PATROL,
        ).stdout
    )
    assert r2_early["status"] == "已失效" and r2_early["recorded"] is False, r2_early

    # Scheduler emits 1st patrol-warn bell
    out_warn = h.next(iss)
    assert len(out_warn["actions"]) == 1 and "patrol-warn:" in out_warn["actions"][0]["for"], out_warn
    h.execute_action(out_warn["actions"][0])

    # Q1-1: Replaying the EXACT same evidence WITHOUT --obs-id after warn bell MUST dedup as 已存在 (NOT trigger stop!)
    r_no_obs_dup = json.loads(
        h.cli(
            "patrol", "--issue", iss, "--record-finding", "偏离", "--target", "brief:3.1#1",
            "--evidence", '["line1","line2"]',
            cwd_role=ROLE_PATROL,
        ).stdout
    )
    assert r_no_obs_dup["status"] == "已存在" and r_no_obs_dup["recorded"] is False, r_no_obs_dup
    assert h.next(iss)["actions"] == [], "Duplicate replay without --obs-id must NOT trigger stop"

    # Anti-false-kill 2: observed_at <= warn_bell.at MUST be rejected as 已失效!
    past_ts = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    r2_stale = json.loads(
        h.cli(
            "patrol", "--issue", iss, "--record-finding", "偏离", "--target", "brief:3.1#1",
            "--obs-id", "obs-drift-2-stale", "--observed-at", past_ts,
            cwd_role=ROLE_PATROL,
        ).stdout
    )
    assert r2_stale["status"] == "已失效" and r2_stale["recorded"] is False, r2_stale

    # Valid 2nd 偏离 with observed_at STRICTLY > warn_bell.at -> succeeds and triggers stop!
    after_warn_ts = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    r2_ok = json.loads(
        h.cli(
            "patrol", "--issue", iss, "--record-finding", "轮数过多", "--target", "brief:3.1#1",
            "--obs-id", "obs-drift-2-real", "--observed-at", after_warn_ts,
            cwd_role=ROLE_PATROL,
        ).stdout
    )
    assert r2_ok["status"] == "新记" and r2_ok["recorded"] is True, r2_ok
    out_stop = h.next(iss)
    assert len(out_stop["actions"]) == 1 and out_stop["actions"][0]["type"] == "结束会话", out_stop


def scenario_req5_patrol_3a_view_protection_tamper_lag_and_spoofed_ended(h: Harness) -> None:
    """REQ5-PATROL-3A: 正常同步即落摘要首巡检识私改(R1-2/Q1-2) + 异常态视图写保护(sync/design Q1-4) + 偶发滞后首轮刷新不中停(条件2) + 伪造 loop:已结束拦截(R1-4)"""
    # 1) R1-2 / Q1-2: Normal sync already persisted last_synced_view_digest -> tampering BEFORE first patrol
    #    is IMMEDIATELY flagged as `tampered` without overwriting the scene!
    iss_t, _ = _open_stage31(h, "REQ5-PATROL-3A-首次巡检识私改")
    h.mutate_issue(iss_t, lambda d: d.__setitem__("labels", ["loop", "loop:暂停"]))
    p_first = h.patrol(iss_t)
    assert any(f["finding"] == "对账不符" for f in p_first["findings"]), p_first
    assert any(v["status"] == "tampered" for v in p_first["view_sync"]), p_first
    assert "loop:暂停" in h.issue_data(iss_t)["labels"], "Tampered label MUST NOT be overwritten on first patrol"
    sync_out = json.loads(h.cli("sync", "--issue", iss_t, cwd_role=ROLE_PARTNER).stdout)
    assert sync_out.get("view_sync_skipped_due_to_anomaly") is True, sync_out
    assert "loop:暂停" in h.issue_data(iss_t)["labels"]

    # 2) Condition 2: Real occasional Stage C lag (state moved forward while remote labels/ledger lagged behind
    #    last_synced_view_digest) refreshes on Round 1 WITHOUT stopping the running session!
    iss_lag, _ = _open_stage31(h, "REQ5-PATROL-3A-滞后首轮刷新不中停")
    # Clear runtime last_synced_view_digest to simulate Stage C lag where remote view lagged behind current state
    rt_file = h.loop_home / "state" / "patrol-runtime.json"
    if rt_file.is_file():
        rt_data = json.loads(rt_file.read_text(encoding="utf-8"))
        rt_data.get("issues", {}).pop(iss_lag, None)
        rt_file.write_text(json.dumps(rt_data, ensure_ascii=False), encoding="utf-8")
    h.mutate_issue(iss_lag, lambda d: d.__setitem__("labels", ["loop"]))
    p_r1 = h.patrol(iss_lag)
    assert p_r1["findings"] == [], p_r1
    assert any(v["status"] == "refreshed_round1" for v in p_r1["view_sync"]), p_r1
    assert h.next(iss_lag)["actions"] == [], "Round 1 view lag must NOT stop running session"

    # 3) R1-4: Manually adding `loop:已结束` to an open running issue MUST NOT hide it from global patrol
    iss_sp, _ = _open_stage31(h, "REQ5-PATROL-3A-伪造已结束标签拦截")
    h.mutate_issue(iss_sp, lambda d: d.__setitem__("labels", ["loop", "loop:已结束"]))
    p_glob = h.patrol()
    assert any(f["issue"] == iss_sp and f["finding"] == "对账不符" for f in p_glob["findings"]), p_glob
    assert any(v["issue"] == iss_sp and v["status"] == "tampered" for v in p_glob["view_sync"]), p_glob
    assert p_glob["patrol_should_stop"] is False, p_glob


def scenario_req5_patrol_3_d2a_stop_first_no_count_and_void_resume(h: Harness) -> None:
    """REQ5-PATROL-3: D2=A 对账不符先停会话、停机回写失败不误记失联(R1-1)、不计失败且 void 沿原 -r1 接手(大镖师条件 1)"""
    iss_d2, b_d2 = _open_stage31(h, "REQ5-PATROL-3-D2A不计失败沿原分支接手")
    orig_branch = b_d2["branch"]
    assert orig_branch.endswith("-r1"), orig_branch

    # Tamper body -> patrol writes patrol(对账不符)
    orig_body = h.issue_data(iss_d2)["body"]
    h.mutate_issue(iss_d2, lambda d: d.__setitem__("body", orig_body + "\n非法改动\n"))
    p_d2 = h.patrol(iss_d2)
    assert any(f["finding"] == "对账不符" for f in p_d2["findings"]), p_d2

    # D2=A Step 1: `loop next` MUST emit 结束会话 FIRST (before reconcile-mismatch bell!)
    out_stop = h.next(iss_d2)
    assert len(out_stop["actions"]) == 1 and out_stop["actions"][0]["type"] == "结束会话", out_stop

    # R1-1: Simulate `loop stop` exiting the host session while writing `stopped` to Git failed transiently:
    # patrol running in between MUST NOT record bogus `失联` on the session already pending reconcile stop!
    h.forge.reload()
    h.forge.set_session(b_d2["fq_key"], state="exited", exit_reason="stopped_by_scheduler")
    p_mid_stop = h.patrol(iss_d2)
    assert not any(f["finding"] == "失联" for f in p_mid_stop["findings"]), p_mid_stop

    # Now `loop stop` retries and writes `stopped`
    h.execute_action(out_stop["actions"][0])

    # D2=A Step 2: After all sessions stopped, `loop next` emits reconcile-mismatch bell
    out_bell = h.next(iss_d2)
    assert len(out_bell["actions"]) == 1 and out_bell["actions"][0]["type"] == "记门铃并敲门铃" and "reconcile-mismatch" in out_bell["actions"][0]["for"], out_bell
    h.execute_action(out_bell["actions"][0])

    # Anomaly view write-protection holds on `loop sync` while reconcile-mismatch is active
    sync_frozen = json.loads(h.cli("sync", "--issue", iss_d2, cwd_role=ROLE_PARTNER).stdout)
    assert sync_frozen.get("view_sync_skipped_due_to_anomaly") is True, sync_frozen

    # Restore body + partner voids patrol(对账不符) and reconcile-mismatch bell -> resumes on 3.1#2 with ORIGINAL `-r1` branch!
    h.mutate_issue(iss_d2, lambda d: d.__setitem__("body", orig_body))
    patrol_cid = [c["id"] for c in h.issue_data(iss_d2)["comments"] if '"finding":"对账不符"' in c["body"]][0]
    bell_cid = [c["id"] for c in h.issue_data(iss_d2)["comments"] if "bell:reconcile-mismatch:" in c["body"]][-1]
    h.cli("void", "--issue", iss_d2, "--comment", str(patrol_cid), "--reason", "已还原正文", cwd_role=ROLE_PARTNER)
    h.cli("void", "--issue", iss_d2, "--comment", str(bell_cid), "--reason", "对账不符已解除", cwd_role=ROLE_PARTNER)

    out_resume = h.next(iss_d2)
    assert len(out_resume["actions"]) == 1 and out_resume["actions"][0]["type"] == "开会话", out_resume
    assert out_resume["actions"][0]["unit"] == "3.1" and out_resume["actions"][0]["attempt"] == 2, out_resume
    b_d2_2 = h.execute_action(out_resume["actions"][0])
    assert b_d2_2["branch"] == orig_branch, f"Expected original branch {orig_branch}, got {b_d2_2['branch']}"

    # Prove zero failure counting: crash 3.1#2 ONCE (1st lost) -> MUST open 3.1#3 directly (NOT spawn a ruling unit!)
    h.crash_host_session(b_d2_2["fq_key"])
    p_lost = h.patrol(iss_d2)
    assert any(f["finding"] == "失联" and f["attempt"] == 2 for f in p_lost["findings"]), p_lost
    h.execute_action(h.next(iss_d2)["actions"][0])  # stop 3.1#2
    out_after_1st_lost = h.next(iss_d2)
    assert len(out_after_1st_lost["actions"]) == 1 and out_after_1st_lost["actions"][0]["type"] == "开会话", out_after_1st_lost
    assert out_after_1st_lost["actions"][0]["unit"] == "3.1" and out_after_1st_lost["actions"][0]["attempt"] == 3, out_after_1st_lost


def scenario_req5_patrol_4_reminders_and_global_stop_handoff(h: Harness) -> None:
    """REQ5-PATROL-4: 15m 门铃补敲/管理会话 70% 提醒/24h 等用户提醒 + 完整仓库清单全局停巡检交接 vs 单需求/残缺推断返回 None"""
    iss = h.new_issue("REQ5-PATROL-4-提醒与全局停巡检", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(1, [("3.1", "实现")], gates={"进入阶段交付": "停"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    # Scheduler emits entry gate ask waiting on user
    out_ask = h.next(iss)
    assert len(out_ask["actions"]) == 1 and out_ask["actions"][0]["type"] == "记待您确认并敲搭档", out_ask
    h.execute_action(out_ask["actions"][0])

    def _set_ask_timestamp(ts_iso: str) -> None:
        import hashlib
        def _upd(d: dict[str, Any]) -> None:
            for c in d["comments"]:
                if '"kind":"ask"' in c["body"]:
                    idx = c["body"].find("<!-- loop:v1\n")
                    end = c["body"].find("\n-->", idx)
                    rec = json.loads(c["body"][idx + len("<!-- loop:v1\n") : end])
                    rec["at"] = ts_iso
                    new_json = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
                    c["body"] = c["body"][: idx + len("<!-- loop:v1\n")] + new_json + c["body"][end:]
                    return
        h.mutate_issue(iss, _upd)
        wl_path = h.loop_home / "write-log.jsonl"
        if wl_path.is_file():
            ask_c = next(c for c in h.issue_data(iss)["comments"] if '"kind":"ask"' in c["body"])
            new_lines = []
            for ln in wl_path.read_text(encoding="utf-8").splitlines():
                row = json.loads(ln)
                if row.get("comment_id") == ask_c["id"]:
                    row["digest"] = hashlib.sha256(ask_c["body"].encode("utf-8")).hexdigest()
                new_lines.append(json.dumps(row, ensure_ascii=False))
            wl_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")

    # R1-5: Unanswered ask at 1h -> MUST emit 15m bell_reminder (to=搭档) and dedup on immediate 2nd run
    _set_ask_timestamp((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat())
    p_1h = h.patrol(iss)
    assert any(r["type"] == "bell_reminder" and r["to"] == "搭档" for r in p_1h["reminders"]), p_1h
    p_1h_dup = h.patrol(iss)
    assert not any(r["type"] == "bell_reminder" for r in p_1h_dup["reminders"]), p_1h_dup

    # Backdate the ask comment timestamp by 26 hours
    old_26h = (datetime.now(timezone.utc) - timedelta(hours=26)).isoformat()
    _set_ask_timestamp(old_26h)

    # Add a management session at 75% context to test management_context_high reminder
    h.set_host_session("role:搭档", state="running", role="搭档", context_pct=75)

    # 1) Single-issue patrol MUST return scope="single_issue" and patrol_should_stop=None
    p_single = h.patrol(iss)
    assert p_single["scope"] == "single_issue" and p_single["patrol_should_stop"] is None, p_single
    assert any(r["type"] == "management_context_high" and r["to"] == "搭档" for r in p_single["reminders"]), p_single
    assert any(r["type"] == "user_wait_24h_reminder" and r["to"] == "搭档" for r in p_single["reminders"]), p_single

    # 2) Global patrol with explicit complete repos -> patrol_should_stop=True + partner_handoff_user_waits with
    #    fq_key / at / next_remind_at (> now after this turn's 24h reminder) and deduped 24h reminder!
    p_global = h.patrol()
    assert p_global["scope"] == "global", p_global
    assert p_global["patrol_should_stop"] is True, p_global
    assert len(p_global["partner_handoff_user_waits"]) == 1, p_global
    hw = p_global["partner_handoff_user_waits"][0]
    assert hw["issue"] == iss and hw["fq_key"].startswith(f"{iss}:ask:") and hw["at"] == old_26h, hw
    assert datetime.fromisoformat(hw["next_remind_at"]) > datetime.now(timezone.utc) + timedelta(hours=23), hw
    assert not any(r["type"] == "user_wait_24h_reminder" for r in p_global["reminders"]), "24h reminder should be deduped"
    assert not any(r["type"] == "management_context_high" for r in p_global["reminders"]), "management_context_high should be deduped"

    # 3) Q1-3 / R1-5: Pausing the issue (`run=off`) MUST STILL include the active unanswered ask in handoff!
    h.record("run", iss, _run_md("off"), cwd_role=ROLE_PARTNER)
    p_paused = h.patrol()
    assert p_paused["patrol_should_stop"] is True, p_paused
    assert len(p_paused["partner_handoff_user_waits"]) == 1 and p_paused["partner_handoff_user_waits"][0]["fq_key"] == hw["fq_key"], p_paused


def scenario_req5_patrol_5_interval_anchor_and_wakeup_event_anchor(h: Harness) -> None:
    """REQ5-PATROL-5: patrol.interval_minutes 配置透传与 wakeup 事件锚点 + 已结束单 ended_anchor 早退/--dry-run 不落缓存/--issue 强深审"""
    h.set_preferences(patrol={"interval_minutes": 25, "stale_minutes": 60})
    intake_file = h.dir / "req5-patrol-5-intake.md"
    intake_file.write_text("---\nsource: 用户\n---\n验证 D2 巡检周期与历史单早退\n", encoding="utf-8")
    new_out = json.loads(
        h.cli(
            "new",
            "--repo",
            "xiet0104/demo",
            "--title",
            "REQ5-PATROL-5-周期与锚点",
            "--file",
            str(intake_file),
            cwd_role=ROLE_PARTNER,
        ).stdout
    )
    iss = new_out["issue"]
    wakeup = new_out["wakeup"]
    expected_keys = {"needed", "reason", "model", "title", "run_dir", "first_message"}
    assert set(wakeup["scheduler"].keys()) == expected_keys, wakeup
    assert set(wakeup["patrol"].keys()) == expected_keys, wakeup
    assert f"{iss}:intake" in wakeup["scheduler"]["first_message"], wakeup["scheduler"]
    assert f"{iss}:intake" in wakeup["patrol"]["first_message"], wakeup["patrol"]
    assert "patrol.interval_minutes=25" in wakeup["patrol"]["first_message"], wakeup["patrol"]

    # Cleanly close the issue through A4 (`close` -> `close_issue` -> `label_done`) so it is genuinely ended & view-synced
    close_out = json.loads(
        h.cli("close", "--issue", iss, "--result", "放弃", "--reason", "测试收尾", cwd_role=ROLE_PARTNER).stdout
    )
    assert close_out["status"] == "新记", close_out
    for _ in range(4):
        nxt = h.next(iss)
        if not nxt["actions"]:
            break
        h.execute_action(nxt["actions"][0])

    # 1) --dry-run must NOT write ended_anchor to patrol-runtime.json
    rt_file = h.loop_home / "state" / "patrol-runtime.json"
    if rt_file.is_file():
        rt_data = json.loads(rt_file.read_text(encoding="utf-8"))
        rt_data.get("issues", {}).pop(iss, None)
        rt_file.write_text(json.dumps(rt_data, ensure_ascii=False), encoding="utf-8")
    p_dry = json.loads(h.cli("patrol", "--dry-run", cwd_role=ROLE_PATROL).stdout)
    assert p_dry["interval_minutes"] == 25, p_dry
    if rt_file.is_file():
        rt_after_dry = json.loads(rt_file.read_text(encoding="utf-8"))
        assert "ended_anchor" not in (rt_after_dry.get("issues", {}).get(iss) or {}), rt_after_dry

    # 2) Round 1 live global patrol deep-audits and writes 7-key ended_anchor
    p1 = h.patrol()
    assert p1["interval_minutes"] == 25 and p1["patrol_should_stop"] is True and p1["findings"] == [], p1
    assert any(v["issue"] == iss and v["status"] in {"in_sync", "refreshed_round1"} for v in p1["view_sync"]), p1
    rt_after_live = json.loads(rt_file.read_text(encoding="utf-8"))
    anchor = (rt_after_live.get("issues", {}).get(iss) or {}).get("ended_anchor")
    assert isinstance(anchor, dict) and set(anchor.keys()) == {
        "state", "labels", "updated_at", "comments_count", "body_sha256", "issue_write_log_sha256", "verified_at"
    }, anchor

    # 3) Round 2 global patrol hits ended_anchor early exit (view_sync skips deep scan!)
    p2 = h.patrol()
    assert p2["interval_minutes"] == 25 and p2["patrol_should_stop"] is True and p2["findings"] == [], p2
    assert not any(v["issue"] == iss for v in p2["view_sync"]), f"Expected ended_anchor early exit: {p2}"

    # 4) Explicit `--issue` forces deep audit despite fresh ended_anchor
    p_exp = h.patrol(iss)
    assert any(v["issue"] == iss and v["status"] == "in_sync" for v in p_exp["view_sync"]), p_exp


REQ5_PATROL_SCENARIOS = [
    ("REQ5-PATROL-1", "REQ5-PATROL-1: --dry-run 锁前零写盘与 D1=A 默认 120s 宽限期（仅 missing、exited 立即失联）", scenario_req5_patrol_1_dry_run_and_d1a_grace),
    ("REQ5-PATROL-2", "REQ5-PATROL-2: Step 1B 轮数/静默筛查（含 activity_unavailable）与 Step 2 锁内复核及防重/防误杀水位", scenario_req5_patrol_2_step1b_suspects_and_step2_watermark),
    ("REQ5-PATROL-3A", "REQ5-PATROL-3A: 正常同步落摘要首巡检识私改、异常态视图写保护、滞后首轮刷新不中停与伪造 loop:已结束拦截", scenario_req5_patrol_3a_view_protection_tamper_lag_and_spoofed_ended),
    ("REQ5-PATROL-3", "REQ5-PATROL-3: D2=A 对账不符先停会话、停机回写失败不误记失联、不计失败及 void 沿原 -r1 接手", scenario_req5_patrol_3_d2a_stop_first_no_count_and_void_resume),
    ("REQ5-PATROL-4", "REQ5-PATROL-4: 15m 提问补敲/24h/管理会话 70% 提醒防重与完整仓库清单全局停巡检交接（含暂停态与 next_remind_at）", scenario_req5_patrol_4_reminders_and_global_stop_handoff),
    ("REQ5-PATROL-5", "REQ5-PATROL-5: patrol.interval_minutes 与 wakeup 事件锚点及已结束单 ended_anchor 早退/--dry-run/--issue 强深审", scenario_req5_patrol_5_interval_anchor_and_wakeup_event_anchor),
]
