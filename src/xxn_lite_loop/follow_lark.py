"""Unified read-only `lark-cli` adapter, message chat verification, and 0-Token `loop follow poll` (5.6)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .design_validate import ValidationError
from .file_locks import resolve_compat_fallback_dir
from .follow_state import (
    resolve_follow_owner,
    FOLLOW_MESSAGE_ID_RE,
    _check_follow_writer_permission,
    _resolve_caller_context,
    is_simulated_forge,
    resolve_group_chat_id,
    resolve_ledger_follow_group,
    validate_follow_message_id,
)
from .forge import ForgeNetworkError
from .follow_session import external_follow
from .write_log import is_issue_takeover_pending, issue_lock, load_write_log_entries

__all__ = [
    "DEFAULT_POLL_LIMIT",
    "FOLLOW_LARK_READ_CMD_ENV",
    "MAX_POLL_LIMIT",
    "MIN_POLL_LIMIT",
    "ParsedFollowCursor",
    "cmd_follow_poll",
    "decode_stream",
    "filter_follow_poll_messages",
    "is_bot_message",
    "extract_is_agent",
    "is_bot_or_agent_message",
    "parse_follow_cursor",
    "resolve_executable_on_path",
    "run_lark_readonly",
    "split_env_command",
    "verify_message_in_chat",
]

FOLLOW_LARK_READ_CMD_ENV = "XXN_LOOP_FOLLOW_LARK_READ_CMD"
_READ_TIMEOUT_SECONDS = 30.0
_LARK_CLI_NETWORK_EXIT_CODE = 4

MIN_POLL_LIMIT = 1
MAX_POLL_LIMIT = 50
DEFAULT_POLL_LIMIT = 50

_COMPOSITE_CURSOR_RE = re.compile(r"^(\d{10,16}):([^\s]+)$")
_NUMERIC_TS_RE = re.compile(r"^\d{10,16}$")


@dataclass(frozen=True)
class ParsedFollowCursor:
    raw: str | None
    time_ms: int | None
    message_id: str | None


def decode_stream(data: Any) -> str:
    return data.decode("utf-8", errors="replace") if isinstance(data, (bytes, bytearray)) else str(data or "")


def split_env_command(raw_cmd: str, env_name: str) -> list[str]:
    try:
        parts = shlex.split(raw_cmd, posix=(os.name != "nt"))
    except ValueError as exc:
        raise ValidationError(f"{env_name} 解析失败：{exc}") from exc
    if os.name == "nt":
        parts = [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in {'"', "'"} else p for p in parts]
    cleaned = [p for p in parts if p]
    if not cleaned:
        raise ValidationError(f"{env_name} 不能为空")
    return cleaned


def resolve_executable_on_path(
    name: str,
    *,
    env: Mapping[str, str] | None = None,
    is_windows: bool | None = None,
) -> str | None:
    env = os.environ if env is None else env
    is_windows = os.name == "nt" if is_windows is None else is_windows
    if is_windows:
        pathext = env.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
        suffixes = [ext.strip() for ext in pathext.split(";") if ext.strip()]
    else:
        suffixes = [""]
    for directory in env.get("PATH", "").split(os.pathsep):
        if not directory.strip() or not Path(directory).is_absolute():
            continue
        for suffix in suffixes:
            candidate = os.path.join(directory, name + suffix)
            if os.path.isfile(candidate) and (is_windows or os.access(candidate, os.X_OK)):
                return candidate
    return None


def _parse_json_response(raw_stdout: str, *, context: str) -> Any:
    text = (raw_stdout or "").strip()
    if not text:
        raise ValidationError(f"{context} 未输出 JSON 内容")
    try:
        return json.loads(text)
    except ValueError:
        for line in reversed(text.splitlines()):
            cand = line.strip()
            if (cand.startswith("{") and cand.endswith("}")) or (cand.startswith("[") and cand.endswith("]")):
                try:
                    return json.loads(cand)
                except ValueError:
                    continue
        raise ValidationError(f"{context} 输出不是合法 JSON：{text[:200]!r}")


def _check_lark_api_envelope(data: Any, *, context: str) -> Any:
    if isinstance(data, Mapping):
        code = data.get("code")
        if code is not None and code != 0:
            msg = data.get("msg") or data.get("error") or str(code)
            raise ValidationError(f"{context} 返回错误（code={code}）：{msg}")
        if data.get("ok") is False:
            msg = data.get("error") or data.get("msg") or "unknown error"
            raise ValidationError(f"{context} 返回失败：{msg}")
    return data


def run_lark_readonly(
    operation: str,
    payload: Mapping[str, Any],
    lark_argv: Sequence[str],
    *,
    is_simulated: bool,
    read_transport_fn: Callable[[Mapping[str, Any]], Any] | None = None,
) -> Any:
    """Execute a read-only `lark-cli` query with FakeForge offline isolation & `rc=3` network classification."""
    context = f"lark-cli 只读查询（{operation}）"
    if read_transport_fn is not None:
        try:
            res = read_transport_fn({"operation": operation, **dict(payload)})
        except (TimeoutError, ConnectionError) as exc:
            raise ForgeNetworkError(f"{context} 网络异常或超时：{exc}") from exc
        return _check_lark_api_envelope(res, context=context)

    raw_env_val = os.environ.get(FOLLOW_LARK_READ_CMD_ENV)
    raw_cmd = (raw_env_val or "").strip()
    if is_simulated:
        if not raw_cmd:
            raise ValidationError(
                "模拟账本模式下禁止回落真实 lark-cli 只读查询，"
                f"请提供离线读桩 {FOLLOW_LARK_READ_CMD_ENV} 或 Python read_transport_fn"
            )
        argv = split_env_command(raw_cmd, FOLLOW_LARK_READ_CMD_ENV)
        stdin_bytes = json.dumps({"operation": operation, **dict(payload)}, ensure_ascii=False).encode("utf-8")
    else:
        if raw_env_val is not None:
            raise ValidationError(
                f"真实托管账本模式下禁止设置环境变量 {FOLLOW_LARK_READ_CMD_ENV}（包括空值或纯空白）替换只读查询传输"
            )
        lark_exe = resolve_executable_on_path("lark-cli")
        if lark_exe is None:
            raise ValidationError("未在系统 PATH 中找到 lark-cli 可执行文件")
        argv = [lark_exe, *lark_argv]
        stdin_bytes = b""

    try:
        proc = subprocess.run(
            argv,
            input=stdin_bytes,
            capture_output=True,
            text=False,
            check=False,
            timeout=_READ_TIMEOUT_SECONDS,
        )
    except (subprocess.TimeoutExpired, TimeoutError, ConnectionError) as exc:
        raise ForgeNetworkError(f"{context} 超时或网络中断：{exc}") from exc
    except OSError as exc:
        raise ValidationError(f"{context} 执行失败：{exc}") from exc

    stdout_text, stderr_text = decode_stream(proc.stdout), decode_stream(proc.stderr)
    if proc.returncode < 0 or (os.name == "nt" and proc.returncode >= 0xC0000000):
        raise ForgeNetworkError(f"{context} 进程异常中断（rc={proc.returncode}）")
    if proc.returncode == _LARK_CLI_NETWORK_EXIT_CODE:
        raise ForgeNetworkError(f"{context} 网络异常（rc={proc.returncode}）：{(stderr_text or stdout_text).strip()}")
    if proc.returncode != 0:
        raise ValidationError(f"{context} 返回非零退出码（rc={proc.returncode}）：{(stderr_text or stdout_text).strip()}")

    parsed = _parse_json_response(stdout_text, context=context)
    return _check_lark_api_envelope(parsed, context=context)


# ---------------------------------------------------------------------------
# Authoritative message ownership & recall check (shared by P1 reply & P2 media)
# ---------------------------------------------------------------------------

def _extract_single_message(resp: Any) -> Mapping[str, Any] | None:
    if not isinstance(resp, Mapping):
        return None
    data = resp.get("data")
    if isinstance(data, Mapping):
        items = data.get("items")
        if isinstance(items, list) and items and isinstance(items[0], Mapping):
            return items[0]
        if isinstance(data.get("message"), Mapping):
            return data["message"]
        if any(k in data for k in ("chat_id", "message_id", "msg_type", "deleted")):
            return data
    items = resp.get("items")
    if isinstance(items, list) and items and isinstance(items[0], Mapping):
        return items[0]
    if any(k in resp for k in ("chat_id", "message_id", "msg_type", "deleted")):
        return resp
    return None


def verify_message_in_chat(
    message_id: str,
    expected_chat_id: str,
    *,
    is_simulated: bool,
    read_transport_fn: Callable[[Mapping[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Read-only verify `message_id` belongs to `expected_chat_id` and is not deleted/recalled."""
    mid = validate_follow_message_id(message_id, "--reply-to")
    exp_chat = str(expected_chat_id or "").strip()
    if not exp_chat:
        raise ValidationError("校验目标消息归属群时缺少 resolved_chat_id")

    resp = run_lark_readonly(
        "get_message",
        {"message_id": mid, "expected_chat_id": exp_chat},
        ["api", "GET", f"/open-apis/im/v1/messages/{mid}", "--as", "bot", "--format", "json"],
        is_simulated=is_simulated,
        read_transport_fn=read_transport_fn,
    )
    msg = _extract_single_message(resp)
    if msg is None:
        raise ValidationError(f"未查到目标消息 {mid} 的详情，拒绝执行操作")

    actual_chat = str(msg.get("chat_id") or "").strip()
    if not actual_chat or actual_chat != exp_chat:
        raise ValidationError(
            f"目标消息 {mid} 所属群（{actual_chat or '未知'}）与当前需求绑定群（{exp_chat}）不一致，拒绝跨群操作"
        )
    if bool(msg.get("deleted")) or str(msg.get("msg_type") or "").strip().lower() == "deleted":
        raise ValidationError(f"目标消息 {mid} 已撤回或删除，拒绝引用回复或拉取资源")

    raw_items: list[dict[str, Any]] = []
    if isinstance(resp, Mapping):
        data = resp.get("data")
        src_items = data.get("items") if isinstance(data, Mapping) else resp.get("items")
        if isinstance(src_items, list):
            raw_items = [dict(it) for it in src_items if isinstance(it, Mapping)]
    if not raw_items:
        raw_items = [dict(msg)]

    return {
        "message_id": str(msg.get("message_id") or mid).strip(),
        "chat_id": actual_chat,
        "deleted": False,
        "msg_type": str(msg.get("msg_type") or "").strip(),
        "thread_id": msg.get("thread_id"),
        "body": msg.get("body"),
        "raw": dict(msg),
        "items": raw_items,
    }


