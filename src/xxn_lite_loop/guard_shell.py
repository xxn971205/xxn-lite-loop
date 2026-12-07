"""Shell segmentation, de-escaping, executable normalization, and wrapper parsing for `loop guard`."""

from __future__ import annotations

import ntpath
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass

from .paths import is_windows_style_path


class ShellSyntaxAmbiguousError(ValueError):
    """Raised on unclosed quotes, unclosed command substitutions, or dialect-ambiguous constructs."""


@dataclass(frozen=True)
class ShellDialect:
    name: str
    backslash_escape: bool
    backtick_escape: bool
    backtick_subst: bool
    caret_escape: bool
    doubled_single_quote: bool
    hash_comment: bool
    heredoc: bool
    null_sinks: frozenset[str]
    quote_chars: str = "\"'"
    windows_path_aware: bool = False


_WIN_NULLS = frozenset({"/dev/null", "nul", "nul:"})
SHELL_DIALECTS: dict[str, ShellDialect] = {
    "posix": ShellDialect("posix", True, False, True, False, False, True, True, frozenset({"/dev/null"})),
    "powershell": ShellDialect("powershell", False, True, False, False, True, True, False, _WIN_NULLS | {"$null"}),
    "cmd": ShellDialect("cmd", False, False, False, True, False, False, False, _WIN_NULLS, quote_chars='"'),
    "auto": ShellDialect("auto", True, False, True, True, False, True, True, frozenset({"/dev/null"}), windows_path_aware=True),
}


def get_shell_dialect(shell: str | ShellDialect = "auto") -> ShellDialect:
    return shell if isinstance(shell, ShellDialect) else SHELL_DIALECTS.get(shell, SHELL_DIALECTS["auto"])

_PS_ENCODED_FLAGS = frozenset({"ec"} | {"encodedcommand"[:k] for k in range(1, len("encodedcommand") + 1)})
_PS_COMMAND_FLAGS = frozenset({"command"[:k] for k in range(1, len("command") + 1)})
_PS_VALUE_FLAGS = frozenset({
    "executionpolicy", "ep", "windowstyle", "w", "inputformat", "if",
    "outputformat", "of", "workingdirectory", "wd", "configurationname",
    "settingsfile", "file", "f",
})
_PYTHON_EXE_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)*)?|py)$")
_UV_GLOBAL_VALUE_OPTS = frozenset({"--directory", "--project", "--color", "--cache-dir", "--config-file"})
_UV_RUN_VALUE_OPTS = frozenset({
    "--project", "--directory", "--working-directory", "-C",
    "--with", "--with-editable", "--with-requirements", "--python", "-p",
    "--extra", "--group", "--only-group", "--no-group", "--package",
    "--env-file", "--index-url", "--extra-index-url", "--find-links",
    "--module", "-m",
})
_SUDO_VALUE_OPTS = frozenset({
    "-u", "--user", "-g", "--group", "-h", "--host", "-p", "--prompt",
    "-r", "--role", "-t", "--type", "-C", "--close-from",
    "-T", "--command-timeout", "-U", "--other-user", "-R", "--chroot", "-D", "--chdir",
})
_LOOP_PY_MODULES = frozenset({"xxn_lite_loop", "xxn_lite_loop.cli", "xxn_lite_loop.loop"})
_XARGS_SHORT_VAL_OPTS = frozenset({"I", "L", "n", "P", "s", "E", "d", "a", "J", "R", "S"})
_XARGS_SHORT_BOOL_OPTS = frozenset({"0", "r", "t", "p", "x", "o"})
_XARGS_LONG_VAL_OPTS = frozenset({
    "--max-args", "--max-lines", "--max-procs", "--max-chars",
    "--delimiter", "--arg-file", "--process-slot-var",
})
_XARGS_LONG_BOOL_OPTS = frozenset({
    "--null", "--no-run-if-empty", "--verbose", "--interactive", "--exit", "--open-tty",
    "--replace", "--eof",
})
_SHELL_WORD_BREAKS = frozenset(" \t\n;|&()<>")


