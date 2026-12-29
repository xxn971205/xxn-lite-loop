"""Shared CLI-backed HTTP transport, redaction, error classification, and pagination for GitHub/GitLab."""

from __future__ import annotations

import contextvars
import email.utils
import json
import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import timezone
from typing import Any, Callable, Literal, Mapping, Sequence, TypeVar
from urllib.parse import parse_qsl, quote, urlparse

from .forge import (
    BaselineBranchResult, ForgeAuthError, ForgeConflictError, ForgeError, ForgeNetworkError, ForgeNotFoundError,
    ForgeRateLimitError, PrCiVerdict, is_valid_git_branch_name, utc_timestamp,
)
from .http_etag_cache import (
    CachedHttpEntry,
    _InCommandGetMemoEntry,
    ReadonlyEtagCacheScope,
    build_etag_cache_key,
    bypass_etag_cache_scope,
    canonicalize_full_url,
    compute_identity_fingerprint,
    current_etag_cache_scope,
    extract_effective_per_page,
    extract_headers_subset,
    extract_repo_slug_from_endpoint,
)

PlatformKind = Literal["github", "gitlab"]
SubprocessRunner = Callable[..., subprocess.CompletedProcess[bytes]]

DEFAULT_HTTP_TIMEOUT_SECONDS: float = 30.0
DEFAULT_MAX_PAGES: int = 200
READONLY_MAX_WORKERS: int = 4
READONLY_GET_RETRY_DELAYS: tuple[float, ...] = (0.2, 0.5)
_RETRYABLE_GET_STATUSES: frozenset[int] = frozenset({502, 503, 504})
_TRANSIENT_CONNECTION_DROP_RE = re.compile(r"(?:\bEOF\b|connection reset by peer)", re.IGNORECASE)
_IN_READONLY_WORKER: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "xxn_loop_in_readonly_worker", default=False
)
_HOLDS_READONLY_SLOT: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "xxn_loop_holds_readonly_slot", default=False
)
_READONLY_GLOBAL_SLOTS = threading.BoundedSemaphore(READONLY_MAX_WORKERS)
_USE_CLIENT_TOKEN = object()
_T = TypeVar("_T")
_R = TypeVar("_R")

_STATUS_LINE_RE = re.compile(r"^HTTP/\S+\s+(\d{3})\b")
_REL_NEXT_HINT_RE = re.compile(r'(?:^|[;\s,])rel\s*=\s*"?[^";,]*\bnext\b[^";,]*"?(?=$|[;\s,])', re.IGNORECASE)
_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{4,}|github_pat_[A-Za-z0-9_]{4,})\b"), "[REDACTED]"),
    (re.compile(r"\b(?:glpat|gloas|glrt|gldt)-[A-Za-z0-9_-]{4,}\b"), "[REDACTED]"),
    (re.compile(r"(?i)(Authorization\s*:\s*(?:Bearer|Basic|Token)\s+)([^\s'\"`,;]+)"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(Private-Token\s*[:=]\s*)([^\s'\"`,;]+)"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(\b(?:Bearer|Basic)\s+)([^\s'\"`,;]+)"), r"\1[REDACTED]"),
    (re.compile(r"(?i)((?:access_|private_)?token\s*=\s*)([^\s&'\"`,;]+)"), r"\1[REDACTED]"),
    (re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^/\s@]+:[^/\s@]*@)"), r"\1[REDACTED]@"),
)
_LOCAL_UNAUTH_RE = re.compile(r"(?:gh auth login|glab auth login|not logged into|you are not logged in|no token found|missing.*token|authentication required)", re.I)
_PRE_SEND_TRANSPORT_RE = re.compile(
    r"(?:no such host|dial tcp[^:\n]*:.*(?:connection refused|i/o timeout|network is unreachable|no route to host|no such host)|"
    r"proxyconnect tcp|tls:\s*(?:handshake failure|failed to verify)|x509:|certificate signed by unknown authority|"
    r"connect:\s*(?:connection refused|network is unreachable|no route to host))",
    re.I,
)
_POST_SEND_READ_RE = re.compile(r"(?:read tcp[^\n]*(?:i/o timeout|timeout)|awaiting response headers|Client\.Timeout exceeded while awaiting headers)", re.I)
_RATE_LIMIT_MSG_RE = re.compile(r"(?:rate limit|secondary rate limit|abuse detection|submitted too quickly|too many requests|retry later)", re.I)


@dataclass(frozen=True)
class HttpApiResponse:
    status: int | None
    headers: dict[str, str]
    body_text: str
    body_json: Any
    returncode: int
    stderr: str
    timed_out: bool = False
    cli_not_found: bool = False
    raw_body_bytes: bytes | None = None
    from_etag_cache: bool = False
    etag_cache_key: str | None = None


