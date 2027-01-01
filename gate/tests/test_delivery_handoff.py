from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gate.scenarios.r4_scenarios import _open_stage4
from gate.scenarios.r5_scenarios import _open_stage31
from gate.scenarios.run_scenarios import (
    OWNER, REPO, ROLE_PARTNER, ROLE_PATROL, ROLE_SCHED, Harness, InProcessCliRunner,
    _confirm_md, _plan_md, _receipt_done_md, _receipt_fix_md,
    _receipt_stuck_md, _run_md,
)
from gate.tests.claim_git_helpers import init_offline_repo, run_git
from xxn_lite_loop.engine import default_baseline_branch, default_workdir, fold_issue, is_unit_done
from xxn_lite_loop.schema import parse_comment_record, pr_token, render_record_comment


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
            h = Harness(Path(tmp), "no-host-handoff", cli_worker=InProcessCliRunner())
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

    def _patrol(self, h: Harness, issue: str, brief: dict, finding: str) -> None:
        unit, attempt = brief["key"].removeprefix("brief:").rsplit("#", 1)
        h.record(
            "patrol", issue, f'---\nfinding: {finding}\ntarget: {brief["key"]}\nevidence: 巡检发现\n---\n',
            stage=unit, attempt=int(attempt), cwd_role=ROLE_PATROL,
        )

    def test_release_without_receipt_requires_new_delivery(self) -> None:
        cases = [
            ("3.1", "偏离", False, False),
            ("3.1", "失联", False, False),
            ("3.1", "偏离", True, False),
            ("3.修-B1", "偏离", False, False),
            ("3.1", "偏离", False, True),
        ]
        for unit, finding, ask_user, trusted_host in cases:
            with self.subTest(unit=unit, finding=finding, ask_user=ask_user, trusted_host=trusted_host):
                with tempfile.TemporaryDirectory() as tmp:
                    h = Harness(Path(tmp), "release-without-receipt", cli_worker=InProcessCliRunner())
                    h.forge.data["host_unavailable"] = not trusted_host
                    h.forge.save()
                    if unit == "3.1":
                        confirm = {"合并进基线": "开"} if ask_user else {}
                        issue, brief = _open_stage31(h, "没有交回的放行", retro=False, confirm=confirm)
                    else:
                        issue, verify = _open_stage4(h, "修复会话没有交回的放行", retro=False)
                        h.submit_receipt(
                            verify["fq_key"],
                            _receipt_done_md(result="有问题", problems=[
                                {"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "待修问题"},
                            ]),
                            workdir=verify["workdir"],
                        )
                        brief = h.drain_auto_open(issue)

                    self._patrol(h, issue, brief, finding)
                    if finding == "失联":
                        h.stop_delivered(brief["fq_key"])
                        brief = h.drain_auto_open(issue)
                    old_attempt = int(brief["key"].rsplit("#", 1)[1])
                    old_key = f"{unit}#{old_attempt}"
                    h.ensure_pr(issue, old_key, head="a" * 40)
                    self._patrol(h, issue, brief, finding)
                    h.stop_delivered(brief["fq_key"])
                    stopped = self._record(h, issue, f"stopped:{brief['key']}")
                    self.assertEqual(stopped.get("host_verified", True), trusted_host)
                    ruling = h.drain_auto_open(issue)
                    self.assertTrue(ruling["key"].startswith("brief:裁决:"), ruling)
                    outcome = "超出授权" if ask_user else "放行"
                    h.submit_ruling(
                        ruling["fq_key"], f"---\noutcome: {outcome}\ninstructions: 裁决说明\n---\n",
                        workdir=ruling["workdir"],
                    )
                    if ask_user:
                        ask, = h.next(issue)["actions"]
                        self.assertEqual(ask["topic"], "待您裁决", ask)
                        result = h.execute_action(ask)
                        h.record("confirm", issue, _confirm_md(choice="放行"), refs=[result["ask_key"]], cwd_role=ROLE_PARTNER)
                    h.forge.reload()
                    h.forge.update_pr_head(issue, old_key, "b" * 40)

                    self._reject_changed_delivery(h, issue)
                    self.assertFalse(h.issue_data(issue)["prs"][old_key]["merged"])
                    self.assertIn("重新安排一轮", ruling["brief"])
                    if ask_user:
                        self.assertIn("重新安排一轮", ask["summary"])

                    new_attempt = old_attempt + 1
                    next_brief = h.drain_auto_open(issue)
                    self.assertEqual(next_brief["key"], f"brief:{unit}#{new_attempt}")
                    new_key = f"{unit}#{new_attempt}"
                    pr = h.ensure_pr(issue, new_key, head="c" * 40)
                    receipt = _receipt_done_md() if unit == "3.1" else _receipt_fix_md({"P1": "修好"})
                    h.submit_receipt(next_brief["fq_key"], receipt, workdir=next_brief["workdir"], prepare_pr=False)
                    self.assertEqual(self._record(h, issue, f"receipt:{new_key}")["delivery_pr"]["head"], pr["head"])
                    if ask_user:
                        merge_ask, = h.next(issue)["actions"]
                        self.assertEqual((merge_ask["topic"], merge_ask["head"]), ("合并进基线", pr["head"]))
                        result = h.execute_action(merge_ask)
                        h.record("confirm", issue, _confirm_md(decision="同意"), refs=[result["ask_key"]], cwd_role=ROLE_PARTNER)
                        merge, = h.next(issue)["actions"]
                        self.assertTrue(h.execute_action(merge)["merged"])
                    else:
                        h.drain_merge_auto_confirm(issue, unit, attempt=new_attempt, ensure_pr=False)
                    self.assertEqual(h.issue_data(issue)["merged_prs"][new_key]["head"], pr["head"])
                    if unit != "3.1":
                        retest = h.drain_auto_open(issue)
                        self.assertEqual(retest["key"], "brief:4#2")
                        h.submit_receipt(
                            retest["fq_key"],
                            _receipt_done_md(result="通过", problems=[
                                {"pid": "P1", "triage": "修", "state": "关闭", "baseline": pr["head"], "body": "复测通过"},
                            ]),
                            workdir=retest["workdir"],
                        )
                    h.drain_actions(issue)
                    self.assertEqual(h.issue_data(issue)["state"], "closed")

    def test_legacy_merge_without_receipt_stays_done(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(Path(tmp), "legacy-merge-without-receipt", cli_worker=InProcessCliRunner())
            issue, brief = _open_stage31(h, "升级前已合并", retro=False)
            pr = h.ensure_pr(issue, "3.1#1")
            self._patrol(h, issue, brief, "偏离")
            self._patrol(h, issue, brief, "偏离")
            h.stop_delivered(brief["fq_key"])
            ruling = h.drain_auto_open(issue)
            h.submit_ruling(
                ruling["fq_key"], "---\noutcome: 放行\ninstructions: 裁决说明\n---\n",
                workdir=ruling["workdir"],
            )
            ruling_key = ruling["key"].replace("brief:", "ruling:", 1)
            base = default_baseline_branch(h.issue_data(issue))
            confirm = {
                "v": 1, "kind": "confirm", "by": "偏好", "stage": "3.1", "attempt": 1, "refs": [ruling_key],
                "key": f"confirm:自动:合并进基线:3.1#1:{pr_token(pr['pr'])}:{pr['head'][:8]}",
                "decision": "同意", "answer": "按个人偏好自动通过", "pr": pr["pr"], "head": pr["head"],
                "at": self._record(h, issue, ruling_key)["at"],
            }
            recorded = h.inject_external_comment(issue, OWNER, render_record_comment("升级前已合并", confirm, "同意"))
            h.set_pr_state(issue, "3.1#1", state="merged", merged=True, base_branch=base)
            h.mutate_issue(issue, lambda data: data["merged_prs"].update({
                "3.1#1": {**pr, "base_branch": base, "after_comment_id": recorded["id"]},
            }))
            folded = fold_issue(h.issue_data(issue), OWNER)
            self.assertTrue(is_unit_done(folded, "3.1"))

    def test_unverified_stop_isolates_late_pushes_from_new_delivery(self) -> None:
        for status in ("完成", "卡住"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                h = Harness(Path(tmp), "late-push", cli_worker=InProcessCliRunner())
                h.forge.data["host_unavailable"] = True
                h.forge.save()
                issue, first = _open_stage31(h, "无宿主交回后推送", retro=False, tier="直行")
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
                    self.assertNotIn("closed_obsolete_prs", next_brief)
                    self.assertNotIn("已关闭旧 PR", next_brief["brief"])
                    self.assertEqual(h.issue_data(issue)["prs"]["3.1#1"]["state"], "open")
                    h.set_pr_state(issue, "3.1#1", close_fail=False)
                else:
                    self.assertEqual(
                        [c["pr"] for c in (next_brief.get("closed_obsolete_prs") or [])],
                        [original["pr"]],
                    )
                    self.assertNotIn("已关闭旧 PR", next_brief["brief"])
                    self.assertEqual(h.issue_data(issue)["prs"]["3.1#1"]["state"], "closed")

                self.assertNotIn("3.1#2", h.issue_data(issue)["prs"])
                h.cli("sync", "--issue", issue, "--cleanup-obsolete-prs", cwd_role=ROLE_SCHED)
                self.assertEqual(h.issue_data(issue)["prs"]["3.1#1"]["state"], "closed")
                current = h.ensure_pr(issue, "3.1#2", head="c" * 40, required_ci={"test": "pending"})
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
                    h.drain_merge_auto_confirm(issue, "3.1", attempt=2, ensure_pr=False, do_merge=False)
                    merge, = h.next(issue)["actions"]
                    waiting = h.cli("merge", "--action", merge["key"], cwd_role=ROLE_SCHED, expect_ok=False)
                    self.assertEqual(waiting.returncode, 3, waiting.stdout)
                    h.set_pr_state(issue, "3.1#2", required_ci={"test": "pass"})
                    self.assertTrue(h.execute_action(merge)["merged"])
                else:
                    h.drain_merge_auto_confirm(issue, "3.1", attempt=2, ensure_pr=False)
                data = h.issue_data(issue)
                prs = data["prs"]
                self.assertEqual(prs["3.1#1"]["state"], "closed")
                self.assertEqual(prs["3.1#1"]["head"], "e" * 40)
                self.assertEqual(prs["3.1#2"]["state"], "merged")
                self.assertEqual(data["merged_prs"]["3.1#2"]["head"], current["head"])

    def test_stage4_problem_receipt_rejects_bad_evidence_before_writing(self) -> None:
        problem = {"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "扫码超时"}
        for status in (
            {"status": "完成"},
            {"status": "待确认", "after_confirm": "完成", "question": "确认修复？", "options": ["确认", "再查"]},
        ):
            with self.subTest(status=status["status"]), tempfile.TemporaryDirectory() as tmp:
                h = Harness(Path(tmp), "stage4-evidence", cli_worker=InProcessCliRunner())
                issue, brief = _open_stage4(h, "验证失败证据")
                before = h.issue_data(issue)["comments"]

                def report(evidence: str | None) -> str:
                    checks = [{"id": "C1", "ok": False, "evidence": evidence},
                              {"id": "TE-1", "ok": False, "evidence": "扫码超时"},
                              {"id": "TE-2", "ok": True, "evidence": "实跑|v1|脱敏通过"}]
                    fields = {**status, "result": "有问题", "problems": [problem], "checks": checks}
                    return "---\n" + json.dumps(fields, ensure_ascii=False) + "\n---\n扫码失败"

                validate = ("template", "receipt", "--validate", "--brief", brief["fq_key"], "--file")
                for evidence in ("<请填入真实命令输出或产物链接>", "TODO", " ", None, "- TODO"):
                    invalid = report(evidence)
                    with self.subTest(evidence=evidence, entry="template"):
                        path = h.write_md("receipt", invalid)
                        offline = h.cli(*validate, str(path), cwd_role=brief["workdir"], expect_ok=False)
                        self.assertEqual(offline.returncode, 1)
                        self.assertIn("evidence", offline.stdout)
                    result = h.submit_receipt(brief["fq_key"], invalid, workdir=brief["workdir"], expect_ok=False)
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn("evidence", result.stderr)
                    self.assertEqual(h.issue_data(issue)["comments"], before)

                valid = report("- 扫码 30 秒后超时")
                h.cli(*validate, str(h.write_md("receipt", valid)), cwd_role=brief["workdir"])
                h.submit_receipt(brief["fq_key"], valid, workdir=brief["workdir"], auto_stop=False)
                self.assertTrue(h.stop_delivered(brief["fq_key"])["stopped"])
                if status["status"] == "待确认":
                    ask = h.execute_action(h.next(issue)["actions"][0])["ask_key"]
                    self.assertEqual(ask, "ask:回执提问:4#1")
                    h.record("confirm", issue, _confirm_md(choice="确认"), refs=[ask], cwd_role=ROLE_PARTNER)
                self.assertFalse(fold_issue(h.issue_data(issue), OWNER).corrupted)
                self.assertEqual(h.next(issue)["actions"][0]["unit"], "3.修-B1")

    def test_repair_real_git_followup_squash(self):
        from xxn_lite_loop.baseline_probe import inspect_fake_default_ancestor

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init", "-b", "trunk")
            change = repo / "feature"
            def edit(text):
                change.write_text(text, encoding="utf-8")
                _git(repo, "add", "feature")
                return _commit(repo, text)
            edit("start")
            _git(repo, "switch", "-c", "loop/work")
            edit("ours")
            _git(repo, "switch", "trunk")
            anchor = edit("theirs")
            _git(repo, "switch", "-c", "repair", "loop/work")
            with self.assertRaises(subprocess.CalledProcessError):
                _git(repo, "merge", "trunk")
            edit("resolved")
            head = _commit(repo, "review")
            _git(repo, "switch", "trunk")
            _commit(repo, "later")
            _git(repo, "switch", "loop/work")

            def probe():
                graph = {}
                for line in _git(repo, "rev-list", "--parents", "--all").splitlines():
                    sha, *parents = line.split()
                    graph[sha] = parents
                project = dict(ancestry=graph, default_branch="trunk",
                               branch_heads={ref: _git(repo, "rev-parse", ref) for ref in ("trunk", "loop/work")})
                return inspect_fake_default_ancestor(project, head, "loop/work")

            self.assertEqual(probe()["ancestor_sha"], anchor)
            _git(repo, "merge", "--no-ff", "repair", "-m", "keep history")
            self.assertEqual(probe()["status"], "absent")
            _git(repo, "switch", "trunk")
            _git(repo, "merge", "--squash", "loop/work")
            self.assertEqual(change.read_text(encoding="utf-8"), "resolved")
            self.assertEqual(_git(repo, "ls-files", "-u"), "")

    def test_repair_dual_parent_merge(self):
        for pending in (False, True):
            with self.subTest(pending=pending), tempfile.TemporaryDirectory() as tmp:
                h = Harness(Path(tmp), "repair-merge", cli_worker=InProcessCliRunner())
                issue, first = _open_stage4(h, "双亲合并", confirm={"合并进基线": "关"}, retro=False)
                problem = {"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "超时"}
                report = _receipt_done_md("有问题", problems=[problem], failed_evidence="扫码超时")
                h.submit_receipt(first["fq_key"], report, workdir=first["workdir"])
                fix = h.drain_auto_open(issue)
                unit = "3.修-B1#1"
                head, synced, ancestor, tip, base = (c * 40 for c in "abcde")
                h.ensure_pr(issue, unit, head=head)
                h.submit_receipt(fix["fq_key"], _receipt_fix_md({"P1": "修好"}), workdir=fix["workdir"])
                h.drain_merge_auto_confirm(issue, "3.修-B1", do_merge=False)
                action = h.next(issue)["actions"][0]["key"]
                repo = issue.split("#")[0]
                cfg = json.loads(h.config.read_text(encoding="utf-8"))
                cfg["repos_config"] = {repo: {"merge_method": "squash"}}
                h.config.write_text(json.dumps(cfg), encoding="utf-8")
                h.forge.reload()
                project = h.forge.data["repos"][repo]
                branch = default_baseline_branch(h.issue_data(issue))
                project.update(default_branch="trunk", branch_heads={"trunk": tip, branch: base},
                               ancestry={head: [synced], synced: [base, ancestor], tip: [ancestor], ancestor: [base]})
                if pending:
                    project["issues"][issue.split("#")[1]]["prs"][unit]["merge_unknown_outcome"] = "queued"
                h.forge.save()
                def merge(*flags):
                    return h.cli("merge", "--action", action, *flags, cwd_role=ROLE_SCHED, expect_ok=None)
                project["ancestry"][head] = [base]
                h.forge.save()
                self.assertIn("锁定", merge("--merge-method", "merge").stderr)
                h.forge.reload()
                project = h.forge.data["repos"][repo]
                project["ancestry"][head] = [synced]
                project["branch_heads"]["trunk"] = "f" * 40
                h.forge.save()
                unknown = merge()
                self.assertEqual(unknown.returncode, 3, unknown)
                self.assertIn("祖先探测", unknown.stdout)
                h.forge.reload()
                project = h.forge.data["repos"][repo]
                project["branch_heads"]["trunk"] = tip
                h.forge.save()
                for method in ("squash", "rebase"):
                    rejected = merge("--merge-method", method)
                    self.assertEqual(rejected.returncode, 1, rejected)
                    self.assertIn("双亲", rejected.stderr)
                if pending:
                    flags = ("--merge-method", "merge")
                    for _ in range(2):
                        result = merge(*flags)
                        self.assertEqual(result.returncode, 3, result)
                        self.assertTrue(json.loads(result.stdout)["pending"])
                    h.forge.reload()
                    h.forge.mark_pr_merged(issue, unit, pr_id=h.forge.get_pr(issue, unit)["pr"],
                                           repo=repo, head=head, base_branch=branch, baseline_tip_sha=base)
                    result = merge(*flags)
                    self.assertEqual(result.returncode, 3, result)
                    self.assertIn(ancestor, result.stdout)
                    h.forge.reload()
                    h.forge.data["repos"][repo]["branch_heads"][branch] = head
                    h.forge.save()
                    result = merge(*flags)
                    self.assertTrue(json.loads(result.stdout)["settled_from_pending"], result)
                else:
                    result = merge()
                    h.forge.reload()
                    self.assertEqual(h.forge.get_pr(issue, unit).get("merge_method"), "merge", result)
                self.assertEqual(result.returncode, 0, result)
                self.assertTrue(json.loads(result.stdout)["merged"])

    def test_retest_waits_for_landing_evidence_when_only_source_head_is_known(self):
        from xxn_lite_loop.pr_hydration import MergeWitnessStore

        h = Harness(Path(self.enterContext(tempfile.TemporaryDirectory())), "missing-tip", cli_worker=InProcessCliRunner())
        issue, first = _open_stage4(h, "复验缺少合入提交", retro=False)
        problem = dict(pid="P1", triage="修", state="待修", baseline="s1", body="导出超时")
        h.submit_receipt(first["fq_key"], _receipt_done_md("有问题", problems=[problem]), workdir=first["workdir"])
        fix = h.drain_auto_open(issue)
        h.submit_receipt(fix["fq_key"], _receipt_fix_md({"P1": "修好"}), workdir=fix["workdir"])
        h.drain_merge_auto_confirm(issue, "3.修-B1")
        tip = h.issue_data(issue)["merged_prs"]["3.修-B1#1"]["baseline_tip_sha"]

        def omit_landing(data):
            for section in ("prs", "merged_prs"):
                row = data[section]["3.修-B1#1"]
                row["squash"] = True
                for field in ("landed_sha", "baseline_tip_sha", "merge_commit_sha", "squash_commit_sha"):
                    row.pop(field, None)

        h.mutate_issue(issue, omit_landing)
        with mock.patch.object(MergeWitnessStore, "load", return_value=None):
            action, = h.next(issue)["actions"]
            before = list(h.issue_data(issue)["comments"])
            result = h.cli("brief", "--action", action["key"], cwd_role=ROLE_SCHED, expect_ok=False)
            self.assertEqual(result.returncode, 1)
            self.assertIn("缺少已合入的基线提交", result.stderr)
            self.assertEqual(h.issue_data(issue)["comments"], before)
        self.assertIn(tip, h.drain_auto_open(issue)["brief"])

    def test_retest_requires_item_evidence_before_writing(self) -> None:
        h = Harness(Path(self.enterContext(tempfile.TemporaryDirectory())), "scope", cli_worker=InProcessCliRunner())
        issue, first = _open_stage4(h, "逐项验收", retro=False)

        def report(md, *rows):
            checks = "".join(f'  - {{id: {cid}, ok: {ok}, evidence: "{proof}"}}\n' for cid, ok, proof in rows)
            return md.replace("checks:\n", "checks:\n" + checks)

        def reject(brief, md, reason):
            before = list(h.issue_data(issue)["comments"])
            result = h.submit_receipt(brief["fq_key"], md, workdir=brief["workdir"], expect_ok=False)
            self.assertEqual(result.returncode, 1, result)
            self.assertIn(reason, result.stderr)
            self.assertEqual(h.issue_data(issue)["comments"], before)

        problem = {"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "超时"}
        failed = _receipt_done_md("有问题", problems=[problem], failed_evidence="扫码超时")
        h.submit_receipt(first["fq_key"], report(failed, ("TE-1", "false", "扫码超时"),
                         ("TE-2", "true", "实跑|s1|脱敏已通过")), workdir=first["workdir"])
        fix = h.drain_auto_open(issue)
        h.ensure_pr(issue, "3.修-B1#1")
        repair = _receipt_fix_md({"P1": "修好"})
        for bad in ("TE-9|只改重试", "不明|", "TE-1,TE-1|重复"):
            reject(fix, report(repair, ("impact", "true", bad)), "impact")
        h.submit_receipt(fix["fq_key"], report(repair, ("impact", "true", "TE-1|只改重试")),
                         workdir=fix["workdir"], prepare_pr=False)
        h.drain_merge_auto_confirm(issue, "3.修-B1")
        retest = h.drain_auto_open(issue)
        passed = _receipt_done_md("通过", problems=[{**problem, "state": "已复测", "body": "扫码成功"}])
        tip = h.issue_data(issue)["merged_prs"]["3.修-B1#1"]["baseline_tip_sha"]
        ran = ("TE-1", "true", f"实跑|{tip}|扫码成功")
        reused = ("TE-2", "true", "复用|receipt:4#1|未改脱敏")
        old = "a" * 40
        stale = report(passed, ("TE-1", "true", f"实跑|{old}|扫码成功"), reused)
        reject(retest, stale, "基线")
        reject(retest, report(passed, ran, ("TE-2", "true", f"扩验|共用输入|{old}|脱敏通过")), "基线")
        offline = h.cli("template", "receipt", "--validate", "--brief", retest["fq_key"], "--file",
                        str(h.write_md("receipt", stale)), cwd_role=retest["workdir"], expect_ok=False)
        self.assertEqual(offline.returncode, 1)
        self.assertIn(tip, offline.stdout + offline.stderr)
        self.assertIn(tip, retest["brief"])
        reject(retest, report(passed, ran), "TE-2")
        reject(retest, report(passed, ("TE-1", "true", reused[2]), reused), "TE-1")
        for bad in ("复用|receipt:4#9|未改脱敏", "复用|receipt:4#1|", "实跑|s2|脱敏通过", "扩验||s2|脱敏通过"):
            reject(retest, report(passed, ran, ("TE-2", "true", bad)), "TE-2")
        h.submit_receipt(retest["fq_key"], report(passed, ran, ("TE-2", "true", f"扩验|共用输入|{tip}|脱敏通过")),
                         workdir=retest["workdir"])
        data = h.issue_data(issue)
        self.assertFalse(fold_issue(data, OWNER).corrupted)
        for comment in data["comments"]:
            rec = parse_comment_record(comment)
            if rec and rec["key"] == "receipt:4#2":
                comment["body"] = comment["body"].replace(tip, old)
        self.assertTrue(any("基线" in err.error for err in fold_issue(data, OWNER).corrupted))

    def test_stage4_failed_check_pauses_release_until_retest(self) -> None:
        for with_release in (True, False):
            with self.subTest(with_release=with_release), tempfile.TemporaryDirectory() as tmp:
                h = Harness(Path(tmp), "stage4-retest", cli_worker=InProcessCliRunner())
                stages = [("3.1", "交付"), ("4", "环境验证")]
                if with_release:
                    stages.append(("5", "上线准备"))
                issue, delivery = _open_stage31(h, "复测后再确认", tier="直行", stages=stages,
                                                 gates={"进入上线准备": "停"}, retro=False)
                h.submit_receipt(delivery["fq_key"], _receipt_done_md(), workdir=delivery["workdir"])
                h.drain_merge_auto_confirm(issue, "3.1")
                first = h.drain_auto_open(issue)
                problem = {"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "超时"}
                report = _receipt_done_md("有问题", problems=[problem], failed_evidence="扫码超时")
                h.submit_receipt(first["fq_key"], report, workdir=first["workdir"], auto_stop=False)
                self.assertTrue(h.stop_delivered(first["fq_key"])["stopped"])
                self.assertFalse(fold_issue(h.issue_data(issue), OWNER).corrupted)
                fix = h.drain_auto_open(issue)
                self.assertEqual(fix["key"], "brief:3.修-B1#1")
                h.submit_receipt(fix["fq_key"], _receipt_fix_md({"P1": "修好"}), workdir=fix["workdir"])
                h.drain_merge_auto_confirm(issue, "3.修-B1")
                retest = h.drain_auto_open(issue)
                self.assertEqual(retest["key"], "brief:4#2")
                passed = _receipt_done_md("通过", problems=[{**problem, "state": "已复测", "body": "扫码成功"}])
                h.submit_receipt(retest["fq_key"], passed, workdir=retest["workdir"])
                ask, = h.next(issue)["actions"]
                expected = "ask:入口:5:p0:r1" if with_release else "ask:合并主分支:mainline:p1:r1"
                self.assertEqual(ask["local_ask_key"], expected)

    def test_host_confirmed_stop_keeps_branch_and_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(Path(tmp), "trusted-stop", cli_worker=InProcessCliRunner())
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

    def test_explicit_reset_after_unverified_stop_starts_from_baseline(self) -> None:
        for reset in ("redo", "reset:true"):
            with self.subTest(reset=reset), tempfile.TemporaryDirectory() as tmp:
                h = Harness(Path(tmp), "unverified-stop-explicit-reset", cli_worker=InProcessCliRunner())
                h.forge.data["host_unavailable"] = True
                h.forge.save()
                issue, first = _open_stage31(h, "无宿主停妥后重做", retro=False, confirm={"合并进基线": "开"})
                pr = h.ensure_pr(issue, "3.1#1", head="a" * 40)
                h.submit_receipt(first["fq_key"], _receipt_done_md(), workdir=first["workdir"], prepare_pr=False)
                self.assertIs(self._record(h, issue, "stopped:brief:3.1#1")["host_verified"], False)
                if reset == "redo":
                    h.record(
                        "plan", issue,
                        _plan_md(2, [("3.1", "交付")], gates={"进入阶段交付": "自动"},
                                 confirm={"确认开工": "关"}, retro=False, redo=["3.1"]),
                        cwd_role=ROLE_PARTNER,
                    )
                else:
                    ask, = h.next(issue)["actions"]
                    self.assertEqual(ask["topic"], "合并进基线")
                    result = h.execute_action(ask)
                    h.record(
                        "confirm", issue, _confirm_md(decision="拒绝", reset=True),
                        refs=[result["ask_key"]], cwd_role=ROLE_PARTNER,
                    )
                second = h.drain_auto_open(issue)
                self.assertEqual(second["key"], "brief:3.1#2")
                self.assertEqual(second["branch"], first["branch"].removesuffix("-r1") + "-r2")
                self.assertIn("从需求基线创建", second["brief"])
                self.assertIn(f"上一轮 PR {pr['pr']} 仅供查阅", second["brief"])
                self.assertNotIn(pr["head"], second["brief"])
                self.assertNotIn("逐条处理旧 PR", second["brief"])

    def test_unverified_stop_starts_fresh_fix_batch_branch_without_a_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(Path(tmp), "fix-batch-no-host", cli_worker=InProcessCliRunner())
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
            h = Harness(Path(tmp), "nested-checkout", cli_worker=InProcessCliRunner())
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
            h = Harness(Path(tmp), "resume-after-push", cli_worker=InProcessCliRunner())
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
            h = Harness(Path(tmp), "manual-brief-workdir", cli_worker=InProcessCliRunner())
            issue, _ = _open_stage31(h, "手动简报目录错配", retro=False)
            before = h.issue_data(issue)
            for unit, attempt in (("4", 2), ("3.1", 1)):
                with self.subTest(unit=unit, attempt=attempt):
                    with mock.patch.dict(os.environ, XXN_LOOP_HOME=str(h.loop_home)):
                        workdir = default_workdir(before, unit, attempt)
                    result = h.cli(
                        "brief", "--issue", issue, "--stage", "3.1", "--attempt", "2",
                        "--workdir", workdir, cwd_role=ROLE_SCHED, expect_ok=None,
                    )
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("工作目录单元/尝试", result.stderr)
                    self.assertEqual(h.issue_data(issue), before)

    def test_manual_brief_rejects_other_issue_or_repo_workdir(self) -> None:
        for scope in ("issue", "repo"):
            with self.subTest(scope=scope), tempfile.TemporaryDirectory() as tmp:
                h = Harness(Path(tmp), "manual-brief-workdir-scope", cli_worker=InProcessCliRunner())
                issue, _ = _open_stage31(h, "手动简报目录归属", retro=False)
                other = h.new_issue("另一个需求")
                with mock.patch.dict(os.environ, XXN_LOOP_HOME=str(h.loop_home)):
                    valid = default_workdir(h.issue_data(issue), "3.1", 2)
                    if scope == "issue":
                        invalid = default_workdir(h.issue_data(other), "3.1", 2)
                    else:
                        invalid = str(Path(valid).with_name("other+repo"))
                before = h.store.read_bytes()
                args = ("--stage", "3.1", "--attempt", "2", "--workdir")
                result = h.cli("brief", "--issue", issue, *args, invalid, cwd_role=ROLE_SCHED, expect_ok=None)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(h.store.read_bytes(), before)
                repo, number = issue.rsplit("#", 1)
                h.cli("brief", "--issue", f"{repo}#0{number}", *args, valid, cwd_role=ROLE_SCHED)
                self.assertEqual(self._record(h, issue, "brief:3.1#2")["workdir"], valid)

    def test_pr_created_after_handoff_requires_a_new_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(Path(tmp), "pr-after-handoff", cli_worker=InProcessCliRunner())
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
                h = Harness(Path(tmp), "ambiguous-delivery-pr", cli_worker=InProcessCliRunner())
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


class Stage4PendingRepairs(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.h = Harness(root, "pending-repairs", cli_worker=InProcessCliRunner())
        self.issue, verify = _open_stage4(self.h, "阶段 4 修复期间补录问题", retro=False)
        problems = [
            {"pid": pid, "triage": "修", "state": "待修", "baseline": "s1", "body": pid}
            for pid in ("P1", "P2")
        ]
        self.h.submit_receipt(verify["fq_key"], _receipt_done_md("有问题", problems=problems),
                              workdir=verify["workdir"])
        self.first = self.h.drain_auto_open(self.issue)
        self.assertEqual(self.first["key"], "brief:3.修-B1#1")

    def add_problem(self, pid):
        self.h.record("problem", self.issue, f"---\npid: {pid}\nbaseline: s1\nrepro: 点击超时\n---\n补录 {pid}",
                      cwd_role=ROLE_PARTNER)

    def test_new_problems_during_repair_precede_retest(self):
        h, first = self.h, self.first
        main, _ = init_offline_repo(h.dir / "git", "demo", remote_url=f"https://github.com/{REPO}.git",
                                    baseline_branch=first["baseline_branch"])
        wt = h.dir / "repair"
        run_git(main, "worktree", "add", "--detach", str(wt), "HEAD")
        h.cli("claim", "--brief", first["fq_key"], real_cwd=wt)
        self.add_problem("P3")
        self.add_problem("P4")
        h.submit_receipt(first["fq_key"], _receipt_fix_md({"P1": "修好", "P2": "没修好"}), real_cwd=wt)
        h.drain_merge_auto_confirm(self.issue, "3.修-B1")
        action, = h.next(self.issue)["actions"]
        self.assertEqual(action["key"], f"open:{self.issue}:3.修-B2#1")
        self.assertEqual(action["problems"], ["P2", "P3", "P4"])
        second = h.execute_action(action)
        h.submit_receipt(second["fq_key"], _receipt_fix_md({"P2": "修好", "P3": "修好", "P4": "没修好"}),
                         workdir=second["workdir"])
        h.drain_merge_auto_confirm(self.issue, "3.修-B2")
        retest, = h.next(self.issue)["actions"]
        self.assertEqual(retest["key"], f"open:{self.issue}:4#2")
        h.check_final(self.issue)

    def finish_first(self, p2="修好"):
        self.h.submit_receipt(self.first["fq_key"], _receipt_fix_md({"P1": "修好", "P2": p2}),
                              workdir=self.first["workdir"])
        self.h.drain_merge_auto_confirm(self.issue, "3.修-B1")

    def test_all_fixed_retest(self):
        self.finish_first()
        action, = self.h.next(self.issue)["actions"]
        self.assertEqual(action["key"], f"open:{self.issue}:4#2")

    def test_unfixed_alone_retests_but_new_problem_reopens_all_pending(self):
        self.finish_first("没修好")
        action, = self.h.next(self.issue)["actions"]
        self.assertEqual(action["key"], f"open:{self.issue}:4#2")
        self.add_problem("P3")
        action, = self.h.next(self.issue)["actions"]
        self.assertEqual(action["unit"], "3.修-B2")
        self.assertEqual(action["problems"], ["P2", "P3"])

    def test_reopened_pid_after_merge_is_pending_again(self):
        self.finish_first()
        self.add_problem("P2")
        action, = self.h.next(self.issue)["actions"]
        self.assertEqual(action["unit"], "3.修-B2")
        self.assertEqual(action["problems"], ["P2"])

    def replay_triage(self, triage):
        self.finish_first("没修好")

        def set_triage(issue):
            for comment in issue["comments"]:
                record = parse_comment_record(comment)
                if record and record["key"] == "problem:P2:1":
                    record["triage"] = triage
                    comment["body"] = render_record_comment(issue["title"], record, "P2")

        self.h.mutate_issue(self.issue, set_triage)
        action, = self.h.next(self.issue)["actions"]
        return action

    def test_dispute_precedes_retest(self):
        self.assertEqual(self.replay_triage("有争议")["unit"], "裁决:problem:P2:1")

    def test_redesign_then_retriage_requires_new_repair(self):
        action = self.replay_triage("改设计")
        self.assertEqual(action["local_ask_key"], "ask:改设计:problem:P2:1")
        ask = self.h.execute_action(action)
        self.h.record("confirm", self.issue, _confirm_md(choice="改为修"),
                      refs=[ask["ask_key"]], cwd_role=ROLE_PARTNER)
        repair, = self.h.next(self.issue)["actions"]
        self.assertEqual(repair["unit"], "3.修-B2")
        self.assertEqual(repair["problems"], ["P2"])

    def test_redo_drops_previous_repairs(self):
        self.finish_first()
        plan = _plan_md(2, [("4", "环境验证")], gates={"进入环境验证": "自动"}, retro=False, redo=["4"])
        self.h.record("plan", self.issue, plan, cwd_role=ROLE_PARTNER)
        verify = self.h.drain_auto_open(self.issue)
        problem = {"pid": "P1", "triage": "修", "state": "待修", "baseline": "s2", "body": "复现"}
        self.h.submit_receipt(verify["fq_key"], _receipt_done_md("有问题", problems=[problem]),
                              workdir=verify["workdir"])
        action, = self.h.next(self.issue)["actions"]
        self.assertEqual(action["unit"], "3.修-B2")
        self.assertEqual(action["problems"], ["P1"])

    def test_failed_batch_needs_ruling_before_retest(self):
        receipt = _receipt_fix_md({"P1": "没修好", "P2": "没修好"}, status="卡住", reason="失败")
        self.h.submit_receipt(self.first["fq_key"], receipt, workdir=self.first["workdir"])
        action, = self.h.next(self.issue)["actions"]
        self.assertEqual(action["unit"], "裁决:receipt:3.修-B1#1")
