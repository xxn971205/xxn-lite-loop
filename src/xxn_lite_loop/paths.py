"""Cross-platform Loop path canonicalization, role inference, and session-root containment (5.1 I5 & 5.10)."""

from __future__ import annotations

import ntpath
import os
import posixpath
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

DELIVERY_SUBSTAGE_RE = re.compile(r"^3\.([1-9]\d*)$")
FIX_BATCH_RE = re.compile(r"^3\.修-B([1-9]\d*)$")
FIX_BATCH_CI_RE = re.compile(r"^3\.修-[Bb]([1-9]\d*)$")

WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
ILLEGAL_FS_SEGMENT_CHARS = frozenset('<>:"|?*\\/')

WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
WIN_EXT_DRIVE_RE = re.compile(r"^\\\\\?\\[A-Za-z]:[\\/]")
WIN_EXT_UNC_RE = re.compile(r"^\\\\\?\\UNC\\([^\\/]+)[\\/]([^\\/]+)(?:[\\/]|$)", re.IGNORECASE)
WIN_UNC_RE = re.compile(r"^(?:\\\\|//)(?![?.][\\/])([^\\/]+)[\\/]([^\\/]+)(?:[\\/]|$)")
WIN_USERPROFILE_RE = re.compile(r"^%USERPROFILE%(?:([\\/].*))?$", re.IGNORECASE)
_WIN_DEVICE_PREFIX_RE = re.compile(r"^(?:\\\\|//)[?.][\\/]")


def is_delivery_substage(unit_id: str) -> bool:
    return bool(DELIVERY_SUBSTAGE_RE.match(unit_id))


def is_fix_batch_unit(unit_id: str) -> bool:
    return bool(FIX_BATCH_RE.match(unit_id))


def unit_to_session_role(unit_id: str, *, case_insensitive: bool = False) -> str:
    if is_fix_batch_unit(unit_id) or (case_insensitive and bool(FIX_BATCH_CI_RE.match(unit_id))):
        return "修复"
    if unit_id.startswith("裁决:"):
        return "裁决"
    if unit_id == "跟进":
        return "跟进"
    if unit_id == "6":
        return "复盘"
    return "阶段"


def _is_windows_reserved_name(name: str) -> bool:
    base = name.rstrip(" .").split(".", 1)[0].upper()
    return base in WINDOWS_RESERVED_NAMES


def _is_valid_fs_segment(seg: str) -> bool:
    """5.7 & 5.10 (rev 1154): Reject empty/dot segments, reserved chars, control chars,
    trailing space/dot, and Windows reserved device names."""
    if not seg or seg in {".", ".."}:
        return False
    if seg.endswith(" ") or seg.endswith("."):
        return False
    for ch in seg:
        if ch in ILLEGAL_FS_SEGMENT_CHARS or ord(ch) < 32 or ord(ch) == 127:
            return False
    if _is_windows_reserved_name(seg):
        return False
    return True


def encode_unit_dir_segment(unit_id: str) -> str:
    """5.10 (rev 1154): Encode logical unit ID for filesystem directory segment by replacing ':' with '+'.
    Logical unit IDs must not contain '/', '+', '\\', reserved chars, control chars, trailing space/dot, or reserved device names."""
    if not isinstance(unit_id, str) or not unit_id or unit_id in {".", ".."}:
        raise ValueError(f"非法逻辑单元 ID: {unit_id!r}")
    if unit_id.endswith(" ") or unit_id.endswith(".") or unit_id.startswith(" "):
        raise ValueError(f"非法逻辑单元 ID（首尾空白或末尾句点）: {unit_id!r}")
    if "/" in unit_id or "+" in unit_id or "\\" in unit_id:
        raise ValueError(f"非法逻辑单元 ID（禁含 '/'、'+'、'\\\\'）: {unit_id!r}")
    for ch in unit_id:
        if ch in '<>"|?*' or ord(ch) < 32 or ord(ch) == 127:
            raise ValueError(f"非法逻辑单元 ID（含保留或控制字符）: {unit_id!r}")
    if _is_windows_reserved_name(unit_id):
        raise ValueError(f"非法逻辑单元 ID（命中 Windows 保留设备名）: {unit_id!r}")
    encoded = unit_id.replace(":", "+")
    if not _is_valid_fs_segment(encoded):
        raise ValueError(f"非法单元目录段: {encoded!r}")
    return encoded


