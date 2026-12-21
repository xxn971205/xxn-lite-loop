"""Comprehensive unit, security negative-matrix, and loop-guard.sh E2E tests for `loop pr create` (Issue #102 Phase 2)."""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.commands_pr import MAX_PR_BODY_BYTES  # noqa: E402
from xxn_lite_loop.engine import default_baseline_branch, default_work_branch  # noqa: E402
from xxn_lite_loop.forge import (  # noqa: E402
    ForgeConflictError,
    ForgeNetworkError,
    PR_AUTO_CLOSE_RE,
    find_pr_auto_close_match,
)
from xxn_lite_loop.forge_github import GitHubForge  # noqa: E402
from xxn_lite_loop.schema import AUTO_CLOSE_RE, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore, file_lock as _orig_file_lock, issue_lock_path  # noqa: E402

if __package__:
    from .test_forge_github import MockGitHubServer
else:
    _TESTS_DIR = str(Path(__file__).resolve().parent)
    if _TESTS_DIR not in sys.path:
        sys.path.insert(0, _TESTS_DIR)
    from test_forge_github import MockGitHubServer

HOOK_SH = SRC_DIR / "xxn_lite_loop" / "hooks" / "loop-guard.sh"


def _hold_lock_subprocess(lock_file: Path, hold_seconds: float, ready_file: Path) -> subprocess.Popen[str]:
    script = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(SRC_DIR)!r})
from xxn_lite_loop.write_log import file_lock

target = Path({str(lock_file)!r})
with file_lock(target, timeout_seconds=5.0):
    Path({str(ready_file)!r}).write_text("LOCKED", encoding="utf-8")
    time.sleep({hold_seconds!r})
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 5.0
    while not ready_file.exists():
        if proc.poll() is not None:
            out, err = proc.communicate()
            raise RuntimeError(f"lock holder exited early: {out} {err}")
        if time.monotonic() > deadline:
            proc.kill()
            raise TimeoutError("timed out waiting for lock holder")
        time.sleep(0.01)
    return proc


