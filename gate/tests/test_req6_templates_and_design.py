"""Unit tests for Issue #9 (Req 6): 5.3 message templates & 5.8 design document format."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import chdir, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from gate.scenarios.run_scenarios import (  # noqa: E402
    FULL_DESIGN_MD,
    ROLE_PARTNER,
    Harness,
    _plan_md,
    _receipt_done_md,
    _run_md,
)
from xxn_lite_loop import cli, design_doc, messages, schema  # noqa: E402
from xxn_lite_loop.engine import fold_issue  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.guard import evaluate_guard_command  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402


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
    def test_te_accepts_online_environment_only_outside_structured_values(self) -> None:
        original = "- TE-1: 场景：第一阶段。步骤：运行检查。期望：通过。测试环境，关联 AC-1。"
        cases = (
            ("- TE-1: 场景：第一阶段。步骤：运行检查。期望：通过。线上，关联 AC-1。", True),
            ("- TE-1: 场景：线上时区切换。步骤：运行检查。期望：通过。关联 AC-1。", False),
        )
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "design.md"
            for te_item, expected_ok in cases:
                with self.subTest(te_item=te_item):
                    doc = EXPLORE_STYLE_DESIGN.replace(original, te_item)
                    report = design_doc.validate_design_doc(doc)
                    self.assertEqual(report.ok, expected_ok, report.errors)
                    if not expected_ok:
                        self.assertIn("测试期望", report.missing)

                    source.write_text(doc, encoding="utf-8")
                    with redirect_stdout(io.StringIO()) as stdout:
                        rc = cli.main(["design-check", "--file", str(source), "--tier", "直行"])
                    self.assertEqual(rc, 0 if expected_ok else 1, stdout.getvalue())
                    parsed_out = json.loads(stdout.getvalue())
                    self.assertEqual(parsed_out["ok"], expected_ok)
                    self.assertEqual(parsed_out["tier"], "直行")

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
        self.assertEqual(design_doc.check_design_sections(VALID_DESIGN_PIPE_WITH_SEP), [])
        self.assertEqual(design_doc.check_design_sections(EXPLORE_STYLE_DESIGN), [])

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
            self.assertTrue(
                design_doc.validate_design_doc(
                    design_tpl["content"], allow_template_placeholders=True, tier="定型"
                ).ok
            )
            self.assertFalse(design_doc.validate_design_doc(design_tpl["content"], tier="定型").ok)
            self.assertFalse(design_doc.validate_design_doc(design_tpl["content"]).ok)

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

            from xxn_lite_loop.config_layers import _load_hints_safely

            # Hints loading: empty -> [], present -> both repo & personal
            self.assertEqual(_load_hints_safely(repo_dir=repo, loop_home=home), ([], []))
            (home / "hints.md").write_text("个人提示", encoding="utf-8")
            (repo / ".xxn-loop" / "hints.md").write_text("工程提示", encoding="utf-8")
            hints, errors = _load_hints_safely(repo_dir=repo, loop_home=home)
            self.assertEqual(errors, [])
            self.assertEqual([h["source"] for h in hints], ["仓库", "个人"])

    def test_receipt_ruling_and_bell_render_and_validate(self) -> None:
        rcpt_md = (
            "---\nstatus: 完成\nchecks:\n"
            '  - id: C1\n    ok: true\n    evidence: "已核验：单测通过"\n'
            '  - id: C2\n    ok: true\n    evidence: "已核验：评审无阻塞"\n'
            'reviews:\n  - round: 1\n    pass: true\n    blocking: 0\n    summary: "独立评审结论摘要"\n'
            "---\n\n补充交付摘要。\n"
        )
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

        # Ruling validate
        rul_md = (
            '---\noutcome: 返工\ninstructions: "针对 裁决:3.1#1 的裁决指令与下一步动作说明"\n'
            "---\n\n写明裁决事实依据与参考的 Git 记录。\n"
        )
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
                [sys.executable, "-m", "xxn_lite_loop", "design-check", "--file", str(dfile), "--tier", "直行", "--json"],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_chk.returncode, 0, p_chk.stdout + p_chk.stderr)
            chk_data = json.loads(p_chk.stdout)
            self.assertTrue(chk_data["ok"])
            self.assertEqual(chk_data["tier"], "直行")

            p_tpl_design = subprocess.run(
                [sys.executable, "-m", "xxn_lite_loop", "template", "design", "--validate", "--json"],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_tpl_design.returncode, 0, p_tpl_design.stdout + p_tpl_design.stderr)
            self.assertTrue(json.loads(p_tpl_design.stdout)["ok"])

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
                f"loop design-split --file {dfile} --max-chars 500 --detail-link docs/d.md",
                "loop template design",
            ):
                ok, reason, _ = evaluate_guard_command(cmd_text, role="阶段", unit_id="2", shell="posix")
                self.assertTrue(ok, f"Expected guard allow for {cmd_text!r}, got {reason}")

    def test_r1_blocker1_follow_role_cannot_write_files_via_design_convert_or_split(self) -> None:
        # 1) Guard blocks every write-flag spelling for role="跟进" while still allowing read-only preview
        for bad_cmd in (
            "loop design-convert --file a.md --source-link https://x --out out.md",
            "loop design-convert --file a.md --source-link https://x --out=out.md",
            "loop design-convert --file a.md --source-link https://x --max-chars 500 --detail-link d.md --companion-out comp.md",
            "loop design-convert --file a.md --source-link https://x --max-chars 500 --detail-link d.md --companion-out=comp.md",
            "loop design-split --file a.md --max-chars 500 --detail-link d.md --out-body body.md",
            "loop design-split --file a.md --max-chars 500 --detail-link d.md --out-body=body.md",
            "loop design-split --file a.md --max-chars 500 --detail-link d.md --out-companion comp.md",
            "loop design-split --file a.md --max-chars 500 --detail-link d.md --out-companion=comp.md",
        ):
            ok, reason, _ = evaluate_guard_command(bad_cmd, role="跟进", unit_id="跟进", shell="posix")
            self.assertFalse(ok, f"Expected guard block for follow role: {bad_cmd!r}")
            self.assertIn("跟进", reason)

        for ok_cmd in (
            "loop design-convert --file a.md --source-link https://x",
            "loop design-split --file a.md --max-chars 500 --detail-link d.md",
        ):
            ok, reason, _ = evaluate_guard_command(ok_cmd, role="跟进", unit_id="跟进", shell="posix")
            self.assertTrue(ok, f"Expected guard allow for readonly follow cmd: {ok_cmd!r}, got {reason}")

        # 2) Direct CLI execution from a real 跟进 workdir rejects file writes; outside loop home succeeds
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "loop-home"
            follow_wd = home / "work" / "xiet0104+demo-1" / "跟进#1" / "xiet0104+demo"
            follow_wd.mkdir(parents=True)
            outside_wd = root / "outside"
            outside_wd.mkdir()

            huge = VALID_DESIGN_PIPE_WITH_SEP + "\n## 风险与待定问题\n" + ("长文段落。" * 120) + "\n"
            src_f = root / "src.md"
            src_f.write_text(huge, encoding="utf-8")

            env = {
                **os.environ,
                "XXN_LOOP_HOME": str(home),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            }
            env.pop("LOOP_STORE", None)
            env.pop("LOOP_CONFIG", None)

            out_conv = root / "forbidden_conv.md"
            p1 = subprocess.run(
                [sys.executable, "-m", "xxn_lite_loop", "design-convert", "--file", str(src_f), "--source-link", "https://x", "--out", str(out_conv)],
                cwd=str(follow_wd), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(p1.returncode, 1, p1.stdout + p1.stderr)
            self.assertFalse(out_conv.exists())

            out_body = root / "forbidden_body.md"
            out_comp = root / "forbidden_comp.md"
            p2 = subprocess.run(
                [sys.executable, "-m", "xxn_lite_loop", "design-split", "--file", str(src_f), "--max-chars", str(len(VALID_DESIGN_PIPE_WITH_SEP) + 180), "--detail-link", "docs/d.md", "--out-body", str(out_body), "--out-companion", str(out_comp)],
                cwd=str(follow_wd), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(p2.returncode, 1, p2.stdout + p2.stderr)
            self.assertFalse(out_body.exists())
            self.assertFalse(out_comp.exists())

            # Outside Loop home, offline design-split writes cleanly!
            ok_body = root / "ok_body.md"
            ok_comp = root / "ok_comp.md"
            p3 = subprocess.run(
                [sys.executable, "-m", "xxn_lite_loop", "design-split", "--file", str(src_f), "--max-chars", str(len(VALID_DESIGN_PIPE_WITH_SEP) + 180), "--detail-link", "docs/d.md", "--out-body", str(ok_body), "--out-companion", str(ok_comp), "--json"],
                cwd=str(outside_wd), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(p3.returncode, 0, p3.stdout + p3.stderr)
            res3 = json.loads(p3.stdout)
            self.assertTrue(res3["was_split"] and res3["ok"])
            self.assertTrue(ok_body.is_file() and ok_comp.is_file())
            self.assertIn("docs/d.md", ok_body.read_text(encoding="utf-8"))
            self.assertIn("长文段落。", ok_comp.read_text(encoding="utf-8"))

    def test_r1_blocker2_fenced_do_items_and_te_stage_list_semantics(self) -> None:
        # 1) Fenced list items inside `### 做` must NOT count as valid items
        fenced_do = VALID_DESIGN_PIPE_WITH_SEP.replace(
            "1. 支持按门店与日期范围导出 xlsx\n2. 对客户手机号做脱敏处理",
            "```markdown\n- 假列表项（在代码块内）\n```",
        )
        r_fdo = design_doc.validate_design_doc(fenced_do)
        self.assertFalse(r_fdo.ok)
        self.assertIn("范围", r_fdo.missing)

        tilde_do = VALID_DESIGN_PIPE_WITH_SEP.replace(
            "1. 支持按门店与日期范围导出 xlsx\n2. 对客户手机号做脱敏处理",
            "~~~text\n- 假列表项（波浪号代码块内）\n~~~",
        )
        r_tdo = design_doc.validate_design_doc(tilde_do)
        self.assertFalse(r_tdo.ok)
        self.assertIn("范围", r_tdo.missing)

        # 2) TE list items must carry all 4 semantic elements (场景 / 输入或步骤 / 期望结果 / 在哪测或环境词)
        for bad_te in (
            "- TE-1: 覆盖 AC-1",
            "- TE-1: 步骤：运行检查。期望：通过。测试环境，关联 AC-1。",  # missing 场景
            "- TE-1: 场景：第一阶段。期望：通过。测试环境，关联 AC-1。",  # missing 步骤
            "- TE-1: 场景：第一阶段。步骤：运行检查。测试环境，关联 AC-1。",  # missing 期望
            "- TE-1: 场景：第一阶段。步骤：运行检查。期望：通过。关联 AC-1。",  # missing 在哪测/环境词
        ):
            doc_bad_te = EXPLORE_STYLE_DESIGN.replace(
                "- TE-1: 场景：第一阶段。步骤：运行检查。期望：通过。测试环境，关联 AC-1。",
                bad_te,
            )
            r_te = design_doc.validate_design_doc(doc_bad_te)
            self.assertIn("测试期望", r_te.missing, f"Should reject TE item: {bad_te!r}")

        # 3) Stage list items must carry a non-empty, non-placeholder task
        for bad_stage in (
            "- S-1: 3.1。完成判定：检查通过。仓库：xiet0104/demo。",  # missing task
            "- S-1: 完成判定：检查通过。仓库：xiet0104/demo。",  # missing task
            "- S-1: 3.1。任务：TBD。完成判定：检查通过。仓库：xiet0104/demo。",  # placeholder task
        ):
            doc_bad_s = EXPLORE_STYLE_DESIGN.replace(
                "- S-1: 3.1。任务：提交第一阶段。完成判定：检查通过。仓库：xiet0104/demo。",
                bad_stage,
            )
            r_st = design_doc.validate_design_doc(doc_bad_s)
            self.assertIn("阶段拆分", r_st.missing, f"Should reject stage item: {bad_stage!r}")

        # Implicit non-empty task description without `任务：` label passes
        implicit_task_doc = EXPLORE_STYLE_DESIGN.replace(
            "- S-1: 3.1。任务：提交第一阶段。完成判定：检查通过。仓库：xiet0104/demo。",
            "- S-1: 3.1 提交第一阶段核心代码。完成判定：检查通过。仓库：xiet0104/demo。",
        )
        r_imp = design_doc.validate_design_doc(implicit_task_doc)
        self.assertTrue(r_imp.ok, r_imp.errors)

    def test_r1_blocker3_main_repo_marker_required(self) -> None:
        for bad_repo_sec in (
            "- 参与仓：org/group/orders",
            "- 副仓：org/group/orders",
            "- org/group/orders",
            "- org/main",  # `main` is part of repo path, NOT a main-repo label
        ):
            doc = VALID_DESIGN_PIPE_WITH_SEP.replace("- 主仓：org/group/orders", bad_repo_sec)
            rep = design_doc.validate_design_doc(doc)
            self.assertFalse(rep.ok, f"Should reject repo section without main marker: {bad_repo_sec!r}")
            self.assertIn("涉及仓库", rep.missing)

        for ok_repo_sec in (
            "- primary: org/group/orders",
            "- main: org/group/orders",
            "- 主仓库：org/group/orders",
        ):
            doc = VALID_DESIGN_PIPE_WITH_SEP.replace("- 主仓：org/group/orders", ok_repo_sec)
            rep = design_doc.validate_design_doc(doc)
            self.assertTrue(rep.ok, f"Should accept {ok_repo_sec!r}, got {rep.errors}")

    def test_r1_blocker4_design_convert_oversized_split_and_missing_detail_link(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            empty_home = root / "empty-home"
            empty_home.mkdir()
            raw_big = VALID_DESIGN_PIPE_WITH_SEP + "\n## 附录长文\n" + ("超长说明细节。" * 150) + "\n"
            src_f = root / "big_prd.md"
            src_f.write_text(raw_big, encoding="utf-8")
            out_body = root / "body.md"
            out_comp = root / "companion.md"
            env = {**os.environ, "XXN_LOOP_HOME": str(empty_home), "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
            env.pop("LOOP_STORE", None)
            env.pop("LOOP_CONFIG", None)

            # Missing --detail-link when --max-chars is given -> rc=1
            p_err = subprocess.run(
                [sys.executable, "-m", "xxn_lite_loop", "design-convert", "--file", str(src_f), "--source-link", "https://wiki.test/1", "--max-chars", "800"],
                cwd=str(root), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(p_err.returncode, 1)
            self.assertIn("--detail-link", p_err.stderr)

            # Oversized split via design-convert writes compact body + companion doc and returns oversized_split metadata
            p_ok = subprocess.run(
                [
                    sys.executable, "-m", "xxn_lite_loop", "design-convert",
                    "--file", str(src_f), "--source-link", "https://wiki.test/1",
                    "--max-chars", str(len(VALID_DESIGN_PIPE_WITH_SEP) + 260),
                    "--detail-link", "docs/detail.md",
                    "--out", str(out_body), "--companion-out", str(out_comp), "--json",
                ],
                cwd=str(root), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
            res = json.loads(p_ok.stdout)
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["oversized_split"]["was_split"], res)
            self.assertIn("docs/detail.md", out_body.read_text(encoding="utf-8"))
            self.assertIn("超长说明细节。", out_comp.read_text(encoding="utf-8"))

    def test_r1_blocker5_resolve_design_hashes_preserves_legacy_split_hashes_on_identical_bytes(self) -> None:
        full_h, new_d, new_t = design_doc.compute_design_hashes(VALID_DESIGN_PIPE_WITH_SEP)
        prev = {"version": 1, "hash": full_h, "design_hash": "legacy_d_1234", "te_hash": "legacy_t_5678"}
        got_full, got_d, got_t = design_doc.resolve_design_hashes(VALID_DESIGN_PIPE_WITH_SEP, prev_design=prev)
        self.assertEqual((got_full, got_d, got_t), (full_h, "legacy_d_1234", "legacy_t_5678"))

        # Any real byte change computes fresh split hashes
        changed = VALID_DESIGN_PIPE_WITH_SEP + "\n<!-- changed -->\n"
        c_full, c_d, c_t = design_doc.resolve_design_hashes(changed, prev_design=prev)
        self.assertNotEqual(c_full, full_h)
        self.assertEqual((c_full, c_d, c_t), design_doc.compute_design_hashes(changed))

    def test_r1_blocker6_convert_preserves_fenced_hash_lines_in_preamble(self) -> None:
        src = (
            "```bash\n"
            "# 这是脚本注释，不是标题\n"
            "echo hello\n"
            "```\n\n"
            "# 真正的需求标题\n\n"
            "## 背景\n目标说明。\n"
        )
        res = design_doc.convert_existing_design_doc(src, source_link="https://docs.test/1")
        self.assertTrue(res.markdown.startswith("# 真正的需求标题\n"), res.markdown)
        self.assertIn("# 这是脚本注释，不是标题", res.markdown)

        # Even with NO real H1 outside fences, fenced `# ` must not be stripped
        src_no_h1 = "~~~markdown\n# 代码块里的示例标题\n~~~\n\n## 背景\n目标说明。\n"
        res2 = design_doc.convert_existing_design_doc(src_no_h1, source_link="https://docs.test/2")
        self.assertTrue(res2.markdown.startswith("# 需求设计文档\n"), res2.markdown)
        self.assertIn("# 代码块里的示例标题", res2.markdown)

    def test_r1_blocker7_default_receipt_template_and_offline_validation(self) -> None:
        tpl_path = REPO_ROOT / "src" / "xxn_lite_loop" / "templates" / "receipt.md"
        with tempfile.TemporaryDirectory() as td:
            empty_home = Path(td) / "empty-home"
            empty_home.mkdir()
            env = {**os.environ, "XXN_LOOP_HOME": str(empty_home), "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
            env.pop("LOOP_STORE", None)
            env.pop("LOOP_CONFIG", None)

            # `loop template receipt --validate` (without --file) checks template existence & no host table -> rc=0
            p_tpl = subprocess.run(
                [sys.executable, "-m", "xxn_lite_loop", "template", "receipt", "--validate"],
                cwd=td, env=env, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(p_tpl.returncode, 0, p_tpl.stdout + p_tpl.stderr)
            self.assertTrue(json.loads(p_tpl.stdout)["ok"])

            # Validating the raw unfilled template file as a 3.1 receipt MUST fail (rc=1)
            p_file = subprocess.run(
                [sys.executable, "-m", "xxn_lite_loop", "template", "receipt", "--validate", "--file", str(tpl_path), "--unit", "3.1"],
                cwd=td, env=env, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(p_file.returncode, 1, p_file.stdout + p_file.stderr)
            self.assertFalse(json.loads(p_file.stdout)["ok"])

        # Direct unit checks: placeholder evidence & missing reviews rejected on completion
        placeholder_ev = (
            "---\nstatus: 完成\nchecks:\n  - {id: C1, ok: true, evidence: '<请填入真实命令输出或产物链接>'}\n"
            "reviews:\n  - {round: 1, pass: true, blocking: 0, summary: ok}\n---\n正文\n"
        )
        self.assertNotEqual(messages.validate_receipt_markdown(placeholder_ev, unit_id="3.1"), [])

        wait_confirm_placeholder = (
            "---\nstatus: 待确认\nquestion: '是否继续'\noptions: ['是', '否']\nafter_confirm: 完成\n"
            "checks:\n  - {id: C1, ok: true, evidence: TBD}\n---\n正文\n"
        )
        self.assertNotEqual(messages.validate_receipt_markdown(wait_confirm_placeholder, unit_id="2"), [])

        missing_reviews = "---\nstatus: 完成\nchecks:\n  - {id: C1, ok: true, evidence: 'pytest 10 passed'}\n---\n正文\n"
        self.assertNotEqual(messages.validate_receipt_markdown(missing_reviews, unit_id="3.1"), [])
        self.assertNotEqual(messages.validate_receipt_markdown(missing_reviews, unit_id="3.修-B1"), [])
        # Non-delivery unit (stage 2) with real evidence does not require reviews
        self.assertEqual(messages.validate_receipt_markdown(missing_reviews, unit_id="2"), [])

        pass_rev = {"round": 1, "pass": True, "blocking": 0}
        self.assertEqual(messages.validate_receipt_markdown(missing_reviews, unit_id="3.1", latest_review=pass_rev), [])
        failing_reviews = (
            "---\nstatus: 完成\nchecks:\n  - {id: C1, ok: true, evidence: 'pytest 10 passed'}\n"
            "reviews:\n  - {round: 1, pass: false, blocking: 1, "
            "blocking_items: [{anchor: AC-1, trigger_surface: public_cli_or_api, scope_origin: r1_initial}], "
            "summary: '存在阻塞缺陷'}\n---\n正文\n"
        )
        self.assertNotEqual(messages.validate_receipt_markdown(failing_reviews, unit_id="3.1", latest_review=pass_rev), [])
        two_pass_reviews = (
            "---\nstatus: 完成\nchecks:\n  - {id: C1, ok: true, evidence: 'pytest 10 passed'}\n"
            "reviews:\n"
            "  - {round: 1, pass: true, blocking: 0, summary: 'r1'}\n"
            "  - {round: 2, pass: true, blocking: 0, summary: 'r2'}\n---\n正文\n"
        )
        self.assertNotEqual(messages.validate_receipt_markdown(two_pass_reviews, unit_id="3.1", review_limit=1), [])
        self.assertEqual(messages.validate_receipt_markdown(two_pass_reviews, unit_id="3.1", review_limit=2), [])
        forged_late = "---\nstatus: 完成\nlate: true\nchecks:\n  - {id: C1, ok: true, evidence: 'pytest 10 passed'}\n---\n正文\n"
        self.assertNotEqual(messages.validate_receipt_markdown(forged_late, unit_id="3.1"), [])

    def test_r1_note1_borderless_gfm_pipe_tables_supported(self) -> None:
        borderless = """# 无行首竖线 GFM 表格示例

