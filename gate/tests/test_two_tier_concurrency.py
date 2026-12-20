"""TE-2..4: exercise scheduling through the same CLI and fake forge as scoped patrol."""

import unittest
from unittest.mock import patch

from gate.checker.indep_checker import check_after_next
from gate.tests import test_repo_scope_and_patrol_isolation as scope
from gate.tests.test_status_json import (
    OWNER, REPO, FakeForge, _brief_rec, _design_rec, _plan_rec, _run_rec, _stopped_rec,
    assert_status_matches_next, assert_valid_status_v1,
)
from xxn_lite_loop.action_recheck import _recheck_action
from xxn_lite_loop.engine import loop_next
from xxn_lite_loop.forge import ForgeNetworkError
from xxn_lite_loop.schema import ValidationError

WEB = scope.OTHER
DOCS = scope.THIRD
SHARED = "team/shared"
TOOLS = "misc/tools"
CONFIRM = {
    "kind": "confirm", "key": "confirm:自动:确认开工:ask:入口:3.1:p0:r1", "by": "偏好",
    "stage": "3.1", "decision": "同意", "refs": ["plan:v1"],
}


class TwoTierConcurrencyTest(unittest.TestCase):
    def setUp(self):
        self.env = scope.RepoScopeTest()
        self.addCleanup(self.env.doCleanups)
        self.env.setUp()
        self.cli = self.env.cli
        self.env.config.update(
            repos=[REPO, WEB, DOCS, SHARED, TOOLS],
            groups={"A": [REPO, SHARED], "B": [WEB, SHARED], "C": [DOCS]},
        )

    def limits(self, **values):
        yaml = "concurrency:\n" + "".join(f"  {key}: {value}\n" for key, value in values.items())
        (self.env.home / "preferences.yaml").write_text(yaml, encoding="utf-8")
        return {**self.env.config, **values}

    def ready(self, repo, *extra, repos=None):
        return self.env.seed(repo, _design_rec(1), _plan_rec(), _run_rec(), CONFIRM, *extra, repos=repos)

    def views(self, *flags):
        nxt = self.cli("next", "--json", *flags)
        status = self.cli("status", "--json", *flags)
        assert_status_matches_next(status, nxt)
        return nxt, {item["issue"]: item for item in status["issues"]}

    def test_fifo_skips_full_group_and_counts_running_and_new_once(self):
        self.limits(max_group_mainline_sessions=2, max_mainline_sessions=5)
        running = self.ready(REPO, _brief_rec("3.1"), repos=[REPO, REPO.upper(), SHARED])
        self.env.forge.set_session(f"{running}:brief:3.1#1", state="running")
        a2, a3 = self.ready(REPO), self.ready(REPO)
        b2, shared = self.ready(WEB), self.ready(SHARED)
        c1, c2, extra = self.ready(DOCS), self.ready(DOCS), self.ready(TOOLS)
        nxt, items = self.views()
        self.assertEqual({a["issue"] for a in nxt["actions"] if a["type"] == "开会话"}, {a2, b2, c1, c2})
        self.assertEqual(items[running]["repos"], [REPO, SHARED])
        for ref, reason in (
            (a3, "工程组 A 并发已达上限 2/2"),
            (shared, "工程组 A、工程组 B 并发已达上限 2/2"),
            (extra, "全机主线并发已达上限 5/5"),
        ):
            self.assertEqual(items[ref]["waiting"][0]["why"], f"等名额（{reason}）")
            self.assertEqual(items[ref]["current_unit"]["status"], "pending_open")

    def test_history_retains_old_stage_repo_but_not_workdir_paths(self):
        plan = _plan_rec()
        plan["stages"][0]["repo"] = WEB.upper()
        running = self.env.seed(DOCS, _design_rec(1), plan, _run_rec(),
                                dict(_brief_rec("3.1"), workdir=["some/path"]), _plan_rec(2))
        self.env.forge.set_session(f"{running}:brief:3.1#1", state="running")
        target = self.ready(SHARED)
        self.limits(max_group_mainline_sessions=1)
        status = self.cli("status", "--json")
        assert_valid_status_v1(status)
        items = {i["issue"]: i for i in status["issues"]}
        self.assertEqual(items[running]["plan"]["version"], 2)
        self.assertEqual(items[running]["repos"], [DOCS, WEB.upper()])
        self.assertEqual(items[target]["waiting"][0]["why"], "等名额（工程组 B 并发已达上限 1/1）")

    def test_rework_waits_for_group(self):
        self.limits(max_group_mainline_sessions=1)
        self.ready(REPO)
        unit = "裁决:receipt:3.1#1"
        target = self.ready(REPO, _brief_rec("3.1"), {
            "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1"], "status": "卡住", "reason": "卡住",
            "checks": [{"id": "C1", "ok": False, "evidence": "需要返工"}],
        }, _stopped_rec("3.1"), _brief_rec(unit, session="裁决", refs=["receipt:3.1#1"]), {
            "kind": "ruling", "key": f"ruling:{unit}#1", "by": "裁决", "stage": unit, "attempt": 1,
            "refs": [f"brief:{unit}#1"], "outcome": "返工", "instructions": "修复后重交",
        }, _stopped_rec(unit))
        nxt, items = self.views("--issue", target)
        self.assertEqual([(w["unit"], w["attempt"], w["why"]) for w in nxt["waiting"]],
                         [("3.1", 2, "等名额（工程组 A 并发已达上限 1/1）")])
        self.assertEqual(items[target]["current_unit"]["status"], "pending_open")

    def test_scope_projects_full_queue_and_passes_independent_checker(self):
        cfg = self.limits(max_group_mainline_sessions=1, max_mainline_sessions=2)
        first = self.ready(WEB)
        shared = self.ready(SHARED)
        single = self.ready(TOOLS, repos=[TOOLS.upper()])
        second = self.ready(TOOLS)
        last = self.ready(REPO)
        full, items = self.views()
        self.assertEqual({a["issue"] for a in full["actions"]}, {first, single})
        self.assertEqual(items[shared]["waiting"][0]["why"], "等名额（工程组 B 并发已达上限 1/1）")
        self.assertEqual(items[second]["waiting"][0]["why"], f"等名额（单仓 {TOOLS} 并发已达上限 1/1）")
        self.assertEqual(items[last]["waiting"][0]["why"], "等名额（全机主线并发已达上限 2/2）")
        check_after_next(self.env.forge, self.env.home, OWNER, None, full, config=cfg)
        for flags, refs in (
            (("--issue", last), {last}), (("--issue", second), {second}), (("--issue", shared), {shared}),
            (("--repo", TOOLS), {single, second}), (("--repo", REPO), {last}),
            (("--group", "A"), {last, shared}),
        ):
            with self.subTest(flags=flags):
                nxt, scoped = self.views(*flags)
                self.assertEqual(scoped, {ref: items[ref] for ref in refs})
                for field in ("actions", "waiting"):
                    self.assertEqual(nxt[field], [a for a in full[field] if a["issue"] in refs])
                filt = flags[1] if flags[0] == "--issue" else refs
                check_after_next(self.env.forge, self.env.home, OWNER, filt, nxt, config=cfg)

    def test_group_only_recheck_and_patrol_scan_external_primary(self):
        self.ready(DOCS, repos=[DOCS, REPO])
        target = self.ready(REPO)
        flags = ("--issue", target)
        key = self.cli("next", *flags)["actions"][0]["key"]
        self.assertIn(key, [r.get("action_key") for r in self.cli("patrol", "--dry-run", *flags)["reminders"]])
        cfg = self.limits(max_group_mainline_sessions=1)
        self.assertEqual(_recheck_action(self.env.forge, cfg, key, write_log=self.env.log)[0], "已失效")
        for args in (flags, ("--repo", REPO), ("--group", "A")):
            self.assertEqual(self.views(*args)[0]["actions"], [])
            self.assertEqual(self.cli("patrol", "--dry-run", *args)["reminders"], [])

    def test_incomplete_repo_pauses_open_even_with_only_group_limit(self):
        target = self.ready(REPO)
        original = FakeForge.list_loop_issues

        def faulty(forge, repos, *args, **kwargs):
            if DOCS in repos:
                raise ForgeNetworkError("unavailable")
            return original(forge, repos, *args, **kwargs)

        with patch.object(FakeForge, "list_loop_issues", faulty):
            for extra in ({}, {"max_mainline_sessions": 3}):
                self.limits(max_group_mainline_sessions=1, **extra)
                nxt, _ = self.views("--issue", target)
                self.assertEqual(nxt["actions"], [])
                self.assertEqual(nxt["waiting"][0]["on"], "搭档")
                self.assertIn(f"兄弟仓（{DOCS}）查询失败，并发名额暂不可核实", nxt["waiting"][0]["why"])
                report = self.cli("patrol", "--dry-run", "--issue", target)
                self.assertEqual(report["incomplete_repos"], [DOCS])

    def test_follow_pool_stays_independent_and_keeps_legacy_reason(self):
        self.limits(max_group_mainline_sessions=1, max_mainline_sessions=2, max_follow_sessions=1)
        toggle = {"kind": "follow", "key": "follow:开始:1", "by": "搭档", "action": "开始", "group": "chat"}
        first = self.ready(REPO, toggle, _brief_rec("跟进", session="跟进", refs=["follow:开始:1"]))
        self.env.forge.set_session(f"{first}:brief:跟进#1", state="running")
        second = self.ready(WEB, toggle)
        nxt, items = self.views()
        self.assertEqual({(a["issue"], a["unit"]) for a in nxt["actions"]}, {(first, "3.1"), (second, "3.1")})
        self.assertEqual([(w["unit"], w["why"]) for w in items[second]["waiting"]], [("跟进", "等名额")])

    def test_runtime_rejects_invalid_or_excessive_group_limit(self):
        for value in (False, True, 0, -1, 1.5, "1", [], {}, 3):
            with self.subTest(value=value), self.assertRaisesRegex(ValidationError, "max_group_mainline_sessions"):
                loop_next([], dict(self.env.config, max_mainline_sessions=2, max_group_mainline_sessions=value))
