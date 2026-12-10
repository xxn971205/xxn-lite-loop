from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gate.scenarios.r5_scenarios import _open_stage31
from gate.scenarios.run_scenarios import ROLE_PARTNER, ROLE_SCHED, Harness, _confirm_md, _receipt_done_md, _run_md


class TestDeliveryHandoff(unittest.TestCase):
    def test_no_host_can_stop_merge_reconcile_and_close(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"LOOP_SKIP_INDEP_CHECKER": "1"}):
            h = Harness(Path(tmp), "no-host-handoff")
            h.forge.data["host_unavailable"] = True
            h.forge.save()
            issue, brief = _open_stage31(h, "无宿主交付", retro=False, confirm={"合并进基线": "开"})
            h.ensure_pr(issue, "3.1#1")

            h.submit_receipt(brief["fq_key"], _receipt_done_md(), workdir=brief["workdir"], auto_stop=False)
            stop = h.stop_delivered(brief["fq_key"])
            self.assertTrue(stop.get("stopped"), stop)
            self.assertTrue(any("宿主状态未查" in c["body"] for c in h.issue_data(issue)["comments"]))
            replay = h.submit_receipt(brief["fq_key"], _receipt_done_md(), workdir=brief["workdir"], expect_ok=False)
            self.assertEqual(replay.returncode, 1)

            ask, = h.next(issue)["actions"]
            self.assertEqual(ask["type"], "记待您确认并敲搭档")
            result = h.execute_action(ask)
            h.record("confirm", issue, _confirm_md(decision="同意"), refs=[result["ask_key"]], cwd_role=ROLE_PARTNER)
            merge, = h.next(issue)["actions"]
            self.assertTrue(h.execute_action(merge)["merged"])
            h.cli("reconcile", "--issue", issue, cwd_role=ROLE_PARTNER)
            h.drain_actions(issue)
            data = h.issue_data(issue)
            self.assertEqual(data["state"], "closed")
            self.assertIn("loop:已结束", data["labels"])

    @patch.dict(os.environ, {"LOOP_SKIP_INDEP_CHECKER": "1"})
    def test_late_push_reopens_attempt_and_rebinds_carried_pr(self) -> None:
        for approved in (False, True):
            with self.subTest(approved=approved), tempfile.TemporaryDirectory() as tmp:
                h = Harness(Path(tmp), "late-push")
                issue, brief = _open_stage31(h, "交回后推送", retro=False)
                original = h.ensure_pr(issue, "3.1#1")
                h.submit_receipt(brief["fq_key"], _receipt_done_md(), workdir=brief["workdir"])
                if approved:
                    h.drain_merge_auto_confirm(issue, "3.1", do_merge=False, ensure_pr=False)
                h.set_pr_state(issue, "3.1#1", head="f" * 40)
                if approved:
                    h.record("run", issue, _run_md("off"), cwd_role=ROLE_PARTNER)
                    result = h.cli("merge", "--action", f"merge:{issue}:3.1#1", cwd_role=ROLE_SCHED)
                    self.assertIn("请重新交回", result.stdout)
                    h.record("run", issue, _run_md("on"), cwd_role=ROLE_PARTNER)
                act, = h.next(issue)["actions"]
                self.assertEqual(act["type"], "合进基线", act)
                rejected = h.execute_action(act)
                self.assertFalse(rejected["merged"], rejected)
                self.assertEqual(rejected["reason"], "PR 状态被改", rejected)

                next_brief = h.drain_auto_open(issue)
                self.assertEqual(next_brief["branch"], brief["branch"])
                self.assertEqual(next_brief["carried_over_pr"], original["pr"])
                h.submit_receipt(next_brief["fq_key"], _receipt_done_md(), workdir=next_brief["workdir"])
                h.drain_merge_auto_confirm(issue, "3.1", attempt=2, ensure_pr=False)
                self.assertEqual(h.issue_data(issue)["prs"]["3.1#2"]["head"], "f" * 40)

    @patch.dict(os.environ, {"LOOP_SKIP_INDEP_CHECKER": "1"})
    def test_pr_created_after_handoff_requires_a_new_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(Path(tmp), "pr-after-handoff")
            issue, brief = _open_stage31(h, "回执后才创建 PR", retro=False)
            h.submit_receipt(brief["fq_key"], _receipt_done_md(), workdir=brief["workdir"], prepare_pr=False)
            h.ensure_pr(issue, "3.1#1")
            act, = h.next(issue)["actions"]
            self.assertEqual(act["type"], "合进基线", act)
            result = h.execute_action(act)
            self.assertFalse(result["merged"], result)
            self.assertEqual(result["reason"], "PR 状态被改", result)
