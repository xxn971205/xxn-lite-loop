"""5.6 / 5.12 Controlled group-follow outbound channel:
- Local group alias mapping (`<loop_home>/group-aliases.yaml`, pure stdlib YAML parser)
- Byte-accurate SHA-256 precheck tickets (`<loop_home>/state/follow-precheck-cache.json`)
- Four-check guarded `loop follow send --expected-sha256` & controlled transport
- Atomic append-only send receipt log (`<loop_home>/state/follow-send-log.jsonl`)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .design_validate import ValidationError
from .file_locks import atomic_write_json, resolve_compat_fallback_dir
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
    "FOLLOW_PRECHECK_CACHE_FILENAME",
    "FOLLOW_SEND_LOG_FILENAME",
    "FOLLOW_TRANSPORT_CMD_ENV",
    "GROUP_ALIASES_FILENAME",
    "append_follow_send_log",
    "cmd_follow_send",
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

GROUP_ALIASES_FILENAME = "group-aliases.yaml"
FOLLOW_PRECHECK_CACHE_FILENAME = "follow-precheck-cache.json"
FOLLOW_SEND_LOG_FILENAME = "follow-send-log.jsonl"
FOLLOW_TRANSPORT_CMD_ENV = "XXN_LOOP_FOLLOW_TRANSPORT_CMD"

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_TRANSPORT_TIMEOUT_SECONDS = 60.0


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


def resolve_follow_home_dir(
    *,
    loop_home: str | Path | None = None,
    fallback_dir: Path | None = None,
) -> Path | None:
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
# 1. Local group alias mapping (`<loop_home>/group-aliases.yaml`)
# ---------------------------------------------------------------------------

def _validate_alias_token(raw: Any, label: str) -> str:
    if not isinstance(raw, str):
        raise ValidationError(f"{label} 必须为非空字符串，收到 {type(raw).__name__}")
    if _has_control_chars(raw):
        raise ValidationError(f"{label} 禁止包含换行或控制字符：{raw!r}")
    cleaned = raw.strip()
    if not cleaned:
        raise ValidationError(f"{label} 不能为空")
    return cleaned


def load_group_aliases(
    *,
    loop_home: str | Path | None = None,
    fallback_dir: Path | None = None,
) -> dict[str, str]:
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
        raise ValidationError(
            f"{GROUP_ALIASES_FILENAME} 中 aliases 必须为映射表，收到 {type(raw_aliases).__name__}"
        )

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
# 2. Ledger binding, active state & caller identity checks (I5)
# ---------------------------------------------------------------------------

def resolve_ledger_follow_group(folded: Any) -> str:
    """Resolve authoritative ledger `follow_group` aligned with `engine/status.py:667-671`."""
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


def _resolve_caller_context(
    *,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[str, WorkdirContext | None, str]:
    """Inspect session root & cwd.

    Returns `(state, context, error_reason)` where `state` is one of:
    - `"outside_loop_home"`
    - `"valid_role"`
    - `"invalid"`
    """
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
            if not ok_sub:
                return "invalid", None, err_msg
            return "valid_role", cwd_cls.context, ""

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
    """Validate whether caller has I5 permission to write follow precheck tickets or send replies."""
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
            return (
                False,
                f"跟进会话工作目录所属需求为 {ctx.issue_ref!r}，禁止跨需求执行 {action_label}（目标 {canonical_ref!r}，I5）",
            )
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
                follow_atts = unit_attempts.get("跟进")
                if isinstance(follow_atts, Mapping):
                    att_obj = follow_atts.get(ctx.attempt)
                    if att_obj is not None and getattr(att_obj, "stopped", None) is not None:
                        return False, f"简报 {own_brief_key} 已记 stopped，禁止执行 {action_label}（I4/I5）"
            if not is_cwd_within_brief_workdir(eff_cwd, brief_rec.get("workdir")):
                return (
                    False,
                    f"当前工作目录 {eff_cwd!r} 不在简报 {own_brief_key} 的 workdir {brief_rec.get('workdir')!r} 内（I5）",
                )
    return True, ""


# ---------------------------------------------------------------------------
# 3. Precheck ticket cache (`<loop_home>/state/follow-precheck-cache.json`)
# ---------------------------------------------------------------------------

def _precheck_cache_path(
    *,
    loop_home: str | Path | None = None,
    fallback_dir: Path | None = None,
) -> Path | None:
    root = resolve_follow_home_dir(loop_home=loop_home, fallback_dir=fallback_dir)
    return (root / "state" / FOLLOW_PRECHECK_CACHE_FILENAME) if root is not None else None


def _ticket_key(issue_ref: str, group: str, scenario: str, reply_sha256: str) -> str:
    return json.dumps(
        [_canonical_issue_key(issue_ref), group.strip(), scenario.strip(), reply_sha256.strip().lower()],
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
    out: dict[str, dict[str, Any]] = {}
    for k, entry in raw_tickets.items():
        if isinstance(k, str) and isinstance(entry, dict):
            out[k] = dict(entry)
    return out


def load_follow_precheck_cache(
    *,
    loop_home: str | Path | None = None,
    fallback_dir: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Pure read-only load of local precheck tickets (`{}` if missing or corrupt)."""
    path = _precheck_cache_path(loop_home=loop_home, fallback_dir=fallback_dir)
    return _read_precheck_tickets(path) if path is not None else {}


