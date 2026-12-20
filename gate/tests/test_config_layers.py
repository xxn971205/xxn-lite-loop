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
from gate.tests.hermetic_env import isolate_loop_environment as setUpModule
from xxn_lite_loop import doctor as doctor_mod  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.config_layers import (  # noqa: E402
    GENERIC_RULE_ISOLATION_GUIDANCE,
    HINTS_ADVISORY_NOTICE,
    apply_plan_defaults,
    format_config_check_text,
    format_config_plan_defaults_text,
    format_config_show_text,
    hydrate_runtime_config,
    resolve_layered_config,
)
from xxn_lite_loop.config_schema import (  # noqa: E402
    DEFAULT_CONFIRM,
    DEFAULT_GATES,
    MODEL_CANDIDATE_KEYS,
    MODEL_ROLE_KEYS,
    STAGE_SUBSTAGE_MODEL_KEYS,
    UNCLOSABLE_BASELINES,
    ConcurrencyPreferences,
    EffectivePreferences,
    FollowPreferences,
    ModelCandidate,
    PatrolPreferences,
    parse_preferences_yaml,
    resolve_runtime_model_slot,
    serialize_model_slot_value,
    validate_asset_rel_paths,
    validate_loop_home_layout,
    validate_preferences_mapping,
    validate_work_hours,
)
from xxn_lite_loop.design_validate import ValidationError, check_no_host_call_table  # noqa: E402
from xxn_lite_loop.doctor import format_doctor_text, run_doctor  # noqa: E402
from xxn_lite_loop.forge_factory import build_cli_runtime  # noqa: E402
from xxn_lite_loop.guard import evaluate_guard_command  # noqa: E402
from xxn_lite_loop.repo_scope import resolve_quota_buckets  # noqa: E402
from xxn_lite_loop.schema import parse_comment_record, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge, now_iso  # noqa: E402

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


