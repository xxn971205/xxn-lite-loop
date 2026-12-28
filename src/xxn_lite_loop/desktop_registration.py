"""Project a single local registration without disclosing the registry document."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .desktop_config import _document, registration
from .paths import active_loop_home


def _members(text, start):
    decode = json.JSONDecoder().raw_decode
    pos = start + 1
    members = {}
    while True:
        while text[pos] in " \t\r\n,":
            pos += 1
        if text[pos] == "}":
            return members
        key, colon = decode(text, pos)
        value = text.index(":", colon) + 1
        while text[value].isspace():
            value += 1
        _, end = decode(text, value)
        members[key] = (pos, value, end)
        pos = end


def _edit_object(text, start, changes):
    members = _members(text, start)
    pieces = []
    for key, (pos, value, end) in members.items():
        if key not in changes:
            pieces.append(text[pos:end])
        elif changes[key]["op"] == "set":
            pieces.append(text[pos:value] + json.dumps(changes[key]["value"]))
    for key, edit in changes.items():
        if key not in members and edit["op"] == "set":
            pieces.append(json.dumps(key) + ": " + json.dumps(edit["value"]))
    if not members:
        return "{" + ", ".join(pieces) + "}"
    first = next(iter(members.values()))[0]
    last = next(reversed(members.values()))[2]
    prefix = text[start + 1:first]
    return text[start:first] + ("," + (prefix or " ")).join(pieces) + text[last:text.index("}", last) + 1]


def registration_change(settings, repo, changes):
    path = Path(active_loop_home()).resolve() / ".loop-config.json"
    doc = settings["registry"]
    if Path(doc["path"]) != path or repo not in settings["checkouts"]:
        raise ValueError("仅可修改本机登记文件中已核实主检出的工程")
    raw = _document([path], project=True)
    if raw["revision"] != doc["revision"] or "text" not in raw:
        raise ValueError("登记文件已变化，请刷新后重新试算")
    text = raw["text"]
    root = _members(text, text.index("{"))
    entries = _members(text, root["repos_config"][1]) if "repos_config" in root else {}
    names = [key for key in entries if key.strip().casefold() == repo.casefold()]
    if len(names) != 1:
        raise ValueError("请先核对 repos_config 中的唯一工程登记")
    _, start, end = entries[names[0]]
    replacement = _edit_object(text, start, changes)
    projected = registration(json.loads(replacement), repo)
    return projected, text[:start] + replacement + text[end:]


def project_registration(settings, repo, changes):
    projected, content = registration_change(settings, repo, changes)
    rows = []
    for row in settings["repos"]:
        if row["id"] == repo:
            old = row["registration"]
            projected["impact"] = {
                key: dict(before=old["effective"][key], was=old["sources"][key],
                          after=projected["effective"][key], origin=projected["sources"][key])
                for key in changes
            }
            row = dict(row, registration=projected)
        rows.append(row)
    return dict(settings, repos=rows, registration_repo=repo,
                registration_revision=hashlib.sha256(content.encode()).hexdigest())
