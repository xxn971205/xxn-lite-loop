"""Offline unit & integration tests for forge_http transport, B6/B7 guards, and PR 1A wiring fixes."""

from __future__ import annotations

import argparse
import contextvars
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Mapping, Sequence
from unittest import mock
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import commands_session as cs_mod  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.engine import compute_labels, default_baseline_branch, default_workdir, fold_issue  # noqa: E402
from xxn_lite_loop.baseline_integrity import (  # noqa: E402
    collect_known_merged_prs_by_repo,
    evaluate_issue_baseline_integrity,
)
from xxn_lite_loop.baseline_probe import inspect_github_baseline_integrity  # noqa: E402
from xxn_lite_loop.forge import (  # noqa: E402
    ForgeAuthError, ForgeAuthorMismatchError, ForgeConflictError, ForgeError,
    ForgeNetworkError, ForgeNotFoundError, ForgeRateLimitError, HostSessionStore, UnavailableHostSessionStore,
)
from xxn_lite_loop.forge_github import GitHubForge  # noqa: E402
from xxn_lite_loop.forge_http import (  # noqa: E402
    CliHttpClient, HttpApiResponse, READONLY_MAX_WORKERS, assert_authenticated_owner, classify_http_error,
    compute_loop_label_delta, extract_next_page_path, is_loop_label, paginate_json_list,
    parse_include_stdout, parse_json_safe, parse_server_date_second, redact_secrets,
    run_readonly_bounded, validate_repo_slug, validate_write_json_response,
)
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402
from xxn_lite_loop.write_ops import CommitStageError, _sync_labels_and_ledger, record_entry  # noqa: E402


def _http_bytes(status_line: str, headers: dict[str, str] | list[tuple[str, str]], body: Any, *, sep: str = "\r\n") -> bytes:
    items = headers.items() if isinstance(headers, dict) else headers
    head_lines = [status_line, *(f"{k}: {v}" for k, v in items)]
    body_str = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    return (sep.join(head_lines) + sep + sep + body_str).encode("utf-8")


