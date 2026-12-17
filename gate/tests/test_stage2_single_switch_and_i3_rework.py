"""Unit & parity tests for 5.2 I3 first-round rework relaxation, Stage 2 single-switch confirm,
legacy dual-switch/config compatibility, and `is_carry_over_rework_attempt` branch lineage."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
for _p in (str(REPO_ROOT), str(SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from gate.checker import indep_checker as checker  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.config_layers import (  # noqa: E402
    apply_plan_defaults,
    format_config_check_text,
    format_config_show_text,
    resolve_layered_config,
)
from xxn_lite_loop.config_schema import (  # noqa: E402
    DEFAULT_CONFIRM,
    DEPRECATED_CONFIRM_NODES,
    TIER_PLAN_PRESETS,
    parse_preferences_yaml,
)
from xxn_lite_loop.design_validate import ValidationError, compute_design_hashes  # noqa: E402
from xxn_lite_loop.engine import (  # noqa: E402
    RULING_MERGE_FAIL_OPTIONS,
    RULING_UNIT_OPTIONS,
    _locked_ruling_outcomes,
    design_reconfirm_needed,
    effective_unit_confirm_nodes,
    evaluate_issue,
    fold_issue,
    has_legacy_te_split,
    is_carry_over_rework_attempt,
    is_unit_done,
    ruling_policy_for_unit,
    unit_confirm_nodes,
)
from xxn_lite_loop.messages import validate_plan_input  # noqa: E402
from xxn_lite_loop.schema import render_record_comment  # noqa: E402
from xxn_lite_loop.store import now_iso  # noqa: E402

OWNER = "alice"
REPO = "org/app"

BASE_DESIGN_MD = """# 订单导出需求

## 需求目标
支持门店订单导出功能。

## 范围
### 做
- 导出订单列表 CSV。
### 不做
- 暂不导出归档数据。

## 验收标准
- AC-1 正常导出订单列表。
- AC-2 敏感手机号脱敏。

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 AC |
| --- | --- | --- | --- | --- | --- |
| TE-1 | 正常导出 | 导出 2 条订单 | 生成正确 CSV | 单测 | AC-1 |
| TE-2 | 手机号脱敏 | 导出含手机号订单 | 中间四位脱敏 | 单测 | AC-2 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| --- | --- | --- | --- |
| S-1 | 导出核心实现 | 单测通过 | org/app |

