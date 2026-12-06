"""5.10 Thin POSIX & PowerShell guard hook end-to-end tests (Issue #7 PR 2B)."""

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

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop.design_validate import check_no_host_call_table  # noqa: E402
from xxn_lite_loop.guard import hook_script_paths  # noqa: E402

POSIX_HOOK = SRC_DIR / "xxn_lite_loop" / "hooks" / "loop-guard.sh"
PS_HOOK = SRC_DIR / "xxn_lite_loop" / "hooks" / "loop-guard.ps1"

B1_BLOCKED_COMMANDS: tuple[str, ...] = (
    "git push origin --delete feat",
    "git push origin -d feat",
    "git push origin :feat",
    "git push origin +HEAD:loopwork/a",
    "git push origin HEAD:refs/heads/loop/x",
    "git push origin HEAD:refs/heads/main",
    "git push --branches origin",
    'git commit -m "Closes #1"',
)

PS_OBFUSCATION_COMMANDS: tuple[str, ...] = (
    "g`h issue comment 1",
    'iex "git status"',
    "& $tool pr merge 1",
    "Start-Process gh -ArgumentList 'pr merge 1'",
    "powershell -enc SQBFAFgA",
)


def _resolve_loop_exe() -> str:
    candidate = Path(sys.executable).parent / ("loop.exe" if os.name == "nt" else "loop")
    if candidate.is_file():
        return str(candidate)
    found = shutil.which("loop")
    if found:
        return found
    raise AssertionError("console script 'loop' not found alongside sys.executable or on PATH")


def _available_posix_shells() -> list[tuple[str, str]]:
    if os.name == "nt":
        return []
    found: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    for name in ("sh", "bash", "zsh"):
        exe = shutil.which(name)
        if not exe and Path(f"/bin/{name}").is_file():
            exe = f"/bin/{name}"
        if exe and exe not in seen_paths:
            seen_paths.add(exe)
            found.append((name, exe))
    return found


def _available_powershell_shells() -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    candidates = ("powershell.exe", "pwsh") if os.name == "nt" else ("pwsh",)
    for name in candidates:
        exe = shutil.which(name)
        if exe:
            norm = os.path.normcase(os.path.realpath(exe))
            if norm not in seen_paths:
                seen_paths.add(norm)
                found.append((name, exe))
    return found


def _base_env(
    loop_home: Path,
    *,
    loop_bin: str | None = None,
    include_loop_on_path: bool = False,
    clear_path: bool = False,
    extra: dict[str, str | None] | None = None,
) -> dict[str, str]:
    env = os.environ.copy()
    for k in (
        "XXN_LOOP_BIN",
        "XXN_LOOP_SESSION_ROOT",
        "XXN_LOOP_GUARD_COMMAND",
        "XXN_LOOP_HOOK_STRICT",
        "LOOP_STORE",
        "LOOP_CONFIG",
    ):
        env.pop(k, None)

    env["XXN_LOOP_HOME"] = str(loop_home)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    if clear_path:
        env["PATH"] = ""
    elif include_loop_on_path:
        loop_dir = str(Path(_resolve_loop_exe()).parent)
        cur_path = env.get("PATH", "")
        env["PATH"] = f"{loop_dir}{os.pathsep}{cur_path}" if cur_path else loop_dir

    if loop_bin is not None:
        env["XXN_LOOP_BIN"] = loop_bin

    if extra:
        for k, v in extra.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
    return env


def _run_posix_hook(
    shell_exe: str,
    hook_path: Path,
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdin_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [shell_exe, str(hook_path), *args],
        cwd=str(cwd),
        env=env,
        input=stdin_bytes,
        stdin=subprocess.DEVNULL if stdin_bytes is None else None,
        capture_output=True,
        check=False,
    )


def _run_ps_hook(
    ps_exe: str,
    hook_path: Path,
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdin_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    cmd = [ps_exe, "-NoProfile"]
    if os.name == "nt":
        cmd.extend(["-ExecutionPolicy", "Bypass"])
    cmd.extend(["-File", str(hook_path), *args])
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        input=stdin_bytes,
        stdin=subprocess.DEVNULL if stdin_bytes is None else None,
        capture_output=True,
        check=False,
    )


def _decode_utf8(raw: bytes) -> str:
    return raw.decode("utf-8", errors="strict")


def _setup_workspace_dirs(root: Path) -> dict[str, Path]:
    loop_home = root / "loop-home"
    similar_outside = root / "loop-home-other"
    outside = root / "outside-proj"
    stage_dir = loop_home / "work" / "team+api-1" / "3.1#1" / "team+api"
    follow_dir = loop_home / "work" / "team+api-1" / "跟进#1" / "team+api"
    partner_dir = loop_home / "roles" / "搭档"
    for d in (loop_home, similar_outside, outside, stage_dir, follow_dir, partner_dir):
        d.mkdir(parents=True, exist_ok=True)
    return {
        "loop_home": loop_home,
        "similar_outside": similar_outside,
        "outside": outside,
        "stage": stage_dir,
        "follow": follow_dir,
        "partner": partner_dir,
    }


