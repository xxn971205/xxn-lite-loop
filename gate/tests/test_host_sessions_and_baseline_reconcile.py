"""Tests for PR 2A: neutral HostSessionStore (H6/H9), Forge.inspect_baseline_integrity,
immutable baseline anchors, and all 5 non-skipped reconciliation checks + cmd_close worktree hard-gate."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from xxn_lite_loop import loop as loop_cli  # noqa: E402
from xxn_lite_loop.baseline_integrity import (  # noqa: E402
    BaselineAnchorStore,
    evaluate_issue_baseline_integrity,
)
from xxn_lite_loop.reconcile import evaluate_issue_worktrees, is_real_git_worktree, reconcile_issue  # noqa: E402
from xxn_lite_loop.engine import default_baseline_branch, fold_issue  # noqa: E402
from xxn_lite_loop.forge import HostSessionStore, UnavailableHostSessionStore  # noqa: E402
from xxn_lite_loop.forge_factory import build_cli_runtime, create_multi_repo_forge  # noqa: E402
from xxn_lite_loop.forge_github import GitHubForge, _normalize_pr  # noqa: E402
from xxn_lite_loop.forge_gitlab import GitLabForge, normalize_gitlab_mr  # noqa: E402
from xxn_lite_loop.forge_http import HttpApiResponse  # noqa: E402
from xxn_lite_loop.host_sessions import (  # noqa: E402
    ENV_HOST_SESSIONS,
    ENV_HOST_TERMINATE_CMD,
    FileHostSessionStore,
    is_readonly_h6_only,
    require_full_scheduling_host_store,
    resolve_host_session_store,
)
from xxn_lite_loop.schema import ValidationError, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402

OWNER = "alice"
REPO = "org/app"
SEC_REPO = "org/web"

VALID_DESIGN_MD = """# 测试需求

## 需求目标
目标

## 范围
### 做
- 项1
### 不做
- 无

## 验收标准
- AC-1 标准1

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |
| --- | --- | --- | --- | --- | --- |
| TE-1 | 场景1 | 步骤1 | 期望1 | 单测 | AC-1 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| --- | --- | --- | --- |
| S-1 | 交付 | 判定1 | org/app |

