"""Regression & contract tests for Issue #77: PR hydration before fold_issue in cmd_receipt,
cmd_ruling, receipt_intent recovery, cmd_where, and real GitHubForge/GitLabForge adapters."""

from __future__ import annotations

import argparse
import ast
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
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
from xxn_lite_loop.action_recheck import collect_eval_inputs  # noqa: E402
from xxn_lite_loop.commands_session import cmd_ruling  # noqa: E402
from xxn_lite_loop.engine import (  # noqa: E402
    default_baseline_branch,
    default_work_branch,
    default_workdir,
    loop_next,
)
from xxn_lite_loop.forge import ForgeNetworkError  # noqa: E402
from xxn_lite_loop.forge_github import GitHubForge  # noqa: E402
from xxn_lite_loop.forge_gitlab import GitLabForge  # noqa: E402
from xxn_lite_loop.receipt import cmd_receipt  # noqa: E402
from xxn_lite_loop.receipt_intent import ReceiptIntentStore  # noqa: E402
from xxn_lite_loop.schema import parse_comment_record, pr_token, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.tooling import cmd_where  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402
from xxn_lite_loop.write_ops import CommitStageError  # noqa: E402


class _RealLikeNonHydratedForge:
    """Non-self-hydrated Forge proxy (`self_hydrated_prs = False`) matching real GitHub/GitLab APIs:
    - `get_issue` always strips `prs` and `merged_prs` to `{}`;
    - `get_pr` strips FakeForge's synthetic `after_comment_id` so hydration must derive ordering from `merged_at`."""

    self_hydrated_prs: bool = False

    def __init__(self, inner: FakeForge) -> None:
        self._inner = inner
        self.get_issue_calls = 0
        self.get_pr_calls = 0

    def refresh(self) -> None:
        self._inner.refresh()

    def reload(self) -> None:
        self._inner.reload()

    def local_fallback_dir(self) -> Path:
        return self._inner.local_fallback_dir()

    def get_issue(self, issue_ref: str) -> dict[str, Any]:
        self.get_issue_calls += 1
        iss = self._inner.get_issue(issue_ref)
        stripped = dict(iss)
        stripped["prs"] = {}
        stripped["merged_prs"] = {}
        return stripped

    def list_loop_issues(
        self, repos: Any, owner: str, *, include_ended: bool = False
    ) -> list[dict[str, Any]]:
        return [
            self.get_issue(i["ref"])
            for i in self._inner.list_loop_issues(repos, owner, include_ended=include_ended)
        ]

    def get_pr(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        repo: str | None = None,
        branch: str | None = None,
        base_branch: str | None = None,
        pr_id: str | None = None,
    ) -> dict[str, Any] | None:
        self.get_pr_calls += 1
        pr = self._inner.get_pr(
            issue_ref,
            unit_attempt_key,
            repo=repo,
            branch=branch,
            base_branch=base_branch,
            pr_id=pr_id,
        )
        if isinstance(pr, dict):
            cleaned = dict(pr)
            cleaned.pop("after_comment_id", None)
            return cleaned
        return pr

    def find_prs(
        self,
        repo: str,
        *,
        head_branch: str | None = None,
        base_branch: str | None = None,
        pr_id: str | None = None,
        state: str = "all",
    ) -> list[dict[str, Any]]:
        out = []
        for pr in self._inner.find_prs(
            repo, head_branch=head_branch, base_branch=base_branch, pr_id=pr_id, state=state
        ):
            cleaned = dict(pr)
            cleaned.pop("after_comment_id", None)
            out.append(cleaned)
        return out

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _seed_issue_after_3_1(
    forge: Any,
    wl: JsonlWriteLogStore,
    home: Path,
    *,
    owner: str = "alice",
    repo: str = "o/r",
    stages: list[dict[str, Any]] | None = None,
    pr_id: str = "o/r#31",
    head: str = "a" * 40,
    merge_3_1: bool = True,
    merged_at: str = "2026-01-01T00:05:30Z",
) -> tuple[str, str, str]:
    """Seed an issue with 3.1 delivered, confirmed, and optionally merged into the demand baseline."""
    iss = forge.create_issue(repo, "HydrationDemo", "## 目标\nDemo\n", owner, labels=["loop"])
    issue_ref = iss["ref"]
    expected_base = default_baseline_branch(iss)
    work_branch = default_work_branch(iss, "3.1", 1)
    assert work_branch is not None

    plan_stages = stages or [
        {"id": "3.1", "name": "交付1", "kind": "交付"},
        {"id": "4", "name": "测试", "kind": "测试"},
        {"id": "5", "name": "验收", "kind": "验收"},
    ]

    def _add(rec: dict[str, Any], body: str, *, created_at: str) -> dict[str, Any]:
        rec_full = {"v": 1, "at": created_at, **rec}
        kwargs: dict[str, Any] = {"author": owner}
        if isinstance(forge, FakeForge):
            kwargs["created_at"] = created_at
        c = forge.add_comment(
            issue_ref,
            render_record_comment("HydrationDemo", rec_full, body),
            **kwargs,
        )
        wl.append(issue_ref, c, rec_full)
        return c

    _add(
        {
            "kind": "intake",
            "key": "intake",
            "by": "搭档",
            "stage": "",
            "refs": [],
            "owner": owner,
            "source": "用户",
            "repos": [repo],
            "brought": {"需求说明": "正文"},
        },
        "登记",
        created_at="2026-01-01T00:00:00Z",
    )
    _add(
        {
            "kind": "plan",
            "key": "plan:v1",
            "by": "搭档",
            "stage": "",
            "refs": [],
            "version": 1,
            "tier": "直行",
            "stages": plan_stages,
            "gates": {},
            "confirm": {"确认开工": "关", "合并进基线": "开"},
            "review_limit": 3,
            "retro": False,
        },
        "路线",
        created_at="2026-01-01T00:01:00Z",
    )
    _add(
        {"kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on"},
        "开工",
        created_at="2026-01-01T00:02:00Z",
    )
    wd_3_1 = str(home / "work" / "o+r-1" / "3.1#1" / "o+r")
    _add(
        {
            "kind": "brief",
            "key": "brief:3.1#1",
            "by": "调度",
            "stage": "3.1",
            "attempt": 1,
            "refs": [],
            "title": "HydrationDemo·3.1",
            "session": "阶段",
            "workdir": wd_3_1,
            "done_when": ["C1"],
            "branch": work_branch,
        },
        "简报 3.1",
        created_at="2026-01-01T00:03:00Z",
    )
    _add(
        {
            "kind": "review",
            "key": "review:3.1#1-r1",
            "by": "阶段",
            "stage": "3.1",
            "attempt": 1,
            "refs": ["brief:3.1#1"],
            "round": 1,
            "pass": True,
            "blocking": 0,
        },
        "评审通过",
        created_at="2026-01-01T00:03:30Z",
    )
    _add(
        {
            "kind": "receipt",
            "key": "receipt:3.1#1",
            "by": "阶段",
            "stage": "3.1",
            "attempt": 1,
            "refs": ["brief:3.1#1"],
            "status": "完成",
            "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
        },
        "交付 3.1 完成",
        created_at="2026-01-01T00:04:00Z",
    )
    _add(
        {
            "kind": "stopped",
            "key": "stopped:brief:3.1#1",
            "by": "调度",
            "stage": "3.1",
            "attempt": 1,
            "refs": ["brief:3.1#1", "receipt:3.1#1"],
            "brief": "brief:3.1#1",
            "reason": "已交回",
        },
        "停会话 3.1",
        created_at="2026-01-01T00:04:10Z",
    )
    ask_key = f"ask:合并进基线:3.1#1:{pr_token(pr_id)}:{head[:8]}"
    _add(
        {
            "kind": "ask",
            "key": ask_key,
            "by": "调度",
            "stage": "3.1",
            "attempt": 1,
            "refs": ["receipt:3.1#1"],
            "topic": "合并进基线",
            "pr": pr_id,
            "head": head,
            "options": ["同意", "拒绝"],
            "recommendation": "同意",
        },
        "请求合入基线",
        created_at="2026-01-01T00:04:30Z",
    )
    _add(
        {
            "kind": "confirm",
            "key": f"confirm:{ask_key}",
            "by": "用户",
            "stage": "3.1",
            "attempt": 1,
            "refs": [ask_key],
            "decision": "同意",
            "pr": pr_id,
            "head": head,
        },
        "同意合入",
        created_at="2026-01-01T00:05:00Z",
    )

    if isinstance(forge, FakeForge):
        forge.set_pr(
            issue_ref,
            "3.1#1",
            pr_id=pr_id,
            head=head,
            repo=repo,
            branch=work_branch,
            base_branch=expected_base,
            ci="passed",
            state="open",
        )
        if merge_3_1:
            forge.merge_pr(
                issue_ref,
                "3.1#1",
                repo=repo,
                pr_id=pr_id,
                expected_head=head,
                expected_base_branch=expected_base,
            )
            # Pin deterministic merged_at strictly after confirm comment and before stage 4 brief
            raw = forge._get_issue_raw(issue_ref)
            raw["prs"]["3.1#1"]["merged_at"] = merged_at
            raw["merged_prs"]["3.1#1"]["merged_at"] = merged_at
            forge.save()
    return issue_ref, expected_base, work_branch


