"""Tests for full-URL immutable HTTP ETag/304 read-only cache (TE-1, TE-2, TE-3)."""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Sequence
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop.commands_query import cmd_next, cmd_status  # noqa: E402
from xxn_lite_loop.forge_github import GitHubForge  # noqa: E402
from xxn_lite_loop.forge_gitlab import GitLabForge  # noqa: E402
from xxn_lite_loop.forge_http import CliHttpClient, run_readonly_bounded  # noqa: E402
from xxn_lite_loop.http_etag_cache import (  # noqa: E402
    build_etag_cache_key,
    canonicalize_full_url,
    compute_identity_fingerprint,
    readonly_etag_cache_scope,
)
from xxn_lite_loop.patrol import cmd_patrol  # noqa: E402
from xxn_lite_loop.schema import render_record_comment  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore, content_digest  # noqa: E402


def _http_resp(
    status_line: str,
    body: Any = None,
    *,
    headers: dict[str, str] | None = None,
    raw_body: bytes | None = None,
) -> bytes:
    lines = [status_line]
    hdrs = dict(headers or {})
    if raw_body is not None:
        payload = raw_body
    elif body is None:
        payload = b""
    elif isinstance(body, (bytes, bytearray)):
        payload = bytes(body)
    elif isinstance(body, str):
        payload = body.encode("utf-8")
    else:
        hdrs.setdefault("Content-Type", "application/json")
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    for k, v in hdrs.items():
        lines.append(f"{k}: {v}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + payload


def _parse_cli_api_cmd(cmd: Sequence[str]) -> tuple[str, str, dict[str, str], str]:
    """Extract `(exe, method, lower_headers, endpoint)` from `gh/glab api -i ...` command."""
    exe = cmd[0]
    method = "GET"
    headers: dict[str, str] = {}
    i = 2
    while i < len(cmd) - 1:
        tok = cmd[i]
        if tok == "-X" and i + 1 < len(cmd):
            method = cmd[i + 1].upper()
            i += 2
            continue
        if tok == "-H" and i + 1 < len(cmd):
            raw_h = cmd[i + 1]
            if ":" in raw_h:
                k, v = raw_h.split(":", 1)
                headers[k.strip().lower()] = v.strip()
            i += 2
            continue
        if tok in {"--hostname", "--input"}:
            i += 2
            continue
        i += 1
    return exe, method, headers, cmd[-1]


def _dir_snapshot(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    snap: dict[str, bytes] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_dir():
            snap[f"DIR:{rel}"] = b""
        elif p.is_file():
            snap[f"FILE:{rel}"] = p.read_bytes()
    return snap


def _build_demo_issue_comments(owner: str, repo: str, issue_num: int) -> list[dict[str, Any]]:
    intake = render_record_comment(
        "ETag Demo",
        {
            "v": 1,
            "kind": "intake",
            "key": "intake:1",
            "by": "搭档",
            "stage": "",
            "attempt": 0,
            "refs": [],
            "owner": owner,
            "source": "用户",
            "repos": [repo],
            "brought": {},
            "at": "2026-01-01T00:00:00Z",
        },
        "登记正文",
    )
    plan = render_record_comment(
        "ETag Demo",
        {
            "v": 1,
            "kind": "plan",
            "key": "plan:v1",
            "by": "搭档",
            "stage": "",
            "attempt": 0,
            "refs": [],
            "version": 1,
            "tier": "直行",
            "stages": [{"id": "3.1", "name": "交付", "task": "做完", "done_when": ["通过"]}],
            "gates": {},
            "confirm": {},
            "at": "2026-01-01T00:01:00Z",
        },
        "计划正文",
    )
    return [
        {
            "id": 101,
            "user": {"login": owner},
            "author": {"username": owner},
            "body": intake,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
            "html_url": f"https://github.com/{repo}/issues/{issue_num}#issuecomment-101",
            "web_url": f"https://gitlab.example.com/{repo}/-/issues/{issue_num}#note_101",
        },
        {
            "id": 102,
            "user": {"login": owner},
            "author": {"username": owner},
            "body": plan,
            "created_at": "2026-01-01T00:01:00Z",
            "updated_at": "2026-01-01T00:01:00Z",
            "html_url": f"https://github.com/{repo}/issues/{issue_num}#issuecomment-102",
            "web_url": f"https://gitlab.example.com/{repo}/-/issues/{issue_num}#note_102",
        },
    ]


class _MockGitHubEtagServer:
    """Offline `gh api -i` runner supporting ETag/304 (with realistic `rc=1` on 304) and call auditing."""

    def __init__(self, repo: str, owner: str) -> None:
        self.repo = repo
        self.owner = owner
        self.comments = _build_demo_issue_comments(owner, repo, 1)
        self.issue_etag = '"etag-issue-v1"'
        self.list_etag = '"etag-list-v1"'
        self.comments_etag = '"etag-comments-v1"'
        self.calls: list[dict[str, Any]] = []
        self.http_304_count: int = 0

    def _issue_obj(self) -> dict[str, Any]:
        return {
            "number": 1,
            "title": "ETag Demo",
            "body": "需求正文",
            "state": "open",
            "assignees": [{"login": self.owner}],
            "labels": [{"name": "loop"}],
            "comments": len(self.comments),
            "updated_at": "2026-01-01T00:01:00Z",
            "closed_at": None,
        }

    def runner(self, cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        exe, method, headers, endpoint = _parse_cli_api_cmd(cmd)
        inm = headers.get("if-none-match")
        call_rec: dict[str, Any] = {
            "exe": exe,
            "method": method,
            "endpoint": endpoint,
            "if_none_match": inm,
            "status": 200,
        }
        self.calls.append(call_rec)

        if method == "GET" and endpoint == "user":
            return subprocess.CompletedProcess(
                list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"login": self.owner}), stderr=b""
            )

        if method == "GET" and endpoint.startswith(f"repos/{self.repo}/issues/1/comments"):
            if inm == self.comments_etag:
                self.http_304_count += 1
                call_rec["status"] = 304
                # Realistic `gh api -i` behavior on 304: rc=1, empty body, no Link header, stderr="gh: HTTP 304"
                return subprocess.CompletedProcess(
                    list(cmd),
                    1,
                    stdout=_http_resp("HTTP/2.0 304 Not Modified", None, headers={"ETag": self.comments_etag}),
                    stderr=b"gh: HTTP 304\n",
                )
            return subprocess.CompletedProcess(
                list(cmd),
                0,
                stdout=_http_resp("HTTP/2.0 200 OK", self.comments, headers={"ETag": self.comments_etag}),
                stderr=b"",
            )

        if method == "GET" and endpoint == f"repos/{self.repo}/issues/1":
            if inm == self.issue_etag:
                self.http_304_count += 1
                call_rec["status"] = 304
                return subprocess.CompletedProcess(
                    list(cmd),
                    1,
                    stdout=_http_resp("HTTP/2.0 304 Not Modified", None, headers={"ETag": self.issue_etag}),
                    stderr=b"gh: HTTP 304\n",
                )
            return subprocess.CompletedProcess(
                list(cmd),
                0,
                stdout=_http_resp("HTTP/2.0 200 OK", self._issue_obj(), headers={"ETag": self.issue_etag}),
                stderr=b"",
            )

        if method == "GET" and endpoint.startswith(f"repos/{self.repo}/issues?"):
            if inm == self.list_etag:
                self.http_304_count += 1
                call_rec["status"] = 304
                return subprocess.CompletedProcess(
                    list(cmd),
                    1,
                    stdout=_http_resp("HTTP/2.0 304 Not Modified", None, headers={"ETag": self.list_etag}),
                    stderr=b"gh: HTTP 304\n",
                )
            return subprocess.CompletedProcess(
                list(cmd),
                0,
                stdout=_http_resp("HTTP/2.0 200 OK", [self._issue_obj()], headers={"ETag": self.list_etag}),
                stderr=b"",
            )

        if method == "POST" and endpoint == f"repos/{self.repo}/issues/1/labels":
            return subprocess.CompletedProcess(
                list(cmd),
                0,
                stdout=_http_resp("HTTP/2.0 200 OK", [{"name": "loop"}, {"name": "loop:未开工"}]),
                stderr=b"",
            )

        if method == "PATCH" and endpoint.startswith(f"repos/{self.repo}/issues/comments/"):
            raw_in = kwargs.get("input") or b"{}"
            payload_in = json.loads(raw_in.decode("utf-8")) if raw_in else {}
            cid = int(endpoint.rsplit("/", 1)[1])
            for c in self.comments:
                if c["id"] == cid:
                    c["body"] = str(payload_in.get("body") or c["body"])
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", c), stderr=b""
                    )
            return subprocess.CompletedProcess(
                list(cmd),
                0,
                stdout=_http_resp("HTTP/2.0 200 OK", {"id": cid, "user": {"login": self.owner}, "body": str(payload_in.get("body") or "")}),
                stderr=b"",
            )

        if method == "DELETE" and endpoint.startswith(f"repos/{self.repo}/issues/1/labels/"):
            return subprocess.CompletedProcess(
                list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", [{"name": "loop"}]), stderr=b""
            )

        if method == "PATCH" and endpoint.startswith(f"repos/{self.repo}/issues/1"):
            return subprocess.CompletedProcess(
                list(cmd),
                0,
                stdout=_http_resp("HTTP/2.0 200 OK", self._issue_obj()),
                stderr=b"",
            )

        if method == "POST" and endpoint == f"repos/{self.repo}/issues/1/comments":
            raw_in = kwargs.get("input") or b"{}"
            payload_in = json.loads(raw_in.decode("utf-8")) if raw_in else {}
            new_cid = 200 + len(self.comments)
            new_comment = {
                "id": new_cid,
                "user": {"login": self.owner},
                "author": {"username": self.owner},
                "body": str(payload_in.get("body") or "ok"),
                "created_at": "2026-01-01T00:02:00Z",
                "updated_at": "2026-01-01T00:02:00Z",
                "html_url": f"https://github.com/{self.repo}/issues/1#issuecomment-{new_cid}",
            }
            self.comments.append(new_comment)
            return subprocess.CompletedProcess(
                list(cmd),
                0,
                stdout=_http_resp("HTTP/2.0 201 Created", new_comment),
                stderr=b"",
            )

        raise AssertionError(f"unexpected gh call: {method} {endpoint}")