def step_shell_atom(
    text: str,
    i: int,
    quote: str | None,
    dialect: ShellDialect,
    *,
    allow_quote_open: bool = True,
    word_start: int | None = None,
) -> tuple[int, str | None, str] | None:
    """Advance one quote-state transition or dialect escape at `text[i]`, or return None for caller handling."""
    n = len(text)
    ch = text[i]
    if quote == "'":
        if ch == "'":
            if dialect.doubled_single_quote and i + 1 < n and text[i + 1] == "'":
                return i + 2, quote, "'"
            return i + 1, None, ""
        return i + 1, quote, ch
    if quote == '"':
        if dialect.backslash_escape and ch == "\\" and i + 1 < n:
            if dialect.windows_path_aware and word_start is not None and _is_windows_path_raw_token(text[word_start : i + 3]):
                return i + 1, quote, ch
            return i + 2, quote, text[i + 1]
        if dialect.backtick_escape and ch == "`" and i + 1 < n:
            return i + 2, quote, text[i + 1]
        if ch == "$" and i + 1 < n and text[i + 1] == "(":
            return None
        if dialect.backtick_subst and ch == "`":
            return None
        if ch == '"':
            return i + 1, None, ""
        return i + 1, quote, ch
    if dialect.backslash_escape and ch == "\\" and i + 1 < n:
        if dialect.windows_path_aware and word_start is not None and _is_windows_path_raw_token(text[word_start : i + 3]):
            return i + 1, None, ch
        return i + 2, None, text[i + 1]
    if dialect.backtick_escape and ch == "`" and i + 1 < n:
        return i + 2, None, text[i + 1]
    if dialect.name == "cmd" and ch == "^" and i + 1 < n and text[i + 1] != "\n":
        return i + 2, None, text[i + 1]
    if allow_quote_open and ch in dialect.quote_chars:
        return i + 1, ch, ""
    return None


def _scan_paren_body(text: str, start: int, shell: str | ShellDialect = "auto", *, _depth: int = 0) -> int | None:
    """Return index of the matching `)` for an opening `(` right before `start`, or None if unclosed."""
    if _depth >= 32:
        return None
    d = get_shell_dialect(shell)
    depth = 1
    quote: str | None = None
    pending_heredocs: list[tuple[str, bool]] = []
    i, n = start, len(text)
    word_start = start
    while i < n:
        ch = text[i]
        if quote == '"' and ch == "$" and i + 1 < n and text[i + 1] == "(":
            nested_end = _scan_paren_body(text, i + 2, d, _depth=_depth + 1)
            if nested_end is None:
                return None
            i = nested_end + 1
            continue
        if quote == '"' and d.backtick_subst and ch == "`":
            parsed = _scan_backtick_body(text, i + 1, in_double_quotes=True)
            if parsed is None:
                return None
            i = parsed[1] + 1
            continue
        stepped = step_shell_atom(text, i, quote, d, word_start=word_start)
        if stepped is not None:
            i, quote, _ = stepped
            continue
        if ch == "#" and d.hash_comment and i == word_start:
            nl = text.find("\n", i)
            i = n if nl < 0 else nl
            continue
        if d.heredoc and ch == "<" and i + 1 < n and text[i + 1] == "<":
            if i + 2 < n and text[i + 2] == "<":
                i += 3
                continue
            strip_tabs = i + 2 < n and text[i + 2] == "-"
            parsed_hd = _parse_heredoc_delim(text, i + (3 if strip_tabs else 2))
            if parsed_hd is not None:
                delim, _is_quoted, end_pos = parsed_hd
                pending_heredocs.append((delim, strip_tabs))
                i = end_pos
                word_start = i
                continue
        if ch == "\n":
            i += 1
            if pending_heredocs:
                for delim, strip_tabs in pending_heredocs:
                    closed_hd = False
                    while i < n:
                        nl = text.find("\n", i)
                        raw_line = text[i:] if nl < 0 else text[i:nl]
                        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
                        i = n if nl < 0 else nl + 1
                        if (line.lstrip("\t") if strip_tabs else line) == delim:
                            closed_hd = True
                            break
                    if not closed_hd:
                        return None
                pending_heredocs.clear()
            word_start = i
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
        if ch in _SHELL_WORD_BREAKS:
            word_start = i
    return None


def is_balanced_outer_parens(seg: str, shell: str = "auto") -> bool:
    """Return True if `seg` is wrapped by a single matching `(...)` pair."""
    return len(seg) >= 2 and seg[0] == "(" and seg[-1] == ")" and _scan_paren_body(seg, 1, shell) == len(seg) - 1


