import json
import unittest
from unittest.mock import patch

from gate.tests import test_repo_scope_and_patrol_isolation as scope
from gate.tests.claim_git_helpers import init_main_checkout
from gate.tests.test_status_json import FakeForge, REPO, assert_valid_status_v1
from xxn_lite_loop.forge import ForgeAuthError, ForgeNetworkError

FLAGS = ["--schema", "desktop.v1", "--json"]


class DesktopRepos(unittest.TestCase):
    def setUp(self):
        self.env = scope.RepoScopeTest()
        self.addCleanup(self.env.doCleanups)
        self.env.setUp()
        self.entries = self.env.config["repos_config"] = {}

    def read(self, *args):
        data = self.env.cli("desktop", "repos", *FLAGS, *args)
        self.assertEqual(data["schema"], "desktop.v1")
        assert_valid_status_v1(data["status"])
        return data

    def test_registry_is_not_inferred_from_issues(self):
        ref = self.env.seed(REPO, repos=[REPO, scope.OTHER])
        self.entries["team/docs"] = {"forge": "gitlab"}
        self.entries["team/app"] = {"forge": "gitlab", "owner": "bob"}
        self.env.config["repos"].append(REPO.upper())
        with patch("xxn_lite_loop.init_wizard.run_init", side_effect=AssertionError):
            data = self.read()
        self.assertEqual([i["issue"] for i in data["status"]["issues"]], [ref])
        self.assertEqual(data["groups"], {"Apps": [REPO, scope.OTHER]})
        rows = {r["id"]: r for r in data["repos"]}
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows["team/docs"]["coverage"], "missing_owner")
        self.assertEqual(rows["team/app"]["owner"], "bob")
        self.assertEqual(rows[scope.OTHER]["coverage"], "complete")
        self.assertFalse(rows[scope.OTHER]["bound"])
        self.assertFalse(data["status"]["filter"]["include_ended"])
        self.assertTrue(self.read("--include-ended")["status"]["filter"]["include_ended"])

    def test_binding_and_host_mismatch(self):
        main = init_main_checkout(self.env.root / "api", "api", f"https://github.com/{REPO}.git")
        self.entries[REPO] = {"local_path": str(main)}
        self.entries[scope.OTHER] = {"local_path": str(main)}
        rows = self.read()["repos"]
        self.assertIs(rows[0]["bound"], True)
        self.assertFalse(rows[1]["bound"])
        self.assertEqual(rows[1]["binding"], "mismatch")
        self.entries[REPO].update(host="another.example", owner="other")
        self.assertEqual(self.read()["repos"][0]["coverage"], "slug_collision")

    def test_default_registration_and_identity(self):
        main = init_main_checkout(self.env.root / "api", "api", f"https://github.com/{REPO}.git")
        self.entries[REPO] = {"local_path": str(main)}
        with patch("xxn_lite_loop.desktop_repos.run_doctor", return_value=(0, {})):
            first = self.read()
        self.assertEqual(first["repos"][0]["setup"], "ready")
        self.env.config["owner"] = "new-account"
        self.assertNotEqual(first["identity"], self.read()["identity"])
        self.env.config["owner"] = scope.OWNER
        self.entries[REPO]["host"] = "git.example.org"
        self.assertNotEqual(first["identity"], self.read()["identity"])
        del self.entries[REPO]["host"]
        self.entries[REPO]["local_path"] = str(self.env.root / "unknown")
        row = self.read()["repos"][0]
        self.assertIsNone(row["setup"])
        self.assertIsNone(row["bound"])

    def test_cross_site_slug_collision_skips_both_targets(self):
        self.env.seed(scope.OTHER)
        self.entries[scope.OTHER] = {"host": "github.com"}
        self.entries[scope.OTHER.upper()] = {"forge": "gitlab", "host": "gitlab.com", "owner": "other"}
        data = self.read()
        self.assertEqual(data["repos"][1]["coverage"], "slug_collision")
        self.assertEqual(data["status"]["issues"], [])

    def test_total_failure_still_explains_coverage(self):
        self.entries[scope.OTHER] = {"allow_offline": True}
        def fail(forge, repos, *args, **kwargs):
            if repos == [REPO]:
                raise ForgeAuthError("private")
            raise ForgeNetworkError("private")
        with patch.object(FakeForge, "list_loop_issues", fail):
            data = self.read()
        self.assertNotIn("private", json.dumps(data))
        self.assertEqual([r["coverage"] for r in data["repos"]], ["denied", "offline", "incomplete"])
        self.assertTrue(all(r["coverage"] == "complete" for r in self.read()["repos"]))

    def test_preview_is_single_target_and_does_not_write(self):
        main = init_main_checkout(self.env.root / "new", "new", "https://github.com/team/new.git")
        self.entries[scope.OTHER] = {"local_path": str(self.env.root / "sentinel")}
        self.env.config["forge"] = "github"
        self.env.config["host_terminate_cmd"] = "private-sentinel"
        with patch("xxn_lite_loop.init_wizard.run_doctor", return_value=(1, {
            "checks": [{"name": "config", "ok": False, "error": "private-sentinel"}],
        })):
            result = self.env.cli("desktop", "init-preview", *FLAGS, "--repo-dir", str(main))
        self.assertNotIn("sentinel", json.dumps(result))
        self.assertIn("mode", result["needs_answers"])
        self.assertEqual(result["binding"], "unregistered")
        self.assertFalse(result["doctor_ok"])
        self.assertIn("config", result["diagnostics"])
        self.assertEqual(result["wrote_files"], [])
        self.assertEqual(json.loads((self.env.home / ".loop-config.json").read_text()), self.env.config)
        self.assertFalse((main / ".xxn-loop").exists())

    def test_optional_repo_without_permission_is_not_offline(self):
        self.entries[scope.OTHER] = {"allow_offline": True}
        healthy = self.env.seed(REPO)
        original = FakeForge.list_loop_issues

        def list_issues(forge, repos, *args, **kwargs):
            if repos == [scope.OTHER]:
                raise ForgeAuthError("denied")
            return original(forge, repos, *args, **kwargs)

        with patch.object(FakeForge, "list_loop_issues", list_issues):
            result = self.read()
        self.assertEqual(result["repos"][1]["coverage"], "denied")
        self.assertEqual([i["issue"] for i in result["status"]["issues"]], [healthy])
        for status in [result["status"], result["status"]["summary"]]:
            self.assertEqual(status["incomplete_repos"], [scope.OTHER])
            self.assertFalse(status.get("offline_skipped_repos"))
