"""Read-only Feishu drill-group timeline collector and zero-body privacy-minimized non-drill group auditor."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from datetime import datetime, timezone
from typing import Any

RunnerFn = Callable[..., Any]

_LIST_MESSAGES_ENDPOINT = "/open-apis/im/v1/messages"


def _decode(data: Any) -> str:
    if isinstance(data, (bytes, bytearray)):
        return data.decode("utf-8", errors="replace")
    return str(data or "")


def _parse_iso_utc(value: str) -> datetime:
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("empty ISO timestamp")
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_lark_create_time(raw_value: Any) -> datetime | None:
    if raw_value is None:
        return None
    if isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool):
        ts = float(raw_value)
        if ts >= 1e12:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    text = str(raw_value).strip()
    if not text:
        return None
    if text.isdigit():
        num = int(text)
        ts = num / 1000.0 if len(text) >= 13 else float(num)
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    try:
        return _parse_iso_utc(text)
    except ValueError:
        return None


def _build_list_messages_cmd(chat_id: str, *, start_sec: str, end_sec: str, page_size: int = 50) -> list[str]:
    params = json.dumps(
        {
            "container_id_type": "chat",
            "container_id": chat_id,
            "start_time": start_sec,
            "end_time": end_sec,
            "page_size": page_size,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return [
        "lark-cli",
        "api",
        "GET",
        _LIST_MESSAGES_ENDPOINT,
        "--as",
        "bot",
        "--params",
        params,
        "--page-all",
        "--page-limit",
        "0",
        "--format",
        "json",
    ]


def _extract_items_from_obj(obj: Any) -> list[dict[str, Any]]:
    if isinstance(obj, list):
        out: list[dict[str, Any]] = []
        for elem in obj:
            if isinstance(elem, Mapping) and ("message_id" in elem or "msg_type" in elem):
                out.append(dict(elem))
            else:
                out.extend(_extract_items_from_obj(elem))
        return out
    if isinstance(obj, Mapping):
        if isinstance(obj.get("data"), Mapping) and isinstance(obj["data"].get("items"), list):
            return [dict(item) for item in obj["data"]["items"] if isinstance(item, Mapping)]
        if isinstance(obj.get("items"), list):
            return [dict(item) for item in obj["items"] if isinstance(item, Mapping)]
        if isinstance(obj.get("pages"), list):
            return _extract_items_from_obj(obj["pages"])
    return []


def _check_page_truncation(obj: Any, *, is_last: bool, leak_safe_label: str) -> None:
    if not isinstance(obj, Mapping):
        return
    if "code" in obj and obj["code"] not in (None, 0):
        raise RuntimeError(f"lark-cli list_messages returned non-zero code for chat {leak_safe_label}")
    meta = obj.get("meta")
    pagination = meta.get("pagination") if isinstance(meta, Mapping) else None
    if isinstance(pagination, Mapping) and pagination.get("complete") is False:
        raise RuntimeError(f"lark-cli list_messages pagination truncated for chat {leak_safe_label} (complete=false)")
    pages = obj.get("pages")
    if isinstance(pages, list) and pages:
        for idx, page in enumerate(pages):
            _check_page_truncation(page, is_last=(idx == len(pages) - 1), leak_safe_label=leak_safe_label)
    if is_last:
        data = obj.get("data")
        if obj.get("has_more") is True or (isinstance(data, Mapping) and data.get("has_more") is True):
            raise RuntimeError(f"lark-cli list_messages pagination truncated for chat {leak_safe_label} (has_more=true)")


def _parse_lark_list_output(stdout_text: str, *, leak_safe_label: str) -> list[dict[str, Any]]:
    text = stdout_text.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if parsed is not None:
        if isinstance(parsed, list):
            for idx, elem in enumerate(parsed):
                _check_page_truncation(elem, is_last=(idx == len(parsed) - 1), leak_safe_label=leak_safe_label)
        else:
            _check_page_truncation(parsed, is_last=True, leak_safe_label=leak_safe_label)
        return _extract_items_from_obj(parsed)
    # Fallback for NDJSON multi-page output from `--page-all`.
    page_objs: list[Any] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            page_objs.append(json.loads(stripped))
        except ValueError as exc:
            raise RuntimeError(f"invalid JSON from lark-cli list_messages for {leak_safe_label}") from exc
    items: list[dict[str, Any]] = []
    for idx, page_obj in enumerate(page_objs):
        _check_page_truncation(page_obj, is_last=(idx == len(page_objs) - 1), leak_safe_label=leak_safe_label)
        items.extend(_extract_items_from_obj(page_obj))
    return items


def _invoke_list_messages(
    chat_id: str,
    *,
    start_sec: str,
    end_sec: str,
    runner: RunnerFn | None = None,
    timeout: float = 60.0,
) -> list[dict[str, Any]]:
    cmd = _build_list_messages_cmd(chat_id, start_sec=start_sec, end_sec=end_sec)
    fn = runner or subprocess.run
    proc = fn(cmd, capture_output=True, check=False, timeout=timeout)
    if int(proc.returncode) != 0:
        # Never embed stdout/stderr in exceptions to prevent accidental content leakage.
        raise RuntimeError(f"lark-cli list_messages failed for chat {chat_id} (rc={int(proc.returncode)})")
    stdout_text = _decode(proc.stdout)
    return _parse_lark_list_output(stdout_text, leak_safe_label=chat_id)


def _extract_message_text(item: Mapping[str, Any]) -> str:
    body = item.get("body")
    content = body.get("content") if isinstance(body, Mapping) else body
    if isinstance(content, Mapping):
        if isinstance(content.get("text"), str):
            return content["text"]
        return json.dumps(dict(content), ensure_ascii=False)
    if isinstance(content, str):
        stripped = content.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, Mapping) and isinstance(parsed.get("text"), str):
                    return parsed["text"]
            except ValueError:
                pass
        return content
    return ""


def audit_non_drill_groups(
    non_drill_chat_ids: Sequence[str],
    *,
    started_at: str,
    finished_at: str,
    runner: RunnerFn | None = None,
) -> dict[str, Any]:
    """Audit non-drill chats via list_messages only; keep bot count and message_ids, drop all bodies in memory."""
    start_dt = _parse_iso_utc(started_at)
    end_dt = _parse_iso_utc(finished_at)
    if start_dt > end_dt:
        raise ValueError("started_at must be <= finished_at")
    start_sec = str(int(start_dt.timestamp()))
    end_sec = str(int(end_dt.timestamp()) + 1)
    start_floor = start_dt.replace(microsecond=0)
    end_floor = end_dt.replace(microsecond=0)

    groups: dict[str, dict[str, Any]] = {}
    for chat_id in non_drill_chat_ids:
        raw_items = _invoke_list_messages(chat_id, start_sec=start_sec, end_sec=end_sec, runner=runner)
        bot_ids: list[str] = []
        for item in raw_items:
            # Drop body immediately in memory; never inspect, print, or persist message bodies.
            item.pop("body", None)
            msg_dt = _parse_lark_create_time(item.get("create_time"))
            if msg_dt is not None and not (start_floor <= msg_dt.replace(microsecond=0) <= end_floor):
                continue
            sender = item.get("sender")
            if isinstance(sender, Mapping) and sender.get("sender_type") == "app":
                msg_id = str(item.get("message_id") or "").strip()
                if msg_id:
                    bot_ids.append(msg_id)
        raw_items.clear()
        groups[chat_id] = {
            "bot_message_count": len(bot_ids),
            "message_ids": bot_ids,
        }

    return {
        "api": "list_messages",
        "messages_search_used": False,
        "message_bodies_persisted": False,
        "started_at": started_at,
        "finished_at": finished_at,
        "groups": groups,
    }


def collect_drill_group_timeline(
    chat_id: str,
    *,
    started_at: str,
    finished_at: str,
    reply_to_map: Mapping[str, str] | None = None,
    high_priority_ids: AbstractSet[str] | None = None,
    runner: RunnerFn | None = None,
) -> list[dict[str, Any]]:
    """Read a drill test group's timeline within `[started_at, finished_at]`, preserving exact UTF-8 text."""
    start_dt = _parse_iso_utc(started_at)
    end_dt = _parse_iso_utc(finished_at)
    if start_dt > end_dt:
        raise ValueError("started_at must be <= finished_at")
    start_sec = str(int(start_dt.timestamp()))
    end_sec = str(int(end_dt.timestamp()) + 1)
    start_floor = start_dt.replace(microsecond=0)
    end_floor = end_dt.replace(microsecond=0)

    raw_items = _invoke_list_messages(chat_id, start_sec=start_sec, end_sec=end_sec, runner=runner)
    reply_lookup = dict(reply_to_map or {})
    high_prio = set(high_priority_ids or ())

    collected: list[tuple[datetime, str, dict[str, Any]]] = []
    for item in raw_items:
        if str(item.get("msg_type") or "").lower() == "system":
            continue
        msg_dt = _parse_lark_create_time(item.get("create_time"))
        if msg_dt is not None and not (start_floor <= msg_dt.replace(microsecond=0) <= end_floor):
            continue
        effective_dt = msg_dt or start_dt
        msg_id = str(item.get("message_id") or "").strip()
        if not msg_id:
            continue
        sender = item.get("sender")
        sender_type = sender.get("sender_type") if isinstance(sender, Mapping) else ""
        sender_role = "bot" if sender_type == "app" else "person"
        text = _extract_message_text(item)
        row: dict[str, Any] = {
            "msg_id": msg_id,
            "sender_role": sender_role,
            "text": text,
            "at": _format_iso_utc(effective_dt),
        }
        reply_target = str(item.get("parent_id") or reply_lookup.get(msg_id) or "").strip()
        if reply_target:
            row["reply_to"] = reply_target
        if msg_id in high_prio:
            row["priority"] = "high"
        collected.append((effective_dt, msg_id, row))

    collected.sort(key=lambda pair: (pair[0], pair[1]))
    return [row for _, _, row in collected]
