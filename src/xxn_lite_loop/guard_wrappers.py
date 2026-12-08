"""Unwrap common POSIX/macOS process wrappers for `loop guard` (pure stdlib)."""

from __future__ import annotations

import re
from collections.abc import Sequence

__all__ = ["unwrap_process_wrapper"]

_NICE_LEGACY_NUM_RE = re.compile(r"^(?:-[+]?\d+|--\d+)$")


def _consume_short_flags(
    tok: str,
    idx: int,
    n: int,
    *,
    val_shorts: frozenset[str],
    bool_shorts: frozenset[str],
) -> int:
    for pos, ch in enumerate(tok[1:], start=1):
        if ch in val_shorts:
            return 2 if (pos == len(tok) - 1 and idx + 1 < n) else 1
        if ch in bool_shorts:
            continue
        return 1
    return 1


def _unwrap_opts(
    tokens: Sequence[str],
    *,
    val_longs: frozenset[str] = frozenset(),
    val_shorts: frozenset[str] = frozenset(),
    bool_shorts: frozenset[str] = frozenset(),
    extra_skip: set[str] | None = None,
    legacy_nice: bool = False,
    skip_positional: int = 0,
) -> list[str]:
    j, n = 1, len(tokens)
    while j < n:
        tok = tokens[j]
        if tok == "--":
            j += 1
            break
        if legacy_nice and _NICE_LEGACY_NUM_RE.match(tok):
            j += 1
            continue
        if tok in val_longs:
            j += 2 if j + 1 < n else 1
            continue
        if any(tok.startswith(f"{lf}=") for lf in val_longs):
            j += 1
            continue
        if extra_skip and tok in extra_skip:
            j += 1
            continue
        if tok.startswith("--"):
            j += 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            j += _consume_short_flags(tok, j, n, val_shorts=val_shorts, bool_shorts=bool_shorts)
            continue
        break
    j += skip_positional
    return list(tokens[j:]) if j < n else []


def unwrap_process_wrapper(exe: str, tokens: Sequence[str]) -> list[str] | None:
    """If `exe` is a supported transparent process wrapper, return wrapped command tokens."""
    if exe in {"nohup", "builtin"}:
        start = 2 if len(tokens) > 1 and tokens[1] == "--" else 1
        return list(tokens[start:])

    if exe == "time":
        return _unwrap_opts(
            tokens,
            val_longs=frozenset({"--format", "--output"}),
            val_shorts=frozenset({"f", "o"}),
            bool_shorts=frozenset({"a", "p", "q", "v"}),
        )

    if exe == "exec":
        return _unwrap_opts(
            tokens,
            val_shorts=frozenset({"a"}),
            bool_shorts=frozenset({"c", "l"}),
        )

    if exe == "nice":
        return _unwrap_opts(
            tokens,
            val_longs=frozenset({"--adjustment"}),
            val_shorts=frozenset({"n"}),
            legacy_nice=True,
        )

    if exe == "ionice":
        return _unwrap_opts(
            tokens,
            val_longs=frozenset({"--class", "--classdata", "--pid", "--pgid", "--uid"}),
            val_shorts=frozenset({"c", "n", "p", "P", "u"}),
            bool_shorts=frozenset({"t", "h", "V"}),
        )

    if exe == "stdbuf":
        return _unwrap_opts(
            tokens,
            val_longs=frozenset({"--input", "--output", "--error"}),
            val_shorts=frozenset({"i", "o", "e"}),
        )

    if exe in {"timeout", "gtimeout"}:
        return _unwrap_opts(
            tokens,
            val_longs=frozenset({"--kill-after", "--signal"}),
            val_shorts=frozenset({"k", "s"}),
            bool_shorts=frozenset({"v", "h"}),
            skip_positional=1,
        )

    if exe == "caffeinate":
        return _unwrap_opts(
            tokens,
            val_shorts=frozenset({"t", "w"}),
            bool_shorts=frozenset({"d", "i", "m", "s", "u"}),
        )

    return None
