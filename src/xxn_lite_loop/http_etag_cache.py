"""Pure-stdlib immutable full-URL HTTP ETag/304 cache for read-only control-plane queries."""

from __future__ import annotations

import base64
import binascii
import contextvars
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlparse

from .paths import active_loop_home

__all__ = [
    "CACHED_HEADER_KEYS",
    "CachedHttpEntry",
    "ReadonlyEtagCacheScope",
    "build_etag_cache_key",
    "bypass_etag_cache_scope",
    "canonicalize_full_url",
    "compute_identity_fingerprint",
    "current_etag_cache_scope",
    "extract_effective_per_page",
    "extract_headers_subset",
    "extract_repo_slug_from_endpoint",
    "is_etag_cache_bypassed",
    "readonly_etag_cache_scope",
]

CACHED_HEADER_KEYS: tuple[str, ...] = ("link", "x-next-page", "content-type", "etag")
_CACHE_SCHEMA_VERSION: int = 1
_DEFAULT_PER_PAGE: dict[str, int] = {"github": 30, "gitlab": 20}
_REPO_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_MAX_CACHE_FILE_BYTES: int = 16 * 1024 * 1024
_MAX_CACHE_BYTES = 64 * 1024 * 1024
_MAX_CACHE_FILES = 512
_CACHE_TTL_SECONDS = 7 * 86400


@dataclass(frozen=True)
class CachedHttpEntry:
    etag: str
    raw_bytes: bytes
    headers_subset: dict[str, str]
    list_len: int | None = None


_GetKey = tuple[str, str, str, str]


@dataclass(frozen=True)
class _InCommandGetMemoEntry:
    raw_body_bytes: bytes | None
    raw_body_text: str
    headers_items: tuple[tuple[str, str], ...]
    cache_key: str | None
    from_etag_cache: bool


@dataclass
class ReadonlyEtagCacheScope:
    """Explicit read-only ETag cache scope propagated through ContextVar (including thread pools)."""

    cache_dir: Path | None
    persist_writes: bool
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _memory_entries: dict[str, CachedHttpEntry] = field(default_factory=dict, repr=False)
    _memory_evicted: set[str] = field(default_factory=set, repr=False)
    _memo: dict[_GetKey, _InCommandGetMemoEntry] = field(default_factory=dict, repr=False)
    _inflight: dict[_GetKey, list[threading.Event]] = field(default_factory=dict, repr=False)
    dedup_hits: int = 0

    def clear_dedup(self) -> None:
        with self._lock:
            self._memo.clear()
            for queue in self._inflight.values():
                for event in queue:
                    event.set()
            self._inflight.clear()

    def acquire_get(
        self, key: _GetKey, refresh: bool, timeout: float,
    ) -> tuple[_InCommandGetMemoEntry | None, threading.Event | None]:
        deadline = time.monotonic() + timeout
        reservation = None
        while True:
            with self._lock:
                if not refresh and key in self._memo:
                    self.dedup_hits += 1
                    return self._memo[key], None
                queue = self._inflight.setdefault(key, [])
                if not queue or (refresh and reservation not in queue):
                    self._memo.pop(key, None)
                    reservation = threading.Event()
                    queue.append(reservation)
                owner = queue[0]
                if owner is reservation:
                    return None, owner
            if not owner.wait(max(0, deadline - time.monotonic())):
                if reservation is not None:
                    self.finish_get(key, reservation, None)
                return None, None

    def finish_get(self, key: _GetKey, event: threading.Event, entry: _InCommandGetMemoEntry | None) -> None:
        with self._lock:
            queue = self._inflight.get(key)
            if queue and event in queue:
                queue.remove(event)
                if not queue:
                    del self._inflight[key]
                    if entry is not None:
                        self._memo[key] = entry
            event.set()

    def get(self, key: str) -> CachedHttpEntry | None:
        with self._lock:
            if key in self._memory_evicted:
                return None
            mem = self._memory_entries.get(key)
            if mem is not None:
                return mem

        if self.cache_dir is None:
            return None
        target = self.cache_dir / f"{key}.json"
        try:
            st = target.stat()
            if not target.is_file() or st.st_size <= 0 or st.st_size > _MAX_CACHE_FILE_BYTES:
                print(f"WARNING: HTTP ETag 缓存大小或类型异常 {target}", file=sys.stderr)
                if target.exists():
                    self.evict(key)
                return None
            raw_text = target.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError) as exc:
            print(f"WARNING: HTTP ETag 缓存读取失败 {target}: {exc}", file=sys.stderr)
            self.evict(key)
            return None

        entry = _deserialize_entry(raw_text)
        if entry is None:
            print(f"WARNING: HTTP ETag 缓存损坏 {target}", file=sys.stderr)
            self.evict(key)
            return None

        with self._lock:
            if key in self._memory_evicted:
                return None
            self._memory_entries.setdefault(key, entry)
            return self._memory_entries[key]

    def put(self, key: str, entry: CachedHttpEntry) -> None:
        if not entry.etag:
            return
        with self._lock:
            self._memory_evicted.discard(key)
            self._memory_entries[key] = entry
        if not self.persist_writes or self.cache_dir is None:
            return
        _atomic_write_entry(self.cache_dir, key, entry)

    def evict(self, key: str) -> None:
        with self._lock:
            for url_key in [k for k, entry in self._memo.items() if entry.cache_key == key]:
                del self._memo[url_key]
            self._memory_entries.pop(key, None)
            self._memory_evicted.add(key)
        if not self.persist_writes or self.cache_dir is None:
            return
        try:
            (self.cache_dir / f"{key}.json").unlink(missing_ok=True)
        except OSError as exc:
            print(f"WARNING: HTTP ETag 缓存驱逐失败 {key}: {exc}", file=sys.stderr)


