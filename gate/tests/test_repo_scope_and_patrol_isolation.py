import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from gate.tests.test_status_json import (
    OWNER, REPO, FakeForge, JsonlWriteLogStore, _add_rec, _brief_rec, _design_rec,
    _intake_rec, _plan_rec, _run_rec, assert_valid_status_v1,
)
from gate.checker.indep_checker import check_after_next
from gate.tests.claim_git_helpers import init_offline_repo, run_git
from xxn_lite_loop import loop
from xxn_lite_loop.action_recheck import _recheck_action
from xxn_lite_loop.forge import ForgeAuthError, ForgeNetworkError

OTHER = "team/web"
THIRD = "misc/docs"


class RepoScopeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "loop-home"
        self.patrol = self.home / "roles/巡检"
        self.patrol.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}))
        os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
        os.environ.pop("XXN_LOOP_HOST_SESSIONS", None)
        self.config = {"owner": OWNER, "repos": [REPO, OTHER, THIRD], "groups": {"Apps": [REPO.upper(), OTHER]}}
        self.forge = FakeForge(self.root / "forge.json")
        self.log = JsonlWriteLogStore(path=self.home / "write-log.jsonl")
        self.old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()

    def seed(self, repo, *records, repos=None):
        ref = self.forge.create_issue(repo, repo, "body", OWNER, ["loop"])["ref"]
        for rec in (dict(_intake_rec(), repos=repos or [repo]), *records):
            if rec["kind"] == "design":
                rec = dict(rec, hash=hashlib.sha256(b"body").hexdigest()[:12])
            _add_rec(self.forge, ref, dict(rec, at=self.old))
        return ref

    def cli(self, *args, rc=0, cwd=None):
        cfg = self.home / ".loop-config.json"
        cfg.write_text(json.dumps(self.config), encoding="utf-8")
        self.forge.save()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.chdir(cwd or self.patrol), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            actual = loop.main(["--store", str(self.forge.path), "--config", str(cfg), *args])
        self.stderr = err.getvalue()
        self.assertEqual(actual, rc, (out.getvalue(), err.getvalue()))
        self.forge.refresh()
        return json.loads(out.getvalue()) if out.getvalue() else None

    def test_scoped_reads_and_patrol(self):
        ref = self.seed(REPO, repos=[REPO, THIRD])
        other = self.seed(OTHER)
        self.seed(THIRD)
        main, _ = init_offline_repo(self.root, "api", remote_url=f"https://github.com/{REPO}.git")
        self.config["repos_config"] = {REPO: {"local_path": str(main)}}
        self.forge.set_session("role:调度", state="running", role="调度", context_pct=95, issue_scope=[other])
        original = FakeForge.list_loop_issues
        calls = []

        def capture(forge, repos, *args, **kwargs):
            calls.extend(repos)
            return original(forge, repos, *args, **kwargs)

        with patch.object(FakeForge, "list_loop_issues", capture):
            st = self.cli("status", "--json", "--repo", ".", cwd=main)
            assert_valid_status_v1(st)
            self.assertEqual(st["filter"]["repos"], [REPO])
            self.assertEqual(st["issues"][0]["repos"], [REPO, THIRD])
            self.assertEqual(st["incomplete_repos"], [])
            self.assertEqual(st["summary"]["incomplete_repos"], [])
            self.assertEqual([i["issue"] for i in self.cli("status", "--repo", REPO)], [ref])
            self.assertEqual([w["issue"] for w in self.cli("next", "--repo", REPO.upper())["waiting"]], [ref])
            report = self.cli("patrol", "--dry-run", "--repo", REPO)
            self.assertEqual(report["reminders"], [])
            self.assertIs(report["patrol_should_stop"], True)
            self.assertNotIn(other, json.dumps(report))
            self.assertEqual(set(calls), {REPO})
        self.assertTrue(any(r["type"] == "management_context_high"
                            for r in self.cli("patrol", "--group", "Apps", "--dry-run")["reminders"]))
        group = self.cli("status", "--group", "apps", "--json")
        assert_valid_status_v1(group)
        self.assertEqual(group["filter"], {"issue": None, "include_ended": False, "group": "Apps"})
        self.assertEqual({i["issue"] for i in group["issues"]}, {ref, other})
        repeated = self.cli("status", "--json", "--repo", OTHER, "--repo", f"{REPO},{OTHER}")
        self.assertEqual(len(repeated["issues"]), 2)
        all_status = self.cli("status", "--json")
        self.assertEqual(all_status["filter"], {"issue": None, "include_ended": False})
        self.assertEqual(len(all_status["issues"]), 3)
        self.cli("retro", "metrics", "--group", "apps", "--issue", f"{THIRD}#1", "--json", rc=1)
        self.cli("next", "--group", "missing", rc=1)
        self.cli("patrol", "--repo", REPO, "--issue", other, rc=1)
        self.cli("status", "--repo", ".", cwd=self.root, rc=1)
        self.config["groups"]["bad"] = ["unknown/repo"]
        self.cli("status", "--group", "bad", rc=1)

    def test_current_repo_tracks_participating_checkout(self):
        self.seed(REPO)
        other = self.seed(OTHER)
        legacy = self.home / "work/team+api-1/3.1#1/team+web"
        legacy.mkdir(parents=True)
        main, _ = init_offline_repo(self.root, "web", remote_url=f"https://github.com/{OTHER}.git")
        wt = self.root / "linked"
        run_git(main, "worktree", "add", "--detach", str(wt), "HEAD")
        self.cli("status", "--repo", ".", cwd=wt, rc=1)
        marker = Path(run_git(wt, "rev-parse", "--absolute-git-dir").stdout.strip()) / "xxn-loop.json"
        marker.write_text(json.dumps({
            "v": 1, "claim_id": "claim:3.1#1:1", "brief_key": "brief:3.1#1",
            "issue_ref": f"{REPO}#1", "unit_id": "3.1", "attempt": 1, "role": "阶段", "repo": OTHER,
        }), encoding="utf-8")
        for cwd in (legacy, wt):
            self.assertEqual(self.cli("next", "--repo", ".", cwd=cwd)["waiting"][0]["issue"], other)

    def test_upgrade_checks_stage_and_live_brief_repos_before_join(self):
        from gate.self_host_upgrade import SELF_REPO, check_status_window
        from gate.tests.test_self_host_upgrade import _make_status_runner

        self.config["repos"].append(SELF_REPO)
        plan = _plan_rec()
        plan["stages"][0]["repo"] = SELF_REPO
        stage = self.seed(REPO, _design_rec(1), plan, _run_rec(), _brief_rec("3.1"))
        brief = self.seed(OTHER, _design_rec(1), _plan_rec(), _run_rec(),
                          dict(_brief_rec("3.1"), repos=[OTHER, SELF_REPO]))
        for ref in (stage, brief):
            with self.subTest(ref=ref):
                status = self.cli("status", "--json", "--issue", ref)
                assert_valid_status_v1(status)
                self.assertEqual(status["summary"]["active_session_count"], 1)
                runner = _make_status_runner(stdout=json.dumps(status))
                allowed, reasons = check_status_window(self.root / "loop", runner=runner)
                self.assertFalse(allowed, status["issues"][0]["repos"])
                self.assertIn(ref, " ".join(reasons))
                self.assertIn(SELF_REPO, status["issues"][0]["repos"])

    def test_target_query_failure_does_not_report_idle(self):
        self.seed(REPO)
        (self.home / "preferences.yaml").write_text("concurrency:\n  max_follow_sessions: 1\n", encoding="utf-8")
        for error, rc in ((ForgeNetworkError, 3), (ForgeAuthError, 1)):
            for flags in (("--repo", REPO.upper()), ("--group", "Apps")):
                with self.subTest(error=error, flags=flags), patch.object(
                    FakeForge, "list_loop_issues", side_effect=error("unavailable")
                ):
                    self.assertIsNone(self.cli("next", *flags, rc=rc))
                    self.assertIsNone(self.cli("status", "--json", *flags, rc=rc))

    def test_management_telemetry_preserves_live_fields_and_scope(self):
        from xxn_lite_loop.host_sessions import FileHostSessionStore

        path = self.home / "host-sessions.json"
        path.write_text(json.dumps({
            "v": 1, "trusted": True, "updated_at": datetime.now(timezone.utc).isoformat(),
            "max_age_seconds": 300,
            "sessions": {
                "role:调度": {"state": "running", "context_pct": 95},
                "role:巡检": {"state": "exited", "context_pct": 90},
            },
            "management_sessions": {
                "role:调度": {"role": "scheduler", "issue_scope": [f"{REPO}#1"], "turns": 5},
                "role:巡检": {"role": "patrol", "state": "running", "context_pct": 99},
                "partner": {"role": "partner", "state": "running", "context_pct": 85,
                            "issue_scope": f"{THIRD}#1"},
            },
        }), encoding="utf-8")
        with patch.object(FakeForge, "query_sessions", FileHostSessionStore(path).query_sessions):
            for flags, expected in (
                ((), {"role:调度": 95, "partner": 85}),
                (("--group", "Apps"), {"role:调度": 95}),
                (("--repo", THIRD), {"partner": 85}),
            ):
                with self.subTest(flags=flags):
                    report = self.cli("patrol", "--dry-run", *flags)
                    self.assertEqual({r["session_key"]: r["context_pct"] for r in report["reminders"]}, expected)

    def test_global_quota_and_recheck(self):
        self.old = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
        target = self.seed(REPO, _design_rec(1), _plan_rec(), _run_rec(), {
            "kind": "confirm", "key": "confirm:自动:确认开工:ask:入口:3.1:p0:r1", "by": "偏好",
            "stage": "3.1", "decision": "同意", "refs": ["plan:v1"],
        })
        other = self.seed(OTHER, _design_rec(1), _plan_rec(), _run_rec(), _brief_rec("3.1"))
        self.forge.set_session(f"{other}:brief:3.1#1", state="running")
        key = self.cli("next", "--json", "--repo", REPO)["actions"][0]["key"]
        (self.home / "preferences.yaml").write_text("concurrency:\n  max_mainline_sessions: 1\n", encoding="utf-8")
        cfg = dict(self.config, max_mainline_sessions=1)
        nxt = self.cli("next", "--json", "--repo", REPO)
        self.assertEqual(nxt["actions"], [])
        self.assertEqual([(w["issue"], w["why"]) for w in nxt["waiting"]], [(target, "等名额")])
        check_after_next(self.forge, self.home, OWNER, {target}, nxt, config=cfg)
        self.assertEqual(_recheck_action(self.forge, cfg, key, write_log=self.log)[0], "已失效")
        report = self.cli("patrol", "--repo", REPO, "--dry-run")
        self.assertNotIn(other, json.dumps(report))
        self.assertFalse(report["reminders"], report)
        self.assertFalse(report["patrol_should_stop"])
        both = self.cli("patrol", "--group", "Apps", "--issue", target, "--dry-run")
        self.assertFalse(both["reminders"], both)
        self.assertNotIn(other, json.dumps(both))
        original = FakeForge.list_loop_issues

        def faulty(forge, repos, *args, **kwargs):
            if THIRD in repos:
                raise ForgeNetworkError("unavailable")
            return original(forge, repos, *args, **kwargs)

        with patch.object(FakeForge, "list_loop_issues", faulty):
            status = self.cli("status", "--json", "--repo", REPO)
            self.assertEqual(status["incomplete_repos"], [THIRD])
            self.assertEqual(status["issues"][0]["pending_actions"], [])
            self.assertIn("名额暂不可核实", self.cli("next", "--repo", REPO)["waiting"][0]["why"])

            report = self.cli("patrol", "--repo", REPO, "--dry-run", "--prescreen", "--force")
            self.assertEqual(report["incomplete_repos"], [THIRD])
            self.assertEqual(report["reminders"], [])
            self.assertIs(report["patrol_should_stop"], False)
            self.assertNotIn({"group": "lifecycle", "kind": "patrol_should_stop"}, report["prescreen"]["keys"])

    def test_prescreen_migrates_and_keeps_independent_cooldowns(self):
        state = self.home / "state/patrol-prescreen-state.json"
        state.parent.mkdir(exist_ok=True)
        previous = {"last_wake_at": datetime.now(timezone.utc).isoformat(),
                    "keys": [{"group": "lifecycle", "kind": "patrol_should_stop"}]}
        state.write_text(json.dumps(dict(previous, v=1)), encoding="utf-8")
        args = ("patrol", "--dry-run", "--prescreen")
        self.cli(*args, "--repo", REPO)
        self.cli(*args, "--group", "Apps")
        self.cli(*args, "--repo", OTHER)
        self.cli(*args, "--repo", REPO.upper(), rc=10)
        self.cli(*args, rc=10)
        data = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(data["v"], 2)
        self.assertEqual(data["scopes"]["global"], previous)
        self.assertEqual(len(data["scopes"]), 4)

    def test_paused_asks_are_handed_off_without_periodic_reminders(self):
        ask = {"kind": "ask", "key": "ask:入口:3.1:p0:r1", "by": "调度", "stage": "3.1",
               "attempt": 1, "topic": "确认开工", "refs": ["plan:v1"]}
        records = (_design_rec(1), _plan_rec(confirm={"确认开工": "开"}), _run_rec(), ask)
        ref = self.seed(REPO, *records, _run_rec("off", 2))
        self.seed(OTHER, *records)
        report = self.cli("patrol", "--dry-run")
        self.assertEqual([r["issue"] for r in report["reminders"]], [f"{OTHER}#1"])
        self.assertIn(ref, [w["issue"] for w in report["partner_handoff_user_waits"]])
        self.old = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
        self.seed(REPO, *records, _run_rec("off", 2))
        self.seed(REPO)
        self.assertEqual(self.cli("patrol", "--repo", REPO)["reminders"], [])

    def test_paused_corruption_and_stop_failure_keep_their_bells(self):
        ref = self.seed(REPO, _design_rec(1), _plan_rec(), _run_rec(), _brief_rec("3.1"), _run_rec("off", 2))
        tag = f"stop-fail:{ref}:3.1#1"
        _add_rec(self.forge, ref, {
            "kind": "bell", "key": f"bell:{tag}", "by": "调度", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1"], "to": "搭档", "for": tag, "at": self.old,
        })
        self.forge.set_session(f"{ref}:brief:3.1#1", state="running")
        broken = self.seed(OTHER, _run_rec("off"))
        self.forge.add_comment(broken, "<!-- loop:v1\n{bad}\n-->", author=OWNER, created_at=self.old)
        report = self.cli("patrol", "--dry-run", "--group", "Apps")
        self.assertTrue(any(tag in r.get("ref", "") for r in report["reminders"]), report)
        self.assertTrue(any(r.get("issue") == broken for r in report["reminders"]), report)
