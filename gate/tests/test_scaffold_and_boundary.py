"""Unit tests for PR 1 scaffold, CLI entrypoints, cross-platform paths, guard, and checker boundary."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from gate.run import (
    EXHAUSTIVE_SCRIPT,
    REPO_ROOT,
    check_checker_boundary,
    check_exhaustive_boundary,
)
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

    def test_ci_workflow_runs_once_on_pr_with_path_gated_full_gate(self) -> None:
        ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")

        def _job_block(job_key: str) -> str:
            marker = f"\n  {job_key}:\n"
            start = ci_text.find(marker)
            self.assertNotEqual(start, -1, f"missing CI job {job_key}")
            rest = ci_text[start + len(marker) :]
            end = len(rest)
            for idx, line in enumerate(rest.splitlines(keepends=True)):
                if idx > 0 and line.startswith("  ") and not line.startswith("   ") and line.rstrip().endswith(":"):
                    end = sum(len(l) for l in rest.splitlines(keepends=True)[:idx])
                    break
            return rest[:end]

        changes_block = _job_block("changes")
        self.assertIn("fetch-depth: 0", changes_block)
        self.assertIn("gate/unit_runner\\.py$", changes_block)
        self.assertIn("gate/health_gate\\.py$", changes_block)
        self.assertIn("\\.github/workflows/ci\\.yml$", changes_block)
        self.assertIn('git show "${BASE_SHA}:gate/health_gate.py"', changes_block)
        self.assertIn("verify-policy", changes_block)

        fast_block = _job_block("fast-gate")
        self.assertNotIn("needs:", fast_block, "fast-gate must start concurrently without waiting on wheel-cleanroom")
        self.assertIn("timeout-minutes: 15", fast_block)
        self.assertIn("fail-fast: false", fast_block)
        self.assertIn("uv run --locked python gate/run.py fast", fast_block)

        scenarios_block = _job_block("full-gate-scenarios")
        self.assertIn("needs: [changes]", scenarios_block)
        self.assertNotIn("fast-gate", scenarios_block)
        self.assertIn("if: needs.changes.outputs.engine == 'true'", scenarios_block)
        self.assertIn("Full Gate - Scenarios (${{ matrix.os }})", scenarios_block)
        self.assertIn("timeout-minutes: 45", scenarios_block)
        self.assertIn("uv run --locked python gate/run.py --lane noncore-scenarios", scenarios_block)

        exhaustive_block = _job_block("full-gate-exhaustive")
        self.assertIn("needs: changes", exhaustive_block)
        self.assertIn("if: needs.changes.outputs.engine == 'true'", exhaustive_block)
        self.assertIn("Full Gate - Exhaustive (ubuntu-latest)", exhaustive_block)
        self.assertIn("timeout-minutes: 90", exhaustive_block)
        self.assertIn('LOOP_EXHAUSTIVE_SECONDS: "4200"', exhaustive_block)
        self.assertIn("uv run --locked python gate/run.py --lane exhaustive", exhaustive_block)

        result_block = _job_block("ci-result")
        self.assertIn("name: CI Result", result_block)
        self.assertIn("if: always()", result_block)
        self.assertIn(
            "needs: [changes, fast-gate, wheel-cleanroom, full-gate-scenarios, full-gate-exhaustive]",
            result_block,
        )
        self.assertIn('if [ "$r" != "success" ]; then', result_block)

        # CI runs once, on the PR: fast gate always, full gate only when engine paths change, one required result
        self.assertNotIn("push:", ci_text)
        self.assertIn("pull_request:", ci_text)
        self.assertIn("workflow_dispatch:", ci_text)
        self.assertIn("concurrency:", ci_text)
        self.assertIn("cancel-in-progress:", ci_text)
        self.assertEqual(ci_text.count("if: needs.changes.outputs.engine == 'true'"), 2)


if __name__ == "__main__":
    unittest.main()
