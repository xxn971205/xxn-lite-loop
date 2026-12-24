"""TE-3 / TE-4 / TE-7 end-to-end control-plane read acceleration, bounded concurrency, and retry tests."""

from __future__ import annotations

import argparse
import io
import json
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
TESTS_DIR = Path(__file__).resolve().parent
for p in (str(SRC_DIR), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from test_forge_github import MockGitHubServer  # noqa: E402
from test_forge_gitlab import _OfflineGitLabServer  # noqa: E402
from test_pr_hydration_receipt_ruling import add_logged_comment  # noqa: E402
from xxn_lite_loop.action_recheck import (  # noqa: E402
    _recheck_action,
    collect_eval_inputs_with_faults,
    hydrate_and_fold_issue,
)
from xxn_lite_loop.commands_claim import cmd_claim  # noqa: E402
from xxn_lite_loop.commands_merge import cmd_merge  # noqa: E402
from xxn_lite_loop.commands_partner import cmd_record  # noqa: E402
from xxn_lite_loop.commands_query import cmd_next, cmd_status, cmd_sync  # noqa: E402
from xxn_lite_loop.engine import default_baseline_branch, default_work_branch, loop_next, loop_status  # noqa: E402
from xxn_lite_loop.forge import ForgeNetworkError  # noqa: E402
from xxn_lite_loop.forge_github import GitHubForge  # noqa: E402
from xxn_lite_loop.forge_gitlab import GitLabForge  # noqa: E402
from xxn_lite_loop.pr_hydration import (  # noqa: E402
    MergePendingStore,
    MergeWitnessStore,
    hydrate_issue_prs,
)
from xxn_lite_loop.reconcile import cmd_reconcile  # noqa: E402
from xxn_lite_loop.schema import ValidationError, pr_token  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402

_CORE_MERGED_FIELDS = (
    "pr",
    "repo",
    "head",
    "base_branch",
    "merged_at",
    "after_comment_id",
    "landed_sha",
    "baseline_tip_sha",
)


def _http_503_proc(cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
    payload = b'HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\n\r\n{"message":"transient 503"}'
    return subprocess.CompletedProcess(cmd, 1, payload, b"HTTP 503")


def _stamp_comment_ts(server: Any, repo: str, issue_num: int, cid: int, created_at: str) -> None:
    if server is None:
        return
    if hasattr(server, "comments"):
        for c in server.comments.get((repo, issue_num), []):
            if c.get("id") == cid:
                c["created_at"] = created_at
    if hasattr(server, "notes"):
        for n in server.notes.get((repo, issue_num), []):
            if n.get("id") == cid:
                n["created_at"] = created_at


def _seed_multistage_issue(
    forge: Any,
    wl: JsonlWriteLogStore,
    *,
    server: Any | None = None,
    repo: str = "o/r",
    title: str = "PerfDemo",
    sep: str = "#",
    stages: list[dict[str, Any]] | None = None,
    merged_units: list[tuple[str, int, str, str, str]] | None = None,
    open_units: list[tuple[str, int, str]] | None = None,
) -> tuple[str, str, dict[str, int], dict[str, str]]:
    """Seed an issue with intake/plan/run + merged delivery units + open delivery units.

    `merged_units`: list of `(unit_id, pr_num, head_sha, landed_sha, merged_at)`.
    `open_units`: list of `(unit_id, pr_num, head_sha)`.
    Returns `(issue_ref, baseline_branch, confirm_cids_by_ua, branches_by_ua)`.
    """
    iss = forge.create_issue(repo, title, "## 需求说明\nDemo\n", "alice", labels=["loop"])
    issue_ref = str(iss["ref"])
    issue_num = int(iss["number"])
    expected_base = default_baseline_branch(iss)
    plan_stages = stages or [
        {"id": "3.1", "name": "交付1", "kind": "交付"},
        {"id": "3.2", "name": "交付2", "kind": "交付"},
        {"id": "3.3", "name": "交付3", "kind": "交付"},
    ]

    def _logged(rec: dict[str, Any], body: str, ts: str) -> dict[str, Any]:
        c = add_logged_comment(forge, wl, issue_ref, "alice", rec, body, created_at=ts, title=title)
        _stamp_comment_ts(server, repo, issue_num, int(c["id"]), ts)
        return c

    _logged(
        {
            "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
            "owner": "alice", "source": "用户", "repos": [repo],
            "brought": {"需求说明": "Demo", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
        },
        "需求登记", "2026-12-06T10:00:00Z",
    )
    _logged(
        {
            "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
            "version": 1, "tier": "定型", "stages": plan_stages,
            "confirm": {"需求设计": "关", "测试期望": "关", "合并进基线": "关", "合并主分支": "关"},
            "gates": {}, "review_limit": 2, "retro": False,
        },
        "路线 v1", "2026-12-06T10:01:00Z",
    )
    _logged(
        {"kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on"},
        "开工", "2026-12-06T10:02:00Z",
    )

    confirm_cids: dict[str, int] = {}
    branches: dict[str, str] = {}
    minute = 10

    for uid, pr_num, head_sha, _landed_sha, _merged_at in (merged_units or []):
        ua_key = f"{uid}#1"
        pr_id = f"{repo}{sep}{pr_num}"
        branch = default_work_branch(iss, uid, 1)
        assert branch is not None
        branches[ua_key] = branch
        _logged(
            {
                "kind": "brief", "key": f"brief:{ua_key}", "by": "调度", "stage": uid, "attempt": 1,
                "refs": [], "title": f"{title}·{uid}", "session": "阶段", "done_when": ["C1"], "branch": branch,
            },
            f"简报 {uid}", f"2026-12-06T10:{minute:02d}:00Z",
        )
        _logged(
            {
                "kind": "receipt", "key": f"receipt:{ua_key}", "by": "阶段", "stage": uid, "attempt": 1,
                "refs": [f"brief:{ua_key}"], "status": "完成",
                "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                "reviews": [{"round": 1, "pass": True, "blocking": 0, "summary": "ok"}],
                "delivery_pr": {"pr": pr_id, "head": head_sha},
            },
            f"回执 {uid}", f"2026-12-06T10:{minute + 1:02d}:00Z",
        )
        ptok = pr_token(pr_id)
        conf_c = _logged(
            {
                "kind": "confirm", "key": f"confirm:自动:合并进基线:{ua_key}:{ptok}:{head_sha[:8]}",
                "by": "偏好", "stage": uid, "attempt": 1, "refs": [f"receipt:{ua_key}"],
                "decision": "同意", "pr": pr_id, "head": head_sha,
            },
            f"确认 {uid}", f"2026-12-06T10:{minute + 2:02d}:00Z",
        )
        confirm_cids[ua_key] = int(conf_c["id"])
        minute += 5

    for uid, _pr_num, _head_sha in (open_units or []):
        ua_key = f"{uid}#1"
        branch = default_work_branch(iss, uid, 1)
        if branch is not None:
            branches[ua_key] = branch
        brief_rec: dict[str, Any] = {
            "kind": "brief", "key": f"brief:{ua_key}", "by": "调度", "stage": uid, "attempt": 1,
            "refs": [], "title": f"{title}·{uid}", "session": "阶段", "done_when": ["C1"],
        }
        if branch is not None:
            brief_rec["branch"] = branch
        _logged(brief_rec, f"简报 {uid}", f"2026-12-06T10:{minute:02d}:00Z")
        minute += 5

    return issue_ref, expected_base, confirm_cids, branches


class TestReadonlySkipMergedPrsContract(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / ".xxn-loop"
        for role in ("搭档", "调度", "巡检"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.wl = JsonlWriteLogStore(self.home / "write-log.jsonl")
        self.config: dict[str, Any] = {"owner": "alice", "repos": ["o/r"]}
        self._env_patch = mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)})
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self.tmp.cleanup()

    def _capture_cmd(self, fn: Any, args: argparse.Namespace, forge: Any, *, cwd: Path | None = None) -> tuple[int, str]:
        buf = io.StringIO()
        prev_cwd = os.getcwd()
        try:
            if cwd is not None:
                os.chdir(cwd)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}), redirect_stdout(buf):
                rc = fn(args, forge, self.config, write_log=self.wl)
        finally:
            os.chdir(prev_cwd)
        return rc, buf.getvalue()

    def test_te3_status_and_next_skip_merged_prs_via_witness_and_match_live_byte_for_byte_github_and_gitlab(
        self,
    ) -> None:
        """TE-3: Both GitHub & GitLab skip `get_pr` for witness-backed merged history in `cmd_status`
        (`--json` & default) and `cmd_next`, still fetch in-progress unit, and match live output byte-for-byte."""
        for platform in ("github", "gitlab"):
            with self.subTest(platform=platform):
                sub_home = self.root / f"home-{platform}"
                for role in ("搭档", "调度", "巡检"):
                    (sub_home / "roles" / role).mkdir(parents=True, exist_ok=True)
                self.home = sub_home
                self.wl = JsonlWriteLogStore(sub_home / "write-log.jsonl")

                if platform == "github":
                    server: Any = MockGitHubServer(active_login="alice")
                    forge: Any = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=lambda _: None)
                    sep = "#"
                else:
                    server = _OfflineGitLabServer(auth_user="alice")
                    forge = GitLabForge(
                        host="gitlab.example.com", scheme="https", owner="alice",
                        runner=server.runner, base_env={}, retry_sleep=lambda _: None,
                    )
                    sep = "!"

                h1, l1, t1 = "1" * 40, "a" * 40, "2026-12-06T10:13:05Z"
                h2, l2, t2 = "2" * 40, "b" * 40, "2026-12-06T10:18:05Z"
                h3 = "3" * 40
                issue_ref, base_b, conf_cids, branches = _seed_multistage_issue(
                    forge, self.wl, server=server, sep=sep,
                    merged_units=[("3.1", 31, h1, l1, t1), ("3.2", 32, h2, l2, t2)],
                    open_units=[("3.3", 33, h3)],
                )

                for num, ua, hd, ld, m_at, st in (
                    (31, "3.1#1", h1, l1, t1, "merged"),
                    (32, "3.2#1", h2, l2, t2, "merged"),
                    (33, "3.3#1", h3, "", None, "open"),
                ):
                    extra_body = f"Loop: {issue_ref}\nDynamic platform notes for PR {num} (extra text)"
                    if platform == "github":
                        server.seed_pr(
                            "o/r", number=num, head=hd, head_branch=branches[ua], base_branch=base_b,
                            state=st, body=extra_body, required_ci={"build": "success"},
                        )
                        if st == "merged":
                            server.prs["o/r"][num]["merged_at"] = m_at
                            server.prs["o/r"][num]["merge_commit_sha"] = ld
                            server.prs["o/r"][num]["html_url"] = f"https://github.com/o/r/pull/{num}"
                    else:
                        server.seed_mr(
                            "o/r", number=num, head=hd, head_branch=branches[ua], base_branch=base_b,
                            state=st,
                        )
                        server.mrs["o/r"][num]["description"] = extra_body
                        if st == "merged":
                            server.mrs["o/r"][num]["merged_at"] = m_at
                            server.mrs["o/r"][num]["merge_commit_sha"] = ld
                            server.mrs["o/r"][num]["web_url"] = f"https://gitlab.example.com/o/r/-/merge_requests/{num}"

                w_store = MergeWitnessStore(fallback_dir=sub_home)
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(sub_home)}):
                    w_store.save(
                        issue_ref, "3.1#1", repo="o/r", pr_id=f"o/r{sep}31", head=h1, base_branch=base_b,
                        confirm_cid=conf_cids["3.1#1"], merged_at=t1, landed_sha=l1, baseline_tip_sha=l1,
                    )
                    w_store.save(
                        issue_ref, "3.2#1", repo="o/r", pr_id=f"o/r{sep}32", head=h2, base_branch=base_b,
                        confirm_cid=conf_cids["3.2#1"], merged_at=t2, landed_sha=l2, baseline_tip_sha=l2,
                    )

                pr_path_token = "/pulls" if platform == "github" else "/merge_requests"

                # 1. Baseline live hydration (readonly_skip_merged_prs=False)
                raw = forge.get_issue(issue_ref)
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(sub_home)}):
                    live_hyd = hydrate_issue_prs(forge, raw, "alice", write_log=self.wl, readonly_skip_merged_prs=False)
                    fast_hyd = hydrate_issue_prs(forge, raw, "alice", write_log=self.wl, readonly_skip_merged_prs=True)
                for ua in ("3.1#1", "3.2#1"):
                    self.assertEqual(
                        {k: fast_hyd["merged_prs"][ua][k] for k in _CORE_MERGED_FIELDS},
                        {k: live_hyd["merged_prs"][ua][k] for k in _CORE_MERGED_FIELDS},
                    )

                # Live reference outputs computed with readonly_skip_merged_prs=False
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(sub_home)}):
                    live_issues, live_inflight, live_host, live_inc = collect_eval_inputs_with_faults(
                        forge, self.config, issue_ref=issue_ref, allow_ended_explicit=True,
                        write_log=self.wl, ignore_corrupt_log=True, readonly_skip_merged_prs=False,
                    )
                    expected_status_json = json.dumps(
                        loop_status(
                            live_issues, self.config, issue_filter=issue_ref, host_sessions=live_host,
                            inflight_by_issue=live_inflight, include_ended=False, incomplete_repos=live_inc,
                        ),
                        ensure_ascii=False, indent=2,
                    ) + "\n"
                    expected_next_json = json.dumps(
                        loop_next(
                            live_issues, self.config, issue_filter=issue_ref, host_sessions=live_host,
                            inflight_by_issue=live_inflight, incomplete_repos=live_inc,
                        ),
                        ensure_ascii=False, indent=2,
                    ) + "\n"

                # 2. cmd_status --json: 0 PR GETs for 31 & 32, live GET for 33, byte-for-byte identical JSON
                server.calls.clear()
                rc_sj, out_sj = self._capture_cmd(
                    cmd_status, argparse.Namespace(issue=issue_ref, json=True, include_ended=False), forge
                )
                self.assertEqual(rc_sj, 0)
                self.assertEqual(out_sj, expected_status_json)
                sj_pr_eps = [str(c.get("endpoint", "")) for c in server.calls if pr_path_token in str(c.get("endpoint", ""))]
                self.assertFalse(any(ep.split("?", 1)[0].endswith("/31") or ep.split("?", 1)[0].endswith("/32") for ep in sj_pr_eps), sj_pr_eps)
                self.assertTrue(any(ep.split("?", 1)[0].endswith("/33") for ep in sj_pr_eps), sj_pr_eps)

                # 3. cmd_status (default non-json): 0 PR GETs for 31 & 32, live GET for 33, byte-for-byte identical
                server.calls.clear()
                rc_sd, out_sd = self._capture_cmd(
                    cmd_status, argparse.Namespace(issue=issue_ref, json=False, include_ended=False), forge
                )
                self.assertEqual(rc_sd, 0)
                sd_pr_eps = [str(c.get("endpoint", "")) for c in server.calls if pr_path_token in str(c.get("endpoint", ""))]
                self.assertFalse(any(ep.split("?", 1)[0].endswith("/31") or ep.split("?", 1)[0].endswith("/32") for ep in sd_pr_eps), sd_pr_eps)
                self.assertTrue(any(ep.split("?", 1)[0].endswith("/33") for ep in sd_pr_eps), sd_pr_eps)
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(sub_home)}):
                    _, live_folded = hydrate_and_fold_issue(
                        forge, raw, "alice", write_log=self.wl, ignore_corrupt_log=True, readonly_skip_merged_prs=False
                    )
                self.assertEqual(json.loads(out_sd)[0]["current_stage"], "3.3")
                self.assertEqual(json.loads(out_sd)[0]["lifecycle"], "在跑")
                self.assertEqual(live_folded.ref, issue_ref)

                # 4. cmd_next: 0 PR GETs for 31 & 32, live GET for 33, byte-for-byte identical JSON
                server.calls.clear()
                rc_nx, out_nx = self._capture_cmd(cmd_next, argparse.Namespace(issue=issue_ref), forge)
                self.assertEqual(rc_nx, 0)
                self.assertEqual(out_nx, expected_next_json)
                nx_pr_eps = [str(c.get("endpoint", "")) for c in server.calls if pr_path_token in str(c.get("endpoint", ""))]
                self.assertFalse(any(ep.split("?", 1)[0].endswith("/31") or ep.split("?", 1)[0].endswith("/32") for ep in nx_pr_eps), nx_pr_eps)
                self.assertTrue(any(ep.split("?", 1)[0].endswith("/33") for ep in nx_pr_eps), nx_pr_eps)

    def test_te3_prefilled_merged_prs_and_fallback_matrix(self) -> None:
        """TE-3: Pre-filled `merged_prs` without local witness skips `get_pr`; cold machine, pending record,
        confirm head drift, and same-second conflict all fall back cleanly to live `get_pr`."""
        server = MockGitHubServer(active_login="alice")
        forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=lambda _: None)
        h1, l1, t1 = "1" * 40, "a" * 40, "2026-12-06T10:13:05Z"
        issue_ref, base_b, conf_cids, branches = _seed_multistage_issue(
            forge, self.wl, server=server,
            stages=[{"id": "3.1", "name": "交付1", "kind": "交付"}, {"id": "3.2", "name": "交付2", "kind": "交付"}],
            merged_units=[("3.1", 31, h1, l1, t1)],
        )
        server.seed_pr(
            "o/r", number=31, head=h1, head_branch=branches["3.1#1"], base_branch=base_b,
            state="merged", body=f"Loop: {issue_ref}\nDynamic text", required_ci={"build": "success"},
        )
        server.prs["o/r"][31]["merged_at"] = t1
        server.prs["o/r"][31]["merge_commit_sha"] = l1

        raw = forge.get_issue(issue_ref)
        p_store = MergePendingStore(fallback_dir=self.home)
        w_store = MergeWitnessStore(fallback_dir=self.home)

        # 1. Cold machine (no witness, no prefilled) -> must call live get_pr
        server.calls.clear()
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            cold_hyd = hydrate_issue_prs(
                forge, raw, "alice", write_log=self.wl, pending_store=p_store, witness_store=w_store,
                readonly_skip_merged_prs=True,
            )
        self.assertEqual(len([c for c in server.calls if str(c.get("endpoint", "")).endswith("/pulls/31")]), 1)

        # 2. Pre-filled merged_prs (no local witness) -> 0 get_pr, byte-for-byte core evidence parity
        raw_pref = dict(raw)
        raw_pref["merged_prs"] = {
            "3.1#1": {
                "pr": "o/r#31", "repo": "o/r", "head": h1, "base_branch": base_b,
                "merged_at": t1, "landed_sha": l1, "baseline_tip_sha": l1,
            }
        }
        server.calls.clear()
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            pref_hyd = hydrate_issue_prs(
                forge, raw_pref, "alice", write_log=self.wl, pending_store=p_store, witness_store=w_store,
                readonly_skip_merged_prs=True,
            )
        self.assertEqual([c for c in server.calls if "/pulls" in str(c.get("endpoint", ""))], [])
        self.assertEqual(
            {k: pref_hyd["merged_prs"]["3.1#1"][k] for k in _CORE_MERGED_FIELDS},
            {k: cold_hyd["merged_prs"]["3.1#1"][k] for k in _CORE_MERGED_FIELDS},
        )

        # 3. Local MergePendingStore residual -> must fall back to live get_pr
        w_store.save(
            issue_ref, "3.1#1", repo="o/r", pr_id="o/r#31", head=h1, base_branch=base_b,
            confirm_cid=conf_cids["3.1#1"], merged_at=t1, landed_sha=l1, baseline_tip_sha=l1,
        )
        p_store.save(
            issue_ref, "3.1#1", unit="3.1", attempt=1, repo="o/r", pr_id="o/r#31",
            expected_head=h1, expected_base_branch=base_b, status="prepared",
        )
        server.calls.clear()
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            hydrate_issue_prs(
                forge, raw, "alice", write_log=self.wl, pending_store=p_store, witness_store=w_store,
                readonly_skip_merged_prs=True,
            )
        self.assertEqual(len([c for c in server.calls if str(c.get("endpoint", "")).endswith("/pulls/31")]), 1)
        p_store.clear(issue_ref, "3.1#1")

        # 4. Confirm head drift (new confirm with different head) -> witness mismatches, falls back to get_pr
        h1_new = "9" * 40
        c_drift = add_logged_comment(
            forge, self.wl, issue_ref, "alice",
            {
                "kind": "confirm", "key": f"confirm:自动:合并进基线:3.1#1:{pr_token('o/r#31')}:{h1_new[:8]}",
                "by": "偏好", "stage": "3.1", "attempt": 1, "refs": ["receipt:3.1#1"],
                "decision": "同意", "pr": "o/r#31", "head": h1_new,
            },
            "确认头漂移", created_at="2026-12-06T10:14:00Z", title="PerfDemo",
        )
        _stamp_comment_ts(server, "o/r", 1, int(c_drift["id"]), "2026-12-06T10:14:00Z")
        raw_drift = forge.get_issue(issue_ref)
        server.calls.clear()
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            drift_hyd = hydrate_issue_prs(
                forge, raw_drift, "alice", write_log=self.wl, pending_store=p_store, witness_store=w_store,
                readonly_skip_merged_prs=True,
            )
        self.assertEqual(len([c for c in server.calls if str(c.get("endpoint", "")).endswith("/pulls/31")]), 1)
        self.assertTrue(drift_hyd["prs"]["3.1#1"].get("merge_order_unknown"))

    def test_resume_after_external_pr_merge(self) -> None:
        server = MockGitHubServer(active_login="alice")
        forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=lambda _: None)
        head, landed, merged_at = "1" * 40, "a" * 40, "2026-12-06T10:13:05Z"
        ref, base, _, branches = _seed_multistage_issue(
            forge, self.wl, server=server, merged_units=[("3.1", 31, head, landed, merged_at)],
            open_units=[("3.2", 32, "2" * 40)],
        )
        server.seed_pr("o/r", number=31, head=head, head_branch=branches["3.1#1"], base_branch=base,
                       state="merged", body=f"Loop: {ref}", required_ci={"build": "success"})
        server.prs["o/r"][31].update(merged_at=merged_at, merge_commit_sha=landed)
        path = self.root / "run.json"
        args = argparse.Namespace(kind="run", issue=ref, file=str(path), json=True, action=None,
                                  body=None, key=None, stage=None, attempt=None, refs=None)
        for state in ("off", "on"):
            path.write_text(json.dumps({"state": state}), encoding="utf-8")
            rc, out = self._capture_cmd(cmd_record, args, forge, cwd=self.home / "roles" / "搭档")
            self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(out).get("resumable_briefs"), [f"{ref}:brief:3.2#1"])

    def test_te3_write_recheck_claim_merge_reconcile_sync_force_live_get_pr(self) -> None:
        """TE-3: `_recheck_action`, `cmd_claim`, `cmd_merge`, `cmd_reconcile`, and `cmd_sync` MUST keep
        `readonly_skip_merged_prs=False` and always perform live `get_pr` even with valid local witness."""
        server = MockGitHubServer(active_login="alice")
        forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=lambda _: None)
        h1, l1, t1 = "1" * 40, "a" * 40, "2026-12-06T10:13:05Z"
        h2 = "2" * 40
        issue_ref, base_b, conf_cids, branches = _seed_multistage_issue(
            forge, self.wl, server=server,
            stages=[{"id": "3.1", "name": "交付1", "kind": "交付"}, {"id": "4", "name": "测试", "kind": "测试"}],
            merged_units=[("3.1", 31, h1, l1, t1)],
            open_units=[("4", 0, "")],
        )
        server.seed_pr(
            "o/r", number=31, head=h1, head_branch=branches["3.1#1"], base_branch=base_b,
            state="merged", body=f"Loop: {issue_ref}", required_ci={"build": "success"},
        )
        server.prs["o/r"][31]["merged_at"] = t1
        server.prs["o/r"][31]["merge_commit_sha"] = l1
        w_store = MergeWitnessStore(fallback_dir=self.home)
        w_store.save(
            issue_ref, "3.1#1", repo="o/r", pr_id="o/r#31", head=h1, base_branch=base_b,
            confirm_cid=conf_cids["3.1#1"], merged_at=t1, landed_sha=l1, baseline_tip_sha=l1,
        )

        # Sanity check: cmd_status skips PR 31
        server.calls.clear()
        self._capture_cmd(cmd_status, argparse.Namespace(issue=issue_ref, json=True, include_ended=False), forge)
        self.assertEqual([c for c in server.calls if str(c.get("endpoint", "")).endswith("/pulls/31")], [])

        # 1. _recheck_action forces live get_pr on PR 31
        server.calls.clear()
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            _recheck_action(forge, self.config, f"merge:{issue_ref}:3.1#1", write_log=self.wl)
        self.assertGreaterEqual(len([c for c in server.calls if str(c.get("endpoint", "")).endswith("/pulls/31")]), 1)

        # 2. cmd_claim forces live get_pr on PR 31
        wd_4 = self.home / "work" / "o+r-1" / "4#1" / "o+r"
        wd_4.mkdir(parents=True, exist_ok=True)
        server.calls.clear()
        rc_cl, _ = self._capture_cmd(
            cmd_claim, argparse.Namespace(brief=f"{issue_ref}:brief:4#1", parent_claim=None), forge, cwd=wd_4
        )
        self.assertEqual(rc_cl, 0)
        self.assertGreaterEqual(len([c for c in server.calls if str(c.get("endpoint", "")).endswith("/pulls/31")]), 1)

        # 3. cmd_merge forces live get_pr on PR 31
        server.calls.clear()
        rc_mg, _ = self._capture_cmd(
            cmd_merge,
            argparse.Namespace(
                action=f"merge:{issue_ref}:3.1#1", issue=None, unit=None, pr=None, head=None,
                repo=None, mainline=False, method=None, allow_auto_merge=False, allow_merge_queue=False,
            ),
            forge,
            cwd=self.home / "roles" / "调度",
        )
        self.assertEqual(rc_mg, 0)
        self.assertGreaterEqual(len([c for c in server.calls if str(c.get("endpoint", "")).endswith("/pulls/31")]), 1)

        # 4. cmd_reconcile forces live get_pr on PR 31
        server.calls.clear()
        rc_rc, out_rc = self._capture_cmd(
            cmd_reconcile, argparse.Namespace(issue=issue_ref, json=True), forge, cwd=self.home / "roles" / "巡检"
        )
        self.assertIn(rc_rc, (0, 1))
        self.assertIn(issue_ref, out_rc)
        self.assertGreaterEqual(len([c for c in server.calls if str(c.get("endpoint", "")).endswith("/pulls/31")]), 1)

        # 5. cmd_sync forces live get_pr on PR 31
        server.calls.clear()
        rc_sy, _ = self._capture_cmd(
            cmd_sync,
            argparse.Namespace(issue=issue_ref, cleanup_obsolete_prs=False, adopt_log=False),
            forge,
            cwd=self.home / "roles" / "调度",
        )
        self.assertEqual(rc_sy, 0)
        self.assertGreaterEqual(len([c for c in server.calls if str(c.get("endpoint", "")).endswith("/pulls/31")]), 1)


