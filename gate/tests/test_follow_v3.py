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
from contextlib import redirect_stderr, redirect_stdout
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
        reply_path.write_bytes((prefix + ok_body).encode("utf-8"))
        res_norm = self._run_follow("check-reply", "--issue", "o/r#1", "--file", str(reply_path), "--scenario", "normal", "--json")
        self.assertEqual(res_norm.returncode, 0, res_norm.stdout or res_norm.stderr)
        self.assertTrue(json.loads(res_norm.stdout)["checks"]["no_large_source_code"])

        for scenario in ("need-confirm", "defect-triage"):
            with self.subTest(scenario=scenario):
                fallback = follow_mod.SCENARIO_FALLBACK_PHRASES[scenario]
                # Strict fallback passes
                reply_path.write_bytes(f"【门店盘点导出】12月7日下午：{fallback}\n".encode("utf-8"))
                res_ok = self._run_follow("check-reply", "--issue", "o/r#1", "--file", str(reply_path), "--scenario", scenario, "--json")
                self.assertEqual(res_ok.returncode, 0, res_ok.stdout or res_ok.stderr)
                self.assertTrue(json.loads(res_ok.stdout)["checks"]["no_large_source_code"])
                # Extra unapproved prose before fallback is blocked (B7)
                reply_path.write_bytes((prefix + ok_body + fallback).encode("utf-8"))
                res_extra = self._run_follow("check-reply", "--issue", "o/r#1", "--file", str(reply_path), "--scenario", scenario, "--json")
                self.assertEqual(res_extra.returncode, 1, res_extra.stdout or res_extra.stderr)
                rep_extra = json.loads(res_extra.stdout)
                self.assertTrue(rep_extra["checks"]["no_large_source_code"])
                self.assertFalse(rep_extra["checks"]["scenario_fallback"])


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
        text = (METHODS_REPO_DIR / "follow.md").read_text(encoding="utf-8")
        self.assertEqual(check_no_host_call_table(text), [])
        for phrase in (
            "五不红线",
            "只读代码仓",
            "只读测试环境",
            "历史逻辑",
            "严禁绕过受控命令直接调用 `lark-cli` 等外部命令发群",
            "loop follow send",
            "reply_sha256",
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


class TestFollowExecutableResolution(unittest.TestCase):
    def test_only_absolute_path_entries_are_searched(self) -> None:
        from xxn_lite_loop.follow_send import _resolve_executable_on_path

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cwd, trusted_bin, other_bin = root / "cwd", root / "trusted", root / "other"
        for directory in (cwd, cwd / "relative-bin", trusted_bin, other_bin):
            directory.mkdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(cwd)

        for directory in (cwd, cwd / "relative-bin", other_bin):
            for suffix in ("", ".cmd", ".exe"):
                exe = directory / ("lark-cli" + suffix)
                exe.touch()
                exe.chmod(0o755)

        relative_entries = [".", "./", ".\\", "", "   ", "relative-bin"]
        if os.name == "nt":
            relative_entries.append("\\" + str(cwd.relative_to(cwd.anchor)))
        for is_windows, suffix in ((True, ".cmd"), (False, "")):
            with self.subTest(is_windows=is_windows):
                expected = trusted_bin / ("lark-cli" + suffix)
                empty_path = os.pathsep.join([*relative_entries, str(trusted_bin)])
                env = {"PATH": empty_path, "PATHEXT": ".com;.exe;.bat;.cmd"}
                self.assertIsNone(_resolve_executable_on_path("lark-cli", env=env, is_windows=is_windows))
                expected.touch()
                expected.chmod(0o755)
                env["PATH"] = os.pathsep.join([empty_path, str(other_bin)])
                self.assertEqual(_resolve_executable_on_path("lark-cli", env=env, is_windows=is_windows), str(expected))

        (trusted_bin / "lark-cli.exe").touch()
        env = {"PATH": str(trusted_bin), "PATHEXT": ".cmd;.exe"}
        self.assertEqual(_resolve_executable_on_path("lark-cli", env=env, is_windows=True), str(trusted_bin / "lark-cli.cmd"))


class TestFollowAliasPrecheckAndControlledSend(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / ".xxn-loop"
        self.partner_dir = self.home / "roles" / "搭档"
        self.stage_dir = self.home / "work" / "team+api-1" / "3.1#1" / "team+api"
        self.follow_dir = self.home / "work" / "team+api-1" / "跟进#1" / "team+api"
        self.other_follow_dir = self.home / "work" / "team+api-2" / "跟进#1" / "team+api"
        self.outside_dir = self.root / "outside-op"
        for d in (self.partner_dir, self.stage_dir, self.follow_dir, self.other_follow_dir, self.outside_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.store_path = self.root / "forge.json"
        self.cfg_path = self.root / "cfg.json"
        self.cfg = {"owner": "alice", "repos": ["team/api"]}
        self.cfg_path.write_text(json.dumps(self.cfg, ensure_ascii=False), encoding="utf-8")

        self.forge = FakeForge(self.store_path)
        self.forge.create_issue("team/api", "门店盘点导出", "body", "alice", labels=["loop"])
        self._add_record(
            {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "state": "on"},
            "开工",
        )
        self._add_record(
            {"v": 1, "kind": "follow", "key": "follow:开始:1", "by": "搭档", "action": "开始", "group": "group-r1"},
            "开始跟进",
        )
        self._add_record(
            {
                "v": 1,
                "kind": "brief",
                "key": "brief:跟进#1",
                "by": "调度",
                "stage": "跟进",
                "attempt": 1,
                "workdir": str(self.home / "work" / "team+api-1" / "跟进#1"),
            },
            "跟进简报",
        )

        self.reply_file = self.root / "reply.md"
        self.reply_text = "【门店盘点导出】12月8日上午核对完成：该单据因门店未开通盘点权限导致未导出，开通权限后重新导出即可。\n"
        self.reply_file.write_bytes(self.reply_text.encode("utf-8"))

        self.transport_script = self.root / "mock_transport.py"
        self.transport_script.write_text(
            "import json, os, sys\n"
            "payload = json.loads(sys.stdin.read())\n"
            "count_file = os.environ.get('MOCK_TRANSPORT_COUNT')\n"
            "if count_file:\n"
            "    with open(count_file, 'a', encoding='utf-8') as cf:\n"
            "        cf.write('1\\n')\n"
            "mode = os.environ.get('MOCK_TRANSPORT_MODE', 'ok')\n"
            "if mode == 'fail':\n"
            "    sys.stderr.write('simulated transport failure\\n')\n"
            "    raise SystemExit(2)\n"
            "if mode == 'no_id':\n"
            "    print(json.dumps({'ok': True}))\n"
            "    raise SystemExit(0)\n"
            "out_capture = os.environ.get('MOCK_TRANSPORT_CAPTURE')\n"
            "if out_capture:\n"
            "    with open(out_capture, 'w', encoding='utf-8') as f:\n"
            "        json.dump(payload, f, ensure_ascii=False)\n"
            "print(json.dumps({'data': {'message_id': 'msg_mock_001'}}))\n",
            encoding="utf-8",
        )

    def _add_record(self, rec: dict[str, object], body: str) -> None:
        self.forge.add_comment(
            "team/api#1",
            schema_mod.render_record_comment("门店盘点导出", rec, body),
            author="alice",
        )

    def _run_cli(
        self,
        *args: str,
        cwd: Path,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "XXN_LOOP_HOME": str(self.home),
            "PYTHONPATH": str(SRC_DIR),
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        env.pop("XXN_LOOP_SESSION_ROOT", None)
        env.pop("XXN_LOOP_FOLLOW_TRANSPORT_CMD", None)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "xxn_lite_loop",
                "--store",
                str(self.store_path),
                "--config",
                str(self.cfg_path),
                "follow",
                *args,
            ],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=15,
        )

    def test_group_aliases_yaml_loading_fallback_and_validation(self) -> None:
        from xxn_lite_loop import follow_send

        # Missing file -> literal fallback
        self.assertEqual(follow_send.resolve_group_chat_id("literal_chat_1", loop_home=self.home), ("literal_chat_1", False))

        # Valid YAML with comments, blank lines, plain & quoted strings
        alias_path = self.home / follow_send.GROUP_ALIASES_FILENAME
        alias_path.write_text(
            "# local alias map\n\n"
            "aliases:\n"
            "  group-r1: chat_target_01  # inline comment\n"
            "  'group-r2': \"chat_target_02\"\n"
            "  \"中文群\": 'chat_target_03'\n",
            encoding="utf-8",
        )
        self.assertEqual(follow_send.resolve_group_chat_id("group-r1", loop_home=self.home), ("chat_target_01", True))
        self.assertEqual(follow_send.resolve_group_chat_id("group-r2", loop_home=self.home), ("chat_target_02", True))
        self.assertEqual(follow_send.resolve_group_chat_id("中文群", loop_home=self.home), ("chat_target_03", True))
        self.assertEqual(follow_send.resolve_group_chat_id("unmapped-g", loop_home=self.home), ("unmapped-g", False))

        # Invalid alias files must raise ValidationError
        bad_docs = (
            "aliases:\n  group-r1: 12345\n",
            "aliases:\n  group-r1: true\n",
            "aliases:\n  group-r1: \"\"\n",
            "aliases:\n  \"\": chat_target_01\n",
            "aliases:\n  group-r1: \"bad\\nline\"\n",
            "aliases:\n  - list_not_map\n",
            "unknown_top:\n  a: b\n",
            "not_even_yaml_line\n",
        )
        for bad in bad_docs:
            with self.subTest(bad_yaml=bad):
                alias_path.write_text(bad, encoding="utf-8")
                with self.assertRaises(ValidationError):
                    follow_send.load_group_aliases(loop_home=self.home)

    def test_check_reply_sha256_ticket_cross_group_and_readonly_zero_side_effect(self) -> None:
        from xxn_lite_loop import follow_send
        import hashlib

        expected_sha = hashlib.sha256(self.reply_file.read_bytes()).hexdigest()

        # 1) Read-only role (`阶段`) returns ok + reply_sha256 but writes ZERO ticket / state dir
        res_stage = self._run_cli(
            "check-reply", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--json",
            cwd=self.stage_dir,
        )
        self.assertEqual(res_stage.returncode, 0, res_stage.stderr)
        data_stage = json.loads(res_stage.stdout)
        self.assertTrue(data_stage["ok"])
        self.assertEqual(data_stage["reply_sha256"], expected_sha)
        self.assertEqual(data_stage["group"], "group-r1")
        self.assertFalse(data_stage["precheck_cached"])
        self.assertFalse((self.home / "state" / follow_send.FOLLOW_PRECHECK_CACHE_FILENAME).exists())

        # 2) Cross-group `--group` mismatch against ledger `follow_group` fails ok=False and writes NO ticket
        res_cross = self._run_cli(
            "check-reply", "--issue", "team/api#1", "--group", "other-group", "--file", str(self.reply_file), "--json",
            cwd=self.follow_dir,
        )
        self.assertEqual(res_cross.returncode, 1, res_cross.stdout)
        data_cross = json.loads(res_cross.stdout)
        self.assertFalse(data_cross["ok"])
        self.assertFalse(data_cross["precheck_cached"])
        self.assertFalse((self.home / "state" / follow_send.FOLLOW_PRECHECK_CACHE_FILENAME).exists())

        # 3) Valid `跟进` session without explicit `--group` binds ledger `follow_group` and caches ticket
        res_ok = self._run_cli(
            "check-reply", "--issue", "team/api#1", "--file", str(self.reply_file), "--json",
            cwd=self.follow_dir,
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        data_ok = json.loads(res_ok.stdout)
        self.assertTrue(data_ok["ok"])
        self.assertEqual(data_ok["group"], "group-r1")
        self.assertEqual(data_ok["reply_sha256"], expected_sha)
        self.assertTrue(data_ok["precheck_cached"])
        self.assertIsNotNone(
            follow_send.verify_follow_precheck_ticket("team/api#1", "group-r1", "normal", expected_sha, loop_home=self.home)
        )

    def test_follow_send_positive_transport_cmd_and_transport_fn_zero_git_writes(self) -> None:
        from xxn_lite_loop import follow_send

        (self.home / follow_send.GROUP_ALIASES_FILENAME).write_text(
            "aliases:\n  group-r1: chat_mapped_r1\n", encoding="utf-8"
        )
        chk = self._run_cli(
            "check-reply", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "normal", "--json",
            cwd=self.follow_dir,
        )
        self.assertEqual(chk.returncode, 0, chk.stderr)
        sha = json.loads(chk.stdout)["reply_sha256"]

        comments_before = len(FakeForge(self.store_path).get_issue("team/api#1")["comments"])
        write_log_path = self.home / "write-log.jsonl"
        capture_path = self.root / "captured.json"
        transport_cmd = f'"{sys.executable}" "{self.transport_script}"' if os.name == "nt" else f"{sys.executable} {self.transport_script}"

        # Send using uppercase sha256 to verify case-insensitive normalization
        snd = self._run_cli(
            "send",
            "--issue", "team/api#1",
            "--group", "group-r1",
            "--file", str(self.reply_file),
            "--scenario", "normal",
            "--expected-sha256", sha.upper(),
            "--json",
            cwd=self.follow_dir,
            extra_env={
                "XXN_LOOP_FOLLOW_TRANSPORT_CMD": transport_cmd,
                "MOCK_TRANSPORT_CAPTURE": str(capture_path),
            },
        )
        self.assertEqual(snd.returncode, 0, snd.stderr)
        snd_data = json.loads(snd.stdout)
        self.assertTrue(snd_data["ok"])
        self.assertEqual(snd_data["issue"], "team/api#1")
        self.assertEqual(snd_data["group"], "group-r1")
        self.assertEqual(snd_data["resolved_chat_id"], "chat_mapped_r1")
        self.assertEqual(snd_data["msg_id"], "msg_mock_001")
        self.assertEqual(snd_data["reply_sha256"], sha)
        self.assertEqual(snd_data["scenario"], "normal")
        self.assertTrue(snd_data["alias_matched"])

        # Verify payload passed to neutral transport command
        captured = json.loads(capture_path.read_text(encoding="utf-8"))
        self.assertEqual(captured["resolved_chat_id"], "chat_mapped_r1")
        self.assertEqual(captured["reply_sha256"], sha)
        self.assertEqual(captured["text"], self.reply_text)

        # Verify atomic send log entry & ZERO Git / write-log writes
        log_path = self.home / "state" / follow_send.FOLLOW_SEND_LOG_FILENAME
        log_lines = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(log_lines), 1)
        self.assertEqual(
            set(log_lines[0].keys()),
            {"issue", "group", "resolved_chat_id", "msg_id", "reply_sha256", "scenario", "at"},
        )
        self.assertEqual(log_lines[0]["msg_id"], "msg_mock_001")
        self.assertEqual(len(FakeForge(self.store_path).get_issue("team/api#1")["comments"]), comments_before)
        self.assertFalse(write_log_path.exists())

        # Ticket is single-use: consumed immediately after send, so blind replay fails without re-precheck (B5)
        self.assertIsNone(
            follow_send.verify_follow_precheck_ticket(
                "team/api#1", "group-r1", "normal", sha, resolved_chat_id="chat_mapped_r1", loop_home=self.home
            )
        )
        # Re-issue precheck ticket, then verify direct Python `transport_fn` path (from `搭档` role)
        chk2 = self._run_cli(
            "check-reply", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "normal", "--json",
            cwd=self.partner_dir,
        )
        self.assertEqual(chk2.returncode, 0, chk2.stderr)
        from xxn_lite_loop.action_recheck import fold_issue_for_command

        seen: list[dict[str, object]] = []
        ns = SimpleNamespace(
            follow_action="send",
            issue="team/api#1",
            group="group-r1",
            file=str(self.reply_file),
            scenario="normal",
            expected_sha256=sha,
            json=True,
        )
        prev = os.getcwd()
        try:
            os.chdir(self.partner_dir)
            with patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = follow_mod.cmd_follow(
                        ns,
                        FakeForge(self.store_path),
                        self.cfg,
                        file_lock_fn=file_lock,
                        fold_issue_fn=fold_issue_for_command,
                        transport_fn=lambda p: (seen.append(dict(p)), {"msg_id": "msg_fn_002"})[1],
                    )
        finally:
            os.chdir(prev)
        self.assertEqual(rc, 0)
        self.assertEqual(len(seen), 1)
        self.assertEqual(json.loads(buf.getvalue())["msg_id"], "msg_fn_002")
        self.assertEqual(len(log_path.read_text(encoding="utf-8").splitlines()), 2)

    def test_follow_send_all_negative_guards_block_and_never_write_log(self) -> None:
        from xxn_lite_loop import follow_send

        chk = self._run_cli(
            "check-reply", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "normal", "--json",
            cwd=self.follow_dir,
        )
        self.assertEqual(chk.returncode, 0, chk.stderr)
        sha = json.loads(chk.stdout)["reply_sha256"]
        transport_cmd = f'"{sys.executable}" "{self.transport_script}"' if os.name == "nt" else f"{sys.executable} {self.transport_script}"
        send_log = self.home / "state" / follow_send.FOLLOW_SEND_LOG_FILENAME
        zero_count_file = self.root / "zero_transport_calls.log"
        base_env = {"XXN_LOOP_FOLLOW_TRANSPORT_CMD": transport_cmd, "MOCK_TRANSPORT_COUNT": str(zero_count_file)}

        # 1) Missing --expected-sha256 -> argparse error rc=2
        r_missing = self._run_cli(
            "send", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "normal",
            cwd=self.follow_dir,
            extra_env=base_env,
        )
        self.assertEqual(r_missing.returncode, 2)

        # 2) Malformed --expected-sha256 -> ValidationError rc=1
        r_badhex = self._run_cli(
            "send", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "normal",
            "--expected-sha256", "not-hex",
            cwd=self.follow_dir,
            extra_env=base_env,
        )
        self.assertEqual(r_badhex.returncode, 1)
        self.assertIn("64 位", r_badhex.stderr)

        # 3) Tamper 1 byte after precheck -> blocked
        tampered = self.root / "tampered.md"
        tampered.write_bytes((self.reply_text + " ").encode("utf-8"))
        r_tamper = self._run_cli(
            "send", "--issue", "team/api#1", "--group", "group-r1", "--file", str(tampered), "--scenario", "normal",
            "--expected-sha256", sha,
            cwd=self.follow_dir,
            extra_env=base_env,
        )
        self.assertEqual(r_tamper.returncode, 1)
        self.assertIn("哈希校验失败", r_tamper.stderr)

        # 4) Unchecked file (valid sha256 matching file, but NO precheck ticket) -> blocked
        import hashlib

        tampered_sha = hashlib.sha256(tampered.read_bytes()).hexdigest()
        r_noticket = self._run_cli(
            "send", "--issue", "team/api#1", "--group", "group-r1", "--file", str(tampered), "--scenario", "normal",
            "--expected-sha256", tampered_sha,
            cwd=self.follow_dir,
            extra_env=base_env,
        )
        self.assertEqual(r_noticket.returncode, 1)
        self.assertIn("预检票据", r_noticket.stderr)

        # 5) Wrong `--group` mismatch against ledger `follow_group` -> blocked
        r_grp = self._run_cli(
            "send", "--issue", "team/api#1", "--group", "other-group", "--file", str(self.reply_file), "--scenario", "normal",
            "--expected-sha256", sha,
            cwd=self.follow_dir,
            extra_env=base_env,
        )
        self.assertEqual(r_grp.returncode, 1)
        self.assertIn("跟进群", r_grp.stderr)

        # 6) Swapped `--scenario` -> blocked (no ticket for need-confirm)
        r_scn = self._run_cli(
            "send", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "need-confirm",
            "--expected-sha256", sha,
            cwd=self.follow_dir,
            extra_env=base_env,
        )
        self.assertEqual(r_scn.returncode, 1)
        self.assertIn("预检票据", r_scn.stderr)

        # 7) Unauthorized role (`阶段`) & cross-issue follow session -> blocked
        r_stage = self._run_cli(
            "send", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "normal",
            "--expected-sha256", sha,
            cwd=self.stage_dir,
            extra_env=base_env,
        )
        self.assertEqual(r_stage.returncode, 1)
        self.assertIn("禁止执行 loop follow send", r_stage.stderr)

        r_cross_iss = self._run_cli(
            "send", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "normal",
            "--expected-sha256", sha,
            cwd=self.other_follow_dir,
            extra_env=base_env,
        )
        self.assertEqual(r_cross_iss.returncode, 1)
        self.assertIn("跨需求", r_cross_iss.stderr)
        self.assertFalse(zero_count_file.exists(), "Pre-transport guards (1-7) MUST invoke transport 0 times")

        # 8) Transport non-zero exit & missing msg_id -> blocked and ZERO send log written
        # Re-issue precheck ticket before each mode since tickets are consumed atomically before dispatch (R2-02)
        tr_count_file = self.root / "transport_err_calls.log"
        for mode, exit_code, err_hint in (("fail", 1, "非零退出码"), ("no_id", 3, "msg_id")):
            chk_m = self._run_cli(
                "check-reply", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "normal", "--json",
                cwd=self.follow_dir,
            )
            self.assertEqual(chk_m.returncode, 0, chk_m.stderr)
            r_tr = self._run_cli(
                "send", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "normal",
                "--expected-sha256", sha,
                cwd=self.follow_dir,
                extra_env={
                    "XXN_LOOP_FOLLOW_TRANSPORT_CMD": transport_cmd,
                    "MOCK_TRANSPORT_MODE": mode,
                    "MOCK_TRANSPORT_COUNT": str(tr_count_file),
                },
            )
            self.assertEqual(r_tr.returncode, exit_code, r_tr.stderr)
            self.assertIn(err_hint, r_tr.stderr)
        self.assertEqual(len(tr_count_file.read_text(encoding="utf-8").splitlines()), 2)

        # Re-issue a fresh ticket so cases 9 & 10 genuinely test follow-stopped / brief-stopped guards
        chk_tail = self._run_cli(
            "check-reply", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "normal", "--json",
            cwd=self.follow_dir,
        )
        self.assertEqual(chk_tail.returncode, 0, chk_tail.stderr)

        # 9) Follow stopped (`follow(停)`) -> blocked
        self._add_record(
            {"v": 1, "kind": "follow", "key": "follow:停:2", "by": "搭档", "action": "停", "group": "group-r1"},
            "停止跟进",
        )
        r_stopped_follow = self._run_cli(
            "send", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "normal",
            "--expected-sha256", sha,
            cwd=self.follow_dir,
            extra_env=base_env,
        )
        self.assertEqual(r_stopped_follow.returncode, 1)
        self.assertIn("未处于开启状态", r_stopped_follow.stderr)

        # 10) Re-enable follow, then mark brief `stopped:brief:跟进#1` -> blocked for follow session
        self._add_record(
            {"v": 1, "kind": "follow", "key": "follow:开始:3", "by": "搭档", "action": "开始", "group": "group-r1"},
            "重新开始跟进",
        )
        self._add_record(
            {
                "v": 1,
                "kind": "stopped",
                "key": "stopped:brief:跟进#1",
                "by": "调度",
                "stage": "跟进",
                "attempt": 1,
                "brief": "brief:跟进#1",
                "refs": ["brief:跟进#1"],
                "reason": "停跟",
            },
            "简报已停",
        )
        r_stopped_brief = self._run_cli(
            "send", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "normal",
            "--expected-sha256", sha,
            cwd=self.follow_dir,
            extra_env=base_env,
        )
        self.assertEqual(r_stopped_brief.returncode, 1)
        self.assertIn("stopped", r_stopped_brief.stderr)

        self.assertFalse(zero_count_file.exists(), "Negative guards (1-7, 9-10) MUST invoke offline transport 0 times")
        self.assertFalse(send_log.exists(), "Negative cases must NEVER write follow-send-log.jsonl")

    def test_follow_send_b1_b2_forge_isolation_and_pause_blocks(self) -> None:
        from xxn_lite_loop import follow_send
        from xxn_lite_loop.action_recheck import fold_issue_for_command

        class _MockRealForge:
            """Non-FakeForge stand-in representing a real remote forge backend."""

            def __init__(self, inner: FakeForge) -> None:
                self._inner = inner

            def refresh(self) -> None:
                self._inner.refresh()

            def get_issue(self, issue_ref: str) -> dict[str, object]:
                return self._inner.get_issue(issue_ref)

            def local_fallback_dir(self) -> Path | None:
                return self._inner.local_fallback_dir()

        (self.home / follow_send.GROUP_ALIASES_FILENAME).write_text(
            "aliases:\n  group-r1: chat_real_01\n", encoding="utf-8"
        )
        chk = self._run_cli(
            "check-reply", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "normal", "--json",
            cwd=self.outside_dir,
        )
        self.assertEqual(chk.returncode, 0, chk.stderr)
        sha = json.loads(chk.stdout)["reply_sha256"]

        ns = SimpleNamespace(
            follow_action="send",
            issue="team/api#1",
            group="group-r1",
            file=str(self.reply_file),
            scenario="normal",
            expected_sha256=sha,
            json=True,
        )

        # B1: FakeForge without transport_fn or XXN_LOOP_FOLLOW_TRANSPORT_CMD MUST reject and NEVER touch lark-cli
        prev = os.getcwd()
        try:
            os.chdir(self.outside_dir)
            with patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                os.environ.pop("XXN_LOOP_FOLLOW_TRANSPORT_CMD", None)
                with patch("xxn_lite_loop.follow_send.subprocess.run") as mock_run:
                    with self.assertRaisesRegex(ValidationError, "模拟账本"):
                        follow_mod.cmd_follow(
                            ns,
                            FakeForge(self.store_path),
                            self.cfg,
                            file_lock_fn=file_lock,
                            fold_issue_fn=fold_issue_for_command,
                        )
                    mock_run.assert_not_called()

                # B2 + N1: Real forge MUST reject XXN_LOOP_FOLLOW_TRANSPORT_CMD (including empty or whitespace) with 0 subprocess calls
                real_forge = _MockRealForge(FakeForge(self.store_path))
                for forbidden_val in (f"{sys.executable} {self.transport_script}", "", "   "):
                    with self.subTest(forbidden_transport_env=forbidden_val):
                        with patch.dict(os.environ, {"XXN_LOOP_FOLLOW_TRANSPORT_CMD": forbidden_val}, clear=False):
                            with patch("xxn_lite_loop.follow_send.subprocess.run") as mock_run_b2:
                                with self.assertRaisesRegex(ValidationError, "XXN_LOOP_FOLLOW_TRANSPORT_CMD"):
                                    follow_mod.cmd_follow(
                                        ns,
                                        real_forge,
                                        self.cfg,
                                        file_lock_fn=file_lock,
                                        fold_issue_fn=fold_issue_for_command,
                                    )
                                mock_run_b2.assert_not_called()

                # Real forge uses the executable in an absolute PATH directory and sends binary stdin.
                fake_proc = SimpleNamespace(returncode=0, stdout=json.dumps({"message_id": "om_real_999"}).encode("utf-8"), stderr=b"")
                bin_dir = self.root / "bin"
                bin_dir.mkdir()
                resolved_exe = bin_dir / ("lark-cli.CMD" if os.name == "nt" else "lark-cli")
                resolved_exe.touch()
                resolved_exe.chmod(0o755)
                with (
                    patch.dict(os.environ, {"PATH": str(bin_dir), "PATHEXT": ".COM;.EXE;.BAT;.CMD"}),
                    patch("xxn_lite_loop.follow_send.subprocess.run", return_value=fake_proc) as mock_run_real,
                ):
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = follow_mod.cmd_follow(
                            ns,
                            real_forge,
                            self.cfg,
                            file_lock_fn=file_lock,
                            fold_issue_fn=fold_issue_for_command,
                        )
        finally:
            os.chdir(prev)
        self.assertEqual(rc, 0)
        mock_run_real.assert_called_once()
        called_argv = mock_run_real.call_args.args[0]
        self.assertEqual(called_argv[:7], [str(resolved_exe), "im", "+messages-send", "--as", "bot", "--chat-id", "chat_real_01"])
        self.assertEqual(called_argv[7], "--idempotency-key")
        self.assertTrue(called_argv[8].startswith("loop-"))
        self.assertLessEqual(len(called_argv[8]), 50)
        self.assertEqual(called_argv[9:], ["--text", "-", "--format", "json"])
        self.assertEqual(mock_run_real.call_args.kwargs["input"], self.reply_file.read_bytes())
        self.assertFalse(mock_run_real.call_args.kwargs["text"])
        self.assertEqual(json.loads(buf.getvalue())["msg_id"], "om_real_999")

        # A missing PATH executable blocks dispatch before consuming the ticket, even with cwd candidates.
        chk_fb = self._run_cli(
            "check-reply", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "normal", "--json",
            cwd=self.outside_dir,
        )
        self.assertEqual(chk_fb.returncode, 0, chk_fb.stderr)
        resolved_exe.unlink()
        for name in ("lark-cli", "lark-cli.cmd", "lark-cli.exe"):
            candidate = self.outside_dir / name
            candidate.touch()
            candidate.chmod(0o755)
        prev = os.getcwd()
        try:
            os.chdir(self.outside_dir)
            with patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                os.environ.pop("XXN_LOOP_FOLLOW_TRANSPORT_CMD", None)
                for path in (".", str(bin_dir)):
                    with (
                        self.subTest(path=path),
                        patch.dict(os.environ, {"PATH": path, "PATHEXT": ".COM;.EXE;.BAT;.CMD"}),
                        patch("xxn_lite_loop.follow_send.subprocess.run") as mock_run_missing,
                    ):
                        with self.assertRaisesRegex(ValidationError, "未在系统 PATH 中找到 lark-cli"):
                            follow_mod.cmd_follow(
                                ns,
                                real_forge,
                                self.cfg,
                                file_lock_fn=file_lock,
                                fold_issue_fn=fold_issue_for_command,
                            )
                        mock_run_missing.assert_not_called()
        finally:
            os.chdir(prev)
        self.assertIsNotNone(follow_send.verify_follow_precheck_ticket(
            "team/api#1", "group-r1", "normal", sha, resolved_chat_id="chat_real_01", loop_home=self.home,
        ))

        # `run(off)` blocks send even when `follow(开始)` is latest toggle
        self._add_record({"v": 1, "kind": "run", "key": "run:2", "by": "搭档", "state": "off"}, "暂停")
        prev = os.getcwd()
        try:
            os.chdir(self.outside_dir)
            with patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                with self.assertRaisesRegex(ValidationError, "已停"):
                    follow_mod.cmd_follow(
                        ns,
                        FakeForge(self.store_path),
                        self.cfg,
                        file_lock_fn=file_lock,
                        fold_issue_fn=fold_issue_for_command,
                        transport_fn=lambda _: {"msg_id": "should_not_run"},
                    )
        finally:
            os.chdir(prev)

    def test_follow_send_b4_alias_rebind_invalidates_precheck_ticket(self) -> None:
        from xxn_lite_loop import follow_send
        from xxn_lite_loop.action_recheck import fold_issue_for_command

        alias_file = self.home / follow_send.GROUP_ALIASES_FILENAME
        alias_file.write_text("aliases:\n  group-r1: chat_orig_01\n", encoding="utf-8")
        chk = self._run_cli(
            "check-reply", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "normal", "--json",
            cwd=self.follow_dir,
        )
        self.assertEqual(chk.returncode, 0, chk.stderr)
        sha = json.loads(chk.stdout)["reply_sha256"]

        # Rebind alias to a different chat_id AFTER precheck
        alias_file.write_text("aliases:\n  group-r1: chat_rebound_02\n", encoding="utf-8")

        calls: list[dict[str, object]] = []
        ns = SimpleNamespace(
            follow_action="send",
            issue="team/api#1",
            group="group-r1",
            file=str(self.reply_file),
            scenario="normal",
            expected_sha256=sha,
            json=True,
        )
        prev = os.getcwd()
        try:
            os.chdir(self.follow_dir)
            with patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                with self.assertRaisesRegex(ValidationError, "预检票据"):
                    follow_mod.cmd_follow(
                        ns,
                        FakeForge(self.store_path),
                        self.cfg,
                        file_lock_fn=file_lock,
                        fold_issue_fn=fold_issue_for_command,
                        transport_fn=lambda p: (calls.append(dict(p)), {"msg_id": "should_not_send"})[1],
                    )
        finally:
            os.chdir(prev)
        self.assertEqual(calls, [], "Rebound alias MUST block before transport is called")

        # R2-01: Queued lock race — alias still points to chat_orig_01 BEFORE lock acquisition,
        # then is rebound to chat_rebound_while_queued_03 while waiting for the send lock.
        # Lock-held re-resolution + 5-tuple ticket check MUST reject with 0 transport calls.
        alias_file.write_text("aliases:\n  group-r1: chat_orig_01\n", encoding="utf-8")
        rebound_hook_ran = False

        def _rebind_on_send_lock(lock_path: Path):
            nonlocal rebound_hook_ran
            if lock_path.name == ".follow-send-log.lock" and not rebound_hook_ran:
                rebound_hook_ran = True
                alias_file.write_text("aliases:\n  group-r1: chat_rebound_while_queued_03\n", encoding="utf-8")
            return file_lock(lock_path)

        queued_calls: list[dict[str, object]] = []
        prev = os.getcwd()
        try:
            os.chdir(self.follow_dir)
            with patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                with self.assertRaisesRegex(ValidationError, "预检票据"):
                    follow_mod.cmd_follow(
                        ns,
                        FakeForge(self.store_path),
                        self.cfg,
                        file_lock_fn=_rebind_on_send_lock,
                        fold_issue_fn=fold_issue_for_command,
                        transport_fn=lambda p: (queued_calls.append(dict(p)), {"msg_id": "should_not_send_queued"})[1],
                    )
        finally:
            os.chdir(prev)
        self.assertTrue(rebound_hook_ran, "Send lock hook must have triggered alias rebind")
        self.assertEqual(queued_calls, [], "Queued send MUST re-resolve alias under lock and invoke transport 0 times")

    def test_follow_send_unknown_outcome_returns_rc3_and_consumes_ticket(self) -> None:
        from xxn_lite_loop import follow_send

        (self.home / follow_send.GROUP_ALIASES_FILENAME).write_text(
            "aliases:\n  group-r1: chat_alias_01\n", encoding="utf-8",
        )
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.follow_dir)
        self.enterContext(patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}))
        os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
        os.environ.pop(follow_send.FOLLOW_TRANSPORT_CMD_ENV, None)
        target_args = ["--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "normal", "--json"]
        timeout = subprocess.TimeoutExpired("test-transport", 60)
        interrupted_rc = 0xC000013A if os.name == "nt" else -15
        lark_network_failure = subprocess.CompletedProcess([], 4, b"", b'{"ok":false,"error":{"type":"network"}}')
        cases = (
            ("default timeout", False, timeout, None),
            ("offline timeout", True, timeout, None),
            ("interrupted connection", False, ConnectionResetError("connection reset"), None),
            ("interrupted process", False, None, subprocess.CompletedProcess([], interrupted_rc, b"", b"")),
            ("lark network failure", False, None, lark_network_failure),
            ("invalid JSON", False, None, subprocess.CompletedProcess([], 0, b"invalid JSON", b"")),
            ("missing message ID", False, None, subprocess.CompletedProcess([], 0, b'{"ok":true}', b"")),
            ("JSON scalar", False, None, subprocess.CompletedProcess([], 0, b'"ok"', b"")),
        )
        for label, is_simulated, failure, completed in cases:
            with self.subTest(label=label):
                checked = self._run_cli("check-reply", *target_args, cwd=self.follow_dir)
                self.assertEqual(checked.returncode, 0, checked.stderr)
                sha = json.loads(checked.stdout)["reply_sha256"]
                out, err = io.StringIO(), io.StringIO()
                transport_env = {}
                if is_simulated:
                    transport_env[follow_send.FOLLOW_TRANSPORT_CMD_ENV] = f'"{sys.executable}" "{self.transport_script}"'
                with (
                    patch.dict(os.environ, transport_env),
                    patch.object(follow_send, "_is_simulated_forge", return_value=is_simulated),
                    patch.object(follow_send, "_resolve_executable_on_path", return_value=str(self.root / "lark-cli")),
                    patch.object(follow_send.subprocess, "run", side_effect=failure, return_value=completed) as run,
                    redirect_stdout(out),
                    redirect_stderr(err),
                ):
                    rc = loop_mod.main([
                        "--store", str(self.store_path), "--config", str(self.cfg_path),
                        "follow", "send", *target_args, "--expected-sha256", sha,
                    ])

                self.assertEqual(rc, 3, err.getvalue())
                payload = json.loads(out.getvalue())
                self.assertEqual(payload["status"], "待重试")
                self.assertEqual(payload["exit_code"], 3)
                self.assertEqual(payload["stage"], "B")
                self.assertEqual(payload["issue"], "team/api#1")
                self.assertIs(payload["outcome_unknown"], True)
                self.assertEqual(payload["group"], "group-r1")
                self.assertEqual(payload["resolved_chat_id"], "chat_alias_01")
                self.assertEqual(payload["reply_sha256"], sha)
                self.assertEqual(payload["scenario"], "normal")
                run.assert_called_once()
                if is_simulated:
                    sent_key = json.loads(run.call_args.kwargs["input"])["idempotency_key"]
                else:
                    argv = run.call_args.args[0]
                    sent_key = argv[argv.index("--idempotency-key") + 1]
                self.assertTrue(sent_key)
                self.assertEqual(payload["idempotency_key"], sent_key)
                self.assertIn(sent_key, payload["recovery"])
                self.assertIn("请先核对目标群", payload["recovery"])
                self.assertIn("若已发出请勿重发", payload["recovery"])
                self.assertIn("确认未发出后再重新执行 `loop follow check-reply` 与 `loop follow send`", payload["recovery"])
                self.assertIsNone(follow_send.verify_follow_precheck_ticket(
                    "team/api#1", "group-r1", "normal", sha, resolved_chat_id="chat_alias_01", loop_home=self.home,
                ))
                self.assertFalse((self.home / "state" / follow_send.FOLLOW_SEND_LOG_FILENAME).exists())

    def test_follow_send_b5_readonly_state_blocks_before_send_and_receipt_failure_returns_rc4(self) -> None:
        import stat
        from xxn_lite_loop import follow_send, loop as loop_mod
        from xxn_lite_loop.action_recheck import fold_issue_for_command

        chk = self._run_cli(
            "check-reply", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "normal", "--json",
            cwd=self.follow_dir,
        )
        self.assertEqual(chk.returncode, 0, chk.stderr)
        sha = json.loads(chk.stdout)["reply_sha256"]

        state_dir = self.home / "state"
        self.assertTrue(state_dir.is_dir())
        ns = SimpleNamespace(
            follow_action="send",
            issue="team/api#1",
            group="group-r1",
            file=str(self.reply_file),
            scenario="normal",
            expected_sha256=sha,
            json=True,
        )

        # B5-1: Read-only state dir blocks BEFORE transport (0 transport calls)
        if os.name != "nt" and os.geteuid() != 0:
            calls: list[dict[str, object]] = []
            prev = os.getcwd()
            try:
                os.chmod(state_dir, stat.S_IRUSR | stat.S_IXUSR)
                os.chdir(self.follow_dir)
                with patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                    os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                    with self.assertRaisesRegex(ValidationError, "不可写"):
                        follow_mod.cmd_follow(
                            ns,
                            FakeForge(self.store_path),
                            self.cfg,
                            file_lock_fn=file_lock,
                            fold_issue_fn=fold_issue_for_command,
                            transport_fn=lambda p: (calls.append(dict(p)), {"msg_id": "should_not_send"})[1],
                        )
            finally:
                os.chmod(state_dir, 0o755)
                os.chdir(prev)
            self.assertEqual(calls, [], "Read-only state dir MUST block before transport")

        # R2-03-1: Existing send log is unreadable (write-only 0o200 / PermissionError) or corrupt UTF-8
        # -> blocked BEFORE transport with 0 transport calls (ticket remains intact)
        send_log = state_dir / follow_send.FOLLOW_SEND_LOG_FILENAME
        send_log.write_text('{"msg_id":"old_1"}\n', encoding="utf-8")
        unreadable_calls: list[dict[str, object]] = []
        prev = os.getcwd()
        try:
            os.chdir(self.follow_dir)
            with patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                if os.name != "nt" and os.geteuid() != 0:
                    try:
                        os.chmod(send_log, 0o200)
                        with self.assertRaisesRegex(ValidationError, "不可读/不可写"):
                            follow_mod.cmd_follow(
                                ns,
                                FakeForge(self.store_path),
                                self.cfg,
                                file_lock_fn=file_lock,
                                fold_issue_fn=fold_issue_for_command,
                                transport_fn=lambda p: (unreadable_calls.append(dict(p)), {"msg_id": "no"})[1],
                            )
                    finally:
                        os.chmod(send_log, 0o644)
                # Cross-platform unreadable probe test (covers Windows as well)
                real_read_bytes = Path.read_bytes

                def _deny_send_log_read(path_self: Path) -> bytes:
                    if path_self.resolve() == send_log.resolve():
                        raise PermissionError("simulated write-only send log")
                    return real_read_bytes(path_self)

                with patch.object(Path, "read_bytes", _deny_send_log_read):
                    with self.assertRaisesRegex(ValidationError, "不可读/不可写"):
                        follow_mod.cmd_follow(
                            ns,
                            FakeForge(self.store_path),
                            self.cfg,
                            file_lock_fn=file_lock,
                            fold_issue_fn=fold_issue_for_command,
                            transport_fn=lambda p: (unreadable_calls.append(dict(p)), {"msg_id": "no"})[1],
                        )

                # Invalid UTF-8 bytes in existing send log -> blocked BEFORE transport
                send_log.write_bytes(b'{"msg_id":"ok"}\n\xff\xfe\x00')
                with self.assertRaisesRegex(ValidationError, "不可读/不可写"):
                    follow_mod.cmd_follow(
                        ns,
                        FakeForge(self.store_path),
                        self.cfg,
                        file_lock_fn=file_lock,
                        fold_issue_fn=fold_issue_for_command,
                        transport_fn=lambda p: (unreadable_calls.append(dict(p)), {"msg_id": "no"})[1],
                    )
        finally:
            send_log.unlink(missing_ok=True)
            os.chdir(prev)
        self.assertEqual(unreadable_calls, [], "Unreadable or corrupt UTF-8 send log MUST block before transport")

        # R2-02-pre: If pre-dispatch ticket consumption raises OSError (disk full), abort BEFORE transport (0 calls)
        pre_consume_calls: list[dict[str, object]] = []
        prev = os.getcwd()
        try:
            os.chdir(self.follow_dir)
            with patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                with patch("xxn_lite_loop.follow_send.consume_follow_precheck_ticket", side_effect=OSError("disk full on ticket consume")):
                    with self.assertRaisesRegex(ValidationError, "消耗预检票据失败"):
                        follow_mod.cmd_follow(
                            ns,
                            FakeForge(self.store_path),
                            self.cfg,
                            file_lock_fn=file_lock,
                            fold_issue_fn=fold_issue_for_command,
                            transport_fn=lambda p: (pre_consume_calls.append(dict(p)), {"msg_id": "no"})[1],
                        )
        finally:
            os.chdir(prev)
        self.assertEqual(pre_consume_calls, [], "Pre-dispatch ticket consume OSError MUST abort with 0 transport calls")

        # B5-2 + R2-02 + R2-03-2: Transport returns msg_id, then follow-send-log.jsonl persistence raises
        # OSError OR UnicodeDecodeError -> BOTH return rc=4 with sent=True + exact msg_id, AND ticket is ALREADY consumed
        transport_cmd = f'"{sys.executable}" "{self.transport_script}"' if os.name == "nt" else f"{sys.executable} {self.transport_script}"
        for exc_label, exc_obj in (
            ("oserror", OSError("simulated disk full")),
            ("unicode_decode", UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")),
        ):
            with self.subTest(post_send_log_error=exc_label):
                chk_e = self._run_cli(
                    "check-reply", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "normal", "--json",
                    cwd=self.follow_dir,
                )
                self.assertEqual(chk_e.returncode, 0, chk_e.stderr)
                out_buf, err_buf = io.StringIO(), io.StringIO()
                prev = os.getcwd()
                try:
                    os.chdir(self.follow_dir)
                    with patch.dict(
                        os.environ,
                        {"XXN_LOOP_HOME": str(self.home), "XXN_LOOP_FOLLOW_TRANSPORT_CMD": transport_cmd},
                        clear=False,
                    ):
                        os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                        with patch("xxn_lite_loop.follow_send.append_follow_send_log", side_effect=exc_obj):
                            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                                rc = loop_mod.main([
                                    "--store", str(self.store_path),
                                    "--config", str(self.cfg_path),
                                    "follow", "send",
                                    "--issue", "team/api#1",
                                    "--group", "group-r1",
                                    "--file", str(self.reply_file),
                                    "--scenario", "normal",
                                    "--expected-sha256", sha,
                                    "--json",
                                ])
                finally:
                    os.chdir(prev)
                self.assertEqual(rc, 4, err_buf.getvalue())
                payload = json.loads(out_buf.getvalue().strip())
                self.assertTrue(payload["sent"])
                self.assertTrue(payload["receipt_write_failed"])
                self.assertEqual(payload["msg_id"], "msg_mock_001")
                self.assertEqual(payload["stage"], "B")
                self.assertEqual(payload["exit_code"], 4)
                self.assertIn("msg_mock_001", payload["recovery"])

                # Precheck ticket MUST already be consumed before transport, so blind retry is blocked with 0 calls
                self.assertIsNone(
                    follow_send.verify_follow_precheck_ticket(
                        "team/api#1", "group-r1", "normal", sha, resolved_chat_id="group-r1", loop_home=self.home
                    )
                )
                retry_calls: list[dict[str, object]] = []
                prev = os.getcwd()
                try:
                    os.chdir(self.follow_dir)
                    with patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                        os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                        with self.assertRaisesRegex(ValidationError, "预检票据"):
                            follow_mod.cmd_follow(
                                ns,
                                FakeForge(self.store_path),
                                self.cfg,
                                file_lock_fn=file_lock,
                                fold_issue_fn=fold_issue_for_command,
                                transport_fn=lambda p: (retry_calls.append(dict(p)), {"msg_id": "dup_send"})[1],
                            )
                finally:
                    os.chdir(prev)
                self.assertEqual(retry_calls, [])

        # R2-02 real filesystem read-only simulation: directory becomes read-only at the exact moment transport succeeds;
        # even after restoring directory write permission, retrying with same reply_sha256 is rejected with 0 extra sends!
        if os.name != "nt" and os.geteuid() != 0:
            from xxn_lite_loop.commit_errors import CommitStageError

            chk_ro = self._run_cli(
                "check-reply", "--issue", "team/api#1", "--group", "group-r1", "--file", str(self.reply_file), "--scenario", "normal", "--json",
                cwd=self.follow_dir,
            )
            self.assertEqual(chk_ro.returncode, 0, chk_ro.stderr)
            ro_calls: list[dict[str, object]] = []

            def _send_then_flip_state_readonly(p: dict[str, object]) -> dict[str, str]:
                ro_calls.append(dict(p))
                os.chmod(state_dir, stat.S_IRUSR | stat.S_IXUSR)
                return {"msg_id": "msg_ro_after_send"}

            prev = os.getcwd()
            try:
                os.chdir(self.follow_dir)
                with patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                    os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                    with self.assertRaises(CommitStageError) as cm_ro:
                        follow_mod.cmd_follow(
                            ns,
                            FakeForge(self.store_path),
                            self.cfg,
                            file_lock_fn=file_lock,
                            fold_issue_fn=fold_issue_for_command,
                            transport_fn=_send_then_flip_state_readonly,
                        )
                    self.assertEqual(cm_ro.exception.exit_code, 4)
                    self.assertEqual(cm_ro.exception.details.get("msg_id"), "msg_ro_after_send")
                    self.assertTrue(cm_ro.exception.details.get("sent"))
                # Restore directory write permission and attempt blind replay with same reply_sha256
                os.chmod(state_dir, 0o755)
                with patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                    os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                    with self.assertRaisesRegex(ValidationError, "预检票据"):
                        follow_mod.cmd_follow(
                            ns,
                            FakeForge(self.store_path),
                            self.cfg,
                            file_lock_fn=file_lock,
                            fold_issue_fn=fold_issue_for_command,
                            transport_fn=lambda p: (ro_calls.append(dict(p)), {"msg_id": "dup_after_restore"})[1],
                        )
            finally:
                os.chmod(state_dir, 0o755)
                os.chdir(prev)
            self.assertEqual(len(ro_calls), 1, "Restoring dir permissions after rc=4 MUST NOT allow duplicate send")

    def test_follow_send_b7_fallback_extra_commitment_blocked_in_check_and_send(self) -> None:
        import hashlib
        from xxn_lite_loop import follow_send
        from xxn_lite_loop.action_recheck import fold_issue_for_command

        for scenario in ("need-confirm", "defect-triage"):
            with self.subTest(scenario=scenario):
                phrase = follow_mod.SCENARIO_FALLBACK_PHRASES[scenario]
                smuggled = f"【门店盘点导出】12月8日上午：{phrase}明天先上线。\n"
                bad_file = self.root / f"smuggled_{scenario}.md"
                bad_file.write_bytes(smuggled.encode("utf-8"))
                bad_sha = hashlib.sha256(bad_file.read_bytes()).hexdigest()

                chk = self._run_cli(
                    "check-reply", "--issue", "team/api#1", "--group", "group-r1",
                    "--file", str(bad_file), "--scenario", scenario, "--json",
                    cwd=self.follow_dir,
                )
                self.assertEqual(chk.returncode, 1, chk.stdout)
                rep = json.loads(chk.stdout)
                self.assertFalse(rep["ok"])
                self.assertFalse(rep["checks"]["scenario_fallback"])
                self.assertFalse(rep["precheck_cached"])

                # Even if a ticket were manually injected into cache, `send` secondary check rejects with 0 transport calls
                follow_send.save_follow_precheck_ticket(
                    "team/api#1", "group-r1", scenario, bad_sha,
                    resolved_chat_id="group-r1", lock_fn=file_lock, loop_home=self.home,
                )
                calls: list[dict[str, object]] = []
                ns = SimpleNamespace(
                    follow_action="send",
                    issue="team/api#1",
                    group="group-r1",
                    file=str(bad_file),
                    scenario=scenario,
                    expected_sha256=bad_sha,
                    json=True,
                )
                prev = os.getcwd()
                try:
                    os.chdir(self.follow_dir)
                    with patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                        os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                        with self.assertRaisesRegex(ValidationError, "二次内容预检"):
                            follow_mod.cmd_follow(
                                ns,
                                FakeForge(self.store_path),
                                self.cfg,
                                file_lock_fn=file_lock,
                                fold_issue_fn=fold_issue_for_command,
                                transport_fn=lambda p: (calls.append(dict(p)), {"msg_id": "should_not_send"})[1],
                            )
                finally:
                    os.chdir(prev)
                self.assertEqual(calls, [])

    def test_follow_send_b8_crlf_fence_consistency_and_binary_stdin_pipe(self) -> None:
        import hashlib
        from xxn_lite_loop import follow_send
        from xxn_lite_loop.action_recheck import fold_issue_for_command

        # 1) 14-line fenced log block MUST fail identically under both LF and CRLF
        lf_lines = ["【门店盘点导出】12月8日上午日志如下：", "```log"] + [f"log line {i}" for i in range(14)] + ["```", ""]
        lf_bytes = "\n".join(lf_lines).encode("utf-8")
        crlf_bytes = "\r\n".join(lf_lines).encode("utf-8")
        for label, raw in (("LF", lf_bytes), ("CRLF", crlf_bytes)):
            with self.subTest(eol=label):
                f_log = self.root / f"fence14_{label}.md"
                f_log.write_bytes(raw)
                res = self._run_cli(
                    "check-reply", "--issue", "team/api#1", "--group", "group-r1", "--file", str(f_log), "--json",
                    cwd=self.follow_dir,
                )
                self.assertEqual(res.returncode, 1, res.stdout)
                rep = json.loads(res.stdout)
                self.assertFalse(rep["ok"])
                self.assertFalse(rep["checks"]["no_large_source_code"])

        # 2) Valid multi-line CRLF draft delivered via real executable `lark-cli` shim preserves exact bytes (zero \r\r\n)
        raw_crlf_reply = (
            "【门店盘点导出】12月8日上午核对说明：\r\n"
            "第一行说明门店尚未开通盘点权限。\r\n"
            "第二行说明开通权限后重新导出即可。\r\n"
        ).encode("utf-8")
        crlf_file = self.root / "valid_crlf.md"
        crlf_file.write_bytes(raw_crlf_reply)
        crlf_sha = hashlib.sha256(raw_crlf_reply).hexdigest()

        (self.home / follow_send.GROUP_ALIASES_FILENAME).write_text(
            "aliases:\n  group-r1: chat_crlf_01\n", encoding="utf-8"
        )
        chk = self._run_cli(
            "check-reply", "--issue", "team/api#1", "--group", "group-r1", "--file", str(crlf_file), "--scenario", "normal", "--json",
            cwd=self.follow_dir,
        )
        self.assertEqual(chk.returncode, 0, chk.stderr)
        self.assertEqual(json.loads(chk.stdout)["reply_sha256"], crlf_sha)

        # Build executable fake `lark-cli` shim on PATH
        shim_bin = self.root / "fake_bin"
        shim_bin.mkdir()
        captured_bin = self.root / "shim_stdin.bin"
        captured_argv = self.root / "shim_argv.json"
        shim_py = shim_bin / "fake_lark_impl.py"
        shim_py.write_text(
            "import json, os, sys\n"
            "raw = sys.stdin.buffer.read()\n"
            "open(os.environ['SHIM_BIN_OUT'], 'wb').write(raw)\n"
            "open(os.environ['SHIM_ARGV_OUT'], 'w', encoding='utf-8').write(json.dumps(sys.argv[1:]))\n"
            "print(json.dumps({'data': {'message_id': 'om_crlf_001'}}))\n",
            encoding="utf-8",
        )
        if os.name == "nt":
            shim_exe = shim_bin / "lark-cli.cmd"
            shim_exe.write_bytes(f'@echo off\r\n"{sys.executable}" "{shim_py}" %*\r\n'.encode("utf-8"))
        else:
            shim_exe = shim_bin / "lark-cli"
            shim_exe.write_text(f"#!/bin/sh\nexec \"{sys.executable}\" \"{shim_py}\" \"$@\"\n", encoding="utf-8")
            os.chmod(shim_exe, 0o755)

        class _RealForgeForCrlf:
            def __init__(self, inner: FakeForge) -> None:
                self._inner = inner

            def refresh(self) -> None:
                self._inner.refresh()

            def get_issue(self, issue_ref: str) -> dict[str, object]:
                return self._inner.get_issue(issue_ref)

            def local_fallback_dir(self) -> Path | None:
                return self._inner.local_fallback_dir()

        ns = SimpleNamespace(
            follow_action="send",
            issue="team/api#1",
            group="group-r1",
            file=str(crlf_file),
            scenario="normal",
            expected_sha256=crlf_sha,
            json=True,
        )
        prev = os.getcwd()
        try:
            os.chdir(self.follow_dir)
            new_path = f"{shim_bin}{os.pathsep}{os.environ.get('PATH', '')}"
            with patch.dict(
                os.environ,
                {
                    "XXN_LOOP_HOME": str(self.home),
                    "PATH": new_path,
                    "SHIM_BIN_OUT": str(captured_bin),
                    "SHIM_ARGV_OUT": str(captured_argv),
                },
                clear=False,
            ):
                os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                os.environ.pop("XXN_LOOP_FOLLOW_TRANSPORT_CMD", None)
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = follow_mod.cmd_follow(
                        ns,
                        _RealForgeForCrlf(FakeForge(self.store_path)),
                        self.cfg,
                        file_lock_fn=file_lock,
                        fold_issue_fn=fold_issue_for_command,
                    )
        finally:
            os.chdir(prev)

        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["msg_id"], "om_crlf_001")
        received_bytes = captured_bin.read_bytes()
        self.assertEqual(received_bytes, raw_crlf_reply)
        self.assertNotIn(b"\r\r\n", received_bytes)
        argv_list = json.loads(captured_argv.read_text(encoding="utf-8"))
        self.assertIn("--idempotency-key", argv_list)
        key_val = argv_list[argv_list.index("--idempotency-key") + 1]
        self.assertTrue(key_val.startswith("loop-"))
        self.assertLessEqual(len(key_val), 50)


if __name__ == "__main__":
    unittest.main()
