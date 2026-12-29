"""Byte-exact test files and reversible native filesystem attributes."""

import os
import stat
from contextlib import contextmanager
from pathlib import Path

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _set_attributes = ctypes.WinDLL("kernel32", use_last_error=True).SetFileAttributesW
    _set_attributes.argtypes = (wintypes.LPCWSTR, wintypes.DWORD)
    _set_attributes.restype = wintypes.BOOL

    def _set_windows_attributes(path: Path, attributes: int) -> None:
        if not _set_attributes(str(path), attributes):
            raise ctypes.WinError(ctypes.get_last_error())


def write_bytes_exact(path: Path, data: bytes) -> None:
    path.write_bytes(data)


def read_bytes_exact(path: Path) -> bytes:
    return path.read_bytes()


def snapshot_bytes(path: Path) -> bytes:
    return read_bytes_exact(path)


def assert_bytes_unchanged(path: Path, before: bytes) -> None:
    after = read_bytes_exact(path)
    if after != before:
        offset = next((i for i, (a, b) in enumerate(zip(before, after)) if a != b), min(len(before), len(after)))
        raise AssertionError(f"{path}: offset={offset}, length={len(before)} -> {len(after)}, "
                             f"{before[offset:offset+8]!r} -> {after[offset:offset+8]!r}")


def create_hidden_entry(path: Path, *, directory: bool = False, data: bytes = b"") -> Path:
    if os.name != "nt" and not path.name.startswith("."):
        path = path.with_name("." + path.name)
    if directory:
        path.mkdir(parents=True)
    else:
        with path.open("xb") as file:
            file.write(data)
    if os.name == "nt":
        _set_windows_attributes(path, stat.FILE_ATTRIBUTE_HIDDEN)
    return path


def is_hidden_entry(path: Path) -> bool:
    if os.name == "nt":
        return bool(path.stat().st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN)
    return path.exists() and path.name.startswith(".")


def chmod_lock_enforced() -> bool:
    """Can POSIX mode bits deny directory access to this process?"""
    return os.name == "posix" and os.geteuid() != 0


@contextmanager
def read_only_path(path: Path, mode: int = 0o444):
    original = stat.S_IMODE(path.stat().st_mode)
    try:
        path.chmod(mode)
        yield path
    finally:
        if os.name == "nt":
            _set_windows_attributes(path, stat.FILE_ATTRIBUTE_NORMAL)
        else:
            path.chmod(original)
