"""Local write-log persistence, bidirectional reconciliation, and per-issue file locking."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ContextManager, Iterable, Iterator, Mapping, Protocol, runtime_checkable

from .file_locks import _lock_fd, _unlock_fd, file_lock, resolve_compat_fallback_dir
from .forge import now_iso
from .paths import active_loop_home, is_windows_style_path
from .write_log_reconcile import (
    WriteLogAnalysis,
    _analyze_issue_write_log_entries,
    _brief_key_matches_record,
    _find_duplicate_delivery_primary,
    _index_issue_logged_entries,
    _is_valid_duplicate_primary,
    canonical_issue_lock_key,
    canonicalize_issue_ref,
    comment_semantic_hash,
    content_digest,
    find_verified_duplicate_cids,
    index_issue_entries,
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

    def load_issue_entries(self, issue_ref: str) -> dict[int, dict[str, Any]]: ...

    def load_all_entries(self) -> list[dict[str, Any]]: ...


@dataclass
class _WriteSessionState:
    target: Path
    entries: list[dict[str, Any]]
    valid_prefix_len: int
    raw_len: int
    pending_warning: str | None = None
    depth: int = 1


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
        self._session_local = threading.local()

    def _active_session(self, target: Path) -> _WriteSessionState | None:
        state: _WriteSessionState | None = getattr(self._session_local, "state", None)
        if state is None:
            return None
        try:
            if state.target == target.resolve():
                return state
        except OSError:
            if state.target == target:
                return state
        return None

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
        if self._active_session(target) is not None:
            return
        try:
            raw = target.read_bytes()
        except FileNotFoundError:
            return
        _inspect_jsonl_bytes(raw, collect_entries=False)

    @contextmanager
    def write_session(self, *, timeout_seconds: float | None = None) -> Iterator[None]:
        """Acquire the write-log lock and inspect the log once, caching verified entries for the session."""
        target = self.path
        budget = self.lock_timeout_seconds if timeout_seconds is None else timeout_seconds
        with file_lock(self._lock_file_path(target), timeout_seconds=budget):
            existing = self._active_session(target)
            if existing is not None:
                existing.depth += 1
                try:
                    yield
                finally:
                    existing.depth -= 1
                return

            try:
                raw = target.read_bytes()
            except FileNotFoundError:
                raw = b""
            entries, truncate_offset, warning = _inspect_jsonl_bytes(raw, collect_entries=True)
            valid_prefix_len = truncate_offset if truncate_offset is not None else len(raw)
            try:
                resolved = target.resolve()
            except OSError:
                resolved = target
            state = _WriteSessionState(
                target=resolved,
                entries=entries,
                valid_prefix_len=valid_prefix_len,
                raw_len=len(raw),
                pending_warning=warning,
                depth=1,
            )
            self._session_local.state = state
            try:
                yield
            finally:
                state.depth -= 1
                if state.depth <= 0:
                    self._session_local.state = None

    def append_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Under lock, truncate any trailing incomplete half-line, then single-write + fsync the new entry."""
        entry = dict(entry)
        if isinstance(ref := entry.get("issue"), str):
            entry["issue"] = canonicalize_issue_ref(ref)
        target = self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")

        with file_lock(self._lock_file_path(target), timeout_seconds=self.lock_timeout_seconds):
            session = self._active_session(target)
            open_flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
            fd = os.open(str(target), open_flags, 0o666)
            try:
                use_session_cache = False
                if session is not None:
                    try:
                        disk_size = os.fstat(fd).st_size
                    except OSError:
                        disk_size = -1
                    use_session_cache = disk_size == session.raw_len

                if use_session_cache:
                    assert session is not None
                    if session.pending_warning:
                        self.last_warnings.append(session.pending_warning)
                        print(f"WARNING: {session.pending_warning}", file=sys.stderr)
                        session.pending_warning = None
                    if session.valid_prefix_len < session.raw_len:
                        os.ftruncate(fd, session.valid_prefix_len)
                        os.fsync(fd)
                        session.raw_len = session.valid_prefix_len
                    pre_append_offset = session.valid_prefix_len
                else:
                    os.lseek(fd, 0, os.SEEK_SET)
                    chunks: list[bytes] = []
                    while True:
                        chunk = os.read(fd, 65536)
                        if not chunk:
                            break
                        chunks.append(chunk)
                    raw = b"".join(chunks)
                    parsed_entries, truncate_offset, warning = _inspect_jsonl_bytes(
                        raw, collect_entries=(session is not None)
                    )
                    if warning:
                        self.last_warnings.append(warning)
                        print(f"WARNING: {warning}", file=sys.stderr)
                    if truncate_offset is not None:
                        os.ftruncate(fd, truncate_offset)
                        os.fsync(fd)
                        pre_append_offset = truncate_offset
                    else:
                        pre_append_offset = len(raw)
                    if session is not None:
                        session.entries = parsed_entries
                        session.valid_prefix_len = pre_append_offset
                        session.raw_len = pre_append_offset
                        session.pending_warning = None

                os.lseek(fd, pre_append_offset, os.SEEK_SET)
                try:
                    written = os.write(fd, payload)
                except OSError:
                    try:
                        os.ftruncate(fd, pre_append_offset)
                        os.fsync(fd)
                    except OSError:
                        pass
                    raise
                if written != len(payload):
                    try:
                        os.ftruncate(fd, pre_append_offset)
                        os.fsync(fd)
                    except OSError:
                        pass
                    raise OSError(
                        f"incomplete single write to write-log.jsonl: wrote {written} of {len(payload)} bytes"
                    )
                os.fsync(fd)
                if session is not None:
                    session.valid_prefix_len = pre_append_offset + len(payload)
                    session.raw_len = session.valid_prefix_len
                    session.entries.append(dict(entry))
            finally:
                os.close(fd)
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

    def load_all_entries(self) -> list[dict[str, Any]]:
        self.last_warnings = []
        target = self.path
        session = self._active_session(target)
        if session is not None:
            try:
                disk_size = target.stat().st_size
            except FileNotFoundError:
                disk_size = 0
            except OSError:
                disk_size = -1
            if disk_size == session.raw_len:
                if session.pending_warning:
                    self.last_warnings.append(session.pending_warning)
                    print(f"WARNING: {session.pending_warning}", file=sys.stderr)
                    session.pending_warning = None
                return [dict(e) for e in session.entries]
        try:
            raw = target.read_bytes()
        except FileNotFoundError:
            return []
        entries, truncate_offset, warning = _inspect_jsonl_bytes(raw)
        if warning:
            self.last_warnings.append(warning)
            print(f"WARNING: {warning}", file=sys.stderr)
        if session is not None:
            session.entries = [dict(e) for e in entries]
            session.valid_prefix_len = truncate_offset if truncate_offset is not None else len(raw)
            session.raw_len = len(raw)
            session.pending_warning = None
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