def _completed(cmd: Sequence[str], *, stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(list(cmd), returncode, stdout=stdout, stderr=stderr)


class TestForgeHttpParsingAndErrors(unittest.TestCase):
    def test_parse_include_stdout_crlf_lf_chained_100_3xx_and_multi_link(self) -> None:
        raw_100 = (
            "HTTP/1.1 100 Continue\r\n\r\n"
            "HTTP/2.0 201 Created\r\n"
            "Date: Sun, 06 Dec 2026 10:15:30 GMT\r\n"
            "Link: <https://api.github.com/repos/o/r/issues?page=2>; rel=\"next\"\r\n"
            "Link: <https://api.github.com/repos/o/r/issues?page=5>; rel=\"last\"\r\n"
            "\r\n"
            '{"id": 42}'
        )
        code, hdrs, body = parse_include_stdout(raw_100)
        self.assertEqual(code, 201)
        self.assertEqual(parse_json_safe(body), {"id": 42})
        self.assertIn('rel="next"', hdrs["link"])
        self.assertIn('rel="last"', hdrs["link"])
        self.assertEqual(parse_server_date_second(hdrs), 1796552130)

        raw_302_lf = (
            "HTTP/1.1 302 Found\nLocation: https://api.github.com/repositories/9/issues\n\n"
            "HTTP/2.0 200 OK\nContent-Type: application/json\n\n"
            '[{"id": 1}]'
        )
        code2, hdrs2, body2 = parse_include_stdout(raw_302_lf)
        self.assertEqual(code2, 200)
        self.assertEqual(hdrs2["content-type"], "application/json")
        self.assertEqual(parse_json_safe(body2), [{"id": 1}])

        raw_standalone_302 = "HTTP/1.1 302 Found\r\nLocation: https://example.com\r\n\r\nRedirecting"
        code3, _, body3 = parse_include_stdout(raw_standalone_302)
        self.assertEqual(code3, 302)
        self.assertEqual(body3, "Redirecting")

        self.assertIsNone(parse_server_date_second({}))
        self.assertIsNone(parse_server_date_second({"date": "not-a-date"}))
        self.assertIsNone(parse_json_safe(""))
        self.assertIsNone(parse_json_safe('{"truncated":'))

    def test_all_five_forge_error_classes_cli_not_found_and_author_mismatch(self) -> None:
        err_missing = classify_http_error(
            "github", HttpApiResponse(None, {}, "", None, 127, "gh: not found", cli_not_found=True)
        )
        self.assertIs(type(err_missing), ForgeError)
        self.assertEqual(err_missing.code, "cli_not_found")
        self.assertFalse(err_missing.retryable)

        err_401 = classify_http_error(
            "github", HttpApiResponse(401, {}, '{"message":"Bad credentials"}', {"message": "Bad credentials"}, 1, "")
        )
        self.assertIsInstance(err_401, ForgeAuthError)
        self.assertFalse(err_401.retryable)

        err_404 = classify_http_error(
            "gitlab", HttpApiResponse(404, {}, '{"message":"404 Not Found"}', {"message": "404 Not Found"}, 1, "")
        )
        self.assertIsInstance(err_404, ForgeNotFoundError)
        self.assertIsInstance(err_404, KeyError)

        for status in (405, 406, 409, 422):
            with self.subTest(status=status):
                err_c = classify_http_error(
                    "github", HttpApiResponse(status, {}, '{"message":"conflict"}', {"message": "conflict"}, 1, "")
                )
                self.assertIsInstance(err_c, ForgeConflictError)
                self.assertFalse(err_c.retryable)

        err_429 = classify_http_error(
            "github", HttpApiResponse(429, {"retry-after": "60"}, '{"message":"slow down"}', {"message": "slow down"}, 1, "")
        )
        self.assertIsInstance(err_429, ForgeRateLimitError)
        self.assertTrue(err_429.retryable)
        self.assertIs(err_429.sent, False)

        err_503 = classify_http_error(
            "gitlab", HttpApiResponse(503, {}, "Service Unavailable", None, 1, "")
        )
        self.assertIsInstance(err_503, ForgeNetworkError)
        self.assertTrue(err_503.retryable)
        self.assertIsNone(err_503.sent)

        mm = ForgeAuthorMismatchError(
            "author mismatch", landed_comment_id=99, expected_author="alice", actual_author="bob"
        )
        self.assertIsInstance(mm, ForgeAuthorMismatchError)
        self.assertIsInstance(mm, ForgeAuthError)
        self.assertIsInstance(mm, ForgeError)
        self.assertEqual(mm.code, "author_mismatch")
        self.assertFalse(mm.retryable)
        self.assertEqual(mm.landed_comment_id, 99)
        self.assertEqual(mm.expected_author, "alice")
        self.assertEqual(mm.actual_author, "bob")

    def test_http_403_auth_vs_secondary_rate_limit_split(self) -> None:
        auth_403 = classify_http_error(
            "github",
            HttpApiResponse(403, {"x-ratelimit-remaining": "4999"}, '{"message":"Resource not accessible"}', {"message": "Resource not accessible"}, 1, ""),
        )
        self.assertIsInstance(auth_403, ForgeAuthError)
        self.assertNotIsInstance(auth_403, ForgeRateLimitError)

        for label, hdrs, body in (
            ("retry-after", {"retry-after": "30"}, {"message": "Forbidden"}),
            ("x-ratelimit-remaining-0", {"x-ratelimit-remaining": "0"}, {"message": "Forbidden"}),
            ("ratelimit-remaining-0", {"ratelimit-remaining": "0"}, {"message": "Forbidden"}),
            ("secondary-text", {}, {"message": "You have exceeded a secondary rate limit"}),
        ):
            with self.subTest(case=label):
                rl = classify_http_error(
                    "github",
                    HttpApiResponse(403, hdrs, json.dumps(body), body, 1, ""),
                )
                self.assertIsInstance(rl, ForgeRateLimitError)
                self.assertIs(rl.sent, False)

    def test_conservative_sent_tristate_and_local_unauth(self) -> None:
        for stderr in (
            "Get https://api.github.com/user: dial tcp: lookup api.github.com: no such host",
            "Post https://api.github.com/x: dial tcp 127.0.0.1:443: connect: connection refused",
            "Post https://api.github.com/x: proxyconnect tcp: dial tcp 127.0.0.1:7890: i/o timeout",
            "Post https://api.github.com/x: tls: handshake failure",
            "Post https://api.github.com/x: x509: certificate signed by unknown authority",
        ):
            with self.subTest(pre_send=stderr):
                err = classify_http_error("github", HttpApiResponse(None, {}, "", None, 1, stderr))
                self.assertIsInstance(err, ForgeNetworkError)
                self.assertIs(err.sent, False)

        for stderr in (
            "Post https://api.github.com/x: read tcp 10.0.0.1:50000->140.82.121.6:443: i/o timeout",
            "Post https://api.github.com/x: context deadline exceeded (Client.Timeout exceeded while awaiting headers)",
            "Post https://api.github.com/x: net/http: timeout awaiting response headers",
        ):
            with self.subTest(post_send=stderr):
                err = classify_http_error("github", HttpApiResponse(None, {}, "", None, 1, stderr))
                self.assertIsInstance(err, ForgeNetworkError)
                self.assertIs(err.sent, True)

        for resp in (
            HttpApiResponse(None, {}, "", None, 1, 'Post "https://api.github.com/x": EOF'),
            HttpApiResponse(None, {}, "", None, 1, "read tcp 10.0.0.1:1->1.2.3.4:443: read: connection reset by peer"),
            HttpApiResponse(None, {}, "", None, 1, "write tcp 10.0.0.1:1->1.2.3.4:443: broken pipe"),
            HttpApiResponse(None, {}, "", None, -1, "timed out after 30.0s", timed_out=True),
            HttpApiResponse(502, {}, "Bad Gateway", None, 1, ""),
        ):
            with self.subTest(unknown=resp.stderr or resp.status):
                err = classify_http_error("github", resp)
                self.assertIsInstance(err, ForgeNetworkError)
                self.assertIsNone(err.sent)

        unauth_gh = classify_http_error("github", HttpApiResponse(None, {}, "", None, 4, "To get started with GitHub CLI"))
        self.assertIsInstance(unauth_gh, ForgeAuthError)
        unauth_gl = classify_http_error("gitlab", HttpApiResponse(None, {}, "", None, 1, "no token found, run glab auth login"))
        self.assertIsInstance(unauth_gl, ForgeAuthError)

    def test_b6_write_response_guard_and_strict_204_allowlist(self) -> None:
        ok = validate_write_json_response(
            "github",
            HttpApiResponse(201, {}, '{"id": 10, "merged": false}', {"id": 10, "merged": False}, 0, ""),
            required_keys=("id", "merged"),
        )
        self.assertEqual(ok, {"id": 10, "merged": False})

        self.assertIsNone(
            validate_write_json_response(
                "github", HttpApiResponse(204, {}, "", None, 0, ""), allow_empty_204=True
            )
        )

        bad_cases = [
            ("empty_200_with_allow_empty_204", HttpApiResponse(200, {}, "", None, 0, ""), (), True),
            ("truncated_201", HttpApiResponse(201, {}, '{"id": 12', None, 0, ""), ("id",), False),
            ("empty_object_200_missing_id", HttpApiResponse(200, {}, "{}", {}, 0, ""), ("id",), False),
            ("empty_object_200_missing_merged", HttpApiResponse(200, {}, "{}", {}, 0, ""), ("merged",), False),
            ("empty_object_200_missing_state", HttpApiResponse(200, {}, "{}", {}, 0, ""), ("state",), False),
            ("2xx_nonzero_exit", HttpApiResponse(201, {}, '{"id": 12}', {"id": 12}, 1, "stream broken"), ("id",), False),
        ]
        for label, resp, req_keys, allow_204 in bad_cases:
            with self.subTest(case=label):
                with self.assertRaises(ForgeNetworkError) as cm:
                    validate_write_json_response("github", resp, required_keys=req_keys, allow_empty_204=allow_204)
                self.assertIs(cm.exception.sent, True)


class TestForgeHttpClientAndPagination(unittest.TestCase):
    def test_large_utf8_cjk_hidden_block_via_stdin_and_token_pinning_redaction(self) -> None:
        captured: dict[str, Any] = {}
        pinned = "ghp_MySuperSecretPinnedToken123456"
        huge_body = "中文内容测试\n" * 2000 + '<!-- loop:v1 {"kind":"receipt","key":"receipt:3.1#1"} -->'
        self.assertGreater(len(huge_body.encode("utf-8")), 16 * 1024)

        def fake_runner(cmd: Sequence[str], *, input: bytes | None = None, env: dict[str, str] | None = None, **_: Any) -> subprocess.CompletedProcess[bytes]:
            captured["cmd"] = list(cmd)
            captured["input"] = input
            captured["env"] = dict(env or {})
            return _completed(cmd, stdout=_http_bytes("HTTP/2.0 201 Created", {}, {"id": 77}))

        client = CliHttpClient("github", "github.com", pinned_token=pinned, runner=fake_runner, base_env={"PATH": "/usr/bin"})
        res = client.write_json("POST", "repos/o/r/issues/1/comments", json_body={"body": huge_body}, required_keys=("id",))
        self.assertEqual(res, {"id": 77})
        self.assertIn("--input", captured["cmd"])
        self.assertIn("Content-Type: application/json", captured["cmd"])
        self.assertNotIn(huge_body, " ".join(captured["cmd"]))
        self.assertNotIn(pinned, " ".join(captured["cmd"]))
        self.assertEqual(captured["env"]["NO_COLOR"], "1")
        self.assertEqual(captured["env"]["GH_TOKEN"], pinned)
        self.assertNotIn("GH_ENTERPRISE_TOKEN", captured["env"])
        self.assertEqual(json.loads(captured["input"].decode("utf-8"))["body"], huge_body)

        # N3: custom Content-Type (case-insensitive) is not duplicated; GET without json_body omits Content-Type
        custom_cmd: list[str] = []
        custom_client = CliHttpClient(
            "github", "github.com", pinned_token=pinned, base_env={},
            runner=lambda cmd, **_: (custom_cmd.extend(cmd), _completed(cmd, stdout=_http_bytes("HTTP/2.0 200 OK", {}, {"ok": True})))[1],
        )
        custom_client.request("PATCH", "repos/o/r/issues/1", json_body={"body": "x"}, headers={"content-type": "application/merge-patch+json"})
        ct_headers = [custom_cmd[i + 1] for i in range(len(custom_cmd) - 1) if custom_cmd[i] == "-H" and custom_cmd[i + 1].lower().startswith("content-type:")]
        self.assertEqual(ct_headers, ["content-type: application/merge-patch+json"])
        custom_cmd.clear()
        custom_client.request("GET", "user")
        self.assertFalse(any(a.lower().startswith("content-type:") for a in custom_cmd))

        # B1: GHE injects ONLY GH_ENTERPRISE_TOKEN (never touches GH_TOKEN); GitLab injects GITLAB_TOKEN
        ghe_env: dict[str, str] = {}
        ghe = CliHttpClient(
            "github", "ghe.internal", pinned_token="ghp_GheToken98765", base_env={"GH_TOKEN": "ghp_PublicStayIntact"},
            runner=lambda cmd, env=None, **_: (ghe_env.update(env or {}), _completed(cmd, stdout=_http_bytes("HTTP/2.0 200 OK", {}, {"login": "alice"})))[1],
        )
        self.assertEqual(ghe.get_json("user"), {"login": "alice"})
        self.assertEqual(ghe_env["GH_ENTERPRISE_TOKEN"], "ghp_GheToken98765")
        self.assertEqual(ghe_env["GH_TOKEN"], "ghp_PublicStayIntact")

        gl_env: dict[str, str] = {}
        gl = CliHttpClient(
            "gitlab", "gitlab.internal", pinned_token="glpat-GitLabSecret999", base_env={},
            runner=lambda cmd, env=None, **_: (gl_env.update(env or {}), _completed(cmd, stdout=_http_bytes("HTTP/2.0 200 OK", {}, {"username": "alice"})))[1],
        )
        self.assertEqual(gl.get_json("user"), {"username": "alice"})
        self.assertEqual(gl_env["GITLAB_TOKEN"], "glpat-GitLabSecret999")

        # Secret redaction in stderr and exception messages
        raw_leak = (
            f"failed with {pinned} and ghp_OtherToken99999 and github_pat_11ABCDEF1234 "
            f"and glpat-SecretLabToken12 and Authorization: Bearer eyJsecret.jwt "
            f"and Private-Token: gl_priv_999 and https://alice:s3cr3t@gitlab.internal/api"
        )
        scrubbed = redact_secrets(raw_leak, extra_secrets=[pinned])
        for secret in (pinned, "ghp_OtherToken99999", "github_pat_11ABCDEF1234", "glpat-SecretLabToken12", "eyJsecret.jwt", "gl_priv_999", "s3cr3t"):
            self.assertNotIn(secret, scrubbed)

        leak_client = CliHttpClient(
            "github", "github.com", pinned_token=pinned, base_env={},
            runner=lambda cmd, **_: _completed(cmd, stdout=_http_bytes("HTTP/2.0 401 Unauthorized", {}, {"message": f"bad {pinned}"}), stderr=f"Bearer {pinned}", returncode=1),
        )
        with self.assertRaises(ForgeAuthError) as cm:
            leak_client.get_json("user")
        self.assertNotIn(pinned, str(cm.exception))

        # FileNotFoundError & TimeoutExpired handling in CliHttpClient.request
        missing_cli = CliHttpClient("gitlab", "gitlab.internal", base_env={}, runner=lambda *_, **__: (_ for _ in ()).throw(FileNotFoundError("no glab")))
        with self.assertRaises(ForgeError) as cm_nf:
            missing_cli.get_json("user")
        self.assertEqual(cm_nf.exception.code, "cli_not_found")

        timeout_cli = CliHttpClient(
            "github", "github.com", pinned_token=pinned, base_env={},
            runner=lambda cmd, **_: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd, 1.0, stderr=f"stuck with {pinned}".encode("utf-8"))),
        )
        with self.assertRaises(ForgeNetworkError) as cm_to:
            timeout_cli.get_json("user")
        self.assertIsNone(cm_to.exception.sent)
        self.assertNotIn(pinned, str(cm_to.exception))

    def test_resolve_pinned_token_env_and_local_cli_fallback(self) -> None:
        self.assertEqual(CliHttpClient.resolve_pinned_token("github", "github.com", env={"GH_TOKEN": "ghp_envtok123"}), "ghp_envtok123")
        self.assertEqual(CliHttpClient.resolve_pinned_token("gitlab", "gitlab.internal", env={"GITLAB_TOKEN": "glpat-envtok123"}), "glpat-envtok123")

        # B1: strict host credential isolation across github.com, *.ghe.com (GHE Cloud), and GHE Server
        gh_calls: list[tuple[list[str], dict[str, str]]] = []
        def gh_runner(cmd: Sequence[str], env: Mapping[str, str] | None = None, **_: Any) -> subprocess.CompletedProcess[bytes]:
            gh_calls.append((list(cmd), dict(env or {})))
            return _completed(cmd, stdout=b"ghp_corp_yyy\n")

        shared_env = {"GH_TOKEN": "ghp_public_xxx", "GITHUB_TOKEN": "ghp_public_2"}
        ent_tok = CliHttpClient.resolve_pinned_token("github", "ghe.corp.com", env=shared_env, runner=gh_runner)
        self.assertEqual(ent_tok, "ghp_corp_yyy")
        self.assertEqual(gh_calls[0][0], ["gh", "auth", "token", "--hostname", "ghe.corp.com"])
        self.assertNotIn("GH_TOKEN", gh_calls[0][1])
        self.assertNotIn("GITHUB_TOKEN", gh_calls[0][1])
        ent_call_env: dict[str, str] = {}
        ent_client = CliHttpClient(
            "github", "ghe.corp.com", pinned_token=ent_tok, base_env=shared_env,
            runner=lambda cmd, env=None, **_: (ent_call_env.update(env or {}), _completed(cmd, stdout=_http_bytes("HTTP/2.0 200 OK", {}, {"login": "corp"})))[1],
        )
        self.assertEqual(ent_client.get_json("user"), {"login": "corp"})
        self.assertEqual(ent_call_env["GH_ENTERPRISE_TOKEN"], "ghp_corp_yyy")
        self.assertEqual(ent_call_env["GH_TOKEN"], "ghp_public_xxx")

        # GHE Cloud (*.ghe.com): fallback lookup strips public GH_TOKEN; request injects pinned token into GH_TOKEN (what gh reads)
        self.assertEqual(CliHttpClient.resolve_pinned_token("github", "api.acme.ghe.com", env=shared_env, runner=gh_runner), "ghp_corp_yyy")
        self.assertEqual(gh_calls[1][0], ["gh", "auth", "token", "--hostname", "acme.ghe.com"])
        self.assertNotIn("GH_TOKEN", gh_calls[1][1])
        coexist_env = {"GH_TOKEN": "ghp_public_xxx", "GITHUB_TOKEN": "ghp_public_2", "GH_ENTERPRISE_TOKEN": "ghp_ent_zzz"}
        self.assertEqual(CliHttpClient.resolve_pinned_token("github", "github.com", env=coexist_env), "ghp_public_xxx")
        self.assertEqual(CliHttpClient.resolve_pinned_token("github", "acme.ghe.com", env=coexist_env), "ghp_ent_zzz")
        cloud_env: dict[str, str] = {}
        cloud_client = CliHttpClient("github", "acme.ghe.com", pinned_token="ghp_ent_zzz", base_env=coexist_env, runner=lambda cmd, env=None, **_: (cloud_env.update(env or {}), _completed(cmd, stdout=_http_bytes("HTTP/2.0 200 OK", {}, {"login": "ent"})))[1])
        self.assertEqual((cloud_client.get_json("user"), cloud_env["GH_TOKEN"]), ({"login": "ent"}, "ghp_ent_zzz"))
        self.assertNotIn("GITHUB_TOKEN", cloud_env)
        unpinned_cloud_env = CliHttpClient("github", "acme.ghe.com", pinned_token=None, base_env=shared_env)._build_env()
        self.assertFalse("GH_TOKEN" in unpinned_cloud_env or "GITHUB_TOKEN" in unpinned_cloud_env)
        pub_call_env = CliHttpClient("github", "github.com", pinned_token="ghp_public_xxx", base_env=coexist_env)._build_env()
        self.assertEqual((pub_call_env["GH_TOKEN"], pub_call_env["GH_ENTERPRISE_TOKEN"]), ("ghp_public_xxx", "ghp_ent_zzz"))
        self.assertNotIn("GITHUB_TOKEN", pub_call_env)

        seen_cmds: list[list[str]] = []
        def runner(cmd: Sequence[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
            seen_cmds.append(list(cmd))
            return _completed(cmd, stdout=b"glpat-from-config\n")

        tok = CliHttpClient.resolve_pinned_token("gitlab", "gitlab.internal", env={}, runner=runner)
        self.assertEqual(tok, "glpat-from-config")
        self.assertEqual(seen_cmds, [["glab", "config", "get", "token", "--host", "gitlab.internal"]])

        self.assertIsNone(
            CliHttpClient.resolve_pinned_token(
                "github", "github.com", env={}, runner=lambda *_, **__: (_ for _ in ()).throw(FileNotFoundError("no gh"))
            )
        )

    def test_ghe_cloud_api_host_and_slash_normalized_pagination_loop_guard(self) -> None:
        # B4: <tenant>.ghe.com -> api.<tenant>.ghe.com; api.<tenant>.ghe.com normalizes --hostname to <tenant>.ghe.com
        ghe_cloud = CliHttpClient("github", "acme.ghe.com", base_env={})
        self.assertEqual(ghe_cloud.expected_api_host, "api.acme.ghe.com")
        seen_api_cmd: list[str] = []
        api_prefixed = CliHttpClient(
            "github", "api.acme.ghe.com", base_env={},
            runner=lambda cmd, **_: (seen_api_cmd.extend(cmd), _completed(cmd, stdout=_http_bytes("HTTP/2.0 200 OK", {}, {"ok": True})))[1],
        )
        self.assertEqual(api_prefixed.host, "acme.ghe.com")
        self.assertEqual(api_prefixed.expected_api_host, "api.acme.ghe.com")
        self.assertEqual(api_prefixed.get_json("user"), {"ok": True})
        self.assertEqual(seen_api_cmd[seen_api_cmd.index("--hostname") + 1], "acme.ghe.com")
        self.assertEqual(CliHttpClient("github", "ghe.corp.com", base_env={}).expected_api_host, "ghe.corp.com")
        pages = {
            "repos/o/r/issues?page=1": HttpApiResponse(
                200, {"link": '<https://api.acme.ghe.com/repos/o/r/issues?page=2>; rel="next"'}, "[1]", [1], 0, ""
            ),
            "repos/o/r/issues?page=2": HttpApiResponse(200, {}, "[2]", [2], 0, ""),
        }
        self.assertEqual(
            paginate_json_list(lambda ep: pages[ep], platform="github", endpoint="repos/o/r/issues?page=1", expected_api_host=ghe_cloud.expected_api_host),
            [1, 2],
        )
        with self.assertRaises(ForgeError) as cm_tenant:
            extract_next_page_path(
                "github", {"link": '<https://api.evil.ghe.com/repos/o/r/issues?page=2>; rel="next"'},
                ghe_cloud.expected_api_host, "repos/o/r/issues?page=1",
            )
        self.assertEqual(cm_tenant.exception.code, "pagination_host_mismatch")

        # B5: leading/trailing slash loop guard (both directions, never fires 2nd page)
        for start_ep, link_url in (("/repos/o/r/issues/?page=1", "https://api.github.com/repos/o/r/issues?page=1"), ("repos/o/r/issues?page=1", "https://api.github.com/repos/o/r/issues/?page=1")):
            with self.subTest(start_ep=start_ep, link_url=link_url):
                calls = {"n": 0}
                def fetch(_ep: str) -> HttpApiResponse:
                    calls["n"] += 1
                    return HttpApiResponse(200, {"link": f'<{link_url}>; rel="next"'}, "[42]", [42], 0, "")
                with self.assertRaises(ForgeError) as cm_loop:
                    paginate_json_list(fetch, platform="github", endpoint=start_ep, expected_api_host="api.github.com")
                self.assertEqual((cm_loop.exception.code, calls["n"]), ("pagination_loop", 1))

    def test_manual_pagination_github_gitlab_and_all_failure_modes(self) -> None:
        # GitHub multi-page with repositories/<id> rewrite, arbitrary Link param order & unquoted rel=next
        gh_pages = {
            "repos/o/r/issues/4/comments?per_page=2": HttpApiResponse(
                200,
                {"link": '<https://api.github.com/repositories/98765/issues/4/comments?per_page=2&page=2>; title="p2"; rel="next", <https://api.github.com/repositories/98765/issues/4/comments?per_page=2&page=3>; rel="last"'},
                '[{"id":1},{"id":2}]', [{"id": 1}, {"id": 2}], 0, "",
            ),
            "repositories/98765/issues/4/comments?per_page=2&page=2": HttpApiResponse(
                200,
                {"link": "<https://api.github.com/repositories/98765/issues/4/comments?per_page=2&page=3>; rel=next"},
                '[{"id":3}]', [{"id": 3}], 0, "",
            ),
            "repositories/98765/issues/4/comments?per_page=2&page=3": HttpApiResponse(
                200,
                {"link": '<https://api.github.com/repositories/98765/issues/4/comments?per_page=2&page=2>; rel="prev"'},
                '[{"id":4}]', [{"id": 4}], 0, "",
            ),
        }
        all_gh = paginate_json_list(
            lambda ep: gh_pages[ep],
            platform="github",
            endpoint="repos/o/r/issues/4/comments?per_page=2",
            expected_api_host="api.github.com",
        )
        self.assertEqual([x["id"] for x in all_gh], [1, 2, 3, 4])

        # GitLab Link (/api/v4/ stripping) + X-Next-Page fallback
        gl_pages = {
            "projects/a%2Fb/issues/1/notes?per_page=2": HttpApiResponse(
                200,
                {"link": '<https://gitlab.internal/api/v4/projects/a%2Fb/issues/1/notes?per_page=2&page=2>; rel="next"'},
                '[{"id":10}]', [{"id": 10}], 0, "",
            ),
            "projects/a%2Fb/issues/1/notes?per_page=2&page=2": HttpApiResponse(
                200,
                {"x-next-page": "3"},
                '[{"id":11}]', [{"id": 11}], 0, "",
            ),
            "projects/a%2Fb/issues/1/notes?per_page=2&page=3": HttpApiResponse(
                200,
                {"x-next-page": ""},
                '[{"id":12}]', [{"id": 12}], 0, "",
            ),
        }
        all_gl = paginate_json_list(
            lambda ep: gl_pages[ep],
            platform="gitlab",
            endpoint="projects/a%2Fb/issues/1/notes?per_page=2",
            expected_api_host="gitlab.internal",
        )
        self.assertEqual([x["id"] for x in all_gl], [10, 11, 12])

        # Cross-host / cross-scheme / wrong-port / embedded-cred rejection
        for bad_link in (
            '<https://evil.example.com/repos/o/r/issues?page=2>; rel="next"',
            '<http://api.github.com/repos/o/r/issues?page=2>; rel="next"',
            '<https://api.github.com:8443/repos/o/r/issues?page=2>; rel="next"',
            '<https://user:pass@api.github.com/repos/o/r/issues?page=2>; rel="next"',
        ):
            with self.subTest(bad_origin=bad_link):
                with self.assertRaises(ForgeError) as cm:
                    extract_next_page_path("github", {"link": bad_link}, "api.github.com", "repos/o/r/issues")
                self.assertEqual(cm.exception.code, "pagination_host_mismatch")

        # Malformed rel=next (incl. non-numeric port N1) MUST raise pagination_malformed_link, NEVER return None
        for malformed in (
            '<>; rel="next"',
            'https://api.github.com/repos/o/r/issues?page=2; rel="next"',
            '<https://api.github.com/repos/o/r/issues?page=2; rel="next"',
            '<not-a-url>; rel="next"',
            '<https://api.github.com/repos/o/r/issues?page=2>; rel="next',
            '<https://api.github.com:abc/repos/o/r/issues?page=2>; rel="next"',
        ):
            with self.subTest(malformed=malformed):
                with self.assertRaises(ForgeError) as cm:
                    extract_next_page_path("github", {"link": malformed}, "api.github.com", "repos/o/r/issues")
                self.assertEqual(cm.exception.code, "pagination_malformed_link")

        # Invalid GitLab X-Next-Page
        with self.assertRaises(ForgeError) as cm_x:
            extract_next_page_path("gitlab", {"x-next-page": "0"}, "gitlab.internal", "projects/a%2Fb/issues")
        self.assertEqual(cm_x.exception.code, "pagination_error")

        # Loop detection
        seen = {"repos/o/r/issues?page=1"}
        with self.assertRaises(ForgeError) as cm_loop:
            extract_next_page_path(
                "github",
                {"link": '<https://api.github.com/repos/o/r/issues?page=1>; rel="next"'},
                "api.github.com",
                "repos/o/r/issues?page=1",
                seen_endpoints=seen,
            )
        self.assertEqual(cm_loop.exception.code, "pagination_loop")

        # max_pages limit
        with self.assertRaises(ForgeError) as cm_cap:
            paginate_json_list(
                lambda ep: HttpApiResponse(
                    200,
                    {"link": f'<https://api.github.com/repos/o/r/issues?page={int(ep.split("page=")[-1]) + 1}>; rel="next"'},
                    "[1]", [1], 0, "",
                ),
                platform="github",
                endpoint="repos/o/r/issues?page=1",
                expected_api_host="api.github.com",
                max_pages=2,
            )
        self.assertEqual(cm_cap.exception.code, "pagination_limit")

        # Mid-page 500 aborts entire pagination (zero partial return)
        calls = {"n": 0}
        def mid_fail(_ep: str) -> HttpApiResponse:
            calls["n"] += 1
            if calls["n"] == 1:
                return HttpApiResponse(200, {"link": '<https://api.github.com/repos/o/r/issues?page=2>; rel="next"'}, "[1]", [1], 0, "")
            return HttpApiResponse(500, {}, "boom", None, 1, "server error")

        with self.assertRaises(ForgeNetworkError):
            paginate_json_list(mid_fail, platform="github", endpoint="repos/o/r/issues?page=1", expected_api_host="api.github.com")


class TestPureHelpersAndUnavailableHostStore(unittest.TestCase):
    def test_helpers_and_unavailable_host_session_store(self) -> None:
        self.assertTrue(is_loop_label("loop"))
        self.assertTrue(is_loop_label("loop:进行中"))
        self.assertFalse(is_loop_label("looping"))
        self.assertFalse(is_loop_label("priority:P0"))

        to_add, to_remove = compute_loop_label_delta(
            ["priority:P0", "loop", "loop:需求承接", "team:core"],
            ["other:biz", "loop", "loop:阶段交付", "loop:等您"],
        )
        self.assertEqual(to_add, ["loop:等您", "loop:阶段交付"])
        self.assertEqual(to_remove, ["loop:需求承接"])

        self.assertEqual(validate_repo_slug("github", "octo-org/my.repo_1"), "octo-org/my.repo_1")
        self.assertEqual(validate_repo_slug("gitlab", "group/sub-group/project.x"), "group/sub-group/project.x")
        for plat, bad in (
            ("github", "onlyone"),
            ("github", "a/b/c"),
            ("github", "a/../b"),
            ("github", "a/ b"),
            ("github", "/a/b"),
            ("gitlab", "single"),
            ("gitlab", "a//b"),
            ("gitlab", "a/b\n"),
            ("gitlab", "a\\b"),
        ):
            with self.subTest(plat=plat, bad=bad):
                with self.assertRaises(ValueError):
                    validate_repo_slug(plat, bad)  # type: ignore[arg-type]

        self.assertEqual(assert_authenticated_owner("alice", "alice"), "alice")
        self.assertEqual(assert_authenticated_owner("alice", None), "alice")
        with self.assertRaises(ForgeAuthError):
            assert_authenticated_owner("", "alice")
        with self.assertRaises(ForgeAuthError):
            assert_authenticated_owner("bob", "alice")

        store = UnavailableHostSessionStore("real backend has no host session store")
        self.assertIsInstance(store, HostSessionStore)
        self.assertIsNone(store.refresh())
        snap = store.query_sessions()
        self.assertIs(snap.trusted, False)
        self.assertEqual(snap.sessions, {})
        self.assertIn("real backend", snap.error)
        self.assertIsNone(store.get_session("o/r#1:brief:1#1"))
        self.assertFalse(store.is_session_running_on_host("o/r#1:brief:1#1"))
        self.assertFalse(store.terminate_session("o/r#1:brief:1#1"))


class _StrictProtocolForge:
    """Delegate wrapping FakeForge that strictly enforces canonical Forge Protocol signatures."""

    def __init__(self, inner: FakeForge) -> None:
        self._inner = inner
        self.self_hydrated_prs = inner.self_hydrated_prs
        self.get_pr_calls: list[dict[str, Any]] = []
        self.carry_over_calls: list[dict[str, Any]] = []
        self.add_comment_calls: int = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def add_comment(self, issue_ref: str, body: str, *, author: str | None = None, created_at: str | None = None) -> dict[str, Any]:
        self.add_comment_calls += 1
        return self._inner.add_comment(issue_ref, body, author=author, created_at=created_at)

    def get_pr(
        self, issue_ref: str, unit_attempt_key: str, *, repo: str | None = None,
        branch: str | None = None, base_branch: str | None = None, pr_id: str | None = None,
    ) -> dict[str, Any]:
        self.get_pr_calls.append({"issue_ref": issue_ref, "ua": unit_attempt_key, "repo": repo, "branch": branch, "base_branch": base_branch, "pr_id": pr_id})
        return self._inner.get_pr(issue_ref, unit_attempt_key, repo=repo, branch=branch, base_branch=base_branch, pr_id=pr_id)

    def carry_over_pr(
        self, issue_ref: str, from_ua_key: str, to_ua_key: str, *, repo: str | None = None, branch: str | None = None,
    ) -> dict[str, Any] | None:
        self.carry_over_calls.append({"issue_ref": issue_ref, "from": from_ua_key, "to": to_ua_key, "repo": repo, "branch": branch})
        return self._inner.carry_over_pr(issue_ref, from_ua_key, to_ua_key, repo=repo, branch=branch)


class TestWiringFixesAndB7IntentPreservation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / ".xxn-loop"
        for role in ("搭档", "调度", "巡检"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / "store.json"
        self.config_path = self.root / "config.json"
        self.config: dict[str, Any] = {"owner": "alice", "repos": ["o/r"]}
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        self.forge = FakeForge(self.store_path)
        self.wl = JsonlWriteLogStore(self.home / "write-log.jsonl")
        self.issue = self.forge.create_issue("o/r", "Wiring Test", "body", "alice", ["loop", "priority:P0", "team:core"])
        self.issue_ref = self.issue["ref"]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_compute_labels_and_fake_forge_preserve_business_labels_all_branches(self) -> None:
        # 1) Regular branch
        folded_reg = fold_issue(self.forge.get_issue(self.issue_ref), "alice")
        lbls_reg = compute_labels(folded_reg)
        self.assertIn("priority:P0", lbls_reg)
        self.assertIn("team:core", lbls_reg)
        self.assertIn("loop", lbls_reg)

        # FakeForge.update_issue preserves existing business labels even if caller passes only loop:*
        updated = self.forge.update_issue(self.issue_ref, labels=["loop", "loop:待复盘"])
        self.assertIn("priority:P0", updated["labels"])
        self.assertIn("team:core", updated["labels"])
        self.assertIn("loop:待复盘", updated["labels"])

        # 2) loop:待复盘 branch
        folded_retro = fold_issue(self.forge.get_issue(self.issue_ref), "alice")
        lbls_retro = compute_labels(folded_retro)
        self.assertIn("priority:P0", lbls_retro)
        self.assertIn("team:core", lbls_retro)
        self.assertIn("loop:待复盘", lbls_retro)
        self.assertIn("loop:采集分析复盘", lbls_retro)

        # 3) loop:已结束 branch
        self.forge.update_issue(self.issue_ref, labels=["loop", "loop:已结束"])
        folded_ended = fold_issue(self.forge.get_issue(self.issue_ref), "alice")
        lbls_ended = compute_labels(folded_ended)
        self.assertEqual(lbls_ended, ["loop", "loop:已结束", "priority:P0", "team:core"])

    def test_strict_protocol_add_comment_for_write_ops_and_receipt(self) -> None:
        strict = _StrictProtocolForge(self.forge)
        partner_dir = self.home / "roles" / "搭档"
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            record_entry(
                strict, self.config, self.issue_ref, "intake",
                {
                    "key": "intake", "owner": "alice", "source": "用户", "repos": ["o/r"],
                    "brought": {"需求说明": "body", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                },
                "需求登记", cwd=str(partner_dir), skip_sync=True, write_log=self.wl,
            )
            res = record_entry(
                strict, self.config, self.issue_ref, "run",
                {"key": "run:1", "stage": "", "refs": [], "state": "on"},
                "start run", cwd=str(partner_dir), write_log=self.wl,
            )
            self.assertEqual(res["status"], "新记")
            _sync_labels_and_ledger(strict, self.issue_ref, "alice", write_log=self.wl)

        # Verify record_entry catches ForgeAuthorMismatchError with landed_comment_id -> rc=4 + loop void
        self.forge.inject_fault(
            "add_comment", error="author_mismatch", persist_before_raise=True,
            expected_author="alice", actual_author="evil-bob", message="returned author bob != alice",
        )
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            with self.assertRaises(CommitStageError) as cm:
                record_entry(
                    strict, self.config, self.issue_ref, "run",
                    {"key": "run:2", "stage": "", "refs": [], "state": "off"},
                    "stop run", cwd=str(partner_dir), write_log=self.wl,
                )
        self.assertEqual(cm.exception.exit_code, 4)
        self.assertEqual(len(cm.exception.landed_comment_ids), 1)
        self.assertIn("loop void", cm.exception.recovery)

    def _seed_stage_brief(self, issue: dict[str, Any], *, tier: str = "直行", with_run: bool = True) -> tuple[Path, str]:
        ref = issue["ref"]
        dispatch_dir, partner_dir = self.home / "roles" / "调度", self.home / "roles" / "搭档"
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            stage_dir = Path(str(default_workdir(issue, "3.1", 1, repos=["o/r"])))
            stage_dir.mkdir(parents=True, exist_ok=True)
            record_entry(
                self.forge, self.config, ref, "intake",
                {"key": "intake:1", "stage": "", "refs": [], "owner": "alice", "source": "用户", "repos": ["o/r"], "brought": []},
                "intake", cwd=str(partner_dir), write_log=self.wl, skip_sync=True,
            )
            if with_run:
                record_entry(
                    self.forge, self.config, ref, "run",
                    {"key": "run:1", "stage": "", "refs": [], "state": "on"},
                    "go", cwd=str(partner_dir), write_log=self.wl, skip_sync=True,
                )
            record_entry(
                self.forge, self.config, ref, "plan",
                {
                    "key": "plan:v1", "stage": "", "refs": [], "version": 1, "tier": tier,
                    "gates": {"进入阶段交付": "自动", "进入环境验证": "自动"},
                    "stages": [{"id": "3.1", "name": "实现", "task": "t", "done_when": ["d"], "repo": "o/r"}],
                },
                "plan", cwd=str(partner_dir), write_log=self.wl, skip_sync=True,
            )
            record_entry(
                self.forge, self.config, ref, "brief",
                {
                    "key": "brief:3.1#1", "stage": "3.1", "attempt": 1, "refs": [], "title": "s1",
                    "session": "阶段", "workdir": str(stage_dir), "done_when": ["d"],
                    **({"branch": "loopwork/o+r-1-3.1-r1"} if tier == "定型" else {}),
                },
                "brief", cwd=str(dispatch_dir), write_log=self.wl, skip_sync=True,
            )
        return stage_dir, f"{ref}:brief:3.1#1"

    def _run_loop(self, cwd: Path, argv: list[str], *, forge_factory: Any = None) -> tuple[int, str, str]:
        prev_cwd = os.getcwd()
        out_buf, err_buf = io.StringIO(), io.StringIO()
        try:
            os.chdir(cwd)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                if forge_factory is not None:
                    with mock.patch("xxn_lite_loop.store.FakeForge", side_effect=forge_factory), redirect_stdout(out_buf), redirect_stderr(err_buf):
                        rc = loop_mod.main(["--store", str(self.store_path), "--config", str(self.config_path), *argv])
                else:
                    with redirect_stdout(out_buf), redirect_stderr(err_buf):
                        rc = loop_mod.main(["--store", str(self.store_path), "--config", str(self.config_path), *argv])
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_cmd_brief_passes_explicit_repo_branch_base_branch_for_pr_carryover(self) -> None:
        dispatch_dir = self.home / "roles" / "调度"
        stage_dir, _ = self._seed_stage_brief(self.issue, tier="定型", with_run=False)
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            record_entry(
                self.forge, self.config, self.issue_ref, "receipt",
                {
                    "key": "receipt:3.1#1", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"],
                    "status": "卡住", "reason": "卡住",
                    "checks": [{"id": "C1", "ok": False, "evidence": "blocked"}],
                },
                "stuck", cwd=str(stage_dir), write_log=self.wl, skip_sync=True,
            )
            ruling_dir = Path(str(default_workdir(self.issue, "裁决:3.1#1", 1, repos=["o/r"])))
            ruling_dir.mkdir(parents=True, exist_ok=True)
            record_entry(
                self.forge, self.config, self.issue_ref, "brief",
                {
                    "key": "brief:裁决:3.1#1#1", "stage": "裁决:3.1#1", "attempt": 1, "refs": ["receipt:3.1#1"],
                    "title": "r1", "session": "裁决", "workdir": str(ruling_dir), "done_when": ["r"],
                },
                "ruling brief", cwd=str(dispatch_dir), write_log=self.wl, skip_sync=True,
            )
            record_entry(
                self.forge, self.config, self.issue_ref, "ruling",
                {
                    "key": "ruling:3.1#1", "stage": "裁决:3.1#1", "refs": ["receipt:3.1#1"],
                    "outcome": "返工", "instructions": "retry on same PR",
                },
                "continue", cwd=str(ruling_dir), write_log=self.wl, skip_sync=True,
            )

        base = default_baseline_branch(self.forge.get_issue(self.issue_ref))
        self.forge.set_pr(
            self.issue_ref, "3.1#1", repo="o/r", pr_id="o/r#11",
            head="a" * 40, branch="loopwork/o+r-1-3.1-r1", base_branch=base, state="open",
        )
        strict = _StrictProtocolForge(self.forge)
        args = argparse.Namespace(
            action=None, issue=self.issue_ref, stage="3.1", attempt=2, session="阶段",
            refs="ruling:3.1#1", workdir="", key="", title="",
        )
        prev_cwd = os.getcwd()
        try:
            os.chdir(dispatch_dir)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}), redirect_stdout(io.StringIO()):
                rc = cs_mod.cmd_brief(args, strict, self.config, write_log=self.wl, host_store=self.forge)
        finally:
            os.chdir(prev_cwd)

        self.assertEqual(rc, 0)
        self.assertEqual(len(strict.get_pr_calls), 1)
        self.assertEqual(strict.get_pr_calls[0]["repo"], "o/r")
        self.assertEqual(strict.get_pr_calls[0]["branch"], "loopwork/o+r-1-3.1-r1")
        self.assertEqual(strict.get_pr_calls[0]["base_branch"], base)
        self.assertEqual(len(strict.carry_over_calls), 1)
        self.assertEqual(strict.carry_over_calls[0]["repo"], "o/r")
        self.assertEqual(strict.carry_over_calls[0]["branch"], "loopwork/o+r-1-3.1-r1")

    def _make_counting_factory(self) -> tuple[dict[str, int], Any]:
        post_count = {"n": 0}
        def _factory(path: str) -> _StrictProtocolForge:
            wrapper = _StrictProtocolForge(FakeForge(path))
            orig_add = wrapper.add_comment
            def _counted(issue_ref: str, body: str, *, author: str | None = None, created_at: str | None = None) -> dict[str, Any]:
                post_count["n"] += 1
                return orig_add(issue_ref, body, author=author, created_at=created_at)
            wrapper.add_comment = _counted  # type: ignore[method-assign]
            return wrapper
        return post_count, _factory

    def test_receipt_author_mismatch_exits_rc4_and_refuses_blind_resend(self) -> None:
        stage_dir, fq_brief = self._seed_stage_brief(self.issue)
        receipt_file = stage_dir / "receipt.md"
        receipt_file.write_text(
            "---\nstatus: 卡住\nreason: 卡住\nchecks:\n  - id: C1\n    ok: false\n    evidence: blocked\n---\n详细说明\n",
            encoding="utf-8",
        )
        self.forge.inject_fault(
            "add_comment", error="author_mismatch", persist_before_raise=True,
            expected_author="alice", actual_author="other-user", message="post-write author mismatch",
        )
        post_count, factory = self._make_counting_factory()

        rc1, out1, err1 = self._run_loop(stage_dir, ["receipt", "--brief", fq_brief, "--file", str(receipt_file)], forge_factory=factory)
        self.assertEqual(rc1, 4, err1 or out1)
        self.assertIn("loop void", out1 + err1)
        self.assertEqual(post_count["n"], 1)
        self.assertFalse((self.home / "receipt-intents").exists())

        rc2, out2, err2 = self._run_loop(stage_dir, ["receipt", "--brief", fq_brief, "--file", str(receipt_file)], forge_factory=factory)
        self.assertEqual(rc2, 4, err2 or out2)
        self.assertIn("loop void", out2 + err2)
        self.assertEqual(post_count["n"], 1)

        self.forge.refresh()
        issue2 = self.forge.create_issue("o/r", "Author Mismatch No Cid", "body", "alice", ["loop"])
        stage_dir2, fq_brief2 = self._seed_stage_brief(issue2)
        rcpt2 = stage_dir2 / "receipt.md"
        rcpt2.write_text(receipt_file.read_text(encoding="utf-8"), encoding="utf-8")
        self.forge.inject_fault(
            "add_comment", error="author_mismatch", persist_before_raise=False,
            expected_author="alice", actual_author="other-user", message="author mismatch without cid",
        )
        post_count["n"] = 0
        rc3, out3, err3 = self._run_loop(stage_dir2, ["receipt", "--brief", fq_brief2, "--file", str(rcpt2)], forge_factory=factory)
        self.assertEqual(rc3, 4, err3 or out3)
        self.assertEqual(post_count["n"], 1)
        self.assertFalse((self.home / "receipt-intents").exists())

    def test_b3_void_author_mismatch_allows_clean_recovery_without_duplicating_committed(self) -> None:
        self.forge.refresh()
        issue = self.forge.create_issue("o/r", "B3 Void Recovery", "body", "alice", ["loop"])
        ref = issue["ref"]
        stage_dir, fq_brief = self._seed_stage_brief(issue)
        partner_dir = self.home / "roles" / "搭档"
        rcpt = stage_dir / "receipt.md"
        rcpt.write_text(
            "---\nstatus: 卡住\nreason: 卡住\nreviews:\n  - round: 1\n    pass: true\n    blocking: 0\n    summary: r1 ok\n"
            "checks:\n  - id: C1\n    ok: false\n    evidence: blocked\n---\nB3 恢复正文\n",
            encoding="utf-8",
        )
        # First comment (review:3.1#1-r1) commits cleanly; second comment (receipt:3.1#1) hits author_mismatch
        self.forge.inject_fault(
            "add_comment", error="author_mismatch", persist_before_raise=True, match_key="receipt:3.1#1",
            expected_author="alice", actual_author="evil-bob", message="second comment wrong author",
        )
        post_count, factory = self._make_counting_factory()

        rc1, out1, err1 = self._run_loop(stage_dir, ["receipt", "--brief", fq_brief, "--file", str(rcpt)], forge_factory=factory)
        self.assertEqual(rc1, 4, err1 or out1)
        self.assertEqual(post_count["n"], 2)

        self.forge.refresh()
        comments_after_rc4 = self.forge.get_issue(ref)["comments"]
        rev_cid = next(int(c["id"]) for c in comments_after_rc4 if '"key":"review:3.1#1-r1"' in c.get("body", ""))
        bad_cid = next(int(c["id"]) for c in comments_after_rc4 if '"key":"receipt:3.1#1"' in c.get("body", ""))
        self.assertFalse((self.home / "receipt-intents").exists())

        # Before void: re-run is rejected with 0 new POSTs
        rc_pre, _, _ = self._run_loop(stage_dir, ["receipt", "--brief", fq_brief, "--file", str(rcpt)], forge_factory=factory)
        self.assertNotEqual(rc_pre, 0)
        self.assertEqual(post_count["n"], 2)

        # Partner follows the EXACT recovery guidance printed by rc=4 (must ONLY void bad_cid, never committed rev_cid)
        p1 = json.loads(out1.strip())
        self.assertNotIn(f"--comment {rev_cid}", p1["recovery"])
        self.assertIn(f"--comment {bad_cid}", p1["recovery"])
        void_cids = [int(m) for m in re.findall(r"--comment\s+(\d+)", p1["recovery"])]
        self.assertEqual(void_cids, [bad_cid])
        for vcid in void_cids:
            rc_void, out_v, err_v = self._run_loop(partner_dir, ["void", "--issue", ref, "--comment", str(vcid), "--reason", "作者不符"])
            self.assertEqual(rc_void, 0, err_v or out_v)

        # While review:3.1#1-r1 awaits its retried receipt, folded.corrupted is non-empty so B5 freezes ledger writes
        self.forge.refresh()
        self.assertFalse(any('"kind":"ledger"' in c.get("body", "") for c in self.forge.get_issue(ref)["comments"]))

        # Re-run `loop receipt` in original stage dir -> rc=0, review NOT duplicated, receipt posted as owner,
        # anomaly clears and Stage C creates the initial ledger comment (total add_comment: 2 + 1 receipt + 1 ledger = 4)
        rc_ok, out_ok, err_ok = self._run_loop(stage_dir, ["receipt", "--brief", fq_brief, "--file", str(rcpt)], forge_factory=factory)
        self.assertEqual(rc_ok, 0, err_ok or out_ok)
        self.assertEqual(post_count["n"], 4)
        self.assertFalse((self.home / "receipt-intents").exists())

        self.forge.refresh()
        comments = self.forge.get_issue(ref)["comments"]
        rev_comments = [c for c in comments if c.get("author") == "alice" and '"review:3.1#1-r1"' in c.get("body", "")]
        rcpt_comments = [c for c in comments if c.get("author") == "alice" and '"receipt:3.1#1"' in c.get("body", "")]
        self.assertEqual([c["id"] for c in rev_comments], [rev_cid])
        self.assertEqual(len(rcpt_comments), 1)
        self.assertGreater(int(rcpt_comments[0]["id"]), bad_cid)
        self.assertIn(int(rcpt_comments[0]["id"]), self.wl.load_issue_entries(ref))


class TestReadonlyGetRetryAndBoundedConcurrency(unittest.TestCase):
    def test_te5_readonly_get_transient_retries_recover_and_exhaust_rc3(self) -> None:
        transient_cases = [
            ("http_502", lambda cmd: _completed(cmd, stdout=_http_bytes("HTTP/2.0 502 Bad Gateway", {}, "Bad Gateway"), returncode=1)),
            ("http_503", lambda cmd: _completed(cmd, stdout=_http_bytes("HTTP/2.0 503 Service Unavailable", {}, "Service Unavailable"), returncode=1)),
            ("http_504", lambda cmd: _completed(cmd, stdout=_http_bytes("HTTP/2.0 504 Gateway Timeout", {}, "Gateway Timeout"), returncode=1)),
            ("eof", lambda cmd: _completed(cmd, stderr=b'Get "https://api.github.com/user": EOF', returncode=1)),
            ("conn_reset", lambda cmd: _completed(cmd, stderr=b"read tcp 10.0.0.1:1->1.2.3.4:443: read: Connection Reset By Peer", returncode=1)),
        ]
        for label, make_fail in transient_cases:
            for fail_count in (1, 2):
                with self.subTest(case=label, fail_count=fail_count):
                    attempts = 0
                    sleeps: list[float] = []

                    def runner(cmd: Sequence[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
                        nonlocal attempts
                        attempts += 1
                        if attempts <= fail_count:
                            return make_fail(cmd)
                        return _completed(cmd, stdout=_http_bytes("HTTP/2.0 200 OK", {}, {"ok": label}))

                    client = CliHttpClient("github", "github.com", pinned_token="tok", runner=runner, base_env={}, retry_sleep=sleeps.append)
                    self.assertEqual(client.get_json("user"), {"ok": label})
                    self.assertEqual(attempts, fail_count + 1)
                    self.assertEqual(len(sleeps), fail_count)

            # Exhausting all 3 attempts raises ForgeNetworkError (CLI rc=3)
            with self.subTest(case=label, exhausted=True):
                attempts = 0
                sleeps = []

                def always_fail(cmd: Sequence[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
                    nonlocal attempts
                    attempts += 1
                    return make_fail(cmd)

                client = CliHttpClient("github", "github.com", pinned_token="tok", runner=always_fail, base_env={}, retry_sleep=sleeps.append)
                with self.assertRaises(ForgeNetworkError):
                    client.get_json("user")
                self.assertEqual(attempts, 3)
                self.assertEqual(len(sleeps), 2)

        # Mid-pagination page-2 transient 503 recovers cleanly without losing page 1
        p2_calls = 0
        sleeps_pg: list[float] = []

        def page_runner(cmd: Sequence[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal p2_calls
            ep = cmd[-1]
            if ep == "repos/o/r/issues/1/comments?per_page=100":
                hdrs = {"Link": '<https://api.github.com/repos/o/r/issues/1/comments?page=2>; rel="next"'}
                return _completed(cmd, stdout=_http_bytes("HTTP/2.0 200 OK", hdrs, [{"id": 1}]))
            if ep == "repos/o/r/issues/1/comments?page=2":
                p2_calls += 1
                if p2_calls == 1:
                    return _completed(cmd, stdout=_http_bytes("HTTP/2.0 503 Service Unavailable", {}, "retry"), returncode=1)
                return _completed(cmd, stdout=_http_bytes("HTTP/2.0 200 OK", {}, [{"id": 2}]))
            raise AssertionError(f"unexpected endpoint: {ep}")

        pg_client = CliHttpClient("github", "github.com", pinned_token="tok", runner=page_runner, base_env={}, retry_sleep=sleeps_pg.append)
        self.assertEqual(pg_client.paginate_list("repos/o/r/issues/1/comments?per_page=100"), [{"id": 1}, {"id": 2}])
        self.assertEqual(p2_calls, 2)
        self.assertEqual(len(sleeps_pg), 1)

    def test_te5_non_transient_errors_timeout_dns_tls_and_local_unauth_never_retry(self) -> None:
        non_retry_cases = [
            ("http_401", "github", lambda cmd: _completed(cmd, stdout=_http_bytes("HTTP/2.0 401 Unauthorized", {}, {"message": "bad"}), returncode=1), ForgeAuthError),
            ("http_403", "github", lambda cmd: _completed(cmd, stdout=_http_bytes("HTTP/2.0 403 Forbidden", {}, {"message": "denied"}), returncode=1), ForgeAuthError),
            ("http_404", "github", lambda cmd: _completed(cmd, stdout=_http_bytes("HTTP/2.0 404 Not Found", {}, {"message": "missing"}), returncode=1), ForgeNotFoundError),
            ("http_409", "github", lambda cmd: _completed(cmd, stdout=_http_bytes("HTTP/2.0 409 Conflict", {}, {"message": "conflict"}), returncode=1), ForgeConflictError),
            ("http_422", "github", lambda cmd: _completed(cmd, stdout=_http_bytes("HTTP/2.0 422 Unprocessable", {}, {"message": "bad"}), returncode=1), ForgeConflictError),
            ("http_429", "github", lambda cmd: _completed(cmd, stdout=_http_bytes("HTTP/2.0 429 Too Many Requests", {"Retry-After": "10"}, {"message": "slow"}), returncode=1), ForgeRateLimitError),
            ("dns_error", "github", lambda cmd: _completed(cmd, stderr=b"dial tcp: lookup api.github.com: no such host", returncode=1), ForgeNetworkError),
            ("tls_error", "github", lambda cmd: _completed(cmd, stderr=b"tls: handshake failure: EOF", returncode=1), ForgeNetworkError),
            ("gh_unauth_rc4", "github", lambda cmd: _completed(cmd, stderr=b"EOF while checking auth", returncode=4), ForgeAuthError),
            ("glab_unauth", "gitlab", lambda cmd: _completed(cmd, stderr=b"no token found, run glab auth login (EOF)", returncode=1), ForgeAuthError),
        ]
        for label, platform, make_resp, exc_cls in non_retry_cases:
            with self.subTest(case=label):
                calls = 0
                sleeps: list[float] = []

                def runner(cmd: Sequence[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
                    nonlocal calls
                    calls += 1
                    return make_resp(cmd)

                client = CliHttpClient(platform, "github.com" if platform == "github" else "gitlab.com", pinned_token="tok", runner=runner, base_env={}, retry_sleep=sleeps.append)
                with self.assertRaises(exc_cls):
                    client.get_json("user")
                self.assertEqual(calls, 1)
                self.assertEqual(sleeps, [])

        # TimeoutExpired must never retry
        timeout_calls = 0
        timeout_sleeps: list[float] = []

        def timeout_runner(cmd: Sequence[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal timeout_calls
            timeout_calls += 1
            raise subprocess.TimeoutExpired(cmd, 5.0, stderr=b"EOF")

        t_client = CliHttpClient("github", "github.com", pinned_token="tok", runner=timeout_runner, base_env={}, retry_sleep=timeout_sleeps.append)
        with self.assertRaises(ForgeNetworkError):
            t_client.get_json("user")
        self.assertEqual(timeout_calls, 1)
        self.assertEqual(timeout_sleeps, [])

    def test_te5_before_retry_runs_after_sleep_and_can_abort_next_get(self) -> None:
        events: list[str] = []
        calls = 0

        def runner(cmd: Sequence[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal calls
            calls += 1
            events.append(f"get:{calls}")
            if calls == 1:
                return _completed(cmd, stdout=_http_bytes("HTTP/2.0 503 Service Unavailable", {}, "busy"), returncode=1)
            return _completed(cmd, stdout=_http_bytes("HTTP/2.0 200 OK", {}, {"ok": True}))

        def abort_check() -> None:
            events.append("before_retry")
            raise ForgeAuthError("switched user during backoff")

        client = CliHttpClient(
            "github", "github.com", pinned_token=None, runner=runner, base_env={},
            retry_sleep=lambda secs: events.append(f"sleep:{secs}"),
        )
        with self.assertRaises(ForgeAuthError):
            client.request("GET", "repos/o/r/pulls/1", before_retry=abort_check)
        self.assertEqual(calls, 1)
        self.assertEqual(events, ["get:1", f"sleep:{events[1].split(':', 1)[1]}", "before_retry"])

    def test_te6_non_get_and_body_requests_never_retry_and_preserve_sent_tristate(self) -> None:
        cases = [
            ("POST", "repos/o/r/issues/1/comments", {"body": "hi"}),
            ("PATCH", "repos/o/r/issues/1", {"body": "upd"}),
            ("PUT", "repos/o/r/pulls/1/merge", {"sha": "a" * 40}),
            ("DELETE", "repos/o/r/issues/1/labels/loop", None),
            ("POST", "graphql", {"query": "{ viewer { login } }"}),
            ("GET", "repos/o/r/issues/1", {"unexpected_body": True}),
        ]
        for method, ep, body in cases:
            for fail_kind in ("502", "503", "504", "eof"):
                with self.subTest(method=method, endpoint=ep, fail_kind=fail_kind):
                    calls = 0
                    sleeps: list[float] = []

                    def runner(cmd: Sequence[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
                        nonlocal calls
                        calls += 1
                        if fail_kind == "eof":
                            return _completed(cmd, stderr=b'Post "https://api.github.com/x": EOF', returncode=1)
                        return _completed(cmd, stdout=_http_bytes(f"HTTP/2.0 {fail_kind} Err", {}, "err"), returncode=1)

                    client = CliHttpClient("github", "github.com", pinned_token="tok", runner=runner, base_env={}, retry_sleep=sleeps.append)
                    resp = client.request(method, ep, json_body=body, before_retry=lambda: self.fail("must not retry"))
                    self.assertEqual(calls, 1)
                    self.assertEqual(sleeps, [])
                    err = classify_http_error("github", resp)
                    self.assertIsInstance(err, ForgeNetworkError)
                    self.assertIsNone(err.sent)

    def test_te4_run_readonly_bounded_peak_reentrancy_ordering_and_exception_replay(self) -> None:
        self.assertEqual(READONLY_MAX_WORKERS, 4)

        # 1. Real concurrency with 2 <= peak <= 4, ContextVar propagation, and strict index-order output
        tag_var: contextvars.ContextVar[str] = contextvars.ContextVar("te4_tag", default="unset")
        lock = threading.Lock()
        active = 0
        peak = 0
        barrier = threading.Barrier(4, timeout=3.0)

        def work(idx: int) -> tuple[int, str]:
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                if idx < 4:
                    barrier.wait()
                # Out-of-order completion: smaller indices finish later
                time.sleep(0.015 * (6 - idx))
                return idx, tag_var.get()
            finally:
                with lock:
                    active -= 1

        tok = tag_var.set("propagated-ctx")
        try:
            out = run_readonly_bounded(list(range(6)), work)
        finally:
            tag_var.reset(tok)
        self.assertEqual(out, [(i, "propagated-ctx") for i in range(6)])
        self.assertGreaterEqual(peak, 2)
        self.assertLessEqual(peak, 4)

        # 2. Nested calls automatically degrade to serial with global peak <= 4 and zero deadlock
        nested_lock = threading.Lock()
        nested_active = 0
        nested_peak = 0
        inner_threads_matched: list[bool] = []

        def outer(x: int) -> list[int]:
            outer_tid = threading.get_ident()

            def inner(y: int) -> int:
                nonlocal nested_active, nested_peak
                with nested_lock:
                    nested_active += 1
                    nested_peak = max(nested_peak, nested_active)
                    inner_threads_matched.append(threading.get_ident() == outer_tid)
                try:
                    time.sleep(0.01)
                    return x * 10 + y
                finally:
                    with nested_lock:
                        nested_active -= 1

            return run_readonly_bounded([1, 2, 3, 4], inner)

        nested_out = run_readonly_bounded([1, 2, 3, 4, 5], outer)
        self.assertEqual(nested_out, [[x * 10 + y for y in (1, 2, 3, 4)] for x in (1, 2, 3, 4, 5)])
        self.assertLessEqual(nested_peak, 4)
        self.assertTrue(all(inner_threads_matched))

        # 3. enabled=False and len < 2 run serially in caller thread
        main_tid = threading.get_ident()
        tids_disabled = run_readonly_bounded([1, 2, 3, 4], lambda _: threading.get_ident(), enabled=False)
        self.assertEqual(tids_disabled, [main_tid] * 4)
        tids_single = run_readonly_bounded([1], lambda _: threading.get_ident())
        self.assertEqual(tids_single, [main_tid])
        self.assertEqual(run_readonly_bounded([], lambda x: x), [])

        # 4. Deterministic index-order exception replay (slower index-0 error wins over faster index-1 error)
        def failing_work(idx: int) -> int:
            if idx == 0:
                time.sleep(0.04)
                raise ValueError("index-0-first")
            if idx == 1:
                raise RuntimeError("index-1-faster")
            return idx

        with self.assertRaisesRegex(ValueError, "index-0-first"):
            run_readonly_bounded([0, 1, 2, 3], failing_work)

        # 5. Process-wide cap across two concurrent independent top-level calls stays <= 4
        proc_lock = threading.Lock()
        proc_active = 0
        proc_peak = 0
        start_evt = threading.Event()

        def proc_work(val: int) -> int:
            nonlocal proc_active, proc_peak
            with proc_lock:
                proc_active += 1
                proc_peak = max(proc_peak, proc_active)
            try:
                time.sleep(0.03)
                return val * 2
            finally:
                with proc_lock:
                    proc_active -= 1

        call_results: list[list[int]] = [[], []]

        def _caller(slot: int, offset: int) -> None:
            start_evt.wait()
            call_results[slot] = run_readonly_bounded([offset + i for i in range(4)], proc_work)

        t1 = threading.Thread(target=_caller, args=(0, 0))
        t2 = threading.Thread(target=_caller, args=(1, 10))
        t1.start()
        t2.start()
        start_evt.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        self.assertEqual(call_results[0], [0, 2, 4, 6])
        self.assertEqual(call_results[1], [20, 22, 24, 26])
        self.assertGreaterEqual(proc_peak, 2)
        self.assertLessEqual(proc_peak, 4)

    def test_te4_run_readonly_bounded_mixed_single_serial_and_nested_fanout_budget(self) -> None:
        # 1. 4-way parallel + 1-item direct + enabled=False serial mixed calls share one <= 4 process cap
        for mode in ("single_item", "enabled_false"):
            with self.subTest(mixed_mode=mode):
                lock = threading.Lock()
                active = 0
                peak = 0
                four_paused = threading.Event()
                release = threading.Event()
                b_tids: list[int] = []
                b_thread_ident: list[int] = []
                res_a: list[int] = []
                res_b: list[int] = []

                def work(val: int) -> int:
                    nonlocal active, peak
                    with lock:
                        active += 1
                        peak = max(peak, active)
                        if active == 4 and val < 4:
                            four_paused.set()
                    try:
                        if val < 4:
                            self.assertTrue(release.wait(timeout=3.0))
                        else:
                            b_tids.append(threading.get_ident())
                            time.sleep(0.01)
                        return val * 10
                    finally:
                        with lock:
                            active -= 1

                def caller_a() -> None:
                    res_a.extend(run_readonly_bounded([0, 1, 2, 3], work))

                def caller_b() -> None:
                    b_thread_ident.append(threading.get_ident())
                    if mode == "single_item":
                        res_b.extend(run_readonly_bounded([9], work))
                    else:
                        res_b.extend(run_readonly_bounded([10, 11], work, enabled=False))

                ta = threading.Thread(target=caller_a)
                ta.start()
                self.assertTrue(four_paused.wait(timeout=3.0))
                tb = threading.Thread(target=caller_b)
                tb.start()
                time.sleep(0.05)
                release.set()
                ta.join(timeout=5.0)
                tb.join(timeout=5.0)
                self.assertFalse(ta.is_alive())
                self.assertFalse(tb.is_alive())
                self.assertEqual(res_a, [0, 10, 20, 30])
                expected_b = [90] if mode == "single_item" else [100, 110]
                self.assertEqual(res_b, expected_b)
                self.assertEqual(b_tids, [b_thread_ident[0]] * len(expected_b))
                self.assertEqual(peak, 4)

        # 2. Single-item outer -> 4-item inner fan-out keeps full 4-way concurrency (does not serialize or cap at 3)
        inner_lock = threading.Lock()
        inner_active = 0
        inner_peak = 0
        inner_barrier = threading.Barrier(4, timeout=3.0)

        def inner_work(y: int) -> int:
            nonlocal inner_active, inner_peak
            with inner_lock:
                inner_active += 1
                inner_peak = max(inner_peak, inner_active)
            try:
                inner_barrier.wait()
                return y + 1
            finally:
                with inner_lock:
                    inner_active -= 1

        single_outer_out = run_readonly_bounded([0], lambda _: run_readonly_bounded([1, 2, 3, 4], inner_work))
        self.assertEqual(single_outer_out, [[2, 3, 4, 5]])
        self.assertEqual(inner_peak, 4)

        # 3. 4 concurrent single-item outer callers entering 4-item inner fan-outs: zero deadlock and peak <= 4
        fan_lock = threading.Lock()
        fan_active = 0
        fan_peak = 0
        fan_start = threading.Event()
        fan_results: list[list[list[int]]] = [[] for _ in range(4)]

        def fan_inner(val: int) -> int:
            nonlocal fan_active, fan_peak
            with fan_lock:
                fan_active += 1
                fan_peak = max(fan_peak, fan_active)
            try:
                time.sleep(0.015)
                return val
            finally:
                with fan_lock:
                    fan_active -= 1

        def fan_caller(slot: int) -> None:
            fan_start.wait()
            fan_results[slot] = run_readonly_bounded(
                [slot],
                lambda s: run_readonly_bounded([s * 10 + j for j in range(4)], fan_inner),
            )

        threads = [threading.Thread(target=fan_caller, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        fan_start.set()
        for t in threads:
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
        self.assertEqual(fan_results, [[[i * 10 + j for j in range(4)]] for i in range(4)])
        self.assertGreaterEqual(fan_peak, 2)
        self.assertLessEqual(fan_peak, 4)

        # 4. Exception inside single-item outer -> inner fan-out releases all slots cleanly (4-way barrier still passes)
        def boom_inner(val: int) -> int:
            if val == 0:
                raise RuntimeError("boom-0")
            return val

        with self.assertRaisesRegex(RuntimeError, "boom-0"):
            run_readonly_bounded([0], lambda _: run_readonly_bounded([0, 1, 2, 3], boom_inner))

        verify_barrier = threading.Barrier(4, timeout=3.0)
        self.assertEqual(
            run_readonly_bounded([0, 1, 2, 3], lambda x: (verify_barrier.wait(), x)[1]),
            [0, 1, 2, 3],
        )

        # 5. Async BaseException during inner slot re-acquire does not over-release BoundedSemaphore
        from xxn_lite_loop import forge_http as fh_mod

        orig_slots = fh_mod._READONLY_GLOBAL_SLOTS

        class _InterruptOnReacquire:
            def __init__(self, inner_sem: threading.BoundedSemaphore) -> None:
                self._sem = inner_sem
                self._acquires = 0

            def acquire(self, *args: Any, **kwargs: Any) -> bool:
                self._acquires += 1
                if self._acquires == 4:
                    raise KeyboardInterrupt("simulated async interrupt on reacquire")
                return self._sem.acquire(*args, **kwargs)

            def release(self) -> None:
                self._sem.release()

            def __enter__(self) -> bool:
                return self.acquire()

            def __exit__(self, *args: Any) -> None:
                self.release()

        proxy_sem = _InterruptOnReacquire(threading.BoundedSemaphore(READONLY_MAX_WORKERS))
        fh_mod._READONLY_GLOBAL_SLOTS = proxy_sem  # type: ignore[assignment]
        try:
            with self.assertRaises(KeyboardInterrupt):
                run_readonly_bounded([0], lambda _: run_readonly_bounded([1, 2], lambda y: y))
            # Semaphore stays balanced at 4 permits and ContextVar is clean
            for _ in range(READONLY_MAX_WORKERS):
                self.assertTrue(proxy_sem._sem.acquire(blocking=False))
            for _ in range(READONLY_MAX_WORKERS):
                proxy_sem._sem.release()
            self.assertFalse(fh_mod._HOLDS_READONLY_SLOT.get())
        finally:
            fh_mod._READONLY_GLOBAL_SLOTS = orig_slots


class TestGithubBaselineKnownPrFallback(unittest.TestCase):
    repo = "org/app"
    other_repo = "org/other"
    baseline = "loop/org+app-323-main"
    anchor = "a" * 40
    commit = "b" * 40
    commit2 = "d" * 40

    class Client:
        def __init__(
            self,
            outer: "TestGithubBaselineKnownPrFallback",
            pulls: Any,
            *,
            commits: Sequence[str] | None = None,
            commit_pulls: Mapping[str, list[dict[str, Any]]] | None = None,
        ) -> None:
            self.outer = outer
            self.commits = list(commits) if commits is not None else [outer.commit]
            self.commit_pulls = dict(commit_pulls or {})
            self.pulls = (
                dict(pulls)
                if isinstance(pulls, Mapping) and all(str(k).isdigit() for k in pulls)
                else {"17": pulls}
            )
            self.pull_calls: dict[str, int] = {}

        def get_json(self, endpoint: str) -> Any:
            if "/compare/" in endpoint:
                parent = self.outer.anchor
                commit_objs = []
                for sha in self.commits:
                    commit_objs.append({"sha": sha, "parents": [{"sha": parent}]})
                    parent = sha
                return {
                    "status": "ahead",
                    "ahead_by": len(commit_objs),
                    "behind_by": 0,
                    "total_commits": len(commit_objs),
                    "commits": commit_objs,
                }
            prefix = f"repos/{self.outer.repo}/pulls/"
            if endpoint.startswith(prefix):
                num = endpoint[len(prefix) :]
                if num not in self.pulls:
                    raise AssertionError(endpoint)
                self.pull_calls[num] = self.pull_calls.get(num, 0) + 1
                pull = self.pulls[num]
                if isinstance(pull, Exception):
                    raise pull
                if pull is None:
                    raise ForgeNotFoundError("missing PR")
                return pull
            raise AssertionError(endpoint)

        def paginate_list(self, endpoint: str, *, max_pages: int) -> list[Any]:
            del max_pages
            for sha in self.commits:
                if endpoint.endswith(f"commits/{sha}/pulls?per_page=100"):
                    return list(self.commit_pulls.get(sha, []))
            raise AssertionError(endpoint)

    def _pr(self, **changes: Any) -> dict[str, Any]:
        result: dict[str, Any] = {
            "state": "closed",
            "merged_at": "2026-12-23T00:00:00Z",
            "merge_commit_sha": self.commit,
            "base": {"ref": self.baseline, "repo": {"full_name": self.repo}},
            "head": {"ref": "loopwork/stage", "repo": {"full_name": self.repo}},
        }
        result.update(changes)
        return result

    def test_te1_known_merged_pr_fallback_empty_open_pr_and_multi_commit_cache(self) -> None:
        # 1) commits/{sha}/pulls returns []
        client_empty = self.Client(self, self._pr())
        result = inspect_github_baseline_integrity(
            client_empty, self.repo, self.baseline, anchor_sha=self.anchor, known_merged_prs=(f"{self.repo}#17",)
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["pr_commits_verified"], [self.commit])
        self.assertEqual(result["missing_expected_commits"], [])
        self.assertEqual(result["unlinked_commits"], [])
        self.assertEqual(client_empty.pull_calls, {"17": 1})

        # 2) commits/{sha}/pulls returns only state="open" (unmerged) PR
        open_pr = self._pr(state="open", merged_at=None)
        client_open = self.Client(self, self._pr(), commit_pulls={self.commit: [open_pr]})
        result_open = inspect_github_baseline_integrity(
            client_open, self.repo, self.baseline, anchor_sha=self.anchor, known_merged_prs=(f"{self.repo}#17",)
        )
        self.assertEqual(result_open["status"], "ok")
        self.assertEqual(result_open["pr_commits_verified"], [self.commit])
        self.assertEqual(result_open["unlinked_commits"], [])
        self.assertEqual(client_open.pull_calls, {"17": 1})

        # 3) Multi-commit hits share known_pr_cache -> each PR number fetched strictly once
        client_multi_ok = self.Client(
            self,
            {"17": self._pr(merge_commit_sha=self.commit), "18": self._pr(merge_commit_sha=self.commit2)},
            commits=[self.commit, self.commit2],
            commit_pulls={self.commit: [open_pr], self.commit2: []},
        )
        result_multi_ok = inspect_github_baseline_integrity(
            client_multi_ok,
            self.repo,
            self.baseline,
            anchor_sha=self.anchor,
            known_merged_prs=(f"{self.repo}#17", f"{self.repo}#18", f"{self.repo}#17"),
        )
        self.assertEqual(result_multi_ok["status"], "ok")
        self.assertEqual(result_multi_ok["pr_commits_verified"], [self.commit, self.commit2])
        self.assertEqual(client_multi_ok.pull_calls, {"17": 1, "18": 1})

        client_multi_single_pr = self.Client(
            self,
            {"17": self._pr(merge_commit_sha=self.commit)},
            commits=[self.commit, self.commit2],
        )
        result_multi_single = inspect_github_baseline_integrity(
            client_multi_single_pr,
            self.repo,
            self.baseline,
            anchor_sha=self.anchor,
            known_merged_prs=(f"{self.repo}#17",),
        )
        self.assertEqual(result_multi_single["status"], "mismatch")
        self.assertEqual(result_multi_single["pr_commits_verified"], [self.commit])
        self.assertEqual([u["sha"] for u in result_multi_single["unlinked_commits"]], [self.commit2])
        self.assertEqual(client_multi_single_pr.pull_calls, {"17": 1})

        # 4) Regular multi-commit merge PR via commits/{sha}/pulls where merge_commit_sha != sub-commit sha
        merge_pr_diff_sha = self._pr(merge_commit_sha="f" * 40)
        client_direct = self.Client(self, {}, commit_pulls={self.commit: [merge_pr_diff_sha]})
        result_direct = inspect_github_baseline_integrity(
            client_direct, self.repo, self.baseline, anchor_sha=self.anchor, known_merged_prs=(f"{self.repo}#17",)
        )
        self.assertEqual(result_direct["status"], "ok")
        self.assertEqual(result_direct["pr_commits_verified"], [self.commit])
        self.assertEqual(client_direct.pull_calls, {})

    def test_te1_known_pr_collection_filters_repo_and_ignores_record_id(self) -> None:
        issue = {
            "repo": self.repo,
            "merged_prs": {
                "3.1#1": {"repo": self.repo, "pr": "#17"},
                "3.2#1": {"repo": self.repo, "pr": "org/fork#18"},
                "3.5#1": {"repo": self.repo, "pr": "###"},
                "3.6#1": {"pr_id": f"{self.other_repo}#22"},
            },
            "prs": {
                "3.3#1": {"repo": self.repo, "state": "merged", "pr_id": "##19", "id": "record-should-not-be-used"},
                "3.4#1": {"repo": self.repo, "state": "merged", "pr": "", "number": 20},
                "3.7#1": {"repo": self.repo, "state": "merged", "id": "999"},
                "3.8#1": {"repo": self.repo, "state": "merged", "pr_id": "!21"},
            },
        }
        collected = collect_known_merged_prs_by_repo(issue)
        self.assertEqual(
            collected,
            {
                self.repo: [f"{self.repo}#17", f"{self.repo}#19", f"{self.repo}#20", f"{self.repo}#!21"],
                self.other_repo: [f"{self.other_repo}#22"],
            },
        )
        # "!21" must NOT be stripped or treated as GitHub PR #21
        client = self.Client(self, {})
        res = inspect_github_baseline_integrity(
            client, self.repo, self.baseline, anchor_sha=self.anchor, known_merged_prs=(f"{self.repo}#!21",)
        )
        self.assertEqual(res["status"], "mismatch")
        self.assertEqual(client.pull_calls, {})

    def test_te1_evaluate_issue_baseline_integrity_github_forge_e2e_and_cross_repo_filter(self) -> None:
        anchor_other = "1" * 40
        commit_other = "2" * 40
        enc_baseline = quote(self.baseline, safe="")
        calls: list[str] = []

        def runner(cmd: Sequence[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
            ep = cmd[-1]
            calls.append(ep)
            if ep == f"repos/{self.repo}/compare/{self.anchor}...{enc_baseline}":
                return _completed(cmd, stdout=_http_bytes("HTTP/2.0 200 OK", {}, {
                    "status": "ahead", "ahead_by": 1, "behind_by": 0, "total_commits": 1,
                    "commits": [{"sha": self.commit, "parents": [{"sha": self.anchor}]}],
                }))
            if ep == f"repos/{self.repo}/commits/{self.commit}/pulls?per_page=100":
                return _completed(cmd, stdout=_http_bytes("HTTP/2.0 200 OK", {}, [
                    self._pr(state="open", merged_at=None),
                ]))
            if ep == f"repos/{self.repo}/pulls/17":
                return _completed(cmd, stdout=_http_bytes("HTTP/2.0 200 OK", {}, self._pr()))
            if ep == f"repos/{self.other_repo}/compare/{anchor_other}...{enc_baseline}":
                return _completed(cmd, stdout=_http_bytes("HTTP/2.0 200 OK", {}, {
                    "status": "ahead", "ahead_by": 1, "behind_by": 0, "total_commits": 1,
                    "commits": [{"sha": commit_other, "parents": [{"sha": anchor_other}]}],
                }))
            if ep == f"repos/{self.other_repo}/commits/{commit_other}/pulls?per_page=100":
                return _completed(cmd, stdout=_http_bytes("HTTP/2.0 200 OK", {}, []))
            if ep == f"repos/{self.other_repo}/pulls/88":
                return _completed(cmd, stdout=_http_bytes("HTTP/2.0 200 OK", {}, {
                    "state": "closed",
                    "merged_at": "2026-12-23T00:00:00Z",
                    "merge_commit_sha": commit_other,
                    "base": {"ref": self.baseline, "repo": {"full_name": self.other_repo}},
                    "head": {"ref": "loopwork/stage-other", "repo": {"full_name": self.other_repo}},
                }))
            raise AssertionError(f"unexpected endpoint: {ep}")

        intake_body = (
            "需求\n\n"
            '<!-- loop:record {"v":1,"kind":"intake","key":"intake","by":"搭档","stage":"",'
            f'"refs":[],"source":"用户","repos":["{self.repo}","{self.other_repo}"],"at":"2026-12-23T00:00:00Z"}} -->'
        )
        issue = {
            "repo": self.repo,
            "number": 323,
            "ref": f"{self.repo}#323",
            "title": "Known PR E2E",
            "body": "",
            "state": "open",
            "labels": ["loop"],
            "assignees": ["owner"],
            "baseline_branch": self.baseline,
            "baseline_anchors": {self.repo: self.anchor, self.other_repo: anchor_other},
            "comments": [{"id": 1, "author": "owner", "body": intake_body, "created_at": "2026-12-23T00:00:00Z"}],
            "merged_prs": {
                "3.1#1": {"repo": self.repo, "pr": f"{self.repo}#17", "head": self.commit, "landed_sha": self.commit},
                "3.2#1": {"repo": self.other_repo, "pr": f"{self.other_repo}#88", "head": commit_other, "landed_sha": commit_other},
                "3.3#1": {"repo": self.repo, "pr": "org/fork#18"},
            },
            "prs": {
                "3.4#1": {"repo": self.repo, "state": "merged", "id": "999"},
                "3.5#1": {"repo": self.repo, "state": "merged", "pr_id": "!21"},
            },
        }
        gh = GitHubForge(owner="owner", pinned_token="tok", runner=runner, retry_sleep=lambda _: None)
        with tempfile.TemporaryDirectory() as tmp:
            status, mismatches = evaluate_issue_baseline_integrity(
                issue, fold_issue(issue, "owner"), forge=gh, fallback_dir=Path(tmp)
            )
        self.assertEqual((status, mismatches), ("pass", []))
        self.assertEqual(calls.count(f"repos/{self.repo}/pulls/17"), 1)
        self.assertEqual(calls.count(f"repos/{self.other_repo}/pulls/88"), 1)

    def test_te2_known_pr_strict_rejections_and_te3_fail_closed(self) -> None:
        cases = (
            ("fork_pr", self._pr(head={"ref": "loopwork/stage", "repo": {"full_name": "fork/app"}})),
            ("unmerged_pr", self._pr(state="open", merged_at=None)),
            ("wrong_base_branch", self._pr(base={"ref": "main", "repo": {"full_name": self.repo}})),
            ("wrong_merge_sha", self._pr(merge_commit_sha="c" * 40)),
            ("short_merge_sha", self._pr(merge_commit_sha=self.commit[:12])),
            ("empty_merge_sha", self._pr(merge_commit_sha="")),
            ("non_hex_merge_sha", self._pr(merge_commit_sha="g" * 40)),
            ("none_merge_sha", self._pr(merge_commit_sha=None)),
            ("not_found_404", None),
        )
        for label, pull in cases:
            with self.subTest(case=label):
                result = inspect_github_baseline_integrity(
                    self.Client(self, pull), self.repo, self.baseline, anchor_sha=self.anchor, known_merged_prs=(f"{self.repo}#17",)
                )
                self.assertEqual(result["status"], "mismatch")
                self.assertEqual(result["unlinked_commits"][0]["sha"], self.commit)

        for label, exc in (
            ("network_error", ForgeNetworkError("connection reset")),
            ("http_502", ForgeNetworkError("github HTTP 502 Server Error")),
            ("rate_limit", ForgeRateLimitError("github HTTP 429 Rate Limited", sent=False)),
        ):
            with self.subTest(fault=label):
                result = inspect_github_baseline_integrity(
                    self.Client(self, exc), self.repo, self.baseline, anchor_sha=self.anchor, known_merged_prs=(f"{self.repo}#17",)
                )
                self.assertEqual(result["status"], "unavailable")
                self.assertTrue(result["error"])

    def test_te4_readonly_graphql_retries_and_non_graphql_post_does_not(self) -> None:
        # 1) Readonly POST graphql retries transient EOF and 502 -> recovers 200 OK
        for failure in ("EOF", "502"):
            with self.subTest(recovery=failure):
                calls = 0

                def runner(cmd: Sequence[str], *, _failure: str = failure, **_: Any) -> subprocess.CompletedProcess[bytes]:
                    nonlocal calls
                    calls += 1
                    if calls < 3:
                        if _failure == "EOF":
                            return _completed(cmd, stderr=b'Post "https://api.github.com/graphql": EOF', returncode=1)
                        return _completed(cmd, stdout=_http_bytes("HTTP/2.0 502 Bad Gateway", {}, "err"), returncode=1)
                    return _completed(cmd, stdout=_http_bytes("HTTP/2.0 200 OK", {"Content-Type": "application/json"}, {"data": {}}))

                client = CliHttpClient("github", "github.com", pinned_token="tok", runner=runner, retry_sleep=lambda _: None)
                resp = client.request("POST", "graphql", readonly_request=True, json_body={"query": "{}"})
                self.assertEqual(resp.status, 200)
                self.assertEqual(calls, 3)

        # 2) Readonly POST graphql exhausts retries -> returns error after 3 attempts
        for failure in ("EOF", "502"):
            with self.subTest(exhausted=failure):
                exhausted_calls = 0

                def exhausted_runner(cmd: Sequence[str], *, _failure: str = failure, **_: Any) -> subprocess.CompletedProcess[bytes]:
                    nonlocal exhausted_calls
                    exhausted_calls += 1
                    if _failure == "EOF":
                        return _completed(cmd, stderr=b'Post "https://api.github.com/graphql": EOF', returncode=1)
                    return _completed(cmd, stdout=_http_bytes("HTTP/2.0 502 Bad Gateway", {}, "err"), returncode=1)

                exhausted = CliHttpClient("github", "github.com", pinned_token="tok", runner=exhausted_runner, retry_sleep=lambda _: None)
                exhausted_resp = exhausted.request("POST", "graphql", readonly_request=True, json_body={"query": "{}"})
                self.assertEqual(exhausted_calls, 3)
                self.assertIsInstance(classify_http_error("github", exhausted_resp), ForgeNetworkError)

        # 3) Write POST (readonly_request=False) and non-graphql POST (even with readonly_request=True) NEVER retry
        no_retry_cases = (
            ("write_post_graphql_eof", "graphql", False, "EOF"),
            ("write_post_issues_eof", "repos/o/r/issues", False, "EOF"),
            ("non_graphql_readonly_eof", "repos/o/r/issues", True, "EOF"),
            ("non_graphql_readonly_502", "repos/o/r/issues", True, "502"),
        )
        for label, endpoint, readonly_flag, failure in no_retry_cases:
            with self.subTest(no_retry=label):
                write_calls = 0

                def write_runner(cmd: Sequence[str], *, _failure: str = failure, **_: Any) -> subprocess.CompletedProcess[bytes]:
                    nonlocal write_calls
                    write_calls += 1
                    if _failure == "EOF":
                        return _completed(cmd, stderr=b'Post "https://api.github.com/": EOF', returncode=1)
                    return _completed(cmd, stdout=_http_bytes("HTTP/2.0 502 Bad Gateway", {}, "err"), returncode=1)

                write_client = CliHttpClient("github", "github.com", pinned_token="tok", runner=write_runner, retry_sleep=lambda _: None)
                resp = write_client.request("POST", endpoint, readonly_request=readonly_flag, json_body={"title": "x"})
                self.assertEqual(write_calls, 1)
                self.assertIsInstance(classify_http_error("github", resp), ForgeNetworkError)


if __name__ == "__main__":
    unittest.main()