def decode_unit_dir_segment(seg: str) -> str | None:
    """5.10 (rev 1154): Decode filesystem unit directory segment back to logical unit ID ('+' -> ':').
    Rejects raw ':', reserved/control chars, trailing space/dot, and Windows reserved device names."""
    if not isinstance(seg, str) or not _is_valid_fs_segment(seg):
        return None
    return seg.replace("+", ":")


def encode_repo_path(repo: str) -> str:
    """5.10 (rev 1121 R4-N12): Encode full repo path (owner/group/repo) by replacing every '/' with '+'."""
    cleaned = repo.strip().strip("/")
    if not cleaned or "+" in cleaned or "/" not in cleaned:
        raise ValueError(f"非法仓路径: {repo!r}")
    parts = cleaned.split("/")
    if any(not p for p in parts):
        raise ValueError(f"非法仓路径: {repo!r}")
    return "+".join(parts)


def decode_repo_path(slug: str) -> str | None:
    """5.10 (rev 1121 R4-N12): Decode '+'-encoded repo path back to 'owner/repo' (or 'a/b/c')."""
    if not slug or "+" not in slug or "/" in slug:
        return None
    parts = slug.split("+")
    if any(not p for p in parts):
        return None
    return "/".join(parts)


def parse_issue_workdir_slug(issue_slug: str) -> tuple[str, int] | None:
    """5.10 (rev 1121 R4-N12): Parse '<主仓路径>-<号>' from the right (repo name may contain '-')."""
    repo_part, sep, num_part = issue_slug.rpartition("-")
    if not sep or not num_part.isdigit():
        return None
    num = int(num_part)
    if num < 1:
        return None
    repo = decode_repo_path(repo_part)
    if not repo:
        return None
    return repo, num


@dataclass(frozen=True)
class WorkdirContext:
    role: str
    rel_path: str
    unit_id: str | None = None
    attempt: int | None = None
    issue_slug: str | None = None
    repo_slug: str | None = None
    issue_ref: str | None = None
    part_repo: str | None = None
    is_windows: bool = False


@dataclass(frozen=True)
class WorkdirClassification:
    state: Literal["outside_loop_home", "in_loop_home_invalid_role", "valid_role"]
    context: WorkdirContext | None
    rel_path: str | None = None
    is_windows: bool = False


def resolve_ctx_unit_against_briefs(
    ctx: WorkdirContext,
    by_key: dict[str, dict[str, Any]],
) -> tuple[str | None, dict[str, Any] | None]:
    """Resolve (canonical_unit_id, brief_rec) from WorkdirContext.
    On Windows paths, match existing brief keys case-insensitively and normalize stage to the brief's canonical stage."""
    if ctx.unit_id is None or ctx.attempt is None:
        return None, None
    exact_key = f"brief:{ctx.unit_id}#{ctx.attempt}"
    exact_rec = by_key.get(exact_key)
    if exact_rec is not None and exact_rec.get("kind") == "brief":
        return exact_rec.get("stage") or ctx.unit_id, exact_rec
    if ctx.is_windows:
        target_lower = exact_key.lower()
        for k, rec in by_key.items():
            if rec.get("kind") == "brief" and k.lower() == target_lower:
                return rec.get("stage") or ctx.unit_id, rec
    return ctx.unit_id, None


def is_windows_style_path(path: str | None) -> bool:
    """Return True if `path` uses Windows absolute drive/extended/UNC or %USERPROFILE% syntax."""
    if not path:
        return False
    return bool(
        WIN_EXT_UNC_RE.match(path)
        or WIN_EXT_DRIVE_RE.match(path)
        or WIN_DRIVE_RE.match(path)
        or WIN_UNC_RE.match(path)
        or WIN_USERPROFILE_RE.match(path)
    )


def _strip_win_ext_prefix(raw: str) -> str:
    if WIN_EXT_UNC_RE.match(raw):
        return "\\\\" + raw[8:]
    if WIN_EXT_DRIVE_RE.match(raw):
        return raw[4:]
    return raw


