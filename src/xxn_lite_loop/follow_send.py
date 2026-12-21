"""5.6 / 5.12 Controlled group-follow outbound channel:
- I5 caller identity & workdir boundary checks
- Inline-prechecked `loop follow send` with `--dry-run` preview and optional `--expected-sha256`
- Simulated-vs-real transport isolation, operation-scoped content-bound `--idempotency-key`, binary stdin pipe
- Pre-send readability/writability probe, pre-dispatch stderr idempotency key emit & Stage-B `CommitStageError` recovery
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from .commit_errors import CommitStageError
from .design_validate import ValidationError
from .file_locks import resolve_compat_fallback_dir
from .write_log import is_issue_takeover_pending, load_write_log_entries
from .follow_lark import (
    decode_stream as _decode_stream,
    resolve_executable_on_path as _resolve_executable_on_path,
    split_env_command,
    verify_message_in_chat,
)
from .follow_state import (
    resolve_follow_owner,
    FOLLOW_SEND_LOG_FILENAME,
    GROUP_ALIASES_FILENAME,
    _SHA256_HEX_RE,
    _canonical_issue_key,
    _check_follow_writer_permission,
    _has_control_chars,
    _now_utc_iso,
    _validate_alias_token,
    append_follow_send_log,
    is_follow_active_for_send,
    is_simulated_forge as _is_simulated_forge,
    load_group_aliases,
    probe_follow_send_log_writable,
    resolve_follow_home_dir,
    resolve_group_chat_id,
    resolve_ledger_follow_group,
    send_log_path,
    validate_follow_message_id,
)

__all__ = [
    "FOLLOW_SEND_LOG_FILENAME",
    "FOLLOW_TRANSPORT_CMD_ENV",
    "GROUP_ALIASES_FILENAME",
    "append_follow_send_log",
    "cmd_follow_send",
    "compute_send_content_digest12",
    "handle_follow_check_reply",
    "is_follow_active_for_send",
    "load_group_aliases",
    "resolve_follow_home_dir",
    "resolve_group_chat_id",
    "resolve_ledger_follow_group",
]

FOLLOW_TRANSPORT_CMD_ENV = "XXN_LOOP_FOLLOW_TRANSPORT_CMD"
_TRANSPORT_TIMEOUT_SECONDS = 60.0
_LARK_CLI_NETWORK_EXIT_CODE = 4
_IDEMPOTENCY_KEY_RE = re.compile(r"^loop-([0-9a-f]{16})-([0-9a-f]{12})$")


# ---------------------------------------------------------------------------
# 1. Controlled transport helpers (B1 / B2 / B5 / B8)
# ---------------------------------------------------------------------------

def _parse_reply_mode_args(args: argparse.Namespace) -> tuple[bool, str, str, bool]:
    is_markdown = bool(getattr(args, "markdown", False))
    reply_format = "markdown" if is_markdown else "text"
    raw_reply_to = getattr(args, "reply_to", None)
    reply_to = validate_follow_message_id(raw_reply_to, "--reply-to") if raw_reply_to is not None else ""
    reply_in_thread = bool(getattr(args, "reply_in_thread", False))
    if reply_in_thread and not reply_to:
        raise ValidationError("--reply-in-thread 必须配合 --reply-to <om_xxx> 使用")
    return is_markdown, reply_format, reply_to, reply_in_thread


def compute_send_content_digest12(
    canonical_ref: str,
    target_group: str,
    resolved_chat_id: str,
    reply_sha256: str,
    *,
    reply_format: str = "text",
    reply_to: str = "",
    reply_in_thread: bool = False,
) -> str:
    """Compute 12-hex content digest binding issue, group/chat_id, reply bytes, format, and reply target."""
    raw = json.dumps(
        [
            _canonical_issue_key(canonical_ref),
            target_group.strip(),
            resolved_chat_id.strip(),
            reply_sha256.strip().lower(),
            reply_format,
            reply_to,
            bool(reply_in_thread),
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


def _resolve_idempotency_key(raw_key: Any, digest12: str) -> str:
    if raw_key is None:
        return f"loop-{secrets.token_hex(8)}-{digest12}"
    if not isinstance(raw_key, str):
        raise ValidationError(f"--idempotency-key 必须为字符串，收到 {type(raw_key).__name__}")
    if _has_control_chars(raw_key):
        raise ValidationError(f"--idempotency-key 禁止包含控制字符：{raw_key!r}")
    cleaned = raw_key.strip()
    m = _IDEMPOTENCY_KEY_RE.match(cleaned)
    if not m or len(cleaned) > 50:
        raise ValidationError(
            f"--idempotency-key 格式非法（须为 loop-<16位随机十六进制>-<12位内容摘要>，总长 ≤50 字符），收到：{raw_key!r}"
        )
    if m.group(2) != digest12:
        raise ValidationError(
            f"--idempotency-key 内容摘要失配（键内 {m.group(2)} != 当前实算 {digest12}）："
            "需求、群、正文、格式或回复目标已变化，禁止复用旧幂等键"
        )
    return cleaned


class _SendOutcomeUnknown(RuntimeError):
    """The transport may have sent a message but yielded no usable receipt."""


def _extract_msg_id(payload: Any) -> str | None:
    if isinstance(payload, str):
        cleaned = payload.strip()
        return cleaned if cleaned and not _has_control_chars(cleaned) else None
    if isinstance(payload, Mapping):
        for container in (payload, payload.get("data") if isinstance(payload.get("data"), Mapping) else None):
            if not isinstance(container, Mapping):
                continue
            for field in ("msg_id", "message_id"):
                val = container.get(field)
                if isinstance(val, int) and not isinstance(val, bool):
                    return str(val)
                if isinstance(val, str):
                    cleaned = val.strip()
                    if cleaned and not _has_control_chars(cleaned):
                        return cleaned
    return None


def _parse_json_stdout(raw_stdout: str) -> Any:
    text = (raw_stdout or "").strip()
    if not text:
        raise _SendOutcomeUnknown("受控发送传输未输出 JSON 回执")
    try:
        return json.loads(text)
    except ValueError:
        for line in reversed(text.splitlines()):
            cand = line.strip()
            if cand.startswith("{") and cand.endswith("}"):
                try:
                    return json.loads(cand)
                except ValueError:
                    continue
        raise _SendOutcomeUnknown(f"受控发送传输输出不是合法 JSON：{text[:200]!r}")


def _split_transport_cmd(raw_cmd: str) -> list[str]:
    return split_env_command(raw_cmd, FOLLOW_TRANSPORT_CMD_ENV)


def _prepare_send_transport(
    payload: Mapping[str, Any],
    *,
    raw_bytes: bytes,
    is_simulated: bool,
    transport_fn: Callable[[Mapping[str, Any]], Any] | None = None,
) -> tuple[list[str], bytes] | None:
    """Validate transport routing & resolve executable BEFORE dispatching outbound send."""
    if transport_fn is not None:
        return None
    raw_env_val = os.environ.get(FOLLOW_TRANSPORT_CMD_ENV)
    raw_cmd = (raw_env_val or "").strip()
    if is_simulated:
        if not raw_cmd:
            raise ValidationError(
                "模拟账本模式下禁止回落真实 lark-cli 发送群消息，"
                f"请提供离线传输器 {FOLLOW_TRANSPORT_CMD_ENV} 或 Python transport_fn"
            )
        argv = _split_transport_cmd(raw_cmd)
        stdin_bytes = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
        return argv, stdin_bytes
    if raw_env_val is not None:
        raise ValidationError(
            f"真实托管账本模式下禁止设置环境变量 {FOLLOW_TRANSPORT_CMD_ENV}（包括空值或纯空白）替换受控发送传输"
        )
    lark_exe = _resolve_executable_on_path("lark-cli")
    if lark_exe is None:
        raise ValidationError("未在系统 PATH 中找到 lark-cli 可执行文件")

    content_flag = "--markdown" if payload.get("format") == "markdown" else "--text"
    reply_to = str(payload.get("reply_to") or "").strip()
    reply_in_thread = bool(payload.get("reply_in_thread", False))
    if reply_to:
        argv = [lark_exe, "im", "+messages-reply", "--as", "bot", "--message-id", reply_to]
        if reply_in_thread:
            argv.append("--reply-in-thread")
        argv.extend([
            "--idempotency-key", str(payload["idempotency_key"]),
            content_flag, "-", "--format", "json",
        ])
    else:
        argv = [
            lark_exe, "im", "+messages-send", "--as", "bot",
            "--chat-id", str(payload["resolved_chat_id"]),
            "--idempotency-key", str(payload["idempotency_key"]),
            content_flag, "-", "--format", "json",
        ]
    return argv, raw_bytes


def _dispatch_send_transport(
    payload: Mapping[str, Any],
    *,
    raw_bytes: bytes,
    is_simulated: bool,
    transport_fn: Callable[[Mapping[str, Any]], Any] | None = None,
    prepared: tuple[list[str], bytes] | None = None,
) -> str:
    if transport_fn is not None:
        msg_id = _extract_msg_id(transport_fn(dict(payload)))
        if not msg_id:
            raise _SendOutcomeUnknown("受控发送传输未返回有效 msg_id/message_id")
        return msg_id

    if prepared is None:
        prepared = _prepare_send_transport(payload, raw_bytes=raw_bytes, is_simulated=is_simulated)
        assert prepared is not None
    argv, stdin_bytes = prepared

    try:
        proc = subprocess.run(argv, input=stdin_bytes, capture_output=True, text=False, check=False, timeout=_TRANSPORT_TIMEOUT_SECONDS)
    except (ConnectionError, InterruptedError, TimeoutError):
        raise
    except OSError as exc:
        raise ValidationError(f"受控发送传输执行失败：{exc}") from exc

    stdout_text, stderr_text = _decode_stream(proc.stdout), _decode_stream(proc.stderr)
    # POSIX signals and Windows NTSTATUS errors can terminate a process before it reports a receipt.
    if proc.returncode < 0 or (os.name == "nt" and proc.returncode >= 0xC0000000):
        raise _SendOutcomeUnknown(f"受控发送传输进程异常中断（rc={proc.returncode}）")
    if not is_simulated and proc.returncode == _LARK_CLI_NETWORK_EXIT_CODE:
        raise _SendOutcomeUnknown(f"受控发送传输网络异常（rc={proc.returncode}）：{(stderr_text or stdout_text).strip()}")
    if proc.returncode != 0:
        raise ValidationError(f"受控发送传输返回非零退出码（rc={proc.returncode}）：{(stderr_text or stdout_text).strip()}")

    receipt = _parse_json_stdout(stdout_text)
    msg_id = _extract_msg_id(receipt) if isinstance(receipt, Mapping) else None
    if not msg_id:
        raise _SendOutcomeUnknown("受控发送传输返回 JSON 缺少有效 msg_id/message_id")
    return msg_id


# ---------------------------------------------------------------------------
# 3. CLI handlers (`check-reply` ticket enhancement & `send`)
# ---------------------------------------------------------------------------

def _read_reply_file_bytes(file_arg: str) -> tuple[bytes, str, str]:
    try:
        raw_bytes = Path(file_arg).read_bytes()
    except OSError as exc:
        raise ValidationError(f"读取回复稿文件失败：{exc}") from exc
    try:
        reply_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(f"回复稿文件不是合法 UTF-8 编码：{exc}") from exc
    return raw_bytes, reply_text, hashlib.sha256(raw_bytes).hexdigest()


def handle_follow_check_reply(
    args: argparse.Namespace,
    forge: Any,
    config: Mapping[str, Any],
    *,
    issue: Mapping[str, Any],
    canonical_ref: str,
    file_lock_fn: Callable[[Path], AbstractContextManager[Path]] | None = None,
    check_reply_fn: Callable[..., dict[str, Any]],
    write_log: Any | None = None,
    fold_issue_fn: Callable[..., Any] | None = None,
) -> int:
    """Pure read-only `loop follow check-reply` with byte-accurate SHA-256 and ledger group binding check."""
    del file_lock_fn
    is_markdown, reply_format, reply_to, reply_in_thread = _parse_reply_mode_args(args)
    _, reply_text, reply_sha256 = _read_reply_file_bytes(str(args.file))
    scenario = str(getattr(args, "scenario", "normal") or "normal")
    report = dict(
        check_reply_fn(
            reply_text,
            issue_title=str(issue.get("title") or ""),
            issue_ref=canonical_ref,
            scenario=scenario,
            markdown=is_markdown,
        )
    )
    report["errors"] = list(report.get("errors") or [])
    report["checks"] = dict(report.get("checks") or {})

    raw_group = getattr(args, "group", None)
    explicit_group: str | None = None
    if raw_group is not None:
        explicit_group = str(raw_group).strip()
        if not explicit_group:
            report["ok"] = False
            report["errors"].append("--group 不能为空白字符串")
            report["checks"]["group_binding"] = False

    ledger_group = ""
    if fold_issue_fn is not None and (owner := resolve_follow_owner(forge, config, canonical_ref)):
        folded = fold_issue_fn(issue, owner, write_log=write_log, forge=forge)
        ledger_group = resolve_ledger_follow_group(folded)

    bound_group: str | None = None
    if explicit_group is not None:
        if explicit_group:
            bound_group = explicit_group
            if ledger_group and explicit_group != ledger_group:
                report["ok"] = False
                report["errors"].append(f"--group ({explicit_group!r}) 与账本绑定的跟进群 ({ledger_group!r}) 不一致，拒绝跨群预检")
                report["checks"]["group_binding"] = False
            elif ledger_group:
                report["checks"]["group_binding"] = True
    else:
        bound_group = ledger_group or None

    resolved_chat_id: str | None = None
    if report["ok"] and bound_group:
        fb_dir = resolve_compat_fallback_dir(forge=forge, write_log=write_log)
        resolved_chat_id, _ = resolve_group_chat_id(bound_group, fallback_dir=fb_dir)

    report["group"] = bound_group
    if resolved_chat_id is not None:
        report["resolved_chat_id"] = resolved_chat_id
    report["format"] = reply_format
    report["reply_to"] = reply_to or None
    report["reply_in_thread"] = reply_in_thread
    report["reply_sha256"] = reply_sha256

    if getattr(args, "json", False):
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif report["ok"]:
        print(f"OK: {canonical_ref} 回复格式预检通过（scenario={scenario}, group={bound_group or '无'}, sha256={reply_sha256}）")
    else:
        print(f"FAIL: {canonical_ref} 回复格式预检未通过（scenario={scenario}）：")
        for err in report["errors"]:
            print(f"  - {err}")
    return 0 if report["ok"] else 1


def cmd_follow_send(
    args: argparse.Namespace,
    forge: Any,
    config: Mapping[str, Any],
    *,
    issue: Mapping[str, Any],
    canonical_ref: str,
    file_lock_fn: Callable[[Path], AbstractContextManager[Path]],
    fold_issue_fn: Callable[..., Any] | None,
    check_reply_fn: Callable[..., dict[str, Any]],
    write_log: Any | None = None,
    transport_fn: Callable[[Mapping[str, Any]], Any] | None = None,
    read_transport_fn: Callable[[Mapping[str, Any]], Any] | None = None,
) -> int:
    """5.6 / 5.12 `loop follow send` controlled outbound channel (inline precheck, `--dry-run`, zero Git writes)."""
    if fold_issue_fn is None:
        raise ValidationError("内部调用缺少 fold_issue_fn")

    is_markdown, reply_format, reply_to, reply_in_thread = _parse_reply_mode_args(args)
    target_group = _validate_alias_token(getattr(args, "group", ""), "--group")
    scenario = str(getattr(args, "scenario", "") or "").strip()
    raw_expected_sha = getattr(args, "expected_sha256", None)
    expected_sha256: str | None = None
    if raw_expected_sha is not None:
        cleaned_sha = str(raw_expected_sha).strip()
        if not _SHA256_HEX_RE.match(cleaned_sha):
            raise ValidationError(f"--expected-sha256 必须为 64 位合法十六进制字符串，收到：{cleaned_sha!r}")
        expected_sha256 = cleaned_sha.lower()
    raw_idempotency_key = getattr(args, "idempotency_key", None)
    dry_run = bool(getattr(args, "dry_run", False))

    owner = resolve_follow_owner(forge, config, canonical_ref)
    wl_entries = load_write_log_entries(write_log=write_log, forge=forge, ignore_corrupt_log=False)
    folded = fold_issue_fn(issue, owner, write_log=write_log, forge=forge, write_log_entries=wl_entries)
    fb_dir = resolve_compat_fallback_dir(forge=forge, write_log=write_log)

    can_send, deny_reason = _check_follow_writer_permission(
        canonical_ref=canonical_ref,
        folded=folded,
        config=config,
        action_label="loop follow send",
        claim_id=getattr(args, "claim", None),
        write_log=write_log,
        forge=forge,
    )
    if not can_send:
        raise ValidationError(deny_reason)
    if is_issue_takeover_pending(issue, owner, wl_entries):
        raise ValidationError(
            f"需求 {canonical_ref} 处于换机待接管状态，拒绝执行 loop follow send；"
            f"请确认旧机已停止写入后由搭档执行 `loop sync --adopt-log --issue {canonical_ref}` 接管，"
            "或从旧机 write-log.jsonl 整体拷入该需求的全部条目"
        )
    if getattr(folded, "intake", None) is None:
        raise ValidationError(
            f"需求 {canonical_ref} 缺少有效 intake 记录，拒绝执行 loop follow send（请先由搭档运行 `loop record intake --issue {canonical_ref}` 纳管）"
        )

    active_ok, active_reason = is_follow_active_for_send(folded)
    if not active_ok:
        raise ValidationError(active_reason)
    ledger_group = resolve_ledger_follow_group(folded)
    if not ledger_group or target_group != ledger_group:
        raise ValidationError(f"目标群 {target_group!r} 与需求账本绑定的跟进群 {ledger_group!r} 不一致，拒绝跨群发送")

    raw_bytes, reply_text, actual_sha256 = _read_reply_file_bytes(str(args.file))
    if expected_sha256 is not None and actual_sha256 != expected_sha256:
        raise ValidationError(f"回复稿哈希校验失败：文件实算 {actual_sha256} != --expected-sha256 {expected_sha256}（稿件已被改动）")

    report = check_reply_fn(
        reply_text,
        issue_title=str(issue.get("title") or ""),
        issue_ref=canonical_ref,
        scenario=scenario,
        markdown=is_markdown,
    )
    if not report.get("ok"):
        raise ValidationError(f"发送前内联内容预检未通过：{'; '.join(str(e) for e in (report.get('errors') or ()))}")

    is_simulated = _is_simulated_forge(forge)
    if dry_run:
        resolved_chat_id, alias_matched = resolve_group_chat_id(target_group, fallback_dir=fb_dir)
        if reply_to:
            verify_message_in_chat(
                reply_to,
                resolved_chat_id,
                is_simulated=is_simulated,
                read_transport_fn=read_transport_fn,
            )
        digest12 = compute_send_content_digest12(
            canonical_ref, target_group, resolved_chat_id, actual_sha256,
            reply_format=reply_format, reply_to=reply_to, reply_in_thread=reply_in_thread,
        )
        validated_key = _resolve_idempotency_key(raw_idempotency_key, digest12) if raw_idempotency_key is not None else None
        preview: dict[str, Any] = {
            "ok": True,
            "dry_run": True,
            "issue": canonical_ref,
            "group": target_group,
            "resolved_chat_id": resolved_chat_id,
            "alias_matched": alias_matched,
            "scenario": scenario,
            "format": reply_format,
            "reply_to": reply_to or None,
            "reply_in_thread": reply_in_thread,
            "reply_sha256": actual_sha256,
            "content_digest12": digest12,
            "idempotency_key": validated_key,
            "text_preview": reply_text[:200],
            "precheck": report,
        }
        if getattr(args, "json", False):
            print(json.dumps(preview, ensure_ascii=False, indent=2))
        else:
            print(
                f"DRY-RUN: {canonical_ref} -> {target_group} ({resolved_chat_id}) "
                f"scenario={scenario} format={reply_format} sha256={actual_sha256}"
            )
            print(f"PREVIEW: {reply_text[:200]}")
        return 0

    log_path = send_log_path(fallback_dir=fb_dir)
    if log_path is None:
        raise ValidationError("无法解析本地 Loop 存储目录以写入 follow-send-log.jsonl")

    lock_cm = file_lock_fn(log_path.parent / ".follow-send-log.lock")
    try:
        lock_cm.__enter__()
    except OSError as exc:
        raise ValidationError(f"发送回执目录不可写，无法获取发送锁（{log_path.parent}），发送前已阻断（0 消息发出）：{exc}") from exc

    exc_info: tuple[Any, Any, Any] = (None, None, None)
    try:
        resolved_chat_id, alias_matched = resolve_group_chat_id(target_group, fallback_dir=fb_dir)
        probe_follow_send_log_writable(log_path)

        if reply_to:
            verify_message_in_chat(
                reply_to,
                resolved_chat_id,
                is_simulated=is_simulated,
                read_transport_fn=read_transport_fn,
            )

        digest12 = compute_send_content_digest12(
            canonical_ref, target_group, resolved_chat_id, actual_sha256,
            reply_format=reply_format, reply_to=reply_to, reply_in_thread=reply_in_thread,
        )
        idempotency_key = _resolve_idempotency_key(raw_idempotency_key, digest12)
        transport_payload = {
            "issue": canonical_ref,
            "group": target_group,
            "resolved_chat_id": resolved_chat_id,
            "text": reply_text,
            "reply_sha256": actual_sha256,
            "scenario": scenario,
            "format": reply_format,
            "reply_to": reply_to or None,
            "reply_in_thread": reply_in_thread,
            "idempotency_key": idempotency_key,
        }
        prepared_transport = _prepare_send_transport(
            transport_payload, raw_bytes=raw_bytes, is_simulated=is_simulated, transport_fn=transport_fn,
        )

        # Emit idempotency key to stderr BEFORE dispatching so an interrupted process never loses it.
        print(
            f"IDEMPOTENCY_KEY: {idempotency_key}（1 小时内可带 --idempotency-key {idempotency_key} 重试，超时须先核对群消息）",
            file=sys.stderr,
            flush=True,
        )

        try:
            msg_id = _dispatch_send_transport(
                transport_payload,
                raw_bytes=raw_bytes,
                is_simulated=is_simulated,
                transport_fn=transport_fn,
                prepared=prepared_transport,
            )
        except (
            _SendOutcomeUnknown, subprocess.SubprocessError, ConnectionError, InterruptedError, TimeoutError, KeyboardInterrupt,
        ) as exc:
            recovery = (
                f"发送结果未知（idempotency_key={idempotency_key}，群={target_group} / {resolved_chat_id}）："
                f"1 小时内可带原键重试（追加 --idempotency-key {idempotency_key} 执行原 `loop follow send` 命令）；"
                "超时须先核对群消息确认是否已发出，若已发出请勿重发，确认未发出后再重新发送。"
            )
            raise CommitStageError(
                f"阶段 B 发送结果未知：{str(exc) or type(exc).__name__}。补救路径：{recovery}",
                exit_code=3,
                stage="B",
                issue_ref=canonical_ref,
                recovery=recovery,
                details={
                    "outcome_unknown": True,
                    "group": target_group,
                    "resolved_chat_id": resolved_chat_id,
                    "reply_sha256": actual_sha256,
                    "scenario": scenario,
                    "format": reply_format,
                    "reply_to": reply_to or None,
                    "reply_in_thread": reply_in_thread,
                    "idempotency_key": idempotency_key,
                },
                cause=exc,
            ) from exc

        receipt_entry: dict[str, Any] = {
            "issue": canonical_ref,
            "group": target_group,
            "resolved_chat_id": resolved_chat_id,
            "msg_id": msg_id,
            "reply_sha256": actual_sha256,
            "scenario": scenario,
            "idempotency_key": idempotency_key,
            "at": _now_utc_iso(),
        }
        if reply_format != "text":
            receipt_entry["format"] = reply_format
        if reply_to:
            receipt_entry["reply_to"] = reply_to
        if reply_in_thread:
            receipt_entry["reply_in_thread"] = True
        try:
            append_follow_send_log(receipt_entry, lock_fn=file_lock_fn, fallback_dir=fb_dir)
        except (OSError, UnicodeError, ValueError) as exc:
            recovery = (
                f"群消息已发出（msg_id={msg_id}，群={target_group} / {resolved_chat_id}），"
                "请勿盲目重试 `loop follow send`；请修复本地目录权限或磁盘空间后，"
                f"手工向 {log_path} 补记回执（msg_id={msg_id}, reply_sha256={actual_sha256}）"
            )
            raise CommitStageError(
                f"阶段 B 群消息已发出（msg_id={msg_id}），但本机 follow-send-log.jsonl 落盘失败：{exc}。补救路径：{recovery}",
                exit_code=4,
                stage="B",
                issue_ref=canonical_ref,
                recovery=recovery,
                details={
                    "sent": True,
                    "msg_id": msg_id,
                    "group": target_group,
                    "resolved_chat_id": resolved_chat_id,
                    "reply_sha256": actual_sha256,
                    "scenario": scenario,
                    "idempotency_key": idempotency_key,
                    "receipt_write_failed": True,
                },
                cause=exc,
            ) from exc
    except BaseException:
        exc_info = sys.exc_info()
        raise
    finally:
        lock_cm.__exit__(*exc_info)

    if getattr(args, "json", False):
        print(json.dumps({"ok": True, **receipt_entry, "alias_matched": alias_matched}, ensure_ascii=False, indent=2))
    else:
        print(f"SENT: {canonical_ref} -> {target_group} ({resolved_chat_id}) msg_id={msg_id} sha256={actual_sha256}")
    return 0
