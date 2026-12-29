from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any
from urllib.parse import quote
from unittest.mock import patch

from gate.scenarios.run_scenarios import FULL_DESIGN_MD, ROLE_PARTNER, ROLE_SCHED, Harness, _plan_md, _run_md
from gate.tests.test_forge_github import _http_bytes
from xxn_lite_loop.engine import default_baseline_branch
from xxn_lite_loop.forge_factory import MultiRepoForge
from xxn_lite_loop.forge_github import GitHubForge
from xxn_lite_loop.forge_gitlab import GitLabForge
from xxn_lite_loop.loop import main


def _open_multi_repo_action(h: Harness, repos: list[str]) -> tuple[str, dict[str, Any]]:
    h.update_config(repos=repos)
    repo_lines = "\n".join([f"- 主仓：{repos[0]}", *(f"- 参与仓：{repo}" for repo in repos[1:])])
    design = FULL_DESIGN_MD.replace("- 主仓：xiet0104/demo", repo_lines)
    req = h.write_md("issue", f"---\nrepos: {json.dumps(repos)}\n---\n{design}")
    issue = json.loads(h.cli("new", "--repo", repos[0], "--title", "多仓基线", "--file", str(req), cwd_role=ROLE_PARTNER).stdout)["issue"]
    h.record_design(issue, design)
    h.record("plan", issue, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", issue, _run_md("on"), cwd_role=ROLE_PARTNER)
    action, = h.next(issue)["actions"]
    if action["type"] == "记确认（自动通过）":
        h.execute_action(action)
        action, = h.next(issue)["actions"]
    return issue, action


class TestBaselineBranchCreation(unittest.TestCase):
    def test_track_brief_preflight_and_pr_test_ancestry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(Path(tmp), "track-brief")
            api, web, plain = "team/api", "team/web", "team/jobs"
            h.update_config(repos_config={
                api: {"tracks": {"app": {"base": "dev/api", "test": "qa", "release": "stable",
                                         "default_test": "qa", "default_release": "stable"}}},
                web: {"tracks": {"app": {"base": "dev/web"}}},
            })
            issue, action = _open_multi_repo_action(h, [api, web, plain])
            baseline = default_baseline_branch(h.issue_data(issue))
            a, b, c, test, work = (ch * 40 for ch in "abcde")
            h.forge.reload()
            h.forge._ensure_repo(api).update(branch_heads={"dev/api": a, "qa": test, "stable": c})
            history = {f"old/{i}": c for i in range(225)}
            h.forge._ensure_repo(plain).update(branch_heads={"main": c, **history})
            h.forge.save()
            result = h.cli("brief", "--action", action["key"], cwd_role=ROLE_SCHED, expect_ok=False)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("dev/web", result.stderr)
            h.forge.reload()
            self.assertNotIn(baseline, h.forge.data["repos"][api]["branch_heads"])
            h.forge._ensure_repo(web).update(branch_heads={"dev/web": b})
            h.forge.save()
            brief = h.execute_action(action)
            h.forge.reload()
            for repo, sha in [(api, a), (web, b), (plain, c)]:
                self.assertEqual(h.forge.data["repos"][repo]["branch_heads"][baseline], sha)
            self.assertEqual(brief["baseline_sha"], {api: a, web: b, plain: c})
            self.assertEqual(brief["baseline_ref"], dict.fromkeys((api, web, plain), "refs/heads/" + baseline))
            self.assertEqual(len(h.forge.data["repos"][plain]["branch_heads"]), len(history) + 2)
            project = h.forge.data["repos"][api]
            project["branch_heads"][brief["branch"]] = work
            project["ancestry"] = {work: [test], test: [a], c: [a]}
            h.forge.save()
            args = ("pr", "create", "--brief", brief["fq_key"], "--title", "首个 PR", "--json")
            with patch.dict(os.environ, {"LOOP_SKIP_INDEP_CHECKER": "1"}):
                rejected = h.cli(*args, cwd_role=brief["workdir"][api], expect_ok=False)
                self.assertEqual(rejected.returncode, 1, rejected.stderr)
                self.assertIn("qa", rejected.stderr)
                project["ancestry"][work] = [c]
                h.forge.save()
                created = h.cli(*args, cwd_role=brief["workdir"][api])
                self.assertEqual(json.loads(created.stdout)["base_branch"], baseline)

    def test_unregistered_repo_rejects_brief_before_creating_any_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(Path(tmp), "baseline-unregistered-repo")
            main_repo, missing_repo = "team/api", "team/web"
            issue, action = _open_multi_repo_action(h, [main_repo, missing_repo])
            base = default_baseline_branch(h.issue_data(issue))
            h.update_config(baseline_anchors={main_repo: "a" * 40})
            h.forge.reload()
            h.forge.data["repos"][main_repo].update(default_branch="trunk", branch_heads={"trunk": "a" * 40})
            h.forge.save()
            before = h.store.read_bytes()
            router = MultiRepoForge(
                main_repo=main_repo, default_adapter=h.forge, repo_adapters={main_repo: h.forge}, repo_targets={},
            )
            out, err = io.StringIO(), io.StringIO()
            cwd = Path.cwd()
            try:
                os.chdir(h.loop_home / "roles" / "调度")
                with (
                    patch.dict(os.environ, {"XXN_LOOP_HOME": str(h.loop_home)}),
                    patch("xxn_lite_loop.store.FakeForge", return_value=router),
                    redirect_stdout(out), redirect_stderr(err),
                ):
                    rc = main(["--store", str(h.store), "--config", str(h.config), "brief", "--action", action["key"]])
            finally:
                os.chdir(cwd)
            self.assertEqual(rc, 1, out.getvalue() + err.getvalue())
            self.assertIn(f"仓库 {missing_repo!r} 未在多仓配置中登记", err.getvalue())
            self.assertEqual(h.store.read_bytes(), before)
            self.assertFalse((h.loop_home / "state" / "baseline-anchors.json").exists())
            h.forge.reload()
            self.assertNotIn(base, h.forge.data["repos"][main_repo]["branch_heads"])

    def test_delivery_brief_creates_missing_baselines_and_preserves_existing_ones(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(Path(tmp), "baseline-before-brief")
            main_repo, sub_repo, retried_repo = "team/api", "team/web", "team/jobs"
            repos = [main_repo, sub_repo, retried_repo]
            issue, action = _open_multi_repo_action(h, repos)
            self.assertEqual(action["type"], "开会话", action)
            base = default_baseline_branch(h.issue_data(issue))

            h.forge.reload()
            h.forge.data["repos"][main_repo].update(default_branch="release/stable", branch_heads={"release/stable": "a" * 40})
            h.forge.data["repos"][sub_repo] = {
                "issues": {}, "next_issue_number": 1, "default_branch": "trunk",
                "branch_heads": {"trunk": "b" * 40, base: "c" * 40},
            }
            h.forge.save()

            h.forge.inject_fault("ensure_baseline_branch", match_key=main_repo, sent=False)
            conn_error = h.cli("brief", "--action", action["key"], cwd_role=ROLE_SCHED, expect_ok=False)
            self.assertEqual(conn_error.returncode, 3, conn_error.stderr)
            h.forge.reload()
            self.assertNotIn(base, h.forge.data["repos"][main_repo]["branch_heads"])

            h.forge.inject_fault("ensure_baseline_branch", match_key=retried_repo, error="auth")
            partial = h.cli("brief", "--action", action["key"], cwd_role=ROLE_SCHED, expect_ok=False)
            self.assertEqual(partial.returncode, 4, partial.stderr)
            error = json.loads(partial.stdout)
            self.assertEqual(error["created_repos"], [main_repo])
            self.assertIn("loop brief --action", error["recovery"])
            self.assertFalse(any('"kind":"brief"' in c["body"] for c in h.issue_data(issue)["comments"]))

            brief = h.execute_action(action)
            self.assertIn(f"需求基线分支：{base}", brief["brief"])
            h.forge.reload()
            self.assertEqual(h.forge.data["repos"][main_repo]["branch_heads"].get(base), "a" * 40)
            self.assertEqual(h.forge.data["repos"][sub_repo]["branch_heads"].get(base), "c" * 40)
            self.assertIn(base, h.forge.data["repos"][retried_repo]["branch_heads"])

            with patch.dict(os.environ, {"LOOP_SKIP_INDEP_CHECKER": "1"}):
                pr = json.loads(h.cli(
                    "pr", "create", "--brief", brief["fq_key"], "--title", "首个 PR", "--json",
                    cwd_role=brief["workdir"][main_repo],
                ).stdout)
            self.assertEqual(pr["base_branch"], base)

    def test_forge_creates_ref_from_current_default_head_and_reuses_it(self) -> None:
        repo = "team/api"
        branch = "loop/team+api-1-main"
        sha = "a" * 40
        for adapter in (GitHubForge, GitLabForge):
            with self.subTest(adapter=adapter.__name__):
                github = adapter is GitHubForge
                prefix = f"repos/{repo}" if github else f"projects/{quote(repo, safe='')}"
                branches = f"{prefix}/branches" if github else f"{prefix}/repository/branches"
                lookup = f"{branches}/{quote(branch, safe='')}"
                source = f"{branches}/{quote('release/stable', safe='')}"
                create = f"{prefix}/git/refs" if github else branches
                expected = {"ref": f"refs/heads/{branch}", "sha": sha} if github else {"branch": branch, "ref": sha}
                posted = []
                conflict = False

                def runner(cmd, *, input, **kwargs):
                    method, endpoint = cmd[cmd.index("-X") + 1], cmd[-1]
                    commit = {"sha" if github else "id": "b" * 64 if posted and conflict else sha}
                    if (method, endpoint) == ("GET", lookup):
                        status, body = (200, {"commit": commit}) if posted else (404, {})
                    elif (method, endpoint) == ("GET", prefix):
                        status, body = 200, {"default_branch": "release/stable"}
                    elif (method, endpoint) == ("GET", source):
                        status, body = 200, {"commit": commit}
                    elif (method, endpoint) == ("GET", "user"):
                        status, body = 200, {"login": "alice", "username": "alice"}
                    elif (method, endpoint) == ("POST", create):
                        payload = json.loads(input)
                        self.assertEqual(payload, expected)
                        posted.append(payload)
                        status, body = 201, {"ref": f"refs/heads/{branch}"} if github else {"name": branch}
                        if conflict:
                            status, body = 409, {}
                    else:
                        self.fail(f"Unexpected request {method} {endpoint}")
                    return CompletedProcess(cmd, int(status >= 400), _http_bytes(status, "test", body), b"")

                forge = adapter(owner="alice", pinned_token="mock", runner=runner)
                result = forge.ensure_baseline_branch_result(repo, branch)
                self.assertEqual((result.ref, result.sha, result.created), ("refs/heads/" + branch, sha, True))
                self.assertFalse(forge.ensure_baseline_branch(repo, branch))
                self.assertEqual(posted, [expected])
                posted.clear()
                self.assertTrue(forge.ensure_baseline_branch(repo, branch, base_branch="release/stable"))
                self.assertEqual(posted, [expected])

                posted.clear()
                conflict = True
                result = forge.ensure_baseline_branch_result(repo, branch)
                self.assertEqual((result.ref, result.sha, result.created), ("refs/heads/" + branch, "b" * 64, False))

    def test_remote_missing_requires_readable_project(self):
        from xxn_lite_loop.forge import ForgeAuthError, ForgeNetworkError

        for adapter in (GitHubForge, GitLabForge):
            for branch_status, project_status, error in (
                (404, 200, None), (404, 404, ForgeAuthError), (404, 403, ForgeAuthError),
                (404, 503, ForgeNetworkError), (404, 202, ForgeNetworkError), (401, None, ForgeAuthError),
                (502, None, ForgeNetworkError), (200, None, ForgeNetworkError),
            ):
                with self.subTest(adapter=adapter, branch=branch_status, project=project_status):
                    def runner(cmd, **kwargs):
                        branch = "/branches/" in cmd[-1]
                        status = branch_status if branch else project_status
                        self.assertIsNotNone(status)
                        body = {"commit": {"sha": "bad", "id": "bad"}} if branch else {"default_branch": "main"}
                        return CompletedProcess(cmd, int(status >= 400), _http_bytes(status, "test", body), b"")

                    forge = adapter(owner="alice", pinned_token="mock", runner=runner)
                    if error:
                        with self.assertRaisesRegex(error, "remote_query_failed"):
                            forge.get_branch_head("team/api", "loop/team+api-1-main")
                    else:
                        self.assertIsNone(forge.get_branch_head("team/api", "loop/team+api-1-main"))

    def test_landing_never_marks_deleted_after_project_access_is_lost(self):
        for adapter in (GitHubForge, GitLabForge):
            for failure in (403, 404, 503):
                requests = []

                def runner(cmd, **kwargs):
                    requests.append(cmd[-1])
                    status = 200 if len(requests) == 1 else (404 if "/branches/" in cmd[-1] else failure)
                    return CompletedProcess(cmd, int(status >= 400), _http_bytes(status, "test", {"default_branch": "main"}), b"")

                forge = adapter(owner="alice", pinned_token="mock", runner=runner)
                result = forge.inspect_mainline_landing(
                    "team/api", "loop/team+api-1-main", required_stage_commits=("a" * 40,),
                )
                self.assertFalse(result["verified"])
                self.assertFalse(result["baseline_deleted"])
                self.assertIn("remote_query_failed", result["error"])
