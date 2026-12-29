"""TE-15: exercise the probe against diverging local branches."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gate.probes.pre_merge_combo_probe import probe
from gate.tests.claim_git_helpers import run_git

PROBE = Path(__file__).resolve().parents[1] / "probes/pre_merge_combo_probe.py"


def prose(size):
    lines, tail = divmod(size, 100)
    return ("字" * 99 + "\n") * lines + "字" * tail


class ComboProbe(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.package = self.root / "src/xxn_lite_loop"
        (self.package / "methods").mkdir(parents=True)
        self.git("init", "-b", "target", "--template=")
        self.git("config", "core.autocrlf", "false")
        self.commit({"__init__.py": "", "api.py": "old = 1\n", "methods/a.md": prose(100)})

    def git(self, *args):
        return run_git(self.root, *args).stdout.strip()

    def commit(self, changes):
        for file, text in changes.items():
            (self.package / file).write_bytes(text.encode())
        self.git("add", "src")
        self.git("commit", "-qm", "fixture")

    def diverge(self, target, candidate):
        self.git("branch", "candidate")
        self.commit(target)
        self.git("switch", "candidate")
        self.commit(candidate)

    def probe(self, candidate="candidate", target="target"):
        def state():
            return (self.git("status", "--porcelain=v1", "--branch"), self.git("show-ref", "--heads"),
                    self.git("worktree", "list", "--porcelain"))

        before = state()
        result = subprocess.run(
            [sys.executable, "-X", "utf8", PROBE, "--target", target, "--candidate", candidate],
            cwd=self.root, env={**os.environ, "PYTHONPATH": str(self.root / "src")},
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(state(), before)
        return result

    def test_clean_tree_and_dirty_checkout(self):
        self.diverge({"api.py": "old = 2\n"}, {"consumer.py": "from .api import old\n"})
        (self.package / "api.py").write_text("raise RuntimeError()")
        result = self.probe()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(self.git("merge-tree", "--write-tree", "target", "candidate"), result.stdout)
        self.assertIn("modules=3", result.stdout)
        self.assertIn("remaining=23900", result.stdout)

    def test_renamed_symbol(self):
        self.diverge({"api.py": "new = 2\n"}, {"consumer.py": "from .api import old\n"})
        result = self.probe()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ImportError: cannot import name 'old'", result.stderr)
        self.assertIn("consumer.py", result.stderr)

    def test_single_file_and_line_limits(self):
        self.diverge({"methods/a.md": prose(2801)}, {"methods/b.md": "x\n" * 81})
        result = self.probe()
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(result.stderr, r"methods/a.md.*2801.*2800.*1 字符")
        self.assertRegex(result.stderr, r"methods/b.md.*81.*80")

    def test_combined_budget(self):
        self.commit({f"methods/{i}.md": prose(2654 if i == 8 else 2655) for i in range(9)})
        self.diverge({"methods/a.md": prose(104)}, {"methods/0.md": prose(2659)})
        for ref in ("target", "candidate"):
            result = self.probe(ref, ref)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("remaining=2", result.stdout)
        result = self.probe()
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(result.stderr, r"24002.*24000.*2 字符")
        for name in ("methods/a.md", "methods/0.md"):
            self.assertIn(name, result.stderr)

    def test_conflict_stops_before_import(self):
        self.diverge({"api.py": "new = 2\n"}, {"api.py": "old = 3\n"})
        result = self.probe()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("src/xxn_lite_loop/api.py", result.stderr)
        self.assertNotIn("modules=", result.stdout)

    def test_bad_ref_stops(self):
        result = self.probe("missing-candidate")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing-candidate", result.stderr)
        self.assertNotIn("modules=", result.stdout)

    def test_old_git_stops(self):
        with patch("subprocess.check_output", return_value="git version 2.37.9"):
            with self.assertRaisesRegex(SystemExit, "Git >= 2.38"):
                probe("target", "candidate")

    def test_module_exiting_at_import_cannot_report_success(self):
        self.diverge({"api.py": "new = 2\n"}, {"early.py": "raise SystemExit(0)\n"})
        result = self.probe()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("early.py", result.stderr)