_ACTIVE_ETAG_SCOPE: contextvars.ContextVar[ReadonlyEtagCacheScope | None] = contextvars.ContextVar(
    "xxn_loop_readonly_etag_cache_scope",
    default=None,
)
_ETAG_BYPASS: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "xxn_loop_etag_cache_bypass",
    default=False,
)


def current_etag_cache_scope() -> ReadonlyEtagCacheScope | None:
    if _ETAG_BYPASS.get():
        return None
    return _ACTIVE_ETAG_SCOPE.get()


def is_etag_cache_bypassed() -> bool:
    return bool(_ETAG_BYPASS.get())


def _resolve_existing_loop_home(loop_home: str | Path | None = None) -> Path | None:
    if loop_home is not None:
        candidate = Path(loop_home)
    else:
        try:
            candidate = Path(active_loop_home())
        except ValueError:
            return None
    try:
        cache = candidate / "cache"
        if cache.is_symlink() or (cache / "http-etag").is_symlink():
            return None
        return candidate if candidate.is_dir() else None
    except OSError:
        return None


@contextmanager
def readonly_etag_cache_scope(
    *,
    loop_home: str | Path | None = None,
    persist_writes: bool | None = None,
    reject_linked_home: bool = False,
) -> Iterator[ReadonlyEtagCacheScope]:
    """Enable read-only full-URL ETag/304 caching within this context (and copied worker contexts).

    - When `<loop_home>` does not exist, `cache_dir=None` and `persist_writes=False` (never creates `<loop_home>`).
    - When `persist_writes=False`, existing on-disk entries may be read
      to send `If-None-Match`, while all writes, updates, and evictions stay strictly in memory (zero disk writes).
    """
    home_dir = _resolve_existing_loop_home(loop_home)
    if reject_linked_home:
        raw_home = loop_home or os.getenv("XXN_LOOP_HOME") or "~/.xxn-loop"
        if Path(raw_home).expanduser().is_symlink():
            home_dir = None
    if home_dir is None:
        scope = ReadonlyEtagCacheScope(cache_dir=None, persist_writes=False)
    else:
        eff_persist = True if persist_writes is None else bool(persist_writes)
        scope = ReadonlyEtagCacheScope(
            cache_dir=home_dir / "cache" / "http-etag",
            persist_writes=eff_persist,
        )
    tok = _ACTIVE_ETAG_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _ACTIVE_ETAG_SCOPE.reset(tok)


@contextmanager
def bypass_etag_cache_scope() -> Iterator[None]:
    """Temporarily disable ETag cache reads/writes (used for single fresh fallback and write-path isolation)."""
    tok = _ETAG_BYPASS.set(True)
    try:
        yield
    finally:
        _ETAG_BYPASS.reset(tok)


