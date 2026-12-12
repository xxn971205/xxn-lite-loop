"""Tests for #111 PR-1a (0.2): full issue `intake` gate and unified 6-entry PR ownership enforcement."""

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
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

import xxn_lite_loop.loop as loop_mod  # noqa: E402
from xxn_lite_loop.baseline_integrity import BaselineAnchorStore, evaluate_issue_baseline_integrity  # noqa: E402
from xxn_lite_loop.commands_merge import cmd_merge  # noqa: E402
from xxn_lite_loop.commands_partner import cmd_design, cmd_record  # noqa: E402
from xxn_lite_loop.commands_pr import cmd_pr_create  # noqa: E402
from xxn_lite_loop.commands_query import cmd_status, cmd_sync  # noqa: E402
from xxn_lite_loop.commands_session import cmd_brief, cmd_close, cmd_ruling, cmd_stop  # noqa: E402
from xxn_lite_loop.engine import (  # noqa: E402
    default_baseline_branch,
    default_work_branch,
    evaluate_issue,
    fold_issue,
    loop_next,
    loop_status,
)
from xxn_lite_loop.follow import cmd_follow  # noqa: E402
from xxn_lite_loop.guard import evaluate_guard_command  # noqa: E402
from xxn_lite_loop.patrol import cmd_patrol  # noqa: E402
from xxn_lite_loop.paths import encode_unit_dir_segment  # noqa: E402
from xxn_lite_loop.pr_hydration import (  # noqa: E402
    MergePendingStore,
    cleanup_obsolete_prs_for_unit,
    hydrate_issue_prs,
    resolve_carry_over_pr,
)
from xxn_lite_loop.pr_ownership import verify_pr_ownership  # noqa: E402
from xxn_lite_loop.receipt import cmd_receipt  # noqa: E402
from xxn_lite_loop.receipt_bundle import _observe_delivery_pr  # noqa: E402
from xxn_lite_loop.reconcile import cmd_reconcile  # noqa: E402
from xxn_lite_loop.schema import ValidationError, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402
from xxn_lite_loop.write_ops import record_entry  # noqa: E402
from gate.checker.indep_checker import check_after_next  # noqa: E402
from gate.scenarios.run_scenarios import Harness  # noqa: E402


OWNER = "alice"
REPO = "team/api"


class _ExternalProxy:
    """Force non-self-hydrated `hydrate_issue_prs` code path over a `FakeForge`."""

    self_hydrated_prs = False

    def __init__(self, inner: FakeForge) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _add_logged(
    forge: FakeForge,
    wl: JsonlWriteLogStore,
    issue_ref: str,
    rec: dict[str, Any],
    human: str = "测试记录",
    *,
    created_at: str | None = None,
) -> dict[str, Any]:
    full = {"v": 1, "at": created_at or "2026-12-10T00:00:00Z", **rec}
    c = forge.add_comment(
        issue_ref,
        render_record_comment("需求标题", full, human),
        author=OWNER,
        created_at=created_at or full["at"],
    )
    wl.append(issue_ref, c, full)
    return c


def _intake_rec(repo: str = REPO, *, repos: list[str] | None = None, key: str = "intake") -> dict[str, Any]:
    return {
        "kind": "intake",
        "key": key,
        "by": "搭档",
        "stage": "",
        "refs": [],
        "owner": OWNER,
        "source": "用户",
        "repos": repos if repos is not None else [repo],
        "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
    }


def _plan_rec(
    stages: list[dict[str, Any]],
    *,
    version: int = 1,
    confirm: dict[str, str] | None = None,
    gates: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "kind": "plan",
        "key": f"plan:v{version}",
        "by": "搭档",
        "stage": "",
        "refs": [],
        "version": version,
        "tier": "定型",
        "stages": stages,
        "gates": gates if gates is not None else {"进入阶段交付": "自动"},
        "confirm": confirm if confirm is not None else {"确认开工": "关", "合并进基线": "开"},
        "retro": False,
    }


def _brief_rec(
    issue_ref: str,
    home: Path,
    unit_id: str,
    attempt: int,
    *,
    branch: str,
    repo: str = REPO,
    session: str = "阶段",
    refs: list[str] | None = None,
) -> tuple[dict[str, Any], Path]:
    slug_issue = issue_ref.replace("/", "+").replace("#", "-")
    slug_repo = repo.replace("/", "+")
    wd = home / "work" / slug_issue / f"{encode_unit_dir_segment(unit_id)}#{attempt}" / slug_repo
    wd.mkdir(parents=True, exist_ok=True)
    rec = {
        "kind": "brief",
        "key": f"brief:{unit_id}#{attempt}",
        "by": "调度",
        "stage": unit_id,
        "attempt": attempt,
        "refs": refs or [],
        "title": f"Unit {unit_id}#{attempt}",
        "session": session,
        "workdir": str(wd),
        "done_when": ["C1"],
        "branch": branch,
        "repo": repo,
    }
    return rec, wd


class TestIssueIntakeGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "loop-home"
        self.partner_dir = self.home / "roles" / "搭档"
        self.sched_dir = self.home / "roles" / "调度"
        self.patrol_dir = self.home / "roles" / "巡检"
        for d in (self.partner_dir, self.sched_dir, self.patrol_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / ".fake-forge.json"
        self.cfg_path = self.root / ".loop-config.json"
        self.cfg = {"owner": OWNER, "repos": [REPO]}
        self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")
        self.forge = FakeForge(self.store_path, default_author=OWNER)
        self.wl = JsonlWriteLogStore(self.home / "write-log.jsonl")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_in_dir(self, cwd: Path, fn: Any) -> Any:
        prev = os.getcwd()
        try:
            os.chdir(cwd)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                return fn()
        finally:
            os.chdir(prev)

    def test_guard_allows_only_partner_record_intake(self) -> None:
        ok_p, _, _ = evaluate_guard_command(["loop", "record", "intake", "--issue", f"{REPO}#1"], role="搭档")
        self.assertTrue(ok_p)
        for role in ("调度", "巡检", "阶段", "修复", "复盘", "裁决", "跟进"):
            ok_r, reason, _ = evaluate_guard_command(["loop", "record", "intake", "--issue", f"{REPO}#1"], role=role)
            self.assertFalse(ok_r, f"role={role} must be blocked from loop record intake")
            self.assertIn("禁止", reason)

    def test_issue_without_intake_blocked_across_all_write_and_read_entrypoints(self) -> None:
        iss = self.forge.create_issue(REPO, "普通待讨论单", "正文", OWNER, labels=["loop"])
        ref = iss["ref"]
        base_br = default_baseline_branch(iss)
        work_br = default_work_branch(iss, "3.1", 1)
        assert work_br is not None

        # 1) loop_next & loop_status emit 0 issues / 0 actions / 0 waiting / idle=True and satisfy indep_checker
        nxt = loop_next([self.forge.get_issue(ref)], self.cfg)
        self.assertEqual(nxt["actions"], [])
        self.assertEqual(nxt["waiting"], [])
        self.assertTrue(nxt["idle"])
        check_after_next(
            self.forge.data,
            self.home,
            OWNER,
            ref,
            nxt,
            "no-intake-next",
            config=self.cfg,
            features=("claim", "no_workdir", "wakeup"),
        )
        st = loop_status([self.forge.get_issue(ref)], self.cfg)
        self.assertEqual(st["issues"], [])
        self.assertTrue(st["summary"]["idle"])
        self.assertFalse(st["summary"]["patrol_needed"])
        out_st_txt = io.StringIO()
        st_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "status"]
        )
        with redirect_stdout(out_st_txt):
            self._run_in_dir(self.partner_dir, lambda: cmd_status(st_args, self.forge, self.cfg, write_log=self.wl))
        self.assertEqual(json.loads(out_st_txt.getvalue()), [])

        # 1b) reconcile skips without-intake issues in batch mode and rejects explicit --issue with rc=1
        out_rec_batch = io.StringIO()
        rec_batch_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "reconcile"]
        )
        with redirect_stdout(out_rec_batch):
            rc_rb = self._run_in_dir(self.partner_dir, lambda: cmd_reconcile(rec_batch_args, self.forge, self.cfg, write_log=self.wl))
        self.assertEqual(rc_rb, 0)
        self.assertEqual(json.loads(out_rec_batch.getvalue())["issues"], [])

        out_rec_one = io.StringIO()
        rec_one_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "reconcile", "--issue", ref]
        )
        with redirect_stdout(out_rec_one):
            rc_ro = self._run_in_dir(self.partner_dir, lambda: cmd_reconcile(rec_one_args, self.forge, self.cfg, write_log=self.wl))
        self.assertEqual(rc_ro, 1)
        self.assertIn("intake", json.loads(out_rec_one.getvalue())["error"])

        # 2) patrol skips issue without intake with zero writes / zero labels / zero ledger
        patrol_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "patrol", "--issue", ref]
        )
        out_p = io.StringIO()
        with redirect_stdout(out_p):
            rc_patrol = self._run_in_dir(
                self.patrol_dir,
                lambda: cmd_patrol(patrol_args, self.forge, self.cfg, write_log=self.wl),
            )
        self.assertEqual(rc_patrol, 0)
        self.assertEqual(json.loads(out_p.getvalue())["findings"], [])
        self.forge.reload()
        self.assertEqual(self.forge.get_issue(ref)["comments"], [])
        self.assertEqual(self.forge.get_issue(ref)["labels"], ["loop"])

        # 3) explicit `loop sync --issue` and `--cleanup-obsolete-prs` reject Stage A; batch sync skips
        sync_one_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "sync", "--issue", ref]
        )
        with self.assertRaises(ValidationError) as ctx_s1:
            self._run_in_dir(self.partner_dir, lambda: cmd_sync(sync_one_args, self.forge, self.cfg, write_log=self.wl))
        self.assertIn("intake", str(ctx_s1.exception))

        sync_clean_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "sync", "--issue", ref, "--cleanup-obsolete-prs"]
        )
        with self.assertRaises(ValidationError) as ctx_sc:
            self._run_in_dir(self.sched_dir, lambda: cmd_sync(sync_clean_args, self.forge, self.cfg, write_log=self.wl))
        self.assertIn("intake", str(ctx_sc.exception))

        sync_all_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "sync"]
        )
        buf_all = io.StringIO()
        with redirect_stdout(buf_all):
            rc_all = self._run_in_dir(self.partner_dir, lambda: cmd_sync(sync_all_args, self.forge, self.cfg, write_log=self.wl))
        self.assertEqual(rc_all, 0)
        sync_payload = json.loads(buf_all.getvalue())
        self.assertEqual(sync_payload["synced"], [])
        self.assertEqual(sync_payload.get("skipped_without_intake"), [ref])

        # 4) record_entry blocks non-intake writes (e.g., run)
        with self.assertRaises(ValidationError) as ctx_run:
            self._run_in_dir(
                self.partner_dir,
                lambda: record_entry(
                    self.forge, self.cfg, ref, "run", {"state": "on"}, "开工", cwd=str(self.partner_dir), write_log=self.wl
                ),
            )
        self.assertIn("intake", str(ctx_run.exception))

        # 5) cmd_design rejects before touching issue body or companion file
        design_md = self.root / "design.md"
        design_md.write_text("## 目标\nT\n## 方案\nS\n## 风险\nR\n## 验证\nV\n## 边界\nB\n## 验收\nA\n", encoding="utf-8")
        design_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "design", "--issue", ref, "--file", str(design_md)]
        )
        with self.assertRaises(ValidationError) as ctx_des:
            self._run_in_dir(self.partner_dir, lambda: cmd_design(design_args, self.forge, self.cfg, write_log=self.wl))
        self.assertIn("intake", str(ctx_des.exception))
        self.assertEqual(self.forge.get_issue(ref)["body"], "正文")

        # 6) cmd_brief rejects BEFORE writing baseline anchor or creating baseline branch
        cfg_with_anchor = {**self.cfg, "baseline_anchors": {REPO: "a" * 40}}
        brief_args = loop_mod.build_parser().parse_args(
            [
                "--store", str(self.store_path), "--config", str(self.cfg_path),
                "brief", "--issue", ref, "--stage", "3.1", "--attempt", "1",
            ]
        )
        with self.assertRaises(ValidationError) as ctx_br:
            self._run_in_dir(self.sched_dir, lambda: cmd_brief(brief_args, self.forge, cfg_with_anchor, write_log=self.wl))
        self.assertIn("intake", str(ctx_br.exception))
        anchor_store = BaselineAnchorStore(fallback_dir=self.home)
        self.assertIsNone(anchor_store.get_anchor(ref, REPO, baseline_branch=base_br))

        # 7) cmd_merge rejects BEFORE Step 0 pending settlement even if a pending 4-tuple file exists
        p_store = MergePendingStore(fallback_dir=self.home)
        p_store.save(
            ref, "3.1#1", unit="3.1", attempt=1, repo=REPO, pr_id=f"{REPO}#9",
            expected_head="b" * 40, expected_base_branch=base_br, status="pending",
        )
        merge_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "merge", "--action", f"merge:{ref}:3.1#1"]
        )
        with self.assertRaises(ValidationError) as ctx_mg:
            self._run_in_dir(self.sched_dir, lambda: cmd_merge(merge_args, self.forge, self.cfg, write_log=self.wl))
        self.assertIn("intake", str(ctx_mg.exception))
        self.assertIsNotNone(p_store.load(ref, "3.1#1"))

        # 8) cmd_close rejects before closing
        close_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "close", "--issue", ref, "--result", "放弃", "--reason", "测试"]
        )
        with self.assertRaises(ValidationError) as ctx_cl:
            self._run_in_dir(self.partner_dir, lambda: cmd_close(close_args, self.forge, self.cfg, write_log=self.wl))
        self.assertIn("intake", str(ctx_cl.exception))

        # 9) cmd_follow_send & cmd_follow cursor --save-poll-cursor reject before transport / local cursor write
        reply_file = self.root / "reply.txt"
        reply_file.write_text("状态同步", encoding="utf-8")
        send_args = loop_mod.build_parser().parse_args(
            [
                "--store", str(self.store_path), "--config", str(self.cfg_path),
                "follow", "send", "--issue", ref, "--group", "dev", "--scenario", "normal", "--file", str(reply_file),
            ]
        )
        called_transport = False

        def _transport(_: Any) -> Any:
            nonlocal called_transport
            called_transport = True
            return {"ok": True}

        with self.assertRaises(ValidationError) as ctx_fs:
            self._run_in_dir(
                self.partner_dir,
                lambda: cmd_follow(
                    send_args, self.forge, self.cfg,
                    file_lock_fn=lambda p: mock.MagicMock(__enter__=lambda s: p, __exit__=lambda *a: False),
                    fold_issue_fn=lambda i, o, **kw: fold_issue(i, o),
                    write_log=self.wl,
                    transport_fn=_transport,
                ),
            )
        self.assertIn("intake", str(ctx_fs.exception))
        self.assertFalse(called_transport)

        cursor_args = loop_mod.build_parser().parse_args(
            [
                "--store", str(self.store_path), "--config", str(self.cfg_path),
                "follow", "cursor", "--issue", ref, "--group", "dev",
                "--save-poll-cursor", "msg-1", "--expected-cursor", "",
            ]
        )
        with self.assertRaises(ValidationError) as ctx_fc:
            self._run_in_dir(
                self.partner_dir,
                lambda: cmd_follow(
                    cursor_args, self.forge, self.cfg,
                    file_lock_fn=lambda p: mock.MagicMock(__enter__=lambda s: p, __exit__=lambda *a: False),
                    fold_issue_fn=lambda i, o, **kw: fold_issue(i, o),
                    write_log=self.wl,
                ),
            )
        self.assertIn("intake", str(ctx_fc.exception))
        self.assertFalse((self.home / "follow-poll-cache.json").exists())
        self.assertFalse((self.home / "state" / "follow-poll-cache.json").exists())

        # 9b) cmd_follow poll --save-empty-cursor & cmd_follow fetch-media reject Stage A with zero local cache writes
        poll_args = loop_mod.build_parser().parse_args(
            [
                "--store", str(self.store_path), "--config", str(self.cfg_path),
                "follow", "poll", "--issue", ref, "--group", "oc_test", "--save-empty-cursor", "--json",
            ]
        )
        read_called = False

        def _fake_read(_: Any) -> Any:
            nonlocal read_called
            read_called = True
            return {"data": {"items": []}}

        with self.assertRaises(ValidationError) as ctx_fp:
            self._run_in_dir(
                self.partner_dir,
                lambda: cmd_follow(
                    poll_args, self.forge, self.cfg,
                    file_lock_fn=lambda p: mock.MagicMock(__enter__=lambda s: p, __exit__=lambda *a: False),
                    fold_issue_fn=lambda i, o, **kw: fold_issue(i, o),
                    write_log=self.wl,
                    read_transport_fn=_fake_read,
                ),
            )
        self.assertIn("intake", str(ctx_fp.exception))
        self.assertFalse(read_called)
        self.assertFalse((self.home / "state" / "follow-poll-cache.json").exists())

        # Voided intake + follow group still rejects fetch-media and poll --save-empty-cursor with zero cache writes
        ref_voided = self.forge.create_issue(REPO, "作废纳管单", "正文", OWNER, labels=["loop"])["ref"]
        c_in = _add_logged(self.forge, self.wl, ref_voided, _intake_rec(REPO))
        _add_logged(self.forge, self.wl, ref_voided, {**_plan_rec([{"id": "3.1", "name": "交付", "repo": REPO, "done_when": ["C1"]}]), "follow_group": "oc_test"})
        _add_logged(self.forge, self.wl, ref_voided, {"kind": "void", "key": f"void:{c_in['id']}", "by": "搭档", "stage": "", "refs": [], "comment": c_in["id"], "reason": "误纳管"})
        poll_voided_args = loop_mod.build_parser().parse_args(
            [
                "--store", str(self.store_path), "--config", str(self.cfg_path),
                "follow", "poll", "--issue", ref_voided, "--group", "oc_test", "--save-empty-cursor", "--json",
            ]
        )
        with self.assertRaises(ValidationError) as ctx_fpv:
            self._run_in_dir(
                self.partner_dir,
                lambda: cmd_follow(
                    poll_voided_args, self.forge, self.cfg,
                    file_lock_fn=lambda p: mock.MagicMock(__enter__=lambda s: p, __exit__=lambda *a: False),
                    fold_issue_fn=lambda i, o, **kw: fold_issue(i, o),
                    write_log=self.wl,
                    read_transport_fn=_fake_read,
                ),
            )
        self.assertIn("intake", str(ctx_fpv.exception))
        self.assertFalse(read_called)
        self.assertFalse((self.home / "state" / "follow-poll-cache.json").exists())

        media_args = loop_mod.build_parser().parse_args(
            [
                "--store", str(self.store_path), "--config", str(self.cfg_path),
                "follow", "fetch-media", "--issue", ref_voided, "--message-id", "om_1", "--file-key", "img_1", "--json",
            ]
        )
        with self.assertRaises(ValidationError) as ctx_fm:
            self._run_in_dir(
                self.partner_dir,
                lambda: cmd_follow(
                    media_args, self.forge, self.cfg,
                    file_lock_fn=lambda p: mock.MagicMock(__enter__=lambda s: p, __exit__=lambda *a: False),
                    fold_issue_fn=lambda i, o, **kw: fold_issue(i, o),
                    write_log=self.wl,
                    read_transport_fn=_fake_read,
                ),
            )
        self.assertIn("intake", str(ctx_fm.exception))
        self.assertFalse(read_called)
        self.assertFalse((self.home / "cache" / "follow-media").exists())

        # 10) cmd_receipt, cmd_pr_create, cmd_ruling, cmd_stop --action, cmd_brief --action, cmd_close --action reject Stage A
        b_rec, b_wd = _brief_rec(ref, self.home, "3.1", 1, branch=work_br)
        _add_logged(self.forge, self.wl, ref, b_rec, "未纳管简报")
        self.forge.set_session(f"{ref}:brief:3.1#1", state="running")
        stop_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "stop", "--action", f"stop:{ref}:3.1#1"]
        )
        with self.assertRaises(ValidationError) as ctx_st:
            self._run_in_dir(self.sched_dir, lambda: cmd_stop(stop_args, self.forge, self.cfg, write_log=self.wl))
        self.assertIn("intake", str(ctx_st.exception))
        self.assertEqual(self.forge.query_sessions().sessions[f"{ref}:brief:3.1#1"]["state"], "running")

        brief_act_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "brief", "--action", f"open:{ref}:3.1#2"]
        )
        with self.assertRaises(ValidationError) as ctx_ba:
            self._run_in_dir(self.sched_dir, lambda: cmd_brief(brief_act_args, self.forge, self.cfg, write_log=self.wl))
        self.assertIn("intake", str(ctx_ba.exception))

        for close_act_key in (f"close-issue:{ref}", f"close-mark-ended:{ref}"):
            close_act_args = loop_mod.build_parser().parse_args(
                ["--store", str(self.store_path), "--config", str(self.cfg_path), "close", "--action", close_act_key]
            )
            with self.assertRaises(ValidationError) as ctx_ca:
                self._run_in_dir(self.sched_dir, lambda a=close_act_args: cmd_close(a, self.forge, self.cfg, write_log=self.wl))
            self.assertIn("intake", str(ctx_ca.exception))
        pr_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "pr", "create", "--brief", f"{ref}:brief:3.1#1", "--title", "T"]
        )
        with self.assertRaises(ValidationError) as ctx_pr:
            self._run_in_dir(b_wd, lambda: cmd_pr_create(pr_args, self.forge, self.cfg, write_log=self.wl))
        self.assertIn("intake", str(ctx_pr.exception))

        rec_md = self.root / "receipt.md"
        rec_md.write_text("---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n交付\n", encoding="utf-8")
        receipt_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "receipt", "--brief", f"{ref}:brief:3.1#1", "--file", str(rec_md)]
        )
        with self.assertRaises(ValidationError) as ctx_rc:
            self._run_in_dir(b_wd, lambda: cmd_receipt(receipt_args, self.forge, self.cfg, write_log=self.wl))
        self.assertIn("intake", str(ctx_rc.exception))

        r_rec, r_wd = _brief_rec(ref, self.home, "裁决:patrol:1", 1, branch="", session="裁决")
        _add_logged(self.forge, self.wl, ref, r_rec, "未纳管裁决简报")
        rul_md = self.root / "ruling.md"
        rul_md.write_text("---\noutcome: 重来\n---\n裁决\n", encoding="utf-8")
        ruling_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "ruling", "--brief", f"{ref}:brief:裁决:patrol:1#1", "--file", str(rul_md)]
        )
        with self.assertRaises(ValidationError) as ctx_rl:
            self._run_in_dir(r_wd, lambda: cmd_ruling(ruling_args, self.forge, self.cfg, write_log=self.wl))
        self.assertIn("intake", str(ctx_rl.exception))

    def test_partner_record_intake_admission_validates_label_owner_and_uniqueness(self) -> None:
        no_label_ref = self.forge.create_issue(REPO, "普通单无标签", "正文", OWNER, labels=["enhancement"])["ref"]
        other_owner_ref = self.forge.create_issue(REPO, "他人单", "正文", "bob", labels=["loop"])["ref"]
        valid_ref = self.forge.create_issue(REPO, "待纳管单", "正文", OWNER, labels=["loop"])["ref"]

        for bad_ref in (no_label_ref, other_owner_ref):
            args_bad = loop_mod.build_parser().parse_args(
                ["--store", str(self.store_path), "--config", str(self.cfg_path), "record", "intake", "--issue", bad_ref]
            )
            with self.assertRaises(ValidationError):
                self._run_in_dir(self.partner_dir, lambda a=args_bad: cmd_record(a, self.forge, self.cfg, write_log=self.wl))

        # Non-partner role rejected
        args_sched = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "record", "intake", "--issue", valid_ref]
        )
        with self.assertRaises(ValidationError):
            self._run_in_dir(self.sched_dir, lambda: cmd_record(args_sched, self.forge, self.cfg, write_log=self.wl))

        # Partner admission succeeds, replay with same key is idempotent, second different key rejected
        out1 = io.StringIO()
        with redirect_stdout(out1):
            rc1 = self._run_in_dir(self.partner_dir, lambda: cmd_record(args_sched, self.forge, self.cfg, write_log=self.wl))
        self.assertEqual(rc1, 0)
        self.assertIn("新记", out1.getvalue())

        out2 = io.StringIO()
        with redirect_stdout(out2):
            rc2 = self._run_in_dir(self.partner_dir, lambda: cmd_record(args_sched, self.forge, self.cfg, write_log=self.wl))
        self.assertEqual(rc2, 0)
        self.assertIn("已存在", out2.getvalue())

        args_dup = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "record", "intake", "--issue", valid_ref, "--key", "intake:2"]
        )
        with self.assertRaises(ValidationError) as ctx_dup:
            self._run_in_dir(self.partner_dir, lambda: cmd_record(args_dup, self.forge, self.cfg, write_log=self.wl))
        self.assertIn("重复纳管", str(ctx_dup.exception))