def _parse_heredoc_delim(text: str, pos: int) -> tuple[str, bool, int] | None:
    n = len(text)
    while pos < n and text[pos] in (" ", "\t"):
        pos += 1
    if pos >= n or text[pos] in ("\n", ";", "|", "&", "<", ">", "(", ")"):
        return None
    buf: list[str] = []
    quoted = False
    quote: str | None = None
    while pos < n:
        ch = text[pos]
        if quote:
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
            quoted = True
            quote = ch
            pos += 1
            continue
        if ch == "\\" and pos + 1 < n and text[pos + 1] != "\n":
            quoted = True
            buf.append(text[pos + 1])
            pos += 2
            continue
        buf.append(ch)
        pos += 1
    if quote is not None:
        raise ShellSyntaxAmbiguousError("heredoc 分隔符包含未闭合引号")
    delim = "".join(buf)
    return (delim, quoted, pos) if (delim or quoted) else None


def _scan_backtick_body(text: str, start: int, *, in_double_quotes: bool) -> tuple[str, int] | None:
    buf: list[str] = []
    i = start
    while i < len(text):
        ch = text[i]
        if ch == "`":
            return "".join(buf), i
        if ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            buf.append(nxt if nxt in "`$\\" or (in_double_quotes and nxt == '"') else ch + nxt)
            i += 2
            continue
        buf.append(ch)
        i += 1
    return None


