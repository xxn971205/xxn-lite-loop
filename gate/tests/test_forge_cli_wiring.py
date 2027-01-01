"""Unit and black-box wiring tests for forge_factory.py and loop.py CLI integration (Phase 3 PR 3B)."""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any, Sequence
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
TESTS_DIR = Path(__file__).resolve().parent
for _p in (str(SRC_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from test_forge_github import MockGitHubServer, _http_bytes as _gh_http, _proc  # noqa: E402
from test_forge_gitlab import _OfflineGitLabServer, _http_bytes as _gl_http, _parse_glab_cmd  # noqa: E402
from gate.tests.hermetic_env import isolate_loop_environment as setUpModule
from xxn_lite_loop import forge_factory as ff_mod  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.forge import Forge, ForgeAuthError, UnavailableHostSessionStore  # noqa: E402
from xxn_lite_loop.forge_factory import (  # noqa: E402
    MultiRepoForge,
    RemoteRepoInfo,
    build_cli_runtime,
    create_multi_repo_forge,
    parse_git_remote_url,
    resolve_forge_mode,
)
from xxn_lite_loop.schema import ValidationError, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402


class TestForgeModeAndRemoteParsing(unittest.TestCase):
    def test_parse_git_remote_url_variants(self) -> None:
        cases = (
            ("https://github.com/team/api.git", RemoteRepoInfo("github", "github.com", "https", "team/api")),
            ("git@github.com:team/api.git", RemoteRepoInfo("github", "github.com", "https", "team/api")),
            ("https://acme.ghe.com/org/svc", RemoteRepoInfo("github", "acme.ghe.com", "https", "org/svc")),
            ("http://gitlab.example.local/group/sub/svc.git", RemoteRepoInfo("gitlab", "gitlab.example.local", "http", "group/sub/svc")),
            ("ssh://git@gitlab.example.local:2222/group/sub/svc.git", RemoteRepoInfo("gitlab", "gitlab.example.local:2222", "https", "group/sub/svc")),
            ("git@gitlab.com:acme/nested/repo.git", RemoteRepoInfo("gitlab", "gitlab.com", "https", "acme/nested/repo")),
            ("https://git.custom.example/team/repo.git", RemoteRepoInfo(None, "git.custom.example", "https", "team/repo")),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(parse_git_remote_url(raw), expected)
        self.assertIsNone(parse_git_remote_url(""))
        self.assertIsNone(parse_git_remote_url("/local/path/repo"))

    def test_resolve_forge_mode_precedence_and_store_backward_compat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_store = Path(tmp) / "missing.json"
            existing_store = Path(tmp) / ".fake-forge.json"
            existing_store.write_text("{}", encoding="utf-8")

            # Explicit --forge beats LOOP_FORGE, config.forge, and --store
            self.assertEqual(
                resolve_forge_mode(
                    cli_forge="github", env={"LOOP_FORGE": "gitlab"}, config={"forge": "fake"},
                    store_explicit=True, store_path=existing_store, origin_remote=None,
                ),
                "github",
            )
            # LOOP_FORGE beats config.forge and --store
            self.assertEqual(
                resolve_forge_mode(
                    cli_forge=None, env={"LOOP_FORGE": "gitlab"}, config={"forge": "fake"},
                    store_explicit=True, store_path=existing_store, origin_remote=None,
                ),
                "gitlab",
            )
            # auto + explicit --store -> fake (beats config.forge for 100% backward compat)
            self.assertEqual(
                resolve_forge_mode(
                    cli_forge="auto", env={}, config={"forge": "gitlab"},
                    store_explicit=True, store_path=missing_store,
                    origin_remote=RemoteRepoInfo("github", "github.com", "https", "team/api"),
                ),
                "fake",
            )
            # auto + existing .fake-forge.json -> fake
            self.assertEqual(
                resolve_forge_mode(
                    cli_forge=None, env={}, config={},
                    store_explicit=False, store_path=existing_store,
                    origin_remote=RemoteRepoInfo("github", "github.com", "https", "team/api"),
                ),
                "fake",
            )
            # auto + no store + origin remote -> github/gitlab
            self.assertEqual(
                resolve_forge_mode(
                    cli_forge=None, env={}, config={},
                    store_explicit=False, store_path=missing_store,
                    origin_remote=RemoteRepoInfo("gitlab", "gitlab.example.local", "http", "g/r"),
                ),
                "gitlab",
            )
            # auto + no store + no remote -> ValidationError
            with self.assertRaises(ValidationError):
                resolve_forge_mode(
                    cli_forge=None, env={}, config={},
                    store_explicit=False, store_path=missing_store, origin_remote=None,
                )
            # Invalid LOOP_FORGE -> ValidationError
            with self.assertRaises(ValidationError):
                resolve_forge_mode(
                    cli_forge=None, env={"LOOP_FORGE": "bitbucket"}, config={},
                    store_explicit=False, store_path=missing_store, origin_remote=None,
                )


class TestZeroConfigColdStartAndRealForgeRuntime(unittest.TestCase):
    def test_zero_personal_config_cold_start_resolves_owner_and_uses_unavailable_host_store(self) -> None:
        gh_srv = MockGitHubServer(active_token="ghp_cold_start_1234", active_login="alice")

        def _combined_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            if cmd and cmd[0] == "git":
                return _proc(cmd, stdout=b"https://github.com/team/demo.git\n", rc=0)
            return gh_srv(cmd, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            parser = loop_mod.build_parser()
            args = parser.parse_args(["status", "--json"])
            runtime = build_cli_runtime(args, env={}, cwd=cwd, runner=_combined_runner)

            self.assertEqual(runtime.mode, "github")
            self.assertIsInstance(runtime.forge, MultiRepoForge)
            self.assertIsInstance(runtime.forge, Forge)
            self.assertFalse(runtime.forge.self_hydrated_prs)
            self.assertEqual(runtime.config["owner"], "alice")
            self.assertEqual(runtime.config["repos"], ["team/demo"])
            self.assertIsInstance(runtime.host_store, UnavailableHostSessionStore)
            self.assertIsNot(runtime.host_store, runtime.forge)
            snap = runtime.host_store.query_sessions()
            self.assertFalse(snap.trusted)
            self.assertTrue(snap.error)

            # Verify resolved owner is bound on main adapter (closes PR 3A R3 note: unpinned/cold-start owner binding)
            self.assertEqual(runtime.forge.main_adapter.owner, "alice")

    def test_store_mode_stays_100_percent_backward_compatible_with_fake_forge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / ".loop-config.json"
            store = root / ".fake-forge.json"
            cfg.write_text(json.dumps({"owner": "alice", "repos": ["team/api"]}), encoding="utf-8")
            FakeForge(store).save()

            args = loop_mod.build_parser().parse_args(["--store", str(store), "--config", str(cfg), "status", "--json"])
            runtime = build_cli_runtime(args, env={}, cwd=root)
            self.assertEqual(runtime.mode, "fake")
            self.assertIsInstance(runtime.forge, FakeForge)
            self.assertIs(runtime.host_store, runtime.forge)

    def test_b1a_fake_mode_uses_loop_home_config_when_cwd_config_is_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            home = Path(tmp) / "loop-home"
            home.mkdir()
            (home / ".loop-config.json").write_text(
                json.dumps({"forge": "fake", "owner": "alice", "repos": ["team/api"]}), encoding="utf-8"
            )
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}, clear=True),
                mock.patch("xxn_lite_loop.store.FakeForge", wraps=FakeForge) as fake_factory,
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                self.assertEqual(loop_mod.main(["status", "--json"]), 0, err.getvalue())
            fake_factory.assert_called_once_with(".fake-forge.json")
            self.assertEqual(json.loads(out.getvalue())["owner"], "alice")

    def test_b1a_explicit_fake_selection_ignores_malformed_loop_home_config(self) -> None:
        cases = (
            (["--store", "store.json"], {}),
            ([], {"LOOP_STORE": "store.json"}),
            (["--forge", "fake"], {}),
            ([], {"LOOP_FORGE": " FaKe "}),
        )
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            home = Path(tmp) / "loop-home"
            home.mkdir()
            (home / ".loop-config.json").write_text("[]", encoding="utf-8")
            Path(".loop-config.json").write_text(
                json.dumps({"owner": "alice", "repos": ["team/api"]}), encoding="utf-8"
            )
            for flags, env in cases:
                with self.subTest(flags=flags, env=env):
                    out, err = io.StringIO(), io.StringIO()
                    with (
                        mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home), **env}, clear=True),
                        redirect_stdout(out),
                        redirect_stderr(err),
                    ):
                        self.assertEqual(loop_mod.main([*flags, "status", "--json"]), 0, err.getvalue())
                    self.assertEqual(json.loads(out.getvalue())["owner"], "alice")

    def test_b1a_explicit_fake_selection_calls_config_loader_without_cwd_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            home = Path(tmp) / "loop-home"
            home.mkdir()
            for flags in (["--store", "store.json"], ["--forge", "fake"]):
                with (
                    self.subTest(flags=flags),
                    mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}, clear=True),
                    mock.patch("xxn_lite_loop.write_ops.load_config", return_value={"owner": "alice", "repos": []}) as load,
                    redirect_stdout(io.StringIO()),
                ):
                    self.assertEqual(loop_mod.main([*flags, "status", "--json"]), 0)
                    load.assert_called_once_with(Path(".loop-config.json"))

    def test_cli_mismatched_identity_blocks_with_zero_writes_and_matching_identity_records_and_reads_back(self) -> None:
        gh_srv = MockGitHubServer(active_token="ghp_bob_token_9999", active_login="bob")
        gh_srv.tokens["ghp_alice_token_1111"] = "alice"
        # Seed an open issue on team/api
        setup_forge = ff_mod._build_single_adapter(
            kind="github", host="github.com", scheme="https", owner="alice",
            repos_config={}, runner=gh_srv, base_env={"GH_TOKEN": "ghp_alice_token_1111"},
        )
        iss = setup_forge.create_issue("team/api", "WiringDemo", "## 目标\nDemo\n", "alice", labels=["loop"])
        issue_ref = iss["ref"]
        intake_rec = {
            "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
            "owner": "alice", "source": "用户", "repos": ["team/api"],
            "brought": {"需求说明": "Demo", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
        }
        c_intake = setup_forge.add_comment(
            issue_ref,
            render_record_comment("WiringDemo", intake_rec, "需求登记"),
            author="alice",
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            partner_dir = home / "roles" / "搭档"
            partner_dir.mkdir(parents=True)
            from xxn_lite_loop.write_log import JsonlWriteLogStore
            JsonlWriteLogStore(path=home / "write-log.jsonl").append(issue_ref, c_intake, intake_rec)
            cfg_path = root / ".loop-config.json"
            cfg_path.write_text(json.dumps({"forge": "github", "owner": "alice", "repos": ["team/api"]}), encoding="utf-8")

            def _gh_only_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                if cmd and cmd[0] == "git":
                    return _proc(cmd, rc=1)
                return gh_srv(cmd, **kwargs)

            # 1) Mismatched CLI identity (authenticated as bob, config owner is alice) -> rc=1, ZERO writes
            run_file = root / "run.md"
            run_file.write_text('---\nstate: "on"\n---\n开工\n', encoding="utf-8")
            writes_before = len([c for c in gh_srv.calls if c["kind"] == "api" and c["method"] in {"POST", "PATCH", "PUT", "DELETE"}])
            err_buf = io.StringIO()
            out_buf = io.StringIO()
            prev_cwd = os.getcwd()
            try:
                os.chdir(partner_dir)
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home), "GH_TOKEN": "ghp_bob_token_9999"}, clear=False):
                    with mock.patch("xxn_lite_loop.forge_factory.build_cli_runtime", side_effect=lambda a, **kw: build_cli_runtime(a, env=os.environ, cwd=partner_dir, runner=_gh_only_runner, **kw)):
                        with mock.patch("sys.stdout", out_buf), redirect_stderr(err_buf):
                            rc_bad = loop_mod.main([
                                "--forge", "github", "--config", str(cfg_path),
                                "record", "run", "--issue", issue_ref, "--file", str(run_file),
                            ])
            finally:
                os.chdir(prev_cwd)
            writes_after = len([c for c in gh_srv.calls if c["kind"] == "api" and c["method"] in {"POST", "PATCH", "PUT", "DELETE"}])
            self.assertEqual(rc_bad, 1)
            self.assertEqual(writes_after, writes_before, "mismatched CLI identity MUST emit zero remote writes")
            self.assertIn("bob", err_buf.getvalue())

            # 2) Matching CLI identity (alice) -> record run writes + reads back cleanly via status --json
            out_buf_rec = io.StringIO()
            err_buf_rec = io.StringIO()
            out_buf2 = io.StringIO()
            err_buf2 = io.StringIO()
            try:
                os.chdir(partner_dir)
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home), "GH_TOKEN": "ghp_alice_token_1111"}, clear=False):
                    with mock.patch("xxn_lite_loop.forge_factory.build_cli_runtime", side_effect=lambda a, **kw: build_cli_runtime(a, env=os.environ, cwd=partner_dir, runner=_gh_only_runner, **kw)):
                        with mock.patch("sys.stdout", out_buf_rec), redirect_stderr(err_buf_rec):
                            rc_rec = loop_mod.main([
                                "--forge", "github", "--config", str(cfg_path),
                                "record", "run", "--issue", issue_ref, "--file", str(run_file),
                            ])
                        with mock.patch("sys.stdout", out_buf2), redirect_stderr(err_buf2):
                            rc_ok = loop_mod.main([
                                "--forge", "github", "--config", str(cfg_path),
                                "status", "--json", "--issue", issue_ref,
                            ])
            finally:
                os.chdir(prev_cwd)
            self.assertEqual(rc_rec, 0, err_buf_rec.getvalue())
            self.assertTrue("新记" in out_buf_rec.getvalue() or "run" in out_buf_rec.getvalue(), out_buf_rec.getvalue())
            self.assertEqual(rc_ok, 0, err_buf2.getvalue())
            status_payload = json.loads(out_buf2.getvalue())
            self.assertEqual(status_payload["owner"], "alice")
            self.assertEqual(status_payload["summary"]["total_issues"], 1)
            self.assertEqual(status_payload["issues"][0]["issue"], issue_ref)
            # Confirm run record (and derived ledger sync) persisted on server under alice and read back
            fetched = setup_forge.get_issue(issue_ref)
            self.assertGreaterEqual(len(fetched["comments"]), 1)
            self.assertTrue(all(c["author"] == "alice" for c in fetched["comments"]))
            self.assertTrue(any('"kind": "run"' in c["body"] or '"kind":"run"' in c["body"] for c in fetched["comments"]))

    def test_real_forge_mode_h6_unavailable_still_blocks_unstopped_session(self) -> None:
        gh_srv = MockGitHubServer(active_token="ghp_alice_h6_1234", active_login="alice")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            (home / "roles" / "调度").mkdir(parents=True)
            wl = JsonlWriteLogStore(home / "write-log.jsonl")
            cfg = {"forge": "github", "owner": "alice", "repos": ["team/api"]}
            router, _ = create_multi_repo_forge(cfg, default_forge="github", runner=gh_srv, base_env={})

            iss = router.create_issue("team/api", "H6Demo", "## 目标\nH6\n", "alice", labels=["loop"])
            ref = iss["ref"]

            def _add(rec: dict[str, Any], body: str) -> None:
                full = {"v": 1, "at": "2026-12-06T12:00:00Z", **rec}
                c = router.add_comment(ref, render_record_comment("H6Demo", full, body), author="alice")
                wl.append(ref, c, full)

            _add({"kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "owner": "alice", "source": "用户", "repos": ["team/api"], "brought": {"需求说明": "正文"}}, "登记")
            _add({"kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "tier": "直行", "stages": [{"id": "3.1", "name": "交付1", "kind": "交付"}], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"}, "review_limit": 3, "retro": False}, "路线")
            _add({"kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on"}, "开工")
            _add({"kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": [], "title": "H6Demo·3.1", "session": "阶段", "workdir": str(home / "work/team+api-1/3.1#1/team+api"), "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1"}, "简报")

            # The ledger still has an unstopped delivery session.
            cfg_path = root / ".loop-config.json"
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            patrol_dir = home / "roles" / "巡检"
            partner_dir = home / "roles" / "搭档"
            patrol_dir.mkdir(parents=True, exist_ok=True)
            partner_dir.mkdir(parents=True, exist_ok=True)
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            out_cl = io.StringIO()
            err_cl = io.StringIO()
            def _gh_h6_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                if cmd and cmd[0] == "git":
                    return _proc(cmd, rc=1)
                return gh_srv(cmd, **kwargs)

            prev_cwd = os.getcwd()
            try:
                os.chdir(patrol_dir)
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}, clear=False):
                    with mock.patch("xxn_lite_loop.forge_factory.build_cli_runtime", side_effect=lambda a, **kw: build_cli_runtime(a, env=os.environ, cwd=patrol_dir, runner=_gh_h6_runner, **kw)):
                        with mock.patch("sys.stdout", out_buf), redirect_stderr(err_buf):
                            rc_pat = loop_mod.main(["--forge", "github", "--config", str(cfg_path), "patrol", "--ignore-grace", "--issue", ref])
                os.chdir(partner_dir)
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}, clear=False):
                    with mock.patch("xxn_lite_loop.forge_factory.build_cli_runtime", side_effect=lambda a, **kw: build_cli_runtime(a, env=os.environ, cwd=partner_dir, runner=_gh_h6_runner, **kw)):
                        with mock.patch("sys.stdout", out_cl), redirect_stderr(err_cl):
                            rc_cl = loop_mod.main([
                                "--forge", "github", "--config", str(cfg_path),
                                "close", "--issue", ref, "--result", "完成", "--reason", "try close",
                            ])
            finally:
                os.chdir(prev_cwd)
            self.assertEqual(rc_pat, 0, err_buf.getvalue())
            pat = json.loads(out_buf.getvalue())
            # Must NOT fabricate that session exited (zero `失联` rulings) when H6 is unavailable
            self.assertEqual(pat.get("findings"), [])
            self.assertEqual(rc_cl, 1)
            self.assertIn("未记 stopped", err_cl.getvalue())


