from __future__ import annotations

import ntpath
import os
import posixpath
import re
import stat
import sys
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from .claim_marker import format_worktree_refusal_message, inspect_linked_worktree

if sys.platform == "darwin":
    import fcntl
    _DARWIN_F_GETPATH = getattr(fcntl, "F_GETPATH", 50)
else:
    fcntl = None  # type: ignore[assignment]
    _DARWIN_F_GETPATH = 50

DELIVERY_SUBSTAGE_RE = re.compile(r"^3\.([1-9]\d*)\Z")
FIX_BATCH_RE = re.compile(r"^3\.修-B([1-9]\d*)\Z")
FIX_BATCH_CI_RE = re.compile(r"^3\.修-[Bb]([1-9]\d*)\Z")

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


def is_merge_unit(unit_id: str, *, case_insensitive: bool = False) -> bool:
    """5.2 B10 & I7: Delivery sub-stages (3.1..3.N) and fix batch units (3.修-B<k>) require baseline merge."""
    return is_delivery_substage(unit_id) or is_fix_batch_unit(unit_id) or (
        case_insensitive and bool(FIX_BATCH_CI_RE.match(unit_id))
    )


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
    if not norm or norm.rstrip("/") == "":
        return True
    if re.fullmatch(r"[A-Za-z]:/?", norm):
        return True
    if re.fullmatch(r"//[^/]+/[^/]+/?", norm):
        return True
    return False


def _split_normalized_path(norm: str) -> tuple[str, list[str]]:
    if norm.startswith("//"):
        return "//", [seg for seg in norm[2:].split("/") if seg]
    if norm.startswith("/"):
        return "/", [seg for seg in norm[1:].split("/") if seg]
    return "", [seg for seg in norm.split("/") if seg]


def _relative_path_segments(target: str, root: str, *, case_insensitive: bool) -> str | None:
    t_prefix, t_parts = _split_normalized_path(target)
    r_prefix, r_parts = _split_normalized_path(root)
    if t_prefix != r_prefix or len(t_parts) < len(r_parts):
        return None
    if case_insensitive:
        if any(tp.lower() != rp.lower() for tp, rp in zip(t_parts, r_parts)):
            return None
    elif t_parts[: len(r_parts)] != r_parts:
        return None
    return "/".join(t_parts[len(r_parts) :])


def _windows_parent_norm(norm_slash: str) -> str | None:
    if norm_slash.startswith("//"):
        parts = [p for p in norm_slash[2:].split("/") if p]
        if len(parts) <= 2:
            return None
        return "//" + "/".join(parts[:-1])
    if re.fullmatch(r"[A-Za-z]:/?", norm_slash):
        return None
    parts = [p for p in norm_slash.split("/") if p]
    if len(parts) <= 1:
        return None
    if len(parts) == 2:
        return parts[0] + "/"
    return "/".join(parts[:-1])


def _windows_fs_path_for_stat(norm_slash: str) -> str:
    win_path = norm_slash.replace("/", "\\")
    if len(win_path) >= 248:
        return to_windows_extended_path(win_path)
    return win_path


def _windows_is_physical_subtree(cwd_norm: str, root_norm: str) -> bool:
    try:
        root_st = os.lstat(_windows_fs_path_for_stat(root_norm))
    except OSError:
        return False

    cur: str | None = cwd_norm
    while cur is not None:
        try:
            cur_st = os.lstat(_windows_fs_path_for_stat(cur))
        except OSError:
            cur_st = None
        if cur_st is not None and os.path.samestat(cur_st, root_st):
            return True
        nxt = _windows_parent_norm(cur)
        if nxt == cur:
            break
        cur = nxt
    return False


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