def _split_shell_segments_with_seps(cmd_text: str, shell: str = "auto") -> list[tuple[str, str]]:
    """Split a command string on unquoted `;`, `&&`, `||`, `|`, `&`, and newlines, returning `(segment, trailing_sep)` pairs."""
    d = get_shell_dialect(shell)
    normalized = cmd_text.replace("\r\n", "\n").replace("\r", "\n")
    segments: list[tuple[str, str]] = []
    buf: list[str] = []

    def _flush(sep: str = "") -> None:
        seg = "".join(buf).strip()
        if seg:
            segments.append((seg, sep))
        buf.clear()

    in_quote: str | None = None
    pending_heredocs: list[tuple[str, bool, bool]] = []
    i, n = 0, len(normalized)
    word_start = 0
    while i < n:
        ch = normalized[i]
        if ch == "\\" and d.backslash_escape and in_quote != "'" and i + 1 < n:
            nxt = normalized[i + 1]
            if nxt == "\n":
                if not d.windows_path_aware or not _WIN_DRIVE_RAW_RE.search(normalized[word_start : i + 1]):
                    if i == word_start:
                        word_start = i + 2
                    i += 2
                    continue
                buf.append(ch)
                i += 1
                continue
            if d.windows_path_aware and _is_windows_path_raw_token(normalized[word_start : i + 3]):
                buf.append(ch)
                i += 1
                continue
            if in_quote is None or nxt in '\\$"`':
                buf.append(normalized[i : i + 2])
                i += 2
                continue
        if in_quote != "'" and ch == "$" and i + 1 < n and normalized[i + 1] == "(":
            end = _scan_paren_body(normalized, i + 2, d)
            if end is None:
                raise ShellSyntaxAmbiguousError("未闭合的 $(...) 命令替换")
            buf.append(normalized[i : end + 1])
            i = end + 1
            continue
        if in_quote != "'" and ch == "`" and d.backtick_subst:
            parsed = _scan_backtick_body(normalized, i + 1, in_double_quotes=in_quote == '"')
            if parsed is None:
                raise ShellSyntaxAmbiguousError("未闭合的反引号命令替换")
            buf.append(normalized[i : parsed[1] + 1])
            i = parsed[1] + 1
            continue
        if in_quote is None and ch == "(" and not "".join(buf).strip():
            end = _scan_paren_body(normalized, i + 1, d)
            if end is None:
                raise ShellSyntaxAmbiguousError("未闭合的括号命令组")
            buf.append(normalized[i : end + 1])
            i = end + 1
            word_start = i
            continue
        stepped = step_shell_atom(normalized, i, in_quote, d, word_start=word_start)
        if stepped is not None:
            next_i, in_quote, _ = stepped
            buf.append(normalized[i:next_i])
            i = next_i
            continue
        if ch == "#" and d.hash_comment and i == word_start:
            nl = normalized.find("\n", i)
            i = n if nl < 0 else nl
            continue
        if d.heredoc and ch == "<" and i + 1 < n and normalized[i + 1] == "<":
            if i + 2 < n and normalized[i + 2] == "<":
                buf.append("<<<")
                i += 3
                continue
            strip_tabs = i + 2 < n and normalized[i + 2] == "-"
            parsed_hd = _parse_heredoc_delim(normalized, i + (3 if strip_tabs else 2))
            if parsed_hd is not None:
                delim, is_quoted, end_pos = parsed_hd
                pending_heredocs.append((delim, strip_tabs, is_quoted))
                buf.append(normalized[i:end_pos])
                i = end_pos
                continue
        if ch == ">" and i + 1 < n and normalized[i + 1] == "|":
            buf.append(">|")
            i += 2
            word_start = i
            continue
        if ch in (";", "\n"):
            _flush(ch)
            i += 1
            if ch == "\n" and pending_heredocs:
                for delim, strip_tabs, is_quoted in pending_heredocs:
                    body_lines: list[str] = []
                    closed_hd = False
                    while i < n:
                        nl = normalized.find("\n", i)
                        line = normalized[i:] if nl < 0 else normalized[i:nl]
                        i = n if nl < 0 else nl + 1
                        if (line.lstrip("\t") if strip_tabs else line) == delim:
                            closed_hd = True
                            break
                        body_lines.append(line)
                    if not closed_hd:
                        raise ShellSyntaxAmbiguousError(f"未闭合的 heredoc（缺少结束标记 {delim}）")
                    if not is_quoted and body_lines:
                        for inner in extract_command_substitutions(
                            "\n".join(body_lines), "posix", ignore_outer_quotes=True
                        ):
                            if inner.strip():
                                segments.append((inner.strip(), ""))
                pending_heredocs.clear()
            word_start = i
            continue
        if ch == "&":
            if i + 1 < n and normalized[i + 1] == "&":
                _flush("&&")
                i += 2
                word_start = i
                continue
            if d.name in {"posix", "auto"} and i + 1 < n and normalized[i + 1] == ">":
                step = 3 if (i + 2 < n and normalized[i + 2] == ">") else 2
                buf.append(normalized[i : i + step])
                i += step
                word_start = i
                continue
            if buf and buf[-1] in (">", "<"):
                buf.append(ch)
                i += 1
                continue
            if d.name in {"powershell", "auto"} and not "".join(buf).strip():
                buf.append(ch)
                i += 1
                word_start = i
                continue
            _flush("&")
            i += 1
            word_start = i
            continue
        if ch == "|":
            is_or = i + 1 < n and normalized[i + 1] == "|"
            _flush("||" if is_or else "|")
            i += 2 if is_or else 1
            word_start = i
            continue
        buf.append(ch)
        i += 1
        if ch in _SHELL_WORD_BREAKS:
            word_start = i
    if in_quote is not None:
        raise ShellSyntaxAmbiguousError("命令包含未闭合引号")
    if pending_heredocs:
        raise ShellSyntaxAmbiguousError(f"未闭合的 heredoc（缺少结束标记 {pending_heredocs[0][0]}）")
    _flush("")
    return segments


def _split_shell_segments(cmd_text: str, shell: str = "auto") -> list[str]:
    """Split a command string on unquoted `;`, `&&`, `||`, `|`, `&`, and newlines."""
    return [seg for seg, _sep in _split_shell_segments_with_seps(cmd_text, shell=shell)]


