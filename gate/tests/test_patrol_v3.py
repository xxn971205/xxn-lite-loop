"""Focused unit tests for PR 2B: 5.5 patrol.py, D1=A, D2=A, sunk anomaly view write-protection,
1st-round lag vs 2nd-round mismatch (Condition 2), host-contradict unchanged (Condition 3),
15m bell reminders, partial-repo completeness guard, and read-only H7 tri-state."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from xxn_lite_loop import loop as loop_cli  # noqa: E402
from xxn_lite_loop.commands_partner import cmd_design, cmd_sync  # noqa: E402
from xxn_lite_loop.engine import evaluate_issue, fold_issue, running_session_stop_reason  # noqa: E402
from xxn_lite_loop.forge import ForgeError  # noqa: E402
from xxn_lite_loop.patrol import PatrolRuntimeStore, cmd_patrol  # noqa: E402
from xxn_lite_loop.patrol_runtime import _collect_management_context_reminders  # noqa: E402
from xxn_lite_loop.skills_catalog import METHODS_REPO_DIR, check_no_host_or_model_binding  # noqa: E402
from xxn_lite_loop.schema import render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402
from xxn_lite_loop.write_ops import _sync_labels_and_ledger, canonical_ledger_view_digest, record_entry  # noqa: E402

OWNER = "alice"
REPO = "org/app"

VALID_DESIGN = """# 需求

## 需求目标
目标

## 范围
### 做
- 项1
### 不做
- 无

## 验收标准
- AC-1 标准1

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |
| --- | --- | --- | --- | --- | --- |
| TE-1 | 场景1 | 步骤1 | 期望1 | 单测 | AC-1 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| --- | --- | --- | --- |
| S-1 | 实现 | 判定1 | org/app |