def _is_bare_root_path(norm: str, *, is_windows: bool) -> bool:
    """Return True for bare roots ('/', 'C:/', '//server/share') that cannot serve as XXN_LOOP_HOME."""
    if not norm:
        return True
    if is_windows:
        if re.fullmatch(r"[A-Za-z]:/?", norm):
            return True
        if re.fullmatch(r"//[^/]+/[^/]+/?", norm):
            return True
        return False
    return norm.rstrip("/") == ""


def to_windows_extended_path(raw: str) -> str:
    """R5-P2: Convert a Windows absolute drive or UNC path to `\\\\?\\` extended long-path form."""
    if not raw or not isinstance(raw, str):
        raise ValueError(f"非法 Windows 路径: {raw!r}")
    if WIN_EXT_UNC_RE.match(raw):
        cleaned = raw[8:].replace("/", "\\")
        norm = ntpath.normpath("\\\\" + cleaned)
        return "\\\\?\\UNC\\" + norm.lstrip("\\")
    if WIN_EXT_DRIVE_RE.match(raw):
        cleaned = raw[4:].replace("/", "\\")
        return "\\\\?\\" + ntpath.normpath(cleaned)
    if WIN_UNC_RE.match(raw):
        cleaned = raw.replace("/", "\\")
        norm = ntpath.normpath(cleaned)
        return "\\\\?\\UNC\\" + norm.lstrip("\\")
    if WIN_DRIVE_RE.match(raw):
        cleaned = raw.replace("/", "\\")
        return "\\\\?\\" + ntpath.normpath(cleaned)
    raise ValueError(f"非 Windows 绝对路径，无法转换长路径前缀: {raw!r}")


def normalize_windows_abs_path(raw: str) -> str | None:
    """Normalize a Windows absolute path (drive, \\\\?\\drive, UNC, \\\\?\\UNC) to forward-slash form.
    On actual Windows (os.name == 'nt'), preserves extended prefix / upgrades paths >= 248 chars
    before calling os.path.realpath so NTFS junctions and long paths resolve without truncation.
    On macOS/Linux, performs pure-string normalization via ntpath.normpath."""
    if not raw or not isinstance(raw, str):
        return None
    is_ext_unc = bool(WIN_EXT_UNC_RE.match(raw))
    is_ext_drive = bool(WIN_EXT_DRIVE_RE.match(raw))
    had_ext_prefix = is_ext_unc or is_ext_drive
    is_unc = is_ext_unc or bool(WIN_UNC_RE.match(raw))
    is_drive = is_ext_drive or bool(WIN_DRIVE_RE.match(raw))
    if not (is_unc or is_drive):
        return None

    cleaned = _strip_win_ext_prefix(raw).replace("/", "\\")
    norm_win = ntpath.normpath(cleaned)
    if is_unc:
        if not re.match(r"^\\\\[^\\]+\\[^\\]+", norm_win) or _WIN_DEVICE_PREFIX_RE.match(norm_win):
            return None
    elif not re.match(r"^[A-Za-z]:\\", norm_win):
        return None

    if os.name == "nt":
        if had_ext_prefix or len(norm_win) >= 248:
            real = os.path.realpath(to_windows_extended_path(norm_win))
        else:
            try:
                real = os.path.realpath(norm_win)
            except OSError:
                real = os.path.realpath(to_windows_extended_path(norm_win))
        norm_win = ntpath.normpath(_strip_win_ext_prefix(real).replace("/", "\\"))

    norm = norm_win.replace("\\", "/")
    if WIN_UNC_RE.match(norm):
        return norm.rstrip("/")
    if WIN_DRIVE_RE.match(norm):
        if re.fullmatch(r"[A-Za-z]:/", norm):
            return norm
        return norm.rstrip("/")
    return None


def _normalize_userprofile_subpath(raw: str) -> str | None:
    """For %USERPROFILE%[/...], normalize relative to %USERPROFILE% and reject '..' escape above %USERPROFILE%."""
    m = WIN_USERPROFILE_RE.match(raw)
    if not m:
        return None
    rest = (m.group(1) or "").replace("/", "\\")
    sentinel = "C:\\__XXN_USERPROFILE__"
    norm = ntpath.normpath(sentinel + rest).replace("\\", "/")
    base = "c:/__xxn_userprofile__"
    low = norm.lower()
    if low == base:
        return ""
    if low.startswith(base + "/"):
        return norm[len(base) + 1 :]
    return None


