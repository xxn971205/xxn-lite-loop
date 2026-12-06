"""5.10 Thin guard hook static/packaging checks & POSIX E2E tests (Issue #7 PR 2B)."""

from __future__ import annotations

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
    FALSE_POSITIVE_PYPROJECT,
    MULTILINE_FALSE_POSITIVE_PYPROJECT,
    POSIX_HOOK,
    PS_HOOK,
    REPO_ROOT,
    SAME_LINE_MULTILINE_TRUE_PYPROJECT,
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
        proc = subprocess.run(
            [loop_exe, "guard", "--print-hook-paths"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        cli_info = json.loads(decode_utf8(proc.stdout))
        self.assertTrue(cli_info["posix_exists"])
        self.assertTrue(cli_info["powershell_exists"])
        self.assertEqual(Path(cli_info["posix"]).resolve(), POSIX_HOOK.resolve())
        self.assertEqual(Path(cli_info["powershell"]).resolve(), PS_HOOK.resolve())

        pkg_hooks = importlib.resources.files("xxn_lite_loop").joinpath("hooks")
        self.assertTrue(pkg_hooks.joinpath("loop-guard.sh").is_file())
        self.assertTrue(pkg_hooks.joinpath("loop-guard.ps1").is_file())
        pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('packages = ["src/xxn_lite_loop"]', pyproject_text)

    def test_static_redlines_line_endings_permissions_and_syntax(self) -> None:
        gitattributes = REPO_ROOT / ".gitattributes"
        self.assertTrue(gitattributes.is_file(), ".gitattributes must exist to lock loop-guard.sh LF")
        ga_lines = [line.strip() for line in gitattributes.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertIn("src/xxn_lite_loop/hooks/loop-guard.sh text eol=lf", ga_lines)

        sh_raw = POSIX_HOOK.read_bytes()
        ps_raw = PS_HOOK.read_bytes()
        helpers_file = TESTS_DIR / "hooks_e2e_helpers.py"
        ps_test_file = TESTS_DIR / "test_hooks_powershell_e2e.py"

        self.assertTrue(sh_raw.startswith(b"#!/bin/sh\n"), "loop-guard.sh must start with #!/bin/sh and LF")
        self.assertNotIn(b"\r\n", sh_raw, "loop-guard.sh working tree file must use LF line endings only")
        self.assertFalse(sh_raw.startswith(b"\xef\xbb\xbf"), "loop-guard.sh must not contain UTF-8 BOM")

        self.assertFalse(ps_raw.startswith(b"\xef\xbb\xbf"), "loop-guard.ps1 must be UTF-8 without BOM")
        if os.name != "nt":
            self.assertNotIn(b"\r\n", ps_raw, "loop-guard.ps1 must use LF line endings on POSIX")

        sh_text = sh_raw.decode("utf-8")
        ps_text = ps_raw.decode("utf-8")
        test_files = (
            ("hooks_e2e_helpers.py", helpers_file.read_text(encoding="utf-8")),
            ("test_hooks_e2e.py", Path(__file__).read_text(encoding="utf-8")),
            ("test_hooks_powershell_e2e.py", ps_test_file.read_text(encoding="utf-8")),
        )

        for label, text in (("loop-guard.sh", sh_text), ("loop-guard.ps1", ps_text), *test_files):
            self.assertEqual(check_no_host_call_table(text), [], f"Forbidden host reference in {label}")

        for label, text in test_files:
            self.assertLess(len(text.splitlines()), 900, f"{label} must stay strictly < 900 lines")

        # PowerShell script must NOT declare a top-level param(...) block before its first function.
        top_code = "\n".join(
            line for line in ps_text.split("function ", 1)[0].splitlines() if not line.lstrip().startswith("#")
        )
        self.assertNotIn("param(", top_code.lower())
        self.assertNotIn("cmdletbinding", top_code.lower())

        # POSIX executable mode and syntax checks
        if os.name != "nt":
            st_mode = POSIX_HOOK.stat().st_mode
            self.assertTrue(bool(st_mode & stat.S_IXUSR), "loop-guard.sh must be user-executable (755)")
            self.assertTrue(os.access(POSIX_HOOK, os.X_OK))
            for name, shell_exe in available_posix_shells():
                with self.subTest(syntax_shell=name):
                    chk = subprocess.run([shell_exe, "-n", str(POSIX_HOOK)], capture_output=True, check=False)
                    self.assertEqual(chk.returncode, 0, chk.stderr.decode("utf-8", errors="replace"))

        git_exe = shutil.which("git")
        if git_exe:
            # Verify committed git blobs for both hooks contain no CRLF (immune to Windows core.autocrlf)
            for rel in ("src/xxn_lite_loop/hooks/loop-guard.sh", "src/xxn_lite_loop/hooks/loop-guard.ps1"):
                exists = subprocess.run(
                    [git_exe, "cat-file", "-e", f"HEAD:{rel}"],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    check=False,
                )
                if exists.returncode == 0:
                    blob = subprocess.run(
                        [git_exe, "cat-file", "blob", f"HEAD:{rel}"],
                        cwd=str(REPO_ROOT),
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(blob.returncode, 0)
                    self.assertNotIn(b"\r\n", blob.stdout, f"git blob HEAD:{rel} must not contain CRLF")

            # Legacy v2 .mjs hooks must remain untouched relative to origin/main
            verify_ref = subprocess.run(
                [git_exe, "rev-parse", "--verify", "origin/main"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                check=False,
            )
            if verify_ref.returncode == 0:
                diff = subprocess.run(
                    [
                        git_exe,
                        "diff",
                        "--name-only",
                        "origin/main",
                        "--",
                        "hooks/guard-command.mjs",
                        "hooks/install-hooks.mjs",
                    ],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(diff.returncode, 0)
                self.assertEqual(
                    diff.stdout.strip(),
                    "",
                    "Legacy hooks/guard-command.mjs or install-hooks.mjs must not be modified",
                )


@unittest.skipIf(os.name == "nt", "POSIX shell E2E tests run on macOS/Linux")
class TestPosixHookEndToEnd(unittest.TestCase):
    """End-to-end subprocess verification of `loop-guard.sh` across sh/bash/zsh."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dirs = setup_workspace_dirs(self.root)
        self.loop_exe = resolve_loop_exe()
        self.shells = available_posix_shells()
        self.assertTrue(self.shells, "No POSIX shell found")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_outside_loop_home_all_three_input_modes_and_option_passthrough(self) -> None:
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

                r4 = run_posix_hook(
                    shell_exe, POSIX_HOOK, ["--", ""], cwd=self.dirs["stage"], env=env, stdin_bytes=b"{invalid"
                )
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
                    env_sr = {**env, "XXN_LOOP_SESSION_ROOT": stage_str}
                    r = run_posix_hook(shell_exe, POSIX_HOOK, ["--", cmd], cwd=outside, env=env_sr)
                    self.assertEqual(r.returncode, 2, f"{cmd}: out={decode_utf8(r.stdout)} err={decode_utf8(r.stderr)}")
                    data = json.loads(decode_utf8(r.stdout))
                    self.assertFalse(data["allowed"])
                    self.assertEqual(data["session_root_source"], "env")

                with self.subTest(shell=name, entry="arg", cmd=cmd):
                    r = run_posix_hook(
                        shell_exe, POSIX_HOOK, ["--session-root", stage_str, "--", cmd], cwd=outside, env=env
                    )
                    self.assertEqual(r.returncode, 2, f"{cmd}: err={decode_utf8(r.stderr)}")
                    data = json.loads(decode_utf8(r.stdout))
                    self.assertFalse(data["allowed"])
                    self.assertEqual(data["session_root_source"], "arg")

                with self.subTest(shell=name, entry="stdin_json", cmd=cmd):
                    payload = json.dumps({"command": cmd, "session_root": stage_str, "cwd": str(outside)}).encode(
                        "utf-8"
                    )
                    r = run_posix_hook(shell_exe, POSIX_HOOK, [], cwd=outside, env=env, stdin_bytes=payload)
                    self.assertEqual(r.returncode, 2, f"{cmd}: err={decode_utf8(r.stderr)}")
                    data = json.loads(decode_utf8(r.stdout))
                    self.assertFalse(data["allowed"])
                    self.assertEqual(data["session_root_source"], "stdin")

            with self.subTest(shell=name, entry="multi_arg_commit"):
                r = run_posix_hook(
                    shell_exe,
                    POSIX_HOOK,
                    ["--session-root=" + stage_str, "--", "git", "commit", "-m", "Closes #1"],
                    cwd=outside,
                    env=env,
                )
                self.assertEqual(r.returncode, 2, decode_utf8(r.stderr))

    def test_allowed_commands_follow_boundaries_and_utf8_partner_paths(self) -> None:
        env = base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        for name, shell_exe in self.shells:
            with self.subTest(shell=name):
                r_push = run_posix_hook(
                    shell_exe,
                    POSIX_HOOK,
                    ["--", "git push origin HEAD:refs/heads/loopwork/a"],
                    cwd=self.dirs["stage"],
                    env=env,
                )
                self.assertEqual(r_push.returncode, 0, decode_utf8(r_push.stderr))
                self.assertTrue(json.loads(decode_utf8(r_push.stdout))["allowed"])

                for ro_cmd in ("git log -n 5", "git diff", "git show HEAD"):
                    r_ro = run_posix_hook(shell_exe, POSIX_HOOK, ["--", ro_cmd], cwd=self.dirs["follow"], env=env)
                    self.assertEqual(r_ro.returncode, 0, f"{ro_cmd}: {decode_utf8(r_ro.stderr)}")

                for wr_cmd in ("git commit -m x", "git push origin loopwork/a"):
                    r_wr = run_posix_hook(shell_exe, POSIX_HOOK, ["--", wr_cmd], cwd=self.dirs["follow"], env=env)
                    self.assertEqual(r_wr.returncode, 2, f"{wr_cmd}: {decode_utf8(r_wr.stderr)}")

                r_partner = run_posix_hook(
                    shell_exe, POSIX_HOOK, ["--", "loop doctor --write-host-yaml"], cwd=self.dirs["partner"], env=env
                )
                self.assertEqual(r_partner.returncode, 0, decode_utf8(r_partner.stderr))
                self.assertEqual(json.loads(decode_utf8(r_partner.stdout))["role"], "搭档")

                r_stage_doc = run_posix_hook(
                    shell_exe, POSIX_HOOK, ["--", "loop doctor --write-host-yaml"], cwd=self.dirs["stage"], env=env
                )
                self.assertEqual(r_stage_doc.returncode, 2, decode_utf8(r_stage_doc.stderr))

                zh_payload = json.dumps(
                    {"command": "loop doctor --write-host-yaml", "session_root": str(self.dirs["partner"])},
                    ensure_ascii=False,
                ).encode("utf-8")
                r_zh = run_posix_hook(
                    shell_exe, POSIX_HOOK, [], cwd=self.dirs["outside"], env=env, stdin_bytes=zh_payload
                )
                self.assertEqual(r_zh.returncode, 0, decode_utf8(r_zh.stderr))
                self.assertEqual(json.loads(decode_utf8(r_zh.stdout))["role"], "搭档")

    def test_argv_echo_forwarding_fidelity(self) -> None:
        stub = create_posix_argv_echo_stub(self.root / "posix-stub")
        env = base_env(self.dirs["loop_home"], loop_bin=str(stub), clear_path=True)
        expected = ["guard", "--shell", "posix", "--", *ARGV_ECHO_CASES]
        for name, shell_exe in self.shells:
            with self.subTest(shell=name):
                r = run_posix_hook(
                    shell_exe, POSIX_HOOK, ["--", *ARGV_ECHO_CASES], cwd=self.dirs["outside"], env=env
                )
                self.assertEqual(r.returncode, 0, decode_utf8(r.stderr))
                self.assertEqual(json.loads(decode_utf8(r.stdout)), expected)

    def test_missing_loop_fail_closed_matrix_and_tilde_expansion(self) -> None:
        symlink_to_loop = self.root / "ext-link-to-loop"
        os.symlink(self.dirs["loop_home"], symlink_to_loop)

        dangling_link = self.root / "dangling-loop-home"
        os.symlink(self.root / "deleted-target-dir", dangling_link)

        tilde_home = self.root / "fake-home"
        tilde_partner = tilde_home / ".xxn-loop" / "roles" / "搭档"
        tilde_partner.mkdir(parents=True, exist_ok=True)
        bare_tilde_root = self.root / "bare-tilde-home"
        bare_tilde_partner = bare_tilde_root / "roles" / "搭档"
        bare_tilde_partner.mkdir(parents=True, exist_ok=True)

        missing_modes = [
            ("empty_path", base_env(self.dirs["loop_home"], clear_path=True)),
            ("bad_bin", base_env(self.dirs["loop_home"], include_loop_on_path=True, loop_bin="/nonexistent/loop-bin")),
            ("empty_bin", base_env(self.dirs["loop_home"], include_loop_on_path=True, loop_bin="")),
        ]

        for name, shell_exe in self.shells:
            # Q-1: `XXN_LOOP_HOME=~/.xxn-loop` and `XXN_LOOP_HOME=~` must expand literally across sh/bash/zsh
            with self.subTest(shell=name, regression="Q-1_tilde_home"):
                tilde_env = base_env(
                    None,
                    clear_path=True,
                    extra={"HOME": str(tilde_home), "XXN_LOOP_HOME": "~/.xxn-loop"},
                )
                r_in = run_posix_hook(shell_exe, POSIX_HOOK, ["--", "git status"], cwd=tilde_partner, env=tilde_env)
                self.assertEqual(r_in.returncode, 1, f"~/.xxn-loop inside session must fail-closed: {decode_utf8(r_in.stderr)}")
                r_out = run_posix_hook(shell_exe, POSIX_HOOK, ["--", "git status"], cwd=self.dirs["outside"], env=tilde_env)
                self.assertEqual(r_out.returncode, 0, decode_utf8(r_out.stderr))

                bare_env = base_env(
                    None,
                    clear_path=True,
                    extra={"HOME": str(bare_tilde_root), "XXN_LOOP_HOME": "~"},
                )
                r_bare_in = run_posix_hook(
                    shell_exe, POSIX_HOOK, ["--", "git status"], cwd=bare_tilde_partner, env=bare_env
                )
                self.assertEqual(r_bare_in.returncode, 1)
                r_bare_out = run_posix_hook(
                    shell_exe, POSIX_HOOK, ["--", "git status"], cwd=self.dirs["outside"], env=bare_env
                )
                self.assertEqual(r_bare_out.returncode, 0, decode_utf8(r_bare_out.stderr))

            for mode_label, miss_env in missing_modes:
                with self.subTest(shell=name, mode=mode_label):
                    # 1. PWD inside loop_home -> rc=1
                    r1 = run_posix_hook(shell_exe, POSIX_HOOK, ["--", "git status"], cwd=self.dirs["stage"], env=miss_env)
                    self.assertEqual(r1.returncode, 1, decode_utf8(r1.stderr))

                    # 2. Outside PWD + Loop OR outside XXN_LOOP_SESSION_ROOT (Q-3!) -> rc=1
                    for sr_val in (str(self.dirs["stage"]), str(self.dirs["outside"]), ""):
                        r_sr_env = run_posix_hook(
                            shell_exe,
                            POSIX_HOOK,
                            ["--", "git status"],
                            cwd=self.dirs["outside"],
                            env={**miss_env, "XXN_LOOP_SESSION_ROOT": sr_val},
                        )
                        self.assertEqual(r_sr_env.returncode, 1, f"Expected rc=1 for XXN_LOOP_SESSION_ROOT={sr_val!r}")

                    # 3. Outside PWD + Loop OR outside --session-root (Q-3!) -> rc=1
                    for sr_arg in (str(self.dirs["stage"]), str(self.dirs["outside"])):
                        r_sr_arg = run_posix_hook(
                            shell_exe,
                            POSIX_HOOK,
                            ["--session-root", sr_arg, "--", "git status"],
                            cwd=self.dirs["outside"],
                            env=miss_env,
                        )
                        self.assertEqual(r_sr_arg.returncode, 1, f"Expected rc=1 for --session-root {sr_arg!r}")

                    # 4. Outside PWD + stdin JSON pipe -> rc=1
                    pipe_bytes = json.dumps({"command": "git status", "session_root": str(self.dirs["stage"])}).encode(
                        "utf-8"
                    )
                    r_pipe = run_posix_hook(
                        shell_exe, POSIX_HOOK, [], cwd=self.dirs["outside"], env=miss_env, stdin_bytes=pipe_bytes
                    )
                    self.assertEqual(r_pipe.returncode, 1)

                    # 5. Strict mode & --require-session-root -> rc=1
                    r_strict = run_posix_hook(
                        shell_exe,
                        POSIX_HOOK,
                        ["--", "git status"],
                        cwd=self.dirs["outside"],
                        env={**miss_env, "XXN_LOOP_HOOK_STRICT": "1"},
                    )
                    self.assertEqual(r_strict.returncode, 1)
                    r_req = run_posix_hook(
                        shell_exe,
                        POSIX_HOOK,
                        ["--require-session-root", "--", "git status"],
                        cwd=self.dirs["outside"],
                        env=miss_env,
                    )
                    self.assertEqual(r_req.returncode, 1)

                    # 6. Symlink into loop_home & dangling symlink XXN_LOOP_HOME -> rc=1
                    r_sym = run_posix_hook(shell_exe, POSIX_HOOK, ["--", "git status"], cwd=symlink_to_loop, env=miss_env)
                    self.assertEqual(r_sym.returncode, 1)
                    r_dang = run_posix_hook(
                        shell_exe,
                        POSIX_HOOK,
                        ["--", "git status"],
                        cwd=self.dirs["outside"],
                        env={**miss_env, "XXN_LOOP_HOME": str(dangling_link)},
                    )
                    self.assertEqual(r_dang.returncode, 1)

                    # 7. Outside PWD + no session-root + CLI/env command -> rc=0 (including similar prefix)
                    r_ok_cli = run_posix_hook(
                        shell_exe, POSIX_HOOK, ["--", "git status"], cwd=self.dirs["similar_outside"], env=miss_env
                    )
                    self.assertEqual(r_ok_cli.returncode, 0, decode_utf8(r_ok_cli.stderr))
                    r_ok_env = run_posix_hook(
                        shell_exe,
                        POSIX_HOOK,
                        [],
                        cwd=self.dirs["similar_outside"],
                        env={**miss_env, "XXN_LOOP_GUARD_COMMAND": "git status"},
                    )
                    self.assertEqual(r_ok_env.returncode, 0, decode_utf8(r_ok_env.stderr))

                    # 8. Invalid XXN_LOOP_HOME (bare root / empty / relative) -> rc=1
                    for bad_home in ("/", "", "relative/loop"):
                        r_bad = run_posix_hook(
                            shell_exe,
                            POSIX_HOOK,
                            ["--", "git status"],
                            cwd=self.dirs["outside"],
                            env={**miss_env, "XXN_LOOP_HOME": bad_home},
                        )
                        self.assertEqual(r_bad.returncode, 1, f"Expected rc=1 for XXN_LOOP_HOME={bad_home!r}")

                    # 9. macOS case-variant bypass defense on PWD (without --session-root)
                    if sys.platform == "darwin":
                        upper_home = str(self.dirs["loop_home"].parent / "LOOP-HOME")
                        r_case = run_posix_hook(
                            shell_exe,
                            POSIX_HOOK,
                            ["--", "git status"],
                            cwd=self.dirs["stage"],
                            env={**miss_env, "XXN_LOOP_HOME": upper_home},
                        )
                        self.assertEqual(r_case.returncode, 1)

    def test_malformed_inputs_and_strict_cli_errors_return_rc1(self) -> None:
        env = base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        shell_exe = self.shells[0][1]

        for bad_json in (b"{broken", b'{"command":"git status","session_root":null}', b'{"cwd":"/tmp"}'):
            r = run_posix_hook(shell_exe, POSIX_HOOK, [], cwd=self.dirs["stage"], env=env, stdin_bytes=bad_json)
            self.assertEqual(r.returncode, 1, f"Expected rc=1 for {bad_json!r}")

        r_req = run_posix_hook(
            shell_exe, POSIX_HOOK, ["--require-session-root", "--", "git status"], cwd=self.dirs["stage"], env=env
        )
        self.assertEqual(r_req.returncode, 1)

        for bad_args in (
            ["--session-root"],
            ["--session-root", "", "--", "git status"],
            ["--session-root=", "--", "git status"],
            ["--shell", "fish", "--", "git status"],
        ):
            r_opt = run_posix_hook(shell_exe, POSIX_HOOK, bad_args, cwd=self.dirs["outside"], env=env)
            self.assertEqual(r_opt.returncode, 1, f"Expected rc=1 for args={bad_args!r}")

    def test_uv_fallback_scoped_strictly_to_project_name(self) -> None:
        uv_exe = shutil.which("uv")
        if not uv_exe:
            self.skipTest("uv not found on PATH")

        uv_only_bin = self.root / "uv-only-bin"
        uv_only_bin.mkdir()
        os.symlink(uv_exe, uv_only_bin / "uv")

        uv_env = base_env(self.dirs["loop_home"], extra={"PATH": str(uv_only_bin)})

        # Fixtures for strict uv-fallback scoping (B-1 / QN-1 / R2 TOML multiline & cli.py checks)
        copied_hook = self.root / "standalone-hooks" / "loop-guard.sh"
        copied_hook.parent.mkdir()
        shutil.copy2(POSIX_HOOK, copied_hook)

        unrelated_proj = self.root / "unrelated-python-project"
        unrelated_proj.mkdir()
        (unrelated_proj / "pyproject.toml").write_text(FALSE_POSITIVE_PYPROJECT, encoding="utf-8")

        multiline_no_cli = self.root / "multiline-no-cli"
        multiline_no_cli.mkdir()
        (multiline_no_cli / "pyproject.toml").write_text(MULTILINE_FALSE_POSITIVE_PYPROJECT, encoding="utf-8")

        multiline_with_cli = self.root / "multiline-with-cli"
        (multiline_with_cli / "src" / "xxn_lite_loop").mkdir(parents=True)
        (multiline_with_cli / "src" / "xxn_lite_loop" / "cli.py").write_text("", encoding="utf-8")
        (multiline_with_cli / "pyproject.toml").write_text(MULTILINE_FALSE_POSITIVE_PYPROJECT, encoding="utf-8")

        name_without_cli = self.root / "name-without-cli"
        name_without_cli.mkdir()
        (name_without_cli / "pyproject.toml").write_text('[project]\nname = "xxn-lite-loop"\n', encoding="utf-8")

        same_line_ml_proj = self.root / "same-line-ml-proj"
        (same_line_ml_proj / "src" / "xxn_lite_loop").mkdir(parents=True)
        (same_line_ml_proj / "src" / "xxn_lite_loop" / "cli.py").write_text("", encoding="utf-8")
        (same_line_ml_proj / "pyproject.toml").write_text(SAME_LINE_MULTILINE_TRUE_PYPROJECT, encoding="utf-8")
        stub_uv_bin = self.root / "stub-uv-bin"
        stub_uv = create_posix_argv_echo_stub(stub_uv_bin)
        stub_uv_link = stub_uv_bin / "uv"
        os.symlink(stub_uv, stub_uv_link)
        stub_uv_env = base_env(self.dirs["loop_home"], extra={"PATH": str(stub_uv_bin)})

        for name, shell_exe in self.shells:
            with self.subTest(shell=name):
                # 1. Repo hook resolves [project].name == "xxn-lite-loop" + cli.py across sh/bash/zsh
                r_blk = run_posix_hook(shell_exe, POSIX_HOOK, ["--", "gh pr merge 1"], cwd=self.dirs["stage"], env=uv_env)
                self.assertEqual(r_blk.returncode, 2, decode_utf8(r_blk.stderr))
                self.assertFalse(json.loads(decode_utf8(r_blk.stdout))["allowed"])

                r_out = run_posix_hook(shell_exe, POSIX_HOOK, ["--", "gh pr merge 1"], cwd=self.dirs["outside"], env=uv_env)
                self.assertEqual(r_out.returncode, 0, decode_utf8(r_out.stderr))
                self.assertTrue(json.loads(decode_utf8(r_out.stdout))["outside_loop_home"])

                # 2. Negative regressions: unrelated / multiline TOML (with & without cli.py) / missing cli.py
                for neg_label, neg_dir in (
                    ("unrelated", unrelated_proj),
                    ("multiline_no_cli", multiline_no_cli),
                    ("multiline_with_cli", multiline_with_cli),
                    ("name_without_cli", name_without_cli),
                ):
                    r_neg = run_posix_hook(shell_exe, copied_hook, ["--", "git status"], cwd=neg_dir, env=uv_env)
                    self.assertEqual(r_neg.returncode, 0, f"{name}/{neg_label}: {decode_utf8(r_neg.stderr)}")
                    self.assertEqual(
                        r_neg.stdout,
                        b"",
                        f"{name}/{neg_label}: must not invoke uv run on non-xxn-lite-loop project",
                    )
                    self.assertEqual(r_neg.stderr, b"", f"{name}/{neg_label}: unexpected stderr")

                # 3. Same-line triple quotes before name = "xxn-lite-loop" must still match when cli.py exists
                r_same = run_posix_hook(
                    shell_exe, copied_hook, ["--", "git status"], cwd=same_line_ml_proj, env=stub_uv_env
                )
                self.assertEqual(r_same.returncode, 0, decode_utf8(r_same.stderr))
                self.assertEqual(
                    json.loads(decode_utf8(r_same.stdout)),
                    ["run", "--quiet", "--no-sync", "loop", "guard", "--shell", "posix", "--", "git status"],
                )

                # 4. Standalone hook inside loop_home fails closed without loop
                r_unrel_in_loop = run_posix_hook(
                    shell_exe, copied_hook, ["--", "git status"], cwd=self.dirs["stage"], env=uv_env
                )
                self.assertEqual(r_unrel_in_loop.returncode, 1)

    def test_in_place_uv_launch_failure_falls_back_to_step5_and_preserves_guard_decisions(self) -> None:
        """In-place uv_project/uv_cwd non-zero without loop-guard signature falls back to Step 5 (rc=0 outside, rc=1 inside/strict/stdin)."""
        # 1. Real unsynced repo fixture (no .venv) with real `uv`
        uv_exe = shutil.which("uv")
        unsynced_repo = self.root / "unsynced-repo"
        (unsynced_repo / "src" / "xxn_lite_loop" / "hooks").mkdir(parents=True)
        shutil.copy2(REPO_ROOT / "pyproject.toml", unsynced_repo / "pyproject.toml")
        (unsynced_repo / "src" / "xxn_lite_loop" / "cli.py").write_text("", encoding="utf-8")
        unsynced_hook = unsynced_repo / "src" / "xxn_lite_loop" / "hooks" / "loop-guard.sh"
        shutil.copy2(POSIX_HOOK, unsynced_hook)
        unsynced_hook.chmod(unsynced_hook.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        def _make_uv_stub(name: str, body: str) -> dict[str, str]:
            d = self.root / f"uv-stub-{name}"
            d.mkdir(parents=True, exist_ok=True)
            p = d / "uv"
            p.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
            p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            return base_env(self.dirs["loop_home"], extra={"PATH": f"{d}:/usr/bin:/bin"})

        env_rc2_unsynced = _make_uv_stub("rc2", 'echo "error: Failed to spawn: loop (No such file or directory)" >&2\nexit 2')
        env_rc1_broken = _make_uv_stub("rc1", 'echo "uv crashed unexpectedly" >&2\nexit 1')
        env_real_block = _make_uv_stub(
            "block",
            'printf \'{"allowed": false, "reason": "blocked"}\\n\'\n'
            'echo "GUARD BLOCKED: blocked" >&2\nexit 2',
        )
        env_real_err = _make_uv_stub("err", 'echo "ERROR: invalid session root" >&2\nexit 1')
        stdin_payload = json.dumps({"command": "git status", "cwd": str(self.dirs["outside"])}).encode("utf-8")

        uv_only_env: dict[str, str] | None = None
        if uv_exe:
            uv_dir = self.root / "real-uv-only"
            uv_dir.mkdir(exist_ok=True)
            os.symlink(uv_exe, uv_dir / "uv")
            uv_only_env = base_env(self.dirs["loop_home"], extra={"PATH": f"{uv_dir}:/usr/bin:/bin"})

        for name, shell_exe in self.shells:
            with self.subTest(shell=name):
                for label, stub_env in (("uv_rc2_unsynced", env_rc2_unsynced), ("uv_rc1_broken", env_rc1_broken)):
                    # External project in argv & env modes -> allow rc=0 cleanly
                    r_ext = run_posix_hook(shell_exe, unsynced_hook, ["--", "git status"], cwd=self.dirs["outside"], env=stub_env)
                    self.assertEqual(r_ext.returncode, 0, f"{name}/{label}: {decode_utf8(r_ext.stderr)}")
                    self.assertEqual(r_ext.stdout, b"")
                    self.assertEqual(r_ext.stderr, b"")
                    r_env = run_posix_hook(
                        shell_exe, unsynced_hook, [], cwd=self.dirs["outside"],
                        env={**stub_env, "XXN_LOOP_GUARD_COMMAND": "git status"},
                    )
                    self.assertEqual(r_env.returncode, 0, f"{name}/{label}/env: {decode_utf8(r_env.stderr)}")

                    # Loop home, explicit session-root, strict mode, and stdin MUST still fail closed rc=1
                    for fail_label, args, cwd, extra, stdin_b in (
                        ("inside_loop", ["--", "git status"], self.dirs["stage"], {}, None),
                        ("arg_sr", ["--session-root", str(self.dirs["outside"]), "--", "git status"], self.dirs["outside"], {}, None),
                        ("env_sr", ["--", "git status"], self.dirs["outside"], {"XXN_LOOP_SESSION_ROOT": str(self.dirs["outside"])}, None),
                        ("strict", ["--", "git status"], self.dirs["outside"], {"XXN_LOOP_HOOK_STRICT": "1"}, None),
                        ("req_sr", ["--require-session-root", "--", "git status"], self.dirs["outside"], {}, None),
                        ("stdin", [], self.dirs["outside"], {}, stdin_payload),
                    ):
                        r_fc = run_posix_hook(
                            shell_exe, unsynced_hook, args, cwd=cwd, env={**stub_env, **extra}, stdin_bytes=stdin_b
                        )
                        expected_rcs = (1, 2) if fail_label == "stdin" else (1,)
                        self.assertIn(
                            r_fc.returncode,
                            expected_rcs,
                            f"{name}/{label}/{fail_label}: rc={r_fc.returncode} err={decode_utf8(r_fc.stderr)}",
                        )

                # Genuine loop guard decision signatures MUST be preserved verbatim (never fall back to rc=0)
                r_blk = run_posix_hook(shell_exe, unsynced_hook, ["--", "git push origin main"], cwd=self.dirs["outside"], env=env_real_block)
                self.assertEqual(r_blk.returncode, 2)
                self.assertIn('"allowed": false', decode_utf8(r_blk.stdout))
                self.assertIn("GUARD BLOCKED:", decode_utf8(r_blk.stderr))

                r_err = run_posix_hook(shell_exe, unsynced_hook, ["--", "git status"], cwd=self.dirs["outside"], env=env_real_err)
                self.assertEqual(r_err.returncode, 1)
                self.assertIn("ERROR:", decode_utf8(r_err.stderr))

                # Real `uv` against unsynced repo (no .venv): external project -> rc=0, inside Loop -> rc=1
                if uv_only_env is not None:
                    r_real_ext = run_posix_hook(shell_exe, unsynced_hook, ["--", "git status"], cwd=self.dirs["outside"], env=uv_only_env)
                    self.assertEqual(r_real_ext.returncode, 0, f"{name}/real_uv_ext: {decode_utf8(r_real_ext.stderr)}")
                    r_real_in = run_posix_hook(shell_exe, unsynced_hook, ["--", "git status"], cwd=self.dirs["stage"], env=uv_only_env)
                    self.assertEqual(r_real_in.returncode, 1, f"{name}/real_uv_in: {decode_utf8(r_real_in.stderr)}")

        # SIGTERM (both single-PID and process-group) during in-place uv capture must clean up temp files in TMPDIR
        import signal as _signal
        import time as _time

        for sig_mode in ("pid", "pgroup"):
            iso_tmp = self.root / f"sigterm-tmp-{sig_mode}"
            iso_tmp.mkdir()
            ready_flag = self.root / f"sigterm-uv-ready-{sig_mode}"
            env_slow = _make_uv_stub(
                f"slow-{sig_mode}",
                f'echo "diag-out"\necho "diag-err" >&2\ntouch "{ready_flag}"\nsleep 10\nexit 1',
            )
            env_slow["TMPDIR"] = str(iso_tmp)
            with subprocess.Popen(
                [self.shells[0][1], str(unsynced_hook), "--", "git status"],
                cwd=str(self.dirs["outside"]),
                env=env_slow,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            ) as proc:
                try:
                    deadline = _time.monotonic() + 5.0
                    while not ready_flag.exists() and _time.monotonic() < deadline:
                        _time.sleep(0.02)
                    self.assertTrue(ready_flag.exists(), f"{sig_mode}: slow uv stub did not start in time")
                    if sig_mode == "pgroup":
                        os.killpg(proc.pid, _signal.SIGTERM)
                    else:
                        proc.terminate()
                    proc.wait(timeout=5.0)
                finally:
                    if proc.poll() is None:
                        try:
                            os.killpg(proc.pid, _signal.SIGKILL)
                        except OSError:
                            proc.kill()
                        proc.wait(timeout=5.0)
                    else:
                        try:
                            os.killpg(proc.pid, _signal.SIGKILL)
                        except OSError:
                            pass
            self.assertEqual(list(iso_tmp.iterdir()), [], f"{sig_mode}: leaked temp files after SIGTERM: {list(iso_tmp.iterdir())}")


if __name__ == "__main__":
    unittest.main()
