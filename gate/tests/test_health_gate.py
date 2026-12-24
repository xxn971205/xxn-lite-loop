"""Comprehensive unit tests for gate/health_gate.py, policy/health-check.json, and docs/testing-health-standard.md."""

from __future__ import annotations

import ast
import datetime as dt
import functools
import http.server
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from gate import health_gate
from gate.tests.claim_git_helpers import GIT_COMMAND, IGNORE_GIT_MAINTENANCE, disable_auto_maintenance
from xxn_lite_loop.design_validate import check_no_host_call_table
from xxn_lite_loop.skills_catalog import check_no_host_or_model_binding


def _git(cwd: Path, *args: str) -> str:
    env = os.environ.copy()
    env["GIT_AUTHOR_NAME"] = "Test Bot"
    env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    env["GIT_COMMITTER_NAME"] = "Test Bot"
    env["GIT_COMMITTER_EMAIL"] = "test@example.com"
    proc = subprocess.run(
        [*GIT_COMMAND, *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout.strip()


def _base_policy(
    sha: str,
    *,
    last_issue: int = 157,
    ruling_comment_id: str = "7664722668",
    max_prs: int = 25,
    macos_s: int = 420,
    windows_s: int = 540,
    last_ms: str = "v4.0",
    next_ms: str = "v4.1",
    waiver: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "lastCheckedSha": sha,
        "lastCheckedDate": "2026-12-13",
        "lastCheckedIssue": last_issue,
        "lastCheckedMilestone": last_ms,
        "nextRequiredMilestone": next_ms,
        "rulingCommentId": ruling_comment_id,
        "thresholds": {
            "maxPrsSinceLastCheck": max_prs,
            "ciFastWarnSeconds": {"macos": macos_s, "windows": windows_s},
        },
        "waiver": waiver,
    }


def _sample_waiver(
    *,
    ruling_issue: int = 180,
    ruling_comment_id: str = "9001",
    target_issue: int = 180,
    milestone: str = "v4.1",
    triggers: list[str] | None = None,
    reason: str = "紧急修复先放行",
    expires_at: str = "2026-12-20",
) -> dict[str, Any]:
    return {
        "rulingIssue": ruling_issue,
        "rulingCommentId": ruling_comment_id,
        "targetIssue": target_issue,
        "milestone": milestone,
        "triggers": list(triggers or ["cadence_prs", "cadence_milestone"]),
        "reason": reason,
        "expiresAt": expires_at,
    }


class _LocalGitHubServer:
    """In-process stdlib HTTP server simulating GitHub REST API routes."""

    def __init__(self, routes: dict[str, tuple[int, Any, dict[str, str]] | tuple[int, Any]]) -> None:
        self.routes = routes
        self.calls: list[str] = []
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parent.calls.append(self.path)
                entry = parent.routes.get(self.path)
                if entry is None:
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"message": f"Not Found: {self.path}"}).encode("utf-8"))
                    return
                if len(entry) == 3:
                    status, body, extra_headers = entry
                else:
                    status, body = entry
                    extra_headers = {}
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                for k, v in extra_headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode("utf-8"))

            def log_message(self, format: str, *args: Any) -> None:
                return None

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)

    def __enter__(self) -> "_LocalGitHubServer":
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


@contextmanager
def _fixed_repo_server(work: Path, head: str) -> Iterator[_LocalGitHubServer]:
    """Only HTTP responses vary in these matrices. Recheck the real checkout on exit."""
    with _LocalGitHubServer({}) as srv:
        with mock.patch.object(health_gate, "_run_git", functools.cache(health_gate._run_git)):
            yield srv
    if _git(work, "rev-parse", "HEAD") != head or _git(work, "status", "--porcelain"):
        raise AssertionError("read-only matrix changed the fixture checkout")


def _ruling_comment_obj(
    *,
    repo: str = "xxn971205/xxn-lite-loop",
    issue: int = 157,
    comment_id: int = 7664722668,
    login: str = "xxn971205",
    assoc: str = "OWNER",
    body: str | None = None,
    allow_relax: bool = False,
) -> dict[str, Any]:
    if body is None:
        meta: dict[str, Any] = {"kind": "ruling", "decisions": ["D1"]}
        if allow_relax:
            meta["allow_threshold_relax"] = True
        body = f"<!-- lh:v1 {json.dumps(meta)} -->\n总镖头裁决：批准本项变更。"
    return {
        "id": comment_id,
        "issue_url": f"https://api.github.com/repos/{repo}/issues/{issue}",
        "user": {"login": login},
        "author_association": assoc,
        "body": body,
    }


