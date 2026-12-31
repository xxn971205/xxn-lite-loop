from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from gate.checker.indep_checker import check_after_write
from xxn_lite_loop.store import FakeForge
from gate.scenarios.run_scenarios import unit_cli_runner
from gate.tests.claim_git_helpers import IGNORE_GIT_MAINTENANCE, disable_auto_maintenance, run_git
from gate.tests.hermetic_env import isolate_loop_environment as setUpModule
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
    validate_repos_config_flags,
)
from xxn_lite_loop.config_template import render_config_template
from xxn_lite_loop.track_rules import _FIELDS as TRACK_FIELDS, parse_repo_tracks
from xxn_lite_loop.design_validate import check_no_host_call_table
from xxn_lite_loop.file_locks import file_lock
from xxn_lite_loop.forge_factory import build_cli_runtime
from xxn_lite_loop.forge import ForgeAuthError
from xxn_lite_loop.forge_github import GitHubForge
from xxn_lite_loop.forge_http import CliHttpClient
from xxn_lite_loop.init_wizard import (
    _format_init_text,
    parse_git_remote_url,
    run_init,
    sanitize_remote_url,
    scan_repo_context,
)
from xxn_lite_loop.loop import build_parser
from xxn_lite_loop.onboarding import VERIFY_BEGIN, VERIFY_END
from xxn_lite_loop.schema import ValidationError
from xxn_lite_loop.skills_catalog import check_no_host_or_model_binding


def _resolve_loop_exe() -> str:
    found = shutil.which("loop")
    if found:
        return found
    candidate = Path(sys.executable).parent / ("loop.exe" if os.name == "nt" else "loop")
    if candidate.is_file():
        return str(candidate)
    raise AssertionError("console script 'loop' not found on PATH or alongside sys.executable")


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
                self.assertEqual(validated["patrol"]["ci_pending_grace_seconds"], 300)
                self.assertIn("5..120", yaml_text)
                self.assertIn("0..3600", yaml_text)
                self.assertIn("1..100", yaml_text)
                self.assertIn("HH:MM-HH:MM", yaml_text)
                self.assertIn("poll_interval_minutes", yaml_text)
                self.assertEqual(set(validated["follow"].keys()), FOLLOW_FIELDS - ({"mode"} if scope == "repo" else set()))
                follow_norm = dict(validated["follow"])
                follow_norm["readonly_probe_hints"] = list(follow_norm["readonly_probe_hints"])
                self.assertEqual(follow_norm, {k: eff["follow"][k] for k in follow_norm})
                if scope == "personal":
                    self.assertEqual(set(validated["concurrency"].keys()), CONCURRENCY_FIELDS)
                    self.assertEqual(validated["concurrency"], eff["concurrency"])
                    self.assertIsNone(validated["concurrency"]["max_group_mainline_sessions"])
                    self.assertEqual(tuple(validated["models"].keys()), MODEL_ROLE_KEYS)
                    self.assertEqual(validated["models"], eff["models"])
                    self.assertEqual(check_no_host_or_model_binding(yaml_text, label="template:personal"), [])
                    self.assertIn("stage 为阶段会话兜底", yaml_text)
                    self.assertIn("绝不回退 stage", yaml_text)
                    self.assertIn("{model:", yaml_text)
                    lines = yaml_text.splitlines()
                    for role in MODEL_ROLE_KEYS:
                        note = lines[lines.index(f"  {role}: null") - 1]
                        self.assertRegex(note, r"^  # .+｜触发：.+｜搭配：.+")
                        self.assertIn("stage", note)
                else:
                    self.assertNotIn("models", parsed)
                    self.assertNotIn("concurrency", parsed)

    def test_json_template_and_cli_config_template(self) -> None:
        raw_json = render_config_template("json")
        self.assertEqual(check_no_host_call_table(raw_json), [])
        self.assertEqual(check_no_host_or_model_binding(raw_json, label="template:json"), [])
        parsed = json.loads(raw_json)
        validate_repos_config_flags(parsed)
        self.assertEqual(parsed["forge"], "github")
        self.assertEqual(parsed["groups"], {"<group>": ["<owner>/<repo>"]})
        self.assertIn("repos_config", parsed)
        entry = parsed["repos_config"]["<owner>/<repo>"]
        self.assertEqual(
            set(entry.keys()),
            {
                "forge",
                "host",
                "owner",
                "local_path",
                "outbound_redact",
                "required_ci",
                "allow_no_ci",
                "allow_offline",
                "allow_mainline_merge",
                "merge_method",
                "default_track",
                "tracks",
            },
        )
        self.assertIs(entry["allow_mainline_merge"], False)
        self.assertEqual(entry["default_track"], "main")
        repo_tracks = parse_repo_tracks(entry, repo="<owner>/<repo>")
        self.assertEqual(repo_tracks.default_track, "main")
        self.assertIn("main", repo_tracks.tracks)
        self.assertIn("release", repo_tracks.tracks)
        all_track_keys = {k for spec in entry["tracks"].values() for k in spec}
        self.assertEqual(all_track_keys, TRACK_FIELDS)
        self.assertTrue(
            any("*" in rule for rule in (*repo_tracks.tracks["release"].base, *repo_tracks.tracks["release"].test)),
            entry["tracks"],
        )

        with tempfile.TemporaryDirectory() as tmp:
            env = {
                **os.environ,
                "XXN_LOOP_HOME": str(Path(tmp) / "loop-home"),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            }
            for scope in ("personal", "repo", "json"):
                res = unit_cli_runner().run(["config", "template", "--scope", scope, "--json"], cwd=Path(tmp), env=env)
                self.assertEqual(res.returncode, 0, res.stderr)
                payload = json.loads(res.stdout)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["scope"], scope)
                self.assertEqual(payload["content"], render_config_template(scope))

            cfg_help = unit_cli_runner().run(["config", "--help"], cwd=Path(tmp), env=env)
            self.assertEqual(cfg_help.returncode, 0, cfg_help.stderr)
            for token in ("personal", "repo", "json", "groups", "owner", "tracks", "default_track", "default_base"):
                self.assertIn(token, cfg_help.stdout)

            merge_help = unit_cli_runner().run(["merge", "--help"], cwd=Path(tmp), env=env)
            self.assertEqual(merge_help.returncode, 0, merge_help.stderr)
            for token in ("--pr", "--update-branch", "--to-test", "GitHub", "GitLab"):
                self.assertIn(token, merge_help.stdout)

            init_help = unit_cli_runner().run(["init", "--help"], cwd=Path(tmp), env=env)
            self.assertEqual(init_help.returncode, 0, init_help.stderr)
            for token in ("--owner", "--allow-mainline-merge", "--merge-method"):
                self.assertIn(token, init_help.stdout)