def extract_command_substitutions(
    text: str, shell: str = "auto", *, ignore_outer_quotes: bool = False
) -> list[str]:
    """Extract executable `$(...)` and POSIX backtick substitutions, ignoring single-quoted literals."""
    d = get_shell_dialect(shell)
    results: list[str] = []
    in_quote: str | None = None
    i, n = 0, len(text)
    word_start = 0
    while i < n:
        ch = text[i]
        if in_quote != "'" and ch == "$" and i + 1 < n and text[i + 1] == "(":
            outer_end = _scan_paren_body(text, i + 2, d)
            if outer_end is None:
                raise ShellSyntaxAmbiguousError("未闭合的 $(...) 命令替换")
            if i + 2 < outer_end and text[i + 2] == "(":
                inner_end = _scan_paren_body(text, i + 3, d)
                if inner_end == outer_end - 1:
                    results.extend(extract_command_substitutions(text[i + 3 : inner_end], shell))
                    i = outer_end + 1
                    continue
            body = text[i + 2 : outer_end].strip()
            if body:
                results.append(body)
            i = outer_end + 1
            continue
        if in_quote != "'" and d.backtick_subst and ch == "`":
            parsed = _scan_backtick_body(text, i + 1, in_double_quotes=in_quote == '"')
            if parsed is None:
                raise ShellSyntaxAmbiguousError("未闭合的反引号命令替换")
            body = parsed[0].strip()
            if body:
                results.append(body)
            i = parsed[1] + 1
            continue
        stepped = step_shell_atom(text, i, in_quote, d, allow_quote_open=not ignore_outer_quotes, word_start=word_start)
        if stepped is not None:
            i, in_quote, _ = stepped
            continue
        if ch in _SHELL_WORD_BREAKS:
            word_start = i + 1
        i += 1
    if in_quote is not None:
        raise ShellSyntaxAmbiguousError("命令包含未闭合引号")
    return results


def _deescape_shell_text(seg: str, shell: str) -> str:
    d = get_shell_dialect(shell)
    s = seg.strip()
    if d.caret_escape:
        s = re.sub(r"\^([A-Za-z0-9._:/\\-])", r"\1", s)
    if d.backtick_escape:
        s = re.sub(r"`([A-Za-z0-9._:/\\-])", r"\1", s)
    return s


def _normalize_exe_name(token: str) -> str:
    t = token.strip().strip('"').strip("'")
    base = re.split(r"[\\/]", t)[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".ps1"):
        if base.endswith(ext):
            return base[: -len(ext)]
    return base


_WIN_DRIVE_RAW_RE = re.compile(r"""(?:^|[="']|-C)[A-Za-z]:\\""")
_WIN_UNC_RAW_RE = re.compile(r"""(?:^|=|-C)["']?\\\\[^\\\s"']""")
_WIN_REL_RAW_RE = re.compile(r"""(?:^|[="'])\.\.?\\""")


def _is_windows_path_raw_token(raw: str) -> bool:
    return bool(
        _WIN_DRIVE_RAW_RE.search(raw)
        or _WIN_UNC_RAW_RE.search(raw)
        or _WIN_REL_RAW_RE.search(raw)
    )


def _tokenize_segment(seg: str, shell: str = "auto") -> list[str]:
    """Dialect-driven quote/escape tokenizer (fail-closed on unclosed quotes)."""
    d = get_shell_dialect(shell)
    tokens: list[str] = []
    buf: list[str] = []
    in_quote: str | None = None
    has_token = False
    i, n = 0, len(seg)
    while i < n:
        ch = seg[i]
        if in_quote != "'" and ch == "$" and i + 1 < n and seg[i + 1] == "(":
            end = _scan_paren_body(seg, i + 2, d)
            if end is None:
                raise ShellSyntaxAmbiguousError("未闭合的 $(...) 命令替换")
            buf.append(seg[i : end + 1])
            has_token = True
            i = end + 1
            continue
        if in_quote != "'" and d.backtick_subst and ch == "`":
            parsed = _scan_backtick_body(seg, i + 1, in_double_quotes=in_quote == '"')
            if parsed is None:
                raise ShellSyntaxAmbiguousError("未闭合的反引号命令替换")
            buf.append(seg[i : parsed[1] + 1])
            has_token = True
            i = parsed[1] + 1
            continue
        if in_quote != "'" and d.backslash_escape and ch == "\\" and i + 1 < n:
            if d.windows_path_aware and _is_windows_path_raw_token("".join(buf) + seg[i : i + 3]):
                buf.append(ch)
                has_token = True
                i += 1
                continue
            if in_quote == '"' and seg[i + 1] not in ('"', "\\", "$", "`"):
                buf.append(ch)
                i += 1
                continue
        if in_quote is None and ch.isspace():
            if has_token:
                tokens.append("".join(buf))
                buf.clear()
                has_token = False
            i += 1
            continue
        stepped = step_shell_atom(seg, i, in_quote, d)
        if stepped is not None:
            i, in_quote, piece = stepped
            has_token = True
            if piece:
                buf.append(piece)
            continue
        buf.append(ch)
        has_token = True
        i += 1
    if in_quote is not None:
        raise ShellSyntaxAmbiguousError("命令包含未闭合引号")
    if has_token:
        tokens.append("".join(buf))
    return tokens


