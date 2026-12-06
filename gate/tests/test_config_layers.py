"""Unit and CLI integration tests for 5.7 config schema, 5-tier layering, runtime wiring, and `loop config`."""

from __future__ import annotations

import ast
import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Sequence
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
TESTS_DIR = Path(__file__).resolve().parent
for _p in (str(SRC_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from test_forge_github import MockGitHubServer, _proc  # noqa: E402
from xxn_lite_loop import doctor as doctor_mod  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.config_layers import (  # noqa: E402
    GENERIC_RULE_ISOLATION_GUIDANCE,
    HINTS_ADVISORY_NOTICE,
    apply_plan_defaults,
    format_config_check_text,
    format_config_plan_defaults_text,
    format_config_show_text,
    resolve_layered_config,
)
from xxn_lite_loop.config_schema import (  # noqa: E402
    DEFAULT_CONFIRM,
    DEFAULT_GATES,
    MODEL_ROLE_KEYS,
    UNCLOSABLE_BASELINES,
    ConcurrencyPreferences,
    EffectivePreferences,
    FollowPreferences,
    PatrolPreferences,
    parse_preferences_yaml,
    validate_asset_rel_paths,
    validate_loop_home_layout,
    validate_work_hours,
)
from xxn_lite_loop.design_validate import ValidationError, check_no_host_call_table  # noqa: E402
from xxn_lite_loop.doctor import format_doctor_text, run_doctor  # noqa: E402
from xxn_lite_loop.forge_factory import build_cli_runtime  # noqa: E402
from xxn_lite_loop.guard import evaluate_guard_command  # noqa: E402
from xxn_lite_loop.schema import parse_comment_record  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402

ALL_ROLES: tuple[str, ...] = ("搭档", "调度", "阶段", "修复", "复盘", "裁决", "跟进", "巡检")

# Encoded host brand tokens (Decision #18 hygiene check without embedding literal names).
_FORBIDDEN_BRAND_TOKENS_B64: tuple[str, ...] = (
    "Y2xhdWRl",
    "Y29kZXg=",
    "YW50aWdyYXZpdHk=",
    "dDNf",
    "dDMgY29kZQ==",
    "Y3Vyc29y",
    "d2luZHN1cmY=",
    "b3BlbmNsYXc=",
    "cHN0YWNr",
)


def _all_tools_ok(name: str) -> str | None:
    return f"/usr/bin/{name}"


class TestConfigSchemaValidation(unittest.TestCase):
    def test_defaults_and_unclosable_baselines(self) -> None:
        eff = EffectivePreferences()
        self.assertEqual(eff.confirm, DEFAULT_CONFIRM)
        self.assertEqual(eff.confirm["合并进基线"], "关")
        self.assertEqual(eff.confirm["合并主分支"], "开")
        self.assertEqual(eff.gates, DEFAULT_GATES)
        self.assertEqual(eff.gates["进入需求规划"], "自动")
        self.assertEqual(eff.gates["进入阶段交付"], "停")
        self.assertTrue(eff.retro)
        self.assertFalse(eff.prod_verify)
        self.assertIsNone(eff.review_limit)
        self.assertEqual(eff.concurrency, ConcurrencyPreferences(None, None))
        self.assertEqual(eff.patrol, PatrolPreferences(120, 70, 60, 60, 15, 24))
        self.assertEqual(eff.follow, FollowPreferences(15, "09:00-20:00", True, ()))
        self.assertEqual(set(eff.models.keys()), set(MODEL_ROLE_KEYS))
        self.assertTrue(all(v is None for v in eff.models.values()))
        self.assertEqual(len(UNCLOSABLE_BASELINES), 5)

        as_dict = eff.to_dict()
        self.assertEqual(as_dict["follow"]["readonly_probe_hints"], [])
        self.assertEqual(as_dict["patrol"]["grace_seconds"], 120)

    def test_hard_block_merge_main_branch_confirm_off(self) -> None:
        with self.assertRaises(ValidationError) as ctx:
            parse_preferences_yaml("confirm:\n  合并主分支: 关\n", scope="personal")
        self.assertIn("合并主分支", str(ctx.exception))

        with self.assertRaises(ValidationError):
            parse_preferences_yaml("confirm:\n  合并主分支: 关\n", scope="repo")

    def test_repo_scope_rejects_concurrency_and_models(self) -> None:
        with self.assertRaises(ValidationError) as ctx_c:
            parse_preferences_yaml("concurrency:\n  max_mainline_sessions: 2\n", scope="repo")
        self.assertIn("concurrency", str(ctx_c.exception))

        with self.assertRaises(ValidationError) as ctx_m:
            parse_preferences_yaml("models:\n  stage: model-a\n", scope="repo")
        self.assertIn("models", str(ctx_m.exception))

        # Personal scope accepts both and normalizes blank model strings to None.
        parsed = parse_preferences_yaml(
            "concurrency:\n"
            "  max_mainline_sessions: 3\n"
            "  max_follow_sessions: null\n"
            "models:\n"
            "  stage: '  fast-model  '\n"
            "  fix: '   '\n"
            "  patrol: ''\n"
            "  scheduler: null\n",
            scope="personal",
        )
        self.assertEqual(parsed["concurrency"], {"max_mainline_sessions": 3, "max_follow_sessions": None})
        self.assertEqual(
            parsed["models"],
            {"stage": "fast-model", "fix": None, "patrol": None, "scheduler": None},
        )

    def test_unknown_keys_and_fake_baseline_bypass_keys_fail_closed(self) -> None:
        bad_docs = (
            "skip_test_expectations: true\n",
            "allow_direct_git: true\n",
            "skip_ledger_before_action: true\n",
            "disable_receipt_verification: true\n",
            "skip_design_reconfirm: true\n",
            "confirm:\n  伪造节点: 关\n",
            "gates:\n  进入复盘: 自动\n",
            "models:\n  unknown_role: m1\n",
            "concurrency:\n  max_all: 2\n",
            "patrol:\n  unknown_field: 10\n",
            "follow:\n  allow_write: true\n",
        )
        for doc in bad_docs:
            with self.subTest(doc=doc):
                with self.assertRaises(ValidationError):
                    parse_preferences_yaml(doc, scope="personal")

    def test_duplicate_yaml_keys_rejected(self) -> None:
        for dup in (
            "retro: true\nretro: false\n",
            "patrol:\n  grace_seconds: 0\n  grace_seconds: 10\n",
            "confirm: {承接: 开, 承接: 关}\n",
        ):
            with self.subTest(dup=dup):
                with self.assertRaises(ValidationError):
                    parse_preferences_yaml(dup, scope="personal")

    def test_patrol_and_follow_bounds_and_work_hours(self) -> None:
        ok_patrol = parse_preferences_yaml(
            "patrol:\n"
            "  grace_seconds: 0\n"
            "  context_pct: 100\n"
            "  max_turns: 1\n"
            "  stale_minutes: 1\n"
            "  bell_reminder_minutes: 1\n"
            "  user_wait_reminder_hours: 1\n"
            "follow:\n"
            "  poll_interval_minutes: 5\n"
            "  work_hours: '00:00-23:59'\n"
            "  workdays_only: false\n"
            "  readonly_probe_hints:\n"
            "    - '  kubectl get pods  '\n",
            scope="personal",
        )
        self.assertEqual(ok_patrol["patrol"]["grace_seconds"], 0)
        self.assertEqual(ok_patrol["follow"]["work_hours"], "00:00-23:59")
        self.assertEqual(ok_patrol["follow"]["readonly_probe_hints"], ("kubectl get pods",))

        bad_patrol_docs = (
            "patrol:\n  grace_seconds: -1\n",
            "patrol:\n  grace_seconds: true\n",
            "patrol:\n  grace_seconds: false\n",
            "patrol:\n  context_pct: 0\n",
            "patrol:\n  context_pct: 101\n",
            "patrol:\n  max_turns: 0\n",
            "patrol:\n  stale_minutes: 0\n",
            "patrol:\n  bell_reminder_minutes: 0\n",
            "patrol:\n  user_wait_reminder_hours: 0\n",
            "review_limit: 0\n",
            "review_limit: true\n",
            "retro: 'yes'\n",
            "prod_verify: 1\n",
            "models:\n  stage: 123\n",
            "follow:\n  poll_interval_minutes: 0\n",
            "follow:\n  workdays_only: 'true'\n",
            "follow:\n  readonly_probe_hints:\n    - '   '\n",
        )
        for doc in bad_patrol_docs:
            with self.subTest(bad_doc=doc):
                with self.assertRaises(ValidationError):
                    parse_preferences_yaml(doc, scope="personal")

        self.assertEqual(validate_work_hours("09:00-20:00"), "09:00-20:00")
        for bad_wh in ("20:00-09:00", "09:00-09:00", "24:00-23:59", "09:60-20:00", "9:00-20:00", "09:00-20:00 "):
            with self.subTest(bad_wh=bad_wh):
                with self.assertRaises(ValidationError):
                    validate_work_hours(bad_wh)


class TestDualPlatformLayoutValidation(unittest.TestCase):
    def test_validate_asset_rel_paths_catches_all_reserved_names_and_chars(self) -> None:
        self.assertEqual(
            validate_asset_rel_paths(
                ["preferences.yaml", "hints.md", "methods/通用.md", "templates/design.md", "handoff/notes-1.md"]
            ),
            [],
        )
        bad_paths = [
            "methods/NUL.md",
            "templates/CON.txt",
            "handoff/com1.yaml",
            "methods/lpt9.yaml",
            "methods/PRN",
            "methods/AUX.md",
            "methods/bad:name.md",
            "templates/bad?name.md",
            'templates/bad"name.md',
            "handoff/bad<name>.md",
            "handoff/bad|name.md",
            "handoff/bad*name.md",
            "methods/trailing-space ",
            "methods/trailing-dot.",
            "methods/ctrl\x01char.md",
            "methods/../escape.md",
            "",
        ]
        for p in bad_paths:
            with self.subTest(path=p):
                errs = validate_asset_rel_paths([p])
                self.assertTrue(errs, f"expected violation for {p!r}")

    def test_validate_loop_home_layout_readonly_nonexistent_clean_dirty_and_skips_runtime_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "does-not-exist"
            self.assertEqual(validate_loop_home_layout(missing), [])
            self.assertFalse(missing.exists())

            if os.name != "nt":
                self.assertEqual(validate_loop_home_layout(r"C:\Users\demo\.xxn-loop"), [])

            home = root / "loop-home"
            (home / "methods").mkdir(parents=True)
            (home / "templates").mkdir(parents=True)
            (home / "handoff").mkdir(parents=True)
            (home / "work" / "bad-ignored").mkdir(parents=True)
            (home / "locks").mkdir(parents=True)
            (home / "state").mkdir(parents=True)
            (home / ".git").mkdir(parents=True)
            (home / "preferences.yaml").write_text("retro: true\n", encoding="utf-8")
            (home / "methods" / "通用.md").write_text("ok\n", encoding="utf-8")
            (home / "templates" / "design.md").write_text("ok\n", encoding="utf-8")
            # Runtime directories must NOT be traversed even if they contain Windows device names on POSIX.
            if os.name != "nt":
                (home / "work" / "bad-ignored" / "NUL.md").write_text("runtime\n", encoding="utf-8")
                (home / "state" / "CON.txt").write_text("runtime\n", encoding="utf-8")
            self.assertEqual(validate_loop_home_layout(home), [])

            if os.name != "nt":
                (home / "methods" / "NUL.md").write_text("bad\n", encoding="utf-8")
                (home / "templates" / "com1.yaml").write_text("bad\n", encoding="utf-8")
                (home / "handoff" / "trailing.").write_text("bad\n", encoding="utf-8")
                errs = validate_loop_home_layout(home)
                self.assertEqual(len(errs), 3, errs)
                joined = "\n".join(errs)
                self.assertIn("NUL.md", joined)
                self.assertIn("com1.yaml", joined)
                self.assertIn("trailing.", joined)


class TestFiveTierPriorityAndConflicts(unittest.TestCase):
    def test_five_tiers_order_conflicts_and_explicit_empty_non_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            repo = root / "biz-repo"
            (repo / ".xxn-loop").mkdir(parents=True)
            home.mkdir(parents=True)

            # Tier 2: auto-discovered legacy `<loop_home>/.loop-config.json`
            (home / ".loop-config.json").write_text(
                json.dumps(
                    {
                        "owner": "alice",
                        "repos": ["team/api"],
                        "models": {"stage": "legacy-stage", "fix": "legacy-fix"},
                        "max_mainline_sessions": 5,
                        "patrol_grace_seconds": 300,
                        "retro": False,
                    }
                ),
                encoding="utf-8",
            )

            # Tier 3: personal `<loop_home>/preferences.yaml` beats Tier 2
            (home / "preferences.yaml").write_text(
                "gates:\n"
                "  进入阶段交付: 停\n"
                "  进入环境验证: 自动\n"
                "confirm:\n"
                "  合并进基线: 开\n"
                "retro: true\n"
                "review_limit: 2\n"
                "concurrency:\n"
                "  max_mainline_sessions: 2\n"
                "models:\n"
                "  stage: personal-stage\n"
                "patrol:\n"
                "  grace_seconds: 90\n"
                "  max_turns: 40\n"
                "follow:\n"
                "  work_hours: '08:30-19:30'\n"
                "  workdays_only: true\n",
                encoding="utf-8",
            )

            # Tier 4: repo `<repo>/.xxn-loop/preferences.yaml` beats Tier 3 and records conflicts
            (repo / ".xxn-loop" / "preferences.yaml").write_text(
                "gates:\n"
                "  进入阶段交付: 自动\n"
                "confirm:\n"
                "  合并进基线: 关\n"
                "review_limit: 4\n"
                "patrol:\n"
                "  grace_seconds: 45\n"
                "follow:\n"
                "  work_hours: '09:00-18:00'\n",
                encoding="utf-8",
            )

            # Without explicit `--config`: Tier 1 < Tier 2 < Tier 3 < Tier 4
            res_auto = resolve_layered_config(loop_home=home, repo_dir=repo)
            self.assertTrue(res_auto.sources["legacy_auto_json"]["applied"])
            self.assertTrue(res_auto.has_personal_preferences)
            self.assertTrue(res_auto.has_repo_preferences)
            # Legacy fix survives where personal didn't override; personal stage overrides legacy stage.
            self.assertEqual(res_auto.effective.models["stage"], "personal-stage")
            self.assertEqual(res_auto.effective.models["fix"], "legacy-fix")
            self.assertEqual(res_auto.effective.concurrency.max_mainline_sessions, 2)
            # Personal beats legacy retro=False.
            self.assertTrue(res_auto.effective.retro)
            # Repo beats personal on overlapping keys, while personal-only keys stay intact.
            self.assertEqual(res_auto.effective.gates["进入阶段交付"], "自动")
            self.assertEqual(res_auto.effective.gates["进入环境验证"], "自动")
            self.assertEqual(res_auto.effective.confirm["合并进基线"], "关")
            self.assertEqual(res_auto.effective.review_limit, 4)
            self.assertEqual(res_auto.effective.patrol.grace_seconds, 45)
            self.assertEqual(res_auto.effective.patrol.max_turns, 40)
            self.assertEqual(res_auto.effective.follow.work_hours, "09:00-18:00")
            self.assertEqual(res_auto.explicit_patrol_grace_seconds, 45)

            conflict_map = {c.key: c for c in res_auto.conflicts}
            self.assertEqual(
                set(conflict_map.keys()),
                {"gates.进入阶段交付", "confirm.合并进基线", "review_limit", "patrol.grace_seconds", "follow.work_hours"},
            )
            self.assertEqual(conflict_map["gates.进入阶段交付"].personal, "停")
            self.assertEqual(conflict_map["gates.进入阶段交付"].repo, "自动")
            self.assertEqual(conflict_map["gates.进入阶段交付"].effective, "自动")
            self.assertEqual(conflict_map["gates.进入阶段交付"].winner, "repo")

            # Tier 5: explicit `--config` disables Tier 2, skips empty values (`{}`, `""`, `None`, `[]`),
            # while honoring `0`, `False`, and non-empty overrides!
            exp_cfg = root / "explicit.json"
            exp_cfg.write_text(
                json.dumps(
                    {
                        "owner": "alice",
                        "repos": ["team/api"],
                        "models": {},
                        "max_mainline_sessions": None,
                        "patrol": {"grace_seconds": 0},
                        "retro": False,
                        "follow": {"workdays_only": False, "readonly_probe_hints": []},
                    }
                ),
                encoding="utf-8",
            )
            res_exp = resolve_layered_config(loop_home=home, repo_dir=repo, explicit_config_path=exp_cfg)
            self.assertFalse(res_exp.sources["legacy_auto_json"]["applied"])
            self.assertTrue(res_exp.sources["explicit_config"]["applied"])
            # Empty `models: {}` did NOT wipe personal `models.stage`; legacy `fix` was NOT loaded.
            self.assertEqual(res_exp.effective.models["stage"], "personal-stage")
            self.assertIsNone(res_exp.effective.models["fix"])
            # `max_mainline_sessions: None` did NOT wipe personal `2`.
            self.assertEqual(res_exp.effective.concurrency.max_mainline_sessions, 2)
            # Explicit `0` and `False` DID override personal & repo!
            self.assertEqual(res_exp.effective.patrol.grace_seconds, 0)
            self.assertEqual(res_exp.explicit_patrol_grace_seconds, 0)
            self.assertFalse(res_exp.effective.retro)
            self.assertFalse(res_exp.effective.follow.workdays_only)
            # Conflict still records personal vs repo with final effective value `0`.
            c_grace = next(c for c in res_exp.conflicts if c.key == "patrol.grace_seconds")
            self.assertEqual((c_grace.personal, c_grace.repo, c_grace.effective, c_grace.winner), (90, 45, 0, "repo"))

    def test_legacy_json_invalid_preference_value_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            (home / ".loop-config.json").write_text(
                json.dumps({"owner": "alice", "confirm": {"合并主分支": "关"}}),
                encoding="utf-8",
            )
            with self.assertRaises(ValidationError):
                resolve_layered_config(loop_home=home)

            (home / ".loop-config.json").write_text(
                json.dumps({"owner": "alice", "max_mainline_sessions": 0}),
                encoding="utf-8",
            )
            with self.assertRaises(ValidationError):
                resolve_layered_config(loop_home=home)


class TestRuntimeWiringAndPlanAutoTranscription(unittest.TestCase):
    def test_build_cli_runtime_hydrates_fake_and_real_and_preserves_zero_config_patrol_grace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            home.mkdir()
            cfg_path = root / ".loop-config.json"
            store_path = root / ".fake-forge.json"
            cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["team/api"]}), encoding="utf-8")
            FakeForge(store_path).save()

            # 1) Zero preferences.yaml: patrol defaults injected, patrol_grace_seconds NOT forced to 120
            args_fake = loop_mod.build_parser().parse_args(
                ["--store", str(store_path), "--config", str(cfg_path), "next", "--json"]
            )
            rt_zero = build_cli_runtime(args_fake, env={"XXN_LOOP_HOME": str(home)}, cwd=root)
            self.assertEqual(rt_zero.config["patrol"]["grace_seconds"], 120)
            self.assertNotIn("patrol_grace_seconds", rt_zero.config)
            self.assertEqual(rt_zero.config["follow"]["poll_interval_minutes"], 15)

            # 2) Add personal preferences.yaml -> hydrated in both fake & mocked real GitHub modes
            (home / "preferences.yaml").write_text(
                "models:\n"
                "  stage: m-stage\n"
                "  follow: m-follow\n"
                "concurrency:\n"
                "  max_mainline_sessions: 3\n"
                "  max_follow_sessions: 2\n"
                "patrol:\n"
                "  grace_seconds: 0\n"
                "  max_turns: 45\n"
                "follow:\n"
                "  poll_interval_minutes: 10\n",
                encoding="utf-8",
            )
            rt_fake = build_cli_runtime(args_fake, env={"XXN_LOOP_HOME": str(home)}, cwd=root)
            self.assertEqual(rt_fake.config["models"], {"stage": "m-stage", "follow": "m-follow"})
            self.assertEqual(rt_fake.config["max_mainline_sessions"], 3)
            self.assertEqual(rt_fake.config["max_follow_sessions"], 2)
            self.assertEqual(rt_fake.config["patrol"]["grace_seconds"], 0)
            self.assertEqual(rt_fake.config["patrol"]["max_turns"], 45)
            self.assertEqual(rt_fake.config["patrol_grace_seconds"], 0)
            self.assertEqual(rt_fake.config["follow"]["poll_interval_minutes"], 10)

            gh_srv = MockGitHubServer(active_token="ghp_test_wire", active_login="alice")

            def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                if cmd and cmd[0] == "git":
                    return _proc(cmd, stdout=b"https://github.com/team/demo.git\n", rc=0)
                return gh_srv(cmd, **kwargs)

            real_cwd = root / "real-cwd"
            real_cwd.mkdir()
            args_real = loop_mod.build_parser().parse_args(["status", "--json"])
            rt_real = build_cli_runtime(args_real, env={"XXN_LOOP_HOME": str(home)}, cwd=real_cwd, runner=_runner)
            self.assertEqual(rt_real.mode, "github")
            self.assertEqual(rt_real.config["models"], {"stage": "m-stage", "follow": "m-follow"})
            self.assertEqual(rt_real.config["max_mainline_sessions"], 3)
            self.assertEqual(rt_real.config["patrol"]["grace_seconds"], 0)
            self.assertEqual(rt_real.config["patrol_grace_seconds"], 0)

    def test_cmd_record_plan_auto_transcribes_preferences_and_reports_conflicts_to_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            partner_dir = home / "roles" / "搭档"
            partner_dir.mkdir(parents=True)
            biz_repo = root / "biz-api"
            (biz_repo / ".xxn-loop").mkdir(parents=True)

            store_path = root / ".fake-forge.json"
            cfg_path = root / ".loop-config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "owner": "alice",
                        "repos": ["team/api"],
                        "repo_dirs": {"team/api": str(biz_repo)},
                    }
                ),
                encoding="utf-8",
            )
            ff = FakeForge(store_path)
            iss = ff.create_issue("team/api", "ConfigDemo", "## 需求目标\nDemo\n", "alice", labels=["loop"])
            issue_ref = iss["ref"]

            plan_minimal = root / "plan-minimal.md"
            plan_minimal.write_text(
                "---\n"
                "key: plan:v1\n"
                "version: 1\n"
                "stages:\n"
                "  - id: '1'\n"
                "    name: 需求承接\n"
                "    task: 承接需求\n"
                "    done_when: ['结论清楚']\n"
                "gates:\n"
                "  进入上线准备: 自动\n"
                "---\n"
                "初始路线\n",
                encoding="utf-8",
            )

            env = {**os.environ, "XXN_LOOP_HOME": str(home)}
            env.pop("XXN_LOOP_SESSION_ROOT", None)

            def _find_plan_rec(plan_key: str) -> dict[str, Any]:
                ff.refresh()
                for c in ff.get_issue(issue_ref)["comments"]:
                    parsed = parse_comment_record(c)
                    if isinstance(parsed, dict) and parsed.get("key") == plan_key:
                        return parsed
                raise AssertionError(f"plan record {plan_key!r} not found")

            # 1) Zero preferences.yaml: plan metadata stays untouched (no confirm/retro/prod_verify injected)
            out1, err1 = io.StringIO(), io.StringIO()
            with chdir(partner_dir), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out1), redirect_stderr(err1):
                rc1 = loop_mod.main(
                    ["--store", str(store_path), "--config", str(cfg_path), "record", "plan", "--issue", issue_ref, "--file", str(plan_minimal)]
                )
            self.assertEqual(rc1, 0, err1.getvalue())
            self.assertEqual(err1.getvalue(), "")
            rec1 = _find_plan_rec("plan:v1")
            self.assertEqual(rec1["gates"], {"进入上线准备": "自动"})
            self.assertNotIn("confirm", rec1)
            self.assertNotIn("retro", rec1)

            # 2) Add personal + repo preferences.yaml (with conflict): auto-transcribes undeclared fields
            #    while preserving explicit `gates.进入上线准备: 自动`, and writes conflict notice to stderr only.
            (home / "preferences.yaml").write_text(
                "gates:\n"
                "  进入阶段交付: 停\n"
                "confirm:\n"
                "  合并进基线: 开\n"
                "retro: false\n"
                "prod_verify: true\n"
                "review_limit: 3\n",
                encoding="utf-8",
            )
            (biz_repo / ".xxn-loop" / "preferences.yaml").write_text(
                "gates:\n"
                "  进入阶段交付: 自动\n"
                "confirm:\n"
                "  合并进基线: 关\n",
                encoding="utf-8",
            )
            plan_v2 = root / "plan-v2.md"
            plan_v2.write_text(
                plan_minimal.read_text(encoding="utf-8").replace("key: plan:v1", "key: plan:v2").replace("version: 1", "version: 2"),
                encoding="utf-8",
            )
            out2, err2 = io.StringIO(), io.StringIO()
            with chdir(partner_dir), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out2), redirect_stderr(err2):
                rc2 = loop_mod.main(
                    ["--store", str(store_path), "--config", str(cfg_path), "record", "plan", "--issue", issue_ref, "--file", str(plan_v2)]
                )
            self.assertEqual(rc2, 0, err2.getvalue())
            self.assertIn("\t新记", out2.getvalue())
            self.assertNotIn("冲突", out2.getvalue())
            self.assertIn("gates.进入阶段交付", err2.getvalue())
            self.assertIn("confirm.合并进基线", err2.getvalue())

            rec2 = _find_plan_rec("plan:v2")
            # Explicit gate in plan file preserved; undeclared gates filled from repo > personal > default.
            self.assertEqual(rec2["gates"]["进入上线准备"], "自动")
            self.assertEqual(rec2["gates"]["进入阶段交付"], "自动")
            self.assertEqual(rec2["gates"]["进入需求规划"], "自动")
            self.assertEqual(rec2["gates"]["进入环境验证"], "停")
            self.assertEqual(rec2["confirm"]["合并进基线"], "关")
            self.assertEqual(rec2["confirm"]["合并主分支"], "开")
            self.assertIs(rec2["retro"], False)
            self.assertIs(rec2["prod_verify"], True)
            self.assertEqual(rec2["review_limit"], 3)

            # 3) `--no-apply-preferences` skips auto-transcription and suppresses conflict notice
            plan_v3 = root / "plan-v3.md"
            plan_v3.write_text(
                plan_minimal.read_text(encoding="utf-8").replace("key: plan:v1", "key: plan:v3").replace("version: 1", "version: 3"),
                encoding="utf-8",
            )
            out3, err3 = io.StringIO(), io.StringIO()
            with chdir(partner_dir), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out3), redirect_stderr(err3):
                rc3 = loop_mod.main(
                    [
                        "--store",
                        str(store_path),
                        "--config",
                        str(cfg_path),
                        "record",
                        "plan",
                        "--issue",
                        issue_ref,
                        "--file",
                        str(plan_v3),
                        "--no-apply-preferences",
                    ]
                )
            self.assertEqual(rc3, 0, err3.getvalue())
            self.assertEqual(err3.getvalue(), "")
            rec3 = _find_plan_rec("plan:v3")
            self.assertEqual(rec3["gates"], {"进入上线准备": "自动"})
            self.assertNotIn("confirm", rec3)
            self.assertNotIn("retro", rec3)

    def test_apply_plan_defaults_preserves_explicit_keys(self) -> None:
        eff = EffectivePreferences(
            gates={**DEFAULT_GATES, "进入阶段交付": "自动"},
            confirm={**DEFAULT_CONFIRM, "承接": "关"},
            retro=False,
            prod_verify=True,
            review_limit=2,
        )
        updated = apply_plan_defaults(
            {"version": 1, "stages": [], "gates": {"进入阶段交付": "停"}, "retro": True},
            effective=eff,
        )
        self.assertEqual(updated["gates"]["进入阶段交付"], "停")
        self.assertEqual(updated["gates"]["进入需求规划"], "自动")
        self.assertEqual(updated["confirm"]["承接"], "关")
        self.assertTrue(updated["retro"])
        self.assertTrue(updated["prod_verify"])
        self.assertEqual(updated["review_limit"], 2)


