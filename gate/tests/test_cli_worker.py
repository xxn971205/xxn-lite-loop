"""Unit and anti-contamination regression tests for the rotating CLI worker."""

from __future__ import annotations

import ast
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from gate import cli_worker

_TEST_ENTRYPOINT = "gate.tests.test_cli_worker:_test_cli_entrypoint"


def _test_cli_entrypoint(argv: list[str]) -> object:
    """Synthetic CLI entrypoint injected via `--entrypoint` for protocol & isolation tests."""
    if not argv:
        print("empty")
        return 0

    mode = argv[0]
    if mode == "echo":
        payload = {
            "argv": argv,
            "sys_argv": list(sys.argv),
            "cwd": os.getcwd(),
            "stdin": sys.stdin.read(),
            "pid": os.getpid(),
            "env_subset": {
                k: os.environ.get(k)
                for k in ("TEST_VAR_A", "TEST_VAR_B", "TEST_ONLY_ONCE", "XXN_LOOP_HOME")
            },
        }
        print(json.dumps(payload, ensure_ascii=False))
        return 0

    if mode == "return-none":
        print("ret-none")
        return None

    if mode == "return-bool":
        return argv[1] == "true"

    if mode == "return-int":
        return int(argv[1])

    if mode == "return-str":
        return argv[1]

    if mode == "sysexit":
        kind = argv[1]
        if kind == "none":
            raise SystemExit(None)
        if kind == "int":
            raise SystemExit(int(argv[2]))
        if kind == "str":
            raise SystemExit(argv[2])
        if kind == "bool":
            raise SystemExit(argv[2] == "true")
        raise SystemExit(0)

    if mode == "raise":
        raise RuntimeError(f"boom:{argv[1] if len(argv) > 1 else 'err'}")

    if mode == "large-utf8":
        repeats = int(argv[1])
        chunk = "中文测试输出-🚀-0123456789\n"
        sys.stdout.write(chunk * repeats)
        sys.stderr.write(("告警日志-中文-⚠️\n") * repeats)
        return 0

    if mode == "sleep":
        time.sleep(float(argv[1]))
        print("slept")
        return 0

    if mode == "os-exit":
        code = int(argv[1])
        os.write(2, f"hard-exit-{code}\n".encode("utf-8"))
        os._exit(code)

    if mode == "corrupt-fd1":
        os.write(1, b'NOT_JSON\n{"id":999,"rc":0,"stdout":"hijack"}\n\x00\xff')
        sys.stdout.write('{"broken": [1, 2\nplain-line\n}\n')
        sys.stderr.write("stderr-line\n")
        return 0

    print(f"unknown mode: {mode}", file=sys.stderr)
    return 2


