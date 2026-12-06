from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop import reconcile as reconcile_mod  # noqa: E402
from xxn_lite_loop import write_log as wl_mod  # noqa: E402
from xxn_lite_loop import write_ops as write_ops_mod  # noqa: E402
from xxn_lite_loop.action_recheck import fold_issue_for_command  # noqa: E402
from xxn_lite_loop.engine import default_baseline_branch, evaluate_void_chain, fold_issue  # noqa: E402
from xxn_lite_loop.receipt_intent import ReceiptIntentStore, TrustedInflightInfo, owner_voided_ids  # noqa: E402
from xxn_lite_loop.reconcile import ReconcileReport, commit_pending_duplicates, reconcile_issue  # noqa: E402
from xxn_lite_loop.schema import LOOP_BLOCK_RE, compute_design_hashes, parse_comment_record, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.tooling import evaluate_guard_command  # noqa: E402
from xxn_lite_loop.write_log import (  # noqa: E402
    JsonlWriteLogStore,
    analyze_issue_write_log,
    comment_semantic_hash,
    resolve_trusted_voided_ids,
)
from xxn_lite_loop.write_ops import CommitStageError, MergePendingStore  # noqa: E402

OWNER = "alice"
REPO = "o/r"
DESIGN_MD = """# 双向对账闭环

## 需求目标
完成双向对账闭环与可信 void 共享。

## 范围
### 做
- 修复 write_log 双向比对 3 类绕过
- 新增统一 reconcile_issue 与只读 loop reconcile CLI

### 不做
- 不改动历史 v2 旧脚本

## 验收标准
- AC-1 Attack 1/2/3 与正文私改 100% 检出并阻断 merge/close/patrol

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |
| TE-1 | 双向对账 | 模拟三类篡改并运行对账 | 全部检出并阻断 | 单测 | AC-1 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| S-1 | 双向对账与只读 CLI | 单测全绿 | o/r |

## 涉及仓库
- 主仓：o/r
"""


def _plan_md(
    version: int = 1,
    stages: list[tuple[str, str]] | None = None,
    *,
    confirm_merge: str = "关",
    retro: bool = False,
) -> str:
    stage_rows = stages or [("1", "需求承接"), ("3.1", "阶段交付 1/1")]
    lines = [
        "---",
        f"version: {version}",
        "tier: 直行",
        f"retro: {'true' if retro else 'false'}",
        "gates:",
        "  进入阶段交付: 自动",
        "confirm:",
        "  承接: 关",
        "  需求设计: 关",
        "  测试期望: 关",
        "  确认开工: 关",
        f"  合并进基线: {confirm_merge}",
        "stages:",
    ]
    for sid, name in stage_rows:
        lines.append(f'  - id: "{sid}"')
        lines.append(f'    name: "{name}"')
        lines.append(f'    task: "执行{name}"')
        lines.append("    done_when:")
        lines.append('      - "完成判定 C1"')
    lines.extend(["---", "", f"规划 v{version}"])
    return "\n".join(lines) + "\n"


def _run_md(state: str = "on") -> str:
    return f"---\nstate: {state}\n---\n\nrun={state}\n"


def _receipt_done_md() -> str:
    return (
        "---\n"
        "status: 完成\n"
        "checks:\n"
        '  - id: "C1"\n'
        "    ok: true\n"
        '    evidence: "单元测试全绿"\n'
        "---\n\n"
        "已完成交付\n"
    )


def _make_comment(cid: int, owner: str, rec: dict[str, Any], body_text: str, title: str = "Demo") -> dict[str, Any]:
    return {
        "id": cid,
        "author": owner,
        "body": render_record_comment(title, rec, body_text),
        "url": f"https://fake.git/o/r/issues/1#issuecomment-{cid}",
    }


