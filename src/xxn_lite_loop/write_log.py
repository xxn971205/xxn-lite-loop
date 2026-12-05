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
from pathlib import Path
from typing import Any, Iterator, Protocol, runtime_checkable

from .schema import LOOP_BLOCK_RE, active_loop_home, is_windows_style_path, parse_comment_record
from .store import now_iso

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


def canonical_issue_lock_key(issue_ref: str) -> str:
    """Normalize an issue reference into a stable lock key."""
    return re.sub(r"\s+", "", issue_ref.strip()).lower()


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


def _lock_fd(fd: int, *, timeout_seconds: float = 60.0) -> None:
    if os.name != "nt":
        fcntl.flock(fd, fcntl.LOCK_EX)
        return
    deadline = time.monotonic() + timeout_seconds
    while True:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]
            return
        except OSError as exc:
            if exc.errno not in (errno.EDEADLK, errno.EACCES, errno.EAGAIN):
                raise
            if time.monotonic() >= deadline:
                raise TimeoutError(f"timed out acquiring Windows file lock after {timeout_seconds}s") from exc
            time.sleep(0.05)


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

    if not rlock.acquire(timeout=timeout_seconds):
        raise TimeoutError(f"timed out acquiring in-process file lock for {resolved}")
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
        _lock_fd(fd, timeout_seconds=timeout_seconds)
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


def _inspect_jsonl_bytes(raw: bytes) -> tuple[list[dict[str, Any]], int | None, str | None]:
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
    line_records: list[tuple[int, int, int, bytes, bool]] = []  # (line_no, start, end, content_bytes, has_nl)
    line_no = 0
    while pos < raw_len:
        line_no += 1
        nl = raw.find(b"\n", pos)
        if nl == -1:
            line_records.append((line_no, pos, raw_len, raw[pos:], False))
            pos = raw_len
        else:
            line_records.append((line_no, pos, nl + 1, raw[pos:nl], True))
            pos = nl + 1

    last_non_empty_idx = -1
    for idx, (_, _, _, content, _) in enumerate(line_records):
        if content.strip():
            last_non_empty_idx = idx

    truncate_offset: int | None = None
    warning: str | None = None
    last_good_end = 0

    for idx, (lno, start, end, content, has_nl) in enumerate(line_records):
        if not content.strip():
            if has_nl and truncate_offset is None:
                last_good_end = end
            elif not has_nl and truncate_offset is None:
                truncate_offset = last_good_end
            continue
        is_trailing = idx == last_non_empty_idx
        try:
            obj = _parse_jsonl_line(content)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            if is_trailing:
                truncate_offset = last_good_end
                warning = f"write-log.jsonl 末尾第 {lno} 行不完整，已视为未写入并将在下次追加前截断：{exc}"
                break
            raise WriteLogCorruptedError(
                f"write-log.jsonl 中间第 {lno} 行已损坏，无法解析：{exc}"
            ) from exc

        if not has_nl:
            # Syntactically valid JSON without trailing newline is still an unterminated trailing write;
            # treat as incomplete trailing fragment under B6 so we never append onto the same line.
            truncate_offset = last_good_end
            warning = f"write-log.jsonl 末尾第 {lno} 行缺少换行符，已视为未写入并将在下次追加前截断"
            break

        entries.append(obj)
        last_good_end = end

    return entries, truncate_offset, warning


