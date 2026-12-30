"""Unit tests for local gate profile and exhaustive worker-count capping."""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from gate import run as gate_run
from gate.exhaustive import explore
from xxn_lite_loop.store import FakeForge


class TestExploreCanonical(unittest.TestCase):
    def test_pr_head_event_time_does_not_split_equivalent_states(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            forge = FakeForge(Path(home) / "forge.json")
            issue = forge.create_issue(explore.REPO, "demo", "", explore.OWNER)

            def digest(head: str, stamp: str) -> str:
                forge.set_pr(issue["ref"], "3.1#1", pr_id=f"{explore.REPO}#2",
                             head=head, head_event_at=stamp)
                return explore.canonical(forge, home, issue["ref"])

            first = digest("a" * 40, "2026-12-01T00:00:00Z")
            self.assertEqual(first, digest("a" * 40, "2026-12-01T00:00:01Z"))
            self.assertNotEqual(first, digest("b" * 40, "2026-12-01T00:00:01Z"))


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

        with mock.patch.object(gate_run.subprocess, "run", side_effect=_fake_subprocess_run), redirect_stdout(io.StringIO()):
            self.assertEqual(gate_run.main(["--lane", "unit", "--unit-jobs", "8"]), 0)
        self.assertEqual(captured[-1][0][-2:], ["--jobs", "8"])

    def test_invalid_unit_jobs_cli_or_env_exits_2_without_blocking_other_lanes(self) -> None:
        for bad in ("0", "9", "-1"):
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


def _wait_for_path(path: Path, *, timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.exists():
            return True
        time.sleep(0.01)
    return path.exists()


def _wait_for_text(path: Path, needle: str, *, timeout_s: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.exists():
            try:
                if needle in path.read_text(encoding="utf-8", errors="replace"):
                    return True
            except OSError:
                pass
        time.sleep(0.01)
    return path.exists() and needle in path.read_text(encoding="utf-8", errors="replace")


def _base_child_env(target: Path, *, held_lock: str | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env[gate_run.LOCK_TARGET_ENV] = str(target)
    if held_lock is None:
        env.pop(gate_run.HELD_LOCK_ENV, None)
    else:
        env[gate_run.HELD_LOCK_ENV] = held_lock
    return env


class TestGateRunWorktreeLock(unittest.TestCase):
    def test_lock_path_canonicalizes_target_and_uses_system_tempdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worktree = root / "wt-alpha"
            sub = worktree / "nested"
            sub.mkdir(parents=True)

            canonical = gate_run._canonical_worktree_path(worktree)
            expected_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
            self.assertEqual(gate_run._worktree_lock_hash(canonical), expected_hash)
            self.assertEqual(
                gate_run._worktree_lock_path(expected_hash),
                Path(tempfile.gettempdir()) / f"xxn-lite-loop-gate-{expected_hash}.lock",
            )

            for variant in (worktree, worktree / ".", sub / ".."):
                with self.subTest(variant=str(variant)):
                    var_hash = gate_run._worktree_lock_hash(gate_run._canonical_worktree_path(variant))
                    self.assertEqual(var_hash, expected_hash)

            if os.name != "nt":
                link = root / "wt-link"
                link.symlink_to(worktree, target_is_directory=True)
                self.assertEqual(
                    gate_run._worktree_lock_hash(gate_run._canonical_worktree_path(link)),
                    expected_hash,
                )

            self.assertEqual(
                gate_run._resolve_lock_target(env={gate_run.LOCK_TARGET_ENV: f"  {worktree}  "}),
                worktree,
            )
            self.assertEqual(
                gate_run._resolve_lock_target(env={gate_run.LOCK_TARGET_ENV: "   "}),
                gate_run.REPO_ROOT,
            )

    def _run_serialized_pair_and_assert(self, target_1: Path, target_2: Path, worktree: Path) -> None:
        worker_code = """
import json, os, sys, time
from pathlib import Path
from unittest import mock
from gate import run as gate_run

out_file = Path(sys.argv[1])
entered_file = Path(sys.argv[2])
exited_file = Path(sys.argv[3])
release_file = Path(sys.argv[4]) if sys.argv[4] else None
peer_exited_file = Path(sys.argv[5]) if sys.argv[5] else None
record = {}

def _fake_lane(lane, **_kwargs):
    record["peer_exited_before_enter"] = peer_exited_file.exists() if peer_exited_file else None
    record["held_lock_env"] = os.environ.get(gate_run.HELD_LOCK_ENV)
    record["enter"] = time.monotonic()
    entered_file.write_text("entered", encoding="utf-8")
    if release_file is not None:
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not release_file.exists():
            time.sleep(0.01)
    record["exit"] = time.monotonic()
    exited_file.write_text("exited", encoding="utf-8")
    return gate_run.LaneResult(lane=lane, passed=True, elapsed_s=0.01, detail="ok")

with mock.patch.object(gate_run, "_run_lane", side_effect=_fake_lane):
    rc = gate_run.main(["--lane", "boundary"])
record["rc"] = rc
out_file.write_text(json.dumps(record), encoding="utf-8")
raise SystemExit(rc)
"""
        with tempfile.TemporaryDirectory() as coord_tmp:
            coord = Path(coord_tmp)
            expected_hash = gate_run._worktree_lock_hash(gate_run._canonical_worktree_path(worktree))
            lock_path = gate_run._worktree_lock_path(expected_hash)
            out1 = coord / "p1.json"
            out2 = coord / "p2.json"
            p1_entered = coord / "p1.entered"
            p1_exited = coord / "p1.exited"
            p1_release = coord / "p1.release"
            p2_entered = coord / "p2.entered"
            p2_exited = coord / "p2.exited"
            p2_stderr_path = coord / "p2.stderr"

            p1 = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    worker_code,
                    str(out1),
                    str(p1_entered),
                    str(p1_exited),
                    str(p1_release),
                    "",
                ],
                cwd=str(gate_run.REPO_ROOT),
                env=_base_child_env(target_1),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            p2: subprocess.Popen[str] | None = None
            p2_stderr_fh = open(p2_stderr_path, "w", encoding="utf-8")
            try:
                self.assertTrue(_wait_for_path(p1_entered), "first process never entered critical section")
                p2 = subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        worker_code,
                        str(out2),
                        str(p2_entered),
                        str(p2_exited),
                        "",
                        str(p1_exited),
                    ],
                    cwd=str(gate_run.REPO_ROOT),
                    env=_base_child_env(target_2),
                    stdout=subprocess.PIPE,
                    stderr=p2_stderr_fh,
                    text=True,
                    encoding="utf-8",
                )
                self.assertTrue(
                    _wait_for_text(p2_stderr_path, "waiting for worktree lock"),
                    "second process did not enter wait state while first process held lock",
                )
                self.assertIsNone(p2.poll(), "second process exited before first process released lock")
                self.assertFalse(p2_entered.exists(), "second process entered critical section while lock was held")
                p1_release.write_text("release", encoding="utf-8")
                _, err1 = p1.communicate(timeout=15)
                p2.communicate(timeout=15)
            finally:
                p1_release.write_text("release", encoding="utf-8")
                for proc in (p1, p2):
                    if proc is not None and proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                p2_stderr_fh.close()
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass

            err2 = p2_stderr_path.read_text(encoding="utf-8", errors="replace")
            self.assertEqual(p1.returncode, 0, err1)
            self.assertEqual(p2.returncode, 0, err2)
            r1 = json.loads(out1.read_text(encoding="utf-8"))
            r2 = json.loads(out2.read_text(encoding="utf-8"))
            self.assertEqual(r1["held_lock_env"], expected_hash)
            self.assertEqual(r2["held_lock_env"], expected_hash)
            self.assertTrue(r2["peer_exited_before_enter"])
            self.assertGreaterEqual(r2["enter"], r1["exit"])
            self.assertIn("waiting for worktree lock", err2)

    def test_same_worktree_concurrent_processes_serialize_with_zero_worktree_residue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            worktree = Path(tmp) / "worktree"
            sub = worktree / "sub"
            sub.mkdir(parents=True)
            self._run_serialized_pair_and_assert(worktree, sub / "..", worktree)
            self.assertEqual([p.name for p in worktree.iterdir()], ["sub"])
            self.assertEqual(list(sub.iterdir()), [])

    def test_case_alias_worktree_paths_share_lock_on_case_insensitive_fs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worktree = root / "MixedCaseWorktree"
            worktree.mkdir()
            alias = root / "MIXEDCASEWORKTREE"

            if alias.exists() and os.path.samefile(worktree, alias):
                self.assertEqual(
                    gate_run._canonical_worktree_path(worktree),
                    gate_run._canonical_worktree_path(alias),
                )
                self._run_serialized_pair_and_assert(worktree, alias, worktree)
                self.assertEqual(list(worktree.iterdir()), [])
            else:
                alias.mkdir()
                self.assertNotEqual(
                    gate_run._worktree_lock_hash(gate_run._canonical_worktree_path(worktree)),
                    gate_run._worktree_lock_hash(gate_run._canonical_worktree_path(alias)),
                )

    def test_top_level_cli_runs_concurrently_on_same_worktree_without_residue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            worktree = Path(tmp) / "cli-wt"
            worktree.mkdir()
            expected_hash = gate_run._worktree_lock_hash(gate_run._canonical_worktree_path(worktree))
            lock_path = gate_run._worktree_lock_path(expected_hash)
            cmd = [sys.executable, str(gate_run.REPO_ROOT / "gate" / "run.py"), "--lane", "boundary"]
            env = _base_child_env(worktree)

            p1 = subprocess.Popen(cmd, cwd=str(gate_run.REPO_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
            p2 = subprocess.Popen(cmd, cwd=str(gate_run.REPO_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
            try:
                out1, err1 = p1.communicate(timeout=20)
                out2, err2 = p2.communicate(timeout=20)
                self.assertTrue(lock_path.exists())
                self.assertEqual(lock_path.parent, Path(tempfile.gettempdir()))
            finally:
                for proc in (p1, p2):
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass

            self.assertEqual(p1.returncode, 0, out1 + err1)
            self.assertEqual(p2.returncode, 0, out2 + err2)
            self.assertEqual(list(worktree.iterdir()), [])

    def test_different_worktrees_run_in_parallel_without_blocking(self) -> None:
        worker_code = """
import json, sys, time
from pathlib import Path
from unittest import mock
from gate import run as gate_run

out_file = Path(sys.argv[1])
my_ready = Path(sys.argv[2])
peer_ready = Path(sys.argv[3])
record = {}

def _fake_lane(lane, **_kwargs):
    record["enter"] = time.monotonic()
    my_ready.write_text("ready", encoding="utf-8")
    deadline = time.monotonic() + 8.0
    saw_peer = False
    while time.monotonic() < deadline:
        if peer_ready.exists():
            saw_peer = True
            break
        time.sleep(0.01)
    time.sleep(0.05)
    record["exit"] = time.monotonic()
    record["saw_peer_inside_lock"] = saw_peer
    return gate_run.LaneResult(lane=lane, passed=saw_peer, elapsed_s=0.01, detail="ok" if saw_peer else "timeout")

with mock.patch.object(gate_run, "_run_lane", side_effect=_fake_lane):
    rc = gate_run.main(["--lane", "boundary"])
record["rc"] = rc
out_file.write_text(json.dumps(record), encoding="utf-8")
raise SystemExit(rc)
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wt_a = root / "wt-a"
            wt_b = root / "wt-b"
            coord = root / "coord"
            wt_a.mkdir()
            wt_b.mkdir()
            coord.mkdir()

            lock_a = gate_run._worktree_lock_path(gate_run._worktree_lock_hash(gate_run._canonical_worktree_path(wt_a)))
            lock_b = gate_run._worktree_lock_path(gate_run._worktree_lock_hash(gate_run._canonical_worktree_path(wt_b)))
            out_a = coord / "a.json"
            out_b = coord / "b.json"
            ready_a = coord / "ready-a"
            ready_b = coord / "ready-b"

            pa = subprocess.Popen(
                [sys.executable, "-c", worker_code, str(out_a), str(ready_a), str(ready_b)],
                cwd=str(gate_run.REPO_ROOT),
                env=_base_child_env(wt_a),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            pb = subprocess.Popen(
                [sys.executable, "-c", worker_code, str(out_b), str(ready_b), str(ready_a)],
                cwd=str(gate_run.REPO_ROOT),
                env=_base_child_env(wt_b),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            try:
                _, err_a = pa.communicate(timeout=15)
                _, err_b = pb.communicate(timeout=15)
            finally:
                for proc in (pa, pb):
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                for lp in (lock_a, lock_b):
                    try:
                        lp.unlink(missing_ok=True)
                    except OSError:
                        pass

            self.assertEqual(pa.returncode, 0, err_a)
            self.assertEqual(pb.returncode, 0, err_b)
            ra = json.loads(out_a.read_text(encoding="utf-8"))
            rb = json.loads(out_b.read_text(encoding="utf-8"))
            self.assertTrue(ra["saw_peer_inside_lock"])
            self.assertTrue(rb["saw_peer_inside_lock"])
            self.assertLess(max(ra["enter"], rb["enter"]), min(ra["exit"], rb["exit"]))
            self.assertEqual(list(wt_a.iterdir()), [])
            self.assertEqual(list(wt_b.iterdir()), [])

    def test_held_lock_reentrancy_and_list_or_invalid_args_bypass_blocking(self) -> None:
        holder_code = """
import sys, time
from pathlib import Path
from gate import run as gate_run

locked_file = Path(sys.argv[1])
release_file = Path(sys.argv[2])
with gate_run._worktree_gate_lock():
    locked_file.write_text("locked", encoding="utf-8")
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline and not release_file.exists():
        time.sleep(0.01)
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worktree = root / "held-wt"
            coord = root / "coord"
            worktree.mkdir()
            coord.mkdir()
            locked_file = coord / "locked"
            release_file = coord / "release"
            expected_hash = gate_run._worktree_lock_hash(gate_run._canonical_worktree_path(worktree))
            lock_path = gate_run._worktree_lock_path(expected_hash)

            holder = subprocess.Popen(
                [sys.executable, "-c", holder_code, str(locked_file), str(release_file)],
                cwd=str(gate_run.REPO_ROOT),
                env=_base_child_env(worktree),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            try:
                self.assertTrue(_wait_for_path(locked_file), "holder failed to acquire lock")

                with mock.patch.dict(
                    os.environ,
                    {gate_run.LOCK_TARGET_ENV: str(worktree), gate_run.HELD_LOCK_ENV: expected_hash},
                    clear=False,
                ):
                    with (
                        mock.patch.object(
                            gate_run,
                            "_run_lane",
                            return_value=gate_run.LaneResult("boundary", True, 0.01, "ok"),
                        ),
                        redirect_stdout(io.StringIO()),
                    ):
                        rc_inproc = gate_run.main(["--lane", "boundary"])
                    self.assertEqual(rc_inproc, 0)
                    self.assertEqual(os.environ.get(gate_run.HELD_LOCK_ENV), expected_hash)

                res_child = subprocess.run(
                    [sys.executable, str(gate_run.REPO_ROOT / "gate" / "run.py"), "--lane", "boundary"],
                    cwd=str(gate_run.REPO_ROOT),
                    env=_base_child_env(worktree, held_lock=expected_hash),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=10,
                    check=False,
                )
                self.assertEqual(res_child.returncode, 0, res_child.stderr)

                res_list = subprocess.run(
                    [sys.executable, str(gate_run.REPO_ROOT / "gate" / "run.py"), "--list"],
                    cwd=str(gate_run.REPO_ROOT),
                    env=_base_child_env(worktree, held_lock=None),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=5,
                    check=False,
                )
                self.assertEqual(res_list.returncode, 0, res_list.stderr)
                self.assertIn("fast     -> boundary, unit, checker, core-scenarios", res_list.stdout)

                res_bad = subprocess.run(
                    [sys.executable, str(gate_run.REPO_ROOT / "gate" / "run.py"), "--lane", "unit", "--unit-jobs", "0"],
                    cwd=str(gate_run.REPO_ROOT),
                    env=_base_child_env(worktree, held_lock=None),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=5,
                    check=False,
                )
                self.assertEqual(res_bad.returncode, 2)

                release_file.write_text("go", encoding="utf-8")
                _, holder_err = holder.communicate(timeout=10)
                self.assertEqual(holder.returncode, 0, holder_err)
            finally:
                release_file.write_text("go", encoding="utf-8")
                if holder.poll() is None:
                    holder.kill()
                    holder.wait(timeout=5)
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def test_held_lock_env_exported_to_subprocesses_and_restored_after_exception(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            worktree = Path(tmp) / "env-wt"
            worktree.mkdir()
            expected_hash = gate_run._worktree_lock_hash(gate_run._canonical_worktree_path(worktree))
            lock_path = gate_run._worktree_lock_path(expected_hash)
            captured_envs: list[dict[str, str]] = []

            def _fake_subprocess_run(cmd, *, cwd, env, check):
                captured_envs.append(dict(env))
                return subprocess.CompletedProcess(cmd, 0)

            try:
                with mock.patch.dict(
                    os.environ,
                    {gate_run.LOCK_TARGET_ENV: str(worktree), gate_run.HELD_LOCK_ENV: "0000000000000000"},
                    clear=False,
                ):
                    with (
                        mock.patch.object(gate_run.subprocess, "run", side_effect=_fake_subprocess_run),
                        redirect_stdout(io.StringIO()),
                    ):
                        rc = gate_run.main(["--lane", "unit", "--unit-jobs", "1"])
                    self.assertEqual(rc, 0)
                    self.assertEqual(captured_envs[-1].get(gate_run.HELD_LOCK_ENV), expected_hash)
                    self.assertEqual(os.environ.get(gate_run.HELD_LOCK_ENV), "0000000000000000")

                    with self.assertRaises(RuntimeError):
                        with gate_run._worktree_gate_lock(worktree) as lock_info:
                            self.assertFalse(lock_info.reentrant)
                            self.assertEqual(os.environ.get(gate_run.HELD_LOCK_ENV), expected_hash)
                            raise RuntimeError("boom")
                    self.assertEqual(os.environ.get(gate_run.HELD_LOCK_ENV), "0000000000000000")
            finally:
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def test_posix_flock_and_windows_msvcrt_lock_contracts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            posix_calls: list[int] = []

            def _fake_flock(_fd: int, flags: int) -> None:
                posix_calls.append(flags)
                if flags == (2 | 4):
                    raise BlockingIOError(errno.EAGAIN, "busy")

            fake_fcntl = types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=_fake_flock)
            posix_fd = os.open(str(root / "posix.lock"), os.O_RDWR | os.O_CREAT, 0o666)
            stderr_buf = io.StringIO()
            try:
                with (
                    mock.patch.object(gate_run.os, "name", "posix"),
                    mock.patch.object(gate_run, "fcntl", fake_fcntl, create=True),
                    redirect_stderr(stderr_buf),
                ):
                    gate_run._acquire_os_lock(posix_fd, lock_path=root / "posix.lock")
                    gate_run._release_os_lock(posix_fd)
            finally:
                os.close(posix_fd)
            self.assertEqual(posix_calls, [6, 2, 8])
            self.assertIn("waiting for worktree lock", stderr_buf.getvalue())

            def _bad_flock(_fd: int, _flags: int) -> None:
                raise OSError(errno.EBADF, "bad fd")

            bad_fcntl = types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=_bad_flock)
            posix_fd2 = os.open(str(root / "posix-err.lock"), os.O_RDWR | os.O_CREAT, 0o666)
            try:
                with (
                    mock.patch.object(gate_run.os, "name", "posix"),
                    mock.patch.object(gate_run, "fcntl", bad_fcntl, create=True),
                ):
                    with self.assertRaises(OSError) as ctx:
                        gate_run._acquire_os_lock(posix_fd2, lock_path=root / "posix-err.lock")
                    self.assertEqual(ctx.exception.errno, errno.EBADF)
            finally:
                os.close(posix_fd2)

            win_calls: list[tuple[int, int]] = []
            win_attempts = {"count": 0}

            def _fake_locking(_fd: int, mode: int, nbytes: int) -> None:
                win_calls.append((mode, nbytes))
                if mode == 2:
                    win_attempts["count"] += 1
                    if win_attempts["count"] == 1:
                        raise OSError(errno.EACCES, "locked")
                    if win_attempts["count"] == 2:
                        raise OSError(errno.EDEADLK, "deadlock retry")

            fake_msvcrt = types.SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=_fake_locking)
            win_fd = os.open(str(root / "win.lock"), os.O_RDWR | os.O_CREAT, 0o666)
            win_stderr = io.StringIO()
            try:
                with (
                    mock.patch.object(gate_run.os, "name", "nt"),
                    mock.patch.object(gate_run, "msvcrt", fake_msvcrt, create=True),
                    mock.patch.object(gate_run.time, "sleep") as mock_sleep,
                    redirect_stderr(win_stderr),
                ):
                    gate_run._acquire_os_lock(win_fd, lock_path=root / "win.lock", poll_interval=0.01)
                    gate_run._release_os_lock(win_fd)
            finally:
                os.close(win_fd)
            self.assertEqual(win_calls, [(2, 1), (2, 1), (2, 1), (0, 1)])
            self.assertEqual(mock_sleep.call_count, 2)
            self.assertEqual(win_stderr.getvalue().count("waiting for worktree lock"), 1)

            def _bad_locking(_fd: int, _mode: int, _nbytes: int) -> None:
                raise OSError(errno.EBADF, "bad fd")

            bad_msvcrt = types.SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=_bad_locking)
            win_fd2 = os.open(str(root / "win-err.lock"), os.O_RDWR | os.O_CREAT, 0o666)
            try:
                with (
                    mock.patch.object(gate_run.os, "name", "nt"),
                    mock.patch.object(gate_run, "msvcrt", bad_msvcrt, create=True),
                ):
                    with self.assertRaises(OSError) as ctx_win:
                        gate_run._acquire_os_lock(win_fd2, lock_path=root / "win-err.lock", poll_interval=0.01)
                    self.assertEqual(ctx_win.exception.errno, errno.EBADF)
            finally:
                os.close(win_fd2)


if __name__ == "__main__":
    unittest.main()
