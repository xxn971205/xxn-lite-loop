"""Anti-drift, B1/B2/B6/B7, and GitLab 14.0.12 replay tests for dual-platform merge_pr (Phase 3 PR 3A)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any, Mapping, Sequence, get_args
from unittest import mock
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
TESTS_DIR = Path(__file__).resolve().parent
for _p in (str(SRC_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from test_forge_github import MockGitHubServer, _http_bytes as _gh_http, _proc  # noqa: E402
from test_forge_gitlab import _OfflineGitLabServer, _http_bytes as _gl_http, _parse_glab_cmd  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.baseline_integrity import BASELINE_ANCHORS_FILENAME, BaselineAnchorStore  # noqa: E402
from xxn_lite_loop.engine import default_baseline_branch, default_work_branch  # noqa: E402
from xxn_lite_loop.forge import (  # noqa: E402
    ForgeAuthError,
    ForgeNetworkError,
    ForgeRateLimitError,
    MergeResult,
    MergeStatus,
)
from xxn_lite_loop.forge_github import GitHubForge  # noqa: E402
from xxn_lite_loop.forge_gitlab import GitLabForge  # noqa: E402
from xxn_lite_loop.host_sessions import FileHostSessionStore  # noqa: E402
from xxn_lite_loop.pr_hydration import MergePendingStore, MergeWitnessStore, hydrate_issue_prs  # noqa: E402
from xxn_lite_loop.reconcile import cmd_reconcile  # noqa: E402
from xxn_lite_loop.schema import parse_comment_record, pr_token, render_record_comment  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore, comment_semantic_hash  # noqa: E402


def _http_date(epoch_sec: int) -> str:
    return format_datetime(datetime.fromtimestamp(epoch_sec, tz=timezone.utc), usegmt=True)


def _iso_utc(epoch_sec: int) -> str:
    return datetime.fromtimestamp(epoch_sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seed_merge_ready_on_real_forge(
    forge: GitHubForge | GitLabForge,
    home: Path,
    *,
    repo: str,
    pr_id: str,
    head: str,
    owner: str = "alice",
    confirm_at: str = "2026-12-06T12:00:00Z",
    server_seed_pr: Any,
) -> tuple[str, str, str, str]:
    """Seed a complete merge-ready issue + write-log on a real GitHubForge or GitLabForge."""
    wl = JsonlWriteLogStore(home / "write-log.jsonl")
    iss = forge.create_issue(repo, "AntiDriftDemo", "## 目标\nAnti-drift merge test\n", owner, labels=["loop"])
    issue_ref = iss["ref"]
    expected_base = default_baseline_branch(iss)
    work_branch = default_work_branch(iss, "3.1", 1)
    assert work_branch is not None

    def _add(rec: dict[str, Any], body: str, *, at: str) -> dict[str, Any]:
        rec_full = {"v": 1, "at": at, **rec}
        c = forge.add_comment(issue_ref, render_record_comment("AntiDriftDemo", rec_full, body), author=owner)
        wl.append(issue_ref, c, rec_full)
        return c

    _add(
        {"kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "owner": owner, "source": "用户", "repos": [repo], "brought": {"需求说明": "正文"}},
        "登记",
        at="2026-12-06T11:55:00Z",
    )
    _add(
        {
            "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
            "version": 1, "tier": "直行",
            "stages": [{"id": "3.1", "name": "交付1", "kind": "交付"}],
            "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "开"}, "review_limit": 3, "retro": False,
        },
        "路线",
        at="2026-12-06T11:56:00Z",
    )
    _add({"kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on"}, "开工", at="2026-12-06T11:57:00Z")
    brief_dir = str(home / "work" / "demo" / "3.1#1" / "repo")
    _add(
        {
            "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
            "refs": [], "title": "AntiDriftDemo·3.1", "session": "阶段", "workdir": brief_dir,
            "done_when": ["C1"], "branch": work_branch,
        },
        "简报",
        at="2026-12-06T11:58:00Z",
    )
    _add(
        {"kind": "review", "key": "review:3.1#1-r1", "by": "阶段", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "round": 1, "pass": True, "blocking": 0},
        "评审通过",
        at="2026-12-06T11:58:30Z",
    )
    _add(
        {
            "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
            "delivery_pr": {"pr": pr_id, "head": head},
        },
        "回执",
        at="2026-12-06T11:59:00Z",
    )
    _add(
        {"kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1", "receipt:3.1#1"], "brief": "brief:3.1#1", "reason": "已交回"},
        "停会话",
        at="2026-12-06T11:59:10Z",
    )
    ask_key = f"ask:合并进基线:3.1#1:{pr_token(pr_id)}:{head[:8]}"
    _add(
        {"kind": "ask", "key": ask_key, "by": "调度", "stage": "3.1", "attempt": 1, "refs": ["receipt:3.1#1"], "topic": "合并进基线", "recommendation": "同意", "pr": pr_id, "head": head},
        "请确认合并",
        at="2026-12-06T11:59:30Z",
    )
    _add(
        {"kind": "confirm", "key": f"confirm:{ask_key}", "by": "用户", "stage": "3.1", "attempt": 1, "refs": [ask_key], "decision": "同意", "answer": "同意合并", "pr": pr_id, "head": head},
        "同意合并",
        at=confirm_at,
    )
    server_seed_pr(expected_base, work_branch)
    return issue_ref, expected_base, work_branch, f"merge:{issue_ref}:3.1#1"


def _run_cmd_merge(
    forge: Any,
    home: Path,
    cfg: dict[str, Any],
    action_key: str,
) -> tuple[int, dict[str, Any], str]:
    sched_dir = home / "roles" / "调度"
    sched_dir.mkdir(parents=True, exist_ok=True)
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    args = loop_mod.build_parser().parse_args(["merge", "--action", action_key])
    wl = JsonlWriteLogStore(home / "write-log.jsonl")
    prev_cwd = os.getcwd()
    try:
        os.chdir(sched_dir)
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
            from xxn_lite_loop.commands_merge import cmd_merge
            with mock.patch("sys.stdout", out_buf), redirect_stderr(err_buf):
                rc = cmd_merge(args, forge, cfg, write_log=wl)
    finally:
        os.chdir(prev_cwd)
    payload = json.loads(out_buf.getvalue()) if out_buf.getvalue().strip() else {}
    return rc, payload, err_buf.getvalue()


class TestFirstMergeAnchorDurability(unittest.TestCase):
    repo = "team/api"
    head = "b" * 40
    anchor = "a" * 40

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "machine-a"
        self.config = {"owner": "alice", "repos": [self.repo]}
        self.server = MockGitHubServer()
        self.forge = GitHubForge(owner="alice", runner=self.server, base_env={}, retry_sleep=lambda _: None)

        def seed_pr(base: str, branch: str) -> None:
            self.server.seed_pr(
                self.repo, number=31, head=self.head, head_branch=branch, base_branch=base, required_ci={"ci": "pass"},
            )
            self.server.prs[self.repo][31]["base"]["sha"] = self.anchor

        self.issue_ref, self.base, _, self.action = _seed_merge_ready_on_real_forge(
            self.forge, self.home, repo=self.repo, pr_id=f"{self.repo}#31", head=self.head,
            confirm_at="2026-12-06T11:59:45Z", server_seed_pr=seed_pr,
        )
        self.ledger_writes: list[tuple[str, bool]] = []
        self.fail_ledger_while_merged: bool | None = None
        self.server.custom_handler = self._respond

    def _respond(self, method: str, endpoint: str, body: Any, _env: Any) -> subprocess.CompletedProcess[bytes] | None:
        pr = self.server.prs[self.repo][31]
        merged = pr["merged"]
        response = None
        status = 200
        if method in {"POST", "PATCH"} and "/comments" in endpoint:
            record = parse_comment_record({"body": body["body"]})
            if not isinstance(record, dict) or record["kind"] != "ledger":
                return None
            self.ledger_writes.append((method, merged))
            if merged == self.fail_ledger_while_merged:
                status, response = 503, {"message": "Service Unavailable"}
        elif endpoint == f"repos/{self.repo}/compare/{self.anchor}...{quote(self.base, safe='')}":
            commits = [{"sha": self.head}] if merged else []
            response = {"status": "ahead" if merged else "identical", "total_commits": len(commits), "commits": commits}
        elif endpoint == f"repos/{self.repo}/commits/{self.head}/pulls?per_page=100":
            response = [pr] if merged else []
        if response is None:
            return None
        return _proc(["gh"], stdout=_gh_http(status, "Status", response), rc=int(status != 200))

    def test_pre_merge_ledger_503_blocks_merge_request_and_allows_retry(self) -> None:
        self.fail_ledger_while_merged = False
        with mock.patch.object(self.forge, "merge_pr", wraps=self.forge.merge_pr) as merge:
            rc, out, _ = _run_cmd_merge(self.forge, self.home, self.config, self.action)
        self.assertEqual(rc, 3, out)
        self.assertEqual(out["status"], "待重试")
        self.assertFalse(out["merged"])
        self.assertIn("503", out["detail"])
        merge.assert_not_called()
        self.assertEqual(self.ledger_writes, [("POST", False)])
        self.assertFalse(any(c.get("method") == "PUT" for c in self.server.calls))
        self.assertEqual(self.forge.get_issue(self.issue_ref)["labels"], ["loop"])
        store = BaselineAnchorStore(path=self.home / "state" / BASELINE_ANCHORS_FILENAME)
        self.assertEqual(store.get_anchor(self.issue_ref, self.repo), self.anchor)

        self.fail_ledger_while_merged = None
        rc, out, _ = _run_cmd_merge(self.forge, self.home, self.config, self.action)
        self.assertEqual(rc, 0, out)
        self.assertTrue(out["merged"])
        self.assertEqual(self.ledger_writes, [("POST", False), ("POST", False), ("PATCH", True)])
        comments = self.forge.get_issue(self.issue_ref)["comments"]
        ledgers = [
            rec for comment in comments
            if isinstance(rec := parse_comment_record(comment), dict) and rec["kind"] == "ledger"
        ]
        self.assertEqual([rec["refs"] for rec in ledgers], [[f"baseline-anchor:{self.repo}:{self.anchor}"]])

    def test_post_merge_ledger_503_preserves_anchor_for_other_machine_reconcile(self) -> None:
        self.fail_ledger_while_merged = True
        rc, out, _ = _run_cmd_merge(self.forge, self.home, self.config, self.action)
        self.assertEqual(rc, 0, out)
        self.assertTrue(out["merged"])
        self.assertIn("503", out["sync_warning"])
        self.assertEqual(self.ledger_writes, [("POST", False), ("PATCH", True)])

        home_b = self.root / "machine-b"
        home_b.mkdir()
        log_b = home_b / "write-log.jsonl"
        log_b.write_bytes((self.home / "write-log.jsonl").read_bytes())
        self.assertFalse((home_b / "state" / BASELINE_ANCHORS_FILENAME).exists())
        snapshot = home_b / "sessions.json"
        snapshot.write_text(json.dumps({
            "v": 1, "trusted": True, "updated_at": datetime.now(timezone.utc).isoformat(), "sessions": {},
        }), encoding="utf-8")
        forge_b = GitHubForge(owner="alice", runner=self.server, base_env={})
        args = loop_mod.build_parser().parse_args(["reconcile", "--issue", self.issue_ref])
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home_b)}), redirect_stdout(buf):
            rc = cmd_reconcile(
                args, forge_b, self.config, write_log=JsonlWriteLogStore(path=log_b),
                host_store=FileHostSessionStore(snapshot),
            )
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertEqual(json.loads(buf.getvalue())["issues"][0]["checks"]["baseline_commits"], "pass")


class TestDualPlatformMergeProtocolAnd11Statuses(unittest.TestCase):
    """Verify REST PUT payload invariants, B7/local guards, merge_method resolution, and all 11 MergeStatus."""

    def test_repair_topology_and_locked_put_both_platforms(self):
        repo, base, head, anchor = "org/app", "loop/work", "a" * 40, "b" * 40
        locked = {repo: {"merge_method": "squash"}}
        gh = MockGitHubServer(active_token="ghp_alice_ok_1234", active_login="alice")
        gl = _OfflineGitLabServer()
        for gitlab, forge in (
            (False, GitHubForge(owner="alice", repos_config=locked, runner=gh, base_env={}, retry_sleep=lambda _: None)),
            (True, GitLabForge(host="gitlab.example.local", owner="alice", repos_config=locked,
                               runner=gl.runner, base_env={}, retry_sleep=lambda _: None)),
        ):
            with self.subTest(gitlab=gitlab):
                field = "id" if gitlab else "sha"
                delta = {"commits": [{field: anchor}, {field: head}], "ahead_by": 2,
                         "status": "ahead", "total_commits": 2}
                common = {"id": anchor} if gitlab else dict(delta, merge_base_commit={"sha": anchor})
                probe = forge.inspect_unmerged_default_branch_ancestor
                with mock.patch.object(forge._client, "get_json", side_effect=[
                    delta, {"default_branch": "production"}, common, delta,
                    dict(delta, truncated=True), ForgeNetworkError("down", sent=False),
                    dict(delta, commits=[], status="behind", ahead_by=0, total_commits=0), {"id": anchor},
                ]) as get:
                    self.assertEqual(probe(repo, head_sha=head, base_branch=base),
                                     {"status": "confirmed", "ancestor_sha": anchor})
                    self.assertIn("production", get.call_args_list[2].args[0])
                    self.assertIn(anchor, get.call_args.args[0])
                    for _ in range(2):
                        self.assertEqual(probe(repo, head_sha=head, base_branch=base)["status"], "inconclusive")
                    self.assertTrue(probe(repo, head_sha=anchor, base_branch=base)["head_in_base"])
                issue = forge.create_issue(repo, "repair", "sync", "alice", labels=["loop"])
                seed = gl.seed_mr if gitlab else gh.seed_pr
                pr = seed(repo, number=11, head=head, head_branch="loopwork/repair", base_branch=base)
                result = forge.merge_pr(issue["ref"], "3.修-B1#1", repo=repo, pr_id=pr,
                                        expected_head=head, expected_base_branch=base, preserve_dual_parent=True)
                self.assertTrue(result.merged, result)
                puts = [c for c in (gl.calls if gitlab else gh.calls) if c.get("method") == "PUT"]
                self.assertEqual(len(puts), 1)
                if gitlab:
                    self.assertIs(puts[0]["payload"]["squash"], False)
                else:
                    self.assertEqual(puts[0]["body"]["merge_method"], "merge")

    def test_repair_topology_uses_ancestry_beyond_first_page(self):
        head, anchor = "a" * 40, "b" * 40
        forge = GitHubForge(owner="alice", base_env={})
        large = dict(status="diverged", ahead_by=400, total_commits=400,
                     commits=[{"sha": f"{i:040x}"} for i in range(250)], merge_base_commit={"sha": anchor})
        landed = dict(status="behind", ahead_by=0, total_commits=0, commits=[])
        for response, expected in ((large, "confirmed"), (landed, "absent"),
                                   (dict(large, truncated=True), "inconclusive"),
                                   (dict(large, ahead_by=0), "inconclusive"),
                                   (dict(large, commits=[]), "inconclusive")):
            with self.subTest(expected=expected), mock.patch.object(forge._client, "get_json", side_effect=[
                large, {"default_branch": "trunk"}, large, response,
            ]) as get:
                result = forge.inspect_unmerged_default_branch_ancestor("org/app", head_sha=head, base_branch="loop/base")
                self.assertEqual(result["status"], expected)
                self.assertTrue(get.call_args.args[0].endswith("loop%2Fbase..." + anchor))

    def test_repair_platform_policy_diagnostic(self):
        from xxn_lite_loop.forge_merge import classify_merge_rejection

        for platform in ("github", "gitlab"):
            for status in (405, 422):
                result = classify_merge_rejection(
                    platform, http_status=status, repo="org/app", pr_id="org/app#1", expected_head="a" * 40,
                    expected_base_branch="loop/work", reread_pr=None, err_msg="merge commits are disabled",
                    preserve_dual_parent=True,
                )
                self.assertIn("Merge Commit", result.detail)
                self.assertIn("仓库设置", result.detail)

    def test_github_rest_put_payload_merge_method_and_b7_local_guards(self) -> None:
        server = MockGitHubServer(active_token="ghp_alice_ok_1234", active_login="alice")
        server.repo_settings["team/squash-only"] = {
            "full_name": "team/squash-only",
            "allow_merge_commit": False,
            "allow_squash_merge": True,
            "allow_rebase_merge": False,
        }
        forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=lambda _: None)
        iss = forge.create_issue("team/squash-only", "t", "b", "alice", labels=["loop"])
        sha64 = "a" * 64
        pr_id = server.seed_pr(
            "team/squash-only", number=7, head=sha64, head_branch="loopwork/feat", base_branch="loop/team+squash-only-1"
        )

        # Short SHA rejected locally with 0 PUTs
        bad_sha = forge.merge_pr(
            iss["ref"], "3.1#1", repo="team/squash-only", pr_id=pr_id,
            expected_head="deadbeef", expected_base_branch="loop/team+squash-only-1",
        )
        self.assertEqual(bad_sha.status, "head_mismatch")
        self.assertEqual([c for c in server.calls if c["kind"] == "api" and c["method"] == "PUT"], [])

        # 64-char SHA-256 accepted; auto-detected squash merge_method via GET repos/{repo}; NEVER `gh pr merge`
        ok = forge.merge_pr(
            iss["ref"], "3.1#1", repo="team/squash-only", pr_id=pr_id,
            expected_head=sha64, expected_base_branch="loop/team+squash-only-1",
        )
        self.assertTrue(ok.merged)
        self.assertEqual(ok.status, "merged")
        puts = [c for c in server.calls if c["kind"] == "api" and c["method"] == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0]["cmd"][:3], ["gh", "api", "-i"])
        self.assertEqual(puts[0]["endpoint"], "repos/team/squash-only/pulls/7/merge")
        self.assertEqual(puts[0]["body"], {"sha": sha64, "merge_method": "squash"})

        # B7 mismatched owner -> ForgeAuthError with zero PUTs
        forge_wrong = GitHubForge(owner="bob", runner=server, base_env={}, retry_sleep=lambda _: None)
        put_count_before = len(puts)
        with self.assertRaises(ForgeAuthError):
            forge_wrong.merge_pr(
                iss["ref"], "3.1#1", repo="team/squash-only", pr_id=pr_id,
                expected_head=sha64, expected_base_branch="loop/team+squash-only-1",
            )
        self.assertEqual(len([c for c in server.calls if c["kind"] == "api" and c["method"] == "PUT"]), put_count_before)

    def test_gitlab_rest_put_payload_headers_and_b7_guard(self) -> None:
        server = _OfflineGitLabServer(host="gitlab.example.local", scheme="http", auth_user="alice")
        forge = GitLabForge(
            host="gitlab.example.local", scheme="http", owner="alice",
            runner=server.runner, base_env={}, retry_sleep=lambda _: None,
        )
        iss = forge.create_issue("acme/sub/repo", "t", "b", "alice", labels=["loop"])
        sha = "b" * 40
        pr_id = server.seed_mr(
            "acme/sub/repo", number=12, head=sha, head_branch="loopwork/feat", base_branch="loop/acme+sub+repo-1"
        )
        res = forge.merge_pr(
            iss["ref"], "3.1#1", repo="acme/sub/repo", pr_id=pr_id,
            expected_head=sha, expected_base_branch="loop/acme+sub+repo-1",
        )
        self.assertTrue(res.merged)
        self.assertEqual(res.status, "merged")
        puts = [c for c in server.calls if c["method"] == "PUT" and c["endpoint"].endswith("/merge")]
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0]["endpoint"], "projects/acme%2Fsub%2Frepo/merge_requests/12/merge")
        self.assertEqual(puts[0]["headers"].get("content-type"), "application/json")
        self.assertEqual(
            puts[0]["payload"],
            {"sha": sha, "auto_merge": False, "merge_when_pipeline_succeeds": False},
        )

        # B7 wrong owner -> ForgeAuthError, 0 new PUTs
        forge_wrong = GitLabForge(
            host="gitlab.example.local", scheme="http", owner="charlie",
            runner=server.runner, base_env={}, retry_sleep=lambda _: None,
        )
        with self.assertRaises(ForgeAuthError):
            forge_wrong.merge_pr(
                iss["ref"], "3.1#1", repo="acme/sub/repo", pr_id=pr_id,
                expected_head=sha, expected_base_branch="loop/acme+sub+repo-1",
            )
        self.assertEqual(len([c for c in server.calls if c["method"] == "PUT" and c["endpoint"].endswith("/merge")]), 1)

    def test_stage2_truncated_200_empty_object_429_and_403_queue_vs_auth_both_platforms(self) -> None:
        sha = "c" * 40
        base = "loop/team+api-1"

        # GitHub cases
        gh_cases = (
            ("200_empty_obj", _gh_http(200, "OK", {}), 0, ForgeNetworkError, True),
            ("200_truncated", b"HTTP/2.0 200 OK\r\nContent-Type: application/json\r\n\r\n{\"merged\":", 0, ForgeNetworkError, True),
            ("200_nonzero_rc", _gh_http(200, "OK", {"merged": True}), 1, ForgeNetworkError, True),
            ("429_rate_limit", _gh_http(429, "Too Many Requests", {"message": "slow down"}, headers={"Retry-After": "60"}), 1, ForgeRateLimitError, False),
            ("403_rate_limit", _gh_http(403, "Forbidden", {"message": "API rate limit exceeded"}, headers={"X-RateLimit-Remaining": "0"}), 1, ForgeRateLimitError, False),
            ("403_auth", _gh_http(403, "Forbidden", {"message": "Resource not accessible by integration"}), 1, ForgeAuthError, None),
        )
        for label, stdout_bytes, rc, exc_cls, expected_sent in gh_cases:
            with self.subTest(platform="github", case=label):
                server = MockGitHubServer()
                forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=lambda _: None)
                iss = forge.create_issue("team/api", "t", "b", "alice", labels=["loop"])
                pr_id = server.seed_pr("team/api", number=5, head=sha, head_branch="feat", base_branch=base)

                def _override(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
                    del b, env
                    if m == "PUT" and ep.endswith("/merge"):
                        return _proc(["gh"], stdout=stdout_bytes, rc=rc)
                    return None

                server.custom_handler = _override
                with self.assertRaises(exc_cls) as cm:
                    forge.merge_pr(iss["ref"], "3.1#1", repo="team/api", pr_id=pr_id, expected_head=sha, expected_base_branch=base)
                if expected_sent is not None:
                    self.assertIs(getattr(cm.exception, "sent", None), expected_sent)

        # GitHub 403 merge queue rejection -> rejected_auto_merge_or_queue (NOT ForgeAuthError)
        server_q = MockGitHubServer()
        forge_q = GitHubForge(owner="alice", runner=server_q, base_env={}, retry_sleep=lambda _: None)
        iss_q = forge_q.create_issue("team/api", "t", "b", "alice", labels=["loop"])
        pr_q = server_q.seed_pr("team/api", number=6, head=sha, head_branch="feat", base_branch=base)
        server_q.custom_handler = lambda m, ep, b, env: (
            _proc(["gh"], stdout=_gh_http(403, "Forbidden", {"message": "Pull request must be merged via merge queue"}), rc=1)
            if (m == "PUT" and ep.endswith("/merge")) else None
        )
        res_q = forge_q.merge_pr(iss_q["ref"], "3.1#1", repo="team/api", pr_id=pr_q, expected_head=sha, expected_base_branch=base)
        self.assertEqual(res_q.status, "rejected_auto_merge_or_queue")

        # GitLab cases: 200 {}, truncated 200, 429, rate-limit 403
        gl_cases = (
            ("200_empty_obj", _gl_http("HTTP/1.1 200 OK", {}), 0, ForgeNetworkError, True),
            ("200_truncated", b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n{\"state\":", 0, ForgeNetworkError, True),
            ("429_rate_limit", _gl_http("HTTP/1.1 429 Too Many Requests", {"message": "Retry later"}, headers={"Retry-After": "30"}), 1, ForgeRateLimitError, False),
            ("403_rate_limit", _gl_http("HTTP/1.1 403 Forbidden", {"message": "Too many requests"}, headers={"RateLimit-Remaining": "0"}), 1, ForgeRateLimitError, False),
        )
        for label, stdout_bytes, rc, exc_cls, expected_sent in gl_cases:
            with self.subTest(platform="gitlab", case=label):
                gl_srv = _OfflineGitLabServer()
                orig_runner = gl_srv.runner

                def _wrapped_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                    if cmd[:2] == ["glab", "api"]:
                        _, m, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                        if m == "PUT" and ep.endswith("/merge"):
                            return subprocess.CompletedProcess(list(cmd), rc, stdout=stdout_bytes, stderr=b"")
                    return orig_runner(cmd, **kwargs)

                forge_gl = GitLabForge(host="gitlab.example.com", owner="alice", runner=_wrapped_runner, base_env={}, retry_sleep=lambda _: None)
                iss_gl = forge_gl.create_issue("g/api", "t", "b", "alice", labels=["loop"])
                pr_gl = gl_srv.seed_mr("g/api", number=9, head=sha, head_branch="feat", base_branch=base)
                with self.assertRaises(exc_cls) as cm:
                    forge_gl.merge_pr(iss_gl["ref"], "3.1#1", repo="g/api", pr_id=pr_gl, expected_head=sha, expected_base_branch=base)
                self.assertIs(getattr(cm.exception, "sent", None), expected_sent)


class TestStage1PrePutNormalizationAndServerDateGuard(unittest.TestCase):
    """Verify Stage-1 errors normalize to sent=False (0 PUT, 0 pending) and server Date cross-second wait."""

    def test_stage1_pre_put_get_eof_and_429_normalize_to_sent_false_zero_put_zero_pending(self) -> None:
        sha = "d" * 40
        for platform in ("github", "gitlab"):
            for fault in ("eof", "429"):
                with self.subTest(platform=platform, fault=fault):
                    with tempfile.TemporaryDirectory() as tmp:
                        home = Path(tmp) / "home"
                        if platform == "github":
                            srv = MockGitHubServer()
                            forge: Any = GitHubForge(owner="alice", runner=srv, base_env={}, retry_sleep=lambda _: None)
                            repo, pr_id = "team/api", "team/api#21"
                            issue_ref, _, _, action_key = _seed_merge_ready_on_real_forge(
                                forge, home, repo=repo, pr_id=pr_id, head=sha,
                                server_seed_pr=lambda base, br: srv.seed_pr(
                                    repo, number=21, head=sha, head_branch=br, base_branch=base, required_ci={"ci": "pass"}
                                ),
                            )
                            # Let cmd_merge prechecks finish, then inject fault ONLY during merge_pr Stage-1 PR GET
                            orig_merge_pr = forge.merge_pr

                            def _inject_in_merge(*args: Any, **kwargs: Any) -> MergeResult:
                                def _fault_handler(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
                                    del b, env
                                    if m == "GET" and ep == "repos/team/api/pulls/21":
                                        if fault == "eof":
                                            return _proc(["gh"], stdout=b"", stderr=b"unexpected EOF", rc=1)
                                        return _proc(["gh"], stdout=_gh_http(429, "Too Many Requests", {"message": "limit"}, headers={"Retry-After": "10"}), rc=1)
                                    return None
                                srv.custom_handler = _fault_handler
                                return orig_merge_pr(*args, **kwargs)

                            forge.merge_pr = _inject_in_merge
                            rc, out, _ = _run_cmd_merge(forge, home, {"owner": "alice", "repos": [repo]}, action_key)
                            put_calls = [c for c in srv.calls if c["kind"] == "api" and c["method"] == "PUT"]
                        else:
                            gl_srv = _OfflineGitLabServer()
                            inject = {"active": False}
                            orig_runner = gl_srv.runner

                            def _gl_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                                if inject["active"] and cmd[:2] == ["glab", "api"]:
                                    _, m, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                                    if m == "GET" and ep.split("?", 1)[0] == "projects/g%2Fapi/merge_requests/21":
                                        if fault == "eof":
                                            return subprocess.CompletedProcess(list(cmd), 1, stdout=b"", stderr=b"unexpected EOF")
                                        return subprocess.CompletedProcess(
                                            list(cmd), 1,
                                            stdout=_gl_http("HTTP/1.1 429 Too Many Requests", {"message": "limit"}, headers={"Retry-After": "10"}),
                                            stderr=b"",
                                        )
                                return orig_runner(cmd, **kwargs)

                            forge = GitLabForge(host="gitlab.example.com", owner="alice", runner=_gl_runner, base_env={}, retry_sleep=lambda _: None)
                            repo, pr_id = "g/api", "g/api!21"
                            issue_ref, _, _, action_key = _seed_merge_ready_on_real_forge(
                                forge, home, repo=repo, pr_id=pr_id, head=sha,
                                server_seed_pr=lambda base, br: gl_srv.seed_mr(
                                    repo, number=21, head=sha, head_branch=br, base_branch=base, required_ci={"ci": "pass"}
                                ),
                            )
                            orig_merge_pr = forge.merge_pr

                            def _inject_gl(*args: Any, **kwargs: Any) -> MergeResult:
                                inject["active"] = True
                                return orig_merge_pr(*args, **kwargs)

                            forge.merge_pr = _inject_gl
                            rc, out, _ = _run_cmd_merge(forge, home, {"owner": "alice", "repos": [repo]}, action_key)
                            put_calls = [c for c in gl_srv.calls if c["method"] == "PUT" and c["endpoint"].endswith("/merge")]

                        self.assertEqual(rc, 3)
                        self.assertEqual(out.get("status"), "待重试")
                        self.assertFalse(out.get("merged"))
                        self.assertEqual(put_calls, [], "Stage-1 pre-PUT failure must emit ZERO PUT requests")
                        self.assertTrue(home.exists())
                        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                            self.assertIsNone(MergePendingStore(fallback_dir=home).load(issue_ref, "3.1#1"))
                        pending_dir = home / "merge-pending"
                        self.assertEqual(list(pending_dir.glob("*.json")) if pending_dir.exists() else [], [])

    def test_server_date_wait_ignores_ahead_local_clock_zero_wait_between_final_get_and_put_and_aborts_same_second(self) -> None:
        sha = "e" * 40
        base = "loop/team+api-1"
        crit_sec = 1796558400  # 2026-12-06T12:00:00Z
        crit_iso = _iso_utc(crit_sec)

        # Case 1: Local clock is +120s ahead, server Date starts at crit_sec then advances to crit_sec+1 after 1 sleep
        events: list[str] = []
        pr_get_count = {"n": 0}
        server = MockGitHubServer()
        forge = GitHubForge(
            owner="alice", runner=server, base_env={},
            retry_sleep=lambda secs: events.append(f"sleep:{secs:.2f}"),
        )
        iss = forge.create_issue("team/api", "ClockTest", "body", "alice", labels=["loop"])
        pr_id = server.seed_pr("team/api", number=30, head=sha, head_branch="feat", base_branch=base)
        confirm_rec = {
            "v": 1, "kind": "confirm", "key": f"confirm:ask:合并进基线:3.1#1:{pr_token(pr_id)}:{sha[:8]}",
            "by": "用户", "stage": "3.1", "attempt": 1, "refs": [], "decision": "同意", "pr": pr_id, "head": sha, "at": crit_iso,
        }
        c = forge.add_comment(iss["ref"], render_record_comment("ClockTest", confirm_rec, "ok"), author="alice")
        server.comment_index[c["id"]][2]["created_at"] = crit_iso

        def _date_stepping_handler(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
            del b, env
            events.append(f"{m} {ep}")
            if m == "GET" and ep == "repos/team/api/pulls/30":
                pr_get_count["n"] += 1
                sec = crit_sec if pr_get_count["n"] == 1 else (crit_sec + 1)
                return _proc(["gh"], stdout=_gh_http(200, "OK", server.prs["team/api"][30], headers={"Date": _http_date(sec)}), rc=0)
            return None

        server.custom_handler = _date_stepping_handler
        with mock.patch("time.time", return_value=float(crit_sec + 120)):
            res = forge.merge_pr(iss["ref"], "3.1#1", repo="team/api", pr_id=pr_id, expected_head=sha, expected_base_branch=base)
        self.assertTrue(res.merged)
        self.assertEqual(res.status, "merged")
        self.assertTrue(any(e.startswith("sleep:") for e in events), f"must wait despite ahead local clock: {events}")
        put_idx = events.index("PUT repos/team/api/pulls/30/merge")
        self.assertEqual(events[put_idx - 1], "GET repos/team/api/pulls/30", f"final GET must immediately precede PUT with zero intermediate calls or sleeps: {events}")
        self.assertFalse(any(e.startswith("sleep:") for e in events[put_idx - 1 : put_idx]), events)

        # Case 2: Server Date stays stuck on same second -> aborts with sent=False and ZERO PUTs
        server2 = MockGitHubServer()
        sleeps2: list[float] = []
        forge2 = GitHubForge(owner="alice", runner=server2, base_env={}, retry_sleep=sleeps2.append)
        iss2 = forge2.create_issue("team/api", "StuckClock", "body", "alice", labels=["loop"])
        pr2 = server2.seed_pr("team/api", number=31, head=sha, head_branch="feat", base_branch=base)
        c2 = forge2.add_comment(iss2["ref"], render_record_comment("StuckClock", confirm_rec, "ok"), author="alice")
        server2.comment_index[c2["id"]][2]["created_at"] = crit_iso
        server2.custom_handler = lambda m, ep, b, env: (
            _proc(["gh"], stdout=_gh_http(200, "OK", server2.prs["team/api"][31], headers={"Date": _http_date(crit_sec)}), rc=0)
            if (m == "GET" and ep == "repos/team/api/pulls/31") else None
        )
        with self.assertRaises(ForgeNetworkError) as cm:
            forge2.merge_pr(iss2["ref"], "3.1#1", repo="team/api", pr_id=pr2, expected_head=sha, expected_base_branch=base)
        self.assertIs(cm.exception.sent, False)
        self.assertGreaterEqual(len(sleeps2), 1)
        self.assertEqual([c for c in server2.calls if c["kind"] == "api" and c["method"] == "PUT"], [])

        # Case 3: Voided critical comment at crit_sec is ignored (no wait needed even if Date == crit_sec)
        server3 = MockGitHubServer()
        sleeps3: list[float] = []
        forge3 = GitHubForge(owner="alice", runner=server3, base_env={}, retry_sleep=sleeps3.append)
        iss3 = forge3.create_issue("team/api", "VoidedCrit", "body", "alice", labels=["loop"])
        pr3 = server3.seed_pr("team/api", number=32, head=sha, head_branch="feat", base_branch=base)
        c3 = forge3.add_comment(iss3["ref"], render_record_comment("VoidedCrit", confirm_rec, "ok"), author="alice")
        server3.comment_index[c3["id"]][2]["created_at"] = crit_iso
        void_rec = {"v": 1, "kind": "void", "key": f"void:{c3['id']}", "by": "搭档", "stage": "", "refs": [], "comment": c3["id"], "reason": "test", "at": crit_iso}
        forge3.add_comment(iss3["ref"], render_record_comment("VoidedCrit", void_rec, "void"), author="alice")
        server3.custom_handler = lambda m, ep, b, env: (
            _proc(["gh"], stdout=_gh_http(200, "OK", server3.prs["team/api"][32], headers={"Date": _http_date(crit_sec)}), rc=0)
            if (m == "GET" and ep == "repos/team/api/pulls/32") else None
        )
        res3 = forge3.merge_pr(iss3["ref"], "3.1#1", repo="team/api", pr_id=pr3, expected_head=sha, expected_base_branch=base)
        self.assertTrue(res3.merged)
        self.assertEqual(sleeps3, [])

    def test_unpinned_credential_rechecks_after_cross_second_wait_blocking_account_switch_both_platforms(self) -> None:
        sha = "a" * 40
        base = "loop/team+api-1"
        crit_sec = 1796558400
        crit_iso = _iso_utc(crit_sec)

        # GitHub unpinned: CLI switches from alice -> bob during cross-second sleep -> ForgeAuthError, 0 PUTs
        gh_srv = MockGitHubServer(active_token="ghp_alice_unpinned_1", active_login="alice")
        gh_srv.tokens["ghp_bob_unpinned_2"] = "bob"
        pr_gets = {"n": 0}

        def _gh_sleep(_: float) -> None:
            gh_srv.active_cli_token = "ghp_bob_unpinned_2"

        gh_forge = GitHubForge(
            owner="alice", resolve_token=False, runner=gh_srv, base_env={}, retry_sleep=_gh_sleep
        )
        iss = gh_forge.create_issue("team/api", "SwitchGH", "b", "alice", labels=["loop"])
        pr_id = gh_srv.seed_pr("team/api", number=81, head=sha, head_branch="feat", base_branch=base)
        confirm_rec = {
            "v": 1, "kind": "confirm", "key": f"confirm:ask:合并进基线:3.1#1:{pr_token(pr_id)}:{sha[:8]}",
            "by": "用户", "stage": "3.1", "attempt": 1, "refs": [], "decision": "同意", "pr": pr_id, "head": sha, "at": crit_iso,
        }
        c = gh_forge.add_comment(iss["ref"], render_record_comment("SwitchGH", confirm_rec, "ok"), author="alice")
        gh_srv.comment_index[c["id"]][2]["created_at"] = crit_iso

        def _gh_step(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
            del b, env
            if m == "GET" and ep == "repos/team/api/pulls/81":
                pr_gets["n"] += 1
                sec = crit_sec if pr_gets["n"] == 1 else (crit_sec + 1)
                return _proc(["gh"], stdout=_gh_http(200, "OK", gh_srv.prs["team/api"][81], headers={"Date": _http_date(sec)}), rc=0)
            return None

        gh_srv.custom_handler = _gh_step
        with self.assertRaises(ForgeAuthError):
            gh_forge.merge_pr(iss["ref"], "3.1#1", repo="team/api", pr_id=pr_id, expected_head=sha, expected_base_branch=base)
        self.assertEqual([x for x in gh_srv.calls if x["kind"] == "api" and x["method"] == "PUT"], [])

        # GitLab unpinned: CLI switches from alice -> bob during cross-second sleep -> ForgeAuthError, 0 PUTs
        gl_srv = _OfflineGitLabServer(auth_user="alice")
        gl_gets = {"n": 0}
        orig_runner = gl_srv.runner

        def _gl_sleep(_: float) -> None:
            gl_srv.auth_user = "bob"

        def _gl_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            if cmd[:2] == ["glab", "api"]:
                _, m, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                if m == "GET" and ep.split("?", 1)[0] == "projects/g%2Fapi/merge_requests/81":
                    gl_gets["n"] += 1
                    sec = crit_sec if gl_gets["n"] == 1 else (crit_sec + 1)
                    return subprocess.CompletedProcess(
                        list(cmd), 0,
                        stdout=_gl_http("HTTP/1.1 200 OK", gl_srv.mrs["g/api"][81], headers={"Date": _http_date(sec)}),
                        stderr=b"",
                    )
            return orig_runner(cmd, **kwargs)

        gl_forge = GitLabForge(
            host="gitlab.example.com", owner="alice", resolve_token=False,
            runner=_gl_runner, base_env={}, retry_sleep=_gl_sleep,
        )
        gl_iss = gl_forge.create_issue("g/api", "SwitchGL", "b", "alice", labels=["loop"])
        gl_pr = gl_srv.seed_mr("g/api", number=81, head=sha, head_branch="feat", base_branch=base)
        confirm_gl = {**confirm_rec, "key": f"confirm:ask:合并进基线:3.1#1:{pr_token(gl_pr)}:{sha[:8]}", "pr": gl_pr}
        gl_forge.add_comment(gl_iss["ref"], render_record_comment("SwitchGL", confirm_gl, "ok"), author="alice")
        gl_srv.notes[("g/api", 1)][-1]["created_at"] = crit_iso

        with self.assertRaises(ForgeAuthError):
            gl_forge.merge_pr(gl_iss["ref"], "3.1#1", repo="g/api", pr_id=gl_pr, expected_head=sha, expected_base_branch=base)
        self.assertEqual([x for x in gl_srv.calls if x["method"] == "PUT" and x["endpoint"].endswith("/merge")], [])

        # Final-GET retry sleep (GitHub mergeable=None / GitLab checking) also rechecks unpinned identity before next GET
        gh_srv2 = MockGitHubServer(active_token="ghp_alice_retry_1", active_login="alice")
        gh_srv2.tokens["ghp_bob_retry_2"] = "bob"
        gh_retry_gets = {"n": 0}
        gh_forge2 = GitHubForge(
            owner="alice", resolve_token=False, runner=gh_srv2, base_env={},
            retry_sleep=lambda _: setattr(gh_srv2, "active_cli_token", "ghp_bob_retry_2"),
        )
        iss2 = gh_forge2.create_issue("team/api", "RetrySwitchGH", "b", "alice", labels=["loop"])
        pr2 = gh_srv2.seed_pr("team/api", number=83, head=sha, head_branch="feat", base_branch=base, mergeable_override=None)

        def _gh_mergeable_step(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
            del b, env
            if m == "GET" and ep == "repos/team/api/pulls/83":
                gh_retry_gets["n"] += 1
                pr_obj = dict(gh_srv2.prs["team/api"][83])
                pr_obj["mergeable"] = None if gh_retry_gets["n"] == 1 else True
                return _proc(["gh"], stdout=_gh_http(200, "OK", pr_obj), rc=0)
            return None

        gh_srv2.custom_handler = _gh_mergeable_step
        with self.assertRaises(ForgeAuthError):
            gh_forge2.merge_pr(iss2["ref"], "3.1#1", repo="team/api", pr_id=pr2, expected_head=sha, expected_base_branch=base)
        self.assertEqual([x for x in gh_srv2.calls if x["kind"] == "api" and x["method"] == "PUT"], [])

        gl_srv2 = _OfflineGitLabServer(auth_user="alice")
        gl_retry_gets = {"n": 0}
        orig_runner2 = gl_srv2.runner

        def _gl_checking_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            if cmd[:2] == ["glab", "api"]:
                _, m, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                if m == "GET" and ep.split("?", 1)[0] == "projects/g%2Fapi/merge_requests/83":
                    gl_retry_gets["n"] += 1
                    mr_obj = dict(gl_srv2.mrs["g/api"][83])
                    mr_obj["merge_status"] = "checking" if gl_retry_gets["n"] == 1 else "can_be_merged"
                    mr_obj.pop("detailed_merge_status", None)
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_gl_http("HTTP/1.1 200 OK", mr_obj), stderr=b"")
            return orig_runner2(cmd, **kwargs)

        gl_forge2 = GitLabForge(
            host="gitlab.example.com", owner="alice", resolve_token=False, runner=_gl_checking_runner, base_env={},
            retry_sleep=lambda _: setattr(gl_srv2, "auth_user", "bob"),
        )
        gl_iss2 = gl_forge2.create_issue("g/api", "RetrySwitchGL", "b", "alice", labels=["loop"])
        gl_pr2 = gl_srv2.seed_mr("g/api", number=83, head=sha, head_branch="feat", base_branch=base)
        with self.assertRaises(ForgeAuthError):
            gl_forge2.merge_pr(gl_iss2["ref"], "3.1#1", repo="g/api", pr_id=gl_pr2, expected_head=sha, expected_base_branch=base)
        self.assertEqual([x for x in gl_srv2.calls if x["method"] == "PUT" and x["endpoint"].endswith("/merge")], [])

    def test_stage1_excludes_verified_duplicate_delivery_from_cross_second_wait(self) -> None:
        sha = "b" * 40
        base = "loop/team+api-1"
        early_sec = 1796558390  # 11:59:50Z
        dup_sec = 1796558400    # 12:00:00Z (equals server Date!)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            wl = JsonlWriteLogStore(home / "write-log.jsonl")
            srv = MockGitHubServer()
            sleeps: list[float] = []
            forge = GitHubForge(owner="alice", runner=srv, base_env={}, retry_sleep=sleeps.append)
            iss = forge.create_issue("team/api", "DupTest", "b", "alice", labels=["loop"])
            ref = iss["ref"]
            pr_id = srv.seed_pr("team/api", number=82, head=sha, head_branch="feat", base_branch=base)

            rcpt_rec = {
                "v": 1, "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                "at": _iso_utc(early_sec),
            }
            rendered = render_record_comment("DupTest", rcpt_rec, "回执")
            c1 = forge.add_comment(ref, rendered, author="alice")
            srv.comment_index[c1["id"]][2]["created_at"] = _iso_utc(early_sec)
            wl.append(
                ref,
                c1,
                rcpt_rec,
                extra={
                    "semantic_hash": comment_semantic_hash(c1),
                    "pre_write_max_comment_id": c1["id"] - 1,
                    "brief_key": "brief:3.1#1",
                },
            )

            # Late duplicate delivery lands at dup_sec (same second as server Date) with identical semantic payload
            c_dup = forge.add_comment(ref, rendered, author="alice")
            srv.comment_index[c_dup["id"]][2]["created_at"] = _iso_utc(dup_sec)

            srv.custom_handler = lambda m, ep, b, env: (
                _proc(["gh"], stdout=_gh_http(200, "OK", srv.prs["team/api"][82], headers={"Date": _http_date(dup_sec)}), rc=0)
                if (m == "GET" and ep == "repos/team/api/pulls/82") else None
            )
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                res = forge.merge_pr(ref, "3.1#1", repo="team/api", pr_id=pr_id, expected_head=sha, expected_base_branch=base)
            self.assertTrue(res.merged)
            self.assertEqual(res.status, "merged")
            self.assertEqual(sleeps, [], "verified duplicate_delivery must not trigger Stage-1 cross-second wait")
            self.assertEqual(len([c for c in srv.calls if c["kind"] == "api" and c["method"] == "PUT"]), 1)


class TestStage3WrappedRereadAndAntiDriftEndToEnd(unittest.TestCase):
    """Verify Stage-3 re-read timeout safety, D2 same-SHA retarget merged_drift, B1 order check, and GitLab locked->merged."""

    def test_stage3_reread_timeout_preserves_definitive_405_406_409_422_rejections_both_platforms(self) -> None:
        sha = "f" * 40
        base = "loop/team+api-1"

        gh_rejects = (
            (409, {"message": "Head branch was modified"}, "head_mismatch"),
            (405, {"message": "Pull Request is not mergeable"}, "conflict"),
            (405, {"message": "Pull request must be merged via merge queue"}, "rejected_auto_merge_or_queue"),
            (422, {"message": "Required status check failed"}, "failed"),
        )
        for status_code, body_obj, expected_status in gh_rejects:
            with self.subTest(platform="github", code=status_code, expected=expected_status):
                server = MockGitHubServer()
                forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=lambda _: None)
                iss = forge.create_issue("team/api", "Stage3", "b", "alice", labels=["loop"])
                pr_id = server.seed_pr("team/api", number=40, head=sha, head_branch="feat", base_branch=base)
                seen_put = {"done": False}

                def _handler(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
                    del b, env
                    if m == "PUT" and ep.endswith("/merge"):
                        seen_put["done"] = True
                        return _proc(["gh"], stdout=_gh_http(status_code, "Rejected", body_obj), rc=1)
                    if seen_put["done"] and m == "GET" and ep == "repos/team/api/pulls/40":
                        raise subprocess.TimeoutExpired(["gh"], 30.0)
                    return None

                server.custom_handler = _handler
                res = forge.merge_pr(iss["ref"], "3.1#1", repo="team/api", pr_id=pr_id, expected_head=sha, expected_base_branch=base)
                self.assertFalse(res.merged)
                self.assertEqual(res.status, expected_status)

        gl_rejects = (
            (409, {"message": f"SHA does not match HEAD of source branch: {'9' * 40}"}, "head_mismatch"),
            (406, {"message": "Branch cannot be merged due to merge conflict"}, "conflict"),
            (405, {"message": "Merge train must be used"}, "rejected_auto_merge_or_queue"),
            (422, {"message": "Unresolved discussions"}, "failed"),
        )
        for status_code, body_obj, expected_status in gl_rejects:
            with self.subTest(platform="gitlab", code=status_code, expected=expected_status):
                gl_srv = _OfflineGitLabServer()
                orig_runner = gl_srv.runner
                seen_put = {"done": False}

                def _gl_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                    if cmd[:2] == ["glab", "api"]:
                        _, m, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                        if m == "PUT" and ep.endswith("/merge"):
                            seen_put["done"] = True
                            return subprocess.CompletedProcess(list(cmd), 1, stdout=_gl_http(f"HTTP/1.1 {status_code} Err", body_obj), stderr=b"")
                        if seen_put["done"] and m == "GET" and ep.split("?", 1)[0] == "projects/g%2Fapi/merge_requests/40":
                            raise subprocess.TimeoutExpired(list(cmd), 30.0)
                    return orig_runner(cmd, **kwargs)

                forge_gl = GitLabForge(host="gitlab.example.com", owner="alice", runner=_gl_runner, base_env={}, retry_sleep=lambda _: None)
                iss_gl = forge_gl.create_issue("g/api", "Stage3GL", "b", "alice", labels=["loop"])
                pr_gl = gl_srv.seed_mr("g/api", number=40, head=sha, head_branch="feat", base_branch=base)
                res = forge_gl.merge_pr(iss_gl["ref"], "3.1#1", repo="g/api", pr_id=pr_gl, expected_head=sha, expected_base_branch=base)
                self.assertFalse(res.merged)
                self.assertEqual(res.status, expected_status)

    def test_same_sha_retarget_race_to_main_and_loop_b_halts_with_merged_drift_both_platforms(self) -> None:
        sha = "1" * 40
        for platform in ("github", "gitlab"):
            for drifted_base in ("main", "loop/other-demand-99"):
                with self.subTest(platform=platform, drifted_base=drifted_base):
                    with tempfile.TemporaryDirectory() as tmp:
                        home = Path(tmp) / "home"
                        if platform == "github":
                            srv = MockGitHubServer()
                            forge: Any = GitHubForge(owner="alice", runner=srv, base_env={}, retry_sleep=lambda _: None)
                            repo, pr_id = "team/api", "team/api#50"
                            issue_ref, _, _, action_key = _seed_merge_ready_on_real_forge(
                                forge, home, repo=repo, pr_id=pr_id, head=sha,
                                confirm_at="2026-12-06T11:59:50Z",
                                server_seed_pr=lambda base, br: srv.seed_pr(
                                    repo, number=50, head=sha, head_branch=br, base_branch=base, required_ci={"ci": "pass"}
                                ),
                            )

                            def _drift_put(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
                                del b, env
                                if m == "PUT" and ep == "repos/team/api/pulls/50/merge":
                                    # Simulate single-RTT retarget right before server commits merge
                                    pr_obj = srv.prs[repo][50]
                                    pr_obj["base"]["ref"] = drifted_base
                                    pr_obj["state"] = "closed"
                                    pr_obj["merged"] = True
                                    pr_obj["merged_at"] = "2026-12-06T12:00:05Z"
                                    return _proc(["gh"], stdout=_gh_http(200, "OK", {"sha": sha, "merged": True, "message": "merged"}), rc=0)
                                return None

                            srv.custom_handler = _drift_put
                            rc, out, _ = _run_cmd_merge(forge, home, {"owner": "alice", "repos": [repo]}, action_key)
                            put_calls = [c for c in srv.calls if c["kind"] == "api" and c["method"] == "PUT"]
                        else:
                            gl_srv = _OfflineGitLabServer()
                            orig_runner = gl_srv.runner

                            def _drift_gl(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                                if cmd[:2] == ["glab", "api"]:
                                    _, m, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                                    if m == "PUT" and ep == "projects/g%2Fapi/merge_requests/50/merge":
                                        mr_obj = gl_srv.mrs["g/api"][50]
                                        mr_obj["target_branch"] = drifted_base
                                        mr_obj["state"] = "merged"
                                        mr_obj["merged_at"] = "2026-12-06T12:00:05.123Z"
                                        gl_srv.calls.append({"method": "PUT", "endpoint": ep})
                                        return subprocess.CompletedProcess(list(cmd), 0, stdout=_gl_http("HTTP/1.1 200 OK", mr_obj), stderr=b"")
                                return orig_runner(cmd, **kwargs)

                            forge = GitLabForge(host="gitlab.example.com", owner="alice", runner=_drift_gl, base_env={}, retry_sleep=lambda _: None)
                            repo, pr_id = "g/api", "g/api!50"
                            issue_ref, _, _, action_key = _seed_merge_ready_on_real_forge(
                                forge, home, repo=repo, pr_id=pr_id, head=sha,
                                confirm_at="2026-12-06T11:59:50Z",
                                server_seed_pr=lambda base, br: gl_srv.seed_mr(
                                    repo, number=50, head=sha, head_branch=br, base_branch=base, required_ci={"ci": "pass"}
                                ),
                            )
                            for n in gl_srv.notes[(repo, 1)]:
                                n["created_at"] = "2026-12-06T11:59:50.100Z"
                            rc, out, _ = _run_cmd_merge(forge, home, {"owner": "alice", "repos": [repo]}, action_key)
                            put_calls = [c for c in gl_srv.calls if c["method"] == "PUT" and c["endpoint"].endswith("/merge")]

                        self.assertEqual(len(put_calls), 1)
                        self.assertEqual(rc, 3)
                        self.assertEqual(out.get("status"), "待确认")
                        self.assertFalse(out.get("merged"))
                        self.assertEqual(out.get("merge_status"), "merged_drift")

                        # Re-running cmd_merge stays halted via Step 0 with ZERO additional PUTs
                        rc2, out2, _ = _run_cmd_merge(forge, home, {"owner": "alice", "repos": [repo]}, action_key)
                        self.assertEqual(rc2, 3)
                        self.assertEqual(out2.get("merge_status"), "merged_drift")
                        total_puts = (
                            [c for c in srv.calls if c["kind"] == "api" and c["method"] == "PUT"]
                            if platform == "github"
                            else [c for c in gl_srv.calls if c["method"] == "PUT" and c["endpoint"].endswith("/merge")]
                        )
                        self.assertEqual(len(total_puts), 1, "re-running cmd_merge on merged_drift must emit ZERO extra PUTs")

                        # Hydration also blocks next/close with merge_order_unknown
                        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                            hydrated = hydrate_issue_prs(forge, forge.get_issue(issue_ref), "alice")
                        self.assertTrue(hydrated["prs"]["3.1#1"].get("merge_order_unknown"))
                        self.assertNotIn("3.1#1", hydrated["merged_prs"])

    def test_b2_plus_b1_same_second_confirm_causal_witness_vs_unwitnessed_block(self) -> None:
        sha = "2" * 40
        # Subcase A (0.5): loop merge itself issues PUT and platform returns merged=True in same second as confirm
        # -> local witness anchors causal order cleanly, settles to rc=0, and backfills merged_at.
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            srv = MockGitHubServer()
            forge = GitHubForge(owner="alice", runner=srv, base_env={}, retry_sleep=lambda _: None)
            repo, pr_id = "team/api", "team/api#60"
            confirm_ts = "2026-12-06T11:59:55Z"
            issue_ref, _, _, action_key = _seed_merge_ready_on_real_forge(
                forge, home, repo=repo, pr_id=pr_id, head=sha, confirm_at=confirm_ts,
                server_seed_pr=lambda base, br: srv.seed_pr(
                    repo, number=60, head=sha, head_branch=br, base_branch=base, required_ci={"ci": "pass"}
                ),
            )
            confirm_cid = 0
            for c_obj in srv.comments[(repo, 1)]:
                if "同意合并" in c_obj["body"]:
                    c_obj["created_at"] = confirm_ts
                    confirm_cid = int(c_obj["id"])
            self.assertGreater(confirm_cid, 0)

            def _same_sec_put(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
                del b, env
                if m == "PUT" and ep == "repos/team/api/pulls/60/merge":
                    pr_obj = srv.prs[repo][60]
                    pr_obj["state"] = "closed"
                    pr_obj["merged"] = True
                    pr_obj["merged_at"] = confirm_ts
                    return _proc(["gh"], stdout=_gh_http(200, "OK", {"sha": sha, "merged": True}), rc=0)
                return None

            srv.custom_handler = _same_sec_put
            rc, out, _ = _run_cmd_merge(forge, home, {"owner": "alice", "repos": [repo]}, action_key)
            self.assertEqual(rc, 0, out)
            self.assertTrue(out.get("merged"), out)

            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                witness = MergeWitnessStore().load(issue_ref, "3.1#1")
                hydrated = hydrate_issue_prs(forge, forge.get_issue(issue_ref), "alice")
            self.assertIsNotNone(witness)
            assert witness is not None
            self.assertEqual(witness["confirm_cid"], confirm_cid)
            self.assertEqual(witness["merged_at"], confirm_ts)
            self.assertFalse(hydrated["prs"]["3.1#1"].get("merge_order_unknown"))
            self.assertGreaterEqual(hydrated["merged_prs"]["3.1#1"]["after_comment_id"], confirm_cid)

        # Subcase B: Same-second merge WITHOUT local witness (e.g. unknown_outcome / pre-merged not_open)
        # -> STILL blocks with rc=3, merge_order_unknown, persists MergePendingStore, zero extra PUTs on retry!
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            srv = MockGitHubServer()
            forge = GitHubForge(owner="alice", runner=srv, base_env={}, retry_sleep=lambda _: None)
            repo, pr_id = "team/api", "team/api#61"
            confirm_ts = "2026-12-06T11:59:55Z"
            issue_ref, _, _, action_key = _seed_merge_ready_on_real_forge(
                forge, home, repo=repo, pr_id=pr_id, head=sha, confirm_at=confirm_ts,
                server_seed_pr=lambda base, br: srv.seed_pr(
                    repo, number=61, head=sha, head_branch=br, base_branch=base, required_ci={"ci": "pass"}
                ),
            )
            for c_obj in srv.comments[(repo, 1)]:
                if "同意合并" in c_obj["body"]:
                    c_obj["created_at"] = confirm_ts

            # Simulate platform returning 502/unknown_outcome after external/uncertain same-second merge (no witness!)
            def _same_sec_uncertain(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
                del b, env
                if m == "PUT" and ep == "repos/team/api/pulls/61/merge":
                    pr_obj = srv.prs[repo][61]
                    pr_obj["state"] = "closed"
                    pr_obj["merged"] = True
                    pr_obj["merged_at"] = confirm_ts
                    return _proc(["gh"], stdout=_gh_http(502, "Bad Gateway", {"message": "bad gateway"}), rc=1)
                return None

            srv.custom_handler = _same_sec_uncertain
            rc, out, _ = _run_cmd_merge(forge, home, {"owner": "alice", "repos": [repo]}, action_key)
            self.assertEqual(rc, 3)
            self.assertEqual(out.get("status"), "待确认")
            self.assertFalse(out.get("merged"))
            self.assertEqual(out.get("merge_status"), "merge_order_unknown")

            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                pending = MergePendingStore().load(issue_ref, "3.1#1")
                self.assertIsNone(MergeWitnessStore().load(issue_ref, "3.1#1"))
            self.assertIsNotNone(pending)
            assert pending is not None
            self.assertEqual(pending["status"], "merge_order_unknown")

            # Re-running cmd_merge does NOT re-issue PUT and remains halted
            puts_before = len([c for c in srv.calls if c["kind"] == "api" and c["method"] == "PUT"])
            rc2, out2, _ = _run_cmd_merge(forge, home, {"owner": "alice", "repos": [repo]}, action_key)
            puts_after = len([c for c in srv.calls if c["kind"] == "api" and c["method"] == "PUT"])
            self.assertEqual(puts_after, puts_before)
            self.assertEqual(rc2, 3)
            self.assertEqual(out2.get("merge_status"), "merge_order_unknown")

    def test_gitlab_locked_to_merged_settlement_across_cmd_merge_reentry(self) -> None:
        sha = "3" * 40
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            gl_srv = _OfflineGitLabServer()
            orig_runner = gl_srv.runner
            phase = {"step": "initial"}

            def _locked_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                if cmd[:2] == ["glab", "api"]:
                    _, m, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                    if m == "PUT" and ep == "projects/g%2Fapi/merge_requests/70/merge":
                        mr_obj = gl_srv.mrs["g/api"][70]
                        mr_obj["state"] = "locked"
                        gl_srv.calls.append({"method": "PUT", "endpoint": ep})
                        return subprocess.CompletedProcess(list(cmd), 0, stdout=_gl_http("HTTP/1.1 200 OK", mr_obj), stderr=b"")
                return orig_runner(cmd, **kwargs)

            forge = GitLabForge(host="gitlab.example.com", owner="alice", runner=_locked_runner, base_env={}, retry_sleep=lambda _: None)
            repo, pr_id = "g/api", "g/api!70"
            issue_ref, _, _, action_key = _seed_merge_ready_on_real_forge(
                forge, home, repo=repo, pr_id=pr_id, head=sha,
                confirm_at="2026-12-06T11:59:50Z",
                server_seed_pr=lambda base, br: gl_srv.seed_mr(
                    repo, number=70, head=sha, head_branch=br, base_branch=base, required_ci={"ci": "pass"}
                ),
            )
            # Align note created_at strictly before merge
            for n in gl_srv.notes[(repo, 1)]:
                n["created_at"] = "2026-12-06T11:59:50.100Z"

            # First run: PUT returns state="locked" -> reread still "locked" -> saved pending, rc=3
            rc1, out1, _ = _run_cmd_merge(forge, home, {"owner": "alice", "repos": [repo]}, action_key)
            self.assertEqual(rc1, 3)
            self.assertEqual(out1.get("status"), "待确认")
            self.assertTrue(out1.get("pending"))
            self.assertEqual(out1.get("merge_status"), "unknown_outcome")

            # Platform finishes async merge -> state="merged" with valid merged_at
            phase["step"] = "settled"
            gl_srv.mrs[repo][70]["state"] = "merged"
            gl_srv.mrs[repo][70]["merged_at"] = "2026-12-06T12:00:10.456Z"

            # Second run: Step 0 settles from pending with ZERO new PUTs -> status="新记", rc=0
            puts_before = len([c for c in gl_srv.calls if c["method"] == "PUT" and c["endpoint"].endswith("/merge")])
            rc2, out2, _ = _run_cmd_merge(forge, home, {"owner": "alice", "repos": [repo]}, action_key)
            puts_after = len([c for c in gl_srv.calls if c["method"] == "PUT" and c["endpoint"].endswith("/merge")])
            self.assertEqual(puts_after, puts_before)
            self.assertEqual(rc2, 0)
            self.assertEqual(out2.get("status"), "新记")
            self.assertTrue(out2.get("merged"))
            self.assertTrue(out2.get("settled_from_pending"))
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                self.assertIsNone(MergePendingStore().load(issue_ref, "3.1#1"))


class TestGitLab14MergeFixtureReplay(unittest.TestCase):
    """Offline replay of sanitized GitLab 14.0.12 merge HTTP captures (no detailed_merge_status / auto_merge)."""

    def test_gitlab14_wrong_sha_409_valid_sha_200_and_repeat_merge_405(self) -> None:
        real_sha = "11223344556677889900aabbccddeeff00112233"
        stale_sha = "0" * 40
        base = "loop/probe-base-14"

        mr_open_14: dict[str, Any] = {
            "id": 90003,
            "iid": 3,
            "project_id": 301,
            "title": "[loop-probe] GitLab 14 auto_merge false with valid SHA",
            "description": None,
            "state": "opened",
            "merged_at": None,
            "closed_at": None,
            "target_branch": base,
            "source_branch": "loopwork/probe-gitlab-14",
            "source_project_id": 301,
            "target_project_id": 301,
            "draft": False,
            "work_in_progress": False,
            "merge_when_pipeline_succeeds": False,
            "merge_status": "can_be_merged",
            "sha": real_sha,
            "merge_commit_sha": None,
            "web_url": "http://gitlab.example.local/acme/demo-repo/-/merge_requests/3",
            "has_conflicts": False,
            "blocking_discussions_resolved": True,
            "pipeline": None,
            "head_pipeline": None,
            "diff_refs": {"base_sha": "b" * 40, "head_sha": real_sha, "start_sha": "b" * 40},
        }
        # Deliberately omit `detailed_merge_status` and `auto_merge` (absent on real GitLab 14.0.12)
        assert "detailed_merge_status" not in mr_open_14
        assert "auto_merge" not in mr_open_14

        mr_state = {"obj": dict(mr_open_14), "force_put_409": False}
        put_records: list[tuple[dict[str, str], Any]] = []

        def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            _, m, ep, hdrs, payload = _parse_glab_cmd(cmd, kwargs.get("input"))
            if m == "GET" and ep == "user":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_gl_http("HTTP/1.1 200 OK", {"id": 101, "username": "alice"}), stderr=b"")
            if m == "GET" and ep == "version":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_gl_http("HTTP/1.1 200 OK", {"version": "14.0.12"}), stderr=b"")
            if m == "GET" and ep == "projects/acme%2Fdemo-repo/issues/1":
                return subprocess.CompletedProcess(
                    list(cmd), 0,
                    stdout=_gl_http("HTTP/1.1 200 OK", {"iid": 1, "title": "t", "description": "", "state": "opened", "labels": ["loop"], "assignees": [{"username": "alice"}]}),
                    stderr=b"",
                )
            if m == "GET" and ep.startswith("projects/acme%2Fdemo-repo/issues/1/notes"):
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_gl_http("HTTP/1.1 200 OK", []), stderr=b"")
            if m == "GET" and ep.split("?", 1)[0] == "projects/acme%2Fdemo-repo/merge_requests/3":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_gl_http("HTTP/1.1 200 OK", mr_state["obj"]), stderr=b"")
            if m == "PUT" and ep == "projects/acme%2Fdemo-repo/merge_requests/3/merge":
                assert hdrs.get("content-type") == "application/json"
                put_records.append((hdrs, payload))
                if mr_state["obj"]["state"] != "opened":
                    return subprocess.CompletedProcess(
                        list(cmd), 1,
                        stdout=_gl_http("HTTP/1.1 405 Method Not Allowed", {"message": "405 Method Not Allowed"}),
                        stderr=b"",
                    )
                if mr_state["force_put_409"] or (payload or {}).get("sha") != mr_state["obj"]["sha"]:
                    return subprocess.CompletedProcess(
                        list(cmd), 1,
                        stdout=_gl_http("HTTP/1.1 409 Conflict", {"message": f"SHA does not match HEAD of source branch: {real_sha}"}),
                        stderr=b"",
                    )
                merged_obj = dict(mr_state["obj"])
                merged_obj["state"] = "merged"
                merged_obj["merged_at"] = "2026-12-06T12:00:05.250+08:00"
                merged_obj["merge_commit_sha"] = "44556677889900aabbccddeeff00112233445566"
                mr_state["obj"] = merged_obj
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_gl_http("HTTP/1.1 200 OK", merged_obj), stderr=b"")
            raise AssertionError(f"unexpected {m} {ep}")

        forge = GitLabForge(
            host="gitlab.example.local", scheme="http", owner="alice",
            pinned_token="glpat-offline-14", runner=_runner, base_env={}, retry_sleep=lambda _: None,
        )

        # 1) Race: pre-GET sees stale_sha, PUT receives real GitLab 14.0.12 HTTP 409 -> head_mismatch (0 merge)
        mr_state["obj"]["sha"] = stale_sha
        mr_state["force_put_409"] = True
        r_409 = forge.merge_pr(
            "acme/demo-repo#1", "3.1#1", repo="acme/demo-repo", pr_id="acme/demo-repo!3",
            expected_head=stale_sha, expected_base_branch=base,
        )
        self.assertFalse(r_409.merged)
        self.assertEqual(r_409.status, "head_mismatch")
        self.assertEqual(mr_state["obj"]["state"], "opened")

        # 2) Valid SHA on GitLab 14.0.12 omits auto_merge and sends merge_when_pipeline_succeeds=False -> HTTP 200 state=merged
        mr_state["obj"]["sha"] = real_sha
        mr_state["force_put_409"] = False
        r_ok = forge.merge_pr(
            "acme/demo-repo#1", "3.1#1", repo="acme/demo-repo", pr_id="acme/demo-repo!3",
            expected_head=real_sha, expected_base_branch=base,
        )
        self.assertTrue(r_ok.merged)
        self.assertEqual(r_ok.status, "merged")
        self.assertEqual(
            put_records[-1][1],
            {"sha": real_sha, "merge_when_pipeline_succeeds": False},
        )

        # 3) Already-merged MR: direct Pre-GET sees merged -> not_open; even if raced into PUT 405 -> Stage-3 rereads merged -> not_open
        r_repeat = forge.merge_pr(
            "acme/demo-repo#1", "3.1#1", repo="acme/demo-repo", pr_id="acme/demo-repo!3",
            expected_head=real_sha, expected_base_branch=base,
        )
        self.assertFalse(r_repeat.merged)
        self.assertEqual(r_repeat.status, "not_open")

        # Simulate PUT 405 race on already-merged MR (Pre-GET still opened, PUT returns 14.0.12 405, Stage-3 sees merged)
        get_seq = {"n": 0}
        mr_state["obj"] = dict(mr_open_14)

        def _race_405_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            _, m, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
            if m == "GET" and ep.split("?", 1)[0] == "projects/acme%2Fdemo-repo/merge_requests/3":
                get_seq["n"] += 1
                if get_seq["n"] == 1:
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_gl_http("HTTP/1.1 200 OK", mr_open_14), stderr=b"")
                merged_obj = {**mr_open_14, "state": "merged", "merged_at": "2026-12-06T12:00:05.250+08:00"}
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_gl_http("HTTP/1.1 200 OK", merged_obj), stderr=b"")
            if m == "PUT" and ep == "projects/acme%2Fdemo-repo/merge_requests/3/merge":
                return subprocess.CompletedProcess(
                    list(cmd), 1,
                    stdout=_gl_http("HTTP/1.1 405 Method Not Allowed", {"message": "405 Method Not Allowed"}),
                    stderr=b"",
                )
            return _runner(cmd, **kwargs)

        forge_race = GitLabForge(
            host="gitlab.example.local", scheme="http", owner="alice",
            pinned_token="glpat-offline-14", runner=_race_405_runner, base_env={}, retry_sleep=lambda _: None,
        )
        r_405 = forge_race.merge_pr(
            "acme/demo-repo#1", "3.1#1", repo="acme/demo-repo", pr_id="acme/demo-repo!3",
            expected_head=real_sha, expected_base_branch=base,
        )
        self.assertFalse(r_405.merged)
        self.assertEqual(r_405.status, "not_open")
        self.assertEqual(len(get_args(MergeStatus)), 11)

    def test_gitlab14_generic_406_branch_cannot_be_merged_maps_to_failed_not_conflict(self) -> None:
        sha = "5" * 40
        base = "loop/probe-base-14"
        for mode, has_conflicts, msg, expected in (
            ("ff_rebase_reread_no_conflict", False, "Branch cannot be merged", "failed"),
            ("ff_rebase_reread_timeout", None, "Branch cannot be merged", "failed"),
            ("real_conflict_reread_true", True, "Branch cannot be merged", "conflict"),
            ("explicit_conflict_msg_timeout", None, "Branch cannot be merged due to merge conflict", "conflict"),
        ):
            with self.subTest(mode=mode):
                gl_srv = _OfflineGitLabServer()
                orig_runner = gl_srv.runner
                seen_put = {"done": False}

                def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                    if cmd[:2] == ["glab", "api"]:
                        _, m, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                        if m == "PUT" and ep.endswith("/merge"):
                            seen_put["done"] = True
                            return subprocess.CompletedProcess(
                                list(cmd), 1, stdout=_gl_http("HTTP/1.1 406 Not Acceptable", {"message": msg}), stderr=b""
                            )
                        if seen_put["done"] and m == "GET" and ep.split("?", 1)[0] == "projects/g%2Fapi/merge_requests/91":
                            if has_conflicts is None:
                                raise subprocess.TimeoutExpired(list(cmd), 30.0)
                            mr_14 = {
                                "iid": 91, "project_id": gl_srv._project_id("g/api"), "state": "opened",
                                "sha": sha, "source_branch": "feat", "target_branch": base,
                                "source_project_id": gl_srv._project_id("g/api"), "target_project_id": gl_srv._project_id("g/api"),
                                "has_conflicts": has_conflicts, "draft": False, "work_in_progress": False,
                                "merge_when_pipeline_succeeds": False, "merge_status": "cannot_be_merged",
                            }
                            return subprocess.CompletedProcess(list(cmd), 0, stdout=_gl_http("HTTP/1.1 200 OK", mr_14), stderr=b"")
                    return orig_runner(cmd, **kwargs)

                forge = GitLabForge(host="gitlab.example.com", owner="alice", runner=_runner, base_env={}, retry_sleep=lambda _: None)
                iss = forge.create_issue("g/api", "GL406", "b", "alice", labels=["loop"])
                pr_id = gl_srv.seed_mr("g/api", number=91, head=sha, head_branch="feat", base_branch=base)
                res = forge.merge_pr(iss["ref"], "3.1#1", repo="g/api", pr_id=pr_id, expected_head=sha, expected_base_branch=base)
                self.assertFalse(res.merged)
                self.assertEqual(res.status, expected)
                self.assertIn(msg, res.detail)

    def test_merge_method_policy_precedence_lock_and_gitlab_squash_and_rebase_rejection(self) -> None:
        from xxn_lite_loop.forge_merge import resolve_merge_method_policy
        from xxn_lite_loop.schema import ValidationError

        sha = "7" * 40
        base = "loop/acme+sub+repo-1"

        # 1) Policy helper precedence: repos_config > CLI > None; conflict rejected; GitLab rejects rebase
        self.assertEqual(
            resolve_merge_method_policy("github", "team/api", {"team/api": {"merge_method": "squash"}}, cli_merge_method="squash"),
            "squash",
        )
        self.assertEqual(
            resolve_merge_method_policy("github", "team/api", {}, cli_merge_method="rebase"),
            "rebase",
        )
        self.assertIsNone(resolve_merge_method_policy("gitlab", "acme/sub/repo", {}, cli_merge_method=None))
        with self.assertRaisesRegex(ValidationError, "锁定"):
            resolve_merge_method_policy("github", "team/api", {"team/api": {"merge_method": "squash"}}, cli_merge_method="merge")
        with self.assertRaisesRegex(ValidationError, "rebase"):
            resolve_merge_method_policy("gitlab", "acme/sub/repo", {"acme/sub/repo": {"merge_method": "rebase"}})
        with self.assertRaisesRegex(ValidationError, "rebase"):
            resolve_merge_method_policy("gitlab", "acme/sub/repo", {}, cli_merge_method="rebase")

        # 2) GitLab squash=True via repos_config, squash=False via CLI merge, rebase rejected with 0 PUTs
        gl_srv = _OfflineGitLabServer()
        gl_squash = GitLabForge(
            host="gitlab.example.local",
            scheme="http",
            owner="alice",
            repos_config={"acme/sub/repo": {"merge_method": "squash"}},
            runner=gl_srv.runner,
            base_env={},
            retry_sleep=lambda _: None,
        )
        iss_gl = gl_squash.create_issue("acme/sub/repo", "GL-SQ", "b", "alice", labels=["loop"])
        mr_sq = gl_srv.seed_mr("acme/sub/repo", number=21, head=sha, head_branch="feat/sq", base_branch=base)
        # Conflicting CLI override on locked repo -> ValidationError, 0 PUTs
        with self.assertRaisesRegex(ValidationError, "锁定"):
            gl_squash.merge_pr(
                iss_gl["ref"], "3.1#1", repo="acme/sub/repo", pr_id=mr_sq,
                expected_head=sha, expected_base_branch=base, merge_method="merge",
            )
        self.assertEqual([c for c in gl_srv.calls if c["method"] == "PUT" and c["endpoint"].endswith("/merge")], [])

        res_sq = gl_squash.merge_pr(
            iss_gl["ref"], "3.1#1", repo="acme/sub/repo", pr_id=mr_sq,
            expected_head=sha, expected_base_branch=base,
        )
        self.assertTrue(res_sq.merged)
        gl_puts = [c for c in gl_srv.calls if c["method"] == "PUT" and c["endpoint"].endswith("/merge")]
        self.assertEqual(len(gl_puts), 1)
        self.assertEqual(
            gl_puts[0]["payload"],
            {"sha": sha, "auto_merge": False, "merge_when_pipeline_succeeds": False, "squash": True},
        )

        # Unlocked GitLab repo: CLI merge_method="merge" passes squash=False; CLI "rebase" rejected with 0 PUTs
        gl_unlocked = GitLabForge(
            host="gitlab.example.local",
            scheme="http",
            owner="alice",
            repos_config={},
            runner=gl_srv.runner,
            base_env={},
            retry_sleep=lambda _: None,
        )
        mr_m = gl_srv.seed_mr("acme/sub/repo", number=22, head=sha, head_branch="feat/m", base_branch=base)
        with self.assertRaisesRegex(ValidationError, "rebase"):
            gl_unlocked.merge_pr(
                iss_gl["ref"], "3.2#1", repo="acme/sub/repo", pr_id=mr_m,
                expected_head=sha, expected_base_branch=base, merge_method="rebase",
            )
        self.assertEqual(len([c for c in gl_srv.calls if c["method"] == "PUT" and c["endpoint"].endswith("/merge")]), 1)
        res_m = gl_unlocked.merge_pr(
            iss_gl["ref"], "3.2#1", repo="acme/sub/repo", pr_id=mr_m,
            expected_head=sha, expected_base_branch=base, merge_method="merge",
        )
        self.assertTrue(res_m.merged)
        gl_puts_after = [c for c in gl_srv.calls if c["method"] == "PUT" and c["endpoint"].endswith("/merge")]
        self.assertEqual(len(gl_puts_after), 2)
        self.assertEqual(gl_puts_after[1]["payload"].get("squash"), False)

        # 3) GitHub locked repo rejects conflicting CLI override with 0 PUTs; unlocked repo honors CLI override
        gh_srv = MockGitHubServer()
        gh_locked = GitHubForge(
            owner="alice",
            repos_config={"team/locked": {"merge_method": "squash"}},
            runner=gh_srv,
            base_env={},
            retry_sleep=lambda _: None,
        )
        iss_gh = gh_locked.create_issue("team/locked", "GH-LK", "b", "alice", labels=["loop"])
        pr_gh = gh_srv.seed_pr("team/locked", number=31, head=sha, head_branch="feat/lk", base_branch="loop/team+locked-1")
        with self.assertRaisesRegex(ValidationError, "锁定"):
            gh_locked.merge_pr(
                iss_gh["ref"], "3.1#1", repo="team/locked", pr_id=pr_gh,
                expected_head=sha, expected_base_branch="loop/team+locked-1", merge_method="merge",
            )
        self.assertEqual([c for c in gh_srv.calls if c.get("kind") == "api" and c.get("method") == "PUT"], [])

        gh_unlocked = GitHubForge(
            owner="alice",
            repos_config={},
            runner=gh_srv,
            base_env={},
            retry_sleep=lambda _: None,
        )
        res_gh = gh_unlocked.merge_pr(
            iss_gh["ref"], "3.1#1", repo="team/locked", pr_id=pr_gh,
            expected_head=sha, expected_base_branch="loop/team+locked-1", merge_method="rebase",
        )
        self.assertTrue(res_gh.merged)
        gh_puts = [c for c in gh_srv.calls if c.get("kind") == "api" and c.get("method") == "PUT"]
        self.assertEqual(len(gh_puts), 1)
        self.assertEqual(gh_puts[0]["body"], {"sha": sha, "merge_method": "rebase"})

    def test_cli_loop_merge_rejects_conflicting_merge_method_at_stage_a_with_zero_writes(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from xxn_lite_loop import loop as loop_cli
        from xxn_lite_loop.store import FakeForge

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / ".xxn-loop"
            sched_dir = home / "roles" / "调度"
            sched_dir.mkdir(parents=True, exist_ok=True)
            store_path = root / "store.json"
            cfg_path = root / "config.json"
            repo = "team/api"
            sha = "9" * 40
            pr_id = f"{repo}#11"
            cfg_data = {
                "owner": "alice",
                "forge": "github",
                "repos": [repo],
                "repos_config": {repo: {"forge": "github", "merge_method": "squash"}},
            }
            cfg_path.write_text(json.dumps(cfg_data, ensure_ascii=False), encoding="utf-8")

            forge = FakeForge(str(store_path))

            def _seed_pr(expected_base: str, work_branch: str) -> None:
                forge.set_pr(
                    f"{repo}#1", "3.1#1", pr_id=pr_id, head=sha, state="open",
                    repo=repo, branch=work_branch, base_branch=expected_base,
                    ci="pass", body=f"Loop: {repo}#1\nUnit: 3.1#1",
                )

            ref, _, _, action_key = _seed_merge_ready_on_real_forge(
                forge, home, repo=repo, pr_id=pr_id, head=sha, server_seed_pr=_seed_pr
            )
            forge.save()

            pre_comments = len(forge.get_issue(ref)["comments"])
            prev_cwd = os.getcwd()
            os.chdir(sched_dir)
            try:
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                    out_buf, err_buf = io.StringIO(), io.StringIO()
                    with redirect_stdout(out_buf), redirect_stderr(err_buf):
                        rc = loop_cli.main([
                            "--store", str(store_path), "--config", str(cfg_path),
                            "merge", "--action", action_key, "--merge-method", "merge",
                        ])
            finally:
                os.chdir(prev_cwd)

            self.assertEqual(rc, 1, f"expected Stage A rc=1, got rc={rc} stdout={out_buf.getvalue()} stderr={err_buf.getvalue()}")
            self.assertIn("锁定", err_buf.getvalue())
            forge.reload()
            self.assertEqual(len(forge.get_issue(ref)["comments"]), pre_comments)
            self.assertFalse(forge.is_pr_merged(ref, "3.1#1", repo=repo, pr_id=pr_id))

            # Matching --merge-method squash passes Stage A and merges cleanly
            os.chdir(sched_dir)
            try:
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                    out_ok, err_ok = io.StringIO(), io.StringIO()
                    with redirect_stdout(out_ok), redirect_stderr(err_ok):
                        rc_ok = loop_cli.main([
                            "--store", str(store_path), "--config", str(cfg_path),
                            "merge", "--action", action_key, "--merge-method", "squash",
                        ])
            finally:
                os.chdir(prev_cwd)

            self.assertEqual(rc_ok, 0, f"expected rc=0, got rc={rc_ok} stdout={out_ok.getvalue()} stderr={err_ok.getvalue()}")
            forge.reload()
            self.assertTrue(forge.is_pr_merged(ref, "3.1#1", repo=repo, pr_id=pr_id))

    def test_cli_loop_merge_auto_gitlab_rebase_and_pending_conflict_zero_remote_writes(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from xxn_lite_loop import forge_factory, loop as loop_cli

        for pending_mode in (False, True):
            with self.subTest(pending_mode=pending_mode), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp) / "home"
                scheduler = home / "roles" / "调度"
                scheduler.mkdir(parents=True)
                server = _OfflineGitLabServer()
                repo, sha, pr = "g/api", "3" * 40, "g/api!70"
                config: dict[str, Any] = {
                    "forge": "gitlab" if pending_mode else "auto",
                    "host": "gitlab.example.com",
                    "owner": "alice",
                    "repos": [repo],
                }
                if pending_mode:
                    config["repos_config"] = {repo: {"forge": "gitlab", "merge_method": "squash"}}
                cfg_path = Path(tmp) / "config.json"
                cfg_path.write_text(json.dumps(config), encoding="utf-8")

                def runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                    if cmd[0] == "git":
                        return subprocess.CompletedProcess(list(cmd), 1, stdout=b"", stderr=b"")
                    if pending_mode and cmd[:2] == ["glab", "api"]:
                        _, method, endpoint, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                        if method == "PUT" and endpoint == "projects/g%2Fapi/merge_requests/70/merge":
                            mr = server.mrs[repo][70]
                            mr["state"] = "locked"
                            server.calls.append({"method": "PUT", "endpoint": endpoint})
                            return subprocess.CompletedProcess(
                                list(cmd), 0, stdout=_gl_http("HTTP/1.1 200 OK", mr), stderr=b""
                            )
                    return server.runner(cmd, **kwargs)

                forge = GitLabForge(
                    host="gitlab.example.com",
                    owner="alice",
                    repos_config=config.get("repos_config", {}),
                    runner=runner,
                    base_env={},
                    retry_sleep=lambda _: None,
                )

                def _seed(base: str, branch: str) -> None:
                    server.seed_mr(repo, number=70, head=sha, head_branch=branch, base_branch=base, required_ci={"ci": "pass"})
                    if not pending_mode:
                        server.mrs[repo][70]["diff_refs"] = {"start_sha": "a" * 40, "head_sha": sha}

                _, _, _, action = _seed_merge_ready_on_real_forge(
                    forge, home, repo=repo, pr_id=pr, head=sha, confirm_at="2026-12-06T11:59:50Z", server_seed_pr=_seed
                )
                for note in server.notes[(repo, 1)]:
                    note["created_at"] = "2026-12-06T11:59:50.100Z"

                orig_build = forge_factory.build_cli_runtime

                def _build_offline(args: Any, **kwargs: Any) -> Any:
                    return orig_build(args, runner=runner, **kwargs)

                def _run_cli(method: str) -> tuple[int, str, str]:
                    out, err = io.StringIO(), io.StringIO()
                    old_cwd = os.getcwd()
                    try:
                        os.chdir(scheduler)
                        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}), \
                             mock.patch.object(forge_factory, "build_cli_runtime", side_effect=_build_offline), \
                             redirect_stdout(out), redirect_stderr(err):
                            rc_c = loop_cli.main([
                                "--config", str(cfg_path), "merge", "--action", action, "--merge-method", method,
                            ])
                    finally:
                        os.chdir(old_cwd)
                    return rc_c, out.getvalue().strip(), err.getvalue().strip()

                if pending_mode:
                    rc1, _, err1 = _run_cli("squash")
                    self.assertEqual(rc1, 3, err1)
                    server.mrs[repo][70]["state"] = "merged"
                    server.mrs[repo][70]["merged_at"] = "2026-12-06T12:00:10.456Z"

                before_idx = len(server.calls)
                rc_bad, out_bad, err_bad = _run_cli("merge" if pending_mode else "rebase")
                writes = [
                    (c.get("method"), c.get("endpoint"))
                    for c in server.calls[before_idx:]
                    if c.get("method") in ("PUT", "POST", "PATCH", "DELETE")
                ]
                self.assertEqual(rc_bad, 1, f"expected rc=1, got rc={rc_bad} out={out_bad} err={err_bad}")
                self.assertEqual(writes, [], f"Stage A rejection must perform ZERO remote writes, saw: {writes}")
                if pending_mode:
                    self.assertIn("锁定", err_bad)
                    # Matching method still settles the pending merge cleanly
                    rc_settle, out_settle, err_settle = _run_cli("squash")
                    self.assertEqual(rc_settle, 0, err_settle)
                    self.assertTrue(json.loads(out_settle)["settled_from_pending"])
                else:
                    self.assertIn("rebase", err_bad)


if __name__ == "__main__":
    unittest.main()
