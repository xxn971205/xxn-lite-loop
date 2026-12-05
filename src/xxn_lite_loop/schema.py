"""Schema validation, YAML frontmatter parsing, design check, workdir role inference, and loop:v1 codec."""

from __future__ import annotations

import hashlib
import json
import ntpath
import os
import posixpath
import re
import sys
from dataclasses import dataclass
from typing import Any

COMMON_FIELDS = {"v", "kind", "key", "by", "stage", "attempt", "refs", "at"}

VALID_BY = {
    "搭档",
    "调度",
    "阶段",
    "修复",
    "裁决",
    "巡检",
    "跟进",
    "复盘",
    "用户",
    "模拟用户",
    "偏好",
}

VALID_GATES = {"进入需求规划", "进入阶段交付", "进入环境验证", "进入上线准备"}
VALID_GATE_VALUES = {"停", "自动"}
VALID_CONFIRM_NODES = {"承接", "需求设计", "测试期望", "确认开工", "合并进基线", "合并主分支"}
VALID_CONFIRM_SWITCH_VALUES = {"开", "关"}
VALID_TIERS = {"直行", "定型", "实证"}
TIER_ORDER: dict[str, int] = {"直行": 1, "定型": 2, "实证": 3}
VALID_TRIAGE_VALUES = {"修", "改设计", "不修", "有争议"}
VALID_RULING_TRIAGE_VALUES = {"修", "不修", "改设计"}
VALID_FIX_VALUES = {"修好", "没修好"}
VALID_MERGE_REASONS = {
    "冲突",
    "CI 不过",
    "缺必需的 CI 结果",
    "找不到 PR",
    "评审仍有阻塞",
    "PR 状态被改",
    "其他",
}
DELIVERY_SUBSTAGE_RE = re.compile(r"^3\.([1-9]\d*)$")
FIX_BATCH_RE = re.compile(r"^3\.修-B([1-9]\d*)$")
FIX_BATCH_CI_RE = re.compile(r"^3\.修-[Bb]([1-9]\d*)$")
ENTRY_ASK_KEY_RE = re.compile(r"^ask:入口:([^:]+):p(\d+):r(\d+)$")
DOWNGRADE_ASK_KEY_RE = re.compile(r"^ask:降档:(直行|定型|实证):(\d+)$")
DESIGN_RECONFIRM_ASK_KEY_RE = re.compile(r"^ask:(需求设计|测试期望):(design:v\d+)$")
DESIGN_RECONFIRM_AUTO_KEY_RE = re.compile(r"^confirm:自动:(需求设计|测试期望):(design:v\d+)$")
MERGE_ASK_KEY_RE = re.compile(r"^ask:合并进基线:(.+#\d+):([0-9a-fA-F]{8}):([0-9a-fA-F]{8})$")
MERGE_AUTO_CONFIRM_KEY_RE = re.compile(r"^confirm:自动:合并进基线:(.+#\d+):([0-9a-fA-F]{8}):([0-9a-fA-F]{8})$")


def pr_token(pr_id: str) -> str:
    """R5-R6: 8-char SHA-256 token for PR identifier."""
    return hashlib.sha256(str(pr_id).encode("utf-8")).hexdigest()[:8]
PID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
ILLEGAL_FS_SEGMENT_CHARS = frozenset('<>:"|?*\\/')
WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:(?:[\\/]|$)")
WIN_EXT_DRIVE_RE = re.compile(r"^\\\\\?\\[A-Za-z]:(?:[\\/]|$)")
WIN_EXT_UNC_RE = re.compile(r"^\\\\\?\\UNC\\([^\\/]+)[\\/]([^\\/]+)(?:[\\/]|$)", re.IGNORECASE)
WIN_UNC_RE = re.compile(r"^(?:\\\\|//)(?![?.][\\/])([^\\/]+)[\\/]([^\\/]+)(?:[\\/]|$)")
WIN_USERPROFILE_RE = re.compile(r"^%USERPROFILE%(?:([\\/].*))?$", re.IGNORECASE)

KIND_SCHEMAS: dict[str, dict[str, set[str]]] = {
    "intake": {
        "required": {"owner", "source", "repos", "brought"},
        "optional": set(),
    },
    "design": {
        "required": {"version", "hash", "origin", "missing"},
        "optional": {"design_hash", "te_hash"},
    },
    "plan": {
        "required": {"version", "stages", "gates"},
        "optional": {
            "confirm",
            "retro",
            "prod_verify",
            "review_limit",
            "follow_group",
            "redo",
            "tier",
        },
    },
    "run": {
        "required": {"state"},
        "optional": set(),
    },
    "brief": {
        "required": {"title", "session", "done_when"},
        "optional": {"workdir", "problems", "branch"},
    },
    "receipt": {
        "required": {"status"},
        "optional": {
            "reason",
            "checks",
            "outputs",
            "result",
            "fixes",
            "question",
            "options",
            "after_confirm",
            "late",
        },
    },
    "review": {
        "required": {"round", "pass", "blocking"},
        "optional": set(),
    },
    "problem": {
        "required": {"pid", "triage", "state", "baseline"},
        "optional": {"repro"},
    },
    "ruling": {
        "required": {"outcome", "instructions"},
        "optional": {"triage", "recommendation", "late"},
    },
    "ask": {
        "required": {"topic"},
        "optional": {"options", "recommendation", "pr", "head"},
    },
    "confirm": {
        "required": set(),
        "optional": {"decision", "choice", "answer", "pr", "head", "reset"},
    },
    "follow": {
        "required": {"action", "group"},
        "optional": {"items", "cursor", "commitment"},
    },
    "patrol": {
        "required": {"finding", "target", "evidence"},
        "optional": set(),
    },
    "bell": {
        "required": {"to", "for"},
        "optional": set(),
    },
    "merge": {
        "required": {"unit", "pr", "reason"},
        "optional": set(),
    },
    "stopped": {
        "required": {"brief", "reason"},
        "optional": {"note"},
    },
    "void": {
        "required": {"comment", "reason"},
        "optional": set(),
    },
    "close": {
        "required": {"result", "reason"},
        "optional": {"at_stage"},
    },
    "ledger": {
        "required": set(),
        "optional": {"labels", "body_hash"},
    },
}

ENUM_RULES: dict[tuple[str, str], set[str]] = {
    ("intake", "source"): {"用户", "外部", "群跟进", "生产回流"},
    ("plan", "tier"): VALID_TIERS,
    ("run", "state"): {"on", "off"},
    ("brief", "session"): {"阶段", "修复", "裁决", "跟进", "复盘"},
    ("receipt", "status"): {"完成", "卡住", "待确认"},
    ("receipt", "reason"): {"卡住", "争议", "失败"},
    ("receipt", "result"): {"通过", "有问题"},
    ("receipt", "after_confirm"): {"继续", "完成"},
    ("problem", "triage"): VALID_TRIAGE_VALUES,
    ("problem", "state"): {"待修", "已修", "已复测", "关闭"},
    ("ruling", "outcome"): {"返工", "放行", "改计划", "问题分诊", "重开跟进", "超出授权"},
    ("confirm", "decision"): {"同意", "拒绝"},
    ("follow", "action"): {"开始", "停", "摘要", "新承诺"},
    ("patrol", "finding"): {"失联", "上下文过长", "轮数过多", "偏离", "对账不符"},
    ("merge", "reason"): VALID_MERGE_REASONS,
    ("close", "result"): {"完成", "暂停", "放弃"},
}