# ---------------------------------------------------------------------------
# Pure-function cursor parsing & incremental message pre-filtering
# ---------------------------------------------------------------------------

def _digits_to_ms(digits: str) -> int:
    val = int(digits)
    return val * 1000 if len(digits) <= 10 else val


def _parse_time_ms(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val * 1000 if val < 10_000_000_000 else val
    if isinstance(val, float):
        ival = int(val)
        return ival * 1000 if ival < 10_000_000_000 else ival
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        if _NUMERIC_TS_RE.match(s):
            return _digits_to_ms(s)
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    return None


def parse_follow_cursor(cursor: str | None) -> ParsedFollowCursor:
    """Parse composite `<ms>:<om_xxx>`, numeric timestamp, ISO 8601, pure `om_xxx`, or opaque legacy cursor."""
    if not isinstance(cursor, str) or not cursor.strip():
        return ParsedFollowCursor(raw=None, time_ms=None, message_id=None)
    raw = cursor.strip()
    m_comp = _COMPOSITE_CURSOR_RE.match(raw)
    if m_comp:
        return ParsedFollowCursor(raw=raw, time_ms=_digits_to_ms(m_comp.group(1)), message_id=m_comp.group(2))
    if _NUMERIC_TS_RE.match(raw):
        return ParsedFollowCursor(raw=raw, time_ms=_digits_to_ms(raw), message_id=None)
    if FOLLOW_MESSAGE_ID_RE.match(raw):
        return ParsedFollowCursor(raw=raw, time_ms=None, message_id=raw)
    iso_ms = _parse_time_ms(raw)
    if iso_ms is not None:
        return ParsedFollowCursor(raw=raw, time_ms=iso_ms, message_id=None)
    return ParsedFollowCursor(raw=raw, time_ms=None, message_id=None)


def _format_start_iso_from_ms(time_ms: int) -> str:
    sec = max(0.0, (time_ms - 1000) / 1000.0)
    dt = datetime.fromtimestamp(sec, tz=timezone.utc).replace(microsecond=0)
    return dt.isoformat().replace("+00:00", "Z")


def _extract_message_id(msg: Mapping[str, Any]) -> str:
    for key in ("message_id", "msg_id"):
        val = msg.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_sender_fields(msg: Mapping[str, Any]) -> tuple[str, str]:
    sender = msg.get("sender")
    sender_id = ""
    sender_type = ""
    if isinstance(sender, Mapping):
        for k in ("id", "sender_id", "open_id"):
            if isinstance(sender.get(k), str) and sender[k].strip():
                sender_id = sender[k].strip()
                break
        for k in ("sender_type", "type"):
            if isinstance(sender.get(k), str) and sender[k].strip():
                sender_type = sender[k].strip().lower()
                break
    if not sender_id and isinstance(msg.get("sender_id"), str):
        sender_id = msg["sender_id"].strip()
    if not sender_type:
        for k in ("sender_type", "type"):
            if isinstance(msg.get(k), str) and msg[k].strip():
                sender_type = msg[k].strip().lower()
                break
    return sender_id, sender_type


def extract_is_agent(msg: Mapping[str, Any]) -> bool | None:
    sender = msg.get("sender")
    values = (msg.get("is_agent"), sender.get("is_agent") if isinstance(sender, Mapping) else None)
    if any(value is True for value in values):
        return True
    return False if any(value is False for value in values) else None


def is_bot_or_agent_message(msg: Mapping[str, Any]) -> bool:
    return is_bot_message(msg) or extract_is_agent(msg) is True


def is_bot_message(msg: Mapping[str, Any]) -> bool:
    sender = msg.get("sender") if isinstance(msg.get("sender"), Mapping) else {}
    for container in (msg, sender):
        for k in ("sender_type", "type"):
            if str(container.get(k) or "").strip().lower() in {"app", "bot"}:
                return True
        if bool(container.get("is_bot")):
            return True
        if str(container.get("open_bot_id") or "").strip():
            return True
        for id_key in ("id", "sender_id", "open_id"):
            if str(container.get(id_key) or "").strip().startswith("cli_"):
                return True
    return False


def _extract_messages_list(resp: Any) -> list[Mapping[str, Any]]:
    if isinstance(resp, list):
        return [m for m in resp if isinstance(m, Mapping)]
    if isinstance(resp, Mapping):
        data = resp.get("data")
        if isinstance(data, Mapping):
            for key in ("items", "messages"):
                val = data.get(key)
                if isinstance(val, list):
                    return [m for m in val if isinstance(m, Mapping)]
        for key in ("items", "messages"):
            val = resp.get(key)
            if isinstance(val, list):
                return [m for m in val if isinstance(m, Mapping)]
    return []


def _format_composite_cursor(time_ms: int | None, msg_id: str) -> str | None:
    if time_ms is not None and msg_id:
        return f"{time_ms}:{msg_id}"
    if msg_id:
        return msg_id
    if time_ms is not None:
        return str(time_ms)
    return None


def _normalize_poll_message(msg: Mapping[str, Any], time_ms: int | None, msg_id: str) -> dict[str, Any]:
    sender_id, sender_type = _extract_sender_fields(msg)
    body = msg.get("body")
    content: Any = body.get("content") if isinstance(body, Mapping) and "content" in body else msg.get("content")
    normalized = {
        "message_id": msg_id,
        "create_time_ms": time_ms,
        "msg_type": str(msg.get("msg_type") or "").strip(),
        "sender_id": sender_id,
        "sender_type": sender_type or "user",
        "thread_id": msg.get("thread_id"),
        "parent_id": msg.get("parent_id"),
        "content": content,
    }
    is_agent = extract_is_agent(msg)
    if is_agent is not None:
        normalized["is_agent"] = is_agent
    return normalized


def filter_follow_poll_messages(
    raw_messages: Sequence[Mapping[str, Any]],
    *,
    effective_cursor: str | None = None,
    reverse_input: bool = False,
) -> dict[str, Any]:
    """Filter deleted, system, bot, and <= effective_cursor messages in pure memory."""
    ordered_raw = list(reversed(raw_messages)) if reverse_input else list(raw_messages)
    annotated: list[tuple[int, int | None, str, Mapping[str, Any]]] = []
    for idx, msg in enumerate(ordered_raw):
        tms = _parse_time_ms(msg.get("create_time") if "create_time" in msg else msg.get("create_time_ms"))
        mid = _extract_message_id(msg)
        annotated.append((idx, tms, mid, msg))
    if annotated and all(item[1] is not None for item in annotated):
        annotated.sort(key=lambda item: (item[1] or 0, item[0]))

    parsed = parse_follow_cursor(effective_cursor)
    cutoff_idx = -1
    if parsed.message_id:
        for pos, (_, _, mid, _) in enumerate(annotated):
            if mid == parsed.message_id:
                cutoff_idx = pos
    elif parsed.raw and parsed.time_ms is None:
        for pos, (_, _, mid, _) in enumerate(annotated):
            if mid and mid == parsed.raw:
                cutoff_idx = pos

    skipped = {"deleted": 0, "system": 0, "bot": 0, "before_cursor": 0}
    new_messages: list[dict[str, Any]] = []
    last_after_cursor: tuple[int | None, str] | None = None

    for pos, (_, tms, mid, msg) in enumerate(annotated):
        is_old = False
        if cutoff_idx >= 0:
            is_old = pos <= cutoff_idx
        elif parsed.time_ms is not None and tms is not None:
            if parsed.message_id:
                is_old = tms < parsed.time_ms or (tms == parsed.time_ms and mid == parsed.message_id)
            else:
                is_old = tms <= parsed.time_ms

        if is_old:
            skipped["before_cursor"] += 1
            continue

        last_after_cursor = (tms, mid)
        msg_type = str(msg.get("msg_type") or "").strip().lower()
        if bool(msg.get("deleted")) or msg_type == "deleted":
            skipped["deleted"] += 1
            continue
        if msg_type == "system":
            skipped["system"] += 1
            continue
        if is_bot_or_agent_message(msg):
            skipped["bot"] += 1
            continue
        new_messages.append(_normalize_poll_message(msg, tms, mid))

    latest_cursor = effective_cursor
    cursor_advanced = False
    if last_after_cursor is not None:
        cand = _format_composite_cursor(last_after_cursor[0], last_after_cursor[1])
        if cand and cand != effective_cursor:
            latest_cursor = cand
            cursor_advanced = True

    return {
        "fetched_count": len(annotated),
        "new_count": len(new_messages),
        "has_new": bool(new_messages),
        "latest_cursor": latest_cursor,
        "cursor_advanced": cursor_advanced,
        "skipped": skipped,
        "messages": new_messages,
    }


# ---------------------------------------------------------------------------
# CLI handler: `loop follow poll`
# ---------------------------------------------------------------------------

def cmd_follow_poll(
    args: argparse.Namespace,
    forge: Any,
    config: Mapping[str, Any],
    *,
    issue: Mapping[str, Any],
    canonical_ref: str,
    file_lock_fn: Callable[[Path], AbstractContextManager[Path]],
    fold_issue_fn: Callable[..., Any] | None,
    compute_cursor_state_fn: Callable[..., dict[str, Any]],
    save_poll_cursor_fn: Callable[..., Path],
    write_log: Any | None = None,
    read_transport_fn: Callable[[Mapping[str, Any]], Any] | None = None,
) -> int:
    """Pure-CLI 0-Token incremental pre-filter (`loop follow poll`)."""
    if fold_issue_fn is None:
        raise ValidationError("内部调用缺少 fold_issue_fn")

    raw_limit = getattr(args, "limit", DEFAULT_POLL_LIMIT)
    if raw_limit is None:
        limit = DEFAULT_POLL_LIMIT
    elif isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or not (MIN_POLL_LIMIT <= raw_limit <= MAX_POLL_LIMIT):
        raise ValidationError(f"--limit 必须为 {MIN_POLL_LIMIT}–{MAX_POLL_LIMIT} 之间的整数，收到：{raw_limit!r}")
    else:
        limit = raw_limit

    owner = resolve_follow_owner(forge, config, canonical_ref)
    folded = fold_issue_fn(issue, owner, write_log=write_log, forge=forge)
    if getattr(folded, "intake", None) is None:
        raise ValidationError(
            f"需求 {canonical_ref} 缺少有效 intake 记录，拒绝执行 loop follow poll（请先由搭档运行 `loop record intake --issue {canonical_ref}` 纳管）"
        )
    fb_dir = resolve_compat_fallback_dir(forge=forge, write_log=write_log)

    raw_group = getattr(args, "group", None)
    explicit_group: str | None = None
    if raw_group is not None:
        explicit_group = str(raw_group).strip()
        if not explicit_group:
            raise ValidationError("--group 不能为空白字符串")

    ledger_group = resolve_ledger_follow_group(folded)
    if explicit_group is not None:
        if ledger_group and explicit_group != ledger_group:
            raise ValidationError(
                f"--group ({explicit_group!r}) 与账本绑定的跟进群 ({ledger_group!r}) 不一致，拒绝跨群拉取"
            )
        bound_group = explicit_group
    else:
        bound_group = ledger_group

    state = compute_cursor_state_fn(folded, group=bound_group or None, fallback_dir=fb_dir)
    if not bound_group:
        bound_group = str(state.get("group") or "").strip()
    if not bound_group:
        raise ValidationError(f"需求 {canonical_ref} 未绑定跟进群，请先在路线或 follow(开始) 中配置群名，或显式传入 --group")

    save_empty_cursor = bool(getattr(args, "save_empty_cursor", False))
    quiet_if_empty = bool(getattr(args, "quiet_if_empty", False))
    claim_arg = getattr(args, "claim", None)
    caller_state, caller_ctx, _ = _resolve_caller_context()
    follow_caller = claim_arg is not None or caller_state == "invalid" or getattr(caller_ctx, "role", None) == "跟进"

    def check_access(folded):
        can_write, deny_reason = _check_follow_writer_permission(
            canonical_ref=canonical_ref,
            folded=folded,
            config=config,
            action_label="loop follow poll",
            claim_id=claim_arg,
            write_log=write_log,
            forge=forge,
        )
        if not can_write:
            raise ValidationError(deny_reason)

    if save_empty_cursor or follow_caller or external_follow(folded):
        check_access(folded)
    if save_empty_cursor:
        wl_entries = load_write_log_entries(write_log=write_log, forge=forge, ignore_corrupt_log=False)
        if is_issue_takeover_pending(issue, owner, wl_entries):
            raise ValidationError(
                f"需求 {canonical_ref} 处于换机待接管状态，拒绝更新本地拉取水位缓存；"
                f"请确认旧机已停止写入后由搭档执行 `loop sync --adopt-log --issue {canonical_ref}` 接管，"
                "或从旧机 write-log.jsonl 整体拷入该需求的全部条目"
            )
        if follow_caller:
            if not state.get("active"):
                raise ValidationError("当前需求群跟进已停止，禁止写入新的本地拉取水位缓存")
            active_group = str(compute_cursor_state_fn(folded, fallback_dir=fb_dir).get("group") or "").strip()
            if active_group and active_group != bound_group:
                raise ValidationError(
                    f"当前活跃跟进群为 {active_group!r}，禁止由旧群 {bound_group!r} 会话写入本地拉取水位缓存"
                )

    resolved_chat_id, alias_matched = resolve_group_chat_id(bound_group, fallback_dir=fb_dir)
    grp_state = (state.get("groups") or {}).get(bound_group) or {}
    effective_cursor = grp_state.get("effective_cursor")
    parsed_cursor = parse_follow_cursor(effective_cursor)

    lark_argv = [
        "im", "+chat-messages-list",
        "--as", "bot",
        "--chat-id", resolved_chat_id,
        "--no-reactions",
        "--page-size", str(limit),
    ]
    start_iso: str | None = None
    if parsed_cursor.time_ms is not None:
        start_iso = _format_start_iso_from_ms(parsed_cursor.time_ms)
        lark_argv.extend(["--start", start_iso, "--order", "asc"])
        reverse_input = False
    else:
        lark_argv.extend(["--order", "desc"])
        reverse_input = True
    lark_argv.extend(["--format", "json"])

    resp = run_lark_readonly(
        "list_messages",
        {
            "issue": canonical_ref,
            "group": bound_group,
            "resolved_chat_id": resolved_chat_id,
            "limit": limit,
            "effective_cursor": effective_cursor,
            "start": start_iso,
            "order": "asc" if not reverse_input else "desc",
        },
        lark_argv,
        is_simulated=is_simulated_forge(forge),
        read_transport_fn=read_transport_fn,
    )
    raw_messages = _extract_messages_list(resp)
    filtered = filter_follow_poll_messages(
        raw_messages,
        effective_cursor=effective_cursor,
        reverse_input=reverse_input,
    )

    poll_cache_updated = False
    save_cursor = not filtered["has_new"] and save_empty_cursor and filtered["cursor_advanced"] and filtered["latest_cursor"]
    if save_cursor or (follow_caller and external_follow(folded)):
        with issue_lock(canonical_ref, fallback_dir=fb_dir):
            forge.refresh()
            latest = fold_issue_fn(forge.get_issue(canonical_ref), owner, write_log=write_log, forge=forge)
            check_access(latest)
            if latest.latest_follow_toggle() != folded.latest_follow_toggle():
                raise ValidationError("拉取期间跟进已变更，丢弃本页")
            if save_cursor:
                save_poll_cursor_fn(
                    canonical_ref, bound_group, str(filtered["latest_cursor"]), lock_fn=file_lock_fn,
                    base_git_cursor=grp_state.get("git_cursor"), expected_effective_cursor=effective_cursor or "",
                    fallback_dir=fb_dir,
                )
                poll_cache_updated = True

    if not filtered["has_new"] and quiet_if_empty:
        return 0

    result: dict[str, Any] = {
        "issue": canonical_ref,
        "group": bound_group,
        "resolved_chat_id": resolved_chat_id,
        "alias_matched": alias_matched,
        "active": bool(state.get("active")),
        "interval_minutes": state.get("interval_minutes"),
        "interval_source": state.get("interval_source"),
        "git_cursor": grp_state.get("git_cursor"),
        "effective_cursor": effective_cursor,
        "latest_cursor": filtered["latest_cursor"],
        "cursor_advanced": filtered["cursor_advanced"],
        "poll_cache_updated": poll_cache_updated,
        "has_new": filtered["has_new"],
        "new_count": filtered["new_count"],
        "fetched_count": filtered["fetched_count"],
        "skipped": filtered["skipped"],
        "messages": filtered["messages"],
    }

    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"{canonical_ref} | 群={bound_group} | 间隔={result['interval_minutes']}m | "
            f"新消息={result['new_count']} | latest_cursor={result['latest_cursor'] or '无'}"
        )
    return 0
