"""Deterministic, auditable cleanup and deduplication for `<loop_home>/state/retro-notes.md`.

Pure stdlib module with zero forge/network dependencies:
- Supports read-only preview (default) and `--apply` atomic rewrite under `file_locks.file_lock`.
- Handles missing `state/` directory / missing file idempotently BEFORE acquiring locks
  (never creates empty directories or lock files on read-only or no-op runs).
- Rejects symlinks on both the notes target file and its sidecar lock file.
- Recognizes inline closure markers (`[x]`/`[X]`/`[已处理]`/`[不处理]`/`[已转单: <ref>]`)
  outside Markdown inline code spans and explicit CLI disposition flags
  (`--resolve-id`, `--track-id <id>=<ref>`, `--wontfix-id`).
- Removes closed entries in full, stably deduplicates open entries while merging `issue_refs`,
  and conservatively preserves ambiguous entries (such as bare `[已转单]` without ref) and
  non-list Markdown blocks (preserving fenced code blocks verbatim).
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from .commit_errors import CommitStageError
from .file_locks import atomic_write_text, file_lock
from .paths import active_loop_home
from .schema import ValidationError
from .write_log import canonicalize_issue_ref

__all__ = [
    "RETRO_NOTE_DIMENSIONS",
    "DispositionStatus",
    "ParsedNote",
    "add_retro_note",
    "default_retro_notes_path",
    "parse_cli_dispositions",
    "parse_retro_notes_text",
    "process_retro_notes",
    "retro_notes_lock_path",
    "retro_state_dir",
]

DispositionStatus = Literal["open", "resolved", "tracked", "wontfix"]

_HRULE_RE = re.compile(r"^\s*([-*_])(?:\s*\1){2,}\s*$")
_BULLET_LINE_RE = re.compile(r"^([-*+])\s+(.*)$")
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_INDENTED_FENCE_OPEN_RE = re.compile(r"^(?:  |\t)[ \t]*(`{3,}|~{3,})(.*)$")
_MAX_INDENTED_FENCE_LOOKAHEAD = 200
_TRACKED_REF_EDGE_RE = re.compile(r"^[\s:：`]+|[\s:：`]+$")

_CHECKBOX_CLOSED_RE = re.compile(r"^\[[xX]\](?:\s+|$)")
_CHECKBOX_OPEN_RE = re.compile(r"^\[ \](?:\s+|$)")

_INLINE_RESOLVED_RE = re.compile(r"\[\s*已处理\s*\]")
_INLINE_WONTFIX_RE = re.compile(r"\[\s*不处理\s*\]")
_INLINE_TRACKED_RE = re.compile(r"\[\s*已转单(?:\s*[:：]\s*|\s+)([^\]]+?)\s*\]")
_INLINE_TRACKED_BARE_RE = re.compile(r"\[\s*已转单[\s:：]*\]")

_ISSUE_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_.\-/])([A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+#[0-9\uFF10-\uFF19]+)(?![A-Za-z0-9_])"
)
_FULL_ISSUE_REF_ONLY_RE = re.compile(r"^[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+#[1-9][0-9]*$")
_BARE_ISSUE_NUM_RE = re.compile(r"(?<![A-Za-z0-9_.\-/:#])#([1-9][0-9]*)(?![0-9A-Za-z_])")
_BRACKET_DATE_PREFIX_RE = re.compile(
    r"^\[\s*(\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?)\s*\]\s*"
)
_BOLD_PREFIX_RE = re.compile(r"^\*\*(.+?)\*\*(.*)$")
_BOLD_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?)(?:\s*[·•\-—|/]\s*|\s+|$)")
_PLAIN_DATE_PREFIX_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?)(?:\s*[·•|/]\s*|\s+)"
)
_STAGE_HINT_RE = re.compile(r"环节\s*[:：]\s*([^|\n]+)")
_LEADING_REFS_SEGMENT_RE = re.compile(
    r"^(?:`[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+#[0-9\uFF10-\uFF19]+`"
    r"(?:\s*[,，、]\s*`[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+#[0-9\uFF10-\uFF19]+`)*)"
    r"(?:\s*\|\s*|\s+)?"
)
_LEADING_PIPE_REFS_RE = re.compile(
    r"^(?:`?[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+#[0-9\uFF10-\uFF19]+`?"
    r"(?:\s*[,，、]\s*`?[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+#[0-9\uFF10-\uFF19]+`?)*)\s*\|\s*"
)
_PAREN_ONLY_REFS_RE = re.compile(
    r"[（(]\s*(?:`?[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+#[0-9\uFF10-\uFF19]+`?"
    r"(?:\s*[,，、]\s*`?[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+#[0-9\uFF10-\uFF19]+`?)*)\s*[）)]"
)
_EDGE_PUNCT_RE = re.compile(r"^[\s|:：\-—·•,，;；]+|[\s|:：\-—·•,，;；]+$")


@dataclass(frozen=True)
class _FreeBlock:
    lines: tuple[str, ...]
    is_fenced: bool = False


@dataclass(frozen=True)
class ParsedNote:
    note_id: str
    raw_lines: tuple[str, ...]
    clean_body: str
    raw_body: str
    continuation_lines: tuple[str, ...]
    date: str | None
    issue_refs: tuple[str, ...]
    stage_hint: str | None
    disposition: DispositionStatus
    tracked_ref: str | None
    inline_warning: str | None
    dedup_key: str
    had_open_checkbox: bool = False
    bare_issue_nums: tuple[str, ...] = ()
    dimension: str | None = None
    dimension_warning: str | None = None
    legacy_note_id: str | None = None


@dataclass(frozen=True)
class _CliDisposition:
    disposition: Literal["resolved", "tracked", "wontfix"]
    tracked_ref: str | None = None


def retro_state_dir(loop_home: str | Path | None = None) -> Path:
    raw = loop_home or os.getenv("XXN_LOOP_HOME") or "~/.xxn-loop"
    _reject_symlink(Path(raw).expanduser(), label="复盘主目录")
    base = Path(loop_home) if loop_home is not None else Path(active_loop_home())
    _reject_symlink(base / "state", label="复盘状态目录")
    return base / "state"


def default_retro_notes_path(loop_home: str | Path | None = None) -> Path:
    return retro_state_dir(loop_home) / "retro-notes.md"


def retro_notes_lock_path(target_path: Path) -> Path:
    p = Path(target_path)
    return p.parent / f"{p.name}.lock"


def _reject_symlink(path: Path, *, label: str) -> None:
    if path.is_symlink():
        raise ValidationError(f"{label}不允许为符号链接：{path}")


def _find_indented_fence_close(lines: Sequence[str], start_idx: int) -> int | None:
    """Confirm an indented fenced code block inside a list item closes within a bounded lookahead."""
    m_open = _INDENTED_FENCE_OPEN_RE.match(lines[start_idx])
    if not m_open:
        return None
    marker, info = m_open.group(1), m_open.group(2)
    if marker[0] == "`" and "`" in info:
        return None
    close_re = re.compile(rf"^(?:  |\t)[ \t]*{re.escape(marker[0])}{{{len(marker)},}}\s*$")
    limit = min(len(lines), start_idx + 1 + _MAX_INDENTED_FENCE_LOOKAHEAD)
    for j in range(start_idx + 1, limit):
        if close_re.match(lines[j]):
            return j
        if lines[j].strip() and not lines[j].startswith(("  ", "\t")):
            return None
    return None


def _find_inline_code_spans(text: str) -> list[tuple[int, int]]:
    """Return `[start, end)` ranges of inline code spans, skipping `\\\\` and `\\`` outside spans."""
    spans: list[tuple[int, int]] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "\\" and i + 1 < n and text[i + 1] in ("\\", "`"):
            i += 2
            continue
        if text[i] != "`":
            i += 1
            continue
        tick_end = i
        while tick_end < n and text[tick_end] == "`":
            tick_end += 1
        tick_len = tick_end - i
        close_idx = -1
        j = tick_end
        while j < n:
            if text[j] == "`":
                c_end = j
                while c_end < n and text[c_end] == "`":
                    c_end += 1
                if c_end - j == tick_len:
                    close_idx = c_end
                    break
                j = c_end
            else:
                j += 1
        if close_idx != -1:
            spans.append((i, close_idx))
            i = close_idx
        else:
            i = tick_end
    return spans


