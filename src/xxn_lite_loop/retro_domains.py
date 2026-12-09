"""Private-domain normalization, extraction, and matching for outbound redaction."""

from __future__ import annotations

import re
from itertools import chain
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence
from unicodedata import category
from urllib.parse import unquote

PUBLIC_DOMAINS: frozenset[str] = frozenset({
    "github.com", "gitlab.com", "bitbucket.org", "example.com", "example.org",
    "example.net", "localhost", "python.org", "pypi.org", "npmjs.org", "w3.org",
})
_PUBLIC_DOMAIN_SUFFIXES = tuple("." + domain for domain in PUBLIC_DOMAINS)

INTERNAL_DOMAIN_SUFFIXES: frozenset[str] = frozenset({
    "local", "internal", "corp", "lan", "intra", "intranet", "office", "company", "private",
})
_INTERNAL_SUFFIX_RE = re.compile(rf"\.(?:{'|'.join(sorted(INTERNAL_DOMAIN_SUFFIXES))})(?!\w)", re.I | re.A)
_MAX_HOST_LENGTH = 253
_ASCII_HOST_RE = re.compile(
    r"(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?\.)+"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
)
_URL_SCHEME = r"(?ai:https?|wss?|ssh|ftp)://"
_URL_HOSTPORT = r"""(?P<hostport>[^\s/\\?#'"<>()\[\]{},;!，。、；：！？（）【】《》`]+)"""
_URL_HOSTPORT_RE = re.compile(_URL_SCHEME + _URL_HOSTPORT)
_URL_AUTHORITY_RE = re.compile(
    _URL_SCHEME
    + r"""(?:(?P<userinfo>[^@\s/\\?#"<>\[\]{}，。、；：！？（）【】《》`]*+)@)?"""
    + _URL_HOSTPORT
)
_URL_USERINFO_RE = re.compile(r"(?:[a-zA-Z0-9._~!$&'()*+,;=:-]|%[a-fA-F0-9]{2})*+")
_DOTTED_HOST_PATTERN = r"(?<![\w-])\w[\w-]*+(?:\.\w[\w-]*+)++"
_ASCII_DOTTED_HOST_RE = re.compile(_DOTTED_HOST_PATTERN, re.ASCII)
_UNICODE_DOTTED_HOST_RE = re.compile(_DOTTED_HOST_PATTERN)
_NON_WORD_UNICODE_RE = re.compile(r"[^\x00-\x7f\w]")
_HYPHEN_RE = re.compile("-")
_HOST_SEPARATOR_RE = re.compile(r"[.-]")

UrlHostSpan = tuple[int, int, str]
VocabEntry = tuple[str, str, str]


def _idna_ascii(host: str) -> str | None:
    if host.isascii():
        return host
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None


def _idna_unicode(host: str) -> str | None:
    try:
        return host.encode("ascii").decode("idna").lower()
    except UnicodeError:
        return None


def _ascii_hostname(host: str) -> str | None:
    if not host or len(host) > _MAX_HOST_LENGTH:
        return None
    ascii_host = _idna_ascii(host)
    if (
        ascii_host
        and len(ascii_host) <= _MAX_HOST_LENGTH
        and _ASCII_HOST_RE.fullmatch(ascii_host)
        and not ascii_host.rpartition(".")[2].isdigit()
        and ("xn--" not in ascii_host or _idna_unicode(ascii_host) is not None)
    ):
        return ascii_host
    return None


def _valid_port(port: str) -> bool:
    return 1 <= len(port) <= 5 and port.isascii() and port.isdigit() and 1 <= int(port) <= 65535


def _normalized_host(host: str) -> tuple[str, str] | None:
    base, sep, port = host.strip().lower().partition(":")
    if sep and not _valid_port(port):
        return None
    base = base.strip(".")
    return (base, ascii_host) if (ascii_host := _ascii_hostname(base)) else None


def normalize_domain_host(host: str) -> str | None:
    """Validate a dotted DNS/IDN hostname and strip config boundary dots and a valid port."""
    return norm[0] if (norm := _normalized_host(host)) else None


