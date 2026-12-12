"""Minimal stdlib YAML subset and Markdown frontmatter parser."""

from __future__ import annotations

import json
import re
from typing import Any

from .design_validate import ValidationError


def _strip_comment(line: str) -> str:
    in_quote: str | None = None
    escaped = False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote:
            escaped = True
            continue
        if in_quote:
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == "#" and (i == 0 or line[i - 1].isspace()):
                return line[:i].rstrip()
    return line.rstrip()


def _split_top_level(text: str, sep: str = ",") -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_quote: str | None = None
    escaped = False
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_quote:
            buf.append(ch)
            escaped = True
            continue
        if in_quote:
            buf.append(ch)
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
            buf.append(ch)
        elif ch in "[{":
            depth += 1
            buf.append(ch)
        elif ch in "]}":
            depth -= 1
            buf.append(ch)
        elif ch == sep and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _find_colon(text: str) -> int:
    in_quote: str | None = None
    depth = 0
    escaped = False
    for i, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote:
            escaped = True
            continue
        if in_quote:
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == ":" and depth == 0:
            if i + 1 == len(text) or text[i + 1].isspace():
                return i
    return -1


def _parse_scalar_or_flow(val: str, *, reject_duplicate_keys: bool = False) -> Any:
    s = val.strip()
    if not s:
        return ""
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        if s.startswith('"'):
            try:
                return json.loads(s)
            except json.JSONDecodeError as exc:
                raise ValidationError(f"invalid double-quoted YAML scalar: {s!r}") from exc
        return s[1:-1].replace("''", "'")
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar_or_flow(p, reject_duplicate_keys=reject_duplicate_keys) for p in _split_top_level(inner, ",")]
    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        if not inner:
            return {}
        out: dict[str, Any] = {}
        for item in _split_top_level(inner, ","):
            idx = _find_colon(item)
            if idx < 0:
                raise ValidationError(f"invalid inline mapping entry: {item!r}")
            k = str(_parse_scalar_or_flow(item[:idx].strip(), reject_duplicate_keys=reject_duplicate_keys))
            if reject_duplicate_keys and k in out:
                raise ValidationError(f"duplicate YAML key: {k!r}")
            v = _parse_scalar_or_flow(item[idx + 1 :].strip(), reject_duplicate_keys=reject_duplicate_keys)
            out[k] = v
        return out
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "~"):
        return None
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    return s


def _parse_yaml_block(
    lines: list[tuple[int, str]],
    idx: int,
    base_indent: int,
    *,
    reject_duplicate_keys: bool = False,
) -> tuple[Any, int]:
    if idx >= len(lines):
        return {}, idx
    indent, content = lines[idx]
    if content.startswith("- ") or content == "-":
        arr: list[Any] = []
        while idx < len(lines):
            cur_indent, cur_text = lines[idx]
            if cur_indent < base_indent:
                break
            if cur_indent != base_indent or not (cur_text.startswith("- ") or cur_text == "-"):
                break
            rest = cur_text[2:].strip() if cur_text.startswith("- ") else ""
            idx += 1
            if not rest:
                if idx < len(lines) and lines[idx][0] > cur_indent:
                    child, idx = _parse_yaml_block(
                        lines, idx, lines[idx][0], reject_duplicate_keys=reject_duplicate_keys
                    )
                    arr.append(child)
                else:
                    arr.append(None)
            else:
                colon = _find_colon(rest)
                if colon >= 0 and not rest.startswith("{") and not rest.startswith("["):
                    item_dict: dict[str, Any] = {}
                    key_col = cur_indent + (len(cur_text) - len(cur_text[1:].lstrip(" ")))
                    k = str(_parse_scalar_or_flow(rest[:colon].strip(), reject_duplicate_keys=reject_duplicate_keys))
                    v_str = rest[colon + 1 :].strip()
                    if v_str:
                        item_dict[k] = _parse_scalar_or_flow(v_str, reject_duplicate_keys=reject_duplicate_keys)
                    elif idx < len(lines) and (
                        lines[idx][0] > key_col
                        or (
                            lines[idx][0] == key_col
                            and (lines[idx][1].startswith("- ") or lines[idx][1] == "-")
                        )
                    ):
                        item_dict[k], idx = _parse_yaml_block(
                            lines, idx, lines[idx][0], reject_duplicate_keys=reject_duplicate_keys
                        )
                    else:
                        item_dict[k] = None
                    if idx < len(lines) and lines[idx][0] > cur_indent:
                        sub_indent = lines[idx][0]
                        if sub_indent != key_col:
                            raise ValidationError(f"unexpected indentation in YAML: {lines[idx][1]!r}")
                        sub_map, idx = _parse_yaml_block(
                            lines, idx, sub_indent, reject_duplicate_keys=reject_duplicate_keys
                        )
                        if isinstance(sub_map, dict):
                            if reject_duplicate_keys:
                                for sk in sub_map:
                                    if sk in item_dict:
                                        raise ValidationError(f"duplicate YAML key: {sk!r}")
                            item_dict.update(sub_map)
                    arr.append(item_dict)
                else:
                    arr.append(_parse_scalar_or_flow(rest, reject_duplicate_keys=reject_duplicate_keys))
        return arr, idx

    mapping: dict[str, Any] = {}
    while idx < len(lines):
        cur_indent, cur_text = lines[idx]
        if cur_indent < base_indent:
            break
        if cur_indent > base_indent:
            raise ValidationError(f"unexpected indentation in YAML: {cur_text!r}")
        if cur_text.startswith("- "):
            break
        colon = _find_colon(cur_text)
        if colon < 0:
            raise ValidationError(f"expected 'key: value' in YAML: {cur_text!r}")
        key = str(_parse_scalar_or_flow(cur_text[:colon].strip(), reject_duplicate_keys=reject_duplicate_keys))
        if reject_duplicate_keys and key in mapping:
            raise ValidationError(f"duplicate YAML key: {key!r}")
        val_str = cur_text[colon + 1 :].strip()
        idx += 1
        if val_str:
            mapping[key] = _parse_scalar_or_flow(val_str, reject_duplicate_keys=reject_duplicate_keys)
        elif idx < len(lines) and lines[idx][0] > cur_indent:
            child, idx = _parse_yaml_block(
                lines, idx, lines[idx][0], reject_duplicate_keys=reject_duplicate_keys
            )
            mapping[key] = child
        else:
            mapping[key] = ""
    return mapping, idx