def _darwin_f_getpath(probe: str, probe_parts: list[str]) -> list[str] | None:
    if fcntl is None or os.path.islink(probe):
        return None
    cloexec = getattr(os, "O_CLOEXEC", 0)
    rd_flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | cloexec
    try:
        fd = os.open(probe, rd_flags)
    except OSError:
        o_search = getattr(os, "O_SEARCH", 0)
        if not o_search:
            return None
        try:
            fd = os.open(probe, o_search | cloexec)
        except OSError:
            return None
    try:
        fd_st = os.fstat(fd)
        raw_buf = fcntl.fcntl(fd, _DARWIN_F_GETPATH, bytes(1024))
    except OSError:
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    got = os.fsdecode(raw_buf.split(b"\x00", 1)[0])
    if not got.startswith("/"):
        return None
    got_parts = [p for p in got.split("/") if p]
    if len(got_parts) != len(probe_parts):
        return None
    if not stat.S_ISDIR(fd_st.st_mode) and fd_st.st_nlink > 1:
        if [p.lower() for p in got_parts] != [p.lower() for p in probe_parts]:
            return None
    return got_parts


def canonicalize_posix_path(raw: str) -> str:
    """R5-P4: Expand realpath and on macOS align existing path segments to actual on-disk casing via Darwin F_GETPATH."""
    real = os.path.realpath(raw)
    if os.name == "nt":
        real = real.replace("\\", "/")
    if sys.platform != "darwin" or not real.startswith("/"):
        return real.rstrip("/") if real != "/" else "/"
    parts = [p for p in real.split("/") if p]
    if not parts:
        return "/"

    existing_len = len(parts)
    while existing_len > 0 and not os.path.lexists("/" + "/".join(parts[:existing_len])):
        existing_len -= 1
    existing = parts[:existing_len]
    tail = parts[existing_len:]

    for probe_len in range(existing_len, 0, -1):
        probe_parts = existing[:probe_len]
        got_parts = _darwin_f_getpath("/" + "/".join(probe_parts), probe_parts)
        if got_parts is not None:
            resolved = [*got_parts, *existing[probe_len:], *tail]
            return "/" + "/".join(resolved)

    return "/" + "/".join(parts)


def _expand_home_prefix(raw_path: str, env_map: Mapping[str, str], *, custom_env: bool) -> str:
    if custom_env and (raw_path == "~" or raw_path.startswith("~/") or raw_path.startswith("~\\")):
        home_override = env_map.get("HOME") or (env_map.get("USERPROFILE") if os.name == "nt" else None)
        if home_override:
            return home_override.rstrip("/\\") + raw_path[1:]
    return os.path.expanduser(raw_path)


def _resolve_userprofile_path(raw: str, env_map: Mapping[str, str]) -> tuple[str, str, bool] | None:
    """Resolve `%USERPROFILE%[/...]` using `USERPROFILE` env if present, else canonical logical form."""
    sub = _normalize_userprofile_subpath(raw)
    if sub is None:
        return None
    up_env = env_map.get("USERPROFILE")
    if up_env:
        base_win = normalize_windows_abs_path(up_env)
        if base_win is None:
            return None
        joined = f"{base_win.rstrip('/')}/{sub}" if sub else base_win
        norm_win = normalize_windows_abs_path(joined)
        return (norm_win, sub, True) if norm_win is not None else None
    logical = (f"%USERPROFILE%/{sub}" if sub else "%USERPROFILE%").rstrip("/")
    return logical, sub, False


def _finalize_rel(rel: str | None, *, is_win: bool, validate_segments: bool) -> tuple[str, bool] | None:
    if rel is None:
        return None
    if validate_segments and rel and not all(_is_valid_fs_segment(s) for s in rel.split("/")):
        return None
    return rel, is_win


def _resolve_non_root_path(path_str: str, *, is_win: bool) -> tuple[str, bool] | None:
    if is_win:
        norm_win = normalize_windows_abs_path(path_str)
        if norm_win is None or _is_bare_root_path(norm_win, is_windows=True):
            return None
        return norm_win, True
    if not path_str.startswith("/") or posixpath.normpath(path_str) in {"/", "//"}:
        return None
    norm_posix = canonicalize_posix_path(path_str).rstrip("/")
    if _is_bare_root_path(norm_posix, is_windows=False):
        return None
    return norm_posix, False


