"""5.10 Thin PowerShell guard hook E2E tests (powershell.exe / pwsh)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from hooks_e2e_helpers import (  # noqa: E402
    ARGV_ECHO_CASES,
    B1_BLOCKED_COMMANDS,
    PS_HOOK,
    available_powershell_shells,
    base_env,
    create_windows_argv_echo_stub,
    decode_utf8,
    resolve_loop_exe,
    run_ps_hook,
    setup_workspace_dirs,
)


class TestPowerShellHookEndToEnd(unittest.TestCase):
    """End-to-end subprocess verification of thin `loop-guard.ps1` on powershell.exe and/or pwsh."""

    _class_tmp: tempfile.TemporaryDirectory[str] | None = None
    _argv_echo_stub: Path | None = None
    _shells: list[tuple[str, str]] = []

    @classmethod
    def setUpClass(cls) -> None:
        cls._shells = available_powershell_shells()
        if not cls._shells:
            return
        cls._class_tmp = tempfile.TemporaryDirectory()
        cls._argv_echo_stub = create_windows_argv_echo_stub(Path(cls._class_tmp.name) / "stub")

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._class_tmp is not None:
            cls._class_tmp.cleanup()
            cls._class_tmp = None

    def setUp(self) -> None:
        self.shells = self._shells
        if not self.shells:
            self.skipTest("No PowerShell executable (powershell.exe / pwsh) installed on this host")
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dirs = setup_workspace_dirs(self.root)
        self.loop_exe = resolve_loop_exe()

    def tearDown(self) -> None:
        if hasattr(self, "_tmp"):
            self._tmp.cleanup()

    def test_outside_three_modes_utf8_and_no_param_hijacking(self) -> None:
        env = base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        payload = json.dumps({"command": "gh pr merge 1", "cwd": str(self.dirs["outside"])}, ensure_ascii=False).encode("utf-8")

        for name, ps_exe in self.shells:
            with self.subTest(shell=name):
                r1 = run_ps_hook(ps_exe, PS_HOOK, ["--", "gh pr merge 1"], cwd=self.dirs["outside"], env=env)
                self.assertEqual(r1.returncode, 0, decode_utf8(r1.stderr))
                self.assertTrue(json.loads(decode_utf8(r1.stdout))["outside_loop_home"])

                r2 = run_ps_hook(ps_exe, PS_HOOK, [], cwd=self.dirs["outside"], env={**env, "XXN_LOOP_GUARD_COMMAND": "gh pr merge 1"})
                self.assertEqual(r2.returncode, 0, decode_utf8(r2.stderr))
                self.assertTrue(json.loads(decode_utf8(r2.stdout))["outside_loop_home"])

                r3 = run_ps_hook(ps_exe, PS_HOOK, [], cwd=self.dirs["outside"], env=env, stdin_bytes=payload)
                self.assertEqual(r3.returncode, 0, decode_utf8(r3.stderr))
                self.assertTrue(json.loads(decode_utf8(r3.stdout))["outside_loop_home"])

                # Bare flag (`-f`) is not hijacked by PowerShell parameter binding
                r4 = run_ps_hook(ps_exe, PS_HOOK, ["git", "push", "-f", "origin", "loopwork/a"], cwd=self.dirs["stage"], env=env)
                self.assertEqual(r4.returncode, 2, decode_utf8(r4.stderr))
                self.assertFalse(json.loads(decode_utf8(r4.stdout))["allowed"])

                # Explicit empty command arg does not consume broken stdin
                r5 = run_ps_hook(ps_exe, PS_HOOK, ["--", ""], cwd=self.dirs["stage"], env=env, stdin_bytes=b"{broken")
                self.assertEqual(r5.returncode, 0, decode_utf8(r5.stderr))
                self.assertTrue(json.loads(decode_utf8(r5.stdout))["allowed"])

    def test_b1_cd_escape_and_utf8_partner_role(self) -> None:
        env = base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        stage_str = str(self.dirs["stage"])
        outside = self.dirs["outside"]
        ps_name, ps_exe = self.shells[0]

        for cmd in B1_BLOCKED_COMMANDS:
            with self.subTest(shell=ps_name, cmd=cmd):
                r_env = run_ps_hook(ps_exe, PS_HOOK, ["--", cmd], cwd=outside, env={**env, "XXN_LOOP_SESSION_ROOT": stage_str})
                self.assertEqual(r_env.returncode, 2, decode_utf8(r_env.stderr))
                self.assertEqual(json.loads(decode_utf8(r_env.stdout))["session_root_source"], "env")

                r_arg = run_ps_hook(ps_exe, PS_HOOK, ["--session-root", stage_str, "--", cmd], cwd=outside, env=env)
                self.assertEqual(r_arg.returncode, 2, decode_utf8(r_arg.stderr))
                self.assertEqual(json.loads(decode_utf8(r_arg.stdout))["session_root_source"], "arg")

        zh_payload = json.dumps({"command": 'git commit -m "Closes #1"', "session_root": str(self.dirs["follow"])}, ensure_ascii=False).encode("utf-8")
        r_zh = run_ps_hook(ps_exe, PS_HOOK, [], cwd=outside, env=env, stdin_bytes=zh_payload)
        self.assertEqual(r_zh.returncode, 2)
        self.assertEqual(json.loads(decode_utf8(r_zh.stdout))["role"], "跟进")

        r_ok = run_ps_hook(ps_exe, PS_HOOK, ["--", "git push origin HEAD:refs/heads/loopwork/a"], cwd=self.dirs["stage"], env=env)
        self.assertEqual(r_ok.returncode, 0, decode_utf8(r_ok.stderr))
        self.assertTrue(json.loads(decode_utf8(r_ok.stdout))["allowed"])

    def test_argv_echo_forwarding_fidelity(self) -> None:
        if self._argv_echo_stub is None:
            self.skipTest("argv-echo stub unavailable")
        env = base_env(self.dirs["loop_home"], loop_bin=str(self._argv_echo_stub), clear_path=True)
        expected = ["guard", "--shell", "powershell", "--", *ARGV_ECHO_CASES]
        for name, ps_exe in self.shells:
            with self.subTest(shell=name):
                r = run_ps_hook(ps_exe, PS_HOOK, ["--", *ARGV_ECHO_CASES], cwd=self.dirs["outside"], env=env)
                self.assertEqual(r.returncode, 0, decode_utf8(r.stderr))
                self.assertEqual(json.loads(decode_utf8(r.stdout)), expected)

    def test_missing_loop_fallback_three_protocols_outside_vs_inside(self) -> None:
        miss_env = base_env(self.dirs["loop_home"], loop_bin=str(self.root / "missing-loop.exe"), clear_path=True)
        dj_in = json.dumps({
            "hookEventName": "PreToolUse", "cwd": str(self.dirs["outside"]),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
        }).encode("utf-8")
        ec_in = json.dumps({
            "hook_event_name": "PreToolUse", "tool_name": "Bash",
            "cwd": str(self.dirs["outside"]), "tool_input": {"command": "git status"},
        }).encode("utf-8")

        for name, ps_exe in self.shells:
            with self.subTest(shell=name):
                # Outside & similar-prefix dir allow across all 3 protocols
                for out_dir in (self.dirs["outside"], self.dirs["similar_outside"]):
                    r_ec = run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "exit-code"], cwd=out_dir, env=miss_env, stdin_bytes=ec_in)
                    self.assertEqual((r_ec.returncode, r_ec.stdout, r_ec.stderr), (0, b"", b""))

                    r_dj = run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "decision-json"], cwd=out_dir, env=miss_env, stdin_bytes=dj_in)
                    self.assertEqual(r_dj.returncode, 0)
                    self.assertEqual(decode_utf8(r_dj.stdout).strip(), '{"decision":"allow"}')
                    self.assertEqual(r_dj.stderr, b"")

                    r_cli = run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "cli", "--", "git status"], cwd=out_dir, env=miss_env)
                    self.assertEqual(r_cli.returncode, 0)
                    self.assertTrue(json.loads(decode_utf8(r_cli.stdout))["allowed"])

                # Inside Loop home fails closed across all 3 protocols
                r_in_ec = run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "exit-code"], cwd=self.dirs["stage"], env=miss_env, stdin_bytes=ec_in)
                self.assertEqual((r_in_ec.returncode, r_in_ec.stdout), (2, b""))
                self.assertIn("LOOP GUARD FAIL-CLOSED:", decode_utf8(r_in_ec.stderr))

                r_in_dj = run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "decision-json"], cwd=self.dirs["stage"], env=miss_env, stdin_bytes=dj_in)
                self.assertEqual(r_in_dj.returncode, 0)
                self.assertEqual(json.loads(decode_utf8(r_in_dj.stdout))["decision"], "deny")

                r_in_cli = run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "cli", "--", "git status"], cwd=self.dirs["stage"], env=miss_env)
                self.assertEqual(r_in_cli.returncode, 2)
                self.assertFalse(json.loads(decode_utf8(r_in_cli.stdout))["allowed"])

                # Explicit session root in outside dir still fails closed
                r_sr = run_ps_hook(
                    ps_exe, PS_HOOK, ["--protocol", "exit-code"], cwd=self.dirs["outside"],
                    env={**miss_env, "XXN_LOOP_SESSION_ROOT": str(self.dirs["stage"])}, stdin_bytes=ec_in,
                )
                self.assertEqual(r_sr.returncode, 2)


if __name__ == "__main__":
    unittest.main()
