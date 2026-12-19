"""Unit & parity tests for 5.2 I3 first-round rework relaxation, Stage 2 single-switch confirm,
legacy dual-switch/config compatibility, and `is_carry_over_rework_attempt` branch lineage."""

from __future__ import annotations

import hashlib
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
    _valid_merge_confirm_for_attempt,
    design_reconfirm_needed,
    effective_unit_confirm_nodes,
    evaluate_issue,
    fold_issue,
    has_legacy_te_split,
    is_carry_over_rework_attempt,
    is_unit_done,
    loop_next,
    ruling_policy_for_unit,
    unit_confirm_nodes,
)
from xxn_lite_loop.engine.policies import _attempt_done_order  # noqa: E402
from xxn_lite_loop.messages import validate_plan_input  # noqa: E402
from xxn_lite_loop.pr_hydration import (  # noqa: E402
    _is_approved_merge_confirm_for_attempt,
    _is_order_critical_comment_for_attempt,
)
from xxn_lite_loop.schema import parse_comment_record, pr_token, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge, now_iso  # noqa: E402


def _build_write_result(
    forge: FakeForge,
    issue_ref: str,
    *,
    pre_cids: set[int],
    rc: int,
    stdout: str,
    stderr: str = "",
) -> dict[str, Any]:
    written_records: list[dict[str, Any]] = []
    for comment in forge.get_issue(issue_ref).get("comments", []):
        cid = comment.get("id")
        if cid in pre_cids:
            continue
        parsed = parse_comment_record(comment)
        if isinstance(parsed, dict) and parsed.get("kind") == "ledger":
            continue
        written_records.append(
            {
                "issue": issue_ref,
                "comment_id": cid,
                "author": comment.get("author"),
                "record": parsed if isinstance(parsed, dict) else None,
            }
        )
    return {
        "rc": rc,
        "stdout": stdout,
        "stderr": stderr,
        "written_records": written_records,
        "body_changed": False,
    }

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

    def eval_and_check_next(
        self,
        step: str = "next",
        *,
        home: Path | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        cfg = {"owner": OWNER, "repos": [REPO]}
        folded = self.fold()
        actions, waiting = evaluate_issue(folded, cfg)
        next_out = loop_next([self.issue], cfg, issue_filter=self.ref)
        assert next_out["actions"] == actions, (next_out["actions"], actions)
        store_data = {
            "next_comment_id": self._cid + 1,
            "repos": {self.issue["repo"]: {"issues": {str(self.issue["number"]): self.issue}}},
            "sessions": {},
        }
        wl_entries = [
            {
                "issue": self.ref,
                "comment_id": c["id"],
                "digest": hashlib.sha256(str(c["body"]).encode("utf-8")).hexdigest(),
                "at": now_iso(),
            }
            for c in self.issue.get("comments", [])
        ]
        if home is not None:
            checker.check_after_next(
                store_data, home, OWNER, self.ref, next_out, step, config=cfg, write_log_entries=wl_entries
            )
        else:
            with tempfile.TemporaryDirectory() as td:
                checker.check_after_next(
                    store_data, Path(td), OWNER, self.ref, next_out, step, config=cfg, write_log_entries=wl_entries
                )
        return actions, waiting


def _run_cli_with_store(
    argv: list[str],
    *,
    cwd: Path,
    home: Path,
    store_path: Path,
    cfg_path: Path,
) -> tuple[int, str, str]:
    return _run_cli(
        ["--store", str(store_path), "--config", str(cfg_path), *argv],
        cwd=cwd,
        home=home,
    )


def _init_fake_forge_env(td: str, issue: dict[str, Any]) -> tuple[Path, Path, Path, Path, Path, dict[str, Any]]:
    root = Path(td)
    home = root / "home"
    sched_dir = home / "roles" / "调度"
    partner_dir = home / "roles" / "搭档"
    sched_dir.mkdir(parents=True, exist_ok=True)
    partner_dir.mkdir(parents=True, exist_ok=True)
    store_path = root / "store.json"
    cfg_path = root / "config.json"
    cfg: dict[str, Any] = {
        "owner": OWNER,
        "repos": [REPO],
        "platform": "github",
        "loop_home": str(home),
    }
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    ref = str(issue["ref"])
    store_path.write_text(
        json.dumps(
            {
                "next_comment_id": max((int(c["id"]) for c in issue.get("comments", [])), default=0) + 1,
                "repos": {issue["repo"]: {"issues": {str(issue["number"]): issue}}},
                "sessions": {},
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    # Seed write-log so issue is not treated as cold-machine takeover pending.
    wl_path = home / "write-log.jsonl"
    wl_lines: list[str] = []
    for c in issue.get("comments", []):
        wl_lines.append(
            json.dumps(
                {
                    "issue": ref,
                    "comment_id": c["id"],
                    "digest": hashlib.sha256(str(c["body"]).encode("utf-8")).hexdigest(),
                    "at": now_iso(),
                },
                ensure_ascii=False,
            )
        )
    wl_path.write_text("\n".join(wl_lines) + ("\n" if wl_lines else ""), encoding="utf-8")
    return home, sched_dir, partner_dir, store_path, cfg_path, cfg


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
    def test_explorer_repeated_ruling_matches_checker(self):
        from gate.exhaustive.explore import Position

        for case, unit, expected in (
            ("none", "3.1", False), ("late", "3.1", False), ("unchanged", "3.1", True),
            ("merge-key", "3.1", True), ("pending", "3.1", True), ("activated-redo", "3.1", False),
            ("restored", "3.1", True), ("same-redo", "3.1", False), ("other-redo", "3.1", True),
            ("fix-redo", "3.修-B1", False), ("fix-unchanged", "3.修-B1", True),
            ("design_hash", "2", False), ("te_hash", "2", False),
        ):
            with self.subTest(case=case):
                b = _LedgerBuilder()
                stages = ["2", "3.1", "4"]
                b.plan(1, stages, redo=["3.1"] if case == "same-redo" else [])
                hashes = {"design_hash": "d", "te_hash": "t"}
                if unit == "2":
                    hashes[case] = ""
                    b.design(1, **hashes)
                if case != "none":
                    b.brief(unit, session="修复" if unit.startswith("3.修-") else "阶段")
                    trigger = b.receipt(unit, status="卡住", reason="争议")["key"]
                    if case == "merge-key":
                        trigger = b.add("merge", "merge:3.1#1:失败", by="调度", reason="冲突")["key"]
                    ruling = "裁决:" + trigger
                    brief = b.brief(ruling, session="裁决", refs=[trigger])
                    b.add("ruling", f"ruling:{ruling}#1", by="裁决", stage=ruling, attempt=1,
                          refs=[brief["key"]], outcome="返工", instructions="修复阻塞", late=case == "late")
                    b.stop(ruling, 1)
                if case in ("activated-redo", "restored", "pending"):
                    ask = "ask:改计划:3.1#1"
                    b.add("ask", ask, stage=unit, attempt=1, topic="改计划")
                    b.plan(2, stages, refs=[ask], redo=[] if case == "restored" else ["3.1"])
                    b.plan(3, stages, review_limit=5 if case == "restored" else None)
                    if case != "pending":
                        b.add("confirm", "confirm:" + ask, by="用户", refs=[ask], choice="改计划")
                elif case in ("same-redo", "fix-redo", "other-redo"):
                    b.plan(2, stages, redo=["3.1" if case == "same-redo" else "4"])
                elif unit == "2":
                    b.design(2, **hashes)
                pos = Position.__new__(Position)
                pos.ref, pos.issue = b.ref, b.issue
                reference = checker._repeated_ruling(b.checker_state(), unit, 2, None)
                self.assertEqual(reference, expected)
                self.assertEqual(pos.repeated_ruling(unit, 2), reference)

    def test_second_ruling_requires_material_change(self):
        from gate.exhaustive.explore import Position, read_records

        for case in ("unchanged", "repeat", "unconfirmed", "rejected", "pending", "new-plan", "new-te", "redo", "late"):
            with self.subTest(case=case):
                b = _LedgerBuilder()
                b.plan(1, ["3.1"])
                b.run_on()
                b.design(1, design_hash="d1", te_hash="t1")
                b.add("confirm", "confirm:需求设计:design:v1", by="用户", decision="同意")
                b.brief("3.1", 1)
                b.receipt("3.1", 1, status="卡住", reason="争议")
                first = "裁决:receipt:3.1#1"
                b.brief(first, session="裁决", refs=["receipt:3.1#1"])
                b.add("ruling", f"ruling:{first}#1", by="裁决", stage=first, attempt=1,
                      refs=[f"brief:{first}#1"], outcome="返工", instructions="修复阻塞")
                b.stop(first, 1)
                if case in ("repeat", "new-plan", "pending", "redo"):
                    b.plan(2, ["3.1"], review_limit=3 if case in ("new-plan", "pending") else None,
                           refs=["ask:未确认"] if case == "pending" else [], redo=["3.1"] if case == "redo" else [])
                if case == "late":
                    b.brief("2", 1)
                    b.add("patrol", "patrol:1", by="巡检", stage="2", attempt=1, target="brief:2#1",
                          finding="上下文过长", evidence="95%")
                    b.design(2, design_hash="late", te_hash="late", by="阶段", stage="2", attempt=1,
                             refs=["brief:2#1"])
                    b.add("receipt", "receipt:2#1", by="阶段", stage="2", attempt=1, late=True,
                          refs=["brief:2#1"], status="完成", checks=[{"id": "C1", "ok": True, "evidence": "实测"}])
                    b.add("confirm", "confirm:需求设计:design:v2", by="用户", decision="同意")
                if case in ("repeat", "unconfirmed", "rejected", "new-te"):
                    b.design(2, design_hash="d1", te_hash="t1" if case == "repeat" else "t2")
                    if case != "unconfirmed":
                        b.add("confirm", "confirm:需求设计:design:v2", by="用户",
                              decision="打回" if case == "rejected" else "同意")
                b.brief("3.1", 2)
                b.receipt("3.1", 2, status="卡住", reason="争议")
                unit = "裁决:receipt:3.1#2"
                b.brief(unit, session="裁决", refs=["receipt:3.1#2"])
                folded = b.fold()
                policy = ruling_policy_for_unit(folded, unit)
                expected = {"放行", "改计划", "超出授权"}
                if case in ("new-plan", "new-te", "redo"):
                    expected.add("返工")
                self.assertEqual(policy["allowed_outcomes"], expected)
                self.assertEqual(policy["ask_options"], RULING_UNIT_OPTIONS)
                pos = Position.__new__(Position)
                pos.ref, pos.issue = b.ref, b.issue
                pos.records = {r["key"]: (cid, r) for cid, r in read_records(b.issue)}
                pos.ruling = lambda key, outcome: outcome
                self.assertEqual(set(pos.rulings(f"brief:{unit}#1")), expected)
                if case == "late":
                    self.assertTrue(folded.unit_attempts["2"][1].late_delivery, folded.corrupted)
                if case == "unchanged":
                    with tempfile.TemporaryDirectory() as td:
                        home, _, _, store, cfg, _ = _init_fake_forge_env(td, b.issue)
                        wd = home / "work/org+app-1/裁决+receipt+3.1#2#1/org+app"
                        wd.mkdir(parents=True)
                        file = wd / "ruling.md"
                        file.write_text("---\noutcome: 返工\ninstructions: 再修\n---\n裁决说明\n", encoding="utf-8")
                        before = store.read_bytes()
                        rc, out, err = _run_cli_with_store(
                            ["ruling", "--brief", f"{b.ref}:brief:{unit}#1", "--file", str(file)],
                            cwd=wd, home=home, store_path=store, cfg_path=cfg)
                        self.assertEqual(rc, 1, (out, err))
                        self.assertIn("裁决越权", err)
                        self.assertEqual(store.read_bytes(), before)
                    b.add("ruling", f"ruling:{unit}#1", by="裁决", stage=unit, attempt=1,
                          refs=[f"brief:{unit}#1"], outcome="返工", instructions="越权")
                    b.plan(2, ["3.1"], review_limit=3)
                    self.assertTrue(any("裁决越权" in c.error for c in b.fold().corrupted))
                    self.assertEqual(ruling_policy_for_unit(folded, "裁决:merge:3.1#2:失败")["allowed_outcomes"],
                                     {"改计划", "超出授权"})
        for trigger in ("裁决:receipt:2#2", "裁决:merge:3.1#2:失败"):
            self.assertIn("返工", ruling_policy_for_unit(_LedgerBuilder().fold(), trigger)["allowed_outcomes"])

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


class TestB1B2F1F2DualCheckReplayAndInvalidation(unittest.TestCase):
    def _stage2_builder(self, initial_switch: str) -> _LedgerBuilder:
        b = _LedgerBuilder()
        b.plan(1, ["2", "3.1"], confirm={"需求设计": initial_switch, "确认开工": "关", "合并进基线": "关"})
        b.run_on()
        b.brief("2", 1)
        b.design(1, design_hash="d1", te_hash="t1", by="阶段", stage="2", attempt=1, refs=["brief:2#1"])
        b.receipt("2", 1, status="完成", stop=True)
        return b

    def test_b1_four_switch_matrix_parity_with_checker_and_write_time_auth(self) -> None:
        matrix = (
            ("开", "开", "after", "用户", True),
            ("开", "开", "after", "偏好", False),
            ("关", "关", "after", "偏好", True),
            ("关", "关", "after", "用户", False),
            ("关", "开", "after", "用户", True),
            ("关", "开", "after", "模拟用户", True),
            ("关", "开", "after", "偏好", False),
            ("关", "开", "before", "偏好", True),
            ("开", "关", "after", "偏好", True),
            ("开", "关", "before", "用户", True),
            ("开", "关", "after", "用户", False),
        )
        for sw1, sw2, timing, actor, expect_done in matrix:
            with self.subTest(sw1=sw1, sw2=sw2, timing=timing, actor=actor):
                b = self._stage2_builder(sw1)
                if timing == "after":
                    b.plan(2, ["2", "3.1"], confirm={"需求设计": sw2, "确认开工": "关", "合并进基线": "关"})
                if actor == "偏好":
                    b.add(
                        "confirm",
                        "confirm:自动:需求设计:2#1",
                        by="偏好",
                        stage="2",
                        attempt=1,
                        decision="同意",
                        refs=["receipt:2#1"],
                    )
                else:
                    b.add("ask", "ask:需求设计:2#1", by="调度", stage="2", attempt=1, topic="需求设计", options=[], refs=["receipt:2#1"])
                    b.add(
                        "confirm",
                        "confirm:ask:需求设计:2#1",
                        by=actor,
                        stage="2",
                        attempt=1,
                        decision="同意",
                        refs=["ask:需求设计:2#1"],
                    )
                if timing == "before":
                    b.plan(2, ["2", "3.1"], confirm={"需求设计": sw2, "确认开工": "关", "合并进基线": "关"})
                b.add("confirm", "confirm:自动:确认开工:ask:入口:3.1:p0:r1", by="偏好", stage="3.1", attempt=1, decision="同意")

                folded = b.fold()
                c_state = b.checker_state()
                self.assertEqual(is_unit_done(folded, "2"), expect_done)
                self.assertEqual(checker._unit_done(c_state, "2")[0], expect_done)
                acts, _ = b.eval_and_check_next(f"b1:{sw1}->{sw2}:{timing}:{actor}")
                if expect_done:
                    self.assertEqual([(a["type"], a.get("unit"), a.get("attempt")) for a in acts], [("开会话", "3.1", 1)])
                    self.assertEqual((folded.confirmed_design_hash, folded.confirmed_te_hash), ("d1", "t1"))
                    self.assertEqual(checker._design_state(c_state)[1], {"需求设计": "d1", "测试期望": "t1"})
                elif sw2 == "关" and timing == "after":
                    self.assertEqual(
                        [(a["type"], a.get("confirm_key")) for a in acts],
                        [("记确认（自动通过）", "confirm:自动:需求设计:2#1")],
                    )
                elif sw2 == "开" and timing == "after" and actor == "偏好":
                    self.assertEqual(
                        [(a["type"], a.get("local_ask_key")) for a in acts],
                        [("记待您确认并敲搭档", "ask:需求设计:2#1")],
                    )
                    self.assertIsNone(folded.confirmed_design_hash)
                    self.assertEqual(checker._design_state(c_state)[1], {})

        # Open -> Off before confirm on Stage 2 emits auto-confirm (not ask), passes check_after_next & check_after_write.
        b_on_off = self._stage2_builder("开")
        b_on_off.plan(2, ["2", "3.1"], confirm={"需求设计": "关", "确认开工": "关", "合并进基线": "关"})
        acts_on_off, _ = b_on_off.eval_and_check_next("b1:open->off:before-confirm")
        self.assertEqual(
            [(a["type"], a.get("confirm_key")) for a in acts_on_off],
            [("记确认（自动通过）", "confirm:自动:需求设计:2#1")],
        )
        with tempfile.TemporaryDirectory() as td:
            home, sched_dir, _, store_path, cfg_path, cfg = _init_fake_forge_env(td, b_on_off.issue)
            pre_cids = {c["id"] for c in FakeForge(store_path).get_issue(b_on_off.ref).get("comments", [])}
            act_key = acts_on_off[0]["key"]
            argv = ["record", "confirm", "--action", act_key, "--json"]
            rc, out, err = _run_cli_with_store(argv, cwd=sched_dir, home=home, store_path=store_path, cfg_path=cfg_path)
            self.assertEqual(rc, 0, err)
            res = json.loads(out)
            self.assertEqual(res["status"], "新记")
            forge = FakeForge(store_path)
            write_res = _build_write_result(forge, b_on_off.ref, pre_cids=pre_cids, rc=rc, stdout=out, stderr=err)
            checker.check_after_write(forge, home, OWNER, ["loop", *argv], str(sched_dir), write_res, "b1:open->off:write", config=cfg)
            iss_after = forge.get_issue(b_on_off.ref)
            nxt_after = loop_next([iss_after], cfg, issue_filter=b_on_off.ref)
            checker.check_after_next(forge, home, OWNER, b_on_off.ref, nxt_after, "b1:open->off:after-write", config=cfg)
            self.assertTrue(is_unit_done(fold_issue(iss_after, OWNER), "2"))
            self.assertTrue(checker._unit_done(checker._Issue(b_on_off.ref, iss_after, OWNER), "2")[0])

        # Open -> Off on Stage 3.1 (合并进基线) also emits auto-confirm (matching active plan) & passes checker.
        sha = "a" * 40
        pr_id = f"{REPO}#11"
        ptok = pr_token(pr_id)
        h8 = sha[:8]
        b_m = _LedgerBuilder()
        b_m.plan(1, ["3.1"], confirm={"确认开工": "关", "合并进基线": "开"})
        b_m.run_on()
        b_m.design(1, design_hash="d1", te_hash="t1")
        b_m.add("confirm", "confirm:自动:确认开工:ask:入口:3.1:p0:r1", by="偏好", stage="3.1", attempt=1, decision="同意")
        b_m.brief("3.1", 1, branch="loopwork/org+app-1-3.1-r1")
        b_m.issue["prs"]["3.1#1"] = {"pr": pr_id, "head": sha, "state": "open", "merged": False, "base_branch": "loop/org+app-1-main"}
        b_m.add(
            "receipt", "receipt:3.1#1", by="阶段", stage="3.1", attempt=1, refs=["brief:3.1#1"],
            status="完成", checks=[{"id": "C1", "ok": True, "evidence": "ok"}],
            delivery_pr={"pr": pr_id, "head": sha},
        )
        b_m.stop("3.1", 1)
        b_m.plan(2, ["3.1"], confirm={"确认开工": "关", "合并进基线": "关"})
        acts_m, _ = b_m.eval_and_check_next("b1:merge:open->off")
        self.assertEqual(
            [(a["type"], a.get("confirm_key")) for a in acts_m],
            [("记确认（自动通过）", f"confirm:自动:合并进基线:3.1#1:{ptok}:{h8}")],
        )

    def test_b2_formal_rejection_priority_dual_check_and_reopen(self) -> None:
        for case_name, reject_fields in (
            ("decision_reject_user", {"by": "用户", "decision": "拒绝"}),
            ("decision_reject_sim", {"by": "模拟用户", "decision": "拒绝"}),
            ("choice_negative", {"by": "用户", "choice": "不通过"}),
        ):
            with self.subTest(case=case_name):
                b = self._stage2_builder("开")
                b.add("confirm", "confirm:需求设计:2#1", by="用户", stage="2", attempt=1, decision="同意")
                opts = ["通过", "不通过"] if "choice" in reject_fields else []
                b.add("ask", "ask:需求设计:2#1", by="调度", stage="2", attempt=1, topic="需求设计", options=opts, refs=["receipt:2#1"])
                b.add("confirm", "confirm:ask:需求设计:2#1", stage="2", attempt=1, refs=["ask:需求设计:2#1"], **reject_fields)
                b.add("confirm", "confirm:自动:确认开工:ask:入口:3.1:p0:r1", by="偏好", stage="3.1", attempt=1, decision="同意")

                self.assertFalse(is_unit_done(b.fold(), "2"))
                self.assertFalse(checker._unit_done(b.checker_state(), "2")[0])
                acts, _ = b.eval_and_check_next(f"b2:{case_name}")
                self.assertEqual([(a["type"], a.get("unit"), a.get("attempt")) for a in acts], [("开会话", "2", 2)])

                # Switching to 关 and writing auto-confirm after formal rejection still keeps 2#1 rejected!
                b.plan(2, ["2", "3.1"], confirm={"需求设计": "关", "确认开工": "关", "合并进基线": "关"})
                b.add("confirm", "confirm:自动:需求设计:2#1", by="偏好", stage="2", attempt=1, decision="同意", refs=["receipt:2#1"])
                self.assertFalse(is_unit_done(b.fold(), "2"))
                self.assertFalse(checker._unit_done(b.checker_state(), "2")[0])
                acts_after_pref, _ = b.eval_and_check_next(f"b2:{case_name}:after-pref")
                self.assertEqual([(a["type"], a.get("unit"), a.get("attempt")) for a in acts_after_pref], [("开会话", "2", 2)])

        # Foreign-attempt confirm does not clear 2#1 rejection, whereas legitimate 2#1 reanswer overrides it.
        b_re = self._stage2_builder("开")
        b_re.add("confirm", "confirm:需求设计:2#1", by="用户", stage="2", attempt=1, decision="同意")
        b_re.add("ask", "ask:需求设计:2#1", by="调度", stage="2", attempt=1, topic="需求设计", options=[], refs=["receipt:2#1"])
        b_re.add("confirm", "confirm:ask:需求设计:2#1", by="用户", stage="2", attempt=1, decision="拒绝", refs=["ask:需求设计:2#1"])
        b_re.add("confirm", "confirm:foreign-attempt", by="用户", stage="2", attempt=2, decision="同意", refs=["ask:需求设计:2#1"])
        b_re.add("confirm", "confirm:自动:确认开工:ask:入口:3.1:p0:r1", by="偏好", stage="3.1", attempt=1, decision="同意")
        self.assertFalse(is_unit_done(b_re.fold(), "2"))
        self.assertFalse(checker._unit_done(b_re.checker_state(), "2")[0])
        acts_for, _ = b_re.eval_and_check_next("b2:foreign-attempt")
        self.assertEqual([(a["type"], a.get("unit"), a.get("attempt")) for a in acts_for], [("开会话", "2", 2)])

        b_re.add("confirm", "confirm:reanswer:agree", by="用户", stage="2", attempt=1, decision="同意", refs=["ask:需求设计:2#1"])
        self.assertTrue(is_unit_done(b_re.fold(), "2"))
        self.assertTrue(checker._unit_done(b_re.checker_state(), "2")[0])
        acts_ok, _ = b_re.eval_and_check_next("b2:reanswer-agree")
        self.assertEqual([(a["type"], a.get("unit"), a.get("attempt")) for a in acts_ok], [("开会话", "3.1", 1)])

    def test_f1_stale_auto_confirm_recovery_non_merge_and_merge_replay_invalidation_and_done_order(self) -> None:
        # 1) Non-merge Stage 2 stale premature auto-confirm -> deterministic recovery key b<ev_cid>
        b2 = _LedgerBuilder()
        b2.plan(1, ["2", "3.1"], confirm={"需求设计": "关", "确认开工": "关", "合并进基线": "关"})
        b2.run_on()
        b2.brief("2", 1)
        b2.design(1, design_hash="d1", te_hash="t1", by="阶段", stage="2", attempt=1, refs=["brief:2#1"])
        b2.add(
            "receipt", "receipt:2#1", by="阶段", stage="2", attempt=1,
            refs=["brief:2#1", "design:v1"], status="待确认",
            checks=[{"id": "C1", "ok": True, "evidence": "ok"}],
            question="选择方案？", options=["甲", "乙"], after_confirm="完成",
        )
        b2.stop("2", 1)
        # Premature stale confirm occupies fixed key BEFORE confirm:ask:回执提问:2#1
        b2.add("confirm", "confirm:自动:需求设计:2#1", by="偏好", stage="2", attempt=1, decision="同意", refs=["receipt:2#1"])
        stale_cid = b2._cid
        b2.add("ask", "ask:回执提问:2#1", by="调度", stage="2", attempt=1, topic="回执提问", options=["甲", "乙"], refs=["receipt:2#1"])
        b2.add("confirm", "confirm:ask:回执提问:2#1", by="用户", stage="2", attempt=1, choice="甲", refs=["ask:回执提问:2#1"])
        ev_cid = b2._cid
        b2.add("confirm", "confirm:自动:确认开工:ask:入口:3.1:p0:r1", by="偏好", stage="3.1", attempt=1, decision="同意")

        expected_recovery_key = f"confirm:自动:需求设计:2#1:b{ev_cid}"
        self.assertFalse(is_unit_done(b2.fold(), "2"))
        self.assertFalse(checker._unit_done(b2.checker_state(), "2")[0])
        acts_rec, _ = b2.eval_and_check_next("f1:stage2:before-recovery")
        self.assertEqual([(a["type"], a.get("confirm_key")) for a in acts_rec], [("记确认（自动通过）", expected_recovery_key)])

        # Write recovery key via CLI -> check_after_write, fold.auto_confirms, done order, check_after_next, same-key replay!
        with tempfile.TemporaryDirectory() as td:
            home, sched_dir, _, store_path, cfg_path, cfg = _init_fake_forge_env(td, b2.issue)
            pre_cids = {c["id"] for c in FakeForge(store_path).get_issue(b2.ref).get("comments", [])}
            act_key = acts_rec[0]["key"]
            argv = ["record", "confirm", "--action", act_key, "--json"]
            rc1, out1, err1 = _run_cli_with_store(argv, cwd=sched_dir, home=home, store_path=store_path, cfg_path=cfg_path)
            self.assertEqual(rc1, 0, err1)
            res1 = json.loads(out1)
            self.assertEqual(res1["status"], "新记")
            forge = FakeForge(store_path)
            write_res1 = _build_write_result(forge, b2.ref, pre_cids=pre_cids, rc=rc1, stdout=out1, stderr=err1)
            checker.check_after_write(forge, home, OWNER, ["loop", *argv], str(sched_dir), write_res1, "f1:stage2:write", config=cfg)

            iss_after = forge.get_issue(b2.ref)
            folded_after = fold_issue(iss_after, OWNER)
            att2 = folded_after.unit_attempts["2"][1]
            self.assertEqual(att2.auto_confirms["需求设计"]["key"], expected_recovery_key)
            rec_cid = folded_after.comment_id_by_key[expected_recovery_key]
            self.assertGreater(rec_cid, ev_cid)
            self.assertGreater(ev_cid, stale_cid)
            self.assertEqual(_attempt_done_order(folded_after, "2", att2), (rec_cid, 0))
            self.assertTrue(is_unit_done(folded_after, "2"))
            self.assertTrue(checker._unit_done(checker._Issue(b2.ref, iss_after, OWNER), "2")[0])

            nxt_after = loop_next([iss_after], cfg, issue_filter=b2.ref)
            self.assertEqual([(a["type"], a.get("unit"), a.get("attempt")) for a in nxt_after["actions"]], [("开会话", "3.1", 1)])
            checker.check_after_next(forge, home, OWNER, b2.ref, nxt_after, "f1:stage2:after-recovery", config=cfg)

            # Same-key replay -> 已存在, zero new comments
            comments_before_replay = len(iss_after["comments"])
            rc2, out2, err2 = _run_cli_with_store(argv, cwd=sched_dir, home=home, store_path=store_path, cfg_path=cfg_path)
            self.assertEqual(rc2, 0, err2)
            self.assertEqual(json.loads(out2)["status"], "已存在")
            self.assertEqual(len(FakeForge(store_path).get_issue(b2.ref)["comments"]), comments_before_replay)

        # Pre-write invalidation: plan switches 需求设计=开 BEFORE recovery action executes -> 已失效, zero writes!
        b2_inv = _LedgerBuilder()
        b2_inv.issue["comments"] = list(b2.issue["comments"])
        b2_inv._cid = b2._cid
        b2_inv.plan(2, ["2", "3.1"], confirm={"需求设计": "开", "确认开工": "关", "合并进基线": "关"})
        with tempfile.TemporaryDirectory() as td:
            home, sched_dir, _, store_path, cfg_path, cfg = _init_fake_forge_env(td, b2_inv.issue)
            comments_before = len(b2_inv.issue["comments"])
            argv = ["record", "confirm", "--action", acts_rec[0]["key"], "--json"]
            rc_inv, out_inv, err_inv = _run_cli_with_store(argv, cwd=sched_dir, home=home, store_path=store_path, cfg_path=cfg_path)
            self.assertEqual(rc_inv, 0, err_inv)
            self.assertEqual(json.loads(out_inv)["status"], "已失效")
            self.assertEqual(len(FakeForge(store_path).get_issue(b2_inv.ref)["comments"]), comments_before)
            acts_inv, _ = b2_inv.eval_and_check_next("f1:stage2:pre-write-invalidated")
            self.assertEqual([(a["type"], a.get("local_ask_key")) for a in acts_inv], [("记待您确认并敲搭档", "ask:需求设计:2#1")])

        # 2) Merge unit (合并进基线) stale premature auto-confirm -> recovery key satisfies _check_i3 regex!
        sha = "b" * 40
        pr_id = f"{REPO}#22"
        ptok = pr_token(pr_id)
        h8 = sha[:8]
        bm = _LedgerBuilder()
        bm.plan(1, ["3.1"], confirm={"确认开工": "关", "合并进基线": "关"})
        bm.run_on()
        bm.design(1, design_hash="d1", te_hash="t1")
        bm.add("confirm", "confirm:自动:确认开工:ask:入口:3.1:p0:r1", by="偏好", stage="3.1", attempt=1, decision="同意")
        bm.brief("3.1", 1, branch="loopwork/org+app-1-3.1-r1")
        bm.issue["prs"]["3.1#1"] = {"pr": pr_id, "head": sha, "state": "open", "merged": False, "base_branch": "loop/org+app-1-main"}
        bm.add(
            "receipt", "receipt:3.1#1", by="阶段", stage="3.1", attempt=1, refs=["brief:3.1#1"],
            status="待确认", checks=[{"id": "C1", "ok": True, "evidence": "ok"}],
            question="继续合入？", options=["是", "否"], after_confirm="完成",
            delivery_pr={"pr": pr_id, "head": sha},
        )
        bm.stop("3.1", 1)
        bm.add(
            "confirm", f"confirm:自动:合并进基线:3.1#1:{ptok}:{h8}", by="偏好",
            stage="3.1", attempt=1, decision="同意", pr=pr_id, head=sha, refs=["receipt:3.1#1"],
        )
        bm.add("ask", "ask:回执提问:3.1#1", by="调度", stage="3.1", attempt=1, topic="回执提问", options=["是", "否"], refs=["receipt:3.1#1"])
        bm.add("confirm", "confirm:ask:回执提问:3.1#1", by="用户", stage="3.1", attempt=1, choice="是", refs=["ask:回执提问:3.1#1"])
        m_ev_cid = bm._cid
        expected_merge_recovery_key = f"confirm:自动:合并进基线:b{m_ev_cid}:3.1#1:{ptok}:{h8}"

        self.assertIsNone(_valid_merge_confirm_for_attempt(bm.fold(), "3.1", bm.fold().unit_attempts["3.1"][1], bm.fold().plan))
        acts_m_rec, _ = bm.eval_and_check_next("f1:merge:before-recovery")
        self.assertEqual([(a["type"], a.get("confirm_key")) for a in acts_m_rec], [("记确认（自动通过）", expected_merge_recovery_key)])

        with tempfile.TemporaryDirectory() as td:
            home, sched_dir, _, store_path, cfg_path, cfg = _init_fake_forge_env(td, bm.issue)
            pre_cids = {c["id"] for c in FakeForge(store_path).get_issue(bm.ref).get("comments", [])}
            act_key = acts_m_rec[0]["key"]
            argv = ["record", "confirm", "--action", act_key, "--json"]
            rc1, out1, err1 = _run_cli_with_store(argv, cwd=sched_dir, home=home, store_path=store_path, cfg_path=cfg_path)
            self.assertEqual(rc1, 0, err1)
            res1 = json.loads(out1)
            self.assertEqual(res1["status"], "新记")
            forge = FakeForge(store_path)
            # Validates BOTH I5 and _check_i3 merge confirm regex!
            write_res_m = _build_write_result(forge, bm.ref, pre_cids=pre_cids, rc=rc1, stdout=out1, stderr=err1)
            checker.check_after_write(forge, home, OWNER, ["loop", *argv], str(sched_dir), write_res_m, "f1:merge:write", config=cfg)

            iss_m = forge.get_issue(bm.ref)
            folded_m = fold_issue(iss_m, OWNER)
            att_m = folded_m.unit_attempts["3.1"][1]
            self.assertEqual(att_m.merge_auto_confirms[(ptok, h8)]["key"], expected_merge_recovery_key)
            valid_mc = _valid_merge_confirm_for_attempt(folded_m, "3.1", att_m, folded_m.plan)
            self.assertIsNotNone(valid_mc)
            assert valid_mc is not None
            self.assertEqual(valid_mc["key"], expected_merge_recovery_key)
            self.assertTrue(_is_order_critical_comment_for_attempt(valid_mc, "3.1", 1, "3.1#1"))
            self.assertTrue(_is_approved_merge_confirm_for_attempt(valid_mc, "3.1#1", pr_id, sha))

            nxt_m = loop_next([iss_m], cfg, issue_filter=bm.ref)
            self.assertEqual([(a["type"], a.get("unit"), a.get("attempt")) for a in nxt_m["actions"]], [("合进基线", "3.1", 1)])
            checker.check_after_next(forge, home, OWNER, bm.ref, nxt_m, "f1:merge:after-recovery", config=cfg)

            # Same-key replay -> 已存在
            rc2, out2, err2 = _run_cli_with_store(argv, cwd=sched_dir, home=home, store_path=store_path, cfg_path=cfg_path)
            self.assertEqual(rc2, 0, err2)
            self.assertEqual(json.loads(out2)["status"], "已存在")

        # Pre-write invalidation for merge recovery action when plan switches 合并进基线=开
        bm_inv = _LedgerBuilder()
        bm_inv.issue["comments"] = list(bm.issue["comments"])
        bm_inv.issue["prs"] = dict(bm.issue["prs"])
        bm_inv._cid = bm._cid
        bm_inv.plan(2, ["3.1"], confirm={"确认开工": "关", "合并进基线": "开"})
        with tempfile.TemporaryDirectory() as td:
            home, sched_dir, _, store_path, cfg_path, cfg = _init_fake_forge_env(td, bm_inv.issue)
            argv = ["record", "confirm", "--action", acts_m_rec[0]["key"], "--json"]
            rc_inv, out_inv, err_inv = _run_cli_with_store(argv, cwd=sched_dir, home=home, store_path=store_path, cfg_path=cfg_path)
            self.assertEqual(rc_inv, 0, err_inv)
            self.assertEqual(json.loads(out_inv)["status"], "已失效")
            acts_m_inv, _ = bm_inv.eval_and_check_next("f1:merge:pre-write-invalidated")
            self.assertEqual(
                [(a["type"], a.get("local_ask_key")) for a in acts_m_inv],
                [("记待您确认并敲搭档", f"ask:合并进基线:3.1#1:{ptok}:{h8}")],
            )

        # 3) Done order uses actual passing user confirm even if an invalid forged auto-confirm was written later
        b_ord = _LedgerBuilder()
        b_ord.plan(1, ["2", "3.1"], confirm={"需求设计": "关", "确认开工": "关"})
        b_ord.run_on()
        b_ord.brief("2", 1)
        b_ord.design(1, design_hash="d1", te_hash="t1", by="阶段", stage="2", attempt=1, refs=["brief:2#1"])
        b_ord.receipt("2", 1, status="完成", stop=True)
        b_ord.plan(2, ["2", "3.1"], confirm={"需求设计": "开", "确认开工": "关"})
        b_ord.add("ask", "ask:需求设计:2#1", by="调度", stage="2", attempt=1, topic="需求设计", options=[], refs=["receipt:2#1"])
        b_ord.add("confirm", "confirm:ask:需求设计:2#1", by="用户", stage="2", attempt=1, decision="同意", refs=["ask:需求设计:2#1"])
        user_ok_cid = b_ord._cid
        b_ord.add("confirm", "confirm:自动:需求设计:2#1", by="偏好", stage="2", attempt=1, decision="同意", refs=["receipt:2#1"])
        folded_ord = b_ord.fold()
        self.assertEqual(_attempt_done_order(folded_ord, "2", folded_ord.unit_attempts["2"][1]), (user_ok_cid, 0))
        self.assertTrue(is_unit_done(folded_ord, "2"))
        self.assertTrue(checker._unit_done(b_ord.checker_state(), "2")[0])

    def test_f2_pending_confirm_switch_on_to_off_dual_check_order_replay_and_invalidation(self) -> None:
        b = _LedgerBuilder()
        b.plan(1, ["2", "3.1"], confirm={"需求设计": "开", "确认开工": "关", "合并进基线": "关"})
        b.run_on()
        b.brief("2", 1)
        b.design(1, design_hash="d1", te_hash="t1", by="阶段", stage="2", attempt=1, refs=["brief:2#1"])
        b.add(
            "receipt", "receipt:2#1", by="阶段", stage="2", attempt=1,
            refs=["brief:2#1", "design:v1"], status="待确认",
            checks=[{"id": "C1", "ok": True, "evidence": "ok"}],
            question="选择方案？", options=["甲", "乙"], after_confirm="完成",
        )
        b.stop("2", 1)
        b.add("ask", "ask:需求设计:2#1", by="调度", stage="2", attempt=1, topic="需求设计", options=[], refs=["receipt:2#1"])
        b.add("ask", "ask:回执提问:2#1", by="调度", stage="2", attempt=1, topic="回执提问", options=["甲", "乙"], refs=["receipt:2#1"])
        b.plan(2, ["2", "3.1"], confirm={"需求设计": "关", "确认开工": "关", "合并进基线": "关"})
        b.add("confirm", "confirm:ask:回执提问:2#1", by="用户", stage="2", attempt=1, choice="甲", refs=["ask:回执提问:2#1"])
        b.add("confirm", "confirm:ask:需求设计:2#1", by="用户", stage="2", attempt=1, decision="同意", refs=["ask:需求设计:2#1"])
        invalid_user_cid = b._cid
        b.add("confirm", "confirm:自动:确认开工:ask:入口:3.1:p0:r1", by="偏好", stage="3.1", attempt=1, decision="同意")

        self.assertFalse(is_unit_done(b.fold(), "2"))
        self.assertFalse(checker._unit_done(b.checker_state(), "2")[0])
        acts_f2, _ = b.eval_and_check_next("f2:before-auto-confirm")
        self.assertEqual([(a["type"], a.get("confirm_key")) for a in acts_f2], [("记确认（自动通过）", "confirm:自动:需求设计:2#1")])

        with tempfile.TemporaryDirectory() as td:
            home, sched_dir, _, store_path, cfg_path, cfg = _init_fake_forge_env(td, b.issue)
            pre_cids = {c["id"] for c in FakeForge(store_path).get_issue(b.ref).get("comments", [])}
            act_key = acts_f2[0]["key"]
            argv = ["record", "confirm", "--action", act_key, "--json"]
            rc1, out1, err1 = _run_cli_with_store(argv, cwd=sched_dir, home=home, store_path=store_path, cfg_path=cfg_path)
            self.assertEqual(rc1, 0, err1)
            res1 = json.loads(out1)
            self.assertEqual(res1["status"], "新记")
            forge = FakeForge(store_path)
            write_res_f2 = _build_write_result(forge, b.ref, pre_cids=pre_cids, rc=rc1, stdout=out1, stderr=err1)
            checker.check_after_write(forge, home, OWNER, ["loop", *argv], str(sched_dir), write_res_f2, "f2:write", config=cfg)

            iss_after = forge.get_issue(b.ref)
            folded_after = fold_issue(iss_after, OWNER)
            att2 = folded_after.unit_attempts["2"][1]
            auto_cid = folded_after.comment_id_by_key["confirm:自动:需求设计:2#1"]
            self.assertGreater(auto_cid, invalid_user_cid)
            # Done order MUST use the actual passing auto-confirm, NOT the rejected user confirm!
            self.assertEqual(_attempt_done_order(folded_after, "2", att2), (auto_cid, 0))
            self.assertTrue(is_unit_done(folded_after, "2"))
            self.assertTrue(checker._unit_done(checker._Issue(b.ref, iss_after, OWNER), "2")[0])

            nxt_after = loop_next([iss_after], cfg, issue_filter=b.ref)
            self.assertEqual([(a["type"], a.get("unit"), a.get("attempt")) for a in nxt_after["actions"]], [("开会话", "3.1", 1)])
            checker.check_after_next(forge, home, OWNER, b.ref, nxt_after, "f2:after-auto-confirm", config=cfg)

            # Same-key replay -> 已存在
            rc2, out2, err2 = _run_cli_with_store(argv, cwd=sched_dir, home=home, store_path=store_path, cfg_path=cfg_path)
            self.assertEqual(rc2, 0, err2)
            self.assertEqual(json.loads(out2)["status"], "已存在")

        # Pre-write invalidation: switching back to 开 before writing auto-confirm -> 已失效,
        # and subsequent next MUST recover via deterministic ask:需求设计:2#1:p3:b<ev_cid> (NOT 裁决:认不出)!
        b_inv = _LedgerBuilder()
        b_inv.issue["comments"] = list(b.issue["comments"])
        b_inv._cid = b._cid
        ev_cid_f2 = b_inv.fold().comment_id_by_key["confirm:ask:回执提问:2#1"]
        b_inv.plan(3, ["2", "3.1"], confirm={"需求设计": "开", "确认开工": "关", "合并进基线": "关"})
        expected_reask_key = f"ask:需求设计:2#1:p3:b{ev_cid_f2}"
        with tempfile.TemporaryDirectory() as td:
            home, sched_dir, _, store_path, cfg_path, cfg = _init_fake_forge_env(td, b_inv.issue)
            argv = ["record", "confirm", "--action", acts_f2[0]["key"], "--json"]
            rc_inv, out_inv, err_inv = _run_cli_with_store(argv, cwd=sched_dir, home=home, store_path=store_path, cfg_path=cfg_path)
            self.assertEqual(rc_inv, 0, err_inv)
            self.assertEqual(json.loads(out_inv)["status"], "已失效")

            acts_recover_ask, _ = b_inv.eval_and_check_next("f2:switch-back-to-on:emit-recovery-ask")
            self.assertEqual(
                [(a["type"], a.get("local_ask_key")) for a in acts_recover_ask],
                [("记待您确认并敲搭档", expected_reask_key)],
            )
            pre_cids_ask = {c["id"] for c in FakeForge(store_path).get_issue(b_inv.ref).get("comments", [])}
            ask_argv = ["record", "ask", "--action", acts_recover_ask[0]["key"], "--json"]
            rc_ask, out_ask, err_ask = _run_cli_with_store(ask_argv, cwd=sched_dir, home=home, store_path=store_path, cfg_path=cfg_path)
            self.assertEqual(rc_ask, 0, err_ask)
            res_ask = json.loads(out_ask)
            self.assertEqual(res_ask["status"], "新记")
            forge = FakeForge(store_path)
            write_res_ask = _build_write_result(forge, b_inv.ref, pre_cids=pre_cids_ask, rc=rc_ask, stdout=out_ask, stderr=err_ask)
            checker.check_after_write(forge, home, OWNER, ["loop", *ask_argv], str(sched_dir), write_res_ask, "f2:recovery-ask:write", config=cfg)

            # While unanswered, next waits on user for the recovery ask (no duplicate ask, no 裁决:认不出)
            iss_wait = forge.get_issue(b_inv.ref)
            nxt_wait = loop_next([iss_wait], cfg, issue_filter=b_inv.ref)
            self.assertEqual(nxt_wait["actions"], [])
            self.assertEqual([w.get("ask") for w in nxt_wait["waiting"]], [expected_reask_key])
            checker.check_after_next(forge, home, OWNER, b_inv.ref, nxt_wait, "f2:recovery-ask:wait", config=cfg)

        # Answering the recovery ask under plan:v3 (开) completes Stage 2 and opens 3.1#1 in both engine & checker
        b_inv.add("ask", expected_reask_key, by="调度", stage="2", attempt=1, topic="需求设计", options=[], refs=["confirm:ask:回执提问:2#1"])
        b_inv.add("confirm", f"confirm:{expected_reask_key}", by="用户", stage="2", attempt=1, decision="同意", refs=[expected_reask_key])
        f_inv_done = b_inv.fold()
        self.assertTrue(is_unit_done(f_inv_done, "2"))
        self.assertTrue(checker._unit_done(b_inv.checker_state(), "2")[0])
        self.assertEqual((f_inv_done.confirmed_design_hash, f_inv_done.confirmed_te_hash), ("d1", "t1"))
        acts_inv_done, _ = b_inv.eval_and_check_next("f2:recovery-ask:done")
        self.assertEqual([(a["type"], a.get("unit"), a.get("attempt")) for a in acts_inv_done], [("开会话", "3.1", 1)])

    def test_r1_zhangfang_findings_merge_upper_bound_missing_ua_unified_reject_and_merge_reask(self) -> None:
        # 1) Merge confirm after platform merge (cid > after_comment_id) MUST NOT satisfy 合并进基线!
        sha = "c" * 40
        pr_id = f"{REPO}#33"
        ptok = pr_token(pr_id)
        h8 = sha[:8]
        bm = _LedgerBuilder()
        bm.plan(1, ["3.1", "4"], confirm={"确认开工": "关", "合并进基线": "关"})
        bm.run_on()
        bm.design(1, design_hash="d1", te_hash="t1")
        bm.add("confirm", "confirm:自动:确认开工:ask:入口:3.1:p0:r1", by="偏好", stage="3.1", attempt=1, decision="同意")
        bm.brief("3.1", 1, branch="loopwork/org+app-1-3.1-r1")
        bm.add(
            "receipt", "receipt:3.1#1", by="阶段", stage="3.1", attempt=1, refs=["brief:3.1#1"],
            status="待确认", checks=[{"id": "C1", "ok": True, "evidence": "ok"}],
            question="继续合入？", options=["是", "否"], after_confirm="完成",
            delivery_pr={"pr": pr_id, "head": sha},
        )
        bm.stop("3.1", 1)
        bm.add("confirm", f"confirm:自动:合并进基线:3.1#1:{ptok}:{h8}", by="偏好", stage="3.1", attempt=1, decision="同意", pr=pr_id, head=sha, refs=["receipt:3.1#1"])
        bm.add("ask", "ask:回执提问:3.1#1", by="调度", stage="3.1", attempt=1, topic="回执提问", options=["是", "否"], refs=["receipt:3.1#1"])
        bm.add("confirm", "confirm:ask:回执提问:3.1#1", by="用户", stage="3.1", attempt=1, choice="是", refs=["ask:回执提问:3.1#1"])
        ev_cid = bm._cid
        # Platform already merged at after_comment_id == ev_cid BEFORE recovery confirm is written
        bm.issue["prs"]["3.1#1"] = {"pr": pr_id, "head": sha, "state": "merged", "merged": True, "base_branch": "loop/org+app-1-main"}
        bm.issue["merged_prs"]["3.1#1"] = {"pr": pr_id, "head": sha, "base_branch": "loop/org+app-1-main", "after_comment_id": ev_cid}
        bm.add("confirm", f"confirm:自动:合并进基线:b{ev_cid}:3.1#1:{ptok}:{h8}", by="偏好", stage="3.1", attempt=1, decision="同意", pr=pr_id, head=sha, refs=["confirm:ask:回执提问:3.1#1"])
        self.assertIsNone(_valid_merge_confirm_for_attempt(bm.fold(), "3.1", bm.fold().unit_attempts["3.1"][1], bm.fold().plan))
        self.assertFalse(is_unit_done(bm.fold(), "3.1"))
        self.assertFalse(checker._unit_done(bm.checker_state(), "3.1")[0])
        acts_pm, _ = bm.eval_and_check_next("zhangfang-p1:post-merge-confirm-rejected")
        self.assertFalse(any(a.get("type") == "开会话" and a.get("unit") == "4" for a in acts_pm), acts_pm)

        # 2) Legacy confirm missing stage/attempt MUST NOT be accepted as unit approval (matches checker._confirm_node)
        b_no_ua = self._stage2_builder("开")
        b_no_ua.add("ask", "ask:需求设计:2#1", by="调度", stage="2", attempt=1, topic="需求设计", options=[], refs=["receipt:2#1"])
        b_no_ua.add("confirm", "confirm:ask:需求设计:2#1", by="用户", decision="同意", refs=["ask:需求设计:2#1"])
        b_no_ua.add("confirm", "confirm:自动:确认开工:ask:入口:3.1:p0:r1", by="偏好", stage="3.1", attempt=1, decision="同意")
        self.assertFalse(is_unit_done(b_no_ua.fold(), "2"))
        self.assertFalse(checker._unit_done(b_no_ua.checker_state(), "2")[0])
        acts_no_ua, _ = b_no_ua.eval_and_check_next("zhangfang-p1:missing-ua-confirm")
        self.assertFalse(any(a.get("type") == "开会话" and a.get("unit") == "3.1" for a in acts_no_ua), acts_no_ua)

        # 3a) Rejection matched by key confirm:<ask_key> with refs=[] triggers reopen (no I1 wait-on-answered!)
        b_norefs = self._stage2_builder("开")
        b_norefs.add("ask", "ask:需求设计:2#1", by="调度", stage="2", attempt=1, topic="需求设计", options=[], refs=["receipt:2#1"])
        b_norefs.add("confirm", "confirm:ask:需求设计:2#1", by="用户", stage="2", attempt=1, decision="拒绝", refs=[])
        self.assertFalse(is_unit_done(b_norefs.fold(), "2"))
        self.assertFalse(checker._unit_done(b_norefs.checker_state(), "2")[0])
        acts_nr, wait_nr = b_norefs.eval_and_check_next("zhangfang-p1:reject-refs-empty")
        self.assertEqual([(a["type"], a.get("unit"), a.get("attempt")) for a in acts_nr], [("开会话", "2", 2)])
        self.assertEqual(wait_nr, [])

        # 3b) Foreign-attempt negative choice referencing 2#1 ask MUST NOT trigger 2#2 handover (and must not violate I1)!
        b_for_rej = self._stage2_builder("开")
        ev_for_rej = b_for_rej.fold().comment_id_by_key["receipt:2#1"]
        b_for_rej.add("ask", "ask:需求设计:2#1", by="调度", stage="2", attempt=1, topic="需求设计", options=["通过", "不通过"], refs=["receipt:2#1"])
        b_for_rej.add("confirm", "confirm:foreign-rej", by="用户", stage="2", attempt=2, choice="不通过", refs=["ask:需求设计:2#1"])
        acts_fr, wait_fr = b_for_rej.eval_and_check_next("zhangfang-p1:foreign-attempt-negative-choice")
        self.assertEqual(
            [(a["type"], a.get("local_ask_key")) for a in acts_fr],
            [("记待您确认并敲搭档", f"ask:需求设计:2#1:p1:b{ev_for_rej}")],
        )
        self.assertEqual(wait_fr, [])

        # 4) Merge node (合并进基线) switch 开 -> 关 -> user confirm -> 开 recovers via ask:合并进基线:p3:b<ev>:<ua>:<ptok>:<h8> (passes _check_i3)
        sha_m = "d" * 40
        pr_m = f"{REPO}#44"
        ptok_m = pr_token(pr_m)
        h8_m = sha_m[:8]
        bmr = _LedgerBuilder()
        bmr.plan(1, ["3.1"], confirm={"确认开工": "关", "合并进基线": "开"})
        bmr.run_on()
        bmr.design(1, design_hash="d1", te_hash="t1")
        bmr.add("confirm", "confirm:自动:确认开工:ask:入口:3.1:p0:r1", by="偏好", stage="3.1", attempt=1, decision="同意")
        bmr.brief("3.1", 1, branch="loopwork/org+app-1-3.1-r1")
        bmr.issue["prs"]["3.1#1"] = {"pr": pr_m, "head": sha_m, "state": "open", "merged": False, "base_branch": "loop/org+app-1-main"}
        bmr.add(
            "receipt", "receipt:3.1#1", by="阶段", stage="3.1", attempt=1, refs=["brief:3.1#1"],
            status="完成", checks=[{"id": "C1", "ok": True, "evidence": "ok"}],
            delivery_pr={"pr": pr_m, "head": sha_m},
        )
        m_ev_r = bmr._cid
        bmr.stop("3.1", 1)
        bmr.add("ask", f"ask:合并进基线:3.1#1:{ptok_m}:{h8_m}", by="调度", stage="3.1", attempt=1, topic="合并进基线", options=[], pr=pr_m, head=sha_m, refs=["receipt:3.1#1"])
        bmr.plan(2, ["3.1"], confirm={"确认开工": "关", "合并进基线": "关"})
        bmr.add("confirm", f"confirm:ask:合并进基线:3.1#1:{ptok_m}:{h8_m}", by="用户", stage="3.1", attempt=1, decision="同意", pr=pr_m, head=sha_m, refs=[f"ask:合并进基线:3.1#1:{ptok_m}:{h8_m}"])
        bmr.plan(3, ["3.1"], confirm={"确认开工": "关", "合并进基线": "开"})
        expected_merge_reask = f"ask:合并进基线:p3:b{m_ev_r}:3.1#1:{ptok_m}:{h8_m}"
        acts_mr, _ = bmr.eval_and_check_next("zhangfang-p2:merge-recovery-ask")
        self.assertEqual([(a["type"], a.get("local_ask_key")) for a in acts_mr], [("记待您确认并敲搭档", expected_merge_reask)])
        with tempfile.TemporaryDirectory() as td:
            home, sched_dir, _, store_path, cfg_path, cfg = _init_fake_forge_env(td, bmr.issue)
            pre_cids_ma = {c["id"] for c in FakeForge(store_path).get_issue(bmr.ref).get("comments", [])}
            ask_argv = ["record", "ask", "--action", acts_mr[0]["key"], "--json"]
            rc_ma, out_ma, err_ma = _run_cli_with_store(ask_argv, cwd=sched_dir, home=home, store_path=store_path, cfg_path=cfg_path)
            self.assertEqual(rc_ma, 0, err_ma)
            res_ma = json.loads(out_ma)
            self.assertEqual(res_ma["status"], "新记")
            forge = FakeForge(store_path)
            write_res_ma = _build_write_result(forge, bmr.ref, pre_cids=pre_cids_ma, rc=rc_ma, stdout=out_ma, stderr=err_ma)
            checker.check_after_write(forge, home, OWNER, ["loop", *ask_argv], str(sched_dir), write_res_ma, "zhangfang-p2:merge-recovery-ask:write", config=cfg)


if __name__ == "__main__":
    unittest.main()