## 涉及仓库
- 主仓：org/app
"""


class TestPatrolV3AndD2A(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "loop-home"
        for role in ("搭档", "调度", "巡检"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / "forge.json"
        self.wl = JsonlWriteLogStore(path=self.home / "write-log.jsonl")
        self.config: dict[str, Any] = {"owner": OWNER, "repos": [REPO], "_repos_source": "explicit"}
        self.forge = FakeForge(self.store_path)

    def _seed_running_issue(self, title: str, *, at_ts: str | None = None, owner: str = OWNER) -> tuple[str, dict[str, Any]]:
        ts = at_ts or datetime.now(timezone.utc).isoformat()
        iss = self.forge.create_issue(REPO, title, VALID_DESIGN, owner, labels=["loop"])
        ref = iss["ref"]
        import hashlib
        bhash = hashlib.sha256(VALID_DESIGN.encode("utf-8")).hexdigest()[:12]
        recs = [
            {"v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "owner": owner, "source": "用户", "repos": [REPO], "brought": {"需求说明": "正文"}, "at": ts},
            {"v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "origin": "用户", "hash": bhash, "at": ts},
            {"v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "tier": "直行", "stages": [{"id": "3.1", "name": "交付", "task": "交付", "done_when": ["C1"]}], "gates": {"进入阶段交付": "自动"}, "confirm": {"确认开工": "关", "合并进基线": "关"}, "retro": False, "at": ts},
            {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on", "at": ts},
            {"v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": [], "title": f"{title}·3.1", "session": "阶段", "done_when": ["C1"], "branch": f"loopwork/org+app-{iss['number']}-3.1-r1", "at": ts},
        ]
        for r in recs:
            c = self.forge.add_comment(ref, render_record_comment(title, r, r["kind"]), author=owner, created_at=ts)
            self.wl.append(ref, c, r)
        self.forge.set_session(f"{ref}:brief:3.1#1", state="running", turns=1, context_pct=20, last_activity_at=ts)
        return ref, self.forge.get_issue(ref)

    def _run_patrol(
        self, cli_args: list[str], *, forge: Any | None = None, config: dict[str, Any] | None = None,
        expected_rc: int = 0,
    ) -> dict[str, Any]:
        args = loop_cli.build_parser().parse_args(["patrol", *cli_args])
        out = io.StringIO()
        prev = os.getcwd()
        try:
            os.chdir(self.home / "roles" / "巡检")
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                with contextlib.redirect_stdout(out):
                    rc = cmd_patrol(args, forge or self.forge, config or self.config, write_log=self.wl, host_store=forge or self.forge)
        finally:
            os.chdir(prev)
        self.assertEqual(rc, expected_rc, out.getvalue())
        return json.loads(out.getvalue())

    def test_child_owner_patrol_writeback(self) -> None:
        self.config.update(repos=["org/gh-main"], repos_config={REPO: {"forge": "gitlab", "owner": "alice.smith"}})
        self.forge.owner_config = self.config
        ref, _ = self._seed_running_issue("Child", owner="alice.smith")
        self.forge.set_session(f"{ref}:brief:3.1#1", state="exited")
        with self.subTest("scan"):
            self.assertTrue(self._run_patrol(["--issue", ref, "--dry-run"])["would_record"])
        with self.subTest("write"):
            findings = self._run_patrol([])["findings"]
            self.assertIn((ref, "失联"), [(f["issue"], f["finding"]) for f in findings])
            self._assert_patrol_logged(ref, "失联")
        with self.subTest("record-finding"):
            ref, _ = self._seed_running_issue("Step2", owner="alice.smith")
            args = ["--issue", ref, "--record-finding", "偏离", "--target", "brief:3.1#1", "--evidence", '{"note":"drift"}']
            self.assertTrue(self._run_patrol(args)["recorded"])
            self.assertEqual(self._run_patrol(args)["status"], "已存在")
            self._assert_patrol_logged(ref, "偏离")
        self.assertEqual(self.config["owner"], OWNER)

    def _assert_patrol_logged(self, ref: str, finding: str) -> None:
        key = f"patrol:brief:3.1#1:{finding}:1"
        entries = [e for e in self.wl.load_all_entries() if e["issue"] == ref and e["key"] == key]
        self.assertEqual(len(entries), 1)
        comments = self.forge.get_issue(ref)["comments"]
        self.assertEqual([c["author"] for c in comments if c["id"] == entries[0]["comment_id"]], ["alice.smith"])

    def test_prescreen_keys(self):
        from xxn_lite_loop.patrol import _prescreen_keys

        unit = dict(issue="org/app#1", unit="3.1", attempt=2)
        ask = dict(issue="org/app#1", type="bell_reminder", to="搭档")
        report = dict(findings=[unit], suspects=[unit], would_record=[unit, dict(issue="a", finding="对账不符", target="issue")],
            reminders=[unit, dict(ask, ref="ask:a"), dict(ask, fq_key="ask:b"), dict(ask, action_key="act"),
                       dict(type="management_context_high", session_key="s"), dict(type="new", value=1)],
            takeover_pending=[dict(issue="b")], view_sync=[dict(issue="a", status="tampered"), dict(status="in_sync")],
            patrol_should_stop=True, partner_handoff_user_waits=[dict(fq_key="ask:c")],
            session_diagnostics=[dict(issue="a", activity_unavailable=True)])
        keys = _prescreen_keys(report)
        self.assertEqual(len(keys), 12, keys)
        self.assertEqual({k["ref"] for k in keys if k["group"] == "wait_reminder"}, {"ask:a", "ask:b"})
        for item in report["reminders"]:
            item["elapsed_minutes"] = 50
        self.assertEqual(keys, _prescreen_keys(report))

    def test_prescreen_without_host_registry_and_with_damaged_registry(self):
        from xxn_lite_loop.host_sessions import resolve_host_session_store
        from xxn_lite_loop.schema import ValidationError

        args = loop_cli.build_parser().parse_args(["patrol", "--dry-run", "--prescreen", "--json"])
        missing = resolve_host_session_store(args, self.config, env={}, home_dir=self.home)
        snapshot = self.home / "host-sessions.json"
        with contextlib.chdir(self.root), mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            for force, expected in ((False, 0), (False, 10), (True, 0)):
                args.force = force
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    rc = cmd_patrol(args, self.forge, self.config, write_log=self.wl, host_store=missing)
                self.assertEqual(rc, expected)
                self.assertTrue(json.loads(out.getvalue())["patrol_should_stop"])
            snapshot.write_text("{", encoding="utf-8")
            damaged = resolve_host_session_store(args, self.config, env={}, home_dir=self.home)
            with self.assertRaises(ValidationError):
                cmd_patrol(args, self.forge, self.config, write_log=self.wl, host_store=damaged)

    def test_prescreen_static_cooldown_and_session_replacement(self):
        from xxn_lite_loop.patrol import _prescreen

        now = datetime.now(timezone.utc)
        store = PatrolRuntimeStore(path=self.home / "state/patrol-runtime.json")
        for minute, sid, expected in ((0, "partner-s1", 0), (15, "partner-s1", 10), (30, "partner-s1", 10),
                                      (45, "partner-s1", 10), (60, "partner-s1", 0), (75, "partner-s2", 0)):
            session = dict(state="running", session_id=sid, context_pct=80 if minute else 72, turns=minute)
            reminders, _ = _collect_management_context_reminders({"partner:a": session}, context_pct_threshold=70)
            report = dict(interval_minutes=15, reminders=reminders)
            self.assertEqual(_prescreen(report, store, force=False, now=now + timedelta(minutes=minute)), expected)
            self.assertEqual(report["prescreen"]["cooldown_seconds"], 3600)
            self.assertEqual(report["prescreen"]["keys"][0]["session_id"], sid)

    def test_prescreen_retains_high_context_during_live_patrol_cooldown(self):
        start = datetime.now(timezone.utc)
        flags = ["--dry-run", "--prescreen", "--json"]
        self.forge.set_session("partner:a", state="running", session_id="partner-s1", context_pct=72)

        def run(seconds, expected, *, live=False):
            with mock.patch("xxn_lite_loop.patrol.datetime", wraps=datetime) as clock:
                clock.now.return_value = start + timedelta(seconds=seconds)
                return self._run_patrol([] if live else flags, expected_rc=expected)

        run(0, 0)
        self.assertEqual(run(5, 0, live=True)["reminders"][0]["session_id"], "partner-s1")
        self.forge.set_session("partner:a", context_pct=80)
        self.assertEqual(run(900, 10)["reminders"], [])
        run(1800, 10)
        run(2700, 10)
        run(3600, 0)
        self.forge.set_session("partner:a", context_pct=30)
        run(3610, 10)
        self.forge.set_session("partner:a", context_pct=80)
        run(3620, 0)

    def test_prescreen_active_repeats_prunes_and_wakes_on_recurrence(self):
        from xxn_lite_loop.patrol import _prescreen

        now = datetime.now(timezone.utc)
        store = PatrolRuntimeStore(path=self.home / "state/patrol-runtime.json")
        path = store.path.with_name("patrol-prescreen-state.json")
        static = dict(type="management_context_high", session_key="partner:a")
        active = dict(type="bell_reminder", to="调度", issue="org/app#1", action_key="open:org/app#1:3.1#1")
        report = dict(interval_minutes=15, reminders=[static, active])

        def run(minute):
            return _prescreen(report, store, force=False, now=now + timedelta(minutes=minute))

        self.assertEqual(run(0), 0)
        self.assertEqual(run(15), 0)
        report["reminders"] = [static]
        self.assertEqual(run(16), 10)
        saved = json.loads(path.read_text(encoding="utf-8"))["scopes"]["global"]
        self.assertEqual(saved["last_wake_at"], (now + timedelta(minutes=15)).isoformat())
        self.assertEqual([k["group"] for k in saved["keys"]], ["mgmt_reminder"])
        report["reminders"].append(active)
        self.assertEqual(run(17), 0)
        report["reminders"] = []
        self.assertEqual(run(18), 10)
        report["reminders"] = [static]
        self.assertEqual(run(19), 0)

    def test_prescreen_diagnostics_cooldown(self):
        from xxn_lite_loop.patrol import _prescreen

        now = datetime.now(timezone.utc)
        store = PatrolRuntimeStore(path=self.home / "state/patrol-runtime.json")
        grace = dict(issue="org/app#1", target="brief:3.1#1", transient_grace_active=True,
                     remaining_seconds=90, reason="剩余 90s")
        activity = dict(issue="org/app#2", target="brief:3.1#1", activity_unavailable=True, turns=3)
        suspended = dict(issue="org/app#3", target="brief:3.1#1", paused_suspended=True)
        report = dict(interval_minutes=5, session_diagnostics=[grace, activity, suspended])
        self.assertEqual(_prescreen(report, store, force=False, now=now), 0)
        self.assertIn(dict(group="paused_suspended", issue="org/app#3", target="brief:3.1#1"),
                      report["prescreen"]["keys"])
        grace.update(remaining_seconds=30, reason="剩余 30s")
        activity.update(turns=5)
        self.assertEqual(_prescreen(report, store, force=False, now=now + timedelta(minutes=1)), 10)
        grace.update(target="brief:3.2#1")
        self.assertEqual(_prescreen(report, store, force=False, now=now + timedelta(minutes=2)), 0)

    def test_prescreen_cli_shared_state_and_checker(self):
        from gate.checker.indep_checker import check_after_write
        from gate.tests.claim_git_helpers import init_offline_repo, run_git

        main, _ = init_offline_repo(self.root, "app", remote_url=f"https://github.com/{REPO}.git")
        self.config["repos_config"] = {REPO: {"local_path": str(main)}}
        wt = self.root / "wt"
        run_git(main, "worktree", "add", "--detach", str(wt), "HEAD")
        self.forge.save()
        cfg = self.home / ".loop-config.json"
        cfg.write_text(json.dumps(self.config), encoding="utf-8")
        state = self.home / "state/patrol-prescreen-state.json"
        patrol = self.home / "roles/巡检"

        def run(cwd, expected, *flags):
            argv = ["patrol", "--dry-run", "--prescreen", "--json", *flags]
            before = self.store_path.read_bytes(), self.wl.path.read_bytes() if self.wl.path.exists() else None
            out, err = io.StringIO(), io.StringIO()
            with contextlib.chdir(cwd), mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = loop_cli.main(["--store", str(self.store_path), *argv])
            self.assertEqual(rc, expected, (out.getvalue(), err.getvalue()))
            after = self.store_path.read_bytes(), self.wl.path.read_bytes() if self.wl.path.exists() else None
            self.assertEqual(before, after)
            check_after_write(self.forge, self.home, OWNER, ["loop", "--store", str(self.store_path), *argv], cwd, dict(
                rc=rc, stdout=out.getvalue(), stderr=err.getvalue(), git_changed=before != after), config=self.config)

        run(patrol, 0)
        self.assertTrue(state.is_file())
        run(self.root, 10)
        run(main, 10)
        run(wt, 1)
        expired = json.loads(state.read_text(encoding="utf-8"))
        expired["scopes"]["global"]["last_wake_at"] = "2000-01-01T00:00:00Z"
        state.write_text(json.dumps(expired), encoding="utf-8")
        run(main, 0)
        run(self.root, 0, "--force")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(loop_cli.main(["patrol", "--prescreen"]), 1)
            self.assertIn("--dry-run", err.getvalue())
        for role in ("搭档", "调度"):
            run(self.home / "roles" / role, 1)
        self._seed_running_issue("mismatch")
        entries = self.wl.load_all_entries()
        entries[0]["digest"] = "0" * len(entries[0]["digest"])
        self.wl.path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
        run(patrol, 0)
        self.assertIn("issue_finding", state.read_text(encoding="utf-8"))
        run(self.root, 10)
        from gate.tests.fs_fixtures import write_bytes_exact, assert_bytes_unchanged
        for raw in (b"{", b"\xff", b'{"v":2,"scopes":[]}'):
            write_bytes_exact(state, raw)
            run(self.root, 0)
            run(self.root, 0, "--force")
            assert_bytes_unchanged(state, raw)

    def test_persistent_view_lag_round1_no_stop_round2_upgrades_before_stop(self) -> None:
        """DaBiaoshi Condition 2: Round 1 refresh failure does NOT declare 对账不符 or stop session; Round 2 upgrades to 对账不符."""
        ref, _ = self._seed_running_issue("PersistentLag")
        # Force stale labels and make Round 1 update_issue fail transiently so refresh cannot heal on Round 1
        with mock.patch.object(self.forge, "update_issue", side_effect=ForgeError("transient view lag")):
            r1 = self._run_patrol(["--issue", ref])
        self.assertEqual(r1["findings"], [], r1)
        self.assertEqual(r1["view_sync"][0]["status"], "lag_pending_round2", r1)

        # After Round 1 lag, running session MUST NOT be stopped!
        folded_r1 = fold_issue(self.forge.get_issue(ref), OWNER)
        acts_r1, _ = evaluate_issue(folded_r1, self.config, host_sessions=self.forge.query_sessions().sessions)
        self.assertEqual(acts_r1, [], "Round 1 lag must NOT stop running session")

        # Round 2 still mismatched -> upgrades to patrol(对账不符), which THEN triggers D2=A stop-first!
        r2 = self._run_patrol(["--issue", ref])
        self.assertTrue(any(f["finding"] == "对账不符" for f in r2["findings"]), r2)
        self.assertEqual(r2["view_sync"][0]["status"], "mismatch_round2", r2)
        folded_r2 = fold_issue(self.forge.get_issue(ref), OWNER)
        acts_r2, _ = evaluate_issue(folded_r2, self.config, host_sessions=self.forge.query_sessions().sessions)
        self.assertEqual(len(acts_r2), 1)
        self.assertEqual(acts_r2[0]["type"], "结束会话", acts_r2)

    def test_sunk_anomaly_view_write_protection_across_record_sync_and_design(self) -> None:
        """All 3 write entrypoints (`record_entry`, `cmd_sync`, `cmd_design`) skip label/ledger overwrite on active anomaly."""
        ref, _ = self._seed_running_issue("AnomalyFreeze")
        # Plant a distinct loop label (`loop:待复盘`) & an active patrol(对账不符)
        self.forge.update_issue(ref, labels=["loop", "loop:待复盘"])
        pat_rec = {
            "v": 1, "kind": "patrol", "key": "patrol:issue:对账不符:1", "by": "巡检",
            "stage": "", "refs": [], "finding": "对账不符", "target": "issue",
            "evidence": [{"reason": "tampered"}], "at": datetime.now(timezone.utc).isoformat(),
        }
        c = self.forge.add_comment(ref, render_record_comment("AnomalyFreeze", pat_rec, "异常"), author=OWNER)
        self.wl.append(ref, c, pat_rec)

        prev = os.getcwd()
        try:
            os.chdir(self.home / "roles" / "搭档")
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                # 1. record_entry skips derived view refresh & flags view_sync_skipped_due_to_anomaly
                r_res = record_entry(
                    self.forge, self.config, ref, "run",
                    {"key": "run:2", "stage": "", "refs": [], "state": "off"},
                    "停工", cwd=os.getcwd(), write_log=self.wl,
                )
                self.assertTrue(r_res.get("view_sync_skipped_due_to_anomaly"), r_res)
                self.assertIn("loop:待复盘", self.forge.get_issue(ref)["labels"])

                # 2. cmd_sync skips derived view refresh & flags view_sync_skipped_due_to_anomaly
                out_sync = io.StringIO()
                with contextlib.redirect_stdout(out_sync):
                    cmd_sync(loop_cli.build_parser().parse_args(["sync", "--issue", ref]), self.forge, self.config, write_log=self.wl)
                sync_payload = json.loads(out_sync.getvalue())
                self.assertTrue(sync_payload.get("view_sync_skipped_due_to_anomaly"), sync_payload)
                self.assertIn("loop:待复盘", self.forge.get_issue(ref)["labels"])

                # 3. cmd_design preserves anomaly labels/ledger (does NOT overwrite derived views)
                d_file = self.root / "design-v2.md"
                d_file.write_text(VALID_DESIGN + "\n补充一句\n", encoding="utf-8")
                out_des = io.StringIO()
                with contextlib.redirect_stdout(out_des):
                    cmd_design(
                        loop_cli.build_parser().parse_args(["design", "--issue", ref, "--file", str(d_file)]),
                        self.forge, self.config, write_log=self.wl,
                    )
                self.assertTrue(json.loads(out_des.getvalue()).get("view_sync_skipped_due_to_anomaly"))
                self.assertIn("loop:待复盘", self.forge.get_issue(ref)["labels"])
        finally:
            os.chdir(prev)

    def test_first_patrol_detects_ledger_body_tamper_after_normal_sync(self) -> None:
        """R1-2 / Q1-2: Normal `_sync_labels_and_ledger` persists `last_synced_view_digest` so manual ledger-body tampering
        BEFORE the very first patrol is immediately caught as `tampered` and NEVER overwritten."""
        ref, _ = self._seed_running_issue("FirstPatrolTamper")
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
            sync_res = _sync_labels_and_ledger(self.forge, ref, OWNER, write_log=self.wl)
        self.assertTrue(sync_res.get("synced"))
        # Manually tamper the ledger comment's human body BEFORE any patrol has ever run
        iss = self.forge.get_issue(ref)
        ledger_c = next(c for c in iss["comments"] if '"kind":"ledger"' in c["body"])
        tampered_body = ledger_c["body"].replace("生命周期：", "人工私改生命周期：")
        self.forge.update_comment(ref, int(ledger_c["id"]), tampered_body)

        p1 = self._run_patrol(["--issue", ref])
        self.assertTrue(any(f["finding"] == "对账不符" for f in p1["findings"]), p1)
        self.assertTrue(any(v["status"] == "tampered" for v in p1["view_sync"]), p1)
        cur_ledger = next(c for c in self.forge.get_issue(ref)["comments"] if c["id"] == ledger_c["id"])
        self.assertIn("人工私改生命周期：", cur_ledger["body"])

    def test_d2a_late_delivery_stop_fail_wait_and_host_contradict_unchanged(self) -> None:
        """DaBiaoshi Condition 3 (host-contradict unchanged) + D2=A stop-fail wait & late-delivery trigger."""
        ref, _ = self._seed_running_issue("D2AEdge")
        # 1) Host contradiction emits immediate host-contradict bell WITHOUT stopping sessions
        bad_host = {f"{ref}:brief:3.1#1": {"state": "running"}, f"{ref}:brief:3.2#1": {"state": "running"}}
        folded = fold_issue(self.forge.get_issue(ref), OWNER)
        acts_hc, _ = evaluate_issue(folded, self.config, host_sessions=bad_host)
        self.assertEqual(len(acts_hc), 1)
        self.assertEqual(acts_hc[0]["type"], "记门铃并敲门铃")
        self.assertIn("host-contradict:", acts_hc[0]["for"])

        # 2) Add patrol(对账不符) -> running_session_stop_reason returns non-None (late delivery trigger!)
        pat_rec = {
            "v": 1, "kind": "patrol", "key": "patrol:issue:对账不符:1", "by": "巡检",
            "stage": "", "refs": [], "finding": "对账不符", "target": "issue",
            "evidence": [{"reason": "x"}], "at": datetime.now(timezone.utc).isoformat(),
        }
        c = self.forge.add_comment(ref, render_record_comment("D2AEdge", pat_rec, "异常"), author=OWNER)
        self.wl.append(ref, c, pat_rec)
        folded2 = fold_issue(self.forge.get_issue(ref), OWNER)
        att = folded2.unit_attempts["3.1"][1]
        stop_trig = running_session_stop_reason(folded2, "3.1", att)
        self.assertIsNotNone(stop_trig)
        self.assertIn("reconcile-mismatch:", stop_trig[0])

        # 3) If stop-fail bell exists for the running session -> evaluate_issue waits (0 actions, does NOT emit reconcile bell yet!)
        sf_tag = f"stop-fail:{ref}:3.1#1"
        sf_rec = {
            "v": 1, "kind": "bell", "key": f"bell:{sf_tag}", "by": "调度",
            "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "to": "搭档", "for": sf_tag,
            "at": datetime.now(timezone.utc).isoformat(),
        }
        c_sf = self.forge.add_comment(ref, render_record_comment("D2AEdge", sf_rec, "停失败"), author=OWNER)
        self.wl.append(ref, c_sf, sf_rec)
        folded3 = fold_issue(self.forge.get_issue(ref), OWNER)
        acts_sf, waits_sf = evaluate_issue(folded3, self.config, host_sessions=self.forge.query_sessions().sessions)
        self.assertEqual(acts_sf, [], acts_sf)
        self.assertTrue(any(w.get("on") == "搭档" and "stop-fail" in str(w.get("ref")) for w in waits_sf), waits_sf)

    def test_15m_bell_reminder_dedup_partial_repo_guard_and_h7_tristate(self) -> None:
        """15m bell reminder (scheduler + partner), deduped in patrol-runtime.json, partial repo -> patrol_should_stop=None, H7 tri-state."""
        old_30m = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
        iss = self.forge.create_issue(REPO, "ReminderTest", VALID_DESIGN, OWNER, labels=["loop"])
        ref = iss["ref"]
        import hashlib
        bhash = hashlib.sha256(VALID_DESIGN.encode("utf-8")).hexdigest()[:12]
        for r in (
            {"v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "owner": OWNER, "source": "用户", "repos": [REPO], "brought": {"需求说明": "正文"}, "at": old_30m},
            {"v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "origin": "用户", "hash": bhash, "at": old_30m},
            {"v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "tier": "直行", "stages": [{"id": "3.1", "name": "交付", "task": "交付", "done_when": ["C1"]}], "gates": {"进入阶段交付": "自动"}, "confirm": {"确认开工": "关", "合并进基线": "关"}, "retro": False, "at": old_30m},
            {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on", "at": old_30m},
        ):
            c = self.forge.add_comment(ref, render_record_comment("ReminderTest", r, r["kind"]), author=OWNER, created_at=old_30m)
            self.wl.append(ref, c, r)

        # Partial repo inferred -> scope="partial_repo_inferred", patrol_should_stop=None
        partial_cfg = {"owner": OWNER, "repos": [REPO], "_repos_source": "inferred_cwd"}
        p1 = self._run_patrol([], config=partial_cfg)
        self.assertEqual(p1["scope"], "partial_repo_inferred", p1)
        self.assertIsNone(p1["patrol_should_stop"])
        self.assertTrue(any(r["type"] == "bell_reminder" and r["to"] == "调度" for r in p1["reminders"]), p1)

        # Immediate 2nd run: 15m bell reminder is deduped via patrol-runtime.json!
        p2 = self._run_patrol([], config=partial_cfg)
        self.assertFalse(any(r["type"] == "bell_reminder" and r["to"] == "调度" for r in p2["reminders"]), p2)
        self.assertNotIn("host_capabilities", p2)

        # Canonical digest ignores dynamic `at` timestamp
        d1 = canonical_ledger_view_digest(["b", "a"], {"kind": "ledger", "at": "2026-01-01T00:00:00Z"}, "body")
        d2 = canonical_ledger_view_digest(["a", "b"], {"kind": "ledger", "at": "2026-12-31T23:59:59Z"}, "body  \n")
        self.assertEqual(d1, d2)

    def test_r2_regressions_follow_stop_legacy_items_sig_locked_runtime_and_retro_ended_tamper(self) -> None:
        """Direct regression coverage for R2-1 (follow 停), R2-2/Q2-2 (shared locked PatrolRuntimeStore),
        R2-3/Q2-1 (legacy `{"items": [...]}` replay without --obs-id), and R2-4 (closed awaiting-retro spoofed loop:已结束)."""
        # 1) R2-1: follow(停) with host exited & stopped writeback pending -> regular patrol emits NO 失联 & Step 2 -> 已失效
        ref1, _ = self._seed_running_issue("FollowStopR21")
        now_iso = datetime.now(timezone.utc).isoformat()
        for r in (
            {"v": 1, "kind": "follow", "key": "follow:开始:1", "by": "搭档", "stage": "", "refs": [], "action": "开始", "group": "g1", "at": now_iso},
            {"v": 1, "kind": "brief", "key": "brief:跟进#1", "by": "调度", "stage": "跟进", "attempt": 1, "refs": ["follow:开始:1"], "session": "跟进", "workdir": str(self.home / "roles" / "跟进"), "done_when": ["done"], "at": now_iso},
            {"v": 1, "kind": "follow", "key": "follow:停:2", "by": "搭档", "stage": "", "refs": [], "action": "停", "group": "g1", "at": now_iso},
        ):
            c = self.forge.add_comment(ref1, render_record_comment("FollowStopR21", r, r["kind"]), author=OWNER)
            self.wl.append(ref1, c, r)
        self.forge.set_session(f"{ref1}:brief:跟进#1", state="exited", exit_reason="stopped_by_scheduler")
        p_fol = self._run_patrol(["--issue", ref1])
        self.assertFalse(any(f.get("target") == "brief:跟进#1" and f.get("finding") == "失联" for f in p_fol["findings"]), p_fol)
        r_fol_s2 = self._run_patrol(
            ["--issue", ref1, "--record-finding", "偏离", "--target", "brief:跟进#1", "--evidence", '{"note":"late"}']
        )
        self.assertEqual(r_fol_s2["status"], "已失效", r_fol_s2)
        self.assertFalse(r_fol_s2["recorded"])

        # 2) R2-3 / Q2-1: Legacy R1 stored `{"items": ["same", "evidence"]}` (no evidence_sig) replayed WITHOUT --obs-id -> 已存在
        legacy_pat = {
            "v": 1, "kind": "patrol", "key": "patrol:brief:3.1#1:偏离:1", "by": "巡检",
            "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"],
            "finding": "偏离", "target": "brief:3.1#1",
            "evidence": {"items": ["same", "evidence"]}, "at": now_iso,
        }
        warn_at = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
        warn_bell = {
            "v": 1, "kind": "bell", "key": f"bell:patrol-warn:{ref1}:{legacy_pat['key']}", "by": "调度",
            "stage": "3.1", "attempt": 1, "refs": [legacy_pat["key"]],
            "to": "搭档", "for": f"patrol-warn:{ref1}:{legacy_pat['key']}", "at": warn_at,
        }
        for r in (legacy_pat, warn_bell):
            c = self.forge.add_comment(ref1, render_record_comment("FollowStopR21", r, r["kind"]), author=OWNER)
            self.wl.append(ref1, c, r)
        later_ts = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        r_rep = self._run_patrol(
            [
                "--issue", ref1, "--record-finding", "偏离", "--target", "brief:3.1#1",
                "--observed-at", later_ts, "--evidence", '{"items":["same","evidence"]}',
            ]
        )
        self.assertEqual(r_rep["status"], "已存在", r_rep)
        self.assertFalse(r_rep["recorded"])

        # 3) R2-2 / Q2-2: Concurrent sync + PatrolRuntimeStore update share the exact same file lock (zero lost updates)
        import threading
        ref2, _ = self._seed_running_issue("ConcurrentSyncB")
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
            rt_store = PatrolRuntimeStore(fallback_dir=self.home)
            rt_store.update(reminded_bells={"bell:k1": now_iso}, issue_updates={ref2: {"last_synced_view_digest": "seed-b"}})
            errors: list[BaseException] = []
            def _sync_a() -> None:
                try:
                    for _ in range(5):
                        _sync_labels_and_ledger(self.forge, ref1, OWNER, write_log=self.wl)
                except BaseException as exc:
                    errors.append(exc)
            def _upd_b() -> None:
                try:
                    for i in range(5):
                        rt_store.update(issue_updates={ref2: {"last_synced_view_digest": f"dig-b-{i}"}}, reminded_bells={f"bell:b:{i}": now_iso})
                except BaseException as exc:
                    errors.append(exc)
            t1, t2 = threading.Thread(target=_sync_a), threading.Thread(target=_upd_b)
            t1.start(); t2.start(); t1.join(); t2.join()
            self.assertEqual(errors, [])
            rt_final = rt_store.load_all()
        self.assertIn(ref1, rt_final["issues"])
        self.assertEqual(rt_final["issues"][ref2]["last_synced_view_digest"], "dig-b-4")
        self.assertIn("bell:k1", rt_final["reminded_bells"])
        self.assertIn("bell:b:4", rt_final["reminded_bells"])

        # 4) R2-4: Closed issue awaiting retro (retro=True, retro not ended) with spoofed `loop:已结束` caught by global patrol!
        iss_r = self.forge.create_issue(REPO, "RetroTamperR24", VALID_DESIGN, OWNER, labels=["loop", "loop:已结束"])
        ref_r = iss_r["ref"]
        import hashlib
        bhash = hashlib.sha256(VALID_DESIGN.encode("utf-8")).hexdigest()[:12]
        for r in (
            {"v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "owner": OWNER, "source": "用户", "repos": [REPO], "brought": {"需求说明": "正文"}, "at": now_iso},
            {"v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "origin": "用户", "hash": bhash, "at": now_iso},
            {"v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "tier": "直行", "stages": [{"id": "3.1", "name": "交付", "task": "交付", "done_when": ["C1"]}], "gates": {"进入阶段交付": "自动"}, "confirm": {"确认开工": "关"}, "retro": True, "at": now_iso},
            {"v": 1, "kind": "close", "key": "close", "by": "搭档", "stage": "", "refs": [], "result": "暂停", "summary": "done", "at": now_iso},
        ):
            c = self.forge.add_comment(ref_r, render_record_comment("RetroTamperR24", r, r["kind"]), author=OWNER)
            self.wl.append(ref_r, c, r)
        self.forge.update_issue(ref_r, state="closed")
        self.forge.update_issue(ref1, labels=["loop", "loop:已结束"], state="closed")
        p_r24 = self._run_patrol([])
        self.assertTrue(any(f["issue"] == ref_r and f["finding"] == "对账不符" for f in p_r24["findings"]), p_r24)
        self.assertTrue(any(v["issue"] == ref_r and v["status"] == "tampered" for v in p_r24["view_sync"]), p_r24)
        self.assertIs(p_r24["patrol_should_stop"], False, p_r24)

    def test_management_context_high_reminder_dedup_cooldown_dry_run_and_new_session(self) -> None:
        ref, _ = self._seed_running_issue("MgmtContextDedup")
        self.forge.set_session(f"{ref}:brief:3.1#1", state="running", context_pct=95)
        args = ["--issue", ref, "--dry-run"]
        self.assertFalse(any(f["finding"] == "上下文过长" for f in self._run_patrol(args)["would_record"]))
        enabled = self._run_patrol(args, config={**self.config, "patrol": {"unit_context_pct": 70}})
        self.assertTrue(any(f["finding"] == "上下文过长" for f in enabled["would_record"]))
        self.forge.set_session("role:搭档", state="running", role="搭档", context_pct=75, session_id="partner-s1")

        # 1) --dry-run emits management_context_high without writing patrol-runtime.json
        p_dry = self._run_patrol(["--issue", ref, "--dry-run"])
        self.assertTrue(any(r["type"] == "management_context_high" for r in p_dry["reminders"]), p_dry)
        rt_path = self.home / "state" / "patrol-runtime.json"
        self.assertFalse(rt_path.exists(), "dry-run must not write patrol-runtime.json")

        # 2) Live run 1 emits reminder and persists dedup key in reminded_bells
        p1 = self._run_patrol(["--issue", ref])
        self.assertTrue(any(r["type"] == "management_context_high" and r["session_key"] == "role:搭档" for r in p1["reminders"]), p1)
        rt_after_1 = PatrolRuntimeStore(path=rt_path).load_all()
        self.assertIn("mgmt_context:role:搭档:partner-s1", rt_after_1["reminded_bells"])

        # 3) Immediate live run 2 & dry-run deduplicate the same management session
        p2 = self._run_patrol(["--issue", ref])
        self.assertFalse(any(r["type"] == "management_context_high" for r in p2["reminders"]), p2)
        p2_dry = self._run_patrol(["--issue", ref, "--dry-run"])
        self.assertFalse(any(r["type"] == "management_context_high" for r in p2_dry["reminders"]), p2_dry)

        # 4) After bell_reminder_minutes (15m) elapses, same session reminds again
        old_ts = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
        PatrolRuntimeStore(path=rt_path).update(
            reminded_bells={"mgmt_context:role:搭档:partner-s1": old_ts}
        )
        p3 = self._run_patrol(["--issue", ref])
        self.assertTrue(any(r["type"] == "management_context_high" for r in p3["reminders"]), p3)

        # 5) Immediate replacement session with a new session_id reminds immediately
        self.forge.set_session("role:搭档", state="running", role="搭档", context_pct=78, session_id="partner-s2")
        p4 = self._run_patrol(["--issue", ref])
        self.assertTrue(any(r["type"] == "management_context_high" and r["context_pct"] == 78 for r in p4["reminders"]), p4)

    def test_management_max_turns_dual_threshold_and_partner_method_rules(self) -> None:
        ref, _ = self._seed_running_issue("MgmtMaxTurns")
        rt_path = self.home / "state" / "patrol-runtime.json"

        # 1) turns=59 without context_pct stays below default max_turns=60
        self.forge.set_session("role:搭档", state="running", role="搭档", turns=59, session_id="turn-s1")
        p_below = self._run_patrol(["--issue", ref])
        self.assertFalse(any(r["type"] == "management_context_high" for r in p_below["reminders"]), p_below)

        # 2) turns=60 without context_pct triggers management_context_high and persists cooldown key
        self.forge.set_session("role:搭档", state="running", role="搭档", turns=60, session_id="turn-s1")
        p_hit = self._run_patrol(["--issue", ref])
        hit_rems = [r for r in p_hit["reminders"] if r["type"] == "management_context_high"]
        self.assertEqual(len(hit_rems), 1, p_hit)
        self.assertEqual(hit_rems[0]["session_key"], "role:搭档")
        self.assertEqual(hit_rems[0]["context_pct"], 0)
        self.assertEqual(hit_rems[0]["threshold"], 70)
        self.assertEqual(hit_rems[0]["turns"], 60)
        self.assertEqual(hit_rems[0]["max_turns_threshold"], 60)
        self.assertIn("60 轮", hit_rems[0]["message"])
        self.assertIn("mgmt_context:role:搭档:turn-s1", PatrolRuntimeStore(path=rt_path).load_all()["reminded_bells"])

        # 3) Cooldown deduplicates immediate rerun; new session_id re-triggers immediately
        p_dup = self._run_patrol(["--issue", ref])
        self.assertFalse(any(r["type"] == "management_context_high" for r in p_dup["reminders"]), p_dup)

        self.forge.set_session("role:搭档", state="running", role="搭档", turns=62, session_id="turn-s2")
        p_new = self._run_patrol(["--issue", ref])
        new_rems = [r for r in p_new["reminders"] if r["type"] == "management_context_high"]
        self.assertEqual(len(new_rems), 1, p_new)
        self.assertEqual(new_rems[0]["turns"], 62)

        # 4) Direct helper compatibility: omitted max_turns_threshold, bool/negative turns ignored, dual hit message
        now_dt = datetime.now(timezone.utc)
        rems_legacy, _ = _collect_management_context_reminders(
            {"role:搭档": {"state": "running", "role": "搭档", "context_pct": 75, "turns": 99}},
            context_pct_threshold=70,
            now_dt=now_dt,
        )
        self.assertEqual(len(rems_legacy), 1)
        self.assertNotIn("turns", rems_legacy[0])
        self.assertNotIn("max_turns_threshold", rems_legacy[0])

        rems_bad_turns, _ = _collect_management_context_reminders(
            {
                "role:搭档": {"state": "running", "role": "搭档", "turns": True},
                "role:调度": {"state": "running", "role": "调度", "turns": -5, "context_pct": "bad"},
            },
            context_pct_threshold=70,
            max_turns_threshold=1,
            now_dt=now_dt,
        )
        self.assertEqual(rems_bad_turns, [])

        rems_both, _ = _collect_management_context_reminders(
            {"role:搭档": {"state": "running", "role": "搭档", "context_pct": 80, "turns": 65, "session_id": "dual-1"}},
            context_pct_threshold=70,
            max_turns_threshold=60,
            now_dt=now_dt,
        )
        self.assertEqual(len(rems_both), 1)
        self.assertIn("80%", rems_both[0]["message"])
        self.assertIn("65 轮", rems_both[0]["message"])

        partner_text = (METHODS_REPO_DIR / "partner.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(partner_text.splitlines()), 80)
        self.assertEqual(check_no_host_or_model_binding(partner_text, label="methods/partner.md"), [])
        for phrase in ("loop status --json", "管理会话满量交接", "默认省略阶段", "plan.md", "design.md"):
            self.assertIn(phrase, partner_text)


if __name__ == "__main__":
    unittest.main()
