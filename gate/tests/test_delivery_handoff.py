from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gate.scenarios.r5_scenarios import _open_stage31
from gate.scenarios.run_scenarios import ROLE_PARTNER, ROLE_SCHED, Harness, _confirm_md, _receipt_done_md, _run_md, receipt_checkout
from xxn_lite_loop.schema import parse_comment_record


def _git(workdir: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(workdir), "-c", "user.name=Loop Test", "-c", "user.email=loop@example.test",
         "-c", "commit.gpgsign=false", *args],
        text=True,
        stderr=subprocess.PIPE,
    ).strip()


def _commit(workdir: Path, message: str) -> str:
    _git(workdir, "commit", "--allow-empty", "-qm", message)
    return _git(workdir, "rev-parse", "HEAD")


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
                h.forge.data["host_unavailable"] = True
                h.forge.save()
                issue, brief = _open_stage31(h, "交回后推送", retro=False)
                old_workdir = Path(brief["workdir"])
                old_workdir.mkdir(parents=True)
                _git(old_workdir, "init", "-q")
                original = h.ensure_pr(issue, "3.1#1", head=_commit(old_workdir, "first delivery"))
                h.submit_receipt(brief["fq_key"], _receipt_done_md(), workdir=brief["workdir"], prepare_pr=False)
                if approved:
                    h.drain_merge_auto_confirm(issue, "3.1", do_merge=False, ensure_pr=False)
                first_push = _commit(old_workdir, "first push after stop")
                h.set_pr_state(issue, "3.1#1", head=first_push)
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
                new_workdir = Path(next_brief["workdir"])
                _git(old_workdir, "clone", "-q", str(old_workdir), str(new_workdir))
                second_push = _commit(old_workdir, "second push from stopped session")
                h.set_pr_state(issue, "3.1#2", head=second_push)
                before = h.issue_data(issue)
                rejected_receipt = h.submit_receipt(
                    next_brief["fq_key"], _receipt_done_md(), workdir=next_brief["workdir"], expect_ok=False,
                )
                self.assertEqual(rejected_receipt.returncode, 1, rejected_receipt.stdout + rejected_receipt.stderr)
                self.assertIn("重新审稿", rejected_receipt.stderr)
                self.assertEqual(h.issue_data(issue), before)

                _git(new_workdir, "pull", "--ff-only")
                self.assertEqual(_git(new_workdir, "rev-parse", "HEAD"), second_push)
                h.submit_receipt(next_brief["fq_key"], _receipt_done_md(), workdir=next_brief["workdir"], prepare_pr=False)
                records = [parse_comment_record(c) for c in h.issue_data(issue)["comments"]]
                receipt, = [r for r in records if r and r["key"] == "receipt:3.1#2"]
                self.assertEqual(receipt["delivery_pr"], {"pr": original["pr"], "head": second_push})
                old_workdir.rename(h.dir / "old-checkout")
                new_workdir.rename(h.dir / "new-checkout")
                h.drain_merge_auto_confirm(issue, "3.1", attempt=2, ensure_pr=False)
                self.assertEqual(h.issue_data(issue)["prs"]["3.1#2"]["state"], "merged")

    @patch.dict(os.environ, {"LOOP_SKIP_INDEP_CHECKER": "1"})
    def test_completion_receipt_requires_local_checkout_with_head(self) -> None:
        for init_git, message in ((False, "找不到目标仓"), (True, "无法读取")):
            with self.subTest(init_git=init_git), tempfile.TemporaryDirectory() as tmp:
                h = Harness(Path(tmp), "missing-delivery-checkout")
                issue, brief = _open_stage31(h, "缺少交付检出", retro=False)
                h.ensure_pr(issue, "3.1#1", head="a" * 40)
                workdir = Path(brief["workdir"])
                workdir.mkdir(parents=True)
                if init_git:
                    _git(workdir, "init", "-q")
                before = h.issue_data(issue)
                result = h.submit_receipt(
                    brief["fq_key"], _receipt_done_md(), workdir=brief["workdir"], expect_ok=False,
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(message, result.stderr)
                self.assertEqual(h.issue_data(issue), before)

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

    @patch.dict(os.environ, {"LOOP_SKIP_INDEP_CHECKER": "1"})
    def test_receipt_rejects_ambiguous_pr_and_can_retry_after_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(Path(tmp), "ambiguous-delivery-pr")
            issue, brief = _open_stage31(h, "交回前处理重复 PR", retro=False)
            with receipt_checkout(Path(brief["workdir"])) as head:
                pr = h.ensure_pr(issue, "3.1#1", head=head)
                h.set_pr_state(issue, "3.1#1", error="找到多个匹配 PR，无法唯一确定")
                before = h.issue_data(issue)
                result = h.submit_receipt(
                    brief["fq_key"], _receipt_done_md(), workdir=brief["workdir"], expect_ok=False,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("找到多个匹配 PR，无法唯一确定", result.stderr)
                self.assertEqual(h.issue_data(issue), before)

                h.mutate_issue(issue, lambda data: data["prs"].__setitem__("3.1#1", pr))
                h.submit_receipt(
                    brief["fq_key"], _receipt_done_md(), workdir=brief["workdir"], prepare_pr=False,
                )
            records = [parse_comment_record(c) for c in h.issue_data(issue)["comments"]]
            receipt, = [r for r in records if r and r["key"] == "receipt:3.1#1"]
            self.assertEqual(receipt["delivery_pr"]["head"], head)
