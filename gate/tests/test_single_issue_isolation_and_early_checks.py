"""Unit tests for 0.7 single-issue query isolation, per-repo fault tolerance, D3-before-D2, and plan.done_when early checks."""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
CHECKER_DIR = REPO_ROOT / "gate" / "checker"
for p in (str(SRC_DIR), str(CHECKER_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import indep_checker  # noqa: E402
from gate.tests.test_status_json import assert_valid_status_v1  # noqa: E402
from xxn_lite_loop.action_recheck import _recheck_action, collect_eval_inputs, collect_eval_inputs_with_faults  # noqa: E402
from xxn_lite_loop.commands_query import cmd_next, cmd_status  # noqa: E402
from xxn_lite_loop.commands_session import cmd_brief  # noqa: E402
from xxn_lite_loop.engine import evaluate_issue, fold_issue, loop_next, loop_status  # noqa: E402
from xxn_lite_loop.forge import ForgeAuthError, ForgeError, ForgeNetworkError  # noqa: E402
from xxn_lite_loop.schema import ValidationError, render_record_comment, validate_record  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402

OWNER = "alice"
REPO_A = "team/repo-a"
REPO_B = "team/repo-b"
TS = "2026-04-20T00:00:00Z"


def _add_rec(
    forge: FakeForge,
    issue_ref: str,
    rec: dict[str, Any],
    *,
    body: str = "说明",
    wl: JsonlWriteLogStore | None = None,
) -> dict[str, Any]:
    full = {"v": 1, "stage": "", "refs": [], "at": TS, **rec}
    iss = forge.get_issue(issue_ref)
    c = forge.add_comment(issue_ref, render_record_comment(iss["title"], full, body), author=OWNER)
    if wl is not None:
        wl.append(issue_ref, c, full)
    return c


def _intake_rec(repo: str = REPO_A) -> dict[str, Any]:
    return {"kind": "intake", "key": "intake", "by": "搭档", "source": "用户", "repos": [repo]}


def _plan_rec(
    version: int = 1,
    stages: list[dict[str, Any]] | None = None,
    *,
    gates: dict[str, str] | None = None,
    confirm: dict[str, str] | None = None,
    retro: bool = False,
) -> dict[str, Any]:
    return {
        "kind": "plan",
        "key": f"plan:v{version}",
        "by": "搭档",
        "version": version,
        "stages": stages
        if stages is not None
        else [{"id": "1", "name": "承接", "task": "需求承接", "done_when": ["C1"]}],
        "gates": gates if gates is not None else {},
        "confirm": confirm if confirm is not None else {},
        "retro": retro,
    }


def _design_rec(version: int = 1, *, missing: list[str] | None = None, body_hash: str = "h1") -> dict[str, Any]:
    return {
        "kind": "design",
        "key": f"design:v{version}",
        "by": "搭档",
        "version": version,
        "hash": body_hash,
        "design_hash": body_hash,
        "te_hash": body_hash,
        "missing": [] if missing is None else list(missing),
    }


class TestSingleIssueIsolationAndFaultTolerance(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / ".xxn-loop"
        for role in ("搭档", "调度", "巡检"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / "store.json"
        self.forge = FakeForge(self.store_path)
        self.wl = JsonlWriteLogStore(self.home / "write-log.jsonl")
        self.env_patch = patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)})
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def _seed_ready_issue(self, repo: str = REPO_A, title: str = "ReadyIssue") -> str:
        iss = self.forge.create_issue(repo, title, "body", OWNER, ["loop"])
        ref = iss["ref"]
        _add_rec(self.forge, ref, _intake_rec(repo), wl=self.wl)
        _add_rec(self.forge, ref, _plan_rec(), wl=self.wl)
        _add_rec(self.forge, ref, {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"}, wl=self.wl)
        return ref

    def test_no_concurrency_limit_zero_sibling_scans_across_query_and_recheck(self) -> None:
        ref = self._seed_ready_issue(REPO_A)
        cfg = {"owner": OWNER, "repos": [REPO_A, REPO_B]}
        list_calls: list[list[str]] = []

        def _forbid_list(repos: Any, owner: str, *, include_ended: bool = False) -> list[dict[str, Any]]:
            list_calls.append(list(repos))
            raise ForgeNetworkError(f"sibling repo failed: {repos}")

        with patch.object(self.forge, "list_loop_issues", side_effect=_forbid_list):
            # 1) status --issue <A> (non-json)
            buf_plain = io.StringIO()
            with redirect_stdout(buf_plain):
                rc_p = cmd_status(
                    argparse.Namespace(issue=ref, json=False, include_ended=False),
                    self.forge,
                    cfg,
                    write_log=self.wl,
                )
            self.assertEqual(rc_p, 0)
            self.assertEqual(json.loads(buf_plain.getvalue())[0]["issue"], ref)

            # 2) status --json --issue <A>
            buf_json = io.StringIO()
            with redirect_stdout(buf_json):
                rc_j = cmd_status(
                    argparse.Namespace(issue=ref, json=True, include_ended=False),
                    self.forge,
                    cfg,
                    write_log=self.wl,
                )
            self.assertEqual(rc_j, 0)
            st_j = json.loads(buf_json.getvalue())
            assert_valid_status_v1(st_j)
            self.assertEqual([a["type"] for a in st_j["issues"][0]["pending_actions"]], ["开会话"])

            # 3) next --issue <A>
            buf_next = io.StringIO()
            with redirect_stdout(buf_next):
                rc_n = cmd_next(
                    argparse.Namespace(issue=ref),
                    self.forge,
                    cfg,
                    write_log=self.wl,
                )
            self.assertEqual(rc_n, 0)
            nxt = json.loads(buf_next.getvalue())
            self.assertEqual(len(nxt["actions"]), 1)
            self.assertEqual(nxt["actions"][0]["key"], f"open:{ref}:1#1")

            # 4) _recheck_action for open:
            status_rc, out_ref, act_obj = _recheck_action(
                self.forge,
                cfg,
                f"open:{ref}:1#1",
                issue_hint=ref,
                write_log=self.wl,
            )
            self.assertEqual(status_rc, "新记")
            self.assertEqual(out_ref, ref)
            self.assertIsNotNone(act_obj)

        self.assertEqual(list_calls, [], "Zero list_loop_issues calls allowed when no concurrency limit is configured")

    def test_single_concurrency_limit_scans_per_repo_and_suppresses_only_open_on_fault(self) -> None:
        ref_open = self._seed_ready_issue(REPO_A, "OpenTarget")

        # Second issue in REPO_A with a non-open action (结束会话) to prove non-open actions are preserved
        ref_stop = self._seed_ready_issue(REPO_A, "StopTarget")
        _add_rec(
            self.forge,
            ref_stop,
            {"kind": "brief", "key": "brief:1#1", "by": "调度", "stage": "1", "attempt": 1, "title": "t", "session": "阶段", "done_when": ["C1"]},
            wl=self.wl,
        )
        _add_rec(
            self.forge,
            ref_stop,
            {"kind": "receipt", "key": "receipt:1#1", "by": "阶段", "stage": "1", "attempt": 1, "refs": ["brief:1#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}]},
            wl=self.wl,
        )

        orig_list = self.forge.list_loop_issues
        for limit_cfg in ({"max_mainline_sessions": 2}, {"max_follow_sessions": 1}):
            with self.subTest(limit_cfg=limit_cfg):
                cfg = {"owner": OWNER, "repos": [REPO_A, REPO_B], **limit_cfg}
                scanned_batches: list[list[str]] = []

                def _repo_fault_list(repos: Any, owner: str, *, include_ended: bool = False) -> list[dict[str, Any]]:
                    batch = list(repos)
                    scanned_batches.append(batch)
                    if REPO_B in batch:
                        raise ForgeAuthError("403 repo-b unavailable")
                    return orig_list(batch, owner, include_ended=include_ended)

                with patch.object(self.forge, "list_loop_issues", side_effect=_repo_fault_list):
                    # Target with open: -> suppressed to partner waiting
                    buf_n = io.StringIO()
                    with redirect_stdout(buf_n):
                        rc_n = cmd_next(argparse.Namespace(issue=ref_open), self.forge, cfg, write_log=self.wl)
                    self.assertEqual(rc_n, 0)
                    nxt = json.loads(buf_n.getvalue())
                    self.assertEqual(nxt["actions"], [])
                    self.assertEqual(len(nxt["waiting"]), 1)
                    w = nxt["waiting"][0]
                    self.assertEqual(w["on"], "搭档")
                    self.assertEqual(w["issue"], ref_open)
                    self.assertIn("名额暂不可核实", w["why"])
                    self.assertIn(REPO_B, w["why"])
                    self.assertNotIn("等名额", w["why"])
                    folded_open = fold_issue(self.forge.get_issue(ref_open), OWNER)
                    self.assertTrue(w["ref"].startswith(f"{ref_open}:"))
                    self.assertIn(w["ref"].split(":", 1)[1], folded_open.by_key)

                    # status --json passes Schema v1
                    buf_s = io.StringIO()
                    with redirect_stdout(buf_s):
                        rc_s = cmd_status(
                            argparse.Namespace(issue=ref_open, json=True, include_ended=False),
                            self.forge,
                            cfg,
                            write_log=self.wl,
                        )
                    self.assertEqual(rc_s, 0)
                    st = json.loads(buf_s.getvalue())
                    assert_valid_status_v1(st)
                    self.assertEqual(st["issues"][0]["pending_actions"], [])
                    self.assertEqual(st["issues"][0]["waiting"][0]["on"], "搭档")
                    self.assertIn("名额暂不可核实", st["issues"][0]["waiting"][0]["why"])

                    # Target with non-open action (结束会话) -> preserved!
                    buf_stop = io.StringIO()
                    with redirect_stdout(buf_stop):
                        rc_stop = cmd_next(argparse.Namespace(issue=ref_stop), self.forge, cfg, write_log=self.wl)
                    self.assertEqual(rc_stop, 0)
                    nxt_stop = json.loads(buf_stop.getvalue())
                    self.assertEqual([a["type"] for a in nxt_stop["actions"]], ["结束会话"])
                    self.assertEqual(nxt_stop["actions"][0]["key"], f"stop:{ref_stop}:1#1")

                self.assertIn([REPO_A], scanned_batches)
                self.assertIn([REPO_B], scanned_batches)

    def test_sibling_hydration_error_isolated_while_target_error_propagates(self) -> None:
        ref_target = self._seed_ready_issue(REPO_A, "TargetOk")
        ref_other = self._seed_ready_issue(REPO_A, "OtherBrokenHydration")
        cfg = {"owner": OWNER, "repos": [REPO_A], "max_mainline_sessions": 2}

        from xxn_lite_loop import action_recheck as ar_mod

        orig_hydrate = ar_mod.hydrate_issue_prs

        def _fail_other(forge: Any, issue: dict[str, Any], owner: str, **kwargs: Any) -> dict[str, Any]:
            if issue.get("ref") == ref_other:
                raise ForgeNetworkError("hydration failed for sibling issue")
            return orig_hydrate(forge, issue, owner, **kwargs)

        with patch.object(ar_mod, "hydrate_issue_prs", side_effect=_fail_other):
            issues, inf, hs, faults = collect_eval_inputs_with_faults(
                self.forge,
                cfg,
                issue_ref=ref_target,
                write_log=self.wl,
            )
            self.assertEqual(faults, {REPO_A})
            nxt = loop_next(issues, cfg, issue_filter=ref_target, host_sessions=hs, inflight_by_issue=inf, incomplete_repos=faults)
            self.assertEqual(nxt["actions"], [])
            self.assertEqual(nxt["waiting"][0]["on"], "搭档")
            self.assertIn("名额暂不可核实", nxt["waiting"][0]["why"])
            self.assertIn(REPO_A, nxt["waiting"][0]["why"])
            self.assertNotIn("等名额", nxt["waiting"][0]["why"])

        # Target's own hydration error MUST propagate (not swallowed)
        def _fail_target(forge: Any, issue: dict[str, Any], owner: str, **kwargs: Any) -> dict[str, Any]:
            if issue.get("ref") == ref_target:
                raise ForgeNetworkError("target hydration boom")
            return orig_hydrate(forge, issue, owner, **kwargs)

        with patch.object(ar_mod, "hydrate_issue_prs", side_effect=_fail_target):
            with self.assertRaises(ForgeNetworkError):
                collect_eval_inputs_with_faults(self.forge, cfg, issue_ref=ref_target, write_log=self.wl)

        # Target's own get_issue error MUST propagate when repo scan misses it
        with (
            patch.object(self.forge, "list_loop_issues", side_effect=ForgeNetworkError("list boom")),
            patch.object(self.forge, "get_issue", side_effect=ForgeError("target get_issue boom")),
        ):
            with self.assertRaises(ForgeError):
                collect_eval_inputs_with_faults(self.forge, cfg, issue_ref=ref_target, write_log=self.wl)

        # Backward-compatible 3-tuple wrapper still works
        t_issues, t_inf, t_hs = collect_eval_inputs(self.forge, cfg, issue_ref=ref_target, write_log=self.wl)
        self.assertEqual(len(t_issues), 2)
        self.assertIn(ref_target, t_inf)
        self.assertIsNotNone(t_hs)

    def test_lost_recovery_first_and_consecutive_second_pass_indep_checker_under_sibling_fault(self) -> None:
        for attempts in (1, 2):
            with self.subTest(attempts=attempts):
                sub_tmp = tempfile.TemporaryDirectory()
                try:
                    sub_root = Path(sub_tmp.name)
                    sub_home = sub_root / ".xxn-loop"
                    sub_home.mkdir(parents=True, exist_ok=True)
                    sub_store = sub_root / "store.json"
                    forge = FakeForge(sub_store)
                    wl = JsonlWriteLogStore(sub_home / "write-log.jsonl")
                    iss = forge.create_issue(REPO_A, f"Lost-{attempts}", "body", OWNER, ["loop"])
                    ref = iss["ref"]
                    _add_rec(forge, ref, _intake_rec(REPO_A), wl=wl)
                    _add_rec(forge, ref, _plan_rec(), wl=wl)
                    _add_rec(forge, ref, {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"}, wl=wl)
                    for att_n in range(1, attempts + 1):
                        _add_rec(
                            forge,
                            ref,
                            {"kind": "brief", "key": f"brief:1#{att_n}", "by": "调度", "stage": "1", "attempt": att_n, "title": "t", "session": "阶段", "done_when": ["C1"]},
                            wl=wl,
                        )
                        _add_rec(
                            forge,
                            ref,
                            {"kind": "patrol", "key": f"patrol:brief:1#{att_n}:失联:1", "by": "巡检", "target": f"brief:1#{att_n}", "finding": "失联", "evidence": "exited"},
                            wl=wl,
                        )
                        _add_rec(
                            forge,
                            ref,
                            {"kind": "stopped", "key": f"stopped:brief:1#{att_n}", "by": "调度", "stage": "1", "attempt": att_n, "brief": f"brief:1#{att_n}", "refs": [f"brief:1#{att_n}"], "reason": "失联"},
                            wl=wl,
                        )

                    cfg = {"owner": OWNER, "repos": [REPO_A, REPO_B], "max_mainline_sessions": 1}
                    orig_list = forge.list_loop_issues

                    def _fail_b(repos: Any, owner: str, *, include_ended: bool = False) -> list[dict[str, Any]]:
                        if REPO_B in list(repos):
                            raise ForgeNetworkError("repo-b down")
                        return orig_list(repos, owner, include_ended=include_ended)

                    with patch.object(forge, "list_loop_issues", side_effect=_fail_b):
                        issues, inf, hs, faults = collect_eval_inputs_with_faults(
                            forge, cfg, issue_ref=ref, write_log=wl
                        )
                    self.assertEqual(faults, {REPO_B})
                    out = loop_next(
                        issues,
                        cfg,
                        issue_filter=ref,
                        host_sessions=hs,
                        inflight_by_issue=inf,
                        incomplete_repos=faults,
                    )
                    self.assertEqual(out["actions"], [])
                    self.assertTrue(
                        any(
                            w.get("on") == "搭档"
                            and "名额暂不可核实" in str(w.get("why") or "")
                            and REPO_B in str(w.get("why") or "")
                            and "等名额" not in str(w.get("why") or "")
                            for w in out["waiting"]
                        ),
                        out,
                    )
                    # Independent checker verification (contract at indep_checker.py:1248-1308)
                    indep_checker.check_after_next(
                        sub_store,
                        sub_home,
                        OWNER,
                        ref,
                        out,
                        step=f"lost-{attempts}-sibling-fault",
                        config=cfg,
                        incomplete_repos=faults,
                        features=("claim", "no_workdir", "wakeup"),
                    )
                    st = loop_status(
                        issues,
                        cfg,
                        issue_filter=ref,
                        host_sessions=hs,
                        inflight_by_issue=inf,
                        incomplete_repos=faults,
                    )
                    assert_valid_status_v1(st)
                finally:
                    sub_tmp.cleanup()

    def test_recheck_and_brief_reject_cached_open_action_under_sibling_fault_with_zero_writes(self) -> None:
        ref = self._seed_ready_issue(REPO_A, "RecheckFault")
        cfg = {"owner": OWNER, "repos": [REPO_A, REPO_B], "max_mainline_sessions": 2}
        action_key = f"open:{ref}:1#1"

        # 1) When healthy, action is valid ("新记")
        st_ok, _, act_ok = _recheck_action(self.forge, cfg, action_key, issue_hint=ref, write_log=self.wl)
        self.assertEqual(st_ok, "新记")
        self.assertIsNotNone(act_ok)

        # 2) When sibling repo fails, cached open: action MUST be invalidated ("已失效") with zero writes
        orig_list = self.forge.list_loop_issues

        def _fail_b(repos: Any, owner: str, *, include_ended: bool = False) -> list[dict[str, Any]]:
            if REPO_B in list(repos):
                raise ForgeNetworkError("repo-b timeout")
            return orig_list(repos, owner, include_ended=include_ended)

        comments_before = len(self.forge.get_issue(ref)["comments"])
        log_before = (self.home / "write-log.jsonl").read_text(encoding="utf-8")

        with patch.object(self.forge, "list_loop_issues", side_effect=_fail_b):
            st_bad, _, act_bad = _recheck_action(self.forge, cfg, action_key, issue_hint=ref, write_log=self.wl)
            self.assertEqual(st_bad, "已失效")
            self.assertIsNone(act_bad)

            # End-to-end cmd_brief --action open:... returns 已失效 with zero writes
            prev_cwd = os.getcwd()
            try:
                os.chdir(self.home / "roles" / "调度")
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cmd_brief(
                        argparse.Namespace(
                            action=action_key,
                            issue=None,
                            stage=None,
                            attempt=None,
                            session=None,
                            workdir=None,
                            branch=None,
                            refs=None,
                            file=None,
                            problems=None,
                        ),
                        self.forge,
                        cfg,
                        write_log=self.wl,
                    )
                self.assertEqual(rc, 0)
                payload = json.loads(buf.getvalue())
                self.assertEqual(payload["status"], "已失效")
            finally:
                os.chdir(prev_cwd)

        self.assertEqual(len(self.forge.get_issue(ref)["comments"]), comments_before)
        self.assertEqual((self.home / "write-log.jsonl").read_text(encoding="utf-8"), log_before)


class TestMainlineD3BeforeD2(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.forge = FakeForge(Path(self.tmp.name) / "store.json")
        self.cfg = {"owner": OWNER, "repos": [REPO_A]}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _eval(self, ref: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return evaluate_issue(fold_issue(self.forge.get_issue(ref), OWNER), self.cfg)

    def test_d3_blocks_before_d2_human_and_auto_confirm_then_flows_through_d2(self) -> None:
        for mode in ("human", "auto"):
            with self.subTest(mode=mode):
                iss = self.forge.create_issue(REPO_A, f"D3First-{mode}", "body", OWNER, ["loop"])
                ref = iss["ref"]
                _add_rec(self.forge, ref, _intake_rec())
                _add_rec(self.forge, ref, _design_rec(1, missing=["测试期望"], body_hash="h1"))
                gates = {"进入阶段交付": "自动"} if mode == "auto" else {"进入阶段交付": "停"}
                confirm = {"确认开工": "关"} if mode == "auto" else {"确认开工": "开"}
                _add_rec(
                    self.forge,
                    ref,
                    _plan_rec(1, [{"id": "3.1", "name": "交付 1", "task": "交付", "done_when": ["C1"]}], gates=gates, confirm=confirm),
                )
                _add_rec(self.forge, ref, {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"})

                # Immediately emits design-missing bell, NOT ask:入口: or confirm:自动:
                acts, _ = self._eval(ref)
                self.assertEqual(len(acts), 1)
                self.assertEqual(acts[0]["type"], "记门铃并敲门铃")
                self.assertTrue(acts[0]["key"].startswith(f"design-missing:{ref}:3.1:"))

                # Complete design -> now D2 runs (human ask or auto-confirm), then opens 3.1#1
                _add_rec(self.forge, ref, _design_rec(2, missing=[], body_hash="h2"))
                acts_d2, _ = self._eval(ref)
                self.assertEqual(len(acts_d2), 1)
                if mode == "human":
                    self.assertEqual(acts_d2[0]["type"], "记待您确认并敲搭档")
                    ask_key = acts_d2[0]["local_ask_key"]
                    _add_rec(
                        self.forge,
                        ref,
                        {"kind": "ask", "key": ask_key, "by": "调度", "stage": "3.1", "attempt": 1, "topic": "确认开工", "refs": ["plan:v1"]},
                    )
                    _add_rec(
                        self.forge,
                        ref,
                        {"kind": "confirm", "key": f"confirm:{ask_key}", "by": "用户", "stage": "3.1", "attempt": 1, "refs": [ask_key], "decision": "同意"},
                    )
                else:
                    self.assertEqual(acts_d2[0]["type"], "记确认（自动通过）")
                    _add_rec(
                        self.forge,
                        ref,
                        {
                            "kind": "confirm",
                            "key": acts_d2[0]["confirm_key"],
                            "by": "偏好",
                            "stage": "3.1",
                            "attempt": 1,
                            "refs": ["plan:v1"],
                            "decision": "同意",
                            "answer": "按个人偏好自动通过",
                        },
                    )
                acts_open, _ = self._eval(ref)
                self.assertEqual(len(acts_open), 1)
                self.assertEqual(acts_open[0]["type"], "开会话")
                self.assertEqual(acts_open[0]["unit"], "3.1")

    def test_historical_already_passed_d2_and_unanswered_entry_ask_remain_compatible(self) -> None:
        # Case 1: historical issue already passed D2 (approved confirm) with NO design record -> D3 blocks, then opens without re-asking
        iss1 = self.forge.create_issue(REPO_A, "HistPassedD2", "body", OWNER, ["loop"])
        ref1 = iss1["ref"]
        _add_rec(self.forge, ref1, _intake_rec())
        _add_rec(
            self.forge,
            ref1,
            _plan_rec(1, [{"id": "3.1", "name": "交付 1", "task": "交付", "done_when": ["C1"]}], gates={"进入阶段交付": "停"}, confirm={"确认开工": "开"}),
        )
        _add_rec(self.forge, ref1, {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"})
        _add_rec(
            self.forge,
            ref1,
            {"kind": "ask", "key": "ask:入口:3.1:p0:r1", "by": "调度", "stage": "3.1", "attempt": 1, "topic": "确认开工", "refs": ["plan:v1"]},
        )
        _add_rec(
            self.forge,
            ref1,
            {"kind": "confirm", "key": "confirm:ask:入口:3.1:p0:r1", "by": "用户", "stage": "3.1", "attempt": 1, "refs": ["ask:入口:3.1:p0:r1"], "decision": "同意"},
        )
        acts1, _ = self._eval(ref1)
        self.assertEqual(acts1[0]["type"], "记门铃并敲门铃")
        self.assertTrue(acts1[0]["key"].startswith(f"design-missing:{ref1}:3.1:"))

        _add_rec(self.forge, ref1, _design_rec(1, missing=[], body_hash="h1"))
        acts1_after, _ = self._eval(ref1)
        self.assertEqual(len(acts1_after), 1)
        self.assertEqual(acts1_after[0]["type"], "开会话")
        self.assertEqual(acts1_after[0]["unit"], "3.1")

        # Case 2: historical issue with unanswered ask:入口: AND missing design -> D3 blocks first; after design filled, reuses existing ask (no duplicate ask)
        iss2 = self.forge.create_issue(REPO_A, "HistUnansweredAsk", "body", OWNER, ["loop"])
        ref2 = iss2["ref"]
        _add_rec(self.forge, ref2, _intake_rec())
        _add_rec(
            self.forge,
            ref2,
            _plan_rec(1, [{"id": "3.1", "name": "交付 1", "task": "交付", "done_when": ["C1"]}], gates={"进入阶段交付": "停"}, confirm={"确认开工": "开"}),
        )
        _add_rec(self.forge, ref2, {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"})
        _add_rec(
            self.forge,
            ref2,
            {"kind": "ask", "key": "ask:入口:3.1:p0:r1", "by": "调度", "stage": "3.1", "attempt": 1, "topic": "确认开工", "refs": ["plan:v1"]},
        )
        acts2, _ = self._eval(ref2)
        self.assertEqual(acts2[0]["type"], "记门铃并敲门铃")
        self.assertTrue(acts2[0]["key"].startswith(f"design-missing:{ref2}:3.1:"))

        _add_rec(self.forge, ref2, _design_rec(1, missing=[], body_hash="h1"))
        acts2_after, wait2_after = self._eval(ref2)
        self.assertEqual(acts2_after, [])
        self.assertEqual(len(wait2_after), 1)
        self.assertEqual(wait2_after[0]["on"], "用户")
        self.assertEqual(wait2_after[0]["ask"], "ask:入口:3.1:p0:r1")


class TestPlanDoneWhenEarlyValidation(unittest.TestCase):
    def _make_plan(self, stages: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "v": 1,
            "kind": "plan",
            "key": "plan:v1",
            "by": "搭档",
            "stage": "",
            "refs": [],
            "at": TS,
            "version": 1,
            "stages": stages,
            "gates": {},
        }

    def test_non_placeholder_stages_reject_empty_blank_or_invalid_done_when(self) -> None:
        for sid in ("1", "2", "3.1", "4", "5"):
            for bad_dw in (
                [],
                [""],
                ["   "],
                ["ok", ""],
                ["ok", "  \t "],
                [123],
                [None],
                [{}],
                [{"id": "C1"}],
                [{"id": "C1", "text": "   "}],
                [{"id": "", "text": "ok"}],
            ):
                with self.subTest(sid=sid, bad_dw=bad_dw):
                    rec = self._make_plan([{"id": sid, "name": "阶段", "task": "任务", "done_when": bad_dw}])
                    with self.assertRaises(ValidationError) as ctx:
                        validate_record(rec, "路线")
                    self.assertIn(sid, str(ctx.exception))

    def test_structured_done_when_objects_accepted(self) -> None:
        rec = self._make_plan(
            [
                {"id": "1", "name": "承接", "task": "承接", "done_when": [{"id": "C1", "text": "证据齐全"}]},
                {"id": "3.1", "name": "交付 1", "task": "交付", "done_when": [{"id": "C1", "check": "单测通过"}]},
            ]
        )
        validated = validate_record(rec, "路线")
        self.assertEqual(len(validated["stages"]), 2)

    def test_sibling_corrupt_pending_merge_validation_error_isolated(self) -> None:
        from unittest import mock
        from xxn_lite_loop.pr_hydration import MergePendingStore

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(root)}):
                forge = FakeForge(root / "store.json")
                wl = JsonlWriteLogStore(root / "write-log.jsonl")
                iss_target = forge.create_issue(REPO_A, "Target", "body", OWNER, ["loop"])
                ref_target = iss_target["ref"]
                _add_rec(forge, ref_target, _intake_rec(), wl=wl)
                _add_rec(
                    forge,
                    ref_target,
                    _plan_rec(1, [{"id": "1", "name": "承接", "task": "承接", "done_when": ["C1"]}]),
                    wl=wl,
                )
                _add_rec(forge, ref_target, {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"}, wl=wl)

                iss_other = forge.create_issue(REPO_B, "CorruptSibling", "body", OWNER, ["loop"])
                ref_other = iss_other["ref"]
                _add_rec(forge, ref_other, _intake_rec(), wl=wl)
                _add_rec(
                    forge,
                    ref_other,
                    _plan_rec(1, [{"id": "3.1", "name": "交付 1", "task": "交付", "done_when": ["C1"]}]),
                    wl=wl,
                )
                _add_rec(
                    forge,
                    ref_other,
                    {
                        "kind": "brief",
                        "key": "brief:3.1#1",
                        "by": "调度",
                        "stage": "3.1",
                        "attempt": 1,
                        "title": "t",
                        "session": "阶段",
                        "done_when": ["C1"],
                        "branch": "loopwork/1-3-1",
                    },
                    wl=wl,
                )

                pstore = MergePendingStore(fallback_dir=root)
                corrupt_path = pstore.path_for(ref_other, "3.1#1")
                corrupt_path.parent.mkdir(parents=True, exist_ok=True)
                corrupt_path.write_text("{corrupt-json", encoding="utf-8")

                cfg = {"owner": OWNER, "repos": [REPO_A, REPO_B], "max_mainline_sessions": 2}
                issues, inf, hs, incomplete = collect_eval_inputs_with_faults(
                    forge, cfg, issue_ref=ref_target, write_log=wl
                )
                self.assertEqual(incomplete, {REPO_B})
                out = loop_next(
                    issues,
                    cfg,
                    issue_filter=ref_target,
                    host_sessions=hs,
                    inflight_by_issue=inf,
                    incomplete_repos=incomplete,
                )
                self.assertEqual(out["actions"], [])
                self.assertEqual(len(out["waiting"]), 1)
                self.assertEqual(out["waiting"][0]["on"], "搭档")
                self.assertIn("名额暂不可核实", out["waiting"][0]["why"])
                self.assertIn(REPO_B, out["waiting"][0]["why"])
                self.assertNotIn("等名额", out["waiting"][0]["why"])

                st, _, _ = _recheck_action(
                    forge, cfg, f"open:{ref_target}:1#1", ref_target, host_store=forge, write_log=wl
                )
                self.assertEqual(st, "已失效")

    def test_placeholder_stage_3_allows_empty_done_when_but_rejects_invalid_elements(self) -> None:
        ok_rec = self._make_plan([{"id": "3", "name": "阶段交付", "task": "待展开", "done_when": []}])
        validated = validate_record(ok_rec, "路线")
        self.assertEqual(validated["stages"][0]["done_when"], [])

        for bad_dw in ([""], ["   "], [42]):
            with self.subTest(bad_dw=bad_dw):
                bad_rec = self._make_plan([{"id": "3", "name": "阶段交付", "task": "待展开", "done_when": bad_dw}])
                with self.assertRaises(ValidationError):
                    validate_record(bad_rec, "路线")

    def test_historical_empty_done_when_plan_folds_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            forge = FakeForge(Path(td) / "store.json")
            iss = forge.create_issue(REPO_A, "HistoricalEmptyDoneWhen", "body", OWNER, ["loop"])
            ref = iss["ref"]
            _add_rec(forge, ref, _intake_rec())
            _add_rec(
                forge,
                ref,
                _plan_rec(1, [{"id": "1", "name": "承接", "task": "承接", "done_when": []}]),
            )
            folded = fold_issue(forge.get_issue(ref), OWNER)
            self.assertEqual(folded.corrupted, [])
            self.assertIsNotNone(folded.plan)
            self.assertEqual(folded.plan["stages"][0]["done_when"], [])


if __name__ == "__main__":
    unittest.main()