def _pid_is_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_pid_exited(pid: int, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_is_alive(pid):
            return True
        time.sleep(0.02)
    return not _pid_is_alive(pid)


class TestCliWorkerBoundaryAndConfig(unittest.TestCase):
    def test_cli_worker_module_has_zero_xxn_lite_loop_imports(self) -> None:
        source = cli_worker.WORKER_SCRIPT.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(cli_worker.WORKER_SCRIPT))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotEqual(alias.name.split(".", 1)[0], "xxn_lite_loop")
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotEqual(node.module.split(".", 1)[0], "xxn_lite_loop")

    def test_only_ambient_runtime_overrides_are_scrubbed(self) -> None:
        controls = {"LOOP_UNIT_JOBS": "3", "LOOP_GATE_COLD_SPAWN": "1", "_LOOP_GATE_HELD_LOCK": "held"}
        polluted = dict.fromkeys(("xxn_Loop_future", "loop_store", "Loop_Config", "LOOP_FORGE", "LOOP_CWD"), "x")
        self.assertEqual(cli_worker.scrub_hermetic_env({**controls, **polluted}), controls)
        with mock.patch.dict(os.environ, XXN_LOOP_HOME="ambient"):
            for cold in (False, True):
                with cli_worker.RotatingCliWorker(entrypoint=_TEST_ENTRYPOINT, cold_spawn=cold) as worker:
                    explicit = {**os.environ, "XXN_LOOP_HOME": "fixture"}
                    for env, expected in ((None, None), (explicit, "fixture"), (None, None)):
                        reply = worker.run(["echo"], env=env)
                        self.assertEqual(reply.returncode, 0, reply.stderr)
                        self.assertEqual(json.loads(reply.stdout)["env_subset"]["XXN_LOOP_HOME"], expected)

    def test_config_parsers(self) -> None:
        self.assertFalse(cli_worker.is_cold_spawn_enabled(False, env={}))
        self.assertTrue(cli_worker.is_cold_spawn_enabled(True, env={}))
        for val in ("1", "true", "TRUE", "yes", "on", " On "):
            self.assertTrue(cli_worker.is_cold_spawn_enabled(False, env={"LOOP_GATE_COLD_SPAWN": val}))
        for val in ("", "0", "false", "no", "off"):
            self.assertFalse(cli_worker.is_cold_spawn_enabled(False, env={"LOOP_GATE_COLD_SPAWN": val}))

        self.assertEqual(cli_worker.resolve_max_calls(env={}), 200)
        self.assertEqual(cli_worker.resolve_max_calls(env={"LOOP_CLI_WORKER_MAX_CALLS": " 42 "}), 42)
        self.assertEqual(cli_worker.resolve_max_calls(7, env={"LOOP_CLI_WORKER_MAX_CALLS": "bad"}), 7)
        for bad in ("0", "-5", "abc", "1.5"):
            with self.assertRaises(ValueError):
                cli_worker.resolve_max_calls(env={"LOOP_CLI_WORKER_MAX_CALLS": bad})
        for bad_arg in (0, -1, True):
            with self.assertRaises(ValueError):
                cli_worker.resolve_max_calls(bad_arg)


