"""Edge-case, recovery, HTTP round-trip, and dataflow AST contract tests for Issue #77."""

from __future__ import annotations

import argparse
import ast
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
TESTS_DIR = Path(__file__).resolve().parent
for p in (str(SRC_DIR), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from test_forge_github import MockGitHubServer  # noqa: E402
from test_forge_gitlab import _OfflineGitLabServer  # noqa: E402
from test_pr_hydration_receipt_ruling import (  # noqa: E402
    NonHydratedTestBase,
    add_logged_comment,
    find_record_by_key,
    seed_issue_after_3_1,
)
from xxn_lite_loop.action_recheck import collect_eval_inputs  # noqa: E402
from xxn_lite_loop.engine import default_baseline_branch, default_work_branch, loop_next  # noqa: E402
from xxn_lite_loop.forge import AMBIGUOUS_PR_ERROR, ForgeNetworkError  # noqa: E402
from xxn_lite_loop.forge_github import GitHubForge  # noqa: E402
from xxn_lite_loop.forge_gitlab import GitLabForge  # noqa: E402
from xxn_lite_loop.pr_hydration import MergePendingStore, MergeWitnessStore, hydrate_issue_prs  # noqa: E402
from xxn_lite_loop.schema import ValidationError, parse_comment_record, pr_token, render_record_comment  # noqa: E402
from xxn_lite_loop.tooling import cmd_where  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402
from xxn_lite_loop.write_ops import CommitStageError  # noqa: E402


class TestHydrationRecoveryAndEdgeCases(NonHydratedTestBase):
    def test_write_log_inflight_resume_not_late_and_residual_intent_guard(self) -> None:
        issue_ref, _, _ = seed_issue_after_3_1(self.inner_forge, self.wl, self.home, merge_3_1=True)
        wd_4 = self.make_workdir("4", 1, issue_ref=issue_ref)
        add_logged_comment(
            self.inner_forge, self.wl, issue_ref, "alice",
            {"kind": "brief", "key": "brief:4#1", "by": "调度", "stage": "4", "attempt": 1, "refs": [], "title": "HydrationDemo·测试", "session": "阶段", "workdir": str(wd_4), "done_when": ["C1"]},
            "简报 4", created_at="2026-01-01T00:06:00Z",
        )
        self.inner_forge.register_session(f"{issue_ref}:brief:4#1")

        rc4_file = self.root / "receipt-4-problems.md"
        rc4_file.write_text(
            "---\nstatus: 完成\nresult: 有问题\nchecks:\n  - id: C1\n    ok: true\n    evidence: found P1\n"
            "problems:\n  - pid: P1\n    triage: 修\n    state: 待修\n    baseline: main\n    repro: step 1\n---\n发现问题 P1\n",
            encoding="utf-8",
        )

        orig_add = self.inner_forge.add_comment
        add_calls = {"n": 0}

        def _fail_second_add(*a: Any, **kw: Any) -> dict[str, Any]:
            add_calls["n"] += 1
            if add_calls["n"] == 2:
                raise ForgeNetworkError("connect drop before receipt POST", sent=False)
            return orig_add(*a, **kw)

        with mock.patch.object(self.inner_forge, "add_comment", side_effect=_fail_second_add):
            with self.assertRaises(CommitStageError) as ctx_err:
                self.run_receipt(brief_fq=f"{issue_ref}:brief:4#1", file_path=rc4_file, cwd=wd_4)
        self.assertEqual(ctx_err.exception.stage, "B")
        self.assertEqual(ctx_err.exception.exit_code, 3)
        self.assertEqual(len(ctx_err.exception.landed_comment_ids), 1)
        landed_prob_cid = ctx_err.exception.landed_comment_ids[0]
        self.assertFalse((self.home / "receipt-intents").exists())

        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            issues, inflight, host_sess = collect_eval_inputs(
                self.forge, self.config, issue_ref=issue_ref, write_log=self.wl, host_store=self.inner_forge
            )
        self.assertIn(landed_prob_cid, inflight[issue_ref]["exclude_cids"])
        nxt_mid = loop_next(issues, self.config, issue_filter=issue_ref, host_sessions=host_sess, inflight_by_issue=inflight)
        self.assertFalse(any(a["key"].startswith(f"stop:{issue_ref}:4#1") for a in nxt_mid["actions"]))
        self.assertFalse(any("corrupt" in str(a.get("key", "")) for a in nxt_mid["actions"]))

        # Residual legacy receipt-intents/*.json must fail closed with explicit guidance, never silently ignored
        legacy_dir = self.home / "receipt-intents"
        legacy_dir.mkdir(parents=True, exist_ok=True)
        legacy_file = legacy_dir / "legacy.json"
        legacy_file.write_text(json.dumps({"issue": issue_ref, "fq_brief": f"{issue_ref}:brief:4#1"}), encoding="utf-8")
        with self.assertRaises(ValidationError) as residual_err:
            self.run_receipt(brief_fq=f"{issue_ref}:brief:4#1", file_path=rc4_file, cwd=wd_4)
        self.assertIn("receipt-intents", str(residual_err.exception))
        legacy_file.unlink()

        rc, out, _ = self.run_receipt(brief_fq=f"{issue_ref}:brief:4#1", file_path=rc4_file, cwd=wd_4)
        self.assertEqual(rc, 0)
        self.assertIn("新记", out)
        rec4 = find_record_by_key(self.inner_forge.get_issue(issue_ref), "receipt:4#1")
        assert rec4 is not None
        self.assertNotIn("late", rec4)

    def test_preseal_hydration_local_error_preserves_stage_b_recovery_metadata(self) -> None:
        """R1 blocker 5: local pending-merge read/corrupt error during pre-seal hydration after partial
        comment landing must raise Stage B CommitStageError(exit_code=4) with landed_comment_ids."""
        issue_ref, _, _ = seed_issue_after_3_1(self.inner_forge, self.wl, self.home, merge_3_1=True)
        wd_4 = self.make_workdir("4", 1, issue_ref=issue_ref)
        add_logged_comment(
            self.inner_forge, self.wl, issue_ref, "alice",
            {"kind": "brief", "key": "brief:4#1", "by": "调度", "stage": "4", "attempt": 1, "refs": [], "title": "HydrationDemo·测试", "session": "阶段", "workdir": str(wd_4), "done_when": ["C1"]},
            "简报 4", created_at="2026-01-01T00:06:00Z",
        )
        self.inner_forge.register_session(f"{issue_ref}:brief:4#1")
        rc4_file = self.root / "receipt-4-local-err.md"
        rc4_file.write_text(
            "---\nstatus: 完成\nresult: 有问题\nchecks:\n  - id: C1\n    ok: true\n    evidence: found P1\n"
            "problems:\n  - pid: P1\n    triage: 修\n    state: 待修\n    baseline: main\n    repro: s1\n---\n问题 P1\n",
            encoding="utf-8",
        )

        # Let initial hydration succeed; inject MergePendingStore.load PermissionError/ValidationError on 2nd hydration
        orig_load = MergePendingStore.load
        load_calls = {"n": 0}

        def _fail_preseal_load(self_store: MergePendingStore, iref: str, ua: str) -> dict[str, Any] | None:
            load_calls["n"] += 1
            if load_calls["n"] >= 2:
                raise ValidationError("待决合并记录已损坏，权限拒绝")
            return orig_load(self_store, iref, ua)

        with mock.patch.object(MergePendingStore, "load", _fail_preseal_load):
            with self.assertRaises(CommitStageError) as ctx_err:
                self.run_receipt(brief_fq=f"{issue_ref}:brief:4#1", file_path=rc4_file, cwd=wd_4)
        self.assertEqual(ctx_err.exception.stage, "B")
        self.assertEqual(ctx_err.exception.exit_code, 4)
        self.assertEqual(len(ctx_err.exception.landed_comment_ids), 1)
        self.assertIn("loop receipt", ctx_err.exception.recovery)

    def test_cmd_ruling_retains_independent_freeze_recheck_before_write(self) -> None:
        """R1 blocker 4: cmd_ruling must NOT bypass record_entry's independent reread freeze check."""
        issue_ref, _, _ = seed_issue_after_3_1(self.inner_forge, self.wl, self.home, merge_3_1=True)
        wd_4 = self.make_workdir("4", 1, issue_ref=issue_ref)
        add_logged_comment(
            self.inner_forge, self.wl, issue_ref, "alice",
            {"kind": "brief", "key": "brief:4#1", "by": "调度", "stage": "4", "attempt": 1, "refs": [], "title": "HydrationDemo·测试", "session": "阶段", "workdir": str(wd_4), "done_when": ["C1"]},
            "简报 4", created_at="2026-01-01T00:06:00Z",
        )
        add_logged_comment(
            self.inner_forge, self.wl, issue_ref, "alice",
            {"kind": "problem", "key": "problem:P1:1", "by": "阶段", "stage": "4", "attempt": 1, "refs": ["brief:4#1"], "pid": "P1", "triage": "有争议", "state": "待修", "baseline": "main"},
            "争议 P1", created_at="2026-01-01T00:06:30Z",
        )
        add_logged_comment(
            self.inner_forge, self.wl, issue_ref, "alice",
            {"kind": "receipt", "key": "receipt:4#1", "by": "阶段", "stage": "4", "attempt": 1, "refs": ["brief:4#1"], "status": "完成", "result": "有问题", "checks": [{"id": "C1", "ok": True, "evidence": "P1"}]},
            "测试有问题", created_at="2026-01-01T00:07:00Z",
        )
        ru_unit = "裁决:problem:P1:1"
        wd_ru = self.make_workdir(ru_unit, 1, issue_ref=issue_ref)
        add_logged_comment(
            self.inner_forge, self.wl, issue_ref, "alice",
            {"kind": "brief", "key": f"brief:{ru_unit}#1", "by": "调度", "stage": ru_unit, "attempt": 1, "refs": ["problem:P1:1", "receipt:4#1"], "title": "裁决·HydrationDemo·问题分诊", "session": "裁决", "workdir": str(wd_ru), "done_when": ["给出分诊结论"]},
            "裁决简报", created_at="2026-01-01T00:08:00Z",
        )
        ru_file = self.root / "ruling-race.md"
        ru_file.write_text(
            "---\noutcome: 问题分诊\ninstructions: 修复 P1\ntriage:\n  P1: 修\n---\nP1 需修\n",
            encoding="utf-8",
        )

        dictionary = self.home / "redact.yaml"
        dictionary.write_text("v: 1\nterms: [修复 P1]", encoding="utf-8")
        before = (self.home / "write-log.jsonl").read_bytes()
        with mock.patch.object(self.inner_forge, "add_comment") as add, self.assertRaisesRegex(ValidationError, "外发敏感词"):
            self.run_ruling(brief_fq=f"{issue_ref}:brief:{ru_unit}#1", file_path=ru_file, cwd=wd_ru)
        add.assert_not_called()
        self.assertEqual(before, (self.home / "write-log.jsonl").read_bytes())
        dictionary.unlink()

        # Inject a concurrent `stopped` right before record_entry's independent get_issue (3rd get_issue call)
        orig_get_issue = self.forge.get_issue
        seen = {"n": 0}

        def _race_get_issue(iref: str) -> dict[str, Any]:
            seen["n"] += 1
            if seen["n"] == 3:
                add_logged_comment(
                    self.inner_forge, self.wl, issue_ref, "alice",
                    {"kind": "stopped", "key": f"stopped:brief:{ru_unit}#1", "by": "调度", "stage": ru_unit, "attempt": 1, "refs": [f"brief:{ru_unit}#1"], "brief": f"brief:{ru_unit}#1", "reason": "并发叫停"},
                    "并发叫停裁决", created_at="2026-01-01T00:08:30Z",
                )
            return orig_get_issue(iref)

        with mock.patch.object(self.forge, "get_issue", side_effect=_race_get_issue):
            with self.assertRaises(ValidationError) as ctx_err:
                self.run_ruling(brief_fq=f"{issue_ref}:brief:{ru_unit}#1", file_path=ru_file, cwd=wd_ru)
        self.assertIn("stopped", str(ctx_err.exception))


class TestUntrustedVoidAndHttpRoundTripParity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / ".xxn-loop"
        for role in ("搭档", "调度", "巡检"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.wl = JsonlWriteLogStore(self.home / "write-log.jsonl")
        self.config: dict[str, Any] = {"owner": "alice", "repos": ["o/r"]}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_untrusted_void_cannot_break_bound_pr_hydration_with_sibling_closed_pr(self) -> None:
        """R1 blocker 3: an unlogged remote `void` targeting the merge confirm must be excluded during
        PR hydration identically to final fold so bound_pr_id is preserved despite sibling closed PR."""
        server = MockGitHubServer(active_login="alice")
        forge = GitHubForge(runner=server)
        head, pr_id = "e" * 40, "o/r#31"
        issue_ref, expected_base, work_branch = seed_issue_after_3_1(
            forge, self.wl, self.home, pr_id=pr_id, head=head, merge_3_1=True
        )
        # Seed sibling closed PR on the same branch + the bound merged PR
        server.seed_pr("o/r", number=30, head="9" * 40, head_branch=work_branch, base_branch=expected_base, state="closed")
        server.seed_pr("o/r", number=31, head=head, head_branch=work_branch, base_branch=expected_base, state="merged", required_ci={"build": "success"})
        server.prs["o/r"][31]["merged_at"] = "2026-12-06T12:00:05Z"
        confirm_cid = None
        for c in server.comments[("o/r", 1)]:
            c["created_at"] = "2026-12-06T11:00:00Z"
            rec = parse_comment_record(c)
            if isinstance(rec, dict) and rec.get("kind") == "confirm":
                confirm_cid = c["id"]
        assert confirm_cid is not None

        # Remote void landed on confirm comment WITHOUT write-log entry (untrusted void)
        void_rec = {
            "v": 1, "kind": "void", "key": f"void:{confirm_cid}", "by": "搭档",
            "stage": "", "refs": [], "comment": confirm_cid, "reason": "unlogged remote void",
            "at": "2026-12-06T12:02:00Z",
        }
        v_comment = forge.add_comment(issue_ref, render_record_comment("HydrationDemo", void_rec, "未入账作废"), author="alice")
        for c in server.comments[("o/r", 1)]:
            if c["id"] == v_comment["id"]:
                c["created_at"] = "2026-12-06T12:02:00Z"

        # cmd_where must still see stage 4 (bound PR #31 preserved, no fallback to ambiguous branch list)
        out_buf = io.StringIO()
        prev_cwd = os.getcwd()
        try:
            os.chdir(self.home / "roles" / "搭档")
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                with redirect_stdout(out_buf):
                    rc = cmd_where(argparse.Namespace(issue=issue_ref), forge, self.config, write_log=self.wl)
        finally:
            os.chdir(prev_cwd)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out_buf.getvalue())["current_stage"], "4")

    def test_collect_eval_inputs_uses_single_write_log_snapshot_across_hydration_and_fold(self) -> None:
        """R2 qual blocker 2: concurrent write-log append of a void after collect_eval_inputs reads
        the log must NOT cause hydration to reread a newer log while final fold uses the older snapshot."""
        server = MockGitHubServer(active_login="alice")
        forge = GitHubForge(runner=server)
        head, pr_id = "f" * 40, "o/r#31"
        issue_ref, expected_base, work_branch = seed_issue_after_3_1(
            forge, self.wl, self.home, pr_id=pr_id, head=head, merge_3_1=True
        )
        server.seed_pr("o/r", number=30, head="9" * 40, head_branch=work_branch, base_branch=expected_base, state="closed")
        server.seed_pr("o/r", number=31, head=head, head_branch=work_branch, base_branch=expected_base, state="merged", required_ci={"build": "success"})
        server.prs["o/r"][31]["merged_at"] = "2026-12-06T12:00:05Z"
        confirm_cid = None
        for c in server.comments[("o/r", 1)]:
            c["created_at"] = "2026-12-06T11:00:00Z"
            rec = parse_comment_record(c)
            if isinstance(rec, dict) and rec.get("kind") == "confirm":
                confirm_cid = c["id"]
        assert confirm_cid is not None

        void_rec = {
            "v": 1, "kind": "void", "key": f"void:{confirm_cid}", "by": "搭档",
            "stage": "", "refs": [], "comment": confirm_cid, "reason": "concurrent logged void",
            "at": "2026-12-06T12:02:00Z",
        }
        v_comment = forge.add_comment(issue_ref, render_record_comment("HydrationDemo", void_rec, "并发作废"), author="alice")
        for c in server.comments[("o/r", 1)]:
            if c["id"] == v_comment["id"]:
                c["created_at"] = "2026-12-06T12:02:00Z"

        # Snapshot log BEFORE the void is logged, then append the void to disk before collect_eval_inputs hydrates
        stale_entries = self.wl.load_all_entries()
        self.wl.append(issue_ref, v_comment, void_rec)

        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            issues, inflight, host_sess = collect_eval_inputs(
                forge, self.config, issue_ref=issue_ref, write_log=self.wl, write_log_entries=stale_entries
            )
        self.assertEqual(len(issues), 1)
        self.assertIn("3.1#1", issues[0].get("merged_prs") or {})
        nxt = loop_next(issues, self.config, issue_filter=issue_ref, host_sessions=host_sess, inflight_by_issue=inflight)
        self.assertFalse(any(a["key"].startswith(f"merge-evidence:{issue_ref}:") for a in nxt["actions"]))

    def test_unbound_single_pr_hydration_does_not_repeat_list_get_on_github_and_gitlab(self) -> None:
        """R1 blocker 2 (quality): unbound single-PR hydration must do list -> detail (1 list GET, NOT 2)
        and still return AMBIGUOUS_PR_ERROR when multiple PRs share the branch."""
        # 1. GitHubForge: single unbound PR -> exactly 1 pulls list GET + 1 pull detail GET
        gh_server = MockGitHubServer(active_login="alice")
        gh_forge = GitHubForge(runner=gh_server)
        iss = gh_forge.create_issue("o/r", "SingleListGH", "## 目标\nDemo\n", "alice", labels=["loop"])
        issue_ref = iss["ref"]
        base_b = default_baseline_branch(iss)
        work_b = default_work_branch(iss, "3.1", 1)
        assert work_b is not None
        add_logged_comment(
            gh_forge, self.wl, issue_ref, "alice",
            {"kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "owner": "alice", "source": "用户", "repos": ["o/r"], "brought": {"需求说明": "Demo", "设计": "无", "测试期望": "无", "阶段拆分": "无"}},
            "需求登记", created_at="2026-12-06T10:59:00Z", title="SingleListGH",
        )
        add_logged_comment(
            gh_forge, self.wl, issue_ref, "alice",
            {"kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": [], "title": "SingleListGH·3.1", "session": "阶段", "workdir": str(self.home / "work/o+r-1/3.1#1/o+r"), "done_when": ["C1"], "branch": work_b},
            "简报", created_at="2026-12-06T11:00:00Z", title="SingleListGH",
        )
        gh_server.seed_pr("o/r", number=41, head="1" * 40, head_branch=work_b, base_branch=base_b, state="open")
        raw_gh = gh_forge.get_issue(issue_ref)
        gh_server.calls.clear()
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            hydrated_gh = hydrate_issue_prs(gh_forge, raw_gh, "alice", write_log=self.wl)
        self.assertEqual(hydrated_gh["prs"]["3.1#1"]["pr"], "o/r#41")
        gh_list_calls = [c for c in gh_server.calls if c.get("method") == "GET" and "/pulls?" in str(c.get("endpoint", ""))]
        gh_detail_calls = [c for c in gh_server.calls if c.get("method") == "GET" and str(c.get("endpoint", "")).endswith("/pulls/41")]
        self.assertEqual(len(gh_list_calls), 1, f"expected 1 GitHub PR list GET, got {gh_list_calls}")
        self.assertEqual(len(gh_detail_calls), 1, f"expected 1 GitHub PR detail GET, got {gh_detail_calls}")

        # Add a second PR on the same branch -> must return AMBIGUOUS_PR_ERROR without detail GET
        gh_server.seed_pr("o/r", number=42, head="2" * 40, head_branch=work_b, base_branch=base_b, state="closed")
        gh_server.calls.clear()
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            hydrated_amb = hydrate_issue_prs(gh_forge, raw_gh, "alice", write_log=self.wl)
        self.assertEqual(hydrated_amb["prs"]["3.1#1"].get("error"), AMBIGUOUS_PR_ERROR)

        # 2. GitLabForge: single unbound MR -> exactly 1 merge_requests list GET + 1 detail GET
        gl_server = _OfflineGitLabServer(auth_user="alice")
        gl_forge = GitLabForge(
            host="gitlab.example.com", scheme="https", owner="alice",
            runner=gl_server.runner, base_env={}, retry_sleep=lambda _: None,
        )
        gl_wl = JsonlWriteLogStore(self.home / "gl-write-log.jsonl")
        iss_gl = gl_forge.create_issue("o/r", "SingleListGL", "## 目标\nDemo\n", "alice", labels=["loop"])
        gl_ref = iss_gl["ref"]
        gl_base = default_baseline_branch(iss_gl)
        gl_work = default_work_branch(iss_gl, "3.1", 1)
        assert gl_work is not None
        add_logged_comment(
            gl_forge, gl_wl, gl_ref, "alice",
            {"kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "owner": "alice", "source": "用户", "repos": ["o/r"], "brought": {"需求说明": "Demo", "设计": "无", "测试期望": "无", "阶段拆分": "无"}},
            "需求登记", created_at="2026-12-06T10:59:00Z", title="SingleListGL",
        )
        add_logged_comment(
            gl_forge, gl_wl, gl_ref, "alice",
            {"kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": [], "title": "SingleListGL·3.1", "session": "阶段", "workdir": str(self.home / "work/o+r-1/3.1#1/o+r"), "done_when": ["C1"], "branch": gl_work},
            "简报", created_at="2026-12-06T11:00:00Z", title="SingleListGL",
        )
        gl_server.seed_mr("o/r", number=51, head="3" * 40, head_branch=gl_work, base_branch=gl_base, state="open")
        raw_gl = gl_forge.get_issue(gl_ref)
        gl_server.calls.clear()
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            hydrated_gl = hydrate_issue_prs(gl_forge, raw_gl, "alice", write_log=gl_wl)
        self.assertEqual(hydrated_gl["prs"]["3.1#1"]["pr"], "o/r!51")
        gl_list_calls = [c for c in gl_server.calls if c.get("method") == "GET" and "/merge_requests?" in str(c.get("endpoint", ""))]
        gl_detail_calls = [c for c in gl_server.calls if c.get("method") == "GET" and str(c.get("endpoint", "")).split("?", 1)[0].endswith("/merge_requests/51")]
        self.assertEqual(len(gl_list_calls), 1, f"expected 1 GitLab MR list GET, got {gl_list_calls}")
        self.assertEqual(len(gl_detail_calls), 1, f"expected 1 GitLab MR detail GET, got {gl_detail_calls}")

    def test_readonly_skip_merged_prs_edges_superseded_derived_tip_and_fallbacks(self) -> None:
        """TE-3 edge contract: witness-derived tip, superseded attempt prs-only write, stale after_comment_id
        rejection, and silent fallback on every invalid snapshot or pending record."""
        server = MockGitHubServer(active_login="alice")
        forge = GitHubForge(runner=server)
        head1 = "1" * 40
        head2 = "2" * 40
        landed1 = "a" * 40
        landed2 = "b" * 40
        stages = [
            {"id": "3.1", "name": "交付1", "kind": "交付"},
            {"id": "3.2", "name": "交付2", "kind": "交付"},
        ]
        issue_ref, expected_base, work_b1 = seed_issue_after_3_1(
            forge, self.wl, self.home, stages=stages, pr_id="o/r#31", head=head1, merge_3_1=True
        )
        # Seed attempt 2 for 3.1 so 3.1#1 is superseded (is_active_latest=False) and 3.1#2 is active latest
        work_b2 = work_b1.replace("-r1", "-r2")
        add_logged_comment(
            forge, self.wl, issue_ref, "alice",
            {"kind": "brief", "key": "brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2, "refs": [], "title": "HydrationDemo·3.1", "session": "阶段", "done_when": ["C1"], "branch": work_b2},
            "简报 3.1#2", created_at="2026-12-06T12:05:00Z",
        )
        add_logged_comment(
            forge, self.wl, issue_ref, "alice",
            {"kind": "receipt", "key": "receipt:3.1#2", "by": "阶段", "stage": "3.1", "attempt": 2, "refs": ["brief:3.1#2"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}], "delivery_pr": {"pr": "o/r#32", "head": head2}},
            "回执 3.1#2", created_at="2026-12-06T12:06:00Z",
        )
        conf2_comment = add_logged_comment(
            forge, self.wl, issue_ref, "alice",
            {"kind": "confirm", "key": f"confirm:自动:合并进基线:3.1#2:{pr_token('o/r#32')}:{head2[:8]}", "by": "偏好", "stage": "3.1", "attempt": 2, "refs": ["receipt:3.1#2"], "decision": "同意", "pr": "o/r#32", "head": head2},
            "自动确认 3.1#2", created_at="2026-12-06T12:07:00Z",
        )
        conf1_cid = None
        for c in server.comments[("o/r", 1)]:
            if c["id"] < conf2_comment["id"] and not str(c.get("created_at") or "").startswith("2026-12-06"):
                c["created_at"] = "2026-12-06T11:00:00Z"
            rec = parse_comment_record(c)
            if isinstance(rec, dict) and rec.get("kind") == "confirm" and rec.get("pr") == "o/r#31":
                conf1_cid = c["id"]
        assert conf1_cid is not None

        server.seed_pr(
            "o/r", number=31, head=head1, head_branch=work_b1, base_branch=expected_base,
            state="merged", required_ci={"build": "success"},
            body=f"Loop: {issue_ref}\nExtra dynamic body 1",
        )
        server.prs["o/r"][31]["merged_at"] = "2026-12-06T12:00:05Z"
        server.prs["o/r"][31]["merge_commit_sha"] = landed1
        server.seed_pr(
            "o/r", number=32, head=head2, head_branch=work_b2, base_branch=expected_base,
            state="merged", required_ci={"build": "success"},
            body=f"Loop: {issue_ref}\nExtra dynamic body 2",
        )
        server.prs["o/r"][32]["merged_at"] = "2026-12-06T12:08:05Z"
        server.prs["o/r"][32]["merge_commit_sha"] = landed2

        w_store = MergeWitnessStore(fallback_dir=self.home)
        p_store = MergePendingStore(fallback_dir=self.home)
        raw = forge.get_issue(issue_ref)
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            # Witness for 3.1#1 omits baseline_tip_sha (must derive from 40-char landed_sha)
            w_store.save(
                issue_ref, "3.1#1", repo="o/r", pr_id="o/r#31", head=head1, base_branch=expected_base,
                confirm_cid=conf1_cid, merged_at="2026-12-06T12:00:05Z", landed_sha=landed1,
            )
            w_store.save(
                issue_ref, "3.1#2", repo="o/r", pr_id="o/r#32", head=head2, base_branch=expected_base,
                confirm_cid=conf2_comment["id"], merged_at="2026-12-06T12:08:05Z", landed_sha=landed2,
                baseline_tip_sha=landed2,
            )

            server.calls.clear()
            fast_hyd = hydrate_issue_prs(
                forge, raw, "alice", write_log=self.wl, pending_store=p_store, witness_store=w_store,
                readonly_skip_merged_prs=True,
            )
            self.assertEqual([c for c in server.calls if "/pulls" in str(c.get("endpoint", ""))], [])
            # The superseded landing remains evidence for per-item verification.
            self.assertIn("3.1#1", fast_hyd["prs"])
            self.assertEqual(fast_hyd["prs"]["3.1#1"]["baseline_tip_sha"], landed1)
            self.assertEqual(fast_hyd["merged_prs"]["3.1#1"]["baseline_tip_sha"], landed1)
            self.assertIn("3.1#2", fast_hyd["merged_prs"])
            self.assertEqual(fast_hyd["merged_prs"]["3.1#2"]["landed_sha"], landed2)
            self.assertEqual(fast_hyd["merged_prs"]["3.1#2"]["baseline_tip_sha"], landed2)

            # Compare core merged_prs evidence against live hydration
            server.calls.clear()
            live_hyd = hydrate_issue_prs(
                forge, raw, "alice", write_log=self.wl, pending_store=p_store, witness_store=w_store,
                readonly_skip_merged_prs=False,
            )
            self.assertEqual(len([c for c in server.calls if "/pulls/" in str(c.get("endpoint", ""))]), 2)
            core_fields = ("pr", "repo", "head", "base_branch", "merged_at", "after_comment_id", "landed_sha", "baseline_tip_sha")
            self.assertEqual(
                {k: fast_hyd["merged_prs"]["3.1#2"][k] for k in core_fields},
                {k: live_hyd["merged_prs"]["3.1#2"][k] for k in core_fields},
            )

            # Stale prefilled after_comment_id must NOT bypass _derive_merge_order on same-second conflict
            w_store.clear(issue_ref, "3.1#2")
            d9_comment = add_logged_comment(
                forge, self.wl, issue_ref, "alice",
                {"kind": "design", "key": "design:v9", "by": "搭档", "stage": "", "refs": [], "version": 9, "hash": "1234567890ab"},
                "同秒设计变更", created_at="2026-12-06T12:08:05Z",
            )
            for c in server.comments[("o/r", 1)]:
                if c["id"] == d9_comment["id"]:
                    c["created_at"] = "2026-12-06T12:08:05Z"
            raw_conflict = forge.get_issue(issue_ref)
            raw_conflict["merged_prs"] = {
                "3.1#2": {
                    "pr": "o/r#32", "repo": "o/r", "head": head2, "base_branch": expected_base,
                    "merged_at": "2026-12-06T12:08:05Z", "after_comment_id": 999999,
                    "landed_sha": landed2, "baseline_tip_sha": landed2,
                }
            }
            server.calls.clear()
            conflict_hyd = hydrate_issue_prs(
                forge, raw_conflict, "alice", write_log=self.wl, pending_store=p_store, witness_store=w_store,
                readonly_skip_merged_prs=True,
            )
            pr_gets = [c for c in server.calls if str(c.get("endpoint", "")).endswith("/pulls/32")]
            self.assertEqual(len(pr_gets), 1, "same-second critical comment must invalidate prefilled shortcut and fall back to get_pr")
            self.assertTrue(conflict_hyd["prs"]["3.1#2"].get("merge_order_unknown"))
            self.assertNotIn("3.1#2", conflict_hyd["merged_prs"])


class TestStaticPrHydrationDataflowContract(unittest.TestCase):
    """Dataflow-aware AST contract guard verifying every `fold_issue` consumes a hydrated issue
    and every unhydrated `fold_issue_for_command` is strictly comment-only."""

    ALLOWED_INTERNAL_DIRECT_FOLD: frozenset[tuple[str, str]] = frozenset(
        {
            ("action_recheck.py", "fold_issue_for_command"),
            ("engine/evaluate.py", "evaluate_all_issues"),
            ("pr_hydration.py", "_resolve_hydration_fold"),
            ("reconcile.py", "reconcile_issue_with_state"),
        }
    )

    ALLOWED_COMMENT_ONLY_FOLD_FOR_CMD: frozenset[tuple[str, str]] = frozenset(
        {
            ("action_recheck.py", "hydrate_and_fold_issue"),
            ("action_recheck.py", "_resolve_fq_record"),
            ("commands_partner.py", "cmd_record"),
            ("commands_partner.py", "cmd_reask"),
            ("commands_partner.py", "cmd_ask_downgrade"),
            ("commands_partner.py", "cmd_design"),
            ("commands_query.py", "_run_adopt_log"),
            ("commands_query.py", "cmd_sync"),
            ("commands_retro.py", "cmd_retro_metrics"),
            ("commands_retro.py", "cmd_retro_redact"),
            ("retro_metrics.py", "collect_issue_retro_metrics"),
            ("retro_preflight.py", "_load_loop_vocab_for_sources"),
            ("write_ops.py", "record_entry"),
        }
    )

    PR_DEPENDENT_HELPERS: frozenset[str] = frozenset(
        {
            "_is_late_before_delivery",
            "has_stop_trigger_before_delivery",
            "running_session_stop_reason",
            "current_stage_obj",
            "evaluate_issue",
            "check_d1_completion_conditions",
            "_batch_problems_for_unit",
            "render_brief_body",
        }
    )

    @staticmethod
    def _call_name(node: ast.Call) -> str | None:
        if isinstance(node.func, ast.Name):
            return node.func.id
        if isinstance(node.func, ast.Attribute):
            return node.func.attr
        return None

    @classmethod
    def _walk_functions_in_tree(cls, rel: str, tree: ast.AST) -> list[tuple[str, str, ast.FunctionDef]]:
        out: list[tuple[str, str, ast.FunctionDef]] = []

        def _visit(node: ast.AST, prefix: str = "") -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.FunctionDef):
                    qname = f"{prefix}.{child.name}" if prefix else child.name
                    out.append((rel, qname, child))
                    _visit(child, qname)
                elif isinstance(child, ast.ClassDef):
                    c_prefix = f"{prefix}.{child.name}" if prefix else child.name
                    _visit(child, c_prefix)
                else:
                    _visit(child, prefix)

        _visit(tree)
        return out

    @classmethod
    def _check_direct_fold_dataflow(cls, rel: str, qname: str, fn: ast.FunctionDef) -> list[str]:
        """Track variable hydration state in statement order within `fn` (excluding nested defs)."""
        if (rel, qname) in cls.ALLOWED_INTERNAL_DIRECT_FOLD:
            return []
        violations: list[str] = []
        hydrated_vars: set[str] = set()

        def _is_hydrated_expr(expr: ast.AST, env: set[str]) -> bool:
            if isinstance(expr, ast.Call):
                return cls._call_name(expr) in {"hydrate_issue_prs", "hydrate_and_fold_issue"}
            if isinstance(expr, ast.Name):
                return expr.id in env
            if isinstance(expr, ast.Dict):
                return any(k is None and isinstance(v, ast.Name) and v.id in env for k, v in zip(expr.keys, expr.values))
            return False

        def _scan_expr(expr: ast.AST, env: set[str]) -> None:
            if isinstance(expr, ast.Call) and cls._call_name(expr) == "fold_issue":
                issue_arg: ast.AST | None = expr.args[0] if expr.args else next(
                    (kw.value for kw in expr.keywords if kw.arg == "issue"), None
                )
                if issue_arg is None or not _is_hydrated_expr(issue_arg, env):
                    arg_src = ast.unparse(issue_arg) if issue_arg is not None else "<missing>"
                    violations.append(
                        f"{rel}:{qname} (line {expr.lineno}) calls fold_issue({arg_src}, ...) with non-hydrated issue"
                    )
            for child in ast.iter_child_nodes(expr):
                if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    _scan_expr(child, env)

        def _scan_stmts(stmts: list[ast.stmt], env: set[str]) -> set[str]:
            cur = set(env)
            for stmt in stmts:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                if isinstance(stmt, ast.If):
                    _scan_expr(stmt.test, cur)
                    body_env = _scan_stmts(stmt.body, cur)
                    else_env = _scan_stmts(stmt.orelse, cur)
                    cur = body_env & else_env
                elif isinstance(stmt, ast.Assign):
                    _scan_expr(stmt.value, cur)
                    is_hyd = _is_hydrated_expr(stmt.value, cur)
                    for tgt in stmt.targets:
                        if isinstance(tgt, ast.Name):
                            cur.add(tgt.id) if is_hyd else cur.discard(tgt.id)
                        elif isinstance(tgt, (ast.Tuple, ast.List)):
                            for idx, elt in enumerate(tgt.elts):
                                if isinstance(elt, ast.Name):
                                    if (
                                        idx == 0
                                        and isinstance(stmt.value, ast.Call)
                                        and cls._call_name(stmt.value) == "hydrate_and_fold_issue"
                                    ):
                                        cur.add(elt.id)
                                    else:
                                        cur.discard(elt.id)
                elif isinstance(stmt, ast.AnnAssign):
                    if stmt.value is not None:
                        _scan_expr(stmt.value, cur)
                        if isinstance(stmt.target, ast.Name):
                            cur.add(stmt.target.id) if _is_hydrated_expr(stmt.value, cur) else cur.discard(stmt.target.id)
                else:
                    for _, field_val in ast.iter_fields(stmt):
                        if isinstance(field_val, list):
                            if field_val and all(isinstance(x, ast.stmt) for x in field_val):
                                cur = _scan_stmts(field_val, cur)
                            else:
                                for item in field_val:
                                    if isinstance(item, ast.ExceptHandler):
                                        _scan_stmts(item.body, cur)
                                    elif isinstance(item, ast.AST):
                                        _scan_expr(item, cur)
                        elif isinstance(field_val, ast.AST):
                            _scan_expr(field_val, cur)
            return cur

        _scan_stmts(fn.body, hydrated_vars)
        return violations

    def test_every_direct_fold_issue_consumes_hydrated_issue_variable(self) -> None:
        pkg_root = SRC_DIR / "xxn_lite_loop"
        violations: list[str] = []
        for path in sorted(pkg_root.rglob("*.py")):
            rel = path.relative_to(pkg_root).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for r, qname, fn in self._walk_functions_in_tree(rel, tree):
                violations.extend(self._check_direct_fold_dataflow(r, qname, fn))
        self.assertEqual(violations, [], "\n".join(violations))

    def test_dataflow_guard_self_check_catches_raw_issue_passed_to_fold_issue(self) -> None:
        """Prove the AST dataflow guard catches folding `raw_issue` even when `hydrate_issue_prs` is present."""
        receipt_src = (SRC_DIR / "xxn_lite_loop" / "receipt.py").read_text(encoding="utf-8")
        mutated = receipt_src.replace(
            "full_folded = fold_issue(issue,", "full_folded = fold_issue(raw_issue,", 1
        )
        self.assertNotEqual(mutated, receipt_src)
        tree = ast.parse(mutated, filename="receipt.py")
        violations: list[str] = []
        for r, qname, fn in self._walk_functions_in_tree("receipt.py", tree):
            violations.extend(self._check_direct_fold_dataflow(r, qname, fn))
        self.assertTrue(
            any("raw_issue" in v for v in violations),
            f"dataflow guard failed to catch raw_issue fold mutation: {violations}",
        )

    def test_comment_only_fold_issue_for_command_callers_are_whitelisted_and_pr_free(self) -> None:
        pkg_root = SRC_DIR / "xxn_lite_loop"
        violations: list[str] = []
        for path in sorted(pkg_root.rglob("*.py")):
            rel = path.relative_to(pkg_root).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for r, qname, fn in self._walk_functions_in_tree(rel, tree):
                direct_calls: set[str] = set()

                def _collect_calls(node: ast.AST) -> None:
                    for ch in ast.iter_child_nodes(node):
                        if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                            continue
                        if isinstance(ch, ast.Call):
                            cname = self._call_name(ch)
                            if cname:
                                direct_calls.add(cname)
                        _collect_calls(ch)

                _collect_calls(fn)
                if "fold_issue_for_command" not in direct_calls:
                    continue
                if (r, qname) not in self.ALLOWED_COMMENT_ONLY_FOLD_FOR_CMD:
                    violations.append(
                        f"{r}:{qname} calls unhydrated fold_issue_for_command() outside explicit comment-only whitelist"
                    )
                    continue
                if (r, qname) == ("action_recheck.py", "hydrate_and_fold_issue"):
                    continue
                unhydrated_vars: set[str] = set()
                for node in ast.walk(fn):
                    if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and self._call_name(node.value) == "fold_issue_for_command":
                        for tgt in node.targets:
                            if isinstance(tgt, ast.Name):
                                unhydrated_vars.add(tgt.id)
                for node in ast.walk(fn):
                    if isinstance(node, ast.Call) and self._call_name(node) in self.PR_DEPENDENT_HELPERS:
                        arg_names = {
                            a.id for a in (*node.args, *(kw.value for kw in node.keywords)) if isinstance(a, ast.Name)
                        }
                        tainted = sorted(arg_names & unhydrated_vars)
                        if tainted:
                            violations.append(
                                f"{r}:{qname} passes unhydrated fold_issue_for_command result {tainted} to {self._call_name(node)}()"
                            )
        self.assertEqual(violations, [], "\n".join(violations))

    def test_readonly_skip_merged_prs_only_enabled_in_status_and_next(self) -> None:
        """AC-3 static boundary guard: only status (including the shared desktop snapshot) and next may pass
        `readonly_skip_merged_prs=True`, and every defining function defaults it to `False`."""
        allowed_true_sites = {
            ("commands_query.py", "cmd_status"),
            ("commands_query.py", "status_payload"),
            ("commands_query.py", "cmd_next"),
        }
        guarded_defs = {
            ("pr_hydration.py", "hydrate_issue_prs"),
            ("action_recheck.py", "hydrate_and_fold_issue"),
            ("action_recheck.py", "_hydrate_issue_pair"),
            ("action_recheck.py", "collect_eval_inputs_with_faults"),
            ("action_recheck.py", "collect_eval_inputs"),
        }
        pkg_root = SRC_DIR / "xxn_lite_loop"
        violations: list[str] = []
        seen_defs: set[tuple[str, str]] = set()
        seen_true_sites: set[tuple[str, str]] = set()
        status_callers = set()

        for path in sorted(pkg_root.rglob("*.py")):
            rel = path.relative_to(pkg_root).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for r, qname, fn in self._walk_functions_in_tree(rel, tree):
                if (r, qname) in guarded_defs:
                    seen_defs.add((r, qname))
                    kw_defaults = dict(zip(fn.args.kwonlyargs, fn.args.kw_defaults))
                    param_node = next((a for a in fn.args.kwonlyargs if a.arg == "readonly_skip_merged_prs"), None)
                    if param_node is None:
                        violations.append(f"{r}:{qname} missing kw-only parameter readonly_skip_merged_prs")
                    else:
                        dflt = kw_defaults.get(param_node)
                        if not (isinstance(dflt, ast.Constant) and dflt.value is False):
                            violations.append(f"{r}:{qname} readonly_skip_merged_prs default must be False")

                for node in ast.walk(fn):
                    if not isinstance(node, ast.Call):
                        continue
                    if isinstance(node.func, ast.Name) and node.func.id == "status_payload":
                        status_callers.add((r, qname))
                    for kw in node.keywords:
                        if kw.arg != "readonly_skip_merged_prs":
                            continue
                        if isinstance(kw.value, ast.Constant) and kw.value.value is True:
                            if (r, qname) not in allowed_true_sites:
                                violations.append(
                                    f"{r}:{qname} (line {node.lineno}) sets readonly_skip_merged_prs=True outside status/next"
                                )
                            else:
                                seen_true_sites.add((r, qname))
                        elif isinstance(kw.value, ast.Name) and kw.value.id == "readonly_skip_merged_prs":
                            continue
                        elif isinstance(kw.value, ast.Constant) and kw.value.value is False:
                            continue
                        else:
                            violations.append(
                                f"{r}:{qname} (line {node.lineno}) passes dynamic readonly_skip_merged_prs={ast.unparse(kw.value)}"
                            )

        self.assertEqual(seen_defs, guarded_defs)
        self.assertEqual(seen_true_sites, allowed_true_sites)
        self.assertEqual(status_callers, {("commands_query.py", "cmd_status"), ("desktop_repos.py", "_registry")})
        self.assertEqual(violations, [], "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
