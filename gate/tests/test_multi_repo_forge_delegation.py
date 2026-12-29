"""Regression tests for MultiRepoForge full Forge Protocol delegation (issue #162)."""

from __future__ import annotations

import ast
import inspect
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any, Sequence
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from gate.tests.test_forge_github import _http_bytes  # noqa: E402
from xxn_lite_loop.forge import BaselineBranchResult, ClosePrResult, Forge, ForgeAuthError, ForgeCompatibility, MergeResult, PrCiVerdict  # noqa: E402
from xxn_lite_loop.forge_factory import MultiRepoForge, RepoTargetConfig, create_multi_repo_forge  # noqa: E402


class _RecordingForgeAdapter(ForgeCompatibility):
    """Strict Forge adapter double that records every delegated call and validates kwargs."""

    self_hydrated_prs: bool = False

    def __init__(self, name: str, *, owner: str = "alice") -> None:
        self.name = name
        self._owner = owner
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def _record(self, method: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        self.calls.append((method, args, kwargs))

    def authenticated_user(self) -> str:
        self._record("authenticated_user", (), {})
        return self._owner

    def refresh(self) -> None:
        self._record("refresh", (), {})

    def create_issue(
        self,
        repo: str,
        title: str,
        body: str,
        assignee: str,
        labels: Any = None,
    ) -> dict[str, Any]:
        self._record("create_issue", (repo, title, body, assignee), {"labels": labels})
        return {"adapter": self.name, "ref": f"{repo}#1", "repo": repo}

    def get_issue(self, issue_ref: str) -> dict[str, Any]:
        self._record("get_issue", (issue_ref,), {})
        return {"adapter": self.name, "ref": issue_ref, "comments": []}

    def list_loop_issues_by_state(
        self,
        repos: Any,
        owner: str,
        *,
        state: str = "all", updated_since: str | None = None,
        include_ended: bool = False,
        include_comments: bool = True,
    ) -> list[dict[str, Any]]:
        self._record(
            "list_loop_issues_by_state",
            (list(repos), owner),
            {"state": state, "updated_since": updated_since, "include_ended": include_ended, "include_comments": include_comments},
        )
        return [{"adapter": self.name, "repo": r} for r in repos]

    def add_comment(
        self,
        issue_ref: str,
        body: str,
        *,
        author: str | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        self._record("add_comment", (issue_ref, body), {"author": author, "created_at": created_at})
        return {"adapter": self.name, "id": 101}

    def update_comment(self, issue_ref: str, comment_id: int, body: str) -> dict[str, Any]:
        self._record("update_comment", (issue_ref, comment_id, body), {})
        return {"adapter": self.name, "id": comment_id}

    def update_issue(
        self,
        issue_ref: str,
        *,
        body: str | None = None,
        labels: Any = None,
        state: str | None = None,
        closed_at: str | None = None,
        assignees: Any = None,
    ) -> dict[str, Any]:
        self._record(
            "update_issue",
            (issue_ref,),
            {"body": body, "labels": labels, "state": state, "closed_at": closed_at, "assignees": assignees},
        )
        return {"adapter": self.name, "ref": issue_ref}

    def find_prs(
        self,
        repo: str,
        *,
        head_branch: str | None = None,
        base_branch: str | None = None,
        pr_id: str | None = None,
        state: str = "all",
    ) -> list[dict[str, Any]]:
        self._record(
            "find_prs",
            (repo,),
            {"head_branch": head_branch, "base_branch": base_branch, "pr_id": pr_id, "state": state},
        )
        return [{"adapter": self.name, "repo": repo, "pr": pr_id or f"{repo}#1"}]

    def merge_branch_to_test(self, repo, **kwargs):
        self._record("merge_branch_to_test", (repo,), kwargs)
        return self.name

    def get_branch_head(self, repo: str, branch: str) -> str | None:
        self._record("get_branch_head", (repo, branch), {})
        return "a" * 40

    def ensure_baseline_branch_result(self, repo: str, branch: str, *, base_branch: str | None = None) -> BaselineBranchResult:
        self._record("ensure_baseline_branch_result", (repo, branch), {"base_branch": base_branch})
        return BaselineBranchResult("refs/heads/" + branch, "a" * 40, True)

    def create_pr(
        self,
        repo: str,
        *,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str = "",
    ) -> dict[str, Any]:
        self._record(
            "create_pr",
            (repo,),
            {"head_branch": head_branch, "base_branch": base_branch, "title": title, "body": body},
        )
        return {"adapter": self.name, "repo": repo, "pr": f"{repo}#10", "head_branch": head_branch, "base_branch": base_branch}

    def get_pr(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        repo: str | None = None,
        branch: str | None = None,
        base_branch: str | None = None,
        pr_id: str | None = None,
    ) -> dict[str, Any] | None:
        self._record(
            "get_pr",
            (issue_ref, unit_attempt_key),
            {"repo": repo, "branch": branch, "base_branch": base_branch, "pr_id": pr_id},
        )
        return {"adapter": self.name, "pr": pr_id or f"{repo}#10"}

    def check_pr_required_ci_verdict(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        repo: str | None = None,
        branch: str | None = None,
        pr_id: str | None = None,
        allow_no_ci: bool | None = None,
    ) -> PrCiVerdict:
        self._record(
            "check_pr_required_ci_verdict",
            (issue_ref, unit_attempt_key),
            {"repo": repo, "branch": branch, "pr_id": pr_id, "allow_no_ci": allow_no_ci},
        )
        return PrCiVerdict(True, None, f"{self.name}:ok", "passed_or_exempt", "a" * 40)

    def create_mainline_pr(
        self,
        repo: str,
        *,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str = "",
        allowed_base_branch: str | None = None,
    ) -> dict[str, Any]:
        self._record(
            "create_mainline_pr",
            (repo,),
            {"head_branch": head_branch, "base_branch": base_branch, "title": title, "body": body},
        )
        return {
            "adapter": self.name,
            "repo": repo,
            "pr": f"{repo}#99",
            "head_branch": head_branch,
            "base_branch": base_branch,
        }

    def update_mainline_pr_branch(
        self,
        repo: str,
        pr_id: str,
        *,
        expected_head: str,
        expected_base_branch: str,
        allowed_base_branch: str | None = None,
    ) -> dict[str, Any]:
        self._record(
            "update_mainline_pr_branch",
            (repo, pr_id),
            {"expected_head": expected_head, "expected_base_branch": expected_base_branch},
        )
        return {
            "updated": True,
            "adapter": self.name,
            "repo": repo,
            "pr": pr_id,
            "previous_head": expected_head,
            "new_head": "f" * 40,
            "base_branch": expected_base_branch,
        }

    def merge_mainline_pr(
        self,
        issue_ref: str,
        *,
        repo: str,
        pr_id: str,
        expected_head: str,
        expected_base_branch: str,
        allow_auto_merge: bool = False,
        allow_merge_queue: bool = False,
        merge_method: str | None = None,
        confirm_cid: int | None = None,
        allowed_base_branch: str | None = None,
    ) -> MergeResult:
        self._record(
            "merge_mainline_pr",
            (issue_ref,),
            {
                "repo": repo,
                "pr_id": pr_id,
                "expected_head": expected_head,
                "expected_base_branch": expected_base_branch,
                "allow_auto_merge": allow_auto_merge,
                "allow_merge_queue": allow_merge_queue,
                "merge_method": merge_method,
                "confirm_cid": confirm_cid,
            },
        )
        return MergeResult(merged=True, status="merged", pr_id=pr_id, repo=repo, head=expected_head, base_branch=expected_base_branch, detail=self.name)

    def inspect_unmerged_default_branch_ancestor(
        self, repo: str, *, head_sha: str, base_branch: str,
        upstream_branches: Sequence[str] | None = None, accepted_branches: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        self._record("inspect_unmerged_default_branch_ancestor", (repo,), {"head_sha": head_sha, "base_branch": base_branch})
        return {"adapter": self.name}

    def merge_pr(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        repo: str,
        pr_id: str,
        expected_head: str,
        expected_base_branch: str,
        allow_auto_merge: bool = False,
        allow_merge_queue: bool = False,
        merge_method: str | None = None,
        preserve_dual_parent: bool = False,
    ) -> MergeResult:
        self._record(
            "merge_pr",
            (issue_ref, unit_attempt_key),
            {
                "repo": repo,
                "pr_id": pr_id,
                "expected_head": expected_head,
                "expected_base_branch": expected_base_branch,
                "allow_auto_merge": allow_auto_merge,
                "allow_merge_queue": allow_merge_queue,
                "merge_method": merge_method,
                "preserve_dual_parent": preserve_dual_parent,
            },
        )
        return MergeResult(merged=True, status="merged", pr_id=pr_id, repo=repo, head=expected_head, base_branch=expected_base_branch, detail=self.name)

    def is_pr_merged(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        repo: str | None = None,
        branch: str | None = None,
        pr_id: str | None = None,
    ) -> bool:
        self._record("is_pr_merged", (issue_ref, unit_attempt_key), {"repo": repo, "branch": branch, "pr_id": pr_id})
        return True

    def close_pr(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        repo: str | None = None,
        pr_id: str | None = None,
        branch: str | None = None,
        reason: str = "",
    ) -> ClosePrResult:
        self._record("close_pr", (issue_ref, unit_attempt_key), {"repo": repo, "pr_id": pr_id, "branch": branch, "reason": reason})
        return ClosePrResult(closed=True, status="closed", pr_id=pr_id or "", repo=repo or "", detail=self.name)

    def carry_over_pr(
        self,
        issue_ref: str,
        from_ua_key: str,
        to_ua_key: str,
        *,
        repo: str | None = None,
        branch: str | None = None,
    ) -> dict[str, Any] | None:
        self._record("carry_over_pr", (issue_ref, from_ua_key, to_ua_key), {"repo": repo, "branch": branch})
        return {"adapter": self.name, "repo": repo, "branch": branch}

    def inspect_baseline_integrity(
        self,
        repo: str,
        baseline_branch: str,
        *,
        anchor_sha: str | None = None,
        expected_commits: Any = (),
        expected_landed_commits: Any = (),
        require_anchor: bool = True,
        target_ref: str | None = None,
        base_branch: str | None = None, release_branch: str | None = None,
    ) -> dict[str, Any]:
        self._record(
            "inspect_baseline_integrity",
            (repo, baseline_branch),
            {
                "anchor_sha": anchor_sha,
                "expected_commits": tuple(expected_commits),
                "expected_landed_commits": tuple(expected_landed_commits),
                "require_anchor": require_anchor,
                "target_ref": target_ref,
            },
        )
        return {"adapter": self.name, "ok": True, "repo": repo}

    def inspect_mainline_landing(
        self,
        repo: str,
        baseline_branch: str,
        *,
        anchor_sha: str | None = None,
        required_stage_commits: Any = (),
        latest_stage_merged_at: str | None = None,
        expected_baseline_tip: str | None = None,
        target_branch: str | None = None,
    ) -> dict[str, Any]:
        self._record(
            "inspect_mainline_landing",
            (repo, baseline_branch),
            {
                "anchor_sha": anchor_sha,
                "required_stage_commits": tuple(required_stage_commits),
                "latest_stage_merged_at": latest_stage_merged_at,
                "expected_baseline_tip": expected_baseline_tip,
            },
        )
        return {"adapter": self.name, "ok": True, "repo": repo, "landed": True}


def _make_target(repo: str, forge: str, host: str, owner: str | None) -> RepoTargetConfig:
    return RepoTargetConfig(repo=repo, forge=forge, host=host, scheme="https", owner=owner, repo_config={})  # type: ignore[arg-type]


class TestMultiRepoForgeDelegation(unittest.TestCase):
    def test_multi_repo_forge_has_no_undefined_self_attributes(self) -> None:
        src = inspect.getsource(MultiRepoForge)
        tree = ast.parse(src)
        cls_node = tree.body[0]
        assert isinstance(cls_node, ast.ClassDef)

        defined: set[str] = set(MultiRepoForge.__dict__.keys())
        for node in ast.walk(cls_node):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self":
                        defined.add(target.attr)
            elif isinstance(node, ast.AnnAssign):
                target = node.target
                if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self":
                    defined.add(target.attr)

        referenced: set[str] = set()
        for node in ast.walk(cls_node):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self":
                referenced.add(node.attr)

        self.assertEqual(sorted(referenced - defined), [])

    def test_all_forge_protocol_methods_single_and_multi_repo_delegation(self) -> None:
        proto_methods = {
            name
            for name, val in Forge.__dict__.items()
            if callable(val) and not name.startswith("_")
        }
        exercised: set[str] = set()

        # 1) Single-repo MultiRepoForge (mirrors real GitHub single-repo runtime)
        single_adapter = _RecordingForgeAdapter("single-gh", owner="alice")
        single_repo = "Org/Drill"
        single_router = MultiRepoForge(
            main_repo=single_repo,
            default_adapter=single_adapter,  # type: ignore[arg-type]
            repo_adapters={single_repo: single_adapter},  # type: ignore[arg-type]
            repo_targets={single_repo: _make_target(single_repo, "github", "github.com", "alice")},
        )

        # Single-repo mainline flow: create_mainline_pr -> merge_mainline_pr -> inspect_mainline_landing
        s_created = single_router.create_mainline_pr(
            single_repo,
            head_branch="loop/Org+Drill-43-main",
            base_branch="main",
            title="[Loop] 合并主分支",
            body=f"Loop: {single_repo}#43",
        )
        self.assertEqual(s_created["adapter"], "single-gh")
        self.assertEqual(s_created["repo"], single_repo)
        self.assertEqual(s_created["pr"], f"{single_repo}#99")

        s_merged = single_router.merge_mainline_pr(
            f"{single_repo}#43",
            repo=single_repo,
            pr_id=f"{single_repo}#99",
            expected_head="a" * 40,
            expected_base_branch="main",
            allow_auto_merge=False,
            allow_merge_queue=False,
            merge_method="squash",
            confirm_cid=777,
        )
        self.assertTrue(s_merged.merged)
        self.assertEqual(s_merged.detail, "single-gh")

        s_landed = single_router.inspect_mainline_landing(
            single_repo,
            "loop/Org+Drill-43-main",
            anchor_sha="b" * 40,
            required_stage_commits=("c" * 40,),
            latest_stage_merged_at="2026-12-13T14:00:00Z",
            expected_baseline_tip="a" * 40,
        )
        self.assertEqual(s_landed["adapter"], "single-gh")
        self.assertTrue(s_landed["landed"])

        # 2) Multi-repo MultiRepoForge (GitHub main repo + GitLab sub-repo + unowned sub-repo)
        gh_main = _RecordingForgeAdapter("gh-main", owner="alice")
        gl_sub = _RecordingForgeAdapter("gl-sub", owner="bob")
        gl_unowned = _RecordingForgeAdapter("gl-unowned", owner="")
        main_repo = "Team/Main"
        sub_repo = "group/sub"
        unowned_repo = "group/unowned"
        router = MultiRepoForge(
            main_repo=main_repo,
            default_adapter=gh_main,  # type: ignore[arg-type]
            repo_adapters={
                main_repo: gh_main,  # type: ignore[arg-type]
                sub_repo: gl_sub,  # type: ignore[arg-type]
                unowned_repo: gl_unowned,  # type: ignore[arg-type]
            },
            repo_targets={
                main_repo: _make_target(main_repo, "github", "github.com", "alice"),
                sub_repo: _make_target(sub_repo, "gitlab", "gitlab.example.local", "bob"),
                unowned_repo: _make_target(unowned_repo, "gitlab", "gitlab.example.local", None),
            },
            unowned_cross_repos=[unowned_repo],
        )

        # Exercise every Forge Protocol method and record coverage
        router.refresh()
        exercised.add("refresh")
        self.assertEqual([c[0] for c in gh_main.calls[-1:]], ["refresh"])
        self.assertEqual([c[0] for c in gl_sub.calls[-1:]], ["refresh"])
        self.assertEqual([c[0] for c in gl_unowned.calls[-1:]], ["refresh"])

        self.assertEqual(router.create_issue(main_repo, "T", "B", "alice", labels=["loop"])["adapter"], "gh-main")
        exercised.add("create_issue")

        self.assertEqual(router.get_issue(f"{main_repo}#1")["adapter"], "gh-main")
        exercised.add("get_issue")

        listed = router.list_loop_issues([main_repo, sub_repo.upper(), unowned_repo.upper()], "alice", include_ended=True, include_comments=False)
        self.assertEqual(gl_sub.calls[-1][1], ([sub_repo], "bob"))
        self.assertFalse(any(call[0] == "list_loop_issues_by_state" for call in gl_unowned.calls))
        with self.assertRaises(ForgeAuthError):
            router.add_comment(f"{unowned_repo.upper()}#1", "blocked")
        exercised.add("list_loop_issues")
        router.list_loop_issues_by_state([sub_repo.upper(), unowned_repo], "alice", state="closed",
                                         updated_since="2026-01-01T08:00:00+08:00", include_comments=False)
        exercised.add("list_loop_issues_by_state")
        self.assertEqual(gl_sub.calls[-1], ("list_loop_issues_by_state", ([sub_repo], "bob"), {
            "state": "closed", "updated_since": "2026-01-01T00:00:00Z", "include_ended": False, "include_comments": False,
        }))
        self.assertFalse(any(call[0] == "list_loop_issues_by_state" for call in gl_unowned.calls))
        self.assertEqual([(item["adapter"], item["repo"]) for item in listed], [("gh-main", main_repo), ("gl-sub", sub_repo)])

        self.assertEqual(router.add_comment(f"{main_repo}#1", "hi", author="alice", created_at="2026-12-13T00:00:00Z")["adapter"], "gh-main")
        exercised.add("add_comment")

        self.assertEqual(router.update_comment(f"{main_repo}#1", 101, "updated")["adapter"], "gh-main")
        exercised.add("update_comment")

        self.assertEqual(router.update_issue(f"{main_repo}#1", body="b", labels=["loop"], state="open")["adapter"], "gh-main")
        exercised.add("update_issue")

        self.assertEqual(router.find_prs(sub_repo, head_branch="h", base_branch="b", state="open")[0]["adapter"], "gl-sub")
        exercised.add("find_prs")

        self.assertTrue(router.ensure_baseline_branch(sub_repo, "loop/Team+Main-1-main", base_branch="dev/v1"))
        exercised.add("ensure_baseline_branch")
        result = router.ensure_baseline_branch_result(sub_repo, "loop/Team+Main-1-main", base_branch="dev/v1")
        self.assertEqual(result.sha, "a" * 40)
        exercised.add("ensure_baseline_branch_result")
        self.assertEqual(gl_sub.calls[-1], ("ensure_baseline_branch_result", (sub_repo, "loop/Team+Main-1-main"), {"base_branch": "dev/v1"}))
        self.assertEqual(router.get_branch_head(sub_repo, "dev/v1"), "a" * 40)
        exercised.add("get_branch_head")
        self.assertEqual(gl_sub.calls[-1], ("get_branch_head", (sub_repo, "dev/v1"), {}))

        merge_args = dict(source_branch="loop/Team+Main-1-main", test_branch="qa/v1", expected_source_sha="a" * 40)
        self.assertEqual(router.merge_branch_to_test(sub_repo, **merge_args), "gl-sub")
        self.assertEqual(gl_sub.calls[-1], ("merge_branch_to_test", (sub_repo,), merge_args))
        for bad_repo in (unowned_repo, "evil/unknown"):
            with self.assertRaises(ForgeAuthError):
                router.merge_branch_to_test(bad_repo, **merge_args)
        exercised.add("merge_branch_to_test")

        pr_res = router.create_pr(sub_repo, head_branch="loopwork/Team+Main-1-3.1-r1", base_branch="loop/Team+Main-1-main", title="t", body="Loop: Team/Main#1")
        exercised.add("create_pr")
        self.assertEqual(pr_res["adapter"], "gl-sub")

        self.assertEqual(router.get_pr(f"{main_repo}#1", "3.1#1", repo=sub_repo, branch="h", base_branch="b", pr_id=f"{sub_repo}!1")["adapter"], "gl-sub")
        exercised.add("get_pr")

        ci_ok, _, ci_detail = router.check_pr_required_ci(f"{main_repo}#1", "3.1#1", repo=sub_repo, branch="h", pr_id=f"{sub_repo}!1", allow_no_ci=False)
        exercised.add("check_pr_required_ci")
        verdict = router.check_pr_required_ci_verdict(
            f"{main_repo}#1", "3.1#1", repo=sub_repo, branch="h", pr_id=f"{sub_repo}!1", allow_no_ci=False,
        )
        self.assertEqual(verdict.detail, "gl-sub:ok")
        self.assertIs(gl_sub.calls[-1][2]["allow_no_ci"], False)
        exercised.add("check_pr_required_ci_verdict")
        self.assertTrue(ci_ok)
        self.assertEqual(ci_detail, "gl-sub:ok")

        # Mainline PR creation on BOTH main repo and sub-repo
        m_main = router.create_mainline_pr(main_repo, head_branch="loop/Team+Main-1-main", base_branch="main", title="M1", body=f"Loop: {main_repo}#1")
        m_sub = router.create_mainline_pr(sub_repo, head_branch="loop/Team+Main-1-main", base_branch="main", title="M2", body=f"Loop: {main_repo}#1")
        exercised.add("create_mainline_pr")
        self.assertEqual(m_main["adapter"], "gh-main")
        self.assertEqual(m_sub["adapter"], "gl-sub")
        self.assertEqual(gl_sub.calls[-1][1], (sub_repo,))

        # Windows case-insensitive canonicalization on create_mainline_pr
        with mock.patch("xxn_lite_loop.forge_factory.os.name", "nt"):
            m_win = router.create_mainline_pr("team/main", head_branch="loop/Team+Main-1-main", base_branch="main", title="Win", body=f"Loop: {main_repo}#1")
        self.assertEqual(m_win["adapter"], "gh-main")
        self.assertEqual(m_win["repo"], main_repo)

        # Reject unregistered repo and unowned cross-repo on create_mainline_pr (zero adapter calls)
        gh_len, gl_u_len = len(gh_main.calls), len(gl_unowned.calls)
        with self.assertRaises(ForgeAuthError):
            router.create_mainline_pr("evil/unknown", head_branch="loop/x", base_branch="main", title="Bad", body="")
        with self.assertRaises(ForgeAuthError):
            router.create_mainline_pr(unowned_repo, head_branch="loop/x", base_branch="main", title="Unowned", body="")
        self.assertEqual(len(gh_main.calls), gh_len)
        self.assertEqual(len(gl_unowned.calls), gl_u_len)

        # Mainline PR merge on BOTH main repo and sub-repo + unowned rejection
        mm_main = router.merge_mainline_pr(
            f"{main_repo}#1",
            repo=main_repo,
            pr_id=f"{main_repo}#99",
            expected_head="1" * 40,
            expected_base_branch="main",
            merge_method="squash",
            confirm_cid=10,
        )
        mm_sub = router.merge_mainline_pr(
            f"{main_repo}#1",
            repo=sub_repo,
            pr_id=f"{sub_repo}!99",
            expected_head="2" * 40,
            expected_base_branch="main",
            merge_method="squash",
            confirm_cid=11,
        )
        exercised.add("merge_mainline_pr")
        self.assertEqual(mm_main.detail, "gh-main")
        self.assertEqual(mm_sub.detail, "gl-sub")
        with self.assertRaises(ForgeAuthError):
            router.merge_mainline_pr(
                f"{main_repo}#1",
                repo=unowned_repo,
                pr_id=f"{unowned_repo}!9",
                expected_head="3" * 40,
                expected_base_branch="main",
            )

        self.assertEqual(
            router.merge_pr(
                f"{main_repo}#1",
                "3.1#1",
                repo=sub_repo,
                pr_id=f"{sub_repo}!1",
                expected_head="4" * 40,
                expected_base_branch="loop/Team+Main-1-main",
                merge_method="squash",
            ).detail,
            "gl-sub",
        )
        exercised.add("merge_pr")
        self.assertEqual(router.inspect_unmerged_default_branch_ancestor(
            sub_repo, head_sha="4" * 40, base_branch="loop/Team+Main-1-main",
        )["adapter"], "gl-sub")
        exercised.add("inspect_unmerged_default_branch_ancestor")

        self.assertTrue(router.is_pr_merged(f"{main_repo}#1", "3.1#1", repo=sub_repo, branch="h", pr_id=f"{sub_repo}!1"))
        exercised.add("is_pr_merged")

        self.assertEqual(router.close_pr(f"{main_repo}#1", "3.1#1", repo=sub_repo, pr_id=f"{sub_repo}!1", reason="superseded").detail, "gl-sub")
        exercised.add("close_pr")

        self.assertEqual(router.carry_over_pr(f"{main_repo}#1", "3.1#1", "3.1#2", repo=sub_repo, branch="h")["adapter"], "gl-sub")  # type: ignore[index]
        exercised.add("carry_over_pr")

        self.assertEqual(
            router.inspect_baseline_integrity(sub_repo, "loop/Team+Main-1-main", anchor_sha="5" * 40, expected_commits=("6" * 40,))["adapter"],
            "gl-sub",
        )
        exercised.add("inspect_baseline_integrity")

        # Mainline landing inspection on BOTH main repo and sub-repo
        land_main = router.inspect_mainline_landing(main_repo, "loop/Team+Main-1-main", anchor_sha="5" * 40, required_stage_commits=("6" * 40,), expected_baseline_tip="7" * 40)
        land_sub = router.inspect_mainline_landing(sub_repo, "loop/Team+Main-1-main", anchor_sha="5" * 40, required_stage_commits=("6" * 40,), expected_baseline_tip="8" * 40)
        exercised.add("inspect_mainline_landing")
        self.assertEqual(land_main["adapter"], "gh-main")
        self.assertEqual(land_sub["adapter"], "gl-sub")

        # update_mainline_pr_branch delegates to main & sub repo adapters respectively
        upd_main = router.update_mainline_pr_branch(main_repo, f"{main_repo}#99", expected_head="4" * 40, expected_base_branch="main")
        upd_sub = router.update_mainline_pr_branch(sub_repo, f"{sub_repo}!99", expected_head="4" * 40, expected_base_branch="main")
        exercised.add("update_mainline_pr_branch")
        self.assertEqual(upd_main["adapter"], "gh-main")
        self.assertEqual(upd_sub["adapter"], "gl-sub")

        # Guard against future Forge Protocol additions escaping delegation tests
        self.assertEqual(exercised, proto_methods)

    def test_create_multi_repo_forge_single_github_repo_create_mainline_pr_end_to_end(self) -> None:
        """Exact #147 Phase 6 repro: create_multi_repo_forge(github single repo) -> create_mainline_pr."""
        repo = "xxn971205/xxn-loop-drill"
        head_sha = "2" * 40

        def runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            args = list(cmd)
            joined = " ".join(args)
            if "api" in args and f"repos/{repo}/pulls" in joined and "-X" in args and "POST" in args:
                return subprocess.CompletedProcess(
                    args,
                    0,
                    stdout=_http_bytes(
                        201,
                        "Created",
                        {
                            "number": 45,
                            "state": "open",
                            "draft": False,
                            "html_url": f"https://github.com/{repo}/pull/45",
                            "title": "[Loop] 合并主分支",
                            "body": f"Loop: {repo}#43",
                            "head": {"ref": "loop/xxn971205+xxn-loop-drill-43-main", "sha": head_sha, "repo": {"full_name": repo, "fork": False}},
                            "base": {"ref": "main", "repo": {"full_name": repo}},
                            "user": {"login": "xxn971205"},
                        },
                    ),
                    stderr=b"",
                )
            if "api" in args and f"repos/{repo}" in joined and "/pulls" not in joined:
                return subprocess.CompletedProcess(
                    args, 0, stdout=_http_bytes(200, "OK", {"full_name": repo, "default_branch": "main"}), stderr=b""
                )
            if "api" in args and "user" in args:
                return subprocess.CompletedProcess(
                    args, 0, stdout=_http_bytes(200, "OK", {"login": "xxn971205"}), stderr=b""
                )
            raise AssertionError(f"unexpected gh invocation: {args}")

        router, resolved_owner = create_multi_repo_forge(
            {"forge": "github", "owner": "xxn971205", "repos": [repo]},
            default_forge="github",
            runner=runner,
            base_env={"GH_TOKEN": "ghp_dummy_token"},
        )
        self.assertEqual(resolved_owner, "xxn971205")

        created = router.create_mainline_pr(
            repo,
            head_branch="loop/xxn971205+xxn-loop-drill-43-main",
            base_branch="main",
            title="[Loop] 合并主分支",
            body=f"Loop: {repo}#43",
        )
        self.assertEqual(created["pr"], f"{repo}#45")
        self.assertEqual(created["repo"], repo)
        self.assertEqual(created["head"], head_sha)
        self.assertEqual(created["base_branch"], "main")


if __name__ == "__main__":
    unittest.main()