class TestGroupConcurrency(unittest.TestCase):
    def test_personal_limits_and_runtime_projection(self) -> None:
        self.assertEqual(ConcurrencyPreferences(4, 2).to_dict(), {
            "max_mainline_sessions": 4, "max_follow_sessions": 2, "max_group_mainline_sessions": None,
        })
        with tempfile.TemporaryDirectory() as tmp:
            for limits, total, group in (
                ({}, None, None),
                ({"max_mainline_sessions": None, "max_group_mainline_sessions": None}, None, None),
                ({"max_mainline_sessions": 4}, 4, None),
                ({"max_group_mainline_sessions": 2}, None, 2),
                ({"max_mainline_sessions": 2, "max_group_mainline_sessions": 2}, 2, 2),
                ({"max_mainline_sessions": 5, "max_group_mainline_sessions": 2}, 5, 2),
            ):
                with self.subTest(limits=limits):
                    Path(tmp, "preferences.yaml").write_text(
                        f"concurrency: {json.dumps(limits)}\n", encoding="utf-8",
                    )
                    config = {"max_group_mainline_sessions": None}
                    result = hydrate_runtime_config(config, config_explicit=False, env={"XXN_LOOP_HOME": tmp})
                    self.assertEqual(result.effective.concurrency, ConcurrencyPreferences(total, None, group))
                    self.assertEqual(config.get("max_mainline_sessions"), total)
                    self.assertEqual(config["max_group_mainline_sessions"], group)

    def test_invalid_limits_rejected_by_schema_and_check(self) -> None:
        field = "max_group_mainline_sessions"
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": tmp}, clear=True):
            for limits in (
                *({field: value} for value in (True, False, 0, -1, 1.5, "2", [1], {})),
                {"max_mainline_sessions": 2, field: 3},
                {"max_group_sessions": 1},
            ):
                with self.subTest(limits=limits):
                    with self.assertRaises(ValidationError):
                        validate_preferences_mapping({"concurrency": limits})
                    Path(tmp, "preferences.yaml").write_text(
                        f"concurrency: {json.dumps(limits)}\n", encoding="utf-8",
                    )
                    with redirect_stdout(io.StringIO()) as out:
                        self.assertEqual(loop_mod.main(["config", "check", "--json"]), 1)
                    errors = json.loads(out.getvalue())["config_errors"]
                    self.assertIn(field if field in limits else "max_group_sessions", str(errors))

    def test_group_limit_is_personal_yaml_only(self) -> None:
        yaml = "concurrency:\n  max_group_mainline_sessions: 1\n"
        with self.assertRaisesRegex(ValidationError, "concurrency"):
            parse_preferences_yaml(yaml, scope="repo")
        with self.assertRaisesRegex(ValidationError, "max_group_mainline_sessions"):
            hydrate_runtime_config({"max_group_mainline_sessions": 2}, config_explicit=True)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": tmp}, clear=True):
            repo = Path(tmp, "repo")
            (repo / ".xxn-loop").mkdir(parents=True)
            (repo / ".xxn-loop" / "preferences.yaml").write_text(yaml, encoding="utf-8")
            cfg = Path(tmp, ".loop-config.json")
            cfg.write_text('{"max_group_mainline_sessions": 1}', encoding="utf-8")
            with redirect_stdout(io.StringIO()) as out:
                args = ["--config", str(cfg), "config", "check", "--repo-dir", str(repo), "--json"]
                self.assertEqual(loop_mod.main(args), 1)
            errors = json.loads(out.getvalue())["config_errors"]
            self.assertTrue(any("max_group_mainline_sessions" in e for e in errors))
            self.assertTrue(any("concurrency" in e for e in errors))

    def test_show_check_and_help_expose_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": tmp}, clear=True):
            Path(tmp, "preferences.yaml").write_text(
                "concurrency:\n  max_mainline_sessions: 4\n  max_group_mainline_sessions: 2\n", encoding="utf-8",
            )
            expected = {"max_mainline_sessions": 4, "max_follow_sessions": None, "max_group_mainline_sessions": 2}
            for action in ("show", "check"):
                with redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(loop_mod.main(["config", action, "--json"]), 0)
                self.assertEqual(json.loads(out.getvalue())["effective"]["concurrency"], expected)
                with redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(loop_mod.main(["config", action]), 0)
                self.assertIn('"max_group_mainline_sessions": 2', out.getvalue())
            store = Path(tmp, "store.json")
            FakeForge(store).save()
            cfg = Path(tmp, "config.json")
            cfg.write_text(json.dumps({"owner": "alice", "repos": ["org/api"]}), encoding="utf-8")
            args = ["--store", str(store), "--config", str(cfg)]
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(loop_mod.main([*args, "help", "--topic", "config", "--json"]), 0)
            self.assertEqual(json.loads(out.getvalue())["config_summary"]["effective_summary"]["concurrency"], expected)

    def test_shared_and_ungrouped_quota_buckets(self) -> None:
        config = {
            "repos": ["Org/Shared", "Org/Api", "Org/Solo"],
            "groups": {"Zulu": ["org/shared", "ORG/API"], "Alpha": ["ORG/SHARED"]},
        }
        buckets = resolve_quota_buckets(
            ["ORG/shared", "org/api", "org/solo", "Org/Solo", " Ext/Web ", "ext/web"], config,
        )
        self.assertEqual([(b.kind, b.key, b.display_name) for b in buckets], [
            ("group", "zulu", "工程组 Zulu"), ("group", "alpha", "工程组 Alpha"),
            ("repo", "org/solo", "单仓 Org/Solo"), ("repo", "ext/web", "单仓 Ext/Web"),
        ])
        external, = resolve_quota_buckets(["EXT/WEB"], {})
        self.assertIn(external, set(buckets))
        self.assertEqual(resolve_quota_buckets([], config), ())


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
        self.assertEqual(
            STAGE_SUBSTAGE_MODEL_KEYS,
            ("intake", "planning", "delivery", "verification", "release"),
        )
        self.assertEqual(
            MODEL_ROLE_KEYS,
            (
                "stage",
                "intake",
                "planning",
                "delivery",
                "verification",
                "release",
                "fix",
                "ruling",
                "follow",
                "retro",
                "patrol",
                "scheduler",
                "subagent",
            ),
        )
        self.assertEqual(MODEL_CANDIDATE_KEYS, frozenset({"model", "use"}))
        self.assertEqual(tuple(eff.models.keys()), MODEL_ROLE_KEYS)
        self.assertNotIn("partner", eff.models)
        # Legacy personal YAML with `models.partner: null` or blank string is silently ignored;
        # explicit non-empty `models.partner` raises a clear deprecation error.
        parsed_compat = parse_preferences_yaml(
            "models:\n"
            "  stage: s1\n"
            "  patrol: p1\n"
            "  scheduler: sch1\n"
            "  partner: null\n",
            scope="personal",
        )
        self.assertEqual(parsed_compat["models"], {"stage": "s1", "patrol": "p1", "scheduler": "sch1"})
        parsed_blank = parse_preferences_yaml("models:\n  partner: '   '\n", scope="personal")
        self.assertEqual(parsed_blank["models"], {})
        with self.assertRaisesRegex(ValidationError, "models\\.partner.*已废弃"):
            parse_preferences_yaml("models:\n  partner: some-model\n", scope="personal")
        self.assertTrue(all(v is None for v in eff.models.values()))
        self.assertEqual(len(UNCLOSABLE_BASELINES), 5)

        as_dict = eff.to_dict()
        self.assertEqual(as_dict["follow"]["readonly_probe_hints"], [])
        self.assertEqual(as_dict["patrol"]["grace_seconds"], 120)
        self.assertEqual(as_dict["patrol"]["ci_pending_grace_seconds"], 300)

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
        with self.assertRaisesRegex(ValidationError, "models"):
            parse_preferences_yaml("models:\n  subagent: m1\n", scope="repo")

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
            "  ci_pending_grace_seconds: 0\n"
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
        self.assertEqual(ok_patrol["patrol"]["ci_pending_grace_seconds"], 0)
        self.assertEqual(
            parse_preferences_yaml("patrol:\n  ci_pending_grace_seconds: 3600\n", scope="personal")["patrol"]["ci_pending_grace_seconds"],
            3600,
        )
        self.assertEqual(ok_patrol["follow"]["work_hours"], "00:00-23:59")
        self.assertEqual(ok_patrol["follow"]["readonly_probe_hints"], ("kubectl get pods",))

        for pct in (None, 1, 70, 100):
            doc = f"patrol:\n  unit_context_pct: {json.dumps(pct)}\n"
            for scope in ("personal", "repo"):
                self.assertEqual(parse_preferences_yaml(doc, scope=scope)["patrol"]["unit_context_pct"], pct)

        bad_patrol_docs = (
            "patrol:\n  grace_seconds: -1\n",
            "patrol:\n  grace_seconds: true\n",
            "patrol:\n  grace_seconds: false\n",
            "patrol:\n  ci_pending_grace_seconds: -1\n",
            "patrol:\n  ci_pending_grace_seconds: 3601\n",
            "patrol:\n  ci_pending_grace_seconds: true\n",
            "patrol:\n  ci_pending_grace_seconds: false\n",
            "patrol:\n  unit_context_pct: true\n",
            "patrol:\n  unit_context_pct: 0\n",
            "patrol:\n  unit_context_pct: 101\n",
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
                ["preferences.yaml", "hints.md", "methods/common.md", "templates/design.md", "handoff/notes-1.md"]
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
            (home / "methods" / "common.md").write_text("ok\n", encoding="utf-8")
            (home / "templates" / "design.md").write_text("ok\n", encoding="utf-8")
            # Runtime directories must NOT be traversed even if they contain Windows device names on POSIX.
            if os.name != "nt":
                (home / "work" / "bad-ignored" / "NUL.md").write_text("runtime\n", encoding="utf-8")
                (home / "state" / "CON.txt").write_text("runtime\n", encoding="utf-8")
            self.assertEqual(validate_loop_home_layout(home), [])

            if os.name != "nt":
                (home / "methods" / "NUL.md").write_text("ignored\n", encoding="utf-8")
                self.assertEqual(validate_loop_home_layout(home), [])
                (home / "skills").mkdir()
                (home / "skills" / "NUL.md").write_text("bad\n", encoding="utf-8")
                (home / "templates" / "com1.yaml").write_text("bad\n", encoding="utf-8")
                (home / "handoff" / "trailing.").write_text("bad\n", encoding="utf-8")
                errs = validate_loop_home_layout(home)
                self.assertEqual(len(errs), 3, errs)
                joined = "\n".join(errs)
                self.assertIn("NUL.md", joined)
                self.assertIn("com1.yaml", joined)
                self.assertIn("trailing.", joined)


class TestFiveTierPriorityAndConflicts(unittest.TestCase):
    def test_three_tier_yaml_order_and_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            repo = root / "biz-repo"
            (repo / ".xxn-loop").mkdir(parents=True)
            home.mkdir(parents=True)

            # Tier 2: personal `<loop_home>/preferences.yaml`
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
                "  patrol: personal-patrol\n"
                "  scheduler: personal-scheduler\n"
                "  partner: null\n"
                "patrol:\n"
                "  grace_seconds: 90\n"
                "  max_turns: 40\n"
                "follow:\n"
                "  work_hours: '08:30-19:30'\n"
                "  workdays_only: true\n",
                encoding="utf-8",
            )

            # Tier 3: repo `<repo>/.xxn-loop/preferences.yaml` beats personal and records conflicts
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

            res = resolve_layered_config(loop_home=home, repo_dir=repo)
            self.assertEqual(set(res.sources.keys()), {"defaults", "personal_yaml", "repo_yaml"})
            self.assertTrue(res.has_personal_preferences)
            self.assertTrue(res.has_repo_preferences)
            self.assertEqual(res.effective.models["stage"], "personal-stage")
            self.assertEqual(res.effective.models["patrol"], "personal-patrol")
            self.assertEqual(res.effective.models["scheduler"], "personal-scheduler")
            self.assertNotIn("partner", res.effective.models)
            self.assertIsNone(res.effective.models["fix"])
            self.assertEqual(res.effective.concurrency.max_mainline_sessions, 2)
            self.assertTrue(res.effective.retro)
            # Repo beats personal on overlapping keys, while personal-only keys stay intact.
            self.assertEqual(res.effective.gates["进入阶段交付"], "自动")
            self.assertEqual(res.effective.gates["进入环境验证"], "自动")
            self.assertEqual(res.effective.confirm["合并进基线"], "关")
            self.assertEqual(res.effective.review_limit, 4)
            self.assertEqual(res.effective.patrol.grace_seconds, 45)
            self.assertEqual(res.effective.patrol.max_turns, 40)
            self.assertEqual(res.effective.follow.work_hours, "09:00-18:00")
            self.assertEqual(res.explicit_patrol_grace_seconds, 45)

            conflict_map = {c.key: c for c in res.conflicts}
            self.assertEqual(
                set(conflict_map.keys()),
                {"gates.进入阶段交付", "confirm.合并进基线", "review_limit", "patrol.grace_seconds", "follow.work_hours"},
            )
            self.assertEqual(conflict_map["gates.进入阶段交付"].personal, "停")
            self.assertEqual(conflict_map["gates.进入阶段交付"].repo, "自动")
            self.assertEqual(conflict_map["gates.进入阶段交付"].effective, "自动")
            self.assertEqual(conflict_map["gates.进入阶段交付"].winner, "repo")

    def test_ci_pending_grace_seconds_layered_and_per_repo_resolution(self) -> None:
        from xxn_lite_loop.config_layers import resolve_ci_pending_grace_seconds_for_issue

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            home.mkdir()
            repo_a = root / "repo-a"
            repo_b = root / "repo-b"
            (repo_a / ".xxn-loop").mkdir(parents=True)
            (repo_b / ".xxn-loop").mkdir(parents=True)

            cfg = {
                "owner": "alice",
                "repos": ["team/A", "team/B"],
                "repo_dirs": {"team/A": str(repo_a), "team/B": str(repo_b)},
            }
            # Default 300 when unset anywhere
            self.assertEqual(resolve_ci_pending_grace_seconds_for_issue(cfg, "team/A#1", loop_home=home), 300)
            # Falls back to config["patrol"]["ci_pending_grace_seconds"] when no YAML overrides it
            cfg_inline = {**cfg, "patrol": {"ci_pending_grace_seconds": 120}}
            self.assertEqual(resolve_ci_pending_grace_seconds_for_issue(cfg_inline, "team/A#1", loop_home=home), 120)

            # Personal sets 180; repo B overrides to 60; repo A inherits personal 180
            (home / "preferences.yaml").write_text("patrol:\n  ci_pending_grace_seconds: 180\n", encoding="utf-8")
            (repo_b / ".xxn-loop" / "preferences.yaml").write_text("patrol:\n  ci_pending_grace_seconds: 60\n", encoding="utf-8")

            layered_b = resolve_layered_config(loop_home=home, repo_dir=repo_b)
            self.assertEqual(layered_b.effective.patrol.ci_pending_grace_seconds, 60)
            self.assertEqual(layered_b.explicit_patrol_ci_pending_grace_seconds, 60)
            self.assertTrue(any(c.key == "patrol.ci_pending_grace_seconds" and c.winner == "repo" for c in layered_b.conflicts))

            self.assertEqual(resolve_ci_pending_grace_seconds_for_issue(cfg_inline, "team/A#1", loop_home=home), 180)
            self.assertEqual(resolve_ci_pending_grace_seconds_for_issue(cfg_inline, "team/B#1", loop_home=home), 60)

    def test_residual_legacy_json_preference_keys_rejected_with_migration_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            store_path = root / ".fake-forge.json"
            FakeForge(store_path).save()

            # Non-empty values including `0` and `False` are rejected; empty `{}` / `None` are ignored.
            empty_cfg = root / "empty-legacy.json"
            empty_cfg.write_text(
                json.dumps({"owner": "alice", "repos": ["team/api"], "models": {}, "max_mainline_sessions": None}),
                encoding="utf-8",
            )
            args_ok = loop_mod.build_parser().parse_args(
                ["--store", str(store_path), "--config", str(empty_cfg), "next", "--json"]
            )
            rt_ok = build_cli_runtime(args_ok, env={"XXN_LOOP_HOME": str(home)}, cwd=root)
            self.assertEqual(rt_ok.config["models"], {})

            bad_cfg = root / "bad-legacy.json"
            bad_cfg.write_text(
                json.dumps(
                    {
                        "owner": "alice",
                        "repos": ["team/api"],
                        "models": {"stage": "legacy-stage"},
                        "retro": False,
                        "patrol_grace_seconds": 0,
                    }
                ),
                encoding="utf-8",
            )
            args_bad = loop_mod.build_parser().parse_args(
                ["--store", str(store_path), "--config", str(bad_cfg), "next", "--json"]
            )
            with self.assertRaises(ValidationError) as ctx:
                build_cli_runtime(args_bad, env={"XXN_LOOP_HOME": str(home)}, cwd=root)
            err_msg = str(ctx.exception)
            for token in ("models", "retro", "patrol_grace_seconds", "preferences.yaml"):
                self.assertIn(token, err_msg)

            env = {k: v for k, v in os.environ.items() if k not in {"LOOP_CONFIG", "XXN_LOOP_SESSION_ROOT"}}
            env["XXN_LOOP_HOME"] = str(home)
            err_buf = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), redirect_stderr(err_buf):
                rc_next = loop_mod.main(["--store", str(store_path), "--config", str(bad_cfg), "next", "--json"])
            self.assertEqual(rc_next, 1)
            for token in ("models", "retro", "patrol_grace_seconds", "preferences.yaml"):
                self.assertIn(token, err_buf.getvalue())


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
            intake_rec = {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "owner": "alice", "source": "用户", "repos": ["team/api"],
                "brought": {"需求说明": "Demo", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                "at": now_iso(),
            }
            c_intake = ff.add_comment(
                issue_ref,
                render_record_comment("ConfigDemo", intake_rec, "需求登记"),
                author="alice",
            )
            from xxn_lite_loop.write_log import JsonlWriteLogStore
            JsonlWriteLogStore(path=home / "write-log.jsonl").append(issue_ref, c_intake, intake_rec)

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
    def test_repo_permissions_checked_in_factory_config_and_doctor(self) -> None:
        from xxn_lite_loop.forge_factory import create_multi_repo_forge, resolve_repo_targets

        repo = "team/api"
        flags = {"allow_mainline_merge": True, "allow_no_ci": True, "required_ci": ["build"]}
        config = {"owner": "alice", "repos": [repo, repo.upper()], "repos_config": {repo.upper(): flags}}
        targets = resolve_repo_targets(config, default_forge="github")
        self.assertEqual(list(targets), [repo])
        self.assertEqual(targets[repo].repo_config, flags)
        invalid = [None, [], {repo: None}, {repo: {}, repo.upper(): flags}]
        invalid.extend({repo: {key: bad}} for key in ("allow_mainline_merge", "allow_no_ci") for bad in ("true", 1, None))
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}):
            path = Path(td) / ".loop-config.json"
            for entries in invalid:
                config["repos_config"] = entries
                with self.subTest(entries=entries), self.assertRaises(ValidationError):
                    create_multi_repo_forge(config, default_forge="github")
                path.write_text(json.dumps(config), encoding="utf-8")
                for command in (["config", "check"], ["doctor"]):
                    out = io.StringIO()
                    with self.subTest(entries=entries, command=command), redirect_stdout(out), mock.patch.object(
                        doctor_mod, "probe_cli_tools", return_value={"git": True, "uv": True, "gh": True, "glab": False}
                    ):
                        self.assertEqual(loop_mod.main(["--config", str(path), *command, "--json"]), 1)
                        self.assertIn("repos_config", out.getvalue())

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
            (home / "skills").mkdir(parents=True)
            (home / "preferences.yaml").write_text("confirm:\n  合并主分支: 关\n", encoding="utf-8")
            (home / "hints.md").write_text("调用请用 t3_thread_launch\n", encoding="utf-8")
            if os.name != "nt":
                (home / "skills" / "NUL.md").write_text("bad\n", encoding="utf-8")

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


