"""TE-1..5. Run with uv run --locked python -m unittest gate.tests.test_verification_history."""
import json
import tempfile
from pathlib import Path

from gate.scenarios.run_scenarios import (
    FULL_DESIGN_MD, OWNER, REPO, ROLE_PARTNER, ROLE_SCHED, Harness, InProcessCliRunner,
    _confirm_md, _receipt_done_md, _receipt_stuck_md, _run_md,
)
from gate.tests.fs_fixtures import snapshot_bytes
from gate.tests.verification_fixtures import EXTRA, FIXTURE, STAGES, VerificationFixture, plan, report
from xxn_lite_loop.engine import fold_issue, render_brief_body
from xxn_lite_loop.engine.policies import is_unit_done, latest_valid_mainline_confirm
from xxn_lite_loop.schema import ValidationError, parse_comment_record


class VerificationHistory(VerificationFixture):
    def test_te1_reopen_preserves_original_runs(self):
        self.start()
        self.replan(redo=["4", "5"])
        tip = self.land(self.open(), FIXTURE)
        check = self.open()
        self.assertEqual(check["key"], "brief:4#2")
        self.assertEqual([c["verify_from"] for c in check["done_when"] if isinstance(c, dict)
                          and c["id"].startswith("TE-")], ["receipt:4#1"] * 2)

        rows = {"TE-1": "复用|receipt:4#1|扫码未变", "TE-2": "复用|receipt:4#1|导出未变"}
        self.reject(check, report(_receipt_done_md("通过"), rows))
        rows["CHANGE-1"] = f"实跑|{tip}|执行夹具测试通过"
        self.submit(check, report(_receipt_done_md("通过"), rows))
        self.assertEqual(self.open()["key"], "brief:5#1")

    def test_te2_unfinished_verification_does_not_cover_merges(self):
        for stuck in (False, True):
            with self.subTest(stuck=stuck):
                self.start()
                self.replan()
                self.land(self.open(), "TE-1|扫码")
                verify = self.open()
                if stuck:
                    self.submit(verify, _receipt_stuck_md("卡住"))
                without_four = EXTRA[:2] if stuck else [*EXTRA[:2], STAGES[-1]]
                self.assertTrue(self.preview(plan(without_four, version=3))["estimate"]["gaps"])
                self.replan(without_four, version=3)
                if not stuck:
                    self.h.stop_delivered(verify["fq_key"])
                result = self.h.next(self.issue)
                self.assertFalse(result["actions"], result)
                self.assertIn("恢复阶段 4", result["waiting"][0]["why"])
                refused = self.h.cli("close", "--all-steps", "--issue", self.issue, "--result", "完成",
                                     "--reason", "删除不能跳验", cwd_role=ROLE_PARTNER, expect_ok=False)
                self.assertEqual(refused.returncode, 1)

    def submit_standalone(self):
        delivery = self.open()
        self.submit(delivery, report(_receipt_done_md(), {
            "impact": "TE-2|影响导出", "TE-1": "实跑|B|扫码通过", "TE-2": "实跑|B|导出通过"}))

    def test_te2_latest_delivery_by_merge_order(self):
        self.start()
        without_four = [*EXTRA[:2], STAGES[-1]]
        self.replan(without_four)
        self.submit_standalone()
        self.h.drain_merge_auto_confirm(self.issue, "3.2")
        self.assertEqual(self.h.next(self.issue)["actions"][0]["unit"], "5")
        self.replan(EXTRA, ["3.1"], 3)
        self.land(self.open(), "TE-1|扫码")
        self.replan(without_four, version=4)
        result = self.h.next(self.issue)
        self.assertFalse(result["actions"], result)
        self.assertIn("恢复阶段 4", result["waiting"][0]["why"])

    def test_te2_late_merge_cannot_cover_intervening_delivery(self):
        self.start()
        route = [*EXTRA[:2], STAGES[-1]]
        self.replan(route)
        self.submit_standalone()
        self.replan(EXTRA, ["3.1"], 3)
        self.land(self.open(), "TE-1|扫码")
        self.h.drain_merge_auto_confirm(self.issue, "3.2")
        with self.subTest(entry="preview"):
            gaps = self.preview(plan(route, version=4))["estimate"]["gaps"]
            self.assertTrue(any("恢复阶段 4" in gap for gap in gaps), gaps)
        self.replan(route, version=4)
        with self.subTest(entry="next"):
            result = self.h.next(self.issue)
            self.assertFalse(result["actions"], result)
            self.assertIn("恢复阶段 4", result["waiting"][0]["why"])
        self.replan(EXTRA[:2], version=5)
        refused = self.h.cli("close", "--all-steps", "--issue", self.issue, "--result", "完成",
                             "--reason", "旧交付不能覆盖中途合入", cwd_role=ROLE_PARTNER, expect_ok=False)
        self.assertEqual(refused.returncode, 1, refused)
        self.assertIn("恢复阶段 4", refused.stderr)

    def test_te2_late_merge_after_verification_redo_requires_fresh_run(self):
        for stuck in (False, True):
            with self.subTest(stuck=stuck):
                self.start()
                route = [*EXTRA[:2], STAGES[-1]]
                self.replan(route)
                self.submit_standalone()
                self.replan(STAGES, ["4"], 3)
                if stuck:
                    self.submit(self.open(), _receipt_stuck_md("卡住"))
                self.replan(route, version=4)
                self.h.drain_merge_auto_confirm(self.issue, "3.2")
                result = self.h.next(self.issue)
                self.assertFalse(result["actions"], result)
                self.assertIn("恢复阶段 4", result["waiting"][0]["why"])
                self.replan(route, ["3.2"], 5)
                self.submit_standalone()
                self.h.drain_merge_auto_confirm(self.issue, "3.2", attempt=2)
                self.assertEqual(self.h.next(self.issue)["actions"][0]["unit"], "5")

    def test_te2_implicit_retest(self):
        for stages, initial in ((STAGES, ["3.1"]), (EXTRA, [])):
            for release in ([], ["5"]):
                with self.subTest(stages=stages, redo=initial + release):
                    self.start()
                    self.replan(stages, initial + release)
                    self.land(self.open(), "TE-1|扫码重试")
                    self.assertEqual(self.h.next(self.issue)["actions"][0]["unit"], "4")
                    status = json.loads(self.h.cli("status", "--issue", self.issue, "--json").stdout)["issues"][0]
                    self.assertEqual(status["current_unit"]["id"], "4")
                    closed = self.h.cli("close", "--all-steps", "--issue", self.issue, "--result", "完成",
                                        "--reason", "不能跳验", cwd_role=ROLE_PARTNER, expect_ok=False)
                    self.assertEqual(closed.returncode, 1, closed)
                    check = self.open()
                    self.assertEqual(check["key"], "brief:4#2")
                    self.assertEqual([c["verify_from"] for c in check["done_when"][1:]], ["", "receipt:4#1"])

    def test_te2_dropping_verification_cannot_cover_new_delivery(self):
        self.start()
        self.replan()
        self.land(self.open(), "TE-1|扫码")
        route = [*EXTRA[:2], STAGES[-1]]
        estimate = self.preview(plan(route, version=3))["estimate"]
        self.assertIn("恢复阶段 4", estimate["gaps"][0])
        self.replan(route, version=3)
        result = self.h.next(self.issue)
        self.assertFalse(result["actions"])
        self.assertIn("恢复阶段 4", result["waiting"][0]["why"])

    def test_te2_old_mainline_permission(self):
        self.start()
        h = self.h
        h.update_config(repos_config={REPO: {"allow_mainline_merge": True}})
        h.forge.reload()
        branch = h.forge.get_issue(self.issue)["merged_prs"]["3.1#1"]["base_branch"]
        project = h.forge.data["repos"][REPO]
        project.update(default_branch="main", mainline_enforced=True, mainline_pr_required_ci={"build": "pass"},
                       branch_heads={"main": "a" * 40, branch: self.a}, ancestry={self.a: ["a" * 40]})
        h.forge.save()
        h.require_mainline_evidence = True
        self.submit(self.open(), _receipt_done_md())
        ask, = h.next(self.issue)["actions"]
        key = h.execute_action(ask)["ask_key"]
        confirm = dict(decision="同意", delegate_merge=True, targets=ask["targets"], refs=[key], answer="同意合并")
        h.record("confirm", self.issue, f"---\n{json.dumps(confirm, ensure_ascii=False)}\n---\n确认", cwd_role=ROLE_PARTNER)
        _, answer = latest_valid_mainline_confirm(fold_issue(self.data(), OWNER))
        self.assertTrue(answer["delegate_merge"])
        self.assertIn(self.a, str(answer["targets"]))
        self.assertNotEqual(h.forge.data["repos"][REPO]["branch_heads"]["main"], self.a)
        self.replan(redo=["5"])
        tip = self.land(self.open(), "TE-1|扫码重试")
        h.forge.reload()
        project = h.forge.data["repos"][REPO]
        project["branch_heads"][branch] = tip
        project["ancestry"][tip] = [self.a, "a" * 40]
        h.forge.save()
        self.assertIsNone(latest_valid_mainline_confirm(fold_issue(self.data(), OWNER)))
        before = snapshot_bytes(h.store)
        refused = h.cli("merge", "--mainline", "--issue", self.issue, "--repo", REPO, "--json",
                        cwd_role=ROLE_SCHED, expect_ok=False)
        self.assertEqual(refused.returncode, 1, refused)
        self.assertEqual(snapshot_bytes(h.store), before)
        self.submit(self.open(), _receipt_done_md("通过"))
        release = self.open()
        self.assertEqual(release["key"], "brief:5#2")
        self.submit(release, _receipt_done_md())
        new_ask, = h.next(self.issue)["actions"]
        self.assertIn(tip, str(new_ask["targets"]))

    def test_te3_only_reopen(self):
        self.start()
        self.replan(STAGES, ["5"])
        self.assertEqual(self.h.next(self.issue)["actions"][0]["unit"], "5")
        self.replan(STAGES, ["4"], 3)
        verify = self.open()
        self.assertEqual(verify["key"], "brief:4#2")
        self.assertEqual([c["verify_from"] for c in verify["done_when"][1:]], ["receipt:4#1"] * 2)

    def test_te3_merge_while_reporting_or_waiting(self):
        for waiting in (False, True):
            with self.subTest(waiting=waiting):
                self.start()
                self.replan(STAGES, ["4"])
                verify = self.open()
                md = _receipt_done_md("通过")
                if waiting:
                    md = type(md)(md.replace("status: 完成", 'status: 待确认\nquestion: "确认？"\n'
                                             'options: ["确认", "再核对"]\nafter_confirm: 完成'))
                self.submit(verify, md)
                if waiting:
                    key = self.h.execute_action(self.h.next(self.issue)["actions"][0])["ask_key"]
                    self.h.record("confirm", self.issue, _confirm_md(choice="确认"), refs=[key], cwd_role=ROLE_PARTNER)
                self.replan(EXTRA, version=3)
                self.land(self.open(), "TE-1|扫码")
                data = self.data()
                # Replay the same ledger with delivery/answer arriving after B.
                keys = ({"confirm:ask:回执提问:4#2"} if waiting else {"receipt:4#2", "stopped:brief:4#2"})
                last = data["comments"][-1]["id"]
                for c in data["comments"]:
                    if (parse_comment_record(c) or {}).get("key") in keys:
                        last += 1
                        c["id"] = last
                data["comments"].sort(key=lambda c: c["id"])
                folded = fold_issue(data, OWNER)
                self.assertFalse(folded.corrupted)
                self.assertFalse(is_unit_done(folded, "4"))
                self.assertEqual(folded.unit_attempts["4"][2].late_delivery, not waiting)
                self.assertIn("receipt:4#2", folded.by_key)

    def test_te4_failure_does_not_fall_back(self):
        self.start()
        self.replan(STAGES, ["4"])
        verify = self.open()
        problem = dict(pid="P1", triage="修", state="待修", baseline=self.a, body="扫码超时")
        md = report(_receipt_done_md("有问题", problems=[problem]), {
            "TE-1": "扫码超时", "TE-2": "复用|receipt:4#1|导出未变"}).replace("TE-1, ok: true", "TE-1, ok: false")
        self.submit(verify, md)
        projected = self.preview(plan(STAGES, ["4"], 3))["estimate"]
        self.assertEqual([r["decision"] for r in projected["items"]], ["必验", "可复用"])
        self.replan(STAGES, ["4"], 3)
        self.assertEqual(self.h.next(self.issue)["actions"][0]["unit"], "3.修-B1")

    def test_te4_two_merges_and_expansion(self):
        self.start()
        self.replan(redo=["3.1"])
        self.land(self.open(), "TE-1|扫码")
        self.land(self.open(), "TE-2|间接影响导出")
        verify = self.open()
        self.assertEqual([c["verify_from"] for c in verify["done_when"][1:]], ["", ""])
        self.submit(verify, _receipt_done_md("通过"))
        for version in (3, 4):
            self.replan(EXTRA, ["3.1"], version)
            tip = self.land(self.open(), "TE-1|仅扫码")
            verify = self.open()
            self.assertEqual(verify["done_when"][2]["verify_from"], "receipt:4#2")
            if version == 3:
                self.submit(verify, _receipt_done_md("通过"))
        self.submit(verify, report(_receipt_done_md("通过"), {
            "TE-1": f"实跑|{tip}|扫码成功", "TE-2": f"扩验|间接依赖|{tip}|导出成功"}))
        estimate = self.preview(plan(EXTRA, ["4"], 5))["estimate"]
        self.assertEqual(estimate["items"][1]["source"], "receipt:4#4")
        self.assertEqual(estimate["items"][1]["source_baseline"], tip)

    def test_te5_missing_and_disordered_witness(self):
        self.start()
        self.replan(redo=["3.1"])
        self.land(self.open(), "TE-1|扫码")
        self.land(self.open(), FIXTURE)
        for key in ("baseline_tip_sha", "after_comment_id"):
            data = self.data()
            witness = data["merged_prs"]["3.1#2"]
            if key == "after_comment_id":
                witness[key] = data["merged_prs"]["3.1#1"][key]
            else:
                del witness[key], witness["landed_sha"]
            folded = fold_issue(data, OWNER)
            self.assertFalse(folded.corrupted)
            with self.assertRaises(ValidationError):
                render_brief_body(folded, "阶段", "4", 2, [])

    def test_te5_multiple_repositories(self):
        self.h = Harness(Path(self.enterContext(tempfile.TemporaryDirectory())), "multi",
                         cli_worker=InProcessCliRunner())
        sub = "org/child"
        h = self.h
        h.update_config(repos=[REPO, sub], baseline_anchors={REPO: "a" * 40, sub: "a" * 40})
        design = FULL_DESIGN_MD.replace(f"- 主仓：{REPO}", f"- 主仓：{REPO}\n- 参与仓：{sub}")
        self.issue = h.new_issue("跨仓复验", f"---\nrepos: [{REPO}, {sub}]\n---\n{design}")
        h.record_design(self.issue, design)
        self.replan(STAGES, version=1)
        h.record("run", self.issue, _run_md("on"), cwd_role=ROLE_PARTNER)
        self.land(self.open())
        self.submit(self.open(), _receipt_done_md("通过"))
        self.replan(STAGES, ["3.1"])
        self.land(self.open(), "TE-1|扫码")
        draft = plan(EXTRA, ["3.1"], 3).replace('id: "3.2"', f'id: "3.2"\n    repo: {sub}')
        h.record("plan", self.issue, draft, cwd_role=ROLE_PARTNER)
        tip = self.land(self.open(), "无业务影响|文档|只改帮助|核对示例")
        child = self.open()
        h.forge.reload()
        h.forge.set_pr(self.issue, "3.2#1", pr_id="PR #3.2#1", repo=sub, head="b" * 40,
                       head_branch=child["branch"], base_branch=child["baseline_branch"], required_ci={"build": "pass"})
        other = self.land(child, "TE-2|导出")
        check = self.open()
        expected = ",".join(sorted([f"{REPO}={tip}", f"{sub}={other}"]))
        self.assertEqual([c["verify_from"] for c in check["done_when"][1:3]], ["", ""])
        self.assertEqual([c["verify_at"] for c in check["done_when"][1:]], [expected] * 3)
        head = self.data()["prs"]["3.2#1"]["head"]
        self.reject(check, report(_receipt_done_md("通过"), {
            c["id"]: f"实跑|{head}|使用错误版本" for c in check["done_when"][1:]}))
