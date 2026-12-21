"""Exercise the CLI with two logins in one Loop home and offline Git remotes."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gate.scenarios import run_scenarios as scenario
from gate.scenarios.run_scenarios import (
    FULL_DESIGN_MD, ROLE_PARTNER, ROLE_PATROL, ROLE_SCHED, Harness, _plan_md, _receipt_done_md, _run_md,
)
from gate.tests.claim_git_helpers import init_offline_repo, run_git
from gate.tests.test_status_json import assert_valid_status_v1
from xxn_lite_loop.engine import fold_issue
from xxn_lite_loop.retro_apply import compute_plan_sha256

MAIN = "org/gh-main"
SUB = "grp/gl-sub"
LOGIN = "alice.smith"


class PerRepoOwnerTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.h = Harness(Path(tmp), "per-repo-owner")
        self.h.update_config(owner="alice", repos=[MAIN], repos_config={
            MAIN: {"forge": "github", "allow_mainline_merge": True},
            SUB: {"forge": "gitlab", "host": "gitlab.example.test", "owner": LOGIN, "allow_mainline_merge": True},
        })

    def test_unconfigured_cross_host_rejects_new_before_writing(self):
        h = self.h
        h.update_config(repos_config={SUB: {"forge": "gitlab", "host": "gitlab.example.test"}})
        result = h.cli("new", "--repo", SUB, "--title", "缺少账号", "--file", str(h.write_md("req", "需求")),
                       cwd_role=ROLE_PARTNER, expect_ok=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("B7", result.stderr)
        h.forge.reload()
        self.assertEqual(h.forge.list_all_issues([SUB]), [])

    def test_child_patrol_writes_finding(self):
        h = self.h
        self.enterContext(patch.object(scenario, "OWNER", LOGIN))
        ref = h.new_issue("子仓巡检", repo=SUB, with_design_record=True)
        self._plan(ref, [("3.1", "子仓交付")])
        brief = h.drain_auto_open(ref)
        self.assertEqual(h.where(ref)["unstopped_briefs"][0]["brief_key"], brief["key"])
        h.forge.reload()
        h.forge.set_session(brief["fq_key"], state="exited")
        result = json.loads(h.cli("patrol", cwd_role=ROLE_PATROL).stdout)
        self.assertIn((ref, "失联"), [(f["issue"], f["finding"]) for f in result["findings"]])
        self.assertIn("patrol:brief:3.1#1:失联:1", fold_issue(h.issue_data(ref), LOGIN).by_key)

    def test_child_issue(self):
        h = self.h
        with patch.object(scenario, "OWNER", "alice"):
            main = h.new_issue("主仓需求", repo=MAIN)
        with patch.object(scenario, "OWNER", LOGIN):
            ref = h.new_issue("子仓需求", repo=SUB, with_design_record=True)
            issue = h.issue_data(ref)
            self.assertEqual(issue["assignee"], LOGIN)
            self.assertEqual(fold_issue(issue, LOGIN).intake["owner"], LOGIN)
            status = json.loads(h.cli("status", "--json").stdout)
            assert_valid_status_v1(status)
            self.assertEqual(status["owner"], "alice")
            self.assertEqual({s["issue"] for s in status["issues"]}, {main, ref})
            self.assertIn(ref, h.cli("status", "--issue", ref).stdout)
            self.assertIn(ref, h.cli("sync", cwd_role=ROLE_PARTNER).stdout)
            self._plan(ref, [("3.1", "子仓交付")])
            cursor = json.loads(h.cli("follow", "cursor", "--issue", ref, "--json", cwd_role=ROLE_PARTNER).stdout)
            self.assertEqual(cursor["group"], "子仓联调群")
            self._deliver(ref, SUB, "3.1")
            h.cli("close", "--all-steps", "--issue", ref, "--result", "完成", "--reason", "已交付", cwd_role=ROLE_PARTNER)
            self.assertEqual(h.issue_data(ref)["state"], "closed")
            metrics = h.cli("retro", "metrics", "--issue", ref, "--json", cwd_role=ROLE_PARTNER)
            self.assertEqual(json.loads(metrics.stdout)["close_result"], "完成")
            draft = h.write_md("draft", "alice 与 alice.smith 在子仓联调群确认结果")
            redacted = h.cli("retro", "redact", "--issue", ref, "--issue", main, "--file", str(draft), "--json",
                             cwd_role=ROLE_PARTNER)
            self.assertNotRegex(json.loads(redacted.stdout)["redacted_text"], r"alice|smith|子仓联调群")
            self.assertEqual({c["author"] for c in h.issue_data(ref)["comments"]}, {LOGIN})
            self._apply_new_demand(ref)

    def _apply_new_demand(self, ref):
        item = {
            "id": "R1", "metric_evidence": "ci=0", "root_cause_category": "工程规范与基建",
            "fix_layer": "工程结构/校验/CI", "destination": "工程", "delivery_mode": "new_loop_demand",
            "proposal": "补齐验证", "title": "补齐验证", "body": "新增验证脚本",
            "target": {"forge_kind": "fake", "host": "fake.local", "repo": SUB.upper()},
        }
        plan = dict(v=1, plan_id="child", source_issues=[ref], items=[item])
        approval = dict(v=1, plan_id="child", plan_sha256=compute_plan_sha256(plan), items=[dict(id="R1", approved=True)])
        for name, data in (("plan.json", plan), ("approval.json", approval)):
            (self.h.dir / name).write_text(json.dumps(data), encoding="utf-8")
        result = self.h.cli("retro", "apply", "--plan", str(self.h.dir / "plan.json"),
                            "--approval", str(self.h.dir / "approval.json"), "--json", cwd_role=ROLE_PARTNER)
        new_ref = json.loads(result.stdout)["results"][0]["issue"]
        self.assertEqual(new_ref, f"{SUB}#2")
        self.assertEqual(fold_issue(self.h.issue_data(new_ref), LOGIN).intake["owner"], LOGIN)

    def _plan(self, ref, stages):
        plan = _plan_md(1, stages, gates={"进入阶段交付": "自动", "进入上线准备": "自动"},
                        confirm={"确认开工": "关", "合并进基线": "关"}, retro=False, follow_group="子仓联调群")
        plan = plan.replace('id: "3.2"', f'id: "3.2"\n    repo: {SUB}')
        self.h.record("plan", ref, plan, cwd_role=ROLE_PARTNER)
        self.h.record("run", ref, _run_md("on"), cwd_role=ROLE_PARTNER)

    def _worktree(self, repo, baseline, name):
        host = "github.com" if repo == MAIN else "gitlab.example.test"
        root, _ = init_offline_repo(self.h.dir, name, remote_url=f"https://{host}/{repo}.git", baseline_branch=baseline)
        wt = self.h.dir / name
        run_git(root, "worktree", "add", "--detach", str(wt), "HEAD")
        return wt

    def _deliver(self, ref, repo, unit, *, join=False):
        h = self.h
        brief = h.drain_auto_open(ref)
        key, baseline = brief["fq_key"], brief["baseline_branch"]
        wt = self._worktree(repo, baseline, unit)
        claim = json.loads(h.cli("claim", "--brief", key, "--json", real_cwd=wt).stdout)
        self.assertEqual(claim["repo"], repo)
        if join:
            child = self._worktree(SUB, baseline, "joined")
            joined = json.loads(h.cli("claim", "--brief", key, "--join", claim["claim_id"], "--json", real_cwd=child).stdout)
            self.assertEqual(joined["repo"], SUB)
            denied = h.cli("pr", "create", "--brief", key, "--title", unit, real_cwd=child, expect_ok=False)
            self.assertIn("不授予开 PR 权", denied.stderr)
        pr = json.loads(h.cli("pr", "create", "--brief", key, "--title", unit, "--json", real_cwd=wt).stdout)
        self.assertEqual(pr["repo"], repo)
        h.forge.reload()
        h.forge.set_pr(ref, f"{unit}#1", pr_id=pr["pr"], repo=repo, head=pr["head"],
                       head_branch=brief["branch"], base_branch=baseline, required_ci={"build": "pass"})
        h.submit_receipt(key, _receipt_done_md(), real_cwd=wt, prepare_pr=False)
        h.drain_merge_auto_confirm(ref, unit, ensure_pr=False)
        result = json.loads(h.cli("reconcile", "--issue", ref, cwd_role=ROLE_PARTNER).stdout)
        self.assertTrue(result["issues"][0]["ok"], result)
        h.cli("patrol", "--issue", ref, cwd_role=ROLE_PATROL)

    def test_main_issue_child_delivery(self):
        h = self.h
        self.enterContext(patch.object(scenario, "OWNER", "alice"))
        design = FULL_DESIGN_MD.replace(scenario.REPO, MAIN).replace(f"- 主仓：{MAIN}", f"- 主仓：{MAIN}\n- 参与仓：{SUB}")
        ref = h.new_issue("跨仓交付", f"---\nrepos: [{MAIN}, {SUB}]\n---\n{design}", repo=MAIN)
        h.update_config(baseline_anchors={MAIN: "a" * 40, SUB: "a" * 40})
        h.record_design(ref, design)
        self._plan(ref, [("3.1", "主仓交付"), ("3.2", "子仓交付"), ("5", "上线准备")])
        self._deliver(ref, MAIN, "3.1", join=True)
        self._deliver(ref, SUB, "3.2")
        h.forge.reload()
        issue = h.forge.get_issue(ref)
        for merge in issue["merged_prs"].values():
            project = h.forge.data["repos"][merge["repo"]]
            branch, tip = merge["base_branch"], merge["landed_sha"]
            project.update(default_branch="main", mainline_enforced=True, mainline_pr_required_ci={"build": "pass"},
                           branch_heads={"main": "a" * 40, branch: tip}, ancestry={tip: ["a" * 40]})
        h.forge.save()
        h.require_mainline_evidence = True
        stage5 = h.drain_auto_open(ref)
        h.submit_receipt(stage5["fq_key"], _receipt_done_md(), workdir=stage5["workdir"][MAIN])
        ask, = h.next(ref)["actions"]
        self.assertIn(SUB, ask.get("targets", {}), ask)
        key = h.execute_action(ask)["ask_key"]
        confirm = dict(decision="同意", delegate_merge=True, targets=ask["targets"], refs=[key], answer="同意合并")
        h.record("confirm", ref, f"---\n{json.dumps(confirm, ensure_ascii=False)}\n---\n确认", cwd_role=ROLE_PARTNER)
        result = h.cli("merge", "--mainline", "--issue", ref, "--repo", SUB, "--json", cwd_role=ROLE_SCHED)
        self.assertTrue(json.loads(result.stdout)["merged"])
        self.assertEqual({c["author"] for c in h.issue_data(ref)["comments"]}, {"alice"})
