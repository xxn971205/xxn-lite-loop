from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop.config_schema import (
    CONCURRENCY_FIELDS,
    DEFAULT_CONFIRM,
    DEFAULT_GATES,
    FOLLOW_FIELDS,
    MODEL_ROLE_KEYS,
    PATROL_FIELDS,
    PERSONAL_TOP_LEVEL_KEYS,
    REPO_TOP_LEVEL_KEYS,
    EffectivePreferences,
    parse_preferences_yaml,
    validate_preferences_mapping,
)
from xxn_lite_loop.config_template import render_config_template
from xxn_lite_loop.design_validate import check_no_host_call_table
from xxn_lite_loop.init_wizard import parse_git_remote_url, run_init, scan_repo_context


def _resolve_loop_exe() -> str:
    found = shutil.which("loop")
    if found:
        return found
    candidate = Path(sys.executable).parent / ("loop.exe" if os.name == "nt" else "loop")
    if candidate.is_file():
        return str(candidate)
    raise AssertionError("console script 'loop' not found on PATH or alongside sys.executable")


def _init_git_repo(repo_dir: Path, *, remote_url: str, with_ci: bool = False) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), capture_output=True, check=True)
    subprocess.run(["git", "remote", "add", "origin", remote_url], cwd=str(repo_dir), capture_output=True, check=True)
    if with_ci:
        wf = repo_dir / ".github" / "workflows" / "ci.yml"
        wf.parent.mkdir(parents=True, exist_ok=True)
        wf.write_text("name: CI\n", encoding="utf-8")


class TestConfigTemplateSchemaParity(unittest.TestCase):
    def test_personal_and_repo_templates_match_config_schema_and_pass_validation(self) -> None:
        eff = EffectivePreferences().to_dict()
        for scope, expected_keys in (
            ("personal", PERSONAL_TOP_LEVEL_KEYS),
            ("repo", REPO_TOP_LEVEL_KEYS),
        ):
            with self.subTest(scope=scope):
                yaml_text = render_config_template(scope)
                self.assertEqual(check_no_host_call_table(yaml_text), [])
                parsed = parse_preferences_yaml(yaml_text, source_label=f"template:{scope}")
                self.assertEqual(set(parsed.keys()), expected_keys)
                validated = validate_preferences_mapping(parsed, scope=scope, source_label=f"template:{scope}")

                self.assertEqual(set(validated["confirm"].keys()), set(DEFAULT_CONFIRM.keys()))
                self.assertEqual(validated["confirm"], DEFAULT_CONFIRM)
                self.assertEqual(set(validated["gates"].keys()), set(DEFAULT_GATES.keys()))
                self.assertEqual(validated["gates"], DEFAULT_GATES)
                self.assertEqual(validated["retro"], eff["retro"])
                self.assertEqual(validated["prod_verify"], eff["prod_verify"])
                self.assertEqual(validated["review_limit"], eff["review_limit"])
                self.assertEqual(set(validated["patrol"].keys()), PATROL_FIELDS)
                self.assertEqual(validated["patrol"], eff["patrol"])
                self.assertEqual(set(validated["follow"].keys()), FOLLOW_FIELDS)
                follow_norm = dict(validated["follow"])
                follow_norm["readonly_probe_hints"] = list(follow_norm["readonly_probe_hints"])
                self.assertEqual(follow_norm, eff["follow"])
                if scope == "personal":
                    self.assertEqual(set(validated["concurrency"].keys()), CONCURRENCY_FIELDS)
                    self.assertEqual(validated["concurrency"], eff["concurrency"])
                    self.assertEqual(set(validated["models"].keys()), set(MODEL_ROLE_KEYS))
                    self.assertEqual(validated["models"], eff["models"])

    def test_json_template_and_cli_config_template(self) -> None:
        raw_json = render_config_template("json")
        self.assertEqual(check_no_host_call_table(raw_json), [])
        parsed = json.loads(raw_json)
        self.assertEqual(parsed["forge"], "github")
        self.assertIn("repos_config", parsed)

        loop_exe = _resolve_loop_exe()
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                **os.environ,
                "XXN_LOOP_HOME": str(Path(tmp) / "loop-home"),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            }
            for scope in ("personal", "repo", "json"):
                res = subprocess.run(
                    [loop_exe, "config", "template", "--scope", scope, "--json"],
                    cwd=tmp,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                payload = json.loads(res.stdout)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["scope"], scope)
                self.assertEqual(payload["content"], render_config_template(scope))


