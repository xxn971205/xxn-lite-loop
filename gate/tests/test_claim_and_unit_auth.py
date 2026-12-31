"""Unit tests for PR-1.1b: `loop claim`, 20th record kind, unit write auth, EPERM probes,
remote `git ls-remote` baseline check, `--adopt-log` claim support, and GitLab offline regressions."""

from __future__ import annotations

import errno
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from claim_git_helpers import (  # noqa: E402
    _main_template,
    _offline_template,
    init_main_checkout,
    init_offline_repo,
    run_git as _git,
)
from gate.checker.indep_checker import check_after_write  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.claim_marker import MARKER_FILENAME, inspect_linked_worktree  # noqa: E402
from xxn_lite_loop.claim_store import claim_index_path  # noqa: E402
from xxn_lite_loop.engine import fold_issue  # noqa: E402
from xxn_lite_loop.schema import render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore, content_digest  # noqa: E402

OWNER = "alice"


def _add_worktree(main_repo: Path, wt_dir: Path, branch: str, start_point: str = "HEAD") -> Path:
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    _git(main_repo, "worktree", "add", "-b", branch, str(wt_dir), start_point)
    return wt_dir


def _snapshot_comments(forge: FakeForge) -> dict[str, dict[str, str]]:
    forge.reload()
    out: dict[str, dict[str, str]] = {}
    for repo_name, repo in forge.data.get("repos", {}).items():
        for num, issue in repo.get("issues", {}).items():
            ref = issue.get("ref") or f"{repo_name}#{num}"
            out[ref] = {str(c["id"]): str(c.get("body", "")) for c in issue.get("comments", [])}
    return out


def _snapshot_write_log(home: Path) -> list[dict[str, Any]]:
    wl = home / "write-log.jsonl"
    if not wl.is_file():
        return []
    return [json.loads(line) for line in wl.read_text(encoding="utf-8").splitlines() if line.strip()]


