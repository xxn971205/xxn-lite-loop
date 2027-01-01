"""Phase 5 unit & CLI tests: D4.1 tier presets, D4.2 mainline_merge 7-path loop, D4.3 close --all-steps, Tweak B TE briefs."""

from __future__ import annotations

import io
import json
import os
import shlex
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
for _p in (str(REPO_ROOT), str(SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from gate.checker.indep_checker import check_after_next
from xxn_lite_loop import commands_session as commands_session_mod  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.config_layers import apply_plan_defaults, maybe_apply_plan_preferences  # noqa: E402
from xxn_lite_loop.config_schema import DEFAULT_CONFIRM, DEFAULT_GATES, TIER_PLAN_PRESETS  # noqa: E402
from xxn_lite_loop.design_validate import ValidationError, check_no_host_call_table  # noqa: E402
from xxn_lite_loop.skills_catalog import check_no_host_or_model_binding  # noqa: E402
from xxn_lite_loop.engine import (  # noqa: E402
    MAINLINE_ASK_RE,
    evaluate_issue,
    fold_issue,
    is_mainline_confirm_valid,
    render_brief_body,
)
from xxn_lite_loop.forge import ForgeError, ForgeNetworkError  # noqa: E402
from xxn_lite_loop.schema import parse_comment_record, pr_token, render_record_comment, validate_record, validate_record_core_schema  # noqa: E402
from xxn_lite_loop.record_validate import evaluate_reviews_against_limit
from xxn_lite_loop.store import FakeForge, now_iso  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402

OWNER = "alice"
REPO = "team/api"
SHA_ANCHOR = "1" * 40
SHA_STAGE1 = "2" * 40
SHA_FIX1 = "3" * 40
SHA_MAIN_LANDED = "4" * 40


def _split_retry_cmd(cmd: str) -> list[str]:
    if os.name != "nt":
        return shlex.split(cmd, posix=True)
    import ctypes

    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32
    argc = ctypes.c_int()
    shell32.CommandLineToArgvW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    argv_ptr = shell32.CommandLineToArgvW(cmd, ctypes.byref(argc))
    if not argv_ptr:
        raise OSError("CommandLineToArgvW failed")
    try:
        return [argv_ptr[i] for i in range(argc.value)]
    finally:
        kernel32.LocalFree(argv_ptr)


def _run_cli(
    argv: list[str],
    *,
    cwd: Path,
    home: Path,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    env = {k: v for k, v in os.environ.items() if k not in {"LOOP_CONFIG", "XXN_LOOP_SESSION_ROOT"}}
    env["XXN_LOOP_HOME"] = str(home)
    if extra_env:
        env.update(extra_env)
    out, err = io.StringIO(), io.StringIO()
    with chdir(cwd), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out), redirect_stderr(err):
        rc = loop_mod.main(argv)
    return rc, out.getvalue(), err.getvalue()


def _seed_comment(
    ff: FakeForge,
    wl: JsonlWriteLogStore,
    issue_ref: str,
    rec: dict[str, Any],
    body: str = "record",
) -> dict[str, Any]:
    full = {"v": 1, "at": now_iso(), "stage": "", "refs": [], **rec}
    c = ff.add_comment(issue_ref, render_record_comment(full["key"], full, body), author=OWNER)
    if full.get("kind") != "ledger":
        wl.append(issue_ref, c, full)
    return c


def _design_doc_with_te(*, with_te: bool = True) -> str:
    base = (
        "## 需求目标\n实现直行快车道能力\n\n"
        "## 改动边界\n仅限 team/api\n\n"
        "## 验收标准\n- AC-1: 预设自动填充\n- AC-2: 主干合并闭环\n\n"
    )
    if with_te:
        base += (
            "## 测试期望\n"
            "- TE-1: 验证 AC-1 零 preferences.yaml 时直行预设自动填充\n"
            "- TE-2: 验证 AC-2 无阶段 5 mainline_merge 闭环与一键关单\n"
        )
    return base


class TestD41TierPlanPresetsAndLayering(unittest.TestCase):
    def test_tier_plan_presets_definitions_and_config_cli_readonly(self) -> None:
        self.assertEqual(set(TIER_PLAN_PRESETS.keys()), {"直行", "定型", "实证"})
        zhixing = TIER_PLAN_PRESETS["直行"]
        self.assertEqual(
            zhixing["gates"],
            {"进入需求规划": "自动", "进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
        )
        self.assertEqual(
            zhixing["confirm"],
            {"承接": "关", "需求设计": "关", "确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
        )
        self.assertIs(zhixing["retro"], False)
        self.assertIs(zhixing["prod_verify"], False)
        self.assertIs(zhixing["mainline_merge"], True)

        preset = TIER_PLAN_PRESETS["实证"]
        self.assertEqual(preset["gates"], DEFAULT_GATES)
        self.assertEqual(preset["confirm"], DEFAULT_CONFIRM)
        self.assertIs(preset["retro"], True)
        self.assertIs(preset["prod_verify"], False)
        self.assertNotIn("mainline_merge", preset)
        self.assertNotIn("review_limit", preset)

        normal = apply_plan_defaults({}, tier="定型")
        self.assertEqual(normal["gates"], {**zhixing["gates"], "进入环境验证": "停"})
        self.assertEqual(normal["confirm"], {**zhixing["confirm"], "需求设计": "开"})
        self.assertIs(normal["retro"], False)
        self.assertEqual(normal["review_limit"], 2)
        for personal, repo, plan, expected in ((4, None, None, 4), (4, 5, None, 5), (4, 5, 6, 6)):
            merged = apply_plan_defaults(
                {"review_limit": plan} if plan else {}, tier="定型",
                personal_patch={"review_limit": personal, "gates": {"进入环境验证": "自动"}},
                repo_patch={"review_limit": repo} if repo else {},
            )
            self.assertEqual(merged["review_limit"], expected)
            self.assertEqual(merged["gates"]["进入环境验证"], "自动")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "fresh-home"
            for action in ("show", "plan-defaults"):
                rc_j, out_j, err_j = _run_cli(["config", action, "--json"], cwd=root, home=home)
                self.assertEqual(rc_j, 0, err_j)
                data = json.loads(out_j)
                self.assertIn("tier_presets", data)
                self.assertEqual(data["tier_presets"]["直行"]["mainline_merge"], True)
                self.assertEqual(data["tier_presets"]["定型"], normal)
                self.assertFalse(home.exists())

                rc_t, out_t, err_t = _run_cli(["config", action], cwd=root, home=home)
                self.assertEqual(rc_t, 0, err_t)
                self.assertEqual(check_no_host_call_table(out_t), [])
                self.assertEqual(check_no_host_or_model_binding(out_t), [])

    def test_preference_null_restores_tier_limit_but_plan_null_is_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            repo = home / "repo"
            (repo / ".xxn-loop").mkdir(parents=True)
            personal = home / "preferences.yaml"
            personal.write_text("review_limit: null\n", encoding="utf-8")
            self.assertEqual(apply_plan_defaults({}, tier="定型", loop_home=home)["review_limit"], 2)
            personal.write_text("review_limit: 4\n", encoding="utf-8")
            (repo / ".xxn-loop" / "preferences.yaml").write_text("review_limit: null\n", encoding="utf-8")
            self.assertEqual(apply_plan_defaults({}, tier="定型", loop_home=home, repo_dir=repo)["review_limit"], 2)
            self.assertNotIn("review_limit", apply_plan_defaults({}, tier="实证", loop_home=home, repo_dir=repo))
            plan = apply_plan_defaults({"review_limit": None}, tier="定型", loop_home=home)
            self.assertIsNone(plan["review_limit"])

    def test_plan_persistence_and_next_checker(self) -> None:
        for tier in ("定型", "实证", None):
            with self.subTest(tier=tier), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                home = root / "home"
                partner = home / "roles" / "搭档"
                partner.mkdir(parents=True)
                store = root / "store.json"
                cfg = root / "config.json"
                config = {"owner": OWNER, "repos": [REPO]}
                cfg.write_text(json.dumps(config), encoding="utf-8")
                ff = FakeForge(store)
                ref = ff.create_issue(REPO, "plan", _design_doc_with_te(), OWNER, labels=["loop"])["ref"]
                _seed_comment(ff, JsonlWriteLogStore(path=home / "write-log.jsonl"), ref, {
                    "kind": "intake", "key": "intake", "by": "搭档", "owner": OWNER, "source": "用户",
                    "repos": [REPO], "brought": {"需求说明": "正文", "设计": "正文", "测试期望": "正文", "阶段拆分": "无"},
                })
                args = ["--store", str(store), "--config", str(cfg)]
                plan = {"version": 1, "stages": [{"id": "1", "name": "承接", "task": "核对", "done_when": ["C1"]}]}
                plan.update({"tier": tier} if tier else {"gates": DEFAULT_GATES})
                path = root / "plan.json"
                path.write_text(json.dumps(plan), encoding="utf-8")
                rc, _, err = _run_cli([*args, "record", "plan", "--issue", ref, "--file", str(path)], cwd=partner, home=home)
                self.assertEqual(rc, 0, err)
                ff.refresh()
                records = (parse_comment_record(c) for c in ff.get_issue(ref)["comments"])
                saved = next(r for r in records if r and r.get("key") == "plan:v1")
                self.assertEqual(saved.get("review_limit"), 2 if tier == "定型" else None)
                if tier == "定型":
                    for rnd, passed, locked in ((2, True, False), (2, False, True), (3, True, True)):
                        reviews = [{"round": rnd, "pass": passed, "blocking": int(not passed)}]
                        self.assertEqual(evaluate_reviews_against_limit(reviews, saved["review_limit"])[0], locked)
                for key, value in TIER_PLAN_PRESETS.get(tier, {"gates": DEFAULT_GATES}).items():
                    self.assertEqual(saved[key], value)
                rc, out, err = _run_cli([*args, "next", "--json"], cwd=partner, home=home)
                self.assertEqual(rc, 0, err)
                check_after_next(ff, home, OWNER, None, json.loads(out), config=config)

    def test_four_layer_precedence_and_tier_inheritance_and_no_apply(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "loop-home"
            partner_dir = home / "roles" / "搭档"
            partner_dir.mkdir(parents=True)
            biz_repo = root / "biz-api"
            (biz_repo / ".xxn-loop").mkdir(parents=True)

            store_path = root / ".fake-forge.json"
            cfg_path = root / ".loop-config.json"
            cfg_path.write_text(
                json.dumps({"owner": OWNER, "repos": [REPO], "repo_dirs": {REPO: str(biz_repo)}}),
                encoding="utf-8",
            )
            ff = FakeForge(store_path)
            wl = JsonlWriteLogStore(path=home / "write-log.jsonl")
            iss = ff.create_issue(REPO, "TierPresetDemo", _design_doc_with_te(), OWNER, labels=["loop"])
            ref = iss["ref"]
            _seed_comment(
                ff, wl, ref,
                {
                    "kind": "intake", "key": "intake", "by": "搭档",
                    "owner": OWNER, "source": "用户", "repos": [REPO],
                    "brought": {"需求说明": "正文", "设计": "正文", "测试期望": "正文", "阶段拆分": "无"},
                },
            )

            def _find_plan(key: str) -> dict[str, Any]:
                ff.refresh()
                for c in ff.get_issue(ref)["comments"]:
                    p = parse_comment_record(c)
                    if isinstance(p, dict) and p.get("key") == key:
                        return p
                raise AssertionError(f"missing {key}")

            # 1) Zero preferences.yaml + tier: 直行 (even omitting gates/confirm/retro/prod_verify/mainline_merge)
            p1_file = root / "p1.md"
            p1_file.write_text(
                "---\nversion: 1\ntier: 直行\nstages:\n"
                "  - id: '3.1'\n    name: 核心交付\n    task: 交付\n    done_when: ['C1']\n---\n直行 v1\n",
                encoding="utf-8",
            )
            rc1, _, err1 = _run_cli(
                ["--store", str(store_path), "--config", str(cfg_path), "record", "plan", "--issue", ref, "--file", str(p1_file)],
                cwd=partner_dir, home=home,
            )
            self.assertEqual(rc1, 0, err1)
            rec1 = _find_plan("plan:v1")
            self.assertEqual(rec1["tier"], "直行")
            self.assertEqual(rec1["gates"]["进入阶段交付"], "自动")
            self.assertEqual(rec1["confirm"]["确认开工"], "关")
            self.assertEqual(rec1["confirm"]["合并主分支"], "开")
            self.assertIs(rec1["retro"], False)
            self.assertIs(rec1["prod_verify"], False)
            self.assertIs(rec1["mainline_merge"], True)

            # 2) Personal YAML declares ONLY `retro: true` and `gates.进入环境验证: 停`;
            #    Repo YAML declares ONLY `gates.进入上线准备: 停`;
            #    plan v2 omits `tier` (inherits 直行!) and explicitly overrides `prod_verify: true`.
            #    Personal/repo YAML MUST NOT clobber undeclared 直行 preset keys (`进入阶段交付: 自动`, `确认开工: 关`, `mainline_merge: True`).
            (home / "preferences.yaml").write_text(
                "retro: true\ngates:\n  进入环境验证: 停\n", encoding="utf-8"
            )
            (biz_repo / ".xxn-loop" / "preferences.yaml").write_text(
                "gates:\n  进入上线准备: 停\n", encoding="utf-8"
            )
            p2_file = root / "p2.md"
            p2_file.write_text(
                "---\nversion: 2\nprod_verify: true\nstages:\n"
                "  - id: '3.1'\n    name: 核心交付\n    task: 交付\n    done_when: ['C1']\n---\n继承直行 v2\n",
                encoding="utf-8",
            )
            rc2, _, err2 = _run_cli(
                ["--store", str(store_path), "--config", str(cfg_path), "record", "plan", "--issue", ref, "--file", str(p2_file)],
                cwd=partner_dir, home=home,
            )
            self.assertEqual(rc2, 0, err2)
            rec2 = _find_plan("plan:v2")
            self.assertEqual(rec2["tier"], "直行")
            self.assertEqual(rec2["gates"]["进入阶段交付"], "自动")
            self.assertEqual(rec2["gates"]["进入环境验证"], "停")
            self.assertEqual(rec2["gates"]["进入上线准备"], "停")
            self.assertEqual(rec2["confirm"]["确认开工"], "关")
            self.assertEqual(rec2["confirm"]["合并主分支"], "开")
            self.assertIs(rec2["retro"], True)
            self.assertIs(rec2["prod_verify"], True)
            self.assertIs(rec2["mainline_merge"], True)

            # 3) `--no-apply-preferences` suppresses both tier presets and YAML
            p3_file = root / "p3.md"
            p3_file.write_text(
                "---\nversion: 3\ntier: 直行\ngates:\n  进入阶段交付: 停\nstages:\n"
                "  - id: '3.1'\n    name: 核心交付\n    task: 交付\n    done_when: ['C1']\n---\n裸 plan v3\n",
                encoding="utf-8",
            )
            rc3, _, err3 = _run_cli(
                [
                    "--store", str(store_path), "--config", str(cfg_path),
                    "record", "plan", "--issue", ref, "--file", str(p3_file), "--no-apply-preferences",
                ],
                cwd=partner_dir, home=home,
            )
            self.assertEqual(rc3, 0, err3)
            rec3 = _find_plan("plan:v3")
            self.assertEqual(rec3["gates"], {"进入阶段交付": "停"})
            self.assertNotIn("confirm", rec3)
            self.assertNotIn("mainline_merge", rec3)

            # 4) First plan with NO tier and zero YAML remains no-op
            empty_home = root / "empty-home"
            empty_home.mkdir()
            raw_no_tier = {"version": 1, "stages": [], "gates": {"进入上线准备": "自动"}}
            res_meta, res_layered = maybe_apply_plan_preferences(
                dict(raw_no_tier), config={"owner": OWNER, "repos": [REPO]}, loop_home=empty_home
            )
            self.assertIsNone(res_layered)
            self.assertEqual(res_meta, raw_no_tier)

            # 5) Explicit `mainline_merge: false` in 直行 plan is preserved
            out_override = apply_plan_defaults(
                {"version": 1, "stages": [], "mainline_merge": False},
                tier="直行",
            )
            self.assertIs(out_override["mainline_merge"], False)


class TestD42MainlineMergeSevenPaths(unittest.TestCase):
    def test_schema_validates_plan_mainline_merge_bool_strictly(self) -> None:
        base_plan = {
            "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
            "version": 1,
            "stages": [{"id": "3.1", "name": "交付", "task": "t", "done_when": ["C1"]}],
            "gates": {"进入阶段交付": "自动"},
            "mainline_merge": True,
        }
        self.assertIsNone(validate_record_core_schema(base_plan, strict=True))
        validate_record(base_plan)

        for bad_val in ("true", 1, None, []):
            bad_plan = {**base_plan, "mainline_merge": bad_val}
            self.assertIsNotNone(validate_record_core_schema(bad_plan, strict=True))
            with self.assertRaises(ValidationError):
                validate_record(bad_plan)

        self.assertTrue(MAINLINE_ASK_RE.fullmatch("ask:合并主分支:mainline:p1:r1"))
        self.assertTrue(MAINLINE_ASK_RE.fullmatch("ask:合并主分支:mainline:p2:r12"))
        self.assertIsNone(MAINLINE_ASK_RE.fullmatch("ask:合并主分支:mainline:p1:r0"))
        self.assertIsNone(MAINLINE_ASK_RE.fullmatch("ask:合并主分支:5#1"))

    def _build_completed_no_stage5_issue(
        self,
        *,
        with_stage4: bool = False,
        mainline_landed: bool = False,
        extra_comments: list[dict[str, Any]] | None = None,
        extra_merged: dict[str, dict[str, Any]] | None = None,
        extra_prs: dict[str, dict[str, Any]] | None = None,
        live_tip: str = SHA_STAGE1,
    ) -> dict[str, Any]:
        stages = [{"id": "3.1", "name": "交付", "task": "t", "done_when": ["C1"]}]
        if with_stage4:
            stages.append({"id": "4", "name": "环境验证", "task": "v", "done_when": ["TE-1"]})
        recs: list[dict[str, Any]] = [
            {
                "kind": "intake", "key": "intake", "by": "搭档",
                "owner": OWNER, "source": "用户", "repos": [REPO],
                "brought": {"需求说明": "正文", "设计": "正文", "测试期望": "正文", "阶段拆分": "无"},
            },
            {
                "kind": "design", "key": "design:v1", "by": "搭档",
                "version": 1, "hash": "h1", "design_hash": "d1", "te_hash": "t1", "origin": "需求", "missing": [],
            },
            {
                "kind": "plan", "key": "plan:v1", "by": "搭档", "version": 1, "tier": "直行",
                "stages": stages,
                "gates": {"进入阶段交付": "自动", "进入环境验证": "自动"},
                "confirm": {"确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
                "retro": False, "mainline_merge": True,
            },
            {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"},
            {
                "kind": "confirm", "key": "confirm:自动:确认开工:ask:入口:3.1:p0:r1", "by": "偏好",
                "stage": "3.1", "attempt": 1, "decision": "同意", "refs": ["plan:v1"],
            },
            {
                "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                "title": "3.1", "session": "阶段", "done_when": ["C1"], "repos": [REPO],
            },
            {
                "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
            },
            {
                "kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1"], "brief": "brief:3.1#1", "reason": "done",
            },
            {
                "kind": "confirm",
                "key": f"confirm:自动:合并进基线:3.1#1:{pr_token(f'{REPO}#31')}:{SHA_STAGE1[:8]}",
                "by": "偏好", "stage": "3.1", "attempt": 1, "decision": "同意",
                "pr": f"{REPO}#31", "head": SHA_STAGE1, "refs": ["receipt:3.1#1"],
            },
        ]
        if with_stage4:
            recs.extend([
                {
                    "kind": "brief", "key": "brief:4#1", "by": "调度", "stage": "4", "attempt": 1,
                    "title": "4", "session": "阶段", "done_when": ["TE-1"], "repos": [REPO],
                },
                {
                    "kind": "receipt", "key": "receipt:4#1", "by": "阶段", "stage": "4", "attempt": 1,
                    "refs": ["brief:4#1"], "status": "完成", "result": "通过",
                    "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                },
                {
                    "kind": "stopped", "key": "stopped:brief:4#1", "by": "调度", "stage": "4", "attempt": 1,
                    "refs": ["brief:4#1"], "brief": "brief:4#1", "reason": "done",
                },
            ])
        if extra_comments:
            recs.extend(extra_comments)

        comments = []
        for idx, r in enumerate(recs, start=1):
            full = {"v": 1, "at": f"2026-12-01T10:{idx:02d}:00Z", "stage": "", "refs": [], **r}
            comments.append({
                "id": idx,
                "author": OWNER,
                "url": f"https://example.invalid/{idx}",
                "body": render_record_comment("Demo", full, full["kind"]),
            })
        prs: dict[str, Any] = {
            "3.1#1": {
                "pr": f"{REPO}#31", "repo": REPO, "head": SHA_STAGE1,
                "state": "merged", "merged": True, "base_branch": "loop/team+api-1-main",
                "landed_sha": SHA_STAGE1, "baseline_tip_sha": SHA_STAGE1,
            },
            **(extra_prs or {}),
        }
        merged_prs: dict[str, Any] = {
            "3.1#1": {
                "pr": f"{REPO}#31", "after_comment_id": 9, "base_branch": "loop/team+api-1-main",
                "landed_sha": SHA_STAGE1, "baseline_tip_sha": SHA_STAGE1,
            },
            **(extra_merged or {}),
        }
        return {
            "repo": REPO,
            "number": 1,
            "ref": f"{REPO}#1",
            "title": "Demo",
            "body": _design_doc_with_te(),
            "state": "open",
            "labels": ["loop"],
            "assignees": [OWNER],
            "comments": comments,
            "prs": prs,
            "merged_prs": merged_prs,
            "mainline_targets": {REPO: {"base_branch": "main", "head": live_tip}},
            "mainline_status": (
                {"verified": True, "repos": {REPO: {"verified": True, "method": "pr"}}, "errors": []}
                if mainline_landed
                else {"verified": False, "repos": {REPO: {"verified": False}}, "errors": ["尚未合入 main"]}
            ),
        }

    def test_all_seven_paths_without_stage4_and_b07_with_stage4(self) -> None:
        cfg = {"owner": OWNER, "repos": [REPO]}

        # Path 1: All stages done -> emit ask:合并主分支:mainline:p1:r1 with full targets & options=[]
        iss1 = self._build_completed_no_stage5_issue(with_stage4=False)
        acts1, waits1 = evaluate_issue(fold_issue(iss1, OWNER), cfg)
        self.assertEqual(len(acts1), 1)
        self.assertEqual(acts1[0]["key"], f"ask:{REPO}#1:ask:合并主分支:mainline:p1:r1")
        self.assertEqual(acts1[0]["options"], [])
        self.assertEqual(acts1[0]["targets"], {REPO: {"base_branch": "main", "head": SHA_STAGE1}})
        self.assertEqual(waits1, [])

        # Path 2: Unanswered ask -> waiting(on="用户")
        ask_r1 = {
            "kind": "ask", "key": "ask:合并主分支:mainline:p1:r1", "by": "调度",
            "topic": "合并主分支", "options": [], "recommendation": "同意",
            "targets": {REPO: {"base_branch": "main", "head": SHA_STAGE1}}, "refs": ["plan:v1"],
        }
        iss2 = self._build_completed_no_stage5_issue(extra_comments=[ask_r1])
        folded2 = fold_issue(iss2, OWNER)
        acts2, waits2 = evaluate_issue(folded2, cfg)
        self.assertEqual(acts2, [])
        self.assertEqual(len(waits2), 1)
        self.assertEqual(waits2[0]["on"], "用户")
        self.assertEqual(waits2[0]["ask"], "ask:合并主分支:mainline:p1:r1")
        self.assertEqual([a["key"] for a in folded2.active_unanswered_asks], ["ask:合并主分支:mainline:p1:r1"])

        # Path 3: Rejected without problems -> waiting(on="搭档")
        conf_reject = {
            "kind": "confirm", "key": "confirm:ask:合并主分支:mainline:p1:r1", "by": "用户",
            "decision": "拒绝", "answer": "先等等", "refs": ["ask:合并主分支:mainline:p1:r1"],
        }
        iss3 = self._build_completed_no_stage5_issue(extra_comments=[ask_r1, conf_reject])
        folded3 = fold_issue(iss3, OWNER)
        self.assertFalse(is_mainline_confirm_valid(folded3, conf_reject))
        acts3, waits3 = evaluate_issue(folded3, cfg)
        self.assertEqual(acts3, [])
        self.assertEqual(waits3[0]["on"], "搭档")
        self.assertIn("loop reask", waits3[0]["why"])

        # Path 4 (no stage 4): Rejected with problem -> dispatch 3.修-B1
        prob_p1 = {
            "kind": "problem", "key": "problem:P1:1", "by": "搭档",
            "pid": "P1", "triage": "修", "state": "待修", "baseline": SHA_STAGE1[:8],
            "repro": "边界行为异常", "refs": ["ask:合并主分支:mainline:p1:r1"],
        }
        iss4 = self._build_completed_no_stage5_issue(extra_comments=[ask_r1, prob_p1, conf_reject])
        acts4, _ = evaluate_issue(fold_issue(iss4, OWNER), cfg)
        self.assertEqual(len(acts4), 1)
        self.assertEqual(acts4[0]["key"], f"open:{REPO}#1:3.修-B1#1")

        # Path 5 (no stage 4): Fix batch merged -> auto-emit ask:合并主分支:mainline:p1:r2 with new SHA
        fix_done_recs = [
            ask_r1, prob_p1, conf_reject,
            {
                "kind": "brief", "key": "brief:3.修-B1#1", "by": "调度", "stage": "3.修-B1", "attempt": 1,
                "title": "fix B1", "session": "修复", "done_when": ["PR 可合", "相关测试期望通过"],
                "problems": ["P1"], "repos": [REPO],
            },
            {
                "kind": "receipt", "key": "receipt:3.修-B1#1", "by": "修复", "stage": "3.修-B1", "attempt": 1,
                "refs": ["brief:3.修-B1#1"], "status": "完成", "fixes": {"P1": "修好"},
                "checks": [{"id": "C1", "ok": True, "evidence": "ok"}, {"id": "C2", "ok": True, "evidence": "ok"}],
            },
            {
                "kind": "stopped", "key": "stopped:brief:3.修-B1#1", "by": "调度", "stage": "3.修-B1", "attempt": 1,
                "refs": ["brief:3.修-B1#1"], "brief": "brief:3.修-B1#1", "reason": "done",
            },
            {
                "kind": "confirm", "key": f"confirm:自动:合并进基线:3.修-B1#1:{pr_token(f'{REPO}#32')}:{SHA_FIX1[:8]}",
                "by": "偏好", "stage": "3.修-B1", "attempt": 1, "decision": "同意",
                "pr": f"{REPO}#32", "head": SHA_FIX1, "refs": ["receipt:3.修-B1#1"],
            },
        ]
        iss5 = self._build_completed_no_stage5_issue(
            extra_comments=fix_done_recs,
            extra_prs={
                "3.修-B1#1": {
                    "pr": f"{REPO}#32", "repo": REPO, "head": SHA_FIX1,
                    "state": "merged", "merged": True, "base_branch": "loop/team+api-1-main",
                    "landed_sha": SHA_FIX1, "baseline_tip_sha": SHA_FIX1,
                }
            },
            extra_merged={
                "3.修-B1#1": {
                    "pr": f"{REPO}#32", "after_comment_id": 16, "base_branch": "loop/team+api-1-main",
                    "landed_sha": SHA_FIX1, "baseline_tip_sha": SHA_FIX1,
                }
            },
            live_tip=SHA_FIX1,
        )
        acts5, _ = evaluate_issue(fold_issue(iss5, OWNER), cfg)
        self.assertEqual(len(acts5), 1)
        self.assertEqual(acts5[0]["key"], f"ask:{REPO}#1:ask:合并主分支:mainline:p1:r2")
        self.assertEqual(acts5[0]["targets"], {REPO: {"base_branch": "main", "head": SHA_FIX1}})

        # Path 4 & 5 WITH stage 4 (B07): reject with problem -> 3.修-B1 -> retest stage 4#2 FIRST -> then r2!
        iss4_s4 = self._build_completed_no_stage5_issue(
            with_stage4=True, extra_comments=[ask_r1, prob_p1, conf_reject]
        )
        acts4_s4, _ = evaluate_issue(fold_issue(iss4_s4, OWNER), cfg)
        self.assertEqual(acts4_s4[0]["key"], f"open:{REPO}#1:3.修-B1#1")

        iss5_s4_before_retest = self._build_completed_no_stage5_issue(
            with_stage4=True,
            extra_comments=fix_done_recs,
            extra_prs={
                "3.修-B1#1": {
                    "pr": f"{REPO}#32", "repo": REPO, "head": SHA_FIX1,
                    "state": "merged", "merged": True, "base_branch": "loop/team+api-1-main",
                    "landed_sha": SHA_FIX1, "baseline_tip_sha": SHA_FIX1,
                }
            },
            extra_merged={
                "3.修-B1#1": {
                    "pr": f"{REPO}#32", "after_comment_id": 19, "base_branch": "loop/team+api-1-main",
                    "landed_sha": SHA_FIX1, "baseline_tip_sha": SHA_FIX1,
                }
            },
            live_tip=SHA_FIX1,
        )
        acts_retest, _ = evaluate_issue(fold_issue(iss5_s4_before_retest, OWNER), cfg)
        self.assertEqual(len(acts_retest), 1)
        self.assertEqual(acts_retest[0]["key"], f"open:{REPO}#1:4#2")

        retest_done_recs = fix_done_recs + [
            {
                "kind": "brief", "key": "brief:4#2", "by": "调度", "stage": "4", "attempt": 2,
                "title": "4 retest", "session": "阶段", "repos": [REPO],
                "done_when": ["TE-1", *[dict(id=te, verify_at=SHA_FIX1, verify_from="") for te in ("TE-1", "TE-2")]],
            },
            {
                "kind": "receipt", "key": "receipt:4#2", "by": "阶段", "stage": "4", "attempt": 2,
                "refs": ["brief:4#2"], "status": "完成", "result": "通过",
                "checks": [{"id": "C1", "ok": True, "evidence": "ok"},
                           *[dict(id=te, ok=True, evidence=f"实跑|{SHA_FIX1}|验证通过") for te in ("TE-1", "TE-2")]],
            },
            {
                "kind": "stopped", "key": "stopped:brief:4#2", "by": "调度", "stage": "4", "attempt": 2,
                "refs": ["brief:4#2"], "brief": "brief:4#2", "reason": "done",
            },
        ]
        iss5_s4_after_retest = self._build_completed_no_stage5_issue(
            with_stage4=True,
            extra_comments=retest_done_recs,
            extra_prs=iss5_s4_before_retest["prs"],
            extra_merged=iss5_s4_before_retest["merged_prs"],
            live_tip=SHA_FIX1,
        )
        acts_r2_s4, _ = evaluate_issue(fold_issue(iss5_s4_after_retest, OWNER), cfg)
        self.assertEqual(acts_r2_s4[0]["key"], f"ask:{REPO}#1:ask:合并主分支:mainline:p1:r2")

        # Path 6: New plan v2 invalidates old p1 approval & suppresses stale unanswered p1 ask
        conf_approve = {
            "kind": "confirm", "key": "confirm:ask:合并主分支:mainline:p1:r1", "by": "用户",
            "decision": "同意", "answer": "同意", "refs": ["ask:合并主分支:mainline:p1:r1"],
        }
        plan_v2 = {
            "kind": "plan", "key": "plan:v2", "by": "搭档", "version": 2, "tier": "直行",
            "stages": [{"id": "3.1", "name": "交付", "task": "t", "done_when": ["C1"]}],
            "gates": {"进入阶段交付": "自动"}, "confirm": {"确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
            "retro": False, "mainline_merge": True,
        }
        iss6 = self._build_completed_no_stage5_issue(extra_comments=[ask_r1, conf_approve, plan_v2])
        folded6 = fold_issue(iss6, OWNER)
        self.assertFalse(is_mainline_confirm_valid(folded6, conf_approve))
        acts6, _ = evaluate_issue(folded6, cfg)
        self.assertEqual(acts6[0]["key"], f"ask:{REPO}#1:ask:合并主分支:mainline:p2:r1")

        # Stale unanswered p1 ask after plan v2 is excluded from active_unanswered_asks
        iss6_unanswered = self._build_completed_no_stage5_issue(extra_comments=[ask_r1, plan_v2])
        self.assertEqual(fold_issue(iss6_unanswered, OWNER).active_unanswered_asks, [])

        # Path 7: Approved -> waiting(on="搭档") until landed -> close:完成 once landed
        iss7_wait = self._build_completed_no_stage5_issue(extra_comments=[ask_r1, conf_approve], mainline_landed=False)
        folded7_wait = fold_issue(iss7_wait, OWNER)
        self.assertTrue(is_mainline_confirm_valid(folded7_wait, conf_approve))
        acts7w, waits7w = evaluate_issue(folded7_wait, cfg)
        self.assertEqual(acts7w, [])
        self.assertEqual(waits7w[0]["on"], "搭档")
        self.assertIn("真实合入落盘", waits7w[0]["why"])

        iss7_landed = self._build_completed_no_stage5_issue(extra_comments=[ask_r1, conf_approve], mainline_landed=True)
        acts7l, _ = evaluate_issue(fold_issue(iss7_landed, OWNER), cfg)
        self.assertEqual(len(acts7l), 1)
        self.assertEqual(acts7l[0]["key"], f"close:{REPO}#1:完成")

    def test_missing_mainline_targets_waits_and_recovers_with_reask(self) -> None:
        cfg = {"owner": OWNER, "repos": [REPO]}

        # 1) When mainline_status is non-legacy, unlanded, and mainline_targets failed to probe -> wait, do NOT emit target-less ask
        iss_no_snap = self._build_completed_no_stage5_issue(mainline_landed=False)
        iss_no_snap.pop("mainline_targets", None)
        iss_no_snap["mainline_status"] = {"verified": False, "errors": ["branch read failed"]}
        acts_wait, waits_wait = evaluate_issue(fold_issue(iss_no_snap, OWNER), cfg)
        self.assertEqual(acts_wait, [])
        self.assertEqual(len(waits_wait), 1)
        self.assertEqual(waits_wait[0]["on"], "搭档")
        self.assertIn("目标快照", waits_wait[0]["why"])

        # 2) If a target-less ask:合并主分支:mainline:p1:r1 already existed (even if approved) and snapshot later recovers ->
        #    mainline_targets_drifted is True, is_mainline_confirm_valid is False, scheduler auto-reasks r2 with targets!
        ask_r1_no_targets = {
            "kind": "ask", "key": "ask:合并主分支:mainline:p1:r1", "by": "调度", "stage": "",
            "refs": ["plan:v1"], "topic": "合并主分支", "options": [],
        }
        conf_r1_no_targets = {
            "kind": "confirm", "key": "confirm:ask:合并主分支:mainline:p1:r1", "by": "用户", "stage": "",
            "refs": ["ask:合并主分支:mainline:p1:r1"], "decision": "同意",
        }
        iss_recovered = self._build_completed_no_stage5_issue(
            extra_comments=[ask_r1_no_targets, conf_r1_no_targets],
            mainline_landed=False,
        )
        folded_rec = fold_issue(iss_recovered, OWNER)
        self.assertFalse(is_mainline_confirm_valid(folded_rec, conf_r1_no_targets))
        acts_rec, _ = evaluate_issue(folded_rec, cfg)
        self.assertEqual(len(acts_rec), 1)
        self.assertEqual(acts_rec[0]["key"], f"ask:{REPO}#1:ask:合并主分支:mainline:p1:r2")
        self.assertEqual(acts_rec[0]["targets"], {REPO: {"base_branch": "main", "head": SHA_STAGE1}})

        # 2b) Even if mainline_status.verified is already True while live_targets recovered, a pre-snapshot target-less
        #     ask:合并主分支:mainline:p1:r1 approval is STILL treated as drifted (must NOT pass D1 or emit close:完成)!
        iss_rec_landed = self._build_completed_no_stage5_issue(
            extra_comments=[ask_r1_no_targets, conf_r1_no_targets],
            mainline_landed=True,
        )
        folded_rec_landed = fold_issue(iss_rec_landed, OWNER)
        self.assertFalse(is_mainline_confirm_valid(folded_rec_landed, conf_r1_no_targets))
        acts_rec_landed, _ = evaluate_issue(folded_rec_landed, cfg)
        self.assertEqual(len(acts_rec_landed), 1)
        self.assertEqual(acts_rec_landed[0]["key"], f"ask:{REPO}#1:ask:合并主分支:mainline:p1:r2")
        self.assertEqual(acts_rec_landed[0]["targets"], {REPO: {"base_branch": "main", "head": SHA_STAGE1}})

        # 3) CLI loop reask allows reasking target-less approved ask once snapshot recovers, and blocks when snapshot missing
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "loop-home"
            partner_dir = home / "roles" / "搭档"
            partner_dir.mkdir(parents=True)
            store_path = root / ".fake-forge.json"
            cfg_path = root / ".loop-config.json"
            cfg_path.write_text(json.dumps({"owner": OWNER, "repos": [REPO]}), encoding="utf-8")
            ff = FakeForge(store_path)
            wl = JsonlWriteLogStore(path=home / "write-log.jsonl")
            iss = ff.create_issue(REPO, "SnapshotRecoverReask", _design_doc_with_te(), OWNER, labels=["loop"])
            ref = iss["ref"]
            ff.data["repos"][REPO]["default_branch"] = "main"
            ff.data["repos"][REPO]["default_branch_head"] = SHA_ANCHOR
            ff.data["repos"][REPO]["default_branch_commits"] = [SHA_ANCHOR]
            ff.data["repos"][REPO]["branch_heads"] = {"main": SHA_ANCHOR, f"loop/team+api-1": SHA_STAGE1}
            ff.data["repos"][REPO]["baselines"] = {
                f"loop/team+api-1": {"anchor_sha": SHA_ANCHOR, "tip": SHA_STAGE1, "deleted": False}
            }
            ff.save()
            for rec in (
                {
                    "kind": "intake", "key": "intake", "by": "搭档",
                    "owner": OWNER, "source": "用户", "repos": [REPO],
                    "brought": {"需求说明": "正文", "设计": "正文", "测试期望": "正文", "阶段拆分": "无"},
                },
                {
                    "kind": "plan", "key": "plan:v1", "by": "搭档", "version": 1, "tier": "直行",
                    "stages": [{"id": "3.1", "name": "交付", "task": "t", "done_when": ["C1"]}],
                    "gates": {"进入阶段交付": "自动"}, "confirm": {"确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
                    "retro": False, "mainline_merge": True,
                },
                {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"},
                {"kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "session": "阶段", "title": "3.1", "done_when": ["C1"]},
                {"kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}]},
                {"kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "brief": "brief:3.1#1", "reason": "done"},
                ask_r1_no_targets,
                conf_r1_no_targets,
            ):
                _seed_comment(ff, wl, ref, rec)
            ff.set_pr(
                ref, "3.1#1", pr_id=f"{REPO}#31", head=SHA_STAGE1, state="merged", ci="pass",
                repo=REPO, base_branch="loop/team+api-1", landed_sha=SHA_STAGE1, baseline_tip_sha=SHA_STAGE1,
                after_comment_id=6,
            )
            raw_iss = ff.data["repos"][REPO]["issues"]["1"]
            raw_iss["merged_prs"] = {
                "3.1#1": {
                    "pr": f"{REPO}#31", "repo": REPO, "head": SHA_STAGE1, "base_branch": "loop/team+api-1",
                    "landed_sha": SHA_STAGE1, "baseline_tip_sha": SHA_STAGE1, "after_comment_id": 6,
                }
            }
            ff.save()

            # Snapshot missing -> reask fails instead of emitting target-less ask
            orig_inspect = FakeForge.inspect_mainline_landing

            def _missing_tip(self_ff: Any, *a: Any, **kw: Any) -> dict[str, Any]:
                return {
                    "verified": False,
                    "default_branch": "main",
                    "baseline_branch": "loop/team+api-1",
                    "baseline_deleted": False,
                    "baseline_tip": None,
                    "error": "branch read failed",
                }

            with mock.patch.object(FakeForge, "inspect_mainline_landing", _missing_tip):
                rc_fail, _, err_fail = _run_cli(
                    ["--store", str(store_path), "--config", str(cfg_path), "reask", "--ask", f"{ref}:ask:合并主分支:mainline:p1:r1"],
                    cwd=partner_dir,
                    home=home,
                )
            self.assertEqual(rc_fail, 1)
            self.assertIn("目标快照", err_fail)

            # Snapshot recovers while verified=True -> reask STILL succeeds (does not treat target-less r1 as valid!)
            def _valid_landed(self_ff: Any, *a: Any, **kw: Any) -> dict[str, Any]:
                return {
                    "verified": True,
                    "method": "direct_ancestry",
                    "default_branch": "main",
                    "baseline_branch": "loop/team+api-1",
                    "baseline_deleted": False,
                    "baseline_tip": SHA_STAGE1,
                    "anchor_sha": SHA_ANCHOR,
                    "verified_baseline_tip": SHA_STAGE1,
                    "verified_landed_sha": SHA_MAIN_LANDED,
                    "error": "",
                }

            with mock.patch.object(FakeForge, "inspect_mainline_landing", _valid_landed):
                rc_ok, out_ok, err_ok = _run_cli(
                    ["--store", str(store_path), "--config", str(cfg_path), "reask", "--ask", f"{ref}:ask:合并主分支:mainline:p1:r1"],
                    cwd=partner_dir,
                    home=home,
                )
            self.assertEqual(rc_ok, 0, err_ok)
            reask_payload = json.loads(out_ok)
            self.assertEqual(reask_payload["key"], "ask:合并主分支:mainline:p1:r2")
            ff.refresh()
            r2_rec = next(
                rec for c in ff.get_issue(ref)["comments"]
                if isinstance((rec := parse_comment_record(c)), dict) and rec.get("key") == "ask:合并主分支:mainline:p1:r2"
            )
            self.assertEqual(r2_rec.get("targets"), {REPO: {"base_branch": "main", "head": SHA_STAGE1}})
            del orig_inspect


class TestD43CloseAllSteps(unittest.TestCase):
    def _setup_ready_issue(
        self,
        root: Path,
        *,
        retro: bool = False,
        running_session: bool = False,
    ) -> tuple[Path, Path, Path, Path, FakeForge, JsonlWriteLogStore, str]:
        home = root / "loop-home"
        partner_dir = home / "roles" / "搭档"
        sched_dir = home / "roles" / "调度"
        partner_dir.mkdir(parents=True)
        sched_dir.mkdir(parents=True)
        store_path = root / ".fake-forge.json"
        cfg_path = root / ".loop-config.json"
        cfg_path.write_text(json.dumps({"owner": OWNER, "repos": [REPO]}), encoding="utf-8")

        ff = FakeForge(store_path)
        wl = JsonlWriteLogStore(path=home / "write-log.jsonl")
        iss = ff.create_issue(REPO, "CloseAllStepsDemo", _design_doc_with_te(), OWNER, labels=["loop"])
        ref = iss["ref"]
        _seed_comment(
            ff, wl, ref,
            {
                "kind": "intake", "key": "intake", "by": "搭档",
                "owner": OWNER, "source": "用户", "repos": [REPO],
                "brought": {"需求说明": "正文", "设计": "正文", "测试期望": "正文", "阶段拆分": "无"},
            },
        )
        _seed_comment(
            ff, wl, ref,
            {
                "kind": "plan", "key": "plan:v1", "by": "搭档", "version": 1, "tier": "直行",
                "stages": [{"id": "3.1", "name": "交付", "task": "t", "done_when": ["C1"]}],
                "gates": {"进入阶段交付": "自动"}, "confirm": {"确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
                "retro": retro, "mainline_merge": False,
            },
        )
        _seed_comment(ff, wl, ref, {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"})
        _seed_comment(
            ff, wl, ref,
            {
                "kind": "confirm", "key": "confirm:自动:确认开工:ask:入口:3.1:p0:r1", "by": "偏好",
                "stage": "3.1", "attempt": 1, "decision": "同意", "refs": ["plan:v1"],
            },
        )
        _seed_comment(
            ff, wl, ref,
            {
                "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                "title": "3.1", "session": "阶段", "done_when": ["C1"], "repos": [REPO],
            },
        )
        if not running_session:
            _seed_comment(
                ff, wl, ref,
                {
                    "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
                    "refs": ["brief:3.1#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                },
            )
            _seed_comment(
                ff, wl, ref,
                {
                    "kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                    "refs": ["brief:3.1#1"], "brief": "brief:3.1#1", "reason": "done",
                },
            )
            c_mc = _seed_comment(
                ff, wl, ref,
                {
                    "kind": "confirm",
                    "key": f"confirm:自动:合并进基线:3.1#1:{pr_token(f'{REPO}#31')}:{SHA_STAGE1[:8]}",
                    "by": "偏好", "stage": "3.1", "attempt": 1, "decision": "同意",
                    "pr": f"{REPO}#31", "head": SHA_STAGE1, "refs": ["receipt:3.1#1"],
                },
            )
            ff.reload()
            ff.set_pr(
                ref, "3.1#1", pr_id=f"{REPO}#31", repo=REPO, head=SHA_STAGE1,
                head_branch="loopwork/team+api-1-3.1-r1", base_branch="loop/team+api-1-main",
                state="merged", after_comment_id=c_mc["id"],
            )
            ff.data["repos"][REPO]["issues"][ref.rsplit("#", 1)[1]].setdefault("merged_prs", {})["3.1#1"] = {
                "pr": f"{REPO}#31",
                "head": SHA_STAGE1,
                "base_branch": "loop/team+api-1-main",
                "after_comment_id": c_mc["id"],
                "landed_sha": SHA_STAGE1,
                "baseline_tip_sha": SHA_STAGE1,
            }
            ff.save()
        else:
            ff.register_session(f"{ref}:brief:3.1#1")
        return home, partner_dir, sched_dir, cfg_path, ff, wl, ref

    def test_all_steps_happy_path_conflict_and_idempotent_replay(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, partner_dir, _, cfg_path, ff, _, ref = self._setup_ready_issue(root, retro=False)
            store_path = root / ".fake-forge.json"

            # 1) Single-command `--all-steps` finishes close_record -> close_issue -> label_done
            rc, out, err = _run_cli(
                [
                    "--store", str(store_path), "--config", str(cfg_path),
                    "close", "--issue", ref, "--result", "完成", "--reason", "全部完成", "--all-steps", "--json",
                ],
                cwd=partner_dir, home=home,
            )
            self.assertEqual(rc, 0, err)
            payload = json.loads(out)
            self.assertEqual(payload["status"], "已结束")
            self.assertTrue(payload["ended"])
            self.assertIsNone(payload["next_required"])
            self.assertEqual(payload["completed_steps"], ["close_record", "close_issue", "label_done"])
            self.assertIn("wakeup", payload)
            self.assertIs(payload["wakeup"]["scheduler"]["needed"], False)

            ff.refresh()
            iss_now = ff.get_issue(ref)
            self.assertEqual(iss_now["state"], "closed")
            self.assertIn("loop:已结束", iss_now["labels"])
            runtime = json.loads((home / "state/patrol-runtime.json").read_text(encoding="utf-8"))
            self.assertEqual(len(runtime["issues"][ref]["ended_anchor"]), 7)

            (home / "state/patrol-runtime.json").unlink()
            patrol_dir = home / "roles/巡检"
            patrol_dir.mkdir()
            with mock.patch.object(FakeForge, "get_pr", side_effect=AssertionError("unexpected PR read")), \
                    mock.patch.object(FakeForge, "find_prs", side_effect=AssertionError("unexpected PR list")), \
                    mock.patch.object(FakeForge, "inspect_baseline_integrity", side_effect=AssertionError("unexpected baseline probe")):
                rc, out, err = _run_cli(["--store", str(store_path), "--config", str(cfg_path), "patrol", "--dry-run"],
                                        cwd=patrol_dir, home=home)
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(out)["view_sync"][0]["status"], "in_sync")

            # 2) Conflicting result rejected rc=1
            rc_bad, _, err_bad = _run_cli(
                [
                    "--store", str(store_path), "--config", str(cfg_path),
                    "close", "--issue", ref, "--result", "暂停", "--reason", "冲突测试", "--all-steps", "--json",
                ],
                cwd=partner_dir, home=home,
            )
            self.assertEqual(rc_bad, 1)
            self.assertIn("冲突", err_bad)

            # 3) Matching result idempotent replay -> rc=0, completed_steps=[], zero new comments
            comment_count = len(ff.get_issue(ref)["comments"])
            rc_rep, out_rep, err_rep = _run_cli(
                [
                    "--store", str(store_path), "--config", str(cfg_path),
                    "close", "--issue", ref, "--result", "完成", "--reason", "全部完成", "--all-steps", "--json",
                ],
                cwd=partner_dir, home=home,
            )
            self.assertEqual(rc_rep, 0, err_rep)
            rep_payload = json.loads(out_rep)
            self.assertTrue(rep_payload["ended"])
            self.assertEqual(rep_payload["completed_steps"], [])
            ff.refresh()
            self.assertEqual(len(ff.get_issue(ref)["comments"]), comment_count)

    def test_all_steps_retro_two_phase_and_stop_sessions_pause(self) -> None:
        # Part A: retro=True pauses at loop:待复盘, then resumes after retro finishes
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, partner_dir, _, cfg_path, ff, wl, ref = self._setup_ready_issue(root, retro=True)
            store_path = root / ".fake-forge.json"

            cmd = [
                "--store", str(store_path), "--config", str(cfg_path),
                "close", "--issue", ref, "--result", "完成", "--reason", "完成待复盘", "--all-steps", "--json",
            ]
            rc1, out1, err1 = _run_cli(cmd, cwd=partner_dir, home=home)
            self.assertEqual(rc1, 0, err1)
            p1 = json.loads(out1)
            self.assertEqual(p1["status"], "待复盘")
            self.assertFalse(p1["ended"])
            self.assertEqual(p1["next_required"], "retro")
            self.assertEqual(p1["completed_steps"], ["close_record", "close_issue", "label_retro"])
            self.assertIs(p1["wakeup"]["scheduler"]["needed"], True)

            # Complete stage 6 retro & stop it
            ff.refresh()
            _seed_comment(
                ff, wl, ref,
                {
                    "kind": "brief", "key": "brief:6#1", "by": "调度", "stage": "6", "attempt": 1,
                    "title": "6", "session": "复盘", "done_when": ["复盘完成"], "repos": [REPO],
                },
            )
            _seed_comment(
                ff, wl, ref,
                {
                    "kind": "receipt", "key": "receipt:6#1", "by": "复盘", "stage": "6", "attempt": 1,
                    "refs": ["brief:6#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                },
            )
            _seed_comment(
                ff, wl, ref,
                {
                    "kind": "stopped", "key": "stopped:brief:6#1", "by": "调度", "stage": "6", "attempt": 1,
                    "refs": ["brief:6#1"], "brief": "brief:6#1", "reason": "done",
                },
            )

            # Re-run exact same command -> skips duplicate close, removes loop:待复盘, adds loop:已结束!
            rc2, out2, err2 = _run_cli(cmd, cwd=partner_dir, home=home)
            self.assertEqual(rc2, 0, err2)
            p2 = json.loads(out2)
            self.assertTrue(p2["ended"])
            self.assertEqual(p2["completed_steps"], ["label_done"])
            ff.refresh()
            labels = set(ff.get_issue(ref)["labels"])
            self.assertIn("loop:已结束", labels)
            self.assertNotIn("loop:待复盘", labels)

        # Part B: Unstopped running session pauses at stop_sessions
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, partner_dir, _, cfg_path, ff, wl, ref = self._setup_ready_issue(root, retro=False, running_session=True)
            store_path = root / ".fake-forge.json"

            cmd = [
                "--store", str(store_path), "--config", str(cfg_path),
                "close", "--issue", ref, "--result", "暂停", "--reason", "暂停需求", "--all-steps", "--json",
            ]
            rc1, out1, err1 = _run_cli(cmd, cwd=partner_dir, home=home)
            self.assertEqual(rc1, 0, err1)
            p1 = json.loads(out1)
            self.assertEqual(p1["status"], "待停会话")
            self.assertFalse(p1["ended"])
            self.assertEqual(p1["next_required"], "stop_sessions")
            self.assertEqual(p1["completed_steps"], ["close_record"])

            # Stop session and retry exact same command
            ff.refresh()
            ff.terminate_session(f"{ref}:brief:3.1#1")
            _seed_comment(
                ff, wl, ref,
                {
                    "kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                    "refs": ["brief:3.1#1"], "brief": "brief:3.1#1", "reason": "paused",
                },
            )
            rc2, out2, err2 = _run_cli(cmd, cwd=partner_dir, home=home)
            self.assertEqual(rc2, 0, err2)
            p2 = json.loads(out2)
            self.assertTrue(p2["ended"])
            self.assertEqual(p2["completed_steps"], ["close_issue", "label_done"])

    def test_all_steps_midway_fault_returns_rc3_or_rc4_and_recovers_on_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, partner_dir, _, cfg_path, ff, _, ref = self._setup_ready_issue(root, retro=False)
            store_path = root / ".fake-forge.json"
            cmd = [
                "--store", str(store_path), "--config", str(cfg_path),
                "close", "--issue", ref, "--result", "完成", "--reason", "中断恢复测试", "--all-steps", "--json",
            ]

            orig_update = FakeForge.update_issue

            def _fail_on_close_issue(self_ff: Any, issue_ref: str, **kwargs: Any) -> Any:
                if kwargs.get("state") == "closed":
                    raise ForgeNetworkError("simulated transient network drop")
                return orig_update(self_ff, issue_ref, **kwargs)

            with mock.patch.object(FakeForge, "update_issue", _fail_on_close_issue):
                rc_net, out_net, _ = _run_cli(cmd, cwd=partner_dir, home=home)
            self.assertEqual(rc_net, 3)
            p_net = json.loads(out_net)
            self.assertEqual(p_net["completed_steps"], ["close_record"])
            self.assertEqual(p_net["failed_step"], "close_issue")
            self.assertIn("--all-steps", p_net["retry_cmd"])

            # Non-retryable error after close_issue lands -> rc=4
            def _fail_on_label_done(self_ff: Any, issue_ref: str, **kwargs: Any) -> Any:
                if "labels" in kwargs and "loop:已结束" in kwargs["labels"]:
                    raise ForgeError("simulated hard failure on label_done")
                return orig_update(self_ff, issue_ref, **kwargs)

            with mock.patch.object(FakeForge, "update_issue", _fail_on_label_done):
                rc_hard, out_hard, _ = _run_cli(cmd, cwd=partner_dir, home=home)
            self.assertEqual(rc_hard, 4)
            p_hard = json.loads(out_hard)
            self.assertEqual(p_hard["completed_steps"], ["close_issue"])
            self.assertEqual(p_hard["failed_step"], "label_done")
            self.assertIn("--all-steps", p_hard["retry_cmd"])

            # Verbatim retry using emitted retry_cmd (which preserves --store & --config) recovers and finishes label_done!
            self.assertIn("--store", p_net["retry_cmd"])
            self.assertIn("--config", p_net["retry_cmd"])
            retry_argv = _split_retry_cmd(p_hard["retry_cmd"])
            self.assertEqual(retry_argv[0], "loop")
            rc_ok, out_ok, err_ok = _run_cli(retry_argv[1:], cwd=partner_dir, home=home)
            self.assertEqual(rc_ok, 0, err_ok)
            p_ok = json.loads(out_ok)
            self.assertTrue(p_ok["ended"])
            self.assertEqual(p_ok["completed_steps"], ["label_done"])

    def test_all_steps_reconcile_oserror_returns_stage_b_rc3_or_rc4_and_windows_retry_quoting(self) -> None:
        # 1) OSError during stepwise reconcile AFTER close_record landed in same call -> rc=4 + completed_steps + retry_cmd
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, partner_dir, _, cfg_path, ff, _, ref = self._setup_ready_issue(root, retro=False)
            store_path = root / ".fake-forge.json"
            cmd = [
                "--store", str(store_path), "--config", str(cfg_path),
                "close", "--issue", ref, "--result", "完成", "--reason", "对账异常恢复测试", "--all-steps", "--json",
            ]
            orig_reconcile = commands_session_mod.reconcile_issue
            # 0) Pre-write reconcile OSError (before close_record writes anything) -> rc=3 with retry_cmd
            with mock.patch.object(commands_session_mod, "reconcile_issue", side_effect=OSError("pre-write log I/O error")):
                rc_pre, out_pre, _ = _run_cli(cmd, cwd=partner_dir, home=home)
            self.assertEqual(rc_pre, 3, out_pre)
            p_pre = json.loads(out_pre)
            self.assertEqual(p_pre["completed_steps"], [])
            self.assertEqual(p_pre["failed_step"], "close_record")
            self.assertIn("--store", p_pre["retry_cmd"])

            call_n = 0

            def _fail_second_reconcile(*a: Any, **kw: Any) -> Any:
                nonlocal call_n
                call_n += 1
                if call_n == 2:
                    raise OSError("simulated write-log read I/O failure")
                return orig_reconcile(*a, **kw)

            with mock.patch.object(commands_session_mod, "reconcile_issue", _fail_second_reconcile):
                rc4, out4, _ = _run_cli(cmd, cwd=partner_dir, home=home)
            self.assertEqual(rc4, 4, out4)
            p4 = json.loads(out4)
            self.assertEqual(p4["completed_steps"], ["close_record"])
            self.assertEqual(p4["failed_step"], "close_issue")
            self.assertTrue(p4.get("landed_comment_ids"))
            self.assertIn("--store", p4["retry_cmd"])
            self.assertIn("--config", p4["retry_cmd"])

            # 2) On retry, close already exists remotely; if stepwise reconcile raises OSError before any write -> rc=3
            def _fail_first_reconcile(*a: Any, **kw: Any) -> Any:
                raise OSError("simulated transient write-log I/O failure")

            with mock.patch.object(commands_session_mod, "reconcile_issue", _fail_first_reconcile):
                rc3, out3, _ = _run_cli(_split_retry_cmd(p4["retry_cmd"])[1:], cwd=partner_dir, home=home)
            self.assertEqual(rc3, 3, out3)
            p3 = json.loads(out3)
            self.assertEqual(p3["completed_steps"], [])
            self.assertEqual(p3["failed_step"], "close_issue")
            self.assertIn("--store", p3["retry_cmd"])

            # 3) Running emitted retry_cmd verbatim once I/O recovers finishes closing the issue!
            rc_done, out_done, err_done = _run_cli(_split_retry_cmd(p3["retry_cmd"])[1:], cwd=partner_dir, home=home)
            self.assertEqual(rc_done, 0, err_done)
            p_done = json.loads(out_done)
            self.assertTrue(p_done["ended"])
            self.assertEqual(p_done["completed_steps"], ["close_issue", "label_done"])
            ff.refresh()
            self.assertEqual(ff.get_issue(ref)["state"], "closed")
            self.assertIn("loop:已结束", ff.get_issue(ref)["labels"])

        # 4) Windows quoting protects cmd.exe metacharacters (& | < > ^ ( ) % !) and spaces with double quotes
        with mock.patch.object(commands_session_mod.os, "name", "nt"):
            win_cmd = commands_session_mod._format_cli_command(
                [
                    "loop", "--store", r"C:\tmp\my store.json", "close", "--issue", "org/app#1",
                    "--reason", "研发&测试", "--all-steps", "--json",
                ]
            )
            win_meta = commands_session_mod._format_cli_command(
                ["loop", "close", "--reason", r'a|b<c>d^e(f) "g" h\ ']
            )
        self.assertNotIn("'", win_cmd)
        self.assertIn('"C:\\tmp\\my store.json"', win_cmd)
        self.assertIn('"研发&测试"', win_cmd)
        self.assertIn(r'"a|b<c>d^e(f) \"g\" h\ "', win_meta)


class TestTweakBBriefTEAttachment(unittest.TestCase):
    def _make_folded(self, *, stages: list[dict[str, Any]], with_te: bool) -> Any:
        recs = [
            {
                "kind": "intake", "key": "intake", "by": "搭档",
                "owner": OWNER, "source": "用户", "repos": [REPO],
                "brought": {"需求说明": "正文", "设计": "正文", "测试期望": "正文", "阶段拆分": "无"},
            },
            {
                "kind": "plan", "key": "plan:v1", "by": "搭档", "version": 1, "tier": "直行",
                "stages": stages,
                "gates": {"进入阶段交付": "自动"}, "confirm": {"确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
                "retro": False, "mainline_merge": True,
            },
        ]
        comments = []
        for idx, r in enumerate(recs, start=1):
            full = {"v": 1, "at": now_iso(), "stage": "", "refs": [], **r}
            comments.append({
                "id": idx, "author": OWNER, "url": f"https://example.invalid/{idx}",
                "body": render_record_comment("Demo", full, full["kind"]),
            })
        issue = {
            "repo": REPO, "number": 1, "ref": f"{REPO}#1", "title": "TE-Demo",
            "body": _design_doc_with_te(with_te=with_te),
            "state": "open", "labels": ["loop"], "comments": comments,
        }
        return fold_issue(issue, OWNER)

    def test_stage4_summary_alone_cannot_cover_individual_expectations(self) -> None:
        from xxn_lite_loop.record_validate import validate_receipt_against_context

        folded = self._make_folded(stages=[
            {"id": "4", "name": "环境验证", "task": "验收", "done_when": ["全部 TE 通过"]},
        ], with_te=True)
        _, body, criteria = render_brief_body(folded, "阶段", "4", 1, [])
        brief = {"done_when": criteria}
        checks = [{"id": "C1", "ok": True, "evidence": "列表检查通过"}]
        report = {"stage": "4", "status": "完成", "result": "通过", "checks": checks}
        with self.assertRaisesRegex(ValidationError, "TE-2"):
            validate_receipt_against_context(report, brief, [])
        self.assertIn("必跑", body)
        checks.extend([{"id": "TE-1", "ok": True, "evidence": "实跑|v1|列表已通过"},
                       {"id": "TE-2", "ok": True, "evidence": "复用|receipt:4#1|未改"}])
        with self.assertRaisesRegex(ValidationError, "TE-2"):
            validate_receipt_against_context(report, brief, [])
        checks[2]["evidence"] = "实跑|v1|详情已通过"
        validate_receipt_against_context(report, brief, [])

    def test_delivery_and_fix_briefs_attach_te_when_no_stage4_and_keep_contract_with_stage4(self) -> None:
        # 1) Route WITHOUT stage 4 -> 3.1 and 3.修-B1 briefs embed full TE
        folded_no4 = self._make_folded(
            stages=[{"id": "3.1", "name": "核心实现", "task": "实现", "done_when": ["TE-1 通过", "TE-2 通过"]}],
            with_te=True,
        )
        _, body_31_no4, _ = render_brief_body(folded_no4, "阶段", "3.1", 1, [])
        self.assertIn("TE-1: 验证 AC-1 零 preferences.yaml 时直行预设自动填充", body_31_no4)
        self.assertIn("TE-2: 验证 AC-2 无阶段 5 mainline_merge 闭环与一键关单", body_31_no4)
        self.assertIn("当前路线不含阶段 4", body_31_no4)

        _, body_fix_no4, _ = render_brief_body(folded_no4, "修复", "3.修-B1", 1, [], problems=["P1"])
        self.assertIn("TE-1: 验证 AC-1", body_fix_no4)

        # 2) Route WITH stage 4 -> 3.1 does NOT attach TE; stage 4 attaches TE unchanged
        folded_with4 = self._make_folded(
            stages=[
                {"id": "3.1", "name": "核心实现", "task": "实现", "done_when": ["C1"]},
                {"id": "4", "name": "环境验证", "task": "验收", "done_when": ["全部 TE 通过"]},
            ],
            with_te=True,
        )
        _, body_31_with4, _ = render_brief_body(folded_with4, "阶段", "3.1", 1, [])
        self.assertNotIn("TE-1: 验证 AC-1", body_31_with4)
        self.assertNotIn("测试期望（TE，当前路线不含阶段 4", body_31_with4)

        _, body_4_with4, _ = render_brief_body(folded_with4, "阶段", "4", 1, [])
        self.assertIn("测试期望（TE）：", body_4_with4)
        self.assertIn("TE-1: 验证 AC-1", body_4_with4)

        # 3) Route WITHOUT stage 4 and issue body has NO TE -> graceful handling
        folded_empty_te = self._make_folded(
            stages=[{"id": "3.1", "name": "核心实现", "task": "实现", "done_when": ["C1"]}],
            with_te=False,
        )
        _, body_no_te, _ = render_brief_body(folded_empty_te, "阶段", "3.1", 1, [])
        self.assertNotIn("测试期望（TE，当前路线不含阶段 4", body_no_te)


if __name__ == "__main__":
    unittest.main()
