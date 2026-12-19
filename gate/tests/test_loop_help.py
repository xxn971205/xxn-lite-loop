"""PR 1B unit & contract tests for read-only `loop help` wizard (`loop_help.py`)."""

from __future__ import annotations

import io
import json
import os
import re
import shlex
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
from xxn_lite_loop import guard  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop import loop_help as loop_help_mod  # noqa: E402
from xxn_lite_loop.forge import ForgeAuthError, ForgeNetworkError, ForgeRateLimitError  # noqa: E402
from xxn_lite_loop.loop_help import HELP_GUARDRAIL, HELP_SCHEMA_VERSION, probe_origin_remote  # noqa: E402
from xxn_lite_loop.skills_catalog import ALL_BUNDLED_SKILLS, RETIRED_SKILL_NAMES, SKILLS_REPO_DIR, check_no_host_or_model_binding  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.update_check import default_skill_roots  # noqa: E402

_INTERNAL_CODE_LEAK_RE = re.compile(
    r"(?:brief|ask|bell|confirm|ruling|patrol|receipt|stopped|void|plan|design):[^\s]+|loopwork/[^\s]+|\brun=(?:on|off)\b",
    re.IGNORECASE,
)
_ALL_ROLES: tuple[str | None, ...] = ("搭档", "调度", "巡检", "阶段", "修复", "裁决", "跟进", "复盘", None)


def _scrub_dynamic_skill_roots(text: str, roots: tuple[Path, ...]) -> str:
    tokens: list[str] = []
    for root in roots:
        for candidate in (str(root), str(root.resolve())):
            tokens.append(candidate)
            json_escaped = json.dumps(candidate, ensure_ascii=False)[1:-1]
            if json_escaped != candidate:
                tokens.append(json_escaped)
    cleaned = text
    for tok in sorted(set(tokens), key=len, reverse=True):
        cleaned = cleaned.replace(tok, "<SKILL_ROOT>")
    return cleaned


def _run_loop_cli(argv: list[str], *, cwd: Path, env_overrides: dict[str, str]) -> tuple[int, str, str]:
    out_buf, err_buf = io.StringIO(), io.StringIO()
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"LOOP_STORE", "LOOP_CONFIG", "LOOP_FORGE", "XXN_LOOP_SESSION_ROOT", "XXN_LOOP_SKILL_ROOTS"}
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


def _assert_no_internal_leaks_or_host_bindings(tc: unittest.TestCase, payload: dict[str, Any], redact_root: Path) -> None:
    texts = [str(payload.get("plain_summary") or ""), str(payload.get("guardrail") or "")]
    for rec in payload.get("recommendations") or []:
        texts.extend(str(rec.get(k) or "") for k in ("situation", "action", "partner_prompt", "readonly_cmd_hint"))
    for txt in texts:
        tc.assertIsNone(_INTERNAL_CODE_LEAK_RE.search(txt), f"Internal code leaked into plain text: {txt!r}")
        scrubbed = txt.replace(str(redact_root), "<TMP>").replace(str(redact_root.resolve()), "<TMP>")
        tc.assertEqual(check_no_host_or_model_binding(scrubbed), [], f"Host/model binding leaked: {scrubbed!r}")


