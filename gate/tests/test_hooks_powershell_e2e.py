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
    PowerShellHostMixin,
    base_env,
    create_counting_loop_spy,
    create_windows_argv_echo_stub,
    decode_utf8,
    read_spy_count,
    resolve_loop_exe,
    run_hook_unclosed_stdin,
    run_ps_hook,
    setup_workspace_dirs,
    setup_worktree_fixtures,
)


class TestPowerShellHookEndToEnd(PowerShellHostMixin, unittest.TestCase):
    """End-to-end subprocess verification of thin `loop-guard.ps1` on powershell.exe and/or pwsh."""

    _class_tmp: tempfile.TemporaryDirectory[str] | None = None
    _argv_echo_stub: Path | None = None
    _shells: list[tuple[str, str]] = []

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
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
                r1 = self.run_ps_hook(ps_exe, PS_HOOK, ["--", "gh pr merge 1"], cwd=self.dirs["outside"], env=env)
                self.assertEqual(r1.returncode, 0, decode_utf8(r1.stderr))
                self.assertTrue(json.loads(decode_utf8(r1.stdout))["outside_loop_home"])

                r2 = self.run_ps_hook(ps_exe, PS_HOOK, [], cwd=self.dirs["outside"], env={**env, "XXN_LOOP_GUARD_COMMAND": "gh pr merge 1"})
                self.assertEqual(r2.returncode, 0, decode_utf8(r2.stderr))
                self.assertTrue(json.loads(decode_utf8(r2.stdout))["outside_loop_home"])

                r3 = run_ps_hook(ps_exe, PS_HOOK, [], cwd=self.dirs["outside"], env=env, stdin_bytes=payload)
                self.assertEqual(r3.returncode, 0, decode_utf8(r3.stderr))
                self.assertTrue(json.loads(decode_utf8(r3.stdout))["outside_loop_home"])

                # Bare flag (`-f`) is not hijacked by PowerShell parameter binding
                r4 = self.run_ps_hook(ps_exe, PS_HOOK, ["git", "push", "-f", "origin", "loopwork/a"], cwd=self.dirs["stage"], env=env)
                self.assertEqual(r4.returncode, 2, decode_utf8(r4.stderr))
                self.assertFalse(json.loads(decode_utf8(r4.stdout))["allowed"])

                # Explicit empty command arg does not consume broken stdin
                r5 = self.run_ps_hook(ps_exe, PS_HOOK, ["--", ""], cwd=self.dirs["stage"], env=env, stdin_bytes=b"{broken")
                self.assertEqual(r5.returncode, 0, decode_utf8(r5.stderr))
                self.assertTrue(json.loads(decode_utf8(r5.stdout))["allowed"])

    def test_b1_cd_escape_and_utf8_partner_role(self) -> None:
        env = base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        stage_str = str(self.dirs["stage"])
        outside = self.dirs["outside"]
        ps_name, ps_exe = self.shells[0]

        for cmd in B1_BLOCKED_COMMANDS:
            with self.subTest(shell=ps_name, cmd=cmd):
                r_env = self.run_ps_hook(ps_exe, PS_HOOK, ["--", cmd], cwd=outside, env={**env, "XXN_LOOP_SESSION_ROOT": stage_str})
                self.assertEqual(r_env.returncode, 2, decode_utf8(r_env.stderr))
                self.assertEqual(json.loads(decode_utf8(r_env.stdout))["session_root_source"], "env")

                r_arg = self.run_ps_hook(ps_exe, PS_HOOK, ["--session-root", stage_str, "--", cmd], cwd=outside, env=env)
                self.assertEqual(r_arg.returncode, 2, decode_utf8(r_arg.stderr))
                self.assertEqual(json.loads(decode_utf8(r_arg.stdout))["session_root_source"], "arg")

        zh_payload = json.dumps({"command": 'git commit -m "Closes #1"', "session_root": str(self.dirs["follow"])}, ensure_ascii=False).encode("utf-8")
        r_zh = self.run_ps_hook(ps_exe, PS_HOOK, [], cwd=outside, env=env, stdin_bytes=zh_payload)
        self.assertEqual(r_zh.returncode, 2)
        self.assertEqual(json.loads(decode_utf8(r_zh.stdout))["role"], "跟进")

        r_ok = self.run_ps_hook(ps_exe, PS_HOOK, ["--", "git push origin HEAD:refs/heads/loopwork/a"], cwd=self.dirs["stage"], env=env)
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
                    r_ec = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "exit-code"], cwd=out_dir, env=miss_env, stdin_bytes=ec_in)
                    self.assertEqual((r_ec.returncode, r_ec.stdout, r_ec.stderr), (0, b"", b""))

                    r_dj = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "decision-json"], cwd=out_dir, env=miss_env, stdin_bytes=dj_in)
                    self.assertEqual(r_dj.returncode, 0)
                    self.assertEqual(decode_utf8(r_dj.stdout).strip(), '{"decision":"allow"}')
                    self.assertEqual(r_dj.stderr, b"")

                    r_cli = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "cli", "--", "git status"], cwd=out_dir, env=miss_env)
                    self.assertEqual(r_cli.returncode, 0)
                    self.assertTrue(json.loads(decode_utf8(r_cli.stdout))["allowed"])

                # Inside Loop home fails closed across all 3 protocols
                r_in_ec = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "exit-code"], cwd=self.dirs["stage"], env=miss_env, stdin_bytes=ec_in)
                self.assertEqual((r_in_ec.returncode, r_in_ec.stdout), (2, b""))
                self.assertIn("LOOP GUARD FAIL-CLOSED:", decode_utf8(r_in_ec.stderr))

                r_in_dj = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "decision-json"], cwd=self.dirs["stage"], env=miss_env, stdin_bytes=dj_in)
                self.assertEqual(r_in_dj.returncode, 0)
                self.assertEqual(json.loads(decode_utf8(r_in_dj.stdout))["decision"], "deny")

                r_in_cli = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "cli", "--", "git status"], cwd=self.dirs["stage"], env=miss_env)
                self.assertEqual(r_in_cli.returncode, 2)
                self.assertFalse(json.loads(decode_utf8(r_in_cli.stdout))["allowed"])

                # Explicit session root in outside dir still fails closed
                r_sr = self.run_ps_hook(
                    ps_exe, PS_HOOK, ["--protocol", "exit-code"], cwd=self.dirs["outside"],
                    env={**miss_env, "XXN_LOOP_SESSION_ROOT": str(self.dirs["stage"])}, stdin_bytes=ec_in,
                )
                self.assertEqual(r_sr.returncode, 2)

    def test_fastpath_unmarked_dirs_zero_loop_invocations_across_protocols(self) -> None:
        wt = setup_worktree_fixtures(self.root)
        counter = self.root / "ps-spy-zero.count"
        spy = create_counting_loop_spy(self.root / "ps-spy-zero", counter)
        env = base_env(self.dirs["loop_home"], loop_bin=str(spy))

        for name, ps_exe in self.shells:
            for dir_label, work_dir in (
                ("outside", self.dirs["outside"]),
                ("main_repo", wt["main_repo"]),
                ("unclaimed_wt", wt["unclaimed_wt"]),
            ):
                ec_in = json.dumps({
                    "hook_event_name": "PreToolUse", "tool_name": "Bash",
                    "cwd": str(work_dir), "tool_input": {"command": "gh pr merge 1"},
                }).encode("utf-8")
                dj_in = json.dumps({
                    "hookEventName": "PreToolUse", "cwd": str(work_dir),
                    "workspacePaths": [str(work_dir)],
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr merge 1", "Cwd": str(work_dir)}},
                }).encode("utf-8")
                cli_in = json.dumps({"command": "gh pr merge 1", "cwd": str(work_dir)}).encode("utf-8")

                with self.subTest(shell=name, dir=dir_label):
                    r_ec = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "exit-code"], cwd=work_dir, env=env, stdin_bytes=ec_in)
                    self.assertEqual((r_ec.returncode, r_ec.stdout, r_ec.stderr), (0, b"", b""))

                    r_dj = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "decision-json"], cwd=work_dir, env=env, stdin_bytes=dj_in)
                    self.assertEqual((r_dj.returncode, decode_utf8(r_dj.stdout).strip(), r_dj.stderr), (0, '{"decision":"allow"}', b""))

                    r_cli = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "cli"], cwd=work_dir, env=env, stdin_bytes=cli_in)
                    self.assertEqual((r_cli.returncode, r_cli.stderr), (0, b""))
                    self.assertTrue(json.loads(decode_utf8(r_cli.stdout))["outside_loop_home"])

                    r_auto_ec = self.run_ps_hook(ps_exe, PS_HOOK, [], cwd=work_dir, env=env, stdin_bytes=ec_in)
                    self.assertEqual((r_auto_ec.returncode, r_auto_ec.stdout, r_auto_ec.stderr), (0, b"", b""))

                    r_auto_dj = self.run_ps_hook(ps_exe, PS_HOOK, [], cwd=work_dir, env=env, stdin_bytes=dj_in)
                    self.assertEqual((r_auto_dj.returncode, decode_utf8(r_auto_dj.stdout).strip(), r_auto_dj.stderr), (0, '{"decision":"allow"}', b""))

                    r_auto_cli = self.run_ps_hook(ps_exe, PS_HOOK, [], cwd=work_dir, env=env, stdin_bytes=cli_in)
                    self.assertEqual((r_auto_cli.returncode, r_auto_cli.stderr), (0, b""))
                    self.assertTrue(json.loads(decode_utf8(r_auto_cli.stdout))["outside_loop_home"])

        self.assertEqual(read_spy_count(counter), 0, "Unmarked external dirs must never invoke XXN_LOOP_BIN on PowerShell")

    def test_workdir_link_with_linked_target_parent(self) -> None:
        outside = self.dirs["outside"]
        parent = self.root / "linked-parent"
        target = outside / "project"
        try:
            parent.symlink_to(self.root.resolve(), target_is_directory=True)
            target.symlink_to(parent / self.dirs["stage"].relative_to(self.root), target_is_directory=True)
        except OSError as exc:
            if os.name == "nt" and exc.winerror == 1314:
                self.skipTest("Directory symlinks require Windows developer mode or link privileges")
            raise
        self.assertTrue(target.samefile(self.dirs["stage"]))
        for key, command, loop, expected in (
            ("workdir", "gh pr merge 1", self.loop_exe, 2),
            ("working_directory", "git status", self.loop_exe, 0),
            ("working_directory", "git status", str(self.root / "missing-loop"), 2),
        ):
            with self.subTest(key=key, command=command, loop=loop):
                raw = json.dumps({"cwd": str(outside), "tool_input": {key: str(target), "command": command}}).encode()
                result = self.run_ps_hook(self.shells[0][1], PS_HOOK, ["--protocol", "exit-code"], cwd=outside,
                                     env=base_env(self.dirs["loop_home"], loop_bin=loop), stdin_bytes=raw)
                self.assertEqual((result.returncode, result.stdout), (expected, b""), result.stderr)

    @unittest.skipIf(os.name == "nt", "POSIX resolves the symlink before the parent component")
    def test_workdir_parent_after_symlink(self) -> None:
        outside, stage = self.dirs["outside"], self.dirs["stage"]
        child = stage / "child"
        child.mkdir()
        link = outside / "link"
        link.symlink_to(child)
        target = link / ".."
        indirect = outside / "indirect"
        indirect.symlink_to("link/..")
        self.assertTrue(indirect.samefile(stage))
        self.assertTrue(target.samefile(stage))
        self.assertFalse(target.samefile(outside))

        counter = self.root / "calls"
        spy = create_counting_loop_spy(self.root / "spy", counter, delegate_to=self.loop_exe)
        slow = self.root / "slow-loop"
        slow.write_text("#!/bin/sh\nexec /bin/sleep 10\n", encoding="utf-8")
        slow.chmod(0o700)
        for key in ("workdir", "working_directory"):
            for path, command, binary, expected in (
                (target, "gh pr merge 1", spy, 2),
                (target, "git status", spy, 0),
                (target, "git status", self.root / "missing-loop", 2),
                (target, "git status", slow, 2),
                (indirect, "git status", self.root / "missing-loop", 2),
            ):
                with self.subTest(key=key, path=path, command=command, binary=binary):
                    raw = json.dumps({"cwd": str(outside), "tool_input": {key: str(path), "command": command}}).encode()
                    env = base_env(self.dirs["loop_home"], loop_bin=str(binary))
                    if binary == slow:
                        env["XXN_LOOP_GUARD_TIMEOUT_SECONDS"] = "0.5"
                    before = read_spy_count(counter)
                    result = self.run_ps_hook(self.shells[0][1], PS_HOOK, ["--protocol", "exit-code"],
                                         cwd=outside, env=env, stdin_bytes=raw)
                    self.assertEqual((result.returncode, result.stdout), (expected, b""), result.stderr)
                    if binary == spy:
                        self.assertEqual(read_spy_count(counter) - before, 1)
                    elif binary == slow:
                        self.assertIn(b"loop guard timed out", result.stderr)

    def test_claimed_worktrees_payload_dirs_fallback_matrix_and_over_64kb(self) -> None:
        wt = setup_worktree_fixtures(self.root)
        outside = self.dirs["outside"]
        ps_exe = self.shells[0][1]
        counter = self.root / "ps-spy-claimed.count"
        spy_live = create_counting_loop_spy(self.root / "ps-spy-live", counter, delegate_to=self.loop_exe)
        live_env = base_env(self.dirs["loop_home"], loop_bin=str(spy_live))
        miss_env = base_env(self.dirs["loop_home"], loop_bin=str(self.root / "missing-loop.exe"), clear_path=True)

        ec_cmd = json.dumps({
            "hook_event_name": "PreToolUse", "tool_name": "Bash",
            "tool_input": {"command": "gh pr merge 1"},
        }).encode("utf-8")

        for label in ("claimed_wt", "corrupt_wt", "claimed_sub", "claimed_rel_wt", "claimed_nested_sub"):
            target = wt[label]
            before = read_spy_count(counter)
            with self.subTest(marker_dir=label):
                r_live = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "exit-code"], cwd=target, env=live_env, stdin_bytes=ec_cmd)
                self.assertEqual(r_live.returncode, 2, decode_utf8(r_live.stderr))
                self.assertEqual(read_spy_count(counter), before + 1)

                r_miss = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "exit-code"], cwd=target, env=miss_env, stdin_bytes=ec_cmd)
                self.assertEqual(r_miss.returncode, 2)
                self.assertIn("LOOP GUARD FAIL-CLOSED:", decode_utf8(r_miss.stderr))

        # Payload cwd, stringified toolCall.args.Cwd, and workspacePaths pointing to claimed worktree
        payload_cases = (
            ("cwd_claimed", ["--protocol", "exit-code"], json.dumps({
                "hook_event_name": "PreToolUse", "tool_name": "Bash",
                "cwd": str(wt["claimed_wt"]), "tool_input": {"command": "gh pr merge 1"},
            }).encode("utf-8"), True),
            ("stringified_args_cwd", ["--protocol", "decision-json"], json.dumps({
                "hookEventName": "PreToolUse", "cwd": str(outside),
                "toolCall": {"name": "run_command", "args": json.dumps({"Cwd": str(wt["claimed_wt"]), "CommandLine": "gh pr merge 1"})},
            }).encode("utf-8"), False),
            ("workspace_paths_only", ["--protocol", "decision-json"], json.dumps({
                "hookEventName": "PreToolUse", "workspacePaths": [str(wt["claimed_wt"])],
                "toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr merge 1"}},
            }).encode("utf-8"), False),
        )
        for label, proto_args, payload, is_ec in payload_cases:
            with self.subTest(payload_case=label):
                r_live = self.run_ps_hook(ps_exe, PS_HOOK, proto_args, cwd=outside, env=live_env, stdin_bytes=payload)
                r_miss = self.run_ps_hook(ps_exe, PS_HOOK, proto_args, cwd=outside, env=miss_env, stdin_bytes=payload)
                if is_ec:
                    self.assertEqual(r_live.returncode, 2)
                    self.assertEqual(r_miss.returncode, 2)
                else:
                    self.assertEqual(json.loads(decode_utf8(r_live.stdout))["decision"], "deny")
                    self.assertEqual(json.loads(decode_utf8(r_miss.stdout))["decision"], "deny")

        # Malformed JSON: live loop fails closed (Python authoritative); missing loop outside allows (D3 #6)
        r_bad_miss = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "exit-code"], cwd=outside, env=miss_env, stdin_bytes=b"{broken")
        self.assertEqual((r_bad_miss.returncode, r_bad_miss.stdout, r_bad_miss.stderr), (0, b"", b""))
        r_bad_live = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "exit-code"], cwd=outside, env=live_env, stdin_bytes=b"{broken")
        self.assertEqual(r_bad_live.returncode, 2)

        # > 64KB payload: verbatim untruncated forwarding + real Python block on tail claimed cwd
        dump_file = self.root / "ps-big-stdin.bin"
        dump_counter = self.root / "ps-dump.count"
        dump_spy = create_counting_loop_spy(self.root / "ps-dump-spy", dump_counter, dump_stdin_to=dump_file)
        dump_env = base_env(self.dirs["loop_home"], loop_bin=str(dump_spy))
        big_payload = json.dumps({
            "hook_event_name": "PreToolUse", "tool_name": "Bash",
            "tool_input": {"command": "gh pr merge 1", "note": "x" * 70000},
            "cwd": str(wt["claimed_wt"]),
        }).encode("utf-8")
        self.assertGreater(len(big_payload), 65536)
        r_dump = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "exit-code"], cwd=outside, env=dump_env, stdin_bytes=big_payload)
        self.assertEqual(r_dump.returncode, 0, decode_utf8(r_dump.stderr))
        self.assertEqual(dump_file.read_bytes(), big_payload, "PowerShell over-64KB stdin was truncated")

        r_big_live = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "exit-code"], cwd=outside, env=live_env, stdin_bytes=big_payload)
        self.assertEqual(r_big_live.returncode, 2, decode_utf8(r_big_live.stderr))

        # Regression (verifier FF1): >64KB claimed-cwd payload under missing/invalid-timeout AND small payload under invalid-timeout MUST fail closed
        small_dj = json.dumps({
            "hookEventName": "PreToolUse", "cwd": str(wt["claimed_wt"]),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git push -f"}},
        }).encode("utf-8")
        big_dj = json.dumps({
            "hookEventName": "PreToolUse", "cwd": str(wt["claimed_wt"]),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git push -f", "note": "x" * 70000}},
        }).encode("utf-8")
        self.assertGreater(len(big_dj), 65536)
        for label, pay, env_override in (
            ("small_invalid_timeout", small_dj, {**live_env, "XXN_LOOP_GUARD_TIMEOUT_SECONDS": "0"}),
            ("big_missing", big_dj, miss_env),
            ("big_invalid_timeout", big_dj, {**live_env, "XXN_LOOP_GUARD_TIMEOUT_SECONDS": "0"}),
        ):
            with self.subTest(fallback_fail_closed=label):
                r_fc = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "decision-json"], cwd=outside, env=env_override, stdin_bytes=pay)
                self.assertEqual(r_fc.returncode, 0, decode_utf8(r_fc.stderr))
                self.assertEqual(json.loads(decode_utf8(r_fc.stdout))["decision"], "deny")
                self.assertIn("LOOP GUARD FAIL-CLOSED:", decode_utf8(r_fc.stderr))

    def test_unclosed_stdin_bounded_timeout_outside_and_managed_live_and_missing_loop(self) -> None:
        wt = setup_worktree_fixtures(self.root)
        ps_exe = self.shells[0][1]
        counter = self.root / "ps-unclosed.count"
        spy = create_counting_loop_spy(self.root / "ps-unclosed-spy", counter, delegate_to=self.loop_exe)
        live_env = base_env(self.dirs["loop_home"], loop_bin=str(spy), extra={"XXN_LOOP_GUARD_TIMEOUT_SECONDS": "0.5"})
        miss_env = base_env(self.dirs["loop_home"], loop_bin=str(self.root / "missing-loop.exe"), clear_path=True, extra={"XXN_LOOP_GUARD_TIMEOUT_SECONDS": "0.5"})
        ps_cmd = [ps_exe, "-NoProfile"]
        if os.name == "nt":
            ps_cmd.extend(["-ExecutionPolicy", "Bypass"])
        ps_cmd.extend(["-File", str(PS_HOOK)])
        partial = b'{"hook_event_name":"PreToolUse"'

        for label, env in (("live", live_env), ("missing", miss_env)):
            with self.subTest(scope="outside", mode=label):
                rc, out_b, err_b, elapsed = run_hook_unclosed_stdin(
                    ps_cmd, cwd=self.dirs["outside"], env=env, partial_bytes=partial, wait_timeout=8.0,
                )
                self.assertEqual((rc, out_b, err_b), (0, b"", b""))
                self.assertLess(elapsed, 7.0)
        self.assertEqual(read_spy_count(counter), 0)

        for prefix in (b'{"workdir":"/tmp', b'{"working_direc', br'{"tool_input":"{\"workdir\":\"',
                       br'{"\u0077orkdir":', b'{"workdir":"."}', b'{"workdir":"x\x00'):
            with self.subTest(prefix=prefix):
                rc, out, err, _ = run_hook_unclosed_stdin(
                    [*ps_cmd, "--protocol", "exit-code"], cwd=self.dirs["outside"], env=live_env,
                    partial_bytes=prefix, wait_timeout=8.0,
                )
                self.assertEqual((rc, out), (2, b""), err)

        # Unclosed stdin from outside pwd carrying a complete JSON payload with claimed cwd MUST fail closed on timeout
        partial_claimed = json.dumps({
            "hookEventName": "PreToolUse",
            "cwd": str(wt["claimed_wt"]),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git push -f"}},
        }).encode("utf-8")
        for env_label, env in (("live", live_env), ("missing", miss_env)):
            with self.subTest(scope="outside_partial_claimed_cwd", mode=env_label):
                rc, out_b, err_b, elapsed = run_hook_unclosed_stdin(
                    ps_cmd, cwd=self.dirs["outside"], env=env, partial_bytes=partial_claimed, wait_timeout=8.0,
                )
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(decode_utf8(out_b))["decision"], "deny")
                self.assertIn("LOOP GUARD FAIL-CLOSED:", decode_utf8(err_b))
                self.assertLess(elapsed, 7.0)

        for scope_label, target_dir in (("claimed_wt", wt["claimed_wt"]), ("stage", self.dirs["stage"])):
            for env_label, env in (("live", live_env), ("missing", miss_env)):
                with self.subTest(scope=scope_label, mode=env_label):
                    rc, out_b, err_b, elapsed = run_hook_unclosed_stdin(
                        ps_cmd, cwd=target_dir, env=env, partial_bytes=partial, wait_timeout=8.0,
                    )
                    self.assertEqual((rc, out_b), (2, b""))
                    self.assertIn("LOOP GUARD FAIL-CLOSED:", decode_utf8(err_b))
                    self.assertLess(elapsed, 7.0)


if __name__ == "__main__":
    unittest.main()
