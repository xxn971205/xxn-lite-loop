"""Unit tests for 0.4 brief replay returning full persisted body (Issue #111 PR-2b)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(REPO_ROOT / "src"), str(REPO_ROOT / "gate" / "checker"), str(REPO_ROOT / "gate" / "scenarios")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import indep_checker  # noqa: E402
from run_scenarios import (  # noqa: E402
    FULL_DESIGN_MD,
    OWNER,
    REPO,
    ROLE_PARTNER,
    ROLE_SCHED,
    Harness,
    _plan_md,
    _receipt_done_md,
    _receipt_fix_md,
    _run_md,
)
from xxn_lite_loop.engine.actions import _ask_action, _open_action_readiness, _open_unit_action  # noqa: E402
from xxn_lite_loop.engine.fold import fold_issue  # noqa: E402
from xxn_lite_loop.engine.render import compute_labels, render_brief_body  # noqa: E402
from xxn_lite_loop.engine.state import FoldedIssue, FoldedProblem, UnitAttempt, _extract_comment_human_body  # noqa: E402
from xxn_lite_loop.schema import render_record_comment  # noqa: E402


class TestBriefReplayFullBody(unittest.TestCase):
    def test_fix_brief_splits_smoke_from_full_retest_and_keeps_legacy_repro(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            h = Harness(Path(td), "fix-brief-smoke")
            issue = h.new_issue("修复冒烟", with_design_record=True)
            plan = _plan_md(1, [("4", "环境验证")], gates={"进入环境验证": "自动"})
            h.record("plan", issue, plan, cwd_role=ROLE_PARTNER)
            h.record("run", issue, _run_md("on"), cwd_role=ROLE_PARTNER)
            verify = h.drain_auto_open(issue)
            common = dict(triage="修", state="待修", baseline="s1")
            problems = [
                dict(common, pid="P1", repro="bench --all", smoke_repro="bench --one"),
                dict(common, pid="P2", repro="check legacy"),
                dict(common, pid="P3", repro="other full", smoke_repro="other quick"),
            ]
            h.submit_receipt(verify["fq_key"], _receipt_done_md(result="有问题", problems=problems),
                             workdir=verify["workdir"])
            fix = h.drain_auto_open(issue)
            self.assertEqual(fix["key"], "brief:3.修-B1#1")
            task, rest = fix["brief"].split("3. 完成判定：")
            checks, rest = rest.split("4. 依据：")
            basis = rest.split("5. 做法与方法论：")[0]
            for section in (task, checks):
                self.assertIn("bench --one", section)
                self.assertNotIn("bench --all", section)
            self.assertIn("P2（复现：check legacy）", task)
            self.assertIn("P2（baseline=s1，repro=check legacy）", checks)
            self.assertEqual(basis.count("bench --all"), 1)
            self.assertIn("阶段 4#2", basis)

            fixes = _receipt_fix_md({"P1": "修好", "P2": "修好", "P3": "修好"})
            h.submit_receipt(fix["fq_key"], fixes, workdir=fix["workdir"])
            h.drain_merge_auto_confirm(issue, "3.修-B1")
            retest = h.drain_auto_open(issue)
            self.assertEqual(retest["key"], "brief:4#2")
            repeated = [dict(common, pid="P1", repro="bench --all"), dict(common, pid="P3")]
            h.submit_receipt(retest["fq_key"], _receipt_done_md(result="有问题", problems=repeated),
                             workdir=retest["workdir"])
            second = h.drain_auto_open(issue)["brief"]
            self.assertIn("P1（复现：bench --all）", second)
            self.assertIn("P3（复现：other full）", second)
            self.assertNotIn("smoke_repro", second)
            self.assertNotIn("bench --one", second)

    def test_problem_updates_inherit_target_and_drop_stale_smoke(self) -> None:
        first = dict(repro="full", smoke_repro="quick", repo="o/lib")
        for update, expected in [
            ({}, "quick"), ({"smoke_repro": ""}, ""), ({"smoke_repro": "new"}, "new"),
            ({"repro": "other"}, ""), ({"repro": "other", "smoke_repro": "new"}, "new"),
        ]:
            with self.subTest(update=update):
                comments = []
                for i, fields in enumerate((first, update), 1):
                    rec = dict(v=1, kind="problem", key=f"problem:P1:{i}", pid="P1", by="搭档",
                               stage="", refs=[], at="2026-06-01T00:00:00Z", triage="修", state="待修",
                               baseline="s1")
                    rec.update(fields)
                    comments.append(dict(id=i, author=OWNER, body=render_record_comment("修复", rec, "问题")))
                folded = fold_issue(dict(repo=REPO, number=1, title="修复", comments=comments), OWNER)
                self.assertFalse(folded.corrupted)
                problem = folded.problems["P1"]
                self.assertEqual(problem.repro, update.get("repro", "full"))
                self.assertEqual(problem.smoke_repro, expected)
                self.assertEqual(problem.repo, "o/lib")
                action = _open_unit_action(folded, {}, "3.修-B1", 1)
                self.assertEqual((action["repo"], action["repos"]), ("o/lib", ["o/lib"]))
                _, body, _ = render_brief_body(folded, "修复", "3.修-B1", 1, [])
                self.assertIn("仓库：o/lib |", body)
                if expected:
                    self.assertIn(problem.repro, body.split("4. 依据：")[1])
                else:
                    self.assertNotIn("quick", body)

    def test_fix_batch_only_narrows_to_a_shared_explicit_repo(self) -> None:
        folded = FoldedIssue({"repo": REPO, "number": 1, "title": "跨仓修复"}, f"{REPO}#1", OWNER)
        folded.intake = {"repos": [REPO, "o/lib"]}
        folded.problems = {
            "P1": FoldedProblem("P1", {}, "修", "待修", "s1"),
            "P2": FoldedProblem("P2", {}, "修", "待修", "s1", repo="o/lib"),
        }
        for repo in ("", REPO, "o/lib"):
            with self.subTest(repo=repo):
                folded.problems["P1"].repo = repo
                action = _open_unit_action(folded, {}, "3.修-B1", 1)
                _, body, _ = render_brief_body(folded, "修复", "3.修-B1", 1, [])
                self.assertEqual(action["problems"], ["P1", "P2"])
                if repo == "o/lib":
                    self.assertEqual((action["repo"], action["repos"]), ("o/lib", ["o/lib"]))
                    self.assertIn("仓库：o/lib |", body)
                    self.assertNotIn("--join", body)
                else:
                    self.assertEqual(action["repos"], [REPO, "o/lib"])
                    self.assertNotIn("repo", action)
                    self.assertIn(f"仓库：{REPO}、o/lib |", body)
                    self.assertIn("--join", body)

    def test_retest_readiness_counts_effective_repairs_only(self) -> None:
        folded = FoldedIssue({"repo": REPO, "number": 1}, f"{REPO}#1", OWNER)
        folded.redo_cutoff["4"] = 2
        batch = "3.修-B2"
        att = UnitAttempt(1, 3, stopped={"key": "stop"}, asks={"ask": {}})
        folded.unit_attempts = {"3.修-B1": {1: UnitAttempt(1, 1)}, batch: {1: att}}
        folded.comment_id_by_key = {"stop": 10, "approved": 12, "auto": 13, "merge": 14}
        folded.merged_prs["3.修-B1#1"] = {"after_comment_id": 99}
        for stage in ("4", "5"):
            self.assertEqual(_open_action_readiness(folded, {"unit": stage}), (10, "stop"))
        folded.confirms_by_ask["ask"] = {"key": "approved"}
        self.assertEqual(_open_action_readiness(folded, {"unit": "4"}), (12, "approved"))
        att.auto_confirms["node"] = {"key": "auto"}
        self.assertEqual(_open_action_readiness(folded, {"unit": "4"}), (13, "auto"))
        att.merge_auto_confirms[("pr", "head")] = {"key": "merge"}
        folded.merged_prs[f"{batch}#1"] = {"after_comment_id": 17}
        for stage in ("4", "5"):
            self.assertEqual(_open_action_readiness(folded, {"unit": stage}), (17, "merge"))
        self.assertEqual(_open_action_readiness(folded, {"unit": "3.1"})[0], 0)

    def test_only_effective_conflict_skips_stuck_label(self) -> None:
        folded = FoldedIssue({"repo": REPO, "number": 1, "title": "上线"}, f"{REPO}#1", OWNER)
        folded.issue["mainline_targets"] = {REPO: {"base_branch": "main", "head": "a" * 40}}
        for stage, conflict, stopped, stuck in (
            ("5", True, True, False), ("5", True, False, False),
            ("5", False, True, True), ("4", True, True, True),
        ):
            folded.plan = {"key": "plan:v1", "version": 1, "stages": [{"id": stage}]}
            receipt = dict(key=f"receipt:{stage}#1", status="卡住", reason="卡住", mainline_conflict=conflict)
            stop = {"key": f"stopped:brief:{stage}#1"} if stopped else None
            folded.unit_attempts = {stage: {1: UnitAttempt(1, 0, receipt=receipt, stopped=stop)}}
            self.assertEqual("loop:卡住" in compute_labels(folded), stuck)
        ask = _ask_action(folded, "ask:主干合并冲突:5:lib:abcd1234", "5", 1, "主干合并冲突",
                          ["转入3.修解冲突", "改计划"], "转入3.修解冲突", repo="o/lib")
        self.assertEqual(ask["repo"], "o/lib")

    def test_extract_comment_human_body_preserves_html_comments_and_loop_prefixed_body_lines(self) -> None:
        rec = {
            "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度",
            "stage": "3.1", "attempt": 1, "refs": [], "at": "2026-06-01T00:00:00Z",
        }
        rich_body = (
            "## 任务说明\n\n"
            "<!-- ordinary html comment -->\n"
            "第一段说明\n\n"
            "**【Loop】正文内的引用标题**\n"
            "**【Loop】另一行不应被删的正文\n\n"
            "<!--\n多行 HTML 注释\n-->\n"
            "示例协议块：`<!-- loop:v1 {\"v\":1} -->` 后继续正文"
        )
        rendered = render_record_comment("测试需求", rec, rich_body)
        self.assertEqual(_extract_comment_human_body(rendered), rich_body.strip())

        # Body starting directly with a `**【Loop】...**` line still round-trips verbatim
        loop_first_body = "**【Loop】正文首行**\n第二行"
        rendered_loop_first = render_record_comment("测试需求", rec, loop_first_body)
        self.assertEqual(_extract_comment_human_body(rendered_loop_first), loop_first_body)

        # Empty body yields empty string
        rendered_empty = render_record_comment("测试需求", rec, "")
        self.assertEqual(_extract_comment_human_body(rendered_empty), "")

        # CRLF line endings round-trip cleanly
        crlf_rendered = rendered.replace("\n", "\r\n")
        self.assertEqual(_extract_comment_human_body(crlf_rendered), rich_body.replace("\n", "\r\n").strip())

        # Plain comment without generated header still strips trailing protocol block
        plain = f"普通正文\n<!-- keep -->\n\n<!-- loop:v1\n{json.dumps(rec, ensure_ascii=False)}\n-->"
        self.assertEqual(_extract_comment_human_body(plain), "普通正文\n<!-- keep -->")

    def test_brief_action_replay_and_manual_dedup_return_exact_persisted_body_with_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            h = Harness(Path(td), "brief-replay-full-body")
            design_body = FULL_DESIGN_MD + "\n\n<!-- design note -->\n**【Loop】正文保留标题**\n"
            issue = h.new_issue("简报重放返全文测试", design_body, with_design_record=True)
            stages = [
                (
                    "3.1",
                    "交付 1",
                    ["<!-- task html comment --> 检查项 C1", "**【Loop】任务内保留行**"],
                )
            ]
            h.record(
                "plan",
                issue,
                _plan_md(1, stages, gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关", "合并进基线": "关"}),
                cwd_role=ROLE_PARTNER,
            )
            h.record("run", issue, _run_md("on"), cwd_role=ROLE_PARTNER)

            # Drain auto-confirm action first, then execute and replay the exact `开会话` action
            while True:
                actions = h.next(issue)["actions"]
                open_act = next((a for a in actions if a["type"] == "开会话"), None)
                if open_act is not None:
                    break
                h.execute_action(actions[0])
            first = h.execute_action(open_act)
            self.assertEqual(first["status"], "新记")
            self.assertFalse(first["dedup"])
            self.assertIn("<!-- task html comment -->", first["brief"])
            self.assertIn("**【Loop】任务内保留行**", first["brief"])

            # Verify first-write stdout `brief` matches the exact persisted comment body
            persisted_comment = next(
                c for c in h.issue_data(issue)["comments"]
                if f'"key":"{first["key"]}"' in str(c.get("body", ""))
            )
            self.assertEqual(first["brief"], _extract_comment_human_body(str(persisted_comment["body"])))

            self.assertEqual(first["baseline_ref"], "refs/heads/" + first["baseline_branch"])
            self.assertRegex(first["baseline_sha"], r"^[a-f0-9]{40}$")
            # Snapshot store & write-log bytes before replay
            store_before = h.store.read_bytes()
            wl_path = h.loop_home / "write-log.jsonl"
            wl_before = wl_path.read_bytes()

            # 1) Replay via `loop brief --action` -> exact persisted `brief`, zero writes
            replay_res = h.cli("brief", "--action", open_act["key"], cwd_role=ROLE_SCHED)
            self.assertEqual(replay_res.returncode, 0, replay_res.stderr)
            replayed = json.loads(replay_res.stdout)
            self.assertEqual(replayed["status"], "已存在")
            self.assertTrue(replayed["dedup"])
            self.assertEqual(replayed["brief"], first["brief"])
            self.assertEqual(h.store.read_bytes(), store_before, "action replay must not mutate forge store")
            self.assertEqual(wl_path.read_bytes(), wl_before, "action replay must not mutate write-log.jsonl")
            indep_checker.check_after_write(
                h.store,
                h.loop_home,
                OWNER,
                ["loop", "brief", "--action", open_act["key"]],
                h.loop_home / "roles" / "调度",
                {"rc": replay_res.returncode, "stdout": replay_res.stdout, "log_delta": []},
                step="pr2b-brief-action-replay",
            )

            # 2) Replay via manual `loop brief --issue ... --stage 3.1 --attempt 1` -> exact persisted `brief`, zero writes
            manual_res = h.cli("brief", "--issue", issue, "--stage", "3.1", "--attempt", "1", cwd_role=ROLE_SCHED)
            self.assertEqual(manual_res.returncode, 0, manual_res.stderr)
            manual_replayed = json.loads(manual_res.stdout)
            self.assertEqual(manual_replayed["status"], "已存在")
            self.assertTrue(manual_replayed["dedup"])
            self.assertEqual(manual_replayed["brief"], first["brief"])
            for replay in (replayed, manual_replayed):
                for name in ("baseline_ref", "baseline_sha"):
                    self.assertEqual(replay[name], first[name])
            self.assertEqual(h.store.read_bytes(), store_before, "manual replay must not mutate forge store")
            self.assertEqual(wl_path.read_bytes(), wl_before, "manual replay must not mutate write-log.jsonl")

    def test_unverified_stop_rework_brief_and_replay_match_without_closed_pr_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            h = Harness(Path(td), "brief-replay-unverified-rework")
            h.forge.data["host_unavailable"] = True
            h.forge.save()
            issue = h.new_issue("无宿主重做简报一致性", FULL_DESIGN_MD, with_design_record=True)
            stages = [("3.1", "交付 1", ["<!-- keep-me --> C1"])]
            h.record(
                "plan",
                issue,
                _plan_md(1, stages, gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关", "合并进基线": "关"}),
                cwd_role=ROLE_PARTNER,
            )
            h.record("run", issue, _run_md("on"), cwd_role=ROLE_PARTNER)

            first = h.drain_auto_open(issue)
            old_pr = h.ensure_pr(issue, "3.1#1", head="a" * 40)
            h.set_pr_state(issue, "3.1#1", head_branch=first["branch"])
            h.submit_receipt(first["fq_key"], _receipt_done_md(), workdir=first["workdir"], auto_stop=False)
            h.stop_delivered(first["fq_key"])
            h.set_pr_state(issue, "3.1#1", head="b" * 40)
            merge_act, = h.next(issue)["actions"]
            h.execute_action(merge_act)

            open_act2 = next(a for a in h.next(issue)["actions"] if a["type"] == "开会话")
            second = h.execute_action(open_act2)
            self.assertEqual([c["pr"] for c in (second.get("closed_obsolete_prs") or [])], [old_pr["pr"]])
            self.assertNotIn("已关闭旧 PR", second["brief"])
            self.assertIn("<!-- keep-me -->", second["brief"])

            store_before = h.store.read_bytes()
            wl_path = h.loop_home / "write-log.jsonl"
            wl_before = wl_path.read_bytes()

            replay2 = json.loads(h.cli("brief", "--action", open_act2["key"], cwd_role=ROLE_SCHED).stdout)
            self.assertEqual(replay2["status"], "已存在")
            self.assertEqual(replay2["brief"], second["brief"])
            self.assertEqual(h.store.read_bytes(), store_before)
            self.assertEqual(wl_path.read_bytes(), wl_before)


if __name__ == "__main__":
    unittest.main()