class TestLoopHelpWizard(unittest.TestCase):
    def test_private_subagent_routing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            env = {"XXN_LOOP_HOME": str(home)}
            for value in ("null", "private-light", "[{model: private-light, use: 取证}, {model: private-heavy, use: 深审}]"):
                (home / "preferences.yaml").write_text(f"models:\n  subagent: {value}\n", encoding="utf-8")
                for method in ("intake", "planning", "delivery", "fix", "scheduler", "patrol", "verification"):
                    rc, out, err = _run_loop_cli(["help", "--method", method, "--bundle"], cwd=root, env_overrides=env)
                    self.assertEqual(rc, 0, err)
                    shown = value != "null" and method in ("intake", "planning", "delivery", "fix")
                    self.assertEqual("private-light" in out, shown)
                    if shown:
                        self.assertIn("不同厂商", out)
                        self.assertEqual("private-heavy" in out, "private-heavy" in value)
                for action in ("show", "check"):
                    rc, out, err = _run_loop_cli(["config", action], cwd=root, env_overrides=env)
                    self.assertEqual(rc, 0, err)
                    self.assertEqual("private-light" in out, value != "null")

    def test_config_topic_reports_effective_slots_without_model_names_or_writes(self) -> None:
        from xxn_lite_loop.config_schema import MODEL_ROLE_KEYS

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            env = {"XXN_LOOP_HOME": str(home)}

            def snapshot():
                return {p: p.read_bytes() if p.is_file() else None for p in root.rglob("*")}

            for configured in (False, True):
                if configured:
                    home.mkdir()
                    (home / "preferences.yaml").write_text(
                        "confirm:\n  测试期望: 开\nmodels:\n  scheduler: private-sched\n"
                        "  stage:\n    - model: private-primary\n      use: 规划\n    - private-second\n"
                        "  delivery: private-dev\n", encoding="utf-8")
                    cfg = root / "cfg.json"
                    cfg.write_text(json.dumps({"owner": "alice", "repos": ["o/r"]}), encoding="utf-8")
                    store = root / "store.json"
                    FakeForge(store).create_issue("o/r", "测试", "正文", "alice", labels=[])
                    env.update(LOOP_STORE=str(store), LOOP_CONFIG=str(cfg), LOOP_FORGE="fake")
                before = snapshot()
                args = ["help", "--topic", "config"]
                rc, out, err = _run_loop_cli([*args, "--json"], cwd=root, env_overrides=env)
                self.assertEqual(rc, 0, err)
                data = json.loads(out)
                self.assertEqual(data["schema_version"], 1)
                summary = data["config_summary"]
                self.assertTrue(summary["ok"], summary)
                self.assertEqual(bool(summary["deprecation_notices"]), configured)
                self.assertTrue(summary["optional_suggestions"])
                overview = summary["models_overview"]
                self.assertEqual(overview["total_slots"], 13)
                self.assertEqual(overview["configured_count"], 3 if configured else 0)
                self.assertIs(overview["stage_fallback_active"], configured)
                slots = {s["role"]: s for s in overview["slots"]}
                self.assertEqual(tuple(slots), MODEL_ROLE_KEYS)
                self.assertEqual(slots["fix"]["effective_source"], "host_default")
                self.assertEqual(slots["planning"]["effective_source"], "stage_fallback" if configured else "host_default")
                self.assertEqual(slots["planning"]["candidate_count"], 2 if configured else 0)
                self.assertIs(slots["planning"]["has_use_hints"], configured)
                if configured:
                    self.assertEqual(slots["delivery"]["effective_source"], "explicit")
                    self.assertEqual(slots["delivery"]["candidate_count"], 1)
                    self.assertEqual(data["wakeup"]["scheduler"]["model"], "private-sched")
                    for key in ("plain_summary", "recommendations"):
                        self.assertIn("旧", str(data[key]))
                rc, text, err = _run_loop_cli(args, cwd=root, env_overrides=env)
                self.assertEqual(rc, 0, err)
                self.assertEqual(snapshot(), before)
                self.assertEqual("配置兼容提示：" in text, configured)
                self.assertIn("模型槽位概览：", text)
                self.assertIn("可选配置建议：", text)
                self.assertEqual(text.count("下一步："), 1)
                plain = text + str(summary) + str(data["plain_summary"]) + str(data["recommendations"])
                self.assertNotIn("private-", plain)
                self.assertEqual(check_no_host_or_model_binding(_scrub_dynamic_skill_roots(plain, default_skill_roots())), [])

    def test_zero_config_no_origin_cold_start_creates_zero_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "missing-loop-home"
            work = root / "non-git-dir"
            work.mkdir()
            rc, out, err = _run_loop_cli(["help", "--json"], cwd=work, env_overrides={"XXN_LOOP_HOME": str(home)})
            self.assertEqual(rc, 0, err)
            payload = json.loads(out)
            self.assertEqual(payload["schema_version"], HELP_SCHEMA_VERSION)
            self.assertTrue(payload["readonly"])
            self.assertFalse(payload["status_available"])
            self.assertEqual(payload["topic"], "setup")
            self.assertEqual(payload["guardrail"], HELP_GUARDRAIL)
            self.assertTrue(payload["recommendations"])
            self.assertTrue(all(r["partner_prompt"].strip() for r in payload["recommendations"]))
            _assert_no_internal_leaks_or_host_bindings(self, payload, root)
            self.assertFalse(home.exists(), "Cold start must not create loop_home")
            self.assertEqual(list(work.iterdir()), [], "Cold start must not create any files in cwd")

            rc_txt, out_txt, err_txt = _run_loop_cli(["help"], cwd=work, env_overrides={"XXN_LOOP_HOME": str(home)})
            self.assertEqual(rc_txt, 0, err_txt)
            self.assertIn("初次上手", out_txt)
            self.assertIn(HELP_GUARDRAIL, out_txt)
            self.assertFalse(home.exists())
            self.assertEqual(list(work.iterdir()), [])

    def test_real_github_and_gitlab_origin_without_fake_store_uses_real_backend(self) -> None:
        cases = (
            ("github", "https://github.com/acme/demo.git", "acme/demo"),
            ("gitlab", "git@gitlab.example.com:team/demo.git", "team/demo"),
        )
        for kind, remote_url, repo_slug in cases:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                home = root / "empty-home"
                work = root / "repo-work"
                work.mkdir()

                backing = FakeForge(root / f"backing-{kind}.json")
                iss = backing.create_issue(repo_slug, "真实后端需求", "正文", "alice", labels=["loop"])
                ref = iss["ref"]
                _seed_record(backing, ref, "alice", {
                    "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                    "at": "2026-12-01T10:00:00+08:00", "owner": "alice", "source": "用户", "repos": [repo_slug],
                    "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                }, write_log_home=home)
                _seed_record(backing, ref, "alice", {
                    "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                    "at": "2026-12-01T10:01:00+08:00", "version": 1, "tier": "直行",
                    "stages": [{"id": "1", "name": "需求承接", "task": "澄清", "done_when": ["完成"]}],
                    "gates": {"进入需求规划": "自动"},
                }, write_log_home=home)
                _seed_record(backing, ref, "alice", {
                    "v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [],
                    "at": "2026-12-01T10:02:00+08:00", "state": "on",
                }, write_log_home=home)
                _seed_record(backing, ref, "alice", {
                    "v": 1, "kind": "brief", "key": "brief:1#1", "by": "调度", "stage": "1", "attempt": 1,
                    "refs": [], "at": "2026-12-01T10:03:00+08:00", "title": "承接", "session": "阶段",
                    "done_when": ["完成"],
                }, write_log_home=home)
                backing.set_session(f"{ref}:brief:1#1", state="running")
                backing.read_only = False

                orig_run = subprocess.run

                def _fake_git_run(cmd: Any, *a: Any, **kw: Any) -> Any:
                    if isinstance(cmd, (list, tuple)) and "remote" in cmd and "get-url" in cmd:
                        return subprocess.CompletedProcess(cmd, 0, stdout=remote_url + "\n", stderr="")
                    return orig_run(cmd, *a, **kw)

                with (
                    mock.patch("xxn_lite_loop.loop_help.subprocess.run", side_effect=_fake_git_run),
                    mock.patch("xxn_lite_loop.forge_factory.subprocess.run", side_effect=_fake_git_run),
                    mock.patch("xxn_lite_loop.forge_factory.create_multi_repo_forge", return_value=(backing, "alice")) as mock_create,
                ):
                    rc, out, err = _run_loop_cli(["help", "--json"], cwd=work, env_overrides={"XXN_LOOP_HOME": str(home)})

                self.assertEqual(rc, 0, err)
                mock_create.assert_called_once()
                self.assertEqual(mock_create.call_args.kwargs["default_forge"], kind)
                payload = json.loads(out)
                self.assertTrue(payload["status_available"])
                self.assertEqual(payload["topic"], "running")
                self.assertIn("真实后端需求", payload["plain_summary"])
                self.assertFalse(backing.read_only, "read_only flag should be restored in finally")
                self.assertFalse((work / ".fake-forge.json").exists())

    def test_git_probe_timeout_and_execution_errors_fail_closed_rc1(self) -> None:
        def _timeout_runner(*_a: Any, **_kw: Any) -> Any:
            raise subprocess.TimeoutExpired(cmd=["git"], timeout=5.0)

        def _missing_git(*_a: Any, **_kw: Any) -> Any:
            raise FileNotFoundError("git not found")

        def _dubious_git(cmd: Any, *_a: Any, **_kw: Any) -> Any:
            return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: detected dubious ownership in repository")

        for label, runner in (("timeout", _timeout_runner), ("missing", _missing_git), ("dubious", _dubious_git)):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                res = probe_origin_remote(tmp, runner=runner)
                self.assertEqual(res.status, "git_error")
                self.assertTrue(res.error)

                home = Path(tmp) / "home"
                work = Path(tmp) / "work"
                work.mkdir()
                with mock.patch("xxn_lite_loop.loop_help.subprocess.run", side_effect=runner):
                    rc, out, err = _run_loop_cli(["help", "--json"], cwd=work, env_overrides={"XXN_LOOP_HOME": str(home)})
                self.assertEqual(rc, 1)
                self.assertEqual(out.strip(), "")
                self.assertIn("ERROR:", err)
                self.assertFalse(home.exists())

    def test_explicit_missing_target_or_auth_or_network_errors_never_fake_cold_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            work = root / "work"
            work.mkdir()
            env = {"XXN_LOOP_HOME": str(home)}

            # 1. Explicit missing --store
            missing_store = root / "nope.json"
            cfg_file = root / "cfg.json"
            cfg_file.write_text(json.dumps({"owner": "alice", "repos": ["o/r"]}), encoding="utf-8")
            rc, _, err = _run_loop_cli(
                ["--store", str(missing_store), "--config", str(cfg_file), "help", "--json"], cwd=work, env_overrides=env
            )
            self.assertEqual(rc, 1)
            self.assertIn("ERROR:", err)
            self.assertFalse(missing_store.exists())

            # 2. Explicit missing --config
            rc, _, err = _run_loop_cli(["--config", str(root / "missing-cfg.json"), "help", "--json"], cwd=work, env_overrides=env)
            self.assertEqual(rc, 1)
            self.assertIn("ERROR:", err)

            # 3. Explicit broken JSON --config
            bad_cfg = root / "bad.json"
            bad_cfg.write_text("{not-json", encoding="utf-8")
            rc, _, err = _run_loop_cli(["--config", str(bad_cfg), "help", "--json"], cwd=work, env_overrides=env)
            self.assertEqual(rc, 1)
            self.assertIn("ERROR:", err)

            # 4. Explicit missing --issue & unowned --issue
            store_path = root / "store.json"
            ff = FakeForge(store_path)
            other_iss = ff.create_issue("o/r", "他人需求", "正文", "bob", labels=["loop"])
            for bad_ref in ("o/r#999", other_iss["ref"]):
                rc, _, err = _run_loop_cli(
                    ["--store", str(store_path), "--config", str(cfg_file), "help", "--issue", bad_ref, "--json"],
                    cwd=work, env_overrides=env,
                )
                self.assertEqual(rc, 1)
                self.assertIn("ERROR:", err)

            # 5. Real backend auth error -> rc=1; network/rate-limit -> rc=3
            for exc_obj, expected_rc in (
                (ForgeAuthError("401 unauthorized"), 1),
                (ForgeNetworkError("timeout"), 3),
                (ForgeRateLimitError("429 rate limited"), 3),
            ):
                with mock.patch("xxn_lite_loop.loop_help.build_cli_runtime", side_effect=exc_obj):
                    rc, _, err = _run_loop_cli(
                        ["--forge", "github", "help", "--json"], cwd=work, env_overrides=env
                    )
                self.assertEqual(rc, expected_rc)
                self.assertIn("ERROR:", err)

    def test_skill_and_skills_resolution_personal_override_no_network_and_bad_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            work = root / "work"
            work.mkdir()
            env = {"XXN_LOOP_HOME": str(home)}

            with mock.patch("xxn_lite_loop.loop_help.build_cli_runtime") as mock_rt:
                rc, out, err = _run_loop_cli(["help", "--skill", "how", "--json"], cwd=work, env_overrides=env)
            self.assertEqual(rc, 0, err)
            mock_rt.assert_not_called()
            payload = json.loads(out)
            self.assertEqual(payload["topic"], "skills")
            self.assertFalse(payload["status_available"])
            self.assertEqual(len(payload["skills"]), 1)
            self.assertEqual(payload["skills"][0]["source"], "默认")
            self.assertEqual(Path(payload["skills"][0]["path"]), (SKILLS_REPO_DIR / "how" / "SKILL.md").resolve())

            rc_lh, out_lh, err_lh = _run_loop_cli(["help", "--skill", "xxn-lite-loop-help", "--json"], cwd=work, env_overrides=env)
            self.assertEqual(rc_lh, 0, err_lh)
            self.assertEqual(
                Path(json.loads(out_lh)["skills"][0]["path"]),
                (SKILLS_REPO_DIR / "xxn-lite-loop-help" / "SKILL.md").resolve(),
            )

            # Retired name `loop-help` returns rc=1 with explicit rename guidance.
            rc_ret, _, err_ret = _run_loop_cli(["help", "--skill", "loop-help", "--json"], cwd=work, env_overrides=env)
            self.assertEqual(rc_ret, 1)
            self.assertIn("xxn-lite-loop-help", err_ret)
            self.assertIn("loop help --skill xxn-lite-loop-help", err_ret)

            # Personal override wins over bundled copy.
            override = home / "skills" / "how" / "SKILL.md"
            override.parent.mkdir(parents=True)
            override.write_text("---\nname: how\n---\n个人覆盖版本\n", encoding="utf-8")
            rc_ov, out_ov, err_ov = _run_loop_cli(["help", "--skill", "how", "--json"], cwd=work, env_overrides=env)
            self.assertEqual(rc_ov, 0, err_ov)
            ov_skill = json.loads(out_ov)["skills"][0]
            self.assertEqual(ov_skill["source"], "个人")
            self.assertEqual(Path(ov_skill["path"]), override.resolve())

            rc_fmc, out_fmc, err_fmc = _run_loop_cli(["help", "--skill", "fix-merge-conflicts", "--json"], cwd=work, env_overrides=env)
            self.assertEqual(rc_fmc, 0, err_fmc)
            fmc_skill = json.loads(out_fmc)["skills"][0]
            self.assertEqual(fmc_skill["source"], "默认")
            self.assertEqual(
                Path(fmc_skill["path"]),
                (SKILLS_REPO_DIR / "fix-merge-conflicts" / "SKILL.md").resolve(),
            )

            rc_all, out_all, err_all = _run_loop_cli(["help", "--skills", "--json"], cwd=work, env_overrides=env)
            self.assertEqual(rc_all, 0, err_all)
            all_skills = json.loads(out_all)["skills"]
            self.assertEqual(len(all_skills), len(ALL_BUNDLED_SKILLS))
            self.assertEqual(len(all_skills), 27)

            # Invalid/unknown skill returns rc=1.
            for bad in ("../how", "unknown-skill-xyz"):
                rc_b, _, err_b = _run_loop_cli(["help", "--skill", bad, "--json"], cwd=work, env_overrides=env)
                self.assertEqual(rc_b, 1)
                self.assertIn("ERROR:", err_b)

    def test_multi_state_issues_topics_questions_sanitization_corrupt_prefs_and_text_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            home.mkdir()
            work = root / "work"
            work.mkdir()
            store_path = root / "store.json"
            cfg_path = root / "cfg.json"
            cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["o/r"]}), encoding="utf-8")
            ff = FakeForge(store_path)

            def _base_issue(title: str) -> str:
                iss = ff.create_issue("o/r", title, "正文", "alice", labels=["loop"])
                _seed_record(ff, iss["ref"], "alice", {
                    "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                    "at": "2026-12-01T10:00:00+08:00", "owner": "alice", "source": "用户", "repos": ["o/r"],
                    "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                }, write_log_home=home)
                return iss["ref"]

            # 1. waiting_user (with deliberate internal codes in ask body/topic to verify sanitization)
            ref_wait = _base_issue("等确认需求")
            _seed_record(ff, ref_wait, "alice", {
                "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:01:00+08:00", "version": 1, "tier": "定型",
                "stages": [{"id": "1", "name": "需求承接", "task": "澄清", "done_when": ["完成"]}],
                "gates": {"进入需求规划": "确认"},
            })
            _seed_record(ff, ref_wait, "alice", {
                "v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:02:00+08:00", "state": "on",
            })
            _seed_record(ff, ref_wait, "alice", {
                "v": 1, "kind": "ask", "key": "ask:入口:1:p1:r1", "by": "调度", "stage": "1", "refs": [],
                "at": "2026-12-01T10:03:00+08:00", "topic": "确认进入需求规划 brief:1#1",
                "options": ["通过", "拒绝"],
            }, human="请确认 ask:入口:1:p1:r1")

            # 2. blocked (unit stuck)
            ref_blk = _base_issue("卡住需求")
            _seed_record(ff, ref_blk, "alice", {
                "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:01:00+08:00", "version": 1, "tier": "直行",
                "stages": [{"id": "1", "name": "需求承接", "task": "澄清", "done_when": ["完成"]}],
                "gates": {},
            })
            _seed_record(ff, ref_blk, "alice", {
                "v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:02:00+08:00", "state": "on",
            })
            _seed_record(ff, ref_blk, "alice", {
                "v": 1, "kind": "brief", "key": "brief:1#1", "by": "调度", "stage": "1", "attempt": 1,
                "refs": [], "at": "2026-12-01T10:03:00+08:00", "title": "承接", "session": "阶段", "done_when": ["完成"],
            })
            _seed_record(ff, ref_blk, "alice", {
                "v": 1, "kind": "receipt", "key": "receipt:1#1", "by": "阶段", "stage": "1", "attempt": 1,
                "refs": ["brief:1#1"], "at": "2026-12-01T10:04:00+08:00", "status": "卡住",
                "reason": "依赖接口不通 loopwork/demo",
            })
            _seed_record(ff, ref_blk, "alice", {
                "v": 1, "kind": "stopped", "key": "stopped:1#1", "by": "调度", "stage": "1", "attempt": 1,
                "brief": "brief:1#1", "refs": ["brief:1#1", "receipt:1#1"],
                "at": "2026-12-01T10:05:00+08:00", "reason": "已交回执",
            })

            # 3. retro (close with retro=true -> lifecycle 复盘中)
            ref_retro = _base_issue("复盘需求")
            _seed_record(ff, ref_retro, "alice", {
                "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:01:00+08:00", "version": 1, "tier": "直行", "retro": True,
                "stages": [{"id": "1", "name": "需求承接", "task": "澄清", "done_when": ["完成"]}],
                "gates": {},
            })
            _seed_record(ff, ref_retro, "alice", {
                "v": 1, "kind": "close", "key": "close", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:06:00+08:00", "result": "完成", "reason": "已交付", "at_stage": "1",
            })
            ff.update_issue(ref_retro, state="closed", labels=["loop", "loop:待复盘"])

            # 4. running
            ref_run = _base_issue("在跑需求")
            _seed_record(ff, ref_run, "alice", {
                "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:01:00+08:00", "version": 1, "tier": "直行",
                "stages": [{"id": "1", "name": "需求承接", "task": "澄清", "done_when": ["完成"]}],
                "gates": {},
            })
            _seed_record(ff, ref_run, "alice", {
                "v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:02:00+08:00", "state": "on",
            })
            _seed_record(ff, ref_run, "alice", {
                "v": 1, "kind": "brief", "key": "brief:1#1", "by": "调度", "stage": "1", "attempt": 1,
                "refs": [], "at": "2026-12-01T10:03:00+08:00", "title": "承接", "session": "阶段", "done_when": ["完成"],
            })
            ff.set_session(f"{ref_run}:brief:1#1", state="running")

            # 5. idle (未开工/已停)
            ref_idle = _base_issue("待启动需求")

            base_argv = ["--store", str(store_path), "--config", str(cfg_path), "help"]
            env = {"XXN_LOOP_HOME": str(home)}
            for ref, expected_topic in (
                (ref_wait, "waiting_user"),
                (ref_blk, "blocked"),
                (ref_retro, "retro"),
                (ref_run, "running"),
                (ref_idle, "idle"),
            ):
                with self.subTest(ref=ref, expected_topic=expected_topic):
                    rc, out, err = _run_loop_cli([*base_argv, "--issue", ref, "--json"], cwd=work, env_overrides=env)
                    self.assertEqual(rc, 0, err)
                    payload = json.loads(out)
                    self.assertEqual(payload["topic"], expected_topic)
                    self.assertTrue(payload["status_available"])
                    self.assertEqual(payload["guardrail"], HELP_GUARDRAIL)
                    _assert_no_internal_leaks_or_host_bindings(self, payload, root)

            # --topic stuck & --question matching
            rc_st, out_st, _ = _run_loop_cli([*base_argv, "--topic", "stuck", "--json"], cwd=work, env_overrides=env)
            self.assertEqual(rc_st, 0)
            self.assertEqual(json.loads(out_st)["topic"], "blocked")

            rc_q1, out_q1, _ = _run_loop_cli([*base_argv, "--question", "现在卡在哪了？", "--json"], cwd=work, env_overrides=env)
            self.assertEqual(rc_q1, 0)
            self.assertEqual(json.loads(out_q1)["topic"], "blocked")

            rc_q2, out_q2, _ = _run_loop_cli([*base_argv, "--question", "怎么配个人习惯？", "--json"], cwd=work, env_overrides=env)
            self.assertEqual(rc_q2, 0)
            self.assertEqual(json.loads(out_q2)["topic"], "config")

            # Text output mode
            rc_t, out_t, err_t = _run_loop_cli([*base_argv, "--issue", ref_wait], cwd=work, env_overrides=env)
            self.assertEqual(rc_t, 0, err_t)
            self.assertIn("发给搭档：", out_t)
            self.assertIn(HELP_GUARDRAIL, out_t)
            self.assertIsNone(_INTERNAL_CODE_LEAK_RE.search(out_t))

            # Corrupt non-explicit personal preferences.yaml degrades gracefully in config_summary
            (home / "preferences.yaml").write_text("v: 999\nunknown_bad_key: true\n", encoding="utf-8")
            rc_badp, out_badp, err_badp = _run_loop_cli(["help", "--json"], cwd=work, env_overrides=env)
            self.assertEqual(rc_badp, 0, err_badp)
            badp = json.loads(out_badp)
            self.assertFalse(badp["config_summary"]["ok"])
            self.assertTrue(any("配置" in r["situation"] for r in badp["recommendations"]))

    def test_guard_allows_loop_help_for_all_roles_and_none(self) -> None:
        for role in _ALL_ROLES:
            for tokens in (["help"], ["help", "--json"], ["help", "--skill", "how"], ["help", "--skills"]):
                with self.subTest(role=role, tokens=tokens):
                    ok, _, _ = guard._evaluate_loop_cli(tokens, 0, role)
                    self.assertTrue(ok, f"loop guard unexpectedly blocked `loop {' '.join(tokens)}` for role={role!r}")

    def test_r1_regressions_explicit_missing_unknown_origin_cross_repo_skill_env_and_status_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            home.mkdir()
            env_base = {"XXN_LOOP_HOME": str(home)}

            # B1a: --forge github --store /missing.json must fail closed (rc=1), never ignore explicit missing store.
            work_empty = root / "empty"
            work_empty.mkdir()
            rc_ms, _, err_ms = _run_loop_cli(
                ["--forge", "github", "--store", str(root / "nonexistent.json"), "help", "--json"],
                cwd=work_empty,
                env_overrides=env_base,
            )
            self.assertEqual(rc_ms, 1)
            self.assertIn("store", err_ms)

            # B1b: empty --issue= must fail closed (rc=1), never fall back to cold start.
            rc_ei, _, err_ei = _run_loop_cli(
                ["help", "--issue=", "--json"],
                cwd=work_empty,
                env_overrides=env_base,
            )
            self.assertEqual(rc_ei, 1)
            self.assertIn("--issue", err_ei)

            # B2: configured origin with unknown host domain must NOT be misclassified as cold start (rc=1).
            def _unknown_host_runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(cmd, 0, stdout="git@code.example.com:team/app.git\n", stderr="")

            with mock.patch("xxn_lite_loop.loop_help.subprocess.run", side_effect=_unknown_host_runner), mock.patch(
                "xxn_lite_loop.forge_factory.subprocess.run", side_effect=_unknown_host_runner
            ):
                rc_unk, _, err_unk = _run_loop_cli(["help", "--json"], cwd=work_empty, env_overrides=env_base)
            self.assertEqual(rc_unk, 1)
            self.assertIn("平台", err_unk)

            # B4: LOOP_FORGE=github in env must NOT block local --skill / --skills even when remote auth fails.
            env_with_forge = {**env_base, "LOOP_FORGE": "github"}
            with mock.patch(
                "xxn_lite_loop.loop_help.build_cli_runtime",
                side_effect=AssertionError("skill-only lookup must not initialize remote forge"),
            ):
                rc_sk1, out_sk1, err_sk1 = _run_loop_cli(
                    ["help", "--skill", "xxn-lite-loop-help", "--json"], cwd=work_empty, env_overrides=env_with_forge
                )
                self.assertEqual(rc_sk1, 0, err_sk1)
                p_sk1 = json.loads(out_sk1)
                self.assertEqual(p_sk1["topic"], "skills")
                self.assertEqual(len(p_sk1["skills"]), 1)
                self.assertTrue(Path(p_sk1["skills"][0]["path"]).is_file())

                rc_sk2, out_sk2, err_sk2 = _run_loop_cli(
                    ["help", "--skills", "--json"], cwd=work_empty, env_overrides=env_with_forge
                )
                self.assertEqual(rc_sk2, 0, err_sk2)
                p_sk2 = json.loads(out_sk2)
                self.assertEqual(len(p_sk2["skills"]), 27)
                self.assertIn("全部 27 个", p_sk2["plain_summary"])

            rc, out, err = _run_loop_cli(["help", "--topic", "retro", "--json"], cwd=work_empty, env_overrides=env_base)
            self.assertEqual(rc, 0, err)
            retro = json.loads(out)
            self.assertEqual(retro["topic"], "retro")
            self.assertIn("xxn-lite-loop-retro", {s["name"] for s in retro["skills"]})

            # N2: --topic skills (without --skills) reports recommended count, not total catalog size.
            rc_ts, out_ts, err_ts = _run_loop_cli(
                ["help", "--topic", "skills", "--json"], cwd=work_empty, env_overrides=env_base
            )
            self.assertEqual(rc_ts, 0, err_ts)
            p_ts = json.loads(out_ts)
            self.assertIn("推荐", p_ts["plain_summary"])
            self.assertNotIn("共找到", p_ts["plain_summary"])

            # B3: cross-repo --issue team/B#1 run from repo A must load repo B preferences via repo_dirs (limit 9, not A's 4).
            repo_a = root / "repo-a"
            repo_b = root / "repo-b"
            (repo_a / ".xxn-loop").mkdir(parents=True)
            (repo_b / ".xxn-loop").mkdir(parents=True)
            (repo_a / ".xxn-loop" / "preferences.yaml").write_text("review_limit: 4\n", encoding="utf-8")
            (repo_b / ".xxn-loop" / "preferences.yaml").write_text("review_limit: 9\n", encoding="utf-8")

            store_path = root / "cross-store.json"
            cfg_path = root / "cross-config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "owner": "alice",
                        "repos": ["team/A", "team/B"],
                        "repo_dirs": {"team/A": str(repo_a), "team/B": str(repo_b)},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            ff = FakeForge(store_path)
            iss_b = ff.create_issue("team/B", "跨仓目标需求", "# 设计", "alice", labels=["loop"])
            ref_b = iss_b["ref"]
            _seed_record(ff, ref_b, "alice", {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:00:00+08:00", "source": "口头", "repos": ["team/B"], "title": "跨仓目标需求",
            })
            rc_cr, out_cr, err_cr = _run_loop_cli(
                ["--store", str(store_path), "--config", str(cfg_path), "help", "--issue", ref_b, "--json"],
                cwd=repo_a,
                env_overrides=env_base,
            )
            self.assertEqual(rc_cr, 0, err_cr)
            p_cr = json.loads(out_cr)
            self.assertEqual(p_cr["config_summary"]["effective_summary"]["review_limit"], 9)
            self.assertEqual(Path(p_cr["config_summary"]["repo_dir"]).resolve(), repo_b.resolve())

            # B5a: single retro issue + --topic stuck keeps topic="retro" (never contradicts with idle summary).
            retro_store = root / "retro-ended-store.json"
            retro_cfg = root / "retro-ended-cfg.json"
            retro_cfg.write_text(json.dumps({"owner": "alice", "repos": ["team/app"]}, ensure_ascii=False), encoding="utf-8")
            ff2 = FakeForge(retro_store)
            iss_r = ff2.create_issue("team/app", "复盘中任务", "# 设计", "alice", labels=["loop", "loop:待复盘"])
            ref_r = iss_r["ref"]
            _seed_record(ff2, ref_r, "alice", {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:00:00+08:00", "source": "口头", "repos": ["team/app"], "title": "复盘中任务",
            }, write_log_home=home)
            _seed_record(ff2, ref_r, "alice", {
                "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:01:00+08:00", "version": 1, "tier": "直行", "retro": True,
                "stages": [{"id": "1", "name": "需求承接", "task": "澄清", "done_when": ["完成"]}], "gates": {},
            })
            _seed_record(ff2, ref_r, "alice", {
                "v": 1, "kind": "close", "key": "close", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:06:00+08:00", "result": "完成", "reason": "已交付", "at_stage": "1",
            })
            ff2.update_issue(ref_r, state="closed", labels=["loop", "loop:待复盘"])

            rc_rs, out_rs, err_rs = _run_loop_cli(
                ["--store", str(retro_store), "--config", str(retro_cfg), "help", "--issue", ref_r, "--topic", "stuck", "--json"],
                cwd=work_empty,
                env_overrides=env_base,
            )
            self.assertEqual(rc_rs, 0, err_rs)
            p_rs = json.loads(out_rs)
            self.assertEqual(p_rs["topic"], "retro")
            self.assertIn(ref_r, p_rs["plain_summary"])
            self.assertNotIn("没有进行中", p_rs["plain_summary"])

            # B5b: explicit ended issue with --include-ended mentions issue ref and ended state in summary & recommendations.
            iss_e = ff2.create_issue("team/app", "已结单老需求", "# 设计", "alice", labels=["loop", "loop:已结束"])
            ref_e = iss_e["ref"]
            _seed_record(ff2, ref_e, "alice", {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:00:00+08:00", "source": "口头", "repos": ["team/app"], "title": "已结单老需求",
            })
            _seed_record(ff2, ref_e, "alice", {
                "v": 1, "kind": "close", "key": "close", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:06:00+08:00", "result": "完成", "reason": "已交付", "at_stage": "1",
            })
            ff2.update_issue(ref_e, state="closed", labels=["loop", "loop:已结束"])

            rc_en, out_en, err_en = _run_loop_cli(
                ["--store", str(retro_store), "--config", str(retro_cfg), "help", "--issue", ref_e, "--include-ended", "--json"],
                cwd=work_empty,
                env_overrides=env_base,
            )
            self.assertEqual(rc_en, 0, err_en)
            p_en = json.loads(out_en)
            self.assertIn(ref_e, p_en["plain_summary"])
            self.assertIn("已结束", p_en["plain_summary"])
            self.assertTrue(any(ref_e in r["situation"] for r in p_en["recommendations"]))

    def test_r2_regressions_no_credential_leak_and_default_fake_config_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            home.mkdir()
            env_base = {"XXN_LOOP_HOME": str(home)}

            # R2 B1: unparseable origin URL with embedded credentials must NOT leak secret to stderr/stdout.
            work_cred = root / "cred-repo"
            work_cred.mkdir()
            secret_token = "ghp_secret_test_token_987654321"

            def _cred_url_runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=f"https://alice:{secret_token}@code.example.com/single-segment.git\n", stderr=""
                )

            with mock.patch("xxn_lite_loop.loop_help.subprocess.run", side_effect=_cred_url_runner):
                rc_c, out_c, err_c = _run_loop_cli(["help", "--json"], cwd=work_cred, env_overrides=env_base)
            self.assertEqual(rc_c, 1)
            self.assertNotIn(secret_token, err_c)
            self.assertNotIn(secret_token, out_c)
            self.assertNotIn("https://alice:", err_c)
            self.assertIn("无法解析", err_c)

            # R2 B2: default cwd `.fake-forge.json` + `.loop-config.json` (infrastructure-only) + personal YAML (prod_verify=true)
            # + cross-repo B (review_limit=9) must produce identical config_summary & runtime config.
            repo_a = root / "repo-a-default"
            repo_b = root / "repo-b-default"
            (repo_a / ".xxn-loop").mkdir(parents=True)
            (repo_b / ".xxn-loop").mkdir(parents=True)
            (repo_a / ".xxn-loop" / "preferences.yaml").write_text("review_limit: 4\n", encoding="utf-8")
            (repo_b / ".xxn-loop" / "preferences.yaml").write_text("review_limit: 9\n", encoding="utf-8")
            (home / "preferences.yaml").write_text("prod_verify: true\n", encoding="utf-8")

            (repo_a / ".loop-config.json").write_text(
                json.dumps(
                    {
                        "owner": "alice",
                        "repos": ["team/A", "team/B"],
                        "repo_dirs": {"team/A": str(repo_a), "team/B": str(repo_b)},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            ff = FakeForge(repo_a / ".fake-forge.json")
            iss_b = ff.create_issue("team/B", "默认Fake跨仓需求", "# 设计", "alice", labels=["loop"])
            ref_b = iss_b["ref"]
            _seed_record(ff, ref_b, "alice", {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:00:00+08:00", "source": "口头", "repos": ["team/B"], "title": "默认Fake跨仓需求",
            })

            rc_def, out_def, err_def = _run_loop_cli(
                ["help", "--issue", ref_b, "--json"],
                cwd=repo_a,
                env_overrides=env_base,
            )
            self.assertEqual(rc_def, 0, err_def)
            p_def = json.loads(out_def)
            eff = p_def["config_summary"]["effective_summary"]
            self.assertEqual(eff["review_limit"], 9)
            self.assertTrue(eff["prod_verify"])
            self.assertEqual(Path(p_def["config_summary"]["repo_dir"]).resolve(), repo_b.resolve())

    def test_pr_b_onboarding_states_text_cards_next_steps_and_epilog(self) -> None:
        parser = loop_mod.build_parser()
        self.assertIn("首次使用或不知道下一步：运行 loop help（只读向导）", parser.format_help())

        def _assert_next_steps_parseable(payload: dict[str, Any], redact_root: Path) -> None:
            steps = payload.get("next_steps")
            self.assertIsInstance(steps, list)
            self.assertTrue(steps)
            for step in steps:
                tokens = shlex.split(step["cmd"])
                self.assertEqual(tokens[0], "loop")
                parser.parse_args(tokens[1:])
                self.assertIsInstance(step["writes"], bool)
                self.assertIsNone(_INTERNAL_CODE_LEAK_RE.search(step["why"]))
                scrubbed = step["why"].replace(str(redact_root), "<TMP>")
                self.assertEqual(check_no_host_or_model_binding(scrubbed), [])

        def _init_git(repo_dir: Path, remote_url: str) -> None:
            repo_dir.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), capture_output=True, check=True)
            subprocess.run(["git", "remote", "add", "origin", remote_url], cwd=str(repo_dir), capture_output=True, check=True)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            empty_dir = root / "empty"
            empty_dir.mkdir()
            env = {"XXN_LOOP_HOME": str(home)}

            # 1. Cold start (ready machine, non-git dir, 0 repos) -> onboard_repo directly (no host.yaml step), zero writes
            rc1, out1, err1 = _run_loop_cli(["help", "--json"], cwd=empty_dir, env_overrides=env)
            self.assertEqual(rc1, 0, err1)
            p1 = json.loads(out1)
            self.assertEqual(p1["schema_version"], 1)
            self.assertEqual(p1["onboarding_state"], "repo_unregistered")
            self.assertEqual(p1["work_state"], "unknown")
            self.assertEqual(p1["entry_mode"], "onboard_repo")
            self.assertEqual(p1["pending_setup"], [])
            self.assertNotIn("host_profiled", p1["doctor_summary"])
            self.assertEqual(p1["onboarding"]["repo"]["registration"], "not_applicable")
            self.assertIsNone(p1["onboarding"]["repo"]["slug"])
            self.assertIsNone(p1["onboarding"]["repo"]["in_git_repo"])
            _assert_next_steps_parseable(p1, root)
            _assert_no_internal_leaks_or_host_bindings(self, p1, root)
            self.assertFalse(home.exists())

            rc1_t, out1_t, err1_t = _run_loop_cli(["help"], cwd=empty_dir, env_overrides=env)
            self.assertEqual(rc1_t, 0, err1_t)
            lines1 = out1_t.splitlines()
            self.assertTrue(lines1[1].startswith("当前状态：本仓未登记 ｜ 未读取 ｜ 入口：仓库接入"))
            self.assertEqual(sum(1 for ln in lines1 if ln.startswith("下一步：")), 1)
            self.assertNotIn("host.yaml", out1_t)
            self.assertLess(out1_t.index("下一步："), out1_t.index(HELP_GUARDRAIL))

            # 1b. Residual legacy JSON preference keys -> `loop help` still runs (rc=0) and reports keys + preferences.yaml
            legacy_home = root / "legacy-pref-home"
            legacy_home.mkdir()
            (legacy_home / ".loop-config.json").write_text(
                json.dumps({"owner": "alice", "repos": ["acme/legacy"], "models": {"stage": "old"}, "retro": False}),
                encoding="utf-8",
            )
            rc_leg, out_leg, err_leg = _run_loop_cli(
                ["help", "--json"], cwd=empty_dir, env_overrides={"XXN_LOOP_HOME": str(legacy_home)}
            )
            self.assertEqual(rc_leg, 0, err_leg)
            p_leg = json.loads(out_leg)
            self.assertFalse(p_leg["doctor_summary"]["ok"])
            self.assertFalse(p_leg["config_summary"]["ok"])
            self.assertIn("models", p_leg["config_summary"]["error"])
            self.assertIn("retro", p_leg["config_summary"]["error"])
            self.assertIn("preferences.yaml", p_leg["config_summary"]["error"])
            self.assertEqual(p_leg["onboarding_state"], "machine_cold")
            self.assertEqual(p_leg["entry_mode"], "bootstrap_machine")

            # 6. Skill-only -> onboarding_state=None, entry_mode=None, work_state="unknown"
            rc_sk, out_sk, err_sk = _run_loop_cli(["help", "--skill", "how", "--json"], cwd=empty_dir, env_overrides=env)
            self.assertEqual(rc_sk, 0, err_sk)
            p_sk = json.loads(out_sk)
            self.assertIsNone(p_sk["onboarding_state"])
            self.assertIsNone(p_sk["entry_mode"])
            self.assertEqual(p_sk["work_state"], "unknown")
            _assert_next_steps_parseable(p_sk, root)

            # 2. Unregistered git repo + 0 issues (local .fake-forge.json, explicit_target=False) -> topic=setup, onboard_repo
            repo_unreg = root / "repo-unreg"
            _init_git(repo_unreg, "https://github.com/acme/unreg.git")
            FakeForge(repo_unreg / ".fake-forge.json").save()
            (repo_unreg / ".loop-config.json").write_text(
                json.dumps({"owner": "alice", "repos": ["acme/unreg"]}), encoding="utf-8",
            )
            rc2, out2, err2 = _run_loop_cli(["help", "--json"], cwd=repo_unreg, env_overrides=env)
            self.assertEqual(rc2, 0, err2)
            p2 = json.loads(out2)
            self.assertEqual(p2["topic"], "setup")
            self.assertEqual(p2["onboarding_state"], "repo_unregistered")
            self.assertEqual(p2["work_state"], "idle")
            self.assertEqual(p2["entry_mode"], "onboard_repo")
            self.assertNotIn("host_profiled", p2["doctor_summary"])
            self.assertEqual(p2["onboarding"]["repo"]["registration"], "unregistered")
            self.assertIn("acme/unreg", p2["plain_summary"])
            _assert_next_steps_parseable(p2, root)
            _assert_no_internal_leaks_or_host_bindings(self, p2, root)

            # 3. Unregistered repo with team hints.md (verify block) -> repo_half_configured + known_verify_cmd
            hints_file = repo_unreg / ".xxn-loop" / "hints.md"
            hints_file.parent.mkdir(parents=True)
            hints_file.write_text(
                "# 仓库提示词\n\n<!-- loop-init:verify-begin -->\n- 本地验证命令：`uv run pytest`\n<!-- loop-init:verify-end -->\n",
                encoding="utf-8",
            )
            rc3, out3, err3 = _run_loop_cli(["help", "--json"], cwd=repo_unreg, env_overrides=env)
            self.assertEqual(rc3, 0, err3)
            p3 = json.loads(out3)
            self.assertEqual(p3["onboarding_state"], "repo_half_configured")
            self.assertEqual(p3["entry_mode"], "onboard_repo")
            self.assertTrue(p3["onboarding"]["repo"]["team_hints"])
            self.assertEqual(p3["onboarding"]["repo"]["known_verify_cmd"], "uv run pytest")
            self.assertIn("uv run pytest", p3["plain_summary"])
            _assert_next_steps_parseable(p3, root)

            # 4. Registered in loop_home/.loop-config.json with different local_path -> unbound -> repo_half_configured
            other_clone = root / "elsewhere"
            other_clone.mkdir()
            home.mkdir(parents=True, exist_ok=True)
            (home / ".loop-config.json").write_text(
                json.dumps(
                    {
                        "forge": "auto",
                        "owner": "alice",
                        "repos": ["acme/unreg"],
                        "repos_config": {"acme/unreg": {"forge": "github", "host": "github.com", "local_path": str(other_clone)}},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            rc4, out4, err4 = _run_loop_cli(["help", "--json"], cwd=repo_unreg, env_overrides=env)
            self.assertEqual(rc4, 0, err4)
            p4 = json.loads(out4)
            self.assertEqual(p4["onboarding"]["repo"]["registration"], "unbound")
            self.assertEqual(p4["onboarding_state"], "repo_half_configured")
            self.assertEqual(p4["entry_mode"], "onboard_repo")
            self.assertIn("本地路径不是当前目录", p4["plain_summary"])
            _assert_next_steps_parseable(p4, root)

            # 5. Zero-config (0 repos) with waiting_user issue + retired override -> attend_work + pending_setup
            cold_home = root / "cold-wait-home"
            retired_name = next(iter(RETIRED_SKILL_NAMES))
            (cold_home / "skills" / retired_name).mkdir(parents=True)
            wait_repo = root / "wait-repo"
            _init_git(wait_repo, "https://github.com/acme/wait.git")
            ff_wait = FakeForge(wait_repo / ".fake-forge.json")
            iss = ff_wait.create_issue("acme/wait", "等用户确认需求", "正文", "alice", labels=["loop"])
            ref = iss["ref"]
            _seed_record(ff_wait, ref, "alice", {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:00:00+08:00", "owner": "alice", "source": "用户", "repos": ["acme/wait"],
                "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            }, write_log_home=cold_home)
            _seed_record(ff_wait, ref, "alice", {
                "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:01:00+08:00", "version": 1, "tier": "定型",
                "stages": [{"id": "1", "name": "需求承接", "task": "澄清", "done_when": ["完成"]}],
                "gates": {"进入需求规划": "确认"},
            })
            _seed_record(ff_wait, ref, "alice", {
                "v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T10:02:00+08:00", "state": "on",
            })
            _seed_record(ff_wait, ref, "alice", {
                "v": 1, "kind": "ask", "key": "ask:入口:1:p1:r1", "by": "调度", "stage": "1", "refs": [],
                "at": "2026-12-01T10:03:00+08:00", "topic": "确认范围", "options": ["通过", "拒绝"],
            })
            (wait_repo / ".loop-config.json").write_text(
                json.dumps({"owner": "alice", "repos": ["acme/wait"]}), encoding="utf-8",
            )
            rc5, out5, err5 = _run_loop_cli(
                ["help", "--json"], cwd=wait_repo, env_overrides={"XXN_LOOP_HOME": str(cold_home)},
            )
            self.assertEqual(rc5, 0, err5)
            p5 = json.loads(out5)
            self.assertEqual(p5["onboarding_state"], "repo_unregistered")
            self.assertEqual(p5["work_state"], "waiting_user")
            self.assertEqual(p5["entry_mode"], "attend_work")
            self.assertEqual(p5["pending_setup"], ["onboard_repo", "rename_skill_override"])
            self.assertEqual(len(p5["onboarding"]["machine"]["retired_skill_overrides"]), 1)
            _assert_next_steps_parseable(p5, root)
            _assert_no_internal_leaks_or_host_bindings(self, p5, root)

            # 7. rc=1 auth error & rc=3 network error emit single 下一步 line on stderr
            for exc_obj, exp_rc, exp_snippet in (
                (ForgeAuthError("401 unauthorized"), 1, "gh auth status"),
                (ForgeNetworkError("timeout"), 3, "稍后重试"),
            ):
                with mock.patch("xxn_lite_loop.loop_help.build_cli_runtime", side_effect=exc_obj):
                    rc_e, _, err_e = _run_loop_cli(["--forge", "github", "help"], cwd=empty_dir, env_overrides=env)
                self.assertEqual(rc_e, exp_rc)
                self.assertIn("ERROR:", err_e)
                self.assertIn("下一步：", err_e)
                self.assertIn(exp_snippet, err_e)
                self.assertEqual(check_no_host_or_model_binding(err_e), [])

    def test_loop_help_surfaces_dual_root_legacy_and_protected_notices_with_contract_18(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            loop_home = root / "loop-home"
            work = root / "work"
            work.mkdir()

            agents_root = fake_home / ".agents" / "skills"
            compat_root = fake_home / ".claude" / "skills"
            (agents_root / "xxn-lite-loop" / "references").mkdir(parents=True)
            (agents_root / "xxn-lite-loop" / "SKILL.md").write_text("# xxn-lite-loop (v3.0.0)\n", encoding="utf-8")
            (compat_root / "xxn-lite-loop" / ".git").mkdir(parents=True)
            (compat_root / "xxn-lite-loop" / "scripts").mkdir(parents=True)
            (compat_root / "xxn-lite-loop" / "SKILL.md").write_text("# xxn-lite-loop (v3.0.0)\n", encoding="utf-8")

            env = {
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "XXN_LOOP_HOME": str(loop_home),
            }
            dyn_roots = default_skill_roots(env=env)
            self.assertEqual(dyn_roots, (agents_root, compat_root))

            rc_j, out_j, err_j = _run_loop_cli(["help", "--json"], cwd=work, env_overrides=env)
            self.assertEqual(rc_j, 0, err_j)
            payload = json.loads(out_j)
            drifts = payload["update_summary"]["skill_drifts"]
            self.assertEqual(len(drifts), 2)
            self.assertEqual(drifts[0]["status"], "legacy")
            self.assertEqual(drifts[0]["legacy_entries"], ["references"])
            self.assertNotIn("manual_cleanup_reason", drifts[0])
            self.assertEqual(drifts[1]["status"], "legacy")
            self.assertEqual(drifts[1]["legacy_entries"], ["scripts"])
            self.assertEqual(drifts[1]["manual_cleanup_reason"], "git_checkout")
            self.assertFalse(loop_home.exists())

            rc_t, out_t, err_t = _run_loop_cli(["help"], cwd=work, env_overrides=env)
            self.assertEqual(rc_t, 0, err_t)
            self.assertIn("旧版 v2 残留目录（检测到 references）", out_t)
            self.assertIn(f"loop-install --target {agents_root}", out_t)
            self.assertIn("旧版 v2 残留目录（检测到 scripts）", out_t)
            self.assertIn("安装器不会自动覆盖或清理", out_t)
            self.assertIn("手动", out_t)
            self.assertNotEqual(check_no_host_or_model_binding(out_t), [])
            scrubbed_t = _scrub_dynamic_skill_roots(out_t, dyn_roots)
            self.assertEqual(check_no_host_or_model_binding(scrubbed_t, label="loop help legacy text"), [])

            scrubbed_j = _scrub_dynamic_skill_roots(out_j, dyn_roots)
            self.assertEqual(check_no_host_or_model_binding(scrubbed_j, label="loop help legacy json"), [])

            if os.name != "nt":
                sym_root = root / "sym-skill-root"
                sym_root.mkdir()
                sym_target = root / "sym-v2-target"
                (sym_target / "hooks").mkdir(parents=True)
                (sym_target / "SKILL.md").write_text("# xxn-lite-loop\n", encoding="utf-8")
                (sym_root / "xxn-lite-loop").symlink_to(sym_target, target_is_directory=True)
                env_sym = {**env, "XXN_LOOP_SKILL_ROOTS": str(sym_root)}

                rc_sj, out_sj, err_sj = _run_loop_cli(["help", "--json"], cwd=work, env_overrides=env_sym)
                self.assertEqual(rc_sj, 0, err_sj)
                sym_drift = json.loads(out_sj)["update_summary"]["skill_drifts"][0]
                self.assertEqual(sym_drift["status"], "legacy")
                self.assertEqual(sym_drift["manual_cleanup_reason"], "symlink")
                self.assertEqual(sym_drift["legacy_entries"], ["hooks"])

                rc_st, out_st, err_st = _run_loop_cli(["help"], cwd=work, env_overrides=env_sym)
                self.assertEqual(rc_st, 0, err_st)
                self.assertIn("符号链接", out_st)
                self.assertIn("安装器不会自动覆盖或清理", out_st)
                self.assertIn("手动", out_st)
                self.assertEqual(check_no_host_or_model_binding(out_st, label="loop help symlink text"), [])

    def test_unused_load_status_readonly_wrapper_removed(self) -> None:
        self.assertFalse(hasattr(loop_help_mod, "_load_status_readonly"))
        self.assertTrue(callable(getattr(loop_help_mod, "_load_status_readonly_with_meta", None)))

    def test_help_method_ignores_legacy_methods_without_repo_or_config(self) -> None:
        from xxn_lite_loop.engine.render import METHOD_NAMES, METHODS_REPO_DIR

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "missing-loop-home"
            bare_dir = root / "bare-non-git"
            bare_dir.mkdir()
            env = {"XXN_LOOP_HOME": str(home), "HOME": str(root), "USERPROFILE": str(root)}

            with mock.patch("xxn_lite_loop.loop_help.run_help", side_effect=AssertionError("run_help must not run")):
                for name in METHOD_NAMES:
                    rc, out, err = _run_loop_cli(["help", "--method", name], cwd=bare_dir, env_overrides=env)
                    self.assertEqual(rc, 0, f"--method {name} failed: {err}")
                    expected = (METHODS_REPO_DIR / f"{name}.md").read_text(encoding="utf-8")
                    self.assertEqual(out.strip(), expected.strip())
            self.assertFalse(home.exists(), "loop help --method must be strictly read-only")
            self.assertEqual(list(bare_dir.iterdir()), [])

            (home / "methods").mkdir(parents=True)
            (home / "methods" / "patrol.md").write_text("OLD_PATROL", encoding="utf-8")
            rc, out, err = _run_loop_cli(["help", "--method", "patrol"], cwd=bare_dir, env_overrides=env)
            self.assertEqual(rc, 0, err)
            self.assertEqual(out.strip(), (METHODS_REPO_DIR / "patrol.md").read_text(encoding="utf-8").strip())
            override_text = "# 个人覆盖交付方法论\n\nPERSONAL_DELIVERY_METHOD_OVERRIDE\n"
            (home / "methods" / "delivery.md").write_text(override_text, encoding="utf-8")
            rc_ov, out_ov, err_ov = _run_loop_cli(["help", "--method", "delivery"], cwd=bare_dir, env_overrides=env)
            self.assertEqual(rc_ov, 0, err_ov)
            self.assertEqual(out_ov.strip(), (METHODS_REPO_DIR / "delivery.md").read_text(encoding="utf-8").strip())

            rc_fb, out_fb, err_fb = _run_loop_cli(["help", "--method", "common"], cwd=bare_dir, env_overrides=env)
            self.assertEqual(rc_fb, 0, err_fb)
            self.assertIn("Loop 通用方法论", out_fb)

            for bad_name in ("", "unknown", "delivery.md", "../common", "CON", "common/extra"):
                with self.subTest(bad_name=bad_name):
                    rc_bad, out_bad, err_bad = _run_loop_cli(
                        ["help", "--method", bad_name], cwd=bare_dir, env_overrides=env
                    )
                    self.assertEqual(rc_bad, 1)
                    self.assertEqual(out_bad, "")
                    self.assertIn("ERROR:", err_bad)

            (home / "methods" / "fix.md").write_bytes(b"\xff\xfe\x00invalid-utf8")
            rc_corrupt, out_corrupt, err_corrupt = _run_loop_cli(
                ["help", "--method", "fix"], cwd=bare_dir, env_overrides=env
            )
            self.assertEqual(rc_corrupt, 0, err_corrupt)
            self.assertEqual(out_corrupt.strip(), (METHODS_REPO_DIR / "fix.md").read_text(encoding="utf-8").strip())

            (home / "methods" / "ruling.md").mkdir()
            rc_dir, out_dir, err_dir = _run_loop_cli(
                ["help", "--method", "ruling"], cwd=bare_dir, env_overrides=env
            )
            self.assertEqual(rc_dir, 0, err_dir)
            self.assertEqual(out_dir.strip(), (METHODS_REPO_DIR / "ruling.md").read_text(encoding="utf-8").strip())

            outside = root / "outside-secret.md"
            outside.write_text("SECRET\n", encoding="utf-8")
            sym_path = home / "methods" / "intake.md"
            try:
                os.symlink(outside, sym_path)
            except (OSError, NotImplementedError):
                pass
            else:
                rc_sym, out_sym, err_sym = _run_loop_cli(
                    ["help", "--method", "intake"], cwd=bare_dir, env_overrides=env
                )
                self.assertEqual(rc_sym, 0, err_sym)
                self.assertEqual(out_sym.strip(), (METHODS_REPO_DIR / "intake.md").read_text(encoding="utf-8").strip())

            for role in _ALL_ROLES:
                ok, reason, _ = guard._evaluate_loop_cli(["loop", "help", "--method", "delivery"], 1, role)
                self.assertTrue(ok, f"guard blocked `loop help --method` for role={role!r}: {reason}")

    def test_te7_help_method_bundle_matrix_and_guard_allow(self) -> None:
        from xxn_lite_loop.engine.render import METHODS_REPO_DIR
        from xxn_lite_loop.remote_path_guard import assert_no_remote_local_path_leaks

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "missing-home"
            bare_dir = root / "bare-no-repo"
            bare_dir.mkdir()
            repo_dir = root / "demo-repo"
            repo_sub = repo_dir / "pkg" / "sub"
            repo_sub.mkdir(parents=True)
            env = {"XXN_LOOP_HOME": str(home), "HOME": str(root), "USERPROFILE": str(root)}

            with mock.patch("xxn_lite_loop.loop_help.run_help", side_effect=AssertionError("run_help must not run")):
                rc_only, out_only, err_only = _run_loop_cli(["help", "--bundle"], cwd=bare_dir, env_overrides=env)
                self.assertEqual(rc_only, 1)
                self.assertEqual(out_only, "")
                self.assertIn("ERROR:", err_only)
                self.assertIn("--method", err_only)

                rc_bad, out_bad, err_bad = _run_loop_cli(
                    ["help", "--method", "unknown", "--bundle"], cwd=bare_dir, env_overrides=env
                )
                self.assertEqual(rc_bad, 1)
                self.assertEqual(out_bad, "")
                self.assertIn("ERROR:", err_bad)

                rc_bare, out_bare, err_bare = _run_loop_cli(
                    ["help", "--method", "delivery", "--bundle"], cwd=bare_dir, env_overrides=env
                )
                self.assertEqual(rc_bare, 0, err_bare)
                self.assertFalse(home.exists(), "--bundle must not create loop_home")
                self.assertEqual(list(bare_dir.iterdir()), [])
                self.assertIn("`common.md`（来源：默认）", out_bare)
                self.assertIn("`delivery.md`（来源：默认）", out_bare)
                self.assertNotIn("[提示词]", out_bare)
                self.assertIn((METHODS_REPO_DIR / "common.md").read_text(encoding="utf-8").strip()[:40], out_bare)
                self.assertIn((METHODS_REPO_DIR / "delivery.md").read_text(encoding="utf-8").strip()[:40], out_bare)
                assert_no_remote_local_path_leaks(out_bare, context="bundle-bare")
                self.assertEqual(check_no_host_or_model_binding(out_bare, label="bundle-bare"), [])

                rc_com, out_com, err_com = _run_loop_cli(
                    ["help", "--method", "common", "--bundle"], cwd=bare_dir, env_overrides=env
                )
                self.assertEqual(rc_com, 0, err_com)
                self.assertEqual(out_com.count("`common.md`（来源："), 1, out_com)

                (home / "methods").mkdir(parents=True)
                (home / "methods" / "delivery.md").write_text("OLD_DELIVERY", encoding="utf-8")
                (home / "methods" / "common.md").write_text("# 个人通用\nPERSONAL_COMMON_BUNDLE_7\n", encoding="utf-8")
                (home / "hints.md").write_text("# 个人提示\nPERSONAL_HINT_BUNDLE_7\n", encoding="utf-8")
                (repo_dir / ".xxn-loop").mkdir(parents=True)
                (repo_dir / ".xxn-loop" / "hints.md").write_text("# 仓库提示\nREPO_HINT_BUNDLE_7\n", encoding="utf-8")

                rc_full, out_full, err_full = _run_loop_cli(
                    ["help", "--method", "delivery", "--bundle", "--repo-dir", str(repo_dir)],
                    cwd=bare_dir,
                    env_overrides=env,
                )
                self.assertEqual(rc_full, 0, err_full)
                self.assertTrue(out_full.startswith(out_bare.strip()))
                self.assertNotIn("OLD_DELIVERY", out_full)
                self.assertIn("`delivery.md`（来源：默认）", out_full)
                self.assertIn("`.xxn-loop/hints.md`（来源：仓库", out_full)
                self.assertIn("`<loop_home>/hints.md`（来源：个人", out_full)
                self.assertNotIn("PERSONAL_COMMON_BUNDLE_7", out_full)
                idx_common = out_full.index("`common.md`（来源：默认）")
                idx_delivery = out_full.index("`delivery.md`（来源：默认）")
                idx_repo_hint = out_full.index("REPO_HINT_BUNDLE_7")
                idx_pers_hint = out_full.index("PERSONAL_HINT_BUNDLE_7")
                self.assertLess(idx_common, idx_delivery)
                self.assertLess(idx_delivery, idx_repo_hint)
                self.assertLess(idx_repo_hint, idx_pers_hint)
                self.assertNotIn(str(root), out_full)
                assert_no_remote_local_path_leaks(out_full, context="bundle-full")

                rc_sub, out_sub, err_sub = _run_loop_cli(
                    ["help", "--method", "delivery", "--bundle"], cwd=repo_sub, env_overrides=env
                )
                self.assertEqual(rc_sub, 0, err_sub)
                self.assertIn("REPO_HINT_BUNDLE_7", out_sub)
                self.assertIn("PERSONAL_HINT_BUNDLE_7", out_sub)

                rc_com_h, out_com_h, err_com_h = _run_loop_cli(
                    ["help", "--method", "common", "--bundle"], cwd=repo_dir, env_overrides=env
                )
                self.assertEqual(rc_com_h, 0, err_com_h)
                self.assertTrue(out_com_h.startswith(out_com.strip()))
                self.assertIn("REPO_HINT_BUNDLE_7", out_com_h)
                self.assertIn("PERSONAL_HINT_BUNDLE_7", out_com_h)

                (home / "hints.md").write_bytes(b"\xff\xfe\x00corrupt-hints")
                rc_corrupt_h, out_corrupt_h, err_corrupt_h = _run_loop_cli(
                    ["help", "--method", "delivery", "--bundle"], cwd=repo_dir, env_overrides=env
                )
                self.assertEqual(rc_corrupt_h, 0, err_corrupt_h)
                self.assertTrue(out_corrupt_h.startswith(out_bare.strip()))
                self.assertIn("REPO_HINT_BUNDLE_7", out_corrupt_h)
                self.assertNotIn("`<loop_home>/hints.md`", out_corrupt_h)

            for role in (*_ALL_ROLES, None):
                ok, reason, _ = guard._evaluate_loop_cli(
                    ["loop", "help", "--method", "delivery", "--bundle"], 1, role
                )
                self.assertTrue(ok, f"guard blocked `loop help --method --bundle` for role={role!r}: {reason}")

    def test_te2_help_patrol_capability_three_states_and_clean_plain_text(self) -> None:
        from datetime import datetime, timezone

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            work = root / "non-git-dir"
            work.mkdir()
            snap_file = root / "sessions.json"

            # 1) standard_fallback (no snapshot, no prescreen)
            env_base = {"XXN_LOOP_HOME": str(home), "XXN_LOOP_PATROL_PRESCREEN_CMD": "", "XXN_LOOP_HOST_SESSIONS": ""}
            rc_j1, out_j1, err_j1 = _run_loop_cli(["help", "--json"], cwd=work, env_overrides=env_base)
            rc_t1, out_t1, err_t1 = _run_loop_cli(["help"], cwd=work, env_overrides=env_base)
            self.assertEqual(rc_j1, 0, err_j1)
            self.assertEqual(rc_t1, 0, err_t1)
            p1 = json.loads(out_j1)
            self.assertEqual(p1["patrol_capability"]["mode"], "standard_fallback")
            self.assertFalse(p1["patrol_capability"]["snapshot_trusted"])
            self.assertNotIn("0-token", p1["plain_summary"].lower())
            self.assertIn("巡检能力：", out_t1)
            self.assertNotIn("H6", out_t1)
            _assert_no_internal_leaks_or_host_bindings(self, p1, root)
            self.assertIsNone(_INTERNAL_CODE_LEAK_RE.search(out_t1))
            self.assertEqual(check_no_host_or_model_binding(_scrub_dynamic_skill_roots(out_t1, default_skill_roots())), [])
            self.assertFalse(home.exists())

            # 2) snapshot_only (trusted CLI snapshot, no prescreen)
            snap_file.write_text(
                json.dumps(
                    {
                        "v": 1,
                        "trusted": True,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                        "max_age_seconds": 300,
                        "sessions": {},
                    }
                ),
                encoding="utf-8",
            )
            rc_j2, out_j2, err_j2 = _run_loop_cli(
                ["--host-sessions", str(snap_file), "help", "--json"], cwd=work, env_overrides=env_base
            )
            self.assertEqual(rc_j2, 0, err_j2)
            p2 = json.loads(out_j2)
            self.assertEqual(p2["patrol_capability"]["mode"], "snapshot_only")
            self.assertEqual(p2["patrol_capability"]["snapshot_source"], "cli")
            self.assertTrue(p2["patrol_capability"]["snapshot_trusted"])

            # 3) zero_token_ready (trusted snapshot + executable prescreen command)
            env_ready = {**env_base, "XXN_LOOP_PATROL_PRESCREEN_CMD": f'"{sys.executable}"'}
            rc_j3, out_j3, err_j3 = _run_loop_cli(
                ["--host-sessions", str(snap_file), "help", "--json"], cwd=work, env_overrides=env_ready
            )
            rc_t3, out_t3, err_t3 = _run_loop_cli(
                ["--host-sessions", str(snap_file), "help"], cwd=work, env_overrides=env_ready
            )
            self.assertEqual(rc_j3, 0, err_j3)
            self.assertEqual(rc_t3, 0, err_t3)
            p3 = json.loads(out_j3)
            self.assertEqual(p3["patrol_capability"]["mode"], "zero_token_ready")
            self.assertTrue(p3["patrol_capability"]["prescreen_executable"])
            self.assertIn("巡检能力：已就绪", out_t3)
            self.assertNotIn("H6", out_t3)
            _assert_no_internal_leaks_or_host_bindings(self, p3, root)


if __name__ == "__main__":
    unittest.main()
