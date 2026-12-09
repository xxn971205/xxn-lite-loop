"""Private-domain collection and generic internal-host detection for outbound redaction.

Outbound text is never URL-parsed here. URL parsing only happens on source text to learn
vocabulary hosts; outbound matching stays literal in `retro_redact._term_pattern`.
"""

from __future__ import annotations

import re
from typing import Any, Iterator
from urllib.parse import unquote

PUBLIC_DOMAINS: frozenset[str] = frozenset({
    "github.com", "gitlab.com", "bitbucket.org", "example.com", "example.org",
    "example.net", "localhost", "python.org", "pypi.org", "npmjs.org", "w3.org",
    "github.io", "gitlab.io",
})
_PUBLIC_SUFFIXES = tuple("." + d for d in PUBLIC_DOMAINS)
INTERNAL_SUFFIXES: tuple[str, ...] = (
    "local", "internal", "corp", "lan", "intra", "intranet", "office", "company", "private",
)

_ASCII_HOST_RE = re.compile(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)+")
_HOST_RUN_RE = re.compile(r"(?:[A-Za-z0-9_.-]|%[0-9A-Fa-f]{2})+")
_INTERNAL_SUFFIX_RE = re.compile(
    r"(?<=[\w-])\.(?:" + "|".join(INTERNAL_SUFFIXES) + r")(?![A-Za-z0-9_])", re.IGNORECASE
)
_URL_HOST_RE = re.compile(
    r"(?i:https?|wss?|ssh|ftp|git)://(?:(?:[A-Za-z0-9._~:%+-]++|\([A-Za-z0-9._~:%+-]*+\))*+@)?([\w.%-]+)"
)


def is_public_host(host: str) -> bool:
    h = host.lower()
    return h in PUBLIC_DOMAINS or h.endswith(_PUBLIC_SUFFIXES)


def normalize_host(raw: str) -> str | None:
    """Canonical lowercase hostname without port or boundary dots; None if not a dotted DNS/IDN name."""
    host = raw.strip()
    if "%" in host:
        host = unquote(host)
    host = host.partition(":")[0].strip(".").lower()
    if "." not in host or len(host) > 253 or host.rpartition(".")[2].isdigit():
        return None
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError:
        return None
    return host if _ASCII_HOST_RE.fullmatch(ascii_host) else None


def private_host(raw: Any) -> str | None:
    if not isinstance(raw, str) or (host := normalize_host(raw)) is None or is_public_host(host):
        return None
    return host


def domain_spellings(host: str) -> tuple[str, ...]:
    """Return the host plus its other IDN spelling (Unicode <-> Punycode) when one exists."""
    try:
        if not host.isascii():
            alt = host.encode("idna").decode("ascii")
        elif "xn--" in host:
            alt = host.encode("ascii").decode("idna")
        else:
            return (host,)
    except UnicodeError:
        return (host,)
    alt = alt.lower()
    return (host,) if alt == host else (host, alt)


def iter_internal_host_spans(text: str) -> Iterator[tuple[int, int]]:
    """Yield non-overlapping spans of hosts ending in a generic internal suffix (linear scan)."""
    if not _INTERNAL_SUFFIX_RE.search(unquote(text) if "%" in text else text):
        return
    prev_end = 0
    for run in _HOST_RUN_RE.finditer(text):
        start, end = run.span()
        token = run.group(0)
        if "%" in token:
            decoded = unquote(token)
            if _INTERNAL_SUFFIX_RE.search(decoded) and not is_public_host(decoded.strip(".-")):
                yield start, end
                prev_end = end
            continue
        if is_public_host(token.strip(".-")):
            continue
        cursor = start
        for suffix in _INTERNAL_SUFFIX_RE.finditer(text, start, end):
            span_start = cursor
            while span_start < suffix.start() and text[span_start] in ".-":
                span_start += 1
            if span_start == suffix.start():
                # Unicode label before the dot (e.g. 账户.internal): extend over word characters.
                while span_start > prev_end and not text[span_start - 1].isascii() and text[span_start - 1].isalnum():
                    span_start -= 1
            yield span_start, suffix.end()
            cursor = prev_end = suffix.end()


def replace_internal_hosts(text: str, replacement: str) -> tuple[str, list[str]]:
    """Replace every `iter_internal_host_spans` hit; returns the new text and the replaced originals."""
    parts: list[str] = []
    hits: list[str] = []
    cursor = 0
    for start, end in iter_internal_host_spans(text):
        parts += (text[cursor:start], replacement)
        hits.append(text[start:end])
        cursor = end
    return ("".join(parts) + text[cursor:], hits) if hits else (text, hits)


def _url_host_candidates(captured: str) -> Iterator[str]:
    yield captured
    head, dot, last = captured.rpartition(".")
    if dot and last[:1].isascii() and not last.isascii():
        cut = next(i for i, ch in enumerate(last) if not ch.isascii())
        yield f"{head}.{last[:cut]}"


def scan_source_hosts(text: str) -> list[str]:
    """Private hosts named in source text: URL authorities plus generic internal-suffix hosts."""
    found: list[str] = []
    if "://" in text:
        for m in _URL_HOST_RE.finditer(text):
            for cand in _url_host_candidates(m.group(1)):
                if host := private_host(cand):
                    found.append(host)
    for start, end in iter_internal_host_spans(text):
        if host := private_host(text[start:end]):
            found.append(host)
    return found


def forge_private_hosts(forge: Any) -> tuple[str, ...]:
    """Private hosts of the runtime Forge, including every MultiRepoForge repo target."""
    if forge is None:
        return ()
    targets = getattr(forge, "_repo_targets", None) or {}
    cands = (forge, *getattr(forge, "_unique_adapters", ()), *targets.values())
    return tuple(dict.fromkeys(h for c in cands if (h := private_host(getattr(c, "host", None)))))
