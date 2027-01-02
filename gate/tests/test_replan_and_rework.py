from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gate.scenarios.r4_scenarios import _open_stage4
from gate.scenarios.r5_scenarios import _open_stage31
from gate.scenarios.run_scenarios import (
    FULL_DESIGN_MD, OWNER, REPO, ROLE_PARTNER, ROLE_PATROL, ROLE_SCHED, Harness, InProcessCliRunner,
    _confirm_md, _plan_md, _receipt_done_md, _receipt_fix_md, _receipt_stuck_md,
)
from gate.tests.fs_fixtures import assert_bytes_unchanged, snapshot_bytes, write_bytes_exact
from gate.tests.verification_fixtures import STAGES, plan as verification_plan, report, workdir
from xxn_lite_loop.commands_merge_test import _targets
from xxn_lite_loop.engine import fold_issue, render_brief_body
from xxn_lite_loop.engine.policies import attempt_completion, verification_history
from xxn_lite_loop.pr_hydration import hydrate_issue_prs
from xxn_lite_loop.remote_path_guard import assert_no_remote_local_path_leaks
from xxn_lite_loop.schema import ValidationError


def rule(h, issue, outcome="超出授权"):
    ruling = h.drain_auto_open(issue)
    h.submit_ruling(ruling["fq_key"], f"---\noutcome: {outcome}\ninstructions: 核对复现步骤\n---\n",
                    workdir=ruling["workdir"])
    if outcome == "超出授权":
        ask, = h.next(issue)["actions"]
        return h.execute_action(ask)["ask_key"]


def pending_ruling(h, source):
    if source in ("problem", "unfixed"):
        issue, verify = _open_stage4(h, source)
        for n in range(1 if source == "problem" else 3):
            problem = dict(pid="P1", triage="有争议" if source == "problem" else "修",
                           state="待修", baseline=f"s{n}", body="空数据异常")
            problems = [problem]
            if source == "unfixed" and n < 2:
                problems.append(dict(problem, pid=f"P{n + 2}"))
            h.submit_receipt(verify["fq_key"], _receipt_done_md("有问题", problems=problems),
                             workdir=verify["workdir"])
            if source == "unfixed" and n < 2:
                fix = h.drain_auto_open(issue)
                h.submit_receipt(fix["fq_key"], _receipt_fix_md({"P1": "没修好", f"P{n + 2}": "修好"}), workdir=fix["workdir"])
                h.drain_merge_auto_confirm(issue, f"3.修-B{n + 1}", 1)
                verify = h.drain_auto_open(issue)
    else:
        issue, brief = _open_stage31(h, source)
        if source == "merge":
            for n in (1, 2):
                h.submit_receipt(brief["fq_key"], _receipt_done_md(), workdir=brief["workdir"])
                h.drain_merge_auto_confirm(issue, "3.1", n, do_merge=False, ensure_pr=False)
                h.set_pr_state(issue, f"3.1#{n}", ci="fail", detail="构建失败")
                h.execute_action(h.next(issue)["actions"][0])
                if n == 1:
                    brief = h.drain_auto_open(issue)
        else:
            h.submit_receipt(brief["fq_key"], _receipt_stuck_md(), workdir=brief["workdir"])
    return issue, rule(h, issue)


