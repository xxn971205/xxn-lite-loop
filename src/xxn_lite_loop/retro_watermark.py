"""Per-repository completed issue ranges, with holes for unfinished issues."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

from .commit_errors import CommitStageError
from .file_locks import atomic_write_text, file_lock
from .forge import parse_issue_ref
from .retro_notes import _normalize_single_issue_arg, _reject_symlink, retro_state_dir
from .schema import ValidationError


def _path() -> Path:
    path = retro_state_dir() / "retro-watermark.json"
    for item in (path, path.with_name(path.name + ".lock")):
        _reject_symlink(item, label="复盘水位路径")
    return path


def _parse(ref: str) -> tuple[str, int]:
    return parse_issue_ref(_normalize_single_issue_arg(ref, default_repo=None))


def _ranges(refs: Sequence[str], pending: Sequence[str] = ()) -> dict:
    result = {}
    for ref in refs:
        repo, number = _parse(ref)
        if repo in result and result[repo]["high_water_issue"] != number:
            raise ValidationError(f"{repo} 指定了多个不同水位")
        result[repo] = {"high_water_issue": number, "pending_issues": []}
    for ref in pending:
        repo, number = _parse(ref)
        if repo not in result or number >= result[repo]["high_water_issue"]:
            raise ValidationError("--pending-issue 须低于同仓 --set-watermark")
        result[repo]["pending_issues"].append(number)
    for row in result.values():
        row["pending_issues"] = sorted(set(row["pending_issues"]))
    return result


def read_watermarks() -> dict:
    path = _path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("应为按仓映射")
        for repo, row in data.items():
            if not isinstance(row, dict):
                raise ValueError(repo)
            high, pending = row["high_water_issue"], row["pending_issues"]
            if type(high) is not int or high < 1 or not isinstance(pending, list) or any(
                type(n) is not int or not 0 < n < high for n in pending
            ):
                raise ValueError(repo)
            _parse(f"{repo}#{high}")
            datetime.fromisoformat(row["updated_at"])
        return data
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValidationError(f"复盘水位文件无效：{exc}") from exc


def set_watermarks(refs: Sequence[str], pending: Sequence[str]) -> dict:
    updates = _ranges(refs, pending)
    if not updates:
        raise ValidationError("--pending-issue 须与 --set-watermark 同用")
    path = _path()
    read_watermarks()
    try:
        with file_lock(path.with_name(path.name + ".lock")):
            data = read_watermarks()
            now = datetime.now(timezone.utc).isoformat()
            for repo, row in updates.items():
                data[repo] = {**row, "updated_at": now}
            atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", newline="\n")
    except (TimeoutError, OSError) as exc:
        raise CommitStageError(f"写入复盘水位失败：{exc}", exit_code=3, stage="B", issue_ref=str(path),
                               recovery="排查文件占用后重试 --set-watermark", cause=exc) from exc
    return {"ok": True, "action": "set_watermark", "path": str(path), "written": True, "watermark": data}


def select_ended(rows: list[tuple[str, bool]], since: list[str], use_watermark: bool):
    previous = read_watermarks() if use_watermark else _ranges(since)
    selected = []
    high = {}
    running = {}
    for ref, ended in rows:
        repo, number = parse_issue_ref(ref)
        if since and repo not in previous:
            continue
        old = previous.get(repo, {})
        start = old.get("high_water_issue", 0)
        if ended:
            high[repo] = max(high.get(repo, start), number)
            if number > start or number in old.get("pending_issues", ()):
                selected.append(ref)
        else:
            running.setdefault(repo, set()).add(number)
    suggested = {
        repo: {"high_water_issue": end, "pending_issues": sorted(n for n in running.get(repo, ()) if n < end)}
        for repo, end in high.items()
    }
    return selected, previous, suggested
