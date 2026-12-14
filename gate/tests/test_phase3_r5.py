"""Unit tests for Phase 3 deterministic R5 items (Opus Note 7, Astra B2)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from xxn_lite_loop.engine import (
    _model_for_role,
    _model_spec_for_role,
    _open_unit_action,
    _stage_substage_model_key,
    check_d1_completion_conditions,
    default_baseline_branch,
    evaluate_issue,
    fold_issue,
)
from xxn_lite_loop.forge import HostSessionSnapshot
from xxn_lite_loop.paths import is_delivery_substage, is_fix_batch_unit, is_merge_unit
from xxn_lite_loop.schema import ValidationError, pr_token, render_record_comment, validate_record
from xxn_lite_loop.store import FakeForge


def _seed_completed_issue(forge: FakeForge, *, stopped: bool = True, with_follow: bool = False) -> str:
    iss = forge.create_issue("team/api", "d1-unit", "design body", "alice", ["loop"])
    ref = iss["ref"]
    records: list[dict[str, Any]] = [
        {
            "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
            "owner": "alice", "source": "用户", "repos": ["team/api"],
            "brought": {"需求说明": "design body", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            "at": "2026-12-05T23:59:59Z",
        },
        {
            "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
            "version": 1, "retro": False, "prod_verify": False, "review_limit": 2,
            "follow_group": "g1", "redo": [],
            "gates": {"进入阶段交付": "自动"},
            "confirm": {"确认开工": "关", "合并进基线": "关"},
            "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"]}],
            "at": "2026-12-06T00:00:00Z",
        },
        {
            "v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [],
            "state": "on", "at": "2026-12-06T00:00:01Z",
        },
        {
            "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
            "refs": [], "title": "t", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#1/team+api",
            "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1", "at": "2026-12-06T00:00:02Z",
        },
        {
            "v": 1, "kind": "review", "key": "review:3.1#1-r1", "by": "阶段", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1"], "round": 1, "pass": True, "blocking": 0, "at": "2026-12-06T00:00:02Z",
        },
        {
            "v": 1, "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1"], "status": "完成", "result": "通过",
            "checks": [{"id": "C1", "ok": True, "evidence": "ok"}], "at": "2026-12-06T00:00:03Z",
        },
        {
            "v": 1, "kind": "confirm", "key": f"confirm:自动:合并进基线:3.1#1:{pr_token('team/api#10')}:{'a' * 8}", "by": "偏好",
            "stage": "3.1", "attempt": 1, "refs": ["receipt:3.1#1"], "topic": "合并进基线",
            "decision": "同意", "pr": "team/api#10", "head": "a" * 40, "at": "2026-12-06T00:00:04Z",
        },
    ]
    if stopped:
        records.append(
            {
                "v": 1, "kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度",
                "stage": "3.1", "attempt": 1, "brief": "brief:3.1#1", "refs": ["brief:3.1#1"], "at": "2026-12-06T00:00:05Z",
            }
        )
    if with_follow:
        records.extend(
            [
                {
                    "v": 1, "kind": "follow", "key": "follow:1", "by": "搭档", "stage": "",
                    "refs": [], "action": "开始", "group": "g1", "at": "2026-12-06T00:00:06Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:跟进#1", "by": "调度", "stage": "跟进", "attempt": 1,
                    "refs": ["follow:1"], "title": "follow", "session": "跟进",
                    "workdir": "~/.xxn-loop/work/team+api-1/跟进#1/team+api",
                    "done_when": ["跟进"], "at": "2026-12-06T00:00:07Z",
                },
            ]
        )
    for rec in records:
        forge.add_comment(ref, render_record_comment("d1-unit", rec, rec["kind"]), author="alice")
    base = default_baseline_branch(iss)
    forge.set_pr(ref, "3.1#1", pr_id="team/api#10", head="a" * 40, repo="team/api", base_branch=base)
    forge.mark_pr_merged(ref, "3.1#1", pr_id="team/api#10", head="a" * 40, repo="team/api", base_branch=base)
    return ref


class TestOpusNote7ModelForRole(unittest.TestCase):
    def test_model_for_role_exact_mapping_and_no_stage_fallback(self) -> None:
        cfg_stage_only = {"models": {"stage": "m-stage"}}
        self.assertEqual(_model_for_role(cfg_stage_only, "阶段"), "m-stage")
        for other_role in ("修复", "裁决", "跟进", "复盘", "未知角色", ""):
            self.assertIsNone(_model_for_role(cfg_stage_only, other_role))

        cfg_all = {
            "models": {
                "stage": "  m-stage  ",
                "fix": "m-fix",
                "ruling": "m-ruling",
                "follow": "m-follow",
                "retro": "m-retro",
            }
        }
        self.assertEqual(_model_for_role(cfg_all, "阶段"), "m-stage")
        self.assertEqual(_model_for_role(cfg_all, "修复"), "m-fix")
        self.assertEqual(_model_for_role(cfg_all, "裁决"), "m-ruling")
        self.assertEqual(_model_for_role(cfg_all, "跟进"), "m-follow")
        self.assertEqual(_model_for_role(cfg_all, "复盘"), "m-retro")
        self.assertIsNone(_model_for_role(cfg_all, "调度"))

        cfg_blanks = {
            "models": {
                "stage": "   ",
                "fix": "",
                "ruling": None,
                "follow": True,
                "retro": "\n\t",
            }
        }
        for role in ("阶段", "修复", "裁决", "跟进", "复盘"):
            self.assertIsNone(_model_for_role(cfg_blanks, role))

        # R1 Note 1: non-string values (0, [], {}, False) must return None, never stringify
        cfg_non_str = {"models": {"stage": 0, "fix": [], "ruling": {}, "follow": False, "retro": 42}}
        for role in ("阶段", "修复", "裁决", "跟进", "复盘"):
            self.assertIsNone(_model_for_role(cfg_non_str, role))

        self.assertIsNone(_model_for_role({}, "阶段"))
        self.assertIsNone(_model_for_role({"models": None}, "阶段"))

    def test_te2_regex_z_anchor_and_corrupted_record_on_trailing_newline(self) -> None:
        self.assertTrue(is_delivery_substage("3.1"))
        self.assertFalse(is_delivery_substage("3.1\n"))
        self.assertTrue(is_fix_batch_unit("3.修-B1"))
        self.assertFalse(is_fix_batch_unit("3.修-B1\n"))
        self.assertTrue(is_merge_unit("3.修-b2", case_insensitive=True))
        self.assertFalse(is_merge_unit("3.修-b2\n", case_insensitive=True))

        bad_plan_rec = {
            "v": 1,
            "kind": "plan",
            "key": "plan:v1",
            "by": "搭档",
            "stage": "",
            "refs": [],
            "version": 1,
            "stages": [{"id": "3.1\n", "name": "坏交付", "task": "t", "done_when": ["C1"]}],
            "gates": {"进入阶段交付": "自动"},
            "confirm": {"确认开工": "关"},
            "retro": False,
            "at": "2026-12-06T00:00:00Z",
        }
        with self.assertRaises(ValidationError):
            validate_record(bad_plan_rec)

        with tempfile.TemporaryDirectory() as td:
            forge = FakeForge(Path(td) / "forge.json", default_author="alice")
            iss = forge.create_issue("team/api", "newline-stage", "body", "alice", ["loop"])
            ref = iss["ref"]
            forge.add_comment(
                ref,
                render_record_comment(
                    "intake",
                    {
                        "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                        "owner": "alice", "source": "用户", "repos": ["team/api"],
                        "brought": {"需求说明": "body", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                        "at": "2026-12-05T23:59:59Z",
                    },
                    "intake",
                ),
                author="alice",
            )
            forge.add_comment(ref, render_record_comment("bad-plan", bad_plan_rec, "plan"), author="alice")
            folded = fold_issue(forge.get_issue(ref), "alice")
            self.assertTrue(folded.corrupted, "Historical plan with '3.1\\n' must be flagged as corrupted_record")

    def test_te2_and_te3_substage_resolution_pools_and_non_stage_zero_fallback(self) -> None:
        self.assertEqual(_stage_substage_model_key("1"), "intake")
        self.assertEqual(_stage_substage_model_key("2"), "planning")
        self.assertEqual(_stage_substage_model_key("3"), "delivery")
        self.assertEqual(_stage_substage_model_key("3.1"), "delivery")
        self.assertEqual(_stage_substage_model_key("3.2"), "delivery")
        self.assertEqual(_stage_substage_model_key("4"), "verification")
        self.assertEqual(_stage_substage_model_key("5"), "release")
        for invalid in (None, 123, "", "3.0", "3.01", "3.1\n", "3.修-B1", "6", "跟进", "裁决:x"):
            self.assertIsNone(_stage_substage_model_key(invalid), f"Expected None for {invalid!r}")

        stage_pool = [{"model": "s-1", "use": "通用阶段"}, {"model": "s-2"}]
        intake_pool = [{"model": "in-1", "use": "深度可行性"}, {"model": "in-2"}]
        cfg_mixed = {
            "models": {
                "stage": stage_pool,
                "intake": intake_pool,
                "planning": "plan-solo",
                "delivery": "   ",
                "verification": ["dup-m", "dup-m"],
                "release": 999,
            }
        }
        self.assertEqual(_model_spec_for_role(cfg_mixed, "阶段", unit_id="1"), ("in-1", intake_pool))
        self.assertEqual(_model_for_role(cfg_mixed, "阶段", unit_id="1"), "in-1")
        self.assertEqual(_model_spec_for_role(cfg_mixed, "阶段", unit_id="2"), ("plan-solo", None))
        for fallback_uid in ("3", "3.1", "3.2", "4", "5", None, "3.0", "3.01", "3.1\n"):
            self.assertEqual(_model_spec_for_role(cfg_mixed, "阶段", unit_id=fallback_uid), ("s-1", stage_pool))

        cfg_single_stage = {"models": {"stage": "s-single", "delivery": [{"model": "d-1", "use": "复杂"}, {"model": "d-2"}]}}
        self.assertEqual(
            _model_spec_for_role(cfg_single_stage, "阶段", unit_id="3.1"),
            ("d-1", [{"model": "d-1", "use": "复杂"}, {"model": "d-2"}]),
        )
        self.assertEqual(_model_spec_for_role(cfg_single_stage, "阶段", unit_id="4"), ("s-single", None))

        for non_stage_role in ("修复", "裁决", "跟进", "复盘"):
            self.assertEqual(_model_spec_for_role(cfg_mixed, non_stage_role, unit_id="3.修-B1"), (None, None))
            self.assertEqual(_model_spec_for_role(cfg_single_stage, non_stage_role), (None, None))

        cfg_non_stage = {"models": {"stage": "s-only", "fix": [{"model": "fix-1", "use": "疑难修复"}, {"model": "fix-2"}]}}
        self.assertEqual(
            _model_spec_for_role(cfg_non_stage, "修复", unit_id="3.修-B1"),
            ("fix-1", [{"model": "fix-1", "use": "疑难修复"}, {"model": "fix-2"}]),
        )

    def test_te2_cli_next_passes_substage_models_pools_placeholder_3_and_brief_zero_leak(self) -> None:
        src_dir = Path(__file__).resolve().parents[2] / "src"
        design_body = (
            "# 端到端模型测试\n\n## 需求目标\n验证模型透传与简报隔离。\n\n## 范围\n### 做\n- 验证\n### 不做\n- 无\n\n"
            "## 验收标准\n- AC-1 透传正确\n\n## 测试期望\n| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |\n"
            "| --- | --- | --- | --- | --- | --- |\n| TE-1 | s | step | ok | unit | AC-1 |\n\n"
            "## 阶段拆分\n| 编号 | 任务 | 完成判定 | 仓库 |\n| --- | --- | --- | --- |\n| S-1 | 交付 | C1 | team/api |\n\n"
            "## 涉及仓库\n- 主仓：team/api\n"
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            loop_home = root / ".xxn-loop"
            partner_dir = loop_home / "roles" / "搭档"
            sched_dir = loop_home / "roles" / "调度"
            partner_dir.mkdir(parents=True)
            sched_dir.mkdir(parents=True)
            (loop_home / "preferences.yaml").write_text(
                "models:\n"
                "  stage:\n"
                "    - model: secret-stage-pool-1\n"
                "      use: 通用阶段默认用途\n"
                "    - secret-stage-pool-2\n"
                "  intake:\n"
                "    - model: secret-intake-1\n"
                "      use: 深度可行性专用说明\n"
                "    - secret-intake-2\n"
                "  planning: secret-plan-solo\n"
                "  delivery:\n"
                "    - model: secret-delivery-1\n"
                "      use: 交付首选说明\n"
                "    - secret-delivery-2\n"
                "  verification: secret-verify-solo\n"
                "  release: null\n",
                encoding="utf-8",
            )
            cfg_path = root / "config.json"
            cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["team/api"]}), encoding="utf-8")
            store_path = root / "forge.json"
            forge = FakeForge(store_path, default_author="alice")
            forge.save()
            env = {**os.environ, "XXN_LOOP_HOME": str(loop_home), "PYTHONPATH": str(src_dir)}

            def _cli(cwd: Path, argv: list[str]) -> dict[str, Any]:
                proc = subprocess.run(
                    [sys.executable, "-m", "xxn_lite_loop.loop", "--config", str(cfg_path), "--store", str(store_path), *argv],
                    cwd=str(cwd), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
                )
                self.assertEqual(proc.returncode, 0, f"argv={argv}\nstdout={proc.stdout}\nstderr={proc.stderr}")
                return json.loads(proc.stdout)

            intake_f = root / "intake.md"
            intake_f.write_text("---\nsource: 用户\n---\n需求正文\n", encoding="utf-8")
            design_f = root / "design.md"
            design_f.write_text(design_body, encoding="utf-8")
            run_f = root / "run.md"
            run_f.write_text("---\nstate: on\n---\n开工\n", encoding="utf-8")

            def _seed_and_next(stages: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
                ref = _cli(partner_dir, ["new", "--repo", "team/api", "--title", f"m-{stages[0]['id']}", "--file", str(intake_f)])["issue"]
                _cli(partner_dir, ["design", "--issue", ref, "--file", str(design_f)])
                plan_f = root / f"plan-{stages[0]['id']}.json"
                plan_f.write_text(
                    json.dumps(
                        {
                            "version": 1,
                            "tier": "定型",
                            "stages": stages,
                            "gates": {"进入需求规划": "自动", "进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
                            "confirm": {"承接": "关", "需求设计": "关", "测试期望": "关", "确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
                            "retro": False,
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                _cli(partner_dir, ["record", "plan", "--issue", ref, "--file", str(plan_f), "--json"])
                _cli(partner_dir, ["record", "run", "--issue", ref, "--file", str(run_f), "--json"])
                for _ in range(5):
                    nx = _cli(sched_dir, ["next", "--issue", ref, "--json"])
                    if nx["actions"] and nx["actions"][0]["type"] == "记确认（自动通过）":
                        _cli(sched_dir, ["record", "confirm", "--action", nx["actions"][0]["key"], "--json"])
                        continue
                    return ref, nx
                self.fail(f"Failed to drain auto-confirms for {stages}")

            _, nx_3 = _seed_and_next([{"id": "3", "name": "占位交付", "task": "t", "done_when": ["C1"]}])
            self.assertEqual(nx_3["actions"][0]["type"], "记门铃并敲门铃")
            self.assertTrue(all(a["type"] != "开会话" for a in nx_3["actions"]))

            expected_cases = (
                ("1", "secret-intake-1", [{"model": "secret-intake-1", "use": "深度可行性专用说明"}, {"model": "secret-intake-2"}]),
                ("2", "secret-plan-solo", None),
                ("3.1", "secret-delivery-1", [{"model": "secret-delivery-1", "use": "交付首选说明"}, {"model": "secret-delivery-2"}]),
                ("4", "secret-verify-solo", None),
                ("5", "secret-stage-pool-1", [{"model": "secret-stage-pool-1", "use": "通用阶段默认用途"}, {"model": "secret-stage-pool-2"}]),
            )
            delivery_ref, delivery_action_key = "", ""
            for st_id, exp_model, exp_cands in expected_cases:
                ref, nx = _seed_and_next([{"id": st_id, "name": f"阶段{st_id}", "task": "t", "done_when": ["C1"]}])
                act = nx["actions"][0]
                self.assertEqual(act["type"], "开会话", (st_id, act))
                self.assertEqual(act["model"], exp_model, (st_id, act))
                if exp_cands is None:
                    self.assertNotIn("model_candidates", act, (st_id, act))
                else:
                    self.assertEqual(act["model_candidates"], exp_cands, (st_id, act))
                if st_id == "3.1":
                    delivery_ref, delivery_action_key = ref, act["key"]

            p_brief = subprocess.run(
                [sys.executable, "-m", "xxn_lite_loop.loop", "--config", str(cfg_path), "--store", str(store_path), "brief", "--action", delivery_action_key, "--json"],
                cwd=str(sched_dir), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(p_brief.returncode, 0, p_brief.stderr)
            self.assertNotIn("model_candidates", p_brief.stdout)
            self.assertNotIn("secret-delivery-1", p_brief.stdout)
            self.assertNotIn("交付首选说明", p_brief.stdout)
            forge.reload()
            brief_comments = [c["body"] for c in forge.get_issue(delivery_ref)["comments"] if "brief:3.1#1" in c["body"]]
            self.assertTrue(brief_comments)
            for token in ("model_candidates", "secret-delivery-1", "secret-delivery-2", "交付首选说明"):
                self.assertNotIn(token, brief_comments[-1])

            folded_d = fold_issue(forge.get_issue(delivery_ref), "alice")
            fix_act = _open_unit_action(folded_d, {"models": {"stage": [{"model": "s1"}], "delivery": [{"model": "d1"}]}}, "3.修-B1", 1, ["plan:v1"])
            self.assertIsNone(fix_act["model"])
            self.assertNotIn("model_candidates", fix_act)


class TestAstraB2UnifiedD1AndTrustedH6(unittest.TestCase):
    def test_check_d1_uses_available_snapshot_for_mainline_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            forge = FakeForge(Path(td) / "forge.json", default_author="alice")
            ref = _seed_completed_issue(forge, stopped=True, with_follow=True)
            folded = fold_issue(forge.get_issue(ref), "alice")

            # Trusted empty snapshot & trusted snapshot with ONLY follow running -> PASS
            self.assertEqual(check_d1_completion_conditions(folded, HostSessionSnapshot(trusted=True, sessions={})), [])
            follow_only = HostSessionSnapshot(
                trusted=True,
                sessions={f"{ref}:brief:跟进#1": {"state": "running"}},
            )
            self.assertEqual(check_d1_completion_conditions(folded, follow_only), [])

            untrusted = HostSessionSnapshot(trusted=False, sessions={}, error="H6 down")
            self.assertEqual(check_d1_completion_conditions(folded, untrusted), [])
            self.assertEqual(check_d1_completion_conditions(folded, None), [])

            # Mainline session still running on host -> rejected
            mainline_running = HostSessionSnapshot(
                trusted=True,
                sessions={f"{ref}:brief:3.1#1": {"state": "running"}},
            )
            errs_running = check_d1_completion_conditions(folded, mainline_running)
            self.assertTrue(any("主线会话" in e for e in errs_running), errs_running)

            cfg = {"owner": "alice", "repos": ["team/api"]}
            acts, _ = evaluate_issue(folded, cfg, host_sessions=None)
            self.assertEqual([(a["type"], a.get("result")) for a in acts], [("记收尾", "完成")])

            bad_snap = HostSessionSnapshot(
                trusted=True, sessions=None  # type: ignore[arg-type]
            )
            self.assertEqual(check_d1_completion_conditions(folded, bad_snap), [])

    def test_check_d1_rejects_git_unstopped_mainline_even_when_host_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            forge = FakeForge(Path(td) / "forge.json", default_author="alice")
            ref = _seed_completed_issue(forge, stopped=False, with_follow=False)
            folded = fold_issue(forge.get_issue(ref), "alice")
            errs = check_d1_completion_conditions(folded, HostSessionSnapshot(trusted=True, sessions={}))
            self.assertTrue(any("stopped" in e and "3.1#1" in e for e in errs), errs)

    def test_trusted_running_host_blocks_close_before_log_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            loop_home = root / "loop-home"
            sched_dir = loop_home / "roles" / "调度"
            partner_dir = loop_home / "roles" / "搭档"
            sched_dir.mkdir(parents=True)
            partner_dir.mkdir(parents=True)
            store_path = root / "forge.json"
            cfg_path = root / "config.json"
            cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["team/api"]}), encoding="utf-8")

            env = {
                **os.environ,
                "XXN_LOOP_HOME": str(loop_home),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
                "PYTHONDONTWRITEBYTECODE": "1",
            }

            def _cli(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, "-m", "xxn_lite_loop", "--store", str(store_path), "--config", str(cfg_path), *args],
                    cwd=str(cwd),
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                )

            forge = FakeForge(store_path, default_author="alice")
            ref = _seed_completed_issue(forge, stopped=True, with_follow=False)
            # Leave the write log empty and simulate a stopped session still running on the host.
            forge.set_session(f"{ref}:brief:3.1#1", state="running")

            pre_comments = len(forge.get_issue(ref)["comments"])
            wl_file = loop_home / "write-log.jsonl"
            pre_wl = wl_file.read_text(encoding="utf-8") if wl_file.exists() else ""

            # Host contradiction takes precedence over writing a reconciliation bell.
            res_sched_close = _cli(
                "close", "--issue", ref, "--result", "完成", "--reason", "宿主仍在运行且缺日志", cwd=sched_dir
            )
            self.assertEqual(res_sched_close.returncode, 1, res_sched_close.stdout + res_sched_close.stderr)
            forge.reload()
            self.assertEqual(len(forge.get_issue(ref)["comments"]), pre_comments)
            post_wl = wl_file.read_text(encoding="utf-8") if wl_file.exists() else ""
            self.assertEqual(post_wl, pre_wl)

            # R1 Note 4: `loop record close` with result=完成 also enforces unified D1 -> rc=1, ZERO writes!
            close_md = root / "close.md"
            close_md.write_text("---\nresult: 完成\nreason: 通用记账尝试绕过\nat_stage: ''\n---\n完成\n", encoding="utf-8")
            res_rec_close = _cli("record", "close", "--issue", ref, "--file", str(close_md), cwd=partner_dir)
            self.assertEqual(res_rec_close.returncode, 1, res_rec_close.stdout + res_rec_close.stderr)
            forge.reload()
            self.assertEqual(len(forge.get_issue(ref)["comments"]), pre_comments)

            # Post-close void of a pre-close completion receipt does not break engine lifecycle progression
            # (PR 3C will upgrade indep_checker `_d1(state, until)` historical slicing and switch V3-B2 to this exact check)
            forge.reload()
            forge.data["sessions"] = {}
            forge.save()
            # Sync write-log for seeded comments so `loop close` can legitimately commit
            from xxn_lite_loop.schema import parse_comment_record
            from xxn_lite_loop.write_log import JsonlWriteLogStore

            wl_store = JsonlWriteLogStore(wl_file)
            for c in forge.get_issue(ref)["comments"]:
                parsed = parse_comment_record(c)
                if isinstance(parsed, dict):
                    wl_store.append(ref, c, parsed)

            res_close_ok = _cli("close", "--issue", ref, "--result", "完成", "--reason", "正常完成", cwd=partner_dir)
            self.assertEqual(res_close_ok.returncode, 0, res_close_ok.stderr)

            forge.reload()
            folded_after_close = fold_issue(forge.get_issue(ref), "alice")
            # Void a pre-close D1 prerequisite (`confirm:自动:合并进基线:...`) after close
            confirm_key = f"confirm:自动:合并进基线:3.1#1:{pr_token('team/api#10')}:{'a' * 8}"
            confirm_cid = folded_after_close.comment_id_by_key[confirm_key]
            res_void = _cli(
                "void", "--issue", ref, "--comment", str(confirm_cid), "--reason", "收尾后经确认作废收尾前确认", cwd=partner_dir
            )
            self.assertEqual(res_void.returncode, 0, res_void.stderr)

            res_next_post = _cli("next", "--issue", ref, cwd=sched_dir)
            self.assertEqual(res_next_post.returncode, 0, res_next_post.stderr)
            post_data = json.loads(res_next_post.stdout)
            self.assertTrue(
                any(a.get("type") == "收尾步骤" and a.get("step") == "close_issue" for a in post_data["actions"]),
                post_data,
            )

            # R2 Blocker 2: Idempotent replay of an already-recorded `loop record close --key close:1` succeeds under H6 down
            forge.reload()
            forge.data["sessions"] = None
            forge.save()
            res_replay_close = _cli(
                "record", "close", "--issue", ref, "--key", "close:1", "--file", str(close_md), cwd=partner_dir
            )
            self.assertEqual(res_replay_close.returncode, 0, res_replay_close.stdout + res_replay_close.stderr)
            self.assertIn("\t已存在", res_replay_close.stdout)

    def test_legacy_host_unavailable_bell_does_not_block_completion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            forge = FakeForge(Path(td) / "forge.json", default_author="alice")
            ref = _seed_completed_issue(forge, stopped=True, with_follow=False)
            legacy_bell = {
                "v": 1, "kind": "bell", "key": f"bell:host-unavailable:{ref}", "by": "调度",
                "stage": "", "refs": [], "to": "搭档", "for": f"host-unavailable:{ref}",
                "at": "2026-12-06T00:00:10Z",
            }
            forge.add_comment(ref, render_record_comment("d1-unit", legacy_bell, "bell"), author="alice")
            folded = fold_issue(forge.get_issue(ref), "alice")
            acts, _ = evaluate_issue(folded, {"owner": "alice", "repos": ["team/api"]}, host_sessions=None)
            self.assertEqual([(a["type"], a.get("result")) for a in acts], [("记收尾", "完成")])



class TestOpusNote12ObsoletePrCleanup(unittest.TestCase):
    def test_bound_known_pr_narrows_scope_and_main_base_or_other_repo_never_closed(self) -> None:
        from xxn_lite_loop.pr_hydration import cleanup_obsolete_prs_for_unit

        with tempfile.TemporaryDirectory() as td:
            forge = FakeForge(Path(td) / "forge.json", default_author="alice")
            iss = forge.create_issue("team/api", "p12-unit", "body", "alice", ["loop"])
            ref = iss["ref"]
            base = default_baseline_branch(iss)

            records: list[dict[str, Any]] = [
                {
                    "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                    "version": 1, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": [], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "副仓交付", "task": "做", "done_when": ["C1"], "repo": "team/web"}],
                    "at": "2026-12-06T00:00:00Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                    "refs": [], "title": "t1", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#1/team+web",
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1", "at": "2026-12-06T00:00:01Z",
                },
                {
                    "v": 1, "kind": "confirm", "key": f"confirm:自动:合并进基线:3.1#1:{pr_token('team/web#10')}:{'a' * 8}",
                    "by": "偏好", "stage": "3.1", "attempt": 1, "refs": [], "topic": "合并进基线",
                    "decision": "同意", "pr": "team/web#10", "head": "a" * 40, "at": "2026-12-06T00:00:02Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2,
                    "refs": [], "title": "t2", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#2/team+web",
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1-r2", "at": "2026-12-06T00:00:03Z",
                },
            ]
            for rec in records:
                forge.add_comment(ref, render_record_comment("p12-unit", rec, rec["kind"]), author="alice")

            # Seed target PR team/web#10 + unrelated extra open PR on same branch (bound known_pr_id narrows!)
            # + same-number PR on main repo team/api#10 + unrelated PR targeting main branch
            forge.set_pr(
                ref, "3.1#1", pr_id="team/web#10", head="a" * 40, repo="team/web",
                branch="loopwork/team+api-1-3.1", base_branch=base,
            )
            forge.add_repo_pr(
                "team/web", pr_id="team/web#11", head="b" * 40,
                head_branch="loopwork/team+api-1-3.1", base_branch=base, state="open",
            )
            forge.add_repo_pr(
                "team/api", pr_id="team/api#10", head="c" * 40,
                head_branch="loopwork/team+api-1-3.1", base_branch=base, state="open",
            )
            forge.add_repo_pr(
                "team/web", pr_id="team/web#12", head="d" * 40,
                head_branch="loopwork/team+api-1-3.1-r2", base_branch="main", state="open",
            )

            fresh = forge.get_issue(ref)
            folded = fold_issue(fresh, "alice")
            closed, warns = cleanup_obsolete_prs_for_unit(
                forge, fresh, folded, "3.1",
                current_attempt=3, current_branch="loopwork/team+api-1-3.1-r3", reason="test",
            )
            self.assertEqual(warns, [], warns)
            self.assertEqual([c["pr"] for c in closed], ["team/web#10"])
            forge.reload()
            self.assertEqual(forge.get_pr(ref, "3.1#1", repo="team/web", pr_id="team/web#10")["state"], "closed")
            self.assertEqual(forge.get_pr(ref, "3.1#1", repo="team/web", pr_id="team/web#11")["state"], "open")
            self.assertEqual(forge.get_pr(ref, "3.1#1", repo="team/api", pr_id="team/api#10")["state"], "open")
            self.assertEqual(forge.get_pr(ref, "3.1#2", repo="team/web", pr_id="team/web#12")["state"], "open")

    def test_sync_cleanup_after_redo_then_normal_rework_preserves_active_lineage_pr(self) -> None:
        from xxn_lite_loop.pr_hydration import cleanup_obsolete_prs_for_issue

        with tempfile.TemporaryDirectory() as td:
            forge = FakeForge(Path(td) / "forge.json", default_author="alice")
            iss = forge.create_issue("team/api", "p12-sync", "body", "alice", ["loop"])
            ref = iss["ref"]
            base = default_baseline_branch(iss)

            records: list[dict[str, Any]] = [
                {
                    "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                    "version": 1, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": [], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"]}],
                    "at": "2026-12-06T00:00:00Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                    "refs": [], "title": "t1", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#1/team+api",
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1", "at": "2026-12-06T00:00:01Z",
                },
                {
                    "v": 1, "kind": "plan", "key": "plan:v2", "by": "搭档", "stage": "", "refs": [],
                    "version": 2, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": ["3.1"], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"]}],
                    "at": "2026-12-06T00:00:02Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2,
                    "refs": ["plan:v2"], "title": "t2", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#2/team+api",
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1-r2", "at": "2026-12-06T00:00:03Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#3", "by": "调度", "stage": "3.1", "attempt": 3,
                    "refs": [], "title": "t3", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#3/team+api",
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1-r2", "at": "2026-12-06T00:00:04Z",
                },
            ]
            for rec in records:
                forge.add_comment(ref, render_record_comment("p12-sync", rec, rec["kind"]), author="alice")

            forge.set_pr(ref, "3.1#1", pr_id="team/api#1", head="1" * 40, repo="team/api", branch="loopwork/team+api-1-3.1", base_branch=base)
            forge.set_pr(ref, "3.1#2", pr_id="team/api#2", head="2" * 40, repo="team/api", branch="loopwork/team+api-1-3.1-r2", base_branch=base)
            forge.carry_over_pr(ref, "3.1#2", "3.1#3")

            fresh = forge.get_issue(ref)
            folded = fold_issue(fresh, "alice")
            closed, warns = cleanup_obsolete_prs_for_issue(forge, fresh, folded)
            self.assertEqual(warns, [])
            self.assertEqual([c["pr"] for c in closed], ["team/api#1"])
            forge.reload()
            self.assertEqual(forge.get_pr(ref, "3.1#1")["state"], "closed")
            self.assertEqual(forge.get_pr(ref, "3.1#2")["state"], "open")
            self.assertEqual(forge.get_pr(ref, "3.1#3")["state"], "open")

    def test_external_adapter_missing_base_branch_is_never_closed_blindly(self) -> None:
        from xxn_lite_loop.pr_hydration import cleanup_obsolete_prs_for_unit

        class _NoBaseForge:
            self_hydrated_prs = False

            def __init__(self) -> None:
                self.close_calls = 0

            def get_pr(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
                return {"pr": "team/api#99", "repo": "team/api", "state": "open", "merged": False, "base_branch": ""}

            def close_pr(self, *args: Any, **kwargs: Any) -> Any:
                self.close_calls += 1
                raise AssertionError("must not close PR with unknown base_branch on real adapter")

        with tempfile.TemporaryDirectory() as td:
            forge = FakeForge(Path(td) / "forge.json", default_author="alice")
            iss = forge.create_issue("team/api", "p12-ext", "body", "alice", ["loop"])
            ref = iss["ref"]
            forge.add_comment(
                ref,
                render_record_comment(
                    "p12-ext",
                    {
                        "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                        "refs": [], "title": "t1", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#1/team+api",
                        "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1", "at": "2026-12-06T00:00:01Z",
                    },
                    "brief",
                ),
                author="alice",
            )
            fresh = forge.get_issue(ref)
            folded = fold_issue(fresh, "alice")
            ext = _NoBaseForge()
            closed, warns = cleanup_obsolete_prs_for_unit(
                ext, fresh, folded, "3.1", current_attempt=2, current_branch="loopwork/team+api-1-3.1-r2", reason="test"
            )
            self.assertEqual(closed, [])
            self.assertEqual(warns, [])
            self.assertEqual(ext.close_calls, 0)

    def test_r1_b1_brief_cleanup_get_issue_timeout_still_returns_rc0_with_warning(self) -> None:
        from xxn_lite_loop.commands_session import cmd_brief
        from xxn_lite_loop.forge import ForgeNetworkError
        import argparse, io
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            loop_home = root / "loop-home"
            sched_dir = loop_home / "roles" / "调度"
            sched_dir.mkdir(parents=True)
            forge = FakeForge(root / "forge.json", default_author="alice")
            iss = forge.create_issue("team/api", "p12-b1", "body", "alice", ["loop"])
            ref = iss["ref"]
            base = default_baseline_branch(iss)

            from xxn_lite_loop.write_log import JsonlWriteLogStore
            wl_p12 = JsonlWriteLogStore(path=loop_home / "write-log.jsonl")
            for rec in (
                {
                    "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                    "owner": "alice", "source": "用户", "repos": ["team/api"],
                    "brought": {"需求说明": "body", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                    "at": "2026-12-05T23:59:59Z",
                },
                {
                    "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                    "version": 1, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": [], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"]}],
                    "at": "2026-12-06T00:00:00Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                    "refs": [], "title": "t1", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#1/team+api",
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1", "at": "2026-12-06T00:00:01Z",
                },
                {
                    "v": 1, "kind": "plan", "key": "plan:v2", "by": "搭档", "stage": "", "refs": [],
                    "version": 2, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": ["3.1"], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"]}],
                    "at": "2026-12-06T00:00:02Z",
                },
            ):
                c_seeded = forge.add_comment(ref, render_record_comment("p12-b1", rec, rec["kind"]), author="alice")
                wl_p12.append(ref, c_seeded, rec)
            forge.set_pr(ref, "3.1#1", pr_id="team/api#10", head="1" * 40, repo="team/api", branch="loopwork/team+api-1-3.1", base_branch=base)

            orig_get_issue = forge.get_issue
            state = {"fail_after_brief": False}

            def _wrapped_get_issue(issue_ref: str) -> dict[str, Any]:
                if state["fail_after_brief"]:
                    raise ForgeNetworkError("simulated post-brief get_issue timeout", sent=None)
                return orig_get_issue(issue_ref)

            orig_add_comment = forge.add_comment

            def _wrapped_add_comment(*args: Any, **kwargs: Any) -> dict[str, Any]:
                c = orig_add_comment(*args, **kwargs)
                if "brief:3.1#2" in str(c.get("body", "")):
                    state["fail_after_brief"] = True
                return c

            forge.get_issue = _wrapped_get_issue  # type: ignore[method-assign]
            forge.add_comment = _wrapped_add_comment  # type: ignore[method-assign]

            old_cwd = os.getcwd()
            old_home = os.environ.get("XXN_LOOP_HOME")
            stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
            try:
                os.environ["XXN_LOOP_HOME"] = str(loop_home)
                os.chdir(sched_dir)
                ns = argparse.Namespace(
                    action=None, issue=ref, stage="3.1", attempt=2, session="阶段",
                    key=None, refs="plan:v2", title=None, workdir=None,
                )
                with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
                    rc = cmd_brief(ns, forge, {"owner": "alice", "repos": ["team/api"]})
            finally:
                os.chdir(old_cwd)
                if old_home is None:
                    os.environ.pop("XXN_LOOP_HOME", None)
                else:
                    os.environ["XXN_LOOP_HOME"] = old_home

            self.assertEqual(rc, 0, stderr_buf.getvalue())
            payload = json.loads(stdout_buf.getvalue())
            self.assertEqual(payload["key"], "brief:3.1#2")
            warns = payload.get("obsolete_pr_close_warnings") or []
            self.assertEqual(len(warns), 1, payload)
            self.assertEqual(warns[0]["stage"], "lookup")
            self.assertEqual(warns[0]["issue"], ref)
            self.assertIn("--cleanup-obsolete-prs", warns[0]["recovery"])
            self.assertIn("WARNING:", stderr_buf.getvalue())

    def test_r1_b2_repo_change_across_plan_versions_closes_old_repo_pr(self) -> None:
        from xxn_lite_loop.pr_hydration import cleanup_obsolete_prs_for_issue

        with tempfile.TemporaryDirectory() as td:
            forge = FakeForge(Path(td) / "forge.json", default_author="alice")
            iss = forge.create_issue("team/api", "p12-b2-repo-change", "body", "alice", ["loop"])
            ref = iss["ref"]
            base = default_baseline_branch(iss)

            for rec in (
                {
                    "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                    "version": 1, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": [], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"], "repo": "team/backend"}],
                    "at": "2026-12-06T00:00:00Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                    "refs": [], "title": "t1", "session": "阶段",
                    "workdir": {"team/backend": "~/.xxn-loop/work/team+api-1/3.1#1/team+backend", "team/web": "~/.xxn-loop/work/team+api-1/3.1#1/team+web"},
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1", "at": "2026-12-06T00:00:01Z",
                },
                {
                    "v": 1, "kind": "plan", "key": "plan:v2", "by": "搭档", "stage": "", "refs": [],
                    "version": 2, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": ["3.1"], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"], "repo": "team/web"}],
                    "at": "2026-12-06T00:00:02Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2,
                    "refs": ["plan:v2"], "title": "t2", "session": "阶段",
                    "workdir": {"team/backend": "~/.xxn-loop/work/team+api-1/3.1#2/team+backend", "team/web": "~/.xxn-loop/work/team+api-1/3.1#2/team+web"},
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1-r2", "at": "2026-12-06T00:00:03Z",
                },
            ):
                forge.add_comment(ref, render_record_comment("p12-b2-repo-change", rec, rec["kind"]), author="alice")

            forge.add_repo_pr(
                "team/backend", pr_id="team/backend#77", head="7" * 40,
                head_branch="loopwork/team+api-1-3.1", base_branch=base, state="open",
                body=f"Loop: {ref}",
            )
            fresh = forge.get_issue(ref)
            folded = fold_issue(fresh, "alice")
            closed, warns = cleanup_obsolete_prs_for_issue(forge, fresh, folded)
            self.assertEqual(warns, [], warns)
            self.assertEqual([(c["issue"], c["repo"], c["pr"]) for c in closed], [(ref, "team/backend", "team/backend#77")])
            forge.reload()
            self.assertEqual(forge.get_pr(ref, "3.1#1", repo="team/backend", pr_id="team/backend#77")["state"], "closed")

            # Case B (R2 B2): plan v1 omits stage repo (defaults to main repo team/api), plan v2 switches to team/web + redo
            iss2 = forge.create_issue("team/api", "p12-b2-omitted-repo", "body", "alice", ["loop"])
            ref2 = iss2["ref"]
            base2 = default_baseline_branch(iss2)
            for rec in (
                {
                    "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                    "version": 1, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": [], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"]}],
                    "at": "2026-12-06T00:00:00Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                    "refs": [], "title": "t1", "session": "阶段",
                    "workdir": {"team/api": "~/.xxn-loop/work/team+api-2/3.1#1/team+api", "team/web": "~/.xxn-loop/work/team+api-2/3.1#1/team+web"},
                    "done_when": ["C1"], "branch": "loopwork/team+api-2-3.1", "at": "2026-12-06T00:00:01Z",
                },
                {
                    "v": 1, "kind": "plan", "key": "plan:v2", "by": "搭档", "stage": "", "refs": [],
                    "version": 2, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": ["3.1"], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"], "repo": "team/web"}],
                    "at": "2026-12-06T00:00:02Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2,
                    "refs": ["plan:v2"], "title": "t2", "session": "阶段",
                    "workdir": {"team/api": "~/.xxn-loop/work/team+api-2/3.1#2/team+api", "team/web": "~/.xxn-loop/work/team+api-2/3.1#2/team+web"},
                    "done_when": ["C1"], "branch": "loopwork/team+api-2-3.1-r2", "at": "2026-12-06T00:00:03Z",
                },
            ):
                forge.add_comment(ref2, render_record_comment("p12-b2-omitted-repo", rec, rec["kind"]), author="alice")
            forge.add_repo_pr(
                "team/api", pr_id="team/api#78", head="8" * 40,
                head_branch="loopwork/team+api-2-3.1", base_branch=base2, state="open",
                body=f"Loop: {ref2}",
            )
            fresh2 = forge.get_issue(ref2)
            folded2 = fold_issue(fresh2, "alice")
            closed2, warns2 = cleanup_obsolete_prs_for_issue(forge, fresh2, folded2)
            self.assertEqual(warns2, [], warns2)
            self.assertEqual([(c["issue"], c["repo"], c["pr"]) for c in closed2], [(ref2, "team/api", "team/api#78")])
            forge.reload()
            self.assertEqual(forge.get_pr(ref2, "3.1#1", repo="team/api", pr_id="team/api#78")["state"], "closed")

    def test_r1_b3_guard_and_r1_b4_finished_issue_explicit_cleanup(self) -> None:
        from xxn_lite_loop.guard import evaluate_guard_command

        # R1 B3: loop guard blocks partner on --cleanup-obsolete-prs and allows scheduler
        ok_partner, reason_partner, _ = evaluate_guard_command(
            "loop sync --issue team/api#1 --cleanup-obsolete-prs", role="搭档"
        )
        self.assertFalse(ok_partner)
        self.assertIn("cleanup-obsolete-prs", reason_partner)
        ok_partner_normal, _, _ = evaluate_guard_command("loop sync --issue team/api#1", role="搭档")
        self.assertTrue(ok_partner_normal)
        ok_sched, _, _ = evaluate_guard_command(
            "loop sync --issue team/api#1 --cleanup-obsolete-prs", role="调度"
        )
        self.assertTrue(ok_sched)

        # R1 B4: Finished (`loop:已结束`) issue owned by owner still cleans up via explicit --issue --cleanup-obsolete-prs,
        # while an issue assigned to another user is strictly skipped.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            loop_home = root / "loop-home"
            sched_dir = loop_home / "roles" / "调度"
            sched_dir.mkdir(parents=True)
            store_path = root / "forge.json"
            cfg_path = root / "config.json"
            cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["team/api"]}), encoding="utf-8")

            forge = FakeForge(store_path, default_author="alice")
            iss_done = forge.create_issue("team/api", "p12-done", "body", "alice", ["loop", "loop:已结束"])
            ref_done = iss_done["ref"]
            base_done = default_baseline_branch(iss_done)
            for rec in (
                {
                    "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                    "owner": "alice", "source": "用户", "repos": ["team/api"],
                    "brought": {"需求说明": "body", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                    "at": "2026-12-05T23:59:59Z",
                },
                {
                    "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                    "version": 1, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": [], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"]}],
                    "at": "2026-12-06T00:00:00Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                    "refs": [], "title": "t1", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#1/team+api",
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1", "at": "2026-12-06T00:00:01Z",
                },
                {
                    "v": 1, "kind": "plan", "key": "plan:v2", "by": "搭档", "stage": "", "refs": [],
                    "version": 2, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": ["3.1"], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"]}],
                    "at": "2026-12-06T00:00:02Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2,
                    "refs": ["plan:v2"], "title": "t2", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#2/team+api",
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1-r2", "at": "2026-12-06T00:00:03Z",
                },
            ):
                forge.add_comment(ref_done, render_record_comment("p12-done", rec, rec["kind"]), author="alice")
            forge.set_pr(
                ref_done, "3.1#1", pr_id="team/api#88", head="8" * 40,
                repo="team/api", branch="loopwork/team+api-1-3.1", base_branch=base_done,
            )

            # Another owner's finished issue must remain untouched
            iss_other = forge.create_issue("team/api", "p12-other", "body", "bob", ["loop", "loop:已结束"])
            ref_other = iss_other["ref"]
            forge.set_pr(
                ref_other, "3.1#1", pr_id="team/api#89", head="9" * 40,
                repo="team/api", branch="loopwork/team+api-2-3.1", base_branch=default_baseline_branch(iss_other),
            )

            env = {
                **os.environ,
                "XXN_LOOP_HOME": str(loop_home),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            proc = subprocess.run(
                [
                    sys.executable, "-m", "xxn_lite_loop",
                    "--store", str(store_path), "--config", str(cfg_path),
                    "sync", "--issue", ref_done, "--cleanup-obsolete-prs",
                ],
                cwd=str(sched_dir), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["synced"], [ref_done])
            self.assertEqual([c["pr"] for c in out["closed_obsolete_prs"]], ["team/api#88"])
            forge.reload()
            self.assertEqual(forge.get_pr(ref_done, "3.1#1")["state"], "closed")

            proc_other = subprocess.run(
                [
                    sys.executable, "-m", "xxn_lite_loop",
                    "--store", str(store_path), "--config", str(cfg_path),
                    "sync", "--issue", ref_other, "--cleanup-obsolete-prs",
                ],
                cwd=str(sched_dir), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(proc_other.returncode, 0, proc_other.stderr)
            self.assertEqual(json.loads(proc_other.stdout)["synced"], [])
            forge.reload()
            self.assertEqual(forge.get_pr(ref_other, "3.1#1")["state"], "open")


class TestRunScenariosObservationHardening(unittest.TestCase):
    def test_snapshot_prs_captures_repo_standalone_extra_prs(self) -> None:
        from gate.scenarios.run_scenarios import _snapshot_prs

        with tempfile.TemporaryDirectory() as td:
            store_path = Path(td) / "forge.json"
            forge = FakeForge(store_path, default_author="alice")
            iss = forge.create_issue("team/api", "demo", "body", "alice", ["loop"])
            base = default_baseline_branch(iss)
            forge.add_repo_pr(
                "team/api",
                pr_id="team/api#77",
                head="7" * 40,
                head_branch="loopwork/team+api-1-3.1",
                base_branch=base,
                state="open",
            )
            snap = _snapshot_prs(store_path)
            self.assertIn(iss["ref"], snap)
            self.assertEqual(snap[iss["ref"]], {})
            repo_prs = snap.get("__repo_prs__", {}).get("team/api", [])
            self.assertEqual([p["pr"] for p in repo_prs], ["team/api#77"])

    def test_diff_write_log_detects_deletions_modifications_and_snapshot_tolerates_half_utf8(self) -> None:
        from gate.checker.indep_checker import CheckerViolation, check_after_write
        from gate.scenarios.run_scenarios import _diff_write_log, _snapshot_write_log

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "loop-home"
            partner_dir = home / "roles" / "搭档"
            partner_dir.mkdir(parents=True)
            forge = FakeForge(Path(td) / "forge.json", default_author="alice")
            iss = forge.create_issue("team/api", "demo", "body", "alice", ["loop"])

            e1 = {"issue": iss["ref"], "comment_id": 1, "kind": "intake", "key": "intake", "digest": "a" * 64}
            e2 = {"issue": iss["ref"], "comment_id": 2, "kind": "run", "key": "run:1", "digest": "b" * 64}
            log_file = home / "write-log.jsonl"
            good_bytes = (
                json.dumps(e1, ensure_ascii=False) + "\n" + json.dumps(e2, ensure_ascii=False) + "\n"
            ).encode("utf-8")

            # 1) Truncated half multi-byte UTF-8 Chinese character at EOF must not raise UnicodeDecodeError
            half_utf8 = '{"issue":"team/api#1","comment_id":3,"kind":"开'.encode("utf-8")[:-1]
            log_file.write_bytes(good_bytes + half_utf8)
            snap = _snapshot_write_log(str(home))
            self.assertEqual(snap, [e1, e2])

            # 2) Deleting or modifying an existing log entry produces non-empty delta and fails rc=1 zero-write check
            log_file.write_bytes((json.dumps(e1, ensure_ascii=False) + "\n").encode("utf-8"))
            post_deleted = _snapshot_write_log(str(home))
            del_delta = _diff_write_log(snap, post_deleted)
            self.assertTrue(del_delta)
            with self.assertRaises(CheckerViolation) as caught_del:
                check_after_write(
                    forge.data,
                    str(home),
                    "alice",
                    ["loop", "record", "run", "--issue", iss["ref"]],
                    str(partner_dir),
                    {"rc": 1, "written_records": [], "body_changed": False, "body_changed_issues": [], "log_delta": del_delta},
                    "test-del",
                )
            self.assertEqual(caught_del.exception.code, "I5")

            e2_mod = dict(e2, digest="c" * 64)
            mod_delta = _diff_write_log(snap, [e1, e2_mod])
            self.assertTrue(mod_delta)
            with self.assertRaises(CheckerViolation) as caught_mod:
                check_after_write(
                    forge.data,
                    str(home),
                    "alice",
                    ["loop", "record", "run", "--issue", iss["ref"]],
                    str(partner_dir),
                    {"rc": 1, "written_records": [], "body_changed": False, "body_changed_issues": [], "log_delta": mod_delta},
                    "test-mod",
                )
            self.assertEqual(caught_mod.exception.code, "I5")


if __name__ == "__main__":
    unittest.main()