def _is_public_host(host: str) -> bool:
    return host in PUBLIC_DOMAINS or host.endswith(_PUBLIC_DOMAIN_SUFFIXES)


def is_private_or_internal_domain(host: str) -> bool:
    return bool((norm := normalize_domain_host(host)) and not _is_public_host(norm))


def collect_forge_hosts(forge: Any) -> tuple[str, ...]:
    """Collect exact private hosts from a Forge adapter or MultiRepoForge."""
    if forge is None:
        return ()
    out: list[str] = []
    for cand in (forge, *getattr(forge, "_unique_adapters", ()), *getattr(forge, "_repo_targets", {}).values()):
        h = getattr(cand, "host", None)
        if isinstance(h, str) and (norm := normalize_domain_host(h)) and not _is_public_host(norm):
            out.append(norm)
    return tuple(dict.fromkeys(out))


def _parse_url_hostport(authority: str) -> tuple[int, str] | None:
    host, sep, port = authority.partition(":")
    if sep and not _valid_port(port):
        return None
    raw_host = host.removesuffix(".")
    try:
        host = unquote(raw_host, errors="strict") if "%" in raw_host else raw_host
    except UnicodeError:
        return None
    host = host.lower()
    return (len(raw_host), host) if _ascii_hostname(host) else None


def find_url_hosts(text: str) -> list[UrlHostSpan]:
    """Return ordered, non-overlapping spans of valid DNS hosts in URL authorities."""
    spans: list[UrlHostSpan] = []
    if "://" not in text:
        return spans
    has_userinfo = "@" in text
    pattern = _URL_AUTHORITY_RE if has_userinfo else _URL_HOSTPORT_RE
    validated: dict[str, tuple[int, str] | None] = {}
    for match in pattern.finditer(text):
        userinfo = match["userinfo"] if has_userinfo else None
        if userinfo is not None and not _URL_USERINFO_RE.fullmatch(userinfo):
            continue
        authority = match["hostport"]
        if authority not in validated:
            validated[authority] = _parse_url_hostport(authority)
        if parsed := validated[authority]:
            length, host = parsed
            start = match.start("hostport")
            spans.append((start, start + length, host))
    return spans


def _uncovered_dotted_tokens(
    text: str, url_hosts: Iterable[UrlHostSpan], *, ascii_only: bool = False,
) -> Iterator[tuple[int, str]]:
    if ascii_only or text.isascii():
        scan, pattern = text, _ASCII_DOTTED_HOST_RE
    else:
        # Unicode marks are valid in IDNs but excluded by \w. Keep offsets when tokenizing them.
        scan = _NON_WORD_UNICODE_RE.sub(lambda m: "_" if category(m[0]).startswith("M") else m[0], text)
        pattern = _UNICODE_DOTTED_HOST_RE
    cursor = 0
    for host_start, host_end, _host in chain(url_hosts, ((len(text), len(text), ""),)):
        if scan.find(".", cursor, host_start) != -1:
            for match in pattern.finditer(scan, cursor, host_start):
                start, end = match.span()
                yield start, text[start:end]
        cursor = host_end


def iter_internal_domain_matches(text: str, url_hosts: Sequence[UrlHostSpan]) -> Iterator[tuple[int, str]]:
    if _INTERNAL_SUFFIX_RE.search(text) is None:
        return
    public_hosts = (span for span in url_hosts if _is_public_host(span[2]))
    for start, token in _uncovered_dotted_tokens(text, public_hosts, ascii_only=True):
        for suffix in _INTERNAL_SUFFIX_RE.finditer(token):
            end = suffix.end()
            if end == len(token) or token[end] == "-":
                yield start, token[:end]
                break


def scan_private_domains(text: str) -> list[str]:
    url_hosts = find_url_hosts(text)
    found = [
        host for _, raw in iter_internal_domain_matches(text, url_hosts)
        if (host := normalize_domain_host(raw)) and not _is_public_host(host)
    ]
    found.extend(host for _, _, host in url_hosts if not _is_public_host(host))
    return found


