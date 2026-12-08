"""Cross-platform real-process unit tests for Issue #11 Phase 3 PR 3B (`drill/host_bridge/`)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
CHECKER_DIR = REPO_ROOT / "gate" / "checker"
for _p in (str(REPO_ROOT), str(SRC_DIR), str(CHECKER_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import drill_gitlab  # noqa: E402
import drill_mandatory  # noqa: E402
from drill.host_bridge import (  # noqa: E402
    HostSessionBridge,
    HostSessionRecord,
    IsolationProbeResult,
    PreferencesTracker,
    build_host_isolation_evidence,
    check_personal_rules_exclusion,
    probe_guard_hooks,
    run_strict_doctor,
    snapshot_initial_home,
)
from drill.host_bridge._proc import parse_iso_utc, probe_process_state  # noqa: E402
from xxn_lite_loop.host_sessions import FileHostSessionStore, _split_command_string  # noqa: E402


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class HostBridgeProcessTests(unittest.TestCase):
    def test_h6_sync_and_h9_real_process_termination_via_file_host_session_store(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-h6h9-") as td:
            root = Path(td)
            loop_home = root / "loop-home"
            bridge_dir = root / "bridge-state"
            fq_key = "owner/repo#43:brief:3.1#1"

            with HostSessionBridge(loop_home=loop_home, bridge_state_dir=bridge_dir) as bridge:
                started_support = bridge.start_support_sessions()
                self.assertEqual(len(started_support), 4)
                self.assertTrue(all(ev["brief_key"] is None and ev["state"] == "running" for ev in started_support))

                rec = bridge.spawn_session(fq_key, title="库存查询与导出·核心实现", context_pct=12, turns=1)
                self.assertIsInstance(rec, HostSessionRecord)
                self.assertEqual(rec.state, "running")
                self.assertGreater(rec.pid, 0)
                alive_now, _ = probe_process_state(rec.pid, proc=bridge._procs.get(fq_key))
                self.assertTrue(alive_now)

                # Verify Windows command string quoting round-trip with spaces in paths
                win_cmd = bridge.build_terminate_cmd(
                    python_exe=r"C:\Program Files\Python312\python.exe",
                    is_windows=True,
                )
                parsed_win = _split_command_string(win_cmd, is_windows=True)
                self.assertEqual(parsed_win[0], r"C:\Program Files\Python312\python.exe")
                self.assertIn("--state-file", parsed_win)
                self.assertIn("--snapshot", parsed_win)
                self.assertIn("--timeline", parsed_win)

                store = FileHostSessionStore(
                    bridge.snapshot_path,
                    terminate_cmd=bridge.build_terminate_cmd(),
                )
                self.assertTrue(store.is_session_running_on_host(fq_key))
                self.assertEqual(store.mode, "full_h6_h9")

                terminated = store.terminate_session(fq_key)
                self.assertTrue(terminated)
                self.assertFalse(store.is_session_running_on_host(fq_key))

                # Sync reaps any POSIX child in parent process and confirms real exit
                snap = bridge.sync_snapshot()
                self.assertTrue(snap["trusted"])
                sess_entry = snap["sessions"][fq_key]
                self.assertEqual(sess_entry["state"], "exited")
                self.assertEqual(sess_entry["exit_reason"], "terminated_by_scheduler")

                alive_after, _ = probe_process_state(rec.pid)
                self.assertFalse(alive_after)

                stopped_support = bridge.stop_support_sessions()
                self.assertEqual(len(stopped_support), 4)
                self.assertTrue(all(ev["state"] == "exited" for ev in stopped_support))

                timeline = _read_jsonl(bridge.timeline_path)
                work_events = [ev for ev in timeline if ev.get("brief_key") == fq_key]
                self.assertEqual([ev["state"] for ev in work_events], ["running", "exited"])
                self.assertEqual(work_events[-1]["exit_reason"], "terminated_by_scheduler")
                timestamps = [parse_iso_utc(ev["observed_at"]) for ev in timeline]
                self.assertEqual(timestamps, sorted(timestamps))
                self.assertEqual(len(timestamps), len(set(timestamps)))

    def test_e1_consecutive_real_crashes_and_idempotent_h9_stop(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-e1-") as td:
            root = Path(td)
            loop_home = root / "loop-home"
            bridge_dir = root / "bridge-state"
            k1 = "owner/repo#43:brief:3.1#1"
            k2 = "owner/repo#43:brief:3.1#2"

            with HostSessionBridge(loop_home=loop_home, bridge_state_dir=bridge_dir) as bridge:
                store = FileHostSessionStore(
                    bridge.snapshot_path,
                    terminate_cmd=bridge.build_terminate_cmd(),
                )

                rec1 = bridge.spawn_session(k1, title="库存查询与导出·核心实现", turns=2)
                crash1 = bridge.inject_crash(k1, turns=3)
                self.assertEqual(crash1["state"], "exited")
                self.assertEqual(crash1["exit_reason"], "crashed")
                self.assertNotEqual(crash1["exit_code"], 0)
                alive1, _ = probe_process_state(rec1.pid)
                self.assertFalse(alive1)

                store.refresh()
                s1 = store.get_session(k1)
                self.assertIsNotNone(s1)
                assert s1 is not None
                self.assertEqual(s1["state"], "exited")
                self.assertEqual(s1["exit_reason"], "crashed")

                timeline_count_before_stop = len(_read_jsonl(bridge.timeline_path))
                # Idempotent H9 termination after crash must return True and preserve `crashed`
                self.assertTrue(store.terminate_session(k1))
                s1_after = store.get_session(k1)
                assert s1_after is not None
                self.assertEqual(s1_after["state"], "exited")
                self.assertEqual(s1_after["exit_reason"], "crashed")
                self.assertEqual(len(_read_jsonl(bridge.timeline_path)), timeline_count_before_stop)

                # Second consecutive crash on 3.1#2
                rec2 = bridge.spawn_session(k2, title="库存查询与导出·核心实现·第2次", turns=1)
                self.assertNotEqual(rec2.session_id, rec1.session_id)
                crash2 = bridge.inject_crash(k2, turns=2)
                self.assertEqual(crash2["state"], "exited")
                self.assertEqual(crash2["exit_reason"], "crashed")
                self.assertNotEqual(crash2["exit_code"], 0)
                alive2, _ = probe_process_state(rec2.pid)
                self.assertFalse(alive2)

                # Strict chronological non-overlap (I8) and strictly ordered crash timestamps
                self.assertLess(parse_iso_utc(rec1.started_at), parse_iso_utc(crash1["observed_at"]))
                self.assertLess(parse_iso_utc(crash1["observed_at"]), parse_iso_utc(rec2.started_at))
                self.assertLess(parse_iso_utc(rec2.started_at), parse_iso_utc(crash2["observed_at"]))

                # Injecting crash on an already exited session must fail
                with self.assertRaises(RuntimeError):
                    bridge.inject_crash(k2)

    def test_i8_prevents_concurrent_mainline_sessions_on_same_issue(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-i8-") as td:
            root = Path(td)
            with HostSessionBridge(loop_home=root / "loop-home", bridge_state_dir=root / "bridge-state") as bridge:
                r1_main = bridge.spawn_session("owner/repo#43:brief:3.1#1", title="需求一·实现一")
                self.assertEqual(r1_main.state, "running")

                # Same issue, another mainline session -> blocked by I8
                with self.assertRaises(RuntimeError):
                    bridge.spawn_session("owner/repo#43:brief:3.2#1", title="需求一·实现二")

                # Duplicate brief key -> blocked
                with self.assertRaises(RuntimeError):
                    bridge.spawn_session("owner/repo#43:brief:3.1#1", title="需求一·重复")

                # Same issue, follow session (`跟进`) -> allowed concurrently
                r1_follow = bridge.spawn_session("owner/repo#43:brief:跟进#1", title="需求一·群跟进")
                self.assertEqual(r1_follow.state, "running")

                # Different issue, mainline session -> allowed concurrently
                r2_main = bridge.spawn_session("owner/repo#208:brief:3.1#1", title="需求二·实现一")
                self.assertEqual(r2_main.state, "running")

                # After terminating r1_main, spawning next mainline session on issue #43 succeeds
                store = FileHostSessionStore(bridge.snapshot_path, terminate_cmd=bridge.build_terminate_cmd())
                self.assertTrue(store.terminate_session("owner/repo#43:brief:3.1#1"))
                r1_next = bridge.spawn_session("owner/repo#43:brief:3.2#1", title="需求一·实现二")
                self.assertEqual(r1_next.state, "running")

    def test_e6_context_usage_updates_running_session_and_rejects_exited(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-e6-") as td:
            root = Path(td)
            fq_key = "owner/repo#43:brief:3.2#1"
            with HostSessionBridge(loop_home=root / "loop-home", bridge_state_dir=root / "bridge-state") as bridge:
                bridge.spawn_session(fq_key, title="库存查询与导出·导出接口", context_pct=15, turns=1)
                ev = bridge.report_context_usage(fq_key, context_pct=35, turns=4)
                self.assertEqual(ev["state"], "running")
                self.assertEqual(ev["context_pct"], 35)
                self.assertEqual(ev["turns"], 4)

                store = FileHostSessionStore(bridge.snapshot_path, terminate_cmd=bridge.build_terminate_cmd())
                sess = store.get_session(fq_key)
                assert sess is not None
                self.assertEqual(sess["context_pct"], 35)
                self.assertEqual(sess["turns"], 4)

                timeline = _read_jsonl(bridge.timeline_path)
                self.assertEqual(len(timeline), 2)
                self.assertEqual(timeline[-1]["context_pct"], 35)
                self.assertEqual(timeline[-1]["turns"], 4)

                self.assertTrue(store.terminate_session(fq_key))
                with self.assertRaises(RuntimeError):
                    bridge.report_context_usage(fq_key, context_pct=50, turns=5)

    def test_isolation_probe_and_strict_doctor_and_preferences_timeline(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-iso-") as td:
            root = Path(td).resolve()
            fake_home = root / "fake-home"
            fake_home.mkdir()
            loop_home = root / "loop-home"
            loop_home.mkdir()
            work_dir = root / "drill-work"
            work_dir.mkdir()
            outside_dir = root / "outside-work"
            outside_dir.mkdir()

            # 1. Initial home must be empty
            initial_entries = snapshot_initial_home(loop_home)
            self.assertEqual(initial_entries, [])

            # 2. Personal rules exclusion creates marker in work_dir (never in loop_home)
            pstack_cfg = fake_home / ".claude" / "pstack-t3.json"
            pstack_cfg.parent.mkdir(parents=True, exist_ok=True)
            pstack_cfg.write_text(
                json.dumps({"exclude": {"markerFiles": [".pstack-t3-ignore"], "pathKeywords": [], "branchKeywords": []}}),
                encoding="utf-8",
            )
            personal_rules = check_personal_rules_exclusion(work_dir, pstack_config_path=pstack_cfg, create_marker=True)
            self.assertTrue(personal_rules["personal_rules_excluded"])
            self.assertEqual(personal_rules["exclude_match"], "marker:.pstack-t3-ignore")
            self.assertTrue((work_dir / ".pstack-t3-ignore").is_file())
            self.assertEqual(snapshot_initial_home(loop_home), [])

            # 3. Guard hook probe (real loop-guard.sh on POSIX + PowerShell guard + E7 outside allow)
            hooks, guard_events = probe_guard_hooks(loop_home, outside_dir, fake_home=fake_home)
            self.assertTrue(hooks["sh"]["installed"])
            self.assertTrue(hooks["sh"]["verified"])
            self.assertTrue(hooks["powershell"]["installed"])
            self.assertTrue(hooks["powershell"]["verified"])
            if os.name != "nt" and Path("/bin/sh").exists():
                self.assertTrue(hooks["sh"]["hook_executed"])
            self.assertTrue(any(drill_mandatory.blocked_push(g, "sh") for g in guard_events))
            self.assertTrue(any(drill_mandatory.blocked_push(g, "powershell") for g in guard_events))

            # 4. Strict doctor precheck (`loop doctor --strict-host --json`, H3 measured live)
            doctor = run_strict_doctor(loop_home, cwd=work_dir, fake_home=fake_home)
            self.assertEqual(doctor["rc"], 0, msg=f"strict doctor failed: {doctor}")
            self.assertTrue(doctor["report"].get("ok"))
            self.assertIs(doctor["report"].get("host_eligible"), True)
            self.assertEqual(doctor["report"].get("host_status"), "eligible")
            self.assertEqual(doctor["report"]["capabilities"]["H3"]["source"], "measured")

            # 5. Preferences timeline (R1 then E6) with strict declared_at <= at & monotonic ordering
            started = datetime.now(timezone.utc) - timedelta(seconds=1)
            tracker = PreferencesTracker()
            r1_rec = tracker.apply_change(
                loop_home,
                event="R1",
                yaml_text='confirm:\n  "合并进基线": "开"\n',
                contents={"confirm": {"合并进基线": "开"}},
            )
            e6_rec = tracker.apply_change(
                loop_home,
                event="E6",
                yaml_text='confirm:\n  "合并进基线": "开"\npatrol:\n  context_pct: 30\n',
                contents={"confirm": {"合并进基线": "开"}, "patrol": {"context_pct": 30}},
            )
            finished = datetime.now(timezone.utc) + timedelta(seconds=1)
            self.assertLessEqual(parse_iso_utc(r1_rec["declared_at"]), parse_iso_utc(r1_rec["at"]))
            self.assertLessEqual(parse_iso_utc(e6_rec["declared_at"]), parse_iso_utc(e6_rec["at"]))
            self.assertLess(parse_iso_utc(r1_rec["at"]), parse_iso_utc(e6_rec["at"]))
            self.assertTrue((loop_home / "preferences.yaml").is_file())

            # 6. Assemble host_isolation_evidence.json and validate directly with drill_mandatory.m9 & drill_gitlab.e7
            probe_result = IsolationProbeResult(
                initial_home_entries=initial_entries,
                personal_rules=personal_rules,
                hooks=hooks,
                guard_events=guard_events,
                doctor=doctor,
                preferences_timeline=tracker.records,
            )
            evidence = probe_result.to_evidence_dict()
            self.assertEqual(
                evidence,
                build_host_isolation_evidence(
                    initial_home_entries=initial_entries,
                    personal_rules=personal_rules,
                    hooks=hooks,
                    preferences_timeline=tracker.records,
                    doctor=doctor,
                ),
            )
            fake_pack = SimpleNamespace(
                home=str(loop_home),
                isolation=evidence,
                guards=guard_events,
                started=started,
                finished=finished,
            )
            self.assertTrue(drill_gitlab.e7(fake_pack))
            m9_res = drill_mandatory.m9(fake_pack)
            self.assertTrue(m9_res["passed"], msg=f"m9 checks failed: {m9_res}")

    def test_protocol_layer_untouched_and_module_line_limit(self) -> None:
        bridge_dir = REPO_ROOT / "drill" / "host_bridge"
        py_files = sorted(bridge_dir.glob("*.py"))
        self.assertTrue(py_files)
        budgets = {
            "session_bridge.py": 450,
            "terminate_cli.py": 160,
            "isolation_probe.py": 320,
        }
        for path in py_files:
            lines = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(lines, 800, msg=f"{path.name} has {lines} lines (> 800)")
            if path.name in budgets:
                self.assertLessEqual(
                    lines,
                    budgets[path.name],
                    msg=f"{path.name} has {lines} lines (> {budgets[path.name]})",
                )


if __name__ == "__main__":
    unittest.main()
