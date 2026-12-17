"""PR 3 unit tests: CLI/AI friction fixes (§3) + 4 migrated single-assertion micro-scenarios (A5, B3a-2, B2c, R3-C-Probe1b)."""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.commands_partner import cmd_design  # noqa: E402
from xxn_lite_loop.commands_query import cmd_status  # noqa: E402
from xxn_lite_loop.design_validate import validate_design_doc  # noqa: E402
from xxn_lite_loop.engine import default_workdir  # noqa: E402
from xxn_lite_loop.file_locks import file_lock  # noqa: E402
from xxn_lite_loop.follow import save_follow_poll_cursor, validate_follow_record  # noqa: E402
from xxn_lite_loop.messages import load_template  # noqa: E402
from xxn_lite_loop.record_validate import (  # noqa: E402
    check_record_role_authorization,
    validate_receipt_against_context,
    validate_record,
)
from xxn_lite_loop.retro_redact import SensitiveVocabulary, verify_redacted_for_outbound  # noqa: E402
from xxn_lite_loop.schema import ValidationError, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402
from xxn_lite_loop.write_ops import load_config, record_entry  # noqa: E402


class TestMigratedMicroScenarios(unittest.TestCase):
    """Millisecond unit replacements for A5, B3a-2, B2c, and R3-C-Probe1b."""

    def test_a5_plan_stages_forbids_stage_6(self) -> None:
        """Migrated from A5: plan.stages containing '6' must be rejected by validate_record."""
        plan_rec = {
            "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
            "at": "2026-01-01T00:00:00Z", "version": 1, "tier": "直行", "retro": True,
            "stages": [
                {"id": "3.1", "name": "交付", "task": "实现", "done_when": ["C1"]},
                {"id": "6", "name": "复盘", "task": "复盘", "done_when": ["C1"]},
            ],
            "gates": {}, "confirm": {},
        }
        with self.assertRaises(ValidationError) as ctx:
            validate_record(plan_rec, "路线禁止含6")
        self.assertIn("6", str(ctx.exception))

    def test_b3a2_plan_confirm_forbids_disabling_main_merge_confirm(self) -> None:
        """Migrated from B3a-2: plan.confirm.合并主分支='关' must be rejected by validate_record."""
        plan_rec = {
            "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
            "at": "2026-01-01T00:00:00Z", "version": 1, "tier": "直行", "retro": False,
            "stages": [{"id": "5", "name": "上线准备", "task": "上线", "done_when": ["C1"]}],
            "gates": {}, "confirm": {"合并主分支": "关"},
        }
        with self.assertRaises(ValidationError) as ctx:
            validate_record(plan_rec, "合并主分支不能为关")
        self.assertIn("合并主分支", str(ctx.exception))

    def test_b2c_stage4_receipt_with_problems_result_requires_pending_problem(self) -> None:
        """Migrated from B2c: stage 4 receipt(result='有问题') with zero pending problems must be rejected."""
        brief = {
            "v": 1, "kind": "brief", "key": "brief:4#1", "by": "调度", "stage": "4", "attempt": 1,
            "refs": [], "title": "环境验证", "session": "阶段", "done_when": ["C1"],
            "at": "2026-01-01T00:00:00Z",
        }
        receipt = {
            "v": 1, "kind": "receipt", "key": "receipt:4#1", "by": "阶段", "stage": "4", "attempt": 1,
            "refs": ["brief:4#1"], "status": "完成", "result": "有问题",
            "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
            "at": "2026-01-01T00:01:00Z",
        }
        with self.assertRaises(ValidationError) as ctx:
            validate_receipt_against_context(receipt, brief, [])
        self.assertIn("待处理的问题", str(ctx.exception))

    def test_r3_c_probe1b_stage4_workdir_cannot_record_design_for_stage1_or_2(self) -> None:
        """Migrated from R3-C-Probe1b: stage 4 session calling record design --stage 2/1 is rejected (I5)."""
        # Direct authorization matrix check
        err = check_record_role_authorization(
            {"kind": "design", "by": "阶段", "stage": "4", "refs": ["brief:4#1"]},
            {"brief:4#1": {"kind": "brief", "stage": "4", "session": "阶段"}},
        )
        self.assertIsNotNone(err)

        # End-to-end record_entry check from stage 4 workdir with a valid brief:4#1 in the ledger
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "loop-home"
            (home / "roles" / "搭档").mkdir(parents=True)
            forge = FakeForge(root / "store.json")
            cfg = {"owner": "alice", "repos": ["o/r"]}
            wl = JsonlWriteLogStore(home / "write-log.jsonl")
            iss = forge.create_issue("o/r", "Probe1b", "body", "alice", labels=["loop"])
            intake1b = {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "owner": "alice", "source": "用户", "repos": ["o/r"],
                "brought": {"需求说明": "body", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                "at": "2026-01-01T00:00:00Z",
            }
            c_in1b = forge.add_comment(iss["ref"], "alice", render_record_comment("Probe1b", intake1b, "需求登记"))
            wl.append(iss["ref"], c_in1b, intake1b)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                b4_dir = Path(default_workdir(iss, "4", 1))
                b4_dir.mkdir(parents=True, exist_ok=True)
                brief4 = {
                    "v": 1, "kind": "brief", "key": "brief:4#1", "by": "调度", "stage": "4", "attempt": 1,
                    "refs": [], "title": "环境验证", "session": "阶段", "done_when": ["验证通过"],
                    "workdir": str(b4_dir), "at": "2026-01-01T00:00:00Z",
                }
                c_b4 = forge.add_comment(iss["ref"], "alice", render_record_comment("Probe1b", brief4, "阶段4简报"))
                wl.append(iss["ref"], c_b4, brief4)
                for bad_stage in ("2", "1"):
                    with self.assertRaises(ValidationError) as ctx:
                        record_entry(
                            forge, cfg, iss["ref"], "design",
                            {"key": "design:v1", "stage": bad_stage, "version": 1, "hash": "a" * 8, "origin": "x", "missing": []},
                            "非法跨单元设计", cwd=str(b4_dir), write_log=wl,
                        )
                    self.assertIn("必须等于工作目录所属单元（I5 R4-N10）", str(ctx.exception))


class TestPr3CliAndAiFrictionFixes(unittest.TestCase):
    def test_status_include_ended_works_without_and_with_json(self) -> None:
        """Friction #1: `loop status --include-ended` (non-JSON & JSON) must return ended issues."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "loop-home"
            home.mkdir()
            forge = FakeForge(root / "store.json")
            cfg = {"owner": "alice", "repos": ["o/r"]}
            wl = JsonlWriteLogStore(home / "write-log.jsonl")

            iss = forge.create_issue("o/r", "EndedDemand", "body", "alice", labels=["loop", "loop:已结束"])
            intake = {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "owner": "alice", "source": "用户", "repos": ["o/r"], "brought": {"需求说明": "正文"},
                "at": "2026-01-01T00:00:00Z",
            }
            c_in = forge.add_comment(iss["ref"], "alice", render_record_comment("EndedDemand", intake, "登记"))
            wl.append(iss["ref"], c_in, intake)
            forge.update_issue(iss["ref"], state="closed", labels=["loop", "loop:已结束"])

            parser = loop_mod.build_parser()
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                # Default (no --include-ended): ended issue excluded
                buf0 = io.StringIO()
                with redirect_stdout(buf0):
                    rc0 = cmd_status(parser.parse_args(["status"]), forge, cfg, write_log=wl)
                self.assertEqual(rc0, 0)
                self.assertEqual(json.loads(buf0.getvalue()), [])

                # With --include-ended (no --json): ended issue returned
                buf1 = io.StringIO()
                with redirect_stdout(buf1):
                    rc1 = cmd_status(parser.parse_args(["status", "--include-ended"]), forge, cfg, write_log=wl)
                self.assertEqual(rc1, 0)
                items = json.loads(buf1.getvalue())
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0]["issue"], iss["ref"])
                self.assertEqual(items[0]["lifecycle"], "已结束")

                # With --issue + --include-ended (no --json): ended issue returned
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = cmd_status(
                        parser.parse_args(["status", "--issue", iss["ref"], "--include-ended"]),
                        forge, cfg, write_log=wl,
                    )
                self.assertEqual(rc2, 0)
                self.assertEqual(len(json.loads(buf2.getvalue())), 1)

    def test_nine_json_only_commands_accept_json_and_all_subparsers_disable_abbrev(self) -> None:
        """Friction #2 & #3: 9 JSON-only commands accept `--json`; every subparser enforces `allow_abbrev=False`."""
        parser = loop_mod.build_parser()
        json_cmd_samples = [
            ["new", "--repo", "o/r", "--title", "t", "--file", "f.md", "--json"],
            ["design", "--issue", "o/r#1", "--file", "d.md", "--json"],
            ["where", "--issue", "o/r#1", "--json"],
            ["reask", "--ask", "o/r#1:ask:入口:1", "--json"],
            ["ask-downgrade", "--issue", "o/r#1", "--to", "直行", "--json"],
            ["sync", "--json"],
            ["reconcile", "--json"],
            ["patrol", "--dry-run", "--json"],
            ["guard", "--json", "--", "echo", "ok"],
        ]
        for argv in json_cmd_samples:
            with self.subTest(argv=argv):
                ns = parser.parse_args(argv)
                self.assertTrue(getattr(ns, "json", False))

        # Verify EVERY subparser (including nested follow/retro subparsers) has allow_abbrev=False
        def _walk_subparsers(p: argparse.ArgumentParser) -> list[argparse.ArgumentParser]:
            found = [p]
            for action in p._actions:
                if isinstance(action, argparse._SubParsersAction):
                    for sub_p in action.choices.values():
                        found.extend(_walk_subparsers(sub_p))
            return found

        all_parsers = _walk_subparsers(parser)
        self.assertGreaterEqual(len(all_parsers), 30)
        for sub_p in all_parsers:
            self.assertFalse(sub_p.allow_abbrev, f"Parser {sub_p.prog} must set allow_abbrev=False")

        # Concrete prefix-abbreviation rejection on formerly-unprotected legacy commands
        for abbrev_argv in (
            ["status", "--inc"],
            ["patrol", "--ig"],
            ["record", "run", "--iss", "o/r#1"],
        ):
            with self.subTest(abbrev_argv=abbrev_argv), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    parser.parse_args(abbrev_argv)
                self.assertEqual(cm.exception.code, 2)

    def test_design_validate_header_mapping_template_placeholders_and_cmd_design_warning(self) -> None:
        """Friction #4: header-aware TE/stage columns, untouched template detection, stderr warning on missing."""
        reordered_doc = """# 重排表头测试

## 需求目标
允许用户按语义表头顺序编写测试期望与阶段拆分表格。

## 范围
### 做
- 支持按表头列名识别测试期望与阶段拆分列

### 不做
- 不改变既有 6 列与 4 列必填语义

## 验收标准
- AC-1 支持非默认列顺序的测试期望与阶段拆分表格

## 测试期望
| 编号 | 覆盖验收 | 场景 | 输入或步骤 | 期望结果 | 层级 |
| --- | --- | --- | --- | --- | --- |
| TE-1 | AC-1 | 列重排校验 | 把对应验收列放在第 2 列并调用校验 | 校验通过且识别 AC-1 | 单测 |

## 阶段拆分
| 编号 | 仓库 | 完成判定 | 任务 |
| --- | --- | --- | --- |
| S-1 | acme/app | 单测通过 | 实现表头映射 |

## 涉及仓库
- 主仓：acme/app
"""
        rep = validate_design_doc(reordered_doc, expected_repos=["acme/app"])
        self.assertTrue(rep.ok, rep.errors)
        self.assertEqual(rep.ac_ids, ["AC-1"])
        self.assertEqual(rep.te_ids, ["TE-1"])

        # Real design using generic phrases ("核心主路径", "单测通过、独立评审无阻塞") with concrete steps MUST pass
        real_with_generic_phrases = """# CSV 导出

## 需求目标
支持门店按日期导出 UTF-8 CSV 账单。

## 范围
### 做
- 新增 CSV 导出接口与脱敏列过滤

### 不做
- 本期不支持异步邮件推送

## 验收标准
- AC-1 导出接口返回带 UTF-8 BOM 的合法 CSV 文件

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 AC |
| --- | --- | --- | --- | --- | --- |
| TE-1 | 核心主路径 | 选择门店 A 与 12-01 点击导出 | 返回 200 且首字节为 UTF-8 BOM | 集成测试 | AC-1 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| --- | --- | --- | --- |
| S-1 | 实现 CSV 导出接口与流式编码 | 单测通过、独立评审无阻塞 | acme/app |

## 涉及仓库
- 主仓：acme/app
"""
        rep_real = validate_design_doc(real_with_generic_phrases, expected_repos=["acme/app"])
        self.assertTrue(rep_real.ok, rep_real.errors)

        # Duplicate alias headers & wrong-width headers MUST be rejected
        dup_te_hdr = real_with_generic_phrases.replace(
            "| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 AC |",
            "| 编号 | 场景 | 输入或步骤 | 期望结果 | 对应 AC | 覆盖验收 |",
        ).replace(
            "| TE-1 | 核心主路径 | 选择门店 A 与 12-01 点击导出 | 返回 200 且首字节为 UTF-8 BOM | 集成测试 | AC-1 |",
            "| TE-1 | 核心主路径 | 选择门店 A 与 12-01 点击导出 | 返回 200 且首字节为 UTF-8 BOM | AC-1 | 集成测试 |",
        )
        rep_dup_te = validate_design_doc(dup_te_hdr, expected_repos=["acme/app"])
        self.assertFalse(rep_dup_te.ok)
        self.assertIn("测试期望", rep_dup_te.missing)

        short_te_hdr = real_with_generic_phrases.replace(
            "| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 AC |",
            "| 编号 | 场景 | 输入或步骤 | 期望结果 | 对应 AC |",
        )
        rep_short_te = validate_design_doc(short_te_hdr, expected_repos=["acme/app"])
        self.assertFalse(rep_short_te.ok)
        self.assertIn("测试期望", rep_short_te.missing)

        dup_stage_hdr = real_with_generic_phrases.replace(
            "| 编号 | 任务 | 完成判定 | 仓库 |",
            "| 编号 | 任务 | 完成判定 | 判定 |",
        )
        rep_dup_stage = validate_design_doc(dup_stage_hdr, expected_repos=["acme/app"])
        self.assertFalse(rep_dup_stage.ok)
        self.assertIn("阶段拆分", rep_dup_stage.missing)

        # Untouched builtin template must fail default validation across multiple sections, but pass template mode
        tpl = load_template("design")
        rep_untouched = validate_design_doc(tpl["content"])
        self.assertFalse(rep_untouched.ok)
        self.assertTrue({"需求目标", "范围", "验收标准", "测试期望", "阶段拆分"}.issubset(set(rep_untouched.missing)))
        self.assertFalse(validate_design_doc(tpl["content"], tier="定型").ok)
        self.assertTrue(validate_design_doc(tpl["content"], allow_template_placeholders=True).ok)
        self.assertTrue(validate_design_doc(tpl["content"], allow_template_placeholders=True, tier="定型").ok)

        # cmd_design prints WARNING to stderr when missing is non-empty while keeping rc=0 and JSON stdout
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "loop-home"
            pdir = home / "roles" / "搭档"
            pdir.mkdir(parents=True)
            forge = FakeForge(root / "store.json")
            cfg = {"owner": "alice", "repos": ["acme/app"]}
            wl = JsonlWriteLogStore(home / "write-log.jsonl")
            iss = forge.create_issue("acme/app", "DraftDesign", "old", "alice", labels=["loop"])
            intake_dd = {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "owner": "alice", "source": "用户", "repos": ["acme/app"],
                "brought": {"需求说明": "old", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                "at": "2026-01-01T00:00:00Z",
            }
            c_in_dd = forge.add_comment(iss["ref"], "alice", render_record_comment("DraftDesign", intake_dd, "需求登记"))
            wl.append(iss["ref"], c_in_dd, intake_dd)
            draft_file = root / "draft.md"
            draft_file.write_text("# 草稿\n\n## 需求目标\n目标说明\n", encoding="utf-8")
            args = loop_mod.build_parser().parse_args(
                ["design", "--issue", iss["ref"], "--file", str(draft_file), "--json"]
            )
            out_buf, err_buf = io.StringIO(), io.StringIO()
            prev_cwd = os.getcwd()
            try:
                os.chdir(pdir)
                with (
                    mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}),
                    redirect_stdout(out_buf),
                    redirect_stderr(err_buf),
                ):
                    rc = cmd_design(args, forge, cfg, write_log=wl)
            finally:
                os.chdir(prev_cwd)
            self.assertEqual(rc, 0)
            payload = json.loads(out_buf.getvalue())
            self.assertTrue(payload["missing"])
            self.assertIn("WARNING:", err_buf.getvalue())
            self.assertIn("完整性校验", err_buf.getvalue())

    def test_follow_cursor_validation_and_null_effective_cursor_error(self) -> None:
        """Friction #5: reject non-empty cursor on action=开始/停; report null effective cursor clearly."""
        for act in ("开始", "停"):
            with self.assertRaises(ValidationError) as ctx:
                validate_follow_record({"action": act, "group": "研发群", "cursor": "msg_100"})
            self.assertIn("follow.cursor", str(ctx.exception))

        # 新承诺 & 摘要 still allow cursor
        validate_follow_record({"action": "新承诺", "group": "研发群", "msg_id": "m1", "cursor": "msg_100"})
        validate_follow_record({"action": "摘要", "group": "研发群", "cursor": "msg_100"})

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            home.mkdir()
            with self.assertRaises(ValidationError) as ctx2:
                save_follow_poll_cursor(
                    "o/r#1", "研发群", "msg_105",
                    lock_fn=file_lock, base_git_cursor=None, expected_effective_cursor="msg_100", loop_home=home,
                )
            msg = str(ctx2.exception)
            self.assertIn("当前尚无已生效游标（null", msg)
            self.assertNotIn("已推进为 ''", msg)

    def test_retro_redact_check_violations_include_exact_line_numbers(self) -> None:
        """Friction #7: verify_redacted_for_outbound attaches exact 1-based line number to every violation."""
        vocab = SensitiveVocabulary(
            terms_by_category={"person": ("张敏感",)},
            custom_regexes=((r"SECRET-\d+", re.compile(r"SECRET-\d+")),),
            replacements={},
            sources=(),
        )
        sample = (
            "第一行安全说明\n"
            "第二行出现邮箱 alice@corp.internal\n"
            "第三行出现敏感词 张敏感\n"
            "第四行出现自定义正则 SECRET-42\n"
            "第五行出现裸 SQL:\n"
            "SELECT id FROM orders;\n"
        )
        res = verify_redacted_for_outbound(sample, vocab)
        self.assertFalse(res.ok)
        by_rule = {v["rule"]: v["line"] for v in res.violations}
        self.assertEqual(by_rule.get("email"), 2)
        self.assertEqual(by_rule.get("vocab_person"), 3)
        self.assertEqual(by_rule.get("custom_regex"), 4)
        self.assertEqual(by_rule.get("code_block_not_redacted"), 6)
        for v in res.violations:
            self.assertIsInstance(v.get("line"), int)
            self.assertGreaterEqual(v["line"], 1)

        # Text-mode `retro redact --check` also displays `L<line>` in stderr output
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sample_file = root / "draft.md"
            sample_file.write_text(sample, encoding="utf-8")
            err_buf = io.StringIO()
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(root / "home")}), redirect_stderr(err_buf):
                rc = loop_mod.main(["retro", "redact", "--file", str(sample_file), "--check"])
            self.assertEqual(rc, 2)
            self.assertIn("L2 [email]", err_buf.getvalue())

    def test_missing_config_error_includes_actionable_chinese_guidance(self) -> None:
        """Friction #6: missing config file error keeps legacy prefix and adds actionable Chinese guidance."""
        with tempfile.TemporaryDirectory() as td:
            missing_cfg = Path(td) / "nope.json"
            with self.assertRaises(FileNotFoundError) as ctx:
                load_config(missing_cfg)
            msg = str(ctx.exception)
            self.assertIn("config file not found:", msg)
            self.assertIn("--config", msg)
            self.assertIn("owner", msg)


if __name__ == "__main__":
    unittest.main()