def _clean_tracked_ref(raw_ref: str) -> str:
    return _TRACKED_REF_EDGE_RE.sub("", raw_ref)


def _overlaps_any_code(start: int, end: int, spans: Sequence[tuple[int, int]]) -> bool:
    return any(cs < end and start < ce for cs, ce in spans)


def _tracked_match_outside_code(match: re.Match[str], spans: Sequence[tuple[int, int]]) -> bool:
    ms, me = match.start(), match.end()
    rs, re_ = match.start(1), match.end(1)
    for cs, ce in spans:
        if cs < me and ms < ce and not (rs <= cs and ce <= re_):
            return False
    return True


def _extract_inline_markers(
    first_content: str, code_spans: Sequence[tuple[int, int]]
) -> tuple[str | None, bool, bool, bool, str]:
    """Scan first line for closure tags outside inline code spans and return stripped semantic text."""
    tracked_ref: str | None = None
    has_wontfix = False
    has_resolved_tag = False
    has_bare_tracked = False
    remove_spans: list[tuple[int, int]] = []

    for m in _INLINE_TRACKED_RE.finditer(first_content):
        if not _tracked_match_outside_code(m, code_spans):
            continue
        cleaned = _clean_tracked_ref(m.group(1))
        if cleaned:
            if tracked_ref is None:
                tracked_ref = cleaned
            remove_spans.append((m.start(), m.end()))
        else:
            has_bare_tracked = True

    for m in _INLINE_TRACKED_BARE_RE.finditer(first_content):
        if not _overlaps_any_code(m.start(), m.end(), code_spans):
            has_bare_tracked = True

    for m in _INLINE_WONTFIX_RE.finditer(first_content):
        if not _overlaps_any_code(m.start(), m.end(), code_spans):
            has_wontfix = True
            remove_spans.append((m.start(), m.end()))

    for m in _INLINE_RESOLVED_RE.finditer(first_content):
        if not _overlaps_any_code(m.start(), m.end(), code_spans):
            has_resolved_tag = True
            remove_spans.append((m.start(), m.end()))

    if not remove_spans:
        semantic_first = first_content.strip()
    else:
        remove_spans.sort()
        chunks: list[str] = []
        pos = 0
        for s, e in remove_spans:
            if s > pos:
                chunks.append(first_content[pos:s])
            pos = max(pos, e)
        if pos < len(first_content):
            chunks.append(first_content[pos:])
        semantic_first = "".join(chunks).strip()

    return tracked_ref, has_wontfix, has_resolved_tag, has_bare_tracked, semantic_first


def _extract_issue_refs(text: str) -> tuple[str, ...]:
    seen_lower: set[str] = set()
    refs: list[str] = []
    for m in _ISSUE_REF_RE.finditer(text):
        canon = canonicalize_issue_ref(m.group(1))
        low = canon.lower()
        if low not in seen_lower:
            seen_lower.add(low)
            refs.append(canon)
    return tuple(refs)


def _extract_bare_issue_numbers(first_content: str, cont_lines: Sequence[str]) -> tuple[str, ...]:
    """Extract standalone bare `#N` numbers outside fenced blocks and inline code spans."""
    non_fence_parts: list[str] = [first_content]
    ci = 0
    total = len(cont_lines)
    while ci < total:
        fence_end = _find_indented_fence_close(cont_lines, ci)
        if fence_end is not None:
            ci = fence_end + 1
            continue
        non_fence_parts.append(cont_lines[ci])
        ci += 1
    scan_text = "\n".join(non_fence_parts)
    code_spans = _find_inline_code_spans(scan_text)
    seen: set[str] = set()
    nums: list[str] = []
    for m in _BARE_ISSUE_NUM_RE.finditer(scan_text):
        if _overlaps_any_code(m.start(), m.end(), code_spans):
            continue
        num = str(int(m.group(1)))
        if num not in seen:
            seen.add(num)
            nums.append(num)
    return tuple(nums)


def _normalize_single_issue_arg(raw_ref: str, *, default_repo: str | None) -> str:
    s = str(raw_ref).strip()
    if not s:
        raise ValidationError("--issue 参数不能为空")
    canon = canonicalize_issue_ref(s)
    if _FULL_ISSUE_REF_ONLY_RE.fullmatch(canon):
        return canon
    bare = s[1:] if s.startswith("#") else s
    if bare and all(("0" <= ch <= "9") or ("\uFF10" <= ch <= "\uFF19") for ch in bare):
        num = int(bare)
        if num >= 1:
            if not default_repo:
                raise ValidationError(
                    f"当前非单仓上下文，无法自动补全裸需求号 {raw_ref!r}，请使用全限定 <owner/repo#{num}>"
                )
            return canonicalize_issue_ref(f"{default_repo}#{num}")
    raise ValidationError(f"非法需求号格式：{raw_ref!r}（应为 owner/repo#N，或单仓上下文下的 #N / N）")


