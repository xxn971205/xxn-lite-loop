"""Pure stdlib private-domain normalization, extraction, and O(N) subdomain/URL matching for outbound redaction."""

from __future__ import annotations

import ipaddress
import re
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlsplit

PUBLIC_DOMAINS: frozenset[str] = frozenset({
    "github.com", "gitlab.com", "bitbucket.org", "example.com", "example.org",
    "example.net", "localhost", "python.org", "pypi.org", "npmjs.org", "w3.org",
})

INTERNAL_DOMAIN_SUFFIXES: frozenset[str] = frozenset({
    "local", "internal", "corp", "lan", "intra", "intranet", "office", "company", "private",
})
_ASCII_SUB_LABEL_RE = re.compile(r"^[a-z0-9_](?:[a-z0-9_\-]{0,61}[a-z0-9_])?$")
_ASCII_TLD_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?$")
_URL_AUTHORITY_RE = re.compile(
    r"(?:https?|wss?|ssh|ftp)://((?:\[[^\s\]/\\?#]+\](?::[0-9]+)?|[^\s/\\?#'\"<>()\[\]{},，。、；：！？（）【】《》`]+))",
    re.IGNORECASE,
)
DOTTED_HOST_RE = re.compile(
    r"(?<![A-Za-z0-9_\-])[A-Za-z0-9_][A-Za-z0-9_\-]*+(?:\.[A-Za-z0-9_][A-Za-z0-9_\-]*+)++"
)


def _is_valid_host_label(label: str, *, is_tld: bool) -> bool:
    if not label or len(label) > 63:
        return False
    if label.isascii():
        if is_tld:
            return bool(_ASCII_TLD_LABEL_RE.match(label)) and not label.isdigit()
        return bool(_ASCII_SUB_LABEL_RE.match(label))
    try:
        encoded = label.encode("idna").decode("ascii")
    except UnicodeError:
        return False
    return bool(encoded) and len(encoded) <= 63 and bool(_ASCII_TLD_LABEL_RE.match(encoded))


def normalize_domain_host(host: str) -> str | None:
    """Validate and normalize a DNS/IDN hostname (strip valid ASCII port 1..65535 and boundary dots; reject IPs)."""
    h = host.strip().lower()
    if not h or h.startswith("[") or "]" in h:
        return None
    if ":" in h:
        base, _, port = h.partition(":")
        if ":" in port or not (port.isascii() and port.isdigit() and 1 <= int(port) <= 65535):
            return None
        h = base
    h = h.strip(".")
    if not h or len(h) > 253 or "." not in h:
        return None
    try:
        ipaddress.ip_address(h)
        return None
    except ValueError:
        pass
    labels = h.split(".")
    if len(labels) < 2:
        return None
    for idx, label in enumerate(labels):
        if not _is_valid_host_label(label, is_tld=(idx == len(labels) - 1)):
            return None
    return h


def is_private_or_internal_domain(host: str) -> bool:
    h = normalize_domain_host(host)
    if not h:
        return False
    return not (h in PUBLIC_DOMAINS or any(h.endswith("." + pub) for pub in PUBLIC_DOMAINS))


def collect_forge_hosts(forge: Any) -> tuple[str, ...]:
    """Collect exact private hosts from a Forge adapter or MultiRepoForge."""
    if forge is None:
        return ()
    out: list[str] = []
    for cand in (forge, *getattr(forge, "_unique_adapters", ()), *getattr(forge, "_repo_targets", {}).values()):
        h = getattr(cand, "host", None)
        if isinstance(h, str) and (norm := normalize_domain_host(h)) and is_private_or_internal_domain(norm):
            out.append(norm)
    return tuple(dict.fromkeys(out))


def _iter_url_host_spans(text: str) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    for m in _URL_AUTHORITY_RE.finditer(text):
        auth = m.group(1)
        start = m.start(1)
        if "@" in auth:
            at = auth.rfind("@")
            hostport = auth[at + 1 :]
            start += at + 1
        else:
            hostport = auth
        if not hostport or hostport.startswith("["):
            continue
        host_raw = hostport.split(":", 1)[0]
        host_clean = host_raw.rstrip(".")
        if host_clean and "." in host_clean:
            spans.append((start, start + len(host_clean), host_clean))
    return spans


def _overlaps(start: int, end: int, intervals: Sequence[tuple[int, int]]) -> bool:
    return any(start < ie and end > is_ for is_, ie in intervals)


def iter_internal_domain_matches(text: str) -> list[tuple[int, str]]:
    """Find O(N) dotted tokens hitting built-in internal suffixes (including `.prefix` and `-timeout.log` filenames)."""
    safe_url_spans = [
        (s, e)
        for s, e, h in _iter_url_host_spans(text)
        if (norm := normalize_domain_host(h)) and not is_private_or_internal_domain(norm)
    ]
    hits: list[tuple[int, str]] = []
    for m in DOTTED_HOST_RE.finditer(text):
        if _overlaps(m.start(), m.end(), safe_url_spans):
            continue
        tok = m.group(0)
        labels = tok.split(".")
        last_idx = len(labels) - 1
        offset = 0
        for idx, lab in enumerate(labels):
            low_lab = lab.lower()
            if idx >= 1:
                head, sep, _tail = low_lab.partition("-")
                if (idx == last_idx and low_lab in INTERNAL_DOMAIN_SUFFIXES) or (
                    sep and head in INTERNAL_DOMAIN_SUFFIXES
                ):
                    end_pos = offset + (len(lab) if idx == last_idx and not sep else len(head))
                    hits.append((m.start(), tok[:end_pos]))
                    break
            offset += len(lab) + 1
    return hits