## 涉及仓库
- 主仓库：org/app
"""


class _LedgerBuilder:
    """Minimal pure-data issue ledger builder for deterministic fold/eval/checker parity tests."""

    def __init__(self, *, number: int = 1, body: str = BASE_DESIGN_MD) -> None:
        self.ref = f"{REPO}#{number}"
        self.issue: dict[str, Any] = {
            "ref": self.ref,
            "repo": REPO,
            "number": number,
            "title": "Demo",
            "body": body,
            "state": "open",
            "assignee": OWNER,
            "assignees": [OWNER],
            "labels": ["loop"],
            "comments": [],
            "prs": {},
            "merged_prs": {},
        }
        self._cid = 0
        self.add("intake", "intake", by="搭档", owner=OWNER, source="用户", repos=[REPO], brought={"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"})

    def add(self, kind: str, key: str, *, by: str = "搭档", stage: str = "", attempt: int | None = None, refs: list[str] | None = None, body: str = "ok", **extra: Any) -> dict[str, Any]:
        self._cid += 1
        rec: dict[str, Any] = {
            "v": 1,
            "kind": kind,
            "key": key,
            "by": by,
            "stage": stage,
            "refs": list(refs or []),
            "at": now_iso(),
            **extra,
        }
        if attempt is not None:
            rec["attempt"] = attempt
        rendered = render_record_comment(self.issue["title"], rec, body)
        self.issue["comments"].append(
            {
                "id": self._cid,
                "author": OWNER,
                "body": rendered,
                "url": f"https://example.test/{self.ref}#c{self._cid}",
            }
        )
        return rec

    def plan(self, version: int, stages: list[str], *, confirm: dict[str, str] | None = None, gates: dict[str, str] | None = None, review_limit: int | None = None, redo: list[str] | None = None, refs: list[str] | None = None) -> dict[str, Any]:
        stage_objs = [
            {"id": sid, "name": f"阶段{sid}", "task": f"执行 {sid}", "done_when": [{"id": "C1", "text": "完成"}]}
            for sid in stages
        ]
        extra: dict[str, Any] = {
            "version": version,
            "stages": stage_objs,
            "gates": gates if gates is not None else {"进入需求规划": "自动", "进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
            "confirm": confirm if confirm is not None else dict(DEFAULT_CONFIRM),
            "retro": False,
            "prod_verify": False,
        }
        if review_limit is not None:
            extra["review_limit"] = review_limit
        if redo:
            extra["redo"] = list(redo)
        return self.add("plan", f"plan:v{version}", by="搭档", refs=refs, **extra)

    def run_on(self) -> dict[str, Any]:
        return self.add("run", "run:1", by="搭档", state="on")

    def design(self, version: int, *, design_hash: str, te_hash: str, hash_val: str | None = None, by: str = "搭档", stage: str = "", attempt: int | None = None, refs: list[str] | None = None, missing: list[str] | None = None) -> dict[str, Any]:
        return self.add(
            "design",
            f"design:v{version}",
            by=by,
            stage=stage,
            attempt=attempt,
            refs=refs,
            version=version,
            hash=hash_val or f"full-{version}",
            design_hash=design_hash,
            te_hash=te_hash,
            origin="正文",
            missing=list(missing or []),
        )

    def brief(self, unit: str, attempt: int = 1, *, session: str = "阶段", branch: str | None = None, refs: list[str] | None = None) -> dict[str, Any]:
        extra: dict[str, Any] = {
            "title": f"Demo·{unit}",
            "session": session,
            "done_when": [{"id": "C1", "text": "完成"}],
        }
        if branch is not None:
            extra["branch"] = branch
        return self.add("brief", f"brief:{unit}#{attempt}", by="调度", stage=unit, attempt=attempt, refs=refs, **extra)

    def review(self, unit: str, attempt: int, rnd: int, *, passed: bool, blocking: int) -> dict[str, Any]:
        by = "修复" if unit.startswith("3.修-") else "阶段"
        return self.add(
            "review",
            f"review:{unit}#{attempt}-r{rnd}",
            by=by,
            stage=unit,
            attempt=attempt,
            refs=[f"brief:{unit}#{attempt}"],
            round=rnd,
            **{"pass": passed, "blocking": blocking},
        )

    def receipt(self, unit: str, attempt: int = 1, *, status: str = "完成", reason: str | None = None, stop: bool = True, host_verified: bool | None = None) -> dict[str, Any]:
        by = "修复" if unit.startswith("3.修-") else "阶段"
        checks = [{"id": "C1", "ok": status == "完成", "evidence": "real evidence"}]
        extra: dict[str, Any] = {"status": status, "checks": checks}
        if reason is not None:
            extra["reason"] = reason
        rec = self.add("receipt", f"receipt:{unit}#{attempt}", by=by, stage=unit, attempt=attempt, refs=[f"brief:{unit}#{attempt}"], **extra)
        if stop:
            self.stop(unit, attempt, host_verified=host_verified)
        return rec

    def stop(self, unit: str, attempt: int = 1, *, host_verified: bool | None = None) -> dict[str, Any]:
        extra: dict[str, Any] = {"brief": f"brief:{unit}#{attempt}", "reason": "done"}
        if host_verified is not None:
            extra["host_verified"] = host_verified
        return self.add("stopped", f"stopped:brief:{unit}#{attempt}", by="调度", stage=unit, attempt=attempt, refs=[f"brief:{unit}#{attempt}"], **extra)

    def fold(self):
        return fold_issue(self.issue, OWNER)

    def checker_state(self):
        return checker._Issue(self.ref, self.issue, OWNER)


def _run_cli(argv: list[str], *, cwd: Path, home: Path) -> tuple[int, str, str]:
    saved = {k: os.environ.get(k) for k in ("XXN_LOOP_HOME", "XXN_LOOP_SESSION_ROOT", "LOOP_CONFIG", "XXN_LOOP_HOST_SESSIONS", "XXN_LOOP_PATROL_PRESCREEN_CMD")}
    for k in saved:
        os.environ.pop(k, None)
    os.environ["XXN_LOOP_HOME"] = str(home)
    out_buf, err_buf = io.StringIO(), io.StringIO()
    old_cwd = Path.cwd()
    try:
        os.chdir(cwd)
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = loop_mod.main(argv)
        return rc, out_buf.getvalue(), err_buf.getvalue()
    finally:
        os.chdir(old_cwd)
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class TestI3FirstRoundReworkRelaxation(unittest.TestCase):
    def test_attempt1_review_locked_unit_and_merge_fail_and_attempt2_hard_lock(self) -> None:
        b = _LedgerBuilder()
        b.plan(1, ["3.1"], confirm={"确认开工": "关", "合并进基线": "关"}, review_limit=2)
        b.run_on()
        b.design(1, design_hash="d1", te_hash="t1")
        b.add("confirm", "confirm:自动:确认开工:ask:入口:3.1:p0:r1", by="偏好", stage="3.1", attempt=1, decision="同意")
        b.brief("3.1", 1, branch="loopwork/org+app-1-3.1-r1")
        b.review("3.1", 1, 1, passed=False, blocking=1)
        b.review("3.1", 1, 2, passed=False, blocking=1)
        b.receipt("3.1", 1, status="卡住", reason="评审超限", stop=True)

        # Raising or removing review_limit later MUST NOT unlock 3.1#1.
        b.plan(2, ["3.1"], confirm={"确认开工": "关", "合并进基线": "关"}, review_limit=5)
        b.plan(3, ["3.1"], confirm={"确认开工": "关", "合并进基线": "关"}, review_limit=None)

        ru1 = "裁决:receipt:3.1#1"
        folded = b.fold()
        pol1 = ruling_policy_for_unit(folded, ru1)
        self.assertEqual(pol1["category"], "unit_restricted")
        self.assertEqual(pol1["allowed_outcomes"], {"返工", "超出授权"})
        self.assertEqual(pol1["ask_options"], RULING_UNIT_OPTIONS)
        self.assertEqual(_locked_ruling_outcomes(folded, "3.1", 1), {"返工", "超出授权"})

        # Parity with indep_checker._policy
        c_allowed, c_opts, _ = checker._policy(b.checker_state(), ru1)
        self.assertEqual(c_allowed, {"返工", "超出授权"})
        self.assertEqual(c_opts, RULING_UNIT_OPTIONS)

        # Submitting 返工 on 3.1#1 ruling passes fold Pass 4a and automatically reopens 3.1#2!
        b.brief(ru1, 1, session="裁决", refs=["receipt:3.1#1"])
        b.add("ruling", f"ruling:{ru1}#1", by="裁决", stage=ru1, attempt=1, refs=[f"brief:{ru1}#1"], outcome="返工", instructions="修复 R2 阻塞项")
        b.stop(ru1, 1)
        folded_after_r1 = b.fold()
        self.assertEqual(folded_after_r1.corrupted, [])
        actions, _ = evaluate_issue(folded_after_r1, {"owner": OWNER, "repos": [REPO]})
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["type"], "开会话")
        self.assertEqual((actions[0]["unit"], actions[0]["attempt"]), ("3.1", 2))

        # Re-open 3.1#2 under review_limit=2 and hit limit a second time -> strictly locked to {"超出授权"}.
        b.plan(4, ["3.1"], confirm={"确认开工": "关", "合并进基线": "关"}, review_limit=2)
        b.brief("3.1", 2, branch="loopwork/org+app-1-3.1-r1", refs=[f"ruling:{ru1}#1"])
        b.review("3.1", 2, 1, passed=False, blocking=1)
        b.review("3.1", 2, 2, passed=False, blocking=1)
        b.receipt("3.1", 2, status="卡住", reason="二次触限", stop=True)

        ru2 = "裁决:receipt:3.1#2"
        folded2 = b.fold()
        pol2 = ruling_policy_for_unit(folded2, ru2)
        self.assertEqual(pol2["allowed_outcomes"], {"超出授权"})
        self.assertEqual(checker._policy(b.checker_state(), ru2)[0], {"超出授权"})

        # Injecting 返工 on 3.1#2 ruling is flagged as I3 corrupted by Pass 4a.
        b.brief(ru2, 1, session="裁决", refs=["receipt:3.1#2"])
        b.add("ruling", f"ruling:{ru2}#1", by="裁决", stage=ru2, attempt=1, refs=[f"brief:{ru2}#1"], outcome="返工", instructions="越权返工")
        folded_bad = b.fold()
        self.assertTrue(any("裁决越权（I3）" in c.error for c in folded_bad.corrupted), folded_bad.corrupted)

    def test_merge_fail_trigger_inherits_i3_lock_and_keeps_merge_fail_options(self) -> None:
        b = _LedgerBuilder()
        b.plan(1, ["3.1"], confirm={"确认开工": "关", "合并进基线": "关"}, review_limit=1)
        b.run_on()
        b.design(1, design_hash="d1", te_hash="t1")
        b.brief("3.1", 1, branch="loopwork/org+app-1-3.1-r1")
        b.review("3.1", 1, 1, passed=False, blocking=1)
        b.receipt("3.1", 1, status="卡住", reason="超限", stop=True)
        b.add("merge", "merge:3.1#1:失败", by="调度", stage="3.1", attempt=1, unit="3.1", pr="PR #1", reason="冲突")

        ru_m1 = "裁决:merge:3.1#1:失败"
        pol1 = ruling_policy_for_unit(b.fold(), ru_m1)
        self.assertEqual(pol1["category"], "merge_fail")
        self.assertEqual(pol1["allowed_outcomes"], {"返工", "超出授权"})
        self.assertEqual(pol1["ask_options"], RULING_MERGE_FAIL_OPTIONS)
        self.assertEqual(checker._policy(b.checker_state(), ru_m1)[:2], ({"返工", "超出授权"}, RULING_MERGE_FAIL_OPTIONS))

        # Second attempt merge_fail with review_limit lock -> {"超出授权"} + RULING_MERGE_FAIL_OPTIONS.
        b.brief("3.1", 2, branch="loopwork/org+app-1-3.1-r1")
        b.review("3.1", 2, 1, passed=False, blocking=1)
        b.receipt("3.1", 2, status="卡住", reason="二次超限", stop=True)
        b.add("merge", "merge:3.1#2:失败", by="调度", stage="3.1", attempt=2, unit="3.1", pr="PR #1", reason="冲突")

        ru_m2 = "裁决:merge:3.1#2:失败"
        pol2 = ruling_policy_for_unit(b.fold(), ru_m2)
        self.assertEqual(pol2["category"], "merge_fail")
        self.assertEqual(pol2["allowed_outcomes"], {"超出授权"})
        self.assertEqual(pol2["ask_options"], RULING_MERGE_FAIL_OPTIONS)
        self.assertEqual(checker._policy(b.checker_state(), ru_m2)[:2], ({"超出授权"}, RULING_MERGE_FAIL_OPTIONS))

    def test_stage5_always_locked_and_bool_attempt_never_relaxes_and_pass4a_temporal_index(self) -> None:
        # Stage 5 attempt 1 stays strictly locked to {"超出授权"}.
        b5 = _LedgerBuilder()
        b5.plan(1, ["5"], review_limit=1)
        b5.run_on()
        b5.brief("5", 1)
        b5.receipt("5", 1, status="卡住", reason="上线阻断", stop=True)
        ru5 = "裁决:receipt:5#1"
        self.assertEqual(ruling_policy_for_unit(b5.fold(), ru5)["allowed_outcomes"], {"超出授权"})
        self.assertEqual(checker._policy(b5.checker_state(), ru5)[0], {"超出授权"})

        # Bool raw attempt must never satisfy strict_first.
        b_bool = _LedgerBuilder()
        b_bool.plan(1, ["3.1"], review_limit=1)
        b_bool.brief("3.1", 1)
        b_bool.review("3.1", 1, 1, passed=False, blocking=1)
        b_bool.receipt("3.1", 1, status="卡住", reason="超限", stop=True)
        self.assertEqual(_locked_ruling_outcomes(b_bool.fold(), "3.1", 1, raw_attempt=True), {"超出授权"})
        self.assertEqual(_locked_ruling_outcomes(b_bool.fold(), "3.1", True), {"超出授权"})  # type: ignore[arg-type]

        # Pass 4a & temporal at_idx: verify allowed_outcomes across time slices before/after review, receipt anchor, and plan changes.
        b_t = _LedgerBuilder()
        b_t.plan(1, ["3.1"], confirm={"确认开工": "关", "合并进基线": "关"}, review_limit=2)
        b_t.run_on()
        b_t.design(1, design_hash="d1", te_hash="t1")
        b_t.brief("3.1", 1)
        b_t.review("3.1", 1, 1, passed=False, blocking=1)
        b_t.review("3.1", 1, 2, passed=False, blocking=1)
        b_t.receipt("3.1", 1, status="卡住", reason="评审达上限", stop=True)
        b_t.plan(2, ["3.1"], confirm={"确认开工": "关", "合并进基线": "关"}, review_limit=5)
        ru = "裁决:receipt:3.1#1"
        b_t.brief(ru, 1, session="裁决", refs=["receipt:3.1#1"])
        b_t.add("ruling", f"ruling:{ru}#1", by="裁决", stage=ru, attempt=1, refs=[f"brief:{ru}#1"], outcome="返工", instructions="首轮触限返工")
        b_t.stop(ru, 1)

        folded_t = b_t.fold()
        state_t = b_t.checker_state()
        idx_r1 = folded_t.record_index["review:3.1#1-r1"]
        idx_r2 = folded_t.record_index["review:3.1#1-r2"]
        idx_rcpt = folded_t.record_index["receipt:3.1#1"]
        idx_p2 = folded_t.record_index["plan:v2"]
        cid_r1 = folded_t.comment_id_by_key["review:3.1#1-r1"]
        cid_r2 = folded_t.comment_id_by_key["review:3.1#1-r2"]
        cid_rcpt = folded_t.comment_id_by_key["receipt:3.1#1"]
        cid_p2 = folded_t.comment_id_by_key["plan:v2"]

        # At r1 (under limit=2): NOT locked -> normal 4 outcomes
        self.assertEqual(ruling_policy_for_unit(folded_t, ru, at_idx=idx_r1)["allowed_outcomes"], {"返工", "放行", "改计划", "超出授权"})
        self.assertEqual(checker._policy(state_t, ru, until=cid_r1)[0], {"返工", "放行", "改计划", "超出授权"})
        # At r2, receipt, and plan:v2 (raised to 5): permanently locked -> attempt=1 allows {"返工", "超出授权"}
        for idx_cut, cid_cut in ((idx_r2, cid_r2), (idx_rcpt, cid_rcpt), (idx_p2, cid_p2)):
            self.assertEqual(ruling_policy_for_unit(folded_t, ru, at_idx=idx_cut)["allowed_outcomes"], {"返工", "超出授权"})
            self.assertEqual(checker._policy(state_t, ru, until=cid_cut)[0], {"返工", "超出授权"})
        self.assertEqual(folded_t.corrupted, [])

        # Lowering review_limit AFTER receipt anchor does NOT retroactively lock an already-delivered attempt.
        b_low = _LedgerBuilder()
        b_low.plan(1, ["3.1"], confirm={"确认开工": "关", "合并进基线": "关"}, review_limit=3)
        b_low.run_on()
        b_low.design(1, design_hash="d1", te_hash="t1")
        b_low.brief("3.1", 1)
        b_low.review("3.1", 1, 1, passed=False, blocking=1)
        b_low.receipt("3.1", 1, status="卡住", reason="普通卡住", stop=True)
        b_low.plan(2, ["3.1"], confirm={"确认开工": "关", "合并进基线": "关"}, review_limit=1)
        folded_low = b_low.fold()
        state_low = b_low.checker_state()
        idx_low_p2 = folded_low.record_index["plan:v2"]
        cid_low_p2 = folded_low.comment_id_by_key["plan:v2"]
        self.assertEqual(ruling_policy_for_unit(folded_low, ru, at_idx=idx_low_p2)["allowed_outcomes"], {"返工", "放行", "改计划", "超出授权"})
        self.assertEqual(checker._policy(state_low, ru, until=cid_low_p2)[0], {"返工", "放行", "改计划", "超出授权"})


class TestStage2SingleSwitchAndLegacyDualReplay(unittest.TestCase):
    def test_stage2_single_switch_and_te_only_or_design_only_reconfirm(self) -> None:
        self.assertEqual(unit_confirm_nodes(None, "2"), ["需求设计"])
        self.assertEqual(set(DEFAULT_CONFIRM.keys()), {"承接", "需求设计", "确认开工", "合并进基线", "合并主分支"})
        self.assertNotIn("测试期望", DEFAULT_CONFIRM)
        self.assertNotIn("测试期望", TIER_PLAN_PRESETS["直行"]["confirm"])

        b = _LedgerBuilder()
        b.plan(1, ["2", "3.1"], confirm={"需求设计": "开", "确认开工": "关", "合并进基线": "关"})
        b.run_on()
        b.brief("2", 1)
        b.design(1, design_hash="d1", te_hash="t1", by="阶段", stage="2", attempt=1, refs=["brief:2#1"])
        b.receipt("2", 1, status="完成", stop=True)

        # Only ONE ask emitted: ask:需求设计:2#1
        actions, _ = evaluate_issue(b.fold(), {"owner": OWNER, "repos": [REPO]})
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["local_ask_key"], "ask:需求设计:2#1")

        b.add("ask", "ask:需求设计:2#1", by="调度", stage="2", attempt=1, topic="需求设计", options=[], refs=["receipt:2#1"])
        b.add("confirm", "confirm:ask:需求设计:2#1", by="用户", stage="2", attempt=1, decision="同意", refs=["ask:需求设计:2#1"])

        folded = b.fold()
        self.assertTrue(is_unit_done(folded, "2"))
        self.assertEqual((folded.confirmed_design_hash, folded.confirmed_te_hash), ("d1", "t1"))
        self.assertEqual(checker._design_state(b.checker_state())[1], {"需求设计": "d1", "测试期望": "t1"})

        # Open 3.1#1, then change ONLY te_hash -> reconfirm returns ["需求设计"] (single switch)!
        b.add("confirm", "confirm:自动:确认开工:ask:入口:3.1:p0:r1", by="偏好", stage="3.1", attempt=1, decision="同意")
        b.brief("3.1", 1, branch="loopwork/org+app-1-3.1-r1")
        b.receipt("3.1", 1, status="完成", stop=True)
        b.design(2, design_hash="d1", te_hash="t2")

        folded_te = b.fold()
        self.assertEqual(design_reconfirm_needed(folded_te), ["需求设计"])
        actions_te, _ = evaluate_issue(folded_te, {"owner": OWNER, "repos": [REPO]})
        self.assertEqual([a["local_ask_key"] for a in actions_te], ["ask:需求设计:design:v2"])

        b.add("ask", "ask:需求设计:design:v2", by="调度", topic="需求设计", options=[], refs=["design:v2"])
        b.add("confirm", "confirm:ask:需求设计:design:v2", by="用户", decision="同意", refs=["ask:需求设计:design:v2"])

        folded_reconf = b.fold()
        self.assertEqual((folded_reconf.confirmed_design_hash, folded_reconf.confirmed_te_hash), ("d1", "t2"))
        self.assertEqual(design_reconfirm_needed(folded_reconf), [])
        self.assertEqual(checker._design_changes(b.checker_state()), {})

        # Unmerged 3.1#1 invalidated -> automatically reopens 3.1#2.
        actions_open2, _ = evaluate_issue(folded_reconf, {"owner": OWNER, "repos": [REPO]})
        self.assertEqual(actions_open2[0]["type"], "开会话")
        self.assertEqual((actions_open2[0]["unit"], actions_open2[0]["attempt"]), ("3.1", 2))

    def test_direct_confirms_legacy_dual_split_forged_pref_monotonic_and_version_boundary(self) -> None:
        # 1) Direct confirms without ask (single-switch & legacy dual-switch)
        b_dir = _LedgerBuilder()
        b_dir.plan(1, ["2", "3.1"])
        b_dir.brief("2", 1)
        b_dir.design(1, design_hash="d1", te_hash="t1", by="阶段", stage="2", attempt=1, refs=["brief:2#1"])
        b_dir.receipt("2", 1, status="完成", stop=True)
        b_dir.add("confirm", "confirm:需求设计:2#1", by="用户", stage="2", attempt=1, decision="同意")
        f_dir = b_dir.fold()
        self.assertTrue(is_unit_done(f_dir, "2"))
        self.assertEqual((f_dir.confirmed_design_hash, f_dir.confirmed_te_hash), ("d1", "t1"))
        self.assertTrue(checker._unit_done(b_dir.checker_state(), "2")[0])

        # 2) Legacy dual ask with only 需求设计 approved -> NOT done; interleaved design:v2 -> reconfirm 需求设计
        b_inter = _LedgerBuilder()
        b_inter.plan(1, ["2", "3.1"])
        b_inter.brief("2", 1)
        b_inter.design(1, design_hash="d1", te_hash="t1", by="阶段", stage="2", attempt=1, refs=["brief:2#1"])
        b_inter.receipt("2", 1, status="完成", stop=True)
        b_inter.add("ask", "ask:需求设计:2#1", by="调度", stage="2", attempt=1, topic="需求设计", options=[])
        b_inter.add("ask", "ask:测试期望:2#1", by="调度", stage="2", attempt=1, topic="测试期望", options=[])
        b_inter.add("confirm", "confirm:ask:需求设计:2#1", by="用户", stage="2", attempt=1, decision="同意", refs=["ask:需求设计:2#1"])
        f_half = b_inter.fold()
        self.assertFalse(is_unit_done(f_half, "2"))
        self.assertEqual(effective_unit_confirm_nodes(f_half, f_half.plan, "2", f_half.unit_attempts["2"][1]), ["需求设计", "测试期望"])
        self.assertFalse(checker._unit_done(b_inter.checker_state(), "2")[0])

        b_inter.design(2, design_hash="d2", te_hash="t1")
        b_inter.add("confirm", "confirm:ask:测试期望:2#1", by="用户", stage="2", attempt=1, decision="同意", refs=["ask:测试期望:2#1"])
        f_inter = b_inter.fold()
        self.assertTrue(is_unit_done(f_inter, "2"))
        self.assertEqual((f_inter.confirmed_design_hash, f_inter.confirmed_te_hash), ("d1", "t1"))
        self.assertEqual(design_reconfirm_needed(f_inter), ["需求设计"])
        self.assertEqual(set(checker._design_changes(b_inter.checker_state())), {"需求设计"})

        # 3) Forged by="偏好" when switch is "开" is ignored for split & baseline
        b_forge = _LedgerBuilder()
        b_forge.plan(1, ["2", "3.1"], confirm={"需求设计": "开", "测试期望": "开"})
        b_forge.brief("2", 1)
        b_forge.design(1, design_hash="d1", te_hash="t1", by="阶段", stage="2", attempt=1, refs=["brief:2#1"])
        b_forge.receipt("2", 1, status="完成", stop=True)
        b_forge.add("confirm", "confirm:自动:测试期望:2#1", by="偏好", stage="2", attempt=1, decision="同意")
        b_forge.add("confirm", "confirm:需求设计:2#1", by="用户", stage="2", attempt=1, decision="同意")
        f_forge = b_forge.fold()
        self.assertTrue(is_unit_done(f_forge, "2"))
        self.assertEqual((f_forge.confirmed_design_hash, f_forge.confirmed_te_hash), ("d1", "t1"))
        self.assertEqual(checker._design_state(b_forge.checker_state())[1], {"需求设计": "d1", "测试期望": "t1"})

        # 4) Late confirm of older design:v2 after design:v3 NEVER rolls back hashes or design_confirmed_at_idx
        b_mono = _LedgerBuilder()
        b_mono.plan(1, ["3.1"], confirm={"确认开工": "开"})
        b_mono.design(1, design_hash="d1", te_hash="t1")
        b_mono.add("ask", "ask:入口:3.1:p0:r1", by="调度", stage="3.1", attempt=1, topic="确认开工", options=[])
        b_mono.add("confirm", "confirm:ask:入口:3.1:p0:r1", by="用户", stage="3.1", attempt=1, decision="同意", refs=["ask:入口:3.1:p0:r1"])
        b_mono.design(2, design_hash="d2", te_hash="t2")
        b_mono.add("ask", "ask:需求设计:design:v2", by="调度", topic="需求设计", options=[])
        b_mono.design(3, design_hash="d3", te_hash="t3")
        b_mono.add("ask", "ask:需求设计:design:v3", by="调度", topic="需求设计", options=[])
        b_mono.add("confirm", "confirm:ask:需求设计:design:v3", by="用户", decision="同意", refs=["ask:需求设计:design:v3"])
        f_v3 = b_mono.fold()
        idx_v3 = f_v3.design_confirmed_at_idx

        b_mono.add("confirm", "confirm:ask:需求设计:design:v2", by="用户", decision="同意", refs=["ask:需求设计:design:v2"])
        f_late = b_mono.fold()
        self.assertEqual((f_late.confirmed_design_hash, f_late.confirmed_te_hash), ("d3", "t3"))
        self.assertEqual(f_late.design_confirmed_at_idx, idx_v3)
        self.assertEqual(design_reconfirm_needed(f_late), [])
        self.assertEqual(checker._design_changes(b_mono.checker_state()), {})

        # 5) redo=["2"] ignores late answer to pre-redo ask
        b_redo = _LedgerBuilder()
        b_redo.plan(1, ["2", "3.1"])
        b_redo.brief("2", 1)
        b_redo.design(1, design_hash="d1", te_hash="t1", by="阶段", stage="2", attempt=1, refs=["brief:2#1"])
        b_redo.receipt("2", 1, status="完成", stop=True)
        b_redo.add("ask", "ask:需求设计:2#1", by="调度", stage="2", attempt=1, topic="需求设计", options=[])
        b_redo.add("ask", "ask:测试期望:2#1", by="调度", stage="2", attempt=1, topic="测试期望", options=[])
        b_redo.plan(2, ["2", "3.1"], redo=["2"])
        b_redo.brief("2", 2)
        b_redo.design(2, design_hash="d2", te_hash="t2", by="阶段", stage="2", attempt=2, refs=["brief:2#2"])
        b_redo.receipt("2", 2, status="完成", stop=True)
        b_redo.add("confirm", "confirm:需求设计:2#2", by="用户", stage="2", attempt=2, decision="同意")
        b_redo.design(3, design_hash="d2", te_hash="t3")
        b_redo.add("confirm", "confirm:ask:需求设计:2#1", by="用户", stage="2", attempt=1, decision="同意", refs=["ask:需求设计:2#1"])
        f_redo = b_redo.fold()
        self.assertEqual((f_redo.confirmed_design_hash, f_redo.confirmed_te_hash), ("d2", "t2"))
        self.assertEqual(design_reconfirm_needed(f_redo), ["需求设计"])
        self.assertEqual(checker._design_state(b_redo.checker_state())[1], {"需求设计": "d2", "测试期望": "t2"})

        # 6) design:v1 vs design:v10 regex boundary
        b_ver = _LedgerBuilder()
        b_ver.plan(1, ["3.1"])
        b_ver.design(1, design_hash="d1", te_hash="t1")
        b_ver.add("ask", "ask:测试期望:design:v10", by="调度", topic="测试期望", options=[])
        f_ver = b_ver.fold()
        self.assertFalse(has_legacy_te_split(f_ver, cutoff_idx=-1, design_ver="1"))
        self.assertTrue(has_legacy_te_split(f_ver, cutoff_idx=-1, design_ver="10"))

    def test_r1_regressions_plan_switch_formal_reject_and_pending_confirm_order(self) -> None:
        # B1: Stage 2 delivers under 需求设计=关, then plan:v2 switches 需求设计=开 before confirm.
        # B9 MUST emit ask (NOT I5-violating auto-confirm); forged by=偏好 after plan:v2 MUST NOT finish Stage 2;
        # user confirm MUST establish baseline so later TE-only design:v2 triggers reconfirm & stops 3.1#1.
        b1 = _LedgerBuilder()
        b1.plan(1, ["2", "3.1"], confirm={"需求设计": "关", "确认开工": "关", "合并进基线": "关"})
        b1.run_on()
        b1.brief("2", 1)
        b1.design(1, design_hash="d1", te_hash="t1", by="阶段", stage="2", attempt=1, refs=["brief:2#1"])
        b1.receipt("2", 1, status="完成", stop=True)
        b1.plan(2, ["2", "3.1"], confirm={"需求设计": "开", "确认开工": "关", "合并进基线": "关"})

        acts_b1, _ = evaluate_issue(b1.fold(), {"owner": OWNER, "repos": [REPO]})
        self.assertEqual(len(acts_b1), 1)
        self.assertEqual(acts_b1[0]["type"], "记待您确认并敲搭档")
        self.assertEqual(acts_b1[0]["local_ask_key"], "ask:需求设计:2#1")

        # Forged auto-confirm written after plan:v2 (需求设计=开) must be rejected by both is_unit_done and baseline!
        b1_forged = _LedgerBuilder()
        b1_forged.issue["comments"] = list(b1.issue["comments"])
        b1_forged._cid = b1._cid
        b1_forged.add("confirm", "confirm:自动:需求设计:2#1", by="偏好", stage="2", attempt=1, decision="同意", refs=["receipt:2#1"])
        f_b1_forged = b1_forged.fold()
        self.assertFalse(is_unit_done(f_b1_forged, "2"))
        self.assertIsNone(f_b1_forged.confirmed_design_hash)
        self.assertIsNone(f_b1_forged.confirmed_te_hash)

        # Legitimate user confirm establishes baseline and subsequent TE-only design:v2 stops 3.1#1 & asks reconfirm.
        b1.add("ask", "ask:需求设计:2#1", by="调度", stage="2", attempt=1, topic="需求设计", options=[], refs=["receipt:2#1"])
        b1.add("confirm", "confirm:ask:需求设计:2#1", by="用户", stage="2", attempt=1, decision="同意", refs=["ask:需求设计:2#1"])
        f_b1 = b1.fold()
        self.assertTrue(is_unit_done(f_b1, "2"))
        self.assertEqual((f_b1.confirmed_design_hash, f_b1.confirmed_te_hash), ("d1", "t1"))
        b1.add("confirm", "confirm:自动:确认开工:ask:入口:3.1:p0:r1", by="偏好", stage="3.1", attempt=1, decision="同意")
        b1.brief("3.1", 1, branch="loopwork/org+app-1-3.1-r1")
        b1.design(2, design_hash="d1", te_hash="t2")
        f_b1_v2 = b1.fold()
        self.assertEqual(design_reconfirm_needed(f_b1_v2), ["需求设计"])
        acts_stop, _ = evaluate_issue(f_b1_v2, {"owner": OWNER, "repos": [REPO]})
        self.assertEqual(acts_stop[0]["type"], "结束会话")

        # B2: Earlier direct confirm:需求设计:2#1 (同意) must NOT override a later formal rejection on ask:需求设计:2#1.
        b2 = _LedgerBuilder()
        b2.plan(1, ["2", "3.1"], confirm={"需求设计": "开", "确认开工": "关"})
        b2.run_on()
        b2.brief("2", 1)
        b2.design(1, design_hash="d1", te_hash="t1", by="阶段", stage="2", attempt=1, refs=["brief:2#1"])
        b2.receipt("2", 1, status="完成", stop=True)
        b2.add("confirm", "confirm:需求设计:2#1", by="用户", stage="2", attempt=1, decision="同意")
        b2.add("ask", "ask:需求设计:2#1", by="调度", stage="2", attempt=1, topic="需求设计", options=[], refs=["receipt:2#1"])
        b2.add("ask", "ask:测试期望:2#1", by="调度", stage="2", attempt=1, topic="测试期望", options=[], refs=["receipt:2#1"])
        b2.add("confirm", "confirm:ask:需求设计:2#1", by="用户", stage="2", attempt=1, decision="拒绝", answer="方案需重做", refs=["ask:需求设计:2#1"])
        b2.add("confirm", "confirm:ask:测试期望:2#1", by="用户", stage="2", attempt=1, decision="同意", refs=["ask:测试期望:2#1"])
        f_b2 = b2.fold()
        self.assertFalse(is_unit_done(f_b2, "2"))
        acts_b2, _ = evaluate_issue(f_b2, {"owner": OWNER, "repos": [REPO]})
        self.assertEqual([(a["type"], a.get("unit"), a.get("attempt")) for a in acts_b2], [("开会话", "2", 2)])

        # F1: Stage 2 待确认 + after_confirm=完成 under 需求设计=关 must ask 回执提问 FIRST (no premature auto-confirm),
        # and an auto-confirm written BEFORE confirm:ask:回执提问:2#1 must NOT mark Stage 2 done (parity with indep_checker).
        b_f1 = _LedgerBuilder()
        b_f1.plan(1, ["2", "3.1"], confirm={"需求设计": "关", "确认开工": "关"})
        b_f1.run_on()
        b_f1.brief("2", 1)
        b_f1.design(1, design_hash="d1", te_hash="t1", by="阶段", stage="2", attempt=1, refs=["brief:2#1"])
        b_f1.add(
            "receipt", "receipt:2#1", by="阶段", stage="2", attempt=1,
            refs=["brief:2#1", "design:v1"], status="待确认",
            checks=[{"id": "C1", "ok": True, "evidence": "ok"}],
            question="选择方案？", options=["甲", "乙"], after_confirm="完成",
        )
        b_f1.stop("2", 1)
        acts_f1, _ = evaluate_issue(b_f1.fold(), {"owner": OWNER, "repos": [REPO]})
        self.assertEqual([a.get("local_ask_key") for a in acts_f1], ["ask:回执提问:2#1"])

        # Hand-crafted out-of-order ledger: auto-confirm precedes confirm:ask:回执提问:2#1 -> NOT done in both engine & checker.
        b_f1.add("confirm", "confirm:自动:需求设计:2#1", by="偏好", stage="2", attempt=1, decision="同意", refs=["receipt:2#1"])
        b_f1.add("ask", "ask:回执提问:2#1", by="调度", stage="2", attempt=1, topic="回执提问", options=["甲", "乙"], refs=["receipt:2#1"])
        b_f1.add("confirm", "confirm:ask:回执提问:2#1", by="用户", stage="2", attempt=1, choice="甲", refs=["ask:回执提问:2#1"])
        self.assertFalse(is_unit_done(b_f1.fold(), "2"))
        self.assertFalse(checker._unit_done(b_f1.checker_state(), "2")[0])

        # F2: Stage 2 待确认 + after_confirm=完成 started under 需求设计=开, plan switches to 需求设计=关 before
        # confirm:ask:回执提问:2#1; user reply to earlier ask:需求设计:2#1 must NOT mark Stage 2 done (parity with indep_checker).
        b_f2 = _LedgerBuilder()
        b_f2.plan(1, ["2", "3.1"], confirm={"需求设计": "开", "确认开工": "关"})
        b_f2.run_on()
        b_f2.brief("2", 1)
        b_f2.design(1, design_hash="d1", te_hash="t1", by="阶段", stage="2", attempt=1, refs=["brief:2#1"])
        b_f2.add(
            "receipt", "receipt:2#1", by="阶段", stage="2", attempt=1,
            refs=["brief:2#1", "design:v1"], status="待确认",
            checks=[{"id": "C1", "ok": True, "evidence": "ok"}],
            question="选择方案？", options=["甲", "乙"], after_confirm="完成",
        )
        b_f2.stop("2", 1)
        b_f2.add("ask", "ask:需求设计:2#1", by="调度", stage="2", attempt=1, topic="需求设计", options=[], refs=["receipt:2#1"])
        b_f2.add("ask", "ask:回执提问:2#1", by="调度", stage="2", attempt=1, topic="回执提问", options=["甲", "乙"], refs=["receipt:2#1"])
        b_f2.plan(2, ["2", "3.1"], confirm={"需求设计": "关", "确认开工": "关"})
        b_f2.add("confirm", "confirm:ask:回执提问:2#1", by="用户", stage="2", attempt=1, choice="甲", refs=["ask:回执提问:2#1"])
        b_f2.add("confirm", "confirm:ask:需求设计:2#1", by="用户", stage="2", attempt=1, decision="同意", refs=["ask:需求设计:2#1"])
        self.assertFalse(is_unit_done(b_f2.fold(), "2"))
        self.assertFalse(checker._unit_done(b_f2.checker_state(), "2")[0])
        # Engine recovers cleanly by emitting confirm:自动:需求设计:2#1 (by=偏好) rather than opening 3.1 prematurely!
        acts_f2, _ = evaluate_issue(b_f2.fold(), {"owner": OWNER, "repos": [REPO]})
        self.assertEqual([(a["type"], a.get("confirm_key")) for a in acts_f2], [("记确认（自动通过）", "confirm:自动:需求设计:2#1")])


class TestLegacyConfigTeConfirmCompat(unittest.TestCase):
    def test_legacy_preferences_and_plan_te_key_compat_and_invalid_rejected(self) -> None:
        self.assertEqual(DEPRECATED_CONFIRM_NODES, frozenset({"测试期望"}))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            repo = root / "repo"
            home.mkdir()
            (repo / ".xxn-loop").mkdir(parents=True)

            # Personal & repo YAML contain legacy confirm.测试期望: 关 (without setting 需求设计: 关!)
            (home / "preferences.yaml").write_text("confirm:\n  测试期望: 关\n", encoding="utf-8")
            (repo / ".xxn-loop" / "preferences.yaml").write_text("confirm:\n  测试期望: 开\n", encoding="utf-8")

            layered = resolve_layered_config(loop_home=home, repo_dir=repo)
            self.assertNotIn("测试期望", layered.effective.confirm)
            # Legacy 测试期望 MUST NOT mutate 需求设计!
            self.assertEqual(layered.effective.confirm["需求设计"], "开")
            self.assertEqual(len(layered.deprecation_notices), 2)
            self.assertTrue(all("confirm.测试期望" in n and "需求设计" in n for n in layered.deprecation_notices))
            self.assertEqual(layered.conflicts, ())

            # CLI config check / show return rc=0 with non-fatal merge notice
            rc_chk, out_chk, err_chk = _run_cli(["config", "check", "--repo-dir", str(repo), "--json"], cwd=root, home=home)
            self.assertEqual(rc_chk, 0, err_chk)
            chk_data = json.loads(out_chk)
            self.assertTrue(chk_data["ok"])
            self.assertNotIn("测试期望", chk_data["effective"]["confirm"])
            self.assertEqual(len(chk_data["deprecation_notices"]), 2)
            self.assertIn("已合并/废弃配置提示", format_config_check_text(chk_data))

            rc_show, out_show, err_show = _run_cli(["config", "show", "--repo-dir", str(repo)], cwd=root, home=home)
            self.assertEqual(rc_show, 0, err_show)
            self.assertIn("已合并/废弃配置提示", out_show)
            self.assertIn("confirm.测试期望", out_show)
            self.assertIn("已合并/废弃配置提示", format_config_show_text(layered.to_dict()))

            # apply_plan_defaults does NOT inject redundant 测试期望 into newly transcribed plans
            plan_meta = {"version": 1, "tier": "定型", "stages": [{"id": "3.1", "name": "交付", "task": "t", "done_when": ["c"]}]}
            applied = apply_plan_defaults(plan_meta, tier="定型", personal_patch={"confirm": {"测试期望": "关"}}, repo_patch={"confirm": {"测试期望": "开"}})
            self.assertNotIn("测试期望", applied["confirm"])
            self.assertEqual(applied["confirm"]["需求设计"], "开")

            # Explicit plan.md carrying legacy confirm.测试期望: 关 passes offline validation; invalid value fails!
            valid_legacy_plan = (
                "---\nversion: 1\ntier: 定型\nstages:\n"
                "  - id: '3.1'\n    name: 交付\n    task: t\n    done_when: ['c']\n"
                "gates:\n  进入阶段交付: 自动\n"
                "confirm:\n  测试期望: 关\n---\nlegacy plan\n"
            )
            self.assertEqual(validate_plan_input(valid_legacy_plan), [])

            invalid_legacy_plan = valid_legacy_plan.replace("测试期望: 关", "测试期望: 非法值")
            self.assertTrue(validate_plan_input(invalid_legacy_plan))

            with self.assertRaises(ValidationError):
                parse_preferences_yaml("confirm:\n  测试期望: 非法值\n", scope="personal")


class TestCarryOverReworkAttemptLineage(unittest.TestCase):
    def test_carry_over_rework_attempt_matrix(self) -> None:
        # 1) Normal carry-over rework (same -r1 branch, same design hashes) -> True
        b = _LedgerBuilder()
        b.plan(1, ["3.1"], confirm={"确认开工": "关", "合并进基线": "关"})
        b.run_on()
        b.design(1, design_hash="d1", te_hash="t1")
        b.add("confirm", "confirm:自动:确认开工:ask:入口:3.1:p0:r1", by="偏好", stage="3.1", attempt=1, decision="同意")
        b.brief("3.1", 1, branch="loopwork/org+app-1-3.1-r1")
        b.receipt("3.1", 1, status="卡住", reason="返工", stop=True)
        b.brief("3.1", 2, branch="loopwork/org+app-1-3.1-r1")
        f = b.fold()
        self.assertFalse(is_carry_over_rework_attempt(f, "3.1", 1))
        self.assertFalse(is_carry_over_rework_attempt(f, "3.1", True))  # type: ignore[arg-type]
        self.assertFalse(is_carry_over_rework_attempt(f, "2", 2))
        self.assertTrue(is_carry_over_rework_attempt(f, "3.1", 2))

        # 2) Fix batch carry-over rework -> True
        b.brief("3.修-B1", 1, session="修复", branch="loopwork/org+app-1-修B1-r1")
        b.receipt("3.修-B1", 1, status="卡住", reason="返工", stop=True)
        b.brief("3.修-B1", 2, session="修复", branch="loopwork/org+app-1-修B1-r1")
        self.assertTrue(is_carry_over_rework_attempt(b.fold(), "3.修-B1", 2))

        # 3) Design/TE change invalidation -> False (even if branch name stays -r1!)
        b_des = _LedgerBuilder()
        b_des.plan(1, ["3.1"], confirm={"确认开工": "关", "合并进基线": "关"})
        b_des.design(1, design_hash="d1", te_hash="t1")
        b_des.add("confirm", "confirm:自动:确认开工:ask:入口:3.1:p0:r1", by="偏好", stage="3.1", attempt=1, decision="同意")
        b_des.brief("3.1", 1, branch="loopwork/org+app-1-3.1-r1")
        b_des.stop("3.1", 1)
        b_des.design(2, design_hash="d1", te_hash="t2")
        b_des.add("ask", "ask:需求设计:design:v2", by="调度", topic="需求设计", options=[])
        b_des.add("confirm", "confirm:ask:需求设计:design:v2", by="用户", decision="同意", refs=["ask:需求设计:design:v2"])
        b_des.brief("3.1", 2, branch="loopwork/org+app-1-3.1-r1")
        self.assertFalse(is_carry_over_rework_attempt(b_des.fold(), "3.1", 2))

        # 4) Explicit reset=true -> False
        b_rst = _LedgerBuilder()
        b_rst.plan(1, ["3.1"], confirm={"确认开工": "关", "合并进基线": "关"})
        b_rst.brief("3.1", 1, branch="loopwork/org+app-1-3.1-r1")
        b_rst.receipt("3.1", 1, status="待确认", stop=True)
        b_rst.add("ask", "ask:回执提问:3.1#1", by="调度", stage="3.1", attempt=1, topic="回执提问", options=["重做"])
        b_rst.add("confirm", "confirm:ask:回执提问:3.1#1", by="用户", stage="3.1", attempt=1, choice="重做", reset=True, refs=["ask:回执提问:3.1#1"])
        b_rst.brief("3.1", 2, branch="loopwork/org+app-1-3.1-r2")
        self.assertFalse(is_carry_over_rework_attempt(b_rst.fold(), "3.1", 2))

        # 5) redo cutoff -> False
        b_redo = _LedgerBuilder()
        b_redo.plan(1, ["3.1"])
        b_redo.brief("3.1", 1, branch="loopwork/org+app-1-3.1-r1")
        b_redo.stop("3.1", 1)
        b_redo.plan(2, ["3.1"], redo=["3.1"])
        b_redo.brief("3.1", 2, branch="loopwork/org+app-1-3.1-r2")
        self.assertFalse(is_carry_over_rework_attempt(b_redo.fold(), "3.1", 2))

        # 6) stop_unverified (host_verified=False) -> False
        b_unv = _LedgerBuilder()
        b_unv.plan(1, ["3.1"])
        b_unv.brief("3.1", 1, branch="loopwork/org+app-1-3.1-r1")
        b_unv.stop("3.1", 1, host_verified=False)
        b_unv.brief("3.1", 2, branch="loopwork/org+app-1-3.1-r2")
        self.assertFalse(is_carry_over_rework_attempt(b_unv.fold(), "3.1", 2))

        # 7) Explicit branch mismatch (-r1 vs -r2) -> False
        b_br = _LedgerBuilder()
        b_br.plan(1, ["3.1"])
        b_br.brief("3.1", 1, branch="loopwork/org+app-1-3.1-r1")
        b_br.stop("3.1", 1)
        b_br.brief("3.1", 2, branch="loopwork/org+app-1-3.1-r2")
        self.assertFalse(is_carry_over_rework_attempt(b_br.fold(), "3.1", 2))


if __name__ == "__main__":
    unittest.main()