class TestR1BlockerRegressions(unittest.TestCase):
    """PR #52 R1 regression tests for all 6 blockers + Windows reserved-device edge hardening."""

    @staticmethod
    def _seed_comment(
        ff: FakeForge,
        ref: str,
        rec: dict[str, Any],
        *,
        author: str = "alice",
        wl: Any | None = None,
    ) -> None:
        full = {"v": 1, "at": now_iso(), "stage": "", "refs": [], **rec}
        c = ff.add_comment(ref, render_record_comment(full["key"], full, full["kind"]), author=author)
        if wl is not None:
            wl.append(ref, c, full)
        elif full.get("kind") != "ledger":
            loop_home = ff.path.parent / "loop-home"
            if loop_home.is_dir():
                from xxn_lite_loop.write_log import JsonlWriteLogStore
                JsonlWriteLogStore(path=loop_home / "write-log.jsonl").append(ref, c, full)

    def test_blocker1_explicit_confirm_null_preserved_in_apply_plan_defaults_and_record_plan(self) -> None:
        eff = EffectivePreferences(
            gates={**DEFAULT_GATES, "进入阶段交付": "自动"},
            confirm={**DEFAULT_CONFIRM, "合并进基线": "开"},
            retro=False,
            prod_verify=True,
            review_limit=3,
        )
        raw_meta = {
            "version": 1,
            "stages": [],
            "confirm": None,
            "gates": None,
            "retro": None,
            "prod_verify": None,
            "review_limit": None,
        }
        updated = apply_plan_defaults(raw_meta, effective=eff)
        self.assertIsNone(updated["confirm"])
        self.assertIsNone(updated["gates"])
        self.assertIsNone(updated["retro"])
        self.assertIsNone(updated["prod_verify"])
        self.assertIsNone(updated["review_limit"])

        # Partial dict confirm merges only undeclared keys without mutating caller's dict.
        caller_confirm = {"承接": "关"}
        merged = apply_plan_defaults({"version": 1, "stages": [], "confirm": caller_confirm}, effective=eff)
        self.assertEqual(merged["confirm"]["承接"], "关")
        self.assertEqual(merged["confirm"]["合并进基线"], "开")
        self.assertEqual(caller_confirm, {"承接": "关"})

        # End-to-end `loop record plan` preserves explicit `confirm: null` even when personal preferences.yaml exists.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            partner_dir = home / "roles" / "搭档"
            partner_dir.mkdir(parents=True)
            (home / "preferences.yaml").write_text(
                "confirm:\n  合并进基线: 开\nretro: false\n", encoding="utf-8"
            )
            store_path = root / ".fake-forge.json"
            cfg_path = root / ".loop-config.json"
            cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["team/api"]}), encoding="utf-8")
            ff = FakeForge(store_path)
            iss = ff.create_issue("team/api", "ConfirmNullDemo", "## 需求目标\nDemo\n", "alice", labels=["loop"])
            self._seed_comment(
                ff,
                iss["ref"],
                {
                    "kind": "intake", "key": "intake", "by": "搭档", "owner": "alice",
                    "source": "用户", "repos": ["team/api"],
                    "brought": {"需求说明": "Demo", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                },
            )

            plan_file = root / "plan-confirm-null.md"
            plan_file.write_text(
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
                "confirm: null\n"
                "---\n"
                "显式清空 confirm\n",
                encoding="utf-8",
            )
            env = {k: v for k, v in os.environ.items() if k not in {"LOOP_CONFIG", "XXN_LOOP_SESSION_ROOT"}}
            env["XXN_LOOP_HOME"] = str(home)
            out, err = io.StringIO(), io.StringIO()
            with chdir(partner_dir), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out), redirect_stderr(err):
                rc = loop_mod.main(
                    ["--store", str(store_path), "--config", str(cfg_path), "record", "plan", "--issue", iss["ref"], "--file", str(plan_file)]
                )
            self.assertEqual(rc, 0, err.getvalue())
            ff.refresh()
            plan_rec = next(
                p
                for c in ff.get_issue(iss["ref"])["comments"]
                if isinstance((p := parse_comment_record(c)), dict) and p.get("key") == "plan:v1"
            )
            self.assertIn("confirm", plan_rec)
            self.assertIsNone(plan_rec["confirm"])
            self.assertIs(plan_rec["retro"], False)

    def test_blocker2_multi_repo_patrol_grace_seconds_isolated_per_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            patrol_dir = home / "roles" / "巡检"
            patrol_dir.mkdir(parents=True)
            repo_a = root / "repo-a"
            repo_b = root / "repo-b"
            (repo_a / ".xxn-loop").mkdir(parents=True)
            (repo_b / ".xxn-loop").mkdir(parents=True)
            (repo_a / ".xxn-loop" / "preferences.yaml").write_text("patrol:\n  grace_seconds: 0\n", encoding="utf-8")
            (repo_b / ".xxn-loop" / "preferences.yaml").write_text("patrol:\n  grace_seconds: 300\n", encoding="utf-8")

            store_path = root / ".fake-forge.json"
            cfg_path = root / ".loop-config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "owner": "alice",
                        "repos": ["team/A", "team/B"],
                        "repo_dirs": {"team/A": str(repo_a), "team/B": str(repo_b)},
                    }
                ),
                encoding="utf-8",
            )
            from xxn_lite_loop.write_log import JsonlWriteLogStore

            ff = FakeForge(store_path)
            wl_seed = JsonlWriteLogStore(path=home / "write-log.jsonl")
            iss_a = ff.create_issue("team/A", "RepoA", "body", "alice", labels=["loop"])
            iss_b = ff.create_issue("team/B", "RepoB", "body", "alice", labels=["loop"])
            for iss in (iss_a, iss_b):
                self._seed_comment(
                    ff,
                    iss["ref"],
                    {
                        "kind": "intake", "key": "intake", "by": "搭档", "owner": "alice",
                        "source": "用户", "repos": [iss["repo"]],
                        "brought": {"需求说明": "body", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                    },
                    wl=wl_seed,
                )
                self._seed_comment(
                    ff,
                    iss["ref"],
                    {
                        "kind": "plan",
                        "key": "plan:v1",
                        "by": "搭档",
                        "version": 1,
                        "stages": [{"id": "1", "name": "承接", "task": "承接", "done_when": ["C1"]}],
                        "gates": {"进入需求规划": "自动"},
                    },
                    wl=wl_seed,
                )
                self._seed_comment(ff, iss["ref"], {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"}, wl=wl_seed)
                self._seed_comment(
                    ff,
                    iss["ref"],
                    {
                        "kind": "brief",
                        "key": "brief:1#1",
                        "by": "调度",
                        "stage": "1",
                        "attempt": 1,
                        "session": "阶段",
                        "done_when": ["C1"],
                    },
                    wl=wl_seed,
                )

            env = {k: v for k, v in os.environ.items() if k not in {"LOOP_CONFIG", "XXN_LOOP_SESSION_ROOT"}}
            env["XXN_LOOP_HOME"] = str(home)

            # 1) Runtime hydration for `--issue team/B#1` picks repo B's 300s (not repo A's 0s);
            #    global `patrol` does not blindly load repo A's 0s into top-level config.
            args_b = loop_mod.build_parser().parse_args(
                ["--store", str(store_path), "--config", str(cfg_path), "patrol", "--issue", iss_b["ref"]]
            )
            rt_b = build_cli_runtime(args_b, env=env, cwd=patrol_dir)
            self.assertEqual(rt_b.config["patrol"]["grace_seconds"], 300)
            self.assertEqual(rt_b.config["patrol_grace_seconds"], 300)

            args_all = loop_mod.build_parser().parse_args(
                ["--store", str(store_path), "--config", str(cfg_path), "patrol"]
            )
            rt_all = build_cli_runtime(args_all, env=env, cwd=patrol_dir)
            self.assertNotIn("patrol_grace_seconds", rt_all.config)

            # 2) `loop patrol --issue team/B#1`: protected by B's 300s grace -> zero `失联` findings.
            out_b, err_b = io.StringIO(), io.StringIO()
            with chdir(patrol_dir), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_b), redirect_stderr(err_b):
                rc_b = loop_mod.main(
                    ["--store", str(store_path), "--config", str(cfg_path), "patrol", "--issue", iss_b["ref"]]
                )
            self.assertEqual(rc_b, 0, err_b.getvalue())
            res_b = json.loads(out_b.getvalue())
            self.assertEqual([f for f in res_b["findings"] if f.get("finding") == "失联"], [])

            # 3) Global `loop patrol`: A#1 flagged `失联` (grace 0s), B#1 NOT flagged (grace 300s).
            out_all, err_all = io.StringIO(), io.StringIO()
            with chdir(patrol_dir), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_all), redirect_stderr(err_all):
                rc_all = loop_mod.main(["--store", str(store_path), "--config", str(cfg_path), "patrol"])
            self.assertEqual(rc_all, 0, err_all.getvalue())
            res_all = json.loads(out_all.getvalue())
            flagged_issues = [f["issue"] for f in res_all["findings"] if f.get("finding") == "失联"]
            self.assertEqual(flagged_issues, [iss_a["ref"]])

            out_ignore, err_ignore = io.StringIO(), io.StringIO()
            with chdir(patrol_dir), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_ignore), redirect_stderr(err_ignore):
                rc_ignore = loop_mod.main(
                    ["--store", str(store_path), "--config", str(cfg_path), "patrol", "--issue", iss_b["ref"], "--ignore-grace"]
                )
            self.assertEqual(rc_ignore, 0, err_ignore.getvalue())
            self.assertIn("失联", [finding["finding"] for finding in json.loads(out_ignore.getvalue())["findings"]])

    def test_blocker3_personal_yaml_concurrency_cap_and_null_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            home.mkdir(parents=True)
            work_cwd = root / "work-cwd"
            work_cwd.mkdir(parents=True)
            store_path = work_cwd / ".fake-forge.json"
            (work_cwd / ".loop-config.json").write_text(
                json.dumps({"owner": "alice", "repos": ["team/api"]}),
                encoding="utf-8",
            )
            (home / "preferences.yaml").write_text(
                "concurrency:\n"
                "  max_mainline_sessions: 1\n"
                "  max_follow_sessions: 1\n"
                "models:\n"
                "  stage: m-stage\n"
                "  fix: m-fix\n",
                encoding="utf-8",
            )
            ff = FakeForge(store_path)
            from xxn_lite_loop.write_log import JsonlWriteLogStore
            wl_b3 = JsonlWriteLogStore(path=home / "write-log.jsonl")
            iss1 = ff.create_issue("team/api", "需求1", "body", "alice", labels=["loop"])
            iss2 = ff.create_issue("team/api", "需求2", "body", "alice", labels=["loop"])
            for iss in (iss1, iss2):
                self._seed_comment(
                    ff,
                    iss["ref"],
                    {
                        "kind": "intake", "key": "intake", "by": "搭档", "owner": "alice",
                        "source": "用户", "repos": ["team/api"],
                        "brought": {"需求说明": "body", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                    },
                    wl=wl_b3,
                )
                self._seed_comment(
                    ff,
                    iss["ref"],
                    {
                        "kind": "design",
                        "key": "design:v1",
                        "by": "搭档",
                        "version": 1,
                        "hash": "d1111111t1111111",
                        "design_hash": "d1111111",
                        "te_hash": "t1111111",
                        "origin": "issue",
                        "missing": [],
                    },
                    wl=wl_b3,
                )
                self._seed_comment(
                    ff,
                    iss["ref"],
                    {
                        "kind": "plan",
                        "key": "plan:v1",
                        "by": "搭档",
                        "version": 1,
                        "tier": "定型",
                        "retro": False,
                        "prod_verify": False,
                        "follow_group": "",
                        "redo": [],
                        "gates": {"进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
                        "confirm": {"确认开工": "关", "合并进基线": "关"},
                        "stages": [{"id": "3.1", "name": "交付 1", "task": "实现", "done_when": ["C1"]}],
                    },
                    wl=wl_b3,
                )
                self._seed_comment(ff, iss["ref"], {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"}, wl=wl_b3)
            self._seed_comment(
                ff,
                iss2["ref"],
                {
                    "kind": "confirm",
                    "key": "confirm:自动:确认开工:ask:入口:3.1:p0:r1",
                    "by": "偏好",
                    "stage": "3.1",
                    "decision": "同意",
                    "refs": ["plan:v1"],
                },
                wl=wl_b3,
            )
            self._seed_comment(
                ff,
                iss1["ref"],
                {"kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "session": "阶段", "done_when": ["C1"]},
                wl=wl_b3,
            )
            ff.set_session(f"{iss1['ref']}:brief:3.1#1", state="running")

            env = {k: v for k, v in os.environ.items() if k not in {"LOOP_CONFIG", "XXN_LOOP_SESSION_ROOT"}}
            env["XXN_LOOP_HOME"] = str(home)

            # With personal YAML cap=1: iss2 queues under `等名额`.
            out_before = io.StringIO()
            with chdir(work_cwd), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_before):
                rc_before = loop_mod.main(["--store", str(store_path), "next", "--json"])
            self.assertEqual(rc_before, 0)
            nx_before = json.loads(out_before.getvalue())
            self.assertTrue(
                any(w["issue"] == iss2["ref"] and w.get("why") == "等名额" for w in nx_before["waiting"]),
                nx_before,
            )

            # Personal YAML resets concurrency to null (unlimited) and clears models.
            (home / "preferences.yaml").write_text(
                "concurrency:\n"
                "  max_mainline_sessions: null\n"
                "  max_follow_sessions: null\n"
                "models:\n"
                "  stage: null\n"
                "  fix: ''\n",
                encoding="utf-8",
            )
            args_nx = loop_mod.build_parser().parse_args(["--store", str(store_path), "next", "--json"])
            rt = build_cli_runtime(args_nx, env=env, cwd=work_cwd)
            self.assertIsNone(rt.config.get("max_mainline_sessions"))
            self.assertIsNone(rt.config.get("max_follow_sessions"))
            self.assertEqual(rt.config.get("models", {}), {})
            self.assertIsNone(rt.config["preferences"]["concurrency"]["max_mainline_sessions"])
            self.assertIsNone(rt.config["preferences"]["concurrency"]["max_follow_sessions"])

            out_after = io.StringIO()
            with chdir(work_cwd), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_after):
                rc_after = loop_mod.main(["--store", str(store_path), "next", "--json"])
            self.assertEqual(rc_after, 0)
            nx_after = json.loads(out_after.getvalue())
            open_actions = [a for a in nx_after["actions"] if a["issue"] == iss2["ref"] and a.get("type") == "开会话"]
            self.assertEqual(len(open_actions), 1, nx_after)
            self.assertIsNone(open_actions[0].get("model"))
            self.assertFalse(any(w["issue"] == iss2["ref"] and w.get("why") == "等名额" for w in nx_after["waiting"]))

    def test_blocker4_config_check_and_doctor_catch_mapped_repo_and_explicit_json_violations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            partner_dir = home / "roles" / "搭档"
            partner_dir.mkdir(parents=True)
            biz_repo = root / "biz-repo"
            (biz_repo / ".xxn-loop").mkdir(parents=True)
            (biz_repo / ".xxn-loop" / "preferences.yaml").write_text("models:\n  stage: forbidden-in-repo\n", encoding="utf-8")

            # Auto-discovered `<loop_home>/.loop-config.json` with `repo_dirs` mapping (no `--repo-dir` passed).
            (home / ".loop-config.json").write_text(
                json.dumps({"owner": "alice", "repos": ["team/api"], "repo_dirs": {"team/api": str(biz_repo)}}),
                encoding="utf-8",
            )
            env = {k: v for k, v in os.environ.items() if k not in {"LOOP_CONFIG", "XXN_LOOP_SESSION_ROOT"}}
            env["XXN_LOOP_HOME"] = str(home)

            out_chk = io.StringIO()
            with chdir(partner_dir), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_chk):
                rc_chk = loop_mod.main(["config", "check", "--json"])
            self.assertEqual(rc_chk, 1)
            p_chk = json.loads(out_chk.getvalue())
            self.assertFalse(p_chk["ok"])
            self.assertTrue(any("models" in e for e in p_chk["config_errors"]), p_chk)

            out_doc_repo = io.StringIO()
            with (
                chdir(partner_dir),
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(doctor_mod, "probe_cli_tools", return_value={"git": True, "uv": True, "gh": True, "glab": False}),
                redirect_stdout(out_doc_repo),
            ):
                rc_doc_repo = loop_mod.main(["doctor", "--json"])
            self.assertEqual(rc_doc_repo, 1)
            rep_doc_repo = json.loads(out_doc_repo.getvalue())
            self.assertFalse(rep_doc_repo["ok"])
            pref_chk = next(c for c in rep_doc_repo["checks"] if c["name"] == "preferences")
            self.assertFalse(pref_chk["ok"])
            self.assertIn("models", pref_chk["error"])

            # Explicit `--config` JSON with legacy preference key `confirm` must fail both `config check --json` and `doctor --json`
            # and clearly name the key and `preferences.yaml`.
            bad_exp_cfg = root / "bad-explicit.json"
            bad_exp_cfg.write_text(
                json.dumps({"owner": "alice", "repos": ["team/api"], "confirm": {"合并主分支": "关"}}),
                encoding="utf-8",
            )
            out_exp_chk = io.StringIO()
            with chdir(partner_dir), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_exp_chk):
                rc_exp_chk = loop_mod.main(["--config", str(bad_exp_cfg), "config", "check", "--json"])
            self.assertEqual(rc_exp_chk, 1)
            p_exp_chk = json.loads(out_exp_chk.getvalue())
            self.assertFalse(p_exp_chk["ok"])
            self.assertTrue(any("confirm" in e and "preferences.yaml" in e for e in p_exp_chk["config_errors"]), p_exp_chk)

            out_exp_doc = io.StringIO()
            with (
                chdir(partner_dir),
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(doctor_mod, "probe_cli_tools", return_value={"git": True, "uv": True, "gh": True, "glab": False}),
                redirect_stdout(out_exp_doc),
            ):
                rc_exp_doc = loop_mod.main(["--config", str(bad_exp_cfg), "doctor", "--json"])
            self.assertEqual(rc_exp_doc, 1)
            rep_exp_doc = json.loads(out_exp_doc.getvalue())
            self.assertFalse(rep_exp_doc["ok"])
            cfg_chk = next(c for c in rep_exp_doc["checks"] if c["name"] == "config")
            self.assertFalse(cfg_chk["ok"])
            self.assertIn("confirm", cfg_chk["error"])
            self.assertIn("preferences.yaml", cfg_chk["error"])

    def test_blocker5_unhashable_yaml_values_raise_validation_error_and_produce_json(self) -> None:
        parsed_pool = parse_preferences_yaml("models: {stage: [m1, m2]}\n", scope="personal")
        self.assertEqual(parsed_pool["models"]["stage"], (ModelCandidate("m1"), ModelCandidate("m2")))

        bad_docs = (
            "confirm: {承接: [开, 关]}\n",
            "confirm: {承接: {a: 1}}\n",
            "gates: {进入阶段交付: [停, 自动]}\n",
            "gates: {进入阶段交付: {a: 1}}\n",
            "models: {stage: [m1, [m2]]}\n",
            "models: {stage: {a: 1}}\n",
            "patrol: {grace_seconds: [10]}\n",
            "follow: {work_hours: [9, 18]}\n",
            "concurrency: {max_mainline_sessions: {a: 1}}\n",
        )
        for doc in bad_docs:
            with self.subTest(doc=doc):
                with self.assertRaises(ValidationError):
                    parse_preferences_yaml(doc, scope="personal")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "bad-yaml-home"
            home.mkdir(parents=True)
            (home / "preferences.yaml").write_text("confirm: {承接: [开, 关]}\n", encoding="utf-8")
            missing_cfg = root / "missing.json"
            env = {k: v for k, v in os.environ.items() if k not in {"LOOP_CONFIG", "XXN_LOOP_SESSION_ROOT"}}
            env["XXN_LOOP_HOME"] = str(home)

            out_chk = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_chk):
                rc_chk = loop_mod.main(["config", "check", "--json"])
            self.assertEqual(rc_chk, 1)
            p_chk = json.loads(out_chk.getvalue())
            self.assertFalse(p_chk["ok"])
            self.assertTrue(p_chk["config_errors"])

            out_doc = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(doctor_mod, "probe_cli_tools", return_value={"git": True, "uv": True, "gh": True, "glab": False}),
                redirect_stdout(out_doc),
            ):
                rc_doc = loop_mod.main(["--config", str(missing_cfg), "doctor", "--json"])
            self.assertEqual(rc_doc, 1)
            rep_doc = json.loads(out_doc.getvalue())
            self.assertFalse(rep_doc["ok"])
            pref_chk = next(c for c in rep_doc["checks"] if c["name"] == "preferences")
            self.assertFalse(pref_chk["ok"])

    def test_blocker6_utf16_hints_md_does_not_break_next_and_reports_clean_json_in_config_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "utf16-home"
            home.mkdir(parents=True)
            biz_repo = root / "biz-repo"
            (biz_repo / ".xxn-loop").mkdir(parents=True)
            # Save both personal and repo hints.md in UTF-16 (non-UTF-8).
            (home / "hints.md").write_text("个人提示词 UTF-16\n", encoding="utf-16")
            (biz_repo / ".xxn-loop" / "hints.md").write_text("工程提示词 UTF-16\n", encoding="utf-16")

            store_path = root / ".fake-forge.json"
            cfg_path = root / ".loop-config.json"
            cfg_path.write_text(
                json.dumps({"owner": "alice", "repos": ["team/api"], "repo_dirs": {"team/api": str(biz_repo)}}),
                encoding="utf-8",
            )
            FakeForge(store_path).save()
            env = {k: v for k, v in os.environ.items() if k not in {"LOOP_CONFIG", "XXN_LOOP_SESSION_ROOT"}}
            env["XXN_LOOP_HOME"] = str(home)

            # 1) `loop next --json` succeeds without crashing on UTF-16 hints.md.
            out_nx, err_nx = io.StringIO(), io.StringIO()
            with chdir(root), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_nx), redirect_stderr(err_nx):
                rc_nx = loop_mod.main(["--store", str(store_path), "--config", str(cfg_path), "next", "--json"])
            self.assertEqual(rc_nx, 0, err_nx.getvalue())
            nx_data = json.loads(out_nx.getvalue())
            self.assertIn("actions", nx_data)

            # 2) `loop config check --json` outputs valid JSON with `ok=False`, `hints_errors` non-empty, `rc=1`.
            out_chk = io.StringIO()
            with chdir(root), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_chk):
                rc_chk = loop_mod.main(["--config", str(cfg_path), "config", "check", "--json"])
            self.assertEqual(rc_chk, 1)
            p_chk = json.loads(out_chk.getvalue())
            self.assertFalse(p_chk["ok"])
            self.assertEqual(len(p_chk["hints_errors"]), 2, p_chk["hints_errors"])
            self.assertTrue(all("UTF-8" in e for e in p_chk["hints_errors"]))

    def test_note2_windows_reserved_device_name_edge_forms_rejected(self) -> None:
        edge_paths = [
            "methods/CON .txt",
            "templates/nul .md",
            "methods/COM\u00b9.txt",
            "templates/com\u00b2.md",
            "handoff/COM\u00b3",
            "methods/LPT\u00b9.txt",
            "templates/lpt\u00b2.yaml",
            "handoff/LPT\u00b3 .md",
        ]
        for p in edge_paths:
            with self.subTest(path=p):
                errs = validate_asset_rel_paths([p])
                self.assertTrue(errs, f"expected reserved device violation for {p!r}")

        if os.name != "nt":
            with tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp) / "edge-home"
                (home / "skills").mkdir(parents=True)
                (home / "skills" / "CON .txt").write_text("bad\n", encoding="utf-8")
                (home / "skills" / "COM\u00b9.txt").write_text("bad\n", encoding="utf-8")
                errs = validate_loop_home_layout(home)
                self.assertEqual(len(errs), 2, errs)
                joined = "\n".join(errs)
                self.assertIn("CON .txt", joined)
                self.assertIn("COM\u00b9.txt", joined)

    def test_r2_blocker1_utf16_hints_md_allows_brief_action_and_fails_config_check(self) -> None:
        from xxn_lite_loop import messages as messages_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "utf16-brief-home"
            sched_dir = home / "roles" / "调度"
            sched_dir.mkdir(parents=True)
            biz_repo = root / "biz-repo"
            (biz_repo / ".xxn-loop").mkdir(parents=True)
            (home / "hints.md").write_text("个人提示词 UTF-16\n", encoding="utf-16")
            (biz_repo / ".xxn-loop" / "hints.md").write_text("工程提示词 UTF-16\n", encoding="utf-16")

            self.assertEqual(messages_mod.load_hints(repo_dir=biz_repo, loop_home=home), [])

            store_path = root / ".fake-forge.json"
            cfg_path = root / ".loop-config.json"
            cfg_path.write_text(
                json.dumps({"owner": "alice", "repos": ["team/api"], "repo_dirs": {"team/api": str(biz_repo)}}),
                encoding="utf-8",
            )
            ff = FakeForge(store_path)
            from xxn_lite_loop.write_log import JsonlWriteLogStore
            wl_utf16 = JsonlWriteLogStore(path=home / "write-log.jsonl")
            iss = ff.create_issue("team/api", "简报 UTF-16 提示词回归", "body", "alice", labels=["loop"])
            self._seed_comment(
                ff,
                iss["ref"],
                {
                    "kind": "intake", "key": "intake", "by": "搭档", "owner": "alice",
                    "source": "用户", "repos": ["team/api"],
                    "brought": {"需求说明": "body", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                },
                wl=wl_utf16,
            )
            self._seed_comment(
                ff,
                iss["ref"],
                {
                    "kind": "design",
                    "key": "design:v1",
                    "by": "搭档",
                    "version": 1,
                    "hash": "d1111111t1111111",
                    "design_hash": "d1111111",
                    "te_hash": "t1111111",
                    "origin": "issue",
                    "missing": [],
                },
                wl=wl_utf16,
            )
            self._seed_comment(
                ff,
                iss["ref"],
                {
                    "kind": "plan",
                    "key": "plan:v1",
                    "by": "搭档",
                    "version": 1,
                    "tier": "定型",
                    "retro": False,
                    "prod_verify": False,
                    "follow_group": "",
                    "redo": [],
                    "gates": {"进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
                    "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付 1", "task": "实现", "done_when": ["C1"]}],
                },
                wl=wl_utf16,
            )
            self._seed_comment(ff, iss["ref"], {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"}, wl=wl_utf16)
            self._seed_comment(
                ff,
                iss["ref"],
                {
                    "kind": "confirm",
                    "key": "confirm:自动:确认开工:ask:入口:3.1:p0:r1",
                    "by": "偏好",
                    "stage": "3.1",
                    "decision": "同意",
                    "refs": ["plan:v1"],
                },
                wl=wl_utf16,
            )

            env = {k: v for k, v in os.environ.items() if k not in {"LOOP_CONFIG", "XXN_LOOP_SESSION_ROOT"}}
            env["XXN_LOOP_HOME"] = str(home)

            # 1) `loop next --json` emits the open action cleanly.
            out_nx, err_nx = io.StringIO(), io.StringIO()
            with chdir(sched_dir), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_nx), redirect_stderr(err_nx):
                rc_nx = loop_mod.main(["--store", str(store_path), "--config", str(cfg_path), "next", "--json"])
            self.assertEqual(rc_nx, 0, err_nx.getvalue())
            nx_data = json.loads(out_nx.getvalue())
            open_actions = [a for a in nx_data["actions"] if a["issue"] == iss["ref"] and a.get("type") == "开会话"]
            self.assertEqual(len(open_actions), 1, nx_data)
            action_key = open_actions[0]["key"]

            # 2) `loop brief --action <key>` renders & commits brief with rc=0 despite UTF-16 hints.md.
            out_br, err_br = io.StringIO(), io.StringIO()
            with chdir(sched_dir), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_br), redirect_stderr(err_br):
                rc_br = loop_mod.main(
                    ["--store", str(store_path), "--config", str(cfg_path), "brief", "--action", action_key]
                )
            self.assertEqual(rc_br, 0, err_br.getvalue())
            br_data = json.loads(out_br.getvalue())
            self.assertEqual(br_data.get("key"), "brief:3.1#1", br_data)

            # 3) `loop config check --json` still strictly diagnoses both UTF-16 hints.md files.
            out_chk = io.StringIO()
            with chdir(sched_dir), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_chk):
                rc_chk = loop_mod.main(["--config", str(cfg_path), "config", "check", "--json"])
            self.assertEqual(rc_chk, 1)
            p_chk = json.loads(out_chk.getvalue())
            self.assertFalse(p_chk["ok"])
            self.assertEqual(len(p_chk["hints_errors"]), 2, p_chk["hints_errors"])
            self.assertTrue(all("UTF-8" in e for e in p_chk["hints_errors"]))

    def test_r2_blocker2_patrol_prevalidates_all_repos_and_preserves_partial_commit_on_validation_error(self) -> None:
        from xxn_lite_loop import commands_session as cs_mod
        from xxn_lite_loop.write_ops import CommitStageError, _resolve_write_log

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "patrol-precheck-home"
            patrol_dir = home / "roles" / "巡检"
            patrol_dir.mkdir(parents=True)
            repo_a = root / "repo-a"
            repo_b = root / "repo-b"
            (repo_a / ".xxn-loop").mkdir(parents=True)
            (repo_b / ".xxn-loop").mkdir(parents=True)
            (repo_a / ".xxn-loop" / "preferences.yaml").write_text("patrol:\n  grace_seconds: 0\n", encoding="utf-8")
            (repo_b / ".xxn-loop" / "preferences.yaml").write_text("models:\n  stage: forbidden-in-repo\n", encoding="utf-8")

            store_path = root / ".fake-forge.json"
            cfg_path = root / ".loop-config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "owner": "alice",
                        "repos": ["team/A", "team/B"],
                        "repo_dirs": {"team/A": str(repo_a), "team/B": str(repo_b)},
                    }
                ),
                encoding="utf-8",
            )
            ff = FakeForge(store_path)
            from xxn_lite_loop.write_log import JsonlWriteLogStore
            wl_pat = JsonlWriteLogStore(path=home / "write-log.jsonl")
            iss_a = ff.create_issue("team/A", "RepoA", "body", "alice", labels=["loop"])
            iss_b = ff.create_issue("team/B", "RepoB", "body", "alice", labels=["loop"])
            for iss in (iss_a, iss_b):
                self._seed_comment(
                    ff,
                    iss["ref"],
                    {
                        "kind": "intake", "key": "intake", "by": "搭档", "owner": "alice",
                        "source": "用户", "repos": [iss["repo"]],
                        "brought": {"需求说明": "body", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                    },
                    wl=wl_pat,
                )
                self._seed_comment(
                    ff,
                    iss["ref"],
                    {
                        "kind": "plan",
                        "key": "plan:v1",
                        "by": "搭档",
                        "version": 1,
                        "stages": [{"id": "1", "name": "承接", "task": "承接", "done_when": ["C1"]}],
                        "gates": {"进入需求规划": "自动"},
                    },
                    wl=wl_pat,
                )
                self._seed_comment(ff, iss["ref"], {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"}, wl=wl_pat)
                self._seed_comment(
                    ff,
                    iss["ref"],
                    {"kind": "brief", "key": "brief:1#1", "by": "调度", "stage": "1", "attempt": 1, "session": "阶段", "done_when": ["C1"]},
                    wl=wl_pat,
                )

            env = {k: v for k, v in os.environ.items() if k not in {"LOOP_CONFIG", "XXN_LOOP_SESSION_ROOT"}}
            env["XXN_LOOP_HOME"] = str(home)

            refs = [iss_a["ref"], iss_b["ref"]]
            initial_comments = [ff.get_issue(ref)["comments"] for ref in refs]
            with chdir(patrol_dir), mock.patch.dict(os.environ, env, clear=True):
                wl_store = _resolve_write_log(None, forge=ff)
                initial_wl_entries = wl_store.load_all_entries()
                for flags in ([], ["--ignore-grace"]):
                    with self.subTest(flags=flags):
                        out_fail, err_fail = io.StringIO(), io.StringIO()
                        with redirect_stdout(out_fail), redirect_stderr(err_fail):
                            rc_fail = loop_mod.main(["--store", str(store_path), "--config", str(cfg_path), "patrol", *flags])
                        self.assertEqual(rc_fail, 1, out_fail.getvalue())
                        self.assertIn("models", err_fail.getvalue())
                        ff.refresh()
                        self.assertEqual([ff.get_issue(ref)["comments"] for ref in refs], initial_comments)
                        self.assertEqual(wl_store.load_all_entries(), initial_wl_entries)

            import xxn_lite_loop.patrol as patrol_mod

            # 2) If a ValidationError happens mid-loop AFTER repo A committed a finding, partial-commit contract (rc=4) fires.
            (repo_b / ".xxn-loop" / "preferences.yaml").write_text("patrol:\n  grace_seconds: 300\n", encoding="utf-8")
            orig_reconcile = patrol_mod.reconcile_issue_with_state

            def _boom_on_b(iss_obj: Any, *args: Any, **kwargs: Any) -> Any:
                if iss_obj.get("ref") == iss_b["ref"]:
                    raise ValidationError("模拟巡检中途仓 B 校验失败")
                return orig_reconcile(iss_obj, *args, **kwargs)

            out_part, err_part = io.StringIO(), io.StringIO()
            with (
                chdir(patrol_dir),
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(patrol_mod, "reconcile_issue_with_state", side_effect=_boom_on_b),
                redirect_stdout(out_part),
                redirect_stderr(err_part),
            ):
                rc_part = loop_mod.main(["--store", str(store_path), "--config", str(cfg_path), "patrol"])
            self.assertEqual(rc_part, 4, err_part.getvalue())
            part_payload = json.loads(out_part.getvalue())
            self.assertEqual(part_payload["exit_code"], 4)
            self.assertEqual(part_payload["issue"], iss_b["ref"])
            self.assertTrue(part_payload["recovery"])
            committed = part_payload["committed_entries"]
            self.assertTrue(committed, part_payload)
            self.assertTrue(all(e["issue"] == iss_a["ref"] for e in committed), committed)
            self.assertTrue(any("失联" in e["key"] for e in committed), committed)

            # Direct `cmd_patrol` check: raises CommitStageError(exit_code=4) with committed_entries and recovery.
            ff2 = FakeForge(root / ".fake-forge-2.json")
            (home / "write-log.jsonl").unlink(missing_ok=True)
            wl_pat2 = JsonlWriteLogStore(path=home / "write-log.jsonl")
            iss_a2 = ff2.create_issue("team/A", "RepoA2", "body", "alice", labels=["loop"])
            iss_b2 = ff2.create_issue("team/B", "RepoB2", "body", "alice", labels=["loop"])
            for iss in (iss_a2, iss_b2):
                self._seed_comment(
                    ff2,
                    iss["ref"],
                    {
                        "kind": "intake", "key": "intake", "by": "搭档", "owner": "alice",
                        "source": "用户", "repos": [iss["repo"]],
                        "brought": {"需求说明": "body", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                    },
                    wl=wl_pat2,
                )
                self._seed_comment(
                    ff2,
                    iss["ref"],
                    {
                        "kind": "plan",
                        "key": "plan:v1",
                        "by": "搭档",
                        "version": 1,
                        "stages": [{"id": "1", "name": "承接", "task": "承接", "done_when": ["C1"]}],
                        "gates": {"进入需求规划": "自动"},
                    },
                    wl=wl_pat2,
                )
                self._seed_comment(ff2, iss["ref"], {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"}, wl=wl_pat2)
                self._seed_comment(
                    ff2,
                    iss["ref"],
                    {"kind": "brief", "key": "brief:1#1", "by": "调度", "stage": "1", "attempt": 1, "session": "阶段", "done_when": ["C1"]},
                    wl=wl_pat2,
                )
            args_p = loop_mod.build_parser().parse_args(["--store", str(root / ".fake-forge-2.json"), "--config", str(cfg_path), "patrol"])
            rt = build_cli_runtime(args_p, env=env, cwd=patrol_dir)

            def _boom_on_b2(iss_obj: Any, *args: Any, **kwargs: Any) -> Any:
                if iss_obj.get("ref") == iss_b2["ref"]:
                    raise ValidationError("直接校验中途异常")
                return orig_reconcile(iss_obj, *args, **kwargs)

            with (
                chdir(patrol_dir),
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(patrol_mod, "reconcile_issue_with_state", side_effect=_boom_on_b2),
            ):
                with self.assertRaises(CommitStageError) as cm:
                    patrol_mod.cmd_patrol(args_p, rt.forge, rt.config)
            self.assertEqual(cm.exception.exit_code, 4)
            self.assertTrue(cm.exception.recovery)
            direct_committed = cm.exception.details["committed_entries"]
            self.assertTrue(direct_committed)
            self.assertTrue(all(e["issue"] == iss_a2["ref"] for e in direct_committed), direct_committed)
            self.assertTrue(any("失联" in e["key"] for e in direct_committed), direct_committed)

    def test_r2_blocker3_config_show_check_and_doctor_cover_cwd_repo_and_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "multi-repo-home"
            partner_dir = home / "roles" / "搭档"
            partner_dir.mkdir(parents=True)

            repo_a = root / "repo-a"
            repo_b = root / "repo-b"
            (repo_a / ".xxn-loop").mkdir(parents=True)
            (repo_b / ".xxn-loop").mkdir(parents=True)
            (repo_a / ".xxn-loop" / "preferences.yaml").write_text("patrol:\n  grace_seconds: 0\n", encoding="utf-8")
            (repo_b / ".xxn-loop" / "preferences.yaml").write_text(
                "patrol:\n  grace_seconds: 300\nretro: false\n", encoding="utf-8"
            )

            cfg_path = home / ".loop-config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "owner": "alice",
                        "repos": ["team/A", "team/B"],
                        "repo_dirs": {"team/A": str(repo_a), "team/B": str(repo_b)},
                    }
                ),
                encoding="utf-8",
            )
            env = {k: v for k, v in os.environ.items() if k not in {"LOOP_CONFIG", "XXN_LOOP_SESSION_ROOT"}}
            env["XXN_LOOP_HOME"] = str(home)

            # 1) From repo B root: `loop config show --json` & `plan-defaults --json` pick repo B (300s, retro=False).
            out_show_b = io.StringIO()
            with chdir(repo_b), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_show_b):
                rc_show_b = loop_mod.main(["config", "show", "--json"])
            self.assertEqual(rc_show_b, 0)
            p_show_b = json.loads(out_show_b.getvalue())
            self.assertEqual(Path(p_show_b["repo_dir"]).resolve(), repo_b.resolve())
            self.assertEqual(p_show_b["effective"]["patrol"]["grace_seconds"], 300)

            out_pd_b = io.StringIO()
            with chdir(repo_b), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_pd_b):
                rc_pd_b = loop_mod.main(["config", "plan-defaults", "--json"])
            self.assertEqual(rc_pd_b, 0)
            p_pd_b = json.loads(out_pd_b.getvalue())
            self.assertEqual(Path(p_pd_b["repo_dir"]).resolve(), repo_b.resolve())
            self.assertIs(p_pd_b["plan_defaults"]["retro"], False)

            # Role dir inside `<loop_home>` still shows personal/default layer (repo_dir=None, 120s).
            out_show_role = io.StringIO()
            with chdir(partner_dir), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_show_role):
                rc_show_role = loop_mod.main(["config", "show", "--json"])
            self.assertEqual(rc_show_role, 0)
            p_show_role = json.loads(out_show_role.getvalue())
            self.assertIsNone(p_show_role["repo_dir"])
            self.assertEqual(p_show_role["effective"]["patrol"]["grace_seconds"], 120)

            # 2) Separate local git worktree of repo B (with `.git` file) containing illegal `models` in `.xxn-loop/preferences.yaml`.
            wt_b = root / "repo-b-worktree"
            wt_b_sub = wt_b / "pkg" / "sub"
            (wt_b / ".xxn-loop").mkdir(parents=True)
            wt_b_sub.mkdir(parents=True)
            (wt_b / ".git").write_text(f"gitdir: {repo_b}/.git/worktrees/repo-b-worktree\n", encoding="utf-8")
            (wt_b / ".xxn-loop" / "preferences.yaml").write_text("models:\n  stage: forbidden-in-wt\n", encoding="utf-8")

            for work_dir in (wt_b, wt_b_sub):
                with self.subTest(work_dir=str(work_dir)):
                    out_chk_wt = io.StringIO()
                    with chdir(work_dir), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_chk_wt):
                        rc_chk_wt = loop_mod.main(["config", "check", "--json"])
                    self.assertEqual(rc_chk_wt, 1)
                    p_chk_wt = json.loads(out_chk_wt.getvalue())
                    self.assertFalse(p_chk_wt["ok"])
                    self.assertEqual(Path(p_chk_wt["repo_dir"]).resolve(), wt_b.resolve())
                    self.assertIsNone(p_chk_wt["effective"])
                    self.assertEqual(p_chk_wt["sources"], {})
                    self.assertTrue(
                        any("models" in e and str(wt_b.resolve()) in e for e in p_chk_wt["config_errors"]),
                        p_chk_wt,
                    )

            # 3) `loop doctor --json` from that worktree also catches the illegal `.xxn-loop/preferences.yaml`.
            out_doc_wt = io.StringIO()
            with (
                chdir(wt_b),
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(doctor_mod, "probe_cli_tools", return_value={"git": True, "uv": True, "gh": True, "glab": False}),
                redirect_stdout(out_doc_wt),
            ):
                rc_doc_wt = loop_mod.main(["doctor", "--json"])
            self.assertEqual(rc_doc_wt, 1)
            rep_doc_wt = json.loads(out_doc_wt.getvalue())
            self.assertFalse(rep_doc_wt["ok"])
            pref_chk = next(c for c in rep_doc_wt["checks"] if c["name"] == "preferences")
            self.assertFalse(pref_chk["ok"])
            self.assertIn("models", pref_chk["error"])
            self.assertIn(str(wt_b.resolve()), pref_chk["error"])

    def test_default_loop_worktree_config_discovery_and_runtime_repo_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            role = home / "roles" / "搭档"
            issue_dir = home / "work" / "team+B-1"
            unit_dir = issue_dir / "3.1#1"
            worktree = unit_dir / "team+B"
            worktree_subdir = worktree / "src" / "pkg"
            repo_a, repo_b = root / "repo-a", root / "repo-b"
            bad_yaml = "models:\n  stage: forbidden-in-repo\n"

            subprocess.run(["git", "init", "--quiet", str(repo_b)], check=True, capture_output=True)
            git_b = ["git", "-C", str(repo_b)]
            subprocess.run(
                [*git_b, "-c", "user.name=Loop Test", "-c", "user.email=loop@example.test",
                 "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={root / 'no-hooks'}",
                 "commit", "--quiet", "--allow-empty", "-m", "Initialize fixture"],
                check=True, capture_output=True,
            )
            unit_dir.mkdir(parents=True)
            subprocess.run([*git_b, "worktree", "add", "--quiet", "--detach", str(worktree), "HEAD"], check=True, capture_output=True)
            self.assertTrue((worktree / ".git").is_file())
            worktree_subdir.mkdir(parents=True)

            for directory, contents in (
                (repo_a, "patrol:\n  grace_seconds: 0\n"), (repo_b, "patrol:\n  grace_seconds: 60\n"),
                (worktree, bad_yaml), (role, bad_yaml), (issue_dir, bad_yaml), (unit_dir, bad_yaml),
            ):
                dot_loop = directory / ".xxn-loop"
                dot_loop.mkdir(parents=True)
                (dot_loop / "preferences.yaml").write_text(contents, encoding="utf-8")

            cfg_path = home / ".loop-config.json"
            cfg = {"owner": "alice", "repos": ["team/A", "team/B"], "repo_dirs": {"team/A": str(repo_a), "team/B": str(repo_b)}}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            env = {"XXN_LOOP_HOME": str(home)}

            def run_json(cwd: Path, *args: str) -> tuple[int, dict[str, Any]]:
                out = io.StringIO()
                with (
                    chdir(cwd), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out),
                    mock.patch.object(doctor_mod, "probe_cli_tools", return_value={"git": True, "uv": True, "gh": True, "glab": False}),
                ):
                    rc = loop_mod.main([*args, "--json"])
                return rc, json.loads(out.getvalue())

            worktree_pref = worktree / ".xxn-loop" / "preferences.yaml"
            for cwd in (worktree, worktree_subdir):
                with self.subTest(cwd=cwd):
                    rc, checked = run_json(cwd, "config", "check")
                    self.assertEqual(rc, 1, checked)
                    self.assertFalse(checked["ok"])
                    self.assertEqual(Path(checked["repo_dir"]), worktree.resolve())
                    self.assertTrue(any("models" in error and str(worktree_pref.resolve()) in error for error in checked["config_errors"]))

                    rc, doctor = run_json(cwd, "doctor")
                    self.assertEqual(rc, 1, doctor)
                    self.assertFalse(doctor["ok"])
                    prefs = next(check for check in doctor["checks"] if check["name"] == "preferences")
                    failed = [repo for repo in prefs["repo_preferences"] if not repo["ok"]]
                    self.assertEqual([Path(repo["path"]) for repo in failed], [worktree_pref.resolve()])
                    self.assertIn("models", failed[0]["error"])

            cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["team/A", "team/B"]}), encoding="utf-8")
            rc, unmapped = run_json(worktree, "config", "check")
            self.assertEqual(rc, 1, unmapped)
            self.assertFalse(unmapped["ok"])
            self.assertEqual(Path(unmapped["repo_dir"]), worktree.resolve())
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

            worktree_pref.write_text("patrol:\n  grace_seconds: 300\nretro: false\n", encoding="utf-8")
            rc, shown = run_json(worktree, "config", "show")
            self.assertEqual(rc, 0, shown)
            self.assertEqual(Path(shown["repo_dir"]), worktree.resolve())
            self.assertEqual(shown["effective"]["patrol"]["grace_seconds"], 300)
            rc, checked = run_json(worktree_subdir, "config", "check")
            self.assertEqual(rc, 0, checked)
            self.assertEqual(checked["effective"]["patrol"]["grace_seconds"], 300)
            self.assertEqual(Path(checked["sources"]["repo_yaml"]["path"]), worktree_pref.resolve())
            rc, defaults = run_json(worktree_subdir, "config", "plan-defaults")
            self.assertEqual(rc, 0, defaults)
            self.assertEqual(Path(defaults["repo_dir"]), worktree.resolve())
            self.assertIs(defaults["plan_defaults"]["retro"], False)

            empty_checkout = unit_dir / "team+empty" / "src"
            empty_checkout.mkdir(parents=True)
            for cwd in (role, issue_dir, unit_dir, empty_checkout):
                with self.subTest(cwd=cwd):
                    rc, checked = run_json(cwd, "config", "check")
                    self.assertEqual(rc, 0, checked)
                    self.assertIsNone(checked["repo_dir"])

            parser = loop_mod.build_parser()
            runtime_args = ["--store", str(root / "forge.json"), "--config", str(cfg_path), "patrol"]
            for cwd, issue, expected_grace in (
                (worktree_subdir, "team/B#1", 300), (worktree_subdir, "team/A#1", 0),
                (worktree_subdir, None, None), (role, None, None), (role, "team/B#1", 60),
            ):
                with self.subTest(cwd=cwd, issue=issue):
                    args = parser.parse_args([*runtime_args, *(["--issue", issue] if issue else [])])
                    runtime = build_cli_runtime(args, env=env, cwd=cwd)
                    self.assertEqual(runtime.config.get("patrol_grace_seconds"), expected_grace)