def _resolve_loop_home(env: Mapping[str, str] | None = None) -> tuple[str, bool] | None:
    custom_env = env is not None and env is not os.environ
    env_map: Mapping[str, str] = os.environ if env is None else env
    env_home = env_map.get("XXN_LOOP_HOME")
    if env_home is not None and env_home != "":
        if env_home != env_home.strip():
            return None
        if WIN_USERPROFILE_RE.match(env_home):
            up = _resolve_userprofile_path(env_home, env_map)
            if up is None:
                return None
            resolved_up, _, expanded = up
            if expanded and _is_bare_root_path(resolved_up, is_windows=True):
                return None
            return resolved_up, True
        if is_windows_style_path(env_home):
            return _resolve_non_root_path(env_home, is_win=True)
        if _WIN_DEVICE_PREFIX_RE.match(env_home):
            return None
        if env_home == "~" or env_home.startswith("~/"):
            expanded = _expand_home_prefix(env_home, env_map, custom_env=custom_env)
            return _resolve_non_root_path(expanded, is_win=is_windows_style_path(expanded))
        if env_home.startswith("/"):
            return _resolve_non_root_path(env_home, is_win=False)
        return None

    expanded = _expand_home_prefix("~/.xxn-loop", env_map, custom_env=custom_env)
    return _resolve_non_root_path(expanded, is_win=(os.name == "nt" or is_windows_style_path(expanded)))


def active_loop_home(env: Mapping[str, str] | None = None) -> str:
    """5.7 & 5.10 (rev 1154): Resolve active Loop root (`$XXN_LOOP_HOME` or default).
    Rejects relative paths, bare roots, bare drives, and device paths."""
    resolved = _resolve_loop_home(env=env)
    if resolved is None:
        env_map: Mapping[str, str] = os.environ if env is None else env
        raw = env_map.get("XXN_LOOP_HOME")
        raise ValueError(f"XXN_LOOP_HOME 必须为合法绝对路径（非根目录/设备路径），收到: {raw!r}")
    return resolved[0]


def default_workdir(
    issue: Mapping[str, Any],
    unit_id: str,
    attempt: int,
    repos: list[str] | None = None,
) -> str | dict[str, str]:
    """5.10 (rev 1154): <loop_home>/work/<主仓路径>-<号>/<单元目录名>#<attempt>/<参与仓路径>/
    where <仓路径> replaces every '/' with '+' and <单元目录名> replaces every ':' with '+'."""
    root = active_loop_home() if os.environ.get("XXN_LOOP_HOME") else "~/.xxn-loop"
    main_repo = issue["repo"]
    main_slug = encode_repo_path(main_repo)
    unit_dir = encode_unit_dir_segment(unit_id)
    num = issue["number"]
    repo_list = repos if repos and len(repos) > 1 else None
    if repo_list:
        return {
            r: f"{root}/work/{main_slug}-{num}/{unit_dir}#{attempt}/{encode_repo_path(r)}/"
            for r in repo_list
        }
    return f"{root}/work/{main_slug}-{num}/{unit_dir}#{attempt}/{main_slug}/"


def brief_legacy_workdir(
    issue: Mapping[str, Any],
    brief_rec: Mapping[str, Any],
) -> str | dict[str, str] | list[str]:
    recorded = brief_rec.get("workdir")
    if recorded is not None:
        return recorded
    raw_repos = brief_rec.get("repos")
    if isinstance(raw_repos, list) and len(raw_repos) == 1 and isinstance(raw_repos[0], str) and raw_repos[0].strip():
        only_repo = raw_repos[0].strip()
        if only_repo != issue["repo"]:
            root = active_loop_home() if os.environ.get("XXN_LOOP_HOME") else "~/.xxn-loop"
            main_slug = encode_repo_path(issue["repo"])
            unit_dir = encode_unit_dir_segment(str(brief_rec.get("stage") or ""))
            return f"{root}/work/{main_slug}-{issue['number']}/{unit_dir}#{int(brief_rec['attempt'])}/{encode_repo_path(only_repo)}/"
    return default_workdir(
        issue,
        str(brief_rec.get("stage") or ""),
        int(brief_rec["attempt"]),
        repos=raw_repos,
    )


