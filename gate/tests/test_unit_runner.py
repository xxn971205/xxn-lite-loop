"""Unit tests for the cross-platform parallel unit test runner (gate/unit_runner.py)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from gate import cli_worker, unit_runner

BENCHMARK_MODULES = ("test_control_plane_read_perf_and_retry", "test_hooks_fastpath_bench")


class TestUnitJobsAndBucketPlanning(unittest.TestCase):
    def test_te9_direct_unittest_isolates_inherited_home(self):
        if marker := os.environ.get("GATE_HOME_PROBE"):
            from xxn_lite_loop.paths import active_loop_home

            home = Path(os.environ["HOME"])
            self.assertEqual(home, Path(os.environ["USERPROFILE"]))
            target = Path(active_loop_home())
            target.mkdir(parents=True, exist_ok=True)
            (target / "probe").touch()
            self.assertEqual(Path(os.environ["XXN_LOOP_HOME"]), home / ".xxn-loop")
            self.assertEqual(target.resolve(), (home / ".xxn-loop").resolve())
            Path(marker).write_text(str(home), encoding="utf-8")
            return

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "marker"
            env = dict(os.environ, HOME=tmp, USERPROFILE=tmp, XXN_LOOP_HOME=str(root / "real"),
                       GATE_HOME_PROBE=str(marker))
            proc = subprocess.run(
                [sys.executable, "-m", "unittest", "gate/tests/test_unit_runner.py",
                 "-k", "test_te9_direct_unittest_isolates_inherited_home"],
                cwd=unit_runner.REPO_ROOT, env=env, capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(list(root.iterdir()), [marker])
            self.assertFalse(Path(marker.read_text(encoding="utf-8")).exists())

    def test_resolve_unit_jobs_precedence_and_defaults(self) -> None:
        self.assertEqual(unit_runner.resolve_unit_jobs(1, env={"LOOP_UNIT_JOBS": "4"}, cpu_count=16), 1)
        self.assertEqual(unit_runner.resolve_unit_jobs(4, env={"LOOP_UNIT_JOBS": "bad"}, cpu_count=1), 4)
        self.assertEqual(unit_runner.resolve_unit_jobs(None, env={"LOOP_UNIT_JOBS": " 3 "}, cpu_count=16), 3)
        self.assertEqual(unit_runner.resolve_unit_jobs(None, env={"LOOP_UNIT_JOBS": ""}, cpu_count=8), 8)
        self.assertEqual(unit_runner.resolve_unit_jobs(None, env={"LOOP_UNIT_JOBS": "   "}, cpu_count=2), 2)
        self.assertEqual(unit_runner.resolve_unit_jobs(None, env={}, cpu_count=1), 1)
        self.assertEqual(unit_runner.resolve_unit_jobs(None, env={}, cpu_count=3), 3)
        self.assertEqual(unit_runner.resolve_unit_jobs(None, env={}, cpu_count=16), 8)
        self.assertEqual(unit_runner.resolve_unit_jobs(None, env={}, cpu_count=0), 1)
        self.assertEqual(unit_runner.resolve_unit_jobs(None, env={}, cpu_count=None), min(8, max(1, os.cpu_count() or 1)))

        for key in ("CI", "GITHUB_ACTIONS"):
            for value in ("1", "True", " YES ", "on"):
                self.assertEqual(unit_runner.resolve_unit_jobs(env={key: value}, cpu_count=16), 4)
            self.assertEqual(unit_runner.resolve_unit_jobs(env={key: "false"}, cpu_count=16), 8)
            self.assertEqual(unit_runner.resolve_unit_jobs(env={key: "1", "LOOP_UNIT_JOBS": "8"}), 8)

    def test_platform_weights_cover_all_parallel_modules(self) -> None:
        serial = set(unit_runner.SERIAL_MODULES)
        modules = set(unit_runner.discover_test_modules())
        self.assertEqual(serial, set(BENCHMARK_MODULES))
        self.assertTrue(serial <= modules)
        for win in (True, False):
            with mock.patch("shutil.which", return_value=None):
                weights = unit_runner.default_module_weights(is_windows=win)
            self.assertEqual(set(weights), modules - serial)
            self.assertTrue(all(weight > 0 for weight in weights.values()))
            self.assertEqual(weights["test_hooks_powershell_e2e"] > weights["test_hooks_e2e"], win)

    def test_windows_conflict_loop_starts_in_first_wave(self) -> None:
        modules = set(unit_runner.discover_test_modules()) - set(unit_runner.SERIAL_MODULES)
        weights = unit_runner.default_module_weights(is_windows=True)
        plans = unit_runner.plan_buckets(sorted(modules), jobs=4, weights=weights, dynamic=True)
        self.assertIn("test_mainline_behind_conflict_loop", [p.modules[0] for p in plans])

        self.assertEqual(len(unit_runner.WINDOWS_MODULE_WEIGHT_OVERRIDES), 24)
        self.assertIn("test_req6_templates_and_design", unit_runner.WINDOWS_MODULE_WEIGHT_OVERRIDES)
        self.assertIn("test_mainline_merge", unit_runner.WINDOWS_MODULE_WEIGHT_OVERRIDES)
        self.assertEqual({p.modules[0] for p in plans}, {
            "test_mainline_behind_conflict_loop", "test_hooks_powershell_e2e",
            "test_init_and_config_template", "test_cli_worker",
        })

    def test_weight_drift_uses_parallel_shares_and_first_wave(self):
        drift = unit_runner.weight_drift_warnings
        weights = {"a": 80, "b": 15, "c": 5}
        for scale in (1, 1.56):
            self.assertEqual(drift({k: v * scale for k, v in weights.items()}, weights, {"a", "b"}, 80 * scale), [])
        self.assertEqual(drift({"a": 80, "b": 6, "c": 14}, weights, {"a", "c"}, 80), [])
        threshold = drift({"a": 70, "b": 15, "c": 15}, weights, {"a", "b"}, 80)
        self.assertIn("[WEIGHT-DRIFT-WARN] c", threshold[0])
        self.assertIn("[WEIGHT-DRIFT-WARN] b", drift(weights, weights, {"a", "c"}, 100)[0])
        self.assertEqual(drift(weights, weights, {"a", "c"}, 101), [])

    def test_posix_pwsh_starts_in_first_wave_only_when_available(self) -> None:
        modules = set(unit_runner.discover_test_modules()) - set(unit_runner.SERIAL_MODULES)
        for pwsh in (None, "/usr/bin/pwsh"):
            with self.subTest(pwsh=pwsh), mock.patch("shutil.which", return_value=pwsh):
                weights = unit_runner.default_module_weights(is_windows=False)
                plans = unit_runner.plan_buckets(sorted(modules), jobs=4, weights=weights, dynamic=True)
                first = [p.modules[0] for p in plans]
                self.assertEqual("test_hooks_powershell_e2e" in first, bool(pwsh), first)
                self.assertIn("test_hooks_e2e", first)

    def test_resolve_unit_jobs_rejects_out_of_range_and_non_int(self) -> None:
        for bad_cli in (0, -1, 9, 99, True, False):
            with self.subTest(bad_cli=bad_cli):
                with self.assertRaises(ValueError):
                    unit_runner.resolve_unit_jobs(bad_cli)  # type: ignore[arg-type]

        for bad_env in ("0", "-2", "9", "abc", "2.5", "true"):
            with self.subTest(bad_env=bad_env):
                with self.assertRaises(ValueError):
                    unit_runner.resolve_unit_jobs(None, env={"LOOP_UNIT_JOBS": bad_env}, cpu_count=4)

    def test_cli_invalid_jobs_exits_with_code_2(self) -> None:
        for argv in (["--unit-jobs", "0"], ["--unit-jobs", "9"], ["--jobs", "-1"]):
            with self.subTest(argv=argv):
                err = io.StringIO()
                with redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                    unit_runner.main(argv)
                self.assertEqual(ctx.exception.code, 2)

        err = io.StringIO()
        with mock.patch.dict(os.environ, {"LOOP_UNIT_JOBS": "9"}, clear=False):
            with redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                unit_runner.main([])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("LOOP_UNIT_JOBS", err.getvalue())

    def test_plan_buckets_lpt_balancing_unknown_median_and_order(self) -> None:
        weights = {"test_a": 10.0, "test_b": 6.0, "test_c": 4.0, "test_d": 2.0}
        # Median of [10, 6, 4, 2] is 5.0; test_unknown gets 5.0 and MUST be included.
        plans = unit_runner.plan_buckets(
            ["test_d", "test_unknown", "test_a", "test_c", "test_b"],
            jobs=2,
            weights=weights,
        )
        self.assertEqual(len(plans), 2)
        all_mods = [m for p in plans for m in p.modules]
        self.assertEqual(Counter(all_mods), Counter(["test_a", "test_b", "test_c", "test_d", "test_unknown"]))
        for p in plans:
            self.assertEqual(list(p.modules), sorted(p.modules))
        # Bucket loads: {10 + 4 = 14} vs {6 + 5 + 2 = 13}
        self.assertAlmostEqual(plans[0].estimated_weight, 14.0)
        self.assertAlmostEqual(plans[1].estimated_weight, 13.0)

        # Single-module input creates at most 1 bucket even when jobs=4.
        single = unit_runner.plan_buckets(["test_only"], jobs=4, weights=weights)
        self.assertEqual(len(single), 1)
        self.assertEqual(single[0].modules, ("test_only",))

    def test_plan_buckets_rejects_empty_and_duplicates(self) -> None:
        with self.assertRaises(ValueError):
            unit_runner.plan_buckets([], jobs=2)
        with self.assertRaises(ValueError):
            unit_runner.plan_buckets(["test_a", "test_a"], jobs=2)

    def test_discover_test_modules_rejects_empty_or_missing_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(FileNotFoundError):
                unit_runner.discover_test_modules(root / "missing")
            with self.assertRaises(ValueError):
                unit_runner.discover_test_modules(root)


def _probe_fsync(argv: list[str]) -> int:
    print(os.fsync is __import__(os.name).fsync)
    return 0


class TestWorkerEnvIsolation(unittest.TestCase):
    def test_shared_worker_switches_fsync_per_request(self) -> None:
        with cli_worker.RotatingCliWorker(
            entrypoint="gate.tests.test_unit_runner:_probe_fsync", cold_spawn=False,
        ) as worker:
            env = dict(os.environ)
            env.pop("LOOP_TEST_NO_FSYNC", None)
            skipped = worker.run([], env={**env, "LOOP_TEST_NO_FSYNC": "1"})
            pid = worker.last_pid
            real = worker.run([], env=env)
            self.assertEqual(pid, worker.last_pid)
            self.assertEqual((skipped.stdout.strip(), real.stdout.strip()), ("False", "True"))

    def test_fsync_restored_on_exception(self) -> None:
        original = os.fsync
        with mock.patch.dict(os.environ, LOOP_TEST_NO_FSYNC="prior"):
            with self.assertRaisesRegex(RuntimeError, "failed module"):
                with cli_worker.temporary_fsync_mode(skip=True):
                    self.assertIsNot(os.fsync, original)
                    raise RuntimeError("failed module")
            self.assertIs(os.fsync, original)
            self.assertEqual(os.getenv("LOOP_TEST_NO_FSYNC"), "prior")

    def test_real_fsync_modules(self) -> None:
        required = {
            "test_write_log", "test_file_locks", "test_reconcile", "test_installer_and_update_check",
            "test_self_host_upgrade", "test_packaging_and_installers", "test_cli_worker",
            "test_unit_runner", "test_gate_local_and_jobs", "test_follow_v3", "test_init_and_config_template",
        }
        self.assertTrue(required <= unit_runner.FSYNC_REAL_MODULES)
        for name in unit_runner.discover_test_modules():
            if name.startswith(("test_write_log", "test_file_locks")):
                self.assertIn(name, unit_runner.FSYNC_REAL_MODULES)

    def test_git_fsync_default_respects_explicit_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = unit_runner.build_worker_env({}, Path(tmp))
            self.assertEqual(env["GIT_CONFIG_COUNT"], "1")
            self.assertEqual(env["GIT_CONFIG_KEY_0"], "core.fsync")
            self.assertEqual(env["GIT_CONFIG_VALUE_0"], "none")
            explicit = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.fsync", "GIT_CONFIG_VALUE_0": "all"}
            env = unit_runner.build_worker_env(explicit, Path(tmp))
            self.assertEqual({k: env[k] for k in explicit}, explicit)

    def test_build_worker_env_preserves_os_and_uv_caches_while_isolating_bucket_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bucket_root = root / "bucket_0"
            base_env = {
                "PATH": os.environ.get("PATH", ""),
                "SystemRoot": r"C:\Windows",
                "WINDIR": r"C:\Windows",
                "COMSPEC": r"C:\Windows\System32\cmd.exe",
                "PATHEXT": ".COM;.EXE;.BAT;.CMD",
                "HOME": "/original/home",
                "USERPROFILE": r"C:\Users\orig",
                "TMPDIR": "/original/tmp",
                "TEMP": "/original/temp",
                "TMP": "/original/tmp2",
                "XXN_LOOP_HOME": "/original/loop-home",
                "XXN_LOOP_HOST_SESSIONS": "ambient",
                "LOOP_FORGE": "github",
                "UV_CACHE_DIR": "/parent/uv-cache",
                "UV_PYTHON_INSTALL_DIR": "/parent/uv-python",
                "PYTHONPATH": "/existing/extra",
            }
            uv_cache = unit_runner.resolve_uv_cache_dir(base_env)
            uv_py = unit_runner.resolve_uv_python_install_dir(base_env)
            self.assertEqual(uv_cache, "/parent/uv-cache")
            self.assertEqual(uv_py, "/parent/uv-python")

            worker_env = unit_runner.build_worker_env(
                base_env,
                bucket_root,
                repo_root=root / "repo",
                tests_dir=root / "repo" / "gate" / "tests",
                cold_spawn=True,
                uv_cache_dir=uv_cache,
                uv_python_install_dir=uv_py,
            )

            self.assertEqual(worker_env["SystemRoot"], r"C:\Windows")
            self.assertEqual(worker_env["WINDIR"], r"C:\Windows")
            self.assertEqual(worker_env["COMSPEC"], r"C:\Windows\System32\cmd.exe")
            self.assertEqual(worker_env["PATHEXT"], ".COM;.EXE;.BAT;.CMD")
            self.assertEqual(worker_env["UV_CACHE_DIR"], "/parent/uv-cache")
            self.assertEqual(worker_env["UV_PYTHON_INSTALL_DIR"], "/parent/uv-python")
            self.assertEqual(worker_env["PYTHONDONTWRITEBYTECODE"], "1")
            self.assertEqual(worker_env["LOOP_GATE_COLD_SPAWN"], "1")
            self.assertEqual(worker_env["HOME"], str(bucket_root / "home"))
            self.assertEqual(worker_env["USERPROFILE"], str(bucket_root / "home"))
            self.assertEqual(worker_env["TMPDIR"], str(bucket_root / "tmp"))
            self.assertEqual(worker_env["TEMP"], str(bucket_root / "tmp"))
            self.assertEqual(worker_env["TMP"], str(bucket_root / "tmp"))
            self.assertEqual(worker_env["XXN_LOOP_HOME"], str(bucket_root / "home" / ".xxn-loop"))
            self.assertNotIn("XXN_LOOP_HOST_SESSIONS", worker_env)
            self.assertNotIn("LOOP_FORGE", worker_env)

            py_entries = worker_env["PYTHONPATH"].split(os.pathsep)
            self.assertEqual(py_entries[0], str(root / "repo"))
            self.assertEqual(py_entries[1], str(root / "repo" / "src"))
            self.assertEqual(py_entries[2], str(root / "repo" / "gate" / "tests"))
            self.assertIn("/existing/extra", py_entries)


class TestUnitRunnerSubprocessEndToEnd(unittest.TestCase):
    def _write_module(self, tests_dir: Path, name: str, source: str) -> None:
        (tests_dir / f"{name}.py").write_text(source, encoding="utf-8")

    def test_fsync_restored_between_modules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tests_dir = Path(tmp)
            for name, real in (("test_a", False), ("test_reconcile", True), ("test_z", False)):
                self._write_module(tests_dir, name, (
                    "import os, unittest\n"
                    "class Probe(unittest.TestCase):\n"
                    "    def test_mode(self):\n"
                    f"        self.assertEqual(os.fsync is __import__(os.name).fsync, {real})\n"
                    f"        self.assertEqual(os.getenv('LOOP_TEST_NO_FSYNC'), {None if real else '1'!r})\n"
                ))
            out = io.StringIO()
            env = {**os.environ, "LOOP_TEST_NO_FSYNC": "1", "LOOP_GATE_COLD_SPAWN": "0"}
            summary = unit_runner.run_unit_suite(jobs=1, tests_dir=tests_dir, base_env=env, stream=out)
            self.assertTrue(summary.passed, out.getvalue())
            self.assertEqual(len(summary.started), 3)

    def test_serial_vs_parallel_parity_unknown_file_and_cold_spawn_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tests_dir = Path(tmp)
            marker_dir = Path(tmp) / "markers"
            marker_dir.mkdir()
            for idx in range(4):
                self._write_module(
                    tests_dir,
                    f"test_mod_{idx}",
                    (
                        "import os, pathlib, unittest\n"
                        f"class TestMod{idx}(unittest.TestCase):\n"
                        "    def test_ok(self):\n"
                        "        self.assertEqual(os.environ.get('PYTHONDONTWRITEBYTECODE'), '1')\n"
                        f"        pathlib.Path({str(marker_dir)!r}, f'home_{idx}.txt').write_text(os.environ['HOME'], encoding='utf-8')\n"
                        "    def test_cold_env(self):\n"
                        "        self.assertEqual(os.environ.get('LOOP_GATE_COLD_SPAWN'), '1')\n"
                        f"    @unittest.skip('expected skip {idx}')\n"
                        "    def test_skipped(self):\n"
                        "        pass\n"
                    ),
                )

            s1 = unit_runner.run_unit_suite(
                jobs=1,
                tests_dir=tests_dir,
                cold_spawn=True,
                replay_logs=False,
                stream=io.StringIO(),
            )
            self.assertTrue(s1.passed, s1.integrity_errors)
            self.assertEqual(len(s1.buckets), 1)

            s4 = unit_runner.run_unit_suite(
                jobs=4,
                tests_dir=tests_dir,
                cold_spawn=True,
                replay_logs=False,
                stream=io.StringIO(),
            )
            self.assertTrue(s4.passed, s4.integrity_errors)
            self.assertEqual(len(s4.buckets), 4)
            for bucket in s4.buckets:
                self.assertEqual(set(dict(bucket.module_seconds)), set(bucket.modules))

            self.assertEqual(Counter(s1.discovered), Counter(s4.discovered))
            self.assertEqual(Counter(s1.started), Counter(s4.started))
            self.assertEqual(Counter(s1.stopped), Counter(s4.stopped))
            self.assertEqual(Counter(s1.skipped), Counter(s4.skipped))
            self.assertEqual(len(s4.discovered), 12)
            self.assertEqual(len(s4.skipped), 4)

            homes = {
                (marker_dir / f"home_{idx}.txt").read_text(encoding="utf-8")
                for idx in range(4)
            }
            self.assertEqual(len(homes), 4, "each bucket must receive a distinct HOME")

    def test_idle_bucket_takes_remaining_module_while_peer_is_busy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            done = root / "done"
            self._write_module(root, "test_a", f"""
