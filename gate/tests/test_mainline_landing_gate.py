"""Unit tests for Phase 3 PR 3A: D1-A mainline landing gate, B03 landed_sha split,
deleted-baseline target_ref integrity verification, and MergeWitnessStore metadata preservation.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop.baseline_integrity import (  # noqa: E402
    BaselineAnchorStore,
    evaluate_issue_baseline_integrity,
)
from xxn_lite_loop.engine import (  # noqa: E402
    check_d1_completion_conditions,
    evaluate_issue,
    fold_issue,
)
from xxn_lite_loop.forge_factory import create_multi_repo_forge  # noqa: E402
from xxn_lite_loop.forge_github import GitHubForge  # noqa: E402
from xxn_lite_loop.forge_gitlab import GitLabForge  # noqa: E402
from xxn_lite_loop.pr_hydration import MergeWitnessStore, hydrate_issue_prs  # noqa: E402
from xxn_lite_loop.schema import render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402

OWNER = "alice"
REPO = "org/app"
SEC_REPO = "org/web"
GL_REPO = "org/group/service"


def _make_fake_http_runner(routes: dict[str, tuple[int, Any, dict[str, str]]]):
    calls: list[str] = []
    lock = threading.Lock()

    def _runner(argv: list[str], **kwargs: Any):
        del kwargs
        endpoint = argv[-1]
        with lock:
            calls.append(endpoint)
        if endpoint in routes:
            status, body, hdrs = routes[endpoint]
        else:
            status, body, hdrs = 404, {"message": f"not found: {endpoint}"}, {}
        header_lines = [f"HTTP/1.1 {status} {'OK' if status < 400 else 'ERR'}", "Content-Type: application/json"]
        for k, v in hdrs.items():
            header_lines.append(f"{k}: {v}")
        raw = ("\r\n".join(header_lines) + "\r\n\r\n").encode("utf-8") + json.dumps(body).encode("utf-8")
        return subprocess.CompletedProcess(argv, 0 if status < 400 else 1, stdout=raw, stderr=b"")

    return _runner, calls


class TestB03LandedSplitAndDeletedBaselineTargetRef(unittest.TestCase):
    def test_github_squash_rebase_split_and_dangling_landed_commit_rejected(self) -> None:
        baseline = "loop/org+app-1-main"
        anchor = "a" * 40
        src_head = "1" * 40
        landed_sq = "2" * 40
        dangling_landed = "3" * 40

        # 1) Squash/Rebase positive: source head is NOT in baseline compare, landed_sq IS in baseline compare.
        routes_ok = {
            f"repos/{REPO}/compare/{anchor}...{quote(baseline, safe='')}": (
                200,
                {"status": "ahead", "ahead_by": 1, "total_commits": 1, "commits": [{"sha": landed_sq}]},
                {},
            ),
            f"repos/{REPO}/commits/{landed_sq}/pulls?per_page=100": (
                200,
                [{
                    "number": 10,
                    "merged_at": "2026-01-01T00:00:00Z",
                    "head": {"repo": {"full_name": REPO}},
                    "base": {"ref": baseline, "repo": {"full_name": REPO}},
                }],
                {},
            ),
            f"repos/{REPO}/commits/{src_head}": (200, {"sha": src_head}, {}),
        }
        runner, _ = _make_fake_http_runner(routes_ok)
        gh = GitHubForge(owner=OWNER, pinned_token="tok", runner=runner)
        res = gh.inspect_baseline_integrity(
            REPO,
            baseline,
            anchor_sha=anchor,
            expected_commits=(src_head,),
            expected_landed_commits=(landed_sq,),
        )
        self.assertEqual(res["status"], "ok", res)
        self.assertEqual(res["missing_expected_commits"], [])

        # 2) Negative (B03): dangling landed commit exists via GET /commits/{sha} (200)
        #    but is NOT reachable from baseline (compare returns diverged) -> MUST be mismatch!
        routes_dangling = {
            **routes_ok,
            f"repos/{REPO}/commits/{dangling_landed}": (200, {"sha": dangling_landed}, {}),
            f"repos/{REPO}/compare/{quote(baseline, safe='')}...{dangling_landed}": (
                200,
                {"status": "diverged", "ahead_by": 1, "total_commits": 1, "commits": [{"sha": dangling_landed}]},
                {},
            ),
        }
        runner_d, calls_d = _make_fake_http_runner(routes_dangling)
        gh_d = GitHubForge(owner=OWNER, pinned_token="tok", runner=runner_d)
        res_d = gh_d.inspect_baseline_integrity(
            REPO,
            baseline,
            anchor_sha=anchor,
            expected_commits=(src_head,),
            expected_landed_commits=(dangling_landed,),
        )
        self.assertEqual(res_d["status"], "mismatch", res_d)
        self.assertEqual(res_d["missing_expected_commits"], [dangling_landed])
        self.assertIn(f"repos/{REPO}/compare/{quote(baseline, safe='')}...{dangling_landed}", calls_d)
        self.assertNotIn(f"repos/{REPO}/commits/{dangling_landed}", calls_d)

        # 3) Deleted baseline with valid immutable 40-char target_ref -> passes anchor...target_ref!
        routes_deleted = {
            f"repos/{REPO}/compare/{anchor}...{landed_sq}": (
                200,
                {"status": "ahead", "ahead_by": 1, "total_commits": 1, "commits": [{"sha": landed_sq}]},
                {},
            ),
            f"repos/{REPO}/commits/{landed_sq}/pulls?per_page=100": routes_ok[
                f"repos/{REPO}/commits/{landed_sq}/pulls?per_page=100"
            ],
        }
        runner_del, _ = _make_fake_http_runner(routes_deleted)
        gh_del = GitHubForge(owner=OWNER, pinned_token="tok", runner=runner_del)
        res_del_ok = gh_del.inspect_baseline_integrity(
            REPO,
            baseline,
            anchor_sha=anchor,
            expected_landed_commits=(landed_sq,),
            target_ref=landed_sq,
        )
        self.assertEqual(res_del_ok["status"], "ok", res_del_ok)
        # Ordinary 404 without target_ref fails closed
        res_del_404 = gh_del.inspect_baseline_integrity(REPO, baseline, anchor_sha=anchor)
        self.assertEqual(res_del_404["status"], "unavailable", res_del_404)
        # Invalid target_ref (non-40-char SHA) fails closed
        for bad_ref in ("main", "loop/other", "a" * 39, "z" * 40):
            res_bad_ref = gh_del.inspect_baseline_integrity(
                REPO, baseline, anchor_sha=anchor, target_ref=bad_ref
            )
            self.assertEqual(res_bad_ref["status"], "unavailable", (bad_ref, res_bad_ref))

    def test_gitlab_target_ref_and_dangling_landed_commit_rejected(self) -> None:
        baseline = "loop/org+group+service-1-main"
        enc = quote(GL_REPO, safe="")
        anchor = "a" * 40
        landed_sq = "b" * 40
        dangling = "c" * 40

        routes = {
            f"projects/{enc}/repository/compare?from={anchor}&to={landed_sq}": (
                200,
                {"commits": [{"id": landed_sq}], "compare_timeout": False, "truncated": False, "compare_same_ref": False},
                {},
            ),
            f"projects/{enc}/repository/compare?from={landed_sq}&to={anchor}": (
                200,
                {"commits": [], "compare_timeout": False, "truncated": False, "compare_same_ref": False},
                {},
            ),
            f"projects/{enc}/repository/commits/{landed_sq}/merge_requests?per_page=100": (
                200,
                [{"iid": 5, "state": "merged", "target_branch": baseline, "source_project_id": 1, "target_project_id": 1}],
                {},
            ),
            f"projects/{enc}/repository/compare?from={landed_sq}&to={dangling}": (
                200,
                {"commits": [{"id": dangling}], "compare_timeout": False, "truncated": False},
                {},
            ),
            f"projects/{enc}/repository/commits/{dangling}": (200, {"id": dangling}, {}),
        }
        runner, _ = _make_fake_http_runner(routes)
        gl = GitLabForge(owner=OWNER, pinned_token="tok", runner=runner)

        res_ok = gl.inspect_baseline_integrity(
            GL_REPO, baseline, anchor_sha=anchor, expected_landed_commits=(landed_sq,), target_ref=landed_sq
        )
        self.assertEqual(res_ok["status"], "ok", res_ok)

        res_miss = gl.inspect_baseline_integrity(
            GL_REPO, baseline, anchor_sha=anchor, expected_landed_commits=(dangling,), target_ref=landed_sq
        )
        self.assertEqual(res_miss["status"], "mismatch", res_miss)
        self.assertEqual(res_miss["missing_expected_commits"], [dangling])

        # GitLab compare timeout during landed reachability check -> unavailable fail-closed
        routes_to = {
            **routes,
            f"projects/{enc}/repository/compare?from={landed_sq}&to={dangling}": (
                200,
                {"commits": [], "compare_timeout": True, "truncated": False},
                {},
            ),
        }
        runner_to, _ = _make_fake_http_runner(routes_to)
        res_to = GitLabForge(owner=OWNER, pinned_token="tok", runner=runner_to).inspect_baseline_integrity(
            GL_REPO, baseline, anchor_sha=anchor, expected_landed_commits=(dangling,), target_ref=landed_sq
        )
        self.assertEqual(res_to["status"], "unavailable", res_to)
        self.assertTrue(res_to["truncated"])


class TestMainlineLandingProbesGitHubAndGitLab(unittest.TestCase):
    def test_github_mainline_landing_paths_deleted_baseline_cold_machine_and_direct_merge(self) -> None:
        baseline = "loop/org+app-1-main"
        anchor = "a" * 40
        stage_sha = "b" * 40
        tip_sha = "c" * 40
        other_tip = "d" * 40
        landed_main = "e" * 40
        pulls_ep = (
            f"repos/{REPO}/pulls?state=closed&base=main&head={quote(f'org:{baseline}', safe='')}&per_page=100"
        )

        # 1) Deleted baseline + trusted expected_baseline_tip: exact match passes, mismatch fails closed
        routes_del = {
            f"repos/{REPO}": (200, {"default_branch": "main"}, {}),
            f"repos/{REPO}/branches/{quote(baseline, safe='')}": (404, {"message": "Branch not found"}, {}),
            pulls_ep: (
                200,
                [{
                    "number": 55,
                    "merged_at": "2026-01-02T00:00:00Z",
                    "merge_commit_sha": landed_main,
                    "head": {"ref": baseline, "sha": tip_sha, "repo": {"full_name": REPO}},
                    "base": {"ref": "main", "repo": {"full_name": REPO}},
                }],
                {},
            ),
            f"repos/{REPO}/compare/{tip_sha}...{stage_sha}": (
                200,
                {"status": "behind", "ahead_by": 0, "total_commits": 0, "commits": []},
                {},
            ),
            f"repos/{REPO}/compare/main...{landed_main}": (
                200,
                {"status": "identical", "ahead_by": 0, "total_commits": 0, "commits": []},
                {},
            ),
        }
        runner, _ = _make_fake_http_runner(routes_del)
        gh = GitHubForge(owner=OWNER, pinned_token="tok", runner=runner)

        ok_exact = gh.inspect_mainline_landing(
            REPO,
            baseline,
            anchor_sha=anchor,
            required_stage_commits=(stage_sha,),
            latest_stage_merged_at="2026-01-01T00:00:00Z",
            expected_baseline_tip=tip_sha,
        )
        self.assertTrue(ok_exact["verified"], ok_exact)
        self.assertEqual(ok_exact["method"], "pr")
        self.assertTrue(ok_exact["baseline_deleted"])
        self.assertEqual(ok_exact["verified_baseline_tip"], tip_sha)

        bad_tip = gh.inspect_mainline_landing(
            REPO,
            baseline,
            anchor_sha=anchor,
            required_stage_commits=(stage_sha,),
            latest_stage_merged_at="2026-01-01T00:00:00Z",
            expected_baseline_tip=other_tip,
        )
        self.assertFalse(bad_tip["verified"], bad_tip)

        # 2) Cold machine (no expected_baseline_tip): requires merged_at >= latest_stage_merged_at
        ok_cold = gh.inspect_mainline_landing(
            REPO,
            baseline,
            anchor_sha=anchor,
            required_stage_commits=(stage_sha,),
            latest_stage_merged_at="2026-01-01T00:00:00Z",
            expected_baseline_tip=None,
        )
        self.assertTrue(ok_cold["verified"], ok_cold)

        stale_cold = gh.inspect_mainline_landing(
            REPO,
            baseline,
            anchor_sha=anchor,
            required_stage_commits=(stage_sha,),
            latest_stage_merged_at="2026-01-03T00:00:00Z",
            expected_baseline_tip=None,
        )
        self.assertFalse(stale_cold["verified"], stale_cold)

        # 3) Path 2 direct manual merge (live baseline, no matching PR, tip is ancestor of main)
        routes_direct = {
            f"repos/{REPO}": (200, {"default_branch": "main"}, {}),
            f"repos/{REPO}/branches/{quote(baseline, safe='')}": (200, {"commit": {"sha": tip_sha}}, {}),
            pulls_ep: (200, [], {}),
            f"repos/{REPO}/compare/{tip_sha}...{stage_sha}": (
                200,
                {"status": "behind", "ahead_by": 0, "total_commits": 0, "commits": []},
                {},
            ),
            f"repos/{REPO}/compare/main...{tip_sha}": (
                200,
                {"status": "behind", "ahead_by": 0, "total_commits": 0, "commits": []},
                {},
            ),
            f"repos/{REPO}/compare/{tip_sha}...{anchor}": (
                200,
                {"status": "behind", "ahead_by": 0, "total_commits": 0, "commits": []},
                {},
            ),
        }
        runner_dir, _ = _make_fake_http_runner(routes_direct)
        res_dir = GitHubForge(owner=OWNER, pinned_token="tok", runner=runner_dir).inspect_mainline_landing(
            REPO, baseline, anchor_sha=anchor, required_stage_commits=(stage_sha,)
        )
        self.assertTrue(res_dir["verified"], res_dir)
        self.assertEqual(res_dir["method"], "direct_ancestry")

        # Local `git merge --squash` without PR: tip is NOT ancestor of main -> Fail-Closed!
        routes_local_sq = {
            **routes_direct,
            f"repos/{REPO}/compare/main...{tip_sha}": (
                200,
                {"status": "diverged", "ahead_by": 1, "total_commits": 1, "commits": [{"sha": tip_sha}]},
                {},
            ),
        }
        runner_lsq, _ = _make_fake_http_runner(routes_local_sq)
        res_lsq = GitHubForge(owner=OWNER, pinned_token="tok", runner=runner_lsq).inspect_mainline_landing(
            REPO, baseline, anchor_sha=anchor, required_stage_commits=(stage_sha,)
        )
        self.assertFalse(res_lsq["verified"], res_lsq)

    def test_gitlab_mainline_landing_squash_ff_timeout_and_multirepo(self) -> None:
        baseline = "loop/org+group+service-1-main"
        enc = quote(GL_REPO, safe="")
        anchor = "a" * 40
        stage_sha = "b" * 40
        tip_sha = "c" * 40
        sq_sha = "d" * 40
        mrs_ep = (
            f"projects/{enc}/merge_requests?state=merged"
            f"&source_branch={quote(baseline, safe='')}&target_branch=main&per_page=100"
        )

        # 1) GitLab squash=True requires squash_commit_sha & non-timeout compare + commit verification
        base_routes = {
            f"projects/{enc}": (200, {"id": 9, "default_branch": "main"}, {}),
            f"projects/{enc}/repository/branches/{quote(baseline, safe='')}": (200, {"commit": {"id": tip_sha}}, {}),
            f"projects/{enc}/repository/compare?from={tip_sha}&to={stage_sha}": (
                200,
                {"commits": [], "compare_timeout": False, "truncated": False},
                {},
            ),
            f"projects/{enc}/repository/commits/{stage_sha}": (200, {"id": stage_sha}, {}),
            f"projects/{enc}/repository/compare?from=main&to={sq_sha}": (
                200,
                {"commits": [], "compare_timeout": False, "truncated": False},
                {},
            ),
            f"projects/{enc}/repository/commits/{sq_sha}": (200, {"id": sq_sha}, {}),
            mrs_ep: (
                200,
                [{
                    "iid": 21,
                    "state": "merged",
                    "source_branch": baseline,
                    "target_branch": "main",
                    "source_project_id": 9,
                    "target_project_id": 9,
                    "sha": tip_sha,
                    "squash": True,
                    "squash_commit_sha": sq_sha,
                    "merge_commit_sha": None,
                    "merged_at": "2026-01-02T00:00:00Z",
                }],
                {},
            ),
        }
        runner, _ = _make_fake_http_runner(base_routes)
        gl = GitLabForge(owner=OWNER, pinned_token="tok", runner=runner)
        res_sq = gl.inspect_mainline_landing(
            GL_REPO, baseline, anchor_sha=anchor, required_stage_commits=(stage_sha,)
        )
        self.assertTrue(res_sq["verified"], res_sq)
        self.assertEqual(res_sq["verified_landed_sha"], sq_sha)

        # MultiRepoForge routes inspect_mainline_landing to GitLab adapter
        router, _ = create_multi_repo_forge(
            {"owner": OWNER, "repos": [GL_REPO], "repos_config": {GL_REPO: {"forge": "gitlab", "host": "gitlab.com"}}},
            default_forge="gitlab",
            runner=runner,
            base_env={"GITLAB_TOKEN": "tok"},
        )
        routed = router.inspect_mainline_landing(
            GL_REPO, baseline, anchor_sha=anchor, required_stage_commits=(stage_sha,)
        )
        self.assertTrue(routed["verified"], routed)

        # 2) GitLab squash=True with empty squash_commit_sha and empty merge_commit_sha MUST Fail-Closed if tip not on main
        routes_no_sq = {
            **base_routes,
            mrs_ep: (
                200,
                [{**base_routes[mrs_ep][1][0], "squash_commit_sha": None, "merge_commit_sha": None}],
                {},
            ),
        }
        runner_nsq, _ = _make_fake_http_runner(routes_no_sq)
        res_nsq = GitLabForge(owner=OWNER, pinned_token="tok", runner=runner_nsq).inspect_mainline_landing(
            GL_REPO, baseline, anchor_sha=anchor, required_stage_commits=(stage_sha,)
        )
        self.assertFalse(res_nsq["verified"], res_nsq)

        # 2b) TE-4: GitLab squash=True with empty squash_commit_sha safely falls back to 40-char merge_commit_sha
        mg_sha = "e" * 40
        routes_sq_fallback_mg = {
            **base_routes,
            mrs_ep: (
                200,
                [{**base_routes[mrs_ep][1][0], "squash": True, "squash_commit_sha": None, "merge_commit_sha": mg_sha}],
                {},
            ),
            f"projects/{enc}/repository/compare?from=main&to={mg_sha}": (
                200,
                {"commits": [], "compare_timeout": False, "truncated": False},
                {},
            ),
            f"projects/{enc}/repository/commits/{mg_sha}": (200, {"id": mg_sha}, {}),
        }
        runner_sq_mg, _ = _make_fake_http_runner(routes_sq_fallback_mg)
        res_sq_mg = GitLabForge(owner=OWNER, pinned_token="tok", runner=runner_sq_mg).inspect_mainline_landing(
            GL_REPO, baseline, anchor_sha=anchor, required_stage_commits=(stage_sha,)
        )
        self.assertTrue(res_sq_mg["verified"], res_sq_mg)
        self.assertEqual(res_sq_mg["verified_landed_sha"], mg_sha)

        # 2c) TE-4: When both squash_commit_sha and merge_commit_sha are valid 40-char SHAs, squash_commit_sha wins
        routes_sq_priority = {
            **routes_sq_fallback_mg,
            mrs_ep: (
                200,
                [{**base_routes[mrs_ep][1][0], "squash": True, "squash_commit_sha": sq_sha, "merge_commit_sha": mg_sha}],
                {},
            ),
        }
        runner_sq_pri, _ = _make_fake_http_runner(routes_sq_priority)
        res_sq_pri = GitLabForge(owner=OWNER, pinned_token="tok", runner=runner_sq_pri).inspect_mainline_landing(
            GL_REPO, baseline, anchor_sha=anchor, required_stage_commits=(stage_sha,)
        )
        self.assertTrue(res_sq_pri["verified"], res_sq_pri)
        self.assertEqual(res_sq_pri["verified_landed_sha"], sq_sha)

        # 2d) TE-4: Non-empty invalid squash_commit_sha fails closed even if merge_commit_sha is valid
        routes_sq_bad = {
            **routes_sq_fallback_mg,
            mrs_ep: (
                200,
                [{**base_routes[mrs_ep][1][0], "squash": True, "squash_commit_sha": "short123", "merge_commit_sha": mg_sha}],
                {},
            ),
        }
        runner_sq_bad, _ = _make_fake_http_runner(routes_sq_bad)
        res_sq_bad = GitLabForge(owner=OWNER, pinned_token="tok", runner=runner_sq_bad).inspect_mainline_landing(
            GL_REPO, baseline, anchor_sha=anchor, required_stage_commits=(stage_sha,)
        )
        self.assertFalse(res_sq_bad["verified"], res_sq_bad)

        # 2e) TE-4: squash=True with both SHAs empty falls back to fast-forward ancestry check (passes iff pr_head on main)
        routes_sq_ff = {
            **base_routes,
            mrs_ep: (
                200,
                [{**base_routes[mrs_ep][1][0], "squash": True, "squash_commit_sha": None, "merge_commit_sha": None}],
                {},
            ),
            f"projects/{enc}/repository/compare?from=main&to={tip_sha}": (
                200,
                {"commits": [], "compare_timeout": False, "truncated": False},
                {},
            ),
            f"projects/{enc}/repository/commits/{tip_sha}": (200, {"id": tip_sha}, {}),
        }
        runner_sq_ff, _ = _make_fake_http_runner(routes_sq_ff)
        res_sq_ff = GitLabForge(owner=OWNER, pinned_token="tok", runner=runner_sq_ff).inspect_mainline_landing(
            GL_REPO, baseline, anchor_sha=anchor, required_stage_commits=(stage_sha,)
        )
        self.assertTrue(res_sq_ff["verified"], res_sq_ff)
        self.assertEqual(res_sq_ff["verified_landed_sha"], tip_sha)

        # 3) GitLab FF (squash=False, merge_commit_sha=None, squash_commit_sha=None) passes iff tip_sha on main
        routes_ff = {
            **base_routes,
            mrs_ep: (
                200,
                [{**base_routes[mrs_ep][1][0], "squash": False, "squash_commit_sha": None, "merge_commit_sha": None}],
                {},
            ),
            f"projects/{enc}/repository/compare?from=main&to={tip_sha}": (
                200,
                {"commits": [], "compare_timeout": False, "truncated": False},
                {},
            ),
            f"projects/{enc}/repository/commits/{tip_sha}": (200, {"id": tip_sha}, {}),
        }
        runner_ff, _ = _make_fake_http_runner(routes_ff)
        res_ff = GitLabForge(owner=OWNER, pinned_token="tok", runner=runner_ff).inspect_mainline_landing(
            GL_REPO, baseline, anchor_sha=anchor, required_stage_commits=(stage_sha,)
        )
        self.assertTrue(res_ff["verified"], res_ff)
        self.assertEqual(res_ff["verified_landed_sha"], tip_sha)

        # 4) GitLab compare_timeout=True on default reachability -> Fail-Closed!
        routes_to = {
            **base_routes,
            f"projects/{enc}/repository/compare?from=main&to={sq_sha}": (
                200,
                {"commits": [], "compare_timeout": True, "truncated": False},
                {},
            ),
        }
        runner_to, _ = _make_fake_http_runner(routes_to)
        res_to = GitLabForge(owner=OWNER, pinned_token="tok", runner=runner_to).inspect_mainline_landing(
            GL_REPO, baseline, anchor_sha=anchor, required_stage_commits=(stage_sha,)
        )
        self.assertFalse(res_to["verified"], res_to)


class TestWitnessPreservationHydrationTimingAndMultiRepoGate(unittest.TestCase):
    def test_merge_witness_store_preserves_fields_and_compat_loads_legacy(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            w_store = MergeWitnessStore(fallback_dir=Path(td))
            ref = f"{REPO}#1"
            # Legacy witness JSON without new optional fields loads cleanly
            legacy_path = w_store.path_for(ref, "3.1#1")
            legacy_path.parent.mkdir(parents=True, exist_ok=True)
            legacy_path.write_text(
                json.dumps(
                    {
                        "issue": ref,
                        "unit_attempt": "3.1#1",
                        "repo": REPO,
                        "pr_id": f"{REPO}#10",
                        "head": "1" * 40,
                        "base_branch": "loop/org+app-1-main",
                        "confirm_cid": 5,
                        "merged_at": None,
                        "recorded_at": "2026-01-01T00:00:00+00:00",
                    }
                ),
                encoding="utf-8",
            )
            loaded_legacy = w_store.load(ref, "3.1#1")
            self.assertIsNotNone(loaded_legacy)
            assert loaded_legacy is not None
            self.assertEqual(loaded_legacy["confirm_cid"], 5)

            # New witness saves & update_merged_at preserves landed_sha / baseline_tip_sha / merge_method / confirm_key
            w_store.save(
                ref,
                "3.2#1",
                repo=REPO,
                pr_id=f"{REPO}#11",
                head="2" * 40,
                base_branch="loop/org+app-1-main",
                confirm_cid=8,
                landed_sha="3" * 40,
                baseline_tip_sha="4" * 40,
                merge_method="squash",
                confirm_key="confirm:ask:合并进基线:3.2#1:deadbeef:22222222",
            )
            updated = w_store.update_merged_at(
                ref,
                "3.2#1",
                repo=REPO,
                pr_id=f"{REPO}#11",
                head="2" * 40,
                base_branch="loop/org+app-1-main",
                merged_at="2026-01-01T00:05:00Z",
            )
            self.assertIsNotNone(updated)
            assert updated is not None
            self.assertEqual(updated["merged_at"], "2026-01-01T00:05:00Z")
            self.assertEqual(updated["landed_sha"], "3" * 40)
            self.assertEqual(updated["baseline_tip_sha"], "4" * 40)
            self.assertEqual(updated["merge_method"], "squash")
            self.assertEqual(updated["confirm_key"], "confirm:ask:合并进基线:3.2#1:deadbeef:22222222")

    def test_stages_1_to_4_zero_mainline_calls_and_multirepo_fail_closed(self) -> None:
        self._verify_multirepo_landing()

    def test_track_mixed_targets_require_both_landings(self) -> None:
        self._verify_multirepo_landing("release/v1")

    def _verify_multirepo_landing(self, release: str = "main") -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            forge = FakeForge(root / "forge.json", default_author=OWNER)
            iss = forge.create_issue(REPO, "MultiRepo Mainline", "body", OWNER, labels=["loop"])
            ref = iss["ref"]
            baseline = "loop/org+app-1-main"
            anchor = "a" * 40
            landed_a = "1" * 40
            landed_b = "2" * 40
            main_a = "3" * 40
            main_b = "4" * 40

            for repo_slug, stage_sha in ((REPO, landed_a), (SEC_REPO, landed_b)):
                r_obj = forge._ensure_repo(repo_slug)
                r_obj["default_branch"] = "main"
                r_obj["mainline_enforced"] = True
                r_obj["branch_heads"] = {"main": anchor, baseline: stage_sha}
                r_obj["ancestry"] = {stage_sha: [anchor]}
                r_obj["baselines"] = {
                    baseline: {
                        "tip": stage_sha,
                        "commits": [{"sha": stage_sha, "via_pr": True, "base_branch": baseline}],
                        "require_anchor": True,
                    }
                }
            forge.data["repos"][REPO]["issues"]["1"]["baseline_anchors"] = {REPO: anchor, SEC_REPO: anchor}
            forge.save()

            def _add(rec: dict[str, Any], at: str) -> int:
                c = forge.add_comment(
                    ref,
                    render_record_comment("MultiRepo Mainline", {"v": 1, "at": at, **rec}, rec["kind"]),
                    author=OWNER,
                    created_at=at,
                )
                return int(c["id"])

            from xxn_lite_loop.schema import pr_token

            _add({"kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "owner": OWNER, "source": "用户", "repos": [REPO, SEC_REPO], "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"}}, "2026-01-01T00:00:01Z")
            tracks = {} if release == "main" else {"repo_tracks": {REPO: {
                "track": "stable", "base_branch": "main", "release_branch": release, "test_branch": None,
            }}}
            _add({**tracks, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "tier": "定型", "stages": [{"id": "3.1", "name": "A", "kind": "交付", "repo": REPO}, {"id": "3.2", "name": "B", "kind": "交付", "repo": SEC_REPO}, {"id": "5", "name": "上线", "kind": "上线准备"}], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关", "合并主分支": "开"}, "review_limit": 3, "retro": False}, "2026-01-01T00:00:02Z")
            _add({"kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on"}, "2026-01-01T00:00:03Z")
            for uid, rslug, lsha, prn in (("3.1", REPO, landed_a, 10), ("3.2", SEC_REPO, landed_b, 20)):
                pr_id = f"{rslug}#{prn}"
                src_head = "f" * 40
                _add({"kind": "brief", "key": f"brief:{uid}#1", "by": "调度", "stage": uid, "attempt": 1, "refs": [], "title": uid, "session": "阶段", "repo": rslug, "done_when": ["C1"]}, "2026-01-01T00:00:04Z")
                forge.set_pr(ref, f"{uid}#1", pr_id=pr_id, repo=rslug, head=src_head, base_branch=baseline, state="open", landed_sha=lsha, baseline_tip_sha=lsha)
                _add({"kind": "receipt", "key": f"receipt:{uid}#1", "by": "阶段", "stage": uid, "attempt": 1, "refs": [f"brief:{uid}#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}], "delivery_pr": {"pr": pr_id, "head": src_head}}, "2026-01-01T00:00:05Z")
                _add({"kind": "stopped", "key": f"stopped:brief:{uid}#1", "by": "调度", "stage": uid, "attempt": 1, "refs": [f"brief:{uid}#1"], "brief": f"brief:{uid}#1", "reason": "done"}, "2026-01-01T00:00:06Z")
                _add({"kind": "confirm", "key": f"confirm:自动:合并进基线:{uid}#1:{pr_token(pr_id)}:{src_head[:8]}", "by": "偏好", "stage": uid, "attempt": 1, "refs": [f"receipt:{uid}#1"], "decision": "同意", "pr": pr_id, "head": src_head}, "2026-01-01T00:00:06Z")
                forge.mark_pr_merged(ref, f"{uid}#1", pr_id=pr_id, repo=rslug, head=src_head, base_branch=baseline, landed_sha=lsha, baseline_tip_sha=lsha, merged_at="2026-01-01T00:00:07Z")

            _add({"kind": "brief", "key": "brief:5#1", "by": "调度", "stage": "5", "attempt": 1, "refs": [], "title": "5", "session": "阶段", "done_when": ["C1"]}, "2026-01-01T00:00:08Z")
            _add({"kind": "receipt", "key": "receipt:5#1", "by": "阶段", "stage": "5", "attempt": 1, "refs": ["brief:5#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}]}, "2026-01-01T00:00:09Z")
            _add({"kind": "stopped", "key": "stopped:brief:5#1", "by": "调度", "stage": "5", "attempt": 1, "refs": ["brief:5#1"], "brief": "brief:5#1", "reason": "done"}, "2026-01-01T00:00:10Z")
            _add({"kind": "ask", "key": "ask:合并主分支:5#1", "by": "调度", "stage": "5", "attempt": 1, "refs": ["receipt:5#1"], "topic": "合并主分支", "options": []}, "2026-01-01T00:00:11Z")

            # Before confirm: inspect_mainline_landing MUST NOT be called (zero extra API calls in stages 1-4 & pre-confirm 5)
            call_count = 0
            orig_inspect = forge.inspect_mainline_landing

            def _counting_inspect(*args: Any, **kwargs: Any) -> dict[str, Any]:
                nonlocal call_count
                call_count += 1
                return orig_inspect(*args, **kwargs)

            forge.inspect_mainline_landing = _counting_inspect  # type: ignore[method-assign]
            hydrate_issue_prs(forge, forge.get_issue(ref), OWNER)
            self.assertEqual(call_count, 0, "inspect_mainline_landing must not run before mainline confirm or close")

            # After user confirm, only REPO landed (SEC_REPO NOT landed) -> Fail-Closed!
            _add({"kind": "confirm", "key": "confirm:ask:合并主分支:5#1", "by": "用户", "stage": "5", "attempt": 1, "refs": ["ask:合并主分支:5#1"], "decision": "同意"}, "2026-01-01T00:00:12Z")
            forge.data["repos"][REPO]["branch_heads"][release] = main_a
            forge.data["repos"][REPO]["default_branch_head"] = main_a if release == "main" else anchor
            forge.data["repos"][REPO]["default_branch_commits"] = [anchor, main_a]
            forge.data["repos"][REPO]["extra_prs"] = [{
                "repo": REPO, "pr": f"{REPO}#90", "head": landed_a, "head_branch": baseline,
                "base_branch": release, "same_repo": True, "state": "merged", "merged": True,
                "squash": True, "landed_sha": main_a, "merged_at": "2026-01-01T00:00:13Z",
            }]
            forge.save()

            hyd_partial = hydrate_issue_prs(forge, forge.get_issue(ref), OWNER)
            self.assertEqual(call_count, 2)
            self.assertEqual(hyd_partial["mainline_targets"], {
                REPO: {"base_branch": release, "head": landed_a},
                SEC_REPO: {"base_branch": "main", "head": landed_b},
            })
            self.assertEqual(hyd_partial["mainline_evidence"][REPO]["target_branch"], release)
            self.assertEqual(hyd_partial["mainline_evidence"][REPO]["default_branch"], release)
            self.assertFalse(hyd_partial["mainline_status"]["verified"])
            folded_partial = fold_issue(hyd_partial, OWNER)
            errs = check_d1_completion_conditions(folded_partial)
            self.assertTrue(any("主干分支尚未核实真实落盘" in e for e in errs), errs)
            acts_p, waits_p = evaluate_issue(folded_partial, {"owner": OWNER, "repos": [REPO, SEC_REPO]})
            self.assertEqual(acts_p, [])
            self.assertTrue(any(w.get("on") == "搭档" for w in waits_p), waits_p)

            # Once SEC_REPO also lands (and deletes baseline!) -> both mainline_status AND deleted-baseline integrity PASS!
            forge.data["repos"][SEC_REPO]["branch_heads"].pop(baseline, None)
            forge.data["repos"][SEC_REPO]["baselines"][baseline]["deleted"] = True
            forge.data["repos"][SEC_REPO]["baselines"][baseline]["deleted_tip"] = landed_b
            forge.data["repos"][SEC_REPO]["default_branch_head"] = main_b
            forge.data["repos"][SEC_REPO]["default_branch_commits"] = [anchor, main_b]
            forge.data["repos"][SEC_REPO]["extra_prs"] = [{
                "repo": SEC_REPO, "pr": f"{SEC_REPO}#91", "head": landed_b, "head_branch": baseline,
                "base_branch": "main", "same_repo": True, "state": "merged", "merged": True,
                "squash": True, "landed_sha": main_b, "merged_at": "2026-01-01T00:00:14Z",
            }]
            forge.save()

            hyd_full = hydrate_issue_prs(forge, forge.get_issue(ref), OWNER)
            self.assertTrue(hyd_full["mainline_status"]["verified"], hyd_full["mainline_status"])
            folded_full = fold_issue(hyd_full, OWNER)
            self.assertEqual(check_d1_completion_conditions(folded_full), [])

            bl_status, bl_mismatches = evaluate_issue_baseline_integrity(
                hyd_full, folded_full, forge=forge, anchor_store=BaselineAnchorStore(fallback_dir=root)
            )
            self.assertEqual(bl_status, "pass", bl_mismatches)
            self.assertEqual(bl_mismatches, [])

    def test_verifier_regressions_base_repo_missing_compare_status_direct_merge_and_same_second_close(self) -> None:
        # Regression #3: GitHub mainline PR missing `base.repo` MUST NOT be treated as same_repo!
        baseline = "loop/org+app-1-main"
        anchor = "a" * 40
        stage_sha = "b" * 40
        tip_sha = "c" * 40
        landed_main = "e" * 40
        pulls_ep = (
            f"repos/{REPO}/pulls?state=closed&base=main&head={quote(f'org:{baseline}', safe='')}&per_page=100"
        )
        routes_missing_base_repo = {
            f"repos/{REPO}": (200, {"default_branch": "main"}, {}),
            f"repos/{REPO}/branches/{quote(baseline, safe='')}": (200, {"commit": {"sha": tip_sha}}, {}),
            f"repos/{REPO}/compare/{tip_sha}...{stage_sha}": (
                200,
                {"status": "behind", "ahead_by": 0, "total_commits": 0, "commits": []},
                {},
            ),
            f"repos/{REPO}/compare/main...{landed_main}": (
                200,
                {"status": "identical", "ahead_by": 0, "total_commits": 0, "commits": []},
                {},
            ),
            pulls_ep: (
                200,
                [{
                    "number": 77,
                    "merged_at": "2026-01-02T00:00:00Z",
                    "merge_commit_sha": landed_main,
                    "head": {"ref": baseline, "sha": tip_sha, "repo": {"full_name": REPO}},
                    "base": {"ref": "main"},  # base.repo intentionally omitted!
                }],
                {},
            ),
            f"repos/{REPO}/compare/main...{tip_sha}": (
                200,
                {"status": "diverged", "ahead_by": 1, "total_commits": 1, "commits": [{"sha": tip_sha}]},
                {},
            ),
            f"repos/{REPO}/compare/{tip_sha}...{anchor}": (
                200,
                {"status": "behind", "ahead_by": 0, "total_commits": 0, "commits": []},
                {},
            ),
        }
        runner_mbr, _ = _make_fake_http_runner(routes_missing_base_repo)
        res_mbr = GitHubForge(owner=OWNER, pinned_token="tok", runner=runner_mbr).inspect_mainline_landing(
            REPO, baseline, anchor_sha=anchor, required_stage_commits=(stage_sha,)
        )
        self.assertFalse(res_mbr["verified"], res_mbr)
        self.assertEqual(len(res_mbr["prs"]), 1)
        self.assertFalse(res_mbr["prs"][0]["same_repo"])

        # Regression #4: GitHub inspect_baseline_integrity with missing `status` in compare response MUST fail closed!
        routes_missing_status = {
            f"repos/{REPO}/compare/{anchor}...{tip_sha}": (200, {"commits": []}, {}),
        }
        runner_ms, _ = _make_fake_http_runner(routes_missing_status)
        res_ms = GitHubForge(owner=OWNER, pinned_token="tok", runner=runner_ms).inspect_baseline_integrity(
            REPO,
            baseline,
            anchor_sha=anchor,
            expected_landed_commits=(tip_sha,),
            target_ref=tip_sha,
        )
        self.assertEqual(res_ms["status"], "unavailable", res_ms)

        # Regression #1 & #2: Direct manual merge & same-second PR close survive post-close hydration via causal pre-close observation
        from xxn_lite_loop.pr_hydration import record_pre_close_mainline_observations
        from xxn_lite_loop.schema import pr_token

        for mode in ("direct_ancestry", "same_second_pr"):
            with (
                self.subTest(mode=mode),
                tempfile.TemporaryDirectory() as td,
                mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False),
            ):
                root = Path(td)
                forge = FakeForge(root / "forge.json", default_author=OWNER)
                iss = forge.create_issue(REPO, f"Mode-{mode}", "body", OWNER, labels=["loop"])
                ref = iss["ref"]
                r_obj = forge._ensure_repo(REPO)
                r_obj["default_branch"] = "main"
                r_obj["mainline_enforced"] = True
                r_obj["branch_heads"] = {"main": anchor, baseline: stage_sha}
                r_obj["ancestry"] = {stage_sha: [anchor]}
                r_obj["baselines"] = {
                    baseline: {
                        "tip": stage_sha,
                        "commits": [{"sha": stage_sha, "via_pr": True, "base_branch": baseline}],
                        "require_anchor": True,
                    }
                }
                forge.data["repos"][REPO]["issues"]["1"]["baseline_anchors"] = {REPO: anchor}
                forge.save()

                def _add(rec: dict[str, Any], at: str) -> int:
                    c = forge.add_comment(
                        ref,
                        render_record_comment(f"Mode-{mode}", {"v": 1, "at": at, **rec}, rec["kind"]),
                        author=OWNER,
                        created_at=at,
                    )
                    return int(c["id"])

                pr_id = f"{REPO}#10"
                src_head = "f" * 40
                _add({"kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "owner": OWNER, "source": "用户", "repos": [REPO], "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"}}, "2026-12-12T15:59:40Z")
                _add({"kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "tier": "定型", "stages": [{"id": "3.1", "name": "A", "kind": "交付", "repo": REPO}, {"id": "5", "name": "上线", "kind": "上线准备"}], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关", "合并主分支": "开"}, "review_limit": 3, "retro": False}, "2026-12-12T15:59:41Z")
                _add({"kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on"}, "2026-12-12T15:59:41Z")
                _add({"kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": [], "title": "3.1", "session": "阶段", "repo": REPO, "done_when": ["C1"]}, "2026-12-12T15:59:41Z")
                forge.set_pr(ref, "3.1#1", pr_id=pr_id, repo=REPO, head=src_head, base_branch=baseline, state="open", landed_sha=stage_sha, baseline_tip_sha=stage_sha)
                _add({"kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}], "delivery_pr": {"pr": pr_id, "head": src_head}}, "2026-12-12T15:59:42Z")
                _add({"kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "brief": "brief:3.1#1", "reason": "done"}, "2026-12-12T15:59:42Z")
                _add({"kind": "confirm", "key": f"confirm:自动:合并进基线:3.1#1:{pr_token(pr_id)}:{src_head[:8]}", "by": "偏好", "stage": "3.1", "attempt": 1, "refs": ["receipt:3.1#1"], "decision": "同意", "pr": pr_id, "head": src_head}, "2026-12-12T15:59:42Z")
                forge.mark_pr_merged(ref, "3.1#1", pr_id=pr_id, repo=REPO, head=src_head, base_branch=baseline, landed_sha=stage_sha, baseline_tip_sha=stage_sha, merged_at="2026-12-12T15:59:43Z")
                _add({"kind": "brief", "key": "brief:5#1", "by": "调度", "stage": "5", "attempt": 1, "refs": [], "title": "5", "session": "阶段", "done_when": ["C1"]}, "2026-12-12T15:59:43Z")
                _add({"kind": "receipt", "key": "receipt:5#1", "by": "阶段", "stage": "5", "attempt": 1, "refs": ["brief:5#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}]}, "2026-12-12T15:59:44Z")
                _add({"kind": "stopped", "key": "stopped:brief:5#1", "by": "调度", "stage": "5", "attempt": 1, "refs": ["brief:5#1"], "brief": "brief:5#1", "reason": "done"}, "2026-12-12T15:59:44Z")
                _add({"kind": "ask", "key": "ask:合并主分支:5#1", "by": "调度", "stage": "5", "attempt": 1, "refs": ["receipt:5#1"], "topic": "合并主分支", "options": []}, "2026-12-12T15:59:44Z")
                _add({"kind": "confirm", "key": "confirm:ask:合并主分支:5#1", "by": "用户", "stage": "5", "attempt": 1, "refs": ["ask:合并主分支:5#1"], "decision": "同意"}, "2026-12-12T15:59:44Z")

                if mode == "direct_ancestry":
                    forge.data["repos"][REPO]["default_branch_head"] = stage_sha
                    forge.data["repos"][REPO]["default_branch_commits"] = [anchor, stage_sha]
                else:
                    # Deleted baseline + PR merged at 15:59:45Z (EXACT SAME UTC second as close at 23:59:45+08:00!)
                    forge.data["repos"][REPO]["branch_heads"].pop(baseline, None)
                    forge.data["repos"][REPO]["baselines"][baseline]["deleted"] = True
                    forge.data["repos"][REPO]["baselines"][baseline]["deleted_tip"] = stage_sha
                    forge.data["repos"][REPO]["default_branch_head"] = landed_main
                    forge.data["repos"][REPO]["default_branch_commits"] = [anchor, landed_main]
                    forge.data["repos"][REPO]["extra_prs"] = [{
                        "repo": REPO, "pr": f"{REPO}#99", "head": stage_sha, "head_branch": baseline,
                        "base_branch": "main", "same_repo": True, "state": "merged", "merged": True,
                        "squash": True, "landed_sha": landed_main, "merged_at": "2026-12-12T15:59:45Z",
                    }]
                forge.save()

                pre_hyd = hydrate_issue_prs(forge, forge.get_issue(ref), OWNER, force_mainline_check=True)
                self.assertTrue(pre_hyd["mainline_status"]["verified"], pre_hyd["mainline_status"])
                pre_folded = fold_issue(pre_hyd, OWNER)

                # Without pre-close observation, a close written in the same second (or after direct merge) fails closed
                close_cid = _add(
                    {"kind": "close", "key": "close:1", "by": "搭档", "stage": "", "refs": [], "result": "完成", "reason": "done", "at_stage": ""},
                    "2026-12-12T23:59:45+08:00",
                )
                post_no_obs = hydrate_issue_prs(forge, forge.get_issue(ref), OWNER, force_mainline_check=True)
                self.assertFalse(post_no_obs["mainline_status"]["verified"], f"{mode} without pre-close obs must fail closed")

                # With causal pre-close observation recorded before close, post-close hydration & baseline integrity PASS!
                record_pre_close_mainline_observations(pre_hyd, pre_folded, forge=forge, fallback_dir=root)
                post_with_obs = hydrate_issue_prs(forge, forge.get_issue(ref), OWNER, force_mainline_check=True)
                self.assertTrue(post_with_obs["mainline_status"]["verified"], post_with_obs["mainline_status"])
                ev_repo = post_with_obs["mainline_evidence"][REPO]
                if mode == "direct_ancestry":
                    self.assertLess(ev_repo["direct_ancestry"]["observed_after_comment_id"], close_cid)
                else:
                    self.assertLess(ev_repo["prs"][0]["after_comment_id"], close_cid)
                    bl_st, bl_mm = evaluate_issue_baseline_integrity(
                        post_with_obs, fold_issue(post_with_obs, OWNER), forge=forge,
                        anchor_store=BaselineAnchorStore(fallback_dir=root),
                    )
                    self.assertEqual(bl_st, "pass", bl_mm)

    def test_cmd_close_stage_a_rejection_writes_zero_mainline_observations(self) -> None:
        """Stage A rejection (e.g. local path leak in --reason) must exit rc=1 with ZERO ml-obs files written."""
        import contextlib
        import io
        from xxn_lite_loop import loop as loop_mod
        from xxn_lite_loop.schema import pr_token
        from xxn_lite_loop.write_log import JsonlWriteLogStore

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            partner_dir = root / "roles" / "搭档"
            partner_dir.mkdir(parents=True, exist_ok=True)
            store_path = root / "forge.json"
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"owner": OWNER, "repos": [REPO]}), encoding="utf-8")

            forge = FakeForge(store_path, default_author=OWNER)
            iss = forge.create_issue(REPO, "StageA-ZeroWrite", "body", OWNER, labels=["loop"])
            ref = iss["ref"]
            baseline = "loop/org+app-1-main"
            anchor = "a" * 40
            stage_sha = "b" * 40
            r_obj = forge._ensure_repo(REPO)
            r_obj["default_branch"] = "main"
            r_obj["mainline_enforced"] = True
            r_obj["branch_heads"] = {"main": anchor, baseline: stage_sha}
            r_obj["default_branch_head"] = stage_sha
            r_obj["default_branch_commits"] = [anchor, stage_sha]
            r_obj["ancestry"] = {stage_sha: [anchor]}
            r_obj["baselines"] = {
                baseline: {
                    "tip": stage_sha,
                    "commits": [{"sha": stage_sha, "via_pr": True, "base_branch": baseline}],
                    "require_anchor": True,
                }
            }
            forge.data["repos"][REPO]["issues"]["1"]["baseline_anchors"] = {REPO: anchor}
            forge.save()

            wl = JsonlWriteLogStore(path=root / "write-log.jsonl")

            def _add(rec: dict[str, Any], at: str) -> int:
                full = {"v": 1, "at": at, **rec}
                body = render_record_comment("StageA-ZeroWrite", full, rec["kind"])
                c = forge.add_comment(ref, body, author=OWNER, created_at=at)
                wl.append(ref, {"id": c["id"], "body": body, "author": OWNER}, full)
                return int(c["id"])

            pr_id = f"{REPO}#10"
            src_head = "f" * 40
            _add({"kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "owner": OWNER, "source": "用户", "repos": [REPO], "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"}}, "2026-12-12T15:59:40Z")
            _add({"kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "tier": "定型", "stages": [{"id": "3.1", "name": "A", "kind": "交付", "repo": REPO}, {"id": "5", "name": "上线", "kind": "上线准备"}], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关", "合并主分支": "开"}, "review_limit": 3, "retro": False}, "2026-12-12T15:59:41Z")
            _add({"kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on"}, "2026-12-12T15:59:41Z")
            _add({"kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": [], "title": "3.1", "session": "阶段", "repo": REPO, "done_when": ["C1"]}, "2026-12-12T15:59:41Z")
            forge.set_pr(ref, "3.1#1", pr_id=pr_id, repo=REPO, head=src_head, base_branch=baseline, state="open", landed_sha=stage_sha, baseline_tip_sha=stage_sha)
            _add({"kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}], "delivery_pr": {"pr": pr_id, "head": src_head}}, "2026-12-12T15:59:42Z")
            _add({"kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "brief": "brief:3.1#1", "reason": "done"}, "2026-12-12T15:59:42Z")
            _add({"kind": "confirm", "key": f"confirm:自动:合并进基线:3.1#1:{pr_token(pr_id)}:{src_head[:8]}", "by": "偏好", "stage": "3.1", "attempt": 1, "refs": ["receipt:3.1#1"], "decision": "同意", "pr": pr_id, "head": src_head}, "2026-12-12T15:59:42Z")
            forge.mark_pr_merged(ref, "3.1#1", pr_id=pr_id, repo=REPO, head=src_head, base_branch=baseline, landed_sha=stage_sha, baseline_tip_sha=stage_sha, merged_at="2026-12-12T15:59:43Z")
            _add({"kind": "brief", "key": "brief:5#1", "by": "调度", "stage": "5", "attempt": 1, "refs": [], "title": "5", "session": "阶段", "done_when": ["C1"]}, "2026-12-12T15:59:43Z")
            _add({"kind": "receipt", "key": "receipt:5#1", "by": "阶段", "stage": "5", "attempt": 1, "refs": ["brief:5#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}]}, "2026-12-12T15:59:44Z")
            _add({"kind": "stopped", "key": "stopped:brief:5#1", "by": "调度", "stage": "5", "attempt": 1, "refs": ["brief:5#1"], "brief": "brief:5#1", "reason": "done"}, "2026-12-12T15:59:44Z")
            _add({"kind": "ask", "key": "ask:合并主分支:5#1", "by": "调度", "stage": "5", "attempt": 1, "refs": ["receipt:5#1"], "topic": "合并主分支", "options": []}, "2026-12-12T15:59:44Z")
            _add({"kind": "confirm", "key": "confirm:ask:合并主分支:5#1", "by": "用户", "stage": "5", "attempt": 1, "refs": ["ask:合并主分支:5#1"], "decision": "同意"}, "2026-12-12T15:59:44Z")
            pre_comments = len(forge.get_issue(ref)["comments"])

            out_buf, err_buf = io.StringIO(), io.StringIO()
            prev_cwd = os.getcwd()
            try:
                os.chdir(partner_dir)
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    rc = loop_mod.main([
                        "--store", str(store_path),
                        "--config", str(config_path),
                        "close", "--issue", ref, "--result", "完成",
                        "--reason", "本地路径泄漏 /Users/alice/private/report.md",
                    ])
            finally:
                os.chdir(prev_cwd)
            self.assertEqual(rc, 1, (out_buf.getvalue(), err_buf.getvalue()))
            forge.reload()
            self.assertEqual(len(forge.get_issue(ref)["comments"]), pre_comments)
            obs_files = list((root / "merge-witness").glob("ml-obs-*.json")) if (root / "merge-witness").is_dir() else []
            self.assertEqual(obs_files, [], f"Stage A rc=1 must not write observation files: {obs_files}")


class TestBaselineProbeCompareDedupAndBoundedConcurrency(unittest.TestCase):
    @staticmethod
    def _resp(argv: list[str], status: int, body: Any) -> subprocess.CompletedProcess[bytes]:
        hdrs = f"HTTP/1.1 {status} {'OK' if status < 400 else 'ERR'}\r\nContent-Type: application/json\r\n\r\n"
        raw = hdrs.encode("utf-8") + json.dumps(body).encode("utf-8")
        return subprocess.CompletedProcess(argv, 0 if status < 400 else 1, stdout=raw, stderr=b"")

    def test_te1_github_scoped_compare_dedup_404_503_dynamic_branch_and_isolation(self) -> None:
        baseline = "loop/org+app-1-main"
        hex_default = "f" * 40  # 40-char hex-shaped dynamic branch name must NEVER be cached!
        anchor = "a" * 40
        s1 = "1" * 40
        s2 = "2" * 40
        tip = "c" * 40
        landed = "e" * 40
        pulls_ep = f"repos/{REPO}/pulls?state=closed&base={hex_default}&head={quote(f'org:{baseline}', safe='')}&per_page=100"

        # 1) pr_head == baseline_tip across 2 PRs + 2 req_shas: each immutable pair called strictly ONCE;
        #    dynamic 40-hex default_branch is NOT cached across the two PRs; second independent probe re-queries!
        routes = {
            f"repos/{REPO}": (200, {"default_branch": hex_default}, {}),
            f"repos/{REPO}/branches/{quote(baseline, safe='')}": (200, {"commit": {"sha": tip}}, {}),
            pulls_ep: (
                200,
                [
                    {
                        "number": 101,
                        "merged_at": "2026-01-02T00:00:00Z",
                        "merge_commit_sha": landed,
                        "head": {"ref": baseline, "sha": tip, "repo": {"full_name": REPO}},
                        "base": {"ref": hex_default, "repo": {"full_name": REPO}},
                    },
                    {
                        "number": 102,
                        "merged_at": "2026-01-03T00:00:00Z",
                        "merge_commit_sha": landed,
                        "head": {"ref": baseline, "sha": tip, "repo": {"full_name": REPO}},
                        "base": {"ref": hex_default, "repo": {"full_name": REPO}},
                    },
                ],
                {},
            ),
            f"repos/{REPO}/compare/{tip}...{s1}": (200, {"status": "behind", "ahead_by": 0, "total_commits": 0, "commits": []}, {}),
            f"repos/{REPO}/compare/{tip}...{s2}": (200, {"status": "behind", "ahead_by": 0, "total_commits": 0, "commits": []}, {}),
            f"repos/{REPO}/compare/{hex_default}...{landed}": (200, {"status": "identical", "ahead_by": 0, "total_commits": 0, "commits": []}, {}),
        }
        runner, calls = _make_fake_http_runner(routes)
        gh = GitHubForge(owner=OWNER, pinned_token="tok", runner=runner, retry_sleep=lambda _: None)
        res1 = gh.inspect_mainline_landing(REPO, baseline, anchor_sha=anchor, required_stage_commits=(s1, s2))
        self.assertTrue(res1["verified"], res1)
        self.assertEqual(calls.count(f"repos/{REPO}/compare/{tip}...{s1}"), 1)
        self.assertEqual(calls.count(f"repos/{REPO}/compare/{tip}...{s2}"), 1)
        # Dynamic 40-char hex default_branch was checked once per PR (2 times), never cached!
        self.assertEqual(calls.count(f"repos/{REPO}/compare/{hex_default}...{landed}"), 2)

        # Second independent probe call must NOT reuse cache from the first call
        res2 = gh.inspect_mainline_landing(REPO, baseline, anchor_sha=anchor, required_stage_commits=(s1, s2))
        self.assertTrue(res2["verified"], res2)
        self.assertEqual(calls.count(f"repos/{REPO}/compare/{tip}...{s1}"), 2)
        self.assertEqual(calls.count(f"repos/{REPO}/compare/{tip}...{s2}"), 2)

        # 2) HTTP 404 is NEVER cached: first compare returns 404 (baseline_covers_required), second returns 200 (PR check)
        cmp_ep = f"repos/{REPO}/compare/{tip}...{s1}"
        cmp_hits = 0
        lock_404 = threading.Lock()

        def runner_404(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal cmp_hits
            del kwargs
            ep = argv[-1]
            if ep == cmp_ep:
                with lock_404:
                    cmp_hits += 1
                    hit = cmp_hits
                if hit == 1:
                    return self._resp(argv, 404, {"message": "Not Found"})
                return self._resp(argv, 200, {"status": "behind", "ahead_by": 0, "total_commits": 0, "commits": []})
            if ep == pulls_ep:
                return self._resp(argv, 200, [routes[pulls_ep][1][0]])
            st, body, _ = routes[ep]
            return self._resp(argv, st, body)

        gh_404 = GitHubForge(owner=OWNER, pinned_token="tok", runner=runner_404, retry_sleep=lambda _: None)
        res_404 = gh_404.inspect_mainline_landing(REPO, baseline, anchor_sha=anchor, required_stage_commits=(s1,))
        self.assertEqual(cmp_hits, 2)
        self.assertFalse(res_404["baseline_covers_required"])
        self.assertTrue(res_404["prs"][0]["covers_required_commits"])
        self.assertTrue(res_404["verified"])

        # 3) First compare hits transient 503 -> retries to 200 -> reused on PR check (total 2 HTTP calls, NOT 4!)
        hits_503 = 0
        lock_503 = threading.Lock()

        def runner_503(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal hits_503
            del kwargs
            ep = argv[-1]
            if ep == cmp_ep:
                with lock_503:
                    hits_503 += 1
                    hit = hits_503
                if hit == 1:
                    return self._resp(argv, 503, {"message": "Service Unavailable"})
                return self._resp(argv, 200, {"status": "behind", "ahead_by": 0, "total_commits": 0, "commits": []})
            if ep == pulls_ep:
                return self._resp(argv, 200, [routes[pulls_ep][1][0]])
            st, body, _ = routes[ep]
            return self._resp(argv, st, body)

        gh_503 = GitHubForge(owner=OWNER, pinned_token="tok", runner=runner_503, retry_sleep=lambda _: None)
        res_503 = gh_503.inspect_mainline_landing(REPO, baseline, anchor_sha=anchor, required_stage_commits=(s1,))
        self.assertTrue(res_503["verified"], res_503)
        self.assertEqual(hits_503, 2)

        # 4) Truncated compare is NEVER cached; inspect_github_baseline_integrity caches 40-char target_ref only, not dynamic baseline_branch
        trunc_hits = 0
        lock_trunc = threading.Lock()

        def runner_trunc(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal trunc_hits
            del kwargs
            ep = argv[-1]
            if ep == cmp_ep:
                with lock_trunc:
                    trunc_hits += 1
                    hit = trunc_hits
                if hit == 1:
                    return self._resp(argv, 200, {"status": "ahead", "ahead_by": 1, "total_commits": 300, "commits": []})
                return self._resp(argv, 200, {"status": "behind", "ahead_by": 0, "total_commits": 0, "commits": []})
            if ep == pulls_ep:
                return self._resp(argv, 200, [routes[pulls_ep][1][0]])
            st, body, _ = routes[ep]
            return self._resp(argv, st, body)

        gh_trunc = GitHubForge(owner=OWNER, pinned_token="tok", runner=runner_trunc, retry_sleep=lambda _: None)
        res_trunc = gh_trunc.inspect_mainline_landing(REPO, baseline, anchor_sha=anchor, required_stage_commits=(s1,))
        self.assertEqual(trunc_hits, 2)
        self.assertTrue(res_trunc["verified"])

        # inspect_github_baseline_integrity with duplicate expected_landed_commits:
        # immutable target_ref dedups to 1 HTTP compare, dynamic baseline_branch issues 2 HTTP compares
        bi_routes = {
            f"repos/{REPO}/compare/{anchor}...{tip}": (200, {"status": "identical", "ahead_by": 0, "total_commits": 0, "commits": []}, {}),
            f"repos/{REPO}/compare/{tip}...{s1}": (200, {"status": "behind", "ahead_by": 0, "total_commits": 0, "commits": []}, {}),
            f"repos/{REPO}/compare/{anchor}...{quote(baseline, safe='')}": (200, {"status": "identical", "ahead_by": 0, "total_commits": 0, "commits": []}, {}),
            f"repos/{REPO}/compare/{quote(baseline, safe='')}...{s1}": (200, {"status": "behind", "ahead_by": 0, "total_commits": 0, "commits": []}, {}),
        }
        bi_runner, bi_calls = _make_fake_http_runner(bi_routes)
        gh_bi = GitHubForge(owner=OWNER, pinned_token="tok", runner=bi_runner, retry_sleep=lambda _: None)
        res_bi_imm = gh_bi.inspect_baseline_integrity(REPO, baseline, anchor_sha=anchor, expected_landed_commits=(s1, s1), target_ref=tip)
        self.assertEqual(res_bi_imm["status"], "ok")
        self.assertEqual(bi_calls.count(f"repos/{REPO}/compare/{tip}...{s1}"), 1)
        res_bi_dyn = gh_bi.inspect_baseline_integrity(REPO, baseline, anchor_sha=anchor, expected_landed_commits=(s1, s1))
        self.assertEqual(res_bi_dyn["status"], "ok")
        self.assertEqual(bi_calls.count(f"repos/{REPO}/compare/{quote(baseline, safe='')}...{s1}"), 2)

        # 5) Concurrent single-flight zero-duplicate: deleted baseline + 4 concurrent PRs sharing same pr_head -> strictly 1 compare HTTP call!
        sf_cmp_ep = f"repos/{REPO}/compare/{tip}...{s1}"
        sf_hits = 0
        sf_lock = threading.Lock()
        sf_prs = [
            {
                "number": 200 + i,
                "merged_at": f"2026-01-0{i + 1}T00:00:00Z",
                "merge_commit_sha": landed,
                "head": {"ref": baseline, "sha": tip, "repo": {"full_name": REPO}},
                "base": {"ref": hex_default, "repo": {"full_name": REPO}},
            }
            for i in range(4)
        ]

        def runner_sf(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal sf_hits
            del kwargs
            ep = argv[-1]
            if ep == f"repos/{REPO}/branches/{quote(baseline, safe='')}":
                return self._resp(argv, 404, {"message": "Branch not found"})
            if ep == pulls_ep:
                return self._resp(argv, 200, sf_prs)
            if ep == sf_cmp_ep:
                with sf_lock:
                    sf_hits += 1
                time.sleep(0.03)
                return self._resp(argv, 200, {"status": "behind", "ahead_by": 0, "total_commits": 0, "commits": []})
            st, body, _ = routes[ep]
            return self._resp(argv, st, body)

        gh_sf = GitHubForge(owner=OWNER, pinned_token="tok", runner=runner_sf, retry_sleep=lambda _: None)
        res_sf = gh_sf.inspect_mainline_landing(
            REPO, baseline, anchor_sha=anchor, required_stage_commits=(s1,), expected_baseline_tip=tip
        )
        self.assertTrue(res_sf["verified"], res_sf)
        self.assertEqual(sf_hits, 1)

        # 6) direct_ancestry reuses cached (anchor, baseline_tip) when already checked, never caches default_branch
        da_routes = {
            f"repos/{REPO}": (200, {"default_branch": hex_default}, {}),
            f"repos/{REPO}/branches/{quote(baseline, safe='')}": (200, {"commit": {"sha": tip}}, {}),
            pulls_ep: (200, [], {}),
            f"repos/{REPO}/compare/{tip}...{anchor}": (200, {"status": "behind", "ahead_by": 0, "total_commits": 0, "commits": []}, {}),
            f"repos/{REPO}/compare/{hex_default}...{tip}": (200, {"status": "behind", "ahead_by": 0, "total_commits": 0, "commits": []}, {}),
        }
        da_runner, da_calls = _make_fake_http_runner(da_routes)
        gh_da = GitHubForge(owner=OWNER, pinned_token="tok", runner=da_runner, retry_sleep=lambda _: None)
        res_da = gh_da.inspect_mainline_landing(REPO, baseline, anchor_sha=anchor, required_stage_commits=(anchor,))
        self.assertTrue(res_da["verified"], res_da)
        self.assertEqual(res_da["method"], "direct_ancestry")
        self.assertEqual(da_calls.count(f"repos/{REPO}/compare/{tip}...{anchor}"), 1)
        self.assertEqual(da_calls.count(f"repos/{REPO}/compare/{hex_default}...{tip}"), 1)

    def test_te1_gitlab_scoped_compare_and_commit_dedup_404_503_and_dynamic_branch(self) -> None:
        baseline = "loop/org+group+service-1-main"
        enc = quote(GL_REPO, safe="")
        hex_default = "d" * 40
        anchor = "a" * 40
        s1 = "1" * 40
        s2 = "2" * 40
        tip = "c" * 40
        landed = "e" * 40
        mrs_ep = (
            f"projects/{enc}/merge_requests?state=merged"
            f"&source_branch={quote(baseline, safe='')}&target_branch={hex_default}&per_page=100"
        )
        routes = {
            f"projects/{enc}": (200, {"id": 9, "default_branch": hex_default}, {}),
            f"projects/{enc}/repository/branches/{quote(baseline, safe='')}": (200, {"commit": {"id": tip}}, {}),
            mrs_ep: (
                200,
                [
                    {
                        "iid": 11,
                        "state": "merged",
                        "source_branch": baseline,
                        "target_branch": hex_default,
                        "source_project_id": 9,
                        "target_project_id": 9,
                        "sha": tip,
                        "merge_commit_sha": landed,
                        "merged_at": "2026-01-02T00:00:00Z",
                    },
                    {
                        "iid": 12,
                        "state": "merged",
                        "source_branch": baseline,
                        "target_branch": hex_default,
                        "source_project_id": 9,
                        "target_project_id": 9,
                        "sha": tip,
                        "merge_commit_sha": landed,
                        "merged_at": "2026-01-03T00:00:00Z",
                    },
                ],
                {},
            ),
            f"projects/{enc}/repository/compare?from={tip}&to={s1}": (200, {"commits": [], "compare_timeout": False, "truncated": False}, {}),
            f"projects/{enc}/repository/compare?from={tip}&to={s2}": (200, {"commits": [], "compare_timeout": False, "truncated": False}, {}),
            f"projects/{enc}/repository/commits/{s1}": (200, {"id": s1}, {}),
            f"projects/{enc}/repository/commits/{s2}": (200, {"id": s2}, {}),
            f"projects/{enc}/repository/compare?from={hex_default}&to={landed}": (200, {"commits": [], "compare_timeout": False, "truncated": False}, {}),
            f"projects/{enc}/repository/commits/{landed}": (200, {"id": landed}, {}),
        }
        runner, calls = _make_fake_http_runner(routes)
        gl = GitLabForge(owner=OWNER, pinned_token="tok", runner=runner, retry_sleep=lambda _: None)
        res = gl.inspect_mainline_landing(GL_REPO, baseline, anchor_sha=anchor, required_stage_commits=(s1, s2))
        self.assertTrue(res["verified"], res)
        self.assertEqual(calls.count(f"projects/{enc}/repository/compare?from={tip}&to={s1}"), 1)
        self.assertEqual(calls.count(f"projects/{enc}/repository/commits/{s1}"), 1)
        self.assertEqual(calls.count(f"projects/{enc}/repository/compare?from={tip}&to={s2}"), 1)
        self.assertEqual(calls.count(f"projects/{enc}/repository/commits/{s2}"), 1)
        # Dynamic 40-hex default_branch is NOT cached across the two MRs
        self.assertEqual(calls.count(f"projects/{enc}/repository/compare?from={hex_default}&to={landed}"), 2)

        # GitLab commits/{sha} 404 is NEVER cached: first probe step gets 404, MR check recovers on 200
        commit_ep = f"projects/{enc}/repository/commits/{s1}"
        commit_hits = 0
        lock_c = threading.Lock()

        def runner_commit_404(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal commit_hits
            del kwargs
            ep = argv[-1]
            if ep == commit_ep:
                with lock_c:
                    commit_hits += 1
                    hit = commit_hits
                if hit == 1:
                    return self._resp(argv, 404, {"message": "404 Commit Not Found"})
                return self._resp(argv, 200, {"id": s1})
            if ep == mrs_ep:
                return self._resp(argv, 200, [routes[mrs_ep][1][0]])
            st, body, _ = routes[ep]
            return self._resp(argv, st, body)

        gl_404 = GitLabForge(owner=OWNER, pinned_token="tok", runner=runner_commit_404, retry_sleep=lambda _: None)
        res_404 = gl_404.inspect_mainline_landing(GL_REPO, baseline, anchor_sha=anchor, required_stage_commits=(s1,))
        self.assertEqual(commit_hits, 2)
        self.assertFalse(res_404["baseline_covers_required"])
        self.assertTrue(res_404["prs"][0]["covers_required_commits"])
        self.assertTrue(res_404["verified"])

        # GitLab compare 503 -> retries to 200 -> cached within same probe (total 2 HTTP compare calls, not 4)
        gl_cmp_ep = f"projects/{enc}/repository/compare?from={tip}&to={s1}"
        gl_503_hits = 0
        lock_503 = threading.Lock()

        def runner_gl_503(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal gl_503_hits
            del kwargs
            ep = argv[-1]
            if ep == gl_cmp_ep:
                with lock_503:
                    gl_503_hits += 1
                    hit = gl_503_hits
                if hit == 1:
                    return self._resp(argv, 503, {"message": "Service Unavailable"})
                return self._resp(argv, 200, {"commits": [], "compare_timeout": False, "truncated": False})
            if ep == mrs_ep:
                return self._resp(argv, 200, [routes[mrs_ep][1][0]])
            st, body, _ = routes[ep]
            return self._resp(argv, st, body)

        gl_503 = GitLabForge(owner=OWNER, pinned_token="tok", runner=runner_gl_503, retry_sleep=lambda _: None)
        res_503 = gl_503.inspect_mainline_landing(GL_REPO, baseline, anchor_sha=anchor, required_stage_commits=(s1,))
        self.assertTrue(res_503["verified"], res_503)
        self.assertEqual(gl_503_hits, 2)

        # inspect_gitlab_baseline_integrity: 40-char target_ref caches compare & commit check, dynamic baseline_branch does not
        gl_bi_routes = {
            f"projects/{enc}/repository/compare?from={anchor}&to={tip}": (200, {"commits": [], "compare_timeout": False, "truncated": False, "compare_same_ref": True}, {}),
            f"projects/{enc}/repository/compare?from={tip}&to={s1}": (200, {"commits": [], "compare_timeout": False, "truncated": False}, {}),
            f"projects/{enc}/repository/commits/{s1}": (200, {"id": s1}, {}),
            f"projects/{enc}/repository/compare?from={anchor}&to={quote(baseline, safe='')}": (200, {"commits": [], "compare_timeout": False, "truncated": False, "compare_same_ref": True}, {}),
            f"projects/{enc}/repository/compare?from={quote(baseline, safe='')}&to={s1}": (200, {"commits": [], "compare_timeout": False, "truncated": False}, {}),
        }
        gl_bi_runner, gl_bi_calls = _make_fake_http_runner(gl_bi_routes)
        gl_bi = GitLabForge(owner=OWNER, pinned_token="tok", runner=gl_bi_runner, retry_sleep=lambda _: None)
        res_gl_imm = gl_bi.inspect_baseline_integrity(
            GL_REPO, baseline, anchor_sha=anchor, expected_landed_commits=(s1, s1), expected_commits=(s1,), target_ref=tip
        )
        self.assertEqual(res_gl_imm["status"], "ok", res_gl_imm)
        self.assertEqual(gl_bi_calls.count(f"projects/{enc}/repository/compare?from={tip}&to={s1}"), 1)
        self.assertEqual(gl_bi_calls.count(f"projects/{enc}/repository/commits/{s1}"), 1)
        res_gl_dyn = gl_bi.inspect_baseline_integrity(
            GL_REPO, baseline, anchor_sha=anchor, expected_landed_commits=(s1, s1)
        )
        self.assertEqual(res_gl_dyn["status"], "ok", res_gl_dyn)
        self.assertEqual(gl_bi_calls.count(f"projects/{enc}/repository/compare?from={quote(baseline, safe='')}&to={s1}"), 2)

    def test_te4_baseline_probe_bounded_concurrency_peak_and_prefix_truncation_equivalence(self) -> None:
        baseline = "loop/org+app-1-main"
        anchor = "a" * 40
        shas = [f"{i:040x}" for i in range(1, 7)]

        lock = threading.Lock()
        active = 0
        peak = 0
        entered = 0
        barrier = threading.Barrier(4, timeout=3.0)

        def concurrent_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal active, peak, entered
            del kwargs
            ep = argv[-1]
            if ep == f"repos/{REPO}/compare/{anchor}...{quote(baseline, safe='')}":
                return self._resp(argv, 200, {
                    "status": "ahead",
                    "ahead_by": len(shas),
                    "total_commits": len(shas),
                    "commits": [{"sha": s} for s in shas],
                })
            if "/pulls?per_page=100" in ep:
                with lock:
                    active += 1
                    peak = max(peak, active)
                    entered += 1
                    wait_now = entered <= 4
                try:
                    if wait_now:
                        barrier.wait()
                    idx = next(i for i, s in enumerate(shas) if s in ep)
                    time.sleep(0.015 * (len(shas) - idx))
                    if idx % 2 == 0:
                        return self._resp(argv, 200, [{
                            "number": 10 + idx,
                            "merged_at": "2026-01-01T00:00:00Z",
                            "head": {"repo": {"full_name": REPO}},
                            "base": {"ref": baseline, "repo": {"full_name": REPO}},
                        }])
                    return self._resp(argv, 200, [])
                finally:
                    with lock:
                        active -= 1
            return self._resp(argv, 404, {"message": "not found"})

        gh = GitHubForge(owner=OWNER, pinned_token="tok", runner=concurrent_runner, retry_sleep=lambda _: None)
        res = gh.inspect_baseline_integrity(REPO, baseline, anchor_sha=anchor)
        self.assertGreaterEqual(peak, 2)
        self.assertLessEqual(peak, 4)
        self.assertEqual(res["status"], "mismatch")
        self.assertEqual(res["pr_commits_verified"], [shas[0], shas[2], shas[4]])
        self.assertEqual([u["sha"] for u in res["unlinked_commits"]], [shas[1], shas[3], shas[5]])

        # Prefix truncation equivalence on first non-truncation ForgeError:
        # shas[1] fails slowly (401) while shas[3] fails immediately (401) -> MUST return shas[1] error and exact prefix [shas[0]]!
        def prefix_err_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            del kwargs
            ep = argv[-1]
            if ep == f"repos/{REPO}/compare/{anchor}...{quote(baseline, safe='')}":
                return self._resp(argv, 200, {
                    "status": "ahead",
                    "ahead_by": 4,
                    "total_commits": 4,
                    "commits": [{"sha": s} for s in shas[:4]],
                })
            if shas[0] in ep:
                return self._resp(argv, 200, [{
                    "number": 10,
                    "merged_at": "2026-01-01T00:00:00Z",
                    "head": {"repo": {"full_name": REPO}},
                    "base": {"ref": baseline, "repo": {"full_name": REPO}},
                }])
            if shas[1] in ep:
                time.sleep(0.04)
                return self._resp(argv, 401, {"message": "first-error"})
            if shas[2] in ep:
                return self._resp(argv, 200, [])
            if shas[3] in ep:
                return self._resp(argv, 401, {"message": "later-faster-error"})
            return self._resp(argv, 404, {"message": "not found"})

        gh_err = GitHubForge(owner=OWNER, pinned_token="tok", runner=prefix_err_runner, retry_sleep=lambda _: None)
        res_err = gh_err.inspect_baseline_integrity(REPO, baseline, anchor_sha=anchor)
        self.assertEqual(res_err["status"], "unavailable")
        self.assertIn(shas[1][:8], res_err["error"])
        self.assertEqual(res_err["pr_commits_verified"], [shas[0]])
        self.assertEqual(res_err["unlinked_commits"], [])

        # GitLab baseline integrity concurrent peak (2 <= peak <= 4) and prefix truncation equivalence
        gl_baseline = "loop/org+group+service-1-main"
        enc = quote(GL_REPO, safe="")
        gl_lock = threading.Lock()
        gl_active = 0
        gl_peak = 0
        gl_entered = 0
        gl_barrier = threading.Barrier(4, timeout=3.0)

        def gl_concurrent_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal gl_active, gl_peak, gl_entered
            del kwargs
            ep = argv[-1]
            if ep == f"projects/{enc}/repository/compare?from={anchor}&to={quote(gl_baseline, safe='')}":
                return self._resp(argv, 200, {
                    "commits": [{"id": s} for s in shas],
                    "compare_timeout": False,
                    "truncated": False,
                    "compare_same_ref": False,
                })
            if ep == f"projects/{enc}/repository/compare?from={quote(gl_baseline, safe='')}&to={anchor}":
                return self._resp(argv, 200, {"commits": [], "compare_timeout": False, "truncated": False})
            if "/merge_requests?per_page=100" in ep:
                with gl_lock:
                    gl_active += 1
                    gl_peak = max(gl_peak, gl_active)
                    gl_entered += 1
                    wait_now = gl_entered <= 4
                try:
                    if wait_now:
                        gl_barrier.wait()
                    idx = next(i for i, s in enumerate(shas) if s in ep)
                    time.sleep(0.015 * (len(shas) - idx))
                    if idx % 2 == 0:
                        return self._resp(argv, 200, [{
                            "iid": 20 + idx,
                            "state": "merged",
                            "target_branch": gl_baseline,
                            "source_project_id": 9,
                            "target_project_id": 9,
                        }])
                    return self._resp(argv, 200, [])
                finally:
                    with gl_lock:
                        gl_active -= 1
            return self._resp(argv, 404, {"message": "not found"})

        gl = GitLabForge(owner=OWNER, pinned_token="tok", runner=gl_concurrent_runner, retry_sleep=lambda _: None)
        gl_res = gl.inspect_baseline_integrity(GL_REPO, gl_baseline, anchor_sha=anchor)
        self.assertGreaterEqual(gl_peak, 2)
        self.assertLessEqual(gl_peak, 4)
        self.assertEqual(gl_res["status"], "mismatch")
        self.assertEqual(gl_res["pr_commits_verified"], [shas[0], shas[2], shas[4]])
        self.assertEqual([u["sha"] for u in gl_res["unlinked_commits"]], [shas[1], shas[3], shas[5]])

        # Verifier #2 regression: mixed-case 40-char expected_commits in GitLab dedup via single-flight to strictly 1 HTTP call
        mixed_sha = "a" * 40
        commit_hits = 0
        c_lock = threading.Lock()

        def mixed_case_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal commit_hits
            del kwargs
            ep = argv[-1]
            if ep == f"projects/{enc}/repository/compare?from={anchor}&to={quote(gl_baseline, safe='')}":
                return self._resp(argv, 200, {"commits": [], "compare_timeout": False, "truncated": False, "compare_same_ref": True})
            if ep.lower() == f"projects/{enc}/repository/commits/{mixed_sha}".lower():
                with c_lock:
                    commit_hits += 1
                time.sleep(0.03)
                return self._resp(argv, 200, {"id": mixed_sha})
            return self._resp(argv, 404, {"message": "not found"})

        gl_mc = GitLabForge(owner=OWNER, pinned_token="tok", runner=mixed_case_runner, retry_sleep=lambda _: None)
        res_mc = gl_mc.inspect_baseline_integrity(
            GL_REPO, gl_baseline, anchor_sha=anchor, expected_commits=(mixed_sha, mixed_sha.upper())
        )
        self.assertEqual(res_mc["status"], "ok", res_mc)
        self.assertEqual(commit_hits, 1)

        # Verifier #3 non-blocking fix: dynamic default_branch whose name equals baseline_tip SHA does NOT short-circuit
        tip_named_default = "b" * 40
        da_cmp_ep = f"repos/{REPO}/compare/{tip_named_default}...{tip_named_default}"
        da_routes = {
            f"repos/{REPO}": (200, {"default_branch": tip_named_default}, {}),
            f"repos/{REPO}/branches/{quote(baseline, safe='')}": (200, {"commit": {"sha": tip_named_default}}, {}),
            f"repos/{REPO}/pulls?state=closed&base={tip_named_default}&head={quote(f'org:{baseline}', safe='')}&per_page=100": (200, [], {}),
            f"repos/{REPO}/compare/{tip_named_default}...{anchor}": (200, {"status": "behind", "ahead_by": 0, "total_commits": 0, "commits": []}, {}),
            da_cmp_ep: (200, {"status": "diverged", "ahead_by": 1, "total_commits": 1, "commits": [{"sha": tip_named_default}]}, {}),
        }
        da_runner, da_calls = _make_fake_http_runner(da_routes)
        gh_dyn_name = GitHubForge(owner=OWNER, pinned_token="tok", runner=da_runner, retry_sleep=lambda _: None)
        res_dyn_name = gh_dyn_name.inspect_mainline_landing(REPO, baseline, anchor_sha=anchor, required_stage_commits=(anchor,))
        self.assertFalse(res_dyn_name["verified"])
        self.assertIn(da_cmp_ep, da_calls)


if __name__ == "__main__":
    unittest.main()