class TestConfigCliDoctorAndGuard(unittest.TestCase):
    def test_loop_config_show_check_plan_defaults_json_and_text_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "fresh-loop-home"
            repo = root / "repo"
            (repo / ".xxn-loop").mkdir(parents=True)
            (repo / ".xxn-loop" / "preferences.yaml").write_text(
                "gates:\n  进入阶段交付: 自动\n", encoding="utf-8"
            )
            env = {k: v for k, v in os.environ.items() if k != "LOOP_CONFIG"}
            env["XXN_LOOP_HOME"] = str(home)

            for action in ("show", "check", "plan-defaults"):
                for extra in (["--json"], []):
                    with self.subTest(action=action, extra=extra):
                        out, err = io.StringIO(), io.StringIO()
                        with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out), redirect_stderr(err):
                            rc = loop_mod.main(["config", action, "--repo-dir", str(repo), *extra])
                        self.assertEqual(rc, 0, err.getvalue())
                        self.assertFalse(home.exists(), "loop config must stay strictly read-only")
                        if "--json" in extra:
                            data = json.loads(out.getvalue())
                            self.assertTrue(data["ok"])
                            self.assertEqual(data["action"], action)
                            self.assertEqual(data["rule_isolation"], GENERIC_RULE_ISOLATION_GUIDANCE)
                            self.assertEqual(data["hints_notice"], HINTS_ADVISORY_NOTICE)
                        else:
                            text = out.getvalue()
                            self.assertIn("全局规则隔离", text)
                            self.assertEqual(check_no_host_call_table(text), [])

    def test_loop_config_check_fails_on_invalid_home_schema_layout_and_hints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Invalid XXN_LOOP_HOME -> rc=1
            out1 = io.StringIO()
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": "relative/path"}, clear=True), redirect_stdout(out1):
                rc1 = loop_mod.main(["config", "check", "--json"])
            self.assertEqual(rc1, 1)
            p1 = json.loads(out1.getvalue())
            self.assertFalse(p1["ok"])
            self.assertTrue(p1["config_errors"])

            # 2) Schema violation + hints host-call-table violation + layout violation -> all reported, rc=1
            home = root / "bad-home"
            (home / "methods").mkdir(parents=True)
            (home / "preferences.yaml").write_text("confirm:\n  合并主分支: 关\n", encoding="utf-8")
            (home / "hints.md").write_text("调用请用 t3_thread_launch\n", encoding="utf-8")
            if os.name != "nt":
                (home / "methods" / "NUL.md").write_text("bad\n", encoding="utf-8")

            out2 = io.StringIO()
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}, clear=True), redirect_stdout(out2):
                rc2 = loop_mod.main(["config", "check", "--json"])
            self.assertEqual(rc2, 1)
            p2 = json.loads(out2.getvalue())
            self.assertFalse(p2["ok"])
            self.assertTrue(p2["config_errors"])
            self.assertTrue(p2["hints_errors"])
            if os.name != "nt":
                self.assertTrue(p2["layout_errors"])

    def test_doctor_json_alias_checks_preferences_and_layout_and_has_zero_host_brands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "doc-home"
            missing_cfg = root / "missing.json"
            env = {k: v for k, v in os.environ.items() if k != "XXN_LOOP_SESSION_ROOT"}
            env["XXN_LOOP_HOME"] = str(home)

            # `--json` alias works even when `--format text` was passed earlier, and stays read-only
            out = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(doctor_mod, "probe_cli_tools", return_value={"git": True, "uv": True, "gh": True, "glab": False}),
                redirect_stdout(out),
            ):
                rc = loop_mod.main(["--config", str(missing_cfg), "doctor", "--format", "text", "--json"])
            self.assertEqual(rc, 0)
            self.assertFalse(home.exists())
            rep = json.loads(out.getvalue())
            self.assertTrue(rep["ok"])
            self.assertEqual(rep["rule_isolation"], GENERIC_RULE_ISOLATION_GUIDANCE)
            check_names = {c["name"] for c in rep["checks"]}
            self.assertIn("loop_home_layout", check_names)
            self.assertIn("preferences", check_names)

            # Invalid personal preferences.yaml makes doctor return rc=1
            home.mkdir(parents=True)
            (home / "preferences.yaml").write_text("unknown_flag: true\n", encoding="utf-8")
            with mock.patch.dict(os.environ, env, clear=True):
                rc_bad, rep_bad = run_doctor(config_path=missing_cfg, tool_probe=_all_tools_ok, cwd=str(root), env=env)
            self.assertEqual(rc_bad, 1)
            self.assertFalse(rep_bad["ok"])
            pref_chk = next(c for c in rep_bad["checks"] if c["name"] == "preferences")
            self.assertFalse(pref_chk["ok"])

            # Decision #18: zero host brand names or call mapping tables in new modules & outputs
            forbidden_tokens = [base64.b64decode(b).decode("ascii") for b in _FORBIDDEN_BRAND_TOKENS_B64]
            sample_show = format_config_show_text(
                {
                    "loop_home": str(home),
                    "repo_dir": None,
                    "sources": {},
                    "effective": EffectivePreferences().to_dict(),
                    "conflicts": [],
                    "hints_notice": HINTS_ADVISORY_NOTICE,
                    "rule_isolation": GENERIC_RULE_ISOLATION_GUIDANCE,
                    "unclosable_baselines": list(UNCLOSABLE_BASELINES),
                }
            )
            sample_pd = format_config_plan_defaults_text(
                {
                    "auto_apply_active": False,
                    "plan_defaults": {
                        "gates": DEFAULT_GATES,
                        "confirm": DEFAULT_CONFIRM,
                        "retro": True,
                        "prod_verify": False,
                        "review_limit": None,
                    },
                    "conflicts": [],
                    "rule_isolation": GENERIC_RULE_ISOLATION_GUIDANCE,
                }
            )
            sample_chk = format_config_check_text(
                {
                    "ok": True,
                    "loop_home": str(home),
                    "repo_dir": None,
                    "layout_errors": [],
                    "config_errors": [],
                    "hints_errors": [],
                    "conflicts": [],
                    "hints_notice": HINTS_ADVISORY_NOTICE,
                    "rule_isolation": GENERIC_RULE_ISOLATION_GUIDANCE,
                    "unclosable_baselines": list(UNCLOSABLE_BASELINES),
                }
            )
            targets = (
                ("config_schema.py", (SRC_DIR / "xxn_lite_loop" / "config_schema.py").read_text(encoding="utf-8")),
                ("config_layers.py", (SRC_DIR / "xxn_lite_loop" / "config_layers.py").read_text(encoding="utf-8")),
                ("doctor_text", format_doctor_text(rep)),
                ("config_show_text", sample_show),
                ("config_plan_defaults_text", sample_pd),
                ("config_check_text", sample_chk),
            )
            for label, content in targets:
                self.assertEqual(check_no_host_call_table(content), [], f"Decision #18 violation in {label}")
                lowered = content.lower()
                for tok in forbidden_tokens:
                    self.assertNotIn(tok, lowered, f"Forbidden host brand token found in {label}")

    def test_guard_allows_readonly_loop_config_for_all_roles(self) -> None:
        for role in ALL_ROLES:
            for cmd in ("loop config show --json", "loop config check", "loop config plan-defaults --json"):
                with self.subTest(role=role, cmd=cmd):
                    ok, reason, _ = evaluate_guard_command(cmd, role=role)
                    self.assertTrue(ok, f"role={role} cmd={cmd!r} blocked: {reason}")


