import contextlib
import json
import unittest
from pathlib import Path
from unittest import mock

from gate.tests.hermetic_env import isolate_loop_environment as setUpModule
from gate.tests.test_d4_ade_reconcile_and_stop_release import REPO, SessionFixture
from gate.tests.claim_git_helpers import init_offline_repo, run_git
from gate.scenarios.run_scenarios import _receipt_done_md
from xxn_lite_loop import worktree_gc
from xxn_lite_loop.store import FakeForge
from xxn_lite_loop.write_log import JsonlWriteLogStore


class WorktreeTests(SessionFixture, unittest.TestCase):
    branch = "loopwork/delivery"

    def setUp(self):
        super().setUp()
        self.ref, self.brief = self._seed_stage31_issue()
        self.main, _ = init_offline_repo(self.root, "app", remote_url=f"https://github.com/{REPO}.git",
                                         baseline_branch=self.brief["baseline_branch"])
        self.wt = self.root / "linked tree"
        run_git(self.main, "worktree", "add", "--detach", str(self.wt), self.brief["baseline_branch"])
        claim = self.cli("claim", "--brief", self.brief["fq_key"], "--json", cwd=self.wt)
        self.index = Path(claim["index_path"])
        self.marker = Path(claim["marker_path"])

    def cli(self, *args, cwd=None):
        rc, out, err = self._run_cli(list(args), cwd=cwd or self.home / "roles/调度")
        self.assertEqual(rc, 0, (args, out, err))
        return json.loads(out)

    def action(self, command):
        action, = self.cli("next", "--issue", self.ref, "--json")["actions"]
        if action["type"] == "记确认（自动通过）":
            self.cli("record", "confirm", "--action", action["key"], "--json")
            action, = self.cli("next", "--issue", self.ref, "--json")["actions"]
        return self.cli(command, "--action", action["key"])

    def stop(self):
        self.cli("close", "--issue", self.ref, "--result", "放弃", "--reason", "停止", cwd=self.home / "roles/搭档")
        return self.action("stop")

    def read_index(self):
        return json.loads(self.index.read_text(encoding="utf-8"))

    def assert_reclaimed(self):
        self.assertFalse(self.wt.exists())
        self.assertTrue(self.read_index()["worktree_reclaimed_at"])
        self.assertNotIn(str(self.wt.resolve()), run_git(self.main, "worktree", "list", "--porcelain").stdout)
        report = self.cli("reconcile", "--issue", self.ref, "--json", cwd=self.home / "roles/搭档")
        self.assertFalse(report.get("worktree_warnings"), report)

    def test_push_without_upstream(self):
        run_git(self.wt, "switch", "-c", self.branch)
        run_git(self.wt, "commit", "--allow-empty", "-m", "delivery")
        run_git(self.wt, "push", "origin", f"HEAD:refs/heads/{self.branch}")
        self.assertTrue(self.stop()["stopped"])
        self.assert_reclaimed()
        run_git(self.main, "show-ref", "--verify", f"refs/remotes/origin/{self.branch}")
        run_git(self.main, "worktree", "add", "-b", self.branch, str(self.wt), self.brief["baseline_branch"])

    def assert_branch_kept(self, branch):
        ref = f"refs/heads/{branch}"
        before = run_git(self.main, "show-ref", "--verify", ref).stdout
        self.assertFalse(self.stop().get("worktree_warnings"))
        self.assert_reclaimed()
        self.assertEqual(run_git(self.main, "show-ref", "--verify", ref).stdout, before)

    def test_baseline_kept(self):
        run_git(self.wt, "switch", self.brief["baseline_branch"])
        self.assert_branch_kept(self.brief["baseline_branch"])

    def test_main_kept(self):
        run_git(self.main, "switch", "--detach")
        run_git(self.wt, "switch", "main")
        self.assert_branch_kept("main")

    def test_master_kept(self):
        run_git(self.wt, "switch", "-c", "master")
        self.assert_branch_kept("master")

    def test_lookalike_kept(self):
        run_git(self.wt, "switch", "-c", "loopwork-other/delivery")
        self.assert_branch_kept("loopwork-other/delivery")

    def test_detached_head_keeps_matching_branch(self):
        run_git(self.main, "branch", self.branch)
        self.assert_branch_kept(self.branch)

    def test_other_checkout_keeps_branch(self):
        run_git(self.wt, "switch", "-c", self.branch)
        other = self.root / "other tree"
        run_git(self.main, "worktree", "add", "--force", str(other), self.branch)
        self.assert_branch_kept(self.branch)
        run_git(other, "rev-parse", "--verify", "HEAD")

    def stop_with_concurrent_update(self, *update_args):
        git = worktree_gc._git

        def update_after_remove(root, *args):
            result = git(root, *args)
            if args[:2] == ("worktree", "remove"):
                run_git(self.main, "update-ref", *update_args)
            return result

        with mock.patch.object(worktree_gc, "_git", update_after_remove):
            result = self.stop()
        self.assertTrue(result["stopped"])
        self.assert_reclaimed()
        return result

    def test_concurrent_branch_deletion_is_idempotent(self):
        run_git(self.wt, "switch", "-c", self.branch)
        result = self.stop_with_concurrent_update("-d", f"refs/heads/{self.branch}")
        self.assertFalse(result.get("worktree_warnings"))
        run_git(self.main, "branch", self.branch)

    def test_branch_advanced_during_reclamation(self):
        run_git(self.wt, "switch", "-c", self.branch)
        run_git(self.main, "commit", "--allow-empty", "-m", "concurrent commit")
        new_head = run_git(self.main, "rev-parse", "HEAD").stdout.strip()
        ref = f"refs/heads/{self.branch}"
        result = self.stop_with_concurrent_update(ref, new_head)
        self.assertEqual(run_git(self.main, "rev-parse", ref).stdout.strip(), new_head)
        warning, = result["worktree_warnings"]
        self.assertEqual((warning["category"], warning["code"]), ("worktree_warning", "branch_delete_failed"))

    def test_two_claims_on_one_tree(self):
        second = self.cli("claim", "--brief", self.brief["fq_key"], "--json", cwd=self.wt)
        other = Path(second["index_path"])
        self.assertNotEqual(self.index, other)
        result = self.stop()
        self.assertFalse(result.get("worktree_warnings"), result)
        self.assert_reclaimed()
        self.assertTrue(json.loads(other.read_text(encoding="utf-8"))["worktree_reclaimed_at"])

    def test_removed_before_stop(self):
        run_git(self.main, "worktree", "remove", str(self.wt))
        result = self.stop()
        self.assertFalse(result.get("worktree_warnings"), result)
        self.assert_reclaimed()

    def test_missing_tree_with_new_marker(self):
        from xxn_lite_loop.worktree_gc import reclaim_worktrees

        run_git(self.main, "worktree", "lock", str(self.wt))
        self.stop()
        self.wt.rename(self.root / "moved")
        self.marker.write_text("new owner", encoding="utf-8")
        warnings = reclaim_worktrees(self.ref, write_log=JsonlWriteLogStore(self.home / "write-log.jsonl"))
        self.assertEqual(warnings[0]["code"], "worktree_claimed")
        self.assertTrue(self.marker.exists())
        self.assertFalse(self.read_index().get("worktree_reclaimed_at"))

    def test_dirty_then_close(self):
        dirty = self.wt / "untracked"
        dirty.touch()
        result = self.stop()
        self.assertTrue(dirty.exists())
        self.assertTrue(result["worktree_warnings"])
        dirty.unlink()
        self.action("close")
        self.assertEqual(self.action("close")["step"], "label_done")
        runtime = json.loads((self.home / "state/patrol-runtime.json").read_text(encoding="utf-8"))
        self.assertEqual(len(runtime["issues"][self.ref]["ended_anchor"]), 7)
        self.assertFalse(self.wt.exists() or self.index.exists())

    def test_unpushed(self):
        run_git(self.wt, "switch", "--orphan", self.branch)
        run_git(self.wt, "commit", "--allow-empty", "-m", "local only")
        self.assertEqual(self.stop()["worktree_warnings"][0]["code"], "unpushed_commits")
        self.assertTrue(self.wt.is_dir())
        run_git(self.main, "show-ref", "--verify", f"refs/heads/{self.branch}")

    def test_merge_after_squash_and_remote_deletion(self):
        run_git(self.wt, "switch", "-c", self.branch)
        tracked = self.wt / "README.md"
        tracked.write_text("delivery", encoding="utf-8")
        run_git(self.wt, "commit", "-am", "delivery")
        head = run_git(self.wt, "rev-parse", "HEAD").stdout.strip()
        run_git(self.wt, "push", "origin", "HEAD:refs/heads/delivery")
        FakeForge(self.store_path).set_pr(self.ref, "3.1#1", pr_id=f"{REPO}#10", head=head,
                                         required_ci={"build": "pass"})
        receipt = self.root / "receipt.md"
        receipt.write_text(_receipt_done_md(reviews=[{"round": 1, "pass": True, "blocking": 0}]), encoding="utf-8")
        self.cli("receipt", "--brief", self.brief["fq_key"], "--file", str(receipt), "--json", cwd=self.wt)
        tracked.write_text("unfinished", encoding="utf-8")
        stopped = self.action("stop")
        self.assertTrue(tracked.exists())
        run_git(self.wt, "restore", "README.md")
        run_git(self.main, "merge", "--squash", head)
        run_git(self.main, "commit", "-m", "squashed")
        run_git(self.main, "push", "origin", "main", ":delivery")
        self.assertTrue(run_git(self.wt, "rev-list", "HEAD", "--not", "--remotes").stdout.strip())
        self.assertTrue(self.action("merge")["merged"])
        self.assertTrue(stopped["worktree_warnings"])
        self.assert_reclaimed()
        run_git(self.main, "branch", self.branch)

    def test_locked_and_reused_tree(self):
        run_git(self.main, "worktree", "lock", str(self.wt))
        result = self.stop()
        self.assertTrue(self.wt.exists())
        self.assertTrue(result["worktree_warnings"])
        run_git(self.main, "worktree", "unlock", str(self.wt))
        self.marker.write_text("new owner", encoding="utf-8")
        self.action("close")
        self.assertTrue(self.action("close")["worktree_warnings"])
        self.assertTrue(self.marker.exists())

    def test_cwd_inside(self):
        from xxn_lite_loop.worktree_gc import reclaim_worktrees

        (self.wt / "sub").mkdir()
        run_git(self.main, "worktree", "lock", str(self.wt))
        self.stop()
        run_git(self.main, "worktree", "unlock", str(self.wt))
        with contextlib.chdir(self.wt / "sub"):
            warnings = reclaim_worktrees(self.ref, write_log=JsonlWriteLogStore(self.home / "write-log.jsonl"))
        self.assertEqual(warnings[0]["code"], "worktree_in_use")
        self.assertTrue(self.wt.is_dir())

    def test_unverifiable_marker_retains_worktree(self):
        self.marker.write_text("unreadable ownership", encoding="utf-8")
        result = self.stop()
        self.assertTrue(self.marker.exists())
        self.assertTrue(result["claim_release_required"])
        self.assertTrue(result["claim_release_warnings"])

    def test_symlink(self):
        alias = self.root / "alias"
        try:
            alias.symlink_to(self.wt, target_is_directory=True)
        except OSError as exc:
            self.skipTest(str(exc))
        self.index.write_text(json.dumps(dict(self.read_index(), worktree_root=str(alias))), encoding="utf-8")
        self.assertTrue(self.stop()["worktree_warnings"])
        self.assertTrue(self.wt.is_dir())
