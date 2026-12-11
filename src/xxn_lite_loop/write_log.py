"""Local write-log persistence, bidirectional reconciliation, and per-issue file locking."""

from __future__ import annotations

import copy
import errno
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
from collections.abc import Collection
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ContextManager, Iterable, Iterator, Mapping, Protocol, Sequence, runtime_checkable

from .file_locks import _lock_fd, _unlock_fd, file_lock, resolve_compat_fallback_dir
from .forge import now_iso
from .paths import active_loop_home, is_windows_style_path
from .write_log_reconcile import (
    WriteLogAnalysis,
    WriteLogInflightInfo,
    _analyze_issue_write_log_entries,
    _brief_key_matches_record,
    _find_duplicate_delivery_primary,
    _index_issue_logged_entries,
    _is_valid_duplicate_primary,
    canonical_issue_lock_key,
    canonicalize_issue_ref,
    comment_semantic_hash,
    content_digest,
    derive_write_log_inflight,
    exact_brief_key_matches,
    find_verified_duplicate_cids,
    has_non_takeover_void_issue_log,
    index_issue_entries,
    is_issue_takeover_pending,
    is_takeover_void_entry,
    issue_has_owner_non_ledger_records,
    iter_issue_entries,
    resolve_trusted_voided_ids,
)


class WriteLogCorruptedError(RuntimeError):
    """Raised when a non-trailing (interior) line in write-log.jsonl is corrupted."""


def resolve_loop_storage_dir(*, fallback_dir: Path | None = None) -> Path:
    """Resolve the active Loop home directory on the current host.

    When simulating a Windows `XXN_LOOP_HOME` on a POSIX host, uses explicit `fallback_dir`
    if provided, or falls back to a deterministic temp directory keyed by the Windows home path.
    """
    home = active_loop_home()
    if os.name != "nt" and is_windows_style_path(home):
        if fallback_dir is not None:
            return Path(fallback_dir)
        tag = hashlib.sha256(home.lower().encode("utf-8")).hexdigest()[:12]
        return Path(tempfile.gettempdir()) / f"xxn-loop-win-sim-{tag}"
    return Path(home)


def write_log_path(*, fallback_dir: Path | None = None) -> Path:
    """Return path to `write-log.jsonl` without coupling to any Forge implementation."""
    return resolve_loop_storage_dir(fallback_dir=fallback_dir) / "write-log.jsonl"


def find_residual_receipt_intents(
    *,
    fallback_dir: Path | None = None,
    issue_ref: str | None = None,
    write_log: WriteLogStore | None = None,
) -> list[Path]:
    """Detect legacy `<loop_home>/receipt-intents/*.json` files left from pre-D4-A versions."""
    wl_path = getattr(write_log, "path", None)
    storage_dir = wl_path.parent if isinstance(wl_path, Path) else resolve_loop_storage_dir(fallback_dir=fallback_dir)
    intents_dir = storage_dir / "receipt-intents"
    if not intents_dir.exists():
        return []
    if not intents_dir.is_dir():
        return [intents_dir]
    candidates = sorted(intents_dir.glob("*.json"))
    if issue_ref is None:
        return candidates
    target = canonicalize_issue_ref(issue_ref)
    matched: list[Path] = []
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            matched.append(path)
            continue
        if not isinstance(data, dict) or not isinstance(data.get("issue"), str) or not data["issue"].strip():
            matched.append(path)
            continue
        if canonicalize_issue_ref(data["issue"]) == target:
            matched.append(path)
    return matched


def issue_lock_path(issue_ref: str, *, fallback_dir: Path | None = None) -> Path:
    """Return `<loop_home>/locks/<sha256(canonical_issue_ref)[:16]>.lock`."""
    digest = hashlib.sha256(canonical_issue_lock_key(issue_ref).encode("utf-8")).hexdigest()[:16]
    return resolve_loop_storage_dir(fallback_dir=fallback_dir) / "locks" / f"{digest}.lock"