def _add_logged_comment(
    forge: Any,
    wl: JsonlWriteLogStore,
    issue_ref: str,
    owner: str,
    rec: dict[str, Any],
    body: str,
    *,
    created_at: str,
) -> dict[str, Any]:
    rec_full = {"v": 1, "at": created_at, **rec}
    kwargs: dict[str, Any] = {"author": owner}
    if isinstance(forge, FakeForge):
        kwargs["created_at"] = created_at
    c = forge.add_comment(
        issue_ref,
        render_record_comment("HydrationDemo", rec_full, body),
        **kwargs,
    )
    wl.append(issue_ref, c, rec_full)
    return c


def _find_record_by_key(issue: dict[str, Any], key: str) -> dict[str, Any] | None:
    for c in reversed(issue.get("comments", [])):
        rec = parse_comment_record(c)
        if isinstance(rec, dict) and rec.get("key") == key:
            return rec
    return None


class TestNonHydratedForgeReceiptAndRuling(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / ".xxn-loop"
        for role in ("搭档", "调度", "巡检"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / "store.json"
        self.config: dict[str, Any] = {"owner": "alice", "repos": ["o/r"]}
        self.inner_forge = FakeForge(self.store_path)
        self.wl = JsonlWriteLogStore(self.home / "write-log.jsonl")
        self.forge = _RealLikeNonHydratedForge(self.inner_forge)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _workdir(self, unit_id: str, attempt: int = 1, *, issue_ref: str = "o/r#1") -> Path:
        raw_iss = self.inner_forge.get_issue(issue_ref)
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            wd_str = default_workdir(raw_iss, unit_id, attempt, repos=["o/r"])
        assert isinstance(wd_str, str)
        wd = Path(wd_str)
        wd.mkdir(parents=True, exist_ok=True)
        return wd

    def _run_receipt(self, *, brief_fq: str, file_path: Path, cwd: Path, forge: Any | None = None) -> tuple[int, str, str]:
        args = argparse.Namespace(
            brief=brief_fq,
            file=str(file_path),
            refs=None,
            design_file=None,
            max_chars=None,
            detail_link=None,
            companion_out=None,
        )
        out_buf, err_buf = io.StringIO(), io.StringIO()
        prev_cwd = os.getcwd()
        try:
            os.chdir(cwd)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                with redirect_stdout(out_buf), redirect_stderr(err_buf):
                    rc = cmd_receipt(
                        args,
                        forge or self.forge,
                        self.config,
                        write_log=self.wl,
                        host_store=self.inner_forge,
                    )
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def _run_ruling(self, *, brief_fq: str, file_path: Path, cwd: Path, forge: Any | None = None) -> tuple[int, str, str]:
        args = argparse.Namespace(brief=brief_fq, file=str(file_path), refs=None)
        out_buf, err_buf = io.StringIO(), io.StringIO()
        prev_cwd = os.getcwd()
        try:
            os.chdir(cwd)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                with redirect_stdout(out_buf), redirect_stderr(err_buf):
                    rc = cmd_ruling(
                        args,
                        forge or self.forge,
                        self.config,
                        write_log=self.wl,
                        host_store=self.inner_forge,
                    )
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_stage_3_2_receipt_not_late_after_3_1_merged_on_non_hydrated_forge(self) -> None:
        stages = [
            {"id": "3.1", "name": "交付1", "kind": "交付"},
            {"id": "3.2", "name": "交付2", "kind": "交付"},
            {"id": "4", "name": "测试", "kind": "测试"},
        ]
        issue_ref, _, _ = _seed_issue_after_3_1(
            self.inner_forge, self.wl, self.home, stages=stages, merge_3_1=True
        )
        wd_3_2 = self._workdir("3.2", 1)
        _add_logged_comment(
            self.inner_forge,
            self.wl,
            issue_ref,
            "alice",
            {
                "kind": "brief",
                "key": "brief:3.2#1",
                "by": "调度",
                "stage": "3.2",
                "attempt": 1,
                "refs": [],
                "title": "HydrationDemo·3.2",
                "session": "阶段",
                "workdir": str(wd_3_2),
                "done_when": ["C1"],
                "branch": "loop/o+r-1/3.2-r1",
            },
            "简报 3.2",
            created_at="2026-01-01T00:06:00Z",
        )
        self.inner_forge.register_session(f"{issue_ref}:brief:3.2#1")

        rc_file = self.root / "receipt-3.2.md"
        rc_file.write_text(
            "---\n"
            "status: 完成\n"
            "checks:\n"
            "  - id: C1\n"
            "    ok: true\n"
            "    evidence: unit green\n"
            "reviews:\n"
            "  - round: 1\n"
            "    pass: true\n"
            "    blocking: 0\n"
            "    summary: lgtm\n"
            "---\n交付 3.2 完成\n",
            encoding="utf-8",
        )

        rc, out, _ = self._run_receipt(brief_fq=f"{issue_ref}:brief:3.2#1", file_path=rc_file, cwd=wd_3_2)
        self.assertEqual(rc, 0)
        self.assertIn("新记", out)
        rec = _find_record_by_key(self.inner_forge.get_issue(issue_ref), "receipt:3.2#1")
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertNotIn("late", rec, f"stage 3.2 receipt must not be marked late: {rec}")

    def test_stage_4_and_stage_5_receipts_not_late_and_loop_next_advances(self) -> None:
        issue_ref, _, _ = _seed_issue_after_3_1(self.inner_forge, self.wl, self.home, merge_3_1=True)
        wd_4 = self._workdir("4", 1)
        _add_logged_comment(
            self.inner_forge,
            self.wl,
            issue_ref,
            "alice",
            {
                "kind": "brief",
                "key": "brief:4#1",
                "by": "调度",
                "stage": "4",
                "attempt": 1,
                "refs": [],
                "title": "HydrationDemo·测试",
                "session": "阶段",
                "workdir": str(wd_4),
                "done_when": ["C1"],
            },
            "简报 4",
            created_at="2026-01-01T00:06:00Z",
        )
        self.inner_forge.register_session(f"{issue_ref}:brief:4#1")

        rc4_file = self.root / "receipt-4.md"
        rc4_file.write_text(
            "---\n"
            "status: 完成\n"
            "result: 通过\n"
            "checks:\n"
            "  - id: C1\n"
            "    ok: true\n"
            "    evidence: all passed\n"
            "---\n测试通过\n",
            encoding="utf-8",
        )

        self.forge.get_pr_calls = 0
        rc, _, _ = self._run_receipt(brief_fq=f"{issue_ref}:brief:4#1", file_path=rc4_file, cwd=wd_4)
        self.assertEqual(rc, 0)
        rec4 = _find_record_by_key(self.inner_forge.get_issue(issue_ref), "receipt:4#1")
        self.assertIsNotNone(rec4)
        assert rec4 is not None
        self.assertNotIn("late", rec4, f"stage 4 receipt must not be marked late: {rec4}")
        # Minimal hydration: initial load + pre-seal recheck + post-write ledger sync (1 merge unit = 3 get_pr calls)
        self.assertLessEqual(self.forge.get_pr_calls, 3)

        # Stop stage 4 session and verify loop_next advances to stage 5 instead of reopening brief:4#2
        _add_logged_comment(
            self.inner_forge,
            self.wl,
            issue_ref,
            "alice",
            {
                "kind": "stopped",
                "key": "stopped:brief:4#1",
                "by": "调度",
                "stage": "4",
                "attempt": 1,
                "refs": ["brief:4#1", "receipt:4#1"],
                "brief": "brief:4#1",
                "reason": "已交回",
            },
            "停会话 4",
            created_at="2026-01-01T00:07:00Z",
        )
        self.inner_forge.terminate_session(f"{issue_ref}:brief:4#1")

        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            issues, inflight, host_sess = collect_eval_inputs(
                self.forge, self.config, issue_ref=issue_ref, write_log=self.wl, host_store=self.inner_forge
            )
        nxt = loop_next(issues, self.config, issue_filter=issue_ref, host_sessions=host_sess, inflight_by_issue=inflight)
        action_keys = [a["key"] for a in nxt["actions"]]
        self.assertTrue(
            any(k.startswith(f"ask:{issue_ref}:ask:入口:5:") or k == f"open:{issue_ref}:5#1" for k in action_keys),
            f"expected loop_next to advance to stage 5, got {action_keys}",
        )
        self.assertNotIn(f"open:{issue_ref}:4#2", action_keys)

        # Stage 5 receipt also lands with late=False
        wd_5 = self._workdir("5", 1)
        _add_logged_comment(
            self.inner_forge,
            self.wl,
            issue_ref,
            "alice",
            {
                "kind": "brief",
                "key": "brief:5#1",
                "by": "调度",
                "stage": "5",
                "attempt": 1,
                "refs": [],
                "title": "HydrationDemo·验收",
                "session": "阶段",
                "workdir": str(wd_5),
                "done_when": ["C1"],
            },
            "简报 5",
            created_at="2026-01-01T00:08:00Z",
        )
        self.inner_forge.register_session(f"{issue_ref}:brief:5#1")
        rc5_file = self.root / "receipt-5.md"
        rc5_file.write_text(
            "---\n"
            "status: 完成\n"
            "checks:\n"
            "  - id: C1\n"
            "    ok: true\n"
            "    evidence: acceptance ready\n"
            "---\n验收通过\n",
            encoding="utf-8",
        )
        rc, _, _ = self._run_receipt(brief_fq=f"{issue_ref}:brief:5#1", file_path=rc5_file, cwd=wd_5)
        self.assertEqual(rc, 0)
        rec5 = _find_record_by_key(self.inner_forge.get_issue(issue_ref), "receipt:5#1")
        self.assertIsNotNone(rec5)
        assert rec5 is not None
        self.assertNotIn("late", rec5, f"stage 5 receipt must not be marked late: {rec5}")

    def test_cmd_ruling_not_late_after_3_1_merged_on_non_hydrated_forge(self) -> None:
        issue_ref, _, _ = _seed_issue_after_3_1(self.inner_forge, self.wl, self.home, merge_3_1=True)
        wd_4 = self._workdir("4", 1)
        _add_logged_comment(
            self.inner_forge,
            self.wl,
            issue_ref,
            "alice",
            {
                "kind": "brief",
                "key": "brief:4#1",
                "by": "调度",
                "stage": "4",
                "attempt": 1,
                "refs": [],
                "title": "HydrationDemo·测试",
                "session": "阶段",
                "workdir": str(wd_4),
                "done_when": ["C1"],
            },
            "简报 4",
            created_at="2026-01-01T00:06:00Z",
        )
        _add_logged_comment(
            self.inner_forge,
            self.wl,
            issue_ref,
            "alice",
            {
                "kind": "problem",
                "key": "problem:P1:1",
                "by": "阶段",
                "stage": "4",
                "attempt": 1,
                "refs": ["brief:4#1"],
                "pid": "P1",
                "triage": "有争议",
                "state": "待修",
                "baseline": "main",
            },
            "争议问题 P1",
            created_at="2026-01-01T00:06:30Z",
        )
        _add_logged_comment(
            self.inner_forge,
            self.wl,
            issue_ref,
            "alice",
            {
                "kind": "receipt",
                "key": "receipt:4#1",
                "by": "阶段",
                "stage": "4",
                "attempt": 1,
                "refs": ["brief:4#1"],
                "status": "完成",
                "result": "有问题",
                "checks": [{"id": "C1", "ok": True, "evidence": "test suite ran; P1 disputed"}],
            },
            "测试有问题",
            created_at="2026-01-01T00:07:00Z",
        )
        _add_logged_comment(
            self.inner_forge,
            self.wl,
            issue_ref,
            "alice",
            {
                "kind": "stopped",
                "key": "stopped:brief:4#1",
                "by": "调度",
                "stage": "4",
                "attempt": 1,
                "refs": ["brief:4#1", "receipt:4#1"],
                "brief": "brief:4#1",
                "reason": "已交回",
            },
            "停会话 4",
            created_at="2026-01-01T00:07:10Z",
        )
        ru_unit = "裁决:problem:P1:1"
        wd_ru = self._workdir(ru_unit, 1)
        _add_logged_comment(
            self.inner_forge,
            self.wl,
            issue_ref,
            "alice",
            {
                "kind": "brief",
                "key": f"brief:{ru_unit}#1",
                "by": "调度",
                "stage": ru_unit,
                "attempt": 1,
                "refs": ["problem:P1:1", "receipt:4#1"],
                "title": "裁决·HydrationDemo·争议-P1",
                "session": "裁决",
                "workdir": str(wd_ru),
                "done_when": ["给出分诊结论"],
            },
            "裁决简报",
            created_at="2026-01-01T00:08:00Z",
        )
        self.inner_forge.register_session(f"{issue_ref}:brief:{ru_unit}#1")

        ru_file = self.root / "ruling.md"
        ru_file.write_text(
            "---\n"
            "outcome: 问题分诊\n"
            "instructions: 修复 P1 并补充回归测试\n"
            "triage:\n"
            "  P1: 修\n"
            "---\nP1 属于真实缺陷，需要修复\n",
            encoding="utf-8",
        )
        self.forge.get_pr_calls = 0
        rc, out, _ = self._run_ruling(brief_fq=f"{issue_ref}:brief:{ru_unit}#1", file_path=ru_file, cwd=wd_ru)
        self.assertEqual(rc, 0)
        self.assertIn("新记", out)
        rec = _find_record_by_key(self.inner_forge.get_issue(issue_ref), f"ruling:{ru_unit}#1")
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertNotIn("late", rec, f"ruling must not be marked late when 3.1 is merged: {rec}")
        # 1 pre-write hydration + 1 post-write ledger sync hydration
        self.assertEqual(self.forge.get_pr_calls, 2)

    def test_receipt_intent_resume_and_inflight_recovery_not_late_on_non_hydrated_forge(self) -> None:
        issue_ref, _, _ = _seed_issue_after_3_1(self.inner_forge, self.wl, self.home, merge_3_1=True)
        wd_4 = self._workdir("4", 1)
        _add_logged_comment(
            self.inner_forge,
            self.wl,
            issue_ref,
            "alice",
            {
                "kind": "brief",
                "key": "brief:4#1",
                "by": "调度",
                "stage": "4",
                "attempt": 1,
                "refs": [],
                "title": "HydrationDemo·测试",
                "session": "阶段",
                "workdir": str(wd_4),
                "done_when": ["C1"],
            },
            "简报 4",
            created_at="2026-01-01T00:06:00Z",
        )
        self.inner_forge.register_session(f"{issue_ref}:brief:4#1")

        rc4_file = self.root / "receipt-4-problems.md"
        rc4_file.write_text(
            "---\n"
            "status: 完成\n"
            "result: 有问题\n"
            "checks:\n"
            "  - id: C1\n"
            "    ok: true\n"
            "    evidence: test suite ran; found P1\n"
            "problems:\n"
            "  - pid: P1\n"
            "    triage: 修\n"
            "    state: 待修\n"
            "    baseline: main\n"
            "    repro: step 1\n"
            "---\n发现问题 P1\n",
            encoding="utf-8",
        )

        # Fail before sending the terminal receipt comment (after problem:P1:1 already landed)
        orig_add = self.inner_forge.add_comment
        add_calls = {"n": 0}

        def _fail_second_add(*a: Any, **kw: Any) -> dict[str, Any]:
            add_calls["n"] += 1
            if add_calls["n"] == 2:
                raise ForgeNetworkError("injected connect drop before receipt POST", sent=False)
            return orig_add(*a, **kw)

        with mock.patch.object(self.inner_forge, "add_comment", side_effect=_fail_second_add):
            with self.assertRaises(CommitStageError) as ctx_err:
                self._run_receipt(brief_fq=f"{issue_ref}:brief:4#1", file_path=rc4_file, cwd=wd_4)
        self.assertEqual(ctx_err.exception.stage, "B")
        self.assertEqual(len(ctx_err.exception.landed_comment_ids), 1)

        intent_store = ReceiptIntentStore(fallback_dir=self.home)
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            pending = intent_store.load(f"{issue_ref}:brief:4#1")
        self.assertIsNotNone(pending)
        assert pending is not None
        self.assertFalse(pending.get("is_late"))

        # Mid-crash: collect_eval_inputs -> evaluate_trusted_inflight must trust the in-flight intent
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            issues, inflight, host_sess = collect_eval_inputs(
                self.forge, self.config, issue_ref=issue_ref, write_log=self.wl, host_store=self.inner_forge
            )
        self.assertIn("brief:4#1", inflight[issue_ref]["inflight_briefs"])
        nxt_mid = loop_next(issues, self.config, issue_filter=issue_ref, host_sessions=host_sess, inflight_by_issue=inflight)
        self.assertFalse(any(a["key"].startswith(f"stop:{issue_ref}:4#1") for a in nxt_mid["actions"]))

        # Resume cmd_receipt: must converge with late=False and NOT abort_with_stop_trigger
        rc, out, _ = self._run_receipt(brief_fq=f"{issue_ref}:brief:4#1", file_path=rc4_file, cwd=wd_4)
        self.assertEqual(rc, 0)
        self.assertIn("新记", out)
        rec4 = _find_record_by_key(self.inner_forge.get_issue(issue_ref), "receipt:4#1")
        self.assertIsNotNone(rec4)
        assert rec4 is not None
        self.assertNotIn("late", rec4, f"resumed stage 4 receipt must not be marked late: {rec4}")
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            self.assertIsNone(intent_store.load(f"{issue_ref}:brief:4#1"))

        # Residual intent cleanup path (receipt.py:151 pre_folded): re-seed committed intent and verify zero-POST cleanup
        committed_intent = dict(pending)
        rc4_cid = next(
            int(c["id"])
            for c in self.inner_forge.get_issue(issue_ref)["comments"]
            if (parse_comment_record(c) or {}).get("key") == "receipt:4#1"
        )
        committed_intent["items"] = dict(pending["items"])
        committed_intent["items"]["receipt:4#1"] = {
            "state": "committed",
            "attempted_at": "2026-01-01T00:06:10Z",
            "comment_id": rc4_cid,
            "resend_of": None,
        }
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            intent_store.save(committed_intent)
        before_count = len(self.inner_forge.get_issue(issue_ref)["comments"])
        rc_clean, out_clean, _ = self._run_receipt(brief_fq=f"{issue_ref}:brief:4#1", file_path=rc4_file, cwd=wd_4)
        self.assertEqual(rc_clean, 0)
        self.assertIn("已恢复", out_clean)
        self.assertEqual(len(self.inner_forge.get_issue(issue_ref)["comments"]), before_count)
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            self.assertIsNone(intent_store.load(f"{issue_ref}:brief:4#1"))

    def test_negative_truly_late_receipt_and_ruling_still_marked_late_true(self) -> None:
        # 3.1 NOT merged yet -> stage 4 receipt and ruling are genuinely non-current and MUST be late=True
        issue_ref, _, _ = _seed_issue_after_3_1(self.inner_forge, self.wl, self.home, merge_3_1=False)
        wd_4 = self._workdir("4", 1)
        _add_logged_comment(
            self.inner_forge,
            self.wl,
            issue_ref,
            "alice",
            {
                "kind": "brief",
                "key": "brief:4#1",
                "by": "调度",
                "stage": "4",
                "attempt": 1,
                "refs": [],
                "title": "HydrationDemo·测试",
                "session": "阶段",
                "workdir": str(wd_4),
                "done_when": ["C1"],
            },
            "简报 4",
            created_at="2026-01-01T00:06:00Z",
        )
        rc4_file = self.root / "receipt-4-late.md"
        rc4_file.write_text(
            "---\n"
            "status: 完成\n"
            "result: 通过\n"
            "checks:\n"
            "  - id: C1\n"
            "    ok: true\n"
            "    evidence: stale\n"
            "---\n过期回执\n",
            encoding="utf-8",
        )
        rc, _, _ = self._run_receipt(brief_fq=f"{issue_ref}:brief:4#1", file_path=rc4_file, cwd=wd_4)
        self.assertEqual(rc, 0)
        rec4 = _find_record_by_key(self.inner_forge.get_issue(issue_ref), "receipt:4#1")
        self.assertIsNotNone(rec4)
        assert rec4 is not None
        self.assertTrue(rec4.get("late") is True, f"non-current stage 4 receipt must be late=True: {rec4}")

        # Truly stale ruling when 3.1 is not merged must also be marked late=True
        ru_unit = "裁决:problem:P1:1"
        wd_ru = self._workdir(ru_unit, 1)
        _add_logged_comment(
            self.inner_forge,
            self.wl,
            issue_ref,
            "alice",
            {
                "kind": "problem",
                "key": "problem:P1:1",
                "by": "搭档",
                "stage": "",
                "refs": [],
                "pid": "P1",
                "triage": "修",
                "state": "待修",
                "baseline": "main",
            },
            "争议问题 P1",
            created_at="2026-01-01T00:06:20Z",
        )
        _add_logged_comment(
            self.inner_forge,
            self.wl,
            issue_ref,
            "alice",
            {
                "kind": "brief",
                "key": f"brief:{ru_unit}#1",
                "by": "调度",
                "stage": ru_unit,
                "attempt": 1,
                "refs": ["problem:P1:1"],
                "title": "裁决·HydrationDemo·争议-P1",
                "session": "裁决",
                "workdir": str(wd_ru),
                "done_when": ["给出分诊结论"],
            },
            "裁决简报",
            created_at="2026-01-01T00:07:00Z",
        )
        ru_file = self.root / "ruling-late.md"
        ru_file.write_text(
            "---\n"
            "outcome: 问题分诊\n"
            "instructions: 修复 P1\n"
            "triage:\n"
            "  P1: 修\n"
            "---\n过期裁决\n",
            encoding="utf-8",
        )
        rc, _, _ = self._run_ruling(brief_fq=f"{issue_ref}:brief:{ru_unit}#1", file_path=ru_file, cwd=wd_ru)
        self.assertEqual(rc, 0)
        rec_ru = _find_record_by_key(self.inner_forge.get_issue(issue_ref), f"ruling:{ru_unit}#1")
        self.assertIsNotNone(rec_ru)
        assert rec_ru is not None
        self.assertTrue(rec_ru.get("late") is True, f"non-current ruling must be late=True: {rec_ru}")

    def test_cmd_where_reports_stage_4_after_3_1_merged_on_non_hydrated_forge(self) -> None:
        issue_ref, _, _ = _seed_issue_after_3_1(self.inner_forge, self.wl, self.home, merge_3_1=True)
        out_buf = io.StringIO()
        prev_cwd = os.getcwd()
        try:
            os.chdir(self.home / "roles" / "搭档")
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                with redirect_stdout(out_buf):
                    rc = cmd_where(argparse.Namespace(issue=issue_ref), self.forge, self.config, write_log=self.wl)
        finally:
            os.chdir(prev_cwd)
        self.assertEqual(rc, 0)
        data = json.loads(out_buf.getvalue())
        self.assertEqual(data["current_stage"], "4")


class TestRealAdaptersGitHubAndGitLabHydration(unittest.TestCase):
    """End-to-end offline tests using real `GitHubForge` and `GitLabForge` (`self_hydrated_prs=False`)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / ".xxn-loop"
        for role in ("搭档", "调度", "巡检"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.wl = JsonlWriteLogStore(self.home / "write-log.jsonl")
        self.config: dict[str, Any] = {"owner": "alice", "repos": ["o/r"]}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_stage4_receipt_on_real_forge(
        self,
        forge: Any,
        *,
        issue_ref: str,
        wd_4: Path,
        label: str,
    ) -> None:
        self.assertIs(getattr(forge, "self_hydrated_prs", None), False)
        raw_iss = forge.get_issue(issue_ref)
        self.assertEqual(raw_iss.get("prs"), {})
        self.assertEqual(raw_iss.get("merged_prs"), {})

        rc4_file = self.root / f"receipt-4-{label}.md"
        rc4_file.write_text(
            "---\n"
            "status: 完成\n"
            "result: 通过\n"
            "checks:\n"
            "  - id: C1\n"
            "    ok: true\n"
            "    evidence: real adapter green\n"
            "---\n测试通过\n",
            encoding="utf-8",
        )
        args = argparse.Namespace(
            brief=f"{issue_ref}:brief:4#1",
            file=str(rc4_file),
            refs=None,
            design_file=None,
            max_chars=None,
            detail_link=None,
            companion_out=None,
        )
        out_buf = io.StringIO()
        prev_cwd = os.getcwd()
        try:
            os.chdir(wd_4)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                with redirect_stdout(out_buf):
                    rc = cmd_receipt(args, forge, self.config, write_log=self.wl)
        finally:
            os.chdir(prev_cwd)
        self.assertEqual(rc, 0)
        rec4 = _find_record_by_key(forge.get_issue(issue_ref), "receipt:4#1")
        self.assertIsNotNone(rec4)
        assert rec4 is not None
        self.assertNotIn("late", rec4, f"{label} stage 4 receipt must not be marked late: {rec4}")

    def test_real_github_forge_stage4_receipt_not_late(self) -> None:
        server = MockGitHubServer(active_login="alice")
        forge = GitHubForge(runner=server)
        head = "b" * 40
        pr_id = "o/r#31"
        issue_ref, expected_base, work_branch = _seed_issue_after_3_1(
            forge, self.wl, self.home, pr_id=pr_id, head=head, merge_3_1=True
        )
        server.seed_pr(
            "o/r",
            number=31,
            head=head,
            head_branch=work_branch,
            base_branch=expected_base,
            state="merged",
            required_ci={"build": "success"},
        )
        # Ensure merged_at is strictly after confirm comment created_at and before stage 4 brief
        server.prs["o/r"][31]["merged_at"] = "2026-12-06T12:00:05Z"
        for c in server.comments[("o/r", 1)]:
            c["created_at"] = "2026-12-06T11:00:00Z"

        wd_4 = self.home / "work" / "o+r-1" / "4#1" / "o+r"
        wd_4.mkdir(parents=True, exist_ok=True)
        c4 = _add_logged_comment(
            forge,
            self.wl,
            issue_ref,
            "alice",
            {
                "kind": "brief",
                "key": "brief:4#1",
                "by": "调度",
                "stage": "4",
                "attempt": 1,
                "refs": [],
                "title": "HydrationDemo·测试",
                "session": "阶段",
                "workdir": str(wd_4),
                "done_when": ["C1"],
            },
            "简报 4",
            created_at="2026-12-06T12:05:00Z",
        )
        for c in server.comments[("o/r", 1)]:
            if c["id"] == c4["id"]:
                c["created_at"] = "2026-12-06T12:05:00Z"

        self._run_stage4_receipt_on_real_forge(forge, issue_ref=issue_ref, wd_4=wd_4, label="github")

    def test_real_gitlab_forge_stage4_receipt_not_late(self) -> None:
        server = _OfflineGitLabServer(auth_user="alice")
        forge = GitLabForge(
            host="gitlab.example.com",
            scheme="https",
            owner="alice",
            runner=server.runner,
            base_env={},
            retry_sleep=lambda _: None,
        )
        head = "c" * 40
        pr_id = "o/r!31"
        issue_ref, expected_base, work_branch = _seed_issue_after_3_1(
            forge, self.wl, self.home, pr_id=pr_id, head=head, merge_3_1=True
        )
        server.seed_mr(
            "o/r",
            number=31,
            head=head,
            head_branch=work_branch,
            base_branch=expected_base,
            state="merged",
            required_ci={"build": "success"},
        )
        server.mrs["o/r"][31]["merged_at"] = "2026-12-06T12:00:05Z"
        for n in server.notes[("o/r", 1)]:
            n["created_at"] = "2026-12-06T11:00:00Z"

        wd_4 = self.home / "work" / "o+r-1" / "4#1" / "o+r"
        wd_4.mkdir(parents=True, exist_ok=True)
        c4 = _add_logged_comment(
            forge,
            self.wl,
            issue_ref,
            "alice",
            {
                "kind": "brief",
                "key": "brief:4#1",
                "by": "调度",
                "stage": "4",
                "attempt": 1,
                "refs": [],
                "title": "HydrationDemo·测试",
                "session": "阶段",
                "workdir": str(wd_4),
                "done_when": ["C1"],
            },
            "简报 4",
            created_at="2026-12-06T12:05:00Z",
        )
        for n in server.notes[("o/r", 1)]:
            if n["id"] == c4["id"]:
                n["created_at"] = "2026-12-06T12:05:00Z"

        self._run_stage4_receipt_on_real_forge(forge, issue_ref=issue_ref, wd_4=wd_4, label="gitlab")


class TestStaticPrHydrationContract(unittest.TestCase):
    """Lightweight AST contract guard preventing unhydrated `fold_issue` / `fold_issue_for_command` regressions."""

    # Pure engine / internal plumbing helpers whose callers are responsible for hydration
    ALLOWED_INTERNAL_DIRECT_FOLD: frozenset[tuple[str, str]] = frozenset(
        {
            ("action_recheck.py", "fold_issue_for_command"),
            ("engine/evaluate.py", "evaluate_all_issues"),
            ("pr_hydration.py", "_resolve_hydration_fold"),
            ("receipt_intent.py", "evaluate_trusted_inflight"),
            ("reconcile.py", "reconcile_issue_with_state"),
        }
    )

    # Functions that intentionally use comment-only `fold_issue_for_command` and MUST NOT read PR/stage state
    ALLOWED_COMMENT_ONLY_FOLD_FOR_CMD: frozenset[tuple[str, str]] = frozenset(
        {
            ("action_recheck.py", "hydrate_and_fold_issue"),
            ("action_recheck.py", "_resolve_fq_record"),
            ("commands_partner.py", "cmd_record"),
            ("commands_partner.py", "cmd_reask"),
            ("commands_partner.py", "cmd_ask_downgrade"),
            ("commands_partner.py", "cmd_design"),
            ("commands_query.py", "cmd_sync"),
            ("commands_retro.py", "cmd_retro_metrics"),
            ("commands_retro.py", "cmd_retro_redact"),
            ("commands_session.py", "cmd_brief"),
            ("retro_metrics.py", "collect_issue_retro_metrics"),
            ("retro_preflight.py", "_load_loop_vocab_for_sources"),
            ("write_ops.py", "record_entry"),
        }
    )

    PR_DEPENDENT_HELPERS: frozenset[str] = frozenset(
        {
            "_is_late_before_delivery",
            "has_stop_trigger_before_delivery",
            "running_session_stop_reason",
            "current_stage_obj",
            "evaluate_issue",
            "check_d1_completion_conditions",
        }
    )

    @staticmethod
    def _call_name(node: ast.Call) -> str | None:
        if isinstance(node.func, ast.Name):
            return node.func.id
        if isinstance(node.func, ast.Attribute):
            return node.func.attr
        return None

    def _walk_functions(self) -> list[tuple[str, str, ast.FunctionDef]]:
        pkg_root = SRC_DIR / "xxn_lite_loop"
        out: list[tuple[str, str, ast.FunctionDef]] = []
        for path in sorted(pkg_root.rglob("*.py")):
            rel = path.relative_to(pkg_root).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

            def _visit_node(node: ast.AST, prefix: str = "") -> None:
                for child in ast.iter_child_nodes(node):
                    if isinstance(child, ast.FunctionDef):
                        qname = f"{prefix}.{child.name}" if prefix else child.name
                        out.append((rel, qname, child))
                        _visit_node(child, qname)
                    elif isinstance(child, ast.ClassDef):
                        c_prefix = f"{prefix}.{child.name}" if prefix else child.name
                        _visit_node(child, c_prefix)
                    else:
                        _visit_node(child, prefix)

            _visit_node(tree)
        return out

    @staticmethod
    def _direct_calls_in_func(fn: ast.FunctionDef) -> set[str]:
        """Collect call names directly inside `fn` (excluding nested FunctionDef bodies)."""
        names: set[str] = set()

        def _scan(node: ast.AST) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                if isinstance(child, ast.Call):
                    cname = TestStaticPrHydrationContract._call_name(child)
                    if cname:
                        names.add(cname)
                _scan(child)

        _scan(fn)
        return names

    def test_every_direct_fold_issue_is_hydrated_or_whitelisted_internal(self) -> None:
        violations: list[str] = []
        for rel, qname, fn in self._walk_functions():
            calls = self._direct_calls_in_func(fn)
            if "fold_issue" not in calls:
                continue
            if (rel, qname) in self.ALLOWED_INTERNAL_DIRECT_FOLD:
                continue
            if "hydrate_issue_prs" not in calls:
                violations.append(f"{rel}:{qname} calls fold_issue() without hydrate_issue_prs()")
        self.assertEqual(violations, [], "\n".join(violations))

    def test_comment_only_fold_issue_for_command_callers_never_invoke_pr_dependent_helpers(self) -> None:
        violations: list[str] = []
        for rel, qname, fn in self._walk_functions():
            calls = self._direct_calls_in_func(fn)
            if "fold_issue_for_command" not in calls:
                continue
            if (rel, qname) not in self.ALLOWED_COMMENT_ONLY_FOLD_FOR_CMD:
                violations.append(
                    f"{rel}:{qname} calls unhydrated fold_issue_for_command() outside explicit comment-only whitelist"
                )
                continue
            if (rel, qname) == ("action_recheck.py", "hydrate_and_fold_issue"):
                continue
            unhydrated_vars: set[str] = set()
            for node in ast.walk(fn):
                if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                    if self._call_name(node.value) == "fold_issue_for_command":
                        for tgt in node.targets:
                            if isinstance(tgt, ast.Name):
                                unhydrated_vars.add(tgt.id)
                elif isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Call):
                    if self._call_name(node.value) == "fold_issue_for_command" and isinstance(node.target, ast.Name):
                        unhydrated_vars.add(node.target.id)
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and self._call_name(node) in self.PR_DEPENDENT_HELPERS:
                    arg_names = {
                        a.id for a in (*node.args, *(kw.value for kw in node.keywords)) if isinstance(a, ast.Name)
                    }
                    tainted = sorted(arg_names & unhydrated_vars)
                    if tainted:
                        violations.append(
                            f"{rel}:{qname} passes unhydrated fold_issue_for_command result {tainted} to {self._call_name(node)}()"
                        )
        self.assertEqual(violations, [], "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
