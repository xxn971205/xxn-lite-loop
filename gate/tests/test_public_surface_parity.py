"""Executable examples and retained public contracts for the bundled documentation."""

import json
import os
import re
import tempfile
import unittest
from pathlib import Path

from gate.scenarios.run_scenarios import unit_cli_runner
from gate.tests.hermetic_env import isolate_loop_environment as setUpModule
from gate.tests.test_onboarding_docs import (
    HELP_SKILL_PATH, _INLINE_CLI_CMD_RE, README_PATH, REPO_ROOT, RETRO_SKILL_PATH, SKILL_PATH,
    TRY_IT_PATH, check_public_cli_tokens, expand_doc_loop_commands, extract_fenced_bash_cli_commands,
)
from xxn_lite_loop import loop, track_rules
from xxn_lite_loop.config_schema import CONCURRENCY_FIELDS, validate_repos_config_flags
from xxn_lite_loop.config_template import render_config_template
from xxn_lite_loop.design_validate import check_no_host_call_table
from xxn_lite_loop.retro_notes import RETRO_NOTE_DIMENSIONS
from xxn_lite_loop.skills_catalog import check_no_host_or_model_binding

PACKAGE = REPO_ROOT / "src/xxn_lite_loop"
AGENTS = REPO_ROOT / "AGENTS.md"
METHODS = sorted((PACKAGE / "methods").glob("*.md"))
GUIDES = (SKILL_PATH, HELP_SKILL_PATH, README_PATH, TRY_IT_PATH)
HISTORY = re.compile(
    r"(?m)^#\s+.*\(v\d+\.\d+|`xxn-lite-loop`\s+v\d+\.\d+|旧版\s*v[23]|保留但不再加载|原有旧版|"
    r"说明哪些旧键已合并|不再要求补齐|已废弃的旧|（D2\.5）"
)


def check_fragment(command: str) -> None:
    command = re.sub(r"\[(--[^\]]+)\]", r"\1", command)
    for tokens in expand_doc_loop_commands(command):
        check_public_cli_tokens(loop.build_parser(), tokens[1:])