class TestEtagDiskLimits(unittest.TestCase):
    def test_read_only_corruption_and_denied_replace_warn(self):
        from gate.tests.fs_fixtures import assert_bytes_unchanged, write_bytes_exact
        from xxn_lite_loop.http_etag_cache import CachedHttpEntry

        with tempfile.TemporaryDirectory() as home, redirect_stderr(io.StringIO()) as err:
            key = "e" * 64
            with readonly_etag_cache_scope(loop_home=home, persist_writes=False) as scope:
                path = scope.cache_dir / f"{key}.json"
                path.parent.mkdir(parents=True)
                write_bytes_exact(path, b"{")
                self.assertIsNone(scope.get(key))
                assert_bytes_unchanged(path, b"{")
            with readonly_etag_cache_scope(loop_home=home) as scope, mock.patch("os.replace", side_effect=PermissionError):
                scope.put(key, CachedHttpEntry("new", b"ok", {}))
                assert_bytes_unchanged(path, b"{")
            self.assertEqual(err.getvalue().count("WARNING:"), 2)

    def test_te6_size_and_interruption(self):
        from xxn_lite_loop.http_etag_cache import CachedHttpEntry

        with tempfile.TemporaryDirectory() as home, readonly_etag_cache_scope(loop_home=home) as scope:
            key = "a" * 64
            entry = CachedHttpEntry("large", b"x" * (12 * 1024 * 1024), {})
            scope.put(key, entry)
            self.assertEqual(scope.get(key), entry)
            self.assertFalse((scope.cache_dir / f"{key}.json").exists())
            with mock.patch("os.replace", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                scope.put(key, CachedHttpEntry("new", b"ok", {}))
            self.assertFalse(list(scope.cache_dir.glob("*.tmp")))

    def test_te6_expiry_count_and_total_bytes(self):
        from xxn_lite_loop.http_etag_cache import CachedHttpEntry

        with tempfile.TemporaryDirectory() as home, readonly_etag_cache_scope(loop_home=home) as scope:
            cache = scope.cache_dir
            cache.mkdir(parents=True)
            other = cache / "unrelated.json"
            other.touch()
            expired = cache / ("d" * 64 + ".json")
            expired.touch()
            os.utime(expired, (1, 1))
            scope.put("e" * 64, CachedHttpEntry("one", b"ok", {}))
            self.assertFalse(expired.exists())
            files = [cache / f"{i:064x}.json" for i in range(513)]
            for path in files:
                path.write_bytes(b"x")
            os.utime(files[0], (1, 1))
            os.utime(files[1], (files[2].stat().st_mtime - 60,) * 2)
            scope.put("e" * 64, CachedHttpEntry("one", b"ok", {}))
            self.assertFalse(files[0].exists() or files[1].exists())
            self.assertEqual(len(list(cache.glob("*.json"))), 513)
            for path in files[2:7]:
                with path.open("wb") as fp:
                    fp.truncate(16 * 1024 * 1024)
            scope.put("f" * 64, CachedHttpEntry("two", b"ok", {}))
            self.assertLessEqual(sum(p.stat().st_size for p in cache.iterdir()), 64 * 1024 * 1024)
            self.assertTrue(other.exists())


class TestHttpEtagCache(unittest.TestCase):
    def test_reader_during_queued_refresh_handoff(self):
        key = ("github", "github.com", "user", "url")
        for result in (mock.sentinel.fresh, None):
            with self.subTest(result=result), readonly_etag_cache_scope(persist_writes=False) as scope:
                _, first = scope.acquire_get(key, False, 5)
                queued = threading.Event()
                resume = threading.Event()
                wait = threading.Event.wait

                def pause_refresh(timeout):
                    queued.set()
                    return wait(first, timeout) and wait(resume, timeout)

                def refresh():
                    _, owner = scope.acquire_get(key, True, 5)
                    scope.finish_get(key, owner, result)

                def reader_wait(event, timeout):
                    resume.set()
                    return wait(event, timeout)

                with ThreadPoolExecutor(1) as pool, mock.patch.object(first, "wait", pause_refresh):
                    worker = pool.submit(refresh)
                    try:
                        self.assertTrue(queued.wait(5))
                        scope.finish_get(key, first, mock.sentinel.pending)
                        with mock.patch.object(threading.Event, "wait", reader_wait):
                            hit, retry = scope.acquire_get(key, False, 5)
                    finally:
                        resume.set()
                    worker.result()

                self.assertIs(hit, result)
                if result is None:
                    self.assertIsNotNone(retry)
                    self.assertEqual(scope.acquire_get(key, False, 0), (None, None))
                    scope.finish_get(key, retry, mock.sentinel.fresh)
                self.assertEqual(scope.acquire_get(key, False, 0), (mock.sentinel.fresh, None))

    def test_timed_out_refresh_leaves_original_owner_in_charge(self):
        key = ("github", "github.com", "user", "url")
        with readonly_etag_cache_scope(persist_writes=False) as scope:
            _, owner = scope.acquire_get(key, False, 1)
            self.assertEqual(scope.acquire_get(key, True, 0), (None, None))
            scope.finish_get(key, owner, mock.sentinel.original)
            self.assertEqual(scope.acquire_get(key, False, 0), (mock.sentinel.original, None))

    def test_failed_leader_waiter_rechecks_retry_and_timeout_preserves_owner(self):
        key = ("github", "github.com", "user", "url")
        with readonly_etag_cache_scope(persist_writes=False) as scope:
            _, first = scope.acquire_get(key, False, 1)
            success = mock.sentinel.success

            def another_waiter_retries(timeout):
                scope.finish_get(key, first, None)
                _, retry = scope.acquire_get(key, False, 1)
                self.assertEqual(scope.acquire_get(key, False, 0), (None, None))
                retry.wait = mock.Mock(side_effect=lambda remaining: finish_retry(retry))
                return True

            def finish_retry(retry):
                scope.finish_get(key, retry, success)
                return True

            with mock.patch.object(first, "wait", side_effect=another_waiter_retries):
                self.assertEqual(scope.acquire_get(key, False, 1), (success, None))
            self.assertEqual(scope.acquire_get(key, False, 1), (success, None))

    def test_timeout_fetches_independently_without_replacing_leader(self):
        calls = []

        def runner(cmd, **kwargs):
            index = len(calls)
            calls.append(cmd)
            if index == 0:
                other = client.request("GET", "user", timeout=0.001)
                self.assertEqual(other.body_json, {"index": 1})
            return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/1.1 200 OK", {"index": index}), b"")

        client = CliHttpClient("github", "github.com", pinned_token="demo", runner=runner)
        with readonly_etag_cache_scope(persist_writes=False):
            self.assertEqual(client.get_json("user"), {"index": 0})
            self.assertEqual(client.get_json("user"), {"index": 0})
            self.assertEqual(len(calls), 2)

    def test_queued_refresh_hides_prior_value_even_if_refresh_fails(self):
        key = ("github", "github.com", "user", "url")
        with readonly_etag_cache_scope(persist_writes=False) as scope:
            _, first = scope.acquire_get(key, False, 1)

            def complete_initial_read(timeout):
                scope.finish_get(key, first, mock.sentinel.pending)
                return True

            with mock.patch.object(first, "wait", side_effect=complete_initial_read):
                _, refresh = scope.acquire_get(key, True, 1)
            self.assertEqual(scope.acquire_get(key, False, 0), (None, None))
            scope.finish_get(key, refresh, None)
            self.assertIsNone(scope.acquire_get(key, False, 1)[0])

    def test_write_discards_reads_started_during_request_even_on_error(self):
        for fail, readonly in ((False, False), (True, False), (False, True)):
            with self.subTest(fail=fail, readonly=readonly), readonly_etag_cache_scope(persist_writes=False) as scope:
                pending = []
                version = "old"

                def runner(cmd, **kwargs):
                    nonlocal version
                    if "POST" in cmd:
                        self.assertEqual(client.get_json("user"), {"version": "old"})
                        key = ("github", "github.com", "user", "pending")
                        pending.append(scope.acquire_get(key, False, 1)[1])
                        version = "new"
                        if fail:
                            raise RuntimeError("write interrupted")
                    return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/1.1 200 OK", {"version": version}), b"")

                client = CliHttpClient("github", "github.com", pinned_token="demo", runner=runner)
                if fail:
                    with self.assertRaisesRegex(RuntimeError, "write interrupted"):
                        client.request("POST", "issues")
                else:
                    client.request("POST", "graphql" if readonly else "issues", readonly_request=readonly)
                self.assertEqual(client.get_json("user"), {"version": "old" if readonly else "new"})
                self.assertEqual(pending[0].is_set(), not readonly)

    def test_single_flight_isolated_objects_without_repo_or_etag(self):
        calls = []

        def runner(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/1.1 200 OK", {"a": [1]}), b"")

        client = CliHttpClient("github", "github.com", pinned_token="demo", runner=runner)
        with readonly_etag_cache_scope(persist_writes=False) as scope:
            results = run_readonly_bounded(range(8), lambda _: client.get_json("user"))
            results[0]["a"].append(2)
            self.assertEqual(results[1:], [{"a": [1]}] * 7)
            self.assertEqual(len(calls), 1)
            self.assertEqual(scope.dedup_hits, 7)
            client.request("POST", "graphql", readonly_request=True)
            self.assertEqual(client.get_json("user"), {"a": [1]})
            self.assertEqual(len(calls), 2)
            client.request("POST", "issues")
            client.get_json("user")
            self.assertEqual(len(calls), 4)

    def test_transport_path_isolation_and_refresh(self):
        calls = []

        def runner(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/1.1 200 OK", {"id": 1},
                                                                  headers={"ETag": '"one"'}), b"")

        forge = GitHubForge(owner="alice", pinned_token="demo", runner=runner)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = base / "target"
            target.mkdir()
            for part in ("missing", "", "cache", "cache/http-etag"):
                home = base / str(len(calls))
                if part != "missing":
                    link = home / part
                    link.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        link.symlink_to(target, target_is_directory=True)
                    except OSError:
                        self.skipTest("directory symlink unavailable")
                with readonly_etag_cache_scope(loop_home=home, reject_linked_home=True):
                    before = len(calls)
                    forge._client.get_json("repos/team/api/issues/1")
                    forge._client.get_json("repos/team/api/issues/1")
                    forge.refresh()
                    forge._client.get_json("repos/team/api/issues/1")
                    self.assertEqual(len(calls), before + 2)
                self.assertFalse(list(target.iterdir()))
                if part == "missing":
                    self.assertFalse(home.exists())

    def test_te1_three_readonly_entries_byte_identical_and_dry_run_only_transport_writes(self) -> None:
        repo = "acme/demo"
        owner = "alice"
        token = "ghp_secret_etag_token_te1_value"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / ".xxn-loop"
            patrol_dir = home / "roles" / "巡检"
            patrol_dir.mkdir(parents=True, exist_ok=True)

            server = _MockGitHubEtagServer(repo, owner)
            wl_path = home / "write-log.jsonl"
            wl = JsonlWriteLogStore(wl_path)
            for c in server.comments:
                key = "intake:1" if c["id"] == 101 else "plan:v1"
                kind = "intake" if c["id"] == 101 else "plan"
                wl.append(f"{repo}#1", c, {"key": key, "kind": kind})

            forge = GitHubForge(
                host="github.com",
                owner=owner,
                pinned_token=token,
                runner=server.runner,
                base_env={},
                retry_sleep=lambda _: None,
            )
            config = {"owner": owner, "repos": [repo]}

            def _run_status_json() -> str:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cmd_status(
                        argparse.Namespace(issue=f"{repo}#1", json=True, include_ended=False),
                        forge,
                        config,
                        write_log=wl,
                    )
                self.assertEqual(rc, 0)
                return buf.getvalue()

            def _run_next() -> str:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cmd_next(
                        argparse.Namespace(issue=f"{repo}#1", json=True),
                        forge,
                        config,
                        write_log=wl,
                    )
                self.assertEqual(rc, 0)
                return buf.getvalue()

            def _run_patrol_dry_run() -> str:
                buf = io.StringIO()
                prev = os.getcwd()
                os.chdir(patrol_dir)
                try:
                    with redirect_stdout(buf):
                        rc = cmd_patrol(
                            argparse.Namespace(
                                issue=f"{repo}#1",
                                dry_run=True,
                                ignore_grace=False,
                                record_finding=None,
                                host_sessions=None,
                            ),
                            forge,
                            config,
                            write_log=wl,
                        )
                finally:
                    os.chdir(prev)
                self.assertEqual(rc, 0)
                return buf.getvalue()

            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                # 1) Cold `loop status --json` populates on-disk cache; 2nd run hits 304 and is byte-identical.
                status_cold = _run_status_json()
                self.assertEqual(server.http_304_count, 0)
                cache_files = list((home / "cache" / "http-etag").glob("*.json"))
                self.assertGreaterEqual(len(cache_files), 2)
                for cf in cache_files:
                    self.assertNotIn(token, cf.read_text(encoding="utf-8"))

                status_warm = _run_status_json()
                self.assertEqual(status_warm, status_cold)
                self.assertGreaterEqual(server.http_304_count, 2)

                # 2) `loop next` hits warm 304 cache and matches fresh uncached output byte-for-byte.
                hits_before_next = server.http_304_count
                next_warm = _run_next()
                self.assertGreater(server.http_304_count, hits_before_next)

                # Compare against a totally fresh uncached loop_home (nonexistent dir -> never created!).
                nonexistent_home = root / "does-not-exist-home"
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(nonexistent_home)}):
                    next_fresh = _run_next()
                    status_fresh = _run_status_json()
                self.assertFalse(nonexistent_home.exists(), "readonly commands must never create missing <loop_home>")
                self.assertEqual(next_warm, next_fresh)
                self.assertEqual(status_warm, status_fresh)

                def business_files():
                    return {k: v for k, v in _dir_snapshot(home).items() if ":cache/" not in k and k != "DIR:cache"}

                before = business_files()
                server.comments_etag = '"etag-comments-v2"'
                patrol_after_rotate = _run_patrol_dry_run()
                self.assertTrue(any(b"etag-comments-v2" in f.read_bytes() for f in (home / "cache/http-etag").glob("*.json")))
                hits = server.http_304_count
                patrol_warm = _run_patrol_dry_run()
                self.assertGreater(server.http_304_count, hits)
                self.assertEqual(business_files(), before)
                self.assertEqual(json.loads(patrol_warm)["dry_run"], True)
                self.assertEqual(json.loads(patrol_after_rotate)["dry_run"], True)

    def test_te1_gitlab_304_reuses_x_next_page_and_returns_exact_items(self) -> None:
        repo = "grp/demo"
        token = "glpat-secret-token-te1"
        calls: list[dict[str, Any]] = []

        def _gl_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            del kwargs
            _, method, headers, ep = _parse_cli_api_cmd(cmd)
            inm = headers.get("if-none-match")
            calls.append({"method": method, "ep": ep, "inm": inm})
            if "&page=2" in ep:
                if inm == '"gl-p2"':
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/1.1 304 Not Modified", None, headers={"ETag": '"gl-p2"'}), stderr=b""
                    )
                return subprocess.CompletedProcess(
                    list(cmd),
                    0,
                    stdout=_http_resp("HTTP/1.1 200 OK", [{"id": 3}], headers={"ETag": '"gl-p2"'}),
                    stderr=b"",
                )
            if inm == '"gl-p1"':
                # 304 omits X-Next-Page header; client must restore it from cached headers_subset.
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_resp("HTTP/1.1 304 Not Modified", None, headers={"ETag": '"gl-p1"'}), stderr=b""
                )
            return subprocess.CompletedProcess(
                list(cmd),
                0,
                stdout=_http_resp(
                    "HTTP/1.1 200 OK",
                    [{"id": 1}, {"id": 2}],
                    headers={"ETag": '"gl-p1"', "X-Next-Page": "2"},
                ),
                stderr=b"",
            )

        client = CliHttpClient("gitlab", "gitlab.example.com", pinned_token=token, runner=_gl_runner, base_env={}, retry_sleep=lambda _: None)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".xxn-loop"
            home.mkdir()
            with readonly_etag_cache_scope(loop_home=home, persist_writes=True):
                first = client.paginate_list(f"projects/{repo.replace('/', '%2F')}/issues/1/notes?per_page=2")
            with readonly_etag_cache_scope(loop_home=home):
                second = client.paginate_list(f"projects/{repo.replace('/', '%2F')}/issues/1/notes?per_page=2")
            self.assertEqual(first, [{"id": 1}, {"id": 2}, {"id": 3}])
            self.assertEqual(second, first)
            # Second pass sent If-None-Match on both pages (page 1 has next link, page 2 is under-full 1 < 2)
            self.assertEqual(calls[2]["inm"], '"gl-p1"')
            self.assertEqual(calls[3]["inm"], '"gl-p2"')

    def test_te2_full_tail_page_growth_prevents_missed_next_page(self) -> None:
        """Full terminal page (len == per_page, no Link next) MUST bypass If-None-Match to detect new page 2."""
        repo = "acme/demo"
        token = "ghp_tail_growth_token"
        page2_added = {"flag": False}
        seen_inm: list[tuple[str, str | None]] = []

        def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            del kwargs
            _, _, headers, ep = _parse_cli_api_cmd(cmd)
            inm = headers.get("if-none-match")
            seen_inm.append((ep, inm))
            if "&page=2" in ep:
                return subprocess.CompletedProcess(
                    list(cmd),
                    0,
                    stdout=_http_resp("HTTP/2.0 200 OK", [{"id": 4}], headers={"ETag": '"p2-v1"'}),
                    stderr=b"",
                )
            # Simulate a server whose page 1 ETag stays '"p1-v1"' even after page 2 appears!
            if inm == '"p1-v1"':
                return subprocess.CompletedProcess(
                    list(cmd),
                    1,
                    stdout=_http_resp("HTTP/2.0 304 Not Modified", None, headers={"ETag": '"p1-v1"'}),
                    stderr=b"gh: HTTP 304\n",
                )
            hdrs = {"ETag": '"p1-v1"'}
            if page2_added["flag"]:
                hdrs["Link"] = f'<https://api.github.com/repos/{repo}/issues/1/comments?per_page=3&page=2>; rel="next"'
            return subprocess.CompletedProcess(
                list(cmd),
                0,
                stdout=_http_resp("HTTP/2.0 200 OK", [{"id": 1}, {"id": 2}, {"id": 3}], headers=hdrs),
                stderr=b"",
            )

        client = CliHttpClient("github", "github.com", pinned_token=token, runner=_runner, base_env={}, retry_sleep=lambda _: None)
        ep1 = f"repos/{repo}/issues/1/comments?per_page=3"
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".xxn-loop"
            home.mkdir()
            with readonly_etag_cache_scope(loop_home=home, persist_writes=True):
                r1 = client.paginate_list(ep1)
                self.assertEqual([x["id"] for x in r1], [1, 2, 3])
                page2_added["flag"] = True
            with readonly_etag_cache_scope(loop_home=home):
                r2 = client.paginate_list(ep1)
                self.assertEqual([x["id"] for x in r2], [1, 2, 3, 4])
                # On r2, page 1 was a full terminal page (3 >= 3, no Link) -> MUST have skipped If-None-Match!
                self.assertIsNone(seen_inm[1][1])
                # On r3, page 1 now has Link rel="next" and page 2 has 1 < 3 -> BOTH may send If-None-Match!
            with readonly_etag_cache_scope(loop_home=home):
                r3 = client.paginate_list(ep1)
                self.assertEqual([x["id"] for x in r3], [1, 2, 3, 4])
                self.assertEqual(seen_inm[3][1], '"p1-v1"')
                self.assertEqual(seen_inm[4][1], '"p2-v1"')

    def test_te2_etag_rotation_missing_etag_eviction_identity_isolation_and_corrupt_fallback(self) -> None:
        repo = "acme/demo"
        mode = {"etag": '"v1"', "val": 1}
        calls: list[dict[str, Any]] = []

        def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            del kwargs
            _, _, headers, ep = _parse_cli_api_cmd(cmd)
            inm = headers.get("if-none-match")
            calls.append({"ep": ep, "inm": inm})
            if mode["etag"] and inm == mode["etag"]:
                return subprocess.CompletedProcess(
                    list(cmd),
                    1,
                    stdout=_http_resp("HTTP/2.0 304 Not Modified", None, headers={"ETag": mode["etag"]}),
                    stderr=b"gh: HTTP 304\n",
                )
            hdrs = {"ETag": mode["etag"]} if mode["etag"] else {}
            return subprocess.CompletedProcess(
                list(cmd),
                0,
                stdout=_http_resp("HTTP/2.0 200 OK", {"v": mode["val"]}, headers=hdrs),
                stderr=b"",
            )

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".xxn-loop"
            home.mkdir()
            tok_a = "ghp_identity_alpha_secret"
            tok_b = "ghp_identity_beta_secret"
            client_a = CliHttpClient("github", "github.com", pinned_token=tok_a, runner=_runner, base_env={}, retry_sleep=lambda _: None)
            client_b = CliHttpClient("github", "github.com", pinned_token=tok_b, runner=_runner, base_env={}, retry_sleep=lambda _: None)
            client_no_tok = CliHttpClient("github", "github.com", pinned_token=None, runner=_runner, base_env={}, retry_sleep=lambda _: None)
            ep = f"repos/{repo}/issues/1"

            with readonly_etag_cache_scope(loop_home=home, persist_writes=True):
                self.assertEqual(client_a.get_json(ep), {"v": 1})
            with readonly_etag_cache_scope(loop_home=home):
                self.assertEqual(client_a.get_json(ep), {"v": 1})
                self.assertEqual(calls[-1]["inm"], '"v1"')

                # Different identity MUST NOT hit client_a's cached entry!
                self.assertEqual(client_b.get_json(ep), {"v": 1})
                self.assertIsNone(calls[-1]["inm"])

                # Missing token MUST skip cache completely (zero cross-account leak).
                self.assertEqual(client_no_tok.get_json(ep), {"v": 1})
                self.assertIsNone(calls[-1]["inm"])

                # No plaintext tokens anywhere on disk!
                for f in (home / "cache" / "http-etag").glob("*.json"):
                    txt = f.read_text(encoding="utf-8")
                    self.assertNotIn(tok_a, txt)
                    self.assertNotIn(tok_b, txt)

                # Rotate ETag to v2 -> updates cache; then drop ETag -> evicts cache!
            with readonly_etag_cache_scope(loop_home=home):
                mode["etag"], mode["val"] = '"v2"', 2
                self.assertEqual(client_a.get_json(ep), {"v": 2})
            with readonly_etag_cache_scope(loop_home=home):
                self.assertEqual(client_a.get_json(ep), {"v": 2})
                self.assertEqual(calls[-1]["inm"], '"v2"')

            with readonly_etag_cache_scope(loop_home=home):
                mode["etag"], mode["val"] = "", 3
                self.assertEqual(client_a.get_json(ep), {"v": 3})
            with readonly_etag_cache_scope(loop_home=home):
                self.assertEqual(client_a.get_json(ep), {"v": 3})
                self.assertIsNone(calls[-1]["inm"], "200 without ETag must evict old cached ETag")

            # Corrupt cache file -> auto-evict + fallback fresh read in a new scope.
            mode["etag"], mode["val"] = '"v4"', 4
            with readonly_etag_cache_scope(loop_home=home, persist_writes=True):
                self.assertEqual(client_a.get_json(ep), {"v": 4})
            ckey = build_etag_cache_key(
                platform="github",
                normalized_host="github.com",
                identity_fingerprint=compute_identity_fingerprint(tok_a) or "",
                repo_slug=repo,
                canonical_full_url=canonicalize_full_url("github", "https", "api.github.com", ep),
            )
            cache_file = home / "cache" / "http-etag" / f"{ckey}.json"
            # 1) Corrupt JSON file
            cache_file.write_text("{corrupt", encoding="utf-8")
            with readonly_etag_cache_scope(loop_home=home, persist_writes=True):
                self.assertEqual(client_a.get_json(ep), {"v": 4})
                self.assertIsNone(calls[-1]["inm"])
            # 2) Valid wrapper JSON whose cached body_b64 decodes to invalid JSON -> 304 triggers single fresh fallback!
            bad_payload = json.dumps(
                {
                    "v": 1,
                    "etag": '"v4"',
                    "body_b64": base64.b64encode(b"{not-json").decode("ascii"),
                    "headers_subset": {"etag": '"v4"'},
                    "list_len": None,
                }
            )
            cache_file.write_text(bad_payload, encoding="utf-8")
            with readonly_etag_cache_scope(loop_home=home, persist_writes=True):
                res = client_a.get_json(ep)
            self.assertEqual(res, {"v": 4})
            self.assertEqual(calls[-2]["inm"], '"v4"')
            self.assertIsNone(calls[-1]["inm"], "bad cached JSON on 304 must fall back once without If-None-Match")

    def test_te2_pagination_chain_mismatch_triggers_single_fresh_fallback(self) -> None:
        """If cached page 1 Link rel=next points to a now-empty/404 page 2, paginate_list evicts and retries once fresh."""
        repo = "acme/demo"
        token = "ghp_page_mismatch"
        shrunk = {"flag": False}
        calls: list[tuple[str, str | None]] = []

        def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            del kwargs
            _, _, headers, ep = _parse_cli_api_cmd(cmd)
            inm = headers.get("if-none-match")
            calls.append((ep, inm))
            if "&page=2" in ep:
                if shrunk["flag"]:
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", [], headers={"ETag": '"p2-empty"'}), stderr=b""
                    )
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", [{"id": 3}], headers={"ETag": '"p2-v1"'}), stderr=b""
                )
            if inm == '"p1-v1"':
                # Stale 304 still carries cached Link to page=2
                return subprocess.CompletedProcess(
                    list(cmd), 1, stdout=_http_resp("HTTP/2.0 304 Not Modified", None, headers={"ETag": '"p1-v1"'}), stderr=b"gh: HTTP 304\n"
                )
            if shrunk["flag"]:
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", [{"id": 1}], headers={"ETag": '"p1-v2"'}), stderr=b""
                )
            hdrs = {
                "ETag": '"p1-v1"',
                "Link": f'<https://api.github.com/repos/{repo}/issues/1/comments?per_page=2&page=2>; rel="next"',
            }
            return subprocess.CompletedProcess(
                list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", [{"id": 1}, {"id": 2}], headers=hdrs), stderr=b""
            )

        client = CliHttpClient("github", "github.com", pinned_token=token, runner=_runner, base_env={}, retry_sleep=lambda _: None)
        ep1 = f"repos/{repo}/issues/1/comments?per_page=2"
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".xxn-loop"
            home.mkdir()
            with readonly_etag_cache_scope(loop_home=home, persist_writes=True):
                first = client.paginate_list(ep1)
                self.assertEqual([x["id"] for x in first], [1, 2, 3])
                shrunk["flag"] = True
                calls.clear()
            with readonly_etag_cache_scope(loop_home=home):
                second = client.paginate_list(ep1)
                self.assertEqual([x["id"] for x in second], [1])
                # Attempt 1: cached p1 (304) -> p2 empty -> mismatch -> evicted -> 1 fresh uncached GET p1
                self.assertEqual(calls[0][1], '"p1-v1"')
                self.assertIsNone(calls[-1][1])

    def test_te3_write_commands_and_non_dry_run_patrol_have_strictly_zero_cache_hits(self) -> None:
        """Warm cache via `loop status`, then verify write paths & non-dry-run `loop patrol` send ZERO If-None-Match."""
        repo = "acme/demo"
        owner = "alice"
        token = "ghp_te3_zero_cache_write_token"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / ".xxn-loop"
            for role in ("搭档", "调度", "巡检"):
                (home / "roles" / role).mkdir(parents=True, exist_ok=True)
            server = _MockGitHubEtagServer(repo, owner)
            wl = JsonlWriteLogStore(home / "write-log.jsonl")
            for c in server.comments:
                key = "intake:1" if c["id"] == 101 else "plan:v1"
                kind = "intake" if c["id"] == 101 else "plan"
                wl.append(f"{repo}#1", c, {"key": key, "kind": kind})
            forge = GitHubForge(
                host="github.com",
                owner=owner,
                pinned_token=token,
                runner=server.runner,
                base_env={},
                retry_sleep=lambda _: None,
            )
            config = {"owner": owner, "repos": [repo]}

            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                # 1) Warm cache via `loop status`
                buf = io.StringIO()
                with redirect_stdout(buf):
                    self.assertEqual(
                        cmd_status(argparse.Namespace(issue=f"{repo}#1", json=True, include_ended=False), forge, config, write_log=wl),
                        0,
                    )
                self.assertGreaterEqual(len(list((home / "cache" / "http-etag").glob("*.json"))), 2)

                # 2) Non-dry-run `loop patrol`: MUST have 0 If-None-Match & 0 cache hits
                server.calls.clear()
                server.http_304_count = 0
                prev_cwd = os.getcwd()
                os.chdir(home / "roles" / "巡检")
                try:
                    with redirect_stdout(io.StringIO()):
                        rc = cmd_patrol(
                            argparse.Namespace(
                                issue=f"{repo}#1",
                                dry_run=False,
                                ignore_grace=False,
                                record_finding=None,
                                host_sessions=None,
                            ),
                            forge,
                            config,
                            write_log=wl,
                        )
                finally:
                    os.chdir(prev_cwd)
                self.assertEqual(rc, 0)
                self.assertEqual(server.http_304_count, 0)
                self.assertEqual([c for c in server.calls if c["if_none_match"] is not None], [])

                # 3) Write commands / pre-write reads (`cmd_merge --mainline`, `cmd_merge --action`,
                #    `cmd_record`, `cmd_close`, `cmd_receipt`): strictly 0 cache hits!
                from xxn_lite_loop.commands_merge import cmd_merge
                from xxn_lite_loop.commands_partner import cmd_record
                from xxn_lite_loop.commands_session import cmd_close
                from xxn_lite_loop.loop import build_parser
                from xxn_lite_loop.receipt import cmd_receipt
                from xxn_lite_loop.schema import ValidationError

                parser = build_parser()
                run_md = root / "run.md"
                run_md.write_text("---\nstate: on\n---\n开工\n", encoding="utf-8")

                server.calls.clear()
                server.http_304_count = 0
                os.chdir(home / "roles" / "搭档")
                try:
                    with self.assertRaises(ValidationError):
                        cmd_merge(
                            argparse.Namespace(
                                mainline=True,
                                action=None,
                                issue=f"{repo}#1",
                                repo=repo,
                                pr=None,
                                merge_method=None,
                                update_branch=False,
                            ),
                            forge,
                            config,
                            write_log=wl,
                        )
                    with self.assertRaises(ValidationError):
                        cmd_merge(
                            argparse.Namespace(
                                mainline=True,
                                action=None,
                                issue=f"{repo}#1",
                                repo=repo,
                                pr=None,
                                merge_method=None,
                                update_branch=True,
                            ),
                            forge,
                            config,
                            write_log=wl,
                        )
                    with redirect_stdout(io.StringIO()):
                        rc_rec = cmd_record(
                            parser.parse_args(["record", "run", "--issue", f"{repo}#1", "--key", "run:1", "--file", str(run_md)]),
                            forge,
                            config,
                            write_log=wl,
                        )
                    self.assertEqual(rc_rec, 0)
                    with self.assertRaises(ValidationError):
                        cmd_close(
                            parser.parse_args(["close", "--issue", f"{repo}#1", "--result", "完成", "--reason", "done"]),
                            forge,
                            config,
                            write_log=wl,
                        )
                finally:
                    os.chdir(prev_cwd)
                self.assertEqual(server.http_304_count, 0)
                self.assertEqual([c for c in server.calls if c["if_none_match"] is not None], [])

                # 4) Unit workdir `cmd_receipt` pre-write check + `cmd_merge --action`: 0 cache hits!
                work_dir = home / "work" / "acme+demo-1" / "3.1#1" / "acme+demo"
                work_dir.mkdir(parents=True, exist_ok=True)
                receipt_md = root / "receipt.md"
                receipt_md.write_text("---\nstatus: 完成\n---\n测试\n", encoding="utf-8")
                server.calls.clear()
                server.http_304_count = 0
                os.chdir(work_dir)
                try:
                    with self.assertRaises((ValidationError, KeyError)):
                        cmd_receipt(
                            parser.parse_args(["receipt", "--brief", f"{repo}#1:brief:3.1#1", "--file", str(receipt_md)]),
                            forge,
                            config,
                            write_log=wl,
                        )
                finally:
                    os.chdir(prev_cwd)
                self.assertGreaterEqual(len(server.calls), 2, "cmd_receipt must have executed fresh pre-write reads")
                os.chdir(home / "roles" / "调度")
                try:
                    with redirect_stdout(io.StringIO()):
                        rc_act = cmd_merge(
                            parser.parse_args(["merge", "--action", f"merge:{repo}#1:3.1#1", "--issue", f"{repo}#1"]),
                            forge,
                            config,
                            write_log=wl,
                        )
                    self.assertEqual(rc_act, 0)
                finally:
                    os.chdir(prev_cwd)
                self.assertEqual(server.http_304_count, 0)
                self.assertEqual([c for c in server.calls if c["if_none_match"] is not None], [])

    def test_r1_corrupt_utf8_cache_file_recovers_in_status_next_and_patrol_dry_run(self) -> None:
        """Corrupt non-UTF-8 cache file must never crash; patrol --dry-run keeps disk untouched, status/next evict & heal."""
        repo = "acme/demo"
        owner = "alice"
        token = "ghp_r1_utf8_corrupt"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / ".xxn-loop"
            (home / "roles" / "巡检").mkdir(parents=True, exist_ok=True)
            server = _MockGitHubEtagServer(repo, owner)
            wl = JsonlWriteLogStore(home / "write-log.jsonl")
            for c in server.comments:
                key = "intake:1" if c["id"] == 101 else "plan:v1"
                kind = "intake" if c["id"] == 101 else "plan"
                wl.append(f"{repo}#1", c, {"key": key, "kind": kind})
            forge = GitHubForge(
                host="github.com", owner=owner, pinned_token=token,
                runner=server.runner, base_env={}, retry_sleep=lambda _: None,
            )
            config = {"owner": owner, "repos": [repo]}

            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(
                        cmd_status(argparse.Namespace(issue=f"{repo}#1", json=True, include_ended=False), forge, config, write_log=wl),
                        0,
                    )
                cache_files = sorted((home / "cache" / "http-etag").glob("*.json"))
                self.assertGreaterEqual(len(cache_files), 2)
                for cf in cache_files:
                    cf.write_bytes(b"\xff\xfe\x00invalid-utf8")

                # 1) patrol --dry-run must recover cleanly and repair transport entries
                server.calls.clear()
                prev_cwd = os.getcwd()
                os.chdir(home / "roles" / "巡检")
                try:
                    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                        rc_p = cmd_patrol(
                            argparse.Namespace(issue=f"{repo}#1", dry_run=True, ignore_grace=False, record_finding=None, host_sessions=None),
                            forge, config, write_log=wl,
                        )
                finally:
                    os.chdir(prev_cwd)
                self.assertEqual(rc_p, 0)
                self.assertIn("WARNING:", err.getvalue())
                self.assertGreaterEqual(len(server.calls), 2)
                for cf in cache_files:
                    self.assertIsInstance(json.loads(cf.read_bytes()), dict)
                    cf.write_bytes(b"\xff\xfe")

                # 2) status and next must evict/heal corrupt UTF-8 cache and succeed
                server.calls.clear()
                with redirect_stdout(io.StringIO()):
                    rc_s = cmd_status(argparse.Namespace(issue=f"{repo}#1", json=True, include_ended=False), forge, config, write_log=wl)
                self.assertEqual(rc_s, 0)
                self.assertGreaterEqual(len(server.calls), 2)
                for cf in cache_files:
                    self.assertIsInstance(json.loads(cf.read_text(encoding="utf-8")), dict)

                # Re-corrupt and verify `cmd_next` heals too
                for cf in cache_files:
                    cf.write_bytes(b"\xff\xfe")
                with redirect_stdout(io.StringIO()):
                    rc_n = cmd_next(argparse.Namespace(issue=f"{repo}#1", json=True, include_ended=False), forge, config, write_log=wl)
                self.assertEqual(rc_n, 0)

    def test_r1_direct_request_304_corrupt_json_or_wrong_type_falls_back_once_on_get_pr(self) -> None:
        """Direct request() consumers like GitHubForge.get_pr must fall back once unconditionally on corrupt/wrong-type 304 cache."""
        repo = "acme/demo"
        owner = "alice"
        token = "ghp_r1_get_pr_304"
        calls: list[tuple[str, str | None]] = []
        valid_pr = {
            "number": 7,
            "state": "open",
            "merged": False,
            "draft": False,
            "mergeable": True,
            "mergeable_state": "clean",
            "head": {"sha": "a" * 40, "ref": "loop/acme+demo-1", "repo": {"full_name": repo}},
            "base": {"sha": "b" * 40, "ref": "main", "repo": {"full_name": repo}},
            "title": "PR 7",
            "body": f"Loop: {repo}#1",
        }

        def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            del kwargs
            _, method, headers, ep = _parse_cli_api_cmd(cmd)
            inm = headers.get("if-none-match")
            if method == "POST" and ep == "graphql":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"data": {"repository": {"pr_7": {"mergeQueueEntry": None}}}}), stderr=b""
                )
            calls.append((ep, inm))
            if ep == f"repos/{repo}/pulls/7":
                if inm == '"pr7-etag"':
                    return subprocess.CompletedProcess(
                        list(cmd), 1, stdout=_http_resp("HTTP/2.0 304 Not Modified", None, headers={"ETag": '"pr7-etag"'}), stderr=b"gh: HTTP 304\n"
                    )
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", valid_pr, headers={"ETag": '"pr7-etag"'}), stderr=b""
                )
            raise AssertionError(f"unexpected call: {method} {ep}")

        forge = GitHubForge(host="github.com", owner=owner, pinned_token=token, runner=_runner, base_env={}, retry_sleep=lambda _: None)
        ep = f"repos/{repo}/pulls/7"
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".xxn-loop"
            home.mkdir()
            ckey = build_etag_cache_key(
                platform="github",
                normalized_host="github.com",
                identity_fingerprint=compute_identity_fingerprint(token) or "",
                repo_slug=repo,
                canonical_full_url=canonicalize_full_url("github", "https", "api.github.com", ep),
            )
            cache_file = home / "cache" / "http-etag" / f"{ckey}.json"
            with readonly_etag_cache_scope(loop_home=home, persist_writes=True):
                warm = forge.get_pr(f"{repo}#1", "3.1#1", repo=repo, pr_id=f"{repo}#7")
                self.assertIsNotNone(warm)
                self.assertTrue(cache_file.is_file())

            for label, bad_bytes in (("invalid_json", b"{not-valid-json"), ("wrong_json_type_array", b"[1, 2, 3]")):
                with self.subTest(case=label):
                    cache_file.write_text(
                        json.dumps(
                            {
                                "v": 1,
                                "etag": '"pr7-etag"',
                                "body_b64": base64.b64encode(bad_bytes).decode("ascii"),
                                "headers_subset": {"etag": '"pr7-etag"'},
                                "list_len": None,
                            }
                        ),
                        encoding="utf-8",
                    )
                    calls.clear()
                    with readonly_etag_cache_scope(loop_home=home, persist_writes=True):
                        pr = forge.get_pr(f"{repo}#1", "3.1#1", repo=repo, pr_id=f"{repo}#7")
                    self.assertIsNotNone(pr)
                    assert pr is not None
                    self.assertEqual(pr["pr"], f"{repo}#7")
                    self.assertEqual(calls, [(ep, '"pr7-etag"'), (ep, None)])

    def test_r1_numeric_pagination_page_skip_and_path_tamper_triggers_full_fresh_fallback(self) -> None:
        """Corrupted cached page-1 Link jumping to page=3 (or another resource/query) must evict and fall back once fresh."""
        repo = "acme/demo"
        token = "ghp_r1_page_skip"
        calls: list[tuple[str, str | None]] = []

        def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            del kwargs
            _, _, headers, ep = _parse_cli_api_cmd(cmd)
            inm = headers.get("if-none-match")
            calls.append((ep, inm))
            if "page=3" in ep:
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", [{"id": 3}], headers={"ETag": '"p3"'}), stderr=b""
                )
            if "page=2" in ep:
                hdrs = {
                    "ETag": '"p2"',
                    "Link": f'<https://api.github.com/repos/{repo}/issues/1/comments?per_page=1&page=3>; rel="next"',
                }
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", [{"id": 2}], headers=hdrs), stderr=b""
                )
            if inm == '"p1"':
                return subprocess.CompletedProcess(
                    list(cmd), 1, stdout=_http_resp("HTTP/2.0 304 Not Modified", None, headers={"ETag": '"p1"'}), stderr=b"gh: HTTP 304\n"
                )
            hdrs = {
                "ETag": '"p1"',
                "Link": f'<https://api.github.com/repos/{repo}/issues/1/comments?per_page=1&page=2>; rel="next"',
            }
            return subprocess.CompletedProcess(
                list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", [{"id": 1}], headers=hdrs), stderr=b""
            )

        client = CliHttpClient("github", "github.com", pinned_token=token, runner=_runner, base_env={}, retry_sleep=lambda _: None)
        ep1 = f"repos/{repo}/issues/1/comments?per_page=1"
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".xxn-loop"
            home.mkdir()
            ckey1 = build_etag_cache_key(
                platform="github",
                normalized_host="github.com",
                identity_fingerprint=compute_identity_fingerprint(token) or "",
                repo_slug=repo,
                canonical_full_url=canonicalize_full_url("github", "https", "api.github.com", ep1),
            )
            cache_file1 = home / "cache" / "http-etag" / f"{ckey1}.json"
            with readonly_etag_cache_scope(loop_home=home, persist_writes=True):
                warm = client.paginate_list(ep1)
                self.assertEqual([x["id"] for x in warm], [1, 2, 3])

            tampered_links = [
                ("page_skip_1_to_3", f'<https://api.github.com/repos/{repo}/issues/1/comments?per_page=1&page=3>; rel="next"'),
                ("wrong_resource_path", f'<https://api.github.com/repos/{repo}/issues/2/comments?per_page=1&page=2>; rel="next"'),
                ("mutated_fixed_query", f'<https://api.github.com/repos/{repo}/issues/1/comments?per_page=50&page=2>; rel="next"'),
            ]
            for label, bad_link in tampered_links:
                with self.subTest(case=label):
                    cache_file1.write_text(
                        json.dumps(
                            {
                                "v": 1,
                                "etag": '"p1"',
                                "body_b64": base64.b64encode(b'[{"id": 1}]').decode("ascii"),
                                "headers_subset": {"etag": '"p1"', "link": bad_link},
                                "list_len": 1,
                            }
                        ),
                        encoding="utf-8",
                    )
                    calls.clear()
                    with readonly_etag_cache_scope(loop_home=home, persist_writes=True):
                        items = client.paginate_list(ep1)
                    self.assertEqual([x["id"] for x in items], [1, 2, 3])
                    self.assertEqual(calls[0], (ep1, '"p1"'))
                    # Fallback runs a single full unconditional pass (p1 -> p2 -> p3) with zero If-None-Match
                    self.assertTrue(all(inm is None for _, inm in calls[1:]), calls)
                    self.assertEqual(len(calls[1:]), 3, calls)

    def test_r2_numeric_pagination_cursor_injection_and_unverified_repo_id_switch_fallback(self) -> None:
        """Numeric pagination must not skip pages via added cursor; repositories/<id> switch requires same-repo proof."""
        repo = "acme/demo"
        token = "ghp_r2_page_and_repo_id"
        calls: list[tuple[str, str | None]] = []
        server_uses_repo_id: list[str | None] = [None]

        def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            del kwargs
            _, _, headers, ep = _parse_cli_api_cmd(cmd)
            inm = headers.get("if-none-match")
            calls.append((ep, inm))
            if ep == f"repos/{repo}":
                return subprocess.CompletedProcess(
                    list(cmd),
                    0,
                    stdout=_http_resp("HTTP/2.0 200 OK", {"id": 42, "full_name": repo}, headers={"ETag": '"repo42"'}),
                    stderr=b"",
                )
            if ep.startswith("repositories/999/"):
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", [{"id": 999}], headers={"ETag": '"evil999"'}), stderr=b""
                )
            if "page=3" in ep:
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", [{"id": 3}], headers={"ETag": '"p3"'}), stderr=b""
                )
            if "page=2" in ep:
                base_prefix = f"repositories/{server_uses_repo_id[0]}" if server_uses_repo_id[0] else f"repos/{repo}"
                hdrs = {
                    "ETag": '"p2"',
                    "Link": f'<https://api.github.com/{base_prefix}/issues/1/comments?per_page=1&page=3>; rel="next"',
                }
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", [{"id": 2}], headers=hdrs), stderr=b""
                )
            if inm == '"p1"':
                return subprocess.CompletedProcess(
                    list(cmd), 1, stdout=_http_resp("HTTP/2.0 304 Not Modified", None, headers={"ETag": '"p1"'}), stderr=b"gh: HTTP 304\n"
                )
            base_prefix = f"repositories/{server_uses_repo_id[0]}" if server_uses_repo_id[0] else f"repos/{repo}"
            hdrs = {
                "ETag": '"p1"',
                "Link": f'<https://api.github.com/{base_prefix}/issues/1/comments?per_page=1&page=2>; rel="next"',
            }
            return subprocess.CompletedProcess(
                list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", [{"id": 1}], headers=hdrs), stderr=b""
            )

        ep1 = f"repos/{repo}/issues/1/comments?per_page=1"
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".xxn-loop"
            home.mkdir()
            ckey1 = build_etag_cache_key(
                platform="github",
                normalized_host="github.com",
                identity_fingerprint=compute_identity_fingerprint(token) or "",
                repo_slug=repo,
                canonical_full_url=canonicalize_full_url("github", "https", "api.github.com", ep1),
            )
            cache_file1 = home / "cache" / "http-etag" / f"{ckey1}.json"

            def _seed_page1_cache(link_header: str) -> None:
                cache_file1.parent.mkdir(parents=True, exist_ok=True)
                cache_file1.write_text(
                    json.dumps(
                        {
                            "v": 1,
                            "etag": '"p1"',
                            "body_b64": base64.b64encode(b'[{"id": 1}]').decode("ascii"),
                            "headers_subset": {"etag": '"p1"', "link": link_header},
                            "list_len": 1,
                        }
                    ),
                    encoding="utf-8",
                )

            # 1) R2 #3 & R2 #4 negative cases on a fresh client (no verified numeric repo id):
            #    MUST reject tampered link BEFORE requesting it, evict cache, and re-read full [1, 2, 3] once unconditionally.
            tampered_cases = [
                ("page_skip_with_cursor", f'<https://api.github.com/repos/{repo}/issues/1/comments?per_page=1&page=3&cursor=abc>; rel="next"'),
                ("page2_with_injected_cursor", f'<https://api.github.com/repos/{repo}/issues/1/comments?per_page=1&page=2&cursor=abc>; rel="next"'),
                ("page2_with_empty_cursor", f'<https://api.github.com/repos/{repo}/issues/1/comments?per_page=1&page=2&cursor=>; rel="next"'),
                ("page2_with_blank_after", f'<https://api.github.com/repos/{repo}/issues/1/comments?per_page=1&page=2&after=%20>; rel="next"'),
                ("empty_and_nonempty_after", f'<https://api.github.com/repos/{repo}/issues/1/comments?per_page=1&after=&after=c2>; rel="next"'),
                ("invalid_page_with_cursor", f'<https://api.github.com/repos/{repo}/issues/1/comments?per_page=1&page=bad&cursor=abc>; rel="next"'),
                ("unverified_numeric_repo_id", '<https://api.github.com/repositories/999/issues/1/comments?per_page=1&page=2>; rel="next"'),
            ]
            for label, bad_link in tampered_cases:
                with self.subTest(case=label):
                    _seed_page1_cache(bad_link)
                    calls.clear()
                    client = CliHttpClient("github", "github.com", pinned_token=token, runner=_runner, base_env={}, retry_sleep=lambda _: None)
                    with readonly_etag_cache_scope(loop_home=home, persist_writes=True):
                        items = client.paginate_list(ep1)
                    self.assertEqual([x["id"] for x in items], [1, 2, 3])
                    self.assertEqual(calls[0], (ep1, '"p1"'))
                    self.assertFalse(any("cursor=" in ep or "after=" in ep or "repositories/999/" in ep for ep, _ in calls), calls)
                    self.assertTrue(all(inm is None for _, inm in calls[1:]), calls)
                    self.assertEqual(len(calls[1:]), 3, calls)

            # 2) Verified same-repo numeric ID (learned from fresh 200 OK Link or GET repos/{repo}):
            #    legitimate repositories/42 succeeds on 304; tampered repositories/999 is rejected before request.
            cache_file1.unlink(missing_ok=True)
            server_uses_repo_id[0] = "42"
            client_verified = CliHttpClient("github", "github.com", pinned_token=token, runner=_runner, base_env={}, retry_sleep=lambda _: None)
            calls.clear()
            with readonly_etag_cache_scope(loop_home=home, persist_writes=True):
                warm = client_verified.paginate_list(ep1)
            self.assertEqual([x["id"] for x in warm], [1, 2, 3])

            # 304 hit reusing confirmed repositories/42 succeeds with zero fallback!
            calls.clear()
            with readonly_etag_cache_scope(loop_home=home, persist_writes=True):
                cached_ok = client_verified.paginate_list(ep1)
            self.assertEqual([x["id"] for x in cached_ok], [1, 2, 3])
            self.assertEqual(calls[0], (ep1, '"p1"'))
            self.assertEqual(len(calls), 3, calls)
            self.assertTrue(calls[1][0].startswith("repositories/42/"), calls)

            # Same client with cache tampered to OTHER repo ID 999 -> rejected before requesting 999!
            _seed_page1_cache('<https://api.github.com/repositories/999/issues/1/comments?per_page=1&page=2>; rel="next"')
            calls.clear()
            with readonly_etag_cache_scope(loop_home=home, persist_writes=True):
                recovered = client_verified.paginate_list(ep1)
            self.assertEqual([x["id"] for x in recovered], [1, 2, 3])
            self.assertFalse(any("repositories/999/" in ep for ep, _ in calls), calls)
            self.assertEqual(calls[0], (ep1, '"p1"'))
            self.assertTrue(all(inm is None for _, inm in calls[1:]), calls)

            # 3) Verified via fresh GET repos/{repo} metadata on a new client also authorizes repositories/42 on 304
            client_meta = CliHttpClient("github", "github.com", pinned_token=token, runner=_runner, base_env={}, retry_sleep=lambda _: None)
            _seed_page1_cache('<https://api.github.com/repositories/42/issues/1/comments?per_page=1&page=2>; rel="next"')
            calls.clear()
            with readonly_etag_cache_scope(loop_home=home, persist_writes=True):
                meta = client_meta.get_json(f"repos/{repo}")
                self.assertEqual(meta["id"], 42)
                cached_meta_ok = client_meta.paginate_list(ep1)
            self.assertEqual([x["id"] for x in cached_meta_ok], [1, 2, 3])
            self.assertTrue(any(ep.startswith("repositories/42/") for ep, _ in calls), calls)
            self.assertEqual(sum(1 for ep, _ in calls if ep == ep1), 1, calls)

    def test_r2_pure_cursor_pagination_preserved_and_numeric_to_cursor_switch_rejected(self) -> None:
        """Pure cursor pagination stays valid on 304, while switching from numeric page=2 to cursor mid-stream fails closed."""
        from xxn_lite_loop.forge import ForgeError
        from xxn_lite_loop.forge_http import validate_cached_pagination_step

        # Legitimate pure cursor pagination: page 1 (no page/cursor) -> page 2 (after=c1) -> page 3 (after=c2)
        validate_cached_pagination_step(
            "github",
            "repos/acme/demo/issues?per_page=50",
            "repos/acme/demo/issues?per_page=50&after=c1",
            page_index=2,
        )
        validate_cached_pagination_step(
            "github",
            "repos/acme/demo/issues?per_page=50&after=c1",
            "repos/acme/demo/issues?per_page=50&after=c2",
            page_index=3,
        )

        # Switching from numeric page=2 to cursor mid-stream MUST be rejected
        with self.assertRaises(ForgeError) as ctx_mid:
            validate_cached_pagination_step(
                "github",
                "repos/acme/demo/issues?per_page=50&page=2",
                "repos/acme/demo/issues?per_page=50&cursor=c3",
                page_index=3,
            )
        self.assertEqual(ctx_mid.exception.code, "etag_pagination_mismatch")

        # Explicit page=1 switching to cursor MUST be rejected
        with self.assertRaises(ForgeError) as ctx_p1:
            validate_cached_pagination_step(
                "github",
                "repos/acme/demo/issues?per_page=50&page=1",
                "repos/acme/demo/issues?per_page=50&cursor=c2",
                page_index=2,
            )
        self.assertEqual(ctx_p1.exception.code, "etag_pagination_mismatch")

    def test_r2_github_paginate_pages_rejects_unverified_repo_id_and_cursor_skip_before_request(self) -> None:
        """GitHubForge._paginate_pages shares the same cached-link guards and falls back once unconditionally."""
        repo = "acme/demo"
        owner = "alice"
        token = "ghp_r2_gh_paginate_pages"
        calls: list[tuple[str, str | None]] = []

        def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            del kwargs
            _, _, headers, ep = _parse_cli_api_cmd(cmd)
            inm = headers.get("if-none-match")
            calls.append((ep, inm))
            if ep.startswith("repositories/999/"):
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"check_runs": [{"id": 999}]}), stderr=b""
                )
            if "page=3" in ep:
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"check_runs": [{"id": 3}]}, headers={"ETag": '"cr3"'}), stderr=b""
                )
            if "page=2" in ep:
                hdrs = {
                    "ETag": '"cr2"',
                    "Link": f'<https://api.github.com/repos/{repo}/commits/abc/check-runs?per_page=1&page=3>; rel="next"',
                }
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"check_runs": [{"id": 2}]}, headers=hdrs), stderr=b""
                )
            if inm == '"cr1"':
                return subprocess.CompletedProcess(
                    list(cmd), 1, stdout=_http_resp("HTTP/2.0 304 Not Modified", None, headers={"ETag": '"cr1"'}), stderr=b"gh: HTTP 304\n"
                )
            hdrs = {
                "ETag": '"cr1"',
                "Link": f'<https://api.github.com/repos/{repo}/commits/abc/check-runs?per_page=1&page=2>; rel="next"',
            }
            return subprocess.CompletedProcess(
                list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"check_runs": [{"id": 1}]}, headers=hdrs), stderr=b""
            )

        ep1 = f"repos/{repo}/commits/abc/check-runs?per_page=1"
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".xxn-loop"
            home.mkdir()
            ckey1 = build_etag_cache_key(
                platform="github",
                normalized_host="github.com",
                identity_fingerprint=compute_identity_fingerprint(token) or "",
                repo_slug=repo,
                canonical_full_url=canonicalize_full_url("github", "https", "api.github.com", ep1),
            )
            cache_file1 = home / "cache" / "http-etag" / f"{ckey1}.json"
            cache_file1.parent.mkdir(parents=True, exist_ok=True)
            for label, bad_link in (
                ("cursor_page_skip", f'<https://api.github.com/repos/{repo}/commits/abc/check-runs?per_page=1&page=3&cursor=x>; rel="next"'),
                ("empty_cursor", f'<https://api.github.com/repos/{repo}/commits/abc/check-runs?per_page=1&page=2&cursor=>; rel="next"'),
                ("blank_after", f'<https://api.github.com/repos/{repo}/commits/abc/check-runs?per_page=1&page=2&after=%20>; rel="next"'),
                ("empty_and_nonempty_after", f'<https://api.github.com/repos/{repo}/commits/abc/check-runs?per_page=1&after=&after=c2>; rel="next"'),
                ("unverified_repo_id", '<https://api.github.com/repositories/999/commits/abc/check-runs?per_page=1&page=2>; rel="next"'),
            ):
                with self.subTest(case=label):
                    cache_file1.write_text(
                        json.dumps(
                            {
                                "v": 1,
                                "etag": '"cr1"',
                                "body_b64": base64.b64encode(b'{"check_runs": [{"id": 1}]}').decode("ascii"),
                                "headers_subset": {"etag": '"cr1"', "link": bad_link},
                                "list_len": None,
                            }
                        ),
                        encoding="utf-8",
                    )
                    calls.clear()
                    forge = GitHubForge(host="github.com", owner=owner, pinned_token=token, runner=_runner, base_env={}, retry_sleep=lambda _: None)
                    with readonly_etag_cache_scope(loop_home=home, persist_writes=True):
                        items, err_resp = forge._paginate_pages(
                            ep1,
                            lambda body: body.get("check_runs") if isinstance(body, dict) and isinstance(body.get("check_runs"), list) else None,
                            "check-runs",
                        )
                    self.assertIsNone(err_resp)
                    assert items is not None
                    self.assertEqual([x["id"] for x in items], [1, 2, 3])
                    self.assertFalse(any("cursor=" in ep or "after=" in ep or "repositories/999/" in ep for ep, _ in calls), calls)
                    self.assertEqual(calls[0], (ep1, '"cr1"'))
                    self.assertTrue(all(inm is None for _, inm in calls[1:]), calls)
                    self.assertEqual(len(calls[1:]), 3, calls)


if __name__ == "__main__":
    unittest.main()