class TestV401TwelveSlotModelCandidatePool(unittest.TestCase):
    def test_te1_valid_12_slots_candidate_pools_idempotency_and_cli_show_check(self) -> None:
        yaml_text = (
            "models:\n"
            "  stage: [s-primary, s-fallback]\n"
            "  intake:\n"
            "    - model: in-deep\n"
            "      use: 深度可行性与波及面评估\n"
            "    - in-backup\n"
            "  planning:\n"
            "  - model: plan-a\n"
            "    use: null\n"
            "  - model: plan-b\n"
            "    use: ~\n"
            "  - model: plan-c\n"
            "    use: NULL\n"
            "  delivery: '  deliv-single  '\n"
            "  verification: [only-verify]\n"
            "  release: null\n"
            "  fix: '   '\n"
            "  ruling: [{model: rule-a, use: 终局裁决}, rule-b]\n"
            "  follow: follow-m\n"
            "  retro: null\n"
            "  patrol: [pat-a, pat-b]\n"
            "  scheduler:\n"
            "    - model: sched-main\n"
            "      use: 调度主控\n"
            "    - sched-backup\n"
            "  partner: null\n"
        )
        parsed = parse_preferences_yaml(yaml_text, scope="personal")
        self.assertNotIn("partner", parsed["models"])
        self.assertEqual(parsed["models"]["stage"], (ModelCandidate("s-primary"), ModelCandidate("s-fallback")))
        self.assertEqual(
            parsed["models"]["intake"],
            (ModelCandidate("in-deep", "深度可行性与波及面评估"), ModelCandidate("in-backup")),
        )
        self.assertEqual(
            parsed["models"]["planning"],
            (ModelCandidate("plan-a", None), ModelCandidate("plan-b", None), ModelCandidate("plan-c", None)),
        )
        self.assertEqual(parsed["models"]["delivery"], "deliv-single")
        self.assertEqual(parsed["models"]["verification"], (ModelCandidate("only-verify"),))
        self.assertIsNone(parsed["models"]["release"])
        self.assertIsNone(parsed["models"]["fix"])
        self.assertEqual(
            parsed["models"]["ruling"],
            (ModelCandidate("rule-a", "终局裁决"), ModelCandidate("rule-b")),
        )

        revalidated = validate_preferences_mapping(parsed, scope="personal")
        self.assertEqual(revalidated, parsed)

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "loop-home"
            home.mkdir(parents=True)
            (home / "preferences.yaml").write_text(yaml_text, encoding="utf-8")
            layered = resolve_layered_config(loop_home=home)
            eff = layered.effective
            self.assertEqual(tuple(eff.models.keys()), MODEL_ROLE_KEYS)
            eff_dict = eff.to_dict()
            self.assertEqual(tuple(eff_dict["models"].keys()), MODEL_ROLE_KEYS)
            self.assertEqual(eff_dict["models"]["delivery"], "deliv-single")
            self.assertEqual(eff_dict["models"]["verification"], [{"model": "only-verify"}])
            self.assertEqual(
                eff_dict["models"]["planning"],
                [{"model": "plan-a"}, {"model": "plan-b"}, {"model": "plan-c"}],
            )
            self.assertEqual(
                eff_dict["models"]["intake"],
                [{"model": "in-deep", "use": "深度可行性与波及面评估"}, {"model": "in-backup"}],
            )
            self.assertIsNone(eff_dict["models"]["fix"])
            self.assertEqual(
                validate_preferences_mapping({"models": eff_dict["models"]}, scope="personal")["models"],
                eff.models,
            )

            rt_cfg: dict[str, Any] = {"owner": "alice", "repos": ["team/api"]}
            hydrate_runtime_config(rt_cfg, config_explicit=False, env={"XXN_LOOP_HOME": str(home)})
            self.assertEqual(rt_cfg["models"]["delivery"], "deliv-single")
            self.assertEqual(rt_cfg["models"]["verification"], [{"model": "only-verify"}])
            self.assertEqual(
                rt_cfg["models"]["intake"],
                [{"model": "in-deep", "use": "深度可行性与波及面评估"}, {"model": "in-backup"}],
            )
            self.assertNotIn("fix", rt_cfg["models"])
            self.assertNotIn("release", rt_cfg["models"])
            json.dumps(rt_cfg, ensure_ascii=False)

            env = {k: v for k, v in os.environ.items() if k not in {"LOOP_CONFIG", "XXN_LOOP_SESSION_ROOT"}}
            env["XXN_LOOP_HOME"] = str(home)
            out_show = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_show):
                rc_show = loop_mod.main(["config", "show", "--json"])
            self.assertEqual(rc_show, 0)
            shown = json.loads(out_show.getvalue())
            self.assertEqual(tuple(shown["effective"]["models"].keys()), MODEL_ROLE_KEYS)
            self.assertEqual(shown["effective"]["models"]["intake"][0]["use"], "深度可行性与波及面评估")

            out_chk = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_chk):
                rc_chk = loop_mod.main(["config", "check", "--json"])
            self.assertEqual(rc_chk, 0)
            checked = json.loads(out_chk.getvalue())
            self.assertTrue(checked["ok"])
            self.assertEqual(tuple(checked["effective"]["models"].keys()), MODEL_ROLE_KEYS)

    def test_te1_invalid_slots_candidate_pools_and_repo_scope_fail_closed(self) -> None:
        bad_personal_docs = (
            "models:\n  review: m1\n",
            "models:\n  unknown_slot: m1\n",
            "models:\n  partner: m1\n",
            "models:\n  partner: [m1]\n",
            "models:\n  stage: {intake: m1}\n",
            "models:\n  delivery: {model: m1}\n",
            "models:\n  stage: 123\n",
            "models:\n  stage: true\n",
            "models:\n  delivery: []\n",
            "models:\n  delivery: ['']\n",
            "models:\n  delivery: ['   ']\n",
            "models:\n  delivery:\n    - model: ''\n",
            "models:\n  delivery:\n    - model: '   '\n",
            "models:\n  delivery:\n    - model: m1\n      extra: nope\n",
            "models:\n  delivery:\n    - use: missing-model\n",
            "models:\n  delivery:\n    - model: m1\n      use:\n",
            "models:\n  delivery:\n    - use:\n      model: m1\n",
            "models:\n  delivery:\n    - model: m1\n      use: ''\n",
            "models:\n  delivery:\n    - model: m1\n      use: '   '\n",
            "models:\n  delivery:\n    - model: m1\n      use: 123\n",
            "models:\n  delivery:\n    - model: m1\n      use: true\n",
            "models:\n  delivery:\n    - model: m1\n      use: [a]\n",
            "models:\n  delivery: [m1, [m2]]\n",
            "models:\n  delivery: [m1, ' m1 ']\n",
            "models:\n  delivery:\n    - m1\n    - model: m1\n      use: duplicate\n",
            "models:\n  delivery: [m1, m2\n",
            "models:\n  delivery: [m1, {model: m2]\n",
            "models:\n  delivery:\n    - model: m1\n      - stray\n",
            "models:\n  delivery: [{model: m1, use: reviewer's check, extra: other team's notes}]\n",
        )
        for doc in bad_personal_docs:
            with self.subTest(doc=doc):
                with self.assertRaises(ValidationError):
                    parse_preferences_yaml(doc, scope="personal")

        parsed_win_path = parse_preferences_yaml(
            "models:\n"
            "  delivery: [{model: m1, use: 'C:\\tmp\\'}, m2]\n"
            "  intake:\n"
            "    - model: in1\n"
            "      use: 'C:\\tmp\\' # 用途说明\n",
            scope="personal",
        )
        self.assertEqual(
            parsed_win_path["models"]["delivery"],
            (ModelCandidate("m1", "C:\\tmp\\"), ModelCandidate("m2")),
        )
        self.assertEqual(
            parsed_win_path["models"]["intake"],
            (ModelCandidate("in1", "C:\\tmp\\"),),
        )

        for repo_doc in (
            "models:\n  intake: m-in\n",
            "models:\n  delivery: [m1, m2]\n",
        ):
            with self.subTest(repo_doc=repo_doc):
                with self.assertRaises(ValidationError):
                    parse_preferences_yaml(repo_doc, scope="repo")

    def test_te1_resolve_runtime_model_slot_pure_and_fail_safe(self) -> None:
        self.assertEqual(resolve_runtime_model_slot(None), (None, None))
        self.assertEqual(resolve_runtime_model_slot("   "), (None, None))
        self.assertEqual(resolve_runtime_model_slot("  solo-m  "), ("solo-m", None))
        self.assertEqual(
            resolve_runtime_model_slot((ModelCandidate("m1", "复杂"), ModelCandidate("m2"))),
            ("m1", [{"model": "m1", "use": "复杂"}, {"model": "m2"}]),
        )
        self.assertEqual(
            resolve_runtime_model_slot(["m1", {"model": "m2", "use": None}]),
            ("m1", [{"model": "m1"}, {"model": "m2"}]),
        )
        from collections import ChainMap

        for corrupt in (
            [],
            ["m1", ""],
            ["m1", " m1 "],
            ["m1", 123],
            ["m1", ChainMap([], {"model": "m2"})],
            [{"model": "m1", "extra": "x"}],
            [{"model": "m1", "use": ""}],
            [{"model": "m1", "use": 1}],
            {"model": "m1"},
            123,
            True,
            b"raw-bytes",
        ):
            with self.subTest(corrupt=corrupt):
                self.assertEqual(resolve_runtime_model_slot(corrupt), (None, None))
        self.assertEqual(
            serialize_model_slot_value((ModelCandidate("m1", "u1"), ModelCandidate("m2"))),
            [{"model": "m1", "use": "u1"}, {"model": "m2"}],
        )

    def test_legacy_methods_migration_and_hints_summary_readonly(self) -> None:
        from xxn_lite_loop.skills_catalog import METHODS_REPO_DIR, check_no_host_or_model_binding

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "fresh-home"
            repo = root / "demo-repo"
            repo.mkdir(parents=True)
            env = {k: v for k, v in os.environ.items() if k not in {"LOOP_CONFIG", "XXN_LOOP_SESSION_ROOT"}}
            env["XXN_LOOP_HOME"] = str(home)

            def _run_cmd(argv: list[str], cwd: Path) -> tuple[int, str, str]:
                out_buf, err_buf = io.StringIO(), io.StringIO()
                with (
                    chdir(cwd),
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch.object(
                        doctor_mod,
                        "probe_cli_tools",
                        return_value={"git": True, "uv": True, "gh": True, "glab": False},
                    ),
                    redirect_stdout(out_buf),
                    redirect_stderr(err_buf),
                ):
                    rc = loop_mod.main(argv)
                return rc, out_buf.getvalue(), err_buf.getvalue()

            rc_doc0, out_doc0, _ = _run_cmd(["doctor", "--json"], repo)
            rc_cfg0, out_cfg0, _ = _run_cmd(["config", "check", "--json"], repo)
            self.assertEqual(rc_doc0, 0, out_doc0)
            self.assertEqual(rc_cfg0, 0, out_cfg0)
            self.assertFalse(home.exists(), "doctor/config check must remain strictly read-only")
            self.assertEqual(list(repo.iterdir()), [])

            d_doc0 = json.loads(out_doc0)
            d_cfg0 = json.loads(out_cfg0)
            for label, payload in (("doctor", d_doc0), ("config_check", d_cfg0)):
                mo = payload["methods_overrides"]
                self.assertEqual(mo["total"], 13, label)
                self.assertEqual(mo["override_count"], 0, label)
                self.assertEqual(payload["drift_warnings"], [], label)
                self.assertEqual(payload["hints_summary"]["active_sources"], [], label)
                self.assertIn("仅作提醒", payload["hints_summary"]["boundary"])
                self.assertIn("让位", payload["hints_summary"]["boundary"])
            doc_m_chk0 = next(c for c in d_doc0["checks"] if c["name"] == "methods")
            self.assertTrue(doc_m_chk0["ok"])
            self.assertEqual(doc_m_chk0["common_source"], "默认")
            self.assertTrue(Path(doc_m_chk0["common_path"]).is_file())

            legacy = home / "methods"
            legacy.mkdir(parents=True)
            (legacy / "common.md").write_bytes(b"\xff")
            (legacy / "delivery.md").write_text("LEGACY_DELIVERY", encoding="utf-8")
            (legacy / "patrol.md").write_text("LEGACY_PATROL", encoding="utf-8")
            outside = root / "outside.md"
            outside.write_text("PRIVATE_CONTENT", encoding="utf-8")
            try:
                (legacy / "fix.md").symlink_to(outside)
            except (OSError, NotImplementedError):
                pass
            (home / "hints.md").write_text("# 个人提示\n- 记住核对单测\n", encoding="utf-8")
            (repo / ".xxn-loop").mkdir(parents=True)
            (repo / ".xxn-loop" / "hints.md").write_text("# 仓库提示\n- 运行 fast 门禁\n", encoding="utf-8")

            before_home = sorted(p.relative_to(home).as_posix() for p in home.rglob("*"))
            before_repo = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*"))

            rc_doc1, out_doc1, _ = _run_cmd(["doctor", "--json"], repo)
            rc_doc1_txt, out_doc1_txt, _ = _run_cmd(["doctor", "--format", "text"], repo)
            rc_cfg1, out_cfg1, _ = _run_cmd(["config", "check", "--json"], repo)
            rc_cfg1_txt, out_cfg1_txt, _ = _run_cmd(["config", "check"], repo)
            self.assertEqual(rc_doc1, 0, out_doc1)
            self.assertEqual(rc_doc1_txt, 0, out_doc1_txt)
            self.assertEqual(rc_cfg1, 0, out_cfg1)
            self.assertEqual(rc_cfg1_txt, 0, out_cfg1_txt)
            self.assertEqual(sorted(p.relative_to(home).as_posix() for p in home.rglob("*")), before_home)
            self.assertEqual(sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*")), before_repo)

            d_doc1 = json.loads(out_doc1)
            d_cfg1 = json.loads(out_cfg1)
            for label, payload in (("doctor", d_doc1), ("config_check", d_cfg1)):
                self.assertTrue(payload["ok"], label)
                mo = payload["methods_overrides"]
                self.assertEqual(mo["total"], 13, label)
                self.assertEqual(mo["override_count"], 0, label)
                self.assertEqual(sorted(mo["ignored"]), sorted(p.name for p in legacy.iterdir()))
                self.assertIn("迁移", " ".join(payload["drift_warnings"]))
                self.assertNotIn("PRIVATE_CONTENT", str(payload))
                self.assertNotIn("outside.md", str(payload))
                hs = payload["hints_summary"]
                self.assertTrue(hs["repo"]["exists"] and hs["repo"]["active"], label)
                self.assertTrue(hs["personal"]["exists"] and hs["personal"]["active"], label)
                self.assertEqual(hs["active_sources"], ["仓库", "个人"], label)

            doc_m_chk1 = next(c for c in d_doc1["checks"] if c["name"] == "methods")
            self.assertTrue(doc_m_chk1["ok"])
            self.assertEqual(doc_m_chk1["common_source"], "默认")
            self.assertEqual(Path(doc_m_chk1["common_path"]).resolve(), (METHODS_REPO_DIR / "common.md").resolve())

            for txt_label, txt in (("doctor_text", out_doc1_txt), ("config_check_text", out_cfg1_txt)):
                self.assertIn("随包方法论", txt, txt_label)
                self.assertIn("delivery.md", txt, txt_label)
                self.assertIn("已忽略", txt, txt_label)
                self.assertIn("方法论迁移提醒", txt, txt_label)
                self.assertIn("提示词来源", txt, txt_label)
                self.assertIn("提示词边界", txt, txt_label)
                self.assertEqual(check_no_host_or_model_binding(txt, label=txt_label), [])

            (repo / ".xxn-loop" / "preferences.yaml").write_text("models:\n  stage: forbidden-in-repo\n", encoding="utf-8")
            rc_doc_err, out_doc_err, _ = _run_cmd(["doctor", "--json"], repo)
            rc_cfg_err, out_cfg_err, _ = _run_cmd(["config", "check", "--json"], repo)
            self.assertEqual(rc_doc_err, 1, out_doc_err)
            self.assertEqual(rc_cfg_err, 1, out_cfg_err)
            d_doc_err = json.loads(out_doc_err)
            d_cfg_err = json.loads(out_cfg_err)
            self.assertFalse(d_doc_err["ok"])
            self.assertFalse(d_cfg_err["ok"])
            self.assertEqual(d_doc_err["methods_overrides"]["override_count"], 0)
            self.assertEqual(d_cfg_err["methods_overrides"]["override_count"], 0)
            self.assertTrue(d_cfg_err["drift_warnings"])
            self.assertEqual(d_cfg_err["hints_summary"]["active_sources"], ["仓库", "个人"])


class TestTE1ModelNameValidation(unittest.TestCase):
    def test_model_name_rejects_newlines_before_strip_and_colon_space_typos(self) -> None:
        from xxn_lite_loop.config_schema import ModelCandidate, resolve_runtime_model_slot, validate_preferences_mapping

        # Leading/trailing/embedded CR/LF must fail BEFORE strip().
        bad_raw_names = (
            "\nfast-model",
            "fast-model\n",
            "fast\nmodel",
            "\rfast-model",
            "fast\rmodel",
            "fast\r\nmodel",
            "model: m1, use: fast",
            "[model: m1]",
            "model:\tfast",
            "model: ",
            "model:\u00a0x",
            "model:",
            ":m1",
            "model:\t",
        )
        for bad in bad_raw_names:
            with self.subTest(slot="single", bad=bad):
                with self.assertRaises(ValidationError):
                    validate_preferences_mapping({"models": {"stage": bad}}, scope="personal")
                self.assertEqual(resolve_runtime_model_slot(bad), (None, None))
            with self.subTest(slot="pool_str", bad=bad):
                with self.assertRaises(ValidationError):
                    validate_preferences_mapping({"models": {"delivery": [bad]}}, scope="personal")
                self.assertEqual(resolve_runtime_model_slot([bad]), (None, None))
            with self.subTest(slot="pool_obj", bad=bad):
                with self.assertRaises(ValidationError):
                    validate_preferences_mapping(
                        {"models": {"delivery": [{"model": bad, "use": "通用"}]}}, scope="personal"
                    )
                self.assertEqual(resolve_runtime_model_slot([{"model": bad, "use": "通用"}]), (None, None))
            with self.subTest(slot="pool_dataclass", bad=bad):
                with self.assertRaises(ValidationError):
                    validate_preferences_mapping(
                        {"models": {"delivery": [ModelCandidate(model=bad, use="通用")]}}, scope="personal"
                    )

        # YAML unbraced typo parsed as string item must be rejected clearly.
        for bad_yaml in (
            "models:\n  delivery: [model: ]\n",
            "models:\n  delivery: [model: , m2]\n",
            "models:\n  delivery:\n    - 'model: m1, use: fast'\n",
            "models:\n  delivery:\n    - '[model: m1]'\n",
            "models:\n  stage: \"m1\\nm2\"\n",
            "models:\n  stage: \"\\nm1\"\n",
            "models:\n  delivery:\n    - '   '\n",
        ):
            with self.subTest(bad_yaml=bad_yaml):
                with self.assertRaises(ValidationError):
                    parse_preferences_yaml(bad_yaml, scope="personal")

        # Blank single-string slots still normalize to None; valid colon-without-space identifiers pass.
        ok_parsed = parse_preferences_yaml(
            "models:\n"
            "  stage: 'provider:model'\n"
            "  delivery:\n"
            "    - 'ollama/llama3:8b'\n"
            "    - { model: 'org:provider:v2:latest', use: '主力' }\n"
            "  fix: '   '\n"
            "  patrol: ''\n",
            scope="personal",
        )
        self.assertEqual(ok_parsed["models"]["stage"], "provider:model")
        self.assertEqual(ok_parsed["models"]["fix"], None)
        self.assertEqual(ok_parsed["models"]["patrol"], None)
        self.assertEqual(
            [c.to_dict() for c in ok_parsed["models"]["delivery"]],
            [
                {"model": "ollama/llama3:8b"},
                {"model": "org:provider:v2:latest", "use": "主力"},
            ],
        )
        self.assertEqual(resolve_runtime_model_slot("ollama/llama3:8b"), ("ollama/llama3:8b", None))
        self.assertEqual(resolve_runtime_model_slot("   "), (None, None))
        self.assertEqual(
            resolve_runtime_model_slot(["provider:model", {"model": "ollama/llama3:8b", "use": "备选"}]),
            (
                "provider:model",
                [{"model": "provider:model"}, {"model": "ollama/llama3:8b", "use": "备选"}],
            ),
        )


if __name__ == "__main__":
    unittest.main()