class TestHooksStaticAndPackaging(unittest.TestCase):
    """Verify hook_script_paths(), CLI --print-hook-paths, packaging, permissions, and red lines."""

    def test_hook_script_paths_and_cli_print_hook_paths(self) -> None:
        info = hook_script_paths()
        self.assertTrue(info["posix_exists"])
        self.assertTrue(info["powershell_exists"])
        self.assertEqual(Path(info["posix"]).resolve(), POSIX_HOOK.resolve())
        self.assertEqual(Path(info["powershell"]).resolve(), PS_HOOK.resolve())

        loop_exe = _resolve_loop_exe()
        proc = subprocess.run(
            [loop_exe, "guard", "--print-hook-paths"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        cli_info = json.loads(_decode_utf8(proc.stdout))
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
        sh_raw = POSIX_HOOK.read_bytes()
        ps_raw = PS_HOOK.read_bytes()
        test_raw = Path(__file__).read_bytes()

        self.assertTrue(sh_raw.startswith(b"#!/bin/sh\n"), "loop-guard.sh must start with #!/bin/sh and LF")
        self.assertNotIn(b"\r\n", sh_raw, "loop-guard.sh must use LF line endings only")
        self.assertFalse(sh_raw.startswith(b"\xef\xbb\xbf"), "loop-guard.sh must not contain UTF-8 BOM")

        self.assertFalse(ps_raw.startswith(b"\xef\xbb\xbf"), "loop-guard.ps1 must be UTF-8 without BOM")
        self.assertNotIn(b"\r\n", ps_raw, "loop-guard.ps1 must use LF line endings only")

        sh_text = sh_raw.decode("utf-8")
        ps_text = ps_raw.decode("utf-8")
        test_text = test_raw.decode("utf-8")

        for label, text in (("loop-guard.sh", sh_text), ("loop-guard.ps1", ps_text), ("test_hooks_e2e.py", test_text)):
            self.assertEqual(check_no_host_call_table(text), [], f"Forbidden host reference in {label}")

        # PowerShell script must NOT declare a top-level param(...) block before its first function.
        top_code = "\n".join(
            line for line in ps_text.split("function ", 1)[0].splitlines() if not line.lstrip().startswith("#")
        )
        self.assertNotIn("param(", top_code.lower())
        self.assertNotIn("cmdletbinding", top_code.lower())

        # Line-count cap for test file itself
        self.assertLess(len(test_text.splitlines()), 950)

        # POSIX executable mode and syntax checks
        if os.name != "nt":
            st_mode = POSIX_HOOK.stat().st_mode
            self.assertTrue(bool(st_mode & stat.S_IXUSR), "loop-guard.sh must be user-executable (755)")
            self.assertTrue(os.access(POSIX_HOOK, os.X_OK))
            for name, shell_exe in _available_posix_shells():
                with self.subTest(syntax_shell=name):
                    chk = subprocess.run([shell_exe, "-n", str(POSIX_HOOK)], capture_output=True, check=False)
                    self.assertEqual(chk.returncode, 0, chk.stderr.decode("utf-8", errors="replace"))

        # Legacy v2 .mjs hooks must remain untouched relative to origin/main
        git_exe = shutil.which("git")
        if git_exe:
            verify_ref = subprocess.run(
                [git_exe, "rev-parse", "--verify", "origin/main"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                check=False,
            )
            if verify_ref.returncode == 0:
                diff = subprocess.run(
                    [git_exe, "diff", "--name-only", "origin/main", "--", "hooks/guard-command.mjs", "hooks/install-hooks.mjs"],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(diff.returncode, 0)
                self.assertEqual(diff.stdout.strip(), "", "Legacy hooks/guard-command.mjs or install-hooks.mjs must not be modified")


@unittest.skipIf(os.name == "nt", "POSIX shell E2E tests run on macOS/Linux")
class TestPosixHookEndToEnd(unittest.TestCase):
    """End-to-end subprocess verification of `loop-guard.sh` across sh/bash/zsh."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dirs = _setup_workspace_dirs(self.root)
        self.loop_exe = _resolve_loop_exe()
        self.shells = _available_posix_shells()
        self.assertTrue(self.shells, "No POSIX shell found")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_outside_loop_home_all_three_input_modes_and_option_passthrough(self) -> None:
        env = _base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        for name, shell_exe in self.shells:
            with self.subTest(shell=name):
                # 1. argv mode
                r1 = _run_posix_hook(shell_exe, POSIX_HOOK, ["--", "gh pr merge 1"], cwd=self.dirs["outside"], env=env)
                self.assertEqual(r1.returncode, 0, _decode_utf8(r1.stderr))
                self.assertTrue(json.loads(_decode_utf8(r1.stdout))["outside_loop_home"])

                # 2. XXN_LOOP_GUARD_COMMAND env mode
                env_cmd = {**env, "XXN_LOOP_GUARD_COMMAND": "gh pr merge 1"}
                r2 = _run_posix_hook(shell_exe, POSIX_HOOK, [], cwd=self.dirs["outside"], env=env_cmd)
                self.assertEqual(r2.returncode, 0, _decode_utf8(r2.stderr))
                self.assertTrue(json.loads(_decode_utf8(r2.stdout))["outside_loop_home"])

                # 3. stdin JSON mode
                payload = json.dumps({"command": "gh pr merge 1"}).encode("utf-8")
                r3 = _run_posix_hook(shell_exe, POSIX_HOOK, [], cwd=self.dirs["outside"], env=env, stdin_bytes=payload)
                self.assertEqual(r3.returncode, 0, _decode_utf8(r3.stderr))
                self.assertTrue(json.loads(_decode_utf8(r3.stdout))["outside_loop_home"])

                # 4. `-- ""` stays in CLI mode (does NOT read stdin JSON)
                r4 = _run_posix_hook(shell_exe, POSIX_HOOK, ["--", ""], cwd=self.dirs["stage"], env=env, stdin_bytes=b"{invalid")
                self.assertEqual(r4.returncode, 0, _decode_utf8(r4.stderr))
                self.assertTrue(json.loads(_decode_utf8(r4.stdout))["allowed"])

                # 5. Non-hook leading flag `-f` is not swallowed by option parser
                r5 = _run_posix_hook(shell_exe, POSIX_HOOK, ["-f", "demo"], cwd=self.dirs["outside"], env=env)
                self.assertEqual(r5.returncode, 0, _decode_utf8(r5.stderr))
                self.assertTrue(json.loads(_decode_utf8(r5.stdout))["outside_loop_home"])

    def test_stage_cd_escape_blocks_b1_across_all_session_root_entrypoints(self) -> None:
        base_env = _base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        stage_str = str(self.dirs["stage"])
        outside = self.dirs["outside"]

        for name, shell_exe in self.shells:
            for cmd in B1_BLOCKED_COMMANDS:
                with self.subTest(shell=name, entry="env", cmd=cmd):
                    env_sr = {**base_env, "XXN_LOOP_SESSION_ROOT": stage_str}
                    r = _run_posix_hook(shell_exe, POSIX_HOOK, ["--", cmd], cwd=outside, env=env_sr)
                    self.assertEqual(r.returncode, 2, f"{cmd}: out={_decode_utf8(r.stdout)} err={_decode_utf8(r.stderr)}")
                    data = json.loads(_decode_utf8(r.stdout))
                    self.assertFalse(data["allowed"])
                    self.assertEqual(data["session_root_source"], "env")

                with self.subTest(shell=name, entry="arg", cmd=cmd):
                    r = _run_posix_hook(
                        shell_exe, POSIX_HOOK, ["--session-root", stage_str, "--", cmd], cwd=outside, env=base_env
                    )
                    self.assertEqual(r.returncode, 2, f"{cmd}: err={_decode_utf8(r.stderr)}")
                    data = json.loads(_decode_utf8(r.stdout))
                    self.assertFalse(data["allowed"])
                    self.assertEqual(data["session_root_source"], "arg")

                with self.subTest(shell=name, entry="stdin_json", cmd=cmd):
                    payload = json.dumps({"command": cmd, "session_root": stage_str, "cwd": str(outside)}).encode("utf-8")
                    r = _run_posix_hook(shell_exe, POSIX_HOOK, [], cwd=outside, env=base_env, stdin_bytes=payload)
                    self.assertEqual(r.returncode, 2, f"{cmd}: err={_decode_utf8(r.stderr)}")
                    data = json.loads(_decode_utf8(r.stdout))
                    self.assertFalse(data["allowed"])
                    self.assertEqual(data["session_root_source"], "stdin")

            # Multi-arg quoted commit message without re-splitting
            with self.subTest(shell=name, entry="multi_arg_commit"):
                r = _run_posix_hook(
                    shell_exe,
                    POSIX_HOOK,
                    ["--session-root=" + stage_str, "--", "git", "commit", "-m", "Closes #1"],
                    cwd=outside,
                    env=base_env,
                )
                self.assertEqual(r.returncode, 2, _decode_utf8(r.stderr))

    def test_allowed_commands_follow_boundaries_and_utf8_partner_paths(self) -> None:
        env = _base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        for name, shell_exe in self.shells:
            with self.subTest(shell=name):
                # Stage valid non-force loopwork/* push -> allow
                r_push = _run_posix_hook(
                    shell_exe, POSIX_HOOK, ["--", "git push origin HEAD:refs/heads/loopwork/a"], cwd=self.dirs["stage"], env=env
                )
                self.assertEqual(r_push.returncode, 0, _decode_utf8(r_push.stderr))
                self.assertTrue(json.loads(_decode_utf8(r_push.stdout))["allowed"])

                # Follow read-only git -> allow
                for ro_cmd in ("git log -n 5", "git diff", "git show HEAD"):
                    r_ro = _run_posix_hook(shell_exe, POSIX_HOOK, ["--", ro_cmd], cwd=self.dirs["follow"], env=env)
                    self.assertEqual(r_ro.returncode, 0, f"{ro_cmd}: {_decode_utf8(r_ro.stderr)}")

                # Follow write git -> block
                for wr_cmd in ("git commit -m x", "git push origin loopwork/a"):
                    r_wr = _run_posix_hook(shell_exe, POSIX_HOOK, ["--", wr_cmd], cwd=self.dirs["follow"], env=env)
                    self.assertEqual(r_wr.returncode, 2, f"{wr_cmd}: {_decode_utf8(r_wr.stderr)}")

                # Chinese path roles/搭档 allows `loop doctor --write-host-yaml`; 阶段 blocks it
                r_partner = _run_posix_hook(
                    shell_exe, POSIX_HOOK, ["--", "loop doctor --write-host-yaml"], cwd=self.dirs["partner"], env=env
                )
                self.assertEqual(r_partner.returncode, 0, _decode_utf8(r_partner.stderr))
                self.assertEqual(json.loads(_decode_utf8(r_partner.stdout))["role"], "搭档")

                r_stage_doc = _run_posix_hook(
                    shell_exe, POSIX_HOOK, ["--", "loop doctor --write-host-yaml"], cwd=self.dirs["stage"], env=env
                )
                self.assertEqual(r_stage_doc.returncode, 2, _decode_utf8(r_stage_doc.stderr))

                # Chinese UTF-8 stdin JSON fidelity with roles/搭档
                zh_payload = json.dumps(
                    {"command": "loop doctor --write-host-yaml", "session_root": str(self.dirs["partner"])},
                    ensure_ascii=False,
                ).encode("utf-8")
                r_zh = _run_posix_hook(
                    shell_exe, POSIX_HOOK, [], cwd=self.dirs["outside"], env=env, stdin_bytes=zh_payload
                )
                self.assertEqual(r_zh.returncode, 0, _decode_utf8(r_zh.stderr))
                self.assertEqual(json.loads(_decode_utf8(r_zh.stdout))["role"], "搭档")

    def test_missing_loop_fail_closed_matrix_empty_path_and_bad_bin(self) -> None:
        symlink_to_loop = self.root / "ext-link-to-loop"
        os.symlink(self.dirs["loop_home"], symlink_to_loop)

        missing_modes = [
            ("empty_path", _base_env(self.dirs["loop_home"], clear_path=True)),
            ("bad_bin", _base_env(self.dirs["loop_home"], include_loop_on_path=True, loop_bin="/nonexistent/loop-bin")),
            ("empty_bin", _base_env(self.dirs["loop_home"], include_loop_on_path=True, loop_bin="")),
        ]

        for name, shell_exe in self.shells:
            for mode_label, miss_env in missing_modes:
                with self.subTest(shell=name, mode=mode_label):
                    # 1. PWD inside loop_home -> rc=1
                    r1 = _run_posix_hook(shell_exe, POSIX_HOOK, ["--", "git status"], cwd=self.dirs["stage"], env=miss_env)
                    self.assertEqual(r1.returncode, 1, _decode_utf8(r1.stderr))

                    # 2. Outside PWD + Loop XXN_LOOP_SESSION_ROOT -> rc=1
                    r2 = _run_posix_hook(
                        shell_exe,
                        POSIX_HOOK,
                        ["--", "git status"],
                        cwd=self.dirs["outside"],
                        env={**miss_env, "XXN_LOOP_SESSION_ROOT": str(self.dirs["stage"])},
                    )
                    self.assertEqual(r2.returncode, 1)

                    # 3. Outside PWD + XXN_LOOP_SESSION_ROOT="" -> rc=1
                    r3 = _run_posix_hook(
                        shell_exe,
                        POSIX_HOOK,
                        ["--", "git status"],
                        cwd=self.dirs["outside"],
                        env={**miss_env, "XXN_LOOP_SESSION_ROOT": ""},
                    )
                    self.assertEqual(r3.returncode, 1)

                    # 4. Outside PWD + Loop --session-root -> rc=1
                    r4 = _run_posix_hook(
                        shell_exe,
                        POSIX_HOOK,
                        ["--session-root", str(self.dirs["stage"]), "--", "git status"],
                        cwd=self.dirs["outside"],
                        env=miss_env,
                    )
                    self.assertEqual(r4.returncode, 1)

                    # 5. Outside PWD + conflicting --session-root vs XXN_LOOP_SESSION_ROOT -> rc=1
                    r5 = _run_posix_hook(
                        shell_exe,
                        POSIX_HOOK,
                        ["--session-root", str(self.dirs["outside"]), "--", "git status"],
                        cwd=self.dirs["outside"],
                        env={**miss_env, "XXN_LOOP_SESSION_ROOT": str(self.dirs["similar_outside"])},
                    )
                    self.assertEqual(r5.returncode, 1)

                    # 6. Outside PWD + stdin JSON pipe -> rc=1 (cannot parse JSON without loop)
                    pipe_bytes = json.dumps({"command": "git status", "session_root": str(self.dirs["stage"])}).encode("utf-8")
                    r6 = _run_posix_hook(
                        shell_exe, POSIX_HOOK, [], cwd=self.dirs["outside"], env=miss_env, stdin_bytes=pipe_bytes
                    )
                    self.assertEqual(r6.returncode, 1)

                    # 7a. Outside PWD + XXN_LOOP_HOOK_STRICT=1 -> rc=1
                    r7a = _run_posix_hook(
                        shell_exe,
                        POSIX_HOOK,
                        ["--", "git status"],
                        cwd=self.dirs["outside"],
                        env={**miss_env, "XXN_LOOP_HOOK_STRICT": "1"},
                    )
                    self.assertEqual(r7a.returncode, 1)

                    # 7b. Outside PWD + --require-session-root -> rc=1
                    r7b = _run_posix_hook(
                        shell_exe,
                        POSIX_HOOK,
                        ["--require-session-root", "--session-root", str(self.dirs["outside"]), "--", "git status"],
                        cwd=self.dirs["outside"],
                        env=miss_env,
                    )
                    self.assertEqual(r7b.returncode, 1)

                    # 8. Symlink pointing into loop_home -> rc=1 (both as cwd and as --session-root)
                    r8a = _run_posix_hook(shell_exe, POSIX_HOOK, ["--", "git status"], cwd=symlink_to_loop, env=miss_env)
                    self.assertEqual(r8a.returncode, 1)
                    r8b = _run_posix_hook(
                        shell_exe,
                        POSIX_HOOK,
                        ["--session-root", str(symlink_to_loop), "--", "git status"],
                        cwd=self.dirs["outside"],
                        env=miss_env,
                    )
                    self.assertEqual(r8b.returncode, 1)

                    # 9. Similar prefix dir (loop-home-other) with normal CLI/env command -> rc=0!
                    r9a = _run_posix_hook(
                        shell_exe, POSIX_HOOK, ["--", "git status"], cwd=self.dirs["similar_outside"], env=miss_env
                    )
                    self.assertEqual(r9a.returncode, 0, _decode_utf8(r9a.stderr))
                    r9b = _run_posix_hook(
                        shell_exe,
                        POSIX_HOOK,
                        [],
                        cwd=self.dirs["similar_outside"],
                        env={**miss_env, "XXN_LOOP_GUARD_COMMAND": "git status"},
                    )
                    self.assertEqual(r9b.returncode, 0, _decode_utf8(r9b.stderr))

                    # 10. Invalid XXN_LOOP_HOME (bare root / empty / relative) -> rc=1
                    for bad_home in ("/", "", "relative/loop"):
                        r10 = _run_posix_hook(
                            shell_exe,
                            POSIX_HOOK,
                            ["--", "git status"],
                            cwd=self.dirs["outside"],
                            env={**miss_env, "XXN_LOOP_HOME": bad_home},
                        )
                        self.assertEqual(r10.returncode, 1, f"Expected rc=1 for XXN_LOOP_HOME={bad_home!r}")

                    # 11. macOS case-variant bypass defense
                    if sys.platform == "darwin":
                        upper_stage = str(self.dirs["loop_home"].parent / "LOOP-HOME" / "roles" / "搭档")
                        r11 = _run_posix_hook(
                            shell_exe,
                            POSIX_HOOK,
                            ["--session-root", upper_stage, "--", "git status"],
                            cwd=self.dirs["outside"],
                            env=miss_env,
                        )
                        self.assertEqual(r11.returncode, 1)

    def test_malformed_inputs_and_strict_cli_errors_return_rc1(self) -> None:
        env = _base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        shell_exe = self.shells[0][1]

        for bad_json in (b"{broken", b'{"command":"git status","session_root":null}', b'{"cwd":"/tmp"}'):
            r = _run_posix_hook(shell_exe, POSIX_HOOK, [], cwd=self.dirs["stage"], env=env, stdin_bytes=bad_json)
            self.assertEqual(r.returncode, 1, f"Expected rc=1 for {bad_json!r}")

        r_req = _run_posix_hook(shell_exe, POSIX_HOOK, ["--require-session-root", "--", "git status"], cwd=self.dirs["stage"], env=env)
        self.assertEqual(r_req.returncode, 1)

        for bad_args in (["--session-root"], ["--session-root", "", "--", "git status"], ["--session-root=", "--", "git status"], ["--shell", "fish", "--", "git status"]):
            r_opt = _run_posix_hook(shell_exe, POSIX_HOOK, bad_args, cwd=self.dirs["outside"], env=env)
            self.assertEqual(r_opt.returncode, 1, f"Expected rc=1 for args={bad_args!r}")

    def test_uv_fallback_scoped_to_xxn_lite_loop_only(self) -> None:
        uv_exe = shutil.which("uv")
        if not uv_exe:
            self.skipTest("uv not found on PATH")

        uv_only_bin = self.root / "uv-only-bin"
        uv_only_bin.mkdir()
        os.symlink(uv_exe, uv_only_bin / "uv")

        # Keep PATH restricted to uv_only_bin so `loop` is NOT on PATH while `uv` IS found.
        uv_env = _base_env(self.dirs["loop_home"], extra={"PATH": str(uv_only_bin)})
        shell_exe = self.shells[0][1]

        # 1. Repo hook script resolves `<hook_dir>/../../..` pyproject.toml -> uv run --project ... --no-sync loop works!
        r_blk = _run_posix_hook(shell_exe, POSIX_HOOK, ["--", "gh pr merge 1"], cwd=self.dirs["stage"], env=uv_env)
        self.assertEqual(r_blk.returncode, 2, _decode_utf8(r_blk.stderr))
        self.assertFalse(json.loads(_decode_utf8(r_blk.stdout))["allowed"])

        r_out = _run_posix_hook(shell_exe, POSIX_HOOK, ["--", "gh pr merge 1"], cwd=self.dirs["outside"], env=uv_env)
        self.assertEqual(r_out.returncode, 0, _decode_utf8(r_out.stderr))
        self.assertTrue(json.loads(_decode_utf8(r_out.stdout))["outside_loop_home"])

        # 2. Standalone copied hook in an unrelated project (with its own pyproject.toml) must NOT invoke uv and error!
        unrelated_proj = self.root / "unrelated-python-project"
        unrelated_proj.mkdir()
        (unrelated_proj / "pyproject.toml").write_text('[project]\nname = "unrelated-demo"\n', encoding="utf-8")
        copied_hook = self.root / "standalone-hooks" / "loop-guard.sh"
        copied_hook.parent.mkdir()
        shutil.copy2(POSIX_HOOK, copied_hook)

        r_unrel_ok = _run_posix_hook(shell_exe, copied_hook, ["--", "git status"], cwd=unrelated_proj, env=uv_env)
        self.assertEqual(r_unrel_ok.returncode, 0, _decode_utf8(r_unrel_ok.stderr))
        self.assertEqual(r_unrel_ok.stderr, b"")

        r_unrel_in_loop = _run_posix_hook(shell_exe, copied_hook, ["--", "git status"], cwd=self.dirs["stage"], env=uv_env)
        self.assertEqual(r_unrel_in_loop.returncode, 1)


class TestPowerShellHookEndToEnd(unittest.TestCase):
    """End-to-end subprocess verification of `loop-guard.ps1` on powershell.exe and/or pwsh."""

    def setUp(self) -> None:
        self.shells = _available_powershell_shells()
        if not self.shells:
            self.skipTest("No PowerShell executable (powershell.exe / pwsh) installed on this host")
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dirs = _setup_workspace_dirs(self.root)
        self.loop_exe = _resolve_loop_exe()

    def tearDown(self) -> None:
        if hasattr(self, "_tmp"):
            self._tmp.cleanup()

    def test_outside_three_modes_utf8_and_no_param_hijacking(self) -> None:
        env = _base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        for name, ps_exe in self.shells:
            with self.subTest(shell=name):
                # 1. argv mode
                r1 = _run_ps_hook(ps_exe, PS_HOOK, ["--", "gh pr merge 1"], cwd=self.dirs["outside"], env=env)
                self.assertEqual(r1.returncode, 0, _decode_utf8(r1.stderr))
                self.assertTrue(json.loads(_decode_utf8(r1.stdout))["outside_loop_home"])

                # 2. XXN_LOOP_GUARD_COMMAND env mode
                r2 = _run_ps_hook(
                    ps_exe, PS_HOOK, [], cwd=self.dirs["outside"], env={**env, "XXN_LOOP_GUARD_COMMAND": "gh pr merge 1"}
                )
                self.assertEqual(r2.returncode, 0, _decode_utf8(r2.stderr))
                self.assertTrue(json.loads(_decode_utf8(r2.stdout))["outside_loop_home"])

                # 3. stdin JSON mode with UTF-8 Chinese path
                payload = json.dumps({"command": "gh pr merge 1", "cwd": str(self.dirs["outside"])}, ensure_ascii=False).encode("utf-8")
                r3 = _run_ps_hook(ps_exe, PS_HOOK, [], cwd=self.dirs["outside"], env=env, stdin_bytes=payload)
                self.assertEqual(r3.returncode, 0, _decode_utf8(r3.stderr))
                self.assertTrue(json.loads(_decode_utf8(r3.stdout))["outside_loop_home"])

                # 4. PowerShell flags `-f` / `-Method` / `-Command` MUST NOT be hijacked (no param(...) block)
                r4 = _run_ps_hook(
                    ps_exe,
                    PS_HOOK,
                    ["Invoke-RestMethod", "-Method", "Post", "-Uri", "https://api.github.com/repos/a/b/issues"],
                    cwd=self.dirs["stage"],
                    env=env,
                )
                self.assertEqual(r4.returncode, 2, f"Expected rc=2, got {r4.returncode}: {_decode_utf8(r4.stderr)}")
                self.assertFalse(json.loads(_decode_utf8(r4.stdout))["allowed"])

                # 5. `-- ""` stays in CLI mode
                r5 = _run_ps_hook(ps_exe, PS_HOOK, ["--", ""], cwd=self.dirs["stage"], env=env, stdin_bytes=b"{broken")
                self.assertEqual(r5.returncode, 0, _decode_utf8(r5.stderr))

    def test_b1_cd_escape_obfuscation_and_utf8_fidelity(self) -> None:
        base_env = _base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        stage_str = str(self.dirs["stage"])
        outside = self.dirs["outside"]

        for name, ps_exe in self.shells:
            # B1 + quoted commit across env, --session-root, and stdin JSON
            for cmd in B1_BLOCKED_COMMANDS:
                with self.subTest(shell=name, entry="env", cmd=cmd):
                    r = _run_ps_hook(
                        ps_exe, PS_HOOK, ["--", cmd], cwd=outside, env={**base_env, "XXN_LOOP_SESSION_ROOT": stage_str}
                    )
                    self.assertEqual(r.returncode, 2, f"{cmd}: {_decode_utf8(r.stderr)}")
                with self.subTest(shell=name, entry="arg", cmd=cmd):
                    r = _run_ps_hook(
                        ps_exe, PS_HOOK, ["--session-root", stage_str, "--", cmd], cwd=outside, env=base_env
                    )
                    self.assertEqual(r.returncode, 2, f"{cmd}: {_decode_utf8(r.stderr)}")
                with self.subTest(shell=name, entry="stdin_json", cmd=cmd):
                    payload = json.dumps({"command": cmd, "session_root": stage_str, "cwd": str(outside)}, ensure_ascii=False).encode("utf-8")
                    r = _run_ps_hook(ps_exe, PS_HOOK, [], cwd=outside, env=base_env, stdin_bytes=payload)
                    self.assertEqual(r.returncode, 2, f"{cmd}: {_decode_utf8(r.stderr)}")

            # PowerShell obfuscation commands -> rc=2
            for obf in PS_OBFUSCATION_COMMANDS:
                with self.subTest(shell=name, obf=obf):
                    r = _run_ps_hook(ps_exe, PS_HOOK, ["--", obf], cwd=self.dirs["stage"], env=base_env)
                    self.assertEqual(r.returncode, 2, f"{obf}: out={_decode_utf8(r.stdout)} err={_decode_utf8(r.stderr)}")

            # UTF-8 Chinese paths (`roles/搭档`, `work/.../跟进#1/...`) & valid/blocked commands
            with self.subTest(shell=name, case="utf8_roles_and_follow"):
                r_allow = _run_ps_hook(
                    ps_exe, PS_HOOK, ["--", "git push origin HEAD:refs/heads/loopwork/a"], cwd=self.dirs["stage"], env=base_env
                )
                self.assertEqual(r_allow.returncode, 0, _decode_utf8(r_allow.stderr))

                r_ro = _run_ps_hook(ps_exe, PS_HOOK, ["--", "git log -n 5"], cwd=self.dirs["follow"], env=base_env)
                self.assertEqual(r_ro.returncode, 0, _decode_utf8(r_ro.stderr))
                self.assertEqual(json.loads(_decode_utf8(r_ro.stdout))["role"], "跟进")

                r_wr = _run_ps_hook(ps_exe, PS_HOOK, ["--", 'git commit -m "Closes #1"'], cwd=self.dirs["follow"], env=base_env)
                self.assertEqual(r_wr.returncode, 2, _decode_utf8(r_wr.stderr))

                r_partner = _run_ps_hook(
                    ps_exe, PS_HOOK, ["--", "loop doctor --write-host-yaml"], cwd=self.dirs["partner"], env=base_env
                )
                self.assertEqual(r_partner.returncode, 0, _decode_utf8(r_partner.stderr))
                self.assertEqual(json.loads(_decode_utf8(r_partner.stdout))["role"], "搭档")

                r_stage_doc = _run_ps_hook(
                    ps_exe, PS_HOOK, ["--", "loop doctor --write-host-yaml"], cwd=self.dirs["stage"], env=base_env
                )
                self.assertEqual(r_stage_doc.returncode, 2, _decode_utf8(r_stage_doc.stderr))

                # UTF-8 raw byte fidelity via stdin JSON & XXN_LOOP_GUARD_COMMAND
                zh_payload = json.dumps(
                    {"command": 'git commit -m "Closes #1"', "session_root": str(self.dirs["follow"])},
                    ensure_ascii=False,
                ).encode("utf-8")
                r_zh_stdin = _run_ps_hook(ps_exe, PS_HOOK, [], cwd=outside, env=base_env, stdin_bytes=zh_payload)
                self.assertEqual(r_zh_stdin.returncode, 2, _decode_utf8(r_zh_stdin.stderr))
                self.assertEqual(json.loads(_decode_utf8(r_zh_stdin.stdout))["role"], "跟进")

                r_zh_env = _run_ps_hook(
                    ps_exe,
                    PS_HOOK,
                    [],
                    cwd=self.dirs["partner"],
                    env={**base_env, "XXN_LOOP_GUARD_COMMAND": "loop doctor --write-host-yaml"},
                )
                self.assertEqual(r_zh_env.returncode, 0, _decode_utf8(r_zh_env.stderr))
                self.assertEqual(json.loads(_decode_utf8(r_zh_env.stdout))["role"], "搭档")

    def test_missing_loop_fail_closed_and_windows_ntfs_junction(self) -> None:
        missing_modes = [
            ("empty_path", _base_env(self.dirs["loop_home"], clear_path=True)),
            ("bad_bin", _base_env(self.dirs["loop_home"], include_loop_on_path=True, loop_bin=str(self.root / "no-such-loop.exe"))),
        ]

        ext_link: Path | None = None
        if os.name == "nt":
            ext_link = self.root / "ext-ntfs-junction"
            mk = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(ext_link), str(self.dirs["loop_home"])],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(mk.returncode, 0, f"mklink /J failed: {mk.stdout} {mk.stderr}")
        else:
            ext_link = self.root / "ext-ps-symlink"
            os.symlink(self.dirs["loop_home"], ext_link)

        try:
            for name, ps_exe in self.shells:
                for mode_label, miss_env in missing_modes:
                    with self.subTest(shell=name, mode=mode_label):
                        # 1. PWD inside loop_home -> rc=1
                        r1 = _run_ps_hook(ps_exe, PS_HOOK, ["--", "git status"], cwd=self.dirs["stage"], env=miss_env)
                        self.assertEqual(r1.returncode, 1, _decode_utf8(r1.stderr))

                        # 2. Outside PWD + Loop XXN_LOOP_SESSION_ROOT -> rc=1
                        r2 = _run_ps_hook(
                            ps_exe,
                            PS_HOOK,
                            ["--", "git status"],
                            cwd=self.dirs["outside"],
                            env={**miss_env, "XXN_LOOP_SESSION_ROOT": str(self.dirs["stage"])},
                        )
                        self.assertEqual(r2.returncode, 1)

                        # 3. Outside PWD + blank/empty session root -> rc=1
                        blank_sr = "   " if os.name == "nt" else ""
                        r3 = _run_ps_hook(
                            ps_exe,
                            PS_HOOK,
                            ["--", "git status"],
                            cwd=self.dirs["outside"],
                            env={**miss_env, "XXN_LOOP_SESSION_ROOT": blank_sr},
                        )
                        self.assertEqual(r3.returncode, 1)

                        # 4. Outside PWD + Loop --session-root -> rc=1
                        r4 = _run_ps_hook(
                            ps_exe,
                            PS_HOOK,
                            ["--session-root", str(self.dirs["stage"]), "--", "git status"],
                            cwd=self.dirs["outside"],
                            env=miss_env,
                        )
                        self.assertEqual(r4.returncode, 1)

                        # 5. Outside PWD + conflicting --session-root vs XXN_LOOP_SESSION_ROOT -> rc=1
                        r5 = _run_ps_hook(
                            ps_exe,
                            PS_HOOK,
                            ["--session-root", str(self.dirs["outside"]), "--", "git status"],
                            cwd=self.dirs["outside"],
                            env={**miss_env, "XXN_LOOP_SESSION_ROOT": str(self.dirs["similar_outside"])},
                        )
                        self.assertEqual(r5.returncode, 1)

                        # 6. Outside PWD + piped stdin JSON -> rc=1
                        pipe_bytes = json.dumps({"command": "git status", "session_root": str(self.dirs["stage"])}).encode("utf-8")
                        r6 = _run_ps_hook(
                            ps_exe, PS_HOOK, [], cwd=self.dirs["outside"], env=miss_env, stdin_bytes=pipe_bytes
                        )
                        self.assertEqual(r6.returncode, 1)

                        # 7. Strict mode & --require-session-root -> rc=1
                        r7a = _run_ps_hook(
                            ps_exe,
                            PS_HOOK,
                            ["--", "git status"],
                            cwd=self.dirs["outside"],
                            env={**miss_env, "XXN_LOOP_HOOK_STRICT": "1"},
                        )
                        self.assertEqual(r7a.returncode, 1)
                        r7b = _run_ps_hook(
                            ps_exe,
                            PS_HOOK,
                            ["--require-session-root", "--session-root", str(self.dirs["outside"]), "--", "git status"],
                            cwd=self.dirs["outside"],
                            env=miss_env,
                        )
                        self.assertEqual(r7b.returncode, 1)

                        # 8. External NTFS junction (Windows) or symlink (POSIX) pointing into loop_home -> rc=1
                        assert ext_link is not None
                        r8a = _run_ps_hook(ps_exe, PS_HOOK, ["--", "git status"], cwd=ext_link, env=miss_env)
                        self.assertEqual(r8a.returncode, 1, _decode_utf8(r8a.stderr))
                        r8b = _run_ps_hook(
                            ps_exe,
                            PS_HOOK,
                            ["--session-root", str(ext_link), "--", "git status"],
                            cwd=self.dirs["outside"],
                            env=miss_env,
                        )
                        self.assertEqual(r8b.returncode, 1, _decode_utf8(r8b.stderr))

                        # 9. Similar-prefix outside dir (loop-home-other) -> rc=0
                        r9 = _run_ps_hook(
                            ps_exe, PS_HOOK, ["--", "git status"], cwd=self.dirs["similar_outside"], env=miss_env
                        )
                        self.assertEqual(r9.returncode, 0, _decode_utf8(r9.stderr))

                        # 10. Malformed/bad --session-root & invalid XXN_LOOP_HOME -> rc=1
                        r10 = _run_ps_hook(
                            ps_exe, PS_HOOK, ["--session-root", "", "--", "git status"], cwd=self.dirs["outside"], env=miss_env
                        )
                        self.assertEqual(r10.returncode, 1)
                        bad_home = "C:\\" if os.name == "nt" else "/"
                        r11 = _run_ps_hook(
                            ps_exe,
                            PS_HOOK,
                            ["--", "git status"],
                            cwd=self.dirs["outside"],
                            env={**miss_env, "XXN_LOOP_HOME": bad_home},
                        )
                        self.assertEqual(r11.returncode, 1)

                # Malformed stdin JSON / null session_root / --require-session-root missing root with live loop -> rc=1
                live_env = _base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
                for bad_json in (b"{broken", b'{"command":"git status","session_root":null}'):
                    rb = _run_ps_hook(ps_exe, PS_HOOK, [], cwd=self.dirs["stage"], env=live_env, stdin_bytes=bad_json)
                    self.assertEqual(rb.returncode, 1)
                r_req = _run_ps_hook(
                    ps_exe, PS_HOOK, ["--require-session-root", "--", "git status"], cwd=self.dirs["stage"], env=live_env
                )
                self.assertEqual(r_req.returncode, 1)
        finally:
            if os.name == "nt" and ext_link is not None and ext_link.exists():
                subprocess.run(["cmd", "/c", "rmdir", str(ext_link)], capture_output=True, check=False)

    def test_uv_fallback_scoped_to_xxn_lite_loop_only(self) -> None:
        uv_exe = shutil.which("uv")
        if not uv_exe:
            self.skipTest("uv not found on PATH")
        uv_dir = Path(uv_exe).parent
        if (uv_dir / ("loop.exe" if os.name == "nt" else "loop")).exists():
            uv_only_bin = self.root / "ps-uv-only-bin"
            uv_only_bin.mkdir()
            if os.name == "nt":
                shutil.copy2(uv_exe, uv_only_bin / Path(uv_exe).name)
            else:
                os.symlink(uv_exe, uv_only_bin / "uv")
            uv_path_str = str(uv_only_bin)
        else:
            uv_path_str = str(uv_dir)

        uv_env = _base_env(self.dirs["loop_home"], extra={"PATH": uv_path_str})
        ps_exe = self.shells[0][1]

        r_blk = _run_ps_hook(ps_exe, PS_HOOK, ["--", "gh pr merge 1"], cwd=self.dirs["stage"], env=uv_env)
        self.assertEqual(r_blk.returncode, 2, _decode_utf8(r_blk.stderr))
        self.assertFalse(json.loads(_decode_utf8(r_blk.stdout))["allowed"])

        unrelated_proj = self.root / "ps-unrelated-proj"
        unrelated_proj.mkdir()
        (unrelated_proj / "pyproject.toml").write_text('[project]\nname = "unrelated-demo"\n', encoding="utf-8")
        copied_hook = self.root / "ps-standalone-hooks" / "loop-guard.ps1"
        copied_hook.parent.mkdir()
        shutil.copy2(PS_HOOK, copied_hook)

        r_ok = _run_ps_hook(ps_exe, copied_hook, ["--", "git status"], cwd=unrelated_proj, env=uv_env)
        self.assertEqual(r_ok.returncode, 0, _decode_utf8(r_ok.stderr))
        self.assertEqual(r_ok.stderr, b"")

        r_loop = _run_ps_hook(ps_exe, copied_hook, ["--", "git status"], cwd=self.dirs["stage"], env=uv_env)
        self.assertEqual(r_loop.returncode, 1)


if __name__ == "__main__":
    unittest.main()
