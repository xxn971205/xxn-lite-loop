"""Dedicated POSIX thin-shell fast-path wall-clock microbenchmarks (<50ms local / <150ms CI, zero Python).

Scheduled in `gate/unit_runner.py`'s exclusive serial tail phase so multi-bucket
fork/exec contention never distorts sub-50ms shell startup measurements.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from hooks_e2e_helpers import (  # noqa: E402
    POSIX_HOOK,
    available_posix_shells,
    base_env,
    decode_utf8,
    run_posix_hook,
    setup_workspace_dirs,
)


def _fastpath_budget_ms() -> float:
    """Return wall-clock median budget: 50ms locally, 150ms on shared CI runners (CI=true)."""
    if os.environ.get("CI", "").strip().lower() == "true":
        return 150.0
    return 50.0


class TestFastpathBudgetPolicy(unittest.TestCase):
    def test_fastpath_budget_ms_local_vs_ci(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CI", None)
            self.assertEqual(_fastpath_budget_ms(), 50.0)
        for val in ("", "false", "FALSE", "0", "1"):
            with mock.patch.dict(os.environ, {"CI": val}, clear=False):
                self.assertEqual(_fastpath_budget_ms(), 50.0, f"CI={val!r} must keep 50ms local budget")
        for val in ("true", "TRUE", " True "):
            with mock.patch.dict(os.environ, {"CI": val}, clear=False):
                self.assertEqual(_fastpath_budget_ms(), 150.0, f"CI={val!r} must use 150ms CI budget")


@unittest.skipIf(os.name == "nt", "POSIX shell hook fast-path benchmarks require POSIX sh")
class TestPosixHookFastpathBench(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dirs = setup_workspace_dirs(self.root)
        self.shells = available_posix_shells()
        self.assertTrue(self.shells, "At least /bin/sh must exist on POSIX")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _create_fake_python_env(self, dirname: str, marker_name: str) -> tuple[dict[str, str], Path]:
        miss_env = base_env(self.dirs["loop_home"], loop_bin="/nonexistent/loop-missing", clear_path=True)
        spy_dir = self.root / dirname
        spy_dir.mkdir(exist_ok=True)
        spy_marker = self.root / marker_name
        for py_name in ("python", "python3"):
            spy_py = spy_dir / py_name
            spy_py.write_text(f"#!/bin/sh\necho invoked > '{spy_marker}'\nexit 99\n", encoding="utf-8")
            spy_py.chmod(0o755)
        spy_env = {**miss_env, "PATH": f"{spy_dir}{os.pathsep}{miss_env.get('PATH', '')}"}
        return spy_env, spy_marker

    def test_te5_large_clean_payload(self):
        outside = self.dirs["outside"]
        env, marker = self._create_fake_python_env("large-bin", "large.marker")
        for obj in ({"cwd": str(outside), "tool_input": {"command": ""}},
                    {"tool_input": {"command": ""}, "cwd": str(outside)},
                    {"tool_input": {"command": 'printf "a"\n{}'}, "cwd": str(outside)}):
            size = len(json.dumps(obj).encode())
            obj["tool_input"]["command"] += "a" * (63995 - size)
            payload = json.dumps(obj).encode()
            self.assertEqual(len(payload), 63995)
            times = []
            for _ in range(6):
                start = time.perf_counter()
                proc = run_posix_hook(self.shells[0][1], POSIX_HOOK, ["--protocol", "exit-code"],
                                      cwd=outside, env=env, stdin_bytes=payload)
                times.append((time.perf_counter() - start) * 1000)
                self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(marker.exists())
            self.assertLess(sorted(times[1:])[2], _fastpath_budget_ms(), times)

    def test_outside_thin_shell_dry_run_zero_python_and_under_50ms(self) -> None:
        sh_exe = self.shells[0][1]
        spy_env, spy_marker = self._create_fake_python_env("spy-python-bin", "outside-python-invoked.marker")
        ec_in = json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "cwd": str(self.dirs["outside"]),
                "tool_input": {"command": "git status"},
            }
        ).encode("utf-8")

        # 1 untimed warmup to eliminate cold page-cache jitter.
        warmup = run_posix_hook(
            sh_exe,
            POSIX_HOOK,
            ["--protocol", "exit-code"],
            cwd=self.dirs["outside"],
            env=spy_env,
            stdin_bytes=ec_in,
        )
        self.assertEqual(warmup.returncode, 0)
        self.assertFalse(spy_marker.exists(), "Outside thin-shell fallback must not invoke python")

        samples: list[float] = []
        for _ in range(5):
            t0 = time.perf_counter()
            r_perf = run_posix_hook(
                sh_exe,
                POSIX_HOOK,
                ["--protocol", "exit-code"],
                cwd=self.dirs["outside"],
                env=spy_env,
                stdin_bytes=ec_in,
            )
            samples.append((time.perf_counter() - t0) * 1000.0)
            self.assertEqual(r_perf.returncode, 0)
        self.assertFalse(spy_marker.exists(), "Outside thin-shell fallback invoked python")
        median_ms = sorted(samples)[len(samples) // 2]
        budget_ms = _fastpath_budget_ms()
        self.assertLess(median_ms, budget_ms, f"Outside thin-shell dry-run median {median_ms:.1f}ms (budget < {budget_ms:.0f}ms)")

    def test_workspace_paths_clean_fastpath_zero_python_and_under_50ms(self) -> None:
        sh_exe = self.shells[0][1]
        outside = self.dirs["outside"]
        fake_py_env, py_marker = self._create_fake_python_env("fake-python-wp", "wp-python-invoked.marker")
        payload = json.dumps(
            {
                "hookEventName": "PreToolUse",
                "cwd": str(outside),
                "workspacePaths": [str(outside)],
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
            }
        ).encode("utf-8")

        # 1 untimed warmup to eliminate cold page-cache jitter.
        warmup = run_posix_hook(sh_exe, POSIX_HOOK, [], cwd=outside, env=fake_py_env, stdin_bytes=payload)
        self.assertEqual((warmup.returncode, decode_utf8(warmup.stdout).strip()), (0, '{"decision":"allow"}'))
        self.assertFalse(py_marker.exists(), "Clean workspacePaths fast-path must never invoke python/python3")

        samples: list[float] = []
        for _ in range(5):
            t0 = time.perf_counter()
            r_perf = run_posix_hook(sh_exe, POSIX_HOOK, [], cwd=outside, env=fake_py_env, stdin_bytes=payload)
            samples.append((time.perf_counter() - t0) * 1000.0)
            self.assertEqual((r_perf.returncode, decode_utf8(r_perf.stdout).strip()), (0, '{"decision":"allow"}'))
        self.assertFalse(py_marker.exists(), "Clean workspacePaths fast-path must never invoke python/python3")
        median_ms = sorted(samples)[len(samples) // 2]
        budget_ms = _fastpath_budget_ms()
        self.assertLess(median_ms, budget_ms, f"Clean workspacePaths fast-path median {median_ms:.1f}ms >= {budget_ms:.0f}ms")


if __name__ == "__main__":
    unittest.main()