@contextmanager
def issue_lock(issue_ref: str, *, fallback_dir: Path | None = None, timeout_seconds: float = 60.0) -> Iterator[Path]:
    """Acquire the per-issue cross-platform advisory file lock."""
    path = issue_lock_path(issue_ref, fallback_dir=fallback_dir)
    with file_lock(path, timeout_seconds=timeout_seconds) as locked:
        yield locked


# ---------------------------------------------------------------------------
# WriteLogStore Protocol & JsonlWriteLogStore (B6 half-line durability)
# ---------------------------------------------------------------------------

def _parse_jsonl_line(raw_line: bytes) -> dict[str, Any]:
    text = raw_line.decode("utf-8")
    obj = json.loads(text)
    if not isinstance(obj, dict):
        raise ValueError("write-log entry must be a JSON object")
    return obj


def _inspect_jsonl_bytes(
    raw: bytes,
    *,
    collect_entries: bool = True,
) -> tuple[list[dict[str, Any]], int | None, str | None]:
    """Parse raw JSONL bytes under B6 durability rules.

    Returns `(entries, truncate_offset, trailing_warning)`:
    - Trailing incomplete/corrupted line (missing `\\n` or last non-empty line fails UTF-8/JSON decode)
      is treated as unwritten, returning `truncate_offset` (byte offset right after the last valid line's `\\n`)
      and a human-readable warning string.
    - Any corrupted interior line raises `WriteLogCorruptedError`.
    """
    if not raw:
        return [], None, None

    entries: list[dict[str, Any]] = []
    pos = 0
    raw_len = len(raw)
    line_no = 0
    last_good_end = 0
    truncate_offset: int | None = None
    warning: str | None = None
    pending_bad: tuple[int, int, str] | None = None  # (line_no, truncate_offset, reason)

    while pos < raw_len:
        line_no += 1
        nl = raw.find(b"\n", pos)
        if nl == -1:
            end = raw_len
            content = raw[pos:]
            has_nl = False
        else:
            end = nl + 1
            content = raw[pos:nl]
            has_nl = True
        pos = end

        if not content.strip():
            if pending_bad is None:
                if has_nl:
                    last_good_end = end
                else:
                    truncate_offset = last_good_end
            continue

        if pending_bad is not None:
            bad_lno, _, bad_reason = pending_bad
            raise WriteLogCorruptedError(
                f"write-log.jsonl 中间第 {bad_lno} 行已损坏，无法解析：{bad_reason}"
            )

        try:
            obj = _parse_jsonl_line(content)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            pending_bad = (line_no, last_good_end, str(exc))
            continue

        if not has_nl:
            truncate_offset = last_good_end
            warning = f"write-log.jsonl 末尾第 {line_no} 行缺少换行符，已视为未写入并将在下次追加前截断"
            break

        if collect_entries:
            entries.append(obj)
        last_good_end = end

    if pending_bad is not None:
        bad_lno, bad_offset, bad_reason = pending_bad
        truncate_offset = bad_offset
        warning = f"write-log.jsonl 末尾第 {bad_lno} 行不完整，已视为未写入并将在下次追加前截断：{bad_reason}"

    return entries, truncate_offset, warning


def _split_jsonl_raw_lines(raw: bytes) -> tuple[list[tuple[bytes, dict[str, Any] | None]], str | None]:
    """Split raw JSONL bytes into complete raw lines preserving exact bytes for other issues under B6 rules."""
    if not raw:
        return [], None

    lines: list[tuple[bytes, dict[str, Any] | None]] = []
    pos = 0
    raw_len = len(raw)
    line_no = 0
    warning: str | None = None
    pending_bad: tuple[int, str] | None = None

    while pos < raw_len:
        line_no += 1
        nl = raw.find(b"\n", pos)
        if nl == -1:
            end = raw_len
            raw_line = raw[pos:]
            content = raw_line
            has_nl = False
        else:
            end = nl + 1
            raw_line = raw[pos:end]
            content = raw[pos:nl]
            has_nl = True
        pos = end

        if not content.strip():
            if pending_bad is None and has_nl:
                lines.append((raw_line, None))
            continue

        if pending_bad is not None:
            bad_lno, bad_reason = pending_bad
            raise WriteLogCorruptedError(
                f"write-log.jsonl 中间第 {bad_lno} 行已损坏，无法解析：{bad_reason}"
            )

        try:
            obj = _parse_jsonl_line(content)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            pending_bad = (line_no, str(exc))
            continue

        if not has_nl:
            warning = f"write-log.jsonl 末尾第 {line_no} 行缺少换行符，已视为未写入并将在下次替换前截断"
            break

        lines.append((raw_line, obj))

    if pending_bad is not None:
        bad_lno, bad_reason = pending_bad
        warning = f"write-log.jsonl 末尾第 {bad_lno} 行不完整，已视为未写入并将在下次替换前截断：{bad_reason}"

    return lines, warning


