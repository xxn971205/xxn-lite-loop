import hashlib
import json
import unittest

from gate.tests import test_repo_scope_and_patrol_isolation as scope
from gate.tests.claim_git_helpers import init_main_checkout, run_git
from gate.tests.test_desktop_repos import FLAGS


class DesktopConfig(unittest.TestCase):
    def setUp(self):
        self.env = scope.RepoScopeTest()
        self.addCleanup(self.env.doCleanups)
        self.env.setUp()
        self.me = self.env.home / "preferences.yaml"
        self.me.write_text("review_limit: 2\nconfirm:\n  确认开工: 开\n", encoding="utf-8")
        self.main = init_main_checkout(self.env.root / "api", "api", f"https://github.com/{scope.REPO}.git")
        self.folder = self.main / ".xxn-loop"
        self.folder.mkdir()
        self.project = self.folder / "preferences.yaml"
        self.entry = {"local_path": str(self.main), "allow_no_ci": False, "tracks": {"daily": {"base": "main"}}}
        self.env.config.update(repos_config={scope.REPO: self.entry}, host_terminate_cmd="PRIVATE-COMMAND")

    def read(self):
        data = self.env.cli("desktop", "config-read", *FLAGS)
        self.assertNotIn("PRIVATE-COMMAND", json.dumps(data))
        self.assertEqual(len(data["repos"]), 3)
        return data, data["repos"][0]

    def test_declarations_and_route(self):
        self.project.write_text("confirm:\n  确认开工: 开\nreview_limit: null\nfollow:\n  readonly_probe_hints: []\n",
                                encoding="utf-8")
        data, row = self.read()
        self.assertEqual(data["personal"]["declarations"]["review_limit"], 2)
        self.assertEqual(data["personal"]["file"]["revision"], hashlib.sha256(self.me.read_bytes()).hexdigest())
        config = row["config"]
        self.assertEqual(len(config["sources"]), 41)
        self.assertCountEqual(config["same_value"], ["confirm.确认开工", "follow.readonly_probe_hints"])
        self.assertEqual(config["sources"]["confirm.确认开工"], "工程")
        self.assertIsNone(config["declarations"]["review_limit"])
        self.assertEqual(config["declarations"]["follow.readonly_probe_hints"], [])
        self.assertEqual(config["routes"]["定型"]["review_limit"], 2)
        self.assertEqual(row["registration"]["declarations"], {"allow_no_ci": False})
        self.assertEqual(row["registration"]["effective"]["default_track"], "daily")
        self.assertEqual(len(row["registration"]["sources"]), 4)
        self.assertFalse(data["repos"][1]["config"]["ok"])
        summary = self.env.cli("desktop", "observe", *FLAGS)["configuration"]
        self.assertEqual(summary["repos"][0]["config"]["sources"], config["sources"])
        self.assertNotIn("text", summary["personal"]["file"])

    def test_empty_list_clears_while_omission_inherits(self):
        self.me.write_text("follow:\n  readonly_probe_hints: [inspect]\n", encoding="utf-8")
        self.project.write_text("follow:\n  readonly_probe_hints: []\n", encoding="utf-8")
        _, row = self.read()
        self.assertEqual(row["config"]["effective"]["follow"]["readonly_probe_hints"], [])
        self.assertEqual(row["config"]["same_value"], [])
        self.project.unlink()
        _, row = self.read()
        self.assertEqual(row["config"]["effective"]["follow"]["readonly_probe_hints"], ["inspect"])
        self.assertEqual(row["config"]["sources"]["follow.readonly_probe_hints"], "个人")

    def test_null_roles_and_failed_yaml(self):
        self.me.write_text("models:\n  stage: oak\n  delivery: null\n", encoding="utf-8")
        self.project.write_text("review_limit: [\n", encoding="utf-8")
        data, row = self.read()
        self.assertEqual(row["config"]["file"]["state"], "校验失败")
        self.assertEqual(row["config"]["file"]["text"], "review_limit: [\n")
        self.assertIsNone(data["personal"]["declarations"]["models.delivery"])
        roles = data["personal"]["models"]
        for key in ("intake", "planning", "delivery", "verification", "release"):
            self.assertEqual(roles[key]["candidates"], [{"model": "oak"}])
        for key in ("fix", "ruling", "follow", "retro", "scheduler", "patrol", "subagent"):
            self.assertEqual(roles[key]["candidates"], [])
        self.assertEqual(roles["subagent"]["source"], "当前会话")

    def test_roles_and_diagnostics(self):
        self.me.write_text("""confirm:
  测试期望: 开
models:
  stage:
    - model: oak@high
      use: 分析
    - model: elm
  delivery: cedar
  patrol: pine
  scheduler: ash
""", encoding="utf-8")
        self.project.write_text("review_limit: 0\n", encoding="utf-8")
        data, row = self.read()
        self.assertFalse(row["config"]["ok"])
        self.assertIsNone(row["config"]["effective"])
        self.assertIn("review_limit", row["config"]["file"]["error"])
        personal = data["personal"]
        self.assertIn("confirm.需求设计", str(personal["notices"]))
        roles = personal["models"]
        self.assertEqual(len(roles), 13)
        self.assertEqual(roles["delivery"]["candidates"], [{"model": "cedar"}])
        self.assertEqual(roles["scheduler"]["candidates"], [{"model": "ash"}])
        self.assertEqual(roles["patrol"]["candidates"], [{"model": "pine"}])
        for key in ("planning", "intake", "verification", "release"):
            self.assertEqual(roles[key]["source"], "沿用 stage")
            self.assertEqual(roles[key]["candidates"], [{"model": "oak@high", "use": "分析"}, {"model": "elm"}])
        self.assertEqual(roles["fix"]["source"], "宿主默认")
        self.assertEqual(roles["subagent"]["methods"], ["intake", "planning", "delivery", "fix"])
        self.me.write_text("models:\n  partner: old\n", encoding="utf-8")
        data, row = self.read()
        self.assertFalse(data["personal"]["ok"])
        self.assertIn("models.partner", data["personal"]["file"]["error"])
        self.assertFalse(row["config"]["ok"])

    def test_per_file_fallback_and_isolation(self):
        (self.env.home / "hints.md").write_text("personal-only", encoding="utf-8")
        (self.folder / "hints.md").write_text("main-team", encoding="utf-8")
        (self.folder / "hints.local.md").write_text("main-local", encoding="utf-8")
        work = self.env.root / "linked"
        run_git(self.main, "worktree", "add", "--detach", str(work), "HEAD")
        self.entry["local_path"] = str(work)
        local = work / ".xxn-loop"
        local.mkdir()
        (local / "hints.md").write_bytes(b"linked-team\r\n")
        data, row = self.read()
        self.assertEqual([doc["text"] for doc in row["hints"]], ["linked-team\r\n", "main-local"])
        self.assertEqual(data["hints"]["text"], "personal-only")
        self.assertNotIn("personal-only", json.dumps(data["repos"]))
        (local / "hints.local.md").write_bytes(b"\xff")
        (local / "hints.md").unlink()
        (self.folder / "hints.md").unlink()
        _, row = self.read()
        self.assertEqual([doc["state"] for doc in row["hints"]], ["未配置", "不可读"])
        self.entry["local_path"] = str(self.env.home.parent)
        _, row = self.read()
        self.assertFalse(row["config"]["ok"])
        self.assertTrue(all("text" not in doc for doc in row["hints"]))

    def test_project_links_cannot_relabel_private_files(self):
        try:
            (self.folder / "hints.md").symlink_to(self.me)
            self.project.symlink_to(self.me)
        except OSError as exc:
            self.skipTest(str(exc))
        _, row = self.read()
        self.assertFalse(row["config"]["ok"])
        self.assertNotIn("text", row["config"]["file"])
        self.assertNotIn("text", row["hints"][0])