class _DelayedControlPlaneForge:
    """Thread-safe non-self-hydrated test double measuring active concurrency peak and end-to-end speedup."""

    def __init__(
        self,
        *,
        issues_by_repo: dict[str, list[dict[str, Any]]],
        prs_by_key: dict[tuple[str, str], dict[str, Any]],
        mainline_by_repo: dict[str, dict[str, Any]] | None = None,
        delay_seconds: float = 0.05,
        self_hydrated_prs: bool = False,
        out_of_order_delays: dict[str, float] | None = None,
        pr_errors: dict[str, Exception] | None = None,
        mainline_errors: dict[str, Exception] | None = None,
        list_repo_errors: dict[str, Exception] | None = None,
        barrier_count: int = 0,
    ) -> None:
        self.self_hydrated_prs = self_hydrated_prs
        self._get_pr_checks_ambiguity = True
        self.read_only = False
        self.issues_by_repo = issues_by_repo
        self.issues_by_ref = {
            str(iss["ref"]): iss for repo_list in issues_by_repo.values() for iss in repo_list
        }
        self.prs_by_key = prs_by_key
        self.mainline_by_repo = mainline_by_repo or {}
        self.delay_seconds = delay_seconds
        self.out_of_order_delays = out_of_order_delays or {}
        self.pr_errors = pr_errors or {}
        self.mainline_errors = mainline_errors or {}
        self.list_repo_errors = list_repo_errors or {}
        self._lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.get_pr_calls = 0
        self.mainline_calls = 0
        self.list_calls = 0
        self.pr_thread_ids_by_issue: dict[str, set[int]] = {}
        self._barrier = threading.Barrier(barrier_count, timeout=3.0) if barrier_count >= 2 else None
        self._barrier_entered = 0

    def reset_metrics(self, *, barrier_count: int = 0) -> None:
        with self._lock:
            self.active = 0
            self.peak = 0
            self.get_pr_calls = 0
            self.mainline_calls = 0
            self.list_calls = 0
            self.pr_thread_ids_by_issue.clear()
            self._barrier = threading.Barrier(barrier_count, timeout=3.0) if barrier_count >= 2 else None
            self._barrier_entered = 0

    def _enter_work(self, key: str, *, use_barrier: bool = True) -> None:
        should_wait = False
        with self._lock:
            self.active += 1
            if self.active > self.peak:
                self.peak = self.active
            if use_barrier and self._barrier is not None and self._barrier_entered < self._barrier.parties:
                self._barrier_entered += 1
                should_wait = True
        if should_wait and self._barrier is not None:
            self._barrier.wait()
        delay = self.out_of_order_delays.get(key, self.delay_seconds)
        if delay > 0:
            time.sleep(delay)

    def _exit_work(self) -> None:
        with self._lock:
            self.active -= 1

    def get_issue(self, issue_ref: str) -> dict[str, Any]:
        return dict(self.issues_by_ref[issue_ref])

    def list_loop_issues(
        self, repos: list[str], owner: str, *, include_ended: bool = False, include_comments: bool = True
    ) -> list[dict[str, Any]]:
        del owner, include_ended, include_comments
        with self._lock:
            self.list_calls += 1
        out: list[dict[str, Any]] = []
        for repo in repos:
            if repo in self.list_repo_errors:
                raise self.list_repo_errors[repo]
            if len(repos) == 1 and self.delay_seconds > 0:
                self._enter_work(f"list:{repo}", use_barrier=False)
                self._exit_work()
            for iss in self.issues_by_repo.get(repo, []):
                out.append(dict(iss))
        return out

    def get_pr(
        self, issue_ref: str, ua_key: str, *, repo: str | None = None, branch: str | None = None,
        base_branch: str | None = None, pr_id: str | None = None,
    ) -> dict[str, Any] | None:
        del repo, branch, base_branch, pr_id
        tid = threading.get_ident()
        with self._lock:
            self.get_pr_calls += 1
            self.pr_thread_ids_by_issue.setdefault(issue_ref, set()).add(tid)
        self._enter_work(f"{issue_ref}:{ua_key}")
        try:
            err_key = f"{issue_ref}:{ua_key}"
            if err_key in self.pr_errors:
                raise self.pr_errors[err_key]
            if ua_key in self.pr_errors:
                raise self.pr_errors[ua_key]
            pr = self.prs_by_key.get((issue_ref, ua_key))
            return dict(pr) if pr is not None else None
        finally:
            self._exit_work()

    def inspect_mainline_landing(
        self, repo: str, baseline_branch: str, *, anchor_sha: str | None = None,
        required_stage_commits: Any = (), latest_stage_merged_at: str | None = None,
        expected_baseline_tip: str | None = None, target_branch: str | None = None,
    ) -> dict[str, Any]:
        expected_target = self.mainline_by_repo.get(repo, {}).get("default_branch")
        if target_branch is not None and target_branch != expected_target:
            raise AssertionError(f"unexpected mainline target {repo}:{target_branch}")
        del baseline_branch, anchor_sha, required_stage_commits, latest_stage_merged_at, expected_baseline_tip
        with self._lock:
            self.mainline_calls += 1
        self._enter_work(f"ml:{repo}")
        try:
            if repo in self.mainline_errors:
                raise self.mainline_errors[repo]
            return dict(self.mainline_by_repo[repo])
        finally:
            self._exit_work()


