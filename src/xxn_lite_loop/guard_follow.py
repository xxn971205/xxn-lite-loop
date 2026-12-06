"""Follow-session (`跟进`) strict read-only filesystem, redirection, and dry-run checks for `loop guard`."""

from __future__ import annotations

import os
from collections.abc import Sequence

from .guard_shell import _SHELL_WORD_BREAKS, _scan_backtick_body, _scan_paren_body

FOLLOW_FS_WRITE_EXES = frozenset({
    "touch", "rm", "rmdir", "mv", "cp", "mkdir", "chmod", "chown", "chgrp",
    "ln", "dd", "truncate", "tee", "install", "mktemp",
    "set-content", "add-content", "out-file", "new-item", "remove-item",
    "move-item", "copy-item", "clear-content", "rename-item",
})


def _read_redir_target(seg: str, pos: int, shell: str) -> tuple[str, int]:
    n = len(seg)
    while pos < n and seg[pos] in (" ", "\t"):
        pos += 1
    buf: list[str] = []
    quote: str | None = None
    while pos < n:
        ch = seg[pos]
        if quote:
            if quote == '"' and shell != "powershell" and ch == "\\" and pos + 1 < n:
                buf.append(seg[pos + 1])
                pos += 2
                continue
            if ch == quote:
                quote = None
                pos += 1
                continue
            buf.append(ch)
            pos += 1
            continue
        if ch in (" ", "\t", "\n", ";", "|", "&", "<", ">", "(", ")"):
            break
        if ch in ('"', "'"):
            quote = ch
            pos += 1
            continue
        if shell != "powershell" and ch == "\\" and pos + 1 < n:
            buf.append(seg[pos + 1])
            pos += 2
            continue
        buf.append(ch)
        pos += 1
    return "".join(buf), pos


def _is_safe_null_target(target: str, shell: str) -> bool:
    if not target:
        return False
    low = target.lower()
    if low == "/dev/null":
        return True
    if (shell in {"cmd", "powershell"} or (shell == "auto" and os.name == "nt")) and low in {"nul", "nul:"}:
        return True
    if shell == "powershell" and low == "$null":
        return True
    return False


def find_write_redirection(seg: str, shell: str = "auto") -> str | None:
    """Detect unquoted shell output redirections (`>`, `>>`, `>|`, `<>`, `&>`, `1>`, `2>`) except null sinks and fd dups."""
    quote: str | None = None
    i, n = 0, len(seg)
    word_start = 0
    while i < n:
        ch = seg[i]
        if quote == "'":
            if ch == "'":
                if shell == "powershell" and i + 1 < n and seg[i + 1] == "'":
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if quote == '"':
            if shell != "powershell" and ch == "\\" and i + 1 < n:
                i += 2
                continue
            if shell == "powershell" and ch == "`" and i + 1 < n:
                i += 2
                continue
            if ch == "$" and i + 1 < n and seg[i + 1] == "(":
                end = _scan_paren_body(seg, i + 2, shell)
                if end is not None:
                    i = end + 1
                    continue
            if ch == '"':
                quote = None
            i += 1
            continue

        if shell != "powershell" and ch == "\\" and i + 1 < n:
            if i == word_start and seg[i + 1] == "\n":
                word_start = i + 2
            i += 2
            continue
        if ch == "`" and i + 1 < n and (shell == "powershell" or (shell == "auto" and seg[i + 1] in "><")):
            i += 2
            continue
        if shell in ("cmd", "auto") and ch == "^" and i + 1 < n and seg[i + 1] in (">", "<"):
            i += 2
            continue
        if ch == "#" and shell != "cmd" and i == word_start:
            nl = seg.find("\n", i)
            if nl < 0:
                break
            i = nl
            continue
        if ch in _SHELL_WORD_BREAKS:
            word_start = i + 1
        if ch in ('"', "'"):
            quote = ch
            i += 1
            continue
        if ch == "`" and shell not in {"powershell", "cmd"}:
            parsed = _scan_backtick_body(seg, i + 1, in_double_quotes=False)
            if parsed is not None:
                i = parsed[1] + 1
                continue
        if ch == "$" and i + 1 < n and seg[i + 1] == "(":
            end = _scan_paren_body(seg, i + 2, shell)
            if end is not None:
                i = end + 1
                continue

        op: str | None = None
        op_end = i
        if ch == "<":
            if i + 1 < n and seg[i + 1] == ">":
                op, op_end = "<>", i + 2
            elif i + 1 < n and seg[i + 1] == "<":
                i += 3 if (i + 2 < n and seg[i + 2] == "<") else 2
                continue
            else:
                i += 1
                continue
        elif ch == "&" and i + 1 < n and seg[i + 1] == ">":
            if i + 2 < n and seg[i + 2] == ">":
                op, op_end = "&>>", i + 3
            else:
                op, op_end = "&>", i + 2
        elif ch == ">":
            if i + 1 < n and seg[i + 1] == ">":
                op, op_end = ">>", i + 2
            elif i + 1 < n and seg[i + 1] == "|":
                op, op_end = ">|", i + 2
            elif i + 1 < n and seg[i + 1] == "&":
                op, op_end = ">&", i + 2
            else:
                op, op_end = ">", i + 1

        if op is not None:
            target, next_i = _read_redir_target(seg, op_end, shell)
            if op == ">&" and (target == "-" or target.isdigit()):
                i = next_i
                continue
            if _is_safe_null_target(target, shell):
                i = next_i
                continue
            return f"{op} {target}".strip()
        i += 1
    return None