KIND_LABELS: dict[str, str] = {
    "intake": "需求登记",
    "design": "设计版本",
    "plan": "路线与阶段清单",
    "run": "状态切换",
    "brief": "简报",
    "receipt": "回执",
    "review": "评审一轮",
    "problem": "问题与分诊",
    "ruling": "裁决",
    "ask": "待您确认",
    "confirm": "您的确认",
    "follow": "群跟进",
    "patrol": "巡检发现",
    "bell": "门铃已敲",
    "merge": "合进基线失败",
    "stopped": "已结束会话",
    "void": "作废",
    "close": "收尾",
    "ledger": "台账",
}

AUTO_CLOSE_RE = re.compile(
    r"\b(?:close|closes|closed|fix|fixes|fixed|resolve|resolves|resolved)\s+(?:[\w.-]+/[\w.-]+)?#\d+",
    re.IGNORECASE,
)

LOOP_BLOCK_RE = re.compile(r"<!--\s*loop:v1\b(.*?)-->", re.DOTALL)


class ValidationError(ValueError):
    """Raised when a record violates 5.1/5.3/5.8 schema or constraints."""


@dataclass
class CorruptedRecord:
    comment_id: int
    url: str
    error: str


# ---------------------------------------------------------------------------
# Stage ID helpers & Role inference from working directory (5.1 I5 & 5.10)
# ---------------------------------------------------------------------------

def is_delivery_substage(unit_id: str) -> bool:
    return bool(DELIVERY_SUBSTAGE_RE.match(unit_id))


def is_fix_batch_unit(unit_id: str) -> bool:
    return bool(FIX_BATCH_RE.match(unit_id))


def is_valid_stage_id(stage_id: str) -> bool:
    return stage_id in {"1", "2", "3", "4", "5"} or is_delivery_substage(stage_id)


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


def is_valid_pid(pid: Any) -> bool:
    """5.1 (rev 1154): pid must match ^[A-Za-z0-9._-]+$, no leading/trailing dot, and not a Windows reserved device name."""
    if not isinstance(pid, str) or not PID_RE.match(pid):
        return False
    if pid.startswith(".") or pid.endswith("."):
        return False
    if _is_windows_reserved_name(pid):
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