def _extract_loop_rel_with_platform(
    workdir: str | None,
    *,
    allow_tilde_logical: bool = False,
    validate_segments: bool = True,
    resolved_root: tuple[str, bool] | None = None,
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
        rel_from_default = _relative_path_segments(sub, ".xxn-loop", case_insensitive=True)
        if allow_tilde_logical and rel_from_default is not None:
            return _finalize_rel(rel_from_default, is_win=True, validate_segments=validate_segments)

        active_root = resolved_root if resolved_root is not None else _resolve_loop_home()
        if active_root is None or not active_root[1]:
            return None
        root = active_root[0]
        up = _resolve_userprofile_path(workdir, os.environ)
        if up is None:
            return None
        resolved_up, _, expanded = up
        if expanded or root.lower().startswith("%userprofile%"):
            rel = _relative_path_segments(resolved_up, root, case_insensitive=True)
            return _finalize_rel(rel, is_win=True, validate_segments=validate_segments)
        if rel_from_default is not None and root.lower().endswith("/.xxn-loop"):
            return _finalize_rel(rel_from_default, is_win=True, validate_segments=validate_segments)
        return None

    # 2. Logical ~/.xxn-loop prefix (when allow_tilde_logical=True)
    raw_posix = workdir.replace("\\", "/").rstrip("/")
    if allow_tilde_logical and (raw_posix == "~/.xxn-loop" or raw_posix.startswith("~/.xxn-loop/")):
        rel = _relative_path_segments(posixpath.normpath(raw_posix), "~/.xxn-loop", case_insensitive=False)
        return _finalize_rel(rel, is_win=False, validate_segments=validate_segments)

    active_root = resolved_root if resolved_root is not None else _resolve_loop_home()
    if active_root is None:
        return None
    root, root_is_win = active_root

    # 3. Windows absolute path (drive, \\?\drive, UNC, \\?\UNC)
    if is_windows_style_path(workdir):
        if not root_is_win:
            return None
        norm_w = normalize_windows_abs_path(workdir)
        rel = _relative_path_segments(norm_w, root, case_insensitive=True) if norm_w is not None else None
        return _finalize_rel(rel, is_win=True, validate_segments=validate_segments)

    # 4. POSIX path (must be absolute '/' or '~/' expanding to absolute)
    if root_is_win:
        return None
    if workdir == "~" or workdir.startswith("~/"):
        expanded_p = os.path.expanduser(workdir)
    elif workdir.startswith("/"):
        expanded_p = workdir
    else:
        return None
    real_w = canonicalize_posix_path(expanded_p).rstrip("/")
    rel = _relative_path_segments(real_w, root, case_insensitive=False)
    if rel is None and sys.platform == "darwin":
        ci_rel = _relative_path_segments(real_w, root, case_insensitive=True)
        if ci_rel is not None:
            _, t_parts = _split_normalized_path(real_w)
            _, r_parts = _split_normalized_path(root)
            prefix_w = "/" + "/".join(t_parts[: len(r_parts)])
            try:
                if os.path.samestat(os.lstat(prefix_w), os.lstat(root)):
                    rel = ci_rel
            except OSError:
                pass
    return _finalize_rel(rel, is_win=False, validate_segments=validate_segments)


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


def workdir_matches_attempt(
    ctx: WorkdirContext,
    unit_id: str,
    attempt: int,
    *,
    issue_ref: str,
    repos: Collection[str] | None = None,
) -> bool:
    def matches(actual: str | None, expected: str) -> bool:
        if actual is None:
            return False
        return actual.lower() == expected.lower() if ctx.is_windows else actual == expected

    return (
        ctx.attempt == attempt
        and matches(ctx.unit_id, unit_id)
        and matches(ctx.issue_ref, issue_ref)
        and (repos is None or any(matches(ctx.part_repo, repo) for repo in repos))
    )


def parse_loop_workdir(workdir: str | None, *, allow_tilde_logical: bool = False) -> WorkdirContext | None:
    """Parse session role and unit context from working directory per 5.1 I5 & 5.10 (rev 1154):
    - <loop_home>/roles/搭档(/...) -> 搭档
    - <loop_home>/roles/调度(/...) -> 调度
    - <loop_home>/roles/巡检(/...) -> 巡检
    - <loop_home>/work/<主仓路径>-<号>/<unit_dir>#<attempt>/<参与仓路径>(/...)
      where <仓路径> replaces '/' with '+' and <unit_dir> replaces ':' with '+'.
    Anything outside Loop root, relative, or containing illegal segments returns None."""
    extracted = _extract_loop_rel_with_platform(workdir, allow_tilde_logical=allow_tilde_logical, validate_segments=True)
    if extracted is None:
        return None
    rel, is_win = extracted
    return _parse_rel_to_workdir_ctx(rel, is_win)


def classify_loop_workdir(workdir: str | None) -> WorkdirClassification:
    """Classify `workdir` into `outside_loop_home`, `in_loop_home_invalid_role`, or `valid_role`.
    Raises ValueError if `XXN_LOOP_HOME` itself is invalid."""
    resolved_root = _resolve_loop_home()
    if resolved_root is None:
        raw = os.environ.get("XXN_LOOP_HOME")
        raise ValueError(f"XXN_LOOP_HOME 必须为合法绝对路径（非根目录/设备路径），收到: {raw!r}")
    extracted = _extract_loop_rel_with_platform(
        workdir,
        allow_tilde_logical=False,
        validate_segments=False,
        resolved_root=resolved_root,
    )
    if extracted is None:
        return WorkdirClassification(state="outside_loop_home", context=None, rel_path=None, is_windows=False)
    rel, is_win = extracted
    if rel and all(_is_valid_fs_segment(s) for s in rel.split("/")):
        ctx = _parse_rel_to_workdir_ctx(rel, is_win)
        if ctx is not None:
            return WorkdirClassification(state="valid_role", context=ctx, rel_path=rel, is_windows=is_win)
    return WorkdirClassification(state="in_loop_home_invalid_role", context=None, rel_path=rel, is_windows=is_win)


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
        if _relative_path_segments(cwd_rel, w_rel, case_insensitive=bool(cwd_is_win or w_is_win)) is not None:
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
    *,
    cwd_ctx: WorkdirContext | None = None,
) -> tuple[bool, WorkdirContext | None, WorkdirContext | None, str]:
    """Verify `cwd` stays strictly within `session_root`'s subtree and matches its role/unit context.
    Tightens I5 boundaries only; never loosens when `cwd` is outside Loop home."""
    resolved_cwd_ctx = cwd_ctx if cwd_ctx is not None else parse_loop_workdir(cwd)
    if resolved_cwd_ctx is None:
        return (False, None, None, f"工作目录 {cwd!r} 不在 ~/.xxn-loop/ 合法角色（roles/搭档、roles/调度、roles/巡检）或单元（work/...）目录下，拒绝写入（I5）")
    if not _is_valid_abs_session_root_syntax(session_root):
        return (False, resolved_cwd_ctx, None, f"XXN_LOOP_SESSION_ROOT 必须为合法规范绝对路径且不能留空或含首尾空白，收到: {session_root!r}（I5）")
    root_ctx = parse_loop_workdir(session_root)
    if root_ctx is None:
        return (False, resolved_cwd_ctx, None, f"XXN_LOOP_SESSION_ROOT={session_root!r} 不在合法 Loop 角色或单元目录下，拒绝写入（I5）")

    ci = bool(resolved_cwd_ctx.is_windows or root_ctx.is_windows)
    if _relative_path_segments(resolved_cwd_ctx.rel_path, root_ctx.rel_path, case_insensitive=ci) is None:
        return (False, resolved_cwd_ctx, root_ctx, f"当前工作目录 {resolved_cwd_ctx.rel_path!r} 超出会话启动根目录 {root_ctx.rel_path!r} 子树范围，拒绝写入（I5）")
    if os.name == "nt" and resolved_cwd_ctx.is_windows and root_ctx.is_windows:
        cwd_norm = normalize_windows_abs_path(cwd)
        root_norm = normalize_windows_abs_path(session_root)
        if cwd_norm is None or root_norm is None or not _windows_is_physical_subtree(cwd_norm, root_norm):
            return (False, resolved_cwd_ctx, root_ctx, f"当前工作目录 {resolved_cwd_ctx.rel_path!r} 在物理文件系统上无法确认位于会话启动根目录 {root_ctx.rel_path!r} 子树内，拒绝写入（I5）")
    if resolved_cwd_ctx.role != root_ctx.role or resolved_cwd_ctx.attempt != root_ctx.attempt:
        return (False, resolved_cwd_ctx, root_ctx, f"当前工作目录角色/轮次（role={resolved_cwd_ctx.role!r}, attempt={resolved_cwd_ctx.attempt!r}）与会话启动根目录（role={root_ctx.role!r}, attempt={root_ctx.attempt!r}）不一致，拒绝写入（I5）")

    def _eq_opt(a: str | None, b: str | None) -> bool:
        if a is None and b is None:
            return True
        if a is None or b is None:
            return False
        return a.lower() == b.lower() if ci else a == b

    if (
        not _eq_opt(resolved_cwd_ctx.unit_id, root_ctx.unit_id)
        or not _eq_opt(resolved_cwd_ctx.issue_ref, root_ctx.issue_ref)
        or not _eq_opt(resolved_cwd_ctx.part_repo, root_ctx.part_repo)
    ):
        return (
            False,
            resolved_cwd_ctx,
            root_ctx,
            f"当前工作目录单元上下文（unit={resolved_cwd_ctx.unit_id!r}, issue={resolved_cwd_ctx.issue_ref!r}, repo={resolved_cwd_ctx.part_repo!r}）"
            f"与会话启动根目录（unit={root_ctx.unit_id!r}, issue={root_ctx.issue_ref!r}, repo={root_ctx.part_repo!r}）不一致，拒绝写入（I5）",
        )
    return True, resolved_cwd_ctx, root_ctx, ""


