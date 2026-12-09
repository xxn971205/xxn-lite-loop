"""Local state persistence, interval config, I5 boundary & ledger state helpers for group-follow (5.6 / 5.12):
- Configurable follow fetch interval validation & priority resolution (`follow(开始) > plan > 15`)
- Shared I5 caller identity & workdir boundary checks
- Group alias mapping (`<loop_home>/group-aliases.yaml`, pure stdlib YAML subset)
- Backward-compatible 5/8-tuple byte-accurate precheck tickets (`<loop_home>/state/follow-precheck-cache.json`)
- Writability pre-check & atomic send receipt log (`<loop_home>/state/follow-send-log.jsonl`)
- Authoritative ledger `follow_group` & active-state helpers
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .design_validate import ValidationError
from .file_locks import atomic_write_json, atomic_write_text
from .paths import (
    WorkdirContext,
    _is_valid_abs_session_root_syntax,
    active_loop_home,
    classify_loop_workdir,
    is_cwd_within_brief_workdir,
    is_path_within_session_root,
    is_windows_style_path,
)
from .yaml_frontmatter import parse_yaml_document

__all__ = [
    "DEFAULT_FOLLOW_INTERVAL_MINUTES",
    "FOLLOW_MESSAGE_ID_RE",
    "FOLLOW_PRECHECK_CACHE_FILENAME",
    "FOLLOW_SEND_LOG_FILENAME",
    "GROUP_ALIASES_FILENAME",
    "MAX_FOLLOW_INTERVAL_MINUTES",
    "MIN_FOLLOW_INTERVAL_MINUTES",
    "_SHA256_HEX_RE",
    "_canonical_issue_key",
    "_check_follow_writer_permission",
    "_has_control_chars",
    "_now_utc_iso",
    "_resolve_caller_context",
    "_validate_alias_token",
    "append_follow_send_log",
    "consume_follow_precheck_ticket",
    "is_follow_active_for_send",
    "is_simulated_forge",
    "load_follow_precheck_cache",
    "load_group_aliases",
    "probe_follow_send_log_writable",
    "resolve_follow_home_dir",
    "resolve_follow_interval_minutes",
    "resolve_group_chat_id",
    "resolve_ledger_follow_group",
    "save_follow_precheck_ticket",
    "send_log_path",
    "validate_follow_message_id",
    "validate_interval_minutes",
    "verify_follow_precheck_ticket",
]

GROUP_ALIASES_FILENAME = "group-aliases.yaml"
FOLLOW_PRECHECK_CACHE_FILENAME = "follow-precheck-cache.json"
FOLLOW_SEND_LOG_FILENAME = "follow-send-log.jsonl"

DEFAULT_FOLLOW_INTERVAL_MINUTES = 15
MIN_FOLLOW_INTERVAL_MINUTES = 1
MAX_FOLLOW_INTERVAL_MINUTES = 120

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
FOLLOW_MESSAGE_ID_RE = re.compile(r"^om_[A-Za-z0-9_-]{1,128}$")


def is_simulated_forge(forge: Any) -> bool:
    return forge is not None and any(cls.__name__ == "FakeForge" for cls in type(forge).__mro__)


def validate_follow_message_id(raw: Any, label: str = "--reply-to") -> str:
    if not isinstance(raw, str):
        raise ValidationError(f"{label} 必须为合法飞书消息 ID（om_xxx），收到 {type(raw).__name__}")
    cleaned = raw.strip()
    if not FOLLOW_MESSAGE_ID_RE.match(cleaned):
        raise ValidationError(f"{label} 非法（须匹配 ^om_[A-Za-z0-9_-]{{1,128}}$），收到：{raw!r}")
    return cleaned


def validate_interval_minutes(raw: Any, field_name: str) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValidationError(
            f"{field_name} 必须为 {MIN_FOLLOW_INTERVAL_MINUTES}–{MAX_FOLLOW_INTERVAL_MINUTES} 之间的整数，收到 {raw!r}"
        )
    if raw < MIN_FOLLOW_INTERVAL_MINUTES or raw > MAX_FOLLOW_INTERVAL_MINUTES:
        raise ValidationError(
            f"{field_name} 必须在 {MIN_FOLLOW_INTERVAL_MINUTES}–{MAX_FOLLOW_INTERVAL_MINUTES} 分钟范围内，收到 {raw}"
        )
    return raw


def resolve_follow_interval_minutes(folded: Any) -> tuple[int, str]:
    """Resolve effective follow fetch interval (`最新 follow(开始) > plan > 15`)."""
    follows = list(getattr(folded, "follows", ()) or ())
    latest_start: Mapping[str, Any] | None = None
    for rec in reversed(follows):
        if isinstance(rec, Mapping) and rec.get("action") == "开始":
            latest_start = rec
            break
    if latest_start is not None:
        raw_start = latest_start.get("interval_minutes")
        if (
            isinstance(raw_start, int)
            and not isinstance(raw_start, bool)
            and MIN_FOLLOW_INTERVAL_MINUTES <= raw_start <= MAX_FOLLOW_INTERVAL_MINUTES
        ):
            return raw_start, "follow_start"

    plan = getattr(folded, "plan", None)
    if isinstance(plan, Mapping):
        raw_plan = plan.get("follow_interval_minutes")
        if (
            isinstance(raw_plan, int)
            and not isinstance(raw_plan, bool)
            and MIN_FOLLOW_INTERVAL_MINUTES <= raw_plan <= MAX_FOLLOW_INTERVAL_MINUTES
        ):
            return raw_plan, "plan"

    return DEFAULT_FOLLOW_INTERVAL_MINUTES, "default"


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


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _canonical_issue_key(issue_ref: str) -> str:
    raw = str(issue_ref or "").strip()
    if "#" not in raw:
        return raw
    repo, num = raw.rsplit("#", 1)
    return f"{repo.strip().strip('/').lower()}#{num.strip()}"


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _validate_alias_token(raw: Any, label: str) -> str:
    if not isinstance(raw, str):
        raise ValidationError(f"{label} 必须为非空字符串，收到 {type(raw).__name__}")
    if _has_control_chars(raw):
        raise ValidationError(f"{label} 禁止包含换行或控制字符：{raw!r}")
    cleaned = raw.strip()
    if not cleaned:
        raise ValidationError(f"{label} 不能为空")
    return cleaned


def resolve_follow_home_dir(*, loop_home: str | Path | None = None, fallback_dir: Path | None = None) -> Path | None:
    """Resolve local Loop home directory for follow state & alias files."""
    if loop_home is not None:
        raw = str(loop_home)
        if not raw:
            return None
        if os.name != "nt" and is_windows_style_path(raw):
            return Path(fallback_dir) if fallback_dir is not None else None
        return Path(raw)
    try:
        home = active_loop_home()
    except ValueError:
        return None
    if os.name != "nt" and is_windows_style_path(home):
        if fallback_dir is not None:
            return Path(fallback_dir)
        tag = hashlib.sha256(home.lower().encode("utf-8")).hexdigest()[:12]
        return Path(tempfile.gettempdir()) / f"xxn-loop-win-sim-{tag}"
    return Path(home)


# ---------------------------------------------------------------------------
# 1. Authoritative ledger follow binding & active state
# ---------------------------------------------------------------------------

def resolve_ledger_follow_group(folded: Any) -> str:
    """Resolve authoritative ledger `follow_group` aligned with `engine/status.py`."""
    latest_toggle = folded.latest_follow_toggle() if hasattr(folded, "latest_follow_toggle") else None
    if isinstance(latest_toggle, Mapping) and latest_toggle.get("group"):
        return str(latest_toggle["group"]).strip()
    plan = getattr(folded, "plan", None)
    if isinstance(plan, Mapping) and plan.get("follow_group"):
        return str(plan["follow_group"]).strip()
    return ""


def is_follow_active_for_send(folded: Any) -> tuple[bool, str]:
    """Check whether follow is active and eligible for controlled outbound group send."""
    issue = getattr(folded, "issue", None) or {}
    labels = set(issue.get("labels") or ())
    if "loop:已结束" in labels:
        return False, "需求已打 loop:已结束 标签，禁止继续对外发送群回复"
    if getattr(folded, "close", None) is not None:
        return False, "需求已记 close，禁止继续对外发送群回复"
    if str(issue.get("state") or "").lower() == "closed":
        return False, "需求单已关闭，禁止继续对外发送群回复"
    run_rec = getattr(folded, "run", None)
    if isinstance(run_rec, Mapping) and run_rec.get("state") == "off":
        return False, "需求当前处于已停状态（run=off），禁止对外发送群回复"
    if "loop:已停" in labels:
        return False, "需求当前带有 loop:已停 阻断标签，禁止对外发送群回复"
    latest_toggle = folded.latest_follow_toggle() if hasattr(folded, "latest_follow_toggle") else None
    if not isinstance(latest_toggle, Mapping) or latest_toggle.get("action") != "开始":
        return False, "当前需求群跟进未处于开启状态（缺少最新 follow(开始) 或已停跟），禁止发送群回复"
    return True, ""


# ---------------------------------------------------------------------------
# 2. Local group alias mapping (`<loop_home>/group-aliases.yaml`)
# ---------------------------------------------------------------------------

def load_group_aliases(*, loop_home: str | Path | None = None, fallback_dir: Path | None = None) -> dict[str, str]:
    """Read optional `<loop_home>/group-aliases.yaml` via pure stdlib YAML subset parser."""
    root = resolve_follow_home_dir(loop_home=loop_home, fallback_dir=fallback_dir)
    if root is None:
        return {}
    path = root / GROUP_ALIASES_FILENAME
    if not path.exists():
        return {}
    if not path.is_file():
        raise ValidationError(f"{GROUP_ALIASES_FILENAME} 必须为普通文件：{path}")
    try:
        raw_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValidationError(f"读取 {GROUP_ALIASES_FILENAME} 失败：{exc}") from exc

    doc = parse_yaml_document(raw_text, reject_duplicate_keys=True)
    if not doc:
        return {}
    extra_keys = sorted(k for k in doc if k != "aliases")
    if extra_keys:
        raise ValidationError(f"{GROUP_ALIASES_FILENAME} 仅允许顶层键 'aliases'，发现未知键：{extra_keys}")
    raw_aliases = doc.get("aliases")
    if not isinstance(raw_aliases, dict):
        raise ValidationError(f"{GROUP_ALIASES_FILENAME} 中 aliases 必须为映射表，收到 {type(raw_aliases).__name__}")

    out: dict[str, str] = {}
    for k, v in raw_aliases.items():
        clean_k = _validate_alias_token(k, f"{GROUP_ALIASES_FILENAME} 别名键")
        clean_v = _validate_alias_token(v, f"{GROUP_ALIASES_FILENAME} aliases[{clean_k!r}]")
        if clean_k in out:
            raise ValidationError(f"{GROUP_ALIASES_FILENAME} 存在重复群别名：{clean_k!r}")
        out[clean_k] = clean_v
    return out


def resolve_group_chat_id(
    group: str,
    *,
    loop_home: str | Path | None = None,
    fallback_dir: Path | None = None,
) -> tuple[str, bool]:
    """Resolve `group` via `<loop_home>/group-aliases.yaml`, falling back to literal `group`."""
    clean_group = _validate_alias_token(group, "群标识")
    aliases = load_group_aliases(loop_home=loop_home, fallback_dir=fallback_dir)
    if clean_group in aliases:
        return aliases[clean_group], True
    return clean_group, False


# ---------------------------------------------------------------------------
# 3. 5-tuple precheck ticket cache (`<loop_home>/state/follow-precheck-cache.json`)
# ---------------------------------------------------------------------------

def _precheck_cache_path(*, loop_home: str | Path | None = None, fallback_dir: Path | None = None) -> Path | None:
    root = resolve_follow_home_dir(loop_home=loop_home, fallback_dir=fallback_dir)
    return (root / "state" / FOLLOW_PRECHECK_CACHE_FILENAME) if root is not None else None


def _normalize_ticket_mode(
    reply_format: str = "text",
    reply_to: str = "",
    reply_in_thread: bool = False,
) -> tuple[str, str, bool]:
    fmt = str(reply_format or "text").strip().lower() or "text"
    rto = str(reply_to or "").strip()
    rit = bool(reply_in_thread)
    return fmt, rto, rit


def _ticket_key(
    issue_ref: str,
    group: str,
    resolved_chat_id: str,
    scenario: str,
    reply_sha256: str,
    *,
    reply_format: str = "text",
    reply_to: str = "",
    reply_in_thread: bool = False,
) -> str:
    fmt, rto, rit = _normalize_ticket_mode(reply_format, reply_to, reply_in_thread)
    base = [
        _canonical_issue_key(issue_ref),
        group.strip(),
        resolved_chat_id.strip(),
        scenario.strip(),
        reply_sha256.strip().lower(),
    ]
    if fmt == "text" and not rto and not rit:
        return json.dumps(base, ensure_ascii=False, separators=(",", ":"))
    return json.dumps([*base, fmt, rto, rit], ensure_ascii=False, separators=(",", ":"))


def _read_precheck_tickets(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    raw_tickets = data.get("tickets") if isinstance(data, dict) else None
    if not isinstance(raw_tickets, dict):
        return {}
    return {k: dict(entry) for k, entry in raw_tickets.items() if isinstance(k, str) and isinstance(entry, dict)}


def load_follow_precheck_cache(*, loop_home: str | Path | None = None, fallback_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """Pure read-only load of local precheck tickets (`{}` if missing or corrupt)."""
    path = _precheck_cache_path(loop_home=loop_home, fallback_dir=fallback_dir)
    return _read_precheck_tickets(path) if path is not None else {}


def save_follow_precheck_ticket(
    issue_ref: str,
    group: str,
    scenario: str,
    reply_sha256: str,
    *,
    resolved_chat_id: str | None = None,
    reply_format: str = "text",
    reply_to: str = "",
    reply_in_thread: bool = False,
    lock_fn: Callable[[Path], AbstractContextManager[Path]],
    loop_home: str | Path | None = None,
    fallback_dir: Path | None = None,
) -> Path:
    """Atomically persist a 5/8-tuple precheck ticket."""
    grp, scn, sha = group.strip(), scenario.strip(), reply_sha256.strip().lower()
    fmt, rto, rit = _normalize_ticket_mode(reply_format, reply_to, reply_in_thread)
    if not grp:
        raise ValidationError("签发回复预检票据需要明确群名")
    if not _SHA256_HEX_RE.match(sha):
        raise ValidationError(f"非法的回复稿 SHA-256：{reply_sha256!r}")
    if resolved_chat_id is None:
        rcid, _ = resolve_group_chat_id(grp, loop_home=loop_home, fallback_dir=fallback_dir)
    else:
        rcid = _validate_alias_token(resolved_chat_id, "解析后的群标识")

    path = _precheck_cache_path(loop_home=loop_home, fallback_dir=fallback_dir)
    if path is None:
        raise ValidationError("无法解析本地 Loop 存储目录以写入 follow-precheck-cache.json")

    tkey = _ticket_key(issue_ref, grp, rcid, scn, sha, reply_format=fmt, reply_to=rto, reply_in_thread=rit)
    with lock_fn(path.parent / ".follow-precheck-cache.lock"):
        tickets = _read_precheck_tickets(path)
        tickets[tkey] = {
            "issue": issue_ref,
            "group": grp,
            "resolved_chat_id": rcid,
            "scenario": scn,
            "reply_sha256": sha,
            "format": fmt,
            "reply_to": rto,
            "reply_in_thread": rit,
            "checked_at": _now_utc_iso(),
        }
        atomic_write_json(path, {"v": 1, "tickets": tickets}, prefix=".follow-precheck-cache-", trailing_newline=True, newline="\n")
    return path


def verify_follow_precheck_ticket(
    issue_ref: str,
    group: str,
    scenario: str,
    reply_sha256: str,
    *,
    resolved_chat_id: str | None = None,
    reply_format: str = "text",
    reply_to: str = "",
    reply_in_thread: bool = False,
    loop_home: str | Path | None = None,
    fallback_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Verify an exact 5/8-tuple precheck ticket."""
    sha, grp, scn = reply_sha256.strip().lower(), group.strip(), scenario.strip()
    fmt, rto, rit = _normalize_ticket_mode(reply_format, reply_to, reply_in_thread)
    if not grp or not _SHA256_HEX_RE.match(sha):
        return None
    if resolved_chat_id is None:
        try:
            rcid, _ = resolve_group_chat_id(grp, loop_home=loop_home, fallback_dir=fallback_dir)
        except ValidationError:
            return None
    else:
        rcid = resolved_chat_id.strip()
    if not rcid:
        return None

    tickets = load_follow_precheck_cache(loop_home=loop_home, fallback_dir=fallback_dir)
    entry = tickets.get(_ticket_key(issue_ref, grp, rcid, scn, sha, reply_format=fmt, reply_to=rto, reply_in_thread=rit))
    if not isinstance(entry, dict):
        return None
    entry_fmt, entry_rto, entry_rit = _normalize_ticket_mode(
        str(entry.get("format") or "text"),
        str(entry.get("reply_to") or ""),
        bool(entry.get("reply_in_thread", False)),
    )
    if (
        _canonical_issue_key(str(entry.get("issue") or "")) != _canonical_issue_key(issue_ref)
        or str(entry.get("group") or "").strip() != grp
        or str(entry.get("resolved_chat_id") or "").strip() != rcid
        or str(entry.get("scenario") or "").strip() != scn
        or str(entry.get("reply_sha256") or "").strip().lower() != sha
        or entry_fmt != fmt
        or entry_rto != rto
        or entry_rit != rit
    ):
        return None
    return entry