class TestArchitectureGuardrails(unittest.TestCase):
    def test_no_circular_imports_and_module_line_limits(self) -> None:
        pkg_root = SRC_DIR / "xxn_lite_loop"
        py_files = sorted(pkg_root.rglob("*.py"))

        # 1) Line count check: every non-schema.py module must stay < 1,000 lines.
        for path in py_files:
            if path.name == "schema.py":
                continue
            line_count = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLess(
                line_count,
                1000,
                f"Module {path.relative_to(pkg_root)} reached {line_count} lines (limit < 1,000)",
            )

        # 2) Static AST import graph cycle check across xxn_lite_loop.*
        modules: dict[str, Path] = {}
        for path in py_files:
            rel = path.relative_to(SRC_DIR).with_suffix("")
            parts = list(rel.parts)
            if parts[-1] == "__init__":
                parts = parts[:-1]
            modules[".".join(parts)] = path

        graph: dict[str, set[str]] = {m: set() for m in modules}
        for mod_name, path in modules.items():
            pkg_parts = mod_name.split(".") if path.name == "__init__.py" else mod_name.split(".")[:-1]
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name in modules and alias.name != mod_name:
                            graph[mod_name].add(alias.name)
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        base_parts = pkg_parts[: len(pkg_parts) - (node.level - 1)]
                        target_base = ".".join(base_parts + ([node.module] if node.module else []))
                    else:
                        target_base = node.module or ""
                    if target_base in modules and target_base != mod_name:
                        graph[mod_name].add(target_base)
                    for alias in node.names:
                        cand = f"{target_base}.{alias.name}" if target_base else alias.name
                        if cand in modules and cand != mod_name:
                            graph[mod_name].add(cand)

        visiting: set[str] = set()
        visited: set[str] = set()
        cycles: list[list[str]] = []

        def _dfs(node: str, stack: list[str]) -> None:
            visiting.add(node)
            stack.append(node)
            for nxt in sorted(graph.get(node, ())):
                if nxt in visiting:
                    idx = stack.index(nxt)
                    cycles.append(stack[idx:] + [nxt])
                elif nxt not in visited:
                    _dfs(nxt, stack)
            stack.pop()
            visiting.remove(node)
            visited.add(node)

        for mod in sorted(graph):
            if mod not in visited:
                _dfs(mod, [])

        self.assertEqual(cycles, [], f"Circular imports detected: {cycles}")


if __name__ == "__main__":
    unittest.main()
