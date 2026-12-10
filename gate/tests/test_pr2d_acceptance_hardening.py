"""PR 2D regression tests retained after S1 slimming: empty XXN_LOOP_HOME fail-closed, argv handling, and doctor tool probe."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from gate.tests.hooks_e2e_helpers import (  # noqa: E402
    POSIX_HOOK,
    available_posix_shells,
    base_env,
    resolve_loop_exe,
    run_posix_hook,
    setup_workspace_dirs,
)
from xxn_lite_loop.doctor import _default_tool_probe  # noqa: E402
from xxn_lite_loop.guard import resolve_guard_scope  # noqa: E402
from xxn_lite_loop.init_wizard import _check_init_write_permission  # noqa: E402
from xxn_lite_loop.paths import active_loop_home  # noqa: E402
from xxn_lite_loop.schema import ValidationError  # noqa: E402
from xxn_lite_loop.write_ops import _require_workdir_ctx  # noqa: E402


def _run_loop_cli(args: list[str], *, cwd: Path, env: dict[str, str], stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "xxn_lite_loop", *args],
        cwd=str(cwd),
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


class TestDefect1EmptyLoopHomeWithExplicitSessionRoot(unittest.TestCase):
    """Defect 1: XXN_LOOP_HOME='' + explicit session root must fail-closed across guard, doctor, and write_ops."""

    def test_guard_doctor_write_ops_fail_closed_on_empty_loop_home_with_session_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            loop_home = root / "loop-home"
            stage_dir = loop_home / "work" / "o+r-1" / "1#1" / "o+r"
            outside_dir = root / "outside"
            fake_home.mkdir()
            stage_dir.mkdir(parents=True)
            outside_dir.mkdir()

            env_full = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "PYTHONPATH": str(SRC_DIR),
                "XXN_LOOP_HOME": "",
                "XXN_LOOP_SESSION_ROOT": str(stage_dir),
            }

            with self.assertRaisesRegex(ValueError, "XXN_LOOP_HOME"):
                resolve_guard_scope(cwd=str(outside_dir), env={"XXN_LOOP_HOME": "", "XXN_LOOP_SESSION_ROOT": str(stage_dir)})
            with self.assertRaisesRegex(ValueError, "XXN_LOOP_HOME"):
                resolve_guard_scope(cwd=str(outside_dir), arg_session_root=str(stage_dir), env={"XXN_LOOP_HOME": ""})
            with self.assertRaisesRegex(ValueError, "XXN_LOOP_HOME"):
                resolve_guard_scope(
                    cwd=str(outside_dir),
                    stdin_session_root=str(stage_dir),
                    stdin_has_session_root=True,
                    env={"XXN_LOOP_HOME": ""},
                )

            res_guard = _run_loop_cli(["guard", "--", "git push origin main"], cwd=outside_dir, env=env_full)
            self.assertEqual(res_guard.returncode, 2, res_guard.stderr)
            self.assertIn("XXN_LOOP_HOME", res_guard.stderr)

            env_no_sr = {k: v for k, v in env_full.items() if k != "XXN_LOOP_SESSION_ROOT"}
            res_arg = _run_loop_cli(
                ["guard", "--session-root", str(stage_dir), "--", "git push origin main"],
                cwd=outside_dir,
                env=env_no_sr,
            )
            self.assertEqual(res_arg.returncode, 2, res_arg.stderr)
            res_stdin = _run_loop_cli(
                ["guard", "--stdin-json"],
                cwd=outside_dir,
                env=env_no_sr,
                stdin_text=json.dumps({"command": "git push origin main", "session_root": str(stage_dir)}),
            )
            self.assertEqual(res_stdin.returncode, 2, res_stdin.stderr)

            with self.assertRaisesRegex(ValidationError, "XXN_LOOP_HOME"):
                _check_init_write_permission(
                    cwd=str(outside_dir),
                    env={"XXN_LOOP_HOME": "", "XXN_LOOP_SESSION_ROOT": str(stage_dir)},
                )
            res_init = _run_loop_cli(["init", "--env-only", "--confirm"], cwd=outside_dir, env=env_full)
            self.assertEqual(res_init.returncode, 1, res_init.stderr)
            self.assertFalse((fake_home / ".xxn-loop" / ".loop-config.json").exists())

            default_partner = fake_home / ".xxn-loop" / "roles" / "搭档"
            default_partner.mkdir(parents=True)
            with mock.patch.dict(
                os.environ,
                {"HOME": str(fake_home), "XXN_LOOP_HOME": "", "XXN_LOOP_SESSION_ROOT": str(stage_dir)},
                clear=False,
            ):
                with self.assertRaisesRegex(ValidationError, "XXN_LOOP_HOME"):
                    _require_workdir_ctx(str(default_partner))

            with mock.patch.dict(os.environ, {"HOME": str(fake_home), "XXN_LOOP_HOME": ""}, clear=False):
                os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                self.assertTrue(active_loop_home().endswith(".xxn-loop"))
                self.assertTrue(resolve_guard_scope(cwd=str(outside_dir)).outside_loop_home)

            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(loop_home)}, clear=False):
                os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                scope_out = resolve_guard_scope(
                    cwd=str(stage_dir), stdin_session_root=str(outside_dir), stdin_has_session_root=True
                )
                self.assertTrue(scope_out.outside_loop_home)


class TestArgvAndPosixHookPreservation(unittest.TestCase):
    """Verify multi-arg CLI vectors and POSIX hook preserve commit messages with spaces/#."""

    def test_cli_argv_and_shell_multiline_evaluation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dirs = setup_workspace_dirs(Path(tmp))
            env = base_env(dirs["loop_home"])
            for shell, role, parts, rc in (
                ("powershell", "stage", ["Write-Output C:\\\nGet-Location"], 0),
                ("powershell", "stage", ["Write-Output C:\\\ngit push origin main"], 2),
                ("cmd", "stage", ["echo C:\\\ngit push origin main"], 2),
                ("posix", "stage", ["git status # comment\ngit push origin main"], 2),
                ("auto", "stage", ["git", "commit", "-m", "Fixes #9"], 2),
                ("powershell", "stage", ["git", "commit", "-m", "Fixes #9"], 2),
            ):
                with self.subTest(shell=shell, role=role, command=parts):
                    result = _run_loop_cli(["guard", "--shell", shell, "--", *parts], cwd=dirs[role], env=env)
                    self.assertEqual(result.returncode, rc, result.stderr)
                    self.assertEqual(json.loads(result.stdout)["allowed"], rc == 0)

    @unittest.skipIf(os.name == "nt", "POSIX hook requires a POSIX shell")
    def test_posix_hook_preserves_multi_arg_commit_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dirs = setup_workspace_dirs(Path(tmp))
            env = base_env(dirs["loop_home"], loop_bin=resolve_loop_exe())
            for name, shell in available_posix_shells():
                with self.subTest(shell=name):
                    result = run_posix_hook(
                        shell, POSIX_HOOK, ["--", "git", "commit", "-m", "Fixes #9"], cwd=dirs["stage"], env=env,
                    )
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertFalse(json.loads(result.stdout)["allowed"])