def _match_domain_suffix(token: str, domain_map: Mapping[str, str]) -> str | None:
    key = token.lower()
    if not key.isascii():
        if (value := domain_map.get(key)) is not None:
            return value
        key = _idna_ascii(key)
        if key is None:
            return None
    while True:
        value = domain_map.get(key)
        if value is not None:
            return value
        _, sep, key = key.partition(".")
        if not sep:
            return None


def _match_long_token(token: str, domain_map: Mapping[str, str]) -> tuple[int, int, str] | None:
    # Oversize tokens can still contain a domain in a log filename. Bound the lookbehind at each end.
    for end in chain((len(token),), (m.start() for m in _HYPHEN_RE.finditer(token))):
        first = max(0, end - _MAX_HOST_LENGTH)
        starts = (m.end() for m in _HOST_SEPARATOR_RE.finditer(token, first, end))
        if first == 0 or token[first - 1] in ".-":
            starts = chain((first,), starts)
        for start in starts:
            key = _idna_ascii(token[start:end].lower())
            value = domain_map.get(key) if key is not None else None
            if value is not None:
                return start, end, value
    return None


def _match_bare_token(token: str, domain_map: Mapping[str, str]) -> tuple[int, int, str] | None:
    if len(token) > _MAX_HOST_LENGTH:
        return _match_long_token(token, domain_map)

    value = _match_domain_suffix(token, domain_map)
    if value is not None:
        return 0, len(token), value

    if (host := _ascii_hostname(token.lower())) and _is_public_host(host):
        return None

    first_dot = token.find(".")
    starts = [0, *(j + 1 for j in range(first_dot) if token[j] == "-")]
    ends = [*(i for i in range(first_dot + 1, len(token)) if token[i] == "-"), len(token)]
    for start in starts:
        for end in ends:
            if (value := _match_domain_suffix(token[start:end], domain_map)) is not None:
                return start, end, value
    return None


def build_domain_map(
    entries: Sequence[VocabEntry], *, use_replacement: bool,
) -> tuple[dict[str, str], list[VocabEntry]]:
    domain_map: dict[str, str] = {}
    literals: list[VocabEntry] = []
    for term, cat, repl in entries:
        norm = _normalized_host(term) if cat == "domain" else None
        if norm is None:
            literals.append((term, cat, repl))
            continue
        host, ascii_host = norm
        value = domain_map.setdefault(ascii_host, repl if use_replacement else term)
        domain_map[host] = value
        if "xn--" in ascii_host and (unicode_host := _idna_unicode(ascii_host)):
            domain_map[unicode_host] = value
    return domain_map, literals


def iter_domain_spans(
    text: str, domain_map: Mapping[str, str], url_hosts: Sequence[UrlHostSpan],
) -> list[tuple[int, int, str]]:
    hits: list[tuple[int, int, str]] = []
    if not domain_map:
        return hits
    url_values = {host: _match_domain_suffix(host, domain_map) for host in {span[2] for span in url_hosts}}
    for start, end, host in url_hosts:
        if (value := url_values[host]) is not None:
            hits.append((start, end, value))
    for start, token in _uncovered_dotted_tokens(text, url_hosts):
        if hit := _match_bare_token(token, domain_map):
            left, right, value = hit
            hits.append((start + left, start + right, value))
        elif not token.isascii():
            # An ASCII hostname may be adjacent to non-ASCII prose without a space.
            for match in _ASCII_DOTTED_HOST_RE.finditer(token):
                if hit := _match_bare_token(match[0], domain_map):
                    left, right, value = hit
                    offset = start + match.start()
                    hits.append((offset + left, offset + right, value))
    hits.sort()
    return hits


def redact_domains_in_text(
    text: str,
    domain_repl_map: Mapping[str, str],
    on_match: Callable[[str, str], None],
) -> str:
    if not domain_repl_map:
        return text
    spans = iter_domain_spans(text, domain_repl_map, find_url_hosts(text))
    if not spans:
        return text
    parts: list[str] = []
    cursor = 0
    for start, end, replacement in spans:
        parts.append(text[cursor:start])
        parts.append(replacement)
        on_match(text[start:end], replacement)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)
