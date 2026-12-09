from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop.design_validate import check_no_host_call_table


class TestWheelAndInstallers(unittest.TestCase):
    def test_pyproject_version_is_3_0_0_and_wheel_contains_all_assets_and_exec_bit(self) -> None:
        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["project"]["version"], "3.0.0")

        uv_bin = shutil.which("uv")
        if uv_bin is None:
            self.skipTest("uv binary not on PATH")

        with tempfile.TemporaryDirectory() as out_dir:
            proc = subprocess.run(
                [uv_bin, "build", "--wheel", "--offline", "--out-dir", out_dir],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            whls = sorted(Path(out_dir).glob("xxn_lite_loop-3.0.0-*.whl"))
            self.assertEqual(len(whls), 1, whls)

            with zipfile.ZipFile(whls[0]) as zf:
                names = set(zf.namelist())
                for method in (
                    "common.md",
                    "intake.md",
                    "planning.md",
                    "delivery.md",
                    "fix.md",
                    "verification.md",
                    "release.md",
                    "retro.md",
                    "ruling.md",
                    "follow.md",
                ):
                    self.assertIn(f"xxn_lite_loop/methods/{method}", names)
                for tpl in ("bell.md", "brief.md", "design.md", "receipt.md", "ruling.md"):
                    self.assertIn(f"xxn_lite_loop/templates/{tpl}", names)
                self.assertIn("xxn_lite_loop/skills/loop-help/SKILL.md", names)
                self.assertIn("xxn_lite_loop/hooks/loop-guard.sh", names)
                self.assertIn("xxn_lite_loop/hooks/loop-guard.ps1", names)
                self.assertIn("xxn_lite_loop/schemas/status.v1.schema.json", names)

                if os.name != "nt":
                    sh_mode = (zf.getinfo("xxn_lite_loop/hooks/loop-guard.sh").external_attr >> 16) & 0o777
                    self.assertTrue(sh_mode & 0o100, f"loop-guard.sh missing exec bit: {oct(sh_mode)}")

                forbidden_prefixes = ("gate/", "tests/", "scripts/", "references/", "hooks/", "drill/")
                leaked = [n for n in names if n.startswith(forbidden_prefixes)]
                self.assertEqual(leaked, [], f"Non-package files leaked into wheel: {leaked}")

    def test_install_scripts_exist_and_avoid_system_python_or_node(self) -> None:
        sh_path = REPO_ROOT / "install.sh"
        ps_path = REPO_ROOT / "install.ps1"
        self.assertTrue(sh_path.is_file())
        self.assertTrue(ps_path.is_file())

        sh_text = sh_path.read_text(encoding="utf-8")
        ps_text = ps_path.read_text(encoding="utf-8")
        for text in (sh_text, ps_text):
            self.assertIn("uv tool install", text)
            self.assertIn("guard-command.mjs", text)
            self.assertIn("loop-help", text)
            self.assertNotIn("node ", text)
            self.assertNotIn("python3 ", text)

        self.assertNotIn("\r\n", sh_path.read_bytes().decode("utf-8"))

    @unittest.skipIf(os.name == "nt", "POSIX install.sh end-to-end test runs on macOS/Linux")
    def test_install_sh_dry_run_upgrade_cleanup_helper_skills_and_hook_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            fake_home.mkdir()
            claude_dir = fake_home / ".claude"
            claude_dir.mkdir()

            for root in (fake_home / ".agents" / "skills", claude_dir / "skills"):
                legacy_dir = root / "xxn-lite-loop"
                for sub in ("references", "scripts", "hooks"):
                    (legacy_dir / sub).mkdir(parents=True)
                    (legacy_dir / sub / "legacy.mjs").write_text("// old\n", encoding="utf-8")

            custom_how = fake_home / ".agents" / "skills" / "how"
            custom_how.mkdir(parents=True)
            (custom_how / "SKILL.md").write_text("CUSTOM_USER_HOW_SKILL\n", encoding="utf-8")

            (claude_dir / "settings.json").write_text(
                '{"hooks":{"PreToolUse":[{"command":"node ~/.agents/skills/xxn-lite-loop/hooks/guard-command.mjs"}]}}\n',
                encoding="utf-8",
            )

            env = {
                **os.environ,
                "HOME": str(fake_home),
                "XXN_LOOP_HOME": str(fake_home / ".xxn-loop"),
            }

            dry = subprocess.run(
                ["bash", str(REPO_ROOT / "install.sh"), "--skip-tool-install", "--with-helper-skills", "--dry-run"],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertIn("[dry-run]", dry.stdout)
            self.assertIn("guard-command.mjs", dry.stderr)
            self.assertTrue((fake_home / ".agents" / "skills" / "xxn-lite-loop" / "scripts").is_dir())

            real = subprocess.run(
                ["bash", str(REPO_ROOT / "install.sh"), "--skip-tool-install", "--with-helper-skills"],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(real.returncode, 0, real.stderr)
            self.assertIn("guard-command.mjs", real.stderr)

            for root in (fake_home / ".agents" / "skills", claude_dir / "skills"):
                self.assertTrue((root / "xxn-lite-loop" / "SKILL.md").is_file())
                self.assertTrue((root / "loop-help" / "SKILL.md").is_file())
                self.assertTrue((root / "architect" / "SKILL.md").is_file())
                for sub in ("references", "scripts", "hooks"):
                    self.assertFalse((root / "xxn-lite-loop" / sub).exists(), f"Legacy {sub} not cleaned in {root}")

            self.assertEqual((custom_how / "SKILL.md").read_text(encoding="utf-8"), "CUSTOM_USER_HOW_SKILL\n")
            self.assertTrue((REPO_ROOT / "hooks" / "guard-command.mjs").is_file())
            self.assertTrue((REPO_ROOT / "scripts" / "loopctl.mjs").is_file())
            self.assertTrue((REPO_ROOT / "references" / "lifecycle.md").is_file())

    @unittest.skipIf(os.name == "nt", "POSIX install.sh safety regressions run on macOS/Linux")
    def test_install_sh_guards_other_git_checkouts_missing_flag_values_custom_loop_help_and_all_hook_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            other_skills_root = root / "other-skills"
            other_checkout = other_skills_root / "xxn-lite-loop"
            (other_checkout / ".git").mkdir(parents=True)
            (other_checkout / "scripts").mkdir(parents=True)
            preserved = other_checkout / "scripts" / "preserved.mjs"
            preserved.write_text("// must survive\n", encoding="utf-8")

            custom_help_dir = other_skills_root / "loop-help"
            custom_help_dir.mkdir(parents=True)
            custom_note = custom_help_dir / "custom-user-note.md"
            custom_note.write_text("KEEP_ME\n", encoding="utf-8")

            gemini_hooks = fake_home / ".gemini" / "config" / "hooks.json"
            gemini_hooks.parent.mkdir(parents=True)
            gemini_hooks.write_text('{"cmd":"guard-command.mjs"}\n', encoding="utf-8")
            t3_hooks = fake_home / ".t3" / "userdata" / "providers" / "antigravity" / ".hidden-inst" / "config" / "hooks.json"
            t3_hooks.parent.mkdir(parents=True)
            t3_hooks.write_text('{"cmd":"guard-command.mjs"}\n', encoding="utf-8")
            agy_base = t3_hooks.parents[2]
            linked_base = root / "linked-antigravity"
            agy_base.rename(linked_base)
            agy_base.symlink_to(linked_base, target_is_directory=True)
            linked_inst = root / "linked-inst"
            linked_config = linked_inst / "config"
            linked_config.mkdir(parents=True)
            (linked_config / "hooks.json").write_text('{"cmd":"guard-command.mjs"}\n', encoding="utf-8")
            (agy_base / "symlink-inst").symlink_to(linked_inst, target_is_directory=True)

            fake_bin = root / "fake-bin"
            fake_bin.mkdir()
            uv_marker = root / "uv-called"
            fake_uv = fake_bin / "uv"
            fake_uv.write_text(f"#!/usr/bin/env bash\ntouch {str(uv_marker)!r}\nexit 0\n", encoding="utf-8")
            fake_uv.chmod(0o755)

            env = {
                **os.environ,
                "HOME": str(fake_home),
                "XXN_LOOP_HOME": str(fake_home / ".xxn-loop"),
                "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
            }

            bad_flag = subprocess.run(
                ["bash", str(REPO_ROOT / "install.sh"), "--target", "--dry-run"],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(bad_flag.returncode, 2)
            self.assertFalse(uv_marker.exists(), "Missing --target value must fail before invoking uv")

            res = subprocess.run(
                ["bash", str(REPO_ROOT / "install.sh"), "--skip-tool-install", "--target", str(other_skills_root)],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue(preserved.is_file(), "Other git checkout v2 file must NOT be deleted")
            self.assertTrue(custom_note.is_file(), "Custom user file inside loop-help must survive upgrade")
            self.assertTrue((custom_help_dir / "SKILL.md").is_file())
            self.assertIn(str(gemini_hooks), res.stderr)
            self.assertIn(str(t3_hooks), res.stderr)
            self.assertIn(str(agy_base / "symlink-inst" / "config" / "hooks.json"), res.stderr)

    @unittest.skipUnless(os.name == "nt", "Windows install.ps1 end-to-end test runs on Windows")
    def test_install_ps1_dry_run_upgrade_cleanup_helper_skills_and_hook_warning(self) -> None:
        shell_exe = shutil.which("pwsh") or shutil.which("powershell")
        if shell_exe is None:
            self.skipTest("PowerShell not available")

        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            fake_home.mkdir()
            claude_dir = fake_home / ".claude"
            claude_dir.mkdir()

            for root in (fake_home / ".agents" / "skills", claude_dir / "skills"):
                legacy_dir = root / "xxn-lite-loop"
                for sub in ("references", "scripts", "hooks"):
                    (legacy_dir / sub).mkdir(parents=True)
                    (legacy_dir / sub / "legacy.mjs").write_text("// old\n", encoding="utf-8")

            custom_how = fake_home / ".agents" / "skills" / "how"
            custom_how.mkdir(parents=True)
            (custom_how / "SKILL.md").write_text("CUSTOM_USER_HOW_SKILL\n", encoding="utf-8")

            (claude_dir / "settings.json").write_text(
                '{"hooks":{"PreToolUse":[{"command":"node ~/.agents/skills/xxn-lite-loop/hooks/guard-command.mjs"}]}}\n',
                encoding="utf-8",
            )

            env = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "XXN_LOOP_HOME": str(fake_home / ".xxn-loop"),
            }

            dry = subprocess.run(
                [
                    shell_exe,
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(REPO_ROOT / "install.ps1"),
                    "-SkipToolInstall",
                    "-WithHelperSkills",
                    "-DryRun",
                ],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertIn("[dry-run]", dry.stdout)
            self.assertIn("guard-command.mjs", dry.stderr)
            self.assertTrue((fake_home / ".agents" / "skills" / "xxn-lite-loop" / "scripts").is_dir())

            real = subprocess.run(
                [
                    shell_exe,
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(REPO_ROOT / "install.ps1"),
                    "-SkipToolInstall",
                    "-WithHelperSkills",
                ],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(real.returncode, 0, real.stderr)
            self.assertIn("guard-command.mjs", real.stderr)

            for root in (fake_home / ".agents" / "skills", claude_dir / "skills"):
                self.assertTrue((root / "xxn-lite-loop" / "SKILL.md").is_file())
                self.assertTrue((root / "loop-help" / "SKILL.md").is_file())
                self.assertTrue((root / "architect" / "SKILL.md").is_file())
                for sub in ("references", "scripts", "hooks"):
                    self.assertFalse((root / "xxn-lite-loop" / sub).exists(), f"Legacy {sub} not cleaned in {root}")

            self.assertEqual((custom_how / "SKILL.md").read_text(encoding="utf-8"), "CUSTOM_USER_HOW_SKILL\n")
            self.assertTrue((REPO_ROOT / "hooks" / "guard-command.mjs").is_file())
            self.assertTrue((REPO_ROOT / "scripts" / "loopctl.mjs").is_file())
            self.assertTrue((REPO_ROOT / "references" / "lifecycle.md").is_file())

            other_skills_root = Path(tmp) / "other-skills"
            other_checkout = other_skills_root / "xxn-lite-loop"
            (other_checkout / ".git").mkdir(parents=True)
            (other_checkout / "scripts").mkdir(parents=True)
            preserved = other_checkout / "scripts" / "preserved.mjs"
            preserved.write_text("// must survive\n", encoding="utf-8")

            custom_help_dir = other_skills_root / "loop-help"
            custom_help_dir.mkdir(parents=True)
            custom_note = custom_help_dir / "custom-user-note.md"
            custom_note.write_text("KEEP_ME\n", encoding="utf-8")

            t3_hidden = fake_home / ".t3" / "userdata" / "providers" / "antigravity" / ".hidden-inst" / "config" / "hooks.json"
            t3_hidden.parent.mkdir(parents=True)
            t3_hidden.write_text('{"cmd":"guard-command.mjs"}\n', encoding="utf-8")
            subprocess.run(["attrib", "+H", str(t3_hidden.parents[1])], check=True, capture_output=True)

            fake_bin = Path(tmp) / "fake-bin"
            fake_bin.mkdir()
            marker = Path(tmp) / "uv-called"
            (fake_bin / "uv.cmd").write_text('@echo called>"%UV_PROBE_MARKER%"\n', encoding="ascii")
            env["UV_PROBE_MARKER"] = str(marker)
            env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
            install_cmd = [shell_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(REPO_ROOT / "install.ps1")]
            for flags in (
                ["-Target", ""], ["-Target", "-DryRun"], ["-Target"],
                ["-Wheel", ""], ["-Wheel", "-DryRun"], ["-Wheel"], ["-UnknownFlag"],
            ):
                with self.subTest(flags=flags):
                    bad = subprocess.run(
                        [*install_cmd, *flags], cwd=REPO_ROOT, env=env,
                        capture_output=True, text=True, encoding="utf-8",
                    )
                    self.assertEqual(bad.returncode, 2, bad.stderr)
                    self.assertFalse(marker.exists())

            safe_run = subprocess.run(
                [
                    *install_cmd,
                    "-SkipToolInstall",
                    "-Target",
                    str(other_skills_root),
                ],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(safe_run.returncode, 0, safe_run.stderr)
            self.assertTrue(preserved.is_file())
            self.assertTrue(custom_note.is_file())
            self.assertTrue((custom_help_dir / "SKILL.md").is_file())
            warning_marker = "(guard-command.mjs): "
            warned_paths = [
                Path(line.split(warning_marker, 1)[1]).resolve()
                for line in safe_run.stderr.splitlines()
                if warning_marker in line
            ]
            self.assertIn(t3_hidden.resolve(), warned_paths, safe_run.stderr)

            with_wheel = subprocess.run(
                [*install_cmd, "-tArGeT", str(other_skills_root), "-wHeEl", "demo.whl"],
                cwd=REPO_ROOT, env=env, capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(with_wheel.returncode, 0, with_wheel.stderr)
            self.assertTrue(marker.is_file())

    def test_formal_docs_zero_v2_residue_and_ci_wheel_cleanroom_wired(self) -> None:
        formal_docs = (
            "SKILL.md",
            "README.md",
            "docs/try-it.md",
            "docs/status-json-schema.md",
            "docs/forge-adapters.md",
            "AGENTS.md",
            "CONTRIBUTING.md",
            ".github/ISSUE_TEMPLATE/bug-report.yml",
            ".github/ISSUE_TEMPLATE/mechanism-proposal.yml",
            ".gitlab/issue_templates/mechanism-proposal.md",
        )
        legacy_re = re.compile(r"loopctl\.mjs|forge\.mjs|~/.config/dev-loop|\bL[123]\b|drill/")
        for rel in formal_docs:
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertEqual(check_no_host_call_table(text), [], f"{rel} failed check_no_host_call_table")
            m = legacy_re.search(text)
            self.assertIsNone(m, f"{rel} contains legacy v2/drill token: {m.group(0) if m else ''!r}")

        ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("wheel-cleanroom:", ci_text)
        self.assertIn("Wheel Cleanroom Cold Install (${{ matrix.os }})", ci_text)
        self.assertIn("UV_PYTHON_PREFERENCE", ci_text)
        self.assertIn("blocked-python", ci_text)
        self.assertIn("install.sh", ci_text)
        self.assertIn("install.ps1", ci_text)


if __name__ == "__main__":
    unittest.main()