class TestVoidChainAndTrustedVoid(unittest.TestCase):
    def test_evaluate_void_chain_multi_hop_and_self_void(self) -> None:
        # Single hop: #2 -> #1
        voided_1, at_1 = evaluate_void_chain([(2, 1)])
        self.assertEqual(voided_1, {1})
        self.assertEqual(at_1, {1: 2})

        # Two hops: #2 -> #1, #3 -> #2 => #1 restored, only #2 voided
        voided_2, at_2 = evaluate_void_chain([(2, 1), (3, 2)])
        self.assertEqual(voided_2, {2})
        self.assertEqual(at_2, {2: 3})

        # Three hops: #2 -> #1, #3 -> #2, #4 -> #3 => #3 voided, #2 active again => {1, 3}
        voided_3, at_3 = evaluate_void_chain([(2, 1), (3, 2), (4, 3)])
        self.assertEqual(voided_3, {1, 3})
        self.assertEqual(at_3, {3: 4, 1: 2})

        # Self-void ignored & earliest active void point preserved
        voided_s, at_s = evaluate_void_chain([(2, 2), (3, 1), (5, 1)])
        self.assertEqual(voided_s, {1})
        self.assertEqual(at_s, {1: 3})

    def test_fold_issue_multi_hop_void_restores_original_record(self) -> None:
        rec1 = {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on", "at": "t1"}
        rec2 = {"v": 1, "kind": "void", "key": "void:1", "by": "搭档", "stage": "", "refs": [], "comment": 1, "reason": "误作废", "at": "t2"}
        rec3 = {"v": 1, "kind": "void", "key": "void:2", "by": "搭档", "stage": "", "refs": [], "comment": 2, "reason": "恢复 #1", "at": "t3"}
        rec4 = {"v": 1, "kind": "void", "key": "void:3", "by": "搭档", "stage": "", "refs": [], "comment": 3, "reason": "重作废 #3", "at": "t4"}
        c1 = _make_comment(1, OWNER, rec1, "开工")
        c2 = _make_comment(2, OWNER, rec2, "作废1")
        c3 = _make_comment(3, OWNER, rec3, "作废2")
        c4 = _make_comment(4, OWNER, rec4, "作废3")

        folded_2hop = fold_issue({"ref": "o/r#1", "repo": REPO, "number": 1, "comments": [c1, c2, c3]}, OWNER)
        self.assertEqual(folded_2hop.voided_comment_ids, {2})
        self.assertIn("run:1", folded_2hop.by_key)

        folded_3hop = fold_issue({"ref": "o/r#1", "repo": REPO, "number": 1, "comments": [c1, c2, c3, c4]}, OWNER)
        self.assertEqual(folded_3hop.voided_comment_ids, {1, 3})
        self.assertNotIn("run:1", folded_3hop.by_key)

    def test_resolve_trusted_voided_ids_and_owner_voided_ids(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wl = JsonlWriteLogStore(Path(td) / "write-log.jsonl")
            rec1 = {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on", "at": "t1"}
            forged_void = {"v": 1, "kind": "void", "key": "void:1", "by": "搭档", "stage": "", "refs": [], "comment": 1, "reason": "伪造", "at": "t2"}
            c1 = _make_comment(1, OWNER, rec1, "开工")
            c2 = _make_comment(2, OWNER, forged_void, "伪造作废")
            wl.append("o/r#1", c1, rec1)

            issue = {"ref": "o/r#1", "repo": REPO, "number": 1, "comments": [c1, c2]}
            logged = wl.load_issue_entries("o/r#1")
            trusted_voided, untrusted = resolve_trusted_voided_ids(issue, OWNER, logged, require_logged=True)
            self.assertEqual(trusted_voided, set())
            self.assertEqual(untrusted, {2})
            self.assertEqual(owner_voided_ids(issue, OWNER, logged), set())
            self.assertEqual(owner_voided_ids(issue, OWNER), {1})


class TestReconcileEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / ".xxn-loop"
        for role in ("搭档", "调度", "巡检", "跟进"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / ".fake-forge.json"
        self.config_path = self.root / ".loop-config.json"
        self.config = {"owner": OWNER, "repos": [REPO]}
        self.config_path.write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")
        self.files_dir = self.root / "files"
        self.files_dir.mkdir()
        self._seq = 0
        self.wl = JsonlWriteLogStore(self.home / "write-log.jsonl")
        self.env_patch = mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)})
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self._tmp.cleanup()

    def _write_md(self, name: str, content: str) -> Path:
        self._seq += 1
        p = self.files_dir / f"{self._seq:03d}_{name}.md"
        p.write_text(content, encoding="utf-8")
        return p

    def _run_cli(self, argv: list[str], *, cwd: Path) -> tuple[int, str, str]:
        full_argv = ["--store", str(self.store_path), "--config", str(self.config_path), *argv]
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        prev_cwd = os.getcwd()
        os.chdir(cwd)
        try:
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = loop_mod.main(full_argv)
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue().strip(), err_buf.getvalue().strip()

    def _new_issue(self, title: str = "Demo", *, retro: bool = False, confirm_merge: str = "关") -> str:
        dfile = self._write_md("design", DESIGN_MD)
        rc, out, err = self._run_cli(
            ["new", "--repo", REPO, "--title", title, "--file", str(dfile)],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc, 0, err)
        issue_ref = json.loads(out)["issue"]
        rc, _, err = self._run_cli(
            ["design", "--issue", issue_ref, "--file", str(dfile)],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc, 0, err)
        pfile = self._write_md("plan", _plan_md(retro=retro, confirm_merge=confirm_merge))
        rc, _, err = self._run_cli(
            ["record", "plan", "--issue", issue_ref, "--file", str(pfile)],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc, 0, err)
        rfile = self._write_md("run", _run_md("on"))
        rc, _, err = self._run_cli(
            ["record", "run", "--issue", issue_ref, "--file", str(rfile)],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc, 0, err)
        rfile2 = self._write_md("run2", _run_md("on"))
        rc, _, err = self._run_cli(
            ["record", "run", "--issue", issue_ref, "--file", str(rfile2)],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc, 0, err)
        return issue_ref

    def _advance_to_merge_ready(self, issue_ref: str) -> tuple[dict[str, Any], str]:
        """Advance issue through stage 1 -> stage 3.1 receipt + open PR + auto-confirm so merge action is ready."""
        sched = self.home / "roles" / "调度"
        # Open stage 1
        rc, out, err = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched)
        self.assertEqual(rc, 0, err)
        act1 = next(a for a in json.loads(out)["actions"] if a["type"] == "开会话")
        rc, out, err = self._run_cli(["brief", "--action", act1["key"]], cwd=sched)
        self.assertEqual(rc, 0, err)
        b1 = json.loads(out)
        Path(b1["workdir"]).mkdir(parents=True, exist_ok=True)
        rc, _, err = self._run_cli(
            ["receipt", "--brief", b1["fq_key"], "--file", str(self._write_md("r1", _receipt_done_md()))],
            cwd=Path(b1["workdir"]),
        )
        self.assertEqual(rc, 0, err)
        # Stop stage 1
        rc, out, err = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched)
        stop1 = next(a for a in json.loads(out)["actions"] if a["type"] == "结束会话")
        rc, _, err = self._run_cli(["stop", "--action", stop1["key"]], cwd=sched)
        self.assertEqual(rc, 0, err)
        # Drain any auto-confirm actions before opening stage 3.1
        for _ in range(5):
            rc, out, err = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched)
            self.assertEqual(rc, 0, err)
            acts = json.loads(out)["actions"]
            auto_confs = [a for a in acts if a["type"] == "记确认（自动通过）"]
            if not auto_confs:
                break
            for ac in auto_confs:
                rc, _, err = self._run_cli(["record", "confirm", "--action", ac["key"]], cwd=sched)
                self.assertEqual(rc, 0, err)
        # Open stage 3.1
        rc, out, err = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched)
        self.assertEqual(rc, 0, err)
        act31 = next(a for a in json.loads(out)["actions"] if a["type"] == "开会话")
        rc, out, err = self._run_cli(["brief", "--action", act31["key"]], cwd=sched)
        self.assertEqual(rc, 0, err)
        b31 = json.loads(out)
        Path(b31["workdir"]).mkdir(parents=True, exist_ok=True)
        # Register open PR for 3.1#1
        forge = FakeForge(self.store_path)
        expected_base = default_baseline_branch(forge.get_issue(issue_ref))
        forge.set_pr(
            issue_ref,
            "3.1#1",
            pr_id=f"{REPO}#101",
            head="1111111111111111111111111111111111111111",
            state="open",
            ci="pass",
            repo=REPO,
            base_branch=expected_base,
        )
        # Submit receipt 3.1#1
        rc, _, err = self._run_cli(
            ["receipt", "--brief", b31["fq_key"], "--file", str(self._write_md("r31", _receipt_done_md()))],
            cwd=Path(b31["workdir"]),
        )
        self.assertEqual(rc, 0, err)
        # Stop delivered 3.1#1
        rc, out, err = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched)
        stop31 = next(a for a in json.loads(out)["actions"] if a["type"] == "结束会话")
        rc, _, err = self._run_cli(["stop", "--action", stop31["key"]], cwd=sched)
        self.assertEqual(rc, 0, err)
        # Auto-confirm merge
        rc, out, err = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched)
        self.assertEqual(rc, 0, err)
        ac_act = next(a for a in json.loads(out)["actions"] if a["type"] == "记确认（自动通过）")
        rc, _, err = self._run_cli(["record", "confirm", "--action", ac_act["key"]], cwd=sched)
        self.assertEqual(rc, 0, err)
        # Verify merge action is now ready
        rc, out, err = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched)
        m_act = next(a for a in json.loads(out)["actions"] if a["type"] == "合进基线")
        return b31, m_act["key"]

    def _advance_to_close_ready(self, issue_ref: str) -> str:
        _, merge_key = self._advance_to_merge_ready(issue_ref)
        sched = self.home / "roles" / "调度"
        rc, out, err = self._run_cli(["merge", "--action", merge_key], cwd=sched)
        self.assertEqual(rc, 0, err)
        self.assertTrue(json.loads(out)["merged"], out)
        rc, out, err = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched)
        self.assertEqual(rc, 0, err)
        cl_act = next(a for a in json.loads(out)["actions"] if a["type"] == "记收尾")
        return cl_act["key"]

    def _tamper_issue(self, issue_ref: str, mode: str) -> int | None:
        """Apply Attack 1/2/3, author tamper, or body tamper directly to FakeForge store."""
        forge = FakeForge(self.store_path)
        iss = forge.data["repos"][REPO]["issues"][issue_ref.split("#", 1)[1]]
        target_c = next(
            c
            for c in iss["comments"]
            if isinstance(rec := parse_comment_record(c), dict) and rec.get("kind") == "run"
        )
        cid = int(target_c["id"])
        if mode == "attack1_strip":
            target_c["body"] = LOOP_BLOCK_RE.sub("", target_c["body"]).strip()
            forge.save()
            return cid
        if mode == "attack2_ledger":
            rec = parse_comment_record(target_c)
            assert isinstance(rec, dict)
            rec["kind"] = "ledger"
            target_c["body"] = render_record_comment(iss["title"], rec, "伪装成台账")
            forge.save()
            return cid
        if mode == "attack3_forged_void":
            # Tamper run comment AND inject an unlogged void pointing to it
            target_c["body"] = target_c["body"] + "\n私改内容"
            forge.save()
            forged = {
                "v": 1,
                "kind": "void",
                "key": f"void:{cid}",
                "by": "搭档",
                "stage": "",
                "refs": [],
                "comment": cid,
                "reason": "未入账伪造作废",
                "at": "2026-01-01T00:00:00Z",
            }
            forge.add_comment(issue_ref, OWNER, render_record_comment(iss["title"], forged, "伪造作废"))
            return cid
        if mode == "author_tamper":
            target_c["author"] = "mallory"
            forge.save()
            return cid
        if mode == "body_tamper":
            iss["body"] = iss["body"] + "\n网页私改设计正文"
            forge.save()
            return None
        raise ValueError(mode)

    def test_attacks_1_2_3_author_and_body_detected_by_analyze_reconcile_and_patrol(self) -> None:
        for mode in ("attack1_strip", "attack2_ledger", "attack3_forged_void", "author_tamper", "body_tamper"):
            with self.subTest(mode=mode):
                issue_ref = self._new_issue(f"Detect-{mode}")
                target_cid = self._tamper_issue(issue_ref, mode)
                forge = FakeForge(self.store_path)
                iss = forge.get_issue(issue_ref)
                report = reconcile_issue(iss, OWNER, write_log=self.wl, forge=forge, config=self.config, check_body=True)
                self.assertFalse(report.ok, f"{mode} must fail reconcile_issue")
                if mode == "body_tamper":
                    self.assertEqual(report.checks["body_hash"], "fail")
                    self.assertTrue(any(m.get("category") == "body_hash" and m.get("target") == "body" for m in report.mismatches))
                else:
                    self.assertEqual(report.checks["write_log"], "fail")
                    self.assertTrue(any(m.get("comment_id") == target_cid for m in report.mismatches), report.mismatches)
                    if mode in {"attack1_strip", "attack2_ledger"}:
                        self.assertTrue(
                            any("结构化记录被移除或改写为 ledger" in m["reason"] for m in report.mismatches),
                            report.mismatches,
                        )
                    if mode == "author_tamper":
                        self.assertTrue(any("作者与负责人不符" in m["reason"] for m in report.mismatches), report.mismatches)
                    if mode == "attack3_forged_void":
                        # Both the tampered comment AND the unlogged forged void must be reported!
                        self.assertGreaterEqual(len(report.mismatches), 2, report.mismatches)

                # Patrol must record finding="对账不符"
                rc, out, err = self._run_cli(["patrol", "--issue", issue_ref], cwd=self.home / "roles" / "巡检")
                self.assertEqual(rc, 0, err)
                findings = json.loads(out)["findings"]
                self.assertTrue(any(f["finding"] == "对账不符" for f in findings), findings)

    def test_cmd_merge_blocked_on_attacks_and_body_tamper_and_pending_reentry(self) -> None:
        sched = self.home / "roles" / "调度"
        for mode in ("attack1_strip", "attack2_ledger", "attack3_forged_void", "body_tamper"):
            with self.subTest(mode=mode):
                issue_ref = self._new_issue(f"MergeBlock-{mode}")
                _, merge_key = self._advance_to_merge_ready(issue_ref)
                self._tamper_issue(issue_ref, mode)
                rc, out, err = self._run_cli(["merge", "--action", merge_key], cwd=sched)
                self.assertEqual(rc, 0, err)
                data = json.loads(out)
                self.assertEqual(data["status"], "对账不符", data)
                self.assertFalse(data["merged"])
                self.assertTrue(data["bell_key"].startswith(f"bell:reconcile-mismatch:{issue_ref}:merge:"))
                # PR must NOT be merged
                pr = FakeForge(self.store_path).get_pr(issue_ref, "3.1#1")
                self.assertEqual(pr["state"], "open")

        # Pending 4-tuple re-entry (closed && !merged) must also run reconcile_issue (incl. body tamper)
        issue_p = self._new_issue("MergePendingReentry")
        _, merge_key_p = self._advance_to_merge_ready(issue_p)
        forge = FakeForge(self.store_path)
        expected_base_p = default_baseline_branch(forge.get_issue(issue_p))
        pending_store = MergePendingStore(fallback_dir=self.home)
        pending_store.save(
            issue_p,
            "3.1#1",
            unit="3.1",
            attempt=1,
            repo=REPO,
            pr_id=f"{REPO}#101",
            expected_head="1111111111111111111111111111111111111111",
            expected_base_branch=expected_base_p,
            status="unknown_outcome",
            detail="timeout",
        )
        forge.set_pr(
            issue_p,
            "3.1#1",
            pr_id=f"{REPO}#101",
            head="1111111111111111111111111111111111111111",
            state="closed",
            repo=REPO,
            base_branch=expected_base_p,
        )
        self._tamper_issue(issue_p, "body_tamper")
        rc, out, err = self._run_cli(["merge", "--action", merge_key_p], cwd=sched)
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data["status"], "对账不符", data)
        self.assertFalse(data["merged"])
        # Pending record must NOT be cleared and merge failure record must NOT be written
        self.assertIsNotNone(pending_store.load(issue_p, "3.1#1"))
        folded_p = fold_issue(FakeForge(self.store_path).get_issue(issue_p), OWNER)
        self.assertNotIn("merge:3.1#1:失败", folded_p.by_key)

    def test_cmd_close_record_and_all_close_steps_blocked_on_mismatch(self) -> None:
        sched = self.home / "roles" / "调度"
        partner = self.home / "roles" / "搭档"

        # 1) Close record blocked for scheduler (bell) and partner (ValidationError rc=1)
        issue_rec = self._new_issue("CloseRecordBlock")
        close_key = self._advance_to_close_ready(issue_rec)
        self._tamper_issue(issue_rec, "attack1_strip")
        rc_p, _, err_p = self._run_cli(
            ["close", "--issue", issue_rec, "--result", "完成", "--reason", "尝试完成"],
            cwd=partner,
        )
        self.assertEqual(rc_p, 1)
        self.assertIn("对账不符", err_p)
        rc_s, out_s, err_s = self._run_cli(["close", "--action", close_key], cwd=sched)
        self.assertEqual(rc_s, 0, err_s)
        ds = json.loads(out_s)
        self.assertEqual(ds["status"], "对账不符")
        self.assertFalse(ds["closed"])
        self.assertTrue(ds["bell_key"].startswith(f"bell:reconcile-mismatch:{issue_rec}:close:"))
        self.assertIsNone(fold_issue(FakeForge(self.store_path).get_issue(issue_rec), OWNER).close)

        # 2) close-step:close_issue blocked on body tamper -> issue stays open!
        issue_step1 = self._new_issue("CloseStepIssueBlock", retro=False)
        cl_key1 = self._advance_to_close_ready(issue_step1)
        rc, _, err = self._run_cli(["close", "--action", cl_key1], cwd=sched)
        self.assertEqual(rc, 0, err)
        self._tamper_issue(issue_step1, "body_tamper")
        rc, out, err = self._run_cli(["close", "--action", f"close-step:{issue_step1}:close_issue"], cwd=sched)
        self.assertEqual(rc, 0, err)
        d1 = json.loads(out)
        self.assertEqual(d1["status"], "对账不符")
        self.assertFalse(d1["closed"])
        self.assertEqual(d1["step"], "close_issue")
        self.assertTrue(d1["bell_key"].startswith(f"bell:reconcile-mismatch:{issue_step1}:close-step:close_issue:"))
        self.assertEqual(FakeForge(self.store_path).get_issue(issue_step1)["state"], "open")

        # 3) close-step:label_done blocked on Attack 2 -> loop:已结束 NOT added!
        issue_step2 = self._new_issue("CloseStepLabelDoneBlock", retro=False)
        cl_key2 = self._advance_to_close_ready(issue_step2)
        rc, _, err = self._run_cli(["close", "--action", cl_key2], cwd=sched)
        self.assertEqual(rc, 0, err)
        rc, _, err = self._run_cli(["close", "--action", f"close-step:{issue_step2}:close_issue"], cwd=sched)
        self.assertEqual(rc, 0, err)
        self._tamper_issue(issue_step2, "attack2_ledger")
        rc, out, err = self._run_cli(["close", "--action", f"close-step:{issue_step2}:label_done"], cwd=sched)
        self.assertEqual(rc, 0, err)
        d2 = json.loads(out)
        self.assertEqual(d2["status"], "对账不符")
        self.assertFalse(d2["closed"])
        self.assertEqual(d2["step"], "label_done")
        self.assertTrue(d2["bell_key"].startswith(f"bell:reconcile-mismatch:{issue_step2}:close-step:label_done:"))
        self.assertNotIn("loop:已结束", FakeForge(self.store_path).get_issue(issue_step2)["labels"])

        # 4) close-step:label_retro blocked on Attack 3 -> loop:待复盘 NOT added!
        issue_step3 = self._new_issue("CloseStepLabelRetroBlock", retro=True)
        cl_key3 = self._advance_to_close_ready(issue_step3)
        rc, _, err = self._run_cli(["close", "--action", cl_key3], cwd=sched)
        self.assertEqual(rc, 0, err)
        rc, _, err = self._run_cli(["close", "--action", f"close-step:{issue_step3}:close_issue"], cwd=sched)
        self.assertEqual(rc, 0, err)
        self._tamper_issue(issue_step3, "attack3_forged_void")
        rc, out, err = self._run_cli(["close", "--action", f"close-step:{issue_step3}:label_retro"], cwd=sched)
        self.assertEqual(rc, 0, err)
        d3 = json.loads(out)
        self.assertEqual(d3["status"], "对账不符")
        self.assertFalse(d3["closed"])
        self.assertEqual(d3["step"], "label_retro")
        self.assertTrue(d3["bell_key"].startswith(f"bell:reconcile-mismatch:{issue_step3}:close-step:label_retro:"))
        self.assertNotIn("loop:待复盘", FakeForge(self.store_path).get_issue(issue_step3)["labels"])

    def test_inflight_exemption_narrowed_never_exempts_digest_mismatch_or_tamper(self) -> None:
        issue_ref = self._new_issue("InflightNarrow")
        forge = FakeForge(self.store_path)
        iss = forge.get_issue(issue_ref)
        run_c = next(
            c
            for c in iss["comments"]
            if isinstance(rec := parse_comment_record(c), dict) and rec.get("kind") == "run"
        )
        run_cid = int(run_c["id"])
        # Tamper logged run comment body (digest mismatch)
        iss_raw = forge.data["repos"][REPO]["issues"][issue_ref.split("#", 1)[1]]
        for c in iss_raw["comments"]:
            if c["id"] == run_cid:
                c["body"] += "\ntampered"
        # Also add an unlogged comment that simulates a valid unlogged in-flight item
        unlogged_rec = {
            "v": 1,
            "kind": "review",
            "key": "review:3.1#1-r1",
            "by": "阶段",
            "stage": "3.1",
            "attempt": 1,
            "round": 1,
            "result": "通过",
            "refs": ["brief:3.1#1"],
            "at": "2026-01-01T00:00:00Z",
        }
        unlogged_c = forge.add_comment(issue_ref, OWNER, render_record_comment("InflightNarrow", unlogged_rec, "评审"))
        unlogged_cid = int(unlogged_c["id"])
        forge.save()

        intent_store = ReceiptIntentStore(fallback_dir=self.home)
        fake_inf = TrustedInflightInfo(
            reconcile_cids={run_cid, unlogged_cid},
            tampered_cids=set(),
        )
        with mock.patch.object(reconcile_mod, "evaluate_trusted_inflight", return_value=fake_inf):
            report = reconcile_issue(
                FakeForge(self.store_path).get_issue(issue_ref),
                OWNER,
                write_log=self.wl,
                forge=forge,
                config=self.config,
                intent_store=intent_store,
                check_body=True,
            )
        # Valid unlogged in-flight item IS exempted; tampered logged comment is NOT exempted!
        self.assertFalse(report.ok)
        bad_cids = {m.get("comment_id") for m in report.mismatches}
        self.assertIn(run_cid, bad_cids)
        self.assertNotIn(unlogged_cid, bad_cids)

        # Even an unlogged comment in tampered_cids is NEVER exempted
        fake_inf_tampered = TrustedInflightInfo(
            reconcile_cids={unlogged_cid},
            tampered_cids={unlogged_cid},
        )
        with mock.patch.object(reconcile_mod, "evaluate_trusted_inflight", return_value=fake_inf_tampered):
            report_t = reconcile_issue(
                FakeForge(self.store_path).get_issue(issue_ref),
                OWNER,
                write_log=self.wl,
                forge=forge,
                config=self.config,
                intent_store=intent_store,
                check_body=True,
            )
        self.assertTrue(any(m.get("comment_id") == unlogged_cid for m in report_t.mismatches), report_t.mismatches)

    def test_forged_void_recovery_and_r4_i3_void_unlogged_comment(self) -> None:
        partner = self.home / "roles" / "搭档"
        issue_ref = self._new_issue("VoidRecovery")
        forge = FakeForge(self.store_path)
        iss = forge.get_issue(issue_ref)
        run_c = next(
            c
            for c in iss["comments"]
            if isinstance(rec := parse_comment_record(c), dict) and rec.get("kind") == "run"
        )
        run_cid = int(run_c["id"])

        # Inject unlogged forged void (#2) pointing to normal logged run (#1)
        forged = {
            "v": 1,
            "kind": "void",
            "key": f"void:{run_cid}",
            "by": "搭档",
            "stage": "",
            "refs": [],
            "comment": run_cid,
            "reason": "伪造作废",
            "at": "2026-01-01T00:00:00Z",
        }
        forged_c = forge.add_comment(issue_ref, OWNER, render_record_comment("VoidRecovery", forged, "伪造"))
        forged_cid = int(forged_c["id"])

        # Before recovery: fold_issue_for_command excludes untrusted forged void (run:1 stays active)
        fresh = FakeForge(self.store_path).get_issue(issue_ref)
        folded_cmd = fold_issue_for_command(fresh, OWNER, write_log=self.wl)
        self.assertIn("run:1", folded_cmd.by_key)
        rep_before = reconcile_issue(fresh, OWNER, write_log=self.wl, config=self.config)
        self.assertFalse(rep_before.ok)
        self.assertTrue(any(m.get("comment_id") == forged_cid for m in rep_before.mismatches))

        # Partner runs `loop void --comment <forged_cid>` -> writes logged #3
        rc, _, err = self._run_cli(
            ["void", "--issue", issue_ref, "--comment", str(forged_cid), "--reason", "清除伪造作废"],
            cwd=partner,
        )
        self.assertEqual(rc, 0, err)
        after = FakeForge(self.store_path).get_issue(issue_ref)
        # Both plain fold_issue and reconcile_issue agree: #1 is restored and zero mismatches!
        folded_plain = fold_issue(after, OWNER)
        self.assertIn("run:1", folded_plain.by_key)
        self.assertNotIn(run_cid, folded_plain.voided_comment_ids)
        self.assertIn(forged_cid, folded_plain.voided_comment_ids)
        rep_after = reconcile_issue(after, OWNER, write_log=self.wl, config=self.config)
        self.assertTrue(rep_after.ok, rep_after.mismatches)

        # R4-I3: Partner voids an unlogged bad comment -> reconcile passes!
        bad_c = FakeForge(self.store_path).add_comment(
            issue_ref,
            OWNER,
            "**【Loop】坏记录**\n\n<!-- loop:v1\n{broken json\n-->",
        )
        bad_cid = int(bad_c["id"])
        self.assertFalse(reconcile_issue(FakeForge(self.store_path).get_issue(issue_ref), OWNER, write_log=self.wl).ok)
        rc, _, err = self._run_cli(
            ["void", "--issue", issue_ref, "--comment", str(bad_cid), "--reason", "R4-I3 作废未入账坏评论"],
            cwd=partner,
        )
        self.assertEqual(rc, 0, err)
        rep_r4 = reconcile_issue(FakeForge(self.store_path).get_issue(issue_ref), OWNER, write_log=self.wl)
        self.assertTrue(rep_r4.ok, rep_r4.mismatches)

    def _inject_late_duplicate_for_issue(self, issue_ref: str, *, round_num: int = 1) -> tuple[int, int]:
        """Log a primary review with B3 metadata, then add an unlogged late duplicate comment on platform."""
        forge = FakeForge(self.store_path)
        iss = forge.get_issue(issue_ref)
        pre_max = max(c["id"] for c in iss["comments"])
        base_rec = {
            "v": 1,
            "kind": "review",
            "key": f"review:3.1#1-r{round_num}",
            "by": "阶段",
            "stage": "3.1",
            "attempt": 1,
            "round": round_num,
            "result": "通过",
            "refs": ["brief:3.1#1"],
        }
        pri_rec = {**base_rec, "at": "2026-01-01T00:02:00Z"}
        dup_rec = {**base_rec, "at": "2026-01-01T00:00:10Z"}
        pri_c = forge.add_comment(issue_ref, OWNER, render_record_comment(iss["title"], pri_rec, "评审通过"))
        sem_hash = comment_semantic_hash(pri_c)
        assert sem_hash is not None
        self.wl.append(
            issue_ref,
            pri_c,
            pri_rec,
            extra={
                "semantic_hash": sem_hash,
                "pre_write_max_comment_id": pre_max,
                "brief_key": f"{issue_ref}:brief:3.1#1",
            },
        )
        dup_c = forge.add_comment(issue_ref, OWNER, render_record_comment(iss["title"], dup_rec, "评审通过"))
        return int(pri_c["id"]), int(dup_c["id"])

    def test_loop_reconcile_cli_readonly_zero_writes_closed_issue_and_guard_allow(self) -> None:
        issue_ref = self._new_issue("CliReconcile")
        _, dup_cid = self._inject_late_duplicate_for_issue(issue_ref)

        wl_before = self.wl.path.read_bytes()
        store_before = self.store_path.read_bytes()

        # 1) Consistent issue with pending duplicate: rc=0, pending_duplicates listed, ZERO disk mutations!
        rc, out, err = self._run_cli(["reconcile", "--issue", issue_ref], cwd=self.home / "roles" / "跟进")
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["issues"]), 1)
        rep = payload["issues"][0]
        self.assertEqual(rep["issue"], issue_ref)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["checks"]["write_log"], "pass")
        self.assertEqual(rep["checks"]["body_hash"], "pass")
        self.assertEqual(rep["checks"]["host_contradiction"], "skipped")
        self.assertEqual(rep["checks"]["baseline_commits"], "skipped")
        self.assertEqual(rep["checks"]["worktrees"], "skipped")
        self.assertEqual([d["comment_id"] for d in rep["pending_duplicates"]], [dup_cid])
        self.assertEqual(self.wl.path.read_bytes(), wl_before, "loop reconcile must NOT write write-log.jsonl")
        self.assertEqual(self.store_path.read_bytes(), store_before, "loop reconcile must NOT write forge store")

        # 2) Guard allows `loop reconcile` from read-only roles (e.g., 跟进)
        allowed, reason, _ = evaluate_guard_command(f"loop reconcile --issue {issue_ref}", "跟进")
        self.assertTrue(allowed, reason)
        rc_g, _, err_g = self._run_cli(
            ["guard", "--", "loop", "reconcile", "--issue", issue_ref],
            cwd=self.home / "roles" / "跟进",
        )
        self.assertEqual(rc_g, 0, err_g)

        # 3) Explicit --issue on a closed/loop:已结束 owned issue is still checked
        forge = FakeForge(self.store_path)
        forge.update_issue(issue_ref, state="closed", labels=["loop", "loop:已结束"])
        rc_cl, out_cl, err_cl = self._run_cli(["reconcile", "--issue", issue_ref], cwd=self.home / "roles" / "搭档")
        self.assertEqual(rc_cl, 0, err_cl)
        self.assertEqual(len(json.loads(out_cl)["issues"]), 1)

        # 4) Mismatch returns rc=1 with ok=False and STILL zero writes!
        self._tamper_issue(issue_ref, "body_tamper")
        wl_before_2 = self.wl.path.read_bytes()
        store_before_2 = self.store_path.read_bytes()
        rc_bad, out_bad, _ = self._run_cli(["reconcile", "--issue", issue_ref], cwd=self.home / "roles" / "搭档")
        self.assertEqual(rc_bad, 1)
        bad_payload = json.loads(out_bad)
        self.assertFalse(bad_payload["ok"])
        self.assertEqual(bad_payload["issues"][0]["checks"]["body_hash"], "fail")
        self.assertEqual(self.wl.path.read_bytes(), wl_before_2)
        self.assertEqual(self.store_path.read_bytes(), store_before_2)

    def test_patrol_commits_pending_duplicate_when_ok_and_skips_when_mismatch(self) -> None:
        patrol_cwd = self.home / "roles" / "巡检"
        # Case 1: Clean issue with late duplicate -> patrol commits duplicate_delivery
        iss_ok = self._new_issue("PatrolDupOk")
        pri_cid, dup_cid = self._inject_late_duplicate_for_issue(iss_ok)
        rc, out, err = self._run_cli(["patrol", "--issue", iss_ok], cwd=patrol_cwd)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["findings"], [])
        entries_ok = self.wl.load_issue_entries(iss_ok)
        self.assertTrue(entries_ok[dup_cid].get("duplicate_delivery"))
        self.assertEqual(entries_ok[dup_cid].get("primary_comment_id"), pri_cid)

        # Case 2: Issue with late duplicate AND unrelated body tamper -> patrol MUST NOT write dirty duplicate!
        iss_bad = self._new_issue("PatrolDupDirty")
        _, dup_cid_bad = self._inject_late_duplicate_for_issue(iss_bad)
        self._tamper_issue(iss_bad, "body_tamper")
        rc, out, err = self._run_cli(["patrol", "--issue", iss_bad], cwd=patrol_cwd)
        self.assertEqual(rc, 0, err)
        findings = json.loads(out)["findings"]
        self.assertTrue(any(f["finding"] == "对账不符" for f in findings), findings)
        entries_bad = self.wl.load_issue_entries(iss_bad)
        self.assertNotIn(dup_cid_bad, entries_bad, "patrol must NOT commit duplicate_delivery when other mismatch exists")

    def test_cmd_close_d1_priority_rejects_rc1_with_zero_git_and_write_log_mutations(self) -> None:
        issue_ref = self._new_issue("CloseD1ZeroWrite")
        # Issue has NOT completed stages (D1 fails), AND has a late duplicate + body tamper
        self._inject_late_duplicate_for_issue(issue_ref)
        self._tamper_issue(issue_ref, "body_tamper")
        wl_before = self.wl.path.read_bytes()
        store_before = self.store_path.read_bytes()

        rc, _, err = self._run_cli(
            ["close", "--issue", issue_ref, "--result", "完成", "--reason", "未完工强关"],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc, 1)
        self.assertIn("D1", err)
        self.assertEqual(self.wl.path.read_bytes(), wl_before, "D1 rejection must not mutate write-log.jsonl")
        self.assertEqual(self.store_path.read_bytes(), store_before, "D1 rejection must not mutate forge store")

    def test_lock_ordering_issue_lock_before_write_session_and_commit_idempotency(self) -> None:
        issue_ref = self._new_issue("LockOrder")
        _, dup_cid = self._inject_late_duplicate_for_issue(issue_ref)
        forge = FakeForge(self.store_path)

        # Verify commit_pending_duplicates idempotency and Stage B OSError handling
        report = reconcile_issue(forge.get_issue(issue_ref), OWNER, write_log=self.wl, config=self.config)
        self.assertTrue(report.ok)
        self.assertEqual(len(report.pending_duplicates), 1)

        with mock.patch.object(self.wl, "append_entry", side_effect=OSError("disk full")):
            with self.assertRaises(CommitStageError) as cm:
                commit_pending_duplicates(self.wl, report.pending_duplicates, issue_ref=issue_ref)
            self.assertEqual(cm.exception.exit_code, 4)
            self.assertEqual(cm.exception.stage, "B")

        first = commit_pending_duplicates(self.wl, report.pending_duplicates, issue_ref=issue_ref)
        self.assertEqual(first, [dup_cid])
        wl_after_first = self.wl.path.read_bytes()
        second = commit_pending_duplicates(self.wl, report.pending_duplicates, issue_ref=issue_ref)
        self.assertEqual(second, [])
        self.assertEqual(self.wl.path.read_bytes(), wl_after_first)

        # Verify strict lock order: issue_lock -> write_session across merge, patrol, and close
        issue_locked = False
        issue_lock_count = 0
        write_session_count = 0
        order_violations: list[str] = []
        orig_issue_lock = wl_mod.issue_lock
        orig_write_session = JsonlWriteLogStore.write_session

        @contextmanager
        def _tracked_issue_lock(*args: Any, **kwargs: Any) -> Iterator[Path]:
            nonlocal issue_locked, issue_lock_count
            with orig_issue_lock(*args, **kwargs) as p:
                prev = issue_locked
                issue_locked = True
                issue_lock_count += 1
                try:
                    yield p
                finally:
                    issue_locked = prev

        @contextmanager
        def _tracked_write_session(self_store: JsonlWriteLogStore, *args: Any, **kwargs: Any) -> Iterator[None]:
            nonlocal write_session_count
            write_session_count += 1
            if not issue_locked:
                order_violations.append("write_session acquired without holding issue_lock")
            with orig_write_session(self_store, *args, **kwargs):
                yield

        def _add_late_dup_of_receipt(target_ref: str, new_at: str) -> int:
            f_now = FakeForge(self.store_path)
            iss_now = f_now.get_issue(target_ref)
            rcpt_c = next(
                c
                for c in iss_now["comments"]
                if isinstance(rec := parse_comment_record(c), dict) and rec.get("key") == "receipt:3.1#1"
            )
            rcpt_rec = parse_comment_record(rcpt_c)
            assert isinstance(rcpt_rec, dict)
            dup_body = rcpt_c["body"].replace(rcpt_rec["at"], new_at)
            dup_c = f_now.add_comment(target_ref, OWNER, dup_body)
            return int(dup_c["id"])

        iss2 = self._new_issue("LockOrderMergePatrolClose")
        _, merge_key2 = self._advance_to_merge_ready(iss2)
        dup_for_merge = _add_late_dup_of_receipt(iss2, "2026-04-20T00:00:01+00:00")
        with mock.patch.object(wl_mod, "issue_lock", side_effect=_tracked_issue_lock), mock.patch.object(
            write_ops_mod, "issue_lock", side_effect=_tracked_issue_lock
        ), mock.patch.object(JsonlWriteLogStore, "write_session", _tracked_write_session):
            rc_mg, out_mg, err_mg = self._run_cli(["merge", "--action", merge_key2], cwd=self.home / "roles" / "调度")
            self.assertEqual(rc_mg, 0, err_mg)
            self.assertTrue(json.loads(out_mg)["merged"], out_mg)
            self.assertTrue(self.wl.load_issue_entries(iss2)[dup_for_merge].get("duplicate_delivery"))

            dup_for_patrol = _add_late_dup_of_receipt(iss2, "2026-04-20T00:00:02+00:00")
            rc_pat, _, err_pat = self._run_cli(["patrol", "--issue", iss2], cwd=self.home / "roles" / "巡检")
            self.assertEqual(rc_pat, 0, err_pat)
            self.assertTrue(self.wl.load_issue_entries(iss2)[dup_for_patrol].get("duplicate_delivery"))

            rc_nx, out_nx, err_nx = self._run_cli(["next", "--issue", iss2, "--json"], cwd=self.home / "roles" / "调度")
            self.assertEqual(rc_nx, 0, err_nx)
            cl_key = next(a for a in json.loads(out_nx)["actions"] if a["type"] == "记收尾")["key"]
            dup_for_close = _add_late_dup_of_receipt(iss2, "2026-04-20T00:00:03+00:00")
            rc_cl, _, err_cl = self._run_cli(["close", "--action", cl_key], cwd=self.home / "roles" / "调度")
            self.assertEqual(rc_cl, 0, err_cl)
            self.assertTrue(self.wl.load_issue_entries(iss2)[dup_for_close].get("duplicate_delivery"))
        self.assertGreaterEqual(issue_lock_count, 3)
        self.assertGreaterEqual(write_session_count, 3)
        self.assertEqual(order_violations, [])

    def test_attack2_ledger_rewrite_is_preserved_byte_for_byte_after_patrol_sync(self) -> None:
        issue_ref = self._new_issue("Attack2Preserve")
        cid = self._tamper_issue(issue_ref, "attack2_ledger")
        assert cid is not None
        before_body = next(
            c["body"] for c in FakeForge(self.store_path).get_issue(issue_ref)["comments"] if c["id"] == cid
        )

        rc_pat, out_pat, err_pat = self._run_cli(["patrol", "--issue", issue_ref], cwd=self.home / "roles" / "巡检")
        self.assertEqual(rc_pat, 0, err_pat)
        findings = json.loads(out_pat)["findings"]
        self.assertTrue(any(f.get("finding") == "对账不符" for f in findings), findings)

        after_body = next(
            c["body"] for c in FakeForge(self.store_path).get_issue(issue_ref)["comments"] if c["id"] == cid
        )
        self.assertEqual(after_body, before_body)

    def test_cmd_receipt_ignores_forged_unlogged_void_on_running_brief_and_stopped_record(self) -> None:
        sched = self.home / "roles" / "调度"
        issue_ref = self._new_issue("ReceiptForgedVoidBrief")
        rc, out, err = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched)
        self.assertEqual(rc, 0, err)
        open_act = next(a for a in json.loads(out)["actions"] if a["type"] == "开会话")
        rc, out, err = self._run_cli(["brief", "--action", open_act["key"]], cwd=sched)
        self.assertEqual(rc, 0, err)
        brief_info = json.loads(out)
        brief_dir = Path(brief_info["workdir"])
        brief_dir.mkdir(parents=True, exist_ok=True)
        fq_brief = f"{issue_ref}:{brief_info['key']}"

        forge = FakeForge(self.store_path)
        iss = forge.get_issue(issue_ref)
        brief_c = next(
            c for c in iss["comments"] if isinstance(r := parse_comment_record(c), dict) and r.get("key") == brief_info["key"]
        )
        forged_void_brief = {
            "v": 1, "kind": "void", "key": f"void:{brief_c['id']}", "by": "搭档", "stage": "",
            "refs": [], "comment": int(brief_c["id"]), "reason": "伪造作废简报", "at": "2026-01-01T00:00:00Z",
        }
        forge.add_comment(issue_ref, OWNER, render_record_comment("ReceiptForgedVoidBrief", forged_void_brief, "伪造"))

        rcpt_md = self._write_md("rcpt_forged_void_brief", _receipt_done_md())
        rc_r, _, err_r = self._run_cli(["receipt", "--brief", fq_brief, "--file", str(rcpt_md)], cwd=brief_dir)
        self.assertEqual(rc_r, 0, err_r)
        fresh = FakeForge(self.store_path).get_issue(issue_ref)
        rcpt_rec = next(
            r for c in fresh["comments"]
            if isinstance(r := parse_comment_record(c), dict) and r.get("key") == "receipt:1#1"
        )
        self.assertNotEqual(rcpt_rec.get("late"), True)

        issue_ref2 = self._new_issue("ReceiptForgedVoidStopped")
        rc, out, err = self._run_cli(["next", "--issue", issue_ref2, "--json"], cwd=sched)
        self.assertEqual(rc, 0, err)
        open_act2 = next(a for a in json.loads(out)["actions"] if a["type"] == "开会话")
        rc, out, err = self._run_cli(["brief", "--action", open_act2["key"]], cwd=sched)
        self.assertEqual(rc, 0, err)
        brief_info2 = json.loads(out)
        brief_dir2 = Path(brief_info2["workdir"])
        brief_dir2.mkdir(parents=True, exist_ok=True)
        fq_brief2 = f"{issue_ref2}:{brief_info2['key']}"

        forge2 = FakeForge(self.store_path)
        forge2.set_session(fq_brief2, state="exited", exit_reason="crashed")
        rc, _, err = self._run_cli(["patrol", "--issue", issue_ref2, "--ignore-grace"], cwd=self.home / "roles" / "巡检")
        self.assertEqual(rc, 0, err)
        rc, out, err = self._run_cli(["next", "--issue", issue_ref2, "--json"], cwd=sched)
        self.assertEqual(rc, 0, err)
        stop_act2 = next(a for a in json.loads(out)["actions"] if a["type"] == "结束会话")
        rc, _, err = self._run_cli(["stop", "--action", stop_act2["key"]], cwd=sched)
        self.assertEqual(rc, 0, err)

        forge2 = FakeForge(self.store_path)
        iss2 = forge2.get_issue(issue_ref2)
        stopped_c = next(
            c for c in iss2["comments"]
            if isinstance(r := parse_comment_record(c), dict) and r.get("kind") == "stopped"
        )
        forged_void_stop = {
            "v": 1, "kind": "void", "key": f"void:{stopped_c['id']}", "by": "搭档", "stage": "",
            "refs": [], "comment": int(stopped_c["id"]), "reason": "伪造作废stopped", "at": "2026-01-01T00:00:00Z",
        }
        forge2.add_comment(issue_ref2, OWNER, render_record_comment("ReceiptForgedVoidStopped", forged_void_stop, "伪造"))

        rc_blocked, _, err_blocked = self._run_cli(
            ["receipt", "--brief", fq_brief2, "--file", str(rcpt_md)], cwd=brief_dir2
        )
        self.assertEqual(rc_blocked, 1)
        self.assertIn("stopped", err_blocked)

    def test_loop_reconcile_explicit_issue_without_loop_label_or_wrong_owner_fails(self) -> None:
        issue_ref = self._new_issue("ReconcileMissingLabel")
        self._tamper_issue(issue_ref, "attack1_strip")
        forge = FakeForge(self.store_path)
        iss_raw = forge.data["repos"][REPO]["issues"][issue_ref.split("#", 1)[1]]
        iss_raw["labels"] = [lb for lb in iss_raw["labels"] if lb != "loop"]
        forge.save()

        rc, out, err = self._run_cli(["reconcile", "--issue", issue_ref], cwd=self.home / "roles" / "搭档")
        self.assertEqual(rc, 1, err)
        data = json.loads(out)
        self.assertFalse(data["ok"])
        self.assertEqual(data["skipped_issue"], issue_ref)

    def test_patrol_deduplicates_pre_upgrade_reconcile_evidence_without_category(self) -> None:
        issue_ref = self._new_issue("PatrolDedupUpgrade")
        self._tamper_issue(issue_ref, "body_tamper")
        patrol_dir = self.home / "roles" / "巡检"
        forge = FakeForge(self.store_path)
        iss = forge.get_issue(issue_ref)
        actual_hash = hashlib.sha256(str(iss["body"]).encode("utf-8")).hexdigest()[:12]
        folded_pre = fold_issue_for_command(iss, OWNER, write_log=self.wl)
        assert folded_pre.design is not None
        legacy_evidence = [
            {
                "target": "body",
                "reason": f"issue 正文摘要（{actual_hash}）与最新有效设计记录（{folded_pre.design.get('hash')}）不符",
            }
        ]
        legacy_patrol = {
            "v": 1, "kind": "patrol", "key": "patrol:issue:对账不符:1", "by": "巡检", "stage": "",
            "refs": [], "finding": "对账不符", "target": "issue", "evidence": legacy_evidence,
            "at": "2026-01-01T00:00:00Z",
        }
        c_leg = forge.add_comment(issue_ref, OWNER, render_record_comment("PatrolDedupUpgrade", legacy_patrol, "旧版巡检"))
        self.wl.append(issue_ref, c_leg, legacy_patrol)

        rc, out, err = self._run_cli(["patrol", "--issue", issue_ref], cwd=patrol_dir)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["findings"], [])

    def test_close_step_commit_pending_duplicates_lock_oserror_returns_stage_b_rc4(self) -> None:
        sched = self.home / "roles" / "调度"
        issue_ref = self._new_issue("CloseStepLockErr")
        close_key = self._advance_to_close_ready(issue_ref)
        rc, _, err = self._run_cli(["close", "--action", close_key], cwd=sched)
        self.assertEqual(rc, 0, err)

        forge = FakeForge(self.store_path)
        iss = forge.get_issue(issue_ref)
        rcpt_c = next(
            c for c in iss["comments"]
            if isinstance(r := parse_comment_record(c), dict) and r.get("key") == "receipt:3.1#1"
        )
        rcpt_rec = parse_comment_record(rcpt_c)
        assert isinstance(rcpt_rec, dict)
        forge.add_comment(issue_ref, OWNER, rcpt_c["body"].replace(rcpt_rec["at"], "2026-04-20T00:00:09+00:00"))

        rc, out, err = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched)
        self.assertEqual(rc, 0, err)
        step_act = next(a for a in json.loads(out)["actions"] if a["type"] == "收尾步骤" and a["step"] == "close_issue")

        with mock.patch.object(JsonlWriteLogStore, "write_session", side_effect=PermissionError("lock denied")):
            rc_err, out_err, _ = self._run_cli(["close", "--action", step_act["key"]], cwd=sched)
        self.assertEqual(rc_err, 4)
        payload = json.loads(out_err)
        self.assertEqual(payload["exit_code"], 4)
        self.assertEqual(payload["stage"], "B")
        self.assertIn("loop sync --issue", payload["recovery"])
        self.assertEqual(FakeForge(self.store_path).get_issue(issue_ref)["state"], "open")

    def test_real_receipt_intent_fault_injection_tampered_comment_never_exempted(self) -> None:
        sched = self.home / "roles" / "调度"
        issue_ref = self._new_issue("RealInflightTamper")
        rc, out, err = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched)
        self.assertEqual(rc, 0, err)
        open_act = next(a for a in json.loads(out)["actions"] if a["type"] == "开会话")
        rc, out, err = self._run_cli(["brief", "--action", open_act["key"]], cwd=sched)
        self.assertEqual(rc, 0, err)
        brief_info = json.loads(out)
        brief_dir = Path(brief_info["workdir"])
        brief_dir.mkdir(parents=True, exist_ok=True)
        fq_brief = f"{issue_ref}:{brief_info['key']}"

        rcpt_md = self._write_md("rcpt_real_inflight", _receipt_done_md())
        design_md = self._write_md("design_real_inflight", DESIGN_MD + "\n补充细节\n")
        forge = FakeForge(self.store_path)
        forge.inject_fault("add_comment", error="network", sent=True, match_issue=issue_ref, match_key="receipt:1#1")
        rc_int, _, _ = self._run_cli(
            ["receipt", "--brief", fq_brief, "--file", str(rcpt_md), "--design-file", str(design_md)],
            cwd=brief_dir,
        )
        self.assertEqual(rc_int, 3)

        forge2 = FakeForge(self.store_path)
        iss_raw = forge2.data["repos"][REPO]["issues"][issue_ref.split("#", 1)[1]]
        des_c = next(
            c for c in iss_raw["comments"]
            if isinstance(r := parse_comment_record(c), dict) and r.get("key") == "design:v2"
        )
        des_c["body"] += "\n外部篡改在途设计"
        forge2.save()

        intent_store = ReceiptIntentStore(fallback_dir=self.home)
        report = reconcile_issue(
            FakeForge(self.store_path).get_issue(issue_ref),
            OWNER,
            write_log=self.wl,
            forge=forge2,
            config=self.config,
            intent_store=intent_store,
            check_body=True,
        )
        self.assertFalse(report.ok)
        self.assertTrue(any(m.get("comment_id") == int(des_c["id"]) for m in report.mismatches), report.mismatches)


if __name__ == "__main__":
    unittest.main()
