"""Unit & fault-injection tests for Astra B3 4-state `loop receipt` resume engine,
bidirectional write-log synergy, trusted_inflight, and PR #20 recovery quoting/refs."""

from __future__ import annotations

import io
import json
import os
import shlex
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.engine import fold_issue  # noqa: E402
from xxn_lite_loop.forge import (  # noqa: E402
    ForgeAuthError,
    ForgeNetworkError,
    ForgeRateLimitError,
)
from xxn_lite_loop.schema import parse_comment_record  # noqa: E402
from xxn_lite_loop.store import FakeForge, now_iso  # noqa: E402
from xxn_lite_loop.write_log import (  # noqa: E402
    JsonlWriteLogStore,
    comment_semantic_hash,
    reconcile_issue_write_log,
)

FULL_DESIGN_MD = """# 测试设计

## 需求目标
支持回执中断续写与幂等补账。

## 范围
### 做
- 四态意图与重发时限

### 不做
- 跨机分布式锁

## 验收标准
- AC-1 断链恢复零重复

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |
| TE-1 | 续写 | POST 丢响应后重跑 | 零重复收敛 | 单测 | AC-1 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| S-1 | 续写实现 | 单测通过 | o/r |

## 涉及仓库
- 主仓：o/r
"""


class TestReceiptResume(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / ".xxn-loop"
        for role in ("搭档", "调度", "巡检"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / "store.json"
        self.config_path = self.root / "config.json"
        self.config: dict[str, Any] = {"owner": "alice", "repos": ["o/r"]}
        self._write_config(self.config)
        self.forge = FakeForge(self.store_path)
        self.wl_path = self.home / "write-log.jsonl"
        self.wl = JsonlWriteLogStore(self.wl_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_config(self, cfg: dict[str, Any]) -> None:
        self.config = dict(cfg)
        self.config_path.write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")

    def _run_cli(
        self,
        argv: list[str],
        *,
        cwd: Path,
        forge_factory: Any | None = None,
    ) -> tuple[int, str, str]:
        full_argv = ["--store", str(self.store_path), "--config", str(self.config_path), *argv]
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        prev_cwd = os.getcwd()
        try:
            os.chdir(cwd)
            env_patch = mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)})
            with env_patch, redirect_stdout(out_buf), redirect_stderr(err_buf):
                if forge_factory is not None:
                    with mock.patch.object(loop_mod, "FakeForge", side_effect=forge_factory):
                        rc = loop_mod.main(full_argv)
                else:
                    rc = loop_mod.main(full_argv)
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def _intent_files(self) -> list[Path]:
        d = self.home / "receipt-intents"
        return sorted(d.glob("*.json")) if d.is_dir() else []

    def _read_single_intent(self) -> tuple[Path, dict[str, Any]]:
        files = self._intent_files()
        self.assertEqual(len(files), 1, f"Expected 1 intent file, got {files}")
        return files[0], json.loads(files[0].read_text(encoding="utf-8"))

    def _setup_stage_session(
        self,
        *,
        title: str = "B3Demo",
        stage: str = "3.1",
        with_design: bool = True,
    ) -> tuple[str, dict[str, Any], Path]:
        partner_dir = self.home / "roles" / "搭档"
        sched_dir = self.home / "roles" / "调度"
        intake_md = self.root / f"intake-{title}.md"
        intake_md.write_text("---\nsource: 用户\nrepos:\n  - o/r\n---\n需求正文\n", encoding="utf-8")
        rc, out, err = self._run_cli(
            ["new", "--repo", "o/r", "--title", title, "--file", str(intake_md)],
            cwd=partner_dir,
        )
        self.assertEqual(rc, 0, err)
        issue_ref = json.loads(out)["issue"]

        if with_design:
            d_md = self.root / f"init-design-{title}.md"
            d_md.write_text(FULL_DESIGN_MD, encoding="utf-8")
            rc_d, _, err_d = self._run_cli(["design", "--issue", issue_ref, "--file", str(d_md)], cwd=partner_dir)
            self.assertEqual(rc_d, 0, err_d)

        if stage == "1":
            stages_yaml = (
                '  - id: "1"\n    name: 需求承接\n    task: 承接并出设计\n    done_when:\n      - 完成设计\n'
                '  - id: "3.1"\n    name: 核心交付\n    task: 实现核心功能\n    done_when:\n      - 单测通过\n'
            )
        else:
            stages_yaml = (
                '  - id: "3.1"\n    name: 核心交付\n    task: 实现核心功能\n    done_when:\n      - 单测通过\n'
                '  - id: "4"\n    name: 环境验证\n    task: 验证验收标准\n    done_when:\n      - 验证完成\n'
            )
        plan_md = self.root / f"plan-{title}.md"
        plan_md.write_text(
            "---\nversion: 1\ntier: 定型\ngates:\n  进入阶段交付: 自动\n  进入环境验证: 自动\n"
            "review_limit: 3\nretro: false\nconfirm:\n  承接: 关\n  确认开工: 关\n  合并进基线: 关\n  合并主分支: 开\n"
            f"stages:\n{stages_yaml}---\n路线 v1\n",
            encoding="utf-8",
        )
        rc_p, _, err_p = self._run_cli(["record", "plan", "--issue", issue_ref, "--file", str(plan_md)], cwd=partner_dir)
        self.assertEqual(rc_p, 0, err_p)

        run_md = self.root / f"run-{title}.md"
        run_md.write_text("---\nstate: on\n---\n开工\n", encoding="utf-8")
        rc_r, _, err_r = self._run_cli(["record", "run", "--issue", issue_ref, "--file", str(run_md)], cwd=partner_dir)
        self.assertEqual(rc_r, 0, err_r)

        rc_b, out_b, err_b = self._run_cli(
            ["brief", "--issue", issue_ref, "--stage", stage, "--attempt", "1", "--session", "阶段"],
            cwd=sched_dir,
        )
        self.assertEqual(rc_b, 0, err_b)
        binfo = json.loads(out_b)
        raw_wd = binfo["workdir"]
        if raw_wd.startswith("~/.xxn-loop"):
            work_dir = self.home / raw_wd[len("~/.xxn-loop") :].lstrip("/")
        else:
            work_dir = Path(raw_wd)
        work_dir.mkdir(parents=True, exist_ok=True)
        # Register running session on host
        f = FakeForge(self.store_path)
        f.set_session(binfo["fq_key"], state="running")
        return issue_ref, binfo, work_dir

    def _write_stage31_receipt(self, work_dir: Path, binfo: dict[str, Any], *, reviews: int = 2, filename: str = "receipt.md") -> Path:
        checks_yaml = "\n".join(
            f"  - id: {dw['id'] if isinstance(dw, dict) else f'C{i + 1}'}\n    ok: true\n    evidence: 已通过"
            for i, dw in enumerate(binfo["done_when"])
        )
        rev_lines: list[str] = []
        if reviews > 0:
            rev_lines.append("reviews:")
            for r in range(1, reviews + 1):
                is_last = r == reviews
                rev_lines.append(f"  - round: {r}")
                rev_lines.append(f"    pass: {'true' if is_last else 'false'}")
                rev_lines.append(f"    blocking: {0 if is_last else 1}")
                rev_lines.append(f"    summary: 第 {r} 轮评审{'通过' if is_last else '有阻塞'}")
        rev_block = ("\n".join(rev_lines) + "\n") if rev_lines else ""
        p = work_dir / filename
        p.write_text(
            f"---\nstatus: 完成\n{rev_block}checks:\n{checks_yaml}\n---\n阶段 3.1 回执正文\n",
            encoding="utf-8",
        )
        return p

    # ------------------------------------------------------------------
    # Fault Fixture 1: POST drops response (persist_before_raise=True, sent=True)
    # -> immediate read-back confirms -> logs provenance + deletes intent -> rc=0
    # ------------------------------------------------------------------
    def test_fault1_post_drop_response_immediate_readback_confirms_rc0(self) -> None:
        issue_ref, binfo, work_dir = self._setup_stage_session(title="Fault1", stage="3.1")
        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=1)

        f = FakeForge(self.store_path)
        f.inject_fault(
            "add_comment",
            error="network",
            sent=True,
            persist_before_raise=True,
            match_key="receipt:3.1#1",
            message="response dropped after server persisted terminal receipt",
        )

        rc, out, err = self._run_cli(
            ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)],
            cwd=work_dir,
        )
        self.assertEqual(rc, 0, f"Fault 1 should recover via immediate read-back to rc=0, got err={err}")
        self.assertEqual(self._intent_files(), [], "Intent file must be deleted after convergence")

        fresh = FakeForge(self.store_path).get_issue(issue_ref)
        self.assertEqual(reconcile_issue_write_log(fresh, "alice", write_log=self.wl), [])
        entries = self.wl.load_issue_entries(issue_ref)
        rcpt_entries = [e for e in entries.values() if e.get("key") == "receipt:3.1#1"]
        self.assertEqual(len(rcpt_entries), 1)
        self.assertIn("pre_write_max_comment_id", rcpt_entries[0])
        self.assertIn("semantic_hash", rcpt_entries[0])
        self.assertEqual(rcpt_entries[0].get("brief_key"), binfo["fq_key"])
        self.assertNotIn("已存在", out)

    # ------------------------------------------------------------------
    # Fault Fixtures 2, 3, 4, 5:
    # 2) POST & immediate read-back both fail -> delivery_unknown, rc=3
    # 3) Re-entry before post_settle_seconds -> ZERO POST, rc=3
    # 4) Re-entry after post_settle_seconds -> single resend with resend_of -> rc=0
    # 5) Late duplicate after intent deletion -> duplicate_delivery, no mismatch, no A1
    # ------------------------------------------------------------------
    def test_faults_2_3_4_5_unknown_settle_wait_resend_and_late_duplicate_delivery(self) -> None:
        issue_ref, binfo, work_dir = self._setup_stage_session(title="Fault2345", stage="3.1")
        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=2)

        # Fault 2: review-r2 POST fails (sent=True, not persisted) AND read-back fails -> delivery_unknown, rc=3
        def _fault2_forge(path: str) -> FakeForge:
            live = FakeForge(path)
            orig_add = live.add_comment
            orig_get = live.get_issue
            state = {"dropped_r2": False}

            def _add(*args: Any, **kwargs: Any) -> dict[str, Any]:
                body_arg = args[2] if len(args) >= 3 else (args[1] if len(args) >= 2 else "")
                if "review:3.1#1-r2" in str(body_arg) and not state["dropped_r2"]:
                    state["dropped_r2"] = True
                    raise ForgeNetworkError("timeout after sending r2", sent=True)
                return orig_add(*args, **kwargs)

            def _get(ref: str) -> dict[str, Any]:
                if state["dropped_r2"]:
                    raise ForgeNetworkError("read-back timeout after r2", sent=None)
                return orig_get(ref)

            live.add_comment = _add  # type: ignore[method-assign]
            live.get_issue = _get  # type: ignore[method-assign]
            return live

        rc2, out2, err2 = self._run_cli(
            ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)],
            cwd=work_dir,
            forge_factory=_fault2_forge,
        )
        self.assertEqual(rc2, 3, f"Fault 2 must exit rc=3, got {rc2}, err={err2}")
        intent_path, intent = self._read_single_intent()
        self.assertEqual(intent["items"]["review:3.1#1-r1"]["state"], "committed")
        self.assertEqual(intent["items"]["review:3.1#1-r2"]["state"], "delivery_unknown")
        orig_attempted_at = intent["items"]["review:3.1#1-r2"]["attempted_at"]
        self.assertIsNotNone(orig_attempted_at)
        self.assertEqual(intent["items"]["receipt:3.1#1"]["state"], "unsent")

        # Fault 3: Re-entry before post_settle_seconds -> ZERO POST, rc=3
        post_calls = {"n": 0}

        def _counting_forge(path: str) -> FakeForge:
            live = FakeForge(path)
            orig_add = live.add_comment

            def _add(*args: Any, **kwargs: Any) -> dict[str, Any]:
                post_calls["n"] += 1
                return orig_add(*args, **kwargs)

            live.add_comment = _add  # type: ignore[method-assign]
            return live

        rc3, _, err3 = self._run_cli(
            ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)],
            cwd=work_dir,
            forge_factory=_counting_forge,
        )
        self.assertEqual(rc3, 3, f"Fault 3 within post_settle_seconds must exit rc=3, got {rc3}, err={err3}")
        self.assertEqual(post_calls["n"], 0, "Fault 3 must make ZERO add_comment POSTs before post_settle_seconds")

        # Fault 4: Backdate attempted_at past post_settle_seconds (150s ago, still inside 300s TTL) -> single resend with resend_of
        past_ts = (datetime.now(timezone.utc) - timedelta(seconds=150)).isoformat(timespec="seconds")
        intent["items"]["review:3.1#1-r2"]["attempted_at"] = past_ts
        intent_path.write_text(json.dumps(intent, ensure_ascii=False, indent=2), encoding="utf-8")

        observed_disk_before_post: list[dict[str, Any]] = []

        def _observe_write_ahead_forge(path: str) -> FakeForge:
            live = FakeForge(path)
            orig_add = live.add_comment

            def _add(*args: Any, **kwargs: Any) -> dict[str, Any]:
                body_arg = args[2] if len(args) >= 3 else (args[1] if len(args) >= 2 else "")
                if "review:3.1#1-r2" in str(body_arg) and intent_path.exists():
                    observed_disk_before_post.append(json.loads(intent_path.read_text(encoding="utf-8")))
                return orig_add(*args, **kwargs)

            live.add_comment = _add  # type: ignore[method-assign]
            return live

        rc4, out4, err4 = self._run_cli(
            ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)],
            cwd=work_dir,
            forge_factory=_observe_write_ahead_forge,
        )
        self.assertEqual(rc4, 0, f"Fault 4 after post_settle_seconds must converge rc=0, got {rc4}, err={err4}")
        self.assertEqual(self._intent_files(), [], "Intent must be deleted after convergence")
        self.assertEqual(len(observed_disk_before_post), 1, "Must persist write-ahead delivery_unknown BEFORE resend POST")
        r2_snap = observed_disk_before_post[0]["items"]["review:3.1#1-r2"]
        self.assertEqual(r2_snap["state"], "delivery_unknown")
        self.assertEqual(r2_snap["resend_of"], past_ts)
        self.assertNotEqual(r2_snap["attempted_at"], past_ts)

        # Verify write-log primary entry carries pre_write_max_comment_id, semantic_hash, brief_key, resend_of
        entries = self.wl.load_issue_entries(issue_ref)
        r2_entries = [e for e in entries.values() if e.get("key") == "review:3.1#1-r2"]
        self.assertEqual(len(r2_entries), 1)
        self.assertEqual(r2_entries[0].get("resend_of"), past_ts)
        self.assertEqual(r2_entries[0].get("brief_key"), binfo["fq_key"])
        self.assertIsInstance(r2_entries[0].get("pre_write_max_comment_id"), int)
        self.assertTrue(r2_entries[0].get("semantic_hash"))
        r2_pri_cid = r2_entries[0]["comment_id"]

        # Fault 5: Late duplicate of review:3.1#1-r2 arrives AFTER receipt & intent deletion!
        f = FakeForge(self.store_path)
        pri_comment = next(c for c in f.get_issue(issue_ref)["comments"] if c["id"] == r2_pri_cid)
        dup_body = pri_comment["body"].replace(
            parse_comment_record(pri_comment)["at"],  # type: ignore[index]
            "2026-04-20T00:00:01+00:00",
        )
        dup_comment = f.add_comment(issue_ref, "alice", dup_body)
        dup_cid = dup_comment["id"]

        # Patrol classifies late duplicate as duplicate_delivery with semantic_hash & primary_comment_id -> 0 findings!
        rc_pat, out_pat, err_pat = self._run_cli(["patrol", "--issue", issue_ref], cwd=self.home / "roles" / "巡检")
        self.assertEqual(rc_pat, 0, err_pat)
        self.assertEqual(json.loads(out_pat)["findings"], [], f"Late duplicate must NOT trigger patrol finding: {out_pat}")

        entries_after = self.wl.load_issue_entries(issue_ref)
        self.assertTrue(entries_after[dup_cid].get("duplicate_delivery"))
        self.assertEqual(entries_after[dup_cid].get("primary_comment_id"), r2_pri_cid)
        self.assertEqual(entries_after[dup_cid].get("semantic_hash"), comment_semantic_hash(pri_comment))

        # loop next sees NO corrupted/A1 stop and emits normal 结束会话 for 3.1#1!
        rc_nx, out_nx, err_nx = self._run_cli(["next", "--issue", issue_ref], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_nx, 0, err_nx)
        nx_data = json.loads(out_nx)
        self.assertTrue(
            any(a.get("type") == "结束会话" and a.get("local_brief_key") == "brief:3.1#1" for a in nx_data["actions"]),
            f"Expected normal 结束会话 after verified duplicate_delivery, got {nx_data}",
        )

    # ------------------------------------------------------------------
    # Connection-stage failure sent=False -> not_delivered -> immediate resend allowed
    # ------------------------------------------------------------------
    def test_sent_false_records_not_delivered_and_allows_immediate_resend(self) -> None:
        issue_ref, binfo, work_dir = self._setup_stage_session(title="SentFalse", stage="3.1")
        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=1)

        f = FakeForge(self.store_path)
        f.inject_fault(
            "add_comment",
            error="network",
            sent=False,
            persist_before_raise=False,
            match_key="review:3.1#1-r1",
            message="DNS lookup failed before sending",
        )
        rc1, _, err1 = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
        self.assertEqual(rc1, 3, err1)
        _, intent = self._read_single_intent()
        self.assertEqual(intent["items"]["review:3.1#1-r1"]["state"], "not_delivered")
        self.assertIsNone(intent["items"]["review:3.1#1-r1"]["attempted_at"])

        # Immediate retry (0s elapsed) succeeds cleanly without waiting post_settle_seconds!
        rc2, _, err2 = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
        self.assertEqual(rc2, 0, err2)
        self.assertEqual(self._intent_files(), [])

    # ------------------------------------------------------------------
    # Write-point faults: after body update, write_log OSError -> landed_unlogged,
    # both write_log & intent OSError -> rc=4, and loop sync recovery
    # ------------------------------------------------------------------
    def test_body_update_interrupt_and_write_log_oserror_landed_unlogged_and_sync_recovery(self) -> None:
        # Case A: Stage 1 body update succeeds, design comment hits rate_limit -> resume skips redundant body update
        issue_ref, binfo, work_dir = self._setup_stage_session(title="BodyResume", stage="1", with_design=False)
        design_doc = work_dir / "design.md"
        design_doc.write_text(FULL_DESIGN_MD, encoding="utf-8")
        checks_yaml = "\n".join(
            f"  - id: {dw['id'] if isinstance(dw, dict) else f'C{i + 1}'}\n    ok: true\n    evidence: 设计已定稿"
            for i, dw in enumerate(binfo["done_when"])
        )
        rcpt_md = work_dir / "receipt.md"
        rcpt_md.write_text(f"---\nstatus: 完成\nchecks:\n{checks_yaml}\n---\n阶段 1 完成\n", encoding="utf-8")

        f = FakeForge(self.store_path)
        f.inject_fault("add_comment", error="network", sent=False, match_key="design:v1")
        rc1, _, err1 = self._run_cli(
            ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md), "--design-file", str(design_doc)],
            cwd=work_dir,
        )
        self.assertEqual(rc1, 3, err1)
        self.assertEqual(FakeForge(self.store_path).get_issue(issue_ref)["body"], FULL_DESIGN_MD)

        # Resume MUST skip redundant update_issue(body=...) and converge rc=0!
        body_updates = {"n": 0}

        def _track_body_updates(path: str) -> FakeForge:
            live = FakeForge(path)
            orig_upd = live.update_issue

            def _upd(ref: str, **kwargs: Any) -> dict[str, Any]:
                if kwargs.get("body") is not None:
                    body_updates["n"] += 1
                return orig_upd(ref, **kwargs)

            live.update_issue = _upd  # type: ignore[method-assign]
            return live

        rc2, _, err2 = self._run_cli(
            ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md), "--design-file", str(design_doc)],
            cwd=work_dir,
            forge_factory=_track_body_updates,
        )
        self.assertEqual(rc2, 0, err2)
        self.assertEqual(body_updates["n"], 0, "Resume must skip body update when target_body_sha256 already matches")

        # Case B: write_log.append OSError on terminal receipt -> landed_unlogged rc=3 -> loop sync settles & deletes intent!
        issue2, binfo2, work_dir2 = self._setup_stage_session(title="LandedUnlogged", stage="3.1")
        rcpt2 = self._write_stage31_receipt(work_dir2, binfo2, reviews=0)
        with mock.patch.object(JsonlWriteLogStore, "append", side_effect=OSError("disk full")):
            rc_u, out_u, err_u = self._run_cli(
                ["receipt", "--brief", binfo2["fq_key"], "--file", str(rcpt2)],
                cwd=work_dir2,
            )
        self.assertEqual(rc_u, 3, f"landed_unlogged with saved intent must exit rc=3, got {rc_u}, err={err_u}")
        _, intent2 = self._read_single_intent()
        self.assertEqual(intent2["items"]["receipt:3.1#1"]["state"], "landed_unlogged")
        self.assertIsInstance(intent2["items"]["receipt:3.1#1"]["comment_id"], int)
        self.assertIn(f"loop sync --issue {shlex.quote(issue2)}", err_u)

        # While landed_unlogged & within TTL: loop next holds session in waiting (NO 结束会话!), patrol has 0 findings!
        rc_nx, out_nx, err_nx = self._run_cli(["next", "--issue", issue2], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_nx, 0, err_nx)
        nx_data = json.loads(out_nx)
        self.assertEqual(nx_data["actions"], [], f"landed_unlogged trusted_inflight must defer 结束会话: {nx_data}")
        self.assertTrue(nx_data["patrol_needed"])
        self.assertFalse(nx_data["idle"])
        self.assertTrue(any(w.get("on") == "会话" and w.get("ref") == binfo2["fq_key"] for w in nx_data["waiting"]))

        rc_pt, out_pt, err_pt = self._run_cli(["patrol", "--issue", issue2], cwd=self.home / "roles" / "巡检")
        self.assertEqual(rc_pt, 0, err_pt)
        self.assertEqual(json.loads(out_pt)["findings"], [], f"landed_unlogged must not false-positive patrol: {out_pt}")

        # loop sync --issue settles landed_unlogged -> writes log & deletes intent!
        rc_sy, _, err_sy = self._run_cli(["sync", "--issue", issue2], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_sy, 0, err_sy)
        self.assertEqual(self._intent_files(), [], "loop sync must clear intent once all items committed")
        self.assertEqual(reconcile_issue_write_log(FakeForge(self.store_path).get_issue(issue2), "alice", write_log=self.wl), [])

        # Case B2: Multi-comment bundle (review-r1 committed + terminal receipt landed_unlogged) -> direct `loop receipt` verbatim retry settles with ZERO POST!
        issue2b, binfo2b, work_dir2b = self._setup_stage_session(title="LandedUnloggedDirectRetry", stage="3.1")
        rcpt2b = self._write_stage31_receipt(work_dir2b, binfo2b, reviews=1)
        orig_append = JsonlWriteLogStore.append
        append_calls = {"n": 0}

        def _fail_second_append(self_wl: Any, *a: Any, **kw: Any) -> dict[str, Any]:
            append_calls["n"] += 1
            if append_calls["n"] == 2:
                raise OSError("disk full on terminal receipt")
            return orig_append(self_wl, *a, **kw)

        with mock.patch.object(JsonlWriteLogStore, "append", autospec=True, side_effect=_fail_second_append):
            rc_ub, _, err_ub = self._run_cli(
                ["receipt", "--brief", binfo2b["fq_key"], "--file", str(rcpt2b)],
                cwd=work_dir2b,
            )
        self.assertEqual(rc_ub, 3, err_ub)
        post_calls_b2 = {"n": 0}

        def _zero_post_forge(path: str) -> FakeForge:
            live = FakeForge(path)
            orig_add = live.add_comment

            def _add(*a: Any, **kw: Any) -> dict[str, Any]:
                body_arg = a[2] if len(a) >= 3 else (a[1] if len(a) >= 2 else "")
                if '"kind":"ledger"' not in str(body_arg) and '"kind": "ledger"' not in str(body_arg):
                    post_calls_b2["n"] += 1
                return orig_add(*a, **kw)

            live.add_comment = _add  # type: ignore[method-assign]
            return live

        rc_retry_b2, out_retry_b2, err_retry_b2 = self._run_cli(
            ["receipt", "--brief", binfo2b["fq_key"], "--file", str(rcpt2b)],
            cwd=work_dir2b,
            forge_factory=_zero_post_forge,
        )
        self.assertEqual(rc_retry_b2, 0, f"Direct verbatim retry on multi-comment landed_unlogged must succeed rc=0, got {rc_retry_b2}, err={err_retry_b2}")
        self.assertIn("\t已恢复", out_retry_b2)
        self.assertEqual(post_calls_b2["n"], 0, "Direct retry settling landed_unlogged must make ZERO business POSTs")
        self.assertEqual(self._intent_files(), [])
        self.assertEqual(reconcile_issue_write_log(FakeForge(self.store_path).get_issue(issue2b), "alice", write_log=self.wl), [])

        # Case C: BOTH write_log.append AND intent save raise OSError -> rc=4 (NEVER rc=1!)
        issue3, binfo3, work_dir3 = self._setup_stage_session(title="DoubleOSError", stage="3.1")
        rcpt3 = self._write_stage31_receipt(work_dir3, binfo3, reviews=0)
        from xxn_lite_loop import receipt_intent as ri_mod  # noqa: E402

        orig_save = ri_mod.ReceiptIntentStore.save
        save_calls = {"n": 0}

        def _fail_after_write_ahead(self_store: Any, intent_obj: dict[str, Any]) -> Path:
            save_calls["n"] += 1
            if save_calls["n"] >= 3:  # 1=initial unsent, 2=write-ahead delivery_unknown, 3=landed_unlogged
                raise OSError("read-only filesystem")
            return orig_save(self_store, intent_obj)

        with (
            mock.patch.object(JsonlWriteLogStore, "append", side_effect=OSError("disk full")),
            mock.patch.object(ri_mod.ReceiptIntentStore, "save", autospec=True, side_effect=_fail_after_write_ahead),
        ):
            rc_4, out_4, err_4 = self._run_cli(
                ["receipt", "--brief", binfo3["fq_key"], "--file", str(rcpt3)],
                cwd=work_dir3,
            )
        self.assertEqual(rc_4, 4, f"Double OSError must return rc=4 (never rc=1), got {rc_4}, err={err_4}")
        self.assertEqual(json.loads(out_4)["exit_code"], 4)

    # ------------------------------------------------------------------
    # Priority Cleanup Recovery: terminal receipt ALREADY logged, intent still on disk,
    # even AFTER `stopped:brief:<u#a>` -> pure zero-POST cleanup, NO _sync_labels_and_ledger, rc=0!
    # ------------------------------------------------------------------
    def test_already_logged_cleanup_even_after_stopped_is_pure_zero_post_and_skips_sync(self) -> None:
        issue_ref, binfo, work_dir = self._setup_stage_session(title="CleanupStopped", stage="3.1")
        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=1)

        # Simulate crash right after terminal receipt committed + logged, BEFORE intent deletion
        from xxn_lite_loop import receipt_intent as ri_mod  # noqa: E402

        with mock.patch.object(ri_mod.ReceiptIntentStore, "delete", return_value=False):
            rc1, _, err1 = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
        self.assertEqual(rc1, 0, err1)
        self.assertEqual(len(self._intent_files()), 1)

        # Scheduler stops the session (writes stopped:brief:3.1#1)
        f = FakeForge(self.store_path)
        f.set_session(binfo["fq_key"], state="exited")
        rc_st, _, err_st = self._run_cli(
            ["stop", "--action", f"stop:{issue_ref}:3.1#1"],
            cwd=self.home / "roles" / "调度",
        )
        self.assertEqual(rc_st, 0, err_st)
        self.assertIn("stopped:brief:3.1#1", fold_issue(FakeForge(self.store_path).get_issue(issue_ref), "alice").by_key)

        # Re-run `loop receipt` -> MUST delete intent, ZERO POST, ZERO update_issue, ZERO log growth, rc=0, \t已恢复!
        log_before = self.wl_path.read_text(encoding="utf-8")
        comments_before = len(FakeForge(self.store_path).get_issue(issue_ref)["comments"])

        def _strict_readonly_forge(path: str) -> FakeForge:
            live = FakeForge(path)
            live.add_comment = mock.MagicMock(side_effect=AssertionError("cleanup recovery must NOT call add_comment"))  # type: ignore[method-assign]
            live.update_comment = mock.MagicMock(side_effect=AssertionError("cleanup recovery must NOT call update_comment"))  # type: ignore[method-assign]
            live.update_issue = mock.MagicMock(side_effect=AssertionError("cleanup recovery must NOT call update_issue"))  # type: ignore[method-assign]
            return live

        rc2, out2, err2 = self._run_cli(
            ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)],
            cwd=work_dir,
            forge_factory=_strict_readonly_forge,
        )
        self.assertEqual(rc2, 0, f"Priority cleanup after stopped must succeed rc=0, got {rc2}, err={err2}")
        self.assertIn("\t已恢复", out2)
        self.assertNotIn("已存在", out2)
        self.assertEqual(self._intent_files(), [], "Intent file must be deleted")
        self.assertEqual(self.wl_path.read_text(encoding="utf-8"), log_before, "Zero log append on cleanup")
        self.assertEqual(len(FakeForge(self.store_path).get_issue(issue_ref)["comments"]), comments_before)

        # Subsequent call with no intent file -> R5-H1 normal freeze rc=1!
        rc3, _, _ = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
        self.assertEqual(rc3, 1)

    # ------------------------------------------------------------------
    # Config validation: post_settle_seconds >= 300 or >= receipt_resume_grace_seconds -> rc=1 zero writes
    # ------------------------------------------------------------------
    def test_post_settle_seconds_config_validation_rejects_rc1_zero_writes(self) -> None:
        issue_ref, binfo, work_dir = self._setup_stage_session(title="BadConfig", stage="3.1")
        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=0)
        before_cnt = len(FakeForge(self.store_path).get_issue(issue_ref)["comments"])

        for bad_cfg in (
            {"owner": "alice", "repos": ["o/r"], "post_settle_seconds": 300},
            {"owner": "alice", "repos": ["o/r"], "post_settle_seconds": 301},
            {"owner": "alice", "repos": ["o/r"], "post_settle_seconds": 0},
            {"owner": "alice", "repos": ["o/r"], "post_settle_seconds": 120, "receipt_resume_grace_seconds": 120},
            {"owner": "alice", "repos": ["o/r"], "post_settle_seconds": 150, "receipt_resume_grace_seconds": 100},
            {"owner": "alice", "repos": ["o/r"], "receipt_resume_grace_seconds": 0},
        ):
            with self.subTest(bad_cfg=bad_cfg):
                self._write_config(bad_cfg)
                rc, _, err = self._run_cli(
                    ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)],
                    cwd=work_dir,
                )
                self.assertEqual(rc, 1, f"Illegal config {bad_cfg} must fail rc=1, got {rc}")
                self.assertIn("ERROR:", err)
                self.assertEqual(self._intent_files(), [])
                self.assertEqual(len(FakeForge(self.store_path).get_issue(issue_ref)["comments"]), before_cnt)

    # ------------------------------------------------------------------
    # Trailing half-line in write-log.jsonl during receipt settlement & append
    # ------------------------------------------------------------------
    def test_write_log_trailing_half_line_fixture_recovers_cleanly_on_receipt(self) -> None:
        issue_ref, binfo, work_dir = self._setup_stage_session(title="HalfLine", stage="3.1")
        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=1)

        # Append a torn trailing half-line (no trailing newline, incomplete JSON) to write-log.jsonl
        with self.wl_path.open("ab") as fh:
            fh.write(b'{"issue":"o/r#1","comment_id":999,"key":"torn')

        rc, out, err = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
        self.assertEqual(rc, 0, f"Receipt must recover cleanly from trailing half-line, got err={err}")
        self.assertIn("\t新记", out)

        # Verify every line in write-log.jsonl is valid JSON and reconciliation is 100% green
        raw_lines = self.wl_path.read_text(encoding="utf-8").splitlines()
        for ln in raw_lines:
            parsed = json.loads(ln)
            self.assertIsInstance(parsed, dict)
        self.assertEqual(reconcile_issue_write_log(FakeForge(self.store_path).get_issue(issue_ref), "alice", write_log=self.wl), [])

    # ------------------------------------------------------------------
    # Phase 2 PR #20 closure: shlex.quote for spaced filenames + --refs passthrough
    # ------------------------------------------------------------------
    def test_recovery_guidance_quotes_spaces_and_passes_through_refs(self) -> None:
        issue_ref, binfo, work_dir = self._setup_stage_session(title="SpaceRefs", stage="1", with_design=False)
        design_doc = work_dir / "my design doc.md"
        design_doc.write_text(FULL_DESIGN_MD, encoding="utf-8")
        checks_yaml = "\n".join(
            f"  - id: {dw['id'] if isinstance(dw, dict) else f'C{i + 1}'}\n    ok: true\n    evidence: 设计通过"
            for i, dw in enumerate(binfo["done_when"])
        )
        rcpt_md = work_dir / "my receipt file.md"
        rcpt_md.write_text(f"---\nstatus: 完成\nchecks:\n{checks_yaml}\n---\n带空格路径回执\n", encoding="utf-8")

        f = FakeForge(self.store_path)
        f.inject_fault("add_comment", error="auth", match_key="design:v1", message="403 after body update")
        rc, out, err = self._run_cli(
            [
                "receipt",
                "--brief",
                binfo["fq_key"],
                "--file",
                str(rcpt_md),
                "--design-file",
                str(design_doc),
                "--refs",
                "intake",
            ],
            cwd=work_dir,
        )
        self.assertEqual(rc, 4, err)
        payload = json.loads(out)
        recovery = payload["recovery"]
        self.assertIn(shlex.quote(str(rcpt_md)), recovery)
        self.assertIn(shlex.quote(str(design_doc)), recovery)
        self.assertIn("--refs", recovery)
        self.assertIn("intake", recovery)

    # ------------------------------------------------------------------
    # Resend exhaustion: already resent once (resend_of set), still missing -> rc=4, no infinite loop
    # ------------------------------------------------------------------
    def test_resend_exhausted_returns_rc4_without_infinite_resend(self) -> None:
        issue_ref, binfo, work_dir = self._setup_stage_session(title="ResendMax", stage="3.1")
        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=0)

        f = FakeForge(self.store_path)
        f.inject_fault("add_comment", error="network", sent=True, persist_before_raise=False, match_key="receipt:3.1#1")
        rc1, _, _ = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
        self.assertEqual(rc1, 3)

        # Backdate past post_settle_seconds -> first resend ALSO drops without persisting -> rc=3 with resend_of set
        intent_path, intent = self._read_single_intent()
        t1 = (datetime.now(timezone.utc) - timedelta(seconds=150)).isoformat(timespec="seconds")
        intent["items"]["receipt:3.1#1"]["attempted_at"] = t1
        intent_path.write_text(json.dumps(intent, ensure_ascii=False, indent=2), encoding="utf-8")

        f = FakeForge(self.store_path)
        f.inject_fault("add_comment", error="rate_limit", sent=True, persist_before_raise=False, match_key="receipt:3.1#1")
        rc2, _, _ = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
        self.assertEqual(rc2, 3)

        # Backdate again past post_settle_seconds -> already has resend_of -> MUST stop resending and return rc=4!
        _, intent2 = self._read_single_intent()
        self.assertEqual(intent2["items"]["receipt:3.1#1"]["resend_of"], t1)
        t2 = (datetime.now(timezone.utc) - timedelta(seconds=140)).isoformat(timespec="seconds")
        intent2["items"]["receipt:3.1#1"]["attempted_at"] = t2
        intent_path.write_text(json.dumps(intent2, ensure_ascii=False, indent=2), encoding="utf-8")

        post_calls = {"n": 0}

        def _counting(path: str) -> FakeForge:
            live = FakeForge(path)
            orig = live.add_comment

            def _add(*a: Any, **kw: Any) -> dict[str, Any]:
                post_calls["n"] += 1
                return orig(*a, **kw)

            live.add_comment = _add  # type: ignore[method-assign]
            return live

        rc3, out3, err3 = self._run_cli(
            ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)],
            cwd=work_dir,
            forge_factory=_counting,
        )
        self.assertEqual(rc3, 4, f"Second resend exhaustion must return rc=4, got {rc3}, err={err3}")
        self.assertEqual(post_calls["n"], 0, "Exhausted resend must NOT post again")

    # ------------------------------------------------------------------
    # R5-H4 regression & Stage C 403 warning
    # ------------------------------------------------------------------
    def test_r5_h4_late_delivery_single_receipt_and_stage_c_403_warning(self) -> None:
        # 1) R5-H4: session already has stop trigger (上下文过长 patrol) & zero partial writes -> single late=True receipt
        issue_ref, binfo, work_dir = self._setup_stage_session(title="R5H4", stage="3.1")
        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=2)

        f = FakeForge(self.store_path)
        f.set_session(binfo["fq_key"], state="running", context_pct=85, turns=20)
        rc_p, _, err_p = self._run_cli(["patrol", "--issue", issue_ref], cwd=self.home / "roles" / "巡检")
        self.assertEqual(rc_p, 0, err_p)

        rc_l, out_l, err_l = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
        self.assertEqual(rc_l, 0, err_l)
        self.assertEqual(self._intent_files(), [])
        folded = fold_issue(FakeForge(self.store_path).get_issue(issue_ref), "alice")
        att = folded.unit_attempts["3.1"][1]
        self.assertIsNotNone(att.receipt)
        self.assertTrue(att.receipt.get("late"))  # type: ignore[union-attr]
        self.assertEqual(att.reviews, [], "R5-H4 late delivery must write ZERO bundled sub-comments")

        # 2) Stage C derived sync 403 -> rc=0 + WARNING:
        issue2, binfo2, work_dir2 = self._setup_stage_session(title="StageC403", stage="3.1")
        rcpt2 = self._write_stage31_receipt(work_dir2, binfo2, reviews=1)

        def _stage_c_403(path: str) -> FakeForge:
            live = FakeForge(path)
            live.update_issue = mock.MagicMock(side_effect=ForgeAuthError("403 label sync forbidden"))  # type: ignore[method-assign]
            return live

        rc_c, out_c, err_c = self._run_cli(
            ["receipt", "--brief", binfo2["fq_key"], "--file", str(rcpt2)],
            cwd=work_dir2,
            forge_factory=_stage_c_403,
        )
        self.assertEqual(rc_c, 0, err_c)
        self.assertIn("\t新记", out_c)
        self.assertIn("WARNING:", err_c)
        self.assertEqual(self._intent_files(), [])


if __name__ == "__main__":
    unittest.main()
