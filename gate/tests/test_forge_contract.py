"""Forge contract tests: shared ForgeContractMixin on FakeForge + FakeForge-specific regressions."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from xxn_lite_loop.engine import UnitAttempt, _merged_pr_order, default_baseline_branch, fold_issue
from xxn_lite_loop.forge import (
    AMBIGUOUS_PR_ERROR,
    ClosePrResult,
    ForgeAuthError,
    ForgeAuthorMismatchError,
    ForgeConflictError,
    ForgeError,
    ForgeNetworkError,
    ForgeNotFoundError,
    ForgeRateLimitError,
    HostSessionSnapshot,
    HostSessionStore,
    UnavailableHostSessionStore,
    extract_pr_repo,
)
from xxn_lite_loop.action_recheck import _recheck_action
from xxn_lite_loop.schema import pr_token, render_record_comment
from xxn_lite_loop.store import FakeForge

if __package__:
    from .forge_contract_mixin import (
        ForgeContractAdapter,
        ForgeContractMixin,
        ForgeMergeContractMixin,
        ForgeNonMergeContractMixin,
    )
else:
    _TESTS_DIR = str(Path(__file__).resolve().parent)
    if _TESTS_DIR not in sys.path:
        sys.path.insert(0, _TESTS_DIR)
    from forge_contract_mixin import (
        ForgeContractAdapter,
        ForgeContractMixin,
        ForgeMergeContractMixin,
        ForgeNonMergeContractMixin,
    )

__all__ = [
    "ForgeContractAdapter",
    "ForgeNonMergeContractMixin",
    "ForgeMergeContractMixin",
    "ForgeContractMixin",
    "TestFakeForgeContract",
    "TestForgeContract",
]


class TestIncrementalIssues(unittest.TestCase):
    def test_wire_filters_and_legacy_request(self):
        from gate.tests.test_forge_github import _http_bytes
        from xxn_lite_loop.forge_github import GitHubForge
        from xxn_lite_loop.forge_gitlab import GitLabForge

        for adapter, opened, since in ((GitHubForge, "open", "since"), (GitLabForge, "opened", "updated_after")):
            queries = []

            def runner(cmd, **kwargs):
                queries.append(parse_qs(urlsplit(cmd[-1]).query))
                return subprocess.CompletedProcess(cmd, 0, _http_bytes(200, "OK", []), b"")

            forge = adapter(owner="alice", pinned_token="mock", runner=runner)
            args = (["team/api"], "alice")
            forge.list_loop_issues(*args)
            forge.list_loop_issues_by_state(*args, state="open")
            forge.list_loop_issues_by_state(*args, state="closed", updated_since="2026-01-01T08:00:00.2+08:00")
            self.assertEqual([q["state"][0] for q in queries], ["all", opened, "closed"])
            self.assertNotIn(since, queries[0])
            self.assertNotIn(since, queries[1])
            self.assertEqual(queries[2][since], ["2026-01-01T00:00:00Z"])

    def test_fake_inclusive_utc_and_backdated_comment(self):
        with tempfile.TemporaryDirectory() as td:
            forge = FakeForge(Path(td) / "fake.json", default_author="alice")
            repo = "team/api"
            issues = [forge.create_issue(repo, str(i), "", "alice", labels=["loop"]) for i in range(5)]
            for issue, ts in zip(issues, ("2026-01-01T00:00:00Z", "2025-12-31T23:59:59Z", None, "invalid")):
                forge.update_issue(issue["ref"], state="closed")
                forge.get_issue(issue["ref"])["updated_at"] = ts
            forge.add_comment(issues[0]["ref"], "old", created_at="2026-01-01T07:59:59+08:00")
            self.assertEqual(forge.get_issue(issues[0]["ref"])["updated_at"], "2026-01-01T00:00:00Z")
            listed = forge.list_loop_issues_by_state(
                [repo], "alice", state="closed", updated_since="2026-01-01T08:00:00+08:00", include_comments=False,
            )
            self.assertEqual([i["title"] for i in listed], ["0", "2", "3"])
            self.assertEqual(listed[0]["comments"], [])
            self.assertEqual([i["title"] for i in forge.list_loop_issues_by_state([repo], "alice", state="open")], ["4"])


class TestFakeForgeContract(ForgeContractMixin, unittest.TestCase):
    """Run the full backend-agnostic ForgeContractMixin against FakeForge."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._fake_forge: FakeForge | None = None

    def make_forge(self) -> FakeForge:
        self._fake_forge = FakeForge(
            Path(self._tmp.name) / "forge.json",
            default_author=self.default_owner(),
        )
        return self._fake_forge

    def expected_self_hydrated_prs(self) -> bool:
        return True

    def seed_pr(
        self,
        issue_ref: str,
        ua_key: str,
        *,
        repo: str,
        number: int,
        head: str,
        head_branch: str,
        base_branch: str,
        state: str = "open",
        conflict: bool = False,
        draft: bool = False,
        auto_merge: bool = False,
        queued: bool = False,
        is_fork: bool = False,
        required_ci: dict[str, str | None] | None = None,
        merge_base_override: str | None = None,
        merge_rejected_queue: bool = False,
        merge_queued: bool = False,
        merge_unknown_outcome: str | None = None,
    ) -> str:
        assert self._fake_forge is not None
        pr_id = self.format_pr_id(repo, number)
        self._fake_forge.set_pr(
            issue_ref,
            ua_key,
            repo=repo,
            pr_id=pr_id,
            head=head,
            branch=head_branch,
            base_branch=base_branch,
            state=state,
            conflict=conflict,
            draft=draft,
            auto_merge=auto_merge,
            queued=queued,
            is_fork=is_fork,
            required_ci=required_ci,
            merge_base_override=merge_base_override,
            merge_rejected_queue=merge_rejected_queue,
            merge_queued=merge_queued,
            merge_unknown_outcome=merge_unknown_outcome,
        )
        return pr_id

    def seed_extra_pr(
        self,
        repo: str,
        *,
        number: int,
        head: str,
        head_branch: str,
        base_branch: str,
        state: str = "open",
        is_fork: bool = False,
    ) -> str:
        assert self._fake_forge is not None
        pr_id = self.format_pr_id(repo, number)
        self._fake_forge.add_repo_pr(
            repo,
            pr_id=pr_id,
            head=head,
            head_branch=head_branch,
            base_branch=base_branch,
            state=state,
            is_fork=is_fork,
        )
        return pr_id

    def seed_comment_out_of_order(self, issue_ref: str) -> None:
        assert self._fake_forge is not None
        issue = self._fake_forge._get_issue_raw(issue_ref)
        issue["comments"].reverse()
        self._fake_forge.save()