def consume_follow_precheck_ticket(
    issue_ref: str,
    group: str,
    resolved_chat_id: str,
    scenario: str,
    reply_sha256: str,
    *,
    reply_format: str = "text",
    reply_to: str = "",
    reply_in_thread: bool = False,
    lock_fn: Callable[[Path], AbstractContextManager[Path]],
    loop_home: str | Path | None = None,
    fallback_dir: Path | None = None,
) -> bool:
    """Atomically remove a precheck ticket right before outbound send dispatch (single-use)."""
    path = _precheck_cache_path(loop_home=loop_home, fallback_dir=fallback_dir)
    if path is None or not path.is_file():
        return False
    tkey = _ticket_key(
        issue_ref,
        group,
        resolved_chat_id,
        scenario,
        reply_sha256,
        reply_format=reply_format,
        reply_to=reply_to,
        reply_in_thread=reply_in_thread,
    )
    with lock_fn(path.parent / ".follow-precheck-cache.lock"):
        tickets = _read_precheck_tickets(path)
        if tkey not in tickets:
            return False
        del tickets[tkey]
        atomic_write_json(path, {"v": 1, "tickets": tickets}, prefix=".follow-precheck-cache-", trailing_newline=True, newline="\n")
    return True


# ---------------------------------------------------------------------------
# 4. Atomic send receipt log (`<loop_home>/state/follow-send-log.jsonl`)
# ---------------------------------------------------------------------------

