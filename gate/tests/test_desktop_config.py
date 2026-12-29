import contextlib
import hashlib
import io
import json
import os
import unittest
from unittest.mock import patch

from gate.tests.fs_fixtures import assert_bytes_unchanged, snapshot_bytes, write_bytes_exact
from gate.tests import test_repo_scope_and_patrol_isolation as scope
from gate.tests.claim_git_helpers import init_main_checkout, run_git
from gate.tests.test_desktop_repos import FLAGS
from xxn_lite_loop import loop


class DesktopConfig(unittest.TestCase):
    def setUp(self):
        self.env = scope.RepoScopeTest()
        self.addCleanup(self.env.doCleanups)
        self.env.setUp()
        for key in ("LOOP_FORGE", "LOOP_CONFIG", "LOOP_STORE"):
            os.environ.pop(key, None)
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
        self.assertEqual(len(data["repos"]), len(self.env.config["repos"]))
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
        self.check_route_defaults(config)
        self.assertEqual(row["registration"]["declarations"], {"allow_no_ci": False})
        self.assertEqual(row["registration"]["effective"]["default_track"], "daily")
        self.assertEqual(len(row["registration"]["sources"]), 4)
        self.assertFalse(data["repos"][1]["config"]["ok"])
        summary = self.env.cli("desktop", "observe", *FLAGS)["configuration"]
        self.assertEqual(summary["repos"][0]["config"]["sources"], config["sources"])
        self.assertNotIn("text", summary["personal"]["file"])

    def check_route_defaults(self, config):
        self.assertEqual({tier: route["review_limit"] for tier, route in config["routes"].items()},
                         {"直行": None, "实证": None, "定型": 2})

    def test_omitted_limit_uses_tier(self):
        self.me.unlink()
        data, row = self.read()
        self.check_route_defaults(data["personal"])
        self.check_route_defaults(row["config"])

    def test_syntax_error_identifies_preferences(self):
        self.me.write_text("review_limit: [\n", encoding="utf-8")
        self.env.cli("desktop", "observe", *FLAGS, rc=1)
        self.assertIn("preferences.yaml", self.env.stderr)
        data, _ = self.read()
        self.assertEqual(data["personal"]["file"]["state"], "校验失败")

    def test_observe_only_reads_verified_project_preferences(self):
        self.env.config.update(repos=[scope.REPO], groups={})
        self.project.write_text("review_limit: 0\n", encoding="utf-8")
        reply = self.env.cli("desktop", "observe", *FLAGS, cwd=self.main)
        self.assertFalse(reply["configuration"]["repos"][0]["config"]["ok"])
        other = self.env.root / ".xxn-loop"
        other.mkdir()
        (other / "preferences.yaml").write_text("patrol:\n  interval_minutes: 45\n", encoding="utf-8")
        reply = self.env.cli("desktop", "observe", *FLAGS, cwd=self.env.root)
        self.assertEqual(reply["observation"]["patrol_interval_minutes"],
                         reply["configuration"]["personal"]["effective"]["patrol"]["interval_minutes"])

    def desktop(self, verb, *options):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.chdir(self.env.root), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = loop.main([*options, "desktop", verb, *FLAGS])
        self.assertEqual(rc, 0, err.getvalue())
        return json.loads(out.getvalue())

    def test_offline_read_respects_forge_selection(self):
        run_git(self.main, "remote", "set-url", "origin", f"https://gitlab.com/{scope.REPO}.git")
        (self.env.home / ".loop-config.json").write_text(json.dumps(self.env.config), encoding="utf-8")
        for env, options in [("gitlab", []), ("github", ["--forge", "gitlab"])]:
            with patch.dict(os.environ, LOOP_FORGE=env):
                row = self.desktop("config-read", *options)["repos"][0]
                self.assertEqual((row["forge"], row["host"]), ("gitlab", "gitlab.com"))
                self.assertTrue(row["config"]["ok"])

    def test_offline_read_without_forge_or_origin(self):
        (self.env.home / ".loop-config.json").write_text(json.dumps(self.env.config), encoding="utf-8")
        reply = self.desktop("config-read")
        self.assertTrue(reply["repos"][0]["config"]["ok"])

    def test_active_registry_owns_paths_and_revision(self):
        (self.env.home / ".loop-config.json").write_text(json.dumps(self.env.config), encoding="utf-8")
        active = self.env.root / ".loop-config.json"
        active.write_text(json.dumps({"owner": scope.OWNER, "repos": [scope.REPO]}), encoding="utf-8")
        scope.FakeForge(self.env.root / ".fake-forge.json").save()
        for reply in [self.desktop("observe")["configuration"], self.desktop("config-read")]:
            self.assertEqual(reply["registry"]["path"], str(active.resolve()))
            self.assertEqual(reply["registry"]["revision"], hashlib.sha256(active.read_bytes()).hexdigest())
            self.assertEqual(len(reply["repos"]), 1)
            self.assertEqual(reply["repos"][0]["config"]["file"]["state"], "未核实")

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
        for original in ("review_limit: [\n", "review_limit: [\r\n"):
            write_bytes_exact(self.project, original.encode("utf-8"))
            data, row = self.read()
            self.assertEqual(row["config"]["file"]["state"], "校验失败")
            self.assertEqual(row["config"]["file"]["text"], original)
            assert_bytes_unchanged(self.project, original.encode("utf-8"))
            self.check_null_roles(data)

    def check_null_roles(self, data):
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

    def preview(self, *edits, rc=0, **options):
        request = json.dumps({"edits": list(edits), **options})
        with patch("sys.stdin", io.StringIO(request)):
            return self.env.cli("desktop", "config-preview", *FLAGS, rc=rc)

    def test_preview_pin_personal_and_unknown(self):
        repos = [scope.REPO, scope.OTHER, scope.THIRD, "team/four", "team/unknown"]
        self.env.config["repos"] = repos
        for n, repo in enumerate(repos[1:4]):
            root = init_main_checkout(self.env.root / f"repo{n}", "repo", f"https://github.com/{repo}.git")
            self.env.config["repos_config"][repo] = {"local_path": str(root)}
        self.project.write_text("review_limit: 3\n", encoding="utf-8")
        original = snapshot_bytes(self.project)
        personal = dict(layer="personal", key="review_limit", op="set", value=4)
        pin = dict(layer="repo", repo=scope.OTHER, key="review_limit", op="set", value=2)
        for edits, expected in [([pin, personal], [3, 2, 4, 4]), ([personal], [3, 4, 4, 4]), ([pin], [3, 2, 2, 2])]:
            result = self.preview(*edits)
            rows = [r["config"] for r in result["repos"]]
            self.assertEqual([r["effective"]["review_limit"] for r in rows[:4]], expected)
            impact = [r["impact"]["review_limit"] for r in rows[:4]]
            self.assertEqual([v["before"] for v in impact], [3, 2, 2, 2])
            self.assertEqual(impact[0]["reason"], "固定")
            self.assertEqual(impact[1]["source_changed"], pin in edits)
            self.assertEqual(sum(v["changed"] for v in impact), expected.count(4))
            self.assertFalse(rows[4]["ok"])
            self.assertIsNone(rows[4]["effective"])
            self.assertNotIn("PRIVATE-COMMAND", json.dumps(result))
        assert_bytes_unchanged(self.project, original)
        self.assertEqual(self.read()[0]["personal"]["effective"]["review_limit"], 2)
        self.assertFalse((self.env.root / "repo0/.xxn-loop").exists())

    def test_preview_tiers_null_remove_and_plan(self):
        self.me.write_text("review_limit: 5\nfollow:\n  readonly_probe_hints: [a, b]\n", encoding="utf-8")
        self.project.write_text("follow:\n  readonly_probe_hints: [c]\n", encoding="utf-8")
        confirm = dict(layer="personal", key="confirm.需求设计", op="set", value="开")
        limit = dict(layer="repo", repo=scope.REPO, key="review_limit", op="set", value=None)
        hints = dict(layer="repo", repo=scope.REPO, key="follow.readonly_probe_hints")
        result = self.preview(confirm, limit, dict(hints, op="set", value=[]))
        row = result["repos"][0]["config"]
        self.assertEqual(row["effective"]["follow"]["readonly_probe_hints"], [])
        self.assertIsNone(row["declarations"]["review_limit"])
        self.assertEqual([row["routes"][t]["review_limit"] for t in ("直行", "定型", "实证")], [None, 2, None])
        self.assertEqual(self.read()[1]["config"]["routes"]["直行"]["confirm"]["需求设计"], "关")
        self.assertTrue(all(r["confirm"]["需求设计"] == "开" for r in row["routes"].values()))
        result = self.preview(confirm, limit, dict(hints, op="remove"), plan={"confirm": {"需求设计": "关"}, "review_limit": 6})
        row = result["repos"][0]["config"]
        self.assertEqual(row["effective"]["follow"]["readonly_probe_hints"], ["a", "b"])
        self.assertTrue(all(r["confirm"]["需求设计"] == "关" and r["review_limit"] == 6 for r in row["routes"].values()))
        self.assertEqual(row["changed_routes"], [])
        self.assertEqual(self.preview(confirm)["repos"][0]["config"]["changed_routes"], ["直行"])
        self.assertIsNone(self.preview(limit, plan={"review_limit": None})["personal"]["routes"]["定型"]["review_limit"])

    def test_preview_models(self):
        roles = "intake planning delivery verification release fix ruling follow retro scheduler patrol subagent".split()
        self.me.write_text("models:\n" + "".join(f"  {role}: old\n" for role in roles), encoding="utf-8")
        pool = [{"model": "second@high", "use": "分析"}, {"model": "first"}]
        edits = [dict(layer="personal", key="models." + k, op="remove") for k in roles]
        models = self.preview(*edits, dict(layer="personal", key="models.stage", op="set", value=pool))["personal"]["models"]
        for role in roles:
            self.assertEqual(models[role]["candidates"], pool if role in roles[:5] else [])
        self.assertEqual(models["subagent"]["methods"], ["intake", "planning", "delivery", "fix"])
        self.assertEqual(self.read()[0]["personal"]["models"]["fix"]["candidates"], [{"model": "old"}])

    def test_preview_rejections_and_joint_validation(self):
        self.me.write_text("concurrency:\n  max_mainline_sessions: 3\n", encoding="utf-8")
        group = dict(layer="personal", key="concurrency.max_group_mainline_sessions", op="set", value=4)
        main = dict(group, key="concurrency.max_mainline_sessions", value=5)
        self.preview(group, main)
        interval = dict(layer="personal", key="patrol.interval_minutes", op="set", value=20)
        result = self.preview(interval, dict(interval, layer="repo", repo=scope.REPO, value=25))
        self.assertEqual(result["personal"]["effective"]["patrol"]["interval_minutes"], 20)
        self.assertEqual(result["repos"][0]["config"]["effective"]["patrol"]["interval_minutes"], 25)
        local = dict(layer="repo", repo=scope.REPO, op="remove")
        for bad in [group, dict(local, key="models.delivery"), dict(local, key=main["key"]),
                    dict(local, key="confirm.合并主分支", op="set", value="关"),
                    dict(local, key="patrol.interval_minutes", op="set", value=4),
                    dict(local, key="review_limit", op="set"), dict(local, key="review_limit", value=None),
                    dict(local, key="unknown"), dict(local, key="retro", repo="unknown/repo")]:
            with self.subTest(edit=bad):
                self.preview(bad, rc=1)
                self.assertIn(bad["key"], self.env.stderr)
        self.preview(main, main, rc=1)
        self.preview(main, plan={"confirm": {"合并主分支": "关"}}, rc=1)
        repo = "xxn971205/xxn-lite-loop"
        self.env.config["repos"].append(repo)
        self.preview(dict(local, repo=repo, key="retro"), rc=1)
        self.assertIn("自举", self.env.stderr)
