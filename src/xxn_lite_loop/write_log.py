"""Local write-log persistence, bidirectional reconciliation, and per-issue file locking."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ContextManager, Iterable, Iterator, Mapping, Protocol, runtime_checkable

from .schema import LOOP_BLOCK_RE, active_loop_home, evaluate_void_chain, is_windows_style_path, parse_comment_record
from .store import format_issue_ref, now_iso, parse_issue_ref

if os.name == "nt":  # pragma: no cover - Windows-only import
    import msvcrt  # type: ignore[import-not-found]
else:
    import fcntl


class WriteLogCorruptedError(RuntimeError):
    """Raised when a non-trailing (interior) line in write-log.jsonl is corrupted."""


def content_digest(body: str) -> str:
    """Return SHA-256 hex digest of a comment body."""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def comment_semantic_hash(comment: dict[str, Any]) -> str | None:
    """Compute a 64-char SHA-256 hash over structured fields (excluding `at`) and human-readable body."""
    rec = parse_comment_record(comment)
    if not isinstance(rec, dict):
        return None
    canonical_rec = {k: v for k, v in rec.items() if k != "at"}
    body = str(comment.get("body", ""))
    human_body = LOOP_BLOCK_RE.sub("", body).strip()
    payload = json.dumps(
        {"record": canonical_rec, "body": human_body},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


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


def canonicalize_issue_ref(ref: str) -> str:
    """Normalize an issue number with the same parser used by the forge."""
    try:
        return format_issue_ref(*parse_issue_ref(ref))
    except ValueError:
        return ref


def canonical_issue_lock_key(issue_ref: str) -> str:
    """Normalize an issue or merge request reference into a stable lock key."""
    compact = re.sub(r"\s+", "", issue_ref.strip()).lower()
    if "#" in compact:
        return canonicalize_issue_ref(compact)
    repo, _, number = compact.rpartition("!")
    if repo and number.isdecimal():
        return f"{repo}!{int(number)}"
    return compact


def iter_issue_entries(
    issue_ref: str, entries: Iterable[dict[str, Any]]
) -> Iterator[dict[str, Any]]:
    """Match historical issue aliases without altering the original log entries."""
    canonical_ref = canonicalize_issue_ref(issue_ref)
    for entry in entries:
        ref = entry.get("issue") if isinstance(entry, dict) else None
        if isinstance(ref, str) and canonicalize_issue_ref(ref) == canonical_ref:
            yield entry


def index_issue_entries(
    issue_ref: str, entries: Iterable[dict[str, Any]]
) -> dict[int, dict[str, Any]]:
    """Index an issue's latest log entry for each comment ID."""
    indexed: dict[int, dict[str, Any]] = {}
    for entry in iter_issue_entries(issue_ref, entries):
        cid = entry.get("comment_id")
        if isinstance(cid, int) and not isinstance(cid, bool):
            indexed[cid] = entry
    return indexed


def issue_lock_path(issue_ref: str, *, fallback_dir: Path | None = None) -> Path:
    """Return `<loop_home>/locks/<sha256(canonical_issue_ref)[:16]>.lock`."""
    digest = hashlib.sha256(canonical_issue_lock_key(issue_ref).encode("utf-8")).hexdigest()[:16]
    return resolve_loop_storage_dir(fallback_dir=fallback_dir) / "locks" / f"{digest}.lock"