class TestForgeContract(unittest.TestCase):
    """FakeForge-specific tests: HostSessionStore, error hierarchy, fault injection, and R1 regressions."""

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

    def test_host_session_store_conformance_and_unavailable_store(self) -> None:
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

        # Fail-closed UnavailableHostSessionStore for real forge backends
        unavail = UnavailableHostSessionStore("no local tmux registry")
        self.assertIsInstance(unavail, HostSessionStore)
        self.assertIsNone(unavail.refresh())
        snap_u = unavail.query_sessions()
        self.assertEqual(snap_u, HostSessionSnapshot(trusted=False, sessions={}, error="no local tmux registry"))
        self.assertIsNone(unavail.get_session(f"{self.issue_ref}:brief:1#1"))
        self.assertFalse(unavail.is_session_running_on_host(f"{self.issue_ref}:brief:1#1"))
        self.assertFalse(unavail.terminate_session(f"{self.issue_ref}:brief:1#1"))

    def test_error_hierarchy_and_network_sent_classification(self) -> None:
        nf = ForgeNotFoundError("issue missing")
        self.assertIsInstance(nf, ForgeError)
        self.assertIsInstance(nf, KeyError)
        self.assertEqual(str(nf), "issue missing")
        self.assertEqual(nf.code, "not_found")
        self.assertFalse(nf.retryable)

        auth = ForgeAuthError("403 forbidden")
        rl = ForgeRateLimitError("403 secondary rate limit", sent=False)
        conflict = ForgeConflictError("409 head mismatch")
        self.assertEqual(auth.code, "auth_error")
        self.assertFalse(auth.retryable)
        self.assertEqual(rl.code, "rate_limit")
        self.assertTrue(rl.retryable)
        self.assertIs(rl.sent, False)
        self.assertEqual(conflict.code, "conflict")
        self.assertFalse(conflict.retryable)

        am = ForgeAuthorMismatchError(
            "landed under wrong user",
            landed_comment_id=42,
            expected_author="alice",
            actual_author="bot",
        )
        self.assertIsInstance(am, ForgeAuthError)
        self.assertIsInstance(am, ForgeError)
        self.assertEqual(am.code, "author_mismatch")
        self.assertFalse(am.retryable)
        self.assertEqual(am.landed_comment_id, 42)
        self.assertEqual(am.expected_author, "alice")
        self.assertEqual(am.actual_author, "bot")
        with self.assertRaises(TypeError):
            ForgeAuthorMismatchError("bad id", landed_comment_id=True)  # type: ignore[arg-type]

        net_unsent = ForgeNetworkError("dns failure", sent=False)
        net_sent = ForgeNetworkError("read timeout", sent=True)
        net_unknown = ForgeNetworkError("connection reset")
        self.assertEqual(net_unsent.code, "network_error")
        self.assertTrue(net_unsent.retryable)
        self.assertIs(net_unsent.sent, False)
        self.assertIs(net_sent.sent, True)
        self.assertIsNone(net_unknown.sent)

    def test_legacy_add_comment_and_default_author_fallback(self) -> None:
        c1 = self.forge.add_comment(self.issue_ref, "bob", "plain comment")
        c2 = self.forge.add_comment(self.issue_ref, "default author comment")
        self.assertEqual(c1["author"], "bob")
        self.assertEqual(c1["body"], "plain comment")
        self.assertEqual(c2["author"], "alice")
        self.assertEqual(c2["body"], "default author comment")
        with self.assertRaises(TypeError):
            self.forge.add_comment(self.issue_ref, "bob", "body", author="alice")

    def test_pr_token_reused_branch_history_and_unconditional_fork_lookup(self) -> None:
        self.assertEqual(extract_pr_repo("team/api#10"), "team/api")
        self.assertEqual(extract_pr_repo("group/sub/proj!42"), "group/sub/proj")
        self.assertEqual(extract_pr_repo("PR #10"), "")
        self.assertNotEqual(pr_token("team/api#10"), pr_token("team/web#10"))

        # Reused branch with closed + merged PRs stays ambiguous without pr_id, disambiguated with pr_id
        self.forge.set_pr(
            self.issue_ref, "3.1#1", repo="team/web", pr_id="team/web#10",
            head="a" * 40, branch="loopwork/team+api-1-3.1", base_branch="loop/team+api-1",
        )
        self.forge.add_repo_pr(
            "team/web", pr_id="team/web#11", head="c" * 40,
            head_branch="loopwork/team+api-1-3.1", base_branch="loop/team+api-1", state="open",
        )
        self.forge.close_pr(self.issue_ref, "3.1#1", repo="team/web", pr_id="team/web#10", reason="superseded")
        self.forge.mark_pr_merged(self.issue_ref, "3.1#2", repo="team/web", pr_id="team/web#11", head="c" * 40)

        unbound_hist = self.forge.get_pr(
            self.issue_ref, "3.1#2", repo="team/web",
            branch="loopwork/team+api-1-3.1", base_branch="loop/team+api-1",
        )
        self.assertIsNotNone(unbound_hist)
        assert unbound_hist is not None
        self.assertEqual(unbound_hist["error"], AMBIGUOUS_PR_ERROR)

        bound = self.forge.get_pr(
            self.issue_ref, "3.1#2", repo="team/web",
            branch="loopwork/team+api-1-3.1", base_branch="loop/team+api-1", pr_id="team/web#11",
        )
        self.assertIsNotNone(bound)
        assert bound is not None
        self.assertEqual(bound["pr"], "team/web#11")
        self.assertEqual(bound["state"], "merged")
        self.assertTrue(bound["merged"])

        # Unconditional ua_key lookup and carry_over_pr hide fork PRs
        self.forge.set_pr(
            self.issue_ref, "3.8#1", repo="team/api", pr_id="team/api#88",
            head="9" * 40, branch="loopwork/team+api-1-fork", base_branch="loop/team+api-1", is_fork=True,
        )
        self.assertIsNone(self.forge.get_pr(self.issue_ref, "3.8#1"))
        self.assertIsNone(self.forge.carry_over_pr(self.issue_ref, "3.8#1", "3.8#2"))

    def test_merge_pr_base_drift_preview_queue_state_and_unknown_outcome_reread(self) -> None:
        base = "loop/team+api-1"
        sha = "1" * 40
        self.forge.set_pr(
            self.issue_ref, "3.1#1", repo="team/api", pr_id="team/api#21",
            head=sha, branch="loopwork/team+api-1-3.1", base_branch=base, required_ci={"ci": "pass"},
        )
        # Same-repo different PR number returns pr_mismatch against bound ua_entry
        res_pr = self.forge.merge_pr(
            self.issue_ref, "3.1#1", repo="team/api", pr_id="team/api#99",
            expected_head=sha, expected_base_branch=base,
        )
        self.assertEqual(res_pr.status, "pr_mismatch")

        # get_pr still sees current base_branch before merge_pr catches merge_base_override drift
        self.forge.set_pr(
            self.issue_ref, "3.1#1", repo="team/api", pr_id="team/api#21",
            head=sha, branch="loopwork/team+api-1-3.1", base_branch=base, merge_base_override="main",
        )
        for lookup_kwargs in (
            {"repo": "team/api", "pr_id": "team/api#21", "base_branch": base},
            {"repo": "team/api", "branch": "loopwork/team+api-1-3.1", "base_branch": base},
        ):
            found_drift = self.forge.get_pr(self.issue_ref, "3.1#1", **lookup_kwargs)
            self.assertIsNotNone(found_drift)
            assert found_drift is not None
            self.assertEqual(found_drift["base_branch"], base)
        self.assertIsNone(self.forge.get_pr(self.issue_ref, "3.1#1", repo="team/api", pr_id="team/api#21", base_branch="main"))
        self.assertIsNone(self.forge.get_pr(self.issue_ref, "3.1#1", repo="team/api", branch="loopwork/team+api-1-3.1", base_branch="main"))
        res_drift = self.forge.merge_pr(
            self.issue_ref, "3.1#1", repo="team/api", pr_id="team/api#21",
            expected_head=sha, expected_base_branch=base,
        )
        self.assertEqual(res_drift.status, "base_mismatch")

        # rejected_auto_merge_or_queue vs queued_or_deferred side effects on PR entry
        self.forge.set_pr(
            self.issue_ref, "3.1#1", repo="team/api", pr_id="team/api#21",
            head=sha, base_branch=base, merge_rejected_queue=True,
        )
        res_rej = self.forge.merge_pr(
            self.issue_ref, "3.1#1", repo="team/api", pr_id="team/api#21",
            expected_head=sha, expected_base_branch=base,
        )
        self.assertEqual(res_rej.status, "rejected_auto_merge_or_queue")
        pr_after_rej = self.forge.get_pr(self.issue_ref, "3.1#1")
        assert pr_after_rej is not None
        self.assertEqual(pr_after_rej["state"], "open")
        self.assertFalse(pr_after_rej["queued"])

        self.forge.set_pr(
            self.issue_ref, "3.1#1", repo="team/api", pr_id="team/api#21",
            head=sha, base_branch=base, merge_queued=True,
        )
        res_q = self.forge.merge_pr(
            self.issue_ref, "3.1#1", repo="team/api", pr_id="team/api#21",
            expected_head=sha, expected_base_branch=base,
        )
        self.assertEqual(res_q.status, "queued_or_deferred")
        pr_after_q = self.forge.get_pr(self.issue_ref, "3.1#1")
        assert pr_after_q is not None
        self.assertTrue(pr_after_q["queued"])
        self.assertFalse(pr_after_q["merged"])

        # unknown_outcome: re-read distinguishes merged / closed / queued
        for idx, (outcome, expected_state, expected_merged, expected_queued) in enumerate(
            (("merged", "merged", True, False), ("closed", "closed", False, False), ("queued", "open", False, True)),
            start=1,
        ):
            ua_key = f"3.2#{idx}"
            pr_id = f"team/api#{30 + idx}"
            self.forge.set_pr(
                self.issue_ref, ua_key, repo="team/api", pr_id=pr_id, head=sha,
                base_branch="" if outcome == "merged" else base, merge_unknown_outcome=outcome,
            )
            res_u = self.forge.merge_pr(
                self.issue_ref, ua_key, repo="team/api", pr_id=pr_id,
                expected_head=sha, expected_base_branch=base,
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

    def test_close_pr_alias_sync_and_pr_level_faults(self) -> None:
        base = "loop/team+api-1"
        sha = "d" * 40
        # Carry over 3.1#1 -> 3.1#2, merge via 3.1#2, verify 3.1#1 syncs to merged and cannot be closed
        self.forge.set_pr(
            self.issue_ref, "3.1#1", repo="team/api", pr_id="team/api#51",
            head=sha, branch="loopwork/team+api-1-3.1", base_branch=base,
        )
        self.assertIsNotNone(self.forge.carry_over_pr(self.issue_ref, "3.1#1", "3.1#2"))
        single = self.forge.get_pr(
            self.issue_ref, "3.1#2", repo="team/api",
            branch="loopwork/team+api-1-3.1", base_branch=base,
        )
        self.assertIsNotNone(single)
        assert single is not None
        self.assertNotIn("error", single)
        self.assertEqual(single["pr"], "team/api#51")

        self.forge.merge_pr(
            self.issue_ref, "3.1#2", repo="team/api", pr_id="team/api#51",
            expected_head=sha, expected_base_branch=base,
        )
        alias_old = self.forge.get_pr(self.issue_ref, "3.1#1")
        assert alias_old is not None
        self.assertEqual(alias_old["state"], "merged")
        self.assertTrue(alias_old["merged"])

        res_merged = self.forge.close_pr(self.issue_ref, "3.1#1", repo="team/api", pr_id="team/api#51", reason="redo")
        self.assertIsInstance(res_merged, ClosePrResult)
        self.assertFalse(res_merged.closed)
        self.assertEqual(res_merged.status, "already_merged")
        self.assertTrue(self.forge.is_pr_merged(self.issue_ref, "3.1#1"))

        # Closing an open carried-over PR closes all aliases and is idempotent
        self.forge.set_pr(
            self.issue_ref, "3.2#1", repo="team/api", pr_id="team/api#52",
            head="e" * 40, branch="loopwork/team+api-1-3.2", base_branch=base,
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

        # PR-level lookup_fail & close_fail raise ForgeNetworkError
        self.forge.set_pr(self.issue_ref, "3.4#1", repo="team/api", pr_id="team/api#54", head="f" * 40, lookup_fail=True)
        with self.assertRaises(ForgeNetworkError):
            self.forge.get_pr(self.issue_ref, "3.4#1")

        self.forge.set_pr(self.issue_ref, "3.5#1", repo="team/api", pr_id="team/api#55", head="f" * 40, close_fail=True)
        with self.assertRaises(ForgeNetworkError):
            self.forge.close_pr(self.issue_ref, "3.5#1")

    def test_declarative_fault_injection_for_b3_and_403_auth_vs_rate_limit(self) -> None:
        # sent=False leaves zero comments persisted
        self.forge.inject_fault(
            "add_comment", error="network", sent=False, persist_before_raise=False, match_key="unsent-marker",
        )
        with self.assertRaises(ForgeNetworkError) as ctx_unsent:
            self.forge.add_comment(self.issue_ref, "unsent-marker", author="alice")
        self.assertIs(ctx_unsent.exception.sent, False)
        self.assertEqual(len(self.forge.get_issue(self.issue_ref)["comments"]), 0)

        # sent=True with persist_before_raise=True persists comment then raises timeout
        self.forge.inject_fault(
            "add_comment", error="network", sent=True, persist_before_raise=True, match_key="lost-response",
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

        # create_pr fault injection with persist_before_raise=True simulates sent=True lost response
        self.forge.inject_fault(
            "create_pr",
            error="network",
            sent=True,
            persist_before_raise=True,
            match_key="loopwork/team+api-1-3.1-r1",
        )
        with self.assertRaises(ForgeNetworkError) as ctx_pr_sent:
            self.forge.create_pr(
                "team/api",
                head_branch="loopwork/team+api-1-3.1-r1",
                base_branch="loop/team+api-1-main",
                title="Lost response PR",
                body=f"Loop: {self.issue_ref}",
            )
        self.assertIs(ctx_pr_sent.exception.sent, True)
        self.forge.refresh()
        persisted = self.forge.find_prs(
            "team/api",
            head_branch="loopwork/team+api-1-3.1-r1",
            base_branch="loop/team+api-1-main",
            state="open",
        )
        self.assertEqual(len(persisted), 1)
        self.assertEqual(persisted[0]["body"], f"Loop: {self.issue_ref}")

    def test_r1_regressions_alias_consistency_legacy_archive_merged_order_and_ledger_only_stop(self) -> None:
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

        # Missing host data still allows loop stop to revoke ledger write access.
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
                    intake_rec = {
                        "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                        "owner": "alice", "source": "用户", "repos": ["team/api"],
                        "brought": {"需求说明": "body", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                        "at": "2026-12-06T00:00:00+08:00",
                    }
                    from xxn_lite_loop.write_log import JsonlWriteLogStore
                    wl_sub = JsonlWriteLogStore(path=loop_home / "write-log.jsonl")
                    for seeded_rec, seeded_label in (
                        (intake_rec, "intake"),
                        (brief_rec, "brief"),
                        (receipt_rec, "receipt"),
                    ):
                        c_sub = f.add_comment(
                            iss_ref,
                            render_record_comment("stop-unavail", seeded_rec, seeded_label),
                            author="alice",
                        )
                        wl_sub.append(iss_ref, c_sub, seeded_rec)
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
                    self.assertTrue(payload["stopped"])
                    f.refresh()
                    if mode == "sessions_none":
                        self.assertIsNone(f.data["sessions"])
                    else:
                        self.assertTrue(f.data["host_unavailable"])
                    self.assertFalse(f.query_sessions().trusted)
                    comment_bodies = [c["body"] for c in f.get_issue(iss_ref)["comments"]]
                    self.assertTrue(any('"kind":"stopped"' in b and "宿主状态未查" in b for b in comment_bodies))

    def test_fork_binding_guards_for_merge_carry_over_and_issue_snapshot(self) -> None:
        base = "loop/team+api-1"
        sha = "a" * 40
        # B1: attempt bound to fork #20 + normal PR #21 in same repo -> pr_mismatch & zero mutation
        self.forge.set_pr(
            self.issue_ref, "3.1#1", repo="team/api", pr_id="team/api#20",
            head=sha, branch="loopwork/team+api-1-3.1", base_branch=base, is_fork=True,
        )
        self.forge.add_repo_pr(
            "team/api", pr_id="team/api#21", head=sha,
            head_branch="loopwork/team+api-1-3.1", base_branch=base, state="open",
        )
        res_other = self.forge.merge_pr(
            self.issue_ref, "3.1#1", repo="team/api", pr_id="team/api#21",
            expected_head=sha, expected_base_branch=base,
        )
        self.assertEqual(res_other.status, "pr_mismatch")
        self.assertFalse(res_other.merged)
        res_fork = self.forge.merge_pr(
            self.issue_ref, "3.1#1", repo="team/api", pr_id="team/api#20",
            expected_head=sha, expected_base_branch=base,
        )
        self.assertEqual(res_fork.status, "not_found")
        self.assertFalse(res_fork.merged)
        self.forge.refresh()
        self.assertEqual(self.forge.data["repos"]["team/api"]["issues"]["1"]["merged_prs"], {})
        self.assertEqual(self.forge.data["repos"]["team/api"]["issues"]["1"]["prs"]["3.1#1"]["state"], "open")
        self.assertEqual(self.forge.find_prs("team/api", pr_id="team/api#21")[0]["state"], "open")

        # B2: issue snapshots hide fork PRs and carry_over_pr refuses fork target binding
        self.assertNotIn("3.1#1", self.forge.get_issue(self.issue_ref)["prs"])
        listed = self.forge.list_loop_issues(["team/api"], "alice")
        self.assertEqual(len(listed), 1)
        self.assertNotIn("3.1#1", listed[0]["prs"])
        self.forge.set_pr(
            self.issue_ref, "3.2#1", repo="team/api", pr_id="team/api#22",
            head=sha, branch="loopwork/team+api-1-3.2", base_branch=base, state="open",
        )
        self.forge.set_pr(
            self.issue_ref, "3.2#2", repo="team/api", pr_id="team/api#23",
            head=sha, branch="loopwork/team+api-1-3.2", base_branch=base, is_fork=True,
        )
        self.assertIsNone(self.forge.carry_over_pr(self.issue_ref, "3.2#1", "3.2#2"))

    def test_carry_over_pr_backfills_and_syncs_non_fork_aliases(self) -> None:
        base = "loop/team+api-1"
        sha = "c" * 40
        branch_r1 = "loopwork/team+api-1-3.1-r1"

        # Seed open PR with empty head_branch & empty repo (plus missing merged key) on 3.1#1,
        # another non-fork ua_key alias (3.1#0), a repo extra_prs alias, and a same-id fork distractor.
        self.forge.set_pr(
            self.issue_ref, "3.1#1", repo="team/api", pr_id="team/api#71",
            head=sha, base_branch=base, required_ci={"ci": "pass"},
        )
        self.forge.add_repo_pr(
            "team/api", pr_id="team/api#71", head=sha,
            head_branch="", base_branch=base, state="open",
        )
        self.forge.add_repo_pr(
            "team/api", pr_id="team/api#71", head=sha,
            head_branch="", base_branch=base, state="open", is_fork=True,
        )
        raw_issue = self.forge._get_issue_raw(self.issue_ref)
        raw_issue["prs"]["3.1#1"]["repo"] = ""
        raw_issue["prs"]["3.1#1"].pop("merged", None)
        raw_issue["prs"]["3.1#0"] = {
            "repo": "",
            "pr": "team/api#71",
            "head": sha,
            "head_branch": "",
            "base_branch": base,
            "state": "open",
            "merged": False,
        }
        extra_prs = self.forge.data["repos"]["team/api"]["extra_prs"]
        extra_prs[0]["repo"] = ""
        extra_prs[1]["repo"] = ""
        self.forge.save()

        carried = self.forge.carry_over_pr(
            self.issue_ref, "3.1#1", "3.1#2", repo="team/api", branch=branch_r1,
        )
        self.assertIsNotNone(carried)
        assert carried is not None

        def _assert_synced() -> None:
            old_pr = self.forge.get_pr(self.issue_ref, "3.1#1")
            new_pr = self.forge.get_pr(self.issue_ref, "3.1#2")
            alias_pr = self.forge.get_pr(self.issue_ref, "3.1#0")
            self.assertIsNotNone(old_pr)
            self.assertIsNotNone(new_pr)
            self.assertIsNotNone(alias_pr)
            assert old_pr is not None and new_pr is not None and alias_pr is not None
            self.assertEqual(old_pr, new_pr)
            self.assertEqual(carried, new_pr)
            self.assertEqual(old_pr["head_branch"], branch_r1)
            self.assertEqual(new_pr["head_branch"], branch_r1)
            self.assertEqual(old_pr["repo"], "team/api")
            self.assertEqual(new_pr["repo"], "team/api")
            self.assertIs(old_pr["merged"], False)
            self.assertIs(new_pr["merged"], False)
            self.assertEqual(alias_pr["head_branch"], branch_r1)
            self.assertEqual(alias_pr["repo"], "team/api")

            reloaded_extra = self.forge.data["repos"]["team/api"]["extra_prs"]
            non_fork_extra = next(e for e in reloaded_extra if not e.get("is_fork"))
            fork_extra = next(e for e in reloaded_extra if e.get("is_fork") is True)
            self.assertEqual(non_fork_extra["head_branch"], branch_r1)
            self.assertEqual(non_fork_extra["repo"], "team/api")
            self.assertEqual(fork_extra["head_branch"], "")
            self.assertEqual(fork_extra["repo"], "")

        _assert_synced()
        self.forge.refresh()
        _assert_synced()

        # Non-empty repo / head_branch must never be overwritten on carry_over_pr
        self.forge.set_pr(
            self.issue_ref, "3.2#1", repo="team/web", pr_id="team/web#72",
            head=sha, branch="loopwork/existing", base_branch=base,
        )
        carried_keep = self.forge.carry_over_pr(
            self.issue_ref, "3.2#1", "3.2#2", repo="team/other", branch="loopwork/override",
        )
        self.assertIsNotNone(carried_keep)
        assert carried_keep is not None
        self.forge.refresh()
        old_keep = self.forge.get_pr(self.issue_ref, "3.2#1")
        new_keep = self.forge.get_pr(self.issue_ref, "3.2#2")
        self.assertEqual(old_keep, new_keep)
        self.assertEqual(carried_keep, new_keep)
        assert new_keep is not None
        self.assertEqual(new_keep["repo"], "team/web")
        self.assertEqual(new_keep["head_branch"], "loopwork/existing")
        self.assertIs(new_keep["merged"], False)

    def test_carry_over_pr_does_not_stamp_other_branch_onto_empty_alias(self) -> None:
        base = "loop/team+api-1"
        sha1 = "d" * 40
        sha2 = "e" * 40
        current_branch = "loopwork/team+api-1-3.1-r1"

        # #71 is bound to 3.1#1 on another branch and also has an empty-branch repo alias;
        # #72 is the only PR on current_branch.
        self.forge.set_pr(
            self.issue_ref, "3.1#1", repo="team/api", pr_id="team/api#71",
            head=sha1, branch="loopwork/other", base_branch=base,
        )
        self.forge.add_repo_pr(
            "team/api", pr_id="team/api#71", head=sha1,
            head_branch="", base_branch=base, state="open",
        )
        self.forge.add_repo_pr(
            "team/api", pr_id="team/api#72", head=sha2,
            head_branch=current_branch, base_branch=base, state="open",
        )

        carried = self.forge.carry_over_pr(
            self.issue_ref, "3.1#1", "3.1#2", repo="team/api", branch=current_branch,
        )
        self.assertIsNotNone(carried)
        self.forge.refresh()

        # #72 must remain the unique PR on current_branch (no AMBIGUOUS_PR_ERROR from #71)
        by_branch = self.forge.get_pr(self.issue_ref, "3.1#2", repo="team/api", branch=current_branch)
        self.assertIsNotNone(by_branch)
        assert by_branch is not None
        self.assertNotIn("error", by_branch)
        self.assertEqual(by_branch["pr"], "team/api#72")
        found = self.forge.find_prs("team/api", head_branch=current_branch)
        self.assertEqual([p["pr"] for p in found], ["team/api#72"])
        self.assertEqual(self.forge.get_pr(self.issue_ref, "3.1#1"), self.forge.get_pr(self.issue_ref, "3.1#2"))

        # Reverse direction: prev has empty head_branch while another non-fork alias already knows the branch
        self.forge.set_pr(
            self.issue_ref, "3.3#1", repo="team/api", pr_id="team/api#73",
            head=sha1, branch="", base_branch=base,
        )
        self.forge.add_repo_pr(
            "team/api", pr_id="team/api#73", head=sha1,
            head_branch="loopwork/known", base_branch=base, state="open",
        )
        self.forge.carry_over_pr(self.issue_ref, "3.3#1", "3.3#2", repo="team/api", branch=current_branch)
        self.forge.refresh()
        self.assertEqual([p["pr"] for p in self.forge.find_prs("team/api", head_branch=current_branch)], ["team/api#72"])
        self.assertEqual(self.forge.get_pr(self.issue_ref, "3.3#1"), self.forge.get_pr(self.issue_ref, "3.3#2"))


if __name__ == "__main__":
    unittest.main()
