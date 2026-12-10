from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gate.scenarios.r5_scenarios import _open_stage31
from gate.scenarios.run_scenarios import ROLE_PARTNER, Harness, _confirm_md, _receipt_done_md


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