def resolve_relative_dir(base_cwd: str | None, target: str) -> str:
    if is_windows_style_path(target) or os.path.isabs(target):
        return target
    if base_cwd and is_windows_style_path(base_cwd):
        return ntpath.normpath(ntpath.join(base_cwd, target))
    return os.path.normpath(os.path.join(base_cwd if base_cwd else os.getcwd(), target))


def parse_start_process(tokens: Sequence[str], effective_cwd: str | None) -> tuple[str | None, str, str, list[str]]:
    """Parse PowerShell Start-Process / saps flags and positional arguments."""
    prog, raw_args = "", []
    skip_val_flags = {
        "-verb", "-windowstyle", "-credential",
        "-redirectstandardoutput", "-redirectstandarderror", "-redirectstandardinput", "-environment",
    }
    stop_arg_flags = skip_val_flags | {"-filepath", "-file", "-workingdirectory", "-wait", "-nonewwindow", "-passthru"}
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        m_kv = re.match(r"^(-[A-Za-z]+)[:=](.*)$", tok)
        if m_kv:
            flag, val = m_kv.group(1).lower(), m_kv.group(2)
            if flag in {"-filepath", "-file", "-fp"}:
                prog = val
            elif flag in {"-argumentlist", "-args", "-arg"}:
                raw_args.append(val)
            elif flag in {"-workingdirectory", "-wd"} and val:
                effective_cwd = resolve_relative_dir(effective_cwd, val)
            i += 1
            continue
        tl = tok.lower()
        if tl in {"-filepath", "-file", "-fp"}:
            if i + 1 < len(tokens):
                prog = tokens[i + 1]
                i += 2
            else:
                i += 1
        elif tl in {"-argumentlist", "-args", "-arg"}:
            j = i + 1
            while j < len(tokens) and not (
                tokens[j].startswith("-") and tokens[j].lower().split(":", 1)[0].split("=", 1)[0] in stop_arg_flags
            ):
                raw_args.append(tokens[j])
                j += 1
            i = j
        elif tl in {"-workingdirectory", "-wd"}:
            if i + 1 < len(tokens):
                effective_cwd = resolve_relative_dir(effective_cwd, tokens[i + 1])
                i += 2
            else:
                i += 1
        elif tl in skip_val_flags:
            i += 2 if i + 1 < len(tokens) else 1
        elif tok.startswith("-"):
            i += 1
        else:
            if not prog:
                prog = tok
            else:
                raw_args.append(tok)
            i += 1

    cleaned: list[str] = []
    if len(raw_args) == 1:
        item = raw_args[0].strip()
        if item.startswith("@(") and item.endswith(")"):
            item = item[2:-1].strip()
        if " " not in item and "," in item:
            cleaned = [p.strip().strip('"').strip("'") for p in item.split(",") if p.strip()]
        elif item:
            cleaned = [item]
    else:
        for item in raw_args:
            s = item.strip()
            if s.startswith("@("):
                s = s[2:]
            if s.endswith(")"):
                s = s[:-1]
            s = s.rstrip(",").strip()
            if s:
                cleaned.append(s)
    return effective_cwd, prog, " ".join(cleaned).strip(), raw_args