def _make_raw_issue(
    repo: str,
    number: int,
    *,
    unit_specs: list[tuple[str, str]],
    merged_stage_map: dict[str, dict[str, Any]] | None = None,
    mainline_merge: bool = False,
) -> dict[str, Any]:
    """Build a raw unhydrated issue dict with intake, plan, run, and briefs for `unit_specs`."""
    issue_ref = f"{repo}#{number}"
    base_b = f"loop/{repo.replace('/', '+')}-{number}"
    comments: list[dict[str, Any]] = []
    cid = 1

    def _add(rec: dict[str, Any], ts: str) -> None:
        nonlocal cid
        rec_full = {"v": 1, "at": ts, **rec}
        comments.append(
            {
                "id": cid,
                "author": "alice",
                "created_at": ts,
                "body": f"说明\n\n<!-- loop:v1\n{json.dumps(rec_full, ensure_ascii=False)}\n-->",
                "url": f"https://example.test/{repo}/issues/{number}#comment-{cid}",
            }
        )
        cid += 1

    stages = [{"id": uid, "name": f"交付 {uid}", "kind": "交付", "repo": urepo} for uid, urepo in unit_specs]
    repos = list(dict.fromkeys([repo] + [urepo for _, urepo in unit_specs]))
    _add(
        {
            "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
            "owner": "alice", "source": "用户", "repos": repos,
            "brought": {"需求说明": "Perf", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
        },
        "2026-12-06T10:00:00Z",
    )
    _add(
        {
            "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
            "version": 1, "tier": "定型", "stages": stages, "mainline_merge": mainline_merge,
            "confirm": {"需求设计": "关", "测试期望": "关", "合并进基线": "关", "合并主分支": "关"},
            "gates": {}, "review_limit": 2, "retro": False,
        },
        "2026-12-06T10:01:00Z",
    )
    _add(
        {"kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on"},
        "2026-12-06T10:02:00Z",
    )
    for idx, (uid, urepo) in enumerate(unit_specs):
        branch = f"loopwork/{repo.replace('/', '+')}-{number}-{uid}-r1"
        _add(
            {
                "kind": "brief", "key": f"brief:{uid}#1", "by": "调度", "stage": uid, "attempt": 1,
                "refs": [], "title": f"Issue{number}·{uid}", "session": "阶段", "repo": urepo,
                "done_when": ["C1"], "branch": branch,
            },
            f"2026-12-06T10:{10 + idx:02d}:00Z",
        )
        if merged_stage_map and f"{uid}#1" in merged_stage_map:
            info = merged_stage_map[f"{uid}#1"]
            _add(
                {
                    "kind": "receipt", "key": f"receipt:{uid}#1", "by": "阶段", "stage": uid, "attempt": 1,
                    "refs": [f"brief:{uid}#1"], "status": "完成",
                    "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                    "reviews": [{"round": 1, "pass": True, "blocking": 0, "summary": "ok"}],
                    "delivery_pr": {"pr": info["pr"], "head": info["head"]},
                },
                f"2026-12-06T10:{20 + idx:02d}:00Z",
            )
            ptok = pr_token(str(info["pr"]))
            _add(
                {
                    "kind": "confirm",
                    "key": f"confirm:自动:合并进基线:{uid}#1:{ptok}:{str(info['head'])[:8]}",
                    "by": "偏好", "stage": uid, "attempt": 1, "refs": [f"receipt:{uid}#1"],
                    "decision": "同意", "pr": info["pr"], "head": info["head"],
                },
                f"2026-12-06T10:{30 + idx:02d}:00Z",
            )

    return {
        "repo": repo,
        "number": number,
        "ref": issue_ref,
        "title": f"PerfIssue-{number}",
        "state": "open",
        "labels": ["loop"],
        "assignees": ["alice"],
        "body": "## 需求说明\nPerf\n",
        "baseline_branch": base_b,
        "comments": comments,
        "prs": {},
        "merged_prs": {},
    }


class TestCrossLayerBoundedConcurrencyAndSpeedup(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / ".xxn-loop"
        self.home.mkdir(parents=True, exist_ok=True)
        self.wl = JsonlWriteLogStore(self.home / "write-log.jsonl")
        self._env_patch = mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)})
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self.tmp.cleanup()

    def _measure_bounded_speedup(
        self,
        forge: _DelayedControlPlaneForge,
        run_parallel: Any,
        run_serial: Any,
        *,
        expected_calls_attr: str,
        expected_calls: int,
        nominal_serial_seconds: float,
        min_parallel_seconds: float,
        rounds: int = 3,
        label: str,
        after_parallel: Any | None = None,
    ) -> tuple[Any, Any]:
        par_runs: list[float] = []
        ser_runs: list[float] = []
        par_peaks: list[int] = []
        par_out: Any = None
        ser_out: Any = None
        for _ in range(rounds):
            forge.reset_metrics(barrier_count=4)
            t0 = time.monotonic()
            par_out = run_parallel()
            par_runs.append(time.monotonic() - t0)
            self.assertGreaterEqual(forge.peak, 2, f"{label}: expected peak >= 2, got {forge.peak}")
            self.assertLessEqual(forge.peak, 4, f"{label}: expected peak <= 4, got {forge.peak}")
            self.assertEqual(getattr(forge, expected_calls_attr), expected_calls)
            par_peaks.append(forge.peak)
            if after_parallel is not None:
                after_parallel(par_out)

            forge.reset_metrics(barrier_count=0)
            t1 = time.monotonic()
            ser_out = run_serial()
            ser_runs.append(time.monotonic() - t1)
            self.assertEqual(forge.peak, 1, f"{label}: serial baseline must have peak == 1")
            self.assertEqual(getattr(forge, expected_calls_attr), expected_calls)
            self.assertEqual(par_out, ser_out)

        par_med = statistics.median(par_runs)
        ser_med = statistics.median(ser_runs)
        measured_speedup = ser_med / max(par_med, 1e-6)
        nominal_speedup = nominal_serial_seconds / max(par_med, 1e-6)
        diag = (
            f"{label}: measured={measured_speedup:.2f}x, nominal={nominal_speedup:.2f}x, "
            f"par_med={par_med:.4f}s (runs={[round(x, 4) for x in par_runs]}), "
            f"ser_med={ser_med:.4f}s (runs={[round(x, 4) for x in ser_runs]}), peaks={par_peaks}"
        )
        self.assertGreaterEqual(ser_med, nominal_serial_seconds * 0.9, f"serial under-ran fixed delay: {diag}")
        self.assertGreaterEqual(par_med, min_parallel_seconds * 0.9, f"parallel under-ran 4-worker floor: {diag}")
        self.assertGreaterEqual(measured_speedup, 2.0, f"expected >=2x speedup: {diag}")
        self.assertLessEqual(nominal_speedup, 4.5, f"unexpected speedup beyond 4-worker limit: {diag}")
        return par_out, ser_out

    def test_te4_single_issue_multi_pr_hydration_peak_order_error_and_speedup(self) -> None:
        """TE-4: Single-issue multi-PR hydration achieves 2 <= peak <= 4, 2x-4x speedup vs serial,
        exact sorted dict key order under out-of-order completion, and deterministic index-0 error replay."""
        units = [(f"3.{i}", "o/r") for i in range(1, 5)]
        raw_issue = _make_raw_issue("o/r", 1, unit_specs=units)
        issue_ref = raw_issue["ref"]
        base_b = raw_issue["baseline_branch"]
        prs_by_key = {
            (issue_ref, f"3.{i}#1"): {
                "pr": f"o/r#{10 + i}",
                "repo": "o/r",
                "head": f"{i}" * 40,
                "head_branch": f"loopwork/o+r-1-3.{i}-r1",
                "base_branch": base_b,
                "state": "open",
                "merged": False,
                "body": f"Loop: {issue_ref}",
            }
            for i in range(1, 5)
        }
        fixed_delay = 0.06
        forge = _DelayedControlPlaneForge(
            issues_by_repo={"o/r": [raw_issue]},
            prs_by_key=prs_by_key,
            delay_seconds=fixed_delay,
            barrier_count=4,
        )

        def _run_par() -> dict[str, Any]:
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                return hydrate_issue_prs(forge, raw_issue, "alice", write_log=self.wl)

        def _run_ser() -> dict[str, Any]:
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                with mock.patch(
                    "xxn_lite_loop.pr_hydration.run_readonly_bounded",
                    side_effect=lambda items, fn, **kw: [fn(x) for x in items],
                ):
                    return hydrate_issue_prs(forge, raw_issue, "alice", write_log=self.wl)

        par_hyd, _ = self._measure_bounded_speedup(
            forge,
            _run_par,
            _run_ser,
            expected_calls_attr="get_pr_calls",
            expected_calls=4,
            nominal_serial_seconds=4 * fixed_delay,
            min_parallel_seconds=fixed_delay,
            label="single_issue_multi_pr",
        )
        self.assertEqual(list(par_hyd["prs"].keys()), ["3.1#1", "3.2#1", "3.3#1", "3.4#1"])

        # >4 PRs on a single issue still respect the 4-worker cap
        six_units = [(f"3.{i}", "o/r") for i in range(1, 7)]
        raw_six = _make_raw_issue("o/r", 2, unit_specs=six_units)
        six_ref = raw_six["ref"]
        six_base = raw_six["baseline_branch"]
        six_prs = {
            (six_ref, f"3.{i}#1"): {
                "pr": f"o/r#{20 + i}",
                "repo": "o/r",
                "head": f"{i}" * 40,
                "head_branch": f"loopwork/o+r-2-3.{i}-r1",
                "base_branch": six_base,
                "state": "open",
                "merged": False,
                "body": f"Loop: {six_ref}",
            }
            for i in range(1, 7)
        }
        forge_six = _DelayedControlPlaneForge(
            issues_by_repo={"o/r": [raw_six]},
            prs_by_key=six_prs,
            delay_seconds=0.02,
            barrier_count=4,
        )
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            six_hyd = hydrate_issue_prs(forge_six, raw_six, "alice", write_log=self.wl)
        self.assertEqual(forge_six.get_pr_calls, 6)
        self.assertGreaterEqual(forge_six.peak, 2)
        self.assertLessEqual(forge_six.peak, 4)
        self.assertEqual(list(six_hyd["prs"].keys()), [f"3.{i}#1" for i in range(1, 7)])

        # Out-of-order completion still preserves exact sorted key order
        forge_ooo = _DelayedControlPlaneForge(
            issues_by_repo={"o/r": [raw_issue]},
            prs_by_key=prs_by_key,
            delay_seconds=0.0,
            out_of_order_delays={
                f"{issue_ref}:3.1#1": 0.06,
                f"{issue_ref}:3.2#1": 0.04,
                f"{issue_ref}:3.3#1": 0.02,
                f"{issue_ref}:3.4#1": 0.005,
            },
        )
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            ooo_hyd = hydrate_issue_prs(forge_ooo, raw_issue, "alice", write_log=self.wl)
        self.assertEqual(list(ooo_hyd["prs"].keys()), ["3.1#1", "3.2#1", "3.3#1", "3.4#1"])

        # Deterministic first-index exception replay: 3.4 fails fast, 3.1 fails slower -> 3.1 error MUST win
        forge_err = _DelayedControlPlaneForge(
            issues_by_repo={"o/r": [raw_issue]},
            prs_by_key=prs_by_key,
            delay_seconds=0.0,
            out_of_order_delays={f"{issue_ref}:3.1#1": 0.05, f"{issue_ref}:3.4#1": 0.005},
            pr_errors={
                f"{issue_ref}:3.1#1": ForgeNetworkError("first-index-3.1-error", sent=False),
                f"{issue_ref}:3.4#1": ForgeNetworkError("later-index-3.4-error", sent=False),
            },
        )
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            with self.assertRaises(ForgeNetworkError) as ctx_err:
                hydrate_issue_prs(forge_err, raw_issue, "alice", write_log=self.wl)
        self.assertIn("first-index-3.1-error", str(ctx_err.exception))

    def test_te4_multi_repo_mainline_landing_peak_order_error_and_speedup(self) -> None:
        """TE-4: Multi-repo `_hydrate_mainline_landing` achieves 2 <= peak <= 4, 2x-4x speedup,
        exact sorted repo order, and deterministic first-index exception replay."""
        repos = [f"o/r{i}" for i in range(1, 5)]
        units = [(f"3.{i}", repos[i - 1]) for i in range(1, 5)]
        merged_stage_map = {
            f"3.{i}#1": {"pr": f"{repos[i - 1]}#{20 + i}", "head": f"{i}" * 40}
            for i in range(1, 5)
        }
        raw_issue = _make_raw_issue("o/r1", 1, unit_specs=units, merged_stage_map=merged_stage_map, mainline_merge=True)
        issue_ref = raw_issue["ref"]
        base_b = raw_issue["baseline_branch"]
        prs_by_key = {
            (issue_ref, f"3.{i}#1"): {
                "pr": f"{repos[i - 1]}#{20 + i}",
                "repo": repos[i - 1],
                "head": f"{i}" * 40,
                "head_branch": f"loopwork/o+r1-1-3.{i}-r1",
                "base_branch": base_b,
                "state": "merged",
                "merged": True,
                "merged_at": f"2026-12-06T10:{40 + i:02d}:00Z",
                "landed_sha": f"{chr(ord('a') + i - 1)}" * 40,
                "baseline_tip_sha": f"{chr(ord('a') + i - 1)}" * 40,
                "body": f"Loop: {issue_ref}",
            }
            for i in range(1, 5)
        }
        mainline_by_repo = {
            repo: {
                "default_branch": "main",
                "baseline_branch": base_b,
                "baseline_deleted": False,
                "baseline_tip": f"{chr(ord('a') + idx)}" * 40,
                "anchor_sha": "0" * 40,
                "expected_baseline_tip": f"{chr(ord('a') + idx)}" * 40,
                "required_stage_commits": [f"{chr(ord('a') + idx)}" * 40],
                "latest_stage_merged_at": f"2026-12-06T10:{41 + idx:02d}:00Z",
                "baseline_covers_required": True,
                "verified": True,
                "method": "pr",
                "verified_pr": f"{repo}#{90 + idx}",
                "verified_landed_sha": f"{chr(ord('a') + idx)}" * 40,
                "verified_baseline_tip": f"{chr(ord('a') + idx)}" * 40,
                "prs": [
                    {
                        "pr": f"{repo}#{90 + idx}",
                        "head": f"{chr(ord('a') + idx)}" * 40,
                        "landed_sha": f"{chr(ord('a') + idx)}" * 40,
                        "merged_at": f"2026-12-06T11:00:0{idx}Z",
                    }
                ],
                "direct_ancestry": None,
            }
            for idx, repo in enumerate(repos)
        }
        # Pre-seed merged_prs so PR lookup is skipped and we isolate multi-repo mainline landing timing
        raw_with_pref = dict(raw_issue)
        raw_with_pref["merged_prs"] = {
            f"3.{i}#1": {
                "pr": f"{repos[i - 1]}#{20 + i}",
                "repo": repos[i - 1],
                "head": f"{i}" * 40,
                "base_branch": base_b,
                "merged_at": f"2026-12-06T10:{40 + i:02d}:00Z",
                "landed_sha": f"{chr(ord('a') + i - 1)}" * 40,
                "baseline_tip_sha": f"{chr(ord('a') + i - 1)}" * 40,
            }
            for i in range(1, 5)
        }

        fixed_delay = 0.06
        forge = _DelayedControlPlaneForge(
            issues_by_repo={"o/r1": [raw_with_pref]},
            prs_by_key=prs_by_key,
            mainline_by_repo=mainline_by_repo,
            delay_seconds=fixed_delay,
            barrier_count=4,
        )

        def _run_ml_par() -> dict[str, Any]:
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                return hydrate_issue_prs(
                    forge, raw_with_pref, "alice", write_log=self.wl,
                    force_mainline_check=True, readonly_skip_merged_prs=True,
                )

        def _run_ml_ser() -> dict[str, Any]:
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                with mock.patch(
                    "xxn_lite_loop.pr_hydration.run_readonly_bounded",
                    side_effect=lambda items, fn, **kw: [fn(x) for x in items],
                ):
                    return hydrate_issue_prs(
                        forge, raw_with_pref, "alice", write_log=self.wl,
                        force_mainline_check=True, readonly_skip_merged_prs=True,
                    )

        par_hyd, _ = self._measure_bounded_speedup(
            forge,
            _run_ml_par,
            _run_ml_ser,
            expected_calls_attr="mainline_calls",
            expected_calls=4,
            nominal_serial_seconds=4 * fixed_delay,
            min_parallel_seconds=fixed_delay,
            label="multi_repo_mainline",
            after_parallel=lambda _: self.assertEqual(forge.get_pr_calls, 0),
        )
        self.assertEqual(list(par_hyd["mainline_evidence"].keys()), repos)
        self.assertEqual(list(par_hyd["mainline_status"]["repos"].keys()), repos)
        self.assertTrue(par_hyd["mainline_status"]["verified"])

        # Self-hydrated forge degrades to serial (peak == 1)
        forge_self = _DelayedControlPlaneForge(
            issues_by_repo={"o/r1": [raw_with_pref]},
            prs_by_key=prs_by_key,
            mainline_by_repo=mainline_by_repo,
            delay_seconds=0.01,
            self_hydrated_prs=True,
        )
        raw_self = dict(raw_with_pref)
        raw_self["prs"] = {k[1]: v for k, v in prs_by_key.items()}
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            hydrate_issue_prs(forge_self, raw_self, "alice", write_log=self.wl, force_mainline_check=True)
        self.assertEqual(forge_self.peak, 1)

        # First-index exception replay on multi-repo mainline probes
        forge_err = _DelayedControlPlaneForge(
            issues_by_repo={"o/r1": [raw_with_pref]},
            prs_by_key=prs_by_key,
            mainline_by_repo=mainline_by_repo,
            delay_seconds=0.0,
            out_of_order_delays={"ml:o/r1": 0.05, "ml:o/r4": 0.005},
            mainline_errors={
                "o/r1": ForgeNetworkError("first-repo-r1-err", sent=False),
                "o/r4": ForgeNetworkError("last-repo-r4-err", sent=False),
            },
        )
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            with self.assertRaises(ForgeNetworkError) as ctx_err:
                hydrate_issue_prs(
                    forge_err, raw_with_pref, "alice", write_log=self.wl,
                    force_mainline_check=True, readonly_skip_merged_prs=True,
                )
        self.assertIn("first-repo-r1-err", str(ctx_err.exception))

    def test_te4_cross_layer_collect_eval_inputs_and_cmd_status_peak_reentrancy_faults_and_speedup(self) -> None:
        """TE-4: Cross-layer multi-issue `collect_eval_inputs_with_faults` (with & without session limit)
        and `cmd_status` (default & `--json`) maintain 2 <= peak <= 4, inner serial reentrancy, 2x-4x speedup,
        exact ordering, and target-vs-non-target fault isolation."""
        raw_issues: list[dict[str, Any]] = []
        prs_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for num in range(1, 5):
            iss = _make_raw_issue("o/r", num, unit_specs=[("3.1", "o/r"), ("3.2", "o/r")])
            raw_issues.append(iss)
            for sub in (1, 2):
                prs_by_key[(iss["ref"], f"3.{sub}#1")] = {
                    "pr": f"o/r#{num * 10 + sub}",
                    "repo": "o/r",
                    "head": f"{num}" * 39 + str(sub),
                    "head_branch": f"loopwork/o+r-{num}-3.{sub}-r1",
                    "base_branch": iss["baseline_branch"],
                    "state": "open",
                    "merged": False,
                    "body": f"Loop: {iss['ref']}",
                }

        cfg = {"owner": "alice", "repos": ["o/r"]}
        fixed_delay = 0.05
        forge = _DelayedControlPlaneForge(
            issues_by_repo={"o/r": raw_issues},
            prs_by_key=prs_by_key,
            delay_seconds=fixed_delay,
            barrier_count=4,
        )

        # 1. Cross-layer Branch 3 (1 repo list + 4 issues x 2 PRs = 8 remote PR fetches): nested inner PR fetches
        # MUST run on the outer worker thread (1 unique thread per issue) and global active peak strictly 2 <= peak <= 4.
        def _run_cross_par() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, Any] | None, set[str]]:
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                return collect_eval_inputs_with_faults(
                    forge, cfg, write_log=self.wl, readonly_skip_merged_prs=True
                )

        def _run_cross_ser() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, Any] | None, set[str]]:
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                with mock.patch(
                    "xxn_lite_loop.action_recheck.run_readonly_bounded",
                    side_effect=lambda items, fn, **kw: [fn(x) for x in items],
                ), mock.patch(
                    "xxn_lite_loop.pr_hydration.run_readonly_bounded",
                    side_effect=lambda items, fn, **kw: [fn(x) for x in items],
                ):
                    return collect_eval_inputs_with_faults(
                        forge, cfg, write_log=self.wl, readonly_skip_merged_prs=True
                    )

        def _verify_cross_reentrancy(_: Any) -> None:
            for num in range(1, 5):
                self.assertEqual(
                    len(forge.pr_thread_ids_by_issue[f"o/r#{num}"]),
                    1,
                    f"inner PR reads for o/r#{num} must degrade to serial on the outer worker thread",
                )

        (par_issues, par_inflight, _, par_inc), _ = self._measure_bounded_speedup(
            forge,
            _run_cross_par,
            _run_cross_ser,
            expected_calls_attr="get_pr_calls",
            expected_calls=8,
            nominal_serial_seconds=9 * fixed_delay,
            min_parallel_seconds=3 * fixed_delay,
            label="cross_layer_collect",
            after_parallel=_verify_cross_reentrancy,
        )
        self.assertEqual([i["ref"] for i in par_issues], [f"o/r#{n}" for n in range(1, 5)])
        self.assertEqual(list(par_inflight.keys()), [f"o/r#{n}" for n in range(1, 5)])
        self.assertEqual(par_inc, set())

        # 2. cmd_status (default non-json) across 4 issues also runs bounded 4-way parallel & preserves exact order
        forge.reset_metrics(barrier_count=4)
        buf_par = io.StringIO()
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}), redirect_stdout(buf_par):
            rc_st = cmd_status(argparse.Namespace(issue=None, json=False, include_ended=False), forge, cfg, write_log=self.wl)
        self.assertEqual(rc_st, 0)
        self.assertGreaterEqual(forge.peak, 2)
        self.assertLessEqual(forge.peak, 4)
        self.assertEqual([row["issue"] for row in json.loads(buf_par.getvalue())], [f"o/r#{n}" for n in range(1, 5)])

        # 3. Single-issue outer call yields its global slot so inner 4-PR hydration still runs 4-way concurrent
        single_issue = _make_raw_issue("o/single", 1, unit_specs=[(f"3.{i}", "o/single") for i in range(1, 5)])
        single_prs = {
            (single_issue["ref"], f"3.{i}#1"): {
                "pr": f"o/single#{i}", "repo": "o/single", "head": f"{i}" * 40,
                "head_branch": f"loopwork/o+single-1-3.{i}-r1", "base_branch": single_issue["baseline_branch"],
                "state": "open", "merged": False, "body": f"Loop: {single_issue['ref']}",
            }
            for i in range(1, 5)
        }
        forge_single = _DelayedControlPlaneForge(
            issues_by_repo={"o/single": [single_issue]},
            prs_by_key=single_prs,
            delay_seconds=0.04,
            barrier_count=4,
        )
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            s_issues, _, _, _ = collect_eval_inputs_with_faults(
                forge_single, {"owner": "alice", "repos": ["o/single"]}, write_log=self.wl
            )
        self.assertEqual(len(s_issues), 1)
        self.assertGreaterEqual(forge_single.peak, 2)
        self.assertLessEqual(forge_single.peak, 4)

        # 4. Branch 2 (issue_ref + has_session_limit): multi-repo listing + multi-issue hydration fault isolation
        r1_iss = _make_raw_issue("o/r1", 1, unit_specs=[("3.1", "o/r1")])
        r2_iss = _make_raw_issue("o/r2", 1, unit_specs=[("3.1", "o/r2")])
        r3_iss = _make_raw_issue("o/r3", 1, unit_specs=[("3.1", "o/r3")])
        r4_iss = _make_raw_issue("o/r4", 1, unit_specs=[("3.1", "o/r4")])
        b2_prs = {
            (iss["ref"], "3.1#1"): {
                "pr": f"{iss['repo']}#1", "repo": iss["repo"], "head": "a" * 40,
                "head_branch": f"loopwork/{iss['repo'].replace('/', '+')}-1-3.1-r1",
                "base_branch": iss["baseline_branch"], "state": "open", "merged": False,
                "body": f"Loop: {iss['ref']}",
            }
            for iss in (r1_iss, r2_iss, r3_iss, r4_iss)
        }
        cfg_limit = {"owner": "alice", "repos": ["o/r1", "o/r2", "o/r3", "o/r4"], "max_mainline_sessions": 2}
        forge_b2 = _DelayedControlPlaneForge(
            issues_by_repo={"o/r1": [r1_iss], "o/r2": [r2_iss], "o/r3": [r3_iss], "o/r4": [r4_iss]},
            prs_by_key=b2_prs,
            delay_seconds=0.03,
            list_repo_errors={"o/r4": ForgeNetworkError("list-r4-down", sent=False)},
            pr_errors={"o/r2#1:3.1#1": ForgeNetworkError("non-target-r2-err", sent=False), "o/r3#1:3.1#1": ValidationError("non-target-r3-bad")},
        )
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            b2_issues, _, _, b2_inc = collect_eval_inputs_with_faults(
                forge_b2, cfg_limit, issue_ref="o/r1#1", write_log=self.wl
            )
        self.assertEqual([i["ref"] for i in b2_issues], ["o/r1#1"])
        self.assertEqual(b2_inc, {"o/r2", "o/r3", "o/r4"})
        self.assertGreaterEqual(forge_b2.peak, 2)
        self.assertLessEqual(forge_b2.peak, 4)

        # Target issue ForgeError in Branch 2 MUST propagate directly (never swallowed into incomplete_repos)
        forge_b2_target_err = _DelayedControlPlaneForge(
            issues_by_repo={"o/r1": [r1_iss], "o/r2": [r2_iss]},
            prs_by_key=b2_prs,
            delay_seconds=0.01,
            pr_errors={"o/r1#1:3.1#1": ForgeNetworkError("target-r1-fatal", sent=False)},
        )
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            with self.assertRaises(ForgeNetworkError) as target_ctx:
                collect_eval_inputs_with_faults(
                    forge_b2_target_err,
                    {"owner": "alice", "repos": ["o/r1", "o/r2"], "max_mainline_sessions": 2},
                    issue_ref="o/r1#1",
                    write_log=self.wl,
                )
        self.assertIn("target-r1-fatal", str(target_ctx.exception))

    def test_te3_te4_te5_combined_github_control_plane_with_transient_503_and_witness_skip(self) -> None:
        """Combined TE-3 + TE-4 + TE-5: Multi-issue GitHub `cmd_next` skips witness-backed merged history,
        retries transient 503 on in-progress PR GETs, runs 2 <= peak <= 4 concurrently, and matches live baseline."""
        server = MockGitHubServer(active_login="alice")
        forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=lambda _: None)
        w_store = MergeWitnessStore(fallback_dir=self.home)
        refs: list[str] = []

        for idx in range(1, 5):
            h1, l1, t1 = f"{idx}" * 40, f"{chr(ord('a') + idx - 1)}" * 40, "2026-12-06T10:13:05Z"
            h2 = f"{idx + 4}" * 40
            ref, base_b, conf_cids, branches = _seed_multistage_issue(
                forge, self.wl, server=server, title=f"Combo{idx}",
                stages=[{"id": "3.1", "name": "交付1", "kind": "交付"}, {"id": "3.2", "name": "交付2", "kind": "交付"}],
                merged_units=[("3.1", idx * 10 + 1, h1, l1, t1)],
                open_units=[("3.2", idx * 10 + 2, h2)],
            )
            refs.append(ref)
            server.seed_pr(
                "o/r", number=idx * 10 + 1, head=h1, head_branch=branches["3.1#1"], base_branch=base_b,
                state="merged", body=f"Loop: {ref}", required_ci={"build": "success"},
            )
            server.prs["o/r"][idx * 10 + 1]["merged_at"] = t1
            server.prs["o/r"][idx * 10 + 1]["merge_commit_sha"] = l1
            server.seed_pr(
                "o/r", number=idx * 10 + 2, head=h2, head_branch=branches["3.2#1"], base_branch=base_b,
                state="open", body=f"Loop: {ref}", required_ci={"build": "success"},
            )
            w_store.save(
                ref, "3.1#1", repo="o/r", pr_id=f"o/r#{idx * 10 + 1}", head=h1, base_branch=base_b,
                confirm_cid=conf_cids["3.1#1"], merged_at=t1, landed_sha=l1, baseline_tip_sha=l1,
            )

        cfg = {"owner": "alice", "repos": ["o/r"]}
        # Baseline live serial output (no fault injection)
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            live_issues, live_inflight, live_host, live_inc = collect_eval_inputs_with_faults(
                forge, cfg, write_log=self.wl, readonly_skip_merged_prs=False
            )
            expected_next = json.dumps(
                loop_next(live_issues, cfg, host_sessions=live_host, inflight_by_issue=live_inflight, incomplete_repos=live_inc),
                ensure_ascii=False, indent=2,
            ) + "\n"

        # Inject 1 transient 503 on each open PR detail GET + concurrency barrier
        lock = threading.Lock()
        active = 0
        peak = 0
        failed_once: set[str] = set()
        barrier = threading.Barrier(4, timeout=3.0)
        entered = 0

        def _handler(method: str, endpoint: str, body: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
            nonlocal active, peak, entered
            del body, env
            if method == "GET" and "/pulls/" in endpoint and endpoint.endswith(("12", "22", "32", "42")):
                with lock:
                    if endpoint not in failed_once:
                        failed_once.add(endpoint)
                        return _http_503_proc(["gh", "api", endpoint])
                    active += 1
                    peak = max(peak, active)
                    should_wait = entered < 4
                    if should_wait:
                        entered += 1
                try:
                    if should_wait:
                        barrier.wait()
                    time.sleep(0.02)
                finally:
                    with lock:
                        active -= 1
            return None

        server.custom_handler = _handler
        server.calls.clear()
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}), redirect_stdout(buf):
            rc = cmd_next(argparse.Namespace(issue=None), forge, cfg, write_log=self.wl)
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue(), expected_next)
        self.assertGreaterEqual(peak, 2)
        self.assertLessEqual(peak, 4)
        self.assertEqual(len(failed_once), 4)
        # Historical merged PRs (11, 21, 31, 41) had ZERO detail GETs
        merged_pr_gets = [
            c for c in server.calls
            if any(str(c.get("endpoint", "")).endswith(f"/pulls/{n}") for n in (11, 21, 31, 41))
        ]
        self.assertEqual(merged_pr_gets, [])


if __name__ == "__main__":
    unittest.main()
