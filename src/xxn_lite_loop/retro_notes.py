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
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .commit_errors import CommitStageError
from .file_locks import atomic_write_text, file_lock
from .paths import active_loop_home
from .schema import ValidationError
from .write_log import canonicalize_issue_ref

__all__ = [
    "DispositionStatus",
    "ParsedNote",
    "default_retro_notes_path",
    "parse_cli_dispositions",
    "parse_retro_notes_text",
    "process_retro_notes",
    "retro_notes_lock_path",
]

DispositionStatus = Literal["open", "resolved", "tracked", "wontfix"]

_HRULE_RE = re.compile(r"^\s*([-*_])(?:\s*\1){2,}\s*$")
_BULLET_LINE_RE = re.compile(r"^([-*+])\s+(.*)$")
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")

_CHECKBOX_CLOSED_RE = re.compile(r"^\[[xX]\](?:\s+|$)")
_CHECKBOX_OPEN_RE = re.compile(r"^\[ \](?:\s+|$)")

_INLINE_RESOLVED_RE = re.compile(r"\[\s*已处理\s*\]")
_INLINE_WONTFIX_RE = re.compile(r"\[\s*不处理\s*\]")
_INLINE_TRACKED_RE = re.compile(r"\[\s*已转单(?:\s*[:：]\s*|\s+)([^\]]+?)\s*\]")
_INLINE_TRACKED_BARE_RE = re.compile(r"\[\s*已转单[\s:：]*\]")

