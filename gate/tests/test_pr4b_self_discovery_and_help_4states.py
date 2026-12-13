"""Unit tests for Phase 4B: D3-A self-discovery hardening, --json parity, workspace_mode, and loop_help 4-state首屏."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from help_record_helpers import seed_record as _seed_record  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop import loop_help  # noqa: E402
from xxn_lite_loop import messages  # noqa: E402
from xxn_lite_loop.engine import fold_issue, render_brief_body  # noqa: E402
from xxn_lite_loop.engine.actions import _auto_confirm_action, _open_unit_action  # noqa: E402
from xxn_lite_loop.host_sessions import FileHostSessionStore  # noqa: E402
from xxn_lite_loop.retro_report import parse_retro_report_text, validate_retro_report  # noqa: E402
from xxn_lite_loop.schema import parse_record_file_content  # noqa: E402
from xxn_lite_loop.skills_catalog import check_no_host_or_model_binding  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402

_INTERNAL_CODE_LEAK_RE = re.compile(
    r"(?:brief|ask|bell|confirm|ruling|patrol|receipt|stopped|void|plan|design):[^\s]+|loopwork/[^\s]+|\brun=(?:on|off)\b|\bH6\b",
    re.IGNORECASE,
)


def _run_cli(argv: list[str], *, cwd: Path, env_overrides: dict[str, str]) -> tuple[int, str, str]:
    out_buf, err_buf = io.StringIO(), io.StringIO()
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {
            "LOOP_STORE",
            "LOOP_CONFIG",
            "LOOP_FORGE",
            "XXN_LOOP_SESSION_ROOT",
            "XXN_LOOP_SKILL_ROOTS",
            "XXN_LOOP_HOST_SESSIONS",
            "XXN_LOOP_HOST_TERMINATE_CMD",
        }
    }
    clean_env.update(env_overrides)
    prev_cwd = os.getcwd()
    try:
        os.chdir(cwd)
        with mock.patch.dict(os.environ, clean_env, clear=True), redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = loop_mod.main(argv)
    finally:
        os.chdir(prev_cwd)
    return rc, out_buf.getvalue(), err_buf.getvalue()


class TestPhase4BTemplatesAndValidation(unittest.TestCase):
    def test_builtin_plan_confirm_retro_templates_clean_valid_and_no_phase5_field(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "empty-home"
            home.mkdir()
            env = {"XXN_LOOP_HOME": str(home)}

            for name in ("plan", "confirm", "retro"):
                tpl = messages.load_template(name, loop_home=home)
                self.assertEqual(tpl["source"], "默认")
                self.assertEqual(check_no_host_or_model_binding(tpl["content"]), [], f"{name} leaked host/model")
                rc, out, err = _run_cli(["template", name, "--validate", "--json"], cwd=home, env_overrides=env)
                self.assertEqual(rc, 0, f"{name}: {out}\n{err}")
                self.assertTrue(json.loads(out)["ok"], out)

            plan_tpl = messages.load_template("plan", loop_home=home)
            self.assertIn("mainline_merge", plan_tpl["content"], "Phase 5 plan.md must include mainline_merge")
            self.assertIn("示例 1", plan_tpl["content"])
            self.assertIn("示例 2", plan_tpl["content"])

            confirm_tpl = messages.load_template("confirm", loop_home=home)
            self.assertIn("delegate_merge", confirm_tpl["content"])
            self.assertIn("decision: 拒绝", confirm_tpl["content"])

            retro_tpl = messages.load_template("retro", loop_home=home)
            self.assertTrue(retro_tpl["path"].endswith("retro.json"))
            retro_parsed = parse_retro_report_text(retro_tpl["content"], suffix=".json")
            retro_res = validate_retro_report(retro_parsed)
            self.assertTrue(retro_res.ok, retro_res.errors)
            self.assertEqual(retro_res.warnings, ())

    def test_template_plan_validate_applies_tier_presets_and_keeps_strict_required_checks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            home.mkdir()
            # Plant a broken personal preferences.yaml to prove offline validate stays pure & does not read it
            (home / "preferences.yaml").write_text("gates:\n  非法卡点: 停\n", encoding="utf-8")
            env = {"XXN_LOOP_HOME": str(home)}

            # 1) Minimal 直行 Markdown (only version + tier + stages, omitting gates/confirm/retro/prod_verify/mainline_merge)
            zhixing_md = root / "plan-zhixing.md"
            zhixing_md.write_text(
                "---\n"
                "version: 1\n"
                "tier: 直行\n"
                "stages:\n"
                "  - id: '3.1'\n"
                "    name: 核心交付\n"
                "    task: 实现并自测\n"
                "    done_when:\n"
                "      - TE-1 通过\n"
                "---\n"
                "直行最小模板\n",
                encoding="utf-8",
            )
            rc, out, err = _run_cli(
                ["template", "plan", "--validate", "--file", str(zhixing_md), "--json"],
                cwd=root,
                env_overrides=env,
            )
            self.assertEqual(rc, 0, f"{out}\n{err}")
            self.assertTrue(json.loads(out)["ok"], out)

            # 2) Minimal 直行 pure JSON (exact #147 Phase 6 repro)
            zhixing_json = root / "plan-zhixing.json"
            zhixing_json.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "tier": "直行",
                        "stages": [
                            {
                                "id": "3.1",
                                "name": "核心交付",
                                "task": "实现并自测",
                                "done_when": ["TE-1 通过"],
                            }
                        ],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            rc_j, out_j, err_j = _run_cli(
                ["template", "plan", "--validate", "--file", str(zhixing_json), "--json"],
                cwd=root,
                env_overrides=env,
            )
            self.assertEqual(rc_j, 0, f"{out_j}\n{err_j}")
            self.assertTrue(json.loads(out_j)["ok"], out_j)

            # 3) Explicit valid overrides on top of tier preset pass
            override_ok = root / "plan-override-ok.json"
            override_ok.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "tier": "直行",
                        "gates": {"进入阶段交付": "停"},
                        "confirm": {"确认开工": "开"},
                        "retro": True,
                        "mainline_merge": False,
                        "stages": [{"id": "3.1", "name": "交付", "task": "t", "done_when": ["C1"]}],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            rc_ov, out_ov, err_ov = _run_cli(
                ["template", "plan", "--validate", "--file", str(override_ok), "--json"],
                cwd=root,
                env_overrides=env,
            )
            self.assertEqual(rc_ov, 0, f"{out_ov}\n{err_ov}")
            self.assertTrue(json.loads(out_ov)["ok"], out_ov)

            # 4) Explicit INVALID overrides MUST NOT be clobbered by tier preset
            invalid_cases: list[tuple[str, dict[str, Any], str]] = [
                (
                    "invalid-mainline-confirm",
                    {
                        "version": 1,
                        "tier": "直行",
                        "confirm": {"合并主分支": "关"},
                        "stages": [{"id": "3.1", "name": "交付", "task": "t", "done_when": ["C1"]}],
                    },
                    "合并主分支",
                ),
                (
                    "explicit-null-gates",
                    {
                        "version": 1,
                        "tier": "直行",
                        "gates": None,
                        "stages": [{"id": "3.1", "name": "交付", "task": "t", "done_when": ["C1"]}],
                    },
                    "gates",
                ),
                (
                    "unknown-gate-key",
                    {
                        "version": 1,
                        "tier": "直行",
                        "gates": {"未知卡点": "停"},
                        "stages": [{"id": "3.1", "name": "交付", "task": "t", "done_when": ["C1"]}],
                    },
                    "未知卡点",
                ),
                (
                    "bad-retro-type",
                    {
                        "version": 1,
                        "tier": "直行",
                        "retro": "yes",
                        "stages": [{"id": "3.1", "name": "交付", "task": "t", "done_when": ["C1"]}],
                    },
                    "retro",
                ),
                # 5) Negative cases: no tier missing gates; 定型/实证 missing required fields
                (
                    "no-tier-missing-gates",
                    {
                        "version": 1,
                        "stages": [{"id": "3.1", "name": "交付", "task": "t", "done_when": ["C1"]}],
                    },
                    "gates",
                ),
                (
                    "dingxing-missing-stages",
                    {
                        "version": 1,
                        "tier": "定型",
                    },
                    "stages",
                ),
                (
                    "dingxing-missing-version",
                    {
                        "tier": "定型",
                        "stages": [{"id": "1", "name": "承接", "task": "t", "done_when": ["C1"]}],
                    },
                    "version",
                ),
                (
                    "shizheng-stage-missing-done-when",
                    {
                        "version": 1,
                        "tier": "实证",
                        "stages": [{"id": "1", "name": "承接", "task": "t"}],
                    },
                    "done_when",
                ),
                (
                    "unknown-tier-missing-gates",
                    {
                        "version": 1,
                        "tier": "未知档位",
                        "stages": [{"id": "3.1", "name": "交付", "task": "t", "done_when": ["C1"]}],
                    },
                    "gates",
                ),
            ]
            for label, payload, expect_substr in invalid_cases:
                p = root / f"{label}.json"
                p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                rc_bad, out_bad, _ = _run_cli(
                    ["template", "plan", "--validate", "--file", str(p), "--json"],
                    cwd=root,
                    env_overrides=env,
                )
                self.assertEqual(rc_bad, 1, f"{label} unexpectedly passed: {out_bad}")
                parsed_bad = json.loads(out_bad)
                self.assertFalse(parsed_bad["ok"], f"{label}: {parsed_bad}")
                self.assertTrue(
                    any(expect_substr in e for e in parsed_bad["errors"]),
                    f"{label}: expected {expect_substr!r} in {parsed_bad['errors']}",
                )

    def test_template_receipt_validate_unit_inference_priority_and_no_silent_3_1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            home.mkdir()
            env = {"XXN_LOOP_HOME": str(home)}

            stage2_no_unit = root / "stage2_no_unit.md"
            stage2_no_unit.write_text(
                "---\nstatus: 完成\nchecks:\n  - {id: C1, ok: true, evidence: 'design-check ok'}\n---\n完成规划\n",
                encoding="utf-8",
            )

            # 1. All sources missing -> ok=False (forbid silent "3.1")
            rc_miss, out_miss, _ = _run_cli(
                ["template", "receipt", "--validate", "--file", str(stage2_no_unit)], cwd=root, env_overrides=env
            )
            self.assertEqual(rc_miss, 1)
            res_miss = json.loads(out_miss)
            self.assertFalse(res_miss["ok"])
            self.assertTrue(any("无法识别回执所属阶段/单元" in e for e in res_miss["errors"]), res_miss)

            # 2. --brief infers stage 2 -> ok=True (no reviews required)
            rc_b2, out_b2, _ = _run_cli(
                ["template", "receipt", "--validate", "--brief", "o/r#1:brief:2#1", "--file", str(stage2_no_unit)],
                cwd=root,
                env_overrides=env,
            )
            self.assertEqual(rc_b2, 0, out_b2)
            res_b2 = json.loads(out_b2)
            self.assertTrue(res_b2["ok"])
            self.assertEqual(res_b2["unit"], "2")

            # 3. --brief infers stage 3.1 -> ok=False (reviews required for 3.1)
            rc_b31, out_b31, _ = _run_cli(
                ["template", "receipt", "--validate", "--brief", "o/r#1:brief:3.1#1", "--file", str(stage2_no_unit)],
                cwd=root,
                env_overrides=env,
            )
            self.assertEqual(rc_b31, 1)
            res_b31 = json.loads(out_b31)
            self.assertFalse(res_b31["ok"])
            self.assertEqual(res_b31["unit"], "3.1")
            self.assertTrue(any("reviews" in e for e in res_b31["errors"]), res_b31)

            # 4. --unit beats --brief (even when --brief says 3.1, --unit 2 wins)
            rc_prio, out_prio, _ = _run_cli(
                [
                    "template", "receipt", "--validate",
                    "--unit", "2",
                    "--brief", "o/r#1:brief:3.1#1",
                    "--file", str(stage2_no_unit),
                ],
                cwd=root,
                env_overrides=env,
            )
            self.assertEqual(rc_prio, 0, out_prio)
            self.assertEqual(json.loads(out_prio)["unit"], "2")

            # 5. File inference: stage, unit, refs all work when CLI flags omitted
            for fname, extra_line in (
                ("by_stage.md", 'stage: "2"\n'),
                ("by_unit.md", 'unit: "2"\n'),
                ("by_refs.md", 'refs:\n  - "brief:2#1"\n'),
            ):
                p = root / fname
                p.write_text(
                    f"---\n{extra_line}status: 完成\nchecks:\n  - {{id: C1, ok: true, evidence: 'ok'}}\n---\n正文\n",
                    encoding="utf-8",
                )
                rc_f, out_f, _ = _run_cli(
                    ["template", "receipt", "--validate", "--file", str(p)], cwd=root, env_overrides=env
                )
                self.assertEqual(rc_f, 0, f"{fname}: {out_f}")
                self.assertEqual(json.loads(out_f)["unit"], "2")

            # 6. Malformed --brief rejected cleanly (both with and without --file)
            rc_bad_br, out_bad_br, _ = _run_cli(
                ["template", "receipt", "--validate", "--brief", "not-a-brief", "--file", str(stage2_no_unit)],
                cwd=root,
                env_overrides=env,
            )
            self.assertEqual(rc_bad_br, 1)
            self.assertFalse(json.loads(out_bad_br)["ok"])

            rc_bad_nof, out_bad_nof, _ = _run_cli(
                ["template", "receipt", "--validate", "--brief", "invalid", "--json"],
                cwd=root,
                env_overrides=env,
            )
            self.assertEqual(rc_bad_nof, 1)
            self.assertFalse(json.loads(out_bad_nof)["ok"])

            rc_br_nof, out_br_nof, _ = _run_cli(
                ["template", "receipt", "--validate", "--brief", "o/r#1:brief:2#1", "--json"],
                cwd=root,
                env_overrides=env,
            )
            self.assertEqual(rc_br_nof, 1)
            self.assertFalse(json.loads(out_br_nof)["ok"])

            # Bare `loop template receipt --validate` without --file/--brief/--unit preserves template_check contract
            rc_bare, out_bare, _ = _run_cli(["template", "receipt", "--validate", "--json"], cwd=root, env_overrides=env)
            self.assertEqual(rc_bare, 0, out_bare)
            bare_res = json.loads(out_bare)
            self.assertTrue(bare_res["ok"])
            self.assertEqual(bare_res["mode"], "template_check")

    def test_record_help_and_json_file_compatibility_with_error_line_col(self) -> None:
        parser = loop_mod.build_parser()
        rec_help = parser._subparsers._group_actions[0].choices["record"].format_help()
        self.assertIn("loop template", rec_help)
        self.assertIn("JSON", rec_help)

        # Valid pure JSON with leading whitespace & body extraction
        meta, body = parse_record_file_content('\n  {"version": 1, "tier": "直行", "body": "计划说明"}\n')
        self.assertEqual(meta, {"version": 1, "tier": "直行"})
        self.assertEqual(body, "计划说明")

        # Invalid JSON reports exact line/col and dual-format guidance
        with self.assertRaises(Exception) as ctx:
            parse_record_file_content('\n{\n  "version": 1,\n  bad_key: 2\n}\n')
        msg = str(ctx.exception)
        self.assertIn("第 4 行", msg)
        self.assertIn("列", msg)
        self.assertIn("JSON", msg)
        self.assertIn("YAML frontmatter", msg)


class TestPhase4BJsonSubcommandsWorkspaceModeAndAutoConfirm(unittest.TestCase):
    def test_record_json_file_auto_confirm_copy_five_json_flags_and_workspace_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "loop-home"
            partner = home / "roles" / "搭档"
            sched = home / "roles" / "调度"
            partner.mkdir(parents=True)
            sched.mkdir(parents=True)
            store_path = root / "store.json"
            cfg_path = root / "cfg.json"
            cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["o/r"]}), encoding="utf-8")
            env = {"XXN_LOOP_HOME": str(home)}
            base = ["--store", str(store_path), "--config", str(cfg_path)]

            # 1. Create demand via `loop new`
            design_md = root / "design.md"
            design_md.write_text(
                "# 测试需求\n\n## 需求目标\n目标。\n\n## 范围\n### 做\n- 做A\n### 不做\n- 不做B\n\n"
                "## 验收标准\n- AC-1 标准1\n\n## 测试期望\n| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |\n"
                "| --- | --- | --- | --- | --- | --- |\n| TE-1 | 场景1 | 步骤1 | 期望1 | 单测 | AC-1 |\n\n"
                "## 阶段拆分\n| 编号 | 任务 | 完成判定 | 仓库 |\n| --- | --- | --- | --- |\n"
                "| S-1 | 实现 | 单测通过 | o/r |\n\n## 涉及仓库\n- 主仓：o/r\n",
                encoding="utf-8",
            )
            rc_new, out_new, err_new = _run_cli(
                [*base, "new", "--repo", "o/r", "--title", "4B端到端", "--file", str(design_md), "--json"],
                cwd=partner,
                env_overrides=env,
            )
            self.assertEqual(rc_new, 0, err_new)
            new_payload = json.loads(out_new)
            issue_ref = new_payload.get("issue") or new_payload["ref"]

            # 2. Submit plan via PURE JSON file to `loop record plan --file`
            plan_json = root / "plan.json"
            plan_json.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "tier": "直行",
                        "stages": [
                            {"id": "1", "name": "承接", "task": "澄清", "done_when": ["澄清完成"]},
                            {"id": "3.1", "name": "实现", "task": "编码", "done_when": ["单测通过"]},
                        ],
                        "gates": {"进入需求规划": "自动", "进入阶段交付": "自动"},
                        "confirm": {"承接": "关", "确认开工": "关"},
                        "retro": False,
                        "body": "纯 JSON 路线说明",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            rc_pl, out_pl, err_pl = _run_cli(
                [*base, "record", "plan", "--issue", issue_ref, "--file", str(plan_json), "--json"],
                cwd=partner,
                env_overrides=env,
            )
            self.assertEqual(rc_pl, 0, err_pl)
            self.assertEqual(json.loads(out_pl)["status"], "新记")

            # Verify invalid JSON fails with rc=1 & line/col
            bad_json = root / "bad.json"
            bad_json.write_text('{\n  "state": \n}', encoding="utf-8")
            rc_bad, _, err_bad = _run_cli(
                [*base, "record", "run", "--issue", issue_ref, "--file", str(bad_json)],
                cwd=partner,
                env_overrides=env,
            )
            self.assertEqual(rc_bad, 1)
            self.assertIn("第 3 行", err_bad)

            # Turn run=on via pure JSON
            run_json = root / "run.json"
            run_json.write_text('{"state": "on", "body": "开始推进"}', encoding="utf-8")
            rc_run, _, err_run = _run_cli(
                [*base, "record", "run", "--issue", issue_ref, "--file", str(run_json)],
                cwd=partner,
                env_overrides=env,
            )
            self.assertEqual(rc_run, 0, err_run)

            # 3. Auto-confirm wording check (keeps by="偏好", new answer wording)
            ff = FakeForge(store_path)
            folded = fold_issue(ff.get_issue(issue_ref), "alice")
            auto_act = _auto_confirm_action(folded, "confirm:自动:承接", "1", None, ["plan:v1"], "承接")
            self.assertEqual(auto_act["by"], "偏好")
            self.assertEqual(auto_act["answer"], "按当前路线自动通过（该确认节点已关闭）")
            self.assertNotIn("按个人偏好", auto_act["answer"])
            self.assertNotIn("按偏好", auto_act["then"])

            # Verify open action workspace_mode: light for stage 1, worktree for stage 3.1
            act_s1 = _open_unit_action(folded, {"models": {}}, "1", 1, ["plan:v1"])
            self.assertEqual(act_s1["workspace_mode"], "light")
            self.assertIn("轻量认领", act_s1["then"])
            act_s31 = _open_unit_action(folded, {"models": {}}, "3.1", 1, ["plan:v1"])
            self.assertEqual(act_s31["workspace_mode"], "worktree")

            # 4. Run `loop next --json` -> `loop brief --json` (light mode + copyable validate cmd)
            rc_nx, out_nx, err_nx = _run_cli([*base, "next", "--issue", issue_ref, "--json"], cwd=sched, env_overrides=env)
            self.assertEqual(rc_nx, 0, err_nx)
            acts = json.loads(out_nx)["actions"]
            # Drain any auto-confirm first if emitted
            for a in acts:
                if a["type"] == "记确认（自动通过）":
                    self.assertEqual(a["answer"], "按当前路线自动通过（该确认节点已关闭）")
                    rc_ac, _, err_ac = _run_cli(
                        [*base, "record", "confirm", "--action", a["key"], "--json"], cwd=sched, env_overrides=env
                    )
                    self.assertEqual(rc_ac, 0, err_ac)
                    rc_nx, out_nx, err_nx = _run_cli([*base, "next", "--issue", issue_ref, "--json"], cwd=sched, env_overrides=env)
                    acts = json.loads(out_nx)["actions"]
                    break

            open_act = next(a for a in acts if a["type"] == "开会话")
            self.assertEqual(open_act["workspace_mode"], "light")

            rc_br, out_br, err_br = _run_cli(
                [*base, "brief", "--action", open_act["key"], "--json"], cwd=sched, env_overrides=env
            )
            self.assertEqual(rc_br, 0, err_br)
            br_obj = json.loads(out_br)
            self.assertEqual(br_obj["workspace_mode"], "light")
            fq_brief = br_obj["fq_key"]
            self.assertIn(f"loop template receipt --validate --brief {fq_brief} --file 回执.md", br_obj["brief"])
            self.assertIn("轻量认领", br_obj["brief"])
            self.assertEqual(messages.validate_brief_text(br_obj["brief"], session="阶段", unit_id="1"), [])

            # Dedup replay (`已存在`) also preserves workspace_mode
            rc_br2, out_br2, err_br2 = _run_cli(
                [*base, "brief", "--action", open_act["key"], "--json"], cwd=sched, env_overrides=env
            )
            self.assertEqual(rc_br2, 0, err_br2)
            self.assertEqual(json.loads(out_br2)["workspace_mode"], "light")

            # 5. `loop receipt --json` vs non-json (test light claim + receipt --json)
            rc_clm, out_clm, err_clm = _run_cli(
                [*base, "claim", "--brief", fq_brief, "--mode", "light", "--json"], cwd=root, env_overrides=env
            )
            self.assertEqual(rc_clm, 0, err_clm)
            claim_id = json.loads(out_clm)["claim_id"]

            rcpt_f = root / "rcpt1.md"
            rcpt_f.write_text(
                "---\nstatus: 卡住\nreason: 卡住\nchecks:\n  - {id: C1, ok: false, evidence: '依赖待澄清'}\n---\n尝试过排查，需裁决。\n",
                encoding="utf-8",
            )
            rc_rcpt, out_rcpt, err_rcpt = _run_cli(
                [*base, "receipt", "--brief", fq_brief, "--file", str(rcpt_f), "--claim", claim_id, "--json"],
                cwd=root,
                env_overrides=env,
            )
            self.assertEqual(rc_rcpt, 0, err_rcpt)
            rcpt_json = json.loads(out_rcpt)
            self.assertEqual(rcpt_json["status"], "新记")
            self.assertEqual(rcpt_json["brief"], fq_brief)
            self.assertIn("url", rcpt_json)

            # 6. `loop stop --json`
            rc_nx2, out_nx2, _ = _run_cli([*base, "next", "--issue", issue_ref, "--json"], cwd=sched, env_overrides=env)
            stop_act = next(a for a in json.loads(out_nx2)["actions"] if a["type"] == "结束会话")
            rc_st, out_st, err_st = _run_cli(
                [*base, "stop", "--action", stop_act["key"], "--json"], cwd=sched, env_overrides=env
            )
            self.assertEqual(rc_st, 0, err_st)
            self.assertTrue(json.loads(out_st)["stopped"])

            # 7. Ruling brief + `loop ruling --json`
            rc_nx3, out_nx3, _ = _run_cli([*base, "next", "--issue", issue_ref, "--json"], cwd=sched, env_overrides=env)
            open_rul = next(a for a in json.loads(out_nx3)["actions"] if a["type"] == "开会话" and a["session"] == "裁决")
            self.assertEqual(open_rul["workspace_mode"], "light")
            rc_rb, out_rb, err_rb = _run_cli(
                [*base, "brief", "--action", open_rul["key"], "--json"], cwd=sched, env_overrides=env
            )
            self.assertEqual(rc_rb, 0, err_rb)
            rb_obj = json.loads(out_rb)
            fq_rul = rb_obj["fq_key"]
            self.assertIn(f"loop template ruling --validate --brief {fq_rul} --file 裁决.md", rb_obj["brief"])
            self.assertEqual(messages.validate_brief_text(rb_obj["brief"], session="裁决", unit_id=open_rul["unit"]), [])

            rc_rclm, out_rclm, err_rclm = _run_cli(
                [*base, "claim", "--brief", fq_rul, "--mode", "light", "--json"], cwd=root, env_overrides=env
            )
            self.assertEqual(rc_rclm, 0, err_rclm)
            rul_claim_id = json.loads(out_rclm)["claim_id"]

            rul_f = root / "ruling.md"
            rul_f.write_text('---\noutcome: 返工\ninstructions: "重新澄清"\n---\n依据说明。\n', encoding="utf-8")
            rc_rl, out_rl, err_rl = _run_cli(
                [*base, "ruling", "--brief", fq_rul, "--file", str(rul_f), "--claim", rul_claim_id, "--json"],
                cwd=root,
                env_overrides=env,
            )
            self.assertEqual(rc_rl, 0, err_rl)
            rl_json = json.loads(out_rl)
            self.assertEqual(rl_json["status"], "新记")
            self.assertEqual(rl_json["brief"], fq_rul)

            # 8. `loop close --json`
            rc_cl, out_cl, err_cl = _run_cli(
                [*base, "close", "--issue", issue_ref, "--result", "放弃", "--reason", "测试收尾", "--json"],
                cwd=partner,
                env_overrides=env,
            )
            self.assertEqual(rc_cl, 0, err_cl)
            cl_json = json.loads(out_cl)
            self.assertEqual(cl_json["status"], "新记")
            self.assertTrue(cl_json["key"].startswith("close"), cl_json)

    def test_receipt_and_ruling_without_json_flag_preserve_tsv_format(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "loop-home"
            partner = home / "roles" / "搭档"
            sched = home / "roles" / "调度"
            partner.mkdir(parents=True)
            sched.mkdir(parents=True)
            store_path = root / "store.json"
            cfg_path = root / "cfg.json"
            cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["o/r"]}), encoding="utf-8")
            env = {"XXN_LOOP_HOME": str(home)}
            base = ["--store", str(store_path), "--config", str(cfg_path)]

            ff = FakeForge(store_path)
            iss = ff.create_issue("o/r", "TSV兼容", "正文", "alice", labels=["loop"])
            ref = iss["ref"]
            _seed_record(ff, ref, "alice", {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:00:00+08:00", "owner": "alice", "source": "用户", "repos": ["o/r"],
                "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            }, write_log_home=home)
            _seed_record(ff, ref, "alice", {
                "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:01:00+08:00", "version": 1, "tier": "直行",
                "stages": [{"id": "1", "name": "承接", "task": "澄清", "done_when": ["澄清"]}],
                "gates": {}, "confirm": {"承接": "关"},
            }, write_log_home=home)
            _seed_record(ff, ref, "alice", {
                "v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:02:00+08:00", "state": "on",
            }, write_log_home=home)
            rc_nx, out_nx, _ = _run_cli([*base, "next", "--issue", ref, "--json"], cwd=sched, env_overrides=env)
            open_act = next(a for a in json.loads(out_nx)["actions"] if a["type"] == "开会话")
            rc_br, out_br, _ = _run_cli([*base, "brief", "--action", open_act["key"]], cwd=sched, env_overrides=env)
            fq_brief = json.loads(out_br)["fq_key"]
            rc_clm, out_clm, _ = _run_cli(
                [*base, "claim", "--brief", fq_brief, "--mode", "light", "--json"], cwd=root, env_overrides=env
            )
            claim_id = json.loads(out_clm)["claim_id"]
            rf = root / "r.md"
            rf.write_text(
                "---\nstatus: 卡住\nreason: 卡住\nchecks:\n  - {id: C1, ok: false, evidence: '卡住证据'}\n---\n卡住说明\n",
                encoding="utf-8",
            )
            rc_r, out_r, err_r = _run_cli(
                [*base, "receipt", "--brief", fq_brief, "--file", str(rf), "--claim", claim_id],
                cwd=root,
                env_overrides=env,
            )
            self.assertEqual(rc_r, 0, err_r)
            self.assertRegex(out_r.strip(), r"^https?://\S+\t新记$")

            # Stop session -> open ruling -> submit ruling WITHOUT --json preserves TSV format
            rc_nxs, out_nxs, _ = _run_cli([*base, "next", "--issue", ref, "--json"], cwd=sched, env_overrides=env)
            stop_act = next(a for a in json.loads(out_nxs)["actions"] if a["type"] == "结束会话")
            rc_st, _, err_st = _run_cli([*base, "stop", "--action", stop_act["key"]], cwd=sched, env_overrides=env)
            self.assertEqual(rc_st, 0, err_st)
            rc_nxr, out_nxr, _ = _run_cli([*base, "next", "--issue", ref, "--json"], cwd=sched, env_overrides=env)
            open_rul = next(a for a in json.loads(out_nxr)["actions"] if a["type"] == "开会话" and a["session"] == "裁决")
            rc_rb, out_rb, _ = _run_cli([*base, "brief", "--action", open_rul["key"]], cwd=sched, env_overrides=env)
            fq_rul = json.loads(out_rb)["fq_key"]
            rc_rclm, out_rclm, _ = _run_cli(
                [*base, "claim", "--brief", fq_rul, "--mode", "light", "--json"], cwd=root, env_overrides=env
            )
            rul_claim = json.loads(out_rclm)["claim_id"]
            rulf = root / "ruling_tsv.md"
            rulf.write_text('---\noutcome: 返工\ninstructions: "返工重做"\n---\n依据说明。\n', encoding="utf-8")
            rc_rl, out_rl, err_rl = _run_cli(
                [*base, "ruling", "--brief", fq_rul, "--file", str(rulf), "--claim", rul_claim],
                cwd=root,
                env_overrides=env,
            )
            self.assertEqual(rc_rl, 0, err_rl)
            self.assertRegex(out_rl.strip(), r"^https?://\S+\t新记$")


class TestPhase4BLoopHelpFourSituations(unittest.TestCase):
    def _setup_active_issue(
        self, root: Path, *, seed_local_log: bool, host_unavailable: bool = False, session_state: str | None = "running",
        session_last_activity_at: str | None = None, patrol_interval: int | None = None,
    ) -> tuple[Path, Path, Path, Path, str]:
        home = root / "loop-home"
        home.mkdir(parents=True, exist_ok=True)
        if patrol_interval is not None:
            (home / "preferences.yaml").write_text(f"patrol:\n  interval_minutes: {patrol_interval}\n", encoding="utf-8")
        work = root / "work"
        work.mkdir(exist_ok=True)
        store_path = root / "store.json"
        cfg_path = root / "cfg.json"
        cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["o/r"]}), encoding="utf-8")
        ff = FakeForge(store_path)
        iss = ff.create_issue("o/r", "四情境测试需求", "正文", "alice", labels=["loop"])
        ref = iss["ref"]
        wl_home = home if seed_local_log else None
        _seed_record(ff, ref, "alice", {
            "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
            "at": "2026-12-01T10:00:00+08:00", "owner": "alice", "source": "用户", "repos": ["o/r"],
            "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
        }, write_log_home=wl_home)
        _seed_record(ff, ref, "alice", {
            "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
            "at": "2026-12-01T10:01:00+08:00", "version": 1, "tier": "直行",
            "stages": [{"id": "1", "name": "需求承接", "task": "澄清", "done_when": ["完成"]}],
            "gates": {},
        }, write_log_home=wl_home)
        _seed_record(ff, ref, "alice", {
            "v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [],
            "at": "2026-12-01T10:02:00+08:00", "state": "on",
        }, write_log_home=wl_home)
        _seed_record(ff, ref, "alice", {
            "v": 1, "kind": "brief", "key": "brief:1#1", "by": "调度", "stage": "1", "attempt": 1,
            "refs": [], "at": "2026-12-01T10:03:00+08:00", "title": "承接", "session": "阶段", "done_when": ["完成"],
        }, write_log_home=wl_home)

        if host_unavailable:
            ff.data["host_unavailable"] = True
            ff.save()
        elif session_state is not None:
            fq = f"{ref}:brief:1#1"
            ff.set_session(fq, state=session_state)
            if session_last_activity_at:
                ff.data["sessions"][fq]["last_activity_at"] = session_last_activity_at
                ff.save()
        return home, work, store_path, cfg_path, ref

    def _assert_clean_plain_output(self, payload: dict[str, Any], text_out: str) -> None:
        texts = [str(payload.get("plain_summary") or ""), text_out]
        for rec in payload.get("recommendations") or []:
            texts.extend(str(rec.get(k) or "") for k in ("situation", "action", "partner_prompt", "readonly_cmd_hint"))
        for t in texts:
            self.assertIsNone(_INTERNAL_CODE_LEAK_RE.search(t), f"Internal code leaked: {t!r}")
            self.assertEqual(check_no_host_or_model_binding(t), [], f"Host/model binding leaked: {t!r}")

    def test_situation_1_session_running_verified_with_last_observed_time(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, work, store_path, cfg_path, ref = self._setup_active_issue(
                Path(td),
                seed_local_log=True,
                session_state="running",
                session_last_activity_at="2026-12-01T10:15:00+08:00",
            )
            argv = ["--store", str(store_path), "--config", str(cfg_path), "help", "--issue", ref]
            env_iso = {"XXN_LOOP_HOME": str(home), "HOME": str(home.parent), "USERPROFILE": str(home.parent)}
            rc_j, out_j, err_j = _run_cli([*argv, "--json"], cwd=work, env_overrides=env_iso)
            rc_t, out_t, err_t = _run_cli(argv, cwd=work, env_overrides=env_iso)
            self.assertEqual(rc_j, 0, err_j)
            self.assertEqual(rc_t, 0, err_t)
            p = json.loads(out_j)
            self.assertEqual(p["topic"], "running")
            self.assertEqual(p["work_state"], "running")
            self.assertEqual(p["observations"][0]["situation"], "session_running")
            self.assertEqual(p["observations"][0]["last_observed_at"], "2026-12-01T10:15:00+08:00")
            self.assertIn("会话正在运行", p["plain_summary"])
            self.assertIn("2026-12-01T10:15:00+08:00", p["plain_summary"])
            self.assertIn("最后观察：2026-12-01T10:15:00+08:00", out_t)
            self._assert_clean_plain_output(p, out_t)

    def test_situation_2_host_snapshot_unknown_shows_unknown_and_next_review_hint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, work, store_path, cfg_path, ref = self._setup_active_issue(
                Path(td),
                seed_local_log=True,
                host_unavailable=True,
                patrol_interval=25,
            )
            argv = ["--store", str(store_path), "--config", str(cfg_path), "help", "--issue", ref]
            env_iso = {"XXN_LOOP_HOME": str(home), "HOME": str(home.parent), "USERPROFILE": str(home.parent)}
            rc_j, out_j, err_j = _run_cli([*argv, "--json"], cwd=work, env_overrides=env_iso)
            rc_t, out_t, err_t = _run_cli(argv, cwd=work, env_overrides=env_iso)
            self.assertEqual(rc_j, 0, err_j)
            self.assertEqual(rc_t, 0, err_t)
            p = json.loads(out_j)
            self.assertEqual(p["topic"], "running")
            self.assertEqual(p["observations"][0]["situation"], "host_snapshot_unknown")
            self.assertEqual(p["observations"][0]["last_observed_at"], "2026-12-01T10:03:00+08:00")
            self.assertEqual(p["observations"][0]["observed_source"], "git_record")
            self.assertEqual(p["observations"][0]["configured_patrol_interval_minutes"], 25)
            self.assertIn("状态未知", p["plain_summary"])
            self.assertIn("巡检配置周期为每 25 分钟", p["plain_summary"])
            self.assertIn("核实巡检是否在运行", p["plain_summary"])
            self.assertNotIn("预计约 25 分钟后", p["plain_summary"])
            self.assertIn("最近台账记录：2026-12-01T10:03:00+08:00", p["plain_summary"])
            self.assertNotIn("正在正常推进", p["plain_summary"])
            self.assertNotIn("会话正在运行", p["plain_summary"])
            self.assertIn("loop patrol --dry-run", p["recommendations"][0]["readonly_cmd_hint"])
            self._assert_clean_plain_output(p, out_t)

    def test_r2_regressions_awaiting_scheduler_no_brief_and_file_snapshot_updated_at(self) -> None:
        from dataclasses import replace
        from datetime import datetime, timezone

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "loop-home"
            home.mkdir()
            work = root / "work"
            work.mkdir()
            store_path = root / "store.json"
            cfg_path = root / "cfg.json"
            cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["o/r"]}), encoding="utf-8")
            ff = FakeForge(store_path)
            iss = ff.create_issue("o/r", "待首次派工需求", "正文", "alice", labels=["loop"])
            ref = iss["ref"]
            for rec in (
                {
                    "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                    "at": "2026-12-01T10:00:00+08:00", "owner": "alice", "source": "用户", "repos": ["o/r"],
                    "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                },
                {
                    "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                    "at": "2026-12-01T10:01:00+08:00", "version": 1, "tier": "直行",
                    "stages": [{"id": "1", "name": "需求承接", "task": "澄清", "done_when": ["完成"]}],
                    "gates": {}, "confirm": {"承接": "关"},
                },
                {
                    "v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [],
                    "at": "2026-12-01T10:02:00+08:00", "state": "on",
                },
            ):
                _seed_record(ff, ref, "alice", rec, write_log_home=home)

            env_iso = {"XXN_LOOP_HOME": str(home), "HOME": str(root), "USERPROFILE": str(root)}
            argv = ["--store", str(store_path), "--config", str(cfg_path), "help", "--issue", ref]

            # 1. Before any brief exists (active_sessions == []), never claim a session is running!
            rc1, out1, err1 = _run_cli([*argv, "--json"], cwd=work, env_overrides=env_iso)
            rc1t, out1t, _ = _run_cli(argv, cwd=work, env_overrides=env_iso)
            self.assertEqual(rc1, 0, err1)
            p1 = json.loads(out1)
            self.assertEqual(p1["observations"][0]["situation"], "awaiting_scheduler")
            self.assertNotIn("有会话正在运行", p1["plain_summary"])
            self.assertIn("待调度推进", p1["plain_summary"])
            self.assertNotIn("可等待本阶段产出结果", p1["recommendations"][0]["action"])
            self._assert_clean_plain_output(p1, out1t)

            # 2. Real FileHostSessionStore with snapshot updated_at surfaces updated_at as last_observed_at!
            _seed_record(ff, ref, "alice", {
                "v": 1, "kind": "brief", "key": "brief:1#1", "by": "调度", "stage": "1", "attempt": 1,
                "refs": [], "at": "2026-12-01T10:03:00+08:00", "title": "承接", "session": "阶段", "done_when": ["完成"],
            }, write_log_home=home)
            snap_path = root / "host-sessions.json"
            snap_ts = datetime.now(timezone.utc).isoformat()
            snap_path.write_text(
                json.dumps({"v": 1, "trusted": True, "updated_at": snap_ts, "sessions": {f"{ref}:brief:1#1": {"state": "running"}}}),
                encoding="utf-8",
            )
            hstore = FileHostSessionStore(snap_path)
            orig_build = loop_help.build_cli_runtime

            def _patched_runtime(*a: Any, **kw: Any) -> Any:
                return replace(orig_build(*a, **kw), host_store=hstore)

            with mock.patch.object(loop_help, "build_cli_runtime", side_effect=_patched_runtime):
                rc2, out2, err2 = _run_cli([*argv, "--json"], cwd=work, env_overrides=env_iso)
                rc2t, out2t, _ = _run_cli(argv, cwd=work, env_overrides=env_iso)
            self.assertEqual(rc2, 0, err2)
            p2 = json.loads(out2)
            self.assertEqual(p2["observations"][0]["situation"], "session_running")
            self.assertEqual(p2["observations"][0]["observed_source"], "host_snapshot")
            self.assertEqual(p2["observations"][0]["last_observed_at"], snap_ts)
            self.assertIn(f"最后观察：{snap_ts}", p2["plain_summary"])
            self._assert_clean_plain_output(p2, out2t)

    def test_situation_3_session_exited_pending_patrol_is_blocked_not_running(self) -> None:
        for state_mode in ("exited", None):
            with self.subTest(state_mode=state_mode), tempfile.TemporaryDirectory() as td:
                home, work, store_path, cfg_path, ref = self._setup_active_issue(
                    Path(td),
                    seed_local_log=True,
                    session_state=state_mode,
                    session_last_activity_at="2026-12-01T10:12:00+08:00" if state_mode == "exited" else None,
                )
                argv = ["--store", str(store_path), "--config", str(cfg_path), "help", "--issue", ref]
                env_iso = {"XXN_LOOP_HOME": str(home), "HOME": str(home.parent), "USERPROFILE": str(home.parent)}
                rc_j, out_j, err_j = _run_cli([*argv, "--json"], cwd=work, env_overrides=env_iso)
                rc_t, out_t, err_t = _run_cli(argv, cwd=work, env_overrides=env_iso)
                self.assertEqual(rc_j, 0, err_j)
                self.assertEqual(rc_t, 0, err_t)
                p = json.loads(out_j)
                self.assertEqual(p["topic"], "blocked")
                self.assertEqual(p["work_state"], "blocked")
                self.assertEqual(p["observations"][0]["situation"], "session_exited_pending_patrol")
                expected_ts = "2026-12-01T10:12:00+08:00" if state_mode == "exited" else "2026-12-01T10:03:00+08:00"
                self.assertEqual(p["observations"][0]["last_observed_at"], expected_ts)
                self.assertIn("已退出", p["plain_summary"])
                self.assertIn("巡检复核", p["plain_summary"])
                self.assertIn(expected_ts, p["plain_summary"])
                self.assertNotIn("正在正常推进", p["plain_summary"])
                self.assertNotIn("继续等待", p["recommendations"][0]["action"])
                self._assert_clean_plain_output(p, out_t)

    def test_situation_4_cold_machine_takeover_pending_forbids_waiting_and_points_to_adopt_log(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, work, store_path, cfg_path, ref = self._setup_active_issue(
                Path(td),
                seed_local_log=False,
                session_state="running",
                session_last_activity_at="2026-12-01T10:20:00+08:00",
            )
            argv = ["--store", str(store_path), "--config", str(cfg_path), "help", "--issue", ref]
            env_iso = {"XXN_LOOP_HOME": str(home), "HOME": str(home.parent), "USERPROFILE": str(home.parent)}
            rc_j, out_j, err_j = _run_cli([*argv, "--json"], cwd=work, env_overrides=env_iso)
            rc_t, out_t, err_t = _run_cli(argv, cwd=work, env_overrides=env_iso)
            self.assertEqual(rc_j, 0, err_j)
            self.assertEqual(rc_t, 0, err_t)
            p = json.loads(out_j)
            self.assertEqual(p["topic"], "blocked")
            self.assertEqual(p["work_state"], "blocked")
            self.assertEqual(p["observations"][0]["situation"], "takeover_pending")
            self.assertEqual(p["observations"][0]["last_observed_at"], "2026-12-01T10:20:00+08:00")
            self.assertIn("待接管", p["plain_summary"])
            self.assertIn(f"loop sync --adopt-log --issue {ref}", p["plain_summary"])
            self.assertIn("2026-12-01T10:20:00+08:00", p["plain_summary"])
            self.assertNotIn("正在正常推进", p["plain_summary"])
            self.assertNotIn("继续等待", p["plain_summary"])
            rec0 = p["recommendations"][0]
            self.assertEqual(rec0["priority"], "high")
            self.assertIn(f"loop sync --adopt-log --issue {ref}", rec0["action"])
            self.assertNotIn("继续等待", rec0["action"])
            self._assert_clean_plain_output(p, out_t)


if __name__ == "__main__":
    unittest.main()