def is_inplace_sed_or_perl(exe: str, args: Sequence[str]) -> bool:
    """Return True if `sed` or `perl` is invoked with `-i` / `--in-place`."""
    if exe == "sed":
        val_long = {"--expression", "--file"}
        val_short = {"e", "f"}
        i, n = 0, len(args)
        while i < n:
            tok = args[i]
            if tok == "--":
                break
            if tok == "--in-place" or tok.startswith("--in-place="):
                return True
            if tok in val_long:
                i += 2 if i + 1 < n else 1
                continue
            if any(tok.startswith(f"{o}=") for o in val_long):
                i += 1
                continue
            if tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
                consumed_next = False
                for ci, ch in enumerate(tok[1:], start=1):
                    if ch == "i":
                        return True
                    if ch in val_short:
                        if ci == len(tok) - 1 and i + 1 < n:
                            consumed_next = True
                        break
                i += 2 if consumed_next else 1
                continue
            i += 1
        return False

    if exe == "perl":
        val_short = {"e", "E", "I", "M", "m", "F", "x", "d", "D"}
        i, n = 0, len(args)
        while i < n:
            tok = args[i]
            if tok == "--":
                break
            if tok == "--in-place" or tok.startswith("--in-place="):
                return True
            if not tok.startswith("-") or tok == "-":
                break
            if tok.startswith("--"):
                i += 1
                continue
            consumed_next = False
            ci = 1
            while ci < len(tok):
                ch = tok[ci]
                if ch == "i":
                    return True
                if ch == "0":
                    ci += 1
                    while ci < len(tok) and tok[ci] in "01234567":
                        ci += 1
                    continue
                if ch in val_short:
                    if ci == len(tok) - 1 and i + 1 < n:
                        consumed_next = True
                    break
                ci += 1
            i += 2 if consumed_next else 1
        return False

    return False


def is_readonly_patch(args: Sequence[str]) -> bool:
    """Return True if `patch` runs strictly in `--dry-run`/`--check`/`-C` mode without writing output/reject files."""
    has_dry_run = False
    val_short = {"p", "d", "i", "F", "B", "Y", "z", "V", "g", "D"}
    val_long = {
        "--strip", "--directory", "--input", "--fuzz", "--prefix", "--basename-prefix",
        "--suffix", "--version-control", "--get", "--ifdef", "--quoting-style", "--reject-format",
    }
    i, n = 0, len(args)
    while i < n:
        tok = args[i]
        if tok == "--":
            break
        if tok in {"--dry-run", "--check"}:
            has_dry_run = True
            i += 1
            continue
        if tok in {"-o", "--output", "-r", "--reject-file"}:
            target = args[i + 1] if i + 1 < n else ""
            if target != "/dev/null":
                return False
            i += 2 if i + 1 < n else 1
            continue
        if tok.startswith("--output=") or tok.startswith("--reject-file="):
            if tok.partition("=")[2] != "/dev/null":
                return False
            i += 1
            continue
        if tok in val_long:
            i += 2 if i + 1 < n else 1
            continue
        if any(tok.startswith(f"{o}=") for o in val_long):
            i += 1
            continue
        if tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
            consumed_next = False
            for ci, ch in enumerate(tok[1:], start=1):
                if ch == "C":
                    has_dry_run = True
                elif ch in {"o", "r"}:
                    attached = tok[ci + 1 :]
                    target = attached if attached else (args[i + 1] if i + 1 < n else "")
                    if target != "/dev/null":
                        return False
                    if not attached and i + 1 < n:
                        consumed_next = True
                    break
                elif ch in val_short:
                    if ci == len(tok) - 1 and i + 1 < n:
                        consumed_next = True
                    break
            i += 2 if consumed_next else 1
            continue
        i += 1
    return has_dry_run
