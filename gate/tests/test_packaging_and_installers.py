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
