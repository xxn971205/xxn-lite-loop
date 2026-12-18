"""Unit tests for Issue #221 Subunit 3.2 (AC-2 / TE-4, TE-5, TE-6, TE-7, TE-10):
- TE-4: Extended HostSessionSnapshot (unit subagent rollup + management_sessions),
        3-bucket cost_breakdown & 4-segment duration_breakdown (deduped active_spans + silent_idle),
        dual-exit parity across `retro metrics --json`, `status --json`, and `status` list mode,
        strict Draft 2020-12 status.v1.schema.json validation.
- TE-5: Graceful `"未提供"` degradation for missing snapshot, missing optional fields, and dirty fields.
- TE-6: Bilateral `review_containment_balance` (under- vs over-containment signals) & legacy ledger
        degradation on historical fixtures (#168/#175/#183).
- TE-7: 5-step scientific retro standard & `loop retro validate` / `loop template retro --validate`
        hard gate (4 mandatory sections, enum checks, local path & Decision #18 checks) + legacy
        `v: 1` read-only and `retro_apply` backward compatibility.
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
for _p in (str(REPO_ROOT), str(SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from gate.tests.test_status_json import assert_valid_status_v1  # noqa: E402
from xxn_lite_loop import loop as loop_cli  # noqa: E402
from xxn_lite_loop.action_recheck import query_trusted_host_snapshot  # noqa: E402
from xxn_lite_loop.design_validate import TEMPLATES_REPO_DIR  # noqa: E402
from xxn_lite_loop.forge import HostSessionSnapshot  # noqa: E402
from xxn_lite_loop.host_sessions import FileHostSessionStore  # noqa: E402
from xxn_lite_loop.messages import load_template, validate_retro_input  # noqa: E402
from xxn_lite_loop.remote_path_guard import find_local_machine_path_leaks  # noqa: E402
from xxn_lite_loop.retro_apply import apply_retro_plan, compute_plan_sha256  # noqa: E402
from xxn_lite_loop.retro_metrics import (  # noqa: E402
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
from xxn_lite_loop.skills_catalog import (  # noqa: E402
    METHODS_REPO_DIR,
    check_no_host_or_model_binding,
    validate_bundled_skills_and_methods,
)
from xxn_lite_loop.store import FakeForge  # noqa: E402

OWNER = "alice"
REPO = "team/api"


def _add_rec(
    forge: FakeForge,
    issue_ref: str,
    record: dict[str, Any],
    *,
    author: str = OWNER,
    human: str = "测试记录",
) -> dict[str, Any]:
    body = render_record_comment("遥测测试需求", record, human)
    return forge.add_comment(issue_ref, body, author=author, created_at=record.get("at"))


def _run_cli_inproc(
    argv: list[str],
    *,
    cwd: Path,
    home: Path,
) -> tuple[int, str, str]:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("XXN_LOOP_SESSION_ROOT", "XXN_LOOP_HOST_SESSIONS", "LOOP_STORE", "LOOP_CONFIG", "LOOP_FORGE")
    }
    env["XXN_LOOP_HOME"] = str(home)
    prev_cwd = os.getcwd()
    with mock.patch.dict(os.environ, env, clear=True):
        os.chdir(cwd)
        try:
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                try:
                    rc = loop_cli.main(argv)
                except SystemExit as exc:
                    rc = int(exc.code) if isinstance(exc.code, int) else 1
        finally:
            os.chdir(prev_cwd)
    return rc, out_buf.getvalue(), err_buf.getvalue()


def _seed_telemetry_issue(forge: FakeForge, *, include_mixed_r2: bool = False) -> str:
    """Seed one issue covering Stage 2, 3.1#1 (effective), 3.1#2 (rework), optional 3.2#1 (mixed R2),
    3.修-B1#1 (fix batch), 裁决:3.1#1#1 (ruling), human ask/confirm, CI wait, and close."""
    iss = forge.create_issue(repo=REPO, title="遥测与复盘交付", body="init", assignee=OWNER, labels=["loop"])
    ref = iss["ref"]
    _add_rec(forge, ref, {
        "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
        "at": "2026-12-01T00:00:00Z", "owner": OWNER, "source": "用户", "repos": [REPO],
        "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
    })
    _add_rec(forge, ref, {
        "v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": ["intake"],
        "at": "2026-12-01T00:01:00Z", "version": 1, "hash": "a" * 64, "design_hash": "a" * 64,
        "te_hash": "b" * 64, "origin": "现成", "missing": [],
    })
    stages = [{"id": "2", "name": "规划"}, {"id": "3.1", "name": "交付一"}]
    if include_mixed_r2:
        stages.append({"id": "3.2", "name": "交付二"})
    _add_rec(forge, ref, {
        "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": ["intake"],
        "at": "2026-12-01T00:02:00Z", "version": 1, "tier": "定型", "review_limit": 2,
        "stages": stages,
        "gates": {"进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
        "confirm": {"需求设计": "关", "测试期望": "关", "确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
        "retro": True,
    })
    # Stage 2#1: [00:10, 00:20] -> 600s effective
    _add_rec(forge, ref, {
        "v": 1, "kind": "brief", "key": "brief:2#1", "by": "调度", "stage": "2", "attempt": 1,
        "refs": ["plan:v1"], "at": "2026-12-01T00:10:00Z", "session": "阶段", "done_when": ["C1"],
    })
    _add_rec(forge, ref, {
        "v": 1, "kind": "receipt", "key": "receipt:2#1", "by": "阶段", "stage": "2", "attempt": 1,
        "refs": ["brief:2#1"], "at": "2026-12-01T00:20:00Z", "status": "完成",
        "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
    })
    _add_rec(forge, ref, {
        "v": 1, "kind": "stopped", "key": "stopped:brief:2#1", "by": "调度", "stage": "2", "attempt": 1,
        "refs": ["brief:2#1", "receipt:2#1"], "at": "2026-12-01T00:20:00Z", "brief": "brief:2#1", "reason": "正常交回",
    })
    _add_rec(forge, ref, {
        "v": 1, "kind": "confirm", "key": "confirm:自动:需求设计:2#1", "by": "偏好", "stage": "2", "attempt": 1,
        "refs": ["receipt:2#1"], "at": "2026-12-01T00:20:00Z", "decision": "同意",
    })
    # Stage 3.1#1: [00:30, 01:00] -> 1800s effective (only R1 review)
    _add_rec(forge, ref, {
        "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
        "refs": ["receipt:2#1"], "at": "2026-12-01T00:30:00Z", "session": "阶段", "done_when": ["C1"],
        "branch": "loopwork/team+api-1-3.1-r1",
    })
    _add_rec(forge, ref, {
        "v": 1, "kind": "review", "key": "review:3.1#1-r1", "by": "阶段", "stage": "3.1", "attempt": 1,
        "refs": ["brief:3.1#1"], "at": "2026-12-01T00:50:00Z", "round": 1, "pass": True, "blocking": 0,
    })
    _add_rec(forge, ref, {
        "v": 1, "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
        "refs": ["brief:3.1#1"], "at": "2026-12-01T01:00:00Z", "status": "完成",
        "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
    })
    _add_rec(forge, ref, {
        "v": 1, "kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
        "refs": ["brief:3.1#1", "receipt:3.1#1"], "at": "2026-12-01T01:00:00Z", "brief": "brief:3.1#1", "reason": "正常交回",
    })
    # CI wait on 3.1#1: [01:00, 01:05] -> 300s
    _add_rec(forge, ref, {
        "v": 1, "kind": "merge", "key": "merge:3.1#1:失败", "by": "调度", "stage": "3.1", "attempt": 1,
        "refs": ["receipt:3.1#1"], "at": "2026-12-01T01:05:00Z", "unit": "3.1", "pr": "team/api#11", "reason": "CI 不过",
    })
    # Ruling on 3.1#1: [01:10, 01:15] -> 300s rework
    _add_rec(forge, ref, {
        "v": 1, "kind": "brief", "key": "brief:裁决:3.1#1#1", "by": "调度", "stage": "裁决:3.1#1", "attempt": 1,
        "refs": ["merge:3.1#1:失败"], "at": "2026-12-01T01:10:00Z", "session": "裁决", "done_when": ["R1"],
    })
    _add_rec(forge, ref, {
        "v": 1, "kind": "ruling", "key": "ruling:裁决:3.1#1#1", "by": "裁决", "stage": "裁决:3.1#1", "attempt": 1,
        "refs": ["brief:裁决:3.1#1#1"], "at": "2026-12-01T01:15:00Z", "outcome": "返工",
    })
    _add_rec(forge, ref, {
        "v": 1, "kind": "stopped", "key": "stopped:brief:裁决:3.1#1#1", "by": "调度", "stage": "裁决:3.1#1", "attempt": 1,
        "refs": ["brief:裁决:3.1#1#1", "ruling:裁决:3.1#1#1"], "at": "2026-12-01T01:15:00Z",
        "brief": "brief:裁决:3.1#1#1", "reason": "正常交回",
    })
    # Stage 3.1#2 (attempt >= 2 rework): [01:20, 01:40] -> 1200s rework
    _add_rec(forge, ref, {
        "v": 1, "kind": "brief", "key": "brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2,
        "refs": ["ruling:裁决:3.1#1#1"], "at": "2026-12-01T01:20:00Z", "session": "阶段", "done_when": ["C1"],
        "branch": "loopwork/team+api-1-3.1-r1",
    })
    _add_rec(forge, ref, {
        "v": 1, "kind": "receipt", "key": "receipt:3.1#2", "by": "阶段", "stage": "3.1", "attempt": 2,
        "refs": ["brief:3.1#2"], "at": "2026-12-01T01:40:00Z", "status": "完成",
        "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
    })
    _add_rec(forge, ref, {
        "v": 1, "kind": "stopped", "key": "stopped:brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2,
        "refs": ["brief:3.1#2", "receipt:3.1#2"], "at": "2026-12-01T01:40:00Z", "brief": "brief:3.1#2", "reason": "正常交回",
    })
    _add_rec(forge, ref, {
        "v": 1, "kind": "confirm",
        "key": f"confirm:自动:合并进基线:3.1#2:{pr_token('team/api#12')}:22222222",
        "by": "偏好", "stage": "3.1", "attempt": 2, "refs": ["receipt:3.1#2"],
        "at": "2026-12-01T01:40:00Z", "decision": "同意", "pr": "team/api#12", "head": "22222222aaaa",
    })
    forge.set_pr(
        ref, "3.1#2", pr_id="team/api#12", repo=REPO,
        branch="loopwork/team+api-1-3.1-r1", base_branch="loop/team+api-1-main",
        head="22222222aaaa", state="open", required_ci={"pytest": "pass"},
    )
    forge.merge_pr(
        ref, "3.1#2", repo=REPO, pr_id="team/api#12",
        expected_head="22222222aaaa", expected_base_branch="loop/team+api-1-main",
    )
    prev_ref = "receipt:3.1#2"
    if include_mixed_r2:
        # Stage 3.2#1 mixed session: [01:50, 02:10] with R1 at 02:00 (600s effective + 600s rework)
        _add_rec(forge, ref, {
            "v": 1, "kind": "brief", "key": "brief:3.2#1", "by": "调度", "stage": "3.2", "attempt": 1,
            "refs": ["receipt:3.1#2"], "at": "2026-12-01T01:50:00Z", "session": "阶段", "done_when": ["C1"],
            "branch": "loopwork/team+api-1-3.2-r1",
        })
        _add_rec(forge, ref, {
            "v": 1, "kind": "review", "key": "review:3.2#1-r1", "by": "阶段", "stage": "3.2", "attempt": 1,
            "refs": ["brief:3.2#1"], "at": "2026-12-01T02:00:00Z", "round": 1, "pass": False, "blocking": 1,
            "blocking_items": [{"anchor": "AC-2", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial"}],
        })
        _add_rec(forge, ref, {
            "v": 1, "kind": "review", "key": "review:3.2#1-r2", "by": "阶段", "stage": "3.2", "attempt": 1,
            "refs": ["brief:3.2#1"], "at": "2026-12-01T02:08:00Z", "round": 2, "pass": True, "blocking": 0,
        })
        _add_rec(forge, ref, {
            "v": 1, "kind": "receipt", "key": "receipt:3.2#1", "by": "阶段", "stage": "3.2", "attempt": 1,
            "refs": ["brief:3.2#1"], "at": "2026-12-01T02:10:00Z", "status": "完成",
            "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
        })
        _add_rec(forge, ref, {
            "v": 1, "kind": "stopped", "key": "stopped:brief:3.2#1", "by": "调度", "stage": "3.2", "attempt": 1,
            "refs": ["brief:3.2#1", "receipt:3.2#1"], "at": "2026-12-01T02:10:00Z", "brief": "brief:3.2#1", "reason": "正常交回",
        })
        prev_ref = "receipt:3.2#1"
    # Fix batch 3.修-B1#1: [02:20, 02:30] -> 600s rework
    _add_rec(forge, ref, {
        "v": 1, "kind": "brief", "key": "brief:3.修-B1#1", "by": "调度", "stage": "3.修-B1", "attempt": 1,
        "refs": [prev_ref], "at": "2026-12-01T02:20:00Z", "session": "修复", "done_when": ["C1"],
        "branch": "loopwork/team+api-1-fix-b1-r1",
    })
    _add_rec(forge, ref, {
        "v": 1, "kind": "receipt", "key": "receipt:3.修-B1#1", "by": "修复", "stage": "3.修-B1", "attempt": 1,
        "refs": ["brief:3.修-B1#1"], "at": "2026-12-01T02:30:00Z", "status": "完成",
        "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
        "fixes": {"P1": "修好"},
    })
    _add_rec(forge, ref, {
        "v": 1, "kind": "stopped", "key": "stopped:brief:3.修-B1#1", "by": "调度", "stage": "3.修-B1", "attempt": 1,
        "refs": ["brief:3.修-B1#1", "receipt:3.修-B1#1"], "at": "2026-12-01T02:30:00Z",
        "brief": "brief:3.修-B1#1", "reason": "正常交回",
    })
    # Human wait: [02:30, 02:50] -> 1200s
    _add_rec(forge, ref, {
        "v": 1, "kind": "ask", "key": "ask:合并主分支:v1", "by": "调度", "stage": "5",
        "refs": ["receipt:3.修-B1#1"], "at": "2026-12-01T02:30:00Z", "topic": "合并主分支", "options": ["同意", "拒绝"],
    })
    _add_rec(forge, ref, {
        "v": 1, "kind": "confirm", "key": "confirm:ask:合并主分支:v1", "by": "用户", "stage": "5",
        "refs": ["ask:合并主分支:v1"], "at": "2026-12-01T02:50:00Z", "decision": "同意",
    })
    _add_rec(forge, ref, {
        "v": 1, "kind": "close", "key": "close", "by": "搭档", "stage": "",
        "refs": ["confirm:ask:合并主分支:v1"], "at": "2026-12-01T03:00:00Z",
        "result": "完成", "reason": "上线完成",
    })
    return ref


def _valid_scientific_report(source_issues: list[str] | None = None) -> dict[str, Any]:
    return {
        "v": 1,
        "plan_id": "retro-sci-1",
        "source_issues": source_issues or [f"{REPO}#1"],
        "problem_framing": {
            "essential_problem": "首轮交付缺少契约静态守护导致 R2 返工偏多",
            "hypotheses": ["新增字段一致性单测可将契约类 R2 阻塞降为 0"],
            "excluded_confounders": ["剔除人工隔夜审批窗口和首次冷装网络波动"],
        },
        "baseline_comparison": {
            "comparison_type": "同档位前后对照",
            "baseline_anchor": f"{REPO}#1",
            "breakdown_comparison": {
                "duration": "有效施工 2400s / 审稿返工 3300s / 控制面调度活跃 900s / 外部等待 1500s",
                "cost": "有效交付 $0.60 / 审稿返工 $0.75 / 控制面 $0.25",
            },
        },
        "review_containment_balance": {
            "under_containment_signals": "R2+/返工阻塞 2 轮，裁决率 0.25，放行占比 0.5",
            "over_containment_signals": "阶段 4 漏网 1 项，合入后逃逸 1 项，normal_entry_contract_miss 1 项",
            "calibration": "保持",
        },
        "next_experiment": {
            "metric": "审稿返工成本占比与阶段 4 漏网缺陷数",
            "baseline_anchor": f"{REPO}#1（返工成本 $0.75，阶段 4 漏网 1 项）",
            "success_criteria": "下 2 个定型单审稿返工成本占比下降 >= 25% 且阶段 4 漏网为 0",
            "rollback_criteria": "若阶段 4/合入后漏网 >= 1 项或 R2 阻塞上升 >= 20% 则回退",
        },
        "items": [
            {
                "id": "R-1",
                "metric_evidence": "rework_cost_usd=0.75",
                "root_cause_category": "工程规范与基建",
                "fix_layer": "工程结构/校验/CI",
                "destination": "工程",
                "delivery_mode": "issue",
                "proposal": "新增契约一致性单测",
                "target": {"forge_kind": "fake", "host": "fake.local", "repo": REPO},
                "title": "新增契约一致性单测",
                "body": "固化契约同步校验到单测门禁。",
            }
        ],
        "repeated_noncompliance": [],
    }


class TestTE4AndTE5TelemetryAndDualExitParity(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "loop-home"
        self.home.mkdir(parents=True)
        self.store_path = self.root / "store.json"
        self.config_path = self.root / "config.json"
        self.config = {"owner": OWNER, "repos": [REPO]}
        self.config_path.write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")
        self.forge = FakeForge(self.store_path)

    def test_te4_extended_snapshot_three_bucket_cost_four_segment_duration_and_dual_exit_parity(self) -> None:
        ref = _seed_telemetry_issue(self.forge)
        snap_path = self.root / "host-sessions.json"
        snap_payload = {
            "v": 1,
            "trusted": True,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "sessions": {
                # Effective delivery sessions
                f"{ref}:brief:2#1": {
                    "state": "exited",
                    "turns": 4,
                    "input_tokens": 1000,
                    "cache_read_tokens": 200,
                    "cache_write_tokens": 100,
                    "output_tokens": 300,
                    "reasoning_tokens": 50,
                    "cost_usd": 0.15,
                    "child_sessions_count": 1,
                    "active_spans": [
                        {"start": "2026-12-01T00:10:00Z", "end": "2026-12-01T00:18:00Z"},  # 480s
                    ],
                },
                f"{ref}:brief:3.1#1": {
                    "state": "exited",
                    "turns": 10,
                    "input_tokens": 4000,
                    "cache_read_tokens": 1000,
                    "cache_write_tokens": 200,
                    "output_tokens": 800,
                    "reasoning_tokens": 100,
                    "cost_usd": 0.45,
                    "child_sessions_count": 2,
                    "active_spans": [
                        {"start": "2026-12-01T00:30:00Z", "end": "2026-12-01T00:45:00Z"},  # 900s
                        {"start": "2026-12-01T00:40:00Z", "end": "2026-12-01T00:55:00Z"},  # overlaps -> union 1500s
                    ],
                },
                # Rework sessions: 3.1#2 (attempt=2), 3.修-B1#1 (fix), 裁决:3.1#1#1 (ruling)
                f"{ref}:brief:3.1#2": {
                    "state": "exited",
                    "turns": 6,
                    "input_tokens": 2000,
                    "output_tokens": 400,
                    "cost_usd": 0.25,
                    "child_sessions_count": 1,
                    "active_spans": [
                        {"start": "2026-12-01T01:20:00Z", "end": "2026-12-01T01:30:00Z"},  # 600s
                    ],
                },
                f"{ref}:brief:3.修-B1#1": {
                    "state": "exited",
                    "turns": 5,
                    "input_tokens": 1500,
                    "output_tokens": 300,
                    "cost_usd": 0.15,
                    "child_sessions_count": 0,
                    "active_spans": [
                        {"start": "2026-12-01T02:20:00Z", "end": "2026-12-01T02:25:00Z"},  # 300s
                    ],
                },
                f"{ref}:brief:裁决:3.1#1#1": {
                    "state": "exited",
                    "turns": 2,
                    "input_tokens": 500,
                    "output_tokens": 100,
                    "cost_usd": 0.05,
                    "child_sessions_count": 0,
                    "active_spans": [
                        {"start": "2026-12-01T01:10:00Z", "end": "2026-12-01T01:13:00Z"},  # 180s
                    ],
                },
                # Role-tagged inline management session inside `sessions` (single-issue exclusive)
                "inline-patrol-1": {
                    "state": "running",
                    "role": "patrol",
                    "issue_scope": ref,
                    "turns": 2,
                    "input_tokens": 300,
                    "output_tokens": 100,
                    "cost_usd": 0.02,
                    "active_spans": [
                        {"start": "2026-12-01T00:40:00Z", "end": "2026-12-01T00:42:00Z"},  # 120s during unit exec
                    ],
                },
            },
            "management_sessions": {
                "mgmt-partner": {
                    "role": "partner",
                    "issue_scope": ref,
                    "turns": 5,
                    "input_tokens": 1000,
                    "output_tokens": 400,
                    "cost_usd": 0.10,
                    "active_spans": [
                        {"start": "2026-12-01T00:00:00Z", "end": "2026-12-01T00:06:00Z"},  # 360s inside window
                    ],
                },
                "mgmt-scheduler": {
                    "role": "scheduler",
                    "issue_scope": [ref],
                    "turns": 7,
                    "input_tokens": 1200,
                    "output_tokens": 500,
                    "cost_usd": 0.13,
                    "active_spans": [
                        {"start": "2026-12-01T00:04:00Z", "end": "2026-12-01T00:10:00Z"},  # overlaps partner -> union [00:00,00:10]=600s
                        {"start": "2026-12-01T02:50:00Z", "end": "2026-12-01T02:55:00Z"},  # 300s inside window
                    ],
                },
                "mgmt-unrelated": {
                    "role": "scheduler",
                    "issue_scope": "team/api#999",
                    "turns": 99,
                    "input_tokens": 99999,
                    "output_tokens": 99999,
                    "cost_usd": 99.99,
                    "active_spans": [
                        {"start": "2026-12-01T00:20:00Z", "end": "2026-12-01T00:30:00Z"},
                    ],
                },
            },
        }
        snap_path.write_text(json.dumps(snap_payload, ensure_ascii=False), encoding="utf-8")

        # 1) query_trusted_host_snapshot preserves management_sessions
        store = FileHostSessionStore(snap_path)
        full_snap = query_trusted_host_snapshot(store)
        self.assertIsNotNone(full_snap)
        assert full_snap is not None
        self.assertIn("mgmt-partner", full_snap.management_sessions)
        self.assertIn("mgmt-scheduler", full_snap.management_sessions)

        base_cli = [
            "--forge", "fake",
            "--store", str(self.store_path),
            "--config", str(self.config_path),
            "--host-sessions", str(snap_path),
        ]
        rc_m, out_m, err_m = _run_cli_inproc(
            [*base_cli, "retro", "metrics", "--issue", ref, "--json"], cwd=self.root, home=self.home
        )
        self.assertEqual(rc_m, 0, err_m)
        m_data = json.loads(out_m)

        rc_sj, out_sj, err_sj = _run_cli_inproc(
            [*base_cli, "status", "--issue", ref, "--json"], cwd=self.root, home=self.home
        )
        self.assertEqual(rc_sj, 0, err_sj)
        sj_data = json.loads(out_sj)
        assert_valid_status_v1(sj_data)

        rc_sl, out_sl, err_sl = _run_cli_inproc(
            [*base_cli, "status", "--issue", ref], cwd=self.root, home=self.home
        )
        self.assertEqual(rc_sl, 0, err_sl)
        sl_data = json.loads(out_sl)

        # Dual-exit exact parity across all three outputs
        cb_m = m_data["cost_efficiency"]["cost_breakdown"]
        db_m = m_data["duration_bottlenecks"]["duration_breakdown"]
        self.assertEqual(sj_data["issues"][0]["cost_breakdown"], cb_m)
        self.assertEqual(sj_data["issues"][0]["duration_breakdown"], db_m)
        self.assertEqual(sl_data[0]["cost_breakdown"], cb_m)
        self.assertEqual(sl_data[0]["duration_breakdown"], db_m)

        # Exact 3-bucket cost assertions (unrelated mgmt-unrelated $99.99 excluded!)
        self.assertEqual(cb_m["有效交付"]["sessions"], 2)
        self.assertEqual(cb_m["有效交付"]["child_sessions_count"], 3)
        self.assertEqual(cb_m["有效交付"]["turns"], 14)
        self.assertEqual(cb_m["有效交付"]["input_tokens"], 5000)
        self.assertEqual(cb_m["有效交付"]["cache_read_tokens"], 1200)
        self.assertEqual(cb_m["有效交付"]["cache_write_tokens"], 300)
        self.assertEqual(cb_m["有效交付"]["output_tokens"], 1100)
        self.assertEqual(cb_m["有效交付"]["reasoning_tokens"], 150)
        self.assertEqual(cb_m["有效交付"]["total_tokens"], 7750)
        self.assertEqual(cb_m["有效交付"]["cost_usd"], 0.6)

        self.assertEqual(cb_m["审稿返工"]["sessions"], 3)
        self.assertEqual(cb_m["审稿返工"]["child_sessions_count"], 1)
        self.assertEqual(cb_m["审稿返工"]["turns"], 13)
        self.assertEqual(cb_m["审稿返工"]["cost_usd"], 0.45)

        self.assertEqual(cb_m["控制面"]["sessions"], 3)  # partner + scheduler + inline patrol
        self.assertEqual(cb_m["控制面"]["turns"], 14)
        self.assertEqual(cb_m["控制面"]["cost_usd"], 0.25)
        self.assertEqual(cb_m["控制面"]["by_role"]["partner"]["cost_usd"], 0.1)
        self.assertEqual(cb_m["控制面"]["by_role"]["scheduler"]["cost_usd"], 0.13)
        self.assertEqual(cb_m["控制面"]["by_role"]["patrol"]["cost_usd"], 0.02)
        self.assertEqual(cb_m["total"]["cost_usd"], 1.3)

        # Exact 4-segment duration assertions (deduplicated unions + silent idle)
        self.assertEqual(db_m["有效施工"]["active_seconds"], 1980.0)  # 480 + union(900,900->1500)
        self.assertEqual(db_m["有效施工"]["ledger_seconds"], 2400.0)
        self.assertEqual(db_m["有效施工"]["seconds"], 1980.0)

        self.assertEqual(db_m["审稿返工"]["active_seconds"], 1080.0)  # 600 + 300 + 180
        self.assertEqual(db_m["审稿返工"]["ledger_seconds"], 2100.0)  # 300 + 1200 + 600
        self.assertEqual(db_m["审稿返工"]["seconds"], 1080.0)

        # Control plane:
        #   union of mgmt spans = [00:00,00:10]=600 + [00:40,00:42]=120 + [02:50,02:55]=300 = 1020.0s
        #   ledger scheduling window = 10800 - (2400 + 2100 + 1500) = 4800.0s; mgmt overlap inside window = 900.0s
        #   silent_idle_seconds = 4800.0 - 900.0 = 3900.0s
        self.assertEqual(db_m["控制面调度"]["active_seconds"], 1020.0)
        self.assertEqual(db_m["控制面调度"]["window_seconds"], 4800.0)
        self.assertEqual(db_m["控制面调度"]["silent_idle_seconds"], 3900.0)
        self.assertEqual(db_m["控制面调度"]["seconds"], 1020.0)

        self.assertEqual(db_m["外部 CI 与人工等待"]["human_wait_seconds"], 1200.0)
        self.assertEqual(db_m["外部 CI 与人工等待"]["ci_wait_seconds"], 300.0)
        self.assertEqual(db_m["外部 CI 与人工等待"]["seconds"], 1500.0)

        # Multi-issue aggregation without shared snapshot pools disjoint issues accurately
        agg = aggregate_retro_metrics([m_data, m_data])
        self.assertEqual(agg["cost_efficiency"]["cost_breakdown"]["total"]["cost_usd"], 2.6)
        self.assertEqual(agg["duration_bottlenecks"]["duration_breakdown"]["控制面调度"]["active_seconds"], 2040.0)

    def test_te5_missing_snapshot_missing_fields_and_dirty_fields_graceful_not_provided(self) -> None:
        ref = _seed_telemetry_issue(self.forge)
        base_cli = [
            "--forge", "fake",
            "--store", str(self.store_path),
            "--config", str(self.config_path),
        ]

        # 1) No host snapshot passed (FakeForge default sessions empty)
        rc_m0, out_m0, err_m0 = _run_cli_inproc(
            [*base_cli, "retro", "metrics", "--issue", ref, "--json"], cwd=self.root, home=self.home
        )
        self.assertEqual(rc_m0, 0, err_m0)
        m0 = json.loads(out_m0)
        self.assertEqual(m0["cost_efficiency"]["cost_breakdown"]["有效交付"]["cost_usd"], NOT_PROVIDED)
        self.assertEqual(m0["cost_efficiency"]["cost_breakdown"]["控制面"]["cost_usd"], NOT_PROVIDED)
        self.assertEqual(m0["duration_bottlenecks"]["duration_breakdown"]["有效施工"]["active_seconds"], NOT_PROVIDED)
        self.assertEqual(m0["duration_bottlenecks"]["duration_breakdown"]["控制面调度"]["active_seconds"], NOT_PROVIDED)
        self.assertEqual(m0["duration_bottlenecks"]["duration_breakdown"]["控制面调度"]["silent_idle_seconds"], NOT_PROVIDED)

        rc_s0, out_s0, err_s0 = _run_cli_inproc(
            [*base_cli, "status", "--issue", ref, "--json"], cwd=self.root, home=self.home
        )
        self.assertEqual(rc_s0, 0, err_s0)
        s0 = json.loads(out_s0)
        assert_valid_status_v1(s0)
        self.assertEqual(s0["issues"][0]["cost_breakdown"], m0["cost_efficiency"]["cost_breakdown"])
        self.assertEqual(s0["issues"][0]["duration_breakdown"], m0["duration_bottlenecks"]["duration_breakdown"])

        # 2) Snapshot with missing optional fields (state only)
        snap_missing = self.root / "snap-missing.json"
        snap_missing.write_text(
            json.dumps({
                "v": 1,
                "trusted": True,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "sessions": {f"{ref}:brief:2#1": {"state": "exited"}},
            }),
            encoding="utf-8",
        )
        rc_m1, out_m1, err_m1 = _run_cli_inproc(
            [*base_cli, "--host-sessions", str(snap_missing), "retro", "metrics", "--issue", ref, "--json"],
            cwd=self.root, home=self.home,
        )
        self.assertEqual(rc_m1, 0, err_m1)
        m1 = json.loads(out_m1)
        self.assertEqual(m1["cost_efficiency"]["cost_breakdown"]["有效交付"]["turns"], NOT_PROVIDED)
        self.assertEqual(m1["cost_efficiency"]["cost_breakdown"]["有效交付"]["cost_usd"], NOT_PROVIDED)
        self.assertEqual(m1["duration_bottlenecks"]["duration_breakdown"]["有效施工"]["active_seconds"], NOT_PROVIDED)

        # 3) Snapshot with dirty fields (bool-as-int, negative, naive tz, reversed spans, unknown role, bad scope)
        snap_dirty = self.root / "snap-dirty.json"
        snap_dirty.write_text(
            json.dumps({
                "v": 1,
                "trusted": True,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "sessions": {
                    f"{ref}:brief:2#1": {
                        "state": "exited",
                        "turns": True,                  # invalid bool -> stripped
                        "input_tokens": -100,           # negative -> stripped
                        "output_tokens": 250,           # valid -> preserved!
                        "cost_usd": -0.5,               # negative -> stripped
                        "child_sessions_count": 1.5,    # non-int -> stripped
                        "active_spans": [
                            {"start": "2026-12-01T00:10:00", "end": "2026-12-01T00:15:00"},  # naive tz -> stripped
                        ],
                    },
                    f"{ref}:brief:3.1#1": {
                        "state": "exited",
                        "turns": 6,                     # valid -> preserved!
                        "cost_usd": 0.42,               # valid -> preserved!
                        "active_spans": [
                            {"start": "2026-12-01T00:50:00Z", "end": "2026-12-01T00:40:00Z"},  # reversed -> stripped
                        ],
                    },
                },
                "management_sessions": {
                    "bad-role": {
                        "role": "unknown_agent",
                        "issue_scope": ref,
                        "cost_usd": 5.0,
                    },
                    "bad-scope": {
                        "role": "scheduler",
                        "issue_scope": 12345,
                        "cost_usd": 2.0,
                    },
                    "good-partner-dirty-spans": {
                        "role": "partner",
                        "issue_scope": ref,
                        "state": ["unhashable", "list"],  # invalid non-string state -> stripped without TypeError
                        "cost_usd": 0.11,                 # valid -> preserved!
                        "turns": False,                   # invalid bool -> stripped
                        "active_spans": "not-a-list",     # invalid -> stripped
                    },
                },
            }),
            encoding="utf-8",
        )
        rc_m2, out_m2, err_m2 = _run_cli_inproc(
            [*base_cli, "--host-sessions", str(snap_dirty), "retro", "metrics", "--issue", ref, "--json"],
            cwd=self.root, home=self.home,
        )
        self.assertEqual(rc_m2, 0, err_m2)
        m2 = json.loads(out_m2)
        cb2 = m2["cost_efficiency"]["cost_breakdown"]
        db2 = m2["duration_bottlenecks"]["duration_breakdown"]
        # Partial coverage across 2 effective sessions must never present partial sums as complete totals
        self.assertEqual(cb2["有效交付"]["sessions"], 2)
        self.assertEqual(cb2["有效交付"]["covered_sessions"], 1)
        self.assertEqual(cb2["有效交付"]["turns"], NOT_PROVIDED)
        self.assertEqual(cb2["有效交付"]["input_tokens"], NOT_PROVIDED)
        self.assertEqual(cb2["有效交付"]["output_tokens"], NOT_PROVIDED)
        self.assertEqual(cb2["有效交付"]["cost_usd"], NOT_PROVIDED)
        self.assertEqual(cb2["有效交付"]["child_sessions_count"], NOT_PROVIDED)
        # Complete single control-plane session preserves its valid cost_usd while stripping invalid turns/state
        self.assertEqual(cb2["控制面"]["sessions"], 1)
        self.assertEqual(cb2["控制面"]["covered_sessions"], 1)
        self.assertEqual(cb2["控制面"]["cost_usd"], 0.11)
        self.assertEqual(cb2["控制面"]["turns"], NOT_PROVIDED)
        self.assertEqual(db2["有效施工"]["active_seconds"], NOT_PROVIDED)
        self.assertEqual(db2["控制面调度"]["active_seconds"], NOT_PROVIDED)
        self.assertEqual(db2["控制面调度"]["silent_idle_seconds"], NOT_PROVIDED)

        rc_s2, out_s2, err_s2 = _run_cli_inproc(
            [*base_cli, "--host-sessions", str(snap_dirty), "status", "--issue", ref, "--json"],
            cwd=self.root, home=self.home,
        )
        self.assertEqual(rc_s2, 0, err_s2)
        s2 = json.loads(out_s2)
        assert_valid_status_v1(s2)
        self.assertEqual(s2["issues"][0]["cost_breakdown"], cb2)
        self.assertEqual(s2["issues"][0]["duration_breakdown"], db2)

        rc_s2_list, out_s2_list, err_s2_list = _run_cli_inproc(
            [*base_cli, "--host-sessions", str(snap_dirty), "status", "--issue", ref],
            cwd=self.root, home=self.home,
        )
        self.assertEqual(rc_s2_list, 0, err_s2_list)
        self.assertEqual(json.loads(out_s2_list)[0]["cost_breakdown"], cb2)

    def test_r1_regressions_partial_coverage_mixed_r2_open_ask_non_ci_and_shared_mgmt_dedup(self) -> None:
        # 1) Mixed R2 inside attempt=1 splits duration at provable R1 timestamp without fabricating cost buckets
        ref_mix = _seed_telemetry_issue(self.forge, include_mixed_r2=True)
        snap_mix = self.root / "snap-mix.json"
        snap_mix.write_text(
            json.dumps({
                "v": 1,
                "trusted": True,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "sessions": {
                    f"{ref_mix}:brief:2#1": {
                        "state": "exited", "turns": 4, "cost_usd": 1.0,
                        "active_spans": [{"start": "2026-12-01T00:10:00Z", "end": "2026-12-01T00:18:00Z"}],
                    },
                    f"{ref_mix}:brief:3.1#1": {
                        "state": "exited", "turns": 6, "cost_usd": 2.0,
                        "active_spans": [{"start": "2026-12-01T00:30:00Z", "end": "2026-12-01T00:40:00Z"}],
                    },
                    f"{ref_mix}:brief:3.1#2": {
                        "state": "exited", "turns": 5, "cost_usd": 3.0,
                        "active_spans": [{"start": "2026-12-01T01:20:00Z", "end": "2026-12-01T01:30:00Z"}],
                    },
                    f"{ref_mix}:brief:裁决:3.1#1#1": {
                        "state": "exited", "turns": 2, "cost_usd": 0.5,
                        "active_spans": [{"start": "2026-12-01T01:10:00Z", "end": "2026-12-01T01:13:00Z"}],
                    },
                    f"{ref_mix}:brief:3.修-B1#1": {
                        "state": "exited", "turns": 3, "cost_usd": 1.5,
                        "active_spans": [{"start": "2026-12-01T02:20:00Z", "end": "2026-12-01T02:25:00Z"}],
                    },
                    # Mixed R2 session: [01:50, 02:05] with R1 at 02:00 -> 600s effective + 300s rework
                    f"{ref_mix}:brief:3.2#1": {
                        "state": "exited", "turns": 8, "cost_usd": 10.0,
                        "active_spans": [{"start": "2026-12-01T01:50:00Z", "end": "2026-12-01T02:05:00Z"}],
                    },
                },
            }),
            encoding="utf-8",
        )
        m_mix = collect_issue_retro_metrics(
            self.forge, self.config, ref_mix, host_store=FileHostSessionStore(snap_mix)
        )
        db_mix = m_mix["duration_bottlenecks"]["duration_breakdown"]
        cb_mix = m_mix["cost_efficiency"]["cost_breakdown"]
        # Effective active = 480 + 600 + 600 (pre-R1 part of 3.2#1) = 1680.0
        # Rework active    = 600 + 180 + 300 + 300 (post-R1 part of 3.2#1) = 1380.0
        self.assertEqual(db_mix["有效施工"]["active_seconds"], 1680.0)
        self.assertEqual(db_mix["审稿返工"]["active_seconds"], 1380.0)
        # Cost buckets cannot fabricate split for mixed session, while total remains exact (18.0)
        self.assertEqual(cb_mix["有效交付"]["cost_usd"], NOT_PROVIDED)
        self.assertEqual(cb_mix["审稿返工"]["cost_usd"], NOT_PROVIDED)
        self.assertEqual(cb_mix["total"]["cost_usd"], 18.0)

        # 2) Partial active_spans (only 1 of 2 effective sessions has spans) must degrade active_seconds
        snap_partial_span = self.root / "snap-partial-span.json"
        snap_partial_span.write_text(
            json.dumps({
                "v": 1,
                "trusted": True,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "sessions": {
                    f"{ref_mix}:brief:2#1": {
                        "state": "exited", "cost_usd": 1.0,
                        "active_spans": [{"start": "2026-12-01T00:10:00Z", "end": "2026-12-01T00:18:00Z"}],
                    },
                    f"{ref_mix}:brief:3.1#1": {
                        "state": "exited", "turns": 5,
                    },
                },
            }),
            encoding="utf-8",
        )
        m_ps = collect_issue_retro_metrics(
            self.forge, self.config, ref_mix, host_store=FileHostSessionStore(snap_partial_span)
        )
        self.assertEqual(m_ps["duration_bottlenecks"]["duration_breakdown"]["有效施工"]["active_seconds"], NOT_PROVIDED)
        self.assertEqual(m_ps["cost_efficiency"]["cost_breakdown"]["有效交付"]["cost_usd"], NOT_PROVIDED)
        self.assertEqual(m_ps["cost_efficiency"]["cost_breakdown"]["有效交付"]["covered_sessions"], 1)

        # 3) Open (unanswered) ask -> human_wait_seconds & window_seconds must be NOT_PROVIDED, never 0
        iss_open = self.forge.create_issue(repo=REPO, title="未答复人工确认", body="init", assignee=OWNER, labels=["loop"])
        ref_open = iss_open["ref"]
        _add_rec(self.forge, ref_open, {
            "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
            "at": "2026-12-01T00:00:00Z", "owner": OWNER, "source": "用户", "repos": [REPO],
            "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
        })
        _add_rec(self.forge, ref_open, {
            "v": 1, "kind": "ask", "key": "ask:需求设计:v1", "by": "调度", "stage": "2",
            "refs": ["intake"], "at": "2026-12-01T00:10:00Z", "topic": "需求设计", "options": ["同意", "拒绝"],
        })
        _add_rec(self.forge, ref_open, {
            "v": 1, "kind": "patrol", "key": "patrol:1", "by": "巡检", "stage": "2",
            "refs": ["ask:需求设计:v1"], "at": "2026-12-01T01:10:00Z", "finding": "失联", "target": "brief:2#1",
        })
        m_open = collect_issue_retro_metrics(self.forge, self.config, ref_open)
        db_open = m_open["duration_bottlenecks"]["duration_breakdown"]
        self.assertEqual(db_open["外部 CI 与人工等待"]["human_wait_seconds"], NOT_PROVIDED)
        self.assertEqual(db_open["外部 CI 与人工等待"]["seconds"], NOT_PROVIDED)
        self.assertEqual(db_open["控制面调度"]["window_seconds"], NOT_PROVIDED)
        self.assertEqual(db_open["控制面调度"]["silent_idle_seconds"], NOT_PROVIDED)

        # 4) Non-CI merge failures ("冲突", "找不到 PR") must NOT be attributed to ci_wait_seconds
        for reason_val, expected_ci in (("CI 不过", 300.0), ("冲突", 0.0), ("找不到 PR", 0.0)):
            iss_mf = self.forge.create_issue(repo=REPO, title=f"合并失败-{reason_val}", body="init", assignee=OWNER, labels=["loop"])
            ref_mf = iss_mf["ref"]
            _add_rec(self.forge, ref_mf, {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T00:00:00Z", "owner": OWNER, "source": "用户", "repos": [REPO],
                "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            })
            _add_rec(self.forge, ref_mf, {
                "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                "refs": ["intake"], "at": "2026-12-01T00:10:00Z", "session": "阶段", "done_when": ["C1"],
            })
            _add_rec(self.forge, ref_mf, {
                "v": 1, "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1"], "at": "2026-12-01T00:20:00Z", "status": "完成",
                "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
            })
            _add_rec(self.forge, ref_mf, {
                "v": 1, "kind": "merge", "key": "merge:3.1#1:失败", "by": "调度", "stage": "3.1", "attempt": 1,
                "refs": ["receipt:3.1#1"], "at": "2026-12-01T00:25:00Z", "unit": "3.1",
                "pr": "team/api#99", "reason": reason_val,
            })
            m_mf = collect_issue_retro_metrics(self.forge, self.config, ref_mf)
            self.assertEqual(
                m_mf["duration_bottlenecks"]["duration_breakdown"]["外部 CI 与人工等待"]["ci_wait_seconds"],
                expected_ci,
                f"reason={reason_val}",
            )

        # 5) Shared management session deduplication across multi-issue aggregation
        iss_a = self.forge.create_issue(repo=REPO, title="共享管理会话A", body="init", assignee=OWNER, labels=["loop"])
        iss_b = self.forge.create_issue(repo=REPO, title="共享管理会话B", body="init", assignee=OWNER, labels=["loop"])
        ref_a, ref_b = iss_a["ref"], iss_b["ref"]
        for ref_x in (ref_a, ref_b):
            _add_rec(self.forge, ref_x, {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T00:00:00Z", "owner": OWNER, "source": "用户", "repos": [REPO],
                "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            })
            _add_rec(self.forge, ref_x, {
                "v": 1, "kind": "brief", "key": "brief:2#1", "by": "调度", "stage": "2", "attempt": 1,
                "refs": ["intake"], "at": "2026-12-01T00:10:00Z", "session": "阶段", "done_when": ["C1"],
            })
            _add_rec(self.forge, ref_x, {
                "v": 1, "kind": "receipt", "key": "receipt:2#1", "by": "阶段", "stage": "2", "attempt": 1,
                "refs": ["brief:2#1"], "at": "2026-12-01T00:20:00Z", "status": "完成",
                "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
            })
            _add_rec(self.forge, ref_x, {
                "v": 1, "kind": "close", "key": "close", "by": "搭档", "stage": "",
                "refs": ["receipt:2#1"], "at": "2026-12-01T00:30:00Z", "result": "完成", "reason": "done",
            })

        snap_shared = self.root / "snap-shared.json"
        snap_shared.write_text(
            json.dumps({
                "v": 1,
                "trusted": True,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "sessions": {
                    f"{ref_a}:brief:2#1": {"state": "exited", "turns": 2, "cost_usd": 1.0},
                    f"{ref_b}:brief:2#1": {"state": "exited", "turns": 3, "cost_usd": 2.0},
                },
                "management_sessions": {
                    "shared-sched": {
                        "role": "scheduler",
                        "issue_scope": [ref_a, ref_b],
                        "turns": 10,
                        "cost_usd": 10.0,
                        "active_spans": [{"start": "2026-12-01T00:00:00Z", "end": "2026-12-01T00:05:00Z"}],
                    },
                },
            }),
            encoding="utf-8",
        )
        base_cli = [
            "--forge", "fake",
            "--store", str(self.store_path),
            "--config", str(self.config_path),
            "--host-sessions", str(snap_shared),
        ]
        # Single-issue query cannot fabricate per-issue split for a multi-issue management session
        rc_a, out_a, err_a = _run_cli_inproc(
            [*base_cli, "retro", "metrics", "--issue", ref_a, "--json"], cwd=self.root, home=self.home
        )
        self.assertEqual(rc_a, 0, err_a)
        ma = json.loads(out_a)
        self.assertEqual(ma["cost_efficiency"]["cost_breakdown"]["控制面"]["sessions"], 1)
        self.assertEqual(ma["cost_efficiency"]["cost_breakdown"]["控制面"]["cost_usd"], NOT_PROVIDED)
        self.assertEqual(ma["cost_efficiency"]["cost_breakdown"]["total"]["cost_usd"], NOT_PROVIDED)
        self.assertEqual(ma["duration_bottlenecks"]["duration_breakdown"]["控制面调度"]["active_seconds"], NOT_PROVIDED)

        # Multi-issue query covering full issue_scope deduplicates shared session cleanly (1 session, $10 not $20)
        rc_ab, out_ab, err_ab = _run_cli_inproc(
            [*base_cli, "retro", "metrics", "--issue", ref_a, "--issue", ref_b, "--json"],
            cwd=self.root, home=self.home,
        )
        self.assertEqual(rc_ab, 0, err_ab)
        ab = json.loads(out_ab)["summary"]
        self.assertEqual(ab["cost_efficiency"]["cost_breakdown"]["控制面"]["sessions"], 1)
        self.assertEqual(ab["cost_efficiency"]["cost_breakdown"]["控制面"]["cost_usd"], 10.0)
        self.assertEqual(ab["cost_efficiency"]["cost_breakdown"]["total"]["cost_usd"], 13.0)
        self.assertEqual(ab["duration_bottlenecks"]["duration_breakdown"]["控制面调度"]["active_seconds"], 300.0)

    def test_te4_same_second_mixed_r2_does_not_fabricate_split_and_preserves_provable_r1_split(self) -> None:
        base_cli = [
            "--forge", "fake",
            "--store", str(self.store_path),
            "--config", str(self.config_path),
        ]

        def _make_mixed_issue(
            title: str,
            *,
            r1_at: str,
            r2_at: str,
            rcpt_at: str,
            stopped_at: str,
            span_start: str,
            span_end: str,
        ) -> tuple[str, Path]:
            iss = self.forge.create_issue(repo=REPO, title=title, body="init", assignee=OWNER, labels=["loop"])
            ref = iss["ref"]
            _add_rec(self.forge, ref, {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T14:00:00Z", "owner": OWNER, "source": "用户", "repos": [REPO],
                "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            })
            _add_rec(self.forge, ref, {
                "v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": ["intake"],
                "at": "2026-12-01T14:00:00Z", "version": 1, "hash": "a" * 64, "design_hash": "a" * 64,
                "te_hash": "b" * 64, "origin": "现成", "missing": [],
            })
            _add_rec(self.forge, ref, {
                "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": ["intake"],
                "at": "2026-12-01T14:00:00Z", "version": 1, "tier": "定型", "review_limit": 2,
                "stages": [{"id": "3.2", "name": "交付2"}],
                "gates": {"进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
                "confirm": {"需求设计": "关", "测试期望": "关", "确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
                "retro": True,
            })
            _add_rec(self.forge, ref, {
                "v": 1, "kind": "brief", "key": "brief:3.2#1", "by": "调度", "stage": "3.2", "attempt": 1,
                "refs": ["plan:v1"], "at": "2026-12-01T14:00:00Z", "session": "阶段", "done_when": ["C1"],
            })
            _add_rec(self.forge, ref, {
                "v": 1, "kind": "review", "key": "review:3.2#1-r1", "by": "阶段", "stage": "3.2", "attempt": 1,
                "refs": ["brief:3.2#1"], "at": r1_at, "round": 1, "pass": False, "blocking": 1,
                "blocking_items": [{"anchor": "TE-4", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial"}],
            })
            _add_rec(self.forge, ref, {
                "v": 1, "kind": "review", "key": "review:3.2#1-r2", "by": "阶段", "stage": "3.2", "attempt": 1,
                "refs": ["brief:3.2#1"], "at": r2_at, "round": 2, "pass": False, "blocking": 1,
                "blocking_items": [{"anchor": "TE-4", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_unfixed"}],
            })
            _add_rec(self.forge, ref, {
                "v": 1, "kind": "receipt", "key": "receipt:3.2#1", "by": "阶段", "stage": "3.2", "attempt": 1,
                "refs": ["brief:3.2#1"], "at": rcpt_at, "status": "卡住", "reason": "卡住",
                "checks": [{"id": "C1", "ok": False, "evidence": "blocked"}],
            })
            _add_rec(self.forge, ref, {
                "v": 1, "kind": "stopped", "key": "stopped:brief:3.2#1", "by": "调度", "stage": "3.2", "attempt": 1,
                "refs": ["brief:3.2#1", "receipt:3.2#1"], "at": stopped_at,
                "brief": "brief:3.2#1", "reason": "正常交回",
            })
            snap_p = self.root / f"snap-{iss['number']}.json"
            snap_p.write_text(
                json.dumps({
                    "v": 1,
                    "trusted": True,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "sessions": {
                        f"{ref}:brief:3.2#1": {
                            "state": "exited",
                            "turns": 10,
                            "cost_usd": 4.0,
                            "active_spans": [{"start": span_start, "end": span_end}],
                        }
                    },
                }),
                encoding="utf-8",
            )
            return ref, snap_p

        # Counterexample 1: R1, R2, and receipt all stamped at 14:38:59Z while active_span ends 3 min later
        ref_same, snap_same = _make_mixed_issue(
            "同秒交回误拆反例",
            r1_at="2026-12-01T14:38:59Z",
            r2_at="2026-12-01T14:38:59Z",
            rcpt_at="2026-12-01T14:38:59Z",
            stopped_at="2026-12-01T14:40:11Z",
            span_start="2026-12-01T14:08:59Z",
            span_end="2026-12-01T14:41:59Z",
        )
        rc_m1, out_m1, err_m1 = _run_cli_inproc(
            [*base_cli, "--host-sessions", str(snap_same), "retro", "metrics", "--issue", ref_same, "--json"],
            cwd=self.root, home=self.home,
        )
        self.assertEqual(rc_m1, 0, err_m1)
        db_same = json.loads(out_m1)["duration_bottlenecks"]["duration_breakdown"]
        for seg in ("有效施工", "审稿返工"):
            self.assertEqual(db_same[seg]["seconds"], NOT_PROVIDED, f"{seg}: {db_same}")
            self.assertEqual(db_same[seg]["active_seconds"], NOT_PROVIDED, f"{seg}: {db_same}")
            self.assertEqual(db_same[seg]["ledger_seconds"], NOT_PROVIDED, f"{seg}: {db_same}")

        rc_s1, out_s1, err_s1 = _run_cli_inproc(
            [*base_cli, "--host-sessions", str(snap_same), "status", "--issue", ref_same, "--json"],
            cwd=self.root, home=self.home,
        )
        self.assertEqual(rc_s1, 0, err_s1)
        s1_payload = json.loads(out_s1)
        assert_valid_status_v1(s1_payload)
        self.assertEqual(s1_payload["issues"][0]["duration_breakdown"], db_same)

        # Counterexample 2: R1 == R2 same second even when receipt is later -> still unprovable split
        ref_r12, snap_r12 = _make_mixed_issue(
            "R1与R2同秒反例",
            r1_at="2026-12-01T14:30:00Z",
            r2_at="2026-12-01T14:30:00Z",
            rcpt_at="2026-12-01T14:38:59Z",
            stopped_at="2026-12-01T14:40:00Z",
            span_start="2026-12-01T14:00:00Z",
            span_end="2026-12-01T14:39:00Z",
        )
        m_r12 = collect_issue_retro_metrics(
            self.forge, self.config, ref_r12, host_store=FileHostSessionStore(snap_r12)
        )
        db_r12 = m_r12["duration_bottlenecks"]["duration_breakdown"]
        self.assertEqual(db_r12["有效施工"]["seconds"], NOT_PROVIDED)
        self.assertEqual(db_r12["审稿返工"]["seconds"], NOT_PROVIDED)

        # Positive control: independent R1 strictly earlier than R2 and receipt -> exact split preserved
        ref_ok, snap_ok = _make_mixed_issue(
            "独立R1边界正向对照",
            r1_at="2026-12-01T14:20:00Z",
            r2_at="2026-12-01T14:35:00Z",
            rcpt_at="2026-12-01T14:38:59Z",
            stopped_at="2026-12-01T14:40:00Z",
            span_start="2026-12-01T14:00:00Z",
            span_end="2026-12-01T14:40:00Z",
        )
        rc_m2, out_m2, err_m2 = _run_cli_inproc(
            [*base_cli, "--host-sessions", str(snap_ok), "retro", "metrics", "--issue", ref_ok, "--json"],
            cwd=self.root, home=self.home,
        )
        self.assertEqual(rc_m2, 0, err_m2)
        db_ok = json.loads(out_m2)["duration_bottlenecks"]["duration_breakdown"]
        self.assertEqual(db_ok["有效施工"]["active_seconds"], 1200.0)
        self.assertEqual(db_ok["有效施工"]["ledger_seconds"], 1200.0)
        self.assertEqual(db_ok["审稿返工"]["active_seconds"], 1200.0)
        self.assertEqual(db_ok["审稿返工"]["ledger_seconds"], 1139.0)

        rc_s2, out_s2, err_s2 = _run_cli_inproc(
            [*base_cli, "--host-sessions", str(snap_ok), "status", "--issue", ref_ok, "--json"],
            cwd=self.root, home=self.home,
        )
        self.assertEqual(rc_s2, 0, err_s2)
        s2_payload = json.loads(out_s2)
        assert_valid_status_v1(s2_payload)
        self.assertEqual(s2_payload["issues"][0]["duration_breakdown"], db_ok)

    def test_te4_multi_issue_total_deduplicates_mixed_r2_and_shared_mgmt_preserving_bucket_degradation(self) -> None:
        # Issue A has 6 unique unit sessions (including 1 mixed R2 session 3.2#1) totaling $18
        ref_a = _seed_telemetry_issue(self.forge, include_mixed_r2=True)
        # Issue B has 1 unique unit session totaling $2 (7 unique unit sessions = $20)
        iss_b = self.forge.create_issue(repo=REPO, title="跨单总账对照B", body="init", assignee=OWNER, labels=["loop"])
        ref_b = iss_b["ref"]
        _add_rec(self.forge, ref_b, {
            "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
            "at": "2026-12-01T00:00:00Z", "owner": OWNER, "source": "用户", "repos": [REPO],
            "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
        })
        _add_rec(self.forge, ref_b, {
            "v": 1, "kind": "brief", "key": "brief:2#1", "by": "调度", "stage": "2", "attempt": 1,
            "refs": ["intake"], "at": "2026-12-01T00:10:00Z", "session": "阶段", "done_when": ["C1"],
        })
        _add_rec(self.forge, ref_b, {
            "v": 1, "kind": "receipt", "key": "receipt:2#1", "by": "阶段", "stage": "2", "attempt": 1,
            "refs": ["brief:2#1"], "at": "2026-12-01T00:20:00Z", "status": "完成",
            "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
        })
        _add_rec(self.forge, ref_b, {
            "v": 1, "kind": "close", "key": "close", "by": "搭档", "stage": "",
            "refs": ["receipt:2#1"], "at": "2026-12-01T00:30:00Z", "result": "完成", "reason": "done",
        })

        snap_full_data = {
            "v": 1,
            "trusted": True,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "sessions": {
                f"{ref_a}:brief:2#1": {"state": "exited", "turns": 4, "cost_usd": 1.0},
                f"{ref_a}:brief:3.1#1": {"state": "exited", "turns": 6, "cost_usd": 2.0},
                f"{ref_a}:brief:3.1#2": {"state": "exited", "turns": 5, "cost_usd": 3.0},
                f"{ref_a}:brief:裁决:3.1#1#1": {"state": "exited", "turns": 2, "cost_usd": 0.5},
                f"{ref_a}:brief:3.修-B1#1": {"state": "exited", "turns": 3, "cost_usd": 1.5},
                f"{ref_a}:brief:3.2#1": {"state": "exited", "turns": 8, "cost_usd": 10.0},
                f"{ref_b}:brief:2#1": {"state": "exited", "turns": 2, "cost_usd": 2.0},
            },
            "management_sessions": {
                "shared-sched": {
                    "role": "scheduler",
                    "issue_scope": [ref_a, ref_b],
                    "turns": 10,
                    "cost_usd": 10.0,
                    "active_spans": [{"start": "2026-12-01T00:00:00Z", "end": "2026-12-01T00:05:00Z"}],
                }
            },
        }
        snap_full = self.root / "snap-mixed-shared.json"
        snap_full.write_text(json.dumps(snap_full_data, ensure_ascii=False), encoding="utf-8")

        base_cli = [
            "--forge", "fake",
            "--store", str(self.store_path),
            "--config", str(self.config_path),
            "--host-sessions", str(snap_full),
        ]
        rc_ab, out_ab, err_ab = _run_cli_inproc(
            [*base_cli, "retro", "metrics", "--issue", ref_a, "--issue", ref_b, "--json"],
            cwd=self.root, home=self.home,
        )
        self.assertEqual(rc_ab, 0, err_ab)
        cb_sum = json.loads(out_ab)["summary"]["cost_efficiency"]["cost_breakdown"]
        # 7 unique unit sessions ($20) + 1 deduplicated shared management session ($10) = 8 sessions, $30
        self.assertEqual(cb_sum["total"]["sessions"], 8)
        self.assertEqual(cb_sum["total"]["covered_sessions"], 8)
        self.assertEqual(cb_sum["total"]["turns"], 40)
        self.assertEqual(cb_sum["total"]["cost_usd"], 30.0)
        self.assertEqual(cb_sum["控制面"]["sessions"], 1)
        self.assertEqual(cb_sum["控制面"]["cost_usd"], 10.0)
        # Unsplittable mixed-R2 buckets still degrade honestly to NOT_PROVIDED
        self.assertEqual(cb_sum["有效交付"]["cost_usd"], NOT_PROVIDED)
        self.assertEqual(cb_sum["审稿返工"]["cost_usd"], NOT_PROVIDED)

        # Single-issue status --json must remain schema-valid and match retro metrics exactly
        rc_ma, out_ma, err_ma = _run_cli_inproc(
            [*base_cli, "retro", "metrics", "--issue", ref_a, "--json"], cwd=self.root, home=self.home
        )
        self.assertEqual(rc_ma, 0, err_ma)
        ma_data = json.loads(out_ma)
        rc_sa, out_sa, err_sa = _run_cli_inproc(
            [*base_cli, "status", "--issue", ref_a, "--json"], cwd=self.root, home=self.home
        )
        self.assertEqual(rc_sa, 0, err_sa)
        sa_data = json.loads(out_sa)
        assert_valid_status_v1(sa_data)
        self.assertEqual(sa_data["issues"][0]["cost_breakdown"], ma_data["cost_efficiency"]["cost_breakdown"])
        self.assertEqual(sa_data["issues"][0]["duration_breakdown"], ma_data["duration_bottlenecks"]["duration_breakdown"])

        # Partial-coverage control: dropping cost_usd on one unit session must degrade total cost_usd
        snap_partial_data = json.loads(json.dumps(snap_full_data))
        snap_partial_data["sessions"][f"{ref_b}:brief:2#1"].pop("cost_usd")
        snap_partial = self.root / "snap-mixed-shared-partial.json"
        snap_partial.write_text(json.dumps(snap_partial_data, ensure_ascii=False), encoding="utf-8")
        rc_p, out_p, err_p = _run_cli_inproc(
            [
                "--forge", "fake", "--store", str(self.store_path), "--config", str(self.config_path),
                "--host-sessions", str(snap_partial),
                "retro", "metrics", "--issue", ref_a, "--issue", ref_b, "--json",
            ],
            cwd=self.root, home=self.home,
        )
        self.assertEqual(rc_p, 0, err_p)
        cb_part = json.loads(out_p)["summary"]["cost_efficiency"]["cost_breakdown"]
        self.assertEqual(cb_part["total"]["sessions"], 8)
        self.assertEqual(cb_part["total"]["covered_sessions"], 7)
        self.assertEqual(cb_part["total"]["cost_usd"], NOT_PROVIDED)


class TestTE6ReviewContainmentBalanceAndLegacyLedgers(unittest.TestCase):
    def test_te6_modern_ledger_bilateral_containment_grouping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            forge = FakeForge(Path(tmp) / "store.json")
            cfg = {"owner": OWNER, "repos": [REPO]}
            iss = forge.create_issue(repo=REPO, title="审稿遏制平衡测试", body="init", assignee=OWNER, labels=["loop"])
            ref = iss["ref"]
            _add_rec(forge, ref, {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T00:00:00Z", "owner": OWNER, "source": "用户", "repos": [REPO],
                "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": ["intake"],
                "at": "2026-12-01T00:02:00Z", "version": 1, "hash": "a" * 64, "design_hash": "a" * 64,
                "te_hash": "b" * 64, "origin": "现成", "missing": [],
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": ["intake"],
                "at": "2026-12-01T00:05:00Z", "version": 1, "tier": "定型", "review_limit": 2,
                "stages": [
                    {"id": "3.1", "name": "交付1"},
                    {"id": "4", "name": "验证"},
                    {"id": "5", "name": "上线"},
                ],
                "gates": {"进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
                "confirm": {"需求设计": "关", "测试期望": "关", "确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
                "retro": True,
            })
            # 3.1#1: R1 (r1_initial) + R2 (r1_unfixed + normal_entry_contract_miss) -> ruling 返工
            _add_rec(forge, ref, {
                "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                "refs": ["plan:v1"], "at": "2026-12-01T01:00:00Z", "session": "阶段", "done_when": ["C1"],
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "review", "key": "review:3.1#1-r1", "by": "阶段", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1"], "at": "2026-12-01T01:20:00Z", "round": 1, "pass": False, "blocking": 1,
                "blocking_items": [{"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial"}],
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "review", "key": "review:3.1#1-r2", "by": "阶段", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1"], "at": "2026-12-01T01:40:00Z", "round": 2, "pass": False, "blocking": 2,
                "blocking_items": [
                    {"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_unfixed"},
                    {"anchor": "AC-2", "trigger_surface": "normal_repo_workflow", "scope_origin": "normal_entry_contract_miss"},
                ],
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1"], "at": "2026-12-01T01:50:00Z", "status": "卡住", "reason": "审稿触限",
                "checks": [{"id": "C1", "ok": False, "evidence": "blocked"}],
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1", "receipt:3.1#1"], "at": "2026-12-01T01:51:00Z",
                "brief": "brief:3.1#1", "reason": "正常交回",
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "brief", "key": "brief:裁决:review:3.1#1-r2#1", "by": "调度",
                "stage": "裁决:review:3.1#1-r2", "attempt": 1,
                "refs": ["review:3.1#1-r2", "receipt:3.1#1"], "at": "2026-12-01T01:55:00Z",
                "session": "裁决", "done_when": ["R1"],
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "ruling", "key": "ruling:裁决:review:3.1#1-r2#1", "by": "裁决",
                "stage": "裁决:review:3.1#1-r2", "attempt": 1,
                "refs": ["brief:裁决:review:3.1#1-r2#1"], "at": "2026-12-01T02:00:00Z", "outcome": "返工",
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "stopped", "key": "stopped:brief:裁决:review:3.1#1-r2#1", "by": "调度",
                "stage": "裁决:review:3.1#1-r2", "attempt": 1,
                "refs": ["brief:裁决:review:3.1#1-r2#1", "ruling:裁决:review:3.1#1-r2#1"],
                "at": "2026-12-01T02:01:00Z", "brief": "brief:裁决:review:3.1#1-r2#1", "reason": "正常交回",
            })
            # 3.1#2 (rework attempt >= 2): R1 blocking (r1_fix_regression) -> ruling 超出授权 -> user confirm 放行!
            _add_rec(forge, ref, {
                "v": 1, "kind": "brief", "key": "brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2,
                "refs": ["ruling:裁决:review:3.1#1-r2#1"], "at": "2026-12-01T02:10:00Z", "session": "阶段", "done_when": ["C1"],
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "review", "key": "review:3.1#2-r1", "by": "阶段", "stage": "3.1", "attempt": 2,
                "refs": ["brief:3.1#2"], "at": "2026-12-01T02:20:00Z", "round": 1, "pass": False, "blocking": 1,
                "blocking_items": [{"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_fix_regression"}],
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "receipt", "key": "receipt:3.1#2", "by": "阶段", "stage": "3.1", "attempt": 2,
                "refs": ["brief:3.1#2"], "at": "2026-12-01T02:25:00Z", "status": "卡住", "reason": "争议",
                "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "stopped", "key": "stopped:brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2,
                "refs": ["brief:3.1#2", "receipt:3.1#2"], "at": "2026-12-01T02:26:00Z",
                "brief": "brief:3.1#2", "reason": "正常交回",
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "brief", "key": "brief:裁决:receipt:3.1#2#1", "by": "调度",
                "stage": "裁决:receipt:3.1#2", "attempt": 1,
                "refs": ["receipt:3.1#2"], "at": "2026-12-01T02:30:00Z", "session": "裁决", "done_when": ["R1"],
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "ruling", "key": "ruling:裁决:receipt:3.1#2#1", "by": "裁决",
                "stage": "裁决:receipt:3.1#2", "attempt": 1,
                "refs": ["brief:裁决:receipt:3.1#2#1"], "at": "2026-12-01T02:35:00Z", "outcome": "超出授权",
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "stopped", "key": "stopped:brief:裁决:receipt:3.1#2#1", "by": "调度",
                "stage": "裁决:receipt:3.1#2", "attempt": 1,
                "refs": ["brief:裁决:receipt:3.1#2#1", "ruling:裁决:receipt:3.1#2#1"],
                "at": "2026-12-01T02:35:30Z", "brief": "brief:裁决:receipt:3.1#2#1", "reason": "正常交回",
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "ask", "key": "ask:待您裁决:裁决:receipt:3.1#2#1", "by": "调度",
                "stage": "裁决:receipt:3.1#2", "attempt": 1,
                "refs": ["ruling:裁决:receipt:3.1#2#1"], "at": "2026-12-01T02:36:00Z",
                "topic": "待您裁决", "options": ["放行", "返工"],
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "confirm", "key": "confirm:ask:待您裁决:裁决:receipt:3.1#2#1", "by": "用户",
                "stage": "裁决:receipt:3.1#2", "attempt": 1,
                "refs": ["ask:待您裁决:裁决:receipt:3.1#2#1"], "at": "2026-12-01T02:40:00Z", "choice": "放行",
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "confirm",
                "key": f"confirm:自动:合并进基线:3.1#2:{pr_token('team/api#22')}:22222222",
                "by": "偏好", "stage": "3.1", "attempt": 2, "refs": ["receipt:3.1#2"],
                "at": "2026-12-01T02:45:00Z", "decision": "同意", "pr": "team/api#22", "head": "22222222bbbb",
            })
            forge.set_pr(
                ref, "3.1#2", pr_id="team/api#22", repo=REPO,
                branch="loopwork/team+api-1-3.1-r1", base_branch="loop/team+api-1-main",
                head="22222222bbbb", state="open", required_ci={"pytest": "pass"},
            )
            forge.merge_pr(
                ref, "3.1#2", repo=REPO, pr_id="team/api#22",
                expected_head="22222222bbbb", expected_base_branch="loop/team+api-1-main",
            )
            # Stage 4 finds P1 (stage4_defect_count=1); Stage 5 finds P2 (post_merge_escape_count=1)
            _add_rec(forge, ref, {
                "v": 1, "kind": "brief", "key": "brief:4#1", "by": "调度", "stage": "4", "attempt": 1,
                "refs": ["confirm:ask:待您裁决:裁决:receipt:3.1#2#1"], "at": "2026-12-01T03:00:00Z",
                "session": "阶段", "done_when": ["C1"],
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "problem", "key": "problem:P1:1", "by": "阶段", "stage": "4", "attempt": 1,
                "refs": ["brief:4#1"], "at": "2026-12-01T03:10:00Z", "pid": "P1", "triage": "修", "state": "待修", "baseline": "loop/b",
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "receipt", "key": "receipt:4#1", "by": "阶段", "stage": "4", "attempt": 1,
                "refs": ["brief:4#1"], "at": "2026-12-01T03:12:00Z", "status": "完成", "result": "有问题",
                "checks": [{"id": "C1", "ok": True, "evidence": "recorded P1"}],
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "stopped", "key": "stopped:brief:4#1", "by": "调度", "stage": "4", "attempt": 1,
                "refs": ["brief:4#1", "receipt:4#1"], "at": "2026-12-01T03:13:00Z", "brief": "brief:4#1", "reason": "正常交回",
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "brief", "key": "brief:5#1", "by": "调度", "stage": "5", "attempt": 1,
                "refs": ["receipt:4#1"], "at": "2026-12-01T03:20:00Z", "session": "阶段", "done_when": ["R1"],
            })
            _add_rec(forge, ref, {
                "v": 1, "kind": "problem", "key": "problem:P2:1", "by": "搭档", "stage": "", "refs": ["brief:5#1"],
                "at": "2026-12-01T03:30:00Z", "pid": "P2", "triage": "修", "state": "待修", "baseline": "loop/b",
            })

            metrics = collect_issue_retro_metrics(forge, cfg, ref)
            rcb = metrics["review_containment_balance"]
            self.assertFalse(rcb["legacy_degraded"])
            self.assertIsNone(rcb["degraded_reason"])

            under = rcb["under_containment_signals"]
            self.assertEqual(under["r2_plus_blocking_rounds"], 1)
            self.assertEqual(under["r2_plus_blocking_items"], 2)
            self.assertEqual(under["rework_attempt_blocking_rounds"], 1)
            self.assertEqual(under["rework_attempt_blocking_items"], 1)
            self.assertEqual(under["r2_or_rework_blocking_rounds"], 2)
            self.assertEqual(under["r2_or_rework_blocking_items"], 3)
            self.assertEqual(
                under["by_scope_origin"],
                {
                    "normal_entry_contract_miss": 1,
                    "r1_fix_regression": 1,
                    "r1_unfixed": 1,
                },
            )
            self.assertEqual(under["ruling_rate"]["rulings"], 2)
            self.assertEqual(under["ruling_rate"]["repeat_rulings"], 1)
            self.assertEqual(under["ruling_rate"]["unit_attempts"], 4)
            self.assertEqual(under["ruling_rate"]["rate"], 0.5)
            self.assertEqual(under["ruling_rate"]["repeat_rate"], 0.25)
            self.assertEqual(under["blocking_reviews_total"], 3)
            self.assertEqual(under["override_pass_ratio"]["overridden"], 1)
            self.assertEqual(under["override_pass_ratio"]["total"], 2)
            self.assertEqual(under["override_pass_ratio"]["rate"], 0.5)
            # 3.1#1 had r1_initial blocking and was sent to rework (not overridden); no cost snapshot -> NOT_PROVIDED
            self.assertEqual(under["r1_initial_override_ratio"], {"overridden": 0, "total": 1, "rate": 0.0})
            self.assertEqual(under["cost_per_blocking_round_usd"], NOT_PROVIDED)

            # With cost snapshot on all rework sessions (3.1#2 + rulings), cost_per_blocking_round_usd is exact
            snap_with_rework_cost = HostSessionSnapshot(
                trusted=True,
                sessions={
                    f"{ref}:brief:3.1#2": {"state": "exited", "cost_usd": 2.0},
                    f"{ref}:brief:裁决:review:3.1#1-r2#1": {"state": "exited", "cost_usd": 0.5},
                    f"{ref}:brief:裁决:receipt:3.1#2#1": {"state": "exited", "cost_usd": 0.5},
                },
            )
            m_with_cost = collect_issue_retro_metrics(forge, cfg, ref, host_sessions=snap_with_rework_cost)
            self.assertEqual(
                m_with_cost["review_containment_balance"]["under_containment_signals"]["cost_per_blocking_round_usd"],
                NOT_PROVIDED,  # 3.1#1 is a mixed_r2 session so rework bucket cost is intentionally NOT_PROVIDED
            )

            over = rcb["over_containment_signals"]
            self.assertEqual(over["stage4_defect_count"], 1)
            self.assertEqual(over["post_merge_escape_count"], 1)
            self.assertEqual(over["total_escaped_defects"], 2)
            self.assertEqual(over["normal_entry_contract_miss_count"], 1)

            # Separate pure-rework + r1_initial override fixture verifies exact rate=1.0 and cost_per_blocking_round_usd
            iss_ov = forge.create_issue(repo=REPO, title="R1初始放行与单轮拦截成本", body="init", assignee=OWNER, labels=["loop"])
            ref_ov = iss_ov["ref"]
            _add_rec(forge, ref_ov, {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "at": "2026-12-01T00:00:00Z", "owner": OWNER, "source": "用户", "repos": [REPO],
                "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            })
            _add_rec(forge, ref_ov, {
                "v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": ["intake"],
                "at": "2026-12-01T00:02:00Z", "version": 1, "hash": "a" * 64, "design_hash": "a" * 64,
                "te_hash": "b" * 64, "origin": "现成", "missing": [],
            })
            _add_rec(forge, ref_ov, {
                "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": ["intake"],
                "at": "2026-12-01T00:05:00Z", "version": 1, "tier": "定型", "review_limit": 2,
                "stages": [{"id": "3.1", "name": "交付1"}],
                "gates": {"进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
                "confirm": {"需求设计": "关", "测试期望": "关", "确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
                "retro": True,
            })
            _add_rec(forge, ref_ov, {
                "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                "refs": ["plan:v1"], "at": "2026-12-01T00:10:00Z", "session": "阶段", "done_when": ["C1"],
            })
            _add_rec(forge, ref_ov, {
                "v": 1, "kind": "review", "key": "review:3.1#1-r1", "by": "阶段", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1"], "at": "2026-12-01T00:20:00Z", "round": 1, "pass": False, "blocking": 1,
                "blocking_items": [{"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial"}],
            })
            _add_rec(forge, ref_ov, {
                "v": 1, "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1"], "at": "2026-12-01T00:25:00Z", "status": "卡住", "reason": "争议",
                "checks": [{"id": "C1", "ok": False, "evidence": "disputed"}],
            })
            _add_rec(forge, ref_ov, {
                "v": 1, "kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1", "receipt:3.1#1"], "at": "2026-12-01T00:26:00Z",
                "brief": "brief:3.1#1", "reason": "正常交回",
            })
            _add_rec(forge, ref_ov, {
                "v": 1, "kind": "brief", "key": "brief:裁决:receipt:3.1#1#1", "by": "调度",
                "stage": "裁决:receipt:3.1#1", "attempt": 1, "refs": ["receipt:3.1#1"],
                "at": "2026-12-01T00:30:00Z", "session": "裁决", "done_when": ["R1"],
            })
            _add_rec(forge, ref_ov, {
                "v": 1, "kind": "ruling", "key": "ruling:裁决:receipt:3.1#1#1", "by": "裁决",
                "stage": "裁决:receipt:3.1#1", "attempt": 1, "refs": ["brief:裁决:receipt:3.1#1#1"],
                "at": "2026-12-01T00:35:00Z", "outcome": "放行",
            })
            snap_ov = HostSessionSnapshot(
                trusted=True,
                sessions={
                    f"{ref_ov}:brief:3.1#1": {"state": "exited", "cost_usd": 1.0},
                    f"{ref_ov}:brief:裁决:receipt:3.1#1#1": {"state": "exited", "cost_usd": 0.6},
                },
            )
            m_ov = collect_issue_retro_metrics(forge, cfg, ref_ov, host_sessions=snap_ov)
            u_ov = m_ov["review_containment_balance"]["under_containment_signals"]
            self.assertEqual(u_ov["r1_initial_override_ratio"], {"overridden": 1, "total": 1, "rate": 1.0})
            self.assertEqual(u_ov["cost_per_blocking_round_usd"], 0.6)

            # Verify zero host/model bindings in serialized metrics JSON
            self.assertEqual(check_no_host_or_model_binding(json.dumps(metrics, ensure_ascii=False)), [])

    def test_te6_historical_legacy_ledgers_168_175_183_degrade_gracefully(self) -> None:
        fixture_path = REPO_ROOT / "gate" / "tests" / "fixtures" / "historical_ledgers_168_175_183.json"
        raw_fixtures = json.loads(fixture_path.read_text(encoding="utf-8"))
        collected: list[dict[str, Any]] = []

        for iss_num in ("168", "175", "183"):
            item = raw_fixtures[iss_num]
            comments = [
                {
                    "id": rec["id"],
                    "author": rec["author"],
                    "body": render_record_comment(item["title"], rec["record"], rec.get("body_prose") or "历史"),
                    "created_at": rec["record"].get("at"),
                }
                for rec in item["records"]
            ]
            issue_dict = {
                "repo": item["repo"],
                "number": item["number"],
                "ref": item["ref"],
                "title": item["title"],
                "state": item["state"],
                "assignee": item["owner"],
                "assignees": [item["owner"]],
                "labels": item["labels"],
                "prs": item.get("prs") or {},
                "merged_prs": item.get("merged_prs") or {},
                "comments": comments,
            }
            m = collect_issue_retro_metrics(
                None,
                {"owner": item["owner"], "repos": [item["repo"]]},
                issue_dict,
                hydrate=False,
            )
            collected.append(m)
            rcb = m["review_containment_balance"]
            self.assertTrue(rcb["legacy_degraded"], f"#{iss_num} should be legacy_degraded")
            self.assertEqual(rcb["under_containment_signals"]["by_scope_origin"], NOT_PROVIDED)
            self.assertEqual(
                rcb["under_containment_signals"]["r1_initial_override_ratio"],
                {"overridden": NOT_PROVIDED, "total": NOT_PROVIDED, "rate": NOT_PROVIDED},
            )
            self.assertEqual(rcb["under_containment_signals"]["cost_per_blocking_round_usd"], NOT_PROVIDED)
            self.assertEqual(rcb["over_containment_signals"]["normal_entry_contract_miss_count"], NOT_PROVIDED)

        agg = aggregate_retro_metrics(collected)
        agg_rcb = agg["review_containment_balance"]
        self.assertTrue(agg_rcb["legacy_degraded"])
        self.assertEqual(agg_rcb["under_containment_signals"]["by_scope_origin"], NOT_PROVIDED)
        self.assertEqual(agg_rcb["over_containment_signals"]["normal_entry_contract_miss_count"], NOT_PROVIDED)
        self.assertGreater(agg_rcb["under_containment_signals"]["r2_or_rework_blocking_rounds"], 0)


class TestTE7ScientificRetroHardGateAndLegacyCompatibility(unittest.TestCase):
    def test_te7_valid_json_markdown_and_builtin_templates_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()

            rep = _valid_scientific_report()
            json_path = root / "valid.json"
            json_path.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
            rc_j, out_j, err_j = _run_cli_inproc(
                ["retro", "validate", "--file", str(json_path), "--json"], cwd=root, home=home
            )
            self.assertEqual(rc_j, 0, f"{out_j}\n{err_j}")
            self.assertTrue(json.loads(out_j)["ok"])

            md_path = root / "valid.md"
            md_path.write_text(
                "# 科学复盘\n\n<!-- retro:v1\n" + json.dumps(rep, ensure_ascii=False, indent=2) + "\n-->\n",
                encoding="utf-8",
            )
            rc_m, out_m, err_m = _run_cli_inproc(
                ["retro", "validate", "--file", str(md_path), "--json"], cwd=root, home=home
            )
            self.assertEqual(rc_m, 0, f"{out_m}\n{err_m}")
            self.assertTrue(json.loads(out_m)["ok"])

            # Built-in templates: retro.json (via loop template retro --validate) and retro.md
            rc_tpl, out_tpl, err_tpl = _run_cli_inproc(
                ["template", "retro", "--validate", "--json"], cwd=root, home=home
            )
            self.assertEqual(rc_tpl, 0, f"{out_tpl}\n{err_tpl}")
            self.assertTrue(json.loads(out_tpl)["ok"])

            retro_json_tpl = load_template("retro", loop_home=home)
            self.assertEqual(check_no_host_or_model_binding(retro_json_tpl["content"]), [])
            self.assertEqual(find_local_machine_path_leaks(retro_json_tpl["content"]), [])

            retro_md_path = TEMPLATES_REPO_DIR / "retro.md"
            self.assertTrue(retro_md_path.is_file(), "templates/retro.md must exist")
            retro_md_text = retro_md_path.read_text(encoding="utf-8")
            self.assertEqual(validate_retro_input(retro_md_text, suffix=".md"), [])
            self.assertEqual(check_no_host_or_model_binding(retro_md_text), [])
            self.assertEqual(find_local_machine_path_leaks(retro_md_text), [])
            rc_tmd, out_tmd, err_tmd = _run_cli_inproc(
                ["retro", "validate", "--file", str(retro_md_path), "--json"], cwd=root, home=home
            )
            self.assertEqual(rc_tmd, 0, f"{out_tmd}\n{err_tmd}")

    def test_te7_rejects_missing_sections_bad_enums_path_leaks_and_decision18_bindings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()

            def _assert_rejected(mutator_name: str, report_obj: dict[str, Any], expected_substr: str) -> None:
                p = root / f"bad-{mutator_name}.json"
                p.write_text(json.dumps(report_obj, ensure_ascii=False), encoding="utf-8")
                rc, out, _ = _run_cli_inproc(
                    ["retro", "validate", "--file", str(p), "--json"], cwd=root, home=home
                )
                self.assertEqual(rc, 1, f"{mutator_name} should fail rc=1, got {out}")
                payload = json.loads(out)
                self.assertFalse(payload["ok"])
                self.assertTrue(
                    any(expected_substr in e for e in payload["errors"]),
                    f"{mutator_name}: expected {expected_substr!r} in {payload['errors']}",
                )

            # 1) Missing each mandatory section
            for sec in ("problem_framing", "baseline_comparison", "review_containment_balance", "next_experiment"):
                bad = _valid_scientific_report()
                bad.pop(sec)
                _assert_rejected(f"missing-{sec}", bad, sec)

            # 2) Missing subfields
            bad_conf = _valid_scientific_report()
            bad_conf["problem_framing"]["excluded_confounders"] = []
            _assert_rejected("empty-confounders", bad_conf, "excluded_confounders")

            bad_rb = _valid_scientific_report()
            bad_rb["next_experiment"]["rollback_criteria"] = "   "
            _assert_rejected("empty-rollback", bad_rb, "rollback_criteria")

            # 3) Invalid enums
            bad_cmp = _valid_scientific_report()
            bad_cmp["baseline_comparison"]["comparison_type"] = "拍脑袋对比"
            _assert_rejected("bad-comparison-type", bad_cmp, "comparison_type")

            bad_cal = _valid_scientific_report()
            bad_cal["review_containment_balance"]["calibration"] = "加倍严控"
            _assert_rejected("bad-calibration", bad_cal, "calibration")

            # 4) Local machine path leaks (POSIX /Users, /opt, ~/, and Windows D:\...)
            for p_tag, p_val in (
                ("local-path-users", "见 /Users/alice/secret/repo/log.txt"),
                ("local-path-opt", "产物位于 /opt/company/project/result.json"),
                ("local-path-win", r"产物位于 D:\work\private-project\result.json"),
                ("local-path-tilde", "配置见 ~/private/notes.md"),
            ):
                bad_path = _valid_scientific_report()
                bad_path["problem_framing"]["essential_problem"] = p_val
                _assert_rejected(p_tag, bad_path, "未脱敏本机路径")

            # Verify legitimate repo-relative paths and web URLs still pass
            ok_rel = _valid_scientific_report()
            ok_rel["problem_framing"]["essential_problem"] = (
                "见 src/xxn_lite_loop/retro_validate.py 与 https://github.com/xxn971205/xxn-lite-loop"
            )
            ok_rel_p = root / "ok-rel.json"
            ok_rel_p.write_text(json.dumps(ok_rel, ensure_ascii=False), encoding="utf-8")
            rc_rel, out_rel, _ = _run_cli_inproc(
                ["retro", "validate", "--file", str(ok_rel_p), "--json"], cwd=root, home=home
            )
            self.assertEqual(rc_rel, 0, out_rel)

            # 5) Decision #18 host/model/pricing-table bindings (including expanded variants)
            for tag, text_val, expected_err in (
                ("host-name", "切换 Claude Code 宿主参数", "宿主/模型"),
                ("model-name", "固定绑定 gpt-5 模型", "宿主/模型"),
                ("model-qwen", "模型固定使用 Qwen3-32B", "决定清单第 18 条"),
                ("model-phrase", "建议强制指定模型执行全部阶段", "决定清单第 18 条"),
                ("pricing-slash", "按 $3.0/1M 价格表折算费用", "决定清单第 18 条"),
                ("pricing-per-1m", "输入 $5 per 1M tokens 估算成本", "决定清单第 18 条"),
                ("pricing-cn", "输入单价 10 元/百万 token", "决定清单第 18 条"),
            ):
                bad_bind = _valid_scientific_report()
                bad_bind["next_experiment"]["success_criteria"] = text_val
                _assert_rejected(tag, bad_bind, expected_err)

            # 6) Markdown prose outside JSON block with host binding or local path is also blocked
            for md_tag, md_line in (
                ("host-prose", "使用 Claude Code 跑的"),
                ("opt-prose", "产物在 /opt/company/project/result.json"),
                ("win-prose", r"产物在 D:\work\private-project\result.json"),
            ):
                md_leak = root / f"bad-{md_tag}.md"
                md_leak.write_text(
                    f"# 复盘\n{md_line}\n\n<!-- retro:v1\n"
                    + json.dumps(_valid_scientific_report(), ensure_ascii=False)
                    + "\n-->\n",
                    encoding="utf-8",
                )
                rc_ml, out_ml, _ = _run_cli_inproc(
                    ["retro", "validate", "--file", str(md_leak), "--json"], cwd=root, home=home
                )
                self.assertEqual(rc_ml, 1, f"{md_tag}: {out_ml}")
                self.assertFalse(json.loads(out_ml)["ok"])

    def test_te7_rejects_custom_root_posix_paths_and_allows_urls_relative_and_slash_prose(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()

            for tag, leak_text in (
                ("custom-workspace", "产物位于 /workspace/alice/project/result.json"),
                ("custom-data", "日志路径：/data/team/app/error.log"),
                ("custom-srv2", "构建输出 /srv2/builds/run.log"),
                ("custom-cap", "位置 /CustomRoot/SubDir/file.py"),
                ("custom-glued-cn", "产物在/workspace/team/out.json"),
                ("custom-glued-2seg", "目录在/workspace/team"),
                ("custom-glued-cap", "结果在/Workspace/Team/report.json"),
                ("custom-glued-file-uri-cn", "结果在file:///数据/项目/报告.json"),
                ("custom-glued-cn-ext", "结果在/数据/项目/报告.json"),
                ("custom-glued-after-slash-prose", "先按工程结构/校验/CI 复核，结果在/workspace/team"),
                ("custom-file-uri", "见 file:///custom/dir/report.txt"),
                ("custom-dir-multi", "目录 /myroot/team/service"),
            ):
                bad = _valid_scientific_report()
                bad["problem_framing"]["essential_problem"] = leak_text
                p_json = root / f"bad-{tag}.json"
                p_json.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
                rc_j, out_j, _ = _run_cli_inproc(
                    ["retro", "validate", "--file", str(p_json), "--json"], cwd=root, home=home
                )
                self.assertEqual(rc_j, 1, f"json {tag} should fail rc=1: {out_j}")
                self.assertTrue(
                    any("未脱敏本机路径" in e for e in json.loads(out_j)["errors"]),
                    f"json {tag}: {out_j}",
                )

                p_md = root / f"bad-{tag}.md"
                p_md.write_text(
                    f"# 复盘\n{leak_text}\n\n<!-- retro:v1\n"
                    + json.dumps(_valid_scientific_report(), ensure_ascii=False)
                    + "\n-->\n",
                    encoding="utf-8",
                )
                rc_m, out_m, _ = _run_cli_inproc(
                    ["retro", "validate", "--file", str(p_md), "--json"], cwd=root, home=home
                )
                self.assertEqual(rc_m, 1, f"md {tag} should fail rc=1: {out_m}")
                self.assertTrue(
                    any("未脱敏本机路径" in e for e in json.loads(out_m)["errors"]),
                    f"md {tag}: {out_m}",
                )

            ok_rep = _valid_scientific_report()
            ok_rep["problem_framing"]["essential_problem"] = (
                "见 https://github.com/xxn971205/xxn-lite-loop/issues/221、"
                "src/xxn_lite_loop/retro_validate.py、./gate/tests/test_a.py、"
                "../docs/status-json-schema.md 与 <loop_home>/methods/retro.md；"
                "按 工程结构/校验/CI、代码/CI/QA、保持/收紧/放松、R2+/返工阻塞、50%/30%/20%、"
                "离线固定集 A/B 及调用 /rebase 接口核对。"
            )
            p_ok = root / "ok-paths-and-slashes.json"
            p_ok.write_text(json.dumps(ok_rep, ensure_ascii=False), encoding="utf-8")
            rc_ok, out_ok, err_ok = _run_cli_inproc(
                ["retro", "validate", "--file", str(p_ok), "--json"], cwd=root, home=home
            )
            self.assertEqual(rc_ok, 0, f"{out_ok}\n{err_ok}")
            self.assertTrue(json.loads(out_ok)["ok"])

            p_ok_md = root / "ok-paths-and-slashes.md"
            p_ok_md.write_text(
                "# 复盘\n有效交付/审稿返工/控制面 与 有效施工 1800s / 审稿返工 600s，"
                "详见 https://example.com/a/b/c 及 src/xxn_lite_loop/retro_validate.py。\n\n"
                "<!-- retro:v1\n"
                + json.dumps(ok_rep, ensure_ascii=False)
                + "\n-->\n",
                encoding="utf-8",
            )
            rc_okm, out_okm, err_okm = _run_cli_inproc(
                ["retro", "validate", "--file", str(p_ok_md), "--json"], cwd=root, home=home
            )
            self.assertEqual(rc_okm, 0, f"{out_okm}\n{err_okm}")
            self.assertTrue(json.loads(out_okm)["ok"])

    def test_te7_negated_model_binding_policy_passes_while_affirmative_and_real_bindings_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()

            for tag, ok_text in (
                ("neg-bude", "复盘报告与脚本不得强制指定模型，须保持零绑定"),
                ("neg-buying", "各阶段不应强制指定模型或硬编码价格表"),
                ("neg-jinzhi-yanjin", "规范要求禁止固定使用模型，严禁强制指定模型"),
                ("neg-buneng-bimian", "流程不能固定绑定模型，避免固定选用模型，切勿锁定模型为单一版本"),
                ("neg-purpose-clause", "不得强制指定模型以防配置失效，也不应固定使用模型以免校验缺失"),
                ("neg-parallel-qie", "不得强制指定模型且不得删除配置"),
                ("neg-parallel-bingqie", "不得强制指定模型并且不能忽略审批"),
                ("neg-parallel-dunhao-huo", "不得强制指定模型、硬编码价格表或跳过校验"),
                ("neg-parallel-huo-bypass", "不得强制指定模型或绕过守门检查"),
                ("neg-parallel-yanjin-relax", "严禁固定使用模型、禁用门禁或放宽校验"),
                ("neg-shared-model-phrases", "不得强制指定模型或固定使用模型"),
                ("neg-shared-pricing-then-model", "不得硬编码价格表或强制指定模型"),
                ("neg-shared-multi-zero-binding", "严禁写入本机路径、绑定私有宿主或强制指定模型"),
                ("neg-serial-verb-contract", "禁止强制指定模型破坏零宿主绑定契约"),
            ):
                rep = _valid_scientific_report()
                rep["next_experiment"]["success_criteria"] = ok_text
                p = root / f"ok-{tag}.json"
                p.write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
                rc, out, err = _run_cli_inproc(
                    ["retro", "validate", "--file", str(p), "--json"], cwd=root, home=home
                )
                self.assertEqual(rc, 0, f"{tag} should pass rc=0: {out}\n{err}")
                self.assertTrue(json.loads(out)["ok"])

            for tag, bad_text in (
                ("affirmative", "建议强制指定模型执行全部阶段"),
                ("neg-then-affirmative", "复盘要求不得强制指定模型；但本阶段建议固定使用模型执行"),
                ("neg-with-real-model", "不得强制指定模型，但实测 Qwen3-32B 更快"),
                ("neg-other-verb", "不能漏掉强制指定模型步骤"),
                ("double-neg-prefix", "关键阶段不得不强制指定模型"),
                ("double-neg-prefix-shared", "不得不硬编码价格表或强制指定模型"),
                ("neg-other-verb-shared", "不能漏掉硬编码价格表或强制指定模型"),
                ("neg-shared-affirmative-modal", "不得硬编码价格表或建议强制指定模型"),
            ):
                bad = _valid_scientific_report()
                bad["next_experiment"]["success_criteria"] = bad_text
                p = root / f"bad-{tag}.json"
                p.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
                rc, out, _ = _run_cli_inproc(
                    ["retro", "validate", "--file", str(p), "--json"], cwd=root, home=home
                )
                self.assertEqual(rc, 1, f"{tag} should fail rc=1: {out}")
                self.assertFalse(json.loads(out)["ok"])
                self.assertTrue(
                    any("决定清单第 18 条" in e or "宿主/模型" in e for e in json.loads(out)["errors"]),
                    f"{tag}: {out}",
                )

    def test_te7_legacy_v1_report_readonly_and_retro_apply_backward_compatible(self) -> None:
        legacy_plan = {
            "v": 1,
            "plan_id": "legacy-v1-plan",
            "source_issues": [f"{REPO}#1"],
            "summary": "历史旧版 v1 复盘计划（无 5 步科学复盘新段）",
            "repeated_noncompliance": [],
            "items": [
                {
                    "id": "R-LEGACY-1",
                    "metric_evidence": "wait=4d",
                    "root_cause_category": "个人规范与偏好",
                    "fix_layer": "硬配置",
                    "destination": "个人",
                    "delivery_mode": "update_personal_config",
                    "proposal": "关闭合并基线确认",
                    "target": {"file": "preferences.yaml"},
                    "content": "confirm:\n  合并进基线: 关\n",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            outside = root / "outside"
            home.mkdir()
            outside.mkdir()
            legacy_file = root / "legacy.json"
            legacy_file.write_text(json.dumps(legacy_plan, ensure_ascii=False), encoding="utf-8")

            # 1) load_retro_report & parse_retro_report_text read legacy v1 cleanly
            loaded = load_retro_report(legacy_file)
            self.assertEqual(loaded["plan_id"], "legacy-v1-plan")
            parsed = parse_retro_report_text(legacy_file.read_text(encoding="utf-8"), suffix=".json")
            self.assertEqual(parsed, loaded)

            # 2) Strict default validate rejects missing 4 sections; legacy readonly flag passes
            strict_res = validate_retro_report(loaded)
            self.assertFalse(strict_res.ok)
            legacy_res = validate_retro_report(loaded, require_scientific_sections=False)
            self.assertTrue(legacy_res.ok, legacy_res.errors)

            # 3) retro_apply dry-run & plan_sha256 binding remain 100% backward compatible
            forge = FakeForge(root / "store.json")
            sha = compute_plan_sha256(legacy_plan)
            approval = {
                "v": 1,
                "plan_id": "legacy-v1-plan",
                "plan_sha256": sha,
                "items": [{"id": "R-LEGACY-1", "approved": True}],
            }
            dry_res = apply_retro_plan(
                legacy_plan,
                approval,
                forge=forge,
                config={"owner": OWNER, "repos": [REPO]},
                cwd=str(outside),
                env={**os.environ, "XXN_LOOP_HOME": str(home)},
                dry_run=True,
            )
            self.assertTrue(dry_res["preflight_ok"])
            self.assertEqual(dry_res["plan_sha256"], sha)


class TestTE10MethodsAndCatalogHygiene(unittest.TestCase):
    def test_methods_retro_five_step_standard_within_30_lines_and_zero_bindings(self) -> None:
        retro_md = METHODS_REPO_DIR / "retro.md"
        text = retro_md.read_text(encoding="utf-8")
        self.assertLessEqual(len(text.splitlines()), 30)
        for anchor in (
            "problem_framing",
            "baseline_comparison",
            "review_containment_balance",
            "next_experiment",
            "离线固定集 A/B",
            "同档位前后对照",
            "首次建基线",
            "保持",
            "收紧",
            "放松",
            "loop retro metrics",
            "loop retro notes",
            "loop retro validate",
            "loop retro redact",
        ):
            self.assertIn(anchor, text)
        self.assertEqual(check_no_host_or_model_binding(text, label="methods/retro.md"), [])
        report = validate_bundled_skills_and_methods(require_native=True)
        self.assertTrue(report.ok, report.errors)


if __name__ == "__main__":
    unittest.main()
