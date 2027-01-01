import json
import os
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from gate.cli_worker import REPO_ROOT, scrub_hermetic_env
from gate.tests import test_repo_scope_and_patrol_isolation as scope
from gate.tests.test_desktop_repos import FLAGS
from gate.tests.test_status_json import (
    FakeForge, REPO, _brief_rec, _design_rec, _plan_rec, _run_rec, assert_status_matches_next,
    assert_valid_status_v1,
)
from gate.tests.test_two_tier_concurrency import CONFIRM
from xxn_lite_loop.host_sessions import FileHostSessionStore
from xxn_lite_loop.http_etag_cache import CachedHttpEntry, current_etag_cache_scope


class DesktopObserve(unittest.TestCase):
    def setUp(self):
        self.env = scope.RepoScopeTest()
        self.addCleanup(self.env.doCleanups)
        self.env.setUp()
        self.env.config["groups"] = {"A": [REPO], "B": [scope.OTHER]}
        self.prefs = self.env.home / "preferences.yaml"
        self.host = self.env.home / "host-sessions.json"

    def ready(self, repo, *extra, repos=None):
        return self.env.seed(repo, _design_rec(1), _plan_rec(), _run_rec(), CONFIRM, *extra, repos=repos)

    def observe(self, *args):
        data = self.env.cli("desktop", "observe", *FLAGS, *args)
        assert_valid_status_v1(data["status"])
        return data["status"], data["observation"]

    def test_unbound_observe_cold_start_skips_unused_backends_and_tools(self):
        ref = self.env.seed(REPO)
        self.env.forge.save()
        config = self.env.root / "config.json"
        config.write_text(json.dumps(self.env.config), encoding="utf-8")
        env = scrub_hermetic_env(os.environ)
        env.update(PYTHONPATH=str(REPO_ROOT / "src"), XXN_LOOP_HOME=str(self.env.home),
                   LOOP_CONFIG=str(config), LOOP_STORE=str(self.env.forge.path))
        probe = (
            "import sys\n"
            "from xxn_lite_loop.cli import main\n"
            "rc = main()\n"
            "print(*sys.modules, file=sys.stderr)\n"
            "sys.exit(rc)"
        )
        result = subprocess.run([sys.executable, "-c", probe, "desktop", "observe", *FLAGS],
                                cwd=self.env.root, env=env, capture_output=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([i["issue"] for i in json.loads(result.stdout)["status"]["issues"]], [ref])
        unused = {"forge_github", "forge_gitlab", "init_wizard", "doctor", "desktop_verification",
                  "desktop_preview", "desktop_yaml", "retro_preflight"}
        self.assertEqual(set(result.stderr.split()) & {"xxn_lite_loop." + m for m in unused}, set())

    def test_follow_requires_current_host_identity(self):
        start = dict(kind="follow", key="follow:开始:1", by="搭档", action="开始", group="chat", mode="external")
        brief = dict(_brief_rec("跟进", session="跟进", refs=[start["key"]]), follow_mode="external")
        claim = dict(kind="claim", key="claim:跟进#1:1", by="跟进", stage="跟进", attempt=1,
                     refs=[brief["key"]], brief=brief["key"], repo=REPO, mode="light", seq=1)
        ref = self.ready(REPO, start, brief, claim)
        other = self.ready(scope.OTHER, start)
        for age, mode, identity, expected in [
            (0, "external", ref, "外部已接手"), (0, "native", ref, "接手未核实"),
            (0, "external", other, "接手未核实"), (45, "external", ref, "接手未核实")]:
            entry = dict(state="running", follow_mode=mode, fq_claim_id=identity + ":" + claim["key"])
            self.host.write_text(json.dumps(dict(v=1, trusted=True, sessions={ref + ":" + brief["key"]: entry},
                updated_at=(datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat())), encoding="utf-8")
            rows = self.env.cli("desktop", "observe", *FLAGS)["follow"]
            self.assertEqual(rows[ref]["state"], expected, rows)
            self.assertEqual(rows[ref]["actual_mode"], "external" if expected == "外部已接手" else None)
            self.assertEqual(rows[other]["state"], "等待接手")
            self.assertNotIn("claim:", json.dumps(rows, ensure_ascii=False))

    def test_legacy_two_briefs_retire_individually(self):
        first = dict(kind="follow", key="follow:开始:1", by="搭档", action="开始", group="chat")
        second = dict(first, key="follow:开始:2")
        stop = dict(first, key="follow:停:3", action="停")
        ref = self.ready(REPO, first, _brief_rec("跟进", session="跟进", refs=[first["key"]]),
                         second, _brief_rec("跟进", 2, session="跟进", refs=[second["key"]]), stop)
        def status():
            return self.env.cli("desktop", "observe", *FLAGS)["follow"][ref]["state"]
        self.assertEqual(status(), "冲突待回收")
        actions = self.env.cli("next", "--issue", ref, "--json")["actions"]
        stops = [a for a in actions if a["type"] == "结束会话"]
        self.assertEqual({a["attempt"] for a in stops}, {1, 2})
        (self.env.home / "roles" / "调度").mkdir(exist_ok=True)
        for action in stops:
            res = self.env.cli("stop", "--action", action["key"], cwd=self.env.home / "roles" / "调度")
            self.assertTrue(res["stopped"])
        self.assertEqual(status(), "已停跟")

    def test_same_round_occupancy_follow_and_queue(self):
        self.prefs.write_text("""concurrency:
  max_mainline_sessions: 2
  max_group_mainline_sessions: 1
  max_follow_sessions: 1
models:
  stage: fallback
  delivery:
    - model: first
      use: 开发
    - model: second
""", encoding="utf-8")
        toggle = {"kind": "follow", "key": "follow:开始:1", "by": "搭档", "action": "开始", "group": "chat"}
        ref = self.ready(REPO, _brief_rec("3.1"), toggle, _brief_rec("跟进", session="跟进", refs=["follow:开始:1"]),
                         repos=[REPO, scope.OTHER])
        for unit in ("3.1", "跟进"):
            self.env.forge.set_session(f"{ref}:brief:{unit}#1", state="running")
        waiting = self.ready(scope.OTHER, toggle)
        candidate = self.ready(scope.THIRD)
        status, obs = self.observe()
        assert_status_matches_next(status, self.env.cli("next", "--json"))
        self.assertEqual(obs["main"], 1)
        self.assertEqual(obs["follow"], 1)
        self.assertEqual(obs["group_used"], {"g:A": 1, "g:B": 1})
        self.assertEqual(obs["limits"]["max_mainline_sessions"], 2)
        self.assertEqual([(s["issue"], s["unit"], s["buckets"]) for s in obs["occupied"]],
                         [(ref, "3.1", ["g:A", "g:B"]), (ref, "跟进", [])])
        items = {i["issue"]: i for i in status["issues"]}
        self.assertEqual([a["type"] for a in items[candidate]["pending_actions"]], ["开会话"])
        self.assertEqual({w["unit"]: w["why"] for w in items[waiting]["waiting"]},
                         {"跟进": "等名额", "3.1": "等名额（工程组 B 并发已达上限 1/1）"})
        self.assertEqual([c["model"] for c in obs["models"]["delivery"]["candidates"]], ["first", "second"])
        self.assertEqual(obs["models"]["follow"]["source"], "宿主默认")
        self.assertEqual(obs["models"]["planning"]["source"], "沿用 stage")
        self.prefs.write_text("models:\n  stage: changed\n", encoding="utf-8")
        updated, now = self.observe("--include-ended")
        self.assertEqual(now["models"]["delivery"]["candidates"], [{"model": "changed"}])
        self.assertEqual(updated["issues"][0]["plan"], items[ref]["plan"])
        self.assertTrue(updated["filter"]["include_ended"])

    def test_host_only_and_unattributed_are_distinct_even_without_limits(self):
        ref = self.ready(REPO)
        for issue in (ref, "unknown/repo#44"):
            self.env.forge.set_session(f"{issue}:brief:3.1#1", state="running")
        status, obs = self.observe()
        self.assertEqual(status["issues"][0]["active_sessions"], [])
        self.assertEqual(obs["main"], 1)
        self.assertTrue(obs["occupied"][0]["host_only"])
        self.assertEqual(obs["host"]["unassigned"], 1)
        self.assertNotIn("unknown/repo", json.dumps(obs))
        self.prefs.write_text("concurrency:\n  max_mainline_sessions: 1\n", encoding="utf-8")
        other = self.ready(scope.THIRD)
        status, obs = self.observe()
        assert_status_matches_next(status, self.env.cli("next", "--json"))
        self.assertEqual(next(i for i in status["issues"] if i["issue"] == other)["waiting"][0]["why"], "等名额")

    def test_snapshot_age_and_read_only(self):
        ref = self.ready(REPO, _brief_rec("3.1"))
        cooldown = self.env.home / "state/patrol-prescreen-state.json"
        cooldown.parent.mkdir(exist_ok=True)
        cooldown.write_bytes(b"{}")
        before = cooldown.stat().st_mtime_ns
        original = FakeForge.list_loop_issues
        def read(forge, repos, *args, **kwargs):
            cache = current_etag_cache_scope()
            cache.put("a" * 64, CachedHttpEntry("tag", b"[]", {}))
            return original(forge, repos, *args, **kwargs)
        for age, trusted, state, fresh in [(5, True, "running", True), (45, True, "running", False),
                                           (301, True, "unknown", False), (-65, True, "unknown", False),
                                           (5, False, "unknown", False)]:
            with self.subTest(age=age, trusted=trusted):
                self.host.write_text(json.dumps({
                    "v": 1, "updated_at": (datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat(),
                    "trusted": trusted, "sessions": {f"{ref}:brief:3.1#1": {"state": "running"}},
                }), encoding="utf-8")
                with patch.object(FakeForge, "list_loop_issues", read), \
                        patch.object(FileHostSessionStore, "try_refresh_external_snapshot", side_effect=AssertionError):
                    status, obs = self.observe()
                self.assertEqual(status["issues"][0]["active_sessions"][0]["host_state"], state)
                self.assertEqual(obs["host"]["trusted"], state == "running")
                self.assertEqual(obs["host"]["expired"], age == 301)
                self.assertEqual(obs["host"]["fresh_for_stop"], fresh)
                self.assertEqual(obs["main"], 1)
        self.assertFalse((self.env.home / "cache/http-etag").exists())
        self.assertEqual((cooldown.read_bytes(), cooldown.stat().st_mtime_ns), (b"{}", before))
        self.assertEqual(list(cooldown.parent.glob("*prescreen*")), [cooldown])

    def test_idle_does_not_clear_user_wait(self):
        ask = {"kind": "ask", "key": "ask:入口:3.1:p0:r1", "by": "调度", "stage": "3.1",
               "attempt": 1, "topic": "确认开工", "refs": ["plan:v1"]}
        self.env.seed(REPO, _design_rec(1), _plan_rec(confirm={"确认开工": "开"}), _run_rec(), ask)
        status, obs = self.observe()
        self.assertTrue(status["summary"]["idle"])
        self.assertFalse(status["summary"]["patrol_needed"])
        self.assertEqual(status["summary"]["waiting_user_issues"], 1)
        self.assertEqual(obs["occupied"], [])

    def test_desktop_dispatch_and_wait_counterexamples(self):
        self.prefs.write_text("""models:
  stage:
    - model: first
      use: primary
    - model: second
""", encoding="utf-8")
        ref = self.ready(REPO)
        status, obs = self.observe()
        dispatch = self.env.cli("next", "--json")
        assert_status_matches_next(status, dispatch)
        action = next(a for a in dispatch["actions"] if a["issue"] == ref)
        role = obs["models"]["delivery"]

        def check_order(candidates):
            self.assertEqual(candidates, action["model_candidates"], "delivery candidate order")
            self.assertEqual(candidates[0]["model"], action["model"])

        self.assertEqual(role["source"], "沿用 stage")
        with self.assertRaisesRegex(AssertionError, "delivery candidate order"):
            check_order(role["candidates"][::-1])
        check_order(role["candidates"])

        self.prefs.write_text("concurrency:\n  max_mainline_sessions: 1\n", encoding="utf-8")
        self.env.forge.set_session(f"{ref}:brief:3.1#1", state="running")
        blocked = self.ready(scope.OTHER)
        status, _ = self.observe()
        dispatch = self.env.cli("next", "--json")
        assert_status_matches_next(status, dispatch)
        row = next(i for i in status["issues"] if i["issue"] == blocked)

        def check_wait(item):
            self.assertEqual([(w["unit"], w["why"]) for w in item["waiting"]],
                             [("3.1", "等名额")], "3.1 waiting rule")
            self.assertFalse(item["pending_actions"])

        with self.assertRaisesRegex(AssertionError, "3.1 waiting rule"):
            check_wait(dict(row, waiting=[dict(row["waiting"][0], why="等待用户确认")]))
        check_wait(row)