def redact_secrets(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Scrub exact pinned secrets, platform tokens, auth headers, and URL credentials."""
    if not text:
        return ""
    out = text
    for secret in sorted({s for s in extra_secrets if isinstance(s, str) and s}, key=len, reverse=True):
        out = out.replace(secret, "[REDACTED]")
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def _parse_header_block_lines(lines: Sequence[str]) -> tuple[int | None, dict[str, str]]:
    match = _STATUS_LINE_RE.match(lines[0].strip()) if lines else None
    if not match:
        return None, {}
    code = int(match.group(1))
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            k_low, val = k.strip().lower(), v.strip()
            headers[k_low] = f"{headers[k_low]}, {val}" if (k_low == "link" and k_low in headers and val) else val
    return code, headers


def parse_include_stdout_bytes(raw_stdout: bytes | str) -> tuple[int | None, dict[str, str], bytes, str]:
    """Parse `gh/glab api -i` stdout preserving exact raw body bytes for lossless ETag caching."""
    if isinstance(raw_stdout, str):
        code, headers, body_text = parse_include_stdout(raw_stdout)
        return code, headers, body_text.encode("utf-8"), body_text
    if not raw_stdout:
        return None, {}, b"", ""
    blob = raw_stdout.lstrip()
    if not blob.startswith(b"HTTP/"):
        decoded = _decode(raw_stdout)
        return None, {}, raw_stdout, decoded
    while True:
        idx_crlf, idx_lf = blob.find(b"\r\n\r\n"), blob.find(b"\n\n")
        if idx_crlf == -1 and idx_lf == -1:
            head_text = blob.decode("latin-1", errors="replace")
            lines = [ln for ln in head_text.splitlines() if ln.strip()]
            code, headers = _parse_header_block_lines(lines)
            if code == 304 and all(":" in ln for ln in lines[1:]):
                return 304, headers, b"", ""
            decoded = _decode(raw_stdout)
            return None, {}, raw_stdout, decoded
        if idx_crlf != -1 and (idx_lf == -1 or idx_crlf < idx_lf):
            head_bytes, rest_bytes = blob[:idx_crlf], blob[idx_crlf + 4 :]
        else:
            head_bytes, rest_bytes = blob[:idx_lf], blob[idx_lf + 2 :]
        lines = head_bytes.decode("latin-1", errors="replace").splitlines()
        code, headers = _parse_header_block_lines(lines)
        if code is None:
            decoded = _decode(raw_stdout)
            return None, {}, raw_stdout, decoded
        rest_l = rest_bytes.lstrip()
        if (code == 100 or 300 <= code < 400) and rest_l.startswith(b"HTTP/"):
            first_nl = rest_l.find(b"\n")
            first_line = (rest_l[:first_nl] if first_nl != -1 else rest_l).decode("latin-1", errors="replace").strip()
            if _STATUS_LINE_RE.match(first_line):
                blob = rest_l
                continue
        return code, headers, rest_bytes, _decode(rest_bytes)


def parse_include_stdout(raw_stdout: str) -> tuple[int | None, dict[str, str], str]:
    """Parse `gh/glab api -i` stdout, stripping chained 100/3xx headers and merging duplicate Link headers."""
    text = raw_stdout.lstrip() if raw_stdout else ""
    if not text or not _STATUS_LINE_RE.match(text):
        return None, {}, raw_stdout
    while True:
        idx_crlf, idx_lf = text.find("\r\n\r\n"), text.find("\n\n")
        if idx_crlf == -1 and idx_lf == -1:
            lines = [ln for ln in text.splitlines() if ln.strip()]
            code, headers = _parse_header_block_lines(lines)
            if code == 304 and all(":" in ln for ln in lines[1:]):
                return 304, headers, ""
            return None, {}, raw_stdout
        head, rest = (text[:idx_crlf], text[idx_crlf + 4 :]) if (idx_crlf != -1 and (idx_lf == -1 or idx_crlf < idx_lf)) else (text[:idx_lf], text[idx_lf + 2 :])
        lines = head.splitlines()
        code, headers = _parse_header_block_lines(lines)
        if code is None:
            return None, {}, raw_stdout
        rest_l = rest.lstrip()
        if (code == 100 or 300 <= code < 400) and _STATUS_LINE_RE.match(rest_l):
            text = rest_l
            continue
        return code, headers, rest


def parse_json_safe(body_text: str) -> Any:
    stripped = body_text.strip()
    try:
        return json.loads(stripped) if stripped else None
    except json.JSONDecodeError:
        return None


def _hdr(headers: Mapping[str, str], name: str) -> str:
    target = name.lower()
    return str(headers[target]) if target in headers else next((str(v) for k, v in headers.items() if k.lower() == target), "")


def parse_server_date_second(headers: Mapping[str, str]) -> int | None:
    """Parse HTTP `Date` header into UTC whole-second epoch int, or None if missing/invalid."""
    raw = _hdr(headers, "date").strip()
    try:
        dt = email.utils.parsedate_to_datetime(raw) if raw else None
    except (TypeError, ValueError, OverflowError):
        return None
    if dt is None:
        return None
    return int((dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).astimezone(timezone.utc).timestamp())


def classify_http_error(platform: PlatformKind, resp: HttpApiResponse, *, secrets: Sequence[str] = ()) -> ForgeError:
    """Map CLI/HTTP failures onto the 5 ForgeError subclasses with conservative `sent` tri-state."""
    clean = lambda msg: redact_secrets(msg, secrets)  # noqa: E731
    if resp.cli_not_found:
        return ForgeError(clean(f"{platform} CLI executable not found on PATH"), code="cli_not_found", retryable=False)
    if resp.timed_out:
        return ForgeNetworkError(clean(f"{platform} CLI timed out: {resp.stderr.strip()}"), sent=None)

    stderr = resp.stderr or ""
    if isinstance(resp.body_json, dict):
        body_msg = str(resp.body_json.get("message") or resp.body_json.get("error") or resp.body_json.get("error_description") or "")
    else:
        body_msg = resp.body_text.strip()[:200]
    combined = f"{body_msg} {stderr}".strip()

    if resp.status is None:
        if (platform == "github" and resp.returncode == 4) or _LOCAL_UNAUTH_RE.search(stderr):
            return ForgeAuthError(clean(f"{platform} CLI unauthenticated (rc={resp.returncode}): {stderr.strip()}"))
        if _PRE_SEND_TRANSPORT_RE.search(stderr):
            return ForgeNetworkError(clean(f"{platform} pre-send connection error: {stderr.strip()}"), sent=False)
        if _POST_SEND_READ_RE.search(stderr):
            return ForgeNetworkError(clean(f"{platform} post-send read timeout: {stderr.strip()}"), sent=True)
        return ForgeNetworkError(clean(f"{platform} transport error (delivery unknown): {stderr.strip()}"), sent=None)

    st = resp.status
    if st == 401:
        return ForgeAuthError(clean(f"{platform} HTTP 401 Unauthorized: {combined}"))
    if st == 429:
        ra = _hdr(resp.headers, "retry-after").strip()
        return ForgeRateLimitError(clean(f"{platform} HTTP 429 Rate Limited (retry_after={ra!r}): {combined}"), sent=False)
    if st == 403:
        rl_rem = _hdr(resp.headers, "x-ratelimit-remaining").strip() or _hdr(resp.headers, "ratelimit-remaining").strip()
        ra = _hdr(resp.headers, "retry-after").strip()
        if ra or rl_rem == "0" or _RATE_LIMIT_MSG_RE.search(combined):
            return ForgeRateLimitError(clean(f"{platform} HTTP 403 Rate Limit (remaining={rl_rem!r}, retry_after={ra!r}): {combined}"), sent=False)
        return ForgeAuthError(clean(f"{platform} HTTP 403 Forbidden: {combined}"))
    if st == 404:
        return ForgeNotFoundError(clean(f"{platform} HTTP 404 Not Found: {combined}"))
    if st in (405, 406, 409, 422):
        return ForgeConflictError(clean(f"{platform} HTTP {st} Conflict/Rejected: {combined}"))
    if 500 <= st <= 599:
        return ForgeNetworkError(clean(f"{platform} HTTP {st} Server Error (delivery unknown): {combined}"), sent=None)
    return ForgeError(clean(f"{platform} HTTP {st}: {combined}"), code=f"http_{st}", retryable=False)


def validate_write_json_response(
    platform: PlatformKind, resp: HttpApiResponse, *,
    required_keys: Sequence[str] = (), allow_empty_204: bool = False, secrets: Sequence[str] = (),
) -> dict[str, Any] | None:
    """Validate 2xx write response (R2 B6): truncated/missing-key 2xx or non-zero exit -> ForgeNetworkError(sent=True)."""
    if resp.status is None or not (200 <= resp.status < 300):
        raise classify_http_error(platform, resp, secrets=secrets)
    if resp.returncode != 0:
        raise ForgeNetworkError(redact_secrets(f"{platform} write got HTTP {resp.status} but CLI exited {resp.returncode}: {resp.stderr.strip()}", secrets), sent=True)
    if allow_empty_204 and resp.status == 204:
        return None
    if not isinstance(resp.body_json, dict):
        raise ForgeNetworkError(redact_secrets(f"{platform} write HTTP {resp.status} returned empty or non-object JSON body (delivery uncertain)", secrets), sent=True)
    missing = [k for k in required_keys if resp.body_json.get(k) is None]
    if missing:
        raise ForgeNetworkError(redact_secrets(f"{platform} write HTTP {resp.status} response missing required keys {missing} (delivery uncertain)", secrets), sent=True)
    return resp.body_json


def _split_outside(text: str, delimiter: str) -> list[str]:
    parts, buf = [], []
    in_angle = in_quote = escaped = False
    for ch in text:
        if escaped:
            escaped = False
        elif in_quote:
            escaped = ch == "\\"
            in_quote = ch != '"'
        elif ch == "<" and not in_angle:
            in_angle = True
        elif ch == ">" and in_angle:
            in_angle = False
        elif ch == '"' and not in_angle:
            in_quote = True
        elif ch == delimiter and not in_angle:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    parts.append("".join(buf))
    return parts


def _parse_link_next_url(link_header: str) -> str | None:
    for raw_entry in _split_outside(link_header, ",") if link_header.strip() else ():
        entry = raw_entry.strip()
        if not entry:
            continue
        segments = _split_outside(entry, ";")
        target = segments[0].strip()
        is_next = False
        for raw_param in segments[1:]:
            if "=" not in raw_param:
                continue
            pname, pval = raw_param.split("=", 1)
            if pname.strip().lower() == "rel":
                val = pval.strip()
                if (val.startswith('"') != val.endswith('"')) or val == '"':
                    raise ForgeError(f"malformed Link rel parameter: {redact_secrets(entry)!r}", code="pagination_malformed_link", retryable=False)
                if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
                    val = val[1:-1]
                if "next" in val.lower().split():
                    is_next = True
                    break
        if not is_next and not _REL_NEXT_HINT_RE.search(entry):
            continue
        if not (target.startswith("<") and target.endswith(">")):
            raise ForgeError(f"malformed pagination Link header for rel=next: {redact_secrets(entry)!r}", code="pagination_malformed_link", retryable=False)
        url = target[1:-1].strip()
        if not url or "<" in url or ">" in url or any(ch.isspace() for ch in url):
            raise ForgeError(f"malformed pagination Link URL for rel=next: {redact_secrets(entry)!r}", code="pagination_malformed_link", retryable=False)
        return url
    return None


_CURSOR_PAGINATION_KEYS: frozenset[str] = frozenset({
    "cursor", "after", "before", "since_id", "id_after", "id_before", "pagination_key",
})
_GITLAB_DEFAULT_PAGE_QUERY_KEYS: frozenset[str] = frozenset({
    "order_by", "sort", "pagination", "id",
})


def _parse_paginated_endpoint(
    platform: PlatformKind, endpoint: str,
) -> tuple[str, tuple[str, str, str] | None, dict[str, tuple[str, ...]], int | None, bool, bool]:
    """Parse relative API endpoint into `(norm_path, github_repo_tail, fixed_query_map, page_num, page_invalid, has_cursor)`."""
    raw = endpoint.strip()
    if "://" in raw:
        parsed = urlparse(raw)
        path = parsed.path.strip("/")
        query = parsed.query
    else:
        path_raw, _, query = raw.partition("?")
        path = path_raw.strip("/")
    prefix = "api/v3/" if platform == "github" else "api/v4/"
    if path.startswith(prefix):
        path = path[len(prefix):]
    gh_repo_tail: tuple[str, str, str] | None = None
    if platform == "github":
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 4 and parts[0] == "repos":
            slug = extract_repo_slug_from_endpoint("github", endpoint)
            gh_repo_tail = ("repos", (slug if slug is not None else f"{parts[1]}/{parts[2]}").lower(), "/".join(parts[3:]))
        elif len(parts) >= 3 and parts[0] == "repositories" and parts[1].isascii() and parts[1].isdigit():
            gh_repo_tail = ("repositories", parts[1], "/".join(parts[2:]))
    qsl = parse_qsl(query, keep_blank_values=True)
    fixed_buckets: dict[str, list[str]] = {}
    page_vals: list[str] = []
    has_cursor = False
    page_invalid = False
    for k, v in qsl:
        if k == "page":
            page_vals.append(v)
        elif k in _CURSOR_PAGINATION_KEYS:
            if v.strip():
                has_cursor = True
            else:
                page_invalid = True
        else:
            fixed_buckets.setdefault(k, []).append(v)
    fixed_map = {k: tuple(sorted(vs)) for k, vs in fixed_buckets.items()}
    page_num: int | None = None
    if len(page_vals) > 1:
        page_invalid = True
    elif len(page_vals) == 1:
        pv = page_vals[0].strip()
        if pv.isascii() and pv.isdigit() and int(pv) >= 1:
            page_num = int(pv)
        else:
            page_invalid = True
    return path, gh_repo_tail, fixed_map, page_num, page_invalid, has_cursor


def validate_cached_pagination_step(
    platform: PlatformKind,
    prev_ep: str,
    next_ep: str,
    *,
    page_index: int,
    verified_github_repo_id: str | None = None,
) -> None:
    """Validate that a next-page URL emitted by a cached page preserves path, fixed query params, and numeric page continuity."""
    p_path, p_gh, p_fixed, p_page, p_bad, p_cursor = _parse_paginated_endpoint(platform, prev_ep)
    n_path, n_gh, n_fixed, n_page, n_bad, n_cursor = _parse_paginated_endpoint(platform, next_ep)

    path_ok = n_path == p_path
    if not path_ok and platform == "github" and p_gh is not None and n_gh is not None:
        if page_index == 2 and p_gh[0] == "repos" and n_gh[0] == "repositories" and p_gh[2] == n_gh[2]:
            path_ok = verified_github_repo_id is not None and n_gh[1] == verified_github_repo_id
        elif p_gh[0] == n_gh[0] and p_gh[1] == n_gh[1] and p_gh[2] == n_gh[2]:
            path_ok = True
    if not path_ok:
        raise ForgeError(
            f"cached pagination path mismatch: {p_path!r} -> {n_path!r}",
            code="etag_pagination_mismatch",
            retryable=False,
        )

    if platform == "gitlab" and page_index == 2:
        for k, vals in p_fixed.items():
            if n_fixed.get(k) != vals:
                raise ForgeError(
                    f"cached pagination query mismatch on {k!r}",
                    code="etag_pagination_mismatch",
                    retryable=False,
                )
        extra_keys = set(n_fixed) - set(p_fixed)
        if not extra_keys.issubset(_GITLAB_DEFAULT_PAGE_QUERY_KEYS):
            raise ForgeError(
                f"cached pagination injected unexpected query keys: {sorted(extra_keys)}",
                code="etag_pagination_mismatch",
                retryable=False,
            )
    elif n_fixed != p_fixed:
        raise ForgeError(
            "cached pagination fixed query parameters changed",
            code="etag_pagination_mismatch",
            retryable=False,
        )

    if p_bad or n_bad:
        raise ForgeError(
            "cached pagination encountered invalid numeric page parameter",
            code="etag_pagination_mismatch",
            retryable=False,
        )
    if (p_page is not None and p_cursor) or (n_page is not None and n_cursor):
        raise ForgeError(
            "cached pagination mixed numeric page and cursor parameters",
            code="etag_pagination_mismatch",
            retryable=False,
        )
    is_cursor_step = (p_cursor and n_cursor) or (
        page_index == 2 and p_page is None and not p_cursor and n_cursor and n_page is None
    )
    if not is_cursor_step:
        prev_num = p_page if p_page is not None else (1 if page_index == 2 else None)
        if prev_num is None or n_page is None or n_page != prev_num + 1:
            raise ForgeError(
                f"cached pagination page number discontinuity: {prev_num!r} -> {n_page!r}",
                code="etag_pagination_mismatch",
                retryable=False,
            )


def _canonical_endpoint_key(endpoint: str) -> str:
    path, _, query = endpoint.partition("?")
    clean_path = path.strip("/")
    return f"{clean_path}?{query}" if query else clean_path


def extract_next_page_path(
    platform: PlatformKind, headers: Mapping[str, str], expected_api_host: str, current_endpoint: str, *,
    expected_scheme: str = "https", seen_endpoints: set[str] | None = None,
) -> str | None:
    """Extract next relative API path with strict Link validation, origin check, and loop guard."""
    next_url = _parse_link_next_url(_hdr(headers, "link"))
    next_ep: str | None = None
    if next_url is not None:
        try:
            parsed = urlparse(next_url)
            exp = urlparse(f"{expected_scheme}://{expected_api_host}")
            dports = {"https": 443, "http": 80}
            exp_port = exp.port if exp.port is not None else dports.get(expected_scheme.lower())
            act_port = parsed.port if parsed.port is not None else dports.get(parsed.scheme.lower())
        except ValueError as exc:
            raise ForgeError(f"malformed pagination Link URL: {redact_secrets(next_url)!r}", code="pagination_malformed_link", retryable=False) from exc
        if not parsed.scheme or not parsed.hostname:
            raise ForgeError(f"malformed pagination Link URL: {redact_secrets(next_url)!r}", code="pagination_malformed_link", retryable=False)
        if (parsed.scheme.lower() != expected_scheme.lower() or parsed.hostname.lower() != (exp.hostname or "").lower()
                or act_port != exp_port or parsed.username is not None or parsed.password is not None):
            raise ForgeError(f"pagination Link origin mismatch: expected {expected_scheme}://{expected_api_host}, got {redact_secrets(next_url)!r}", code="pagination_host_mismatch", retryable=False)
        path = parsed.path.lstrip("/")
        prefix = "api/v3/" if platform == "github" else "api/v4/"
        if path.startswith(prefix):
            path = path[len(prefix) :]
        next_ep = f"{path}?{parsed.query}" if parsed.query else path
    elif platform == "gitlab":
        x_next = _hdr(headers, "x-next-page").strip()
        if x_next:
            if not x_next.isascii() or not x_next.isdigit() or int(x_next) <= 0:
                raise ForgeError(f"malformed GitLab X-Next-Page header: {x_next!r}", code="pagination_error", retryable=False)
            base, _, query = current_endpoint.partition("?")
            parts = [p for p in query.split("&") if p and not p.startswith("page=")] + [f"page={x_next}"]
            next_ep = f"{base}?{'&'.join(parts)}"

    if next_ep is not None and seen_endpoints is not None:
        canon_next = _canonical_endpoint_key(next_ep)
        if canon_next in seen_endpoints or any(_canonical_endpoint_key(ep) == canon_next for ep in seen_endpoints):
            raise ForgeError(f"pagination loop detected on {redact_secrets(next_ep)!r}", code="pagination_loop", retryable=False)
        seen_endpoints.add(canon_next)
    return next_ep


def paginate_json_list(
    fetch_page: Callable[[str], HttpApiResponse], *, platform: PlatformKind, endpoint: str,
    expected_api_host: str, expected_scheme: str = "https", max_pages: int = DEFAULT_MAX_PAGES, secrets: Sequence[str] = (),
) -> list[Any]:
    """Fetch all pages of a JSON list endpoint via single-page `-i` calls; fail whole call on any error."""
    if max_pages < 1:
        raise ValueError(f"max_pages must be >= 1, got {max_pages}")
    seen: set[str] = {_canonical_endpoint_key(endpoint)}
    items: list[Any] = []
    current = endpoint
    for page_idx in range(1, max_pages + 1):
        resp = fetch_page(current)
        if resp.status is None or not (200 <= resp.status < 300):
            raise classify_http_error(platform, resp, secrets=secrets)
        if resp.returncode != 0:
            raise ForgeNetworkError(redact_secrets(f"{platform} paginated GET HTTP {resp.status} exited {resp.returncode}: {resp.stderr.strip()}", secrets), sent=True)
        if not isinstance(resp.body_json, list):
            raise ForgeNetworkError(redact_secrets(f"{platform} paginated GET HTTP {resp.status} returned truncated or non-list JSON on page {page_idx}", secrets), sent=True)
        items.extend(resp.body_json)
        next_ep = extract_next_page_path(platform, resp.headers, expected_api_host, current, expected_scheme=expected_scheme, seen_endpoints=seen)
        if next_ep is None:
            return items
        if page_idx >= max_pages:
            raise ForgeError(f"{platform} pagination exceeded max_pages={max_pages} at {redact_secrets(next_ep)!r}", code="pagination_limit", retryable=False)
        current = next_ep
    return items


def _decode(data: bytes | str | None) -> str:
    return data.decode("utf-8", errors="replace") if isinstance(data, bytes) else str(data or "")


def _is_ghe_cloud_host(host: str) -> bool:
    low = host.lower()
    return low.endswith(".ghe.com") and bool(low[:-8]) and not low[:-8].endswith(".")

def _normalize_github_cli_host(host: str) -> str:
    clean = host.strip()
    low = clean.lower()
    if low == "api.github.com":
        return "github.com"
    return clean[4:] if (low.startswith("api.") and _is_ghe_cloud_host(clean[4:])) else clean

def _is_retryable_readonly_get_response(platform: PlatformKind, resp: HttpApiResponse) -> bool:
    """Return True iff `resp` represents a retryable transient failure for a pure read-only GET."""
    if resp.status in _RETRYABLE_GET_STATUSES:
        return True
    if resp.status is not None or resp.cli_not_found or resp.timed_out:
        return False
    stderr = resp.stderr or ""
    if (platform == "github" and resp.returncode == 4) or _LOCAL_UNAUTH_RE.search(stderr):
        return False
    if _PRE_SEND_TRANSPORT_RE.search(stderr) or _POST_SEND_READ_RE.search(stderr):
        return False
    return bool(_TRANSIENT_CONNECTION_DROP_RE.search(stderr))


def run_readonly_bounded(
    items: Sequence[_T],
    fn: Callable[[_T], _R],
    *,
    max_workers: int = READONLY_MAX_WORKERS,
    enabled: bool = True,
) -> list[_R]:
    """Run independent read-only tasks with bounded concurrency, ContextVar anti-reentrancy, and index-order replay."""
    item_list = list(items)
    if not item_list:
        return []
    workers = min(max(1, int(max_workers)), READONLY_MAX_WORKERS, len(item_list))
    in_worker = _IN_READONLY_WORKER.get()
    holds_slot = _HOLDS_READONLY_SLOT.get()
    if not enabled or workers < 2 or in_worker:
        if holds_slot:
            return [fn(item) for item in item_list]
        serial_results: list[_R] = []
        for item in item_list:
            _READONLY_GLOBAL_SLOTS.acquire()
            slot_tok = _HOLDS_READONLY_SLOT.set(True)
            try:
                serial_results.append(fn(item))
            finally:
                still_held = _HOLDS_READONLY_SLOT.get()
                _HOLDS_READONLY_SLOT.reset(slot_tok)
                if still_held:
                    _READONLY_GLOBAL_SLOTS.release()
        return serial_results

    def _run_in_worker(ctx: contextvars.Context, item: _T) -> tuple[bool, Any]:
        def _invoke() -> tuple[bool, Any]:
            with _READONLY_GLOBAL_SLOTS:
                slot_tok = _HOLDS_READONLY_SLOT.set(True)
                worker_tok = _IN_READONLY_WORKER.set(True)
                try:
                    return True, fn(item)
                except Exception as exc:
                    return False, exc
                finally:
                    _IN_READONLY_WORKER.reset(worker_tok)
                    _HOLDS_READONLY_SLOT.reset(slot_tok)

        return ctx.run(_invoke)

    def _execute_pool() -> list[tuple[bool, Any]]:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_run_in_worker, contextvars.copy_context(), item) for item in item_list]
            return [fut.result() for fut in futures]

    if holds_slot:
        slot_tok = _HOLDS_READONLY_SLOT.set(False)
        _READONLY_GLOBAL_SLOTS.release()
        try:
            outcomes = _execute_pool()
        finally:
            _READONLY_GLOBAL_SLOTS.acquire()
            _HOLDS_READONLY_SLOT.reset(slot_tok)
    else:
        outcomes = _execute_pool()

    results: list[_R] = []
    for ok, value in outcomes:
        if not ok:
            raise value
        results.append(value)
    return results


class CliHttpClient:
    """Thin `gh api -i` / `glab api -i` runner with UTF-8 stdin payloads and memory-pinned tokens."""

    def __init__(
        self,
        platform: PlatformKind,
        host: str,
        *,
        pinned_token: str | None = None,
        timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
        runner: SubprocessRunner | None = None,
        base_env: Mapping[str, str] | None = None,
        scheme: str = "https",
        retry_sleep: Callable[[float], None] | None = None,
    ) -> None:
        self.platform: PlatformKind = platform
        self.host = _normalize_github_cli_host(host) if platform == "github" else host.strip()
        if not self.host:
            raise ValueError("host must be non-empty")
        self.pinned_token, self.timeout, self._runner, self._base_env, self.scheme = pinned_token, float(timeout), (runner or subprocess.run), (dict(base_env) if base_env is not None else None), scheme
        self._retry_sleep: Callable[[float], None] = retry_sleep if retry_sleep is not None else time.sleep
        self._cli_token_lock = threading.Lock()
        self._cli_token_resolved: bool = False
        self._cli_token_cached: str | None = None
        self._verified_repo_id_lock = threading.Lock()
        self._verified_github_repo_ids: dict[str, str] = {}

    @property
    def expected_api_host(self) -> str:
        if self.platform != "github":
            return self.host
        host_low = self.host.lower()
        return "api.github.com" if host_low == "github.com" else (f"api.{host_low}" if _is_ghe_cloud_host(host_low) else self.host)

    @staticmethod
    def resolve_pinned_token(platform: PlatformKind, host: str, *, runner: SubprocessRunner | None = None, env: Mapping[str, str] | None = None, timeout: float = 10.0) -> str | None:
        """Read local env or local CLI config token (zero network calls) for memory pinning (B7)."""
        src_env = env if env is not None else os.environ
        clean_host = _normalize_github_cli_host(host) if platform == "github" else host.strip()
        lookup_env = {**src_env, "NO_COLOR": "1"}
        if platform == "github":
            if clean_host.lower() == "github.com":
                keys = ("GH_TOKEN", "GITHUB_TOKEN")
            else:
                keys = ("GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
                lookup_env.pop("GH_TOKEN", None)
                lookup_env.pop("GITHUB_TOKEN", None)
            cmd = ["gh", "auth", "token", "--hostname", clean_host]
        else:
            keys, cmd = ("GITLAB_TOKEN", "GITLAB_ACCESS_TOKEN"), ["glab", "config", "get", "token", "--host", clean_host]
        for key in keys:
            if val := (src_env.get(key) or "").strip():
                return val
        try:
            proc = (runner or subprocess.run)(cmd, capture_output=True, timeout=timeout, env=lookup_env, check=False)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return None
        token = _decode(proc.stdout).strip() if proc.returncode == 0 else ""
        return token if (token and token.lower() not in {"null", "none"}) else None

    def _resolve_token_snapshot(self, pinned_token_override: Any = _USE_CLIENT_TOKEN) -> str | None:
        if pinned_token_override is _USE_CLIENT_TOKEN:
            return self.pinned_token
        if callable(pinned_token_override):
            return pinned_token_override()
        return pinned_token_override

    def _secrets(self, pinned_token_override: Any = _USE_CLIENT_TOKEN) -> tuple[str, ...]:
        token = self._resolve_token_snapshot(pinned_token_override)
        return (token,) if token else ()

    def _build_env(self, *, token: Any = _USE_CLIENT_TOKEN) -> dict[str, str]:
        env = dict(self._base_env) if self._base_env is not None else dict(os.environ)
        env["NO_COLOR"] = "1"
        resolved_token = self._resolve_token_snapshot(token)
        if self.platform == "github":
            host_low = self.host.lower()
            if host_low == "github.com":
                if resolved_token:
                    env["GH_TOKEN"] = resolved_token
                    env.pop("GITHUB_TOKEN", None)
            elif _is_ghe_cloud_host(host_low):
                env.pop("GITHUB_TOKEN", None)
                if resolved_token:
                    env["GH_TOKEN"] = resolved_token
                else:
                    env.pop("GH_TOKEN", None)
            elif resolved_token:
                env["GH_ENTERPRISE_TOKEN"] = resolved_token
                env.pop("GITHUB_ENTERPRISE_TOKEN", None)
        elif resolved_token:
            env["GITLAB_TOKEN"] = resolved_token
        return env

    def _execute_once(
        self,
        cmd: list[str],
        *,
        exe: str,
        input_bytes: bytes | None,
        eff_timeout: float,
        pinned_token_override: Any = _USE_CLIENT_TOKEN,
    ) -> HttpApiResponse:
        token = self._resolve_token_snapshot(pinned_token_override)
        secrets = (token,) if token else ()
        try:
            proc = self._runner(cmd, input=input_bytes, capture_output=True, timeout=eff_timeout, env=self._build_env(token=token), check=False)
        except FileNotFoundError:
            return HttpApiResponse(None, {}, "", None, 127, f"{exe}: command not found", cli_not_found=True)
        except subprocess.TimeoutExpired as exc:
            msg = _decode(exc.stderr).strip() or f"timed out after {eff_timeout}s"
            return HttpApiResponse(None, {}, "", None, -1, redact_secrets(msg, secrets), timed_out=True)
        status, resp_headers, raw_body_bytes, body_text = parse_include_stdout_bytes(proc.stdout)
        return HttpApiResponse(
            status,
            resp_headers,
            body_text,
            parse_json_safe(body_text),
            int(proc.returncode),
            redact_secrets(_decode(proc.stderr), secrets),
            raw_body_bytes=raw_body_bytes,
        )

    def _resolve_env_token_only(self) -> str | None:
        src_env = self._base_env if self._base_env is not None else os.environ
        if self.platform == "github":
            keys = ("GH_TOKEN", "GITHUB_TOKEN") if self.host.lower() == "github.com" else ("GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
        else:
            keys = ("GITLAB_TOKEN", "GITLAB_ACCESS_TOKEN")
        for key in keys:
            val = (src_env.get(key) or "").strip()
            if val:
                return val
        return None

    def _resolve_cache_identity_fingerprint(self, pinned_token_override: Any = _USE_CLIENT_TOKEN) -> str | None:
        token = self._resolve_token_snapshot(pinned_token_override)
        if not token:
            token = self._resolve_env_token_only()
        if not token:
            with self._cli_token_lock:
                if not self._cli_token_resolved:
                    self._cli_token_cached = self.resolve_pinned_token(
                        self.platform,
                        self.host,
                        runner=self._runner,
                        env=self._base_env,
                        timeout=min(self.timeout, 10.0),
                    )
                    self._cli_token_resolved = True
                token = self._cli_token_cached
        return compute_identity_fingerprint(token)

    def _resolve_etag_cache_target(
        self,
        endpoint: str,
        *,
        pinned_token_override: Any = _USE_CLIENT_TOKEN,
    ) -> tuple[ReadonlyEtagCacheScope, str] | None:
        scope = current_etag_cache_scope()
        if scope is None:
            return None
        identity = self._resolve_cache_identity_fingerprint(pinned_token_override)
        if not identity:
            return None
        url = canonicalize_full_url(self.platform, self.scheme, self.expected_api_host, endpoint)
        return self._disk_target(scope, endpoint, identity, url)

    def _disk_target(
        self, scope: ReadonlyEtagCacheScope, endpoint: str, identity_fp: str, canon_url: str,
    ) -> tuple[ReadonlyEtagCacheScope, str] | None:
        repo_slug = extract_repo_slug_from_endpoint(self.platform, endpoint)
        if repo_slug is None:
            return None
        cache_key = build_etag_cache_key(
            platform=self.platform,
            normalized_host=self.host,
            identity_fingerprint=identity_fp,
            repo_slug=repo_slug,
            canonical_full_url=canon_url,
        )
        return scope, cache_key

    def _entry_is_full_tail_page(self, endpoint: str, entry: CachedHttpEntry) -> bool:
        """Return True iff `entry` is a cached terminal page at/above page capacity (must skip If-None-Match)."""
        if entry.list_len is None:
            return False
        eff_per_page = extract_effective_per_page(self.platform, endpoint)
        if entry.list_len < eff_per_page:
            return False
        link_val = entry.headers_subset.get("link", "")
        if link_val:
            try:
                if _parse_link_next_url(link_val) is not None:
                    return False
            except ForgeError:
                return True
        if self.platform == "gitlab" and entry.headers_subset.get("x-next-page", "").strip():
            return False
        return True

    def _run_raw_request(
        self,
        method_upper: str,
        endpoint: str,
        *,
        readonly_request: bool = False,
        json_body: Any | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
        before_retry: Callable[[], Any] | None = None,
        pinned_token_override: Any = _USE_CLIENT_TOKEN,
    ) -> HttpApiResponse:
        exe = "gh" if self.platform == "github" else "glab"
        cmd = [exe, "api", "-i", "--hostname", self.host, "-X", method_upper]
        req_headers = dict(headers or {})
        if json_body is not None and not any(k.lower() == "content-type" for k in req_headers):
            req_headers["Content-Type"] = "application/json"
        for k, v in req_headers.items():
            cmd.extend(["-H", f"{k}: {v}"])
        input_bytes = json.dumps(json_body, ensure_ascii=False).encode("utf-8") if json_body is not None else None
        if input_bytes is not None:
            cmd.extend(["--input", "-"])
        cmd.append(endpoint)
        eff_timeout = self.timeout if timeout is None else float(timeout)
        can_retry = (
            (method_upper == "GET" and json_body is None)
            or (readonly_request and method_upper == "POST" and endpoint == "graphql")
        )
        max_attempts = (len(READONLY_GET_RETRY_DELAYS) + 1) if can_retry else 1
        resp = self._execute_once(
            cmd, exe=exe, input_bytes=input_bytes, eff_timeout=eff_timeout,
            pinned_token_override=pinned_token_override,
        )
        for retry_idx in range(max_attempts - 1):
            if not _is_retryable_readonly_get_response(self.platform, resp):
                return resp
            self._retry_sleep(READONLY_GET_RETRY_DELAYS[retry_idx])
            if before_retry is not None:
                before_retry()
            resp = self._execute_once(
                cmd, exe=exe, input_bytes=input_bytes, eff_timeout=eff_timeout,
                pinned_token_override=pinned_token_override,
            )
        return resp

    def _update_cache_from_response(
        self,
        scope: ReadonlyEtagCacheScope,
        cache_key: str,
        resp: HttpApiResponse,
    ) -> None:
        if resp.timed_out or resp.cli_not_found or resp.status != 200 or resp.returncode != 0:
            return
        resp_etag = _hdr(resp.headers, "etag").strip()
        if not resp_etag or resp.body_json is None:
            scope.evict(cache_key)
            return
        raw_bytes = resp.raw_body_bytes if resp.raw_body_bytes is not None else resp.body_text.encode("utf-8")
        list_len = len(resp.body_json) if isinstance(resp.body_json, list) else None
        scope.put(
            cache_key,
            CachedHttpEntry(
                etag=resp_etag,
                raw_bytes=raw_bytes,
                headers_subset=extract_headers_subset(resp.headers),
                list_len=list_len,
            ),
        )

    def verified_github_repo_id_for_endpoint(self, endpoint: str) -> str | None:
        if self.platform != "github":
            return None
        _, gh_tail, _, _, _, _ = _parse_paginated_endpoint("github", endpoint)
        if gh_tail is None or gh_tail[0] != "repos":
            return None
        with self._verified_repo_id_lock:
            return self._verified_github_repo_ids.get(gh_tail[1])

    def _record_verified_github_repo_id(self, endpoint: str, resp: HttpApiResponse) -> None:
        if (
            self.platform != "github"
            or resp.from_etag_cache
            or resp.timed_out
            or resp.cli_not_found
            or resp.status != 200
            or resp.returncode != 0
        ):
            return
        norm_path, p_gh, _, _, _, _ = _parse_paginated_endpoint("github", endpoint)
        parts = [p for p in norm_path.split("/") if p]
        if len(parts) == 3 and parts[0] == "repos" and isinstance(resp.body_json, Mapping):
            raw_id = resp.body_json.get("id")
            slug = extract_repo_slug_from_endpoint("github", endpoint)
            req_slug = (slug if slug is not None else f"{parts[1]}/{parts[2]}").lower()
            full_name = str(resp.body_json.get("full_name") or "").strip().lower()
            if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0 and full_name == req_slug:
                with self._verified_repo_id_lock:
                    self._verified_github_repo_ids[req_slug] = str(raw_id)
            return
        if resp.body_json is None or p_gh is None or p_gh[0] != "repos" or not _hdr(resp.headers, "link"):
            return
        try:
            next_ep = extract_next_page_path(
                "github", resp.headers, self.expected_api_host, endpoint, expected_scheme=self.scheme
            )
        except ForgeError:
            return
        if not next_ep:
            return
        _, n_gh, _, _, _, _ = _parse_paginated_endpoint("github", next_ep)
        if n_gh is not None and n_gh[0] == "repositories" and p_gh[2] == n_gh[2]:
            with self._verified_repo_id_lock:
                self._verified_github_repo_ids[p_gh[1]] = n_gh[1]

    def request(
        self, method: str, endpoint: str, *, json_body: Any | None = None,
        headers: Mapping[str, str] | None = None, timeout: float | None = None,
        before_retry: Callable[[], Any] | None = None,
        pinned_token_override: Any = _USE_CLIENT_TOKEN,
        skip_if_none_match: bool = False, refresh_dedup: bool = False,
        readonly_request: bool = False,
        expected_json_type: type[Any] | tuple[type[Any], ...] | None = None,
    ) -> HttpApiResponse:
        method = method.upper()
        scope = current_etag_cache_scope()
        is_write = method != "GET" and not readonly_request
        if scope is None or method != "GET" or json_body is not None or any(
            k.lower() in {"if-none-match", "if-modified-since"} for k in headers or {}
        ):
            def send() -> HttpApiResponse:
                return self._run_raw_request(
                    method, endpoint, readonly_request=readonly_request, json_body=json_body, headers=dict(headers or {}), timeout=timeout,
                    before_retry=before_retry, pinned_token_override=pinned_token_override,
                )

            if scope and is_write:
                scope.clear_dedup()
                try:
                    return send()
                finally:
                    scope.clear_dedup()
            resp = send()
            if method == "GET":
                self._record_verified_github_repo_id(endpoint, resp)
            return resp

        identity = self._resolve_cache_identity_fingerprint(pinned_token_override)
        url = canonicalize_full_url(self.platform, self.scheme, self.expected_api_host, endpoint)
        target = self._disk_target(scope, endpoint, identity, url) if identity and url else None

        def fetch() -> HttpApiResponse:
            return self._get_with_etag(
                endpoint, target, dict(headers or {}), timeout, before_retry, pinned_token_override,
                skip_if_none_match, expected_json_type,
            )

        if not identity or not url or (skip_if_none_match and not refresh_dedup):
            return fetch()
        key = (self.platform, self.host, identity, url)
        hit, event = scope.acquire_get(key, refresh_dedup, timeout or self.timeout)
        if hit is not None:
            resp = HttpApiResponse(
                200, dict(hit.headers_items), hit.raw_body_text, parse_json_safe(hit.raw_body_text),
                0, "", raw_body_bytes=hit.raw_body_bytes, from_etag_cache=hit.from_etag_cache,
                etag_cache_key=hit.cache_key if hit.from_etag_cache else None,
            )
            self._record_verified_github_repo_id(endpoint, resp)
            return resp
        if event is None:
            return fetch()
        entry = None
        try:
            resp = fetch()
            if resp.status == 200 and not resp.returncode and not resp.timed_out and not resp.cli_not_found:
                entry = _InCommandGetMemoEntry(
                    resp.raw_body_bytes, resp.body_text, tuple(resp.headers.items()),
                    target[1] if target else None, resp.from_etag_cache,
                )
            return resp
        finally:
            scope.finish_get(key, event, entry)

    def _get_with_etag(
        self, endpoint: str, cache_target: tuple[ReadonlyEtagCacheScope, str] | None,
        req_headers: dict[str, str], timeout: float | None, before_retry: Callable[[], Any] | None,
        pinned_token_override: Any, skip_if_none_match: bool,
        expected_json_type: type[Any] | tuple[type[Any], ...] | None,
    ) -> HttpApiResponse:
        if cache_target is None:
            resp = self._run_raw_request(
                "GET", endpoint, json_body=None, headers=req_headers, timeout=timeout,
                before_retry=before_retry, pinned_token_override=pinned_token_override,
            )
            self._record_verified_github_repo_id(endpoint, resp)
            return resp

        scope, cache_key = cache_target
        cached = None if skip_if_none_match else scope.get(cache_key)
        send_headers = dict(req_headers)
        if cached is not None:
            send_headers["If-None-Match"] = cached.etag
        resp = self._run_raw_request(
            "GET",
            endpoint,
            json_body=None,
            headers=send_headers,
            timeout=timeout,
            before_retry=before_retry,
            pinned_token_override=pinned_token_override,
        )

        if cached is not None and not resp.timed_out and not resp.cli_not_found and resp.status == 304:
            restored_text: str | None = None
            restored_json: Any = None
            try:
                restored_text = cached.raw_bytes.decode("utf-8")
                restored_json = parse_json_safe(restored_text)
            except UnicodeDecodeError:
                restored_text = None
                restored_json = None
            json_valid = (
                restored_text is not None
                and restored_json is not None
                and (expected_json_type is None or isinstance(restored_json, expected_json_type))
            )
            if not json_valid:
                scope.evict(cache_key)
                fresh = self._run_raw_request(
                    "GET",
                    endpoint,
                    json_body=None,
                    headers=req_headers,
                    timeout=timeout,
                    before_retry=before_retry,
                    pinned_token_override=pinned_token_override,
                )
                self._record_verified_github_repo_id(endpoint, fresh)
                self._update_cache_from_response(scope, cache_key, fresh)
                return fresh
            assert restored_text is not None
            merged_headers = dict(cached.headers_subset)
            for k, v in resp.headers.items():
                if v:
                    merged_headers[k.lower()] = v
            new_etag = _hdr(resp.headers, "etag").strip()
            if new_etag and new_etag != cached.etag:
                scope.put(
                    cache_key,
                    CachedHttpEntry(
                        etag=new_etag,
                        raw_bytes=cached.raw_bytes,
                        headers_subset=extract_headers_subset(merged_headers),
                        list_len=cached.list_len,
                    ),
                )
            return HttpApiResponse(
                status=200,
                headers=merged_headers,
                body_text=restored_text,
                body_json=restored_json,
                returncode=0,
                stderr="",
                raw_body_bytes=cached.raw_bytes,
                from_etag_cache=True,
                etag_cache_key=cache_key,
            )

        self._record_verified_github_repo_id(endpoint, resp)
        self._update_cache_from_response(scope, cache_key, resp)
        return resp

    def get_json(
        self, endpoint: str, *, headers: Mapping[str, str] | None = None,
        timeout: float | None = None, pinned_token_override: Any = _USE_CLIENT_TOKEN,
        expected_status: int | None = None,
    ) -> Any:
        secrets = self._secrets(pinned_token_override)
        resp = self.request(
            "GET", endpoint, headers=headers, timeout=timeout,
            pinned_token_override=pinned_token_override,
        )
        if resp.status is None or not (200 <= resp.status < 300):
            raise classify_http_error(self.platform, resp, secrets=secrets)
        if expected_status is not None and resp.status != expected_status:
            raise ForgeNetworkError(f"{self.platform} GET HTTP {resp.status}, expected {expected_status}")
        if resp.returncode != 0:
            raise ForgeNetworkError(redact_secrets(f"{self.platform} GET HTTP {resp.status} exited {resp.returncode}: {resp.stderr.strip()}", secrets), sent=True)
        if resp.body_json is None:
            raise ForgeNetworkError(redact_secrets(f"{self.platform} GET HTTP {resp.status} returned empty or malformed JSON", secrets), sent=True)
        return resp.body_json

    def paginate_list(self, endpoint: str, *, headers: Mapping[str, str] | None = None, max_pages: int = DEFAULT_MAX_PAGES, timeout: float | None = None) -> list[Any]:
        scope = current_etag_cache_scope()
        if scope is None:
            return paginate_json_list(
                lambda ep: self.request("GET", ep, headers=headers, timeout=timeout),
                platform=self.platform, endpoint=endpoint, expected_api_host=self.expected_api_host,
                expected_scheme=self.scheme, max_pages=max_pages, secrets=self._secrets(),
            )
        touched_keys: list[str] = []
        used_cache = False
        prev_page_cached = False
        prev_ep: str | None = None
        page_index = 0

        def _fetch_page(ep: str) -> HttpApiResponse:
            nonlocal used_cache, prev_page_cached, prev_ep, page_index
            page_index += 1
            if page_index > 1 and prev_page_cached and prev_ep is not None:
                validate_cached_pagination_step(
                    self.platform,
                    prev_ep,
                    ep,
                    page_index=page_index,
                    verified_github_repo_id=self.verified_github_repo_id_for_endpoint(prev_ep),
                )
            skip_cond = False
            target = self._resolve_etag_cache_target(ep)
            if target is not None:
                _, ckey = target
                touched_keys.append(ckey)
                existing = scope.get(ckey)
                if existing is not None and self._entry_is_full_tail_page(ep, existing):
                    skip_cond = True
            resp = self.request(
                "GET", ep, headers=headers, timeout=timeout,
                skip_if_none_match=skip_cond, expected_json_type=list,
            )
            if resp.from_etag_cache:
                used_cache = True
            if page_index > 1 and prev_page_cached and resp.status == 200 and resp.returncode == 0 and isinstance(resp.body_json, list) and len(resp.body_json) == 0:
                raise ForgeError("cached pagination next link pointed to an empty trailing page", code="etag_pagination_mismatch", retryable=False)
            prev_page_cached = resp.from_etag_cache
            prev_ep = ep
            return resp

        try:
            return paginate_json_list(
                _fetch_page,
                platform=self.platform, endpoint=endpoint, expected_api_host=self.expected_api_host,
                expected_scheme=self.scheme, max_pages=max_pages, secrets=self._secrets(),
            )
        except ForgeError:
            if not used_cache:
                raise
            for ckey in dict.fromkeys(touched_keys):
                scope.evict(ckey)
            with bypass_etag_cache_scope():
                return paginate_json_list(
                    lambda ep: self.request("GET", ep, headers=headers, timeout=timeout),
                    platform=self.platform, endpoint=endpoint, expected_api_host=self.expected_api_host,
                    expected_scheme=self.scheme, max_pages=max_pages, secrets=self._secrets(),
                )

    def write_json(
        self, method: str, endpoint: str, *, json_body: Any | None = None,
        required_keys: Sequence[str] = (), allow_empty_204: bool = False,
        headers: Mapping[str, str] | None = None, timeout: float | None = None,
        pinned_token_override: Any = _USE_CLIENT_TOKEN,
    ) -> dict[str, Any] | None:
        secrets = self._secrets(pinned_token_override)
        resp = self.request(
            method, endpoint, json_body=json_body, headers=headers, timeout=timeout,
            pinned_token_override=pinned_token_override,
        )
        return validate_write_json_response(self.platform, resp, required_keys=required_keys, allow_empty_204=allow_empty_204, secrets=secrets)


def bind_head_time(client: CliHttpClient, verdict: PrCiVerdict, endpoint: str) -> PrCiVerdict:
    if verdict.disposition != "awaiting_first_report":
        return verdict
    try:
        raw = client.get_json(endpoint)
    except ForgeNotFoundError:
        return verdict
    gitlab = client.platform == "gitlab"
    if not isinstance(raw, Mapping) or raw.get("id" if gitlab else "sha") != verdict.head:
        return verdict
    if gitlab:
        stamp = raw.get("committed_date")
    else:
        commit = raw.get("commit")
        committer = commit.get("committer") if isinstance(commit, Mapping) else None
        stamp = committer.get("date") if isinstance(committer, Mapping) else None
    dt, initial = utc_timestamp(stamp), utc_timestamp(verdict.head_event_at)
    if dt and (not initial or dt > initial):
        return replace(verdict, head_event_at=stamp)
    return verdict


def _branch_or_missing(client: CliHttpClient, endpoint: str, sha_key: str) -> Any:
    try:
        return client.get_json(endpoint)
    except ForgeNotFoundError:
        project = endpoint.rsplit("/branches/", 1)[0]
        if sha_key == "id":
            project = project.removesuffix("/repository")
        metadata = client.get_json(project, expected_status=200)
        if not isinstance(metadata, Mapping):
            raise ForgeNetworkError(f"仓库 {project} 元数据无效")
        return None


def read_branch_head(client: CliHttpClient, endpoint: str, sha_key: str) -> str | None:
    try:
        raw = _branch_or_missing(client, endpoint, sha_key)
    except (ForgeNetworkError, ForgeRateLimitError) as exc:
        raise type(exc)(f"remote_query_failed: {endpoint} 查询失败：{exc}", sent=exc.sent, cause=exc) from exc
    except (ForgeNotFoundError, ForgeAuthError) as exc:
        raise ForgeAuthError(f"remote_query_failed: 无法确认仓库存在且可读：{exc}", cause=exc) from exc
    if raw is None:
        return None
    commit = raw.get("commit") if isinstance(raw, dict) else None
    sha = commit.get(sha_key) if isinstance(commit, dict) else None
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        raise ForgeNetworkError(f"remote_query_failed: 平台未返回有效的分支提交号：{endpoint}")
    return sha


def read_default_branch_head(
    client: CliHttpClient, project: str, branches: str, sha_key: str,
) -> str:
    raw = client.get_json(project)
    default = raw.get("default_branch") if isinstance(raw, dict) else None
    if not is_valid_git_branch_name(default):
        raise ForgeError(f"平台未返回有效的默认分支：{project}")
    sha = read_branch_head(client, f"{branches}/{quote(default, safe='')}", sha_key)
    if sha is None:
        raise ForgeNotFoundError(f"默认分支 {default!r} 不存在：{project}")
    return sha


def create_baseline_ref(
    client: CliHttpClient,
    endpoint: str,
    payload: dict[str, str],
    *,
    lookup: str,
    sha_key: str,
    response_field: str,
    expected: str,
    pinned_token_override: Any = _USE_CLIENT_TOKEN,
) -> BaselineBranchResult:
    ref = payload["ref"] if sha_key == "sha" else f"refs/heads/{expected}"
    try:
        raw = client.write_json(
            "POST", endpoint, json_body=payload, required_keys=(response_field,),
            pinned_token_override=pinned_token_override,
        )
        if raw is None or raw[response_field] != expected:
            raise ForgeNetworkError(f"创建基线分支返回的名称与 {expected!r} 不符", sent=True)
    except ForgeError as exc:
        ambiguous = isinstance(exc, ForgeNetworkError) and exc.sent is not False
        conflict = isinstance(exc, ForgeConflictError) or exc.code == "http_400"
        if not (ambiguous or conflict):
            raise
        try:
            sha = read_branch_head(client, lookup, sha_key)
        except ForgeError as read_exc:
            if not ambiguous:
                raise exc from read_exc
            raise ForgeError(
                f"基线分支创建结果未能回读：{read_exc}", code="branch_create_unknown", cause=exc
            ) from read_exc
        if sha is None:
            raise
        return BaselineBranchResult(ref, sha, ambiguous)
    return BaselineBranchResult(ref, payload["sha" if sha_key == "sha" else "ref"], True)


def is_loop_label(label: str) -> bool:
    """Return True iff `label` is managed by Loop (`loop` or `loop:*`)."""
    return label == "loop" or label.startswith("loop:")


def compute_loop_label_delta(current_labels: Sequence[str], desired_labels: Sequence[str]) -> tuple[list[str], list[str]]:
    """Compute deterministic `(to_add, to_remove)` restricted strictly to `loop` / `loop:*` labels."""
    cur = {lb for lb in current_labels if is_loop_label(lb)}
    des = {lb for lb in desired_labels if is_loop_label(lb)}
    return sorted(des - cur), sorted(cur - des)


def assert_authenticated_owner(authenticated_login: str, expected_owner: str | None) -> str:
    """B7: Enforce exact authenticated-user == configured owner before ANY remote write."""
    actual = authenticated_login.strip()
    if not actual:
        raise ForgeAuthError("无法从当前平台 CLI 登录态获取用户名，拒绝写入（B7）")
    if expected_owner is not None and expected_owner.strip() and actual != expected_owner.strip():
        raise ForgeAuthError(f"当前 CLI 登录账号 {actual!r} 与 Loop 负责人 {expected_owner.strip()!r} 不一致，拒绝写入（B7）")
    return actual


def validate_repo_slug(platform: PlatformKind, repo: str) -> str:
    """Validate repository slug (GitHub: exact 2 segments; GitLab: >= 2 segments; no traversal/whitespace)."""
    if not isinstance(repo, str) or not repo or "\\" in repo or repo.startswith("/") or repo.endswith("/") or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in repo):
        raise ValueError(f"invalid {platform} repository slug: {repo!r}")
    segments = repo.split("/")
    if any(not seg or seg in {".", ".."} or not _REPO_SEGMENT_RE.match(seg) for seg in segments):
        raise ValueError(f"invalid {platform} repository slug segments: {repo!r}")
    if (platform == "github" and len(segments) != 2) or (platform == "gitlab" and len(segments) < 2):
        raise ValueError(f"invalid {platform} repository slug segment count: {repo!r}")
    return repo
