"""Read-only retrospective evidence through the desktop CLI."""
import json
import unittest

from gate.tests.fs_fixtures import assert_bytes_unchanged, snapshot_bytes
from gate.tests import test_repo_scope_and_patrol_isolation as scope
from gate.tests.test_desktop_repos import FLAGS
from gate.tests.test_status_json import REPO, TS, _brief_rec, _plan_rec, assert_valid_status_v1
from xxn_lite_loop.retro_preflight import compute_plan_sha256


def report(repo, other):
    item = dict(destination="工程", delivery_mode="issue", proposal="调整提示时机",
                metric_evidence="重复提醒三次", root_cause_category="工程规范与基建",
                fix_layer="工程结构/校验/CI", target=dict(forge_kind="github", host="github.com", repo=repo))
    return dict(v=1, plan_id="round", source_issues=[repo + "#1", other + "#1"],
                items=[dict(item, id=f"R{i}") for i in range(1, 5)])


def examples(state, repo, other):
    plan = report(repo, other)
    key = dict(plan_id=plan["plan_id"], plan_sha256=compute_plan_sha256(plan))
    files = {
        "retro-report": plan,
        "retro-result": dict(key, schema_version=1, dry_run=False, preflight_ok=True, results=[
            dict(id="R1", destination="工程", delivery_mode="issue", execution_status="applied", issue=repo + "#336")]),
        "retro-approval": dict(key, v=1, items=[dict(id="R3", approved=True)]),
        "retro-evidence": dict(key, v=1, item_id="R2", outcome="verified", independent=True, reviewer="独立验收人", evidence="复测只提醒一次"),
    }
    for name, data in files.items():
        (state / (name + ".json")).write_text(json.dumps(data), encoding="utf-8")
    return plan, key


