"""5.10 Thin guard hook static/packaging checks & POSIX E2E tests."""

from __future__ import annotations

import importlib.resources
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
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
    create_posix_argv_echo_stub,
    decode_utf8,
    resolve_loop_exe,
    run_posix_hook,
    setup_workspace_dirs,
)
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

        # 5. Performance & zero-Python proof: outside thin-shell fallback never invokes python and stays fast
        sh_exe = self.shells[0][1]
        spy_dir = self.root / "spy-python-bin"
        spy_dir.mkdir(exist_ok=True)
        spy_marker = self.root / "outside-python-invoked.marker"
        for py_name in ("python", "python3"):
            spy_py = spy_dir / py_name
            spy_py.write_text(f"#!/bin/sh\necho invoked > '{spy_marker}'\nexit 99\n", encoding="utf-8")
            spy_py.chmod(0o755)
        spy_env = {**miss_env, "PATH": f"{spy_dir}{os.pathsep}{miss_env.get('PATH', '')}"}
        run_posix_hook(sh_exe, POSIX_HOOK, ["--protocol", "exit-code"], cwd=self.dirs["outside"], env=spy_env, stdin_bytes=ec_in)
        self.assertFalse(spy_marker.exists(), "Outside thin-shell fallback must not invoke python")
        runs = 5
        samples: list[float] = []
        for _ in range(runs):
            t0 = time.perf_counter()
            r_perf = run_posix_hook(sh_exe, POSIX_HOOK, ["--protocol", "exit-code"], cwd=self.dirs["outside"], env=spy_env, stdin_bytes=ec_in)
            samples.append((time.perf_counter() - t0) * 1000.0)
            self.assertEqual(r_perf.returncode, 0)
        self.assertFalse(spy_marker.exists(), "Outside thin-shell fallback invoked python")
        median_ms = sorted(samples)[len(samples) // 2]
        self.assertLess(median_ms, 50.0, f"Outside thin-shell dry-run median {median_ms:.1f}ms (budget < 50ms)")


if __name__ == "__main__":
    unittest.main()
