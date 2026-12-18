"""Tests for mainline behind/conflict controlled loop, --update-branch, and 3.修 ancestry exemption (TE-8, TE-9)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Sequence
from unittest import mock
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
CHECKER_DIR = REPO_ROOT / "gate" / "checker"
for _p in (str(SRC_DIR), str(CHECKER_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import indep_checker  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.baseline_probe import (  # noqa: E402
    inspect_github_baseline_integrity,
    inspect_gitlab_baseline_integrity,
)
from xxn_lite_loop.forge import ForgeError  # noqa: E402
from xxn_lite_loop.forge_github import GitHubForge  # noqa: E402
from xxn_lite_loop.forge_gitlab import GitLabForge  # noqa: E402
from xxn_lite_loop.forge_http import CliHttpClient  # noqa: E402
from xxn_lite_loop.pr_hydration import MergeWitnessStore, hydrate_issue_prs  # noqa: E402
from xxn_lite_loop.reconcile import reconcile_issue  # noqa: E402
from xxn_lite_loop.schema import render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402


OWNER = "alice"
REPO = "org/app"


def _sha(tag: str) -> str:
    return hashlib.sha1(tag.encode("utf-8")).hexdigest()


def _http_resp(status_line: str, body: Any = None, *, headers: dict[str, str] | None = None) -> bytes:
    lines = [status_line]
    hdrs = dict(headers or {})
    if body is None:
        payload = b""
    else:
        hdrs.setdefault("Content-Type", "application/json")
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    for k, v in hdrs.items():
        lines.append(f"{k}: {v}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + payload


def _parse_api_cmd(cmd: Sequence[str], raw_input: bytes | None = None) -> tuple[str, str, Any]:
    method = "GET"
    i = 2
    while i < len(cmd) - 1:
        if cmd[i] == "-X" and i + 1 < len(cmd):
            method = cmd[i + 1].upper()
            i += 2
            continue
        if cmd[i] in {"-H", "--hostname", "--input"}:
            i += 2
            continue
        i += 1
    body = json.loads(raw_input.decode("utf-8")) if raw_input else None
    return method, cmd[-1], body


def _seed_mainline_ready_issue(
    forge: FakeForge,
    wl: JsonlWriteLogStore,
    home: Path,
    *,
    anchor: str,
    stage_landed: str,
    default_head: str,
    pr_behind: bool = False,
    pr_conflict: bool = False,
    conflict_files: list[str] | None = None,
    list_omits_merge_state: bool = False,
) -> tuple[str, str, str, str]:
    """Seed an issue ready for controlled mainline merge; returns `(issue_ref, baseline_branch, ask_key, ml_pr_id)`."""
    iss = forge.create_issue(REPO, "Mainline Loop Demo", "需求正文", OWNER, labels=["loop"])
    ref = iss["ref"]
    baseline = f"loop/org+app-{iss['number']}-main"

    def _rec(kind: str, key: str, by: str, extra: dict[str, Any], ts: str, body: str = "ok") -> int:
        rec = {"v": 1, "kind": kind, "key": key, "by": by, "stage": extra.get("stage", ""), "attempt": extra.get("attempt", 0), "refs": extra.get("refs", []), "at": ts, **extra}
        c = forge.add_comment(ref, render_record_comment("Mainline Loop Demo", rec, body), author=OWNER, created_at=ts)
        wl.append(ref, c, rec)
        return int(c["id"])

    _rec("intake", "intake:1", "搭档", {"owner": OWNER, "source": "用户", "repos": [REPO], "brought": {}, "baseline_anchors": {REPO: anchor}}, "2026-01-01T00:00:00Z")
    _rec(
        "plan",
        "plan:v1",
        "搭档",
        {
            "version": 1,
            "tier": "直行",
            "stages": [
                {"id": "3.1", "name": "交付", "task": "交付任务", "done_when": ["通过"]},
                {"id": "5", "name": "上线准备", "task": "只读核验五要素", "done_when": ["核验通过"]},
            ],
            "gates": {},
            "confirm": {"合并主分支": "开"},
            "retro": False,
        },
        "2026-01-01T00:01:00Z",
    )
    _rec("run", "run:1", "搭档", {"state": "on"}, "2026-01-01T00:02:00Z")
    _rec(
        "brief",
        "brief:3.1#1",
        "调度",
        {"stage": "3.1", "attempt": 1, "title": "3.1", "session": "阶段", "repos": [REPO], "branch": "loopwork/org+app-1-3.1-r1", "done_when": [{"id": "C1", "check": "通过"}]},
        "2026-01-01T00:03:00Z",
    )
    _rec(
        "receipt",
        "receipt:3.1#1",
        "阶段",
        {
            "stage": "3.1",
            "attempt": 1,
            "refs": ["brief:3.1#1"],
            "status": "完成",
            "delivery_pr": {"repo": REPO, "pr": f"{REPO}#10", "head": stage_landed},
            "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
            "reviews": [{"round": 1, "pass": True, "blocking": 0, "summary": "ok"}],
        },
        "2026-01-01T00:04:00Z",
    )
    _rec("stopped", "stopped:brief:3.1#1", "调度", {"stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "brief": "brief:3.1#1", "reason": "完成"}, "2026-01-01T00:05:00Z")
    c_mconf = _rec(
        "confirm",
        "confirm:自动:合并进基线:3.1#1:1",
        "偏好",
        {"stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "decision": "同意", "pr": f"{REPO}#10", "head": stage_landed},
        "2026-01-01T00:06:00Z",
    )
    _rec(
        "brief",
        "brief:5#1",
        "调度",
        {"stage": "5", "attempt": 1, "title": "上线准备", "session": "阶段", "repos": [REPO], "done_when": [{"id": "C1", "check": "核验通过"}]},
        "2026-01-01T00:08:00Z",
    )
    _rec(
        "receipt",
        "receipt:5#1",
        "阶段",
        {"stage": "5", "attempt": 1, "refs": ["brief:5#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}]},
        "2026-01-01T00:09:00Z",
    )
    _rec("stopped", "stopped:brief:5#1", "调度", {"stage": "5", "attempt": 1, "refs": ["brief:5#1"], "brief": "brief:5#1", "reason": "完成"}, "2026-01-01T00:10:00Z")

    ask_key = "ask:合并主分支:5#1"
    targets = {REPO: {"base_branch": "main", "head": stage_landed}}
    _rec("ask", ask_key, "调度", {"stage": "5", "attempt": 1, "topic": "合并主分支", "targets": targets}, "2026-01-01T00:11:00Z")
    _rec(
        "confirm",
        f"confirm:{ask_key}",
        "用户",
        {"stage": "5", "attempt": 1, "refs": [ask_key], "decision": "同意", "delegate_merge": True, "targets": targets},
        "2026-01-01T00:12:00Z",
    )

    # Seed git graph & stage PR on FakeForge
    repo_obj = forge.data["repos"][REPO]
    repo_obj["default_branch"] = "main"
    repo_obj["default_branch_head"] = default_head
    repo_obj["branch_heads"] = {"main": default_head, baseline: stage_landed}
    repo_obj["ancestry"] = {
        stage_landed: [anchor],
        default_head: [anchor],
    }
    repo_obj["trees"] = {
        anchor: {"base.txt": "v0\n", "app.py": "x = 1\n"},
        stage_landed: {"base.txt": "v0\n", "app.py": "x = 2\n"},
        default_head: {"base.txt": "v0\n", "app.py": "x = 1\n", "other.txt": "from main\n"},
    }
    repo_obj["baselines"] = {
        baseline: {
            "anchor_sha": anchor,
            "tip": stage_landed,
            "head": stage_landed,
            "commits": [
                {"sha": stage_landed, "merged_pr": f"{REPO}#10", "base_branch": baseline, "via_pr": True, "parents": [anchor]},
            ],
        }
    }
    iss_raw = repo_obj["issues"][str(iss["number"])]
    iss_raw["baseline_anchors"] = {REPO: anchor}
    stage_pr_entry = {
        "repo": REPO,
        "pr": f"{REPO}#10",
        "head": stage_landed,
        "head_branch": "loopwork/org+app-1-3.1-r1",
        "base_branch": baseline,
        "state": "merged",
        "merged": True,
        "merged_at": "2026-01-01T00:07:00Z",
        "landed_sha": stage_landed,
        "baseline_tip_sha": stage_landed,
        "same_repo": True,
        "after_comment_id": c_mconf,
        "body": f"Loop: {ref}\n<!-- loop-pr: {ref}:3.1#1 -->",
    }
    iss_raw["prs"]["3.1#1"] = dict(stage_pr_entry)
    iss_raw["merged_prs"]["3.1#1"] = {
        "pr": f"{REPO}#10",
        "repo": REPO,
        "head": stage_landed,
        "base_branch": baseline,
        "merged_at": "2026-01-01T00:07:00Z",
        "landed_sha": stage_landed,
        "baseline_tip_sha": stage_landed,
        "after_comment_id": c_mconf,
    }

    ml_pr_id = f"{REPO}#20"
    ml_pr_entry: dict[str, Any] = {
        "repo": REPO,
        "pr": ml_pr_id,
        "head": stage_landed,
        "head_branch": baseline,
        "base_branch": "main",
        "state": "open",
        "merged": False,
        "same_repo": True,
        "behind": pr_behind,
        "conflict": pr_conflict,
        "merge_state": "conflict" if pr_conflict else ("behind" if pr_behind else "clean"),
        "list_omits_merge_state": list_omits_merge_state,
        "required_ci": {"ci": "pass"},
        "created_at": "2026-01-01T00:12:30Z",
        "title": f"[Loop] 合并主分支 ({ref})",
        "body": f"Loop: {ref}",
    }
    if conflict_files is not None:
        ml_pr_entry["conflict_files"] = list(conflict_files)
    repo_obj.setdefault("extra_prs", []).append(ml_pr_entry)
    forge.save()

    # Record stage merge witness for clean hydration
    MergeWitnessStore(fallback_dir=home).save(
        ref,
        "3.1#1",
        repo=REPO,
        pr_id=f"{REPO}#10",
        head=stage_landed,
        base_branch=baseline,
        confirm_cid=c_mconf,
        merged_at="2026-01-01T00:07:00Z",
        landed_sha=stage_landed,
        baseline_tip_sha=stage_landed,
    )
    return ref, baseline, ask_key, ml_pr_id


class TestMainlineBehindAndConflictLoop(unittest.TestCase):
    def _run_cli(self, store_path: Path, cfg_path: Path, home: Path, cwd: Path, argv: list[str]) -> tuple[int, str, str]:
        out_buf, err_buf = io.StringIO(), io.StringIO()
        prev_cwd = os.getcwd()
        os.chdir(cwd)
        try:
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}), redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = loop_mod.main(["--store", str(store_path), "--config", str(cfg_path), *argv])
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_te8_behind_single_detail_update_branch_reask_squash_and_indep_checker_close(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / ".xxn-loop"
            for role in ("搭档", "调度", "巡检"):
                (home / "roles" / role).mkdir(parents=True, exist_ok=True)
            store_path = root / "store.json"
            cfg_path = root / "config.json"
            cfg = {"owner": OWNER, "repos": [REPO]}
            cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            forge = FakeForge(store_path)
            wl = JsonlWriteLogStore(home / "write-log.jsonl")

            anchor = _sha("te8-anchor")
            s1 = _sha("te8-s1")
            m1 = _sha("te8-m1")
            ref, baseline, ask_key, ml_pr_id = _seed_mainline_ready_issue(
                forge,
                wl,
                home,
                anchor=anchor,
                stage_landed=s1,
                default_head=m1,
                pr_behind=True,
                pr_conflict=False,
                list_omits_merge_state=True,
            )
            partner_dir = home / "roles" / "搭档"
            sched_dir = home / "roles" / "调度"

            # Verify list endpoint genuinely omits merge state while single detail exposes behind=True
            listed = forge.find_prs(REPO, head_branch=baseline, base_branch="main", state="open")
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["merge_state"], "unknown")
            self.assertFalse(listed[0]["behind"])

            # 0) Mutually exclusive --action + --update-branch MUST fail at Stage A (rc=1)
            rc_mut, _, err_mut = self._run_cli(
                store_path, cfg_path, home, sched_dir,
                ["merge", "--action", f"merge:{ref}:3.1#1", "--update-branch", "--issue", ref],
            )
            self.assertEqual(rc_mut, 1)
            self.assertIn("--update-branch", err_mut)

            # 1) Without --update-branch, single-PR detail detects `behind` and refuses blind merge (rc=1)
            rc_b, out_b, err_b = self._run_cli(
                store_path, cfg_path, home, partner_dir,
                ["merge", "--mainline", "--issue", ref, "--repo", REPO],
            )
            self.assertEqual(rc_b, 1, err_b)
            payload_b = json.loads(out_b)
            self.assertEqual(payload_b["merge_state"], "behind")
            self.assertIn("--update-branch", payload_b["update_branch_cmd"])
            self.assertIn("--update-branch", err_b)

            # 2) With --update-branch, performs controlled forward-sync creating H_sync, triggers CI, returns rc=3 (NO merge!)
            rc_u, out_u, err_u = self._run_cli(
                store_path, cfg_path, home, partner_dir,
                ["merge", "--mainline", "--update-branch", "--issue", ref, "--repo", REPO],
            )
            self.assertEqual(rc_u, 3, err_u)
            payload_u = json.loads(out_u)
            self.assertEqual(payload_u["status"], "已更新分支待CI与重确认")
            self.assertFalse(payload_u["merged"])
            self.assertTrue(payload_u["ci_pending"])
            self.assertEqual(payload_u["previous_head"], s1)
            h_sync = payload_u["new_head"]
            self.assertEqual(len(h_sync), 40)
            self.assertNotEqual(h_sync, s1)

            # Reconcile & baseline_integrity MUST recognize H_sync with 0 unlinked_commits!
            forge.refresh()
            iss_after_sync = hydrate_issue_prs(forge, forge.get_issue(ref), OWNER, write_log=wl, force_mainline_check=True)
            rec_report = reconcile_issue(iss_after_sync, OWNER, write_log=wl, forge=forge, config=cfg)
            self.assertTrue(rec_report.ok, f"reconcile failed after --update-branch: {rec_report.mismatches}")

            # 3a) Before re-confirming H_sync, merge MUST be blocked (rc=1)
            rc_preconf, _, err_preconf = self._run_cli(
                store_path, cfg_path, home, partner_dir,
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", ml_pr_id],
            )
            self.assertEqual(rc_preconf, 1)
            self.assertIn("loop reask", err_preconf)

            # 3b) Reask & confirm H_sync, while CI is still pending -> MUST return rc=3 (等待CI), NEVER merge!
            rc_reask, out_reask, err_reask = self._run_cli(
                store_path, cfg_path, home, partner_dir,
                ["reask", "--ask", f"{ref}:{ask_key}"],
            )
            self.assertEqual(rc_reask, 0, err_reask)
            new_ask_key = json.loads(out_reask)["key"]
            conf_md = root / "confirm_hsync.md"
            conf_md.write_text(
                f"---\ndecision: 同意\ndelegate_merge: true\nrefs:\n  - {new_ask_key}\ntargets:\n  {REPO}:\n    base_branch: main\n    head: {h_sync}\n---\n同意合并同步后的新 head\n",
                encoding="utf-8",
            )
            rc_conf, _, err_conf = self._run_cli(
                store_path, cfg_path, home, partner_dir,
                ["record", "confirm", "--issue", ref, "--key", f"confirm:{new_ask_key}", "--file", str(conf_md)],
            )
            self.assertEqual(rc_conf, 0, err_conf)

            rc_ci_pend, out_ci_pend, err_ci_pend = self._run_cli(
                store_path, cfg_path, home, partner_dir,
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", ml_pr_id],
            )
            self.assertEqual(rc_ci_pend, 3, err_ci_pend)
            self.assertEqual(json.loads(out_ci_pend)["status"], "等待CI")

            # 4) Turn CI green on H_sync -> execute controlled mainline Squash merge!
            forge.refresh()
            for p in forge.data["repos"][REPO]["extra_prs"]:
                if p.get("pr") == ml_pr_id:
                    p["required_ci"] = {"ci": "pass"}
            forge.save()

            rc_m, out_m, err_m = self._run_cli(
                store_path, cfg_path, home, partner_dir,
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", ml_pr_id],
            )
            self.assertEqual(rc_m, 0, err_m)
            payload_m = json.loads(out_m)
            self.assertTrue(payload_m["merged"])
            self.assertEqual(payload_m["head"], h_sync)

            # Verify non-deleted baseline keeps expected_baseline_tip == stage_baseline_tip (S1) for unmodified indep_checker!
            forge.refresh()
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                hyd_post = hydrate_issue_prs(forge, forge.get_issue(ref), OWNER, write_log=wl, force_mainline_check=True)
            ev = hyd_post["mainline_evidence"][REPO]
            self.assertFalse(ev["baseline_deleted"])
            self.assertEqual(ev["stage_baseline_tip"], s1)
            self.assertEqual(ev["expected_baseline_tip"], s1)
            self.assertEqual(ev["baseline_tip"], h_sync)
            self.assertTrue(hyd_post["mainline_status"]["verified"], hyd_post["mainline_status"])

            # 5) Close issue & audit with UNMODIFIED gate/checker/indep_checker.py!
            rc_cls, _, err_cls = self._run_cli(
                store_path, cfg_path, home, partner_dir,
                ["close", "--issue", ref, "--result", "完成", "--reason", "已合入主干", "--all-steps"],
            )
            self.assertEqual(rc_cls, 0, err_cls)

            forge.refresh()
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                hyd_closed = hydrate_issue_prs(forge, forge.get_issue(ref), OWNER, write_log=wl, force_mainline_check=True)
            audit_store = json.loads(store_path.read_text(encoding="utf-8"))
            audit_store["repos"][REPO]["issues"][str(hyd_closed["number"])] = hyd_closed
            indep_checker.check_final_state(
                audit_store,
                home,
                OWNER,
                issue_filter=ref,
                step="te8-behind-close",
                require_mainline_evidence=True,
            )

    def test_te8_github_and_gitlab_adapter_merge_state_and_update_branch(self) -> None:
        head_sha = _sha("gh-pr-head")
        new_head = _sha("gh-pr-hsync")

        # 1) GitHub: dirty -> conflict, behind -> behind, blocked+behind_by>0 -> behind, mergeable=None -> unknown, PUT update-branch -> new_head
        gh_calls: list[tuple[str, str, Any]] = []
        pr_state = {"mergeable": True, "mergeable_state": "blocked", "head": head_sha}

        def _gh_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            method, ep, body = _parse_api_cmd(cmd, kwargs.get("input"))
            gh_calls.append((method, ep, body))
            if method == "GET" and ep == "user":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"login": OWNER}), stderr=b"")
            if method == "POST" and ep == "graphql":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"data": {"repository": {"pr_0": {"mergeQueueEntry": None}}}}), stderr=b""
                )
            if method == "GET" and ep == f"repos/{REPO}/pulls/30":
                return subprocess.CompletedProcess(
                    list(cmd),
                    0,
                    stdout=_http_resp(
                        "HTTP/2.0 200 OK",
                        {
                            "number": 30,
                            "state": "open",
                            "merged": False,
                            "draft": False,
                            "mergeable": pr_state["mergeable"],
                            "mergeable_state": pr_state["mergeable_state"],
                            "head": {"sha": pr_state["head"], "ref": "loop/org+app-1", "repo": {"full_name": REPO}},
                            "base": {"sha": _sha("base"), "ref": "main", "repo": {"full_name": REPO}},
                            "title": "Mainline",
                            "body": f"Loop: {REPO}#1",
                        },
                    ),
                    stderr=b"",
                )
            if method == "GET" and ep.startswith(f"repos/{REPO}/compare/main..."):
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"status": "diverged", "ahead_by": 1, "behind_by": 2}), stderr=b""
                )
            if method == "PUT" and ep == f"repos/{REPO}/pulls/30/update-branch":
                self.assertEqual(body, {"expected_head_sha": head_sha})
                pr_state["head"] = new_head
                pr_state["mergeable_state"] = "clean"
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_resp("HTTP/2.0 202 Accepted", {"message": "Updating pull request branch."}), stderr=b""
                )
            raise AssertionError(f"unexpected gh call: {method} {ep}")

        gh = GitHubForge(host="github.com", owner=OWNER, pinned_token="ghp_test", runner=_gh_runner, base_env={}, retry_sleep=lambda _: None)
        # blocked + behind_by=2 -> behind
        pr_blk = gh.get_pr(f"{REPO}#1", "mainline:org/app", repo=REPO, pr_id=f"{REPO}#30")
        assert pr_blk is not None
        self.assertTrue(pr_blk["behind"])
        self.assertFalse(pr_blk["conflict"])
        self.assertEqual(pr_blk["merge_state"], "behind")

        # dirty -> conflict
        pr_state["mergeable"], pr_state["mergeable_state"] = False, "dirty"
        pr_cf = gh.get_pr(f"{REPO}#1", "mainline:org/app", repo=REPO, pr_id=f"{REPO}#30")
        assert pr_cf is not None
        self.assertTrue(pr_cf["conflict"])
        self.assertFalse(pr_cf["behind"])
        self.assertEqual(pr_cf["merge_state"], "conflict")

        # mergeable=None -> unknown
        pr_state["mergeable"], pr_state["mergeable_state"] = None, "unknown"
        pr_unk = gh.get_pr(f"{REPO}#1", "mainline:org/app", repo=REPO, pr_id=f"{REPO}#30")
        assert pr_unk is not None
        self.assertEqual(pr_unk["merge_state"], "unknown")

        # behind -> update_mainline_pr_branch PUT .../update-branch returns new_head
        pr_state["mergeable"], pr_state["mergeable_state"] = True, "behind"
        upd = gh.update_mainline_pr_branch(REPO, f"{REPO}#30", expected_head=head_sha, expected_base_branch="main")
        self.assertTrue(upd["updated"])
        self.assertEqual(upd["previous_head"], head_sha)
        self.assertEqual(upd["new_head"], new_head)

        # 2) GitLab: single MR detail sends include_diverged_commits_count=true; update_mainline_pr_branch refuses /rebase!
        gl_calls: list[tuple[str, str]] = []
        gl_mr_state = {"has_conflicts": False, "detailed_merge_status": "mergeable", "diverged_commits_count": 3}

        def _gl_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            method, ep, _ = _parse_api_cmd(cmd, kwargs.get("input"))
            gl_calls.append((method, ep))
            if method == "GET" and ep.startswith("projects/org%2Fapp/merge_requests/12"):
                self.assertIn("include_diverged_commits_count=true", ep)
                return subprocess.CompletedProcess(
                    list(cmd),
                    0,
                    stdout=_http_resp(
                        "HTTP/1.1 200 OK",
                        {
                            "iid": 12,
                            "state": "opened",
                            "sha": head_sha,
                            "source_branch": "loop/org+app-1",
                            "target_branch": "main",
                            "source_project_id": 7,
                            "target_project_id": 7,
                            "has_conflicts": gl_mr_state["has_conflicts"],
                            "detailed_merge_status": gl_mr_state["detailed_merge_status"],
                            "diverged_commits_count": gl_mr_state["diverged_commits_count"],
                            "merge_status": "can_be_merged",
                            "web_url": "https://gitlab.example.com/org/app/-/merge_requests/12",
                            "title": "Mainline MR",
                            "description": f"Loop: {REPO}#1",
                        },
                    ),
                    stderr=b"",
                )
            raise AssertionError(f"unexpected glab call: {method} {ep}")

        gl = GitLabForge(host="gitlab.example.com", owner=OWNER, pinned_token="glpat-test", runner=_gl_runner, base_env={}, retry_sleep=lambda _: None)
        gl_behind = gl.get_pr(f"{REPO}#1", "mainline:org/app", repo=REPO, pr_id=f"{REPO}!12")
        assert gl_behind is not None
        self.assertTrue(gl_behind["behind"])
        self.assertFalse(gl_behind["conflict"])
        self.assertEqual(gl_behind["merge_state"], "behind")

        gl_mr_state.update({"has_conflicts": True, "detailed_merge_status": "conflict", "diverged_commits_count": 3})
        gl_cf = gl.get_pr(f"{REPO}#1", "mainline:org/app", repo=REPO, pr_id=f"{REPO}!12")
        assert gl_cf is not None
        self.assertTrue(gl_cf["conflict"])
        self.assertFalse(gl_cf["behind"])
        self.assertEqual(gl_cf["merge_state"], "conflict")

        gl_calls.clear()
        with self.assertRaises(ForgeError) as ctx_gl:
            gl.update_mainline_pr_branch(REPO, f"{REPO}!12", expected_head=head_sha, expected_base_branch="main")
        self.assertEqual(ctx_gl.exception.code, "unsupported_update_branch")
        self.assertEqual(gl_calls, [], "GitLab update_mainline_pr_branch must NEVER call /rebase or any remote API")

    def test_te9_conflict_refuses_blind_merge_and_fix_pr_upstream_ancestry_exemption_across_all_forges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / ".xxn-loop"
            for role in ("搭档", "调度", "巡检"):
                (home / "roles" / role).mkdir(parents=True, exist_ok=True)
            store_path = root / "store.json"
            cfg_path = root / "config.json"
            cfg = {"owner": OWNER, "repos": [REPO]}
            cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            forge = FakeForge(store_path)
            wl = JsonlWriteLogStore(home / "write-log.jsonl")

            anchor = _sha("te9-anchor")
            s1 = _sha("te9-s1")
            m1 = _sha("te9-m1-conflict")
            ref, baseline, ask_key, ml_pr_id = _seed_mainline_ready_issue(
                forge,
                wl,
                home,
                anchor=anchor,
                stage_landed=s1,
                default_head=m1,
                pr_behind=False,
                pr_conflict=True,
                conflict_files=["src/app.py"],
            )
            partner_dir = home / "roles" / "搭档"

            # 1) Both without and with --update-branch MUST fail-closed (rc=1) with merge_state="conflict", conflict_files & 3.修 guidance
            for extra in ([], ["--update-branch"]):
                rc_c, out_c, err_c = self._run_cli(
                    store_path, cfg_path, home, partner_dir,
                    ["merge", "--mainline", *extra, "--issue", ref, "--repo", REPO, "--pr", ml_pr_id],
                )
                self.assertEqual(rc_c, 1)
                payload_c = json.loads(out_c)
                self.assertEqual(payload_c["merge_state"], "conflict")
                self.assertEqual(payload_c["conflict_files"], ["src/app.py"])
                self.assertIn("3.修", payload_c["guidance"])
                self.assertIn("merge_state=conflict", err_c)

            # 1b) When platform omits conflict_files, output MUST expose empty list [] (never fabricate paths)
            forge.refresh()
            for p in forge.data["repos"][REPO]["extra_prs"]:
                if p.get("pr") == ml_pr_id:
                    p.pop("conflict_files", None)
            forge.save()
            rc_c2, out_c2, _ = self._run_cli(
                store_path, cfg_path, home, partner_dir,
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", ml_pr_id],
            )
            self.assertEqual(rc_c2, 1)
            self.assertEqual(json.loads(out_c2)["conflict_files"], [])

            # 2) Simulate controlled 3.修-B1 conflict-resolution PR merged back into loop/* via `--merge-method merge`:
            #    graph: anchor -> S1 (PR #10), anchor -> M1 (on main), F1 (parents=[S1, M1]) -> V_fix (parents=[S1, F1], PR #15)
            f1 = _sha("te9-f1-resolve")
            v_fix = _sha("te9-v-fix-merge")
            forge.refresh()
            repo_obj = forge.data["repos"][REPO]
            repo_obj["ancestry"][f1] = [s1, m1]
            repo_obj["ancestry"][v_fix] = [s1, f1]
            repo_obj["branch_heads"][baseline] = v_fix
            repo_obj["baselines"][baseline]["tip"] = v_fix
            repo_obj["baselines"][baseline]["head"] = v_fix
            repo_obj["baselines"][baseline]["commits"] = [
                {"sha": s1, "merged_pr": f"{REPO}#10", "base_branch": baseline, "via_pr": True, "parents": [anchor]},
                {"sha": m1, "parents": [anchor]},
                {"sha": f1, "merged_pr": f"{REPO}#15", "base_branch": baseline, "via_pr": True, "parents": [s1, m1]},
                {"sha": v_fix, "merged_pr": f"{REPO}#15", "base_branch": baseline, "via_pr": True, "parents": [s1, f1]},
            ]
            forge.save()

            # FakeForge baseline integrity + full reconcile_issue MUST pass (M1 exempted via verified fix PR V_fix + default_branch ancestry)
            bl_ok = forge.inspect_baseline_integrity(
                REPO, baseline, anchor_sha=anchor, expected_landed_commits=(s1, v_fix), require_anchor=True
            )
            self.assertEqual(bl_ok["status"], "ok", bl_ok)
            self.assertEqual(bl_ok["unlinked_commits"], [])
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                iss_fix = hydrate_issue_prs(forge, forge.get_issue(ref), OWNER, write_log=wl, force_mainline_check=False)
                rec_fix = reconcile_issue(iss_fix, OWNER, write_log=wl, forge=forge, config=cfg)
            self.assertTrue(rec_fix.ok, f"reconcile_issue failed after 3.修 dual-parent merge: {rec_fix.mismatches}")

            # Injecting an unlinked private push X (NOT on main) as an ancestor of V_fix MUST still be rejected!
            x_priv = _sha("te9-private-push")
            repo_obj["ancestry"][x_priv] = [s1]
            repo_obj["ancestry"][f1] = [x_priv, m1]
            repo_obj["baselines"][baseline]["commits"].insert(1, {"sha": x_priv, "parents": [s1]})
            forge.save()
            bl_bad = forge.inspect_baseline_integrity(
                REPO, baseline, anchor_sha=anchor, expected_landed_commits=(s1, v_fix), require_anchor=True
            )
            self.assertEqual(bl_bad["status"], "mismatch", bl_bad)
            self.assertTrue(any(u["sha"] == x_priv for u in bl_bad["unlinked_commits"]), bl_bad)

        # 3) Symmetric GitHub & GitLab probe verification for 3.修 upstream ancestor exemption + private-push rejection
        self._assert_github_fix_pr_exemption_and_private_push_rejection()
        self._assert_gitlab_fix_mr_exemption_and_private_push_rejection()

    def _assert_github_fix_pr_exemption_and_private_push_rejection(self) -> None:
        anchor = _sha("gh-fix-anchor")
        s1 = _sha("gh-fix-s1")
        m1 = _sha("gh-fix-m1")
        v_fix = _sha("gh-fix-v")
        x_priv = _sha("gh-fix-x-priv")
        baseline = "loop/org+app-9"

        for inject_priv in (False, True):
            commits = [
                {"sha": s1, "parents": [{"sha": anchor}]},
                {"sha": m1, "parents": [{"sha": anchor}]},
                {"sha": v_fix, "parents": [{"sha": x_priv if inject_priv else s1}, {"sha": m1}]},
            ]
            if inject_priv:
                commits.insert(1, {"sha": x_priv, "parents": [{"sha": s1}]})

            enc_bl = quote(baseline, safe="")

            def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                _, ep, _ = _parse_api_cmd(cmd, kwargs.get("input"))
                if ep == f"repos/{REPO}":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"default_branch": "main"}), stderr=b"")
                if ep == f"repos/{REPO}/branches/{enc_bl}":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"commit": {"sha": v_fix}}), stderr=b"")
                if ep == f"repos/{REPO}/compare/{anchor}...{enc_bl}":
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"status": "ahead", "total_commits": len(commits), "commits": commits}), stderr=b""
                    )
                if ep.startswith(f"repos/{REPO}/commits/") and "/pulls" in ep:
                    sha = ep.split("/commits/", 1)[1].split("/pulls", 1)[0]
                    if sha in {s1, v_fix}:
                        pr_list = [
                            {
                                "number": 10 if sha == s1 else 15,
                                "merged_at": "2026-01-01T00:10:00Z",
                                "base": {"ref": baseline, "repo": {"full_name": REPO}},
                                "head": {"ref": "loopwork/org+app-9-3.1-r1", "repo": {"full_name": REPO}},
                            }
                        ]
                    else:
                        pr_list = []
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", pr_list), stderr=b"")
                if ep.startswith(f"repos/{REPO}/compare/main..."):
                    target_sha = ep.split("...", 1)[1]
                    if target_sha in {anchor, m1}:
                        payload = {"status": "identical" if target_sha == m1 else "behind", "ahead_by": 0, "total_commits": 0, "commits": []}
                    else:
                        payload = {"status": "diverged", "ahead_by": 1, "total_commits": 1, "commits": [{"sha": target_sha}]}
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", payload), stderr=b"")
                raise AssertionError(f"unexpected gh baseline call: {ep}")

            client = CliHttpClient("github", "github.com", pinned_token="ghp_x", runner=_runner, base_env={}, retry_sleep=lambda _: None)
            res = inspect_github_baseline_integrity(
                client, REPO, baseline, anchor_sha=anchor, expected_landed_commits=(s1, v_fix), require_anchor=True
            )
            if not inject_priv:
                self.assertEqual(res["status"], "ok", res)
                self.assertEqual(res["unlinked_commits"], [])
            else:
                self.assertEqual(res["status"], "mismatch", res)
                self.assertTrue(any(u["sha"] == x_priv for u in res["unlinked_commits"]), res)

    def _assert_gitlab_fix_mr_exemption_and_private_push_rejection(self) -> None:
        anchor = _sha("gl-fix-anchor")
        s1 = _sha("gl-fix-s1")
        m1 = _sha("gl-fix-m1")
        v_fix = _sha("gl-fix-v")
        x_priv = _sha("gl-fix-x-priv")
        baseline = "loop/org+app-9"
        enc = "org%2Fapp"
        enc_bl = quote(baseline, safe="")

        for inject_priv in (False, True):
            commits = [
                {"id": s1, "parent_ids": [anchor]},
                {"id": m1, "parent_ids": [anchor]},
                {"id": v_fix, "parent_ids": [x_priv if inject_priv else s1, m1]},
            ]
            if inject_priv:
                commits.insert(1, {"id": x_priv, "parent_ids": [s1]})

            def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                _, ep, _ = _parse_api_cmd(cmd, kwargs.get("input"))
                if ep == f"projects/{enc}":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", {"id": 7, "default_branch": "main"}), stderr=b"")
                if ep == f"projects/{enc}/repository/branches/{enc_bl}":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", {"commit": {"id": v_fix}}), stderr=b"")
                if ep == f"projects/{enc}/repository/compare?from={anchor}&to={enc_bl}":
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", {"commit": {"id": v_fix}, "commits": commits}), stderr=b""
                    )
                if ep == f"projects/{enc}/repository/compare?from={enc_bl}&to={anchor}":
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", {"commits": []}), stderr=b""
                    )
                if ep.startswith(f"projects/{enc}/repository/commits/") and "/merge_requests" in ep:
                    sha = ep.split("/commits/", 1)[1].split("/merge_requests", 1)[0]
                    if sha in {s1, v_fix}:
                        mr_list = [
                            {
                                "iid": 10 if sha == s1 else 15,
                                "state": "merged",
                                "target_branch": baseline,
                                "source_project_id": 7,
                                "target_project_id": 7,
                            }
                        ]
                    else:
                        mr_list = []
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", mr_list), stderr=b"")
                if ep.startswith(f"projects/{enc}/repository/compare?from=main&to="):
                    target_sha = ep.split("&to=", 1)[1]
                    if target_sha in {anchor, m1}:
                        payload = {"commits": []}
                    else:
                        payload = {"commits": [{"id": target_sha}]}
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", payload), stderr=b"")
                if ep.startswith(f"projects/{enc}/repository/commits/"):
                    sha = ep.rsplit("/", 1)[1]
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", {"id": sha}), stderr=b"")
                raise AssertionError(f"unexpected gl baseline call: {ep}")

            client = CliHttpClient("gitlab", "gitlab.example.com", pinned_token="glpat-x", runner=_runner, base_env={}, retry_sleep=lambda _: None)
            res = inspect_gitlab_baseline_integrity(
                client, REPO, baseline, anchor_sha=anchor, expected_landed_commits=(s1, v_fix), require_anchor=True
            )
            if not inject_priv:
                self.assertEqual(res["status"], "ok", res)
                self.assertEqual(res["unlinked_commits"], [])
            else:
                self.assertEqual(res["status"], "mismatch", res)
                self.assertTrue(any(u["sha"] == x_priv for u in res["unlinked_commits"]), res)


if __name__ == "__main__":
    unittest.main()