class TestClaimAndUnitWriteAuth(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / ".xxn-loop"
        for role in ("搭档", "调度", "巡检"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / "store.json"
        self.config_path = self.root / "config.json"
        self.repo_a = "team/api"
        self.repo_b = "team/web"
        self.config = {"owner": OWNER, "repos": [self.repo_a, self.repo_b]}
        self.config_path.write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")
        self.forge = FakeForge(self.store_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_git_template_copies_disable_auto_maintenance_and_skip_transient_files(self) -> None:
        url = (self.root / "maintenance.git").as_uri()
        offline = _offline_template(url, None)
        for git_dir in (_main_template(url) / ".git", offline / "main/.git", offline / "bare.git"):
            (git_dir / "objects/maintenance.lock").touch()
            (git_dir / "gc.pid").touch()
            (git_dir / "index.lock").touch()

        checkout = init_main_checkout(self.root / "checkout", url, None)
        main, bare = init_offline_repo(self.root, "offline", remote_url=url)
        for repo in (checkout, main, bare):
            git_dir = repo if repo == bare else repo / ".git"
            with self.subTest(repo=repo.name, check="copy"):
                self.assertFalse((git_dir / "objects/maintenance.lock").exists())
                self.assertFalse((git_dir / "gc.pid").exists())
                self.assertTrue((git_dir / "index.lock").is_file())
            with self.subTest(repo=repo.name, check="config"):
                config = _git(repo, "config", "--local", "--list").stdout.splitlines()
                self.assertIn("maintenance.auto=false", config)
                self.assertIn("gc.auto=0", config)

    def test_offline_origins_are_isolated_for_identical_repositories(self) -> None:
        url = (self.root / "shared.git").as_uri()
        first, first_bare = init_offline_repo(self.root, "one", remote_url=url)
        second, second_bare = init_offline_repo(self.root, "two", remote_url=url)
        _git(first, "push", "origin", "HEAD:refs/heads/only-first")
        self.assertIn("only-first", _git(first_bare, "branch", "--list").stdout)
        self.assertNotIn("only-first", _git(second_bare, "branch", "--list").stdout)
        self.assertEqual(_git(second, "remote", "get-url", "origin").stdout.strip(), second_bare.as_uri())
        self.assertEqual(_git(second, "status", "--porcelain").stdout, "")

    def _run_cli(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env_extra: dict[str, str] | None = None,
        config_path: Path | None = None,
        home_override: Path | None = None,
    ) -> tuple[int, str, str]:
        cfg_p = config_path or self.config_path
        home_p = home_override or self.home
        full_argv = ["--store", str(self.store_path), "--config", str(cfg_p), *argv]
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        prev_cwd = os.getcwd()
        env = {"XXN_LOOP_HOME": str(home_p), **(env_extra or {})}
        try:
            os.chdir(cwd)
            with mock.patch.dict(os.environ, env, clear=False), redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = loop_mod.main(full_argv)
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def _seed_issue_and_brief(
        self,
        *,
        repo: str = "team/api",
        repos: list[str] | None = None,
        unit: str = "3.1",
        attempt: int = 1,
        session: str | None = None,
        config_path: Path | None = None,
    ) -> tuple[str, str, str]:
        all_repos = repos or [repo]
        intake_md = self.root / f"intake-{unit.replace(':', '_')}.md"
        repos_yaml = "\n".join(f"  - {r}" for r in all_repos)
        intake_md.write_text(
            f"---\nsource: 用户\nrepos:\n{repos_yaml}\n---\n## 需求说明\n测试需求\n",
            encoding="utf-8",
        )
        rc, out, err = self._run_cli(
            ["new", "--repo", repo, "--title", "Claim Demo", "--file", str(intake_md)],
            cwd=self.home / "roles" / "搭档",
            config_path=config_path,
        )
        self.assertEqual(rc, 0, f"loop new failed: {err}")
        issue_ref = json.loads(out)["issue"]

        if unit == "跟进":
            # Record follow start via partner
            fstart_md = self.root / "fstart.md"
            fstart_md.write_text("---\naction: 开始\ngroup: 研发群\n---\n开始群跟进\n", encoding="utf-8")
            self.assertEqual(
                self._run_cli(
                    ["record", "follow", "--issue", issue_ref, "--file", str(fstart_md)],
                    cwd=self.home / "roles" / "搭档",
                )[0],
                0,
            )
        # Create brief via scheduler
        brief_args = ["brief", "--issue", issue_ref, "--stage", unit, "--attempt", str(attempt)]
        if session:
            brief_args += ["--session", session]
        rc_b, out_b, err_b = self._run_cli(
            brief_args,
            cwd=self.home / "roles" / "调度",
            config_path=config_path,
        )
        self.assertEqual(rc_b, 0, f"loop brief failed: {err_b}")
        b_data = json.loads(out_b)
        fq_brief = b_data["fq_key"]
        baseline = f"loop/{repo.replace('/', '+')}-{issue_ref.rsplit('#', 1)[1]}-main"
        return issue_ref, fq_brief, baseline

    def test_d1_claim_root_supersede_void_no_revive_and_high_water(self) -> None:
        """D1.1 & D1.2: No `gen`, highest-seq root wins, voiding latest root revives nothing, seq never rolls back."""
        issue_ref, fq_brief, baseline = self._seed_issue_and_brief(repo=self.repo_a, unit="3.1")
        main_a, _ = init_offline_repo(
            self.root, "repo-a", remote_url="https://github.com/team/api.git", baseline_branch=baseline
        )
        wt1 = _add_worktree(main_a, self.root / "wt-1", "feat/wt1", baseline)
        wt2 = _add_worktree(main_a, self.root / "wt-2", "feat/wt2", baseline)

        # Delivery unit MUST be rejected on main checkout (no --allow-main-checkout)
        rc_main, _, err_main = self._run_cli(["claim", "--brief", fq_brief], cwd=main_a)
        self.assertEqual(rc_main, 1)
        self.assertIn("linked worktree", err_main)

        # Claim #1 in wt1
        pre_comments = _snapshot_comments(self.forge)
        pre_log = _snapshot_write_log(self.home)
        rc1, out1, err1 = self._run_cli(["claim", "--brief", fq_brief, "--json"], cwd=wt1)
        self.assertEqual(rc1, 0, f"claim 1 failed: {err1}")
        d1 = json.loads(out1)
        self.assertEqual(d1["claim_id"], "claim:3.1#1:1")
        self.assertEqual(d1["seq"], 1)
        self.assertEqual(d1["mode"], "worktree")
        self.assertTrue(Path(d1["index_path"]).is_file())
        self.assertTrue(Path(d1["marker_path"]).is_file())
        marker1 = json.loads(Path(d1["marker_path"]).read_text(encoding="utf-8"))
        self.assertNotIn("gen", marker1)
        self.assertEqual(marker1["seq"], 1)

        post_comments = _snapshot_comments(self.forge)
        post_log = _snapshot_write_log(self.home)
        self.forge.reload()
        c_rec = fold_issue(self.forge.get_issue(issue_ref), OWNER).by_key["claim:3.1#1:1"]
        self.assertNotIn("gen", c_rec)
        check_after_write(
            self.forge,
            str(self.home),
            OWNER,
            ["loop", "claim", "--brief", fq_brief, "--json"],
            str(wt1),
            {
                "rc": rc1,
                "stdout": out1,
                "stderr": err1,
                "written_records": [{**c_rec, "issue": issue_ref, "comment_id": d1["comment_id"]}],
                "pre_comments": pre_comments,
                "post_comments": post_comments,
                "log_delta": post_log[len(pre_log) :],
                "pre_context": {"kind": "unclaimed_linked_worktree", "repo": self.repo_a},
                "claim_before": {"indexed": False, "marked": False},
                "claim_after": {"claim_id": "claim:3.1#1:1", "indexed": True, "marked": True},
            },
            "claim-1",
            config=self.config,
        )

        # Claim #2 in wt2 supersedes claim #1
        rc2, out2, err2 = self._run_cli(["claim", "--brief", fq_brief, "--json"], cwd=wt2)
        self.assertEqual(rc2, 0, f"claim 2 failed: {err2}")
        d2 = json.loads(out2)
        self.assertEqual(d2["claim_id"], "claim:3.1#1:2")

        # wt1 (stale seq=1) MUST be rejected on `loop pr create` and `loop receipt`
        rc_pr1, _, err_pr1 = self._run_cli(
            ["pr", "create", "--brief", fq_brief, "--title", "stale pr"], cwd=wt1
        )
        self.assertEqual(rc_pr1, 1)
        self.assertIn("当前有效认领", err_pr1)

        # wt2 (active seq=2) can create PR
        rc_pr2, out_pr2, err_pr2 = self._run_cli(
            ["pr", "create", "--brief", fq_brief, "--title", "active pr", "--json"], cwd=wt2
        )
        self.assertEqual(rc_pr2, 0, f"pr create in wt2 failed: {err_pr2}")
        self.assertEqual(json.loads(out_pr2)["status"], "新创建")

        # Void latest root claim (#2) -> nobody is authorized, old claim #1 NEVER revives!
        rc_v, _, err_v = self._run_cli(
            ["void", "--issue", issue_ref, "--comment", str(d2["comment_id"]), "--reason", "撤回最新认领"],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc_v, 0, f"void failed: {err_v}")

        receipt_md = self.root / "receipt-31.md"
        receipt_md.write_text(
            "---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n交付完成\n",
            encoding="utf-8",
        )
        rc_r1, _, err_r1 = self._run_cli(["receipt", "--brief", fq_brief, "--file", str(receipt_md)], cwd=wt1)
        self.assertEqual(rc_r1, 1)
        self.assertIn("当前有效认领", err_r1)
        rc_r2, _, err_r2 = self._run_cli(["receipt", "--brief", fq_brief, "--file", str(receipt_md)], cwd=wt2)
        self.assertEqual(rc_r2, 1)
        self.assertIn("当前有效认领", err_r2)

        # Next claim after voiding #2 MUST advance seq to 3 (never roll back to 2)
        rc3, out3, err3 = self._run_cli(["claim", "--brief", fq_brief, "--json"], cwd=wt2)
        self.assertEqual(rc3, 0, f"claim 3 failed: {err3}")
        d3 = json.loads(out3)
        self.assertEqual(d3["claim_id"], "claim:3.1#1:3")

        # Now wt2 (seq=3) succeeds on receipt!
        rc_ok, out_ok, err_ok = self._run_cli(["receipt", "--brief", fq_brief, "--file", str(receipt_md)], cwd=wt2)
        self.assertEqual(rc_ok, 0, f"receipt in wt2 failed: {err_ok}")
        self.assertIn("新记", out_ok)

        # Delivered brief MUST reject any further `loop claim` in Stage A
        rc_after, _, err_after = self._run_cli(["claim", "--brief", fq_brief], cwd=wt2)
        self.assertEqual(rc_after, 1)
        self.assertIn("已交回执", err_after)

    def test_d1_2_write_log_high_water_prevents_seq_rollback(self) -> None:
        """D1.2: Local write-log high-water mark also prevents seq rollback even when platform has lower seq."""
        issue_ref, fq_brief, baseline = self._seed_issue_and_brief(repo=self.repo_a, unit="3.1")
        main_a, _ = init_offline_repo(
            self.root, "repo-hw", remote_url="https://github.com/team/api.git", baseline_branch=baseline
        )
        wt = _add_worktree(main_a, self.root / "wt-hw", "feat/hw", baseline)

        # Inject a higher seq=7 claim key into local write-log.jsonl
        wl_store = JsonlWriteLogStore(self.home / "write-log.jsonl")
        wl_store.append_entry(
            {
                "issue": issue_ref,
                "comment_id": 999,
                "key": "claim:3.1#1:7",
                "kind": "claim",
                "digest": "0" * 64,
                "at": "2026-01-01T00:00:00Z",
            }
        )
        rc, out, err = self._run_cli(["claim", "--brief", fq_brief, "--json"], cwd=wt)
        self.assertEqual(rc, 0, f"claim with write-log high-water failed: {err}")
        self.assertEqual(json.loads(out)["seq"], 8)

    def test_d1_3_eperm_lock_probe_and_resume_claim_boundaries(self) -> None:
        """D1.3: Stage-A EPERM on locks/claims/gitdir gives Chinese guidance (rc=1);
        write-log failure returns rc=4 + void and `--resume-claim` NEVER backfills write-log;
        index/marker failure returns rc=4 and `--resume-claim` idempotently completes local state."""
        issue_ref, fq_brief, baseline = self._seed_issue_and_brief(repo=self.repo_a, unit="3.1")
        main_a, _ = init_offline_repo(
            self.root, "repo-ep", remote_url="https://github.com/team/api.git", baseline_branch=baseline
        )
        wt = _add_worktree(main_a, self.root / "wt-ep", "feat/ep", baseline)

        # 1) Stage-A EPERM on `<loop_home>/locks` -> clean Chinese error, rc=1, 0 platform comments added
        pre_c = _snapshot_comments(self.forge)
        with mock.patch("xxn_lite_loop.claim_store.tempfile.mkstemp", side_effect=PermissionError(errno.EPERM, "Operation not permitted")):
            rc_ep, _, err_ep = self._run_cli(["claim", "--brief", fq_brief], cwd=wt)
        self.assertEqual(rc_ep, 1)
        self.assertIn("不可写", err_ep)
        self.assertIn("需求锁目录", err_ep)
        self.assertNotIn("Traceback", err_ep)
        self.assertEqual(_snapshot_comments(self.forge), pre_c)

        # 2) Stage-B comment landed, write-log append fails -> rc=4 + `loop void`; `--resume-claim` MUST reject!
        with mock.patch("xxn_lite_loop.commands_claim._append_write_log", side_effect=OSError(errno.EPERM, "disk readonly")):
            rc_wl, out_wl, err_wl = self._run_cli(["claim", "--brief", fq_brief], cwd=wt)
        self.assertEqual(rc_wl, 4, f"expected rc=4 on write-log failure, got {rc_wl}: {err_wl}")
        p_wl = json.loads(out_wl.strip())
        self.assertIn("loop void", p_wl["recovery"])
        unlogged_cid = p_wl["landed_comment_ids"][0]

        pre_log_before_resume = _snapshot_write_log(self.home)
        rc_bad_res, _, err_bad_res = self._run_cli(
            ["claim", "--resume-claim", f"{issue_ref}:claim:3.1#1:1"], cwd=wt
        )
        self.assertEqual(rc_bad_res, 1)
        self.assertIn("绝不反补 write-log", err_bad_res)
        self.assertEqual(_snapshot_write_log(self.home), pre_log_before_resume)

        # Void the unlogged claim comment so we can do a clean claim
        rc_v, _, err_v = self._run_cli(
            ["void", "--issue", issue_ref, "--comment", str(unlogged_cid), "--reason", "日志中断作废"],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc_v, 0, err_v)

        # 3) Stage-B marker write fails AFTER comment + write-log + index -> rc=4, then `--resume-claim` succeeds!
        with mock.patch("xxn_lite_loop.commands_claim.write_claim_marker", side_effect=OSError(errno.EPERM, "gitdir ro")):
            rc_mk, out_mk, err_mk = self._run_cli(["claim", "--brief", fq_brief], cwd=wt)
        self.assertEqual(rc_mk, 4, f"expected rc=4 on marker failure, got {rc_mk}: {err_mk}")
        p_mk = json.loads(out_mk.strip())
        self.assertEqual(p_mk["claim_id"], "claim:3.1#1:2")
        self.assertIn("--resume-claim", p_mk["recovery"])
        self.assertEqual(inspect_linked_worktree(wt).state, "unclaimed_linked_worktree")
        wl_ref = JsonlWriteLogStore(self.home / "write-log.jsonl")
        self.assertTrue(claim_index_path(issue_ref, "claim:3.1#1:2", write_log=wl_ref).is_file())

        # Now resume: 0 platform writes, 0 write-log delta, marker appears
        pre_c_res = _snapshot_comments(self.forge)
        pre_l_res = _snapshot_write_log(self.home)
        rc_res, out_res, err_res = self._run_cli(
            ["claim", "--resume-claim", f"{issue_ref}:claim:3.1#1:2", "--json"], cwd=wt
        )
        self.assertEqual(rc_res, 0, f"resume-claim failed: {err_res}")
        self.assertEqual(_snapshot_comments(self.forge), pre_c_res)
        self.assertEqual(_snapshot_write_log(self.home), pre_l_res)
        insp_after = inspect_linked_worktree(wt)
        self.assertEqual(insp_after.state, "claimed_worktree")
        assert insp_after.marker is not None
        self.assertEqual(insp_after.marker.claim_id, "claim:3.1#1:2")

        self.forge.reload()
        check_after_write(
            self.forge,
            str(self.home),
            OWNER,
            ["loop", "claim", "--resume-claim", f"{issue_ref}:claim:3.1#1:2", "--json"],
            str(wt),
            {
                "rc": rc_res,
                "stdout": out_res,
                "stderr": err_res,
                "written_records": [],
                "log_delta": [],
                "pre_context": {"kind": "unclaimed_linked_worktree", "repo": self.repo_a},
                "claim_before": {"claim_id": "claim:3.1#1:2", "indexed": True, "marked": False},
                "claim_after": {"claim_id": "claim:3.1#1:2", "indexed": True, "marked": True},
            },
            "resume-claim-2",
            config=self.config,
        )

    def test_d1_5_remote_ls_remote_baseline_rejects_stale_local_ref(self) -> None:
        """D1.5: `git ls-remote` catches stale local baseline ref and provides executable fetch/switch commands."""
        issue_ref, fq_brief, baseline = self._seed_issue_and_brief(repo=self.repo_a, unit="3.1")
        main_a, bare_a = init_offline_repo(
            self.root, "repo-bl", remote_url="https://github.com/team/api.git", baseline_branch=baseline
        )
        wt = _add_worktree(main_a, self.root / "wt-bl", "feat/bl", baseline)

        # Advance remote baseline in bare_a via a separate clone WITHOUT fetching in main_a/wt!
        pusher = self.root / "pusher"
        _git(self.root, "clone", "-b", baseline, str(bare_a), str(pusher))
        (pusher / "upstream.txt").write_text("remote ahead\n", encoding="utf-8")
        _git(pusher, "add", "upstream.txt")
        _git(pusher, "commit", "-m", "advance baseline on remote")
        _git(pusher, "push", "origin", baseline)

        # Local `refs/remotes/origin/<baseline>` is stale and matches wt HEAD, yet `git ls-remote` MUST reject!
        rc_stale, _, err_stale = self._run_cli(["claim", "--brief", fq_brief], cwd=wt)
        self.assertEqual(rc_stale, 1)
        self.assertIn("local_stale", err_stale)
        self.assertIn("git fetch origin", err_stale)
        from xxn_lite_loop.commands_claim import _default_git_runner

        for code, data, expected, state in (
            (2, "", 1, "remote_missing"), (128, "Authentication failed", 1, "remote_query_failed"),
            (128, "403 rate limit", 3, "remote_query_failed"), (128, "timeout", 3, "remote_query_failed"), (0, "a" * 41, 3, "remote_query_failed"),
        ):
            def runner(cmd, cwd):
                if cmd[1] == "ls-remote":
                    self.assertIn("--exit-code", cmd)
                    return subprocess.CompletedProcess(cmd, code, f"{data}\trefs/heads/{baseline}", data)
                return _default_git_runner(cmd, cwd)

            with mock.patch("xxn_lite_loop.commands_claim._default_git_runner", runner):
                rc, _, err = self._run_cli(["claim", "--brief", fq_brief], cwd=wt)
                self.assertEqual(rc, expected, err)
                self.assertIn(state, err)
        self.assertIn(baseline, err_stale)

        # Follow the printed command: fetch + checkout --detach FETCH_HEAD -> claim succeeds!
        _git(wt, "fetch", "origin", baseline)
        _git(wt, "checkout", "--detach", "FETCH_HEAD")
        rc_ok, out_ok, err_ok = self._run_cli(["claim", "--brief", fq_brief, "--json"], cwd=wt)
        self.assertEqual(rc_ok, 0, f"claim after fetch failed: {err_ok}")
        self.assertEqual(json.loads(out_ok)["claim_id"], "claim:3.1#1:1")

    def test_d1_4_multi_repo_join_and_gitlab_subgroup_port_offline(self) -> None:
        """D1.4 & Ruling #7623626194: GitLab subgroup/port URLs offline via `insteadOf`; `--join` marks secondary
        repo without granting PR creation rights."""
        gl_repo_a = "corp/platform/sub/service-a"
        gl_repo_b = "corp/platform/sub/service-b"
        gl_cfg_path = self.root / "gitlab-config.json"
        gl_cfg_path.write_text(
            json.dumps({"owner": OWNER, "repos": [gl_repo_a, gl_repo_b]}, ensure_ascii=False),
            encoding="utf-8",
        )
        issue_ref, fq_brief, baseline = self._seed_issue_and_brief(
            repo=gl_repo_a, repos=[gl_repo_a, gl_repo_b], unit="3.1", config_path=gl_cfg_path
        )
        url_a = f"https://gitlab.internal.example:8443/{gl_repo_a}.git"
        url_b = f"ssh://git@gitlab.internal.example:2222/{gl_repo_b}.git"
        main_a, _ = init_offline_repo(self.root, "gl-a", remote_url=url_a, baseline_branch=baseline)
        main_b, _ = init_offline_repo(self.root, "gl-b", remote_url=url_b, baseline_branch=baseline)
        wt_a = _add_worktree(main_a, self.root / "gl-wt-a", "feat/gl-a", baseline)
        wt_b = _add_worktree(main_b, self.root / "gl-wt-b", "feat/gl-b", baseline)

        # Wrong repo for root claim (wt_b tries to take root claim for repo_a) -> rejected
        rc_wrong, _, err_wrong = self._run_cli(["claim", "--brief", fq_brief], cwd=wt_b, config_path=gl_cfg_path)
        self.assertEqual(rc_wrong, 1)
        self.assertIn(gl_repo_b, err_wrong)

        # Root claim in wt_a succeeds with GitLab subgroup + port URL
        rc_a, out_a, err_a = self._run_cli(["claim", "--brief", fq_brief, "--json"], cwd=wt_a, config_path=gl_cfg_path)
        self.assertEqual(rc_a, 0, f"GitLab root claim failed: {err_a}")
        da = json.loads(out_a)
        self.assertEqual(da["repo"], gl_repo_a)
        self.assertEqual(da["claim_id"], "claim:3.1#1:1")

        # Secondary repo join in wt_b succeeds and writes marker with parent_claim
        rc_b, out_b, err_b = self._run_cli(
            ["claim", "--brief", fq_brief, "--join", da["claim_id"], "--json"], cwd=wt_b, config_path=gl_cfg_path
        )
        self.assertEqual(rc_b, 0, f"GitLab --join claim failed: {err_b}")
        db = json.loads(out_b)
        self.assertEqual(db["repo"], gl_repo_b)
        self.assertEqual(db["parent_claim"], "claim:3.1#1:1")
        self.assertEqual(db["claim_id"], "claim:3.1#1:2")
        insp_b = inspect_linked_worktree(wt_b)
        self.assertEqual(insp_b.state, "claimed_worktree")
        assert insp_b.marker is not None
        self.assertEqual(insp_b.marker.parent_claim, "claim:3.1#1:1")

        # `--join` claim MUST NOT grant PR creation rights!
        rc_pr_b, _, err_pr_b = self._run_cli(
            ["pr", "create", "--brief", fq_brief, "--title", "join pr"], cwd=wt_b, config_path=gl_cfg_path
        )
        self.assertEqual(rc_pr_b, 1)
        self.assertIn("不授予开 PR 权", err_pr_b)

        # Root claim in wt_a CAN create PR
        rc_pr_a, out_pr_a, err_pr_a = self._run_cli(
            ["pr", "create", "--brief", fq_brief, "--title", "root pr", "--json"], cwd=wt_a, config_path=gl_cfg_path
        )
        self.assertEqual(rc_pr_a, 0, f"root pr create failed: {err_pr_a}")
        self.assertEqual(json.loads(out_pr_a)["repo"], gl_repo_a)

    def test_light_claim_non_code_unit_no_main_marker_and_release_after_stop(self) -> None:
        """Non-code unit (stage 1 / retro 6 / ruling) uses `mode=light` on main checkout with ZERO `.git` marker;
        `--release` removes marker and preserves index with `released_at` ONLY after `stopped`."""
        issue_ref, fq_brief_s1, _ = self._seed_issue_and_brief(repo=self.repo_a, unit="1")
        main_a, _ = init_offline_repo(self.root, "repo-lt", remote_url="https://github.com/team/api.git")

        # Light claim on main checkout
        rc_c, out_c, err_c = self._run_cli(["claim", "--brief", fq_brief_s1, "--json"], cwd=main_a)
        self.assertEqual(rc_c, 0, f"light claim failed: {err_c}")
        dc = json.loads(out_c)
        self.assertEqual(dc["mode"], "light")
        self.assertIsNone(dc["marker_path"])
        # Main repo `.git` MUST NOT contain `xxn-loop.json`!
        self.assertFalse((main_a / ".git" / MARKER_FILENAME).exists())
        self.assertTrue(Path(dc["index_path"]).is_file())

        # Submit receipt from main checkout via `--claim`
        rcpt_md = self.root / "s1-rcpt.md"
        rcpt_md.write_text(
            "---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: done\n---\n阶段 1 完成\n",
            encoding="utf-8",
        )
        # Role dir MUST reject `--claim`
        rc_role, _, err_role = self._run_cli(
            ["receipt", "--brief", fq_brief_s1, "--file", str(rcpt_md), "--claim", dc["fq_claim_id"]],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc_role, 1)
        self.assertIn("角色目录", err_role)

        # Main checkout with valid light `--claim` succeeds!
        rc_sub, out_sub, err_sub = self._run_cli(
            ["receipt", "--brief", fq_brief_s1, "--file", str(rcpt_md), "--claim", dc["fq_claim_id"]],
            cwd=main_a,
        )
        self.assertEqual(rc_sub, 0, f"light receipt failed: {err_sub}")
        self.assertIn("新记", out_sub)

        # Test `--release` on a worktree claim: rejected before stopped, succeeds after stopped
        issue_ref2, fq_brief_31, baseline2 = self._seed_issue_and_brief(repo=self.repo_a, unit="3.1")
        _git(main_a, "branch", baseline2, "main")
        _git(main_a, "push", "origin", baseline2)
        wt = _add_worktree(main_a, self.root / "wt-rel", "feat/rel", baseline2)
        rc_w, out_w, err_w = self._run_cli(["claim", "--brief", fq_brief_31, "--json"], cwd=wt)
        self.assertEqual(rc_w, 0, err_w)
        dw = json.loads(out_w)

        # Before stopped -> rejected
        rc_rel_early, _, err_rel_early = self._run_cli(["claim", "--release"], cwd=wt)
        self.assertEqual(rc_rel_early, 1)
        self.assertIn("尚未记 stopped", err_rel_early)

        # Stop the session via Forge stopped record
        self.forge.reload()
        stopped_rec = {
            "v": 1,
            "kind": "stopped",
            "key": "stopped:brief:3.1#1",
            "by": "调度",
            "stage": "3.1",
            "attempt": 1,
            "refs": ["brief:3.1#1"],
            "brief": "brief:3.1#1",
            "reason": "测试收尾",
            "at": "2026-01-01T00:00:00Z",
        }
        st_comment = self.forge.add_comment(
            issue_ref2, render_record_comment("Claim Demo", stopped_rec, "已停"), author=OWNER
        )
        JsonlWriteLogStore(self.home / "write-log.jsonl").append(issue_ref2, st_comment, stopped_rec)

        # Patrol dir cannot `--release`
        rc_patrol_rel, _, err_patrol_rel = self._run_cli(
            ["claim", "--release", "--brief", fq_brief_31], cwd=self.home / "roles" / "巡检"
        )
        self.assertEqual(rc_patrol_rel, 1)
        self.assertIn("巡检", err_patrol_rel)

        # Scheduler dir releases stopped brief -> marker removed, index kept with `released_at`
        rc_sched_rel, out_sched_rel, err_sched_rel = self._run_cli(
            ["claim", "--release", "--brief", fq_brief_31, "--json"], cwd=self.home / "roles" / "调度"
        )
        self.assertEqual(rc_sched_rel, 0, f"scheduler release failed: {err_sched_rel}")
        self.assertEqual(json.loads(out_sched_rel)["status"], "已释放")
        self.assertFalse(Path(dw["marker_path"]).exists())
        idx_file = Path(dw["index_path"])
        self.assertTrue(idx_file.is_file())
        idx_data = json.loads(idx_file.read_text(encoding="utf-8"))
        self.assertTrue(idx_data.get("released_at"))

        # Independent stopped claim fixture: Partner dir ALSO releases cleanly (and unstopped stays rejected)
        issue_ref3, fq_brief_31_p, baseline3 = self._seed_issue_and_brief(repo=self.repo_a, unit="3.1")
        _git(main_a, "branch", baseline3, "main")
        _git(main_a, "push", "origin", baseline3)
        wt_p = _add_worktree(main_a, self.root / "wt-rel-partner", "feat/rel-partner", baseline3)
        rc_wp, out_wp, err_wp = self._run_cli(["claim", "--brief", fq_brief_31_p, "--json"], cwd=wt_p)
        self.assertEqual(rc_wp, 0, err_wp)
        dwp = json.loads(out_wp)

        # Unstopped brief rejected even from scheduler dir
        rc_sched_early, _, err_sched_early = self._run_cli(
            ["claim", "--release", "--brief", fq_brief_31_p], cwd=self.home / "roles" / "调度"
        )
        self.assertEqual(rc_sched_early, 1)
        self.assertIn("尚未记 stopped", err_sched_early)

        self.forge.reload()
        stopped_rec_p = {
            "v": 1,
            "kind": "stopped",
            "key": "stopped:brief:3.1#1",
            "by": "调度",
            "stage": "3.1",
            "attempt": 1,
            "refs": ["brief:3.1#1"],
            "brief": "brief:3.1#1",
            "reason": "测试搭档释放",
            "at": "2026-01-01T00:00:00Z",
        }
        st_comment_p = self.forge.add_comment(
            issue_ref3, render_record_comment("Claim Demo", stopped_rec_p, "已停"), author=OWNER
        )
        JsonlWriteLogStore(self.home / "write-log.jsonl").append(issue_ref3, st_comment_p, stopped_rec_p)

        rc_rel_ok, out_rel_ok, err_rel_ok = self._run_cli(
            ["claim", "--release", "--brief", fq_brief_31_p, "--json"], cwd=self.home / "roles" / "搭档"
        )
        self.assertEqual(rc_rel_ok, 0, f"partner release failed: {err_rel_ok}")
        self.assertEqual(json.loads(out_rel_ok)["status"], "已释放")
        self.assertFalse(Path(dwp["marker_path"]).exists())
        idx_file_p = Path(dwp["index_path"])
        self.assertTrue(idx_file_p.is_file())
        self.assertTrue(json.loads(idx_file_p.read_text(encoding="utf-8")).get("released_at"))

        # Independent stopped claim fixture: claimed worktree self-release path stays intact
        issue_ref4, fq_brief_31_wt, baseline4 = self._seed_issue_and_brief(repo=self.repo_a, unit="3.1")
        _git(main_a, "branch", baseline4, "main")
        _git(main_a, "push", "origin", baseline4)
        wt_self = _add_worktree(main_a, self.root / "wt-rel-self", "feat/rel-self", baseline4)
        rc_ws, out_ws, err_ws = self._run_cli(["claim", "--brief", fq_brief_31_wt, "--json"], cwd=wt_self)
        self.assertEqual(rc_ws, 0, err_ws)
        dws = json.loads(out_ws)
        self.forge.reload()
        st_comment_s = self.forge.add_comment(
            issue_ref4, render_record_comment("Claim Demo", stopped_rec_p, "已停"), author=OWNER
        )
        JsonlWriteLogStore(self.home / "write-log.jsonl").append(issue_ref4, st_comment_s, stopped_rec_p)
        rc_self_rel, out_self_rel, err_self_rel = self._run_cli(["claim", "--release", "--json"], cwd=wt_self)
        self.assertEqual(rc_self_rel, 0, f"worktree self-release failed: {err_self_rel}")
        self.assertEqual(json.loads(out_self_rel)["status"], "已释放")
        self.assertFalse(Path(dws["marker_path"]).exists())

    def test_adopt_log_supports_claim_records_and_rejects_bad_claims(self) -> None:
        """0.3 `--adopt-log` adopts valid claim records and rejects seq-rollback / duplicate-key claims."""
        issue_ref, fq_brief, baseline = self._seed_issue_and_brief(repo=self.repo_a, unit="3.1")
        main_a, _ = init_offline_repo(
            self.root, "repo-ad", remote_url="https://github.com/team/api.git", baseline_branch=baseline
        )
        wt = _add_worktree(main_a, self.root / "wt-ad", "feat/ad", baseline)
        rc_c, _, err_c = self._run_cli(["claim", "--brief", fq_brief], cwd=wt)
        self.assertEqual(rc_c, 0, err_c)

        # Cold machine with empty home adopts logs including `claim`
        cold_home = self.root / ".cold-home"
        (cold_home / "roles" / "搭档").mkdir(parents=True, exist_ok=True)
        pre_log = _snapshot_write_log(cold_home)
        rc_ad, out_ad, err_ad = self._run_cli(
            ["sync", "--adopt-log", "--issue", issue_ref],
            cwd=cold_home / "roles" / "搭档",
            home_override=cold_home,
        )
        self.assertEqual(rc_ad, 0, f"adopt-log with claim failed: {err_ad}")
        post_log = _snapshot_write_log(cold_home)
        self.assertTrue(any(e.get("kind") == "claim" and e.get("key") == "claim:3.1#1:1" for e in post_log))

        self.forge.reload()
        check_after_write(
            self.forge,
            str(cold_home),
            OWNER,
            ["loop", "sync", "--adopt-log", "--issue", issue_ref],
            str(cold_home / "roles" / "搭档"),
            {"rc": rc_ad, "stdout": out_ad, "stderr": err_ad, "written_records": [], "log_delta": post_log[len(pre_log) :]},
            "adopt-claim",
            config=self.config,
        )

        # Inject a duplicate claim key directly on platform -> fresh cold machine MUST reject adopt-log!
        dup_claim = {
            "v": 1,
            "kind": "claim",
            "key": "claim:3.1#1:1",
            "by": "阶段",
            "stage": "3.1",
            "attempt": 1,
            "refs": ["brief:3.1#1"],
            "brief": "brief:3.1#1",
            "mode": "worktree",
            "repo": self.repo_a,
            "seq": 1,
            "at": "2026-01-01T00:05:00Z",
        }
        self.forge.add_comment(issue_ref, render_record_comment("Claim Demo", dup_claim, "dup"), author=OWNER)
        cold_home2 = self.root / ".cold-home-2"
        (cold_home2 / "roles" / "搭档").mkdir(parents=True, exist_ok=True)
        rc_dup, _, err_dup = self._run_cli(
            ["sync", "--adopt-log", "--issue", issue_ref],
            cwd=cold_home2 / "roles" / "搭档",
            home_override=cold_home2,
        )
        self.assertEqual(rc_dup, 1)
        self.assertIn("重复记录键", err_dup)

    def test_retro_redact_claim_light_vs_worktree_blocked(self) -> None:
        """`retro redact --out` accepts valid light `复盘` `--claim` and blocks claimed/unclaimed worktrees."""
        issue_ref, fq_brief_6, _ = self._seed_issue_and_brief(repo=self.repo_a, unit="6", session="复盘")
        main_a, _ = init_offline_repo(self.root, "repo-rt", remote_url="https://github.com/team/api.git")
        wt_6 = _add_worktree(main_a, self.root / "wt-6", "feat/wt6", "main")

        draft_in = self.root / "retro-in.md"
        draft_in.write_text("# 复盘建议\n这是一条干净的复盘改进建议。\n", encoding="utf-8")
        draft_out = self.root / "retro-out.md"

        # Light claim on main checkout for stage 6
        rc_c, out_c, err_c = self._run_cli(["claim", "--brief", fq_brief_6, "--json"], cwd=main_a)
        self.assertEqual(rc_c, 0, err_c)
        claim_fq = json.loads(out_c)["fq_claim_id"]

        rc_red, _, err_red = self._run_cli(
            ["retro", "redact", "--file", str(draft_in), "--out", str(draft_out), "--claim", claim_fq, "--json"],
            cwd=main_a,
        )
        self.assertEqual(rc_red, 0, f"retro redact --claim failed: {err_red}")
        self.assertTrue(draft_out.is_file())

        # Claimed worktree MUST still be rejected on `retro redact --out` (checker line 4436)
        rc_cwt, _, err_cwt = self._run_cli(["claim", "--brief", fq_brief_6], cwd=wt_6)
        self.assertEqual(rc_cwt, 0, err_cwt)
        draft_out2 = self.root / "retro-out-2.md"
        rc_blk, _, err_blk = self._run_cli(
            ["retro", "redact", "--file", str(draft_in), "--out", str(draft_out2)],
            cwd=wt_6,
        )
        self.assertEqual(rc_blk, 1)
        self.assertIn("禁止执行", err_blk)

    def test_ruling_follow_light_claim_pushurl_mismatch_stopped_reject_and_legacy_had_claim(self) -> None:
        """Cover ruling/follow via light `--claim`, pushurl mismatch, stopped Stage-A reject,
        invalidated join claim after root void, and legacy_unit blocked once brief has any claim."""
        main_a, _ = init_offline_repo(
            self.root, "repo-ext", remote_url="https://github.com/team/api.git"
        )

        # 1) Ruling via light `--claim`
        issue_r, fq_br_s1, _ = self._seed_issue_and_brief(repo=self.repo_a, unit="1")
        # Create a ruling brief for stage 1#1
        rc_rb, out_rb, err_rb = self._run_cli(
            ["brief", "--issue", issue_r, "--stage", "裁决:receipt:1#1", "--attempt", "1", "--session", "裁决"],
            cwd=self.home / "roles" / "调度",
        )
        self.assertEqual(rc_rb, 0, err_rb)
        fq_ruling = json.loads(out_rb)["fq_key"]
        rc_rc, out_rc, err_rc = self._run_cli(["claim", "--brief", fq_ruling, "--json"], cwd=main_a)
        self.assertEqual(rc_rc, 0, err_rc)
        ruling_claim = json.loads(out_rc)["fq_claim_id"]
        # Seed a receipt:1#1 so ruling policy resolves cleanly
        rc_s1c, out_s1c, _ = self._run_cli(["claim", "--brief", fq_br_s1, "--json"], cwd=main_a)
        self.assertEqual(rc_s1c, 0)
        s1_claim = json.loads(out_s1c)["fq_claim_id"]
        stuck_md = self.root / "s1-stuck.md"
        stuck_md.write_text("---\nstatus: 卡住\nreason: 卡住\n---\n已尝试排查\n", encoding="utf-8")
        self.assertEqual(
            self._run_cli(["receipt", "--brief", fq_br_s1, "--file", str(stuck_md), "--claim", s1_claim], cwd=main_a)[0],
            0,
        )
        ruling_md = self.root / "ruling.md"
        ruling_md.write_text("---\noutcome: 返工\ninstructions: 补充验收项\n---\n返工处理\n", encoding="utf-8")
        rc_rul, out_rul, err_rul = self._run_cli(
            ["ruling", "--brief", fq_ruling, "--file", str(ruling_md), "--claim", ruling_claim],
            cwd=main_a,
        )
        self.assertEqual(rc_rul, 0, f"ruling via light claim failed: {err_rul}")
        self.assertIn("新记", out_rul)

        # 2) Follow via light `--claim` (`loop record follow`)
        issue_f, fq_br_f, _ = self._seed_issue_and_brief(repo=self.repo_a, unit="跟进", session="跟进")
        rc_fc, out_fc, err_fc = self._run_cli(["claim", "--brief", fq_br_f, "--json"], cwd=main_a)
        self.assertEqual(rc_fc, 0, err_fc)
        follow_claim = json.loads(out_fc)["fq_claim_id"]
        fsum_md = self.root / "fsum.md"
        fsum_md.write_text("---\naction: 摘要\ngroup: 研发群\ncursor: m1\n---\n群内同步进展\n", encoding="utf-8")
        rc_frec, out_frec, err_frec = self._run_cli(
            ["record", "follow", "--issue", issue_f, "--file", str(fsum_md), "--claim", follow_claim],
            cwd=main_a,
        )
        self.assertEqual(rc_frec, 0, f"record follow via light claim failed: {err_frec}")
        self.assertIn("新记", out_frec)

        # Legacy unit dir for already-claimed follow brief MUST reject without `--claim`
        legacy_f_dir = self.home / "work" / f"team+api-{issue_f.rsplit('#', 1)[1]}" / "跟进#1" / "team+api"
        legacy_f_dir.mkdir(parents=True, exist_ok=True)
        fsum2_md = self.root / "fsum2.md"
        fsum2_md.write_text("---\naction: 摘要\ngroup: 研发群\ncursor: m2\n---\n第二次同步\n", encoding="utf-8")
        rc_leg, _, err_leg = self._run_cli(
            ["record", "follow", "--issue", issue_f, "--file", str(fsum2_md)],
            cwd=legacy_f_dir,
        )
        self.assertEqual(rc_leg, 1)
        self.assertIn("已有认领记录", err_leg)

        # 3) Push URL mismatch rejected in Stage A + stopped brief rejected in Stage A
        issue_p, fq_br_p, baseline_p = self._seed_issue_and_brief(repo=self.repo_a, unit="3.1")
        _git(main_a, "branch", baseline_p, "main")
        _git(main_a, "push", "origin", baseline_p)
        wt_p = _add_worktree(main_a, self.root / "wt-push-bad", "feat/push-bad", baseline_p)
        _git(wt_p, "remote", "set-url", "--push", "origin", "https://github.com/other/evil.git")
        rc_push, _, err_push = self._run_cli(["claim", "--brief", fq_br_p], cwd=wt_p)
        self.assertEqual(rc_push, 1)
        self.assertIn("push 仓库", err_push)
        _git(wt_p, "config", "--unset", "remote.origin.pushurl")

        # Mark brief stopped -> Stage A rejects `loop claim`
        self.forge.reload()
        stopped_rec = {
            "v": 1,
            "kind": "stopped",
            "key": "stopped:brief:3.1#1",
            "by": "调度",
            "stage": "3.1",
            "attempt": 1,
            "refs": ["brief:3.1#1"],
            "brief": "brief:3.1#1",
            "reason": "手工停止",
            "at": "2026-01-01T00:00:00Z",
        }
        st_c = self.forge.add_comment(issue_p, render_record_comment("Claim Demo", stopped_rec, "停"), author=OWNER)
        JsonlWriteLogStore(self.home / "write-log.jsonl").append(issue_p, st_c, stopped_rec)
        rc_st, _, err_st = self._run_cli(["claim", "--brief", fq_br_p], cwd=wt_p)
        self.assertEqual(rc_st, 1)
        self.assertIn("已记 stopped", err_st)

    def test_cross_issue_claim_prefix_is_never_stripped(self) -> None:
        """Verifier regression: same local claim ID on two issues must NEVER authorize cross-issue writes."""
        iss1, fq_b1, _ = self._seed_issue_and_brief(repo=self.repo_a, unit="2")
        iss2, fq_b2, _ = self._seed_issue_and_brief(repo=self.repo_a, unit="2")
        outside = self.root / "outside-cross"
        outside.mkdir()

        rc1, out1, err1 = self._run_cli(["claim", "--brief", fq_b1, "--json"], cwd=outside)
        self.assertEqual(rc1, 0, err1)
        rc2, out2, err2 = self._run_cli(["claim", "--brief", fq_b2, "--json"], cwd=outside)
        self.assertEqual(rc2, 0, err2)
        d1 = json.loads(out1)
        d2 = json.loads(out2)
        self.assertEqual(d1["claim_id"], d2["claim_id"])  # both are `claim:2#1:1`
        self.assertNotEqual(d1["fq_claim_id"], d2["fq_claim_id"])

        receipt_md = self.root / "cross_receipt.md"
        receipt_md.write_text(
            "---\nstatus: 完成\nresult: 方案完成\n---\n交付内容\n",
            encoding="utf-8",
        )
        # Passing issue #2's fq claim to issue #1's brief MUST be rejected!
        rc_x, _, err_x = self._run_cli(
            ["receipt", "--brief", fq_b1, "--claim", d2["fq_claim_id"], "--file", str(receipt_md)],
            cwd=outside,
        )
        self.assertEqual(rc_x, 1)
        self.assertIn("所属需求", err_x)

        # Also test cross-issue --claim on `loop retro redact --issue <iss1> --claim <iss2>:claim:6#1:1`
        iss_r1, fq_r1, _ = self._seed_issue_and_brief(repo=self.repo_a, unit="6")
        iss_r2, fq_r2, _ = self._seed_issue_and_brief(repo=self.repo_a, unit="6")
        rc_c2, out_c2, err_c2 = self._run_cli(["claim", "--brief", fq_r2, "--json"], cwd=outside)
        self.assertEqual(rc_c2, 0, err_c2)
        fq_r2_claim = json.loads(out_c2)["fq_claim_id"]
        in_f = self.root / "retro_cross.md"
        in_f.write_text("# clean\n", encoding="utf-8")
        out_f = self.root / "retro_cross_out.md"
        rc_rr, _, err_rr = self._run_cli(
            [
                "retro",
                "redact",
                "--issue",
                iss_r1,
                "--claim",
                fq_r2_claim,
                "--file",
                str(in_f),
                "--out",
                str(out_f),
            ],
            cwd=outside,
        )
        self.assertEqual(rc_rr, 1)
        self.assertIn("不一致", err_rr)

    def test_resume_claim_in_second_worktree_rejected_preserves_index_and_release(self) -> None:
        """Verifier regression: `--resume-claim` in a second worktree MUST NOT overwrite index or strand wt1."""
        issue_ref, fq_brief, baseline = self._seed_issue_and_brief(repo=self.repo_a, unit="3.1")
        main_a, _ = init_offline_repo(
            self.root, "repo-resume-wt", remote_url="https://github.com/team/api.git", baseline_branch=baseline
        )
        wt1 = _add_worktree(main_a, self.root / "wt-res-1", "feat/res1", baseline)
        wt2 = _add_worktree(main_a, self.root / "wt-res-2", "feat/res2", baseline)

        rc1, out1, err1 = self._run_cli(["claim", "--brief", fq_brief, "--json"], cwd=wt1)
        self.assertEqual(rc1, 0, err1)
        d1 = json.loads(out1)
        marker1 = Path(d1["marker_path"])
        idx_path = Path(d1["index_path"])
        self.assertTrue(marker1.is_file())
        self.assertTrue(idx_path.is_file())

        # Attempting `--resume-claim` from wt2 MUST be rejected and MUST NOT touch index or write marker in wt2
        rc_res2, _, err_res2 = self._run_cli(
            ["claim", "--resume-claim", d1["fq_claim_id"]],
            cwd=wt2,
        )
        self.assertEqual(rc_res2, 1)
        self.assertIn("已绑定到原 worktree", err_res2)
        idx_after = json.loads(idx_path.read_text(encoding="utf-8"))
        self.assertEqual(Path(idx_after["marker_path"]).resolve(), marker1.resolve())
        wt2_git_dir = Path(_git(wt2, "rev-parse", "--git-dir").stdout.strip())
        if not wt2_git_dir.is_absolute():
            wt2_git_dir = (wt2 / wt2_git_dir).resolve()
        self.assertFalse((wt2_git_dir / "xxn-loop.json").exists())

        # Mark stopped -> `loop claim --release --brief` cleans wt1's marker cleanly
        self.forge.reload()
        stopped_rec = {
            "v": 1,
            "kind": "stopped",
            "key": "stopped:brief:3.1#1",
            "by": "调度",
            "stage": "3.1",
            "attempt": 1,
            "refs": ["brief:3.1#1"],
            "brief": "brief:3.1#1",
            "reason": "收尾",
            "at": "2026-01-01T00:00:00Z",
        }
        st_c = self.forge.add_comment(issue_ref, render_record_comment("Claim Demo", stopped_rec, "停"), author=OWNER)
        JsonlWriteLogStore(self.home / "write-log.jsonl").append(issue_ref, st_c, stopped_rec)

        rc_rel, _, err_rel = self._run_cli(
            ["claim", "--release", "--brief", fq_brief],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc_rel, 0, err_rel)
        self.assertFalse(marker1.exists(), "wt1 marker must be cleanly removed on release")

    def test_legacy_unit_cannot_borrow_worktree_claim_for_pr_create(self) -> None:
        """Verifier blocker #1: non-Git legacy_unit dir MUST NOT borrow a mode='worktree' claim."""
        issue_ref, fq_brief, baseline = self._seed_issue_and_brief(repo=self.repo_a, unit="3.1")
        main_a, _ = init_offline_repo(
            self.root, "repo-legacy-borrow", remote_url="https://github.com/team/api.git", baseline_branch=baseline
        )
        wt1 = _add_worktree(main_a, self.root / "wt-borrow-1", "feat/borrow1", baseline)

        rc1, out1, err1 = self._run_cli(["claim", "--brief", fq_brief, "--json"], cwd=wt1)
        self.assertEqual(rc1, 0, err1)
        fq_claim = json.loads(out1)["fq_claim_id"]

        # Non-Git legacy unit dir under `<loop_home>/work/`
        issue_num = issue_ref.rsplit("#", 1)[1]
        legacy_dir = self.home / "work" / f"team+api-{issue_num}" / "3.1#1" / "team+api"
        legacy_dir.mkdir(parents=True, exist_ok=True)

        rc_pr, _, err_pr = self._run_cli(
            ["pr", "create", "--brief", fq_brief, "--claim", fq_claim, "--title", "hijacked pr"],
            cwd=legacy_dir,
        )
        self.assertEqual(rc_pr, 1)
        self.assertIn("已标记对应 xxn-loop.json", err_pr)

    def test_receipt_write_log_failure_retry_succeeds_with_active_claim(self) -> None:
        """Verifier blocker #2: `loop receipt` retry after write-log failure must enter pure backfill and succeed."""
        issue_ref, fq_brief, _ = self._seed_issue_and_brief(repo=self.repo_a, unit="2")
        outside = self.root / "outside-receipt-retry"
        outside.mkdir()

        rc_c, out_c, err_c = self._run_cli(["claim", "--brief", fq_brief, "--json"], cwd=outside)
        self.assertEqual(rc_c, 0, err_c)
        fq_claim = json.loads(out_c)["fq_claim_id"]

        receipt_md = self.root / "retry_receipt.md"
        receipt_md.write_text(
            "---\nstatus: 完成\nchecks:\n  - id: 1\n    ok: true\n    evidence: 方案检查通过\n---\n交付内容\n",
            encoding="utf-8",
        )

        # Simulate receipt comment landed on platform while write-log append failed
        wl = JsonlWriteLogStore(self.home / "write-log.jsonl")
        orig_append = JsonlWriteLogStore.append
        failed_once = {"flag": False}

        def _flaky_append(store_self: JsonlWriteLogStore, *a: Any, **kw: Any) -> Any:
            if not failed_once["flag"]:
                failed_once["flag"] = True
                raise OSError("simulated disk full during receipt write-log")
            return orig_append(store_self, *a, **kw)

        with mock.patch.object(JsonlWriteLogStore, "append", _flaky_append):
            rc_fail, _, err_fail = self._run_cli(
                ["receipt", "--brief", fq_brief, "--claim", fq_claim, "--file", str(receipt_md)],
                cwd=outside,
            )
        self.assertEqual(rc_fail, 3, f"expected rc=3 on write-log failure, got {rc_fail}: {err_fail}")
        self.forge.reload()
        comments_after_first = len(self.forge.get_issue(issue_ref)["comments"])

        # Exact retry as instructed MUST succeed (rc=0) with 0 extra remote comments & backfill write-log
        rc_retry, out_retry, err_retry = self._run_cli(
            ["receipt", "--brief", fq_brief, "--claim", fq_claim, "--file", str(receipt_md)],
            cwd=outside,
        )
        self.assertEqual(rc_retry, 0, f"retry receipt failed: {err_retry}")
        self.assertIn("已恢复", out_retry)
        self.forge.reload()
        self.assertEqual(len(self.forge.get_issue(issue_ref)["comments"]), comments_after_first)
        entries = wl.load_all_entries()
        self.assertTrue(any(e.get("kind") == "receipt" and e.get("key") == "receipt:2#1" for e in entries))

        # A subsequent submission after backfill MUST still be frozen (rc=1)
        rc_dup, _, err_dup = self._run_cli(
            ["receipt", "--brief", fq_brief, "--claim", fq_claim, "--file", str(receipt_md)],
            cwd=outside,
        )
        self.assertEqual(rc_dup, 1)
        self.assertIn("已提交过回执", err_dup)

    def test_plan_v2_after_brief_does_not_corrupt_claim_or_block_receipt(self) -> None:
        """Verifier blocker #3: plan v1 -> brief -> plan v2 changing unit repo must NOT corrupt claim or block receipt."""
        intake_md = self.root / "intake-plan-v2.md"
        intake_md.write_text(
            f"---\nsource: 用户\nrepos:\n  - {self.repo_a}\n  - {self.repo_b}\n---\n## 需求说明\n多仓测试\n",
            encoding="utf-8",
        )
        rc_new, out_new, err_new = self._run_cli(
            ["new", "--repo", self.repo_a, "--title", "Plan v2 Claim Demo", "--file", str(intake_md)],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc_new, 0, err_new)
        issue_ref = json.loads(out_new)["issue"]
        baseline = f"loop/{self.repo_a.replace('/', '+')}-{issue_ref.rsplit('#', 1)[1]}-main"

        self.forge.reload()
        plan_v1 = {
            "v": 1,
            "kind": "plan",
            "key": "plan:v1",
            "by": "搭档",
            "version": 1,
            "tier": "定型",
            "repos": [self.repo_a, self.repo_b],
            "stages": [
                {"id": "1", "name": "设计", "repo": self.repo_a},
                {"id": "2", "name": "规划", "repo": self.repo_a},
                {"id": "3.1", "name": "后端", "repo": self.repo_a, "done_when": ["单测通过"]},
                {"id": "4", "name": "验证", "repo": self.repo_a},
                {"id": "5", "name": "上线", "repo": self.repo_a},
            ],
            "at": "2026-01-01T00:01:00Z",
        }
        pv1_c = self.forge.add_comment(issue_ref, render_record_comment("Plan v2 Claim Demo", plan_v1, "计划v1"), author=OWNER)
        JsonlWriteLogStore(self.home / "write-log.jsonl").append(issue_ref, pv1_c, plan_v1)

        rc_b, out_b, err_b = self._run_cli(
            ["brief", "--issue", issue_ref, "--stage", "3.1", "--attempt", "1"],
            cwd=self.home / "roles" / "调度",
        )
        self.assertEqual(rc_b, 0, err_b)
        fq_brief = json.loads(out_b)["fq_key"]

        main_a, _ = init_offline_repo(
            self.root, "repo-plan-v2", remote_url="https://github.com/team/api.git", baseline_branch=baseline
        )
        wt1 = _add_worktree(main_a, self.root / "wt-plan-v2", "feat/plan-v2", baseline)

        # Append effective plan v2 changing unit 3.1's repo from `team/api` to `team/web` AFTER brief:3.1#1 was issued
        self.forge.reload()
        plan_v2 = {
            "v": 1,
            "kind": "plan",
            "key": "plan:v2",
            "by": "搭档",
            "version": 2,
            "tier": "定型",
            "repos": [self.repo_a, self.repo_b],
            "stages": [
                {"id": "1", "name": "设计", "repo": self.repo_a},
                {"id": "2", "name": "规划", "repo": self.repo_a},
                {"id": "3.1", "name": "后端改为前端", "repo": self.repo_b, "done_when": ["单测通过"]},
                {"id": "4", "name": "验证", "repo": self.repo_a},
                {"id": "5", "name": "上线", "repo": self.repo_a},
            ],
            "at": "2026-01-01T00:05:00Z",
        }
        pv2_c = self.forge.add_comment(issue_ref, render_record_comment("Plan v2 Claim Demo", plan_v2, "计划v2"), author=OWNER)
        JsonlWriteLogStore(self.home / "write-log.jsonl").append(issue_ref, pv2_c, plan_v2)

        # Claim on brief:3.1#1 (which was issued under plan v1 targeting team/api) MUST succeed and NOT be corrupted!
        rc_c, out_c, err_c = self._run_cli(["claim", "--brief", fq_brief, "--json"], cwd=wt1)
        self.assertEqual(rc_c, 0, f"claim failed after plan v2: {err_c}")
        self.forge.reload()
        folded = fold_issue(
            self.forge.get_issue(issue_ref),
            OWNER,
            write_log_entries=JsonlWriteLogStore(self.home / "write-log.jsonl").load_all_entries(),
        )
        self.assertIsNotNone(folded.plan)
        self.assertEqual(folded.plan["version"], 2, "plan v2 must actually be effective")
        self.assertEqual(folded.corrupted, [], f"claim must not be corrupted after plan v2: {folded.corrupted}")
        ua = folded.unit_attempts["3.1"][1]
        self.assertIsNotNone(ua.active_root_claim)
        self.assertEqual(ua.active_root_claim["repo"], self.repo_a)

        check_after_write(
            self.forge,
            str(self.home),
            OWNER,
            ["loop", "claim", "--brief", fq_brief, "--json"],
            str(wt1),
            {
                "rc": rc_c,
                "stdout": out_c,
                "stderr": err_c,
                "written_records": [
                    {**ua.active_root_claim, "issue": issue_ref, "comment_id": json.loads(out_c)["comment_id"]}
                ],
                "pre_context": {"kind": "unclaimed_linked_worktree", "repo": self.repo_a},
                "claim_before": {"indexed": False, "marked": False},
                "claim_after": {"claim_id": json.loads(out_c)["claim_id"], "indexed": True, "marked": True},
            },
            "claim-after-plan-v2",
            config=self.config,
        )

        # Subsequent `loop receipt` from wt1 MUST also succeed (not blocked by a corrupted claim)
        rc_md = self.root / "plan_v2_receipt.md"
        rc_md.write_text("---\nstatus: 卡住\nreason: 卡住\n---\n卡点描述\n", encoding="utf-8")
        rc_r, _, err_r = self._run_cli(["receipt", "--brief", fq_brief, "--file", str(rc_md)], cwd=wt1)
        self.assertEqual(rc_r, 0, f"receipt after plan v2 claim failed: {err_r}")

    def test_pending_unconfirmed_plan_v2_ignored_for_claim_and_receipt(self) -> None:
        """Ruling #7632677542 (a): pending/unconfirmed plan v2 changing repo MUST NOT affect claim validation."""
        intake_md = self.root / "intake-pending-v2.md"
        intake_md.write_text(
            f"---\nsource: 用户\nrepos:\n  - {self.repo_a}\n  - {self.repo_b}\n---\n## 需求说明\n待确认计划回归\n",
            encoding="utf-8",
        )
        rc_new, out_new, err_new = self._run_cli(
            ["new", "--repo", self.repo_a, "--title", "Pending Plan v2 Demo", "--file", str(intake_md)],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc_new, 0, err_new)
        issue_ref = json.loads(out_new)["issue"]
        baseline = f"loop/{self.repo_a.replace('/', '+')}-{issue_ref.rsplit('#', 1)[1]}-main"

        self.forge.reload()
        wl = JsonlWriteLogStore(self.home / "write-log.jsonl")
        plan_v1 = {
            "v": 1,
            "kind": "plan",
            "key": "plan:v1",
            "by": "搭档",
            "version": 1,
            "tier": "定型",
            "repos": [self.repo_a, self.repo_b],
            "stages": [
                {"id": "1", "name": "设计", "repo": self.repo_a},
                {"id": "2", "name": "规划", "repo": self.repo_a},
                {"id": "3.1", "name": "后端", "repo": self.repo_a, "done_when": ["单测通过"]},
                {"id": "4", "name": "验证", "repo": self.repo_a},
                {"id": "5", "name": "上线", "repo": self.repo_a},
            ],
            "at": "2026-01-01T00:01:00Z",
        }
        pv1_c = self.forge.add_comment(issue_ref, render_record_comment("Pending Plan v2 Demo", plan_v1, "计划v1"), author=OWNER)
        wl.append(issue_ref, pv1_c, plan_v1)

        # Unanswered ask + pending plan v2 targeting team/web (NOT yet confirmed -> ineffective!)
        ask_rec = {
            "v": 1,
            "kind": "ask",
            "key": "ask:改计划:2#1",
            "by": "调度",
            "stage": "2",
            "attempt": 1,
            "topic": "改计划",
            "options": ["改计划", "继续"],
            "at": "2026-01-01T00:02:00Z",
        }
        ask_c = self.forge.add_comment(issue_ref, render_record_comment("Pending Plan v2 Demo", ask_rec, "请确认"), author=OWNER)
        wl.append(issue_ref, ask_c, ask_rec)

        plan_v2_pending = {
            "v": 1,
            "kind": "plan",
            "key": "plan:v2",
            "by": "搭档",
            "version": 2,
            "tier": "定型",
            "refs": ["ask:改计划:2#1"],
            "repos": [self.repo_a, self.repo_b],
            "stages": [
                {"id": "1", "name": "设计", "repo": self.repo_a},
                {"id": "2", "name": "规划", "repo": self.repo_a},
                {"id": "3.1", "name": "切前端", "repo": self.repo_b, "done_when": ["单测通过"]},
                {"id": "4", "name": "验证", "repo": self.repo_a},
                {"id": "5", "name": "上线", "repo": self.repo_a},
            ],
            "at": "2026-01-01T00:03:00Z",
        }
        pv2_c = self.forge.add_comment(
            issue_ref, render_record_comment("Pending Plan v2 Demo", plan_v2_pending, "待确认计划v2"), author=OWNER
        )
        wl.append(issue_ref, pv2_c, plan_v2_pending)

        # Issue brief while plan v2 is pending (v1 is still the sole effective plan!)
        rc_b, out_b, err_b = self._run_cli(
            ["brief", "--issue", issue_ref, "--stage", "3.1", "--attempt", "1"],
            cwd=self.home / "roles" / "调度",
        )
        self.assertEqual(rc_b, 0, err_b)
        fq_brief = json.loads(out_b)["fq_key"]

        main_a, _ = init_offline_repo(
            self.root, "repo-pending-v2", remote_url="https://github.com/team/api.git", baseline_branch=baseline
        )
        wt1 = _add_worktree(main_a, self.root / "wt-pending-v2", "feat/pending-v2", baseline)

        rc_c, out_c, err_c = self._run_cli(["claim", "--brief", fq_brief, "--json"], cwd=wt1)
        self.assertEqual(rc_c, 0, f"claim failed with pending plan v2: {err_c}")

        self.forge.reload()
        folded = fold_issue(self.forge.get_issue(issue_ref), OWNER, write_log_entries=wl.load_all_entries())
        self.assertEqual(folded.plan["version"], 1)
        self.assertEqual(len(folded.ineffective_plans), 1)
        self.assertEqual(folded.corrupted, [], f"pending plan v2 must NOT corrupt claim: {folded.corrupted}")
        ua = folded.unit_attempts["3.1"][1]
        self.assertIsNotNone(ua.active_root_claim)
        self.assertEqual(ua.active_root_claim["repo"], self.repo_a)

        check_after_write(
            self.forge,
            str(self.home),
            OWNER,
            ["loop", "claim", "--brief", fq_brief, "--json"],
            str(wt1),
            {
                "rc": rc_c,
                "stdout": out_c,
                "stderr": err_c,
                "written_records": [
                    {**ua.active_root_claim, "issue": issue_ref, "comment_id": json.loads(out_c)["comment_id"]}
                ],
                "pre_context": {"kind": "unclaimed_linked_worktree", "repo": self.repo_a},
                "claim_before": {"indexed": False, "marked": False},
                "claim_after": {"claim_id": json.loads(out_c)["claim_id"], "indexed": True, "marked": True},
            },
            "claim-with-pending-plan-v2",
            config=self.config,
        )

        # Receipt from wt1 MUST succeed
        rc_md = self.root / "pending_v2_receipt.md"
        rc_md.write_text("---\nstatus: 卡住\nreason: 卡住\n---\n待确认计划期间交回\n", encoding="utf-8")
        rc_r, _, err_r = self._run_cli(["receipt", "--brief", fq_brief, "--file", str(rc_md)], cwd=wt1)
        self.assertEqual(rc_r, 0, f"receipt failed under pending plan v2: {err_r}")

    def test_confirmed_plan_v2_before_brief_enforces_v2_repo_and_corrupts_wrong_repo_claim(self) -> None:
        """Ruling #7632677542 (b): confirmed plan v2 effective BEFORE brief enforces v2 repo and corrupts wrong-repo claim + child."""
        intake_md = self.root / "intake-confirmed-v2.md"
        intake_md.write_text(
            f"---\nsource: 用户\nrepos:\n  - {self.repo_a}\n  - {self.repo_b}\n---\n## 需求说明\n已确认计划v2回归\n",
            encoding="utf-8",
        )
        rc_new, out_new, err_new = self._run_cli(
            ["new", "--repo", self.repo_a, "--title", "Confirmed Plan v2 Demo", "--file", str(intake_md)],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc_new, 0, err_new)
        issue_ref = json.loads(out_new)["issue"]
        baseline = f"loop/{self.repo_a.replace('/', '+')}-{issue_ref.rsplit('#', 1)[1]}-main"

        self.forge.reload()
        wl = JsonlWriteLogStore(self.home / "write-log.jsonl")
        plan_v1 = {
            "v": 1,
            "kind": "plan",
            "key": "plan:v1",
            "by": "搭档",
            "version": 1,
            "tier": "定型",
            "repos": [self.repo_a, self.repo_b],
            "stages": [
                {"id": "1", "name": "设计", "repo": self.repo_a},
                {"id": "2", "name": "规划", "repo": self.repo_a},
                {"id": "3.1", "name": "后端", "repo": self.repo_a, "done_when": ["单测通过"]},
                {"id": "4", "name": "验证", "repo": self.repo_a},
                {"id": "5", "name": "上线", "repo": self.repo_a},
            ],
            "at": "2026-01-01T00:01:00Z",
        }
        pv1_c = self.forge.add_comment(issue_ref, render_record_comment("Confirmed Plan v2 Demo", plan_v1, "计划v1"), author=OWNER)
        wl.append(issue_ref, pv1_c, plan_v1)

        ask_rec = {
            "v": 1,
            "kind": "ask",
            "key": "ask:改计划:2#1",
            "by": "调度",
            "stage": "2",
            "attempt": 1,
            "topic": "改计划",
            "options": ["改计划", "继续"],
            "at": "2026-01-01T00:02:00Z",
        }
        ask_c = self.forge.add_comment(issue_ref, render_record_comment("Confirmed Plan v2 Demo", ask_rec, "提问"), author=OWNER)
        wl.append(issue_ref, ask_c, ask_rec)

        conf_rec = {
            "v": 1,
            "kind": "confirm",
            "key": "confirm:ask:改计划:2#1",
            "by": "用户",
            "refs": ["ask:改计划:2#1"],
            "choice": "改计划",
            "at": "2026-01-01T00:03:00Z",
        }
        conf_c = self.forge.add_comment(issue_ref, render_record_comment("Confirmed Plan v2 Demo", conf_rec, "同意"), author=OWNER)
        wl.append(issue_ref, conf_c, conf_rec)

        plan_v2 = {
            "v": 1,
            "kind": "plan",
            "key": "plan:v2",
            "by": "搭档",
            "version": 2,
            "tier": "定型",
            "refs": ["ask:改计划:2#1"],
            "repos": [self.repo_a, self.repo_b],
            "stages": [
                {"id": "1", "name": "设计", "repo": self.repo_a},
                {"id": "2", "name": "规划", "repo": self.repo_a},
                {"id": "3.1", "name": "切前端", "repo": self.repo_b, "done_when": ["单测通过"]},
                {"id": "4", "name": "验证", "repo": self.repo_a},
                {"id": "5", "name": "上线", "repo": self.repo_a},
            ],
            "at": "2026-01-01T00:04:00Z",
        }
        pv2_c = self.forge.add_comment(issue_ref, render_record_comment("Confirmed Plan v2 Demo", plan_v2, "计划v2"), author=OWNER)
        wl.append(issue_ref, pv2_c, plan_v2)

        # Issue brief AFTER confirmed plan v2 is effective
        rc_b, out_b, err_b = self._run_cli(
            ["brief", "--issue", issue_ref, "--stage", "3.1", "--attempt", "1"],
            cwd=self.home / "roles" / "调度",
        )
        self.assertEqual(rc_b, 0, err_b)
        fq_brief = json.loads(out_b)["fq_key"]

        # CLI `loop claim` from old v1 repo `team/api` MUST be rejected
        main_a, _ = init_offline_repo(
            self.root, "repo-conf-v2-a", remote_url="https://github.com/team/api.git", baseline_branch=baseline
        )
        wt_a = _add_worktree(main_a, self.root / "wt-conf-v2-a", "feat/conf-v2-a", baseline)
        rc_bad, _, err_bad = self._run_cli(["claim", "--brief", fq_brief], cwd=wt_a)
        self.assertEqual(rc_bad, 1)
        self.assertIn(self.repo_b, err_bad)

        # Inject a raw wrong-repo root claim (`team/api`) + a child claim hanging under it -> BOTH MUST be folded corrupted!
        self.forge.reload()
        bad_root = {
            "v": 1,
            "kind": "claim",
            "key": "claim:3.1#1:1",
            "by": "阶段",
            "stage": "3.1",
            "attempt": 1,
            "refs": ["brief:3.1#1"],
            "brief": "brief:3.1#1",
            "mode": "worktree",
            "repo": self.repo_a,
            "seq": 1,
            "at": "2026-01-01T00:05:00Z",
        }
        c_bad_root = self.forge.add_comment(
            issue_ref, render_record_comment("Confirmed Plan v2 Demo", bad_root, "错仓根认领"), author=OWNER
        )
        wl.append(issue_ref, c_bad_root, bad_root)

        bad_child = {
            "v": 1,
            "kind": "claim",
            "key": "claim:3.1#1:2",
            "by": "阶段",
            "stage": "3.1",
            "attempt": 1,
            "refs": ["brief:3.1#1"],
            "brief": "brief:3.1#1",
            "mode": "worktree",
            "repo": self.repo_b,
            "seq": 2,
            "parent_claim": "claim:3.1#1:1",
            "at": "2026-01-01T00:06:00Z",
        }
        c_bad_child = self.forge.add_comment(
            issue_ref, render_record_comment("Confirmed Plan v2 Demo", bad_child, "挂在损坏根下的子认领"), author=OWNER
        )
        wl.append(issue_ref, c_bad_child, bad_child)

        folded = fold_issue(self.forge.get_issue(issue_ref), OWNER, write_log_entries=wl.load_all_entries())
        self.assertEqual(folded.plan["version"], 2)
        self.assertEqual(len(folded.corrupted), 2, f"expected both wrong-repo root and its child corrupted: {folded.corrupted}")
        self.assertIn("与目标仓 'team/web' 不符", folded.corrupted[0].error)
        self.assertIn("不是当前有效根认领", folded.corrupted[1].error)
        self.assertNotIn("claim:3.1#1:1", folded.by_key)
        self.assertNotIn("claim:3.1#1:2", folded.by_key)
        ua = folded.unit_attempts["3.1"][1]
        self.assertIsNone(ua.active_root_claim)
        self.assertEqual(ua.active_claims, {})

        # Valid claim on v2 target repo `team/web` (seq=3) succeeds cleanly once bad comments are voided
        for bad_c in (c_bad_root, c_bad_child):
            rc_v, _, err_v = self._run_cli(
                ["void", "--issue", issue_ref, "--comment", str(bad_c["id"]), "--reason", "清理错仓认领"],
                cwd=self.home / "roles" / "搭档",
            )
            self.assertEqual(rc_v, 0, err_v)

        main_b, _ = init_offline_repo(
            self.root, "repo-conf-v2-b", remote_url="https://github.com/team/web.git", baseline_branch=baseline
        )
        wt_b = _add_worktree(main_b, self.root / "wt-conf-v2-b", "feat/conf-v2-b", baseline)
        rc_ok, out_ok, err_ok = self._run_cli(["claim", "--brief", fq_brief, "--json"], cwd=wt_b)
        self.assertEqual(rc_ok, 0, f"valid v2 repo claim failed: {err_ok}")
        d_ok = json.loads(out_ok)
        self.assertEqual(d_ok["seq"], 3)
        self.assertEqual(d_ok["repo"], self.repo_b)
        self.forge.reload()
        folded_ok = fold_issue(self.forge.get_issue(issue_ref), OWNER, write_log_entries=wl.load_all_entries())
        self.assertEqual(folded_ok.corrupted, [])
        self.assertEqual(folded_ok.unit_attempts["3.1"][1].active_root_claim["repo"], self.repo_b)


if __name__ == "__main__":
    unittest.main()
