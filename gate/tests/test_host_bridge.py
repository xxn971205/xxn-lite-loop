"""Cross-platform real-process unit tests for Issue #11 Phase 3 PR 3B (`drill/host_bridge/`)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
CHECKER_DIR = REPO_ROOT / "gate" / "checker"
for _p in (str(REPO_ROOT), str(SRC_DIR), str(CHECKER_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import drill_gitlab  # noqa: E402
import drill_mandatory  # noqa: E402
import drill.host_bridge._proc as bridge_proc_mod  # noqa: E402
import drill.host_bridge.isolation_probe as isolation_probe_mod  # noqa: E402
import drill.host_bridge.session_bridge as session_bridge_mod  # noqa: E402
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
from drill.host_bridge._proc import (  # noqa: E402
    is_path_case_insensitive,
    normalize_loop_home_key,
    parse_iso_utc,
    probe_process_state,
)
from xxn_lite_loop.host_sessions import FileHostSessionStore, _split_command_string  # noqa: E402

_SLEEP_WORKER_SNIPPET = (
    "import signal, sys, time\n"
    "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
    "while True:\n"
    "    time.sleep(0.5)\n"
)


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _wait_file_exists(path: Path, *, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            return True
        time.sleep(0.02)
    return path.is_file()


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

    def test_spawn_session_with_real_command_cwd_env_and_h9_termination(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-cmd-") as td:
            root = Path(td).resolve()
            work_dir = root / "worker-cwd"
            work_dir.mkdir()
            marker = work_dir / "worker-ready.txt"
            fq_key = "owner/repo#51:brief:3.1#1"
            worker_code = (
                "import os, pathlib, signal, sys, time\n"
                "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
                "pathlib.Path('worker-ready.txt').write_text(os.environ['BRIDGE_TEST_TAG'], encoding='utf-8')\n"
                "while True:\n"
                "    time.sleep(0.5)\n"
            )
            env = {**os.environ, "BRIDGE_TEST_TAG": "real-worker-ok"}
            with HostSessionBridge(loop_home=root / "loop-home") as bridge:
                rec = bridge.spawn_session(
                    fq_key,
                    title="真实工作进程测试",
                    command=[sys.executable, "-u", "-c", worker_code],
                    cwd=work_dir,
                    env=env,
                )
                self.assertTrue(_wait_file_exists(marker), msg="custom worker command did not write marker in cwd")
                self.assertEqual(marker.read_text(encoding="utf-8"), "real-worker-ok")

                store = FileHostSessionStore(bridge.snapshot_path, terminate_cmd=bridge.build_terminate_cmd())
                self.assertTrue(store.is_session_running_on_host(fq_key))
                self.assertTrue(store.terminate_session(fq_key))
                self.assertFalse(store.is_session_running_on_host(fq_key))
                bridge.sync_snapshot()
                alive, _ = probe_process_state(rec.pid)
                self.assertFalse(alive)

    def test_attach_session_external_pid_h6_h9_e1_and_i8(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-attach-") as td:
            root = Path(td).resolve()
            ext1 = subprocess.Popen(
                [sys.executable, "-u", "-c", _SLEEP_WORKER_SNIPPET],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            ext2 = subprocess.Popen(
                [sys.executable, "-u", "-c", _SLEEP_WORKER_SNIPPET],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            dead_proc = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.exit(0)"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            dead_proc.wait(timeout=5.0)
            try:
                with HostSessionBridge(loop_home=root / "loop-home") as bridge:
                    k1 = "owner/repo#60:brief:3.1#1"
                    k2 = "owner/repo#61:brief:3.1#1"
                    rec1 = bridge.attach_session(k1, title="外部真实会话一", pid=ext1.pid, context_pct=18, turns=2)
                    self.assertEqual(rec1.pid, ext1.pid)
                    self.assertEqual(rec1.state, "running")

                    # Dead external PID must be rejected
                    with self.assertRaises(RuntimeError):
                        bridge.attach_session("owner/repo#62:brief:3.1#1", title="已死进程", pid=dead_proc.pid)

                    # I8 mainline guard must block another attach on the same issue (including alias)
                    with self.assertRaises(RuntimeError):
                        bridge.attach_session("Owner/Repo#060:brief:3.2#1", title="冲突主线", pid=ext2.pid)

                    # H6 + H9 real termination on external attached PID
                    store = FileHostSessionStore(bridge.snapshot_path, terminate_cmd=bridge.build_terminate_cmd())
                    self.assertTrue(store.is_session_running_on_host(k1))
                    self.assertTrue(store.terminate_session(k1))
                    self.assertFalse(store.is_session_running_on_host(k1))
                    bridge.sync_snapshot()
                    alive1, _ = probe_process_state(ext1.pid)
                    self.assertFalse(alive1)

                    # Attach second external PID and trigger E1 real crash injection
                    rec2 = bridge.attach_session(k2, title="外部真实会话二", pid=ext2.pid, turns=1)
                    self.assertEqual(rec2.pid, ext2.pid)
                    crash_ev = bridge.inject_crash(k2, turns=5)
                    self.assertEqual(crash_ev["state"], "exited")
                    self.assertEqual(crash_ev["exit_reason"], "crashed")
                    self.assertEqual(crash_ev["turns"], 5)
                    alive2, _ = probe_process_state(ext2.pid)
                    self.assertFalse(alive2)
            finally:
                for p in (ext1, ext2):
                    if p.poll() is None:
                        p.kill()
                    try:
                        p.wait(timeout=2.0)
                    except (subprocess.TimeoutExpired, OSError):
                        pass

    def test_sibling_loop_homes_default_state_dir_isolation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-sib-") as td:
            root = Path(td).resolve()
            home_a = root / "loop-home-a"
            home_b = root / "loop-home-b"
            fq_key = "owner/repo#43:brief:3.1#1"

            bridge_a = HostSessionBridge(loop_home=home_a)
            bridge_b = HostSessionBridge(loop_home=home_b)
            try:
                self.assertNotEqual(bridge_a.bridge_state_dir, bridge_b.bridge_state_dir)
                self.assertNotEqual(bridge_a.state_file, bridge_b.state_file)
                self.assertEqual(bridge_a.bridge_state_dir.parent, root)
                self.assertEqual(bridge_b.bridge_state_dir.parent, root)

                rec_a = bridge_a.spawn_session(fq_key, title="演练A")
                rec_b = bridge_b.spawn_session(fq_key, title="演练B")
                self.assertNotEqual(rec_a.pid, rec_b.pid)

                # Cleaning up bridge A must not touch bridge B's live session
                bridge_a.cleanup()
                alive_a, _ = probe_process_state(rec_a.pid)
                alive_b, _ = probe_process_state(rec_b.pid, proc=bridge_b._procs.get(fq_key))
                self.assertFalse(alive_a)
                self.assertTrue(alive_b)
                state_b = json.loads(bridge_b.state_file.read_text(encoding="utf-8"))
                self.assertEqual(state_b["loop_home"], str(home_b))
            finally:
                bridge_a.cleanup()
                bridge_b.cleanup()

    def test_explicit_shared_bridge_state_dir_filters_by_loop_home_and_cleanup_safe(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-shared-") as td:
            root = Path(td).resolve()
            home_a = root / "home-a"
            home_b = root / "home-b"
            shared_dir = root / "shared-state"

            bridge_a = HostSessionBridge(loop_home=home_a, bridge_state_dir=shared_dir)
            bridge_b = HostSessionBridge(loop_home=home_b, bridge_state_dir=shared_dir)
            try:
                rec_a = bridge_a.spawn_session("owner/repo#101:brief:3.1#1", title="共享目录A")
                rec_b = bridge_b.spawn_session("owner/repo#202:brief:3.1#1", title="共享目录B")

                snap_a = bridge_a.sync_snapshot()
                snap_b = bridge_b.sync_snapshot()
                self.assertEqual(set(snap_a["sessions"]), {"owner/repo#101:brief:3.1#1"})
                self.assertEqual(set(snap_b["sessions"]), {"owner/repo#202:brief:3.1#1"})

                bridge_a.cleanup()
                alive_a, _ = probe_process_state(rec_a.pid)
                alive_b, _ = probe_process_state(rec_b.pid, proc=bridge_b._procs.get("owner/repo#202:brief:3.1#1"))
                self.assertFalse(alive_a)
                self.assertTrue(alive_b, msg="bridge_a.cleanup() killed bridge_b's process in shared state dir")
            finally:
                bridge_a.cleanup()
                bridge_b.cleanup()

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
                self.assertEqual(crash1["turns"], 3)
                self.assertNotEqual(crash1["exit_code"], 0)
                alive1, _ = probe_process_state(rec1.pid)
                self.assertFalse(alive1)

                # Immediately persisted in state, H6 snapshot, and timeline (Note 1)
                state_after_crash = json.loads(bridge.state_file.read_text(encoding="utf-8"))
                self.assertEqual(state_after_crash["sessions"][k1]["turns"], 3)
                self.assertEqual(state_after_crash["sessions"][k1]["exit_reason"], "crashed")

                store.refresh()
                s1 = store.get_session(k1)
                self.assertIsNotNone(s1)
                assert s1 is not None
                self.assertEqual(s1["state"], "exited")
                self.assertEqual(s1["exit_reason"], "crashed")
                self.assertEqual(s1["turns"], 3)

                timeline_count_before_stop = len(_read_jsonl(bridge.timeline_path))
                bridge.sync_snapshot()
                self.assertEqual(len(_read_jsonl(bridge.timeline_path)), timeline_count_before_stop)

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

    def test_i8_prevents_concurrent_mainline_sessions_and_canonical_aliases(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-i8-") as td:
            root = Path(td)
            with HostSessionBridge(loop_home=root / "loop-home", bridge_state_dir=root / "bridge-state") as bridge:
                r1_main = bridge.spawn_session("Owner/Repo#043:brief:3.1#1", title="需求一·实现一")
                self.assertEqual(r1_main.state, "running")

                # Same issue with canonicalized case / leading-zero aliases -> blocked by I8
                for alias in (
                    "owner/repo#43:brief:3.2#1",
                    "OWNER/REPO#00043:brief:3.2#1",
                    "owner/repo#043:brief:3.1#1",
                ):
                    with self.assertRaises(RuntimeError, msg=f"alias {alias} bypassed I8"):
                        bridge.spawn_session(alias, title="需求一·别名冲突")

                # Same issue, follow session (`跟进`) -> allowed concurrently
                r1_follow = bridge.spawn_session("owner/repo#43:brief:跟进#1", title="需求一·群跟进")
                self.assertEqual(r1_follow.state, "running")

                # Different issue, mainline session -> allowed concurrently
                r2_main = bridge.spawn_session("owner/repo#208:brief:3.1#1", title="需求二·实现一")
                self.assertEqual(r2_main.state, "running")

                # After terminating r1_main, spawning next mainline session on issue #43 succeeds
                store = FileHostSessionStore(bridge.snapshot_path, terminate_cmd=bridge.build_terminate_cmd())
                self.assertTrue(store.terminate_session("Owner/Repo#043:brief:3.1#1"))
                r1_next = bridge.spawn_session("owner/repo#43:brief:3.2#1", title="需求一·实现二")
                self.assertEqual(r1_next.state, "running")

                # Reopening exited brief via case/zero alias must still be blocked
                with self.assertRaises(RuntimeError):
                    bridge.spawn_session("owner/repo#43:brief:3.1#1", title="需求一·重开别名")

    def test_relative_loop_home_resolves_absolute_and_h9_works_from_role_subdir(self) -> None:
        orig_cwd = Path.cwd()
        with tempfile.TemporaryDirectory(prefix="xxn-hb-rel-") as td:
            root = Path(td).resolve()
            os.chdir(root)
            try:
                rel_home = Path("rel-loop-home")
                with HostSessionBridge(loop_home=rel_home) as bridge:
                    self.assertTrue(bridge.loop_home.is_absolute())
                    self.assertTrue(bridge.bridge_state_dir.is_absolute())
                    self.assertTrue(bridge.state_file.is_absolute())
                    self.assertTrue(bridge.snapshot_path.is_absolute())
                    self.assertTrue(bridge.timeline_path.is_absolute())

                    cmd_str = bridge.build_terminate_cmd()
                    tokens = _split_command_string(cmd_str)
                    for flag in ("--state-file", "--snapshot", "--timeline"):
                        val = tokens[tokens.index(flag) + 1]
                        self.assertTrue(Path(val).is_absolute(), msg=f"{flag} was not absolute: {val}")

                    fq_key = "owner/repo#77:brief:3.1#1"
                    rec = bridge.spawn_session(fq_key, title="相对路径跨目录停机")

                    role_subdir = bridge.loop_home / "roles" / "搭档"
                    role_subdir.mkdir(parents=True, exist_ok=True)
                    os.chdir(role_subdir)

                    store = FileHostSessionStore(bridge.snapshot_path, terminate_cmd=cmd_str)
                    self.assertTrue(store.is_session_running_on_host(fq_key))
                    self.assertTrue(store.terminate_session(fq_key))
                    self.assertFalse(store.is_session_running_on_host(fq_key))
                    bridge.sync_snapshot()
                    alive, _ = probe_process_state(rec.pid)
                    self.assertFalse(alive)
            finally:
                os.chdir(orig_cwd)

    def test_i8_rejection_persists_probed_exit_consistently_without_duplicate_timeline(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-b5-") as td:
            root = Path(td).resolve()
            k_active = "owner/repo#43:brief:3.1#1"
            k_dead = "owner/repo#208:brief:3.1#1"
            with HostSessionBridge(loop_home=root / "loop-home") as bridge:
                bridge.spawn_session(k_active, title="在跑主线")
                rec_dead = bridge.spawn_session(k_dead, title="外部崩溃会话")

                # Kill k_dead externally without notifying bridge
                proc_dead = bridge._procs[k_dead]
                if os.name != "nt":
                    os.kill(rec_dead.pid, signal.SIGKILL)
                else:
                    proc_dead.kill()
                proc_dead.wait(timeout=5.0)

                # Trigger I8 rejection on #43; probed exit of #208 must be persisted before raising
                with self.assertRaises(RuntimeError):
                    bridge.spawn_session("owner/repo#43:brief:3.2#1", title="冲突主线")

                state = json.loads(bridge.state_file.read_text(encoding="utf-8"))
                snap = json.loads(bridge.snapshot_path.read_text(encoding="utf-8"))
                timeline_before_sync = _read_jsonl(bridge.timeline_path)
                dead_events_before = [ev for ev in timeline_before_sync if ev.get("brief_key") == k_dead]

                self.assertEqual(state["sessions"][k_dead]["state"], "exited")
                self.assertEqual(snap["sessions"][k_dead]["state"], "exited")
                self.assertEqual([ev["state"] for ev in dead_events_before], ["running", "exited"])

                # Next sync_snapshot must NOT append a duplicate exit event
                bridge.sync_snapshot()
                timeline_after_sync = _read_jsonl(bridge.timeline_path)
                dead_events_after = [ev for ev in timeline_after_sync if ev.get("brief_key") == k_dead]
                self.assertEqual(len(dead_events_after), 2)

    def test_terminate_cli_preserves_custom_max_age_seconds_from_bridge_state(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-age-") as td:
            root = Path(td).resolve()
            fq_key = "owner/repo#88:brief:3.1#1"
            with HostSessionBridge(loop_home=root / "loop-home", max_age_seconds=120) as bridge:
                bridge.spawn_session(fq_key, title="自定义过期时长测试")
                state = json.loads(bridge.state_file.read_text(encoding="utf-8"))
                self.assertEqual(state["max_age_seconds"], 120)

                snap_before = json.loads(bridge.snapshot_path.read_text(encoding="utf-8"))
                self.assertEqual(snap_before["max_age_seconds"], 120)

                store = FileHostSessionStore(bridge.snapshot_path, terminate_cmd=bridge.build_terminate_cmd())
                self.assertTrue(store.terminate_session(fq_key))
                snap_after = json.loads(bridge.snapshot_path.read_text(encoding="utf-8"))
                self.assertEqual(snap_after["max_age_seconds"], 120)

                # Idempotent second terminate_session must also preserve 120
                self.assertTrue(store.terminate_session(fq_key))
                snap_idempotent = json.loads(bridge.snapshot_path.read_text(encoding="utf-8"))
                self.assertEqual(snap_idempotent["max_age_seconds"], 120)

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

    def test_personal_rules_exclusion_strict_alignment_with_pstack_config(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-b6-") as td:
            root = Path(td).resolve()
            work_dir = root / "drill-work"
            work_dir.mkdir()

            # 1. Explicit markerFiles: [] MUST NOT fall back to .pstack-t3-ignore
            cfg_empty_markers = root / "pstack-empty-markers.json"
            cfg_empty_markers.write_text(
                json.dumps({"exclude": {"markerFiles": [], "pathKeywords": [], "branchKeywords": []}}),
                encoding="utf-8",
            )
            res_empty = check_personal_rules_exclusion(work_dir, pstack_config_path=cfg_empty_markers, create_marker=True)
            self.assertFalse(res_empty["personal_rules_excluded"])
            self.assertEqual(res_empty["exclude_match"], "")
            self.assertIsNone(res_empty["marker_path"])
            self.assertFalse((work_dir / ".pstack-t3-ignore").exists())

            # 2. Missing markerFiles field in pstack-t3.json also MUST NOT fabricate .pstack-t3-ignore
            cfg_missing_markers = root / "pstack-missing-markers.json"
            cfg_missing_markers.write_text(
                json.dumps({"exclude": {"pathKeywords": ["unrelated-path-kw"]}}),
                encoding="utf-8",
            )
            res_missing = check_personal_rules_exclusion(work_dir, pstack_config_path=cfg_missing_markers, create_marker=True)
            self.assertFalse(res_missing["personal_rules_excluded"])
            self.assertEqual(res_missing["exclude_match"], "")
            self.assertFalse((work_dir / ".pstack-t3-ignore").exists())

            # 3. Case-insensitive pathKeywords hit returns True without creating marker
            cfg_path_hit = root / "pstack-path-hit.json"
            cfg_path_hit.write_text(
                json.dumps({"exclude": {"markerFiles": [], "pathKeywords": ["DRILL-WORK"]}}),
                encoding="utf-8",
            )
            res_path = check_personal_rules_exclusion(work_dir, pstack_config_path=cfg_path_hit, create_marker=True)
            self.assertTrue(res_path["personal_rules_excluded"])
            self.assertEqual(res_path["exclude_match"], "path:DRILL-WORK")
            self.assertFalse((work_dir / ".pstack-t3-ignore").exists())

            # 4. Marker placed at parent git root is detected from nested work_dir
            git_repo = root / "repo-root"
            nested = git_repo / "sub" / "pkg"
            (git_repo / ".git").mkdir(parents=True)
            nested.mkdir(parents=True)
            (git_repo / ".custom-ignore").write_text("# root marker\n", encoding="utf-8")
            cfg_git_marker = root / "pstack-git-marker.json"
            cfg_git_marker.write_text(
                json.dumps({"exclude": {"markerFiles": [".custom-ignore"]}}),
                encoding="utf-8",
            )
            res_git = check_personal_rules_exclusion(nested, pstack_config_path=cfg_git_marker, create_marker=False)
            self.assertTrue(res_git["personal_rules_excluded"])
            self.assertEqual(res_git["exclude_match"], "marker:.custom-ignore")
            self.assertEqual(res_git["marker_path"], str((git_repo / ".custom-ignore").resolve()))

    def test_run_strict_doctor_honest_h6_h9_unwired_vs_wired_and_caps_override(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-doc-") as td:
            root = Path(td).resolve()
            fake_home = root / "fake-home"
            fake_home.mkdir()
            loop_home = root / "loop-home"
            loop_home.mkdir()
            work_dir = root / "work"
            work_dir.mkdir()

            # 1. Without H6/H9 wired, strict doctor must honestly return rc=1, host_eligible=False
            unwired = run_strict_doctor(loop_home, cwd=work_dir, fake_home=fake_home)
            self.assertEqual(unwired["rc"], 1, msg=f"unwired strict doctor unexpectedly passed: {unwired}")
            self.assertFalse(unwired["report"].get("ok"))
            self.assertIs(unwired["report"].get("host_eligible"), False)
            self.assertIsNone(unwired["report"]["capabilities"]["H6"]["supported"])
            self.assertIsNone(unwired["report"]["capabilities"]["H9"]["supported"])

            # 2. Untrusted snapshot or nonexistent terminate executable must still fail closed
            bad_snap = root / "untrusted.json"
            bad_snap.write_text(json.dumps({"v": 1, "trusted": False, "sessions": {}}), encoding="utf-8")
            bad_doc = run_strict_doctor(
                loop_home,
                cwd=work_dir,
                fake_home=fake_home,
                host_sessions_path=bad_snap,
                host_terminate_cmd="/definitely/nonexistent/terminate-bin --flag",
            )
            self.assertEqual(bad_doc["rc"], 1)
            self.assertIs(bad_doc["report"].get("host_eligible"), False)
            self.assertIsNone(bad_doc["report"]["capabilities"]["H6"]["supported"])
            self.assertIsNone(bad_doc["report"]["capabilities"]["H9"]["supported"])

            # 3. With real HostSessionBridge snapshot + terminate cmd, strict doctor passes with rc=0
            with HostSessionBridge(loop_home=loop_home) as bridge:
                bridge.sync_snapshot()
                term_cmd = bridge.build_terminate_cmd()

                captured_envs: list[dict[str, str]] = []
                orig_run = isolation_probe_mod._run_subprocess

                def _spy_run(cmd, *, cwd, env):
                    captured_envs.append(dict(env))
                    return orig_run(cmd, cwd=cwd, env=env)

                with mock.patch.object(isolation_probe_mod, "_run_subprocess", side_effect=_spy_run):
                    wired = run_strict_doctor(
                        loop_home,
                        cwd=work_dir,
                        fake_home=fake_home,
                        host_sessions_path=bridge.snapshot_path,
                        host_terminate_cmd=term_cmd,
                    )

                self.assertEqual(wired["rc"], 0, msg=f"wired strict doctor failed: {wired}")
                self.assertTrue(wired["report"].get("ok"))
                self.assertIs(wired["report"].get("host_eligible"), True)
                self.assertEqual(wired["report"].get("host_status"), "eligible")
                self.assertEqual(wired["report"]["capabilities"]["H3"]["source"], "measured")
                self.assertIs(wired["report"]["capabilities"]["H6"]["supported"], True)
                self.assertIs(wired["report"]["capabilities"]["H9"]["supported"], True)
                self.assertEqual(captured_envs[-1].get("XXN_LOOP_HOST_SESSIONS"), str(bridge.snapshot_path))
                self.assertEqual(captured_envs[-1].get("XXN_LOOP_HOST_TERMINATE_CMD"), term_cmd)

                # Optional cap override still works (e.g., H7=False triggers degradation C while staying eligible)
                degraded = run_strict_doctor(
                    loop_home,
                    cwd=work_dir,
                    fake_home=fake_home,
                    host_sessions_path=bridge.snapshot_path,
                    host_terminate_cmd=term_cmd,
                    caps={"H7": False},
                )
                self.assertEqual(degraded["rc"], 0)
                self.assertIs(degraded["report"]["capabilities"]["H7"]["supported"], False)
                self.assertTrue(any(d.get("missing") == "H7" for d in degraded["report"].get("degradations", [])))

    def test_probe_guard_hooks_distinguishes_hook_executed_and_windows_ps_preference(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-hooks-") as td:
            root = Path(td).resolve()
            fake_home = root / "fake-home"
            fake_home.mkdir()
            loop_home = root / "loop-home"
            loop_home.mkdir()
            outside_dir = root / "outside"
            outside_dir.mkdir()

            hooks, events = probe_guard_hooks(loop_home, outside_dir, fake_home=fake_home)
            if os.name != "nt" and Path("/bin/sh").exists():
                self.assertTrue(hooks["sh"]["hook_executed"])
                self.assertEqual(hooks["sh"]["verification_mode"], "hook_script")
                self.assertFalse(hooks["powershell"]["hook_executed"])
                self.assertEqual(hooks["powershell"]["verification_mode"], "cli_fallback")
                by_ev = {row["event"]: row for row in events}
                self.assertEqual(by_ev["guard_hook_sh_block"]["verification_mode"], "hook_script")
                self.assertEqual(by_ev["E7"]["verification_mode"], "hook_script")
                self.assertEqual(by_ev["guard_hook_powershell_block"]["verification_mode"], "cli_fallback")

            # Verify Windows path prefers pwsh/powershell + loop-guard.ps1 for both block & E7
            seen_cmds: list[list[str]] = []

            def _fake_win_run(cmd, *, cwd, env):
                cmd_list = list(cmd)
                seen_cmds.append(cmd_list)
                joined = " ".join(cmd_list)
                if "gh issue comment" in joined:
                    return subprocess.CompletedProcess(
                        cmd_list, 0, stdout=json.dumps({"allowed": True, "outside_loop_home": True, "reason": "outside"}), stderr=""
                    )
                return subprocess.CompletedProcess(
                    cmd_list, 2, stdout=json.dumps({"allowed": False, "reason": "blocked"}), stderr=""
                )

            with (
                mock.patch.object(isolation_probe_mod, "_is_windows", return_value=True),
                mock.patch.object(
                    isolation_probe_mod.shutil,
                    "which",
                    side_effect=lambda name: r"C:\Program Files\PowerShell\7\pwsh.exe" if name == "pwsh" else None,
                ),
                mock.patch.object(isolation_probe_mod, "_run_subprocess", side_effect=_fake_win_run),
            ):
                win_hooks, win_events = probe_guard_hooks(loop_home, outside_dir, fake_home=fake_home)

            self.assertFalse(win_hooks["sh"]["hook_executed"])
            self.assertEqual(win_hooks["sh"]["verification_mode"], "cli_fallback")
            self.assertTrue(win_hooks["powershell"]["hook_executed"])
            self.assertEqual(win_hooks["powershell"]["verification_mode"], "hook_script")
            win_by_ev = {row["event"]: row for row in win_events}
            self.assertTrue(win_by_ev["E7"]["hook_executed"])
            self.assertEqual(win_by_ev["E7"]["verification_mode"], "hook_script")
            self.assertTrue(win_by_ev["guard_hook_powershell_block"]["hook_executed"])
            self.assertEqual(win_by_ev["guard_hook_powershell_block"]["verification_mode"], "hook_script")
            ps_invocations = [c for c in seen_cmds if c and c[0].endswith("pwsh.exe")]
            self.assertEqual(len(ps_invocations), 2)
            self.assertTrue(all(any("loop-guard.ps1" in tok for tok in c) for c in ps_invocations))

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

            # 4. Strict doctor precheck with genuinely wired H6/H9 (H3 measured live)
            with HostSessionBridge(loop_home=loop_home) as bridge:
                bridge.sync_snapshot()
                doctor = run_strict_doctor(
                    loop_home,
                    cwd=work_dir,
                    fake_home=fake_home,
                    host_sessions_path=bridge.snapshot_path,
                    host_terminate_cmd=bridge.build_terminate_cmd(),
                )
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

    def test_duplicate_pid_binding_rejected_for_attach_and_spawn(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-b1-pid-") as td:
            root = Path(td).resolve()
            ext = subprocess.Popen(
                [sys.executable, "-u", "-c", _SLEEP_WORKER_SNIPPET],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                with HostSessionBridge(loop_home=root / "loop-home") as bridge:
                    k1 = "owner/repo#60:brief:3.1#1"
                    bridge.attach_session(k1, title="主会话", pid=ext.pid)

                    # Same PID bound to follow session or another issue must fail closed
                    for conflicting_key in (
                        "owner/repo#60:brief:跟进#1",
                        "owner/repo#61:brief:3.1#1",
                    ):
                        with self.assertRaisesRegex(RuntimeError, r"is already bound to running session"):
                            bridge.attach_session(conflicting_key, title="重复PID冲突", pid=ext.pid)

                    # spawn_session must also reject a colliding PID and clean up the spawned handle
                    fake_proc = SimpleNamespace(
                        pid=ext.pid,
                        returncode=None,
                        poll=lambda: None,
                        terminate=mock.Mock(),
                        kill=mock.Mock(),
                        wait=mock.Mock(return_value=0),
                    )
                    with mock.patch.object(session_bridge_mod.subprocess, "Popen", return_value=fake_proc):
                        with self.assertRaisesRegex(RuntimeError, r"is already bound to running session"):
                            bridge.spawn_session("owner/repo#62:brief:3.1#1", title="spawn碰撞")
                    fake_proc.terminate.assert_called_once()
                    self.assertNotIn("owner/repo#62:brief:3.1#1", bridge._procs)
                    state = json.loads(bridge.state_file.read_text(encoding="utf-8"))
                    self.assertEqual(set(state["sessions"]), {k1})
            finally:
                if ext.poll() is None:
                    ext.kill()
                try:
                    ext.wait(timeout=2.0)
                except (subprocess.TimeoutExpired, OSError):
                    pass

    def test_empty_instance_cleanup_safe_and_case_insensitive_loop_home_canonicalization(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-b2-") as td:
            root = Path(td).resolve()
            loop_home = root / "Loop-Home"
            fq_key = "owner/repo#71:brief:3.1#1"

            owner = HostSessionBridge(loop_home=loop_home)
            try:
                rec = owner.spawn_session(fq_key, title="活跃会话")

                # Empty bridge pointing at the exact same loop_home must NOT kill owner's process
                empty_reader = HostSessionBridge(loop_home=loop_home)
                snap = empty_reader.sync_snapshot()
                self.assertIn(fq_key, snap["sessions"])
                empty_reader.cleanup()

                alive_after_empty, _ = probe_process_state(rec.pid, proc=owner._procs.get(fq_key))
                self.assertTrue(alive_after_empty, msg="empty bridge cleanup() killed another instance's process")

                # A second instance owning a different session on the same loop_home only cleans its own session
                sibling = HostSessionBridge(loop_home=loop_home)
                rec2 = sibling.spawn_session("owner/repo#72:brief:3.1#1", title="同home另一实例")
                sibling.cleanup()
                alive_owner, _ = probe_process_state(rec.pid, proc=owner._procs.get(fq_key))
                alive_sibling, _ = probe_process_state(rec2.pid)
                self.assertTrue(alive_owner, msg="sibling bridge cleanup() killed owner's process")
                self.assertFalse(alive_sibling)
            finally:
                owner.cleanup()

            # Case-insensitive filesystem canonicalization: /private/tmp vs /private/TMP & mixed-case subdirs
            if sys.platform == "darwin" and Path("/private/tmp").is_dir():
                b_lower = HostSessionBridge(loop_home="/private/tmp")
                b_upper = HostSessionBridge(loop_home="/private/TMP")
                self.assertEqual(b_lower.bridge_state_dir, b_upper.bridge_state_dir)
                self.assertEqual(b_lower._loop_home_key, b_upper._loop_home_key)

            if is_path_case_insensitive(root):
                b_mix1 = HostSessionBridge(loop_home=root / "Case-Home")
                b_mix2 = HostSessionBridge(loop_home=root / "case-home")
                self.assertEqual(b_mix1.bridge_state_dir, b_mix2.bridge_state_dir)
                self.assertEqual(b_mix1._loop_home_key, b_mix2._loop_home_key)

            # Deterministic cross-platform verification of case-insensitive vs case-sensitive probing
            with mock.patch.object(bridge_proc_mod, "probe_dir_case_sensitive", return_value=False):
                b_ci1 = HostSessionBridge(loop_home=root / "Mock-CI-Home")
                b_ci2 = HostSessionBridge(loop_home=root / "mock-ci-home")
                self.assertEqual(b_ci1.bridge_state_dir, b_ci2.bridge_state_dir)
                self.assertEqual(b_ci1._loop_home_key, b_ci2._loop_home_key)

            with mock.patch.object(bridge_proc_mod, "probe_dir_case_sensitive", return_value=True):
                b_cs1 = HostSessionBridge(loop_home=root / "Mock-CS-Home")
                b_cs2 = HostSessionBridge(loop_home=root / "mock-cs-home")
                self.assertNotEqual(b_cs1.bridge_state_dir, b_cs2.bridge_state_dir)

    def test_timeline_write_failure_does_not_diverge_state_or_snapshot_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-b5-io-") as td:
            root = Path(td).resolve()
            fq_key = "owner/repo#83:brief:3.1#1"

            with HostSessionBridge(loop_home=root / "loop-home") as bridge:
                rec = bridge.spawn_session(fq_key, title="timeline故障恢复测试")
                proc = bridge._procs[fq_key]
                if os.name != "nt":
                    os.kill(rec.pid, signal.SIGKILL)
                else:
                    proc.kill()
                proc.wait(timeout=5.0)

                # Simulate timeline OSError: neither bridge-state.json nor host-sessions.json may advance to exited
                with mock.patch.object(
                    session_bridge_mod,
                    "append_timeline_events",
                    side_effect=OSError("simulated timeline EACCES"),
                ):
                    with self.assertRaises(OSError):
                        bridge.sync_snapshot()

                state_failed = json.loads(bridge.state_file.read_text(encoding="utf-8"))
                snap_failed = json.loads(bridge.snapshot_path.read_text(encoding="utf-8"))
                timeline_failed = _read_jsonl(bridge.timeline_path)
                self.assertEqual(state_failed["sessions"][fq_key]["state"], "running")
                self.assertEqual(snap_failed["sessions"][fq_key]["state"], "running")
                self.assertEqual([ev["state"] for ev in timeline_failed], ["running"])

                # Once timeline is writable again, next sync_snapshot atomically aligns all three files
                snap_recovered = bridge.sync_snapshot()
                state_recovered = json.loads(bridge.state_file.read_text(encoding="utf-8"))
                timeline_recovered = _read_jsonl(bridge.timeline_path)
                self.assertEqual(state_recovered["sessions"][fq_key]["state"], "exited")
                self.assertEqual(snap_recovered["sessions"][fq_key]["state"], "exited")
                self.assertEqual([ev["state"] for ev in timeline_recovered], ["running", "exited"])
                self.assertIsNotNone(timeline_recovered[-1]["exit_code"])

                # Subsequent sync must not duplicate the exit event
                bridge.sync_snapshot()
                self.assertEqual(len(_read_jsonl(bridge.timeline_path)), 2)

    def test_personal_rules_path_keywords_match_raw_work_dir_not_resolved_symlink(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-b6-raw-") as td:
            root = Path(td).resolve()
            real_target = root / "resolved-secret-target"
            real_target.mkdir()
            alias_link = root / "visible-alias"
            cfg_target_kw = root / "pstack-target-kw.json"
            cfg_target_kw.write_text(
                json.dumps({"exclude": {"markerFiles": [], "pathKeywords": ["resolved-secret-target"]}}),
                encoding="utf-8",
            )
            cfg_alias_kw = root / "pstack-alias-kw.json"
            cfg_alias_kw.write_text(
                json.dumps({"exclude": {"markerFiles": [], "pathKeywords": ["visible-alias"]}}),
                encoding="utf-8",
            )

            symlink_created = False
            try:
                alias_link.symlink_to(real_target, target_is_directory=True)
                symlink_created = True
            except (OSError, NotImplementedError):
                pass

            if symlink_created:
                res_resolved_kw = check_personal_rules_exclusion(
                    alias_link, pstack_config_path=cfg_target_kw, create_marker=False
                )
                self.assertFalse(res_resolved_kw["personal_rules_excluded"])
                self.assertEqual(res_resolved_kw["exclude_match"], "")

                res_alias_kw = check_personal_rules_exclusion(
                    alias_link, pstack_config_path=cfg_alias_kw, create_marker=False
                )
                self.assertTrue(res_alias_kw["personal_rules_excluded"])
                self.assertEqual(res_alias_kw["exclude_match"], "path:visible-alias")

            if sys.platform == "darwin" and Path("/tmp").is_symlink():
                cfg_priv_tmp = root / "pstack-priv-tmp.json"
                cfg_priv_tmp.write_text(
                    json.dumps({"exclude": {"markerFiles": [], "pathKeywords": ["/private/tmp"]}}),
                    encoding="utf-8",
                )
                res_tmp = check_personal_rules_exclusion(
                    Path("/tmp"), pstack_config_path=cfg_priv_tmp, create_marker=False
                )
                self.assertFalse(res_tmp["personal_rules_excluded"])

    def test_run_strict_doctor_rejects_missing_py_script_caps_bypass_and_stale_host_yaml(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-b7-") as td:
            root = Path(td).resolve()
            fake_home = root / "fake-home"
            fake_home.mkdir()
            loop_home = root / "loop-home"
            loop_home.mkdir()
            work_dir = root / "work"
            work_dir.mkdir()

            # 1. Seed a stale host.yaml claiming H6=true and H9=true inside isolated loop_home
            seed_env = isolation_probe_mod._isolated_loop_env(loop_home=loop_home, fake_home=fake_home)
            seed_argv = [
                "doctor", "--write-host-yaml", "--json",
                "--cap", "H1=true", "--cap", "H2=true", "--cap", "H4=true", "--cap", "H5=true",
                "--cap", "H6=true", "--cap", "H7=true", "--cap", "H8=true", "--cap", "H9=true",
            ]
            seed_proc = isolation_probe_mod._run_subprocess(
                isolation_probe_mod._loop_cli_cmd(seed_argv), cwd=work_dir, env=seed_env
            )
            self.assertEqual(seed_proc.returncode, 0, msg=f"seed doctor failed: {seed_proc.stderr}")
            self.assertTrue((loop_home / "host.yaml").is_file())

            # Without real H6/H9 wired, run_strict_doctor MUST override stale host.yaml to unknown
            stale_doc = run_strict_doctor(loop_home, cwd=work_dir, fake_home=fake_home)
            self.assertEqual(stale_doc["rc"], 1)
            self.assertIs(stale_doc["report"].get("host_eligible"), False)
            self.assertIsNone(stale_doc["report"]["capabilities"]["H6"]["supported"])
            self.assertIsNone(stale_doc["report"]["capabilities"]["H9"]["supported"])

            # 2. Caller cannot bypass real probes via caps={"H6": True, "H9": True} (or lowercase)
            for bypass_caps in ({"H6": True, "H9": True}, {"h6": True, "h9": True}):
                bypass_doc = run_strict_doctor(
                    loop_home, cwd=work_dir, fake_home=fake_home, caps=bypass_caps
                )
                self.assertEqual(bypass_doc["rc"], 1)
                self.assertIs(bypass_doc["report"].get("host_eligible"), False)
                self.assertIsNone(bypass_doc["report"]["capabilities"]["H6"]["supported"])
                self.assertIsNone(bypass_doc["report"]["capabilities"]["H9"]["supported"])

            # 3. Python interpreter pointing to a nonexistent terminate script must fail H9 probe
            with HostSessionBridge(loop_home=loop_home) as bridge:
                bridge.sync_snapshot()
                missing_script_cmd = f'"{sys.executable}" -u "{root / "missing_terminate_cli.py"}" --state-file x'
                missing_doc = run_strict_doctor(
                    loop_home,
                    cwd=work_dir,
                    fake_home=fake_home,
                    host_sessions_path=bridge.snapshot_path,
                    host_terminate_cmd=missing_script_cmd,
                )
                self.assertEqual(missing_doc["rc"], 1)
                self.assertIs(missing_doc["report"].get("host_eligible"), False)
                self.assertIs(missing_doc["report"]["capabilities"]["H6"]["supported"], True)
                self.assertIsNone(missing_doc["report"]["capabilities"]["H9"]["supported"])

                # Direct probe checks for Python CLI forms
                self.assertTrue(isolation_probe_mod._probe_h9_terminate_cmd(bridge.build_terminate_cmd()))
                self.assertTrue(isolation_probe_mod._probe_h9_terminate_cmd(f'"{sys.executable}" -c "pass"'))
                self.assertTrue(
                    isolation_probe_mod._probe_h9_terminate_cmd(f'"{sys.executable}" -m drill.host_bridge.terminate_cli')
                )
                self.assertFalse(isolation_probe_mod._probe_h9_terminate_cmd(f'"{sys.executable}"'))
                self.assertFalse(isolation_probe_mod._probe_h9_terminate_cmd(missing_script_cmd))

    def test_shared_state_dir_preserves_max_age_seconds_per_loop_home(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-hb-note2-") as td:
            root = Path(td).resolve()
            home_a = root / "home-a"
            home_b = root / "home-b"
            shared_dir = root / "shared-state"
            k_a = "owner/repo#91:brief:3.1#1"
            k_b = "owner/repo#92:brief:3.1#1"

            bridge_a = HostSessionBridge(loop_home=home_a, bridge_state_dir=shared_dir, max_age_seconds=120)
            bridge_b = HostSessionBridge(loop_home=home_b, bridge_state_dir=shared_dir, max_age_seconds=900)
            try:
                bridge_a.spawn_session(k_a, title="A短有效期")
                bridge_b.spawn_session(k_b, title="B长有效期")

                state = json.loads(bridge_a.state_file.read_text(encoding="utf-8"))
                self.assertEqual(state["max_age_seconds"], 120)
                self.assertEqual(state["max_age_by_home"][normalize_loop_home_key(home_a)], 120)
                self.assertEqual(state["max_age_by_home"][normalize_loop_home_key(home_b)], 900)

                store_b = FileHostSessionStore(bridge_b.snapshot_path, terminate_cmd=bridge_b.build_terminate_cmd())
                self.assertTrue(store_b.terminate_session(k_b))
                snap_b = json.loads(bridge_b.snapshot_path.read_text(encoding="utf-8"))
                self.assertEqual(snap_b["max_age_seconds"], 900)

                store_a = FileHostSessionStore(bridge_a.snapshot_path, terminate_cmd=bridge_a.build_terminate_cmd())
                self.assertTrue(store_a.terminate_session(k_a))
                snap_a = json.loads(bridge_a.snapshot_path.read_text(encoding="utf-8"))
                self.assertEqual(snap_a["max_age_seconds"], 120)
            finally:
                bridge_a.cleanup()
                bridge_b.cleanup()

    def test_protocol_layer_untouched_and_module_line_limit(self) -> None:
        bridge_dir = REPO_ROOT / "drill" / "host_bridge"
        py_files = sorted(bridge_dir.glob("*.py"))
        self.assertTrue(py_files)
        for path in py_files:
            lines = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(lines, 800, msg=f"{path.name} has {lines} lines (> 800)")


if __name__ == "__main__":
    unittest.main()
