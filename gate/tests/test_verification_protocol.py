"""TE-6..10. Run with uv run --locked python -m unittest gate.tests.test_verification_protocol
gate.tests.test_delivery_handoff.TestDeliveryHandoff.test_retest_requires_item_evidence_before_writing
"""
import json
import tempfile
from pathlib import Path

from gate.scenarios.run_scenarios import (
    FULL_DESIGN_MD, OWNER, REPO, ROLE_PARTNER, Harness, InProcessCliRunner, _receipt_done_md,
    _receipt_stuck_md, scenario_a9,
)
from gate.tests.verification_fixtures import EXTRA, FIXTURE, STAGES, VerificationFixture, plan, report, workdir
from xxn_lite_loop.engine import fold_issue, render_brief_body
from xxn_lite_loop.engine.policies import is_unit_done
from xxn_lite_loop.schema import ValidationError, parse_comment_record, render_record_comment
from xxn_lite_loop.yaml_frontmatter import parse_record_file_content


class VerificationProtocol(VerificationFixture):
    def test_te10_ended_history_retains_unchecked_changes(self):
        for result, impact in (("暂停", FIXTURE), ("放弃", "TE-1|扫码")):
            with self.subTest(result=result):
                self.start()
                if result == "暂停":
                    self.replan(STAGES, ["4"])
                    self.submit(self.open(), _receipt_stuck_md())
                    ruling = self.open()
                    self.h.submit_ruling(ruling["fq_key"], "---\noutcome: 放行\ninstructions: 本次放行\n---\n核对",
                                         workdir=workdir(ruling))
                    self.assertTrue(self.preview()["current"]["authorizations"])
                self.replan(EXTRA, version=3)
                self.land(self.open(), impact)
                before = self.preview()["current"]
                self.h.cli("close", "--issue", self.issue, "--result", result, "--reason", "保留现场",
                           "--all-steps", cwd_role=ROLE_PARTNER)
                self.assertEqual(self.preview()["state"], "denied")
                after = self.preview(None, "--include-ended")["current"]
                self.assertEqual([m["unit"] for m in after["merges"]], ["3.1#1", "3.2#1"])
                self.assertEqual(after["authorizations"], [])
                self.assertEqual(after["items"], before["items"])
                self.assertEqual(after["change_checks"], before["change_checks"])
                self.assertFalse(self.h.next(self.issue)["actions"])

    def test_te6_design_change(self):
        self.start()
        design = FULL_DESIGN_MD.replace("| TE-2 |", "| TE-3 | 下载 | 选择导出 | 文件可打开 | 单测 | AC-2 |\n| TE-2 |")
        self.h.record_design(self.issue, design)
        self.replan(STAGES, ["4"])
        result = self.preview()["current"]
        self.assertFalse(result["gaps"])
        self.assertEqual(result["counts"]["required"], 3)
        self.assertEqual(result["counts"]["reusable"], 0)

    def test_te6_full_retest(self):
        self.start()
        for version, mode in enumerate(("核心", "不明", "全量"), 2):
            self.replan(STAGES, ["3.1"], version)
            self.land(self.open(), mode + "|覆盖范围变化")
            verify = self.open()
            self.assertEqual([c["verify_from"] for c in verify["done_when"][1:]], ["", ""])
            self.submit(verify, _receipt_done_md("通过"))
        draft = plan(STAGES, ["4"], 5).replace('id: "4"', 'id: "4"\n    full_retest: true')
        self.h.record("plan", self.issue, draft, cwd_role=ROLE_PARTNER)
        self.assertEqual([c["verify_from"] for c in self.open()["done_when"][1:]], ["", ""])

    def test_te7_change_checks(self):
        self.start()
        self.replan([*EXTRA[:2], ("3.3", "构建"), *STAGES[1:]], ["3.1"])
        delivery = self.open()
        self.h.ensure_pr(self.issue, "3.1#2")
        for bad in ("无业务影响|测试|仅夹具|fixture.py", "无业务影响|测试|仅夹具|通过", "无业务影响|测试||跑单测", "无业务影响|文档|只改注释|", "无业务影响|路径|只改注释|核文档",
                    "TE-9|不存在", "TE-1,TE-1|重复", "TE-1|"):
            self.reject(delivery, report(_receipt_done_md(), {"impact": bad}))
        self.land(delivery, FIXTURE)
        self.land(self.open(), "无业务影响|文档|只改帮助文本|核对帮助")
        tip = self.land(self.open(), "无业务影响|构建|仅日志路径|构建并对比产物")
        verify = self.open()
        self.assertEqual([c["id"] for c in verify["done_when"][3:]], ["CHANGE-1", "CHANGE-2", "CHANGE-3"])
        rows = {te: f"扩验|产物影响待核|{tip}|执行验证通过" for te in ("TE-1", "TE-2")}
        rows.update({f"CHANGE-{n}": f"实跑|{tip}|核对差异并执行检查通过" for n in range(1, 4)})
        md = report(_receipt_done_md("通过"), rows)
        self.reject(verify, md.replace("CHANGE-1, ok: true", "CHANGE-1, ok: false"))
        self.submit(verify, md)
        self.replan([*EXTRA[:2], ("3.3", "构建"), *STAGES[1:]], ["4"], 3)
        self.assertEqual(len(self.open()["done_when"]), 3)

    def test_te8_user_override(self):
        self.h = Harness(Path(self.enterContext(tempfile.TemporaryDirectory())), "A9", cli_worker=InProcessCliRunner())
        scenario_a9(self.h)
        self.issue = REPO + "#1"
        current = self.preview()["current"]
        self.assertEqual(current["authorizations"][0]["source"], "confirm:ask:验证未过:receipt:4#1")
        self.assertEqual(current["authorizations"][0]["unit"], "4#1")
        self.assertFalse(self.preview(plan([("4", "验证")], ["4"]))["estimate"]["authorizations"])

    def test_te8_ruling(self):
        self.start()
        self.replan(STAGES, ["4"])
        self.submit(self.open(), _receipt_stuck_md())
        ruling = self.open()
        self.h.submit_ruling(ruling["fq_key"], "---\noutcome: 放行\ninstructions: 本轮限域放行\n---\n已核对范围", workdir=workdir(ruling))
        current = self.preview()["current"]
        self.assertEqual(current["authorizations"][0]["unit"], "4#2")
        self.assertTrue(all(i["execution"] == "未测" for i in current["items"]))
        self.replan(EXTRA, version=3)
        self.land(self.open(), "TE-2|导出")
        self.assertFalse(self.preview()["current"]["authorizations"])

    def test_te9_void_original_run(self):
        for mode in ("复用", "在途", "扩验"):
            with self.subTest(mode=mode):
                self.start()
                self.replan(redo=["5"])
                tip = self.land(self.open(), "TE-1|扫码")
                verify = self.open()
                self.assertEqual(verify["done_when"][2]["verify_from"], "receipt:4#1")
                if mode == "复用":
                    self.submit(verify, _receipt_done_md("通过"))
                elif mode == "扩验":
                    self.submit(verify, report(_receipt_done_md("通过"), {
                        "TE-1": f"实跑|{tip}|扫码通过", "TE-2": f"扩验|核对依赖|{tip}|导出成功"}))
                cid = fold_issue(self.data(), OWNER).comment_id_by_key["receipt:4#1"]
                self.h.record("void", self.issue, f"---\ncomment: {cid}\nreason: 误测作废\n---\n误测作废",
                              refs=["receipt:4#1"], cwd_role=ROLE_PARTNER)
                folded = fold_issue(self.data(), OWNER)
                self.assertNotIn("receipt:4#1", folded.by_key)
                self.assertFalse(folded.corrupted)
                self.assertFalse(folded.unit_attempts["4"][2].late_delivery)
                self.assertEqual(is_unit_done(folded, "4"), mode == "扩验")
                result = self.preview()
                self.assertEqual(result["state"], "ready")
                items = result["current"]["items"]
                if mode == "扩验":
                    self.assertEqual(items[1]["execution"], "扩验")
                    self.assertEqual(self.h.next(self.issue)["actions"][0]["unit"], "5")
                    continue
                self.assertEqual(items[1]["decision"], "必验")
                if mode == "在途":
                    # The independent checker predates this stop condition. Exercise the product CLI directly.
                    stop, = json.loads(self.h.cli("next", "--issue", self.issue, "--json").stdout)["actions"]
                    self.assertEqual(stop["type"], "结束会话")
                    self.h.execute_action(stop)
                else:
                    self.assertEqual(items[0]["source"], "receipt:4#2")
                self.assertEqual(self.open()["key"], "brief:4#3")

    def test_te9_legacy_summary_and_missing_landing(self):
        self.start()
        data = self.data()
        for key in ("prs", "merged_prs"):
            data[key].clear()
        folded = fold_issue(data, OWNER)
        self.assertFalse(folded.corrupted)
        self.assertFalse(is_unit_done(folded, "4"))
        with self.assertRaises(ValidationError):
            render_brief_body(folded, "阶段", "4", 2, [])
        data = self.data()
        for c in data["comments"]:
            rec = parse_comment_record(c)
            if rec and rec["key"] == "brief:4#1":
                rec.pop("verification")
                rec["done_when"] = ["验收通过"]
                c["body"] = render_record_comment(data["title"], rec, "原验收")
            if rec and rec["key"] == "receipt:4#1":
                rec["checks"] = [r for r in rec["checks"] if r["id"] == "C1"]
                c["body"] = render_record_comment(data["title"], rec, "总体验收通过")
        folded = fold_issue(data, OWNER)
        self.assertFalse(folded.corrupted)
        self.assertFalse(is_unit_done(folded, "4"))
        self.assertIn("receipt:4#1", folded.by_key)

    def test_te9_reject_wrong_source_and_bad_replay(self):
        self.start()
        self.replan(redo=["5"])
        tip = self.land(self.open(), "TE-1|扫码重试")
        check = self.open()
        rows = {"TE-1": f"实跑|{tip}|扫码成功", "TE-2": "复用|receipt:4#1|仅改扫码"}
        for key, value in (("TE-1", rows["TE-2"]), ("TE-1", f"实跑|{self.a}|旧版"),
                           ("TE-2", "复用|receipt:4#9|错轮"), ("C9", "额外检查")):
            self.reject(check, report(_receipt_done_md("通过"), {**rows, key: value}))
        self.submit(check, report(_receipt_done_md("通过"), rows))
        data = self.data()
        self.assertFalse(fold_issue(data, OWNER).corrupted)
        for c in data["comments"]:
            rec = parse_comment_record(c)
            if rec and rec["key"] == check["key"]:
                rec["done_when"][1]["verify_from"] = "receipt:4#1"
                c["body"] = render_record_comment(data["title"], rec, "伪造清单")
            if rec and rec["key"] == "receipt:4#2":
                rec["checks"][0]["evidence"] = rows["TE-2"]
                c["body"] = render_record_comment(data["title"], rec, "跳验")
        self.assertTrue(any("复验清单" in e.error for e in fold_issue(data, OWNER).corrupted))

    def test_te10_zero_write_preview(self):
        self.start()
        draft = self.preview(plan())
        self.assertEqual(draft["current"]["items"][0]["execution"], "实跑")
        estimate = draft["estimate"]
        self.assertEqual(estimate["state"], "effective", estimate)
        self.assertEqual(estimate["pending"], ["3.2"])
        self.assertEqual(estimate["counts"]["maximum"], 2)
        self.assertIsNone(estimate["counts"]["required"])
        candidate, _ = parse_record_file_content(plan(STAGES, ["4"]))
        self.assertEqual(self.preview(json.dumps(candidate))["estimate"]["counts"]["reusable"], 2)
        for bad in (dict(version=1), dict(refs=["ask:其他"]), dict(redo=["3.9"])):
            self.assertEqual(self.preview(json.dumps({**candidate, **bad}))["estimate"]["state"], "invalid")
        self.assertEqual(self.preview(None, "--identity", "stale")["state"], "changed")
        self.replan()
        self.land(self.open(), FIXTURE)
        result = self.preview()["current"]
        self.assertEqual([result["counts"][k] for k in ("required", "reusable", "change_checks")], [0, 2, 1])
        self.assertEqual(result["change_checks"][0]["execution"], "未测")
