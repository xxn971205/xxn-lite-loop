"""Controlled read-only group image fetch (`loop follow fetch-media`, Issue #97 Phase 2):
- Zero user-controlled output path (strictly `<loop_home>/cache/follow-media/<issue_sha16>/<message_id>_<file_key_sha16>.<ext>`)
- I5 role/session/issue/group binding & active-follow boundary enforcement
- Authoritative bound-chat message verification & message body `file_key` ownership check
- Ancestor symlink / Windows reparse-point chain validation (`lstat` + `FILE_ATTRIBUTE_REPARSE_POINT`)
- Exclusive `.staging/dl-*` isolation (`cwd=staging_dir`) for `lark-cli im +messages-resources-download`
- Hard size limit (1B..20MiB, default 10MiB), 5-bitmap magic whitelist (PNG/JPEG/GIF/WebP/BMP),
  hard-link / symlink / path-escape rejection, locked atomic `os.replace` (`0o600`), idempotent cache hit
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from .design_validate import ValidationError
from .file_locks import resolve_compat_fallback_dir
from .follow_lark import (
    FOLLOW_LARK_READ_CMD_ENV,
    decode_stream,
    resolve_executable_on_path,
    split_env_command,
    verify_message_in_chat,
)
from .follow_state import (
    resolve_follow_owner,
    _canonical_issue_key,
    _check_follow_writer_permission,
    _has_control_chars,
    _resolve_caller_context,
    is_simulated_forge,
    resolve_follow_home_dir,
    resolve_group_chat_id,
    resolve_ledger_follow_group,
    validate_follow_message_id,
)
from .forge import ForgeNetworkError
from .write_log import issue_lock

__all__ = [
    "ALLOWED_IMAGE_EXTENSIONS",
    "DEFAULT_MAX_MEDIA_BYTES",
    "FILE_ATTRIBUTE_REPARSE_POINT",
    "FOLLOW_FILE_KEY_RE",
    "FOLLOW_MEDIA_CACHE_SUBDIR",
    "MAX_MEDIA_BYTES_HARD_LIMIT",
    "MIN_MEDIA_BYTES",
    "VALID_MEDIA_TYPES",
    "cmd_follow_fetch_media",
    "detect_allowed_image_format",
    "extract_message_image_keys",
    "validate_follow_file_key",
    "validate_max_media_bytes",
]

FOLLOW_FILE_KEY_RE = re.compile(r"^img_[A-Za-z0-9_-]{1,128}$")
VALID_MEDIA_TYPES: frozenset[str] = frozenset({"image"})
ALLOWED_IMAGE_EXTENSIONS: tuple[str, ...] = ("png", "jpg", "gif", "webp", "bmp")

MIN_MEDIA_BYTES = 1
DEFAULT_MAX_MEDIA_BYTES = 10 * 1024 * 1024
MAX_MEDIA_BYTES_HARD_LIMIT = 20 * 1024 * 1024

FOLLOW_MEDIA_CACHE_SUBDIR: tuple[str, str] = ("cache", "follow-media")
FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

_DOWNLOAD_TIMEOUT_SECONDS = 60.0
_LARK_CLI_NETWORK_EXIT_CODE = 4
_STAGING_FILENAME = "payload.bin"
_MEDIA_KEY_FIELDS: frozenset[str] = frozenset({"image_key", "img_key", "file_key"})
_IMAGE_BEARING_MSG_TYPES: frozenset[str] = frozenset({"image", "post", "media", "interactive", "merge_forward"})
_NON_MEDIA_TEXT_KEYS: frozenset[str] = frozenset({"text", "title", "href", "plain_text"})
_MAX_CONTENT_WALK_DEPTH = 16


# ---------------------------------------------------------------------------
# Pure boundary validators & bitmap magic detection
# ---------------------------------------------------------------------------

def validate_follow_file_key(raw: Any, label: str = "--file-key") -> str:
    if not isinstance(raw, str):
        raise ValidationError(f"{label} 必须为合法飞书图片 key（img_xxx），收到 {type(raw).__name__}")
    cleaned = raw.strip()
    if not FOLLOW_FILE_KEY_RE.match(cleaned):
        raise ValidationError(f"{label} 非法（须匹配 ^img_[A-Za-z0-9_-]{{1,128}}$），收到：{raw!r}")
    return cleaned


def validate_max_media_bytes(raw: Any) -> int:
    if raw is None:
        return DEFAULT_MAX_MEDIA_BYTES
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValidationError(
            f"--max-bytes 必须为 {MIN_MEDIA_BYTES}–{MAX_MEDIA_BYTES_HARD_LIMIT} 之间的整数，收到：{raw!r}"
        )
    if raw < MIN_MEDIA_BYTES or raw > MAX_MEDIA_BYTES_HARD_LIMIT:
        raise ValidationError(
            f"--max-bytes 必须在 {MIN_MEDIA_BYTES}–{MAX_MEDIA_BYTES_HARD_LIMIT} 字节范围内，收到：{raw}"
        )
    return raw


def detect_allowed_image_format(data: bytes) -> tuple[str, str] | None:
    """Strictly match 5 bitmap magic headers only (PNG/JPEG/GIF/WebP/BMP); reject SVG/HTML/PDF/scripts."""
    if not data:
        return None
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png", "image/png"
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "jpg", "image/jpeg"
    if len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif", "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    if len(data) >= 26 and data[:2] == b"BM":
        return "bmp", "image/bmp"
    return None


def _parse_body_json_once(raw_val: Any) -> Any:
    """Decode Feishu's top-level `body.content` JSON string at most once; never re-parse inner text strings."""
    if isinstance(raw_val, Mapping):
        if "content" in raw_val:
            return _parse_body_json_once(raw_val["content"])
        return raw_val
    if isinstance(raw_val, str):
        s = raw_val.strip()
        if (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]")):
            try:
                return json.loads(s)
            except ValueError:
                return None
        return None
    if isinstance(raw_val, (list, tuple)):
        return raw_val
    return None