def canonicalize_posix_path(raw: str) -> str:
    """R5-P4: Expand realpath and on macOS align existing path segments to actual on-disk casing
    using os.listdir + os.path.samestat (safe on both case-insensitive APFS and case-sensitive volumes)."""
    real = os.path.realpath(raw).replace("\\", "/")
    if sys.platform != "darwin" or not real.startswith("/"):
        return real.rstrip("/") if real != "/" else "/"
    parts = [p for p in real.split("/") if p]
    cur = "/"
    resolved: list[str] = []
    for idx, seg in enumerate(parts):
        candidate = os.path.join(cur, seg)
        if not os.path.lexists(candidate):
            resolved.extend(parts[idx:])
            break
        try:
            cand_st = os.lstat(candidate)
            matched = seg
            for entry in os.listdir(cur):
                try:
                    if os.path.samestat(cand_st, os.lstat(os.path.join(cur, entry))):
                        matched = entry
                        break
                except OSError:
                    continue
            resolved.append(matched)
            cur = os.path.join(cur, matched)
        except OSError:
            resolved.append(seg)
            cur = candidate
    return ("/" + "/".join(resolved)) if resolved else "/"


def _resolve_loop_home() -> tuple[str, bool] | None:
    """Resolve active Loop root to (normalized_root, is_windows).
    Returns None if XXN_LOOP_HOME is set to an invalid, relative, bare-root, bare-drive, or device path."""
    env_home = os.environ.get("XXN_LOOP_HOME")
    if env_home is not None and env_home != "":
        if env_home != env_home.strip():
            return None
        if WIN_USERPROFILE_RE.match(env_home):
            sub = _normalize_userprofile_subpath(env_home)
            if sub is None:
                return None
            up_env = os.environ.get("USERPROFILE")
            if up_env:
                base_win = normalize_windows_abs_path(up_env)
                if base_win is None:
                    return None
                joined = f"{base_win.rstrip('/')}/{sub}" if sub else base_win
                norm_joined = normalize_windows_abs_path(joined)
                if norm_joined is None or _is_bare_root_path(norm_joined, is_windows=True):
                    return None
                return norm_joined, True
            logical_root = f"%USERPROFILE%/{sub}" if sub else "%USERPROFILE%"
            return logical_root.rstrip("/"), True
        if is_windows_style_path(env_home):
            norm_win = normalize_windows_abs_path(env_home)
            if norm_win is None or _is_bare_root_path(norm_win, is_windows=True):
                return None
            return norm_win, True
        if _WIN_DEVICE_PREFIX_RE.match(env_home):
            return None
        if env_home == "~" or env_home.startswith("~/"):
            expanded = os.path.expanduser(env_home)
            if is_windows_style_path(expanded):
                norm_win = normalize_windows_abs_path(expanded)
                if norm_win is None or _is_bare_root_path(norm_win, is_windows=True):
                    return None
                return norm_win, True
            if not expanded.startswith("/"):
                return None
            norm_posix = canonicalize_posix_path(expanded).rstrip("/")
            if _is_bare_root_path(norm_posix, is_windows=False):
                return None
            return norm_posix, False
        if env_home.startswith("/"):
            norm_posix = canonicalize_posix_path(env_home).rstrip("/")
            if _is_bare_root_path(norm_posix, is_windows=False):
                return None
            return norm_posix, False
        return None

    expanded = os.path.expanduser("~/.xxn-loop")
    if os.name == "nt" or is_windows_style_path(expanded):
        norm_win = normalize_windows_abs_path(expanded)
        if norm_win is None or _is_bare_root_path(norm_win, is_windows=True):
            return None
        return norm_win, True
    norm_posix = canonicalize_posix_path(expanded).rstrip("/")
    if _is_bare_root_path(norm_posix, is_windows=False):
        return None
    return norm_posix, False


