"""Shell segmentation, de-escaping, executable normalization, and wrapper parsing for `loop guard`."""

from __future__ import annotations

import ntpath
import os
import re
import shlex
from collections.abc import Sequence

from .paths import is_windows_style_path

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
_XARGS_SHORT_VAL_OPTS = frozenset({"I", "L", "n", "P", "s", "E", "e", "d", "a", "J", "R", "S"})
_XARGS_SHORT_BOOL_OPTS = frozenset({"0", "r", "t", "p", "x", "o"})
_XARGS_LONG_VAL_OPTS = frozenset({
    "--replace", "--max-args", "--max-lines", "--max-procs", "--max-chars",
    "--eof", "--delimiter", "--arg-file", "--process-slot-var",
})
_XARGS_LONG_BOOL_OPTS = frozenset({
    "--null", "--no-run-if-empty", "--verbose", "--interactive", "--exit", "--open-tty",
})


def _scan_paren_body(text: str, start: int, shell: str = "auto", *, _depth: int = 0) -> int | None:
    """Return index of the matching `)` for an opening `(` right before `start`, or None if unclosed."""
    if _depth >= 32:
        return None
    depth = 1
    quote: str | None = None
    i, n = start, len(text)
    while i < n:
        ch = text[i]
        if quote == "'":
            if ch == "'":
                if shell == "powershell" and i + 1 < n and text[i + 1] == "'":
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
            if ch == "$" and i + 1 < n and text[i + 1] == "(":
                nested_end = _scan_paren_body(text, i + 2, shell, _depth=_depth + 1)
                if nested_end is not None:
                    i = nested_end + 1
                    continue
            if ch == '"':
                quote = None
            i += 1
            continue
        if shell != "powershell" and ch == "\\" and i + 1 < n:
            i += 2
            continue
        if shell == "powershell" and ch == "`" and i + 1 < n:
            i += 2
            continue
        if ch in ('"', "'"):
            quote = ch
            i += 1
            continue
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth -= 1
            if depth == 0:
                return i
            i += 1
            continue
        i += 1
    return None


def is_balanced_outer_parens(seg: str, shell: str = "auto") -> bool:
    """Return True if `seg` is wrapped by a single matching `(...)` pair."""
    return len(seg) >= 2 and seg[0] == "(" and seg[-1] == ")" and _scan_paren_body(seg, 1, shell) == len(seg) - 1


