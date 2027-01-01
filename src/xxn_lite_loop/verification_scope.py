"""Freeze per-TE decisions in brief.done_when and verify the matching receipt.checks."""

from __future__ import annotations

import re
from typing import Any

from .design_validate import ValidationError, _is_placeholder
from .schema_core import expected_done_when_ids


def _parts(value: Any, count: int) -> list[str]:
    if not isinstance(value, str):
        return []
    fields = [s.strip() for s in value.split("|", count - 1)]
    if len(fields) != count or any(not s.strip("| ") or _is_placeholder(s) for s in fields):
        return []
    return fields


def impact_ids(value: Any, ids: list[str]) -> set[str]:
    fields = _parts(value, 2)
    if fields and isinstance(ids, list) and ids and all(isinstance(te, str) for te in ids):
        if fields[0] in ("核心", "不明", "全量"):
            return set(ids)
        if fields[0] == "无业务影响":
            change = _parts(value, 4)
            if (change and change[1] in ("测试", "文档", "构建")
                    and all(part.casefold() not in {"通过", "已通过", "无", "无影响", "ok"}
                            and not re.fullmatch(r"[\w./\\-]+\.[a-zA-Z]\w*", part) for part in change[2:])):
                return set()
            raise ValidationError("impact 无业务影响须填 无业务影响|测试、文档或构建|排除依据|可重复检查")
        affected = [s.strip() for s in fields[0].split(",")]
        if set(affected) <= set(ids) and len(set(affected)) == len(affected):
            return set(affected)
    raise ValidationError("impact 须填 TE-1,TE-2|影响依据（仅列有效编号）或 核心/不明/全量 三选一加 |理由")


def scope_error(brief: dict[str, Any], record: dict[str, Any]) -> str | None:
    stage = record.get("stage") or ""
    if record.get("late"):
        return None
    if record.get("status") != "完成" and not (
        record.get("status") == "待确认" and record.get("after_confirm") == "完成"
    ):
        return None
    checks = {c.get("id"): c for c in record.get("checks") or [] if isinstance(c, dict)}
    if "verification" in brief or any(isinstance(i, dict) and "impact_ids" in i for i in brief.get("done_when") or []):
        expected = expected_done_when_ids(brief)
        if len(checks) != len(record.get("checks") or []) or set(checks) != set(expected) or len(expected) != len(checks):
            return "checks 必须逐项对应简报，不能漏填、重复或多填"
        if any(set(c) != {"id", "ok", "evidence"} or not isinstance(c["evidence"], str)
               or not c["evidence"].strip() for c in checks.values()):
            return "checks 仅含 id、ok 和非空 evidence"
    for item in brief.get("done_when") or []:
        if not isinstance(item, dict):
            continue
        cid = item.get("id")
        if not isinstance(cid, str):
            continue
        check = checks.get(cid, {})
        value = check.get("evidence")
        if cid == "impact" and "impact_ids" in item:
            try:
                impact_ids(value, item["impact_ids"])
            except ValidationError as exc:
                return str(exc)
        if (stage != "4" and (brief.get("verification") or {}).get("mode") != "delivery"
                or "verify_from" not in item or not check.get("ok")):
            continue
        source = item["verify_from"]
        parts = _parts(value, 3)
        if not source:
            if not parts or parts[0] != "实跑":
                return f"{cid} 必跑，evidence 须填 实跑|基线|命令和结果"
            baseline = parts[1]
        elif parts and parts[:2] == ["复用", source]:
            continue
        else:
            expanded = _parts(value, 4)
            if not expanded or expanded[0] != "扩验":
                return f"{cid} 须填 复用|{source}|未受影响依据 或 扩验|原因|基线|命令和结果"
            baseline = expanded[2]
        if "verify_at" in item and baseline != item["verify_at"]:
            return f"{cid} 实跑或扩验的基线须与简报一致：{item['verify_at']}"
    return None