def active_loop_home() -> str:
    """5.7 & 5.10 (rev 1154): Resolve active Loop root (`$XXN_LOOP_HOME` or default).
    Rejects relative paths, bare roots, bare drives, and device paths."""
    resolved = _resolve_loop_home()
    if resolved is None:
        raw = os.environ.get("XXN_LOOP_HOME")
        raise ValueError(f"XXN_LOOP_HOME 必须为合法绝对路径（非根目录/设备路径），收到: {raw!r}")
    return resolved[0]


def _extract_loop_rel_with_platform(
    workdir: str | None,
    *,
    allow_tilde_logical: bool = False,
    validate_segments: bool = True,
) -> tuple[str, bool] | None:
    """Return (normalized_rel_path, is_windows) relative to active Loop root, or None if outside/invalid."""
    if not workdir:
        return None
    if not is_windows_style_path(workdir) and _WIN_DEVICE_PREFIX_RE.match(workdir):
        return None

    # 1. Logical %USERPROFILE% prefix (case-insensitive)
    if WIN_USERPROFILE_RE.match(workdir):
        sub = _normalize_userprofile_subpath(workdir)
        if sub is None:
            return None
        sub_low = sub.lower()
        in_default_loop = sub_low == ".xxn-loop" or sub_low.startswith(".xxn-loop/")
        rel_from_default = "" if sub_low == ".xxn-loop" else sub[len(".xxn-loop/") :] if in_default_loop else None

        if allow_tilde_logical and in_default_loop:
            assert rel_from_default is not None
            if validate_segments and rel_from_default and not all(_is_valid_fs_segment(s) for s in rel_from_default.split("/")):
                return None
            return rel_from_default, True

        resolved_root = _resolve_loop_home()
        if resolved_root is None:
            return None
        root, root_is_win = resolved_root
        if not root_is_win:
            return None

        up_env = os.environ.get("USERPROFILE")
        if up_env:
            base_win = normalize_windows_abs_path(up_env)
            if base_win is None:
                return None
            expanded_win = normalize_windows_abs_path(f"{base_win.rstrip('/')}/{sub}" if sub else base_win)
            if expanded_win is None:
                return None
            norm_w = expanded_win
            root_low = root.lower()
            w_low = norm_w.lower()
            if w_low == root_low:
                return "", True
            if w_low.startswith(root_low + "/"):
                rel = norm_w[len(root) + 1 :]
                if validate_segments and rel and not all(_is_valid_fs_segment(s) for s in rel.split("/")):
                    return None
                return rel, True
            return None

        root_low = root.lower()
        if in_default_loop and (root_low.endswith("/.xxn-loop") or root_low == "%userprofile%/.xxn-loop"):
            assert rel_from_default is not None
            if validate_segments and rel_from_default and not all(_is_valid_fs_segment(s) for s in rel_from_default.split("/")):
                return None
            return rel_from_default, True
        if root_low.startswith("%userprofile%"):
            w_logical = f"%USERPROFILE%/{sub}" if sub else "%USERPROFILE%"
            if w_logical.lower() == root_low:
                return "", True
            if w_logical.lower().startswith(root_low + "/"):
                rel = w_logical[len(root) + 1 :]
                if validate_segments and rel and not all(_is_valid_fs_segment(s) for s in rel.split("/")):
                    return None
                return rel, True
        return None

    # 2. Logical ~/.xxn-loop prefix (when allow_tilde_logical=True)
    raw_posix = workdir.replace("\\", "/").rstrip("/")
    if allow_tilde_logical and (raw_posix == "~/.xxn-loop" or raw_posix.startswith("~/.xxn-loop/")):
        norm_tilde = posixpath.normpath(raw_posix)
        if norm_tilde == "~/.xxn-loop":
            return "", False
        if norm_tilde.startswith("~/.xxn-loop/"):
            rel = norm_tilde[len("~/.xxn-loop/") :]
            if validate_segments and rel and not all(_is_valid_fs_segment(s) for s in rel.split("/")):
                return None
            return rel, False
        return None

    resolved_root = _resolve_loop_home()
    if resolved_root is None:
        return None
    root, root_is_win = resolved_root

    # 3. Windows absolute path (drive, \\?\drive, UNC, \\?\UNC)
    if is_windows_style_path(workdir):
        if not root_is_win:
            return None
        norm_w = normalize_windows_abs_path(workdir)
        if norm_w is None:
            return None
        root_low = root.lower().rstrip("/")
        w_low = norm_w.lower()
        if w_low == root_low:
            return "", True
        if w_low.startswith(root_low + "/"):
            rel = norm_w[len(root_low) + 1 :]
            if validate_segments and rel and not all(_is_valid_fs_segment(s) for s in rel.split("/")):
                return None
            return rel, True
        return None

    # 4. POSIX path (must be absolute '/' or '~/' expanding to absolute)
    if root_is_win:
        return None
    if workdir == "~" or workdir.startswith("~/"):
        expanded = os.path.expanduser(workdir)
    elif workdir.startswith("/"):
        expanded = workdir
    else:
        return None
    real_w = canonicalize_posix_path(expanded).rstrip("/")
    if real_w == root:
        return "", False
    if real_w.startswith(root + "/"):
        rel = real_w[len(root) + 1 :]
        if validate_segments and rel and not all(_is_valid_fs_segment(s) for s in rel.split("/")):
            return None
        return rel, False
    return None


