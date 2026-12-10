from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from urllib.parse import quote
from unittest.mock import patch

from gate.scenarios.run_scenarios import FULL_DESIGN_MD, ROLE_PARTNER, ROLE_SCHED, Harness, _plan_md, _run_md
from gate.tests.test_forge_github import _http_bytes
from xxn_lite_loop.engine import default_baseline_branch
from xxn_lite_loop.forge_github import GitHubForge
from xxn_lite_loop.forge_gitlab import GitLabForge


class TestBaselineBranchCreation(unittest.TestCase):
    def test_delivery_brief_creates_missing_baselines_and_preserves_existing_ones(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(Path(tmp), "baseline-before-brief")
            main_repo, sub_repo, retried_repo = "team/api", "team/web", "team/jobs"
            repos = [main_repo, sub_repo, retried_repo]
            h.update_config(repos=repos)
            repo_lines = "\n".join([f"- 主仓：{main_repo}", *(f"- 参与仓：{repo}" for repo in repos[1:])])
            design = FULL_DESIGN_MD.replace("- 主仓：xiet0104/demo", repo_lines)
            req = h.write_md("issue", f"---\nrepos: {json.dumps(repos)}\n---\n{design}")
            issue = json.loads(h.cli("new", "--repo", main_repo, "--title", "多仓基线", "--file", str(req), cwd_role=ROLE_PARTNER).stdout)["issue"]
            h.record_design(issue, design)
            h.record("plan", issue, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
            h.record("run", issue, _run_md("on"), cwd_role=ROLE_PARTNER)
            action, = h.next(issue)["actions"]
            if action["type"] == "记确认（自动通过）":
                h.execute_action(action)
                action, = h.next(issue)["actions"]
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

                def runner(cmd, *, input, **kwargs):
                    method, endpoint = cmd[cmd.index("-X") + 1], cmd[-1]
                    commit = {"sha" if github else "id": sha}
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
                    else:
                        self.fail(f"Unexpected request {method} {endpoint}")
                    return CompletedProcess(cmd, int(status >= 400), _http_bytes(status, "test", body), b"")

                forge = adapter(owner="alice", pinned_token="mock", runner=runner)
                self.assertTrue(forge.ensure_baseline_branch(repo, branch))
                self.assertFalse(forge.ensure_baseline_branch(repo, branch))
                self.assertEqual(posted, [expected])
