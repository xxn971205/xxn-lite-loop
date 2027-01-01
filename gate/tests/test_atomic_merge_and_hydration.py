"""Negative-control and contract tests for PR 2B: B1 PR/merge hydration & B2 atomic merge with pending settle."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.engine import (  # noqa: E402
    _merged_pr_order,
    check_d1_completion_conditions,
    default_baseline_branch,
    default_work_branch,
    evaluate_issue,
    fold_issue,
)
from xxn_lite_loop.forge import AMBIGUOUS_PR_ERROR, CI_PENDING_REASON, MergeResult  # noqa: E402
from xxn_lite_loop.pr_hydration import MergePendingStore, MergeWitnessStore, _derive_merge_order, hydrate_issue_prs  # noqa: E402
from xxn_lite_loop.schema import pr_token, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402


class _ExternalForgeProxy:
    """Thin non-self-hydrated Forge wrapper (`self_hydrated_prs = False`) backed by FakeForge for B1 tests."""

    self_hydrated_prs: bool = False

    def __init__(self, inner: FakeForge, *, extra_find_prs: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self._inner = inner
        self._extra_find_prs = extra_find_prs or {}

    def refresh(self) -> None:
        self._inner.refresh()

    def reload(self) -> None:
        self._inner.reload()

    def local_fallback_dir(self) -> Path:
        return self._inner.local_fallback_dir()

    def get_issue(self, issue_ref: str) -> dict[str, Any]:
        iss = self._inner.get_issue(issue_ref)
        # Strip self-hydrated snapshots to simulate a real GitHub/GitLab API response
        stripped = dict(iss)
        stripped["prs"] = {}
        stripped["merged_prs"] = {}
        return stripped

    def list_loop_issues(
        self, repos: Any, owner: str, *, include_ended: bool = False, include_comments: bool = True
    ) -> list[dict[str, Any]]:
        listed = self._inner.list_loop_issues(
            repos, owner, include_ended=include_ended, include_comments=include_comments
        )
        if not include_comments:
            return listed
        return [self.get_issue(i["ref"]) for i in listed]

    def find_prs(self, repo: str, *, head_branch: str | None = None, base_branch: str | None = None, pr_id: str | None = None, state: str = "all") -> list[dict[str, Any]]:
        if head_branch and head_branch in self._extra_find_prs:
            return [dict(p) for p in self._extra_find_prs[head_branch]]
        return self._inner.find_prs(repo, head_branch=head_branch, base_branch=base_branch, pr_id=pr_id, state=state)  # type: ignore[arg-type]

    def get_pr(self, issue_ref: str, unit_attempt_key: str, *, repo: str | None = None, branch: str | None = None, base_branch: str | None = None, pr_id: str | None = None) -> dict[str, Any] | None:
        return self._inner.get_pr(issue_ref, unit_attempt_key, repo=repo, branch=branch, base_branch=base_branch, pr_id=pr_id)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _seed_merge_ready_issue(
    forge: FakeForge,
    home: Path,
    *,
    owner: str = "alice",
    repo: str = "o/r",
    pr_id: str = "o/r#31",
    head: str = "a" * 40,
    base_branch: str | None = None,
    pr_kwargs: dict[str, Any] | None = None,
    with_confirm_at: str = "2026-01-01T00:05:00Z",
    bound_delivery: bool = True,
    plan_fields: dict[str, Any] | None = None,
) -> tuple[str, str, str, str]:
    """Create a merge-ready 3.1#1 issue with valid write-log entries and merge confirmation."""
    wl = JsonlWriteLogStore(home / "write-log.jsonl")
    iss = forge.create_issue(repo, "MergeDemo", "## 目标\nDemo\n", owner, labels=["loop"])
    issue_ref = iss["ref"]
    expected_base = default_baseline_branch(iss)
    work_branch = default_work_branch(iss, "3.1", 1)
    assert work_branch is not None

    def _add(rec: dict[str, Any], body: str, *, created_at: str) -> dict[str, Any]:
        rec_full = {"v": 1, "at": created_at, **rec}
        c = forge.add_comment(issue_ref, render_record_comment("MergeDemo", rec_full, body), author=owner, created_at=created_at)
        wl.append(issue_ref, c, rec_full)
        return c

    _add(
        {"kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "owner": owner, "source": "用户", "repos": [repo], "brought": {"需求说明": "正文"}},
        "登记",
        created_at="2026-01-01T00:00:00Z",
    )
    _add(
        {
            "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
            "version": 1, "tier": "直行",
            "stages": [{"id": "3.1", "name": "交付1", "kind": "交付"}],
            "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "开"}, "review_limit": 3, "retro": False,
            **(plan_fields or {}),
        },
        "路线",
        created_at="2026-01-01T00:01:00Z",
    )
    _add(
        {"kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on"},
        "开工",
        created_at="2026-01-01T00:02:00Z",
    )
    brief_dir = str(home / "work" / "o+r-1" / "3.1#1" / "o+r")
    _add(
        {
            "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
            "refs": [], "title": "MergeDemo·3.1", "session": "阶段", "workdir": brief_dir,
            "done_when": ["C1"], "branch": work_branch,
        },
        "简报",
        created_at="2026-01-01T00:03:00Z",
    )
    _add(
        {
            "kind": "review", "key": "review:3.1#1-r1", "by": "阶段", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1"], "round": 1, "pass": True, "blocking": 0,
        },
        "评审通过",
        created_at="2026-01-01T00:03:30Z",
    )
    _add(
        {
            "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
            **({"delivery_pr": {"pr": pr_id, "head": head}} if bound_delivery else {}),
        },
        "交付完成",
        created_at="2026-01-01T00:04:00Z",
    )
    _add(
        {
            "kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1", "receipt:3.1#1"], "brief": "brief:3.1#1", "reason": "已交回",
        },
        "停会话",
        created_at="2026-01-01T00:04:10Z",
    )
    ask_key = f"ask:合并进基线:3.1#1:{pr_token(pr_id)}:{head[:8]}"
    _add(
        {
            "kind": "ask", "key": ask_key, "by": "调度", "stage": "3.1", "attempt": 1,
            "refs": ["receipt:3.1#1"], "topic": "合并进基线", "recommendation": "同意",
            "pr": pr_id, "head": head,
        },
        "请确认合并",
        created_at="2026-01-01T00:04:30Z",
    )
    _add(
        {
            "kind": "confirm", "key": f"confirm:{ask_key}", "by": "用户", "stage": "3.1", "attempt": 1,
            "refs": [ask_key], "decision": "同意", "answer": "同意合并",
            "pr": pr_id, "head": head,
        },
        "同意合并",
        created_at=with_confirm_at,
    )

    pr_opts = {"required_ci": {"fast": "pass"}, "base_branch": expected_base if base_branch is None else base_branch}
    if pr_kwargs:
        pr_opts.update(pr_kwargs)
    forge.set_pr(issue_ref, "3.1#1", pr_id=pr_id, head=head, repo=repo, branch=work_branch, **pr_opts)
    return issue_ref, expected_base, work_branch, f"merge:{issue_ref}:3.1#1"


