"""Unit tests for Issue #9 (Req 6): 5.3 message templates & 5.8 design document format."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import design_doc, messages, schema  # noqa: E402
from xxn_lite_loop.tooling import evaluate_guard_command  # noqa: E402


VALID_DESIGN_PIPE_WITH_SEP = """# 订单导出改造

## 需求目标
为运营提供按门店和日期导出订单对账表的能力。

## 范围
### 做
1. 支持按门店与日期范围导出 xlsx
2. 对客户手机号做脱敏处理

### 不做
- 暂不支持跨季度批量导出

## 验收标准
- AC-1 导出文件包含门店编码与订单号列
- AC-2 客户手机号中间四位展示为星号

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |
| --- | --- | --- | --- | --- | --- |
| TE-1 | 正常导出 | 选择门店 A 与 12-01 点击导出 | 下载 xlsx 含门店编码与订单号列 | 测试环境 | AC-1 |
| TE-2 | 手机号脱敏 | 导出包含客户手机号的记录 | 手机号中间四位为 * | 单测 | AC-2 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| --- | --- | --- | --- |
| S-1 | 实现导出接口与脱敏 | 单测与独立评审无阻塞 | org/group/orders |

## 涉及仓库
- 主仓：org/group/orders
"""

EXPLORE_STYLE_DESIGN = """# Bounded demo

## 需求目标
验证两阶段交付。

## 范围
### 做
- 交付检查与环境复测。
### 不做
- 生产部署。

## 验收标准
- AC-1: 第一阶段输出可用。
- AC-2: 第二阶段输出可用。

## 测试期望
- TE-1: 场景：第一阶段。步骤：运行检查。期望：通过。测试环境，关联 AC-1。
- TE-2: 场景：第二阶段。步骤：运行检查。期望：通过。测试环境，关联 AC-2。

## 阶段拆分
- S-1: 3.1。任务：提交第一阶段。完成判定：检查通过。仓库：xiet0104/demo。
- S-2: 3.2。任务：提交第二阶段。完成判定：检查通过。仓库：xiet0104/demo。