class ReplanAndRework(unittest.TestCase):
    def harness(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        return Harness(Path(tmp), "replan", cli_worker=InProcessCliRunner())

    def test_voiding_only_problem_keeps_failed_verification_awaiting_decision(self):
        h = self.harness()
        issue, verify = _open_stage4(h, "撤销误报")
        problem = dict(pid="P1", triage="修", state="待修", baseline="s1", body="导出失败")
        h.submit_receipt(verify["fq_key"], _receipt_done_md("有问题", problems=[problem]),
                         workdir=verify["workdir"], auto_stop=False)
        cid = fold_issue(h.issue_data(issue), OWNER).comment_id_by_key["problem:P1:1"]
        h.cli("void", "--issue", issue, "--comment", str(cid), "--reason", "误报", cwd_role=ROLE_PARTNER)
        h.stop_delivered(verify["fq_key"])
        self.assertFalse(fold_issue(h.issue_data(issue), OWNER).unit_attempts["4"][1].late_delivery)
        action, = h.next(issue)["actions"]
        self.assertEqual(action["topic"], "环境验证未过")
        ask = h.execute_action(action)["ask_key"]
        self.assertEqual(ask, "ask:验证未过:receipt:4#1")
        self.assertIn(ask, str(h.next(issue)["waiting"]))

    def _open_repair(self):
        h = self.harness()
        repos = {REPO: {"tracks": {"stable": {"base": "main", "test": "qa", "default_test": "qa"}}}}
        h.update_config(repos_config=repos)
        stages = [("4", "验证"), ("5", "上线")]
        issue, verify = _open_stage4(h, "仅修复批次合入后重开验收", stages=stages)
        h.forge.reload()
        h.forge.data["repos"][REPO].update(default_branch="main", branch_heads={"main": "a" * 40, "qa": "a" * 40},
                                          ancestry={"b" * 40: ["a" * 40]})
        h.forge.save()
        problem = dict(pid="P1", triage="修", state="待修", baseline="s1", body="导出失败")
        h.submit_receipt(verify["fq_key"], _receipt_done_md("有问题", problems=[problem]), workdir=verify["workdir"])
        fix = h.drain_auto_open(issue)
        h.ensure_pr(issue, "3.修-B1#1", head="b" * 40)
        return h, issue, fix, stages, repos

    def _assert_repair_targets(self, h, data, repos, landed):
        h.forge.reload()
        h.forge.data["repos"][REPO]["mainline_enforced"] = True
        with h._with_loop_home(h.real_home):
            hydrated = hydrate_issue_prs(h.forge, data, OWNER, force_mainline_check=True)
        evidence = hydrated["mainline_evidence"][REPO]
        if landed:
            merged = data["merged_prs"]["3.修-B1#1"]
            self.assertEqual(evidence["required_stage_commits"], [merged["landed_sha"]])
            self.assertEqual(evidence["expected_baseline_tip"], merged["baseline_tip_sha"])
        else:
            self.assertEqual(evidence["required_stage_commits"], [])
        self.assertEqual(_targets(fold_issue(hydrated, OWNER), {"repos_config": repos}, None), [(REPO, "qa", landed)])

    def _release(self, h, issue, outcome):
        ask = rule(h, issue, outcome)
        if ask:
            h.record("confirm", issue, _confirm_md(choice="放行"), refs=[ask], cwd_role=ROLE_PARTNER)

    def test_redo_verification_keeps_landed_repair_in_release_and_test_targets(self):
        for outcome in (None, "放行", "超出授权"):
            with self.subTest(outcome=outcome):
                h, issue, fix, stages, repos = self._open_repair()
                options = dict(status="卡住", reason="争议") if outcome else {}
                h.submit_receipt(fix["fq_key"], _receipt_fix_md({"P1": "修好"}, **options), workdir=workdir(fix))
                if outcome:
                    self._release(h, issue, outcome)
                h.drain_merge_auto_confirm(issue, "3.修-B1")
                retest = h.drain_auto_open(issue)
                h.submit_receipt(retest["fq_key"], _receipt_done_md("通过"), workdir=retest["workdir"])
                h.record("plan", issue, verification_plan(stages, ["4"]), cwd_role=ROLE_PARTNER)
                folded = fold_issue(h.issue_data(issue), OWNER)
                self.assertIsNone(folded.effective_latest_attempt("3.修-B1"))
                self.assertEqual(folded.problem("P1").state, "已修")
                events, gaps = verification_history(folded)
                self.assertEqual(gaps, [])
                self.assertEqual([e.unit for e in events], ["3.修-B1#1"])
                fresh = h.drain_auto_open(issue)
                self.assertEqual(fresh["key"], "brief:4#3")
                h.submit_receipt(fresh["fq_key"], _receipt_done_md("通过"), workdir=fresh["workdir"])
                self._assert_repair_targets(h, h.issue_data(issue), repos, landed=True)

    def test_repair_must_land_before_first_verification_redo(self):
        h, issue, fix, stages, repos = self._open_repair()
        h.submit_receipt(fix["fq_key"], _receipt_fix_md({"P1": "修好"}), workdir=workdir(fix))
        h.drain_merge_auto_confirm(issue, "3.修-B1")
        for version in (2, 3):
            h.record("plan", issue, verification_plan(stages, ["4"], version), cwd_role=ROLE_PARTNER)
        data = h.issue_data(issue)
        data["comments"][-1]["id"] += 2
        ids = fold_issue(data, OWNER).comment_id_by_key
        first, second = ids["plan:v2"], ids["plan:v3"]
        merged = data["merged_prs"]["3.修-B1#1"]
        valid = merged["after_comment_id"]
        for witness in (valid, ids[fix["key"]], first, first + 1, second, second + 1, None):
            with self.subTest(witness=witness):
                if witness is None:
                    merged.pop("after_comment_id")
                else:
                    merged["after_comment_id"] = witness
                folded = fold_issue(data, OWNER)
                self.assertFalse(folded.corrupted)
                landed = witness == valid
                self.assertEqual(folded.problem("P1").state, "已修" if landed else "待修")
                events, gaps = verification_history(folded)
                self.assertEqual([e.unit for e in events], ["3.修-B1#1"] if landed else [])
                self.assertEqual(bool(gaps), not landed)
                self._assert_repair_targets(h, data, repos, landed=landed)

    def test_rework_before_pr_creation_requires_proof_of_later_creation(self):
        h = self.harness()
        issue, first = _open_stage31(h, "返工后才建 PR", stages=STAGES, retro=False)
        h.submit_receipt(first["fq_key"], _receipt_stuck_md(), workdir=workdir(first), prepare_pr=False)
        rule(h, issue, "返工")
        second = h.drain_auto_open(issue)
        h.ensure_pr(issue, "3.1#2", pr=f"{REPO}#28", head="b" * 40)
        h.submit_receipt(second["fq_key"], _receipt_done_md(), workdir=workdir(second))
        h.drain_merge_auto_confirm(issue, "3.1", attempt=2)
        data = h.issue_data(issue)
        final = data["prs"]["3.1#2"]
        final.pop("merged_by", None)
        # The branch lookup for attempt 1 returns the PR created during attempt 2.
        final["created_at"] = "2026-01-01T20:21:10Z"
        data["prs"]["3.1#1"] = dict(final)
        folded = fold_issue(data, OWNER)
        first_attempt = folded.unit_attempts["3.1"][1]
        self.assertIsNone(first_attempt.receipt["delivery_pr"])
        stop_id = folded.comment_id_by_key[first_attempt.stopped["key"]]
        stop = next(c for c in data["comments"] if c["id"] == stop_id)
        stop["created_at"] = "2026-01-02T04:00:18+08:00"
        folded = fold_issue(data, OWNER)
        events, gaps = verification_history(folded)
        self.assertEqual(gaps, [])
        self.assertEqual([e.unit for e in events], ["3.1#2"])
        _, _, checks = render_brief_body(folded, "阶段", "4", 1, [])
        tests = [c for c in checks if isinstance(c, dict) and c["id"].startswith("TE-")]
        self.assertTrue(tests)
        self.assertTrue(all(c["verify_at"] == events[0].tip and not c["verify_from"] for c in tests))
        for created in (None, "invalid", "2026-01-01T19:59:59Z", "2026-01-01T20:00:18Z"):
            with self.subTest(created=created):
                data["prs"]["3.1#1"] = {**final, "created_at": created}
                self.assertTrue(verification_history(fold_issue(data, OWNER))[1])
        data["prs"]["3.1#1"] = dict(final)
        for attempt in (1, 2):
            folded = fold_issue(data, OWNER)
            folded.unit_attempts["3.1"][attempt].receipt.pop("delivery_pr")
            self.assertTrue(verification_history(folded)[1])
        data["merged_prs"].clear()
        with self.assertRaisesRegex(ValidationError, "基线提交"):
            render_brief_body(fold_issue(data, OWNER), "阶段", "4", 1, [])

    def test_rework_shared_pr_counts_only_confirmed_landing_without_platform_owner(self):
        h = self.harness()
        issue, first = _open_stage31(h, "同一 PR 返工", stages=STAGES, retro=False)
        h.ensure_pr(issue, "3.1#1", pr=f"{REPO}#21", head="a" * 40)
        h.submit_receipt(first["fq_key"], _receipt_stuck_md(), workdir=workdir(first))
        rule(h, issue, "返工")
        second = h.drain_auto_open(issue)
        h.ensure_pr(issue, "3.1#2", head="b" * 40)
        h.submit_receipt(second["fq_key"], _receipt_done_md(), workdir=workdir(second))
        h.drain_merge_auto_confirm(issue, "3.1", attempt=2)
        data = h.issue_data(issue)
        # GitHub and GitLab return the same final PR snapshot for both lookups.
        final = data["prs"]["3.1#2"]
        final.pop("merged_by", None)
        data["prs"]["3.1#1"] = dict(final)
        folded = fold_issue(data, OWNER)
        self.assertEqual(folded.unit_attempts["3.1"][1].receipt["delivery_pr"]["head"], "a" * 40)
        events, gaps = verification_history(folded)
        self.assertEqual(gaps, [])
        self.assertEqual([e.unit for e in events], ["3.1#2"])
        _, body, _ = render_brief_body(folded, "阶段", "4", 1, [])
        self.assertIn(events[0].tip, body)
        for change in ({"repo": "other/repo"}, {"base_branch": "other"}, {"pr": f"{REPO}#22"},
                       {"head": "c" * 40}, {"landed_sha": "d" * 40}, {"error": "无法确认归属"},
                       {"merged_by": None, "merge_order_unknown": True},
                       {"merged_by": "", "pr": f"{REPO}#22"}):
            with self.subTest(change=change):
                data["prs"]["3.1#1"] = {**final, **change}
                self.assertTrue(verification_history(fold_issue(data, OWNER))[1])
        data["prs"]["3.1#1"] = dict(final)
        folded = fold_issue(data, OWNER)
        folded.unit_attempts["3.1"][1].brief["branch"] += "-reset"
        self.assertTrue(verification_history(folded)[1])
        folded = fold_issue(data, OWNER)
        folded.confirms.clear()
        self.assertTrue(verification_history(folded)[1])
        data["merged_prs"]["3.1#2"].pop("after_comment_id")
        self.assertTrue(verification_history(fold_issue(data, OWNER))[1])
        data["merged_prs"].clear()
        with self.assertRaisesRegex(ValidationError, "基线提交"):
            render_brief_body(fold_issue(data, OWNER), "阶段", "4", 1, [])

    def test_redo_delivery_keeps_released_landing_in_verification_history(self):
        for outcome in ("放行", "超出授权"):
            with self.subTest(outcome=outcome):
                h = self.harness()
                issue, first = _open_stage31(h, "放行合入后重开交付", stages=STAGES, retro=False)
                h.submit_receipt(first["fq_key"], _receipt_stuck_md(), workdir=workdir(first))
                self._release(h, issue, outcome)
                h.drain_merge_auto_confirm(issue, "3.1")
                verify = h.drain_auto_open(issue)
                h.submit_receipt(verify["fq_key"], _receipt_done_md("通过"), workdir=workdir(verify))
                h.record("plan", issue, verification_plan(STAGES, ["3.1", "4"]), cwd_role=ROLE_PARTNER)
                second = h.drain_auto_open(issue)
                self.assertEqual(second["key"], "brief:3.1#2")
                h.submit_receipt(second["fq_key"], _receipt_done_md(), workdir=workdir(second))
                h.drain_merge_auto_confirm(issue, "3.1", attempt=2)
                events, gaps = verification_history(fold_issue(h.issue_data(issue), OWNER))
                self.assertEqual(gaps, [])
                self.assertEqual([e.unit for e in events], ["3.1#1", "3.1#2"])
                self.assertEqual(h.drain_auto_open(issue)["key"], "brief:4#2")

    def test_user_release_with_parent_stage_survives_merge(self):
        for unit in ("3.1", "3.修-B1"):
            with self.subTest(unit=unit):
                if unit == "3.1":
                    h = self.harness()
                    issue, brief = _open_stage31(h, "按交付单元答复", stages=STAGES, retro=False)
                    md = _receipt_stuck_md()
                else:
                    h, issue, brief, _, _ = self._open_repair()
                    md = _receipt_fix_md({"P1": "修好"}, status="卡住", reason="争议")
                h.submit_receipt(brief["fq_key"], md, workdir=workdir(brief))
                ask = rule(h, issue)
                h.record("confirm", issue, _confirm_md(choice="放行"), refs=[ask],
                         stage=unit, attempt=1, cwd_role=ROLE_PARTNER)
                h.drain_merge_auto_confirm(issue, unit)
                folded = fold_issue(h.issue_data(issue), OWNER)
                events, gaps = verification_history(folded)
                self.assertEqual(gaps, [])
                self.assertEqual([e.unit for e in events], [f"{unit}#1"])
                if unit == "3.修-B1":
                    self.assertEqual(folded.problem("P1").state, "已修")
                self.assertEqual(h.drain_auto_open(issue)["key"], "brief:4#1" if unit == "3.1" else "brief:4#2")

    def test_release_after_merge_or_after_redo_cannot_complete_repair(self):
        for outcome in ("放行", "超出授权"):
            with self.subTest(outcome=outcome):
                h, issue, fix, stages, _ = self._open_repair()
                md = _receipt_fix_md({"P1": "修好"}, status="卡住", reason="争议")
                h.submit_receipt(fix["fq_key"], md, workdir=workdir(fix))
                self._release(h, issue, outcome)
                h.drain_merge_auto_confirm(issue, "3.修-B1")
                data = h.issue_data(issue)
                folded = fold_issue(data, OWNER)
                unit = "3.修-B1"
                basis = attempt_completion(folded, unit, folded.unit_attempts[unit][1]).basis
                release_id = folded.comment_id_by_key[basis[1]]
                with self.subTest(boundary="合入早于放行"):
                    data["merged_prs"]["3.修-B1#1"]["after_comment_id"] = release_id - 1
                    before = fold_issue(data, OWNER)
                    self.assertIsNone(attempt_completion(before, unit, before.unit_attempts[unit][1]).basis)
                with self.subTest(boundary="重开早于放行"):
                    h.record("plan", issue, verification_plan(stages, ["4"]), cwd_role=ROLE_PARTNER)
                    data = h.issue_data(issue)
                    comments = data["comments"]
                    plan = comments.pop()
                    pos = next(i for i, c in enumerate(comments) if c["id"] == release_id)
                    for c in comments[pos:]:
                        c["id"] += 1
                    plan["id"] = release_id
                    comments.insert(pos, plan)
                    data["merged_prs"]["3.修-B1#1"]["after_comment_id"] += 1
                    after = fold_issue(data, OWNER)
                    self.assertIsNone(attempt_completion(after, unit, after.unit_attempts[unit][1]).basis)
                    self.assertEqual(after.problem("P1").state, "待修")

    def _assert_unlanded_repair(self, h, issue, repos):
        folded = fold_issue(h.issue_data(issue), OWNER)
        unit = "3.修-B1"
        self.assertIsNone(folded.effective_latest_attempt(unit))
        self.assertIsNone(attempt_completion(folded, unit, folded.unit_attempts[unit][1]).basis)
        self.assertEqual(verification_history(folded), ([], []))
        self.assertEqual(folded.problem("P1").state, "待修")
        self._assert_repair_targets(h, h.issue_data(issue), repos, landed=False)
        fresh, = h.next(issue)["actions"]
        self.assertEqual((fresh["unit"], fresh["problems"]), ("3.修-B2", ["P1"]))

    def test_redo_verification_stops_old_fix_but_keeps_problem(self):
        h, issue, old, stages, repos = self._open_repair()
        h.record("plan", issue, verification_plan(stages, ["4"]), cwd_role=ROLE_PARTNER)
        stop, = h.next(issue)["actions"]
        self.assertEqual(stop["key"], f"stop:{issue}:3.修-B1#1")
        h.submit_receipt(old["fq_key"], _receipt_fix_md({"P1": "修好"}), workdir=workdir(old))
        self.assertTrue(fold_issue(h.issue_data(issue), OWNER).by_key["receipt:3.修-B1#1"]["late"])
        self._assert_unlanded_repair(h, issue, repos)

    def test_redo_verification_stops_ruling_and_rejects_late_release(self):
        h, issue, fix, stages, repos = self._open_repair()
        md = _receipt_fix_md({"P1": "修好"}, status="卡住", reason="争议")
        h.submit_receipt(fix["fq_key"], md, workdir=workdir(fix))
        ruling = h.drain_auto_open(issue)
        h.record("plan", issue, verification_plan(stages, ["4"]), cwd_role=ROLE_PARTNER)
        stop, = json.loads(h.cli("next", "--issue", issue, "--json").stdout)["actions"]
        self.assertEqual(stop["key"], f"stop:{issue}:裁决:receipt:3.修-B1#1#1")
        release = h.write_md("ruling", "---\noutcome: 放行\ninstructions: 已核对\n---\n")
        result = InProcessCliRunner.run(
            ["--store", str(h.store), "--config", str(h.config), "ruling", "--brief", ruling["fq_key"],
             "--file", str(release)],
            cwd=h._resolve_target_cwd(workdir(ruling), None), env=dict(os.environ, XXN_LOOP_HOME=str(h.loop_home)))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(h.execute_action(stop)["stopped"])
        folded = fold_issue(h.issue_data(issue), OWNER)
        self.assertTrue(folded.by_key["ruling:裁决:receipt:3.修-B1#1#1"]["late"])
        self.assertTrue(folded.unit_attempts["裁决:receipt:3.修-B1#1"][1].late_delivery)
        self._assert_unlanded_repair(h, issue, repos)

    def test_redo_verification_retires_unmerged_release_and_pending_ask(self):
        for outcome in ("待答", "放行", "超出授权"):
            with self.subTest(outcome=outcome):
                h, issue, fix, stages, repos = self._open_repair()
                md = _receipt_fix_md({"P1": "修好"}, status="卡住", reason="争议")
                h.submit_receipt(fix["fq_key"], md, workdir=workdir(fix))
                if outcome == "待答":
                    ask = rule(h, issue)
                else:
                    self._release(h, issue, outcome)
                    h.drain_merge_auto_confirm(issue, "3.修-B1", do_merge=False)
                    merge, = h.next(issue)["actions"]
                    self.assertEqual(merge["type"], "合进基线")
                h.record("plan", issue, verification_plan(stages, ["4"]), cwd_role=ROLE_PARTNER)
                if outcome == "待答":
                    folded = fold_issue(h.issue_data(issue), OWNER)
                    self.assertTrue(folded.is_ask_voided_by_redo(folded.asks[ask]))
                else:
                    result = h.execute_action(merge)
                    self.assertEqual(result["status"], "已失效")
                    self.assertFalse(result["merged"])
                self._assert_unlanded_repair(h, issue, repos)

    def test_new_landing_after_voiding_only_problem_triggers_verification(self):
        h = self.harness()
        issue, verify = _open_stage4(h, "撤销误报后有新交付", retro=False)
        problem = dict(pid="P1", triage="修", state="待修", baseline="s1", body="导出失败")
        h.submit_receipt(verify["fq_key"], _receipt_done_md("有问题", problems=[problem]), workdir=verify["workdir"])
        cid = fold_issue(h.issue_data(issue), OWNER).comment_id_by_key["problem:P1:1"]
        h.cli("void", "--issue", issue, "--comment", str(cid), "--reason", "误报", cwd_role=ROLE_PARTNER)
        self.assertEqual(h.next(issue)["actions"][0]["topic"], "环境验证未过")
        h.record("plan", issue, verification_plan(STAGES), cwd_role=ROLE_PARTNER)
        delivery = h.drain_auto_open(issue)
        h.submit_receipt(delivery["fq_key"], report(_receipt_done_md(), {"impact": "TE-1|扫码重试"}),
                         workdir=workdir(delivery))
        h.drain_merge_auto_confirm(issue, "3.1")
        action, = json.loads(h.cli("next", "--issue", issue, "--json").stdout)["actions"]
        self.assertEqual(action["key"], f"open:{issue}:4#2")

    def test_active_ruling_requires_immediately_effective_plan(self):
        stages = [("2", "规划"), ("4", "验证")]
        plan = _plan_md(2, stages, redo=["2", "4"])
        for source in ("unit", "merge", "problem", "unfixed"):
            with self.subTest(source=source):
                h = self.harness()
                issue, ask = pending_ruling(h, source)
                problem = source in ("problem", "unfixed")
                choice = "回需求规划" if problem else "改计划"
                h.record("confirm", issue, _confirm_md(choice=choice), refs=[ask], cwd_role=ROLE_PARTNER)
                self.assertIn(ask, str(h.next(issue)["waiting"]))
                confirm = fold_issue(h.issue_data(issue), OWNER).confirms_by_ask[ask]["key"]
                other = h.ask_downgrade(issue, "直行")["key"]
                invalid = [(plan, refs) for refs in ([], [confirm], [ask + "0"], [ask, other])]
                if problem:
                    invalid.extend([(_plan_md(2, stages, redo=["2"]), [ask]),
                                    (_plan_md(2, stages[::-1], redo=["2", "4"]), [ask])])
                for md, refs in invalid:
                    with self.subTest(refs=refs, plan=md[:65]):
                        before = snapshot_bytes(h.store)
                        log = h.loop_home / "write-log.jsonl"
                        before_log = snapshot_bytes(log)
                        result = h.record("plan", issue, md, refs=refs, cwd_role=ROLE_PARTNER, expect_ok=False)
                        self.assertEqual(result.returncode, 1)
                        self.assertIn(ask, result.stderr)
                        assert_bytes_unchanged(h.store, before)
                        assert_bytes_unchanged(log, before_log)
                h.record("plan", issue, plan, refs=[ask], cwd_role=ROLE_PARTNER)
                self.assertEqual(h.next(issue)["actions"][0]["unit"], "2")
                h.record("plan", issue, _plan_md(3, stages), cwd_role=ROLE_PARTNER)

    def test_back_to_planning_retests_instead_of_repeating_the_same_ruling(self):
        for source, attempt in (("problem", 2), ("unfixed", 4)):
            with self.subTest(source=source):
                h = self.harness()
                issue, ask = pending_ruling(h, source)
                h.record("confirm", issue, _confirm_md(choice="回需求规划"), refs=[ask], cwd_role=ROLE_PARTNER)
                plan = _plan_md(2, [("2", "规划"), ("4", "验证")], redo=["2", "4"],
                                gates={"进入环境验证": "自动"}, confirm={"需求设计": "关"})
                h.record("plan", issue, plan, refs=[ask], cwd_role=ROLE_PARTNER)
                planning = h.drain_auto_open(issue)
                h.submit_receipt(planning["fq_key"], _receipt_done_md(), workdir=planning["workdir"])
                verify = h.drain_auto_open(issue)
                self.assertEqual(verify["key"], f"brief:4#{attempt}")

    def test_back_to_planning_keeps_other_repairs_pending(self):
        h = self.harness()
        issue, verify = _open_stage4(h, "改设计与待修并存")
        problems = [dict(pid="P1", triage="改设计", state="待修", baseline="s1", body="改设计"),
                    dict(pid="P2", triage="修", state="待修", baseline="s1", body="导出失败")]
        h.submit_receipt(verify["fq_key"], _receipt_done_md("有问题", problems=problems), workdir=verify["workdir"])
        ask = h.execute_action(h.next(issue)["actions"][0])["ask_key"]
        h.record("confirm", issue, _confirm_md(choice="回需求规划"), refs=[ask], cwd_role=ROLE_PARTNER)
        plan = _plan_md(2, [("2", "规划"), ("4", "验证")], redo=["2", "4"], confirm={"需求设计": "关"})
        h.record("plan", issue, plan, refs=[ask], cwd_role=ROLE_PARTNER)
        planning = h.drain_auto_open(issue)
        h.submit_receipt(planning["fq_key"], _receipt_done_md(), workdir=planning["workdir"])
        h.execute_action(h.next(issue)["actions"][0])
        out = h.next(issue)
        self.assertEqual(len(out["actions"]), 1, out)
        fix = out["actions"][0]
        self.assertEqual(fix["unit"], "3.修-B1")
        self.assertEqual(fix["problems"], ["P2"])

    def test_redesign_ruling_only_retires_the_disputed_problem(self):
        h = self.harness()
        issue, verify = _open_stage4(h, "争议改设计后继续修复")
        problems = [dict(pid="P1", triage="修", state="待修", baseline="s1", body="导出失败"),
                    dict(pid="P2", triage="有争议", state="待修", baseline="s1", body="导出格式待定")]
        h.submit_receipt(verify["fq_key"], _receipt_done_md("有问题", problems=problems), workdir=verify["workdir"])
        ruling = h.drain_auto_open(issue)
        h.submit_ruling(ruling["fq_key"], "---\noutcome: 问题分诊\ninstructions: 调整格式\ntriage: {P2: 改设计}\n---\n",
                        workdir=ruling["workdir"])
        ask = h.execute_action(h.next(issue)["actions"][0])["ask_key"]
        h.record("confirm", issue, _confirm_md(choice="回需求规划"), refs=[ask], cwd_role=ROLE_PARTNER)
        plan = _plan_md(2, [("2", "规划"), ("4", "验证")], redo=["2", "4"])
        h.record("plan", issue, plan, refs=[ask], cwd_role=ROLE_PARTNER)
        planning = h.drain_auto_open(issue)
        h.submit_receipt(planning["fq_key"], _receipt_done_md(), workdir=planning["workdir"])
        approval = h.execute_action(h.next(issue)["actions"][0])["ask_key"]
        h.record("confirm", issue, _confirm_md(decision="同意"), refs=[approval], cwd_role=ROLE_PARTNER)
        action, = h.next(issue)["actions"]
        self.assertEqual((action["unit"], action["problems"]), ("3.修-B1", ["P1"]))
        self.assertIn("problem:P1:1", action["refs"])
        fresh = h.execute_action(action)
        out = json.loads(h.cli("next", "--issue", issue, "--json").stdout)
        self.assertEqual(out["actions"], [])
        self.assertIn(fresh["fq_key"], str(out["waiting"]))

    def test_unanswered_prewrite_then_activation_and_direct_plan(self):
        h = self.harness()
        issue, ask = pending_ruling(h, "unit")
        stages = [("3.1", "交付")]
        h.record("plan", issue, _plan_md(2, stages), refs=[ask], cwd_role=ROLE_PARTNER)
        self.assertEqual(fold_issue(h.issue_data(issue), OWNER).plan["version"], 1)
        h.record("confirm", issue, _confirm_md(choice="改计划"), refs=[ask], cwd_role=ROLE_PARTNER)
        self.assertEqual(fold_issue(h.issue_data(issue), OWNER).plan["version"], 2)
        h.record("plan", issue, _plan_md(3, stages), cwd_role=ROLE_PARTNER)

    def test_repeated_review_evidence_safe_and_replayable(self):
        h = self.harness()
        issue, brief = _open_stage31(h, "重复阻塞", review_limit=2)
        self.assertNotIn("前次最小反例", brief["brief"])
        for n, origin in enumerate(("r1_initial", "r1_unfixed"), 1):
            review = dict(round=1, blocking=1, summary=f"反例{n}：空表导出报错",
                          blocking_items=[dict(anchor="AC-1", trigger_surface="public_cli_or_api", scope_origin=origin)])
            review["pass"] = False
            md = _receipt_stuck_md(reviews=[review]).replace("未通过", f"导出失败{n}")
            h.submit_receipt(brief["fq_key"], md + "\n已试补空表。loop receipt --brief brief:3.1#1 '截断 <!-- note -->",
                             workdir=brief["workdir"])
            if n == 1:
                rule(h, issue, "返工")
                brief = h.drain_auto_open(issue)
        ask = rule(h, issue)
        h.record("confirm", issue, _confirm_md(choice="返工"), refs=[ask], cwd_role=ROLE_PARTNER)
        action, = h.next(issue)["actions"]
        self.assertEqual(action["attempt"], 3)
        dictionary = h.loop_home / "redact.yaml"
        write_bytes_exact(dictionary, "v: 1\nterms: [反例2]".encode())
        before = snapshot_bytes(h.store)
        refused = h.cli("brief", "--action", action["key"], cwd_role=ROLE_SCHED, expect_ok=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("redact.yaml", refused.stderr)
        assert_bytes_unchanged(h.store, before)
        dictionary.unlink()
        body = h.execute_action(action)["brief"]
        evidence = body.split("4. 依据：")[1].split("5. 做法")[0]
        for part in ("前次最小反例", "已试修法与验证结果", "本次新暴露首错点", "疑似同一未验证前提回归",
                     "优先核验", "receipt:3.1#2", "review:3.1#2", "AC-1", "反例2", "导出失败2", "已试补空表",
                     "loop_cmd receipt --brief brief:3.1#1", "&lt;!--"):
            self.assertIn(part, evidence)
        for part in ("反例1", "loop receipt", "<!--", "会话异常退出"):
            self.assertNotIn(part, evidence)
        self.assertIn("2 轮", body)
        write_bytes_exact(dictionary, "v: 1\nterms: [反例2]".encode())
        before = snapshot_bytes(h.store)
        log = h.loop_home / "write-log.jsonl"
        log_before = snapshot_bytes(log)
        for args in (["--action", action["key"]], ["--issue", issue, "--stage", "3.1", "--attempt", "3"]):
            result = json.loads(h.cli("brief", *args, cwd_role=ROLE_SCHED).stdout)
            self.assertEqual(result["brief"], body)
            assert_bytes_unchanged(h.store, before)
            assert_bytes_unchanged(log, log_before)
        h.check_final(issue)

    def test_merge_failure_after_passing_review_preserves_both_results(self):
        h = self.harness()
        issue, first = _open_stage31(h, "复核通过后合入失败", review_limit=2)
        item = dict(anchor="AC-1", trigger_surface="public_cli_or_api", scope_origin="r1_initial")
        reviews = [
            {"round": 1, "pass": False, "blocking": 1, "blocking_items": [item], "summary": "空表导出异常"},
            {"round": 2, "pass": True, "blocking": 0, "summary": "空表导出复测通过"},
        ]
        h.submit_receipt(first["fq_key"], _receipt_done_md(reviews=reviews), workdir=first["workdir"])
        h.drain_merge_auto_confirm(issue, "3.1", 1, do_merge=False, ensure_pr=False)
        h.set_pr_state(issue, "3.1#1", ci="fail", detail="切页超时，日志：loop receipt --brief brief:3.1#1 '截断")
        h.execute_action(h.next(issue)["actions"][0])
        second = h.drain_auto_open(issue)
        self.assertEqual(second["branch"], first["branch"])
        evidence = second["brief"].split("4. 依据：")[1].split("5. 做法")[0]
        self.assertIn("证据不足待复现", evidence)
        self.assertRegex(evidence, r"前次最小反例：.*review:3\.1#1-r1.*空表导出异常")
        self.assertRegex(evidence, r"已试修法与验证结果：.*receipt:3\.1#1.*review:3\.1#1-r2.*空表导出复测通过")
        self.assertIn("本次新暴露首错点：（merge:3.1#1:失败）CI 不过 切页超时", evidence)
        self.assertIn("loop_cmd receipt", evidence)
        self.assertNotIn("loop receipt", evidence)
        h.check_final(issue)

    def test_independent_fix_failure(self):
        h = self.harness()
        issue, verify = _open_stage4(h, "独立故障")
        problems = [dict(pid=p, triage="修", state="待修", baseline="s1", repro=f"复现{p}") for p in ("P1", "P2")]
        h.submit_receipt(verify["fq_key"], _receipt_done_md("有问题", problems=problems), workdir=verify["workdir"])
        fix = h.drain_auto_open(issue)
        h.submit_receipt(fix["fq_key"], _receipt_fix_md({"P1": "没修好", "P2": "修好"}, status="卡住", reason="失败"),
                         workdir=fix["workdir"])
        rule(h, issue, "返工")
        fix = h.drain_auto_open(issue)
        md = _receipt_fix_md({"P1": "修好", "P2": "没修好"}, status="卡住", reason="失败")
        md = md.replace('C1, ok: false', 'C1, ok: true').replace("检查项 C1", "P1 通过").replace("检查项 C2", "P2 空值失败")
        md = md.replace("checks:\n", 'checks:\n  - {id: impact, ok: false, evidence: "修复未完成"}\n')
        h.submit_receipt(fix["fq_key"], md, workdir=fix["workdir"])
        ask = rule(h, issue)
        h.record("confirm", issue, _confirm_md(choice="返工"), refs=[ask], cwd_role=ROLE_PARTNER)
        third = h.drain_auto_open(issue)
        self.assertEqual(third["problems"], ["P1", "P2"])
        evidence = third["brief"].split("4. 依据：")[1].split("5. 做法")[0]
        for part in ("独立新故障", "P1=修好", "P2=没修好", "P1 通过", "P2 空值失败", "复现P2", "receipt:3.修-B1#2"):
            self.assertIn(part, evidence)
        h.check_final(issue)

    def test_lost_replacement_does_not_reuse_earlier_evidence(self):
        h = self.harness()
        issue, brief = _open_stage31(h, "会话换新")
        h.submit_receipt(brief["fq_key"], _receipt_stuck_md() + "首轮旧证据", workdir=brief["workdir"])
        rule(h, issue, "返工")
        second = h.drain_auto_open(issue)
        self.assertIn("证据不足待复现", second["brief"])
        self.assertNotIn("会话异常退出换新", second["brief"])
        self._replace(h, issue, second, "失联")

    def test_late_receipt_is_only_noted(self):
        h = self.harness()
        issue, first = _open_stage31(h, "迟到")
        self._replace(h, issue, first, "上下文过长", late=True)

    def _replace(self, h, issue, brief, finding, late=False):
        attempt = int(brief["key"].rsplit("#", 1)[1])
        h.record("patrol", issue, f'---\nfinding: {finding}\ntarget: {brief["key"]}\nevidence: 中断\n---\n',
                 stage="3.1", attempt=attempt, cwd_role=ROLE_PATROL)
        if late:
            h.submit_receipt(brief["fq_key"], _receipt_stuck_md() + "迟交细节", workdir=brief["workdir"], auto_stop=False)
        h.stop_delivered(brief["fq_key"])
        body = h.drain_auto_open(issue)["brief"]
        self.assertIn("会话异常退出换新", body)
        self.assertIn("证据缺口", body)
        self.assertEqual("迟到，未采信" in body, late)
        self.assertNotIn("迟交细节", body)
        self.assertNotIn("首轮旧证据", body)

    def test_recheck_after_lock_and_existing_plan_replay(self):
        h = self.harness()
        issue, ask = pending_ruling(h, "unit")
        stale = fold_issue(h.issue_data(issue), OWNER)
        h.record("confirm", issue, _confirm_md(choice="改计划"), refs=[ask], cwd_role=ROLE_PARTNER)
        current = fold_issue(h.issue_data(issue), OWNER)
        before = snapshot_bytes(h.store)
        stages = [("3.1", "交付")]
        with patch("xxn_lite_loop.write_ops.fold_issue_for_command", side_effect=[stale, current]):
            result = h.record("plan", issue, _plan_md(2, stages), cwd_role=ROLE_PARTNER, expect_ok=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn(ask, result.stderr)
        assert_bytes_unchanged(h.store, before)
        replay = h.record("plan", issue, _plan_md(1, stages), cwd_role=ROLE_PARTNER)
        self.assertIn("已存在", replay.stdout)
        assert_bytes_unchanged(h.store, before)

    def test_redesign_and_route_redo_are_not_failures(self):
        for redesign in (True, False):
            with self.subTest(redesign=redesign):
                h = self.harness()
                issue, first = _open_stage31(h, "重做")
                h.submit_receipt(first["fq_key"], _receipt_done_md(), workdir=first["workdir"])
                if redesign:
                    h.record_design(issue, FULL_DESIGN_MD.replace("门店", "分店"))
                    ask = h.execute_action(h.next(issue)["actions"][0])["ask_key"]
                    h.record("confirm", issue, _confirm_md(decision="同意"), refs=[ask], cwd_role=ROLE_PARTNER)
                plan = _plan_md(2, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"},
                                redo=[] if redesign else ["3.1"])
                h.record("plan", issue, plan, cwd_role=ROLE_PARTNER)
                body = h.drain_auto_open(issue)["brief"]
                self.assertIn("非失败重开", body)
                self.assertIn("design:v2" if redesign else "plan:v2", body)
                self.assertNotIn("前次最小反例", body)

    def test_legacy_review_and_local_path_in_history(self):
        h = self.harness()
        issue, ask = pending_ruling(h, "unit")
        h.record("confirm", issue, _confirm_md(choice="返工"), refs=[ask], cwd_role=ROLE_PARTNER)
        folded = fold_issue(h.issue_data(issue), OWNER)
        att = folded.unit_attempts["3.1"][1]
        review_key = "review:3.1#1-r1"
        att.reviews.append({"key": review_key, "round": 1, "blocking": 1, "pass": False})
        folded.comment_body_by_key[review_key] = "旧反例 /Users/test/private.txt " + "长日志" * 500
        _, body, _ = render_brief_body(folded, "阶段", "3.1", 2, [])
        self.assertIn("证据缺口", body)
        self.assertIn(review_key, body)
        self.assertLess(body.count("长日志"), 100)
        with self.assertRaisesRegex(ValidationError, "本机路径"):
            assert_no_remote_local_path_leaks(body)

    def test_continue_after_question_has_no_failure_evidence(self):
        h = self.harness()
        issue, brief = _open_stage31(h, "答复续接")
        md = """---
status: 待确认
checks: [{id: C1, ok: false, evidence: "格式未定"}]
question: 选哪种格式？
options: ["表格", "文本"]
after_confirm: 继续
---
等待格式选择"""
        h.submit_receipt(brief["fq_key"], md, workdir=brief["workdir"])
        ask = h.execute_action(h.next(issue)["actions"][0])["ask_key"]
        h.record("confirm", issue, _confirm_md(choice="表格"), refs=[ask], cwd_role=ROLE_PARTNER)
        body = h.drain_auto_open(issue)["brief"]
        self.assertIn("非失败重开", body)
        self.assertNotIn("前次最小反例", body)

    def test_paused_replan_still_requires_the_ruling_ask(self):
        for source, choice in (("unit", "改计划"), ("problem", "回需求规划")):
            with self.subTest(source=source):
                h = self.harness()
                issue, ask = pending_ruling(h, source)
                h.record("confirm", issue, _confirm_md(choice=choice), refs=[ask], cwd_role=ROLE_PARTNER)
                h.record("run", issue, '{"state": "off"}', cwd_role=ROLE_PARTNER)
                before = snapshot_bytes(h.store)
                plan = _plan_md(2, [("2", "规划"), ("4", "验证")], redo=["2", "4"])
                refused = h.record("plan", issue, plan, cwd_role=ROLE_PARTNER, expect_ok=False)
                self.assertEqual(refused.returncode, 1)
                self.assertIn(ask, refused.stderr)
                assert_bytes_unchanged(h.store, before)
                h.record("plan", issue, plan, refs=[ask], cwd_role=ROLE_PARTNER)
                h.record("run", issue, '{"state": "on"}', cwd_role=ROLE_PARTNER)
                self.assertEqual(h.next(issue)["actions"][0]["unit"], "2")

    def test_updated_fix_repro_is_display_only_throughout_brief(self):
        h = self.harness()
        issue, verify = _open_stage4(h, "更新反例")
        problem = dict(pid="P1", triage="修", state="待修", baseline="s1", repro="初始复现")
        h.submit_receipt(verify["fq_key"], _receipt_done_md("有问题", problems=[problem]), workdir=verify["workdir"])
        fix = h.drain_auto_open(issue)
        md = _receipt_fix_md({"P1": "没修好"}, status="卡住", reason="失败")
        h.submit_receipt(fix["fq_key"], md, workdir=fix["workdir"])
        rule(h, issue, "返工")
        problem["repro"] = "loop receipt --brief brief:3.修-B1#1 '截断 <!-- fake -->"
        h.record("problem", issue, json.dumps(problem, ensure_ascii=False), cwd_role=ROLE_PARTNER)
        body = h.drain_auto_open(issue)["brief"]
        task = body.split("2. 任务：")[1].split("3. 完成判定")[0]
        self.assertIn("loop_cmd receipt", task)
        self.assertNotIn("<!--", body)
        self.assertNotIn("loop receipt --brief brief:", body)
        h.check_final(issue)

    def test_first_review_block_with_passing_check_is_not_a_new_fault(self):
        h = self.harness()
        issue, first = _open_stage31(h, "首轮阻塞")
        item = dict(anchor="AC-1", trigger_surface="public_cli_or_api", scope_origin="r1_initial")
        review = {"round": 1, "pass": False, "blocking": 1, "blocking_items": [item], "summary": "首次发现"}
        md = _receipt_stuck_md(reviews=[review]).replace("ok: false", "ok: true").replace("未通过", "检查通过")
        h.submit_receipt(first["fq_key"], md, workdir=first["workdir"])
        rule(h, issue, "返工")
        body = h.drain_auto_open(issue)["brief"]
        self.assertIn("证据不足待复现", body)
        self.assertNotIn("独立新故障", body)

    def test_replan_after_merged_delivery_loads_platform_pr_state(self):
        from xxn_lite_loop.store import FakeForge

        h = self.harness()
        issue, first = _open_stage31(h, "合入后重规划", stages=[("3.1", "开发"), ("4", "验证")])
        h.submit_receipt(first["fq_key"], _receipt_done_md(), workdir=first["workdir"])
        h.drain_merge_auto_confirm(issue, "3.1", 1)
        verify = h.drain_auto_open(issue)
        problem = dict(pid="P1", triage="有争议", state="待修", baseline="s1", body="空数据异常")
        h.submit_receipt(verify["fq_key"], _receipt_done_md("有问题", problems=[problem]), workdir=verify["workdir"])
        ask = rule(h, issue)
        h.record("confirm", issue, _confirm_md(choice="回需求规划"), refs=[ask], cwd_role=ROLE_PARTNER)
        get_issue = FakeForge.get_issue
        get_pr = FakeForge.get_pr
        order = h.issue_data(issue)["merged_prs"]["3.1#1"]["after_comment_id"]

        def with_order(forge, *args, **kwargs):
            pr = get_pr(forge, *args, **kwargs)
            return dict(pr, after_comment_id=order) if pr else None

        def without_prs(forge, ref):
            return dict(get_issue(forge, ref), prs={}, merged_prs={})

        before = snapshot_bytes(h.store)
        plan = _plan_md(2, [("2", "规划"), ("4", "验证")], redo=["2", "4"])
        with (
            patch.object(FakeForge, "get_issue", without_prs),
            patch.object(FakeForge, "get_pr", with_order),
            patch.object(FakeForge, "self_hydrated_prs", False),
        ):
            with patch.object(FakeForge, "get_pr", return_value={"error": "合并顺序不明"}):
                unknown = h.record("plan", issue, plan, cwd_role=ROLE_PARTNER, expect_ok=False)
                self.assertEqual(unknown.returncode, 1)
                self.assertIn(ask, unknown.stderr)
                self.assertIn("合并顺序不明", unknown.stderr)
                assert_bytes_unchanged(h.store, before)
            refused = h.record("plan", issue, plan, cwd_role=ROLE_PARTNER, expect_ok=False)
            self.assertEqual(refused.returncode, 1)
            self.assertIn(ask, refused.stderr)
            assert_bytes_unchanged(h.store, before)
            h.record("plan", issue, plan, refs=[ask], cwd_role=ROLE_PARTNER)
        self.assertEqual(h.next(issue)["actions"][0]["unit"], "2")