class TestDefect4DoctorToolProbeEnv(unittest.TestCase):
    """Defect 4: _default_tool_probe disables gh/glab update notifiers & prompts to prevent Windows CI hangs."""

    def test_default_tool_probe_sets_non_interactive_no_update_env(self) -> None:
        captured: dict[str, object] = {}

        def _fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch("xxn_lite_loop.doctor.shutil.which", return_value="/usr/bin/gh"):
            with mock.patch("xxn_lite_loop.doctor.subprocess.run", side_effect=_fake_run):
                self.assertTrue(_default_tool_probe("gh"))

        self.assertEqual(captured["cmd"], ["/usr/bin/gh", "--version"])
        kwargs = captured["kwargs"]
        assert isinstance(kwargs, dict)
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(kwargs["timeout"], 10)
        self.assertFalse(kwargs["check"])
        probe_env = kwargs["env"]
        assert isinstance(probe_env, dict)
        self.assertEqual(probe_env["GH_NO_UPDATE_NOTIFIER"], "1")
        self.assertEqual(probe_env["GH_NO_EXTENSION_UPDATE_NOTIFIER"], "1")
        self.assertEqual(probe_env["GH_PROMPT_DISABLED"], "1")
        self.assertEqual(probe_env["GLAB_CHECK_UPDATE"], "false")
        self.assertEqual(probe_env["GIT_TERMINAL_PROMPT"], "0")
        isolated_dir = probe_env["GH_CONFIG_DIR"]
        self.assertTrue(isolated_dir and "xxn-loop-probe-" in isolated_dir)
        for key in (
            "HOME",
            "USERPROFILE",
            "XDG_CONFIG_HOME",
            "XDG_STATE_HOME",
            "XDG_CACHE_HOME",
            "GLAB_CONFIG_DIR",
            "APPDATA",
            "LOCALAPPDATA",
        ):
            self.assertEqual(probe_env[key], isolated_dir)
        self.assertFalse(Path(isolated_dir).exists())

    def test_default_tool_probe_does_not_write_to_caller_home_or_xdg(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_cfg = root / "xdg-config"
            fake_state = root / "xdg-state"
            fake_home.mkdir()
            fake_cfg.mkdir()
            fake_state.mkdir()
            env_patch = {
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "XDG_CONFIG_HOME": str(fake_cfg),
                "XDG_STATE_HOME": str(fake_state),
                "XDG_CACHE_HOME": str(root / "xdg-cache"),
            }
            with mock.patch.dict(os.environ, env_patch, clear=False):
                with mock.patch("xxn_lite_loop.doctor._TOOL_PROBE_CACHE", {}):
                    for tool in ("git", "uv", "gh", "glab"):
                        _default_tool_probe(tool)
            created = [str(p.relative_to(root)) for p in sorted(root.rglob("*")) if p.is_file()]
            self.assertEqual(created, [], f"Tool probe must not write into caller HOME/XDG dirs: {created}")


if __name__ == "__main__":
    unittest.main()
