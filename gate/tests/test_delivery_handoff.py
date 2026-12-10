from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from gate.scenarios.r4_scenarios import _open_stage4
from gate.scenarios.r5_scenarios import _open_stage31
from gate.scenarios.run_scenarios import (
    ROLE_PARTNER, ROLE_PATROL, ROLE_SCHED, Harness, _confirm_md, _receipt_done_md, _receipt_stuck_md, _run_md,
)
from xxn_lite_loop.engine import default_baseline_branch, default_workdir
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
        with tempfile.TemporaryDirectory() as tmp:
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

    def _record(self, h: Harness, issue: str, key: str) -> dict:
        record, = [
            rec for c in h.issue_data(issue)["comments"]
            if (rec := parse_comment_record(c)) and rec["key"] == key
        ]
        return record

    def _reject_changed_delivery(self, h: Harness, issue: str) -> None:
        act, = h.next(issue)["actions"]
        self.assertEqual(act["type"], "合进基线", act)
        result = h.execute_action(act)
        self.assertFalse(result["merged"], result)
        self.assertEqual(result["reason"], "PR 状态被改", result)

    def _allow_stuck_delivery(self, h: Harness, issue: str) -> None:
        act, = h.next(issue)["actions"]
        self.assertEqual(act["session"], "裁决", act)
        ruling = h.execute_action(act)
        h.submit_ruling(
            ruling["fq_key"], '---\noutcome: 超出授权\ninstructions: "请确认放行"\nrecommendation: 放行\n---\n放行',
            workdir=ruling["workdir"],
        )
        ask, = h.next(issue)["actions"]
        self.assertEqual(ask["topic"], "待您裁决", ask)
        result = h.execute_action(ask)
        h.record("confirm", issue, _confirm_md(choice="放行"), refs=[result["ask_key"]], cwd_role=ROLE_PARTNER)

    def test_unverified_stop_isolates_late_pushes_from_new_delivery(self) -> None:
        for status in ("完成", "卡住"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                h = Harness(Path(tmp), "late-push")
                h.forge.data["host_unavailable"] = True
                h.forge.save()
                issue, first = _open_stage31(h, "无宿主交回后推送", retro=False)
                original = h.ensure_pr(issue, "3.1#1", head="a" * 40)
                h.set_pr_state(
                    issue, "3.1#1", head_branch=first["branch"], base_branch=default_baseline_branch(h.issue_data(issue)),
                )
                h.submit_receipt(first["fq_key"], _receipt_done_md(), workdir=first["workdir"], prepare_pr=False)

                if status == "卡住":
                    h.drain_merge_auto_confirm(issue, "3.1", do_merge=False, ensure_pr=False)
                h.forge.reload()
                h.forge.update_pr_head(issue, "3.1#1", "b" * 40)
                if status == "卡住":
                    h.record("run", issue, _run_md("off"), cwd_role=ROLE_PARTNER)
                    result = h.cli("merge", "--action", f"merge:{issue}:3.1#1", cwd_role=ROLE_SCHED)
                    self.assertIn("请重新交回", result.stdout)
                    h.record("run", issue, _run_md("on"), cwd_role=ROLE_PARTNER)
                self._reject_changed_delivery(h, issue)
                if status == "卡住":
                    h.set_pr_state(issue, "3.1#1", close_fail=True)
                next_brief = h.drain_auto_open(issue)
                self.assertEqual(next_brief["branch"], first["branch"].removesuffix("-r1") + "-r2")
                self.assertIs(self._record(h, issue, "stopped:brief:3.1#1").get("host_verified"), False)
                self.assertNotIn("carried_over_pr", next_brief)
                self.assertIn(original["pr"], next_brief["brief"])
                self.assertIn(original["head"], next_brief["brief"])
                self.assertIn("仅供查阅", next_brief["brief"])
                self.assertIn("逐条处理", next_brief["brief"])
                self.assertNotIn("b" * 40, next_brief["brief"])
                if status == "卡住":
                    warning, = next_brief["obsolete_pr_close_warnings"]
                    self.assertEqual((warning["stage"], warning["pr"]), ("close", original["pr"]))
                    self.assertNotIn("已关闭旧 PR", next_brief["brief"])
                    self.assertEqual(h.issue_data(issue)["prs"]["3.1#1"]["state"], "open")
                    h.set_pr_state(issue, "3.1#1", close_fail=False)
                else:
                    self.assertIn(f"已关闭旧 PR {original['pr']}", next_brief["brief"])
                    self.assertEqual(h.issue_data(issue)["prs"]["3.1#1"]["state"], "closed")

                self.assertNotIn("3.1#2", h.issue_data(issue)["prs"])
                h.cli("sync", "--issue", issue, "--cleanup-obsolete-prs", cwd_role=ROLE_SCHED)
                self.assertEqual(h.issue_data(issue)["prs"]["3.1#1"]["state"], "closed")
                current = h.ensure_pr(issue, "3.1#2", head="c" * 40)
                h.set_pr_state(issue, "3.1#2", head_branch=next_brief["branch"])
                h.forge.reload()
                h.forge.update_pr_head(issue, "3.1#1", "d" * 40)
                h.submit_receipt(
                    next_brief["fq_key"], _receipt_done_md() if status == "完成" else _receipt_stuck_md(),
                    workdir=next_brief["workdir"], prepare_pr=False,
                )
                self.assertEqual(
                    self._record(h, issue, "receipt:3.1#2")["delivery_pr"],
                    {"pr": current["pr"], "head": current["head"]},
                )
                h.forge.reload()
                h.forge.update_pr_head(issue, "3.1#1", "e" * 40)
                if status == "卡住":
                    self._allow_stuck_delivery(h, issue)
                h.drain_merge_auto_confirm(issue, "3.1", attempt=2, ensure_pr=False)
                data = h.issue_data(issue)
                prs = data["prs"]
                self.assertEqual(prs["3.1#1"]["state"], "closed")
                self.assertEqual(prs["3.1#1"]["head"], "e" * 40)
                self.assertEqual(prs["3.1#2"]["state"], "merged")
                self.assertEqual(data["merged_prs"]["3.1#2"]["head"], current["head"])

    def test_host_confirmed_stop_keeps_branch_and_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(Path(tmp), "trusted-stop")
            issue, brief = _open_stage31(h, "可信宿主确认结束", retro=False)
            pr = h.ensure_pr(issue, "3.1#1")
            h.submit_receipt(brief["fq_key"], _receipt_done_md(), workdir=brief["workdir"])
            h.forge.reload()
            h.forge.update_pr_head(issue, "3.1#1", "b" * 40)
            self._reject_changed_delivery(h, issue)
            next_brief = h.drain_auto_open(issue)
            self.assertNotIn("host_verified", self._record(h, issue, "stopped:brief:3.1#1"))
            self.assertEqual(next_brief["branch"], brief["branch"])
            self.assertEqual(next_brief["carried_over_pr"], pr["pr"])

    def test_unverified_stop_starts_fresh_fix_batch_branch_without_a_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(Path(tmp), "fix-batch-no-host")
            h.forge.data["host_unavailable"] = True
            h.forge.save()
            issue, verify = _open_stage4(h, "无宿主修复批次换新", retro=False)
            h.submit_receipt(
                verify["fq_key"],
                _receipt_done_md(result="有问题", problems=[
                    {"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "待修问题"},
                ]),
                workdir=verify["workdir"],
            )
            first = h.drain_auto_open(issue)
            pr = h.ensure_pr(issue, "3.修-B1#1", head="a" * 40)
            h.record(
                "patrol", issue, f'---\nfinding: 失联\ntarget: {first["key"]}\nevidence: 修复会话失联\n---\n',
                stage="3.修-B1", attempt=1, cwd_role=ROLE_PATROL,
            )
            h.stop_delivered(first["fq_key"])
            second = h.drain_auto_open(issue)
            self.assertEqual(second["key"], "brief:3.修-B1#2")
            self.assertEqual(second["branch"], first["branch"].removesuffix("-r1") + "-r2")
            self.assertNotIn("carried_over_pr", second)
            self.assertIn(pr["pr"], second["brief"])
            self.assertIn("从需求基线创建", second["brief"])
            self.assertNotIn(pr["head"], second["brief"])
            self.assertEqual(h.issue_data(issue)["prs"]["3.修-B1#1"]["state"], "closed")

    def test_receipt_accepts_checkout_in_workdir_subdirectory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(Path(tmp), "nested-checkout")
            issue, brief = _open_stage31(h, "在子目录检出后交回", retro=False)
            source = h.dir / "source"
            source.mkdir()
            _git(source, "init", "-q")
            head = _commit(source, "delivery")
            workdir = Path(brief["workdir"])
            workdir.mkdir(parents=True)
            checkout = workdir / "checkout"
            _git(source, "clone", "-q", str(source), str(checkout))
            pr = h.ensure_pr(issue, "3.1#1", head=head)
            result = h.submit_receipt(
                brief["fq_key"], _receipt_done_md(), real_cwd=checkout, prepare_pr=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self._record(h, issue, "receipt:3.1#1")["delivery_pr"], {"pr": pr["pr"], "head": head})

    def test_partial_receipt_resumes_with_original_delivery_after_push(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(Path(tmp), "resume-after-push")
            issue, brief = _open_stage31(h, "回执续写期间提交变化", retro=False)
            workdir = Path(brief["workdir"])
            workdir.mkdir(parents=True)
            _git(workdir, "init", "-q")
            head = _commit(workdir, "delivery")
            pr = h.ensure_pr(issue, "3.1#1", head=head)
            receipt_file = h.write_md("receipt", _receipt_done_md(reviews=[{"round": 1, "pass": True, "blocking": 0}]))
            args = ["receipt", "--brief", brief["fq_key"], "--file", str(receipt_file)]
            h.forge.reload()
            h.forge.inject_fault("add_comment", error="network", sent=False, match_key="receipt:3.1#1")
            first = h.cli(*args, cwd_role=brief["workdir"], expect_ok=False)
            self.assertEqual(first.returncode, 3, first.stdout + first.stderr)
            self._record(h, issue, "review:3.1#1-r1")
            h.forge.reload()
            changed = _commit(workdir, "push during interrupted delivery")
            h.forge.update_pr_head(issue, "3.1#1", changed)

            h.cli(*args, cwd_role=brief["workdir"])
            self._record(h, issue, "review:3.1#1-r1")
            self.assertEqual(self._record(h, issue, "receipt:3.1#1")["delivery_pr"], {"pr": pr["pr"], "head": head})
            h.stop_delivered(brief["fq_key"])
            self._reject_changed_delivery(h, issue)
            self.assertFalse(h.issue_data(issue)["prs"]["3.1#1"]["merged"])

    def test_manual_brief_rejects_other_unit_or_attempt_workdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(Path(tmp), "manual-brief-workdir")
            issue, _ = _open_stage31(h, "手动简报目录错配", retro=False)
            before = h.issue_data(issue)
            for unit, attempt in (("4", 2), ("3.1", 1)):
                with self.subTest(unit=unit, attempt=attempt):
                    workdir = default_workdir(before, unit, attempt).replace("~/.xxn-loop", str(h.loop_home))
                    result = h.cli(
                        "brief", "--issue", issue, "--stage", "3.1", "--attempt", "2",
                        "--workdir", workdir, cwd_role=ROLE_SCHED, expect_ok=None,
                    )
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("工作目录单元/尝试", result.stderr)
                    self.assertEqual(h.issue_data(issue), before)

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

    def test_ambiguous_pr_blocks_completion_only(self) -> None:
        for retry_as_stuck in (True, False):
            with self.subTest(retry_as_stuck=retry_as_stuck), tempfile.TemporaryDirectory() as tmp:
                h = Harness(Path(tmp), "ambiguous-delivery-pr")
                issue, brief = _open_stage31(h, "交回前处理重复 PR", retro=False)
                pr = h.ensure_pr(issue, "3.1#1", head="a" * 40)
                h.set_pr_state(issue, "3.1#1", error="找到多个匹配 PR，无法唯一确定")
                before = h.issue_data(issue)
                result = h.submit_receipt(
                    brief["fq_key"], _receipt_done_md(), workdir=brief["workdir"], expect_ok=False,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("找到多个匹配 PR，无法唯一确定", result.stderr)
                self.assertEqual(h.issue_data(issue), before)

                if retry_as_stuck:
                    result = h.submit_receipt(
                        brief["fq_key"], _receipt_stuck_md(), workdir=brief["workdir"],
                        auto_stop=False, prepare_pr=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIsNone(self._record(h, issue, "receipt:3.1#1")["delivery_pr"])
                    h.mutate_issue(issue, lambda data: data["prs"].__setitem__("3.1#1", pr))
                    h.stop_delivered(brief["fq_key"])
                    self._allow_stuck_delivery(h, issue)
                    self._reject_changed_delivery(h, issue)
                    self.assertFalse(h.issue_data(issue)["prs"]["3.1#1"]["merged"])
                else:
                    h.mutate_issue(issue, lambda data: data["prs"].__setitem__("3.1#1", pr))
                    h.submit_receipt(
                        brief["fq_key"], _receipt_done_md(), workdir=brief["workdir"], prepare_pr=False,
                    )
                    self.assertEqual(self._record(h, issue, "receipt:3.1#1")["delivery_pr"]["head"], pr["head"])