_ISSUE_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_.\-/])([A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+#[0-9\uFF10-\uFF19]+)(?![A-Za-z0-9_])"
)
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
    continuation_lines: tuple[str, ...]
    date: str | None
    issue_refs: tuple[str, ...]
    stage_hint: str | None
    disposition: DispositionStatus
    tracked_ref: str | None
    inline_warning: str | None
    dedup_key: str
    had_open_checkbox: bool = False


@dataclass(frozen=True)
class _CliDisposition:
    disposition: Literal["resolved", "tracked", "wontfix"]
    tracked_ref: str | None = None


def default_retro_notes_path(loop_home: str | Path | None = None) -> Path:
    base = Path(loop_home) if loop_home is not None else Path(active_loop_home())
    return base / "state" / "retro-notes.md"


def retro_notes_lock_path(target_path: Path) -> Path:
    p = Path(target_path)
    return p.parent / f"{p.name}.lock"


def _reject_symlink(path: Path, *, label: str) -> None:
    if path.is_symlink():
        raise ValidationError(f"{label}不允许为符号链接：{path}")


def _split_inline_code_segments(text: str) -> list[tuple[bool, str]]:
    """Split text into `(is_code_span, segment)` preserving CommonMark backtick spans verbatim."""
    segments: list[tuple[bool, str]] = []
    plain_start = 0
    i = 0
    n = len(text)
    while i < n:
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
            if i > plain_start:
                segments.append((False, text[plain_start:i]))
            segments.append((True, text[i:close_idx]))
            i = close_idx
            plain_start = close_idx
        else:
            i = tick_end
    if plain_start < n:
        segments.append((False, text[plain_start:]))
    return segments


def _clean_tracked_ref(raw_ref: str) -> str:
    return raw_ref.strip().strip(":：").strip()


def _extract_inline_markers(first_content: str) -> tuple[str | None, bool, bool, bool, str]:
    """Scan non-code segments for inline closure tags and return stripped semantic text."""
    tracked_ref: str | None = None
    has_wontfix = False
    has_resolved_tag = False
    has_bare_tracked = False
    rebuilt: list[str] = []

    for is_code, seg in _split_inline_code_segments(first_content):
        if is_code:
            rebuilt.append(seg)
            continue

        def _handle_tracked(match: re.Match[str]) -> str:
            nonlocal tracked_ref, has_bare_tracked
            cleaned = _clean_tracked_ref(match.group(1))
            if cleaned:
                if tracked_ref is None:
                    tracked_ref = cleaned
                return ""
            has_bare_tracked = True
            return match.group(0)

        out_seg = _INLINE_TRACKED_RE.sub(_handle_tracked, seg)
        if _INLINE_TRACKED_BARE_RE.search(out_seg):
            has_bare_tracked = True
        if _INLINE_WONTFIX_RE.search(out_seg):
            has_wontfix = True
            out_seg = _INLINE_WONTFIX_RE.sub("", out_seg)
        if _INLINE_RESOLVED_RE.search(out_seg):
            has_resolved_tag = True
            out_seg = _INLINE_RESOLVED_RE.sub("", out_seg)
        rebuilt.append(out_seg)

    return tracked_ref, has_wontfix, has_resolved_tag, has_bare_tracked, "".join(rebuilt).strip()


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


def _parse_single_note(lines: tuple[str, ...]) -> ParsedNote:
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

    disposition: DispositionStatus = "open"
    tracked_ref, has_wontfix, has_resolved_tag, has_bare_tracked, semantic_first = _extract_inline_markers(
        first_content
    )
    inline_warning: str | None = None

    if tracked_ref is not None:
        disposition = "tracked"
    elif has_wontfix:
        disposition = "wontfix"
    elif has_resolved_tag or has_checkbox_closed:
        disposition = "resolved"

    if has_bare_tracked and disposition == "open":
        inline_warning = f"检测到缺少追踪单号的 [已转单] 标记，已保守保留条目：{lines[0]}"

    full_for_refs = "\n".join((semantic_first, *cont_lines))
    issue_refs = _extract_issue_refs(full_for_refs)

    date_val: str | None = None
    remainder = semantic_first
    m_bdate = _BRACKET_DATE_PREFIX_RE.match(remainder)
    if m_bdate:
        date_val = m_bdate.group(1).strip()
        remainder = remainder[m_bdate.end() :].strip()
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

    clean_body = _strip_issue_ref_segments(remainder)
    if not clean_body:
        clean_body = re.sub(r"\s+", " ", semantic_first).strip()

    stage_match = _STAGE_HINT_RE.search(clean_body)
    stage_hint = stage_match.group(1).strip() if stage_match else None

    cont_norm = " ".join(line.strip() for line in cont_lines if line.strip())
    dedup_basis = f"{clean_body}\n{cont_norm}" if cont_norm else clean_body
    dedup_key = re.sub(r"\s+", " ", dedup_basis).strip().casefold()
    if not dedup_key:
        dedup_key = re.sub(r"\s+", " ", "\n".join(lines)).strip().casefold()

    note_id = f"n-{hashlib.sha256(dedup_key.encode('utf-8')).hexdigest()[:10]}"
    return ParsedNote(
        note_id=note_id,
        raw_lines=lines,
        clean_body=clean_body,
        continuation_lines=cont_lines,
        date=date_val,
        issue_refs=issue_refs,
        stage_hint=stage_hint,
        disposition=disposition,
        tracked_ref=tracked_ref,
        inline_warning=inline_warning,
        dedup_key=dedup_key,
        had_open_checkbox=had_open_checkbox,
    )


def parse_retro_notes_text(text: str) -> list[_FreeBlock | ParsedNote]:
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
            item_lines = [line]
            i += 1
            while i < n and lines[i].startswith(("  ", "\t")) and lines[i].strip():
                item_lines.append(lines[i])
                i += 1
            blocks.append(_parse_single_note(tuple(item_lines)))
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


def _collect_group_metadata(group: list[ParsedNote]) -> tuple[str | None, list[str], list[str]]:
    merged_refs: list[str] = []
    seen_refs: set[str] = set()
    dates: list[str] = []
    cont_lines: list[str] = []
    seen_cont: set[str] = set()

    for note in group:
        if note.date:
            dates.append(note.date)
        for ref in note.issue_refs:
            low = ref.lower()
            if low not in seen_refs:
                seen_refs.add(low)
                merged_refs.append(ref)
        for cline in note.continuation_lines:
            key = cline.strip()
            if key and key not in seen_cont:
                seen_cont.add(key)
                cont_lines.append(cline)
    return (max(dates) if dates else None), merged_refs, cont_lines


def _render_merged_note(group: list[ParsedNote]) -> tuple[str, ...]:
    if len(group) == 1:
        return group[0].raw_lines

    best_date, merged_refs, cont_lines = _collect_group_metadata(group)
    refs_prefix = ", ".join(f"`{r}`" for r in merged_refs)
    body = group[0].clean_body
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
    candidate = (first_line, *cont_lines)
    reparsed = _parse_single_note(candidate)
    if reparsed.disposition != "open" or reparsed.note_id != group[0].note_id:
        return group[0].raw_lines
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


def _matches_issue_filter(issue_refs: Sequence[str], filter_low: set[str]) -> bool:
    return any(r.lower() in filter_low for r in issue_refs)


def _plan_transform(
    lf_text: str,
    *,
    needs_encoding_norm: bool,
    cli_dispositions: dict[str, _CliDisposition],
    issue_filter: list[str],
) -> tuple[str, dict[str, Any]]:
    blocks = parse_retro_notes_text(lf_text)
    all_notes = [b for b in blocks if isinstance(b, ParsedNote)]

    known_ids = {note.note_id for note in all_notes}
    missing_ids = [nid for nid in cli_dispositions if nid not in known_ids]
    if missing_ids:
        raise ValidationError(f"未找到指定的复盘笔记 ID：{', '.join(missing_ids)}")

    warning_entries: list[tuple[tuple[str, ...], str]] = []
    removed_entries: list[dict[str, Any]] = []
    open_groups: dict[str, list[ParsedNote]] = {}
    first_occurrence_idx: dict[str, int] = {}

    for idx, block in enumerate(blocks):
        if not isinstance(block, ParsedNote):
            continue
        cli_disp = cli_dispositions.get(block.note_id)
        if cli_disp is not None:
            removed_entries.append(
                {
                    "id": block.note_id,
                    "disposition": cli_disp.disposition,
                    "tracked_ref": cli_disp.tracked_ref,
                    "source": "cli",
                    "issue_refs": list(block.issue_refs),
                    "text": block.clean_body,
                }
            )
            continue
        if block.disposition != "open":
            removed_entries.append(
                {
                    "id": block.note_id,
                    "disposition": block.disposition,
                    "tracked_ref": block.tracked_ref,
                    "source": "inline",
                    "issue_refs": list(block.issue_refs),
                    "text": block.clean_body,
                }
            )
            continue
        if block.inline_warning:
            warning_entries.append((block.issue_refs, block.inline_warning))
        if block.dedup_key not in open_groups:
            open_groups[block.dedup_key] = [block]
            first_occurrence_idx[block.dedup_key] = idx
        else:
            open_groups[block.dedup_key].append(block)

    deduplicated_count = sum(len(g) - 1 for g in open_groups.values() if len(g) > 1)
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
            if block.dedup_key in first_occurrence_idx and first_occurrence_idx[block.dedup_key] == idx:
                rendered_blocks.append((False, _render_merged_note(open_groups[block.dedup_key])))
        cleaned_lines = _collapse_non_fenced_blank_lines(rendered_blocks)
        rendered_text = ("\n".join(cleaned_lines) + "\n") if cleaned_lines else ""

    changed = structural_change or needs_encoding_norm or (rendered_text != lf_text)

    canon_filter = [canonicalize_issue_ref(ref) for ref in issue_filter]
    filter_low = {ref.lower() for ref in canon_filter}

    all_open_views: list[dict[str, Any]] = []
    for group in open_groups.values():
        merged_lines = _render_merged_note(group)
        best_date, merged_refs, _ = _collect_group_metadata(group)
        rep = group[0]
        all_open_views.append(
            {
                "id": rep.note_id,
                "date": best_date,
                "issue_refs": merged_refs,
                "stage": rep.stage_hint,
                "text": rep.clean_body,
                "raw": "\n".join(merged_lines),
                "merged_count": len(group),
            }
        )

    if filter_low:
        visible_open = [item for item in all_open_views if _matches_issue_filter(item["issue_refs"], filter_low)]
        visible_removed = [item for item in removed_entries if _matches_issue_filter(item["issue_refs"], filter_low)]
        visible_warnings = [msg for refs, msg in warning_entries if _matches_issue_filter(refs, filter_low)]
    else:
        visible_open = all_open_views
        visible_removed = removed_entries
        visible_warnings = [msg for _, msg in warning_entries]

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


def process_retro_notes(
    *,
    file_path: str | Path | None = None,
    loop_home: str | Path | None = None,
    issue_filter: Sequence[str] = (),
    resolve_ids: Sequence[str] = (),
    track_specs: Sequence[str] = (),
    wontfix_ids: Sequence[str] = (),
    apply: bool = False,
) -> dict[str, Any]:
    """Preview or atomically apply closure cleanup and deduplication on `retro-notes.md`."""
    cleaned_issues = [str(ref).strip() for ref in issue_filter if str(ref).strip()]
    if apply and cleaned_issues:
        raise ValidationError("--issue 只读过滤参数与 --apply 互斥，请移除 --issue 后再执行 --apply")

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
            "issue_filter": [canonicalize_issue_ref(r) for r in cleaned_issues],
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
        needs_encoding_norm=needs_encoding_norm,
        cli_dispositions=cli_dispositions,
        issue_filter=cleaned_issues,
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
                        issue_filter=cleaned_issues,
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

    return {
        "ok": True,
        "path": str(target_path),
        "exists": exists,
        "apply": apply,
        "written": written,
        **summary,
    }