def extract_loop_rel_path(workdir: str | None, *, allow_tilde_logical: bool = False) -> str | None:
    """Return normalized path relative to Loop root (`$XXN_LOOP_HOME` or default),
    resolving realpath/Windows normalization BEFORE prefix comparison (5.1 I5 & 5.10 rev 1154).
    Returns None if `workdir` is NOT inside the Loop root or contains illegal segments."""
    res = _extract_loop_rel_with_platform(workdir, allow_tilde_logical=allow_tilde_logical)
    return res[0] if res is not None else None


def _parse_rel_to_workdir_ctx(rel: str, is_win: bool) -> WorkdirContext | None:
    if not rel:
        return None
    flags = re.IGNORECASE if is_win else 0
    m_role = re.match(r"^roles/(搭档|调度|巡检)(?:/.*)?$", rel, flags)
    if m_role:
        return WorkdirContext(role=m_role.group(1), rel_path=rel, is_windows=is_win)
    m_work = re.match(r"^work/([^/]+)/([^/]+)#(\d+)/([^/]+)(?:/.*)?$", rel, flags)
    if m_work:
        issue_slug = m_work.group(1)
        unit_seg = m_work.group(2)
        attempt = int(m_work.group(3))
        repo_slug = m_work.group(4)
        if attempt < 1:
            return None
        unit_id = decode_unit_dir_segment(unit_seg)
        parsed_issue = parse_issue_workdir_slug(issue_slug)
        part_repo = decode_repo_path(repo_slug)
        if unit_id is None or parsed_issue is None or part_repo is None:
            return None
        main_repo, issue_num = parsed_issue
        return WorkdirContext(
            role=unit_to_session_role(unit_id, case_insensitive=is_win),
            rel_path=rel,
            unit_id=unit_id,
            attempt=attempt,
            issue_slug=issue_slug,
            repo_slug=repo_slug,
            issue_ref=f"{main_repo}#{issue_num}",
            part_repo=part_repo,
            is_windows=is_win,
        )
    return None


def parse_loop_workdir(workdir: str | None) -> WorkdirContext | None:
    """Parse session role and unit context from working directory per 5.1 I5 & 5.10 (rev 1154):
    - <loop_home>/roles/搭档(/...) -> 搭档
    - <loop_home>/roles/调度(/...) -> 调度
    - <loop_home>/roles/巡检(/...) -> 巡检
    - <loop_home>/work/<主仓路径>-<号>/<unit_dir>#<attempt>/<参与仓路径>(/...)
      where <仓路径> replaces '/' with '+' and <unit_dir> replaces ':' with '+'.
    Anything outside Loop root, relative, or containing illegal segments returns None."""
    extracted = _extract_loop_rel_with_platform(workdir, allow_tilde_logical=False, validate_segments=True)
    if extracted is None:
        return None
    rel, is_win = extracted
    return _parse_rel_to_workdir_ctx(rel, is_win)