# ---------------------------------------------------------------------------
# Cross-platform exclusive file locking (POSIX fcntl.flock / Windows msvcrt)
# ---------------------------------------------------------------------------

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
    if fallback_dir is not None:
        return Path(fallback_dir)
    if forge is not None:
        getter = getattr(forge, "local_fallback_dir", None)
        if callable(getter):
            resolved = getter()
            if resolved is not None:
                return Path(resolved)
    return None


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

    @property
    def path(self) -> Path:
        if self._fixed_path is not None:
            return self._fixed_path
        return write_log_path(fallback_dir=self.fallback_dir)

    def _lock_file_path(self, target: Path) -> Path:
        return target.parent / f"{target.name}.lock"

    def verify_writable(self) -> None:
        """Fail fast before any remote platform write if the existing log has corrupted interior lines."""
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return
        _inspect_jsonl_bytes(raw, collect_entries=False)

    @contextmanager
    def write_session(self, *, timeout_seconds: float | None = None) -> Iterator[None]:
        """Acquire the write-log lock and verify integrity before any remote platform mutation."""
        target = self.path
        budget = self.lock_timeout_seconds if timeout_seconds is None else timeout_seconds
        with file_lock(self._lock_file_path(target), timeout_seconds=budget):
            self.verify_writable()
            yield

    def append_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Under lock, truncate any trailing incomplete half-line, then single-write + fsync the new entry."""
        entry = dict(entry)
        if isinstance(ref := entry.get("issue"), str):
            entry["issue"] = canonicalize_issue_ref(ref)
        target = self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")

        with file_lock(self._lock_file_path(target), timeout_seconds=self.lock_timeout_seconds):
            open_flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
            fd = os.open(str(target), open_flags, 0o666)
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                chunks: list[bytes] = []
                while True:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                raw = b"".join(chunks)
                _, truncate_offset, warning = _inspect_jsonl_bytes(raw, collect_entries=False)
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
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return []
        entries, _, warning = _inspect_jsonl_bytes(raw)
        if warning:
            self.last_warnings.append(warning)
            print(f"WARNING: {warning}", file=sys.stderr)
        return entries

    def load_issue_entries(self, issue_ref: str) -> dict[int, dict[str, Any]]:
        return index_issue_entries(issue_ref, self.load_all_entries())


# ---------------------------------------------------------------------------
# Bidirectional Reconciliation (5.1 / 5.2 / 5.10 R4-I3 & R5-R7 + B3 duplicate_delivery)
# ---------------------------------------------------------------------------

def _brief_key_matches_record(brief_key: str, rec: dict[str, Any]) -> bool:
    if not brief_key:
        return False
    local_brief = brief_key.rsplit(":brief:", 1)[-1]
    expected_local = f"brief:{local_brief}" if not local_brief.startswith("brief:") else local_brief
    refs = rec.get("refs") or []
    if isinstance(refs, list) and (brief_key in refs or expected_local in refs):
        return True
    stage = rec.get("stage")
    attempt = rec.get("attempt")
    if stage and attempt is not None and expected_local == f"brief:{stage}#{attempt}":
        return True
    return False


def _is_valid_duplicate_primary(
    comment: dict[str, Any],
    parsed: dict[str, Any],
    actual_sem_hash: str,
    primary_cid: int,
    entry: dict[str, Any],
    comments_by_id: dict[int, dict[str, Any]],
    voided_ids: set[int],
) -> bool:
    cid = comment.get("id")
    if not isinstance(cid, int) or isinstance(cid, bool):
        return False
    if primary_cid == cid or primary_cid in voided_ids:
        return False
    if entry.get("duplicate_delivery") is True:
        return False
    if entry.get("key") != parsed.get("key"):
        return False
    primary_sem_hash = entry.get("semantic_hash")
    if not isinstance(primary_sem_hash, str) or primary_sem_hash != actual_sem_hash:
        return False
    pre_max = entry.get("pre_write_max_comment_id")
    if not isinstance(pre_max, int) or isinstance(pre_max, bool) or cid <= pre_max:
        return False
    brief_key = entry.get("brief_key")
    if not isinstance(brief_key, str) or not _brief_key_matches_record(brief_key, parsed):
        return False

    primary_comment = comments_by_id.get(primary_cid)
    if primary_comment is None or primary_comment.get("author") != comment.get("author"):
        return False
    if content_digest(str(primary_comment.get("body", ""))) != entry.get("digest"):
        return False
    primary_rec = parse_comment_record(primary_comment)
    if not isinstance(primary_rec, dict) or primary_rec.get("key") != parsed.get("key"):
        return False
    if comment_semantic_hash(primary_comment) != primary_sem_hash:
        return False
    return (
        parsed.get("by") == primary_rec.get("by")
        and parsed.get("stage") == primary_rec.get("stage")
        and parsed.get("attempt") == primary_rec.get("attempt")
        and parsed.get("refs") == primary_rec.get("refs")
    )


def _find_duplicate_delivery_primary(
    comment: dict[str, Any],
    parsed: dict[str, Any],
    logged: Mapping[int, dict[str, Any]],
    comments_by_id: dict[int, dict[str, Any]],
    voided_ids: set[int],
) -> int | None:
    """Return primary comment_id iff `comment` is a provable duplicate delivery of an already logged primary."""
    actual_sem_hash = comment_semantic_hash(comment)
    if not actual_sem_hash:
        return None
    for primary_cid, entry in sorted(logged.items()):
        if _is_valid_duplicate_primary(comment, parsed, actual_sem_hash, primary_cid, entry, comments_by_id, voided_ids):
            return primary_cid
    return None


def _index_issue_logged_entries(
    issue_ref: str,
    logged_entries: Mapping[int, dict[str, Any]] | Iterable[dict[str, Any]] | None,
) -> tuple[dict[int, dict[str, Any]], dict[int, list[dict[str, Any]]]]:
    logged_by_cid: dict[int, dict[str, Any]] = {}
    dup_entries_by_cid: dict[int, list[dict[str, Any]]] = {}
    if logged_entries is None:
        return logged_by_cid, dup_entries_by_cid
    if isinstance(logged_entries, Mapping):
        for raw_cid, entry in logged_entries.items():
            if isinstance(raw_cid, int) and not isinstance(raw_cid, bool) and isinstance(entry, dict):
                logged_by_cid[raw_cid] = entry
                if entry.get("duplicate_delivery") is True:
                    dup_entries_by_cid.setdefault(raw_cid, []).append(entry)
    else:
        for entry in iter_issue_entries(issue_ref, logged_entries):
            raw_cid = entry.get("comment_id")
            if isinstance(raw_cid, int) and not isinstance(raw_cid, bool):
                logged_by_cid[raw_cid] = entry
                if entry.get("duplicate_delivery") is True:
                    dup_entries_by_cid.setdefault(raw_cid, []).append(entry)
    return logged_by_cid, dup_entries_by_cid


def resolve_trusted_voided_ids(
    issue: dict[str, Any],
    owner: str,
    logged_entries: Mapping[int, dict[str, Any]] | Iterable[dict[str, Any]] | None = None,
    *,
    require_logged: bool = True,
) -> tuple[set[int], set[int]]:
    """Resolve trusted voided target comment IDs via reverse-chronological single-pass evaluation.

    When `require_logged=True`, each `void` comment itself must exist in `logged_entries` with
    `kind == "void"` and matching SHA-256 `digest` (the target comment is NOT required to be logged,
    preserving the R4-I3 recovery path where partner voids an unlogged bad comment).
    Returns `(trusted_voided_target_ids, untrusted_void_cids)`.
    """
    issue_ref = issue.get("ref") or f"{issue['repo']}#{issue['number']}"
    logged_by_cid, _ = _index_issue_logged_entries(issue_ref, logged_entries) if require_logged else ({}, {})
    trusted_pairs: list[tuple[int, int]] = []
    untrusted_void_cids: set[int] = set()

    for c in issue.get("comments", []):
        if c.get("author") != owner:
            continue
        parsed = parse_comment_record(c)
        if not (isinstance(parsed, dict) and parsed.get("kind") == "void" and parsed.get("by") == "搭档"):
            continue
        v_cid = c.get("id")
        target_cid = parsed.get("comment")
        if not (
            isinstance(v_cid, int)
            and not isinstance(v_cid, bool)
            and isinstance(target_cid, int)
            and not isinstance(target_cid, bool)
        ):
            continue
        if require_logged:
            entry = logged_by_cid.get(v_cid)
            if (
                entry is None
                or entry.get("kind") != "void"
                or entry.get("digest") != content_digest(str(c.get("body", "")))
            ):
                untrusted_void_cids.add(v_cid)
                continue
        trusted_pairs.append((v_cid, target_cid))

    trusted_voided_targets, _ = evaluate_void_chain(trusted_pairs)
    return trusted_voided_targets, untrusted_void_cids


def find_verified_duplicate_cids(
    issue: dict[str, Any],
    owner: str,
    logged_entries: Mapping[int, dict[str, Any]] | Iterable[dict[str, Any]],
    voided_ids: set[int] | None = None,
) -> set[int]:
    """Read-only identification of verified `duplicate_delivery` comments:
    both entries already logged with `duplicate_delivery: true` and unlogged late duplicates
    verified against a logged primary entry."""
    issue_ref = issue.get("ref") or f"{issue['repo']}#{issue['number']}"
    logged_by_cid, dup_entries_by_cid = _index_issue_logged_entries(issue_ref, logged_entries)
    if not logged_by_cid:
        return set()

    comments_by_id: dict[int, dict[str, Any]] = {}
    for c in issue.get("comments", []):
        cid = c.get("id")
        if isinstance(cid, int) and not isinstance(cid, bool):
            comments_by_id[cid] = c
    if voided_ids is not None:
        computed_voided = set(voided_ids)
    else:
        computed_voided, _ = resolve_trusted_voided_ids(issue, owner, logged_by_cid, require_logged=True)

    verified: set[int] = set()
    for c in issue.get("comments", []):
        cid = c.get("id")
        if not isinstance(cid, int) or isinstance(cid, bool) or cid in computed_voided or c.get("author") != owner:
            continue
        parsed = parse_comment_record(c)
        if not isinstance(parsed, dict) or parsed.get("kind") == "ledger" or not isinstance(parsed.get("key"), str) or not parsed["key"]:
            continue
        actual_sem = comment_semantic_hash(c)
        if not actual_sem:
            continue
        log_entry = logged_by_cid.get(cid)
        if log_entry is None:
            if _find_duplicate_delivery_primary(c, parsed, logged_by_cid, comments_by_id, computed_voided) is not None:
                verified.add(cid)
            continue
        if log_entry.get("duplicate_delivery") is not True:
            continue
        actual_digest = content_digest(str(c.get("body", "")))
        for de in dup_entries_by_cid.get(cid, [log_entry]):
            if de.get("digest") != actual_digest:
                continue
            if de.get("semantic_hash") is not None and de.get("semantic_hash") != actual_sem:
                continue
            pcid = de.get("primary_comment_id")
            if isinstance(pcid, int) and not isinstance(pcid, bool):
                p_entry = logged_by_cid.get(pcid)
                if p_entry is not None and _is_valid_duplicate_primary(
                    c, parsed, actual_sem, pcid, p_entry, comments_by_id, computed_voided
                ):
                    verified.add(cid)
                    break
    return verified


@dataclass(frozen=True)
class WriteLogAnalysis:
    mismatches: list[dict[str, Any]]
    pending_duplicates: list[dict[str, Any]]
    trusted_voided_ids: set[int]
    untrusted_void_cids: set[int]
    unlogged_cids: set[int]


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
    comments_by_id: dict[int, dict[str, Any]] = {}
    for c in issue.get("comments", []):
        cid_raw = c.get("id")
        if isinstance(cid_raw, int) and not isinstance(cid_raw, bool):
            comments_by_id[cid_raw] = c

    if logged_entries is not None:
        logged, _ = _index_issue_logged_entries(issue_ref, logged_entries)
    else:
        resolved_fallback = _resolve_compat_fallback_dir(fallback_dir, forge)
        store: WriteLogStore = write_log if write_log is not None else JsonlWriteLogStore(fallback_dir=resolved_fallback)
        logged = store.load_issue_entries(issue_ref)

    trusted_voided_ids, untrusted_void_cids = resolve_trusted_voided_ids(issue, owner, logged, require_logged=True)
    effective_logged = dict(logged)
    mismatches: list[dict[str, Any]] = []
    pending_duplicates: list[dict[str, Any]] = []
    reported_cids: set[int] = set()
    unlogged_cids: set[int] = set()

    for c in issue.get("comments", []):
        if c.get("author") != owner:
            continue
        cid = c.get("id")
        if cid in trusted_voided_ids:
            continue
        parsed = parse_comment_record(c)
        if parsed is None or (isinstance(parsed, dict) and parsed.get("kind") == "ledger"):
            continue
        actual_digest = content_digest(str(c.get("body", "")))
        log_entry = effective_logged.get(cid)
        is_int_cid = isinstance(cid, int) and not isinstance(cid, bool)
        if log_entry is None:
            if isinstance(parsed, dict):
                primary_cid = _find_duplicate_delivery_primary(c, parsed, effective_logged, comments_by_id, trusted_voided_ids)
                if primary_cid is not None:
                    dup_entry = {
                        "issue": issue_ref, "comment_id": int(cid), "key": parsed["key"], "kind": parsed["kind"],
                        "digest": actual_digest, "duplicate_delivery": True, "primary_comment_id": primary_cid,
                        "semantic_hash": comment_semantic_hash(c), "at": now_iso(),
                    }
                    pending_duplicates.append(dup_entry)
                    effective_logged[int(cid)] = dup_entry
                    continue
            mismatches.append({"comment_id": cid, "reason": "评论 ID 不在本机写入日志中"})
            if is_int_cid:
                reported_cids.add(cid)
                unlogged_cids.add(cid)
        elif log_entry.get("digest") != actual_digest:
            mismatches.append({"comment_id": cid, "reason": "评论内容与本机写入日志摘要不符"})
            if is_int_cid:
                reported_cids.add(cid)
        elif log_entry.get("duplicate_delivery") is True:
            primary_cid = (
                _find_duplicate_delivery_primary(c, parsed, effective_logged, comments_by_id, trusted_voided_ids)
                if isinstance(parsed, dict)
                else None
            )
            actual_sem = comment_semantic_hash(c)
            if (
                primary_cid is None
                or log_entry.get("primary_comment_id") != primary_cid
                or (log_entry.get("semantic_hash") is not None and log_entry.get("semantic_hash") != actual_sem)
            ):
                mismatches.append({"comment_id": cid, "reason": "duplicate_delivery 副本与主日志语义或水位不匹配"})
                if is_int_cid:
                    reported_cids.add(cid)

    for cid, entry in sorted(logged.items()):
        if cid in trusted_voided_ids or entry.get("kind") == "ledger" or cid in reported_cids:
            continue
        if cid not in comments_by_id:
            mismatches.append({"comment_id": cid, "reason": "平台上缺失本机已记录的评论"})
            continue
        c = comments_by_id[cid]
        if c.get("author") != owner:
            mismatches.append({"comment_id": cid, "reason": "平台评论作者与负责人不符"})
            continue
        actual_digest = content_digest(str(c.get("body", "")))
        parsed = parse_comment_record(c)
        stripped_or_ledger = parsed is None or (isinstance(parsed, dict) and parsed.get("kind") == "ledger")
        if actual_digest != entry.get("digest"):
            reason = (
                "评论内容与本机写入日志摘要不符（结构化记录被移除或改写为 ledger）"
                if stripped_or_ledger
                else "评论内容与本机写入日志摘要不符"
            )
            mismatches.append({"comment_id": cid, "reason": reason})
        elif stripped_or_ledger:
            mismatches.append({"comment_id": cid, "reason": "结构化记录被移除或改写为 ledger"})

    return WriteLogAnalysis(
        mismatches=mismatches,
        pending_duplicates=pending_duplicates,
        trusted_voided_ids=trusted_voided_ids,
        untrusted_void_cids=untrusted_void_cids,
        unlogged_cids=unlogged_cids,
    )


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


PATROL_RUNTIME_FILENAME = "patrol-runtime.json"


class PatrolRuntimeStore:
    """Locked atomic JSON state for view-sync digests & reminder dedup (`<loop_home>/state/patrol-runtime.json`)."""

    def __init__(self, *, fallback_dir: Path | None = None, path: Path | None = None) -> None:
        self._fallback_dir = Path(fallback_dir) if fallback_dir is not None else None
        self._explicit_path = Path(path) if path is not None else None

    @property
    def path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        return resolve_loop_storage_dir(fallback_dir=self._fallback_dir) / "state" / PATROL_RUNTIME_FILENAME

    @property
    def lock_path(self) -> Path:
        p = self.path
        return p.parent / f".{p.name}.lock"

    def load_all(self) -> dict[str, Any]:
        p = self.path
        if not p.is_file():
            return {"v": 1, "issues": {}, "reminded_bells": {}, "reminded_user_waits": {}}
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"v": 1, "issues": {}, "reminded_bells": {}, "reminded_user_waits": {}}
        if not isinstance(raw, dict):
            return {"v": 1, "issues": {}, "reminded_bells": {}, "reminded_user_waits": {}}
        return {
            "v": 1,
            "issues": dict(raw.get("issues") or {}) if isinstance(raw.get("issues"), dict) else {},
            "reminded_bells": dict(raw.get("reminded_bells") or {}) if isinstance(raw.get("reminded_bells"), dict) else {},
            "reminded_user_waits": dict(raw.get("reminded_user_waits") or {}) if isinstance(raw.get("reminded_user_waits"), dict) else {},
        }

    def get_issue(self, issue_ref: str) -> dict[str, Any]:
        canon = canonicalize_issue_ref(issue_ref)
        entry = self.load_all()["issues"].get(canon)
        return dict(entry) if isinstance(entry, dict) else {}

    def update(
        self,
        *,
        issue_updates: Mapping[str, Mapping[str, Any]] | None = None,
        reminded_bells: Mapping[str, str] | None = None,
        reminded_user_waits: Mapping[str, str] | None = None,
    ) -> None:
        p = self.path
        p.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self.lock_path):
            state = self.load_all()
            if issue_updates:
                for ref, patch in issue_updates.items():
                    canon = canonicalize_issue_ref(ref)
                    cur = dict(state["issues"].get(canon) or {})
                    cur.update(dict(patch))
                    state["issues"][canon] = cur
            if reminded_bells:
                state["reminded_bells"].update(dict(reminded_bells))
            if reminded_user_waits:
                state["reminded_user_waits"].update(dict(reminded_user_waits))
            fd, tmp_name = tempfile.mkstemp(prefix=".patrol-runtime.", suffix=".tmp", dir=str(p.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(state, fh, ensure_ascii=False, indent=2, sort_keys=True)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_name, p)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
