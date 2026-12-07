"""Unit tests for write_log.py: B6 JSONL half-line recovery, duplicate_delivery reconciliation, and cross-platform locks."""

from __future__ import annotations

import errno
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import file_locks as fl  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop import write_log as wl  # noqa: E402
from xxn_lite_loop.schema import render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import (  # noqa: E402
    JsonlWriteLogStore,
    WriteLogCorruptedError,
    WriteLogStore,
    comment_semantic_hash,
    content_digest,
    issue_lock,
    issue_lock_path,
    reconcile_issue_write_log,
    write_log_path,
)


def _make_comment(cid: int, owner: str, rec: dict, body_text: str, title: str = "Demo") -> dict:
    return {
        "id": cid,
        "author": owner,
        "body": render_record_comment(title, rec, body_text),
        "url": f"https://fake.git/o/r/issues/1#issuecomment-{cid}",
    }


class TestWriteLogDurabilityAndReconciliation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.log_file = self.root / "write-log.jsonl"
        self.store = JsonlWriteLogStore(self.log_file)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_protocol_reexports_and_no_forge_path_coupling(self) -> None:
        self.assertIsInstance(self.store, WriteLogStore)
        self.assertTrue(callable(reconcile_issue_write_log))

        # Verify explicit fallback_dir resolves Windows-simulated LOOP_HOME on POSIX without touching forge.path
        if os.name != "nt":
            fallback = self.root / "fallback-store"
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": r"C:\Users\alice\.xxn-loop"}):
                self.assertEqual(write_log_path(fallback_dir=fallback), fallback / "write-log.jsonl")
                lock_p = issue_lock_path("o/r#1", fallback_dir=fallback)
                self.assertEqual(lock_p.parent, fallback / "locks")

        # Static guard: zero forge.path references anywhere under src/xxn_lite_loop/
        for py_file in (SRC_DIR / "xxn_lite_loop").rglob("*.py"):
            text = py_file.read_text(encoding="utf-8")
            self.assertNotIn("forge.path", text, f"unexpected forge.path reference in {py_file}")

    def test_b6_trailing_half_line_read_and_truncate_before_append(self) -> None:
        owner = "alice"
        rec1 = {"v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "at": "2026-01-01T00:00:00Z"}
        rec2 = {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on", "at": "2026-01-01T00:01:00Z"}
        c1 = _make_comment(1, owner, rec1, "登记需求")
        c2 = _make_comment(2, owner, rec2, "开工")

        self.store.append("o/r#1", c1, rec1)
        # Simulate crash mid-write leaving a truncated UTF-8/JSON trailing fragment (no newline)
        truncated_utf8 = '{"issue":"o/r#1","comment_id":2,"kind":"开'.encode("utf-8")[:-1]
        with self.log_file.open("ab") as fh:
            fh.write(truncated_utf8)

        # Reading must NOT crash, ignores trailing half-line, emits warning, and reports missing c2 in reconciliation
        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            loaded = self.store.load_issue_entries("o/r#1")
        self.assertEqual(set(loaded.keys()), {1})
        self.assertTrue(self.store.last_warnings)
        self.assertIn("WARNING:", err_buf.getvalue())

        issue = {"ref": "o/r#1", "repo": "o/r", "number": 1, "comments": [c1, c2]}
        with redirect_stderr(io.StringIO()):
            mismatches = reconcile_issue_write_log(issue, owner, write_log=self.store)
        self.assertEqual(len(mismatches), 1)
        self.assertEqual(mismatches[0]["comment_id"], 2)

        # Appending recovery entry must truncate trailing fragment first so no interior broken line is created
        with redirect_stderr(io.StringIO()):
            self.store.append("o/r#1", c2, rec2)

        raw_lines = self.log_file.read_bytes().splitlines()
        self.assertEqual(len(raw_lines), 2)
        parsed_lines = [json.loads(line.decode("utf-8")) for line in raw_lines]
        self.assertEqual([e["comment_id"] for e in parsed_lines], [1, 2])
        self.assertEqual(reconcile_issue_write_log(issue, owner, write_log=self.store), [])

    def test_b6_empty_file_half_line_and_unterminated_valid_json_and_trailing_bad_newline(self) -> None:
        # Case 1: Only a half-line in an otherwise empty file
        self.log_file.write_bytes(b'{"issue":"o/r#1","comment_id":1')
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.store.load_issue_entries("o/r#1"), {})
        rec1 = {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on", "at": "2026-01-01T00:00:00Z"}
        c1 = _make_comment(1, "alice", rec1, "开工")
        with redirect_stderr(io.StringIO()):
            self.store.append("o/r#1", c1, rec1)
        self.assertEqual(set(self.store.load_issue_entries("o/r#1").keys()), {1})

        # Case 2: Syntactically valid JSON missing trailing newline is treated as incomplete write
        good_line = json.dumps({"issue": "o/r#1", "comment_id": 1, "key": "run:1", "kind": "run", "digest": "a", "at": "t"}).encode("utf-8")
        unterminated = json.dumps({"issue": "o/r#1", "comment_id": 2, "key": "run:2", "kind": "run", "digest": "b", "at": "t"}).encode("utf-8")
        self.log_file.write_bytes(good_line + b"\n" + unterminated)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(set(self.store.load_issue_entries("o/r#1").keys()), {1})
        rec2 = {"v": 1, "kind": "run", "key": "run:2", "by": "搭档", "stage": "", "refs": [], "state": "off", "at": "2026-01-01T00:02:00Z"}
        c2 = _make_comment(2, "alice", rec2, "暂停")
        with redirect_stderr(io.StringIO()):
            self.store.append("o/r#1", c2, rec2)
        self.assertEqual(set(self.store.load_issue_entries("o/r#1").keys()), {1, 2})
        self.assertTrue(self.log_file.read_bytes().endswith(b"\n"))

        # Case 3: Trailing corrupted line WITH newline
        self.log_file.write_bytes(good_line + b"\n" + b'{"broken":\n')
        with redirect_stderr(io.StringIO()):
            self.assertEqual(set(self.store.load_issue_entries("o/r#1").keys()), {1})
        with redirect_stderr(io.StringIO()):
            self.store.append("o/r#1", c2, rec2)
        self.assertEqual(len(self.log_file.read_bytes().splitlines()), 2)

    def test_b6_interior_corrupted_line_raises_explicit_error(self) -> None:
        line1 = json.dumps({"issue": "o/r#1", "comment_id": 1, "key": "intake", "kind": "intake", "digest": "a", "at": "t"}).encode("utf-8")
        line3 = json.dumps({"issue": "o/r#1", "comment_id": 3, "key": "run:1", "kind": "run", "digest": "c", "at": "t"}).encode("utf-8")
        self.log_file.write_bytes(line1 + b"\n" + b'{"corrupted_mid":\n' + line3 + b"\n")

        with self.assertRaises(WriteLogCorruptedError):
            self.store.load_issue_entries("o/r#1")
        with self.assertRaises(WriteLogCorruptedError):
            self.store.append_entry({"issue": "o/r#1", "comment_id": 4, "key": "run:2", "kind": "run", "digest": "d", "at": "t"})

    def test_b6_single_os_write_no_second_write_and_rollback_on_short_write(self) -> None:
        entry1 = {"issue": "o/r#1", "comment_id": 1, "key": "intake", "kind": "intake", "digest": "a", "at": "t"}
        self.store.append_entry(entry1)
        before_bytes = self.log_file.read_bytes()

        real_os_write = os.write
        write_calls = 0

        def _short_write(fd: int, data: bytes) -> int:
            nonlocal write_calls
            write_calls += 1
            partial = data[: max(1, len(data) // 2)]
            return real_os_write(fd, partial)

        with mock.patch.object(wl.os, "write", side_effect=_short_write):
            with self.assertRaises(OSError):
                self.store.append_entry(
                    {"issue": "o/r#1", "comment_id": 2, "key": "run:1", "kind": "run", "digest": "b", "at": "t"}
                )

        self.assertEqual(write_calls, 1, "B6 requires single os.write without second-write stitching")
        self.assertEqual(self.log_file.read_bytes(), before_bytes, "short write must roll back cleanly")

    def test_compat_forge_arg_uses_forge_fallback_dir_on_windows_sim(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX Windows-path simulation check")
        store_dir = self.root / "isolated-forge"
        store_dir.mkdir()
        forge = FakeForge(store_dir / ".fake-forge.json")
        iss = forge.create_issue("o/r", "WinSim", "body", "alice", labels=["loop"])
        rec = {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on", "at": "2026-01-01T00:00:00Z"}
        comment = forge.add_comment(iss["ref"], "alice", render_record_comment("WinSim", rec, "开工"))

        from xxn_lite_loop.write_ops import _append_write_log
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": r"C:\Users\alice\.xxn-loop"}):
            _append_write_log(iss["ref"], comment, rec, forge=forge)
            self.assertTrue((store_dir / "write-log.jsonl").is_file())
            self.assertEqual(reconcile_issue_write_log(forge.get_issue(iss["ref"]), "alice", forge=forge), [])

            # Delete platform comment -> compat forge= call MUST detect missing platform comment
            forge.data["repos"]["o/r"]["issues"]["1"]["comments"].clear()
            forge.save()
            mismatches = reconcile_issue_write_log(forge.get_issue(iss["ref"]), "alice", forge=forge)
            self.assertEqual(len(mismatches), 1)
            self.assertIn("平台上缺失本机已记录的评论", mismatches[0]["reason"])

    def test_duplicate_delivery_classification_positive_and_negative(self) -> None:
        owner = "alice"
        base_rec = {
            "v": 1,
            "kind": "review",
            "key": "review:3.1#1-r1",
            "by": "阶段",
            "stage": "3.1",
            "attempt": 1,
            "round": 1,
            "result": "通过",
            "refs": ["brief:3.1#1"],
        }
        primary_rec = {**base_rec, "at": "2026-01-01T00:02:00Z"}
        late_dup_rec = {**base_rec, "at": "2026-01-01T00:00:10Z"}
        primary_c = _make_comment(11, owner, primary_rec, "评审通过")
        late_dup_earlier_cid = _make_comment(10, owner, late_dup_rec, "评审通过")
        late_dup_later_cid = _make_comment(12, owner, late_dup_rec, "评审通过")

        sem_hash = comment_semantic_hash(primary_c)
        self.assertIsNotNone(sem_hash)
        self.assertEqual(sem_hash, comment_semantic_hash(late_dup_earlier_cid))

        self.store.append(
            "o/r#1",
            primary_c,
            primary_rec,
            extra={
                "semantic_hash": sem_hash,
                "pre_write_max_comment_id": 9,
                "brief_key": "o/r#1:brief:3.1#1",
                "resend_of": "2026-01-01T00:00:00Z",
            },
        )

        # Positive: both cid=10 (< primary 11, > pre_max 9) and cid=12 (> primary 11) classify cleanly as duplicate_delivery
        issue = {"ref": "o/r#1", "repo": "o/r", "number": 1, "comments": [late_dup_earlier_cid, primary_c, late_dup_later_cid]}
        self.assertEqual(reconcile_issue_write_log(issue, owner, write_log=self.store), [])
        entries = self.store.load_issue_entries("o/r#1")
        self.assertTrue(entries[10].get("duplicate_delivery"))
        self.assertEqual(entries[10].get("primary_comment_id"), 11)
        self.assertTrue(entries[12].get("duplicate_delivery"))
        self.assertEqual(entries[12].get("primary_comment_id"), 11)

        # Negative 1: same key but altered human body (different semantic_hash) -> MUST report mismatch
        tampered_c = _make_comment(13, owner, late_dup_rec, "评审通过（被篡改内容）")
        issue_bad_body = {"ref": "o/r#1", "repo": "o/r", "number": 1, "comments": [primary_c, tampered_c]}
        mismatches = reconcile_issue_write_log(issue_bad_body, owner, write_log=self.store)
        self.assertTrue(any(m["comment_id"] == 13 for m in mismatches), mismatches)

        # Negative 2: cid <= pre_write_max_comment_id -> MUST report mismatch
        too_old_c = _make_comment(8, owner, late_dup_rec, "评审通过")
        issue_too_old = {"ref": "o/r#1", "repo": "o/r", "number": 1, "comments": [too_old_c, primary_c]}
        mismatches = reconcile_issue_write_log(issue_too_old, owner, write_log=self.store)
        self.assertTrue(any(m["comment_id"] == 8 for m in mismatches), mismatches)

        # Negative 3: primary comment tampered on platform -> must NOT whitewash duplicate
        tampered_primary = dict(primary_c, body=primary_c["body"] + "\nextra")
        fresh_store = JsonlWriteLogStore(self.root / "fresh.jsonl")
        fresh_store.append(
            "o/r#1",
            primary_c,
            primary_rec,
            extra={"semantic_hash": sem_hash, "pre_write_max_comment_id": 9, "brief_key": "brief:3.1#1"},
        )
        mismatches = reconcile_issue_write_log(
            {"ref": "o/r#1", "repo": "o/r", "number": 1, "comments": [tampered_primary, late_dup_later_cid]},
            owner,
            write_log=fresh_store,
        )
        self.assertEqual({m["comment_id"] for m in mismatches}, {11, 12})


class TestCrossPlatformIssueLock(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_lock_path_normalization_and_same_thread_reentrancy(self) -> None:
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            p1 = issue_lock_path("Org/Repo#42")
            p2 = issue_lock_path(" org/repo#42 ")
            p3 = issue_lock_path("org/repo#0042")
            self.assertEqual(p1, p2)
            self.assertEqual(p1, p3)
            self.assertEqual(issue_lock_path("grp/proj!1"), issue_lock_path("GRP/PROJ!01"))
            self.assertEqual(p1.parent, self.home.resolve() / "locks")
            self.assertTrue(p1.name.endswith(".lock"))

            with issue_lock("Org/Repo#42") as outer:
                with issue_lock("org/repo#042") as inner:
                    self.assertEqual(outer, inner)

    def test_in_process_multithread_mutual_exclusion(self) -> None:
        events: list[tuple[str, float]] = []
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            ready = threading.Event()

            def _worker(name: str, hold: float) -> None:
                with issue_lock("o/r#99"):
                    events.append((f"{name}:enter", time.monotonic()))
                    if name == "t1":
                        ready.set()
                    time.sleep(hold)
                    events.append((f"{name}:exit", time.monotonic()))

            t1 = threading.Thread(target=_worker, args=("t1", 0.15))
            t2 = threading.Thread(target=_worker, args=("t2", 0.05))
            t1.start()
            self.assertTrue(ready.wait(timeout=5.0))
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

        order = [tag for tag, _ in events]
        self.assertEqual(order, ["t1:enter", "t1:exit", "t2:enter", "t2:exit"])

    def test_cross_process_mutual_exclusion(self) -> None:
        acquired_flag = self.home / "child_acquired.txt"
        released_flag = self.home / "child_released.txt"
        child_code = f"""
import os, sys, time
from pathlib import Path
sys.path.insert(0, {str(SRC_DIR)!r})
os.environ["XXN_LOOP_HOME"] = {str(self.home)!r}
from xxn_lite_loop.write_log import issue_lock
with issue_lock("o/r#77"):
    Path({str(acquired_flag)!r}).write_text("locked", encoding="utf-8")
    time.sleep(0.25)
    Path({str(released_flag)!r}).write_text("releasing", encoding="utf-8")
"""
        proc = subprocess.Popen([sys.executable, "-c", child_code])
        try:
            deadline = time.monotonic() + 10.0
            while not acquired_flag.exists():
                self.assertLess(time.monotonic(), deadline, "child process did not acquire lock in time")
                time.sleep(0.01)

            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                with issue_lock("o/r#77"):
                    self.assertTrue(
                        released_flag.exists(),
                        "parent entered critical section before child released OS file lock",
                    )
        finally:
            proc.wait(timeout=10.0)
            self.assertEqual(proc.returncode, 0)

    def test_cross_process_lock_respects_timeout_seconds(self) -> None:
        acquired_flag = self.home / "timeout_child_acquired.txt"
        child_code = f"""
import os, sys, time
from pathlib import Path
sys.path.insert(0, {str(SRC_DIR)!r})
os.environ["XXN_LOOP_HOME"] = {str(self.home)!r}
from xxn_lite_loop.write_log import issue_lock
with issue_lock("o/r#88"):
    Path({str(acquired_flag)!r}).write_text("locked", encoding="utf-8")
    time.sleep(0.45)
"""
        proc = subprocess.Popen([sys.executable, "-c", child_code])
        try:
            deadline = time.monotonic() + 10.0
            while not acquired_flag.exists():
                self.assertLess(time.monotonic(), deadline, "child process did not acquire lock in time")
                time.sleep(0.01)

            t0 = time.monotonic()
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                with self.assertRaises(TimeoutError):
                    with issue_lock("o/r#88", timeout_seconds=0.05):
                        pass
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.35, f"expected prompt timeout, waited {elapsed:.3f}s")
        finally:
            proc.wait(timeout=10.0)
            self.assertEqual(proc.returncode, 0)

    def test_windows_msvcrt_lock_retry_and_unlock_contract(self) -> None:
        calls: list[tuple[int, int, int]] = []
        state = {"attempts": 0}

        def _fake_locking(fd: int, mode: int, nbytes: int) -> None:
            calls.append((fd, mode, nbytes))
            if mode == 2:
                state["attempts"] += 1
                if state["attempts"] == 1:
                    raise OSError(errno.EDEADLK, "resource deadlock")

        fake_msvcrt = types.SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=_fake_locking)
        fd = os.open(str(self.home / "win.lock"), os.O_RDWR | os.O_CREAT, 0o666)
        try:
            with mock.patch.object(fl.os, "name", "nt"), mock.patch.object(fl, "msvcrt", fake_msvcrt, create=True):
                wl._lock_fd(fd, deadline=time.monotonic() + 2.0)
                wl._unlock_fd(fd)
        finally:
            os.close(fd)

        self.assertEqual(state["attempts"], 2)
        self.assertEqual([mode for _, mode, _ in calls], [2, 2, 0])

        # Also verify Windows non-blocking timeout raises TimeoutError promptly
        def _always_busy(fd: int, mode: int, nbytes: int) -> None:
            if mode == 2:
                raise OSError(errno.EACCES, "locked")

        busy_msvcrt = types.SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=_always_busy)
        fd2 = os.open(str(self.home / "win-busy.lock"), os.O_RDWR | os.O_CREAT, 0o666)
        try:
            with mock.patch.object(fl.os, "name", "nt"), mock.patch.object(fl, "msvcrt", busy_msvcrt, create=True):
                with self.assertRaises(TimeoutError):
                    wl._lock_fd(fd2, deadline=time.monotonic() + 0.03)
        finally:
            os.close(fd2)

    def test_lock_never_retries_after_deadline_even_if_released_late(self) -> None:
        clock = {"now": 100.0}
        released = {"done": False}
        attempts = {"count": 0}

        def _fake_monotonic() -> float:
            return clock["now"]

        def _fake_sleep(secs: float) -> None:
            # Simulate scheduler wake-up slightly past deadline while holder releases lock late
            clock["now"] += secs + 0.05
            released["done"] = True

        def _fake_flock(fd: int, flags: int) -> None:
            attempts["count"] += 1
            if not released["done"]:
                raise OSError(errno.EAGAIN, "busy")

        fake_fcntl = types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=_fake_flock)
        fd = os.open(str(self.home / "late-release.lock"), os.O_RDWR | os.O_CREAT, 0o666)
        try:
            with (
                mock.patch.object(fl.os, "name", "posix"),
                mock.patch.object(fl.time, "monotonic", side_effect=_fake_monotonic),
                mock.patch.object(fl.time, "sleep", side_effect=_fake_sleep),
                mock.patch.object(fl, "fcntl", fake_fcntl, create=True),
            ):
                with self.assertRaises(TimeoutError):
                    wl._lock_fd(fd, deadline=100.05)
        finally:
            os.close(fd)
        self.assertEqual(attempts["count"], 1, "must not retry flock after deadline has passed")

        # Same check for Windows LK_NBLCK path
        clock["now"] = 200.0
        released["done"] = False
        attempts["count"] = 0

        def _fake_locking(fd_arg: int, mode: int, nbytes: int) -> None:
            attempts["count"] += 1
            if not released["done"]:
                raise OSError(errno.EACCES, "busy")

        fake_msvcrt = types.SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=_fake_locking)
        fd2 = os.open(str(self.home / "late-release-win.lock"), os.O_RDWR | os.O_CREAT, 0o666)
        try:
            with (
                mock.patch.object(fl.os, "name", "nt"),
                mock.patch.object(fl.time, "monotonic", side_effect=_fake_monotonic),
                mock.patch.object(fl.time, "sleep", side_effect=_fake_sleep),
                mock.patch.object(fl, "msvcrt", fake_msvcrt, create=True),
            ):
                with self.assertRaises(TimeoutError):
                    wl._lock_fd(fd2, deadline=200.05)
        finally:
            os.close(fd2)
        self.assertEqual(attempts["count"], 1, "must not retry msvcrt.locking after deadline has passed")


class TestWriteLogCliRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "loop-home"
        self.partner_dir = self.home / "roles" / "搭档"
        self.partner_dir.mkdir(parents=True)
        self.store_path = self.root / ".fake-forge.json"
        self.config_path = self.root / ".loop-config.json"
        self.config_path.write_text(json.dumps({"owner": "alice", "repos": ["o/r"]}), encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, *cli_args: str, cwd: Path | None = None) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        prev_cwd = os.getcwd()
        argv = ["--store", str(self.store_path), "--config", str(self.config_path), *cli_args]
        try:
            os.chdir(cwd or self.partner_dir)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                with mock.patch("sys.stdout", out_buf), redirect_stderr(err_buf):
                    rc = loop_mod.main(argv)
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_corrupted_interior_log_rejects_cli_writes_with_zero_platform_mutation(self) -> None:
        forge = FakeForge(self.store_path)
        iss = forge.create_issue("o/r", "Existing", "body", "alice", labels=["loop"])
        intake_rec = {
            "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
            "owner": "alice", "source": "用户", "repos": ["o/r"], "brought": {"需求说明": "正文"},
            "at": "2026-01-01T00:00:00Z",
        }
        c1 = forge.add_comment(iss["ref"], "alice", render_record_comment("Existing", intake_rec, "登记"))
        log_path = self.home / "write-log.jsonl"
        line1 = json.dumps(
            {"issue": iss["ref"], "comment_id": c1["id"], "key": "intake", "kind": "intake", "digest": content_digest(c1["body"]), "at": "t"},
            ensure_ascii=False,
        ).encode("utf-8")
        line3 = json.dumps(
            {"issue": iss["ref"], "comment_id": 999, "key": "run:9", "kind": "run", "digest": "x", "at": "t"},
            ensure_ascii=False,
        ).encode("utf-8")
        log_path.write_bytes(line1 + b"\n" + b'{"corrupted_mid":\n' + line3 + b"\n")

        # 1) `loop new` must fail rc=1 with ZERO new issues created
        intake_md = self.root / "intake.md"
        intake_md.write_text("---\nsource: 用户\nrepos:\n  - o/r\n---\n新需求正文\n", encoding="utf-8")
        rc1, _, err1 = self._run_cli("new", "--repo", "o/r", "--title", "ShouldNotCreate", "--file", str(intake_md))
        self.assertEqual(rc1, 1)
        self.assertIn("损坏", err1)
        forge.reload()
        self.assertEqual(list(forge.data["repos"]["o/r"]["issues"].keys()), ["1"])

        # 2) `loop record run` and its retry must both fail rc=1 with ZERO new comments (never return `已存在`)
        run_md = self.root / "run.md"
        run_md.write_text("---\nstate: on\n---\n开工\n", encoding="utf-8")
        before_comments = len(forge.get_issue(iss["ref"])["comments"])
        for _ in range(2):
            rc2, out2, err2 = self._run_cli("record", "run", "--issue", iss["ref"], "--file", str(run_md))
            self.assertEqual(rc2, 1)
            self.assertNotIn("已存在", out2)
            self.assertIn("损坏", err2)
            forge.reload()
            self.assertEqual(len(forge.get_issue(iss["ref"])["comments"]), before_comments)

    def test_close_rejected_by_d1_precheck_does_not_append_duplicate_delivery(self) -> None:
        forge = FakeForge(self.store_path)
        iss = forge.create_issue("o/r", "ClosePrecheck", "body", "alice", labels=["loop"])
        intake_rec = {
            "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
            "owner": "alice", "source": "用户", "repos": ["o/r"], "brought": {"需求说明": "正文"},
            "at": "2026-01-01T00:00:00Z",
        }
        c1 = forge.add_comment(iss["ref"], "alice", render_record_comment("ClosePrecheck", intake_rec, "登记"))
        rev_base = {
            "v": 1, "kind": "review", "key": "review:3.1#1-r1", "by": "阶段", "stage": "3.1",
            "attempt": 1, "round": 1, "result": "通过", "refs": ["brief:3.1#1"],
        }
        c_primary = forge.add_comment(
            iss["ref"], "alice", render_record_comment("ClosePrecheck", {**rev_base, "at": "2026-01-01T00:02:00Z"}, "评审通过")
        )
        # Add a provable duplicate_delivery comment on platform
        forge.add_comment(
            iss["ref"], "alice", render_record_comment("ClosePrecheck", {**rev_base, "at": "2026-01-01T00:00:10Z"}, "评审通过")
        )

        store = JsonlWriteLogStore(self.home / "write-log.jsonl")
        store.append(iss["ref"], c1, intake_rec)
        store.append(
            iss["ref"],
            c_primary,
            {**rev_base, "at": "2026-01-01T00:02:00Z"},
            extra={
                "semantic_hash": comment_semantic_hash(c_primary),
                "pre_write_max_comment_id": c1["id"],
                "brief_key": f"{iss['ref']}:brief:3.1#1",
            },
        )
        before_log = (self.home / "write-log.jsonl").read_bytes()

        # D1 is NOT satisfied (no plan/stages done), so `loop close --result 完成` MUST return rc=1 with ZERO log growth
        rc, _, err = self._run_cli("close", "--issue", iss["ref"], "--result", "完成", "--reason", "尝试过早收尾")
        self.assertEqual(rc, 1)
        self.assertIn("D1", err)
        self.assertEqual((self.home / "write-log.jsonl").read_bytes(), before_log)

    def test_cmd_receipt_dry_run_uses_explicit_write_log_not_corrupted_default(self) -> None:
        forge = FakeForge(self.store_path)
        iss = forge.create_issue("o/r", "ExplicitLogReceipt", "old body", "alice", labels=["loop"])
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        dedicated_log = JsonlWriteLogStore(self.root / "dedicated-write-log.jsonl")

        # Corrupt the default LOOP_HOME write-log.jsonl with an interior broken line
        default_log = self.home / "write-log.jsonl"
        default_log.write_bytes(b'{"issue":"o/r#1","comment_id":1}\n{"broken":\n{"issue":"o/r#1","comment_id":2}\n')

        from xxn_lite_loop.engine import default_workdir
        from xxn_lite_loop.receipt import cmd_receipt
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            brief_dir = Path(default_workdir(iss, "3.1", 1))
        brief_dir.mkdir(parents=True, exist_ok=True)
        intake_rec = {
            "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
            "owner": "alice", "source": "用户", "repos": ["o/r"], "brought": {"需求说明": "正文"},
            "at": "2026-01-01T00:00:00Z",
        }
        c_in = forge.add_comment(iss["ref"], "alice", render_record_comment("ExplicitLogReceipt", intake_rec, "登记"))
        dedicated_log.append(iss["ref"], c_in, intake_rec)

        plan_rec = {
            "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
            "version": 1, "tier": "直行",
            "stages": [{"id": "3.1", "name": "交付1", "kind": "交付"}],
            "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"}, "review_limit": 3, "retro": False,
            "at": "2026-01-01T00:00:10Z",
        }
        c_pl = forge.add_comment(iss["ref"], "alice", render_record_comment("ExplicitLogReceipt", plan_rec, "路线"))
        dedicated_log.append(iss["ref"], c_pl, plan_rec)

        run_rec = {
            "v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [],
            "state": "on", "at": "2026-01-01T00:00:20Z",
        }
        c_ru = forge.add_comment(iss["ref"], "alice", render_record_comment("ExplicitLogReceipt", run_rec, "开工"))
        dedicated_log.append(iss["ref"], c_ru, run_rec)

        brief_rec = {
            "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
            "refs": [], "title": "t", "session": "阶段", "workdir": str(brief_dir), "done_when": ["C1"],
            "at": "2026-01-01T00:01:00Z",
        }
        c_br = forge.add_comment(iss["ref"], "alice", render_record_comment("ExplicitLogReceipt", brief_rec, "简报"))
        dedicated_log.append(iss["ref"], c_br, brief_rec)
        forge.register_session(f"{iss['ref']}:brief:3.1#1")

        receipt_md = self.root / "receipt.md"
        receipt_md.write_text(
            "---\n"
            "status: 完成\n"
            "checks:\n"
            "  - id: C1\n"
            "    ok: true\n"
            "    evidence: ok\n"
            "reviews:\n"
            "  - round: 1\n"
            "    pass: true\n"
            "    blocking: 0\n"
            "    summary: lgtm\n"
            "---\n"
            "交付完成\n",
            encoding="utf-8",
        )
        args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.config_path), "receipt", "--brief", f"{iss['ref']}:brief:3.1#1", "--file", str(receipt_md)]
        )
        prev_cwd = os.getcwd()
        try:
            os.chdir(brief_dir)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                with mock.patch("sys.stdout", io.StringIO()):
                    rc = cmd_receipt(args, forge, cfg, write_log=dedicated_log)
        finally:
            os.chdir(prev_cwd)

        self.assertEqual(rc, 0)
        entries = dedicated_log.load_issue_entries(iss["ref"])
        keys = {e["key"] for e in entries.values()}
        self.assertIn("review:3.1#1-r1", keys)
        self.assertIn("receipt:3.1#1", keys)

    def test_held_write_log_lock_timeout_leaves_zero_platform_writes(self) -> None:
        forge = FakeForge(self.store_path)
        iss = forge.create_issue("o/r", "LockTimeout", "body", "alice", labels=["loop"])
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        log_path = self.home / "write-log.jsonl"
        lock_path = log_path.parent / f"{log_path.name}.lock"
        acquired_flag = self.root / "wl_lock_held.txt"
        child_code = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(SRC_DIR)!r})