class TestB1HydrationAndMergeEvidence(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "loop-home"
        (self.home / "roles" / "调度").mkdir(parents=True)
        self.store_path = self.root / ".fake-forge.json"
        self.forge = FakeForge(self.store_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_merged_source_head_is_not_a_verification_baseline(self):
        from xxn_lite_loop.forge_gitlab import normalize_gitlab_mr
        from xxn_lite_loop.pr_hydration import _resolve_stage_landed_and_tip

        head, squashed, tip = ("b" * 40, "c" * 40, "d" * 40)
        raw = dict(iid=1, state="merged", sha=head, squash=True,
                   merge_commit_sha=None, squash_commit_sha=None)
        mr = normalize_gitlab_mr("demo/repo", raw)
        self.assertEqual(_resolve_stage_landed_and_tip(mr, None), (None, None))
        self.assertEqual(_resolve_stage_landed_and_tip(mr, {"head": head}), (None, None))
        witness = {"landed_sha": squashed, "baseline_tip_sha": tip}
        self.assertEqual(_resolve_stage_landed_and_tip(mr, witness), (squashed, tip))
        mr.update(squash_commit_sha=squashed, merge_commit_sha=tip)
        self.assertEqual(_resolve_stage_landed_and_tip(mr, None), (squashed, tip))
        ff = normalize_gitlab_mr("demo/repo", {**raw, "squash": False})
        self.assertEqual(_resolve_stage_landed_and_tip(ff, {"landed_sha": head}), (head, head))

    def test_merged_pr_order_disallows_zero_one_fallback_and_halts_next_and_d1(self) -> None:
        issue_ref, _, _, _ = _seed_merge_ready_issue(self.forge, self.home)
        # Mutate PR to merged WITHOUT merged_prs[ua_key] evidence (old (0, 1) fallback trap)
        raw_iss = self.forge.data["repos"]["o/r"]["issues"]["1"]
        raw_iss["prs"]["3.1#1"]["state"] = "merged"
        raw_iss["prs"]["3.1#1"]["merged"] = True
        raw_iss["merged_prs"].pop("3.1#1", None)
        self.forge.save()

        folded = fold_issue(self.forge.get_issue(issue_ref), "alice")
        att = folded.unit_attempts["3.1"][1]
        self.assertIsNone(_merged_pr_order(folded, "3.1", att))
        self.assertTrue(folded.merge_evidence_errors, "missing merged_prs evidence must populate merge_evidence_errors")

        d1_errs = check_d1_completion_conditions(folded)
        self.assertTrue(any("合并" in e or "证据" in e for e in d1_errs), d1_errs)

        actions, _ = evaluate_issue(folded, {"owner": "alice", "repos": ["o/r"]})
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["type"], "记门铃并敲门铃")
        self.assertIn("merge-evidence", actions[0]["for"])

    def test_hydrate_issue_prs_prefers_bound_pr_and_rejects_same_second_and_ambiguity(self) -> None:
        from xxn_lite_loop.pr_hydration import hydrate_issue_prs

        # Case 1: Bound PR disambiguates reused branch with closed old PR + merged bound PR (strictly after confirm)
        issue_ref, expected_base, work_branch, _ = _seed_merge_ready_issue(
            self.forge,
            self.home,
            pr_id="o/r#31",
            head="b" * 40,
            with_confirm_at="2026-01-01T00:05:00Z",
        )
        self.forge.add_repo_pr(
            "o/r", pr_id="o/r#30", head="1" * 40, state="closed",
            head_branch=work_branch, base_branch=expected_base,
        )
        self.forge.mark_pr_merged(
            issue_ref, "3.1#1", pr_id="o/r#31", head="b" * 40, repo="o/r",
            base_branch=expected_base, merged_at="2026-01-01T00:05:10Z",
        )
        proxy = _ExternalForgeProxy(self.forge)
        hydrated = hydrate_issue_prs(proxy, proxy.get_issue(issue_ref), "alice")
        self.assertEqual(hydrated["prs"]["3.1#1"]["pr"], "o/r#31")
        self.assertIn("3.1#1", hydrated["merged_prs"])
        self.assertGreaterEqual(hydrated["merged_prs"]["3.1#1"]["after_comment_id"], 9)
        folded_ok = fold_issue(hydrated, "alice")
        self.assertEqual(folded_ok.merge_evidence_errors, [])

        # Case 2: Same-second merge and confirm without finer precision -> merge_order_unknown -> halt!
        self.forge.mark_pr_merged(
            issue_ref, "3.1#1", pr_id="o/r#31", head="b" * 40, repo="o/r",
            base_branch=expected_base, merged_at="2026-01-01T00:05:00Z",
        )
        hydrated_same_sec = hydrate_issue_prs(proxy, proxy.get_issue(issue_ref), "alice")
        self.assertTrue(hydrated_same_sec["prs"]["3.1#1"].get("merge_order_unknown"))
        self.assertNotIn("3.1#1", hydrated_same_sec["merged_prs"])
        folded_same_sec = fold_issue(hydrated_same_sec, "alice")
        self.assertTrue(folded_same_sec.merge_evidence_errors)
        acts_ss, _ = evaluate_issue(folded_same_sec, {"owner": "alice", "repos": ["o/r"]})
        self.assertEqual(acts_ss[0]["type"], "记门铃并敲门铃")
        self.assertIn("merge-evidence", acts_ss[0]["for"])

        # Case 3: Unbound multi-candidate PRs on same work branch -> AMBIGUOUS_PR_ERROR -> halt!
        forge2 = FakeForge(self.root / ".fake-forge-2.json")
        home2 = self.root / "loop-home-2"
        home2.mkdir()
        iss2 = forge2.create_issue("o/r", "Amb", "body", "alice", labels=["loop"])
        ref2 = iss2["ref"]
        wb2 = default_work_branch(iss2, "3.1", 1)
        eb2 = default_baseline_branch(iss2)
        assert wb2 is not None
        intake2_rec = {
            "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
            "owner": "alice", "source": "用户", "repos": ["o/r"],
            "brought": {"需求说明": "body", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            "at": "2026-01-01T00:00:00Z",
        }
        forge2.add_comment(ref2, render_record_comment("Amb", intake2_rec, "需求登记"), author="alice", created_at="2026-01-01T00:00:00Z")
        br_rec = {
            "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
            "refs": [], "title": "Amb·3.1", "session": "阶段", "workdir": str(home2 / "work/o+r-1/3.1#1/o+r"),
            "done_when": ["C1"], "branch": wb2, "at": "2026-01-01T00:03:00Z",
        }
        forge2.add_comment(ref2, render_record_comment("Amb", br_rec, "简报"), author="alice", created_at="2026-01-01T00:03:00Z")
        forge2.add_repo_pr("o/r", pr_id="o/r#40", head="c" * 40, state="open", head_branch=wb2, base_branch=eb2)
        forge2.add_repo_pr("o/r", pr_id="o/r#41", head="d" * 40, state="open", head_branch=wb2, base_branch=eb2)
        proxy2 = _ExternalForgeProxy(forge2)
        hydrated_amb = hydrate_issue_prs(proxy2, proxy2.get_issue(ref2), "alice")
        self.assertEqual(hydrated_amb["prs"]["3.1#1"].get("error"), AMBIGUOUS_PR_ERROR)
        folded_amb = fold_issue(hydrated_amb, "alice")
        self.assertTrue(folded_amb.merge_evidence_errors)


class TestB2AtomicMergeAndPendingSettle(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "loop-home"
        self.sched_dir = self.home / "roles" / "调度"
        self.sched_dir.mkdir(parents=True)
        self.store_path = self.root / ".fake-forge.json"
        self.config_path = self.root / ".loop-config.json"
        self.config_path.write_text(json.dumps({"owner": "alice", "repos": ["o/r"]}), encoding="utf-8")
        self.forge = FakeForge(self.store_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_merge(self, action_key: str, *, forge: Any = None) -> tuple[int, dict[str, Any], str]:
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.config_path), "merge", "--action", action_key]
        )
        prev_cwd = os.getcwd()
        target_forge = forge if forge is not None else FakeForge(self.store_path)
        wl = JsonlWriteLogStore(self.home / "write-log.jsonl")
        try:
            os.chdir(self.sched_dir)
            from xxn_lite_loop.commands_merge import cmd_merge
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                with mock.patch("sys.stdout", out_buf), redirect_stderr(err_buf):
                    rc = cmd_merge(args, target_forge, cfg, write_log=wl)
        finally:
            os.chdir(prev_cwd)
        payload = json.loads(out_buf.getvalue()) if out_buf.getvalue().strip() else {}
        return rc, payload, err_buf.getvalue()

    def test_track_merge_blocks_test_only_ancestor(self) -> None:
        binding = {"track": "dev", "base_branch": "dev", "release_branch": "release", "test_branch": "qa"}
        ref, base, _, key = _seed_merge_ready_issue(
            self.forge, self.home, plan_fields={"repo_tracks": {"o/r": binding}})
        head, test, root = (ch * 40 for ch in "abc")
        project = self.forge.data["repos"]["o/r"]
        project.update(branch_heads={base: root, "qa": test, "dev": root, "release": root},
                       ancestry={head: [test], test: [root]})
        self.forge.save()
        err = io.StringIO()
        with contextlib.chdir(self.sched_dir), redirect_stderr(err), mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            rc = loop_mod.main(["--store", str(self.store_path), "--config", str(self.config_path),
                                "merge", "--action", key])
        self.assertEqual(rc, 1, err.getvalue())
        self.assertIn("qa", err.getvalue())
        self.forge.reload()
        self.assertFalse(self.forge.is_pr_merged(ref, "3.1#1"))
        self.assertEqual(self.forge.data["repos"]["o/r"]["branch_heads"][base], root)

    def test_legacy_receipt_without_delivery_binding_requires_new_attempt(self) -> None:
        issue_ref, _, _, action_key = _seed_merge_ready_issue(self.forge, self.home, bound_delivery=False)
        rc, result, error = self._run_merge(action_key)
        self.assertEqual(rc, 0, error)
        self.assertFalse(result["merged"], result)
        self.assertEqual(result["reason"], "PR 状态被改", result)
        self.forge.reload()
        self.assertFalse(self.forge.is_pr_merged(issue_ref, "3.1#1"))

    def test_cmd_merge_rejects_main_base_branch_precheck_and_race_override(self) -> None:
        # 1) Precheck rejects PR targeting main
        issue_ref, _, _, action_key = _seed_merge_ready_issue(
            self.forge, self.home, base_branch="main"
        )
        rc, out, _ = self._run_merge(action_key)
        self.assertEqual(rc, 0)
        self.assertFalse(out["merged"])
        self.assertEqual(out["reason"], "PR 状态被改")
        self.forge.reload()
        self.assertFalse(self.forge.is_pr_merged(issue_ref, "3.1#1"))

        # 2) Race: PR base_branch looks valid at precheck, but merge_pr sees merge_base_override="main"
        forge2 = FakeForge(self.root / ".fake-forge-race.json")
        home2 = self.root / "loop-home-race"
        (home2 / "roles" / "调度").mkdir(parents=True)
        ref2, _, _, act2 = _seed_merge_ready_issue(
            forge2, home2, pr_kwargs={"merge_base_override": "main"}
        )
        self.store_path = self.root / ".fake-forge-race.json"
        self.home = home2
        self.sched_dir = home2 / "roles" / "调度"
        rc2, out2, _ = self._run_merge(act2)
        self.assertEqual(rc2, 0)
        self.assertFalse(out2["merged"])
        self.assertEqual(out2["reason"], "PR 状态被改")
        forge2.reload()
        self.assertFalse(forge2.is_pr_merged(ref2, "3.1#1"))

    def test_cmd_merge_separates_rejected_queue_vs_queued_or_deferred(self) -> None:
        # 1) Platform explicitly refused without enqueuing -> definitive merge:失败
        issue_ref, _, _, act1 = _seed_merge_ready_issue(
            self.forge, self.home, pr_kwargs={"merge_rejected_queue": True}
        )
        rc1, out1, _ = self._run_merge(act1)
        self.assertEqual(rc1, 0)
        self.assertFalse(out1["merged"])
        self.assertEqual(out1["reason"], "PR 状态被改")
        self.forge.reload()
        self.assertIn("merge:3.1#1:失败", fold_issue(self.forge.get_issue(issue_ref), "alice").by_key)

        # 2) Platform queued/deferred merge -> MUST NOT write merge:失败, persists pending tuple and returns rc=3
        forge2 = FakeForge(self.root / ".fake-forge-q.json")
        home2 = self.root / "loop-home-q"
        (home2 / "roles" / "调度").mkdir(parents=True)
        ref2, expected_base2, _, act2 = _seed_merge_ready_issue(
            forge2, home2, pr_kwargs={"merge_queued": True}
        )
        self.store_path = self.root / ".fake-forge-q.json"
        self.home = home2
        self.sched_dir = home2 / "roles" / "调度"
        rc2, out2, _ = self._run_merge(act2)
        self.assertEqual(rc2, 3)
        self.assertFalse(out2["merged"])
        self.assertTrue(out2.get("pending"))
        forge2.reload()
        self.assertNotIn("merge:3.1#1:失败", fold_issue(forge2.get_issue(ref2), "alice").by_key)

        # Verify persisted pending 4-tuple exists on disk
        pending_files = list((home2 / "merge-pending").glob("*.json"))
        self.assertEqual(len(pending_files), 1)
        pending_data = json.loads(pending_files[0].read_text(encoding="utf-8"))
        self.assertEqual(pending_data["repo"], "o/r")
        self.assertEqual(pending_data["pr_id"], "o/r#31")
        self.assertEqual(pending_data["expected_head"], "a" * 40)
        self.assertEqual(pending_data["expected_base_branch"], expected_base2)

    def _settle_gitlab_repair(self, merge_sha):
        from xxn_lite_loop.forge_gitlab import GitLabForge

        ref, base, _, action = _seed_merge_ready_issue(self.forge, self.home, pr_kwargs={"merge_queued": True})
        self.assertEqual(self._run_merge(action)[0], 3)
        path = next((self.home / "merge-pending").glob("*.json"))
        head, ancestor = "a" * 40, "b" * 40
        pending = json.loads(path.read_text(encoding="utf-8"))
        pending.update(preserve_dual_parent=True, required_ancestor_sha=ancestor)
        path.write_text(json.dumps(pending), encoding="utf-8")
        self.forge.reload()
        self.forge.mark_pr_merged(ref, "3.1#1", pr_id="o/r#31", head=head, repo="o/r", base_branch=base)
        pr = self.forge.get_pr(ref, "3.1#1")
        pr.update(merge_commit_sha=merge_sha, squash_commit_sha=None, squash=False)
        gitlab = GitLabForge(host="gitlab.example.local", owner="alice", base_env={})
        landed = {ancestor}

        def read(endpoint):
            if "/compare?" in endpoint:
                sha = endpoint.split("&to=")[1]
                return {"commits": [] if sha in landed else [{"id": sha}]}
            if "/commits/" in endpoint:
                return {"id": endpoint.rsplit("/", 1)[1]}
            return {}

        with mock.patch.object(self.forge, "main_adapter", gitlab, create=True), \
                mock.patch.object(self.forge, "get_pr", return_value=pr), \
                mock.patch.object(self.forge, "merge_pr", side_effect=AssertionError("duplicate PUT")), \
                mock.patch.object(self.forge, "inspect_unmerged_default_branch_ancestor",
                                  gitlab.inspect_unmerged_default_branch_ancestor), \
                mock.patch.object(gitlab._client, "get_json", side_effect=read):
            rc, result, _ = self._run_merge(action, forge=self.forge)
            self.assertEqual(rc, 3, result)
            self.assertTrue(path.exists())
            landed.add(merge_sha or head)
            for field, value in (("squash", True), ("squash_commit_sha", "d" * 40)):
                with mock.patch.dict(pr, {field: value}):
                    self.assertEqual(self._run_merge(action, forge=self.forge)[0], 3)
            rc, result, _ = self._run_merge(action, forge=self.forge)
            self.assertEqual(rc, 0, result)
            self.assertTrue(result["settled_from_pending"])
            self.assertFalse(path.exists())

    def test_gitlab_repair_merge_commit_landing(self):
        self._settle_gitlab_repair("c" * 40)

    def test_gitlab_repair_fast_forward_landing(self):
        self._settle_gitlab_repair(None)

    def test_cmd_merge_unknown_outcome_reread_and_pending_reentry_settlement(self) -> None:
        # Subcase A: unknown_outcome where PR actually merged -> immediate reread settles to rc=0, merged=True
        ref_a, _, _, act_a = _seed_merge_ready_issue(
            self.forge, self.home, pr_kwargs={"merge_unknown_outcome": "merged"}
        )
        rc_a, out_a, _ = self._run_merge(act_a)
        self.assertEqual(rc_a, 0)
        self.assertTrue(out_a["merged"])
        self.forge.reload()
        self.assertNotIn("merge:3.1#1:失败", fold_issue(self.forge.get_issue(ref_a), "alice").by_key)

        # Subcase B: unknown_outcome where PR closed without merging -> immediate reread writes merge:失败 rc=0
        forge_b = FakeForge(self.root / ".fake-forge-b.json")
        home_b = self.root / "loop-home-b"
        (home_b / "roles" / "调度").mkdir(parents=True)
        ref_b, _, _, act_b = _seed_merge_ready_issue(
            forge_b, home_b, pr_kwargs={"merge_unknown_outcome": "closed"}
        )
        self.store_path = self.root / ".fake-forge-b.json"
        self.home = home_b
        self.sched_dir = home_b / "roles" / "调度"
        rc_b, out_b, _ = self._run_merge(act_b)
        self.assertEqual(rc_b, 0)
        self.assertFalse(out_b["merged"])
        self.assertEqual(out_b["reason"], "PR 状态被改")

        # Subcase C: unknown_outcome -> queued -> rc=3, then re-entry settles read-only WITHOUT calling merge_pr again
        forge_c = FakeForge(self.root / ".fake-forge-c.json")
        home_c = self.root / "loop-home-c"
        (home_c / "roles" / "调度").mkdir(parents=True)
        ref_c, expected_base_c, _, act_c = _seed_merge_ready_issue(
            forge_c, home_c, pr_kwargs={"merge_unknown_outcome": "queued"}
        )
        self.store_path = self.root / ".fake-forge-c.json"
        self.home = home_c
        self.sched_dir = home_c / "roles" / "调度"
        rc_c1, out_c1, _ = self._run_merge(act_c)
        self.assertEqual(rc_c1, 3)
        self.assertTrue(out_c1.get("pending"))

        # Re-entry 1: still queued -> MUST NOT invoke merge_pr, returns rc=3
        spy_forge = FakeForge(self.store_path)
        with mock.patch.object(spy_forge, "merge_pr", side_effect=AssertionError("must not call merge_pr on pending re-entry")):
            rc_c2, out_c2, _ = self._run_merge(act_c, forge=spy_forge)
        self.assertEqual(rc_c2, 3)
        self.assertTrue(out_c2.get("pending"))

        # Re-entry 2: merged with drifted head -> MUST NOT falsely succeed, stays pending rc=3
        forge_c.reload()
        forge_c.mark_pr_merged(ref_c, "3.1#1", pr_id="o/r#31", head="f" * 40, repo="o/r", base_branch=expected_base_c)
        forge_c.data["repos"]["o/r"]["issues"]["1"]["prs"]["3.1#1"]["head"] = "f" * 40
        forge_c.save()
        spy_forge2 = FakeForge(self.store_path)
        with mock.patch.object(spy_forge2, "merge_pr", side_effect=AssertionError("must not call merge_pr on pending re-entry")):
            rc_c3, out_c3, _ = self._run_merge(act_c, forge=spy_forge2)
        self.assertEqual(rc_c3, 3)
        self.assertFalse(out_c3["merged"])

        # Re-entry 3: restore exact expected head -> settles to rc=0, merged=True and clears pending file
        forge_c.data["repos"]["o/r"]["issues"]["1"]["prs"]["3.1#1"]["head"] = "a" * 40
        forge_c.save()
        spy_forge3 = FakeForge(self.store_path)
        with mock.patch.object(spy_forge3, "merge_pr", side_effect=AssertionError("must not call merge_pr on pending re-entry")):
            rc_c4, out_c4, _ = self._run_merge(act_c, forge=spy_forge3)
        self.assertEqual(rc_c4, 0)
        self.assertTrue(out_c4["merged"])
        self.assertEqual(list((home_c / "merge-pending").glob("*.json")), [])

        # Subcase D: pending re-entry when PR closed externally -> settles to merge:失败 WITHOUT calling merge_pr
        forge_d = FakeForge(self.root / ".fake-forge-d.json")
        home_d = self.root / "loop-home-d"
        (home_d / "roles" / "调度").mkdir(parents=True)
        ref_d, _, _, act_d = _seed_merge_ready_issue(
            forge_d, home_d, pr_kwargs={"merge_queued": True}
        )
        self.store_path = self.root / ".fake-forge-d.json"
        self.home = home_d
        self.sched_dir = home_d / "roles" / "调度"
        self.assertEqual(self._run_merge(act_d)[0], 3)
        forge_d.reload()
        forge_d.close_pr(ref_d, "3.1#1", repo="o/r", pr_id="o/r#31", reason="cancelled externally")
        spy_forge_d = FakeForge(self.store_path)
        with mock.patch.object(spy_forge_d, "merge_pr", side_effect=AssertionError("must not call merge_pr on pending re-entry")):
            rc_d, out_d, _ = self._run_merge(act_d, forge=spy_forge_d)
        self.assertEqual(rc_d, 0)
        self.assertFalse(out_d["merged"])
        self.assertEqual(out_d["reason"], "PR 状态被改")
        self.assertEqual(list((home_d / "merge-pending").glob("*.json")), [])

    def test_merge_sanitizes_dynamic_conflict_detail(self):
        from xxn_lite_loop.forge import ForgeConflictError

        ref, _, _, key = _seed_merge_ready_issue(self.forge, self.home)
        (self.home / "redact.yaml").write_text("v: 1\nterms: [REMOTE_SECRET]", encoding="utf-8")
        live = FakeForge(self.store_path)
        with mock.patch.object(live, "merge_pr", side_effect=ForgeConflictError("REMOTE_SECRET /tmp/detail")):
            rc, out, _ = self._run_merge(key, forge=live)
        self.assertEqual(rc, 0)
        self.assertEqual(out["reason"], "冲突")
        comments = str(live.get_issue(ref)["comments"])
        self.assertIn("[已脱敏]", comments)
        for token in ("REMOTE_SECRET", "/tmp/detail"):
            self.assertNotIn(token, comments + str(out))

    def test_cmd_merge_invokes_forge_merge_pr_with_strict_loop_base_and_no_queue(self) -> None:
        issue_ref, expected_base, _, action_key = _seed_merge_ready_issue(self.forge, self.home)
        captured: list[dict[str, Any]] = []
        live_forge = FakeForge(self.store_path)
        orig_merge_pr = live_forge.merge_pr

        def _spy_merge_pr(*args: Any, **kwargs: Any) -> MergeResult:
            captured.append({"args": args, "kwargs": dict(kwargs)})
            return orig_merge_pr(*args, **kwargs)

        with mock.patch.object(live_forge, "merge_pr", side_effect=_spy_merge_pr):
            rc, out, _ = self._run_merge(action_key, forge=live_forge)

        self.assertEqual(rc, 0)
        self.assertTrue(out["merged"])
        self.assertEqual(len(captured), 1)
        kw = captured[0]["kwargs"]
        self.assertEqual(kw["repo"], "o/r")
        self.assertEqual(kw["pr_id"], "o/r#31")
        self.assertEqual(kw["expected_head"], "a" * 40)
        self.assertEqual(kw["expected_base_branch"], expected_base)
        self.assertTrue(kw["expected_base_branch"].startswith("loop/"))
        self.assertIs(kw["allow_auto_merge"], False)
        self.assertIs(kw["allow_merge_queue"], False)

    def test_cmd_merge_no_effect_and_nonfatal_derived_sync_warning(self) -> None:
        from xxn_lite_loop.forge import ForgeAuthError

        # 1) merge_no_effect: merge_pr returns merged=True, but reread shows PR still open -> writes merge:失败(其他)
        ref1, _, _, act1 = _seed_merge_ready_issue(
            self.forge, self.home, pr_kwargs={"merge_no_effect": True}
        )
        rc1, out1, _ = self._run_merge(act1)
        self.assertEqual(rc1, 0)
        self.assertFalse(out1["merged"])
        self.assertEqual(out1["reason"], "其他")
        self.forge.reload()
        self.assertIn("merge:3.1#1:失败", fold_issue(self.forge.get_issue(ref1), "alice").by_key)

        # 2) Successful merge followed by 403 on derived label/ledger sync -> still returns rc=0, merged=True + sync_warning
        forge2 = FakeForge(self.root / ".fake-forge-syncwarn.json")
        home2 = self.root / "loop-home-syncwarn"
        (home2 / "roles" / "调度").mkdir(parents=True)
        _, _, _, act2 = _seed_merge_ready_issue(forge2, home2)
        self.store_path = self.root / ".fake-forge-syncwarn.json"
        self.home = home2
        self.sched_dir = home2 / "roles" / "调度"
        live = FakeForge(self.store_path)
        with mock.patch.object(live, "update_issue", side_effect=ForgeAuthError("403 forbidden on label sync")):
            rc2, out2, err2 = self._run_merge(act2, forge=live)
        self.assertEqual(rc2, 0)
        self.assertTrue(out2["merged"])
        self.assertIn("sync_warning", out2)
        self.assertIn("WARNING:", err2)

    def test_same_second_design_change_halts_while_strict_subsecond_passes(self) -> None:
        from xxn_lite_loop.pr_hydration import hydrate_issue_prs

        issue_ref, expected_base, _, _ = _seed_merge_ready_issue(
            self.forge, self.home, pr_id="o/r#31", head="a" * 40, with_confirm_at="2026-01-01T00:05:00Z"
        )
        des_rec = {
            "v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": [],
            "version": 1, "hash": "1234567890ab", "design_hash": "1234567890ab", "te_hash": "1234567890ab",
            "origin": "design.md", "missing": [], "at": "2026-01-01T00:05:10Z",
        }
        self.forge.add_comment(
            issue_ref,
            render_record_comment("MergeDemo", des_rec, "设计更新"),
            author="alice",
            created_at="2026-01-01T00:05:10Z",
        )
        # Same second as design:v1 (second-only precision) -> MUST halt with merge_order_unknown
        self.forge.mark_pr_merged(
            issue_ref, "3.1#1", pr_id="o/r#31", head="a" * 40, repo="o/r",
            base_branch=expected_base, merged_at="2026-01-01T00:05:10Z",
        )
        proxy = _ExternalForgeProxy(self.forge)
        h_same = hydrate_issue_prs(proxy, proxy.get_issue(issue_ref), "alice")
        self.assertTrue(h_same["prs"]["3.1#1"].get("merge_order_unknown"))
        self.assertNotIn("3.1#1", h_same["merged_prs"])

        # One side subsecond, other side second-only in same second -> STILL ambiguous -> MUST halt!
        self.forge.mark_pr_merged(
            issue_ref, "3.1#1", pr_id="o/r#31", head="a" * 40, repo="o/r",
            base_branch=expected_base, merged_at="2026-01-01T00:05:10.500000Z",
        )
        h_mixed = hydrate_issue_prs(proxy, proxy.get_issue(issue_ref), "alice")
        self.assertTrue(h_mixed["prs"]["3.1#1"].get("merge_order_unknown"))

        # Both sides explicit subsecond with distinct timestamps -> strictly ordered, succeeds!
        self.forge.data["repos"]["o/r"]["issues"]["1"]["comments"][-1]["created_at"] = "2026-01-01T00:05:10.900000Z"
        self.forge.save()
        h_strict = hydrate_issue_prs(proxy, proxy.get_issue(issue_ref), "alice")
        self.assertFalse(h_strict["prs"]["3.1#1"].get("merge_order_unknown"))
        self.assertIn("3.1#1", h_strict["merged_prs"])
        self.assertLess(h_strict["merged_prs"]["3.1#1"]["after_comment_id"], 10)

    def test_rework_carry_over_same_pr_merged_on_attempt2_does_not_halt_on_attempt1(self) -> None:
        from xxn_lite_loop.pr_hydration import hydrate_issue_prs

        sha1 = "1" * 40
        sha2 = "2" * 40
        issue_ref, expected_base, work_branch, _ = _seed_merge_ready_issue(
            self.forge, self.home, pr_id="o/r#31", head=sha1, with_confirm_at="2026-01-01T00:05:00Z"
        )
        wl = JsonlWriteLogStore(self.home / "write-log.jsonl")

        def _add(rec: dict[str, Any], body: str, ts: str) -> None:
            rec_full = {"v": 1, "at": ts, **rec}
            c = self.forge.add_comment(issue_ref, render_record_comment("MergeDemo", rec_full, body), author="alice", created_at=ts)
            wl.append(issue_ref, c, rec_full)

        # Attempt 1 fails merge due to conflict; Attempt 2 carries over same PR o/r#31 with new head sha2 and merges
        _add(
            {"kind": "merge", "key": "merge:3.1#1:失败", "by": "调度", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "unit": "3.1", "pr": "o/r#31", "reason": "冲突"},
            "冲突失败",
            "2026-01-01T00:05:30Z",
        )
        _add(
            {"kind": "brief", "key": "brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2, "refs": ["merge:3.1#1:失败"], "title": "MergeDemo·3.1#2", "session": "阶段", "workdir": str(self.home / "work/o+r-1/3.1#2/o+r"), "done_when": ["C1"], "branch": work_branch},
            "简报2",
            "2026-01-01T00:06:00Z",
        )
        _add(
            {"kind": "review", "key": "review:3.1#2-r1", "by": "阶段", "stage": "3.1", "attempt": 2, "refs": ["brief:3.1#2"], "round": 1, "pass": True, "blocking": 0},
            "评审2",
            "2026-01-01T00:06:30Z",
        )
        _add(
            {"kind": "receipt", "key": "receipt:3.1#2", "by": "阶段", "stage": "3.1", "attempt": 2, "refs": ["brief:3.1#2"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}]},
            "回执2",
            "2026-01-01T00:07:00Z",
        )
        _add(
            {"kind": "stopped", "key": "stopped:brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2, "refs": ["brief:3.1#2", "receipt:3.1#2"], "brief": "brief:3.1#2", "reason": "已交回"},
            "停会话2",
            "2026-01-01T00:07:10Z",
        )
        ask2 = f"ask:合并进基线:3.1#2:{pr_token('o/r#31')}:{sha2[:8]}"
        _add(
            {"kind": "ask", "key": ask2, "by": "调度", "stage": "3.1", "attempt": 2, "refs": ["receipt:3.1#2"], "topic": "合并进基线", "recommendation": "同意", "pr": "o/r#31", "head": sha2},
            "确认2",
            "2026-01-01T00:07:20Z",
        )
        _add(
            {"kind": "confirm", "key": f"confirm:{ask2}", "by": "用户", "stage": "3.1", "attempt": 2, "refs": [ask2], "decision": "同意", "answer": "同意", "pr": "o/r#31", "head": sha2},
            "同意2",
            "2026-01-01T00:07:30Z",
        )
        self.forge.carry_over_pr(issue_ref, "3.1#1", "3.1#2")
        self.forge.set_pr(issue_ref, "3.1#2", pr_id="o/r#31", head=sha2, repo="o/r", branch=work_branch, base_branch=expected_base, required_ci={"fast": "pass"})
        self.forge.mark_pr_merged(issue_ref, "3.1#2", pr_id="o/r#31", head=sha2, repo="o/r", base_branch=expected_base, merged_at="2026-01-01T00:08:00Z")

        # Verify both WITH merged_by (FakeForge) AND WITHOUT merged_by (real GitHub/GitLab API response)
        for strip_merged_by in (False, True):
            if strip_merged_by:
                for e in self.forge.data["repos"]["o/r"]["issues"]["1"]["prs"].values():
                    e.pop("merged_by", None)
                self.forge.save()
            proxy = _ExternalForgeProxy(self.forge)
            hydrated = hydrate_issue_prs(proxy, proxy.get_issue(issue_ref), "alice")
            folded = fold_issue(hydrated, "alice")
            self.assertEqual(folded.merge_evidence_errors, [], f"strip_merged_by={strip_merged_by}")
            self.assertEqual(check_d1_completion_conditions(folded, {}), [], f"strip_merged_by={strip_merged_by}")
            acts, _ = evaluate_issue(folded, {"owner": "alice", "repos": ["o/r"]}, host_sessions={})
            self.assertEqual(acts[0]["type"], "记收尾", acts)

    def test_pending_merged_drift_to_main_blocks_both_next_and_close_completion(self) -> None:
        from xxn_lite_loop.schema import ValidationError

        issue_ref, _, _, act = _seed_merge_ready_issue(self.forge, self.home, pr_kwargs={"merge_queued": True})
        rc1, out1, _ = self._run_merge(act)
        self.assertEqual(rc1, 3)
        self.assertTrue(out1.get("pending"))

        # Externally retarget PR to main and merge with same head SHA
        self.forge.reload()
        raw_pr = self.forge.data["repos"]["o/r"]["issues"]["1"]["prs"]["3.1#1"]
        raw_pr["base_branch"] = "main"
        self.forge.mark_pr_merged(issue_ref, "3.1#1", pr_id="o/r#31", head="a" * 40, repo="o/r", base_branch="main")

        # Re-entry detects merged_drift -> rc=3, keeps pending file
        rc2, out2, _ = self._run_merge(act)
        self.assertEqual(rc2, 3)
        self.assertEqual(out2.get("merge_status"), "merged_drift")
        self.assertEqual(len(list((self.home / "merge-pending").glob("*.json"))), 1)

        # `loop next` MUST emit merge-evidence bell (NEVER 记收尾)
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        next_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.config_path), "next", "--issue", issue_ref]
        )
        next_out_buf = io.StringIO()
        from xxn_lite_loop.commands_partner import cmd_next
        from xxn_lite_loop.commands_session import cmd_close
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}), mock.patch("sys.stdout", next_out_buf):
            self.assertEqual(cmd_next(next_args, FakeForge(self.store_path), cfg), 0)
        next_data = json.loads(next_out_buf.getvalue())
        self.assertEqual(len(next_data["actions"]), 1)
        self.assertEqual(next_data["actions"][0]["type"], "记门铃并敲门铃")
        self.assertIn("merge-evidence", next_data["actions"][0]["for"])

        # `loop close --result 完成` MUST reject with ValidationError (zero close written)
        partner_dir = self.home / "roles" / "搭档"
        partner_dir.mkdir(parents=True, exist_ok=True)
        close_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.config_path), "close", "--issue", issue_ref, "--result", "完成", "--reason", "尝试误收尾"]
        )
        prev_cwd = os.getcwd()
        try:
            os.chdir(partner_dir)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                with self.assertRaises(ValidationError):
                    cmd_close(close_args, FakeForge(self.store_path), cfg, write_log=JsonlWriteLogStore(self.home / "write-log.jsonl"))
        finally:
            os.chdir(prev_cwd)
        self.forge.reload()
        self.assertIsNone(fold_issue(self.forge.get_issue(issue_ref), "alice").close)

    def test_pending_closed_failure_settlement_clears_pending_even_if_derived_sync_returns_403(self) -> None:
        from xxn_lite_loop.forge import ForgeAuthError

        issue_ref, _, _, act = _seed_merge_ready_issue(self.forge, self.home, pr_kwargs={"merge_queued": True})
        self.assertEqual(self._run_merge(act)[0], 3)
        self.forge.reload()
        self.forge.close_pr(issue_ref, "3.1#1", repo="o/r", pr_id="o/r#31", reason="closed externally")

        live = FakeForge(self.store_path)
        with mock.patch.object(live, "update_issue", side_effect=ForgeAuthError("403 forbidden on label sync")):
            rc, out, err = self._run_merge(act, forge=live)

        self.assertEqual(rc, 0)
        self.assertFalse(out["merged"])
        self.assertEqual(out["reason"], "PR 状态被改")
        self.assertIn("sync_warning", out)
        self.assertIn("WARNING:", err)
        self.assertEqual(list((self.home / "merge-pending").glob("*.json")), [])
        self.forge.reload()
        self.assertIn("merge:3.1#1:失败", fold_issue(self.forge.get_issue(issue_ref), "alice").by_key)

    def test_merged_response_reread_timeout_saves_pending_returns_3_and_settles_on_retry(self) -> None:
        from xxn_lite_loop.forge import ForgeNetworkError

        issue_ref, _, _, act = _seed_merge_ready_issue(self.forge, self.home)
        live = FakeForge(self.store_path)
        orig_merge_pr = live.merge_pr
        orig_get_pr = live.get_pr
        state = {"merged": False}

        def wrapped_merge_pr(*args: Any, **kwargs: Any) -> Any:
            res = orig_merge_pr(*args, **kwargs)
            state["merged"] = True
            return res

        def flaky_get_pr(*args: Any, **kwargs: Any) -> dict[str, Any] | None:
            if state["merged"]:
                raise ForgeNetworkError("post-merge readback timeout", sent=True)
            return orig_get_pr(*args, **kwargs)

        with mock.patch.object(live, "merge_pr", side_effect=wrapped_merge_pr), mock.patch.object(
            live, "get_pr", side_effect=flaky_get_pr
        ):
            rc1, out1, _ = self._run_merge(act, forge=live)

        self.assertEqual(rc1, 3)
        self.assertEqual(out1["status"], "待确认")
        pending_files = list((self.home / "merge-pending").glob("*.json"))
        self.assertEqual(len(pending_files), 1)
        self.forge.reload()
        self.assertTrue(self.forge.is_pr_merged(issue_ref, "3.1#1", repo="o/r", pr_id="o/r#31"))

        # Retry without fault settles cleanly to merged=True and clears pending
        rc2, out2, _ = self._run_merge(act)
        self.assertEqual(rc2, 0)
        self.assertTrue(out2["merged"])
        self.assertEqual(list((self.home / "merge-pending").glob("*.json")), [])

    def test_same_prefix_wrong_baseline_branch_without_pending_blocks_next_and_close(self) -> None:
        from xxn_lite_loop.schema import ValidationError

        for self_hydrated in (True, False):
            with self.subTest(self_hydrated=self_hydrated):
                issue_ref, expected_base, work_branch, _ = _seed_merge_ready_issue(self.forge, self.home)
                head_sha = "a" * 40
                wrong_base = f"{expected_base}-separate"
                self.forge.reload()
                self.forge.set_pr(
                    issue_ref,
                    "3.1#1",
                    repo="o/r",
                    pr_id="o/r#31",
                    head=head_sha,
                    branch=work_branch,
                    base_branch=wrong_base,
                    state="merged",
                    merged_at="2026-04-20T10:15:00Z",
                )
                iss_raw = self.forge.get_issue(issue_ref)
                last_cid = iss_raw["comments"][-1]["id"]
                iss_raw.setdefault("merged_prs", {})["3.1#1"] = {
                    "pr": "o/r#31",
                    "repo": "o/r",
                    "head": head_sha,
                    "base_branch": wrong_base,
                    "after_comment_id": last_cid,
                }
                self.forge.save()

                live = FakeForge(self.store_path)
                forge_arg = live if self_hydrated else _ExternalForgeProxy(live)
                self.assertEqual(list((self.home / "merge-pending").glob("*.json")), [])

                cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
                next_args = loop_mod.build_parser().parse_args(
                    ["--store", str(self.store_path), "--config", str(self.config_path), "next", "--issue", issue_ref]
                )
                buf_next = io.StringIO()
                from xxn_lite_loop.commands_partner import cmd_next
                from xxn_lite_loop.commands_session import cmd_close
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}), mock.patch("sys.stdout", buf_next):
                    rc_next = cmd_next(next_args, forge_arg, cfg)
                self.assertEqual(rc_next, 0)
                next_out = json.loads(buf_next.getvalue())
                actions = next_out.get("actions", [])
                self.assertEqual(len(actions), 1)
                self.assertEqual(actions[0]["type"], "记门铃并敲门铃")
                self.assertIn("merge-evidence", actions[0]["for"])

                partner_dir = self.home / "roles" / "搭档"
                partner_dir.mkdir(parents=True, exist_ok=True)
                close_args = loop_mod.build_parser().parse_args(
                    ["--store", str(self.store_path), "--config", str(self.config_path), "close", "--issue", issue_ref, "--result", "完成", "--reason", "try close"]
                )
                prev_cwd = os.getcwd()
                try:
                    os.chdir(partner_dir)
                    with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                        with self.assertRaises(ValidationError):
                            cmd_close(close_args, forge_arg, cfg, write_log=JsonlWriteLogStore(self.home / "write-log.jsonl"))
                finally:
                    os.chdir(prev_cwd)
                self.forge.reload()
                self.assertIsNone(fold_issue(self.forge.get_issue(issue_ref), "alice").close)