def compute_identity_fingerprint(token: str | None) -> str | None:
    """Return SHA-256 fingerprint of active auth credential, or None if absent (never persists raw token)."""
    if not isinstance(token, str):
        return None
    clean = token.strip()
    if not clean:
        return None
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()


def _valid_repo_segments(segments: list[str], *, exact_two: bool) -> bool:
    if exact_two:
        if len(segments) != 2:
            return False
    elif len(segments) < 2:
        return False
    return all(bool(seg) and seg not in {".", ".."} and _REPO_SEG_RE.fullmatch(seg) is not None for seg in segments)


def extract_repo_slug_from_endpoint(platform: str, endpoint: str) -> str | None:
    """Extract canonical repository slug from a GitHub or GitLab REST API endpoint, or None."""
    if not isinstance(endpoint, str) or not endpoint.strip():
        return None
    raw = endpoint.strip()
    if "://" in raw:
        path = urlparse(raw).path.lstrip("/")
    else:
        path = raw.partition("?")[0].lstrip("/")
    plat = platform.strip().lower()
    if plat == "github":
        if path.startswith("api/v3/"):
            path = path[len("api/v3/") :]
        parts = [p for p in path.split("/") if p]
        if len(parts) < 3 or parts[0] != "repos":
            return None
        segs = [unquote(parts[1]), unquote(parts[2])]
        if not _valid_repo_segments(segs, exact_two=True):
            return None
        return f"{segs[0]}/{segs[1]}"
    if plat == "gitlab":
        if path.startswith("api/v4/"):
            path = path[len("api/v4/") :]
        parts = [p for p in path.split("/") if p]
        if len(parts) < 2 or parts[0] != "projects":
            return None
        decoded = unquote(parts[1]).strip("/")
        if not decoded or "\\" in decoded or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in decoded):
            return None
        segs = decoded.split("/")
        if not _valid_repo_segments(segs, exact_two=False):
            return None
        return "/".join(segs)
    return None


def canonicalize_full_url(platform: str, scheme: str, api_host: str, endpoint: str) -> str:
    """Build deterministic canonical full URL with normalized scheme/host and sorted query parameters."""
    raw = endpoint.strip()
    if "://" in raw:
        parsed = urlparse(raw)
        eff_scheme = (parsed.scheme or scheme or "https").strip().lower()
        eff_host = (parsed.netloc or api_host).strip().lower()
        path = parsed.path.lstrip("/")
        query = parsed.query
    else:
        eff_scheme = (scheme or "https").strip().lower()
        eff_host = api_host.strip().lower()
        path_raw, _, query = raw.partition("?")
        path = path_raw.lstrip("/")
    plat = platform.strip().lower()
    prefix = "api/v3/" if plat == "github" else ("api/v4/" if plat == "gitlab" else "")
    if prefix and path.startswith(prefix):
        path = path[len(prefix) :]
    if query:
        pairs = sorted(parse_qsl(query, keep_blank_values=True))
        canon_query = urlencode(pairs, doseq=True)
        return f"{eff_scheme}://{eff_host}/{path}?{canon_query}"
    return f"{eff_scheme}://{eff_host}/{path}"


