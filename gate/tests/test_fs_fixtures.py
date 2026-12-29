"""TE-16/17: exercise native filesystem semantics in disposable directories."""

import codecs
import os
import stat
import tempfile
import unittest
from pathlib import Path

from gate.tests.fs_fixtures import (
    assert_bytes_unchanged, chmod_lock_enforced, create_hidden_entry, is_hidden_entry,
    read_bytes_exact, read_only_path, snapshot_bytes, write_bytes_exact,
)


class FileFixtures(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "sample"

    def test_round_trip_and_first_changed_byte(self):
        crlf = b"a\r\nb\r\n"
        lf = b"a\nb\n"
        for raw in (lf, crlf, codecs.BOM_UTF8 + crlf):
            write_bytes_exact(self.path, raw)
            self.assertEqual(self.path.read_bytes(), raw)
            self.assertEqual(read_bytes_exact(self.path), raw)
            assert_bytes_unchanged(self.path, raw)
        write_bytes_exact(self.path, crlf)
        before = snapshot_bytes(self.path)
        for changed, offset in ((lf, 1), (b"a\r\r\nb\r\n", 2), (codecs.BOM_UTF8 + crlf, 0), (crlf[:-1], 5)):
            self.path.write_bytes(changed)
            with self.assertRaisesRegex(AssertionError, f"sample.*offset={offset}"):
                assert_bytes_unchanged(self.path, before)

    def test_hidden_files_and_directories(self):
        self.path.touch()
        self.assertFalse(is_hidden_entry(self.path))
        for directory in (False, True):
            path = create_hidden_entry(self.root / ("dir" if directory else "file"), directory=directory)
            self.assertEqual(path.is_dir(), directory)
            self.assertTrue(is_hidden_entry(path))
            if os.name == "nt":
                self.assertTrue(path.stat().st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN)
            else:
                self.assertTrue(path.name.startswith("."))

    def test_denied_write_and_restore_on_exception(self):
        self.path.write_bytes(b"keep\r\n")
        self.path.chmod(0o640)
        mode = self.path.stat().st_mode
        before = snapshot_bytes(self.path)
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with read_only_path(self.path):
                self.assertFalse(self.path.stat().st_mode & stat.S_IWUSR)
                if os.name == "nt" or chmod_lock_enforced():
                    with self.assertRaises(PermissionError):
                        self.path.write_bytes(b"drop")
                raise RuntimeError("abort")
        assert_bytes_unchanged(self.path, before)
        self.assertEqual(self.path.stat().st_mode, mode)
        if os.name == "nt":
            self.assertEqual(self.path.stat().st_file_attributes, stat.FILE_ATTRIBUTE_NORMAL)
        self.path.write_bytes(b"restored")