from xxn_lite_loop.write_log import file_lock
with file_lock(Path({str(lock_path)!r})):
    Path({str(acquired_flag)!r}).write_text("held", encoding="utf-8")
    time.sleep(0.45)
"""
        proc = subprocess.Popen([sys.executable, "-c", child_code])
        try:
            deadline = time.monotonic() + 10.0
            while not acquired_flag.exists():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)

            before_comments = len(forge.get_issue(iss["ref"])["comments"])
            short_store = JsonlWriteLogStore(log_path, lock_timeout_seconds=0.05)
            from xxn_lite_loop.write_ops import record_entry
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
                with self.assertRaises(TimeoutError):
                    record_entry(
                        forge,
                        cfg,
                        iss["ref"],
                        "run",
                        {"key": "run:1", "state": "on"},
                        "开工",
                        cwd=str(self.partner_dir),
                        write_log=short_store,
                    )
            forge.reload()
            self.assertEqual(
                len(forge.get_issue(iss["ref"])["comments"]),
                before_comments,
                "platform must have zero writes when write-log lock acquisition times out",
            )
        finally:
            proc.wait(timeout=10.0)
            self.assertEqual(proc.returncode, 0)

        # Once the lock is released, retrying with the same key succeeds and writes both platform + local log
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            res = record_entry(
                forge,
                cfg,
                iss["ref"],
                "run",
                {"key": "run:1", "state": "on"},
                "开工",
                cwd=str(self.partner_dir),
                write_log=JsonlWriteLogStore(log_path),
            )
        self.assertEqual(res["status"], "新记")
        self.assertEqual(reconcile_issue_write_log(forge.get_issue(iss["ref"]), "alice", write_log=JsonlWriteLogStore(log_path)), [])

    def test_write_session_eliminates_read_amplification_and_preserves_b6_recovery(self) -> None:
        """Checkup 2 §2.4 regression: record_entry <= 2 scans (was 6), 3-comment cmd_receipt <= 2 scans (was 12)."""
        forge = FakeForge(self.store_path)
        iss = forge.create_issue("o/r", "ReadAmpCheck", "body", "alice", labels=["loop"])
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        log_path = self.home / "write-log.jsonl"
        wl_store = JsonlWriteLogStore(log_path)

        from xxn_lite_loop.engine import default_workdir
        from xxn_lite_loop.receipt import cmd_receipt
        from xxn_lite_loop.write_ops import record_entry

        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            brief_dir = Path(default_workdir(iss, "3.1", 1))
        brief_dir.mkdir(parents=True, exist_ok=True)

        # Seed realistic issue state + 250 historical write-log lines on unrelated issues
        with log_path.open("wb") as fh:
            for idx in range(1, 251):
                line = json.dumps(
                    {
                        "issue": f"o/other#{idx}",
                        "comment_id": idx,
                        "key": f"patrol:hist-{idx}",
                        "kind": "patrol",
                        "digest": "0" * 64,
                        "at": "2026-01-01T00:00:00Z",
                    },
                    ensure_ascii=False,
                )
                fh.write((line + "\n").encode("utf-8"))

        intake_rec = {
            "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
            "owner": "alice", "source": "用户", "repos": ["o/r"], "brought": {"需求说明": "正文"},
            "at": "2026-01-01T00:00:00Z",
        }
        c_in = forge.add_comment(iss["ref"], "alice", render_record_comment("ReadAmpCheck", intake_rec, "登记"))
        wl_store.append(iss["ref"], c_in, intake_rec)

        plan_rec = {
            "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
            "version": 1, "tier": "直行",
            "stages": [{"id": "3.1", "name": "交付1", "kind": "交付"}],
            "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"}, "review_limit": 3, "retro": False,
            "at": "2026-01-01T00:00:10Z",
        }
        c_pl = forge.add_comment(iss["ref"], "alice", render_record_comment("ReadAmpCheck", plan_rec, "路线"))
        wl_store.append(iss["ref"], c_pl, plan_rec)

        # 1) Single record_entry() with B6 trailing half-line corruption present: must recover & scan <= 2 times
        with log_path.open("ab") as fh:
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
        ):
            res = record_entry(
                forge,
                cfg,
                iss["ref"],
                "run",
                {"key": "run:1", "state": "on"},
                "开工",
                cwd=str(self.partner_dir),
                write_log=wl_store,
            )
        self.assertEqual(res["status"], "新记")
        self.assertLessEqual(scan_calls, 2, f"record_entry triggered {scan_calls} full write-log scans (limit <= 2)")
        self.assertEqual(reconcile_issue_write_log(forge.get_issue(iss["ref"]), "alice", write_log=wl_store), [])

        # Seed active brief for 3-comment cmd_receipt() (2 reviews + 1 receipt)
        brief_rec = {
            "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
            "refs": [], "title": "t", "session": "阶段", "workdir": str(brief_dir), "done_when": ["C1"],
            "at": "2026-01-01T00:01:00Z",
        }
        c_br = forge.add_comment(iss["ref"], "alice", render_record_comment("ReadAmpCheck", brief_rec, "简报"))
        wl_store.append(iss["ref"], c_br, brief_rec)
        forge.register_session(f"{iss['ref']}:brief:3.1#1")

        receipt_md = self.root / "receipt_read_amp.md"
        receipt_md.write_text(
            "---\n"
            "status: 完成\n"
            "checks:\n"
            "  - id: C1\n"
            "    ok: true\n"
            "    evidence: ok\n"
            "reviews:\n"
            "  - round: 1\n"
            "    pass: false\n"
            "    blocking: 1\n"
            "    summary: 首轮返修\n"
            "  - round: 2\n"
            "    pass: true\n"
            "    blocking: 0\n"
            "    summary: 二轮通过\n"
            "---\n"
            "三评论回执交付\n",
            encoding="utf-8",
        )
        args = loop_mod.build_parser().parse_args(
            [
                "--store", str(self.store_path),
                "--config", str(self.config_path),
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
                rc = cmd_receipt(args, forge, cfg, write_log=wl_store)
        finally:
            os.chdir(prev_cwd)
        self.assertEqual(rc, 0)
        self.assertLessEqual(scan_calls, 2, f"3-comment cmd_receipt triggered {scan_calls} full write-log scans (limit <= 2)")
        logged_after = wl_store.load_issue_entries(iss["ref"])
        logged_keys = {e["key"] for e in logged_after.values()}
        self.assertTrue(
            {"review:3.1#1-r1", "review:3.1#1-r2", "receipt:3.1#1"}.issubset(logged_keys),
            f"All 3 receipt bundle comments must be logged, got {logged_keys}",
        )
        # Verify returned snapshots are deep-copied (mutating nested dicts never leaks into cache)
        first_snap = wl_store.load_all_entries()
        first_snap[0]["_nested_probe"] = {"mut": 1}
        second_snap = wl_store.load_all_entries()
        self.assertNotIn("_nested_probe", second_snap[0])
        self.assertEqual(reconcile_issue_write_log(forge.get_issue(iss["ref"]), "alice", write_log=wl_store), [])

    def test_r1_receipt_does_not_hold_global_write_log_lock_during_remote_calls(self) -> None:
        """PR 2 R1 Blocker #1: cmd_receipt remote HTTP calls must NOT hold the global write-log.jsonl.lock."""
        import threading
        from xxn_lite_loop.engine import default_workdir
        from xxn_lite_loop.receipt import cmd_receipt
        from xxn_lite_loop.write_ops import record_entry

        forge = FakeForge(self.store_path)
        iss1 = forge.create_issue("o/r", "SlowReceipt", "body1", "alice", labels=["loop"])
        iss2 = forge.create_issue("o/r", "FastRecord", "body2", "alice", labels=["loop"])
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        log_path = self.home / "write-log.jsonl"
        wl_store = JsonlWriteLogStore(log_path)

        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            brief_dir = Path(default_workdir(iss1, "3.1", 1))
        brief_dir.mkdir(parents=True, exist_ok=True)

        for iss in (iss1, iss2):
            intake_rec = {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "owner": "alice", "source": "用户", "repos": ["o/r"], "brought": {"需求说明": "正文"},
                "at": "2026-01-01T00:00:00Z",
            }
            c_in = forge.add_comment(iss["ref"], "alice", render_record_comment(iss["title"], intake_rec, "登记"))
            wl_store.append(iss["ref"], c_in, intake_rec)
            plan_rec = {
                "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                "version": 1, "tier": "直行",
                "stages": [{"id": "3.1", "name": "交付1", "kind": "交付"}],
                "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"}, "review_limit": 3, "retro": False,
                "at": "2026-01-01T00:00:10Z",
            }
            c_pl = forge.add_comment(iss["ref"], "alice", render_record_comment(iss["title"], plan_rec, "路线"))
            wl_store.append(iss["ref"], c_pl, plan_rec)

        run_rec = {
            "v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [],
            "state": "on", "at": "2026-01-01T00:00:20Z",
        }
        c_ru = forge.add_comment(iss1["ref"], "alice", render_record_comment(iss1["title"], run_rec, "开工"))
        wl_store.append(iss1["ref"], c_ru, run_rec)
        brief_rec = {
            "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
            "refs": [], "title": "t", "session": "阶段", "workdir": str(brief_dir), "done_when": ["C1"],
            "at": "2026-01-01T00:01:00Z",
        }
        c_br = forge.add_comment(iss1["ref"], "alice", render_record_comment(iss1["title"], brief_rec, "简报"))
        wl_store.append(iss1["ref"], c_br, brief_rec)
        forge.register_session(f"{iss1['ref']}:brief:3.1#1")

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
                    receipt_rc.append(cmd_receipt(args, forge, cfg, write_log=wl_store))
            except BaseException as exc:  # pragma: no cover - diagnostic
                receipt_err.append(exc)
            finally:
                os.chdir(prev_cwd)

        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            with mock.patch.object(forge, "add_comment", side_effect=_slow_add_comment):
                t = threading.Thread(target=_run_receipt, daemon=True)
                t.start()
                self.assertTrue(in_remote_call.wait(timeout=5.0), "cmd_receipt never reached add_comment")
                try:
                    # While iss1 is blocked inside remote HTTP add_comment, iss2 MUST acquire write-log lock immediately
                    fast_store = JsonlWriteLogStore(log_path, lock_timeout_seconds=0.3)
                    forge2 = FakeForge(self.store_path)
                    res2 = record_entry(
                        forge2, cfg, iss2["ref"], "run", {"key": "run:1", "state": "on"}, "并发开工",
                        cwd=str(self.partner_dir), write_log=fast_store,
                    )
                    self.assertEqual(res2["status"], "新记")
                finally:
                    release_remote_call.set()
                    t.join(timeout=5.0)
        self.assertEqual(receipt_err, [])
        self.assertEqual(receipt_rc, [0])

    def test_r1_stage_c_read_failure_nonfatal_and_concurrent_void_preserved(self) -> None:
        """PR 2 R1 Blockers #2 & #3: Stage C read failure degrades to warning; concurrent void is not clobbered."""
        from xxn_lite_loop.write_ops import create_demand_issue_with_intake, record_entry

        forge = FakeForge(self.store_path)
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        log_path = self.home / "write-log.jsonl"
        wl_store = JsonlWriteLogStore(log_path)

        # (1) Inject PermissionError on load_all_entries AFTER append_entry during create_demand_issue_with_intake
        orig_load = wl_store.load_all_entries
        orig_append = wl_store.append_entry
        appended = False

        def _append_then_fail_load(entry):
            nonlocal appended
            res = orig_append(entry)
            appended = True
            return res

        def _fail_after_append():
            if appended:
                raise PermissionError("simulated Stage C read failure")
            return orig_load()

        with (
            mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}),
            mock.patch.object(wl_store, "append_entry", side_effect=_append_then_fail_load),
            mock.patch.object(wl_store, "load_all_entries", side_effect=_fail_after_append),
            mock.patch("sys.stderr", io.StringIO()),
        ):
            out = create_demand_issue_with_intake(
                forge, cfg, repo="o/r", title="StageCReadFail", raw_markdown="需求正文",
                cwd=str(self.partner_dir), write_log=wl_store,
            )
        self.assertIn("issue", out)
        self.assertIn("sync_warning", out)

        # (2) Same nonfatal guarantee for record_entry
        appended = False
        with (
            mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}),
            mock.patch.object(wl_store, "append_entry", side_effect=_append_then_fail_load),
            mock.patch.object(wl_store, "load_all_entries", side_effect=_fail_after_append),
            mock.patch("sys.stderr", io.StringIO()),
        ):
            rec_out = record_entry(
                forge, cfg, out["issue"], "run", {"key": "run:1", "state": "on"}, "开工",
                cwd=str(self.partner_dir), write_log=wl_store,
            )
        self.assertEqual(rec_out["status"], "新记")
        self.assertIn("sync_warning", rec_out)

        # (3) Concurrent plan + void between Stage B lock release and Stage C sync must NOT write voided plan to ledger
        injected_concurrent = False
        orig_get_issue = forge.get_issue

        def _inject_plan_and_void_before_stage_c(ref: str):
            nonlocal injected_concurrent
            iss_now = orig_get_issue(ref)
            if not injected_concurrent and iss_now.get("title") == "ConcurrentVoid":
                # Only trigger on Stage C's get_issue (after intake comment already landed)
                if len(iss_now.get("comments", [])) == 1:
                    injected_concurrent = True
                    plan_rec = {
                        "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                        "version": 1, "tier": "直行",
                        "stages": [{"id": "1", "name": "需求分析", "kind": "需求"}],
                        "gates": {}, "confirm": {}, "review_limit": 3, "retro": False,
                        "at": "2026-01-01T00:01:00Z",
                    }
                    c_plan = forge.add_comment(ref, "alice", render_record_comment("ConcurrentVoid", plan_rec, "计划"))
                    other_store = JsonlWriteLogStore(log_path)
                    other_store.append(ref, c_plan, plan_rec)
                    void_rec = {
                        "v": 1, "kind": "void", "key": f"void:{c_plan['id']}", "by": "搭档", "stage": "", "refs": [],
                        "comment": c_plan["id"], "reason": "撤回计划", "at": "2026-01-01T00:01:05Z",
                    }
                    c_void = forge.add_comment(ref, "alice", render_record_comment("ConcurrentVoid", void_rec, "作废"))
                    other_store.append(ref, c_void, void_rec)
                    return orig_get_issue(ref)
            return iss_now

        with (
            mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}),
            mock.patch.object(forge, "get_issue", side_effect=_inject_plan_and_void_before_stage_c),
        ):
            out2 = create_demand_issue_with_intake(
                forge, cfg, repo="o/r", title="ConcurrentVoid", raw_markdown="正文",
                cwd=str(self.partner_dir), write_log=JsonlWriteLogStore(log_path),
            )
        self.assertTrue(injected_concurrent)
        final_iss = forge.get_issue(out2["issue"])
        ledger_comments = [c for c in final_iss["comments"] if '"kind":"ledger"' in c.get("body", "")]
        self.assertTrue(ledger_comments, "Expected ledger comment after Stage C sync")
        self.assertIn("计划：无", ledger_comments[-1]["body"])
        self.assertNotIn("计划：v1", ledger_comments[-1]["body"])

    def test_r1_follow_win_home_fallback_and_help_skills_skipped_doctor(self) -> None:
        """PR 2 R1 Blockers #3 (follow tempfile) & #4 (help --skills truthful skipped doctor)."""
        from xxn_lite_loop.follow import _poll_cache_path
        from xxn_lite_loop.loop_help import format_help_text, run_help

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
