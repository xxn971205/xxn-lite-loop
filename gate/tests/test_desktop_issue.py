import json
import unittest
from unittest.mock import patch

from gate.tests import test_repo_scope_and_patrol_isolation as scope
from gate.tests.test_desktop_repos import FLAGS
from gate.tests.test_status_json import OWNER, REPO, FakeForge, _add_rec, _design_rec
from xxn_lite_loop.design_validate import compute_design_hashes
from xxn_lite_loop.forge import ForgeAuthError
from xxn_lite_loop.schema_core import render_record_comment
from xxn_lite_loop.forge_github import GitHubForge
from xxn_lite_loop.forge_gitlab import GitLabForge

BODY = "# 原标题\n\n## 验收标准\n唯一词\n\n## 测试期望\nTE-1 手动调整"


def design(body=BODY, version=1):
    full, d, t = compute_design_hashes(body)
    return dict(_design_rec(version, dhash=d, thash=t), hash=full)


class DesktopIssue(unittest.TestCase):
    def setUp(self):
        self.env = scope.RepoScopeTest()
        self.addCleanup(self.env.doCleanups)
        self.env.setUp()
        self.ref = self.env.seed(REPO)

    def read(self, *extra, ref=None):
        return self.env.cli("desktop", "issue-read", *FLAGS, "--issue", ref or self.ref, *extra)

    def test_original_missing_changed_and_version(self):
        original = self.read()
        self.assertIsNone(original["design"])
        self.assertEqual(original["request_text"], "body")
        self.env.forge.update_issue(self.ref, body=BODY)
        _add_rec(self.env.forge, self.ref, design())
        self.env.forge.add_comment(self.ref, render_record_comment("标题", {
            "v": 1, "at": self.env.old, "stage": "",
            "kind": "ask", "key": "ask:需求设计:design:v1", "by": "调度",
            "topic": "需求设计", "options": ["同意", "拒绝"], "refs": ["design:v1"],
        }, "确认这版吗？"), author=OWNER)
        matched = self.read("--version", "1")
        self.assertEqual(matched["design"]["text"], BODY)
        self.assertIsNone(matched["request_text"])
        self.assertIn("确认这版吗？", matched["asks"][0]["summary"])
        self.assertEqual(matched["asks"][0]["options"], ["同意", "拒绝"])
        summary = self.env.cli("desktop", "observe", *FLAGS)
        self.assertEqual(summary["decisions"][self.ref]["asks"][0]["comment_id"], matched["asks"][0]["comment_id"])
        self.assertNotIn("唯一词", json.dumps(summary, ensure_ascii=False))
        self.assertEqual(matched["timeline"][-1]["key"], matched["asks"][0]["key"])
        self.assertNotIn("唯一词", json.dumps(self.read("--version", "2"), ensure_ascii=False))
        self.env.forge.update_issue(self.ref, body=BODY + "被改写")
        self.assertEqual(self.read()["design"]["state"], "different")
        self.env.forge.update_issue(self.ref, body="")
        self.assertEqual(self.read()["design"]["state"], "missing")

    def test_split_hashes_are_required(self):
        for key in ("hash", "design_hash", "te_hash"):
            ref = self.env.seed(REPO)
            _add_rec(self.env.forge, ref, dict(design("body"), **{key: "0" * 12}))
            result = self.read(ref=ref)
            self.assertEqual(result["design"]["state"], "different")
            self.assertNotIn("text", result["design"])

    def test_reject_outside_snapshot_or_owner(self):
        stamp = self.read()["identity"]
        with patch.object(FakeForge, "get_issue", side_effect=AssertionError):
            self.assertEqual(self.read(ref="unknown/repo#1")["state"], "denied")
            self.env.config["owner"] = "other"
            self.assertEqual(self.read("--identity", stamp)["state"], "changed")
        self.assertEqual(self.read()["state"], "denied")
        self.env.config["owner"] = OWNER
        with patch.object(FakeForge, "get_issue", side_effect=ForgeAuthError("private")):
            result = self.read()
            self.assertEqual(result["state"], "denied")
            self.assertNotIn("private", json.dumps(result))
        self.env.forge.update_issue(self.ref, labels=["loop", "loop:已结束"], state="closed")
        self.assertEqual(self.read()["state"], "denied")
        self.assertEqual(self.read("--include-ended")["request_text"], "body")

    def test_live_conflict_and_receipt_evidence_before_new_ask(self):
        from gate.tests import test_mainline_behind_conflict_loop as mainline

        repo = mainline.REPO
        self.env.config["repos"].append(repo)
        self.env.config["repos_config"] = {repo: {"allow_mainline_merge": True}}
        ref, *_ = mainline._seed_mainline_ready_issue(
            self.env.forge, self.env.log, self.env.home, anchor="a" * 40, stage_landed="b" * 40,
            default_head="c" * 40, pr_conflict=True, conflict_files=["src/app.py"],
        )
        result = self.read(ref=ref)
        self.assertTrue(any(r.get("checks") for r in result["timeline"]))
        for item in (result, self.env.cli("desktop", "observe", *FLAGS)["decisions"][ref]):
            self.assertEqual(item["conflict_repo"], repo)
            self.assertEqual(item["conflict_files"], ["src/app.py"])
            self.assertEqual(item["targets"][repo]["head"], "b" * 40)
            self.assertEqual(item["asks"], [])

    def test_both_adapters_normalize_issue_and_comments(self):
        _add_rec(self.env.forge, self.ref, design())
        for cls in (GitHubForge, GitLabForge):
            adapter = cls(resolve_token=False)
            github = cls is GitHubForge
            user = {"login" if github else "username": OWNER}
            raw = {"number" if github else "iid": 1, "assignees": [user],
                   "labels": [{"name": "loop"}] if github else ["loop"],
                   "body" if github else "description": BODY.replace("\n", "\r\n") + "\n"}
            comments = [{"id": c["id"], "body": c["body"], "user" if github else "author": user}
                        for c in self.env.forge.get_issue(self.ref)["comments"]]
            with patch.object(adapter._client, "get_json", return_value=raw), \
                    patch.object(adapter._client, "paginate_list", return_value=comments), \
                    patch.object(FakeForge, "get_issue", side_effect=adapter.get_issue):
                self.assertEqual(self.read()["design"]["state"], "matched")