class TestLoopInitWizard(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        stub_dir = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="loop-init-gh-stub-")))
        run_git(stub_dir, "init", "-b", "main")
        disable_auto_maintenance(stub_dir)
        cls.git_template = stub_dir / ".git"
        if os.name == "nt":
            (stub_dir / "gh.cmd").write_text("@echo off\r\necho gh version 2.0.0\r\nexit /b 0\r\n", encoding="utf-8")
        else:
            gh = stub_dir / "gh"
            gh.write_text("#!/bin/sh\necho 'gh version 2.0.0'\nexit 0\n", encoding="utf-8")
            gh.chmod(0o755)
        cls.enterClassContext(mock.patch.dict(os.environ, PATH=f"{stub_dir}{os.pathsep}{os.environ.get('PATH', '')}"))
        cls.worker = unit_cli_runner()

    def _init_git_repo(self, repo_dir: Path, *, remote_url: str, with_ci: bool = False) -> None:
        git_dir = repo_dir / ".git"
        shutil.copytree(self.git_template, git_dir, ignore=IGNORE_GIT_MAINTENANCE)
        with (git_dir / "config").open("a", encoding="utf-8") as config:
            config.write('[remote "origin"]\n')
            config.write(f'\turl = {json.dumps(remote_url, ensure_ascii=False)}\n')
            config.write('\tfetch = +refs/heads/*:refs/remotes/origin/*\n')
        if with_ci:
            wf = repo_dir / ".github" / "workflows" / "ci.yml"
            wf.parent.mkdir(parents=True, exist_ok=True)
            wf.write_text("name: CI\n", encoding="utf-8")

    def test_cross_owner_preview_and_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(Path(tmp) / "home")}):
            root = Path(tmp)
            repo = root / "repo"
            self._init_git_repo(repo, remote_url="https://gitlab.example.test/grp/sub.git", with_ci=True)
            cfg = root / "other config.json"
            initial = {"repos": ["org/main"], "owner": "alice"}
            cfg.write_text(json.dumps(initial), encoding="utf-8")
            opts = dict(repo_dir=repo, config_path=cfg, config_explicit=True, interactive=False, cwd=repo)
            answers = dict(mode="single", verify_cmd="", allow_mainline_merge="no")
            with self.assertRaisesRegex(ValidationError, "既有仓库平台未知"):
                run_init(**opts, dry_run=True)
            initial["forge"] = "github"
            cfg.write_text(json.dumps(initial), encoding="utf-8")
            with mock.patch.object(CliHttpClient, "resolve_pinned_token", return_value=None), \
                    mock.patch.object(CliHttpClient, "get_json") as network:
                _, offline = run_init(**opts, **answers, dry_run=True)
                self.assertEqual(offline["needs_answers"], ["owner"])
                self.assertIsNone(offline["confirm_argv"])
                self.assertIn("--owner", _format_init_text(offline))
                stream = io.StringIO()
                run_init(**{**opts, "interactive": True}, **answers, merge_method="merge",
                         input_fn=lambda _: "", out_stream=stream)
                self.assertIn("owner=未配置", stream.getvalue())
                network.assert_not_called()

            def response(endpoint, **kwargs):
                if endpoint == "user":
                    return {"username": "alice.smith"}
                return {"projects/grp%2Fsub/pipelines?per_page=1": [], "projects/grp%2Fsub/runners": []}[endpoint]

            with mock.patch.object(CliHttpClient, "resolve_pinned_token", return_value="stub"), \
                    mock.patch.object(CliHttpClient, "get_json", side_effect=response):
                _, preview = run_init(**opts, dry_run=True)
                self.assertEqual(preview["detected_owner"], "alice.smith")
                self.assertIn("alice.smith", _format_init_text(preview))
                self.assertIn("grp/sub.owner", str(preview["registration"]["changes"]))
                self.assertEqual(preview["planned_config"]["repos_config"]["grp/sub"]["owner"], "alice.smith")
                self.assertEqual(json.loads(cfg.read_text(encoding="utf-8")), initial)
                _, ready = run_init(**opts, **answers, dry_run=True)
                self.assertEqual(ready["needs_answers"], [])
                self.assertIn("缺必需的 CI 结果", str(ready["remote_ci"]))
                self.assertIn("allow_no_ci_without_pipeline", _format_init_text(ready))
                argv = ready["confirm_argv"]
                self.assertIn("--owner=alice.smith", argv)
                self.assertIn(f"--config={cfg}", argv)
                prompts = []

                def answer(prompt):
                    prompts.append(prompt)
                    return "override" if "alice.smith" in prompt else "n"

                _, edited = run_init(**{**opts, "interactive": True}, **answers,
                                     merge_method="merge", input_fn=answer)
                self.assertTrue(any("alice.smith" in prompt for prompt in prompts))
                self.assertEqual(edited["planned_config"]["repos_config"]["grp/sub"]["owner"], "override")
                rc, confirmed = run_init(**opts, **answers, confirm=True)
                self.assertEqual((rc, confirmed["needs_answers"]), (0, []))
                self.assertEqual(confirmed["planned_config"]["repos_config"]["grp/sub"]["owner"], "alice.smith")
            cfg.write_text(json.dumps(initial), encoding="utf-8")
            result = self.worker.run([*argv[1:], "--json"], cwd=repo, env=dict(os.environ))
            self.assertEqual(result.returncode, 0, result.stderr)
            saved = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(saved["owner"], "alice")
            self.assertEqual(saved["repos_config"]["grp/sub"]["owner"], "alice.smith")
            self.assertFalse((root / "home" / ".loop-config.json").exists())
            checks = json.loads(result.stdout)["doctor"]["checks"]
            config_check = next(c for c in checks if c["name"] == "config")
            self.assertEqual(config_check["repo_owners"], {"org/main": "alice", "grp/sub": "alice.smith"})

    def test_remote_ci_advice_is_optional(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(Path(tmp) / "home")}), \
                mock.patch.object(CliHttpClient, "resolve_pinned_token", return_value="stub"):
            repo = Path(tmp) / "repo"
            self._init_git_repo(repo, remote_url="https://github.com/org/main.git", with_ci=True)
            opts = dict(repo_dir=repo, mode="single", allow_mainline_merge="no", verify_cmd="", dry_run=True)
            for enabled, runs, reason in ((False, [{}], "禁用"), (True, [], "近期"), (True, [{}], None)):
                replies = {"repos/org/main/actions/permissions": {"enabled": enabled},
                           "repos/org/main/actions/runs?per_page=1": {"workflow_runs": runs}}
                with mock.patch.object(CliHttpClient, "get_json", side_effect=replies.__getitem__):
                    rc, preview = run_init(**opts)
                    self.assertEqual(rc, 0)
                    self.assertTrue(preview["confirm_argv"])
                    if reason:
                        self.assertIn(reason, str(preview["remote_ci"]))
                        self.assertIn("--allow-no-ci=yes", _format_init_text(preview))
                    else:
                        self.assertNotIn("缺必需的 CI 结果", _format_init_text(preview))
            replies["repos/org/main/actions/runners?per_page=1"] = {
                "total_count": 1, "runners": [{"status": "offline"}],
            }
            with mock.patch.object(CliHttpClient, "get_json", side_effect=replies.__getitem__):
                _, preview = run_init(**opts, host_override="github.example.test")
                self.assertIn("执行器", _format_init_text(preview))
                _, cloud = run_init(**opts, host_override="MY.GHE.COM")
                self.assertIsNone(cloud["remote_ci"])
            with mock.patch.object(CliHttpClient, "get_json", side_effect=ForgeAuthError("403")):
                rc, preview = run_init(**opts)
                self.assertEqual(rc, 0)
                self.assertNotIn("403", _format_init_text(preview))
                self.assertFalse(preview["remote_ci"])

    def test_optional_guidance_only_after_onboarding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            repo = Path(tmp) / "repo"
            self._init_git_repo(repo, remote_url="https://github.com/org/app.git")
            env = {**os.environ, "XXN_LOOP_HOME": str(home)}
            env.pop("LOOP_CONFIG", None)
            parser = build_parser()

            def check(*args, ready=False, rc=0):
                for suffix in (["--json"], []):
                    result = self.worker.run(["init", *args, *suffix], cwd=repo, env=env)
                    self.assertEqual(result.returncode, rc, result.stderr)
                    if suffix:
                        payload = json.loads(result.stdout)
                        items = payload["optional_guidance"]
                        self.assertEqual(bool(items), ready)
                        if ready:
                            self.assertEqual(payload["needs_answers"], [])
                            self.assertEqual([i["id"] for i in items],
                                             ["personal_preferences", "zero_token_patrol", "guard_hook"])
                            for item in items:
                                self.assertIs(item["writes"], False)
                                self.assertTrue(item["cmd"].startswith("loop "))
                                parser.parse_args(item["cmd"].split()[1:])
                    else:
                        self.assertEqual("可选进阶" in result.stdout, ready)
                        steps = [ln for ln in result.stdout.splitlines() if ln.startswith("下一步：")]
                        self.assertEqual(len(steps), 1, result.stdout)
                        if ready:
                            self.assertEqual(steps, ["下一步：直接用一句话说需求；不确定时运行 loop help"])
                            for token in ("preferences.yaml", "0-token", "守门"):
                                self.assertIn(token, result.stdout)
                return payload

            answers = ("--mode", "single", "--allow-no-ci", "yes", "--verify-cmd", "make test")
            check("--dry-run")
            check(*answers, "--dry-run")
            check(*answers, rc=1)
            self.assertFalse(home.exists())
            check("--env-only", "--confirm", ready=True)
            check(*answers, "--confirm", ready=True)
            noop = check("--dry-run", ready=True)
            self.assertTrue(noop["registration"]["noop"])
            self.assertTrue(noop["confirm_argv"])
            repo = Path(tmp) / "repo-ci"
            self._init_git_repo(repo, remote_url="https://github.com/org/ci.git", with_ci=True)
            self.assertEqual(check("--dry-run")["needs_answers"], ["mode", "allow_mainline_merge", "verify_cmd"])
            confirmed = check("--confirm", ready=True)
            self.assertIsNone(confirmed["confirm_argv"])
            prefs = home / "preferences.yaml"
            self.assertFalse(prefs.exists())
            prefs.write_text("bad_field: 1\n", encoding="utf-8")
            check("--confirm", rc=1)

    def test_parse_git_remote_urls(self) -> None:
        self.assertEqual(
            parse_git_remote_url("https://github.com/xxn971205/xxn-lite-loop.git"),
            {"forge": "github", "host": "github.com", "scheme": "https", "repo": "xxn971205/xxn-lite-loop"},
        )
        self.assertEqual(
            parse_git_remote_url("https://corp.ghe.com/team/service.git"),
            {"forge": "github", "host": "corp.ghe.com", "scheme": "https", "repo": "team/service"},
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
            parse_git_remote_url("https://gitlab.corp.internal:8443/org/api.git"),
            {"forge": "gitlab", "host": "gitlab.corp.internal:8443", "scheme": "https", "repo": "org/api"},
        )
        self.assertEqual(
            parse_git_remote_url("ssh://git@gitlab.corp.internal:2222/org/api"),
            {"forge": "gitlab", "host": "gitlab.corp.internal", "scheme": "https", "repo": "org/api"},
        )
        self.assertIsNone(parse_git_remote_url("not-a-valid-remote"))
        self.assertEqual(
            sanitize_remote_url("https://user:ghp_secret123@github.com/team/demo.git?access_token=abc#frag"),
            "https://github.com/team/demo.git",
        )
        self.assertEqual(
            sanitize_remote_url("alice@github.com:team/demo.git"),
            "github.com:team/demo.git",
        )
        remote = "dev@example.test@github.com:team/app.git"
        self.assertEqual(sanitize_remote_url(remote), "github.com:team/app.git")
        self.assertEqual(
            parse_git_remote_url(remote),
            {"forge": "github", "host": "github.com", "scheme": "https", "repo": "team/app"},
        )

    def test_repo_override_keeps_host_from_origin_without_slug(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._init_git_repo(root, remote_url="ssh://git@code.example.test:2222/app.git")
            env = {**os.environ, "XXN_LOOP_HOME": str(root / "loop-home"), "PYTHONUTF8": "1"}
            env.pop("LOOP_CONFIG", None)
            cmd = ["init", "--repo", "team/app", "--confirm", "--json"]
            proc = self.worker.run(cmd, cwd=root, env=env)
            self.assertEqual(proc.returncode, 1, proc.stdout)
            self.assertIn("code.example.test", proc.stderr)
            self.assertIn("--forge", proc.stderr)
            self.assertFalse((root / "loop-home").exists())

            proc = self.worker.run([*cmd, "--forge", "gitlab"], cwd=root, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            target = json.loads(proc.stdout)["planned_config"]["repos_config"]["team/app"]
            self.assertEqual((target["forge"], target["host"]), ("gitlab", "code.example.test"))

    def test_existing_repo_conflicts_fail_before_creating_home_roles_or_lock(self) -> None:
        cases = (
            ({"forge": "auto", "host": "gitlab.corp.test", "repos": ["team/app"]}, "https://github.com/team/app.git"),
            ({"host": "gitlab.corp.test", "repos": ["team/app"]}, "https://gitlab.com/team/app.git"),
            ({"forge": "github", "host": "github.com", "repos": [" team/app "]}, "https://corp.ghe.com/team/app.git"),
            ({"repos_config": {" team/app ": {"forge": "gitlab"}}}, "https://github.com/team/app.git"),
        )
        for existing, remote in cases:
            with self.subTest(existing=existing), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo = root / "repo"
                self._init_git_repo(repo, remote_url=remote)
                config = root / "config.json"
                old_json = json.dumps(existing)
                config.write_text(old_json, encoding="utf-8")
                loop_home = root / "loop-home"
                env = {**os.environ, "XXN_LOOP_HOME": str(loop_home), "PYTHONUTF8": "1"}
                cmd = ["--config", str(config), "init", "--confirm", "--json"]
                proc = self.worker.run(cmd, cwd=repo, env=env)
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertIn("拒绝跨平台/跨主机覆盖", proc.stderr)
                self.assertEqual(config.read_text(encoding="utf-8"), old_json)
                self.assertEqual(set(root.iterdir()), {config, repo})

    def test_unknown_origin_forge_only_adopts_explicit_forge_for_current_repo(self) -> None:
        auto = {"forge": "auto", "host": "code.example.test", "repos": ["team/main"]}
        unknown_forge = "既有仓库平台未知，请先为既有仓库显式配置 forge"
        bound_lib = {"forge": "github", "host": "corp.ghe.com"}
        cases = (
            (auto, "team/new", [], unknown_forge),
            ({**auto, "repos_config": {"team/lib": {}}}, "team/main", [], unknown_forge),
            (auto, "team/main", ["--host", "other.example.test"], "拒绝跨平台/跨主机覆盖"),
            (auto, "team/main", [], None),
            ({"host": "code.example.test", "repos": ["team/main"]}, "team/main", [], None),
            ({"owner": "alice", "repos": ["team/main"]}, "team/main", [], None),
            ({**auto, "repos_config": {"team/lib": bound_lib}}, "team/main", [], None),
        )
        for existing, slug, flags, error in cases:
            with self.subTest(existing=existing, slug=slug, flags=flags), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo = root / "repo"
                self._init_git_repo(repo, remote_url=f"https://code.example.test/{slug}.git")
                config = root / "config.json"
                old_json = json.dumps(existing).encode("utf-8")
                config.write_bytes(old_json)
                env = {**os.environ, "XXN_LOOP_HOME": str(root / "loop-home"), "PYTHONUTF8": "1"}
                cmd = [
                    "--config", str(config), "init", "--forge", "gitlab",
                    "--confirm", "--verify-cmd", "python -V", "--json", *flags,
                ]
                proc = self.worker.run(cmd, cwd=repo, env=env)
                if error:
                    self.assertEqual(proc.returncode, 1, proc.stdout)
                    self.assertIn(error, proc.stderr)
                    self.assertEqual(config.read_bytes(), old_json)
                    self.assertEqual(set(root.iterdir()), {config, repo})
                    self.assertFalse((repo / ".xxn-loop").exists())
                else:
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    targets = json.loads(config.read_bytes())["repos_config"]
                    self.assertEqual((targets[slug]["forge"], targets[slug]["host"]), ("gitlab", "code.example.test"))
                    if "team/lib" in existing.get("repos_config", {}):
                        self.assertEqual(targets["team/lib"], {**bound_lib, "scheme": "https"})

    def test_reonboarding_uses_origin_host_with_only_ssh_port_removed(self) -> None:
        cases = (
            ("ssh://git@gitlab.corp.test:2222", "gitlab.corp.test", "https", {"forge": "gitlab"}),
            ("ssh://git@gitlab.corp.test:2222", "gitlab.corp.test", "https", {"forge": "auto"}),
            ("ssh://git@gitlab.corp.test:2222", "gitlab.corp.test", "https", {"owner": "alice"}),
            ("https://gitlab.corp.test:8443", "gitlab.corp.test:8443", "https", {"forge": "gitlab"}),
            ("http://gitlab.corp.test:8080", "gitlab.corp.test:8080", "http", {"forge": "gitlab"}),
        )
        for origin, host, scheme, existing in cases:
            with self.subTest(origin=origin, existing=existing), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo = root / "repo"
                self._init_git_repo(repo, remote_url=f"{origin}/team/main.git")
                config = root / "config.json"
                old_json = json.dumps({**existing, "repos": ["team/main"]}).encode("utf-8")
                config.write_bytes(old_json)
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(root / "loop-home")}):
                    for dry_run in (True, False):
                        rc, report = run_init(
                            repo_dir=repo, config_path=config, config_explicit=True,
                            dry_run=dry_run, confirm=not dry_run, interactive=False, cwd=repo,
                        )
                        self.assertEqual(rc, 0, report)
                        if dry_run:
                            self.assertEqual(config.read_bytes(), old_json)
                            self.assertEqual(set(root.iterdir()), {config, repo})
                            result = report["planned_config"]
                        else:
                            result = json.loads(config.read_bytes())
                        self.assertEqual(result["host"], host)
                        target = result["repos_config"]["team/main"]
                        self.assertEqual(
                            (target["forge"], target["host"], target.get("scheme", "https")),
                            ("gitlab", host, scheme),
                        )

    def test_onboarding_preserves_all_existing_runtime_targets(self) -> None:
        cases = (
            (
                {"forge": "github", "repos": [" team/main "], "repos_config": {"team/lib": {}}},
                "https://corp.ghe.com/team/new.git",
                ("github", "github.com", "https", "original-login"),
            ),
            (
                {"host": "gitlab.corp.test", "owner": "alice", "scheme": "http",
                 "repos_config": {" team/main ": {}, "team/lib": {}}},
                "https://gitlab.com/team/new.git",
                ("gitlab", "gitlab.corp.test", "http", "alice"),
            ),
            (
                {"forge": "github", "host": "github.com", "repos": ["team/main", "team/lib"]},
                "https://github.com/team/new.git",
                ("github", "github.com", "https", "original-login"),
            ),
        )
        for existing, remote, expected in cases:
            with self.subTest(existing=existing), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo = root / "repo"
                self._init_git_repo(repo, remote_url=remote)
                config = root / "config.json"
                config.write_text(json.dumps(existing), encoding="utf-8")
                env = {"XXN_LOOP_HOME": str(root / "loop-home")}
                args = build_parser().parse_args(["--config", str(config), "status", "--json"])
                with (
                    mock.patch.dict(os.environ, env),
                    mock.patch.object(GitHubForge, "authenticated_user", return_value="original-login"),
                    mock.patch("xxn_lite_loop.forge_http.CliHttpClient.resolve_pinned_token", return_value=None),
                ):
                    before = build_cli_runtime(args, env=env, cwd=repo).forge
                    rc, payload = run_init(
                        repo_dir=repo, config_path=config, config_explicit=True,
                        owner_override="bob", confirm=True, interactive=False, cwd=repo,
                    )
                    self.assertEqual(rc, 0, payload)
                    after = build_cli_runtime(args, env=env, cwd=repo).forge
                saved = json.loads(config.read_text(encoding="utf-8"))
                self.assertEqual(saved["repos"], ["team/main", "team/lib", "team/new"])
                self.assertEqual(saved["repos_config"]["team/new"]["owner"], "bob")
                for router in (before, after):
                    self.assertEqual(router.main_repo, "team/main")
                    for name in ("team/main", "team/lib"):
                        adapter = router.adapter_for_repo(name)
                        platform = "github" if isinstance(adapter, GitHubForge) else "gitlab"
                        self.assertEqual((platform, adapter.host, adapter._client.scheme, adapter._owner), expected)

    def test_reonboarding_main_updates_only_its_scheme_and_owner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._init_git_repo(root, remote_url="https://gitlab.corp.test/team/main.git")
            config = root / "config.json"
            config.write_text(json.dumps({
                "forge": "auto", "host": "gitlab.corp.test", "scheme": "http", "owner": "alice",
                "repos": ["team/main", "team/lib"],
            }), encoding="utf-8")
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(root / "loop-home")}):
                rc, report = run_init(
                    repo_dir=root, config_path=config, config_explicit=True,
                    owner_override="bob", confirm=True, interactive=False, cwd=root,
                )
            self.assertEqual(rc, 0, report)
            saved = json.loads(config.read_text(encoding="utf-8"))
            self.assertEqual(saved["owner"], "alice")
            self.assertEqual(
                {name: (entry["scheme"], entry["owner"]) for name, entry in saved["repos_config"].items()},
                {"team/main": ("https", "bob"), "team/lib": ("http", "alice")},
            )

    def test_real_config_lock_timeout_leaves_roles_uncreated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "loop-home"
            lock_path = loop_home / "..loop-config.json.lock"
            env = {**os.environ, "XXN_LOOP_HOME": str(loop_home), "PYTHONUTF8": "1"}
            env.pop("LOOP_CONFIG", None)
            with file_lock(lock_path):
                proc = subprocess.run(
                    [_resolve_loop_exe(), "init", "--repo", "team/app", "--confirm", "--json"],
                    cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", timeout=25,
                )
            self.assertEqual(proc.returncode, 3, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["wrote_files"], [])
            self.assertEqual(set(loop_home.iterdir()), {lock_path})

    def test_conflict_committed_after_preflight_is_rejected_under_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "loop-home"
            config = root / "config.json"
            competing_config = json.dumps({"forge": "gitlab", "repos": ["team/app"]})

            @contextmanager
            def lock_after_competing_init(path, *, timeout_seconds):
                with file_lock(path, timeout_seconds=timeout_seconds):
                    config.write_text(competing_config, encoding="utf-8")
                with file_lock(path, timeout_seconds=timeout_seconds):
                    yield

            with (
                mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(loop_home)}),
                mock.patch("xxn_lite_loop.init_wizard.file_lock", side_effect=lock_after_competing_init),
                self.assertRaisesRegex(ValidationError, "拒绝跨平台/跨主机覆盖"),
            ):
                run_init(
                    repo_dir=root, repo_override="team/app", confirm=True, interactive=False,
                    config_path=config, config_explicit=True, cwd=root,
                )
            self.assertEqual(config.read_text(encoding="utf-8"), competing_config)
            self.assertFalse(loop_home.exists())

    def test_init_never_registers_silently_and_dry_run_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "loop-home"
            repo_dir = root / "demo-repo"
            self._init_git_repo(repo_dir, remote_url="https://github.com/team/demo.git", with_ci=False)

            env = {
                **os.environ,
                "XXN_LOOP_HOME": str(loop_home),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            }
            env.pop("LOOP_CONFIG", None)

            res_no_confirm = self.worker.run(
                ["init", "--repo-dir", str(repo_dir), "--mode", "single", "--allow-no-ci", "no", "--json"],
                cwd=repo_dir, env=env,
            )
            self.assertEqual(res_no_confirm.returncode, 1)
            payload_nc = json.loads(res_no_confirm.stdout)
            self.assertFalse(payload_nc["ok"])
            self.assertEqual(payload_nc["wrote_files"], [])
            self.assertFalse(loop_home.exists())

            res_dry = self.worker.run(
                [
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
                cwd=repo_dir, env=env,
            )
            self.assertEqual(res_dry.returncode, 0, res_dry.stderr)
            payload_dry = json.loads(res_dry.stdout)
            self.assertTrue(payload_dry["ok"])
            self.assertTrue(payload_dry["dry_run"])
            self.assertEqual(payload_dry["wrote_files"], [])
            self.assertFalse(loop_home.exists())
            self.assertFalse((repo_dir / ".xxn-loop").exists())

    def test_init_confirmed_onboarding_idempotency_and_multi_repo_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "loop-home"
            repo_a = root / "repo-a"
            repo_b = root / "repo-b"
            self._init_git_repo(repo_a, remote_url="https://github.com/team/alpha.git", with_ci=False)
            self._init_git_repo(repo_b, remote_url="http://gitlab.local/grp/beta.git", with_ci=True)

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
            res1 = self.worker.run(cmd_a, cwd=repo_a, env=env)
            self.assertEqual(res1.returncode, 0, f"stderr={res1.stderr}\nstdout={res1.stdout}")
            p1 = json.loads(res1.stdout)
            self.assertTrue(p1["ok"])
            cfg_path = loop_home / ".loop-config.json"
            self.assertTrue(cfg_path.is_file())
            self.assertFalse((loop_home / "host.yaml").exists())
            self.assertTrue((repo_a / ".xxn-loop" / "hints.md").is_file())
            self.assertIn("uv run pytest", (repo_a / ".xxn-loop" / "hints.md").read_text(encoding="utf-8"))

            cfg_before = cfg_path.read_text(encoding="utf-8")
            hints_before = (repo_a / ".xxn-loop" / "hints.md").read_text(encoding="utf-8")

            res2 = self.worker.run(cmd_a, cwd=repo_a, env=env)
            self.assertEqual(res2.returncode, 0, res2.stderr)
            p2 = json.loads(res2.stdout)
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), cfg_before)
            self.assertEqual((repo_a / ".xxn-loop" / "hints.md").read_text(encoding="utf-8"), hints_before)
            self.assertNotIn(str(cfg_path), p2["wrote_files"])
            self.assertNotIn(str(repo_a / ".xxn-loop" / "hints.md"), p2["wrote_files"])

            res_b = self.worker.run(
                [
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
                cwd=repo_b, env=env,
            )
            self.assertEqual(res_b.returncode, 0, res_b.stderr)
            cfg_after = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(cfg_after["repos"], ["team/alpha", "grp/beta", "grp/shared-lib"])
            for repo in ("team/alpha", "grp/beta"):
                self.assertIs(cfg_after["repos_config"][repo]["allow_mainline_merge"], False)
            self.assertTrue(cfg_after["repos_config"]["team/alpha"]["allow_no_ci"])
            self.assertFalse(cfg_after["repos_config"]["grp/beta"]["allow_no_ci"])
            self.assertEqual(cfg_after["repos_config"]["grp/beta"]["scheme"], "http")

            chk = self.worker.run(["config", "check", "--json"], cwd=repo_a, env=env)
            self.assertEqual(chk.returncode, 0, chk.stdout)
            self.assertTrue(json.loads(chk.stdout)["ok"])

    def test_interactive_three_questions_accept_and_reject(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "loop-home"
            repo_dir = root / "interactive-repo"
            self._init_git_repo(repo_dir, remote_url="https://github.com/team/interactive.git", with_ci=False)

            prev_home = os.environ.get("XXN_LOOP_HOME")
            os.environ["XXN_LOOP_HOME"] = str(loop_home)
            try:
                answers_reject = iter(["single", "y", "n", "", "pytest -q", "n"])
                rc_rej, payload_rej = run_init(
                    repo_dir=repo_dir,
                    interactive=True,
                    input_fn=lambda _p: next(answers_reject),
                )
                self.assertEqual(rc_rej, 1)
                self.assertFalse(payload_rej["confirmed"])
                self.assertFalse((loop_home / ".loop-config.json").exists())

                answers_ok = iter(["multi", "team/web", "y", "y", "squash", "pytest -q", "y"])
                rc_ok, payload_ok = run_init(
                    repo_dir=repo_dir,
                    interactive=True,
                    input_fn=lambda _p: next(answers_ok),
                    cwd=repo_dir,
                )
                self.assertEqual(rc_ok, 0, payload_ok)
                self.assertTrue(payload_ok["confirmed"])
                self.assertEqual(payload_ok["needs_answers"], [])
                self.assertEqual(len(payload_ok["optional_guidance"]), 3)
                self.assertIn("下一步：直接用一句话说需求；不确定时运行 loop help", _format_init_text(payload_ok))
                cfg = json.loads((loop_home / ".loop-config.json").read_text(encoding="utf-8"))
                self.assertEqual(cfg["repos"], ["team/interactive", "team/web"])
                entry = cfg["repos_config"]["team/interactive"]
                self.assertTrue(entry["allow_no_ci"])
                self.assertTrue(entry["allow_mainline_merge"])
                self.assertEqual(entry["merge_method"], "squash")
            finally:
                if prev_home is None:
                    os.environ.pop("XXN_LOOP_HOME", None)
                else:
                    os.environ["XXN_LOOP_HOME"] = prev_home

    def test_r1_security_and_correctness_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "loop-home"
            sched_dir = loop_home / "roles" / "调度"
            sched_dir.mkdir(parents=True)
            repo_cred = root / "repo-cred"
            self._init_git_repo(repo_cred, remote_url="https://alice:tok_super_secret@github.com/team/sec.git")

            env = {
                **os.environ,
                "XXN_LOOP_HOME": str(loop_home),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            }
            env.pop("LOOP_CONFIG", None)

            res_sched = self.worker.run(
                ["init", "--repo-dir", str(repo_cred), "--mode", "single", "--allow-no-ci", "no", "--confirm", "--json"],
                cwd=sched_dir, env=env,
            )
            self.assertEqual(res_sched.returncode, 1)
            self.assertFalse((loop_home / ".loop-config.json").exists())

            res_dry = self.worker.run(["init", "--repo-dir", str(repo_cred), "--dry-run", "--json"], cwd=repo_cred, env=env)
            self.assertEqual(res_dry.returncode, 0, res_dry.stderr)
            self.assertNotIn("tok_super_secret", res_dry.stdout)
            self.assertEqual(json.loads(res_dry.stdout)["scan"]["origin_url"], "https://github.com/team/sec.git")

            res_bad_gh = self.worker.run(
                ["init", "--forge", "github", "--repo", "team/group/project", "--confirm", "--json"],
                cwd=root, env=env,
            )
            self.assertEqual(res_bad_gh.returncode, 1)
            self.assertFalse((loop_home / ".loop-config.json").exists())

            repo_gh = root / "repo-gh"
            repo_gl = root / "repo-gl"
            self._init_git_repo(repo_gh, remote_url="https://github.com/team/gh-app.git")
            self._init_git_repo(repo_gl, remote_url="http://gitlab.corp.local:8443/grp/gl-app.git")

            r1 = self.worker.run(
                ["init", "--repo-dir", str(repo_gh), "--owner", "alice", "--mode", "single", "--allow-no-ci", "no", "--verify-cmd", r"pytest tests\test_demo.py", "--confirm", "--json"],
                cwd=repo_gh, env=env,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            r1_repeat = self.worker.run(
                ["init", "--repo-dir", str(repo_gh), "--owner", "alice", "--mode", "single", "--allow-no-ci", "no", "--verify-cmd", r".\scripts\verify.ps1", "--confirm", "--json"],
                cwd=repo_gh, env=env,
            )
            self.assertEqual(r1_repeat.returncode, 0, r1_repeat.stderr)
            self.assertIn(r".\scripts\verify.ps1", (repo_gh / ".xxn-loop" / "hints.md").read_text(encoding="utf-8"))

            r2_no_owner = self.worker.run(
                ["init", "--repo-dir", str(repo_gl), "--mode", "single", "--allow-no-ci", "no", "--confirm", "--json"],
                cwd=repo_gl, env=env,
            )
            self.assertEqual(r2_no_owner.returncode, 0, r2_no_owner.stderr)
            cfg2 = json.loads((loop_home / ".loop-config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg2["owner"], "alice")
            self.assertNotIn("owner", cfg2["repos_config"]["grp/gl-app"])
            self.assertEqual(cfg2["repos_config"]["grp/gl-app"]["host"], "gitlab.corp.local:8443")
            self.assertEqual(cfg2["repos_config"]["grp/gl-app"]["scheme"], "http")

            run_git(repo_gl, "remote", "set-url", "origin", "https://gitlab.corp.local:8443/grp/gl-app.git")
            r2_bob = self.worker.run(
                ["init", "--repo-dir", str(repo_gl), "--owner", "bob", "--mode", "single", "--allow-no-ci", "no", "--confirm", "--json"],
                cwd=repo_gl, env=env,
            )
            self.assertEqual(r2_bob.returncode, 0, r2_bob.stderr)
            cfg3 = json.loads((loop_home / ".loop-config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg3["owner"], "alice")
            self.assertEqual(cfg3["repos_config"]["grp/gl-app"]["owner"], "bob")
            self.assertNotIn("scheme", cfg3["repos_config"]["grp/gl-app"])

            repo_bad_hints = root / "repo-bad-hints"
            self._init_git_repo(repo_bad_hints, remote_url="https://github.com/team/bad-hints.git")
            (repo_bad_hints / ".xxn-loop").write_text("file-blocking-dir\n", encoding="utf-8")
            r_pre = self.worker.run(
                ["init", "--repo-dir", str(repo_bad_hints), "--mode", "single", "--allow-no-ci", "no", "--verify-cmd", "pytest", "--confirm", "--json"],
                cwd=repo_bad_hints, env=env,
            )
            self.assertEqual(r_pre.returncode, 1)
            cfg_after_pre = json.loads((loop_home / ".loop-config.json").read_text(encoding="utf-8"))
            self.assertNotIn("team/bad-hints", cfg_after_pre["repos"])

    def test_concurrent_interactive_init_rereads_config_under_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "loop-home"
            repo_a = root / "repo-a"
            repo_b = root / "repo-b"
            self._init_git_repo(repo_a, remote_url="https://github.com/team/a.git")
            self._init_git_repo(repo_b, remote_url="https://github.com/team/b.git")

            prev_home = os.environ.get("XXN_LOOP_HOME")
            os.environ["XXN_LOOP_HOME"] = str(loop_home)
            try:
                step = {"n": 0}

                def _interleaved_input(_prompt: str) -> str:
                    step["n"] += 1
                    if step["n"] == 1:
                        return "single"
                    if step["n"] in (2, 3):
                        return "n"
                    if step["n"] == 4:
                        return ""
                    if step["n"] == 5:
                        rc_b, payload_b = run_init(
                            repo_dir=repo_b,
                            mode="single",
                            allow_no_ci="no",
                            verify_cmd="",
                            confirm=True,
                            interactive=False,
                            cwd=repo_b,
                        )
                        self.assertEqual(rc_b, 0, payload_b)
                        return ""
                    return "y"

                with mock.patch("xxn_lite_loop.doctor._default_tool_probe", return_value=True):
                    rc_a, payload_a = run_init(repo_dir=repo_a, interactive=True, input_fn=_interleaved_input, cwd=repo_a)
                self.assertEqual(rc_a, 0, payload_a)
                cfg = json.loads((loop_home / ".loop-config.json").read_text(encoding="utf-8"))
                self.assertEqual(cfg["repos"], ["team/b", "team/a"])
            finally:
                if prev_home is None:
                    os.environ.pop("XXN_LOOP_HOME", None)
                else:
                    os.environ["XXN_LOOP_HOME"] = prev_home

    def test_stage_b_partial_write_failure_returns_rc4_with_recovery_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "loop-home"
            repo_dir = root / "repo-partial"
            self._init_git_repo(repo_dir, remote_url="https://github.com/team/partial.git")

            prev_home = os.environ.get("XXN_LOOP_HOME")
            os.environ["XXN_LOOP_HOME"] = str(loop_home)
            try:
                with mock.patch("xxn_lite_loop.init_wizard._upsert_verify_hint", side_effect=OSError("No space left")):
                    rc, payload = run_init(
                        repo_dir=repo_dir,
                        mode="single",
                        allow_no_ci="no",
                        verify_cmd="pytest",
                        confirm=True,
                        interactive=False,
                        cwd=repo_dir,
                    )
                self.assertEqual(rc, 4)
                self.assertEqual(payload["exit_code"], 4)
                self.assertIn("recovery", payload)
                self.assertIn(str((loop_home / ".loop-config.json").resolve()), [str(Path(p).resolve()) for p in payload["wrote_files"]])
            finally:
                if prev_home is None:
                    os.environ.pop("XXN_LOOP_HOME", None)
                else:
                    os.environ["XXN_LOOP_HOME"] = prev_home

    def test_r2_prewrite_doctor_lock_timeout_collision_scheme_and_forge_inference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "loop-home"
            loop_home.mkdir()
            (loop_home / "preferences.yaml").write_text("unknown_bad_field: 1\n", encoding="utf-8")
            repo = root / "repo"
            self._init_git_repo(repo, remote_url="https://github.com/team/app.git")

            env = {
                **os.environ,
                "XXN_LOOP_HOME": str(loop_home),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            }
            env.pop("LOOP_CONFIG", None)

            r_bad_pref = self.worker.run(
                ["init", "--repo-dir", str(repo), "--mode", "single", "--allow-no-ci", "no", "--confirm", "--json"],
                cwd=repo, env=env,
            )
            self.assertEqual(r_bad_pref.returncode, 1)
            self.assertEqual(json.loads(r_bad_pref.stdout)["wrote_files"], [])
            self.assertFalse((loop_home / ".loop-config.json").exists())
            self.assertFalse((loop_home / "host.yaml").exists())
            self.assertEqual({p.name for p in loop_home.iterdir()}, {"preferences.yaml"})
            (loop_home / "preferences.yaml").unlink()

            prev_home = os.environ.get("XXN_LOOP_HOME")
            os.environ["XXN_LOOP_HOME"] = str(loop_home)
            try:
                with mock.patch("xxn_lite_loop.init_wizard.file_lock", side_effect=TimeoutError("lock busy")):
                    rc_lock, p_lock = run_init(
                        repo_dir=repo,
                        mode="single",
                        allow_no_ci="no",
                        verify_cmd="",
                        confirm=True,
                        interactive=False,
                        cwd=repo,
                    )
                self.assertEqual(rc_lock, 3)
                self.assertEqual(p_lock["exit_code"], 3)

                repo_unk = root / "repo-unk"
                self._init_git_repo(repo_unk, remote_url="https://code.example.test:8443/group/sub/repo.git")
                with self.assertRaises(Exception) as ctx_unk:
                    run_init(repo_dir=repo_unk, dry_run=True, interactive=False)
                self.assertIn("--forge", str(ctx_unk.exception))

                rc_ghe, p_ghe = run_init(
                    repo_dir=root,
                    repo_override="team/svc",
                    host_override="corp.ghe.com",
                    dry_run=True,
                    interactive=False,
                )
                self.assertEqual(rc_ghe, 0)
                self.assertEqual(p_ghe["planned_config"]["repos_config"]["team/svc"]["forge"], "github")

                cfg_path = loop_home / ".loop-config.json"
                cfg_path.write_text(
                    json.dumps(
                        {
                            "forge": "github",
                            "host": "github.com",
                            "owner": "alice",
                            "repos_config": {"team/shared": {"forge": "github", "host": "github.com", "owner": "alice"}},
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                repo_gl_same = root / "repo-gl-same"
                self._init_git_repo(repo_gl_same, remote_url="https://gitlab.example.local/team/shared.git")
                with self.assertRaises(Exception) as ctx_col:
                    run_init(
                        repo_dir=repo_gl_same,
                        mode="single",
                        allow_no_ci="no",
                        verify_cmd="",
                        confirm=True,
                        interactive=False,
                        cwd=repo_gl_same,
                    )
                self.assertIn("拒绝跨平台/跨主机覆盖", str(ctx_col.exception))

                repo_gl_other = root / "repo-gl-other"
                self._init_git_repo(repo_gl_other, remote_url="https://gitlab.example.local/team/other.git")
                rc_other, _ = run_init(
                    repo_dir=repo_gl_other,
                    mode="single",
                    allow_no_ci="no",
                    verify_cmd="",
                    confirm=True,
                    interactive=False,
                    cwd=repo_gl_other,
                )
                self.assertEqual(rc_other, 0)
                cfg_other = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(cfg_other["repos"][0], "team/shared")
                self.assertNotIn("owner", cfg_other["repos_config"]["team/other"])

                cfg_http_top = root / "top-http.json"
                cfg_http_top.write_text(
                    json.dumps(
                        {
                            "forge": "gitlab",
                            "host": "gitlab.local",
                            "scheme": "http",
                            "owner": "alice",
                            "repos": ["grp/app"],
                            "repos_config": {"grp/app": {"forge": "gitlab", "host": "gitlab.local", "scheme": "http"}},
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                repo_https = root / "repo-https"
                self._init_git_repo(repo_https, remote_url="https://gitlab.local/grp/app.git")
                rc_https, _ = run_init(
                    repo_dir=repo_https,
                    mode="single",
                    allow_no_ci="no",
                    verify_cmd="",
                    confirm=True,
                    config_path=cfg_http_top,
                    config_explicit=True,
                    interactive=False,
                    cwd=repo_https,
                )
                self.assertEqual(rc_https, 0)
                cfg_https = json.loads(cfg_http_top.read_text(encoding="utf-8"))
                self.assertEqual(cfg_https["repos_config"]["grp/app"]["scheme"], "https")
            finally:
                if prev_home is None:
                    os.environ.pop("XXN_LOOP_HOME", None)
                else:
                    os.environ["XXN_LOOP_HOME"] = prev_home

    def test_partial_hook_sync_reports_completed_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / "home"
            (home / "hooks" / "loop-guard.ps1").mkdir(parents=True)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                rc, payload = run_init(env_only=True, confirm=True, interactive=False, cwd=tmp)
            self.assertEqual(rc, 4, payload)
            self.assertEqual(payload["wrote_files"], [str(home / "hooks" / "loop-guard.sh")])

    def test_confirm_argv_i5_and_stable_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            repo = root / "repo a"
            self._init_git_repo(repo, remote_url="https://github.com/acme/demo.git", with_ci=False)
            env = {**os.environ, "XXN_LOOP_HOME": str(home)}
            env.pop("LOOP_CONFIG", None)

            def cli(*args):
                result = self.worker.run(args, cwd=repo, env=env)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                return json.loads(result.stdout)

            opts = ["--forge=github", "--host=github.com", "--owner=alice", "--mode=multi",
                    "--extra-repo=acme/web", "--allow-no-ci=yes", "--allow-mainline-merge=yes",
                    "--verify-cmd=", "--merge-method=squash"]
            argv = cli("init", *opts, "--dry-run", "--json")["confirm_argv"]
            for opt in opts:
                self.assertIn(opt, argv)
            self.assertFalse(home.exists())
            result = cli(*argv[1:], "--json")
            config = {**result["planned_config"], "_repos_source": "explicit"}
            for cwd in (repo, home / "roles" / "搭档"):
                check_after_write(FakeForge(root / "store.json"), home, "alice", argv, cwd.resolve(),
                                  {"rc": 0, "json": result}, config=config)
            self.assertFalse(config["repos_config"]["acme/web"]["allow_mainline_merge"])
            cli("init", "--confirm", "--json")
            preview = cli("init", "--dry-run", "--json")
            self.assertTrue(preview["registration"]["noop"])
            self.assertTrue(preview["known"]["allow_mainline_merge"])
            self.assertEqual(preview["known"]["merge_method"], "squash")
            paths = cli("guard", "--print-hook-paths")
            for key in ("posix", "powershell"):
                stable = Path(paths[key])
                self.assertEqual(stable.parent, home.resolve() / "hooks")
                self.assertEqual(stable.read_bytes(), Path(paths["bundled"][key]).read_bytes())
            report = cli("doctor", "--json")["hooks"]
            self.assertTrue(report["bundled_scripts_ready"])
            self.assertTrue(report["stable_hooks_synced"])
            self.assertEqual(report["host_mount_status"], "unknown")
            Path(paths["posix"]).write_text("stale", encoding="utf-8")
            self.assertFalse(cli("doctor", "--json")["hooks"]["stable_hooks_synced"])
            self.assertEqual(cli("guard", "--print-hook-paths")["posix"], paths["bundled"]["posix"])
            cli("init", "--env-only", "--confirm", "--json")
            self.assertTrue(cli("doctor", "--json")["hooks"]["stable_hooks_synced"])

    def test_pr_b_g1_g2_g3_g4_reentry_idempotency_and_text_outputs(self) -> None:
        parser = build_parser()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "loop-home"
            repo_a = root / "repo-a"
            self._init_git_repo(repo_a, remote_url="https://github.com/acme/demo.git", with_ci=False)
            env = {
                **os.environ,
                "XXN_LOOP_HOME": str(loop_home),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            }
            env.pop("LOOP_CONFIG", None)

            def _cli(*argv: str, cwd: Path = repo_a) -> subprocess.CompletedProcess[str]:
                return self.worker.run(list(argv), cwd=cwd, env=env)

            # G4: --env-only sets registration=None, needs_answers=[], confirm_argv starts with loop init --env-only
            r_env = _cli("init", "--env-only", "--dry-run", "--json")
            self.assertEqual(r_env.returncode, 0, r_env.stderr)
            p_env = json.loads(r_env.stdout)
            self.assertIsNone(p_env["registration"])
            self.assertEqual(p_env["needs_answers"], [])
            self.assertEqual(p_env["confirm_argv"], ["loop", "init", "--env-only", "--confirm"])

            r_dry0 = _cli("init", "--repo-dir", str(repo_a), "--dry-run", "--json")
            self.assertEqual(r_dry0.returncode, 0, r_dry0.stderr)
            p_dry0 = json.loads(r_dry0.stdout)
            self.assertEqual(p_dry0["registration"]["status"], "unregistered")
            self.assertFalse(p_dry0["registration"]["noop"])
            self.assertEqual(p_dry0["registration"]["added_repos"], ["acme/demo"])
            self.assertEqual(p_dry0["known"], {"verify_cmd": None, "allow_no_ci": None, "extra_repos": [], "allow_mainline_merge": None, "merge_method": None})
            self.assertEqual(p_dry0["needs_answers"], ["mode", "allow_no_ci", "allow_mainline_merge", "verify_cmd"])
            self.assertIsNone(p_dry0["confirm_argv"])

            r_dry0_txt = _cli("init", "--repo-dir", str(repo_a), "--dry-run")
            self.assertEqual(r_dry0_txt.returncode, 0, r_dry0_txt.stderr)
            self.assertIn("登记状态：未登记", r_dry0_txt.stdout)
            self.assertIn("还需回答：", r_dry0_txt.stdout)
            self.assertEqual(sum(1 for ln in r_dry0_txt.stdout.splitlines() if ln.startswith("下一步：")), 1)
            self.assertEqual(check_no_host_or_model_binding(r_dry0_txt.stdout), [])

            # G4: Passing --verify-cmd "" satisfies verify_cmd without creating hints.md
            r_dry_empty_v = _cli(
                "init", "--repo-dir", str(repo_a), "--mode", "single", "--allow-no-ci", "yes",
                "--allow-mainline-merge=no", "--verify-cmd", "", "--dry-run", "--json",
            )
            self.assertEqual(r_dry_empty_v.returncode, 0, r_dry_empty_v.stderr)
            p_dry_ev = json.loads(r_dry_empty_v.stdout)
            self.assertEqual(p_dry_ev["needs_answers"], [])
            self.assertIsNotNone(p_dry_ev["confirm_argv"])

            # G4 + idempotent closure: preview with all answers -> execute confirm_argv -> dry-run yields noop=True
            r_dry1 = _cli(
                "init", "--repo-dir", str(repo_a), "--mode", "single", "--allow-no-ci", "yes",
                "--allow-mainline-merge", "no", "--verify-cmd", "uv run pytest", "--dry-run", "--json",
            )
            self.assertEqual(r_dry1.returncode, 0, r_dry1.stderr)
            p_dry1 = json.loads(r_dry1.stdout)
            self.assertEqual(p_dry1["needs_answers"], [])
            confirm_argv = p_dry1["confirm_argv"]
            self.assertIsInstance(confirm_argv, list)
            self.assertEqual(confirm_argv[:2], ["loop", "init"])
            parser.parse_args(confirm_argv[1:])

            r_dry1_txt = _cli(
                "init", "--repo-dir", str(repo_a), "--mode", "single", "--allow-no-ci", "yes",
                "--allow-mainline-merge", "no", "--verify-cmd", "uv run pytest", "--dry-run",
            )
            self.assertEqual(r_dry1_txt.returncode, 0, r_dry1_txt.stderr)
            self.assertIn("（会写入本机配置）", r_dry1_txt.stdout)
            self.assertEqual(sum(1 for ln in r_dry1_txt.stdout.splitlines() if ln.startswith("下一步：")), 1)

            r_exec = _cli(*confirm_argv[1:], "--json")
            self.assertEqual(r_exec.returncode, 0, r_exec.stderr)
            self.assertTrue(json.loads(r_exec.stdout)["ok"])

            # G1 regression: re-running `loop init --confirm` without --allow-no-ci preserves allow_no_ci=True!
            hints_path = repo_a / ".xxn-loop" / "hints.md"
            custom_hints = f"# 团队自定义说明\n\n  {VERIFY_BEGIN}\n- 本地验证命令：`uv run pytest`\n{VERIFY_END}\n\n尾部备注\n"
            hints_path.write_text(custom_hints, encoding="utf-8")
            hints_bytes_before = hints_path.read_bytes()

            r_reenter = _cli("init", "--repo-dir", str(repo_a), "--confirm", "--json")
            self.assertEqual(r_reenter.returncode, 0, r_reenter.stderr)
            cfg_saved = json.loads((loop_home / ".loop-config.json").read_text(encoding="utf-8"))
            self.assertIs(cfg_saved["repos_config"]["acme/demo"]["allow_no_ci"], True)
            config_path = loop_home / ".loop-config.json"
            flags = cfg_saved["repos_config"]["acme/demo"]
            self.assertIs(flags.pop("allow_mainline_merge"), False)
            config_path.write_text(json.dumps(cfg_saved), encoding="utf-8")
            # G3: existing hints.md verify block is untouched byte-for-byte when --verify-cmd is omitted
            self.assertEqual(hints_path.read_bytes(), hints_bytes_before)

            # Idempotent closure: dry-run after confirm yields noop=True and text says 本次无变化
            r_noop = _cli("init", "--repo-dir", str(repo_a), "--dry-run", "--json")
            self.assertEqual(r_noop.returncode, 0, r_noop.stderr)
            p_noop = json.loads(r_noop.stdout)
            self.assertEqual(p_noop["registration"]["status"], "registered")
            self.assertTrue(p_noop["registration"]["noop"])
            self.assertEqual(p_noop["registration"]["changes"], [])
            self.assertEqual(p_noop["known"]["allow_no_ci"], True)
            self.assertEqual(p_noop["known"]["verify_cmd"], "uv run pytest")
            self.assertEqual(p_noop["needs_answers"], [])

            r_noop_txt = _cli("init", "--repo-dir", str(repo_a), "--dry-run")
            self.assertEqual(r_noop_txt.returncode, 0, r_noop_txt.stderr)
            self.assertIn("本次无变化", r_noop_txt.stdout)
            self.assertEqual(sum(1 for ln in r_noop_txt.stdout.splitlines() if ln.startswith("下一步：")), 1)

            self.assertNotIn("allow_mainline_merge", p_noop["planned_config"]["repos_config"]["acme/demo"])
            flags["allow_mainline_merge"] = True
            config_path.write_text(json.dumps(cfg_saved), encoding="utf-8")
            # G2 branch 1: --mode single + --extra-repo -> Stage A rc=1, zero writes
            cfg_bytes_before = (loop_home / ".loop-config.json").read_bytes()
            r_g2_err = _cli("init", "--repo-dir", str(repo_a), "--mode", "single", "--extra-repo", "acme/b", "--confirm", "--json")
            self.assertEqual(r_g2_err.returncode, 1)
            self.assertIn("--extra-repo", r_g2_err.stderr)
            self.assertIn("--mode multi", r_g2_err.stderr)
            self.assertEqual((loop_home / ".loop-config.json").read_bytes(), cfg_bytes_before)

            # G2 branch 2: --extra-repo without --mode -> implicitly multi, preserves acme/demo allow_no_ci=True
            r_g2_ok = _cli("init", "--repo-dir", str(repo_a), "--extra-repo", "acme/b", "--confirm", "--json")
            self.assertEqual(r_g2_ok.returncode, 0, r_g2_ok.stderr)
            p_g2 = json.loads(r_g2_ok.stdout)
            self.assertEqual(p_g2["answers"]["mode"], "multi")
            self.assertEqual(p_g2["registration"]["added_repos"], ["acme/b"])
            cfg_g2 = json.loads((loop_home / ".loop-config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg_g2["repos"], ["acme/demo", "acme/b"])
            self.assertIs(cfg_g2["repos_config"]["acme/demo"]["allow_no_ci"], True)
            self.assertIs(cfg_g2["repos_config"]["acme/demo"]["allow_mainline_merge"], True)

            # G1 interactive protection: CI added to repo with allow_no_ci=True -> interactive without --allow-no-ci rejects rc=1
            wf = repo_a / ".github" / "workflows" / "ci.yml"
            wf.parent.mkdir(parents=True, exist_ok=True)
            wf.write_text("name: CI\n", encoding="utf-8")
            cfg_before_ci = (loop_home / ".loop-config.json").read_bytes()
            prompts_seen: list[str] = []

            def _capture_prompt(prompt: str) -> str:
                prompts_seen.append(prompt)
                if "确认写入" in prompt:
                    return "y"
                return ""

            prev_home = os.environ.get("XXN_LOOP_HOME")
            os.environ["XXN_LOOP_HOME"] = str(loop_home)
            try:
                with self.assertRaisesRegex(ValidationError, "allow_no_ci"):
                    run_init(repo_dir=repo_a, interactive=True, input_fn=_capture_prompt, cwd=repo_a)
            finally:
                if prev_home is None:
                    os.environ.pop("XXN_LOOP_HOME", None)
                else:
                    os.environ["XXN_LOOP_HOME"] = prev_home
            # G3 interactive prompt shows 回车沿用：<cmd>
            self.assertTrue(any("回车沿用：uv run pytest" in p for p in prompts_seen), prompts_seen)
            self.assertEqual((loop_home / ".loop-config.json").read_bytes(), cfg_before_ci)
            self.assertEqual(hints_path.read_bytes(), hints_bytes_before)

            # G4: repo with CI skips allow_no_ci in needs_answers
            repo_ci = root / "repo-ci"
            self._init_git_repo(repo_ci, remote_url="https://github.com/acme/with-ci.git", with_ci=True)
            r_ci = _cli("init", "--repo-dir", str(repo_ci), "--dry-run", "--json")
            self.assertEqual(r_ci.returncode, 0, r_ci.stderr)
            self.assertEqual(json.loads(r_ci.stdout)["needs_answers"], ["mode", "allow_mainline_merge", "verify_cmd"])

            # Text output for confirmed success and doctor failure
            r_ok_txt = _cli("init", "--env-only", "--confirm")
            self.assertEqual(r_ok_txt.returncode, 0, r_ok_txt.stderr)
            self.assertEqual(sum(1 for ln in r_ok_txt.stdout.splitlines() if ln.startswith("下一步：")), 1)
            self.assertIn("下一步：直接用一句话说需求", r_ok_txt.stdout)

            (loop_home / "preferences.yaml").write_text("bad_unknown: 1\n", encoding="utf-8")
            r_bad_txt = _cli("init", "--env-only", "--confirm")
            self.assertEqual(r_bad_txt.returncode, 1)
            self.assertEqual(sum(1 for ln in r_bad_txt.stdout.splitlines() if ln.startswith("下一步：")), 1)
            self.assertIn("下一步：loop doctor --format text", r_bad_txt.stdout)

    def test_pr92_r1_repo_slug_case_change_reuses_existing_entry_without_duplication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "loop-home"
            repo_a = root / "repo-a"
            self._init_git_repo(repo_a, remote_url="https://github.com/acme/demo.git", with_ci=False)
            env = {
                **os.environ,
                "XXN_LOOP_HOME": str(loop_home),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            }
            env.pop("LOOP_CONFIG", None)

            def _cli(*argv: str) -> subprocess.CompletedProcess[str]:
                return self.worker.run(list(argv), cwd=repo_a, env=env)

            r_init = _cli(
                "init", "--repo-dir", str(repo_a), "--mode", "single", "--allow-no-ci", "yes",
                "--verify-cmd", "uv run pytest", "--confirm", "--json",
            )
            self.assertEqual(r_init.returncode, 0, r_init.stderr)

            run_git(repo_a, "remote", "set-url", "origin", "https://github.com/Acme/Demo.git")

            r_dry = _cli("init", "--repo-dir", str(repo_a), "--dry-run", "--json")
            self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
            p_dry = json.loads(r_dry.stdout)
            self.assertEqual(p_dry["registration"]["status"], "registered")
            self.assertEqual(p_dry["registration"]["added_repos"], [])
            self.assertEqual(p_dry["registration"]["repos_after"], ["acme/demo"])
            self.assertTrue(p_dry["registration"]["noop"])
            self.assertIs(p_dry["known"]["allow_no_ci"], True)
            self.assertEqual(p_dry["needs_answers"], [])
            confirm_argv = p_dry["confirm_argv"]
            self.assertIsInstance(confirm_argv, list)

            r_exec = _cli(*confirm_argv[1:], "--json")
            self.assertEqual(r_exec.returncode, 0, r_exec.stderr)
            p_exec = json.loads(r_exec.stdout)
            self.assertTrue(p_exec["ok"])
            self.assertIs(p_exec["answers"]["allow_no_ci"], True)

            cfg_path = loop_home / ".loop-config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(cfg["repos"], ["acme/demo"])
            self.assertEqual(list(cfg["repos_config"].keys()), ["acme/demo"])
            self.assertIs(cfg["repos_config"]["acme/demo"]["allow_no_ci"], True)

            r_noop = _cli("init", "--repo-dir", str(repo_a), "--dry-run", "--json")
            self.assertEqual(r_noop.returncode, 0, r_noop.stderr)
            p_noop = json.loads(r_noop.stdout)
            self.assertTrue(p_noop["registration"]["noop"])
            self.assertEqual(p_noop["registration"]["changes"], [])

            r_extras = _cli(
                "init", "--repo-dir", str(repo_a), "--extra-repo", "ACME/DEMO",
                "--extra-repo", "acme/sub", "--extra-repo", "Acme/Sub", "--confirm", "--json",
            )
            self.assertEqual(r_extras.returncode, 0, r_extras.stderr)
            cfg_extras = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(cfg_extras["repos"], ["acme/demo", "acme/sub"])
            self.assertEqual(list(cfg_extras["repos_config"].keys()), ["acme/demo", "acme/sub"])
            self.assertIs(cfg_extras["repos_config"]["acme/demo"]["allow_no_ci"], True)

            run_git(repo_a, "remote", "set-url", "origin", "https://gitlab.example.local/ACME/DEMO.git")
            r_cross = _cli("init", "--repo-dir", str(repo_a), "--confirm", "--json")
            self.assertEqual(r_cross.returncode, 1, r_cross.stdout)
            self.assertIn("拒绝跨平台/跨主机覆盖", r_cross.stderr)

    def test_pr92_r1_confirm_argv_executes_noninteractively_in_tty_after_ci_added(self) -> None:
        parser = build_parser()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "loop-home"
            repo_a = root / "repo-a"
            self._init_git_repo(repo_a, remote_url="https://github.com/acme/demo.git", with_ci=False)
            env = {
                **os.environ,
                "XXN_LOOP_HOME": str(loop_home),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            }
            env.pop("LOOP_CONFIG", None)

            def _cli(*argv: str, cwd: Path = repo_a) -> subprocess.CompletedProcess[str]:
                return self.worker.run(list(argv), cwd=cwd, env=env)

            r_init = _cli(
                "init", "--repo-dir", str(repo_a), "--mode", "single", "--allow-no-ci", "yes",
                "--verify-cmd", "uv run pytest", "--confirm", "--json",
            )
            self.assertEqual(r_init.returncode, 0, r_init.stderr)

            wf = repo_a / ".github" / "workflows" / "ci.yml"
            wf.parent.mkdir(parents=True, exist_ok=True)
            wf.write_text("name: CI\n", encoding="utf-8")

            r_dry = _cli("init", "--repo-dir", str(repo_a), "--extra-repo", "acme/extra", "--dry-run", "--json")
            self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
            p_dry = json.loads(r_dry.stdout)
            self.assertEqual(p_dry["needs_answers"], [])
            confirm_argv = p_dry["confirm_argv"]
            self.assertIsInstance(confirm_argv, list)
            self.assertNotIn("--allow-no-ci", confirm_argv)
            self.assertNotIn("--verify-cmd", confirm_argv)

            parsed = parser.parse_args(confirm_argv[1:])
            prompt_calls: list[str] = []

            def _forbid_prompt(prompt: str) -> str:
                prompt_calls.append(prompt)
                raise AssertionError(f"confirm_argv unexpectedly prompted in TTY: {prompt}")

            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(loop_home)}):
                rc_tty, p_tty = run_init(
                    repo_dir=Path(parsed.repo_dir) if parsed.repo_dir else None,
                    env_only=bool(parsed.env_only),
                    repo_override=parsed.repo,
                    forge_override=parsed.init_forge,
                    host_override=parsed.host,
                    owner_override=parsed.owner,
                    mode=parsed.mode,
                    extra_repos=list(parsed.extra_repo or []),
                    allow_no_ci=parsed.allow_no_ci,
                    verify_cmd=parsed.verify_cmd,
                    confirm=bool(parsed.confirm),
                    dry_run=bool(parsed.dry_run),
                    interactive=True,
                    input_fn=_forbid_prompt,
                    cwd=repo_a,
                )
            self.assertEqual(prompt_calls, [])
            self.assertEqual(rc_tty, 0, p_tty)
            self.assertTrue(p_tty["ok"])

            cfg = json.loads((loop_home / ".loop-config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["repos"], ["acme/demo", "acme/extra"])
            self.assertIs(cfg["repos_config"]["acme/demo"]["allow_no_ci"], True)
            self.assertIs(cfg["repos_config"]["acme/extra"]["allow_no_ci"], False)

            r_noop = _cli("init", "--repo-dir", str(repo_a), "--dry-run", "--json")
            self.assertEqual(r_noop.returncode, 0, r_noop.stderr)
            p_noop = json.loads(r_noop.stdout)
            self.assertEqual(p_noop["registration"]["status"], "registered")
            self.assertTrue(p_noop["registration"]["noop"])
            self.assertEqual(p_noop["registration"]["changes"], [])

            repo_empty_v = root / "repo-empty-v"
            self._init_git_repo(repo_empty_v, remote_url="https://github.com/acme/empty-v.git", with_ci=False)
            r_dry_ev = _cli(
                "init", "--repo-dir", str(repo_empty_v), "--mode", "single", "--allow-no-ci", "no",
                "--allow-mainline-merge=no", "--verify-cmd", "", "--dry-run", "--json", cwd=repo_empty_v,
            )
            self.assertEqual(r_dry_ev.returncode, 0, r_dry_ev.stderr)
            ev_argv = json.loads(r_dry_ev.stdout)["confirm_argv"]
            self.assertIsInstance(ev_argv, list)
            ev_parsed = parser.parse_args(ev_argv[1:])
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(loop_home)}):
                rc_ev, p_ev = run_init(
                    repo_dir=Path(ev_parsed.repo_dir) if ev_parsed.repo_dir else None,
                    mode=ev_parsed.mode,
                    extra_repos=list(ev_parsed.extra_repo or []),
                    allow_mainline_merge=ev_parsed.allow_mainline_merge,
                    allow_no_ci=ev_parsed.allow_no_ci,
                    verify_cmd=ev_parsed.verify_cmd,
                    confirm=bool(ev_parsed.confirm),
                    interactive=True,
                    input_fn=_forbid_prompt,
                    cwd=repo_empty_v,
                )
            self.assertEqual(prompt_calls, [])
            self.assertEqual(rc_ev, 0, p_ev)
            self.assertFalse((repo_empty_v / ".xxn-loop" / "hints.md").exists())

    def test_init_merge_method_persists_and_rejects_gitlab_rebase_and_ci_includes_loop_branches(self) -> None:
        ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn('branches: [main, "loop/**"]', ci_text)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / ".xxn-loop"
            gh_repo = root / "gh-repo"
            gl_repo = root / "gl-repo"
            self._init_git_repo(gh_repo, remote_url="https://github.com/acme/gh-app.git", with_ci=True)
            self._init_git_repo(gl_repo, remote_url="https://gitlab.example.com/grp/gl-app.git", with_ci=True)

            with mock.patch("xxn_lite_loop.init_wizard.run_doctor", return_value=(0, {"ok": True, "checks": []})), \
                 mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(loop_home)}):
                rc_gh, p_gh = run_init(
                    repo_dir=gh_repo, mode="single", verify_cmd="", merge_method="squash",
                    confirm=True, interactive=False, cwd=gh_repo,
                )
                self.assertEqual(rc_gh, 0, p_gh)
                cfg_gh = json.loads((loop_home / ".loop-config.json").read_text(encoding="utf-8"))
                self.assertEqual(cfg_gh["repos_config"]["acme/gh-app"]["merge_method"], "squash")

                # Re-running dry-run without --merge-method preserves locked merge_method and is noop
                rc_noop, p_noop = run_init(
                    repo_dir=gh_repo, dry_run=True, interactive=False, cwd=gh_repo,
                )
                self.assertEqual(rc_noop, 0, p_noop)
                self.assertTrue(p_noop["registration"]["noop"], p_noop["registration"])
                self.assertEqual(p_noop["planned_config"]["repos_config"]["acme/gh-app"]["merge_method"], "squash")

                # GitLab repo accepts squash and rejects rebase at Stage A
                with self.assertRaisesRegex(ValidationError, "rebase"):
                    run_init(
                        repo_dir=gl_repo, mode="single", verify_cmd="", merge_method="rebase",
                        confirm=True, interactive=False, cwd=gl_repo,
                    )
                rc_gl, p_gl = run_init(
                    repo_dir=gl_repo, mode="single", verify_cmd="", merge_method="squash",
                    confirm=True, interactive=False, cwd=gl_repo,
                )
                self.assertEqual(rc_gl, 0, p_gl)
                cfg_gl = json.loads((loop_home / ".loop-config.json").read_text(encoding="utf-8"))
                self.assertEqual(cfg_gl["repos_config"]["grp/gl-app"]["merge_method"], "squash")


if __name__ == "__main__":
    unittest.main()