def normalize_windows_abs_path(raw: str) -> str | None:
    """Normalize a Windows absolute path (drive, \\\\?\\drive, UNC, \\\\?\\UNC) to forward-slash form.
    On actual Windows (os.name == 'nt'), expands symlinks and NTFS junctions via os.path.realpath first.
    On macOS/Linux, performs pure-string normalization via ntpath.normpath."""
    if not raw:
        return None
    is_unc = bool(WIN_EXT_UNC_RE.match(raw) or WIN_UNC_RE.match(raw))
    is_drive = bool(WIN_EXT_DRIVE_RE.match(raw) or WIN_DRIVE_RE.match(raw))
    if not (is_unc or is_drive):
        return None
    cleaned = _strip_win_ext_prefix(raw)
    if is_unc:
        cleaned = cleaned.replace("/", "\\")
    if os.name == "nt":
        cleaned = _strip_win_ext_prefix(os.path.realpath(cleaned))
    norm = ntpath.normpath(cleaned).replace("\\", "/")
    if is_unc:
        if not WIN_UNC_RE.match(norm):
            return None
        return norm.rstrip("/")
    if not WIN_DRIVE_RE.match(norm):
        return None
    if re.fullmatch(r"[A-Za-z]:/", norm):
        return norm
    return norm.rstrip("/")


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
    Returns None if XXN_LOOP_HOME is set to an invalid/relative path (5.7 & 5.10 rev 1154)."""
    env_home = os.environ.get("XXN_LOOP_HOME")
    if env_home is not None and env_home != "":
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
                return (norm_joined, True) if norm_joined else None
            logical_root = f"%USERPROFILE%/{sub}" if sub else "%USERPROFILE%"
            return logical_root.rstrip("/"), True
        if is_windows_style_path(env_home):
            norm_win = normalize_windows_abs_path(env_home)
            return (norm_win, True) if norm_win else None
        if env_home == "~" or env_home.startswith("~/"):
            expanded = os.path.expanduser(env_home)
            if is_windows_style_path(expanded):
                norm_win = normalize_windows_abs_path(expanded)
                return (norm_win, True) if norm_win else None
            if not expanded.startswith("/"):
                return None
            return canonicalize_posix_path(expanded).rstrip("/"), False
        if env_home.startswith("/"):
            return canonicalize_posix_path(env_home).rstrip("/"), False
        # Relative XXN_LOOP_HOME is forbidden (5.7 rev 1154)
        return None

    expanded = os.path.expanduser("~/.xxn-loop")
    if os.name == "nt" or is_windows_style_path(expanded):
        norm_win = normalize_windows_abs_path(expanded)
        return (norm_win, True) if norm_win else None
    return canonicalize_posix_path(expanded).rstrip("/"), False


def active_loop_home() -> str:
    """5.7 & 5.10 (rev 1154): Resolve active Loop root (`$XXN_LOOP_HOME` or default).
    Rejects relative XXN_LOOP_HOME paths."""
    resolved = _resolve_loop_home()
    if resolved is None:
        raw = os.environ.get("XXN_LOOP_HOME")
        raise ValueError(f"XXN_LOOP_HOME 必须为合法绝对路径，收到: {raw!r}")
    return resolved[0]


def _extract_loop_rel_with_platform(
    workdir: str | None,
    *,
    allow_tilde_logical: bool = False,
) -> tuple[str, bool] | None:
    """Return (normalized_rel_path, is_windows) relative to active Loop root, or None if outside/invalid."""
    if not workdir:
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
            if rel_from_default and not all(_is_valid_fs_segment(s) for s in rel_from_default.split("/")):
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
                if rel and not all(_is_valid_fs_segment(s) for s in rel.split("/")):
                    return None
                return rel, True
            return None

        # Pure-string simulation on non-Windows without USERPROFILE env:
        # match %USERPROFILE%\.xxn-loop against Windows root ending with '/.xxn-loop' or '%USERPROFILE%/.xxn-loop'.
        root_low = root.lower()
        if in_default_loop and (root_low.endswith("/.xxn-loop") or root_low == "%userprofile%/.xxn-loop"):
            assert rel_from_default is not None
            if rel_from_default and not all(_is_valid_fs_segment(s) for s in rel_from_default.split("/")):
                return None
            return rel_from_default, True
        if root_low.startswith("%userprofile%"):
            w_logical = f"%USERPROFILE%/{sub}" if sub else "%USERPROFILE%"
            if w_logical.lower() == root_low:
                return "", True
            if w_logical.lower().startswith(root_low + "/"):
                rel = w_logical[len(root) + 1 :]
                if rel and not all(_is_valid_fs_segment(s) for s in rel.split("/")):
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
            if rel and not all(_is_valid_fs_segment(s) for s in rel.split("/")):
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
            if rel and not all(_is_valid_fs_segment(s) for s in rel.split("/")):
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
        # Reject relative paths
        return None
    real_w = canonicalize_posix_path(expanded).rstrip("/")
    if real_w == root:
        return "", False
    if real_w.startswith(root + "/"):
        rel = real_w[len(root) + 1 :]
        if rel and not all(_is_valid_fs_segment(s) for s in rel.split("/")):
            return None
        return rel, False
    return None


def extract_loop_rel_path(workdir: str | None, *, allow_tilde_logical: bool = False) -> str | None:
    """Return normalized path relative to Loop root (`$XXN_LOOP_HOME` or default),
    resolving realpath/Windows normalization BEFORE prefix comparison (5.1 I5 & 5.10 rev 1154).
    Returns None if `workdir` is NOT inside the Loop root or contains illegal segments."""
    res = _extract_loop_rel_with_platform(workdir, allow_tilde_logical=allow_tilde_logical)
    return res[0] if res is not None else None


def parse_loop_workdir(workdir: str | None) -> WorkdirContext | None:
    """Parse session role and unit context from working directory per 5.1 I5 & 5.10 (rev 1154):
    - <loop_home>/roles/搭档(/...) -> 搭档
    - <loop_home>/roles/调度(/...) -> 调度
    - <loop_home>/roles/巡检(/...) -> 巡检
    - <loop_home>/work/<主仓路径>-<号>/<unit_dir>#<attempt>/<参与仓路径>(/...)
      where <仓路径> replaces '/' with '+' and <unit_dir> replaces ':' with '+'.
    Anything outside Loop root, relative, or containing illegal segments returns None."""
    extracted = _extract_loop_rel_with_platform(workdir, allow_tilde_logical=False)
    if extracted is None:
        return None
    rel, is_win = extracted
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


def check_record_role_authorization(
    record: dict[str, Any],
    by_key: dict[str, dict[str, Any]] | None = None,
) -> str | None:
    """5.1 '谁能写' matrix & I5 check. Returns error message if unauthorized, else None."""
    kind = record.get("kind")
    by = record.get("by")
    stage = record.get("stage") or ""
    attempt = record.get("attempt")
    key = record.get("key") or ""
    refs = record.get("refs") or []

    if kind == "intake":
        if by != "搭档":
            return f"intake 只能由搭档写入，收到 by={by!r}"
    elif kind == "design":
        if by == "搭档":
            pass
        elif by == "阶段" and stage in {"1", "2"}:
            pass
        else:
            return f"design 只能由搭档或阶段 1/2 会话写入，收到 by={by!r}, stage={stage!r}"
    elif kind == "plan":
        if by != "搭档":
            return f"plan 只能由搭档写入，收到 by={by!r}"
    elif kind == "run":
        if by != "搭档":
            return f"run 只能由搭档写入，收到 by={by!r}"
    elif kind == "brief":
        if by != "调度":
            return f"brief 只能由调度写入，收到 by={by!r}"
    elif kind == "receipt":
        if by not in {"阶段", "修复", "复盘"}:
            return f"receipt 只能由阶段/修复/复盘会话写入，收到 by={by!r}"
        if not stage or unit_to_session_role(stage) != by:
            return f"receipt 角色 {by!r} 与单元 {stage!r} 不匹配"
    elif kind == "review":
        if by not in {"阶段", "修复"}:
            return f"review 只能由交付小阶段或修复会话写入，收到 by={by!r}"
        if not (is_delivery_substage(stage) or is_fix_batch_unit(stage)):
            return f"review 只能由交付小阶段或修复批次（3.修-B<k>）会话写入，收到 stage={stage!r}"
        if unit_to_session_role(stage) != by:
            return f"review 角色 {by!r} 与单元 {stage!r} 不匹配"
    elif kind == "problem":
        if by == "阶段" and stage == "4":
            pass
        elif by == "搭档":
            if record.get("triage") != "修" or record.get("state") != "待修":
                return f"搭档代记 problem 必须固定为 triage='修' 且 state='待修'，收到 triage={record.get('triage')!r}, state={record.get('state')!r}（R5-R9）"
        else:
            return f"problem 只能由阶段 4 会话随回执提交或搭档代记，收到 by={by!r}, stage={stage!r}"
    elif kind == "ruling":
        if by != "裁决" or not stage.startswith("裁决:"):
            return f"ruling 只能由裁决会话写入，收到 by={by!r}, stage={stage!r}"
    elif kind == "ask":
        if by == "调度":
            pass
        elif by == "搭档":
            if not (ENTRY_ASK_KEY_RE.match(key) or DOWNGRADE_ASK_KEY_RE.match(key)):
                return f"搭档只能用 loop reask 重问入口卡点或用 loop ask-downgrade 发起降档确认，收到 key={key!r}"
        else:
            return f"ask 不能由 {by!r} 写入（R5-S1：裁决会话禁止自写 ask，待您裁决统一由调度代记）"
    elif kind == "confirm":
        if by in {"用户", "模拟用户"}:
            pass
        elif by == "偏好":
            if not key.startswith("confirm:自动:") or record.get("decision") != "同意" or record.get("choice"):
                return f"by=偏好 只能用于自动通过确认，收到 key={key!r}"
        else:
            return f"confirm 的 by 只能是 用户/模拟用户/偏好，收到 by={by!r}"
    elif kind == "follow":
        action = record.get("action")
        if by == "搭档":
            if action not in {"开始", "停"}:
                return f"搭档只能写 follow 开始/停，收到 action={action!r}"
        elif by == "调度":
            if action != "停":
                return f"调度只能写收尾时的 follow 停，收到 action={action!r}"
        elif by == "跟进":
            if action not in {"摘要", "新承诺"}:
                return f"跟进会话只能写 follow 摘要/新承诺，收到 action={action!r}"
            if stage and stage != "跟进":
                return f"跟进会话写 follow 时 stage 必须为 '跟进'，收到 stage={stage!r}"
        else:
            return f"follow 不能由 {by!r} 写入"
    elif kind == "patrol":
        if by != "巡检":
            return f"patrol 只能由巡检写入，收到 by={by!r}"
    elif kind == "bell":
        if by != "调度":
            return f"bell 只能由调度写入，收到 by={by!r}"
    elif kind == "merge":
        if by != "调度":
            return f"merge 失败记录只能由调度经 loop merge 写入，收到 by={by!r}"
    elif kind == "stopped":
        if by != "调度":
            return f"stopped 只能由调度经 loop stop 写入，收到 by={by!r}"
        if not stage or attempt is None or isinstance(attempt, bool) or attempt < 1:
            return f"stopped 必须包含非空 stage 与正整数 attempt，收到 stage={stage!r}, attempt={attempt!r}"
        expected_brief = f"brief:{stage}#{attempt}"
        if record.get("brief") != expected_brief:
            return f"stopped.brief={record.get('brief')!r} 必须等于 {expected_brief!r}"
        if expected_brief not in refs:
            return f"stopped.refs 必须包含 {expected_brief!r}，收到 refs={refs!r}"
    elif kind == "void":
        if by != "搭档":
            return f"void 只能由搭档写入，收到 by={by!r}"
    elif kind == "close":
        if by not in {"搭档", "调度"}:
            return f"close 只能由搭档或调度写入，收到 by={by!r}"
    elif kind == "ledger":
        pass
    else:
        return f"未知记录类型 kind={kind!r}"

    # Unit session brief-ownership cross-check (5.1 剩余风险 & I5 & R5-S1)
    is_unit_record = (
        kind in {"receipt", "review", "ruling"}
        or (kind == "problem" and by == "阶段")
        or (kind == "design" and by == "阶段")
        or (kind == "follow" and by == "跟进")
    )
    if is_unit_record and stage and attempt is not None:
        own_brief_key = f"brief:{stage}#{attempt}"
        for rk in refs:
            if isinstance(rk, str) and rk.startswith("brief:") and rk != own_brief_key:
                return f"单元会话记录 {key!r} 引用了他人简报 {rk!r}（自身简报应为 {own_brief_key!r}）"
        if by_key is not None and own_brief_key in by_key:
            b_rec = by_key[own_brief_key]
            if b_rec.get("session") and b_rec.get("session") != by:
                return f"记录 {key!r} 的角色 {by!r} 与简报 {own_brief_key!r} 的 session={b_rec.get('session')!r} 不符"

    return None


# ---------------------------------------------------------------------------
# 5.8 Design Document 6 Required Sections Check
# ---------------------------------------------------------------------------

REQUIRED_DESIGN_SECTIONS = (
    "需求目标",
    "范围",
    "验收标准",
    "测试期望",
    "阶段拆分",
    "涉及仓库",
)


def parse_markdown_sections(content: str) -> dict[str, str]:
    """Split markdown by level-2 headings `## <name>` -> section body."""
    sections: dict[str, str] = {}
    current_name: str | None = None
    buf: list[str] = []
    for line in content.replace("\r\n", "\n").split("\n"):
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m:
            if current_name is not None:
                sections[current_name] = "\n".join(buf).strip()
            # Strip trailing parenthetical annotations like （可选）
            raw_title = re.sub(r"[（(].*?[）)]\s*$", "", m.group(1)).strip()
            current_name = raw_title
            buf = []
        else:
            if current_name is not None:
                buf.append(line)
    if current_name is not None:
        sections[current_name] = "\n".join(buf).strip()
    return sections


def check_design_sections(content: str) -> list[str]:
    """Check 5.8's 6 required sections and their minimum structural rules.
    Returns list of missing/invalid section names."""
    sections = parse_markdown_sections(content)
    missing: list[str] = []

    # 1. 需求目标: 非空
    goal = sections.get("需求目标", "").strip()
    if not goal:
        missing.append("需求目标")

    # 2. 范围: 分“做”和“不做”两个列表，“做”至少一条
    scope = sections.get("范围", "")
    do_match = re.search(r"^###\s+做\s*$(.*?)(?=^###\s+|\Z)", scope, re.MULTILINE | re.DOTALL)
    dont_match = re.search(r"^###\s+不做\s*$", scope, re.MULTILINE)
    do_items = (
        [ln for ln in do_match.group(1).splitlines() if re.match(r"^\s*[-*+]\s+\S+", ln)]
        if do_match
        else []
    )
    if not scope or not do_match or not dont_match or len(do_items) < 1:
        missing.append("范围")

    # 3. 验收标准: 每条编号 AC-n，编号不重复
    ac_sec = sections.get("验收标准", "")
    ac_ids = re.findall(r"\bAC-\d+\b", ac_sec)
    ac_valid = bool(ac_sec and ac_ids and len(ac_ids) == len(set(ac_ids)))
    if not ac_valid:
        missing.append("验收标准")

    # 4. 测试期望: 每条编号 TE-n，且每条 AC 至少有一条 TE 对应
    te_sec = sections.get("测试期望", "")
    te_ids = re.findall(r"\bTE-\d+\b", te_sec)
    te_ok = bool(te_sec and te_ids)
    if te_ok and ac_ids:
        for ac in set(ac_ids):
            if not re.search(rf"\b{re.escape(ac)}\b", te_sec):
                te_ok = False
                break
    if not te_ok:
        missing.append("测试期望")

    # 5. 阶段拆分: 每条编号 S-n，完成判定至少一条
    split_sec = sections.get("阶段拆分", "")
    s_ids = re.findall(r"\bS-\d+\b", split_sec)
    if not split_sec or not s_ids:
        missing.append("阶段拆分")

    # 6. 涉及仓库: 非空
    repos_sec = sections.get("涉及仓库", "").strip()
    if not repos_sec:
        missing.append("涉及仓库")

    return missing


def extract_test_expectations(content: str) -> str:
    """Extract the `## 测试期望` section for stage 4 brief (5.3 & 5.8)."""
    sections = parse_markdown_sections(content)
    return sections.get("测试期望", "").strip()


def _strip_test_expectations_section(content: str) -> str:
    """Return design markdown with the `## 测试期望` section removed (for R5-R11 design_hash)."""
    kept: list[str] = []
    in_te = False
    for line in content.replace("\r\n", "\n").split("\n"):
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m:
            raw_title = re.sub(r"[（(].*?[）)]\s*$", "", m.group(1)).strip()
            in_te = raw_title == "测试期望"
            if not in_te:
                kept.append(line)
        else:
            if not in_te:
                kept.append(line)
    return "\n".join(kept).strip()


def compute_design_hashes(content: str) -> tuple[str, str, str]:
    """R5-R11: Return (full_hash, design_hash, te_hash), each 12-char SHA-256 hex."""
    full_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]
    non_te = _strip_test_expectations_section(content)
    design_hash = hashlib.sha256(non_te.encode("utf-8")).hexdigest()[:12]
    te_sec = extract_test_expectations(content)
    te_hash = hashlib.sha256(te_sec.encode("utf-8")).hexdigest()[:12]
    return full_hash, design_hash, te_hash


# ---------------------------------------------------------------------------
# Minimal stdlib YAML subset parser for Markdown frontmatter
# ---------------------------------------------------------------------------

def _strip_comment(line: str) -> str:
    in_quote: str | None = None
    escaped = False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote:
            escaped = True
            continue
        if in_quote:
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == "#" and (i == 0 or line[i - 1].isspace()):
                return line[:i].rstrip()
    return line.rstrip()


def _split_top_level(text: str, sep: str = ",") -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_quote: str | None = None
    escaped = False
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_quote:
            buf.append(ch)
            escaped = True
            continue
        if in_quote:
            buf.append(ch)
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
            buf.append(ch)
        elif ch in "[{":
            depth += 1
            buf.append(ch)
        elif ch in "]}":
            depth -= 1
            buf.append(ch)
        elif ch == sep and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _find_colon(text: str) -> int:
    in_quote: str | None = None
    depth = 0
    escaped = False
    for i, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote:
            escaped = True
            continue
        if in_quote:
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == ":" and depth == 0:
            if i + 1 == len(text) or text[i + 1].isspace():
                return i
    return -1


def _parse_scalar_or_flow(val: str) -> Any:
    s = val.strip()
    if not s:
        return ""
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        if s.startswith('"'):
            return json.loads(s)
        return s[1:-1].replace("''", "'")
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar_or_flow(p) for p in _split_top_level(inner, ",")]
    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        if not inner:
            return {}
        out: dict[str, Any] = {}
        for item in _split_top_level(inner, ","):
            idx = _find_colon(item)
            if idx < 0:
                raise ValidationError(f"invalid inline mapping entry: {item!r}")
            k = _parse_scalar_or_flow(item[:idx].strip())
            v = _parse_scalar_or_flow(item[idx + 1 :].strip())
            out[str(k)] = v
        return out
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "~"):
        return None
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    return s


def _parse_yaml_block(lines: list[tuple[int, str]], idx: int, base_indent: int) -> tuple[Any, int]:
    if idx >= len(lines):
        return {}, idx
    indent, content = lines[idx]
    if content.startswith("- ") or content == "-":
        arr: list[Any] = []
        while idx < len(lines):
            cur_indent, cur_text = lines[idx]
            if cur_indent < base_indent:
                break
            if cur_indent != base_indent or not (cur_text.startswith("- ") or cur_text == "-"):
                break
            rest = cur_text[2:].strip() if cur_text.startswith("- ") else ""
            idx += 1
            if not rest:
                if idx < len(lines) and lines[idx][0] > cur_indent:
                    child, idx = _parse_yaml_block(lines, idx, lines[idx][0])
                    arr.append(child)
                else:
                    arr.append(None)
            else:
                colon = _find_colon(rest)
                if colon >= 0 and not rest.startswith("{") and not rest.startswith("["):
                    item_dict: dict[str, Any] = {}
                    k = str(_parse_scalar_or_flow(rest[:colon].strip()))
                    v_str = rest[colon + 1 :].strip()
                    if v_str:
                        item_dict[k] = _parse_scalar_or_flow(v_str)
                    elif idx < len(lines) and lines[idx][0] > cur_indent + 1:
                        item_dict[k], idx = _parse_yaml_block(lines, idx, lines[idx][0])
                    else:
                        item_dict[k] = None
                    if idx < len(lines) and lines[idx][0] > cur_indent:
                        sub_indent = lines[idx][0]
                        sub_map, idx = _parse_yaml_block(lines, idx, sub_indent)
                        if isinstance(sub_map, dict):
                            item_dict.update(sub_map)
                    arr.append(item_dict)
                else:
                    arr.append(_parse_scalar_or_flow(rest))
        return arr, idx

    mapping: dict[str, Any] = {}
    while idx < len(lines):
        cur_indent, cur_text = lines[idx]
        if cur_indent < base_indent:
            break
        if cur_indent > base_indent:
            raise ValidationError(f"unexpected indentation in YAML: {cur_text!r}")
        if cur_text.startswith("- "):
            break
        colon = _find_colon(cur_text)
        if colon < 0:
            raise ValidationError(f"expected 'key: value' in YAML: {cur_text!r}")
        key = str(_parse_scalar_or_flow(cur_text[:colon].strip()))
        val_str = cur_text[colon + 1 :].strip()
        idx += 1
        if val_str:
            mapping[key] = _parse_scalar_or_flow(val_str)
        elif idx < len(lines) and lines[idx][0] > cur_indent:
            child, idx = _parse_yaml_block(lines, idx, lines[idx][0])
            mapping[key] = child
        else:
            mapping[key] = ""
    return mapping, idx


def parse_markdown_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse Markdown with optional leading --- YAML --- frontmatter."""
    normalized = text.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return {}, normalized.strip()
    end_idx = normalized.find("\n---", 4)
    if end_idx < 0:
        raise ValidationError("unclosed YAML frontmatter (missing closing ---)")
    yaml_text = normalized[4:end_idx]
    body_start = end_idx + 4
    if body_start < len(normalized) and normalized[body_start] == "\n":
        body_start += 1
    body = normalized[body_start:].strip()

    stripped_lines: list[tuple[int, str]] = []
    for raw in yaml_text.split("\n"):
        cleaned = _strip_comment(raw)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped_lines.append((indent, cleaned.lstrip(" ")))

    if not stripped_lines:
        return {}, body
    parsed, _ = _parse_yaml_block(stripped_lines, 0, stripped_lines[0][0])
    if not isinstance(parsed, dict):
        raise ValidationError("YAML frontmatter must be a mapping")
    return parsed, body