def parse_yaml_document(text: str, *, reject_duplicate_keys: bool = False) -> dict[str, Any]:
    """Parse a standalone YAML mapping document without requiring Markdown --- fences.

    Handles UTF-8 BOM, CRLF/CR newlines, optional leading `---` and trailing `...`,
    and comments/blank lines. Returns `{}` for empty or comment-only documents.
    Raises ValidationError for non-mapping top-level values or malformed YAML.
    """
    normalized = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    stripped_lines: list[tuple[int, str]] = []
    for raw in normalized.split("\n"):
        cleaned = _strip_comment(raw)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped_lines.append((indent, cleaned.lstrip(" ")))

    if stripped_lines and stripped_lines[0] == (0, "---"):
        stripped_lines.pop(0)
    if stripped_lines and stripped_lines[-1] == (0, "..."):
        stripped_lines.pop()

    if not stripped_lines:
        return {}

    if (
        len(stripped_lines) == 1
        and stripped_lines[0][1].startswith("{")
        and stripped_lines[0][1].endswith("}")
    ):
        parsed = _parse_scalar_or_flow(stripped_lines[0][1], reject_duplicate_keys=reject_duplicate_keys)
        if not isinstance(parsed, dict):
            raise ValidationError("YAML document must be a mapping")
        return parsed

    parsed, next_idx = _parse_yaml_block(
        stripped_lines, 0, stripped_lines[0][0], reject_duplicate_keys=reject_duplicate_keys
    )
    if next_idx < len(stripped_lines):
        raise ValidationError(f"unexpected trailing YAML content: {stripped_lines[next_idx][1]!r}")
    if not isinstance(parsed, dict):
        raise ValidationError("YAML document must be a mapping")
    return parsed


def parse_markdown_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse Markdown with optional leading --- YAML --- frontmatter."""
    normalized = text.lstrip("\ufeff").replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return {}, normalized.strip()
    end_idx = normalized.find("\n---", 4)
    if end_idx < 0:
        raise ValidationError("unclosed YAML frontmatter (missing closing ---)")
    yaml_text = normalized[4:end_idx]
    body_start = end_idx + 4
    if body_start < len(normalized) and normalized[body_start] == "\n":
        body_start += 1
    body = normalized[body_start:].strip()
    return parse_yaml_document(yaml_text), body


def parse_record_file_content(text: str) -> tuple[dict[str, Any], str]:
    """Parse a record file supporting both YAML frontmatter (`---`) and pure JSON object (`{...}`)."""
    normalized = text.lstrip("\ufeff").replace("\r\n", "\n")
    stripped = normalized.lstrip()
    if stripped.startswith("{"):
        leading_prefix = normalized[: len(normalized) - len(stripped)]
        line_offset = leading_prefix.count("\n")
        col_offset = len(leading_prefix.rsplit("\n", 1)[-1])
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            err_line = exc.lineno + line_offset
            err_col = exc.colno + (col_offset if exc.lineno == 1 else 0)
            raise ValidationError(
                f"JSON 记录文件语法错误（第 {err_line} 行第 {err_col} 列：{exc.msg}）；"
                "`--file` 支持两种格式：1) 纯 JSON 对象（以 `{` 开头，如 `{\"version\": 1, ...}`）；"
                "2) Markdown + YAML frontmatter（以 `---` 包裹字段，正文写在 `---` 下方）。"
            ) from exc
        if not isinstance(parsed, dict):
            raise ValidationError(
                "JSON 记录文件顶层必须为 JSON 对象（`{...}`）；"
                "`--file` 支持纯 JSON 对象或 Markdown + YAML frontmatter（`---`）两种格式。"
            )
        meta = dict(parsed)
        body = ""
        if isinstance(meta.get("body"), str):
            body = meta.pop("body").strip()
        return meta, body
    return parse_markdown_frontmatter(text)
