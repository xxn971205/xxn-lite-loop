import io
import json
import unittest
from unittest.mock import patch

from gate.tests import test_desktop_config as config
from gate.tests.claim_git_helpers import run_git
from xxn_lite_loop.desktop_fields import field_directory
from xxn_lite_loop.file_locks import atomic_write_text

REPO = config.scope.REPO
MINE = dict(layer="personal", key="review_limit", op="set", value=4)
PIN = dict(layer="repo", repo=REPO, key="review_limit", op="set", value=2)


class SavePreferences(unittest.TestCase):
    setUp = config.DesktopConfig.setUp
    preview = config.DesktopConfig.preview
    read = config.DesktopConfig.read
    desktop = config.DesktopConfig.desktop

    def apply(self, preview, *edits, rc=0, cwd=None):
        with patch("sys.stdin", io.StringIO(json.dumps({"edits": edits, "preview_id": preview["preview_id"]}))):
            return self.env.cli("desktop", "config-apply", *config.FLAGS, rc=rc, cwd=cwd or self.env.root)

    def test_all_allowed_layers_round_trip(self):
        self.me.write_bytes(b"\xef\xbb\xbf# note\r\n\r\n")
        edits = []
        for f in field_directory():
            if f["lock"] or "personal" not in f["layers"]:
                continue
            value = f["default"]
            if f["type"] == "model":
                value = [{"model": "elm"}, {"model": "oak", "use": "a: # b"}]
            for layer in f["layers"]:
                target = {} if layer == "personal" else {"repo": REPO}
                edits.append(dict(key=f["key"], layer=layer, op="set", value=value, **target))
        self.assertEqual((len({e["key"] for e in edits}), len(edits)), (40, 64))
        plan = self.preview(*edits)
        self.apply(plan, *edits)
        data, row = self.read()
        for target, expected in [(data["personal"], plan["personal"]), (row["config"], plan["repos"][0]["config"])]:
            self.assertEqual(target["declarations"], expected["declarations"])
            self.assertEqual(target["effective"], expected["effective"])
        self.assertEqual(len(data["personal"]["declarations"]), 40)
        self.assertEqual(len(row["config"]["declarations"]), 24)
        remove = [dict({k: v for k, v in e.items() if k != "value"}, op="remove") for e in edits]
        self.apply(self.preview(*remove), *remove)
        self.assertEqual(self.me.read_bytes(), b"\xef\xbb\xbf# note\r\n\r\n")
        self.assertEqual(self.project.read_bytes(), b"")

    def test_minimal_edit_and_stale(self):
        original = "\ufeff---\r\n# Hi\r\nreview_limit:   2  # keep\r\n\r\nconfirm:\r\n  测试期望: 开\r\n..."
        self.me.write_bytes(original.encode())
        plan = self.preview(MINE)
        self.apply(plan, MINE, cwd=self.env.patrol, rc=2)
        self.apply(plan, MINE)
        self.apply(plan, MINE, rc=1)
        self.assertEqual(self.me.read_bytes(), original.replace("   2", "   4").encode())
        plan = self.preview(PIN)
        self.me.write_text("review_limit: 3", encoding="utf-8")
        self.apply(plan, PIN, rc=1)
        plan = self.preview(PIN)
        run_git(self.main, "remote", "set-url", "origin", "https://github.com/other/svc.git")
        self.apply(plan, PIN, rc=1)
        self.assertFalse(self.project.exists())

    def test_preflight_all_files(self):
        for text in (
            "{review_limit: 2}", "confirm: {确认开工: 开}",
            "models:\n  stage: &alias", "models:\r\n  stage: &alias",
        ):
            original = text.encode()
            self.me.write_bytes(original)
            self.apply(self.preview(PIN, MINE), PIN, MINE, rc=1)
            self.assertEqual(self.me.read_bytes(), original)
            self.assertFalse(self.project.exists())

    def test_partial_and_interruption(self):
        def fail(path, *args, **kwargs):
            if path == self.project.resolve():
                raise OSError("test")
            return atomic_write_text(path, *args, **kwargs)

        with patch("xxn_lite_loop.desktop_apply.atomic_write_text", fail):
            self.apply(self.preview(PIN), PIN, rc=3)
            with patch("xxn_lite_loop.desktop_apply.write_order", return_value=[None, REPO]):
                result = self.apply(self.preview(MINE, PIN), MINE, PIN, rc=4)
        self.assertEqual([t["state"] for t in result["targets"]], ["verified", "unchanged"])
        row = result["actual"][0]
        self.assertEqual((row["expected"], row["value"], row["source"]), (2, 4, "个人"))
        first = self.me.stat().st_mtime_ns
        with patch("xxn_lite_loop.desktop_apply.atomic_write_text", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.apply(self.preview(PIN), PIN)
        self.assertEqual(self.read()[0]["recovery"]["targets"][0]["state"], "unchanged")
        self.apply(self.preview(PIN), PIN)
        self.assertEqual(self.me.stat().st_mtime_ns, first)
        self.assertEqual(self.read()[1]["config"]["effective"]["review_limit"], 2)

    def test_retry_warning_and_failed_readback(self):
        from xxn_lite_loop import desktop_apply, desktop_repos
        write = desktop_apply.atomic_write_json
        read = desktop_repos._registry

        def fail_cleanup(path, record):
            if "targets" not in record:
                raise OSError("test")
            write(path, record)

        plan = self.preview(MINE)
        with patch.object(desktop_apply, "atomic_write_json", fail_cleanup):
            self.assertIn("warning", self.apply(plan, MINE))
        self.assertIn("WARNING:", self.env.stderr)
        self.assertEqual(self.read()[0]["recovery"]["targets"][0]["state"], "verified")

        plan = self.preview(PIN)

        def fail_after(*args):
            if self.project.exists():
                raise OSError("readback")
            return read(*args)

        with patch.object(desktop_repos, "_registry", fail_after):
            result = self.apply(plan, PIN, rc=4)
        self.assertEqual(result["targets"][0]["state"], "unknown")
        self.assertEqual(self.read()[0]["recovery"]["targets"][0]["state"], "verified")
        self.project.write_bytes(b"review_limit: 7")
        self.assertEqual(self.read()[0]["recovery"]["targets"][0]["state"], "changed")
        self.apply(plan, PIN, rc=1)
        self.assertEqual(self.project.read_bytes(), b"review_limit: 7")

    def test_checkout_role_and_input_isolation(self):
        plan = self.preview(PIN)
        self.apply(plan, dict(PIN, path=str(self.me)), rc=1)
        self.apply(plan, dict(PIN, key="allow_no_ci", value=True), rc=1)
        self.apply(plan, dict(PIN, key="confirm.合并主分支", value="关"), rc=1)
        self.apply(plan, dict(PIN, value=8), rc=1)
        for role in ("调度", "复盘", "巡检"):
            root = self.env.home / "roles" / role
            root.mkdir(exist_ok=True)
            with patch.dict("os.environ", XXN_LOOP_SESSION_ROOT=str(root)):
                self.apply(plan, PIN, rc=2)
        run_git(self.main, "switch", "-c", "loopwork/test")
        self.apply(plan, PIN, rc=1)
        self.assertFalse(self.project.exists())
        run_git(self.main, "switch", "main")
        linked = self.env.root / "linked"
        run_git(self.main, "worktree", "add", "--detach", str(linked), "HEAD")
        self.entry["local_path"] = str(linked)
        self.apply(self.preview(PIN), PIN, rc=1)
        self.assertFalse((linked / ".xxn-loop").exists())
        self.assertFalse(self.project.exists())

    def test_two_processes_one_confirmation(self):
        import os
        import subprocess
        import sys

        request = json.dumps({"edits": [MINE], "preview_id": self.preview(MINE)["preview_id"]})
        args = [sys.executable, "-m", "xxn_lite_loop.loop", "--store", str(self.env.forge.path),
                "--config", str(self.env.home / ".loop-config.json"), "desktop", "config-apply", *config.FLAGS]
        with patch.dict(os.environ, PYTHONUTF8="1"):
            jobs = [subprocess.Popen(args, cwd=self.env.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE) for _ in range(2)]
        for job in jobs:
            job.stdin.write(request.encode())
            job.stdin.close()
            job.stdin = None
        results = [j.communicate(timeout=30) for j in jobs]
        self.assertEqual(sorted(j.returncode for j in jobs), [0, 1], results)
        self.assertEqual(self.read()[0]["personal"]["effective"]["review_limit"], 4)

    def test_list_comments_and_recovery_privacy(self):
        self.me.write_text('models: # header\n  stage: # slot\n    - model: "abc" # name\n      use: x\n'
                           '    # another\n    - model: y\n  partner: null\n', encoding="utf-8")
        op = dict(MINE, key="models.stage", value=[{"model": "y"}, {"model": "abc", "use": "PRIVATE-USE: {content}"}])
        self.apply(self.preview(op), op)
        text = self.me.read_text(encoding="utf-8")
        for marker in ("# header", "# slot", "# name", "# another", "  partner: null"):
            self.assertIn(marker, text)
        for path in self.env.home.glob(".desktop-save-*"):
            self.assertNotIn("PRIVATE-USE", path.read_text(encoding="utf-8"))

    def test_parent_link_and_external_edits(self):
        outside = self.env.root / "outside"
        self.folder.rename(outside)
        try:
            self.folder.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(str(exc))
        self.preview(PIN, rc=1)
        self.assertFalse((outside / "preferences.yaml").exists())
        self.folder.unlink()
        outside.rename(self.folder)

        def concurrent_edit(*args, **kwargs):
            atomic_write_text(*args, **kwargs)
            self.me.write_bytes(b"review_limit: 9")

        with patch("xxn_lite_loop.desktop_apply.atomic_write_text", concurrent_edit):
            reply = self.apply(self.preview(MINE, PIN), MINE, PIN, rc=4)
        self.assertEqual([r["state"] for r in reply["targets"]], ["verified", "changed"])
        self.assertEqual(self.me.read_bytes(), b"review_limit: 9")

    def test_registered_scope_without_top_level_owner(self):
        from xxn_lite_loop.forge_github import GitHubForge

        self.enterContext(patch.object(GitHubForge, "list_loop_issues", return_value=[]))
        login = self.enterContext(patch.object(GitHubForge, "authenticated_user", return_value="alice"))
        registry = self.env.home / ".loop-config.json"
        for owner in (None, "per-repo"):
            with self.subTest(owner=owner):
                if owner:
                    self.entry["owner"] = owner
                registry.write_text(json.dumps({"forge": "github", "repos": [REPO],
                                                "repos_config": {REPO: self.entry}}), encoding="utf-8")
                observed = self.desktop("observe")
                self.assertEqual(observed["status"]["owner"], owner or "alice")
                if not owner:
                    login.return_value = "bob"
                    self.assertNotEqual(observed["identity"], self.desktop("observe")["identity"])
                    login.return_value = "alice"
                saved = observed["configuration"]
                with patch("sys.stdin", io.StringIO(json.dumps({"edits": [PIN]}))):
                    plan = self.desktop("config-preview")
                self.assertEqual(saved["scope"], self.desktop("config-read")["scope"])
                self.assertEqual(saved["scope"], plan["scope"])
                self.assertNotIn("last_save", saved)
                with patch("sys.stdin", io.StringIO(json.dumps({"edits": [PIN], "preview_id": plan["preview_id"]}))):
                    result = self.desktop("config-apply")
                refreshed = self.desktop("observe")["configuration"]
                self.assertEqual(refreshed["generation"], plan["preview_id"])
                self.assertEqual(refreshed["last_save"], result["targets"])
                self.assertEqual(self.desktop("config-read")["last_save"], refreshed["last_save"])
                self.project.unlink()

    def test_indentless_model_with_standalone_dash(self):
        self.me.write_text("models:\n  stage:\n  -\n    model: elm\n  fix: fir\n", encoding="utf-8")
        edit = dict(MINE, key="models.stage", value=["birch", "oak"])
        self.apply(self.preview(edit), edit)
        self.assertEqual(self.read()[0]["personal"]["models"]["delivery"]["candidates"],
                         [{"model": "birch"}, {"model": "oak"}])
        self.assertIn("  fix: fir", self.me.read_text(encoding="utf-8"))