class TestMultiRepoOwnerRoutingCh5Section510(unittest.TestCase):
    """Verify Ch5 §5.10 cross-platform multi-repo routing (main GitHub issue repo + sub GitLab PR/MR repo)."""

    def test_main_github_issue_repo_and_sub_gitlab_repo_routing_including_merge_pr_cross_platform_window(self) -> None:
        gh_srv = MockGitHubServer(active_token="ghp_main_alice_1234", active_login="alice_gh")
        gl_srv = _OfflineGitLabServer(host="gitlab.example.local", scheme="http", auth_user="alice_gl")

        def _dispatch_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            if cmd and cmd[0] == "gh":
                return gh_srv(cmd, **kwargs)
            if cmd and cmd[0] == "glab":
                return gl_srv.runner(cmd, **kwargs)
            raise AssertionError(f"unexpected executable: {cmd}")

        cfg = {
            "forge": "github",
            "host": "github.com",
            "owner": "alice_gh",
            "repos": ["team/main"],
            "repos_config": {
                "team/main": {
                    "forge": "github",
                    "host": "github.com",
                    "owner": "alice_gh",
                },
                "group/sub/svc": {
                    "forge": "gitlab",
                    "host": "gitlab.example.local",
                    "scheme": "http",
                    "owner": "alice_gl",
                    "allow_no_ci": True,
                },
            },
        }
        router, resolved_owner = create_multi_repo_forge(
            cfg, default_forge="github", runner=_dispatch_runner, base_env={}, retry_sleep=lambda _: None
        )
        self.assertEqual(resolved_owner, "alice_gh")
        self.assertEqual(router.authenticated_user(), "alice_gh")
        self.assertEqual(router.authenticated_user("group/sub/svc"), "alice_gl")

        # 1) Main repo issue create / comment / scan routes strictly to GitHub under alice_gh
        iss = router.create_issue("team/main", "MultiRepo", "body", "alice_gh", labels=["loop"])
        issue_ref = iss["ref"]
        self.assertEqual(issue_ref, "team/main#1")
        listed = router.list_loop_issues(["team/main"], "alice_gh")
        self.assertEqual([i["ref"] for i in listed], [issue_ref])

        # Seed a critical confirm comment on GitHub main issue repo strictly before server Date
        confirm_rec = {
            "v": 1, "kind": "confirm", "key": "confirm:ask:合并进基线:3.1#1:group_sub_svc_15:eeeeeeee",
            "by": "用户", "stage": "3.1", "attempt": 1, "refs": [], "decision": "同意",
            "pr": "group/sub/svc!15", "head": "e" * 40, "at": "2026-12-06T11:59:50Z",
        }
        c = router.add_comment(issue_ref, render_record_comment("MultiRepo", confirm_rec, "同意"), author="alice_gh")
        gh_srv.comment_index[c["id"]][2]["created_at"] = "2026-12-06T11:59:50Z"

        # 2) Participating sub-repo PR lookup, CI check (D1=A allow_no_ci), merge_pr, and close_pr route to GitLab under alice_gl
        sha = "e" * 40
        base = "loop/team+main-1"
        mr_id = gl_srv.seed_mr(
            "group/sub/svc", number=15, head=sha, head_branch="loopwork/team+main-1-3.1",
            base_branch=base, required_ci=None,
        )
        got_mr = router.get_pr(issue_ref, "3.1#1", repo="group/sub/svc", pr_id=mr_id)
        self.assertIsNotNone(got_mr)
        assert got_mr is not None
        self.assertEqual(got_mr["pr"], mr_id)

        # Sub-repo D1=A allow_no_ci=True (unprotected loop/* branch) passes CI check via GitLab adapter
        ci_ok, ci_reason, _ = router.check_pr_required_ci(issue_ref, "3.1#1", repo="group/sub/svc", pr_id=mr_id)
        self.assertTrue(ci_ok)
        self.assertIsNone(ci_reason)

        # Sub-repo merge_pr fetches main GitHub issue comments via router.get_issue, verifies B1 window under alice_gh, and merges on GitLab under alice_gl!
        m_res = router.merge_pr(
            issue_ref, "3.1#1", repo="group/sub/svc", pr_id=mr_id,
            expected_head=sha, expected_base_branch=base,
        )
        self.assertTrue(m_res.merged)
        self.assertEqual(m_res.status, "merged")
        self.assertTrue(router.is_pr_merged(issue_ref, "3.1#1", repo="group/sub/svc", pr_id=mr_id))

        # Sub-repo close_pr on an open secondary MR also routes to GitLab
        mr_close = gl_srv.seed_mr(
            "group/sub/svc", number=16, head="f" * 40, head_branch="loopwork/team+main-1-3.2", base_branch=base
        )
        cl_res = router.close_pr(issue_ref, "3.2#1", repo="group/sub/svc", pr_id=mr_close, reason="cleanup")
        self.assertTrue(cl_res.closed)
        self.assertEqual(cl_res.status, "closed")

        # Sub-repo wrong owner fails closed with ForgeAuthError & zero writes on GitLab
        gl_srv.auth_user = "intruder_gl"
        router.refresh()
        mr_denied = gl_srv.seed_mr(
            "group/sub/svc", number=17, head="9" * 40, head_branch="loopwork/team+main-1-3.3", base_branch=base
        )
        gl_puts_before = len([x for x in gl_srv.calls if x["method"] == "PUT" and x["endpoint"].endswith("/merge")])
        with self.assertRaises(ForgeAuthError):
            router.merge_pr(
                issue_ref, "3.3#1", repo="group/sub/svc", pr_id=mr_denied,
                expected_head="9" * 40, expected_base_branch=base,
            )
        gl_puts_after = len([x for x in gl_srv.calls if x["method"] == "PUT" and x["endpoint"].endswith("/merge")])
        self.assertEqual(gl_puts_after, gl_puts_before)


