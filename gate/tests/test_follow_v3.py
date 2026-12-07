"""Unit tests for 5.6 follow-session module (`src/xxn_lite_loop/follow.py`)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import follow as follow_mod  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop import schema as schema_mod  # noqa: E402
from xxn_lite_loop.design_validate import ValidationError, check_no_host_call_table  # noqa: E402
from xxn_lite_loop.engine import METHODS_REPO_DIR, fold_issue, render_brief_body  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import file_lock  # noqa: E402


class TestFollowValidationAndKeys(unittest.TestCase):
    def test_validate_follow_record_priority_and_msg_id(self) -> None:
        base = {
            "v": 1,
            "kind": "follow",
            "key": "follow:新承诺:12345678:om_1",
            "by": "跟进",
            "stage": "跟进",
            "attempt": 1,
            "action": "新承诺",
            "group": "店务研发群",
            "priority": "high",
            "msg_id": "om_1",
            "commitment": "新增导出字段",
        }
        schema_mod.validate_record(base, "新增导出字段")

        bad_priority_action = dict(base, action="摘要", key="follow:摘要:12345678:abc")
        with self.assertRaises(ValidationError):
            schema_mod.validate_record(bad_priority_action, "摘要")

        bad_priority_val = dict(base, priority="urgent")
        with self.assertRaises(ValidationError):
            schema_mod.validate_record(bad_priority_val, "bad")

        bad_priority_list = dict(base, priority=["high"])
        with self.assertRaises(ValidationError):
            schema_mod.validate_record(bad_priority_list, "bad list")

        bad_msg_id = dict(base, msg_id="   ")
        with self.assertRaises(ValidationError):
            schema_mod.validate_record(bad_msg_id, "bad")

        # Numeric YAML cursor / msg_id accepted for backward compatibility (B2)
        num_summary = {
            "v": 1, "kind": "follow", "key": "follow:摘要:10042", "by": "跟进",
            "stage": "跟进", "attempt": 1, "action": "摘要", "group": "店务研发群", "cursor": 10042,
        }
        schema_mod.validate_record(num_summary, "数字游标兼容")

    def test_deterministic_follow_key_isolation_and_dedup(self) -> None:
        folded = SimpleNamespace(records=[])
        k_a1 = follow_mod.deterministic_follow_key(
            {"action": "新承诺", "group": "群A", "msg_id": "om_001", "cursor": "page_10"},
            folded,
        )
        k_a2 = follow_mod.deterministic_follow_key(
            {"action": "新承诺", "group": "群A", "msg_id": "om_002", "cursor": "page_10"},
            folded,
        )
        k_b1 = follow_mod.deterministic_follow_key(
            {"action": "新承诺", "group": "群B", "msg_id": "om_001", "cursor": "page_10"},
            folded,
        )
        self.assertNotEqual(k_a1, k_a2)
        self.assertNotEqual(k_a1, k_b1)
        self.assertTrue(k_a1.endswith(":om_001"))

        # Opaque colon-containing msg_id hashes to sig8 without breaking key segments
        k_opaque = follow_mod.deterministic_follow_key(
            {"action": "新承诺", "group": "群A", "msg_id": "feishu:chat:123/456"},
            folded,
        )
        self.assertEqual(len(k_opaque.split(":")), 4)
        self.assertEqual(len(k_opaque.split(":")[-1]), 8)

        # Legacy summary key & numeric cursor replay reuse existing key (B2)
        folded_legacy = SimpleNamespace(
            records=[],
            follows=[
                {"kind": "follow", "action": "摘要", "group": "群A", "cursor": "page-1", "key": "follow:摘要:page-1"},
                {"kind": "follow", "action": "摘要", "group": "群A", "cursor": 10042, "key": "follow:摘要:10042"},
            ],
        )
        self.assertEqual(
            follow_mod.deterministic_follow_key({"action": "摘要", "group": "群A", "cursor": "page-1"}, folded_legacy),
            "follow:摘要:page-1",
        )
        self.assertEqual(
            follow_mod.deterministic_follow_key({"action": "摘要", "group": "群A", "cursor": 10042}, folded_legacy),
            "follow:摘要:10042",
        )

        # Summary key isolates by group and hashes opaque cursor
        s_a = follow_mod.deterministic_follow_key(
            {"action": "摘要", "group": "群A", "cursor": "tok:2026-12-07T10:00:00Z"},
            folded,
        )
        s_b = follow_mod.deterministic_follow_key(
            {"action": "摘要", "group": "群B", "cursor": "tok:2026-12-07T10:00:00Z"},
            folded,
        )
        self.assertNotEqual(s_a, s_b)
        self.assertEqual(len(s_a.split(":")), 4)
        self.assertEqual(len(s_a.split(":")[-1]), 12)

        # Toggle keys remain backward-compatible sequential keys
        t1 = follow_mod.deterministic_follow_key({"action": "开始", "group": "群A"}, folded)
        self.assertEqual(t1, "follow:开始:1")


class TestFollowPollCacheAndCursorState(unittest.TestCase):
    def test_poll_cache_isolated_and_git_advancement_wins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "loop-home"
            home.mkdir()
            # Read-only load on fresh home creates zero files
            self.assertEqual(follow_mod.load_follow_poll_cache(loop_home=home), {})
            self.assertFalse((home / "state").exists())

            # Save chatter cursor for (o/r#1, 群A) and (o/r#2, 群A)
            follow_mod.save_follow_poll_cursor(
                "o/r#1", "群A", "cur_chatter_1", lock_fn=file_lock, base_git_cursor="cur_git_1", loop_home=home,
            )
            follow_mod.save_follow_poll_cursor("o/r#2", "群A", "cur_other_9", lock_fn=file_lock, loop_home=home)
            follow_mod.save_follow_poll_cursor("o/r#1", "群B", "cur_group_b", lock_fn=file_lock, loop_home=home)

            # Construct folded issue for o/r#1 at git_cursor="cur_git_1"
            issue = {
                "repo": "o/r",
                "number": 1,
                "ref": "o/r#1",
                "title": "盘点导出",
                "state": "open",
                "labels": ["loop"],
                "comments": [
                    {
                        "id": 1,
                        "author": "u",
                        "url": "https://ex/1",
                        "body": schema_mod.render_record_comment(
                            "盘点导出",
                            {"v": 1, "kind": "follow", "key": "follow:开始:1", "by": "搭档", "action": "开始", "group": "群A"},
                            "开始",
                        ),
                    },
                    {
                        "id": 2,
                        "author": "u",
                        "url": "https://ex/2",
                        "body": schema_mod.render_record_comment(
                            "盘点导出",
                            {"v": 1, "kind": "follow", "key": "follow:摘要:cur_git_1", "by": "跟进", "stage": "跟进", "attempt": 1, "action": "摘要", "group": "群A", "cursor": "cur_git_1"},
                            "旧键兼容摘要",
                        ),
                    },
                ],
            }
            folded = fold_issue(issue, "u")
            st = follow_mod.compute_follow_cursor_state(folded, loop_home=home)
            self.assertEqual(st["group"], "群A")
            self.assertEqual(st["git_cursor"], "cur_git_1")
            self.assertEqual(st["local_poll_cursor"], "cur_chatter_1")
            self.assertEqual(st["effective_cursor"], "cur_chatter_1")
            self.assertEqual(st["groups"]["群B"]["effective_cursor"], "cur_group_b")

            # Once Git advances beyond base_git_cursor, Git wins over stale local chatter cache
            issue["comments"].append(
                {
                    "id": 3,
                    "author": "u",
                    "url": "https://ex/3",
                    "body": schema_mod.render_record_comment(
                        "盘点导出",
                        {"v": 1, "kind": "follow", "key": "follow:摘要:aaaa1111:bbbb22223333", "by": "跟进", "stage": "跟进", "attempt": 1, "action": "摘要", "group": "群A", "cursor": "cur_git_2"},
                        "新摘要",
                    ),
                }
            )
            folded2 = fold_issue(issue, "u")
            st2 = follow_mod.compute_follow_cursor_state(folded2, loop_home=home)
            self.assertEqual(st2["git_cursor"], "cur_git_2")
            self.assertEqual(st2["effective_cursor"], "cur_git_2")
            with self.assertRaisesRegex(ValidationError, "生效游标已推进为 'cur_git_2'"):
                follow_mod.save_follow_poll_cursor(
                    "o/r#1", "群A", "cur_chatter_2", lock_fn=file_lock, base_git_cursor="cur_git_2",
                    expected_effective_cursor="cur_chatter_1", loop_home=home,
                )
            follow_mod.save_follow_poll_cursor(
                "o/r#1", "群A", "cur_chatter_2", lock_fn=file_lock, base_git_cursor="cur_git_2",
                expected_effective_cursor=st2["effective_cursor"], loop_home=home,
            )
            self.assertEqual(
                follow_mod.compute_follow_cursor_state(folded2, loop_home=home)["effective_cursor"], "cur_chatter_2",
            )

            # Corrupt cache file degrades gracefully without raising
            (home / "state" / follow_mod.FOLLOW_POLL_CACHE_FILENAME).write_text("{corrupt", encoding="utf-8")
            self.assertEqual(follow_mod.load_follow_poll_cache(loop_home=home), {})

    def test_follow_brief_header_injects_group_and_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "loop-home"
            home.mkdir()
            issue = {
                "repo": "o/r",
                "number": 1,
                "ref": "o/r#1",
                "title": "盘点导出",
                "body": "",
                "state": "open",
                "labels": ["loop"],
                "comments": [
                    {
                        "id": 1,
                        "author": "u",
                        "url": "https://ex/1",
                        "body": schema_mod.render_record_comment(
                            "盘点导出",
                            {"v": 1, "kind": "follow", "key": "follow:开始:1", "by": "搭档", "action": "开始", "group": "店务群"},
                            "开始",
                        ),
                    },
                    {
                        "id": 2,
                        "author": "u",
                        "url": "https://ex/2",
                        "body": schema_mod.render_record_comment(
                            "盘点导出",
                            {"v": 1, "kind": "follow", "key": "follow:摘要:11223344:aabbccddeeff", "by": "跟进", "stage": "跟进", "attempt": 1, "action": "摘要", "group": "店务群", "cursor": "cur-page-42"},
                            "第 42 页摘要",
                        ),
                    },
                ],
            }
            folded = fold_issue(issue, "u")
            _, body, _ = render_brief_body(folded, "跟进", "跟进", 1, ["follow:开始:1"], loop_home=str(home))
            first_line = body.splitlines()[0]
            self.assertIn("群：店务群", first_line)
            self.assertIn("当前游标：cur-page-42", first_line)

    def test_high_priority_closure_by_plan_design_confirm_void_close_and_ineffective_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "loop-home"
            home.mkdir()
            k1 = "follow:新承诺:11111111:m1"
            k2 = "follow:新承诺:11111111:m2"
            k3 = "follow:新承诺:11111111:m3"
            k4 = "follow:新承诺:11111111:m4"
            comments = [
                {
                    "id": 1, "author": "u", "url": "https://ex/1",
                    "body": schema_mod.render_record_comment(
                        "T", {"v": 1, "kind": "follow", "key": "follow:开始:1", "by": "搭档", "action": "开始", "group": "G"}, "开",
                    ),
                },
                {
                    "id": 2, "author": "u", "url": "https://ex/2",
                    "body": schema_mod.render_record_comment(
                        "T", {"v": 1, "kind": "follow", "key": k1, "by": "跟进", "stage": "跟进", "attempt": 1, "action": "新承诺", "group": "G", "priority": "high", "msg_id": "m1"}, "c1",
                    ),
                },
                {
                    "id": 3, "author": "u", "url": "https://ex/3",
                    "body": schema_mod.render_record_comment(
                        "T", {"v": 1, "kind": "follow", "key": k2, "by": "跟进", "stage": "跟进", "attempt": 1, "action": "新承诺", "group": "G", "priority": "high", "msg_id": "m2"}, "c2",
                    ),
                },
                {
                    "id": 4, "author": "u", "url": "https://ex/4",
                    "body": schema_mod.render_record_comment(
                        "T", {"v": 1, "kind": "follow", "key": k3, "by": "跟进", "stage": "跟进", "attempt": 1, "action": "新承诺", "group": "G", "priority": "high", "msg_id": "m3"}, "c3",
                    ),
                },
                {
                    "id": 5, "author": "u", "url": "https://ex/5",
                    "body": schema_mod.render_record_comment(
                        "T", {"v": 1, "kind": "follow", "key": k4, "by": "跟进", "stage": "跟进", "attempt": 1, "action": "新承诺", "group": "G", "priority": "high", "msg_id": "m4"}, "c4",
                    ),
                },
                # follow(停) MUST NOT close anything
                {
                    "id": 6, "author": "u", "url": "https://ex/6",
                    "body": schema_mod.render_record_comment(
                        "T", {"v": 1, "kind": "follow", "key": "follow:停:2", "by": "搭档", "action": "停", "group": "G"}, "停",
                    ),
                },
                # design closes k1 via FQ key
                {
                    "id": 7, "author": "u", "url": "https://ex/7",
                    "body": schema_mod.render_record_comment(
                        "T", {"v": 1, "kind": "design", "key": "design:v2", "by": "搭档", "version": 2, "hash": "h2", "origin": "用户", "missing": [], "refs": [f"o/r#1:{k1}"]}, "d2",
                    ),
                },
                # confirm closes k2 via local key
                {
                    "id": 8, "author": "u", "url": "https://ex/8",
                    "body": schema_mod.render_record_comment(
                        "T", {"v": 1, "kind": "confirm", "key": "confirm:ask:1", "by": "用户", "decision": "同意", "refs": ["ask:1", k2]}, "ok",
                    ),
                },
                # void removes k3 directly
                {
                    "id": 9, "author": "u", "url": "https://ex/9",
                    "body": schema_mod.render_record_comment(
                        "T", {"v": 1, "kind": "void", "key": "void:4", "by": "搭档", "comment": 4, "reason": "误记"}, "void",
                    ),
                },
            ]
            issue = {"repo": "o/r", "number": 1, "ref": "o/r#1", "title": "T", "body": "", "state": "open", "labels": ["loop"], "comments": comments}
            folded = fold_issue(issue, "u")
            # Simulate an ineffective plan referencing k4 -> MUST NOT close k4
            ineff_plan = {"v": 1, "kind": "plan", "key": "plan:v9", "by": "搭档", "version": 9, "refs": [k4]}
            folded.records.append(ineff_plan)
            folded.ineffective_plans.append((ineff_plan, ["ask:降档:直行:1"]))
            st = follow_mod.compute_follow_cursor_state(folded, loop_home=home)
            self.assertEqual([x["key"] for x in st["pending_high_priority_commitments"]], [k4])
            closed_map = {x["key"]: x["closed_by"] for x in st["closed_high_priority_commitments"]}
            self.assertEqual(closed_map, {k1: "design:v2", k2: "confirm:ask:1"})


class TestFollowCLIRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / "loop-home"
        store_path = self.root / "forge.json"
        cfg_path = self.root / "cfg.json"
        FakeForge(store_path).create_issue("o/r", "门店盘点导出", "body", "alice", labels=["loop"])
        cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["o/r"]}), encoding="utf-8")
        self.options = ["--store", str(store_path), "--config", str(cfg_path), "follow"]
        self.env = {
            **os.environ,
            "XXN_LOOP_HOME": str(self.home),
            "PYTHONPATH": str(SRC_DIR),
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def _run_follow(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "xxn_lite_loop", *self.options, *args],
            cwd=self.root,
            env=self.env,
            capture_output=True,
            encoding="utf-8",
            timeout=10,
        )

    def _wait_for_marker(self, path: Path, proc: subprocess.Popen[str]) -> None:
        deadline = time.monotonic() + 10
        while not path.exists() and proc.poll() is None:
            self.assertLess(time.monotonic(), deadline, f"timed out waiting for {path.name}")
            time.sleep(0.01)

    def test_concurrent_cursor_save_rechecks_under_cache_lock(self) -> None:
        # Pause the stale CLI just before it saves, after any outside-lock precheck.
        # Probe the injected lock from that separate process while the winner holds it.
        stale_cli = """
