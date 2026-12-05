"""Contract tests for Forge, HostSessionStore, FakeForge, and hidden-block escaping (PR 1A)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from xxn_lite_loop.engine import _merged_pr_order, fold_issue
from xxn_lite_loop.forge import (
    AMBIGUOUS_PR_ERROR,
    ClosePrResult,
    Forge,
    ForgeAuthError,
    ForgeConflictError,
    ForgeError,
    ForgeNetworkError,
    ForgeNotFoundError,
    ForgeRateLimitError,
    HostSessionSnapshot,
    HostSessionStore,
    MergeResult,
    is_repo_qualified_pr_id,
)
from xxn_lite_loop.schema import parse_comment_record, pr_token, render_record_comment
from xxn_lite_loop.store import FakeForge


class TestForgeContract(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store_path = Path(self._tmp.name) / "forge.json"
        self.forge = FakeForge(self.store_path, default_author="alice")
        self.issue = self.forge.create_issue(
            repo="team/api",
            title="Forge contract demo",
            body="design doc",
            assignee="alice",
            labels=["loop"],
        )
        self.issue_ref = self.issue["ref"]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_dual_protocol_conformance_and_host_snapshot_trust(self) -> None:
        self.assertIsInstance(self.forge, Forge)
        self.assertIsInstance(self.forge, HostSessionStore)
        self.assertTrue(self.forge.self_hydrated_prs)
        self.assertFalse(hasattr(HostSessionStore, "register_session"))

        # Trusted empty snapshot
        snap_empty = self.forge.query_sessions()
        self.assertEqual(snap_empty, HostSessionSnapshot(trusted=True, sessions={}))

        # Trusted populated snapshot (returned as defensive copy)
        self.forge.register_session(f"{self.issue_ref}:brief:1#1")
        snap_pop = self.forge.query_sessions()
        self.assertTrue(snap_pop.trusted)
        self.assertEqual(snap_pop.sessions[f"{self.issue_ref}:brief:1#1"]["state"], "running")

        # Unavailable via sessions=None persists across reload
        self.forge.data["sessions"] = None
        self.forge.save()
        self.forge.refresh()
        snap_none = self.forge.query_sessions()
        self.assertFalse(snap_none.trusted)
        self.assertEqual(snap_none.sessions, {})
        self.assertTrue(snap_none.error)

        # Unavailable via host_unavailable=True
        self.forge.data["sessions"] = {}
        self.forge.data["host_unavailable"] = True
        self.forge.data["host_error"] = "tmux socket unreachable"
        self.forge.save()
        self.forge.refresh()
        snap_down = self.forge.query_sessions()
        self.assertFalse(snap_down.trusted)
        self.assertIn("tmux", snap_down.error)

    def test_error_hierarchy_and_network_sent_classification(self) -> None:
        nf = ForgeNotFoundError("issue missing")
        self.assertIsInstance(nf, ForgeError)
        self.assertIsInstance(nf, KeyError)
        self.assertEqual(str(nf), "issue missing")
        self.assertFalse(nf.retryable)

        auth = ForgeAuthError("403 forbidden")
        rl = ForgeRateLimitError("403 secondary rate limit", sent=False)
        conflict = ForgeConflictError("409 head mismatch")
        self.assertFalse(auth.retryable)
        self.assertTrue(rl.retryable)
        self.assertIs(rl.sent, False)
        self.assertFalse(conflict.retryable)

        net_unsent = ForgeNetworkError("dns failure", sent=False)
        net_sent = ForgeNetworkError("read timeout", sent=True)
        net_unknown = ForgeNetworkError("connection reset")
        self.assertTrue(net_unsent.retryable)
        self.assertIs(net_unsent.sent, False)
        self.assertIs(net_sent.sent, True)
        self.assertIsNone(net_unknown.sent)

        with self.assertRaises(ForgeNotFoundError):
            self.forge.get_issue("team/api#999")
        with self.assertRaises(KeyError):
            self.forge.update_comment(self.issue_ref, 9999, "body")

    def test_hidden_block_escape_and_comment_ordering_roundtrip(self) -> None:
        record = {
            "v": 1,
            "kind": "receipt",
            "key": "receipt:3.1#1",
            "stage": "3.1",
            "attempt": 1,
            "status": "完成",
            "result": "通过",
            "note": "edge --> arrow and a-->b",
            "at": "2026-12-06T00:00:00+08:00",
        }
        rendered = render_record_comment("Title", record, "visible --> text")
        block_body = rendered.split("<!-- loop:v1\n", 1)[1].rsplit("\n-->", 1)[0]
        self.assertNotIn("-->", block_body)
        self.assertIn(r"--\u003e", block_body)

        # Protocol calling style (issue_ref, body, author=..., created_at=...)
        c1 = self.forge.add_comment(
            self.issue_ref,
            rendered,
            author="alice",
            created_at="2026-12-06T00:00:01+08:00",
        )
        # Legacy FakeForge calling style (issue_ref, author, body)
        c2 = self.forge.add_comment(self.issue_ref, "bob", "plain comment")
        # Default author fallback
        c3 = self.forge.add_comment(self.issue_ref, "default author comment")
        self.assertEqual(c1["author"], "alice")
        self.assertEqual(c2["author"], "bob")
        self.assertEqual(c3["author"], "alice")

        # Shuffle comments in raw storage and verify get_issue returns ascending id order
        self.forge.data["repos"]["team/api"]["issues"]["1"]["comments"].reverse()
        self.forge.save()
        self.forge.refresh()
        fetched = self.forge.get_issue(self.issue_ref)
        self.assertEqual([c["id"] for c in fetched["comments"]], [c1["id"], c2["id"], c3["id"]])

        parsed = parse_comment_record(fetched["comments"][0])
        self.assertIsInstance(parsed, dict)
        assert isinstance(parsed, dict)
        self.assertEqual(parsed["note"], "edge --> arrow and a-->b")

    def test_repo_qualified_pr_cross_repo_isolation_and_disambiguation(self) -> None:
        self.assertTrue(is_repo_qualified_pr_id("team/api#10"))
        self.assertTrue(is_repo_qualified_pr_id("group/sub/proj!42"))
        self.assertFalse(is_repo_qualified_pr_id("PR #10"))
        self.assertNotEqual(pr_token("team/api#10"), pr_token("team/web#10"))

        # Main repo has no PR, sub-repo has team/web#10
        self.forge.set_pr(
            self.issue_ref,
            "3.1#1",
            repo="team/web",
            pr_id="team/web#10",
            head="a" * 40,
            branch="loopwork/team+api-1-3.1",
            base_branch="loop/team+api-1",
            required_ci={"ci": "pass"},
        )
        self.assertIsNone(
            self.forge.get_pr(
                self.issue_ref,
                "3.1#1",
                repo="team/api",
                branch="loopwork/team+api-1-3.1",
                base_branch="loop/team+api-1",
            )
        )
        sub_pr = self.forge.get_pr(
            self.issue_ref,
            "3.1#1",
            repo="team/web",
            branch="loopwork/team+api-1-3.1",
            base_branch="loop/team+api-1",
        )
        self.assertIsNotNone(sub_pr)
        assert sub_pr is not None
        self.assertEqual(sub_pr["pr"], "team/web#10")
        self.assertEqual(sub_pr["repo"], "team/web")

        # Same PR number in main repo stays isolated
        self.forge.set_pr(
            self.issue_ref,
            "3.2#1",
            repo="team/api",
            pr_id="team/api#10",
            head="b" * 40,
            branch="loopwork/team+api-1-3.2",
            base_branch="loop/team+api-1",
            required_ci={"ci": "pass"},
        )
        self.assertEqual(len(self.forge.find_prs("team/web", state="open")), 1)
        self.assertEqual(len(self.forge.find_prs("team/api", state="open")), 1)

        # Multiple open PRs on same (repo, branch, base_branch) -> ambiguous sentinel
        self.forge.add_repo_pr(
            "team/web",
            pr_id="team/web#11",
            head="c" * 40,
            head_branch="loopwork/team+api-1-3.1",
            base_branch="loop/team+api-1",
            state="open",
        )
        ambig = self.forge.get_pr(
            self.issue_ref,
            "3.1#1",
            repo="team/web",
            branch="loopwork/team+api-1-3.1",
            base_branch="loop/team+api-1",
        )
        self.assertIsNotNone(ambig)
        assert ambig is not None
        self.assertEqual(ambig["error"], AMBIGUOUS_PR_ERROR)
        self.assertEqual(len(ambig["candidates"]), 2)
        with self.assertRaises(ForgeConflictError):
            self.forge.close_pr(
                self.issue_ref,
                "3.1#1",
                repo="team/web",
                branch="loopwork/team+api-1-3.1",
            )

        # Bound pr_id disambiguates even on reused branch with closed + merged PRs
        self.forge.close_pr(self.issue_ref, "3.1#1", repo="team/web", pr_id="team/web#10", reason="superseded")
        self.forge.mark_pr_merged(self.issue_ref, "3.1#2", repo="team/web", pr_id="team/web#11", head="c" * 40)
        unbound_hist = self.forge.get_pr(
            self.issue_ref,
            "3.1#2",
            repo="team/web",
            branch="loopwork/team+api-1-3.1",
            base_branch="loop/team+api-1",
        )
        self.assertIsNotNone(unbound_hist)
        assert unbound_hist is not None
        self.assertEqual(unbound_hist["error"], AMBIGUOUS_PR_ERROR)

        bound = self.forge.get_pr(
            self.issue_ref,
            "3.1#2",
            repo="team/web",
            branch="loopwork/team+api-1-3.1",
            base_branch="loop/team+api-1",
            pr_id="team/web#11",
        )
        self.assertIsNotNone(bound)
        assert bound is not None
        self.assertEqual(bound["pr"], "team/web#11")
        self.assertEqual(bound["state"], "merged")
        self.assertTrue(bound["merged"])

        # Bound pr_id still enforces explicit base_branch and branch constraints (R1 B3)
        self.assertIsNone(
            self.forge.get_pr(
                self.issue_ref,
                "3.1#2",
                repo="team/web",
                base_branch="loop/other-99",
                pr_id="team/web#11",
            )
        )
        self.assertIsNone(
            self.forge.get_pr(
                self.issue_ref,
                "3.1#2",
                repo="team/web",
                branch="loopwork/other-branch",
                pr_id="team/web#11",
            )
        )

    def test_merge_pr_locks_repo_pr_head_base_and_separates_queue_vs_unknown(self) -> None:
        base = "loop/team+api-1"
        sha = "1" * 40
        self.forge.set_pr(
            self.issue_ref,
            "3.1#1",
            repo="team/api",
            pr_id="team/api#21",
            head=sha,
            branch="loopwork/team+api-1-3.1",
            base_branch=base,
            required_ci={"ci": "pass"},
        )

        # Forbids auto-merge and merge queue flags
        with self.assertRaises(ValueError):
            self.forge.merge_pr(
                self.issue_ref,
                "3.1#1",
                repo="team/api",
                pr_id="team/api#21",
                expected_head=sha,
                expected_base_branch=base,
                allow_auto_merge=True,
            )
        with self.assertRaises(ValueError):
            self.forge.merge_pr(
                self.issue_ref,
                "3.1#1",
                repo="team/api",
                pr_id="team/api#21",
                expected_head=sha,
                expected_base_branch=base,
                allow_merge_queue=True,
            )

        # Rejects merging into default branch (non-loop/*)
        res_main = self.forge.merge_pr(
            self.issue_ref,
            "3.1#1",
            repo="team/api",
            pr_id="team/api#21",
            expected_head=sha,
            expected_base_branch="main",
        )
        self.assertEqual(res_main.status, "base_mismatch")
        self.assertFalse(res_main.merged)

        # Rejects PR mismatch and head mismatch
        res_pr = self.forge.merge_pr(
            self.issue_ref,
            "3.1#1",
            repo="team/api",
            pr_id="team/api#99",
            expected_head=sha,
            expected_base_branch=base,
        )
        self.assertEqual(res_pr.status, "pr_mismatch")

        res_head = self.forge.merge_pr(
            self.issue_ref,
            "3.1#1",
            repo="team/api",
            pr_id="team/api#21",
            expected_head="2" * 40,
            expected_base_branch=base,
        )
        self.assertEqual(res_head.status, "head_mismatch")

        # Rejects merge-time base drift to main (get_pr still sees current base_branch before merge_pr catches drift)
        self.forge.set_pr(
            self.issue_ref,
            "3.1#1",
            repo="team/api",
            pr_id="team/api#21",
            head=sha,
            branch="loopwork/team+api-1-3.1",
            base_branch=base,
            merge_base_override="main",
        )
        for lookup_kwargs in (
            {"repo": "team/api", "pr_id": "team/api#21", "base_branch": base},
            {"repo": "team/api", "branch": "loopwork/team+api-1-3.1", "base_branch": base},
        ):
            found_drift = self.forge.get_pr(self.issue_ref, "3.1#1", **lookup_kwargs)
            self.assertIsNotNone(found_drift)
            assert found_drift is not None
            self.assertEqual(found_drift["base_branch"], base)
        self.assertIsNone(
            self.forge.get_pr(self.issue_ref, "3.1#1", repo="team/api", pr_id="team/api#21", base_branch="main")
        )
        self.assertIsNone(
            self.forge.get_pr(
                self.issue_ref, "3.1#1", repo="team/api", branch="loopwork/team+api-1-3.1", base_branch="main"
            )
        )
        res_drift = self.forge.merge_pr(
            self.issue_ref,
            "3.1#1",
            repo="team/api",
            pr_id="team/api#21",
            expected_head=sha,
            expected_base_branch=base,
        )
        self.assertEqual(res_drift.status, "base_mismatch")
        self.assertFalse(self.forge.is_pr_merged(self.issue_ref, "3.1#1"))

        # Explicitly separates rejected_auto_merge_or_queue vs queued_or_deferred
        self.forge.set_pr(
            self.issue_ref,
            "3.1#1",
            repo="team/api",
            pr_id="team/api#21",
            head=sha,
            base_branch=base,
            merge_rejected_queue=True,
        )
        res_rej = self.forge.merge_pr(
            self.issue_ref,
            "3.1#1",
            repo="team/api",
            pr_id="team/api#21",
            expected_head=sha,
            expected_base_branch=base,
        )
        self.assertEqual(res_rej.status, "rejected_auto_merge_or_queue")
        pr_after_rej = self.forge.get_pr(self.issue_ref, "3.1#1")
        assert pr_after_rej is not None
        self.assertEqual(pr_after_rej["state"], "open")
        self.assertFalse(pr_after_rej["queued"])

        self.forge.set_pr(
            self.issue_ref,
            "3.1#1",
            repo="team/api",
            pr_id="team/api#21",
            head=sha,
            base_branch=base,
            merge_queued=True,
        )
        res_q = self.forge.merge_pr(
            self.issue_ref,
            "3.1#1",
            repo="team/api",
            pr_id="team/api#21",
            expected_head=sha,
            expected_base_branch=base,
        )
        self.assertEqual(res_q.status, "queued_or_deferred")
        pr_after_q = self.forge.get_pr(self.issue_ref, "3.1#1")
        assert pr_after_q is not None
        self.assertTrue(pr_after_q["queued"])
        self.assertFalse(pr_after_q["merged"])

        # unknown_outcome: re-read distinguishes merged / closed / queued (canonical numeric PR IDs)
        for idx, (outcome, expected_state, expected_merged, expected_queued) in enumerate(
            (
                ("merged", "merged", True, False),
                ("closed", "closed", False, False),
                ("queued", "open", False, True),
            ),
            start=1,
        ):
            ua_key = f"3.2#{idx}"
            pr_id = f"team/api#{30 + idx}"
            self.forge.set_pr(
                self.issue_ref,
                ua_key,
                repo="team/api",
                pr_id=pr_id,
                head=sha,
                base_branch="" if outcome == "merged" else base,
                merge_unknown_outcome=outcome,
            )
            res_u = self.forge.merge_pr(
                self.issue_ref,
                ua_key,
                repo="team/api",
                pr_id=pr_id,
                expected_head=sha,
                expected_base_branch=base,
            )
            self.assertEqual(res_u.status, "unknown_outcome")
            self.assertFalse(res_u.merged)
            self.forge.refresh()
            reread = self.forge.get_pr(self.issue_ref, ua_key, repo="team/api", pr_id=pr_id)
            assert reread is not None
            self.assertEqual(reread["state"], expected_state)
            self.assertEqual(reread["merged"], expected_merged)
            self.assertEqual(reread["queued"], expected_queued)
            if outcome == "merged":
                # R1 B04: legacy fixture with empty base_branch persists locked loop/* base on merge
                self.assertEqual(reread["base_branch"], base)
                self.assertEqual(reread["head"], sha)

        # Clean merge succeeds and persists merged_prs
        self.forge.set_pr(
            self.issue_ref,
            "3.3#1",
            repo="team/api",
            pr_id="team/api#40",
            head=sha,
            base_branch=base,
        )
        res_ok = self.forge.merge_pr(
            self.issue_ref,
            "3.3#1",
            repo="team/api",
            pr_id="team/api#40",
            expected_head=sha,
            expected_base_branch=base,
        )
        self.assertIsInstance(res_ok, MergeResult)
        self.assertTrue(res_ok.merged)
        self.assertEqual(res_ok.status, "merged")
        self.assertTrue(self.forge.is_pr_merged(self.issue_ref, "3.3#1", repo="team/api", pr_id="team/api#40"))

    def test_close_pr_idempotency_alias_sync_and_merged_protection(self) -> None:
        base = "loop/team+api-1"
        sha = "d" * 40
        # Carry over PR from 3.1#1 -> 3.1#2, merge via 3.1#2, verify 3.1#1 syncs to merged and cannot be closed
        self.forge.set_pr(
            self.issue_ref,
            "3.1#1",
            repo="team/api",
            pr_id="team/api#51",
            head=sha,
            branch="loopwork/team+api-1-3.1",
            base_branch=base,
        )
        carried = self.forge.carry_over_pr(self.issue_ref, "3.1#1", "3.1#2")
        self.assertIsNotNone(carried)

        # Deduplicating carried-over aliases yields 1 PR (NOT ambiguous)
        single = self.forge.get_pr(
            self.issue_ref,
            "3.1#2",
            repo="team/api",
            branch="loopwork/team+api-1-3.1",
            base_branch=base,
        )
        self.assertIsNotNone(single)
        assert single is not None
        self.assertNotIn("error", single)
        self.assertEqual(single["pr"], "team/api#51")

        self.forge.merge_pr(
            self.issue_ref,
            "3.1#2",
            repo="team/api",
            pr_id="team/api#51",
            expected_head=sha,
            expected_base_branch=base,
        )
        alias_old = self.forge.get_pr(self.issue_ref, "3.1#1")
        assert alias_old is not None
        self.assertEqual(alias_old["state"], "merged")
        self.assertTrue(alias_old["merged"])

        # Attempting to close old attempt alias after carry-over merge is refused
        res_merged = self.forge.close_pr(
            self.issue_ref,
            "3.1#1",
            repo="team/api",
            pr_id="team/api#51",
            reason="redo",
        )
        self.assertIsInstance(res_merged, ClosePrResult)
        self.assertFalse(res_merged.closed)
        self.assertEqual(res_merged.status, "already_merged")
        self.assertTrue(self.forge.is_pr_merged(self.issue_ref, "3.1#1"))

        # Closing an open carried-over PR closes all aliases and is idempotent
        self.forge.set_pr(
            self.issue_ref,
            "3.2#1",
            repo="team/api",
            pr_id="team/api#52",
            head="e" * 40,
            branch="loopwork/team+api-1-3.2",
            base_branch=base,
        )
        self.forge.carry_over_pr(self.issue_ref, "3.2#1", "3.2#2")
        res_close = self.forge.close_pr(self.issue_ref, "3.2#1", reason="reset lineage")
        self.assertTrue(res_close.closed)
        self.assertEqual(res_close.status, "closed")
        p1 = self.forge.get_pr(self.issue_ref, "3.2#1")
        p2 = self.forge.get_pr(self.issue_ref, "3.2#2")
        assert p1 is not None and p2 is not None
        self.assertEqual(p1["state"], "closed")
        self.assertEqual(p2["state"], "closed")

        res_again = self.forge.close_pr(self.issue_ref, "3.2#2", reason="retry")
        self.assertFalse(res_again.closed)
        self.assertEqual(res_again.status, "already_closed")

        res_missing = self.forge.close_pr(self.issue_ref, "3.9#1")
        self.assertFalse(res_missing.closed)
        self.assertEqual(res_missing.status, "not_found")

        # PR-level lookup_fail & close_fail raise ForgeNetworkError
        self.forge.set_pr(
            self.issue_ref,
            "3.4#1",
            repo="team/api",
            pr_id="team/api#54",
            head="f" * 40,
            lookup_fail=True,
        )
        with self.assertRaises(ForgeNetworkError):
            self.forge.get_pr(self.issue_ref, "3.4#1")

        self.forge.set_pr(
            self.issue_ref,
            "3.5#1",
            repo="team/api",
            pr_id="team/api#55",
            head="f" * 40,
            close_fail=True,
        )
        with self.assertRaises(ForgeNetworkError):
            self.forge.close_pr(self.issue_ref, "3.5#1")

    def test_declarative_fault_injection_for_b3_and_403_auth_vs_rate_limit(self) -> None:
        # sent=False leaves zero comments persisted
        self.forge.inject_fault(
            "add_comment",
            error="network",
            sent=False,
            persist_before_raise=False,
            match_key="unsent-marker",
        )
        with self.assertRaises(ForgeNetworkError) as ctx_unsent:
            self.forge.add_comment(self.issue_ref, "unsent-marker", author="alice")
        self.assertIs(ctx_unsent.exception.sent, False)
        self.assertEqual(len(self.forge.get_issue(self.issue_ref)["comments"]), 0)

        # sent=True with persist_before_raise=True persists comment then raises timeout
        self.forge.inject_fault(
            "add_comment",
            error="network",
            sent=True,
            persist_before_raise=True,
            match_key="lost-response",
        )
        with self.assertRaises(ForgeNetworkError) as ctx_sent:
            self.forge.add_comment(self.issue_ref, "lost-response", author="alice")
        self.assertIs(ctx_sent.exception.sent, True)
        self.forge.refresh()
        comments = self.forge.get_issue(self.issue_ref)["comments"]
        self.assertEqual(len(comments), 1)
        self.assertEqual(comments[0]["body"], "lost-response")

        # 403 auth vs 403 secondary rate limit
        self.forge.inject_fault("update_issue", error="auth", message="403 resource not accessible")
        with self.assertRaises(ForgeAuthError) as ctx_auth:
            self.forge.update_issue(self.issue_ref, labels=["loop", "loop:进行中"])
        self.assertFalse(ctx_auth.exception.retryable)

        self.forge.inject_fault("update_issue", error="rate_limit", sent=False, message="403 secondary rate limit")
        with self.assertRaises(ForgeRateLimitError) as ctx_rl:
            self.forge.update_issue(self.issue_ref, labels=["loop", "loop:进行中"])
        self.assertTrue(ctx_rl.exception.retryable)
        self.assertIs(ctx_rl.exception.sent, False)

        # Subsequent call after one-shot faults succeeds cleanly
        updated = self.forge.update_issue(self.issue_ref, labels=["loop", "loop:进行中"])
        self.assertIn("loop:进行中", updated["labels"])

    def test_ci_full_gate_timeout_relaxed_to_75_minutes(self) -> None:
        ci_path = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"
        text = ci_path.read_text(encoding="utf-8")
        self.assertIn("if: github.event_name == 'push' || github.event_name == 'workflow_dispatch'", text)
        self.assertIn("timeout-minutes: 75", text)

    def test_r1_regressions_alias_consistency_legacy_archive_merged_order_and_host_unavailable_stop(self) -> None:
        from xxn_lite_loop.engine import UnitAttempt, default_baseline_branch
        base = default_baseline_branch(self.forge.get_issue(self.issue_ref))
        sha_old = "a" * 40
        sha_new = "b" * 40

        # R1 B1/B03: carried-over merge does NOT fabricate (0, 1) merge order for old attempt 3.1#1
        self.forge.add_comment(self.issue_ref, "comment before merge", author="alice")
        self.forge.set_pr(
            self.issue_ref, "3.1#1", repo="team/api", pr_id="team/api#61",
            head=sha_old, branch="loopwork/team+api-1-3.1", base_branch=base,
        )
        self.forge.carry_over_pr(self.issue_ref, "3.1#1", "3.1#2")
        self.forge.merge_pr(
            self.issue_ref, "3.1#2", repo="team/api", pr_id="team/api#61",
            expected_head=sha_old, expected_base_branch=base,
        )
        folded = fold_issue(self.forge.get_issue(self.issue_ref), "alice")
        from xxn_lite_loop.engine import UnitAttempt
        from xxn_lite_loop.loop import _recheck_action
        self.assertIsNone(_merged_pr_order(folded, "3.1", UnitAttempt(attempt=1, first_idx=0)))
        self.assertEqual(_merged_pr_order(folded, "3.1", UnitAttempt(attempt=2, first_idx=1)), (1, 1))
        # R2 B03: replaying stale merge action for 3.1#1 returns 已失效, while 3.1#2 returns 已存在
        st_old, _, _ = _recheck_action(self.forge, {"owner": "alice", "repos": ["team/api"]}, f"merge:{self.issue_ref}:3.1#1")
        st_new, _, info_new = _recheck_action(self.forge, {"owner": "alice", "repos": ["team/api"]}, f"merge:{self.issue_ref}:3.1#2")
        self.assertEqual(st_old, "已失效")
        self.assertEqual(st_new, "已存在")
        self.assertEqual(info_new, {"merged": True, "unit_attempt": "3.1#2"})

        # R1 B2/B01: set_pr updating base/head on current alias syncs & blocks merge through old alias
        self.forge.set_pr(
            self.issue_ref, "3.2#1", repo="team/api", pr_id="team/api#62",
            head=sha_old, branch="loopwork/team+api-1-3.2", base_branch=base,
        )
        self.forge.carry_over_pr(self.issue_ref, "3.2#1", "3.2#2")
        self.forge.set_pr(
            self.issue_ref, "3.2#2", repo="team/api", pr_id="team/api#62",
            head=sha_new, branch="loopwork/team+api-1-3.2", base_branch="main",
        )
        res_bad_base = self.forge.merge_pr(
            self.issue_ref, "3.2#1", repo="team/api", pr_id="team/api#62",
            expected_head=sha_old, expected_base_branch=base,
        )
        self.assertEqual(res_bad_base.status, "base_mismatch")
        self.assertFalse(res_bad_base.merged)

        # R1 B02: legacy diverged archive (3.3#1 open, 3.3#2 merged) refuses close_pr on 3.3#1
        raw_issue = self.forge.get_issue(self.issue_ref)
        raw_issue["prs"]["3.3#1"] = {"repo": "team/api", "pr": "team/api#63", "head": sha_old, "state": "open", "merged": False}
        raw_issue["prs"]["3.3#2"] = {"repo": "team/api", "pr": "team/api#63", "head": sha_old, "state": "merged", "merged": True}
        raw_issue["merged_prs"]["3.3#2"] = {"pr": "team/api#63", "repo": "team/api", "after_comment_id": 1}
        self.forge.save()
        res_legacy_close = self.forge.close_pr(self.issue_ref, "3.3#1", reason="redo")
        self.assertFalse(res_legacy_close.closed)
        self.assertEqual(res_legacy_close.status, "already_merged")
        self.assertEqual(self.forge.get_issue(self.issue_ref)["prs"]["3.3#2"]["state"], "merged")

        # R1 B05: host unavailable (sessions=None and host_unavailable=True) never writes stopped via CLI loop stop
        for mode in ("sessions_none", "host_unavailable"):
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as sub_tmp:
                    sub_path = Path(sub_tmp)
                    loop_home = sub_path / "loop-home"
                    sched_dir = loop_home / "roles" / "调度"
                    work_dir = loop_home / "work" / "team+api-1" / "1#1" / "team+api"
                    sched_dir.mkdir(parents=True)
                    work_dir.mkdir(parents=True)
                    cfg_path = sub_path / "config.json"
                    cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["team/api"]}), encoding="utf-8")
                    st_path = sub_path / "forge.json"
                    f = FakeForge(st_path, default_author="alice")
                    iss = f.create_issue("team/api", "stop-unavail", "body", "alice", ["loop"])
                    iss_ref = iss["ref"]
                    env = {
                        **os.environ,
                        "XXN_LOOP_HOME": str(loop_home),
                        "PYTHONUTF8": "1",
                        "PYTHONIOENCODING": "utf-8",
                        "PYTHONDONTWRITEBYTECODE": "1",
                    }
                    # Seed a minimal brief + receipt so `loop next` emits a `stop` action
                    brief_rec = {
                        "v": 1, "kind": "brief", "key": "brief:1#1", "by": "调度", "stage": "1",
                        "attempt": 1, "refs": [], "title": "t", "session": "阶段",
                        "workdir": str(work_dir), "done_when": "done", "at": "2026-12-06T00:00:00+08:00",
                    }
                    receipt_rec = {
                        "v": 1, "kind": "receipt", "key": "receipt:1#1", "by": "阶段", "stage": "1",
                        "attempt": 1, "refs": ["brief:1#1"], "status": "卡住", "reason": "缺信息",
                        "at": "2026-12-06T00:00:01+08:00",
                    }
                    f.add_comment(iss_ref, render_record_comment("stop-unavail", brief_rec, "brief"), author="alice")
                    f.add_comment(iss_ref, render_record_comment("stop-unavail", receipt_rec, "receipt"), author="alice")
                    f.register_session(f"{iss_ref}:brief:1#1")
                    if mode == "sessions_none":
                        f.data["sessions"] = None
                    else:
                        f.data["host_unavailable"] = True
                    f.save()

                    proc = subprocess.run(
                        [
                            sys.executable, "-m", "xxn_lite_loop",
                            "--store", str(st_path), "--config", str(cfg_path),
                            "stop", "--action", f"stop:{iss_ref}:1#1",
                        ],
                        cwd=str(sched_dir),
                        env=env,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    payload = json.loads(proc.stdout)
                    self.assertFalse(payload["stopped"])
                    self.assertTrue(payload["stop_fail"])
                    f.refresh()
                    if mode == "sessions_none":
                        self.assertIsNone(f.data["sessions"])
                    else:
                        self.assertTrue(f.data["host_unavailable"])
                    self.assertFalse(f.query_sessions().trusted)
                    comment_bodies = [c["body"] for c in f.get_issue(iss_ref)["comments"]]
                    self.assertFalse(any('"kind":"stopped"' in b for b in comment_bodies))


if __name__ == "__main__":
    unittest.main()