def classify_loop_workdir(workdir: str | None) -> WorkdirClassification:
    """Classify `workdir` into `outside_loop_home`, `in_loop_home_invalid_role`, or `valid_role`.
    Raises ValueError if `XXN_LOOP_HOME` itself is invalid (fail-closed via `active_loop_home()`)."""
    active_loop_home()
    extracted = _extract_loop_rel_with_platform(workdir, allow_tilde_logical=False, validate_segments=False)
    if extracted is None:
        return WorkdirClassification(state="outside_loop_home", context=None, rel_path=None, is_windows=False)
    rel, is_win = extracted
    if rel and all(_is_valid_fs_segment(s) for s in rel.split("/")):
        ctx = _parse_rel_to_workdir_ctx(rel, is_win)
        if ctx is not None:
            return WorkdirClassification(state="valid_role", context=ctx, rel_path=rel, is_windows=is_win)
    return WorkdirClassification(state="in_loop_home_invalid_role", context=None, rel_path=rel, is_windows=is_win)


def infer_role_from_workdir(workdir: str | None) -> str | None:
    ctx = parse_loop_workdir(workdir)
    return ctx.role if ctx else None


def is_cwd_within_brief_workdir(
    cwd: str | None,
    brief_workdir: str | dict[str, str] | list[str] | None,
) -> bool:
    """5.1 I5 (rev 1154): Unit session cwd must be inside (equal to or subdir of) its brief's workdir.
    Case-insensitive on Windows paths; case-sensitive on POSIX."""
    cwd_extracted = _extract_loop_rel_with_platform(cwd, allow_tilde_logical=False)
    if cwd_extracted is None or not cwd_extracted[0] or not brief_workdir:
        return False
    cwd_rel, cwd_is_win = cwd_extracted
    allowed_paths: list[str] = []
    if isinstance(brief_workdir, str):
        allowed_paths = [brief_workdir]
    elif isinstance(brief_workdir, dict):
        allowed_paths = [str(v) for v in brief_workdir.values() if v]
    elif isinstance(brief_workdir, list):
        allowed_paths = [str(v) for v in brief_workdir if v]
    for path in allowed_paths:
        w_extracted = _extract_loop_rel_with_platform(path, allow_tilde_logical=True)
        if w_extracted is None or not w_extracted[0]:
            continue
        w_rel, w_is_win = w_extracted
        if cwd_is_win or w_is_win:
            c_cmp, w_cmp = cwd_rel.lower(), w_rel.lower()
            if c_cmp == w_cmp or c_cmp.startswith(w_cmp + "/"):
                return True
        else:
            if cwd_rel == w_rel or cwd_rel.startswith(w_rel + "/"):
                return True
    return False


def _is_valid_abs_session_root_syntax(raw: str) -> bool:
    if not isinstance(raw, str) or not raw or raw != raw.strip():
        return False
    if WIN_USERPROFILE_RE.match(raw):
        return False
    if WIN_EXT_UNC_RE.match(raw) or WIN_EXT_DRIVE_RE.match(raw) or WIN_DRIVE_RE.match(raw) or WIN_UNC_RE.match(raw):
        return True
    if _WIN_DEVICE_PREFIX_RE.match(raw):
        return False
    return raw.startswith("/")