@runtime_checkable
class WriteLogStore(Protocol):
    """Persistence contract for local bidirectional write-log entries."""

    @property
    def path(self) -> Path: ...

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

    def __init__(self, path: Path | None = None, *, fallback_dir: Path | None = None) -> None:
        self._fixed_path = Path(path) if path is not None else None
        self.fallback_dir = Path(fallback_dir) if fallback_dir is not None else None
        self.last_warnings: list[str] = []

    @property
    def path(self) -> Path:
        if self._fixed_path is not None:
            return self._fixed_path
        return write_log_path(fallback_dir=self.fallback_dir)

    def _lock_file_path(self, target: Path) -> Path:
        return target.parent / f"{target.name}.lock"

    def append_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Under lock, truncate any trailing incomplete half-line, then single-write + fsync the new entry."""
        target = self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")

        with file_lock(self._lock_file_path(target)):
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
                _, truncate_offset, warning = _inspect_jsonl_bytes(raw)
                if warning:
                    self.last_warnings.append(warning)
                    print(f"WARNING: {warning}", file=sys.stderr)
                if truncate_offset is not None:
                    os.ftruncate(fd, truncate_offset)
                    os.fsync(fd)
                    os.lseek(fd, truncate_offset, os.SEEK_SET)
                else:
                    os.lseek(fd, 0, os.SEEK_END)

                view = memoryview(payload)
                written = 0
                while written < len(payload):
                    n = os.write(fd, view[written:])
                    if n <= 0:
                        raise OSError("short write while appending to write-log.jsonl")
                    written += n
                os.fsync(fd)
            finally:
                os.close(fd)
        return dict(entry)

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
        if not target.exists():
            return []
        raw = target.read_bytes()
        entries, _, warning = _inspect_jsonl_bytes(raw)
        if warning:
            self.last_warnings.append(warning)
            print(f"WARNING: {warning}", file=sys.stderr)
        return entries

    def load_issue_entries(self, issue_ref: str) -> dict[int, dict[str, Any]]:
        entries: dict[int, dict[str, Any]] = {}
        for obj in self.load_all_entries():
            cid = obj.get("comment_id")
            if obj.get("issue") == issue_ref and isinstance(cid, int) and not isinstance(cid, bool):
                entries[cid] = obj
        return entries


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


def _find_duplicate_delivery_primary(
    comment: dict[str, Any],
    parsed: dict[str, Any],
    logged: dict[int, dict[str, Any]],
    comments_by_id: dict[int, dict[str, Any]],
    voided_ids: set[int],
) -> int | None:
    """Return primary comment_id iff `comment` is a provable duplicate delivery of an already logged primary."""
    cid = comment.get("id")
    if not isinstance(cid, int) or isinstance(cid, bool):
        return None
    actual_sem_hash = comment_semantic_hash(comment)
    if not actual_sem_hash:
        return None

    for primary_cid, entry in sorted(logged.items()):
        if primary_cid == cid or primary_cid in voided_ids:
            continue
        if entry.get("duplicate_delivery") is True:
            continue
        if entry.get("key") != parsed.get("key"):
            continue
        primary_sem_hash = entry.get("semantic_hash")
        if not isinstance(primary_sem_hash, str) or primary_sem_hash != actual_sem_hash:
            continue
        pre_max = entry.get("pre_write_max_comment_id")
        if not isinstance(pre_max, int) or isinstance(pre_max, bool) or cid <= pre_max:
            continue
        brief_key = entry.get("brief_key")
        if not isinstance(brief_key, str) or not _brief_key_matches_record(brief_key, parsed):
            continue

        primary_comment = comments_by_id.get(primary_cid)
        if primary_comment is None:
            continue
        if content_digest(str(primary_comment.get("body", ""))) != entry.get("digest"):
            continue
        primary_rec = parse_comment_record(primary_comment)
        if not isinstance(primary_rec, dict):
            continue
        if comment_semantic_hash(primary_comment) != primary_sem_hash:
            continue
        if (
            parsed.get("by") == primary_rec.get("by")
            and parsed.get("stage") == primary_rec.get("stage")
            and parsed.get("attempt") == primary_rec.get("attempt")
            and parsed.get("refs") == primary_rec.get("refs")
        ):
            return primary_cid
    return None


def reconcile_issue_write_log(
    issue: dict[str, Any],
    owner: str,
    *,
    write_log: WriteLogStore | None = None,
    fallback_dir: Path | None = None,
    forge: Any | None = None,
    record_duplicates: bool = True,
) -> list[dict[str, Any]]:
    """Bidirectional write-log reconciliation:
    1) Platform -> Local write-log: every active (non-voided, non-ledger) owner loop comment must exist in local
       write-log with matching SHA-256 content digest, or match a provable `duplicate_delivery` primary entry.
    2) Local write-log -> Platform: every logged non-voided, non-ledger comment_id for this issue must still exist
       on the platform issue comments.
    """
    del forge  # Accepted for signature compatibility only; storage is resolved via write_log/fallback_dir.
    store: WriteLogStore = write_log if write_log is not None else JsonlWriteLogStore(fallback_dir=fallback_dir)
    issue_ref = issue.get("ref") or f"{issue['repo']}#{issue['number']}"

    voided_ids: set[int] = set()
    platform_cids: set[int] = set()
    comments_by_id: dict[int, dict[str, Any]] = {}
    for c in issue.get("comments", []):
        cid_raw = c.get("id")
        if isinstance(cid_raw, int) and not isinstance(cid_raw, bool):
            platform_cids.add(cid_raw)
            comments_by_id[cid_raw] = c
        if c.get("author") != owner:
            continue
        parsed = parse_comment_record(c)
        if isinstance(parsed, dict) and parsed.get("kind") == "void" and parsed.get("by") == "搭档":
            cid = parsed.get("comment")
            if isinstance(cid, int) and not isinstance(cid, bool):
                voided_ids.add(cid)

    logged = store.load_issue_entries(issue_ref)
    mismatches: list[dict[str, Any]] = []

    # Direction 1: Platform -> Local write-log
    for c in issue.get("comments", []):
        if c.get("author") != owner:
            continue
        cid = c.get("id")
        if cid in voided_ids:
            continue
        parsed = parse_comment_record(c)
        if parsed is None:
            continue
        if isinstance(parsed, dict) and parsed.get("kind") == "ledger":
            continue
        actual_digest = content_digest(str(c.get("body", "")))
        log_entry = logged.get(cid)
        if log_entry is None:
            if isinstance(parsed, dict):
                primary_cid = _find_duplicate_delivery_primary(c, parsed, logged, comments_by_id, voided_ids)
                if primary_cid is not None:
                    dup_entry = {
                        "issue": issue_ref,
                        "comment_id": int(cid),
                        "key": parsed["key"],
                        "kind": parsed["kind"],
                        "digest": actual_digest,
                        "duplicate_delivery": True,
                        "primary_comment_id": primary_cid,
                        "at": now_iso(),
                    }
                    if record_duplicates:
                        store.append_entry(dup_entry)
                    logged[int(cid)] = dup_entry
                    continue
            mismatches.append({"comment_id": cid, "reason": "评论 ID 不在本机写入日志中"})
        elif log_entry.get("digest") != actual_digest:
            mismatches.append({"comment_id": cid, "reason": "评论内容与本机写入日志摘要不符"})

    # Direction 2 (R5-R7): Local write-log -> Platform
    for cid, entry in sorted(logged.items()):
        if cid in voided_ids:
            continue
        if entry.get("kind") == "ledger":
            continue
        if cid not in platform_cids:
            mismatches.append({"comment_id": cid, "reason": "平台上缺失本机已记录的评论"})

    return mismatches
