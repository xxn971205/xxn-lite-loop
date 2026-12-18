"""Unit tests for PR 2A: 5.11 retro_metrics, retro_report, and shared ALLOW_NO_CI_DETAIL_MARKER."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from xxn_lite_loop.forge import ALLOW_NO_CI_DETAIL_MARKER, ForgeNetworkError, HostSessionSnapshot  # noqa: E402
from xxn_lite_loop.forge_github import evaluate_github_ci  # noqa: E402
from xxn_lite_loop.forge_gitlab import evaluate_gitlab_ci  # noqa: E402
from xxn_lite_loop.retro_metrics import (  # noqa: E402
    CI_FIRST_PASS_SCOPE,
    NOT_PROVIDED,
    aggregate_retro_metrics,
    collect_issue_retro_metrics,
)
from xxn_lite_loop.retro_report import (  # noqa: E402
    load_retro_report,
    parse_retro_report_text,
    validate_retro_report,
)
from xxn_lite_loop.schema import pr_token, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import comment_semantic_hash, content_digest  # noqa: E402


def _add_rec(
    forge: FakeForge,
    issue_ref: str,
    record: dict[str, Any],
    *,
    author: str = "alice",
    human: str = "测试记录",
) -> dict[str, Any]:
    body = render_record_comment("测试需求", record, human)
    return forge.add_comment(issue_ref, body, author=author, created_at=record.get("at"))


def _base_issue_with_intake_and_plan(
    forge: FakeForge, repo: str = "team/api", title: str = "订单导出", *,
    delivery_stages: list[dict[str, str]] | None = None,
) -> str:
    created = forge.create_issue(repo=repo, title=title, body="init", assignee="alice", labels=["loop"])
    ref = created["ref"]
    _add_rec(
        forge,
        ref,
        {
            "v": 1,
            "kind": "intake",
            "key": "intake",
            "by": "搭档",
            "at": "2026-12-01T00:00:00+00:00",
            "owner": "alice",
            "source": "用户",
            "repos": [repo],
            "brought": ["一句话"],
        },
    )
    _add_rec(
        forge,
        ref,
        {
            "v": 1,
            "kind": "design",
            "key": "design:v1",
            "by": "搭档",
            "at": "2026-12-01T00:02:00+00:00",
            "version": 1,
            "hash": "a" * 64,
            "design_hash": "a" * 64,
            "te_hash": "b" * 64,
            "origin": "现成",
            "missing": [],
        },
    )
    _add_rec(
        forge,
        ref,
        {
            "v": 1,
            "kind": "plan",
            "key": "plan:v1",
            "by": "搭档",
            "at": "2026-12-01T00:05:00+00:00",
            "version": 1,
            "tier": "定型",
            "stages": [
                *(delivery_stages or [{"id": "3.1", "name": "核心接口"}]),
                {"id": "4", "name": "环境验证"},
                {"id": "5", "name": "上线准备"},
            ],
            "gates": {
                "进入需求规划": "自动",
                "进入阶段交付": "自动",
                "进入环境验证": "自动",
                "进入上线准备": "自动",
            },
            "confirm": {
                "承接": "关",
                "需求设计": "关",
                "测试期望": "关",
                "确认开工": "关",
                "合并进基线": "关",
                "合并主分支": "开",
            },
            "retro": True,
        },
    )
    return ref


class TestAllowNoCiDetailMarkerParity(unittest.TestCase):
    def test_github_and_gitlab_emit_shared_marker_when_allow_no_ci_passes(self) -> None:
        gh_ok, gh_reason, gh_detail = evaluate_github_ci(
            "o/r#1", [], [], required_checks=(), allow_no_ci=True
        )
        self.assertTrue(gh_ok)
        self.assertIsNone(gh_reason)
        self.assertIn(ALLOW_NO_CI_DETAIL_MARKER, gh_detail)

        gl_ok, gl_reason, gl_detail = evaluate_gitlab_ci(
            pr_id="g/r!1",
            head_sha="a" * 40,
            head_pipeline=None,
            jobs=[],
            required_ci=(),
            allow_no_ci=True,
            base_branch_protected=False,
        )
        self.assertTrue(gl_ok)
        self.assertIsNone(gl_reason)
        self.assertIn(ALLOW_NO_CI_DETAIL_MARKER, gl_detail)

    def test_real_ci_pass_does_not_contain_allow_no_ci_marker(self) -> None:
        gh_ok, _, gh_detail = evaluate_github_ci(
            "o/r#2",
            [{"id": 1, "name": "ci", "status": "completed", "conclusion": "success", "app": {"id": 1}}],
            [],
            allow_no_ci=True,
        )
        self.assertTrue(gh_ok)
        self.assertNotIn(ALLOW_NO_CI_DETAIL_MARKER, gh_detail)

        gl_ok, _, gl_detail = evaluate_gitlab_ci(
            pr_id="g/r!2",
            head_sha="b" * 40,
            head_pipeline={"id": 10, "sha": "b" * 40, "status": "success", "source": "merge_request_event"},
            jobs=[{"id": 1, "name": "pytest", "status": "success"}],
            allow_no_ci=True,
            base_branch_protected=False,
        )
        self.assertTrue(gl_ok)
        self.assertNotIn(ALLOW_NO_CI_DETAIL_MARKER, gl_detail)


class _AllowNoCiForgeWrapper:
    """Read-only wrapper that delegates to FakeForge but returns allow_no_ci pass detail for a target PR."""

    def __init__(self, inner: FakeForge, allow_no_ci_units: set[str]) -> None:
        self._inner = inner
        self._allow_no_ci_units = allow_no_ci_units
        self.read_only = False

    def get_issue(self, issue_ref: str) -> dict[str, Any]:
        return self._inner.get_issue(issue_ref)

    def get_pr(self, issue_ref: str, ua_key: str, **kwargs: Any) -> dict[str, Any] | None:
        return self._inner.get_pr(issue_ref, ua_key, **kwargs)

    def find_prs(self, repo: str, **kwargs: Any) -> list[dict[str, Any]]:
        return self._inner.find_prs(repo, **kwargs)

    def check_pr_required_ci(self, issue_ref: str, ua_key: str, **kwargs: Any) -> tuple[bool, str | None, str]:
        if ua_key in self._allow_no_ci_units:
            return True, None, f"{ua_key} 无 CI 流水线（已显式允许 {ALLOW_NO_CI_DETAIL_MARKER}）"
        return self._inner.check_pr_required_ci(issue_ref, ua_key, **kwargs)

    def query_sessions(self) -> HostSessionSnapshot:
        return self._inner.query_sessions()


class TestRetroMetricsCollection(unittest.TestCase):
    def test_ci_first_pass_modes_and_conservative_attempt_ge_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "store.json"
            forge = FakeForge(store_path)
            cfg = {"owner": "alice", "repos": ["team/api"]}

            # 1) Real CI pipeline first pass
            ref1 = _base_issue_with_intake_and_plan(forge, title="真实流水线首过")
            _add_rec(
                forge,
                ref1,
                {
                    "v": 1,
                    "kind": "brief",
                    "key": "brief:3.1#1",
                    "by": "调度",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-01T01:00:00+00:00",
                    "title": "3.1",
                    "session": "阶段",
                    "done_when": ["done"],
                    "branch": "loopwork/team+api-1-3.1-r1",
                },
            )
            _add_rec(
                forge,
                ref1,
                {
                    "v": 1,
                    "kind": "receipt",
                    "key": "receipt:3.1#1",
                    "by": "阶段",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-01T02:00:00+00:00",
                    "status": "完成",
                    "checks": [{"id": "C1", "ok": True, "evidence": "pytest ok"}],
                },
            )
            forge.set_pr(
                ref1,
                "3.1#1",
                pr_id="team/api#101",
                repo="team/api",
                branch="loopwork/team+api-1-3.1-r1",
                head="11111111aaaa",
                state="merged",
                required_ci={"pytest": "pass"},
            )
            m1 = collect_issue_retro_metrics(forge, cfg, ref1)
            ci1 = m1["quality_defects"]["ci_first_pass"]
            self.assertEqual(ci1["scope"], CI_FIRST_PASS_SCOPE)
            self.assertEqual(ci1["passed"], 1)
            self.assertEqual(ci1["total"], 1)
            self.assertEqual(ci1["rate"], 1.0)
            self.assertEqual(m1["quality_defects"]["checks_first_pass"]["rate"], 1.0)

            # 2) allow_no_ci without pipeline -> NOT_PROVIDED (not counted as passed)
            wrapper = _AllowNoCiForgeWrapper(forge, allow_no_ci_units={"3.1#1"})
            m1_no_ci = collect_issue_retro_metrics(wrapper, cfg, ref1, hydrate=False)
            ci_no_ci = m1_no_ci["quality_defects"]["ci_first_pass"]
            self.assertEqual(ci_no_ci["passed"], 0)
            self.assertEqual(ci_no_ci["total"], 0)
            self.assertEqual(ci_no_ci["rate"], NOT_PROVIDED)
            self.assertIn("3.1", ci_no_ci["unevidenced_units"])

            # 3) Attempt 1 checks pass but ledger merge failed with "CI 不过"
            ref2 = _base_issue_with_intake_and_plan(forge, title="首轮CI失败")
            _add_rec(
                forge,
                ref2,
                {
                    "v": 1,
                    "kind": "brief",
                    "key": "brief:3.1#1",
                    "by": "调度",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-01T01:00:00+00:00",
                    "title": "3.1",
                    "session": "阶段",
                    "done_when": ["done"],
                },
            )
            _add_rec(
                forge,
                ref2,
                {
                    "v": 1,
                    "kind": "receipt",
                    "key": "receipt:3.1#1",
                    "by": "阶段",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-01T02:00:00+00:00",
                    "status": "完成",
                    "checks": [{"id": "C1", "ok": True, "evidence": "pytest ok"}],
                },
            )
            _add_rec(
                forge,
                ref2,
                {
                    "v": 1,
                    "kind": "merge",
                    "key": "merge:3.1#1:失败",
                    "by": "调度",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-01T02:10:00+00:00",
                    "unit": "3.1",
                    "pr": "team/api#201",
                    "reason": "CI 不过",
                },
            )
            m2 = collect_issue_retro_metrics(forge, cfg, ref2)
            self.assertEqual(m2["quality_defects"]["checks_first_pass"]["rate"], 1.0)
            self.assertEqual(m2["quality_defects"]["ci_first_pass"]["passed"], 0)
            self.assertEqual(m2["quality_defects"]["ci_first_pass"]["total"], 1)
            self.assertEqual(m2["quality_defects"]["ci_first_pass"]["rate"], 0.0)

            # 4) Conservative attempt >= 2 rule (R4 Note #2): attempt 2 shares/overwrites PR with green CI -> NOT_PROVIDED
            ref3 = _base_issue_with_intake_and_plan(forge, title="二轮覆盖PR保守无证据")
            for att_n, ts in ((1, "01"), (2, "03")):
                _add_rec(
                    forge,
                    ref3,
                    {
                        "v": 1,
                        "kind": "brief",
                        "key": f"brief:3.1#{att_n}",
                        "by": "调度",
                        "stage": "3.1",
                        "attempt": att_n,
                        "at": f"2026-12-01T{ts}:00:00+00:00",
                        "title": "3.1",
                        "session": "阶段",
                        "done_when": ["done"],
                        "branch": "loopwork/team+api-3-3.1-r1",
                    },
                )
            forge.set_pr(
                ref3,
                "3.1#1",
                pr_id="team/api#301",
                repo="team/api",
                branch="loopwork/team+api-3-3.1-r1",
                head="33333333cccc",
                state="merged",
                required_ci={"pytest": "pass"},
            )
            forge.set_pr(
                ref3,
                "3.1#2",
                pr_id="team/api#301",
                repo="team/api",
                branch="loopwork/team+api-3-3.1-r1",
                head="33333333cccc",
                state="merged",
                required_ci={"pytest": "pass"},
            )
            m3 = collect_issue_retro_metrics(forge, cfg, ref3)
            self.assertEqual(m3["quality_defects"]["ci_first_pass"]["rate"], NOT_PROVIDED)
            self.assertIn("3.1", m3["quality_defects"]["ci_first_pass"]["unevidenced_units"])

    def test_four_dimensions_void_exclusion_stage5_escape_waits_patrol_and_host_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "store.json"
            forge = FakeForge(store_path)
            cfg = {"owner": "alice", "repos": ["team/api"]}
            ref = _base_issue_with_intake_and_plan(forge, title="全维指标验证")

            # Brief 3.1#1, #2, #3 (reopen = 2 -> in reopen_ge_2_units)
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "brief",
                    "key": "brief:3.1#1",
                    "by": "调度",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-01T01:00:00+00:00",
                    "title": "3.1",
                    "session": "阶段",
                    "done_when": ["done"],
                },
            )
            # Valid review round 1 fails with 2 blocking; voided bogus review with 99 blocking must be excluded
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "review",
                    "key": "review:3.1#1-r1",
                    "by": "阶段",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-01T01:30:00+00:00",
                    "round": 1,
                    "pass": False,
                    "blocking": 2,
                },
            )
            bogus_rev = _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "review",
                    "key": "review:3.1#1-r2",
                    "by": "阶段",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-01T01:40:00+00:00",
                    "round": 2,
                    "pass": False,
                    "blocking": 99,
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "void",
                    "key": f"void:{bogus_rev['id']}",
                    "by": "搭档",
                    "at": "2026-12-01T01:45:00+00:00",
                    "comment": bogus_rev["id"],
                    "reason": "误写评审",
                },
            )
            # Patrol 1: followed by normal delivery stop -> MUST NOT count as effective
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "patrol",
                    "key": "patrol:3.1#1:1",
                    "by": "巡检",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-01T01:50:00+00:00",
                    "finding": "偏离",
                    "target": "brief:3.1#1",
                    "evidence": "疑似慢",
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "receipt",
                    "key": "receipt:3.1#1",
                    "by": "阶段",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-01T02:00:00+00:00",
                    "status": "卡住",
                    "reason": "卡住",
                    "checks": [{"id": "C1", "ok": False, "evidence": "fail"}],
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "stopped",
                    "key": "stopped:brief:3.1#1",
                    "by": "调度",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-01T02:05:00+00:00",
                    "brief": "brief:3.1#1",
                    "reason": "会话已交回，先结束宿主会话再推进",
                    "refs": ["brief:3.1#1", "receipt:3.1#1"],
                },
            )
            # Brief 3.1#2 + Patrol 2 (context too long) -> abnormal stop citing patrol -> effective & handover=1 & wasted
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "brief",
                    "key": "brief:3.1#2",
                    "by": "调度",
                    "stage": "3.1",
                    "attempt": 2,
                    "at": "2026-12-01T03:00:00+00:00",
                    "title": "3.1#2",
                    "session": "阶段",
                    "done_when": ["done"],
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "patrol",
                    "key": "patrol:3.1#2:1",
                    "by": "巡检",
                    "stage": "3.1",
                    "attempt": 2,
                    "at": "2026-12-01T03:30:00+00:00",
                    "finding": "上下文过长",
                    "target": "brief:3.1#2",
                    "evidence": "ctx 85%",
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "stopped",
                    "key": "stopped:brief:3.1#2",
                    "by": "调度",
                    "stage": "3.1",
                    "attempt": 2,
                    "at": "2026-12-01T03:35:00+00:00",
                    "brief": "brief:3.1#2",
                    "reason": "上下文过长，结束旧会话",
                    "refs": ["brief:3.1#2", "patrol:3.1#2:1"],
                },
            )
            # Brief 3.1#3 succeeds, passes review, and merges into baseline
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "brief",
                    "key": "brief:3.1#3",
                    "by": "调度",
                    "stage": "3.1",
                    "attempt": 3,
                    "at": "2026-12-01T04:00:00+00:00",
                    "title": "3.1#3",
                    "session": "阶段",
                    "done_when": ["done"],
                    "branch": "loopwork/team+api-1-3.1-r1",
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "review",
                    "key": "review:3.1#3-r1",
                    "by": "阶段",
                    "stage": "3.1",
                    "attempt": 3,
                    "at": "2026-12-01T04:40:00+00:00",
                    "round": 1,
                    "pass": True,
                    "blocking": 0,
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "receipt",
                    "key": "receipt:3.1#3",
                    "by": "阶段",
                    "stage": "3.1",
                    "attempt": 3,
                    "at": "2026-12-01T05:00:00+00:00",
                    "status": "完成",
                    "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "stopped",
                    "key": "stopped:brief:3.1#3",
                    "by": "调度",
                    "stage": "3.1",
                    "attempt": 3,
                    "at": "2026-12-01T05:05:00+00:00",
                    "brief": "brief:3.1#3",
                    "reason": "会话已交回，先结束宿主会话再推进",
                    "refs": ["brief:3.1#3", "receipt:3.1#3"],
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "confirm",
                    "key": f"confirm:自动:合并进基线:3.1#3:{pr_token('team/api#401')}:44444444",
                    "by": "偏好",
                    "stage": "3.1",
                    "attempt": 3,
                    "at": "2026-12-01T05:10:00+00:00",
                    "decision": "同意",
                    "pr": "team/api#401",
                    "head": "44444444dddd",
                },
            )
            forge.set_pr(
                ref,
                "3.1#3",
                pr_id="team/api#401",
                repo="team/api",
                branch="loopwork/team+api-1-3.1-r1",
                base_branch="loop/team+api-1-main",
                head="44444444dddd",
                state="open",
                required_ci={"pytest": "pass"},
            )
            forge.merge_pr(
                ref,
                "3.1#3",
                repo="team/api",
                pr_id="team/api#401",
                expected_head="44444444dddd",
                expected_base_branch="loop/team+api-1-main",
            )

            # Overlapping parallel design reconfirmation waits (>3 days total)
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "ask",
                    "key": "ask:需求设计:design:v2",
                    "by": "调度",
                    "at": "2026-12-01T06:00:00+00:00",
                    "topic": "重审需求设计",
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "ask",
                    "key": "ask:测试期望:design:v2",
                    "by": "调度",
                    "at": "2026-12-01T12:00:00+00:00",
                    "topic": "重审测试期望",
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "confirm",
                    "key": "confirm:design-v2-a",
                    "by": "用户",
                    "at": "2026-12-05T06:00:00+00:00",
                    "decision": "同意",
                    "refs": ["ask:需求设计:design:v2"],
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "confirm",
                    "key": "confirm:design-v2-b",
                    "by": "用户",
                    "at": "2026-12-05T12:00:00+00:00",
                    "decision": "同意",
                    "refs": ["ask:测试期望:design:v2"],
                },
            )

            # Stage 4#1 finds P1 (triage=不修/关闭 -> proceeds to Stage 5); Stage 5 entered -> P2 found by 搭档 (escape);
            # then fix batch 3.修-B1 fixes P2 & merges -> Stage 4#2 retest finds P3 (env verify, NOT stage5 escape!)
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "brief",
                    "key": "brief:4#1",
                    "by": "调度",
                    "stage": "4",
                    "attempt": 1,
                    "at": "2026-12-05T13:00:00+00:00",
                    "title": "4#1",
                    "session": "阶段",
                    "done_when": ["te"],
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "problem",
                    "key": "problem:P1",
                    "by": "阶段",
                    "stage": "4",
                    "attempt": 1,
                    "at": "2026-12-05T13:30:00+00:00",
                    "pid": "P1",
                    "triage": "不修",
                    "state": "关闭",
                    "baseline": "loop/base",
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "receipt",
                    "key": "receipt:4#1",
                    "by": "阶段",
                    "stage": "4",
                    "attempt": 1,
                    "at": "2026-12-05T13:35:00+00:00",
                    "status": "完成",
                    "result": "通过",
                    "checks": [{"id": "C1", "ok": True, "evidence": "P1 won't fix"}],
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "stopped",
                    "key": "stopped:brief:4#1",
                    "by": "调度",
                    "stage": "4",
                    "attempt": 1,
                    "at": "2026-12-05T13:40:00+00:00",
                    "brief": "brief:4#1",
                    "reason": "会话已交回，先结束宿主会话再推进",
                    "refs": ["brief:4#1", "receipt:4#1"],
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "brief",
                    "key": "brief:5#1",
                    "by": "调度",
                    "stage": "5",
                    "attempt": 1,
                    "at": "2026-12-05T14:00:00+00:00",
                    "title": "5#1",
                    "session": "阶段",
                    "done_when": ["mr"],
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "problem",
                    "key": "problem:P2",
                    "by": "搭档",
                    "at": "2026-12-05T14:30:00+00:00",
                    "pid": "P2",
                    "triage": "修",
                    "state": "待修",
                    "baseline": "loop/base",
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "stopped",
                    "key": "stopped:brief:5#1",
                    "by": "调度",
                    "stage": "5",
                    "attempt": 1,
                    "at": "2026-12-05T14:35:00+00:00",
                    "brief": "brief:5#1",
                    "reason": "出现待修问题，结束旧会话",
                    "refs": ["brief:5#1", "problem:P2"],
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "brief",
                    "key": "brief:3.修-B1#1",
                    "by": "调度",
                    "stage": "3.修-B1",
                    "attempt": 1,
                    "at": "2026-12-05T14:40:00+00:00",
                    "title": "修-B1",
                    "session": "修复",
                    "done_when": ["fix P2"],
                    "problems": ["P2"],
                    "branch": "loopwork/team+api-1-修B1-r1",
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "review",
                    "key": "review:3.修-B1#1-r1",
                    "by": "修复",
                    "stage": "3.修-B1",
                    "attempt": 1,
                    "at": "2026-12-05T14:42:00+00:00",
                    "round": 1,
                    "pass": True,
                    "blocking": 0,
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "receipt",
                    "key": "receipt:3.修-B1#1",
                    "by": "修复",
                    "stage": "3.修-B1",
                    "attempt": 1,
                    "at": "2026-12-05T14:45:00+00:00",
                    "status": "完成",
                    "fixes": {"P2": "修好"},
                    "checks": [{"id": "C1", "ok": True, "evidence": "fixed P2"}],
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "stopped",
                    "key": "stopped:brief:3.修-B1#1",
                    "by": "调度",
                    "stage": "3.修-B1",
                    "attempt": 1,
                    "at": "2026-12-05T14:46:00+00:00",
                    "brief": "brief:3.修-B1#1",
                    "reason": "会话已交回，先结束宿主会话再推进",
                    "refs": ["brief:3.修-B1#1", "receipt:3.修-B1#1"],
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "confirm",
                    "key": f"confirm:自动:合并进基线:3.修-B1#1:{pr_token('team/api#402')}:55555555",
                    "by": "偏好",
                    "stage": "3.修-B1",
                    "attempt": 1,
                    "at": "2026-12-05T14:48:00+00:00",
                    "decision": "同意",
                    "pr": "team/api#402",
                    "head": "55555555eeee",
                },
            )
            forge.set_pr(
                ref,
                "3.修-B1#1",
                pr_id="team/api#402",
                repo="team/api",
                branch="loopwork/team+api-1-修B1-r1",
                base_branch="loop/team+api-1-main",
                head="55555555eeee",
                state="open",
                required_ci={"pytest": "pass"},
            )
            forge.merge_pr(
                ref,
                "3.修-B1#1",
                repo="team/api",
                pr_id="team/api#402",
                expected_head="55555555eeee",
                expected_base_branch="loop/team+api-1-main",
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "brief",
                    "key": "brief:4#2",
                    "by": "调度",
                    "stage": "4",
                    "attempt": 2,
                    "at": "2026-12-05T14:50:00+00:00",
                    "title": "4#2",
                    "session": "阶段",
                    "done_when": ["retest"],
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "problem",
                    "key": "problem:P3",
                    "by": "阶段",
                    "stage": "4",
                    "attempt": 2,
                    "at": "2026-12-05T15:00:00+00:00",
                    "pid": "P3",
                    "triage": "修",
                    "state": "待修",
                    "baseline": "loop/base",
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "receipt",
                    "key": "receipt:4#2",
                    "by": "阶段",
                    "stage": "4",
                    "attempt": 2,
                    "at": "2026-12-05T15:05:00+00:00",
                    "status": "完成",
                    "result": "有问题",
                    "checks": [{"id": "C1", "ok": True, "evidence": "found P3"}],
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "close",
                    "key": "close",
                    "by": "搭档",
                    "at": "2026-12-06T00:00:00+00:00",
                    "result": "完成",
                    "reason": "上线完成",
                },
            )

            # Untrusted host snapshot -> turns/tokens/cost MUST be NOT_PROVIDED
            untrusted_snap = HostSessionSnapshot(trusted=False, sessions={}, error="offline")
            m_untrusted = collect_issue_retro_metrics(forge, cfg, ref, host_sessions=untrusted_snap)
            self.assertEqual(m_untrusted["excluded_void_count"], 1)
            self.assertEqual(m_untrusted["quality_defects"]["total_review_rounds"], 3)
            self.assertEqual(m_untrusted["quality_defects"]["total_review_blocking"], 2)
            self.assertEqual(m_untrusted["quality_defects"]["review_first_pass"]["passed"], 1)
            self.assertEqual(m_untrusted["quality_defects"]["review_first_pass"]["total"], 2)
            self.assertEqual(m_untrusted["quality_defects"]["env_verify_defect_count"], 2)  # P1 + P3
            self.assertTrue(m_untrusted["quality_defects"]["stage5_entered"])
            self.assertEqual(m_untrusted["quality_defects"]["stage5_escape_count"], 1)  # P2 only
            self.assertEqual(m_untrusted["quality_defects"]["stage5_escape_pids"], ["P2"])
            self.assertEqual(m_untrusted["rework_rejections"]["reopen_ge_2_units"], ["3.1"])
            self.assertEqual(m_untrusted["rework_rejections"]["design_reconfirm_count"], 1)
            # Wait union: 2026-12-01T06:00 -> 2026-12-05T12:00 = 4.25 days = 367200s (NOT 4d + 4d = 8d!)
            self.assertEqual(m_untrusted["duration_bottlenecks"]["gate_wait_seconds"], 367200.0)
            self.assertLessEqual(m_untrusted["duration_bottlenecks"]["gate_wait_ratio"], 1.0)
            self.assertEqual(len(m_untrusted["duration_bottlenecks"]["long_waits_over_3d"]), 2)
            # Patrol: 1 effective (context handover), 1 ineffective (normal delivery stop) -> 0.5
            pe = m_untrusted["duration_bottlenecks"]["patrol_effectiveness"]
            self.assertEqual(pe, {"effective": 1, "total": 2, "rate": 0.5})
            self.assertEqual(m_untrusted["cost_efficiency"]["sessions_started"], 7)
            self.assertEqual(m_untrusted["cost_efficiency"]["context_handover_count"], 1)
            self.assertEqual(m_untrusted["cost_efficiency"]["turns"]["total"], NOT_PROVIDED)
            self.assertEqual(m_untrusted["cost_efficiency"]["tokens"]["total"], NOT_PROVIDED)
            self.assertEqual(m_untrusted["cost_efficiency"]["cost"]["total"], NOT_PROVIDED)
            self.assertEqual(m_untrusted["cost_efficiency"]["wasted_attempt_ratio"]["wasted"], 1)

            # Trusted host snapshot covering only 2 of 7 briefs (plus bool/negative values ignored)
            partial_snap = HostSessionSnapshot(
                trusted=True,
                sessions={
                    f"{ref}:brief:3.1#1": {"turns": 10, "input_tokens": 1000, "output_tokens": 500, "cost_usd": 0.12},
                    f"{ref}:brief:3.1#2": {"turns": True, "tokens": -5, "cost": 0.08},
                    f"{ref}:brief:3.1#3": {"turns": 5, "tokens": 2000},
                },
            )
            m_trusted = collect_issue_retro_metrics(forge, cfg, ref, host_sessions=partial_snap)
            self.assertEqual(m_trusted["cost_efficiency"]["turns"]["total"], 15)
            self.assertEqual(m_trusted["cost_efficiency"]["turns"]["covered_sessions"], 2)
            self.assertEqual(m_trusted["cost_efficiency"]["turns"]["total_sessions"], 7)
            self.assertEqual(m_trusted["cost_efficiency"]["turns"]["coverage_ratio"], round(2 / 7, 4))
            self.assertEqual(m_trusted["cost_efficiency"]["tokens"]["total"], 3500)
            self.assertEqual(m_trusted["cost_efficiency"]["cost"]["total"], 0.2)
            self.assertEqual(m_trusted["cost_efficiency"]["cost"]["covered_sessions"], 2)

            # Aggregate across 2 issues pools numerators/denominators properly
            agg = aggregate_retro_metrics([m_untrusted, m_trusted])
            self.assertEqual(agg["issue_count"], 2)
            self.assertEqual(agg["total_excluded_void_count"], 2)
            self.assertEqual(agg["quality_defects"]["stage5_escape_count"], 2)
            self.assertEqual(agg["cost_efficiency"]["turns"]["total_sessions"], 14)
            self.assertEqual(agg["cost_efficiency"]["turns"]["covered_sessions"], 2)
            self.assertEqual(agg["cost_efficiency"]["turns"]["coverage_ratio"], round(2 / 14, 4))
            self.assertEqual(agg["anomaly_clusters"]["high_reopen_issues"], [ref, ref])

    def test_stage5_not_entered_and_duplicate_delivery_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "store.json"
            forge = FakeForge(store_path)
            cfg = {"owner": "alice", "repos": ["team/api"]}
            ref = _base_issue_with_intake_and_plan(forge, title="未进阶段5与重复投递排除")

            # Stage 5 entry ask WITHOUT brief(stage="5") -> stage5_entered MUST stay False
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "ask",
                    "key": "ask:入口:5:p1:r0",
                    "by": "调度",
                    "at": "2026-12-02T00:00:00+00:00",
                    "topic": "确认进入上线准备",
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "problem",
                    "key": "problem:P9",
                    "by": "搭档",
                    "at": "2026-12-02T01:00:00+00:00",
                    "pid": "P9",
                    "triage": "修",
                    "state": "待修",
                    "baseline": "loop/base",
                },
            )
            # Verified duplicate delivery comment (same key & semantic hash as logged primary unit review)
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "brief",
                    "key": "brief:3.1#1",
                    "by": "调度",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-02T01:30:00+00:00",
                    "title": "3.1",
                    "session": "阶段",
                    "done_when": ["done"],
                },
            )
            rev_rec = {
                "v": 1,
                "kind": "review",
                "key": "review:3.1#1-r1",
                "by": "阶段",
                "stage": "3.1",
                "attempt": 1,
                "at": "2026-12-02T02:00:00+00:00",
                "round": 1,
                "pass": True,
                "blocking": 0,
            }
            primary_rev = _add_rec(forge, ref, rev_rec)
            dup_rev = _add_rec(forge, ref, rev_rec)
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "receipt",
                    "key": "receipt:3.1#1",
                    "by": "阶段",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-02T02:10:00+00:00",
                    "status": "完成",
                    "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                },
            )
            wl_entries = [
                {
                    "v": 1,
                    "issue": ref,
                    "key": "review:3.1#1-r1",
                    "kind": "review",
                    "role": "阶段",
                    "comment_id": primary_rev["id"],
                    "digest": content_digest(primary_rev["body"]),
                    "semantic_hash": comment_semantic_hash(primary_rev),
                    "pre_write_max_comment_id": primary_rev["id"] - 1,
                    "brief_key": "brief:3.1#1",
                },
                {
                    "v": 1,
                    "issue": ref,
                    "key": "review:3.1#1-r1",
                    "kind": "review",
                    "role": "阶段",
                    "comment_id": dup_rev["id"],
                    "digest": content_digest(dup_rev["body"]),
                    "semantic_hash": comment_semantic_hash(dup_rev),
                    "duplicate_delivery": True,
                    "primary_comment_id": primary_rev["id"],
                },
            ]
            m = collect_issue_retro_metrics(forge, cfg, ref, write_log_entries=wl_entries)
            self.assertFalse(m["quality_defects"]["stage5_entered"])
            self.assertEqual(m["quality_defects"]["stage5_escape_count"], 0)
            self.assertEqual(m["excluded_duplicate_count"], 1)
            self.assertEqual(m["quality_defects"]["total_review_rounds"], 1)

    def test_r1_b1_auto_confirm_head_drift_between_hydration_and_ci_query(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "store.json"
            forge = FakeForge(store_path)
            cfg = {"owner": "alice", "repos": ["team/api"]}
            ref = _base_issue_with_intake_and_plan(forge, title="自动确认head漂移拦截")
            head_a = "aaaa1111aaaa1111"
            head_b = "bbbb2222bbbb2222"
            pr_id = "team/api#501"
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "brief",
                    "key": "brief:3.1#1",
                    "by": "调度",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-01T01:00:00+00:00",
                    "title": "3.1",
                    "session": "阶段",
                    "done_when": ["done"],
                    "branch": "loopwork/team+api-1-3.1-r1",
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "confirm",
                    "key": f"confirm:自动:合并进基线:3.1#1:{pr_token(pr_id)}:{head_a[:8]}",
                    "by": "偏好",
                    "at": "2026-12-01T01:30:00+00:00",
                    "decision": "同意",
                    "pr": pr_id,
                    "head": head_a,
                },
            )
            forge.set_pr(
                ref,
                "3.1#1",
                pr_id=pr_id,
                repo="team/api",
                branch="loopwork/team+api-1-3.1-r1",
                base_branch="loop/team+api-1-main",
                head=head_a,
                state="open",
                required_ci={"pytest": "fail"},
            )

            class _DriftingCommitForge:
                """Simulates a new commit B landing with green CI right as check_pr_required_ci runs."""

                def __init__(self, inner: FakeForge) -> None:
                    self._inner = inner
                    self.read_only = False
                    self._drifted = False

                def get_issue(self, issue_ref: str) -> dict[str, Any]:
                    return self._inner.get_issue(issue_ref)

                def find_prs(self, repo: str, **kwargs: Any) -> list[dict[str, Any]]:
                    return self._inner.find_prs(repo, **kwargs)

                def get_pr(self, issue_ref: str, ua_key: str, **kwargs: Any) -> dict[str, Any] | None:
                    pr = self._inner.get_pr(issue_ref, ua_key, **kwargs)
                    if pr is None:
                        return None
                    out = dict(pr)
                    if self._drifted:
                        out["head"] = head_b
                        out["required_ci"] = {"pytest": "pass"}
                    return out

                def check_pr_required_ci(self, issue_ref: str, ua_key: str, **kwargs: Any) -> tuple[bool, str | None, str]:
                    # Commit B arrives during CI query and passes CI
                    self._drifted = True
                    return True, None, ""

                def query_sessions(self) -> HostSessionSnapshot:
                    return self._inner.query_sessions()

            m = collect_issue_retro_metrics(_DriftingCommitForge(forge), cfg, ref)
            ci = m["quality_defects"]["ci_first_pass"]
            self.assertEqual(ci["passed"], 0)
            self.assertEqual(ci["total"], 0)
            self.assertEqual(ci["rate"], NOT_PROVIDED)
            self.assertIn("3.1", ci["unevidenced_units"])

    def test_r1_b2_redo_preserves_merged_attempt1_ci_and_not_wasted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "store.json"
            forge = FakeForge(store_path)
            cfg = {"owner": "alice", "repos": ["team/api"]}
            ref = _base_issue_with_intake_and_plan(forge, title="重做后历史已合并首轮不误算浪费")

            # Attempt 1 delivers, passes review/CI, and merges PR #601 to baseline
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "brief",
                    "key": "brief:3.1#1",
                    "by": "调度",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-01T01:00:00+00:00",
                    "title": "3.1#1",
                    "session": "阶段",
                    "done_when": ["done"],
                    "branch": "loopwork/team+api-1-3.1-r1",
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "review",
                    "key": "review:3.1#1-r1",
                    "by": "阶段",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-01T01:20:00+00:00",
                    "round": 1,
                    "pass": True,
                    "blocking": 0,
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "receipt",
                    "key": "receipt:3.1#1",
                    "by": "阶段",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-01T01:30:00+00:00",
                    "status": "完成",
                    "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "stopped",
                    "key": "stopped:brief:3.1#1",
                    "by": "调度",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-01T01:35:00+00:00",
                    "brief": "brief:3.1#1",
                    "reason": "会话已交回",
                    "refs": ["brief:3.1#1", "receipt:3.1#1"],
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "confirm",
                    "key": f"confirm:自动:合并进基线:3.1#1:{pr_token('team/api#601')}:6010aaaa",
                    "by": "偏好",
                    "at": "2026-12-01T01:40:00+00:00",
                    "decision": "同意",
                    "pr": "team/api#601",
                    "head": "6010aaaa1111",
                },
            )
            forge.set_pr(
                ref,
                "3.1#1",
                pr_id="team/api#601",
                repo="team/api",
                branch="loopwork/team+api-1-3.1-r1",
                base_branch="loop/team+api-1-main",
                head="6010aaaa1111",
                state="open",
                required_ci={"pytest": "pass"},
            )
            forge.merge_pr(
                ref,
                "3.1#1",
                repo="team/api",
                pr_id="team/api#601",
                expected_head="6010aaaa1111",
                expected_base_branch="loop/team+api-1-main",
            )

            # Partner issues plan:v2 with redo=["3.1"]
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "plan",
                    "key": "plan:v2",
                    "by": "搭档",
                    "at": "2026-12-01T02:00:00+00:00",
                    "version": 2,
                    "tier": "定型",
                    "stages": [{"id": "3.1", "name": "核心接口"}, {"id": "4", "name": "环境验证"}],
                    "gates": {"进入需求规划": "自动", "进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
                    "confirm": {"承接": "关", "需求设计": "关", "测试期望": "关", "确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
                    "redo": ["3.1"],
                    "retro": True,
                },
            )

            # Attempt 2 delivers via distinct PR #602 and merges
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "brief",
                    "key": "brief:3.1#2",
                    "by": "调度",
                    "stage": "3.1",
                    "attempt": 2,
                    "at": "2026-12-01T03:00:00+00:00",
                    "title": "3.1#2",
                    "session": "阶段",
                    "done_when": ["done"],
                    "branch": "loopwork/team+api-1-3.1-r2",
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "review",
                    "key": "review:3.1#2-r1",
                    "by": "阶段",
                    "stage": "3.1",
                    "attempt": 2,
                    "at": "2026-12-01T03:20:00+00:00",
                    "round": 1,
                    "pass": True,
                    "blocking": 0,
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "receipt",
                    "key": "receipt:3.1#2",
                    "by": "阶段",
                    "stage": "3.1",
                    "attempt": 2,
                    "at": "2026-12-01T03:30:00+00:00",
                    "status": "完成",
                    "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "confirm",
                    "key": f"confirm:自动:合并进基线:3.1#2:{pr_token('team/api#602')}:6020bbbb",
                    "by": "偏好",
                    "at": "2026-12-01T03:40:00+00:00",
                    "decision": "同意",
                    "pr": "team/api#602",
                    "head": "6020bbbb2222",
                },
            )
            forge.set_pr(
                ref,
                "3.1#2",
                pr_id="team/api#602",
                repo="team/api",
                branch="loopwork/team+api-1-3.1-r2",
                base_branch="loop/team+api-1-main",
                head="6020bbbb2222",
                state="open",
                required_ci={"pytest": "pass"},
            )
            forge.merge_pr(
                ref,
                "3.1#2",
                repo="team/api",
                pr_id="team/api#602",
                expected_head="6020bbbb2222",
                expected_base_branch="loop/team+api-1-main",
            )

            m = collect_issue_retro_metrics(forge, cfg, ref)
            self.assertEqual(m["quality_defects"]["ci_first_pass"]["passed"], 1)
            self.assertEqual(m["quality_defects"]["ci_first_pass"]["total"], 1)
            self.assertEqual(m["quality_defects"]["ci_first_pass"]["rate"], 1.0)
            self.assertEqual(m["cost_efficiency"]["wasted_attempt_ratio"]["wasted"], 0)
            self.assertEqual(m["cost_efficiency"]["wasted_attempt_ratio"]["total"], 2)

    def test_r1_b3_single_pr_503_degrades_gracefully_preserving_ledger_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "store.json"
            forge = FakeForge(store_path)
            cfg = {"owner": "alice", "repos": ["team/api"]}
            ref = _base_issue_with_intake_and_plan(forge, title="单PR503不中断整份复盘")
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "brief",
                    "key": "brief:3.1#1",
                    "by": "调度",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-01T01:00:00+00:00",
                    "title": "3.1",
                    "session": "阶段",
                    "done_when": ["done"],
                    "branch": "loopwork/team+api-1-3.1-r1",
                },
            )
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "receipt",
                    "key": "receipt:3.1#1",
                    "by": "阶段",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-01T02:00:00+00:00",
                    "status": "完成",
                    "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                },
            )

            class _Flaky503PrForge:
                def __init__(self, inner: FakeForge) -> None:
                    self._inner = inner
                    self.read_only = False

                def get_issue(self, issue_ref: str) -> dict[str, Any]:
                    return self._inner.get_issue(issue_ref)

                def get_pr(self, issue_ref: str, ua_key: str, **kwargs: Any) -> dict[str, Any] | None:
                    raise ForgeNetworkError("HTTP 503 Service Unavailable")

                def find_prs(self, repo: str, **kwargs: Any) -> list[dict[str, Any]]:
                    raise ForgeNetworkError("HTTP 503 Service Unavailable")

                def check_pr_required_ci(self, issue_ref: str, ua_key: str, **kwargs: Any) -> tuple[bool, str | None, str]:
                    raise ForgeNetworkError("HTTP 503 Service Unavailable")

                def query_sessions(self) -> HostSessionSnapshot:
                    return self._inner.query_sessions()

            m = collect_issue_retro_metrics(_Flaky503PrForge(forge), cfg, ref)
            self.assertEqual(m["quality_defects"]["ci_first_pass"]["rate"], NOT_PROVIDED)
            self.assertIn("503", m["quality_defects"]["ci_first_pass"].get("hydration_error", ""))
            self.assertEqual(m["quality_defects"]["checks_first_pass"]["rate"], 1.0)
            self.assertEqual(m["cost_efficiency"]["sessions_started"], 1)
            self.assertEqual(m["duration_bottlenecks"]["stage_exec_duration_seconds"]["3"], 3600.0)

    def test_r2_b1_post_ci_get_pr_503_without_recorded_heads_returns_not_provided(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "store.json"
            forge = FakeForge(store_path)
            cfg = {"owner": "alice", "repos": ["team/api"]}
            ref = _base_issue_with_intake_and_plan(forge, title="无确认后读503拦截")
            _add_rec(
                forge,
                ref,
                {
                    "v": 1,
                    "kind": "brief",
                    "key": "brief:3.1#1",
                    "by": "调度",
                    "stage": "3.1",
                    "attempt": 1,
                    "at": "2026-12-01T01:00:00+00:00",
                    "title": "3.1",
                    "session": "阶段",
                    "done_when": ["done"],
                    "branch": "loopwork/team+api-1-3.1-r1",
                },
            )
            forge.set_pr(
                ref,
                "3.1#1",
                pr_id="team/api#701",
                repo="team/api",
                branch="loopwork/team+api-1-3.1-r1",
                base_branch="loop/team+api-1-main",
                head="aaaa1111aaaa1111",
                state="open",
                required_ci={"pytest": "fail"},
            )

            class _Post503Forge:
                def __init__(self, inner: FakeForge) -> None:
                    self._inner = inner
                    self.read_only = False
                    self._after_ci = False

                def get_issue(self, issue_ref: str) -> dict[str, Any]:
                    return self._inner.get_issue(issue_ref)

                def find_prs(self, repo: str, **kwargs: Any) -> list[dict[str, Any]]:
                    return self._inner.find_prs(repo, **kwargs)

                def get_pr(self, issue_ref: str, ua_key: str, **kwargs: Any) -> dict[str, Any] | None:
                    if self._after_ci:
                        raise ForgeNetworkError("HTTP 503 after CI query")
                    return self._inner.get_pr(issue_ref, ua_key, **kwargs)

                def check_pr_required_ci(self, issue_ref: str, ua_key: str, **kwargs: Any) -> tuple[bool, str | None, str]:
                    self._after_ci = True
                    return True, None, ""

                def query_sessions(self) -> HostSessionSnapshot:
                    return self._inner.query_sessions()

            m = collect_issue_retro_metrics(_Post503Forge(forge), cfg, ref)
            ci = m["quality_defects"]["ci_first_pass"]
            self.assertEqual(ci["passed"], 0)
            self.assertEqual(ci["total"], 0)
            self.assertEqual(ci["rate"], NOT_PROVIDED)
            self.assertIn("3.1", ci["unevidenced_units"])

    def test_r2_b2_redo_open_attempt2_not_wasting_merged_attempt1_and_foreign_baseline_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "store.json"
            forge = FakeForge(store_path)
            cfg = {"owner": "alice", "repos": ["team/api"]}

            # Case A: attempt 1 merged to THIS issue's baseline, redo started attempt 2 with NO PR yet
            # -> CI must stay conservative NOT_PROVIDED, but attempt 1 is genuinely merged so wasted == 0/2!
            ref_a = _base_issue_with_intake_and_plan(forge, title="重做未开PR首轮不浪费")
            _add_rec(
                forge,
                ref_a,
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                    "at": "2026-12-01T01:00:00+00:00", "title": "3.1#1", "session": "阶段", "done_when": ["done"],
                    "branch": "loopwork/team+api-1-3.1-r1",
                },
            )
            _add_rec(
                forge,
                ref_a,
                {
                    "v": 1, "kind": "confirm",
                    "key": f"confirm:自动:合并进基线:3.1#1:{pr_token('team/api#801')}:8010aaaa",
                    "by": "偏好", "at": "2026-12-01T01:20:00+00:00", "decision": "同意",
                    "pr": "team/api#801", "head": "8010aaaa1111",
                },
            )
            forge.set_pr(
                ref_a, "3.1#1", pr_id="team/api#801", repo="team/api",
                branch="loopwork/team+api-1-3.1-r1", base_branch="loop/team+api-1-main",
                head="8010aaaa1111", state="open", required_ci={"pytest": "pass"},
            )
            forge.merge_pr(
                ref_a, "3.1#1", repo="team/api", pr_id="team/api#801",
                expected_head="8010aaaa1111", expected_base_branch="loop/team+api-1-main",
            )
            _add_rec(
                forge,
                ref_a,
                {
                    "v": 1, "kind": "plan", "key": "plan:v2", "by": "搭档", "at": "2026-12-01T02:00:00+00:00",
                    "version": 2, "tier": "定型", "stages": [{"id": "3.1", "name": "核心接口"}],
                    "gates": {"进入需求规划": "自动", "进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
                    "redo": ["3.1"], "retro": True,
                },
            )
            _add_rec(
                forge,
                ref_a,
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2,
                    "at": "2026-12-01T03:00:00+00:00", "title": "3.1#2", "session": "阶段", "done_when": ["done"],
                    "branch": "loopwork/team+api-1-3.1-r2",
                },
            )
            m_a = collect_issue_retro_metrics(forge, cfg, ref_a)
            self.assertEqual(m_a["quality_defects"]["ci_first_pass"]["rate"], NOT_PROVIDED)
            self.assertEqual(m_a["cost_efficiency"]["wasted_attempt_ratio"]["wasted"], 0)
            self.assertEqual(m_a["cost_efficiency"]["wasted_attempt_ratio"]["total"], 2)

            # Case B: attempt 1 PR was retargeted & merged into ANOTHER issue's loop/ baseline
            # -> MUST NOT count as merged for this issue (CI stays NOT_PROVIDED, wasted == 1/2)
            ref_b = _base_issue_with_intake_and_plan(forge, title="合入他单基线不认账")
            _add_rec(
                forge,
                ref_b,
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                    "at": "2026-12-01T01:00:00+00:00", "title": "3.1#1", "session": "阶段", "done_when": ["done"],
                    "branch": "loopwork/team+api-2-3.1-r1",
                },
            )
            forge.set_pr(
                ref_b, "3.1#1", pr_id="team/api#802", repo="team/api",
                branch="loopwork/team+api-2-3.1-r1", base_branch="loop/team+api-999-other",
                head="8020aaaa1111", state="merged", required_ci={"pytest": "pass"},
            )
            _add_rec(
                forge,
                ref_b,
                {
                    "v": 1, "kind": "plan", "key": "plan:v2", "by": "搭档", "at": "2026-12-01T02:00:00+00:00",
                    "version": 2, "tier": "定型", "stages": [{"id": "3.1", "name": "核心接口"}],
                    "gates": {"进入需求规划": "自动", "进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
                    "redo": ["3.1"], "retro": True,
                },
            )
            _add_rec(
                forge,
                ref_b,
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2,
                    "at": "2026-12-01T03:00:00+00:00", "title": "3.1#2", "session": "阶段", "done_when": ["done"],
                    "branch": "loopwork/team+api-2-3.1-r2",
                },
            )
            forge.set_pr(
                ref_b, "3.1#2", pr_id="team/api#803", repo="team/api",
                branch="loopwork/team+api-2-3.1-r2", base_branch="loop/team+api-2-main",
                head="8030bbbb2222", state="merged", required_ci={"pytest": "pass"},
            )
            m_b = collect_issue_retro_metrics(forge, cfg, ref_b)
            self.assertEqual(m_b["quality_defects"]["ci_first_pass"]["rate"], NOT_PROVIDED)
            self.assertEqual(m_b["cost_efficiency"]["wasted_attempt_ratio"]["wasted"], 1)

    def test_r2_b3_cross_repo_healthy_unit_preserved_when_sibling_unit_returns_503(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "store.json"
            forge = FakeForge(store_path)
            cfg = {"owner": "alice", "repos": ["team/api", "team/web"]}
            created = forge.create_issue(repo="team/api", title="跨仓单单元503隔离", body="init", assignee="alice", labels=["loop"])
            ref = created["ref"]
            _add_rec(
                forge, ref,
                {
                    "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "at": "2026-12-01T00:00:00+00:00",
                    "owner": "alice", "source": "用户", "repos": ["team/api", "team/web"], "brought": ["一句话"],
                },
            )
            _add_rec(
                forge, ref,
                {
                    "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "at": "2026-12-01T00:05:00+00:00",
                    "version": 1, "tier": "定型",
                    "stages": [
                        {"id": "3.1", "name": "前端", "repo": "team/web"},
                        {"id": "3.2", "name": "后端", "repo": "team/api"},
                    ],
                    "gates": {"进入需求规划": "自动", "进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
                    "retro": True,
                },
            )
            _add_rec(
                forge, ref,
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                    "at": "2026-12-01T01:00:00+00:00", "title": "3.1", "session": "阶段", "done_when": ["done"],
                    "branch": "loopwork/team+api-1-3.1-r1",
                    "workdir": {"team/web": "~/.xxn-loop/work/team+api-1/3.1#1/team+web/"},
                },
            )
            _add_rec(
                forge, ref,
                {
                    "v": 1, "kind": "brief", "key": "brief:3.2#1", "by": "调度", "stage": "3.2", "attempt": 1,
                    "at": "2026-12-01T02:00:00+00:00", "title": "3.2", "session": "阶段", "done_when": ["done"],
                    "branch": "loopwork/team+api-1-3.2-r1",
                },
            )
            forge.set_pr(
                ref, "3.1#1", pr_id="team/web#101", repo="team/web",
                branch="loopwork/team+api-1-3.1-r1", base_branch="loop/team+api-1-main",
                head="9010aaaa1111", state="merged", required_ci={"npm_test": "pass"},
            )

            class _PartialCrossRepo503Forge:
                """3.1 (team/web) works strictly on repo='team/web'; 3.2 (team/api) throws 503."""

                def __init__(self, inner: FakeForge) -> None:
                    self._inner = inner
                    self.read_only = False

                def get_issue(self, issue_ref: str) -> dict[str, Any]:
                    return self._inner.get_issue(issue_ref)

                def get_pr(self, issue_ref: str, ua_key: str, *, repo: str | None = None, **kwargs: Any) -> dict[str, Any] | None:
                    if ua_key == "3.2#1":
                        raise ForgeNetworkError("HTTP 503 on 3.2")
                    if ua_key == "3.1#1":
                        assert repo == "team/web", f"expected repo='team/web', got {repo!r}"
                    return self._inner.get_pr(issue_ref, ua_key, repo=repo, **kwargs)

                def find_prs(self, repo: str, **kwargs: Any) -> list[dict[str, Any]]:
                    return self._inner.find_prs(repo, **kwargs)

                def check_pr_required_ci(self, issue_ref: str, ua_key: str, *, repo: str | None = None, **kwargs: Any) -> tuple[bool, str | None, str]:
                    if ua_key == "3.2#1":
                        raise ForgeNetworkError("HTTP 503 on 3.2")
                    if ua_key == "3.1#1":
                        assert repo == "team/web", f"expected repo='team/web', got {repo!r}"
                    return self._inner.check_pr_required_ci(issue_ref, ua_key, repo=repo, **kwargs)

                def query_sessions(self) -> HostSessionSnapshot:
                    return self._inner.query_sessions()

            m = collect_issue_retro_metrics(_PartialCrossRepo503Forge(forge), cfg, ref)
            ci = m["quality_defects"]["ci_first_pass"]
            self.assertEqual(ci["passed"], 1)
            self.assertEqual(ci["total"], 1)
            self.assertEqual(ci["rate"], 1.0)
            self.assertEqual(ci["units"]["3.1"]["status"], "passed")
            self.assertIn("3.2", ci["unevidenced_units"])
            self.assertIn("3.2#1", ci.get("hydration_unit_errors", {}))


    def test_r3_b2_foreign_baseline_with_same_prefix_does_not_count_as_merged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            forge = FakeForge(Path(tmp) / "store.json")
            config = {"owner": "alice", "repos": ["team/api"]}
            ref = _base_issue_with_intake_and_plan(forge)
            self.assertEqual(ref, "team/api#1")
            for attempt, base_branch in (
                (1, "loop/team+api-1-42-main"),  # team/api-1#42
                (2, "loop/team+api-1-main"),
            ):
                if attempt == 2:
                    _add_rec(forge, ref, {
                        "v": 1, "kind": "plan", "key": "plan:v2", "by": "搭档", "at": "2026-12-01T02:00:00+00:00",
                        "version": 2, "tier": "定型", "stages": [{"id": "3.1", "name": "核心接口"}],
                        "gates": {"进入需求规划": "自动", "进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
                        "redo": ["3.1"], "retro": True,
                    })
                ua_key = f"3.1#{attempt}"
                branch = f"loopwork/team+api-1-3.1-r{attempt}"
                _add_rec(forge, ref, {
                    "v": 1, "kind": "brief", "key": f"brief:{ua_key}", "by": "调度", "stage": "3.1", "attempt": attempt,
                    "at": f"2026-12-01T0{attempt}:10:00+00:00", "title": ua_key, "session": "阶段",
                    "done_when": ["done"], "branch": branch,
                })
                _add_rec(forge, ref, {
                    "v": 1, "kind": "receipt", "key": f"receipt:{ua_key}", "by": "阶段", "stage": "3.1", "attempt": attempt,
                    "at": f"2026-12-01T0{attempt}:20:00+00:00", "status": "完成",
                    "checks": [{"id": "C1", "ok": True, "evidence": "pytest ok"}],
                })
                forge.set_pr(
                    ref, ua_key, pr_id=f"team/api#{900 + attempt}", branch=branch, base_branch=base_branch,
                    head=f"aaaabbbbcccc000{attempt}", state="merged", required_ci={"pytest": "pass"},
                )

            metrics = collect_issue_retro_metrics(forge, config, ref)
            self.assertEqual(metrics["cost_efficiency"]["wasted_attempt_ratio"], {"wasted": 1, "total": 2, "rate": 0.5})
            self.assertEqual(metrics["quality_defects"]["ci_first_pass"]["rate"], NOT_PROVIDED)

    def test_r3_b3_sibling_503_keeps_latest_approved_pr_for_ci(self) -> None:
        class _Partial503Forge(FakeForge):
            self_hydrated_prs = False
            sibling_unavailable = False
            reported_head: str | None = None

            def __init__(self, path: Path) -> None:
                super().__init__(path)
                self.healthy_lookups: list[dict[str, Any]] = []

            def get_pr(self, issue_ref: str, ua_key: str, **kwargs: Any) -> dict[str, Any] | None:
                if ua_key == "3.2#1" and self.sibling_unavailable:
                    raise ForgeNetworkError("HTTP 503 on 3.2")
                pr = super().get_pr(issue_ref, ua_key, **kwargs)
                if ua_key == "3.1#1":
                    self.healthy_lookups.append(kwargs)
                    if pr and self.reported_head:
                        return {**pr, "head": self.reported_head}
                return pr

        with tempfile.TemporaryDirectory() as tmp:
            forge = _Partial503Forge(Path(tmp) / "store.json")
            config = {"owner": "alice", "repos": ["team/api"]}
            ref = _base_issue_with_intake_and_plan(forge, delivery_stages=[
                {"id": "3.1", "name": "核心接口"}, {"id": "3.2", "name": "并行接口"},
            ])
            branch = "loopwork/team+api-1-3.1-r1"
            old_pr, new_pr = "team/api#911", "team/api#912"
            old_head, new_head = "9110aaaa1111", "9120bbbb2222"
            for unit, work_branch in (("3.1", branch), ("3.2", "loopwork/team+api-1-3.2-r1")):
                _add_rec(forge, ref, {
                    "v": 1, "kind": "brief", "key": f"brief:{unit}#1", "by": "调度", "stage": unit, "attempt": 1,
                    "at": "2026-12-01T01:00:00+00:00", "title": unit, "session": "阶段",
                    "done_when": ["done"], "branch": work_branch,
                })
            _add_rec(forge, ref, {
                "v": 1, "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
                "at": "2026-12-01T01:10:00+00:00", "status": "完成",
                "checks": [{"id": "C1", "ok": True, "evidence": "pytest ok"}],
            })
            old_ask = f"ask:合并进基线:3.1#1:{pr_token(old_pr)}:{old_head[:8]}"
            new_ask = f"ask:合并进基线:3.1#1:{pr_token(new_pr)}:{new_head[:8]}"
            for ask_key, pr_id, head, minute in ((old_ask, old_pr, old_head, 20), (new_ask, new_pr, new_head, 30)):
                _add_rec(forge, ref, {
                    "v": 1, "kind": "ask", "key": ask_key, "by": "调度", "stage": "3.1", "attempt": 1,
                    "at": f"2026-12-01T01:{minute}:00+00:00", "topic": "合并进基线", "recommendation": "同意",
                    "refs": ["receipt:3.1#1"], "pr": pr_id, "head": head,
                })
            _add_rec(forge, ref, {
                "v": 1, "kind": "confirm", "key": f"confirm:{new_ask}", "by": "用户", "stage": "3.1", "attempt": 1,
                "at": "2026-12-01T01:40:00+00:00", "decision": "同意", "answer": "同意合并", "refs": [new_ask],
                "pr": new_pr, "head": new_head,
            })
            forge.add_repo_pr(
                "team/api", pr_id=old_pr, head=old_head, head_branch=branch, base_branch="main",
                state="closed", required_ci={"pytest": "fail"},
            )
            forge.add_repo_pr(
                "team/api", pr_id=new_pr, head=new_head, head_branch=branch, base_branch="loop/team+api-1-main",
                required_ci={"pytest": "pass"},
            )

            for sibling_unavailable in (False, True):
                with self.subTest(sibling_unavailable=sibling_unavailable):
                    forge.sibling_unavailable = sibling_unavailable
                    forge.healthy_lookups.clear()
                    ci = collect_issue_retro_metrics(forge, config, ref)["quality_defects"]["ci_first_pass"]
                    self.assertEqual(ci["units"]["3.1"]["status"], "passed")
                    self.assertEqual((ci["passed"], ci["total"], ci["rate"]), (1, 1, 1.0))
                    self.assertTrue(forge.healthy_lookups)
                    self.assertEqual({lookup.get("pr_id") for lookup in forge.healthy_lookups}, {new_pr})
                    if sibling_unavailable:
                        self.assertIn("503", ci["hydration_unit_errors"]["3.2#1"])
                        self.assertEqual(forge.healthy_lookups[:2], [{"repo": "team/api", "pr_id": new_pr}] * 2)
                    else:
                        self.assertNotIn("hydration_error", ci)

            forge.reported_head = old_head
            ci = collect_issue_retro_metrics(forge, config, ref)["quality_defects"]["ci_first_pass"]
            self.assertEqual(ci["units"]["3.1"], {"status": NOT_PROVIDED, "reason": "head_mismatch_from_attempt_1"})


class TestRetroReportValidation(unittest.TestCase):
    def _valid_report(self) -> dict[str, Any]:
        return {
            "v": 1,
            "plan_id": "retro-2026-12-07-v1",
            "source_issues": ["team/api#1"],
            "problem_framing": {
                "essential_problem": "首轮 CI 失败与重复漏守导致多轮返工",
                "hypotheses": ["补充本地预检与接口契约单测可降低 CI 失败率"],
                "excluded_confounders": ["剔除人工审批等待窗口差异"],
            },
            "baseline_comparison": {
                "comparison_type": "首次建基线",
                "baseline_anchor": "team/api#1",
                "breakdown_comparison": "CI 首过 0/1，缺失费用快照标未提供",
            },
            "review_containment_balance": {
                "under_containment_signals": "R2+/返工阻塞 0 轮，裁决率 0.0",
                "over_containment_signals": "阶段 4 与合入后漏网 0 项，normal_entry_contract_miss 0 项",
                "calibration": "保持",
            },
            "next_experiment": {
                "metric": "CI 首过率与重开率",
                "baseline_anchor": "team/api#1 (CI首过 0/1)",
                "success_criteria": "下 2 单 CI 首过率达 100%",
                "rollback_criteria": "若误拦增加超过 20% 则回退规则",
            },
            "items": [
                {
                    "id": "R-1",
                    "metric_evidence": "ci_first_pass=0.0 (0/1)",
                    "root_cause_category": "工程规范与基建",
                    "fix_layer": "工程结构/校验/CI",
                    "destination": "工程",
                    "delivery_mode": "issue",
                    "proposal": "补齐本地 pre-commit 与接口契约单测",
                    "target": {"forge_kind": "github", "host": "github.com", "repo": "team/api"},
                },
                {
                    "id": "R-2",
                    "metric_evidence": "reopen_ge_2_units=['3.1']",
                    "root_cause_category": "Loop 本身",
                    "fix_layer": "文档/提示词",
                    "why_not_hardened": "属于多轮评审拆解判断，无法由静态校验器判定",
                    "destination": "Loop",
                    "delivery_mode": "issue",
                    "proposal": "在 methods/delivery.md 补充反例提示",
                    "target": {
                        "forge_kind": "github",
                        "host": "github.com",
                        "loop_repo": "xxn971205/xxn-lite-loop",
                        "method_file": "methods/common.md",
                    },
                    "counterexample_summary": "连续两次收到简短需求时未复述目标即直接改代码",
                    "outbound_title": "通用方法论补充反例",
                    "outbound_body": "脱敏后的建议正文",
                },
            ],
            "repeated_noncompliance": [
                {
                    "rule_name": "先校验再写盘",
                    "occurrences": 3,
                    "can_harden": True,
                    "item_id": "R-1",
                    "harden_proposal": "在 CLI 入口新增预检校验器阻断不合规写盘",
                    "counterexample_summary": "某次交付未跑预检直接尝试写盘，导致半写状态",
                },
                {
                    "rule_name": "先复述目标再动代码",
                    "occurrences": 2,
                    "can_harden": False,
                    "item_id": "R-2",
                    "reason_cannot_harden": "语义复述质量无法用正则或 AST 确定性检查",
                    "target_method_file": "methods/common.md",
                    "counterexample_summary": "连续两次收到简短需求时未复述目标即直接改代码",
                },
            ],
        }

    def test_valid_json_and_markdown_report(self) -> None:
        rep = self._valid_report()
        res = validate_retro_report(rep)
        self.assertTrue(res.ok, res.errors)
        self.assertEqual(res.summary["item_count"], 2)
        self.assertEqual(res.summary["repeated_noncompliance"]["can_harden"], 1)
        self.assertEqual(res.summary["repeated_noncompliance"]["route_to_loop_methods"], 1)

        md = "# 复盘报告\n\n<!-- retro:v1\n" + json.dumps(rep, ensure_ascii=False) + "\n-->\n"
        parsed = parse_retro_report_text(md, suffix=".md")
        self.assertTrue(validate_retro_report(parsed).ok)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "report.json"
            p.write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
            self.assertTrue(validate_retro_report(load_retro_report(p)).ok)

    def test_structure_first_and_repeated_noncompliance_hard_gates(self) -> None:
        # 1) Doc/prompt without why_not_hardened MUST fail
        rep1 = self._valid_report()
        rep1["items"][1].pop("why_not_hardened")
        res1 = validate_retro_report(rep1)
        self.assertFalse(res1.ok)
        self.assertTrue(any("why_not_hardened" in e for e in res1.errors))

        # 2) Root cause vs destination mismatch MUST fail
        rep2 = self._valid_report()
        rep2["items"][0]["destination"] = "个人"
        rep2["items"][0]["delivery_mode"] = "update_personal_config"
        res2 = validate_retro_report(rep2)
        self.assertFalse(res2.ok)
        self.assertTrue(any("不一致" in e for e in res2.errors))

        # 3) Repeated noncompliance missing counterexample_summary or containing raw path/token MUST fail
        rep3 = self._valid_report()
        rep3["repeated_noncompliance"][0]["counterexample_summary"] = ""
        rep3["repeated_noncompliance"][1]["counterexample_summary"] = "漏了 /Users/alice/secret/app.py 的检查"
        rep3["repeated_noncompliance"][1]["target_method_file"] = "methods/不存在.md"
        res3 = validate_retro_report(rep3)
        self.assertFalse(res3.ok)
        self.assertTrue(any("counterexample_summary" in e for e in res3.errors))
        self.assertTrue(any("未脱敏" in e for e in res3.errors))
        self.assertTrue(any("target_method_file" in e for e in res3.errors))

    def test_r1_b4_b5_n1_report_contract_and_unhashable_inputs(self) -> None:
        # B4: repeated_noncompliance with empty items MUST fail
        rep_b4 = self._valid_report()
        rep_b4["items"] = []
        res_b4 = validate_retro_report(rep_b4)
        self.assertFalse(res_b4.ok)
        self.assertTrue(any("item_id" in e for e in res_b4.errors))

        # B4: can_harden=True bound to doc/prompt item MUST fail; can_harden=False mismatch method_file MUST fail
        rep_b4_bad = self._valid_report()
        rep_b4_bad["repeated_noncompliance"][0]["item_id"] = "R-2"
        rep_b4_bad["items"][1]["target"]["method_file"] = "methods/fix.md"
        res_b4_bad = validate_retro_report(rep_b4_bad)
        self.assertFalse(res_b4_bad.ok)
        self.assertTrue(any("fix_layer" in e for e in res_b4_bad.errors))
        self.assertTrue(any("target.method_file" in e for e in res_b4_bad.errors))

        # B5a: fix_layer="文档/提示词" with destination="无需改动" missing why_not_hardened MUST fail
        rep_b5a = self._valid_report()
        rep_b5a["items"].append(
            {
                "id": "R-3",
                "metric_evidence": "reopen=1",
                "root_cause_category": "本次需求偶发因素",
                "fix_layer": "文档/提示词",
                "destination": "无需改动",
                "delivery_mode": "none",
                "proposal": "暂不改方法文档",
                "target": {},
            }
        )
        res_b5a = validate_retro_report(rep_b5a)
        self.assertFalse(res_b5a.ok)
        self.assertTrue(any("why_not_hardened" in e for e in res_b5a.errors))

        # B5b: engineering destination missing target.host MUST fail
        rep_b5b = self._valid_report()
        rep_b5b["items"][0]["target"].pop("host")
        res_b5b = validate_retro_report(rep_b5b)
        self.assertFalse(res_b5b.ok)
        self.assertTrue(any("target.host" in e for e in res_b5b.errors))

        # N1: unhashable enum inputs (list/dict) MUST return validation error without raising TypeError
        rep_n1 = self._valid_report()
        rep_n1["items"][0]["root_cause_category"] = ["工程规范与基建"]
        rep_n1["items"][0]["fix_layer"] = {"bad": True}
        rep_n1["items"][0]["destination"] = ["工程"]
        res_n1 = validate_retro_report(rep_n1)
        self.assertFalse(res_n1.ok)
        self.assertTrue(any("root_cause_category" in e for e in res_n1.errors))
        self.assertTrue(any("fix_layer" in e for e in res_n1.errors))
        self.assertTrue(any("destination" in e for e in res_n1.errors))


if __name__ == "__main__":
    unittest.main()