def is_path_within_session_root(
    cwd: str,
    session_root: str,
) -> tuple[bool, WorkdirContext | None, WorkdirContext | None, str]:
    """Verify `cwd` stays strictly within `session_root`'s subtree and matches its role/unit context.
    Tightens I5 boundaries only; never loosens when `cwd` is outside Loop home."""
    cwd_ctx = parse_loop_workdir(cwd)
    if cwd_ctx is None:
        return (
            False,
            None,
            None,
            f"工作目录 {cwd!r} 不在 ~/.xxn-loop/ 合法角色（roles/搭档、roles/调度、roles/巡检）或单元（work/...）目录下，拒绝写入（I5）",
        )
    if not _is_valid_abs_session_root_syntax(session_root):
        return (
            False,
            cwd_ctx,
            None,
            f"XXN_LOOP_SESSION_ROOT 必须为合法规范绝对路径且不能留空或含首尾空白，收到: {session_root!r}（I5）",
        )
    root_ctx = parse_loop_workdir(session_root)
    if root_ctx is None:
        return (
            False,
            cwd_ctx,
            None,
            f"XXN_LOOP_SESSION_ROOT={session_root!r} 不在合法 Loop 角色或单元目录下，拒绝写入（I5）",
        )

    ci = bool(cwd_ctx.is_windows or root_ctx.is_windows)
    c_rel = cwd_ctx.rel_path.lower() if ci else cwd_ctx.rel_path
    r_rel = root_ctx.rel_path.lower() if ci else root_ctx.rel_path
    if not (c_rel == r_rel or c_rel.startswith(r_rel + "/")):
        return (
            False,
            cwd_ctx,
            root_ctx,
            f"当前工作目录 {cwd_ctx.rel_path!r} 超出会话启动根目录 {root_ctx.rel_path!r} 子树范围，拒绝写入（I5）",
        )
    if cwd_ctx.role != root_ctx.role or cwd_ctx.attempt != root_ctx.attempt:
        return (
            False,
            cwd_ctx,
            root_ctx,
            f"当前工作目录角色/轮次（role={cwd_ctx.role!r}, attempt={cwd_ctx.attempt!r}）与会话启动根目录（role={root_ctx.role!r}, attempt={root_ctx.attempt!r}）不一致，拒绝写入（I5）",
        )

    def _eq_opt(a: str | None, b: str | None) -> bool:
        if a is None and b is None:
            return True
        if a is None or b is None:
            return False
        return a.lower() == b.lower() if ci else a == b

    if (
        not _eq_opt(cwd_ctx.unit_id, root_ctx.unit_id)
        or not _eq_opt(cwd_ctx.issue_ref, root_ctx.issue_ref)
        or not _eq_opt(cwd_ctx.part_repo, root_ctx.part_repo)
    ):
        return (
            False,
            cwd_ctx,
            root_ctx,
            f"当前工作目录单元上下文（unit={cwd_ctx.unit_id!r}, issue={cwd_ctx.issue_ref!r}, repo={cwd_ctx.part_repo!r}）"
            f"与会话启动根目录（unit={root_ctx.unit_id!r}, issue={root_ctx.issue_ref!r}, repo={root_ctx.part_repo!r}）不一致，拒绝写入（I5）",
        )
    return True, cwd_ctx, root_ctx, ""


def _probe_segment_in_parent(parent: Path, name: str) -> bool | None:
    """Read-only case-sensitivity probe for a single existing directory entry using swapcase + samestat."""
    if not any("a" <= ch <= "z" or "A" <= ch <= "Z" for ch in name):
        return None
    swapped = name.swapcase()
    if swapped == name:
        return None
    orig_path = parent / name
    swap_path = parent / swapped
    try:
        orig_st = os.lstat(orig_path)
        if not os.path.lexists(swap_path):
            return True
        swap_st = os.lstat(swap_path)
        return not os.path.samestat(orig_st, swap_st)
    except OSError:
        return None


def probe_dir_case_sensitive(path: Path) -> bool | None:
    """Strictly read-only probe for whether an existing directory's filesystem is case-sensitive.
    Returns True (case-sensitive), False (case-insensitive), or None (missing/inconclusive).
    Never creates or deletes any file on disk."""
    p = Path(path)
    try:
        if not p.exists() or not p.is_dir():
            return None
        real = Path(os.path.realpath(str(p)))
        if not real.is_dir():
            return None
        base_dev = os.stat(real).st_dev
    except OSError:
        return None

    # 1. Probe direct entries inside `real` (guaranteed to use `real`'s own directory lookup).
    try:
        with os.scandir(real) as it:
            for entry in it:
                res = _probe_segment_in_parent(real, entry.name)
                if res is not None:
                    return res
    except OSError:
        pass

    # 2. Probe `real` itself and same-device ancestors without crossing mount points.
    cur = real
    while True:
        parent = cur.parent
        if parent == cur:
            break
        try:
            if os.stat(parent).st_dev != base_dev:
                break
        except OSError:
            break
        res = _probe_segment_in_parent(parent, cur.name)
        if res is not None:
            return res
        cur = parent

    return None