class DesktopRetro(unittest.TestCase):
    def setUp(self):
        self.env = scope.RepoScopeTest()
        self.addCleanup(self.env.doCleanups)
        self.env.setUp()
        self.state = self.env.home / "state"
        self.state.mkdir()

    def read(self, verb="retro-reports", *args):
        return self.env.cli("desktop", verb, *FLAGS, *args)

    def test_increment_holes_and_incomplete_coverage(self):
        marks = self.state / "retro-watermark.json"
        marks.write_text(json.dumps({
            REPO: dict(high_water_issue=80, pending_issues=[76, 79], updated_at=TS, extra="private-body"),
            scope.THIRD: dict(high_water_issue=3, pending_issues=[2], updated_at=TS),
        }), encoding="utf-8")
        original = marks.read_bytes()
        for n in range(1, 86):
            if n in (75, 76, 79, 85):
                ref = self.env.seed(REPO)
                if n != 79:
                    self.env.forge.update_issue(ref, state="closed", labels=["loop", "loop:已结束"])
            else:
                self.env.forge.create_issue(REPO, "普通单", "", scope.OWNER, [])
        self.env.forge.update_issue(self.env.seed(scope.OTHER), state="closed", labels=["loop", "loop:已结束"])
        self.env.forge.inject_fault("list_loop_issues", match_key=scope.THIRD, error="auth")
        data = self.read("retro-inventory")
        self.assertNotIn("private-body", str(data))
        rows = data["inventory"]
        self.assertEqual(rows[REPO]["newly_ended"], [85])
        self.assertEqual(rows[REPO]["late_closed"], [76])
        self.assertEqual(rows[REPO]["suggested_watermark"], dict(high_water_issue=85, pending_issues=[79]))
        self.assertEqual(rows[scope.OTHER]["first_inventory"], [1])
        self.assertEqual(rows[scope.OTHER]["newly_ended"], [])
        self.assertEqual(rows[scope.THIRD]["unobserved_pending"], [2])
        self.assertIsNone(rows[scope.THIRD]["suggested_watermark"])
        self.assertIsNone(rows[scope.THIRD]["late_closed"])
        self.assertEqual(marks.read_bytes(), original)
        marks.write_text("{}", encoding="utf-8")
        self.assertIsNone(self.read("observe")["inventory"][REPO]["first_inventory"])
        marks.write_text("bad", encoding="utf-8")
        self.assertIsNone(self.read("retro-inventory")["inventory"][REPO]["first_inventory"])

    def test_effective_single_receipt_is_independent_of_closure(self):
        receipt = dict(kind="receipt", key="receipt:6#1", stage="6", attempt=1, by="复盘", status="完成",
                       checks=[dict(id="C1", ok=True, evidence="单项依据")], refs=["brief:6#1"])
        ref = self.env.seed(REPO, _plan_rec(retro=True), _brief_rec("6", session="复盘"), receipt)
        second = self.env.seed(REPO)
        for key in [ref, second]:
            self.env.forge.update_issue(key, state="closed", labels=["loop", "loop:已结束"])
        data = self.read("observe", "--include-ended")
        assert_valid_status_v1(data["status"])
        self.assertEqual(data["reviews"], {ref: {"result": "完成", "key": "receipt:6#1"}})
        self.assertNotIn("单项依据", str(data))

    def test_notes_and_unreadable_files(self):
        path = self.state / "retro-notes.md"
        def notes():
            return self.read("retro-reports", "--include-content")["notes"]
        self.assertEqual(notes()["file"]["state"], "不存在")
        path.touch()
        self.assertEqual(notes()["file"]["state"], "空文件")
        path.write_text(f"- 全局原文\n- 窗口异常 {REPO}#2\n", encoding="utf-8")
        before = path.read_bytes()
        self.assertEqual([r["refs"] for r in notes()["rows"]], [[], [REPO + "#2"]])
        self.assertNotIn("全局原文", str(self.read()))
        self.assertEqual(before, path.read_bytes())
        path.write_bytes(b"\xff")
        self.assertEqual(notes()["file"]["state"], "不可读")
        path.unlink()
        path.mkdir()
        self.assertEqual(notes()["file"]["state"], "不可读")

    def test_exact_plan_item_and_version(self):
        plan, key = examples(self.state, REPO, scope.OTHER)
        path = self.state / "retro-report.json"
        before = snapshot_bytes(path)
        index = self.read()
        self.assertNotIn("调整提示时机", str(index))
        sha = key["plan_sha256"]
        self.assertEqual(index["reports"][0]["plan_sha256"], sha)
        def read_one():
            return self.read("retro-report", "--plan-sha256", sha)
        loaded = read_one()["reports"][0]
        assert_bytes_unchanged(path, before)
        self.assertEqual(loaded["refs"], plan["source_issues"])
        a, b, c, d = loaded["items"]
        self.assertEqual(a["targetRef"], REPO + "#336")
        self.assertNotIn("verified", a)
        self.assertIn("复测只提醒一次", b["verified"])
        self.assertTrue(c["confirmed"])
        self.assertNotIn("confirmed", d)
        plan["items"][0]["proposal"] += "更新"
        (self.state / "retro-report.json").write_text(json.dumps(plan), encoding="utf-8")
        self.assertEqual(read_one()["reports"], [])
        updated = self.read("retro-reports", "--include-content")["reports"][0]
        self.assertFalse(any({"confirmed", "verified", "targetRef"} & i.keys() for i in updated["items"]))

    def test_unrelated_unsafe_and_unproven(self):
        _, key = examples(self.state, REPO, scope.OTHER)
        path = self.state / "retro-result.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["dry_run"] = True
        path.write_text(json.dumps(data), encoding="utf-8")
        (self.state / "retro-evidence.json").write_text(json.dumps(dict(key, v=1, item_id="R2",
            outcome="verified", reviewer="作者", evidence="只有目标")), encoding="utf-8")
        (self.state / "retro-other-report.json").write_text(json.dumps(report("zz-sentinel/one", "zz-sentinel/two")), encoding="utf-8")
        (self.state / "retro-report-broken.json").write_text("zz-sentinel", encoding="utf-8")
        content = self.read("retro-reports", "--include-content")
        self.assertNotIn("zz-sentinel", str(content))
        self.assertNotIn("targetRef", str(content))
        self.assertNotIn("verified", str(content))
        self.env.config["owner"] = "another"
        self.assertNotIn("调整提示时机", str(self.read("retro-reports", "--include-content", "--identity", content["identity"])))

    def test_links_do_not_read_another_directory(self):
        outside = self.env.root / "other"
        outside.mkdir()
        examples(outside, REPO, scope.OTHER)
        try:
            (self.state / "retro-report.json").symlink_to(outside / "retro-report.json")
            (self.state / "retro-notes.md").symlink_to(outside / "retro-report.json")
        except OSError as exc:
            self.skipTest(str(exc))
        content = self.read("retro-reports", "--include-content")
        self.assertEqual(content["reports"], [])
        self.assertEqual(content["notes"]["file"]["state"], "不可读")
        self.assertNotIn("调整提示时机", str(content))

    def test_delivery_and_bundle_do_not_imply_verification(self):
        plan, _ = examples(self.state, REPO, scope.OTHER)
        plan["items"][0].update(delivery_mode="branch_pr")
        plan["items"][0]["target"]["target_branch"] = "feature"
        (self.state / "retro-report.json").write_text(json.dumps(plan), encoding="utf-8")
        key = dict(plan_id=plan["plan_id"], plan_sha256=compute_plan_sha256(plan))
        result = dict(key, schema_version=1, dry_run=False, preflight_ok=True, results=[
            dict(id="R1", destination="工程", delivery_mode="branch_pr",
                 execution_status="prepared_bundle", bundle_path="bundle.json")])
        delivered = dict(key, v=1, item_id="R3", outcome="delivered", evidence="交付记录 #18")
        (self.state / "retro-result.json").write_text(json.dumps(result), encoding="utf-8")
        (self.state / "retro-evidence.json").write_text(json.dumps(delivered), encoding="utf-8")
        items = self.read("retro-reports", "--include-content")["reports"][0]["items"]
        self.assertIn("bundle", items[0])
        self.assertIn("交付记录", items[2]["delivered"])
        self.assertFalse(any("verified" in i for i in items))