def is_cwd_within_exact_loop_home(
    cwd: str,
    scope_home: str,
    *,
    env: Mapping[str, str] | None = None,
    required_role: str | None = None,
) -> bool:
    """Verify `cwd` is inside exact `scope_home == active_loop_home(env)` (with NTFS physical check on Windows)."""
    if not isinstance(cwd, str) or not cwd or not _is_valid_abs_session_root_syntax(scope_home):
        return False
    if WIN_USERPROFILE_RE.match(cwd) or cwd == "~" or cwd.startswith("~/"):
        return False
    active = _resolve_loop_home(env=env)
    scope = _resolve_loop_home(env={"XXN_LOOP_HOME": scope_home})
    if active is None or scope is None or active[1] != scope[1]:
        return False
    active_norm, is_win = active
    scope_norm = scope[0]
    if (scope_norm.lower() != active_norm.lower()) if is_win else (scope_norm != active_norm):
        return False
    extracted = _extract_loop_rel_with_platform(
        cwd, allow_tilde_logical=False, validate_segments=True, resolved_root=scope
    )
    if extracted is None or not extracted[0]:
        return False
    if os.name == "nt" and is_win:
        cwd_norm = normalize_windows_abs_path(cwd)
        if not cwd_norm or not (
            _windows_is_physical_subtree(active_norm, scope_norm)
            and _windows_is_physical_subtree(scope_norm, active_norm)
            and _windows_is_physical_subtree(cwd_norm, scope_norm)
        ):
            return False
    if required_role is not None:
        ctx = _parse_rel_to_workdir_ctx(extracted[0], is_win)
        return ctx is not None and ctx.role == required_role
    return True


