"""Pure stdlib private-domain normalization, extraction, and O(N) subdomain matching for outbound redaction."""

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
_VALID_DNS_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?)+$"
)
_URL_AUTHORITY_RE = re.compile(r"(?:https?|wss?|ssh|ftp)://([A-Za-z0-9\-._~:\[\]@%]+)", re.IGNORECASE)
DOTTED_HOST_RE = re.compile(
    r"(?<![A-Za-z0-9_\-.])[A-Za-z0-9_][A-Za-z0-9_\-]*+(?:\.[A-Za-z0-9_][A-Za-z0-9_\-]*+)++"
)


def normalize_domain_host(host: str) -> str | None:
    """Validate and normalize a DNS hostname (strip optional numeric port and boundary dots; reject IPs/invalid hosts)."""
    h = host.strip().lower()
    if not h or h.startswith("[") or "]" in h:
        return None
    if ":" in h:
        base, _, port = h.partition(":")
        if ":" in port or not port.isdigit():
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
    return h if _VALID_DNS_HOST_RE.match(h) else None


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


def iter_internal_domain_matches(text: str) -> list[tuple[int, str]]:
    """Find O(N) dotted tokens ending in built-in internal suffixes (including `-suffix` filenames)."""
    hits: list[tuple[int, str]] = []
    for m in DOTTED_HOST_RE.finditer(text):
        tok = m.group(0)
        tail = tok.rsplit(".", 1)[-1].lower()
        tail_head = tail.split("-", 1)[0]
        if tail in INTERNAL_DOMAIN_SUFFIXES:
            hits.append((m.start(), tok))
        elif tail_head in INTERNAL_DOMAIN_SUFFIXES and "-" in tail:
            prefix = tok[: len(tok) - len(tail) + len(tail_head)]
            hits.append((m.start(), prefix))
    return hits


def scan_private_domains(text: str) -> list[str]:
    """Extract generic internal-suffix domains and non-public URL hosts from text in O(N)."""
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


def build_domain_map(ordered_entries: Sequence[tuple[str, str, str]], *, use_replacement: bool) -> dict[str, str]:
    return {
        term.lower(): (repl if use_replacement else term)
        for term, cat, repl in ordered_entries
        if cat == "domain" and term.isascii() and "." in term
    }


def redact_dotted_domains(
    text: str,
    domain_repl_map: Mapping[str, str],
    on_match: Callable[[str, str], None],
) -> str:
    """Single-pass O(N) redaction of dotted hosts matching exact or parent domains."""
    if not domain_repl_map:
        return text

    def _replace(m: re.Match[str]) -> str:
        hit = match_domain_suffix(m.group(0), domain_repl_map)
        if hit is None:
            return m.group(0)
        on_match(m.group(0), hit[1])
        return hit[1]

    return DOTTED_HOST_RE.sub(_replace, text)


def find_dotted_domain_violations(text: str, domain_check_map: Mapping[str, str]) -> list[tuple[int, str, str]]:
    """Single-pass O(N) check returning `(offset, matched_key, orig_domain)` for dotted hosts."""
    if not domain_check_map:
        return []
    seen: set[str] = set()
    hits: list[tuple[int, str, str]] = []
    for m in DOTTED_HOST_RE.finditer(text):
        hit = match_domain_suffix(m.group(0), domain_check_map)
        if hit is not None and hit[0] not in seen:
            seen.add(hit[0])
            hits.append((m.start(), hit[0], hit[1]))
    return hits
