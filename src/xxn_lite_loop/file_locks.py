"""Cross-platform exclusive file locking and atomic file write primitives."""

from __future__ import annotations

import errno
import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

if os.name == "nt":  # pragma: no cover - Windows-only import
    import msvcrt  # type: ignore[import-not-found]
else:
    import fcntl

_LOCK_TABLE_GUARD = threading.Lock()
_PATH_LOCKS: dict[Path, threading.RLock] = {}
_LOCK_DEPTH: dict[Path, int] = {}


def _get_path_rlock(resolved: Path) -> threading.RLock:
    with _LOCK_TABLE_GUARD:
        rlock = _PATH_LOCKS.get(resolved)
        if rlock is None:
            rlock = threading.RLock()
            _PATH_LOCKS[resolved] = rlock
        return rlock


def _lock_fd(fd: int, *, deadline: float, allow_zero_try: bool = False) -> None:
    tried = False
    if os.name != "nt":
        while True:
            now = time.monotonic()
            if tried:
                if now >= deadline:
                    raise TimeoutError("timed out acquiring POSIX file lock")
            elif now > deadline and not allow_zero_try:
                raise TimeoutError("timed out acquiring POSIX file lock")
            tried = True
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN)):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("timed out acquiring POSIX file lock") from exc
                time.sleep(min(0.01, remaining))
    while True:
        now = time.monotonic()
        if tried:
            if now >= deadline:
                raise TimeoutError("timed out acquiring Windows file lock")
        elif now > deadline and not allow_zero_try:
            raise TimeoutError("timed out acquiring Windows file lock")
        tried = True
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
            return
        except OSError as exc:
            if exc.errno not in (errno.EDEADLK, errno.EACCES, errno.EAGAIN):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out acquiring Windows file lock") from exc
            time.sleep(min(0.01, remaining))


def _unlock_fd(fd: int) -> None:
    if os.name != "nt":
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    os.lseek(fd, 0, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]


@contextmanager
def file_lock(lock_path: Path, *, timeout_seconds: float = 60.0) -> Iterator[Path]:
    """Acquire an exclusive, per-thread reentrant cross-platform advisory file lock."""
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    resolved = lock_path.resolve()
    rlock = _get_path_rlock(resolved)
    budget = max(0.0, float(timeout_seconds))
    start_t = time.monotonic()
    deadline = start_t + budget

    if budget == 0.0:
        acquired = rlock.acquire(blocking=False)
    else:
        acquired = rlock.acquire(timeout=budget)
    if not acquired:
        raise TimeoutError(f"timed out acquiring in-process file lock for {resolved}")
    waited_in_process = (time.monotonic() - start_t) > 0.001

    depth = _LOCK_DEPTH.get(resolved, 0)
    if depth > 0:
        _LOCK_DEPTH[resolved] = depth + 1
        try:
            yield resolved
        finally:
            _LOCK_DEPTH[resolved] -= 1
            rlock.release()
        return

    open_flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
    fd: int | None = None
    locked_os = False
    try:
        fd = os.open(str(lock_path), open_flags, 0o666)
        _lock_fd(fd, deadline=deadline, allow_zero_try=(budget == 0.0 and not waited_in_process))
        locked_os = True
        _LOCK_DEPTH[resolved] = 1
        yield resolved
    finally:
        if locked_os:
            _LOCK_DEPTH.pop(resolved, None)
            try:
                assert fd is not None
                _unlock_fd(fd)
            finally:
                if fd is not None:
                    os.close(fd)
        elif fd is not None:
            os.close(fd)
        rlock.release()


def atomic_write_text(
    target: Path,
    content: str,
    *,
    prefix: str | None = None,
    suffix: str = ".tmp",
    newline: str | None = None,
    mode: int | None = None,
) -> Path:
    """Atomically write UTF-8 text via mkstemp + fsync + os.replace with guaranteed temp cleanup."""
    p = Path(target)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp_prefix = prefix if prefix is not None else f".{p.name}."
    fd, tmp_name = tempfile.mkstemp(prefix=tmp_prefix, suffix=suffix, dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None and os.name != "nt":
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, p)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return p


def atomic_write_json(
    target: Path,
    payload: Any,
    *,
    prefix: str | None = None,
    suffix: str = ".tmp",
    indent: int | None = 2,
    sort_keys: bool = True,
    trailing_newline: bool = False,
    newline: str | None = None,
) -> Path:
    """Atomically write UTF-8 JSON via `atomic_write_text`."""
    rendered = json.dumps(payload, ensure_ascii=False, indent=indent, sort_keys=sort_keys)
    if trailing_newline:
        rendered += "\n"
    return atomic_write_text(target, rendered, prefix=prefix, suffix=suffix, newline=newline)


def resolve_compat_fallback_dir(
    fallback_dir: Path | None = None,
    *,
    forge: Any | None = None,
    write_log: Any | None = None,
) -> Path | None:
    """Resolve fallback storage dir consistently across explicit fallback_dir, write_log, and forge."""
    if fallback_dir is not None:
        return Path(fallback_dir)
    if write_log is not None:
        fb = getattr(write_log, "fallback_dir", None)
        if fb is not None:
            return Path(fb)
    if forge is not None:
        getter = getattr(forge, "local_fallback_dir", None)
        if callable(getter):
            resolved = getter()
            if resolved is not None:
                return Path(resolved)
    return None