def _normalize_bare_refs_in_add_text(text: str, *, default_repo: str | None) -> str:
    """Normalize standalone bare `#N` outside fenced blocks & inline code spans to `default_repo#N`."""
    lines = text.split("\n")
    out_parts: list[str] = []
    plain_buf: list[str] = []
    fence_char: str | None = None
    fence_len = 0

    def _flush_plain() -> None:
        if not plain_buf:
            return
        chunk = "\n".join(plain_buf)
        plain_buf.clear()
        code_spans = _find_inline_code_spans(chunk)
        pieces: list[str] = []
        pos = 0
        for m in _BARE_ISSUE_NUM_RE.finditer(chunk):
            if _overlaps_any_code(m.start(), m.end(), code_spans):
                continue
            num = str(int(m.group(1)))
            if not default_repo:
                raise ValidationError(
                    f"当前非单仓上下文，便签正文包含未限定仓库前缀的裸需求号 #{num}，请写明全限定 <owner/repo#{num}>"
                )
            pieces.append(chunk[pos : m.start()])
            pieces.append(f"{default_repo}#{num}")
            pos = m.end()
        pieces.append(chunk[pos:])
        out_parts.append("".join(pieces))

    for line in lines:
        if fence_char is not None:
            out_parts.append(line)
            if re.match(rf"^[ \t]*{re.escape(fence_char)}{{{fence_len},}}\s*$", line):
                fence_char = None
                fence_len = 0
            continue
        m_fence = _FENCE_OPEN_RE.match(line) or _INDENTED_FENCE_OPEN_RE.match(line)
        if m_fence:
            marker, info = m_fence.group(1), m_fence.group(2)
            if not (marker[0] == "`" and "`" in info):
                _flush_plain()
                fence_char, fence_len = marker[0], len(marker)
                out_parts.append(line)
                continue
        plain_buf.append(line)
    if fence_char is not None:
        raise ValidationError("--add 便签内容包含未闭合的代码围栏，请补齐闭合围栏后再追加")
    _flush_plain()
    return "\n".join(out_parts)


def _opens_fence(line: str) -> tuple[str, int] | None:
    m_fence = _FENCE_OPEN_RE.match(line) or _INDENTED_FENCE_OPEN_RE.match(line)
    if not m_fence:
        return None
    marker, info = m_fence.group(1), m_fence.group(2)
    if marker[0] == "`" and "`" in info:
        return None
    return marker[0], len(marker)


def _format_add_note_lines(norm_text: str, *, eff_date: str, norm_issue: str | None) -> tuple[str, ...]:
    """Render normalized `--add` content into a single list item that round-trips cleanly."""
    src_lines = norm_text.split("\n")
    if _opens_fence(src_lines[0]) is not None:
        first_summary = "代码片段"
        tail_lines = src_lines
    else:
        first_summary = src_lines[0].strip()
        tail_lines = src_lines[1:]

    head = f"- [{eff_date}] `{norm_issue}` | {first_summary}" if norm_issue else f"- [{eff_date}] {first_summary}"
    cont_lines: list[str] = []
    fchar: str | None = None
    flen = 0
    for ln in tail_lines:
        if fchar is not None:
            if re.match(rf"^[ \t]*{re.escape(fchar)}{{{flen},}}\s*$", ln):
                cont_lines.append(f"  {ln.strip()}")
                fchar = None
                flen = 0
            elif ln.strip():
                cont_lines.append(f"  {ln}")
            else:
                cont_lines.append("")
            continue
        if not ln.strip():
            continue
        opened = _opens_fence(ln)
        if opened is not None:
            fchar, flen = opened
            cont_lines.append(f"  {ln.lstrip()}")
            continue
        cont_lines.append(f"  {ln.strip()}")
    return tuple([head, *cont_lines])


def _strip_issue_ref_segments(text: str) -> str:
    cur = _LEADING_REFS_SEGMENT_RE.sub("", text.strip()).strip()
    cur = _PAREN_ONLY_REFS_RE.sub("", cur)
    parts = [p.strip() for p in cur.split("|")]
    kept_parts: list[str] = []
    for part in parts:
        if not part:
            continue
        bare = re.sub(
            r"(?:`?[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+#[0-9\uFF10-\uFF19]+`?|\s|[,，、])+",
            "",
            part,
        )
        if not bare:
            continue
        kept_parts.append(part)
    joined = " | ".join(kept_parts)
    joined = re.sub(r"\s+", " ", joined).strip()
    return _EDGE_PUNCT_RE.sub("", joined).strip()


def _extract_raw_body(raw_remainder: str) -> str:
    s = raw_remainder.strip()
    m = _LEADING_PIPE_REFS_RE.match(s) or _LEADING_REFS_SEGMENT_RE.match(s)
    cur = s[m.end() :].strip() if m else s
    spans = _find_inline_code_spans(cur)
    return _PAREN_ONLY_REFS_RE.sub(
        lambda pm: (
            pm.group(0)
            if any(cs < pm.end() and pm.start() < ce and not (pm.start() < cs and ce < pm.end()) for cs, ce in spans)
            else ""
        ),
        cur,
    ).strip()


RETRO_NOTE_DIMENSIONS = ("工程/引擎", "流程/方法论", "个人/配置")
_DIMENSION_ALIASES = {
    alias: name
    for name, aliases in zip(RETRO_NOTE_DIMENSIONS, (
        ("工程", "引擎", "engineering", "engine"),
        ("流程", "方法论", "loop", "workflow", "methodology"),
        ("个人", "配置", "personal", "config"),
    ))
    for alias in (name, *aliases)
}
_DIMENSION_MARKER = re.compile(
    r"\[维度\s*[:：]([^\]]*)\]|(?:^|\|)\s*维度\s*[:：]([^|\[]*)(?=\||\[维度\s*[:：]|$)"
)


def normalize_dimension(value: str) -> str:
    name = _DIMENSION_ALIASES.get(value.strip().casefold())
    if not name:
        raise ValidationError(f"非法复盘维度 {value!r}，请使用 {'、'.join(RETRO_NOTE_DIMENSIONS)}")
    return name


