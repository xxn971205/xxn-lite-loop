import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from gate.checker.indep_checker import check_after_next, check_after_write
from gate.tests.hermetic_env import isolate_loop_environment as setUpModule
from gate.tests.test_d4_ade_reconcile_and_stop_release import OWNER, SessionFixture
from gate.scenarios.r4_scenarios import _open_stage4
from gate.scenarios.r5_scenarios import _open_stage31
from gate.scenarios.run_scenarios import (
    ROLE_PARTNER, ROLE_PATROL, Harness, _receipt_done_md, _receipt_stuck_md, _run_md,
)
from gate.tests.test_status_json import _run_rec
from xxn_lite_loop import commands_session, forge_factory
from xxn_lite_loop.host_sessions import FileHostSessionStore
from xxn_lite_loop.schema import render_record_comment
from xxn_lite_loop.store import FakeForge
from xxn_lite_loop.write_log import JsonlWriteLogStore


class SnapshotTests(SessionFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        (self.home / "preferences.yaml").unlink()
        self.path = self.root / "sessions.json"
        self.calls = 0
        self.refresh_to = {}
        build = forge_factory.build_cli_runtime

        def runtime(*args, **kwargs):
            return replace(build(*args, **kwargs), host_store=self.host)

        self.host = FileHostSessionStore(self.path, refresh_callback=self.refresh)
        self.enterContext(patch.object(forge_factory, "build_cli_runtime", runtime))
        self.enterContext(patch.object(commands_session, "_STOP_RECHECK_SECONDS", 0))

    def snapshot(self, sessions, age=0):
        at = datetime.now(timezone.utc) - timedelta(seconds=age)
        self.path.write_text(json.dumps(dict(v=1, trusted=True, updated_at=at.isoformat(),
                                             sessions=sessions)), encoding="utf-8")

    def refresh(self):
        self.calls += 1
        if self.refresh_to is None:
            return False
        self.snapshot(self.refresh_to)
        return True

    def cli(self, *args, rc=0):
        cwd = self.home / "roles" / ("巡检" if args[0] == "patrol" else "调度")
        actual, out, err = self._run_cli(list(args), cwd=cwd)
        self.assertEqual(actual, rc, (out, err))
        result = json.loads(out)
        forge = FakeForge(self.store_path)
        if args[0] == "next":
            check_after_next(forge, self.home, OWNER, None, result, config=self.config)
        elif args[0] == "stop" or (args[0] == "patrol" and "--dry-run" not in args):
            check_after_write(forge, self.home, OWNER, args, cwd, dict(rc=rc, stdout=out, stderr=err),
                              config=self.config)
        return result

    def test_running_refresh_before_stop_and_replay(self):
        fq, key, marker, _ = self._stop_fixture("tail")
        self.snapshot({fq: {"state": "running"}})
        self.refresh_to = None
        self.assertTrue(self.cli("stop", "--action", key, rc=3)["retryable"])
        self.assertTrue(marker.exists())
        self.refresh_to = {fq: {"state": "exited"}}
        for count in (2, 3):
            self.snapshot({fq: {"state": "running"}})
            result = self.cli("stop", "--action", key)
            self.assertTrue(result["stopped"] and result["host_verified"])
            self.assertNotIn("stop_fail", result)
            self.assertFalse(marker.exists())
            self.assertEqual(self.calls, count)

    def test_running_confirmed(self):
        fq, key, marker, _ = self._stop_fixture("alive")
        self.refresh_to = {fq: {"state": "running"}}
        self.snapshot(self.refresh_to)
        self.assertTrue(self.cli("stop", "--action", key)["bell_key"].startswith("bell:stop-fail"))
        self.assertTrue(marker.exists())
        self.assertEqual(self.calls, 1)

    def paused(self):
        ref, brief = self._seed_stage31_issue()
        forge = FakeForge(self.store_path)
        log = JsonlWriteLogStore(path=self.home / "write-log.jsonl")
        record = dict(v=1, at=datetime.now(timezone.utc).isoformat(), **_run_rec("off", 2))
        comment = forge.add_comment(ref, render_record_comment("暂停", record, "run"), author=OWNER)
        log.append(ref, comment, record)
        return brief["fq_key"]

    def test_paused_exited_or_missing_cools_without_stop(self):
        fq = self.paused()
        now = datetime.now(timezone.utc).isoformat()
        self.snapshot({fq: {"state": "exited", "transient_grace_seconds": 120, "state_changed_at": now}})
        first = self.cli("patrol", "--dry-run", "--prescreen")
        self.assertEqual(first["would_record"], [])
        self.assertEqual(first["prescreen"]["cooldown_seconds"], 3600)
        self.assertTrue(first["session_diagnostics"][0]["paused_suspended"])
        self.snapshot({})
        live = self.cli("patrol", "--ignore-grace")
        self.assertEqual(live["findings"], [])
        self.assertEqual(live["session_diagnostics"], first["session_diagnostics"])
        self.assertFalse(live["patrol_should_stop"])
        self.assertFalse(self.cli("patrol", "--dry-run", "--prescreen", rc=10)["would_record"])
        self.assertEqual(self.calls, 0)
        pending = self.cli("next", "--json")
        self.assertEqual(pending["actions"], [])
        self.assertTrue(pending["patrol_needed"])
        self.assertIn(("巡检", fq), [(w["on"], w["ref"]) for w in pending["waiting"]])

    def test_pause_invalidates_pending_loss_observation(self):
        fq = self.paused()
        self.snapshot({})
        report = self.cli("patrol", "--issue", fq.split(":")[0], "--record-finding", "失联",
                          "--target", "brief:3.1#1", "--evidence", '{"host_state":"missing"}')
        self.assertFalse(report["recorded"])
        self.assertEqual(report["status"], "已失效")

    def test_resume_grace_then_replace_dead_session(self):
        fq = self.paused()
        path = self.root / "resume.json"
        path.write_text('{"state":"on"}', encoding="utf-8")
        rc, out, err = self._run_cli(["record", "run", "--issue", fq.split(":")[0], "--file", str(path),
                                     "--json"], cwd=self.home / "roles" / "搭档")
        self.assertEqual(rc, 0, (out, err))
        now = datetime.now(timezone.utc)
        self.snapshot({fq: {"state": "exited"}})
        self.assertEqual(self.cli("patrol")["findings"], [])
        with patch("xxn_lite_loop.patrol.datetime", wraps=datetime) as clock:
            clock.now.return_value = now + timedelta(seconds=125)
            self.snapshot({fq: {"state": "exited", "transient_grace_seconds": 180,
                                "state_changed_at": now.isoformat()}})
            self.assertFalse(self.cli("patrol", "--dry-run")["would_record"])
            self.snapshot({fq: {"state": "exited"}})
            loss, = self.cli("patrol")["findings"]
        self.assertEqual((loss["finding"], loss["target"]), ("失联", "brief:3.1#1"))
        action, = self.cli("next", "--json")["actions"]
        self.assertEqual(action["key"], "stop:org/app#1:3.1#1")
        self.assertTrue(self.cli("stop", "--action", action["key"])["stopped"])
        reopen, = self.cli("next", "--json")["actions"]
        self.assertEqual(self.cli("brief", "--action", reopen["key"])["key"], "brief:3.1#2")

    def test_resume_skips_pending_stop_and_delivered_briefs(self):
        h = Harness(self.root / "scenario", "pending-stop")
        for delivered in (False, True):
            ref, brief = _open_stage31(h, f"待结束-{delivered}")
            fq = brief["fq_key"]
            if delivered:
                h.submit_receipt(fq, _receipt_done_md(), workdir=brief["workdir"], auto_stop=False)
            else:
                h.crash_host_session(fq)
                self.assertEqual(h.patrol(ref)["findings"][0]["finding"], "失联")
            h.record("run", ref, _run_md("off"), cwd_role=ROLE_PARTNER)
            self.assertEqual(h.next(ref)["actions"][0]["type"], "结束会话")
            self.assertNotIn("resumable_briefs", self.resume(h, ref))
            self.assertTrue(h.stop_delivered(fq)["stopped"])

    def resume(self, h, ref):
        path = h.write_md("resume", _run_md("on"))
        return json.loads(h.cli("record", "run", "--issue", ref, "--file", str(path),
                                "--json", cwd_role=ROLE_PARTNER).stdout)

    def test_resume_original_brief_receipt_and_merge(self):
        h = Harness(self.root / "scenario", "resume")
        ref, brief = _open_stage31(h, "恢复交付", confirm={"合并进基线": "关"})
        fq = brief["fq_key"]
        h.record("run", ref, _run_md("off"), cwd_role=ROLE_PARTNER)
        h.crash_host_session(fq)
        self.assertFalse(h.patrol(ref)["findings"])
        result = self.resume(h, ref)
        self.assertEqual(result["resumable_briefs"], [f"{ref}:brief:3.1#1"])
        h.set_host_session(fq, state="running")
        self.assertFalse(h.patrol(ref)["findings"])
        h.submit_receipt(fq, _receipt_done_md(), workdir=brief["workdir"])
        h.drain_merge_auto_confirm(ref, "3.1", ensure_pr=False)

    def test_prescreen_wakes_once_without_refresh(self):
        fq = self.paused()
        for age, sessions, rc in [(5, {fq: {"state": "running"}}, 0), (6, {}, 10)]:
            self.snapshot(sessions, age)
            report = self.cli("patrol", "--dry-run", "--prescreen", rc=rc)
            self.assertTrue(report["session_diagnostics"][0]["paused_snapshot_stale"])
            self.assertIn("paused_snapshot_stale", {item["group"] for item in report["prescreen"]["keys"]})
            self.assertFalse(report["would_record"])
        self.assertEqual(self.calls, 0)
        self.assertTrue(self.cli("patrol")["session_diagnostics"][0]["paused_suspended"])
        self.assertEqual(self.calls, 1)

    def test_stale_untrusted_or_running_refreshed_once(self):
        fq = self.paused()
        self.refresh_to = {fq: {"state": "running"}}
        for count, age in enumerate((5, 0, 400), 1):
            self.snapshot(self.refresh_to, age)
            self.assertFalse(self.cli("patrol")["findings"])
            self.assertEqual(self.calls, count)

    def test_active_session_cannot_be_lost_before_brief(self):
        _, brief = self._seed_stage31_issue()
        self.snapshot({brief["fq_key"]: {"state": "exited"}}, age=5)
        self.assertFalse(self.cli("patrol", "--dry-run")["would_record"])
        self.refresh_to = {brief["fq_key"]: {"state": "running"}}
        self.assertFalse(self.cli("patrol")["findings"])
        self.assertEqual(self.calls, 1)

    def test_failed_refresh_cannot_confirm_loss(self):
        self.paused()
        self.snapshot({}, age=5)
        self.refresh_to = None
        report = self.cli("patrol")
        self.assertFalse(report["findings"])
        self.assertTrue(report["session_diagnostics"][0]["host_snapshot_untrusted"])

    def ruling(self, standalone):
        h = Harness(self.root / "scenario", "paused-ruling")
        ref, stage = _open_stage4(h, "暂停裁决", retro=False)
        receipt = _receipt_done_md(result="有问题", problems=[
            dict(pid="P1", triage="有争议", state="待修", baseline="s1", body="争议")
        ]) if standalone else _receipt_stuck_md()
        h.submit_receipt(stage["fq_key"], receipt, workdir=stage["workdir"])
        return h, ref, h.drain_auto_open(ref)

    def test_stopped_standalone_ruling_does_not_ask(self):
        h, ref, ruling = self.ruling(True)
        h.submit_ruling(ruling["fq_key"], "---\noutcome: 超出授权\ninstructions: 请裁决\n---\n超出授权",
                        workdir=ruling["workdir"])
        self.assertEqual(h.next(ref)["actions"][0]["topic"], "待您裁决")
        h.record("run", ref, _run_md("off"), cwd_role=ROLE_PARTNER)
        self.assertEqual(h.next(ref)["actions"], [])

    def check_paused_ruling(self, standalone):
        h, ref, ruling = self.ruling(standalone)
        h.record("run", ref, _run_md("off"), cwd_role=ROLE_PARTNER)
        h.forge.reload()
        h.forge.delete_session(ruling["fq_key"])
        for flags, bucket in ((["--dry-run"], "would_record"), ([], "findings")):
            report = json.loads(h.cli("patrol", *flags, cwd_role=ROLE_PATROL).stdout)
            self.assertFalse(report[bucket])
            self.assertEqual(report["session_diagnostics"][0]["target"], ruling["key"])
        self.assertEqual(h.next(ref)["actions"], [])
        h.record("run", ref, _run_md("on"), cwd_role=ROLE_PARTNER)
        self.assertEqual(h.patrol(ref, ignore_grace=True)["findings"][0]["finding"], "失联")
        h.record("run", ref, _run_md("off"), cwd_role=ROLE_PARTNER)
        self.assertTrue(h.stop_delivered(ruling["fq_key"])["stopped"])
        self.assertEqual(h.next(ref)["actions"], [])
        self.assertTrue(json.loads(h.cli("patrol", cwd_role=ROLE_PATROL).stdout)["patrol_should_stop"])

    def test_paused_standalone(self):
        self.check_paused_ruling(True)

    def test_paused_attached(self):
        self.check_paused_ruling(False)