def _fast_jobs_payload(
    *,
    mac_seconds: int = 200,
    win_seconds: int = 350,
    ci_result_conclusion: str = "success",
    include_mac: bool = True,
    include_win: bool = True,
) -> dict[str, Any]:
    base_time = dt.datetime(2026, 12, 13, 4, 0, 0, tzinfo=dt.timezone.utc)
    jobs: list[dict[str, Any]] = [
        {
            "name": "CI Result",
            "status": "completed",
            "conclusion": ci_result_conclusion,
            "steps": [],
        }
    ]
    if include_mac:
        jobs.append(
            {
                "name": "Fast Gate (macos-latest)",
                "status": "completed",
                "conclusion": "success",
                "steps": [
                    {
                        "name": "Run fast gate",
                        "status": "completed",
                        "conclusion": "success",
                        "started_at": base_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "completed_at": (base_time + dt.timedelta(seconds=mac_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                ],
            }
        )
    if include_win:
        jobs.append(
            {
                "name": "Fast Gate (windows-latest)",
                "status": "completed",
                "conclusion": "success",
                "steps": [
                    {
                        "name": "Run fast gate",
                        "status": "completed",
                        "conclusion": "success",
                        "started_at": base_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "completed_at": (base_time + dt.timedelta(seconds=win_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                ],
            }
        )
    return {"total_count": len(jobs), "jobs": jobs}


@functools.cache
def _empty_repo_template() -> Path:
    tmp = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory()))
    unittest.addModuleCleanup(_empty_repo_template.cache_clear)
    bare = tmp / "origin.git"
    work = tmp / "work"
    _git(tmp, "init", "--bare", str(bare))
    _git(tmp, "init", "-b", "main", str(work))
    disable_auto_maintenance(work)
    disable_auto_maintenance(bare)
    return tmp


def _init_repo_with_origin(tmp: Path) -> tuple[Path, Path]:
    template = _empty_repo_template()
    bare, work = tmp / "origin.git", tmp / "work"
    shutil.copytree(template / "origin.git", bare, ignore=IGNORE_GIT_MAINTENANCE)
    shutil.copytree(template / "work", work, ignore=IGNORE_GIT_MAINTENANCE)
    _git(work, "remote", "add", "origin", str(bare))
    return work, bare


def _commit_files(work: Path, files: dict[str, str | None], message: str) -> str:
    for rel, content in files.items():
        path = work / rel
        if content is None:
            if path.exists():
                path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", message)
    return _git(work, "rev-parse", "HEAD")


class TestPolicySchemaAndBoundaries(unittest.TestCase):
    def test_health_standard_requires_state_and_method_reviews(self) -> None:
        rows = (REPO_ROOT / "docs/testing-health-standard.md").read_text(encoding="utf-8").splitlines()
        for dimension, required in (
            (1, ("近 25 PR", "返工热点", "跨模块共改簇", "单一事实源", "JSON/台账契约保持兼容")),
            (4, ("字符预算", "单行可读上限", "只删已代码硬化重复描述", "严禁无对照盲删")),
        ):
            with self.subTest(dimension=dimension):
                row, = (line for line in rows if line.startswith(f"| {dimension}. "))
                for term in required:
                    self.assertIn(term, row)

    def test_real_repo_policy_passes_strict_schema(self) -> None:
        raw = (REPO_ROOT / "policy" / "health-check.json").read_text(encoding="utf-8")
        policy = health_gate.parse_policy_json(raw)
        self.assertEqual(policy["schemaVersion"], 1)
        thresholds = policy["thresholds"]
        self.assertEqual(set(thresholds.keys()), {"maxPrsSinceLastCheck", "ciFastWarnSeconds"})
        self.assertGreaterEqual(thresholds["maxPrsSinceLastCheck"], 1)
        ci_fast = thresholds["ciFastWarnSeconds"]
        self.assertEqual(set(ci_fast.keys()), {"macos", "windows"})
        self.assertGreaterEqual(ci_fast["macos"], 1)
        self.assertLessEqual(ci_fast["macos"], 420)
        self.assertGreaterEqual(ci_fast["windows"], 1)
        self.assertLessEqual(ci_fast["windows"], 540)

    def test_rejects_extra_keys_duplicate_keys_booleans_and_loc_thresholds(self) -> None:
        valid_sha = "a" * 40
        valid_text = json.dumps(_base_policy(valid_sha))
        self.assertEqual(health_gate.parse_policy_json(valid_text)["schemaVersion"], 1)

        # Duplicate JSON key
        dup_json = '{"schemaVersion": 1, "schemaVersion": 1}'
        with self.assertRaises(health_gate.PolicyError):
            health_gate.parse_policy_json(dup_json)

        # NaN / Infinity
        with self.assertRaises(health_gate.PolicyError):
            health_gate.parse_policy_json(valid_text.replace("420", "NaN"))

        bad_mutations: list[tuple[str, Any]] = [
            ("extra top-level key", lambda d: d.__setitem__("extra", 1)),
            ("missing top-level key", lambda d: d.pop("rulingCommentId")),
            ("loc in thresholds", lambda d: d["thresholds"].__setitem__("loc", 1200)),
            ("testToProdRatio in thresholds", lambda d: d["thresholds"].__setitem__("testToProdRatio", 1.5)),
            ("extra ciFastWarnSeconds key", lambda d: d["thresholds"]["ciFastWarnSeconds"].__setitem__("linux", 300)),
            ("bool masquerading as int", lambda d: d["thresholds"].__setitem__("maxPrsSinceLastCheck", True)),
            ("bool schemaVersion", lambda d: d.__setitem__("schemaVersion", True)),
            ("string int threshold", lambda d: d["thresholds"].__setitem__("maxPrsSinceLastCheck", "25")),
            ("zero threshold", lambda d: d["thresholds"]["ciFastWarnSeconds"].__setitem__("macos", 0)),
            ("short sha", lambda d: d.__setitem__("lastCheckedSha", "abc123")),
            ("uppercase sha", lambda d: d.__setitem__("lastCheckedSha", "A" * 40)),
            ("invalid calendar date", lambda d: d.__setitem__("lastCheckedDate", "2026-02-30")),
            ("next milestone <= last", lambda d: d.__setitem__("nextRequiredMilestone", "v4.0")),
            ("milestone leading zero", lambda d: d.__setitem__("nextRequiredMilestone", "v04.1")),
            ("non-digit rulingCommentId", lambda d: d.__setitem__("rulingCommentId", "abc")),
            ("extra waiver key", lambda d: d.__setitem__("waiver", {**_sample_waiver(), "extra": 1})),
            ("duplicate waiver triggers", lambda d: d.__setitem__("waiver", _sample_waiver(triggers=["fast_macos", "fast_macos"]))),
            ("invalid waiver trigger", lambda d: d.__setitem__("waiver", _sample_waiver(triggers=["loc"]))),
            ("empty waiver triggers", lambda d: d.__setitem__("waiver", {**_sample_waiver(), "triggers": []})),
            ("blank waiver reason", lambda d: d.__setitem__("waiver", _sample_waiver(reason="   "))),
        ]
        for label, mutate in bad_mutations:
            with self.subTest(case=label):
                data = _base_policy(valid_sha)
                mutate(data)
                with self.assertRaises(health_gate.PolicyError):
                    health_gate.validate_policy_dict(data)

    def test_trigger_boundaries_prs_milestones_and_dual_platform_ms(self) -> None:
        policy = _base_policy("a" * 40, last_ms="v4.2", next_ms="v4.10", max_prs=25, macos_s=420, windows_s=540)

        # 24 PRs, v4.9 (< v4.10 by integer segments!), 1ms below both platform thresholds -> pass
        self.assertEqual(
            health_gate.evaluate_hard_triggers(
                policy,
                pr_count=24,
                milestone="v4.9",
                fast_ms={"macos": 419_999, "windows": 539_999},
            ),
            [],
        )

        # Exact boundary hit on all 4 signals
        self.assertEqual(
            health_gate.evaluate_hard_triggers(
                policy,
                pr_count=25,
                milestone="v4.10",
                fast_ms={"macos": 420_000, "windows": 540_000},
            ),
            ["cadence_prs", "cadence_milestone", "fast_macos", "fast_windows"],
        )

        # Integer milestone ordering: v4.10 > v4.2 and v5.0 > v4.10
        self.assertGreater(health_gate.parse_milestone("v4.10"), health_gate.parse_milestone("v4.2"))
        self.assertGreater(health_gate.parse_milestone("v5.0"), health_gate.parse_milestone("v4.10"))


class TestVerifyPolicyHardGate(unittest.TestCase):
    def _seed_protected_repo(self, work: Path) -> tuple[str, str]:
        s0 = _commit_files(work, {"README.md": "hello\n"}, "init")
        policy = _base_policy(s0)
        s1 = _commit_files(
            work,
            {
                "policy/health-check.json": json.dumps(policy, indent=2) + "\n",
                "gate/health_gate.py": (REPO_ROOT / "gate" / "health_gate.py").read_text(encoding="utf-8"),
                "docs/testing-health-standard.md": (REPO_ROOT / "docs" / "testing-health-standard.md").read_text(encoding="utf-8"),
            },
            "introduce health gate",
        )
        return s0, s1

    def test_ordinary_pr_and_workflow_dispatch_need_zero_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work, _ = _init_repo_with_origin(Path(tmp))
            _, s1 = self._seed_protected_repo(work)
            s2 = _commit_files(work, {"README.md": "ordinary change\n"}, "ordinary pr")

            # Passing a dead/unroutable API URL guarantees any unexpected network call would fail
            dead_client = health_gate.GitHubClient(api_base="http://127.0.0.1:1", timeout_s=0.2)
            rc_pr, payload_pr = health_gate.verify_policy(
                repo_root=work,
                repo="xxn971205/xxn-lite-loop",
                base_sha=s1,
                head_sha=s2,
                event="pull_request",
                client=dead_client,
            )
            self.assertEqual(rc_pr, 0, payload_pr)
            self.assertEqual(payload_pr["status"], "pass")

            rc_wd, payload_wd = health_gate.verify_policy(
                repo_root=work,
                repo="xxn971205/xxn-lite-loop",
                head_sha=s2,
                event="workflow_dispatch",
                client=dead_client,
            )
            self.assertEqual(rc_wd, 0, payload_wd)
            self.assertEqual(payload_wd["status"], "pass")

    def test_first_introduction_and_trusted_external_script_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            work, _ = _init_repo_with_origin(tmp_path)
            s0, s1 = self._seed_protected_repo(work)

            routes = {
                "/repos/xxn971205/xxn-lite-loop/issues/comments/7664722668": (
                    200,
                    _ruling_comment_obj(issue=157, comment_id=7664722668),
                ),
                "/repos/xxn971205/xxn-lite-loop/issues/157": (
                    200,
                    {"number": 157, "state": "open"},
                ),
            }
            with _LocalGitHubServer(routes) as srv:
                # Copy gate/health_gate.py outside the repo (just like CI trusted-base extraction)
                ext_script = tmp_path / "trusted-copy.py"
                shutil.copy2(REPO_ROOT / "gate" / "health_gate.py", ext_script)
                env = os.environ.copy()
                env["HEALTH_GATE_GITHUB_API_URL"] = srv.base_url
                env["PYTHONUTF8"] = "1"
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(ext_script),
                        "verify-policy",
                        "--repo",
                        "xxn971205/xxn-lite-loop",
                        "--base-sha",
                        s0,
                        "--head-sha",
                        s1,
                        "--event",
                        "pull_request",
                        "--json",
                    ],
                    cwd=str(work),
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
                payload = json.loads(proc.stdout)
                self.assertEqual(payload["status"], "pass")

    def test_threshold_tightening_vs_relaxation_and_forged_or_closed_ruling_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work, _ = _init_repo_with_origin(Path(tmp))
            _, s1 = self._seed_protected_repo(work)
            s_main = _commit_files(work, {"README.md": "main advance\n"}, "advance main")

            # Tightening thresholds + strictly advancing lastCheckedSha on OPEN issue -> PASS
            tight_policy = _base_policy(s_main, macos_s=360, windows_s=480, max_prs=20)
            s_tight = _commit_files(
                work,
                {"policy/health-check.json": json.dumps(tight_policy, indent=2) + "\n"},
                "tighten baseline",
            )
            valid_routes = {
                "/repos/xxn971205/xxn-lite-loop/issues/comments/7664722668": (
                    200,
                    _ruling_comment_obj(issue=157, comment_id=7664722668),
                ),
                "/repos/xxn971205/xxn-lite-loop/issues/157": (
                    200,
                    {"number": 157, "state": "open"},
                ),
            }
            with _LocalGitHubServer(valid_routes) as srv:
                rc, payload = health_gate.verify_policy(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    base_sha=s_main,
                    head_sha=s_tight,
                    event="pull_request",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc, 0, payload)

            # Closed issue replay blocked for both policy update and doc/code edit
            closed_routes = {
                **valid_routes,
                "/repos/xxn971205/xxn-lite-loop/issues/157": (200, {"number": 157, "state": "closed"}),
            }
            with _LocalGitHubServer(closed_routes) as srv:
                rc_closed, payload_closed = health_gate.verify_policy(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    base_sha=s_main,
                    head_sha=s_tight,
                    event="pull_request",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc_closed, 2, payload_closed)
                self.assertIn("非 OPEN", "\n".join(payload_closed["errors"]))

            # Forged author / non-OWNER / wrong kind / missing marker / wrong issue -> ALL exit 2
            bad_ruling_cases = [
                ("wrong login", _ruling_comment_obj(login="someone-else")),
                ("non-OWNER", _ruling_comment_obj(assoc="MEMBER")),
                ("wrong issue", _ruling_comment_obj(issue=999)),
                ("non-ruling kind", _ruling_comment_obj(body='<!-- lh:v1 {"kind":"kickoff","phase":1} -->\n总镖头裁决')),
                ("missing marker", _ruling_comment_obj(body='<!-- lh:v1 {"kind":"ruling","decisions":["D1"]} -->\n批准')),
            ]
            with _fixed_repo_server(work, s_tight) as srv:
                for label, bad_comment in bad_ruling_cases:
                    with self.subTest(case=label):
                        routes = {
                            "/repos/xxn971205/xxn-lite-loop/issues/comments/7664722668": (200, bad_comment),
                            "/repos/xxn971205/xxn-lite-loop/issues/157": (200, {"number": 157, "state": "open"}),
                        }
                        srv.routes = routes
                        srv.calls.clear()
                        rc_bad, _ = health_gate.verify_policy(
                            repo_root=work,
                            repo="xxn971205/xxn-lite-loop",
                            base_sha=s_main,
                            head_sha=s_tight,
                            event="pull_request",
                            client=health_gate.GitHubClient(api_base=srv.base_url),
                        )
                        self.assertEqual(rc_bad, 2, f"expected exit 2 for {label}")

            # Relaxation without allow_threshold_relax -> exit 2
            _git(work, "reset", "--hard", s_main)
            relax_policy = _base_policy(s_main, macos_s=450, windows_s=540, max_prs=25)
            s_relax = _commit_files(
                work,
                {"policy/health-check.json": json.dumps(relax_policy, indent=2) + "\n"},
                "relax macos threshold",
            )
            with _LocalGitHubServer(valid_routes) as srv:
                rc_no_flag, payload_no_flag = health_gate.verify_policy(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    base_sha=s_main,
                    head_sha=s_relax,
                    event="pull_request",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc_no_flag, 2, payload_no_flag)
                self.assertIn("allow_threshold_relax", "\n".join(payload_no_flag["errors"]))

            # Relaxation WITH flag but body omits new number 450 -> exit 2
            relax_missing_num = {
                "/repos/xxn971205/xxn-lite-loop/issues/comments/7664722668": (
                    200,
                    _ruling_comment_obj(
                        body='<!-- lh:v1 {"kind":"ruling","decisions":["D1"],"allow_threshold_relax":true} -->\n总镖头裁决：允许放宽 macOS 阈值。'
                    ),
                ),
                "/repos/xxn971205/xxn-lite-loop/issues/157": (200, {"number": 157, "state": "open"}),
            }
            with _LocalGitHubServer(relax_missing_num) as srv:
                rc_miss_num, _ = health_gate.verify_policy(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    base_sha=s_main,
                    head_sha=s_relax,
                    event="pull_request",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc_miss_num, 2)

            # Relaxation WITH flag AND explicit new number 450 bound to macOS -> exit 0
            relax_explicit = {
                "/repos/xxn971205/xxn-lite-loop/issues/comments/7664722668": (
                    200,
                    _ruling_comment_obj(
                        body='<!-- lh:v1 {"kind":"ruling","decisions":["D1"],"allow_threshold_relax":true} -->\n总镖头裁决：批准 macOS 上限调整为 450 秒。'
                    ),
                ),
                "/repos/xxn971205/xxn-lite-loop/issues/157": (200, {"number": 157, "state": "open"}),
            }
            with _LocalGitHubServer(relax_explicit) as srv:
                rc_ok_relax, payload_ok_relax = health_gate.verify_policy(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    base_sha=s_main,
                    head_sha=s_relax,
                    event="pull_request",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc_ok_relax, 0, payload_ok_relax)

            # Cross-metric hijack: ruling authorizes {"macos": 420, "windows": 540} (NOT maxPrsSinceLastCheck=540) -> exit 2
            _git(work, "reset", "--hard", s_main)
            hijack_policy = _base_policy(s_main, max_prs=540, macos_s=420, windows_s=540)
            s_hijack = _commit_files(
                work,
                {"policy/health-check.json": json.dumps(hijack_policy, indent=2) + "\n"},
                "hijack maxPrsSinceLastCheck with windows number 540",
            )
            cross_metric_routes = {
                "/repos/xxn971205/xxn-lite-loop/issues/comments/7664722668": (
                    200,
                    _ruling_comment_obj(
                        body=(
                            '<!-- lh:v1 {"kind":"ruling","decisions":["D1"],"allow_threshold_relax":true} -->\n'
                            '总镖头裁决：Phase 3 建档上限初值修订为 {"macos": 420, "windows": 540}。'
                        )
                    ),
                ),
                "/repos/xxn971205/xxn-lite-loop/issues/157": (200, {"number": 157, "state": "open"}),
            }
            with _LocalGitHubServer(cross_metric_routes) as srv:
                rc_hijack, payload_hijack = health_gate.verify_policy(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    base_sha=s_main,
                    head_sha=s_hijack,
                    event="pull_request",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc_hijack, 2, payload_hijack)
                self.assertIn("maxPrsSinceLastCheck", "\n".join(payload_hijack["errors"]))

            # Cross-metric hijack #2: relaxing macOS to 540 using a ruling that binds 540 to windows -> exit 2
            _git(work, "reset", "--hard", s_main)
            mac_hijack_policy = _base_policy(s_main, max_prs=25, macos_s=540, windows_s=540)
            s_mac_hijack = _commit_files(
                work,
                {"policy/health-check.json": json.dumps(mac_hijack_policy, indent=2) + "\n"},
                "hijack macos with windows number 540",
            )
            with _LocalGitHubServer(cross_metric_routes) as srv:
                rc_mh, payload_mh = health_gate.verify_policy(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    base_sha=s_main,
                    head_sha=s_mac_hijack,
                    event="pull_request",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc_mh, 2, payload_mh)
                self.assertIn("ciFastWarnSeconds.macos", "\n".join(payload_mh["errors"]))

            # Cross-metric hijack #3/#4: macOS/Windows must NOT borrow numbers bound to Chinese 'PR 数上限'
            _git(work, "reset", "--hard", s_main)
            s_mac_from_pr = _commit_files(
                work,
                {"policy/health-check.json": json.dumps(_base_policy(s_main, macos_s=540, windows_s=540), indent=2) + "\n"},
                "hijack macos from PR count alias",
            )
            pr_alias_mac_routes = {
                "/repos/xxn971205/xxn-lite-loop/issues/comments/7664722668": (
                    200,
                    _ruling_comment_obj(
                        body=(
                            '<!-- lh:v1 {"kind":"ruling","decisions":["D1"],"allow_threshold_relax":true} -->\n'
                            "总镖头裁决：macOS 上限 420 秒，PR 数上限 540。"
                        )
                    ),
                ),
                "/repos/xxn971205/xxn-lite-loop/issues/157": (200, {"number": 157, "state": "open"}),
            }
            with _LocalGitHubServer(pr_alias_mac_routes) as srv:
                rc_mp, payload_mp = health_gate.verify_policy(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    base_sha=s_main,
                    head_sha=s_mac_from_pr,
                    event="pull_request",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc_mp, 2, payload_mp)
                self.assertIn("ciFastWarnSeconds.macos", "\n".join(payload_mp["errors"]))

            _git(work, "reset", "--hard", s_main)
            s_win_from_pr = _commit_files(
                work,
                {"policy/health-check.json": json.dumps(_base_policy(s_main, macos_s=420, windows_s=600), indent=2) + "\n"},
                "hijack windows from PR count alias",
            )
            pr_alias_win_routes = {
                "/repos/xxn971205/xxn-lite-loop/issues/comments/7664722668": (
                    200,
                    _ruling_comment_obj(
                        body=(
                            '<!-- lh:v1 {"kind":"ruling","decisions":["D1"],"allow_threshold_relax":true} -->\n'
                            "总镖头裁决：Windows 上限 540 秒，PR 数上限 600。"
                        )
                    ),
                ),
                "/repos/xxn971205/xxn-lite-loop/issues/157": (200, {"number": 157, "state": "open"}),
            }
            with _LocalGitHubServer(pr_alias_win_routes) as srv:
                rc_wp, payload_wp = health_gate.verify_policy(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    base_sha=s_main,
                    head_sha=s_win_from_pr,
                    event="pull_request",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc_wp, 2, payload_wp)
                self.assertIn("ciFastWarnSeconds.windows", "\n".join(payload_wp["errors"]))

            # Modifying docs/testing-health-standard.md alone on CLOSED issue -> exit 2
            _git(work, "reset", "--hard", s_main)
            s_doc_edit = _commit_files(
                work,
                {"docs/testing-health-standard.md": "# modified\n"},
                "tamper standard doc",
            )
            with _LocalGitHubServer(closed_routes) as srv:
                rc_doc_closed, _ = health_gate.verify_policy(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    base_sha=s_main,
                    head_sha=s_doc_edit,
                    event="pull_request",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc_doc_closed, 2)

            # Waiver-only edit works even when historical lastCheckedIssue (#157) is CLOSED
            _git(work, "reset", "--hard", s_main)
            waiver_policy = _base_policy(s1, waiver=_sample_waiver(ruling_issue=180, ruling_comment_id="9001", target_issue=180))
            # Keep exact same lastCheckedSha as base (s0)
            base_loaded = json.loads((work / "policy" / "health-check.json").read_text(encoding="utf-8"))
            waiver_policy["lastCheckedSha"] = base_loaded["lastCheckedSha"]
            s_waiver = _commit_files(
                work,
                {"policy/health-check.json": json.dumps(waiver_policy, indent=2) + "\n"},
                "add one-time waiver",
            )
            waiver_routes = {
                "/repos/xxn971205/xxn-lite-loop/issues/157": (200, {"number": 157, "state": "closed"}),
                "/repos/xxn971205/xxn-lite-loop/issues/comments/9001": (
                    200,
                    _ruling_comment_obj(
                        issue=180,
                        comment_id=9001,
                        body='<!-- lh:v1 {"kind":"ruling","decisions":["W1"]} -->\n总镖头裁决：一次性豁免 #180。',
                    ),
                ),
                "/repos/xxn971205/xxn-lite-loop/issues/180": (200, {"number": 180, "state": "open"}),
                "/repos/xxn971205/xxn-lite-loop/issues/180/comments?per_page=100": (200, []),
            }
            with _LocalGitHubServer(waiver_routes) as srv:
                rc_w, payload_w = health_gate.verify_policy(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    base_sha=s_main,
                    head_sha=s_waiver,
                    event="pull_request",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                    today_utc=dt.date(2026, 12, 13),
                )
                self.assertEqual(rc_w, 0, payload_w)

    def test_verify_policy_rejects_deleted_protected_file_sha_regression_and_milestone_relax(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work, _ = _init_repo_with_origin(Path(tmp))
            s0, s1 = self._seed_protected_repo(work)
            s_main = _commit_files(work, {"README.md": "advance\n"}, "advance")
            # Advance baseline to s1 first
            pol_s1 = _base_policy(s1)
            s_base = _commit_files(
                work,
                {"policy/health-check.json": json.dumps(pol_s1, indent=2) + "\n"},
                "baseline at s1",
            )
            valid_routes = {
                "/repos/xxn971205/xxn-lite-loop/issues/comments/7664722668": (
                    200,
                    _ruling_comment_obj(issue=157, comment_id=7664722668),
                ),
                "/repos/xxn971205/xxn-lite-loop/issues/157": (200, {"number": 157, "state": "open"}),
            }

            # Deleting docs/testing-health-standard.md -> exit 2
            s_del = _commit_files(work, {"docs/testing-health-standard.md": None}, "delete standard")
            with _LocalGitHubServer(valid_routes) as srv:
                rc_del, _ = health_gate.verify_policy(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    base_sha=s_base,
                    head_sha=s_del,
                    event="pull_request",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc_del, 2)

            # Regressing lastCheckedSha backward (s1 -> s0) -> exit 2
            _git(work, "reset", "--hard", s_base)
            s_reg = _commit_files(
                work,
                {"policy/health-check.json": json.dumps(_base_policy(s0), indent=2) + "\n"},
                "regress sha",
            )
            with _LocalGitHubServer(valid_routes) as srv:
                rc_reg, payload_reg = health_gate.verify_policy(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    base_sha=s_base,
                    head_sha=s_reg,
                    event="pull_request",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc_reg, 2, payload_reg)
                self.assertIn("严格前移", "\n".join(payload_reg["errors"]))

            # Unmerged PR commit SHA as lastCheckedSha (not on base_sha first-parent chain) -> exit 2
            _git(work, "reset", "--hard", s_base)
            s_pr1 = _commit_files(work, {"extra.txt": "pr1\n"}, "pr commit 1")
            s_pr2 = _commit_files(
                work,
                {"policy/health-check.json": json.dumps(_base_policy(s_pr1), indent=2) + "\n"},
                "point sha to unmerged pr commit",
            )
            with _LocalGitHubServer(valid_routes) as srv:
                rc_unmerged, _ = health_gate.verify_policy(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    base_sha=s_base,
                    head_sha=s_pr2,
                    event="pull_request",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc_unmerged, 2)

            # Relaxing nextRequiredMilestone (v4.1 -> v5.0) without advancing lastCheckedMilestone -> exit 2
            _git(work, "reset", "--hard", s_base)
            s_ms_relax = _commit_files(
                work,
                {"policy/health-check.json": json.dumps(_base_policy(s_base, next_ms="v5.0"), indent=2) + "\n"},
                "relax next milestone",
            )
            with _LocalGitHubServer(valid_routes) as srv:
                rc_ms, payload_ms = health_gate.verify_policy(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    base_sha=s_base,
                    head_sha=s_ms_relax,
                    event="pull_request",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc_ms, 2, payload_ms)
                self.assertIn("allow_threshold_relax", "\n".join(payload_ms["errors"]))


class TestCheckHardGateAndWaiverLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.templates = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.synced = {}

    def _build_synced_repo(
        self,
        tmp: Path,
        *,
        extra_commits: int = 1,
        waiver: dict[str, Any] | None = None,
        max_prs: int = 25,
    ) -> tuple[Path, str, str, list[str], str]:
        key = (extra_commits, max_prs)
        if waiver is not None:
            return self._seed_repo(tmp, extra_commits=extra_commits, waiver=waiver, max_prs=max_prs)
        if key not in self.synced:
            root = self.templates / str(len(self.synced))
            root.mkdir()
            self.synced[key] = self._seed_repo(root, extra_commits=extra_commits, max_prs=max_prs)
        template, base, head, commits, tree = self.synced[key]
        work, bare = tmp / "work", tmp / "origin.git"
        shutil.copytree(template.parent / "origin.git", bare, ignore=IGNORE_GIT_MAINTENANCE)
        shutil.copytree(template, work, ignore=IGNORE_GIT_MAINTENANCE)
        _git(work, "remote", "set-url", "origin", str(bare))
        return work, base, head, commits.copy(), tree

    def _seed_repo(
        self,
        tmp: Path,
        *,
        extra_commits: int = 1,
        waiver: dict[str, Any] | None = None,
        max_prs: int = 25,
    ) -> tuple[Path, str, str, list[str], str]:
        work, _ = _init_repo_with_origin(tmp)
        base_sha = _commit_files(work, {"README.md": "base\n"}, "base")
        policy = _base_policy(base_sha, max_prs=max_prs, waiver=waiver)
        commits: list[str] = []
        s1 = _commit_files(
            work,
            {"policy/health-check.json": json.dumps(policy, indent=2) + "\n"},
            "commit 1",
        )
        commits.append(s1)
        for idx in range(2, extra_commits + 1):
            commits.append(_commit_files(work, {f"f{idx}.txt": f"v{idx}\n"}, f"commit {idx}"))
        head_sha = commits[-1]
        _git(work, "push", "-u", "origin", "main")
        tree_sha = _git(work, "rev-parse", f"{head_sha}^{{tree}}")
        return work, base_sha, head_sha, commits, tree_sha

    def _standard_routes(
        self,
        *,
        head_sha: str,
        commits: list[str],
        tree_sha: str,
        target_issue: int = 200,
        target_state: str = "open",
        pr_head_sha: str = "b" * 40,
        remote_tree_sha: str | None = None,
        mac_seconds: int = 200,
        win_seconds: int = 350,
        include_win: bool = True,
        ci_result_conclusion: str = "success",
        target_comments: list[dict[str, Any]] | None = None,
        waiver_comment: dict[str, Any] | None = None,
        omit_last_pr: bool = False,
    ) -> dict[str, tuple[int, Any]]:
        pulls = []
        for i, sha in enumerate(commits, start=101):
            if omit_last_pr and sha == head_sha:
                continue
            pulls.append(
                {
                    "number": i,
                    "merged_at": "2026-12-13T03:00:00Z",
                    "merge_commit_sha": sha,
                    "base": {"ref": "main", "repo": {"full_name": "xxn971205/xxn-lite-loop"}},
                    "head": {"sha": pr_head_sha if sha == head_sha else ("c" * 39 + str(i % 10))},
                }
            )
        routes: dict[str, tuple[int, Any]] = {
            "/repos/xxn971205/xxn-lite-loop/git/ref/heads/main": (200, {"object": {"sha": head_sha}}),
            f"/repos/xxn971205/xxn-lite-loop/issues/{target_issue}": (200, {"number": target_issue, "state": target_state}),
            f"/repos/xxn971205/xxn-lite-loop/issues/{target_issue}/comments?per_page=100": (
                200,
                list(target_comments or []),
            ),
            "/repos/xxn971205/xxn-lite-loop/pulls?state=closed&base=main&sort=updated&direction=desc&per_page=100": (
                200,
                pulls,
            ),
            f"/repos/xxn971205/xxn-lite-loop/commits/{head_sha}/pulls?per_page=100": (200, []),
            f"/repos/xxn971205/xxn-lite-loop/commits/{pr_head_sha}": (
                200,
                {"sha": pr_head_sha, "commit": {"tree": {"sha": remote_tree_sha or tree_sha}}},
            ),
            f"/repos/xxn971205/xxn-lite-loop/actions/workflows/ci.yml/runs?head_sha={head_sha}&event=workflow_dispatch&status=completed&per_page=20": (
                200,
                {"workflow_runs": []},
            ),
            f"/repos/xxn971205/xxn-lite-loop/actions/workflows/ci.yml/runs?head_sha={pr_head_sha}&event=pull_request&status=completed&per_page=20": (
                200,
                {
                    "workflow_runs": [
                        {
                            "id": 5001,
                            "head_sha": pr_head_sha,
                            "conclusion": "success",
                            "created_at": "2026-12-13T04:00:00Z",
                        }
                    ]
                },
            ),
            "/repos/xxn971205/xxn-lite-loop/actions/runs/5001/jobs?per_page=100": (
                200,
                _fast_jobs_payload(
                    mac_seconds=mac_seconds,
                    win_seconds=win_seconds,
                    ci_result_conclusion=ci_result_conclusion,
                    include_win=include_win,
                ),
            ),
        }
        if waiver_comment is not None:
            routes[f"/repos/xxn971205/xxn-lite-loop/issues/comments/{waiver_comment['id']}"] = (
                200,
                waiver_comment,
            )
        return routes

    def test_check_requires_target_issue_and_milestone_fail_closed(self) -> None:
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            health_gate.main(["check"])
        self.assertEqual(ctx.exception.code, 2)

    def test_check_pass_due_tree_mismatch_unattributed_commit_and_missing_platform(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work, _, head_sha, commits, tree_sha = self._build_synced_repo(Path(tmp), extra_commits=2, max_prs=25)

            # Healthy pass (tree equivalent, both platforms within limits, 2 PRs < 25, v4.0 < v4.1)
            routes = self._standard_routes(head_sha=head_sha, commits=commits, tree_sha=tree_sha)
            with _LocalGitHubServer(routes) as srv:
                rc, payload = health_gate.run_check(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    target_issue=200,
                    milestone="v4.0",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc, 0, payload)
                self.assertEqual(payload["status"], "pass")
                self.assertEqual(payload["prCount"], 2)
                self.assertEqual(payload["fastMs"], {"macos": 200_000, "windows": 350_000})

            # Tree mismatch -> unknown exit 2
            routes_mismatch = self._standard_routes(
                head_sha=head_sha,
                commits=commits,
                tree_sha=tree_sha,
                remote_tree_sha="f" * 40,
            )
            with _LocalGitHubServer(routes_mismatch) as srv:
                rc_mm, payload_mm = health_gate.run_check(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    target_issue=200,
                    milestone="v4.0",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc_mm, 2, payload_mm)
                self.assertEqual(payload_mm["status"], "unknown")
                self.assertIn("不等价", "\n".join(payload_mm["errors"]))

            # Unattributed commit -> unknown exit 2
            routes_unattr = self._standard_routes(
                head_sha=head_sha,
                commits=commits,
                tree_sha=tree_sha,
                omit_last_pr=True,
            )
            with _LocalGitHubServer(routes_unattr) as srv:
                rc_ua, payload_ua = health_gate.run_check(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    target_issue=200,
                    milestone="v4.0",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc_ua, 2, payload_ua)
                self.assertEqual(payload_ua["status"], "unknown")

            # Missing Windows Fast Gate job -> unknown exit 2
            routes_no_win = self._standard_routes(
                head_sha=head_sha,
                commits=commits,
                tree_sha=tree_sha,
                include_win=False,
            )
            with _LocalGitHubServer(routes_no_win) as srv:
                rc_nw, payload_nw = health_gate.run_check(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    target_issue=200,
                    milestone="v4.0",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc_nw, 2, payload_nw)
                self.assertEqual(payload_nw["status"], "unknown")

            # Fast gate over threshold without waiver -> due exit 2
            routes_slow = self._standard_routes(
                head_sha=head_sha,
                commits=commits,
                tree_sha=tree_sha,
                mac_seconds=420,
                win_seconds=540,
            )
            with _LocalGitHubServer(routes_slow) as srv:
                rc_due, payload_due = health_gate.run_check(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    target_issue=200,
                    milestone="v4.0",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc_due, 2, payload_due)
                self.assertEqual(payload_due["status"], "due")
                self.assertEqual(payload_due["triggers"], ["fast_macos", "fast_windows"])

    def test_waiver_allows_matching_open_issue_and_dies_on_expiry_close_or_terminal_receipt(self) -> None:
        waiver = _sample_waiver(
            ruling_issue=200,
            ruling_comment_id="9001",
            target_issue=200,
            milestone="v4.1",
            triggers=["cadence_milestone", "fast_macos"],
            expires_at="2026-12-20",
        )
        with tempfile.TemporaryDirectory() as tmp:
            work, _, head_sha, commits, tree_sha = self._build_synced_repo(Path(tmp), extra_commits=1, waiver=waiver)
            good_comment = _ruling_comment_obj(
                issue=200,
                comment_id=9001,
                body='<!-- lh:v1 {"kind":"ruling","decisions":["W1"]} -->\n总镖头裁决：批准 #200 一次性豁免。',
            )
            routes = self._standard_routes(
                head_sha=head_sha,
                commits=commits,
                tree_sha=tree_sha,
                target_issue=200,
                mac_seconds=450,
                win_seconds=350,
                waiver_comment=good_comment,
            )

            # Active waiver -> waived exit 0
            with _LocalGitHubServer(routes) as srv:
                rc_ok, payload_ok = health_gate.run_check(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    target_issue=200,
                    milestone="v4.1",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                    today_utc=dt.date(2026, 12, 20),
                )
                self.assertEqual(rc_ok, 0, payload_ok)
                self.assertEqual(payload_ok["status"], "waived")
                self.assertEqual(payload_ok["waiverCommentId"], "9001")

            # Expired (today > expiresAt) -> exit 2
            with _LocalGitHubServer(routes) as srv:
                rc_exp, payload_exp = health_gate.run_check(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    target_issue=200,
                    milestone="v4.1",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                    today_utc=dt.date(2026, 12, 21),
                )
                self.assertEqual(rc_exp, 2, payload_exp)
                self.assertIn("过期", "\n".join(payload_exp["errors"]))

            # Terminal receipt with non-empty acceptance_report -> waiver dead, exit 2
            routes_done = self._standard_routes(
                head_sha=head_sha,
                commits=commits,
                tree_sha=tree_sha,
                target_issue=200,
                mac_seconds=450,
                win_seconds=350,
                waiver_comment=good_comment,
                target_comments=[
                    {
                        "id": 9999,
                        "author_association": "OWNER",
                        "body": (
                            '<!-- lh:v1 {"kind":"receipt","phase":3,"status":"pass","verified":1,'
                            '"not_verified":0,"inconclusive":0,"evidence":["ok"],'
                            '"acceptance_report":"/abs/report.md"} -->\n终局回执'
                        ),
                    }
                ],
            )
            with _LocalGitHubServer(routes_done) as srv:
                rc_term, payload_term = health_gate.run_check(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    target_issue=200,
                    milestone="v4.1",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                    today_utc=dt.date(2026, 12, 13),
                )
                self.assertEqual(rc_term, 2, payload_term)
                self.assertIn("终局 receipt", "\n".join(payload_term["errors"]))

            # Target issue CLOSED -> exit 2
            routes_closed = self._standard_routes(
                head_sha=head_sha,
                commits=commits,
                tree_sha=tree_sha,
                target_issue=200,
                target_state="closed",
                mac_seconds=450,
                win_seconds=350,
                waiver_comment=good_comment,
            )
            with _LocalGitHubServer(routes_closed) as srv:
                rc_cls, _ = health_gate.run_check(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    target_issue=200,
                    milestone="v4.1",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                    today_utc=dt.date(2026, 12, 13),
                )
                self.assertEqual(rc_cls, 2)

            # Waiver comment fails to mention #200 -> exit 2
            comment_no_ref = _ruling_comment_obj(
                issue=200,
                comment_id=9001,
                body='<!-- lh:v1 {"kind":"ruling","decisions":["W1"]} -->\n总镖头裁决：批准一次性豁免。',
            )
            routes_no_ref = self._standard_routes(
                head_sha=head_sha,
                commits=commits,
                tree_sha=tree_sha,
                target_issue=200,
                mac_seconds=450,
                win_seconds=350,
                waiver_comment=comment_no_ref,
            )
            with _LocalGitHubServer(routes_no_ref) as srv:
                rc_nr, _ = health_gate.run_check(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    target_issue=200,
                    milestone="v4.1",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                    today_utc=dt.date(2026, 12, 13),
                )
                self.assertEqual(rc_nr, 2)

            # Unknown evidence (missing Windows job) takes precedence over valid waiver -> exit 2
            routes_unknown_with_waiver = self._standard_routes(
                head_sha=head_sha,
                commits=commits,
                tree_sha=tree_sha,
                target_issue=200,
                mac_seconds=450,
                win_seconds=350,
                include_win=False,
                waiver_comment=good_comment,
            )
            with _LocalGitHubServer(routes_unknown_with_waiver) as srv:
                rc_unk, payload_unk = health_gate.run_check(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    target_issue=200,
                    milestone="v4.1",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                    today_utc=dt.date(2026, 12, 13),
                )
                self.assertEqual(rc_unk, 2, payload_unk)
                self.assertEqual(payload_unk["status"], "unknown")

    def test_check_workflow_dispatch_fallback_pr_lookup_newest_run_and_dirty_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work, _, head_sha, commits, tree_sha = self._build_synced_repo(Path(tmp), extra_commits=2, max_prs=25)

            # Single-page pulls returns only commits[1]; commits[0] resolved via /commits/{sha}/pulls fallback.
            # Two green workflow_dispatch runs exist: older fast (200s/300s) and newer slow (430s/300s) -> must pick newest!
            older_commit = commits[0]
            routes: dict[str, tuple[int, Any]] = {
                "/repos/xxn971205/xxn-lite-loop/git/ref/heads/main": (200, {"object": {"sha": head_sha}}),
                "/repos/xxn971205/xxn-lite-loop/issues/200": (200, {"number": 200, "state": "open"}),
                "/repos/xxn971205/xxn-lite-loop/issues/200/comments?per_page=100": (200, []),
                "/repos/xxn971205/xxn-lite-loop/pulls?state=closed&base=main&sort=updated&direction=desc&per_page=100": (
                    200,
                    [
                        {
                            "number": 202,
                            "merged_at": "2026-12-13T03:00:00Z",
                            "merge_commit_sha": head_sha,
                            "base": {"ref": "main", "repo": {"full_name": "xxn971205/xxn-lite-loop"}},
                            "head": {"sha": "e" * 40},
                        }
                    ],
                ),
                f"/repos/xxn971205/xxn-lite-loop/commits/{older_commit}/pulls?per_page=100": (
                    200,
                    [
                        {
                            "number": 201,
                            "merged_at": "2026-12-13T02:00:00Z",
                            "merge_commit_sha": older_commit,
                            "base": {"ref": "main", "repo": {"full_name": "xxn971205/xxn-lite-loop"}},
                            "head": {"sha": "d" * 40},
                        }
                    ],
                ),
                f"/repos/xxn971205/xxn-lite-loop/commits/{'e' * 40}": (
                    200,
                    {"sha": "e" * 40, "commit": {"tree": {"sha": tree_sha}}},
                ),
                f"/repos/xxn971205/xxn-lite-loop/actions/workflows/ci.yml/runs?head_sha={'e' * 40}&event=pull_request&status=completed&per_page=20": (
                    200,
                    {"workflow_runs": []},
                ),
                f"/repos/xxn971205/xxn-lite-loop/actions/workflows/ci.yml/runs?head_sha={head_sha}&event=workflow_dispatch&status=completed&per_page=20": (
                    200,
                    {
                        "workflow_runs": [
                            {
                                "id": 6001,
                                "head_sha": head_sha,
                                "conclusion": "success",
                                "created_at": "2026-12-13T04:00:00Z",
                            },
                            {
                                "id": 6002,
                                "head_sha": head_sha,
                                "conclusion": "success",
                                "created_at": "2026-12-13T05:00:00Z",
                            },
                        ]
                    },
                ),
                "/repos/xxn971205/xxn-lite-loop/actions/runs/6001/jobs?per_page=100": (
                    200,
                    _fast_jobs_payload(mac_seconds=200, win_seconds=300),
                ),
                "/repos/xxn971205/xxn-lite-loop/actions/runs/6002/jobs?per_page=100": (
                    200,
                    _fast_jobs_payload(mac_seconds=430, win_seconds=300),
                ),
            }
            with _LocalGitHubServer(routes) as srv:
                rc, payload = health_gate.run_check(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    target_issue=200,
                    milestone="v4.0",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc, 2, payload)
                self.assertEqual(payload["status"], "due")
                self.assertEqual(payload["prCount"], 2)
                self.assertEqual(payload["fastMs"], {"macos": 430_000, "windows": 300_000})
                self.assertEqual(payload["triggers"], ["fast_macos"])

            # Dirty worktree -> unknown exit 2 (zero network needed)
            (work / "dirty.tmp").write_text("x\n", encoding="utf-8")
            rc_dirty, payload_dirty = health_gate.run_check(
                repo_root=work,
                repo="xxn971205/xxn-lite-loop",
                target_issue=200,
                milestone="v4.0",
                client=health_gate.GitHubClient(api_base="http://127.0.0.1:1", timeout_s=0.2),
            )
            self.assertEqual(rc_dirty, 2, payload_dirty)
            self.assertEqual(payload_dirty["status"], "unknown")
            (work / "dirty.tmp").unlink()

            # Unpushed local commit (HEAD != origin/main) -> unknown exit 2
            _commit_files(work, {"unpushed.txt": "local\n"}, "unpushed commit")
            rc_drift, payload_drift = health_gate.run_check(
                repo_root=work,
                repo="xxn971205/xxn-lite-loop",
                target_issue=200,
                milestone="v4.0",
                client=health_gate.GitHubClient(api_base="http://127.0.0.1:1", timeout_s=0.2),
            )
            self.assertEqual(rc_drift, 2, payload_drift)
            self.assertEqual(payload_drift["status"], "unknown")

    def test_check_accepts_head_workflow_dispatch_even_when_associated_pr_tree_differs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work, _, head_sha, commits, tree_sha = self._build_synced_repo(Path(tmp), extra_commits=1, max_prs=25)
            routes = self._standard_routes(
                head_sha=head_sha,
                commits=commits,
                tree_sha=tree_sha,
                remote_tree_sha="f" * 40,
            )
            routes[
                f"/repos/xxn971205/xxn-lite-loop/actions/workflows/ci.yml/runs?head_sha={head_sha}&event=workflow_dispatch&status=completed&per_page=20"
            ] = (
                200,
                {
                    "workflow_runs": [
                        {
                            "id": 7001,
                            "head_sha": head_sha,
                            "conclusion": "success",
                            "created_at": "2026-12-13T06:00:00Z",
                        }
                    ]
                },
            )
            routes["/repos/xxn971205/xxn-lite-loop/actions/runs/7001/jobs?per_page=100"] = (
                200,
                _fast_jobs_payload(mac_seconds=200, win_seconds=300),
            )
            with _LocalGitHubServer(routes) as srv:
                rc, payload = health_gate.run_check(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    target_issue=200,
                    milestone="v4.0",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                )
                self.assertEqual(rc, 0, payload)
                self.assertEqual(payload["status"], "pass")
                self.assertEqual(payload["fastMs"], {"macos": 200_000, "windows": 300_000})
                self.assertEqual(payload["errors"], [])

    def _comment_waiver_obj(
        self,
        *,
        issue: int = 200,
        comment_id: int = 9101,
        login: str = "xxn971205",
        assoc: str = "OWNER",
        milestone: str = "v4.1",
        triggers: list[str] | None = None,
        reason: str = "紧急先放行",
        expires_at: str = "2026-12-20",
        kind: str = "ruling",
        waiver_override: Any = ...,
        body_override: str | None = None,
        issue_url_override: str | None = None,
    ) -> dict[str, Any]:
        if body_override is None:
            waiver_payload: Any = (
                {
                    "targetIssue": issue,
                    "milestone": milestone,
                    "triggers": list(triggers or ["cadence_milestone", "fast_macos"]),
                    "reason": reason,
                    "expiresAt": expires_at,
                }
                if waiver_override is ...
                else waiver_override
            )
            meta = {"kind": kind, "waiver": waiver_payload}
            body = f"<!-- lh:v1 {json.dumps(meta, ensure_ascii=False)} -->\n总镖头裁决：批准 #{issue} 一次性工程体检豁免。"
        else:
            body = body_override
        return {
            "id": comment_id,
            "issue_url": issue_url_override or f"https://api.github.com/repos/xxn971205/xxn-lite-loop/issues/{issue}",
            "user": {"login": login},
            "author_association": assoc,
            "body": body,
        }

    def _loop_v1_comment(
        self,
        *,
        comment_id: int,
        record: dict[str, Any],
        issue: int = 200,
        login: str = "xxn971205",
        assoc: str = "OWNER",
        trailing: str = "",
    ) -> dict[str, Any]:
        body = f"**【Loop】记录**\n\n<!-- loop:v1\n{json.dumps(record, ensure_ascii=False)}\n-->{trailing}"
        return {
            "id": comment_id,
            "issue_url": f"https://api.github.com/repos/xxn971205/xxn-lite-loop/issues/{issue}",
            "user": {"login": login},
            "author_association": assoc,
            "body": body,
        }

    def test_comment_waiver_direct_pass_and_numeric_id_multipage_ordering(self) -> None:
        expected_keys = {
            "schemaVersion",
            "mode",
            "status",
            "headSha",
            "targetIssue",
            "milestone",
            "baselineSha",
            "prCount",
            "fastMs",
            "triggers",
            "errors",
            "waiverCommentId",
            "evidence",
        }
        with tempfile.TemporaryDirectory() as tmp:
            work, _, head_sha, commits, tree_sha = self._build_synced_repo(Path(tmp), extra_commits=1, waiver=None)

            good = self._comment_waiver_obj(issue=200, comment_id=9101)
            routes = self._standard_routes(
                head_sha=head_sha,
                commits=commits,
                tree_sha=tree_sha,
                target_issue=200,
                mac_seconds=450,
                win_seconds=350,
                target_comments=[good],
            )
            with _LocalGitHubServer(routes) as srv:
                rc, payload = health_gate.run_check(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    target_issue=200,
                    milestone="v4.1",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                    today_utc=dt.date(2026, 12, 20),
                )
                self.assertEqual(rc, 0, payload)
                self.assertEqual(set(payload.keys()), expected_keys)
                self.assertEqual(payload["status"], "waived")
                self.assertEqual(payload["waiverCommentId"], "9101")
                self.assertIsInstance(payload["waiverCommentId"], str)
                self.assertTrue(
                    any("source=issue_comment" in str(ev.get("summary")) for ev in payload["evidence"]),
                    payload["evidence"],
                )
                comment_fetches = [c for c in srv.calls if "/issues/200/comments" in c]
                self.assertEqual(len(comment_fetches), 1, comment_fetches)

            older_invalid = self._comment_waiver_obj(
                issue=200,
                comment_id=999,
                triggers=["fast_macos"],
            )
            newest_valid = self._comment_waiver_obj(
                issue=200,
                comment_id=1000,
                triggers=["cadence_milestone", "fast_macos"],
            )
            middle_revoked = self._comment_waiver_obj(
                issue=200,
                comment_id=950,
                waiver_override=None,
            )
            mp_routes = self._standard_routes(
                head_sha=head_sha,
                commits=commits,
                tree_sha=tree_sha,
                target_issue=200,
                mac_seconds=450,
                win_seconds=350,
            )
            with _LocalGitHubServer(mp_routes) as srv:
                mp_routes["/repos/xxn971205/xxn-lite-loop/issues/200/comments?per_page=100"] = (
                    200,
                    [newest_valid, middle_revoked],
                    {"Link": f'<{srv.base_url}/repos/xxn971205/xxn-lite-loop/issues/200/comments?per_page=100&page=2>; rel="next"'},
                )
                mp_routes["/repos/xxn971205/xxn-lite-loop/issues/200/comments?per_page=100&page=2"] = (
                    200,
                    [older_invalid],
                )
                rc_mp, payload_mp = health_gate.run_check(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    target_issue=200,
                    milestone="v4.1",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                    today_utc=dt.date(2026, 12, 15),
                )
                self.assertEqual(rc_mp, 0, payload_mp)
                self.assertEqual(payload_mp["status"], "waived")
                self.assertEqual(payload_mp["waiverCommentId"], "1000")

    def test_comment_waiver_latest_invalid_or_revoked_blocks_without_fallback(self) -> None:
        file_waiver = _sample_waiver(
            ruling_issue=200,
            ruling_comment_id="8001",
            target_issue=200,
            milestone="v4.1",
            triggers=["cadence_milestone", "fast_macos"],
            expires_at="2026-12-20",
        )
        file_ruling = _ruling_comment_obj(
            issue=200,
            comment_id=8001,
            body='<!-- lh:v1 {"kind":"ruling","decisions":["W1"]} -->\n总镖头裁决：批准 #200 一次性豁免。',
        )
        older_valid_comment = self._comment_waiver_obj(issue=200, comment_id=9001)

        bad_latest_cases: list[tuple[str, dict[str, Any]]] = [
            (
                "broken JSON in lh:v1",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    body_override='<!-- lh:v1 {"kind":"ruling","waiver":{bad}} -->\n总镖头裁决：#200',
                ),
            ),
            (
                "duplicate JSON key in lh:v1",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    body_override=(
                        '<!-- lh:v1 {"kind":"ruling","kind":"ruling","waiver":{"targetIssue":200,'
                        '"milestone":"v4.1","triggers":["cadence_milestone","fast_macos"],'
                        '"reason":"ok","expiresAt":"2026-12-20"}} -->\n总镖头裁决：#200'
                    ),
                ),
            ),
            (
                "lh:v2 header",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    body_override=(
                        '<!-- lh:v2 {"kind":"ruling","waiver":{"targetIssue":200,'
                        '"milestone":"v4.1","triggers":["cadence_milestone","fast_macos"],'
                        '"reason":"ok","expiresAt":"2026-12-20"}} -->\n总镖头裁决：#200'
                    ),
                ),
            ),
            (
                "non-first-line lh:v1 header",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    body_override=(
                        "先写说明再放标头\n"
                        '<!-- lh:v1 {"kind":"ruling","waiver":{"targetIssue":200,'
                        '"milestone":"v4.1","triggers":["cadence_milestone","fast_macos"],'
                        '"reason":"ok","expiresAt":"2026-12-20"}} -->\n总镖头裁决：#200'
                    ),
                ),
            ),
            (
                "multiline unclosed lh:v1 header",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    body_override=(
                        '<!-- lh:v1 {\n  "kind": "ruling",\n  "waiver": {\n    "targetIssue": 200\n'
                        "总镖头裁决：#200"
                    ),
                ),
            ),
            (
                "wrong kind",
                self._comment_waiver_obj(issue=200, comment_id=9100, kind="kickoff"),
            ),
            (
                "missing ruling marker",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    body_override=(
                        '<!-- lh:v1 {"kind":"ruling","waiver":{"targetIssue":200,'
                        '"milestone":"v4.1","triggers":["cadence_milestone","fast_macos"],'
                        '"reason":"ok","expiresAt":"2026-12-20"}} -->\n批准 #200 豁免。'
                    ),
                ),
            ),
            (
                "missing #200 reference",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    body_override=(
                        '<!-- lh:v1 {"kind":"ruling","waiver":{"targetIssue":200,'
                        '"milestone":"v4.1","triggers":["cadence_milestone","fast_macos"],'
                        '"reason":"ok","expiresAt":"2026-12-20"}} -->\n总镖头裁决：批准 #2001 豁免。'
                    ),
                ),
            ),
            (
                "extra key in 5-key whitelist",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    waiver_override={
                        "targetIssue": 200,
                        "milestone": "v4.1",
                        "triggers": ["cadence_milestone", "fast_macos"],
                        "reason": "ok",
                        "expiresAt": "2026-12-20",
                        "rulingIssue": 200,
                    },
                ),
            ),
            (
                "missing key in 5-key whitelist",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    waiver_override={
                        "targetIssue": 200,
                        "milestone": "v4.1",
                        "triggers": ["cadence_milestone", "fast_macos"],
                        "expiresAt": "2026-12-20",
                    },
                ),
            ),
            (
                "non-dict waiver scalar",
                self._comment_waiver_obj(issue=200, comment_id=9100, waiver_override="yes"),
            ),
            (
                "float targetIssue 200.0",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    waiver_override={
                        "targetIssue": 200.0,
                        "milestone": "v4.1",
                        "triggers": ["cadence_milestone", "fast_macos"],
                        "reason": "ok",
                        "expiresAt": "2026-12-20",
                    },
                ),
            ),
            (
                "bool targetIssue True",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    waiver_override={
                        "targetIssue": True,
                        "milestone": "v4.1",
                        "triggers": ["cadence_milestone", "fast_macos"],
                        "reason": "ok",
                        "expiresAt": "2026-12-20",
                    },
                ),
            ),
            (
                "targetIssue mismatch",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    waiver_override={
                        "targetIssue": 201,
                        "milestone": "v4.1",
                        "triggers": ["cadence_milestone", "fast_macos"],
                        "reason": "ok",
                        "expiresAt": "2026-12-20",
                    },
                ),
            ),
            (
                "milestone mismatch",
                self._comment_waiver_obj(issue=200, comment_id=9100, milestone="v4.2"),
            ),
            (
                "expired comment waiver",
                self._comment_waiver_obj(issue=200, comment_id=9100, expires_at="2026-12-14"),
            ),
            (
                "duplicate triggers",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    triggers=["cadence_milestone", "fast_macos", "fast_macos"],
                ),
            ),
            (
                "missing active trigger",
                self._comment_waiver_obj(issue=200, comment_id=9100, triggers=["fast_macos"]),
            ),
            (
                "blank reason",
                self._comment_waiver_obj(issue=200, comment_id=9100, reason="   "),
            ),
            (
                "lh:v2 header with unicode-escaped waiver key",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    body_override='<!-- lh:v2 {"kind":"ruling","\\u0077aiver":null} -->\n总镖头裁决：#200',
                ),
            ),
            (
                "broken JSON with unicode-escaped waiver key",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    body_override='<!-- lh:v1 {"kind":"ruling","\\u0077aiver":{bad}} -->\n总镖头裁决：#200',
                ),
            ),
            (
                "deeply nested JSON recursion overflow in waiver header",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    body_override=(
                        '<!-- lh:v1 {"kind":"ruling","waiver":'
                        + ("[" * 1200)
                        + "1"
                        + ("]" * 1200)
                        + "} -->\n总镖头裁决：#200"
                    ),
                ),
            ),
            (
                "missing colon after waiver key",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    body_override='<!-- lh:v1 {"kind":"ruling","waiver" null} -->\n总镖头裁决：撤销 #200 豁免',
                ),
            ),
            (
                "missing colon with unicode-escaped waiver key",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    body_override='<!-- lh:v1 {"kind":"ruling","\\u0077aiver" null} -->\n总镖头裁决：撤销 #200 豁免',
                ),
            ),
            (
                "bare quoted waiver key",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    body_override='<!-- lh:v1 {"kind":"ruling","waiver"} -->\n总镖头裁决：#200',
                ),
            ),
            (
                "bare unquoted waiver identifier key",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    body_override='<!-- lh:v1 {"kind":"ruling", waiver: null} -->\n总镖头裁决：#200',
                ),
            ),
            (
                "unclosed inline backtick on line 1 does not swallow line 2 header",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    body_override=(
                        "说明含未闭合反引号 `\n"
                        '<!-- lh:v1 {"kind":"ruling","waiver":null} -->\n总镖头裁决：撤销 #200'
                    ),
                ),
            ),
            (
                "unclosed markdown fence on line 1 does not swallow line 2 header",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    body_override=(
                        "```json\n"
                        '<!-- lh:v1 {"kind":"ruling","waiver":null} -->\n总镖头裁决：撤销 #200'
                    ),
                ),
            ),
            (
                "non-first-line header with backticks in JSON strings around waiver",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    body_override=(
                        "先写说明再放标头\n"
                        '<!-- lh:v1 {"kind":"ruling","before":"`","waiver":null,"after":"`"} -->\n总镖头裁决：撤销 #200'
                    ),
                ),
            ),
            (
                "non-first-line header with embedded --> inside JSON string before waiver",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    body_override=(
                        "先写说明再放标头\n"
                        '<!-- lh:v1 {"kind":"ruling","context":"输入含 --> 标记","waiver":null} -->\n总镖头裁决：撤销 #200'
                    ),
                ),
            ),
            (
                "unclosed quoted fence does not swallow unquoted header on next line",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    body_override=(
                        "> ```json\n"
                        "> 引用里未闭合示例\n"
                        '<!-- lh:v1 {"kind":"ruling","waiver":null} -->\n总镖头裁决：撤销 #200'
                    ),
                ),
            ),
            (
                "oversized 4301-digit milestone in comment waiver",
                self._comment_waiver_obj(
                    issue=200,
                    comment_id=9100,
                    milestone="v" + ("1" * 4301) + ".0",
                ),
            ),
            (
                "explicit waiver=null revocation",
                self._comment_waiver_obj(issue=200, comment_id=9100, waiver_override=None),
            ),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            work, _, head_sha, commits, tree_sha = self._build_synced_repo(
                Path(tmp),
                extra_commits=1,
                waiver=file_waiver,
            )
            with _fixed_repo_server(work, head_sha) as srv:
                for label, bad_latest in bad_latest_cases:
                    with self.subTest(case=label):
                        routes = self._standard_routes(
                            head_sha=head_sha,
                            commits=commits,
                            tree_sha=tree_sha,
                            target_issue=200,
                            mac_seconds=450,
                            win_seconds=350,
                            waiver_comment=file_ruling,
                            target_comments=[older_valid_comment, bad_latest],
                        )
                        srv.routes = routes
                        srv.calls.clear()
                        rc, payload = health_gate.run_check(
                            repo_root=work,
                            repo="xxn971205/xxn-lite-loop",
                            target_issue=200,
                            milestone="v4.1",
                            client=health_gate.GitHubClient(api_base=srv.base_url),
                            today_utc=dt.date(2026, 12, 15),
                        )
                        self.assertEqual(rc, 2, f"{label}: expected exit 2, got {payload}")
                        self.assertEqual(payload["status"], "due", f"{label}: {payload}")

    def test_dual_path_allow_and_terminal_invalidation_with_single_fetch(self) -> None:
        file_waiver = _sample_waiver(
            ruling_issue=200,
            ruling_comment_id="8001",
            target_issue=200,
            milestone="v4.1",
            triggers=["cadence_milestone", "fast_macos"],
            expires_at="2026-12-20",
        )
        file_ruling = _ruling_comment_obj(
            issue=200,
            comment_id=8001,
            body='<!-- lh:v1 {"kind":"ruling","decisions":["W1"]} -->\n总镖头裁决：批准 #200 一次性豁免。',
        )
        comment_waiver = self._comment_waiver_obj(issue=200, comment_id=9001)

        ordinary_auth_comment = _ruling_comment_obj(
            issue=200,
            comment_id=9500,
            body=(
                '<!-- lh:v1 {"v":1,"kind":"ruling","scope":"protected-health-gate-files","issue":200} -->\n'
                '总镖头裁决：批准修改受保护文件，原 "waiver" 字段保留不变。'
            ),
        )
        ordinary_lh_v2_waiver_value = _ruling_comment_obj(
            issue=200,
            comment_id=95001,
            body='<!-- lh:v2 {"kind":"ruling","scope":"waiver"} -->\n普通非豁免说明',
        )
        ordinary_broken_waiver_value = _ruling_comment_obj(
            issue=200,
            comment_id=95002,
            body='<!-- lh:v1 {"kind":"ruling","scope":"waiver", broken} -->\n普通非豁免说明',
        )
        ordinary_array_waiver_literal = _ruling_comment_obj(
            issue=200,
            comment_id=95003,
            body='<!-- lh:v1 ["a", "waiver"] -->\n数组字面量非豁免对象',
        )
        ordinary_object_array_waiver_broken = _ruling_comment_obj(
            issue=200,
            comment_id=95004,
            body='<!-- lh:v1 {"kind":"ruling","tags":["a","waiver"], broken} -->\n数组元素非顶层键',
        )
        ordinary_nested_waiver_key_broken = _ruling_comment_obj(
            issue=200,
            comment_id=95005,
            body='<!-- lh:v1 {"kind":"ruling","meta":{"waiver":true}, broken} -->\n嵌套对象键非顶层键',
        )
        ordinary_unquoted_waiver_value = _ruling_comment_obj(
            issue=200,
            comment_id=95006,
            body='<!-- lh:v1 {"kind":"ruling","scope": waiver} -->\n值位置裸词非键',
        )
        ordinary_value_with_extra_colon_unquoted = _ruling_comment_obj(
            issue=200,
            comment_id=95009,
            body='<!-- lh:v1 {"kind":"ruling","scope":waiver:null} -->\n值后多余冒号非键',
        )
        ordinary_value_with_extra_colon_quoted = _ruling_comment_obj(
            issue=200,
            comment_id=95010,
            body='<!-- lh:v1 {"kind":"ruling","scope":"waiver":null} -->\n引号值后多余冒号非键',
        )
        owner_blockquoted_fenced_example = {
            "id": 95011,
            "issue_url": "https://api.github.com/repos/xxn971205/xxn-lite-loop/issues/200",
            "user": {"login": "xxn971205"},
            "author_association": "OWNER",
            "body": (
                "> ```json\n"
                '> <!-- lh:v1 {"kind":"ruling","waiver":null} -->\n'
                "> ```\n"
            ),
        }
        stage_receipt_inline_backtick_example = {
            "id": 95007,
            "issue_url": "https://api.github.com/repos/xxn971205/xxn-lite-loop/issues/200",
            "user": {"login": "xxn971205"},
            "author_association": "OWNER",
            "body": (
                "**【Loop】回执 · 2 · 完成**\n\n"
                '支持直读 `<!-- lh:v1 {"kind":"ruling","waiver":{...}} -->` 豁免评论，'
                '并引用双反引号示例 `` `<!-- lh:v1 {"kind":"ruling","waiver":{...}} -->` ``。\n\n'
                "<!-- loop:v1\n"
                + json.dumps(
                    {
                        "v": 1,
                        "kind": "receipt",
                        "key": "receipt:2#1",
                        "by": "阶段",
                        "status": "完成",
                        "evidence": (
                            '校验 `<!-- lh:v1 {"kind":"ruling","waiver":{...}} -->` 与 '
                            '<!-- lh:v1 {"kind":"ruling","waiver":null} --> 双示例'
                        ),
                    },
                    ensure_ascii=False,
                )
                + "\n-->"
            ),
        }
        owner_fenced_code_example = {
            "id": 95008,
            "issue_url": "https://api.github.com/repos/xxn971205/xxn-lite-loop/issues/200",
            "user": {"login": "xxn971205"},
            "author_association": "OWNER",
            "body": (
                "文档模板示例：\n"
                "```json\n"
                '<!-- lh:v1 {"kind":"ruling","waiver":{"targetIssue":200}} -->\n'
                "```\n"
                "~~~markdown\n"
                '<!-- lh:v2 {"kind":"ruling","waiver" null} -->\n'
                "~~~\n"
            ),
        }
        non_owner_forged_waiver = self._comment_waiver_obj(
            issue=200,
            comment_id=9501,
            login="other-user",
            assoc="MEMBER",
            waiver_override=None,
        )
        wrong_login_owner_waiver = self._comment_waiver_obj(
            issue=200,
            comment_id=9502,
            login="spoofed-owner",
            assoc="OWNER",
            waiver_override=None,
        )
        contributor_lh_terminal = {
            "id": 9503,
            "issue_url": "https://api.github.com/repos/xxn971205/xxn-lite-loop/issues/200",
            "user": {"login": "contrib"},
            "author_association": "CONTRIBUTOR",
            "body": '<!-- lh:v1 {"kind":"receipt","acceptance_report":"/tmp/fake.md"} -->\nfake',
        }
        missing_assoc_lh_terminal = {
            "id": 9504,
            "issue_url": "https://api.github.com/repos/xxn971205/xxn-lite-loop/issues/200",
            "user": {"login": "anon"},
            "body": '<!-- lh:v1 {"kind":"receipt","acceptance_report":"/tmp/fake2.md"} -->\nfake',
        }
        collaborator_loop_close = self._loop_v1_comment(
            comment_id=9505,
            assoc="COLLABORATOR",
            login="collab-user",
            record={"v": 1, "kind": "close", "key": "close:1", "by": "搭档", "result": "完成"},
        )
        member_loop_close = self._loop_v1_comment(
            comment_id=9506,
            assoc="MEMBER",
            login="member-user",
            record={"v": 1, "kind": "close", "key": "close:2", "by": "调度", "result": "完成"},
        )
        malformed_closes = [
            self._loop_v1_comment(
                comment_id=9507,
                record={"kind": "close", "key": "close:no-v", "by": "搭档", "result": "完成"},
            ),
            self._loop_v1_comment(
                comment_id=9508,
                record={"v": 1, "kind": "close", "by": "搭档", "result": "完成"},
            ),
            self._loop_v1_comment(
                comment_id=9509,
                record={"v": 1, "kind": "close", "key": "close:no-result", "by": "搭档"},
            ),
            self._loop_v1_comment(
                comment_id=9510,
                record={"v": 1, "kind": "close", "key": "close:bad-refs", "by": "搭档", "result": "完成", "refs": "bad"},
            ),
            self._loop_v1_comment(
                comment_id=9511,
                record={"v": 1, "kind": "close", "key": "close:bad-refs-item", "by": "搭档", "result": "完成", "refs": [123]},
            ),
            self._loop_v1_comment(
                comment_id=9513,
                record={"v": 1, "kind": "close", "key": "close:null-refs", "by": "搭档", "result": "完成", "refs": None},
            ),
            self._loop_v1_comment(
                comment_id=9514,
                record={"v": True, "kind": "close", "key": "close:bool-v", "by": "搭档", "result": "完成"},
            ),
            self._loop_v1_comment(
                comment_id=9512,
                record={"v": 1, "kind": "close", "key": "close:bad-by", "by": "阶段", "result": "完成"},
            ),
            self._loop_v1_comment(
                comment_id=9515,
                record={"v": 1, "kind": "close", "key": "close:list-by", "by": ["搭档"], "result": "完成"},
            ),
            self._loop_v1_comment(
                comment_id=9516,
                record={"v": 1, "kind": "close", "key": "close:dict-by", "by": {"role": "搭档"}, "result": "完成"},
            ),
            {
                "id": 9517,
                "issue_url": "https://api.github.com/repos/xxn971205/xxn-lite-loop/issues/200",
                "user": {"login": "xxn971205"},
                "author_association": "OWNER",
                "body": "<!-- loop:v1\n" + ("[" * 1200) + "1" + ("]" * 1200) + "\n-->",
            },
        ]
        voided_close = self._loop_v1_comment(
            comment_id=9520,
            record={"v": 1, "kind": "close", "key": "close:voided", "by": "搭档", "result": "完成"},
        )
        valid_single_void = self._loop_v1_comment(
            comment_id=9521,
            record={"v": 1, "kind": "void", "key": "void:9520", "by": "搭档", "comment": 9520},
        )
        stage_loop_receipt = self._loop_v1_comment(
            comment_id=9522,
            record={"v": 1, "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "status": "完成"},
        )

        allow_extra_comments = [
            ordinary_auth_comment,
            ordinary_lh_v2_waiver_value,
            ordinary_broken_waiver_value,
            ordinary_array_waiver_literal,
            ordinary_object_array_waiver_broken,
            ordinary_nested_waiver_key_broken,
            ordinary_unquoted_waiver_value,
            ordinary_value_with_extra_colon_unquoted,
            ordinary_value_with_extra_colon_quoted,
            stage_receipt_inline_backtick_example,
            owner_fenced_code_example,
            owner_blockquoted_fenced_example,
            non_owner_forged_waiver,
            wrong_login_owner_waiver,
            contributor_lh_terminal,
            missing_assoc_lh_terminal,
            collaborator_loop_close,
            member_loop_close,
            *malformed_closes,
            voided_close,
            valid_single_void,
            stage_loop_receipt,
        ]

        active_close_partner = self._loop_v1_comment(
            comment_id=9600,
            record={"v": 1, "kind": "close", "key": "close:real", "by": "搭档", "result": "完成", "refs": ["receipt:5#1"]},
            trailing="\n备注：--> 之后的附加说明行。",
        )
        active_close_scheduler = self._loop_v1_comment(
            comment_id=9601,
            record={"v": 1, "kind": "close", "key": "close:sched", "by": "调度", "result": "放弃"},
        )
        fake_voids_on_close = [
            ("void missing v", self._loop_v1_comment(comment_id=9610, record={"kind": "void", "key": "void:1", "by": "搭档", "comment": 9600})),
            ("void missing key", self._loop_v1_comment(comment_id=9611, record={"v": 1, "kind": "void", "by": "搭档", "comment": 9600})),
            ("void comment=0", self._loop_v1_comment(comment_id=9612, record={"v": 1, "kind": "void", "key": "void:2", "by": "搭档", "comment": 0})),
            ("void comment=-1", self._loop_v1_comment(comment_id=9613, record={"v": 1, "kind": "void", "key": "void:3", "by": "搭档", "comment": -1})),
            ("void comment=True", self._loop_v1_comment(comment_id=9614, record={"v": 1, "kind": "void", "key": "void:4", "by": "搭档", "comment": True})),
            ("void comment=False", self._loop_v1_comment(comment_id=9616, record={"v": 1, "kind": "void", "key": "void:6", "by": "搭档", "comment": False})),
            ("void by scheduler", self._loop_v1_comment(comment_id=9615, record={"v": 1, "kind": "void", "key": "void:5", "by": "调度", "comment": 9600})),
        ]
        double_hop_unvoid = [
            self._loop_v1_comment(comment_id=9700, record={"v": 1, "kind": "close", "key": "close:dh", "by": "搭档", "result": "完成"}),
            self._loop_v1_comment(comment_id=9701, record={"v": 1, "kind": "void", "key": "void:9700", "by": "搭档", "comment": 9700}),
            self._loop_v1_comment(comment_id=9702, record={"v": 1, "kind": "void", "key": "void:9701", "by": "搭档", "comment": 9701}),
        ]
        valid_lh_terminal = {
            "id": 9800,
            "issue_url": "https://api.github.com/repos/xxn971205/xxn-lite-loop/issues/200",
            "user": {"login": "trusted-member"},
            "author_association": "MEMBER",
            "body": '<!-- lh:v1 {"kind":"receipt","acceptance_report":"/abs/report.md"} -->\n终局回执',
        }

        for path_mode in ("comment", "file"):
            with tempfile.TemporaryDirectory() as tmp:
                work, _, head_sha, commits, tree_sha = self._build_synced_repo(
                    Path(tmp),
                    extra_commits=1,
                    waiver=file_waiver if path_mode == "file" else None,
                )
                base_comments = [comment_waiver] if path_mode == "comment" else []
                expected_cid = "9001" if path_mode == "comment" else "8001"

                with self.subTest(path=path_mode, case="allow_group"):
                    routes = self._standard_routes(
                        head_sha=head_sha,
                        commits=commits,
                        tree_sha=tree_sha,
                        target_issue=200,
                        mac_seconds=450,
                        win_seconds=350,
                        waiver_comment=file_ruling if path_mode == "file" else None,
                        target_comments=[*base_comments, *allow_extra_comments],
                    )
                    with _LocalGitHubServer(routes) as srv:
                        rc, payload = health_gate.run_check(
                            repo_root=work,
                            repo="xxn971205/xxn-lite-loop",
                            target_issue=200,
                            milestone="v4.1",
                            client=health_gate.GitHubClient(api_base=srv.base_url),
                            today_utc=dt.date(2026, 12, 15),
                        )
                        self.assertEqual(rc, 0, payload)
                        self.assertEqual(payload["status"], "waived")
                        self.assertEqual(payload["waiverCommentId"], expected_cid)
                        comment_fetches = [c for c in srv.calls if "/issues/200/comments" in c]
                        self.assertEqual(len(comment_fetches), 1, comment_fetches)

                block_cases: list[tuple[str, list[dict[str, Any]]]] = [
                    ("active loop:v1 close by partner with trailing note", [active_close_partner]),
                    ("active loop:v1 close by scheduler", [active_close_scheduler]),
                    *[(lbl, [active_close_partner, fv]) for lbl, fv in fake_voids_on_close],
                    ("double-hop unvoid restores close", double_hop_unvoid),
                    ("valid lh:v1 terminal receipt", [valid_lh_terminal]),
                ]
                with _fixed_repo_server(work, head_sha) as srv:
                    for label, extra in block_cases:
                        with self.subTest(path=path_mode, case=label):
                            routes = self._standard_routes(
                                head_sha=head_sha,
                                commits=commits,
                                tree_sha=tree_sha,
                                target_issue=200,
                                mac_seconds=450,
                                win_seconds=350,
                                waiver_comment=file_ruling if path_mode == "file" else None,
                                target_comments=[*base_comments, *extra],
                            )
                            srv.routes = routes
                            srv.calls.clear()
                            rc, payload = health_gate.run_check(
                                repo_root=work,
                                repo="xxn971205/xxn-lite-loop",
                                target_issue=200,
                                milestone="v4.1",
                                client=health_gate.GitHubClient(api_base=srv.base_url),
                                today_utc=dt.date(2026, 12, 15),
                            )
                            self.assertEqual(rc, 2, f"{path_mode}/{label}: {payload}")
                            self.assertEqual(payload["status"], "due", f"{path_mode}/{label}: {payload}")
                            comment_fetches = [c for c in srv.calls if "/issues/200/comments" in c]
                            self.assertEqual(len(comment_fetches), 1, comment_fetches)

                with self.subTest(path=path_mode, case="pagination_overflow"):
                    ov_routes = self._standard_routes(
                        head_sha=head_sha,
                        commits=commits,
                        tree_sha=tree_sha,
                        target_issue=200,
                        mac_seconds=450,
                        win_seconds=350,
                        waiver_comment=file_ruling if path_mode == "file" else None,
                    )
                    with _LocalGitHubServer(ov_routes) as srv:
                        for page in range(1, 22):
                            key = (
                                "/repos/xxn971205/xxn-lite-loop/issues/200/comments?per_page=100"
                                if page == 1
                                else f"/repos/xxn971205/xxn-lite-loop/issues/200/comments?per_page=100&page={page}"
                            )
                            next_link = f'<{srv.base_url}/repos/xxn971205/xxn-lite-loop/issues/200/comments?per_page=100&page={page + 1}>; rel="next"'
                            ov_routes[key] = (200, base_comments if page == 1 else [], {"Link": next_link})
                        rc_ov, payload_ov = health_gate.run_check(
                            repo_root=work,
                            repo="xxn971205/xxn-lite-loop",
                            target_issue=200,
                            milestone="v4.1",
                            client=health_gate.GitHubClient(api_base=srv.base_url),
                            today_utc=dt.date(2026, 12, 15),
                        )
                        self.assertEqual(rc_ov, 2, payload_ov)
                        self.assertEqual(payload_ov["status"], "unknown", payload_ov)

                with self.subTest(path=path_mode, case="unknown_overrides_waiver"):
                    unk_routes = self._standard_routes(
                        head_sha=head_sha,
                        commits=commits,
                        tree_sha=tree_sha,
                        target_issue=200,
                        mac_seconds=450,
                        win_seconds=350,
                        include_win=False,
                        waiver_comment=file_ruling if path_mode == "file" else None,
                        target_comments=base_comments,
                    )
                    with _LocalGitHubServer(unk_routes) as srv:
                        rc_u, payload_u = health_gate.run_check(
                            repo_root=work,
                            repo="xxn971205/xxn-lite-loop",
                            target_issue=200,
                            milestone="v4.1",
                            client=health_gate.GitHubClient(api_base=srv.base_url),
                            today_utc=dt.date(2026, 12, 15),
                        )
                        self.assertEqual(rc_u, 2, payload_u)
                        self.assertEqual(payload_u["status"], "unknown", payload_u)

        with tempfile.TemporaryDirectory() as tmp:
            work, _, head_sha, commits, tree_sha = self._build_synced_repo(Path(tmp), extra_commits=1, waiver=None)
            forged_valid = self._comment_waiver_obj(issue=200, comment_id=9901, login="attacker", assoc="MEMBER")
            routes = self._standard_routes(
                head_sha=head_sha,
                commits=commits,
                tree_sha=tree_sha,
                target_issue=200,
                mac_seconds=450,
                win_seconds=350,
                target_comments=[forged_valid],
            )
            with _LocalGitHubServer(routes) as srv:
                rc_f, payload_f = health_gate.run_check(
                    repo_root=work,
                    repo="xxn971205/xxn-lite-loop",
                    target_issue=200,
                    milestone="v4.1",
                    client=health_gate.GitHubClient(api_base=srv.base_url),
                    today_utc=dt.date(2026, 12, 15),
                )
                self.assertEqual(rc_f, 2, payload_f)
                self.assertEqual(payload_f["status"], "due")

    def test_oversized_milestone_returns_controlled_policy_error_in_cli_and_observe(self) -> None:
        huge_milestone = "v" + ("1" * 4301) + ".0"
        expected_keys = {
            "schemaVersion",
            "mode",
            "status",
            "headSha",
            "targetIssue",
            "milestone",
            "baselineSha",
            "prCount",
            "fastMs",
            "triggers",
            "errors",
            "waiverCommentId",
            "evidence",
        }
        with self.assertRaises(health_gate.PolicyError):
            health_gate.parse_milestone(huge_milestone)

        with tempfile.TemporaryDirectory() as tmp:
            work, _, _, _, _ = self._build_synced_repo(Path(tmp), extra_commits=1, waiver=None)
            out = io.StringIO()
            with redirect_stdout(out):
                rc = health_gate.main(
                    [
                        "check",
                        "--repo-root",
                        str(work),
                        "--target-issue",
                        "200",
                        "--milestone",
                        huge_milestone,
                        "--json",
                    ]
                )
            self.assertEqual(rc, 2)
            payload = json.loads(out.getvalue())
            self.assertEqual(set(payload.keys()), expected_keys)
            self.assertEqual(payload["status"], "unknown")
            self.assertTrue(payload["errors"], payload)

            bad_policy = _base_policy("a" * 40, next_ms=huge_milestone)
            (work / "policy" / "health-check.json").write_text(
                json.dumps(bad_policy, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            rc_obs, payload_obs, line_obs = health_gate.observe_health(
                repo_root=work,
                fast_seconds=10.0,
                platform_override="macos",
            )
            self.assertEqual(rc_obs, 0)
            self.assertEqual(set(payload_obs.keys()), expected_keys)
            self.assertEqual(payload_obs["status"], "unknown")
            self.assertTrue(line_obs.startswith("WARNING: health-check observe unknown"))

    def test_verify_policy_two_hop_protected_upgrade_and_post_close_prs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            work, _ = _init_repo_with_origin(tmp_path)
            s0 = _commit_files(work, {"README.md": "init\n"}, "init")
            base_waiver = _sample_waiver(
                ruling_issue=168,
                ruling_comment_id="7701517672",
                target_issue=168,
                milestone="v4.0",
                triggers=["fast_windows", "fast_macos"],
                expires_at="2026-12-21",
            )
            base_pol = _base_policy(
                s0,
                last_issue=157,
                ruling_comment_id="7666655196",
                macos_s=380,
                windows_s=450,
                waiver=base_waiver,
            )
            s_main = _commit_files(
                work,
                {
                    "policy/health-check.json": json.dumps(base_pol, indent=2) + "\n",
                    "gate/health_gate.py": (REPO_ROOT / "gate" / "health_gate.py").read_text(encoding="utf-8"),
                    "docs/testing-health-standard.md": (REPO_ROOT / "docs" / "testing-health-standard.md").read_text(encoding="utf-8"),
                },
                "main baseline",
            )
            s_loop_32 = _commit_files(work, {"src_feature.txt": "3.1+3.2\n"}, "stage 3.1 and 3.2")

            pol_33 = dict(base_pol)
            pol_33["lastCheckedIssue"] = 168
            pol_33["rulingCommentId"] = "7707663147"
            s_hop1 = _commit_files(
                work,
                {
                    "policy/health-check.json": json.dumps(pol_33, indent=2) + "\n",
                    "gate/health_gate.py": (REPO_ROOT / "gate" / "health_gate.py").read_text(encoding="utf-8") + "\n# upgraded\n",
                    "docs/testing-health-standard.md": (REPO_ROOT / "docs" / "testing-health-standard.md").read_text(encoding="utf-8") + "\n",
                },
                "stage 3.3 protected health gate upgrade",
            )

            auth_comment_valid = _ruling_comment_obj(
                issue=168,
                comment_id=7707663147,
                body='<!-- lh:v1 {"v":1,"kind":"ruling","scope":"protected-health-gate-files","issue":168} -->\n总镖头裁决：批准阶段 3.3 修改受保护体检文件。',
            )
            auth_comment_no_marker = _ruling_comment_obj(
                issue=168,
                comment_id=7707663147,
                body='<!-- lh:v1 {"v":1,"kind":"ruling","scope":"protected-health-gate-files","issue":168} -->\n批准阶段 3.3 修改受保护体检文件。',
            )
            open_168_routes = {
                "/repos/xxn971205/xxn-lite-loop/issues/comments/7707663147": (200, auth_comment_valid),
                "/repos/xxn971205/xxn-lite-loop/issues/168": (200, {"number": 168, "state": "open"}),
            }

            def _run_trusted_base_verify(base_sha: str, head_sha: str, api_base: str) -> tuple[int, dict[str, Any]]:
                trusted_script = tmp_path / f"trusted-{base_sha[:8]}.py"
                trusted_script.write_text(_git(work, "show", f"{base_sha}:gate/health_gate.py"), encoding="utf-8")
                env = os.environ.copy()
                env["HEALTH_GATE_GITHUB_API_URL"] = api_base
                env["PYTHONUTF8"] = "1"
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(trusted_script),
                        "verify-policy",
                        "--repo-root",
                        str(work),
                        "--repo",
                        "xxn971205/xxn-lite-loop",
                        "--base-sha",
                        base_sha,
                        "--head-sha",
                        head_sha,
                        "--event",
                        "pull_request",
                        "--json",
                    ],
                    cwd=str(work),
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                )
                return proc.returncode, json.loads(proc.stdout)

            with _LocalGitHubServer(open_168_routes) as srv:
                rc1, p1 = _run_trusted_base_verify(s_loop_32, s_hop1, srv.base_url)
                self.assertEqual(rc1, 0, p1)

            with _LocalGitHubServer(open_168_routes) as srv:
                rc2, p2 = _run_trusted_base_verify(s_main, s_hop1, srv.base_url)
                self.assertEqual(rc2, 0, p2)

            closed_168_routes = {
                **open_168_routes,
                "/repos/xxn971205/xxn-lite-loop/issues/168": (200, {"number": 168, "state": "closed"}),
            }
            with _LocalGitHubServer(closed_168_routes) as srv:
                rc2_closed, p2_closed = _run_trusted_base_verify(s_main, s_hop1, srv.base_url)
                self.assertEqual(rc2_closed, 2, p2_closed)

            no_marker_routes = {
                "/repos/xxn971205/xxn-lite-loop/issues/comments/7707663147": (200, auth_comment_no_marker),
                "/repos/xxn971205/xxn-lite-loop/issues/168": (200, {"number": 168, "state": "open"}),
            }
            with _LocalGitHubServer(no_marker_routes) as srv:
                rc2_nm, p2_nm = _run_trusted_base_verify(s_main, s_hop1, srv.base_url)
                self.assertEqual(rc2_nm, 2, p2_nm)
                self.assertIn("总镖头裁决", "\n".join(p2_nm["errors"]))

            s_hop3 = _commit_files(work, {"ordinary.txt": "business change\n"}, "ordinary PR after close")
            dead_client = health_gate.GitHubClient(api_base="http://127.0.0.1:1", timeout_s=0.2)
            rc3, p3 = health_gate.verify_policy(
                repo_root=work,
                repo="xxn971205/xxn-lite-loop",
                base_sha=s_hop1,
                head_sha=s_hop3,
                event="pull_request",
                client=dead_client,
            )
            self.assertEqual(rc3, 0, p3)

            pol_next = _base_policy(
                s_hop3,
                last_issue=210,
                ruling_comment_id="8800112233",
                macos_s=360,
                windows_s=420,
                waiver=None,
            )
            s_hop4 = _commit_files(
                work,
                {"policy/health-check.json": json.dumps(pol_next, indent=2) + "\n"},
                "next health-check baseline refresh",
            )
            next_hc_routes = {
                "/repos/xxn971205/xxn-lite-loop/issues/comments/8800112233": (
                    200,
                    _ruling_comment_obj(issue=210, comment_id=8800112233),
                ),
                "/repos/xxn971205/xxn-lite-loop/issues/210": (200, {"number": 210, "state": "open"}),
            }
            with _LocalGitHubServer(next_hc_routes) as srv:
                rc4, p4 = _run_trusted_base_verify(s_hop3, s_hop4, srv.base_url)
                self.assertEqual(rc4, 0, p4)


class TestOfflineObserveAndHygiene(unittest.TestCase):
    def test_observe_is_strictly_offline_in_process_and_always_exits_0(self) -> None:
        def _forbid_network(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("observe must never access the network")

        with mock.patch("urllib.request.urlopen", side_effect=_forbid_network):
            # On real repo: only assert Soft-in-Flight invariants that stay green even when cadence later becomes due
            t0 = time.perf_counter()
            rc_real, payload_real, line_real = health_gate.observe_health(
                repo_root=REPO_ROOT,
                fast_seconds=120.0,
                platform_override="macos",
            )
            elapsed_s = time.perf_counter() - t0
            self.assertEqual(rc_real, 0)
            self.assertEqual(payload_real["mode"], "observe")
            allowed_statuses = ("ok", "due", "unknown") if health_gate.git_is_shallow(REPO_ROOT) else ("ok", "due")
            self.assertIn(payload_real["status"], allowed_statuses)
            self.assertTrue(
                line_real.startswith("health-check observe: ok")
                or line_real.startswith("WARNING: health-check due (")
                or (health_gate.git_is_shallow(REPO_ROOT) and line_real.startswith("WARNING: health-check observe unknown")),
                line_real,
            )
            self.assertLess(elapsed_s, 1.0, f"in-process observe unexpectedly slow: {elapsed_s:.3f}s")

            # Soft LOC evidence present and never generates hard triggers
            loc_ev = next((e for e in payload_real["evidence"] if e.get("id") == "soft_loc"), None)
            self.assertIsNotNone(loc_ev)
            assert loc_ev is not None
            self.assertGreater(loc_ev["prodLoc"], 0)
            self.assertGreater(loc_ev["unitLoc"], 0)
            self.assertIsNotNone(loc_ev["testToProdRatio"])

            # Deterministic ok / fast-due / cadence-due checks in isolated temp git repo (never rots with repo history)
            with tempfile.TemporaryDirectory() as tmp:
                work, _ = _init_repo_with_origin(Path(tmp))
                base_sha = _commit_files(
                    work,
                    {
                        "src/xxn_lite_loop/mod.py": "x = 1\n" * 10,
                        "gate/tests/test_mod.py": "y = 1\n" * 5,
                    },
                    "init",
                )
                pol = _base_policy(base_sha, max_prs=3, macos_s=420, windows_s=540)
                _commit_files(work, {"policy/health-check.json": json.dumps(pol) + "\n"}, "add policy")

                rc_ok, payload_ok, line_ok = health_gate.observe_health(
                    repo_root=work,
                    fast_seconds=120.0,
                    platform_override="macos",
                )
                self.assertEqual(rc_ok, 0)
                self.assertEqual(payload_ok["status"], "ok")
                self.assertEqual(payload_ok["prCount"], 1)
                self.assertEqual(payload_ok["triggers"], [])
                self.assertIn("health-check observe: ok", line_ok)

                # Exceeding fast threshold -> due warning with exact fast_macos trigger, still rc=0
                rc_due, payload_due, line_due = health_gate.observe_health(
                    repo_root=work,
                    fast_seconds=425.0,
                    platform_override="macos",
                )
                self.assertEqual(rc_due, 0)
                self.assertEqual(payload_due["status"], "due")
                self.assertEqual(payload_due["triggers"], ["fast_macos"])
                self.assertTrue(line_due.startswith("WARNING: health-check due ("))

                # Reaching cadence threshold (3 commits >= maxPrsSinceLastCheck=3) -> due warning, still rc=0
                _commit_files(work, {"a.txt": "2\n"}, "c2")
                _commit_files(work, {"b.txt": "3\n"}, "c3")
                rc_cad, payload_cad, line_cad = health_gate.observe_health(
                    repo_root=work,
                    fast_seconds=120.0,
                    platform_override="macos",
                )
                self.assertEqual(rc_cad, 0)
                self.assertEqual(payload_cad["status"], "due")
                self.assertEqual(payload_cad["prCount"], 3)
                self.assertEqual(payload_cad["triggers"], ["cadence_prs"])
                self.assertTrue(line_cad.startswith("WARNING: health-check due ("))

            # Missing policy -> unknown warning but still rc=0
            with tempfile.TemporaryDirectory() as tmp:
                rc_missing, payload_missing, line_missing = health_gate.observe_health(
                    repo_root=Path(tmp),
                    fast_seconds=10.0,
                    platform_override="windows",
                )
                self.assertEqual(rc_missing, 0)
                self.assertEqual(payload_missing["status"], "unknown")
                self.assertTrue(line_missing.startswith("WARNING: health-check observe unknown"))

            # CLI observe --json emits single valid JSON object and rc=0
            out = io.StringIO()
            with redirect_stdout(out):
                cli_rc = health_gate.main(["observe", "--fast-seconds", "10", "--platform", "macos", "--json"])
            self.assertEqual(cli_rc, 0)
            parsed = json.loads(out.getvalue())
            self.assertEqual(parsed["schemaVersion"], 1)
            self.assertEqual(parsed["mode"], "observe")

    def test_health_gate_is_pure_stdlib_and_zero_product_intrusion(self) -> None:
        source = (REPO_ROOT / "gate" / "health_gate.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        allowed = frozenset(sys.stdlib_module_names) | {"__future__"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", 1)[0]
                    self.assertIn(root, allowed, f"gate/health_gate.py must be pure stdlib, found import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "gate/health_gate.py must not use relative imports")
                if node.module:
                    root = node.module.split(".", 1)[0]
                    self.assertIn(root, allowed, f"gate/health_gate.py must be pure stdlib, found from {node.module}")

        # Must not be included in wheel packages
        pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertNotIn("health_gate", pyproject)
        self.assertNotIn("health-check.json", pyproject)

    def test_decision_18_and_forbidden_token_hygiene_on_standard_policy_and_agents(self) -> None:
        strict_forbidden_re = re.compile(
            r"\.mjs\b|xxnBot|pstack-t3|poteto-mode|delegate_task|t3_thread_|acp-mcp-call|授权主控|route\.py|shipping\.md",
            re.IGNORECASE,
        )
        for rel in ("docs/testing-health-standard.md", "policy/health-check.json"):
            path = REPO_ROOT / rel
            self.assertTrue(path.is_file(), f"missing {rel}")
            text = path.read_text(encoding="utf-8")
            self.assertEqual(check_no_host_call_table(text), [], f"{rel} failed Decision #18 host call table check")
            self.assertEqual(
                check_no_host_or_model_binding(text, label=rel),
                [],
                f"{rel} failed Decision #18 host/model binding check",
            )
            match = strict_forbidden_re.search(text)
            self.assertIsNone(match, f"{rel} contains forbidden token: {match.group(0) if match else ''!r}")

        agents_text = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        self.assertEqual(check_no_host_call_table(agents_text), [])
        self.assertEqual(check_no_host_or_model_binding(agents_text, label="AGENTS.md"), [])
        self.assertIn("docs/testing-health-standard.md", agents_text)
        self.assertIn("policy/health-check.json", agents_text)
        self.assertIn("gate/health_gate.py", agents_text)

        # .xxn-loop/ still contains only hints.md
        dot_loop = sorted(p.name for p in (REPO_ROOT / ".xxn-loop").iterdir())
        self.assertEqual(dot_loop, ["hints.md"])

    def test_single_macos_job_extracts_only_run_fast_gate_step_elapsed_ms(self) -> None:
        base_time = dt.datetime(2026, 12, 18, 0, 0, 0, tzinfo=dt.timezone.utc)

        def _step(name: str, start_s: int, end_s: int) -> dict[str, Any]:
            return {
                "name": name,
                "status": "completed",
                "conclusion": "success",
                "started_at": (base_time + dt.timedelta(seconds=start_s)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "completed_at": (base_time + dt.timedelta(seconds=end_s)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }

        merged_macos_job = {
            "name": "Fast Gate (macos-latest)",
            "status": "completed",
            "conclusion": "success",
            "steps": [
                _step("Verify loop CLI entrypoint", 0, 5),
                _step("Run fast gate", 5, 205),
                _step("Build 4.1.0 wheel", 205, 210),
                _step("Stage cleanroom bundle outside source tree (POSIX)", 210, 212),
                _step("Cold-install and verify outside source tree without system python3 (POSIX)", 212, 242),
                _step("Run non-core scenarios gate", 242, 842),
            ],
        }
        self.assertEqual(health_gate._extract_step_elapsed_ms(merged_macos_job, "Run fast gate"), 200_000)


if __name__ == "__main__":
    unittest.main()
