"""5.6 / 5.12 Controlled group-follow outbound channel:
- I5 caller identity & workdir boundary checks
- Four-check guarded `loop follow send --expected-sha256`
- Simulated-vs-real transport isolation, deterministic `--idempotency-key`, binary stdin pipe
- Pre-send readability/writability probe, pre-dispatch single-use ticket consumption & Stage-B `CommitStageError` recovery
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from .commit_errors import CommitStageError
from .design_validate import ValidationError
from .file_locks import resolve_compat_fallback_dir
from .follow_state import (
    FOLLOW_PRECHECK_CACHE_FILENAME,
    FOLLOW_SEND_LOG_FILENAME,
    GROUP_ALIASES_FILENAME,
    _SHA256_HEX_RE,
    _canonical_issue_key,
    _has_control_chars,
    _now_utc_iso,
    _validate_alias_token,
    append_follow_send_log,
    consume_follow_precheck_ticket,
    is_follow_active_for_send,
    load_follow_precheck_cache,
    load_group_aliases,
    probe_follow_send_log_writable,
    resolve_follow_home_dir,
    resolve_group_chat_id,
    resolve_ledger_follow_group,
    save_follow_precheck_ticket,
    send_log_path,
    verify_follow_precheck_ticket,
)
from .paths import (
    WorkdirContext,
    _is_valid_abs_session_root_syntax,
    classify_loop_workdir,
    is_cwd_within_brief_workdir,
    is_path_within_session_root,
)

__all__ = [
    "FOLLOW_PRECHECK_CACHE_FILENAME",
    "FOLLOW_SEND_LOG_FILENAME",
    "FOLLOW_TRANSPORT_CMD_ENV",
    "GROUP_ALIASES_FILENAME",
    "append_follow_send_log",
    "cmd_follow_send",
    "consume_follow_precheck_ticket",
    "handle_follow_check_reply",
    "is_follow_active_for_send",
    "load_follow_precheck_cache",
    "load_group_aliases",
    "resolve_follow_home_dir",
    "resolve_group_chat_id",
    "resolve_ledger_follow_group",
    "save_follow_precheck_ticket",
    "verify_follow_precheck_ticket",
]

FOLLOW_TRANSPORT_CMD_ENV = "XXN_LOOP_FOLLOW_TRANSPORT_CMD"
_TRANSPORT_TIMEOUT_SECONDS = 60.0
_LARK_CLI_NETWORK_EXIT_CODE = 4
_TICKET_MISSING_HINT = (
    "未命中有效的回复稿预检票据（未预检、换群、群别名已改绑、换场景或改稿），"
    "请先执行 `loop follow check-reply --issue <仓#号> --group <群> --file <回复稿.md> --scenario <场景> --json`"
)


# ---------------------------------------------------------------------------
# 1. Caller identity & workdir boundary checks (I5)
# ---------------------------------------------------------------------------

def _resolve_caller_context(*, cwd: str | None = None, env: Mapping[str, str] | None = None) -> tuple[str, WorkdirContext | None, str]:
    env_map = os.environ if env is None else env
    eff_cwd = os.getcwd() if cwd is None else cwd
    if "XXN_LOOP_SESSION_ROOT" in env_map:
        if env_map.get("XXN_LOOP_HOME") == "":
            return "invalid", None, "已设置 XXN_LOOP_SESSION_ROOT 时，XXN_LOOP_HOME 不得为空字符串（I5）"
        raw_sr = env_map["XXN_LOOP_SESSION_ROOT"]
        if not _is_valid_abs_session_root_syntax(raw_sr):
            return "invalid", None, f"XXN_LOOP_SESSION_ROOT 语法非法：{raw_sr!r}（I5）"
        sr_cls = classify_loop_workdir(raw_sr)
        if sr_cls.state != "outside_loop_home":
            if sr_cls.state != "valid_role" or sr_cls.context is None:
                return "invalid", None, "XXN_LOOP_SESSION_ROOT 位于 Loop 根目录内但非合法角色目录（I5）"
            cwd_cls = classify_loop_workdir(eff_cwd)
            if cwd_cls.state != "valid_role" or cwd_cls.context is None:
                return "invalid", None, "当前工作目录不在会话启动根对应的合法角色目录内（I5）"
            ok_sub, _, _, err_msg = is_path_within_session_root(eff_cwd, raw_sr, cwd_ctx=cwd_cls.context)
            return ("valid_role", cwd_cls.context, "") if ok_sub else ("invalid", None, err_msg)
    cls = classify_loop_workdir(eff_cwd)
    if cls.state == "outside_loop_home":
        return "outside_loop_home", None, ""
    if cls.state == "valid_role" and cls.context is not None:
        return "valid_role", cls.context, ""
    return "invalid", None, "当前目录位于 Loop 根目录内但非合法角色目录（I5）"


def _check_follow_writer_permission(
    *,
    canonical_ref: str,
    folded: Any | None,
    cwd: str | None = None,
    action_label: str = "loop follow send",
) -> tuple[bool, str]:
    eff_cwd = os.getcwd() if cwd is None else cwd
    state, ctx, err = _resolve_caller_context(cwd=eff_cwd)
    if state == "invalid":
        return False, f"{err}，禁止执行 {action_label}"
    if state == "outside_loop_home":
        return True, ""
    assert ctx is not None
    if ctx.role not in {"跟进", "搭档"}:
        return False, f"{ctx.role}会话禁止执行 {action_label}（仅跟进会话或搭档会话允许）"
    if ctx.role == "跟进":
        if not ctx.issue_ref or _canonical_issue_key(ctx.issue_ref) != _canonical_issue_key(canonical_ref):
            return False, f"跟进会话工作目录所属需求为 {ctx.issue_ref!r}，禁止跨需求执行 {action_label}（目标 {canonical_ref!r}，I5）"
        if folded is not None:
            by_key = getattr(folded, "by_key", {}) or {}
            own_brief_key = f"brief:跟进#{ctx.attempt}"
            brief_rec = by_key.get(own_brief_key)
            if not isinstance(brief_rec, Mapping) or brief_rec.get("kind") != "brief":
                return False, f"在 {canonical_ref} 中未找到当前跟进简报 {own_brief_key}，禁止执行 {action_label}（I5）"
            if f"stopped:{own_brief_key}" in by_key:
                return False, f"简报 {own_brief_key} 已记 stopped，禁止执行 {action_label}（I4/I5）"
            unit_attempts = getattr(folded, "unit_attempts", None)
            if isinstance(unit_attempts, Mapping):
                att_obj = (unit_attempts.get("跟进") or {}).get(ctx.attempt) if isinstance(unit_attempts.get("跟进"), Mapping) else None
                if att_obj is not None and getattr(att_obj, "stopped", None) is not None:
                    return False, f"简报 {own_brief_key} 已记 stopped，禁止执行 {action_label}（I4/I5）"
            if not is_cwd_within_brief_workdir(eff_cwd, brief_rec.get("workdir")):
                return False, f"当前工作目录 {eff_cwd!r} 不在简报 {own_brief_key} 的 workdir {brief_rec.get('workdir')!r} 内（I5）"
    return True, ""


# ---------------------------------------------------------------------------
# 2. Controlled transport helpers (B1 / B2 / B5 / B8)
# ---------------------------------------------------------------------------

def _is_simulated_forge(forge: Any) -> bool:
    return forge is not None and any(cls.__name__ == "FakeForge" for cls in type(forge).__mro__)


def _build_idempotency_key(canonical_ref: str, resolved_chat_id: str, reply_sha256: str, ticket_checked_at: str) -> str:
    raw = f"{canonical_ref}|{resolved_chat_id}|{reply_sha256}|{ticket_checked_at}".encode("utf-8")
    return f"loop-{hashlib.sha256(raw).hexdigest()[:40]}"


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
    try:
        parts = shlex.split(raw_cmd, posix=(os.name != "nt"))
    except ValueError as exc:
        raise ValidationError(f"{FOLLOW_TRANSPORT_CMD_ENV} 解析失败：{exc}") from exc
    if os.name == "nt":
        parts = [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in {'"', "'"} else p for p in parts]
    cleaned = [p for p in parts if p]
    if not cleaned:
        raise ValidationError(f"{FOLLOW_TRANSPORT_CMD_ENV} 不能为空")
    return cleaned


def _decode_stream(data: Any) -> str:
    return data.decode("utf-8", errors="replace") if isinstance(data, (bytes, bytearray)) else str(data or "")


def _resolve_executable_on_path(
    name: str, *, env: Mapping[str, str] | None = None, is_windows: bool | None = None,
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


def _prepare_send_transport(
    payload: Mapping[str, Any],
    *,
    raw_bytes: bytes,
    is_simulated: bool,
    transport_fn: Callable[[Mapping[str, Any]], Any] | None = None,
) -> tuple[list[str], bytes] | None:
    """Validate transport routing & resolve executable BEFORE consuming the precheck ticket."""
    if transport_fn is not None:
        return None
    raw_env_val = os.environ.get(FOLLOW_TRANSPORT_CMD_ENV)
    raw_cmd = (raw_env_val or "").strip()
    if is_simulated:
        if not raw_cmd:
            raise ValidationError(
                "模拟账本（FakeForge）模式下禁止回落真实 lark-cli 发送群消息，"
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
    argv = [
        lark_exe, "im", "+messages-send", "--as", "bot",
        "--chat-id", str(payload["resolved_chat_id"]),
        "--idempotency-key", str(payload["idempotency_key"]),
        "--text", "-", "--format", "json",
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
    file_lock_fn: Callable[[Path], AbstractContextManager[Path]],
    check_reply_fn: Callable[..., dict[str, Any]],
    write_log: Any | None = None,
    fold_issue_fn: Callable[..., Any] | None = None,
) -> int:
    """Enhanced `loop follow check-reply` with byte-accurate SHA-256 and 5-tuple precheck tickets."""
    _, reply_text, reply_sha256 = _read_reply_file_bytes(str(args.file))
    scenario = str(getattr(args, "scenario", "normal") or "normal")
    report = dict(check_reply_fn(reply_text, issue_title=str(issue.get("title") or ""), issue_ref=canonical_ref, scenario=scenario))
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

    folded: Any | None = None
    ledger_group = ""
    if fold_issue_fn is not None and "owner" in config:
        folded = fold_issue_fn(issue, str(config["owner"]), write_log=write_log, forge=forge)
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

    precheck_cached = False
    resolved_chat_id: str | None = None
    if report["ok"] and bound_group:
        can_write, _ = _check_follow_writer_permission(canonical_ref=canonical_ref, folded=folded, action_label="loop follow check-reply")
        if can_write:
            fb_dir = resolve_compat_fallback_dir(forge=forge, write_log=write_log)
            resolved_chat_id, _ = resolve_group_chat_id(bound_group, fallback_dir=fb_dir)
            save_follow_precheck_ticket(
                canonical_ref, bound_group, scenario, reply_sha256,
                resolved_chat_id=resolved_chat_id, lock_fn=file_lock_fn, fallback_dir=fb_dir,
            )
            precheck_cached = True

    report["group"] = bound_group
    if resolved_chat_id is not None:
        report["resolved_chat_id"] = resolved_chat_id
    report["reply_sha256"] = reply_sha256
    report["precheck_cached"] = precheck_cached

    if getattr(args, "json", False):
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif report["ok"]:
        print(f"OK: {canonical_ref} 回复格式预检通过（scenario={scenario}, group={bound_group or '无'}, sha256={reply_sha256}, precheck_cached={precheck_cached}）")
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
) -> int:
    """5.6 / 5.12 `loop follow send` controlled outbound channel (zero Git / write-log writes)."""
    if fold_issue_fn is None:
        raise ValidationError("内部调用缺少 fold_issue_fn")

    target_group = _validate_alias_token(getattr(args, "group", ""), "--group")
    scenario = str(getattr(args, "scenario", "") or "").strip()
    raw_expected_sha = str(getattr(args, "expected_sha256", "") or "").strip()
    if not _SHA256_HEX_RE.match(raw_expected_sha):
        raise ValidationError(f"--expected-sha256 必须为 64 位合法十六进制字符串，收到：{raw_expected_sha!r}")
    expected_sha256 = raw_expected_sha.lower()

    folded = fold_issue_fn(issue, str(config["owner"]), write_log=write_log, forge=forge)
    fb_dir = resolve_compat_fallback_dir(forge=forge, write_log=write_log)

    can_send, deny_reason = _check_follow_writer_permission(canonical_ref=canonical_ref, folded=folded, action_label="loop follow send")
    if not can_send:
        raise ValidationError(deny_reason)

    active_ok, active_reason = is_follow_active_for_send(folded)
    if not active_ok:
        raise ValidationError(active_reason)
    ledger_group = resolve_ledger_follow_group(folded)
    if not ledger_group or target_group != ledger_group:
        raise ValidationError(f"目标群 {target_group!r} 与需求账本绑定的跟进群 {ledger_group!r} 不一致，拒绝跨群发送")

    raw_bytes, reply_text, actual_sha256 = _read_reply_file_bytes(str(args.file))
    if actual_sha256 != expected_sha256:
        raise ValidationError(f"回复稿哈希校验失败：文件实算 {actual_sha256} != --expected-sha256 {expected_sha256}（稿件已被改动）")

    is_simulated = _is_simulated_forge(forge)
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
        ticket = verify_follow_precheck_ticket(
            canonical_ref, target_group, scenario, actual_sha256, resolved_chat_id=resolved_chat_id, fallback_dir=fb_dir,
        )
        if ticket is None:
            raise ValidationError(_TICKET_MISSING_HINT)

        report = check_reply_fn(reply_text, issue_title=str(issue.get("title") or ""), issue_ref=canonical_ref, scenario=scenario)
        if not report.get("ok"):
            raise ValidationError(f"发送前二次内容预检未通过：{'; '.join(str(e) for e in (report.get('errors') or ()))}")

        probe_follow_send_log_writable(log_path)

        idempotency_key = _build_idempotency_key(canonical_ref, resolved_chat_id, actual_sha256, str(ticket.get("checked_at") or ""))
        transport_payload = {
            "issue": canonical_ref,
            "group": target_group,
            "resolved_chat_id": resolved_chat_id,
            "text": reply_text,
            "reply_sha256": actual_sha256,
            "scenario": scenario,
            "idempotency_key": idempotency_key,
        }
        prepared_transport = _prepare_send_transport(
            transport_payload, raw_bytes=raw_bytes, is_simulated=is_simulated, transport_fn=transport_fn,
        )

        try:
            consumed = consume_follow_precheck_ticket(
                canonical_ref, target_group, resolved_chat_id, scenario, actual_sha256,
                lock_fn=file_lock_fn, fallback_dir=fb_dir,
            )
        except OSError as exc:
            raise ValidationError(f"发送前原子消耗预检票据失败，发送已阻断（0 消息发出）：{exc}") from exc
        if not consumed:
            raise ValidationError(_TICKET_MISSING_HINT)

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
                f"发送结果未知（原预检票据已消耗，idempotency_key={idempotency_key}），"
                f"请先核对目标群（{target_group} / {resolved_chat_id}）的消息记录确认是否已成功发出。"
                "若已发出请勿重发，并按实补记回执。确认未发出后再重新执行 `loop follow check-reply` 与 `loop follow send`。"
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
                    "idempotency_key": idempotency_key,
                },
                cause=exc,
            ) from exc

        receipt_entry = {
            "issue": canonical_ref,
            "group": target_group,
            "resolved_chat_id": resolved_chat_id,
            "msg_id": msg_id,
            "reply_sha256": actual_sha256,
            "scenario": scenario,
            "at": _now_utc_iso(),
        }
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
