"""Repository-local configuration in real linked checkouts."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path[:0] = [str(TESTS), str(TESTS.parents[1] / "src"), str(TESTS.parents[1])]

from claim_git_helpers import init_main_checkout, run_git
from hermetic_env import isolated_environment
from xxn_lite_loop import loop
from xxn_lite_loop.messages import load_template
from xxn_lite_loop.retro_redact import load_redact_yaml_union
from xxn_lite_loop.schema import ValidationError


def rewrite_pointer(path: Path, data: bytes) -> None:
    # Windows rejects opening Git's hidden .git file in truncate-on-open mode.
    with path.open("r+b") as pointer:
        pointer.write(data)
        pointer.truncate()


class RepoDotLoopTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, isolated_environment(str(self.root)), clear=True))
        self.home = self.root / ".xxn-loop"
        self.home.mkdir()
        self.main = init_main_checkout(self.root / "main checkout", "repo settings", None)
        self.wt = self.root / "linked"
        self.cfg = self.main / ".xxn-loop"
        self.cfg.mkdir()
        self.local = self.wt / ".xxn-loop"
        exclude = self.main / ".git/info/exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text(".xxn-loop/\n", encoding="utf-8")
        mapping = {"team/a": str(self.root / "other"), "team/b": str(self.main)}
        (self.home / ".loop-config.json").write_text(json.dumps({
            "owner": "alice", "repos": list(mapping), "repo_dirs": mapping,
        }), encoding="utf-8")

    def checkout(self, tracked=None):
        if tracked:
            run_git(self.main, "add", "-f", f".xxn-loop/{tracked}")
            run_git(self.main, "commit", "-m", "team setting")
        run_git(self.main, "worktree", "add", "--detach", str(self.wt), "HEAD")
        (self.wt / "src").mkdir()

    def cli(self, *args, rc=0, cwd=None):
        out, err = io.StringIO(), io.StringIO()
        with chdir(cwd or self.wt / "src"), redirect_stdout(out), redirect_stderr(err):
            actual = loop.main(list(args))
        self.assertEqual(actual, rc, (args, err.getvalue(), out.getvalue()[:450]))
        return out.getvalue()

    def check_settings(self, tracked=None):
        (self.cfg / "hints.md").write_text("TeamTracked", encoding="utf-8")
        (self.cfg / "preferences.yaml").write_text("retro: true\n", encoding="utf-8")
        (self.cfg / "hints.local.md").write_text("RepoPrivate", encoding="utf-8")
        (self.home / "hints.md").write_text("GlobalPrivate", encoding="utf-8")
        self.checkout(tracked)
        (self.cfg / "hints.md").write_text("TeamMain", encoding="utf-8")
        (self.cfg / "preferences.yaml").write_text("retro: false\n", encoding="utf-8")
        team = "TeamTracked" if tracked == "hints.md" else "TeamMain"
        use_local = tracked == "preferences.yaml"
        expected = (self.local if use_local else self.cfg) / "preferences.yaml"
        for action in ("show", "check", "plan-defaults"):
            data = json.loads(self.cli("config", action, "--json"))
            self.assertEqual(data["repo_dir"], str(self.wt))
            self.assertEqual(Path(data["sources"]["repo_yaml"]["path"]), expected)
            self.assertIs(data.get("effective", data.get("plan_defaults"))["retro"], use_local)
            if action == "show":
                self.assertEqual([h["content"] for h in data["hints"]], [team, "RepoPrivate", "GlobalPrivate"])
            if action == "check":
                self.assertTrue(data["hints_summary"]["repo_local"]["active"])
                self.assertNotIn("RepoPrivate", str(data))
        bundle = self.cli("help", "--method", "delivery", "--bundle")
        self.assertLess(bundle.index(team), bundle.index("RepoPrivate"))
        self.assertLess(bundle.index("RepoPrivate"), bundle.index("GlobalPrivate"))
        with mock.patch("xxn_lite_loop.doctor.probe_cli_tools", return_value={"git": True, "uv": True, "gh": True}):
            doctor = json.loads(self.cli("doctor", "--json"))
        self.assertTrue(doctor["hints_summary"]["repo_local"]["active"])
        prefs = next(c for c in doctor["checks"] if c["name"] == "preferences")
        self.assertIn(str(expected), [r["path"] for r in prefs["repo_preferences"]])
        self.assertEqual(self.local.exists(), bool(tracked))
        (self.cfg / "hints.local.md").unlink()
        self.assertNotIn("hints.local.md", self.cli("help", "--method", "delivery", "--bundle"))

    def test_all_ignored(self):
        self.check_settings()

    def test_only_hints_tracked(self):
        self.check_settings("hints.md")

    def test_only_preferences_tracked(self):
        self.check_settings("preferences.yaml")

    def test_loop_home_is_not_a_repository(self):
        (self.home / "hints.md").write_text("PersonalOnly", encoding="utf-8")
        (self.home / "hints.local.md").write_text("NeverRead", encoding="utf-8")
        (self.home / "preferences.yaml").write_text("models: {}\n", encoding="utf-8")
        for cwd in (self.home, self.root):
            data = json.loads(self.cli("config", "show", "--json", cwd=cwd))
            self.assertIsNone(data["repo_dir"])
            self.assertFalse(data["has_repo_preferences"])
            self.assertEqual([h["source"] for h in data["hints"]], ["个人"])

    def test_template_and_local_hint_override(self):
        self.checkout()
        (self.cfg / "templates").mkdir()
        (self.cfg / "templates/receipt.md").write_text("MainTemplate", encoding="utf-8")
        self.assertEqual(load_template("receipt", repo_dir=self.wt)["content"], "MainTemplate")
        self.local.mkdir()
        (self.cfg / "hints.local.md").write_text("MainPrivate", encoding="utf-8")
        (self.local / "hints.local.md").write_text("WorkPrivate", encoding="utf-8")
        bundle = self.cli("help", "--method", "delivery", "--bundle")
        self.assertIn("WorkPrivate", bundle)
        self.assertNotIn("MainPrivate", bundle)

    def union(self):
        return load_redact_yaml_union(loop_home=self.home, repo_dirs=[self.wt])

    def check_draft(self, content, rc):
        draft = self.root / "draft.md"
        draft.write_text(content, encoding="utf-8")
        return self.cli("retro", "redact", "--file", str(draft), "--repo-dir", str(self.wt),
                        "--check", "--json", rc=rc)

    def test_redact_union_and_cli(self):
        self.checkout()
        (self.cfg / "redact.yaml").write_text("v: 1\nterms:\n  - MainSecret\n", encoding="utf-8")
        self.assertEqual(self.union().terms, ("MainSecret",))
        self.check_draft("MainSecret", 2)
        self.local.mkdir()
        (self.local / "redact.yaml").write_text("v: 1\nterms:\n  - WorkSecret\n", encoding="utf-8")
        self.assertCountEqual(self.union().terms, ["MainSecret", "WorkSecret"])
        for term in ("MainSecret", "WorkSecret"):
            self.check_draft(term, 2)
        self.check_draft("publishable", 0)

    def assert_blocked(self):
        with self.assertRaises(ValidationError):
            self.union()
        self.check_draft("publishable", 1)

    def test_invalid_redact_on_either_side(self):
        self.checkout()
        self.local.mkdir()
        for directory in (self.cfg, self.local):
            with self.subTest(side=directory):
                path = directory / "redact.yaml"
                path.write_text("v: 1\nterms: invalid\n", encoding="utf-8")
                self.assert_blocked()
                path.unlink()
                path.mkdir()
                self.assert_blocked()
                path.rmdir()
                directory.rmdir()
                directory.write_text("file", encoding="utf-8")
                self.assert_blocked()
                directory.unlink()
                directory.mkdir()

    def test_dangling_redact_links_on_either_side(self):
        self.checkout()
        self.local.mkdir()
        for directory in (self.cfg, self.local):
            for path in (directory / "redact.yaml", directory):
                if path == directory:
                    directory.rmdir()
                try:
                    path.symlink_to(self.root / "missing", target_is_directory=path == directory)
                except OSError as exc:
                    self.skipTest(f"symlinks unavailable: {exc}")
                self.assert_blocked()
                path.unlink()

    def test_relative_git_pointers_and_backslashes(self):
        self.checkout()
        (self.cfg / "hints.md").write_text("MainHint", encoding="utf-8")
        admin = self.main / ".git/worktrees/linked"
        for separator in ("/", "\\"):
            def relative(target, start):
                return Path(os.path.relpath(target, start)).as_posix().replace("/", separator)
            rewrite_pointer(self.wt / ".git", f"gitdir: {relative(admin, self.wt)}\n".encode())
            (admin / "gitdir").write_text(relative(self.wt / ".git", admin), encoding="utf-8")
            (admin / "commondir").write_text(relative(self.main / ".git", admin), encoding="utf-8")
            self.assertIn("MainHint", self.cli("help", "--method", "delivery", "--bundle"))

    def test_bad_git_metadata_never_reads_a_neighbor(self):
        self.checkout()
        (self.cfg / "hints.md").write_text("WrongMain", encoding="utf-8")
        admin = self.main / ".git/worktrees/linked"
        for pointer, bad in ((admin / "commondir", str(self.root)), (admin / "gitdir", str(self.root / ".git")),
                             (self.wt / ".git", "gitdir: ../missing"), (self.wt / ".git", "broken")):
            original = pointer.read_bytes()
            rewrite_pointer(pointer, bad.encode())
            with self.subTest(pointer=pointer, value=bad):
                self.assertNotIn("WrongMain", self.cli("help", "--method", "delivery", "--bundle"))
                self.assert_blocked()
            rewrite_pointer(pointer, original)

    def test_bare_common_dir_has_no_main_checkout(self):
        bare = self.root / "unused/.git"
        run_git(self.root, "clone", "--bare", str(self.main), str(bare))
        run_git(bare, "worktree", "add", "--detach", str(self.wt), "HEAD")
        (self.wt / "src").mkdir()
        neighbor = bare.parent / ".xxn-loop"
        neighbor.mkdir()
        (neighbor / "hints.md").write_text("OtherHint", encoding="utf-8")
        (neighbor / "redact.yaml").write_text("v: 1\nterms: bad\n", encoding="utf-8")
        self.assertNotIn("OtherHint", self.cli("help", "--method", "delivery", "--bundle"))
        self.assertEqual(self.union().terms, ())

    def test_mapped_main_with_separate_git_dir(self):
        separate = self.root / "admin"
        run_git(self.main, "init", "--separate-git-dir", str(separate))
        self.checkout()
        (self.cfg / "hints.md").write_text("MappedHint", encoding="utf-8")
        (self.cfg / "redact.yaml").write_text("v: 1\nterms:\n  - MappedWord\n", encoding="utf-8")
        self.assertIn("MappedHint", self.cli("help", "--method", "delivery", "--bundle"))
        self.assertEqual(self.union().terms, ("MappedWord",))
        explicit = self.root / "explicit.json"
        (self.home / ".loop-config.json").rename(explicit)
        self.assertIn("MappedHint", self.cli("--config", str(explicit), "help", "--method", "delivery", "--bundle"))
        self.assertNotIn("MappedHint", self.cli("help", "--method", "delivery", "--bundle"))

    def test_unrelated_gitdir_is_not_a_valid_source(self):
        self.checkout()
        rewrite_pointer(self.wt / ".git", b"gitdir: ../other\n")
        (self.root / "other").mkdir()
        self.assert_blocked()

    def test_git_marker_and_metadata_symlinks(self):
        self.checkout()
        admin = self.main / ".git/worktrees/linked"
        for path in (self.wt / ".git", admin / "commondir", admin / "gitdir"):
            data = path.read_bytes()
            path.unlink()
            try:
                path.symlink_to(self.root / "missing")
            except OSError as exc:
                self.skipTest(f"symlinks unavailable: {exc}")
            self.assert_blocked()
            path.unlink()
            path.write_bytes(data)

    def test_loop_worktree_root_bounds_discovery(self):
        unit = self.home / "work/team+b-3/3.1"
        self.wt = unit / "team+b"
        unit.mkdir(parents=True)
        (unit / ".xxn-loop").mkdir()
        (unit / ".xxn-loop/hints.md").write_text("OutsideBoundary", encoding="utf-8")
        (self.cfg / "hints.md").write_text("MainOnly", encoding="utf-8")
        self.checkout()
        self.assertIn("MainOnly", self.cli("help", "--method", "delivery", "--bundle"))
        (self.wt / ".git").unlink()
        self.assertNotIn("OutsideBoundary", self.cli("help", "--method", "delivery", "--bundle"))

    def test_case_alias_of_linked_checkout(self):
        self.checkout()
        alias = self.wt.with_name("LINKED")
        if not alias.exists():
            self.skipTest("case-sensitive filesystem")
        self.assertTrue(alias.samefile(self.wt))
        (self.cfg / "hints.md").write_text("CaseHint", encoding="utf-8")
        (self.cfg / "preferences.yaml").write_text("retro: false\n", encoding="utf-8")
        (self.cfg / "redact.yaml").write_text("v: 1\nterms:\n  - CaseSecret\n", encoding="utf-8")
        self.wt = alias
        args = ["--repo-dir", str(alias)]
        self.assertIn("CaseHint", self.cli("help", "--method", "delivery", "--bundle", *args))
        self.assertTrue(json.loads(self.cli("config", "show", *args, "--json"))["has_repo_preferences"])
        self.check_draft("CaseSecret", 2)
        self.check_draft("public", 0)

    def test_stale_sibling_does_not_hide_separate_main(self):
        stale = self.root / "other"
        stale.mkdir()
        (stale / ".git").write_text("gitdir: ../moved\n", encoding="utf-8")
        run_git(self.main, "init", "--separate-git-dir", str(self.root / "admin"))
        self.checkout()
        (self.cfg / "hints.md").write_text("HealthyMain", encoding="utf-8")
        (self.cfg / "redact.yaml").write_text("v: 1\nterms:\n  - HealthySecret\n", encoding="utf-8")
        self.assertIn("HealthyMain", self.cli("help", "--method", "delivery", "--bundle"))
        self.check_draft("HealthySecret", 2)
        self.check_draft("public", 0)
        rewrite_pointer(self.main / ".git", b"gitdir: ../moved\n")
        self.assert_blocked()