def _extract_dimension(first: str, spans: Sequence[tuple[int, int]]) -> tuple[str, str | None]:
    found = set()
    date = _BRACKET_DATE_PREFIX_RE.match(first)
    start = date.end() if date else 0

    def strip_marker(match):
        if _overlaps_any_code(start + match.start(), start + match.end(), spans):
            return match.group()
        if match[1] is not None:
            found.add(normalize_dimension(match[1]))
        else:
            name = _DIMENSION_ALIASES.get(match[2].strip().casefold())
            if not name:
                return match.group()
            found.add(name)
        return ""

    body = _DIMENSION_MARKER.sub(strip_marker, first[start:]).strip()
    if found and first[start:].startswith("维度"):
        body = body.removeprefix("|").strip()
    body = (first[:start] + body).strip()
    if len(found) > 1:
        raise ValidationError("同一便签不能标记多个不同维度")
    return body, next(iter(found), None)


def _note_id(key: str, dimension: str | None) -> str:
    identity = f"{dimension}\0{key}" if dimension else key
    return f"n-{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:10]}"


def _parse_single_note(lines: tuple[str, ...], *, preview_line: int | None = None) -> ParsedNote:
    m_bullet = _BULLET_LINE_RE.match(lines[0])
    assert m_bullet is not None
    first_content = m_bullet.group(2).strip()
    cont_lines = tuple(lines[1:])

    has_checkbox_closed = False
    had_open_checkbox = False
    if _CHECKBOX_CLOSED_RE.match(first_content):
        has_checkbox_closed = True
        first_content = _CHECKBOX_CLOSED_RE.sub("", first_content, count=1).strip()
    elif _CHECKBOX_OPEN_RE.match(first_content):
        had_open_checkbox = True
        first_content = _CHECKBOX_OPEN_RE.sub("", first_content, count=1).strip()

    non_fence_cont = []
    ci = 0
    while ci < len(cont_lines):
        end = _find_indented_fence_close(cont_lines, ci)
        if end is not None:
            ci = end + 1
            continue
        non_fence_cont.append(cont_lines[ci])
        ci += 1
    scan_text = "\n".join((first_content, *non_fence_cont))
    code_spans = _find_inline_code_spans(scan_text)

    disposition: DispositionStatus = "open"
    tracked_ref, has_wontfix, has_resolved_tag, has_bare_tracked, semantic_first = _extract_inline_markers(
        first_content, code_spans
    )
    dimension_warning = None
    try:
        semantic_first, dimension = _extract_dimension(
            semantic_first, _find_inline_code_spans("\n".join((semantic_first, *non_fence_cont)))
        )
    except ValidationError as exc:
        if preview_line is None:
            raise
        dimension = None
        dimension_warning = f"第 {preview_line} 行 {exc}，按未分类保留。写入前请修正维度。"
    inline_warning: str | None = None

    if tracked_ref is not None:
        disposition = "tracked"
    elif has_wontfix:
        disposition = "wontfix"
    elif has_resolved_tag or has_checkbox_closed:
        disposition = "resolved"

    if has_bare_tracked and disposition == "open":
        inline_warning = f"检测到缺少追踪单号的 [已转单] 标记，已保守保留条目：{lines[0]}"

    full_for_refs = "\n".join((semantic_first, *non_fence_cont))
    issue_refs = _extract_issue_refs(full_for_refs)
    bare_issue_nums = _extract_bare_issue_numbers(semantic_first, cont_lines)

    date_val: str | None = None
    remainder = semantic_first
    raw_remainder = semantic_first
    m_bdate = _BRACKET_DATE_PREFIX_RE.match(remainder)
    if m_bdate:
        date_val = m_bdate.group(1).strip()
        remainder = remainder[m_bdate.end() :].strip()
        raw_remainder = remainder
    else:
        m_bold = _BOLD_PREFIX_RE.match(remainder)
        if m_bold:
            bold_inner = m_bold.group(1).strip()
            bold_tail = m_bold.group(2).strip()
            m_bd = _BOLD_DATE_RE.match(bold_inner)
            if m_bd:
                date_val = m_bd.group(1).strip()
                bold_rest = bold_inner[m_bd.end() :].strip()
                if bold_rest and bold_tail:
                    remainder = (
                        f"{bold_rest}{bold_tail}"
                        if bold_tail.startswith(("：", ":", "（", "(", "|"))
                        else f"{bold_rest} {bold_tail}"
                    )
                else:
                    remainder = bold_rest or bold_tail
                raw_remainder = remainder
            else:
                remainder = (
                    f"{bold_inner}{bold_tail}"
                    if bold_tail.startswith(("：", ":", "（", "(", "|"))
                    else f"{bold_inner} {bold_tail}".strip()
                )
        else:
            m_pdate = _PLAIN_DATE_PREFIX_RE.match(remainder)
            if m_pdate:
                date_val = m_pdate.group(1).strip()
                remainder = remainder[m_pdate.end() :].strip()
                raw_remainder = remainder

    clean_body = _strip_issue_ref_segments(remainder)
    if not clean_body:
        clean_body = re.sub(r"\s+", " ", semantic_first).strip()
    raw_body = _extract_raw_body(raw_remainder)

    spans = _find_inline_code_spans(full_for_refs)
    stage_match = next((m for m in _STAGE_HINT_RE.finditer(full_for_refs)
                        if not _overlaps_any_code(m.start(), m.start(1), spans)), None)
    stage_hint = stage_match.group(1).strip() if stage_match else None

    cont_norm = " ".join(line.strip() for line in cont_lines if line.strip())
    dedup_basis = f"{clean_body}\n{cont_norm}" if cont_norm else clean_body
    dedup_key = re.sub(r"\s+", " ", dedup_basis).strip().casefold()
    if not dedup_key:
        dedup_key = re.sub(r"\s+", " ", "\n".join(lines)).strip().casefold()

    return ParsedNote(
        note_id=_note_id(dedup_key, dimension),
        dimension=dimension,
        raw_lines=lines,
        clean_body=clean_body,
        raw_body=raw_body,
        continuation_lines=cont_lines,
        date=date_val,
        issue_refs=issue_refs,
        stage_hint=stage_hint,
        disposition=disposition,
        tracked_ref=tracked_ref,
        inline_warning=inline_warning,
        dimension_warning=dimension_warning,
        dedup_key=dedup_key,
        had_open_checkbox=had_open_checkbox,
        bare_issue_nums=bare_issue_nums,
    )