def _walk_structured_media_keys(obj: Any, found: set[str], depth: int = 0) -> None:
    if depth > _MAX_CONTENT_WALK_DEPTH or obj is None:
        return
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if k in _NON_MEDIA_TEXT_KEYS:
                continue
            if k in _MEDIA_KEY_FIELDS and isinstance(v, str):
                cand = v.strip()
                if FOLLOW_FILE_KEY_RE.match(cand):
                    found.add(cand)
            else:
                _walk_structured_media_keys(v, found, depth + 1)
        return
    if isinstance(obj, (list, tuple)):
        for item in obj:
            _walk_structured_media_keys(item, found, depth + 1)


def _extract_keys_from_message_item(
    item: Mapping[str, Any],
    *,
    expected_chat_id: str,
    found: set[str],
    depth: int = 0,
) -> None:
    if depth > _MAX_CONTENT_WALK_DEPTH:
        return
    msg_type = str(item.get("msg_type") or "").strip().lower()
    if bool(item.get("deleted")) or msg_type == "deleted":
        return
    item_chat = str(item.get("chat_id") or "").strip()
    if item_chat and item_chat != expected_chat_id:
        return
    if msg_type and msg_type not in _IMAGE_BEARING_MSG_TYPES:
        return

    for child_field in ("items", "children", "sub_messages"):
        nested = item.get(child_field)
        if isinstance(nested, Sequence) and not isinstance(nested, (str, bytes)):
            for child in nested:
                if isinstance(child, Mapping):
                    _extract_keys_from_message_item(
                        child,
                        expected_chat_id=expected_chat_id,
                        found=found,
                        depth=depth + 1,
                    )

    if msg_type == "merge_forward":
        return

    for field in ("body", "content"):
        if field in item:
            parsed_body = _parse_body_json_once(item[field])
            if parsed_body is not None:
                _walk_structured_media_keys(parsed_body, found, depth=0)