def unwrap_env_tokens(
    tokens: Sequence[str],
    cur_cwd: str | None,
    cur_git_dir: str | None,
    *,
    env_set: dict[str, str] | None = None,
    env_unset: set[str] | None = None,
    env_clear: bool = False,
) -> tuple[list[str], str | None, str | None, dict[str, str], frozenset[str], bool]:
    cur_set = dict(env_set) if env_set else {}
    cur_unset = set(env_unset) if env_unset else set()
    cur_clear = env_clear
    cur_tokens = list(tokens)
    j, split_expansions = 1, 0
    while j < len(cur_tokens):
        tok = cur_tokens[j]
        if tok == "--":
            j += 1
            break
        if tok in {"-i", "--ignore-environment", "-"}:
            cur_clear = True
            cur_set.clear()
            cur_unset.clear()
            cur_git_dir = None
            j += 1
        elif tok in {"-0", "--null", "-v", "--debug"}:
            j += 1
        elif tok in {"-u", "--unset"}:
            if j + 1 < len(cur_tokens):
                k = cur_tokens[j + 1]
                cur_set.pop(k, None)
                cur_unset.add(k)
                if k == "GIT_DIR":
                    cur_git_dir = None
            j += 2 if j + 1 < len(cur_tokens) else 1
        elif tok.startswith("--unset=") or (tok.startswith("-u") and len(tok) > 2):
            k = tok.split("=", 1)[1] if tok.startswith("--unset=") else tok[2:]
            cur_set.pop(k, None)
            cur_unset.add(k)
            if k == "GIT_DIR":
                cur_git_dir = None
            j += 1
        elif tok in {"-C", "--chdir"}:
            if j + 1 < len(cur_tokens):
                cur_cwd = resolve_relative_dir(cur_cwd, cur_tokens[j + 1])
            j += 2 if j + 1 < len(cur_tokens) else 1
        elif tok.startswith("--chdir="):
            cur_cwd = resolve_relative_dir(cur_cwd, tok.split("=", 1)[1])
            j += 1
        elif tok.startswith("-C") and len(tok) > 2:
            cur_cwd = resolve_relative_dir(cur_cwd, tok[2:])
            j += 1
        elif tok in {"-S", "--split-string"} or tok.startswith("--split-string="):
            if tok.startswith("--split-string="):
                raw_s, next_j = tok.split("=", 1)[1], j + 1
            else:
                raw_s = cur_tokens[j + 1] if j + 1 < len(cur_tokens) else ""
                next_j = j + 2 if j + 1 < len(cur_tokens) else j + 1
            if raw_s:
                if split_expansions >= 4:
                    raise ShellSyntaxAmbiguousError("env -S 嵌套展开超过上限")
                split_expansions += 1
                cur_tokens = cur_tokens[:j] + _tokenize_segment(raw_s) + cur_tokens[next_j:]
            else:
                j = next_j
        elif re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
            k, _, v = tok.partition("=")
            cur_set[k] = v
            cur_unset.discard(k)
            if k == "GIT_DIR":
                cur_git_dir = v if v else None
            j += 1
        else:
            break
    return cur_tokens[j:], cur_cwd, cur_git_dir, cur_set, frozenset(cur_unset), cur_clear


def unwrap_sudo_tokens(tokens: Sequence[str], cur_cwd: str | None) -> tuple[list[str], str | None]:
    j = 1
    while j < len(tokens):
        tok = tokens[j]
        if tok == "--":
            j += 1
            break
        if tok in _SUDO_VALUE_OPTS:
            if tok in {"-D", "--chdir"} and j + 1 < len(tokens):
                cur_cwd = resolve_relative_dir(cur_cwd, tokens[j + 1])
            j += 2 if j + 1 < len(tokens) else 1
        elif tok.startswith("--chdir="):
            cur_cwd = resolve_relative_dir(cur_cwd, tok.split("=", 1)[1])
            j += 1
        elif tok.startswith("-"):
            j += 1
        else:
            break
    return list(tokens[j:]), cur_cwd


def unwrap_uv_run_tokens(tokens: Sequence[str], cur_cwd: str | None) -> tuple[list[str] | None, str | None]:
    j = 1
    while j < len(tokens):
        tok = tokens[j]
        if tok == "run":
            j += 1
            while j < len(tokens):
                rt = tokens[j]
                if rt == "--":
                    j += 1
                    break
                if rt in {"-m", "--module"} and j + 1 < len(tokens):
                    if tokens[j + 1] in _LOOP_PY_MODULES:
                        return ["loop", *tokens[j + 2 :]], cur_cwd
                    j += 2
                    continue
                if rt in _UV_RUN_VALUE_OPTS:
                    if rt in {"--directory", "--working-directory", "-C"} and j + 1 < len(tokens):
                        cur_cwd = resolve_relative_dir(cur_cwd, tokens[j + 1])
                    j += 2 if j + 1 < len(tokens) else 1
                elif any(rt.startswith(f"{o}=") for o in _UV_RUN_VALUE_OPTS if o.startswith("--")):
                    if rt.startswith(("--directory=", "--working-directory=")):
                        cur_cwd = resolve_relative_dir(cur_cwd, rt.split("=", 1)[1])
                    j += 1
                elif rt.startswith("-"):
                    j += 1
                else:
                    break
            return list(tokens[j:]), cur_cwd
        if tok in _UV_GLOBAL_VALUE_OPTS:
            if tok == "--directory" and j + 1 < len(tokens):
                cur_cwd = resolve_relative_dir(cur_cwd, tokens[j + 1])
            j += 2 if j + 1 < len(tokens) else 1
        elif tok.startswith("--directory="):
            cur_cwd = resolve_relative_dir(cur_cwd, tok.split("=", 1)[1])
            j += 1
        elif tok.startswith("-"):
            j += 1
        else:
            break
    return None, cur_cwd


