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

from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop import write_log as wl  # noqa: E402
from xxn_lite_loop.schema import render_record_comment  # noqa: E402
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
        self.assertIs(loop_mod.reconcile_issue_write_log, reconcile_issue_write_log)
        self.assertIs(loop_mod.JsonlWriteLogStore, JsonlWriteLogStore)
        self.assertIs(loop_mod.WriteLogStore, WriteLogStore)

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
            self.assertEqual(p1, p2)
            self.assertEqual(p1.parent, self.home.resolve() / "locks")
            self.assertTrue(p1.name.endswith(".lock"))

            with issue_lock("Org/Repo#42") as outer:
                with issue_lock("org/repo#42") as inner:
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

    def test_windows_msvcrt_lock_retry_and_unlock_contract(self) -> None:
        calls: list[tuple[int, int, int]] = []
        state = {"attempts": 0}

        def _fake_locking(fd: int, mode: int, nbytes: int) -> None:
            calls.append((fd, mode, nbytes))
            if mode == 1:
                state["attempts"] += 1
                if state["attempts"] == 1:
                    raise OSError(errno.EDEADLK, "resource deadlock")

        fake_msvcrt = types.SimpleNamespace(LK_LOCK=1, LK_UNLCK=0, locking=_fake_locking)
        fd = os.open(str(self.home / "win.lock"), os.O_RDWR | os.O_CREAT, 0o666)
        try:
            with mock.patch.object(wl.os, "name", "nt"), mock.patch.object(wl, "msvcrt", fake_msvcrt, create=True):
                wl._lock_fd(fd, timeout_seconds=2.0)
                wl._unlock_fd(fd)
        finally:
            os.close(fd)

        self.assertEqual(state["attempts"], 2)
        self.assertEqual([mode for _, mode, _ in calls], [1, 1, 0])


if __name__ == "__main__":
    unittest.main()