def extract_message_image_keys(msg_info: Mapping[str, Any], *, expected_chat_id: str) -> set[str]:
    """Extract verified `img_*` keys from `image`, `post`, `media`, `interactive`, and `merge_forward` messages only."""
    found: set[str] = set()
    candidates: list[Mapping[str, Any]] = []
    raw_items = msg_info.get("items")
    if isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes)):
        for it in raw_items:
            if isinstance(it, Mapping):
                candidates.append(it)
    raw_msg = msg_info.get("raw")
    if isinstance(raw_msg, Mapping) and raw_msg not in candidates:
        candidates.append(raw_msg)
    if not candidates:
        candidates.append(msg_info)

    for item in candidates:
        _extract_keys_from_message_item(item, expected_chat_id=expected_chat_id, found=found, depth=0)
    return found


# ---------------------------------------------------------------------------
# Filesystem boundary: symlink / Windows reparse point / hard-link / containment
# ---------------------------------------------------------------------------

def _is_reparse_or_symlink_stat(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return isinstance(attrs, int) and bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)


def _assert_raw_loop_home_not_symlink() -> None:
    """Reject symlink/reparse-point `<loop_home>` before `active_loop_home()` canonicalizes it."""
    raw_home = os.environ.get("XXN_LOOP_HOME")
    if raw_home is not None and raw_home != "":
        candidate_str = os.path.expanduser(raw_home)
    else:
        candidate_str = os.path.expanduser("~/.xxn-loop")
    if os.name != "nt" and re.match(r"^[A-Za-z]:[/\\]", candidate_str):
        return
    # Strip trailing slashes so POSIX `lstat` inspects the symlink itself rather than dereferencing it.
    stripped = candidate_str.rstrip("/\\")
    if stripped and not (os.name == "nt" and re.fullmatch(r"[A-Za-z]:", stripped)):
        candidate_str = stripped
    try:
        st = os.lstat(candidate_str)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ValidationError(f"无法检查 Loop 根目录（{candidate_str}）：{exc}") from exc
    if _is_reparse_or_symlink_stat(st):
        raise ValidationError(f"检测到符号链接或重解析点目录（<loop_home>: {candidate_str}），拒绝落盘")
    if not stat.S_ISDIR(st.st_mode):
        raise ValidationError(f"Loop 根目录不是合法目录：{candidate_str}")


def _assert_safe_existing_dir(path: Path, label: str) -> None:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise ValidationError(f"无法读取目录元数据（{label}: {path}）：{exc}") from exc
    if _is_reparse_or_symlink_stat(st):
        raise ValidationError(f"检测到符号链接或重解析点目录（{label}: {path}），拒绝访问")
    if not stat.S_ISDIR(st.st_mode):
        raise ValidationError(f"期望目录但发现非目录路径（{label}: {path}），拒绝访问")


def _ensure_safe_dir_chain(
    root: Path,
    rel_parts: Sequence[str],
    *,
    create: bool,
    leaf_mode: int | None = None,
) -> Path:
    """Validate `<loop_home>` -> rel_parts via step-by-step `lstat` (no symlink/reparse point)."""
    try:
        root_st = os.lstat(root)
    except FileNotFoundError:
        if not create:
            raise ValidationError(f"Loop 根目录不存在：{root}")
        root.mkdir(parents=True, exist_ok=True)
        root_st = os.lstat(root)
    except OSError as exc:
        raise ValidationError(f"无法检查 Loop 根目录（{root}）：{exc}") from exc
    if _is_reparse_or_symlink_stat(root_st):
        raise ValidationError(f"检测到符号链接或重解析点目录（<loop_home>: {root}），拒绝访问")
    if not stat.S_ISDIR(root_st.st_mode):
        raise ValidationError(f"Loop 根目录不是合法目录：{root}")

    cur = root
    for idx, seg in enumerate(rel_parts):
        cur = cur / seg
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            if not create:
                return root.joinpath(*rel_parts)
            try:
                os.mkdir(cur)
            except FileExistsError:
                pass
            except OSError as exc:
                raise ValidationError(f"创建缓存目录失败（{cur}）：{exc}") from exc
            _assert_safe_existing_dir(cur, seg)
            if leaf_mode is not None and idx == len(rel_parts) - 1 and os.name != "nt":
                os.chmod(cur, leaf_mode)
            continue
        except OSError as exc:
            raise ValidationError(f"无法检查缓存目录（{cur}）：{exc}") from exc
        if _is_reparse_or_symlink_stat(st):
            raise ValidationError(f"检测到符号链接或重解析点目录（{seg}: {cur}），拒绝落盘")
        if not stat.S_ISDIR(st.st_mode):
            raise ValidationError(f"缓存路径段不是目录（{seg}: {cur}），拒绝落盘")

    resolved_root = Path(os.path.realpath(root))
    resolved_cur = Path(os.path.realpath(cur))
    if resolved_cur != resolved_root and not resolved_cur.is_relative_to(resolved_root):
        raise ValidationError(f"缓存目录解析后越出 Loop 根目录：{cur}")
    return cur