def unwrap_powershell_command(
    tokens: Sequence[str],
    cur_cwd: str | None,
) -> tuple[bool, str | None, str | None]:
    """Inspect `powershell`/`pwsh` args. Returns (is_encoded_blocked, inner_cmd, updated_cwd)."""
    j = 1
    while j < len(tokens):
        m = re.match(r"^-([A-Za-z]+)(?:[:=](.*))?$", tokens[j])
        if not m:
            j += 1
            continue
        flag, inline_val = m.group(1).lower(), m.group(2)
        if flag in _PS_ENCODED_FLAGS:
            return True, None, cur_cwd
        if flag in _PS_COMMAND_FLAGS:
            inner = " ".join(([inline_val] if inline_val else []) + list(tokens[j + 1 :])).strip()
            return False, (inner or None), cur_cwd
        if flag in _PS_VALUE_FLAGS:
            if flag in {"workingdirectory", "wd"}:
                wd_val = inline_val if inline_val is not None else (tokens[j + 1] if j + 1 < len(tokens) else "")
                if wd_val:
                    cur_cwd = resolve_relative_dir(cur_cwd, wd_val)
            j += 1 if inline_val is not None else (2 if j + 1 < len(tokens) else 1)
            continue
        j += 1
    return False, None, cur_cwd


def find_python_loop_sub_idx(tokens: Sequence[str]) -> int | None:
    """If a python/py invocation targets `xxn_lite_loop` or `loop.py`, return subcommand start index."""
    j = 1
    while j < len(tokens):
        tok = tokens[j]
        if tok == "-m" and j + 1 < len(tokens):
            return j + 2 if tokens[j + 1] in _LOOP_PY_MODULES else None
        if tok.startswith("-m") and len(tok) > 2:
            return j + 1 if tok[2:] in _LOOP_PY_MODULES else None
        if tok in {"-W", "-X", "--check-hash-based-pycs"}:
            j += 2 if j + 1 < len(tokens) else 1
        elif tok.startswith("-"):
            j += 1
        elif _normalize_exe_name(tok) in {"loop", "loop.py"}:
            return j + 1
        else:
            break
    return None


def is_python_exe(exe: str) -> bool:
    return bool(_PYTHON_EXE_RE.match(exe))


def unwrap_xargs_tokens(tokens: Sequence[str]) -> list[str]:
    """Skip `xargs` own options and return the wrapped command tokens."""
    j, n = 1, len(tokens)
    while j < n:
        tok = tokens[j]
        if tok == "--":
            j += 1
            break
        if tok in _XARGS_LONG_VAL_OPTS:
            j += 2 if j + 1 < n else 1
            continue
        if any(tok.startswith(f"{opt}=") for opt in _XARGS_LONG_VAL_OPTS):
            j += 1
            continue
        if tok in _XARGS_LONG_BOOL_OPTS:
            j += 1
            continue
        if tok.startswith("--"):
            j += 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            consumed_next = False
            for ci, ch in enumerate(tok[1:], start=1):
                if ch in _XARGS_SHORT_VAL_OPTS:
                    if ci == len(tok) - 1 and j + 1 < n:
                        consumed_next = True
                    break
                if ch in _XARGS_SHORT_BOOL_OPTS:
                    continue
                break
            j += 2 if consumed_next else 1
            continue
        break
    return list(tokens[j:])