class _PrCreateFixtureMixin(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / ".xxn-loop"
        for role in ("搭档", "调度", "巡检"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / "store.json"
        self.config_path = self.root / "config.json"
        self.config: dict[str, Any] = {"owner": "alice", "repos": ["team/api"]}
        self.config_path.write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")
        self.wl_path = self.home / "write-log.jsonl"
        self.wl = JsonlWriteLogStore(self.wl_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(
        self,
        argv: list[str],
        *,
        cwd: Path,
        forge_factory: Any | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        full_argv = ["--store", str(self.store_path), "--config", str(self.config_path), *argv]
        out_buf, err_buf = io.StringIO(), io.StringIO()
        prev_cwd = os.getcwd()
        env_patch = {"XXN_LOOP_HOME": str(self.home), **(extra_env or {})}
        try:
            os.chdir(cwd)
            with mock.patch.dict(os.environ, env_patch, clear=False), redirect_stdout(out_buf), redirect_stderr(err_buf):
                if forge_factory is not None:
                    with mock.patch("xxn_lite_loop.store.FakeForge", side_effect=forge_factory):
                        rc = loop_mod.main(full_argv)
                else:
                    rc = loop_mod.main(full_argv)
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def _seed_issue_with_unit(
        self,
        *,
        repo: str = "team/api",
        unit_id: str = "3.1",
        attempt: int = 1,
        session: str = "阶段",
        branch: str | None = None,
        target_repo: str | None = None,
        extra_records: list[dict[str, Any]] | None = None,
        issue_state: str = "open",
        labels: list[str] | None = None,
    ) -> tuple[str, str, Path, str, str]:
        forge = FakeForge(self.store_path, default_author="alice")
        iss = forge.create_issue(
            repo,
            f"Demo {unit_id}",
            "# 需求说明\n内容\n# 设计\n内容\n# 测试期望\n内容\n",
            "alice",
            labels=labels or ["loop"],
        )
        issue_ref = iss["ref"]
        t_repo = target_repo or repo
        eff_branch = branch if branch is not None else (default_work_branch(iss, unit_id, 1) or "")
        base_branch = default_baseline_branch(iss)

        unit_dir_seg = unit_id.replace(":", "+")
        main_slug = repo.replace("/", "+")
        part_slug = t_repo.replace("/", "+")
        work_dir = self.home / "work" / f"{main_slug}-{iss['number']}" / f"{unit_dir_seg}#{attempt}" / part_slug
        work_dir.mkdir(parents=True, exist_ok=True)
        logical_wd = f"~/.xxn-loop/work/{main_slug}-{iss['number']}/{unit_dir_seg}#{attempt}/{part_slug}/"

        stage_entry: dict[str, Any] = {
            "id": unit_id if not unit_id.startswith("3.修-") else "3.1",
            "name": "实现",
            "task": "完成交付",
            "done_when": ["测试通过"],
        }
        if t_repo != repo:
            stage_entry["repo"] = t_repo

        base_records: list[dict[str, Any]] = [
            {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "owner": "alice", "source": "用户", "repos": list(dict.fromkeys([repo, t_repo])),
                "brought": {}, "at": "2026-12-09T00:00:00Z",
            },
            {
                "v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": [],
                "version": 1, "hash": "h1", "design_hash": "d1", "te_hash": "t1",
                "origin": "需求", "missing": [], "at": "2026-12-09T00:00:01Z",
            },
            {
                "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                "version": 1, "tier": "定型", "stages": [stage_entry], "gates": {},
                "at": "2026-12-09T00:00:02Z",
            },
            {
                "v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [],
                "state": "on", "at": "2026-12-09T00:00:03Z",
            },
        ]
        brief_rec: dict[str, Any] = {
            "v": 1, "kind": "brief", "key": f"brief:{unit_id}#{attempt}", "by": "调度",
            "stage": unit_id, "attempt": attempt, "refs": [], "title": f"Unit {unit_id}",
            "session": session, "workdir": logical_wd, "done_when": [{"id": "C1", "check": "ok"}],
            "at": "2026-12-09T00:00:04Z",
        }
        if eff_branch:
            brief_rec["branch"] = eff_branch
        if unit_id.startswith("3.修-"):
            base_records.append(
                {
                    "v": 1, "kind": "problem", "key": "problem:P1", "by": "搭档", "stage": "4", "attempt": 1,
                    "refs": [], "pid": "P1", "triage": "修", "state": "待修", "baseline": "v1",
                    "repro": "steps", "at": "2026-12-09T00:00:03Z",
                }
            )
            brief_rec["problems"] = ["P1"]
        base_records.append(brief_rec)
        if extra_records:
            base_records.extend(extra_records)

        for rec in base_records:
            comment = forge.add_comment(issue_ref, render_record_comment(iss["title"], rec, rec["kind"]), author="alice")
            self.wl.append(issue_ref, comment, rec)
        if issue_state != "open":
            forge.update_issue(issue_ref, state=issue_state)

        fq_brief = f"{issue_ref}:brief:{unit_id}#{attempt}"
        return issue_ref, fq_brief, work_dir, eff_branch, base_branch


class TestLoopPrCreateContractAndSecurity(_PrCreateFixtureMixin):
    def test_delivery_and_fix_create_idempotent_and_zero_ledger_writes(self) -> None:
        for unit_id, session in (("3.1", "阶段"), ("3.修-B1", "修复")):
            with self.subTest(unit_id=unit_id):
                issue_ref, fq_brief, work_dir, head_br, base_br = self._seed_issue_with_unit(
                    unit_id=unit_id, session=session
                )
                before_issue = FakeForge(self.store_path).get_issue(issue_ref)
                before_comments = len(before_issue["comments"])
                before_body = before_issue["body"]
                before_log = self.wl_path.read_text(encoding="utf-8")

                # 1. Create PR (omitting --body generates canonical `Loop: <issue_ref>`)
                rc1, out1, err1 = self._run_cli(
                    ["pr", "create", "--brief", fq_brief, "--title", f"Deliver {unit_id}", "--json"],
                    cwd=work_dir,
                )
                self.assertEqual(rc1, 0, err1)
                p1 = json.loads(out1)
                self.assertEqual(p1["status"], "新创建")
                self.assertTrue(p1["created"])
                self.assertEqual(p1["repo"], "team/api")
                self.assertEqual(p1["head_branch"], head_br)
                self.assertEqual(p1["base_branch"], base_br)
                self.assertTrue(p1["pr"].startswith("team/api#"))

                # Provenance stored on PR; zero writes to issue comments, issue body, or write-log
                after_forge = FakeForge(self.store_path)
                found = after_forge.find_prs("team/api", head_branch=head_br, base_branch=base_br, state="open")
                self.assertEqual(len(found), 1)
                self.assertEqual(found[0]["body"], f"Loop: {issue_ref}")
                after_issue = after_forge.get_issue(issue_ref)
                self.assertEqual(len(after_issue["comments"]), before_comments)
                self.assertEqual(after_issue["body"], before_body)
                self.assertEqual(self.wl_path.read_text(encoding="utf-8"), before_log)

                # 2. Idempotent replay returns `已存在`, created=False, still single PR
                rc2, out2, err2 = self._run_cli(
                    ["pr", "create", "--brief", fq_brief, "--title", f"Deliver {unit_id}", "--json"],
                    cwd=work_dir,
                )
                self.assertEqual(rc2, 0, err2)
                p2 = json.loads(out2)
                self.assertEqual(p2["status"], "已存在")
                self.assertFalse(p2["created"])
                self.assertEqual(p2["pr"], p1["pr"])
                self.assertEqual(len(FakeForge(self.store_path).find_prs("team/api", head_branch=head_br, base_branch=base_br, state="open")), 1)

    def test_c2_pr_auto_close_re_is_superset_and_global_auto_close_re_is_unchanged(self) -> None:
        # C2: Global AUTO_CLOSE_RE MUST remain unchanged (does NOT match colon or Implements)
        self.assertIsNone(AUTO_CLOSE_RE.search("Closes: #1"))
        self.assertIsNone(AUTO_CLOSE_RE.search("Implements #2"))
        self.assertIsNotNone(AUTO_CLOSE_RE.search("Closes #1"))

        # PR_AUTO_CLOSE_RE matches GitHub + GitLab default auto-close keywords & URL forms
        should_match = (
            "Closes #1",
            "closes: #42",
            "Closed:#7",
            "Closing team/api#10",
            "fix group/sub/proj#99",
            "Fixes: #3",
            "Resolves #11",
            "Resolving: https://github.com/team/api/issues/12",
            "Implements #5",
            "implemented: https://gitlab.example.local/g/p/-/issues/8",
            "Implementing https://gitlab.example.local/g/p/-/work_items/9",
        )
        for sample in should_match:
            with self.subTest(sample=sample):
                self.assertIsNotNone(PR_AUTO_CLOSE_RE.search(sample), f"expected match for {sample!r}")
                self.assertIsNotNone(find_pr_auto_close_match(sample))

        should_not_match = (
            "Loop: team/api#1",
            "Refs #1",
            "Fixes typo in docs",
            "Implemented parser helper",
            "Close the modal dialog",
        )
        for sample in should_not_match:
            with self.subTest(sample=sample):
                self.assertIsNone(PR_AUTO_CLOSE_RE.search(sample), f"unexpected match for {sample!r}")

        issue_ref, fq_brief, work_dir, _, _ = self._seed_issue_with_unit(unit_id="3.1", session="阶段")
        # Title auto-close rejected rc=1
        rc_t, _, err_t = self._run_cli(
            ["pr", "create", "--brief", fq_brief, "--title", "Implements #1"],
            cwd=work_dir,
        )
        self.assertEqual(rc_t, 1)
        self.assertIn("自动关单", err_t)

        # Body auto-close rejected rc=1
        rc_b, _, err_b = self._run_cli(
            ["pr", "create", "--brief", fq_brief, "--title", "Clean title", "--body", "Summary\nCloses: #1"],
            cwd=work_dir,
        )
        self.assertEqual(rc_b, 1)
        self.assertIn("自动关单", err_b)

        # Provenance appended once without duplication when already present
        rc_ok, out_ok, err_ok = self._run_cli(
            ["pr", "create", "--brief", fq_brief, "--title", "Clean title", "--body", f"说明\n\nLoop: {issue_ref}", "--json"],
            cwd=work_dir,
        )
        self.assertEqual(rc_ok, 0, err_ok)
        pr_id = json.loads(out_ok)["pr"]
        pr = FakeForge(self.store_path).find_prs("team/api", pr_id=pr_id)[0]
        self.assertEqual(pr["body"].count(f"Loop: {issue_ref}"), 1)

    def test_c4_deleted_override_and_draft_flags_are_rejected_by_parser(self) -> None:
        parser = loop_mod.build_parser()
        for bad_flag in ("--repo", "--head", "--base", "--draft"):
            with self.subTest(bad_flag=bad_flag):
                argv = ["pr", "create", "--brief", "o/r#1:brief:3.1#1", "--title", "t", bad_flag]
                if bad_flag != "--draft":
                    argv.append("val")
                with redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as ctx:
                        parser.parse_args(argv)
                self.assertEqual(ctx.exception.code, 2)

    def test_c3_stage_a_precheck_anomalies_return_rc1_with_zero_create_calls(self) -> None:
        cases = (
            ("draft", {"draft": True, "body": "Loop: {ref}"}),
            ("auto_merge", {"auto_merge": True, "body": "Loop: {ref}"}),
            ("queued", {"queued": True, "body": "Loop: {ref}"}),
            ("foreign_unowned", {"draft": False, "body": "Unrelated PR body"}),
        )
        for name, overrides in cases:
            with self.subTest(case=name):
                issue_ref, fq_brief, work_dir, head_br, base_br = self._seed_issue_with_unit(unit_id="3.1", session="阶段")
                f = FakeForge(self.store_path)
                f.add_repo_pr(
                    "team/api",
                    pr_id="team/api#77",
                    head="a" * 40,
                    head_branch=head_br,
                    base_branch=base_br,
                    state="open",
                    draft=bool(overrides.get("draft", False)),
                    auto_merge=bool(overrides.get("auto_merge", False)),
                    queued=bool(overrides.get("queued", False)),
                    body=str(overrides["body"]).format(ref=issue_ref),
                )
                create_spy = mock.MagicMock(side_effect=AssertionError("create_pr must not be called in Stage A"))

                def _spy_forge(path: str) -> FakeForge:
                    live = FakeForge(path)
                    live.create_pr = create_spy  # type: ignore[method-assign]
                    return live

                rc, _, err = self._run_cli(
                    ["pr", "create", "--brief", fq_brief, "--title", "Test"],
                    cwd=work_dir,
                    forge_factory=_spy_forge,
                )
                self.assertEqual(rc, 1, f"Stage A precheck {name} must return rc=1, got rc={rc} err={err}")
                create_spy.assert_not_called()

        # Multiple open PRs precheck -> Stage A rc=1
        issue_ref, fq_brief, work_dir, head_br, base_br = self._seed_issue_with_unit(unit_id="3.1", session="阶段")
        f = FakeForge(self.store_path)
        for num in (81, 82):
            f.add_repo_pr(
                "team/api", pr_id=f"team/api#{num}", head=f"{num:040x}",
                head_branch=head_br, base_branch=base_br, state="open", body=f"Loop: {issue_ref}",
            )
        rc_multi, _, err_multi = self._run_cli(
            ["pr", "create", "--brief", fq_brief, "--title", "Ambig"], cwd=work_dir
        )
        self.assertEqual(rc_multi, 1)
        self.assertIn("找到多个匹配 PR", err_multi)

    def test_c3_stage_b_conflict_and_lost_response_reread_convergence_rc0_rc3_rc4(self) -> None:
        # 1. sent=True lost response (PR persisted on platform) -> reread converges to rc=0 已存在
        issue_ref, fq_brief, work_dir, head_br, base_br = self._seed_issue_with_unit(unit_id="3.1", session="阶段")
        f = FakeForge(self.store_path)
        f.inject_fault("create_pr", error="network", sent=True, persist_before_raise=True)
        rc_conv, out_conv, err_conv = self._run_cli(
            ["pr", "create", "--brief", fq_brief, "--title", "Lost resp", "--json"], cwd=work_dir
        )
        self.assertEqual(rc_conv, 0, err_conv)
        payload_conv = json.loads(out_conv)
        self.assertEqual(payload_conv["status"], "已存在")
        self.assertFalse(payload_conv["created"])

        # 2. 409/422 conflict after concurrent creation of valid PR -> reread converges to rc=0 已存在
        issue_ref2, fq_brief2, work_dir2, head_br2, base_br2 = self._seed_issue_with_unit(unit_id="3.1", session="阶段")

        def _race_conflict_valid(path: str) -> FakeForge:
            live = FakeForge(path)
            def _race_create(*args: Any, **kwargs: Any) -> dict[str, Any]:
                live.add_repo_pr(
                    "team/api", pr_id="team/api#91", head="b" * 40,
                    head_branch=head_br2, base_branch=base_br2, state="open", body=f"Loop: {issue_ref2}",
                )
                raise ForgeConflictError("409 concurrent PR created")
            live.create_pr = _race_create  # type: ignore[method-assign]
            return live

        rc_race, out_race, err_race = self._run_cli(
            ["pr", "create", "--brief", fq_brief2, "--title", "Race valid", "--json"],
            cwd=work_dir2,
            forge_factory=_race_conflict_valid,
        )
        self.assertEqual(rc_race, 0, err_race)
        self.assertEqual(json.loads(out_race)["pr"], "team/api#91")
        self.assertEqual(json.loads(out_race)["status"], "已存在")

        # 3. 409/422 conflict where reread sees draft/unowned PR -> Stage B rc=4 with recovery JSON
        issue_ref3, fq_brief3, work_dir3, head_br3, base_br3 = self._seed_issue_with_unit(unit_id="3.1", session="阶段")

        def _race_conflict_draft(path: str) -> FakeForge:
            live = FakeForge(path)
            def _race_create(*args: Any, **kwargs: Any) -> dict[str, Any]:
                live.add_repo_pr(
                    "team/api", pr_id="team/api#92", head="c" * 40,
                    head_branch=head_br3, base_branch=base_br3, state="open", draft=True, body=f"Loop: {issue_ref3}",
                )
                raise ForgeConflictError("409 concurrent draft PR")
            live.create_pr = _race_create  # type: ignore[method-assign]
            return live

        rc4, out4, err4 = self._run_cli(
            ["pr", "create", "--brief", fq_brief3, "--title", "Race draft", "--json"],
            cwd=work_dir3,
            forge_factory=_race_conflict_draft,
        )
        self.assertEqual(rc4, 4, err4)
        p4 = json.loads(out4)
        self.assertEqual(p4["exit_code"], 4)
        self.assertEqual(p4["stage"], "B")
        self.assertEqual(p4["pr"], "team/api#92")
        self.assertIn("loop pr create", p4["recovery"])
        self.assertIn('"exit_code": 4', err4)

        # 4. sent=True network failure where reread finds 0 PRs -> retryable rc=3
        _, fq_brief4, work_dir4, _, _ = self._seed_issue_with_unit(unit_id="3.1", session="阶段")
        FakeForge(self.store_path).inject_fault("create_pr", error="network", sent=True, persist_before_raise=False)
        rc3, _, err3 = self._run_cli(
            ["pr", "create", "--brief", fq_brief4, "--title", "Retryable"], cwd=work_dir4
        )
        self.assertEqual(rc3, 3, err3)

        # 5. sent=False pre-send network failure -> rc=3 without extra reread

    def test_pr_body_boundaries(self):
        _, brief, wd, _, _ = self._seed_issue_with_unit(unit_id="3.1", session="阶段")
        args = ["pr", "create", "--brief", brief, "--title", "t"]
        for option in ("--title", "--brief", "--claim", "--body-file", "--json", "--help", "-h", "--body"):
            with self.subTest(option=option), self.assertRaises(SystemExit) as error:
                self._run_cli([*args, "--body", option], cwd=wd)
            self.assertEqual(error.exception.code, 2)
        (wd / "empty.md").write_bytes(b" \n")
        before = self.store_path.read_bytes()
        for flags, data in [(["--body", ""], b""), (["--body", " "], b""),
                            (["--body", "a" * MAX_PR_BODY_BYTES], b""), (["--body-file", "empty.md"], b""),
                            *((["--body-file", "-"], b) for b in (b"", b"\x00", b"\xff", b"a" * (MAX_PR_BODY_BYTES + 1)))]:
            with mock.patch("sys.stdin", io.TextIOWrapper(io.BytesIO(data))):
                self.assertEqual(self._run_cli([*args, *flags], cwd=wd)[0], 1)
        self.assertEqual(self.store_path.read_bytes(), before)
        rc, _, err = self._run_cli([*args, "--body-file", str(self.root / "outside")], cwd=wd)
        self.assertEqual(rc, 1)
        for hint in ("--body-file -", "--body=", str(wd.resolve())):
            self.assertIn(hint, err)
        for value in ("---\n- item", "-item"):
            self.assertEqual(loop_mod.build_parser().parse_args([*args, "--body", value]).body, value)

    def test_rc4_stdin_recovery(self):
        self._recover_body("中文 'stdin'\n下一行", stdin=True)

    def test_rc4_dash_recovery(self):
        self._recover_body("---\n- item")

    def test_rc4_recovery_command_preserves_inline_body_argument(self) -> None:
        self._recover_body("Notes required for the reviewer")

    def _recover_body(self, inline_body, stdin=False):
        issue_ref, fq_brief, work_dir, head_br, base_br = self._seed_issue_with_unit(unit_id="3.1", session="阶段")

        def _race_conflict_draft(path: str) -> FakeForge:
            live = FakeForge(path)

            def _race_create(*args: Any, **kwargs: Any) -> dict[str, Any]:
                del args, kwargs
                live.add_repo_pr(
                    "team/api",
                    pr_id="team/api#95",
                    head="d" * 40,
                    head_branch=head_br,
                    base_branch=base_br,
                    state="open",
                    draft=True,
                    body=f"Loop: {issue_ref}",
                )
                raise ForgeConflictError("409 concurrent draft PR")

            live.create_pr = _race_create  # type: ignore[method-assign]
            return live

        flags = ["--body-file", "-"] if stdin else ["--body", inline_body]
        self.enterContext(mock.patch("sys.stdin", io.TextIOWrapper(io.BytesIO(inline_body.encode()))))
        rc4, out4, err4 = self._run_cli(
            ["pr", "create", "--brief", fq_brief, "--title", "Recover body", *flags, "--json"],
            cwd=work_dir,
            forge_factory=_race_conflict_draft,
        )
        self.assertEqual(rc4, 4, err4)
        payload4 = json.loads(out4)
        recovery_text = payload4["recovery"]
        m_cmd = re.search(r"`(loop pr create [^`]+)`", recovery_text)
        self.assertIsNotNone(m_cmd, f"expected recovery command in {recovery_text!r}")
        assert m_cmd is not None
        recovery_argv = shlex.split(m_cmd.group(1))
        self.assertEqual(recovery_argv[:3], ["loop", "pr", "create"])
        if stdin or inline_body.startswith("-"):
            self.assertIn("--body=" + inline_body, recovery_argv)
        else:
            self.assertEqual(recovery_argv[-2:], ["--body", inline_body])

        # Close the offending draft PR, then run the emitted recovery command verbatim
        FakeForge(self.store_path).close_pr(issue_ref, "3.1#1", repo="team/api", pr_id="team/api#95", reason="cleanup")
        rc_rec, out_rec, err_rec = self._run_cli([*recovery_argv[1:], "--json"], cwd=work_dir)
        self.assertEqual(rc_rec, 0, err_rec)
        rec_payload = json.loads(out_rec)
        self.assertEqual(rec_payload["status"], "新创建")
        new_pr = FakeForge(self.store_path).find_prs("team/api", pr_id=rec_payload["pr"])[0]
        self.assertIn(inline_body, new_pr["body"])
        self.assertIn(f"Loop: {issue_ref}", new_pr["body"])

    def test_github_adapter_queued_pr_rejected_in_stage_a_and_stage_b(self) -> None:
        """Regression: GitHubForge must detect merge-queue PRs (even when REST auto_merge=None) so Stage A returns rc=1."""
        server = MockGitHubServer(active_token="ghp_alice_queued_test", active_login="alice")
        gh_forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=lambda _: None)

        iss = gh_forge.create_issue("team/api", "Queued GH PR Test", "## 目标\n测试 GitHub 合并队列拦截\n", "alice", labels=["loop"])
        issue_ref = iss["ref"]
        base_br = default_baseline_branch(iss)
        head_br = default_work_branch(iss, "3.1", 1)
        assert head_br is not None
        work_dir = self.home / "work" / "team+api-1" / "3.1#1" / "team+api"
        work_dir.mkdir(parents=True, exist_ok=True)
        intake_rec = {
            "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
            "owner": "alice", "source": "用户", "repos": ["team/api"],
            "brought": {"需求说明": "测试 GitHub 合并队列拦截", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
        }
        from xxn_lite_loop.write_log import JsonlWriteLogStore
        wl_q = JsonlWriteLogStore(path=self.home / "write-log.jsonl")
        c_intake = gh_forge.add_comment(issue_ref, render_record_comment("Queued GH PR Test", intake_rec, "需求登记"), author="alice")
        wl_q.append(issue_ref, c_intake, intake_rec)
        brief_rec = {
            "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度",
            "stage": "3.1", "attempt": 1, "refs": [], "title": "Queued GH PR Test·3.1",
            "session": "阶段", "workdir": str(work_dir), "done_when": ["C1"],
            "branch": head_br, "repo": "team/api",
        }
        c_brief = gh_forge.add_comment(issue_ref, render_record_comment("Queued GH PR Test", brief_rec, "简报正文"), author="alice")
        wl_q.append(issue_ref, c_brief, brief_rec)
        fq_brief = f"{issue_ref}:brief:3.1#1"

        # Seed a queued GitHub PR with REST auto_merge=None (GraphQL mergeQueueEntry.state=QUEUED)
        server.seed_pr(
            "team/api",
            number=65880,
            head="e" * 40,
            head_branch=head_br,
            base_branch=base_br,
            state="open",
            auto_merge=False,
            queued=True,
            body=f"Loop: {issue_ref}",
        )

        # Stage A: must reject queued GitHub PR with rc=1 and ZERO POST /pulls
        server.calls.clear()
        rc1, _, err1 = self._run_cli(
            ["pr", "create", "--brief", fq_brief, "--title", "Should reject queued"],
            cwd=work_dir,
            forge_factory=lambda _: gh_forge,
        )
        self.assertEqual(rc1, 1, f"expected Stage A rc=1 for queued GitHub PR, got rc={rc1} err={err1}")
        self.assertIn("合并队列", err1)
        post_pulls = [c for c in server.calls if c.get("method") == "POST" and c.get("endpoint") == "repos/team/api/pulls"]
        self.assertEqual(post_pulls, [], "Stage A rejection must issue zero POST /pulls")

        # Stage B: if PR was absent during Stage A and a queued PR appears concurrently on 422 reread -> rc=4
        server.prs["team/api"].clear()
        server.pr_queued.clear()

        orig_create_pr = gh_forge.create_pr

        def _race_queued_create(*args: Any, **kwargs: Any) -> dict[str, Any]:
            del args, kwargs
            server.seed_pr(
                "team/api",
                number=65881,
                head="f" * 40,
                head_branch=head_br,
                base_branch=base_br,
                state="open",
                auto_merge=False,
                queued=True,
                body=f"Loop: {issue_ref}",
            )
            raise ForgeConflictError("422 concurrent queued PR")

        gh_forge.create_pr = _race_queued_create  # type: ignore[method-assign]
        try:
            rc4, out4, err4 = self._run_cli(
                ["pr", "create", "--brief", fq_brief, "--title", "Race queued", "--body", "Keep this note", "--json"],
                cwd=work_dir,
                forge_factory=lambda _: gh_forge,
            )
        finally:
            gh_forge.create_pr = orig_create_pr  # type: ignore[method-assign]
        self.assertEqual(rc4, 4, err4)
        payload4 = json.loads(out4)
        self.assertEqual(payload4["pr"], "team/api#65881")
        self.assertIn("--body", payload4["recovery"])
        self.assertIn("Keep this note", payload4["recovery"])
        _, fq_brief5, work_dir5, _, _ = self._seed_issue_with_unit(unit_id="3.1", session="阶段")
        FakeForge(self.store_path).inject_fault("create_pr", error="network", sent=False, persist_before_raise=False)
        rc3_pre, _, err3_pre = self._run_cli(
            ["pr", "create", "--brief", fq_brief5, "--title", "Pre-send"], cwd=work_dir5
        )
        self.assertEqual(rc3_pre, 3, err3_pre)

    def test_c5_body_file_security_boundary_matrix(self) -> None:
        issue_ref, fq_brief, work_dir, head_br, base_br = self._seed_issue_with_unit(unit_id="3.1", session="阶段")

        # 1. Valid file inside subdir of brief workdir
        sub_dir = work_dir / "notes"
        sub_dir.mkdir()
        valid_file = sub_dir / "pr_body.md"
        valid_file.write_text("变更摘要：受控创建 PR", encoding="utf-8")

        # 2. Outside file (both relative escape and absolute outside)
        outside_file = self.root / "secret.txt"
        outside_file.write_text("secret", encoding="utf-8")
        for bad_path in ("../../../secret.txt", str(outside_file), str(sub_dir), "missing.md"):
            with self.subTest(bad_path=bad_path):
                rc, _, err = self._run_cli(
                    ["pr", "create", "--brief", fq_brief, "--title", "t", "--body-file", bad_path],
                    cwd=work_dir,
                )
                self.assertEqual(rc, 1, err)

        # 3. Oversized (> 256 KiB) and NUL byte file rejected
        big_file = work_dir / "big.md"
        big_file.write_bytes(b"a" * (MAX_PR_BODY_BYTES + 1))
        rc_big, _, err_big = self._run_cli(
            ["pr", "create", "--brief", fq_brief, "--title", "t", "--body-file", "big.md"],
            cwd=work_dir,
        )
        self.assertEqual(rc_big, 1)
        self.assertIn("256 KiB", err_big)

        nul_file = work_dir / "nul.md"
        nul_file.write_bytes(b"hello\x00world")
        rc_nul, _, err_nul = self._run_cli(
            ["pr", "create", "--brief", fq_brief, "--title", "t", "--body-file", "nul.md"],
            cwd=work_dir,
        )
        self.assertEqual(rc_nul, 1)
        self.assertIn("NUL", err_nul)

        # 4. Symlink file, symlink parent dir, and hardlink (nlink > 1) rejected
        if os.name != "nt":
            sym_file = work_dir / "sym.md"
            sym_file.symlink_to(valid_file)
            rc_sf, _, err_sf = self._run_cli(
                ["pr", "create", "--brief", fq_brief, "--title", "t", "--body-file", "sym.md"],
                cwd=work_dir,
            )
            self.assertEqual(rc_sf, 1)
            self.assertIn("符号链接", err_sf)

            sym_dir = work_dir / "symdir"
            sym_dir.symlink_to(sub_dir)
            rc_sd, _, err_sd = self._run_cli(
                ["pr", "create", "--brief", fq_brief, "--title", "t", "--body-file", "symdir/pr_body.md"],
                cwd=work_dir,
            )
            self.assertEqual(rc_sd, 1)
            self.assertIn("符号链接", err_sd)

            hard_src = work_dir / "hard_src.md"
            hard_src.write_text("shared", encoding="utf-8")
            hard_dst = work_dir / "hard_dst.md"
            os.link(hard_src, hard_dst)
            rc_hl, _, err_hl = self._run_cli(
                ["pr", "create", "--brief", fq_brief, "--title", "t", "--body-file", "hard_dst.md"],
                cwd=work_dir,
            )
            self.assertEqual(rc_hl, 1)
            self.assertIn("硬链接", err_hl)

        # 5. Valid --body-file succeeds with relative AND macOS/absolute path
        rc_ok, out_ok, err_ok = self._run_cli(
            ["pr", "create", "--brief", fq_brief, "--title", "BodyFile OK", "--body-file", str(valid_file), "--json"],
            cwd=work_dir,
        )
        self.assertEqual(rc_ok, 0, err_ok)
        pr = FakeForge(self.store_path).find_prs("team/api", head_branch=head_br, base_branch=base_br, state="open")[0]
        self.assertIn("变更摘要：受控创建 PR", pr["body"])
        self.assertIn(f"Loop: {issue_ref}", pr["body"])

    def test_role_stage_freeze_invalidated_carry_over_and_per_issue_lock(self) -> None:
        # 1. Non-merge stages (1, 2, 4, 5) and non-authorized roles rejected rc=1
        for bad_unit in ("1", "2", "4", "5"):
            _, fq_b, wd, _, _ = self._seed_issue_with_unit(unit_id=bad_unit, session="阶段")
            rc, _, _ = self._run_cli(["pr", "create", "--brief", fq_b, "--title", "No"], cwd=wd)
            self.assertEqual(rc, 1)

        _, fq_31, wd_31, _, _ = self._seed_issue_with_unit(unit_id="3.1", session="阶段")
        for role in ("搭档", "调度", "巡检"):
            rc_r, _, _ = self._run_cli(
                ["pr", "create", "--brief", fq_31, "--title", "WrongRole"],
                cwd=self.home / "roles" / role,
            )
            self.assertEqual(rc_r, 1)

        # 2. Stopped brief rejected
        _, fq_stop, wd_stop, _, _ = self._seed_issue_with_unit(
            unit_id="3.1",
            extra_records=[{
                "v": 1, "kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度",
                "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"],
                "brief": "brief:3.1#1", "reason": "卡住", "at": "2026-12-09T00:01:00Z",
            }],
        )
        rc_st, _, err_st = self._run_cli(["pr", "create", "--brief", fq_stop, "--title", "Stopped"], cwd=wd_stop)
        self.assertEqual(rc_st, 1)
        self.assertIn("stopped", err_st)

        # 3. Already delivered receipt rejected
        _, fq_rcpt, wd_rcpt, _, _ = self._seed_issue_with_unit(
            unit_id="3.1",
            extra_records=[{
                "v": 1, "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段",
                "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"],
                "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                "at": "2026-12-09T00:01:00Z",
            }],
        )
        rc_rc, _, err_rc = self._run_cli(["pr", "create", "--brief", fq_rcpt, "--title", "Delivered"], cwd=wd_rcpt)
        self.assertEqual(rc_rc, 1)
        self.assertIn("回执", err_rc)

        # 3b. Attempt invalidated by confirmed newer design version rejected
        issue_ref_des, fq_des, wd_des, _, _ = self._seed_issue_with_unit(unit_id="3.1", session="阶段")
        f_des = FakeForge(self.store_path)
        des_iss = f_des.get_issue(issue_ref_des)
        # Establish confirmed design baseline for design:v1 then publish design:v2 -> reconfirm needed / invalidated
        for rec in (
            {
                "v": 1, "kind": "confirm", "key": "confirm:需求设计:design:v1", "by": "用户",
                "stage": "2", "attempt": 1, "refs": ["design:v1"], "decision": "同意",
                "at": "2026-12-09T00:00:02Z",
            },
            {
                "v": 1, "kind": "design", "key": "design:v2", "by": "搭档",
                "stage": "", "refs": [], "version": 2, "hash": "h2", "design_hash": "d2", "te_hash": "t2",
                "origin": "需求", "missing": [], "at": "2026-12-09T00:01:30Z",
            },
        ):
            c = f_des.add_comment(issue_ref_des, render_record_comment(des_iss["title"], rec, rec["kind"]), author="alice")
            self.wl.append(issue_ref_des, c, rec)
        rc_des, _, err_des = self._run_cli(["pr", "create", "--brief", fq_des, "--title", "DesignChanged"], cwd=wd_des)
        self.assertEqual(rc_des, 1)
        self.assertIn("改设计", err_des)

        # 4. Closed / ended issue rejected
        _, fq_closed, wd_closed, _, _ = self._seed_issue_with_unit(unit_id="3.1", issue_state="closed")
        self.assertEqual(self._run_cli(["pr", "create", "--brief", fq_closed, "--title", "Closed"], cwd=wd_closed)[0], 1)

        _, fq_ended, wd_ended, _, _ = self._seed_issue_with_unit(unit_id="3.1", labels=["loop", "loop:已结束"])
        self.assertEqual(self._run_cli(["pr", "create", "--brief", fq_ended, "--title", "Ended"], cwd=wd_ended)[0], 1)

        # 5. Stale attempt #1 when attempt #2 exists rejected; attempt #2 carries over PR from attempt #1 cleanly
        issue_ref_co, fq_a1, wd_a1, head_co, base_co = self._seed_issue_with_unit(unit_id="3.1", attempt=1)
        f = FakeForge(self.store_path)
        f.set_pr(
            issue_ref_co, "3.1#1", repo="team/api", pr_id="team/api#55",
            head="e" * 40, branch=head_co, base_branch=base_co, state="open", body="legacy PR without Loop line",
        )
        r1_rec = {
            "v": 1, "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1"], "status": "阻塞", "checks": [{"id": "C1", "ok": False, "evidence": "rework"}],
            "delivery_pr": {"pr": "team/api#55", "head": "e" * 40}, "at": "2026-12-09T00:01:00Z",
        }
        c_r1 = f.add_comment(issue_ref_co, render_record_comment("Demo 3.1", r1_rec, "receipt"), author="alice")
        self.wl.append(issue_ref_co, c_r1, r1_rec)
        wd_a2 = self.home / "work" / f"team+api-{issue_ref_co.split('#')[1]}" / "3.1#2" / "team+api"
        wd_a2.mkdir(parents=True, exist_ok=True)
        b2_rec = {
            "v": 1, "kind": "brief", "key": "brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2,
            "refs": [], "title": "Unit 3.1 att2", "session": "阶段",
            "workdir": f"~/.xxn-loop/work/team+api-{issue_ref_co.split('#')[1]}/3.1#2/team+api/",
            "branch": head_co, "done_when": [{"id": "C1", "check": "ok"}], "at": "2026-12-09T00:02:00Z",
        }
        c_b2 = f.add_comment(issue_ref_co, render_record_comment("Demo 3.1", b2_rec, "brief"), author="alice")
        self.wl.append(issue_ref_co, c_b2, b2_rec)

        # Attempt #1 is no longer latest -> rc=1
        rc_old, _, _ = self._run_cli(["pr", "create", "--brief", fq_a1, "--title", "Stale"], cwd=wd_a1)
        self.assertEqual(rc_old, 1)

        # Attempt #2 reuses carried-over PR #55 (proven by prior attempt binding) -> rc=0 已存在
        rc_co, out_co, err_co = self._run_cli(
            ["pr", "create", "--brief", f"{issue_ref_co}:brief:3.1#2", "--title", "Rework", "--json"],
            cwd=wd_a2,
        )
        self.assertEqual(rc_co, 0, err_co)
        p_co = json.loads(out_co)
        self.assertEqual(p_co["status"], "已存在")
        self.assertEqual(p_co["pr"], "team/api#55")

        # 6. Full-window per-issue lock blocks concurrent `loop pr create` cleanly (rc=1)
        issue_ref_lk, fq_lk, wd_lk, _, _ = self._seed_issue_with_unit(unit_id="3.1", session="阶段")
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            lock_file = issue_lock_path(issue_ref_lk, fallback_dir=self.root)
        ready = self.root / "pr.lock.ready"
        proc = _hold_lock_subprocess(lock_file, 0.8, ready)
        try:
            def _short_lock(lp: Path, *, timeout_seconds: float = 60.0) -> Any:
                return _orig_file_lock(lp, timeout_seconds=0.04)

            with mock.patch("xxn_lite_loop.write_log.file_lock", side_effect=_short_lock):
                rc_lk, _, err_lk = self._run_cli(
                    ["pr", "create", "--brief", fq_lk, "--title", "Locked"], cwd=wd_lk
                )
        finally:
            proc.communicate(timeout=5)
        self.assertEqual(rc_lk, 1, err_lk)


class TestLoopGuardDeliveryAndFixPrE2E(_PrCreateFixtureMixin):
    @unittest.skipIf(os.name == "nt", "loop-guard.sh POSIX E2E runs on macOS/Linux")
    def test_guarded_delivery_and_fix_e2e_push_pr_create_replay_receipt_and_raw_gh_glab_blocked(self) -> None:
        # Prepare a tiny executable `loop` shim on PATH pointing to this repo's source
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        loop_shim = bin_dir / "loop"
        loop_shim.write_text(
            f"#!/bin/sh\nPYTHONPATH={str(SRC_DIR)!r} exec {sys.executable!r} -m xxn_lite_loop \"$@\"\n",
            encoding="utf-8",
        )
        loop_shim.chmod(0o755)

        for unit_id, session in (("3.1", "阶段"), ("3.修-B1", "修复")):
            with self.subTest(unit_id=unit_id):
                issue_ref, fq_brief, work_dir, head_br, base_br = self._seed_issue_with_unit(
                    unit_id=unit_id, session=session
                )
                # Real local bare remote + git workdir on loopwork/* branch
                bare_repo = self.root / f"bare-{unit_id.replace('.', '_')}.git"
                subprocess.run(["git", "init", "--bare", str(bare_repo)], check=True, capture_output=True)
                subprocess.run(["git", "init", str(work_dir)], check=True, capture_output=True)
                subprocess.run(["git", "-C", str(work_dir), "config", "user.name", "Alice"], check=True)
                subprocess.run(["git", "-C", str(work_dir), "config", "user.email", "alice@example.com"], check=True)
                subprocess.run(["git", "-C", str(work_dir), "remote", "add", "origin", str(bare_repo)], check=True)
                subprocess.run(["git", "-C", str(work_dir), "checkout", "-b", head_br], check=True, capture_output=True)
                (work_dir / "work.txt").write_text(f"change for {unit_id}\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(work_dir), "add", "work.txt"], check=True)
                subprocess.run(["git", "-C", str(work_dir), "commit", "-m", f"feat: {unit_id}"], check=True, capture_output=True)

                env = {
                    **os.environ,
                    "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                    "XXN_LOOP_HOME": str(self.home),
                    "XXN_LOOP_SESSION_ROOT": str(work_dir),
                    "PYTHONPATH": str(SRC_DIR),
                }

                def _guard_check(cmd_str: str, *, protocol: str = "exit-code") -> subprocess.CompletedProcess[str]:
                    payload = json.dumps({"tool_input": {"command": cmd_str}, "cwd": str(work_dir)})
                    return subprocess.run(
                        ["bash", str(HOOK_SH), "--protocol", protocol],
                        input=payload,
                        cwd=str(work_dir),
                        env=env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )

                # 1. Bare `gh pr create` & `glab mr create` MUST stay blocked (rc=2 / decision-json deny)
                for raw_cmd in (
                    f"gh pr create --base {base_br} --head {head_br} --title test --body ok",
                    f"glab mr create --target-branch {base_br} --source-branch {head_br} --title test",
                ):
                    g_ec = _guard_check(raw_cmd, protocol="exit-code")
                    self.assertEqual(g_ec.returncode, 2, f"expected rc=2 blocking {raw_cmd!r}: {g_ec.stderr}")
                    self.assertEqual(g_ec.stdout, "")
                    g_dj = _guard_check(raw_cmd, protocol="decision-json")
                    self.assertEqual(g_dj.returncode, 0, g_dj.stderr)
                    self.assertEqual(json.loads(g_dj.stdout)["decision"], "deny")

                # 2. `git push origin loopwork/*` allowed by guard and succeeds
                push_cmd = f"git push origin {head_br}"
                g_push = _guard_check(push_cmd, protocol="exit-code")
                self.assertEqual(g_push.returncode, 0, g_push.stderr)
                self.assertEqual(g_push.stdout, "")
                p_push = subprocess.run(["git", "push", "origin", head_br], cwd=str(work_dir), env=env, capture_output=True, text=True, check=False)
                self.assertEqual(p_push.returncode, 0, p_push.stderr)

                # 3. `loop pr create` allowed by guard (both protocols) and creates PR cleanly
                pr_argv = [
                    "loop", "--store", str(self.store_path), "--config", str(self.config_path),
                    "pr", "create", "--brief", fq_brief, "--title", f"E2E {unit_id}", "--json",
                ]
                pr_cmd_str = " ".join(pr_argv)
                g_pr_ec = _guard_check(pr_cmd_str, protocol="exit-code")
                self.assertEqual(g_pr_ec.returncode, 0, g_pr_ec.stderr)
                g_pr_dj = _guard_check(pr_cmd_str, protocol="decision-json")
                self.assertEqual(g_pr_dj.returncode, 0, g_pr_dj.stderr)
                self.assertEqual(json.loads(g_pr_dj.stdout)["decision"], "allow")

                p_pr1 = subprocess.run(pr_argv, cwd=str(work_dir), env=env, capture_output=True, text=True, check=False)
                self.assertEqual(p_pr1.returncode, 0, p_pr1.stderr)
                pr1 = json.loads(p_pr1.stdout)
                self.assertEqual(pr1["status"], "新创建")
                self.assertEqual(pr1["head_branch"], head_br)
                self.assertEqual(pr1["base_branch"], base_br)

                # 4. Idempotent replay succeeds
                p_pr2 = subprocess.run(pr_argv, cwd=str(work_dir), env=env, capture_output=True, text=True, check=False)
                self.assertEqual(p_pr2.returncode, 0, p_pr2.stderr)
                pr2 = json.loads(p_pr2.stdout)
                self.assertEqual(pr2["status"], "已存在")
                self.assertEqual(pr2["pr"], pr1["pr"])

                # 5. `loop receipt` allowed by guard and succeeds
                rcpt_file = work_dir / "receipt.md"
                if unit_id.startswith("3.修-"):
                    rcpt_file.write_text(
                        "---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: pytest pass\n"
                        "fixes:\n  P1: 修好\n"
                        "reviews:\n  - round: 1\n    pass: true\n    blocking: 0\n---\n修复交付完成\n",
                        encoding="utf-8",
                    )
                else:
                    rcpt_file.write_text(
                        "---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: pytest pass\n"
                        "reviews:\n  - round: 1\n    pass: true\n    blocking: 0\n---\n阶段交付完成\n",
                        encoding="utf-8",
                    )
                rcpt_argv = [
                    "loop", "--store", str(self.store_path), "--config", str(self.config_path),
                    "receipt", "--brief", fq_brief, "--file", str(rcpt_file),
                ]
                g_rcpt = _guard_check(" ".join(rcpt_argv), protocol="exit-code")
                self.assertEqual(g_rcpt.returncode, 0, g_rcpt.stderr)
                p_rcpt = subprocess.run(rcpt_argv, cwd=str(work_dir), env=env, capture_output=True, text=True, check=False)
                self.assertEqual(p_rcpt.returncode, 0, p_rcpt.stderr)
                self.assertIn("新记", p_rcpt.stdout)

                # 6. After receipt submitted, `loop pr create` is frozen (Stage A rc=1)
                p_pr3 = subprocess.run(pr_argv, cwd=str(work_dir), env=env, capture_output=True, text=True, check=False)
                self.assertEqual(p_pr3.returncode, 1)
                self.assertIn("回执", p_pr3.stderr)


if __name__ == "__main__":
    unittest.main()
