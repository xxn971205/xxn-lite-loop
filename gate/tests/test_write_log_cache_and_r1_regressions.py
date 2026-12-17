"""Regression tests for Checkup 2 write-log stat+tail cache, lock scoping, and Stage C safety."""

from __future__ import annotations

import copy
import io
import json
import multiprocessing
import os
import sys
import tempfile
import threading
import unittest
import weakref
from contextlib import chdir, contextmanager
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop import write_log as wl  # noqa: E402
from xxn_lite_loop import write_ops as wo_mod  # noqa: E402
from xxn_lite_loop.commands_partner import cmd_new  # noqa: E402
from xxn_lite_loop.engine import default_workdir  # noqa: E402
from xxn_lite_loop.follow import _poll_cache_path  # noqa: E402
from xxn_lite_loop.forge import ForgeError  # noqa: E402
from xxn_lite_loop.loop_help import format_help_text, run_help  # noqa: E402
from xxn_lite_loop.receipt import cmd_receipt  # noqa: E402
from xxn_lite_loop.schema import parse_comment_record, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore, reconcile_issue_write_log  # noqa: E402
from xxn_lite_loop.write_ops import create_demand_issue_with_intake, record_entry  # noqa: E402


def _write_plan_and_void(store_path: Path, log_path: Path, config: dict, issue_ref: str, cwd: str) -> None:
    forge = FakeForge(store_path)
    write_log = JsonlWriteLogStore(log_path, lock_timeout_seconds=2.0)
    with wo_mod._issue_lock_for(issue_ref, write_log=write_log, forge=forge, timeout_seconds=2.0):
        plan = record_entry(
            forge, config, issue_ref, "plan",
            {
                "key": "plan:v1", "version": 1, "tier": "直行",
                "stages": [
                    {"id": "3.1", "name": "交付", "kind": "交付", "task": "完成交付", "done_when": ["C1"]},
                ],
                "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"}, "review_limit": 3, "retro": False,
            },
            "规划", cwd=cwd, write_log=write_log,
        )
        void = record_entry(
            forge, config, issue_ref, "void", {"comment": plan["comment_id"], "reason": "用户确认调整规划"},
            "作废规划", cwd=cwd, write_log=write_log,
        )
    for result in (plan, void):
        if result["status"] != "新记" or "sync_warning" in result or result.get("view_sync_skipped_due_to_anomaly"):
            raise AssertionError(f"Concurrent write or ledger sync failed: {result}")


