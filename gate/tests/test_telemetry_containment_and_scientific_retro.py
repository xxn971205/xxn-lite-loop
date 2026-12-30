"""Unit tests for Issue #221 Subunit 3.2 (AC-2 / TE-4, TE-5, TE-6, TE-7, TE-10):
- TE-4: Extended HostSessionSnapshot (unit subagent rollup + management_sessions),
        3-bucket cost_breakdown & 4-segment duration_breakdown (deduped active_spans + silent_idle),
        dual-exit parity across `retro metrics --json`, `status --json`, and `status` list mode,
        strict Draft 2020-12 status.v1.schema.json validation.
- TE-5: Graceful `"未提供"` degradation for missing snapshot, missing optional fields, and dirty fields.
- TE-6: Bilateral `review_containment_balance` (under- vs over-containment signals) & legacy ledger
        degradation on historical fixtures (#168/#175/#183).
- TE-7: 5-step scientific retro standard & `loop retro validate` / `loop template retro --validate`
        mechanical structural gate (4 mandatory sections and strict enum whitelists, no hardcoded
        Chinese phrase lists, model/pricing body blocks, or custom path-guessing regexes) + legacy
        `v: 1` read-only and `retro_apply` backward compatibility + intact core outbound redaction.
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

from gate.tests.fs_fixtures import assert_bytes_unchanged, snapshot_bytes
from gate.tests.test_status_json import _brief_rec, _intake_rec, _plan_rec, assert_valid_status_v1  # noqa: E402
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
from xxn_lite_loop.repo_scope import RepoScope
from xxn_lite_loop.telemetry_metrics import (
    aggregate_cost_breakdowns,
    aggregate_duration_breakdowns,
    sanitize_management_sessions,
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

    def _read_json(self, *args):
        rc, out, err = _run_cli_inproc([
            "--forge", "fake", "--store", str(self.store_path), "--config", str(self.config_path), *args,
        ], cwd=self.root, home=self.home)
        self.assertEqual(rc, 0, err)
        return json.loads(out)

    def _ledger(self, stages):
        ref = self.forge.create_issue(repo=REPO, title="检出节点", body="init", assignee=OWNER, labels=["loop"])["ref"]

        def add(minute, **fields):
            rec = dict(v=1, stage="", refs=[], at=f"2026-12-01T{minute // 60:02}:{minute % 60:02}:00Z")
            return _add_rec(self.forge, ref, {**rec, **fields})

        add(0, **_intake_rec())
        add(0, **_plan_rec(stages=[dict(id=s, name=s) for s in stages]))
        return ref, add

    def test_te18_only_proven_mainline_landings_count_as_escapes(self):
        for mainline in (False, True):
            ref, add = self._ledger(["4", "5"] if mainline else ["4"])
            problem = dict(kind="problem", by="搭档", triage="修", state="待修", baseline="loop/b")
            add(1, **problem, key="problem:P1:1", pid="P1")
            add(2, **_brief_rec("4"))
            add(3, kind="receipt", key="receipt:4#1", by="阶段", stage="4", attempt=1, refs=["brief:4#1"],
                status="卡住", reason="卡住", mainline_conflict=True, checks=[])
            if mainline:
                add(4, **_brief_rec("5"))
                add(5, **problem, key="problem:P2:1", pid="P2")
            close = add(6, kind="close", key="close", by="搭档", result="完成", reason="完成")
            add(7, **problem, key="problem:P3:1", pid="P3")
            metrics = self._read_json("retro", "metrics", "--issue", ref, "--json")
            over = metrics["review_containment_balance"]["over_containment_signals"]
            self.assertEqual(over["mainline_anchor_status"], "verified" if mainline else "not_applicable")
            self.assertEqual(over["detection_stage_pids"], {
                "after_baseline_merge": [], "pre_mainline_merge": ["P2"] if mainline else [],
                "post_mainline_escape": ["P3"] if mainline else [],
                "unknown_stage": ["P1"] if mainline else ["P1", "P3"],
            })
            self.assertEqual(over["pre_mainline_conflict_event_count"], 1)
            self.assertEqual(metrics["quality_defects"]["stage_evaluability"]["total_count"], 3 if mainline else 2)
            self.assertEqual(over["post_merge_escape_count"], int(mainline))
            self.assertEqual(over["total_escaped_defects"], 2 if mainline else 0)
            self.assertEqual(metrics["quality_defects"]["stage5_escape_count"], 2 if mainline else 0)
            if mainline:
                issue = self.forge.get_issue(ref)
                issue["mainline_status"] = {"verified": False, "errors": ["unverified"]}
                failed = collect_issue_retro_metrics(None, self.config, issue, hydrate=False)
                signals = failed["review_containment_balance"]["over_containment_signals"]
                self.assertEqual(signals["mainline_anchor_status"], "missing")
                self.assertEqual(signals["post_merge_escape_count"], 0)
                issue["comments"].remove(close)
                issue["mainline_status"] = {"verified": True, "repos": {REPO: {"method": "pr", "verified_pr": "p"}}}
                issue["mainline_evidence"] = {REPO: {"prs": [{"pr": "p", "after_comment_id": close["id"] - 1}]}}
                live = collect_issue_retro_metrics(None, self.config, issue, hydrate=False)
                live_over = live["review_containment_balance"]["over_containment_signals"]
                self.assertEqual(live_over["detection_stage_pids"]["post_mainline_escape"], ["P3"])

    def test_te19_empty_summary_and_text(self):
        ref, _ = self._ledger(["4"])
        for selector, title in ((["--all-ended"], "共 0 条需求"), (["--issue", ref], ref)):
            rc, out, err = _run_cli_inproc([
                "--forge", "fake", "--store", str(self.store_path), "--config", str(self.config_path),
                "retro", "metrics", *selector,
            ], cwd=self.root, home=self.home)
            self.assertEqual(rc, 0, err)
            self.assertIn(title, out)
            self.assertIn("主干合入后逃逸=0", out)
            self.assertIn("控制面活跃=未提供", out)
            self.assertIn("已知 0/0", out)

    def test_te19_cost_samples_ci_gaps_and_control_time_dual_exit(self):
        stages = ["2", "3.1", "4"]
        ref, add = self._ledger(stages)
        sessions = {}
        for n, stage in enumerate(stages):
            add(10 * n, **_brief_rec(stage))
            add(10 * n + 10, kind="receipt", key=f"receipt:{stage}#1", by="阶段", stage=stage, attempt=1,
                refs=[f"brief:{stage}#1"], status="完成", checks=[dict(id="C1", ok=True, evidence="ok")],
                **({"result": "通过"} if stage == "4" else {}))
            sessions[f"{ref}:brief:{stage}#1"] = {"state": "exited", "tokens": 10, **({"cost_usd": n} if n < 2 else {})}
        add(110, kind="close", key="close", by="搭档", result="完成", reason="完成")
        other = _seed_telemetry_issue(self.forge)
        snap = self.root / "snapshot.json"
        mgmt = dict(role="scheduler", issue_scope=ref)
        for active, idle in ((NOT_PROVIDED, NOT_PROVIDED), (300, 4500)):
            if active == 300:
                mgmt["active_spans"] = [dict(start="2026-12-01T00:32:00Z", end="2026-12-01T00:37:00Z")]
            snap.write_text(json.dumps(dict(v=1, trusted=True, updated_at=datetime.now(timezone.utc).isoformat(),
                sessions=sessions, management_sessions={"scheduler:a": mgmt})), encoding="utf-8")
            args = ["--host-sessions", str(snap)]
            metrics = self._read_json(*args, "retro", "metrics", "--issue", ref, "--json")
            status = self._read_json(*args, "status", "--issue", ref, "--json")
            assert_valid_status_v1(status)
            for section, key in (("cost_efficiency", "cost_breakdown"), ("duration_bottlenecks", "duration_breakdown")):
                self.assertEqual(json.dumps(metrics[section][key]).encode(), json.dumps(status["issues"][0][key]).encode())
            ctrl = metrics["duration_bottlenecks"]["duration_breakdown"]["控制面调度"]
            self.assertEqual(ctrl, dict(seconds=active, active_seconds=active, window_seconds=4800, silent_idle_seconds=idle))
            cov = metrics["cost_efficiency"]["telemetry_coverage"]["cost_usd"]
            self.assertEqual(cov, dict(valid_count=2, total_count=3, missing_reasons={"missing_cost_usd": 1}, known_subtotal=1))
            duration = metrics["duration_bottlenecks"]["telemetry_coverage"]["active_seconds"]
            self.assertEqual(duration["known_subtotal"], active)
            summary = self._read_json(*args, "retro", "metrics", "--issue", ref, "--issue", other, "--json")["summary"]
            self.assertEqual(summary["duration_bottlenecks"]["duration_breakdown"]["控制面调度"]["seconds"], active)
            ci = summary["quality_defects"]["ci_first_pass"]
            self.assertIn(f"{ref}:3.1", ci["unevidenced_units"])
            self.assertEqual(ci["total_count"] - ci["valid_count"], len(ci["unevidenced_units"]))
            self.assertEqual(sum(ci["missing_reasons"].values()), len(ci["unevidenced_units"]))
            self.assertEqual(summary["cost_efficiency"]["telemetry_coverage"]["cost_usd"]["known_subtotal"], 1)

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
                    "tokens": 2800,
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
        self.assertEqual(cb_m["有效交付"]["total_tokens"], 6100)
        self.assertEqual(cb_m["有效交付"]["cost_usd"], 0.6)

        self.assertEqual(cb_m["审稿返工"]["total_tokens"], 5200)
        self.assertEqual(m_data["cost_efficiency"]["tokens"]["total"], 11300)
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
                        "tokens": True,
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
                        "tokens": 720,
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
        self.assertEqual(cb2["有效交付"]["total_tokens"], NOT_PROVIDED)
        self.assertEqual(m2["cost_efficiency"]["tokens"], {
            "total": 720, "covered_sessions": 1, "total_sessions": 5, "coverage_ratio": 0.2,
        })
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
        self.assertTrue(m_open["duration_bottlenecks"]["human_wait_unknown"])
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

    def _make_mixed_issue(
        self, title: str,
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

    def test_te7_h6_usage_splits_before_sequential_reviews(self):
        start, split, end = ("2026-12-01T14:" + t + ":00Z" for t in ("00", "10", "40"))
        ref, path = self._make_mixed_issue(
            "相隔一秒发评", r1_at="2026-12-01T14:38:58Z", r2_at="2026-12-01T14:38:59Z",
            rcpt_at=end, stopped_at=end, span_start=start, span_end=end,
        )
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        snapshot["management_sessions"] = {
            "m": {"role": "partner", "issue_scope": ref, "state": "exited", "tokens": 3, "cost_usd": 1.0},
        }
        key = f"{ref}:brief:3.2#1"
        session = dict(snapshot["sessions"][key], tokens=100)
        cli = ["--forge", "fake", "--store", str(self.store_path), "--config", str(self.config_path),
               "--host-sessions", str(path)]

        def check(details, *, seconds=600, available=True):
            snapshot["sessions"][key] = {**session, **details}
            path.write_text(json.dumps(snapshot), encoding="utf-8")
            results = []
            for command in (["retro", "metrics"], ["status"]):
                rc, out, err = _run_cli_inproc([*cli, *command, "--issue", ref, "--json"],
                                              cwd=self.root, home=self.home)
                self.assertEqual(rc, 0, err)
                results.append(json.loads(out))
            metrics, status = results
            costs = metrics["cost_efficiency"]["cost_breakdown"]
            duration = metrics["duration_bottlenecks"]["duration_breakdown"]
            self.assertEqual(status["issues"][0]["cost_breakdown"], costs)
            self.assertEqual(status["issues"][0]["duration_breakdown"], duration)
            self.assertEqual(duration["有效施工"]["active_seconds"], seconds)
            self.assertEqual(duration["审稿返工"]["active_seconds"], 2400 - seconds)
            for name, tokens, turns, usd in (("有效交付", 30, 3, 1.0), ("审稿返工", 70, 7, 3.0)):
                self.assertEqual(costs[name]["total_tokens"], tokens if available else NOT_PROVIDED)
                self.assertEqual(costs[name]["turns"], turns if available else NOT_PROVIDED)
                if available:
                    self.assertLessEqual(round(abs(costs[name]["cost_usd"] - usd), 6), 1e-5)
                else:
                    self.assertEqual(costs[name]["cost_usd"], NOT_PROVIDED)
            self.assertEqual(metrics["cost_efficiency"]["unit_cost_total"]["total_tokens"], 100)
            if available:
                pooled = aggregate_cost_breakdowns(
                    [costs], host_snapshot=FileHostSessionStore(path).query_sessions(), issue_refs=[ref],
                )
                for field in ("sessions", "covered_sessions", "total_tokens", "cost_usd"):
                    self.assertEqual(pooled["total"][field], costs["total"][field])

        a = dict(tokens=30, turns=3, cost_usd=1.000009, end=split)
        b = dict(tokens=70, turns=7, cost_usd=3.0, start=split)
        rounds = [dict(a, round=1), dict(b, round=2)]
        windows = [dict(a, start=start), dict(b, end=end)]
        check(dict(round_usage=rounds))
        check(dict(round_usage=[dict(rounds[0], cost_usd=0.99999), rounds[1]]))
        check(dict(round_usage=[dict(rounds[0], cost_usd=1.00001), rounds[1]]))
        check(dict(round_usage=[dict(round=1, tokens=10, turns=1, cost_usd=0.5, end=start),
                                dict(round=1, tokens=20, turns=2, cost_usd=0.5, end=split), rounds[1]]))
        check(dict(round_usage=rounds, r1_split_at="2026-12-01T14:12:00Z"), seconds=720)
        check(dict(usage_windows=windows, r1_split_at=split))
        check(dict(usage_windows=windows, round_usage=[dict(round=1, end=split), dict(round=2, start=split)]))
        check(dict(round_usage=[rounds[0], dict(rounds[1], start=start)]), seconds=2338)
        check(dict(usage_windows=windows), seconds=2338, available=False)
        check(dict(r1_split_at=split), available=False)
        for change in (dict(tokens=71), dict(turns=6), dict(cost_usd=3.00001), dict(round=True)):
            with self.subTest(change=change):
                check(dict(r1_split_at=split, round_usage=[rounds[0], dict(rounds[1], **change)]), available=False)

    def test_te7_unique_gap_points_ambiguity_and_round_labels(self):
        start, split, end = ("2026-12-01T14:" + t + ":00Z" for t in ("00", "10", "40"))
        point = split.replace("00Z", "00.250Z")
        later = split.replace("00Z", "00.750Z")
        ref, path = self._make_mixed_issue(
            "整秒切分", r1_at=split, r2_at=end, rcpt_at=end, stopped_at=end, span_start=start, span_end=end,
        )
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        entry = snapshot["sessions"][f"{ref}:brief:3.2#1"]
        entry.update(child_sessions_count=4, tokens=100)
        a = dict(start=start, end=point, tokens=30, cost_usd=1)
        b = dict(start=later, end=end, tokens=70, cost_usd=3)
        previous = dict(a, end="2026-12-01T14:09:59.999Z")
        for windows, seconds in (
            ([previous, dict(start=split, end=point, tokens=0, cost_usd=0), b], NOT_PROVIDED),
            ([previous, dict(b, start=point, end=later)], 600),
            ([a, b], 600.25),
            ([dict(a, end=split), b], 600),
            ([dict(a, end=start), b], 600),
            ([dict(a, end=start), dict(a, start=point, tokens=0, cost_usd=0), dict(b, start=end)], 600.25),
            ([dict(a, start=point), dict(b, start=end)], 600.25),
            ([dict(a, start=point, child_sessions_count=1), dict(b, start=end)], 600.25),
            ([a, dict(start=later, end=later, tokens=0, cost_usd=0), dict(b, start=end)], NOT_PROVIDED),
            ([a, dict(b, start=split)], NOT_PROVIDED),
            ([dict(a, round=1, end=start), dict(b, round=2)], 0),
            ([dict(a, round=1), dict(b, round=2, start=start)], NOT_PROVIDED),
        ):
            with self.subTest(windows=windows):
                entry["usage_windows"] = windows
                path.write_text(json.dumps(snapshot), encoding="utf-8")
                metrics = collect_issue_retro_metrics(self.forge, self.config, ref, host_store=FileHostSessionStore(path))
                costs = metrics["cost_efficiency"]["cost_breakdown"]
                duration = metrics["duration_bottlenecks"]["duration_breakdown"]
                self.assertEqual(duration["有效施工"]["active_seconds"], seconds)
                self.assertEqual(costs["有效交付"]["child_sessions_count"], NOT_PROVIDED)
                self.assertEqual(costs["total"]["child_sessions_count"], 4)
                for name, tokens, usd in (("有效交付", 30, 1), ("审稿返工", 70, 3)):
                    self.assertEqual(costs[name]["total_tokens"], tokens if seconds != NOT_PROVIDED else NOT_PROVIDED)
                    self.assertEqual(costs[name]["cost_usd"], usd if seconds != NOT_PROVIDED else NOT_PROVIDED)

    def test_te7_subsecond_alignment_must_precede_next_review(self):
        start, split, end = ("2026-12-01T14:" + t + ":00Z" for t in ("00", "10", "40"))
        ref, path = self._make_mixed_issue(
            "同秒评审上界", r1_at=split, r2_at="2026-12-01T14:10:00.100Z",
            rcpt_at=end, stopped_at=end, span_start=start, span_end=end,
        )
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        snapshot["sessions"][f"{ref}:brief:3.2#1"]["usage_windows"] = [
            dict(start=start, end="2026-12-01T14:10:00.250Z", cost_usd=1),
            dict(start="2026-12-01T14:10:00.750Z", end=end, cost_usd=3),
        ]
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        metrics = collect_issue_retro_metrics(self.forge, self.config, ref, host_store=FileHostSessionStore(path))
        self.assertEqual(metrics["cost_efficiency"]["cost_breakdown"]["有效交付"]["cost_usd"], NOT_PROVIDED)
        self.assertEqual(metrics["duration_bottlenecks"]["duration_breakdown"]["有效施工"]["seconds"], NOT_PROVIDED)

    def test_te8_management_roles_and_invalid_fields(self):
        entries = sanitize_management_sessions({
            "role:调度": {"state": ["bad"], "repo": REPO, "cost_usd": 2},
            "scheduler:a": {"issue_scope": ["*", "broken"]},
            "partner:a": {"repos": [REPO, 5]},
            "role:patrol": {"group_scope": ["bad"]},
            "a": {"role": "巡检", "group_scope": "Apps", "group": None, "issue_scope": None, "repos": None},
            "b": {"role": "搭档", "repos": ["other/api"]},
        })
        sched = entries["role:调度"]
        self.assertEqual((sched["role"], sched["cost_usd"], sched["_state_unknown"]), ("scheduler", 2, True))
        self.assertNotIn("state", sched)
        scope = RepoScope((REPO,))
        self.assertTrue(scope.includes_session(sched))
        self.assertTrue(scope.includes_session(entries["a"], {"Apps": [REPO]}))
        self.assertFalse(scope.includes_session(entries["a"], {"Apps": ["other/api"]}))
        self.assertFalse(scope.includes_session(entries["b"]))
        for key in ("scheduler:a", "partner:a", "role:patrol"):
            self.assertTrue(entries[key]["_scope_invalid"])
            self.assertFalse(scope.includes_session(entries[key]))

    def test_te8_merge_management_identity_before_scoping(self):
        ref = REPO + "#1"
        group = {"group": "Apps", "session_id": "shared"}
        spans = [{"start": "2026-12-01T00:00:00Z", "end": "2026-12-01T00:00:05Z"}]
        snapshot = HostSessionSnapshot(
            trusted=True,
            sessions={"role:调度": dict(group, state="running", tokens=17)},
            management_sessions={"shared": dict(group, role="scheduler", cost_usd=5, active_spans=spans)},
        )
        args = dict(host_snapshot=snapshot, issue_refs=[ref], allowed_repos=[REPO], repo_groups={"Apps": [REPO]})
        control = aggregate_cost_breakdowns([], **args)["控制面"]
        self.assertEqual((control["sessions"], control["cost_usd"], control["total_tokens"]), (1, 5, 17))
        self.assertEqual(aggregate_duration_breakdowns([], **args)["控制面调度"]["active_seconds"], 5)
        snapshot.sessions["role:调度"]["issue_scope"] = "broken"
        self.assertEqual(aggregate_cost_breakdowns([], **args)["控制面"]["sessions"], 0)

    def test_te8_group_activity_cannot_reuse_single_issue_idle_time(self):
        ref = REPO + "#1"
        start, mid, end = ("2026-12-01T00:00:" + t + "Z" for t in ("00", "05", "10"))
        snapshot = HostSessionSnapshot(trusted=True, sessions={}, management_sessions={
            "partner:a": dict(issue_scope=ref, active_spans=[dict(start=start, end=mid)]),
            "scheduler:a": dict(repo=REPO, active_spans=[dict(start=mid, end=end)]),
        })
        single = {"控制面调度": dict(window_seconds=10, active_seconds=5, silent_idle_seconds=5)}
        summary = aggregate_duration_breakdowns(
            [single], host_snapshot=snapshot, issue_refs=[ref], allowed_repos=[REPO],
        )["控制面调度"]
        self.assertEqual(summary["active_seconds"], 10)
        self.assertEqual(summary["silent_idle_seconds"], NOT_PROVIDED)

    def test_te8_scoped_metrics_cli(self):
        other = "org/beta"
        self.config.update(repos=[REPO, other], groups={"group_a": [REPO], "group_b": [other]})
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        start, end = "2026-12-01T14:00:00Z", "2026-12-01T14:00:10Z"
        sessions, refs = {}, []
        for repo in (REPO, REPO, other):
            with mock.patch(__name__ + ".REPO", repo):
                ref, path = self._make_mixed_issue(
                    "三分账", r1_at=end, r2_at=end, rcpt_at=end, stopped_at=end, span_start=start, span_end=end,
                )
            refs.append(ref)
            self.forge.update_issue(ref, labels=["loop", "loop:已结束"])
            _add_rec(self.forge, ref, {
                "v": 1, "kind": "close", "key": "close", "by": "搭档", "stage": "",
                "refs": ["receipt:3.2#1"], "at": end, "result": "完成", "reason": "done",
            })
            sessions[f"{ref}:brief:3.2#1"] = dict(state="exited", cost_usd=4, usage_windows=[
                dict(round=1, start=start, end=start, cost_usd=1), dict(round=2, start=end, end=end, cost_usd=3),
            ])
        a, b, c = refs
        management = {
            "role:调度": dict(group_scope="group_a", cost_usd=1),
            "搭档:1": dict(repo_scope=[REPO], cost_usd=2),
            "patrol:1": dict(issue_scope=[a, b], cost_usd=4),
            "scheduler:2": dict(group="group_b", issue_scope="*", cost_usd=8),
            "scheduler:3": dict(group="group_a", issue_scope="broken", cost_usd=16),
            "scheduler:4": dict(issue_scope="*", cost_usd=32),
            "scheduler:5": dict(repo=REPO, issue_scope=b, cost_usd=64),
            "scheduler:6": dict(repos=[REPO, other], cost_usd=128),
        }
        for e in management.values():
            e.update(state="exited", active_spans=[dict(start=start, end=end)])
        sessions["搭档:1"] = management["搭档:1"]
        path.write_text(json.dumps(dict(v=1, trusted=True, updated_at=datetime.now(timezone.utc).isoformat(),
                                        sessions=sessions, management_sessions=management)), encoding="utf-8")
        cli = ["--forge", "fake", "--store", str(self.store_path), "--config", str(self.config_path),
               "--host-sessions", str(path)]

        def run(*args, expected=0):
            rc, out, err = _run_cli_inproc([*cli, *args, "--json"], cwd=self.root, home=self.home)
            self.assertEqual(rc, expected, (out, err))
            return json.loads(out) if not rc else None

        for args, count, control in (
            (["--issue", a, "--group", "group_a"], 1, 7),
            (["--issue", a, "--repo", REPO, "--issue", a], 1, 7),
            (["--issue", a, "--issue", b, "--repo", REPO], 2, 71),
            (["--issue", a, "--issue", b], 2, 71),
            (["--all-ended", "--group", "group_a"], 2, 71),
            (["--all-ended"], 3, 239),
        ):
            with self.subTest(args=args):
                summary = run("retro", "metrics", *args)["summary"]
                self.assertEqual(summary["issue_count"], count)
                costs = summary["cost_efficiency"]["cost_breakdown"]
                self.assertEqual([costs[k]["cost_usd"] for k in ("有效交付", "审稿返工", "控制面", "total")],
                                 [count, 3 * count, control, 4 * count + control])
                self.assertEqual(summary["duration_bottlenecks"]["duration_breakdown"]["控制面调度"]["active_seconds"], 10)
        run("retro", "metrics", "--issue", a, "--issue", c, "--group", "group_a", expected=1)
        run("retro", "metrics", "--issue", a, "--repo", REPO, "--group", "group_a", expected=2)
        single = run("retro", "metrics", "--issue", a)
        self.assertNotIn("summary", single)
        self.assertEqual(single["cost_efficiency"]["cost_breakdown"]["控制面"]["cost_usd"], NOT_PROVIDED)
        assert_valid_status_v1(run("status", "--issue", a, "--include-ended"))

        management = {
            "partner:a": dict(issue_scope=a, cost_usd=5),
            "scheduler:b": dict(issue_scope="*", repos=[other], cost_usd=8),
        }
        path.write_text(json.dumps(dict(v=1, trusted=True, updated_at=datetime.now(timezone.utc).isoformat(),
                                        sessions=sessions, management_sessions=management)), encoding="utf-8")
        single = run("retro", "metrics", "--issue", a)["cost_efficiency"]["cost_breakdown"]
        status = run("status", "--issue", a, "--include-ended")
        assert_valid_status_v1(status)
        self.assertEqual(single, status["issues"][0]["cost_breakdown"])
        self.assertEqual((single["控制面"]["sessions"], single["控制面"]["cost_usd"], single["total"]["cost_usd"]), (1, 5, 9))

    def test_te4_same_second_mixed_r2_does_not_fabricate_split_and_preserves_provable_r1_split(self) -> None:
        base_cli = [
            "--forge", "fake",
            "--store", str(self.store_path),
            "--config", str(self.config_path),
        ]

        # Counterexample 1: R1, R2, and receipt all stamped at 14:38:59Z while active_span ends 3 min later
        ref_same, snap_same = self._make_mixed_issue(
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
        ref_r12, snap_r12 = self._make_mixed_issue(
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
        ref_ok, snap_ok = self._make_mixed_issue(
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
            partner = {"v": 1, "kind": "problem", "key": "problem:P3:1", "by": "搭档", "stage": "",
                       "refs": [], "at": "2026-12-01T02:55:00Z", "pid": "P3", "triage": "修",
                       "state": "待修", "baseline": "loop/b"}
            _add_rec(forge, ref, partner)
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
            self.assertEqual(over["detection_stage_pids"]["after_baseline_merge"], ["P3", "P1"])
            self.assertEqual(over["detection_stage_pids"]["pre_mainline_merge"], ["P2"])
            self.assertEqual(over["pre_mainline_defect_count"], 2)
            self.assertEqual(over["post_merge_escape_count"], 0)
            self.assertEqual(over["total_escaped_defects"], 3)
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
        before = snapshot_bytes(fixture_path)
        raw_fixtures = json.loads(before)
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
            self.assertEqual(m["schema_version"], 1)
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

        assert_bytes_unchanged(fixture_path, before)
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

    def test_te7_rejects_missing_sections_and_bad_enums(self) -> None:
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

            # 2) Missing subfields across all 4 sections
            for tag, section, field, bad_val in (
                ("empty-essential", "problem_framing", "essential_problem", "  "),
                ("empty-hypotheses", "problem_framing", "hypotheses", []),
                ("empty-confounders", "problem_framing", "excluded_confounders", []),
                ("empty-baseline-anchor", "baseline_comparison", "baseline_anchor", ""),
                ("empty-breakdown", "baseline_comparison", "breakdown_comparison", {}),
                ("empty-under-signals", "review_containment_balance", "under_containment_signals", ""),
                ("empty-over-signals", "review_containment_balance", "over_containment_signals", []),
                ("empty-metric", "next_experiment", "metric", []),
                ("empty-next-anchor", "next_experiment", "baseline_anchor", "  "),
                ("empty-success", "next_experiment", "success_criteria", ""),
                ("empty-rollback", "next_experiment", "rollback_criteria", "   "),
            ):
                bad_sub = _valid_scientific_report()
                bad_sub[section][field] = bad_val
                _assert_rejected(tag, bad_sub, field)

            # 3) Invalid enums
            bad_cmp = _valid_scientific_report()
            bad_cmp["baseline_comparison"]["comparison_type"] = "拍脑袋对比"
            _assert_rejected("bad-comparison-type", bad_cmp, "comparison_type")

            bad_cal = _valid_scientific_report()
            bad_cal["review_containment_balance"]["calibration"] = "加倍严控"
            _assert_rejected("bad-calibration", bad_cal, "calibration")

            # 4) Markdown report with invalid enum is rejected by both `retro validate` and `template retro --validate`
            bad_md = root / "bad-enum.md"
            bad_md.write_text(
                "# 复盘\n\n<!-- retro:v1\n" + json.dumps(bad_cal, ensure_ascii=False) + "\n-->\n",
                encoding="utf-8",
            )
            rc_md, out_md, _ = _run_cli_inproc(
                ["retro", "validate", "--file", str(bad_md), "--json"], cwd=root, home=home
            )
            self.assertEqual(rc_md, 1, out_md)
            self.assertFalse(json.loads(out_md)["ok"])
            rc_tpl, out_tpl, _ = _run_cli_inproc(
                ["template", "retro", "--validate", "--file", str(bad_md)], cwd=root, home=home
            )
            self.assertEqual(rc_tpl, 1, out_tpl)
            self.assertFalse(json.loads(out_tpl)["ok"])

    def test_te7_allows_user_retro_body_discussing_models_tools_and_costs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()

            rep = _valid_scientific_report()
            rep["problem_framing"]["essential_problem"] = (
                "本次交付在 Claude Code 与 Codex 混跑下，gpt-5 与 Qwen3-32B 在评审轮次上出现成本分化。"
            )
            rep["baseline_comparison"]["breakdown_comparison"] = {
                "duration_breakdown": "有效施工 1800s / 审稿返工 600s / 控制面调度活跃 120s / 外部等待 900s",
                "cost_breakdown": "按 $3.0/1M 与输入单价 10 元/百万 token 折算，有效交付 $1.80 / 审稿返工 $0.45 / 控制面 $0.12",
            }
            rep["review_containment_balance"]["under_containment_signals"] = (
                "工程结构/校验/CI、保持/收紧/放松、R2+/返工阻塞 0 轮；不应对模型讨论做词表误拦"
            )
            rep["next_experiment"]["success_criteria"] = (
                "下 2 单对比不同模型与工具链表现（含强制指定模型/不得强制指定模型对照实验），审稿返工占比下降 >= 30%"
            )

            json_path = root / "ok-model-tool-cost.json"
            json_path.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
            rc_j, out_j, err_j = _run_cli_inproc(
                ["retro", "validate", "--file", str(json_path), "--json"], cwd=root, home=home
            )
            self.assertEqual(rc_j, 0, f"{out_j}\n{err_j}")
            self.assertTrue(json.loads(out_j)["ok"])

            rc_tj, out_tj, err_tj = _run_cli_inproc(
                ["template", "retro", "--validate", "--file", str(json_path)], cwd=root, home=home
            )
            self.assertEqual(rc_tj, 0, f"{out_tj}\n{err_tj}")
            self.assertTrue(json.loads(out_tj)["ok"])

            md_path = root / "ok-model-tool-cost.md"
            md_path.write_text(
                "# 科学复盘\n"
                "本次使用 Claude Code / Codex，对比了 gpt-5 与 Qwen3-32B 在输入 $5 per 1M tokens 下的成本与返工表现。\n"
                "结论为保持/收紧/放松三档评估，详见 src/xxn_lite_loop/retro_validate.py 与 https://github.com/xxn971205/xxn-lite-loop。\n\n"
                "<!-- retro:v1\n"
                + json.dumps(rep, ensure_ascii=False, indent=2)
                + "\n-->\n",
                encoding="utf-8",
            )
            rc_m, out_m, err_m = _run_cli_inproc(
                ["retro", "validate", "--file", str(md_path), "--json"], cwd=root, home=home
            )
            self.assertEqual(rc_m, 0, f"{out_m}\n{err_m}")
            self.assertTrue(json.loads(out_m)["ok"])

            rc_tm, out_tm, err_tm = _run_cli_inproc(
                ["template", "retro", "--validate", "--file", str(md_path)], cwd=root, home=home
            )
            self.assertEqual(rc_tm, 0, f"{out_tm}\n{err_tm}")
            self.assertTrue(json.loads(out_tm)["ok"])

    def test_te7_core_outbound_redaction_and_validator_scope_boundary(self) -> None:
        # 1) retro_validate.py stays a pure structural/enum leaf: no regexes, no text-hygiene wordlists, zero Decision #18 bindings
        rv_path = SRC_DIR / "xxn_lite_loop" / "retro_validate.py"
        rv_src = rv_path.read_text(encoding="utf-8")
        self.assertNotIn("import re", rv_src)
        self.assertNotIn("check_retro_text_hygiene", rv_src)
        self.assertEqual(check_no_host_or_model_binding(rv_src, label="retro_validate.py"), [])

        # 2) Existing core outbound path guards on engineering/Loop items & counterexample_summary stay intact
        outbound_leak = _valid_scientific_report()
        outbound_leak["items"][0]["body"] = "产物位于 /Users/alice/secret/repo/log.txt"
        res_out = validate_retro_report(outbound_leak)
        self.assertFalse(res_out.ok)
        self.assertTrue(any("未脱敏本机路径" in e for e in res_out.errors), res_out.errors)

        # 3) Core `loop retro redact --check` still blocks unredacted local paths before outbound publish
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            draft = root / "outbound-draft.md"
            draft.write_text("拟提交草案，包含本机路径 /Users/alice/secret/repo/log.txt\n", encoding="utf-8")
            rc_rd, out_rd, _ = _run_cli_inproc(
                ["retro", "redact", "--file", str(draft), "--check", "--json"], cwd=root, home=home
            )
            self.assertEqual(rc_rd, 2, out_rd)
            payload_rd = json.loads(out_rd)
            self.assertFalse(payload_rd["ok"])
            self.assertTrue(
                any(v.get("rule") == "local_abs_path" for v in payload_rd["violations"]),
                payload_rd,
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
    def test_methods_retro_five_step_standard_within_80_lines_and_zero_bindings(self) -> None:
        retro_md = METHODS_REPO_DIR / "retro.md"
        text = retro_md.read_text(encoding="utf-8")
        self.assertLessEqual(len(text.splitlines()), 80)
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
