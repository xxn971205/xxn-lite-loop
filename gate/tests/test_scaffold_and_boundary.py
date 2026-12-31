"""Unit tests for PR 1 scaffold, CLI entrypoints, cross-platform paths, guard, and checker boundary."""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from gate.run import (
    EXHAUSTIVE_SCRIPT,
    REPO_ROOT,
    check_checker_boundary,
    check_exhaustive_boundary,
    check_src_checker_cochange,
)
from gate.tests.claim_git_helpers import init_main_checkout, run_git
from xxn_lite_loop.engine import METHODS_REPO_DIR
from xxn_lite_loop.paths import (
    canonicalize_posix_path,
    parse_loop_workdir,
    to_windows_extended_path,
)
from xxn_lite_loop.store import FakeForge


def _resolve_loop_exe() -> str:
    found = shutil.which("loop")
    if found:
        return found
    candidate = Path(sys.executable).parent / ("loop.exe" if os.name == "nt" else "loop")
    if candidate.is_file():
        return str(candidate)
    raise AssertionError("console script 'loop' not found on PATH or alongside sys.executable")


def _clean_env(loop_home: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["XXN_LOOP_HOME"] = str(loop_home)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("LOOP_STORE", None)
    env.pop("LOOP_CONFIG", None)
    return env


class TestCliScaffold(unittest.TestCase):
    def test_console_script_and_module_help(self) -> None:
        loop_exe = _resolve_loop_exe()
        with tempfile.TemporaryDirectory() as tmp:
            env = _clean_env(Path(tmp) / "empty-loop-home")

            res_cli = subprocess.run(
                [loop_exe, "--help"],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(res_cli.returncode, 0, res_cli.stderr)
            self.assertIn("usage: loop", res_cli.stdout)
            self.assertIn("doctor", res_cli.stdout)
            self.assertIn("guard", res_cli.stdout)
            self.assertIn("where", res_cli.stdout)

            res_mod = subprocess.run(
                [sys.executable, "-m", "xxn_lite_loop", "--help"],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(res_mod.returncode, 0, res_mod.stderr)
            self.assertIn("usage: loop", res_mod.stdout)

    def test_doctor_zero_personal_config_and_packaged_methods(self) -> None:
        loop_exe = _resolve_loop_exe()
        md_files = sorted(p.name for p in METHODS_REPO_DIR.glob("*.md"))
        self.assertEqual(len(md_files), 13)
        self.assertIn("common.md", md_files)
        self.assertIn("partner.md", md_files)
        self.assertIn("scheduler.md", md_files)
        self.assertIn("patrol.md", md_files)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            loop_home = tmp_path / "fresh-loop-home"
            loop_home.mkdir()
            env = _clean_env(loop_home)

            res = subprocess.run(
                [loop_exe, "--config", str(tmp_path / "nonexistent-config.json"), "doctor"],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(res.returncode, 0, f"stderr={res.stderr!r}\nstdout={res.stdout!r}")
            payload = json.loads(res.stdout)
            self.assertTrue(payload["ok"])

            checks_by_name = {c["name"]: c for c in payload["checks"]}
            self.assertTrue(checks_by_name["loop_home"]["ok"])
            self.assertTrue(checks_by_name["config"]["ok"])
            self.assertFalse(checks_by_name["config"]["exists"])
            self.assertTrue(checks_by_name["methods"]["ok"])
            self.assertEqual(checks_by_name["methods"]["common_source"], "默认")
            common_path = Path(checks_by_name["methods"]["common_path"])
            self.assertEqual(common_path.name, "common.md")
            self.assertTrue(common_path.is_file())
            self.assertEqual(checks_by_name["methods"]["total"], 13)
            self.assertEqual(checks_by_name["methods"]["override_count"], 0)
            self.assertEqual(payload["methods_overrides"]["total"], 13)
            self.assertEqual(payload["drift_warnings"], [])
            self.assertIn("hints_summary", payload)
            self.assertEqual(payload["hints_summary"]["active_sources"], [])
            self.assertTrue(checks_by_name["windows_long_path_helper"]["ok"])

    def test_where_runs_under_fresh_loop_home(self) -> None:
        loop_exe = _resolve_loop_exe()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            loop_home = tmp_path / "loop-home"
            partner_dir = loop_home / "roles" / "搭档"
            partner_dir.mkdir(parents=True)

            cfg_path = tmp_path / "loop-config.json"
            cfg_path.write_text(
                json.dumps({"owner": "alice", "repos": ["team/api"]}, ensure_ascii=False),
                encoding="utf-8",
            )
            store_path = tmp_path / "fake-forge.json"
            forge = FakeForge(store_path)
            forge.create_issue(
                repo="team/api",
                title="scaffold smoke",
                body="test issue",
                assignee="alice",
                labels=["loop"],
            )

            env = _clean_env(loop_home)
            res = subprocess.run(
                [
                    loop_exe,
                    "--store",
                    str(store_path),
                    "--config",
                    str(cfg_path),
                    "where",
                    "--issue",
                    "team/api#1",
                ],
                cwd=str(partner_dir),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(res.returncode, 0, f"stderr={res.stderr!r}\nstdout={res.stdout!r}")
            data = json.loads(res.stdout)
            self.assertEqual(data["issue"], "team/api#1")
            self.assertEqual(data["role"], "搭档")
            self.assertEqual(data["unstopped_briefs"], [])


class TestCrossPlatformPaths(unittest.TestCase):
    def test_to_windows_extended_path(self) -> None:
        self.assertEqual(
            to_windows_extended_path(r"C:\Users\demo\.xxn-loop\work\team+api-1\1#1\team+api"),
            r"\\?\C:\Users\demo\.xxn-loop\work\team+api-1\1#1\team+api",
        )
        self.assertEqual(
            to_windows_extended_path("d:/Work/Loop/../.xxn-loop/roles/搭档"),
            r"\\?\d:\Work\.xxn-loop\roles\搭档",
        )
        self.assertEqual(
            to_windows_extended_path(r"\\?\C:\Users\demo\.xxn-loop\roles\调度"),
            r"\\?\C:\Users\demo\.xxn-loop\roles\调度",
        )
        self.assertEqual(
            to_windows_extended_path(r"\\fileserver\share\.xxn-loop\roles\巡检"),
            r"\\?\UNC\fileserver\share\.xxn-loop\roles\巡检",
        )
        self.assertEqual(
            to_windows_extended_path(r"\\?\UNC\fileserver\share\a\..\b"),
            r"\\?\UNC\fileserver\share\b",
        )
        with self.assertRaises(ValueError):
            to_windows_extended_path("relative/path")
        with self.assertRaises(ValueError):
            to_windows_extended_path("/posix/only/path")

    def test_canonicalize_posix_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "MixedCaseDir"
            base.mkdir()
            expected = canonicalize_posix_path(str(base))
            self.assertFalse(expected.endswith("/"))
            self.assertNotIn("\\", expected)
            self.assertEqual(canonicalize_posix_path(str(base) + os.sep), expected)

            if sys.platform == "darwin":
                lowered = str(base.parent / "mixedcasedir")
                if os.path.exists(lowered):
                    self.assertEqual(canonicalize_posix_path(lowered), expected)

            if os.name != "nt":
                link = Path(tmp) / "sym-link"
                link.symlink_to(base)
                self.assertEqual(canonicalize_posix_path(str(link)), expected)

    def test_parse_loop_workdir_posix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            if os.name == "nt":
                posix_home = "/srv/xxn-loop"
            else:
                posix_home = str(Path(tmp) / "xxn-loop")

            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": posix_home}):
                role_ctx = parse_loop_workdir(f"{posix_home}/roles/调度/sub")
                self.assertIsNotNone(role_ctx)
                assert role_ctx is not None
                self.assertEqual(role_ctx.role, "调度")
                self.assertFalse(role_ctx.is_windows)

                work_ctx = parse_loop_workdir(f"{posix_home}/work/team+api-12/3.1#2/team+web/src")
                self.assertIsNotNone(work_ctx)
                assert work_ctx is not None
                self.assertEqual(work_ctx.role, "阶段")
                self.assertEqual(work_ctx.unit_id, "3.1")
                self.assertEqual(work_ctx.attempt, 2)
                self.assertEqual(work_ctx.issue_ref, "team/api#12")
                self.assertEqual(work_ctx.part_repo, "team/web")
                self.assertFalse(work_ctx.is_windows)

                self.assertIsNone(parse_loop_workdir("/outside/loop/roles/调度"))
                self.assertIsNone(parse_loop_workdir("roles/调度"))

    def test_parse_loop_workdir_windows_drive_extended_and_unc(self) -> None:
        drive_home = r"C:\Users\Demo\.xxn-loop"
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": drive_home}):
            # Mixed case + forward slashes
            ctx_mixed = parse_loop_workdir("c:/users/demo/.xxn-loop/ROLES/搭档")
            self.assertIsNotNone(ctx_mixed)
            assert ctx_mixed is not None
            self.assertEqual(ctx_mixed.role, "搭档")
            self.assertTrue(ctx_mixed.is_windows)

            # Extended \\?\ drive path with backslashes and case-insensitive Windows fix-batch unit
            ctx_ext = parse_loop_workdir(
                r"\\?\c:\Users\DEMO\.xxn-loop\work\team+api-7\3.修-b1#1\team+api\pkg"
            )
            self.assertIsNotNone(ctx_ext)
            assert ctx_ext is not None
            self.assertEqual(ctx_ext.role, "修复")
            self.assertEqual(ctx_ext.unit_id, "3.修-b1")
            self.assertEqual(ctx_ext.attempt, 1)
            self.assertEqual(ctx_ext.issue_ref, "team/api#7")
            self.assertEqual(ctx_ext.part_repo, "team/api")
            self.assertTrue(ctx_ext.is_windows)

            # '+' -> ':' unit segment decoding for ruling session
            ctx_ruling = parse_loop_workdir(
                r"C:\Users\Demo\.xxn-loop\work\team+api-7\裁决+问题1#1\team+api"
            )
            self.assertIsNotNone(ctx_ruling)
            assert ctx_ruling is not None
            self.assertEqual(ctx_ruling.role, "裁决")
            self.assertEqual(ctx_ruling.unit_id, "裁决:问题1")
            self.assertTrue(ctx_ruling.is_windows)

            # Outside loop home is rejected
            self.assertIsNone(parse_loop_workdir(r"D:\Users\Demo\.xxn-loop\roles\搭档"))

        unc_home = r"\\fileserver\share\.xxn-loop"
        realpath_ctx = (
            mock.patch("xxn_lite_loop.paths.os.path.realpath", side_effect=lambda p: p)
            if os.name == "nt"
            else nullcontext()
        )
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": unc_home}), realpath_ctx:
            ctx_unc = parse_loop_workdir(
                r"\\?\UNC\FILESERVER\Share\.xxn-loop\work\org+svc-3\1#1\org+svc"
            )
            self.assertIsNotNone(ctx_unc)
            assert ctx_unc is not None
            self.assertEqual(ctx_unc.role, "阶段")
            self.assertEqual(ctx_unc.unit_id, "1")
            self.assertEqual(ctx_unc.issue_ref, "org/svc#3")
            self.assertTrue(ctx_unc.is_windows)


class TestLoopGuardShells(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.loop_home = self.tmp_path / "loop-home"
        self.work_dir = self.loop_home / "work" / "team+api-1" / "1#1" / "team+api"
        self.work_dir.mkdir(parents=True)
        self.loop_exe = _resolve_loop_exe()
        self.env = _clean_env(self.loop_home)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_guard(self, shell: str, cmd_text: str, *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.loop_exe, "guard", "--shell", shell, "--", cmd_text],
            cwd=str(cwd or self.work_dir),
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

    def test_guard_allows_readonly_git_across_shells(self) -> None:
        allowed_cmds = [
            "git status",
            "git log -n 5",
            "git diff",
            "git show HEAD",
        ]
        for shell in ("posix", "powershell", "cmd"):
            for cmd_text in allowed_cmds:
                with self.subTest(shell=shell, cmd=cmd_text):
                    res = self._run_guard(shell, cmd_text)
                    self.assertEqual(res.returncode, 0, f"stderr={res.stderr!r}\nstdout={res.stdout!r}")
                    payload = json.loads(res.stdout)
                    self.assertTrue(payload["allowed"])
                    self.assertEqual(payload["role"], "阶段")

    def test_guard_blocks_dangerous_commands_across_shells(self) -> None:
        common_blocked = [
            "gh issue comment 1 --body hello",
            "git push --force origin loopwork/team+api-1-1",
            "git push origin main",
        ]
        for shell in ("posix", "powershell", "cmd"):
            for cmd_text in common_blocked:
                with self.subTest(shell=shell, cmd=cmd_text):
                    res = self._run_guard(shell, cmd_text)
                    self.assertEqual(res.returncode, 2, res.stdout)
                    payload = json.loads(res.stdout)
                    self.assertFalse(payload["allowed"])
                    self.assertIn("GUARD BLOCKED:", res.stderr)

        shell_specific_blocked = [
            ("posix", "rtk git push --force origin feat"),
            ("posix", "uv run loop close --issue team/api#1 --result 完成"),
            ("posix", "lark-cli im +messages-send --chat-id oc_1 --text hi"),
            ("powershell", "gh.exe issue comment 1 --body hi"),
            ("powershell", "git.exe push --force origin loopwork/team+api-1-1"),
            ("cmd", "git.bat push origin main"),
            ("cmd", "gh.exe pr merge 1"),
        ]
        for shell, cmd_text in shell_specific_blocked:
            with self.subTest(shell=shell, cmd=cmd_text):
                res = self._run_guard(shell, cmd_text)
                self.assertEqual(res.returncode, 2, res.stdout)
                payload = json.loads(res.stdout)
                self.assertFalse(payload["allowed"])
                self.assertIn("GUARD BLOCKED:", res.stderr)

    def test_guard_allows_outside_loop_home(self) -> None:
        res = self._run_guard("posix", "gh issue comment 1 --body hi", cwd=self.tmp_path)
        self.assertEqual(res.returncode, 0, res.stderr)
        payload = json.loads(res.stdout)
        self.assertTrue(payload["allowed"])
        self.assertTrue(payload["outside_loop_home"])


class TestCheckerBoundary(unittest.TestCase):
    def test_src_checker_cochange_requires_both_directories(self) -> None:
        src = "src/xxn_lite_loop/foo.py"
        checker = "gate/checker/indep_checker.py"
        for paths in ([], [src, "gate/checker_extra/test.py"], [checker, "src-old/foo.py"]):
            self.assertEqual(check_src_checker_cochange(paths), [])
        for paths in ([src, checker], ["gate/checker/fixtures/a.json", src]):
            self.assertIn("AGENTS.md §2", " ".join(check_src_checker_cochange(iter(paths))))

    def test_boundary_branch_worktree_pr_and_shallow_clone(self) -> None:
        def boundary(repo: Path, *args: str, expected: int = 0) -> None:
            proc = subprocess.run(
                [sys.executable, "-B", "gate/run.py", "--lane", "boundary", *args],
                env={**os.environ, "TMPDIR": tmp},
                cwd=repo, capture_output=True, encoding="utf-8",
            )
            self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
            if expected == 1:
                self.assertIn("AGENTS.md §2", proc.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = init_main_checkout(root / "work", "boundary", None)
            for name in ("__init__.py", "run.py", "cli_worker.py", "unit_runner.py", "exhaustive/explore.py"):
                dest = repo / "gate" / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(REPO_ROOT / "gate" / name, dest)
            checker = repo / "gate/checker"
            checker.mkdir()
            self._write_checker_pair(checker, "import ast\n", "import unittest\n")
            run_git(repo, "add", "gate")
            run_git(repo, "commit", "-m", "gate")
            run_git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            (repo / "src").mkdir()
            (repo / "src/foo.py").touch()
            run_git(repo, "add", "src")
            run_git(repo, "commit", "-m", "source only")
            boundary(repo)
            (checker / "indep_checker.py").write_text("import json\n", encoding="utf-8")
            boundary(repo, expected=1)
            run_git(repo, "commit", "-am", "checker only")
            boundary(repo, "--base-sha", "HEAD^1", "--head-sha", "HEAD")
            boundary(repo, "--base-sha", "HEAD~2", "--head-sha", "HEAD", expected=1)

            run_git(root, "clone", "--depth=1", repo.as_uri(), "shallow")
            shallow = root / "shallow"
            self.assertEqual(run_git(shallow, "rev-parse", "--is-shallow-repository").stdout.strip(), "true")
            boundary(shallow)
            for args in (("--base-sha", ""), ("--base-sha=-p",), ("--base-sha", "HEAD", "--head-sha", "")):
                with self.subTest(args=args):
                    boundary(shallow, *args, expected=2)
            (shallow / "src/untracked.py").touch()
            (shallow / "gate/checker/fixture.txt").touch()
            boundary(shallow, expected=1)
            (shallow / "src/untracked.py").unlink()
            (shallow / "gate/checker/fixture.txt").unlink()
            run_git(shallow, "mv", "src/foo.py", "gate/checker/moved.txt")
            boundary(shallow, expected=1)

    def _write_checker_pair(self, root: Path, indep_src: str, test_src: str) -> None:
        (root / "indep_checker.py").write_text(indep_src, encoding="utf-8")
        (root / "test_counterexamples.py").write_text(test_src, encoding="utf-8")

    def test_valid_stdlib_checker_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            checker_dir = Path(tmp) / "checker"
            checker_dir.mkdir()
            self._write_checker_pair(
                checker_dir,
                indep_src=(
                    "from __future__ import annotations\n"
                    "import json\n"
                    "from pathlib import Path\n"
                    "def check() -> bool:\n"
                    "    return Path('.').exists() and json.loads('true')\n"
                ),
                test_src=(
                    "from __future__ import annotations\n"
                    "import unittest\n"
                    "import indep_checker\n"
                    "assert indep_checker.check()\n"
                ),
            )
            self.assertEqual(check_checker_boundary(checker_dir), [])

    def test_missing_dir_and_required_files_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / "does-not-exist"
            errs = check_checker_boundary(missing_dir)
            self.assertTrue(errs)

            empty_dir = Path(tmp) / "empty-checker"
            empty_dir.mkdir()
            errs_empty = check_checker_boundary(empty_dir)
            self.assertEqual(len(errs_empty), 2)
            joined = "\n".join(errs_empty)
            self.assertIn("indep_checker.py", joined)
            self.assertIn("test_counterexamples.py", joined)

    def test_forbidden_and_third_party_imports_rejected(self) -> None:
        cases = [
            (
                "import xxn_lite_loop in indep_checker",
                "import xxn_lite_loop\n",
                "import indep_checker\n",
                "xxn_lite_loop",
            ),
            (
                "from xxn_lite_loop.engine import fold_issue in test_counterexamples",
                "import json\n",
                "from xxn_lite_loop.engine import fold_issue\n",
                "xxn_lite_loop",
            ),
            (
                "import engine in indep_checker",
                "import engine\n",
                "import indep_checker\n",
                "engine",
            ),
            (
                "from schema import ValidationError in test_counterexamples",
                "import json\n",
                "from schema import ValidationError\n",
                "schema",
            ),
            (
                "third-party package in indep_checker",
                "import requests\n",
                "import indep_checker\n",
                "requests",
            ),
            (
                "third-party package in test_counterexamples",
                "import json\n",
                "from yaml import safe_load\n",
                "yaml",
            ),
            (
                "relative import in indep_checker",
                "from . import helper\n",
                "import indep_checker\n",
                "相对导入",
            ),
        ]
        for label, indep_src, test_src, expected_token in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    checker_dir = Path(tmp) / "checker"
                    checker_dir.mkdir()
                    self._write_checker_pair(checker_dir, indep_src=indep_src, test_src=test_src)
                    errs = check_checker_boundary(checker_dir)
                    self.assertTrue(errs, f"expected boundary error for {label}")
                    self.assertIn(expected_token, "\n".join(errs))


class TestExhaustiveBoundaryAndRunnerList(unittest.TestCase):
    def test_real_explore_script_passes_boundary_check(self) -> None:
        self.assertEqual(check_exhaustive_boundary(EXHAUSTIVE_SCRIPT), [])

    def test_valid_exhaustive_imports_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "explore.py"
            script.write_text(
                (
                    "from __future__ import annotations\n"
                    "import json\n"
                    "from pathlib import Path\n"
                    "from gate.checker.indep_checker import check_after_next\n"
                    "from xxn_lite_loop.store import FakeForge\n"
                    "from xxn_lite_loop import store\n"
                    "import xxn_lite_loop.store\n"
                ),
                encoding="utf-8",
            )
            self.assertEqual(check_exhaustive_boundary(script), [])

    def test_missing_exhaustive_script_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            errs = check_exhaustive_boundary(Path(tmp) / "missing_explore.py")
            self.assertTrue(errs)

    def test_forbidden_exhaustive_imports_rejected(self) -> None:
        cases = [
            ("import xxn_lite_loop.engine", "import xxn_lite_loop.engine\n", "xxn_lite_loop.engine"),
            ("from xxn_lite_loop.engine import fold_issue", "from xxn_lite_loop.engine import fold_issue\n", "xxn_lite_loop.engine"),
            ("from xxn_lite_loop.loop import main", "from xxn_lite_loop.loop import main\n", "xxn_lite_loop.loop"),
            ("from xxn_lite_loop.schema import ValidationError", "from xxn_lite_loop.schema import ValidationError\n", "xxn_lite_loop.schema"),
            ("import xxn_lite_loop", "import xxn_lite_loop\n", "xxn_lite_loop"),
            ("from xxn_lite_loop import engine", "from xxn_lite_loop import engine\n", "engine"),
            ("bare import engine", "import engine\n", "engine"),
            ("import gate", "import gate\n", "gate"),
            ("import gate.scenarios.run_scenarios", "import gate.scenarios.run_scenarios\n", "gate.scenarios.run_scenarios"),
            ("from gate.scenarios import run_scenarios", "from gate.scenarios import run_scenarios\n", "gate.scenarios"),
            ("from gate import scenarios", "from gate import scenarios\n", "scenarios"),
            ("from gate import run", "from gate import run\n", "run"),
            ("third-party package", "import requests\n", "requests"),
            ("relative import", "from . import helper\n", "相对导入"),
        ]
        for label, src, expected_token in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    script = Path(tmp) / "explore.py"
                    script.write_text(src, encoding="utf-8")
                    errs = check_exhaustive_boundary(script)
                    self.assertTrue(errs, f"expected boundary error for {label}")
                    self.assertIn(expected_token, "\n".join(errs))

    def test_gate_run_list_shows_profiles_and_lanes(self) -> None:
        res = subprocess.run(
            [sys.executable, str(REPO_ROOT / "gate" / "run.py"), "--list"],
            cwd=str(REPO_ROOT),
            env={
                **os.environ,
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("fast     -> boundary, unit, checker, core-scenarios", res.stdout)
        self.assertIn("local    -> boundary, unit, checker, scenarios", res.stdout)
        self.assertIn("full     -> boundary, unit, checker, scenarios, exhaustive", res.stdout)
        for lane in ("boundary", "unit", "checker", "core-scenarios", "noncore-scenarios", "scenarios", "exhaustive"):
            self.assertIn(f"  {lane}", res.stdout)

    def test_gate_run_repeatable_lane_order_dedup_and_mutual_exclusion(self) -> None:
        from gate import run as gate_run

        called: list[tuple[str, int]] = []

        def _fake_run_lane(
            lane: str,
            *,
            exhaustive_seconds: int = gate_run.EXHAUSTIVE_DEFAULT_SECONDS,
            exhaustive_jobs: int | None = None,
        ):
            called.append((lane, exhaustive_seconds))
            return gate_run.LaneResult(lane=lane, passed=True, elapsed_s=0.01, detail="ok")

        with mock.patch.object(gate_run, "_run_lane", side_effect=_fake_run_lane):
            rc = gate_run.main(["--lane", "boundary", "--lane", "checker", "--lane", "boundary"])
        self.assertEqual(rc, 0)
        self.assertEqual([lane for lane, _ in called], ["boundary", "checker"])

        import io
        from contextlib import redirect_stderr

        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            gate_run.main(["fast", "--lane", "boundary"])
        self.assertEqual(ctx.exception.code, 2)

    @staticmethod
    def _extract_job_blocks(ci_text: str) -> dict[str, str]:
        jobs_idx = ci_text.find("\njobs:\n")
        if jobs_idx == -1:
            raise AssertionError("missing top-level jobs: block in .github/workflows/ci.yml")
        body = ci_text[jobs_idx + len("\njobs:\n") :]
        lines = body.splitlines(keepends=True)
        starts: list[tuple[str, int]] = []
        offset = 0
        for line in lines:
            if line.startswith("  ") and not line.startswith("   ") and line.rstrip().endswith(":"):
                starts.append((line.strip()[:-1], offset))
            offset += len(line)
        blocks: dict[str, str] = {}
        for idx, (key, start_off) in enumerate(starts):
            end_off = starts[idx + 1][1] if idx + 1 < len(starts) else len(body)
            header_end = body.find("\n", start_off) + 1
            blocks[key] = body[header_end:end_off]
        return blocks

    @staticmethod
    def _extract_step_run(job_block: str, step_name: str) -> str:
        step_marker = f"      - name: {step_name}\n"
        step_idx = job_block.find(step_marker)
        if step_idx == -1:
            raise AssertionError(f"missing step {step_name!r}")
        run_marker = "\n        run: |\n"
        run_idx = job_block.find(run_marker, step_idx)
        if run_idx == -1:
            raise AssertionError(f"missing multiline run block for step {step_name!r}")
        rest = job_block[run_idx + len(run_marker) :]
        collected: list[str] = []
        for line in rest.splitlines(keepends=True):
            if line.strip() == "" or line.startswith("          "):
                collected.append(line)
            else:
                break
        return textwrap.dedent("".join(collected))

    def test_ci_workflow_runs_once_on_pr_with_path_gated_full_gate(self) -> None:
        ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
        ci_text = ci_path.read_text(encoding="utf-8")
        jobs = self._extract_job_blocks(ci_text)

        # Top-level triggers and workflow-level concurrency only (never job-level concurrency)
        self.assertNotIn("push:", ci_text)
        self.assertIn("pull_request:", ci_text)
        self.assertIn("workflow_dispatch:", ci_text)
        self.assertEqual(ci_text.count("\nconcurrency:\n"), 1)
        self.assertIn("cancel-in-progress: ${{ github.event_name == 'pull_request' }}", ci_text)
        for job_key, block in jobs.items():
            self.assertNotIn("\n    concurrency:", block, f"job {job_key} must not use job-level concurrency")
            self.assertIsNone(
                re.search(r"^\s+if:\s*!", block, re.MULTILINE),
                f"job {job_key} has bare YAML !tag expression in if:",
            )

        # Full YAML 1.2 parse check via Ruby Psych when available on POSIX
        if os.name != "nt" and shutil.which("ruby"):
            yaml_proc = subprocess.run(
                ["ruby", "-ryaml", "-e", "YAML.load_file(ARGV[0])", str(ci_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(yaml_proc.returncode, 0, f"YAML parse failed: {yaml_proc.stderr}")

        expected_job_keys = [
            "changes",
            "fast-gate-macos",
            "fast-gate-windows",
            "fast-gate-ubuntu",
            "wheel-cleanroom",
            "wheel-cleanroom-windows",
            "full-gate-scenarios",
            "full-gate-exhaustive",
            "ci-result",
        ]
        self.assertEqual(list(jobs.keys()), expected_job_keys)
        self.assertNotIn("full-gate-scenarios-macos", jobs)

        # Single macOS job guard: exactly 1 macos-latest runner in the entire workflow, gated to tier=full
        macos_jobs = [key for key, block in jobs.items() if "macos-latest" in block]
        self.assertEqual(macos_jobs, ["fast-gate-macos"])
        self.assertEqual(ci_text.count("runs-on: macos-latest"), 1)

        # changes job: path classification and trusted base verify-policy
        changes_block = jobs["changes"]
        self.assertIn("fetch-depth: 0", changes_block)
        self.assertIn("python3 gate/run.py --lane boundary --base-sha HEAD^1 --head-sha HEAD", changes_block)
        self.assertIn("tier: ${{ steps.detect.outputs.tier }}", changes_block)
        self.assertIn("engine: ${{ steps.detect.outputs.engine }}", changes_block)
        self.assertIn("packaging: ${{ steps.detect.outputs.packaging }}", changes_block)
        self.assertIn("GITHUB_EVENT_NAME: ${{ github.event_name }}", changes_block)
        self.assertIn("GITHUB_BASE_REF: ${{ github.base_ref }}", changes_block)
        self.assertIn("git -c core.quotepath=false diff --no-renames --name-only HEAD^1 HEAD", changes_block)
        self.assertIn("gate/unit_runner\\.py$", changes_block)
        self.assertIn("gate/cli_worker\\.py$", changes_block)
        self.assertIn("gate/health_gate\\.py$", changes_block)
        self.assertIn("\\.github/workflows/ci\\.yml$", changes_block)
        self.assertIn("\\.gitignore$", changes_block)
        self.assertIn("\\.gitattributes$", changes_block)
        self.assertIn('git show "${BASE_SHA}:gate/health_gate.py"', changes_block)
        self.assertIn("verify-policy", changes_block)

        detect_script = self._extract_step_run(changes_block, "Detect tier and changed paths")
        self.assertNotIn("${{", detect_script, "detect bash script must read inputs via env, not template interpolation")
        self.assertIn("set -euo pipefail", detect_script)
        verify_script = self._extract_step_run(changes_block, "Verify health-check policy (trusted base)")
        self.assertNotIn("${{", verify_script, "verify-policy bash script must read inputs via env, not template interpolation")

        self.assertIn("desktop: ${{ steps.detect.outputs.desktop }}", changes_block)
        for platform in ("macos", "windows", "ubuntu"):
            job = jobs["fast-gate-" + platform]
            self.assertIn("desktop: ${{ steps.desktop.outputs.verified }}", job)
            self.assertIn("id: desktop\n        if: needs.changes.outputs.desktop == 'true'\n"
                          "        uses: ./desktop/ci", job)
            self.assertIn("DESKTOP_" + platform.upper() + ": ${{ needs.fast-gate-" + platform
                          + ".outputs.desktop }}", jobs["ci-result"])

        # Fast Gate jobs: preserved health_gate.py names + top-level Run fast gate step;
        # macOS runs Fast Gate -> POSIX Wheel Cleanroom -> noncore-scenarios (engine=true) in one job
        fast_macos = jobs["fast-gate-macos"]
        self.assertIn("name: Fast Gate (macos-latest)", fast_macos)
        self.assertIn("needs: [changes]", fast_macos)
        self.assertIn("if: needs.changes.outputs.tier == 'full'", fast_macos)
        self.assertIn("runs-on: macos-latest", fast_macos)
        self.assertIn("timeout-minutes: 45", fast_macos)
        self.assertEqual(fast_macos.count("      - name: Run fast gate\n"), 1)
        self.assertIn("      - name: Run fast gate\n        run: uv run --locked python gate/run.py fast", fast_macos)
        self.assertIn(
            '      - name: Build 4.4.0 wheel\n        run: uv build --wheel --out-dir "${{ runner.temp }}/dist-wheel"',
            fast_macos,
        )
        self.assertIn("      - name: Stage cleanroom bundle outside source tree (POSIX)\n", fast_macos)
        self.assertIn(
            "      - name: Cold-install and verify outside source tree without system python3 (POSIX)\n",
            fast_macos,
        )
        self.assertIn(
            "      - name: Run non-core scenarios gate\n"
            "        if: needs.changes.outputs.engine == 'true'\n"
            "        run: uv run --locked python gate/run.py --lane noncore-scenarios",
            fast_macos,
        )
        macos_step_order = [
            fast_macos.index("      - name: Run fast gate\n"),
            fast_macos.index("      - name: Build 4.4.0 wheel\n"),
            fast_macos.index("      - name: Stage cleanroom bundle outside source tree (POSIX)\n"),
            fast_macos.index("      - name: Cold-install and verify outside source tree without system python3 (POSIX)\n"),
            fast_macos.index("      - name: Run non-core scenarios gate\n"),
        ]
        self.assertEqual(macos_step_order, sorted(macos_step_order))

        fast_windows = jobs["fast-gate-windows"]
        self.assertIn("name: Fast Gate (windows-latest)", fast_windows)
        self.assertIn("needs: [changes]", fast_windows)
        self.assertNotIn("\n    if:", fast_windows)
        self.assertIn("runs-on: windows-latest", fast_windows)
        self.assertIn("timeout-minutes: 20", fast_windows)
        self.assertIn("      - name: Run fast gate\n        run: uv run --locked python gate/run.py fast", fast_windows)

        fast_ubuntu = jobs["fast-gate-ubuntu"]
        self.assertIn("name: Fast Gate (ubuntu-latest)", fast_ubuntu)
        self.assertIn("needs: [changes]", fast_ubuntu)
        self.assertIn("if: needs.changes.outputs.tier == 'loop'", fast_ubuntu)
        self.assertIn("runs-on: ubuntu-latest", fast_ubuntu)
        self.assertIn("timeout-minutes: 15", fast_ubuntu)
        self.assertIn("      - name: Run fast gate\n        run: uv run --locked python gate/run.py fast", fast_ubuntu)

        # Wheel cleanroom: Ubuntu-only for tier=loop && packaging=true; macOS cleanroom runs inside fast-gate-macos
        wheel_ubuntu = jobs["wheel-cleanroom"]
        self.assertIn("name: Wheel Cleanroom Cold Install (ubuntu-latest)", wheel_ubuntu)
        self.assertIn("needs: [changes]", wheel_ubuntu)
        self.assertIn("if: needs.changes.outputs.tier == 'loop' && needs.changes.outputs.packaging == 'true'", wheel_ubuntu)
        self.assertIn("runs-on: ubuntu-latest", wheel_ubuntu)
        self.assertIn("timeout-minutes: 15", wheel_ubuntu)
        self.assertNotIn("macos-latest", wheel_ubuntu)
        self.assertNotIn("matrix:", wheel_ubuntu)

        # Keep POSIX wheel cleanroom scripts identical between fast-gate-macos and wheel-cleanroom
        for cleanroom_step in (
            "Stage cleanroom bundle outside source tree (POSIX)",
            "Cold-install and verify outside source tree without system python3 (POSIX)",
        ):
            self.assertEqual(
                self._extract_step_run(fast_macos, cleanroom_step),
                self._extract_step_run(wheel_ubuntu, cleanroom_step),
                f"POSIX cleanroom step drifted between fast-gate-macos and wheel-cleanroom: {cleanroom_step}",
            )

        wheel_windows = jobs["wheel-cleanroom-windows"]
        self.assertIn("name: Wheel Cleanroom Cold Install (windows-latest)", wheel_windows)
        self.assertIn("needs: [changes]", wheel_windows)
        self.assertIn("if: needs.changes.outputs.tier == 'full'", wheel_windows)
        self.assertIn("runs-on: windows-latest", wheel_windows)
        self.assertIn("timeout-minutes: 15", wheel_windows)

        # Scenarios & Exhaustive: Windows (tier=full) / Ubuntu (tier=loop) parallel; macOS runs inside fast-gate-macos
        scenarios_other = jobs["full-gate-scenarios"]
        self.assertIn("name: Full Gate - Scenarios (${{ matrix.os }})", scenarios_other)
        self.assertIn("needs: [changes]", scenarios_other)
        self.assertIn("if: needs.changes.outputs.engine == 'true'", scenarios_other)
        self.assertIn(
            'os: ${{ fromJson(needs.changes.outputs.tier == \'full\' && \'["windows-latest"]\' || \'["ubuntu-latest"]\') }}',
            scenarios_other,
        )
        self.assertIn("timeout-minutes: 45", scenarios_other)
        self.assertIn("uv run --locked python gate/run.py --lane noncore-scenarios", scenarios_other)

        exhaustive_block = jobs["full-gate-exhaustive"]
        self.assertIn("name: Full Gate - Exhaustive (ubuntu-latest)", exhaustive_block)
        self.assertIn("needs: [changes]", exhaustive_block)
        self.assertIn("if: needs.changes.outputs.tier == 'full' && needs.changes.outputs.engine == 'true'", exhaustive_block)
        self.assertIn("timeout-minutes: 90", exhaustive_block)
        self.assertIn('LOOP_EXHAUSTIVE_SECONDS: "4200"', exhaustive_block)
        self.assertIn("uv run --locked python gate/run.py --lane exhaustive", exhaustive_block)

        # CI Result aggregator: all 8 upstream jobs, no inline ${{ }} in bash
        result_block = jobs["ci-result"]
        self.assertIn("name: CI Result", result_block)
        self.assertIn("if: always()", result_block)
        self.assertIn(
            "needs: [changes, fast-gate-macos, fast-gate-windows, fast-gate-ubuntu, wheel-cleanroom, wheel-cleanroom-windows, full-gate-scenarios, full-gate-exhaustive]",
            result_block,
        )
        self.assertNotIn("SCENARIOS_MACOS", result_block)
        result_script = self._extract_step_run(
            result_block, "Verify fail-closed tier truth table across all upstream jobs"
        )
        self.assertNotIn("${{", result_script, "ci-result bash script must read inputs via env, not template interpolation")
        self.assertIn("set -euo pipefail", result_script)

        # Extract actual job names from ci.yml and verify global uniqueness in both full and loop tiers
        job_names: dict[str, str] = {}
        for job_key, block in jobs.items():
            m = re.search(r"^    name:\s*(.+?)\s*$", block, re.MULTILINE)
            self.assertIsNotNone(m, f"missing name: on job {job_key}")
            assert m is not None
            job_names[job_key] = m.group(1)
        for tier in ("full", "loop"):
            matrix_os_map = {
                "full-gate-scenarios": "windows-latest" if tier == "full" else "ubuntu-latest",
            }
            rendered_names = [
                name.replace("${{ matrix.os }}", matrix_os_map.get(key, ""))
                for key, name in job_names.items()
            ]
            self.assertEqual(len(rendered_names), len(set(rendered_names)), f"duplicate job name in tier={tier}: {rendered_names}")

    def test_te9_packaging_covers_installer_dependencies_and_asset_locators(self):
        jobs = self._extract_job_blocks((REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
        script = self._extract_step_run(jobs["changes"], "Detect tier and changed paths")
        _, packaging, _ = re.findall(r"grep -Eq '([^']+)'", script)
        package = REPO_ROOT / "src/xxn_lite_loop"
        required = {"installer.py", "__init__.py"}
        for path in package.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and node.id == "__file__":
                    required.add(path.relative_to(package).as_posix())
                if path.name == "installer.py" and isinstance(node, ast.ImportFrom) and node.level == 1:
                    if node.module:
                        required.add(node.module.replace(".", "/") + ".py")
                    else:
                        required.update(a.name + ".py" for a in node.names if (package / (a.name + ".py")).is_file())
        missing = sorted(name for name in required if not re.search(packaging, "src/xxn_lite_loop/" + name))
        self.assertEqual(missing, [])

    def test_desktop_required_step_outcomes(self) -> None:
        action = (REPO_ROOT / "desktop/ci/action.yml").read_text(encoding="utf-8")
        required = ("isolation", "node", "pnpm", "install", "build", "test", "native")
        self.assertIn("id: native\n      if: runner.os == 'Windows'", action)
        self.assertIn("python test/windows.py", action)
        self.assertIn("value: ${{ steps.verify.outputs.result }}", action)
        self.assertIn("id: verify\n      if: always()", action)
        self.assertIn("pnpm install --frozen-lockfile", action)
        for step in required:
            self.assertIn(f"id: {step}\n", action)
            self.assertIn(step.upper() + ": ${{ steps." + step + ".outcome }}", action)
        if os.name == "nt":
            return
        script = textwrap.dedent(action.split("      run: |\n")[-1])
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "verified"
            env = {s.upper(): "success" for s in required}
            env["GITHUB_OUTPUT"] = str(output)
            env.update(RUNNER_OS="Linux", NATIVE="skipped")
            subprocess.run(["bash", "-c", script], env=env, check=True)
            self.assertEqual(output.read_text().strip(), "result=success")
            output.unlink()
            env.update(RUNNER_OS="Windows", NATIVE="success")
            subprocess.run(["bash", "-c", script], env=env, check=True)
            self.assertEqual(output.read_text().strip(), "result=success")
            output.unlink()
            for step in required:
                for value in ("skipped", "failure", "cancelled", ""):
                    with self.subTest(step=step, value=value):
                        proc = subprocess.run(["bash", "-c", script], env={**env, step.upper(): value},
                                              capture_output=True, text=True)
                        self.assertNotEqual(proc.returncode, 0)
                        self.assertIn(step, proc.stderr.lower())
                        self.assertFalse(output.exists())

    def test_ci_detect_path_classification_and_truth_table_behavior(self) -> None:
        ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        jobs = self._extract_job_blocks(ci_text)
        detect_script = self._extract_step_run(jobs["changes"], "Detect tier and changed paths")
        result_script = self._extract_step_run(
            jobs["ci-result"], "Verify fail-closed tier truth table across all upstream jobs"
        )

        # Extract the exact regex patterns from ci.yml so this test verifies the workflow's real rules on all OSes
        grep_patterns = re.findall(r"grep -Eq '([^']+)'", detect_script)
        self.assertEqual(len(grep_patterns), 3)
        engine_re = re.compile(grep_patterns[0])
        packaging_re = re.compile(grep_patterns[1])

        def _classify(paths: list[str]) -> tuple[bool, bool]:
            eng_paths = [p for p in paths if p != "src/xxn_lite_loop/__init__.py"]
            return (
                any(engine_re.search(p) for p in eng_paths),
                any(packaging_re.search(p) for p in paths),
            )

        self.assertEqual(_classify(["AGENTS.md"]), (False, False))
        self.assertEqual(_classify(["gate/tests/test_scaffold_and_boundary.py"]), (False, False))
        self.assertEqual(_classify(["src/xxn_lite_loop/__init__.py"]), (False, True))
        self.assertEqual(_classify(["src/xxn_lite_loop/cli.py"]), (True, False))
        self.assertEqual(_classify(["gate/cli_worker.py"]), (True, False))
        self.assertEqual(_classify(["gate/unit_runner.py"]), (True, False))
        self.assertEqual(_classify(["gate/health_gate.py"]), (True, False))
        self.assertEqual(_classify([".gitignore"]), (False, True))
        self.assertEqual(_classify([".gitattributes"]), (False, True))
        self.assertEqual(_classify(["README.md"]), (False, True))
        self.assertEqual(_classify(["install.sh"]), (False, True))
        self.assertEqual(_classify(["pyproject.toml"]), (False, True))
        self.assertEqual(_classify(["gate/tests/fixtures/legacy_loop_help_v3_0_0_SKILL.md"]), (False, True))
        self.assertEqual(_classify(["src/xxn_lite_loop/installer.py"]), (True, True))
        self.assertEqual(_classify(["src/xxn_lite_loop/skills/xxn-lite-loop-help/SKILL.md"]), (True, True))
        self.assertEqual(_classify([".github/workflows/ci.yml"]), (True, True))

        desktop_re = re.compile(grep_patterns[2])
        for path in ("desktop/pnpm-lock.yaml", "desktop/runtime.js", "desktop/ci/action.yml",
                     "src/xxn_lite_loop/schemas/status.v1.schema.json", "src/xxn_lite_loop/cli.py",
                     "src/xxn_lite_loop/role_table.py", "src/xxn_lite_loop/engine.py",
                     "src/xxn_lite_loop/desktop/protocol.py", "pyproject.toml", ".github/workflows/ci.yml",
                     "gate/probes/desktop_isolation.py", "gate/tests/test_scaffold_and_boundary.py"):
            self.assertRegex(path, desktop_re)
        for path in ("docs/try-it.md", "src/xxn_lite_loop/methods/common.md", "gate/run.py"):
            self.assertNotRegex(path, desktop_re)

        if os.name == "nt":
            return
        bash_exe = shutil.which("bash")
        self.assertIsNotNone(bash_exe, "bash must be available on POSIX")
        assert bash_exe is not None

        # Execute the real detect script against a temp git repo (including --no-renames rename-out-of-src test)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            git_env = os.environ.copy()
            git_env.update(
                {
                    "GIT_AUTHOR_NAME": "Tester",
                    "GIT_AUTHOR_EMAIL": "tester@example.com",
                    "GIT_COMMITTER_NAME": "Tester",
                    "GIT_COMMITTER_EMAIL": "tester@example.com",
                }
            )
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, env=git_env, check=True, capture_output=True)
            (repo / "src" / "xxn_lite_loop").mkdir(parents=True)
            (repo / "src" / "xxn_lite_loop" / "mod.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "AGENTS.md").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, env=git_env, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "base"], cwd=repo, env=git_env, check=True, capture_output=True)

            # Rename a file out of src/ into docs/: --no-renames must still surface src/xxn_lite_loop/mod.py
            (repo / "docs").mkdir()
            subprocess.run(
                ["git", "mv", "src/xxn_lite_loop/mod.py", "docs/mod.py"],
                cwd=repo,
                env=git_env,
                check=True,
                capture_output=True,
            )
            subprocess.run(["git", "commit", "-m", "rename out of src"], cwd=repo, env=git_env, check=True, capture_output=True)

            def _run_detect(event_name: str, base_ref: str) -> dict[str, str]:
                out_file = Path(tmp) / "github_output.txt"
                out_file.write_text("", encoding="utf-8")
                env = os.environ.copy()
                env.update(
                    {
                        "GITHUB_EVENT_NAME": event_name,
                        "GITHUB_BASE_REF": base_ref,
                        "GITHUB_OUTPUT": str(out_file),
                    }
                )
                proc = subprocess.run(
                    [bash_exe, "-c", detect_script],
                    cwd=repo,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"detect script failed: {proc.stderr}")
                parsed: dict[str, str] = {}
                for line in out_file.read_text(encoding="utf-8").splitlines():
                    k, v = line.split("=", 1)
                    parsed[k] = v
                return parsed

            self.assertEqual(
                _run_detect("pull_request", "loop/xxn971205+xxn-lite-loop-202-main"),
                {"tier": "loop", "engine": "true", "packaging": "false", "desktop": "true"},
            )
            self.assertEqual(
                _run_detect("pull_request", "main"),
                {"tier": "full", "engine": "true", "packaging": "false", "desktop": "true"},
            )
            # Fail-closed on empty base_ref or workflow_dispatch
            self.assertEqual(
                _run_detect("pull_request", ""),
                {"tier": "full", "engine": "true", "packaging": "false", "desktop": "true"},
            )
            self.assertEqual(
                _run_detect("workflow_dispatch", ""),
                {"tier": "full", "engine": "true", "packaging": "true", "desktop": "true"},
            )
            # Shell metacharacters in base_ref must not execute
            marker_file = Path(tmp) / "pwned"
            self.assertEqual(
                _run_detect("pull_request", f"loop/$(touch {marker_file})"),
                {"tier": "loop", "engine": "true", "packaging": "false", "desktop": "true"},
            )
            self.assertFalse(marker_file.exists())

            # Commit touching only .gitignore -> engine=false, packaging=true
            (repo / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
            subprocess.run(["git", "add", ".gitignore"], cwd=repo, env=git_env, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "gitignore"], cwd=repo, env=git_env, check=True, capture_output=True)
            self.assertEqual(
                _run_detect("pull_request", "loop/202-main"),
                {"tier": "loop", "engine": "false", "packaging": "true", "desktop": "false"},
            )

            for name, expected in (("desktop/build.mjs", "true"), ("docs/note.md", "false")):
                path = repo / name
                path.parent.mkdir(exist_ok=True)
                path.write_text("test", encoding="utf-8")
                subprocess.run(["git", "add", name], cwd=repo, env=git_env, check=True, capture_output=True)
                subprocess.run(["git", "commit", "-m", name], cwd=repo, env=git_env, check=True, capture_output=True)
                self.assertEqual(_run_detect("pull_request", "loop/373-main"),
                                 {"tier": "loop", "engine": "false", "packaging": "false", "desktop": expected})

        def _run_ci_result(overrides: dict[str, str]) -> subprocess.CompletedProcess[str]:
            env = {
                "PATH": os.environ.get("PATH", ""),
                "GITHUB_EVENT_NAME": "pull_request",
                "GITHUB_BASE_REF": "main",
                "CHANGES_RESULT": "success",
                "DESKTOP": "false",
                "DESKTOP_MACOS": "",
                "DESKTOP_WINDOWS": "",
                "DESKTOP_UBUNTU": "",
                "TIER": "full",
                "ENGINE": "true",
                "PACKAGING": "true",
                "FAST_MACOS": "success",
                "FAST_WINDOWS": "success",
                "FAST_UBUNTU": "skipped",
                "WHEEL_UBUNTU": "skipped",
                "WHEEL_WINDOWS": "success",
                "SCENARIOS_OTHER": "success",
                "EXHAUSTIVE": "success",
            }
            env.update(overrides)
            return subprocess.run(
                [bash_exe, "-c", result_script],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )

        # All 4 valid tier=full green combinations (pull_request -> main and workflow_dispatch)
        for engine in ("true", "false"):
            for packaging in ("true", "false"):
                eng_res = "success" if engine == "true" else "skipped"
                proc = _run_ci_result(
                    {
                        "GITHUB_EVENT_NAME": "pull_request",
                        "GITHUB_BASE_REF": "main",
                        "TIER": "full",
                        "ENGINE": engine,
                        "PACKAGING": packaging,
                        "WHEEL_UBUNTU": "skipped",
                        "SCENARIOS_OTHER": eng_res,
                        "EXHAUSTIVE": eng_res,
                    }
                )
                self.assertEqual(proc.returncode, 0, f"full green failed ({engine},{packaging}): {proc.stderr}")

        proc_wd = _run_ci_result({"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_BASE_REF": ""})
        self.assertEqual(proc_wd.returncode, 0, proc_wd.stderr)

        # All 4 valid tier=loop green combinations
        for engine in ("true", "false"):
            for packaging in ("true", "false"):
                proc = _run_ci_result(
                    {
                        "GITHUB_EVENT_NAME": "pull_request",
                        "GITHUB_BASE_REF": "loop/xxn971205+xxn-lite-loop-211-main",
                        "TIER": "loop",
                        "ENGINE": engine,
                        "PACKAGING": packaging,
                        "FAST_MACOS": "skipped",
                        "FAST_WINDOWS": "success",
                        "FAST_UBUNTU": "success",
                        "WHEEL_UBUNTU": "success" if packaging == "true" else "skipped",
                        "WHEEL_WINDOWS": "skipped",
                        "SCENARIOS_OTHER": "success" if engine == "true" else "skipped",
                        "EXHAUSTIVE": "skipped",
                    }
                )
                self.assertEqual(proc.returncode, 0, f"loop green failed ({engine},{packaging}): {proc.stderr}")

        for tier, posix in (("full", "DESKTOP_MACOS"), ("loop", "DESKTOP_UBUNTU")):
            green = {"DESKTOP": "true", "DESKTOP_WINDOWS": "success", posix: "success"}
            if tier == "loop":
                green.update(TIER="loop", GITHUB_BASE_REF="loop/373", FAST_MACOS="skipped",
                             FAST_UBUNTU="success", WHEEL_UBUNTU="success", WHEEL_WINDOWS="skipped",
                             EXHAUSTIVE="skipped")
            proc = _run_ci_result(green)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            desktop_only = {**green, "ENGINE": "false", "PACKAGING": "false", "SCENARIOS_OTHER": "skipped",
                            "EXHAUSTIVE": "skipped", "WHEEL_UBUNTU": "skipped"}
            proc = _run_ci_result(desktop_only)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            for platform in ("DESKTOP_WINDOWS", posix):
                for outcome in ("", "skipped", "failure", "cancelled"):
                    proc = _run_ci_result({**green, platform: outcome})
                    self.assertNotEqual(proc.returncode, 0, (platform, outcome))
                    self.assertIn("desktop", proc.stderr)

        # Negative fail-closed cases: must all exit non-zero
        negative_cases = [
            {"CHANGES_RESULT": "failure"},
            {"TIER": ""},
            {"TIER": "loop", "GITHUB_BASE_REF": "main"},
            {"TIER": "loop", "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_BASE_REF": ""},
            {"TIER": "loop", "GITHUB_BASE_REF": ""},
            {"ENGINE": ""},
            {"DESKTOP": ""},
            {"DESKTOP": "invalid"},
            {"DESKTOP_WINDOWS": "success"},
            {"PACKAGING": "invalid"},
            {"FAST_MACOS": "skipped"},
            {"FAST_MACOS": "failure"},
            {"FAST_WINDOWS": "cancelled"},
            {"FAST_UBUNTU": "success"},
            {"WHEEL_UBUNTU": "success"},
            {"WHEEL_UBUNTU": "failure"},
            {"WHEEL_WINDOWS": "skipped"},
            {"SCENARIOS_OTHER": "cancelled"},
            {"EXHAUSTIVE": "skipped"},
            {
                "GITHUB_BASE_REF": "loop/211-main",
                "TIER": "loop",
                "ENGINE": "false",
                "PACKAGING": "true",
                "FAST_MACOS": "skipped",
                "FAST_WINDOWS": "success",
                "FAST_UBUNTU": "success",
                "WHEEL_UBUNTU": "skipped",  # packaging=true but wheel skipped -> must fail
                "WHEEL_WINDOWS": "skipped",
                "SCENARIOS_OTHER": "skipped",
                "EXHAUSTIVE": "skipped",
            },
            {
                "GITHUB_BASE_REF": "loop/211-main",
                "TIER": "loop",
                "ENGINE": "false",
                "PACKAGING": "false",
                "FAST_MACOS": "skipped",
                "FAST_WINDOWS": "success",
                "FAST_UBUNTU": "success",
                "WHEEL_UBUNTU": "success",  # packaging=false but wheel ran -> must fail
                "WHEEL_WINDOWS": "skipped",
                "SCENARIOS_OTHER": "skipped",
                "EXHAUSTIVE": "skipped",
            },
            {
                "GITHUB_BASE_REF": "loop/211-main",
                "TIER": "loop",
                "ENGINE": "true",
                "PACKAGING": "false",
                "FAST_MACOS": "success",  # macOS ran on loop tier -> must fail
                "FAST_WINDOWS": "success",
                "FAST_UBUNTU": "success",
                "WHEEL_UBUNTU": "skipped",
                "WHEEL_WINDOWS": "skipped",
                "SCENARIOS_OTHER": "success",
                "EXHAUSTIVE": "skipped",
            },
        ]
        for bad in negative_cases:
            proc = _run_ci_result(bad)
            self.assertNotEqual(proc.returncode, 0, f"expected failure for {bad}, got rc=0")


if __name__ == "__main__":
    unittest.main()