def save_follow_precheck_ticket(
    issue_ref: str,
    group: str,
    scenario: str,
    reply_sha256: str,
    *,
    lock_fn: Callable[[Path], AbstractContextManager[Path]],
    loop_home: str | Path | None = None,
    fallback_dir: Path | None = None,
) -> Path:
    """Atomically persist a precheck ticket bound to `(issue, group, scenario, reply_sha256)`."""
    grp = group.strip()
    scn = scenario.strip()
    sha = reply_sha256.strip().lower()
    if not grp:
        raise ValidationError("签发回复预检票据需要明确群名")
    if not _SHA256_HEX_RE.match(sha):
        raise ValidationError(f"非法的回复稿 SHA-256：{reply_sha256!r}")
    path = _precheck_cache_path(loop_home=loop_home, fallback_dir=fallback_dir)
    if path is None:
        raise ValidationError("无法解析本地 Loop 存储目录以写入 follow-precheck-cache.json")

    tkey = _ticket_key(issue_ref, grp, scn, sha)
    with lock_fn(path.parent / ".follow-precheck-cache.lock"):
        tickets = _read_precheck_tickets(path)
        tickets[tkey] = {
            "issue": issue_ref,
            "group": grp,
            "scenario": scn,
            "reply_sha256": sha,
            "checked_at": _now_utc_iso(),
        }
        atomic_write_json(
            path,
            {"v": 1, "tickets": tickets},
            prefix=".follow-precheck-cache-",
            trailing_newline=True,
            newline="\n",
        )
    return path


