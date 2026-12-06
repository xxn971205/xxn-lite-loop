"""5.10 Thin PowerShell guard hook E2E tests (powershell.exe / pwsh, parallelized)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Callable

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from hooks_e2e_helpers import (  # noqa: E402
    ARGV_ECHO_CASES,
    B1_BLOCKED_COMMANDS,
    FALSE_POSITIVE_PYPROJECT,
    MULTILINE_FALSE_POSITIVE_PYPROJECT,
    PS_HOOK,
    PS_OBFUSCATION_COMMANDS,
    REPO_ROOT,
    SAME_LINE_MULTILINE_TRUE_PYPROJECT,
    available_powershell_shells,
    base_env,
    create_windows_argv_echo_stub,
    decode_utf8,
    resolve_loop_exe,
    run_ps_hook,
    setup_workspace_dirs,
)

_MAX_WORKERS = 4


def _run_parallel_checks(
    tasks: list[tuple[str, Callable[[], subprocess.CompletedProcess[bytes]]]],
) -> list[tuple[str, subprocess.CompletedProcess[bytes]]]:
    if len(tasks) <= 1:
        return [(label, fn()) for label, fn in tasks]
    with ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(tasks))) as pool:
        futures = [(label, pool.submit(fn)) for label, fn in tasks]
        return [(label, fut.result()) for label, fut in futures]


def _probe_ps_retains_empty_env(ps_exe: str, cwd: Path, env_with_empty: dict[str, str]) -> bool:
    """Return True if this PowerShell runtime keeps an empty-string env entry visible."""
    cmd = [ps_exe, "-NoProfile"]
    if os.name == "nt":
        cmd.extend(["-ExecutionPolicy", "Bypass"])
    cmd.extend(
        [
            "-Command",
            "if (Test-Path Env:XXN_LOOP_SESSION_ROOT) { 'YES'; exit 0 }; "
            "foreach ($e in [System.Environment]::GetEnvironmentVariables().GetEnumerator()) { "
            "if ([string]::Equals([string]$e.Key, 'XXN_LOOP_SESSION_ROOT', "
            "[System.StringComparison]::OrdinalIgnoreCase)) { 'YES'; exit 0 } }; 'NO'",
        ]
    )
    res = subprocess.run(cmd, cwd=str(cwd), env=env_with_empty, capture_output=True, check=False)
    return res.returncode == 0 and res.stdout.decode("utf-8", errors="replace").strip() == "YES"


class TestPowerShellHookEndToEnd(unittest.TestCase):
    """End-to-end subprocess verification of `loop-guard.ps1` on powershell.exe and/or pwsh."""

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
        self.primary_name, self.primary_exe = self.shells[0]
        self.secondary_shells = self.shells[1:]

    def tearDown(self) -> None:
        if hasattr(self, "_tmp"):
            self._tmp.cleanup()

    def test_outside_three_modes_utf8_and_no_param_hijacking(self) -> None:
        env = base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        payload = json.dumps({"command": "gh pr merge 1", "cwd": str(self.dirs["outside"])}, ensure_ascii=False).encode(
            "utf-8"
        )

        tasks: list[tuple[str, Callable[[], subprocess.CompletedProcess[bytes]]]] = [
            (
                f"{self.primary_name}:argv",
                lambda: run_ps_hook(self.primary_exe, PS_HOOK, ["--", "gh pr merge 1"], cwd=self.dirs["outside"], env=env),
            ),
            (
                f"{self.primary_name}:env",
                lambda: run_ps_hook(
                    self.primary_exe,
                    PS_HOOK,
                    [],
                    cwd=self.dirs["outside"],
                    env={**env, "XXN_LOOP_GUARD_COMMAND": "gh pr merge 1"},
                ),
            ),
            (
                f"{self.primary_name}:stdin",
                lambda: run_ps_hook(
                    self.primary_exe, PS_HOOK, [], cwd=self.dirs["outside"], env=env, stdin_bytes=payload
                ),
            ),
            (
                f"{self.primary_name}:no_param_hijack",
                lambda: run_ps_hook(
                    self.primary_exe,
                    PS_HOOK,
                    ["Invoke-RestMethod", "-Method", "Post", "-Uri", "https://api.github.com/repos/a/b/issues"],
                    cwd=self.dirs["stage"],
                    env=env,
                ),
            ),
            (
                f"{self.primary_name}:empty_cli_arg",
                lambda: run_ps_hook(
                    self.primary_exe, PS_HOOK, ["--", ""], cwd=self.dirs["stage"], env=env, stdin_bytes=b"{broken"
                ),
            ),
        ]
        for sec_name, sec_exe in self.secondary_shells:
            tasks.extend(
                [
                    (
                        f"{sec_name}:argv",
                        lambda exe=sec_exe: run_ps_hook(
                            exe, PS_HOOK, ["--", "gh pr merge 1"], cwd=self.dirs["outside"], env=env
                        ),
                    ),
                    (
                        f"{sec_name}:no_param_hijack",
                        lambda exe=sec_exe: run_ps_hook(
                            exe,
                            PS_HOOK,
                            ["Invoke-RestMethod", "-Method", "Post", "-Uri", "https://api.github.com/repos/a/b/issues"],
                            cwd=self.dirs["stage"],
                            env=env,
                        ),
                    ),
                    (
                        f"{sec_name}:empty_cli_arg",
                        lambda exe=sec_exe: run_ps_hook(
                            exe, PS_HOOK, ["--", ""], cwd=self.dirs["stage"], env=env, stdin_bytes=b"{broken"
                        ),
                    ),
                ]
            )

        for label, proc in _run_parallel_checks(tasks):
            with self.subTest(case=label):
                if label.endswith(":no_param_hijack"):
                    self.assertEqual(proc.returncode, 2, f"{label}: {decode_utf8(proc.stderr)}")
                    self.assertFalse(json.loads(decode_utf8(proc.stdout))["allowed"])
                elif label.endswith(":empty_cli_arg"):
                    self.assertEqual(proc.returncode, 0, decode_utf8(proc.stderr))
                    self.assertTrue(json.loads(decode_utf8(proc.stdout))["allowed"])
                else:
                    self.assertEqual(proc.returncode, 0, decode_utf8(proc.stderr))
                    self.assertTrue(json.loads(decode_utf8(proc.stdout))["outside_loop_home"])

    def test_b1_cd_escape_obfuscation_and_utf8_fidelity(self) -> None:
        env = base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        stage_str = str(self.dirs["stage"])
        outside = self.dirs["outside"]
        zh_payload = json.dumps(
            {"command": 'git commit -m "Closes #1"', "session_root": str(self.dirs["follow"])},
            ensure_ascii=False,
        ).encode("utf-8")

        tasks: list[tuple[str, Callable[[], subprocess.CompletedProcess[bytes]]]] = []
        # Full B1 × 3 entrypoints + all PS obfuscations + UTF-8 roles on primary PowerShell
        for cmd in B1_BLOCKED_COMMANDS:
            tasks.append(
                (
                    f"{self.primary_name}:b1_env:{cmd}",
                    lambda c=cmd: run_ps_hook(
                        self.primary_exe, PS_HOOK, ["--", c], cwd=outside, env={**env, "XXN_LOOP_SESSION_ROOT": stage_str}
                    ),
                )
            )
            tasks.append(
                (
                    f"{self.primary_name}:b1_arg:{cmd}",
                    lambda c=cmd: run_ps_hook(
                        self.primary_exe, PS_HOOK, ["--session-root", stage_str, "--", c], cwd=outside, env=env
                    ),
                )
            )
            payload = json.dumps({"command": cmd, "session_root": stage_str, "cwd": str(outside)}, ensure_ascii=False).encode(
                "utf-8"
            )
            tasks.append(
                (
                    f"{self.primary_name}:b1_stdin:{cmd}",
                    lambda p=payload: run_ps_hook(
                        self.primary_exe, PS_HOOK, [], cwd=outside, env=env, stdin_bytes=p
                    ),
                )
            )

        for obf in PS_OBFUSCATION_COMMANDS:
            tasks.append(
                (
                    f"{self.primary_name}:obf:{obf}",
                    lambda o=obf: run_ps_hook(self.primary_exe, PS_HOOK, ["--", o], cwd=self.dirs["stage"], env=env),
                )
            )

        tasks.extend(
            [
                (
                    f"{self.primary_name}:allow_push",
                    lambda: run_ps_hook(
                        self.primary_exe,
                        PS_HOOK,
                        ["--", "git push origin HEAD:refs/heads/loopwork/a"],
                        cwd=self.dirs["stage"],
                        env=env,
                    ),
                ),
                (
                    f"{self.primary_name}:follow_ro",
                    lambda: run_ps_hook(
                        self.primary_exe, PS_HOOK, ["--", "git log -n 5"], cwd=self.dirs["follow"], env=env
                    ),
                ),
                (
                    f"{self.primary_name}:follow_wr",
                    lambda: run_ps_hook(
                        self.primary_exe, PS_HOOK, ["--", 'git commit -m "Closes #1"'], cwd=self.dirs["follow"], env=env
                    ),
                ),
                (
                    f"{self.primary_name}:partner_allow",
                    lambda: run_ps_hook(
                        self.primary_exe,
                        PS_HOOK,
                        ["--", "loop doctor --write-host-yaml"],
                        cwd=self.dirs["partner"],
                        env=env,
                    ),
                ),
                (
                    f"{self.primary_name}:stage_doctor_block",
                    lambda: run_ps_hook(
                        self.primary_exe,
                        PS_HOOK,
                        ["--", "loop doctor --write-host-yaml"],
                        cwd=self.dirs["stage"],
                        env=env,
                    ),
                ),
                (
                    f"{self.primary_name}:zh_stdin",
                    lambda: run_ps_hook(
                        self.primary_exe, PS_HOOK, [], cwd=outside, env=env, stdin_bytes=zh_payload
                    ),
                ),
                (
                    f"{self.primary_name}:zh_env",
                    lambda: run_ps_hook(
                        self.primary_exe,
                        PS_HOOK,
                        [],
                        cwd=self.dirs["partner"],
                        env={**env, "XXN_LOOP_GUARD_COMMAND": "loop doctor --write-host-yaml"},
                    ),
                ),
            ]
        )

        # Focused parity checks on secondary shell (e.g. pwsh alongside powershell.exe)
        for sec_name, sec_exe in self.secondary_shells:
            sec_payload = json.dumps(
                {"command": "git push origin --delete feat", "session_root": stage_str, "cwd": str(outside)},
                ensure_ascii=False,
            ).encode("utf-8")
            tasks.extend(
                [
                    (
                        f"{sec_name}:b1_env:delete",
                        lambda exe=sec_exe: run_ps_hook(
                            exe,
                            PS_HOOK,
                            ["--", "git push origin --delete feat"],
                            cwd=outside,
                            env={**env, "XXN_LOOP_SESSION_ROOT": stage_str},
                        ),
                    ),
                    (
                        f"{sec_name}:b1_stdin:delete",
                        lambda exe=sec_exe, p=sec_payload: run_ps_hook(
                            exe, PS_HOOK, [], cwd=outside, env=env, stdin_bytes=p
                        ),
                    ),
                    (
                        f"{sec_name}:obf:iex",
                        lambda exe=sec_exe: run_ps_hook(
                            exe, PS_HOOK, ["--", 'iex "git status"'], cwd=self.dirs["stage"], env=env
                        ),
                    ),
                    (
                        f"{sec_name}:zh_stdin",
                        lambda exe=sec_exe: run_ps_hook(
                            exe, PS_HOOK, [], cwd=outside, env=env, stdin_bytes=zh_payload
                        ),
                    ),
                    (
                        f"{sec_name}:partner_allow",
                        lambda exe=sec_exe: run_ps_hook(
                            exe, PS_HOOK, ["--", "loop doctor --write-host-yaml"], cwd=self.dirs["partner"], env=env
                        ),
                    ),
                ]
            )

        for label, proc in _run_parallel_checks(tasks):
            with self.subTest(case=label):
                if label.endswith(":allow_push"):
                    self.assertEqual(proc.returncode, 0, decode_utf8(proc.stderr))
                elif label.endswith(":follow_ro"):
                    self.assertEqual(proc.returncode, 0, decode_utf8(proc.stderr))
                    self.assertEqual(json.loads(decode_utf8(proc.stdout))["role"], "跟进")
                elif label.endswith(":partner_allow") or label.endswith(":zh_env"):
                    self.assertEqual(proc.returncode, 0, decode_utf8(proc.stderr))
                    self.assertEqual(json.loads(decode_utf8(proc.stdout))["role"], "搭档")
                elif label.endswith(":zh_stdin"):
                    self.assertEqual(proc.returncode, 2, decode_utf8(proc.stderr))
                    self.assertEqual(json.loads(decode_utf8(proc.stdout))["role"], "跟进")
                else:
                    self.assertEqual(
                        proc.returncode,
                        2,
                        f"{label}: out={decode_utf8(proc.stdout)} err={decode_utf8(proc.stderr)}",
                    )

    def test_colon_split_session_root_and_argv_echo_fidelity(self) -> None:
        """B-3 (`pwsh -File --session-root=C:\\...`) and QN-2 (CommandLineToArgvW argv-echo fidelity)."""
        env = base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        stage_str = str(self.dirs["stage"])
        outside_str = str(self.dirs["outside"])

        tasks: list[tuple[str, Callable[[], subprocess.CompletedProcess[bytes]]]] = []
        for name, ps_exe in self.shells:
            # B-3: `--session-root=<path>` with drive colon on Windows must not split and fail
            tasks.append(
                (
                    f"{name}:eq_outside",
                    lambda exe=ps_exe: run_ps_hook(
                        exe, PS_HOOK, [f"--session-root={outside_str}", "--", "git status"], cwd=self.dirs["outside"], env=env
                    ),
                )
            )
            tasks.append(
                (
                    f"{name}:eq_stage_escape",
                    lambda exe=ps_exe: run_ps_hook(
                        exe,
                        PS_HOOK,
                        [f"--session-root={stage_str}", "--", "gh pr merge 1"],
                        cwd=self.dirs["outside"],
                        env=env,
                    ),
                )
            )
            tasks.append(
                (
                    f"{name}:eq_stage_multi_arg",
                    lambda exe=ps_exe: run_ps_hook(
                        exe,
                        PS_HOOK,
                        [f"--session-root={stage_str}", "--", "git", "commit", "-m", "Closes #1"],
                        cwd=self.dirs["outside"],
                        env=env,
                    ),
                )
            )
            if self._argv_echo_stub is not None:
                echo_env = base_env(self.dirs["loop_home"], loop_bin=str(self._argv_echo_stub), clear_path=True)
                tasks.append(
                    (
                        f"{name}:argv_echo",
                        lambda exe=ps_exe, e=echo_env: run_ps_hook(
                            exe, PS_HOOK, ["--", *ARGV_ECHO_CASES], cwd=self.dirs["outside"], env=e
                        ),
                    )
                )

        expected_argv = ["guard", "--shell", "powershell", "--", *ARGV_ECHO_CASES]
        for label, proc in _run_parallel_checks(tasks):
            with self.subTest(case=label):
                if label.endswith(":eq_outside"):
                    self.assertEqual(proc.returncode, 0, decode_utf8(proc.stderr))
                    self.assertTrue(json.loads(decode_utf8(proc.stdout))["outside_loop_home"])
                elif label.endswith(":eq_stage_escape") or label.endswith(":eq_stage_multi_arg"):
                    self.assertEqual(proc.returncode, 2, f"{label}: {decode_utf8(proc.stderr)}")
                    data = json.loads(decode_utf8(proc.stdout))
                    self.assertFalse(data["allowed"])
                    self.assertEqual(data["session_root_source"], "arg")
                elif label.endswith(":argv_echo"):
                    self.assertEqual(proc.returncode, 0, decode_utf8(proc.stderr))
                    self.assertEqual(json.loads(decode_utf8(proc.stdout)), expected_argv)

    def test_missing_loop_fail_closed_ntfs_junction_and_default_home(self) -> None:
        """Q-2/B-2 (missing default .xxn-loop), Q-3 (outside session-root), and N-1 (dangling junction + empty env)."""
        missing_modes = [
            ("empty_path", base_env(self.dirs["loop_home"], clear_path=True)),
            ("bad_bin", base_env(self.dirs["loop_home"], include_loop_on_path=True, loop_bin=str(self.root / "no-such-loop.exe"))),
        ]

        # Q-2/B-2 fixture: fresh USERPROFILE/HOME where `.xxn-loop` has NOT been created yet
        fresh_profile = self.root / "fresh-user-profile"
        fresh_profile.mkdir(parents=True, exist_ok=True)
        fresh_default_env = base_env(
            None,
            clear_path=True,
            extra={"USERPROFILE": str(fresh_profile), "HOME": str(fresh_profile)},
        )

        # N-1 fixture: live NTFS junction (or POSIX symlink) + dangling NTFS junction (or dangling symlink)
        ext_link: Path
        dangling_link: Path
        if os.name == "nt":
            ext_link = self.root / "ext-ntfs-junction"
            mk = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(ext_link), str(self.dirs["loop_home"])],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(mk.returncode, 0, f"mklink /J failed: {mk.stdout} {mk.stderr}")

            dangling_target = self.root / "dangling-junction-target"
            dangling_target.mkdir()
            dangling_link = self.root / "dangling-ntfs-junction"
            mk_d = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(dangling_link), str(dangling_target)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(mk_d.returncode, 0, f"dangling mklink /J failed: {mk_d.stdout} {mk_d.stderr}")
            dangling_target.rmdir()
        else:
            ext_link = self.root / "ext-ps-symlink"
            os.symlink(self.dirs["loop_home"], ext_link)
            dangling_link = self.root / "dangling-ps-symlink"
            os.symlink(self.root / "deleted-ps-target", dangling_link)

        pipe_bytes = json.dumps({"command": "git status", "session_root": str(self.dirs["stage"])}).encode("utf-8")
        bad_home = "C:\\" if os.name == "nt" else "/"
        live_env = base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)

        # Probe whether each PowerShell runtime keeps explicit empty-string env vars on this OS (N-1 boundary)
        empty_sr_env = {**missing_modes[0][1], "XXN_LOOP_SESSION_ROOT": ""}
        retains_empty_by_shell: dict[str, bool] = {}
        for sh_name, sh_exe in self.shells:
            retains = _probe_ps_retains_empty_env(sh_exe, self.dirs["outside"], empty_sr_env)
            if os.name != "nt":
                self.assertTrue(retains, f"POSIX PowerShell ({sh_name}) must retain empty env vars")
            retains_empty_by_shell[sh_name] = retains

        try:
            tasks: list[tuple[str, int, Callable[[], subprocess.CompletedProcess[bytes]]]] = []

            def add_matrix(shell_name: str, ps_exe: str, mode_label: str, miss_env: dict[str, str]) -> None:
                pfx = f"{shell_name}:{mode_label}"
                tasks.extend(
                    [
                        (f"{pfx}:pwd_in_loop", 1, lambda e=ps_exe, m=miss_env: run_ps_hook(e, PS_HOOK, ["--", "git status"], cwd=self.dirs["stage"], env=m)),
                        (f"{pfx}:env_sr_in_loop", 1, lambda e=ps_exe, m=miss_env: run_ps_hook(e, PS_HOOK, ["--", "git status"], cwd=self.dirs["outside"], env={**m, "XXN_LOOP_SESSION_ROOT": str(self.dirs["stage"])})),
                        (f"{pfx}:env_sr_outside_q3", 1, lambda e=ps_exe, m=miss_env: run_ps_hook(e, PS_HOOK, ["--", "git status"], cwd=self.dirs["outside"], env={**m, "XXN_LOOP_SESSION_ROOT": str(self.dirs["outside"])})),
                        (f"{pfx}:env_sr_blank", 1, lambda e=ps_exe, m=miss_env: run_ps_hook(e, PS_HOOK, ["--", "git status"], cwd=self.dirs["outside"], env={**m, "XXN_LOOP_SESSION_ROOT": "   "})),
                        (f"{pfx}:arg_sr_in_loop", 1, lambda e=ps_exe, m=miss_env: run_ps_hook(e, PS_HOOK, ["--session-root", str(self.dirs["stage"]), "--", "git status"], cwd=self.dirs["outside"], env=m)),
                        (f"{pfx}:arg_sr_outside_q3", 1, lambda e=ps_exe, m=miss_env: run_ps_hook(e, PS_HOOK, ["--session-root", str(self.dirs["outside"]), "--", "git status"], cwd=self.dirs["outside"], env=m)),
                        (f"{pfx}:arg_sr_empty", 1, lambda e=ps_exe, m=miss_env: run_ps_hook(e, PS_HOOK, ["--session-root", "", "--", "git status"], cwd=self.dirs["outside"], env=m)),
                        (f"{pfx}:arg_sr_eq_empty", 1, lambda e=ps_exe, m=miss_env: run_ps_hook(e, PS_HOOK, ["--session-root=", "--", "git status"], cwd=self.dirs["outside"], env=m)),
                        (f"{pfx}:piped_stdin", 1, lambda e=ps_exe, m=miss_env: run_ps_hook(e, PS_HOOK, [], cwd=self.dirs["outside"], env=m, stdin_bytes=pipe_bytes)),
                        (f"{pfx}:strict_env", 1, lambda e=ps_exe, m=miss_env: run_ps_hook(e, PS_HOOK, ["--", "git status"], cwd=self.dirs["outside"], env={**m, "XXN_LOOP_HOOK_STRICT": "1"})),
                        (f"{pfx}:require_sr", 1, lambda e=ps_exe, m=miss_env: run_ps_hook(e, PS_HOOK, ["--require-session-root", "--", "git status"], cwd=self.dirs["outside"], env=m)),
                        (f"{pfx}:junction_cwd", 1, lambda e=ps_exe, m=miss_env: run_ps_hook(e, PS_HOOK, ["--", "git status"], cwd=ext_link, env=m)),
                        (f"{pfx}:dangling_home", 1, lambda e=ps_exe, m=miss_env: run_ps_hook(e, PS_HOOK, ["--", "git status"], cwd=self.dirs["outside"], env={**m, "XXN_LOOP_HOME": str(dangling_link)})),
                        (f"{pfx}:dangling_home_sub", 1, lambda e=ps_exe, m=miss_env: run_ps_hook(e, PS_HOOK, ["--", "git status"], cwd=self.dirs["outside"], env={**m, "XXN_LOOP_HOME": str(dangling_link / "sub")})),
                        (f"{pfx}:similar_prefix_ok", 0, lambda e=ps_exe, m=miss_env: run_ps_hook(e, PS_HOOK, ["--", "git status"], cwd=self.dirs["similar_outside"], env=m)),
                        (f"{pfx}:bad_home_root", 1, lambda e=ps_exe, m=miss_env: run_ps_hook(e, PS_HOOK, ["--", "git status"], cwd=self.dirs["outside"], env={**m, "XXN_LOOP_HOME": bad_home})),
                    ]
                )

            for mode_label, miss_env in missing_modes:
                add_matrix(self.primary_name, self.primary_exe, mode_label, miss_env)

            for sh_name, sh_exe in self.shells:
                if retains_empty_by_shell.get(sh_name):
                    tasks.append(
                        (
                            f"{sh_name}:empty_sr_env_retained",
                            1,
                            lambda e=sh_exe: run_ps_hook(
                                e, PS_HOOK, ["--", "git status"], cwd=self.dirs["outside"], env=empty_sr_env
                            ),
                        )
                    )

            # Q-2/B-2: Default %USERPROFILE%\.xxn-loop not yet created -> ordinary project MUST pass (rc=0)
            for name, ps_exe in self.shells:
                tasks.append(
                    (
                        f"{name}:q2_missing_default_home_ok",
                        0,
                        lambda e=ps_exe: run_ps_hook(
                            e, PS_HOOK, ["--", "git status"], cwd=self.dirs["outside"], env=fresh_default_env
                        ),
                    )
                )

            # Secondary shell parity on critical missing-loop cases
            sec_miss = missing_modes[0][1]
            for sec_name, sec_exe in self.secondary_shells:
                tasks.extend(
                    [
                        (f"{sec_name}:pwd_in_loop", 1, lambda e=sec_exe: run_ps_hook(e, PS_HOOK, ["--", "git status"], cwd=self.dirs["stage"], env=sec_miss)),
                        (f"{sec_name}:arg_sr_outside_q3", 1, lambda e=sec_exe: run_ps_hook(e, PS_HOOK, ["--session-root", str(self.dirs["outside"]), "--", "git status"], cwd=self.dirs["outside"], env=sec_miss)),
                        (f"{sec_name}:env_sr_outside_q3", 1, lambda e=sec_exe: run_ps_hook(e, PS_HOOK, ["--", "git status"], cwd=self.dirs["outside"], env={**sec_miss, "XXN_LOOP_SESSION_ROOT": str(self.dirs["outside"])})),
                        (f"{sec_name}:junction_cwd", 1, lambda e=sec_exe: run_ps_hook(e, PS_HOOK, ["--", "git status"], cwd=ext_link, env=sec_miss)),
                        (f"{sec_name}:dangling_home", 1, lambda e=sec_exe: run_ps_hook(e, PS_HOOK, ["--", "git status"], cwd=self.dirs["outside"], env={**sec_miss, "XXN_LOOP_HOME": str(dangling_link)})),
                        (f"{sec_name}:similar_prefix_ok", 0, lambda e=sec_exe: run_ps_hook(e, PS_HOOK, ["--", "git status"], cwd=self.dirs["similar_outside"], env=sec_miss)),
                    ]
                )

            # Live loop malformed stdin JSON & missing required session-root -> rc=1
            for bad_label, bad_json in (("broken", b"{broken"), ("null_sr", b'{"command":"git status","session_root":null}')):
                tasks.append(
                    (
                        f"{self.primary_name}:live_{bad_label}",
                        1,
                        lambda b=bad_json: run_ps_hook(
                            self.primary_exe, PS_HOOK, [], cwd=self.dirs["stage"], env=live_env, stdin_bytes=b
                        ),
                    )
                )
            tasks.append(
                (
                    f"{self.primary_name}:live_req_sr",
                    1,
                    lambda: run_ps_hook(
                        self.primary_exe,
                        PS_HOOK,
                        ["--require-session-root", "--", "git status"],
                        cwd=self.dirs["stage"],
                        env=live_env,
                    ),
                )
            )

            expected_rc = {label: rc for label, rc, _ in tasks}
            results = _run_parallel_checks([(label, fn) for label, _, fn in tasks])
            for label, proc in results:
                with self.subTest(case=label):
                    self.assertEqual(
                        proc.returncode,
                        expected_rc[label],
                        f"{label}: expected rc={expected_rc[label]}, got {proc.returncode}, stderr={decode_utf8(proc.stderr)}",
                    )
        finally:
            if os.name == "nt":
                for junc in (ext_link, dangling_link):
                    subprocess.run(["cmd", "/c", "rmdir", str(junc)], capture_output=True, check=False)

    def test_uv_fallback_scoped_strictly_to_project_name(self) -> None:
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

        uv_env = base_env(self.dirs["loop_home"], extra={"PATH": uv_path_str})

        copied_hook = self.root / "ps-standalone-hooks" / "loop-guard.ps1"
        copied_hook.parent.mkdir()
        shutil.copy2(PS_HOOK, copied_hook)

        unrelated_proj = self.root / "ps-unrelated-proj"
        unrelated_proj.mkdir()
        (unrelated_proj / "pyproject.toml").write_text(FALSE_POSITIVE_PYPROJECT, encoding="utf-8")

        multiline_no_cli = self.root / "ps-multiline-no-cli"
        multiline_no_cli.mkdir()
        (multiline_no_cli / "pyproject.toml").write_text(MULTILINE_FALSE_POSITIVE_PYPROJECT, encoding="utf-8")

        multiline_with_cli = self.root / "ps-multiline-with-cli"
        (multiline_with_cli / "src" / "xxn_lite_loop").mkdir(parents=True)
        (multiline_with_cli / "src" / "xxn_lite_loop" / "cli.py").write_text("", encoding="utf-8")
        (multiline_with_cli / "pyproject.toml").write_text(MULTILINE_FALSE_POSITIVE_PYPROJECT, encoding="utf-8")

        name_without_cli = self.root / "ps-name-without-cli"
        name_without_cli.mkdir()
        (name_without_cli / "pyproject.toml").write_text('[project]\nname = "xxn-lite-loop"\n', encoding="utf-8")

        tasks: list[tuple[str, Callable[[], subprocess.CompletedProcess[bytes]]]] = [
            (
                "repo_uv_block",
                lambda: run_ps_hook(self.primary_exe, PS_HOOK, ["--", "gh pr merge 1"], cwd=self.dirs["stage"], env=uv_env),
            ),
            (
                "unrelated_pyproject_no_uv",
                lambda: run_ps_hook(self.primary_exe, copied_hook, ["--", "git status"], cwd=unrelated_proj, env=uv_env),
            ),
            (
                "multiline_no_cli_no_uv",
                lambda: run_ps_hook(self.primary_exe, copied_hook, ["--", "git status"], cwd=multiline_no_cli, env=uv_env),
            ),
            (
                "multiline_with_cli_no_uv",
                lambda: run_ps_hook(
                    self.primary_exe, copied_hook, ["--", "git status"], cwd=multiline_with_cli, env=uv_env
                ),
            ),
            (
                "name_without_cli_no_uv",
                lambda: run_ps_hook(self.primary_exe, copied_hook, ["--", "git status"], cwd=name_without_cli, env=uv_env),
            ),
            (
                "standalone_in_loop_fail_closed",
                lambda: run_ps_hook(self.primary_exe, copied_hook, ["--", "git status"], cwd=self.dirs["stage"], env=uv_env),
            ),
        ]

        if self._argv_echo_stub is not None:
            same_line_ml_proj = self.root / "ps-same-line-ml-proj"
            (same_line_ml_proj / "src" / "xxn_lite_loop").mkdir(parents=True)
            (same_line_ml_proj / "src" / "xxn_lite_loop" / "cli.py").write_text("", encoding="utf-8")
            (same_line_ml_proj / "pyproject.toml").write_text(SAME_LINE_MULTILINE_TRUE_PYPROJECT, encoding="utf-8")
            stub_uv_bin = self.root / "ps-stub-uv-bin"
            stub_uv_bin.mkdir()
            if os.name == "nt":
                shutil.copy2(self._argv_echo_stub, stub_uv_bin / "uv.exe")
            else:
                os.symlink(self._argv_echo_stub, stub_uv_bin / "uv")
            stub_uv_env = base_env(self.dirs["loop_home"], extra={"PATH": str(stub_uv_bin)})
            tasks.append(
                (
                    "same_line_triple_quote_invokes_uv",
                    lambda: run_ps_hook(
                        self.primary_exe, copied_hook, ["--", "git status"], cwd=same_line_ml_proj, env=stub_uv_env
                    ),
                )
            )

        res_map = dict(_run_parallel_checks(tasks))

        r_blk = res_map["repo_uv_block"]
        self.assertEqual(r_blk.returncode, 2, decode_utf8(r_blk.stderr))
        self.assertFalse(json.loads(decode_utf8(r_blk.stdout))["allowed"])

        for neg_key in (
            "unrelated_pyproject_no_uv",
            "multiline_no_cli_no_uv",
            "multiline_with_cli_no_uv",
            "name_without_cli_no_uv",
        ):
            with self.subTest(case=neg_key):
                r_ok = res_map[neg_key]
                self.assertEqual(r_ok.returncode, 0, decode_utf8(r_ok.stderr))
                self.assertEqual(r_ok.stdout, b"", f"{neg_key}: must not invoke uv run on non-xxn-lite-loop project")
                self.assertEqual(r_ok.stderr, b"")

        if "same_line_triple_quote_invokes_uv" in res_map:
            r_same = res_map["same_line_triple_quote_invokes_uv"]
            self.assertEqual(r_same.returncode, 0, decode_utf8(r_same.stderr))
            self.assertEqual(
                json.loads(decode_utf8(r_same.stdout)),
                ["run", "--quiet", "--no-sync", "loop", "guard", "--shell", "powershell", "--", "git status"],
            )

        r_loop = res_map["standalone_in_loop_fail_closed"]
        self.assertEqual(r_loop.returncode, 1)

    def test_windows_subst_drive_missing_loop_fail_closed(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows subst drive test runs on Windows only")
        subst_exe = shutil.which("subst")
        if not subst_exe:
            self.skipTest("subst command not available on this Windows host")

        mapped_drive: str | None = None
        last_err = ""
        for code in range(ord("Z"), ord("C"), -1):
            drive = f"{chr(code)}:"
            if Path(f"{drive}\\").exists():
                continue
            res = subprocess.run(
                [subst_exe, drive, str(self.dirs["loop_home"])],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0 and Path(f"{drive}\\").exists():
                mapped_drive = drive
                break
            last_err = f"{res.stdout.strip()} {res.stderr.strip()}".strip()

        if mapped_drive is None:
            self.skipTest(f"No free drive letter or subst restricted: {last_err}")

        try:
            miss_env = base_env(self.dirs["loop_home"], clear_path=True)
            subst_root = Path(f"{mapped_drive}\\")
            subst_stage = subst_root / "work" / "team+api-1" / "3.1#1" / "team+api"
            subst_home_env = base_env(subst_root, clear_path=True)

            tasks: list[tuple[str, int, Callable[[], subprocess.CompletedProcess[bytes]]]] = []
            for sh_name, sh_exe in self.shells:
                tasks.extend(
                    [
                        (
                            f"{sh_name}:subst_cwd_root",
                            1,
                            lambda e=sh_exe: run_ps_hook(e, PS_HOOK, ["--", "git status"], cwd=subst_root, env=miss_env),
                        ),
                        (
                            f"{sh_name}:subst_cwd_stage",
                            1,
                            lambda e=sh_exe: run_ps_hook(e, PS_HOOK, ["--", "git status"], cwd=subst_stage, env=miss_env),
                        ),
                    ]
                )
            tasks.extend(
                [
                    (
                        f"{self.primary_name}:subst_home_stage_rc1",
                        1,
                        lambda: run_ps_hook(
                            self.primary_exe, PS_HOOK, ["--", "git status"], cwd=self.dirs["stage"], env=subst_home_env
                        ),
                    ),
                    (
                        f"{self.primary_name}:subst_home_outside_rc0",
                        0,
                        lambda: run_ps_hook(
                            self.primary_exe, PS_HOOK, ["--", "git status"], cwd=self.dirs["outside"], env=subst_home_env
                        ),
                    ),
                ]
            )

            expected_rc = {label: rc for label, rc, _ in tasks}
            for label, proc in _run_parallel_checks([(label, fn) for label, _, fn in tasks]):
                with self.subTest(case=label):
                    self.assertEqual(
                        proc.returncode,
                        expected_rc[label],
                        f"{label}: expected rc={expected_rc[label]}, got {proc.returncode}, stderr={decode_utf8(proc.stderr)}",
                    )
        finally:
            subprocess.run([subst_exe, mapped_drive, "/D"], capture_output=True, check=False)

    def test_in_place_uv_launch_failure_falls_back_to_step5(self) -> None:
        """In-place loop-guard.ps1 falls back to Step 5 when uv fails without loop guard signature (rc=0 outside, rc=1 inside/strict/stdin)."""
        unsynced = self.root / "unsynced-ps-repo"
        (unsynced / "src" / "xxn_lite_loop" / "hooks").mkdir(parents=True)
        shutil.copy2(REPO_ROOT / "pyproject.toml", unsynced / "pyproject.toml")
        (unsynced / "src" / "xxn_lite_loop" / "cli.py").write_text("", encoding="utf-8")
        unsynced_hook = unsynced / "src" / "xxn_lite_loop" / "hooks" / "loop-guard.ps1"
        shutil.copy2(PS_HOOK, unsynced_hook)

        def _uv_stub_env(tag: str, win_lines: str, posix_lines: str) -> dict[str, str]:
            d = self.root / f"ps-uv-{tag}"
            d.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                (d / "uv.cmd").write_text("@echo off\r\n" + win_lines + "\r\n", encoding="utf-8")
            else:
                p = d / "uv"
                p.write_text("#!/bin/sh\n" + posix_lines + "\n", encoding="utf-8")
                p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            return base_env(self.dirs["loop_home"], clear_path=True, extra={"PATH": f"{d}{os.pathsep}{os.environ.get('PATH', '')}"})

        # Ensure `loop` itself is absent from stub PATH so hook enters uv_project mode
        def _path_without_loop(stub_dir: Path) -> str:
            parts = [str(stub_dir)]
            for seg in os.environ.get("PATH", "").split(os.pathsep):
                if seg and not (Path(seg) / ("loop.exe" if os.name == "nt" else "loop")).exists():
                    parts.append(seg)
            return os.pathsep.join(parts)

        def _clean_uv_env(tag: str, win_lines: str, posix_lines: str) -> dict[str, str]:
            _uv_stub_env(tag, win_lines, posix_lines)
            return base_env(self.dirs["loop_home"], clear_path=True, extra={"PATH": _path_without_loop(self.root / f"ps-uv-{tag}")})

        env_rc2 = _clean_uv_env("rc2", "echo error: Failed to spawn: loop 1>&2\r\nexit /b 2", 'echo "error: Failed to spawn: loop" >&2\nexit 2')
        env_rc1 = _clean_uv_env("rc1", "echo uv crashed 1>&2\r\nexit /b 1", 'echo "uv crashed" >&2\nexit 1')
        env_blk = _clean_uv_env(
            "blk",
            'echo {"allowed": false}\r\necho GUARD BLOCKED: denied 1>&2\r\nexit /b 2',
            'echo \'{"allowed": false}\'\necho "GUARD BLOCKED: denied" >&2\nexit 2',
        )
        stdin_b = json.dumps({"command": "git status", "cwd": str(self.dirs["outside"])}).encode("utf-8")
        exe = self.primary_exe
        for lbl, e_env in (("rc2", env_rc2), ("rc1", env_rc1)):
            r_out = run_ps_hook(exe, unsynced_hook, ["--", "git status"], cwd=self.dirs["outside"], env=e_env)
            self.assertEqual(r_out.returncode, 0, f"{lbl}/outside: {decode_utf8(r_out.stderr)}")
            r_in = run_ps_hook(exe, unsynced_hook, ["--", "git status"], cwd=self.dirs["stage"], env=e_env)
            self.assertEqual(r_in.returncode, 1, f"{lbl}/inside: {decode_utf8(r_in.stderr)}")
            r_sr = run_ps_hook(exe, unsynced_hook, ["--session-root", str(self.dirs["outside"]), "--", "git status"], cwd=self.dirs["outside"], env=e_env)
            self.assertEqual(r_sr.returncode, 1, f"{lbl}/sr")
            r_st = run_ps_hook(exe, unsynced_hook, ["--", "git status"], cwd=self.dirs["outside"], env={**e_env, "XXN_LOOP_HOOK_STRICT": "1"})
            self.assertEqual(r_st.returncode, 1, f"{lbl}/strict")
            r_in_json = run_ps_hook(exe, unsynced_hook, [], cwd=self.dirs["outside"], env=e_env, stdin_bytes=stdin_b)
            self.assertIn(r_in_json.returncode, (1, 2), f"{lbl}/stdin")
        r_blk = run_ps_hook(exe, unsynced_hook, ["--", "git push origin main"], cwd=self.dirs["outside"], env=env_blk)
        self.assertEqual(r_blk.returncode, 2, decode_utf8(r_blk.stderr))
        self.assertIn("GUARD BLOCKED:", decode_utf8(r_blk.stderr))


if __name__ == "__main__":
    unittest.main()