import time, unittest
from pathlib import Path
class Busy(unittest.TestCase):
    def test_wait(self):
        deadline = time.monotonic() + 5
        while not Path({str(done)!r}).exists():
            self.assertLess(time.monotonic(), deadline, "idle bucket left work queued")
            time.sleep(0.01)
""")
            self._write_module(root, "test_b", f"""
import unittest
from pathlib import Path
def tearDownModule():
    Path({str(done.with_suffix(".closed"))!r}).touch(exist_ok=False)
class Ready(unittest.TestCase):
    def test_done(self): pass
""")
            self._write_module(root, "test_c", f"""
import unittest
from pathlib import Path
closed_at_import = Path({str(done.with_suffix(".closed"))!r}).exists()
class Pending(unittest.TestCase):
    def test_release(self):
        Path({str(done)!r}).touch(exist_ok=False)
        self.assertTrue(closed_at_import, "previous module still active during import")
""")
            summary = unit_runner.run_unit_suite(
                jobs=2, tests_dir=root, weights={"test_a": 10, "test_b": 10, "test_c": 1},
                replay_logs=False, stream=io.StringIO(),
            )
            self.assertTrue(summary.passed, [b.log_text for b in summary.buckets])
            self.assertEqual(len(summary.started), 3)
            self.assertTrue(done.with_suffix(".closed").exists())
            self.assertEqual([b.modules for b in summary.buckets], [("test_a",), ("test_b", "test_c")])

    def test_import_failure_and_syntax_error_fail_closed_never_false_green(self) -> None:
        for label, bad_src in (
            ("import_error", "import nonexistent_module_xyz_12345\n"),
            ("syntax_error", "def broken(:\n    pass\n"),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                tests_dir = Path(tmp)
                self._write_module(
                    tests_dir,
                    "test_good",
                    "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n",
                )
                self._write_module(tests_dir, "test_broken", bad_src)
                summary = unit_runner.run_unit_suite(
                    jobs=2,
                    tests_dir=tests_dir,
                    replay_logs=False,
                    stream=io.StringIO(),
                )
                self.assertFalse(summary.passed)
                self.assertTrue(
                    any(b.loader_errors or b.failed_tests for b in summary.buckets),
                    f"expected loader/failed test evidence, got: {summary.integrity_errors}",
                )

    def test_setup_class_setup_module_and_subtest_failures_are_captured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tests_dir = Path(tmp)
            self._write_module(
                tests_dir,
                "test_setup_class_boom",
                (
                    "import unittest\n"
                    "class BoomClass(unittest.TestCase):\n"
                    "    @classmethod\n"
                    "    def setUpClass(cls):\n"
                    "        raise RuntimeError('class boom')\n"
                    "    def test_never_runs(self):\n"
                    "        pass\n"
                ),
            )
            self._write_module(
                tests_dir,
                "test_setup_module_boom",
                (
                    "import unittest\n"
                    "def setUpModule():\n"
                    "    raise RuntimeError('module boom')\n"
                    "class BoomMod(unittest.TestCase):\n"
                    "    def test_never_runs(self):\n"
                    "        pass\n"
                ),
            )
            self._write_module(
                tests_dir,
                "test_subtest_boom",
                (
                    "import unittest\n"
                    "class SubTestCase(unittest.TestCase):\n"
                    "    def test_subtests(self):\n"
                    "        with self.subTest(case='fail'):\n"
                    "            self.assertEqual(1, 2)\n"
                    "        with self.subTest(case='err'):\n"
                    "            raise ValueError('subtest err')\n"
                ),
            )

            summary = unit_runner.run_unit_suite(
                jobs=2,
                tests_dir=tests_dir,
                replay_logs=False,
                stream=io.StringIO(),
            )
            self.assertFalse(summary.passed)
            error_kinds = [e["kind"] for b in summary.buckets for e in b.errors]
            failure_kinds = [f["kind"] for b in summary.buckets for f in b.failures]
            self.assertIn("error_holder", error_kinds)
            self.assertIn("subtest_error", error_kinds)
            self.assertIn("subtest_failure", failure_kinds)

    def test_worker_crash_without_json_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tests_dir = Path(tmp)
            self._write_module(
                tests_dir,
                "test_hard_crash",
                (
                    "import os, unittest\n"
                    "class Crash(unittest.TestCase):\n"
                    "    def test_exit_immediately(self):\n"
                    "        os._exit(7)\n"
                ),
            )
            summary = unit_runner.run_unit_suite(
                jobs=1,
                tests_dir=tests_dir,
                replay_logs=False,
                stream=io.StringIO(),
            )
            self.assertFalse(summary.passed)
            joined = "\n".join(summary.integrity_errors)
            self.assertIn("missing worker result JSON", joined)
            self.assertIn("exited with code 7", joined)

    def test_duplicate_test_id_reporting_rejected_by_integrity_verifier(self) -> None:
        b0 = unit_runner.BucketResult(
            bucket_index=0,
            modules=("test_a",),
            discovered=("test_a.T.test_1",),
            started=("test_a.T.test_1",),
            stopped=("test_a.T.test_1",),
            skipped=(),
            expected_failures=(),
            unexpected_successes=(),
            failures=(),
            errors=(),
            loader_errors=(),
            failed_tests=(),
            tests_run=1,
            elapsed_s=0.1,
            returncode=0,
            log_text="",
        )
        b1 = unit_runner.BucketResult(
            bucket_index=1,
            modules=("test_b",),
            discovered=("test_a.T.test_1",),
            started=("test_a.T.test_1",),
            stopped=("test_a.T.test_1",),
            skipped=(),
            expected_failures=(),
            unexpected_successes=(),
            failures=(),
            errors=(),
            loader_errors=(),
            failed_tests=(),
            tests_run=1,
            elapsed_s=0.1,
            returncode=0,
            log_text="",
        )
        errs = unit_runner.verify_run_integrity(["test_a", "test_b"], [b0, b1])
        self.assertTrue(any("duplicate test IDs" in e for e in errs), errs)

    def test_bucket_timeout_reaps_descendant_tree_and_prevents_late_write(self) -> None:
        is_win = os.name == "nt"
        timeout_s = 1.2 if is_win else 0.5
        grandchild_sleep = 3.0 if is_win else 1.5
        post_wait = 3.2 if is_win else 1.7
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            tests_dir.mkdir()
            started_marker = root / "grandchild_started"
            late_marker = root / "late_write"
            self._write_module(
                tests_dir,
                "test_hang_tree",
                (
                    "import subprocess, sys, time, unittest\n"
                    "from pathlib import Path\n"
                    "class HangTree(unittest.TestCase):\n"
                    "    def test_spawn_grandchild_and_hang(self):\n"
                    "        script = (\n"
                    "            'import os, signal, sys, time\\n'\n"
                    "            'from pathlib import Path\\n'\n"
                    "            'if os.name != \"nt\":\\n'\n"
                    "            '    signal.signal(signal.SIGTERM, signal.SIG_IGN)\\n'\n"
                    "            'Path(sys.argv[1]).write_text(\"started\", encoding=\"utf-8\")\\n'\n"
                    f"            'time.sleep({grandchild_sleep})\\n'\n"
                    "            'Path(sys.argv[2]).write_text(\"late\", encoding=\"utf-8\")\\n'\n"
                    "        )\n"
                    f"        p = subprocess.Popen([sys.executable, '-c', script, {str(started_marker)!r}, {str(late_marker)!r}])\n"
                    "        p.wait()\n"
                    "        self.assertEqual(p.returncode, 0)\n"
                ),
            )
            summary = unit_runner.run_unit_suite(
                jobs=1,
                tests_dir=tests_dir,
                bucket_timeout_s=timeout_s,
                replay_logs=False,
                stream=io.StringIO(),
            )
            self.assertFalse(summary.passed)
            self.assertTrue(
                any("timed out" in e for e in summary.integrity_errors),
                summary.integrity_errors,
            )
            time.sleep(post_wait)
            self.assertTrue(started_marker.is_file(), "grandchild must have started before timeout")
            self.assertFalse(late_marker.exists(), "timed-out grandchild survived reaping and wrote late marker")

    def test_serial_tail_phase_zero_overlap_isolation_and_global_count_closure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            tests_dir.mkdir()
            trace_dir = root / "trace"
            trace_dir.mkdir()

            def _make_timed_module(mod_name: str, sleep_s: float) -> str:
                return (
                    "import json, os, time, unittest\n"
                    "from pathlib import Path\n"
                    f"class Test_{mod_name}(unittest.TestCase):\n"
                    "    def test_run(self):\n"
                    "        t_start = time.time_ns()\n"
                    f"        time.sleep({sleep_s})\n"
                    "        t_end = time.time_ns()\n"
                    "        payload = {\n"
                    "            'start_ns': t_start,\n"
                    "            'end_ns': t_end,\n"
                    "            'home': os.environ['HOME'],\n"
                    "            'cold': os.environ.get('LOOP_GATE_COLD_SPAWN'),\n"
                    "        }\n"
                    f"        Path({str(trace_dir)!r}, {f'{mod_name}.json'!r}).write_text(json.dumps(payload), encoding='utf-8')\n"
                )

            for mod in ("test_par_0", "test_par_1", "test_par_2"):
                self._write_module(tests_dir, mod, _make_timed_module(mod, 0.15))
            for mod in BENCHMARK_MODULES:
                self._write_module(tests_dir, mod, _make_timed_module(mod, 0.05))

            out_par = io.StringIO()
            s_par = unit_runner.run_unit_suite(
                jobs=3,
                tests_dir=tests_dir,
                cold_spawn=True,
                replay_logs=False,
                stream=out_par,
            )
            self.assertTrue(s_par.passed, s_par.integrity_errors)
            self.assertEqual(len(s_par.buckets), 4)
            self.assertEqual(s_par.buckets[3].bucket_index, 3)
            self.assertEqual(s_par.buckets[3].modules, BENCHMARK_MODULES)
            self.assertIn("mode=parallel(3 buckets + 1 serial)", out_par.getvalue())
            self.assertEqual(len(s_par.discovered), 5)
            self.assertEqual(Counter(s_par.discovered), Counter(s_par.started))
            self.assertEqual(Counter(s_par.started), Counter(s_par.stopped))

            par_traces = [json.loads((trace_dir / f"test_par_{i}.json").read_text(encoding="utf-8")) for i in range(3)]
            ser_traces = [json.loads((trace_dir / f"{mod}.json").read_text(encoding="utf-8")) for mod in BENCHMARK_MODULES]

            max_par_end = max(t["end_ns"] for t in par_traces)
            min_ser_start = min(t["start_ns"] for t in ser_traces)
            self.assertGreaterEqual(
                min_ser_start,
                max_par_end,
                f"Serial tail started before parallel phase exited: min_ser_start={min_ser_start} < max_par_end={max_par_end}",
            )
            # Both serial modules execute sequentially inside the single exclusive tail bucket.
            self.assertEqual(ser_traces[0]["home"], ser_traces[1]["home"])
            self.assertNotIn(ser_traces[0]["home"], {t["home"] for t in par_traces})
            self.assertTrue(all(t["cold"] == "1" for t in par_traces + ser_traces))

            # Jobs=1 vs Jobs=3 parity on identical module set.
            out_s1 = io.StringIO()
            s1 = unit_runner.run_unit_suite(
                jobs=1,
                tests_dir=tests_dir,
                cold_spawn=True,
                replay_logs=False,
                stream=out_s1,
            )
            self.assertTrue(s1.passed, s1.integrity_errors)
            self.assertEqual(len(s1.buckets), 1)
            self.assertIn("mode=serial", out_s1.getvalue())
            self.assertEqual(Counter(s1.discovered), Counter(s_par.discovered))
            self.assertEqual(Counter(s1.started), Counter(s_par.started))
            self.assertEqual(Counter(s1.stopped), Counter(s_par.stopped))
            self.assertEqual(Counter(s1.skipped), Counter(s_par.skipped))

    def test_all_serial_input_degrades_to_single_bucket_without_splitting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tests_dir = Path(tmp)
            for mod in ("test_only_ser_a", "test_only_ser_b"):
                self._write_module(
                    tests_dir,
                    mod,
                    f"import unittest\nclass T_{mod}(unittest.TestCase):\n    def test_ok(self): pass\n",
                )

            out = io.StringIO()
            summary = unit_runner.run_unit_suite(
                jobs=4,
                tests_dir=tests_dir,
                serial_modules=("test_only_ser_a", "test_only_ser_b", "test_missing_not_loaded"),
                replay_logs=False,
                stream=out,
            )
            self.assertTrue(summary.passed, summary.integrity_errors)
            self.assertEqual(len(summary.buckets), 1)
            self.assertEqual(summary.buckets[0].bucket_index, 0)
            self.assertEqual(summary.buckets[0].modules, ("test_only_ser_a", "test_only_ser_b"))
            self.assertEqual(len(summary.discovered), 2)
            self.assertIn("mode=serial", out.getvalue())

    def test_serial_tail_reaps_surviving_parallel_descendant_before_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            traces = root / "traces"
            tests_dir.mkdir()
            traces.mkdir()

            started_file = str(traces / "child_started")
            finished_file = str(traces / "child_finished")
            self._write_module(
                tests_dir,
                "test_parallel_orphan",
                (
                    "import os, subprocess, sys, time, unittest\n"
                    "from pathlib import Path\n"
                    "class ParallelOrphan(unittest.TestCase):\n"
                    "    def test_spawn_lingering_child(self):\n"
                    f"        traces = Path({str(traces)!r})\n"
                    "        child_code = (\n"
                    "            'import os, signal, sys, time\\n'\n"
                    "            'from pathlib import Path\\n'\n"
                    "            'if os.name != \"nt\":\\n'\n"
                    "            '    signal.signal(signal.SIGTERM, signal.SIG_IGN)\\n'\n"
                    "            'Path(sys.argv[1]).write_text(\"1\", encoding=\"utf-8\")\\n'\n"
                    "            'time.sleep(5.0)\\n'\n"
                    "            'Path(sys.argv[2]).write_text(\"1\", encoding=\"utf-8\")\\n'\n"
                    "        )\n"
                    "        child = subprocess.Popen(\n"
                    f"            [sys.executable, '-c', child_code, {started_file!r}, {finished_file!r}],\n"
                    "            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
                    "        )\n"
                    "        (traces / 'child_pid').write_text(str(child.pid), encoding='utf-8')\n"
                    "        deadline = time.monotonic() + 2.0\n"
                    "        while not (traces / 'child_started').exists() and time.monotonic() < deadline:\n"
                    "            time.sleep(0.01)\n"
                    "        self.assertTrue((traces / 'child_started').exists())\n"
                ),
            )
            self._write_module(
                tests_dir,
                "test_serial_observer",
                (
                    "import ctypes, json, os, unittest\n"
                    "from pathlib import Path\n"
                    "def _pid_alive(pid: int) -> bool:\n"
                    "    if os.name == 'nt':\n"
                    "        k32 = ctypes.WinDLL('kernel32', use_last_error=True)\n"
                    "        k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]\n"
                    "        k32.OpenProcess.restype = ctypes.c_void_p\n"
                    "        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]\n"
                    "        k32.GetExitCodeProcess.restype = ctypes.c_int\n"
                    "        k32.CloseHandle.argtypes = [ctypes.c_void_p]\n"
                    "        k32.CloseHandle.restype = ctypes.c_int\n"
                    "        handle = k32.OpenProcess(0x1000, 0, pid)\n"
                    "        if not handle:\n"
                    "            return False\n"
                    "        try:\n"
                    "            code = ctypes.c_uint32(0)\n"
                    "            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):\n"
                    "                return False\n"
                    "            return code.value == 259\n"
                    "        finally:\n"
                    "            k32.CloseHandle(handle)\n"
                    "    try:\n"
                    "        os.kill(pid, 0)\n"
                    "        return True\n"
                    "    except ProcessLookupError:\n"
                    "        return False\n"
                    "class SerialObserver(unittest.TestCase):\n"
                    "    def test_parallel_descendant_already_dead(self):\n"
                    f"        traces = Path({str(traces)!r})\n"
                    "        pid = int((traces / 'child_pid').read_text(encoding='utf-8'))\n"
                    "        alive = _pid_alive(pid)\n"
                    "        (traces / 'obs.json').write_text(json.dumps({'alive': alive}), encoding='utf-8')\n"
                    "        self.assertFalse(alive, f'parallel descendant pid={pid} still alive in serial phase')\n"
                ),
            )

            summary = unit_runner.run_unit_suite(
                jobs=2,
                tests_dir=tests_dir,
                serial_modules=("test_serial_observer",),
                replay_logs=False,
                stream=io.StringIO(),
            )
            self.assertTrue(summary.passed, summary.integrity_errors)
            obs = json.loads((traces / "obs.json").read_text(encoding="utf-8"))
            self.assertFalse(obs["alive"])
            self.assertFalse((traces / "child_finished").exists())

    def test_windows_job_reap_contract_for_exited_worker_with_descendants(self) -> None:
        fake_k32 = mock.MagicMock()
        active_seq = iter([1, 0])
        with (
            mock.patch.object(unit_runner, "_win32_kernel32", return_value=fake_k32),
            mock.patch.object(unit_runner, "_win32_job_active_processes", side_effect=lambda _k, _h: next(active_seq)),
        ):
            unit_runner._reap_windows_job_object(12345, force_terminate=False)
        fake_k32.TerminateJobObject.assert_called_once()
        fake_k32.CloseHandle.assert_called_once()

        fake_k32_clean = mock.MagicMock()
        with (
            mock.patch.object(unit_runner, "_win32_kernel32", return_value=fake_k32_clean),
            mock.patch.object(unit_runner, "_win32_job_active_processes", return_value=0),
        ):
            unit_runner._reap_windows_job_object(67890, force_terminate=False)
        fake_k32_clean.TerminateJobObject.assert_not_called()
        fake_k32_clean.CloseHandle.assert_called_once()


if __name__ == "__main__":
    unittest.main()
