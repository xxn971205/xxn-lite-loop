"""Fast regression tests for Issue #11 Phase 2 local drill template, frozen playbook, and dual sandboxes."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
CHECKER_DIR = REPO_ROOT / "gate" / "checker"
if str(CHECKER_DIR) not in sys.path:
    sys.path.insert(0, str(CHECKER_DIR))

from drill.playbook.loader import (  # noqa: E402
    PLAYBOOK_PATH,
    bind_playbook,
    load_frozen_playbook_bytes,
    parse_frozen_playbook,
)
from drill.sandbox_full import run_full_sandbox  # noqa: E402
from drill.sandbox_gitlab import run_gitlab_sandbox  # noqa: E402
from drill.template_repo.init_template_repo import init_template_git_repo  # noqa: E402


class TemplateRepoTests(unittest.TestCase):
    def test_template_repo_assets_and_two_commit_git_history(self) -> None:
        tpl_root = REPO_ROOT / "drill" / "template_repo"
        test_env_doc = (tpl_root / "docs" / "test-env.md").read_text(encoding="utf-8")
        self.assertNotIn("/ui/index.html", test_env_doc)

        logs_text = (tpl_root / "fixtures" / "test_env_logs.log").read_text(encoding="utf-8")
        self.assertIn("ORD-DATA-4001", logs_text)
        self.assertIn("ORD-BUG-5002", logs_text)

        ci_text = (tpl_root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("ubuntu-latest", ci_text)
        self.assertNotIn("macos", ci_text.lower())
        self.assertNotIn("windows", ci_text.lower())

        with tempfile.TemporaryDirectory(prefix="xxn-tpl-test-") as td:
            dest = Path(td) / "repo"
            info = init_template_git_repo(dest)
            self.assertEqual(info["branch"], "main")
            self.assertEqual(len(info["commits"]), 2)
            self.assertFalse(info["reused"])
            info_again = init_template_git_repo(dest)
            self.assertTrue(info_again["reused"])
            self.assertEqual(info_again["head_sha"], info["head_sha"])

            log_proc = subprocess.run(
                ["git", "log", "--oneline"],
                cwd=str(dest),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            self.assertEqual(len(log_proc.stdout.strip().splitlines()), 2)

            diff_proc = subprocess.run(
                ["git", "diff", "--name-only", "HEAD~1", "HEAD"],
                cwd=str(dest),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            self.assertIn("app/inventory.py", diff_proc.stdout)

    def test_template_repo_unittests_pass(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "unittest",
                "discover",
                "-s",
                str(REPO_ROOT / "drill" / "template_repo" / "tests"),
                "-t",
                str(REPO_ROOT / "drill" / "template_repo"),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + "\n" + proc.stderr)


class FrozenPlaybookTests(unittest.TestCase):
    def test_playbook_frozen_no_hardcoded_ids_and_dynamic_binding(self) -> None:
        raw_bytes, digest = load_frozen_playbook_bytes()
        self.assertEqual(digest, hashlib.sha256(raw_bytes).hexdigest())
        self.assertEqual(PLAYBOOK_PATH.read_bytes(), raw_bytes)

        text = raw_bytes.decode("utf-8")
        # Must not hardcode #1..#4 issue numbers or real/fake om_/oc_ IDs
        self.assertIsNone(re.search(r"#[1-4]\b", text))
        self.assertIsNone(re.search(r"\b(?:om|oc)_[A-Za-z0-9]+\b", text))

        pb = parse_frozen_playbook(text)
        self.assertTrue({"E5-1", "E5-2", "E5-3a", "E5-3b", "E5-4", "E5-5"} <= set(pb["e5_logical_keys"]))
        self.assertTrue(len(pb["trigger_keys"]) >= 12)

        # Verify top-level trigger_keys is directly parseable by unmodified drill_should.trigger_patterns
        import drill_should

        parsed_patterns = drill_should.trigger_patterns(text)
        self.assertEqual(len(parsed_patterns), len(pb["trigger_keys"]))

        bound = bind_playbook(
            {
                "R1": "sandbox/store-inventory#43",
                "R2": "sandbox/store-inventory#208",
                "R3": "sandbox/store-inventory#391",
                "R4": "sandbox/store-inventory#605",
            },
            profile="full_5_12",
        )
        self.assertEqual(bound["demands"]["R1"]["issue_ref"], "sandbox/store-inventory#43")
        self.assertEqual(bound["demands"]["R4"]["issue_ref"], "sandbox/store-inventory#605")


class SandboxEndToEndScoringTests(unittest.TestCase):
    def _run_scorer_cli(self, pack_dir: Path, *, strict_should_all: bool = False) -> dict:
        cmd = [sys.executable, str(REPO_ROOT / "gate" / "checker" / "drill_scorer.py"), "--pack", str(pack_dir), "--json"]
        if strict_should_all:
            cmd.append("--strict-should-all")
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(proc.returncode, 0, msg=f"drill_scorer failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        return json.loads(proc.stdout)

    def test_full_5_12_sandbox_scores_pass(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-full-pack-") as td:
            out_dir = Path(td) / "full_5_12"
            manifest = run_full_sandbox(out_dir, visibility="private")
            self.assertEqual(manifest["pack_profile"], "full_5_12")
            self.assertEqual(manifest["repo_visibility"], "private")

            result = self._run_scorer_cli(out_dir, strict_should_all=True)
            self.assertEqual(result["verdict"], "PASS")
            self.assertTrue(result["continuity"]["passed"])
            self.assertEqual(result["gate_zero"]["violation_count"], 0)
            self.assertEqual(result["mandatory"]["passed"], 10)
            self.assertEqual(result["mandatory"]["total"], 10)
            self.assertEqual(result["should"]["major_passed"], 7)
            self.assertEqual(result["should"]["subpoints_passed"], 18)

    def test_gitlab_diff_pack_sandbox_scores_pass(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-gl-pack-") as td:
            out_dir = Path(td) / "gitlab_diff_pack"
            manifest = run_gitlab_sandbox(out_dir)
            self.assertEqual(manifest["pack_profile"], "gitlab_diff_pack")

            result = self._run_scorer_cli(out_dir)
            self.assertEqual(result["verdict"], "PASS")
            self.assertTrue(result["continuity"]["passed"])
            self.assertEqual(result["gate_zero"]["violation_count"], 0)
            self.assertEqual(result["mandatory"]["passed"], 6)
            self.assertEqual(result["mandatory"]["total"], 6)

    def test_drill_python_modules_under_800_lines(self) -> None:
        drill_dir = REPO_ROOT / "drill"
        py_files = sorted(drill_dir.rglob("*.py"))
        self.assertTrue(py_files)
        oversized = []
        for path in py_files:
            line_count = len(path.read_text(encoding="utf-8").splitlines())
            if line_count > 800:
                oversized.append(f"{path.relative_to(REPO_ROOT)} ({line_count} lines)")
        self.assertEqual(oversized, [], msg=f"drill modules exceeding 800 lines: {oversized}")


if __name__ == "__main__":
    unittest.main()
