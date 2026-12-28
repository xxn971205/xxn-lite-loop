"""Edit only the declared preference leaves. The engine parser checks the complete result."""
from __future__ import annotations

import json
import re

from .config_layers import _flatten_patch, _json_safe, _strip_deprecated_confirm_nodes
from .config_schema import parse_preferences_yaml
from .yaml_frontmatter import _strip_comment


def _render(value, indent, newline):
    def scalar(item):
        return json.dumps(item, ensure_ascii=False)

    if not isinstance(value, list) or not value:
        return " " + scalar(value)
    lines = []
    for item in value:
        if isinstance(item, dict):
            lines.append("- model: " + scalar(item["model"]))
            if "use" in item:
                lines.append("  use: " + scalar(item["use"]))
        else:
            lines.append("- " + scalar(item))
    return "".join(newline + " " * (indent + 2) + s for s in lines)


def _rows(lines):
    for i, line in enumerate(lines):
        code = _strip_comment(line)
        body = code.lstrip(" ")
        if not body or body in ("---", "..."):
            continue
        tokens = re.sub(r""""(?:[^"\\]|\\.)*"|'(?:[^']|'')*'""", "quoted", body)
        if re.search(r"(?:^|:\s*|^-\s*|\[\s*|,\s*)[&*{]", tokens):
            raise ValueError("偏好含流式映射、锚点或别名，无法无损保存，请使用块式 YAML")
        name = body.partition(":")[0].strip().strip("\"'")
        yield i, len(code) - len(body), name, code


def _list_item(code):
    body = code.lstrip()
    return body == "-" or body.startswith("- ")


def _edit(lines, newline, key, edit):
    rows = list(_rows(lines))
    group, dot, leaf = key.partition(".")
    end = next((i for i, s in enumerate(lines) if _strip_comment(s) == "..."), len(lines))
    top = [row for row in rows if row[1] == 0]
    parent = next((row for row in top if row[2] == group), None)
    if rows and rows[0][1]:
        raise ValueError("顶层缩进无法无损编辑")
    children = []
    if parent and dot:
        end = next((i for i, *_ in top if i > parent[0]), end)
        nested = [r for r in rows if parent[0] < r[0] < end]
        children = [r for r in nested if r[1] == nested[0][1] and not _list_item(r[3])]
    field = next((r for r in children if r[2] == leaf), None) if dot else parent
    if not field:
        if edit["op"] == "remove":
            return
        indent = (children[0][1] if children else 2) if dot else 0
        header = group + ":" + newline if dot and not parent else ""
        if end and not lines[end - 1].endswith(("\r", "\n")):
            header = newline + header
        lines.insert(end, header + " " * indent + (leaf or group) + ":" + _render(edit["value"], indent, newline) + newline)
        return

    index, indent, _, code = field
    for i, depth, _, child in rows:
        if i <= index:
            continue
        if depth < indent or (depth == indent and not _list_item(child)):
            break
        _erase(lines, i, child)
    if edit["op"] == "remove":
        _erase(lines, index, code)
        if dot and len(children) == 1:
            _erase(lines, parent[0], parent[3])
        return
    prefix, _, old = code.partition(":")
    rendered = _render(edit["value"], indent, newline)
    if rendered.startswith(" ") and old.startswith(" "):
        rendered = old[:len(old) - len(old.lstrip())] + rendered[1:]
    suffix = lines[index][len(code):]
    if rendered.startswith(newline):
        lines[index] = prefix + ":" + suffix.rstrip("\r\n") + rendered + suffix[len(suffix.rstrip("\r\n")):]
    else:
        lines[index] = prefix + ":" + rendered + suffix


def _erase(lines, index, code):
    suffix = lines[index][len(code):]
    lines[index] = " " * len(code) + suffix if "#" in suffix else ""


def edit_preferences(text, changes, repo, expected):
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    match = re.search(r"\r\n?|\n", text)
    newline = match[0] if match else "\n"
    for key, edit in changes.items():
        lines = text[len(bom):].splitlines(keepends=True)
        _edit(lines, newline, key, edit)
        text = bom + "".join(lines)
    raw = parse_preferences_yaml(text, scope="repo" if repo else "personal")
    patch, _ = _strip_deprecated_confirm_nodes(raw, scope_label=repo or "个人")
    if _json_safe(_flatten_patch(patch)) != expected:
        raise ValueError("无法无损生成偏好文件，请核对 YAML 格式")
    return text