class TestWriteLogCacheAndR1R2Regressions(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "loop-home"
        self.partner_dir = self.home / "roles" / "搭档"
        self.partner_dir.mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / "forge.json"
        self.config_path = self.root / "config.json"
        self.cfg = {"owner": "alice", "repos": ["o/r"]}
        self.config_path.write_text(json.dumps(self.cfg, ensure_ascii=False), encoding="utf-8")
        self.log_path = self.home / "write-log.jsonl"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _seed_issue_with_plan(
        self,
        forge: FakeForge,
        wl_store: JsonlWriteLogStore,
        title: str,
        *,
        with_run_and_brief: bool = False,
    ) -> tuple[dict, Path | None]:
        iss = forge.create_issue("o/r", title, f"body-{title}", "alice", labels=["loop"])
        intake_rec = {
            "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
            "owner": "alice", "source": "用户", "repos": ["o/r"], "brought": {"需求说明": "正文"},
            "at": "2026-01-01T00:00:00Z",
        }
        c_in = forge.add_comment(iss["ref"], "alice", render_record_comment(title, intake_rec, "登记"))
        wl_store.append(iss["ref"], c_in, intake_rec)

        plan_rec = {
            "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
            "version": 1, "tier": "直行",
            "stages": [{"id": "3.1", "name": "交付1", "kind": "交付", "task": "交付实现", "done_when": ["C1"]}],
            "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"}, "review_limit": 3, "retro": False,
            "at": "2026-01-01T00:00:10Z",
        }
        c_pl = forge.add_comment(iss["ref"], "alice", render_record_comment(title, plan_rec, "路线"))
        wl_store.append(iss["ref"], c_pl, plan_rec)

        if not with_run_and_brief:
            return iss, None

        run_rec = {
            "v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [],
            "state": "on", "at": "2026-01-01T00:00:20Z",
        }
        c_ru = forge.add_comment(iss["ref"], "alice", render_record_comment(title, run_rec, "开工"))
        wl_store.append(iss["ref"], c_ru, run_rec)

        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            brief_dir = Path(default_workdir(iss, "3.1", 1))
        brief_dir.mkdir(parents=True, exist_ok=True)
        brief_rec = {
            "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
            "refs": [], "title": "t", "session": "阶段", "workdir": str(brief_dir), "done_when": ["C1"],
            "at": "2026-01-01T00:01:00Z",
        }
        c_br = forge.add_comment(iss["ref"], "alice", render_record_comment(title, brief_rec, "简报"))
        wl_store.append(iss["ref"], c_br, brief_rec)
        forge.register_session(f"{iss['ref']}:brief:3.1#1")
        return iss, brief_dir

    def test_write_log_cache_eliminates_read_amplification_o1_deepcopy_append_and_b6_recovery(self) -> None:
        """Checkup 2 §2.4 + R2 #1: <=2 scans for record_entry & 3-comment receipt, O(1) deepcopy on append, B6 preserved."""
        forge = FakeForge(self.store_path)
        wl_store = JsonlWriteLogStore(self.log_path)

        # Pre-seed 250 historical lines (with nested metadata to verify true deep-copy isolation)
        with self.log_path.open("wb") as fh:
            for idx in range(1, 251):
                line = json.dumps(
                    {
                        "issue": f"o/other#{idx}",
                        "comment_id": idx,
                        "key": f"patrol:hist-{idx}",
                        "kind": "patrol",
                        "digest": "0" * 64,
                        "meta": {"tags": ["orig"]},
                        "at": "2026-01-01T00:00:00Z",
                    },
                    ensure_ascii=False,
                )
                fh.write((line + "\n").encode("utf-8"))

        iss, _ = self._seed_issue_with_plan(forge, wl_store, "ReadAmpCheck", with_run_and_brief=False)

        # (1) Single record_entry() with trailing B6 half-line corruption -> recovers & scans <= 2 times
        with self.log_path.open("ab") as fh:
            fh.write(b'{"issue":"o/r#999","truncated":')

        scan_calls = 0
        orig_inspect = wl._inspect_jsonl_bytes

        def _counting_inspect(*a, **kw):
            nonlocal scan_calls
            scan_calls += 1
            return orig_inspect(*a, **kw)

        with (
            mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}),
            mock.patch.object(wl, "_inspect_jsonl_bytes", side_effect=_counting_inspect),
            mock.patch("sys.stderr", io.StringIO()),
        ):
            res = record_entry(
                forge, self.cfg, iss["ref"], "run", {"key": "run:1", "state": "on"}, "开工",
                cwd=str(self.partner_dir), write_log=wl_store,
            )
        self.assertEqual(res["status"], "新记")
        self.assertLessEqual(scan_calls, 2, f"record_entry triggered {scan_calls} scans (limit <= 2)")
        self.assertEqual(reconcile_issue_write_log(forge.get_issue(iss["ref"]), "alice", write_log=wl_store), [])

        # (2) Verify cache-hit append_entry never deep-copies the full historical list (R2 Quality Blocker #1)
        _ = wl_store.load_all_entries()
        deepcopy_list_calls = 0
        orig_deepcopy = copy.deepcopy

        def _counting_deepcopy(obj, *a, **kw):
            nonlocal deepcopy_list_calls
            if isinstance(obj, list) and len(obj) >= 100:
                deepcopy_list_calls += 1
            return orig_deepcopy(obj, *a, **kw)

        with mock.patch.object(wl.copy, "deepcopy", side_effect=_counting_deepcopy):
            wl_store.append_entry(
                {"issue": "o/other#999", "comment_id": 999, "key": "patrol:probe", "kind": "patrol", "digest": "1" * 64, "at": "2026-01-01T00:00:01Z"}
            )
        self.assertEqual(deepcopy_list_calls, 0, "append_entry must NOT deepcopy historical entry lists under global lock")

        # (2b) Verify strict worst-case O(1) memory allocation on cache-hit append_entry
        # Test at 55,540 (CPython list resize boundary) AND after concurrent verify_writable() cache replacement!
        import tracemalloc

        big_log = self.root / "big-write-log.jsonl"
        n_big = 55540
        big_lines = [
            json.dumps(
                {"issue": "o/other#1", "comment_id": i, "key": f"k:{i}", "kind": "patrol", "digest": "2" * 64, "at": "2026-01-01T00:00:00Z"},
                ensure_ascii=False,
            )
            for i in range(1, n_big + 1)
        ]
        big_log.write_text("\n".join(big_lines) + "\n", encoding="utf-8")
        big_store = JsonlWriteLogStore(big_log)
        big_store.verify_writable()
        old_cache = big_store._cache
        assert old_cache is not None and len(old_cache.base_entries) == n_big and old_cache.delta_count == 0
        # Pre-parse an independent snapshot before tracemalloc starts so tracemalloc measures ONLY append_entry()
        alt_store = JsonlWriteLogStore(big_log)
        alt_store.verify_writable()
        assert alt_store._cache is not None
        file_lock_held = False
        lock_state_at_finalization: list[tuple[bool, bool]] = []
        orig_file_lock = wl.file_lock

        @contextmanager
        def _track_file_lock(path: Path, *, timeout_seconds: float):
            nonlocal file_lock_held
            try:
                with orig_file_lock(path, timeout_seconds=timeout_seconds) as locked:
                    file_lock_held = True
                    yield locked
            finally:
                file_lock_held = False

        def _record_finalization() -> None:
            cache_lock_available = big_store._cache_lock.acquire(blocking=False)
            if cache_lock_available:
                big_store._cache_lock.release()
            lock_state_at_finalization.append((cache_lock_available, file_lock_held))

        weakref.finalize(alt_store._cache, _record_finalization).atexit = False

        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            big_store.append_entry(
                {"issue": "o/other#1", "comment_id": n_big + 1, "key": f"k:{n_big + 1}", "kind": "patrol", "digest": "3" * 64, "at": "2026-01-01T00:00:01Z"}
            )
            _, peak_bytes_1 = tracemalloc.get_traced_memory()
            # Simulate a concurrent verify_writable() publishing an independent 55,540-entry snapshot right before
            # cache publish. The overwritten snapshot must be finalized after both locks have been released.
            orig_match = big_store._match_cache_fd
            replaced_once = False

            def _match_then_replace(target: Path, fd: int):
                nonlocal replaced_once
                hit = orig_match(target, fd)
                if not replaced_once and hit is not None:
                    replaced_once = True
                    with big_store._cache_lock:
                        big_store._cache = alt_store._cache
                    alt_store._cache = None
                return hit

            tracemalloc.reset_peak()
            with (
                mock.patch.object(big_store, "_match_cache_fd", side_effect=_match_then_replace),
                mock.patch.object(wl, "file_lock", _track_file_lock),
            ):
                big_store.append_entry(
                    {"issue": "o/other#1", "comment_id": n_big + 2, "key": f"k:{n_big + 2}", "kind": "patrol", "digest": "4" * 64, "at": "2026-01-01T00:00:02Z"}
                )
            _, peak_bytes_2 = tracemalloc.get_traced_memory()
            self.assertTrue(replaced_once)
        finally:
            tracemalloc.stop()
        self.assertEqual(
            lock_state_at_finalization, [(True, False)],
            "Replaced snapshot must be finalized with _cache_lock and the write-log file lock released",
        )
        # Any O(N) list copy or resize at 55,540 entries would allocate > 400 KiB; immutable delta append stays < 64 KiB.
        self.assertLess(peak_bytes_1, 65536, f"Cache-hit append_entry allocated {peak_bytes_1} B (expected O(1) < 64 KB)")
        self.assertLess(peak_bytes_2, 65536, f"Second cache-hit append_entry allocated {peak_bytes_2} B (expected O(1) < 64 KB)")
        # Older immutable cache snapshot stays strictly at n_big while new cache sees n_big + 2
        self.assertEqual(len(old_cache.materialize_copies()), n_big)
        assert big_store._cache is not None and big_store._cache.delta_count == 2
        self.assertEqual(len(big_store.load_all_entries()), n_big + 2)

        # (2c) Verify first-read (cache miss) snapshot isolation against concurrent append_entry (PR #70 R1 Blocker #1)
        iso_log = self.root / "iso-write-log.jsonl"
        iso_store = JsonlWriteLogStore(iso_log)
        iso_store.append_entry(
            {"issue": "o/iso#1", "comment_id": 1, "key": "k:1", "kind": "patrol", "digest": "a" * 64, "at": "2026-01-01T00:00:00Z"}
        )
        iso_store._invalidate_cache()
        orig_store_cache = iso_store._store_cache
        injected = False

        def _store_then_concurrent_append(*a, **kw):
            nonlocal injected
            res_cache = orig_store_cache(*a, **kw)
            if not injected:
                injected = True
                iso_store.append_entry(
                    {"issue": "o/iso#1", "comment_id": 2, "key": "k:2", "kind": "patrol", "digest": "b" * 64, "at": "2026-01-01T00:00:01Z"}
                )
            return res_cache

        with mock.patch.object(iso_store, "_store_cache", side_effect=_store_then_concurrent_append):
            first_read = iso_store.load_all_entries()
        self.assertEqual([e["comment_id"] for e in first_read], [1])
        self.assertEqual([e["comment_id"] for e in iso_store.load_all_entries()], [1, 2])

        # (3) Verify true nested-object isolation on load_all_entries() snapshots (R2 Quality Note #4)
        snap1 = wl_store.load_all_entries()
        snap1[0]["meta"]["tags"].append("mutated")
        snap2 = wl_store.load_all_entries()
        self.assertEqual(snap2[0]["meta"]["tags"], ["orig"])

        # (4) 3-comment cmd_receipt() (2 reviews + 1 receipt): <= 2 scans & all 3 comments logged
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            brief_dir = Path(default_workdir(iss, "3.1", 1))
        brief_dir.mkdir(parents=True, exist_ok=True)
        brief_rec = {
            "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
            "refs": [], "title": "t", "session": "阶段", "workdir": str(brief_dir), "done_when": ["C1"],
            "at": "2026-01-01T00:01:00Z",
        }
        c_br = forge.add_comment(iss["ref"], "alice", render_record_comment("ReadAmpCheck", brief_rec, "简报"))
        wl_store.append(iss["ref"], c_br, brief_rec)
        forge.register_session(f"{iss['ref']}:brief:3.1#1")

        receipt_md = self.root / "receipt_3.md"
        receipt_md.write_text(
            "---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: ok\n"
            "reviews:\n  - round: 1\n    pass: false\n    blocking: 1\n"
            "    blocking_items:\n      - {anchor: AC-1, trigger_surface: public_cli_or_api, scope_origin: r1_initial}\n"
            "    summary: 首轮返修\n"
            "  - round: 2\n    pass: true\n    blocking: 0\n    summary: 二轮通过\n---\n三评论回执交付\n",
            encoding="utf-8",
        )
        args = loop_mod.build_parser().parse_args(
            [
                "--store", str(self.store_path), "--config", str(self.config_path),
                "receipt", "--brief", f"{iss['ref']}:brief:3.1#1", "--file", str(receipt_md),
            ]
        )

        scan_calls = 0
        prev_cwd = os.getcwd()
        try:
            os.chdir(brief_dir)
            with (
                mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}),
                mock.patch.object(wl, "_inspect_jsonl_bytes", side_effect=_counting_inspect),
                mock.patch("sys.stdout", io.StringIO()),
            ):
                rc = cmd_receipt(args, forge, self.cfg, write_log=wl_store)
        finally:
            os.chdir(prev_cwd)
        self.assertEqual(rc, 0)
        self.assertLessEqual(scan_calls, 2, f"3-comment cmd_receipt triggered {scan_calls} scans (limit <= 2)")
        logged_keys = {e["key"] for e in wl_store.load_issue_entries(iss["ref"]).values()}
        self.assertTrue({"review:3.1#1-r1", "review:3.1#1-r2", "receipt:3.1#1"}.issubset(logged_keys))
        self.assertEqual(reconcile_issue_write_log(forge.get_issue(iss["ref"]), "alice", write_log=wl_store), [])

    def test_receipt_does_not_hold_global_write_log_lock_during_remote_calls(self) -> None:
        """PR 2 R1 Blocker #1: cmd_receipt remote HTTP calls must NOT hold global write-log.jsonl.lock."""
        forge = FakeForge(self.store_path)
        wl_store = JsonlWriteLogStore(self.log_path)
        iss1, brief_dir = self._seed_issue_with_plan(forge, wl_store, "SlowReceipt", with_run_and_brief=True)
        iss2, _ = self._seed_issue_with_plan(forge, wl_store, "FastRecord", with_run_and_brief=False)
        assert brief_dir is not None

        receipt_md = self.root / "slow_receipt.md"
        receipt_md.write_text(
            "---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: ok\n"
            "reviews:\n  - round: 1\n    pass: true\n    blocking: 0\n    summary: ok\n---\n交付\n",
            encoding="utf-8",
        )
        args = loop_mod.build_parser().parse_args(
            [
                "--store", str(self.store_path), "--config", str(self.config_path),
                "receipt", "--brief", f"{iss1['ref']}:brief:3.1#1", "--file", str(receipt_md),
            ]
        )

        in_remote_call = threading.Event()
        release_remote_call = threading.Event()
        orig_add_comment = forge.add_comment

        def _slow_add_comment(ref: str, *a, **kw):
            if ref == iss1["ref"] and not in_remote_call.is_set():
                in_remote_call.set()
                release_remote_call.wait(timeout=5.0)
            return orig_add_comment(ref, *a, **kw)

        receipt_rc: list[int] = []
        receipt_err: list[BaseException] = []

        def _run_receipt() -> None:
            prev_cwd = os.getcwd()
            try:
                os.chdir(brief_dir)
                with mock.patch("sys.stdout", io.StringIO()):
                    receipt_rc.append(cmd_receipt(args, forge, self.cfg, write_log=wl_store))
            except BaseException as exc:  # pragma: no cover
                receipt_err.append(exc)
            finally:
                os.chdir(prev_cwd)

        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            with mock.patch.object(forge, "add_comment", side_effect=_slow_add_comment):
                t = threading.Thread(target=_run_receipt, daemon=True)
                t.start()
                self.assertTrue(in_remote_call.wait(timeout=5.0))
                try:
                    fast_store = JsonlWriteLogStore(self.log_path, lock_timeout_seconds=0.3)
                    res2 = record_entry(
                        FakeForge(self.store_path), self.cfg, iss2["ref"], "run",
                        {"key": "run:1", "state": "on"}, "并发开工",
                        cwd=str(self.partner_dir), write_log=fast_store,
                    )
                    self.assertEqual(res2["status"], "新记")
                finally:
                    release_remote_call.set()
                    t.join(timeout=5.0)
        self.assertEqual(receipt_err, [])
        self.assertEqual(receipt_rc, [0])

    def test_stage_c_read_failure_and_new_stage_c_issue_lock_serialization(self) -> None:
        """PR 2 R1 #2/#3 + R2 Security #1: Stage C errors degrade to warning; loop new holds issue lock during Stage C."""
        forge = FakeForge(self.store_path)
        wl_store = JsonlWriteLogStore(self.log_path)

        # (1) PermissionError on load_all_entries after Stage B append degrades to sync_warning
        orig_load, orig_append = wl_store.load_all_entries, wl_store.append_entry
        appended = False

        def _append_flag(entry):
            nonlocal appended
            r = orig_append(entry)
            appended = True
            return r

        def _fail_after_append():
            if appended:
                raise PermissionError("simulated Stage C read failure")
            return orig_load()

        with (
            mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}),
            mock.patch.object(wl_store, "append_entry", side_effect=_append_flag),
            mock.patch.object(wl_store, "load_all_entries", side_effect=_fail_after_append),
            mock.patch("sys.stderr", io.StringIO()),
        ):
            out = create_demand_issue_with_intake(
                forge, self.cfg, repo="o/r", title="StageCReadFail", raw_markdown="正文",
                cwd=str(self.partner_dir), write_log=wl_store,
            )
        self.assertIn("issue", out)
        self.assertIn("sync_warning", out)

        appended = False
        with (
            mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}),
            mock.patch.object(wl_store, "append_entry", side_effect=_append_flag),
            mock.patch.object(wl_store, "load_all_entries", side_effect=_fail_after_append),
            mock.patch("sys.stderr", io.StringIO()),
        ):
            rec_out = record_entry(
                forge, self.cfg, out["issue"], "run", {"key": "run:1", "state": "on"}, "开工",
                cwd=str(self.partner_dir), write_log=wl_store,
            )
        self.assertEqual(rec_out["status"], "新记")
        self.assertIn("sync_warning", rec_out)

        # (2) loop new Stage C acquires per-issue lock and degrades lock timeout to nonfatal sync_warning
        lock_refs: list[str] = []
        orig_issue_lock_for = wo_mod._issue_lock_for

        def _track_lock(ref: str, *a, **kw):
            lock_refs.append(ref)
            return orig_issue_lock_for(ref, *a, **kw)

        with (
            mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}),
            mock.patch.object(wo_mod, "_issue_lock_for", side_effect=_track_lock),
        ):
            out2 = create_demand_issue_with_intake(
                forge, self.cfg, repo="o/r", title="LockedStageC", raw_markdown="正文",
                cwd=str(self.partner_dir), write_log=JsonlWriteLogStore(self.log_path),
            )
        self.assertEqual(lock_refs, [out2["issue"]])

        with (
            mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}),
            mock.patch.object(wo_mod, "_issue_lock_for", side_effect=TimeoutError("lock busy")),
            mock.patch("sys.stderr", io.StringIO()),
        ):
            out3 = create_demand_issue_with_intake(
                forge, self.cfg, repo="o/r", title="LockTimeoutStageC", raw_markdown="正文",
                cwd=str(self.partner_dir), write_log=JsonlWriteLogStore(self.log_path),
            )
        self.assertIn("issue", out3)
        self.assertIn("sync_warning", out3)

    def test_new_stage_c_preserves_plan_and_void_from_another_process(self) -> None:
        forge = FakeForge(self.store_path)
        write_log = JsonlWriteLogStore(self.log_path)
        issue_lock_for = wo_mod._issue_lock_for

        def write_before_stage_c_lock(issue_ref, **kwargs):
            # A has committed intake and released the write session. Let B finish before A acquires the issue lock.
            writer = multiprocessing.get_context("spawn").Process(
                target=_write_plan_and_void,
                args=(self.store_path, self.log_path, self.cfg, issue_ref, str(self.partner_dir)),
            )
            writer.start()
            try:
                writer.join(timeout=15.0)
                self.assertEqual(writer.exitcode, 0, "Concurrent plan and void writer failed or timed out")
            finally:
                if writer.is_alive():
                    writer.kill()
                    writer.join()
                writer.close()
            return issue_lock_for(issue_ref, **kwargs)

        with (
            mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}),
            mock.patch.object(wo_mod, "_issue_lock_for", side_effect=write_before_stage_c_lock),
        ):
            out = create_demand_issue_with_intake(
                forge, self.cfg, repo="o/r", title="ConcurrentPlanAndVoid", raw_markdown="正文",
                cwd=str(self.partner_dir), write_log=write_log,
            )

        forge.refresh()
        issue = forge.get_issue(out["issue"])
        comments_by_kind = {}
        for comment in issue["comments"]:
            parsed = parse_comment_record(comment)
            self.assertIsInstance(parsed, dict)
            comments_by_kind[parsed["kind"]] = comment
        self.assertEqual(set(comments_by_kind), {"intake", "plan", "void", "ledger"})
        self.assertEqual(len(issue["comments"]), 4)
        self.assertIn("计划：无", comments_by_kind["ledger"]["body"])
        self.assertNotIn("计划：v1", comments_by_kind["ledger"]["body"])
        self.assertEqual(reconcile_issue_write_log(issue, "alice", write_log=write_log), [])

    def test_new_stage_c_refresh_forge_error_returns_issue_and_warning(self) -> None:
        forge = FakeForge(self.store_path)
        write_log = JsonlWriteLogStore(self.log_path)
        issue_lock_for = wo_mod._issue_lock_for
        demand = self.root / "demand.md"
        demand.write_text("正文", encoding="utf-8")
        args = loop_mod.build_parser().parse_args(
            ["new", "--repo", "o/r", "--title", "StageCRefreshFailure", "--file", str(demand)],
        )
        error_message = "simulated Stage C refresh failure"

        @contextmanager
        def fail_refresh_while_locked(issue_ref, **kwargs):
            with issue_lock_for(issue_ref, **kwargs), mock.patch.object(
                forge, "refresh", side_effect=ForgeError(error_message),
            ):
                yield

        with (
            chdir(self.partner_dir),
            mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}),
            mock.patch.object(wo_mod, "_issue_lock_for", side_effect=fail_refresh_while_locked),
            mock.patch("sys.stdout", io.StringIO()) as stdout,
            mock.patch("sys.stderr", io.StringIO()) as stderr,
        ):
            rc = cmd_new(args, forge, self.cfg, write_log=write_log)

        self.assertEqual(rc, 0)
        out = json.loads(stdout.getvalue())
        self.assertEqual(out["issue"], "o/r#1")
        self.assertIn("sync_warning", out)
        self.assertIn(error_message, out["sync_warning"])
        self.assertIn(f"WARNING: {out['sync_warning']}", stderr.getvalue())
        forge.refresh()
        issue = forge.get_issue(out["issue"])
        intake, = issue["comments"]
        self.assertEqual(parse_comment_record(intake)["kind"], "intake")
        self.assertEqual(intake["url"], out["intake_url"])
        self.assertEqual(reconcile_issue_write_log(issue, "alice", write_log=write_log), [])

    def test_follow_win_home_fallback_and_help_skills_skipped_doctor(self) -> None:
        """PR 2 R1 Blockers #3 (follow tempfile) & #4 (help --skills truthful skipped doctor)."""
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": r"C:\Users\alice\.xxn-loop"}):
            p = _poll_cache_path(fallback_dir=None)
        self.assertIsNotNone(p)
        assert p is not None
        self.assertEqual(p.name, "follow-poll-cache.json")

        args = loop_mod.build_parser().parse_args(["help", "--skills", "--json"])
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            rc, payload = run_help(args, cwd=self.root)
        self.assertEqual(rc, 0)
        doc = payload["doctor_summary"]
        self.assertTrue(doc["skipped"])
        self.assertIsNone(doc["ok"])
        self.assertIsNone(doc["hooks_ready"])
        self.assertIn("环境自检=未检查（仅查技能）", format_help_text(payload))


if __name__ == "__main__":
    unittest.main()