_REPLACE_RETRY_DELAYS: tuple[float, ...] = (0.01, 0.02, 0.04, 0.08, 0.1, 0.15, 0.2, 0.25)


def _is_retryable_replace_error(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    winerror = getattr(exc, "winerror", None)
    if winerror in {5, 32, 33}:
        return True
    return exc.errno in {errno.EACCES, errno.EPERM, errno.EBUSY}


def _replace_with_retries(src: Path, dst: Path, *, delays: Sequence[float] = _REPLACE_RETRY_DELAYS) -> None:
    attempt = 0
    while True:
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if not _is_retryable_replace_error(exc) or attempt >= len(delays):
                raise
            time.sleep(delays[attempt])
            attempt += 1


def _best_effort_fsync_dir(dir_path: Path) -> None:
    if os.name == "nt":
        return
    o_dir = getattr(os, "O_DIRECTORY", 0)
    try:
        dfd = os.open(str(dir_path), os.O_RDONLY | o_dir)
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


def resolve_write_log_store(
    write_log: WriteLogStore | None = None,
    *,
    forge: Any | None = None,
    fallback_dir: Path | None = None,
) -> WriteLogStore:
    """Resolve the active WriteLogStore without duplicating fallback_dir discovery across modules."""
    if write_log is not None:
        return write_log
    return JsonlWriteLogStore(fallback_dir=_resolve_compat_fallback_dir(fallback_dir, forge))


def load_write_log_entries(
    *,
    write_log: WriteLogStore | None = None,
    forge: Any | None = None,
    fallback_dir: Path | None = None,
    ignore_corrupt_log: bool = False,
) -> list[dict[str, Any]]:
    """Read write-log entries once at a command boundary.

    Interior corruption raises `WriteLogCorruptedError` unless `ignore_corrupt_log=True`.
    """
    wl_store = resolve_write_log_store(write_log, forge=forge, fallback_dir=fallback_dir)
    try:
        return wl_store.load_all_entries()
    except WriteLogCorruptedError:
        if not ignore_corrupt_log:
            raise
        return []


def _resolve_compat_fallback_dir(fallback_dir: Path | None, forge: Any | None) -> Path | None:
    return resolve_compat_fallback_dir(fallback_dir, forge=forge)


@runtime_checkable
class WriteLogStore(Protocol):
    """Persistence contract for local bidirectional write-log entries."""

    @property
    def path(self) -> Path: ...

    def verify_writable(self) -> None: ...

    def write_session(self, *, timeout_seconds: float | None = None) -> ContextManager[None]: ...

    def append(
        self,
        issue_ref: str,
        comment: dict[str, Any],
        rec: dict[str, Any],
        *,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def append_entry(self, entry: dict[str, Any]) -> dict[str, Any]: ...

    def atomic_adopt_issue_entries(
        self,
        issue_ref: str,
        entries: Sequence[dict[str, Any]],
        *,
        keep_issue_comment_ids: Collection[int] = (),
    ) -> list[dict[str, Any]]: ...

    def load_issue_entries(self, issue_ref: str) -> dict[int, dict[str, Any]]: ...

    def load_all_entries(self) -> list[dict[str, Any]]: ...


_TAIL_FINGERPRINT_BYTES = 256


def _resolve_target_path(target: Path) -> Path:
    try:
        return target.resolve()
    except OSError:
        return target


def _stat_sig(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _read_tail_fd(fd: int, size: int) -> bytes:
    if size <= 0:
        return b""
    start = max(0, size - _TAIL_FINGERPRINT_BYTES)
    os.lseek(fd, start, os.SEEK_SET)
    remaining = size - start
    parts: list[bytes] = []
    while remaining > 0:
        chunk = os.read(fd, remaining)
        if not chunk:
            break
        parts.append(chunk)
        remaining -= len(chunk)
    return b"".join(parts)


@dataclass(frozen=True)
class _WriteLogDelta:
    prev: _WriteLogDelta | None
    entry: dict[str, Any]


@dataclass(frozen=True)
class _WriteLogCache:
    target: Path
    stat_sig: tuple[int, int, int, int, int]
    tail_bytes: bytes
    base_entries: tuple[dict[str, Any], ...]
    delta_tail: _WriteLogDelta | None
    delta_count: int
    valid_prefix_len: int
    raw_len: int
    pending_warning: str | None = None

    def materialize_copies(self) -> list[dict[str, Any]]:
        out = [copy.deepcopy(e) for e in self.base_entries]
        if self.delta_tail is not None:
            appended: list[dict[str, Any]] = []
            node: _WriteLogDelta | None = self.delta_tail
            while node is not None:
                appended.append(node.entry)
                node = node.prev
            appended.reverse()
            out.extend(copy.deepcopy(e) for e in appended)
        return out


class JsonlWriteLogStore:
    """Append-only JSONL write-log with cross-platform locking and B6 trailing half-line recovery."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        fallback_dir: Path | None = None,
        lock_timeout_seconds: float = 60.0,
    ) -> None:
        self._fixed_path = Path(path) if path is not None else None
        self.fallback_dir = Path(fallback_dir) if fallback_dir is not None else None
        self.lock_timeout_seconds = lock_timeout_seconds
        self.last_warnings: list[str] = []
        self._cache_lock = threading.Lock()
        self._cache: _WriteLogCache | None = None

    def _invalidate_cache(
        self,
        target: Path | None = None,
        *,
        retired_out: list[_WriteLogCache] | None = None,
    ) -> None:
        resolved = _resolve_target_path(target) if target is not None else None
        with self._cache_lock:
            prev_cache = self._cache
            if resolved is None or prev_cache is None:
                self._cache = None
            elif prev_cache.target == resolved:
                self._cache = None
            else:
                prev_cache = None
        if retired_out is not None and prev_cache is not None:
            retired_out.append(prev_cache)
        del prev_cache

    def _match_cache_fd(self, target: Path, fd: int) -> _WriteLogCache | None:
        resolved = _resolve_target_path(target)
        try:
            st = os.fstat(fd)
        except OSError:
            return None
        sig = _stat_sig(st)
        with self._cache_lock:
            cache = self._cache
            if cache is None or cache.target != resolved or cache.stat_sig != sig:
                return None
        try:
            tail = _read_tail_fd(fd, st.st_size)
        except OSError:
            return None
        if tail != cache.tail_bytes:
            return None
        return cache

    def _store_cache(
        self,
        target: Path,
        st: os.stat_result,
        tail_bytes: bytes,
        entries: Sequence[dict[str, Any]],
        valid_prefix_len: int,
        raw_len: int,
        pending_warning: str | None,
        *,
        copy_entries: bool = True,
        retired_out: list[_WriteLogCache] | None = None,
    ) -> _WriteLogCache:
        stored = tuple(copy.deepcopy(e) for e in entries) if copy_entries else tuple(entries)
        cache = _WriteLogCache(
            target=_resolve_target_path(target),
            stat_sig=_stat_sig(st),
            tail_bytes=tail_bytes,
            base_entries=stored,
            delta_tail=None,
            delta_count=0,
            valid_prefix_len=valid_prefix_len,
            raw_len=raw_len,
            pending_warning=pending_warning,
        )
        with self._cache_lock:
            prev_cache = self._cache
            self._cache = cache
        if retired_out is not None and prev_cache is not None:
            retired_out.append(prev_cache)
        del prev_cache
        return cache

    @property
    def path(self) -> Path:
        if self._fixed_path is not None:
            return self._fixed_path
        return write_log_path(fallback_dir=self.fallback_dir)

    def _lock_file_path(self, target: Path) -> Path:
        return target.parent / f"{target.name}.lock"

    def verify_writable(self) -> None:
        """Fail fast before any remote platform write if the existing log has corrupted interior lines."""
        target = self.path
        try:
            with target.open("rb") as fh:
                if self._match_cache_fd(target, fh.fileno()) is not None:
                    return
                st_before = os.fstat(fh.fileno())
                fh.seek(0)
                raw = fh.read()
                st_after = os.fstat(fh.fileno())
        except FileNotFoundError:
            self._invalidate_cache(target)
            return
        entries, truncate_offset, warning = _inspect_jsonl_bytes(raw, collect_entries=True)
        if _stat_sig(st_before) == _stat_sig(st_after) and len(raw) == st_after.st_size:
            valid_prefix_len = truncate_offset if truncate_offset is not None else len(raw)
            self._store_cache(
                target,
                st_after,
                raw[-_TAIL_FINGERPRINT_BYTES:],
                entries,
                valid_prefix_len,
                len(raw),
                warning,
                copy_entries=False,
            )

    @contextmanager
    def write_session(self, *, timeout_seconds: float | None = None) -> Iterator[None]:
        """Acquire the write-log lock and verify writability before executing a Stage B write."""
        target = self.path
        budget = self.lock_timeout_seconds if timeout_seconds is None else timeout_seconds
        with file_lock(self._lock_file_path(target), timeout_seconds=budget):
            self.verify_writable()
            yield

    def append_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Under lock, truncate any trailing incomplete half-line, then single-write + fsync the new entry."""
        entry = copy.deepcopy(entry)
        if isinstance(ref := entry.get("issue"), str):
            entry["issue"] = canonicalize_issue_ref(ref)
        target = self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")

        retired_caches: list[_WriteLogCache] = []
        try:
            with file_lock(self._lock_file_path(target), timeout_seconds=self.lock_timeout_seconds):
                open_flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
                fd = os.open(str(target), open_flags, 0o666)
                try:
                    cached = self._match_cache_fd(target, fd)
                    entries_from_scan: list[dict[str, Any]] | None = None
                    if cached is not None:
                        if cached.pending_warning:
                            self.last_warnings.append(cached.pending_warning)
                            print(f"WARNING: {cached.pending_warning}", file=sys.stderr)
                        if cached.valid_prefix_len < cached.raw_len:
                            os.ftruncate(fd, cached.valid_prefix_len)
                            os.fsync(fd)
                        pre_append_offset = cached.valid_prefix_len
                    else:
                        os.lseek(fd, 0, os.SEEK_SET)
                        chunks: list[bytes] = []
                        while True:
                            chunk = os.read(fd, 65536)
                            if not chunk:
                                break
                            chunks.append(chunk)
                        raw = b"".join(chunks)
                        entries_from_scan, truncate_offset, warning = _inspect_jsonl_bytes(raw, collect_entries=True)
                        if warning:
                            self.last_warnings.append(warning)
                            print(f"WARNING: {warning}", file=sys.stderr)
                        if truncate_offset is not None:
                            os.ftruncate(fd, truncate_offset)
                            os.fsync(fd)
                            pre_append_offset = truncate_offset
                        else:
                            pre_append_offset = len(raw)

                    os.lseek(fd, pre_append_offset, os.SEEK_SET)
                    try:
                        written = os.write(fd, payload)
                    except OSError:
                        self._invalidate_cache(target, retired_out=retired_caches)
                        try:
                            os.ftruncate(fd, pre_append_offset)
                            os.fsync(fd)
                        except OSError:
                            pass
                        raise
                    if written != len(payload):
                        self._invalidate_cache(target, retired_out=retired_caches)
                        try:
                            os.ftruncate(fd, pre_append_offset)
                            os.fsync(fd)
                        except OSError:
                            pass
                        raise OSError(
                            f"incomplete single write to write-log.jsonl: wrote {written} of {len(payload)} bytes"
                        )
                    os.fsync(fd)
                    entry_copy = copy.deepcopy(entry)
                    try:
                        post_st = os.fstat(fd)
                        post_tail = _read_tail_fd(fd, post_st.st_size)
                    except OSError:
                        self._invalidate_cache(target, retired_out=retired_caches)
                    else:
                        if cached is not None:
                            # Strict worst-case O(1) time & O(1) memory: prepend one immutable delta node
                            # without resizing or copying `cached.base_entries` (even under concurrent verify_writable).
                            new_cache = _WriteLogCache(
                                target=_resolve_target_path(target),
                                stat_sig=_stat_sig(post_st),
                                tail_bytes=post_tail,
                                base_entries=cached.base_entries,
                                delta_tail=_WriteLogDelta(prev=cached.delta_tail, entry=entry_copy),
                                delta_count=cached.delta_count + 1,
                                valid_prefix_len=post_st.st_size,
                                raw_len=post_st.st_size,
                                pending_warning=None,
                            )
                            with self._cache_lock:
                                prev_cache = self._cache
                                self._cache = new_cache
                            if prev_cache is not None:
                                retired_caches.append(prev_cache)
                            del prev_cache
                        else:
                            assert entries_from_scan is not None
                            entries_from_scan.append(entry_copy)
                            self._store_cache(
                                target,
                                post_st,
                                post_tail,
                                entries_from_scan,
                                post_st.st_size,
                                post_st.st_size,
                                None,
                                copy_entries=False,
                                retired_out=retired_caches,
                            )
                finally:
                    os.close(fd)
        finally:
            # A raised write error can keep this frame alive through its traceback.
            cached = None
            retired_caches.clear()
        return entry

    def append(
        self,
        issue_ref: str,
        comment: dict[str, Any],
        rec: dict[str, Any],
        *,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "issue": issue_ref,
            "comment_id": int(comment["id"]),
            "key": rec["key"],
            "kind": rec["kind"],
            "digest": content_digest(str(comment.get("body", ""))),
            "at": now_iso(),
        }
        if extra:
            for k, v in extra.items():
                if k not in ("issue", "comment_id", "key", "kind", "digest", "at") and v is not None:
                    entry[k] = v
        return self.append_entry(entry)

    def atomic_adopt_issue_entries(
        self,
        issue_ref: str,
        entries: Sequence[dict[str, Any]],
        *,
        keep_issue_comment_ids: Collection[int] = (),
    ) -> list[dict[str, Any]]:
        """Atomically append adopted entries for `issue_ref` while preserving all other issues' raw bytes."""
        canonical_ref = canonicalize_issue_ref(issue_ref)
        keep_cids = {int(cid) for cid in keep_issue_comment_ids}
        normalized_new: list[dict[str, Any]] = []
        serialized_new: list[bytes] = []
        for raw_entry in entries:
            entry = copy.deepcopy(raw_entry)
            entry["issue"] = canonical_ref
            normalized_new.append(entry)
            serialized_new.append((json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8"))

        target = self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self._lock_file_path(target), timeout_seconds=self.lock_timeout_seconds):
            try:
                existing_raw = target.read_bytes()
            except FileNotFoundError:
                existing_raw = b""
            parsed_lines, warning = _split_jsonl_raw_lines(existing_raw)
            if warning:
                self.last_warnings.append(warning)
                print(f"WARNING: {warning}", file=sys.stderr)

            kept_chunks: list[bytes] = []
            for raw_line, obj in parsed_lines:
                if obj is None:
                    kept_chunks.append(raw_line)
                    continue
                entry_issue = obj.get("issue")
                is_same_issue = (
                    isinstance(entry_issue, str)
                    and canonicalize_issue_ref(entry_issue) == canonical_ref
                )
                if not is_same_issue:
                    kept_chunks.append(raw_line)
                    continue
                cid = obj.get("comment_id")
                if isinstance(cid, int) and not isinstance(cid, bool) and cid in keep_cids:
                    kept_chunks.append(raw_line)

            merged_raw = b"".join([*kept_chunks, *serialized_new])
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{target.name}.adopt-",
                suffix=".tmp",
                dir=str(target.parent),
            )
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(merged_raw)
                    fh.flush()
                    os.fsync(fh.fileno())
                _replace_with_retries(tmp_path, target)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            _best_effort_fsync_dir(target.parent)
            self._invalidate_cache(target)
        return normalized_new

    def load_all_entries(self) -> list[dict[str, Any]]:
        self.last_warnings = []
        target = self.path
        try:
            with target.open("rb") as fh:
                cached = self._match_cache_fd(target, fh.fileno())
                if cached is not None:
                    if cached.pending_warning:
                        self.last_warnings.append(cached.pending_warning)
                        print(f"WARNING: {cached.pending_warning}", file=sys.stderr)
                    return cached.materialize_copies()
                st_before = os.fstat(fh.fileno())
                fh.seek(0)
                raw = fh.read()
                st_after = os.fstat(fh.fileno())
        except FileNotFoundError:
            self._invalidate_cache(target)
            return []
        entries, truncate_offset, warning = _inspect_jsonl_bytes(raw)
        if warning:
            self.last_warnings.append(warning)
            print(f"WARNING: {warning}", file=sys.stderr)
        if _stat_sig(st_before) == _stat_sig(st_after) and len(raw) == st_after.st_size:
            valid_prefix_len = truncate_offset if truncate_offset is not None else len(raw)
            stored_cache = self._store_cache(
                target,
                st_after,
                raw[-_TAIL_FINGERPRINT_BYTES:],
                entries,
                valid_prefix_len,
                len(raw),
                warning,
                copy_entries=False,
            )
            return stored_cache.materialize_copies()
        return entries

    def load_issue_entries(self, issue_ref: str) -> dict[int, dict[str, Any]]:
        return index_issue_entries(issue_ref, self.load_all_entries())


def analyze_issue_write_log(
    issue: dict[str, Any],
    owner: str,
    *,
    write_log: WriteLogStore | None = None,
    fallback_dir: Path | None = None,
    forge: Any | None = None,
    logged_entries: Mapping[int, dict[str, Any]] | Iterable[dict[str, Any]] | None = None,
) -> WriteLogAnalysis:
    """Pure read-only bidirectional write-log analysis (NEVER writes to disk)."""
    issue_ref = canonicalize_issue_ref(issue.get("ref") or f"{issue['repo']}#{issue['number']}")
    if logged_entries is not None:
        logged, _ = _index_issue_logged_entries(issue_ref, logged_entries)
    else:
        resolved_fallback = _resolve_compat_fallback_dir(fallback_dir, forge)
        store: WriteLogStore = write_log if write_log is not None else JsonlWriteLogStore(fallback_dir=resolved_fallback)
        logged = store.load_issue_entries(issue_ref)
    return _analyze_issue_write_log_entries(issue, owner, logged)


def reconcile_issue_write_log(
    issue: dict[str, Any],
    owner: str,
    *,
    write_log: WriteLogStore | None = None,
    fallback_dir: Path | None = None,
    forge: Any | None = None,
    record_duplicates: bool = True,
) -> list[dict[str, Any]]:
    analysis = analyze_issue_write_log(issue, owner, write_log=write_log, fallback_dir=fallback_dir, forge=forge)
    if record_duplicates and analysis.pending_duplicates and not analysis.mismatches:
        resolved_fallback = _resolve_compat_fallback_dir(fallback_dir, forge)
        store: WriteLogStore = write_log if write_log is not None else JsonlWriteLogStore(fallback_dir=resolved_fallback)
        for dup_entry in analysis.pending_duplicates:
            store.append_entry(dup_entry)
    return analysis.mismatches
