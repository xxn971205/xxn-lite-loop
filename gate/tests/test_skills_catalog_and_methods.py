"""PR 1A contract tests: 5.9 default methods, 25 MIT skills, licenses, skills_catalog, and wheel manifest."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
import zipfile
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop.config_schema import (  # noqa: E402
    ASSET_SUBDIRS,
    validate_asset_rel_paths,
    validate_loop_home_layout,
)
from xxn_lite_loop.design_validate import ValidationError  # noqa: E402
from xxn_lite_loop.engine import fold_issue  # noqa: E402
from xxn_lite_loop.engine.actions import _open_unit_action  # noqa: E402
from xxn_lite_loop.schema import render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.skills_catalog import (  # noqa: E402
    ALL_BUNDLED_SKILLS,
    BUNDLED_MIT_SKILLS,
    EXPECTED_METHOD_FILES,
    LICENSE_ATTRIBUTION_FILES,
    METHODS_REPO_DIR,
    NATIVE_SKILLS,
    RETIRED_SKILL_NAMES,
    SKILLS_REPO_DIR,
    SKILL_REGISTRY,
    check_no_host_or_model_binding,
    extract_method_skill_refs,
    find_retired_skill_overrides,
    list_available_skills,
    resolve_skill_path,
    validate_bundled_skills_and_methods,
)


class TestBundledMethodsAndSkillsCatalog(unittest.TestCase):
    def test_protocol_boundaries_and_local_practice(self) -> None:
        methods = {f: (METHODS_REPO_DIR / f).read_text(encoding="utf-8") for f in EXPECTED_METHOD_FILES}
        for name, text in methods.items():
            if name in {"scheduler.md", "patrol.md", "follow.md"}:
                self.assertIn("全篇为 Loop 硬协议", text)
                self.assertNotIn("默认内环实践", text)
            else:
                hard, practice = text.split("## 默认内环实践", 1)
                self.assertIn("## Loop 硬协议", hard)
                self.assertTrue(practice.partition("\n")[2].strip())
        for name in ("common.md", "intake.md", "planning.md"):
            self.assertIn("只读取证", methods[name])
            self.assertIn("并行", methods[name])
        self.assertIn("增量", methods["planning.md"])
        self.assertIn("不增评审轮次", methods["common.md"])
        for name in ("common.md", "delivery.md", "fix.md"):
            self.assertIn("同一 `HEAD`", methods[name])
            self.assertIn("基线", methods[name])
        for name in ("delivery.md", "fix.md"):
            self.assertIn("共享工作树", methods[name])
            self.assertIn("并发重跑", methods[name])
        self.assertIn("信任边界", methods["fix.md"])
        root = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
        for text in (root, methods["common.md"]):
            self.assertIn("本地完整工程方法论", text)
            self.assertIn("无需重复", text)
        for text in (root, (SKILLS_REPO_DIR / "xxn-lite-loop-retro/SKILL.md").read_text(encoding="utf-8")):
            for token in ("models.retro", "独立顶层", "子任务代跑"):
                self.assertIn(token, text)
        first = methods["retro.md"].split("2. **")[0]
        for skill in ("reframe", "sharpen", "benchmark-checklist"):
            self.assertIn(skill, first)

    def test_planning_fanout_and_scheduler_scope_are_hard_protocol(self) -> None:
        for name in ("planning.md", "common.md", "scheduler.md"):
            text = (METHODS_REPO_DIR / name).read_text(encoding="utf-8")
            hard = text.partition("## 默认内环实践")[0]
            if name in ("planning.md", "common.md"):
                with self.subTest(method=name, rule="fanout"):
                    self.assertIn("阶段 2 跨 `>= 3` 个子系统或预计核验 `>= 15` 个源码文件", hard)
                    self.assertIn("即使已有阶段 1 台账或复盘交接材料", hard)
                    self.assertIn("必须先按独立调查域并行扇出只读取证", hard)
                    self.assertIn("主会话汇总定稿", hard)
                    self.assertIn("严禁主会话串行通读全仓", hard)
            if name in ("planning.md", "scheduler.md"):
                with self.subTest(method=name, rule="scope"):
                    self.assertIn("纯调度必须原样投递 `loop brief` 标准简报", hard)
                    self.assertIn("严禁在简报外擅自添加或收窄可改文件白名单", hard)
                    self.assertIn("路线串行依赖", hard)
                    self.assertIn("独立工作分支", hard)

    def test_acceptance_readiness_in_hard_protocol(self) -> None:
        for role, required in {
            "planning": ("按 TE", "构建责任人", "授权", "费用上限", "可复用证据"),
            "scheduler": ("派发阶段 4 前", "当前基线提交", "版本", "签名", "独立审查", "待授权", "复核后再派"),
            "verification": ("基线或产物变化", "不得沿用"),
        }.items():
            with self.subTest(role=role):
                hard = (METHODS_REPO_DIR / f"{role}.md").read_text(encoding="utf-8").partition("## 默认内环实践")[0]
                for item in required:
                    self.assertIn(item, hard)

    def test_stage4_recheck_scope_and_evidence_in_hard_protocol(self) -> None:
        hard = (METHODS_REPO_DIR / "verification.md").read_text(encoding="utf-8").partition("## 默认内环实践")[0]
        self.assertRegex(hard, r"首次.*全量.*修复后默认增量复验")
        self.assertRegex(hard, r"原问题.*直接或间接受影响.*未通过.*未跑.*失效.*缺证")
        self.assertRegex(hard, r"核心链路.*影响不清.*全量")
        self.assertRegex(hard, r"复用.*未受影响.*实跑通过")
        self.assertRegex(hard, r"逐项.*实跑.*复用.*原基线.*证据.*理由")
        self.assertRegex(hard, r"全部 TE.*通过.*问题.*清零")

    def test_smoke_and_full_verification_are_separate_hard_requirements(self) -> None:
        for name in ("fix.md", "verification.md"):
            with self.subTest(method=name):
                text = (METHODS_REPO_DIR / name).read_text(encoding="utf-8")
                hard = text.partition("## 默认内环实践")[0]
                self.assertRegex(hard, r"`3\.修`.*仅跑离线单测.*单场景小样本.*`smoke_repro`")
                self.assertRegex(hard, r"阶段 4.*首验或需重跑.*统一跑一次全套高成本基准")
                self.assertRegex(
                    hard,
                    r"同一 `HEAD`.*上游基础设施或网络瞬时错误.*保留已通过分片.*仅补跑失败分片",
                )

    def test_scheduler_batches_actions_and_hands_off_at_round_end(self) -> None:
        text = (METHODS_REPO_DIR / "scheduler.md").read_text(encoding="utf-8")
        self.assertRegex(text, r"按序串联执行.*已知即时动作")
        self.assertRegex(text, r"仅在轮末或动作失败需重判时.*复核一次全仓 `loop next --json`")
        self.assertRegex(text, r"上下文逼近压缩阈值或跨需求波次.*轮末.*排干.*落账.*交接摘要.*换窗.*无状态续接")

    def test_independent_retro_first_step(self) -> None:
        from xxn_lite_loop.design_validate import check_no_host_call_table

        partner = (METHODS_REPO_DIR / "partner.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(partner.splitlines()), 80)
        self.assertNotRegex(partner, r"\bloop\s+(?:help|retro)\b")
        for token in ("xxn-lite-loop-retro", "preferences.yaml", "models.retro", "独立复盘会话",
                      "只读盘点", "逐项", "子任务代跑", "跳过"):
            self.assertIn(token, partner.split("## 2.")[0])
        skill = (SKILLS_REPO_DIR / "xxn-lite-loop-retro/SKILL.md").read_text(encoding="utf-8")
        first = skill.split("## 第一步")[1].split("## 第二步")[0]
        steps = ("loop help --method retro --bundle", "loop retro metrics",
                 "loop retro validate --file", "停步，等待用户逐项确认")
        positions = [first.index(step) for step in steps]
        self.assertEqual(positions, sorted(positions))
        for text in (partner, skill):
            self.assertEqual(check_no_host_call_table(text), [])
            self.assertEqual(check_no_host_or_model_binding(text), [])
            self.assertTrue(check_no_host_call_table(text + "\nt3_thread_launch"))
            self.assertTrue(check_no_host_or_model_binding(text + "\ngpt-5"))
        self.assertFalse(validate_bundled_skills_and_methods(require_native=True).errors)

    def test_config_location_and_notification_boundaries(self) -> None:
        base = SRC_DIR / "xxn_lite_loop"
        for path in ("methods/partner.md", "methods/release.md", "templates/confirm.md"):
            text = (base / path).read_text(encoding="utf-8")
            for token in ("Loop 主目录的 `.loop-config.json`", "--config", "LOOP_CONFIG"):
                self.assertIn(token, text, path)
        for name, tokens in (
            ("scheduler", ("待您确认", "待裁决", "合并汇报", "静默退场", "过程")),
            ("patrol", ("真实异常", "预筛持续故障", "单次汇总", "静默")),
        ):
            text = (base / "methods" / f"{name}.md").read_text(encoding="utf-8")
            for token in tokens:
                self.assertIn(token, text, name)

    def test_partner_delegated_decisions_in_hard_protocol(self) -> None:
        partner = (METHODS_REPO_DIR / "partner.md").read_text(encoding="utf-8")
        hard = partner.split("## 默认内环实践", 1)[0]
        _, heading, body = hard.partition("授权代拍板与代裁决边界")
        self.assertTrue(heading, "搭档硬协议缺少授权代拍板与代裁决边界")
        section = body.split("\n### ", 1)[0]
        for anchors in (
            ("用户亲自拍板", "显式授权", "单号或批次"),
            ("既定目标与验收标准", "纯技术或流程", "门禁全绿", "不可逆外部影响", "停步等用户"),
            ("复用上游", "单路独立精审", "第二路复核"),
            ("局部契约缺口", "不影响主体架构", "更新设计并放行"),
            ("平台确认或裁决记录", "授权依据", "复核结论", "代拍结果与风险"),
        ):
            with self.subTest(clause=anchors[0]):
                for anchor in anchors:
                    self.assertIn(anchor, section)

    def test_validate_bundled_skills_and_methods_passes_cleanly(self) -> None:
        report = validate_bundled_skills_and_methods(require_native=True)
        self.assertTrue(report.ok, f"Unexpected validation errors: {report.errors}")
        self.assertEqual(report.errors, ())
        self.assertEqual(report.checked_methods, EXPECTED_METHOD_FILES)
        self.assertEqual(len(report.checked_skills), 27)
        self.assertEqual(report.checked_skills, ALL_BUNDLED_SKILLS)
        self.assertEqual(len(ALL_BUNDLED_SKILLS), 27)
        self.assertEqual(NATIVE_SKILLS, ("xxn-lite-loop-help", "xxn-lite-loop-retro"))
        self.assertEqual(set(SKILL_REGISTRY.keys()), set(ALL_BUNDLED_SKILLS))

    def test_require_native_flags_missing_xxn_lite_loop_help(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_methods, tmp_skills = Path(tmp) / "methods", Path(tmp) / "skills"
            shutil.copytree(METHODS_REPO_DIR, tmp_methods)
            shutil.copytree(SKILLS_REPO_DIR, tmp_skills)
            (tmp_skills / "xxn-lite-loop-help" / "SKILL.md").unlink()
            report = validate_bundled_skills_and_methods(
                require_native=True, methods_dir=tmp_methods, skills_dir=tmp_skills
            )
            self.assertFalse(report.ok)
            self.assertTrue(any("skills/xxn-lite-loop-help/SKILL.md" in e for e in report.errors), report.errors)

    def test_methods_line_limits_follow_intact_and_no_unregistered_cli_commands(self) -> None:
        self.assertEqual(len(EXPECTED_METHOD_FILES), 13)
        for fname in EXPECTED_METHOD_FILES:
            path = METHODS_REPO_DIR / fname
            self.assertTrue(path.is_file(), f"Missing {path}")
            text = path.read_text(encoding="utf-8")
            lines = text.splitlines()
            self.assertLessEqual(len(lines), 80, f"{fname} has {len(lines)} lines")
            if fname == "common.md":
                self.assertIn("非作者", text)
                self.assertIn("独立实证", text)
                self.assertIn("高危按需深审", text)
                self.assertIn("独立评审", text)
                self.assertIn("真跑实证", text)
                self.assertIn("直行", text)
                self.assertIn("定型", text)
                self.assertIn("实证", text)
                self.assertIn("免走 Loop（搭档直改）", text)
                self.assertIn("同中「免走 Loop」与「直行」一律归「直行」", text)
                self.assertIn("不裸推主干", text)
                self.assertIn("转入标准 Loop 按三档判据建单", text)
                self.assertNotIn("转「直行」", text)
                self.assertIn("methods/partner.md", text)
                self.assertIn("methods/scheduler.md", text)
                self.assertIn("methods/patrol.md", text)
                self.assertIn("loop help --method", text)
                self.assertIn("tempfile.TemporaryDirectory", text)
                self.assertIn("git init", text)
                self.assertIn("单路非作者独立实证", text)
                self.assertIn("第 2 轮仅复核缺陷修复与回归", text)
                self.assertIn("fix-merge-conflicts", text)
                self.assertIn("单向合入", text)
                self.assertIn("严禁反向合入", text)
            elif fname == "follow.md":
                # #8 accepted follow method must not regress.
                self.assertIn("loop follow check-reply", text)
                self.assertIn("五不红线", text)
                self.assertIn("pending_high_priority_commitments", text)
                self.assertIn("仅允许只读排查命令", text)
                self.assertIn("只读数据库 `SELECT`", text)
                self.assertIn("严禁直接调用 `lark-cli im +messages-resources-download`", text)
                self.assertIn("收到，这件事需要负责人确认，确认后在群里回复。", text)
            else:
                if fname == "patrol.md":
                    for anchor in (
                        "有脚本跑脚本",
                        "有数据源读数据源",
                        "有会话读会话",
                        "零数据源兜底",
                        "0-token",
                        "patrol.interval_minutes",
                        "loop patrol --dry-run",
                        "unverified_session_stale",
                        "partner_handoff_user_waits",
                        "patrol_should_stop=true",
                        "专职分仓/分组巡检",
                        "仅卸载属于本范围的预筛",
                        "严禁触动全局或其他组的定时器",
                        "严禁复用旧窗定时唤醒或 Webhook",
                        "必须当场主动停用/删除自身定时唤醒并确认卸载对应预筛彻底下线",
                        "严禁仅口头回复“已冻结不执行”后继续空转",
                    ):
                        self.assertIn(anchor, text, f"methods/patrol.md missing required clause: {anchor}")
                elif fname == "scheduler.md":
                    for anchor in (
                        "loop next --json",
                        "45 秒",
                        "idle=true",
                        "单次结构化业务汇总",
                        "model_candidates",
                        "用途说明（use）",
                        "按池内剩余顺位降级",
                        "严禁越权调用池外模型",
                        "全池不可用则停止启动并告知搭档",
                        "按 `--issue` 过滤不得退场",
                        "过滤结果不得触发全仓退场或影响其他组",
                        "专职 `--group <组>` / `--repo <仓>` 调度仅依据同范围状态判定并自行退场，不动其他组",
                    ):
                        self.assertIn(anchor, text, f"methods/scheduler.md missing required clause: {anchor}")
                elif fname == "partner.md":
                    for anchor in (
                        "先只读预览",
                        "轻触探",
                        "免走 Loop",
                        "超界或拿不准立即转入标准 Loop 建单",
                        "models.intake",
                        "models.stage",
                        "model_candidates",
                        "严禁越权调用池外模型",
                        "wakeup.scheduler",
                        "wakeup.patrol",
                        "patrol_needed=false",
                        "目标分支",
                        "候选版本",
                        "改动范围",
                        "检查结果",
                        "合并方式",
                        "attend_work",
                        "registration",
                        "host_verified",
                        "H6",
                        "R1–R4",
                        "bro",
                        "ketchup",
                        "retro-notes.md",
                    ):
                        self.assertIn(anchor, text, f"methods/partner.md missing required clause: {anchor}")
                elif fname == "intake.md":
                    for anchor in ("深度可行性", "波及面", "风险评估", "完整 6 节设计与测试期望统一归阶段 2 产出"):
                        self.assertIn(anchor, text, f"methods/intake.md missing required clause: {anchor}")
                    self.assertNotIn("须补齐 6 个必选章节", text)
                elif fname == "planning.md":
                    for anchor in ("0 轮对抗", "最多执行 1 轮", "严禁第 2 轮及以上文字复审循环"):
                        self.assertIn(anchor, text, f"methods/planning.md missing required clause: {anchor}")
                elif fname == "delivery.md":
                    self.assertIn("本地自毁、合成极限常量与风格偏好禁入阻断项", text)
                    for anchor in ("tempfile.TemporaryDirectory", "git init", "单路非作者独立实证", "第 2 轮仅复核缺陷修复与回归", "fix-merge-conflicts", "单向合入", "严禁反向合入"):
                        self.assertIn(anchor, text, f"methods/delivery.md missing required clause: {anchor}")
                elif fname == "ruling.md":
                    self.assertIn("历次失败共享的隐含前提，给出直接证伪依据", text)
                elif fname == "fix.md":
                    for anchor in ("fix-merge-conflicts", "单向合入", "严禁反向合入", "留痕通知"):
                        self.assertIn(anchor, text, f"methods/fix.md missing required clause: {anchor}")
                elif fname == "verification.md":
                    for anchor in ("fix-merge-conflicts", "单向合入", "反向合入", "留痕通知"):
                        self.assertIn(anchor, text, f"methods/verification.md missing required clause: {anchor}")

            if fname == "common.md":
                self.assertIn("loop help --skill", text)
            else:
                self.assertIsNone(
                    re.search(r"\bloop\s+help\b", text, re.IGNORECASE),
                    f"{fname} must not reference `loop help`",
                )
            if fname == "retro.md":
                self.assertIn("loop retro metrics", text)
                self.assertIn("loop retro notes", text)
                self.assertIn("loop retro validate", text)
                self.assertIn("loop retro redact", text)
            else:
                self.assertIsNone(
                    re.search(r"\bloop\s+retro\b", text, re.IGNORECASE),
                    f"{fname} must not reference `loop retro`",
                )

        expected_refs = {
            "common.md": {"technical-writing", "unslop", "bro", "ketchup", "xxn-lite-loop-help", "fix-merge-conflicts", "why", "blast-radius"},
            "partner.md": {"bro", "ketchup"},
            "intake.md": {"how", "reframe", "why", "blast-radius", "sharpen", "figure-it-out"},
            "planning.md": {"architect", "interrogate", "arena"},
            "delivery.md": {
                "tdd", "deslop", "no-comments", "thermo-nuclear-review",
                "thermo-nuclear-code-quality-review", "thermos", "interrogate",
                "fix-merge-conflicts", "why", "blast-radius",
            },
            "fix.md": {
                "deslop", "no-comments", "how", "why", "blast-radius", "tdd", "fix-merge-conflicts",
                "thermo-nuclear-review", "thermo-nuclear-code-quality-review", "thermos",
            },
            "verification.md": {"create-verification-skill", "fix-merge-conflicts", "why", "blast-radius"},
            "release.md": {"make-pr-easy-to-review", "blast-radius"},
            "retro.md": {"reframe", "sharpen", "benchmark-checklist", "recall", "reflect", "xxn-lite-loop-retro"},
            "ruling.md": {"why", "blast-radius"},
        }
        all_referenced_skills: set[str] = set()
        for fname, must_have in expected_refs.items():
            refs = set(extract_method_skill_refs((METHODS_REPO_DIR / fname).read_text(encoding="utf-8")))
            self.assertTrue(must_have.issubset(refs), f"{fname} missing skill refs: {must_have - refs}")
            all_referenced_skills.update(refs)
        self.assertEqual(all_referenced_skills, set(ALL_BUNDLED_SKILLS))

    def test_licenses_and_third_party_notices_complete(self) -> None:
        self.assertEqual(len(BUNDLED_MIT_SKILLS), 25)
        self.assertIn("fix-merge-conflicts", BUNDLED_MIT_SKILLS)
        self.assertEqual(SKILL_REGISTRY["fix-merge-conflicts"].license_file, "LICENSE-cursor-team-kit")
        for fname in LICENSE_ATTRIBUTION_FILES:
            self.assertTrue((SKILLS_REPO_DIR / fname).is_file(), f"Missing {fname}")

        lic_pstack = (SKILLS_REPO_DIR / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("Copyright (c) 2026 Lauren Tan", lic_pstack)
        self.assertIn("Copyright (c) 2026 Michael Denyer", lic_pstack)

        lic_kit = (SKILLS_REPO_DIR / "LICENSE-cursor-team-kit").read_text(encoding="utf-8")
        self.assertIn("Copyright (c) 2026 Cursor", lic_kit)

        lic_thermos = (SKILLS_REPO_DIR / "LICENSE-thermos").read_text(encoding="utf-8")
        self.assertIn("Copyright (c) 2026 Cursor", lic_thermos)

        notices = (SKILLS_REPO_DIR / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        for skill in BUNDLED_MIT_SKILLS:
            self.assertIn(f"`{skill}`", notices)
            self.assertTrue((SKILLS_REPO_DIR / skill / "SKILL.md").is_file())


class TestResolveSkillPathAndLayout(unittest.TestCase):
    def test_resolve_skill_path_fallback_override_readonly_and_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_home = Path(tmp) / "nonexistent-loop-home"
            resolved = resolve_skill_path("how", loop_home=missing_home)
            self.assertEqual(resolved.name, "how")
            self.assertEqual(resolved.source, "默认")
            self.assertEqual(resolved.path, (SKILLS_REPO_DIR / "how" / "SKILL.md").resolve())
            # Strictly read-only: must never create missing loop_home or skills dir.
            self.assertFalse(missing_home.exists())

            # Personal override takes priority over bundled copy.
            override_file = missing_home / "skills" / "how" / "SKILL.md"
            override_file.parent.mkdir(parents=True)
            override_file.write_text("---\nname: how\n---\nPersonal override\n", encoding="utf-8")
            overridden = resolve_skill_path("how", loop_home=missing_home)
            self.assertEqual(overridden.source, "个人")
            self.assertEqual(overridden.path, override_file.resolve())

            # Env resolution honors XXN_LOOP_HOME when loop_home is omitted.
            via_env = resolve_skill_path("how", env={"XXN_LOOP_HOME": str(missing_home)})
            self.assertEqual(via_env.source, "个人")
            self.assertEqual(via_env.path, override_file.resolve())

            available = list_available_skills(loop_home=missing_home)
            self.assertEqual(len(available), 27)
            by_name = {item.name: item for item in available}
            self.assertEqual(by_name["how"].source, "个人")
            self.assertEqual(by_name["why"].source, "默认")
            self.assertEqual(by_name["fix-merge-conflicts"].source, "默认")
            self.assertEqual(by_name["xxn-lite-loop-help"].source, "默认")

            # Simulated Windows-style loop_home on POSIX skips local stat and falls back cleanly.
            if os.name != "nt":
                win_resolved = resolve_skill_path("why", loop_home=r"C:\Users\demo\.xxn-loop")
                self.assertEqual(win_resolved.source, "默认")

        for bad_name in ("", "../how", "..\\how", "how/SKILL.md", "CON", "NUL", "bad:skill", "nonexistent-skill"):
            with self.subTest(bad_name=bad_name):
                with self.assertRaises(ValidationError):
                    resolve_skill_path(bad_name)

    def test_retired_skill_name_tombstone_and_override_discovery(self) -> None:
        self.assertEqual(dict(RETIRED_SKILL_NAMES), {"loop-help": "xxn-lite-loop-help"})
        with tempfile.TemporaryDirectory() as tmp:
            missing_home = Path(tmp) / "nonexistent-loop-home"
            self.assertEqual(find_retired_skill_overrides(missing_home), ())
            self.assertFalse(missing_home.exists(), "find_retired_skill_overrides must be strictly read-only")

            # Even if user has an old personal override directory, resolve_skill_path still raises tombstone error.
            legacy_override = missing_home / "skills" / "loop-help"
            legacy_override.mkdir(parents=True)
            (legacy_override / "SKILL.md").write_text("---\nname: loop-help\n---\nold\n", encoding="utf-8")

            with self.assertRaises(ValidationError) as ctx:
                resolve_skill_path("loop-help", loop_home=missing_home)
            self.assertEqual(
                str(ctx.exception),
                "辅助技能 loop-help 已改名为 xxn-lite-loop-help，请改用 loop help --skill xxn-lite-loop-help",
            )

            self.assertEqual(find_retired_skill_overrides(missing_home), (legacy_override.resolve(),))
            self.assertEqual(
                find_retired_skill_overrides(env={"XXN_LOOP_HOME": str(missing_home)}),
                (legacy_override.resolve(),),
            )
            if os.name != "nt":
                self.assertEqual(find_retired_skill_overrides(r"C:\Users\demo\.xxn-loop"), ())

    def test_resolve_skill_path_rejects_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            outside = root / "outside-secret.md"
            outside.write_text("secret\n", encoding="utf-8")
            target_dir = home / "skills" / "how"
            target_dir.mkdir(parents=True)
            link_path = target_dir / "SKILL.md"
            try:
                os.symlink(outside, link_path)
            except (OSError, NotImplementedError):
                self.skipTest("symlink creation not supported in this environment")
            with self.assertRaises(ValidationError):
                resolve_skill_path("how", loop_home=home)

    def test_resolve_skill_path_rejects_bundled_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_skills_dir = root / "skills"
            (fake_skills_dir / "how").mkdir(parents=True)
            outside = root / "outside.md"
            outside.write_text("outside\n", encoding="utf-8")
            link_path = fake_skills_dir / "how" / "SKILL.md"
            try:
                os.symlink(outside, link_path)
            except (OSError, NotImplementedError):
                self.skipTest("symlink creation not supported in this environment")
            with mock.patch("xxn_lite_loop.skills_catalog.SKILLS_REPO_DIR", fake_skills_dir):
                with self.assertRaises(ValidationError):
                    resolve_skill_path("how", loop_home=root / "missing-home")

    def test_config_schema_layout_checks_skills_subdir(self) -> None:
        self.assertIn("skills", ASSET_SUBDIRS)
        self.assertEqual(validate_asset_rel_paths(["skills/how/SKILL.md"]), [])
        self.assertTrue(validate_asset_rel_paths(["skills/CON/SKILL.md"]))
        self.assertTrue(validate_asset_rel_paths(["skills/bad:name/SKILL.md"]))

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "loop-home"
            (home / "skills" / "how").mkdir(parents=True)
            (home / "skills" / "how" / "SKILL.md").write_text("ok\n", encoding="utf-8")
            self.assertEqual(validate_loop_home_layout(home), [])

            if os.name != "nt":
                (home / "skills" / "CON.md").write_text("bad\n", encoding="utf-8")
                (home / "skills" / "bad:name.md").write_text("bad\n", encoding="utf-8")
                errs = validate_loop_home_layout(home)
                self.assertEqual(len(errs), 2, errs)
                joined = "\n".join(errs)
                self.assertIn("CON.md", joined)
                self.assertIn("bad:name.md", joined)
            else:
                fake_walk = [(str(home / "skills"), ["NUL"], ["bad:name.md"])]
                with mock.patch("xxn_lite_loop.config_schema.os.walk", return_value=fake_walk):
                    errs = validate_loop_home_layout(home)
                self.assertEqual(len(errs), 2, errs)


class TestNegativeViolationDetection(unittest.TestCase):
    def test_host_model_and_tool_bindings_are_rejected_while_follow_cursor_is_allowed(self) -> None:
        self.assertEqual(
            check_no_host_or_model_binding("run `loop follow cursor --expected-cursor abc` and read `git_cursor`"),
            [],
        )

        # Each negative sample tests a single forbidden pattern in isolation so no sibling token masks a miss.
        bad_samples = (
            "## Platform Adaptation",
            "Read references/codex-tools.md",
            "## Models\n- reviewer: fast",
            "Configure reasoning effort here",
            "Use `opus` for this review",
            "Use `sonnet` for this task",
            "Use `haiku` for quick checks",
            "Use `fable` for judgment",
            "Use `gpt-5` here",
            "Use `gemini-2.5-pro` here",
            "Use `deepseek-r1` here",
            "Use `o3` here",
            "Run `delegate_task` directly",
            "Run `spawn_agent` directly",
            "Use the `Agent tool`",
            "Pass `subagent_type`",
            "Call `t3_thread_wait` to poll",
            "Edit `~/.cursor/rules/style.mdc`",
            "Edit `pstack-models.md`",
            "Run `setup-pstack` first",
            "Works in Claude Code",
            "Works in Cursor IDE",
            "Works in Codex",
            "Works in Antigravity",
            "Works in OpenCode",
            "Works in T3 Code",
            "Run `node skills/reflect/scripts/find-transcript.mjs`",
            "Call `AskUserQuestion`",
            "Call `TodoWrite`",
            "Call `TaskCreate`",
        )
        for sample in bad_samples:
            with self.subTest(sample=sample):
                errs = check_no_host_or_model_binding(sample, label="sample")
                self.assertTrue(errs, f"Expected violation for: {sample!r}")

    def test_validator_catches_typos_unregistered_skills_and_reference_links(self) -> None:
        # 1. Typo in method skill reference (`blast-raduis`) must fail closure.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_methods, tmp_skills = Path(tmp) / "methods", Path(tmp) / "skills"
            shutil.copytree(METHODS_REPO_DIR, tmp_methods)
            shutil.copytree(SKILLS_REPO_DIR, tmp_skills)
            (tmp_methods / "ruling.md").write_text("# 裁决\n- 先用 `blast-raduis` 排查\n", encoding="utf-8")
            report = validate_bundled_skills_and_methods(methods_dir=tmp_methods, skills_dir=tmp_skills)
            self.assertFalse(report.ok)
            self.assertTrue(any("blast-raduis" in e for e in report.errors), report.errors)

        # 2. Unregistered skill directory + method ref must fail closure.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_methods, tmp_skills = Path(tmp) / "methods", Path(tmp) / "skills"
            shutil.copytree(METHODS_REPO_DIR, tmp_methods)
            shutil.copytree(SKILLS_REPO_DIR, tmp_skills)
            (tmp_skills / "new-unregistered").mkdir()
            (tmp_skills / "new-unregistered" / "SKILL.md").write_text(
                "---\nname: new-unregistered\n---\nBody\n", encoding="utf-8"
            )
            (tmp_methods / "ruling.md").write_text("# 裁决\n- 先用 `new-unregistered` 排查\n", encoding="utf-8")
            report = validate_bundled_skills_and_methods(methods_dir=tmp_methods, skills_dir=tmp_skills)
            self.assertFalse(report.ok)
            joined = "\n".join(report.errors)
            self.assertIn("new-unregistered", joined)
            self.assertIn("未在 SKILL_REGISTRY 登记", joined)

        # 3. Standard Markdown reference-style link to a missing file must fail closure (single-line & multiline).
        with tempfile.TemporaryDirectory() as tmp:
            tmp_methods, tmp_skills = Path(tmp) / "methods", Path(tmp) / "skills"
            shutil.copytree(METHODS_REPO_DIR, tmp_methods)
            shutil.copytree(SKILLS_REPO_DIR, tmp_skills)
            (tmp_skills / "how" / "SKILL.md").write_text(
                "---\nname: how\n---\nSee [guide][missing-ref].\n\n[missing-ref]: ./does-not-exist.md\n",
                encoding="utf-8",
            )
            report = validate_bundled_skills_and_methods(methods_dir=tmp_methods, skills_dir=tmp_skills)
            self.assertFalse(report.ok)
            self.assertTrue(any("does-not-exist.md" in e for e in report.errors), report.errors)

        # 4. Multiline CommonMark link reference definition (target on next line) on create-verification-skill must fail.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_methods, tmp_skills = Path(tmp) / "methods", Path(tmp) / "skills"
            shutil.copytree(METHODS_REPO_DIR, tmp_methods)
            shutil.copytree(SKILLS_REPO_DIR, tmp_skills)
            (tmp_skills / "create-verification-skill" / "SKILL.md").write_text(
                "---\nname: create-verification-skill\n---\nSee [example][feature-map-example].\n\n"
                "[feature-map-example]:\n  ./references/feature-map-example/READMEE.md\n",
                encoding="utf-8",
            )
            report = validate_bundled_skills_and_methods(methods_dir=tmp_methods, skills_dir=tmp_skills)
            self.assertFalse(report.ok)
            self.assertTrue(any("READMEE.md" in e for e in report.errors), report.errors)

        # 5. Tab-indented triple backticks are NOT a CommonMark code fence; broken links after them must still fail.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_methods, tmp_skills = Path(tmp) / "methods", Path(tmp) / "skills"
            shutil.copytree(METHODS_REPO_DIR, tmp_methods)
            shutil.copytree(SKILLS_REPO_DIR, tmp_skills)
            (tmp_skills / "how" / "SKILL.md").write_text(
                "---\nname: how\n---\n\t```bash\n\techo hi\n\nSee [broken](./missing-after-tab.md).\n",
                encoding="utf-8",
            )
            report = validate_bundled_skills_and_methods(methods_dir=tmp_methods, skills_dir=tmp_skills)
            self.assertFalse(report.ok)
            self.assertTrue(any("missing-after-tab.md" in e for e in report.errors), report.errors)

        # 5b. Multiline label and multiline title CommonMark reference definitions must also be caught.
        for bad_ref_doc, bad_target in (
            ("[multi\nline]: ./missing-multiline-label.md\n", "missing-multiline-label.md"),
            ("[titled-ref]: ./missing-multiline-title.md\n  \"A title\n  across lines\"\n", "missing-multiline-title.md"),
        ):
            with self.subTest(bad_target=bad_target):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_methods, tmp_skills = Path(tmp) / "methods", Path(tmp) / "skills"
                    shutil.copytree(METHODS_REPO_DIR, tmp_methods)
                    shutil.copytree(SKILLS_REPO_DIR, tmp_skills)
                    (tmp_skills / "how" / "SKILL.md").write_text(
                        f"---\nname: how\n---\n{bad_ref_doc}",
                        encoding="utf-8",
                    )
                    report = validate_bundled_skills_and_methods(
                        require_native=True, methods_dir=tmp_methods, skills_dir=tmp_skills
                    )
                    self.assertFalse(report.ok)
                    self.assertTrue(any(bad_target in e for e in report.errors), report.errors)

        # 6. Positive cases: bracketed prose labels followed by fenced block or prose sentence must NOT false-positive.
        for label_text in (
            "[Example]:\n```bash\necho ok\n```\nUse the output above.\n",
            "[Expected result]:\nA short response is printed.\n",
        ):
            with self.subTest(label_text=label_text):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_methods, tmp_skills = Path(tmp) / "methods", Path(tmp) / "skills"
                    shutil.copytree(METHODS_REPO_DIR, tmp_methods)
                    shutil.copytree(SKILLS_REPO_DIR, tmp_skills)
                    (tmp_skills / "how" / "SKILL.md").write_text(
                        f"---\nname: how\n---\n{label_text}",
                        encoding="utf-8",
                    )
                    report = validate_bundled_skills_and_methods(
                        require_native=True, methods_dir=tmp_methods, skills_dir=tmp_skills
                    )
                    self.assertTrue(report.ok, f"Unexpected false positive for {label_text!r}: {report.errors}")

    def test_make_pr_easy_to_review_respects_loop_guard_boundaries(self) -> None:
        text = (SKILLS_REPO_DIR / "make-pr-easy-to-review" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("loop guard", text)
        self.assertNotIn("without explicit user approval", text)
        self.assertIn("Never rewrite already-pushed history", text)

        fmc = (SKILLS_REPO_DIR / "fix-merge-conflicts" / "SKILL.md").read_text(encoding="utf-8")
        self.assertEqual(check_no_host_or_model_binding(fmc, label="fix-merge-conflicts"), [])
        self.assertIn("子代理严禁写 Git、严禁对外发消息", fmc)

    def test_root_skill_md_satisfies_contract_18_and_three_layer_sop(self) -> None:
        root_skill = REPO_ROOT / "SKILL.md"
        self.assertTrue(root_skill.is_file(), f"Missing {root_skill}")
        text = root_skill.read_text(encoding="utf-8")
        self.assertEqual(
            check_no_host_or_model_binding(text, label="SKILL.md"),
            [],
            "Root SKILL.md violated Decision #18 (host/model binding)",
        )
        for required_phrase in (
            "wakeup.scheduler",
            "wakeup.patrol",
            "first_message",
            "run_dir",
            "idle=true",
            "patrol_should_stop=true",
            "retro-notes.md",
            "loop retro notes",
            "loop patrol --help",
            "13 份默认方法论",
            "methods/partner.md",
            "methods/scheduler.md",
            "methods/patrol.md",
            "patrol.interval_minutes",
            "models.intake",
            "model_candidates",
            "严禁越权调用池外模型",
        ):
            self.assertIn(required_phrase, text, f"Root SKILL.md missing three-layer SOP anchor: {required_phrase}")

    def test_root_skill_md_workspace_mode_consistency_with_scheduler_and_actions(self) -> None:
        skill_text = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
        scheduler_text = (METHODS_REPO_DIR / "scheduler.md").read_text(encoding="utf-8")

        self.assertNotIn("单元会话在各自独立 worktree 中先运行", skill_text)
        for anchor in ("交付、修复单元在独立 worktree", "非代码单元按 `workspace_mode=light` 轻量认领", "无需新建工作树或分支"):
            self.assertIn(anchor, skill_text, f"Root SKILL.md missing workspace_mode guidance: {anchor}")

        self.assertIn("交付与修复单元使用独立 worktree", scheduler_text)
        self.assertIn("非代码轻量单元避免自造多余分支", scheduler_text)

        with tempfile.TemporaryDirectory() as tmp:
            forge = FakeForge(Path(tmp) / "forge.json")
            issue = forge.create_issue("team/api", "工作模式一致性", "body", "alice", ["loop"])
            ref = issue["ref"]
            forge.add_comment(
                ref,
                "alice",
                render_record_comment(
                    "承接",
                    {
                        "kind": "intake",
                        "key": "intake",
                        "by": "搭档",
                        "owner": "alice",
                        "source": "用户",
                        "repos": ["team/api"],
                        "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                    },
                    "intake",
                ),
            )
            forge.add_comment(
                ref,
                "alice",
                render_record_comment(
                    "路线",
                    {
                        "kind": "plan",
                        "key": "plan:v1",
                        "by": "搭档",
                        "version": 1,
                        "tier": "定型",
                        "route": ["1", "2", "3", "4", "5", "6"],
                        "confirm": {},
                        "stages": [{"id": "3.1", "name": "交付1", "task": "实现", "done_when": ["C1"]}],
                    },
                    "plan",
                ),
            )
            folded = fold_issue(forge.get_issue(ref), "alice")

            for merge_unit in ("3.1", "3.修-B1"):
                act = _open_unit_action(folded, {"models": {}}, merge_unit, 1, ["plan:v1"])
                self.assertEqual(act["workspace_mode"], "worktree", f"{merge_unit} must use worktree mode")

            for light_unit in ("1", "2", "4", "5", "6"):
                act = _open_unit_action(folded, {"models": {}}, light_unit, 1, ["plan:v1"])
                self.assertEqual(act["workspace_mode"], "light", f"{light_unit} must use light mode")
                self.assertIn("workspace_mode=light", act["then"])
                self.assertIn("禁止自造多余 worktree", act["then"])

    def test_te8_method_line_widths_and_follow_line_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in EXPECTED_METHOD_FILES:
                (root / name).write_text("# 方法\n", encoding="utf-8")
            path = root / "follow.md"
            lines = ["# " + "字" * 158, "````json", "x" * 240, "```", "````",
                     "| 名称 | 内容 |", "| --- | --- |", "| a |" + "字" * 234 + "|", "字" * 160]
            path.write_text("\n".join(lines) + "\n" * 72, encoding="utf-8")
            report = validate_bundled_skills_and_methods(methods_dir=root)
            self.assertTrue(report.ok, report.errors)

            for i in (0, 2, 7, 8):
                lines[i] = " " + lines[i]
            path.write_text("\n".join(lines) + "\n" * 73, encoding="utf-8")
            errors = validate_bundled_skills_and_methods(methods_dir=root).errors
            self.assertIn("methods/follow.md 超出行数上限（81 > 80）", errors)
            for number, limit in ((1, 160), (3, 240), (8, 240), (9, 160)):
                self.assertIn(f"methods/follow.md:{number} 超出行长上限（{limit + 1} > {limit}）", errors)

    def test_te8_file_and_total_character_budgets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            limits = {"common.md": 2800, "partner.md": 3400, "follow.md": 4600}
            for name in EXPECTED_METHOD_FILES:
                size = limits.get(name, 1320)
                (root / name).write_text(("字" * 99 + "\n") * (size // 100) + "字" * (size % 100), encoding="utf-8")
            report = validate_bundled_skills_and_methods(methods_dir=root)
            self.assertTrue(report.ok, report.errors)

            for name, limit in limits.items():
                path = root / name
                original = path.read_text(encoding="utf-8")
                path.write_text(original + "字", encoding="utf-8")
                errors = validate_bundled_skills_and_methods(methods_dir=root).errors
                self.assertIn(f"methods/{name} 超出字符上限（{limit + 1} > {limit}）", errors)
                self.assertIn("methods/ 超出总字符上限（24001 > 24000）", errors)
                path.write_text(original, encoding="utf-8")

    def test_validator_catches_dangling_links_mjs_missing_license_and_line_overflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            tmp_methods = tmp_root / "methods"
            tmp_skills = tmp_root / "skills"
            shutil.copytree(METHODS_REPO_DIR, tmp_methods)
            shutil.copytree(SKILLS_REPO_DIR, tmp_skills)

            # Baseline copied tree is valid.
            self.assertTrue(validate_bundled_skills_and_methods(methods_dir=tmp_methods, skills_dir=tmp_skills).ok)

            # Inject real violations across each category and prove every single one fails.
            (tmp_skills / "LICENSE-thermos").write_text("MIT License\nNo copyright line\n", encoding="utf-8")
            (tmp_skills / "how" / "SKILL.md").write_text(
                "---\nname: how\n---\nSee [broken](../missing/SKILL.md) and scripts/find-transcript.mjs and `automate-me`.\n",
                encoding="utf-8",
            )
            (tmp_skills / "reflect" / "bad.mjs").write_text("console.log(1)\n", encoding="utf-8")
            (tmp_methods / "ruling.md").write_text("# 裁决\n" + "\n".join(f"- line {i}" for i in range(80)), encoding="utf-8")
            (tmp_skills / "xxn-lite-loop-help" / "SKILL.md").unlink()
            (tmp_methods / "intake.md").write_text("# 需求承接\n- 用 `xxn-lite-loop-help` 和 `how`\n", encoding="utf-8")

            report = validate_bundled_skills_and_methods(methods_dir=tmp_methods, skills_dir=tmp_skills)
            self.assertFalse(report.ok)
            joined = "\n".join(report.errors)
            self.assertIn("LICENSE-thermos", joined)
            self.assertIn("悬空相对链接", joined)
            self.assertIn(".mjs", joined)
            self.assertIn("引用了未随包附带的上游 skill: 'automate-me'", joined)
            self.assertIn("methods/ruling.md 超出行数上限（81 > 80）", joined)
            self.assertIn("skills/xxn-lite-loop-help/SKILL.md", joined)


class TestWheelPackagingIncludesSkillsAndMethods(unittest.TestCase):
    def test_pyproject_and_wheel_manifest_include_all_methods_skills_and_licenses(self) -> None:
        data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        packages = data["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"]
        self.assertIn("src/xxn_lite_loop", packages)

        uv_bin = shutil.which("uv")
        if uv_bin is None:
            self.skipTest("uv binary not on PATH")

        with tempfile.TemporaryDirectory() as out_dir:
            proc = subprocess.run(
                [uv_bin, "build", "--wheel", "--offline", "--out-dir", out_dir],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                self.fail(f"uv build --wheel --offline failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
            wheels = list(Path(out_dir).glob("*.whl"))
            self.assertEqual(len(wheels), 1, f"Expected 1 wheel in {out_dir}, got {wheels}")
            with zipfile.ZipFile(wheels[0]) as zf:
                names = set(zf.namelist())

        for fname in EXPECTED_METHOD_FILES:
            self.assertIn(f"xxn_lite_loop/methods/{fname}", names)
        for fname in LICENSE_ATTRIBUTION_FILES:
            self.assertIn(f"xxn_lite_loop/skills/{fname}", names)
        for skill in ALL_BUNDLED_SKILLS:
            self.assertIn(f"xxn_lite_loop/skills/{skill}/SKILL.md", names)
        self.assertIn("xxn_lite_loop/skills/fix-merge-conflicts/SKILL.md", names)
        self.assertIn("xxn_lite_loop/skills/xxn-lite-loop-help/SKILL.md", names)
        for sample_doc in ("README.md", "create-note.md", "search.md"):
            self.assertIn(
                f"xxn_lite_loop/skills/create-verification-skill/references/feature-map-example/{sample_doc}",
                names,
            )


if __name__ == "__main__":
    unittest.main()