class TestPhase3SameSecondWitnessAndCiWait(unittest.TestCase):
    """Tests for 0.5 local causal merge witness & 0.6 CI pending/grace wait."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "loop-home"
        self.sched_dir = self.home / "roles" / "调度"
        self.sched_dir.mkdir(parents=True)
        self.store_path = self.root / ".fake-forge.json"
        self.config_path = self.root / ".loop-config.json"
        self.config_path.write_text(json.dumps({"owner": "alice", "repos": ["o/r"]}), encoding="utf-8")
        self.forge = FakeForge(self.store_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_merge(
        self,
        action_key: str,
        *,
        forge: Any = None,
        config_override: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any], str]:
        cfg = dict(config_override) if config_override is not None else json.loads(self.config_path.read_text(encoding="utf-8"))
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.config_path), "merge", "--action", action_key]
        )
        prev_cwd = os.getcwd()
        target_forge = forge if forge is not None else FakeForge(self.store_path)
        wl = JsonlWriteLogStore(self.home / "write-log.jsonl")
        try:
            os.chdir(self.sched_dir)
            from xxn_lite_loop.commands_merge import cmd_merge
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                with mock.patch("sys.stdout", out_buf), redirect_stderr(err_buf):
                    rc = cmd_merge(args, target_forge, cfg, write_log=wl)
        finally:
            os.chdir(prev_cwd)
        payload = json.loads(out_buf.getvalue()) if out_buf.getvalue().strip() else {}
        return rc, payload, err_buf.getvalue()

    def test_same_second_causal_witness_anchors_backfills_merged_at_and_excludes_ledger_refs(self) -> None:
        confirm_ts = "2026-01-01T00:05:00Z"
        issue_ref, expected_base, _, action_key = _seed_merge_ready_issue(
            self.forge, self.home, with_confirm_at=confirm_ts
        )
        folded_pre = fold_issue(self.forge.get_issue(issue_ref), "alice")
        confirm_key = next(k for k in folded_pre.by_key if k.startswith("confirm:ask:合并进基线:3.1#1:"))
        confirm_cid = folded_pre.comment_id_by_key[confirm_key]

        live = FakeForge(self.store_path)
        proxy = _ExternalForgeProxy(live)
        orig_mark = live.mark_pr_merged

        def _same_sec_mark(*args: Any, **kwargs: Any) -> dict[str, Any]:
            kwargs["merged_at"] = confirm_ts
            return orig_mark(*args, **kwargs)

        with mock.patch.object(live, "mark_pr_merged", side_effect=_same_sec_mark):
            rc, out, err = self._run_merge(action_key, forge=proxy)

        self.assertEqual(rc, 0, f"out={out} err={err}")
        self.assertTrue(out["merged"], out)

        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            w_store = MergeWitnessStore()
            witness = w_store.load(issue_ref, "3.1#1")
            hydrated = hydrate_issue_prs(proxy, proxy.get_issue(issue_ref), "alice")
        self.assertIsNotNone(witness)
        assert witness is not None
        self.assertEqual(witness["confirm_cid"], confirm_cid)
        self.assertEqual(witness["merged_at"], confirm_ts)
        self.assertEqual(witness["base_branch"], expected_base)
        self.assertFalse(hydrated["prs"]["3.1#1"].get("merge_order_unknown"))
        self.assertEqual(hydrated["merged_prs"]["3.1#1"]["after_comment_id"], confirm_cid)

        # Ledger comments MUST NOT reference local merge witness
        self.forge.reload()
        for c in self.forge.get_issue(issue_ref)["comments"]:
            self.assertNotIn("merge-witness", c.get("body", ""))
            self.assertNotIn("witness", c.get("body", ""))

    def test_witness_write_and_backfill_oserror_degrade_and_corrupt_load_returns_none(self) -> None:
        issue_ref, expected_base, _, action_key = _seed_merge_ready_issue(
            self.forge, self.home, with_confirm_at="2026-01-01T00:05:00Z"
        )
        # 1) Save OSError degrades with WARNING and does NOT fail merge when merged_at is strictly later
        live = FakeForge(self.store_path)
        proxy = _ExternalForgeProxy(live)
        with mock.patch.object(MergeWitnessStore, "save", side_effect=OSError("disk full")):
            rc, out, err = self._run_merge(action_key, forge=proxy)
        self.assertEqual(rc, 0, out)
        self.assertTrue(out["merged"], out)
        self.assertIn("WARNING:", err)

        # 2) Backfill update_merged_at OSError degrades with WARNING and still settles rc=0
        forge2 = FakeForge(self.root / ".fake-forge-bf.json")
        home2 = self.root / "loop-home-bf"
        (home2 / "roles" / "调度").mkdir(parents=True)
        self.store_path = self.root / ".fake-forge-bf.json"
        self.home = home2
        self.sched_dir = home2 / "roles" / "调度"
        _, _, _, act2 = _seed_merge_ready_issue(forge2, home2, with_confirm_at="2026-01-01T00:05:00Z")
        live2 = FakeForge(self.store_path)
        proxy2 = _ExternalForgeProxy(live2)
        with mock.patch.object(MergeWitnessStore, "update_merged_at", side_effect=OSError("readonly fs")):
            rc2, out2, err2 = self._run_merge(act2, forge=proxy2)
        self.assertEqual(rc2, 0, out2)
        self.assertTrue(out2["merged"], out2)
        self.assertIn("WARNING:", err2)

        # 3) Corrupt / incomplete witness JSON degrades to None and falls back to merge_order_unknown
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home2)}):
            w_store = MergeWitnessStore()
            w_path = w_store.path_for(issue_ref, "3.1#1")
            w_path.parent.mkdir(parents=True, exist_ok=True)
            w_path.write_text("{corrupt json", encoding="utf-8")
            self.assertIsNone(w_store.load(issue_ref, "3.1#1"))
            w_path.write_text(json.dumps({"issue": issue_ref, "unit_attempt": "3.1#1"}), encoding="utf-8")
            self.assertIsNone(w_store.load(issue_ref, "3.1#1"))

    def test_same_second_unwitnessed_external_merge_and_not_open_pending_remain_unknown(self) -> None:
        confirm_ts = "2026-01-01T00:05:00Z"
        issue_ref, expected_base, _, action_key = _seed_merge_ready_issue(
            self.forge, self.home, with_confirm_at=confirm_ts
        )
        # Case A: External manual merge at exact confirm second (no witness) -> merge_order_unknown
        self.forge.mark_pr_merged(
            issue_ref, "3.1#1", pr_id="o/r#31", head="a" * 40, repo="o/r",
            base_branch=expected_base, merged_at=confirm_ts,
        )
        proxy = _ExternalForgeProxy(FakeForge(self.store_path))
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            hydrated = hydrate_issue_prs(proxy, proxy.get_issue(issue_ref), "alice")
        self.assertTrue(hydrated["prs"]["3.1#1"].get("merge_order_unknown"))
        self.assertNotIn("3.1#1", hydrated["merged_prs"])

        # Case B: Pending record exists / platform returns not_open (never merged by this call) -> no witness -> rc=3
        forge_b = FakeForge(self.root / ".fake-forge-notopen.json")
        home_b = self.root / "loop-home-notopen"
        (home_b / "roles" / "调度").mkdir(parents=True)
        self.store_path = self.root / ".fake-forge-notopen.json"
        self.home = home_b
        self.sched_dir = home_b / "roles" / "调度"
        ref_b, exp_base_b, _, act_b = _seed_merge_ready_issue(forge_b, home_b, with_confirm_at=confirm_ts)
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home_b)}):
            MergePendingStore().save(
                ref_b, "3.1#1", unit="3.1", attempt=1, repo="o/r", pr_id="o/r#31",
                expected_head="a" * 40, expected_base_branch=exp_base_b, status="queued_or_deferred",
            )
        forge_b.mark_pr_merged(
            ref_b, "3.1#1", pr_id="o/r#31", head="a" * 40, repo="o/r",
            base_branch=exp_base_b, merged_at=confirm_ts,
        )
        proxy_b = _ExternalForgeProxy(FakeForge(self.store_path))
        with mock.patch.object(proxy_b, "merge_pr", side_effect=AssertionError("must not call merge_pr")):
            rc_b, out_b, _ = self._run_merge(act_b, forge=proxy_b)
        self.assertEqual(rc_b, 3)
        self.assertEqual(out_b.get("merge_status"), "merge_order_unknown")
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home_b)}):
            self.assertIsNone(MergeWitnessStore().load(ref_b, "3.1#1"))

        # Case C: merge_pr itself returns status="not_open" when already merged in same second -> no witness -> rc=3
        forge_c = FakeForge(self.root / ".fake-forge-notopen2.json")
        home_c = self.root / "loop-home-notopen2"
        (home_c / "roles" / "调度").mkdir(parents=True)
        self.store_path = self.root / ".fake-forge-notopen2.json"
        self.home = home_c
        self.sched_dir = home_c / "roles" / "调度"
        ref_c, exp_base_c, _, act_c = _seed_merge_ready_issue(forge_c, home_c, with_confirm_at=confirm_ts)
        live_c = FakeForge(self.store_path)
        proxy_c = _ExternalForgeProxy(live_c)

        def _not_open_merge(*args: Any, **kwargs: Any) -> MergeResult:
            live_c.mark_pr_merged(
                ref_c, "3.1#1", pr_id="o/r#31", head="a" * 40, repo="o/r",
                base_branch=exp_base_c, merged_at=confirm_ts,
            )
            return MergeResult(
                merged=False, status="not_open", pr_id="o/r#31", repo="o/r",
                head="a" * 40, base_branch=exp_base_c, detail="already merged externally",
            )

        with mock.patch.object(live_c, "merge_pr", side_effect=_not_open_merge):
            rc_c, out_c, _ = self._run_merge(act_c, forge=proxy_c)
        self.assertEqual(rc_c, 3)
        self.assertEqual(out_c.get("merge_status"), "merge_order_unknown")
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home_c)}):
            self.assertIsNone(MergeWitnessStore().load(ref_c, "3.1#1"))

    def test_same_second_confirm_plus_other_critical_record_both_orders_remain_unknown(self) -> None:
        confirm_ts = "2026-01-01T00:05:00Z"
        for order in (
            "design_after_confirm",
            "design_before_confirm",
            "brief_same_second",
            "receipt_same_second",
            "second_confirm_same_second",
        ):
            with self.subTest(order=order):
                f = FakeForge(self.root / f".fake-{order}.json")
                h_dir = self.root / f"home-{order}"
                h_dir.mkdir(parents=True)
                issue_ref, expected_base, _, _ = _seed_merge_ready_issue(f, h_dir, with_confirm_at=confirm_ts)
                raw_iss = f.data["repos"]["o/r"]["issues"]["1"]
                confirm_comment = raw_iss["comments"][-1]
                confirm_cid = int(confirm_comment["id"])

                if order == "design_after_confirm":
                    des_rec = {
                        "v": 1, "kind": "design", "key": "design:v2", "by": "搭档", "stage": "", "refs": [],
                        "version": 2, "hash": "1234567890ab", "design_hash": "1234567890ab", "te_hash": "1234567890ab",
                        "origin": "design.md", "missing": [], "at": confirm_ts,
                    }
                    f.add_comment(issue_ref, render_record_comment("MergeDemo", des_rec, "设计更新"), author="alice", created_at=confirm_ts)
                elif order == "design_before_confirm":
                    des_rec = {
                        "v": 1, "kind": "design", "key": "design:v2", "by": "搭档", "stage": "", "refs": [],
                        "version": 2, "hash": "1234567890ab", "design_hash": "1234567890ab", "te_hash": "1234567890ab",
                        "origin": "design.md", "missing": [], "at": confirm_ts,
                    }
                    max_id = max(c["id"] for c in raw_iss["comments"])
                    raw_iss["comments"].insert(
                        -1,
                        {
                            "id": max_id + 1,
                            "author": "alice",
                            "body": render_record_comment("MergeDemo", des_rec, "设计更新"),
                            "created_at": confirm_ts,
                            "updated_at": confirm_ts,
                            "url": "https://fake.git/o/r/issues/1#design-before",
                        },
                    )
                    f.save()
                elif order == "brief_same_second":
                    from xxn_lite_loop.schema import parse_comment_record
                    for c in raw_iss["comments"]:
                        rec = parse_comment_record(c)
                        if isinstance(rec, dict) and rec.get("key") == "brief:3.1#1":
                            c["created_at"] = confirm_ts
                    f.save()
                elif order == "receipt_same_second":
                    from xxn_lite_loop.schema import parse_comment_record
                    for c in raw_iss["comments"]:
                        rec = parse_comment_record(c)
                        if isinstance(rec, dict) and rec.get("key") == "receipt:3.1#1":
                            c["created_at"] = confirm_ts
                    f.save()
                elif order == "second_confirm_same_second":
                    other_conf = {
                        "v": 1, "kind": "confirm", "key": f"confirm:自动:合并进基线:3.1#1:{pr_token('o/r#31')}:{'a'*8}",
                        "by": "偏好", "stage": "3.1", "attempt": 1, "refs": ["receipt:3.1#1"],
                        "decision": "同意", "answer": "自动同意", "pr": "o/r#31", "head": "a" * 40, "at": confirm_ts,
                    }
                    f.add_comment(issue_ref, render_record_comment("MergeDemo", other_conf, "二次确认"), author="alice", created_at=confirm_ts)

                f.mark_pr_merged(
                    issue_ref, "3.1#1", pr_id="o/r#31", head="a" * 40, repo="o/r",
                    base_branch=expected_base, merged_at=confirm_ts,
                )
                witness = {
                    "issue": issue_ref, "unit_attempt": "3.1#1", "repo": "o/r", "pr_id": "o/r#31",
                    "head": "a" * 40, "base_branch": expected_base, "confirm_cid": confirm_cid,
                    "merged_at": None, "recorded_at": confirm_ts,
                }
                pr_entry = f.get_pr(issue_ref, "3.1#1")
                assert pr_entry is not None
                after_cid, unknown_reason = _derive_merge_order(
                    f.get_issue(issue_ref), "alice", "3.1", 1, "3.1#1", pr_entry, expected_base,
                    witness=witness, expected_repo="o/r",
                )
                self.assertIsNone(after_cid, f"expected unknown for {order}")
                self.assertIsNotNone(unknown_reason)

    def test_mixed_second_and_millisecond_timestamps_with_and_without_witness(self) -> None:
        issue_ref, expected_base, _, _ = _seed_merge_ready_issue(
            self.forge, self.home, with_confirm_at="2026-01-01T00:05:00Z"
        )
        folded_pre = fold_issue(self.forge.get_issue(issue_ref), "alice")
        confirm_key = next(k for k in folded_pre.by_key if k.startswith("confirm:ask:合并进基线:3.1#1:"))
        confirm_cid = folded_pre.comment_id_by_key[confirm_key]

        # Confirm second-only, merged_at subsecond in same second:
        self.forge.mark_pr_merged(
            issue_ref, "3.1#1", pr_id="o/r#31", head="a" * 40, repo="o/r",
            base_branch=expected_base, merged_at="2026-01-01T00:05:00.500Z",
        )
        pr_entry = self.forge.get_pr(issue_ref, "3.1#1")
        assert pr_entry is not None
        # Without witness -> unknown
        cid_no_w, reason_no_w = _derive_merge_order(
            self.forge.get_issue(issue_ref), "alice", "3.1", 1, "3.1#1", pr_entry, expected_base,
            witness=None, expected_repo="o/r",
        )
        self.assertIsNone(cid_no_w)
        self.assertIsNotNone(reason_no_w)

        # With valid witness -> anchors at confirm_cid
        witness = {
            "issue": issue_ref, "unit_attempt": "3.1#1", "repo": "o/r", "pr_id": "o/r#31",
            "head": "a" * 40, "base_branch": expected_base, "confirm_cid": confirm_cid,
            "merged_at": None, "recorded_at": "2026-01-01T00:05:00Z",
        }
        cid_with_w, reason_with_w = _derive_merge_order(
            self.forge.get_issue(issue_ref), "alice", "3.1", 1, "3.1#1", pr_entry, expected_base,
            witness=witness, expected_repo="o/r",
        )
        self.assertEqual(cid_with_w, confirm_cid)
        self.assertIsNone(reason_with_w)

    def test_fake_forge_ci_priority_ci_head_and_sibling_pending_checks(self) -> None:
        iss = self.forge.create_issue("o/r", "CiFake", "body", "alice", labels=["loop"])
        ref = iss["ref"]
        head_a = "a" * 40

        # 1) ci_head mismatch -> missing
        self.forge.set_pr(ref, "3.1#1", pr_id="o/r#10", head=head_a, repo="o/r", required_ci={"ci": "pass"}, ci_head="0" * 40)
        ok, reason, _ = self.forge.check_pr_required_ci(ref, "3.1#1", repo="o/r", pr_id="o/r#10")
        self.assertFalse(ok)
        self.assertEqual(reason, "缺必需的 CI 结果")

        # 2) required_ci priority: fail > pending > missing
        self.forge.set_pr(ref, "3.2#1", pr_id="o/r#11", head=head_a, repo="o/r", required_ci={"a": None, "b": "running", "c": "fail"})
        ok, reason, _ = self.forge.check_pr_required_ci(ref, "3.2#1", repo="o/r", pr_id="o/r#11")
        self.assertFalse(ok)
        self.assertEqual(reason, "CI 不过")

        # 3) missing required_ci + sibling pending check -> CI 运行中
        self.forge.set_pr(
            ref, "3.3#1", pr_id="o/r#12", head=head_a, repo="o/r",
            required_ci={"CI Result": None}, other_checks={"Fast Gate": "in_progress"},
        )
        ok, reason, _ = self.forge.check_pr_required_ci(ref, "3.3#1", repo="o/r", pr_id="o/r#12")
        self.assertFalse(ok)
        self.assertEqual(reason, CI_PENDING_REASON)

        # 4) ci branch supports pending/running/in_progress/queued
        for idx, state in enumerate(("pending", "running", "in_progress", "queued"), start=20):
            ua = f"3.{idx}#1"
            pid = f"o/r#{idx}"
            self.forge.set_pr(ref, ua, pr_id=pid, head=head_a, repo="o/r", ci=state)
            ok_s, r_s, _ = self.forge.check_pr_required_ci(ref, ua, repo="o/r", pr_id=pid)
            self.assertFalse(ok_s)
            self.assertEqual(r_s, CI_PENDING_REASON)

    def test_cmd_merge_checks_conflict_and_review_before_ci_wait(self) -> None:
        # 1) conflict=True short-circuits BEFORE check_pr_required_ci
        issue_ref, _, _, act1 = _seed_merge_ready_issue(
            self.forge, self.home, pr_kwargs={"conflict": True, "required_ci": {"fast": "pending"}}
        )
        live = FakeForge(self.store_path)
        with mock.patch.object(live, "check_pr_required_ci", side_effect=AssertionError("must check conflict before CI")):
            rc, out, _ = self._run_merge(act1, forge=live)
        self.assertEqual(rc, 0)
        self.assertFalse(out["merged"])
        self.assertEqual(out["reason"], "冲突")

        # 2) Blocking review does NOT enter CI wait even when CI is pending
        forge2 = FakeForge(self.root / ".fake-forge-rev.json")
        home2 = self.root / "loop-home-rev"
        (home2 / "roles" / "调度").mkdir(parents=True)
        self.store_path = self.root / ".fake-forge-rev.json"
        self.home = home2
        self.sched_dir = home2 / "roles" / "调度"
        ref2, _, _, act2 = _seed_merge_ready_issue(
            forge2, home2, pr_kwargs={"required_ci": {"fast": "pending"}}
        )
        # Mutate the review comment in-place (preserving write-log digest? Better: use _latest_review_has_blocking patch or valid blocking review before merge)
        live2 = FakeForge(self.store_path)
        with mock.patch("xxn_lite_loop.commands_merge._latest_review_has_blocking", return_value=True):
            rc2, out2, _ = self._run_merge(act2, forge=live2)
        self.assertEqual(rc2, 0)
        self.assertFalse(out2["merged"])
        self.assertEqual(out2["reason"], "评审仍有阻塞")

    def test_single_hop_ci_and_route_boundaries(self) -> None:
        for i, (signal, tier, stages, mainline, allow_no_ci, merged) in enumerate([
            ("pending", "直行", ["3.1"], True, False, True),
            (None, "直行", ["3.1"], True, False, True),
            ("skipped", "直行", ["3.1"], True, False, True),
            ("fail", "直行", ["3.1"], True, False, False),
            ("pending", "直行", ["3.1", "3.2"], True, False, False),
            ("pending", "直行", ["3.1", "4"], True, False, False),
            ("pending", "直行", ["3.1", "5"], True, False, False),
            ("pending", "定型", ["3.1"], True, False, False),
            ("pending", "实证", ["3.1"], True, False, False),
            ("pending", "直行", ["3.1"], False, False, False),
            ("pending", "直行", ["3.1"], True, True, False),
            ("pending", "直行", ["3.1"], True, "false", False),
        ]):
            with self.subTest(case=i):
                ref, _, _, action = _seed_merge_ready_issue(
                    self.forge, self.home, pr_id=f"o/r#{31+i}",
                    plan_fields={"mainline_merge": mainline, "tier": tier,
                                 "stages": [{"id": u, "name": u} for u in stages]},
                    pr_kwargs={"required_ci": {"test": signal}},
                )
                cfg = {"owner": "alice", "repos": ["o/r"], "repos_config": {"O/R": {"allow_no_ci": allow_no_ci}}}
                rc, out, _ = self._run_merge(action, forge=self.forge, config_override=cfg)
                self.assertEqual(out.get("merged"), merged, out)
                if signal == "fail":
                    self.assertEqual(out["reason"], "CI 不过")
                elif not merged:
                    self.assertEqual((rc, out["status"]), (3, "等待CI"))

    def test_single_hop_stale_and_legacy_ci_signals(self) -> None:
        for i, (fields, expected) in enumerate([
            ({"required_ci": None, "ci": "fail"}, False),
            ({"required_ci": {}, "ci_head": "b" * 40}, True),
            ({"required_ci": {}}, True),
        ]):
            with self.subTest(fields=fields):
                _, _, _, action = _seed_merge_ready_issue(
                    self.forge, self.home, pr_id=f"o/r#{70+i}", plan_fields={"mainline_merge": True},
                    pr_kwargs=fields,
                )
                rc, out, _ = self._run_merge(action, forge=self.forge)
                self.assertEqual((rc, out["merged"]), (0, expected), out)
                if not expected:
                    self.assertEqual(out["reason"], "CI 不过")

    def test_single_hop_protected_baseline_retry(self) -> None:
        from datetime import datetime, timezone

        receipt_time = datetime(2026, 1, 1, 0, 4, tzinfo=timezone.utc)
        for i, (signal, minute, grace, receipt_dt, retry) in enumerate([
            ("pending", 10, 0, receipt_time, "pass"),
            (None, 6, 300, receipt_time, "fail"),
            (None, 9, 300, receipt_time, None),
            (None, 6, 0, receipt_time, None),
            (None, 6, 300, None, None),
        ]):
            with self.subTest(signal=signal, minute=minute, grace=grace):
                ref, _, _, action = _seed_merge_ready_issue(
                    self.forge, self.home, pr_id=f"o/r#{51+i}", plan_fields={"mainline_merge": True},
                    pr_kwargs={"required_ci": {"test": signal}},
                )
                rejected = MergeResult(False, "failed", f"o/r#{51+i}", detail="ci_must_pass")
                now = datetime(2026, 1, 1, 0, minute, tzinfo=timezone.utc)
                with (
                    mock.patch("xxn_lite_loop.commands_merge.resolve_ci_pending_grace_seconds_for_issue", return_value=grace),
                    mock.patch("xxn_lite_loop.commands_merge._resolve_receipt_timestamp_utc", return_value=receipt_dt),
                    mock.patch.object(self.forge, "merge_pr", return_value=rejected) as merge,
                    mock.patch("xxn_lite_loop.commands_merge._now_utc", return_value=now),
                    mock.patch.object(MergePendingStore, "save") as pending,
                    mock.patch.object(MergeWitnessStore, "save") as witness,
                ):
                    rc, out, _ = self._run_merge(action, forge=self.forge)
                merge.assert_called_once()
                pending.assert_not_called()
                witness.assert_not_called()
                self.assertEqual(out["reason"], CI_PENDING_REASON if signal else "缺必需的 CI 结果")
                records = fold_issue(self.forge.get_issue(ref), "alice").by_key
                if retry is None:
                    self.assertEqual(rc, 0)
                    self.assertIn("merge:3.1#1:失败", records)
                    continue
                self.assertEqual((rc, out["status"], out["detail"]), (3, "等待CI", "ci_must_pass"))
                self.assertNotIn("merge:3.1#1:失败", records)
                if not signal:
                    self.assertEqual((out["ci_grace_wait"], out["grace_seconds"]), (True, 300))
                self.forge.get_issue(ref)["prs"]["3.1#1"]["required_ci"]["test"] = retry
                self.forge.save()
                rc, out, _ = self._run_merge(action, forge=self.forge)
                self.assertEqual(rc, 0, out)
                self.assertEqual(out["merged"], retry == "pass", out)
                if retry == "fail":
                    self.assertEqual(out["reason"], "CI 不过")

    def test_cmd_merge_ci_pending_and_missing_grace_period_zero_write_wait(self) -> None:
        from datetime import datetime, timezone

        # 1) CI 运行中 -> rc=3, zero platform writes, zero write-log entries, no merge:失败
        ref1, _, _, act1 = _seed_merge_ready_issue(
            self.forge, self.home, pr_kwargs={"required_ci": {"fast": "pending"}}
        )
        comments_before = len(self.forge.get_issue(ref1)["comments"])
        wl_before = (self.home / "write-log.jsonl").read_text(encoding="utf-8")
        rc1, out1, _ = self._run_merge(act1)
        self.assertEqual(rc1, 3, out1)
        self.assertEqual(out1["status"], "等待CI")
        self.assertFalse(out1["merged"])
        self.assertTrue(out1["ci_pending"])
        self.assertTrue(out1["retryable"])
        self.assertEqual(out1["reason"], CI_PENDING_REASON)
        self.forge.reload()
        self.assertEqual(len(self.forge.get_issue(ref1)["comments"]), comments_before)
        self.assertEqual((self.home / "write-log.jsonl").read_text(encoding="utf-8"), wl_before)
        self.assertNotIn("merge:3.1#1:失败", fold_issue(self.forge.get_issue(ref1), "alice").by_key)

        # 2) Missing CI within default 300s grace -> rc=3, ci_grace_wait=True, zero platform writes
        forge2 = FakeForge(self.root / ".fake-forge-grace.json")
        home2 = self.root / "loop-home-grace"
        (home2 / "roles" / "调度").mkdir(parents=True)
        self.store_path = self.root / ".fake-forge-grace.json"
        self.home = home2
        self.sched_dir = home2 / "roles" / "调度"
        ref2, _, _, act2 = _seed_merge_ready_issue(
            forge2, home2, pr_kwargs={"required_ci": {"fast": None}}
        )
        # Receipt in _seed_merge_ready_issue is at 2026-01-01T00:04:00Z -> test with clock 120s later (within 300s)
        within_grace = datetime(2026, 1, 1, 0, 6, 0, tzinfo=timezone.utc)
        comments_b2 = len(forge2.get_issue(ref2)["comments"])
        with mock.patch("xxn_lite_loop.commands_merge._now_utc", return_value=within_grace):
            rc2, out2, _ = self._run_merge(act2)
        self.assertEqual(rc2, 3, out2)
        self.assertEqual(out2["status"], "等待CI")
        self.assertTrue(out2["ci_pending"])
        self.assertTrue(out2["ci_grace_wait"])
        self.assertEqual(out2["grace_seconds"], 300)
        self.assertEqual(out2["reason"], "缺必需的 CI 结果")
        forge2.reload()
        self.assertEqual(len(forge2.get_issue(ref2)["comments"]), comments_b2)

        # 3) Missing CI after 300s grace expires -> writes merge:失败 (rc=0)
        after_grace = datetime(2026, 1, 1, 0, 9, 1, tzinfo=timezone.utc)
        with mock.patch("xxn_lite_loop.commands_merge._now_utc", return_value=after_grace):
            rc3, out3, _ = self._run_merge(act2)
        self.assertEqual(rc3, 0, out3)
        self.assertFalse(out3["merged"])
        self.assertEqual(out3["reason"], "缺必需的 CI 结果")
        forge2.reload()
        self.assertIn("merge:3.1#1:失败", fold_issue(forge2.get_issue(ref2), "alice").by_key)

        # 4) ci_pending_grace_seconds=0 via preferences.yaml -> immediate merge:失败 even 1s after receipt
        forge4 = FakeForge(self.root / ".fake-forge-grace0.json")
        home4 = self.root / "loop-home-grace0"
        (home4 / "roles" / "调度").mkdir(parents=True)
        (home4 / "preferences.yaml").write_text("patrol:\n  ci_pending_grace_seconds: 0\n", encoding="utf-8")
        self.store_path = self.root / ".fake-forge-grace0.json"
        self.home = home4
        self.sched_dir = home4 / "roles" / "调度"
        ref4, _, _, act4 = _seed_merge_ready_issue(
            forge4, home4, pr_kwargs={"required_ci": {"fast": None}}
        )
        one_sec_later = datetime(2026, 1, 1, 0, 4, 1, tzinfo=timezone.utc)
        with mock.patch("xxn_lite_loop.commands_merge._now_utc", return_value=one_sec_later):
            rc4, out4, _ = self._run_merge(act4)
        self.assertEqual(rc4, 0, out4)
        self.assertFalse(out4["merged"])
        self.assertEqual(out4["reason"], "缺必需的 CI 结果")

        # 5) Empty required_ci={} with another check running -> CI 运行中 (rc=3, zero writes even with grace=0)
        forge5 = FakeForge(self.root / ".fake-forge-emptyreq.json")
        home5 = self.root / "loop-home-emptyreq"
        (home5 / "roles" / "调度").mkdir(parents=True)
        (home5 / "preferences.yaml").write_text("patrol:\n  ci_pending_grace_seconds: 0\n", encoding="utf-8")
        self.store_path = self.root / ".fake-forge-emptyreq.json"
        self.home = home5
        self.sched_dir = home5 / "roles" / "调度"
        ref5, _, _, act5 = _seed_merge_ready_issue(
            forge5, home5, pr_kwargs={"required_ci": {}, "other_checks": {"fast-macos": "running"}}
        )
        comments_b5 = len(forge5.get_issue(ref5)["comments"])
        wl_b5 = (home5 / "write-log.jsonl").read_text(encoding="utf-8")
        rc5, out5, _ = self._run_merge(act5)
        self.assertEqual(rc5, 3, out5)
        self.assertEqual(out5["reason"], CI_PENDING_REASON)
        forge5.reload()
        self.assertEqual(len(forge5.get_issue(ref5)["comments"]), comments_b5)
        self.assertEqual((home5 / "write-log.jsonl").read_text(encoding="utf-8"), wl_b5)

        # 6) Pending duplicate delivery on platform + CI wait / grace wait -> rc=3 with ZERO write-log & platform delta
        from xxn_lite_loop.reconcile import reconcile_issue
        from xxn_lite_loop.write_log import comment_semantic_hash

        for mode, pr_kw, now_ts in (
            ("blocked_conflict", {"conflict": True}, None),
            ("ci_running", {"required_ci": {"fast": "pending"}}, datetime(2026, 1, 1, 0, 10, 0, tzinfo=timezone.utc)),
            ("grace_wait", {"required_ci": {"fast": None}}, datetime(2026, 1, 1, 0, 6, 0, tzinfo=timezone.utc)),
        ):
            with self.subTest(dup_wait_mode=mode):
                fd = FakeForge(self.root / f".fake-forge-dup-{mode}.json")
                hd = self.root / f"home-dup-{mode}"
                (hd / "roles" / "调度").mkdir(parents=True)
                self.store_path = self.root / f".fake-forge-dup-{mode}.json"
                self.home = hd
                self.sched_dir = hd / "roles" / "调度"
                refd, _, _, actd = _seed_merge_ready_issue(fd, hd, pr_kwargs=pr_kw)
                # Enrich the review write-log entry with semantic_hash + pre_write_max_comment_id + brief_key,
                # then append a provable duplicate delivery comment for review:3.1#1-r1
                raw_comments = fd.data["repos"]["o/r"]["issues"]["1"]["comments"]
                wl_path = hd / "write-log.jsonl"
                wl_lines = [json.loads(ln) for ln in wl_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                review_entry = next(e for e in wl_lines if e.get("kind") == "review")
                review_cid = int(review_entry["comment_id"])
                primary_c = next(c for c in raw_comments if int(c["id"]) == review_cid)
                review_entry["semantic_hash"] = comment_semantic_hash(primary_c)
                review_entry["pre_write_max_comment_id"] = review_cid - 1
                review_entry["brief_key"] = f"{refd}:brief:3.1#1"
                wl_path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in wl_lines) + "\n", encoding="utf-8")
                dup_src = dict(primary_c)
                dup_src["id"] = max(int(c["id"]) for c in raw_comments) + 1
                raw_comments.append(dup_src)
                fd.save()
                # Confirm reconcile_issue actually sees pending_duplicates before running merge
                rec_rep = reconcile_issue(fd.get_issue(refd), "alice", write_log=JsonlWriteLogStore(wl_path), forge=fd)
                self.assertTrue(rec_rep.ok)
                self.assertTrue(rec_rep.pending_duplicates)
                wl_before_d = wl_path.read_text(encoding="utf-8")
                comments_before_d = len(fd.get_issue(refd)["comments"])
                if mode == "blocked_conflict":
                    from xxn_lite_loop.schema import ValidationError

                    (hd / "redact.yaml").write_text("v: 1\nterms: ['o/r#31']", encoding="utf-8")
                    with self.assertRaisesRegex(ValidationError, "外发敏感词"):
                        self._run_merge(actd)
                else:
                    with mock.patch("xxn_lite_loop.commands_merge._now_utc", return_value=now_ts):
                        rcd, outd, _ = self._run_merge(actd)
                    self.assertEqual(rcd, 3, outd)
                    self.assertEqual(outd["status"], "等待CI")
                fd.reload()
                self.assertEqual(len(fd.get_issue(refd)["comments"]), comments_before_d)
                self.assertEqual(wl_path.read_text(encoding="utf-8"), wl_before_d)


if __name__ == "__main__":
    unittest.main()