## 涉及仓库
- 主仓：org/app
"""


def _write_snapshot(
    path: Path,
    *,
    sessions: dict[str, Any] | None = None,
    trusted: Any = True,
    updated_at: str | None = None,
    max_age_seconds: Any = 300,
    version: Any = 1,
) -> None:
    if updated_at is None:
        updated_at = datetime.now(timezone.utc).isoformat()
    payload = {
        "v": version,
        "trusted": trusted,
        "updated_at": updated_at,
        "max_age_seconds": max_age_seconds,
        "sessions": {} if sessions is None else sessions,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _make_fake_http_runner(routes: dict[str, tuple[int, Any, dict[str, str] | None]]):
    """Build a CliHttpClient-compatible subprocess runner serving `GET` routes."""
    calls: list[list[str]] = []

    def _runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(list(cmd))
        endpoint = cmd[-1]
        if endpoint in routes:
            status, body_obj, extra_headers = routes[endpoint]
        else:
            status, body_obj, extra_headers = 404, {"message": f"Not Found: {endpoint}"}, {}
        hdr_lines = [f"HTTP/1.1 {status} Status"]
        for k, v in (extra_headers or {}).items():
            hdr_lines.append(f"{k}: {v}")
        body_text = json.dumps(body_obj, ensure_ascii=False)
        raw_stdout = ("\r\n".join(hdr_lines) + "\r\n\r\n" + body_text).encode("utf-8")
        return subprocess.CompletedProcess(cmd, 0 if 200 <= status < 300 else 1, stdout=raw_stdout, stderr=b"")

    return _runner, calls


class TestFileHostSessionStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.snap_path = self.root / "host-sessions.json"

    def test_protocol_conformance_and_readonly_h6_modes(self) -> None:
        store = FileHostSessionStore(self.snap_path)
        self.assertIsInstance(store, HostSessionStore)
        self.assertFalse(store.supports_termination)
        self.assertEqual(store.mode, "readonly_h6")
        self.assertTrue(is_readonly_h6_only(store))

        # 1) Missing file -> fail-closed untrusted
        snap_missing = store.query_sessions()
        self.assertFalse(snap_missing.trusted)
        self.assertEqual(snap_missing.sessions, {})
        self.assertIn("不存在", snap_missing.error)

        # 2) Valid trusted empty snapshot -> trusted=True, sessions={}
        _write_snapshot(self.snap_path, sessions={})
        store.refresh()
        snap_empty = store.query_sessions()
        self.assertTrue(snap_empty.trusted)
        self.assertEqual(snap_empty.sessions, {})

        # 3) Corrupted JSON / untrusted / stale / bad version -> fail-closed
        self.snap_path.write_text("{broken json", encoding="utf-8")
        store.refresh()
        self.assertFalse(store.query_sessions().trusted)

        _write_snapshot(self.snap_path, trusted=False)
        store.refresh()
        self.assertFalse(store.query_sessions().trusted)

        _write_snapshot(self.snap_path, version=2)
        store.refresh()
        self.assertFalse(store.query_sessions().trusted)

        stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
        _write_snapshot(self.snap_path, updated_at=stale_ts, max_age_seconds=300)
        store.refresh()
        snap_stale = store.query_sessions()
        self.assertFalse(snap_stale.trusted)
        self.assertIn("已过期", snap_stale.error)

        # 4) Active session in readonly H6 mode: terminate_session MUST return False and scheduling guard rejects
        fq = f"{REPO}#1:brief:3.1#1"
        _write_snapshot(self.snap_path, sessions={fq: {"state": "running", "turns": 5}})
        store.refresh()
        self.assertTrue(store.is_session_running_on_host(fq))
        self.assertFalse(store.terminate_session(fq))
        self.assertTrue(store.is_session_running_on_host(fq))
        with self.assertRaises(ValidationError) as ctx_err:
            require_full_scheduling_host_store(store, command="next")
        self.assertIn("只读 H6", str(ctx_err.exception))
        self.assertIn("H9", str(ctx_err.exception))

    def test_full_h6_h9_terminate_cmd_verifies_h6_exit(self) -> None:
        fq = f"{REPO}#1:brief:3.1#1"
        _write_snapshot(self.snap_path, sessions={fq: {"state": "running"}})
        received_payloads: list[dict[str, Any]] = []

        def _fake_runner(cmd: list[str], *, input_text: str, timeout: float) -> subprocess.CompletedProcess[str]:
            received_payloads.append(json.loads(input_text))
            # Bridge updates H6 snapshot to exited before exiting 0
            _write_snapshot(self.snap_path, sessions={fq: {"state": "exited", "exit_reason": "terminated"}})
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        store = FileHostSessionStore(self.snap_path, terminate_cmd=["neutral-host-bridge"], runner=_fake_runner)
        self.assertTrue(store.supports_termination)
        self.assertEqual(store.mode, "full_h6_h9")
        self.assertFalse(is_readonly_h6_only(store))
        require_full_scheduling_host_store(store, command="next")  # does not raise

        self.assertTrue(store.terminate_session(fq))
        self.assertEqual(received_payloads, [{"v": 1, "op": "terminate", "brief_key": fq}])
        self.assertFalse(store.is_session_running_on_host(fq))

        # If bridge exits 0 WITHOUT updating H6 (session still running), terminate_session MUST return False!
        _write_snapshot(self.snap_path, sessions={fq: {"state": "running"}})
        store.refresh()

        def _lying_runner(cmd: list[str], *, input_text: str, timeout: float) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        lying_store = FileHostSessionStore(self.snap_path, terminate_cmd=["lying-bridge"], runner=_lying_runner)
        self.assertFalse(lying_store.terminate_session(fq))

        # If bridge exits non-zero, terminate_session MUST return False!
        def _fail_runner(cmd: list[str], *, input_text: str, timeout: float) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="failed")

        fail_store = FileHostSessionStore(self.snap_path, terminate_cmd=["fail-bridge"], runner=_fail_runner)
        self.assertFalse(fail_store.terminate_session(fq))

    def test_host_sessions_protocol_has_zero_host_vendor_bindings(self) -> None:
        src = (REPO_ROOT / "src" / "xxn_lite_loop" / "host_sessions.py").read_text(encoding="utf-8").lower()
        for forbidden in ("t3_thread", "claude-code", "codex-cli", "antigravity", "cursor", "windsurf"):
            self.assertNotIn(forbidden, src, f"host_sessions.py must remain host-neutral (found {forbidden!r})")

    def test_resolve_host_session_store_precedence_and_fallback(self) -> None:
        args_none = loop_cli.build_parser().parse_args(["reconcile"])
        default_store = resolve_host_session_store(args_none, {}, env={}, home_dir=self.root)
        self.assertIsInstance(default_store, UnavailableHostSessionStore)

        # Env XXN_LOOP_HOST_SESSIONS without H9 -> readonly_h6
        ro_store = resolve_host_session_store(
            args_none,
            {},
            env={ENV_HOST_SESSIONS: str(self.snap_path)},
            home_dir=self.root,
        )
        self.assertIsInstance(ro_store, FileHostSessionStore)
        assert isinstance(ro_store, FileHostSessionStore)
        self.assertFalse(ro_store.supports_termination)

        # CLI flags with H9 -> full_h6_h9
        args_full = loop_cli.build_parser().parse_args(
            ["--host-sessions", str(self.snap_path), "--host-terminate-cmd", "my-bridge", "reconcile"]
        )
        full_store = resolve_host_session_store(args_full, {}, env={}, home_dir=self.root)
        self.assertIsInstance(full_store, FileHostSessionStore)
        assert isinstance(full_store, FileHostSessionStore)
        self.assertTrue(full_store.supports_termination)


class TestBaselineAnchorAndForgeIntegrity(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_baseline_anchor_store_is_immutable(self) -> None:
        store = BaselineAnchorStore(path=self.root / "state" / "baseline-anchors.json")
        anchor_a = "1" * 40
        anchor_b = "2" * 40
        sha, created = store.record_anchor_immutable(f"{REPO}#1", REPO, "loop/org+app-1", anchor_a)
        self.assertTrue(created)
        self.assertEqual(sha, anchor_a)
        self.assertEqual(store.get_anchor(f"{REPO}#1", REPO, baseline_branch="loop/org+app-1"), anchor_a)

        # Idempotent repeat with same SHA
        sha2, created2 = store.record_anchor_immutable(f"{REPO}#1", REPO, "loop/org+app-1", anchor_a)
        self.assertFalse(created2)
        self.assertEqual(sha2, anchor_a)

        # Conflicting SHA raises ValueError (immutable protection)
        with self.assertRaises(ValueError):
            store.record_anchor_immutable(f"{REPO}#1", REPO, "loop/org+app-1", anchor_b)

    def test_github_inspect_baseline_integrity_merge_squash_rebase_unlinked_truncated_missing(self) -> None:
        baseline = "loop/org+app-1"
        anchor = "a" * 40
        c_merge = "b" * 40
        c_squash = "c" * 40
        c_private = "d" * 40
        c_missing = "e" * 40

        # _normalize_pr preserves merge_commit_sha
        norm = _normalize_pr(
            REPO,
            {
                "number": 10,
                "state": "closed",
                "merged": True,
                "merged_at": "2026-01-01T00:00:00Z",
                "merge_commit_sha": c_merge,
                "head": {"sha": "1" * 40, "ref": "loopwork/org+app-1-3.1-r1"},
                "base": {"ref": baseline},
            },
        )
        self.assertEqual(norm["merge_commit_sha"], c_merge)

        # 1) Clean merge + squash commits via merged PRs to baseline -> status="ok"
        routes_ok = {
            f"repos/{REPO}/compare/{anchor}...loop%2Forg%2Bapp-1": (
                200,
                {"status": "ahead", "total_commits": 2, "commits": [{"sha": c_merge}, {"sha": c_squash}]},
                {},
            ),
            f"repos/{REPO}/commits/{c_merge}/pulls?per_page=100": (
                200,
                [{"number": 10, "merged_at": "2026-01-01T00:00:00Z", "base": {"ref": baseline, "repo": {"full_name": REPO}}}],
                {},
            ),
            f"repos/{REPO}/commits/{c_squash}/pulls?per_page=100": (
                200,
                [{"number": 11, "merged_at": "2026-01-01T00:05:00Z", "base": {"ref": baseline, "repo": {"full_name": REPO}}}],
                {},
            ),
        }
        runner_ok, _ = _make_fake_http_runner(routes_ok)
        gh_ok = GitHubForge(owner=OWNER, pinned_token="tok", runner=runner_ok)
        res_ok = gh_ok.inspect_baseline_integrity(REPO, baseline, anchor_sha=anchor, expected_commits=(c_merge, c_squash))
        self.assertEqual(res_ok["status"], "ok")
        self.assertFalse(res_ok["truncated"])
        self.assertEqual(res_ok["unlinked_commits"], [])
        self.assertEqual(res_ok["missing_expected_commits"], [])

        # 2) Missing anchor_sha -> unavailable (fail-closed, never uses default_branch)
        res_no_anchor = gh_ok.inspect_baseline_integrity(REPO, baseline, anchor_sha=None)
        self.assertEqual(res_no_anchor["status"], "unavailable")

        # 3) Private direct push + missing expected commit + compare truncation -> mismatch
        routes_bad = {
            f"repos/{REPO}/compare/{anchor}...loop%2Forg%2Bapp-1": (
                200,
                {"status": "ahead", "total_commits": 300, "commits": [{"sha": c_private}]},
                {},
            ),
            f"repos/{REPO}/commits/{c_private}/pulls?per_page=100": (200, [], {}),
            f"repos/{REPO}/commits/{c_missing}": (404, {"message": "No commit found"}, {}),
        }
        runner_bad, _ = _make_fake_http_runner(routes_bad)
        gh_bad = GitHubForge(owner=OWNER, pinned_token="tok", runner=runner_bad)
        res_bad = gh_bad.inspect_baseline_integrity(REPO, baseline, anchor_sha=anchor, expected_commits=(c_missing,))
        self.assertEqual(res_bad["status"], "mismatch")
        self.assertTrue(res_bad["truncated"])
        self.assertEqual([u["sha"] for u in res_bad["unlinked_commits"]], [c_private])
        self.assertEqual(res_bad["missing_expected_commits"], [c_missing])

        # 4) Diverged / force-pushed baseline relative to immutable anchor -> mismatch
        routes_div = {
            f"repos/{REPO}/compare/{anchor}...loop%2Forg%2Bapp-1": (
                200,
                {"status": "diverged", "total_commits": 0, "commits": []},
                {},
            ),
        }
        runner_div, _ = _make_fake_http_runner(routes_div)
        gh_div = GitHubForge(owner=OWNER, pinned_token="tok", runner=runner_div)
        res_div = gh_div.inspect_baseline_integrity(REPO, baseline, anchor_sha=anchor)
        self.assertEqual(res_div["status"], "mismatch")
        self.assertTrue(any("diverged" in u["reason"] for u in res_div["unlinked_commits"]))

    def test_gitlab_inspect_baseline_integrity_and_multi_repo_routing(self) -> None:
        baseline = "loop/org+app-1"
        anchor = "a" * 40
        c_sq = "b" * 40
        c_priv = "d" * 40

        norm_mr = normalize_gitlab_mr(
            REPO,
            {
                "iid": 7,
                "state": "merged",
                "sha": "1" * 40,
                "merge_commit_sha": "2" * 40,
                "squash_commit_sha": c_sq,
                "source_branch": "loopwork/org+app-1-3.1-r1",
                "target_branch": baseline,
                "merged_at": "2026-01-01T00:00:00Z",
            },
        )
        self.assertEqual(norm_mr["merge_commit_sha"], "2" * 40)
        self.assertEqual(norm_mr["squash_commit_sha"], c_sq)

        enc = "org%2Fapp"
        routes = {
            f"projects/{enc}/repository/compare?from={anchor}&to=loop%2Forg%2Bapp-1": (
                200,
                {"commits": [{"id": c_sq}, {"id": c_priv}], "compare_timeout": False},
                {},
            ),
            f"projects/{enc}/repository/commits/{c_sq}/merge_requests?per_page=100": (
                200,
                [{"iid": 7, "state": "merged", "target_branch": baseline, "source_project_id": 1, "target_project_id": 1}],
                {},
            ),
            f"projects/{enc}/repository/commits/{c_priv}/merge_requests?per_page=100": (200, [], {}),
        }
        runner, _ = _make_fake_http_runner(routes)
        gl = GitLabForge(owner=OWNER, pinned_token="tok", runner=runner)
        res = gl.inspect_baseline_integrity(REPO, baseline, anchor_sha=anchor, expected_commits=(c_sq,))
        self.assertEqual(res["status"], "mismatch")
        self.assertEqual([u["sha"] for u in res["unlinked_commits"]], [c_priv])
        self.assertEqual(res["pr_commits_verified"], [c_sq])

        # MultiRepoForge routes inspect_baseline_integrity to matching repo adapter
        router, _ = create_multi_repo_forge(
            {"owner": OWNER, "repos": [REPO], "repos_config": {REPO: {"forge": "gitlab", "host": "gitlab.com"}}},
            default_forge="gitlab",
            runner=runner,
            base_env={"GITLAB_TOKEN": "tok"},
        )
        routed = router.inspect_baseline_integrity(REPO, baseline, anchor_sha=anchor, expected_commits=(c_sq,))
        self.assertEqual(routed["status"], "mismatch")
        self.assertEqual([u["sha"] for u in routed["unlinked_commits"]], [c_priv])


class TestFiveCheckReconcileAndCloseHardGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / ".xxn-loop"
        for role in ("搭档", "调度", "巡检", "跟进"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / ".fake-forge.json"
        self.config_path = self.root / ".loop-config.json"
        self.config = {"owner": OWNER, "repos": [REPO], "patrol_grace_seconds": 0}
        self.config_path.write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")
        self.wl = JsonlWriteLogStore(fallback_dir=self.root)
        FakeForge(self.store_path)

    def _run_cli(
        self,
        argv: list[str],
        *,
        cwd: Path,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        env_patch = {"XXN_LOOP_HOME": str(self.home), **(extra_env or {})}
        out_buf, err_buf = io.StringIO(), io.StringIO()
        prev_cwd = os.getcwd()
        with mock.patch.dict(os.environ, env_patch, clear=False):
            os.chdir(cwd)
            try:
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    rc = loop_cli.main(["--store", str(self.store_path), "--config", str(self.config_path), *argv])
            finally:
                os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def _create_issue_with_stage31(self, title: str = "Reconcile5") -> tuple[str, dict[str, Any]]:
        dfile = self.root / "design.md"
        dfile.write_text(VALID_DESIGN_MD, encoding="utf-8")
        rc, out, err = self._run_cli(["new", "--repo", REPO, "--title", title, "--file", str(dfile)], cwd=self.home / "roles" / "搭档")
        self.assertEqual(rc, 0, err)
        issue_ref = json.loads(out)["issue"]
        rc, _, err = self._run_cli(["design", "--issue", issue_ref, "--file", str(dfile)], cwd=self.home / "roles" / "搭档")
        self.assertEqual(rc, 0, err)

        plan_file = self.root / "plan.md"
        plan_file.write_text(
            "---\nversion: 1\nstages:\n  - id: \"3.1\"\n    name: \"交付\"\n    task: \"实现交付项\"\n    done_when:\n      - \"判定1\"\ngates:\n  进入阶段交付: 自动\nconfirm:\n  确认开工: 关\n  合并进基线: 关\nretro: false\n---\n路线",
            encoding="utf-8",
        )
        rc, _, err = self._run_cli(["record", "plan", "--issue", issue_ref, "--file", str(plan_file)], cwd=self.home / "roles" / "搭档")
        self.assertEqual(rc, 0, err)
        run_file = self.root / "run.md"
        run_file.write_text("---\nstate: on\n---\n开工", encoding="utf-8")
        rc, _, err = self._run_cli(["record", "run", "--issue", issue_ref, "--file", str(run_file)], cwd=self.home / "roles" / "搭档")
        self.assertEqual(rc, 0, err)

        for _ in range(4):
            rc, out_n, err_n = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=self.home / "roles" / "调度")
            self.assertEqual(rc, 0, err_n)
            act = json.loads(out_n)["actions"][0]
            if act["type"] == "记确认（自动通过）":
                rc, _, err_c = self._run_cli(["record", "confirm", "--action", act["key"]], cwd=self.home / "roles" / "调度")
                self.assertEqual(rc, 0, err_c)
                continue
            self.assertEqual(act["type"], "开会话", act)
            rc, out_b, err_b = self._run_cli(["brief", "--action", act["key"]], cwd=self.home / "roles" / "调度")
            self.assertEqual(rc, 0, err_b)
            return issue_ref, json.loads(out_b)
        raise AssertionError("failed to reach open brief action")

    def test_cmd_reconcile_enables_host_baseline_and_worktree_checks(self) -> None:
        issue_ref, b1 = self._create_issue_with_stage31("AllFiveChecks")
        forge = FakeForge(self.store_path)

        # Clean baseline -> all 5 checks PASS (none skipped)
        rc, out, err = self._run_cli(["reconcile", "--issue", issue_ref], cwd=self.home / "roles" / "跟进")
        self.assertEqual(rc, 0, err)
        rep = json.loads(out)["issues"][0]
        self.assertTrue(rep["ok"])
        self.assertEqual(
            rep["checks"],
            {
                "write_log": "pass",
                "body_hash": "pass",
                "host_contradiction": "pass",
                "baseline_commits": "pass",
                "worktrees": "pass",
            },
        )

        # Inject host contradiction (ghost running session without brief) -> host_contradiction fails!
        forge.set_session(f"{issue_ref}:brief:9.9#1", state="running")
        rc_h, out_h, _ = self._run_cli(["reconcile", "--issue", issue_ref], cwd=self.home / "roles" / "跟进")
        self.assertEqual(rc_h, 1)
        rep_h = json.loads(out_h)["issues"][0]
        self.assertEqual(rep_h["checks"]["host_contradiction"], "fail")
        forge.delete_session(f"{issue_ref}:brief:9.9#1")

        # Inject private direct push on baseline -> baseline_commits fails!
        iss = forge.get_issue(issue_ref)
        baseline = default_baseline_branch(iss)
        forge.data["repos"][REPO]["baselines"] = {
            baseline: {"commits": [{"sha": "f" * 40, "merged_pr": None}]}
        }
        forge.save()
        rc_b, out_b, _ = self._run_cli(["reconcile", "--issue", issue_ref], cwd=self.home / "roles" / "跟进")
        self.assertEqual(rc_b, 1)
        rep_b = json.loads(out_b)["issues"][0]
        self.assertEqual(rep_b["checks"]["baseline_commits"], "fail")
        self.assertTrue(any(m["category"] == "baseline_commits" for m in rep_b["mismatches"]))

        # Inject missing anchor_sha with require_anchor -> baseline_commits unavailable & report.ok=False
        forge.data["repos"][REPO]["baselines"] = {baseline: {"require_anchor": True}}
        forge.save()
        rc_a, out_a, _ = self._run_cli(["reconcile", "--issue", issue_ref], cwd=self.home / "roles" / "跟进")
        self.assertEqual(rc_a, 1)
        rep_a = json.loads(out_a)["issues"][0]
        self.assertEqual(rep_a["checks"]["baseline_commits"], "unavailable")
        self.assertFalse(rep_a["ok"])

        # Clear baseline fault; test worktree rules: plain empty dir MUST NOT false-flag!
        forge.data["repos"][REPO].pop("baselines", None)
        forge.save()
        wd = Path(b1["workdir"].replace("~", str(self.home.parent), 1)) if b1["workdir"].startswith("~") else Path(b1["workdir"])
        # Active running worktree with real `.git` is allowed
        wd_real = self.home / "work" / "org+app-1" / "3.1#1"
        wd_real.mkdir(parents=True, exist_ok=True)
        (wd_real / ".git").write_text("gitdir: /tmp/fake-git\n", encoding="utf-8")
        rc_act, out_act, err_act = self._run_cli(["reconcile", "--issue", issue_ref], cwd=self.home / "roles" / "跟进")
        self.assertEqual(rc_act, 0, err_act)
        self.assertEqual(json.loads(out_act)["issues"][0]["checks"]["worktrees"], "pass")

        # Plain non-git leftover dir under another attempt MUST NOT false-flag
        plain_dir = self.home / "work" / "org+app-1" / "9.9#1"
        plain_dir.mkdir(parents=True, exist_ok=True)
        self.assertFalse(is_real_git_worktree(plain_dir))
        rc_p, out_p, err_p = self._run_cli(["reconcile", "--issue", issue_ref], cwd=self.home / "roles" / "跟进")
        self.assertEqual(rc_p, 0, err_p)
        self.assertEqual(json.loads(out_p)["issues"][0]["checks"]["worktrees"], "pass")

        # Orphan real `.git` worktree MUST fail!
        (plain_dir / ".git").write_text("gitdir: /tmp/orphan\n", encoding="utf-8")
        rc_o, out_o, _ = self._run_cli(["reconcile", "--issue", issue_ref], cwd=self.home / "roles" / "跟进")
        self.assertEqual(rc_o, 1)
        self.assertEqual(json.loads(out_o)["issues"][0]["checks"]["worktrees"], "fail")

    def test_worktrees_handover_protection_and_cmd_close_mark_ended_hard_gate(self) -> None:
        issue_ref, b1 = self._create_issue_with_stage31("CloseGate")
        wt_dir = self.home / "work" / "org+app-1" / "3.1#1"
        wt_dir.mkdir(parents=True, exist_ok=True)
        (wt_dir / ".git").write_text("gitdir: /tmp/wt\n", encoding="utf-8")

        # 1) Stop session via patrol(上下文过长) -> handover transition state: worktree is STILL protected!
        pat_file = self.root / "pat.md"
        pat_file.write_text("---\nfinding: 上下文过长\ntarget: brief:3.1#1\nevidence: \"75%\"\n---\n换新", encoding="utf-8")
        rc, _, err = self._run_cli(["record", "patrol", "--issue", issue_ref, "--stage", "3.1", "--attempt", "1", "--file", str(pat_file)], cwd=self.home / "roles" / "巡检")
        self.assertEqual(rc, 0, err)
        rc, out_n, _ = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=self.home / "roles" / "调度")
        stop_act = json.loads(out_n)["actions"][0]
        self.assertEqual(stop_act["type"], "结束会话")
        rc, _, err = self._run_cli(["stop", "--action", stop_act["key"]], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc, 0, err)

        # In handover transition (stopped latest attempt, unit not done, no attempt #2 yet) -> worktrees PASS!
        rc_tr, out_tr, err_tr = self._run_cli(["reconcile", "--issue", issue_ref], cwd=self.home / "roles" / "跟进")
        self.assertEqual(rc_tr, 0, err_tr)
        self.assertEqual(json.loads(out_tr)["issues"][0]["checks"]["worktrees"], "pass")

        # 2) Close issue (放弃) -> advance to close_issue -> advance to label_done (mark_ended) ->
        #    leftover `.git` worktree MUST block `label_done` with 对账不符!
        rc, _, err = self._run_cli(
            ["close", "--issue", issue_ref, "--result", "放弃", "--reason", "测试收尾清理守卫"],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc, 0, err)
        rc, out_n2, _ = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=self.home / "roles" / "调度")
        act_close_issue = json.loads(out_n2)["actions"][0]
        self.assertEqual(act_close_issue["step"], "close_issue")
        # Remove wt briefly? No: close_issue step runs reconcile_issue with check_worktrees=True too;
        # while in 收尾中, non-retro unit 3.1#1 is flagged! Verify close_issue / label_done hard-gate blocks!
        rc_blk, out_blk, err_blk = self._run_cli(["close", "--action", act_close_issue["key"]], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_blk, 0, err_blk)
        blk_data = json.loads(out_blk)
        self.assertEqual(blk_data["status"], "对账不符", blk_data)
        self.assertFalse(blk_data["closed"])
        self.assertTrue(any(m["category"] == "worktrees" for m in blk_data["mismatches"]))

        # Void reconcile-mismatch bell, clean wt for close_issue, re-create wt right before label_done -> label_done blocks!
        forge = FakeForge(self.store_path)
        bell_cid = [c["id"] for c in forge.get_issue(issue_ref)["comments"] if "bell:reconcile-mismatch:" in c["body"]][-1]
        rc, _, err = self._run_cli(
            ["void", "--issue", issue_ref, "--comment", str(bell_cid), "--reason", "已清理残留"],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc, 0, err)
        (wt_dir / ".git").unlink()

        rc, out_n3, _ = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=self.home / "roles" / "调度")
        act_ci = json.loads(out_n3)["actions"][0]
        self.assertEqual(act_ci["step"], "close_issue")
        rc, out_ci, err_ci = self._run_cli(["close", "--action", act_ci["key"]], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc, 0, err_ci)
        self.assertEqual(json.loads(out_ci)["status"], "新记")

        # Now next emits label_done (mark_ended). Re-plant `.git` worktree -> MUST block label_done!
        (wt_dir / ".git").write_text("gitdir: /tmp/wt-leftover\n", encoding="utf-8")
        rc, out_n4, _ = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=self.home / "roles" / "调度")
        act_done = json.loads(out_n4)["actions"][0]
        self.assertEqual(act_done["step"], "label_done")
        rc, out_ld, err_ld = self._run_cli(["close", "--action", act_done["key"]], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc, 0, err_ld)
        ld_data = json.loads(out_ld)
        self.assertEqual(ld_data["status"], "对账不符", ld_data)
        self.assertNotIn("loop:已结束", FakeForge(self.store_path).get_issue(issue_ref)["labels"])

        # Clean worktree + void bell -> label_done succeeds -> loop:已结束 added!
        bell_cid2 = [c["id"] for c in FakeForge(self.store_path).get_issue(issue_ref)["comments"] if "bell:reconcile-mismatch:" in c["body"]][-1]
        rc, _, err = self._run_cli(
            ["void", "--issue", issue_ref, "--comment", str(bell_cid2), "--reason", "二次清理"],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc, 0, err)
        (wt_dir / ".git").unlink()
        rc, out_n5, _ = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=self.home / "roles" / "调度")
        act_done2 = json.loads(out_n5)["actions"][0]
        rc, out_ld2, err_ld2 = self._run_cli(["close", "--action", act_done2["key"]], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc, 0, err_ld2)
        self.assertEqual(json.loads(out_ld2)["status"], "新记")
        self.assertIn("loop:已结束", FakeForge(self.store_path).get_issue(issue_ref)["labels"])

        # Explicit `reconcile --issue` still detects leftover worktrees even AFTER loop:已结束!
        (wt_dir / ".git").write_text("gitdir: /tmp/wt-after-end\n", encoding="utf-8")
        rc_end, out_end, _ = self._run_cli(["reconcile", "--issue", issue_ref], cwd=self.home / "roles" / "搭档")
        self.assertEqual(rc_end, 1)
        self.assertEqual(json.loads(out_end)["issues"][0]["checks"]["worktrees"], "fail")

    def test_readonly_h6_refuses_next_and_brief_but_allows_reconcile(self) -> None:
        snap_path = self.root / "ro-host-sessions.json"
        _write_snapshot(snap_path, sessions={})
        ro_store = FileHostSessionStore(snap_path)
        self.assertTrue(is_readonly_h6_only(ro_store))
        with self.assertRaises(ValidationError):
            require_full_scheduling_host_store(ro_store, command="next")
        with self.assertRaises(ValidationError):
            require_full_scheduling_host_store(ro_store, command="brief")

        # Real-forge CLI runtime wiring with XXN_LOOP_HOST_SESSIONS (no H9) -> FileHostSessionStore(readonly_h6)
        args = loop_cli.build_parser().parse_args(["--forge", "github", "reconcile"])
        fake_runner, _ = _make_fake_http_runner({"user": (200, {"login": OWNER}, {})})
        rt = build_cli_runtime(
            args,
            env={
                "XXN_LOOP_HOME": str(self.home),
                "GH_TOKEN": "tok",
                ENV_HOST_SESSIONS: str(snap_path),
            },
            cwd=self.root,
            runner=fake_runner,
        )
        self.assertIsInstance(rt.host_store, FileHostSessionStore)
        assert isinstance(rt.host_store, FileHostSessionStore)
        self.assertFalse(rt.host_store.supports_termination)
        self.assertEqual(rt.host_store.mode, "readonly_h6")

        # With H9 env configured -> full_h6_h9
        rt_full = build_cli_runtime(
            args,
            env={
                "XXN_LOOP_HOME": str(self.home),
                "GH_TOKEN": "tok",
                ENV_HOST_SESSIONS: str(snap_path),
                ENV_HOST_TERMINATE_CMD: "neutral-bridge",
            },
            cwd=self.root,
            runner=fake_runner,
        )
        self.assertIsInstance(rt_full.host_store, FileHostSessionStore)
        assert isinstance(rt_full.host_store, FileHostSessionStore)
        self.assertTrue(rt_full.host_store.supports_termination)


if __name__ == "__main__":
    unittest.main()