## 需求目标
支持无行首竖线的 GFM 管道表格校验。

## 范围
### 做
- 解析无行首竖线表格
### 不做
- 暂不解析嵌套 HTML 表格

## 验收标准
编号 | 验收口径
--- | ---
AC-1 | 导出结果包含门店编码列
AC-2 | 手机号中间四位脱敏

## 测试期望
编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应
--- | --- | --- | --- | --- | ---
TE-1 | 正常导出 | 选择门店 A 点击导出 | 文件含门店编码列 | 测试环境 | AC-1
TE-2 | 脱敏校验 | 导出含手机号数据 | 中间四位显示为 * | 单测 | AC-2

## 阶段拆分
编号 | 任务 | 完成判定 | 仓库
--- | --- | --- | ---
S-1 | 实现导出与脱敏 | 单测通过、评审无阻塞 | org/demo

## 涉及仓库
- 主仓：org/demo
"""
        rep = design_doc.validate_design_doc(borderless, expected_repos=["org/demo"])
        self.assertTrue(rep.ok, rep.errors)
        self.assertEqual(rep.ac_ids, ["AC-1", "AC-2"])
        self.assertEqual(rep.te_ids, ["TE-1", "TE-2"])
        self.assertEqual(rep.stage_ids, ["S-1"])

        # Malformed borderless table (missing column) is still rejected
        bad_borderless = borderless.replace(
            "TE-2 | 脱敏校验 | 导出含手机号数据 | 中间四位显示为 * | 单测 | AC-2",
            "TE-2 | 脱敏校验 | 导出含手机号数据 | 单测 | AC-2",
        )
        self.assertIn("测试期望", design_doc.validate_design_doc(bad_borderless).missing)

    def test_r1_note2_bell_message_link_token_validation(self) -> None:
        for ok_bell in (
            "【Loop】订单导出·3.1：回执已记，见 https://example.test/issues/1#comment-2（请先读 Git 再行动）",
            "【Loop】订单导出·3.1：回执已记，见 <记录链接>（请先读 Git 再行动）",
            "【Loop】订单导出·3.1：回执已记，见 {Git记录链接}（请先读 Git 再行动）",
            "【Loop】订单导出·3.1：回执已记，见 #comment-9（请先读 Git 再行动）",
            "【Loop】订单导出·3.1：回执已记，见 xiet0104/demo#12（请先读 Git 再行动）",
        ):
            self.assertEqual(messages.validate_bell_message(ok_bell), [], ok_bell)

        for bad_bell in (
            "【Loop】订单导出·3.1：回执已记，见 这里（请先读 Git 再行动）",
            "【Loop】订单导出·3.1：回执已记，见 详情页（请先读 Git 再行动）",
            "【Loop】订单导出·3.1：回执已记，见 ftp://example.test/1（请先读 Git 再行动）",
            "【Loop】订单导出·3.1：回执已记，见 <>（请先读 Git 再行动）",
        ):
            self.assertNotEqual(messages.validate_bell_message(bad_bell), [], bad_bell)

    def test_r2_blocker1_te_and_stage_list_items_do_not_misread_labeled_values(self) -> None:
        # 1) TE list item: keyword "本地" inside `场景：` or unlabeled "本地时区" must NOT satisfy `在哪测`
        for bad_te in (
            "- TE-1: 场景：本地时区切换。步骤：运行检查。期望：通过。关联 AC-1。",
            "- TE-1: 场景：切换。步骤：运行检查。期望：通过。本地时区生效，关联 AC-1。",
            "- TE-1: 场景：第一阶段。步骤：运行检查。期望：通过。测试环境：待定。关联 AC-1。",
            "- TE-1: 场景：第一阶段。步骤：在测试环境运行检查。期望：通过。关联 AC-1。",
        ):
            doc = EXPLORE_STYLE_DESIGN.replace(
                "- TE-1: 场景：第一阶段。步骤：运行检查。期望：通过。测试环境，关联 AC-1。",
                bad_te,
            )
            rep = design_doc.validate_design_doc(doc)
            self.assertIn("测试期望", rep.missing, f"Should reject TE item: {bad_te!r}")

        for ok_te in (
            "- TE-1: 场景：第一阶段。步骤：运行检查。期望：通过。测试环境，关联 AC-1。",
            "- TE-1: 场景：本地时区切换。步骤：运行检查。期望：通过。本地测试，关联 AC-1。",
            "- TE-1: 场景：本地时区切换。步骤：运行检查。期望：通过。在哪测：本地环境。关联 AC-1。",
        ):
            doc = EXPLORE_STYLE_DESIGN.replace(
                "- TE-1: 场景：第一阶段。步骤：运行检查。期望：通过。测试环境，关联 AC-1。",
                ok_te,
            )
            rep = design_doc.validate_design_doc(doc)
            self.assertTrue(rep.ok, f"Should accept TE item {ok_te!r}, got {rep.errors}")

        # 2) Stage list item: words "仓库"/"判定" or repo path inside `任务：` must NOT satisfy `完成判定`/`仓库`
        for bad_stage in (
            "- S-1: 任务：核对仓库权限和判定规则",
            "- S-1: 任务：更新 xiet0104/demo 的配置。完成判定：检查通过。",
            "- S-1: 任务：更新配置。完成判定：检查通过。仓库：待定。xiet0104/demo",
            "- S-1: 任务：核对判定规则。仓库：xiet0104/demo。",
        ):
            doc = EXPLORE_STYLE_DESIGN.replace(
                "- S-1: 3.1。任务：提交第一阶段。完成判定：检查通过。仓库：xiet0104/demo。",
                bad_stage,
            )
            rep = design_doc.validate_design_doc(doc)
            self.assertIn("阶段拆分", rep.missing, f"Should reject stage item: {bad_stage!r}")

        for ok_stage in (
            "- S-1: 3.1。任务：提交第一阶段。完成判定：检查通过。仓库：xiet0104/demo。",
            "- S-1: 任务：更新配置。完成判定：检查通过。xiet0104/demo。",
        ):
            doc = EXPLORE_STYLE_DESIGN.replace(
                "- S-1: 3.1。任务：提交第一阶段。完成判定：检查通过。仓库：xiet0104/demo。",
                ok_stage,
            )
            rep = design_doc.validate_design_doc(doc)
            self.assertTrue(rep.ok, f"Should accept stage item {ok_stage!r}, got {rep.errors}")

    def test_r2_blocker2_main_repo_requires_explicit_binding(self) -> None:
        for bad_repo in (
            "- 参与仓：xiet0104/demo（由主仓调用，主仓待定）",
            "- xiet0104/demo（主仓待定）",
            "- xiet0104/demo（主仓 待定）",
            "- xiet0104/demo（主仓调用）",
            "- 主仓：待定\n- 参与仓：xiet0104/demo",
            "- domain: xiet0104/demo",
            "| 仓库 | 角色 |\n| --- | --- |\n| xiet0104/demo | 参与仓（由主仓调用） |",
            "| 仓库 | 角色 |\n| --- | --- |\n| xiet0104/demo | 主仓待定 |",
        ):
            doc = EXPLORE_STYLE_DESIGN.replace("- 主仓库：xiet0104/demo", bad_repo)
            rep = design_doc.validate_design_doc(doc)
            self.assertFalse(rep.ok, f"Should reject main repo binding: {bad_repo!r}")
            self.assertIn("涉及仓库", rep.missing, f"Missing 涉及仓库 expected for: {bad_repo!r}")

        for ok_repo in (
            "- 主仓：xiet0104/demo",
            "- 主仓库：xiet0104/demo",
            "- **主仓**：`xiet0104/demo`",
            "- xiet0104/demo（主仓）",
            "- xiet0104/demo (primary)",
            "- xiet0104/demo：主仓库",
            "- xiet0104/demo - main",
            "| 仓库 | 角色 |\n| --- | --- |\n| xiet0104/demo | 主仓 |",
            "| 角色 | 仓库 |\n| --- | --- |\n| 主仓 | xiet0104/demo |",
        ):
            doc = EXPLORE_STYLE_DESIGN.replace("- 主仓库：xiet0104/demo", ok_repo)
            rep = design_doc.validate_design_doc(doc)
            self.assertTrue(rep.ok, f"Should accept main repo binding {ok_repo!r}, got {rep.errors}")

    def test_r2_blocker3_and_note1_offline_cli_dir_output_and_no_abbrev(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            empty_home = root / "empty-home"
            empty_home.mkdir()
            existing_dir = root / "already-a-dir"
            existing_dir.mkdir()
            raw_big = VALID_DESIGN_PIPE_WITH_SEP + "\n## 附录长文\n" + ("超长说明细节。" * 150) + "\n"
            src_f = root / "big_prd.md"
            src_f.write_text(raw_big, encoding="utf-8")
            env = {**os.environ, "XXN_LOOP_HOME": str(empty_home), "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
            env.pop("LOOP_STORE", None)
            env.pop("LOOP_CONFIG", None)

            # Existing dir passed to --out / --companion-out / --out-body / --out-companion -> clean rc=1, no traceback
            for argv in (
                ["design-convert", "--file", str(src_f), "--source-link", "https://wiki.test/1", "--out", str(existing_dir)],
                [
                    "design-convert", "--file", str(src_f), "--source-link", "https://wiki.test/1",
                    "--max-chars", str(len(VALID_DESIGN_PIPE_WITH_SEP) + 260),
                    "--detail-link", "docs/detail.md", "--companion-out", str(existing_dir),
                ],
                [
                    "design-split", "--file", str(src_f),
                    "--max-chars", str(len(VALID_DESIGN_PIPE_WITH_SEP) + 260),
                    "--detail-link", "docs/detail.md", "--out-body", str(existing_dir),
                ],
                [
                    "design-split", "--file", str(src_f),
                    "--max-chars", str(len(VALID_DESIGN_PIPE_WITH_SEP) + 260),
                    "--detail-link", "docs/detail.md", "--out-companion", str(existing_dir),
                ],
            ):
                p = subprocess.run(
                    [sys.executable, "-m", "xxn_lite_loop", *argv],
                    cwd=str(root), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
                )
                self.assertEqual(p.returncode, 1, f"{argv}: {p.stdout}\n{p.stderr}")
                self.assertNotIn("Traceback", p.stderr, p.stderr)
                self.assertIn("已有目录", p.stderr, p.stderr)

            # Note 1: abbreviated flags rejected by argparse (non-zero, zero file writes)
            abbr_target = root / "should_not_exist.md"
            for abbr_argv in (
                ["design-convert", "--file", str(src_f), "--source-link", "https://wiki.test/1", "--ou", str(abbr_target)],
                [
                    "design-convert", "--file", str(src_f), "--source-link", "https://wiki.test/1",
                    "--max-chars", str(len(VALID_DESIGN_PIPE_WITH_SEP) + 260),
                    "--detail-link", "docs/detail.md", "--comp", str(abbr_target),
                ],
                [
                    "design-split", "--file", str(src_f),
                    "--max-chars", str(len(VALID_DESIGN_PIPE_WITH_SEP) + 260),
                    "--detail-link", "docs/detail.md", "--out-b", str(abbr_target),
                ],
                [
                    "design-split", "--file", str(src_f),
                    "--max-chars", str(len(VALID_DESIGN_PIPE_WITH_SEP) + 260),
                    "--detail-link", "docs/detail.md", "--out-c", str(abbr_target),
                ],
            ):
                p_ab = subprocess.run(
                    [sys.executable, "-m", "xxn_lite_loop", *abbr_argv],
                    cwd=str(root), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
                )
                self.assertNotEqual(p_ab.returncode, 0, f"Abbreviated flag should fail: {abbr_argv}")
                self.assertFalse(abbr_target.exists(), f"Abbreviated flag must not write file: {abbr_argv}")

    def test_r2_blocker4_companion_change_updates_design_hash_keeps_te_hash(self) -> None:
        doc_v1 = VALID_DESIGN_PIPE_WITH_SEP + "\n## 风险与待定问题\n" + ("伴随文档初版风险说明。" * 80) + "\n"
        doc_v2 = VALID_DESIGN_PIPE_WITH_SEP + "\n## 风险与待定问题\n" + ("伴随文档修订风险说明！" * 80) + "\n"
        limit = len(VALID_DESIGN_PIPE_WITH_SEP) + 260

        p1 = design_doc.prepare_design_submission(doc_v1, max_chars=limit, detail_link="docs/detail.md")
        p1_repeat = design_doc.prepare_design_submission(
            doc_v1,
            prev_design={"hash": p1.full_hash, "design_hash": p1.design_hash, "te_hash": p1.te_hash},
            max_chars=limit,
            detail_link="docs/detail.md",
        )
        p2 = design_doc.prepare_design_submission(
            doc_v2,
            prev_design={"hash": p1.full_hash, "design_hash": p1.design_hash, "te_hash": p1.te_hash},
            max_chars=limit,
            detail_link="docs/detail.md",
        )

        self.assertIsNotNone(p1.oversized_split)
        self.assertIsNotNone(p2.oversized_split)
        assert p1.oversized_split is not None and p2.oversized_split is not None
        self.assertEqual(p1.full_hash, design_doc.issue_body_sha256(p1.content)[:12])
        self.assertEqual(p2.full_hash, design_doc.issue_body_sha256(p2.content)[:12])
        # Identical resubmit keeps hashes completely stable
        self.assertEqual((p1_repeat.full_hash, p1_repeat.design_hash, p1_repeat.te_hash), (p1.full_hash, p1.design_hash, p1.te_hash))
        # Modifying only moved companion section changes companion_sha256, full_hash, and design_hash, while preserving te_hash
        self.assertNotEqual(p1.oversized_split["companion_sha256"], p2.oversized_split["companion_sha256"])
        self.assertNotEqual(p1.full_hash, p2.full_hash)
        self.assertNotEqual(p1.design_hash, p2.design_hash)
        self.assertEqual(p1.te_hash, p2.te_hash)


@contextmanager
def _unsearchable_output(path: Path) -> Iterator[None]:
    path.parent.mkdir()
    if os.name == "posix" and os.geteuid() != 0:
        path.parent.chmod(0o000)
        try:
            yield
        finally:
            path.parent.chmod(0o700)
    else:
        original_exists = Path.exists

        def exists(candidate: Path) -> bool:
            if candidate == path:
                raise PermissionError(f"Cannot access parent directory of {path}")
            return original_exists(candidate)

        with mock.patch.object(Path, "exists", exists):
            yield


class TestCompanionOutputFailures(unittest.TestCase):
    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp)
        self.harness = Harness(self.root)
        self.design_file = self.harness.write_md(
            "oversized", FULL_DESIGN_MD + "\n## 风险与待定问题\n" + "待验证的风险说明。" * 150,
        )
        self.split_args = ["--max-chars", str(len(FULL_DESIGN_MD) + 260), "--detail-link", "docs/detail.md"]
        self.log = self.harness.loop_home / "write-log.jsonl"
        self.intent_dir = self.harness.loop_home / "receipt-intents"

    def _run_cli(self, argv: list[str], *, cwd: Path) -> tuple[int, str, str]:
        # Invoke the entry point in-process so the test can inject specific disk errors.
        with (
            chdir(cwd),
            mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.harness.loop_home)}),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            rc = cli.main(["--store", str(self.harness.store), "--config", str(self.harness.config), *argv])
        return rc, stdout.getvalue(), stderr.getvalue()

    def _start_receipt(self, title: str) -> tuple[str, Path, list[str]]:
        h = self.harness
        issue_ref = h.new_issue(title, with_design_record=True)
        h.record(
            "plan", issue_ref,
            _plan_md(1, [("2", "需求规划"), ("3.1", "交付")], confirm={"确认开工": "关"}, retro=False),
            cwd_role=ROLE_PARTNER,
        )
        h.record("run", issue_ref, _run_md("on"), cwd_role=ROLE_PARTNER)
        brief = h.execute_action(h.next(issue_ref)["actions"][0])
        h.set_host_session(brief["fq_key"], state="running")
        receipt_file = h.write_md("receipt", _receipt_done_md())
        workdir = h.loop_home / brief["workdir"].removeprefix("~/.xxn-loop/")
        workdir.mkdir(parents=True, exist_ok=True)
        argv = [
            "receipt", "--brief", brief["fq_key"], "--file", str(receipt_file),
            "--design-file", str(self.design_file), *self.split_args,
        ]
        return issue_ref, workdir, argv

    def test_validate_split_does_not_write(self):
        _, wd, args = self._start_receipt("离线预检")
        out = wd / "new" / "detail.md"
        argv = ["template", "receipt", "--validate", *args[1:], "--companion-out"]
        rc, result, err = self._run_cli([*argv, str(out)], cwd=wd)
        self.assertEqual(rc, 0, (result, err))
        self.assertFalse(out.parent.exists())
        self.assertEqual(self._run_cli([*argv, str(wd)], cwd=wd)[0], 1)
        self.design_file.write_text("触发 /tmp/private spawn_agent", encoding="utf-8")
        for prefix in (["template", "receipt", "--validate"], ["receipt"]):
            rc, result, err = self._run_cli([*prefix, *args[1:]], cwd=wd)
            self.assertEqual(rc, 1)
            self.assertIn("远端零写入", result + err)
            self.assertIn("宿主", result + err)

    def test_resume_checks_companion_path_before_updating_body_after_logged_design(self) -> None:
        issue_ref, workdir, argv = self._start_receipt("design:v2")
        forge = FakeForge(self.harness.store)
        forge.inject_fault("update_issue", error="network", sent=False)
        rc, _, stderr = self._run_cli(argv, cwd=workdir)
        self.assertEqual(rc, 3, stderr)
        self.assertEqual(list(self.intent_dir.glob("*.json")), [])
        before_log = self.log.read_bytes()
        before_remote = self.harness.store.read_bytes()

        bad_output = workdir / "existing-directory"
        bad_output.mkdir()
        rc, _, stderr = self._run_cli([*argv, "--companion-out", str(bad_output)], cwd=workdir)
        self.assertEqual(rc, 1, stderr)
        self.assertIn("已有目录", stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertEqual(self.harness.store.read_bytes(), before_remote)
        self.assertEqual(self.log.read_bytes(), before_log)

        good_output = workdir / "detail.md"
        rc, stdout, stderr = self._run_cli([*argv, "--companion-out", str(good_output)], cwd=workdir)
        self.assertEqual(rc, 0, stderr)
        split = json.loads(stdout)["oversized_split"]
        self.assertEqual(Path(split["companion_out"]).resolve(), good_output.resolve())
        companion = good_output.read_text(encoding="utf-8")
        self.assertEqual(hashlib.sha256(companion.encode("utf-8")).hexdigest()[:12], split["companion_sha256"])

        bundle_keys = ["design:v2", "receipt:2#1"]
        issue = self.harness.issue_data(issue_ref)
        records = [(record["key"], c["id"]) for c in issue["comments"] if (record := schema.parse_comment_record(c))]
        self.assertEqual([k for k, _ in records if k in bundle_keys], bundle_keys)
        after_log = self.log.read_bytes()
        self.assertTrue(after_log.startswith(before_log))
        new_entries = after_log[len(before_log):].splitlines()
        self.assertEqual([json.loads(e)["key"] for e in new_entries], ["receipt:2#1"])

    def test_resume_checks_companion_path_before_logging_landed_receipt(self) -> None:
        issue_ref, workdir, argv = self._start_receipt("receipt:2#1")
        original_append = JsonlWriteLogStore.append

        def fail_append(
            store: JsonlWriteLogStore, ref: str, comment: dict[str, Any], record: dict[str, Any],
            *, extra: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            if record["key"] == "receipt:2#1":
                raise OSError("write-log disk full")
            return original_append(store, ref, comment, record, extra=extra)

        with mock.patch.object(JsonlWriteLogStore, "append", fail_append):
            rc, _, stderr = self._run_cli(argv, cwd=workdir)
        self.assertEqual(rc, 3, stderr)
        self.assertEqual(list(self.intent_dir.glob("*.json")), [])
        before_log = self.log.read_bytes()
        before_remote = self.harness.store.read_bytes()

        bad_output = workdir / "existing-directory"
        bad_output.mkdir()
        rc, _, stderr = self._run_cli([*argv, "--companion-out", str(bad_output)], cwd=workdir)
        self.assertEqual(rc, 1, stderr)
        self.assertIn("已有目录", stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertEqual(self.harness.store.read_bytes(), before_remote)
        self.assertEqual(self.log.read_bytes(), before_log, "Bad output must not append to write-log.jsonl")

        good_output = workdir / "detail.md"
        rc, stdout, stderr = self._run_cli([*argv, "--companion-out", str(good_output)], cwd=workdir)
        self.assertEqual(rc, 0, stderr)
        split = json.loads(stdout)["oversized_split"]
        self.assertEqual(Path(split["companion_out"]).resolve(), good_output.resolve())
        companion = good_output.read_text(encoding="utf-8")
        self.assertEqual(hashlib.sha256(companion.encode("utf-8")).hexdigest()[:12], split["companion_sha256"])

        bundle_keys = ["design:v2", "receipt:2#1"]
        issue = self.harness.issue_data(issue_ref)
        records = [(record["key"], c["id"]) for c in issue["comments"] if (record := schema.parse_comment_record(c))]
        self.assertEqual([k for k, _ in records if k in bundle_keys], bundle_keys)
        after_log = self.log.read_bytes()
        self.assertTrue(after_log.startswith(before_log))
        new_entries = after_log[len(before_log):].splitlines()
        self.assertEqual([json.loads(e)["key"] for e in new_entries], ["receipt:2#1"])

    def test_resumed_receipt_that_turns_late_uses_plain_receipt_output(self) -> None:
        issue_ref, workdir, argv = self._start_receipt("Late after pre-send network drop")
        forge = FakeForge(self.harness.store)
        before_body = forge.get_issue(issue_ref)["body"]
        forge.inject_fault("add_comment", error="network", sent=False, match_key="design:v2")
        rc, _, stderr = self._run_cli(argv, cwd=workdir)
        self.assertEqual(rc, 3, stderr)
        self.assertEqual(list(self.intent_dir.glob("*.json")), [])

        FakeForge(self.harness.store).update_issue(issue_ref, state="closed")
        rc, stdout, stderr = self._run_cli([*argv, "--companion-out", str(workdir / "detail.md")], cwd=workdir)
        self.assertEqual(rc, 0, stderr)
        issue = self.harness.issue_data(issue_ref)
        (receipt,) = [c for c in issue["comments"] if (schema.parse_comment_record(c) or {}).get("key") == "receipt:2#1"]
        self.assertEqual(stdout, f"{receipt['url']}\t新记\n")
        self.assertTrue((schema.parse_comment_record(receipt) or {}).get("late"))
        self.assertEqual(issue["body"], before_body)

    def test_unsearchable_output_parent_is_a_validation_error_for_all_entries(self) -> None:
        issue_ref, workdir, receipt_argv = self._start_receipt("Unsearchable output")
        bad_output = self.root / "unsearchable" / "detail.md"
        before_remote = self.harness.store.read_bytes()
        before_log = self.log.read_bytes()
        with _unsearchable_output(bad_output):
            with self.subTest(function="write_text_file_atomic"):
                with self.assertRaises(design_doc.ValidationError) as error:
                    design_doc.write_text_file_atomic("text", bad_output)
                self.assertIsInstance(error.exception.__cause__, PermissionError)

            source = ["--file", str(self.design_file)]
            cases = (
                (["design-convert", *source, "--source-link", "https://wiki.test/1", "--out", str(bad_output)], self.root),
                (["design-split", *source, *self.split_args, "--out-companion", str(bad_output)], self.root),
                (
                    ["design", "--issue", issue_ref, *source, *self.split_args, "--companion-out", str(bad_output)],
                    self.harness.loop_home / ROLE_PARTNER.removeprefix("~/.xxn-loop/"),
                ),
                ([*receipt_argv, "--companion-out", str(bad_output)], workdir),
            )
            for argv, cwd in cases:
                with self.subTest(command=argv[0]):
                    rc, stdout, stderr = self._run_cli(argv, cwd=cwd)
                    self.assertEqual(rc, 1, stderr)
                    self.assertEqual(stdout, "")
                    self.assertIn("ERROR: 写入", stderr)
                    self.assertIn(str(bad_output), stderr)
                    self.assertNotIn("Traceback", stderr)
                    self.assertEqual(self.harness.store.read_bytes(), before_remote)
                    self.assertEqual(self.log.read_bytes(), before_log)
                    self.assertEqual(list(self.intent_dir.glob("*.json")), [])
        self.assertEqual(list(bad_output.parent.iterdir()), [])


class TestTE2DesignTierAndTrustBoundaryValidation(unittest.TestCase):
    _STRICT_VALID_5COL = """# 订单导出改造

