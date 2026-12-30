"""Backend-agnostic shared Forge contract test mixins (PR 1B).

Reusable across FakeForge (PR 1B), GitHubForge / GitLabForge non-merge adapters (Phase 2),
and Phase 3 real merge adapters without depending on any backend-private storage layout.
"""

from __future__ import annotations

import unittest
from typing import TYPE_CHECKING, Any, Sequence, get_args

from xxn_lite_loop.forge import (
    AMBIGUOUS_PR_ERROR,
    CI_PENDING_REASON,
    ClosePrResult,
    Forge,
    ForgeConflictError,
    ForgeNotFoundError,
    MergeResult,
    MergeStatus,
    extract_pr_repo,
)
from xxn_lite_loop.schema import parse_comment_record, render_record_comment

if TYPE_CHECKING:
    _TestCaseBase = unittest.TestCase
else:
    _TestCaseBase = object


class ForgeContractAdapter(_TestCaseBase):
    """Hook protocol implemented by each concrete Forge backend test class."""

    def make_forge(self) -> Forge:
        raise NotImplementedError

    def expected_self_hydrated_prs(self) -> bool:
        """Expected `forge.self_hydrated_prs` value (True for FakeForge, False for real adapters)."""
        raise NotImplementedError

    def default_owner(self) -> str:
        return "alice"

    def default_repo(self) -> str:
        return "team/api"

    def secondary_repo(self) -> str:
        return "team/web"

    def format_pr_id(self, repo: str, number: int) -> str:
        return f"{repo}#{number}"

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
        raise NotImplementedError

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
        raise NotImplementedError

    def seed_comment_out_of_order(self, issue_ref: str) -> None:
        """Scramble raw comment storage order so `get_issue` ascending sort is actually exercised."""
        raise NotImplementedError

    def _forge(self) -> Forge:
        forge = getattr(self, "_contract_forge", None)
        if forge is None:
            forge = self.make_forge()
            self._contract_forge = forge
        return forge

    def _create_loop_issue(
        self,
        forge: Forge,
        *,
        repo: str | None = None,
        title: str = "Forge contract issue",
        body: str = "initial design doc",
        assignee: str | None = None,
        labels: Sequence[str] | None = ("loop",),
    ) -> dict[str, Any]:
        return forge.create_issue(
            repo or self.default_repo(),
            title,
            body,
            self.default_owner() if assignee is None else assignee,
            labels=list(labels) if labels is not None else None,
        )