def _read_and_validate_regular_image(
    path: Path,
    *,
    allowed_dir: Path,
    max_bytes: int,
    expected_ext: str | None = None,
    label: str = "媒体文件",
) -> tuple[bytes, str, str, str]:
    """Validate non-symlink, regular file, `st_nlink == 1`, strict dir containment, size, and 5-bitmap magic."""
    try:
        lst = os.lstat(path)
    except FileNotFoundError as exc:
        raise ValidationError(f"{label}不存在：{path}") from exc
    except OSError as exc:
        raise ValidationError(f"无法读取{label}元数据（{path}）：{exc}") from exc

    if _is_reparse_or_symlink_stat(lst):
        raise ValidationError(f"{label}为符号链接或重解析点，拒绝访问：{path}")
    if not stat.S_ISREG(lst.st_mode):
        raise ValidationError(f"{label}不是普通文件，拒绝访问：{path}")
    if lst.st_nlink > 1 or (os.name != "nt" and lst.st_nlink != 1):
        raise ValidationError(f"{label}存在硬链接（st_nlink={lst.st_nlink}），拒绝访问：{path}")

    resolved_base = Path(os.path.realpath(allowed_dir))
    resolved_target = Path(os.path.realpath(path))
    if resolved_target == resolved_base or not resolved_target.is_relative_to(resolved_base):
        raise ValidationError(f"{label}越出允许目录边界，拒绝访问：{path}")

    rel_parts = resolved_target.relative_to(resolved_base).parts
    walk_dir = allowed_dir
    for seg in rel_parts[:-1]:
        walk_dir = walk_dir / seg
        _assert_safe_existing_dir(walk_dir, seg)
    # Also ensure lexical parents under allowed_dir (or resolved_base on macOS /var -> /private/var) have no symlink aliases
    for base_root in (allowed_dir, resolved_base):
        try:
            lex_rel = path.relative_to(base_root)
        except ValueError:
            continue
        lex_cur = base_root
        for seg in lex_rel.parts[:-1]:
            lex_cur = lex_cur / seg
            _assert_safe_existing_dir(lex_cur, seg)
        break

    if lst.st_size <= 0:
        raise ValidationError(f"{label}为空（0 字节），拒绝落盘")
    if lst.st_size > max_bytes:
        raise ValidationError(f"{label}大小（{lst.st_size} 字节）超过上限 {max_bytes} 字节，拒绝落盘")

    open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), open_flags)
    except OSError as exc:
        raise ValidationError(f"打开{label}失败（{path}）：{exc}") from exc

    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
            raise ValidationError(f"{label}在读取时类型或链接数异常，拒绝访问")
        if not os.path.samestat(lst, fst):
            raise ValidationError(f"{label}在校验与读取之间发生变化，拒绝访问")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValidationError(f"{label}大小超过上限 {max_bytes} 字节，拒绝落盘")
            chunks.append(chunk)
    finally:
        os.close(fd)

    data = b"".join(chunks)
    if not data:
        raise ValidationError(f"{label}为空（0 字节），拒绝落盘")
    detected = detect_allowed_image_format(data)
    if detected is None:
        raise ValidationError(
            f"{label}未通过位图魔数白名单校验（仅允许 PNG/JPEG/GIF/WebP/BMP，禁止 SVG/HTML/PDF/脚本等非位图文件）"
        )
    verified_ext, mime_type = detected
    if expected_ext is not None and verified_ext != expected_ext:
        raise ValidationError(f"本地缓存{label}魔数类型（{verified_ext}）与文件名后缀（{expected_ext}）不匹配")
    sha256_hex = hashlib.sha256(data).hexdigest()
    return data, verified_ext, mime_type, sha256_hex


