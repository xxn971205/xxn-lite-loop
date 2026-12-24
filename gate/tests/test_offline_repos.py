"""Global reads, explicit targets and cross-group quota probes through the CLI."""

import json
import unittest
from unittest.mock import patch

from gate.tests import test_repo_scope_and_patrol_isolation as scope
from gate.tests.test_status_json import (
    REPO, FakeForge, _brief_rec, _design_rec, _plan_rec, _run_rec, assert_valid_status_v1,
)
from gate.tests.test_two_tier_concurrency import CONFIRM
from xxn_lite_loop import action_recheck
from xxn_lite_loop.config_schema import validate_repos_config_flags
from xxn_lite_loop.forge import ForgeNetworkError
from xxn_lite_loop.schema import ValidationError

PRIVATE = scope.THIRD
READS = (("status", "--json"), ("status",), ("next", "--json"), ("patrol", "--dry-run"), ("help", "--json"))


class OfflineReposTest(unittest.TestCase):
    def setUp(self):
        self.env = scope.RepoScopeTest()
        self.addCleanup(self.env.doCleanups)
        self.env.setUp()
        self.cli = self.env.cli
        self.config = self.env.config
        self.config["groups"]["Private"] = [PRIVATE]
        self.flags = {}
        self.config["repos_config"] = {PRIVATE.upper(): self.flags}

    def limits(self):
        (self.env.home / "preferences.yaml").write_text(
            "concurrency:\n  max_mainline_sessions: 1\n  max_group_mainline_sessions: 1\n", encoding="utf-8"
        )

    def offline(self, *repos):
        original = FakeForge.list_loop_issues

        def listing(forge, batch, *args, **kwargs):
            if set(batch).intersection(repos):
                raise ForgeNetworkError("offline")
            return original(forge, batch, *args, **kwargs)

        return patch.object(FakeForge, "list_loop_issues", listing)

    def test_global_reads_preserve_healthy_results_and_report_failures(self):
        ref = self.env.seed(REPO, _design_rec(1), _plan_rec(), _run_rec(), CONFIRM)
        with self.offline(PRIVATE):
            for cmd in READS:
                with self.subTest(cmd=cmd):
                    out = self.cli(*cmd)
                    if cmd == ("status",):
                        self.assertIn("incomplete_repos", self.env.stderr)
                        self.assertIn(PRIVATE, self.env.stderr)
                        self.assertEqual([i["issue"] for i in out], [ref])
                        continue
                    self.assertEqual(out["incomplete_repos"], [PRIVATE])
                    self.assertNotIn("offline_skipped_repos", out)
                    if cmd[0] == "status":
                        assert_valid_status_v1(out)
                        self.assertEqual([i["issue"] for i in out["issues"]], [ref])
                        self.assertEqual(out["summary"]["incomplete_repos"], [PRIVATE])
                    elif cmd[0] == "next":
                        self.assertEqual(out["actions"][0]["issue"], ref)
                    elif cmd[0] == "help":
                        self.assertTrue(out["status_available"])
                        self.assertIn(ref, json.dumps(out))
                    else:
                        self.assertFalse(out["patrol_should_stop"])

    def test_all_failed_and_explicit_targets(self):
        ref = self.env.seed(PRIVATE)
        self.flags["allow_offline"] = True
        with self.offline(*self.config["repos"]):
            for cmd in READS:
                with self.subTest(cmd=cmd):
                    self.cli(*cmd, rc=3)
        self.limits()
        with self.offline(PRIVATE), patch.object(FakeForge, "get_issue", side_effect=ForgeNetworkError("offline")):
            for cmd in READS:
                for flags in (("--issue", ref), ("--repo", PRIVATE), ("--group", "Private")):
                    if cmd[0] == "help" and flags[0] != "--issue":
                        continue
                    with self.subTest(cmd=cmd, flags=flags):
                        self.cli(*cmd, *flags, rc=3)

    def test_isolate_hydration_without_excusing_invalid_data(self):
        ref = self.env.seed(REPO)
        failed = self.env.seed(PRIVATE)
        self.flags["allow_offline"] = True
        original = action_recheck.hydrate_issue_prs

        for error, field in ((ForgeNetworkError, "offline_skipped_repos"), (ValidationError, "incomplete_repos")):
            def hydrate(forge, issue, *args, **kwargs):
                if issue["ref"] == failed:
                    raise error("cannot hydrate")
                return original(forge, issue, *args, **kwargs)

            with self.subTest(error=error), patch.object(action_recheck, "hydrate_issue_prs", hydrate):
                st = self.cli("status", "--json")
                self.assertEqual([item["issue"] for item in st["issues"]], [ref])
                self.assertEqual(st[field], [PRIVATE])
                self.assertEqual([item["issue"] for item in self.cli("status")], [ref])
                self.assertIn(field, self.env.stderr)
                if error is ForgeNetworkError:
                    self.cli("next", "--issue", failed, rc=3)

    def test_patrol_failure_after_listing_and_all_optional(self):
        failed = self.env.seed(PRIVATE)
        original = FakeForge.get_issue

        def get(forge, ref):
            if ref == failed:
                raise ForgeNetworkError("offline")
            return original(forge, ref)

        with patch.object(FakeForge, "get_issue", get):
            for cmd in (("patrol", "--dry-run"), ("patrol",)):
                with self.subTest(cmd=cmd):
                    self.flags["allow_offline"] = False
                    report = self.cli(*cmd)
                    self.assertFalse(report["patrol_should_stop"])
                    self.assertEqual(report["incomplete_repos"], [PRIVATE])
                    self.flags["allow_offline"] = True
                    report = self.cli(*cmd)
                    self.assertTrue(report["patrol_should_stop"])
                    self.assertEqual(report["offline_skipped_repos"], [PRIVATE])
                    self.cli(*cmd, "--group", "Private", rc=3)
        self.config.update(repos=[PRIVATE], groups={})
        with self.offline(PRIVATE):
            self.assertEqual(self.cli("next")["offline_skipped_repos"], [PRIVATE])
            self.flags["allow_offline"] = False
            self.cli("next", rc=3)
            self.cli("patrol", "--dry-run", rc=3)

    def test_allow_offline_is_boolean(self):
        for bad in ("true", 1, None, []):
            self.flags["allow_offline"] = bad
            with self.subTest(value=bad), self.assertRaisesRegex(ValidationError, "allow_offline"):
                validate_repos_config_flags(self.config)
        self.cli("status", "--json", rc=1)
        self.assertIn("allow_offline", self.env.stderr)

    def test_cross_group_quota_and_patrol(self):
        self.limits()
        self.flags["allow_offline"] = True
        with self.offline(PRIVATE):
            self.assertTrue(self.cli("patrol", "--dry-run")["patrol_should_stop"])
            self.assertEqual(self.cli("help", "--json")["offline_skipped_repos"], [PRIVATE])
            ref = self.env.seed(REPO, _design_rec(1), _plan_rec(), _run_rec(), CONFIRM)
            for flags in ((), ("--group", "Apps"), ("--issue", ref)):
                with self.subTest(flags=flags):
                    st = self.cli("status", "--json", *flags)
                    assert_valid_status_v1(st)
                    nxt = self.cli("next", "--json", *flags)
                    patrol = self.cli("patrol", "--dry-run", *flags)
                    for obj in (st, st["summary"], nxt, patrol):
                        self.assertEqual(obj["offline_skipped_repos"], [PRIVATE])
                        self.assertFalse(obj.get("incomplete_repos"))
                    self.assertEqual(nxt["actions"][0]["type"], "开会话")
                    self.assertEqual(st["issues"][0]["pending_actions"][0]["type"], "开会话")
                    self.assertFalse(patrol["patrol_should_stop"])
            self.flags["allow_offline"] = False
            nxt = self.cli("next", "--json")
            self.assertEqual(nxt["actions"], [])
            self.assertIn("名额暂不可核实", nxt["waiting"][0]["why"])
        self.flags["allow_offline"] = True
        self.env.seed(PRIVATE, _design_rec(1), _plan_rec(), _run_rec(), _brief_rec("3.1"))
        online = self.cli("status", "--json")
        self.assertNotIn("offline_skipped_repos", online)
        self.assertNotIn("offline_skipped_repos", online["summary"])
        self.assertEqual(len(online["issues"]), 2)
        self.assertFalse(self.cli("next", "--group", "Apps")["actions"])