class TestRotatingCliWorkerProtocol(unittest.TestCase):
    def test_exit_codes_sysexit_and_uncaught_exception_keep_worker_healthy(self) -> None:
        with cli_worker.RotatingCliWorker(entrypoint=_TEST_ENTRYPOINT, max_calls=20, cold_spawn=False) as worker:
            r_none = worker.run(["return-none"])
            self.assertEqual(r_none.returncode, 0)
            self.assertEqual(r_none.stdout.strip(), "ret-none")
            first_pid = worker.last_pid
            self.assertIsNotNone(first_pid)

            self.assertEqual(worker.run(["return-bool", "false"]).returncode, 0)
            self.assertEqual(worker.run(["return-bool", "true"]).returncode, 1)
            self.assertEqual(worker.run(["return-int", "7"]).returncode, 7)

            r_str = worker.run(["return-str", "custom-return-msg"])
            self.assertEqual(r_str.returncode, 1)
            self.assertIn("custom-return-msg", r_str.stderr)

            self.assertEqual(worker.run(["sysexit", "none"]).returncode, 0)
            self.assertEqual(worker.run(["sysexit", "int", "9"]).returncode, 9)
            self.assertEqual(worker.run(["sysexit", "bool", "true"]).returncode, 1)

            r_se_str = worker.run(["sysexit", "str", "sysexit-text-error"])
            self.assertEqual(r_se_str.returncode, 1)
            self.assertIn("sysexit-text-error", r_se_str.stderr)

            r_exc = worker.run(["raise", "unhandled"])
            self.assertEqual(r_exc.returncode, 1)
            self.assertIn("Traceback (most recent call last):", r_exc.stderr)
            self.assertIn("RuntimeError: boom:unhandled", r_exc.stderr)

            r_after = worker.run(["echo", "still-alive"], stdin="hello-stdin")
            self.assertEqual(r_after.returncode, 0)
            data = json.loads(r_after.stdout)
            self.assertEqual(data["pid"], first_pid)
            self.assertEqual(data["stdin"], "hello-stdin")
            self.assertEqual(data["sys_argv"], ["loop", "echo", "still-alive"])

    def test_large_utf8_stdout_and_stderr_no_truncation_or_deadlock(self) -> None:
        repeats = 6000
        expected_out = "中文测试输出-🚀-0123456789\n" * repeats
        expected_err = "告警日志-中文-⚠️\n" * repeats
        self.assertGreater(len(expected_out.encode("utf-8")), 128 * 1024)
        self.assertGreater(len(expected_err.encode("utf-8")), 128 * 1024)

        with cli_worker.RotatingCliWorker(entrypoint=_TEST_ENTRYPOINT, max_calls=10, cold_spawn=False) as worker:
            res = worker.run(["large-utf8", str(repeats)], timeout=10.0)
            self.assertEqual(res.returncode, 0)
            self.assertEqual(res.stdout, expected_out)
            self.assertEqual(res.stderr, expected_err)

    def test_cwd_and_env_isolation_plus_windows_case_insensitive_sync(self) -> None:
        win_env = {"Path": "C:\\Old", "KEEP_ME": "1", "RemoveMe": "gone", "MixedCase": "old"}
        cli_worker._sync_environ(
            {"PATH": "C:\\New", "keep_me": "2", "ADDED_KEY": "yes", "mixedcase": "new"},
            environ=win_env,
            is_windows=True,
        )
        self.assertEqual(
            win_env,
            {"PATH": "C:\\New", "keep_me": "2", "ADDED_KEY": "yes", "mixedcase": "new"},
        )

        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2:
            with cli_worker.RotatingCliWorker(entrypoint=_TEST_ENTRYPOINT, max_calls=10, cold_spawn=False) as worker:
                env1 = {**os.environ, "TEST_VAR_A": "alpha", "TEST_ONLY_ONCE": "present"}
                env1.pop("TEST_VAR_B", None)
                r1 = worker.run(["echo"], cwd=td1, env=env1)
                d1 = json.loads(r1.stdout)
                self.assertEqual(os.path.realpath(d1["cwd"]), os.path.realpath(td1))
                self.assertEqual(d1["env_subset"]["TEST_VAR_A"], "alpha")
                self.assertEqual(d1["env_subset"]["TEST_ONLY_ONCE"], "present")
                self.assertIsNone(d1["env_subset"]["TEST_VAR_B"])

                env2 = {**os.environ, "TEST_VAR_A": "beta", "TEST_VAR_B": "second"}
                env2.pop("TEST_ONLY_ONCE", None)
                r2 = worker.run(["echo"], cwd=td2, env=env2)
                d2 = json.loads(r2.stdout)
                self.assertEqual(d2["pid"], d1["pid"])
                self.assertEqual(os.path.realpath(d2["cwd"]), os.path.realpath(td2))
                self.assertEqual(d2["env_subset"]["TEST_VAR_A"], "beta")
                self.assertEqual(d2["env_subset"]["TEST_VAR_B"], "second")
                self.assertIsNone(d2["env_subset"]["TEST_ONLY_ONCE"])

    def test_chdir_released_immediately_for_rmtree_and_missing_cwd_raises_oserror(self) -> None:
        ephemeral = Path(tempfile.mkdtemp(prefix="loop_worker_rmtree_"))
        missing_dir = ephemeral / "never-created-dir"
        try:
            with cli_worker.RotatingCliWorker(entrypoint=_TEST_ENTRYPOINT, max_calls=10, cold_spawn=False) as worker:
                r1 = worker.run(["echo"], cwd=ephemeral)
                self.assertEqual(r1.returncode, 0)
                pid1 = json.loads(r1.stdout)["pid"]

                # Worker is still alive, yet ephemeral directory can be removed immediately (Windows lock safety)
                shutil.rmtree(ephemeral)
                self.assertFalse(ephemeral.exists())

                with self.assertRaises(OSError):
                    worker.run(["echo"], cwd=missing_dir)

                r2 = worker.run(["echo"], cwd=cli_worker.REPO_ROOT)
                self.assertEqual(r2.returncode, 0)
                self.assertEqual(json.loads(r2.stdout)["pid"], pid1)
        finally:
            if ephemeral.exists():
                shutil.rmtree(ephemeral, ignore_errors=True)

    def test_rotation_switches_pid_and_exits_previous_worker(self) -> None:
        with cli_worker.RotatingCliWorker(entrypoint=_TEST_ENTRYPOINT, max_calls=3, cold_spawn=False) as worker:
            pids = []
            for idx in range(4):
                res = worker.run(["echo", str(idx)])
                self.assertEqual(res.returncode, 0)
                pids.append(json.loads(res.stdout)["pid"])
                if idx == 2:
                    self.assertTrue(_wait_pid_exited(pids[0]), f"old worker pid={pids[0]} still alive after rotation")

            self.assertEqual(pids[0], pids[1])
            self.assertEqual(pids[1], pids[2])
            self.assertNotEqual(pids[2], pids[3])
            self.assertTrue(_wait_pid_exited(pids[0]))

    def test_timeout_kills_old_worker_and_auto_restarts(self) -> None:
        with cli_worker.RotatingCliWorker(entrypoint=_TEST_ENTRYPOINT, max_calls=10, cold_spawn=False) as worker:
            r1 = worker.run(["echo", "before-timeout"])
            old_pid = json.loads(r1.stdout)["pid"]

            with self.assertRaises(subprocess.TimeoutExpired):
                worker.run(["sleep", "5.0"], timeout=0.25)

            self.assertTrue(_wait_pid_exited(old_pid), f"timed out worker pid={old_pid} was not killed")

            r2 = worker.run(["echo", "after-timeout"])
            self.assertEqual(r2.returncode, 0)
            new_pid = json.loads(r2.stdout)["pid"]
            self.assertNotEqual(new_pid, old_pid)

    def test_unexpected_os_exit_returns_exit_code_and_auto_restarts(self) -> None:
        with cli_worker.RotatingCliWorker(entrypoint=_TEST_ENTRYPOINT, max_calls=10, cold_spawn=False) as worker:
            r1 = worker.run(["echo", "before-crash"])
            old_pid = json.loads(r1.stdout)["pid"]

            r_crash = worker.run(["os-exit", "13"])
            self.assertEqual(r_crash.returncode, 13)
            self.assertEqual(r_crash.stdout, "")
            self.assertIn("hard-exit-13", r_crash.stderr)
            self.assertTrue(_wait_pid_exited(old_pid))

            r2 = worker.run(["echo", "after-crash"])
            self.assertEqual(r2.returncode, 0)
            new_pid = json.loads(r2.stdout)["pid"]
            self.assertNotEqual(new_pid, old_pid)

    def test_protocol_fd_physically_isolated_from_stdout_and_fd1(self) -> None:
        with cli_worker.RotatingCliWorker(entrypoint=_TEST_ENTRYPOINT, max_calls=10, cold_spawn=False) as worker:
            r1 = worker.run(["corrupt-fd1"])
            self.assertEqual(r1.returncode, 0)
            self.assertEqual(r1.stdout, '{"broken": [1, 2\nplain-line\n}\n')
            self.assertEqual(r1.stderr, "stderr-line\n")
            pid1 = worker.last_pid

            r2 = worker.run(["echo", "after-corrupt"])
            self.assertEqual(r2.returncode, 0)
            self.assertEqual(json.loads(r2.stdout)["pid"], pid1)

    def test_relative_cwd_resolves_against_caller_cwd_in_both_modes(self) -> None:
        from gate.exhaustive import explore

        orig_cwd = os.getcwd()
        with tempfile.TemporaryDirectory(prefix="loop_rel_cwd_") as td:
            base = Path(td)
            sub = base / "nested_sub_only_here"
            sub.mkdir()
            expected = os.path.realpath(str(sub))
            os.chdir(base)
            try:
                for cold in (True, False):
                    with self.subTest(client="RotatingCliWorker", cold_spawn=cold):
                        with cli_worker.RotatingCliWorker(
                            entrypoint=_TEST_ENTRYPOINT,
                            max_calls=10,
                            cold_spawn=cold,
                        ) as worker:
                            res = worker.run(["echo", "rel"], cwd="nested_sub_only_here")
                            self.assertEqual(res.returncode, 0, res.stderr)
                            self.assertEqual(os.path.realpath(json.loads(res.stdout)["cwd"]), expected)

                    with self.subTest(client="_ExploreCliWorker", cold_spawn=cold):
                        exp_worker = explore._ExploreCliWorker(
                            entrypoint=_TEST_ENTRYPOINT,
                            max_calls=10,
                            cold_spawn=cold,
                        )
                        try:
                            res = exp_worker.run(
                                ["echo", "rel"],
                                cwd="nested_sub_only_here",
                                env={**os.environ, "PYTHONUTF8": "1"},
                                timeout=5.0,
                            )
                            self.assertEqual(res.returncode, 0, res.stderr)
                            self.assertEqual(os.path.realpath(json.loads(res.stdout)["cwd"]), expected)
                        finally:
                            exp_worker.close()

                # Dotdot segments must NOT be lexically collapsed before OS chdir on POSIX
                if os.name != "nt":
                    plain_file = base / "regular_file.txt"
                    plain_file.write_text("x", encoding="utf-8")
                    bad_dotdot = os.path.join(str(plain_file), "..")
                    with cli_worker.RotatingCliWorker(entrypoint=_TEST_ENTRYPOINT, max_calls=10, cold_spawn=False) as w:
                        with self.assertRaises(OSError):
                            w.run(["echo", "bad-dotdot"], cwd=bad_dotdot)
                    exp_w = explore._ExploreCliWorker(entrypoint=_TEST_ENTRYPOINT, max_calls=10, cold_spawn=False)
                    try:
                        with self.assertRaises(OSError):
                            exp_w.run(
                                ["echo", "bad-dotdot"],
                                cwd=bad_dotdot,
                                env={**os.environ, "PYTHONUTF8": "1"},
                                timeout=5.0,
                            )
                    finally:
                        exp_w.close()

                    target_parent = base / "real_parent"
                    target_child = target_parent / "real_child"
                    target_child.mkdir(parents=True)
                    sym_link = base / "sym_to_child"
                    sym_link.symlink_to(target_child)
                    sym_dotdot = os.path.join(str(sym_link), "..")
                    expected_parent = os.path.realpath(str(target_parent))
                    with cli_worker.RotatingCliWorker(entrypoint=_TEST_ENTRYPOINT, max_calls=10, cold_spawn=False) as w:
                        res = w.run(["echo", "sym-dotdot"], cwd=sym_dotdot)
                        self.assertEqual(res.returncode, 0, res.stderr)
                        self.assertEqual(os.path.realpath(json.loads(res.stdout)["cwd"]), expected_parent)
                    exp_w2 = explore._ExploreCliWorker(entrypoint=_TEST_ENTRYPOINT, max_calls=10, cold_spawn=False)
                    try:
                        res = exp_w2.run(
                            ["echo", "sym-dotdot"],
                            cwd=sym_dotdot,
                            env={**os.environ, "PYTHONUTF8": "1"},
                            timeout=5.0,
                        )
                        self.assertEqual(res.returncode, 0, res.stderr)
                        self.assertEqual(os.path.realpath(json.loads(res.stdout)["cwd"]), expected_parent)
                    finally:
                        exp_w2.close()
            finally:
                os.chdir(orig_cwd)

    def test_large_request_write_and_startup_respect_timeout_budget(self) -> None:
        from gate.exhaustive import explore

        # 128 KiB env payload exceeds OS pipe buffer so initial write+startup blocks unless deadline-bounded
        big_env = {**os.environ, "LOOP_BIG_PAYLOAD": "X" * (128 * 1024)}

        with cli_worker.RotatingCliWorker(max_calls=10, cold_spawn=False) as worker:
            t0 = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                worker.run(["--help"], cwd=cli_worker.REPO_ROOT, env=big_env, timeout=0.01)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.0)
            if worker.last_pid is not None:
                self.assertTrue(_wait_pid_exited(worker.last_pid))

            ok = worker.run(["--help"], cwd=cli_worker.REPO_ROOT, env=os.environ, timeout=10.0)
            self.assertEqual(ok.returncode, 0, ok.stderr)

        exp_worker = explore._ExploreCliWorker(max_calls=10, cold_spawn=False)
        try:
            t0 = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                exp_worker.run(["--help"], cwd=explore.ROOT, env=big_env, timeout=0.01)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.0)
            if exp_worker.last_pid is not None:
                self.assertTrue(_wait_pid_exited(exp_worker.last_pid))

            ok = exp_worker.run(["--help"], cwd=explore.ROOT, env=os.environ, timeout=10.0)
            self.assertEqual(ok.returncode, 0, ok.stderr)
        finally:
            exp_worker.close()