def build_etag_cache_key(
    *,
    platform: str,
    normalized_host: str,
    identity_fingerprint: str,
    repo_slug: str,
    canonical_full_url: str,
) -> str:
    """Compute SHA-256 cache key isolating `(platform, host, identity, repo, canonical_full_url)`."""
    payload = json.dumps(
        [
            platform.strip().lower(),
            normalized_host.strip().lower(),
            identity_fingerprint,
            repo_slug,
            canonical_full_url,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def extract_headers_subset(headers: Mapping[str, str]) -> dict[str, str]:
    """Keep only pagination/content/ETag metadata headers needed to faithfully reconstruct a 304 hit."""
    out: dict[str, str] = {}
    for k, v in headers.items():
        kl = str(k).strip().lower()
        if kl in CACHED_HEADER_KEYS:
            val = str(v).strip()
            if val:
                out[kl] = val
    return out


def extract_effective_per_page(platform: str, endpoint: str) -> int:
    """Parse positive `per_page` from `endpoint` query string, falling back to platform default page size."""
    raw = endpoint.strip()
    query = urlparse(raw).query if "://" in raw else raw.partition("?")[2]
    for k, v in parse_qsl(query, keep_blank_values=False):
        if k.strip().lower() == "per_page":
            s = v.strip()
            if s.isascii() and s.isdigit() and int(s) > 0:
                return int(s)
    return _DEFAULT_PER_PAGE.get(platform.strip().lower(), 20)


def _serialize_entry(entry: CachedHttpEntry) -> str:
    payload: dict[str, Any] = {
        "v": _CACHE_SCHEMA_VERSION,
        "etag": entry.etag,
        "body_b64": base64.b64encode(entry.raw_bytes).decode("ascii"),
        "headers_subset": dict(entry.headers_subset),
        "list_len": entry.list_len,
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _deserialize_entry(raw_text: str) -> CachedHttpEntry | None:
    try:
        data = json.loads(raw_text)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("v") != _CACHE_SCHEMA_VERSION:
        return None
    etag = data.get("etag")
    body_b64 = data.get("body_b64")
    headers_subset = data.get("headers_subset")
    list_len = data.get("list_len")
    if not isinstance(etag, str) or not etag.strip():
        return None
    if not isinstance(body_b64, str):
        return None
    if not isinstance(headers_subset, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in headers_subset.items()
    ):
        return None
    if list_len is not None and (isinstance(list_len, bool) or not isinstance(list_len, int) or list_len < 0):
        return None
    try:
        raw_bytes = base64.b64decode(body_b64.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError):
        return None
    return CachedHttpEntry(
        etag=etag.strip(),
        raw_bytes=raw_bytes,
        headers_subset={k.lower(): v for k, v in headers_subset.items() if k.lower() in CACHED_HEADER_KEYS},
        list_len=list_len,
    )


def _chmod_best_effort(path: Path, mode: int) -> None:
    if os.name == "nt":
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _prune_cache(cache_dir: Path) -> None:
    cutoff = time.time() - _CACHE_TTL_SECONDS
    entries = []
    for path in cache_dir.iterdir():
        if not re.fullmatch(r"[0-9a-f]{64}\.json", path.name):
            continue
        try:
            if path.is_symlink() or not path.is_file():
                continue
            stat = path.stat()
            entries.append((stat.st_mtime_ns, path, stat.st_size))
        except OSError as exc:
            print(f"WARNING: HTTP ETag 缓存检查失败 {path}: {exc}", file=sys.stderr)
    total = sum(size for _, _, size in entries)
    count = len(entries)
    for mtime_ns, path, size in sorted(entries):
        if mtime_ns >= cutoff * 1e9 and count <= _MAX_CACHE_FILES and total <= _MAX_CACHE_BYTES:
            break
        try:
            path.unlink(missing_ok=True)
            total -= size
            count -= 1
        except OSError as exc:
            print(f"WARNING: HTTP ETag 缓存驱逐失败 {path}: {exc}", file=sys.stderr)


def _atomic_write_entry(cache_dir: Path, key: str, entry: CachedHttpEntry) -> None:
    tmp_path: Path | None = None
    try:
        if cache_dir.parent.is_symlink() or cache_dir.is_symlink():
            return
        cache_dir.parent.mkdir(mode=0o700, exist_ok=True)
        cache_dir.mkdir(mode=0o700, exist_ok=True)
        _chmod_best_effort(cache_dir, 0o700)
        if len(entry.raw_bytes) > _MAX_CACHE_FILE_BYTES:
            return
        serialized = _serialize_entry(entry).encode("utf-8")
        if len(serialized) > _MAX_CACHE_FILE_BYTES:
            return
        fd, raw_tmp = tempfile.mkstemp(prefix=f".{key[:12]}-", suffix=".tmp", dir=str(cache_dir))
        tmp_path = Path(raw_tmp)
        try:
            fp = os.fdopen(fd, "wb")
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        with fp:
            _chmod_best_effort(tmp_path, 0o600)
            fp.write(serialized)
        _chmod_best_effort(tmp_path, 0o600)
        os.replace(tmp_path, cache_dir / f"{key}.json")
        tmp_path = None
        _prune_cache(cache_dir)
    except OSError as exc:
        print(f"WARNING: HTTP ETag 缓存写入失败 {cache_dir}: {exc}", file=sys.stderr)
    finally:
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)