def _check_existing_cache(
    issue_dir: Path,
    base_stem: str,
    *,
    max_bytes: int,
) -> dict[str, Any] | None:
    if not issue_dir.exists():
        return None
    for ext in ALLOWED_IMAGE_EXTENSIONS:
        candidate = issue_dir / f"{base_stem}.{ext}"
        try:
            os.lstat(candidate)
        except FileNotFoundError:
            continue
        data, verified_ext, mime_type, sha256_hex = _read_and_validate_regular_image(
            candidate,
            allowed_dir=issue_dir,
            max_bytes=max_bytes,
            expected_ext=ext,
            label="已缓存图片",
        )
        return {
            "ext": verified_ext,
            "mime_type": mime_type,
            "size_bytes": len(data),
            "sha256": sha256_hex,
            "cache_path": str(candidate),
            "cached": True,
        }
    return None


# ---------------------------------------------------------------------------
# Controlled staging download transport (FakeForge isolation + real lark-cli)
# ---------------------------------------------------------------------------

def _parse_optional_json(raw_stdout: str) -> Any:
    text = (raw_stdout or "").strip()
    if not text:
        return None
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
        return None


def _check_download_envelope(data: Any) -> None:
    if not isinstance(data, Mapping):
        return
    code = data.get("code")
    if code is not None and code != 0:
        msg = data.get("msg") or data.get("error") or str(code)
        raise ValidationError(f"lark-cli 拉取媒体资源返回错误（code={code}）：{msg}")
    if data.get("ok") is False:
        msg = data.get("error") or data.get("msg") or "unknown error"
        raise ValidationError(f"lark-cli 拉取媒体资源返回失败：{msg}")


def _extract_saved_path(resp: Any) -> str | None:
    if not isinstance(resp, Mapping):
        return None
    containers: list[Mapping[str, Any]] = [resp]
    if isinstance(resp.get("data"), Mapping):
        containers.insert(0, resp["data"])
    for c in containers:
        for key in ("saved_path", "file_path", "path"):
            val = c.get(key)
            if isinstance(val, str) and val.strip():
                if _has_control_chars(val):
                    raise ValidationError("下载回执返回的路径包含非法控制字符")
                return val.strip()
    return None