## 涉及仓库
- 主仓库：xiet0104/demo
"""


class TestDesignDocValidationAndParsing(unittest.TestCase):
    def test_valid_pipe_table_with_sep_and_explore_list_style(self) -> None:
        r1 = design_doc.validate_design_doc(VALID_DESIGN_PIPE_WITH_SEP, expected_repos=["org/group/orders"])
        self.assertTrue(r1.ok, r1.errors)
        self.assertEqual(r1.missing, [])
        self.assertEqual(r1.ac_ids, ["AC-1", "AC-2"])
        self.assertEqual(r1.te_ids, ["TE-1", "TE-2"])
        self.assertEqual(r1.stage_ids, ["S-1"])
        self.assertIn("org/group/orders", r1.repos)

        r2 = design_doc.validate_design_doc(EXPLORE_STYLE_DESIGN, expected_repos=["xiet0104/demo"])
        self.assertTrue(r2.ok, r2.errors)
        self.assertEqual(r2.missing, [])
        self.assertEqual(r2.stage_ids, ["S-1", "S-2"])

        self.assertIs(design_doc.ValidationError, schema.ValidationError)
        self.assertEqual(schema.check_design_sections(VALID_DESIGN_PIPE_WITH_SEP), [])
        self.assertEqual(schema.check_design_sections(EXPLORE_STYLE_DESIGN), [])

        # AC description referencing another AC must not trigger false duplicate AC error
        cross_ref_ac = VALID_DESIGN_PIPE_WITH_SEP.replace(
            "- AC-1 导出文件包含门店编码与订单号列",
            "- AC-1 导出文件包含门店编码与订单号列（与 AC-2 脱敏规则协同）",
        )
        r_cross = design_doc.validate_design_doc(cross_ref_ac)
        self.assertTrue(r_cross.ok, r_cross.errors)
        self.assertEqual(r_cross.ac_ids, ["AC-1", "AC-2"])

    def test_fenced_code_blocks_do_not_corrupt_sections_or_split_hashes(self) -> None:
        base_full, base_d, base_te = design_doc.compute_design_hashes(VALID_DESIGN_PIPE_WITH_SEP)
        with_backtick_fence = (
            VALID_DESIGN_PIPE_WITH_SEP
            + "\n## 风险与待定问题\n```markdown\n## 测试期望\n| TE-99 | 假 | 假 | 假 | 假 | AC-99 |\n```\n"
        )
        with_tilde_fence = (
            VALID_DESIGN_PIPE_WITH_SEP
            + "\n## 风险与待定问题\n~~~markdown\n## 测试期望\n假标题\n~~~\n"
        )
        f1, d1, te1 = design_doc.compute_design_hashes(with_backtick_fence)
        f2, d2, te2 = design_doc.compute_design_hashes(with_tilde_fence)
        self.assertNotEqual(f1, base_full)
        self.assertNotEqual(d1, base_d)
        self.assertEqual(te1, base_te)
        self.assertNotEqual(f2, base_full)
        self.assertNotEqual(d2, base_d)
        self.assertEqual(te2, base_te)
        self.assertTrue(design_doc.validate_design_doc(with_backtick_fence).ok)

    def test_validation_rejects_placeholders_zero_ids_duplicates_mismatch_and_missing_repos(self) -> None:
        # Placeholder goal
        bad_goal = VALID_DESIGN_PIPE_WITH_SEP.replace(
            "为运营提供按门店和日期导出订单对账表的能力。", "TBD"
        )
        rg = design_doc.validate_design_doc(bad_goal)
        self.assertFalse(rg.ok)
        self.assertIn("需求目标", rg.missing)

        # AC-0 rejected
        bad_ac0 = VALID_DESIGN_PIPE_WITH_SEP.replace("AC-1", "AC-0")
        r0 = design_doc.validate_design_doc(bad_ac0)
        self.assertIn("验收标准", r0.missing)

        # Empty AC description rejected
        bad_ac_empty = VALID_DESIGN_PIPE_WITH_SEP.replace("- AC-2 客户手机号中间四位展示为星号", "- AC-2")
        rae = design_doc.validate_design_doc(bad_ac_empty)
        self.assertIn("验收标准", rae.missing)

        # TE referencing unknown AC (AC<->TE mismatch)
        bad_te_ref = VALID_DESIGN_PIPE_WITH_SEP.replace("| AC-2 |", "| AC-8 |")
        rmm = design_doc.validate_design_doc(bad_te_ref)
        self.assertIn("测试期望", rmm.missing)
        self.assertEqual(rmm.uncovered_acs, ["AC-2"])
        self.assertEqual(rmm.unknown_ac_refs, ["AC-8"])

        # Pipe table missing column
        bad_cols = VALID_DESIGN_PIPE_WITH_SEP.replace(
            "| TE-2 | 手机号脱敏 | 导出包含客户手机号的记录 | 手机号中间四位为 * | 单测 | AC-2 |",
            "| TE-2 | 手机号脱敏 | 导出包含客户手机号的记录 | 单测 | AC-2 |",
        )
        rc = design_doc.validate_design_doc(bad_cols)
        self.assertIn("测试期望", rc.missing)

        # Expected cross-repo missing
        rrep = design_doc.validate_design_doc(
            VALID_DESIGN_PIPE_WITH_SEP,
            expected_repos=["org/group/orders", "org/group/web"],
        )
        self.assertIn("涉及仓库", rrep.missing)
        self.assertEqual(rrep.missing_repos, ["org/group/web"])

        # Missing design prompt
        prompt = design_doc.build_missing_design_prompt(rrep)
        self.assertIsNotNone(prompt)
        assert prompt is not None
        self.assertEqual(prompt.options, ["自己补", "让 Loop 补"])
        self.assertIn("自己补还是让 Loop 补", prompt.question)
        self.assertIn("需求模糊处", prompt.loop_fill_note)

    def test_convert_existing_doc_and_oversized_split(self) -> None:
        raw = """# 旧 PRD

非标题前导正文。

## 背景
解决对账导出慢的问题。