def parse_retro_notes_text(text: str, *, preview: bool = False) -> list[_FreeBlock | ParsedNote]:
    """Parse LF-normalized retro-notes Markdown into ordered free blocks and note items."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]
    if not lines:
        return []

    blocks: list[_FreeBlock | ParsedNote] = []
    free_buf: list[str] = []
    fence_buf: list[str] = []
    fence_char: str | None = None
    fence_len = 0

    def _flush_free() -> None:
        if free_buf:
            blocks.append(_FreeBlock(lines=tuple(free_buf), is_fenced=False))
            free_buf.clear()

    def _flush_fence() -> None:
        if fence_buf:
            blocks.append(_FreeBlock(lines=tuple(fence_buf), is_fenced=True))
            fence_buf.clear()

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if fence_char is not None:
            fence_buf.append(line)
            if re.match(rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}\s*$", line):
                _flush_fence()
                fence_char = None
                fence_len = 0
            i += 1
            continue

        m_fence = _FENCE_OPEN_RE.match(line)
        if m_fence:
            marker, info = m_fence.group(1), m_fence.group(2)
            if not (marker[0] == "`" and "`" in info):
                _flush_free()
                fence_char, fence_len = marker[0], len(marker)
                fence_buf.append(line)
                i += 1
                continue

        if not _HRULE_RE.match(line) and _BULLET_LINE_RE.match(line):
            _flush_free()
            preview_line = i + 1 if preview else None
            item_lines = [line]
            i += 1
            legacy_id = None
            while i < n:
                start = i
                while start < n and not lines[start].strip():
                    start += 1
                if start == n or not lines[start].startswith(("  ", "\t")):
                    break
                fence_end = _find_indented_fence_close(lines, start)
                if start > i:
                    if fence_end is None:
                        break
                    if legacy_id is None:
                        legacy_id = _parse_single_note(tuple(item_lines), preview_line=preview_line).note_id
                if fence_end is not None:
                    item_lines.extend(lines[i : fence_end + 1])
                    i = fence_end + 1
                    continue
                item_lines.append(lines[i])
                i += 1
            blocks.append(replace(_parse_single_note(tuple(item_lines), preview_line=preview_line), legacy_note_id=legacy_id))
            continue

        free_buf.append(line)
        i += 1

    _flush_fence()
    _flush_free()
    return blocks


def parse_cli_dispositions(
    *,
    resolve_ids: Sequence[str] = (),
    track_specs: Sequence[str] = (),
    wontfix_ids: Sequence[str] = (),
) -> dict[str, _CliDisposition]:
    """Validate and merge CLI disposition arguments (Stage A strict validation)."""
    out: dict[str, _CliDisposition] = {}

    def _register(note_id: str, disp: _CliDisposition) -> None:
        existing = out.get(note_id)
        if existing is not None and existing != disp:
            raise ValidationError(f"复盘笔记 ID {note_id!r} 指定了冲突的处置方式：{existing.disposition} vs {disp.disposition}")
        out[note_id] = disp

    for raw_id in resolve_ids:
        nid = str(raw_id).strip()
        if not nid:
            raise ValidationError("--resolve-id 参数不能为空")
        _register(nid, _CliDisposition(disposition="resolved"))

    for raw_id in wontfix_ids:
        nid = str(raw_id).strip()
        if not nid:
            raise ValidationError("--wontfix-id 参数不能为空")
        _register(nid, _CliDisposition(disposition="wontfix"))

    for raw_spec in track_specs:
        spec = str(raw_spec).strip()
        if "=" not in spec:
            raise ValidationError(f"--track-id 参数格式必须为 <id>=<ref>（缺少 '='）：{raw_spec!r}")
        left, right = spec.split("=", 1)
        nid = left.strip()
        ref = right.strip()
        if not nid:
            raise ValidationError(f"--track-id 缺少笔记 ID：{raw_spec!r}")
        if not ref:
            raise ValidationError(f"--track-id 缺少非空追踪单号 <ref>：{raw_spec!r}")
        _register(nid, _CliDisposition(disposition="tracked", tracked_ref=ref))

    return out


def _collect_group_metadata(group: list[ParsedNote]) -> tuple[str | None, list[str], tuple[str, ...]]:
    merged_refs: list[str] = []
    seen_refs: set[str] = set()
    merged_bare: list[str] = []
    seen_bare: set[str] = set()
    dates: list[str] = []

    for note in group:
        if note.date:
            dates.append(note.date)
        for ref in note.issue_refs:
            low = ref.lower()
            if low not in seen_refs:
                seen_refs.add(low)
                merged_refs.append(ref)
        for num in note.bare_issue_nums:
            if num not in seen_bare:
                seen_bare.add(num)
                merged_bare.append(num)
    return (max(dates) if dates else None), merged_refs, tuple(merged_bare)


def _try_render_merged_note(
    group: list[ParsedNote], *, best_date: str | None, merged_refs: list[str]
) -> tuple[str, ...] | None:
    refs_prefix = ", ".join(f"`{r}`" for r in merged_refs)
    body = group[0].raw_body
    if not body:
        return None
    preserve_open_checkbox = any(n.had_open_checkbox for n in group)

    parts: list[str] = []
    if best_date:
        parts.append(f"[{best_date}]")
    if refs_prefix:
        parts.append(refs_prefix)
    head_prefix = " ".join(parts)

    if head_prefix and refs_prefix:
        payload = f"{head_prefix} | {body}"
    elif head_prefix:
        payload = f"{head_prefix} {body}"
    else:
        payload = body

    needs_open_checkbox = preserve_open_checkbox or (
        not head_prefix and bool(_CHECKBOX_CLOSED_RE.match(payload) or _CHECKBOX_OPEN_RE.match(payload))
    )
    first_line = f"- [ ] {payload}" if needs_open_checkbox else f"- {payload}"
    if group[0].dimension:
        first_line += f" [维度: {group[0].dimension}]"
    candidate = (first_line, *group[0].continuation_lines)
    reparsed = _parse_single_note(candidate)
    expected_refs = {r.lower() for r in merged_refs}
    actual_refs = {r.lower() for r in reparsed.issue_refs}
    if (
        reparsed.disposition != "open"
        or reparsed.note_id != group[0].note_id
        or reparsed.raw_body != group[0].raw_body
        or not expected_refs.issubset(actual_refs)
    ):
        return None
    return candidate


def _collapse_non_fenced_blank_lines(rendered_blocks: list[tuple[bool, tuple[str, ...]]]) -> list[str]:
    out: list[str] = []
    blank_run = 0
    last_was_fenced = False
    for is_fenced, lines in rendered_blocks:
        if is_fenced:
            out.extend(lines)
            blank_run = 0
            last_was_fenced = True
            continue
        last_was_fenced = False
        for line in lines:
            if line == "":
                blank_run += 1
                if blank_run <= 1:
                    out.append(line)
            else:
                blank_run = 0
                out.append(line)
    if not last_was_fenced:
        while out and out[-1] == "":
            out.pop()
    return out


def _matches_issue_filter(
    issue_refs: Sequence[str],
    filter_low: set[str],
    *,
    bare_issue_nums: Sequence[str] = (),
    default_repo: str | None = None,
) -> bool:
    if any(r.lower() in filter_low for r in issue_refs):
        return True
    if default_repo and bare_issue_nums:
        repo_low = default_repo.lower()
        if any(f"{repo_low}#{num}" in filter_low for num in bare_issue_nums):
            return True
    return False


def _plan_transform(
    lf_text: str,
    *,
    needs_encoding_norm: bool,
    preview: bool = False,
    cli_dispositions: dict[str, _CliDisposition],
    issue_filter: list[str],
    default_repo: str | None = None,
) -> tuple[str, dict[str, Any]]:
    blocks = parse_retro_notes_text(lf_text, preview=preview)
    all_notes = [b for b in blocks if isinstance(b, ParsedNote)]

    dimensions: dict[str, str] = {}
    for note in all_notes:
        if note.dimension and note.disposition == "open":
            dimensions.setdefault(note.dedup_key, note.dimension)
    aliases: dict[str, set[str]] = {}
    for idx, note in enumerate(blocks):
        if not isinstance(note, ParsedNote):
            continue
        dim = note.dimension
        if not dim and note.disposition == "open":
            dim = dimensions.get(note.dedup_key)
        nid = _note_id(note.dedup_key, dim)
        for alias in (note.note_id, note.legacy_note_id):
            if alias:
                aliases.setdefault(alias, set()).add(nid)
        blocks[idx] = replace(note, note_id=nid, dimension=dim)
    for alias in cli_dispositions:
        if len(aliases.get(alias, ())) > 1:
            raise ValidationError(f"历史 ID {alias} 对应多条便签，请使用当前完整 ID")
    known_ids = set(aliases)
    missing_ids = [nid for nid in cli_dispositions if nid not in known_ids]
    if missing_ids:
        raise ValidationError(f"未找到指定的复盘笔记 ID：{', '.join(missing_ids)}")

    resolved = {}
    for alias, disposition in cli_dispositions.items():
        current = next(iter(aliases[alias]))
        if current in resolved and resolved[current] != disposition:
            raise ValidationError(f"同一笔记的处置冲突：{alias}")
        resolved[current] = disposition
    cli_dispositions = resolved
    warning_entries: list[tuple[tuple[str, ...], tuple[str, ...], str]] = []
    removed_entries: list[tuple[dict[str, Any], tuple[str, ...]]] = []
    removed_indices: set[int] = set()
    open_groups: dict[str, list[ParsedNote]] = {}
    first_occurrence_idx: dict[str, int] = {}

    for idx, block in enumerate(blocks):
        if not isinstance(block, ParsedNote):
            continue
        if block.dimension_warning:
            warning_entries.append((block.issue_refs, block.bare_issue_nums, block.dimension_warning))
        cli_disp = cli_dispositions.get(block.note_id)
        if cli_disp is not None:
            removed_indices.add(idx)
            removed_entries.append(
                (
                    {
                        "id": block.note_id,
                        "dimension": block.dimension,
                        "disposition": cli_disp.disposition,
                        "tracked_ref": cli_disp.tracked_ref,
                        "source": "cli",
                        "issue_refs": list(block.issue_refs),
                        "text": block.clean_body,
                    },
                    block.bare_issue_nums,
                )
            )
            continue
        if block.disposition != "open":
            removed_indices.add(idx)
            removed_entries.append(
                (
                    {
                        "id": block.note_id,
                        "dimension": block.dimension,
                        "disposition": block.disposition,
                        "tracked_ref": block.tracked_ref,
                        "source": "inline",
                        "issue_refs": list(block.issue_refs),
                        "text": block.clean_body,
                    },
                    block.bare_issue_nums,
                )
            )
            continue
        if block.inline_warning:
            warning_entries.append((block.issue_refs, block.bare_issue_nums, block.inline_warning))
        if block.note_id not in open_groups:
            open_groups[block.note_id] = [block]
            first_occurrence_idx[block.note_id] = idx
        else:
            open_groups[block.note_id].append(block)

    merged_renders: dict[str, tuple[tuple[str, ...], str | None, list[str], tuple[str, ...]]] = {}
    for key, group in open_groups.items():
        if len(group) > 1 and not any(note.dimension_warning for note in group):
            best_date, merged_refs, merged_bare = _collect_group_metadata(group)
            candidate = _try_render_merged_note(group, best_date=best_date, merged_refs=merged_refs)
            if candidate is not None:
                merged_renders[key] = (candidate, best_date, merged_refs, merged_bare)

    deduplicated_count = sum(len(open_groups[key]) - 1 for key in merged_renders)
    total_removed_count = len(removed_entries)
    structural_change = total_removed_count > 0 or deduplicated_count > 0

    preserved_free_blocks = 0
    if not structural_change:
        rendered_text = lf_text
        preserved_free_blocks = sum(1 for b in blocks if isinstance(b, _FreeBlock))
    else:
        rendered_blocks: list[tuple[bool, tuple[str, ...]]] = []
        for idx, block in enumerate(blocks):
            if isinstance(block, _FreeBlock):
                preserved_free_blocks += 1
                rendered_blocks.append((block.is_fenced, block.lines))
                continue
            if idx in removed_indices:
                continue
            if block.note_id in merged_renders:
                if first_occurrence_idx[block.note_id] == idx:
                    rendered_blocks.append((True, merged_renders[block.note_id][0]))
            else:
                rendered_blocks.append((True, block.raw_lines))
        cleaned_lines = _collapse_non_fenced_blank_lines(rendered_blocks)
        rendered_text = ("\n".join(cleaned_lines) + "\n") if cleaned_lines else ""

    changed = structural_change or needs_encoding_norm or (rendered_text != lf_text)

    canon_filter = [_normalize_single_issue_arg(ref, default_repo=default_repo) for ref in issue_filter]
    filter_low = {ref.lower() for ref in canon_filter}

    all_open_views: list[tuple[dict[str, Any], tuple[str, ...]]] = []
    for idx, block in enumerate(blocks):
        if not isinstance(block, ParsedNote) or idx in removed_indices:
            continue
        merged = merged_renders.get(block.note_id)
        if merged is not None:
            if first_occurrence_idx[block.note_id] != idx:
                continue
            raw_lines, date_val, refs_val, bare_val = merged
            merged_count = len(open_groups[block.note_id])
        else:
            raw_lines, date_val, refs_val, bare_val = (
                block.raw_lines,
                block.date,
                list(block.issue_refs),
                block.bare_issue_nums,
            )
            merged_count = 1
        all_open_views.append(
            (
                {
                    "id": block.note_id,
                    "date": date_val,
                    "issue_refs": refs_val,
                    "stage": block.stage_hint,
                    "dimension": block.dimension,
                    "text": block.clean_body,
                    "raw": "\n".join(raw_lines),
                    "merged_count": merged_count,
                },
                bare_val,
            )
        )

    if filter_low:
        visible_open = [
            item
            for item, bare in all_open_views
            if _matches_issue_filter(item["issue_refs"], filter_low, bare_issue_nums=bare, default_repo=default_repo)
        ]
        visible_removed = [
            item
            for item, bare in removed_entries
            if _matches_issue_filter(item["issue_refs"], filter_low, bare_issue_nums=bare, default_repo=default_repo)
        ]
        visible_warnings = [
            msg
            for refs, bare, msg in warning_entries
            if _matches_issue_filter(refs, filter_low, bare_issue_nums=bare, default_repo=default_repo)
        ]
    else:
        visible_open = [item for item, _ in all_open_views]
        visible_removed = [item for item, _ in removed_entries]
        visible_warnings = [msg for _, _, msg in warning_entries]

    summary = {
        "total_parsed": len(all_notes),
        "open_count": len(visible_open),
        "total_open_count": len(all_open_views),
        "removed_count": len(visible_removed),
        "total_removed_count": total_removed_count,
        "deduplicated_count": deduplicated_count,
        "preserved_free_blocks": preserved_free_blocks,
        "open_notes": visible_open,
        "removed_notes": visible_removed,
        "warnings": visible_warnings,
        "changed": changed,
        "issue_filter": canon_filter,
    }
    return rendered_text, summary


def _read_notes_file_bytes(target_path: Path) -> tuple[bool, str, bool]:
    """Read target notes file strictly rejecting symlinks and directories.

    Returns `(exists, lf_text, needs_encoding_norm)`.
    """
    _reject_symlink(target_path, label="复盘笔记文件")
    if not target_path.exists():
        return False, "", False
    if not target_path.is_file():
        raise ValidationError(f"复盘笔记路径不是普通文件：{target_path}")
    try:
        raw_bytes = target_path.read_bytes()
    except OSError as exc:
        raise ValidationError(f"读取复盘笔记文件失败：{target_path}（{exc}）") from exc
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    try:
        decoded = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValidationError(f"复盘笔记文件不是合法 UTF-8 编码：{target_path}（{exc}）") from exc
    has_cr = "\r" in decoded
    lf_text = decoded.replace("\r\n", "\n").replace("\r", "\n")
    return True, lf_text, (has_bom or has_cr)


def add_retro_note(
    content: str,
    *,
    issue_ref: str | None = None,
    file_path: str | Path | None = None,
    loop_home: str | Path | None = None,
    default_repo: str | None = None,
    date_str: str | None = None,
    dimension: str | None = None,
) -> dict[str, Any]:
    """Validate and atomically append a standard list note under `file_lock` with symlink rejection."""
    raw_text = (content or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw_text:
        raise ValidationError("--add 便签内容不能为空")

    norm_issue = _normalize_single_issue_arg(issue_ref, default_repo=default_repo) if issue_ref is not None else None
    norm_text = _normalize_bare_refs_in_add_text(raw_text, default_repo=default_repo)

    eff_date = (date_str or datetime.now().strftime("%Y-%m-%d")).strip()
    if dimension is not None:
        dimension = normalize_dimension(dimension)
        first, sep, tail = norm_text.partition("\n")
        head, inline = _extract_dimension(first, _find_inline_code_spans(norm_text))
        if inline and inline != dimension:
            raise ValidationError("--dimension 与行内维度标记冲突")
        norm_text = head + sep + tail
    item_lines = _format_add_note_lines(norm_text, eff_date=eff_date, norm_issue=norm_issue)
    if dimension is not None:
        item_lines = (f"{item_lines[0]} [维度: {dimension}]", *item_lines[1:])
    item_text = "\n".join(item_lines)
    reparsed_blocks = parse_retro_notes_text(item_text + "\n")
    if len(reparsed_blocks) != 1 or not isinstance(reparsed_blocks[0], ParsedNote):
        raise ValidationError("新增复盘笔记格式无法作为单条完整便签回读，请检查代码围栏长度或换行格式")
    parsed_added = reparsed_blocks[0]
    if parsed_added.disposition != "open":
        raise ValidationError(
            "新增复盘笔记包含未转义的闭环标记（如 [已处理]、[不处理]、[已转单: ...]），"
            "会导致下次 --apply 被自动移除；如需引用字面量请用反引号包裹"
        )
    if parsed_added.bare_issue_nums:
        bare_list = ", ".join(f"#{n}" for n in parsed_added.bare_issue_nums)
        raise ValidationError(f"新增复盘笔记回读检测到未规范化的裸需求号：{bare_list}")

    target_path = Path(file_path) if file_path is not None else default_retro_notes_path(loop_home)
    lock_path = retro_notes_lock_path(target_path)
    _reject_symlink(target_path, label="复盘笔记文件")
    _reject_symlink(lock_path, label="复盘笔记锁文件")
    if target_path.exists() and not target_path.is_file():
        raise ValidationError(f"复盘笔记路径不是普通文件：{target_path}")

    try:
        with file_lock(lock_path):
            _reject_symlink(target_path, label="复盘笔记文件")
            _reject_symlink(lock_path, label="复盘笔记锁文件")
            live_exists, live_lf_text, _ = _read_notes_file_bytes(target_path)
            if not live_exists or not live_lf_text:
                new_text = item_text + "\n"
            else:
                parse_retro_notes_text(live_lf_text)
                prefix = live_lf_text if live_lf_text.endswith("\n") else (live_lf_text + "\n")
                new_text = prefix + item_text + "\n"
            atomic_write_text(target_path, new_text, newline="\n")
    except TimeoutError as exc:
        raise CommitStageError(
            f"获取复盘笔记写锁超时（{lock_path}）：{exc}",
            exit_code=3,
            stage="B",
            issue_ref=str(target_path),
            recovery="请稍后重试 loop retro notes --add",
            cause=exc,
        ) from exc
    except OSError as exc:
        raise CommitStageError(
            f"写入复盘笔记失败（{target_path}）：{exc}",
            exit_code=3,
            stage="B",
            issue_ref=str(target_path),
            recovery="请排查磁盘空间或文件占用后重试 loop retro notes --add",
            cause=exc,
        ) from exc

    return {
        "ok": True,
        "action": "add",
        "path": str(target_path),
        "exists": True,
        "written": True,
        "changed": True,
        "default_repo": default_repo,
        "added_note": {
            "id": parsed_added.note_id,
            "date": parsed_added.date,
            "dimension": parsed_added.dimension,
            "issue_refs": list(parsed_added.issue_refs),
            "text": parsed_added.clean_body,
            "raw": item_text,
        },
    }


def process_retro_notes(
    *,
    file_path: str | Path | None = None,
    loop_home: str | Path | None = None,
    issue_filter: Sequence[str] = (),
    dimension_filter: Sequence[str] = (),
    resolve_ids: Sequence[str] = (),
    track_specs: Sequence[str] = (),
    wontfix_ids: Sequence[str] = (),
    apply: bool = False,
    default_repo: str | None = None,
) -> dict[str, Any]:
    """Preview or atomically apply closure cleanup and deduplication on `retro-notes.md`."""
    dims = list(dict.fromkeys(normalize_dimension(d) for d in dimension_filter))
    if dims and apply:
        raise ValidationError("--dimension 与 --apply 互斥")
    cleaned_issues = [str(ref).strip() for ref in issue_filter if str(ref).strip()]
    if apply and cleaned_issues:
        raise ValidationError("--issue 只读过滤参数与 --apply 互斥，请移除 --issue 后再执行 --apply")

    norm_issues = [_normalize_single_issue_arg(r, default_repo=default_repo) for r in cleaned_issues]

    cli_dispositions = parse_cli_dispositions(
        resolve_ids=resolve_ids,
        track_specs=track_specs,
        wontfix_ids=wontfix_ids,
    )
    target_path = Path(file_path) if file_path is not None else default_retro_notes_path(loop_home)
    exists, lf_text, needs_encoding_norm = _read_notes_file_bytes(target_path)

    if not exists:
        if cli_dispositions:
            missing = ", ".join(cli_dispositions.keys())
            raise ValidationError(f"复盘笔记文件不存在，未找到指定的复盘笔记 ID：{missing}")
        return {
            "ok": True,
            "path": str(target_path),
            "exists": False,
            "apply": apply,
            "changed": False,
            "written": False,
            "issue_filter": norm_issues,
            "dimension_filter": dims,
            "by_dimension": {},
            "total_parsed": 0,
            "open_count": 0,
            "total_open_count": 0,
            "removed_count": 0,
            "total_removed_count": 0,
            "deduplicated_count": 0,
            "preserved_free_blocks": 0,
            "open_notes": [],
            "removed_notes": [],
            "warnings": [],
        }

    rendered_text, summary = _plan_transform(
        lf_text,
        preview=not apply and not cli_dispositions,
        needs_encoding_norm=needs_encoding_norm,
        cli_dispositions=cli_dispositions,
        issue_filter=norm_issues,
        default_repo=default_repo,
    )

    written = False
    if apply and summary["changed"]:
        lock_path = retro_notes_lock_path(target_path)
        _reject_symlink(target_path, label="复盘笔记文件")
        _reject_symlink(lock_path, label="复盘笔记锁文件")
        try:
            with file_lock(lock_path):
                _reject_symlink(target_path, label="复盘笔记文件")
                _reject_symlink(lock_path, label="复盘笔记锁文件")
                live_exists, live_lf_text, live_needs_norm = _read_notes_file_bytes(target_path)
                if not live_exists:
                    if cli_dispositions:
                        missing = ", ".join(cli_dispositions.keys())
                        raise ValidationError(f"复盘笔记文件不存在，未找到指定的复盘笔记 ID：{missing}")
                    summary["changed"] = False
                    exists = False
                else:
                    rendered_text, summary = _plan_transform(
                        live_lf_text,
                        needs_encoding_norm=live_needs_norm,
                        cli_dispositions=cli_dispositions,
                        issue_filter=norm_issues,
                        default_repo=default_repo,
                    )
                    if summary["changed"]:
                        atomic_write_text(target_path, rendered_text, newline="\n")
                        written = True
        except TimeoutError as exc:
            raise CommitStageError(
                f"获取复盘笔记写锁超时（{lock_path}）：{exc}",
                exit_code=3,
                stage="B",
                issue_ref=str(target_path),
                recovery="请稍后重试 loop retro notes --apply",
                cause=exc,
            ) from exc
        except OSError as exc:
            raise CommitStageError(
                f"写入复盘笔记失败（{target_path}）：{exc}",
                exit_code=3,
                stage="B",
                issue_ref=str(target_path),
                recovery="请排查磁盘空间或文件占用后重试 loop retro notes --apply",
                cause=exc,
            ) from exc

    summary["dimension_filter"] = dims
    if dims:
        for kind in ("open", "removed"):
            key = kind + "_notes"
            summary[key] = [n for n in summary[key] if n["dimension"] in dims]
            summary[kind + "_count"] = len(summary[key])
    counts: dict[str, int] = {}
    for note in summary["open_notes"]:
        name = note["dimension"] or "未分类"
        counts[name] = counts.get(name, 0) + 1
    summary["by_dimension"] = counts
    return {
        "ok": True,
        "path": str(target_path),
        "exists": exists,
        "apply": apply,
        "written": written,
        **summary,
    }