# ---------------------------------------------------------------------------
# Validation (5.1 & 5.3)
# ---------------------------------------------------------------------------

def _check_auto_close_keywords(record: dict[str, Any], body: str) -> None:
    if AUTO_CLOSE_RE.search(body or ""):
        raise ValidationError("正文包含自动关单关键词（Close/Fix/Resolve #<num>），请改用 Loop: <主仓>#<号>")
    for item in record.get("outputs") or []:
        if isinstance(item, str) and AUTO_CLOSE_RE.search(item):
            raise ValidationError("outputs 包含自动关单关键词（Close/Fix/Resolve #<num>），已拒绝")


def validate_record(record: dict[str, Any], body: str = "") -> dict[str, Any]:
    """Validate a record payload strictly against 5.1 / 5.3 rules."""
    kind = record.get("kind")
    if kind not in KIND_SCHEMAS:
        raise ValidationError(f"未知的记录类型 kind={kind!r}")

    if record.get("v") != 1:
        raise ValidationError(f"不支持的版本 v={record.get('v')!r}")

    key = record.get("key")
    if not isinstance(key, str) or not key.strip():
        raise ValidationError("缺少必填公共字段 key")

    by = record.get("by")
    if by not in VALID_BY:
        raise ValidationError(f"非法的公共字段 by={by!r}，允许值：{sorted(VALID_BY)}")

    stage = record.get("stage", "")
    if not isinstance(stage, str):
        raise ValidationError(f"stage 必须为字符串，收到 {stage!r}")
    if stage and ("/" in stage or "+" in stage):
        raise ValidationError(f"逻辑单元 ID（stage）禁止包含 '/' 或 '+'，收到 {stage!r}")

    attempt = record.get("attempt")
    if attempt is not None and (not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 0):
        raise ValidationError(f"attempt 必须为非负整数，收到 {attempt!r}")

    refs = record.get("refs", [])
    if not isinstance(refs, list) or not all(isinstance(r, str) for r in refs):
        raise ValidationError("refs 必须为字符串列表")

    schema = KIND_SCHEMAS[kind]
    allowed_fields = COMMON_FIELDS | schema["required"] | schema["optional"]
    unknown = set(record.keys()) - allowed_fields
    if unknown:
        raise ValidationError(f"kind={kind} 包含定稿未定义的未知字段：{sorted(unknown)}")

    missing = [
        f
        for f in sorted(schema["required"])
        if f not in record or record[f] is None or (record[f] == "" and f != "missing")
    ]
    if missing:
        raise ValidationError(f"kind={kind} 缺少必填字段：{missing}")

    # Enum checks
    for (ekind, efield), valid_vals in ENUM_RULES.items():
        if kind == ekind and efield in record and record[efield] is not None:
            if record[efield] not in valid_vals:
                raise ValidationError(
                    f"kind={kind} 字段 {efield}={record[efield]!r} 非法，允许值：{sorted(valid_vals)}"
                )

    # Kind-specific deep checks
    if kind == "confirm":
        if by not in {"用户", "模拟用户", "偏好"}:
            raise ValidationError(f"confirm 记录的 by 必须为 '用户'、'模拟用户' 或 '偏好'，收到 {by!r}")
        if not record.get("decision") and not record.get("choice"):
            raise ValidationError("confirm 记录必须填写 decision（同意/拒绝）或 choice（ask 选项）")
        if by == "偏好":
            if record.get("decision") != "同意" or record.get("choice"):
                raise ValidationError("by=偏好 的自动确认记录必须固定为 decision=同意 且不能填 choice")
        is_merge_confirm = key.startswith("confirm:ask:合并进基线:") or key.startswith("confirm:自动:合并进基线:")
        if is_merge_confirm and record.get("decision") == "同意":
            if not isinstance(record.get("pr"), str) or not record["pr"].strip():
                raise ValidationError("合并进基线的确认记录（含自动通过）必须绑定 pr（R4-I2/R5-R6）")
            if not isinstance(record.get("head"), str) or len(record["head"].strip()) < 8:
                raise ValidationError("合并进基线的确认记录（含自动通过）必须绑定 head SHA（至少 8 位）（R4-I2/R5-R6）")
        if "reset" in record and record["reset"] is not None:
            if not isinstance(record["reset"], bool):
                raise ValidationError("confirm.reset 必须为布尔值（R5-R8）")

    elif kind == "plan":
        stages = record["stages"]
        if not isinstance(stages, list) or not stages:
            raise ValidationError("plan.stages 必须为非空列表")
        seen_ids: set[str] = set()
        delivery_nums: list[int] = []
        has_placeholder_3 = False
        for s in stages:
            if not isinstance(s, dict):
                raise ValidationError("plan.stages 元素必须为对象")
            for req in ("id", "name", "task", "done_when"):
                if req not in s:
                    raise ValidationError(f"plan.stages 项缺少字段 {req}")
            sid = str(s["id"])
            if sid == "6":
                raise ValidationError("plan.stages 不能含 6（复盘由 retro 开关决定，收尾后才注入）")
            if not is_valid_stage_id(sid):
                raise ValidationError(f"plan.stages[].id={sid!r} 非法，只能是 1、2、3、3.1…3.N、4、5")
            if sid in seen_ids:
                raise ValidationError(f"plan.stages 包含重复阶段 id={sid!r}")
            seen_ids.add(sid)
            if sid == "3":
                has_placeholder_3 = True
            else:
                m_sub = DELIVERY_SUBSTAGE_RE.match(sid)
                if m_sub:
                    delivery_nums.append(int(m_sub.group(1)))
            if not isinstance(s["done_when"], list):
                raise ValidationError("plan.stages[].done_when 必须为列表")
        if has_placeholder_3 and delivery_nums:
            raise ValidationError("plan.stages 中占位 3 不能和 3.k 同时出现")
        if delivery_nums:
            expected_nums = list(range(1, len(delivery_nums) + 1))
            if delivery_nums != expected_nums:
                raise ValidationError(
                    f"plan.stages 交付小阶段必须从 3.1 起连续编号，不能跳号（收到 {[f'3.{n}' for n in delivery_nums]}）"
                )
        gates = record["gates"]
        if not isinstance(gates, dict):
            raise ValidationError("plan.gates 必须为对象")
        unknown_gates = set(gates.keys()) - VALID_GATES
        if unknown_gates:
            raise ValidationError(f"plan.gates 包含未知卡点：{sorted(unknown_gates)}")
        for gk, gv in gates.items():
            if gv not in VALID_GATE_VALUES:
                raise ValidationError(f"plan.gates[{gk}]={gv!r} 非法，应为 停 或 自动")
        if "confirm" in record and record["confirm"] is not None:
            confirm_cfg = record["confirm"]
            if not isinstance(confirm_cfg, dict):
                raise ValidationError("plan.confirm 必须为对象")
            unknown_nodes = set(confirm_cfg.keys()) - VALID_CONFIRM_NODES
            if unknown_nodes:
                raise ValidationError(f"plan.confirm 包含未知确认节点：{sorted(unknown_nodes)}")
            for ck, cv in confirm_cfg.items():
                if cv not in VALID_CONFIRM_SWITCH_VALUES:
                    raise ValidationError(f"plan.confirm[{ck}]={cv!r} 非法，应为 开 或 关")
            if confirm_cfg.get("合并主分支") == "关":
                raise ValidationError("plan.confirm.合并主分支 不能为关（第 8 条：合并主分支由人执行）")
        for bfield in ("retro", "prod_verify"):
            if bfield in record and record[bfield] is not None:
                if not isinstance(record[bfield], bool):
                    raise ValidationError(f"plan.{bfield} 必须为布尔值")
        if "review_limit" in record and record["review_limit"] is not None:
            if (
                not isinstance(record["review_limit"], int)
                or isinstance(record["review_limit"], bool)
                or record["review_limit"] < 1
            ):
                raise ValidationError("plan.review_limit 必须为正整数")
        if "redo" in record and record["redo"] is not None:
            if not isinstance(record["redo"], list) or not all(isinstance(x, str) for x in record["redo"]):
                raise ValidationError("plan.redo 必须为阶段 id 字符串列表")

    elif kind == "brief":
        dw = record["done_when"]
        if not isinstance(dw, list) or not dw:
            raise ValidationError("brief.done_when 必须为非空列表")
        wd = record.get("workdir")
        if wd is not None and not isinstance(wd, (str, dict, list)):
            raise ValidationError("brief.workdir 必须为字符串、列表或跨仓映射")
        probs = record.get("problems")
        if probs is not None:
            if not isinstance(probs, list) or not probs or not all(isinstance(p, str) and p.strip() for p in probs):
                raise ValidationError("brief.problems 必须为非空问题 pid 字符串列表")
        if is_fix_batch_unit(stage) and not probs:
            raise ValidationError("修复批次（3.修-B<k>）简报必须包含冻结的问题清单 problems（R4-S2）")

    elif kind == "receipt":
        if "late" in record and record["late"] is not None:
            if not isinstance(record["late"], bool):
                raise ValidationError("receipt.late 必须为布尔值（P-1）")
        status = record["status"]
        checks = record.get("checks")
        if checks is not None:
            if not isinstance(checks, list):
                raise ValidationError("receipt.checks 必须为列表")
            for idx, chk in enumerate(checks):
                if not isinstance(chk, dict):
                    raise ValidationError(f"receipt.checks[{idx}] 必须为对象")
                if set(chk.keys()) - {"id", "ok", "evidence"}:
                    raise ValidationError(f"receipt.checks[{idx}] 包含未知字段")
                if "id" not in chk or "ok" not in chk or "evidence" not in chk:
                    raise ValidationError(f"receipt.checks[{idx}] 缺少 id/ok/evidence")
                if not isinstance(chk["ok"], bool):
                    raise ValidationError(f"receipt.checks[{idx}].ok 必须为布尔值")

        fixes = record.get("fixes")
        if is_fix_batch_unit(stage):
            if not isinstance(fixes, dict) or not fixes:
                raise ValidationError("修复批次（3.修-B<k>）回执必填 fixes（清单里每个问题写 修好/没修好）（5.1/5.3 R4）")
            for pid, fv in fixes.items():
                if not isinstance(pid, str) or not pid.strip() or fv not in VALID_FIX_VALUES:
                    raise ValidationError(
                        f"receipt.fixes[{pid!r}]={fv!r} 非法，修复结果只能是 {sorted(VALID_FIX_VALUES)}"
                    )
            if status == "完成" or (status == "待确认" and record.get("after_confirm") == "完成"):
                if not any(v == "修好" for v in fixes.values()):
                    raise ValidationError("修复批次交完成至少要修好一个问题，一个都没修好请交卡住（reason: 失败）（5.1/5.3 R4）")
        else:
            if fixes is not None:
                raise ValidationError("fixes 字段只能在修复批次（3.修-B<k>）回执中填写")

        if status == "完成":
            if not checks:
                raise ValidationError("status=完成 时必须提供 checks 且全部 ok=true")
            failed = [c["id"] for c in checks if c["ok"] is not True]
            if failed:
                raise ValidationError(
                    f"status=完成 时存在 ok=false 的检查项 {failed}，不能自放行，请改成 status=卡住"
                )
            for forbidden in ("reason", "question", "options", "after_confirm"):
                if record.get(forbidden):
                    raise ValidationError(f"status=完成 时不能填写 {forbidden}")
            if stage == "4":
                if record.get("result") not in {"通过", "有问题"}:
                    raise ValidationError("环境验证（阶段 4）完成回执必须填写 result（通过/有问题）")
            else:
                if record.get("result"):
                    raise ValidationError("result 字段只能在环境验证（阶段 4）填写")

        elif status == "卡住":
            if not record.get("reason"):
                raise ValidationError("status=卡住 时必须填写 reason（卡住/争议/失败）")
            if not (body or "").strip():
                raise ValidationError("status=卡住 时正文必须写明尝试过什么")
            for forbidden in ("question", "options", "after_confirm"):
                if record.get(forbidden):
                    raise ValidationError(f"status=卡住 时不能填写 {forbidden}")

        elif status == "待确认":
            if not record.get("question"):
                raise ValidationError("status=待确认 时必须填写 question")
            opts = record.get("options")
            if not isinstance(opts, list) or not opts or not all(isinstance(o, str) and o for o in opts):
                raise ValidationError("status=待确认 时必须填写非空字符串列表 options")
            if not record.get("after_confirm"):
                raise ValidationError("status=待确认 时必须填写 after_confirm（继续/完成）")
            if record.get("reason"):
                raise ValidationError("status=待确认 时不能填写 reason")
            if record.get("after_confirm") == "完成":
                if not checks:
                    raise ValidationError("status=待确认 且 after_confirm=完成 时必须提供 checks 且全部 ok=true")
                failed = [c["id"] for c in checks if c["ok"] is not True]
                if failed:
                    raise ValidationError(
                        f"status=待确认 且 after_confirm=完成 时存在 ok=false 的检查项 {failed}，不能自放行，请改成 status=卡住"
                    )
                if stage == "4":
                    if record.get("result") not in {"通过", "有问题"}:
                        raise ValidationError("环境验证（阶段 4）交待确认且 after_confirm=完成 时必须填写 result（通过/有问题）")
                else:
                    if record.get("result"):
                        raise ValidationError("result 字段只能在环境验证（阶段 4）填写")

    elif kind == "problem":
        pid = record.get("pid")
        if not is_valid_pid(pid):
            raise ValidationError(
                f"problem.pid={pid!r} 非法：必须匹配 ^[A-Za-z0-9._-]+$，禁止首尾句点、保留字符及 Windows 保留设备名（5.1 rev 1154）"
            )

    elif kind == "ruling":
        if "late" in record and record["late"] is not None:
            if not isinstance(record["late"], bool):
                raise ValidationError("ruling.late 必须为布尔值（P-1）")
        if record["outcome"] == "问题分诊":
            triage = record.get("triage")
            if not isinstance(triage, dict) or not triage:
                raise ValidationError("ruling outcome=问题分诊 时必须提供 triage 映射")
            for pid, tv in triage.items():
                if tv not in VALID_RULING_TRIAGE_VALUES:
                    raise ValidationError(
                        f"ruling.triage[{pid}]={tv!r} 非法，问题分诊只能是 {sorted(VALID_RULING_TRIAGE_VALUES)}"
                    )

    elif kind == "merge":
        if not isinstance(record["unit"], str) or not record["unit"].strip():
            raise ValidationError("merge.unit 必须为非空字符串")
        if attempt is None or attempt < 1:
            raise ValidationError("merge.attempt 必须为正整数")
        if not isinstance(record["pr"], str) or not record["pr"].strip():
            raise ValidationError("merge.pr 必须为非空字符串")

    elif kind == "stopped":
        if not stage or attempt is None or isinstance(attempt, bool) or attempt < 1:
            raise ValidationError("stopped 必须提供非空 stage 和正整数 attempt")
        expected_brief = f"brief:{stage}#{attempt}"
        if record.get("brief") != expected_brief:
            raise ValidationError(f"stopped.brief={record.get('brief')!r} 必须等于 {expected_brief!r}")
        reason = record.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ValidationError("stopped.reason 必须为非空字符串")
        note = record.get("note")
        if note is not None and not isinstance(note, str):
            raise ValidationError("stopped.note 必须为字符串")

    elif kind == "ask":
        opts = record.get("options")
        if opts is not None:
            if not isinstance(opts, list) or not all(isinstance(o, str) and o for o in opts):
                raise ValidationError("ask.options 必须为字符串列表")

    elif kind == "bell":
        if not isinstance(record["to"], str) or not record["to"].strip():
            raise ValidationError("bell.to 必须为非空字符串")
        if not isinstance(record["for"], str) or not record["for"].strip():
            raise ValidationError("bell.for 必须为非空字符串")

    elif kind == "void":
        cid = record["comment"]
        if not isinstance(cid, int) or isinstance(cid, bool) or cid < 1:
            raise ValidationError("void.comment 必须为正整数评论 ID")
        if not isinstance(record["reason"], str) or not record["reason"].strip():
            raise ValidationError("void.reason 必须为非空字符串")

    elif kind == "review":
        if not isinstance(record["round"], int) or isinstance(record["round"], bool) or record["round"] < 1:
            raise ValidationError("review.round 必须为正整数")
        if not isinstance(record["pass"], bool):
            raise ValidationError("review.pass 必须为布尔值")
        if not isinstance(record["blocking"], int) or isinstance(record["blocking"], bool) or record["blocking"] < 0:
            raise ValidationError("review.blocking 必须为非负整数")
        if record["pass"] is True and record["blocking"] > 0:
            raise ValidationError("review.pass 为 true 时 blocking 必须为 0（R5-S1）")

    elif kind == "intake":
        if not isinstance(record["repos"], list) or not record["repos"]:
            raise ValidationError("intake.repos 必须为非空列表")

    role_err = check_record_role_authorization(record)
    if role_err:
        raise ValidationError(role_err)

    _check_auto_close_keywords(record, body)
    return record