class ForgeNonMergeContractMixin(ForgeContractAdapter):
    """Shared contract suite covering the 13 non-merge Forge members and self_hydrated_prs."""

    def test_contract_protocol_conformance_and_refresh(self) -> None:
        forge = self._forge()
        self.assertIsInstance(forge, Forge)
        self.assertIs(forge.self_hydrated_prs, self.expected_self_hydrated_prs())
        self.assertIsNone(forge.refresh())
        self.assertIsNone(forge.refresh())

    def test_contract_issue_crud_and_list_loop_issues(self) -> None:
        forge = self._forge()
        owner = self.default_owner()
        repo1 = self.default_repo()
        repo2 = self.secondary_repo()

        open_match = forge.create_issue(repo1, "Open loop", "body 1", owner, labels=["loop", "P1"])
        for field in (
            "repo", "number", "ref", "title", "body", "assignee",
            "assignees", "labels", "state", "closed_at", "comments",
        ):
            self.assertIn(field, open_match)
        self.assertEqual(open_match["repo"], repo1)
        self.assertIsInstance(open_match["number"], int)
        self.assertEqual(open_match["ref"], f"{repo1}#{open_match['number']}")
        self.assertEqual(open_match["title"], "Open loop")
        self.assertEqual(open_match["body"], "body 1")
        self.assertEqual(open_match["assignee"], owner)
        self.assertEqual(open_match["assignees"], [owner])
        self.assertTrue({"loop", "P1"}.issubset(set(open_match["labels"])))
        self.assertEqual(open_match["state"], "open")
        self.assertIsNone(open_match["closed_at"])
        self.assertEqual(open_match["comments"], [])

        c1 = forge.add_comment(open_match["ref"], "first", author=owner, created_at="2026-12-06T00:00:01+08:00")
        c2 = forge.add_comment(open_match["ref"], "second", author=owner, created_at="2026-12-06T00:00:02+08:00")
        self.seed_comment_out_of_order(open_match["ref"])
        forge.refresh()

        fetched = forge.get_issue(open_match["ref"])
        self.assertEqual(fetched["ref"], open_match["ref"])
        self.assertEqual([c["id"] for c in fetched["comments"]], sorted([c1["id"], c2["id"]]))

        with self.assertRaises(ForgeNotFoundError) as ctx_nf:
            forge.get_issue(f"{repo1}#99999")
        self.assertIsInstance(ctx_nf.exception, KeyError)

        closed_match = forge.create_issue(repo1, "Closed active loop", "body 2", owner, labels=["loop", "loop:进行中"])
        forge.update_issue(closed_match["ref"], state="closed")
        ended_match = forge.create_issue(repo1, "Ended loop", "body 3", owner, labels=["loop", "loop:已结束"])
        forge.create_issue(repo1, "No loop label", "body 4", owner, labels=["bug"])
        forge.create_issue(repo1, "Other owner", "body 5", "bob", labels=["loop"])
        other_repo_match = forge.create_issue(repo2, "Secondary repo loop", "body 6", owner, labels=["loop"])

        # Shuffle again right before list_loop_issues to prove list_loop_issues returns ascending comments
        self.seed_comment_out_of_order(open_match["ref"])
        forge.refresh()

        for kwargs in ({"state": "opened"}, {"updated_since": "yesterday"}, {"updated_since": "2026-01-01"}):
            with self.assertRaises(ValueError):
                forge.list_loop_issues_by_state([repo1], owner, **kwargs)
        listed_r1 = forge.list_loop_issues([repo1], owner)
        self.assertEqual(forge.list_loop_issues_by_state([repo1], owner), listed_r1)
        self.assertEqual({iss["ref"] for iss in listed_r1}, {open_match["ref"], closed_match["ref"]})
        listed_open = next(iss for iss in listed_r1 if iss["ref"] == open_match["ref"])
        self.assertEqual([c["id"] for c in listed_open["comments"]], sorted([c1["id"], c2["id"]]))

        listed_r1_inc = forge.list_loop_issues([repo1], owner, include_ended=True)
        self.assertEqual(
            {iss["ref"] for iss in listed_r1_inc},
            {open_match["ref"], closed_match["ref"], ended_match["ref"]},
        )

        listed_both = forge.list_loop_issues([repo1, repo2], owner)
        self.assertEqual(
            {iss["ref"] for iss in listed_both},
            {open_match["ref"], closed_match["ref"], other_repo_match["ref"]},
        )
        listed_both_inc = forge.list_loop_issues([repo1, repo2], owner, include_ended=True)
        self.assertEqual(
            {iss["ref"] for iss in listed_both_inc},
            {open_match["ref"], closed_match["ref"], ended_match["ref"], other_repo_match["ref"]},
        )

    def test_contract_hidden_block_escape_and_comment_update(self) -> None:
        forge = self._forge()
        owner = self.default_owner()
        issue = self._create_loop_issue(forge)
        issue_ref = issue["ref"]

        record = {
            "v": 1,
            "kind": "receipt",
            "key": "receipt:3.1#1",
            "stage": "3.1",
            "attempt": 1,
            "status": "完成",
            "result": "通过",
            "note": "中文说明 --> arrow 与 a-->b",
            "at": "2026-12-06T00:00:00+08:00",
        }
        visible_body = "第一行 --> 可见正文\n第二行中文多行内容 a-->b"
        rendered = render_record_comment("阶段 3.1 回执", record, visible_body)
        block_body = rendered.split("<!-- loop:v1\n", 1)[1].rsplit("\n-->", 1)[0]
        self.assertNotIn("-->", block_body)
        self.assertIn(r"--\u003e", block_body)

        c1 = forge.add_comment(issue_ref, rendered, author=owner, created_at="2026-12-06T00:00:01+08:00")
        c2 = forge.add_comment(issue_ref, "台账初始内容", author=owner, created_at="2026-12-06T00:00:02+08:00")
        self.assertEqual(c1["author"], owner)

        self.seed_comment_out_of_order(issue_ref)
        forge.refresh()
        fetched = forge.get_issue(issue_ref)
        self.assertEqual([c["id"] for c in fetched["comments"]], [c1["id"], c2["id"]])

        parsed = parse_comment_record(fetched["comments"][0])
        self.assertIsInstance(parsed, dict)
        assert isinstance(parsed, dict)
        self.assertEqual(parsed["note"], "中文说明 --> arrow 与 a-->b")
        self.assertEqual(parsed["status"], "完成")
        self.assertIn("第二行中文多行内容 a-->b", fetched["comments"][0]["body"])

        updated_c2 = forge.update_comment(issue_ref, c2["id"], "刷新后的台账内容")
        self.assertEqual(updated_c2["body"], "刷新后的台账内容")
        forge.refresh()
        after_update = forge.get_issue(issue_ref)
        self.assertEqual(after_update["comments"][0]["body"], rendered)
        self.assertEqual(after_update["comments"][1]["body"], "刷新后的台账内容")

        with self.assertRaises(ForgeNotFoundError) as ctx_nf:
            forge.update_comment(issue_ref, 999999, "missing")
        self.assertIsInstance(ctx_nf.exception, KeyError)

    def test_contract_update_issue_body_labels_assignees_and_state(self) -> None:
        forge = self._forge()
        owner = self.default_owner()
        issue = self._create_loop_issue(
            forge,
            body="body v1",
            labels=["loop", "P1", "backend", "loop-extra"],
        )
        issue_ref = issue["ref"]

        def _reread() -> dict[str, Any]:
            forge.refresh()
            return forge.get_issue(issue_ref)

        # Updating body persists and leaves labels, assignees, and state intact
        u_body = forge.update_issue(issue_ref, body="body v2")
        for snap in (u_body, _reread()):
            self.assertEqual(snap["body"], "body v2")
            self.assertEqual(set(snap["labels"]), {"loop", "P1", "backend", "loop-extra"})
            self.assertEqual(snap["assignees"], [owner])
            self.assertEqual(snap["assignee"], owner)
            self.assertEqual(snap["state"], "open")

        # Non-loop: business labels stay intact while loop:* labels replace cleanly (verified after refresh)
        u_lbl1 = forge.update_issue(issue_ref, labels=["loop", "loop:进行中"])
        for snap in (u_lbl1, _reread()):
            self.assertEqual(set(snap["labels"]), {"loop", "loop:进行中", "P1", "backend", "loop-extra"})

        u_lbl2 = forge.update_issue(issue_ref, labels=["loop", "loop:阶段交付"])
        for snap in (u_lbl2, _reread()):
            self.assertEqual(set(snap["labels"]), {"loop", "loop:阶段交付", "P1", "backend", "loop-extra"})
            self.assertNotIn("loop:进行中", snap["labels"])

        # assignees tri-state: None preserves, ["bob"] replaces, [] clears (verified after refresh)
        u_keep = forge.update_issue(issue_ref, body="body v3", assignees=None)
        for snap in (u_keep, _reread()):
            self.assertEqual(snap["body"], "body v3")
            self.assertEqual(snap["assignees"], [owner])
            self.assertEqual(snap["assignee"], owner)

        u_bob = forge.update_issue(issue_ref, assignees=["bob"])
        for snap in (u_bob, _reread()):
            self.assertEqual(snap["assignees"], ["bob"])
            self.assertEqual(snap["assignee"], "bob")

        u_clear = forge.update_issue(issue_ref, assignees=[])
        for snap in (u_clear, _reread()):
            self.assertEqual(snap["assignees"], [])
            self.assertEqual(snap["assignee"], "")

        # state open <-> closed toggles closed_at (verified after refresh)
        u_closed = forge.update_issue(issue_ref, state="closed")
        for snap in (u_closed, _reread()):
            self.assertEqual(snap["state"], "closed")
            self.assertTrue(snap["closed_at"])

        u_reopen = forge.update_issue(issue_ref, state="open")
        for snap in (u_reopen, _reread()):
            self.assertEqual(snap["state"], "open")
            self.assertIsNone(snap["closed_at"])

    def test_contract_pr_cross_repo_anti_fork_and_disambiguation(self) -> None:
        forge = self._forge()
        repo1 = self.default_repo()
        repo2 = self.secondary_repo()
        issue = self._create_loop_issue(forge, repo=repo1)
        issue_ref = issue["ref"]
        base = "loop/team+api-1"
        branch_web = "loopwork/team+api-1-3.1"
        branch_api = "loopwork/team+api-1-3.2"

        pr_web_10 = self.seed_pr(
            issue_ref, "3.1#1", repo=repo2, number=10, head="a" * 40,
            head_branch=branch_web, base_branch=base, required_ci={"ci": "pass"},
        )
        pr_api_10 = self.seed_pr(
            issue_ref, "3.2#1", repo=repo1, number=10, head="b" * 40,
            head_branch=branch_api, base_branch=base, required_ci={"ci": "pass"},
        )
        self.assertEqual(pr_web_10, self.format_pr_id(repo2, 10))
        self.assertEqual(pr_api_10, self.format_pr_id(repo1, 10))
        self.assertTrue(bool(extract_pr_repo(pr_web_10)))
        self.assertTrue(bool(extract_pr_repo(pr_api_10)))

        # Cross-repo isolation and find_prs filtering
        self.assertIsNone(forge.get_pr(issue_ref, "3.1#1", repo=repo1, branch=branch_web, base_branch=base))
        got_web = forge.get_pr(issue_ref, "3.1#1", repo=repo2, branch=branch_web, base_branch=base)
        self.assertIsNotNone(got_web)
        assert got_web is not None
        self.assertEqual(got_web["pr"], pr_web_10)
        self.assertEqual(got_web["repo"], repo2)

        self.assertEqual([p["pr"] for p in forge.find_prs(repo1, state="open")], [pr_api_10])
        self.assertEqual([p["pr"] for p in forge.find_prs(repo2, state="open")], [pr_web_10])
        self.assertEqual([p["pr"] for p in forge.find_prs(repo2, head_branch=branch_web)], [pr_web_10])
        self.assertEqual([p["pr"] for p in forge.find_prs(repo2, base_branch=base)], [pr_web_10])
        self.assertEqual(forge.find_prs(repo2, base_branch="loop/other-99"), [])
        self.assertEqual([p["pr"] for p in forge.find_prs(repo2, pr_id=pr_web_10)], [pr_web_10])
        self.assertEqual(forge.find_prs(repo2, state="closed"), [])

        # Anti-fork parity: standalone fork PR is invisible to find_prs and get_pr
        fork_branch = "loopwork/team+api-1-fork"
        pr_fork_only = self.seed_pr(
            issue_ref, "3.8#1", repo=repo1, number=18, head="9" * 40,
            head_branch=fork_branch, base_branch=base, is_fork=True,
        )
        self.assertEqual(forge.find_prs(repo1, head_branch=fork_branch), [])
        self.assertEqual(forge.find_prs(repo1, pr_id=pr_fork_only), [])
        self.assertIsNone(forge.get_pr(issue_ref, "3.8#1", repo=repo1, branch=fork_branch, base_branch=base))
        self.assertIsNone(forge.get_pr(issue_ref, "3.8#1", repo=repo1, pr_id=pr_fork_only))

        # Anti-fork parity: same-branch 1 same-repo PR + 1 fork PR is NOT ambiguous
        pr_fork_dup = self.seed_extra_pr(
            repo2, number=19, head="8" * 40, head_branch=branch_web, base_branch=base, state="open", is_fork=True,
        )
        self.assertEqual([p["pr"] for p in forge.find_prs(repo2, head_branch=branch_web)], [pr_web_10])
        self.assertIsNone(forge.get_pr(issue_ref, "3.1#1", repo=repo2, pr_id=pr_fork_dup))
        unambig = forge.get_pr(issue_ref, "3.1#1", repo=repo2, branch=branch_web, base_branch=base)
        self.assertIsNotNone(unambig)
        assert unambig is not None
        self.assertNotIn("error", unambig)
        self.assertEqual(unambig["pr"], pr_web_10)

        # Two same-repo PRs on identical (repo, head_branch, base_branch) -> ambiguity sentinel
        pr_web_11 = self.seed_extra_pr(
            repo2, number=11, head="c" * 40, head_branch=branch_web, base_branch=base, state="open",
        )
        ambig = forge.get_pr(issue_ref, "3.1#1", repo=repo2, branch=branch_web, base_branch=base)
        self.assertIsNotNone(ambig)
        assert ambig is not None
        self.assertEqual(ambig["error"], AMBIGUOUS_PR_ERROR)
        self.assertEqual({c["pr"] for c in ambig["candidates"]}, {pr_web_10, pr_web_11})

        # Bound pr_id disambiguates precisely and still enforces explicit branch/base_branch
        bound = forge.get_pr(issue_ref, "3.1#1", repo=repo2, branch=branch_web, base_branch=base, pr_id=pr_web_11)
        self.assertIsNotNone(bound)
        assert bound is not None
        self.assertNotIn("error", bound)
        self.assertEqual(bound["pr"], pr_web_11)
        self.assertIsNone(forge.get_pr(issue_ref, "3.1#1", repo=repo2, base_branch="loop/other-99", pr_id=pr_web_11))
        self.assertIsNone(forge.get_pr(issue_ref, "3.1#1", repo=repo2, branch="loopwork/other", pr_id=pr_web_11))

    def test_contract_check_pr_required_ci(self) -> None:
        forge = self._forge()
        repo = self.default_repo()
        issue = self._create_loop_issue(forge, repo=repo)
        issue_ref = issue["ref"]
        base = "loop/team+api-1"

        cases = (
            ("3.1#1", 21, {"ci": "pass", "lint": "pass"}, True, None),
            ("3.2#1", 22, None, False, "缺必需的 CI 结果"),
            ("3.3#1", 23, {}, False, "缺必需的 CI 结果"),
            ("3.4#1", 24, {"ci": "pending"}, False, CI_PENDING_REASON),
            ("3.5#1", 25, {"ci": "pass", "lint": "fail"}, False, "CI 不过"),
            ("3.6#1", 26, {"ci": "pending", "lint": "fail"}, False, "CI 不过"),
        )
        for ua_key, num, req_ci, exp_ok, exp_reason in cases:
            with self.subTest(ua_key=ua_key, required_ci=req_ci):
                pr_id = self.seed_pr(
                    issue_ref, ua_key, repo=repo, number=num, head="1" * 40,
                    head_branch=f"loopwork/team+api-1-{ua_key.split('#')[0]}",
                    base_branch=base, required_ci=req_ci,
                )
                ok, reason, _detail = forge.check_pr_required_ci(issue_ref, ua_key, repo=repo, pr_id=pr_id)
                verdict = forge.check_pr_required_ci_verdict(issue_ref, ua_key, repo=repo, pr_id=pr_id)
                self.assertEqual((verdict.ok, verdict.reason, verdict.detail), (ok, reason, _detail))
                self.assertEqual(verdict.head, "1" * 40)
                self.assertEqual(ok, exp_ok)
                self.assertEqual(reason, exp_reason)

        ok_missing, reason_missing, _ = forge.check_pr_required_ci(
            issue_ref, "3.9#1", repo=repo, pr_id=self.format_pr_id(repo, 9999),
        )
        self.assertFalse(ok_missing)
        self.assertEqual(reason_missing, "找不到 PR")

    def test_contract_inspect_baseline_integrity_shape_and_fail_closed(self) -> None:
        forge = self._forge()
        repo = self.default_repo()
        base = "loop/team+api-1"
        res = forge.inspect_baseline_integrity(repo, base, anchor_sha=None, expected_commits=())
        self.assertIsInstance(res, dict)
        for key in (
            "repo",
            "baseline_branch",
            "anchor_sha",
            "status",
            "truncated",
            "commits_checked",
            "unlinked_commits",
            "missing_expected_commits",
            "pr_commits_verified",
            "error",
        ):
            self.assertIn(key, res, f"inspect_baseline_integrity missing key {key!r}")
        self.assertEqual(res["repo"], repo)
        self.assertEqual(res["baseline_branch"], base)
        if not forge.self_hydrated_prs:
            self.assertEqual(res["status"], "unavailable")
            self.assertTrue(bool(res["error"]))
        else:
            self.assertIn(res["status"], {"ok", "mismatch", "unavailable"})

    def test_contract_inspect_mainline_landing_shape_and_fail_closed(self) -> None:
        forge = self._forge()
        repo = self.default_repo()
        base = "loop/team+api-1"
        res = forge.inspect_mainline_landing(repo, base, anchor_sha=None, required_stage_commits=())
        self.assertIsInstance(res, dict)
        for key in (
            "repo",
            "default_branch",
            "baseline_branch",
            "baseline_deleted",
            "baseline_tip",
            "anchor_sha",
            "expected_baseline_tip",
            "required_stage_commits",
            "latest_stage_merged_at",
            "baseline_covers_required",
            "prs",
            "direct_ancestry",
            "verified",
            "method",
            "legacy_exempt",
            "error",
        ):
            self.assertIn(key, res, f"inspect_mainline_landing missing key {key!r}")
        self.assertEqual(res["repo"], repo)
        self.assertEqual(res["baseline_branch"], base)
        if not forge.self_hydrated_prs:
            self.assertFalse(res["verified"])
            self.assertFalse(res["legacy_exempt"])
            self.assertTrue(bool(res["error"]))

    def test_contract_close_pr_carry_over_and_non_merge_is_pr_merged(self) -> None:
        forge = self._forge()
        repo = self.default_repo()
        issue = self._create_loop_issue(forge, repo=repo)
        issue_ref = issue["ref"]
        base = "loop/team+api-1"

        # carry_over_pr: open -> returns open PR dict; closed / missing -> None
        branch_open = "loopwork/team+api-1-3.1"
        pr_open = self.seed_pr(
            issue_ref, "3.1#1", repo=repo, number=31, head="a" * 40,
            head_branch=branch_open, base_branch=base, state="open",
        )
        carried = forge.carry_over_pr(issue_ref, "3.1#1", "3.1#2", repo=repo, branch=branch_open)
        self.assertIsNotNone(carried)
        assert carried is not None
        self.assertEqual(carried["pr"], pr_open)
        self.assertEqual(carried["state"], "open")

        branch_closed = "loopwork/team+api-1-3.2"
        pr_closed = self.seed_pr(
            issue_ref, "3.2#1", repo=repo, number=32, head="b" * 40,
            head_branch=branch_closed, base_branch=base, state="closed",
        )
        self.assertIsNone(forge.carry_over_pr(issue_ref, "3.2#1", "3.2#2", repo=repo, branch=branch_closed))
        self.assertIsNone(forge.carry_over_pr(issue_ref, "3.9#1", "3.9#2", repo=repo, branch="loopwork/missing"))

        # close_pr: open -> closed (persisted across refresh); repeat -> already_closed; missing -> not_found
        res_close = forge.close_pr(issue_ref, "3.1#1", repo=repo, pr_id=pr_open, reason="obsolete")
        self.assertIsInstance(res_close, ClosePrResult)
        self.assertTrue(res_close.closed)
        self.assertEqual(res_close.status, "closed")
        forge.refresh()
        reread_closed = forge.get_pr(issue_ref, "3.1#1", repo=repo, pr_id=pr_open)
        self.assertIsNotNone(reread_closed)
        assert reread_closed is not None
        self.assertEqual(reread_closed["state"], "closed")
        self.assertFalse(reread_closed["merged"])

        res_again = forge.close_pr(issue_ref, "3.1#1", repo=repo, pr_id=pr_open, reason="retry")
        self.assertFalse(res_again.closed)
        self.assertEqual(res_again.status, "already_closed")
        forge.refresh()
        reread_again = forge.get_pr(issue_ref, "3.1#1", repo=repo, pr_id=pr_open)
        assert reread_again is not None
        self.assertEqual(reread_again["state"], "closed")

        res_missing = forge.close_pr(issue_ref, "3.9#1", repo=repo, pr_id=self.format_pr_id(repo, 9999))
        self.assertFalse(res_missing.closed)
        self.assertEqual(res_missing.status, "not_found")

        # close_pr on ambiguous branch raises ForgeConflictError
        ambig_branch = "loopwork/team+api-1-ambig"
        self.seed_pr(
            issue_ref, "3.3#1", repo=repo, number=33, head="c" * 40,
            head_branch=ambig_branch, base_branch=base, state="open",
        )
        self.seed_extra_pr(repo, number=34, head="d" * 40, head_branch=ambig_branch, base_branch=base, state="open")
        with self.assertRaises(ForgeConflictError):
            forge.close_pr(issue_ref, "3.3#1", repo=repo, branch=ambig_branch)

        # Non-merge is_pr_merged: False for open / closed / missing / ambiguous; True for seeded merged
        pr_merged = self.seed_pr(
            issue_ref, "3.4#1", repo=repo, number=35, head="e" * 40,
            head_branch="loopwork/team+api-1-3.4", base_branch=base, state="merged",
        )
        self.assertFalse(forge.is_pr_merged(issue_ref, "3.2#1", repo=repo, pr_id=pr_closed))
        self.assertFalse(forge.is_pr_merged(issue_ref, "3.9#1", repo=repo, pr_id=self.format_pr_id(repo, 9999)))
        self.assertFalse(forge.is_pr_merged(issue_ref, "3.3#1", repo=repo, branch=ambig_branch))
        self.assertTrue(forge.is_pr_merged(issue_ref, "3.4#1", repo=repo, pr_id=pr_merged))
        res_merged_close = forge.close_pr(issue_ref, "3.4#1", repo=repo, pr_id=pr_merged, reason="redo")
        self.assertFalse(res_merged_close.closed)
        self.assertEqual(res_merged_close.status, "already_merged")

    def test_contract_create_pr_and_body_preservation(self) -> None:
        forge = self._forge()
        repo = self.default_repo()
        issue = self._create_loop_issue(forge, repo=repo)
        issue_ref = issue["ref"]
        base = "loop/team+api-1-main"
        head_br = "loopwork/team+api-1-3.1-r1"
        pr_body = f"交付说明\n\nLoop: {issue_ref}"

        created = forge.create_pr(
            repo,
            head_branch=head_br,
            base_branch=base,
            title="阶段 3.1 交付",
            body=pr_body,
        )
        self.assertEqual(created["repo"], repo)
        self.assertTrue(bool(created["pr"]))
        self.assertEqual(created["head_branch"], head_br)
        self.assertEqual(created["base_branch"], base)
        self.assertEqual(created["state"], "open")
        self.assertFalse(created["draft"])
        self.assertFalse(created["merged"])
        self.assertEqual(created["body"], pr_body)

        forge.refresh()
        found = forge.find_prs(repo, head_branch=head_br, base_branch=base, state="open")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["pr"], created["pr"])
        self.assertEqual(found[0]["body"], pr_body)

        # Duplicate open PR on same (repo, head_branch, base_branch) raises ForgeConflictError
        with self.assertRaises(ForgeConflictError):
            forge.create_pr(repo, head_branch=head_br, base_branch=base, title="重复", body=pr_body)

        # Local boundary rejections: non-loopwork head, non-loop base, auto-close keywords
        for bad_kwargs in (
            {"head_branch": "feature/bad", "base_branch": base, "title": "t", "body": pr_body},
            {"head_branch": "loopwork/ok", "base_branch": "main", "title": "t", "body": pr_body},
            {"head_branch": "loopwork/ok", "base_branch": base, "title": "Closes: #1", "body": pr_body},
            {"head_branch": "loopwork/ok", "base_branch": base, "title": "t", "body": "Implements #1"},
        ):
            with self.subTest(bad_kwargs=bad_kwargs):
                with self.assertRaises(ValueError):
                    forge.create_pr(repo, **bad_kwargs)


