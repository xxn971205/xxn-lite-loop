"""5.10 Thin guard hook static/packaging checks & POSIX E2E tests."""

from __future__ import annotations

import concurrent.futures
import importlib.resources
import json
import os
import shutil
import stat
import subprocess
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
    POSIX_HOOK,
    PS_HOOK,
    REPO_ROOT,
    available_posix_shells,
    base_env,
    create_counting_loop_spy,
    create_posix_argv_echo_stub,
    decode_utf8,
    read_spy_count,
    resolve_loop_exe,
    run_hook_unclosed_stdin,
    run_posix_hook,
    setup_workspace_dirs,
    setup_worktree_fixtures,
)
from gate.tests.hermetic_env import isolate_loop_environment as setUpModule
from xxn_lite_loop.design_validate import check_no_host_call_table  # noqa: E402
from xxn_lite_loop.guard import hook_script_paths  # noqa: E402


class TestHooksStaticAndPackaging(unittest.TestCase):
    """Verify hook_script_paths(), CLI --print-hook-paths, packaging, permissions, and red lines."""

    def test_hook_script_paths_and_cli_print_hook_paths(self) -> None:
        info = hook_script_paths()
        self.assertTrue(info["posix_exists"])
        self.assertTrue(info["powershell_exists"])
        self.assertEqual(Path(info["posix"]).resolve(), POSIX_HOOK.resolve())
        self.assertEqual(Path(info["powershell"]).resolve(), PS_HOOK.resolve())

        loop_exe = resolve_loop_exe()
        proc = subprocess.run([loop_exe, "guard", "--print-hook-paths"], cwd=str(REPO_ROOT), capture_output=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        cli_info = json.loads(decode_utf8(proc.stdout))
        self.assertEqual(Path(cli_info["posix"]).resolve(), POSIX_HOOK.resolve())
        self.assertEqual(Path(cli_info["powershell"]).resolve(), PS_HOOK.resolve())

        pkg_hooks = importlib.resources.files("xxn_lite_loop").joinpath("hooks")
        self.assertTrue(pkg_hooks.joinpath("loop-guard.sh").is_file())
        self.assertTrue(pkg_hooks.joinpath("loop-guard.ps1").is_file())
        self.assertIn('packages = ["src/xxn_lite_loop"]', (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    def test_static_redlines_line_endings_permissions_and_syntax(self) -> None:
        gitattributes = REPO_ROOT / ".gitattributes"
        self.assertTrue(gitattributes.is_file())
        ga_lines = [line.strip() for line in gitattributes.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertIn("src/xxn_lite_loop/hooks/loop-guard.sh text eol=lf", ga_lines)

        sh_raw = POSIX_HOOK.read_bytes()
        ps_raw = PS_HOOK.read_bytes()
        self.assertTrue(sh_raw.startswith(b"#!/bin/sh\n"), "loop-guard.sh must start with #!/bin/sh and LF")
        self.assertNotIn(b"\r\n", sh_raw, "loop-guard.sh must use LF line endings only")
        self.assertFalse(sh_raw.startswith(b"\xef\xbb\xbf"), "loop-guard.sh must not contain UTF-8 BOM")
        self.assertFalse(ps_raw.startswith(b"\xef\xbb\xbf"), "loop-guard.ps1 must be UTF-8 without BOM")
        if os.name != "nt":
            self.assertNotIn(b"\r\n", ps_raw, "loop-guard.ps1 must use LF line endings on POSIX")

        sh_text = sh_raw.decode("utf-8")
        ps_text = ps_raw.decode("utf-8")
        for label, text in (("loop-guard.sh", sh_text), ("loop-guard.ps1", ps_text)):
            self.assertEqual(check_no_host_call_table(text), [], f"Forbidden host reference in {label}")
        self.assertLessEqual(len(sh_text.splitlines()), 615, "loop-guard.sh exceeded D3 line budget (<= 615)")
        self.assertLessEqual(len(ps_text.splitlines()), 571, "loop-guard.ps1 exceeded D3 line budget (<= 571)")

        # PowerShell script must NOT declare a top-level param(...) block before its first function.
        top_code = "\n".join(line for line in ps_text.split("function ", 1)[0].splitlines() if not line.lstrip().startswith("#"))
        self.assertNotIn("param(", top_code.lower())
        self.assertNotIn("cmdletbinding", top_code.lower())

        if os.name != "nt":
            st_mode = POSIX_HOOK.stat().st_mode
            self.assertTrue(bool(st_mode & stat.S_IXUSR), "loop-guard.sh must be user-executable (755)")
            self.assertTrue(os.access(POSIX_HOOK, os.X_OK))
            for name, shell_exe in available_posix_shells():
                with self.subTest(syntax_shell=name):
                    chk = subprocess.run([shell_exe, "-n", str(POSIX_HOOK)], capture_output=True, check=False)
                    self.assertEqual(chk.returncode, 0, chk.stderr.decode("utf-8", errors="replace"))


@unittest.skipIf(os.name == "nt", "POSIX shell E2E tests run on macOS/Linux")
class TestPosixHookEndToEnd(unittest.TestCase):
    """End-to-end subprocess verification of thin `loop-guard.sh` across sh/bash/zsh."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dirs = setup_workspace_dirs(self.root)
        self.loop_exe = resolve_loop_exe()
        self.shells = available_posix_shells()
        self.assertTrue(self.shells, "No POSIX shell found")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_outside_loop_home_three_input_modes_and_bare_flag_passthrough(self) -> None:
        env = base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        for name, shell_exe in self.shells:
            with self.subTest(shell=name):
                r1 = run_posix_hook(shell_exe, POSIX_HOOK, ["--", "gh pr merge 1"], cwd=self.dirs["outside"], env=env)
                self.assertEqual(r1.returncode, 0, decode_utf8(r1.stderr))
                self.assertTrue(json.loads(decode_utf8(r1.stdout))["outside_loop_home"])

                env_cmd = {**env, "XXN_LOOP_GUARD_COMMAND": "gh pr merge 1"}
                r2 = run_posix_hook(shell_exe, POSIX_HOOK, [], cwd=self.dirs["outside"], env=env_cmd)
                self.assertEqual(r2.returncode, 0, decode_utf8(r2.stderr))
                self.assertTrue(json.loads(decode_utf8(r2.stdout))["outside_loop_home"])

                payload = json.dumps({"command": "gh pr merge 1"}).encode("utf-8")
                r3 = run_posix_hook(shell_exe, POSIX_HOOK, [], cwd=self.dirs["outside"], env=env, stdin_bytes=payload)
                self.assertEqual(r3.returncode, 0, decode_utf8(r3.stderr))
                self.assertTrue(json.loads(decode_utf8(r3.stdout))["outside_loop_home"])

                r4 = run_posix_hook(shell_exe, POSIX_HOOK, ["--", ""], cwd=self.dirs["stage"], env=env, stdin_bytes=b"{invalid")
                self.assertEqual(r4.returncode, 0, decode_utf8(r4.stderr))
                self.assertTrue(json.loads(decode_utf8(r4.stdout))["allowed"])

                r5 = run_posix_hook(shell_exe, POSIX_HOOK, ["-f", "demo"], cwd=self.dirs["outside"], env=env)
                self.assertEqual(r5.returncode, 0, decode_utf8(r5.stderr))
                self.assertTrue(json.loads(decode_utf8(r5.stdout))["outside_loop_home"])

    def test_stage_cd_escape_blocks_b1_across_all_session_root_entrypoints(self) -> None:
        env = base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        stage_str = str(self.dirs["stage"])
        outside = self.dirs["outside"]

        for name, shell_exe in self.shells:
            for cmd in B1_BLOCKED_COMMANDS:
                with self.subTest(shell=name, entry="env", cmd=cmd):
                    r = run_posix_hook(shell_exe, POSIX_HOOK, ["--", cmd], cwd=outside, env={**env, "XXN_LOOP_SESSION_ROOT": stage_str})
                    self.assertEqual(r.returncode, 2)
                    self.assertEqual(json.loads(decode_utf8(r.stdout))["session_root_source"], "env")

                with self.subTest(shell=name, entry="arg", cmd=cmd):
                    r = run_posix_hook(shell_exe, POSIX_HOOK, ["--session-root", stage_str, "--", cmd], cwd=outside, env=env)
                    self.assertEqual(r.returncode, 2)
                    self.assertEqual(json.loads(decode_utf8(r.stdout))["session_root_source"], "arg")

                with self.subTest(shell=name, entry="stdin", cmd=cmd):
                    payload = json.dumps({"command": cmd, "session_root": stage_str, "cwd": str(outside)}).encode("utf-8")
                    r = run_posix_hook(shell_exe, POSIX_HOOK, [], cwd=outside, env=env, stdin_bytes=payload)
                    self.assertEqual(r.returncode, 2)
                    self.assertEqual(json.loads(decode_utf8(r.stdout))["session_root_source"], "stdin")

    def test_allowed_commands_follow_boundaries_and_utf8_partner_paths(self) -> None:
        env = base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        for name, shell_exe in self.shells:
            with self.subTest(shell=name):
                r_push = run_posix_hook(shell_exe, POSIX_HOOK, ["--", "git push origin HEAD:refs/heads/loopwork/a"], cwd=self.dirs["stage"], env=env)
                self.assertEqual(r_push.returncode, 0, decode_utf8(r_push.stderr))
                self.assertTrue(json.loads(decode_utf8(r_push.stdout))["allowed"])

                for ro_cmd in ("git log -n 5", "git diff", "git show HEAD"):
                    self.assertEqual(run_posix_hook(shell_exe, POSIX_HOOK, ["--", ro_cmd], cwd=self.dirs["follow"], env=env).returncode, 0)
                for wr_cmd in ("git commit -m x", "git push origin loopwork/a", "lark-cli im +messages-send --chat-id oc_1 --text hi"):
                    self.assertEqual(run_posix_hook(shell_exe, POSIX_HOOK, ["--", wr_cmd], cwd=self.dirs["follow"], env=env).returncode, 2)

                r_partner = run_posix_hook(shell_exe, POSIX_HOOK, ["--", "loop init --env-only --confirm"], cwd=self.dirs["partner"], env=env)
                self.assertEqual(r_partner.returncode, 0, decode_utf8(r_partner.stderr))
                self.assertEqual(json.loads(decode_utf8(r_partner.stdout))["role"], "搭档")
                self.assertEqual(run_posix_hook(shell_exe, POSIX_HOOK, ["--", "loop init --env-only --confirm"], cwd=self.dirs["stage"], env=env).returncode, 2)

    def test_argv_echo_forwarding_fidelity(self) -> None:
        stub = create_posix_argv_echo_stub(self.root / "posix-stub")
        env = base_env(self.dirs["loop_home"], loop_bin=str(stub), clear_path=True)
        expected = ["guard", "--shell", "posix", "--", *ARGV_ECHO_CASES]
        for name, shell_exe in self.shells:
            with self.subTest(shell=name):
                r = run_posix_hook(shell_exe, POSIX_HOOK, ["--", *ARGV_ECHO_CASES], cwd=self.dirs["outside"], env=env)
                self.assertEqual(r.returncode, 0, decode_utf8(r.stderr))
                self.assertEqual(json.loads(decode_utf8(r.stdout)), expected)

    def test_missing_loop_fallback_outside_allows_inside_and_session_root_fail_closed(self) -> None:
        symlink_to_loop = self.root / "ext-link-to-loop"
        os.symlink(self.dirs["loop_home"], symlink_to_loop)
        dangling_home = self.root / "dangling-loop-home"
        os.symlink(self.root / "deleted-target", dangling_home)

        miss_env = base_env(self.dirs["loop_home"], loop_bin="/nonexistent/loop-missing", clear_path=True)
        dj_in = json.dumps({
            "hookEventName": "PreToolUse", "cwd": str(self.dirs["outside"]),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
        }).encode("utf-8")
        ec_in = json.dumps({
            "hook_event_name": "PreToolUse", "tool_name": "Bash",
            "cwd": str(self.dirs["outside"]), "tool_input": {"command": "git status"},
        }).encode("utf-8")

        for name, shell_exe in self.shells:
            with self.subTest(shell=name):
                # 1. Outside & similar-prefix dir (`loop-home-other`) allow under all 3 protocols!
                for out_dir in (self.dirs["outside"], self.dirs["similar_outside"]):
                    r_ec = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", "exit-code"], cwd=out_dir, env=miss_env, stdin_bytes=ec_in)
                    self.assertEqual((r_ec.returncode, r_ec.stdout, r_ec.stderr), (0, b"", b""))

                    r_dj = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", "decision-json"], cwd=out_dir, env=miss_env, stdin_bytes=dj_in)
                    self.assertEqual(r_dj.returncode, 0)
                    self.assertEqual(decode_utf8(r_dj.stdout).strip(), '{"decision":"allow"}')
                    self.assertEqual(r_dj.stderr, b"")

                    r_cli = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", "cli", "--", "git status"], cwd=out_dir, env=miss_env)
                    self.assertEqual(r_cli.returncode, 0)
                    self.assertTrue(json.loads(decode_utf8(r_cli.stdout))["allowed"])

                # 2. Inside Loop home (or via symlink to Loop home) -> fail-closed across all 3 protocols!
                for in_dir in (self.dirs["stage"], symlink_to_loop):
                    r_ec = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", "exit-code"], cwd=in_dir, env=miss_env, stdin_bytes=ec_in)
                    self.assertEqual(r_ec.returncode, 2)
                    self.assertEqual(r_ec.stdout, b"")
                    self.assertIn("LOOP GUARD FAIL-CLOSED:", decode_utf8(r_ec.stderr))

                    r_dj = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", "decision-json"], cwd=in_dir, env=miss_env, stdin_bytes=dj_in)
                    self.assertEqual(r_dj.returncode, 0)
                    self.assertEqual(json.loads(decode_utf8(r_dj.stdout))["decision"], "deny")

                    r_cli = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", "cli", "--", "git status"], cwd=in_dir, env=miss_env)
                    self.assertEqual(r_cli.returncode, 2)
                    self.assertFalse(json.loads(decode_utf8(r_cli.stdout))["allowed"])

                # 3. Explicit --session-root or XXN_LOOP_SESSION_ROOT even in outside dir -> fail-closed!
                r_sr_arg = run_posix_hook(
                    shell_exe, POSIX_HOOK, ["--protocol", "exit-code", "--session-root", str(self.dirs["stage"])],
                    cwd=self.dirs["outside"], env=miss_env, stdin_bytes=ec_in,
                )
                self.assertEqual(r_sr_arg.returncode, 2)

                r_sr_env = run_posix_hook(
                    shell_exe, POSIX_HOOK, ["--protocol", "decision-json"],
                    cwd=self.dirs["outside"], env={**miss_env, "XXN_LOOP_SESSION_ROOT": str(self.dirs["stage"])}, stdin_bytes=dj_in,
                )
                self.assertEqual(r_sr_env.returncode, 0)
                self.assertEqual(json.loads(decode_utf8(r_sr_env.stdout))["decision"], "deny")

                # 4. Dangling XXN_LOOP_HOME -> fail-closed
                r_dang = run_posix_hook(
                    shell_exe, POSIX_HOOK, ["--protocol", "exit-code"],
                    cwd=self.dirs["outside"], env={**miss_env, "XXN_LOOP_HOME": str(dangling_home)}, stdin_bytes=ec_in,
                )
                self.assertEqual(r_dang.returncode, 2)

    def test_fastpath_unmarked_dirs_zero_loop_invocations_across_protocols(self) -> None:
        wt = setup_worktree_fixtures(self.root)
        counter = self.root / "spy-zero.count"
        spy = create_counting_loop_spy(self.root / "spy-zero", counter)
        env = base_env(self.dirs["loop_home"], loop_bin=str(spy))

        for name, shell_exe in self.shells:
            for dir_label, work_dir in (
                ("outside", self.dirs["outside"]),
                ("main_repo", wt["main_repo"]),
                ("unclaimed_wt", wt["unclaimed_wt"]),
            ):
                ec_in = json.dumps({
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Bash",
                    "cwd": str(work_dir),
                    "tool_input": {"command": "gh pr merge 1"},
                }).encode("utf-8")
                dj_in = json.dumps({
                    "hookEventName": "PreToolUse",
                    "cwd": str(work_dir),
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr merge 1", "Cwd": str(work_dir)}},
                }).encode("utf-8")
                cli_in = json.dumps({"command": "gh pr merge 1", "cwd": str(work_dir)}).encode("utf-8")

                with self.subTest(shell=name, dir=dir_label):
                    r_ec = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", "exit-code"], cwd=work_dir, env=env, stdin_bytes=ec_in)
                    self.assertEqual((r_ec.returncode, r_ec.stdout, r_ec.stderr), (0, b"", b""))

                    r_dj = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", "decision-json"], cwd=work_dir, env=env, stdin_bytes=dj_in)
                    self.assertEqual((r_dj.returncode, decode_utf8(r_dj.stdout).strip(), r_dj.stderr), (0, '{"decision":"allow"}', b""))

                    r_cli = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", "cli"], cwd=work_dir, env=env, stdin_bytes=cli_in)
                    self.assertEqual((r_cli.returncode, r_cli.stderr), (0, b""))
                    self.assertTrue(json.loads(decode_utf8(r_cli.stdout))["outside_loop_home"])

                    r_auto_ec = run_posix_hook(shell_exe, POSIX_HOOK, [], cwd=work_dir, env=env, stdin_bytes=ec_in)
                    self.assertEqual((r_auto_ec.returncode, r_auto_ec.stdout, r_auto_ec.stderr), (0, b"", b""))

                    r_auto_dj = run_posix_hook(shell_exe, POSIX_HOOK, [], cwd=work_dir, env=env, stdin_bytes=dj_in)
                    self.assertEqual((r_auto_dj.returncode, decode_utf8(r_auto_dj.stdout).strip(), r_auto_dj.stderr), (0, '{"decision":"allow"}', b""))

                    r_auto_cli = run_posix_hook(shell_exe, POSIX_HOOK, [], cwd=work_dir, env=env, stdin_bytes=cli_in)
                    self.assertEqual((r_auto_cli.returncode, r_auto_cli.stderr), (0, b""))
                    self.assertTrue(json.loads(decode_utf8(r_auto_cli.stdout))["outside_loop_home"])

        self.assertEqual(read_spy_count(counter), 0, "Unmarked external dirs must never invoke XXN_LOOP_BIN")

    def test_directory_alias_case_insensitive_loop_home(self) -> None:
        variant = self.root / "LOOP-HOME" / "roles"
        if not variant.is_dir():
            self.skipTest("case-sensitive filesystem")
        counter = self.root / "case.count"
        spy = create_counting_loop_spy(self.root / "case-spy", counter, delegate_to=self.loop_exe)
        env = base_env(self.dirs["loop_home"], loop_bin=str(spy))
        raw = json.dumps({"workdir": str(variant), "command": "gh pr merge 1"}).encode()
        for name, exe in self.shells:
            with self.subTest(shell=name):
                before = read_spy_count(counter)
                result = run_posix_hook(exe, POSIX_HOOK, ["--protocol", "exit-code"],
                                        cwd=self.dirs["outside"], env=env, stdin_bytes=raw)
                self.assertEqual((result.returncode, result.stdout), (2, b""), result.stderr)
                self.assertEqual(read_spy_count(counter) - before, 1)

    def test_claimed_worktree_markers_and_payload_cwd_fall_back_and_fail_closed(self) -> None:
        wt = setup_worktree_fixtures(self.root)
        counter = self.root / "spy-claimed.count"
        spy = create_counting_loop_spy(self.root / "spy-claimed", counter, delegate_to=self.loop_exe)
        live_env = base_env(self.dirs["loop_home"], loop_bin=str(spy))
        miss_env = base_env(self.dirs["loop_home"], loop_bin="/nonexistent/loop-missing", clear_path=True)
        sh_exe = self.shells[0][1]

        ec_cmd = json.dumps({
            "hook_event_name": "PreToolUse", "tool_name": "Bash",
            "tool_input": {"command": "gh pr merge 1"},
        }).encode("utf-8")
        dj_cmd = json.dumps({
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr merge 1"}},
        }).encode("utf-8")

        for label in ("claimed_wt", "corrupt_wt", "claimed_sub", "claimed_rel_wt", "claimed_nested_sub"):
            target = wt[label]
            before = read_spy_count(counter)
            with self.subTest(marker_dir=label):
                r_live = run_posix_hook(sh_exe, POSIX_HOOK, ["--protocol", "exit-code"], cwd=target, env=live_env, stdin_bytes=ec_cmd)
                self.assertEqual(r_live.returncode, 2, decode_utf8(r_live.stderr))
                self.assertEqual(read_spy_count(counter), before + 1)

                r_miss_ec = run_posix_hook(sh_exe, POSIX_HOOK, ["--protocol", "exit-code"], cwd=target, env=miss_env, stdin_bytes=ec_cmd)
                self.assertEqual(r_miss_ec.returncode, 2)
                self.assertIn("LOOP GUARD FAIL-CLOSED:", decode_utf8(r_miss_ec.stderr))

                r_miss_dj = run_posix_hook(sh_exe, POSIX_HOOK, ["--protocol", "decision-json"], cwd=target, env=miss_env, stdin_bytes=dj_cmd)
                self.assertEqual(r_miss_dj.returncode, 0)
                self.assertEqual(json.loads(decode_utf8(r_miss_dj.stdout))["decision"], "deny")

        # Unparseable `.git` file cannot be proven clean -> fails closed when `loop` is missing
        r_bad_dg = run_posix_hook(sh_exe, POSIX_HOOK, ["--protocol", "exit-code"], cwd=wt["bad_dotgit_dir"], env=miss_env, stdin_bytes=ec_cmd)
        self.assertEqual(r_bad_dg.returncode, 2)

        # Payload `cwd` / `Cwd` pointing into claimed worktree while process pwd is outside
        outside = self.dirs["outside"]
        for label, target in (("claimed_cwd", wt["claimed_wt"]), ("corrupt_cwd", wt["corrupt_wt"])):
            ec_payload = json.dumps({
                "hook_event_name": "PreToolUse", "tool_name": "Bash",
                "cwd": str(target), "tool_input": {"command": "gh pr merge 1"},
            }).encode("utf-8")
            dj_payload = json.dumps({
                "hookEventName": "PreToolUse", "cwd": str(outside),
                "toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr merge 1", "Cwd": str(target)}},
            }).encode("utf-8")
            with self.subTest(payload_target=label):
                before = read_spy_count(counter)
                r_ec = run_posix_hook(sh_exe, POSIX_HOOK, ["--protocol", "exit-code"], cwd=outside, env=live_env, stdin_bytes=ec_payload)
                self.assertEqual(r_ec.returncode, 2, decode_utf8(r_ec.stderr))
                r_dj = run_posix_hook(sh_exe, POSIX_HOOK, ["--protocol", "decision-json"], cwd=outside, env=live_env, stdin_bytes=dj_payload)
                self.assertEqual(r_dj.returncode, 0)
                self.assertEqual(json.loads(decode_utf8(r_dj.stdout))["decision"], "deny")
                self.assertEqual(read_spy_count(counter), before + 2)

                r_miss_ec = run_posix_hook(sh_exe, POSIX_HOOK, ["--protocol", "exit-code"], cwd=outside, env=miss_env, stdin_bytes=ec_payload)
                self.assertEqual(r_miss_ec.returncode, 2)
                r_miss_dj = run_posix_hook(sh_exe, POSIX_HOOK, ["--protocol", "decision-json"], cwd=outside, env=miss_env, stdin_bytes=dj_payload)
                self.assertEqual(r_miss_dj.returncode, 0)
                self.assertEqual(json.loads(decode_utf8(r_miss_dj.stdout))["decision"], "deny")

    def test_te5_short_pipe_and_embedded_nul(self):
        import time

        outside = self.dirs["outside"]
        env = base_env(self.dirs["loop_home"], loop_bin="/nonexistent/loop", clear_path=True)
        for name, shell in self.shells:
            for tail, expected in ((b'b"}', 0), (b'\0b"}', 2),
                                   (b'", "cwd":' + json.dumps(str(self.dirs["stage"])).encode() + b'}', 2)):
                with self.subTest(shell=name, tail=tail), subprocess.Popen(
                    [shell, str(POSIX_HOOK), "--protocol", "exit-code"], cwd=outside, env=env,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                ) as proc:
                    proc.stdin.write(b'{"cmd":"a')
                    proc.stdin.flush()
                    time.sleep(0.03)
                    _, err = proc.communicate(tail, timeout=10)
                    self.assertEqual(proc.returncode, expected, err)
                    if b"\0" in tail:
                        self.assertIn(b"NUL", err)

    def test_te5_short_pipe_forwards_every_chunk_at_eof(self) -> None:
        import time

        chunks = (b'{"cmd":"a', b'\0bc', b'def"}')
        for name, shell in self.shells:
            dump = self.root / f"{name}.stdin"
            spy = create_counting_loop_spy(self.root / name, self.root / "calls", dump_stdin_to=dump)
            with self.subTest(shell=name), subprocess.Popen(
                [shell, str(POSIX_HOOK), "--protocol", "exit-code"], cwd=self.dirs["outside"],
                env=base_env(self.dirs["loop_home"], loop_bin=str(spy)),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as proc:
                for chunk in chunks[:-1]:
                    proc.stdin.write(chunk)
                    proc.stdin.flush()
                    time.sleep(0.03)
                _, err = proc.communicate(chunks[-1], timeout=10)
                self.assertEqual(proc.returncode, 0, err)
                self.assertTrue(dump.exists(), "NUL input must reach the guard")
                self.assertEqual(dump.read_bytes(), b"".join(chunks))

    def test_posix_mandatory_fallback_matrix_and_over_64kb_untruncated_forwarding(self) -> None:
        wt = setup_worktree_fixtures(self.root)
        outside = self.dirs["outside"]
        counter = self.root / "spy-fb.count"
        dump_file = self.root / "spy-stdin.bin"
        spy = create_counting_loop_spy(self.root / "spy-fb", counter, dump_stdin_to=dump_file)
        spy_env = base_env(self.dirs["loop_home"], loop_bin=str(spy))
        live_env = base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        sh_exe = self.shells[0][1]

        cases: list[tuple[str, bytes]] = [
            ("backslash_cwd", json.dumps({"cwd": f"{outside}\\sub", "command": "git status"}).encode("utf-8")),
            ("relative_cwd", json.dumps({"cwd": "relative/sub", "command": "git status"}).encode("utf-8")),
            ("missing_cwd", json.dumps({"cwd": str(self.root / "no-such-dir"), "command": "git status"}).encode("utf-8")),
            ("unicode_escape", b'{"\\u0063wd":"/tmp","command":"git status"}'),
            ("escaped_cwd_key", json.dumps({
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": json.dumps({"cwd": str(wt["claimed_wt"]), "CommandLine": "gh pr merge 1"})},
            }).encode("utf-8")),
            ("session_root", json.dumps({"cwd": str(outside), "session_root": str(self.dirs["stage"]), "command": "git status"}).encode("utf-8")),
            ("workspace_paths_managed", json.dumps({"workspacePaths": [str(self.dirs["stage"]), str(outside)], "command": "git status"}).encode("utf-8")),
            ("workspace_paths_missing_mixed", json.dumps({"workspacePaths": [str(self.root / "no-such-wp"), str(outside)], "command": "git status"}).encode("utf-8")),
            ("workspace_paths_escaped", json.dumps({"workspacePaths": [f"{outside}\\sub", str(outside)], "command": "git status"}).encode("utf-8")),
            ("workspace_paths_non_array", json.dumps({"workspacePaths": str(outside), "command": "git status"}).encode("utf-8")),
            ("workspace_paths_truncated", f'{{"workspacePaths":["{outside}"'.encode("utf-8")),
            ("multiline_managed", json.dumps({"command": 'printf "a"\n{}' * 2500,
                                               "cwd": str(wt["claimed_wt"])}).encode()),
            ("multiline_embedded_scope", json.dumps({"command": "a" * 5000 + '\n{"cwd":"/tmp"}'}).encode()),
            ("nul_byte", b'{"cwd":"' + str(outside).encode("utf-8") + b'","command":"git\x00status"}'),
        ]
        for label, payload in cases:
            before = read_spy_count(counter)
            with self.subTest(fallback_case=label):
                r = run_posix_hook(sh_exe, POSIX_HOOK, ["--protocol", "exit-code"], cwd=outside, env=spy_env, stdin_bytes=payload)
                self.assertEqual(r.returncode, 0, decode_utf8(r.stderr))
                self.assertEqual(read_spy_count(counter), before + 1, f"{label} must fall back to Python")
                self.assertEqual(dump_file.read_bytes(), payload, f"{label} stdin bytes must be forwarded verbatim")

        # Escaped `\"cwd\"` pointing to claimed worktree inside stringified args MUST be blocked by real Python
        escaped_claimed = cases[4][1]
        r_esc_blk = run_posix_hook(sh_exe, POSIX_HOOK, ["--protocol", "decision-json"], cwd=outside, env=live_env, stdin_bytes=escaped_claimed)
        self.assertEqual(r_esc_blk.returncode, 0)
        self.assertEqual(json.loads(decode_utf8(r_esc_blk.stdout))["decision"], "deny")

        # > 64KB payload (72KB) with claimed worktree cwd past byte 65536: verbatim forwarding + real Python block
        pad = "x" * 70000
        big_payload = json.dumps({
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "gh pr merge 1", "note": pad},
            "cwd": str(wt["claimed_wt"]),
        }).encode("utf-8")
        self.assertGreater(len(big_payload), 65536)

        for name, shell_exe in self.shells:
            with self.subTest(over_64kb_shell=name):
                before = read_spy_count(counter)
                r_spy = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", "exit-code"], cwd=outside, env=spy_env, stdin_bytes=big_payload)
                self.assertEqual(r_spy.returncode, 0, decode_utf8(r_spy.stderr))
                self.assertEqual(read_spy_count(counter), before + 1)
                self.assertEqual(dump_file.read_bytes(), big_payload, "Over-64KB stdin was truncated or corrupted")

        r_big_blk = run_posix_hook(sh_exe, POSIX_HOOK, ["--protocol", "exit-code"], cwd=outside, env=live_env, stdin_bytes=big_payload)
        self.assertEqual(r_big_blk.returncode, 2, decode_utf8(r_big_blk.stderr))

        # Regression (verifier FF1): >64KB claimed-cwd payload under missing/crash/timeout/invalid-timeout AND small payload under invalid-timeout MUST fail closed
        small_dj = json.dumps({
            "hookEventName": "PreToolUse", "cwd": str(wt["claimed_wt"]),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git push -f"}},
        }).encode("utf-8")
        big_dj = json.dumps({
            "hookEventName": "PreToolUse", "cwd": str(wt["claimed_wt"]),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git push -f", "note": pad}},
        }).encode("utf-8")
        self.assertGreater(len(big_dj), 65536)
        crash_stub = self.root / "crash-loop"
        crash_stub.write_text("#!/bin/sh\nexit 17\n", encoding="utf-8")
        crash_stub.chmod(0o755)
        hang_stub = self.root / "hang-loop"
        hang_stub.write_text("#!/bin/sh\n/bin/sleep 5\n", encoding="utf-8")
        hang_stub.chmod(0o755)
        miss_env = base_env(self.dirs["loop_home"], loop_bin="/nonexistent/loop-missing", clear_path=True)
        for label, pay, env_override in (
            ("small_invalid_timeout", small_dj, {**live_env, "XXN_LOOP_GUARD_TIMEOUT_SECONDS": "0"}),
            ("big_missing", big_dj, miss_env),
            ("big_invalid_timeout", big_dj, {**live_env, "XXN_LOOP_GUARD_TIMEOUT_SECONDS": "0"}),
            ("big_crash", big_dj, base_env(self.dirs["loop_home"], loop_bin=str(crash_stub))),
            ("big_timeout", big_dj, base_env(self.dirs["loop_home"], loop_bin=str(hang_stub), extra={"XXN_LOOP_GUARD_TIMEOUT_SECONDS": "0.3"})),
        ):
            with self.subTest(fallback_fail_closed=label):
                r_fc = run_posix_hook(sh_exe, POSIX_HOOK, ["--protocol", "decision-json"], cwd=outside, env=env_override, stdin_bytes=pay)
                self.assertEqual(r_fc.returncode, 0, decode_utf8(r_fc.stderr))
                self.assertEqual(json.loads(decode_utf8(r_fc.stdout))["decision"], "deny")
                self.assertIn("LOOP GUARD FAIL-CLOSED:", decode_utf8(r_fc.stderr))

    def test_unclosed_stdin_bounded_timeout_outside_and_managed_live_and_missing_loop(self) -> None:
        wt = setup_worktree_fixtures(self.root)
        counter = self.root / "spy-unclosed.count"
        spy = create_counting_loop_spy(self.root / "spy-unclosed", counter, delegate_to=self.loop_exe)
        live_env = base_env(self.dirs["loop_home"], loop_bin=str(spy), extra={"XXN_LOOP_GUARD_TIMEOUT_SECONDS": "0.3"})
        miss_env = base_env(self.dirs["loop_home"], loop_bin="/nonexistent/loop-missing", clear_path=True, extra={"XXN_LOOP_GUARD_TIMEOUT_SECONDS": "0.3"})
        sh_exe = self.shells[0][1]
        partial = b'{"hook_event_name":"PreToolUse"'

        # Outside unmarked dir + unclosed stdin: allows timely under both live & missing loop, 0 spy calls
        for label, env in (("live", live_env), ("missing", miss_env)):
            with self.subTest(scope="outside", mode=label):
                rc, out_b, err_b, elapsed = run_hook_unclosed_stdin(
                    [sh_exe, str(POSIX_HOOK)], cwd=self.dirs["outside"], env=env, partial_bytes=partial,
                )
                self.assertEqual((rc, out_b, err_b), (0, b"", b""))
                self.assertLess(elapsed, 3.5)
        self.assertEqual(read_spy_count(counter), 0)

        # Unclosed stdin from outside pwd carrying an extractable claimed worktree cwd MUST fail closed on timeout
        partial_claimed = json.dumps({
            "hookEventName": "PreToolUse",
            "cwd": str(wt["claimed_wt"]),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git push -f"}},
        }).encode("utf-8")
        for env_label, env in (("live", live_env), ("missing", miss_env)):
            with self.subTest(scope="outside_partial_claimed_cwd", mode=env_label):
                rc, out_b, err_b, elapsed = run_hook_unclosed_stdin(
                    [sh_exe, str(POSIX_HOOK)], cwd=self.dirs["outside"], env=env, partial_bytes=partial_claimed,
                )
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(decode_utf8(out_b))["decision"], "deny")
                self.assertIn("LOOP GUARD FAIL-CLOSED:", decode_utf8(err_b))
                self.assertLess(elapsed, 3.5)

        # Unclosed stdin carrying managed, truncated, or clean-prefix scope signals MUST fail closed on timeout
        for wp_label, wp_partial in (
            ("workdir_partial", b'{"hookEventName":"PreToolUse","workdir":"'),
            ("wp_claimed", json.dumps({"hookEventName": "PreToolUse", "workspacePaths": [str(wt["claimed_wt"]), str(self.dirs["outside"])]}).encode("utf-8")),
            ("wp_truncated", f'{{"hookEventName":"PreToolUse","workspacePaths":["{self.dirs["outside"]}"'.encode("utf-8")),
            ("wp_clean_prefix_unfinished", f'{{"hookEventName":"PreToolUse","workspacePaths":["{self.dirs["outside"]}"],'.encode("utf-8")),
            ("cwd_clean_prefix_unfinished", f'{{"hookEventName":"PreToolUse","cwd":"{self.dirs["outside"]}",'.encode("utf-8")),
        ):
            for env_label, env in (("live", live_env), ("missing", miss_env)):
                with self.subTest(scope=wp_label, mode=env_label):
                    rc, out_b, err_b, elapsed = run_hook_unclosed_stdin(
                        [sh_exe, str(POSIX_HOOK)], cwd=self.dirs["outside"], env=env, partial_bytes=wp_partial,
                    )
                    self.assertEqual(rc, 0)
                    self.assertEqual(json.loads(decode_utf8(out_b))["decision"], "deny")
                    self.assertIn("LOOP GUARD FAIL-CLOSED:", decode_utf8(err_b))
                    self.assertLess(elapsed, 3.5)

        # Claimed worktree & Loop home + unclosed stdin: fail-closed timely under both live & missing loop
        for scope_label, target_dir in (("claimed_wt", wt["claimed_wt"]), ("stage", self.dirs["stage"])):
            for env_label, env in (("live", live_env), ("missing", miss_env)):
                with self.subTest(scope=scope_label, mode=env_label):
                    rc, out_b, err_b, elapsed = run_hook_unclosed_stdin(
                        [sh_exe, str(POSIX_HOOK)], cwd=target_dir, env=env, partial_bytes=partial,
                    )
                    self.assertEqual((rc, out_b), (2, b""))
                    self.assertIn("LOOP GUARD FAIL-CLOSED:", decode_utf8(err_b))
                    self.assertLess(elapsed, 3.5)

    def test_posix_workspace_paths_clean_fastpath_zero_python_c8_and_unified_fail_closed(self) -> None:
        wt = setup_worktree_fixtures(self.root)
        outside = self.dirs["outside"]
        similar = self.dirs["similar_outside"]
        counter = self.root / "spy-wp.count"
        spy = create_counting_loop_spy(self.root / "spy-wp", counter, delegate_to=self.loop_exe)
        spy_env = base_env(self.dirs["loop_home"], loop_bin=str(spy))
        live_env = base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        miss_env = base_env(self.dirs["loop_home"], loop_bin="/nonexistent/loop-missing", clear_path=True)
        sh_exe = self.shells[0][1]

        # 1. Clean outside workspacePaths: 0 Python across sh/bash/zsh
        clean_payloads = (
            ("cwd_and_wp", json.dumps({
                "hookEventName": "PreToolUse", "cwd": str(outside), "workspacePaths": [str(outside)],
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
            }).encode("utf-8")),
            ("wp_only_multi", json.dumps({
                "hookEventName": "PreToolUse", "workspacePaths": [str(outside), str(similar)],
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
            }).encode("utf-8")),
            ("wp_empty", json.dumps({
                "hookEventName": "PreToolUse", "cwd": str(outside), "workspacePaths": [],
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
            }).encode("utf-8")),
        )
        for sh_name, shell_exe in self.shells:
            for label, payload in clean_payloads:
                with self.subTest(shell=sh_name, clean_wp=label):
                    before = read_spy_count(counter)
                    r = run_posix_hook(shell_exe, POSIX_HOOK, [], cwd=outside, env=spy_env, stdin_bytes=payload)
                    self.assertEqual((r.returncode, decode_utf8(r.stdout).strip(), r.stderr), (0, '{"decision":"allow"}', b""))
                    self.assertEqual(read_spy_count(counter), before, f"{label} must stay on zero-Python fast-path")

        # 2. Managed / uncertain workspacePaths: monotonic (never cleared by clean sibling) & fail-closed on fallback
        crash_stub = self.root / "crash-wp"
        crash_stub.write_text("#!/bin/sh\nexit 19\n", encoding="utf-8")
        crash_stub.chmod(0o755)
        hang_stub = self.root / "hang-wp"
        hang_stub.write_text("#!/bin/sh\n/bin/sleep 5\n", encoding="utf-8")
        hang_stub.chmod(0o755)
        fallback_envs = (
            ("missing", miss_env),
            ("crash", base_env(self.dirs["loop_home"], loop_bin=str(crash_stub))),
            ("timeout", base_env(self.dirs["loop_home"], loop_bin=str(hang_stub), extra={"XXN_LOOP_GUARD_TIMEOUT_SECONDS": "0.3"})),
        )
        fc_payloads = (
            ("stage_then_clean", json.dumps({"hookEventName": "PreToolUse", "workspacePaths": [str(self.dirs["stage"]), str(outside)]}).encode("utf-8")),
            ("clean_then_claimed", json.dumps({"hookEventName": "PreToolUse", "workspacePaths": [str(outside), str(wt["claimed_wt"])]}).encode("utf-8")),
            ("corrupt_then_clean", json.dumps({"hookEventName": "PreToolUse", "workspacePaths": [str(wt["corrupt_wt"]), str(outside)]}).encode("utf-8")),
            ("missing_then_clean", json.dumps({"hookEventName": "PreToolUse", "workspacePaths": [str(self.root / "missing-wp"), str(outside)]}).encode("utf-8")),
            ("escaped_then_clean", b'{"hookEventName":"PreToolUse","workspacePaths":["\\/tmp","' + str(outside).encode("utf-8") + b'"]}'),
            ("non_array", json.dumps({"hookEventName": "PreToolUse", "workspacePaths": str(outside)}).encode("utf-8")),
            ("truncated", f'{{"hookEventName":"PreToolUse","workspacePaths":["{outside}"'.encode("utf-8")),
            ("bad_explicit_with_managed_wp", json.dumps({
                "hookEventName": "PreToolUse", "cwd": str(outside), "workspacePaths": [str(self.dirs["stage"])],
                "toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr merge 1", "Cwd": str(self.root / "no-such-cwd")}},
            }).encode("utf-8")),
        )
        for label, payload in fc_payloads:
            for env_label, env in fallback_envs:
                with self.subTest(fail_closed_wp=label, fallback=env_label):
                    r_fc = run_posix_hook(sh_exe, POSIX_HOOK, [], cwd=outside, env=env, stdin_bytes=payload)
                    self.assertEqual(r_fc.returncode, 0, decode_utf8(r_fc.stderr))
                    self.assertEqual(json.loads(decode_utf8(r_fc.stdout))["decision"], "deny")
                    self.assertIn("LOOP GUARD FAIL-CLOSED:", decode_utf8(r_fc.stderr))

        # 4. C8 explicit-dir priority: applies ONLY when ALL valid explicit dirs are confirmed clean
        c8_clean_payload = json.dumps({
            "hookEventName": "PreToolUse",
            "cwd": str(outside),
            "workspacePaths": [str(self.dirs["stage"]), str(outside)],
            "toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr merge 1", "Cwd": str(outside)}},
        }).encode("utf-8")
        r_c8_live = run_posix_hook(sh_exe, POSIX_HOOK, ["--protocol", "decision-json"], cwd=outside, env=live_env, stdin_bytes=c8_clean_payload)
        self.assertEqual((r_c8_live.returncode, decode_utf8(r_c8_live.stdout).strip()), (0, '{"decision":"allow"}'))
        r_c8_miss = run_posix_hook(sh_exe, POSIX_HOOK, ["--protocol", "decision-json"], cwd=outside, env=miss_env, stdin_bytes=c8_clean_payload)
        self.assertEqual((r_c8_miss.returncode, decode_utf8(r_c8_miss.stdout).strip()), (0, '{"decision":"allow"}'))

        # 5. Invalid timeout in managed pwd + clean payload cwd preserves specific `_DIR_FAIL_REASON`
        inv_to_env = {**miss_env, "XXN_LOOP_GUARD_TIMEOUT_SECONDS": "0"}
        clean_cwd_payload = json.dumps({"hookEventName": "PreToolUse", "cwd": str(outside)}).encode("utf-8")
        r_reason = run_posix_hook(sh_exe, POSIX_HOOK, [], cwd=self.dirs["stage"], env=inv_to_env, stdin_bytes=clean_cwd_payload)
        self.assertEqual(r_reason.returncode, 0)
        self.assertEqual(json.loads(decode_utf8(r_reason.stdout))["decision"], "deny")
        self.assertIn("inside Loop home", decode_utf8(r_reason.stderr))

    def test_fast_exit_watchdog_cancellation_never_false_timeouts_under_dash(self) -> None:
        shell_exe = shutil.which("dash") or self.shells[0][1]
        outside = self.dirs["outside"]
        loop_bin = shutil.which("true")
        if not loop_bin:
            fast_stub = self.root / "fast-allow-loop"
            fast_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fast_stub.chmod(0o755)
            loop_bin = str(fast_stub)
        env = base_env(
            self.dirs["loop_home"],
            loop_bin=loop_bin,
            extra={"XXN_LOOP_GUARD_TIMEOUT_SECONDS": "2"},
        )
        payload = json.dumps({"cwd": f"{outside}\\sub", "command": "git status"}).encode("utf-8")

        def _run_batch(_: int) -> list[tuple[int, str]]:
            failures: list[tuple[int, str]] = []
            for _i in range(8):
                res = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", "exit-code"], cwd=outside, env=env, stdin_bytes=payload)
                if res.returncode != 0 or res.stderr:
                    failures.append((res.returncode, decode_utf8(res.stderr)))
            return failures

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            all_failures = [item for batch in pool.map(_run_batch, range(8)) for item in batch]
        self.assertEqual(all_failures, [], f"False watchdog timeout under {shell_exe}: {all_failures[:3]}")


if __name__ == "__main__":
    unittest.main()