## 需求范围
### 做
- 改为异步导出
### 不做
- 不改权限模型

## 验收条件
- AC-1 异步任务生成可下载文件

## 既有契约
接口路径 `/v1/export` 保持不变。

## 杂项讨论
关于历史数据归档的会议纪要。
"""
        res = design_doc.convert_existing_design_doc(
            raw,
            source_link="https://wiki.example.test/prd/42",
            main_repo="org/api",
            repos=["org/api", "org/web"],
            finalized_sections=["既有契约"],
        )
        self.assertIn("原文链接：https://wiki.example.test/prd/42", res.markdown)
        self.assertIn("既有契约", res.finalized_preserved)
        self.assertIn("杂项讨论", res.unmapped_headings)
        self.assertIn("测试期望", res.validation.missing)
        self.assertIsNotNone(res.missing_prompt)
        errs = design_doc.validate_converted_design(
            res.markdown,
            source_link="https://wiki.example.test/prd/42",
            required_unmapped=["既有契约", "杂项讨论", "非标题前导正文。"],
            finalized_snippets=["接口路径 `/v1/export` 保持不变。"],
        )
        self.assertEqual(errs, [])

        # Missing source_link rejected
        with self.assertRaises(design_doc.ValidationError):
            design_doc.convert_existing_design_doc(raw, source_link="   ")

        # Oversized split
        big = VALID_DESIGN_PIPE_WITH_SEP + "\n## 风险与待定问题\n" + ("超长说明段落。" * 150) + "\n"
        sp = design_doc.split_oversized_design_doc(
            big,
            max_chars=len(VALID_DESIGN_PIPE_WITH_SEP) + 180,
            detail_link="docs/detail.md",
        )
        self.assertTrue(sp.was_split)
        self.assertTrue(sp.validation.ok)
        self.assertIn("docs/detail.md", sp.issue_body)
        self.assertIn("风险与待定问题", sp.moved_sections)


class TestTemplatesMessagesAndOfflineCLI(unittest.TestCase):
    def test_builtin_five_templates_clean_and_valid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            empty_home = Path(td) / "empty-home"
            empty_home.mkdir()
            for name in ("design", "brief", "receipt", "ruling", "bell"):
                tpl = messages.load_template(name, loop_home=empty_home)
                self.assertEqual(tpl["source"], "默认")
                self.assertTrue(Path(tpl["path"]).is_file())
                self.assertEqual(messages.check_no_host_call_table(tpl["content"]), [], f"{name} contains host call table")
            design_tpl = messages.load_template("design", loop_home=empty_home)
            self.assertTrue(design_doc.validate_design_doc(design_tpl["content"]).ok)

    def test_template_override_priority_and_host_table_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            repo = root / "repo"
            (home / "templates").mkdir(parents=True)
            (repo / ".xxn-loop" / "templates").mkdir(parents=True)

            (home / "templates" / "design.md").write_text(VALID_DESIGN_PIPE_WITH_SEP + "\n<!-- HOME -->\n", encoding="utf-8")
            self.assertEqual(messages.load_template("design", repo_dir=repo, loop_home=home)["source"], "个人")

            (repo / ".xxn-loop" / "templates" / "design.md").write_text(VALID_DESIGN_PIPE_WITH_SEP + "\n<!-- REPO -->\n", encoding="utf-8")
            self.assertEqual(messages.load_template("design", repo_dir=repo, loop_home=home)["source"], "仓库")

            # Forbidden host call table rejected
            (repo / ".xxn-loop" / "templates" / "brief.md").write_text(
                "# 简报\n| 能力 | 调用 |\n| H1 | delegate_task / pstack-t3 |\n",
                encoding="utf-8",
            )
            with self.assertRaises(schema.ValidationError):
                messages.load_template("brief", repo_dir=repo, loop_home=home)

            # Hints loading: empty -> [], present -> both repo & personal
            self.assertEqual(messages.load_hints(repo_dir=repo, loop_home=home), [])
            (home / "hints.md").write_text("个人提示", encoding="utf-8")
            (repo / ".xxn-loop" / "hints.md").write_text("工程提示", encoding="utf-8")
            hints = messages.load_hints(repo_dir=repo, loop_home=home)
            self.assertEqual([h["source"] for h in hints], ["仓库", "个人"])

    def test_receipt_ruling_and_bell_render_and_validate(self) -> None:
        rcpt_md = messages.render_receipt_template("3.1", done_when=["单测通过", "评审无阻塞"], status="完成")
        brief_rec = {"key": "brief:3.1#1", "stage": "3.1", "attempt": 1, "done_when": ["单测通过", "评审无阻塞"]}
        self.assertEqual(messages.validate_receipt_markdown(rcpt_md, brief_rec=brief_rec), [])

        # Missing check fails validation
        bad_rcpt = "---\nstatus: 完成\nchecks:\n  - {id: C1, ok: true, evidence: ok}\n---\n缺 C2\n"
        self.assertNotEqual(messages.validate_receipt_markdown(bad_rcpt, brief_rec=brief_rec), [])

        # Stage 4 retest receipt closing previously pending P1 passes with result=通过
        retest_rcpt = (
            "---\nstatus: 完成\nresult: 通过\n"
            "checks:\n  - {id: C1, ok: true, evidence: 复测通过}\n"
            "problems:\n  - {pid: P1, triage: 修, state: 关闭, baseline: rel-2, repro: 已复测关闭}\n"
            "---\n复测清零。\n"
        )
        brief_s4 = {"key": "brief:4#2", "stage": "4", "attempt": 2, "done_when": ["复测通过"]}
        self.assertEqual(
            messages.validate_receipt_markdown(
                retest_rcpt,
                brief_rec=brief_s4,
                pending_problems=[{"pid": "P1", "triage": "修", "state": "待修"}],
            ),
            [],
        )

        # Ruling render & validate
        rul_md = messages.render_ruling_template("裁决:3.1#1", allowed_outcomes=["返工", "超出授权"], ask_options=["返工", "放行"])
        self.assertEqual(messages.validate_ruling_markdown(rul_md, allowed_outcomes=["返工", "超出授权"]), [])

        # Bell render & validate
        bell = messages.render_bell_message("订单导出", "3.1", "回执已记", "https://example.test/1")
        self.assertEqual(messages.validate_bell_message(bell), [])
        self.assertNotEqual(messages.validate_bell_message("第一行\n第二行"), [])
        self.assertNotEqual(messages.validate_bell_message("【Loop】A：事件，见 https://x"), [])  # missing 请先读 Git

    def test_offline_cli_zero_config_and_guard_allows_readonly_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            empty_home = root / "no-config-home"
            empty_home.mkdir()
            dfile = root / "design.md"
            dfile.write_text(VALID_DESIGN_PIPE_WITH_SEP, encoding="utf-8")

            env = {
                **os.environ,
                "XXN_LOOP_HOME": str(empty_home),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            }
            env.pop("LOOP_STORE", None)
            env.pop("LOOP_CONFIG", None)

            p_chk = subprocess.run(
                [sys.executable, "-m", "xxn_lite_loop", "design-check", "--file", str(dfile), "--json"],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_chk.returncode, 0, p_chk.stdout + p_chk.stderr)
            self.assertTrue(json.loads(p_chk.stdout)["ok"])

            p_tpl = subprocess.run(
                [sys.executable, "-m", "xxn_lite_loop", "template", "bell", "--validate", "--json"],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_tpl.returncode, 0, p_tpl.stdout + p_tpl.stderr)
            self.assertTrue(json.loads(p_tpl.stdout)["ok"])

            # Guard allows readonly commands inside stage workdir
            for cmd_text in (
                f"loop design-check --file {dfile}",
                f"loop design-convert --file {dfile} --source-link https://x",
                "loop template design",
            ):
                ok, reason, _ = evaluate_guard_command(cmd_text, role="阶段", unit_id="2", shell="posix")
                self.assertTrue(ok, f"Expected guard allow for {cmd_text!r}, got {reason}")


if __name__ == "__main__":
    unittest.main()