def require_partner_or_outside_permission(
    *,
    action_label: str,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    error_cls: type[Exception] = ValueError,
) -> Literal["搭档", "outside_loop_home"]:
    """Enforce double-layer `XXN_LOOP_SESSION_ROOT` + `cwd` lock allowing only `搭档` or terminals outside `<loop_home>`."""
    use_patched = env is not None and env is not os.environ
    prev_env = os.environ.copy() if use_patched else None
    if use_patched:
        assert env is not None
        os.environ.clear()
        os.environ.update(dict(env))
    try:
        env_map = os.environ
        eff_cwd = os.getcwd() if cwd is None else cwd

        if "XXN_LOOP_SESSION_ROOT" in env_map:
            if env_map.get("XXN_LOOP_HOME") == "":
                raise error_cls(f"已设置 XXN_LOOP_SESSION_ROOT 时，XXN_LOOP_HOME 不得为空字符串，禁止执行 {action_label}")
            try:
                active_loop_home()
            except ValueError as exc:
                raise error_cls(str(exc)) from exc
            raw_sr = env_map["XXN_LOOP_SESSION_ROOT"]
            if not _is_valid_abs_session_root_syntax(raw_sr):
                raise error_cls(
                    f"XXN_LOOP_SESSION_ROOT 语法非法（须为规范绝对路径且不含首尾空白），禁止执行 {action_label}：{raw_sr!r}"
                )
            sr_cls = classify_loop_workdir(raw_sr)
            if sr_cls.state != "outside_loop_home":
                if sr_cls.state != "valid_role" or sr_cls.context is None or sr_cls.context.role != "搭档":
                    role_label = sr_cls.context.role if sr_cls.context is not None else "未识别角色"
                    raise error_cls(
                        f"受管会话（{role_label}）禁止执行 {action_label}（即便已切换外部目录），仅搭档会话或 Loop 根目录外终端允许"
                    )
                cwd_cls = classify_loop_workdir(eff_cwd)
                if cwd_cls.state != "outside_loop_home":
                    if cwd_cls.state != "valid_role" or cwd_cls.context is None or cwd_cls.context.role != "搭档":
                        cwd_role = cwd_cls.context.role if cwd_cls.context is not None else "未识别角色"
                        raise error_cls(f"当前工作目录（{cwd_role}）不在搭档会话根目录下，禁止执行 {action_label}")
                    ok_sub, _, _, err_msg = is_path_within_session_root(eff_cwd, raw_sr, cwd_ctx=cwd_cls.context)
                    if not ok_sub:
                        raise error_cls(err_msg)
                else:
                    cwd_wt = inspect_linked_worktree(eff_cwd)
                    if cwd_wt.state != "not_linked_worktree":
                        raise error_cls(
                            format_worktree_refusal_message(cwd_wt, action_label=action_label, fallback_path=eff_cwd)
                        )
                return "搭档"
            sr_wt = inspect_linked_worktree(raw_sr)
            if sr_wt.state != "not_linked_worktree":
                raise error_cls(
                    format_worktree_refusal_message(sr_wt, action_label=action_label, fallback_path=raw_sr)
                )
        else:
            try:
                active_loop_home()
            except ValueError as exc:
                raise error_cls(str(exc)) from exc

        cwd_cls = classify_loop_workdir(eff_cwd)
        if cwd_cls.state == "outside_loop_home":
            cwd_wt = inspect_linked_worktree(eff_cwd)
            if cwd_wt.state != "not_linked_worktree":
                raise error_cls(
                    format_worktree_refusal_message(cwd_wt, action_label=action_label, fallback_path=eff_cwd)
                )
            return "outside_loop_home"
        if cwd_cls.state == "valid_role" and cwd_cls.context is not None and cwd_cls.context.role == "搭档":
            return "搭档"
        role_label = cwd_cls.context.role if cwd_cls.context is not None else "未识别角色"
        raise error_cls(f"{role_label}目录禁止执行 {action_label}，仅搭档会话或 Loop 根目录外终端允许")
    finally:
        if use_patched and prev_env is not None:
            os.environ.clear()
            os.environ.update(prev_env)
