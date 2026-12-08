"""Canonical issue-body normalization and SHA-256 digest matching (pure stdlib)."""

from __future__ import annotations

import hashlib
from typing import Any

__all__ = [
    "canonicalize_issue_body",
    "issue_body_matches_hash",
    "issue_body_matches_sha256",
    "issue_body_sha256",
]


def canonicalize_issue_body(text: str | None) -> str:
    """Normalize CRLF/CR line endings to LF and strip trailing LF newlines.

    Platforms such as GitLab 14.0.12 silently strip trailing newlines on
    `PUT /issues/:iid` and web editors may normalize line endings. Non-trailing
    content (including trailing spaces/tabs, leading newlines, and interior blank
    lines) is preserved verbatim so real edits always change the digest.
    """
    return str(text or "").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")


def issue_body_sha256(text: str | None) -> str:
    """Return 64-char hex SHA-256 of `canonicalize_issue_body(text)`."""
    return hashlib.sha256(canonicalize_issue_body(text).encode("utf-8")).hexdigest()


def _issue_body_digest_candidates(text: str | None) -> tuple[str, ...]:
    """Return deduplicated 64-char SHA-256 digests accepted for `text`.

    Accepts canonical (no trailing LF), legacy POSIX single trailing LF (e.g.
    pre-hotfix records whose trailing `\\n` was stripped by GitLab 14.0.12), and
    exact raw bytes (legacy records preserved verbatim). Every variant has the
    exact same `canonicalize_issue_body` output, so any non-trailing-newline edit
    is still rejected 100%.
    """
    raw = str(text or "")
    canonical = canonicalize_issue_body(raw)
    seen: list[str] = []
    for variant in (canonical, f"{canonical}\n", raw):
        digest = hashlib.sha256(variant.encode("utf-8")).hexdigest()
        if digest not in seen:
            seen.append(digest)
    return tuple(seen)


def issue_body_matches_sha256(text: str | None, expected_sha256: Any) -> bool:
    """Return True iff `expected_sha256` (64-char hex) matches `text` under canonical or legacy trailing-LF rules."""
    if not isinstance(expected_sha256, str) or len(expected_sha256) != 64:
        return False
    return expected_sha256 in _issue_body_digest_candidates(text)


def issue_body_matches_hash(text: str | None, expected_hash: Any) -> bool:
    """Return True iff `expected_hash` (12-char hex) matches `text` under canonical or legacy trailing-LF rules."""
    if not isinstance(expected_hash, str) or len(expected_hash) != 12:
        return False
    return any(d[:12] == expected_hash for d in _issue_body_digest_candidates(text))