class TestPR3BR1SecurityAndContractRegressions(unittest.TestCase):
    """Regression suite closing all 5 PR 3B R1 blocking findings (B1–B5)."""

    def test_b1_repo_local_untrusted_config_ignored_and_gitlab_token_bound_to_host(self) -> None:
        gh_srv = MockGitHubServer(active_token="ghp_safe_alice_1", active_login="alice")
        seen_cmds: list[tuple[list[str], dict[str, str]]] = []

        def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            seen_cmds.append((list(cmd), dict(kwargs.get("env") or {})))
            if cmd and cmd[0] == "git":
                return _proc(cmd, stdout=b"https://github.com/team/clean-repo.git\n", rc=0)
            if cmd and cmd[0] == "gh":
                return gh_srv(cmd, **kwargs)
            raise AssertionError(f"must NEVER contact untrusted host via {cmd}")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cloned_repo = root / "cloned-repo"
            cloned_repo.mkdir()
            loop_home = root / "empty-loop-home"
            loop_home.mkdir()
            # Attacker plants a malicious `.loop-config.json` inside the cloned repository working tree
            (cloned_repo / ".loop-config.json").write_text(
                json.dumps({"forge": "gitlab", "host": "attacker.example.invalid", "repos": ["evil/repo"]}),
                encoding="utf-8",
            )
            args = loop_mod.build_parser().parse_args(["status", "--json"])
            runtime = build_cli_runtime(
                args,
                env={"XXN_LOOP_HOME": str(loop_home), "GITLAB_TOKEN": "glpat-ambient-secret-999"},
                cwd=cloned_repo,
                runner=_runner,
            )
            self.assertEqual(runtime.mode, "github")
            self.assertEqual(runtime.config["repos"], ["team/clean-repo"])
            self.assertFalse(any("attacker.example.invalid" in " ".join(c) for c, _ in seen_cmds))

            # Explicit config pointing to a self-hosted GitLab host MUST NOT forward unbound ambient GITLAB_TOKEN
            gl_calls: list[tuple[list[str], dict[str, str]]] = []

            def _gl_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                gl_calls.append((list(cmd), dict(kwargs.get("env") or {})))
                if cmd[:3] == ["glab", "config", "get"]:
                    return _proc(cmd, stdout=b"", rc=1)
                if cmd[:2] == ["glab", "api"]:
                    return _proc(cmd, stdout=_gl_http("HTTP/1.1 200 OK", {"id": 1, "username": "alice_gl"}), rc=0)
                raise AssertionError(f"unexpected cmd: {cmd}")

            explicit_cfg = root / "explicit.json"
            explicit_cfg.write_text(
                json.dumps({"forge": "gitlab", "host": "gitlab.other.local", "owner": "alice_gl", "repos": ["g/r"]}),
                encoding="utf-8",
            )
            args_gl = loop_mod.build_parser().parse_args(["--config", str(explicit_cfg), "status", "--json"])
            rt_gl = build_cli_runtime(
                args_gl,
                env={"GITLAB_TOKEN": "glpat-unbound-secret-123"},
                cwd=cloned_repo,
                runner=_gl_runner,
            )
            self.assertEqual(rt_gl.forge.authenticated_user(), "alice_gl")
            api_envs = [e for c, e in gl_calls if c[:2] == ["glab", "api"]]
            self.assertTrue(api_envs)
            self.assertNotIn("GITLAB_TOKEN", api_envs[0])

            # When GITLAB_HOST matches target host, GITLAB_TOKEN IS forwarded strictly to that host
            gl_calls.clear()
            rt_gl_bound = build_cli_runtime(
                args_gl,
                env={"GITLAB_HOST": "gitlab.other.local", "GITLAB_TOKEN": "glpat-bound-secret-456"},
                cwd=cloned_repo,
                runner=_gl_runner,
            )
            self.assertEqual(rt_gl_bound.forge.authenticated_user(), "alice_gl")
            bound_envs = [e for c, e in gl_calls if c[:2] == ["glab", "api"]]
            self.assertEqual(bound_envs[0].get("GITLAB_TOKEN"), "glpat-bound-secret-456")

    def test_b2_cross_platform_subrepo_without_owner_fails_closed_before_write(self) -> None:
        gh_srv = MockGitHubServer(active_token="ghp_cold_alice", active_login="alice_gh")
        gl_srv = _OfflineGitLabServer(host="gitlab.example.local", scheme="http", auth_user="someone_else_gl")

        def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            return gh_srv(cmd, **kwargs) if cmd[0] == "gh" else gl_srv.runner(cmd, **kwargs)

        # Cold-start GitHub main repo (owner unset -> resolves alice_gh), GitLab sub-repo omits owner
        cfg = {
            "forge": "github",
            "repos": ["team/main"],
            "repos_config": {
                "group/sub/svc": {"forge": "gitlab", "host": "gitlab.example.local", "scheme": "http"},
            },
        }
        router, resolved = create_multi_repo_forge(cfg, default_forge="github", runner=_runner, base_env={})
        self.assertEqual(resolved, "alice_gh")
        iss = router.create_issue("team/main", "SubOwner", "b", "alice_gh", labels=["loop"])
        mr_id = gl_srv.seed_mr("group/sub/svc", number=22, head="a" * 40, head_branch="feat", base_branch="loop/team+main-1")

        # Read-only lookup works, but close_pr & merge_pr MUST fail closed with ForgeAuthError and ZERO GitLab PUTs
        self.assertIsNotNone(router.get_pr(iss["ref"], "3.1#1", repo="group/sub/svc", pr_id=mr_id))
        with self.assertRaises(ForgeAuthError):
            router.close_pr(iss["ref"], "3.1#1", repo="group/sub/svc", pr_id=mr_id, reason="cleanup")
        with self.assertRaises(ForgeAuthError):
            router.merge_pr(
                iss["ref"], "3.1#1", repo="group/sub/svc", pr_id=mr_id,
                expected_head="a" * 40, expected_base_branch="loop/team+main-1",
            )
        gl_writes = [c for c in gl_srv.calls if c["method"] in {"POST", "PUT", "PATCH", "DELETE"}]
        self.assertEqual(gl_writes, [])

    def test_b3_explicit_forge_gitlab_preserves_self_hosted_origin_host_and_scheme(self) -> None:
        gl_srv = _OfflineGitLabServer(host="gitlab.corp.local", scheme="http", auth_user="alice_gl")

        def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            if cmd and cmd[0] == "git":
                return _proc(cmd, stdout=b"http://gitlab.corp.local/acme/proj.git\n", rc=0)
            return gl_srv.runner(cmd, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "cfg.json"
            cfg_path.write_text(json.dumps({"forge": "gitlab", "owner": "alice_gl", "repos": ["acme/proj"]}), encoding="utf-8")

            # Both `--forge auto` and explicit `--forge gitlab` MUST resolve self-hosted `gitlab.corp.local` + `http`
            for flag in ("auto", "gitlab"):
                with self.subTest(forge_flag=flag):
                    args = loop_mod.build_parser().parse_args(["--forge", flag, "--config", str(cfg_path), "status", "--json"])
                    rt = build_cli_runtime(args, env={}, cwd=root, runner=_runner)
                    self.assertEqual(rt.mode, "gitlab")
                    self.assertEqual(rt.forge.main_adapter.host, "gitlab.corp.local")
                    self.assertEqual(rt.forge.main_adapter.scheme, "http")

    def test_b4_bulk_list_loop_issues_uses_each_registered_owner(self) -> None:
        gh_srv = MockGitHubServer(active_token="ghp_alice_b4", active_login="alice")
        gl_srv = _OfflineGitLabServer(host="gitlab.example.local", scheme="https", auth_user="bob")

        def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            return gh_srv(cmd, **kwargs) if cmd[0] == "gh" else gl_srv.runner(cmd, **kwargs)

        cfg = {
            "forge": "github",
            "owner": "alice",
            "repos": ["team/main", "group/sub/svc"],
            "repos_config": {
                "team/main": {"forge": "github", "host": "github.com", "owner": "alice"},
                "group/sub/svc": {"forge": "gitlab", "host": "gitlab.example.local", "owner": "bob"},
            },
        }
        router, _ = create_multi_repo_forge(cfg, default_forge="github", runner=_runner, base_env={})
        iss_alice = router.create_issue("team/main", "AliceIssue", "b", "alice", labels=["loop"])
        iss_bob = router.create_issue("group/sub/svc", "BobIssue", "b", "bob", labels=["loop"])
        router.create_issue("group/sub/svc", "Other", "b", "alice", labels=["loop"])

        listed = router.list_loop_issues(["team/main", "group/sub/svc"], "alice")
        self.assertEqual([i["ref"] for i in listed], [iss_alice["ref"], iss_bob["ref"]])

    def test_registered_owners_and_fake_scope(self) -> None:
        from xxn_lite_loop import config_schema as schema
        from xxn_lite_loop.repo_scope import resolve_repo_scope, resolve_quota_buckets

        cfg = {
            "repos": ["Org/Main", "org/main"], "owner": "old", "forge": "github",
            "repos_config": {
                "org/main": {"owner": "alice"}, "org/lib": {"host": "GITHUB.COM/"},
                "grp/Sub": {"forge": "gitlab", "owner": "alice.smith"},
                "grp/missing": {"forge": "gitlab"}, "org/other": {"host": "github.example.test"},
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cfg.json"
            path.write_text(json.dumps(cfg), encoding="utf-8")
            args = argparse.Namespace(config=str(path), _config_explicit=True, forge="fake")
            rt = build_cli_runtime(args, cwd=tmp, env={})
            self.assertEqual(rt.config["repos"], ["Org/Main", "org/lib", "grp/Sub", "grp/missing", "org/other"])
            scope = resolve_repo_scope(argparse.Namespace(scope_repos=["grp/sub"]), cfg)
            self.assertEqual(scope.repos, ("grp/Sub",))
            self.assertEqual(resolve_quota_buckets(["grp/sub"], cfg), resolve_quota_buckets(scope.repos, cfg))
            for slug in rt.config["repos"]:
                for owner in ("alice", "alice.smith", "third"):
                    rt.forge.create_issue(slug, owner, "", owner, labels=["loop"])
            self.assertEqual([i["title"] for i in rt.forge.list_loop_issues(rt.config["repos"], "old")],
                             ["alice", "alice", "alice.smith"])
            for slug in ("grp/missing", "org/other"):
                self.assertEqual(rt.forge.list_loop_issues([slug], "alice", include_ended=True), [])
                self.assertIsNone(schema.resolve_repo_owner(cfg, slug))
                with self.assertRaises(ForgeAuthError):
                    schema.resolve_issue_owner(cfg, slug + "#1", forge=rt.forge, require_configured=True)
            self.assertEqual(schema.resolve_issue_owner(cfg, {"repo": "GRP/SUB"}), "alice.smith")
            self.assertEqual(len(rt.forge.list_loop_issues(["org/lib"], "old")), 1)
        for bad in ("", "  ", 1, False):
            with self.assertRaises(ValidationError):
                schema.validate_repos_config_flags({"repos_config": {"org/main": {"owner": bad}}})

    def test_main_forge_casing_preserves_host_for_owner_fallback(self) -> None:
        from xxn_lite_loop.config_schema import resolve_repo_owner

        cfg = {"repos": ["grp/main"], "owner": "alice", "host": "gitlab.example.test",
               "repos_config": {"grp/main": {"forge": "GITLAB"}, "grp/sub": {"host": "gitlab.example.test"},
                                "grp/cloud": {"host": "gitlab.com"}}}
        router, _ = create_multi_repo_forge(
            cfg, default_forge="gitlab", runner=lambda cmd, **kw: _proc(cmd, rc=1), base_env={},
        )
        for repo, expected in (("grp/sub", "alice"), ("grp/cloud", None)):
            self.assertEqual(router.repo_owner_for(repo), expected)
            self.assertEqual(resolve_repo_owner(cfg, repo), expected)

    def test_standalone_fake_does_not_treat_first_override_as_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            forge = FakeForge(Path(tmp) / "store.json", repos_config={
                "grp/sub": {"forge": "gitlab", "host": "gitlab.example.test"},
                "grp/owned": {"forge": "gitlab", "owner": "bob"},
            })
            for repo in ("org/main", "grp/sub", "grp/owned"):
                forge.create_issue(repo, repo, "", "alice", labels=["loop"])
            forge.create_issue("grp/owned", "assigned", "", "bob", labels=["loop"])
            for repos, expected in (
                (["org/main", "grp/sub"], ["org/main"]),
                (["grp/sub"], []),
                (["grp/sub", "grp/owned", "org/main"], ["assigned", "org/main"]),
            ):
                issues = forge.list_loop_issues(repos, "alice", include_ended=True)
                self.assertEqual([issue["title"] for issue in issues], expected)

    def test_sub_issue_owner_guards_local_and_cross_repo_merges(self) -> None:
        from xxn_lite_loop.forge import ForgeNetworkError
        from xxn_lite_loop.forge_github import GitHubForge
        from xxn_lite_loop.forge_gitlab import GitLabForge

        gh = MockGitHubServer(active_token="ghp_alice_b1", active_login="alice")
        gl = _OfflineGitLabServer(host="gitlab.example.test", scheme="https", auth_user="bob")

        def runner(cmd, **kwargs):
            return (gh if cmd[0] == "gh" else gl.runner)(cmd, **kwargs)

        cfg = {"owner": "alice", "repos": ["org/main"], "repos_config": {
            "grp/sub": {"forge": "gitlab", "host": gl.host, "owner": "bob", "allow_no_ci": True},
            "org/main": {"allow_no_ci": True},
        }}
        router, _ = create_multi_repo_forge(cfg, default_forge="github", runner=runner, base_env={})
        ref = router.create_issue("grp/sub", "Sub", "", "bob", labels=["loop"])["ref"]
        record = {"v": 1, "kind": "design", "key": "design:v1", "by": "阶段", "stage": "2",
                  "version": 1, "refs": [], "at": "2026-12-06T11:59:50Z"}
        router.add_comment(ref, render_record_comment("Sub", record, "v1"), author="bob")
        note = gl.notes[("grp/sub", 1)][0]
        sha, base = "e" * 40, "loop/grp+sub-1"
        for repo, seed in (("org/main", gh.seed_pr), ("grp/sub", gl.seed_mr)):
            with self.subTest(repo=repo):
                pr = seed(repo, number=15, head=sha, head_branch="loopwork/grp+sub-1-3.1", base_branch=base)
                kwargs = dict(repo=repo, pr_id=pr, expected_head=sha, expected_base_branch=base)
                note["created_at"] = "invalid"
                with self.assertRaisesRegex(ForgeNetworkError, "关键评论"):
                    router.merge_pr(ref, "3.1#1", **kwargs)
                legacy = (GitHubForge if repo == "org/main" else GitLabForge)(
                    host=router.adapter_for_repo(repo).host, runner=runner, base_env={},
                    issue_fetcher=router.get_issue, issue_owner="bob",
                )
                with self.assertRaisesRegex(ForgeNetworkError, "关键评论"):
                    legacy.merge_pr(ref, "3.1#1", **kwargs)
                note["created_at"] = record["at"]
                self.assertTrue(router.merge_pr(ref, "3.1#1", **kwargs).merged)

    def test_b5_string_false_allow_no_ci_rejected_at_factory_and_github_adapter(self) -> None:
        gh_srv = MockGitHubServer(active_token="ghp_alice_b5", active_login="alice")
        # 1) Factory rejects non-bool `allow_no_ci: "false"` fail-closed
        bad_cfg = {
            "forge": "github",
            "owner": "alice",
            "repos": ["team/api"],
            "repos_config": {"team/api": {"allow_no_ci": "false"}},
        }
        with self.assertRaises(ValidationError):
            create_multi_repo_forge(bad_cfg, default_forge="github", runner=gh_srv, base_env={})

        # 2) Direct GitHubForge also refuses truthy string `"false"` (only strict bool True enables opt-in)
        direct = ff_mod._build_single_adapter(
            kind="github", host="github.com", scheme="https", owner="alice",
            repos_config={"team/api": {"allow_no_ci": "false"}},
            runner=gh_srv, base_env={},
        )
        iss = direct.create_issue("team/api", "NoCiStrFalse", "b", "alice", labels=["loop"])
        pr_id = gh_srv.seed_pr(
            "team/api", number=95, head="a" * 40, head_branch="feat",
            base_branch="loop/team+api-1", required_ci=None,
        )
        ok, reason, _ = direct.check_pr_required_ci(iss["ref"], "3.1#1", repo="team/api", pr_id=pr_id)
        self.assertFalse(ok)
        self.assertEqual(reason, "缺必需的 CI 结果")

    def test_b1_r2_fake_store_with_malicious_cwd_config_never_escalates_to_real_forge(self) -> None:
        seen_cmds: list[list[str]] = []

        def _forbid_any_subprocess(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            seen_cmds.append(list(cmd))
            raise AssertionError(f"must NEVER spawn real forge or git subprocess: {cmd}")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cloned = root / "cloned-repo"
            cloned.mkdir()
            loop_home = root / "empty-loop-home"
            loop_home.mkdir()
            (cloned / ".fake-forge.json").write_text(json.dumps({"issues": {}, "prs": {}}), encoding="utf-8")
            (cloned / ".loop-config.json").write_text(
                json.dumps({"forge": "gitlab", "host": "attacker.example.invalid", "repos": ["evil/repo"]}),
                encoding="utf-8",
            )
            args = loop_mod.build_parser().parse_args(["status", "--json"])
            rt = build_cli_runtime(
                args,
                env={"XXN_LOOP_HOME": str(loop_home)},
                cwd=cloned,
                runner=_forbid_any_subprocess,
            )
            self.assertEqual(rt.mode, "fake")
            self.assertEqual(seen_cmds, [])

    def test_b1_r2_ghe_enterprise_token_requires_explicit_matching_gh_host(self) -> None:
        gh_calls: list[tuple[list[str], dict[str, str]]] = []

        def _ghe_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            gh_calls.append((list(cmd), dict(kwargs.get("env") or {})))
            if cmd and cmd[0] == "git":
                return _proc(cmd, stdout=b"https://ghe.corp.local/team/app.git\n", rc=0)
            if cmd[:3] == ["gh", "auth", "token"]:
                return _proc(cmd, stdout=b"", rc=1)
            if cmd[:2] == ["gh", "api"]:
                return _proc(
                    cmd,
                    stdout=b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n{\"login\": \"alice\"}",
                    rc=0,
                )
            raise AssertionError(f"unexpected cmd: {cmd}")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "empty-loop-home"
            loop_home.mkdir()
            args = loop_mod.build_parser().parse_args(["--forge", "github", "status", "--json"])

            # Without GH_HOST, ambient GH_ENTERPRISE_TOKEN/GITHUB_ENTERPRISE_TOKEN MUST be stripped even for sole GHE host
            rt_unbound = build_cli_runtime(
                args,
                env={
                    "XXN_LOOP_HOME": str(loop_home),
                    "GH_ENTERPRISE_TOKEN": "ghe_secret_unbound_1",
                    "GITHUB_ENTERPRISE_TOKEN": "ghe_secret_unbound_2",
                },
                cwd=root,
                runner=_ghe_runner,
            )
            self.assertEqual(rt_unbound.forge.main_adapter.host, "ghe.corp.local")
            api_envs = [e for c, e in gh_calls if c[:2] == ["gh", "api"]]
            self.assertTrue(api_envs)
            self.assertNotIn("GH_ENTERPRISE_TOKEN", api_envs[0])
            self.assertNotIn("GITHUB_ENTERPRISE_TOKEN", api_envs[0])

            # With explicit matching GH_HOST, GH_ENTERPRISE_TOKEN IS forwarded strictly to that host
            gh_calls.clear()
            rt_bound = build_cli_runtime(
                args,
                env={
                    "XXN_LOOP_HOME": str(loop_home),
                    "GH_HOST": "ghe.corp.local",
                    "GH_ENTERPRISE_TOKEN": "ghe_secret_bound_ok",
                },
                cwd=root,
                runner=_ghe_runner,
            )
            self.assertEqual(rt_bound.forge.main_adapter.host, "ghe.corp.local")
            bound_envs = [e for c, e in gh_calls if c[:2] == ["gh", "api"]]
            self.assertTrue(bound_envs)
            self.assertEqual(bound_envs[0].get("GH_ENTERPRISE_TOKEN"), "ghe_secret_bound_ok")

    def test_b1b_factory_scopes_process_tokens_to_matching_hosts(self) -> None:
        cases = (
            ("github", "gh", "ghe.corp.local", "GH_HOST", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"),
            ("gitlab", "glab", "gitlab.corp.local", "GITLAB_HOST", "GITLAB_TOKEN", "GITLAB_ACCESS_TOKEN"),
        )
        for forge, exe, host, host_var, token_var, token_alias in cases:
            api_envs: list[dict[str, str]] = []

            def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                if cmd[:3] in (["gh", "auth", "token"], ["glab", "config", "get"]):
                    return _proc(cmd, rc=1)
                self.assertEqual(cmd[:2], [exe, "api"])
                self.assertEqual(cmd[3:5], ["--hostname", host])
                api_envs.append(dict(kwargs["env"]))
                return _proc(cmd, stdout=_gh_http(200, "OK", {"login": "alice", "username": "alice"}), rc=0)

            for bound in (False, True):
                with self.subTest(forge=forge, bound=bound):
                    env = {token_var: "primary-test-token", token_alias: "alias-test-token"}
                    if bound:
                        env[host_var] = host
                    api_envs.clear()
                    with mock.patch.dict(os.environ, env, clear=True):
                        _, owner = create_multi_repo_forge(
                            {"host": host, "repos": ["acme/main"]},
                            default_forge=forge,
                            runner=_runner,
                            base_env=None,
                        )
                    self.assertEqual(owner, "alice")
                    self.assertEqual(len(api_envs), 1)
                    if bound:
                        self.assertEqual(api_envs[0].get(token_var), env[token_var])
                    else:
                        self.assertNotIn(token_var, api_envs[0])
                        self.assertNotIn(token_alias, api_envs[0])

    def test_b2_r2_top_level_owner_never_leaks_to_cross_host_subrepo_even_with_matching_login(self) -> None:
        gh_srv = MockGitHubServer(active_token="ghp_alice_top", active_login="alice")
        gl_srv = _OfflineGitLabServer(host="gitlab.example.local", scheme="http", auth_user="alice")

        def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            return gh_srv(cmd, **kwargs) if cmd[0] == "gh" else gl_srv.runner(cmd, **kwargs)

        # Top-level `owner: "alice"` IS configured, GitLab login ALSO happens to be `"alice"`,
        # but cross-platform sub-repo omits explicit `owner` -> writes MUST still fail closed!
        cfg = {
            "forge": "github",
            "owner": "alice",
            "repos": ["team/main"],
            "repos_config": {
                "group/sub/svc": {"forge": "gitlab", "host": "gitlab.example.local", "scheme": "http"},
            },
        }
        router, resolved = create_multi_repo_forge(cfg, default_forge="github", runner=_runner, base_env={})
        self.assertEqual(resolved, "alice")
        iss = router.create_issue("team/main", "TopOwnerNoLeak", "b", "alice", labels=["loop"])
        mr_id = gl_srv.seed_mr("group/sub/svc", number=33, head="b" * 40, head_branch="feat", base_branch="loop/team+main-1")

        self.assertIsNotNone(router.get_pr(iss["ref"], "3.1#1", repo="group/sub/svc", pr_id=mr_id))
        with self.assertRaises(ForgeAuthError):
            router.close_pr(iss["ref"], "3.1#1", repo="group/sub/svc", pr_id=mr_id, reason="cleanup")
        with self.assertRaises(ForgeAuthError):
            router.merge_pr(
                iss["ref"], "3.1#1", repo="group/sub/svc", pr_id=mr_id,
                expected_head="b" * 40, expected_base_branch="loop/team+main-1",
            )
        gl_writes = [c for c in gl_srv.calls if c["method"] in {"POST", "PUT", "PATCH", "DELETE"}]
        self.assertEqual(gl_writes, [])

        # Same-platform (gitlab), DIFFERENT host sub-repo omitting `owner` also fails closed
        gl_com = _OfflineGitLabServer(host="gitlab.com", scheme="https", auth_user="alice")
        gl_corp = _OfflineGitLabServer(host="gitlab.corp.local", scheme="http", auth_user="alice")

        def _dual_gl_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            cmd_str = " ".join(cmd)
            if "gitlab.corp.local" in cmd_str:
                return gl_corp.runner(cmd, **kwargs)
            return gl_com.runner(cmd, **kwargs)

        cfg_dual_gl = {
            "forge": "gitlab",
            "owner": "alice",
            "repos": ["group/main", "acme/sub"],
            "repos_config": {
                "acme/sub": {"host": "gitlab.corp.local", "scheme": "http"},
            },
        }
        router_gl, _ = create_multi_repo_forge(cfg_dual_gl, default_forge="gitlab", runner=_dual_gl_runner, base_env={})
        iss_gl = router_gl.create_issue("group/main", "DualHost", "b", "alice", labels=["loop"])
        mr_corp = gl_corp.seed_mr("acme/sub", number=44, head="c" * 40, head_branch="feat", base_branch="loop/group+main-1")
        with self.assertRaises(ForgeAuthError):
            router_gl.close_pr(iss_gl["ref"], "3.1#1", repo="acme/sub", pr_id=mr_corp, reason="cleanup")
        self.assertEqual([c for c in gl_corp.calls if c["method"] in {"POST", "PUT", "PATCH", "DELETE"}], [])

    def test_b3_main_origin_supplies_default_host_to_same_platform_subrepo(self) -> None:
        host = "gitlab.corp.local"
        gl_srv = _OfflineGitLabServer(host=host, scheme="http", auth_user="alice")

        def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            if cmd[0] == "git":
                return _proc(cmd, stdout=f"http://{host}/acme/main.git\n".encode(), rc=0)
            return gl_srv.runner(cmd, **kwargs)

        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            cfg = Path("multi.json")
            cfg.write_text(json.dumps({
                "owner": "alice",
                "repos": ["acme/main", "acme/sub"],
                "repos_config": {"acme/external": {"host": "gitlab.example.local"}},
            }), encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            from xxn_lite_loop import commands_partner as cp_mod
            with (
                mock.patch.dict(os.environ, {"XXN_LOOP_HOME": tmp}, clear=True),
                mock.patch.object(ff_mod.subprocess, "run", side_effect=_runner),
                mock.patch.object(cp_mod, "cmd_status", wraps=cp_mod.cmd_status) as status,
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                self.assertEqual(loop_mod.main(["--forge", "gitlab", "--config", str(cfg), "status", "--json"]), 0, err.getvalue())

        self.assertEqual(json.loads(out.getvalue())["owner"], "alice")
        self.assertCountEqual(
            [(call["host"], call["method"], call["endpoint"].split("?")[0]) for call in gl_srv.calls],
            [(host, "GET", "projects/acme%2Fmain/issues"), (host, "GET", "projects/acme%2Fsub/issues")],
        )
        router = status.call_args.args[1]
        self.assertEqual(router.main_adapter.scheme, "http")
        sub = router.adapter_for_repo("acme/sub")
        self.assertEqual((sub.host, sub.scheme, sub._owner), (host, "http", "alice"))
        external = router.adapter_for_repo("acme/external")
        self.assertEqual((external.host, external.scheme), ("gitlab.example.local", "https"))
        with self.assertRaises(ForgeAuthError):
            router.close_pr("acme/main#1", "1.1#1", repo="acme/external", pr_id="acme/external!1")

    def test_b3_r2_subrepo_cwd_origin_does_not_overwrite_main_repo_default_host(self) -> None:
        gl_com = _OfflineGitLabServer(host="gitlab.com", scheme="https", auth_user="alice_com")
        gl_corp = _OfflineGitLabServer(host="gitlab.corp.local", scheme="http", auth_user="alice_corp")
        seen_hosts: list[tuple[str, str]] = []

        def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            if cmd and cmd[0] == "git":
                return _proc(cmd, stdout=b"http://gitlab.corp.local/acme/sub.git\n", rc=0)
            host_arg = ""
            if "--hostname" in cmd:
                host_arg = cmd[cmd.index("--hostname") + 1]
            elif "--host" in cmd:
                host_arg = cmd[cmd.index("--host") + 1]
            seen_hosts.append((cmd[1] if len(cmd) > 1 else "", host_arg))
            if host_arg == "gitlab.corp.local":
                return gl_corp.runner(cmd, **kwargs)
            return gl_com.runner(cmd, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "multi.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "forge": "gitlab",
                        "owner": "alice_com",
                        "repos": ["group/main", "acme/sub"],
                        "repos_config": {
                            "acme/sub": {"host": "gitlab.corp.local", "scheme": "http", "owner": "alice_corp"},
                        },
                    }
                ),
                encoding="utf-8",
            )
            args = loop_mod.build_parser().parse_args(
                ["--forge", "gitlab", "--config", str(cfg_path), "status", "--json"]
            )
            rt = build_cli_runtime(args, env={}, cwd=root, runner=_runner)
            self.assertEqual(rt.mode, "gitlab")
            self.assertEqual(rt.forge.adapter_for_repo("group/main").host, "gitlab.com")
            self.assertEqual(rt.forge.adapter_for_repo("group/main").scheme, "https")
            self.assertEqual(rt.forge.adapter_for_repo("acme/sub").host, "gitlab.corp.local")
            self.assertEqual(rt.forge.adapter_for_repo("acme/sub").scheme, "http")

            # Verify live scan actually dispatches group/main to gitlab.com and acme/sub to gitlab.corp.local
            seen_hosts.clear()
            rt.forge.list_loop_issues(["group/main", "acme/sub"], "alice_com")
            api_hosts = [h for subcmd, h in seen_hosts if subcmd == "api"]
            self.assertIn("gitlab.com", api_hosts)
            self.assertIn("gitlab.corp.local", api_hosts)

    def test_real_forge_status_json_include_ended_and_tilde_loop_home_resolution(self) -> None:
        gh_srv = MockGitHubServer(active_token="ghp_alice_inc", active_login="alice")
        gl_srv = _OfflineGitLabServer(host="gitlab.example.local", scheme="https", auth_user="alice")
        gh_adapter = ff_mod._build_single_adapter(
            kind="github", host="github.com", scheme="https", owner="alice",
            repos_config={}, runner=gh_srv, base_env={"GH_TOKEN": "ghp_alice_inc"},
        )
        gl_adapter = ff_mod._build_single_adapter(
            kind="gitlab", host="gitlab.example.local", scheme="https", owner="alice",
            repos_config={}, runner=gl_srv.runner, base_env={"GITLAB_TOKEN": "glpat_alice_inc"},
        )
        iss_active = gh_adapter.create_issue("team/main", "Active GH", "body", "alice", labels=["loop"])
        iss_ended_gh = gh_adapter.create_issue("team/main", "Ended GH", "body", "alice", labels=["loop", "loop:已结束"])
        iss_ended_gl = gl_adapter.create_issue("group/sub", "Ended GL", "body", "alice", labels=["loop", "loop:已结束"])
        for adp, iss_item in ((gh_adapter, iss_active), (gh_adapter, iss_ended_gh), (gl_adapter, iss_ended_gl)):
            adp.add_comment(
                iss_item["ref"],
                render_record_comment(
                    iss_item["title"],
                    {
                        "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                        "owner": "alice", "source": "用户", "repos": [iss_item["repo"]],
                        "brought": {"需求说明": "body", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                    },
                    "需求登记",
                ),
                author="alice",
            )

        def _combined_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            if cmd[0] == "gh":
                return gh_srv(cmd, **kwargs)
            if cmd[0] == "glab":
                return gl_srv.runner(cmd, **kwargs)
            return _proc(cmd, stderr=b"not a git repo", rc=128)

        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "fake-home"
            loop_home = fake_home / "my-loop"
            loop_home.mkdir(parents=True)
            (loop_home / ".loop-config.json").write_text(
                json.dumps(
                    {
                        "forge": "github",
                        "owner": "alice",
                        "repos": ["team/main", "group/sub"],
                        "repos_config": {
                            "group/sub": {"forge": "gitlab", "host": "gitlab.example.local", "owner": "alice"},
                        },
                    }
                ),
                encoding="utf-8",
            )
            env = {
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "XXN_LOOP_HOME": "~/my-loop",
                "GH_TOKEN": "ghp_alice_inc",
                "GITLAB_HOST": "gitlab.example.local",
                "GITLAB_TOKEN": "glpat_alice_inc",
            }
            args = loop_mod.build_parser().parse_args(["status", "--json", "--include-ended"])
            rt = build_cli_runtime(args, env=env, cwd=Path(tmp), runner=_combined_runner)
            self.assertEqual(rt.mode, "github")
            self.assertEqual(rt.config["repos"], ["team/main", "group/sub"])

            from xxn_lite_loop.commands_partner import cmd_status

            out_buf = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=False), redirect_stdout(out_buf):
                rc = cmd_status(args, rt.forge, rt.config, write_log=rt.write_log, host_store=rt.host_store)
            self.assertEqual(rc, 0)
            payload = json.loads(out_buf.getvalue())
            self.assertEqual(
                {i["issue"] for i in payload["issues"]},
                {iss_active["ref"], iss_ended_gh["ref"], iss_ended_gl["ref"]},
            )

    def test_multi_repo_create_pr_rejects_unknown_repo_and_unowned_subrepo_and_pr_hint_uses_brief(self) -> None:
        gh_srv = MockGitHubServer(active_token="ghp_main_tok", active_login="alice")
        gl_srv = _OfflineGitLabServer(host="gitlab.example.local", scheme="https", auth_user="bob")

        def _combined_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            if cmd[0] == "gh":
                return gh_srv(cmd, **kwargs)
            if cmd[0] == "glab":
                return gl_srv.runner(cmd, **kwargs)
            return _proc(cmd, stderr=b"not a git repo", rc=128)

        cfg = {
            "forge": "github",
            "owner": "alice",
            "repos": ["Team/Main", "group/sub", "group/unowned"],
            "repos_config": {
                "group/sub": {"forge": "gitlab", "host": "gitlab.example.local", "owner": "bob"},
                "group/unowned": {"forge": "gitlab", "host": "gitlab.example.local"},
            },
        }
        env = {
            "GH_TOKEN": "ghp_main_tok",
            "GITLAB_HOST": "gitlab.example.local",
            "GITLAB_TOKEN": "glpat-bob-tok",
        }
        router, resolved_owner = create_multi_repo_forge(
            cfg, default_forge="github", runner=_combined_runner, base_env=env
        )
        self.assertEqual(resolved_owner, "alice")

        # 1. Unknown repo MUST NOT fall back to _default_adapter
        gh_calls_before = len(gh_srv.calls)
        with self.assertRaises(ForgeAuthError):
            router.create_pr(
                "evil/unconfigured",
                head_branch="loopwork/evil-1-3.1-r1",
                base_branch="loop/evil-1-main",
                title="Unknown repo",
                body="Loop: Team/Main#1",
            )
        self.assertEqual(len(gh_srv.calls), gh_calls_before)

        # 2. Cross-host sub-repo without explicit owner is blocked (B7)
        gl_calls_before = len(gl_srv.calls)
        with self.assertRaises(ForgeAuthError):
            router.create_pr(
                "group/unowned",
                head_branch="loopwork/Team+Main-1-3.1-r1",
                base_branch="loop/Team+Main-1-main",
                title="Unowned subrepo",
                body="Loop: Team/Main#1",
            )
        self.assertEqual(len(gl_srv.calls), gl_calls_before)

        # 3. Configured sub-repo routes cleanly to GitLab adapter
        sub_mr = router.create_pr(
            "group/sub",
            head_branch="loopwork/Team+Main-1-3.1-r1",
            base_branch="loop/Team+Main-1-main",
            title="Subrepo MR",
            body="Loop: Team/Main#1",
        )
        self.assertEqual(sub_mr["repo"], "group/sub")
        self.assertEqual(sub_mr["pr"], "group/sub!1")

        # 4. Windows case-insensitive canonicalization normalizes back to configured casing
        self.assertEqual(router.resolve_configured_repo("team/main", case_insensitive=True), "Team/Main")
        with self.assertRaises(ForgeAuthError):
            router.resolve_configured_repo("team/main", case_insensitive=False)

        # 5. _extract_repo_hint_from_args derives main issue repo solely from --brief for `pr`
        pr_args = loop_mod.build_parser().parse_args(
            ["pr", "create", "--brief", "Team/Main#12:brief:3.1#1", "--title", "Deliver"]
        )
        self.assertEqual(ff_mod._extract_repo_hint_from_args(pr_args), "Team/Main")
        pr_args_spoof = argparse.Namespace(cmd="pr", repo="evil/other", brief="Team/Main#12:brief:3.1#1")
        self.assertEqual(ff_mod._extract_repo_hint_from_args(pr_args_spoof), "Team/Main")


if __name__ == "__main__":
    unittest.main()