class ForgeMergeContractMixin(ForgeContractAdapter):
    """Shared contract suite covering merge_pr (all 11 MergeStatus values) and merged protection."""

    def test_contract_merge_pr_forbids_auto_merge_and_merge_queue(self) -> None:
        forge = self._forge()
        repo = self.default_repo()
        issue = self._create_loop_issue(forge, repo=repo)
        issue_ref = issue["ref"]
        base = "loop/team+api-1"
        sha = "1" * 40
        pr_id = self.seed_pr(
            issue_ref, "3.1#1", repo=repo, number=41, head=sha,
            head_branch="loopwork/team+api-1-3.1", base_branch=base, required_ci={"ci": "pass"},
        )
        with self.assertRaises(ValueError):
            forge.merge_pr(
                issue_ref, "3.1#1", repo=repo, pr_id=pr_id,
                expected_head=sha, expected_base_branch=base, allow_auto_merge=True,
            )
        with self.assertRaises(ValueError):
            forge.merge_pr(
                issue_ref, "3.1#1", repo=repo, pr_id=pr_id,
                expected_head=sha, expected_base_branch=base, allow_merge_queue=True,
            )

    def test_contract_merge_pr_all_11_statuses_and_merged_protection(self) -> None:
        forge = self._forge()
        repo1 = self.default_repo()
        repo2 = self.secondary_repo()
        issue = self._create_loop_issue(forge, repo=repo1)
        issue_ref = issue["ref"]
        base = "loop/team+api-1"
        sha = "1" * 40
        observed: set[str] = set()

        def _record(res: MergeResult, expected_status: MergeStatus, *, expected_merged: bool = False) -> None:
            self.assertIsInstance(res, MergeResult)
            self.assertEqual(res.status, expected_status)
            self.assertEqual(res.merged, expected_merged)
            observed.add(res.status)

        # 1. base_mismatch (non-loop/* target + merge-time base drift override)
        pr_base = self.seed_pr(
            issue_ref, "3.1#1", repo=repo1, number=51, head=sha,
            head_branch="loopwork/team+api-1-3.1", base_branch=base,
        )
        _record(
            forge.merge_pr(issue_ref, "3.1#1", repo=repo1, pr_id=pr_base, expected_head=sha, expected_base_branch="main"),
            "base_mismatch",
        )
        pr_drift = self.seed_pr(
            issue_ref, "3.1#2", repo=repo1, number=52, head=sha,
            head_branch="loopwork/team+api-1-3.1-drift", base_branch=base, merge_base_override="main",
        )
        _record(
            forge.merge_pr(issue_ref, "3.1#2", repo=repo1, pr_id=pr_drift, expected_head=sha, expected_base_branch=base),
            "base_mismatch",
        )
        self.assertFalse(forge.is_pr_merged(issue_ref, "3.1#2", repo=repo1, pr_id=pr_drift))

        # 2. pr_mismatch (pr_id repo mismatches repo parameter & bound ua_entry)
        _record(
            forge.merge_pr(
                issue_ref, "3.1#1", repo=repo1, pr_id=self.format_pr_id(repo2, 51),
                expected_head=sha, expected_base_branch=base,
            ),
            "pr_mismatch",
        )

        # 3. head_mismatch
        _record(
            forge.merge_pr(issue_ref, "3.1#1", repo=repo1, pr_id=pr_base, expected_head="2" * 40, expected_base_branch=base),
            "head_mismatch",
        )

        # 4. conflict
        pr_conflict = self.seed_pr(
            issue_ref, "3.2#1", repo=repo1, number=53, head=sha,
            head_branch="loopwork/team+api-1-3.2", base_branch=base, conflict=True,
        )
        _record(
            forge.merge_pr(issue_ref, "3.2#1", repo=repo1, pr_id=pr_conflict, expected_head=sha, expected_base_branch=base),
            "conflict",
        )

        # 5. failed (draft PR)
        pr_draft = self.seed_pr(
            issue_ref, "3.3#1", repo=repo1, number=54, head=sha,
            head_branch="loopwork/team+api-1-3.3", base_branch=base, draft=True,
        )
        _record(
            forge.merge_pr(issue_ref, "3.3#1", repo=repo1, pr_id=pr_draft, expected_head=sha, expected_base_branch=base),
            "failed",
        )

        # 6. rejected_auto_merge_or_queue
        pr_rej = self.seed_pr(
            issue_ref, "3.4#1", repo=repo1, number=55, head=sha,
            head_branch="loopwork/team+api-1-3.4", base_branch=base, merge_rejected_queue=True,
        )
        _record(
            forge.merge_pr(issue_ref, "3.4#1", repo=repo1, pr_id=pr_rej, expected_head=sha, expected_base_branch=base),
            "rejected_auto_merge_or_queue",
        )

        # 7. queued_or_deferred
        pr_queued = self.seed_pr(
            issue_ref, "3.5#1", repo=repo1, number=56, head=sha,
            head_branch="loopwork/team+api-1-3.5", base_branch=base, merge_queued=True,
        )
        _record(
            forge.merge_pr(issue_ref, "3.5#1", repo=repo1, pr_id=pr_queued, expected_head=sha, expected_base_branch=base),
            "queued_or_deferred",
        )

        # 8. unknown_outcome
        pr_unknown = self.seed_pr(
            issue_ref, "3.6#1", repo=repo1, number=57, head=sha,
            head_branch="loopwork/team+api-1-3.6", base_branch=base, merge_unknown_outcome="merged",
        )
        _record(
            forge.merge_pr(issue_ref, "3.6#1", repo=repo1, pr_id=pr_unknown, expected_head=sha, expected_base_branch=base),
            "unknown_outcome",
        )

        # 9. not_found (missing PR and fork PR)
        _record(
            forge.merge_pr(
                issue_ref, "3.7#1", repo=repo1, pr_id=self.format_pr_id(repo1, 9999),
                expected_head=sha, expected_base_branch=base,
            ),
            "not_found",
        )
        pr_fork = self.seed_pr(
            issue_ref, "3.7#2", repo=repo1, number=58, head=sha,
            head_branch="loopwork/team+api-1-3.7-fork", base_branch=base, is_fork=True,
        )
        _record(
            forge.merge_pr(issue_ref, "3.7#2", repo=repo1, pr_id=pr_fork, expected_head=sha, expected_base_branch=base),
            "not_found",
        )

        # 10. merged (+ is_pr_merged True + close_pr refuses with already_merged)
        pr_ok = self.seed_pr(
            issue_ref, "3.8#1", repo=repo1, number=59, head=sha,
            head_branch="loopwork/team+api-1-3.8", base_branch=base, required_ci={"ci": "pass"},
        )
        _record(
            forge.merge_pr(issue_ref, "3.8#1", repo=repo1, pr_id=pr_ok, expected_head=sha, expected_base_branch=base),
            "merged",
            expected_merged=True,
        )
        forge.refresh()
        reread_merged = forge.get_pr(issue_ref, "3.8#1", repo=repo1, pr_id=pr_ok)
        self.assertIsNotNone(reread_merged)
        assert reread_merged is not None
        self.assertEqual(reread_merged["state"], "merged")
        self.assertTrue(reread_merged["merged"])
        self.assertTrue(forge.is_pr_merged(issue_ref, "3.8#1", repo=repo1, pr_id=pr_ok))
        res_close_merged = forge.close_pr(issue_ref, "3.8#1", repo=repo1, pr_id=pr_ok, reason="post-merge")
        self.assertFalse(res_close_merged.closed)
        self.assertEqual(res_close_merged.status, "already_merged")

        # 11. not_open (already closed PR and already merged PR)
        pr_closed = self.seed_pr(
            issue_ref, "3.9#1", repo=repo1, number=60, head=sha,
            head_branch="loopwork/team+api-1-3.9", base_branch=base, state="closed",
        )
        _record(
            forge.merge_pr(issue_ref, "3.9#1", repo=repo1, pr_id=pr_closed, expected_head=sha, expected_base_branch=base),
            "not_open",
        )
        _record(
            forge.merge_pr(issue_ref, "3.8#1", repo=repo1, pr_id=pr_ok, expected_head=sha, expected_base_branch=base),
            "not_open",
        )

        # Exhaustiveness proof against typing.get_args(MergeStatus)
        self.assertEqual(observed, set(get_args(MergeStatus)))

    def test_contract_is_pr_merged_open_closed_missing_ambiguous_vs_merged(self) -> None:
        forge = self._forge()
        repo = self.default_repo()
        issue = self._create_loop_issue(forge, repo=repo)
        issue_ref = issue["ref"]
        base = "loop/team+api-1"
        sha = "3" * 40

        pr_open = self.seed_pr(
            issue_ref, "3.1#1", repo=repo, number=71, head=sha,
            head_branch="loopwork/team+api-1-open", base_branch=base, state="open",
        )
        pr_closed = self.seed_pr(
            issue_ref, "3.2#1", repo=repo, number=72, head=sha,
            head_branch="loopwork/team+api-1-closed", base_branch=base, state="closed",
        )
        ambig_branch = "loopwork/team+api-1-ambig-merged"
        self.seed_pr(
            issue_ref, "3.3#1", repo=repo, number=73, head=sha,
            head_branch=ambig_branch, base_branch=base, state="open",
        )
        self.seed_extra_pr(repo, number=74, head="4" * 40, head_branch=ambig_branch, base_branch=base, state="open")

        self.assertFalse(forge.is_pr_merged(issue_ref, "3.1#1", repo=repo, pr_id=pr_open))
        self.assertFalse(forge.is_pr_merged(issue_ref, "3.2#1", repo=repo, pr_id=pr_closed))
        self.assertFalse(forge.is_pr_merged(issue_ref, "3.9#1", repo=repo, pr_id=self.format_pr_id(repo, 9999)))
        self.assertFalse(forge.is_pr_merged(issue_ref, "3.3#1", repo=repo, branch=ambig_branch))

        res = forge.merge_pr(issue_ref, "3.1#1", repo=repo, pr_id=pr_open, expected_head=sha, expected_base_branch=base)
        self.assertTrue(res.merged)
        self.assertTrue(forge.is_pr_merged(issue_ref, "3.1#1", repo=repo, pr_id=pr_open))


class ForgeContractMixin(ForgeNonMergeContractMixin, ForgeMergeContractMixin):
    """Complete 14-member Forge contract test mixin."""