def _invoke_download_to_staging(
    *,
    payload: Mapping[str, Any],
    staging_dir: Path,
    message_id: str,
    file_key: str,
    media_type: str,
    is_simulated: bool,
    read_transport_fn: Callable[[Mapping[str, Any]], Any] | None = None,
) -> Path:
    """Download resource into isolated `staging_dir` (`cwd=staging_dir`) and return candidate file path."""
    context = "lark-cli 媒体资源拉取（download_resource）"
    req_payload = {
        "operation": "download_resource",
        **dict(payload),
        "staging_dir": str(staging_dir),
        "output": _STAGING_FILENAME,
        "output_path": str(staging_dir / _STAGING_FILENAME),
    }

    resp: Any = None
    if read_transport_fn is not None:
        try:
            resp = read_transport_fn(req_payload)
        except (TimeoutError, ConnectionError) as exc:
            raise ForgeNetworkError(f"{context} 网络异常或超时：{exc}") from exc
        _check_download_envelope(resp)
    else:
        raw_env_val = os.environ.get(FOLLOW_LARK_READ_CMD_ENV)
        raw_cmd = (raw_env_val or "").strip()
        if is_simulated:
            if not raw_cmd:
                raise ValidationError(
                    "模拟账本模式下禁止回落真实 lark-cli 拉取媒体资源，"
                    f"请提供离线读桩 {FOLLOW_LARK_READ_CMD_ENV} 或 Python read_transport_fn"
                )
            argv = split_env_command(raw_cmd, FOLLOW_LARK_READ_CMD_ENV)
            stdin_bytes = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
        else:
            if raw_env_val is not None:
                raise ValidationError(
                    f"真实托管账本模式下禁止设置环境变量 {FOLLOW_LARK_READ_CMD_ENV}（包括空值或纯空白）替换资源拉取传输"
                )
            lark_exe = resolve_executable_on_path("lark-cli")
            if lark_exe is None:
                raise ValidationError("未在系统 PATH 中找到 lark-cli 可执行文件")
            argv = [
                lark_exe,
                "im",
                "+messages-resources-download",
                "--as",
                "bot",
                "--message-id",
                message_id,
                "--file-key",
                file_key,
                "--type",
                media_type,
                "--output",
                _STAGING_FILENAME,
                "--format",
                "json",
            ]
            stdin_bytes = b""

        try:
            proc = subprocess.run(
                argv,
                input=stdin_bytes,
                cwd=str(staging_dir),
                capture_output=True,
                text=False,
                check=False,
                timeout=_DOWNLOAD_TIMEOUT_SECONDS,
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

        resp = _parse_optional_json(stdout_text)
        _check_download_envelope(resp)

    saved_raw = _extract_saved_path(resp)
    if saved_raw is not None:
        raw_path = Path(saved_raw)
        return raw_path if raw_path.is_absolute() else (staging_dir / raw_path)
    return staging_dir / _STAGING_FILENAME


# ---------------------------------------------------------------------------
# CLI handler: `loop follow fetch-media`
# ---------------------------------------------------------------------------

def _check_issue_open_and_follow_active(folded: Any, *, require_active_follow: bool) -> None:
    issue = getattr(folded, "issue", None) or {}
    labels = set(issue.get("labels") or ())
    if "loop:已结束" in labels:
        raise ValidationError("需求已打 loop:已结束 标签，禁止继续拉取群媒体资源")
    if getattr(folded, "close", None) is not None:
        raise ValidationError("需求已记 close，禁止继续拉取群媒体资源")
    if str(issue.get("state") or "").lower() == "closed":
        raise ValidationError("需求单已关闭，禁止继续拉取群媒体资源")
    if require_active_follow:
        latest_toggle = folded.latest_follow_toggle() if hasattr(folded, "latest_follow_toggle") else None
        if not isinstance(latest_toggle, Mapping) or latest_toggle.get("action") != "开始":
            raise ValidationError("当前需求群跟进未处于开启状态（缺少最新 follow(开始) 或已停跟），禁止跟进会话拉取群媒体资源")


def cmd_follow_fetch_media(
    args: argparse.Namespace,
    forge: Any,
    config: Mapping[str, Any],
    *,
    issue: Mapping[str, Any],
    canonical_ref: str,
    file_lock_fn: Callable[[Path], AbstractContextManager[Path]],
    fold_issue_fn: Callable[..., Any] | None,
    write_log: Any | None = None,
    read_transport_fn: Callable[[Mapping[str, Any]], Any] | None = None,
) -> int:
    """Controlled read-only group image fetch (`loop follow fetch-media`, zero Git / write-log writes)."""
    if fold_issue_fn is None:
        raise ValidationError("内部调用缺少 fold_issue_fn")

    message_id = validate_follow_message_id(getattr(args, "message_id", None), "--message-id")
    file_key = validate_follow_file_key(getattr(args, "file_key", None), "--file-key")
    media_type = str(getattr(args, "media_type", "image") or "image").strip().lower()
    if media_type not in VALID_MEDIA_TYPES:
        raise ValidationError(f"--type 仅允许 image（禁止下载通用文件），收到：{media_type!r}")
    max_bytes = validate_max_media_bytes(getattr(args, "max_bytes", DEFAULT_MAX_MEDIA_BYTES))

    raw_group = getattr(args, "group", None)
    explicit_group: str | None = None
    if raw_group is not None:
        explicit_group = str(raw_group).strip()
        if not explicit_group:
            raise ValidationError("--group 不能为空白字符串")

    owner = resolve_follow_owner(forge, config, canonical_ref)
    folded = fold_issue_fn(issue, owner, write_log=write_log, forge=forge)
    if getattr(folded, "intake", None) is None:
        raise ValidationError(
            f"需求 {canonical_ref} 缺少有效 intake 记录，拒绝执行 loop follow fetch-media（请先由搭档运行 `loop record intake --issue {canonical_ref}` 纳管）"
        )
    fb_dir = resolve_compat_fallback_dir(forge=forge, write_log=write_log)

    claim_arg = getattr(args, "claim", None)
    caller_state, caller_ctx, _ = _resolve_caller_context()
    is_follow_session = (
        (caller_state == "valid_role" and caller_ctx is not None and caller_ctx.role == "跟进")
        or claim_arg is not None
        or caller_state == "invalid"
    )

    def authorize(folded):
        can_access, deny_reason = _check_follow_writer_permission(
            canonical_ref=canonical_ref,
            folded=folded,
            config=config,
            action_label="loop follow fetch-media",
            claim_id=claim_arg,
            write_log=write_log,
            forge=forge,
        )
        if not can_access:
            raise ValidationError(deny_reason)
        _check_issue_open_and_follow_active(folded, require_active_follow=is_follow_session)
        return resolve_ledger_follow_group(folded)

    ledger_group = authorize(folded)
    if not ledger_group:
        raise ValidationError(f"需求 {canonical_ref} 未绑定跟进群，禁止拉取群媒体资源")
    if explicit_group is not None and explicit_group != ledger_group:
        raise ValidationError(
            f"--group ({explicit_group!r}) 与需求账本绑定的跟进群 ({ledger_group!r}) 不一致，拒绝跨群拉取资源"
        )
    bound_group = ledger_group
    resolved_chat_id, _ = resolve_group_chat_id(bound_group, fallback_dir=fb_dir)

    _assert_raw_loop_home_not_symlink()
    home_root = resolve_follow_home_dir(fallback_dir=fb_dir)
    if home_root is None:
        raise ValidationError("无法解析本地 Loop 存储目录以落盘受控图片缓存")

    issue_sha16 = hashlib.sha256(_canonical_issue_key(canonical_ref).encode("utf-8")).hexdigest()[:16]
    file_key_sha16 = hashlib.sha256(file_key.encode("utf-8")).hexdigest()[:16]
    base_stem = f"{message_id}_{file_key_sha16}"

    # Validate existing ancestor chain before any network call or cache lookup
    _ensure_safe_dir_chain(home_root, (*FOLLOW_MEDIA_CACHE_SUBDIR, issue_sha16), create=False)
    issue_dir = home_root / FOLLOW_MEDIA_CACHE_SUBDIR[0] / FOLLOW_MEDIA_CACHE_SUBDIR[1] / issue_sha16

    is_simulated = is_simulated_forge(forge)
    msg_info = verify_message_in_chat(
        message_id,
        resolved_chat_id,
        is_simulated=is_simulated,
        read_transport_fn=read_transport_fn,
    )
    msg_keys = extract_message_image_keys(msg_info, expected_chat_id=resolved_chat_id)
    if file_key not in msg_keys:
        raise ValidationError(
            f"资源 key {file_key!r} 不属于目标消息 {message_id} 的已核验正文（已发现 {len(msg_keys)} 个图片 key），拒绝下载"
        )

    def recheck():
        forge.refresh()
        current = fold_issue_fn(forge.get_issue(canonical_ref), owner, write_log=write_log, forge=forge)
        if authorize(current) != bound_group or current.latest_follow_toggle() != folded.latest_follow_toggle():
            raise ValidationError("看图期间群跟进已变更，丢弃本次结果")

    recheck()
    hit = _check_existing_cache(issue_dir, base_stem, max_bytes=max_bytes)
    if hit is not None:
        result = {
            "ok": True,
            "issue": canonical_ref,
            "group": bound_group,
            "resolved_chat_id": resolved_chat_id,
            "message_id": message_id,
            "file_key": file_key,
            "media_type": media_type,
            **hit,
        }
        _emit_fetch_media_result(result, as_json=bool(getattr(args, "json", False)))
        return 0

    # Prepare safe staging directory inside `<loop_home>/cache/follow-media/.staging/dl-*`
    media_root = _ensure_safe_dir_chain(home_root, FOLLOW_MEDIA_CACHE_SUBDIR, create=True)
    staging_parent = _ensure_safe_dir_chain(home_root, (*FOLLOW_MEDIA_CACHE_SUBDIR, ".staging"), create=True, leaf_mode=0o700)
    staging_dir = Path(tempfile.mkdtemp(prefix="dl-", dir=str(staging_parent)))
    if os.name != "nt":
        os.chmod(staging_dir, 0o700)

    try:
        candidate = _invoke_download_to_staging(
            payload={
                "issue": canonical_ref,
                "group": bound_group,
                "resolved_chat_id": resolved_chat_id,
                "message_id": message_id,
                "file_key": file_key,
                "media_type": media_type,
                "max_bytes": max_bytes,
            },
            staging_dir=staging_dir,
            message_id=message_id,
            file_key=file_key,
            media_type=media_type,
            is_simulated=is_simulated,
            read_transport_fn=read_transport_fn,
        )
        data, verified_ext, mime_type, sha256_hex = _read_and_validate_regular_image(
            candidate,
            allowed_dir=staging_dir,
            max_bytes=max_bytes,
            label="下载的图片资源",
        )
        if os.name != "nt":
            os.chmod(candidate, 0o600)

        with issue_lock(canonical_ref, fallback_dir=fb_dir):
            recheck()
            with file_lock_fn(media_root / ".follow-media.lock"):
                safe_issue_dir = _ensure_safe_dir_chain(home_root, (*FOLLOW_MEDIA_CACHE_SUBDIR, issue_sha16), create=True)
                final_path = safe_issue_dir / f"{base_stem}.{verified_ext}"
                try:
                    existing_st = os.lstat(final_path)
                except FileNotFoundError:
                    existing_st = None
                if existing_st is not None:
                    bad_links = existing_st.st_nlink > 1 or (os.name != "nt" and existing_st.st_nlink != 1)
                    if _is_reparse_or_symlink_stat(existing_st) or not stat.S_ISREG(existing_st.st_mode) or bad_links:
                        raise ValidationError(f"目标缓存路径存在符号链接、硬链接或非普通文件，拒绝覆盖：{final_path}")
                os.replace(candidate, final_path)
                if os.name != "nt":
                    os.chmod(final_path, 0o600)
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)

    result = {
        "ok": True,
        "issue": canonical_ref,
        "group": bound_group,
        "resolved_chat_id": resolved_chat_id,
        "message_id": message_id,
        "file_key": file_key,
        "media_type": media_type,
        "mime_type": mime_type,
        "ext": verified_ext,
        "size_bytes": len(data),
        "sha256": sha256_hex,
        "cache_path": str(final_path),
        "cached": False,
    }
    _emit_fetch_media_result(result, as_json=bool(getattr(args, "json", False)))
    return 0


def _emit_fetch_media_result(result: Mapping[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(dict(result), ensure_ascii=False, indent=2))
    else:
        print(
            f"MEDIA: {result['issue']} | 群={result['group']} | message_id={result['message_id']} | "
            f"file_key={result['file_key']} | mime={result['mime_type']} | size={result['size_bytes']} | "
            f"cached={result['cached']} | path={result['cache_path']}"
        )