def validate_confirm_against_ask(record: dict[str, Any], target_ask: dict[str, Any] | None) -> None:
    """5.1 confirm validation:
    - decision（同意 / 拒绝）：ask 没有 options 时必填
    - choice：ask 有 options 时必填，且必须是其中一项
    - by=偏好 时固定为 decision=同意
    """
    if record.get("by") == "偏好":
        if record.get("decision") != "同意" or record.get("choice"):
            raise ValidationError("by=偏好 时固定为 decision=同意")
        return
    if target_ask is None:
        return
    opts = target_ask.get("options") or []
    if opts:
        choice = record.get("choice")
        if not choice:
            raise ValidationError(f"ask({target_ask['key']}) 有 options={opts}，confirm 必须填写 choice")
        if choice not in opts:
            raise ValidationError(f"confirm.choice={choice!r} 不在 ask({target_ask['key']}) 的 options={opts} 中")
        if record.get("decision"):
            raise ValidationError(f"ask({target_ask['key']}) 有 options，confirm 应填 choice 而非 decision")
    else:
        decision = record.get("decision")
        if decision not in {"同意", "拒绝"}:
            raise ValidationError(f"ask({target_ask['key']}) 没有 options，confirm 必须填写 decision（同意/拒绝）")
        if record.get("choice"):
            raise ValidationError(f"ask({target_ask['key']}) 没有 options，confirm 应填 decision 而非 choice")