class TestColdSpawnSwitchesAcrossRunners(unittest.TestCase):
    def test_cli_worker_cold_spawn_spawns_distinct_pids(self) -> None:
        with cli_worker.RotatingCliWorker(entrypoint=_TEST_ENTRYPOINT, cold_spawn=True) as worker:
            p1 = json.loads(worker.run(["echo", "1"]).stdout)["pid"]
            p2 = json.loads(worker.run(["echo", "2"]).stdout)["pid"]
            self.assertNotEqual(p1, p2)

        with mock.patch.dict(os.environ, {"LOOP_GATE_COLD_SPAWN": "1"}, clear=False):
            with cli_worker.RotatingCliWorker(entrypoint=_TEST_ENTRYPOINT) as worker:
                self.assertTrue(worker.cold_spawn)
                p1 = json.loads(worker.run(["echo", "1"]).stdout)["pid"]
                p2 = json.loads(worker.run(["echo", "2"]).stdout)["pid"]
                self.assertNotEqual(p1, p2)

    def test_run_scenarios_cold_spawn_flag_and_env(self) -> None:
        from gate.scenarios import run_scenarios

        observed: list[bool] = []
        real_cls = run_scenarios.RotatingCliWorker

        def _capture_worker(*args, **kwargs):
            observed.append(bool(kwargs.get("cold_spawn")))
            return real_cls(*args, **kwargs)

        with mock.patch.object(run_scenarios, "RotatingCliWorker", side_effect=_capture_worker):
            with redirect_stdout(io.StringIO()):
                rc = run_scenarios.main(["--cold-spawn", "__nonexistent_scenario__"])
        self.assertEqual(rc, 0)
        self.assertEqual(observed, [True])

        observed.clear()
        with mock.patch.dict(os.environ, {"LOOP_GATE_COLD_SPAWN": "1"}, clear=False):
            with mock.patch.object(run_scenarios, "RotatingCliWorker", side_effect=_capture_worker):
                with redirect_stdout(io.StringIO()):
                    rc = run_scenarios.main(["__nonexistent_scenario__"])
        self.assertEqual(rc, 0)
        self.assertEqual(observed, [True])

        # Explicit --cold-spawn must not fail on invalid LOOP_CLI_WORKER_MAX_CALLS
        observed.clear()
        with mock.patch.dict(os.environ, {"LOOP_CLI_WORKER_MAX_CALLS": "bad"}, clear=False):
            with mock.patch.object(run_scenarios, "RotatingCliWorker", side_effect=_capture_worker):
                with redirect_stdout(io.StringIO()):
                    rc = run_scenarios.main(["--cold-spawn", "__nonexistent_scenario__"])
        self.assertEqual(rc, 0)
        self.assertEqual(observed, [True])

    def test_explore_cold_spawn_flag_and_invalid_max_calls_env(self) -> None:
        from gate.exhaustive import explore

        dummy_specs = [types.SimpleNamespace(name="c0", cap=1, depth=1, rollout_cap=1)]
        seen_jobs: list[tuple] = []

        def _fake_run_campaign(job):
            seen_jobs.append(job)
            return {"cut": []}

        with (
            mock.patch.dict(os.environ, {"LOOP_CLI_WORKER_MAX_CALLS": "bad"}, clear=False),
            mock.patch.object(explore, "campaigns", return_value=dummy_specs),
            mock.patch.object(explore, "host_campaigns", return_value=[]),
            mock.patch.object(explore, "patch_campaigns", return_value=[]),
            mock.patch.object(explore, "run_campaign", side_effect=_fake_run_campaign),
            mock.patch.object(explore, "show_result", return_value=False),
        ):
            rc = explore.main(["--jobs", "1", "--seconds", "10", "--cold-spawn"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(seen_jobs), 1)
        self.assertTrue(seen_jobs[0][3])

        seen_jobs.clear()
        with (
            mock.patch.dict(os.environ, {"LOOP_GATE_COLD_SPAWN": "1"}, clear=False),
            mock.patch.object(explore, "campaigns", return_value=dummy_specs),
            mock.patch.object(explore, "host_campaigns", return_value=[]),
            mock.patch.object(explore, "patch_campaigns", return_value=[]),
            mock.patch.object(explore, "run_campaign", side_effect=_fake_run_campaign),
            mock.patch.object(explore, "show_result", return_value=False),
        ):
            rc = explore.main(["--jobs", "1", "--seconds", "10"])
        self.assertEqual(rc, 0)
        self.assertTrue(seen_jobs[0][3])

        stderr_buf = io.StringIO()
        with mock.patch.dict(os.environ, {"LOOP_CLI_WORKER_MAX_CALLS": "bad"}, clear=False) as patched_env:
            patched_env.pop("LOOP_GATE_COLD_SPAWN", None)
            with redirect_stderr(stderr_buf), self.assertRaises(SystemExit) as ctx:
                explore.main(["--jobs", "1"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("LOOP_CLI_WORKER_MAX_CALLS", stderr_buf.getvalue())

    def test_gate_run_cold_spawn_flag_and_env_passthrough(self) -> None:
        from gate import run as gate_run

        recorded: list[tuple[list[str], dict[str, str]]] = []

        def _fake_run(cmd, *, cwd, env, check):
            recorded.append((list(cmd), dict(env)))
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch.dict(os.environ, {}, clear=False) as env:
            env.pop("LOOP_GATE_COLD_SPAWN", None)
            with mock.patch.object(gate_run.subprocess, "run", side_effect=_fake_run), redirect_stdout(io.StringIO()):
                rc = gate_run.main(
                    [
                        "--lane",
                        "core-scenarios",
                        "--lane",
                        "scenarios",
                        "--lane",
                        "exhaustive",
                        "--exhaustive-seconds",
                        "30",
                        "--cold-spawn",
                    ]
                )
        self.assertEqual(rc, 0)
        self.assertEqual(len(recorded), 3)
        for cmd, proc_env in recorded:
            self.assertIn("--cold-spawn", cmd)
            self.assertEqual(proc_env.get("LOOP_GATE_COLD_SPAWN"), "1")

        # Env-only LOOP_GATE_COLD_SPAWN=1 must preserve default argv (no --cold-spawn appended) while passing env
        recorded.clear()
        with mock.patch.dict(os.environ, {"LOOP_GATE_COLD_SPAWN": "1"}, clear=False):
            with mock.patch.object(gate_run.subprocess, "run", side_effect=_fake_run), redirect_stdout(io.StringIO()):
                rc = gate_run.main(["--lane", "core-scenarios", "--lane", "exhaustive", "--exhaustive-seconds", "30"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(recorded), 2)
        for cmd, proc_env in recorded:
            self.assertNotIn("--cold-spawn", cmd)
            self.assertEqual(proc_env.get("LOOP_GATE_COLD_SPAWN"), "1")


class TestScenarioOrderIndependenceAndExploreWorker(unittest.TestCase):
    def test_forward_and_reverse_scenarios_in_same_worker_stay_clean(self) -> None:
        from gate.scenarios import req6_scenarios, run_scenarios
        from gate.scenarios.r4_scenarios import R4_SCENARIOS
        from gate.scenarios.status_scenarios import STATUS_SCENARIOS

        scenario_map = {
            sid: fn
            for sid, _desc, fn in (
                list(run_scenarios.SCENARIOS)
                + list(R4_SCENARIOS)
                + list(STATUS_SCENARIOS)
                + list(req6_scenarios.REQ6_SCENARIOS)
            )
        }
        selected = [
            "S1",
            "S3",
            "R4-Task1-windows-paths-and-encoding",
            "V3-STATUS-1",
            "REQ6-S1",
        ]
        for sid in selected:
            self.assertIn(sid, scenario_map)

        results_by_pass: list[dict[str, str]] = []
        with cli_worker.RotatingCliWorker(max_calls=200, cold_spawn=False) as worker:
            for order in (selected, list(reversed(selected))):
                pass_outcomes: dict[str, str] = {}
                for sid in order:
                    with tempfile.TemporaryDirectory(prefix=f"loop_order_{sid}_") as td:
                        h = run_scenarios.Harness(Path(td), scenario_id=sid, cli_worker=worker)
                        scenario_map[sid](h)
                        pass_outcomes[sid] = "PASS"
                results_by_pass.append(pass_outcomes)

        self.assertEqual(results_by_pass[0], {sid: "PASS" for sid in selected})
        self.assertEqual(results_by_pass[1], results_by_pass[0])

    def test_explore_cli_worker_rotation_timeout_restart_and_boundary(self) -> None:
        from gate import run as gate_run
        from gate.exhaustive import explore

        self.assertEqual(gate_run.check_exhaustive_boundary(gate_run.EXHAUSTIVE_SCRIPT), [])

        worker = explore._ExploreCliWorker(max_calls=2, cold_spawn=False, entrypoint=_TEST_ENTRYPOINT)
        try:
            env = {**os.environ, "PYTHONUTF8": "1"}
            r1 = worker.run(["echo", "1"], cwd=explore.ROOT, env=env, timeout=5.0)
            r2 = worker.run(["echo", "2"], cwd=explore.ROOT, env=env, timeout=5.0)
            pid1 = json.loads(r1.stdout)["pid"]
            pid2 = json.loads(r2.stdout)["pid"]
            self.assertEqual(pid1, pid2)
            self.assertTrue(_wait_pid_exited(pid1))

            r3 = worker.run(["echo", "3"], cwd=explore.ROOT, env=env, timeout=5.0)
            pid3 = json.loads(r3.stdout)["pid"]
            self.assertNotEqual(pid3, pid1)

            with self.assertRaises(subprocess.TimeoutExpired):
                worker.run(["sleep", "5.0"], cwd=explore.ROOT, env=env, timeout=0.25)
            self.assertTrue(_wait_pid_exited(pid3))

            r4 = worker.run(["echo", "4"], cwd=explore.ROOT, env=env, timeout=5.0)
            self.assertEqual(r4.returncode, 0)
            pid4 = json.loads(r4.stdout)["pid"]
            self.assertNotEqual(pid4, pid3)
        finally:
            worker.close()


if __name__ == "__main__":
    unittest.main()