class TestLoopInitWizard(unittest.TestCase):
    def test_parse_git_remote_urls(self) -> None:
        self.assertEqual(
            parse_git_remote_url("https://github.com/xxn971205/xxn-lite-loop.git"),
            {"forge": "github", "host": "github.com", "scheme": "https", "repo": "xxn971205/xxn-lite-loop"},
        )
        self.assertEqual(
            parse_git_remote_url("git@github.com:team/service.git"),
            {"forge": "github", "host": "github.com", "scheme": "https", "repo": "team/service"},
        )
        self.assertEqual(
            parse_git_remote_url("http://gitlab.example.local/group/sub/svc.git"),
            {"forge": "gitlab", "host": "gitlab.example.local", "scheme": "http", "repo": "group/sub/svc"},
        )
        self.assertEqual(
            parse_git_remote_url("ssh://git@gitlab.corp.internal:2222/org/api"),
            {"forge": "gitlab", "host": "gitlab.corp.internal", "scheme": "https", "repo": "org/api"},
        )
        self.assertIsNone(parse_git_remote_url("not-a-valid-remote"))

    def test_init_never_registers_silently_and_dry_run_writes_nothing(self) -> None:
        loop_exe = _resolve_loop_exe()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "loop-home"
            repo_dir = root / "demo-repo"
            _init_git_repo(repo_dir, remote_url="https://github.com/team/demo.git", with_ci=False)

            env = {
                **os.environ,
                "XXN_LOOP_HOME": str(loop_home),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            }
            env.pop("LOOP_CONFIG", None)

            res_no_confirm = subprocess.run(
                [loop_exe, "init", "--repo-dir", str(repo_dir), "--mode", "single", "--allow-no-ci", "no", "--json"],
                cwd=str(repo_dir),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(res_no_confirm.returncode, 1)
            payload_nc = json.loads(res_no_confirm.stdout)
            self.assertFalse(payload_nc["ok"])
            self.assertEqual(payload_nc["wrote_files"], [])
            self.assertFalse(loop_home.exists())

            res_dry = subprocess.run(
                [
                    loop_exe,
                    "init",
                    "--repo-dir",
                    str(repo_dir),
                    "--mode",
                    "single",
                    "--allow-no-ci",
                    "yes",
                    "--verify-cmd",
                    "uv run pytest",
                    "--dry-run",
                    "--json",
                ],
                cwd=str(repo_dir),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(res_dry.returncode, 0, res_dry.stderr)
            payload_dry = json.loads(res_dry.stdout)
            self.assertTrue(payload_dry["ok"])
            self.assertTrue(payload_dry["dry_run"])
            self.assertEqual(payload_dry["wrote_files"], [])
            self.assertFalse(loop_home.exists())
            self.assertFalse((repo_dir / ".xxn-loop").exists())

    def test_init_confirmed_onboarding_idempotency_and_multi_repo_merge(self) -> None:
        loop_exe = _resolve_loop_exe()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "loop-home"
            repo_a = root / "repo-a"
            repo_b = root / "repo-b"
            _init_git_repo(repo_a, remote_url="https://github.com/team/alpha.git", with_ci=False)
            _init_git_repo(repo_b, remote_url="http://gitlab.local/grp/beta.git", with_ci=True)

            self.assertFalse(scan_repo_context(repo_a)["has_ci"])
            self.assertTrue(scan_repo_context(repo_b)["has_ci"])

            env = {
                **os.environ,
                "XXN_LOOP_HOME": str(loop_home),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            }
            env.pop("LOOP_CONFIG", None)

            cmd_a = [
                loop_exe,
                "init",
                "--repo-dir",
                str(repo_a),
                "--owner",
                "alice",
                "--mode",
                "single",
                "--allow-no-ci",
                "yes",
                "--verify-cmd",
                "uv run pytest",
                "--confirm",
                "--json",
            ]
            res1 = subprocess.run(cmd_a, cwd=str(repo_a), env=env, capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(res1.returncode, 0, f"stderr={res1.stderr}\nstdout={res1.stdout}")
            p1 = json.loads(res1.stdout)
            self.assertTrue(p1["ok"])
            cfg_path = loop_home / ".loop-config.json"
            self.assertTrue(cfg_path.is_file())
            self.assertTrue((loop_home / "host.yaml").is_file())
            self.assertTrue((repo_a / ".xxn-loop" / "hints.md").is_file())
            self.assertIn("uv run pytest", (repo_a / ".xxn-loop" / "hints.md").read_text(encoding="utf-8"))

            cfg_before = cfg_path.read_text(encoding="utf-8")
            hints_before = (repo_a / ".xxn-loop" / "hints.md").read_text(encoding="utf-8")

            res2 = subprocess.run(cmd_a, cwd=str(repo_a), env=env, capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(res2.returncode, 0, res2.stderr)
            p2 = json.loads(res2.stdout)
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), cfg_before)
            self.assertEqual((repo_a / ".xxn-loop" / "hints.md").read_text(encoding="utf-8"), hints_before)
            self.assertNotIn(str(cfg_path), p2["wrote_files"])
            self.assertNotIn(str(repo_a / ".xxn-loop" / "hints.md"), p2["wrote_files"])

            res_b = subprocess.run(
                [
                    loop_exe,
                    "init",
                    "--repo-dir",
                    str(repo_b),
                    "--mode",
                    "multi",
                    "--extra-repo",
                    "grp/shared-lib",
                    "--allow-no-ci",
                    "no",
                    "--confirm",
                    "--json",
                ],
                cwd=str(repo_b),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(res_b.returncode, 0, res_b.stderr)
            cfg_after = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(cfg_after["repos"], ["team/alpha", "grp/beta", "grp/shared-lib"])
            self.assertTrue(cfg_after["repos_config"]["team/alpha"]["allow_no_ci"])
            self.assertFalse(cfg_after["repos_config"]["grp/beta"]["allow_no_ci"])
            self.assertEqual(cfg_after["repos_config"]["grp/beta"]["scheme"], "http")

            chk = subprocess.run(
                [loop_exe, "config", "check", "--json"],
                cwd=str(repo_a),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(chk.returncode, 0, chk.stdout)
            self.assertTrue(json.loads(chk.stdout)["ok"])

    def test_interactive_three_questions_accept_and_reject(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "loop-home"
            repo_dir = root / "interactive-repo"
            _init_git_repo(repo_dir, remote_url="https://github.com/team/interactive.git", with_ci=False)

            prev_home = os.environ.get("XXN_LOOP_HOME")
            os.environ["XXN_LOOP_HOME"] = str(loop_home)
            try:
                answers_reject = iter(["single", "y", "pytest -q", "n"])
                rc_rej, payload_rej = run_init(
                    repo_dir=repo_dir,
                    interactive=True,
                    input_fn=lambda _p: next(answers_reject),
                )
                self.assertEqual(rc_rej, 1)
                self.assertFalse(payload_rej["confirmed"])
                self.assertFalse((loop_home / ".loop-config.json").exists())

                answers_ok = iter(["multi", "team/web", "y", "pytest -q", "y"])
                rc_ok, payload_ok = run_init(
                    repo_dir=repo_dir,
                    interactive=True,
                    input_fn=lambda _p: next(answers_ok),
                )
                self.assertEqual(rc_ok, 0, payload_ok)
                self.assertTrue(payload_ok["confirmed"])
                cfg = json.loads((loop_home / ".loop-config.json").read_text(encoding="utf-8"))
                self.assertEqual(cfg["repos"], ["team/interactive", "team/web"])
                self.assertTrue(cfg["repos_config"]["team/interactive"]["allow_no_ci"])
            finally:
                if prev_home is None:
                    os.environ.pop("XXN_LOOP_HOME", None)
                else:
                    os.environ["XXN_LOOP_HOME"] = prev_home


if __name__ == "__main__":
    unittest.main()