## 需求目标
为运营提供按门店和日期导出订单对账表的能力。

## 范围
### 做
- 支持按门店与日期范围导出 xlsx

### 不做
- 暂不支持跨季度批量导出

### 信任边界与明确不防
- 外部不可信输入：校验门店编码、日期范围与导出行数上限
- 受信任本地环境：单用户本机运行目录权限不防

## 验收标准
- AC-1 导出文件包含门店编码与订单号列

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 AC |
| --- | --- | --- | --- | --- | --- |
| TE-1 | 正常导出 | 选择门店 A 与 12-01 点击导出 | 下载 xlsx 含门店编码与订单号列 | 测试环境 | AC-1 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 | 评审深度 |
| --- | --- | --- | --- | --- |
| S-1 | 实现导出接口 | 单测通过 | org/group/orders | 标准独立实证 |
| S-2 | 补齐守门校验 | 权限单测通过 | org/group/orders | 高危追加深审（高危面 #1 guard.py） |

## 涉及仓库
- 主仓：org/group/orders
"""

    def test_tier_matrix_review_depth_and_cli_default(self) -> None:
        # 1) Full 5-col + trust boundary doc passes every tier
        for tier in (None, "直行", "定型", "实证"):
            rep = design_doc.validate_design_doc(
                self._STRICT_VALID_5COL,
                expected_repos=["org/group/orders"],
                tier=tier,
            )
            self.assertTrue(rep.ok, f"tier={tier!r} errors={rep.errors}")

        # Half-width parens & nested parens in 高危追加深审 also pass
        half_paren = self._STRICT_VALID_5COL.replace(
            "高危追加深审（高危面 #1 guard.py）",
            "高危追加深审(高危面 #3 (patrol*.py))",
        )
        self.assertTrue(design_doc.validate_design_doc(half_paren, tier="定型").ok)

        # Reordered 5-column stage header passes
        reordered = self._STRICT_VALID_5COL.replace(
            "| 编号 | 任务 | 完成判定 | 仓库 | 评审深度 |\n| --- | --- | --- | --- | --- |\n"
            "| S-1 | 实现导出接口 | 单测通过 | org/group/orders | 标准独立实证 |\n"
            "| S-2 | 补齐守门校验 | 权限单测通过 | org/group/orders | 高危追加深审（高危面 #1 guard.py） |",
            "| 编号 | 评审深度 | 仓库 | 完成判定 | 任务 |\n| --- | --- | --- | --- | --- |\n"
            "| S-1 | 标准独立实证 | org/group/orders | 单测通过 | 实现导出接口 |",
        )
        self.assertTrue(design_doc.validate_design_doc(reordered, tier="实证").ok)

        # 2) Legacy 4-col doc without trust boundary: fails 定型/实证, passes 直行/None
        for strict_t in ("定型", "实证"):
            rep_s = design_doc.validate_design_doc(VALID_DESIGN_PIPE_WITH_SEP, tier=strict_t)
            self.assertFalse(rep_s.ok)
            self.assertIn("范围", rep_s.missing)
            self.assertIn("阶段拆分", rep_s.missing)
        for loose_t in (None, "直行"):
            self.assertTrue(design_doc.validate_design_doc(VALID_DESIGN_PIPE_WITH_SEP, tier=loose_t).ok)

        # 3) Missing only trust boundary or empty trust boundary fails 定型/实证
        no_tb = self._STRICT_VALID_5COL.replace(
            "### 信任边界与明确不防\n- 外部不可信输入：校验门店编码、日期范围与导出行数上限\n- 受信任本地环境：单用户本机运行目录权限不防\n",
            "",
        )
        rep_no_tb = design_doc.validate_design_doc(no_tb, tier="定型")
        self.assertFalse(rep_no_tb.ok)
        self.assertEqual(rep_no_tb.missing, ["范围"])
        self.assertTrue(design_doc.validate_design_doc(no_tb, tier="直行").ok)

        empty_tb = self._STRICT_VALID_5COL.replace(
            "- 外部不可信输入：校验门店编码、日期范围与导出行数上限\n- 受信任本地环境：单用户本机运行目录权限不防",
            "- TBD",
        )
        rep_empty_tb = design_doc.validate_design_doc(empty_tb, tier="实证")
        self.assertFalse(rep_empty_tb.ok)
        self.assertEqual(rep_empty_tb.missing, ["范围"])

        # 4) Invalid review depth rejected across ALL tiers (including 直行 and None)
        for bad_depth in (
            "随意评审",
            "标准独立实证（多余说明）",
            "高危追加深审",
            "高危追加深审（）",
            "高危追加深审()",
            "高危追加深审（   ）",
            "高危追加深审（TBD）",
            "高危追加深审（写明命中的高危面）",
            "高危追加深审（面1）与（面2）",
        ):
            bad_doc = self._STRICT_VALID_5COL.replace("标准独立实证", bad_depth)
            for tier in (None, "直行", "定型", "实证"):
                with self.subTest(bad_depth=bad_depth, tier=tier):
                    rep_bad = design_doc.validate_design_doc(bad_doc, tier=tier)
                    self.assertFalse(rep_bad.ok, f"expected fail for {bad_depth!r} under tier={tier!r}")
                    self.assertIn("阶段拆分", rep_bad.missing)

        # 5) List-item stage format with 评审深度 label
        list_with_depth = (
            EXPLORE_STYLE_DESIGN
            .replace("### 不做\n- 生产部署。", "### 不做\n- 生产部署。\n### 信任边界与明确不防\n- 校验外部参数，不防本机内存。")
            .replace("仓库：xiet0104/demo。", "仓库：xiet0104/demo。评审深度：标准独立实证。")
        )
        self.assertTrue(design_doc.validate_design_doc(list_with_depth, tier="定型").ok)
        self.assertFalse(design_doc.validate_design_doc(EXPLORE_STYLE_DESIGN, tier="定型").ok)
        bad_list_depth = list_with_depth.replace("评审深度：标准独立实证。", "评审深度：高危追加深审（）。")
        self.assertFalse(design_doc.validate_design_doc(bad_list_depth, tier="直行").ok)

        # 6) Invalid tier raises ValidationError
        with self.assertRaises(design_doc.ValidationError):
            design_doc.validate_design_doc(self._STRICT_VALID_5COL, tier="未知档")

        # 7) CLI `design-check` defaults to 定型, echoes "tier", and respects --tier
        with tempfile.TemporaryDirectory() as td:
            f_legacy = Path(td) / "legacy.md"
            f_strict = Path(td) / "strict.md"
            f_legacy.write_text(VALID_DESIGN_PIPE_WITH_SEP, encoding="utf-8")
            f_strict.write_text(self._STRICT_VALID_5COL, encoding="utf-8")

            buf_def = io.StringIO()
            with redirect_stdout(buf_def):
                rc_def = cli.main(["design-check", "--file", str(f_legacy), "--json"])
            self.assertEqual(rc_def, 1)
            d_def = json.loads(buf_def.getvalue())
            self.assertEqual(d_def["tier"], "定型")
            self.assertFalse(d_def["ok"])

            buf_zh = io.StringIO()
            with redirect_stdout(buf_zh):
                rc_zh = cli.main(["design-check", "--file", str(f_legacy), "--tier", "直行", "--json"])
            self.assertEqual(rc_zh, 0)
            d_zh = json.loads(buf_zh.getvalue())
            self.assertEqual(d_zh["tier"], "直行")
            self.assertTrue(d_zh["ok"])

            buf_ok = io.StringIO()
            with redirect_stdout(buf_ok):
                rc_ok = cli.main(["design-check", "--file", str(f_strict), "--json"])
            self.assertEqual(rc_ok, 0)
            d_ok = json.loads(buf_ok.getvalue())
            self.assertEqual(d_ok["tier"], "定型")
            self.assertTrue(d_ok["ok"])

    def test_design_convert_trust_boundary_mapping_tier_passthrough_and_fold_compat(self) -> None:
        raw_with_tb = """# 带信任边界旧文档