import sys
from pathlib import Path
from xxn_lite_loop import follow
from xxn_lite_loop.loop import main

ready, contended = map(Path, sys.argv[1:3])
save_cursor = follow.save_follow_poll_cursor

def delayed_save(*args, **kwargs):
    ready.touch()
    sys.stdin.readline()
    if "lock_fn" in kwargs:
        lock_fn = kwargs["lock_fn"]

        def observe_lock(path):
            try:
                with lock_fn(path, timeout_seconds=0):
                    raise AssertionError(f"expected contention on {path}")
            except TimeoutError:
                contended.touch()
            return lock_fn(path)

        kwargs["lock_fn"] = observe_lock
    return save_cursor(*args, **kwargs)

follow.save_follow_poll_cursor = delayed_save
raise SystemExit(main(sys.argv[3:]))
"""
        lock_path = self.home / "state" / ".follow-poll-cache.lock"
        for expected in ("", "chatter-1"):
            with self.subTest(expected=expected):
                group = f"group-{expected or 'initial'}"
                base = ["cursor", "--issue", "o/r#1", "--group", group, "--json"]
                ready = self.root / f"{group}.ready"
                contended = self.root / f"{group}.contended"
                page1 = [*base, "--expected-git-cursor", "", "--save-poll-cursor", "chatter-1"]
                page2 = [*base, "--expected-cursor", "chatter-1", "--save-poll-cursor", "chatter-2"]
                if expected:
                    seeded = self._run_follow(*page1)
                    self.assertEqual(seeded.returncode, 0, seeded.stderr)

                argv = [
                    sys.executable, "-c", stale_cli, str(ready), str(contended), *self.options, *base,
                    "--expected-cursor", expected, "--save-poll-cursor", "chatter-1",
                ]
                with subprocess.Popen(
                    argv, cwd=self.root, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, encoding="utf-8",
                ) as stale:
                    try:
                        with file_lock(lock_path):
                            self._wait_for_marker(ready, stale)
                            self.assertTrue(ready.exists(), "stale CLI exited before attempting to save")
                            with patch.dict(os.environ, self.env), redirect_stdout(io.StringIO()):
                                if not expected:
                                    self.assertEqual(loop_mod.main([*self.options, *page1]), 0)
                                self.assertEqual(loop_mod.main([*self.options, *page2]), 0)
                            assert stale.stdin is not None
                            stale.stdin.write("\n")
                            stale.stdin.flush()
                            self._wait_for_marker(contended, stale)
                        out, err = stale.communicate(timeout=10)
                    finally:
                        if stale.poll() is None:
                            stale.kill()

                current = self._run_follow(*base)
                self.assertEqual(current.returncode, 0, current.stderr)
                cursor = json.loads(current.stdout)["effective_cursor"]
                self.assertEqual((stale.returncode, cursor), (1, "chatter-2"), (out, err))
                self.assertIn("生效游标已推进为 'chatter-2'", err)
                self.assertTrue(contended.exists(), "stale CLI did not contend for the real cache lock")

    def test_check_reply_detects_multiline_definition_bodies(self) -> None:
        prefix = "【门店盘点导出】12月7日下午核对结果：\n"
        reply_path = self.root / "reply.txt"
        py_body = (
            '    return [\n        "store_code",\n        "store_name",\n        "sku_code",\n'
            '        "inventory_date",\n        "qty",\n        "unit",\n    ]\n'
        )
        cases = (
            (
                "Python 多行签名",
                "def export_columns(tenant_id: str,\n    include_deleted: bool = False,\n) -> list[str]:\n" + py_body,
            ),
            (
                "Python 异步签名",
                'async def export_columns(\n    labels: list[str] = [")"],  # ]\n) -> list[str]:\n' + py_body,
            ),
            ("Python 单行签名", "def export_columns(tenant_id: str) -> list[str]:\n" + py_body),
            (
                "Python 多行类签名",
                "class ColumnExporter(BaseExporter,\n    FieldMixin,\n):\n"
                + py_body.replace("return [", "fields: list[str] = ["),
            ),
            (
                "JavaScript 多行签名",
                "function exportColumns(tenantId,\n    includeDeleted,\n) {\n" + py_body + "}\n",
            ),
        )
        for label, source in cases:
            with self.subTest(label=label):
                reply_path.write_text(prefix + source, encoding="utf-8")
                result = self._run_follow("check-reply", "--issue", "o/r#1", "--file", str(reply_path), "--json")
                self.assertEqual(result.returncode, 1, result.stdout or result.stderr)
                self.assertFalse(json.loads(result.stdout)["checks"]["no_large_source_code"])

        ok_body = (
            "门店尚未开通盘点权限（含历史单据），开通后重新导出即可。单号和报错如下。\n"
            "```log\nORD-20261207-001\nreason=STORE_PERM_DISABLED\nstatus=403\n```\n"
        )
        for scenario in ("normal", "need-confirm", "defect-triage"):
            with self.subTest(scenario=scenario):
                fallback = follow_mod.SCENARIO_FALLBACK_PHRASES.get(scenario, "")
                reply_path.write_text(prefix + ok_body + fallback, encoding="utf-8")
                result = self._run_follow(
                    "check-reply", "--issue", "o/r#1", "--file", str(reply_path), "--scenario", scenario, "--json",
                )
                self.assertEqual(result.returncode, 0, result.stdout or result.stderr)
                self.assertTrue(json.loads(result.stdout)["checks"]["no_large_source_code"])


class TestFollowReplyCheckAndMethodDoc(unittest.TestCase):
    def test_check_follow_reply_rules_and_scenarios(self) -> None:
        # 1) Valid normal reply with short log/order fence
        ok_reply = (
            "【门店盘点导出】12月7日上午核对进展：该笔单据未导出是因为门店尚未开通盘点权限，"
            "详情见业务文档 https://example.com/loop/docs 。单号与简短提示：\n"
            "```log\n"
            "ORD-20261207-001\n"
            "reason=STORE_PERM_DISABLED\n"
            "```\n"
            "开通权限后重新点击导出即可。"
        )
        rep = follow_mod.check_follow_reply(ok_reply, issue_title="门店盘点导出", issue_ref="o/r#1", scenario="normal")
        self.assertTrue(rep["ok"], rep)

        # 2) Missing prefix and date/meridiem
        bad_basic = follow_mod.check_follow_reply("今天已经查完了", issue_title="门店盘点导出", scenario="normal")
        self.assertFalse(bad_basic["ok"])
        self.assertFalse(bad_basic["checks"]["title_prefix"])
        self.assertFalse(bad_basic["checks"]["date_meridiem"])

        # 3) Source code block blocked (language tag + long fence + unfenced code)
        bad_code_lang = "【门店盘点导出】12月7日下午说明：\n```python\ndef export(x):\n    return x\n```"
        rep_lang = follow_mod.check_follow_reply(bad_code_lang, issue_title="门店盘点导出")
        self.assertFalse(rep_lang["ok"])
        self.assertFalse(rep_lang["checks"]["no_large_source_code"])

        bad_long_fence = "【门店盘点导出】12月7日下午说明：\n```\n" + "\n".join(f"line {i}" for i in range(10)) + "\n```"
        rep_long = follow_mod.check_follow_reply(bad_long_fence, issue_title="门店盘点导出")
        self.assertFalse(rep_long["ok"])
        self.assertFalse(rep_long["checks"]["no_large_source_code"])

        # 4) Internal stage numbers / protocol keys (incl. problem:P1:1 & review) blocked (B5)
        bad_jargon = "【门店盘点导出】2026-12-07 上午已在 阶段 3.1 完成，见 brief:3.1#1 与 loopwork/demo-1-3.1-r1。"
        rep_jargon = follow_mod.check_follow_reply(bad_jargon, issue_title="门店盘点导出")
        self.assertFalse(rep_jargon["ok"])
        self.assertFalse(rep_jargon["checks"]["no_internal_jargon"])

        bad_problem_key = "【门店盘点导出】12月7日下午：请核对 problem:P1:1 与 review:3.1#1-r1。"
        rep_prob = follow_mod.check_follow_reply(bad_problem_key, issue_title="门店盘点导出")
        self.assertFalse(rep_prob["ok"])
        self.assertFalse(rep_prob["checks"]["no_internal_jargon"])

        # 4b) Unfenced normal 10-line Python export function blocked (B5)
        unfenced_py = (
            "【门店盘点导出】12月7日下午参考实现：\n"
            "def export_orders(store_id, start_date):\n"
            "    rows = query_orders(store_id, start_date)\n"
            "    result = []\n"
            "    for row in rows:\n"
            "        if row.status == 'DONE':\n"
            "            result.append(row.id)\n"
            "    return result\n"
        )
        rep_py = follow_mod.check_follow_reply(unfenced_py, issue_title="门店盘点导出")
        self.assertFalse(rep_py["ok"])
        self.assertFalse(rep_py["checks"]["no_large_source_code"])

        # 4c) Unfenced 10-line Python function returning a multi-line list blocked (R2-B5)
        unfenced_list_fn = (
            "【门店盘点导出】12月7日下午导出列清单：\n"
            "def export_columns():\n"
            "    return [\n"
            '        "store_code",\n'
            '        "store_name",\n'
            '        "inventory_date",\n'
            '        "sku_code",\n'
            '        "qty",\n'
            '        "operator_phone",\n'
            "    ]\n"
        )
        rep_list_fn = follow_mod.check_follow_reply(unfenced_list_fn, issue_title="门店盘点导出")
        self.assertFalse(rep_list_fn["ok"])
        self.assertFalse(rep_list_fn["checks"]["no_large_source_code"])

        # 5) need-confirm & defect-triage fallback phrases enforced
        nc_bad = follow_mod.check_follow_reply(
            "【门店盘点导出】12月7日下午：没问题我马上给你改。",
            issue_title="门店盘点导出",
            scenario="need-confirm",
        )
        self.assertFalse(nc_bad["ok"])
        self.assertFalse(nc_bad["checks"]["scenario_fallback"])

        nc_ok = follow_mod.check_follow_reply(
            "【门店盘点导出】12月7日下午：收到，这件事需要负责人确认，确认后在群里回复。",
            issue_title="门店盘点导出",
            scenario="need-confirm",
        )
        self.assertTrue(nc_ok["ok"], nc_ok)

        dt_bad = follow_mod.check_follow_reply(
            "【门店盘点导出】12月7日下午：查到有个 bug 我现在改。",
            issue_title="门店盘点导出",
            scenario="defect-triage",
        )
        self.assertFalse(dt_bad["ok"])
        self.assertFalse(dt_bad["checks"]["scenario_fallback"])

        dt_ok = follow_mod.check_follow_reply(
            "【门店盘点导出】12月7日下午：已初步定位原因，待负责人确认处理方式后回复。",
            issue_title="门店盘点导出",
            scenario="defect-triage",
        )
        self.assertTrue(dt_ok["ok"], dt_ok)

    def test_methods_follow_md_has_five_nos_scenarios_and_zero_host_call_tables(self) -> None:
        text = (METHODS_REPO_DIR / "跟进.md").read_text(encoding="utf-8")
        self.assertEqual(check_no_host_call_table(text), [])
        for phrase in (
            "五不红线",
            "只读代码仓",
            "只读测试环境",
            "历史逻辑",
            "严禁直接向真实群发送消息",
            "待确认回复稿",
            "收到，这件事需要负责人确认，确认后在群里回复。",
            "已初步定位原因，待负责人确认处理方式后回复。",
            "loop follow cursor",
            "loop follow check-reply",
        ):
            self.assertIn(phrase, text)

    def test_cli_follow_save_poll_cursor_enforces_i5_role_and_issue_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "loop-home"
            stage_dir = home / "work" / "team+api-1" / "3.1#1" / "team+api"
            stage_dir.mkdir(parents=True)
            other_follow_dir = home / "work" / "team+api-2" / "跟进#1" / "team+api"
            other_follow_dir.mkdir(parents=True)

            store_path = tmp_path / "forge.json"
            forge = FakeForge(store_path)
            forge.create_issue(repo="team/api", title="需求1", body="body", assignee="alice", labels=["loop"])
            cfg_path = tmp_path / "cfg.json"
            cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["team/api"]}), encoding="utf-8")
            env = {**os.environ, "XXN_LOOP_HOME": str(home), "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"}

            # Stage role blocked from --save-poll-cursor
            p_stage = subprocess.run(
                [
                    sys.executable, "-m", "xxn_lite_loop",
                    "--store", str(store_path), "--config", str(cfg_path),
                    "follow", "cursor", "--issue", "team/api#1", "--group", "G1",
                    "--expected-git-cursor", "", "--save-poll-cursor", "c1", "--json",
                ],
                cwd=str(stage_dir),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_stage.returncode, 1)
            self.assertIn("禁止执行 loop follow cursor --save-poll-cursor", p_stage.stderr)

            # Follow session for issue #2 blocked from saving poll cursor for issue #1
            p_cross = subprocess.run(
                [
                    sys.executable, "-m", "xxn_lite_loop",
                    "--store", str(store_path), "--config", str(cfg_path),
                    "follow", "cursor", "--issue", "team/api#1", "--group", "G1",
                    "--expected-git-cursor", "", "--save-poll-cursor", "c1", "--json",
                ],
                cwd=str(other_follow_dir),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_cross.returncode, 1)
            self.assertIn("所属需求", p_cross.stderr)
            self.assertFalse((home / "state" / follow_mod.FOLLOW_POLL_CACHE_FILENAME).exists())

            # Missing --group or --expected-git-cursor with --save-poll-cursor rejected (B1)
            p_nogrp = subprocess.run(
                [
                    sys.executable, "-m", "xxn_lite_loop",
                    "--store", str(store_path), "--config", str(cfg_path),
                    "follow", "cursor", "--issue", "team/api#1",
                    "--expected-git-cursor", "", "--save-poll-cursor", "c1", "--json",
                ],
                cwd=str(tmp_path),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_nogrp.returncode, 1)
            self.assertIn("--group", p_nogrp.stderr)

            p_nocas = subprocess.run(
                [
                    sys.executable, "-m", "xxn_lite_loop",
                    "--store", str(store_path), "--config", str(cfg_path),
                    "follow", "cursor", "--issue", "team/api#1", "--group", "G1",
                    "--save-poll-cursor", "c1", "--json",
                ],
                cwd=str(tmp_path),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_nocas.returncode, 1)
            self.assertIn("--expected-cursor", p_nocas.stderr)

    def test_voided_opaque_msg_id_cross_key_hash_dedup_and_v2_ignore(self) -> None:
        # R2-B3 + Note: voided historical 12-char hash key still blocks replay of same (group, msg_id) with 8-char key,
        # while corrupted v=2 comment is ignored.
        issue = {
            "comments": [
                {
                    "id": 10,
                    "author": "u",
                    "url": "https://ex/10",
                    "body": '<!-- loop:v1\n{"v":1,"kind":"follow","key":"follow:新承诺:11111111:123456789abc","by":"跟进","action":"新承诺","group":"G","msg_id":"feishu:chat:1/2","priority":"high"}\n-->',
                },
                {
                    "id": 11,
                    "author": "u",
                    "url": "https://ex/11",
                    "body": '<!-- loop:v1\n{"v":2,"kind":"follow","key":"follow:新承诺:11111111:badv2","by":"跟进","action":"新承诺","group":"G","msg_id":"bad_v2","priority":"high"}\n-->',
                },
            ]
        }
        hit = follow_mod.find_voided_follow_commitment_dedup(
            issue,
            "u",
            {10, 11},
            {"kind": "follow", "action": "新承诺", "group": "G", "msg_id": "feishu:chat:1/2", "key": "follow:新承诺:11111111:12345678"},
        )
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit["status"], "已作废")
        self.assertEqual(hit["comment_id"], 10)

        miss_v2 = follow_mod.find_voided_follow_commitment_dedup(
            issue,
            "u",
            {10, 11},
            {"kind": "follow", "action": "新承诺", "group": "G", "msg_id": "bad_v2", "key": "follow:新承诺:11111111:badv2"},
        )
        self.assertIsNone(miss_v2)


if __name__ == "__main__":
    unittest.main()
