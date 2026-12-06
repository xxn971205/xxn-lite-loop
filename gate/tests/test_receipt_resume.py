"""Unit & fault-injection tests for Astra B3 4-state `loop receipt` resume engine,
bidirectional write-log synergy, trusted_inflight, and POSIX shlex recovery guidance."""

from __future__ import annotations

import io
import json
import os
import shlex
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop import receipt_intent as ri_mod  # noqa: E402
from xxn_lite_loop.engine import fold_issue  # noqa: E402
from xxn_lite_loop.forge import (  # noqa: E402
    ForgeAuthError,
    ForgeNetworkError,
)
from xxn_lite_loop.schema import parse_comment_record  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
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
        patch_forge: Callable[[FakeForge, ExitStack], None] | None = None,
    ) -> tuple[int, str, str]:
        full_argv = ["--store", str(self.store_path), "--config", str(self.config_path), *argv]
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        prev_cwd = os.getcwd()
        try:
            os.chdir(cwd)
            with ExitStack() as stack:
                stack.enter_context(mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}))
                stack.enter_context(redirect_stdout(out_buf))
                stack.enter_context(redirect_stderr(err_buf))
                if patch_forge is not None:
                    def _factory(path: str) -> FakeForge:
                        live = FakeForge(path)
                        patch_forge(live, stack)
                        return live

                    stack.enter_context(mock.patch("xxn_lite_loop.store.FakeForge", side_effect=_factory))
                rc = loop_mod.main(full_argv)
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def _intent_files(self) -> list[Path]:
        d = self.home / "receipt-intents"
        return sorted(d.glob("*.json")) if d.is_dir() else []

    def _intent_path(self, fq_brief: str) -> Path:
        return self.home / "receipt-intents" / ri_mod._safe_intent_filename(fq_brief)

    def _read_single_intent(self) -> tuple[Path, dict[str, Any]]:
        files = self._intent_files()
        self.assertEqual(len(files), 1, f"Expected 1 intent file, got {files}")
        return files[0], json.loads(files[0].read_text(encoding="utf-8"))

    def _work_dir_for(self, raw_wd: str) -> Path:
        if raw_wd.startswith("~/.xxn-loop"):
            wd = self.home / raw_wd[len("~/.xxn-loop") :].lstrip("/")
        else:
            wd = Path(raw_wd)
        wd.mkdir(parents=True, exist_ok=True)
        return wd

    def _setup_stage_session(
        self,
        *,
        title: str = "B3Demo",
        stage: str = "3.1",
        with_design: bool = True,
        retro: bool = False,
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
            f"review_limit: 3\nretro: {'true' if retro else 'false'}\nconfirm:\n  承接: 关\n  确认开工: 关\n  合并进基线: 关\n  合并主分支: 开\n"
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
        work_dir = self._work_dir_for(binfo["workdir"])
        FakeForge(self.store_path).set_session(binfo["fq_key"], state="running")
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

    def _write_stage1_receipt_and_design(
        self,
        work_dir: Path,
        binfo: dict[str, Any],
        *,
        receipt_name: str = "receipt.md",
        design_name: str = "design.md",
    ) -> tuple[Path, Path]:
        design_doc = work_dir / design_name
        design_doc.write_text(FULL_DESIGN_MD, encoding="utf-8")
        checks_yaml = "\n".join(
            f"  - id: {dw['id'] if isinstance(dw, dict) else f'C{i + 1}'}\n    ok: true\n    evidence: 设计已定稿"
            for i, dw in enumerate(binfo["done_when"])
        )
        rcpt_md = work_dir / receipt_name
        rcpt_md.write_text(f"---\nstatus: 完成\nchecks:\n{checks_yaml}\n---\n阶段 1 完成\n", encoding="utf-8")
        return rcpt_md, design_doc

    def test_fault1_post_drop_response_immediate_readback_confirms_rc0(self) -> None:
        issue_ref, binfo, work_dir = self._setup_stage_session(title="Fault1", stage="3.1")
        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=1)

        FakeForge(self.store_path).inject_fault(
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
        self.assertEqual(self._intent_files(), [])

        fresh = FakeForge(self.store_path).get_issue(issue_ref)
        self.assertEqual(reconcile_issue_write_log(fresh, "alice", write_log=self.wl), [])
        entries = self.wl.load_issue_entries(issue_ref)
        rcpt_entries = [e for e in entries.values() if e.get("key") == "receipt:3.1#1"]
        self.assertEqual(len(rcpt_entries), 1)
        self.assertIn("pre_write_max_comment_id", rcpt_entries[0])
        self.assertIn("semantic_hash", rcpt_entries[0])
        self.assertEqual(rcpt_entries[0].get("brief_key"), binfo["fq_key"])
        self.assertNotIn("已存在", out)

    def test_faults_2_3_4_5_unknown_settle_wait_resend_and_late_duplicate_delivery(self) -> None:
        issue_ref, binfo, work_dir = self._setup_stage_session(title="Fault2345", stage="3.1")
        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=2)

        def _patch_fault2(live: FakeForge, stack: ExitStack) -> None:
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

            stack.enter_context(mock.patch.object(live, "add_comment", side_effect=_add))
            stack.enter_context(mock.patch.object(live, "get_issue", side_effect=_get))

        rc2, _, err2 = self._run_cli(
            ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)],
            cwd=work_dir,
            patch_forge=_patch_fault2,
        )
        self.assertEqual(rc2, 3, f"Fault 2 must exit rc=3, got {rc2}, err={err2}")
        intent_path, intent = self._read_single_intent()
        self.assertEqual(intent["items"]["review:3.1#1-r1"]["state"], "committed")
        self.assertEqual(intent["items"]["review:3.1#1-r2"]["state"], "delivery_unknown")
        self.assertIsNotNone(intent["items"]["review:3.1#1-r2"]["attempted_at"])
        self.assertEqual(intent["items"]["receipt:3.1#1"]["state"], "unsent")

        post_calls = {"n": 0}

        def _patch_count_posts(live: FakeForge, stack: ExitStack) -> None:
            orig_add = live.add_comment

            def _add(*args: Any, **kwargs: Any) -> dict[str, Any]:
                post_calls["n"] += 1
                return orig_add(*args, **kwargs)

            stack.enter_context(mock.patch.object(live, "add_comment", side_effect=_add))

        rc3, _, err3 = self._run_cli(
            ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)],
            cwd=work_dir,
            patch_forge=_patch_count_posts,
        )
        self.assertEqual(rc3, 3, f"Fault 3 within post_settle_seconds must exit rc=3, got {rc3}, err={err3}")
        self.assertEqual(post_calls["n"], 0)

        past_ts = (datetime.now(timezone.utc) - timedelta(seconds=150)).isoformat(timespec="seconds")
        intent["items"]["review:3.1#1-r2"]["attempted_at"] = past_ts
        intent_path.write_text(json.dumps(intent, ensure_ascii=False, indent=2), encoding="utf-8")

        observed_disk_before_post: list[dict[str, Any]] = []

        def _patch_observe_write_ahead(live: FakeForge, stack: ExitStack) -> None:
            orig_add = live.add_comment

            def _add(*args: Any, **kwargs: Any) -> dict[str, Any]:
                body_arg = args[2] if len(args) >= 3 else (args[1] if len(args) >= 2 else "")
                if "review:3.1#1-r2" in str(body_arg) and intent_path.exists():
                    observed_disk_before_post.append(json.loads(intent_path.read_text(encoding="utf-8")))
                return orig_add(*args, **kwargs)

            stack.enter_context(mock.patch.object(live, "add_comment", side_effect=_add))

        rc4, _, err4 = self._run_cli(
            ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)],
            cwd=work_dir,
            patch_forge=_patch_observe_write_ahead,
        )
        self.assertEqual(rc4, 0, f"Fault 4 after post_settle_seconds must converge rc=0, got {rc4}, err={err4}")
        self.assertEqual(self._intent_files(), [])
        self.assertEqual(len(observed_disk_before_post), 1)
        r2_snap = observed_disk_before_post[0]["items"]["review:3.1#1-r2"]
        self.assertEqual(r2_snap["state"], "delivery_unknown")
        self.assertEqual(r2_snap["resend_of"], past_ts)
        self.assertNotEqual(r2_snap["attempted_at"], past_ts)

        entries = self.wl.load_issue_entries(issue_ref)
        r2_entries = [e for e in entries.values() if e.get("key") == "review:3.1#1-r2"]
        self.assertEqual(len(r2_entries), 1)
        self.assertEqual(r2_entries[0].get("resend_of"), past_ts)
        self.assertEqual(r2_entries[0].get("brief_key"), binfo["fq_key"])
        self.assertIsInstance(r2_entries[0].get("pre_write_max_comment_id"), int)
        self.assertTrue(r2_entries[0].get("semantic_hash"))
        r2_pri_cid = r2_entries[0]["comment_id"]

        f = FakeForge(self.store_path)
        pri_comment = next(c for c in f.get_issue(issue_ref)["comments"] if c["id"] == r2_pri_cid)
        dup_body = pri_comment["body"].replace(
            parse_comment_record(pri_comment)["at"],  # type: ignore[index]
            "2026-04-20T00:00:01+00:00",
        )
        dup_cid = f.add_comment(issue_ref, "alice", dup_body)["id"]

        rc_pat, out_pat, err_pat = self._run_cli(["patrol", "--issue", issue_ref], cwd=self.home / "roles" / "巡检")
        self.assertEqual(rc_pat, 0, err_pat)
        self.assertEqual(json.loads(out_pat)["findings"], [])

        entries_after = self.wl.load_issue_entries(issue_ref)
        self.assertTrue(entries_after[dup_cid].get("duplicate_delivery"))
        self.assertEqual(entries_after[dup_cid].get("primary_comment_id"), r2_pri_cid)
        self.assertEqual(entries_after[dup_cid].get("semantic_hash"), comment_semantic_hash(pri_comment))

        rc_nx, out_nx, err_nx = self._run_cli(["next", "--issue", issue_ref], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_nx, 0, err_nx)
        nx_data = json.loads(out_nx)
        self.assertTrue(
            any(a.get("type") == "结束会话" and a.get("local_brief_key") == "brief:3.1#1" for a in nx_data["actions"]),
            f"Expected normal 结束会话 after verified duplicate_delivery, got {nx_data}",
        )

    def test_sent_false_records_not_delivered_and_allows_immediate_resend(self) -> None:
        _, binfo, work_dir = self._setup_stage_session(title="SentFalse", stage="3.1")
        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=1)

        FakeForge(self.store_path).inject_fault(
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

        rc2, _, err2 = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
        self.assertEqual(rc2, 0, err2)
        self.assertEqual(self._intent_files(), [])

    def test_body_update_interrupt_and_write_log_oserror_landed_unlogged_and_sync_recovery(self) -> None:
        issue_ref, binfo, work_dir = self._setup_stage_session(title="BodyResume", stage="1", with_design=False)
        rcpt_md, design_doc = self._write_stage1_receipt_and_design(work_dir, binfo)

        FakeForge(self.store_path).inject_fault("add_comment", error="network", sent=False, match_key="design:v1")
        rc1, _, err1 = self._run_cli(
            ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md), "--design-file", str(design_doc)],
            cwd=work_dir,
        )
        self.assertEqual(rc1, 3, err1)
        self.assertEqual(FakeForge(self.store_path).get_issue(issue_ref)["body"], FULL_DESIGN_MD)

        body_updates = {"n": 0}

        def _patch_track_body_updates(live: FakeForge, stack: ExitStack) -> None:
            orig_upd = live.update_issue

            def _upd(ref: str, **kwargs: Any) -> dict[str, Any]:
                if kwargs.get("body") is not None:
                    body_updates["n"] += 1
                return orig_upd(ref, **kwargs)

            stack.enter_context(mock.patch.object(live, "update_issue", side_effect=_upd))

        rc2, _, err2 = self._run_cli(
            ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md), "--design-file", str(design_doc)],
            cwd=work_dir,
            patch_forge=_patch_track_body_updates,
        )
        self.assertEqual(rc2, 0, err2)
        self.assertEqual(body_updates["n"], 0)

        issue2, binfo2, work_dir2 = self._setup_stage_session(title="LandedUnlogged", stage="3.1")
        rcpt2 = self._write_stage31_receipt(work_dir2, binfo2, reviews=0)
        with mock.patch.object(JsonlWriteLogStore, "append", side_effect=OSError("disk full")):
            rc_u, _, err_u = self._run_cli(
                ["receipt", "--brief", binfo2["fq_key"], "--file", str(rcpt2)],
                cwd=work_dir2,
            )
        self.assertEqual(rc_u, 3, err_u)
        _, intent2 = self._read_single_intent()
        self.assertEqual(intent2["items"]["receipt:3.1#1"]["state"], "landed_unlogged")
        self.assertIsInstance(intent2["items"]["receipt:3.1#1"]["comment_id"], int)
        self.assertIn(f"loop sync --issue {shlex.quote(issue2)}", err_u)

        rc_nx, out_nx, err_nx = self._run_cli(["next", "--issue", issue2], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_nx, 0, err_nx)
        nx_data = json.loads(out_nx)
        self.assertEqual(nx_data["actions"], [])
        self.assertTrue(nx_data["patrol_needed"])
        self.assertFalse(nx_data["idle"])
        self.assertTrue(any(w.get("on") == "会话" and w.get("ref") == binfo2["fq_key"] for w in nx_data["waiting"]))

        rc_pt, out_pt, err_pt = self._run_cli(["patrol", "--issue", issue2], cwd=self.home / "roles" / "巡检")
        self.assertEqual(rc_pt, 0, err_pt)
        self.assertEqual(json.loads(out_pt)["findings"], [])

        rc_sy, _, err_sy = self._run_cli(["sync", "--issue", issue2], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_sy, 0, err_sy)
        self.assertEqual(self._intent_files(), [])
        self.assertEqual(reconcile_issue_write_log(FakeForge(self.store_path).get_issue(issue2), "alice", write_log=self.wl), [])

        issue2b, binfo2b, work_dir2b = self._setup_stage_session(title="LandedUnloggedDirectRetry", stage="3.1")
        rcpt2b = self._write_stage31_receipt(work_dir2b, binfo2b, reviews=1)
        orig_append = JsonlWriteLogStore.append

        def _fail_terminal_append(self_wl: Any, issue_arg: str, comment_arg: dict[str, Any], rec_arg: dict[str, Any], **kw: Any) -> dict[str, Any]:
            if rec_arg.get("key") == "receipt:3.1#1":
                raise OSError("disk full on terminal receipt")
            return orig_append(self_wl, issue_arg, comment_arg, rec_arg, **kw)

        with mock.patch.object(JsonlWriteLogStore, "append", autospec=True, side_effect=_fail_terminal_append):
            rc_ub, _, err_ub = self._run_cli(
                ["receipt", "--brief", binfo2b["fq_key"], "--file", str(rcpt2b)],
                cwd=work_dir2b,
            )
        self.assertEqual(rc_ub, 3, err_ub)
        post_calls_b2 = {"n": 0}

        def _patch_zero_business_posts(live: FakeForge, stack: ExitStack) -> None:
            orig_add = live.add_comment

            def _add(*a: Any, **kw: Any) -> dict[str, Any]:
                body_arg = a[2] if len(a) >= 3 else (a[1] if len(a) >= 2 else "")
                if '"kind":"ledger"' not in str(body_arg) and '"kind": "ledger"' not in str(body_arg):
                    post_calls_b2["n"] += 1
                return orig_add(*a, **kw)

            stack.enter_context(mock.patch.object(live, "add_comment", side_effect=_add))

        rc_retry_b2, out_retry_b2, err_retry_b2 = self._run_cli(
            ["receipt", "--brief", binfo2b["fq_key"], "--file", str(rcpt2b)],
            cwd=work_dir2b,
            patch_forge=_patch_zero_business_posts,
        )
        self.assertEqual(rc_retry_b2, 0, err_retry_b2)
        self.assertIn("\t已恢复", out_retry_b2)
        self.assertEqual(post_calls_b2["n"], 0)
        self.assertEqual(self._intent_files(), [])
        self.assertEqual(reconcile_issue_write_log(FakeForge(self.store_path).get_issue(issue2b), "alice", write_log=self.wl), [])

        _, binfo3, work_dir3 = self._setup_stage_session(title="DoubleOSError", stage="3.1")
        rcpt3 = self._write_stage31_receipt(work_dir3, binfo3, reviews=0)
        orig_save = ri_mod.ReceiptIntentStore.save

        def _fail_on_landed_unlogged_save(self_store: Any, intent_obj: dict[str, Any]) -> Path:
            if (intent_obj.get("items") or {}).get("receipt:3.1#1", {}).get("state") == "landed_unlogged":
                raise OSError("read-only filesystem")
            return orig_save(self_store, intent_obj)

        with (
            mock.patch.object(JsonlWriteLogStore, "append", side_effect=OSError("disk full")),
            mock.patch.object(ri_mod.ReceiptIntentStore, "save", autospec=True, side_effect=_fail_on_landed_unlogged_save),
        ):
            rc_4, out_4, err_4 = self._run_cli(
                ["receipt", "--brief", binfo3["fq_key"], "--file", str(rcpt3)],
                cwd=work_dir3,
            )
        self.assertEqual(rc_4, 4, err_4)
        self.assertEqual(json.loads(out_4)["exit_code"], 4)

    def test_already_logged_cleanup_even_after_stopped_is_pure_zero_post_and_skips_sync(self) -> None:
        issue_ref, binfo, work_dir = self._setup_stage_session(title="CleanupStopped", stage="3.1")
        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=1)

        with mock.patch.object(ri_mod.ReceiptIntentStore, "delete", return_value=False):
            rc1, _, err1 = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
        self.assertEqual(rc1, 0, err1)
        self.assertEqual(len(self._intent_files()), 1)

        FakeForge(self.store_path).set_session(binfo["fq_key"], state="exited")
        rc_st, _, err_st = self._run_cli(
            ["stop", "--action", f"stop:{issue_ref}:3.1#1"],
            cwd=self.home / "roles" / "调度",
        )
        self.assertEqual(rc_st, 0, err_st)
        self.assertIn("stopped:brief:3.1#1", fold_issue(FakeForge(self.store_path).get_issue(issue_ref), "alice").by_key)

        log_before = self.wl_path.read_text(encoding="utf-8")
        comments_before = len(FakeForge(self.store_path).get_issue(issue_ref)["comments"])

        def _patch_strict_readonly(live: FakeForge, stack: ExitStack) -> None:
            stack.enter_context(mock.patch.object(live, "add_comment", side_effect=AssertionError("cleanup must not call add_comment")))
            stack.enter_context(mock.patch.object(live, "update_comment", side_effect=AssertionError("cleanup must not call update_comment")))
            stack.enter_context(mock.patch.object(live, "update_issue", side_effect=AssertionError("cleanup must not call update_issue")))

        rc2, out2, err2 = self._run_cli(
            ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)],
            cwd=work_dir,
            patch_forge=_patch_strict_readonly,
        )
        self.assertEqual(rc2, 0, err2)
        self.assertIn("\t已恢复", out2)
        self.assertNotIn("已存在", out2)
        self.assertEqual(self._intent_files(), [])
        self.assertEqual(self.wl_path.read_text(encoding="utf-8"), log_before)
        self.assertEqual(len(FakeForge(self.store_path).get_issue(issue_ref)["comments"]), comments_before)

        rc3, _, _ = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
        self.assertEqual(rc3, 1)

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
                self.assertEqual(rc, 1)
                self.assertIn("ERROR:", err)
                self.assertEqual(self._intent_files(), [])
                self.assertEqual(len(FakeForge(self.store_path).get_issue(issue_ref)["comments"]), before_cnt)

    def test_write_log_trailing_half_line_fixture_recovers_cleanly_on_receipt(self) -> None:
        issue_ref, binfo, work_dir = self._setup_stage_session(title="HalfLine", stage="3.1")
        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=1)

        with self.wl_path.open("ab") as fh:
            fh.write(b'{"issue":"o/r#1","comment_id":999,"key":"torn')

        rc, out, err = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
        self.assertEqual(rc, 0, err)
        self.assertIn("\t新记", out)

        for ln in self.wl_path.read_text(encoding="utf-8").splitlines():
            self.assertIsInstance(json.loads(ln), dict)
        self.assertEqual(reconcile_issue_write_log(FakeForge(self.store_path).get_issue(issue_ref), "alice", write_log=self.wl), [])

    def test_recovery_guidance_quotes_spaces_and_passes_through_refs(self) -> None:
        _, binfo, work_dir = self._setup_stage_session(title="SpaceRefs", stage="1", with_design=False)
        rcpt_md, design_doc = self._write_stage1_receipt_and_design(
            work_dir, binfo, receipt_name="my receipt file.md", design_name="my design doc.md"
        )

        FakeForge(self.store_path).inject_fault("add_comment", error="auth", match_key="design:v1", message="403 after body update")
        rc, out, err = self._run_cli(
            [
                "receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md),
                "--design-file", str(design_doc), "--refs", "intake",
            ],
            cwd=work_dir,
        )
        self.assertEqual(rc, 4, err)
        recovery = json.loads(out)["recovery"]
        self.assertIn(shlex.quote(str(rcpt_md)), recovery)
        self.assertIn(shlex.quote(str(design_doc)), recovery)
        self.assertIn("--refs", recovery)
        self.assertIn("intake", recovery)

    def test_resend_exhausted_returns_rc4_without_infinite_resend(self) -> None:
        _, binfo, work_dir = self._setup_stage_session(title="ResendMax", stage="3.1")
        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=0)

        FakeForge(self.store_path).inject_fault("add_comment", error="network", sent=True, persist_before_raise=False, match_key="receipt:3.1#1")
        rc1, _, _ = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
        self.assertEqual(rc1, 3)

        intent_path, intent = self._read_single_intent()
        t1 = (datetime.now(timezone.utc) - timedelta(seconds=150)).isoformat(timespec="seconds")
        intent["items"]["receipt:3.1#1"]["attempted_at"] = t1
        intent_path.write_text(json.dumps(intent, ensure_ascii=False, indent=2), encoding="utf-8")

        FakeForge(self.store_path).inject_fault("add_comment", error="rate_limit", sent=True, persist_before_raise=False, match_key="receipt:3.1#1")
        rc2, _, _ = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
        self.assertEqual(rc2, 3)

        _, intent2 = self._read_single_intent()
        self.assertEqual(intent2["items"]["receipt:3.1#1"]["resend_of"], t1)
        t2 = (datetime.now(timezone.utc) - timedelta(seconds=140)).isoformat(timespec="seconds")
        intent2["items"]["receipt:3.1#1"]["attempted_at"] = t2
        intent_path.write_text(json.dumps(intent2, ensure_ascii=False, indent=2), encoding="utf-8")

        post_calls = {"n": 0}

        def _patch_count(live: FakeForge, stack: ExitStack) -> None:
            orig = live.add_comment

            def _add(*a: Any, **kw: Any) -> dict[str, Any]:
                post_calls["n"] += 1
                return orig(*a, **kw)

            stack.enter_context(mock.patch.object(live, "add_comment", side_effect=_add))

        rc3, _, err3 = self._run_cli(
            ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)],
            cwd=work_dir,
            patch_forge=_patch_count,
        )
        self.assertEqual(rc3, 4, err3)
        self.assertEqual(post_calls["n"], 0)

    def test_r5_h4_late_delivery_single_receipt_and_stage_c_403_warning(self) -> None:
        issue_ref, binfo, work_dir = self._setup_stage_session(title="R5H4", stage="3.1")
        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=2)

        FakeForge(self.store_path).set_session(binfo["fq_key"], state="running", context_pct=85, turns=20)
        rc_p, _, err_p = self._run_cli(["patrol", "--issue", issue_ref], cwd=self.home / "roles" / "巡检")
        self.assertEqual(rc_p, 0, err_p)

        rc_l, _, err_l = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
        self.assertEqual(rc_l, 0, err_l)
        self.assertEqual(self._intent_files(), [])
        folded = fold_issue(FakeForge(self.store_path).get_issue(issue_ref), "alice")
        att = folded.unit_attempts["3.1"][1]
        self.assertIsNotNone(att.receipt)
        self.assertTrue(att.receipt.get("late"))  # type: ignore[union-attr]
        self.assertEqual(att.reviews, [])

        _, binfo2, work_dir2 = self._setup_stage_session(title="StageC403", stage="3.1")
        rcpt2 = self._write_stage31_receipt(work_dir2, binfo2, reviews=1)

        def _patch_stage_c_403(live: FakeForge, stack: ExitStack) -> None:
            stack.enter_context(mock.patch.object(live, "update_issue", side_effect=ForgeAuthError("403 label sync forbidden")))

        rc_c, out_c, err_c = self._run_cli(
            ["receipt", "--brief", binfo2["fq_key"], "--file", str(rcpt2)],
            cwd=work_dir2,
            patch_forge=_patch_stage_c_403,
        )
        self.assertEqual(rc_c, 0, err_c)
        self.assertIn("\t新记", out_c)
        self.assertIn("WARNING:", err_c)
        self.assertEqual(self._intent_files(), [])

    def test_r1_e1_body_updated_zero_comments_stop_trigger_aborts_rc4_and_retry_403_keeps_recovery(self) -> None:
        for trigger in ("external_close", "patrol"):
            with self.subTest(trigger=trigger):
                issue_ref, binfo, work_dir = self._setup_stage_session(title=f"R1E1-{trigger}", stage="1", with_design=False)
                rcpt_md, design_doc = self._write_stage1_receipt_and_design(work_dir, binfo)
                FakeForge(self.store_path).inject_fault("add_comment", error="network", sent=False, match_key="design:v1")
                rc1, _, err1 = self._run_cli(
                    ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md), "--design-file", str(design_doc)],
                    cwd=work_dir,
                )
                self.assertEqual(rc1, 3, err1)
                intent_path = self._intent_path(binfo["fq_key"])
                self.assertTrue(json.loads(intent_path.read_text(encoding="utf-8"))["body_updated"])

                if trigger == "external_close":
                    FakeForge(self.store_path).update_issue(issue_ref, state="closed")
                else:
                    FakeForge(self.store_path).set_session(binfo["fq_key"], state="running", context_pct=88, turns=25)
                    rc_pt, _, err_pt = self._run_cli(["patrol", "--issue", issue_ref], cwd=self.home / "roles" / "巡检")
                    self.assertEqual(rc_pt, 0, err_pt)

                pre_comments = len(FakeForge(self.store_path).get_issue(issue_ref)["comments"])
                rc2, out2, err2 = self._run_cli(
                    ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md), "--design-file", str(design_doc)],
                    cwd=work_dir,
                )
                self.assertEqual(rc2, 4, err2)
                self.assertTrue(json.loads(out2)["aborted_by_stop_trigger"])
                self.assertEqual(len(FakeForge(self.store_path).get_issue(issue_ref)["comments"]), pre_comments)
                self.assertTrue(json.loads(intent_path.read_text(encoding="utf-8"))["aborted_by_stop_trigger"])

        _, binfo3, work_dir3 = self._setup_stage_session(title="R1E1-Retry403", stage="1", with_design=False)
        rcpt3, design3 = self._write_stage1_receipt_and_design(
            work_dir3, binfo3, receipt_name="space receipt.md", design_name="space design.md"
        )
        FakeForge(self.store_path).inject_fault("add_comment", error="network", sent=False, match_key="design:v1")
        rc_a, _, err_a = self._run_cli(
            [
                "receipt", "--brief", binfo3["fq_key"], "--file", str(rcpt3),
                "--design-file", str(design3), "--refs", "intake",
            ],
            cwd=work_dir3,
        )
        self.assertEqual(rc_a, 3, err_a)

        FakeForge(self.store_path).inject_fault("add_comment", error="auth", match_key="design:v1", message="403 on retry")
        rc_b, out_b, err_b = self._run_cli(
            [
                "receipt", "--brief", binfo3["fq_key"], "--file", str(rcpt3),
                "--design-file", str(design3), "--refs", "intake",
            ],
            cwd=work_dir3,
        )
        self.assertEqual(rc_b, 4, err_b)
        recovery = json.loads(out_b)["recovery"]
        self.assertIn(shlex.quote(str(rcpt3)), recovery)
        self.assertIn(shlex.quote(str(design3)), recovery)
        self.assertIn("--refs", recovery)
        self.assertIn("intake", recovery)

    def test_r1_e2_committed_voided_or_edited_and_landed_unlogged_missing_reject_rc1_zero_post(self) -> None:
        for mode in ("committed_voided", "committed_edited", "landed_unlogged_missing"):
            with self.subTest(mode=mode):
                issue_ref, binfo, work_dir = self._setup_stage_session(title=f"R1E2-{mode}", stage="3.1")
                rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=2)

                if mode == "landed_unlogged_missing":
                    orig_append = JsonlWriteLogStore.append

                    def _fail_r2_log(self_wl: Any, iss: str, cmt: dict[str, Any], rec: dict[str, Any], **kw: Any) -> dict[str, Any]:
                        if rec.get("key") == "review:3.1#1-r2":
                            raise OSError("disk full on r2")
                        return orig_append(self_wl, iss, cmt, rec, **kw)

                    with mock.patch.object(JsonlWriteLogStore, "append", autospec=True, side_effect=_fail_r2_log):
                        rc1, _, err1 = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
                    self.assertEqual(rc1, 3, err1)
                    intent_path = self._intent_path(binfo["fq_key"])
                    r2_cid = json.loads(intent_path.read_text(encoding="utf-8"))["items"]["review:3.1#1-r2"]["comment_id"]
                    f = FakeForge(self.store_path)
                    repo, num = issue_ref.split("#", 1)
                    comments = f.data["repos"][repo]["issues"][num]["comments"]
                    f.data["repos"][repo]["issues"][num]["comments"] = [c for c in comments if c["id"] != r2_cid]
                    f.save()
                else:
                    FakeForge(self.store_path).inject_fault("add_comment", error="network", sent=False, match_key="review:3.1#1-r2")
                    rc1, _, err1 = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
                    self.assertEqual(rc1, 3, err1)
                    intent_path = self._intent_path(binfo["fq_key"])
                    r1_cid = json.loads(intent_path.read_text(encoding="utf-8"))["items"]["review:3.1#1-r1"]["comment_id"]
                    if mode == "committed_voided":
                        rc_v, _, err_v = self._run_cli(
                            ["void", "--issue", issue_ref, "--comment", str(r1_cid), "--reason", "测试作废已提交子评论"],
                            cwd=self.home / "roles" / "搭档",
                        )
                        self.assertEqual(rc_v, 0, err_v)
                    else:
                        FakeForge(self.store_path).update_comment(issue_ref, r1_cid, "外部编辑删掉了隐藏块")

                posts = {"n": 0}

                def _patch_count(live: FakeForge, stack: ExitStack) -> None:
                    orig = live.add_comment

                    def _add(*a: Any, **kw: Any) -> dict[str, Any]:
                        posts["n"] += 1
                        return orig(*a, **kw)

                    stack.enter_context(mock.patch.object(live, "add_comment", side_effect=_add))

                rc2, _, err2 = self._run_cli(
                    ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)],
                    cwd=work_dir,
                    patch_forge=_patch_count,
                )
                self.assertEqual(rc2, 1, err2)
                self.assertEqual(posts["n"], 0)

    def test_r1_e3_unique_resend_403_stays_delivery_unknown_and_blocks_third_post(self) -> None:
        _, binfo, work_dir = self._setup_stage_session(title="R1E3", stage="3.1")
        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=0)

        FakeForge(self.store_path).inject_fault(
            "add_comment", error="network", sent=True, persist_before_raise=False, match_key="receipt:3.1#1"
        )
        rc1, _, err1 = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
        self.assertEqual(rc1, 3, err1)

        intent_path, intent = self._read_single_intent()
        t1 = (datetime.now(timezone.utc) - timedelta(seconds=150)).isoformat(timespec="seconds")
        intent["items"]["receipt:3.1#1"]["attempted_at"] = t1
        intent_path.write_text(json.dumps(intent, ensure_ascii=False, indent=2), encoding="utf-8")

        FakeForge(self.store_path).inject_fault("add_comment", error="auth", match_key="receipt:3.1#1", message="403 on unique resend")
        rc2, _, err2 = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
        self.assertEqual(rc2, 4, err2)

        _, intent_after_403 = self._read_single_intent()
        item = intent_after_403["items"]["receipt:3.1#1"]
        self.assertEqual(item["state"], "delivery_unknown")
        self.assertEqual(item["resend_of"], t1)

        posts = {"n": 0}

        def _patch_count(live: FakeForge, stack: ExitStack) -> None:
            orig = live.add_comment

            def _add(*a: Any, **kw: Any) -> dict[str, Any]:
                posts["n"] += 1
                return orig(*a, **kw)

            stack.enter_context(mock.patch.object(live, "add_comment", side_effect=_add))

        rc3, _, err3 = self._run_cli(
            ["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)],
            cwd=work_dir,
            patch_forge=_patch_count,
        )
        self.assertEqual(rc3, 4, err3)
        self.assertEqual(posts["n"], 0)

    def test_r1_e4_inflight_zero_subcomment_stop_and_title_change_preserve_semantics(self) -> None:
        issue1, binfo1, work_dir1 = self._setup_stage_session(title="R1E4-Stop", stage="3.1")
        rcpt1 = self._write_stage31_receipt(work_dir1, binfo1, reviews=0)
        FakeForge(self.store_path).inject_fault(
            "add_comment", error="network", sent=True, persist_before_raise=False, match_key="receipt:3.1#1"
        )
        rc1, _, err1 = self._run_cli(["receipt", "--brief", binfo1["fq_key"], "--file", str(rcpt1)], cwd=work_dir1)
        self.assertEqual(rc1, 3, err1)

        intent1_path = self._intent_path(binfo1["fq_key"])
        intent1 = json.loads(intent1_path.read_text(encoding="utf-8"))
        intent1["items"]["receipt:3.1#1"]["attempted_at"] = (datetime.now(timezone.utc) - timedelta(seconds=150)).isoformat(timespec="seconds")
        intent1_path.write_text(json.dumps(intent1, ensure_ascii=False, indent=2), encoding="utf-8")
        FakeForge(self.store_path).update_issue(issue1, state="closed")

        pre_cnt = len(FakeForge(self.store_path).get_issue(issue1)["comments"])
        rc2, out2, err2 = self._run_cli(["receipt", "--brief", binfo1["fq_key"], "--file", str(rcpt1)], cwd=work_dir1)
        self.assertEqual(rc2, 4, err2)
        self.assertTrue(json.loads(out2)["aborted_by_stop_trigger"])
        self.assertEqual(len(FakeForge(self.store_path).get_issue(issue1)["comments"]), pre_cnt)
        self.assertTrue(json.loads(intent1_path.read_text(encoding="utf-8"))["aborted_by_stop_trigger"])

        issue2, binfo2, work_dir2 = self._setup_stage_session(title="R1E4-OldTitle", stage="3.1")
        rcpt2 = self._write_stage31_receipt(work_dir2, binfo2, reviews=0)
        FakeForge(self.store_path).inject_fault(
            "add_comment", error="network", sent=True, persist_before_raise=False, match_key="receipt:3.1#1"
        )
        rc_t1, _, err_t1 = self._run_cli(["receipt", "--brief", binfo2["fq_key"], "--file", str(rcpt2)], cwd=work_dir2)
        self.assertEqual(rc_t1, 3, err_t1)

        intent2_path = self._intent_path(binfo2["fq_key"])
        intent2 = json.loads(intent2_path.read_text(encoding="utf-8"))
        intent2["items"]["receipt:3.1#1"]["attempted_at"] = (datetime.now(timezone.utc) - timedelta(seconds=150)).isoformat(timespec="seconds")
        intent2_path.write_text(json.dumps(intent2, ensure_ascii=False, indent=2), encoding="utf-8")
        f2 = FakeForge(self.store_path)
        repo2, num2 = issue2.split("#", 1)
        f2.data["repos"][repo2]["issues"][num2]["title"] = "R1E4-RenamedTitle"
        f2.save()

        rc_t2, _, err_t2 = self._run_cli(["receipt", "--brief", binfo2["fq_key"], "--file", str(rcpt2)], cwd=work_dir2)
        self.assertEqual(rc_t2, 0, err_t2)
        fresh2 = FakeForge(self.store_path).get_issue(issue2)
        rcpt_c = next(
            c for c in fresh2["comments"]
            if isinstance(parse_comment_record(c), dict) and parse_comment_record(c).get("key") == "receipt:3.1#1"  # type: ignore[union-attr]
        )
        logged2 = self.wl.load_issue_entries(issue2)[rcpt_c["id"]]
        self.assertEqual(logged2["semantic_hash"], comment_semantic_hash(rcpt_c))
        self.assertEqual(reconcile_issue_write_log(fresh2, "alice", write_log=self.wl), [])

    def test_r1_e5_seal_recheck_and_sync_reject_external_body_tamper(self) -> None:
        issue1, binfo1, work_dir1 = self._setup_stage_session(title="R1E5-Seal", stage="1", with_design=False)
        rcpt1, design1 = self._write_stage1_receipt_and_design(work_dir1, binfo1)

        def _patch_tamper_after_design_comment(live: FakeForge, stack: ExitStack) -> None:
            orig_add = live.add_comment

            def _add(ref: str, body: str, *, author: str | None = None, created_at: str | None = None) -> dict[str, Any]:
                res = orig_add(ref, body, author=author, created_at=created_at)
                if "design:v1" in body:
                    live.update_issue(ref, body=FULL_DESIGN_MD + "\n封口前外部私改正文\n")
                return res

            stack.enter_context(mock.patch.object(live, "add_comment", side_effect=_add))

        rc1, out1, err1 = self._run_cli(
            ["receipt", "--brief", binfo1["fq_key"], "--file", str(rcpt1), "--design-file", str(design1)],
            cwd=work_dir1,
            patch_forge=_patch_tamper_after_design_comment,
        )
        self.assertEqual(rc1, 4, err1)
        self.assertTrue(json.loads(out1)["aborted_by_stop_trigger"])
        self.assertNotIn("receipt:1#1", fold_issue(FakeForge(self.store_path).get_issue(issue1), "alice").by_key)

        issue2, binfo2, work_dir2 = self._setup_stage_session(title="R1E5-Sync", stage="1", with_design=False)
        rcpt2, design2 = self._write_stage1_receipt_and_design(work_dir2, binfo2)
        orig_append = JsonlWriteLogStore.append

        def _fail_terminal_log(self_wl: Any, iss: str, cmt: dict[str, Any], rec: dict[str, Any], **kw: Any) -> dict[str, Any]:
            if rec.get("key") == "receipt:1#1":
                raise OSError("disk full on receipt:1#1")
            return orig_append(self_wl, iss, cmt, rec, **kw)

        with mock.patch.object(JsonlWriteLogStore, "append", autospec=True, side_effect=_fail_terminal_log):
            rc_u, _, err_u = self._run_cli(
                ["receipt", "--brief", binfo2["fq_key"], "--file", str(rcpt2), "--design-file", str(design2)],
                cwd=work_dir2,
            )
        self.assertEqual(rc_u, 3, err_u)

        FakeForge(self.store_path).update_issue(issue2, body=FULL_DESIGN_MD + "\n补账前外部私改正文\n")
        rc_sy, _, err_sy = self._run_cli(["sync", "--issue", issue2], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_sy, 0, err_sy)
        self.assertIn("WARNING:", err_sy)
        intent2_path = self._intent_path(binfo2["fq_key"])
        self.assertTrue(intent2_path.exists())
        logged_keys = {e.get("key") for e in self.wl.load_issue_entries(issue2).values()}
        self.assertNotIn("receipt:1#1", logged_keys)

    def test_r1_e6_post_body_get_issue_403_and_sync_post_recovery_label_403(self) -> None:
        _, binfo1, work_dir1 = self._setup_stage_session(title="R1E6-BodyGet", stage="1", with_design=False)
        rcpt1, design1 = self._write_stage1_receipt_and_design(
            work_dir1, binfo1, receipt_name="r e6.md", design_name="d e6.md"
        )

        def _patch_get_403_after_body_update(live: FakeForge, stack: ExitStack) -> None:
            orig_upd = live.update_issue
            orig_get = live.get_issue
            flag = {"body_done": False}

            def _upd(ref: str, **kw: Any) -> dict[str, Any]:
                res = orig_upd(ref, **kw)
                if kw.get("body") is not None:
                    flag["body_done"] = True
                return res

            def _get(ref: str) -> dict[str, Any]:
                if flag["body_done"]:
                    raise ForgeAuthError("403 reading issue right after body update")
                return orig_get(ref)

            stack.enter_context(mock.patch.object(live, "update_issue", side_effect=_upd))
            stack.enter_context(mock.patch.object(live, "get_issue", side_effect=_get))

        rc1, out1, err1 = self._run_cli(
            [
                "receipt", "--brief", binfo1["fq_key"], "--file", str(rcpt1),
                "--design-file", str(design1), "--refs", "intake",
            ],
            cwd=work_dir1,
            patch_forge=_patch_get_403_after_body_update,
        )
        self.assertEqual(rc1, 4, err1)
        recovery = json.loads(out1)["recovery"]
        self.assertIn(shlex.quote(str(rcpt1)), recovery)
        self.assertIn(shlex.quote(str(design1)), recovery)
        self.assertIn("--refs", recovery)

        issue2, binfo2, work_dir2 = self._setup_stage_session(title="R1E6-Sync403", stage="3.1")
        rcpt2 = self._write_stage31_receipt(work_dir2, binfo2, reviews=0)
        with mock.patch.object(JsonlWriteLogStore, "append", side_effect=OSError("disk full")):
            rc_u, _, err_u = self._run_cli(["receipt", "--brief", binfo2["fq_key"], "--file", str(rcpt2)], cwd=work_dir2)
        self.assertEqual(rc_u, 3, err_u)

        def _patch_sync_labels_403(live: FakeForge, stack: ExitStack) -> None:
            stack.enter_context(mock.patch.object(live, "update_issue", side_effect=ForgeAuthError("403 label refresh forbidden")))

        rc_sy, out_sy, err_sy = self._run_cli(
            ["sync", "--issue", issue2],
            cwd=self.home / "roles" / "调度",
            patch_forge=_patch_sync_labels_403,
        )
        self.assertEqual(rc_sy, 0, err_sy)
        self.assertIn("WARNING:", err_sy)
        sy_data = json.loads(out_sy)
        self.assertIn("sync_warning", sy_data)
        self.assertIn(binfo2["fq_key"], sy_data.get("recovered_intents", []))
        self.assertFalse(self._intent_path(binfo2["fq_key"]).exists())
        self.assertEqual(reconcile_issue_write_log(FakeForge(self.store_path).get_issue(issue2), "alice", write_log=self.wl), [])

    def test_r1_e7_readonly_late_duplicate_next_before_patrol_and_normal_close_retro_6_1(self) -> None:
        issue1, binfo1, work_dir1 = self._setup_stage_session(title="R1E7-LateDup", stage="3.1")
        rcpt1 = self._write_stage31_receipt(work_dir1, binfo1, reviews=2)
        rc1, _, err1 = self._run_cli(["receipt", "--brief", binfo1["fq_key"], "--file", str(rcpt1)], cwd=work_dir1)
        self.assertEqual(rc1, 0, err1)

        f = FakeForge(self.store_path)
        r2_pri = next(
            c for c in f.get_issue(issue1)["comments"]
            if isinstance(parse_comment_record(c), dict) and parse_comment_record(c).get("key") == "review:3.1#1-r2"  # type: ignore[union-attr]
        )
        dup_body = r2_pri["body"].replace(parse_comment_record(r2_pri)["at"], "2026-04-20T00:00:09+00:00")  # type: ignore[index]
        f.add_comment(issue1, "alice", dup_body)

        rc_nx, out_nx, err_nx = self._run_cli(["next", "--issue", issue1], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_nx, 0, err_nx)
        nx_data = json.loads(out_nx)
        self.assertFalse(any("corrupt" in str(a.get("key", "")) for a in nx_data["actions"]), nx_data)
        self.assertTrue(
            any(a.get("type") == "结束会话" and a.get("local_brief_key") == "brief:3.1#1" for a in nx_data["actions"]),
            nx_data,
        )

        rc_pt, out_pt, err_pt = self._run_cli(["patrol", "--issue", issue1], cwd=self.home / "roles" / "巡检")
        self.assertEqual(rc_pt, 0, err_pt)
        self.assertEqual(json.loads(out_pt)["findings"], [])

        issue2, binfo2, _ = self._setup_stage_session(title="R1E7-Retro6", stage="3.1", retro=True)
        rc_cl, _, err_cl = self._run_cli(
            ["close", "--issue", issue2, "--result", "暂停", "--reason", "阶段性暂停进入复盘"],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc_cl, 0, err_cl)
        FakeForge(self.store_path).set_session(binfo2["fq_key"], state="exited")
        rc_st, _, err_st = self._run_cli(["stop", "--action", f"stop:{issue2}:3.1#1"], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_st, 0, err_st)
        rc_ci, _, err_ci = self._run_cli(["close", "--action", f"close-step:{issue2}:close_issue"], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_ci, 0, err_ci)
        rc_lr, _, err_lr = self._run_cli(["close", "--action", f"close-step:{issue2}:label_retro"], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_lr, 0, err_lr)

        rc_b6, out_b6, err_b6 = self._run_cli(
            ["brief", "--action", f"open:{issue2}:6#1"],
            cwd=self.home / "roles" / "调度",
        )
        self.assertEqual(rc_b6, 0, err_b6)
        b6 = json.loads(out_b6)
        wd6 = self._work_dir_for(b6["workdir"])
        FakeForge(self.store_path).set_session(b6["fq_key"], state="running")
        rcpt6 = wd6 / "retro_receipt.md"
        checks6 = "\n".join(
            f"  - id: {dw['id'] if isinstance(dw, dict) else f'C{i + 1}'}\n    ok: true\n    evidence: 复盘完成"
            for i, dw in enumerate(b6["done_when"])
        )
        rcpt6.write_text(f"---\nstatus: 完成\nchecks:\n{checks6}\n---\n复盘总结\n", encoding="utf-8")

        def _patch_retro_dual_drop(live: FakeForge, stack: ExitStack) -> None:
            orig_add = live.add_comment
            orig_get = live.get_issue
            state = {"persisted": False}

            def _add(ref: str, body: str, *, author: str | None = None, created_at: str | None = None) -> dict[str, Any]:
                if "receipt:6#1" in body and not state["persisted"]:
                    orig_add(ref, body, author=author, created_at=created_at)
                    state["persisted"] = True
                    raise ForgeNetworkError("response dropped after persisting receipt:6#1", sent=True)
                return orig_add(ref, body, author=author, created_at=created_at)

            def _get(ref: str) -> dict[str, Any]:
                if state["persisted"]:
                    raise ForgeNetworkError("read-back failed for receipt:6#1", sent=None)
                return orig_get(ref)

            stack.enter_context(mock.patch.object(live, "add_comment", side_effect=_add))
            stack.enter_context(mock.patch.object(live, "get_issue", side_effect=_get))

        rc_r6, _, err_r6 = self._run_cli(
            ["receipt", "--brief", b6["fq_key"], "--file", str(rcpt6)],
            cwd=wd6,
            patch_forge=_patch_retro_dual_drop,
        )
        self.assertEqual(rc_r6, 3, err_r6)

        rc_nx6, out_nx6, err_nx6 = self._run_cli(["next", "--issue", issue2], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_nx6, 0, err_nx6)
        nx6 = json.loads(out_nx6)
        self.assertEqual(nx6["actions"], [], nx6)
        self.assertTrue(any(w.get("on") == "会话" and w.get("ref") == b6["fq_key"] for w in nx6["waiting"]), nx6)

        rc_pt6, out_pt6, err_pt6 = self._run_cli(["patrol", "--issue", issue2], cwd=self.home / "roles" / "巡检")
        self.assertEqual(rc_pt6, 0, err_pt6)
        self.assertEqual(json.loads(out_pt6)["findings"], [])

        rc_r6_ok, out_r6_ok, err_r6_ok = self._run_cli(
            ["receipt", "--brief", b6["fq_key"], "--file", str(rcpt6)],
            cwd=wd6,
        )
        self.assertEqual(rc_r6_ok, 0, err_r6_ok)
        self.assertIn("\t已恢复", out_r6_ok)
        self.assertEqual(self._intent_files(), [])
        self.assertEqual(reconcile_issue_write_log(FakeForge(self.store_path).get_issue(issue2), "alice", write_log=self.wl), [])

    def test_r2_repeated_explicit_403_preserves_retry_cmd_and_recovers(self) -> None:
        issue_ref, brief, wd = self._setup_stage_session(title="R2Repeat403", stage="1", with_design=False)
        rcpt_file = wd / "my receipt.md"
        design_file = wd / "my design.md"
        design_file.write_text(FULL_DESIGN_MD + "\n补充细节\n", encoding="utf-8")
        rcpt_file.write_text(
            "---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n阶段 1 完成\n",
            encoding="utf-8",
        )
        argv = [
            "receipt", "--brief", brief["fq_key"], "--file", str(rcpt_file),
            "--design-file", str(design_file), "--refs", "plan:v1",
        ]

        FakeForge(self.store_path).inject_fault("add_comment", error="auth", match_key="design:v1", remaining=2)
        rc1, out1, _ = self._run_cli(argv, cwd=wd)
        self.assertEqual(rc1, 4, out1)
        p1 = json.loads(out1)
        self.assertIn("--refs plan:v1", p1["recovery"])
        self.assertIn(shlex.quote(str(rcpt_file)), p1["recovery"])

        rc2, out2, _ = self._run_cli(argv, cwd=wd)
        self.assertEqual(rc2, 4, out2)
        p2 = json.loads(out2)
        self.assertIn("--refs plan:v1", p2["recovery"])
        self.assertIn(shlex.quote(str(design_file)), p2["recovery"])

        rc3, out3, err3 = self._run_cli(argv, cwd=wd)
        self.assertEqual(rc3, 0, err3)
        self.assertIn("\t新记", out3)
        self.assertEqual(self._intent_files(), [])
        self.assertEqual(reconcile_issue_write_log(FakeForge(self.store_path).get_issue(issue_ref), "alice", write_log=self.wl), [])

    def test_r2_settle_write_log_oserror_reports_newly_confirmed_comment_id(self) -> None:
        issue_ref, brief, wd = self._setup_stage_session(title="R2SettleLogErr", stage="3.1")
        rcpt_file = wd / "rcpt_settle_err.md"
        rcpt_file.write_text(
            "---\nstatus: 完成\nreviews:\n  - round: 1\n    pass: true\n    blocking: 0\n    summary: r1\n"
            "checks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n完成\n",
            encoding="utf-8",
        )

        def _patch_dual_drop(live: FakeForge, stack: ExitStack) -> None:
            orig_add = live.add_comment
            orig_get = live.get_issue
            state = {"dropped": False}

            def _add(ref: str, body: str, *, author: str | None = None, created_at: str | None = None) -> dict[str, Any]:
                if "receipt:3.1#1" in body and not state["dropped"]:
                    orig_add(ref, body, author=author, created_at=created_at)
                    state["dropped"] = True
                    raise ForgeNetworkError("dropped after persist", sent=True)
                return orig_add(ref, body, author=author, created_at=created_at)

            def _get(ref: str) -> dict[str, Any]:
                if state["dropped"]:
                    raise ForgeNetworkError("readback timeout", sent=None)
                return orig_get(ref)

            stack.enter_context(mock.patch.object(live, "add_comment", side_effect=_add))
            stack.enter_context(mock.patch.object(live, "get_issue", side_effect=_get))

        rc1, _, err1 = self._run_cli(["receipt", "--brief", brief["fq_key"], "--file", str(rcpt_file)], cwd=wd, patch_forge=_patch_dual_drop)
        self.assertEqual(rc1, 3, err1)
        rcpt_cid = int(FakeForge(self.store_path).get_issue(issue_ref)["comments"][-1]["id"])

        with mock.patch.object(JsonlWriteLogStore, "append", side_effect=OSError("disk full during settle")):
            rc2, out2, _ = self._run_cli(["receipt", "--brief", brief["fq_key"], "--file", str(rcpt_file)], cwd=wd)
        self.assertEqual(rc2, 3, out2)
        payload = json.loads(out2)
        self.assertIn(rcpt_cid, payload.get("landed_comment_ids", []), payload)

        rc3, out3, err3 = self._run_cli(["receipt", "--brief", brief["fq_key"], "--file", str(rcpt_file)], cwd=wd)
        self.assertEqual(rc3, 0, err3)
        self.assertIn("\t已恢复", out3)

    def test_r2_seal_and_settle_reverify_bound_comments_on_fresh_snapshot(self) -> None:
        issue_ref, brief, wd = self._setup_stage_session(title="R2FreshBound", stage="3.1")
        rcpt_file = wd / "rcpt_two_rev.md"
        rcpt_file.write_text(
            "---\nstatus: 完成\nreviews:\n  - round: 1\n    pass: false\n    blocking: 1\n    summary: r1\n"
            "  - round: 2\n    pass: true\n    blocking: 0\n    summary: r2\n"
            "checks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n完成\n",
            encoding="utf-8",
        )
        FakeForge(self.store_path).inject_fault("add_comment", error="network", sent=False, match_key="review:3.1#1-r2", remaining=1)
        rc1, _, err1 = self._run_cli(["receipt", "--brief", brief["fq_key"], "--file", str(rcpt_file)], cwd=wd)
        self.assertEqual(rc1, 3, err1)
        r1_cid = int(FakeForge(self.store_path).get_issue(issue_ref)["comments"][-1]["id"])

        def _tamper_r1_before_seal(live: FakeForge, stack: ExitStack) -> None:
            orig_add = live.add_comment
            state = {"tampered": False}

            def _add(ref: str, body: str, *, author: str | None = None, created_at: str | None = None) -> dict[str, Any]:
                res = orig_add(ref, body, author=author, created_at=created_at)
                if "review:3.1#1-r2" in body and not state["tampered"]:
                    state["tampered"] = True
                    live.update_comment(ref, r1_cid, "plain edited comment without loop block")
                return res

            stack.enter_context(mock.patch.object(live, "add_comment", side_effect=_add))

        rc2, out2, _ = self._run_cli(["receipt", "--brief", brief["fq_key"], "--file", str(rcpt_file)], cwd=wd, patch_forge=_tamper_r1_before_seal)
        self.assertEqual(rc2, 4, out2)
        comments_after = FakeForge(self.store_path).get_issue(issue_ref)["comments"]
        self.assertFalse(any("receipt:3.1#1" in str(c.get("body", "")) for c in comments_after))

        issue2, brief2, wd2 = self._setup_stage_session(title="R2FreshSettle", stage="3.1")
        rcpt2 = wd2 / "rcpt_settle_tamper.md"
        rcpt2.write_text(
            "---\nstatus: 完成\nreviews:\n  - round: 1\n    pass: true\n    blocking: 0\n    summary: r1\n"
            "checks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n完成\n",
            encoding="utf-8",
        )

        def _drop_terminal(live: FakeForge, stack: ExitStack) -> None:
            orig_add = live.add_comment
            orig_get = live.get_issue
            state = {"dropped": False}

            def _add(ref: str, body: str, *, author: str | None = None, created_at: str | None = None) -> dict[str, Any]:
                if "receipt:3.1#1" in body and not state["dropped"]:
                    orig_add(ref, body, author=author, created_at=created_at)
                    state["dropped"] = True
                    raise ForgeNetworkError("dropped", sent=True)
                return orig_add(ref, body, author=author, created_at=created_at)

            def _get(ref: str) -> dict[str, Any]:
                if state["dropped"]:
                    raise ForgeNetworkError("readback fail", sent=None)
                return orig_get(ref)

            stack.enter_context(mock.patch.object(live, "add_comment", side_effect=_add))
            stack.enter_context(mock.patch.object(live, "get_issue", side_effect=_get))

        rc_d, _, err_d = self._run_cli(["receipt", "--brief", brief2["fq_key"], "--file", str(rcpt2)], cwd=wd2, patch_forge=_drop_terminal)
        self.assertEqual(rc_d, 3, err_d)
        r1_cid2 = next(int(c["id"]) for c in FakeForge(self.store_path).get_issue(issue2)["comments"] if "review:3.1#1-r1" in str(c.get("body", "")))

        def _tamper_on_settle_refresh(live: FakeForge, stack: ExitStack) -> None:
            orig_get = live.get_issue
            state = {"calls": 0}

            def _get(ref: str) -> dict[str, Any]:
                state["calls"] += 1
                if state["calls"] >= 3:
                    live.update_comment(ref, r1_cid2, "tampered during settle refresh")
                return orig_get(ref)

            stack.enter_context(mock.patch.object(live, "get_issue", side_effect=_get))

        rc_s, _, err_s = self._run_cli(["receipt", "--brief", brief2["fq_key"], "--file", str(rcpt2)], cwd=wd2, patch_forge=_tamper_on_settle_refresh)
        self.assertEqual(rc_s, 1, err_s)
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            self.assertIsNotNone(ri_mod.ReceiptIntentStore().load(brief2["fq_key"]))

        rc_sy, out_sy, err_sy = self._run_cli(["sync", "--issue", issue2], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_sy, 0, err_sy)
        self.assertIn("拒绝为在途回执", err_sy)
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            self.assertIsNotNone(ri_mod.ReceiptIntentStore().load(brief2["fq_key"]))
        self.assertNotIn("recovered_intents", json.loads(out_sy))

    def test_r2_entry_and_immediate_readback_403_after_remote_write_return_stage_b_rc4(self) -> None:
        issue_ref, brief, wd = self._setup_stage_session(title="R2StageB403", stage="1", with_design=False)
        rcpt_file = wd / "rcpt_403.md"
        design_file = wd / "design_403.md"
        design_file.write_text(FULL_DESIGN_MD + "\n正文 403\n", encoding="utf-8")
        rcpt_file.write_text(
            "---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n完成\n",
            encoding="utf-8",
        )
        argv = [
            "receipt", "--brief", brief["fq_key"], "--file", str(rcpt_file),
            "--design-file", str(design_file), "--refs", "plan:v1",
        ]

        def _patch_drop_then_403_readback(live: FakeForge, stack: ExitStack) -> None:
            orig_add = live.add_comment
            orig_get = live.get_issue
            state = {"dropped": False}

            def _add(ref: str, body: str, *, author: str | None = None, created_at: str | None = None) -> dict[str, Any]:
                if "design:v1" in body and not state["dropped"]:
                    orig_add(ref, body, author=author, created_at=created_at)
                    state["dropped"] = True
                    raise ForgeNetworkError("response dropped", sent=True)
                return orig_add(ref, body, author=author, created_at=created_at)

            def _get(ref: str) -> dict[str, Any]:
                if state["dropped"]:
                    raise ForgeAuthError("403 forbidden during immediate readback")
                return orig_get(ref)

            stack.enter_context(mock.patch.object(live, "add_comment", side_effect=_add))
            stack.enter_context(mock.patch.object(live, "get_issue", side_effect=_get))

        rc1, out1, _ = self._run_cli(argv, cwd=wd, patch_forge=_patch_drop_then_403_readback)
        self.assertEqual(rc1, 4, out1)
        p1 = json.loads(out1)
        self.assertEqual(p1["stage"], "B")
        self.assertIn("--refs plan:v1", p1["recovery"])

        FakeForge(self.store_path).inject_fault("get_issue", error="auth", match_issue=issue_ref, remaining=1)
        rc2, out2, _ = self._run_cli(argv, cwd=wd)
        self.assertEqual(rc2, 4, out2)
        p2 = json.loads(out2)
        self.assertEqual(p2["stage"], "B")
        self.assertIn("--refs plan:v1", p2["recovery"])

        rc3, out3, err3 = self._run_cli(argv, cwd=wd)
        self.assertEqual(rc3, 0, err3)
        self.assertIn("\t新记", out3)

    def _inject_stage31_r2_verified_duplicate(
        self,
        *,
        title: str,
        with_stage4: bool = False,
        retro: bool = False,
    ) -> tuple[str, dict[str, Any], Path, int, int]:
        """Helper: stage 3.1#1 review r2 dual-drop -> resend -> late identical-semantic duplicate arrives."""
        partner_dir = self.home / "roles" / "搭档"
        sched_dir = self.home / "roles" / "调度"
        intake_md = self.root / f"intake-{title}.md"
        intake_md.write_text("---\nsource: 用户\nrepos:\n  - o/r\n---\n需求正文\n", encoding="utf-8")
        rc, out, err = self._run_cli(["new", "--repo", "o/r", "--title", title, "--file", str(intake_md)], cwd=partner_dir)
        self.assertEqual(rc, 0, err)
        issue_ref = json.loads(out)["issue"]

        d_md = self.root / f"init-design-{title}.md"
        d_md.write_text(FULL_DESIGN_MD, encoding="utf-8")
        rc_d, _, err_d = self._run_cli(["design", "--issue", issue_ref, "--file", str(d_md)], cwd=partner_dir)
        self.assertEqual(rc_d, 0, err_d)

        stages_yaml = '  - id: "3.1"\n    name: 核心交付\n    task: 实现核心功能\n    done_when:\n      - 单测通过\n'
        if with_stage4:
            stages_yaml += '  - id: "4"\n    name: 环境验证\n    task: 验证验收标准\n    done_when:\n      - 验证完成\n'
        plan_md = self.root / f"plan-{title}.md"
        plan_md.write_text(
            "---\nversion: 1\ntier: 定型\ngates:\n  进入阶段交付: 自动\n  进入环境验证: 自动\n"
            f"review_limit: 3\nretro: {'true' if retro else 'false'}\nconfirm:\n  承接: 关\n  确认开工: 关\n  合并进基线: 关\n  合并主分支: 开\n"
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
            ["brief", "--issue", issue_ref, "--stage", "3.1", "--attempt", "1", "--session", "阶段"],
            cwd=sched_dir,
        )
        self.assertEqual(rc_b, 0, err_b)
        binfo = json.loads(out_b)
        work_dir = self._work_dir_for(binfo["workdir"])
        FakeForge(self.store_path).set_session(binfo["fq_key"], state="running")

        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=2)

        def _dual_drop_r2(live: FakeForge, stack: ExitStack) -> None:
            orig_add = live.add_comment
            orig_get = live.get_issue
            state = {"dropped": False}

            def _add(ref: str, body: str, *, author: str | None = None, created_at: str | None = None) -> dict[str, Any]:
                if "review:3.1#1-r2" in body and not state["dropped"]:
                    state["dropped"] = True
                    raise ForgeNetworkError("r2 post timeout", sent=True)
                return orig_add(ref, body, author=author, created_at=created_at)

            def _get(ref: str) -> dict[str, Any]:
                if state["dropped"]:
                    raise ForgeNetworkError("r2 readback timeout", sent=None)
                return orig_get(ref)

            stack.enter_context(mock.patch.object(live, "add_comment", side_effect=_add))
            stack.enter_context(mock.patch.object(live, "get_issue", side_effect=_get))

        rc1, _, err1 = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir, patch_forge=_dual_drop_r2)
        self.assertEqual(rc1, 3, err1)

        intent_path = self._intent_path(binfo["fq_key"])
        intent = json.loads(intent_path.read_text(encoding="utf-8"))
        intent["items"]["review:3.1#1-r2"]["attempted_at"] = (
            datetime.now(timezone.utc) - timedelta(seconds=150)
        ).isoformat(timespec="seconds")
        intent_path.write_text(json.dumps(intent, ensure_ascii=False, indent=2), encoding="utf-8")

        rc2, _, err2 = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
        self.assertEqual(rc2, 0, err2)

        iss_data = FakeForge(self.store_path).get_issue(issue_ref)
        r2_primary = next(
            c
            for c in iss_data["comments"]
            if isinstance(parse_comment_record(c), dict) and parse_comment_record(c)["key"] == "review:3.1#1-r2"  # type: ignore[index]
        )
        r2_rec = parse_comment_record(r2_primary)
        assert isinstance(r2_rec, dict)
        dup_body = r2_primary["body"].replace(r2_rec["at"], "2026-04-20T00:00:05+00:00")
        dup_c = FakeForge(self.store_path).add_comment(issue_ref, "alice", dup_body)
        return issue_ref, binfo, work_dir, int(r2_primary["id"]), int(dup_c["id"])

    def test_pr4b_verified_duplicate_delivery_unblocks_stop_merge_close_and_other_commands(self) -> None:
        sched_dir = self.home / "roles" / "调度"
        patrol_dir = self.home / "roles" / "巡检"
        partner_dir = self.home / "roles" / "搭档"

        issue_ref, binfo, _, primary_cid, dup_cid = self._inject_stage31_r2_verified_duplicate(
            title="PR4B-B2Close", with_stage4=False
        )

        # next must not report A1 corrupt; patrol must classify duplicate_delivery: true
        rc_nx0, out_nx0, err_nx0 = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched_dir)
        self.assertEqual(rc_nx0, 0, err_nx0)
        nx0 = json.loads(out_nx0)
        self.assertFalse(any("corrupt" in str(a.get("key", "")) for a in nx0["actions"]), nx0)
        self.assertTrue(any(a.get("type") == "结束会话" for a in nx0["actions"]), nx0)

        rc_pat, out_pat, err_pat = self._run_cli(["patrol", "--issue", issue_ref], cwd=patrol_dir)
        self.assertEqual(rc_pat, 0, err_pat)
        self.assertEqual(json.loads(out_pat)["findings"], [])
        entries = self.wl.load_issue_entries(issue_ref)
        self.assertTrue(entries[dup_cid].get("duplicate_delivery"))
        self.assertEqual(entries[dup_cid].get("primary_comment_id"), primary_cid)

        # status & where must succeed cleanly with verified late duplicate present
        rc_st, out_st, err_st = self._run_cli(["status", "--issue", issue_ref], cwd=sched_dir)
        self.assertEqual(rc_st, 0, err_st)
        self.assertEqual(json.loads(out_st)[0]["lifecycle"], "在跑")
        rc_wh, out_wh, err_wh = self._run_cli(["where", "--issue", issue_ref], cwd=sched_dir)
        self.assertEqual(rc_wh, 0, err_wh)
        self.assertEqual(json.loads(out_wh)["lifecycle"], "在跑")

        # stop -> auto-confirm merge -> merge -> close(完成) -> close_issue -> label_done
        rc_stop, _, err_stop = self._run_cli(["stop", "--action", f"stop:{issue_ref}:3.1#1"], cwd=sched_dir)
        self.assertEqual(rc_stop, 0, err_stop)

        FakeForge(self.store_path).set_pr(
            issue_ref,
            "3.1#1",
            pr_id="o/r!101",
            repo="o/r",
            head="deadbeef0001",
            required_ci={"build": "pass", "test": "pass"},
        )
        rc_nx1, out_nx1, err_nx1 = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched_dir)
        self.assertEqual(rc_nx1, 0, err_nx1)
        auto_conf = next(a for a in json.loads(out_nx1)["actions"] if a["type"] == "记确认（自动通过）")
        rc_cf, _, err_cf = self._run_cli(["record", "confirm", "--action", auto_conf["key"]], cwd=sched_dir)
        self.assertEqual(rc_cf, 0, err_cf)

        rc_mg, out_mg, err_mg = self._run_cli(["merge", "--action", f"merge:{issue_ref}:3.1#1"], cwd=sched_dir)
        self.assertEqual(rc_mg, 0, err_mg)
        self.assertTrue(json.loads(out_mg)["merged"], out_mg)

        rc_nx2, out_nx2, err_nx2 = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched_dir)
        self.assertEqual(rc_nx2, 0, err_nx2)
        nx2 = json.loads(out_nx2)
        self.assertTrue(any(a["key"] == f"close:{issue_ref}:完成" for a in nx2["actions"]), nx2)

        rc_cl, out_cl, err_cl = self._run_cli(["close", "--action", f"close:{issue_ref}:完成"], cwd=sched_dir)
        self.assertEqual(rc_cl, 0, f"loop close must succeed despite verified duplicate_delivery: {err_cl}")
        self.assertEqual(json.loads(out_cl)["status"], "新记")
        self.assertEqual(json.loads(out_cl)["key"], "close:1")

        rc_cs1, _, err_cs1 = self._run_cli(["close", "--action", f"close-step:{issue_ref}:close_issue"], cwd=sched_dir)
        self.assertEqual(rc_cs1, 0, err_cs1)
        rc_cs2, _, err_cs2 = self._run_cli(["close", "--action", f"close-step:{issue_ref}:label_done"], cwd=sched_dir)
        self.assertEqual(rc_cs2, 0, err_cs2)

        final_iss = FakeForge(self.store_path).get_issue(issue_ref)
        self.assertEqual(final_iss["state"], "closed")
        self.assertIn("loop:已结束", final_iss["labels"])

        # Also verify `loop brief` & `loop record` on a multi-stage issue with verified late duplicate are unblocked
        issue2, binfo2, _, _, dup_cid2 = self._inject_stage31_r2_verified_duplicate(
            title="PR4B-B2BriefRecord", with_stage4=True
        )
        self.assertEqual(self._run_cli(["patrol", "--issue", issue2], cwd=patrol_dir)[0], 0)
        self.assertTrue(self.wl.load_issue_entries(issue2)[dup_cid2].get("duplicate_delivery"))
        self.assertEqual(self._run_cli(["stop", "--action", f"stop:{issue2}:3.1#1"], cwd=sched_dir)[0], 0)
        FakeForge(self.store_path).set_pr(
            issue2,
            "3.1#1",
            pr_id="o/r!102",
            repo="o/r",
            head="deadbeef0002",
            required_ci={"build": "pass", "test": "pass"},
        )
        nx_i2 = json.loads(self._run_cli(["next", "--issue", issue2, "--json"], cwd=sched_dir)[1])
        ac_i2 = next(a for a in nx_i2["actions"] if a["type"] == "记确认（自动通过）")
        self.assertEqual(self._run_cli(["record", "confirm", "--action", ac_i2["key"]], cwd=sched_dir)[0], 0)
        self.assertEqual(self._run_cli(["merge", "--action", f"merge:{issue2}:3.1#1"], cwd=sched_dir)[0], 0)
        rc_b4, out_b4, err_b4 = self._run_cli(["brief", "--action", f"open:{issue2}:4#1"], cwd=sched_dir)
        self.assertEqual(rc_b4, 0, err_b4)
        self.assertEqual(json.loads(out_b4)["key"], "brief:4#1")
        # Partner `loop record run` also succeeds without A1 false-positive
        run_off = self.root / "run-off-pr4b.md"
        run_off.write_text("---\nstate: off\n---\n暂停\n", encoding="utf-8")
        rc_ro, _, err_ro = self._run_cli(["record", "run", "--issue", issue2, "--file", str(run_off)], cwd=partner_dir)
        self.assertEqual(rc_ro, 0, err_ro)

    def test_pr4b_unlogged_or_tampered_duplicate_still_rejected_as_corrupt_rc1(self) -> None:
        sched_dir = self.home / "roles" / "调度"
        partner_dir = self.home / "roles" / "搭档"

        for mode in ("unlogged_no_primary_evidence", "tampered_semantic_body"):
            with self.subTest(mode=mode):
                issue_ref, binfo, work_dir = self._setup_stage_session(title=f"PR4B-Neg-{mode}", stage="3.1")
                # Use single-stage plan? No, remove stage 4 or finish 3.1 + 4; simpler: test close/merge/record directly!
                rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=2)
                rc_r, _, err_r = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
                self.assertEqual(rc_r, 0, err_r)
                self.assertEqual(self._run_cli(["stop", "--action", f"stop:{issue_ref}:3.1#1"], cwd=sched_dir)[0], 0)

                # Set up a genuinely valid PR + merge-confirm BEFORE injecting the bad duplicate,
                # proving `next` emits `merge:<issue>:3.1#1` on clean state and A1 blocks it afterwards.
                FakeForge(self.store_path).set_pr(
                    issue_ref,
                    "3.1#1",
                    pr_id="o/r!199",
                    repo="o/r",
                    head="deadbeef0199",
                    required_ci={"build": "pass", "test": "pass"},
                )
                rc_nx_pre, out_nx_pre, err_nx_pre = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched_dir)
                self.assertEqual(rc_nx_pre, 0, err_nx_pre)
                auto_conf = next(a for a in json.loads(out_nx_pre)["actions"] if a["type"] == "记确认（自动通过）")
                rc_cf, _, err_cf = self._run_cli(["record", "confirm", "--action", auto_conf["key"]], cwd=sched_dir)
                self.assertEqual(rc_cf, 0, err_cf)
                rc_nx_clean, out_nx_clean, err_nx_clean = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched_dir)
                self.assertEqual(rc_nx_clean, 0, err_nx_clean)
                clean_keys = [a["key"] for a in json.loads(out_nx_clean)["actions"]]
                self.assertIn(f"merge:{issue_ref}:3.1#1", clean_keys, out_nx_clean)

                iss_data = FakeForge(self.store_path).get_issue(issue_ref)
                r2_primary = next(
                    c
                    for c in iss_data["comments"]
                    if isinstance(parse_comment_record(c), dict) and parse_comment_record(c)["key"] == "review:3.1#1-r2"  # type: ignore[index]
                )
                r2_rec = parse_comment_record(r2_primary)
                assert isinstance(r2_rec, dict)

                if mode == "unlogged_no_primary_evidence":
                    # Strip semantic_hash / pre_write_max_comment_id from primary write-log entry so it has NO primary evidence
                    lines = [json.loads(ln) for ln in self.wl_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                    for ln in lines:
                        if ln.get("issue") == issue_ref and ln.get("comment_id") == r2_primary["id"]:
                            ln.pop("semantic_hash", None)
                            ln.pop("pre_write_max_comment_id", None)
                            ln.pop("brief_key", None)
                    self.wl_path.write_text("\n".join(json.dumps(ln, ensure_ascii=False) for ln in lines) + "\n", encoding="utf-8")
                    bad_dup_body = r2_primary["body"].replace(r2_rec["at"], "2026-04-20T00:00:05+00:00")
                else:
                    bad_dup_body = r2_primary["body"].replace("第 2 轮评审通过", "被篡改的第 2 轮评审")

                FakeForge(self.store_path).add_comment(issue_ref, "alice", bad_dup_body)

                # A1 corruption must now preempt the previously valid merge action
                rc_nx_bad, out_nx_bad, err_nx_bad = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched_dir)
                self.assertEqual(rc_nx_bad, 0, err_nx_bad)
                bad_keys = [a["key"] for a in json.loads(out_nx_bad)["actions"]]
                self.assertTrue(any("corrupt:" in k for k in bad_keys), out_nx_bad)
                self.assertNotIn(f"merge:{issue_ref}:3.1#1", bad_keys, out_nx_bad)

                # Close(完成) via partner/sched MUST reject rc=1 due to unvoided corrupted record
                rc_cl, _, err_cl = self._run_cli(
                    ["close", "--issue", issue_ref, "--result", "完成", "--reason", "强行完成"],
                    cwd=partner_dir,
                )
                self.assertEqual(rc_cl, 1, err_cl)
                self.assertIn("坏记录", err_cl)

                # loop record close(result=完成) MUST also reject rc=1 due to unvoided corrupted record
                cl_md = self.root / f"close-{mode}.md"
                cl_md.write_text("---\nresult: 完成\nreason: 强行完成\n---\n收尾\n", encoding="utf-8")
                rc_rc, _, err_rc = self._run_cli(
                    ["record", "close", "--issue", issue_ref, "--file", str(cl_md)],
                    cwd=partner_dir,
                )
                self.assertEqual(rc_rc, 1, err_rc)
                self.assertIn("坏记录", err_rc)

                # loop merge MUST NOT merge when an unverified/tampered duplicate causes A1 corruption
                rc_mg, out_mg, err_mg = self._run_cli(["merge", "--action", f"merge:{issue_ref}:3.1#1"], cwd=sched_dir)
                self.assertEqual(rc_mg, 0, err_mg)
                self.assertFalse(json.loads(out_mg)["merged"], out_mg)
                self.assertEqual(json.loads(out_mg)["status"], "已失效", out_mg)
                pr_after = FakeForge(self.store_path).get_pr(issue_ref, "3.1#1")
                self.assertEqual(pr_after["state"], "open", pr_after)

    def test_pr4b_landed_unlogged_waiting_has_single_deduped_session_entry(self) -> None:
        sched_dir = self.home / "roles" / "调度"
        partner_dir = self.home / "roles" / "搭档"
        issue_ref, binfo, work_dir = self._setup_stage_session(title="PR4B-DedupWait", stage="3.1")
        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=0)

        os.chmod(self.wl_path, 0o444)
        try:
            rc1, _, err1 = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)
        finally:
            os.chmod(self.wl_path, 0o644)
        self.assertEqual(rc1, 3, err1)

        # In running lifecycle (在跑): waiting must contain EXACTLY 1 session entry for the inflight brief
        rc_nx, out_nx, err_nx = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched_dir)
        self.assertEqual(rc_nx, 0, err_nx)
        nx = json.loads(out_nx)
        self.assertEqual(nx["actions"], [], nx)
        matching = [w for w in nx["waiting"] if w.get("on") == "会话" and w.get("ref") == binfo["fq_key"]]
        self.assertEqual(len(matching), 1, f"Expected exactly 1 waiting entry for inflight brief, got: {nx['waiting']}")

        # Also check paused lifecycle (未开工/已停)
        run_off = self.root / "run-off-wait.md"
        run_off.write_text("---\nstate: off\n---\n暂停\n", encoding="utf-8")
        self.assertEqual(self._run_cli(["record", "run", "--issue", issue_ref, "--file", str(run_off)], cwd=partner_dir)[0], 0)
        rc_nx_p, out_nx_p, err_nx_p = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched_dir)
        self.assertEqual(rc_nx_p, 0, err_nx_p)
        nx_p = json.loads(out_nx_p)
        matching_p = [w for w in nx_p["waiting"] if w.get("on") == "会话" and w.get("ref") == binfo["fq_key"]]
        self.assertEqual(len(matching_p), 1, f"Expected exactly 1 paused waiting entry, got: {nx_p['waiting']}")

    def test_pr4b_corrupt_interior_write_log_blocks_writes_but_allows_readonly_status_where(self) -> None:
        sched_dir = self.home / "roles" / "调度"
        partner_dir = self.home / "roles" / "搭档"
        issue_ref, _, _ = self._setup_stage_session(title="PR4B-CorruptLog", stage="3.1")
        # Inject an interior corrupted JSONL line followed by a valid line
        orig = self.wl_path.read_text(encoding="utf-8").splitlines()
        self.assertGreaterEqual(len(orig), 2)
        corrupted = [orig[0], "{corrupt-interior-line", *orig[1:]]
        self.wl_path.write_text("\n".join(corrupted) + "\n", encoding="utf-8")

        # Read-only status & where must NOT crash (ignore_corrupt_log=True)
        rc_st, out_st, err_st = self._run_cli(["status", "--issue", issue_ref], cwd=sched_dir)
        self.assertEqual(rc_st, 0, err_st)
        self.assertEqual(json.loads(out_st)[0]["issue"], issue_ref)
        rc_wh, out_wh, err_wh = self._run_cli(["where", "--issue", issue_ref], cwd=sched_dir)
        self.assertEqual(rc_wh, 0, err_wh)
        self.assertEqual(json.loads(out_wh)["issue"], issue_ref)

        # Write command (close / record) MUST strictly fail rc=1 on corrupted interior log (ignore_corrupt_log=False)
        rc_cl, _, err_cl = self._run_cli(
            ["close", "--issue", issue_ref, "--result", "暂停", "--reason", "测试损坏日志拒写"],
            cwd=partner_dir,
        )
        self.assertEqual(rc_cl, 1, err_cl)
        self.assertIn("已损坏", err_cl)

    def test_pr4b_corrupt_write_log_fails_closed_before_mutations_on_close_step_stop_and_pending_merge(self) -> None:
        from xxn_lite_loop.pr_hydration import MergePendingStore, resolve_expected_base_branch

        sched_dir = self.home / "roles" / "调度"
        partner_dir = self.home / "roles" / "搭档"

        def _inject_interior_corruption() -> str:
            raw_text = self.wl_path.read_text(encoding="utf-8")
            lines = raw_text.splitlines()
            self.assertGreaterEqual(len(lines), 2)
            corrupted = [lines[0], "{corrupt-interior-json", *lines[1:]]
            self.wl_path.write_text("\n".join(corrupted) + "\n", encoding="utf-8")
            return raw_text

        # Path 1: `loop stop --action stop:<issue>:3.1#1` MUST fail rc=1 BEFORE terminating host session
        issue1, binfo1, work1 = self._setup_stage_session(title="PR4B-CorruptStop", stage="3.1")
        rcpt1 = self._write_stage31_receipt(work1, binfo1, reviews=0)
        self.assertEqual(self._run_cli(["receipt", "--brief", binfo1["fq_key"], "--file", str(rcpt1)], cwd=work1)[0], 0)
        self.assertTrue(FakeForge(self.store_path).is_session_running_on_host(binfo1["fq_key"]))
        comments_before_stop = len(FakeForge(self.store_path).get_issue(issue1)["comments"])
        backup1 = _inject_interior_corruption()
        try:
            rc_st, _, err_st = self._run_cli(["stop", "--action", f"stop:{issue1}:3.1#1"], cwd=sched_dir)
            self.assertEqual(rc_st, 1, err_st)
            self.assertIn("已损坏", err_st)
            self.assertTrue(
                FakeForge(self.store_path).is_session_running_on_host(binfo1["fq_key"]),
                "Corrupt write-log must fail closed BEFORE terminating the host session",
            )
            self.assertEqual(len(FakeForge(self.store_path).get_issue(issue1)["comments"]), comments_before_stop)
        finally:
            self.wl_path.write_text(backup1, encoding="utf-8")

        # Path 2: `loop close --action close-step:<issue>:close_issue` MUST fail rc=1 BEFORE closing issue remotely
        self.assertEqual(self._run_cli(["stop", "--action", f"stop:{issue1}:3.1#1"], cwd=sched_dir)[0], 0)
        self.assertEqual(
            self._run_cli(["close", "--issue", issue1, "--result", "暂停", "--reason", "准备收尾步骤"], cwd=partner_dir)[0],
            0,
        )
        self.assertEqual(FakeForge(self.store_path).get_issue(issue1)["state"], "open")
        backup2 = _inject_interior_corruption()
        try:
            rc_cs, _, err_cs = self._run_cli(
                ["close", "--action", f"close-step:{issue1}:close_issue"],
                cwd=sched_dir,
            )
            self.assertEqual(rc_cs, 1, err_cs)
            self.assertIn("已损坏", err_cs)
            self.assertEqual(
                FakeForge(self.store_path).get_issue(issue1)["state"],
                "open",
                "Corrupt write-log must fail closed BEFORE close_issue mutates remote issue state",
            )
        finally:
            self.wl_path.write_text(backup2, encoding="utf-8")

        # Path 3: `loop merge --action merge:<issue>:3.1#1` with pending settlement MUST fail rc=1 BEFORE clearing pending
        issue3, binfo3, work3 = self._setup_stage_session(title="PR4B-CorruptPendingMerge", stage="3.1")
        rcpt3 = self._write_stage31_receipt(work3, binfo3, reviews=0)
        self.assertEqual(self._run_cli(["receipt", "--brief", binfo3["fq_key"], "--file", str(rcpt3)], cwd=work3)[0], 0)
        self.assertEqual(self._run_cli(["stop", "--action", f"stop:{issue3}:3.1#1"], cwd=sched_dir)[0], 0)
        forge3 = FakeForge(self.store_path)
        expected_base = resolve_expected_base_branch(forge3.get_issue(issue3))
        forge3.set_pr(
            issue3,
            "3.1#1",
            pr_id="o/r!301",
            repo="o/r",
            head="deadbeef0301",
            base_branch=expected_base,
            state="merged",
            required_ci={"build": "pass", "test": "pass"},
        )
        pending_store = MergePendingStore()
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            pending_store.save(
                issue3,
                "3.1#1",
                unit="3.1",
                attempt=1,
                repo="o/r",
                pr_id="o/r!301",
                expected_head="deadbeef0301",
                expected_base_branch=expected_base,
                status="pending",
                detail="等待平台确认合并",
            )
            self.assertIsNotNone(pending_store.load(issue3, "3.1#1"))
            backup3 = _inject_interior_corruption()
            try:
                rc_mg, _, err_mg = self._run_cli(["merge", "--action", f"merge:{issue3}:3.1#1"], cwd=sched_dir)
                self.assertEqual(rc_mg, 1, err_mg)
                self.assertIn("已损坏", err_mg)
                self.assertIsNotNone(
                    pending_store.load(issue3, "3.1#1"),
                    "Corrupt write-log must fail closed BEFORE pending-merge settlement deletes the pending record",
                )
            finally:
                self.wl_path.write_text(backup3, encoding="utf-8")

            # After restoring a clean write-log, the SAME pending record must settle and be cleared!
            rc_mg_ok, out_mg_ok, err_mg_ok = self._run_cli(["merge", "--action", f"merge:{issue3}:3.1#1"], cwd=sched_dir)
            self.assertEqual(rc_mg_ok, 0, err_mg_ok)
            mg_ok = json.loads(out_mg_ok)
            self.assertTrue(mg_ok.get("settled_from_pending"), mg_ok)
            self.assertIsNone(pending_store.load(issue3, "3.1#1"))

    def test_pr4b_external_forge_same_second_duplicate_and_single_read_consistency(self) -> None:
        from xxn_lite_loop.action_recheck import hydrate_and_fold_issue
        from xxn_lite_loop.pr_hydration import resolve_expected_base_branch
        from xxn_lite_loop.write_log import JsonlWriteLogStore

        sched_dir = self.home / "roles" / "调度"
        patrol_dir = self.home / "roles" / "巡检"
        issue_ref, binfo, work_dir = self._setup_stage_session(title="PR4B-ExtHydrate", stage="3.1")
        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=2)
        self.assertEqual(self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)[0], 0)
        self.assertEqual(self._run_cli(["stop", "--action", f"stop:{issue_ref}:3.1#1"], cwd=sched_dir)[0], 0)

        forge = FakeForge(self.store_path)
        iss = forge.get_issue(issue_ref)
        rcpt_primary = next(
            c
            for c in iss["comments"]
            if isinstance(parse_comment_record(c), dict) and parse_comment_record(c)["key"] == "receipt:3.1#1"  # type: ignore[index]
        )
        rcpt_rec = parse_comment_record(rcpt_primary)
        assert isinstance(rcpt_rec, dict)
        same_second_ts = "2030-04-20T12:00:00Z"
        dup_body = rcpt_primary["body"].replace(rcpt_rec["at"], same_second_ts)
        dup_comment = forge.add_comment(issue_ref, "alice", dup_body)
        # Align comment created_at to the EXACT same second as the merged PR's merged_at
        raw_iss_ref = forge._get_issue_raw(issue_ref)
        for c in raw_iss_ref["comments"]:
            if c["id"] == dup_comment["id"]:
                c["created_at"] = same_second_ts
        forge.save()
        # Classify duplicate_delivery via patrol
        rc_pat, _, err_pat = self._run_cli(["patrol", "--issue", issue_ref], cwd=patrol_dir)
        self.assertEqual(rc_pat, 0, err_pat)

        expected_base = resolve_expected_base_branch(iss)

        class _ExternalMergedForge:
            self_hydrated_prs = False

            def __init__(self, inner: FakeForge) -> None:
                self._inner = inner

            def local_fallback_dir(self) -> Path | None:
                return self._inner.local_fallback_dir()

            def get_issue(self, ref: str) -> dict[str, Any]:
                out = dict(self._inner.get_issue(ref))
                out.pop("prs", None)
                out.pop("merged_prs", None)
                return out

            def get_pr(self, ref: str, ua_key: str, **kwargs: Any) -> dict[str, Any] | None:
                if ua_key == "3.1#1":
                    return {
                        "pr": "o/r!401",
                        "repo": "o/r",
                        "head": "deadbeef0401",
                        "base_branch": expected_base,
                        "state": "merged",
                        "merged": True,
                        "merged_at": same_second_ts,
                    }
                return None

            def find_prs(self, repo: str, **kwargs: Any) -> list[dict[str, Any]]:
                return [
                    {
                        "pr": "o/r!401",
                        "repo": repo,
                        "head": "deadbeef0401",
                        "base_branch": expected_base,
                        "state": "merged",
                        "merged": True,
                        "merged_at": same_second_ts,
                    }
                ]

        class _CountingWriteLog(JsonlWriteLogStore):
            def __init__(self, path: Path, *, fail_first: bool = False) -> None:
                super().__init__(path=path)
                self.read_calls = 0
                self._fail_first = fail_first

            def load_all_entries(self) -> list[dict[str, Any]]:
                self.read_calls += 1
                if self._fail_first and self.read_calls == 1:
                    raise OSError("simulated transient first read failure")
                return super().load_all_entries()

        ext_forge = _ExternalMergedForge(FakeForge(self.store_path))
        raw_issue = ext_forge.get_issue(issue_ref)

        # Case A: Clean read — verified duplicate at exact merged_at second MUST be excluded in both hydration and fold
        # with EXACTLY ONE write-log read.
        wl_clean = _CountingWriteLog(self.wl_path, fail_first=False)
        hydrated_ok, folded_ok = hydrate_and_fold_issue(ext_forge, raw_issue, "alice", write_log=wl_clean)
        self.assertEqual(wl_clean.read_calls, 1)
        self.assertFalse(hydrated_ok["prs"]["3.1#1"].get("merge_order_unknown"), hydrated_ok["prs"]["3.1#1"])
        self.assertIn("3.1#1", hydrated_ok["merged_prs"])
        self.assertEqual(folded_ok.corrupted, [])

        # Case B: Transient OSError on 1st read — single boundary read guarantees PR hydration & command fold
        # observe the EXACT same exclusion set (never disagreeing between hydration and fold).
        wl_flaky = _CountingWriteLog(self.wl_path, fail_first=True)
        hydrated_flaky, folded_flaky = hydrate_and_fold_issue(ext_forge, raw_issue, "alice", write_log=wl_flaky)
        self.assertEqual(wl_flaky.read_calls, 1)
        self.assertTrue(hydrated_flaky["prs"]["3.1#1"].get("merge_order_unknown"), hydrated_flaky["prs"]["3.1#1"])
        self.assertTrue(len(folded_flaky.corrupted) >= 1, "Fold must agree with hydration on the same boundary read")

        # Case C: Batch `cmd_status` over 2 issues reads write-log EXACTLY ONCE
        import argparse
        import io
        from contextlib import redirect_stdout
        from xxn_lite_loop.commands_partner import cmd_status

        self._setup_stage_session(title="PR4B-BatchStatus2", stage="3.1")
        wl_batch = _CountingWriteLog(self.wl_path, fail_first=False)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc_bs = cmd_status(
                argparse.Namespace(issue=None),
                FakeForge(self.store_path),
                self.config,
                write_log=wl_batch,
            )
        self.assertEqual(rc_bs, 0)
        self.assertGreaterEqual(len(json.loads(buf.getvalue())), 2)
        self.assertEqual(wl_batch.read_calls, 1, "Batch cmd_status must read write-log once across all issues")

    def test_pr4b_stop_fail_waiting_has_single_session_and_single_partner_entry(self) -> None:
        sched_dir = self.home / "roles" / "调度"
        issue_ref, binfo, work_dir = self._setup_stage_session(title="PR4B-StopFailWait", stage="3.1")
        rcpt_md = self._write_stage31_receipt(work_dir, binfo, reviews=0)
        self.assertEqual(self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rcpt_md)], cwd=work_dir)[0], 0)

        # Force host termination failure so `loop stop` records a stop-fail bell
        forge = FakeForge(self.store_path)
        forge.set_session(binfo["fq_key"], state="running", stop_fail=True)
        rc_stop, out_stop, err_stop = self._run_cli(["stop", "--action", f"stop:{issue_ref}:3.1#1"], cwd=sched_dir)
        self.assertEqual(rc_stop, 0, err_stop)
        self.assertTrue(json.loads(out_stop).get("stop_fail"), out_stop)

        rc_nx, out_nx, err_nx = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched_dir)
        self.assertEqual(rc_nx, 0, err_nx)
        nx = json.loads(out_nx)
        sess_waits = [w for w in nx["waiting"] if w.get("on") == "会话" and w.get("ref") == binfo["fq_key"]]
        partner_waits = [w for w in nx["waiting"] if w.get("on") == "搭档" and "stop-fail:" in str(w.get("ref", ""))]
        self.assertEqual(len(sess_waits), 1, f"Expected 1 session wait after stop-fail, got: {nx['waiting']}")
        self.assertEqual(len(partner_waits), 1, f"Expected 1 partner wait after stop-fail, got: {nx['waiting']}")

    def test_pr4b_cmd_next_pairs_duplicate_cids_with_retained_list_snapshot(self) -> None:
        import argparse
        import io
        from contextlib import redirect_stdout
        from xxn_lite_loop.commands_partner import cmd_next
        from xxn_lite_loop.write_log import JsonlWriteLogStore

        patrol_dir = self.home / "roles" / "巡检"
        issue_ref, _, _, _, dup_cid = self._inject_stage31_r2_verified_duplicate(
            title="PR4B-NextSnapshotPair", with_stage4=False
        )
        self.assertEqual(self._run_cli(["patrol", "--issue", issue_ref], cwd=patrol_dir)[0], 0)

        base_forge = FakeForge(self.store_path)

        class _DriftingDetailForge:
            """List snapshot still contains verified duplicate `dup_cid`, while subsequent `get_issue` removed it."""

            self_hydrated_prs = True

            def __init__(self, inner: FakeForge, removed_cid: int) -> None:
                self._inner = inner
                self._removed_cid = removed_cid

            def local_fallback_dir(self) -> Path | None:
                return self._inner.local_fallback_dir()

            def list_loop_issues(self, repos: list[str], owner: str, *, include_ended: bool = False) -> list[dict[str, Any]]:
                return self._inner.list_loop_issues(repos, owner, include_ended=include_ended)

            def get_issue(self, ref: str) -> dict[str, Any]:
                iss = dict(self._inner.get_issue(ref))
                iss["comments"] = [c for c in iss["comments"] if c.get("id") != self._removed_cid]
                return iss

            def query_sessions(self) -> Any:
                return self._inner.query_sessions()

        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            with redirect_stdout(buf):
                rc = cmd_next(
                    argparse.Namespace(issue=issue_ref, json=True),
                    _DriftingDetailForge(base_forge, dup_cid),
                    self.config,
                    write_log=JsonlWriteLogStore(path=self.wl_path),
                    host_store=base_forge,
                )
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertFalse(any("corrupt:" in str(a.get("key", "")) for a in out["actions"]), out)
        self.assertTrue(any(a.get("type") == "结束会话" for a in out["actions"]), out)


if __name__ == "__main__":
    unittest.main()