class PublicSurfaceParity(unittest.TestCase):
    def test_desktop_directory_is_discoverable(self):
        command = "loop desktop capabilities --schema desktop.v1 --json"
        for path in (README_PATH, TRY_IT_PATH, SKILL_PATH, HELP_SKILL_PATH, RETRO_SKILL_PATH,
                     REPO_ROOT / "src/xxn_lite_loop/methods/common.md"):
            self.assertIn(command, path.read_text(encoding="utf-8"), path)
        self.assertIn(command, render_config_template("personal"))
        check_public_cli_tokens(loop.build_parser(), command.split()[1:])

    def test_verification_preview_is_discoverable(self):
        for path in (README_PATH, TRY_IT_PATH, SKILL_PATH, HELP_SKILL_PATH, RETRO_SKILL_PATH):
            self.assert_anchors(path, "loop desktop verification-preview")
        self.assertIn("verification-preview", render_config_template("personal"))
        self.assert_anchors(TRY_IT_PATH, "--plan-stdin", "full_retest: true", "CHANGE-1", "无业务影响")

    def assert_anchors(self, path: Path, *anchors: str) -> None:
        text = path.read_text(encoding="utf-8")
        missing = [a for a in anchors if a not in text]
        self.assertFalse(missing, f"{path.relative_to(REPO_ROOT)} missing {missing}")

    def test_te4_public_command_fragments(self):
        templates = sorted((PACKAGE / "templates").glob("*.md"))
        self.assertTrue(templates)
        for path in [*METHODS, *templates, AGENTS]:
            text = path.read_text(encoding="utf-8")
            for cmd in _INLINE_CLI_CMD_RE.findall(text) + extract_fenced_bash_cli_commands(text):
                if cmd.startswith("loop "):
                    with self.subTest(doc=path.name, command=cmd):
                        check_fragment(cmd)

    def test_te4_fragments_use_the_selected_subcommand(self):
        check_fragment("loop --host-sessions <快照> patrol --dry-run")
        check_fragment("loop follow send [--dry-run]")
        for cmd in ("loop typo", "loop retro typo", "loop retro notes --all-ended",
                    "loop follow send [--typo]", "loop design --json", "loop new --json=true"):
            with self.subTest(command=cmd), self.assertRaises(AssertionError):
                check_fragment(cmd)

    def test_te5_to_te7_shared_capabilities(self):
        for path in GUIDES:
            with self.subTest(doc=path):
                flags = set(re.findall(r"--[a-z-]+", path.read_text(encoding="utf-8")))
                self.assertFalse({"--group", "--repo", "--to-test", "--update-branch"} - flags)
                self.assert_anchors(
                    path, "`groups`", "repos_config.<repo>.owner",
                    "`concurrency`", *sorted(CONCURRENCY_FIELDS), "`tracks`", "`default_track`",
                    "主干纯冲突直修", "`Cwd`", "`cwd`", "`workdir`",
                    "`working_directory`", "retro notes", "授权", "目标与验收不变", "单路独立精审",
                    "最小修正", "复核",
                )

    def test_te5_root_workflow_and_boundaries(self):
        self.assert_anchors(
            SKILL_PATH, "## 三层角色运转闭环", "## 常用入口与命令", "## 宿主中立外部协议",
            "## 规则优先级与方法论", "wakeup.scheduler", "wakeup.patrol", "models.subagent",
            "patrol_should_stop=true", "host_wakeup_cmd", "workspacePaths", "loop config plan-defaults",
            "loop retro notes --add", "--dimension", "--set-watermark", "--pending-issue", "loop retro apply",
            "显式授权", "可代与禁代", "分级把关", "透明留痕",
        )
        skill = SKILL_PATH.read_text(encoding="utf-8")
        chain = skill.split("## 主链路高频写命令", 1)[1].split("\n## ", 1)[0]
        steps = re.split(r"(?m)^\d+\. ", chain)[1:]
        for step, cmd in zip(steps, ("new", "record plan", "design", "record run", "brief", "claim",
                                     "receipt", "merge", "close"), strict=True):
            self.assertIn(f"`loop {cmd} ", step)
        rules = skill.split("## 五条不可关闭底线", 1)[1].split("\n## ", 1)[0]
        for rule in ("无测试期望禁进阶段交付", "Git 写操作只走 `loop` 脚本", "先记账再推进",
                     "简报与回执验真", "设计或测试期望变更必须重确认"):
            self.assertIn(rule, rules)

    def test_te6_help_topics_and_note_dimensions(self):
        parser = loop.build_parser()
        help_parser = check_public_cli_tokens(parser, ["help"])
        choices = help_parser._option_string_actions["--topic"].choices
        help_text = HELP_SKILL_PATH.read_text(encoding="utf-8")
        topics = re.findall(r"`loop help --topic ([\w|-]+) --json`", help_text)
        self.assertIn("retro", choices)
        self.assertIn(set(choices), [set(t.split("|")) for t in topics])

        notes = check_public_cli_tokens(parser, ["retro", "notes"])
        dimension_help = "".join(notes.format_help().split())
        [listed] = re.findall(r"合法规范值：([^（。]+)", dimension_help)
        self.assertCountEqual(listed.split("、"), RETRO_NOTE_DIMENSIONS)
        for path in (HELP_SKILL_PATH, RETRO_SKILL_PATH):
            text = path.read_text(encoding="utf-8")
            dimensions = re.findall(r"`(\w+/\w+)`", text)
            self.assertCountEqual(dimensions, RETRO_NOTE_DIMENSIONS, str(path))

    def test_te6_read_only_guidance(self):
        self.assert_anchors(
            HELP_SKILL_PATH, "先跑只读诊断命令", "按状态字段组织只读答复", "统一收口项", "只读零副作用",
            "--issue", "--include-ended", "--question", "--skill ", "--skills", "--repo-dir", "loop --version",
            "B7", "`*`", "`?`", "`**`", "`[]`", *sorted(track_rules._FIELDS),
            "allow_mainline_merge: true", "delegate_merge: true", "targets", "显式授权", "分级把关", "透明留痕",
            "patrol_capability", "observations", "wakeup.scheduler", "wakeup.patrol", "model_candidates",
            "严禁越权调用池外模型", "全池不可用", "confirm", "gates", "review_limit", "prod_verify",
            "会写入", "rename_skill_override", "manual_cleanup_reason", "子代理严禁写 Git", "严禁对外发消息",
        )

    def test_te6_retro_approval_and_attribution(self):
        self.assert_anchors(
            RETRO_SKILL_PATH, "models.retro", "独立顶层复盘会话", "第一步 只读盘点", "第二步 按批准项执行",
            "loop help --method retro --bundle", "--repo ", "--group ", "--since-watermark", "--since-issue",
            "pending_issues", "loop retro notes --add", "--dimension", "便签三维度", "成本三分账", "四段耗时",
            "静默空窗", "分母", "未提供", "逃逸缺陷", "系统临时目录", "loop retro validate",
            "等待用户逐项确认", "--resolve-id", "--apply", "--set-watermark", "--pending-issue", "回读增量",
            "loop retro redact --check",
        )
        for path in (RETRO_SKILL_PATH, PACKAGE / "methods/retro.md"):
            self.assert_anchors(
                path, "problem_framing", "baseline_comparison", "四路归因", "工程规范与基建", "个人规范与偏好",
                "Loop 本身", "本次需求偶发因素", "review_containment_balance", "why_not_hardened", "next_experiment",
            )

    def test_te7_template_and_multirepo_example(self):
        template = json.loads(render_config_template("json"))
        validate_repos_config_flags(template)
        self.assertEqual(template.get("outbound_redact"), "public")
        self.assertTrue(template["groups"])
        entry = template["repos_config"]["<owner>/<repo>"]
        self.assertEqual(entry.get("outbound_redact"), "public")
        keys = {"forge", "host", "owner", "local_path", "required_ci", "allow_no_ci",
                "allow_mainline_merge", "merge_method", "default_track", "tracks"}
        self.assertFalse(keys - entry.keys())
        self.assertIs(entry["allow_offline"], False)
        for path in (*GUIDES, REPO_ROOT / "docs/status-json-schema.md",
                     PACKAGE / "methods/scheduler.md", PACKAGE / "methods/patrol.md"):
            self.assert_anchors(path, "allow_offline", "offline_skipped_repos", "incomplete_repos")
        self.assertEqual({k for track in entry["tracks"].values() for k in track}, track_rules._FIELDS)
        tracks = track_rules.parse_repo_tracks(entry).tracks.values()
        self.assertTrue(any("*" in rule for track in tracks for rule in track.base))
        self.assertTrue(any("*" not in rule and "?" not in rule for track in tracks for rule in track.base))

        guide = TRY_IT_PATH.read_text(encoding="utf-8")
        section = guide.split("同时管理多个平台和工程组", 1)[1].split("\n### ", 1)[0]
        [example] = re.findall(r"```json\n(.*?)\n```", section, re.S)
        config = json.loads(example)
        self.assertGreaterEqual(len(config["groups"]), 2)
        repos = config["repos_config"].values()
        self.assertTrue(any(len(r["tracks"]) > 1 for r in repos))
        self.assertTrue(any(r.get("forge", config["forge"]) != config["forge"] and
                            r["owner"] != config["owner"] for r in repos))
        dictionaries = [block for block in re.findall(r"```yaml\n(.*?)\n```", guide, re.S) if "public_only:" in block]
        self.assertEqual(len(dictionaries), 1, "上手指南须提供一份含 public_only 的词典示例")
        for sample, policies in (
            (template, {"<owner>/<repo>": "public"}),
            (config, {"acme/api": "public", "shop/mobile": "internal"}),
        ):
            with self.subTest(repos=policies), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                home = root / "home"
                home.mkdir()
                (home / "redact.yaml").write_text(dictionaries[0], encoding="utf-8")
                cfg = root / ".loop-config.json"
                cfg.write_text(json.dumps(sample), encoding="utf-8")
                result = unit_cli_runner().run(
                    ["--config", str(cfg), "config", "check", "--json"], cwd=root,
                    env={**os.environ, "XXN_LOOP_HOME": str(home)},
                )
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                report = json.loads(result.stdout)
                self.assertTrue(report["ok"])
                self.assertEqual(report["outbound_redact"]["default"], "public")
                self.assertEqual(report["outbound_redact"]["repos"], policies)

    def test_outbound_redact_guidance(self):
        for path in (*GUIDES, RETRO_SKILL_PATH, PACKAGE / "methods/common.md", PACKAGE / "methods/retro.md"):
            with self.subTest(doc=path):
                self.assert_anchors(path, "redact.yaml", "outbound_redact", "public_only", "loop config check --json")
        for path in GUIDES:
            self.assert_anchors(path, "internal", "repo_only", "loop doctor --json")

    def test_te7_install_and_onboarding(self):
        for path in (README_PATH, TRY_IT_PATH):
            self.assert_anchors(
                path, "仅有本地 `.whl`", "完整本地源码目录", "install.sh", "install.ps1", "uv tool install",
                "--protocol exit-code", "--protocol decision-json", "loop guard --print-hook-paths",
                "loop-install --upgrade", "xxn-lite-loop-help", "xxn-lite-loop-retro", "成本三分账", "四段耗时",
            )
        self.assert_anchors(
            README_PATH, "## 零个人配置冷启动与接入", "## 文档导航", "方式 A", "方式 B", "XXN_LOOP_SKILL_ROOTS",
            "XXN_LOOP_NO_UPDATE_CHECK=1", "--with-helper-skills", "models.subagent", "五条不可关闭底线",
        )
        self.assert_anchors(
            TRY_IT_PATH, "## Day-0", "## Day-1", "## Day-N", "隔离试跑", "XXN_LOOP_HOME=", "$env:XXN_LOOP_HOME",
            "--target", "--skip-tool-install", "XXN_LOOP_GUARD_TIMEOUT_SECONDS", "workspacePaths", "个人偏好",
            "registration", "known", "needs_answers", "最多 5 问", "confirm_argv", "重入幂等", "--extra-repo",
        )

    def test_te8_current_rules_and_host_neutrality(self):
        for path in (*GUIDES, RETRO_SKILL_PATH, PACKAGE / "config_template.py", *METHODS, AGENTS):
            with self.subTest(doc=path):
                text = path.read_text(encoding="utf-8")
                self.assertNotRegex(text, HISTORY)
                self.assertEqual(check_no_host_call_table(text), [])
                self.assertEqual(check_no_host_or_model_binding(text, label=path.name), [])

    def test_te9_same_change_policy(self):
        agents = AGENTS.read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"^## (\d+)\.", agents, re.M), list("12345678"))
        risks = agents.split("## 4.", 1)[1].split("## 5.", 1)[0]
        self.assertEqual(re.findall(r"^(\d+)\. ", risks, re.M), list("12345"))
        section = agents.split("## 6.", 1)[1].split("## 7.", 1)[0]
        self.assertIn("**对外表面同变更同步规范**", section)
        policy = section.split("**对外表面同变更同步规范**", 1)[1].split("\n- **", 1)[0]
        for path in (*GUIDES, RETRO_SKILL_PATH, PACKAGE / "config_template.py"):
            self.assertIn(f"`{path.relative_to(REPO_ROOT).as_posix()}`", policy)
        for term in ("同一变更", "CLI", "--help", "src/xxn_lite_loop/methods/*.md", ".loop-config.json",
                     "preferences.yaml", "角色协作", "守门 Hook", "复盘", "状态输出", "零翻源码",
                     "当前最新单一规则", "补丁式历史叙事", "运行时", "丢失", "暗降", "隐藏",
                     "test_onboarding_docs.py", "test_public_surface_parity.py", "fast"):
            self.assertIn(term, policy)

    def test_scoped_auto_retire_frozen_window_and_bypass_loop_parity(self):
        from xxn_lite_loop.wakeup import build_wakeup_signals

        patrol_md = (PACKAGE / "methods/patrol.md").read_text(encoding="utf-8")
        scheduler_md = (PACKAGE / "methods/scheduler.md").read_text(encoding="utf-8")
        common_md = (PACKAGE / "methods/common.md").read_text(encoding="utf-8")
        partner_md = (PACKAGE / "methods/partner.md").read_text(encoding="utf-8")

        for text, label in ((patrol_md, "patrol.md"),):
            for anchor in (
                "专职分仓/分组巡检",
                "仅卸载属于本范围的预筛",
                "严禁触动全局或其他组的定时器",
                "严禁复用旧窗定时唤醒或 Webhook",
                "必须当场主动停用/删除自身定时唤醒并确认卸载对应预筛彻底下线",
            ):
                self.assertIn(anchor, text, f"{label} missing {anchor}")

        for anchor in (
            "按 `--issue` 过滤不得退场",
            "过滤结果不得触发全仓退场或影响其他组",
            "专职 `--group <组>` / `--repo <仓>` 调度仅依据同范围状态判定并自行退场，不动其他组",
        ):
            self.assertIn(anchor, scheduler_md, f"scheduler.md missing {anchor}")

        for doc, name in (
            (common_md, "common.md"),
            (SKILL_PATH.read_text(encoding="utf-8"), "SKILL.md"),
        ):
            for anchor in (
                "免走 Loop（搭档直改）",
                "同中「免走 Loop」与「直行」一律归「直行」",
                "不裸推主干",
                "转入标准 Loop 按三档判据建单",
            ):
                self.assertIn(anchor, doc, f"{name} missing {anchor}")
            self.assertNotIn("转「直行」", doc, f"{name} still contains stale escalation wording")
        self.assertIn("免走 Loop", partner_md)
        self.assertIn("超界或拿不准立即转入标准 Loop 建单", partner_md)

        for path in (TRY_IT_PATH, HELP_SKILL_PATH, README_PATH):
            text = path.read_text(encoding="utf-8")
            self.assertIn("免走 Loop", text, str(path))
            self.assertIn("转入标准 Loop 按三档判据建单", text, str(path))
            self.assertNotIn("转「直行」", text, str(path))
            self.assertIn("专职", text, str(path))
            self.assertIn("按 `--issue` 过滤不得退场", text, str(path))

        signals = build_wakeup_signals()
        sched_msg = signals["scheduler"]["first_message"]
        patrol_msg = signals["patrol"]["first_message"]
        for role, msg in (("scheduler", sched_msg), ("patrol", patrol_msg)):
            self.assertEqual(check_no_host_call_table(msg), [], role)
            self.assertEqual(check_no_host_or_model_binding(msg, label=f"wakeup.{role}"), [], role)
        self.assertIn("专职 `--group`/`--repo`", sched_msg)
        self.assertIn("不动其他组", sched_msg)
        self.assertIn("按 `--issue` 过滤不得退场", sched_msg)
        self.assertIn("patrol_should_stop=true", patrol_msg)
        self.assertIn("专职 `--group`/`--repo` 巡检", patrol_msg)
        self.assertIn("严禁复用旧窗定时或 Webhook", patrol_msg)
        self.assertIn("当场主动停用/删除自身定时唤醒并确认卸载对应预筛彻底下线", patrol_msg)
        self.assertIn("按 `--issue` 过滤不得退场", patrol_msg)