def scan_private_domains(text: str) -> list[str]:
    """Extract generic internal-suffix domains and non-public URL hosts (including IDN, `_`, and `+` userinfo)."""
    found: list[str] = []
    for _pos, dom in iter_internal_domain_matches(text):
        if (norm := normalize_domain_host(dom)) and is_private_or_internal_domain(norm):
            found.append(norm)
    for auth in _URL_AUTHORITY_RE.findall(text):
        try:
            host = urlsplit(f"https://{auth}").hostname
        except ValueError:
            continue
        if isinstance(host, str) and (norm := normalize_domain_host(host)) and is_private_or_internal_domain(norm):
            found.append(norm)
    return found


def match_domain_suffix(token: str, domain_map: Mapping[str, str]) -> tuple[str, str] | None:
    """Match a bounded dotted token against exact domains or dot-separated parent suffixes in O(labels)."""
    if len(token) > 253:
        return None
    low = token.lower()
    if low in domain_map:
        return low, domain_map[low]
    pos = low.find(".")
    while pos != -1:
        suffix = low[pos + 1 :]
        if suffix in domain_map:
            return suffix, domain_map[suffix]
        pos = low.find(".", pos + 1)
    return None


def _match_bare_token_domain(tok: str, domain_map: Mapping[str, str]) -> tuple[int, int, str, str] | None:
    if len(tok) > 253:
        low = tok.lower()
        for dom, val in domain_map.items():
            if dom in low:
                m = re.search(rf"(?<![A-Za-z0-9_]){re.escape(dom)}(?![A-Za-z0-9_]|\.[A-Za-z0-9_])", tok, re.IGNORECASE)
                if m is not None:
                    return m.start(), m.end(), dom, val
        return None

    hit = match_domain_suffix(tok, domain_map)
    if hit is not None:
        return 0, len(tok), hit[0], hit[1]

    if (norm := normalize_domain_host(tok)) and not is_private_or_internal_domain(norm):
        return None

    first_dot = tok.find(".")
    if first_dot == -1:
        return None
    starts = [0, *(j + 1 for j in range(first_dot) if tok[j] == "-")]
    ends = [*(i for i in range(first_dot + 1, len(tok)) if tok[i] == "-"), len(tok)]
    for s in starts:
        for e in ends:
            if e <= s:
                continue
            cand = tok[s:e]
            if "." not in cand:
                continue
            sub_hit = match_domain_suffix(cand, domain_map)
            if sub_hit is not None:
                return s, e, sub_hit[0], sub_hit[1]
    return None


def build_domain_map(ordered_entries: Sequence[tuple[str, str, str]], *, use_replacement: bool) -> dict[str, str]:
    return {
        term.lower(): (repl if use_replacement else term)
        for term, cat, repl in ordered_entries
        if cat == "domain" and "." in term
    }


def iter_domain_spans(text: str, domain_map: Mapping[str, str]) -> list[tuple[int, int, str, str]]:
    """Single source of truth for both redaction and outbound verification of all dotted domains."""
    if not domain_map:
        return []
    hits: list[tuple[int, int, str, str]] = []
    occupied: list[tuple[int, int]] = []
    safe_url_spans: list[tuple[int, int]] = []

    for s, e, host in _iter_url_host_spans(text):
        hit = match_domain_suffix(host, domain_map)
        if hit is not None:
            hits.append((s, e, hit[0], hit[1]))
            occupied.append((s, e))
        else:
            safe_url_spans.append((s, e))

    blocked = [*occupied, *safe_url_spans]
    for m in DOTTED_HOST_RE.finditer(text):
        if _overlaps(m.start(), m.end(), blocked):
            continue
        res = _match_bare_token_domain(m.group(0), domain_map)
        if res is not None:
            span_s, span_e = m.start() + res[0], m.start() + res[1]
            hits.append((span_s, span_e, res[2], res[3]))
            occupied.append((span_s, span_e))
            blocked.append((span_s, span_e))

    for dom, val in domain_map.items():
        if dom.isascii():
            continue
        pat = re.compile(rf"(?:[A-Za-z0-9_\-]++\.)*+{re.escape(dom)}(?![A-Za-z0-9_]|\.[A-Za-z0-9_])", re.IGNORECASE)
        for m in pat.finditer(text):
            if not _overlaps(m.start(), m.end(), blocked):
                hits.append((m.start(), m.end(), dom, val))
                blocked.append((m.start(), m.end()))

    hits.sort(key=lambda item: item[0])
    return hits


def redact_domains_in_text(
    text: str,
    domain_repl_map: Mapping[str, str],
    on_match: Callable[[str, str], None],
) -> str:
    spans = iter_domain_spans(text, domain_repl_map)
    if not spans:
        return text
    parts: list[str] = []
    cursor = 0
    for s, e, _key, repl in spans:
        if s < cursor:
            continue
        parts.append(text[cursor:s])
        parts.append(repl)
        on_match(text[s:e], repl)
        cursor = e
    parts.append(text[cursor:])
    return "".join(parts)