def _split_shell_segments(cmd_text: str) -> list[str]:
    """Split a command string on unquoted `;`, `&&`, `||`, `|`, and newlines (preserving `$(...)`)."""
    normalized = cmd_text.replace("\r\n", "\n").replace("\r", "\n")
    segments: list[str] = []
    buf: list[str] = []
    in_quote: str | None = None
    i, n = 0, len(normalized)
    while i < n:
        ch = normalized[i]
        if in_quote:
            if in_quote == '"' and ch == "$" and i + 1 < n and normalized[i + 1] == "(":
                end = _scan_paren_body(normalized, i + 2, "auto")
                if end is not None:
                    buf.append(normalized[i : end + 1])
                    i = end + 1
                    continue
            buf.append(ch)
            if ch == in_quote:
                in_quote = None
            elif in_quote == '"' and ch in ("\\", "`") and i + 1 < n:
                buf.append(normalized[i + 1])
                i += 1
            i += 1
            continue
        if ch == "$" and i + 1 < n and normalized[i + 1] == "(":
            end = _scan_paren_body(normalized, i + 2, "auto")
            if end is not None:
                buf.append(normalized[i : end + 1])
                i = end + 1
                continue
        if ch in ('"', "'"):
            in_quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in (";", "\n"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue
        if ch == "&" and i + 1 < n and normalized[i + 1] == "&":
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 2
            continue
        if ch == "|":
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 2 if (i + 1 < n and normalized[i + 1] == "|") else 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def extract_command_substitutions(text: str, shell: str = "auto") -> list[str]:
    """Extract executable `$(...)` and POSIX backtick substitutions, ignoring single-quoted literals."""
    results: list[str] = []
    in_quote: str | None = None
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if in_quote == "'":
            if ch == "'":
                if shell == "powershell" and i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                in_quote = None
            i += 1
            continue
        if in_quote == '"':
            if shell != "powershell" and ch == "\\" and i + 1 < n:
                i += 2
                continue
            if shell == "powershell" and ch == "`" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_quote = None
                i += 1
                continue
        else:
            if shell != "powershell" and ch == "\\" and i + 1 < n:
                i += 2
                continue
            if shell == "powershell" and ch == "`" and i + 1 < n:
                i += 2
                continue
            if ch in ('"', "'"):
                in_quote = ch
                i += 1
                continue

        if ch == "$" and i + 1 < n and text[i + 1] == "(":
            outer_end = _scan_paren_body(text, i + 2, shell)
            if outer_end is not None:
                if i + 2 < outer_end and text[i + 2] == "(":
                    inner_end = _scan_paren_body(text, i + 3, shell)
                    if inner_end == outer_end - 1:
                        results.extend(extract_command_substitutions(text[i + 3 : inner_end], shell))
                        i = outer_end + 1
                        continue
                body = text[i + 2 : outer_end].strip()
                if body:
                    results.append(body)
                i = outer_end + 1
                continue

        if shell != "powershell" and ch == "`":
            j = i + 1
            buf: list[str] = []
            closed = False
            while j < n:
                c = text[j]
                if c == "\\" and j + 1 < n:
                    nxt = text[j + 1]
                    if nxt in ("`", "$", "\\") or (in_quote == '"' and nxt == '"'):
                        buf.append(nxt)
                    else:
                        buf.append("\\")
                        buf.append(nxt)
                    j += 2
                    continue
                if c == "`":
                    closed = True
                    break
                buf.append(c)
                j += 1
            if closed:
                body = "".join(buf).strip()
                if body:
                    results.append(body)
                i = j + 1
                continue
        i += 1
    return results


def _deescape_shell_text(seg: str, shell: str) -> str:
    s = seg.strip()
    if shell in ("cmd", "auto"):
        s = re.sub(r"\^([A-Za-z0-9._:/\\-])", r"\1", s)
    if shell in ("powershell", "auto"):
        s = re.sub(r"`([A-Za-z0-9._:/\\-])", r"\1", s)
    return s


def _normalize_exe_name(token: str) -> str:
    t = token.strip().strip('"').strip("'")
    base = re.split(r"[\\/]", t)[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".ps1"):
        if base.endswith(ext):
            return base[: -len(ext)]
    return base


def _tokenize_quote_aware(seg: str, *, allow_posix_quote_escape: bool) -> list[str]:
    """Quote-aware tokenizer that preserves Windows backslashes in paths."""
    tokens: list[str] = []
    buf: list[str] = []
    in_quote: str | None = None
    has_token = False
    i, n = 0, len(seg)
    while i < n:
        ch = seg[i]
        if in_quote:
            if allow_posix_quote_escape and in_quote == '"' and ch == "\\" and i + 1 < n and seg[i + 1] == '"':
                buf.append('"')
                i += 2
                continue
            if ch == in_quote:
                if not allow_posix_quote_escape and in_quote == "'" and i + 1 < n and seg[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_quote = None
                i += 1
                continue
            buf.append(ch)
            i += 1
            continue
        if allow_posix_quote_escape and ch == "\\" and i + 1 < n and seg[i + 1] in ('"', "'", " ", "\t"):
            buf.append(seg[i + 1])
            has_token = True
            i += 2
            continue
        if ch in ('"', "'"):
            in_quote = ch
            has_token = True
            i += 1
            continue
        if ch.isspace():
            if has_token:
                tokens.append("".join(buf))
                buf = []
                has_token = False
            i += 1
            continue
        buf.append(ch)
        has_token = True
        i += 1
    if has_token:
        tokens.append("".join(buf))
    return tokens


_WIN_DRIVE_RAW_RE = re.compile(r"""(?:^|[="']|-C)[A-Za-z]:\\""")
_WIN_UNC_RAW_RE = re.compile(r"""(?:^|=|-C)["']?\\\\[^\\\s"']""")
_WIN_REL_RAW_RE = re.compile(r"""(?:^|[="'])\.\.?\\""")


def _is_windows_path_raw_token(raw: str) -> bool:
    return bool(
        _WIN_DRIVE_RAW_RE.search(raw)
        or _WIN_UNC_RAW_RE.search(raw)
        or _WIN_REL_RAW_RE.search(raw)
    )


def _split_auto_raw_tokens(seg: str) -> list[str]:
    raw_tokens: list[str] = []
    buf: list[str] = []
    in_quote: str | None = None
    i, n = 0, len(seg)
    while i < n:
        ch = seg[i]
        if in_quote:
            if (
                in_quote == '"'
                and ch == "\\"
                and i + 1 < n
                and seg[i + 1] == '"'
                and not _is_windows_path_raw_token("".join(buf))
            ):
                buf.append(ch)
                buf.append(seg[i + 1])
                i += 2
                continue
            buf.append(ch)
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch.isspace():
            if buf:
                raw_tokens.append("".join(buf))
                buf = []
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            prefix = "".join(buf)
            next_ch = seg[i + 1]
            if _is_windows_path_raw_token(prefix + seg[i : i + 3]):
                buf.append(ch)
                i += 1
                continue
            buf.append(ch)
            buf.append(next_ch)
            i += 2
            continue
        buf.append(ch)
        i += 1
    if buf:
        raw_tokens.append("".join(buf))
    return raw_tokens


def _tokenize_auto(seg: str) -> list[str]:
    tokens: list[str] = []
    for raw in _split_auto_raw_tokens(seg):
        if _is_windows_path_raw_token(raw):
            tokens.extend(_tokenize_quote_aware(raw, allow_posix_quote_escape=False))
        else:
            try:
                tokens.extend(shlex.split(raw, posix=True))
            except ValueError:
                tokens.extend(_tokenize_quote_aware(raw, allow_posix_quote_escape=True))
    return tokens


def _tokenize_segment(seg: str, shell: str = "auto") -> list[str]:
    if shell in ("powershell", "cmd"):
        return _tokenize_quote_aware(seg, allow_posix_quote_escape=False)
    if shell == "posix":
        try:
            return shlex.split(seg, posix=True)
        except ValueError:
            return seg.split()
    return _tokenize_auto(seg)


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
            if split_expansions < 4 and raw_s:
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
    if low in {"/dev/null", "nul", "nul:"}:
        return True
    if shell == "powershell" and low == "$null":
        return True
    return False


def find_write_redirection(seg: str, shell: str = "auto") -> str | None:
    """Detect unquoted shell output redirections (`>`, `>>`, `>|`, `<>`, `&>`, `1>`, `2>`) except null sinks and fd dups."""
    quote: str | None = None
    i, n = 0, len(seg)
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
            i += 2
            continue
        if shell in ("powershell", "auto") and ch == "`" and i + 1 < n and seg[i + 1] in (">", "<"):
            i += 2
            continue
        if shell in ("cmd", "auto") and ch == "^" and i + 1 < n and seg[i + 1] in (">", "<"):
            i += 2
            continue
        if ch in ('"', "'"):
            quote = ch
            i += 1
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
        val_short = {"e", "E", "I", "M", "m", "F", "0", "x", "d", "D"}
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
            for ci, ch in enumerate(tok[1:], start=1):
                if ch == "i":
                    return True
                if ch in val_short:
                    if ci == len(tok) - 1 and i + 1 < n:
                        consumed_next = True
                    break
            i += 2 if consumed_next else 1
        return False

    return False