def send_log_path(*, loop_home: str | Path | None = None, fallback_dir: Path | None = None) -> Path | None:
    root = resolve_follow_home_dir(loop_home=loop_home, fallback_dir=fallback_dir)
    return (root / "state" / FOLLOW_SEND_LOG_FILENAME) if root is not None else None


def probe_follow_send_log_writable(path: Path) -> None:
    """Verify send-log directory & file are readable, valid UTF-8, and writable BEFORE dispatching outbound transport."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            if not path.is_file():
                raise OSError(f"{FOLLOW_SEND_LOG_FILENAME} 不是普通文件：{path}")
            raw = path.read_bytes()
            raw.decode("utf-8")
            with open(path, "ab"):
                pass
        fd, tmp_name = tempfile.mkstemp(prefix=".follow-send-probe-", suffix=".tmp", dir=str(path.parent))
        try:
            os.close(fd)
        finally:
            os.unlink(tmp_name)
    except (OSError, UnicodeError) as exc:
        raise ValidationError(f"发送回执文件或目录不可读/不可写（{path}），发送前已阻断（0 消息发出）：{exc}") from exc


def append_follow_send_log(
    entry: Mapping[str, Any],
    *,
    lock_fn: Callable[[Path], AbstractContextManager[Path]],
    loop_home: str | Path | None = None,
    fallback_dir: Path | None = None,
) -> Path:
    """Atomically append a JSONL receipt via lock + read valid lines + atomic_write_text."""
    path = send_log_path(loop_home=loop_home, fallback_dir=fallback_dir)
    if path is None:
        raise ValidationError("无法解析本地 Loop 存储目录以写入 follow-send-log.jsonl")
    new_line = json.dumps(dict(entry), ensure_ascii=False, separators=(",", ":"))
    with lock_fn(path.parent / ".follow-send-log.lock"):
        existing_lines: list[str] = []
        if path.exists():
            if not path.is_file():
                raise OSError(f"{FOLLOW_SEND_LOG_FILENAME} 不是普通文件：{path}")
            for raw_ln in path.read_text(encoding="utf-8").splitlines():
                stripped = raw_ln.strip()
                if not stripped:
                    continue
                try:
                    json.loads(stripped)
                except ValueError:
                    continue
                existing_lines.append(stripped)
        existing_lines.append(new_line)
        atomic_write_text(path, "\n".join(existing_lines) + "\n", prefix=".follow-send-log-", newline="\n")
    return path