## 背景
实现自动对账。

## 范围
### 做
- 对账任务
### 不做
- 人工干预

## 安全边界
- 校验外部接口签名，不防单机进程内存

## 验收标准
- AC-1 对账准确

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 AC |
| --- | --- | --- | --- | --- | --- |
| TE-1 | 对账 | 执行对账 | 结果准确 | 单测 | AC-1 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 | 评审深度 |
| --- | --- | --- | --- | --- |
| S-1 | 实现对账 | 单测通过 | org/api | 标准独立实证 |

## 涉及仓库
- 主仓：org/api
"""
        conv = design_doc.convert_existing_design_doc(
            raw_with_tb,
            source_link="https://wiki.example.test/tb",
            tier="定型",
        )
        self.assertTrue(conv.validation.ok, conv.validation.errors)
        self.assertIn("### 信任边界与明确不防", conv.markdown)
        self.assertNotIn("安全边界", conv.unmapped_headings)

        # split_oversized_design_doc & prepare_design_submission honor tier passthrough
        big_legacy = VALID_DESIGN_PIPE_WITH_SEP + "\n## 风险与待定问题\n" + ("长说明。" * 100) + "\n"
        sp_strict = design_doc.split_oversized_design_doc(
            big_legacy, max_chars=len(VALID_DESIGN_PIPE_WITH_SEP) + 180, detail_link="docs/d.md", tier="定型"
        )
        self.assertFalse(sp_strict.validation.ok)
        prep_strict = design_doc.prepare_design_submission(VALID_DESIGN_PIPE_WITH_SEP, tier="定型")
        self.assertFalse(prep_strict.report.ok)
        prep_default = design_doc.prepare_design_submission(VALID_DESIGN_PIPE_WITH_SEP)
        self.assertTrue(prep_default.report.ok)

        # Historical fold_issue replay of old 4-column design stays 100% compatible
        with tempfile.TemporaryDirectory() as td:
            forge = FakeForge(Path(td) / "store.json")
            iss = forge.create_issue("org/group/orders", "LegacyDesign", VALID_DESIGN_PIPE_WITH_SEP, "alice", labels=["loop"])
            fh, dh, th = design_doc.compute_design_hashes(VALID_DESIGN_PIPE_WITH_SEP)
            forge.add_comment(
                iss["ref"],
                "alice",
                schema.render_record_comment(
                    "LegacyDesign",
                    {
                        "v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": [],
                        "version": 1, "origin": "用户", "hash": fh, "design_hash": dh, "te_hash": th,
                        "missing": [], "at": "2026-01-01T00:00:00Z",
                    },
                    "legacy design",
                ),
            )
            folded = fold_issue(forge.get_issue(iss["ref"]), "alice")
            self.assertIsNotNone(folded.design)
            assert folded.design is not None
            self.assertEqual(folded.design["version"], 1)
            self.assertEqual(folded.design["missing"], [])

    def test_r1_review_regressions_4col_missing_repo_list_semicolon_dup_label_and_formatted_placeholders(self) -> None:
        # B5: 4-column stage header replacing `仓库` with `评审深度` must return structured error, never KeyError
        bad_4col = VALID_DESIGN_PIPE_WITH_SEP.replace(
            "| 编号 | 任务 | 完成判定 | 仓库 |\n| --- | --- | --- | --- |\n"
            "| S-1 | 实现导出接口与脱敏 | 单测与独立评审无阻塞 | org/group/orders |",
            "| 编号 | 任务 | 完成判定 | 评审深度 |\n| --- | --- | --- | --- |\n"
            "| S-1 | 实现导出接口与脱敏 | 单测与独立评审无阻塞 | 标准独立实证 |",
        )
        for loose_tier in (None, "直行"):
            rep_b5 = design_doc.validate_design_doc(bad_4col, tier=loose_tier)
            self.assertFalse(rep_b5.ok)
            self.assertIn("阶段拆分", rep_b5.missing)
            self.assertTrue(any("仓库" in e for e in rep_b5.errors), rep_b5.errors)
        with tempfile.TemporaryDirectory() as td:
            f_b5 = Path(td) / "b5.md"
            f_b5.write_text(bad_4col, encoding="utf-8")
            buf_b5 = io.StringIO()
            with redirect_stdout(buf_b5):
                rc_b5 = cli.main(["design-check", "--file", str(f_b5), "--tier", "直行", "--json"])
            self.assertEqual(rc_b5, 1)
            self.assertFalse(json.loads(buf_b5.getvalue())["ok"])

        # B6: list-item 评审深度 with semicolon inside parens succeeds; duplicate invalid+valid fails
        list_semi = (
            EXPLORE_STYLE_DESIGN
            .replace("### 不做\n- 生产部署。", "### 不做\n- 生产部署。\n### 信任边界与明确不防\n- 校验外部参数，不防本机内存。")
            .replace("仓库：xiet0104/demo。", "仓库：xiet0104/demo。评审深度：高危追加深审（#1 守门；#2 写权限）。")
        )
        rep_semi = design_doc.validate_design_doc(list_semi, tier="定型")
        self.assertTrue(rep_semi.ok, rep_semi.errors)

        list_dup = list_semi.replace(
            "评审深度：高危追加深审（#1 守门；#2 写权限）。",
            "评审深度：无效；评审深度：标准独立实证。",
            1,
        )
        rep_dup = design_doc.validate_design_doc(list_dup, tier="定型")
        self.assertFalse(rep_dup.ok)
        self.assertIn("阶段拆分", rep_dup.missing)
        self.assertFalse(design_doc.validate_design_doc(list_dup, tier="直行").ok)

        # B7: formatted placeholders (`**待定**`, `` `TBD` ``) and finalized quote marker over `- TBD` fail strict tier
        for formatted_ph in ("- **待定**", "- `TBD`", "- ~~todo~~"):
            doc_ph = self._STRICT_VALID_5COL.replace(
                "- 外部不可信输入：校验门店编码、日期范围与导出行数上限\n- 受信任本地环境：单用户本机运行目录权限不防",
                formatted_ph,
            )
            rep_ph = design_doc.validate_design_doc(doc_ph, tier="定型")
            self.assertFalse(rep_ph.ok, f"expected reject for {formatted_ph!r}")
            self.assertEqual(rep_ph.missing, ["范围"])

        raw_finalized_tbd = """# 已定稿占位安全边界

## 需求目标
实现导出。

## 范围
### 做
- 导出功能
### 不做
- 暂不跨月

## 安全边界
- TBD

## 验收标准
- AC-1 正常导出

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 AC |
| --- | --- | --- | --- | --- | --- |
| TE-1 | 导出 | 运行导出 | 输出文件 | 单测 | AC-1 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 | 评审深度 |
| --- | --- | --- | --- | --- |
| S-1 | 实现导出 | 单测通过 | org/api | 标准独立实证 |

## 涉及仓库
- 主仓：org/api
"""
        conv_tbd = design_doc.convert_existing_design_doc(
            raw_finalized_tbd,
            source_link="https://wiki.example.test/tbd",
            finalized_sections=["安全边界"],
            tier="定型",
        )
        self.assertFalse(conv_tbd.validation.ok)
        self.assertIn("范围", conv_tbd.validation.missing)


if __name__ == "__main__":
    unittest.main()