def verify_follow_precheck_ticket(
    issue_ref: str,
    group: str,
    scenario: str,
    reply_sha256: str,
    *,
    loop_home: str | Path | None = None,
    fallback_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Verify an exact `(issue, group, scenario, reply_sha256)` ticket exists (fail-closed)."""
    sha = reply_sha256.strip().lower()
    grp = group.strip()
    scn = scenario.strip()
    if not grp or not _SHA256_HEX_RE.match(sha):
        return None
    tickets = load_follow_precheck_cache(loop_home=loop_home, fallback_dir=fallback_dir)
    tkey = _ticket_key(issue_ref, grp, scn, sha)
    entry = tickets.get(tkey)
    if not isinstance(entry, dict):
        return None
    if (
        _canonical_issue_key(str(entry.get("issue") or "")) != _canonical_issue_key(issue_ref)
        or str(entry.get("group") or "").strip() != grp
        or str(entry.get("scenario") or "").strip() != scn
        or str(entry.get("reply_sha256") or "").strip().lower() != sha
    ):
        return None
    return entry


# ---------------------------------------------------------------------------
# 4. Controlled transport & atomic send log (`follow-send-log.jsonl`)
# ---------------------------------------------------------------------------

def _send_log_path(
    *,
    loop_home: str | Path | None = None,
    fallback_dir: Path | None = None,
) -> Path | None:
    root = resolve_follow_home_dir(loop_home=loop_home, fallback_dir=fallback_dir)
    return (root / "state" / FOLLOW_SEND_LOG_FILENAME) if root is not None else None


def append_follow_send_log(
    entry: Mapping[str, Any],
    *,
    lock_fn: Callable[[Path], AbstractContextManager[Path]],
    loop_home: str | Path | None = None,
    fallback_dir: Path | None = None,
) -> Path:
    """Append a single JSON line receipt under file lock with flush + fsync."""
    path = _send_log_path(loop_home=loop_home, fallback_dir=fallback_dir)
    if path is None:
        raise ValidationError("无法解析本地 Loop 存储目录以写入 follow-send-log.jsonl")
    line = json.dumps(dict(entry), ensure_ascii=False, separators=(",", ":")) + "\n"
    with lock_fn(path.parent / ".follow-send-log.lock"):
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
    return path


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
        raise ValidationError("受控发送传输未输出 JSON 回执")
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
        raise ValidationError(f"受控发送传输输出不是合法 JSON：{text[:200]!r}")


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


def _dispatch_send_transport(
    payload: Mapping[str, Any],
    *,
    transport_fn: Callable[[Mapping[str, Any]], Any] | None = None,
) -> str:
    if transport_fn is not None:
        raw_result = transport_fn(dict(payload))
        msg_id = _extract_msg_id(raw_result)
        if not msg_id:
            raise ValidationError("受控发送传输未返回有效 msg_id/message_id，拒绝记录发送回执")
        return msg_id

    raw_cmd = os.environ.get(FOLLOW_TRANSPORT_CMD_ENV, "").strip()
    if raw_cmd:
        argv = _split_transport_cmd(raw_cmd)
        stdin_text = json.dumps(dict(payload), ensure_ascii=False)
    else:
        argv = [
            "lark-cli",
            "im",
            "+messages-send",
            "--as",
            "bot",
            "--chat-id",
            str(payload["resolved_chat_id"]),
            "--text",
            "-",
            "--format",
            "json",
        ]
        stdin_text = str(payload["text"])

    try:
        proc = subprocess.run(
            argv,
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=_TRANSPORT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValidationError(f"受控发送传输执行失败：{exc}") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ValidationError(f"受控发送传输返回非零退出码（rc={proc.returncode}）：{detail}")

    parsed = _parse_json_stdout(proc.stdout)
    msg_id = _extract_msg_id(parsed)
    if not msg_id:
        raise ValidationError("受控发送传输返回 JSON 缺少有效 msg_id/message_id，拒绝记录发送回执")
    return msg_id


# ---------------------------------------------------------------------------
# 5. CLI handlers (`check-reply` ticket enhancement & `send`)
# ---------------------------------------------------------------------------

def _read_reply_file_bytes(file_arg: str) -> tuple[bytes, str, str]:
    reply_path = Path(file_arg)
    try:
        raw_bytes = reply_path.read_bytes()
    except OSError as exc:
        raise ValidationError(f"读取回复稿文件失败：{exc}") from exc
    try:
        reply_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(f"回复稿文件不是合法 UTF-8 编码：{exc}") from exc
    reply_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    return raw_bytes, reply_text, reply_sha256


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
    """Enhanced `loop follow check-reply` with byte-accurate SHA-256 and atomic precheck tickets."""
    _, reply_text, reply_sha256 = _read_reply_file_bytes(str(args.file))
    scenario = str(getattr(args, "scenario", "normal") or "normal")
    report = dict(
        check_reply_fn(
            reply_text,
            issue_title=str(issue.get("title") or ""),
            issue_ref=canonical_ref,
            scenario=scenario,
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
                report["errors"].append(
                    f"--group ({explicit_group!r}) 与账本绑定的跟进群 ({ledger_group!r}) 不一致，拒绝跨群预检"
                )
                report["checks"]["group_binding"] = False
            elif ledger_group:
                report["checks"]["group_binding"] = True
    else:
        bound_group = ledger_group or None

    precheck_cached = False
    if report["ok"] and bound_group:
        can_write, _ = _check_follow_writer_permission(
            canonical_ref=canonical_ref,
            folded=folded,
            action_label="loop follow check-reply",
        )
        if can_write:
            fb_dir = resolve_compat_fallback_dir(forge=forge, write_log=write_log)
            save_follow_precheck_ticket(
                canonical_ref,
                bound_group,
                scenario,
                reply_sha256,
                lock_fn=file_lock_fn,
                fallback_dir=fb_dir,
            )
            precheck_cached = True

    report["group"] = bound_group
    report["reply_sha256"] = reply_sha256
    report["precheck_cached"] = precheck_cached

    if getattr(args, "json", False):
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        if report["ok"]:
            print(
                f"OK: {canonical_ref} 回复格式预检通过（scenario={scenario}, "
                f"group={bound_group or '无'}, sha256={reply_sha256}, precheck_cached={precheck_cached}）"
            )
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
        raise ValidationError(
            f"--expected-sha256 必须为 64 位合法十六进制字符串，收到：{raw_expected_sha!r}"
        )
    expected_sha256 = raw_expected_sha.lower()

    owner = str(config["owner"])
    folded = fold_issue_fn(issue, owner, write_log=write_log, forge=forge)
    fb_dir = resolve_compat_fallback_dir(forge=forge, write_log=write_log)

    # I5 caller identity & workdir check
    can_send, deny_reason = _check_follow_writer_permission(
        canonical_ref=canonical_ref,
        folded=folded,
        action_label="loop follow send",
    )
    if not can_send:
        raise ValidationError(deny_reason)

    # Check 1: Ledger active follow state & exact group binding
    active_ok, active_reason = is_follow_active_for_send(folded)
    if not active_ok:
        raise ValidationError(active_reason)
    ledger_group = resolve_ledger_follow_group(folded)
    if not ledger_group or target_group != ledger_group:
        raise ValidationError(
            f"目标群 {target_group!r} 与需求账本绑定的跟进群 {ledger_group!r} 不一致，拒绝跨群发送"
        )

    # Check 2: Actual raw-bytes SHA-256 verification
    _, reply_text, actual_sha256 = _read_reply_file_bytes(str(args.file))
    if actual_sha256 != expected_sha256:
        raise ValidationError(
            f"回复稿哈希校验失败：文件实算 {actual_sha256} != --expected-sha256 {expected_sha256}（稿件已被改动）"
        )

    # Check 3: Precheck ticket verification `(canonical_ref, target_group, scenario, actual_sha256)`
    ticket = verify_follow_precheck_ticket(
        canonical_ref,
        target_group,
        scenario,
        actual_sha256,
        fallback_dir=fb_dir,
    )
    if ticket is None:
        raise ValidationError(
            "未命中有效的回复稿预检票据（未预检、换群、换场景或改稿），"
            "请先执行 `loop follow check-reply --issue <仓#号> --group <群> --file <回复稿.md> --scenario <场景> --json`"
        )

    # Check 4: Secondary content precheck right before transport
    report = check_reply_fn(
        reply_text,
        issue_title=str(issue.get("title") or ""),
        issue_ref=canonical_ref,
        scenario=scenario,
    )
    if not report.get("ok"):
        errs = "; ".join(str(e) for e in (report.get("errors") or ()))
        raise ValidationError(f"发送前二次内容预检未通过：{errs}")

    # Resolve alias -> chat_id and send via controlled transport
    resolved_chat_id, alias_matched = resolve_group_chat_id(target_group, fallback_dir=fb_dir)
    transport_payload = {
        "issue": canonical_ref,
        "group": target_group,
        "resolved_chat_id": resolved_chat_id,
        "text": reply_text,
        "reply_sha256": actual_sha256,
        "scenario": scenario,
    }
    msg_id = _dispatch_send_transport(transport_payload, transport_fn=transport_fn)

    # Append local send receipt atomically under file lock
    receipt_entry = {
        "issue": canonical_ref,
        "group": target_group,
        "resolved_chat_id": resolved_chat_id,
        "msg_id": msg_id,
        "reply_sha256": actual_sha256,
        "scenario": scenario,
        "at": _now_utc_iso(),
    }
    append_follow_send_log(receipt_entry, lock_fn=file_lock_fn, fallback_dir=fb_dir)

    if getattr(args, "json", False):
        print(json.dumps({"ok": True, **receipt_entry, "alias_matched": alias_matched}, ensure_ascii=False, indent=2))
    else:
        print(
            f"SENT: {canonical_ref} -> {target_group} ({resolved_chat_id}) "
            f"msg_id={msg_id} sha256={actual_sha256}"
        )
    return 0
