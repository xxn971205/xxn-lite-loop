from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import __version__ as PKG_VERSION
from xxn_lite_loop.design_validate import check_no_host_call_table


class TestWheelAndInstallers(unittest.TestCase):
    def test_desktop_leaks_under_archive_prefixes(self) -> None:
        from gate.probes.desktop_isolation import check_members

        check_members(["xxn_lite_loop/desktop.py", "xxn_lite_loop/schemas/desktop.v1.schema.json"])
        for member in ("desktop/package.json", "xxn_lite_loop-4.2.0/desktop/vendor/LICENSE",
                       "xxn_lite_loop/assets/runtime.js"):
            with self.subTest(member=member), self.assertRaisesRegex(ValueError, re.escape(member)):
                check_members([member])

    def test_desktop_excluded_from_both_python_targets(self) -> None:
        project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(project["project"]["dependencies"], [])
        for target in ("wheel", "sdist"):
            with self.subTest(target=target):
                config = project["tool"]["hatch"]["build"]["targets"].get(target, {})
                self.assertIn("/desktop", config.get("exclude", []))

    def test_pyproject_version_is_4_2_0_and_wheel_contains_all_assets_and_exec_bit(self) -> None:
        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["project"]["version"], "4.2.0")
        self.assertEqual(PKG_VERSION, pyproject["project"]["version"])
        self.assertEqual(pyproject["project"]["scripts"]["loop-install"], "xxn_lite_loop.installer:main")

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
            whls = sorted(Path(out_dir).glob("xxn_lite_loop-4.2.0-*.whl"))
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
                    "patrol.md",
                    "scheduler.md",
                    "partner.md",
                ):
                    self.assertIn(f"xxn_lite_loop/methods/{method}", names)
                for tpl in (
                    "bell.md",
                    "brief.md",
                    "confirm.md",
                    "design.md",
                    "plan.md",
                    "receipt.md",
                    "retro.json",
                    "ruling.md",
                ):
                    self.assertIn(f"xxn_lite_loop/templates/{tpl}", names)
                self.assertIn("xxn_lite_loop/skills/xxn-lite-loop-help/SKILL.md", names)
                self.assertIn("xxn_lite_loop/skills/xxn-lite-loop-retro/SKILL.md", names)
                self.assertNotIn("xxn_lite_loop/skills/loop-help/SKILL.md", names)
                self.assertIn("xxn_lite_loop/hooks/loop-guard.sh", names)
                self.assertIn("xxn_lite_loop/hooks/loop-guard.ps1", names)
                self.assertIn("xxn_lite_loop/schemas/status.v1.schema.json", names)
                self.assertIn("xxn_lite_loop/assets/SKILL.md", names)
                self.assertIn("xxn_lite_loop/assets/README.md", names)
                self.assertIn("xxn_lite_loop/assets/CHANGELOG.md", names)

                if os.name != "nt":
                    sh_mode = (zf.getinfo("xxn_lite_loop/hooks/loop-guard.sh").external_attr >> 16) & 0o777
                    self.assertTrue(sh_mode & 0o100, f"loop-guard.sh missing exec bit: {oct(sh_mode)}")

                forbidden_prefixes = ("desktop/", "gate/", "tests/", "scripts/", "references/", "hooks/", "drill/")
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
            self.assertIn("xxn-lite-loop-help", text)
            self.assertIn("xxn-lite-loop-retro", text)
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
            for name in ("loop-guard.sh", "loop-guard.ps1"):
                self.assertEqual((fake_home / ".xxn-loop" / "hooks" / name).read_bytes(),
                                 (REPO_ROOT / "src/xxn_lite_loop/hooks" / name).read_bytes())
            self.assertIn("下一步：在任意仓库目录运行 loop help 查看当前状态与推荐动作", real.stdout)
            self.assertIn("体检：loop doctor --format text", real.stdout)

            for root in (fake_home / ".agents" / "skills", claude_dir / "skills"):
                self.assertTrue((root / "xxn-lite-loop" / "SKILL.md").is_file())
                self.assertTrue((root / "xxn-lite-loop-help" / "SKILL.md").is_file())
                self.assertTrue((root / "xxn-lite-loop-retro" / "SKILL.md").is_file())
                self.assertTrue((root / "architect" / "SKILL.md").is_file())
                for sub in ("references", "scripts", "hooks"):
                    self.assertFalse((root / "xxn-lite-loop" / sub).exists(), f"Legacy {sub} not cleaned in {root}")

            self.assertEqual((custom_how / "SKILL.md").read_text(encoding="utf-8"), "CUSTOM_USER_HOW_SKILL\n")
            self.assertTrue((REPO_ROOT / "pyproject.toml").is_file())

    @unittest.skipIf(os.name == "nt", "POSIX install.sh safety regressions run on macOS/Linux")
    def test_install_sh_guards_other_git_checkouts_missing_flag_values_custom_help_and_all_hook_paths(self) -> None:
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

            custom_help_dir = other_skills_root / "xxn-lite-loop-help"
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
            self.assertTrue(custom_note.is_file(), "Custom user file inside xxn-lite-loop-help must survive upgrade")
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
            self.assertIn("下一步：在任意仓库目录运行 loop help 查看当前状态与推荐动作", real.stdout)
            self.assertIn("体检：loop doctor --format text", real.stdout)

            for root in (fake_home / ".agents" / "skills", claude_dir / "skills"):
                self.assertTrue((root / "xxn-lite-loop" / "SKILL.md").is_file())
                self.assertTrue((root / "xxn-lite-loop-help" / "SKILL.md").is_file())
                self.assertTrue((root / "xxn-lite-loop-retro" / "SKILL.md").is_file())
                self.assertTrue((root / "architect" / "SKILL.md").is_file())
                for sub in ("references", "scripts", "hooks"):
                    self.assertFalse((root / "xxn-lite-loop" / sub).exists(), f"Legacy {sub} not cleaned in {root}")

            self.assertEqual((custom_how / "SKILL.md").read_text(encoding="utf-8"), "CUSTOM_USER_HOW_SKILL\n")
            self.assertTrue((REPO_ROOT / "pyproject.toml").is_file())

            other_skills_root = Path(tmp) / "other-skills"
            other_checkout = other_skills_root / "xxn-lite-loop"
            (other_checkout / ".git").mkdir(parents=True)
            (other_checkout / "scripts").mkdir(parents=True)
            preserved = other_checkout / "scripts" / "preserved.mjs"
            preserved.write_text("// must survive\n", encoding="utf-8")

            custom_help_dir = other_skills_root / "xxn-lite-loop-help"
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
        self.assertIn("Wheel Cleanroom Cold Install (ubuntu-latest)", ci_text)
        self.assertIn("Wheel Cleanroom Cold Install (windows-latest)", ci_text)
        self.assertIn("Stage cleanroom bundle outside source tree (POSIX)", ci_text)
        self.assertIn("UV_PYTHON_PREFERENCE", ci_text)
        self.assertIn("blocked-python", ci_text)
        self.assertIn("install.sh", ci_text)
        self.assertIn("install.ps1", ci_text)
        self.assertIn("loop-install --version", ci_text)
        self.assertIn("loop-install --changelog --offline --json", ci_text)
        self.assertIn("loop-install --check --json", ci_text)
        self.assertIn("loop-install --upgrade --dry-run", ci_text)
        self.assertIn("XXN_LOOP_NO_UPDATE_CHECK", ci_text)

    def test_legacy_loop_help_fixture_sha256_matches_installers(self) -> None:
        fixture = REPO_ROOT / "gate" / "tests" / "fixtures" / "legacy_loop_help_v3_0_0_SKILL.md"
        self.assertTrue(fixture.is_file(), f"Missing fixture: {fixture}")
        expected_sha = hashlib.sha256(fixture.read_bytes().replace(b"\r", b"")).hexdigest()

        sh_text = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
        ps_text = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")
        m_sh = re.search(r'LEGACY_LOOP_HELP_SHA256="([0-9a-f]{64})"', sh_text)
        m_ps = re.search(r'\$LegacyLoopHelpSha256\s*=\s*"([0-9a-f]{64})"', ps_text)
        self.assertIsNotNone(m_sh, "install.sh missing LEGACY_LOOP_HELP_SHA256 constant")
        self.assertIsNotNone(m_ps, "install.ps1 missing $LegacyLoopHelpSha256 constant")
        assert m_sh is not None and m_ps is not None
        self.assertEqual(m_sh.group(1), expected_sha)
        self.assertEqual(m_ps.group(1), expected_sha)

    def test_legacy_loop_help_name_only_appears_in_allowlisted_files(self) -> None:
        allowlist = {
            "src/xxn_lite_loop/skills_catalog.py",
            "install.sh",
            "install.ps1",
            ".github/workflows/ci.yml",
            "gate/tests/fixtures/legacy_loop_help_v3_0_0_SKILL.md",
            "gate/tests/test_packaging_and_installers.py",
            "gate/tests/test_installer_and_update_check.py",
            "gate/tests/test_skills_catalog_and_methods.py",
            "gate/tests/test_loop_help.py",
        }
        proc = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode == 0:
            rel_paths = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        else:
            skip_dirs = {".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", "dist", "build"}
            rel_paths = [
                p.relative_to(REPO_ROOT).as_posix()
                for p in REPO_ROOT.rglob("*")
                if p.is_file() and not (skip_dirs & set(p.relative_to(REPO_ROOT).parts))
            ]

        pat = re.compile(r"(?<![A-Za-z0-9-])loop-help\b")
        unexpected: list[str] = []
        for rel in rel_paths:
            if rel in allowlist:
                continue
            fpath = REPO_ROOT / rel
            if not fpath.is_file():
                continue
            try:
                text = fpath.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            if pat.search(text):
                unexpected.append(rel)
        self.assertEqual(unexpected, [], f"Standalone legacy 'loop-help' leaked outside allowlist: {unexpected}")

    @unittest.skipIf(os.name == "nt", "POSIX install.sh legacy migration test runs on macOS/Linux")
    def test_install_sh_legacy_loop_help_migration_safety(self) -> None:
        fixture_bytes = (REPO_ROOT / "gate" / "tests" / "fixtures" / "legacy_loop_help_v3_0_0_SKILL.md").read_bytes()
        crlf_bytes = fixture_bytes.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            (fake_home / ".claude").mkdir(parents=True)
            agents_legacy = fake_home / ".agents" / "skills" / "loop-help"
            claude_legacy = fake_home / ".claude" / "skills" / "loop-help"
            agents_legacy.mkdir(parents=True)
            claude_legacy.mkdir(parents=True)
            (agents_legacy / "SKILL.md").write_bytes(fixture_bytes)
            (claude_legacy / "SKILL.md").write_bytes(crlf_bytes)

            env = {
                **os.environ,
                "HOME": str(fake_home),
                "XXN_LOOP_HOME": str(fake_home / ".xxn-loop"),
            }

            # 1. Dry-run reports planned cleanup and performs zero writes/deletes.
            dry = subprocess.run(
                ["bash", str(REPO_ROOT / "install.sh"), "--skip-tool-install", "--dry-run"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertIn("[dry-run] 将清理旧名托管技能目录", dry.stdout)
            self.assertTrue((agents_legacy / "SKILL.md").is_file())
            self.assertTrue((claude_legacy / "SKILL.md").is_file())
            self.assertFalse((fake_home / ".agents" / "skills" / "xxn-lite-loop-help").exists())

            # 2. Real run cleans both LF and CRLF managed v3.0.0 dirs and installs xxn-lite-loop-help.
            real = subprocess.run(
                ["bash", str(REPO_ROOT / "install.sh"), "--skip-tool-install"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(real.returncode, 0, real.stderr)
            self.assertFalse(agents_legacy.exists())
            self.assertFalse(claude_legacy.exists())
            self.assertTrue((fake_home / ".agents" / "skills" / "xxn-lite-loop-help" / "SKILL.md").is_file())
            self.assertTrue((fake_home / ".claude" / "skills" / "xxn-lite-loop-help" / "SKILL.md").is_file())

            # 3. Non-managed cases must all be preserved with WARNING on stderr.
            cases: list[tuple[str, Path, Path]] = []
            t_extra = root / "target-extra"
            (t_extra / "loop-help").mkdir(parents=True)
            (t_extra / "loop-help" / "SKILL.md").write_bytes(fixture_bytes)
            extra_note = t_extra / "loop-help" / "note.md"
            extra_note.write_text("keep\n", encoding="utf-8")
            cases.append(("extra-file", t_extra, extra_note))

            t_dot = root / "target-dotfile"
            (t_dot / "loop-help").mkdir(parents=True)
            (t_dot / "loop-help" / "SKILL.md").write_bytes(fixture_bytes)
            dot_note = t_dot / "loop-help" / ".user-dot"
            dot_note.write_text("keep\n", encoding="utf-8")
            cases.append(("dotfile", t_dot, dot_note))

            t_sym = root / "target-symlink"
            t_sym.mkdir()
            sym_target = root / "external-help-dir"
            sym_target.mkdir()
            sym_target_skill = sym_target / "SKILL.md"
            sym_target_skill.write_bytes(fixture_bytes)
            (t_sym / "loop-help").symlink_to(sym_target, target_is_directory=True)
            cases.append(("symlink", t_sym, sym_target_skill))

            t_dangling = root / "target-dangling"
            t_dangling.mkdir()
            (t_dangling / "loop-help").symlink_to(root / "does-not-exist", target_is_directory=True)
            cases.append(("dangling-symlink", t_dangling, t_dangling / "loop-help"))

            t_sym_skill = root / "target-symlink-skill"
            (t_sym_skill / "loop-help").mkdir(parents=True)
            ext_skill = root / "ext-skill.md"
            ext_skill.write_bytes(fixture_bytes)
            (t_sym_skill / "loop-help" / "SKILL.md").symlink_to(ext_skill)
            cases.append(("symlink-skill-file", t_sym_skill, t_sym_skill / "loop-help" / "SKILL.md"))

            t_git = root / "target-git"
            (t_git / "loop-help" / ".git").mkdir(parents=True)
            git_skill = t_git / "loop-help" / "SKILL.md"
            git_skill.write_bytes(fixture_bytes)
            cases.append(("git-checkout", t_git, git_skill))

            t_mod = root / "target-modified"
            (t_mod / "loop-help").mkdir(parents=True)
            mod_skill = t_mod / "loop-help" / "SKILL.md"
            mod_skill.write_text("# user edited\n", encoding="utf-8")
            cases.append(("modified-skill", t_mod, mod_skill))

            # R1-F1: Non-UTF-8 trailing byte 0xFF under UTF-8 locale must NOT truncate & match managed hash.
            t_nonutf8 = root / "target-nonutf8"
            (t_nonutf8 / "loop-help").mkdir(parents=True)
            nonutf8_skill = t_nonutf8 / "loop-help" / "SKILL.md"
            nonutf8_skill.write_bytes(fixture_bytes + b"\xff")
            cases.append(("non-utf8-tail", t_nonutf8, nonutf8_skill))

            # R1-F4: Personal override directory `<XXN_LOOP_HOME>/skills/loop-help` must NEVER be deleted.
            personal_skills_root = fake_home / ".xxn-loop" / "skills"
            (personal_skills_root / "loop-help").mkdir(parents=True)
            personal_override_skill = personal_skills_root / "loop-help" / "SKILL.md"
            personal_override_skill.write_bytes(fixture_bytes)
            cases.append(("personal-override", personal_skills_root, personal_override_skill))

            env_utf8 = {**env, "LC_ALL": "en_US.UTF-8"}
            for label, target_dir, must_survive in cases:
                with self.subTest(case=label):
                    res = subprocess.run(
                        ["bash", str(REPO_ROOT / "install.sh"), "--skip-tool-install", "--target", str(target_dir)],
                        cwd=str(REPO_ROOT), env=env_utf8, capture_output=True, text=True, encoding="utf-8", check=False,
                    )
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertIn("WARNING:", res.stderr, f"{label} missing WARNING")
                    self.assertTrue((target_dir / "xxn-lite-loop-help" / "SKILL.md").is_file())
                    self.assertTrue(
                        must_survive.exists() or must_survive.is_symlink(),
                        f"{label} must preserve {must_survive}",
                    )
                    self.assertTrue(
                        (target_dir / "loop-help").exists() or (target_dir / "loop-help").is_symlink(),
                        f"{label} must preserve legacy loop-help entry",
                    )

            # R1-F3: Symlink on new xxn-lite-loop-help dir or SKILL.md must NEVER overwrite legacy user content.
            for link_kind in ("dir-link", "file-link"):
                with self.subTest(case=f"new-skill-{link_kind}"):
                    t_link = root / f"target-new-{link_kind}"
                    (t_link / "loop-help").mkdir(parents=True)
                    user_legacy_skill = t_link / "loop-help" / "SKILL.md"
                    user_legacy_skill.write_text("# USER_CUSTOM_CONTENT\n", encoding="utf-8")
                    if link_kind == "dir-link":
                        (t_link / "xxn-lite-loop-help").symlink_to(t_link / "loop-help", target_is_directory=True)
                    else:
                        (t_link / "xxn-lite-loop-help").mkdir(parents=True)
                        (t_link / "xxn-lite-loop-help" / "SKILL.md").symlink_to(user_legacy_skill)
                    res_lk = subprocess.run(
                        ["bash", str(REPO_ROOT / "install.sh"), "--skip-tool-install", "--target", str(t_link)],
                        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
                    )
                    self.assertEqual(res_lk.returncode, 0, res_lk.stderr)
                    self.assertIn("WARNING:", res_lk.stderr)
                    self.assertEqual(user_legacy_skill.read_text(encoding="utf-8"), "# USER_CUSTOM_CONTENT\n")

            # R2-F1: Hardlink on xxn-lite-loop-help/SKILL.md -> modified loop-help/SKILL.md must NOT overwrite legacy content.
            t_hlink = root / "target-hardlink"
            (t_hlink / "loop-help").mkdir(parents=True)
            (t_hlink / "xxn-lite-loop-help").mkdir(parents=True)
            hl_user = t_hlink / "loop-help" / "SKILL.md"
            hl_user.write_text("# USER_HARDLINK_CONTENT\n", encoding="utf-8")
            os.link(hl_user, t_hlink / "xxn-lite-loop-help" / "SKILL.md")
            res_hl = subprocess.run(
                ["bash", str(REPO_ROOT / "install.sh"), "--skip-tool-install", "--target", str(t_hlink)],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(res_hl.returncode, 0, res_hl.stderr)
            self.assertEqual(hl_user.read_text(encoding="utf-8"), "# USER_HARDLINK_CONTENT\n")
            self.assertIn("name: xxn-lite-loop-help", (t_hlink / "xxn-lite-loop-help" / "SKILL.md").read_text(encoding="utf-8"))

            # R2-F2: Tilde XXN_LOOP_HOME='~/custom-loop' and symlinked ~/.agents/skills -> personal skills must preserve override.
            tilde_home = root / "home-tilde"
            tilde_personal = tilde_home / "custom-loop" / "skills"
            (tilde_personal / "loop-help").mkdir(parents=True)
            tilde_override = tilde_personal / "loop-help" / "SKILL.md"
            tilde_override.write_bytes(fixture_bytes)
            env_tilde = {**env, "HOME": str(tilde_home), "XXN_LOOP_HOME": "~/custom-loop"}
            res_tilde = subprocess.run(
                ["bash", str(REPO_ROOT / "install.sh"), "--skip-tool-install", "--target", str(tilde_personal)],
                cwd=str(REPO_ROOT), env=env_tilde, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(res_tilde.returncode, 0, res_tilde.stderr)
            self.assertIn("WARNING:", res_tilde.stderr)
            self.assertTrue(tilde_override.is_file())

            sym_home = root / "home-symroot"
            sym_personal = sym_home / ".xxn-loop" / "skills"
            (sym_personal / "loop-help").mkdir(parents=True)
            sym_override = sym_personal / "loop-help" / "SKILL.md"
            sym_override.write_bytes(fixture_bytes)
            (sym_home / ".agents").mkdir(parents=True)
            (sym_home / ".agents" / "skills").symlink_to(sym_personal, target_is_directory=True)
            env_sym = {**env, "HOME": str(sym_home), "XXN_LOOP_HOME": str(sym_home / ".xxn-loop")}
            res_symroot = subprocess.run(
                ["bash", str(REPO_ROOT / "install.sh"), "--skip-tool-install"],
                cwd=str(REPO_ROOT), env=env_sym, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(res_symroot.returncode, 0, res_symroot.stderr)
            self.assertIn("WARNING:", res_symroot.stderr)
            self.assertTrue(sym_override.is_file())

            # R2-F3: When xxn-lite-loop-help (or SKILL.md) symlinks to unmodified managed loop-help, skip cleanup so link stays intact.
            for link_kind in ("dir-link", "file-link"):
                with self.subTest(case=f"skip-cleanup-on-{link_kind}"):
                    t_skip = root / f"target-skip-{link_kind}"
                    (t_skip / "loop-help").mkdir(parents=True)
                    managed_legacy = t_skip / "loop-help" / "SKILL.md"
                    managed_legacy.write_bytes(fixture_bytes)
                    if link_kind == "dir-link":
                        (t_skip / "xxn-lite-loop-help").symlink_to(t_skip / "loop-help", target_is_directory=True)
                    else:
                        (t_skip / "xxn-lite-loop-help").mkdir(parents=True)
                        (t_skip / "xxn-lite-loop-help" / "SKILL.md").symlink_to(managed_legacy)
                    res_sk = subprocess.run(
                        ["bash", str(REPO_ROOT / "install.sh"), "--skip-tool-install", "--target", str(t_skip)],
                        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
                    )
                    self.assertEqual(res_sk.returncode, 0, res_sk.stderr)
                    self.assertIn("WARNING:", res_sk.stderr)
                    self.assertTrue(managed_legacy.is_file(), f"{link_kind}: managed legacy must NOT be deleted when new skill skipped")

            # R1-F5 & R2-F4: Unreadable file OR unwritable (0555) legacy dir in first root warns & continues to second root.
            if os.geteuid() != 0:
                home_unreadable = root / "home-unreadable"
                (home_unreadable / ".claude").mkdir(parents=True)
                u_agents_legacy = home_unreadable / ".agents" / "skills" / "loop-help"
                u_claude_legacy = home_unreadable / ".claude" / "skills" / "loop-help"
                u_agents_legacy.mkdir(parents=True)
                u_claude_legacy.mkdir(parents=True)
                u_locked = u_agents_legacy / "SKILL.md"
                u_locked.write_bytes(fixture_bytes)
                (u_claude_legacy / "SKILL.md").write_bytes(fixture_bytes)
                u_locked.chmod(0o000)
                try:
                    env_u = {**env, "HOME": str(home_unreadable), "XXN_LOOP_HOME": str(home_unreadable / ".xxn-loop")}
                    res_u = subprocess.run(
                        ["bash", str(REPO_ROOT / "install.sh"), "--skip-tool-install"],
                        cwd=str(REPO_ROOT), env=env_u, capture_output=True, text=True, encoding="utf-8", check=False,
                    )
                    self.assertEqual(res_u.returncode, 0, res_u.stderr)
                    self.assertIn("WARNING:", res_u.stderr)
                    self.assertTrue(u_locked.exists())
                    self.assertTrue((home_unreadable / ".claude" / "skills" / "xxn-lite-loop-help" / "SKILL.md").is_file())
                    self.assertFalse(u_claude_legacy.exists())
                finally:
                    u_locked.chmod(0o644)

                # R2-F4: 0555 read-only legacy dir matches hash, fails rm -rf, warns and still completes second root.
                home_ro = root / "home-ro-cleanup"
                (home_ro / ".claude").mkdir(parents=True)
                ro_agents_legacy = home_ro / ".agents" / "skills" / "loop-help"
                ro_claude_legacy = home_ro / ".claude" / "skills" / "loop-help"
                ro_agents_legacy.mkdir(parents=True)
                ro_claude_legacy.mkdir(parents=True)
                (ro_agents_legacy / "SKILL.md").write_bytes(fixture_bytes)
                (ro_claude_legacy / "SKILL.md").write_bytes(fixture_bytes)
                ro_agents_legacy.chmod(0o555)
                try:
                    env_ro = {**env, "HOME": str(home_ro), "XXN_LOOP_HOME": str(home_ro / ".xxn-loop")}
                    res_ro = subprocess.run(
                        ["bash", str(REPO_ROOT / "install.sh"), "--skip-tool-install"],
                        cwd=str(REPO_ROOT), env=env_ro, capture_output=True, text=True, encoding="utf-8", check=False,
                    )
                    self.assertEqual(res_ro.returncode, 0, res_ro.stderr)
                    self.assertIn("WARNING:", res_ro.stderr)
                    self.assertTrue((home_ro / ".claude" / "skills" / "xxn-lite-loop-help" / "SKILL.md").is_file())
                    self.assertFalse(ro_claude_legacy.exists())
                finally:
                    ro_agents_legacy.chmod(0o755)

            # 4. Fail-safe when no SHA-256 CLI tool exists on PATH: preserve managed dir with WARNING.
            t_nohash = root / "target-nohash"
            (t_nohash / "loop-help").mkdir(parents=True)
            (t_nohash / "loop-help" / "SKILL.md").write_bytes(fixture_bytes)
            min_bin = root / "min-bin"
            min_bin.mkdir()
            for tool in ("bash", "mkdir", "cp", "rm", "mv", "mktemp", "chmod", "basename", "dirname", "grep", "tr"):
                found = shutil.which(tool)
                if found:
                    (min_bin / tool).symlink_to(found)
            env_nohash = {**env, "PATH": str(min_bin)}
            res_nh = subprocess.run(
                [str(min_bin / "bash"), str(REPO_ROOT / "install.sh"), "--skip-tool-install", "--target", str(t_nohash)],
                cwd=str(REPO_ROOT), env=env_nohash, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(res_nh.returncode, 0, res_nh.stderr)
            self.assertIn("WARNING:", res_nh.stderr)
            self.assertTrue((t_nohash / "loop-help" / "SKILL.md").is_file())

            # R1-F1b: Failing `tr` that emits managed bytes then exits 1 must still NOT delete legacy dir.
            t_badtr = root / "target-badtr"
            (t_badtr / "loop-help").mkdir(parents=True)
            (t_badtr / "loop-help" / "SKILL.md").write_bytes(fixture_bytes + b"extra")
            badtr_bin = root / "badtr-bin"
            badtr_bin.mkdir()
            fake_tr = badtr_bin / "tr"
            fake_tr.write_text(
                f"#!/usr/bin/env bash\ncat {str(REPO_ROOT / 'gate/tests/fixtures/legacy_loop_help_v3_0_0_SKILL.md')!r}\nexit 1\n",
                encoding="utf-8",
            )
            fake_tr.chmod(0o755)
            env_badtr = {**env, "PATH": f"{badtr_bin}:{os.environ.get('PATH', '')}"}
            res_bt = subprocess.run(
                ["bash", str(REPO_ROOT / "install.sh"), "--skip-tool-install", "--target", str(t_badtr)],
                cwd=str(REPO_ROOT), env=env_badtr, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(res_bt.returncode, 0, res_bt.stderr)
            self.assertIn("WARNING:", res_bt.stderr)
            self.assertTrue((t_badtr / "loop-help" / "SKILL.md").is_file())

    @unittest.skipIf(os.name == "nt", "Requires POSIX file modes and rename of open files")
    def test_install_ps1_atomically_replaces_read_only_hardlinked_help_skill(self) -> None:
        shell_exe = shutil.which("pwsh")
        if shell_exe is None:
            self.skipTest("PowerShell not available")

        old_content = b"# user edited legacy skill\n"
        bundled_skill = SRC_DIR / "xxn_lite_loop" / "skills" / "xxn-lite-loop-help" / "SKILL.md"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_skill = root / "loop-help" / "SKILL.md"
            new_skill = root / "xxn-lite-loop-help" / "SKILL.md"
            old_skill.parent.mkdir()
            new_skill.parent.mkdir()
            old_skill.write_bytes(old_content)
            os.link(old_skill, new_skill)
            old_skill.chmod(0o444)
            stop_reading = Event()
            env = {**os.environ, "USERPROFILE": tmp, "XXN_LOOP_HOME": str(root / ".xxn-loop")}

            def read_during_install() -> tuple[int, int]:
                reads = missing = 0
                while not stop_reading.is_set():
                    try:
                        new_skill.read_bytes()
                    except FileNotFoundError:
                        missing += 1
                    reads += 1
                return reads, missing

            with ThreadPoolExecutor(max_workers=1) as executor:
                reader = executor.submit(read_during_install)
                try:
                    result = subprocess.run(
                        [
                            shell_exe, "-NoProfile", "-File", str(REPO_ROOT / "install.ps1"),
                            "-SkipToolInstall", "-Target", str(root),
                        ],
                        cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30,
                    )
                finally:
                    stop_reading.set()
                reads, missing = reader.result()

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertGreater(reads, 0)
            for name in ("loop-guard.sh", "loop-guard.ps1"):
                self.assertEqual((root / ".xxn-loop" / "hooks" / name).read_bytes(),
                                 (REPO_ROOT / "src/xxn_lite_loop/hooks" / name).read_bytes())
            self.assertEqual(missing, 0, f"SKILL.md disappeared during {missing} of {reads} reads")
            self.assertEqual(old_skill.read_bytes(), old_content)
            self.assertEqual(old_skill.stat().st_mode & 0o777, 0o444)
            self.assertEqual(new_skill.read_bytes(), bundled_skill.read_bytes())
            self.assertFalse(old_skill.samefile(new_skill))

    @unittest.skipUnless(os.name == "nt", "Windows install.ps1 legacy migration test runs on Windows")
    def test_install_ps1_legacy_loop_help_migration_safety(self) -> None:
        shell_exe = shutil.which("pwsh") or shutil.which("powershell")
        if shell_exe is None:
            self.skipTest("PowerShell not available")

        fixture_bytes = (REPO_ROOT / "gate" / "tests" / "fixtures" / "legacy_loop_help_v3_0_0_SKILL.md").read_bytes()
        crlf_bytes = fixture_bytes.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        install_cmd = [shell_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(REPO_ROOT / "install.ps1")]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            (fake_home / ".claude").mkdir(parents=True)
            agents_legacy = fake_home / ".agents" / "skills" / "loop-help"
            claude_legacy = fake_home / ".claude" / "skills" / "loop-help"
            agents_legacy.mkdir(parents=True)
            claude_legacy.mkdir(parents=True)
            (agents_legacy / "SKILL.md").write_bytes(fixture_bytes)
            (claude_legacy / "SKILL.md").write_bytes(crlf_bytes)

            env = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "XXN_LOOP_HOME": str(fake_home / ".xxn-loop"),
            }

            dry = subprocess.run(
                [*install_cmd, "-SkipToolInstall", "-DryRun"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertIn("[dry-run] 将清理旧名托管技能目录", dry.stdout)
            self.assertTrue((agents_legacy / "SKILL.md").is_file())
            self.assertTrue((claude_legacy / "SKILL.md").is_file())

            real = subprocess.run(
                [*install_cmd, "-SkipToolInstall"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(real.returncode, 0, real.stderr)
            self.assertFalse(agents_legacy.exists())
            self.assertFalse(claude_legacy.exists())
            self.assertTrue((fake_home / ".agents" / "skills" / "xxn-lite-loop-help" / "SKILL.md").is_file())
            self.assertTrue((fake_home / ".claude" / "skills" / "xxn-lite-loop-help" / "SKILL.md").is_file())

            cases: list[tuple[str, Path, Path]] = []
            t_extra = root / "target-extra"
            (t_extra / "loop-help").mkdir(parents=True)
            (t_extra / "loop-help" / "SKILL.md").write_bytes(fixture_bytes)
            extra_note = t_extra / "loop-help" / "note.md"
            extra_note.write_text("keep\n", encoding="utf-8")
            cases.append(("extra-file", t_extra, extra_note))

            t_hidden = root / "target-hidden"
            (t_hidden / "loop-help").mkdir(parents=True)
            (t_hidden / "loop-help" / "SKILL.md").write_bytes(fixture_bytes)
            hidden_note = t_hidden / "loop-help" / ".user-hidden"
            hidden_note.write_text("keep\n", encoding="utf-8")
            subprocess.run(["attrib", "+H", str(hidden_note)], check=True, capture_output=True)
            cases.append(("hidden-file", t_hidden, hidden_note))

            t_junc = root / "target-junction"
            t_junc.mkdir()
            junc_target = root / "external-help-dir"
            junc_target.mkdir()
            junc_target_skill = junc_target / "SKILL.md"
            junc_target_skill.write_bytes(fixture_bytes)
            mk = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(t_junc / "loop-help"), str(junc_target)],
                capture_output=True, text=True, check=False,
            )
            if mk.returncode == 0:
                cases.append(("junction", t_junc, junc_target_skill))

            t_git = root / "target-git"
            (t_git / "loop-help" / ".git").mkdir(parents=True)
            git_skill = t_git / "loop-help" / "SKILL.md"
            git_skill.write_bytes(fixture_bytes)
            cases.append(("git-checkout", t_git, git_skill))

            t_mod = root / "target-modified"
            (t_mod / "loop-help").mkdir(parents=True)
            mod_skill = t_mod / "loop-help" / "SKILL.md"
            mod_skill.write_text("# user edited\n", encoding="utf-8")
            cases.append(("modified-skill", t_mod, mod_skill))

            # R1-F4: Personal override directory `<XXN_LOOP_HOME>/skills/loop-help` must NEVER be deleted.
            personal_skills_root = fake_home / ".xxn-loop" / "skills"
            (personal_skills_root / "loop-help").mkdir(parents=True)
            personal_override_skill = personal_skills_root / "loop-help" / "SKILL.md"
            personal_override_skill.write_bytes(fixture_bytes)
            cases.append(("personal-override", personal_skills_root, personal_override_skill))

            for label, target_dir, must_survive in cases:
                with self.subTest(case=label):
                    res = subprocess.run(
                        [*install_cmd, "-SkipToolInstall", "-Target", str(target_dir)],
                        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
                    )
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertIn("WARNING:", res.stderr, f"{label} missing WARNING")
                    self.assertTrue((target_dir / "xxn-lite-loop-help" / "SKILL.md").is_file())
                    self.assertTrue(must_survive.exists(), f"{label} must preserve {must_survive}")
                    self.assertTrue((target_dir / "loop-help").exists(), f"{label} must preserve legacy loop-help")

            # R1-F2: Relative -Target after Set-Location must hash and remove the exact same directory.
            dir_a = root / "cwd-start"
            dir_b = root / "cwd-after-set-location"
            (dir_a / "target" / "loop-help").mkdir(parents=True)
            (dir_a / "target" / "loop-help" / "SKILL.md").write_bytes(fixture_bytes)
            (dir_b / "target" / "loop-help").mkdir(parents=True)
            dir_b_skill = dir_b / "target" / "loop-help" / "SKILL.md"
            dir_b_skill.write_text("# USER_MODIFIED_IN_DIR_B\n", encoding="utf-8")
            ps_rel_cmd = (
                f"Set-Location -LiteralPath '{dir_b}'; "
                f"& '{REPO_ROOT / 'install.ps1'}' -SkipToolInstall -Target target"
            )
            res_rel = subprocess.run(
                [shell_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_rel_cmd],
                cwd=str(dir_a), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(res_rel.returncode, 0, res_rel.stderr)
            self.assertIn("WARNING:", res_rel.stderr)
            self.assertEqual(dir_b_skill.read_text(encoding="utf-8"), "# USER_MODIFIED_IN_DIR_B\n")
            self.assertTrue((dir_a / "target" / "loop-help" / "SKILL.md").is_file())

            # R1-F3 & R2-F3: Junction on xxn-lite-loop-help pointing to loop-help must NOT overwrite user content nor delete managed target.
            for j_label, j_bytes in (("custom", b"# USER_CUSTOM_WIN\n"), ("managed", fixture_bytes)):
                t_junc_new = root / f"target-new-junction-{j_label}"
                (t_junc_new / "loop-help").mkdir(parents=True)
                junc_skill = t_junc_new / "loop-help" / "SKILL.md"
                junc_skill.write_bytes(j_bytes)
                mk_new = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(t_junc_new / "xxn-lite-loop-help"), str(t_junc_new / "loop-help")],
                    capture_output=True, text=True, check=False,
                )
                if mk_new.returncode == 0:
                    res_jn = subprocess.run(
                        [*install_cmd, "-SkipToolInstall", "-Target", str(t_junc_new)],
                        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
                    )
                    self.assertEqual(res_jn.returncode, 0, res_jn.stderr)
                    self.assertIn("WARNING:", res_jn.stderr)
                    self.assertEqual(junc_skill.read_bytes(), j_bytes)

            bundled_skill = SRC_DIR / "xxn_lite_loop" / "skills" / "xxn-lite-loop-help" / "SKILL.md"
            for runtime in ("pwsh", "powershell"):
                hardlink_shell = shutil.which(runtime)
                if hardlink_shell is None:
                    continue
                with self.subTest(hardlink_runtime=runtime):
                    target = root / f"target-hardlink-{runtime}"
                    old_skill = target / "loop-help" / "SKILL.md"
                    new_skill = target / "xxn-lite-loop-help" / "SKILL.md"
                    old_skill.parent.mkdir(parents=True)
                    new_skill.parent.mkdir()
                    old_skill.write_bytes(b"# user edited legacy skill\n")
                    os.link(old_skill, new_skill)
                    result = subprocess.run(
                        [hardlink_shell, *install_cmd[1:], "-SkipToolInstall", "-Target", str(target)],
                        cwd=REPO_ROOT, env=env, capture_output=True,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(old_skill.read_bytes(), b"# user edited legacy skill\n")
                    self.assertEqual(new_skill.read_bytes(), bundled_skill.read_bytes(), result.stderr)
                    self.assertFalse(old_skill.samefile(new_skill))

            # R2-F2: Junction ~/.agents/skills -> personal override skills root must preserve personal loop-help.
            home_junc_root = root / "home-junc-root"
            j_personal = home_junc_root / ".xxn-loop" / "skills"
            (j_personal / "loop-help").mkdir(parents=True)
            j_override = j_personal / "loop-help" / "SKILL.md"
            j_override.write_bytes(fixture_bytes)
            (home_junc_root / ".agents").mkdir(parents=True)
            mk_root = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(home_junc_root / ".agents" / "skills"), str(j_personal)],
                capture_output=True, text=True, check=False,
            )
            if mk_root.returncode == 0:
                env_jr = {
                    **env,
                    "HOME": str(home_junc_root),
                    "USERPROFILE": str(home_junc_root),
                    "XXN_LOOP_HOME": str(home_junc_root / ".xxn-loop"),
                }
                res_jr = subprocess.run(
                    [*install_cmd, "-SkipToolInstall"],
                    cwd=str(REPO_ROOT), env=env_jr, capture_output=True, text=True, encoding="utf-8", check=False,
                )
                self.assertEqual(res_jr.returncode, 0, res_jr.stderr)
                self.assertIn("WARNING:", res_jr.stderr)
                self.assertTrue(j_override.is_file())

            # R1-F5 & R2-F4: Unreadable (FileShare::None) OR delete-blocked (FileShare::Read) first root warns & continues to second root.
            for share_mode in ("None", "Read"):
                home_locked = root / f"home-locked-{share_mode}"
                (home_locked / ".claude").mkdir(parents=True)
                lk_agents = home_locked / ".agents" / "skills" / "loop-help"
                lk_claude = home_locked / ".claude" / "skills" / "loop-help"
                lk_agents.mkdir(parents=True)
                lk_claude.mkdir(parents=True)
                lk_file = lk_agents / "SKILL.md"
                lk_file.write_bytes(fixture_bytes)
                (lk_claude / "SKILL.md").write_bytes(fixture_bytes)
                ps_lock_script = (
                    f"$fs = [System.IO.File]::Open('{lk_file}', [System.IO.FileMode]::Open, "
                    f"[System.IO.FileAccess]::Read, [System.IO.FileShare]::{share_mode}); "
                    f"try {{ & '{REPO_ROOT / 'install.ps1'}' -SkipToolInstall }} finally {{ $fs.Dispose() }}"
                )
                env_lk = {
                    **env,
                    "HOME": str(home_locked),
                    "USERPROFILE": str(home_locked),
                    "XXN_LOOP_HOME": str(home_locked / ".xxn-loop"),
                }
                res_lk = subprocess.run(
                    [shell_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_lock_script],
                    cwd=str(REPO_ROOT), env=env_lk, capture_output=True, text=True, encoding="utf-8", check=False,
                )
                self.assertEqual(res_lk.returncode, 0, res_lk.stderr)
                self.assertIn("WARNING:", res_lk.stderr)
                self.assertTrue(lk_file.is_file())
                self.assertTrue((home_locked / ".claude" / "skills" / "xxn-lite-loop-help" / "SKILL.md").is_file())
                self.assertFalse(lk_claude.exists())


if __name__ == "__main__":
    unittest.main()
