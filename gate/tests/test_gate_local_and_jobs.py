"""Unit tests for local gate profile and exhaustive worker-count capping."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from gate import run as gate_run
from gate.exhaustive import explore


class TestDefaultExhaustiveJobs(unittest.TestCase):
    def test_local_default_caps_at_half_cores_and_at_most_four(self) -> None:
        local_envs = [
            {},
            {"CI": ""},
            {"CI": "0"},
            {"CI": "false"},
            {"GITHUB_ACTIONS": "false"},
            {"CI": "0", "GITHUB_ACTIONS": ""},
        ]
        expected_by_cpu = {
            -1: 1,
            0: 1,
            1: 1,
            2: 1,
            3: 1,
            4: 2,
            6: 3,
            8: 4,
            12: 4,
            16: 4,
            32: 4,
        }
        for env in local_envs:
            for cpu_count, expected in expected_by_cpu.items():
                with self.subTest(env=env, cpu_count=cpu_count):
                    jobs = explore.default_exhaustive_jobs(env=env, cpu_count=cpu_count)
                    self.assertEqual(jobs, expected)
                    self.assertLessEqual(jobs, explore.LOCAL_MAX_EXHAUSTIVE_JOBS)

    def test_ci_default_uses_full_cores_up_to_fifteen(self) -> None:
        ci_envs = [
            {"CI": "1"},
            {"CI": "true"},
            {"CI": "TRUE"},
            {"CI": "yes"},
            {"CI": "on"},
            {"GITHUB_ACTIONS": "true"},
        ]
        expected_by_cpu = {
            1: 1,
            4: 4,
            8: 8,
            15: 15,
            16: 15,
            32: 15,
        }
        for env in ci_envs:
            for cpu_count, expected in expected_by_cpu.items():
                with self.subTest(env=env, cpu_count=cpu_count):
                    jobs = explore.default_exhaustive_jobs(env=env, cpu_count=cpu_count)
                    self.assertEqual(jobs, expected)

    def test_env_override_and_caps(self) -> None:
        self.assertEqual(
            explore.default_exhaustive_jobs(env={"LOOP_EXHAUSTIVE_JOBS": " 6 "}, cpu_count=16),
            6,
        )
        self.assertEqual(
            explore.default_exhaustive_jobs(
                env={"CI": "true", "LOOP_EXHAUSTIVE_JOBS": "2"},
                cpu_count=16,
            ),
            2,
        )
        self.assertEqual(
            explore.default_exhaustive_jobs(env={"LOOP_EXHAUSTIVE_JOBS": "20"}, cpu_count=32),
            15,
        )
        self.assertEqual(
            explore.default_exhaustive_jobs(env={"LOOP_EXHAUSTIVE_JOBS": "20"}, cpu_count=6),
            6,
        )

    def test_blank_env_falls_back_to_default_policy(self) -> None:
        for raw in ("", "   ", "\t\n"):
            with self.subTest(raw=raw):
                self.assertEqual(
                    explore.default_exhaustive_jobs(env={"LOOP_EXHAUSTIVE_JOBS": raw}, cpu_count=16),
                    4,
                )
                self.assertEqual(
                    explore.default_exhaustive_jobs(
                        env={"CI": "true", "LOOP_EXHAUSTIVE_JOBS": raw},
                        cpu_count=16,
                    ),
                    15,
                )

    def test_invalid_env_raises_value_error(self) -> None:
        for bad in ("0", "-3", "abc", "3.5", "true"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    explore.default_exhaustive_jobs(env={"LOOP_EXHAUSTIVE_JOBS": bad}, cpu_count=8)


class TestExploreMainCliBoundaries(unittest.TestCase):
    def test_help_succeeds_even_with_invalid_env(self) -> None:
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with mock.patch.dict(os.environ, {"LOOP_EXHAUSTIVE_JOBS": "bad"}, clear=False):
            with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf), self.assertRaises(SystemExit) as ctx:
                explore.main(["--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("--jobs", stdout_buf.getvalue())

    def test_invalid_env_without_cli_jobs_exits_with_parser_error(self) -> None:
        stderr_buf = io.StringIO()
        with mock.patch.dict(os.environ, {"LOOP_EXHAUSTIVE_JOBS": "bad"}, clear=False):
            with redirect_stderr(stderr_buf), self.assertRaises(SystemExit) as ctx:
                explore.main(["--campaign", "__nonexistent__"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("LOOP_EXHAUSTIVE_JOBS", stderr_buf.getvalue())

    def test_explicit_zero_jobs_exits_with_parser_error(self) -> None:
        stderr_buf = io.StringIO()
        with redirect_stderr(stderr_buf), self.assertRaises(SystemExit) as ctx:
            explore.main(["--jobs", "0"])
        self.assertEqual(ctx.exception.code, 2)

    def test_explicit_jobs_overrides_invalid_env(self) -> None:
        dummy_specs = [
            types.SimpleNamespace(name=f"c{i}", cap=1, depth=1, rollout_cap=1)
            for i in range(3)
        ]
        captured: dict[str, object] = {}

        class _FakePool:
            def __init__(self, *, max_workers: int) -> None:
                captured["max_workers"] = max_workers

            def __enter__(self) -> "_FakePool":
                return self

            def __exit__(self, exc_type, exc, tb) -> None:
                return None

            def map(self, _fn, jobs):
                captured["job_count"] = len(jobs)
                return [{"cut": []} for _ in jobs]

        def _fake_show_result(_results, _elapsed, limits) -> bool:
            captured["limits"] = limits
            return False

        with (
            mock.patch.dict(os.environ, {"LOOP_EXHAUSTIVE_JOBS": "bad"}, clear=False),
            mock.patch.object(explore, "campaigns", return_value=dummy_specs),
            mock.patch.object(explore, "host_campaigns", return_value=[]),
            mock.patch.object(explore, "patch_campaigns", return_value=[]),
            mock.patch.object(explore, "ProcessPoolExecutor", _FakePool),
            mock.patch.object(explore, "show_result", side_effect=_fake_show_result),
        ):
            rc = explore.main(["--jobs", "2", "--seconds", "10"])

        self.assertEqual(rc, 0)
        self.assertEqual(captured["max_workers"], 2)
        self.assertEqual(captured["job_count"], 3)
        limits = captured["limits"]
        assert isinstance(limits, dict)
        self.assertEqual(limits["jobs"], 2)


class TestGateRunLocalAndExhaustiveJobs(unittest.TestCase):
    def test_profiles_include_local_and_preserve_fast_and_full(self) -> None:
        self.assertEqual(
            gate_run.PROFILES["fast"],
            ("boundary", "unit", "checker", "core-scenarios"),
        )
        self.assertEqual(
            gate_run.PROFILES["local"],
            ("boundary", "unit", "checker", "scenarios"),
        )
        self.assertEqual(
            gate_run.PROFILES["full"],
            ("boundary", "unit", "checker", "scenarios", "exhaustive"),
        )

    def test_main_local_runs_expected_lanes_without_exhaustive(self) -> None:
        called: list[tuple[str, int, int | None]] = []

        def _fake_run_lane(
            lane: str,
            *,
            exhaustive_seconds: int = gate_run.EXHAUSTIVE_DEFAULT_SECONDS,
            exhaustive_jobs: int | None = None,
        ) -> gate_run.LaneResult:
            called.append((lane, exhaustive_seconds, exhaustive_jobs))
            return gate_run.LaneResult(lane=lane, passed=True, elapsed_s=0.01, detail="ok")

        stdout_buf = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=False) as env:
            env.pop("LOOP_EXHAUSTIVE_JOBS", None)
            with mock.patch.object(gate_run, "_run_lane", side_effect=_fake_run_lane), redirect_stdout(stdout_buf):
                rc = gate_run.main(["local"])

        self.assertEqual(rc, 0)
        lanes = [lane for lane, _, _ in called]
        self.assertEqual(lanes, ["boundary", "unit", "checker", "scenarios"])
        self.assertNotIn("exhaustive", lanes)

    def test_cli_exhaustive_jobs_forwards_jobs_flag_to_explore_subprocess(self) -> None:
        captured: dict[str, object] = {}

        def _fake_subprocess_run(cmd, *, cwd, env, check):
            captured["cmd"] = cmd
            captured["cwd"] = cwd
            captured["env"] = env
            captured["check"] = check
            return subprocess.CompletedProcess(cmd, 0)

        stdout_buf = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=False) as env:
            env.pop("LOOP_EXHAUSTIVE_JOBS", None)
            with mock.patch.object(gate_run.subprocess, "run", side_effect=_fake_subprocess_run), redirect_stdout(stdout_buf):
                rc = gate_run.main(["--lane", "exhaustive", "--exhaustive-seconds", "120", "--exhaustive-jobs", "3"])

        self.assertEqual(rc, 0)
        self.assertEqual(
            captured["cmd"],
            [sys.executable, str(gate_run.EXHAUSTIVE_SCRIPT), "--seconds", "120", "--jobs", "3"],
        )
        self.assertEqual(captured["cwd"], gate_run.REPO_ROOT)

    def test_env_exhaustive_jobs_passes_through_without_forcing_cli_jobs(self) -> None:
        captured: dict[str, object] = {}

        def _fake_subprocess_run(cmd, *, cwd, env, check):
            captured["cmd"] = cmd
            captured["env"] = env
            return subprocess.CompletedProcess(cmd, 0)

        stdout_buf = io.StringIO()
        with mock.patch.dict(os.environ, {"LOOP_EXHAUSTIVE_JOBS": "3"}, clear=False):
            with mock.patch.object(gate_run.subprocess, "run", side_effect=_fake_subprocess_run), redirect_stdout(stdout_buf):
                rc = gate_run.main(["--lane", "exhaustive", "--exhaustive-seconds", "90"])

        self.assertEqual(rc, 0)
        self.assertEqual(
            captured["cmd"],
            [sys.executable, str(gate_run.EXHAUSTIVE_SCRIPT), "--seconds", "90"],
        )
        self.assertNotIn("--jobs", captured["cmd"])
        env_passed = captured["env"]
        assert isinstance(env_passed, dict)
        self.assertEqual(env_passed.get("LOOP_EXHAUSTIVE_JOBS"), "3")

    def test_invalid_env_exhaustive_jobs_does_not_block_non_exhaustive_runs(self) -> None:
        called: list[str] = []

        def _fake_run_lane(
            lane: str,
            *,
            exhaustive_seconds: int = gate_run.EXHAUSTIVE_DEFAULT_SECONDS,
            exhaustive_jobs: int | None = None,
        ) -> gate_run.LaneResult:
            called.append(lane)
            return gate_run.LaneResult(lane=lane, passed=True, elapsed_s=0.01, detail="ok")

        with mock.patch.dict(os.environ, {"LOOP_EXHAUSTIVE_JOBS": "bad"}, clear=False):
            for argv, expected_lanes in (
                (["fast"], ["boundary", "unit", "checker", "core-scenarios"]),
                (["local"], ["boundary", "unit", "checker", "scenarios"]),
                (["--lane", "boundary"], ["boundary"]),
            ):
                with self.subTest(argv=argv):
                    called.clear()
                    stdout_buf = io.StringIO()
                    with mock.patch.object(gate_run, "_run_lane", side_effect=_fake_run_lane), redirect_stdout(stdout_buf):
                        rc = gate_run.main(argv)
                    self.assertEqual(rc, 0)
                    self.assertEqual(called, expected_lanes)

    def test_invalid_cli_or_env_exhaustive_jobs_and_cli_precedence(self) -> None:
        stderr_buf = io.StringIO()
        with redirect_stderr(stderr_buf), self.assertRaises(SystemExit) as ctx_cli:
            gate_run.main(["local", "--exhaustive-jobs", "0"])
        self.assertEqual(ctx_cli.exception.code, 2)
        self.assertIn("--exhaustive-jobs", stderr_buf.getvalue())

        for argv in (["--lane", "exhaustive"], ["full"]):
            with self.subTest(argv=argv):
                stderr_buf = io.StringIO()
                with mock.patch.dict(os.environ, {"LOOP_EXHAUSTIVE_JOBS": "bad"}, clear=False):
                    with redirect_stderr(stderr_buf), self.assertRaises(SystemExit) as ctx_env:
                        gate_run.main(argv)
                self.assertEqual(ctx_env.exception.code, 2)
                self.assertIn("LOOP_EXHAUSTIVE_JOBS", stderr_buf.getvalue())

        captured: dict[str, object] = {}

        def _fake_subprocess_run(cmd, *, cwd, env, check):
            captured["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0)

        stdout_buf = io.StringIO()
        with mock.patch.dict(
            os.environ,
            {"LOOP_EXHAUSTIVE_JOBS": "bad", "LOOP_EXHAUSTIVE_SECONDS": "120"},
            clear=False,
        ):
            with mock.patch.object(gate_run.subprocess, "run", side_effect=_fake_subprocess_run), redirect_stdout(stdout_buf):
                rc = gate_run.main(["--lane", "exhaustive", "--exhaustive-seconds", "120", "--exhaustive-jobs", "2"])
        self.assertEqual(rc, 0)
        self.assertEqual(
            captured["cmd"],
            [
                sys.executable,
                str(gate_run.EXHAUSTIVE_SCRIPT),
                "--seconds",
                "120",
                "--jobs",
                "2",
            ],
        )

    def test_explore_script_passes_exhaustive_boundary_check(self) -> None:
        self.assertEqual(gate_run.check_exhaustive_boundary(gate_run.EXHAUSTIVE_SCRIPT), [])

    def test_unit_lane_uses_unit_runner_with_cli_and_env_precedence(self) -> None:
        captured: list[tuple[list[str], dict[str, str]]] = []

        def _fake_subprocess_run(cmd, *, cwd, env, check):
            captured.append((list(cmd), dict(env)))
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch.dict(os.environ, {"LOOP_UNIT_JOBS": "3"}, clear=False):
            with mock.patch.object(gate_run.subprocess, "run", side_effect=_fake_subprocess_run), redirect_stdout(io.StringIO()):
                rc = gate_run.main(["--lane", "unit"])
        self.assertEqual(rc, 0)
        self.assertEqual(captured[-1][0], [sys.executable, "-B", "-m", "gate.unit_runner", "--jobs", "3"])

        captured.clear()
        with mock.patch.dict(os.environ, {"LOOP_UNIT_JOBS": "bad"}, clear=False):
            with mock.patch.object(gate_run.subprocess, "run", side_effect=_fake_subprocess_run), redirect_stdout(io.StringIO()):
                rc = gate_run.main(["--lane", "unit", "--unit-jobs", "1", "--cold-spawn"])
        self.assertEqual(rc, 0)
        self.assertEqual(
            captured[-1][0],
            [sys.executable, "-B", "-m", "gate.unit_runner", "--jobs", "1", "--cold-spawn"],
        )
        self.assertEqual(captured[-1][1].get("LOOP_GATE_COLD_SPAWN"), "1")

    def test_invalid_unit_jobs_cli_or_env_exits_2_without_blocking_other_lanes(self) -> None:
        for bad in ("0", "5", "-1"):
            with self.subTest(bad=bad):
                err = io.StringIO()
                with redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                    gate_run.main(["--lane", "unit", "--unit-jobs", bad])
                self.assertEqual(ctx.exception.code, 2)

        for argv in (["--lane", "unit"], ["fast"], ["local"]):
            with self.subTest(argv=argv):
                err = io.StringIO()
                with mock.patch.dict(os.environ, {"LOOP_UNIT_JOBS": "9"}, clear=False):
                    with redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                        gate_run.main(argv)
                self.assertEqual(ctx.exception.code, 2)
                self.assertIn("LOOP_UNIT_JOBS", err.getvalue())

        called: list[str] = []

        def _fake_run_lane(lane: str, **_kwargs):
            called.append(lane)
            return gate_run.LaneResult(lane=lane, passed=True, elapsed_s=0.01, detail="ok")

        with mock.patch.dict(os.environ, {"LOOP_UNIT_JOBS": "bad"}, clear=False):
            with mock.patch.object(gate_run, "_run_lane", side_effect=_fake_run_lane), redirect_stdout(io.StringIO()):
                rc = gate_run.main(["--lane", "boundary"])
        self.assertEqual(rc, 0)
        self.assertEqual(called, ["boundary"])

    def test_noncore_scenarios_lane_invokes_non_core_flag_while_scenarios_stays_full(self) -> None:
        captured: list[list[str]] = []

        def _fake_subprocess_run(cmd, *, cwd, env, check):
            captured.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch.object(gate_run.subprocess, "run", side_effect=_fake_subprocess_run), redirect_stdout(io.StringIO()):
            rc = gate_run.main(["--lane", "noncore-scenarios", "--lane", "scenarios", "--cold-spawn"])
        self.assertEqual(rc, 0)
        self.assertEqual(
            captured,
            [
                [sys.executable, str(gate_run.SCENARIOS_SCRIPT), "--non-core", "--cold-spawn"],
                [sys.executable, str(gate_run.SCENARIOS_SCRIPT), "--cold-spawn"],
            ],
        )

    def test_fast_profile_runs_offline_health_observe_without_changing_exit_code(self) -> None:
        observed_seconds: list[float] = []

        def _fake_run_lane(lane: str, **_kwargs):
            return gate_run.LaneResult(lane=lane, passed=True, elapsed_s=1.25, detail="ok")

        def _fake_observe(*, repo_root, fast_seconds=None, **_kwargs):
            observed_seconds.append(float(fast_seconds))
            return 0, {"status": "due"}, "WARNING: health-check due (triggers=cadence_prs)"

        stdout_buf = io.StringIO()
        with (
            mock.patch.object(gate_run, "_run_lane", side_effect=_fake_run_lane),
            mock.patch("gate.health_gate.observe_health", side_effect=_fake_observe),
            redirect_stdout(stdout_buf),
        ):
            rc = gate_run.main(["fast"])
        self.assertEqual(rc, 0)
        self.assertEqual(observed_seconds, [5.0])
        self.assertIn("WARNING: health-check due", stdout_buf.getvalue())

        # Failing lane must stay rc=1 even when observe succeeds, and observe raising must not alter rc=0
        def _failing_lane(lane: str, **_kwargs):
            return gate_run.LaneResult(lane=lane, passed=(lane != "unit"), elapsed_s=0.5, detail="fail")

        with (
            mock.patch.object(gate_run, "_run_lane", side_effect=_failing_lane),
            mock.patch("gate.health_gate.observe_health", side_effect=_fake_observe),
            redirect_stdout(io.StringIO()),
        ):
            rc_fail = gate_run.main(["fast"])
        self.assertEqual(rc_fail, 1)

        stderr_buf = io.StringIO()
        with (
            mock.patch.object(gate_run, "_run_lane", side_effect=_fake_run_lane),
            mock.patch("gate.health_gate.observe_health", side_effect=RuntimeError("boom")),
            redirect_stdout(io.StringIO()),
            redirect_stderr(stderr_buf),
        ):
            rc_err = gate_run.main(["fast"])
        self.assertEqual(rc_err, 0)
        self.assertIn("WARNING: health-check observe failed: boom", stderr_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
