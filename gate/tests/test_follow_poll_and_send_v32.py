"""Unit & contract tests for Follow PR-1 (Issue #97 Phase 1):
- Configurable fetch interval (`follow(开始).interval_minutes` > `plan.follow_interval_minutes` > `15`) & brief header
- Pure-CLI 0-Token incremental pre-filter (`loop follow poll`)
- Send expression upgrades (`tech-sync`, `--markdown` SSRF/local image guard, `<at user_id="ou_xxx">`,
  8-tuple tickets, `--reply-to` + `--reply-in-thread` with authoritative chat ownership & recall verification)
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import follow as follow_mod  # noqa: E402
from xxn_lite_loop import follow_lark, follow_reply, follow_send, follow_state, loop as loop_mod  # noqa: E402
from xxn_lite_loop.action_recheck import fold_issue_for_command  # noqa: E402
from xxn_lite_loop.design_validate import ValidationError  # noqa: E402
from xxn_lite_loop.engine import fold_issue, render_brief_body  # noqa: E402
from xxn_lite_loop.forge import ForgeNetworkError  # noqa: E402
from xxn_lite_loop.record_validate import validate_record  # noqa: E402
from xxn_lite_loop.schema import render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore, file_lock  # noqa: E402


def _make_plan_record(version: int = 1, *, follow_group: str = "联调群", follow_interval_minutes: Any = None) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "v": 1,
        "kind": "plan",
        "key": f"plan:v{version}",
        "by": "搭档",
        "stage": "",
        "refs": [],
        "at": "2026-12-09T10:00:00Z",
        "version": version,
        "stages": [
            {"id": "3.1", "name": "实现", "task": "编码", "done_when": ["通过测试"]},
        ],
        "gates": {"进入阶段交付": "自动"},
        "follow_group": follow_group,
    }
    if follow_interval_minutes is not None:
        rec["follow_interval_minutes"] = follow_interval_minutes
    return rec


def _make_follow_record(
    action: str,
    *,
    key: str,
    group: str = "联调群",
    by: str = "搭档",
    interval_minutes: Any = None,
    cursor: str | None = None,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "v": 1,
        "kind": "follow",
        "key": key,
        "by": by,
        "stage": "跟进" if by == "跟进" else "",
        "refs": [],
        "at": "2026-12-09T10:05:00Z",
        "action": action,
        "group": group,
    }
    if interval_minutes is not None:
        rec["interval_minutes"] = interval_minutes
    if cursor is not None:
        rec["cursor"] = cursor
    return rec


class TestFollowIntervalConfigAndBriefHeader(unittest.TestCase):
    def test_interval_validation_boundaries_and_action_restriction(self) -> None:
        for ok_val in (1, 15, 120):
            validate_record(_make_plan_record(follow_interval_minutes=ok_val))
            validate_record(_make_follow_record("开始", key="follow:开始:1", interval_minutes=ok_val))

        for bad_val in (0, -5, 121, True, False, "15", 15.5):
            with self.assertRaises(ValidationError, msg=f"plan bad interval {bad_val!r}"):
                validate_record(_make_plan_record(follow_interval_minutes=bad_val))
            with self.assertRaises(ValidationError, msg=f"follow bad interval {bad_val!r}"):
                validate_record(_make_follow_record("开始", key="follow:开始:1", interval_minutes=bad_val))

        for bad_action, by in (("停", "搭档"), ("摘要", "跟进"), ("新承诺", "跟进")):
            with self.assertRaises(ValidationError, msg=f"interval disallowed for action={bad_action}"):
                validate_record(_make_follow_record(bad_action, key=f"follow:{bad_action}:1", by=by, interval_minutes=10))

    def test_interval_priority_fallback_and_brief_header_injection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / ".xxn-loop"
            home.mkdir()
            forge = FakeForge(root / "forge.json")
            forge.create_issue(repo="o/r", title="门店盘点导出", body="# 需求说明\n内容\n# 设计\n内容\n# 测试期望\n内容\n", assignee="alice", labels=["loop"])

            # 1) Default 15 when neither plan nor follow(开始) specifies interval
            forge.add_comment("o/r#1", "alice", render_record_comment("门店盘点导出", _make_plan_record(1), ""))
            folded0 = fold_issue(forge.get_issue("o/r#1"), "alice")
            st0 = follow_mod.compute_follow_cursor_state(folded0, loop_home=home)
            self.assertEqual(st0["interval_minutes"], 15)
            self.assertEqual(st0["interval_source"], "default")

            # 2) plan.follow_interval_minutes = 30 -> source="plan"
            forge.add_comment("o/r#1", "alice", render_record_comment("门店盘点导出", _make_plan_record(2, follow_interval_minutes=30), ""))
            folded1 = fold_issue(forge.get_issue("o/r#1"), "alice")
            st1 = follow_mod.compute_follow_cursor_state(folded1, loop_home=home)
            self.assertEqual(st1["interval_minutes"], 30)
            self.assertEqual(st1["interval_source"], "plan")

            # 3) Latest follow(开始).interval_minutes = 5 overrides plan
            forge.add_comment("o/r#1", "alice", render_record_comment("门店盘点导出", _make_follow_record("开始", key="follow:开始:1", interval_minutes=5), ""))
            folded2 = fold_issue(forge.get_issue("o/r#1"), "alice")
            st2 = follow_mod.compute_follow_cursor_state(folded2, loop_home=home)
            self.assertEqual(st2["interval_minutes"], 5)
            self.assertEqual(st2["interval_source"], "follow_start")

            # Backward-compatible 2-tuple + new 3-tuple metadata + brief header injection
            grp2, cur2 = follow_mod.resolve_follow_brief_context(folded2, loop_home=home)
            self.assertEqual((grp2, cur2), ("联调群", None))
            self.assertEqual(follow_mod.resolve_follow_brief_metadata(folded2, loop_home=home), ("联调群", None, 5))
            _, brief_body, _ = render_brief_body(folded2, "跟进", "跟进", 1, [], loop_home=str(home))
            first_line = next(ln for ln in brief_body.splitlines() if ln.startswith("1. 头："))
            self.assertIn("| 拉取间隔：5分钟", first_line)

            # 4) Stop then reopen follow(开始) WITHOUT interval_minutes -> does NOT inherit old 5, falls back to plan (30)!
            forge.add_comment("o/r#1", "alice", render_record_comment("门店盘点导出", _make_follow_record("停", key="follow:停:2"), ""))
            forge.add_comment("o/r#1", "alice", render_record_comment("门店盘点导出", _make_follow_record("开始", key="follow:开始:3"), ""))
            folded3 = fold_issue(forge.get_issue("o/r#1"), "alice")
            st3 = follow_mod.compute_follow_cursor_state(folded3, loop_home=home)
            self.assertEqual(st3["interval_minutes"], 30)
            self.assertEqual(st3["interval_source"], "plan")


class TestFollowPollPreFilter(unittest.TestCase):
    def test_pure_filter_skips_bot_system_deleted_and_handles_same_ms_watermark(self) -> None:
        raw = [
            {"message_id": "om_001", "create_time": "1765094400000", "msg_type": "text", "sender": {"id": "ou_u1", "sender_type": "user"}, "body": {"content": "old"}},
            {"message_id": "om_002", "create_time": "1765094400000", "msg_type": "text", "sender": {"id": "ou_u2", "sender_type": "user"}, "body": {"content": "same-ms-new"}},
            {"message_id": "om_003", "create_time": "1765094401000", "msg_type": "text", "deleted": True, "sender": {"id": "ou_u2", "sender_type": "user"}, "body": {"content": "recalled"}},
            {"message_id": "om_004", "create_time": "1765094402000", "msg_type": "system", "sender": {"id": "ou_sys", "sender_type": "user"}, "body": {"content": "sys"}},
            {"message_id": "om_005", "create_time": "1765094403000", "msg_type": "text", "sender": {"id": "cli_a123", "sender_type": "app"}, "body": {"content": "bot1"}},
            {"message_id": "om_006", "create_time": "1765094404000", "msg_type": "text", "sender": {"id": "ou_x", "type": "bot"}, "body": {"content": "bot2"}},
            {"message_id": "om_007", "create_time": "1765094405000", "msg_type": "text", "is_bot": True, "sender": {"id": "ou_y", "sender_type": "user"}, "body": {"content": "bot3"}},
            {"message_id": "om_008", "create_time": "1765094406000", "msg_type": "text", "sender": {"id": "ou_z", "open_bot_id": "ob_1"}, "body": {"content": "bot4"}},
            {"message_id": "om_009", "create_time": "1765094407000", "msg_type": "text", "sender": {"id": "ou_u3", "sender_type": "user"}, "body": {"content": "human2"}},
        ]
        res = follow_lark.filter_follow_poll_messages(raw, effective_cursor="1765094400000:om_001")
        self.assertTrue(res["has_new"])
        self.assertEqual([m["message_id"] for m in res["messages"]], ["om_002", "om_009"])
        self.assertEqual(res["latest_cursor"], "1765094407000:om_009")
        self.assertTrue(res["cursor_advanced"])
        self.assertEqual(res["skipped"], {"deleted": 1, "system": 1, "bot": 4, "before_cursor": 1})

        # Legacy cursor formats (seconds, ISO 8601, pure om_xxx)
        self.assertEqual(follow_lark.parse_follow_cursor("1765094400").time_ms, 1765094400000)
        self.assertEqual(follow_lark.parse_follow_cursor("2026-12-07T08:00:00Z").time_ms, 1796630400000)
        self.assertEqual(follow_lark.parse_follow_cursor("om_001").message_id, "om_001")

    def test_agent_flags_and_mixed_page(self):
        flags = [{"is_agent": v} for v in (True, False, "true", "false", 1, 0, None)]
        flags.extend([{}, {"is_agent": False, "sender": {"is_agent": True}},
                      {"sender": {"is_agent": False}}, {"is_agent": False, "is_bot": True}])
        page = [{"message_id": f"om_{i}", "create_time": "1765094401000",
                 "sender_id": "ou_human", "sender_type": "user", **flag} for i, flag in enumerate(flags)]
        result = follow_lark.filter_follow_poll_messages(page)
        self.assertEqual(result["skipped"]["bot"], 3)
        self.assertEqual([m["message_id"] for m in result["messages"]], [f"om_{i}" for i in (*range(1, 8), 9)])
        self.assertEqual([m.get("is_agent", "-") for m in result["messages"]], [False, *(["-"] * 6), False])
        self.assertEqual(result["latest_cursor"], "1765094401000:om_10")
        self.assertFalse(follow_lark.filter_follow_poll_messages([page[0], page[8]])["has_new"])

    def test_poll_cli_quiet_empty_save_cursor_i5_isolation_and_rc3_network_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / ".xxn-loop"
            partner_dir = home / "roles" / "搭档"
            stage_dir = home / "work" / "o+r-1" / "3.1#1" / "o+r"
            follow_dir = home / "work" / "o+r-1" / "跟进#1" / "o+r"
            for d in (partner_dir, stage_dir, follow_dir):
                d.mkdir(parents=True)
            (home / follow_state.GROUP_ALIASES_FILENAME).write_text("aliases:\n  联调群: oc_bound_01\n", encoding="utf-8")

            store_path = root / "forge.json"
            cfg_path = root / "cfg.json"
            cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["o/r"]}), encoding="utf-8")
            forge = FakeForge(store_path)
            wl_seed = JsonlWriteLogStore(path=home / "write-log.jsonl")
            forge.create_issue(repo="o/r", title="门店盘点导出", body="body", assignee="alice", labels=["loop"])
            intake_rec = {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-09T09:59:00Z", "owner": "alice", "source": "用户", "repos": ["o/r"],
                "brought": {"需求说明": "body", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            }
            plan_rec = _make_plan_record(1, follow_interval_minutes=10)
            follow_rec = _make_follow_record("开始", key="follow:开始:1", interval_minutes=5)
            brief_rec = {
                "v": 1, "kind": "brief", "key": "brief:跟进#1", "by": "调度", "stage": "跟进", "attempt": 1,
                "refs": [], "at": "2026-12-09T10:06:00Z", "title": "跟进", "session": "跟进",
                "done_when": ["跟进"], "workdir": str(follow_dir),
            }
            for rec_item in (intake_rec, plan_rec, follow_rec, brief_rec):
                c_item = forge.add_comment("o/r#1", "alice", render_record_comment("门店盘点导出", rec_item, ""))
                wl_seed.append("o/r#1", c_item, rec_item)

            stub_script = root / "read_stub.py"
            stub_resp_file = root / "stub_resp.json"
            stub_rc_file = root / "stub_rc.txt"
            stub_script.write_text(
                "import json, sys\n"
                "from pathlib import Path\n"
                "req = json.loads(sys.stdin.read() or '{}')\n"
                f"rc = int(Path({str(stub_rc_file)!r}).read_text(encoding='utf-8').strip())\n"
                "if rc != 0:\n"
                "    sys.stderr.write('simulated lark network failure\\n')\n"
                "    raise SystemExit(rc)\n"
                f"print(Path({str(stub_resp_file)!r}).read_text(encoding='utf-8'))\n",
                encoding="utf-8",
            )
            stub_rc_file.write_text("0", encoding="utf-8")
            read_cmd = f'"{sys.executable}" "{stub_script}"'

            def _run_cli(argv: list[str], *, cwd: Path, with_read_env: bool = True) -> tuple[int, str, str]:
                out_buf, err_buf = io.StringIO(), io.StringIO()
                env_patch: dict[str, str] = {"XXN_LOOP_HOME": str(home)}
                if with_read_env:
                    env_patch[follow_lark.FOLLOW_LARK_READ_CMD_ENV] = read_cmd
                prev = os.getcwd()
                try:
                    os.chdir(cwd)
                    with mock.patch.dict(os.environ, env_patch, clear=False):
                        if not with_read_env:
                            os.environ.pop(follow_lark.FOLLOW_LARK_READ_CMD_ENV, None)
                        os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                        with redirect_stdout(out_buf), redirect_stderr(err_buf):
                            rc = loop_mod.main(["--store", str(store_path), "--config", str(cfg_path), *argv])
                finally:
                    os.chdir(prev)
                return rc, out_buf.getvalue(), err_buf.getvalue()

            # 1) FakeForge without read stub MUST fail Stage A rc=1 (never fallback to real lark-cli)
            rc_nostub, _, err_nostub = _run_cli(["follow", "poll", "--issue", "o/r#1", "--json"], cwd=follow_dir, with_read_env=False)
            self.assertEqual(rc_nostub, 1)
            self.assertIn(follow_lark.FOLLOW_LARK_READ_CMD_ENV, err_nostub)

            # 2) Invalid --limit -> Stage A rc=1
            rc_lim, _, _ = _run_cli(["follow", "poll", "--issue", "o/r#1", "--limit", "51"], cwd=follow_dir)
            self.assertEqual(rc_lim, 1)

            # 3) Stage role denied --save-empty-cursor (I5)
            stub_resp_file.write_text(json.dumps({"data": {"items": []}}), encoding="utf-8")
            rc_i5, _, err_i5 = _run_cli(["follow", "poll", "--issue", "o/r#1", "--save-empty-cursor"], cwd=stage_dir)
            self.assertEqual(rc_i5, 1)
            self.assertIn("阶段会话禁止执行", err_i5)

            # 4) Bot-only page + --quiet-if-empty + --save-empty-cursor -> empty stdout, rc=0, cache advances, 0 Git comments
            comments_before = len(FakeForge(store_path).get_issue("o/r#1")["comments"])
            stub_resp_file.write_text(
                json.dumps({
                    "data": {
                        "items": [
                            {"message_id": "om_bot_1", "create_time": "1765094401000", "msg_type": "text", "sender": {"id": "ou_agent", "sender_type": "user", "is_agent": True}, "body": {"content": "hi"}},
                        ]
                    }
                }),
                encoding="utf-8",
            )
            rc_q, out_q, err_q = _run_cli(
                ["follow", "poll", "--issue", "o/r#1", "--save-empty-cursor", "--quiet-if-empty", "--json"],
                cwd=follow_dir,
            )
            self.assertEqual(rc_q, 0, err_q)
            self.assertEqual(out_q, "")
            self.assertEqual(len(FakeForge(store_path).get_issue("o/r#1")["comments"]), comments_before)

            # Confirm cursor advanced in local poll cache and text output shows interval=5m
            rc_cur, out_cur, _ = _run_cli(["follow", "cursor", "--issue", "o/r#1"], cwd=partner_dir)
            self.assertEqual(rc_cur, 0)
            self.assertIn("effective_cursor=1765094401000:om_bot_1", out_cur)
            self.assertIn("| 间隔=5m", out_cur)

            # 5) lark-cli network error (exit code 4) -> rc=3 retryable, zero writes
            stub_rc_file.write_text("4", encoding="utf-8")
            rc_net, out_net, err_net = _run_cli(["follow", "poll", "--issue", "o/r#1", "--json"], cwd=follow_dir)
            self.assertEqual(rc_net, 3)
            self.assertEqual(out_net, "")
            self.assertIn("网络异常", err_net)

            # 6) Real forge mode forbids XXN_LOOP_FOLLOW_LARK_READ_CMD even when empty string
            with mock.patch.dict(os.environ, {follow_lark.FOLLOW_LARK_READ_CMD_ENV: ""}, clear=False):
                with self.assertRaises(ValidationError) as ctx_real:
                    follow_lark.run_lark_readonly("list_messages", {}, ["auth", "status"], is_simulated=False)
                self.assertIn(follow_lark.FOLLOW_LARK_READ_CMD_ENV, str(ctx_real.exception))


class TestFollowSendExpressionUpgrades(unittest.TestCase):
    def test_reply_validation_tech_sync_markdown_ssrf_and_mentions(self) -> None:
        # 1) tech-sync exempts title prefix and date/meridiem, keeps code/jargon/non-empty guards
        ok_ts = follow_reply.check_follow_reply(
            '字段 `store_code` 已在测试环境对齐，<at user_id="ou_dev1">张三</at> 麻烦复测。',
            issue_title="门店盘点导出",
            scenario="tech-sync",
            markdown=True,
        )
        self.assertTrue(ok_ts["ok"], ok_ts)

        empty_ts = follow_reply.check_follow_reply("   ", issue_title="门店盘点导出", scenario="tech-sync")
        self.assertFalse(empty_ts["ok"])
        self.assertFalse(empty_ts["checks"]["non_empty"])

        code_ts = follow_reply.check_follow_reply(
            "```python\ndef foo():\n    return 1\n```",
            issue_title="门店盘点导出",
            scenario="tech-sync",
        )
        self.assertFalse(code_ts["ok"])
        self.assertFalse(code_ts["checks"]["no_large_source_code"])

        jargon_ts = follow_reply.check_follow_reply(
            "阶段 3.1 已推到 loopwork/demo，见 brief:3.1#1",
            issue_title="门店盘点导出",
            scenario="tech-sync",
        )
        self.assertFalse(jargon_ts["ok"])
        self.assertFalse(jargon_ts["checks"]["no_internal_jargon"])

        # 2) --markdown image SSRF / local path guard (regular links & Feishu img_ keys allowed)
        md_ok = follow_reply.check_follow_reply(
            "- **进展**：字段 `order_no` 已对齐\n- 文档：[方案说明](https://example.feishu.cn/docx/abc123)\n- 已上传图：![图](img_v3_001)",
            issue_title="门店盘点导出",
            scenario="tech-sync",
            markdown=True,
        )
        self.assertTrue(md_ok["ok"], md_ok)

        for bad_img in (
            "![remote](https://evil.example/a.png)",
            "![remote](http://169.254.169.254/latest/meta-data/)",
            "![proto](//evil.example/a.png)",
            "![local](./secret.png)",
            "![local](/etc/passwd)",
            "![ref][r1]\n\n[r1]: https://evil.example/a.png",
            '<img src="https://evil.example/a.png">',
        ):
            rep_img = follow_reply.check_follow_reply(
                f"联调说明：\n{bad_img}",
                issue_title="门店盘点导出",
                scenario="tech-sync",
                markdown=True,
            )
            self.assertFalse(rep_img["ok"], f"Expected markdown image rejection for {bad_img!r}")
            self.assertFalse(rep_img["checks"]["safe_markdown_images"], rep_img)

        # 3) Mentions validation: allow ou_xxx, forbid @all and malformed tags
        for bad_at in (
            '<at user_id="all">所有人</at> 请看下',
            '<at user_id="cli_bot1">机器人</at> 请看下',
            '<at user_id="ou_abc">未闭合',
            "孤立闭合</at>",
        ):
            rep_at = follow_reply.check_follow_reply(bad_at, issue_title="门店盘点导出", scenario="tech-sync")
            self.assertFalse(rep_at["ok"], f"Expected mention rejection for {bad_at!r}")
            self.assertFalse(rep_at["checks"]["valid_mentions"], rep_at)

        # 4) need-confirm & defect-triage allow leading valid <at user_id="ou_xxx"> before fallback phrase
        nc_at_ok = follow_reply.check_follow_reply(
            '【门店盘点导出】12月9日下午 <at user_id="ou_owner1">王经理</at> 收到，这件事需要负责人确认，确认后在群里回复。',
            issue_title="门店盘点导出",
            scenario="need-confirm",
        )
        self.assertTrue(nc_at_ok["ok"], nc_at_ok)

        dt_at_ok = follow_reply.check_follow_reply(
            '【门店盘点导出】<at user_id="ou_qa1">测试同学</at> 12月9日下午：已初步定位原因，待负责人确认处理方式后回复。',
            issue_title="门店盘点导出",
            scenario="defect-triage",
        )
        self.assertTrue(dt_at_ok["ok"], dt_at_ok)

        nc_extra_bad = follow_reply.check_follow_reply(
            '【门店盘点导出】12月9日下午 <at user_id="ou_owner1">王经理</at> 收到，这件事需要负责人确认，确认后在群里回复。明天就能上！',
            issue_title="门店盘点导出",
            scenario="need-confirm",
        )
        self.assertFalse(nc_extra_bad["ok"])
        self.assertFalse(nc_extra_bad["checks"]["scenario_fallback"])

    def test_dry_run_reply_to_chat_verification_and_idempotency_key_binding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / ".xxn-loop"
            follow_dir = home / "work" / "o+r-1" / "跟进#1" / "o+r"
            follow_dir.mkdir(parents=True)
            (home / follow_state.GROUP_ALIASES_FILENAME).write_text("aliases:\n  联调群: oc_bound_01\n", encoding="utf-8")

            forge = FakeForge(root / "forge.json")
            wl_send = JsonlWriteLogStore(path=home / "write-log.jsonl")
            forge.create_issue(repo="o/r", title="门店盘点导出", body="body", assignee="alice", labels=["loop"])
            intake_rec = {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-09T10:00:00Z", "owner": "alice", "source": "用户", "repos": ["o/r"],
                "brought": {"需求说明": "body", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            }
            plan_rec = _make_plan_record(1)
            follow_rec = _make_follow_record("开始", key="follow:开始:1")
            brief_rec = {
                "v": 1, "kind": "brief", "key": "brief:跟进#1", "by": "调度", "stage": "跟进", "attempt": 1,
                "refs": [], "at": "2026-12-09T10:06:00Z", "title": "跟进", "session": "跟进",
                "done_when": ["跟进"], "workdir": str(follow_dir),
            }
            for rec_item in (intake_rec, plan_rec, follow_rec, brief_rec):
                c_item = forge.add_comment("o/r#1", "alice", render_record_comment("门店盘点导出", rec_item, ""))
                wl_send.append("o/r#1", c_item, rec_item)
            issue = forge.get_issue("o/r#1")
            config = {"owner": "alice", "repos": ["o/r"]}

            reply_file = root / "reply.md"
            reply_file.write_text('**联调进展**：已确认字段 `sku_id`，<at user_id="ou_u1">张三</at> 请复核。\n', encoding="utf-8")
            ok_read = lambda _p: {"data": {"items": [{"message_id": "om_target_1", "chat_id": "oc_bound_01", "deleted": False}]}}

            prev_cwd = os.getcwd()
            try:
                os.chdir(follow_dir)
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}, clear=False):
                    os.environ.pop("XXN_LOOP_SESSION_ROOT", None)

                    # --reply-in-thread without --reply-to rejected Stage A
                    with self.assertRaises(ValidationError):
                        follow_send.handle_follow_check_reply(
                            SimpleNamespace(file=str(reply_file), group="联调群", scenario="tech-sync", markdown=True, reply_to=None, reply_in_thread=True, json=True),
                            forge, config, issue=issue, canonical_ref="o/r#1",
                            file_lock_fn=file_lock, check_reply_fn=follow_reply.check_follow_reply, fold_issue_fn=fold_issue_for_command,
                        )

                    # --dry-run preview validates inline and invokes transport 0 times
                    sent_calls: list[dict[str, Any]] = []
                    out_dry = io.StringIO()
                    with redirect_stdout(out_dry):
                        rc_dry = follow_send.cmd_follow_send(
                            SimpleNamespace(
                                group="联调群", file=str(reply_file), scenario="tech-sync",
                                expected_sha256=None, idempotency_key=None, dry_run=True,
                                markdown=True, reply_to="om_target_1", reply_in_thread=True, json=True,
                            ),
                            forge, config, issue=issue, canonical_ref="o/r#1",
                            file_lock_fn=file_lock, fold_issue_fn=fold_issue_for_command,
                            check_reply_fn=follow_reply.check_follow_reply,
                            transport_fn=lambda p: sent_calls.append(dict(p)) or {"message_id": "bad"},
                            read_transport_fn=ok_read,
                        )
                    self.assertEqual(rc_dry, 0)
                    self.assertEqual(sent_calls, [])
                    dry_data = json.loads(out_dry.getvalue())
                    self.assertTrue(dry_data["dry_run"])
                    self.assertEqual(dry_data["format"], "markdown")
                    self.assertEqual(dry_data["reply_to"], "om_target_1")
                    self.assertTrue(dry_data["reply_in_thread"])

                    valid_send_ns = SimpleNamespace(
                        group="联调群", file=str(reply_file), scenario="tech-sync",
                        expected_sha256=dry_data["reply_sha256"], idempotency_key=None, dry_run=False,
                        markdown=True, reply_to="om_target_1", reply_in_thread=True, json=True,
                    )

                    # Cross-group reply-to -> Stage A rc=1, 0 sent
                    with self.assertRaises(ValidationError) as ctx_cross:
                        follow_send.cmd_follow_send(
                            valid_send_ns, forge, config, issue=issue, canonical_ref="o/r#1",
                            file_lock_fn=file_lock, fold_issue_fn=fold_issue_for_command,
                            check_reply_fn=follow_reply.check_follow_reply,
                            transport_fn=lambda p: sent_calls.append(dict(p)) or {"message_id": "bad"},
                            read_transport_fn=lambda p: {"data": {"items": [{"message_id": "om_target_1", "chat_id": "oc_other_99", "deleted": False}]}},
                        )
                    self.assertIn("不一致", str(ctx_cross.exception))
                    self.assertEqual(sent_calls, [])

                    # Deleted/recalled target message -> Stage A rc=1, 0 sent
                    with self.assertRaises(ValidationError) as ctx_del:
                        follow_send.cmd_follow_send(
                            valid_send_ns, forge, config, issue=issue, canonical_ref="o/r#1",
                            file_lock_fn=file_lock, fold_issue_fn=fold_issue_for_command,
                            check_reply_fn=follow_reply.check_follow_reply,
                            transport_fn=lambda p: sent_calls.append(dict(p)) or {"message_id": "bad"},
                            read_transport_fn=lambda p: {"data": {"items": [{"message_id": "om_target_1", "chat_id": "oc_bound_01", "deleted": True}]}},
                        )
                    self.assertIn("撤回", str(ctx_del.exception))
                    self.assertEqual(sent_calls, [])

                    # Network timeout during verify_message_in_chat -> ForgeNetworkError (rc=3)
                    def _timeout_read(_p: Any) -> Any:
                        raise TimeoutError("lark api timeout")

                    with self.assertRaises(ForgeNetworkError):
                        follow_send.cmd_follow_send(
                            valid_send_ns, forge, config, issue=issue, canonical_ref="o/r#1",
                            file_lock_fn=file_lock, fold_issue_fn=fold_issue_for_command,
                            check_reply_fn=follow_reply.check_follow_reply,
                            transport_fn=lambda p: sent_calls.append(dict(p)) or {"message_id": "bad"},
                            read_transport_fn=_timeout_read,
                        )
                    self.assertEqual(sent_calls, [])

                    # Matching chat_id & not deleted -> succeeds, idempotency_key matches loop-<16>-<12> <= 50, emitted to stderr
                    out_snd, err_snd = io.StringIO(), io.StringIO()
                    with redirect_stdout(out_snd), redirect_stderr(err_snd):
                        rc_snd = follow_send.cmd_follow_send(
                            valid_send_ns, forge, config, issue=issue, canonical_ref="o/r#1",
                            file_lock_fn=file_lock, fold_issue_fn=fold_issue_for_command,
                            check_reply_fn=follow_reply.check_follow_reply,
                            transport_fn=lambda p: sent_calls.append(dict(p)) or {"message_id": "om_sent_99"},
                            read_transport_fn=ok_read,
                        )
                    self.assertEqual(rc_snd, 0)
                    self.assertEqual(len(sent_calls), 1)
                    first_key = sent_calls[0]["idempotency_key"]
                    self.assertRegex(first_key, r"^loop-[0-9a-f]{16}-[0-9a-f]{12}$")
                    self.assertLessEqual(len(first_key), 50)
                    self.assertIn(first_key, err_snd.getvalue())
                    self.assertEqual(sent_calls[0]["format"], "markdown")
                    self.assertEqual(sent_calls[0]["reply_to"], "om_target_1")
                    self.assertTrue(sent_calls[0]["reply_in_thread"])
                    snd_json = json.loads(out_snd.getvalue())
                    self.assertEqual(snd_json["msg_id"], "om_sent_99")
                    self.assertEqual(snd_json["format"], "markdown")
                    self.assertEqual(snd_json["reply_to"], "om_target_1")
                    self.assertTrue(snd_json["reply_in_thread"])

                    # Reusing `--idempotency-key` with altered markdown / reply_to / reply_in_thread fails rc=1 with 0 sends
                    for tampered in (
                        SimpleNamespace(group="联调群", file=str(reply_file), scenario="tech-sync", expected_sha256=None, idempotency_key=first_key, dry_run=False, markdown=False, reply_to="om_target_1", reply_in_thread=True, json=True),
                        SimpleNamespace(group="联调群", file=str(reply_file), scenario="tech-sync", expected_sha256=None, idempotency_key=first_key, dry_run=False, markdown=True, reply_to="om_target_2", reply_in_thread=True, json=True),
                        SimpleNamespace(group="联调群", file=str(reply_file), scenario="tech-sync", expected_sha256=None, idempotency_key=first_key, dry_run=False, markdown=True, reply_to="om_target_1", reply_in_thread=False, json=True),
                    ):
                        with self.assertRaisesRegex(ValidationError, "内容摘要失配"):
                            follow_send.cmd_follow_send(
                                tampered, forge, config, issue=issue, canonical_ref="o/r#1",
                                file_lock_fn=file_lock, fold_issue_fn=fold_issue_for_command,
                                check_reply_fn=follow_reply.check_follow_reply,
                                transport_fn=lambda p: sent_calls.append(dict(p)) or {"message_id": "should_not_send"},
                                read_transport_fn=lambda p: {"data": {"items": [{"message_id": p["message_id"], "chat_id": "oc_bound_01", "deleted": False}]}},
                            )
                    self.assertEqual(len(sent_calls), 1)

                    # Real lark-cli argv construction check for +messages-reply --reply-in-thread --markdown
                    with mock.patch("xxn_lite_loop.follow_send._resolve_executable_on_path", return_value="/usr/local/bin/lark-cli"):
                        with mock.patch.dict(os.environ, {}, clear=False):
                            os.environ.pop(follow_send.FOLLOW_TRANSPORT_CMD_ENV, None)
                            prepared = follow_send._prepare_send_transport(
                                sent_calls[0], raw_bytes=b"md", is_simulated=False, transport_fn=None,
                            )
                    assert prepared is not None
                    argv, _ = prepared
                    self.assertEqual(argv[:6], ["/usr/local/bin/lark-cli", "im", "+messages-reply", "--as", "bot", "--message-id"])
                    self.assertIn("om_target_1", argv)
                    self.assertIn("--reply-in-thread", argv)
                    self.assertIn("--markdown", argv)
            finally:
                os.chdir(prev_cwd)


if __name__ == "__main__":
    unittest.main()