class TestSixEntryPrOwnership(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "loop-home"
        self.partner_dir = self.home / "roles" / "搭档"
        self.sched_dir = self.home / "roles" / "调度"
        for d in (self.partner_dir, self.sched_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / ".fake-forge.json"
        self.cfg_path = self.root / ".loop-config.json"
        self.cfg = {"owner": OWNER, "repos": [REPO, "team/web"]}
        self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")
        self.forge = FakeForge(self.store_path, default_author=OWNER)
        self.wl = JsonlWriteLogStore(self.home / "write-log.jsonl")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_in_dir(self, cwd: Path, fn: Any) -> Any:
        prev = os.getcwd()
        try:
            os.chdir(cwd)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                return fn()
        finally:
            os.chdir(prev)

    def _seed_unit(
        self,
        *,
        stage_repo: str = REPO,
        attempt: int = 1,
        branch: str | None = None,
    ) -> tuple[str, dict[str, Any], str, str, Path]:
        iss = self.forge.create_issue(REPO, "归属测试", "正文", OWNER, labels=["loop"])
        ref = iss["ref"]
        base_br = default_baseline_branch(iss)
        work_br = branch or default_work_branch(iss, "3.1", 1)
        assert work_br is not None
        _add_logged(self.forge, self.wl, ref, _intake_rec(repos=list(dict.fromkeys([REPO, stage_repo]))))
        _add_logged(
            self.forge,
            self.wl,
            ref,
            _plan_rec([{"id": "3.1", "name": "交付", "repo": stage_repo, "done_when": ["C1"]}]),
        )
        _add_logged(self.forge, self.wl, ref, {"kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on"})
        b_rec, wd = _brief_rec(ref, self.home, "3.1", attempt, branch=work_br, repo=stage_repo)
        _add_logged(self.forge, self.wl, ref, b_rec)
        return ref, self.forge.get_issue(ref), work_br, base_br, wd

    def test_entry1_hydration_flags_unowned_open_and_merged_prs_and_allows_cross_repo(self) -> None:
        # 1a) Unmarked open PR -> NOT silently dropped, flagged with Loop: remedy & triggers merge-evidence bell
        ref, _, work_br, base_br, _ = self._seed_unit()
        self.forge.add_repo_pr(
            REPO, pr_id=f"{REPO}#101", head="a" * 40, state="open",
            head_branch=work_br, base_branch=base_br, body="unrelated ordinary PR",
        )
        proxy = _ExternalProxy(self.forge)
        hyd = hydrate_issue_prs(proxy, proxy.get_issue(ref), OWNER, write_log=self.wl)
        self.assertIn("3.1#1", hyd["prs"])
        self.assertIn(f"Loop: {ref}", hyd["prs"]["3.1#1"].get("error", ""))
        folded = fold_issue(hyd, OWNER)
        self.assertTrue(folded.merge_evidence_errors)
        acts, _ = evaluate_issue(folded, self.cfg)
        self.assertEqual(acts[0]["type"], "记门铃并敲门铃")
        self.assertIn("merge-evidence", acts[0]["for"])

        # 1b) Unmarked MERGED PR -> must NOT vanish silently from merged_prs; must halt with merge_order_unknown + Loop: remedy
        ref_m, _, wb_m, bb_m, _ = self._seed_unit()
        self.forge.add_repo_pr(
            REPO, pr_id=f"{REPO}#102", head="b" * 40, state="merged",
            head_branch=wb_m, base_branch=bb_m, merged_at="2026-12-10T01:00:00Z", body="",
        )
        hyd_m = hydrate_issue_prs(proxy, proxy.get_issue(ref_m), OWNER, write_log=self.wl)
        self.assertNotIn("3.1#1", hyd_m["merged_prs"])
        self.assertTrue(hyd_m["prs"]["3.1#1"].get("merge_order_unknown"))
        self.assertIn(f"Loop: {ref_m}", hyd_m["prs"]["3.1#1"].get("detail", ""))
        self.assertTrue(fold_issue(hyd_m, OWNER).merge_evidence_errors)
        bl_st, bl_mm = evaluate_issue_baseline_integrity(
            hyd_m, fold_issue(hyd_m, OWNER), forge=proxy, anchor_store=BaselineAnchorStore(fallback_dir=self.home)
        )
        self.assertEqual(bl_st, "fail")
        self.assertTrue(any(f"Loop: {ref_m}" in m.get("reason", "") for m in bl_mm), bl_mm)

        # 1c) Fork PR & wrong repo PR rejected; valid cross-repo PR with Loop: line accepted
        ref_x, _, wb_x, bb_x, _ = self._seed_unit(stage_repo="team/web")
        folded_x = fold_issue(self.forge.get_issue(ref_x), OWNER)
        res_fork = verify_pr_ownership(
            {"pr": "team/web#201", "repo": "team/web", "head": "c" * 40, "head_branch": wb_x, "base_branch": bb_x, "body": f"Loop: {ref_x}", "is_fork": True},
            issue=self.forge.get_issue(ref_x), issue_ref=ref_x, folded=folded_x, unit_id="3.1", attempt=1,
            expected_repo="team/web", expected_head_branch=wb_x, expected_base_branch=bb_x,
        )
        self.assertFalse(res_fork.ok)
        self.assertIn("fork", res_fork.reason)

        res_wrong_repo = verify_pr_ownership(
            {"pr": f"{REPO}#202", "repo": REPO, "head": "c" * 40, "head_branch": wb_x, "base_branch": bb_x, "body": f"Loop: {ref_x}"},
            issue=self.forge.get_issue(ref_x), issue_ref=ref_x, folded=folded_x, unit_id="3.1", attempt=1,
            expected_repo="team/web", expected_head_branch=wb_x, expected_base_branch=bb_x,
        )
        self.assertFalse(res_wrong_repo.ok)

        res_cross_ok = verify_pr_ownership(
            {"pr": "team/web#203", "repo": "team/web", "head": "c" * 40, "head_branch": wb_x, "base_branch": bb_x, "body": f"变更说明\n\nLoop: {ref_x}"},
            issue=self.forge.get_issue(ref_x), issue_ref=ref_x, folded=folded_x, unit_id="3.1", attempt=1,
            expected_repo="team/web", expected_head_branch=wb_x, expected_base_branch=bb_x,
        )
        self.assertTrue(res_cross_ok.ok)
        self.assertEqual(res_cross_ok.matched_via, "provenance")

    def test_entry2_and_entry3_carry_over_and_pr_create_use_receipt_delivery_pr_not_issue_prs(self) -> None:
        # Unmarked PR only in issue["prs"] (no ledger binding) MUST fail carry-over AND pr create (Ruling D2.2 & D2.3)
        ref, iss, work_br, base_br, _ = self._seed_unit()
        self.forge.set_pr(
            ref, "3.1#1", repo=REPO, pr_id=f"{REPO}#501", head="a" * 40,
            branch=work_br, base_branch=base_br, state="open", body="no loop marker",
        )
        b2, wd2 = _brief_rec(ref, self.home, "3.1", 2, branch=work_br)
        _add_logged(self.forge, self.wl, ref, b2)

        folded_unbound = fold_issue(self.forge.get_issue(ref), OWNER)
        with self.assertRaises(ValidationError) as ctx_co:
            resolve_carry_over_pr(self.forge, self.forge.get_issue(ref), ref, folded_unbound, "3.1", 1, work_br)
        self.assertIn(f"Loop: {ref}", str(ctx_co.exception))

        pr_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "pr", "create", "--brief", f"{ref}:brief:3.1#2", "--title", "Rework"]
        )
        with self.assertRaises(ValidationError) as ctx_prc:
            self._run_in_dir(wd2, lambda: cmd_pr_create(pr_args, self.forge, self.cfg, write_log=self.wl))
        self.assertIn(f"Loop: {ref}", str(ctx_prc.exception))

        # Bind PR #501 via `receipt.delivery_pr` on attempt #1, then advance head to b*40 (rework push):
        # Ruling D2.1 & D2.2: carry-over and `loop pr create` reuse MUST succeed without requiring exact head match!
        _add_logged(
            self.forge,
            self.wl,
            ref,
            {
                "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1"], "status": "卡住", "checks": [],
                "delivery_pr": {"pr": f"{REPO}#501", "head": "a" * 40},
            },
        )
        self.forge.update_pr_head(ref, "3.1#1", "b" * 40)
        folded_bound = fold_issue(self.forge.get_issue(ref), OWNER)
        carried, _, _ = resolve_carry_over_pr(self.forge, self.forge.get_issue(ref), ref, folded_bound, "3.1", 1, work_br)
        self.assertIsNotNone(carried)
        self.assertEqual(carried["pr"], f"{REPO}#501")

        out_prc = io.StringIO()
        pr_args_json = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "pr", "create", "--brief", f"{ref}:brief:3.1#2", "--title", "Rework", "--json"]
        )
        with redirect_stdout(out_prc):
            rc_prc = self._run_in_dir(wd2, lambda: cmd_pr_create(pr_args_json, self.forge, self.cfg, write_log=self.wl))
        self.assertEqual(rc_prc, 0)
        self.assertEqual(json.loads(out_prc.getvalue())["status"], "已存在")

    def test_entry4_receipt_observe_delivery_pr_rejects_unowned_even_when_not_completing(self) -> None:
        ref, _, work_br, base_br, _ = self._seed_unit()
        self.forge.set_pr(
            ref, "3.1#1", repo=REPO, pr_id=f"{REPO}#601", head="a" * 40,
            branch=work_br, base_branch=base_br, state="open", body="",
        )
        iss = self.forge.get_issue(ref)
        folded = fold_issue(iss, OWNER)
        for completing in (False, True):
            with self.assertRaises(ValidationError) as ctx_obs:
                _observe_delivery_pr(iss, "3.1", 1, completing=completing, folded=folded, issue_ref=ref)
            self.assertIn(f"Loop: {ref}", str(ctx_obs.exception))

    def test_entry5_merge_enforces_exact_head_and_recovers_after_adding_loop_line(self) -> None:
        ref, _, work_br, base_br, _ = self._seed_unit()
        head_v1 = "1" * 40
        head_v2 = "2" * 40
        self.forge.set_pr(
            ref, "3.1#1", repo=REPO, pr_id=f"{REPO}#701", head=head_v1,
            branch=work_br, base_branch=base_br, state="open", body="",
            required_ci={"build": "pass", "test": "pass"},
        )
        _add_logged(
            self.forge, self.wl, ref,
            {
                "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                "delivery_pr": {"pr": f"{REPO}#701", "head": head_v1},
            },
            created_at="2026-12-10T00:01:00Z",
        )
        _add_logged(
            self.forge, self.wl, ref,
            {
                "kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1"], "brief": "brief:3.1#1", "reason": "已交回",
            },
            created_at="2026-12-10T00:02:00Z",
        )
        nxt_ask = loop_next([hydrate_issue_prs(self.forge, self.forge.get_issue(ref), OWNER, write_log=self.wl)], self.cfg)
        ask_actions = [a for a in nxt_ask["actions"] if a.get("topic") == "合并进基线"]
        self.assertEqual(len(ask_actions), 1)
        ask_key = str(ask_actions[0]["local_ask_key"])
        _add_logged(
            self.forge, self.wl, ref,
            {
                "kind": "ask", "key": ask_key, "by": "调度", "stage": "3.1", "attempt": 1,
                "refs": ["receipt:3.1#1"], "topic": "合并进基线", "pr": f"{REPO}#701", "head": head_v1,
                "options": ["同意", "拒绝"],
            },
            created_at="2026-12-10T00:03:00Z",
        )
        _add_logged(
            self.forge, self.wl, ref,
            {
                "kind": "confirm", "key": f"confirm:{ask_key}", "by": "用户", "stage": "3.1", "attempt": 1,
                "refs": [ask_key], "decision": "同意", "pr": f"{REPO}#701", "head": head_v1,
            },
            created_at="2026-12-10T00:04:00Z",
        )

        # Exact-head check for merge: head_v2 without Loop: line fails exact-head check on verify_pr_ownership
        folded_m = fold_issue(self.forge.get_issue(ref), OWNER)
        res_drift = verify_pr_ownership(
            {"pr": f"{REPO}#701", "repo": REPO, "head": head_v2, "head_branch": work_br, "base_branch": base_br, "body": ""},
            issue=self.forge.get_issue(ref), issue_ref=ref, folded=folded_m, unit_id="3.1", attempt=1,
            expected_repo=REPO, expected_head_branch=work_br, expected_base_branch=base_br,
            require_exact_head=True, expected_head=head_v2,
        )
        self.assertFalse(res_drift.ok)
        self.assertIn(f"Loop: {ref}", res_drift.reason)

        # Bound historical PR with exact head_v1 succeeds in `cmd_merge`
        out_m = io.StringIO()
        merge_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.cfg_path), "merge", "--action", f"merge:{ref}:3.1#1"]
        )
        with redirect_stdout(out_m):
            rc_m = self._run_in_dir(self.sched_dir, lambda: cmd_merge(merge_args, self.forge, self.cfg, write_log=self.wl))
        self.assertEqual(rc_m, 0)
        self.assertTrue(json.loads(out_m.getvalue())["merged"])

        # Unowned PR (no Loop: and no matching ledger binding) fails merge with remedy, and recovers once Loop: line is added
        ref2, _, wb2, bb2, _ = self._seed_unit()
        self.forge.set_pr(
            ref2, "3.1#1", repo=REPO, pr_id=f"{REPO}#702", head=head_v1,
            branch=wb2, base_branch=bb2, state="open", body="",
            required_ci={"build": "pass", "test": "pass"},
        )
        _add_logged(
            self.forge, self.wl, ref2,
            {
                "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                "delivery_pr": {"pr": f"{REPO}#999", "head": head_v1},
            },
            created_at="2026-12-10T00:01:00Z",
        )
        hyd2 = hydrate_issue_prs(self.forge, self.forge.get_issue(ref2), OWNER, write_log=self.wl)
        self.assertIn(f"Loop: {ref2}", hyd2["prs"]["3.1#1"].get("ownership_error", ""))

        # Adding `Loop: <ref2>` immediately clears ownership error
        self.forge.set_pr(
            ref2, "3.1#1", repo=REPO, pr_id=f"{REPO}#702", head=head_v1,
            branch=wb2, base_branch=bb2, state="open", body=f"已补溯源\n\nLoop: {ref2}",
            required_ci={"build": "pass", "test": "pass"},
        )
        hyd2_fixed = hydrate_issue_prs(self.forge, self.forge.get_issue(ref2), OWNER, write_log=self.wl)
        self.assertIsNone(hyd2_fixed["prs"]["3.1#1"].get("ownership_error"))

    def test_entry6_obsolete_pr_cleanup_refuses_to_close_unowned_pr_and_emits_warning(self) -> None:
        ref, iss, work_br, base_br, _ = self._seed_unit()
        new_br = default_work_branch(iss, "3.1", 2)
        assert new_br is not None
        # Ordinary unowned PR sitting on old branch without Loop: or ledger binding
        self.forge.set_pr(
            ref, "3.1#1", repo=REPO, pr_id=f"{REPO}#801", head="a" * 40,
            branch=work_br, base_branch=base_br, state="open", body="",
        )
        b2, _ = _brief_rec(ref, self.home, "3.1", 2, branch=new_br)
        _add_logged(self.forge, self.wl, ref, b2)

        folded = fold_issue(self.forge.get_issue(ref), OWNER)
        closed, warnings = cleanup_obsolete_prs_for_unit(
            self.forge, self.forge.get_issue(ref), folded, "3.1",
            current_attempt=2, current_branch=new_br, reason="新血统清理",
        )
        self.assertEqual(closed, [])
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["stage"], "ownership_mismatch")
        self.assertIn(f"Loop: {ref}", warnings[0]["error"])
        self.assertEqual(self.forge.get_pr(ref, "3.1#1")["state"], "open")

        # Once PR carries canonical `Loop: <ref>`, cleanup closes it cleanly
        self.forge.set_pr(
            ref, "3.1#1", repo=REPO, pr_id=f"{REPO}#801", head="a" * 40,
            branch=work_br, base_branch=base_br, state="open", body=f"Loop: {ref}",
        )
        closed2, warnings2 = cleanup_obsolete_prs_for_unit(
            self.forge, self.forge.get_issue(ref), folded, "3.1",
            current_attempt=2, current_branch=new_br, reason="新血统清理",
        )
        self.assertEqual(warnings2, [])
        self.assertEqual(len(closed2), 1)
        self.assertEqual(self.forge.get_pr(ref, "3.1#1")["state"], "closed")

    def test_fixture_defaults_only_inject_loop_line_on_initial_creation(self) -> None:
        ref = self.forge.create_issue(REPO, "夹具测试", "正文", OWNER, labels=["loop"])["ref"]
        # Initial set_pr without body injects `Loop: <ref>`
        p1 = self.forge.set_pr(ref, "3.1#1", pr_id=f"{REPO}#901", head="a" * 40)
        self.assertEqual(p1["body"], f"Loop: {ref}")

        # Explicit empty body stays empty, and subsequent update without body preserves empty body
        p2 = self.forge.set_pr(ref, "3.1#2", pr_id=f"{REPO}#902", head="a" * 40, body="")
        self.assertEqual(p2["body"], "")
        p2_upd = self.forge.set_pr(ref, "3.1#2", pr_id=f"{REPO}#902", head="b" * 40)
        self.assertEqual(p2_upd["body"], "")

        # add_repo_pr defaults to empty body
        p_ext = self.forge.add_repo_pr(REPO, pr_id=f"{REPO}#903", head="c" * 40)
        self.assertEqual(p_ext["body"], "")

        # Harness.set_pr_state injects on initial creation and preserves body on update
        with tempfile.TemporaryDirectory() as td:
            h = Harness(Path(td), scenario_id="TEST-FIXTURE")
            h_ref = h.new_issue("夹具单")
            h.set_pr_state(h_ref, "3.1#1")
            h.forge.reload()
            self.assertEqual(h.forge.get_pr(h_ref, "3.1#1")["body"], f"Loop: {h_ref}")
            h.set_pr_state(h_ref, "3.1#2", body="")
            h.forge.reload()
            self.assertEqual(h.forge.get_pr(h_ref, "3.1#2")["body"], "")
            h.set_pr_state(h_ref, "3.1#2", state="open")
            h.forge.reload()
            self.assertEqual(h.forge.get_pr(h_ref, "3.1#2")["body"], "")


if __name__ == "__main__":
    unittest.main()