def validate_receipt_against_context(
    record: dict[str, Any],
    brief: dict[str, Any] | None,
    pending_problems: list[dict[str, Any]],
    *,
    latest_review: dict[str, Any] | None = None,
    review_limit_hit: bool = False,
) -> None:
    """5.1 & 5.3 contextual checks on receipt:
    - checks 必须覆盖简报里的全部完成判定，缺一条就拒绝。
    - 阶段 4 交“完成”且 result=有问题 时，至少要有一个待处理的问题记录（待修、有争议或改设计）。
    - 修复批次回执 fixes 必须覆盖简报 problems 清单中的全部问题（R4-S2）。
    - 这次 attempt 最新一轮评审还有阻塞项（或已达评审上限未通过）时，拒收“完成”（R4-N5）。
    """
    if brief is not None:
        dw = brief.get("done_when") or []
        expected_ids: list[str] = []
        for idx, item in enumerate(dw):
            if isinstance(item, dict) and item.get("id"):
                expected_ids.append(str(item["id"]))
            else:
                expected_ids.append(f"C{idx + 1}")
        if expected_ids:
            checks = record.get("checks") or []
            present = {c["id"] for c in checks if isinstance(c, dict) and "id" in c}
            missing = [cid for cid in expected_ids if cid not in present]
            if missing:
                raise ValidationError(f"receipt.checks 缺少简报完成判定：{missing}（简报要求 {expected_ids}）")

        if is_fix_batch_unit(record.get("stage") or ""):
            batch_probs = brief.get("problems") or []
            if batch_probs:
                fixes = record.get("fixes") or {}
                missing_pids = [p for p in batch_probs if p not in fixes]
                extra_pids = [p for p in fixes if p not in batch_probs]
                if missing_pids:
                    raise ValidationError(f"修复批次 receipt.fixes 缺少本批清单中的问题：{missing_pids}（清单：{batch_probs}）")
                if extra_pids:
                    raise ValidationError(f"修复批次 receipt.fixes 包含不在本批清单中的问题：{extra_pids}（清单：{batch_probs}）")

    is_completing = record.get("status") == "完成" or (
        record.get("status") == "待确认" and record.get("after_confirm") == "完成"
    )
    if review_limit_hit and record.get("status") in {"完成", "待确认"}:
        raise ValidationError(
            f"本次 attempt 评审已达或超过上限，拒收 status={record.get('status')!r} 回执，仅允许提交 status='卡住'（R5-R3/P-6）"
        )
    if is_completing:
        if latest_review is not None:
            if int(latest_review.get("blocking", 0)) > 0 or not latest_review.get("pass"):
                raise ValidationError(
                    f"本次 attempt 最新一轮评审（r{latest_review.get('round')}）仍有阻塞项或未通过，拒收「完成」回执（5.1/5.3 R4-N5）"
                )

    if record.get("stage") == "4" and is_completing:
        if record.get("result") == "有问题" and not pending_problems:
            raise ValidationError("阶段 4 交完成（含待确认 after_confirm=完成）且 result=有问题 时，至少要有一个待处理的问题记录（待修、有争议或改设计）")
        if record.get("result") == "通过" and pending_problems:
            pids = [
                (p.pid if hasattr(p, "pid") else str(p.get("pid", "?")))
                for p in pending_problems
            ]
            raise ValidationError(
                f"阶段 4 有效问题台账中仍有未结待处理问题 {pids}，拒收 result=通过（R5-R4）"
            )


