"""Local state persistence & ledger state helpers for controlled group-follow outbound channel (5.6 / 5.12):
- Group alias mapping (`<loop_home>/group-aliases.yaml`, pure stdlib YAML subset)
- 5-tuple byte-accurate precheck tickets (`<loop_home>/state/follow-precheck-cache.json`)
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
from .paths import active_loop_home, is_windows_style_path
from .yaml_frontmatter import parse_yaml_document

__all__ = [
    "FOLLOW_PRECHECK_CACHE_FILENAME",
    "FOLLOW_SEND_LOG_FILENAME",
    "GROUP_ALIASES_FILENAME",
    "_SHA256_HEX_RE",
    "_canonical_issue_key",
    "_has_control_chars",
    "_now_utc_iso",
    "_validate_alias_token",
    "append_follow_send_log",
    "consume_follow_precheck_ticket",
    "is_follow_active_for_send",
    "load_follow_precheck_cache",
    "load_group_aliases",
    "probe_follow_send_log_writable",
    "resolve_follow_home_dir",
    "resolve_group_chat_id",
    "resolve_ledger_follow_group",
    "save_follow_precheck_ticket",
    "send_log_path",
    "verify_follow_precheck_ticket",
]

GROUP_ALIASES_FILENAME = "group-aliases.yaml"
FOLLOW_PRECHECK_CACHE_FILENAME = "follow-precheck-cache.json"
FOLLOW_SEND_LOG_FILENAME = "follow-send-log.jsonl"

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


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


def _ticket_key(issue_ref: str, group: str, resolved_chat_id: str, scenario: str, reply_sha256: str) -> str:
    return json.dumps(
        [_canonical_issue_key(issue_ref), group.strip(), resolved_chat_id.strip(), scenario.strip(), reply_sha256.strip().lower()],
        ensure_ascii=False,
        separators=(",", ":"),
    )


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
    lock_fn: Callable[[Path], AbstractContextManager[Path]],
    loop_home: str | Path | None = None,
    fallback_dir: Path | None = None,
) -> Path:
    """Atomically persist a 5-tuple ticket `(issue, group, resolved_chat_id, scenario, reply_sha256)`."""
    grp, scn, sha = group.strip(), scenario.strip(), reply_sha256.strip().lower()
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

    tkey = _ticket_key(issue_ref, grp, rcid, scn, sha)
    with lock_fn(path.parent / ".follow-precheck-cache.lock"):
        tickets = _read_precheck_tickets(path)
        tickets[tkey] = {
            "issue": issue_ref,
            "group": grp,
            "resolved_chat_id": rcid,
            "scenario": scn,
            "reply_sha256": sha,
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
    loop_home: str | Path | None = None,
    fallback_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Verify an exact 5-tuple `(issue, group, resolved_chat_id, scenario, reply_sha256)` ticket."""
    sha, grp, scn = reply_sha256.strip().lower(), group.strip(), scenario.strip()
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
    entry = tickets.get(_ticket_key(issue_ref, grp, rcid, scn, sha))
    if not isinstance(entry, dict):
        return None
    if (
        _canonical_issue_key(str(entry.get("issue") or "")) != _canonical_issue_key(issue_ref)
        or str(entry.get("group") or "").strip() != grp
        or str(entry.get("resolved_chat_id") or "").strip() != rcid
        or str(entry.get("scenario") or "").strip() != scn
        or str(entry.get("reply_sha256") or "").strip().lower() != sha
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
    lock_fn: Callable[[Path], AbstractContextManager[Path]],
    loop_home: str | Path | None = None,
    fallback_dir: Path | None = None,
) -> bool:
    """Atomically remove a precheck ticket right before outbound send dispatch (single-use)."""
    path = _precheck_cache_path(loop_home=loop_home, fallback_dir=fallback_dir)
    if path is None or not path.is_file():
        return False
    tkey = _ticket_key(issue_ref, group, resolved_chat_id, scenario, reply_sha256)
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
