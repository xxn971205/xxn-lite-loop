import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from gate.checker.indep_checker import check_after_next, check_after_write
from gate.tests.hermetic_env import isolate_loop_environment as setUpModule
from gate.tests.test_d4_ade_reconcile_and_stop_release import OWNER, SessionFixture
from gate.scenarios.r4_scenarios import _open_stage4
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

    def test_grace_waived_for_just_exited(self):
        fq = self.paused()
        now = datetime.now(timezone.utc).isoformat()
        self.snapshot({fq: {"state": "exited", "transient_grace_seconds": 120, "state_changed_at": now}})
        for flags, bucket in ((["--dry-run"], "would_record"), ([], "findings")):
            report = self.cli("patrol", *flags)
            self.assertEqual({f["target"] for f in report[bucket] if f["finding"] == "失联"}, {"brief:3.1#1"}, report)
        self.assertEqual(self.calls, 0)
        action, = self.cli("next", "--json")["actions"]
        self.assertEqual(action["key"], "stop:org/app#1:3.1#1")
        self.snapshot({})
        self.assertTrue(self.cli("stop", "--action", action["key"])["stopped"])
        self.assertEqual(self.cli("next", "--json")["actions"], [])
        self.assertTrue(self.cli("patrol")["patrol_should_stop"])

    def test_prescreen_wakes_once_without_refresh(self):
        fq = self.paused()
        for age, sessions, rc in [(5, {fq: {"state": "running"}}, 0), (6, {}, 10)]:
            self.snapshot(sessions, age)
            report = self.cli("patrol", "--dry-run", "--prescreen", rc=rc)
            self.assertTrue(report["session_diagnostics"][0]["paused_snapshot_stale"])
            self.assertIn("paused_snapshot_stale", {item["group"] for item in report["prescreen"]["keys"]})
            self.assertFalse(report["would_record"])
        self.assertEqual(self.calls, 0)
        self.assertEqual(self.cli("patrol")["findings"][0]["finding"], "失联")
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
            self.assertEqual([f["target"] for f in report[bucket] if f["finding"] == "失联"], [ruling["key"]])
        self.assertTrue(h.stop_delivered(ruling["fq_key"])["stopped"])
        self.assertEqual(h.next(ref)["actions"], [])
        self.assertTrue(json.loads(h.cli("patrol", cwd_role=ROLE_PATROL).stdout)["patrol_should_stop"])

    def test_paused_standalone(self):
        self.check_paused_ruling(True)

    def test_paused_attached(self):
        self.check_paused_ruling(False)