# ---------------------------------------------------------------------------
# Comment encoding / decoding
# ---------------------------------------------------------------------------

def render_record_comment(issue_title: str, record: dict[str, Any], body: str) -> str:
    kind = record["kind"]
    kind_cn = KIND_LABELS.get(kind, kind)
    stage = record.get("stage") or ""
    suffix_parts: list[str] = []
    if stage:
        suffix_parts.append(stage)
    if kind == "receipt":
        st = record["status"]
        if st == "卡住" and record.get("reason"):
            st = f"卡住（{record['reason']}）"
        elif st == "完成" and record.get("result"):
            st = f"完成（{record['result']}）"
        suffix_parts.append(st)
    elif kind == "ruling":
        suffix_parts.append(record["outcome"])
    elif kind == "ask":
        suffix_parts.append(record["topic"])
    elif kind == "run":
        suffix_parts.append("开工" if record["state"] == "on" else "停")
    elif kind == "close":
        suffix_parts.append(record["result"])
    elif kind == "patrol":
        suffix_parts.append(record["finding"])
    elif kind == "problem":
        suffix_parts.append(f"{record['pid']} {record['triage']}/{record['state']}")
    elif kind == "bell":
        suffix_parts.append(f"敲 {record['to']}")
    elif kind == "merge":
        suffix_parts.append(f"失败（{record['reason']}）")
    elif kind == "stopped":
        suffix_parts.append(record["brief"])
    elif kind == "void":
        suffix_parts.append(f"作废评论 #{record['comment']}")
    elif kind == "confirm":
        label = record.get("choice") or record.get("decision") or ""
        if label:
            suffix_parts.append(label)

    head = f"**【Loop】{kind_cn} · {issue_title}"
    if suffix_parts:
        head += " · " + " · ".join(suffix_parts)
    head += "**"

    payload_json = json.dumps(record, ensure_ascii=False, separators=(",", ":")).replace("-->", r"--\u003e")
    parts = [head]
    if body.strip():
        parts.append(body.strip())
    parts.append(f"<!-- loop:v1\n{payload_json}\n-->")
    return "\n\n".join(parts)


def parse_comment_record(comment: dict[str, Any]) -> dict[str, Any] | CorruptedRecord | None:
    """Extract loop:v1 JSON from a comment.
    Returns None if not a loop comment, CorruptedRecord if malformed."""
    body = comment.get("body", "")
    m = LOOP_BLOCK_RE.search(body)
    if not m:
        return None
    raw_json = m.group(1).strip()
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        return CorruptedRecord(
            comment_id=comment.get("id", -1),
            url=comment.get("url", ""),
            error=f"invalid JSON in loop:v1 block: {exc}",
        )
    if not isinstance(data, dict) or data.get("v") != 1 or not data.get("kind") or not data.get("key"):
        return CorruptedRecord(
            comment_id=comment.get("id", -1),
            url=comment.get("url", ""),
            error="loop:v1 payload missing required v/kind/key",
        )
    return data
