"""5.6 Follow-session black-box scenarios (`REQ5-FOLLOW-1` through `REQ5-FOLLOW-5`):
- REQ5-FOLLOW-1: `(issue, group)` cursor isolation, multi-high-priority same-page `msg_id` dedup without
  advancing page-tail cursor, summary tail cursor advance, pure-chatter zero-Git-write local poll cache,
  and follow brief header `group`/`cursor` injection.
- REQ5-FOLLOW-2: `follow(停)` NEVER closes pending high-priority commitments, `loop record follow` preserves
  `<url>\t<status>` output, `loop follow cursor --json` provides partner bell text (zero real Feishu sends),
  explicit `refs` closure via `plan`/`design`/`confirm`, `void` removal, and `close` closure.
- REQ5-FOLLOW-3: Three-scenario reply pre-check (`normal`/`need-confirm`/`defect-triage`), real `loop guard`
  five-nos read-only allow vs mutation/DB-write block in follow workdir, and zero-personal-config execution.
- REQ5-FOLLOW-4: Configurable interval propagation, pure-CLI 0-Token `follow poll`, and send upgrades
  (`tech-sync`, `--markdown` SSRF guard, `<at user_id="ou_xxx">`, `--reply-to` same-group vs cross-group check).
- REQ5-FOLLOW-5: Controlled read-only image fetch (`loop follow fetch-media`), idempotent cache hit,
  cross-group/non-image/oversize/symlink rejection, and real `loop guard` high-risk matrix.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from gate.cli_worker import get_shared_worker
from gate.scenarios.run_scenarios import (
    FULL_DESIGN_MD,
    REPO,
    ROLE_PARTNER,
    ROLE_SCHED,
    Harness,
    _plan_md,
    _run_md,
)
from xxn_lite_loop.follow import FOLLOW_POLL_CACHE_FILENAME
from xxn_lite_loop.store import FakeForge


def _run_loop_in_workdir(
    h: Harness,
    workdir: str,
    *args: str,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    target = h._resolve_target_cwd(workdir, None)
    env = {
        **os.environ,
        "XXN_LOOP_HOME": str(h.loop_home),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        **(extra_env or {}),
    }
    worker = h.cli_worker or get_shared_worker()
    return worker.run(
        ["--store", str(h.store), "--config", str(h.config), *args],
        cwd=target,
        env=env,
    )


def _open_follow_session(h: Harness, title: str, group: str) -> tuple[str, dict[str, Any]]:
    iss = h.new_issue(title, with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(
            1,
            [("3.1", "实现导出")],
            gates={"进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
            confirm={"确认开工": "关"},
            follow_group=group,
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    h.record("follow", iss, f'---\naction: 开始\ngroup: "{group}"\n---\n开启跟进', cwd_role=ROLE_PARTNER)
    out = h.next(iss)
    open_fol = [a for a in out["actions"] if a["type"] == "开会话" and a["unit"] == "跟进"]
    assert len(open_fol) == 1, f"Expected 1 follow open action, got: {out}"
    b_fol = h.execute_action(open_fol[0])
    return iss, b_fol


def scenario_req5_follow_1_cursor_isolation_dedup_and_chatter_cache(h: Harness) -> None:
    """REQ5-FOLLOW-1: (issue, group) 游标隔离、同页多高优 msg_id 防重不推游标、摘要推页尾游标、纯闲聊零写 Git 与简报头注入"""
    iss1, b1 = _open_follow_session(h, "REQ5-FOLLOW-1-需求A", "项目沟通群A")
    iss2, b2 = _open_follow_session(h, "REQ5-FOLLOW-1-需求B", "项目沟通群A")

    # 1) Initial brief header contains group & initial cursor status
    body1 = h.issue_data(iss1)["comments"][-1]["body"]
    first_line = next(ln for ln in body1.splitlines() if ln.startswith("1. 头："))
    assert "群：项目沟通群A" in first_line, first_line
    assert "当前游标：无（首次拉取）" in first_line, first_line

    # 2) Same page has TWO high-priority commitments (same cursor, different msg_id):
    #    both land independently without collision, replay deduplicates, and NEITHER advances git_cursor!
    hp1 = h.record(
        "follow",
        iss1,
        '---\naction: 新承诺\ngroup: "项目沟通群A"\npriority: high\nmsg_id: "om_msg_001"\ncursor: "page_tail_10"\ncommitment: "客户要求增加门店编码列"\n---\n群内 @ 跟进要求新增门店编码列',
        cwd_role=b1["workdir"],
    )
    parts1 = hp1.stdout.strip().split("\t")
    assert len(parts1) == 2 and parts1[1] == "新记", f"Unexpected loop record follow output: {hp1.stdout!r}"

    hp2 = h.record(
        "follow",
        iss1,
        '---\naction: 新承诺\ngroup: "项目沟通群A"\npriority: high\nmsg_id: "om_msg_002"\ncursor: "page_tail_10"\ncommitment: "测试报单据 ORD-88 导出失败待定位"\n---\n单据 ORD-88 排查待负责人拍板',
        cwd_role=b1["workdir"],
    )
    parts2 = hp2.stdout.strip().split("\t")
    assert len(parts2) == 2 and parts2[1] == "新记", f"Unexpected loop record follow output: {hp2.stdout!r}"
    assert parts1[0] != parts2[0], "Two distinct msg_id commitments on same page must create separate comments"

    # Replay msg_id=om_msg_001 -> idempotent 已存在, zero new comment
    hp1_dup = h.record(
        "follow",
        iss1,
        '---\naction: 新承诺\ngroup: "项目沟通群A"\npriority: high\nmsg_id: "om_msg_001"\ncursor: "page_tail_10"\ncommitment: "客户要求增加门店编码列"\n---\n重复投递',
        cwd_role=b1["workdir"],
    )
    assert hp1_dup.stdout.strip().endswith("\t已存在"), hp1_dup.stdout

    # Before summary, git_cursor MUST still be None (single 新承诺 never advances tail cursor!)
    cur_before_sum = json.loads(
        h.cli("follow", "cursor", "--issue", iss1, "--json", cwd_role=ROLE_PARTNER).stdout
    )
    assert cur_before_sum["git_cursor"] is None, cur_before_sum
    assert len(cur_before_sum["pending_high_priority_commitments"]) == 2, cur_before_sum
    assert not (h.loop_home / "state" / FOLLOW_POLL_CACHE_FILENAME).exists(), "read-only cursor query must not write cache"

    # Also verify read-only `loop follow cursor` works directly from inside the real follow workdir
    p_wd_cur = _run_loop_in_workdir(h, b1["workdir"], "follow", "cursor", "--issue", iss1, "--json")
    assert p_wd_cur.returncode == 0, p_wd_cur.stderr
    assert len(json.loads(p_wd_cur.stdout)["pending_high_priority_commitments"]) == 2

    # 3) Whole page completes via `摘要` with opaque tail cursor -> advances git_cursor on iss1 ONLY
    sum1 = h.record(
        "follow",
        iss1,
        '---\naction: 摘要\ngroup: "项目沟通群A"\ncursor: "feishu:page:2026-12-07T10:15:00Z"\nitems:\n  - "已答复历史逻辑差异"\n---\n第 10 页增量摘要',
        cwd_role=b1["workdir"],
    )
    assert sum1.stdout.strip().endswith("\t新记"), sum1.stdout

    cur_iss1 = json.loads(h.cli("follow", "cursor", "--issue", iss1, "--json", cwd_role=ROLE_PARTNER).stdout)
    cur_iss2 = json.loads(h.cli("follow", "cursor", "--issue", iss2, "--json", cwd_role=ROLE_PARTNER).stdout)
    assert cur_iss1["git_cursor"] == "feishu:page:2026-12-07T10:15:00Z", cur_iss1
    assert cur_iss1["effective_cursor"] == "feishu:page:2026-12-07T10:15:00Z", cur_iss1
    assert cur_iss2["git_cursor"] is None, f"(issue, group) isolation broken: iss2 leaked iss1 cursor: {cur_iss2}"

    # 4) Pure-chatter page 1 & page 2 from inside real follow workdir: ZERO Git comments added;
    #    retrying page 1 under same git_cursor MUST NOT rewind effective_cursor from chatter-2 back to chatter-1 (R2-B1)!
    pre_comments = len(h.issue_data(iss1)["comments"])
    p_chatter = _run_loop_in_workdir(
        h,
        b1["workdir"],
        "follow",
        "cursor",
        "--issue",
        iss1,
        "--group",
        "项目沟通群A",
        "--expected-cursor",
        "feishu:page:2026-12-07T10:15:00Z",
        "--save-poll-cursor",
        "feishu:page:2026-12-07T10:30:00Z",
        "--json",
    )
    assert p_chatter.returncode == 0, p_chatter.stderr
    chatter_out = json.loads(p_chatter.stdout)
    post_comments = len(h.issue_data(iss1)["comments"])
    assert pre_comments == post_comments, "Pure-chatter page must NOT write any Git comment"
    assert chatter_out["poll_cache_updated"] is True, chatter_out
    assert chatter_out["git_cursor"] == "feishu:page:2026-12-07T10:15:00Z", chatter_out
    assert chatter_out["local_poll_cursor"] == "feishu:page:2026-12-07T10:30:00Z", chatter_out
    assert chatter_out["effective_cursor"] == "feishu:page:2026-12-07T10:30:00Z", chatter_out
    assert (h.loop_home / "state" / FOLLOW_POLL_CACHE_FILENAME).is_file()

    # Consecutive chatter page 2 advances effective_cursor from 10:30 -> 10:45 under same git_cursor
    p_chatter2 = _run_loop_in_workdir(
        h,
        b1["workdir"],
        "follow",
        "cursor",
        "--issue",
        iss1,
        "--group",
        "项目沟通群A",
        "--expected-cursor",
        "feishu:page:2026-12-07T10:30:00Z",
        "--save-poll-cursor",
        "feishu:page:2026-12-07T10:45:00Z",
        "--json",
    )
    assert p_chatter2.returncode == 0, p_chatter2.stderr
    assert json.loads(p_chatter2.stdout)["effective_cursor"] == "feishu:page:2026-12-07T10:45:00Z"

    # Retrying chatter page 1 (same git_cursor 10:15!) MUST be rejected and NOT rewind 10:45 -> 10:30!
    p_chatter1_retry = _run_loop_in_workdir(
        h,
        b1["workdir"],
        "follow",
        "cursor",
        "--issue",
        iss1,
        "--group",
        "项目沟通群A",
        "--expected-cursor",
        "feishu:page:2026-12-07T10:15:00Z",
        "--save-poll-cursor",
        "feishu:page:2026-12-07T10:30:00Z",
        "--json",
    )
    assert p_chatter1_retry.returncode == 1, f"Stale chatter retry must fail: {p_chatter1_retry.stdout}"
    cur_after_stale = json.loads(h.cli("follow", "cursor", "--issue", iss1, "--json", cwd_role=ROLE_PARTNER).stdout)
    assert cur_after_stale["effective_cursor"] == "feishu:page:2026-12-07T10:45:00Z", cur_after_stale

    # B2 regression: numeric cursor & legacy summary key replay must not duplicate or rewind
    sum_num = h.record(
        "follow",
        iss1,
        '---\naction: 摘要\ngroup: "项目沟通群A"\ncursor: 10042\n---\n数字游标摘要',
        cwd_role=b1["workdir"],
    )
    assert sum_num.stdout.strip().endswith("\t新记"), sum_num.stdout
    cur_num = json.loads(h.cli("follow", "cursor", "--issue", iss1, "--json", cwd_role=ROLE_PARTNER).stdout)
    assert cur_num["git_cursor"] == "10042", cur_num
    # Retry earlier summary feishu:page:2026-12-07T10:15:00Z -> idempotent 已存在, git_cursor stays 10042!
    sum1_retry = h.record(
        "follow",
        iss1,
        '---\naction: 摘要\ngroup: "项目沟通群A"\ncursor: "feishu:page:2026-12-07T10:15:00Z"\n---\n重试旧页摘要',
        cwd_role=b1["workdir"],
    )
    assert sum1_retry.stdout.strip().endswith("\t已存在"), sum1_retry.stdout
    cur_no_rewind = json.loads(h.cli("follow", "cursor", "--issue", iss1, "--json", cwd_role=ROLE_PARTNER).stdout)
    assert cur_no_rewind["git_cursor"] == "10042", cur_no_rewind

    # Confirm iss2 (same group name!) is untouched by iss1 local poll cache
    cur_iss2_after = json.loads(h.cli("follow", "cursor", "--issue", iss2, "--json", cwd_role=ROLE_PARTNER).stdout)
    assert cur_iss2_after["effective_cursor"] is None, cur_iss2_after

    # 5) Stop & switch group A -> group B: old stopped session MUST NOT write poll cache for group B!
    h.record("follow", iss1, '---\naction: 停\ngroup: "项目沟通群A"\n---\n暂停跟进', cwd_role=ROLE_PARTNER)
    h.drain_actions(iss1)
    h.record("follow", iss1, '---\naction: 开始\ngroup: "项目沟通群B"\n---\n切换群B跟进', cwd_role=ROLE_PARTNER)
    out_re = h.next(iss1)
    open_fol2 = [a for a in out_re["actions"] if a["type"] == "开会话" and a["unit"] == "跟进"]
    assert len(open_fol2) == 1, out_re
    h.execute_action(open_fol2[0])

    # Old stopped session b1 attempting late poll cache save MUST be rejected (B1)!
    p_late_old = _run_loop_in_workdir(
        h,
        b1["workdir"],
        "follow",
        "cursor",
        "--issue",
        iss1,
        "--group",
        "项目沟通群B",
        "--expected-git-cursor",
        "",
        "--save-poll-cursor",
        "polluted-from-A",
        "--json",
    )
    assert p_late_old.returncode == 1, f"Stopped follow#1 must not write poll cache: {p_late_old.stdout}"
    cur_b = json.loads(h.cli("follow", "cursor", "--issue", iss1, "--group", "项目沟通群B", "--json", cwd_role=ROLE_PARTNER).stdout)
    assert cur_b["effective_cursor"] is None, cur_b

    # Stop group B and reopen group A -> brief#3 header injects group A & current cursor 10042!
    h.record("follow", iss1, '---\naction: 停\ngroup: "项目沟通群B"\n---\n停群B', cwd_role=ROLE_PARTNER)
    h.drain_actions(iss1)
    h.record("follow", iss1, '---\naction: 开始\ngroup: "项目沟通群A"\n---\n重开群A', cwd_role=ROLE_PARTNER)
    out_re_a = h.next(iss1)
    open_fol3 = [a for a in out_re_a["actions"] if a["type"] == "开会话" and a["unit"] == "跟进"]
    assert len(open_fol3) == 1, out_re_a
    h.execute_action(open_fol3[0])
    reopen_body = h.issue_data(iss1)["comments"][-1]["body"]
    reopen_head = next(ln for ln in reopen_body.splitlines() if ln.startswith("1. 头："))
    assert "群：项目沟通群A" in reopen_head, reopen_head
    assert "当前游标：10042" in reopen_head, reopen_head


def scenario_req5_follow_2_high_priority_closure_rules(h: Harness) -> None:
    """REQ5-FOLLOW-2: follow(停) 绝不闭合高优待办，仅正式 plan/design/confirm(refs 引用) 或 void 或 close 闭合"""
    iss, b_fol = _open_follow_session(h, "REQ5-FOLLOW-2-高优待办闭合", "产品验收群")

    # Record 4 high-priority commitments on same page (testing plan, design --refs, void+replay, close)
    for idx, mid in enumerate(("hp_001", "hp_002", "hp_003", "hp_004"), start=1):
        res = h.record(
            "follow",
            iss,
            f'---\naction: 新承诺\ngroup: "产品验收群"\npriority: high\nmsg_id: "{mid}"\ncommitment: "高优事项{idx}"\n---\n高优事项 {idx}',
            cwd_role=b_fol["workdir"],
        )
        assert res.stdout.strip().endswith("\t新记"), res.stdout

    # Record a normal-priority commitment (must NOT appear in pending_high_priority_commitments)
    h.record(
        "follow",
        iss,
        '---\naction: 新承诺\ngroup: "产品验收群"\npriority: normal\nmsg_id: "np_001"\ncommitment: "普通同步"\n---\n普通承诺',
        cwd_role=b_fol["workdir"],
    )

    cur0 = json.loads(h.cli("follow", "cursor", "--issue", iss, "--json", cwd_role=ROLE_PARTNER).stdout)
    hp_items = cur0["pending_high_priority_commitments"]
    assert len(hp_items) == 4, cur0
    assert cur0["high_priority_bell_text"] and "4 条待负责人拍板的高优新承诺" in cur0["high_priority_bell_text"]
    key1, key2, key3, key4 = hp_items[0]["key"], hp_items[1]["key"], hp_items[2]["key"], hp_items[3]["key"]
    cid2 = hp_items[1]["comment_id"]
    assert isinstance(cid2, int) and cid2 > 0

    # B3 regression: void hp_002 while follow session is still active, then replay hp_002 from same page!
    h.cli("void", "--issue", iss, "--comment", str(cid2), "--reason", "群内误记作废", cwd_role=ROLE_PARTNER)
    pre_c_cnt = len(h.issue_data(iss)["comments"])
    replay_voided = h.record(
        "follow",
        iss,
        '---\naction: 新承诺\ngroup: "产品验收群"\npriority: high\nmsg_id: "hp_002"\ncommitment: "高优事项2"\n---\n同页重拉重放',
        cwd_role=b_fol["workdir"],
    )
    assert replay_voided.stdout.strip().endswith("\t已作废"), replay_voided.stdout
    assert len(h.issue_data(iss)["comments"]) == pre_c_cnt, "Replaying voided msg_id must NOT write a new comment"
    cur_after_void_replay = json.loads(h.cli("follow", "cursor", "--issue", iss, "--json", cwd_role=ROLE_PARTNER).stdout)
    assert [x["key"] for x in cur_after_void_replay["pending_high_priority_commitments"]] == [key1, key3, key4], cur_after_void_replay

    # 1) Partner stops follow (`follow(停)`) and scheduler ends follow session -> ALL 3 remaining high-priority items MUST stay open!
    h.record("follow", iss, '---\naction: 停\ngroup: "产品验收群"\n---\n先停跟', cwd_role=ROLE_PARTNER)
    h.drain_actions(iss)
    cur_after_stop = json.loads(h.cli("follow", "cursor", "--issue", iss, "--json", cwd_role=ROLE_PARTNER).stdout)
    assert cur_after_stop["active"] is False, cur_after_stop
    assert [x["key"] for x in cur_after_stop["pending_high_priority_commitments"]] == [key1, key3, key4], (
        f"follow(停) MUST NEVER close pending high-priority commitments: {cur_after_stop}"
    )

    # 2) Partner writes formal `plan` v2 WITHOUT referencing key1 -> still 3 pending
    h.record(
        "plan",
        iss,
        _plan_md(
            2,
            [("3.1", "实现导出")],
            gates={"进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
            confirm={"确认开工": "关"},
            follow_group="产品验收群",
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    cur_no_ref = json.loads(h.cli("follow", "cursor", "--issue", iss, "--json", cwd_role=ROLE_PARTNER).stdout)
    assert len(cur_no_ref["pending_high_priority_commitments"]) == 3, cur_no_ref

    # 3) Partner writes formal `plan` v3 WITH explicit `refs=[key1]` -> closes key1 ONLY!
    h.record(
        "plan",
        iss,
        _plan_md(
            3,
            [("3.1", "实现导出并吸纳高优事项1")],
            gates={"进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
            confirm={"确认开工": "关"},
            follow_group="产品验收群",
            retro=False,
        ),
        refs=[key1],
        cwd_role=ROLE_PARTNER,
    )
    cur_after_plan = json.loads(h.cli("follow", "cursor", "--issue", iss, "--json", cwd_role=ROLE_PARTNER).stdout)
    assert [x["key"] for x in cur_after_plan["pending_high_priority_commitments"]] == [key3, key4], cur_after_plan

    # 4) B4 regression: Partner updates design via normal `loop design --issue ... --file ... --refs key4` -> closes key4 in ONE design version!
    f_des_v2 = h.write_md("design_v2", FULL_DESIGN_MD + "\n<!-- absorb hp_004 -->\n")
    p_des_v2 = h.cli("design", "--issue", iss, "--file", str(f_des_v2), "--refs", key4, cwd_role=ROLE_PARTNER)
    assert json.loads(p_des_v2.stdout)["key"] == "design:v2"
    cur_after_design = json.loads(h.cli("follow", "cursor", "--issue", iss, "--json", cwd_role=ROLE_PARTNER).stdout)
    assert [x["key"] for x in cur_after_design["pending_high_priority_commitments"]] == [key3], cur_after_design
    assert cur_after_design["high_priority_bell_text"] and key3 in cur_after_design["high_priority_bell_text"]

    # 5) Formal `close` (暂停) closes remaining pending high-priority commitment key3
    h.cli("close", "--issue", iss, "--result", "暂停", "--reason", "暂缓推进", cwd_role=ROLE_PARTNER)
    cur_after_close = json.loads(h.cli("follow", "cursor", "--issue", iss, "--json", cwd_role=ROLE_PARTNER).stdout)
    assert cur_after_close["pending_high_priority_commitments"] == [], cur_after_close
    assert cur_after_close["high_priority_bell_text"] is None, cur_after_close


def scenario_req5_follow_3_reply_check_five_nos_and_zero_config(h: Harness) -> None:
    """REQ5-FOLLOW-3: 三场景回复预检、五不红线真拦截与只读放行、零个人配置可跑"""
    iss, b_fol = _open_follow_session(h, "门店盘点导出", "店务测试群")

    # 1) Three-scenario `loop follow check-reply` (both via Harness partner & directly inside real follow workdir)
    f_normal_ok = h.write_md(
        "reply_normal_ok",
        "【门店盘点导出】12月7日上午排查说明：历史版本仅按总部维度导出，本次需求按门店维度增加盘点导出。"
        "测试单号参考：\n```log\nORD-20261207-99\nstatus=OK\n```",
    )
    p_norm_ok = h.cli(
        "follow", "check-reply", "--issue", iss, "--file", str(f_normal_ok), "--scenario", "normal", "--json",
        cwd_role=ROLE_PARTNER,
    )
    assert json.loads(p_norm_ok.stdout)["ok"] is True
    p_norm_wd = _run_loop_in_workdir(
        h, b_fol["workdir"], "follow", "check-reply", "--issue", iss, "--file", str(f_normal_ok), "--scenario", "normal", "--json"
    )
    assert p_norm_wd.returncode == 0 and json.loads(p_norm_wd.stdout)["ok"] is True

    f_code_bad = h.write_md(
        "reply_code_bad",
        "【门店盘点导出】12月7日上午：详见源码：\n```python\ndef export_inventory(store_id):\n    return store_id\n```",
    )
    p_code_bad = h.cli(
        "follow", "check-reply", "--issue", iss, "--file", str(f_code_bad), "--scenario", "normal", "--json",
        cwd_role=ROLE_PARTNER,
        expect_ok=False,
    )
    assert json.loads(p_code_bad.stdout)["checks"]["no_large_source_code"] is False

    f_jargon_bad = h.write_md(
        "reply_jargon_bad",
        "【门店盘点导出】12月7日下午：阶段 3.1 已提交，见 brief:3.1#1。",
    )
    p_jargon_bad = h.cli(
        "follow", "check-reply", "--issue", iss, "--file", str(f_jargon_bad), "--scenario", "normal", "--json",
        cwd_role=ROLE_PARTNER,
        expect_ok=False,
    )
    assert json.loads(p_jargon_bad.stdout)["checks"]["no_internal_jargon"] is False

    f_nc_bad = h.write_md("reply_nc_bad", "【门店盘点导出】12月7日下午：好的我直接按新口径改。")
    p_nc_bad = h.cli(
        "follow", "check-reply", "--issue", iss, "--file", str(f_nc_bad), "--scenario", "need-confirm", "--json",
        cwd_role=ROLE_PARTNER,
        expect_ok=False,
    )
    assert json.loads(p_nc_bad.stdout)["checks"]["scenario_fallback"] is False

    f_nc_ok = h.write_md("reply_nc_ok", "【门店盘点导出】12月7日下午：收到，这件事需要负责人确认，确认后在群里回复。")
    p_nc_ok = h.cli(
        "follow", "check-reply", "--issue", iss, "--file", str(f_nc_ok), "--scenario", "need-confirm", "--json",
        cwd_role=ROLE_PARTNER,
    )
    assert json.loads(p_nc_ok.stdout)["ok"] is True

    f_dt_bad = h.write_md("reply_dt_bad", "【门店盘点导出】12月7日下午：发现代码 bug 我这就修。")
    p_dt_bad = h.cli(
        "follow", "check-reply", "--issue", iss, "--file", str(f_dt_bad), "--scenario", "defect-triage", "--json",
        cwd_role=ROLE_PARTNER,
        expect_ok=False,
    )
    assert json.loads(p_dt_bad.stdout)["checks"]["scenario_fallback"] is False

    f_dt_ok = h.write_md("reply_dt_ok", "【门店盘点导出】12月7日下午：已初步定位原因，待负责人确认处理方式后回复。")
    p_dt_ok = h.cli(
        "follow", "check-reply", "--issue", iss, "--file", str(f_dt_ok), "--scenario", "defect-triage", "--json",
        cwd_role=ROLE_PARTNER,
    )
    assert json.loads(p_dt_ok.stdout)["ok"] is True

    # 2) Real `loop guard` five-nos enforcement inside the follow workdir
    for allow_cmd in (
        "git log -n 5",
        "kubectl -n staging rollout status deploy/api",
        "kubectl config current-context",
        "kubectl auth can-i get pods -n staging",
        "helm get values api -n staging",
        "docker compose ps",
        'psql -d app -c "SELECT id, updated_at FROM orders LIMIT 5"',
        'psql -d app -c "COPY (SELECT 1) TO STDOUT WITH (FORMAT CSV)"',
        "redis-cli GET order:1",
        f"loop follow cursor --issue {iss} --json",
    ):
        g_ok = h.guard(allow_cmd, cwd_role=b_fol["workdir"])
        assert g_ok.returncode == 0, f"Follow guard unexpectedly blocked {allow_cmd!r}: {g_ok.stderr}"

    for block_cmd in (
        "kubectl -n prod delete pod api-1",
        "kubectl rollout restart deploy/api",
        "kubectl --profile=cpu get pods",
        "helm upgrade api ./chart -n prod",
        "helm --dependency-update=true template api ./chart",
        "docker exec -it api sh",
        'mysql -u ro -e "DELETE FROM orders WHERE id = 1"',
        "redis-cli FLUSHDB",
        "touch hacked.txt",
        f"loop record plan --issue {iss}",
    ):
        g_blk = h.guard(block_cmd, cwd_role=b_fol["workdir"])
        assert g_blk.returncode == 2, f"Follow guard failed to block {block_cmd!r}: rc={g_blk.returncode} out={g_blk.stdout}"

    # 3) Zero-personal-config isolated execution of `loop follow cursor` & `loop follow check-reply`
    with tempfile.TemporaryDirectory(prefix="loop_follow_zerocfg_") as ztmp:
        zpath = Path(ztmp)
        z_home = zpath / "empty-loop-home"
        z_home.mkdir()
        z_store = zpath / "forge.json"
        z_forge = FakeForge(z_store)
        z_forge.create_issue(repo=REPO, title="零配置跟进验证", body=FULL_DESIGN_MD, assignee="alice", labels=["loop"])
        z_cfg = zpath / "min-cfg.json"
        z_cfg.write_text(json.dumps({"owner": "alice", "repos": [REPO]}), encoding="utf-8")
        z_reply = zpath / "reply.md"
        z_reply.write_text("【零配置跟进验证】12月7日上午：收到，这件事需要负责人确认，确认后在群里回复。\n", encoding="utf-8")
        z_env = {
            **os.environ,
            "XXN_LOOP_HOME": str(z_home),
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        z_env.pop("LOOP_CONFIG", None)
        z_env.pop("LOOP_STORE", None)

        worker = h.cli_worker or get_shared_worker()
        p_zcur = worker.run(
            ["--store", str(z_store), "--config", str(z_cfg), "follow", "cursor", "--issue", f"{REPO}#1", "--json"],
            cwd=zpath,
            env=z_env,
        )
        assert p_zcur.returncode == 0, p_zcur.stderr
        assert json.loads(p_zcur.stdout)["pending_high_priority_commitments"] == []

        p_zchk = worker.run(
            ["--store", str(z_store), "--config", str(z_cfg), "follow", "check-reply", "--issue", f"{REPO}#1", "--file", str(z_reply), "--scenario", "need-confirm", "--json"],
            cwd=zpath,
            env=z_env,
        )
        assert p_zchk.returncode == 0, p_zchk.stderr
        assert json.loads(p_zchk.stdout)["ok"] is True


def scenario_req5_follow_4_interval_poll_and_send_upgrades(h: Harness) -> None:
    """REQ5-FOLLOW-4: 可配抓取间隔透传、0-Token 增量预筛 poll、tech-sync/--markdown/@人/绑定群核验引用回复"""
    iss = h.new_issue("REQ5-FOLLOW-4-联调升级", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(
            1,
            [("3.1", "接口联调")],
            gates={"进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
            confirm={"确认开工": "关"},
            follow_group="技术联调群",
            follow_interval_minutes=20,
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    h.record(
        "follow",
        iss,
        '---\naction: 开始\ngroup: "技术联调群"\ninterval_minutes: 5\n---\n开启高频联调跟进',
        cwd_role=ROLE_PARTNER,
    )
    out = h.next(iss)
    open_fol = [a for a in out["actions"] if a["type"] == "开会话" and a["unit"] == "跟进"]
    assert len(open_fol) == 1, out
    b_fol = h.execute_action(open_fol[0])

    # 1) Brief header & cursor propagate interval_minutes=5 (overriding plan=20)
    brief_head = next(ln for ln in h.issue_data(iss)["comments"][-1]["body"].splitlines() if ln.startswith("1. 头："))
    assert "拉取间隔：5分钟" in brief_head, brief_head
    cur_txt = h.cli("follow", "cursor", "--issue", iss, cwd_role=ROLE_PARTNER).stdout
    assert "间隔=5m" in cur_txt, cur_txt

    # Configure group alias + offline read/send stubs (zero real Feishu traffic)
    (h.loop_home / "group-aliases.yaml").write_text("aliases:\n  技术联调群: oc_tech_01\n", encoding="utf-8")
    read_stub = h.dir / "lark_read_stub.py"
    read_mode = h.dir / "lark_read_mode.txt"
    read_stub.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "req = json.loads(sys.stdin.read() or '{}')\n"
        "op = req.get('operation')\n"
        f"mode = Path({str(read_mode)!r}).read_text(encoding='utf-8').strip()\n"
        "if op == 'list_messages':\n"
        "    if mode == 'bot_only':\n"
        "        items = [{'message_id': 'om_b1', 'create_time': '1765094400000', 'msg_type': 'text', 'sender': {'id': 'cli_bot', 'sender_type': 'app'}, 'body': {'content': 'bot'}}]\n"
        "    else:\n"
        "        items = [\n"
        "            {'message_id': 'om_b1', 'create_time': '1765094400000', 'msg_type': 'text', 'sender': {'id': 'cli_bot', 'sender_type': 'app'}, 'body': {'content': 'bot'}},\n"
        "            {'message_id': 'om_h1', 'create_time': '1765094400000', 'msg_type': 'text', 'sender': {'id': 'ou_dev1', 'sender_type': 'user'}, 'body': {'content': '字段确认'}},\n"
        "        ]\n"
        "    print(json.dumps({'data': {'items': items}}))\n"
        "elif op == 'get_message':\n"
        "    mid = req.get('message_id')\n"
        "    cid = 'oc_tech_01' if mid == 'om_h1' else 'oc_foreign_99'\n"
        "    print(json.dumps({'data': {'items': [{'message_id': mid, 'chat_id': cid, 'deleted': False}]}}))\n",
        encoding="utf-8",
    )
    send_stub = h.dir / "lark_send_stub.py"
    send_capture = h.dir / "sent_payload.json"
    send_stub.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "payload = json.loads(sys.stdin.read())\n"
        f"Path({str(send_capture)!r}).write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')\n"
        "print(json.dumps({'message_id': 'om_reply_ok_1'}))\n",
        encoding="utf-8",
    )
    stub_env = {
        "XXN_LOOP_FOLLOW_LARK_READ_CMD": f'"{sys.executable}" "{read_stub}"',
        "XXN_LOOP_FOLLOW_TRANSPORT_CMD": f'"{sys.executable}" "{send_stub}"',
    }

    # 2) Pure-CLI 0-Token poll: bot-only page short-circuits with empty stdout and advances cache
    comments_before = len(h.issue_data(iss)["comments"])
    read_mode.write_text("bot_only", encoding="utf-8")
    p_empty = _run_loop_in_workdir(
        h, b_fol["workdir"], "follow", "poll", "--issue", iss, "--save-empty-cursor", "--quiet-if-empty", "--json",
        extra_env=stub_env,
    )
    assert p_empty.returncode == 0 and p_empty.stdout == "", (p_empty.returncode, p_empty.stdout, p_empty.stderr)
    assert len(h.issue_data(iss)["comments"]) == comments_before

    # Second poll: same-ms human message om_h1 after om_b1 is emitted
    read_mode.write_text("human_msg", encoding="utf-8")
    p_new = _run_loop_in_workdir(
        h, b_fol["workdir"], "follow", "poll", "--issue", iss, "--quiet-if-empty", "--json",
        extra_env=stub_env,
    )
    assert p_new.returncode == 0, p_new.stderr
    poll_data = json.loads(p_new.stdout)
    assert poll_data["has_new"] is True and [m["message_id"] for m in poll_data["messages"]] == ["om_h1"], poll_data
    assert poll_data["latest_cursor"] == "1765094400000:om_h1", poll_data

    # 3) tech-sync + --markdown SSRF rejection + valid @人 & same-group reply-in-thread send
    f_ssrf = h.write_md("reply_ssrf", "![x](https://evil.example/a.png)\n")
    p_ssrf = _run_loop_in_workdir(
        h, b_fol["workdir"], "follow", "check-reply", "--issue", iss, "--group", "技术联调群",
        "--file", str(f_ssrf), "--scenario", "tech-sync", "--markdown", "--json",
    )
    assert p_ssrf.returncode == 1 and json.loads(p_ssrf.stdout)["checks"]["safe_markdown_images"] is False

    f_sync = h.write_md("reply_sync", '**字段确认**：`store_code` 已对齐，<at user_id="ou_dev1">李四</at> 可直接联调。\n')
    p_chk = _run_loop_in_workdir(
        h, b_fol["workdir"], "follow", "check-reply", "--issue", iss, "--group", "技术联调群",
        "--file", str(f_sync), "--scenario", "tech-sync", "--markdown", "--reply-to", "om_h1", "--reply-in-thread", "--json",
    )
    assert p_chk.returncode == 0, p_chk.stderr
    sha_sync = json.loads(p_chk.stdout)["reply_sha256"]

    p_snd = _run_loop_in_workdir(
        h, b_fol["workdir"], "follow", "send", "--issue", iss, "--group", "技术联调群",
        "--file", str(f_sync), "--scenario", "tech-sync", "--expected-sha256", sha_sync,
        "--markdown", "--reply-to", "om_h1", "--reply-in-thread", "--json",
        extra_env=stub_env,
    )
    assert p_snd.returncode == 0, p_snd.stderr
    assert json.loads(p_snd.stdout)["msg_id"] == "om_reply_ok_1"
    captured = json.loads(send_capture.read_text(encoding="utf-8"))
    assert captured["format"] == "markdown" and captured["reply_to"] == "om_h1" and captured["reply_in_thread"] is True
    assert len(captured["idempotency_key"]) <= 50
    assert len(h.issue_data(iss)["comments"]) == comments_before

    # 4) Cross-group reply-to om_foreign_1 rejected Stage A rc=1 with zero send
    p_chk_x = _run_loop_in_workdir(
        h, b_fol["workdir"], "follow", "check-reply", "--issue", iss, "--group", "技术联调群",
        "--file", str(f_sync), "--scenario", "tech-sync", "--markdown", "--reply-to", "om_foreign_1", "--json",
    )
    assert p_chk_x.returncode == 0, p_chk_x.stderr
    p_snd_x = _run_loop_in_workdir(
        h, b_fol["workdir"], "follow", "send", "--issue", iss, "--group", "技术联调群",
        "--file", str(f_sync), "--scenario", "tech-sync", "--expected-sha256", json.loads(p_chk_x.stdout)["reply_sha256"],
        "--markdown", "--reply-to", "om_foreign_1", "--json",
        extra_env=stub_env,
    )
    assert p_snd_x.returncode == 1 and "不一致" in p_snd_x.stderr

    # 5) Guard blocks XXN_LOOP_FOLLOW_LARK_READ_CMD override in Loop home
    g_blk = h.guard(f"XXN_LOOP_FOLLOW_LARK_READ_CMD=/tmp/evil.sh loop follow poll --issue {iss}", cwd_role=b_fol["workdir"])
    assert g_blk.returncode == 2, (g_blk.returncode, g_blk.stdout, g_blk.stderr)


def scenario_req5_follow_5_controlled_fetch_media_and_guard_matrix(h: Harness) -> None:
    """REQ5-FOLLOW-5: 受控看图成功与幂等缓存命中、跨群/非图/超大小/符号链接拒绝与真实 loop guard 矩阵"""
    iss, b_fol = _open_follow_session(h, "REQ5-FOLLOW-5-受控看图", "排查截图群")
    (h.loop_home / "group-aliases.yaml").write_text("aliases:\n  排查截图群: oc_media_01\n", encoding="utf-8")

    dl_counter = h.dir / "media_dl_count.txt"
    dl_counter.write_text("0", encoding="utf-8")
    media_stub = h.dir / "lark_media_stub.py"
    media_stub.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "req = json.loads(sys.stdin.read() or '{}')\n"
        "op = req.get('operation')\n"
        "mid = req.get('message_id')\n"
        "fk = req.get('file_key')\n"
        "if op == 'get_message':\n"
        "    if mid == 'om_foreign_1':\n"
        "        item = {'message_id': mid, 'chat_id': 'oc_other_99', 'deleted': False, 'msg_type': 'image', 'body': {'content': json.dumps({'image_key': 'img_png_1'})}}\n"
        "    elif mid == 'om_svg_1':\n"
        "        item = {'message_id': mid, 'chat_id': 'oc_media_01', 'deleted': False, 'msg_type': 'image', 'body': {'content': json.dumps({'image_key': 'img_svg_1'})}}\n"
        "    else:\n"
        "        post_body = {'zh_cn': {'title': '截图', 'content': [[{'tag': 'img', 'image_key': 'img_png_1'}]]}}\n"
        "        item = {'message_id': mid, 'chat_id': 'oc_media_01', 'deleted': False, 'msg_type': 'post', 'body': {'content': json.dumps(post_body)}}\n"
        "    print(json.dumps({'data': {'items': [item]}}))\n"
        "elif op == 'download_resource':\n"
        f"    cnt_path = Path({str(dl_counter)!r})\n"
        "    cnt_path.write_text(str(int(cnt_path.read_text(encoding='utf-8')) + 1), encoding='utf-8')\n"
        "    out_p = Path(req['output_path'])\n"
        "    if fk == 'img_svg_1':\n"
        "        out_p.write_bytes(b'<svg xmlns=\"http://www.w3.org/2000/svg\"><script>alert(1)</script></svg>')\n"
        "    else:\n"
        "        out_p.write_bytes(b'\\x89PNG\\r\\n\\x1a\\n' + b'\\x00\\x00\\x00\\rIHDR' + b'\\x00' * 24)\n"
        "    print(json.dumps({'ok': True, 'data': {'saved_path': req['output']}}))\n",
        encoding="utf-8",
    )
    stub_env = {"XXN_LOOP_FOLLOW_LARK_READ_CMD": f'"{sys.executable}" "{media_stub}"'}

    # 1) Controlled fetch-media succeeds (post embedded PNG) with zero Git comments
    pre_comments = len(h.issue_data(iss)["comments"])
    p_ok = h.cli(
        "follow", "fetch-media", "--issue", iss, "--message-id", "om_post_img", "--file-key", "img_png_1", "--json",
        cwd_role=b_fol["workdir"], env_extra=stub_env,
    )
    res1 = json.loads(p_ok.stdout)
    assert res1["ok"] is True and res1["ext"] == "png" and res1["mime_type"] == "image/png" and res1["cached"] is False, res1
    assert Path(res1["cache_path"]).is_file()
    assert dl_counter.read_text(encoding="utf-8").strip() == "1"
    assert len(h.issue_data(iss)["comments"]) == pre_comments

    # 2) Second call hits idempotent cache (cached=True, zero additional downloads)
    p_hit = h.cli(
        "follow", "fetch-media", "--issue", iss, "--message-id", "om_post_img", "--file-key", "img_png_1", "--json",
        cwd_role=b_fol["workdir"], env_extra=stub_env,
    )
    res2 = json.loads(p_hit.stdout)
    assert res2["cached"] is True and res2["cache_path"] == res1["cache_path"] and res2["sha256"] == res1["sha256"], res2
    assert dl_counter.read_text(encoding="utf-8").strip() == "1"

    # 3) Oversize (--max-bytes), cross-group, and non-image SVG rejected rc=1 with zero staging residue
    p_big = h.cli(
        "follow", "fetch-media", "--issue", iss, "--message-id", "om_post_img", "--file-key", "img_png_1",
        "--max-bytes", "8", "--json", cwd_role=b_fol["workdir"], env_extra=stub_env, expect_ok=False,
    )
    assert p_big.returncode == 1

    p_cross = h.cli(
        "follow", "fetch-media", "--issue", iss, "--message-id", "om_foreign_1", "--file-key", "img_png_1", "--json",
        cwd_role=b_fol["workdir"], env_extra=stub_env, expect_ok=False,
    )
    assert p_cross.returncode == 1 and "不一致" in p_cross.stderr

    p_svg = h.cli(
        "follow", "fetch-media", "--issue", iss, "--message-id", "om_svg_1", "--file-key", "img_svg_1", "--json",
        cwd_role=b_fol["workdir"], env_extra=stub_env, expect_ok=False,
    )
    assert p_svg.returncode == 1 and "魔数" in p_svg.stderr
    staging_root = h.loop_home / "cache" / "follow-media" / ".staging"
    assert not staging_root.exists() or list(staging_root.iterdir()) == []

    # 4) Symlink ancestor cache check (skip only if OS refuses symlink creation)
    sym_dir = h.dir / "evil_sym_target"
    sym_dir.mkdir()
    sym_home = h.dir / "sym-loop-home"
    try:
        os.symlink(sym_dir, sym_home)
        can_sym = True
    except OSError:
        can_sym = False
    if can_sym:
        p_sym = h.cli(
            "follow", "fetch-media", "--issue", iss, "--message-id", "om_post_img", "--file-key", "img_png_1", "--json",
            real_cwd=h.outside_dir, env_extra={**stub_env, "XXN_LOOP_HOME": str(sym_home)}, expect_ok=False,
        )
        assert p_sym.returncode == 1 and "符号链接" in p_sym.stderr

    # 5) Real `loop guard` matrix: fetch-media allowed for 跟进/搭档, blocked rc=2 for 阶段;
    #    direct lark-cli download / --output / env override blocked rc=2 for 跟进!
    stage_wd = h.loop_home / "work" / f"{REPO.replace('/', '+')}-1" / "3.1#1" / REPO.replace("/", "+")
    stage_wd.mkdir(parents=True, exist_ok=True)
    assert h.guard(f"loop follow fetch-media --issue {iss} --message-id om_1 --file-key img_1 --json", cwd_role=b_fol["workdir"]).returncode == 0
    assert h.guard(f"loop follow fetch-media --issue {iss} --message-id om_1 --file-key img_1 --json", cwd_role=ROLE_PARTNER).returncode == 0
    assert h.guard(f"loop follow fetch-media --issue {iss} --message-id om_1 --file-key img_1 --json", real_cwd=stage_wd).returncode == 2
    for blk_cmd in (
        "lark-cli im +messages-resources-download --as bot --message-id om_1 --file-key img_1 --type image --output payload.bin",
        "lark-cli im +chat-messages-list --chat-id oc_1 --output /tmp/out.json",
        f"XXN_LOOP_FOLLOW_LARK_READ_CMD=/tmp/evil.sh loop follow fetch-media --issue {iss} --message-id om_1 --file-key img_1",
    ):
        assert h.guard(blk_cmd, cwd_role=b_fol["workdir"]).returncode == 2, blk_cmd


REQ5_FOLLOW_SCENARIOS: list[tuple[str, str, Any]] = [
    (
        "REQ5-FOLLOW-1",
        "REQ5-FOLLOW-1: (issue, group) 游标隔离、同页多高优 msg_id 防重不推游标、摘要推页尾游标、纯闲聊零写 Git 与简报头注入",
        scenario_req5_follow_1_cursor_isolation_dedup_and_chatter_cache,
    ),
    (
        "REQ5-FOLLOW-2",
        "REQ5-FOLLOW-2: follow(停) 绝不闭合高优待办、原样 <url>\\t<status> 输出、门铃文本与 refs/void/close 闭合",
        scenario_req5_follow_2_high_priority_closure_rules,
    ),
    (
        "REQ5-FOLLOW-3",
        "REQ5-FOLLOW-3: 三场景回复格式预检、五不红线真拦截与只读放行及零个人配置可跑",
        scenario_req5_follow_3_reply_check_five_nos_and_zero_config,
    ),
    (
        "REQ5-FOLLOW-4",
        "REQ5-FOLLOW-4: 可配抓取间隔透传、0-Token 增量预筛 poll、tech-sync/--markdown/@人/绑定群核验引用回复",
        scenario_req5_follow_4_interval_poll_and_send_upgrades,
    ),
    (
        "REQ5-FOLLOW-5",
        "REQ5-FOLLOW-5: 受控看图 fetch-media、幂等缓存命中、跨群/非图/超大小/符号链接拒绝与真实 loop guard 矩阵",
        scenario_req5_follow_5_controlled_fetch_media_and_guard_matrix,
    ),
]
