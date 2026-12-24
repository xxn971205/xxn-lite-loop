"""Low-level Git linked-worktree detection and `<gitdir>/xxn-loop.json` claim marker reader (stdlib only)."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

__all__ = [
    "MARKER_FILENAME",
    "VALID_MARKER_MODES",
    "VALID_MARKER_ROLES",
    "ClaimMarker",
    "WorktreeInspection",
    "format_worktree_refusal_message",
    "inspect_linked_worktree",
    "main_checkout_hint",
    "parse_claim_marker_file",
]

MARKER_FILENAME = "xxn-loop.json"
VALID_MARKER_ROLES: frozenset[str] = frozenset({"阶段", "修复", "裁决", "复盘", "跟进"})
VALID_MARKER_MODES: frozenset[str] = frozenset({"worktree"})

_ISSUE_REF_RE = re.compile(r"^[^\s:#]+#[1-9]\d*$")
_CLAIM_KEY_RE = re.compile(r"^claim:(.+)#([1-9]\d*):([1-9]\d*)$")
_FIX_BATCH_UNIT_RE = re.compile(r"^3\.修-B([1-9]\d*)$")
_WIN_ABS_PATH_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\|//[^/]+/[^/]+)")
_WIN_USERPROFILE_RE = re.compile(r"^%USERPROFILE%(?:$|[\\/])", re.IGNORECASE)


def _expected_role_for_unit(unit_id: str) -> str:
    if _FIX_BATCH_UNIT_RE.match(unit_id):
        return "修复"
    if unit_id.startswith("裁决:"):
        return "裁决"
    if unit_id == "跟进":
        return "跟进"
    if unit_id == "6":
        return "复盘"
    return "阶段"


@dataclass(frozen=True)
class ClaimMarker:
    v: int
    claim_id: str
    issue_ref: str
    brief_key: str
    unit_id: str
    attempt: int
    role: str
    repo: str
    git_dir: str
    worktree_root: str
    main_checkout: str | None
    marker_path: str
    seq: int
    mode: str = "worktree"
    parent_claim: str | None = None


@dataclass(frozen=True)
class WorktreeInspection:
    state: Literal[
        "not_linked_worktree",
        "unclaimed_linked_worktree",
        "claimed_worktree",
        "corrupt_claim_marker",
    ]
    worktree_root: str | None = None
    git_dir: str | None = None
    common_dir: str | None = None
    main_checkout: str | None = None
    marker: ClaimMarker | None = None
    marker_path: str | None = None
    error: str | None = None


def _strip_issue_prefix(value: str, issue_ref: str) -> str:
    prefix = f"{issue_ref}:"
    return value[len(prefix) :] if value.startswith(prefix) else value


def _resolve_existing_start_dir(raw_path: str) -> Path | None:
    if os.name != "nt" and (_WIN_ABS_PATH_RE.match(raw_path) or _WIN_USERPROFILE_RE.match(raw_path)):
        return None
    expanded = os.path.expanduser(raw_path)
    if not expanded:
        return None
    try:
        candidate = Path(expanded)
        if not candidate.is_absolute():
            candidate = Path(os.path.abspath(expanded))
    except (OSError, ValueError):
        return None

    probe = candidate
    while not probe.exists():
        parent = probe.parent
        if parent == probe:
            return None
        probe = parent
    try:
        resolved = Path(os.path.realpath(probe))
    except OSError:
        return None
    return resolved.parent if resolved.is_file() else resolved


def _parse_gitdir_pointer(dot_git: Path) -> Path | None:
    if not dot_git.is_file():
        return None
    try:
        raw = dot_git.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    first_line = raw.splitlines()[0].lstrip("\ufeff").strip() if raw.splitlines() else ""
    if not first_line.startswith("gitdir:"):
        return None
    target = first_line[len("gitdir:") :].strip()
    if not target:
        return None
    target_path = Path(target)
    if not target_path.is_absolute():
        target_path = dot_git.parent / target_path
    try:
        return Path(os.path.realpath(target_path))
    except OSError:
        return None


def _parse_git_config_value(raw_val: str) -> str:
    """Decode a Git config value (handling quoted segments, escapes `\"`/`\\`/`\n`/`\t`/`\b`, and unquoted comments)."""
    out: list[str] = []
    in_quotes = False
    i = 0
    s = raw_val.strip()
    n = len(s)
    escapes = {'"': '"', "\\": "\\", "n": "\n", "t": "\t", "b": "\b"}
    while i < n:
        ch = s[i]
        if ch == "\\":
            if i + 1 < n:
                nxt = s[i + 1]
                if nxt in escapes:
                    out.append(escapes[nxt])
                    i += 2
                    continue
            out.append(ch)
            i += 1
        elif ch == '"':
            in_quotes = not in_quotes
            i += 1
        elif not in_quotes and ch in ("#", ";"):
            break
        else:
            out.append(ch)
            i += 1
    return "".join(out).rstrip() if not in_quotes else "".join(out)


def _inspect_common_dir_config(common_dir: Path, *, strict: bool = False) -> tuple[str | None, bool]:
    """Inspect `<common_dir>/config` `[core]` for `worktree` and `bare` before falling back to `.git` parent."""
    config_file = common_dir / "config"
    if not strict and not config_file.is_file():
        return None, False
    try:
        lines = config_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        if strict:
            raise
        return None, False
    in_core = False
    is_bare = False
    worktree_val: str | None = None
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        if stripped.startswith("[") and "]" in stripped:
            header = stripped[1 : stripped.index("]")].strip()
            in_core = header.lower() == "core"
            continue
        if not in_core or "=" not in stripped:
            continue
        key, raw_val = stripped.split("=", 1)
        key_low = key.strip().lower()
        val = _parse_git_config_value(raw_val)
        if key_low == "bare":
            is_bare = val.lower() in {"true", "yes", "on", "1"}
        elif key_low == "worktree" and val:
            worktree_val = val
    if is_bare:
        return None, True
    if not worktree_val:
        return None, False
    wt_path = Path(worktree_val)
    if not wt_path.is_absolute():
        wt_path = common_dir / wt_path
    try:
        resolved = Path(os.path.realpath(wt_path))
    except OSError:
        return None, False
    if resolved == common_dir:
        return None, False
    return str(resolved), False


def _resolve_common_and_main(git_dir: Path) -> tuple[Path, str | None] | None:
    """D2.1: Linked worktree criterion is existence of `<gitdir>/commondir`.

    Precedence for `main_checkout` (ruling #7630176066 item 4):
    1. Read `<common_dir>/config` first: recognize `bare = true` (no main checkout) and `core.worktree`.
    2. Only when neither `bare = true` nor `core.worktree` is set and `common_dir.name.lower() == ".git"`
       fall back to `common_dir.parent`. Without `core.worktree`, this follows Git's own `worktree list`
       semantics so a separate Git dir named `.git` with `core.worktree` or a bare repo named `.git`
       never reports the wrong parent directory.
    """
    commondir_file = git_dir / "commondir"
    if not commondir_file.is_file():
        return None
    try:
        raw = commondir_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    if not raw:
        return None
    common_target = Path(raw)
    if not common_target.is_absolute():
        common_target = git_dir / common_target
    try:
        common_dir = Path(os.path.realpath(common_target))
    except OSError:
        return None
    core_worktree, is_bare = _inspect_common_dir_config(common_dir)
    if is_bare:
        main_checkout: str | None = None
    elif core_worktree is not None:
        main_checkout = core_worktree
    elif common_dir.name.lower() == ".git":
        main_checkout = str(common_dir.parent)
    else:
        main_checkout = None
    return common_dir, main_checkout


def _validate_marker_payload(
    data: Any,
    *,
    git_dir: Path,
    worktree_root: Path,
    main_checkout: str | None,
    marker_path: Path,
) -> tuple[ClaimMarker | None, str | None]:
    if not isinstance(data, dict):
        return None, "认领标记 JSON 根节点必须为对象"
    if "gen" in data:
        return None, "认领标记包含已废弃字段 gen"
    if type(data.get("v")) is not int or data["v"] != 1:
        return None, f"认领标记版本非法: {data.get('v')!r}"

    issue_ref = data.get("issue_ref")
    if not isinstance(issue_ref, str) or not _ISSUE_REF_RE.fullmatch(issue_ref):
        return None, f"认领标记 issue_ref 非法: {issue_ref!r}"

    unit_id = data.get("unit_id")
    if not isinstance(unit_id, str) or not unit_id or unit_id != unit_id.strip():
        return None, f"认领标记 unit_id 非法: {unit_id!r}"

    attempt = data.get("attempt")
    if type(attempt) is not int or attempt < 1:
        return None, f"认领标记 attempt 非法: {attempt!r}"

    role = data.get("role")
    if not isinstance(role, str) or role not in VALID_MARKER_ROLES:
        return None, f"认领标记 role 非法: {role!r}"
    expected_role = _expected_role_for_unit(unit_id)
    if role != expected_role:
        return None, f"认领标记 role ({role!r}) 与 unit_id ({unit_id!r}) 预期角色 ({expected_role!r}) 不一致"

    repo = data.get("repo")
    repo_clean = repo.strip() if isinstance(repo, str) else ""
    repo_parts = repo_clean.split("/") if repo_clean else []
    if (
        not isinstance(repo, str)
        or not repo_clean
        or repo != repo_clean
        or len(repo_parts) < 2
        or any(not part or part in {".", ".."} for part in repo_parts)
    ):
        return None, f"认领标记 repo 非法: {repo!r}"

    claim_id = data.get("claim_id")
    if not isinstance(claim_id, str) or not claim_id.strip():
        return None, f"认领标记 claim_id 非法: {claim_id!r}"
    if ":" in claim_id and "#" in claim_id.split(":", 1)[0] and not claim_id.startswith(f"{issue_ref}:"):
        return None, f"认领标记 claim_id 与 issue_ref 不一致: {claim_id!r}"
    local_claim_id = _strip_issue_prefix(claim_id, issue_ref)
    claim_match = _CLAIM_KEY_RE.fullmatch(local_claim_id)
    if not claim_match:
        return None, f"认领标记 claim_id 格式非法: {claim_id!r}"
    claim_unit, claim_att_s, claim_seq_s = claim_match.groups()
    claim_att, claim_seq = int(claim_att_s), int(claim_seq_s)
    if claim_unit != unit_id or claim_att != attempt:
        return None, f"认领标记 claim_id ({local_claim_id}) 与 unit_id/attempt ({unit_id}#{attempt}) 不一致"

    raw_seq = data.get("seq")
    if raw_seq is not None and (type(raw_seq) is not int or raw_seq != claim_seq):
        return None, f"认领标记 seq ({raw_seq!r}) 与 claim_id 序号 ({claim_seq}) 不一致"

    brief_key = data.get("brief_key")
    if not isinstance(brief_key, str) or not brief_key.strip():
        return None, f"认领标记 brief_key 非法: {brief_key!r}"
    if ":" in brief_key and "#" in brief_key.split(":", 1)[0] and not brief_key.startswith(f"{issue_ref}:"):
        return None, f"认领标记 brief_key 与 issue_ref 不一致: {brief_key!r}"
    expected_local_brief = f"brief:{unit_id}#{attempt}"
    if _strip_issue_prefix(brief_key, issue_ref) != expected_local_brief:
        return None, f"认领标记 brief_key ({brief_key!r}) 与预期 {expected_local_brief!r} 不一致"

    mode = data.get("mode", "worktree")
    if not isinstance(mode, str) or mode not in VALID_MARKER_MODES:
        return None, f"认领标记 mode 非法: {mode!r}"

    parent_claim = data.get("parent_claim")
    if parent_claim is not None:
        if not isinstance(parent_claim, str) or not parent_claim or parent_claim != parent_claim.strip():
            return None, f"认领标记 parent_claim 非法: {parent_claim!r}"
        if ":" in parent_claim and "#" in parent_claim.split(":", 1)[0] and not parent_claim.startswith(f"{issue_ref}:"):
            return None, f"认领标记 parent_claim 与 issue_ref 不一致: {parent_claim!r}"
        local_parent = _strip_issue_prefix(parent_claim, issue_ref)
        parent_match = _CLAIM_KEY_RE.fullmatch(local_parent)
        if not parent_match:
            return None, f"认领标记 parent_claim 格式非法: {parent_claim!r}"
        p_unit, p_att_s, p_seq_s = parent_match.groups()
        p_att, p_seq = int(p_att_s), int(p_seq_s)
        if p_unit != unit_id or p_att != attempt:
            return None, f"认领标记 parent_claim ({local_parent}) 与当前单元 ({unit_id}#{attempt}) 不一致"
        if p_seq >= claim_seq:
            return None, f"认领标记 parent_claim ({local_parent}) 序号必须小于当前认领序号 ({claim_seq})"

    return (
        ClaimMarker(
            v=1,
            claim_id=claim_id,
            issue_ref=issue_ref,
            brief_key=brief_key,
            unit_id=unit_id,
            attempt=attempt,
            role=role,
            repo=repo_clean,
            git_dir=str(git_dir),
            worktree_root=str(worktree_root),
            main_checkout=main_checkout,
            marker_path=str(marker_path),
            seq=claim_seq,
            mode=mode,
            parent_claim=parent_claim,
        ),
        None,
    )


def parse_claim_marker_file(
    marker_path: Path,
    *,
    git_dir: Path,
    worktree_root: Path,
    main_checkout: str | None,
) -> tuple[ClaimMarker | None, str | None]:
    """Read and strictly validate `<gitdir>/xxn-loop.json`; any defect returns `(None, reason)` fail-closed."""
    if marker_path.is_symlink():
        return None, f"认领标记禁止为符号链接: {marker_path}"
    if not marker_path.is_file():
        return None, f"认领标记不是普通文件: {marker_path}"
    try:
        raw_text = marker_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return None, f"无法读取认领标记 {marker_path}: {exc}"
    try:
        parsed = json.loads(raw_text)
    except ValueError as exc:
        return None, f"认领标记 JSON 解析失败 ({marker_path}): {exc}"
    return _validate_marker_payload(
        parsed,
        git_dir=git_dir,
        worktree_root=worktree_root,
        main_checkout=main_checkout,
        marker_path=marker_path,
    )


def inspect_linked_worktree(path: str | os.PathLike[str] | None) -> WorktreeInspection:
    """Inspect `path` and all ancestors for linked worktrees (`<gitdir>/commondir`) and claim markers.

    Per ruling D2.1:
    - Only `.git` files whose resolved `<gitdir>/commondir` exists count as linked worktrees
      (submodules and `--separate-git-dir` lack `commondir` and are not misclassified).
    - Every ancestor up to filesystem root is checked; the nearest claim marker wins.
    - Corrupt/unreadable/symlink markers fail closed as `corrupt_claim_marker`.
    """
    if path is None:
        return WorktreeInspection(state="not_linked_worktree")
    raw = os.fspath(path)
    if not isinstance(raw, str) or not raw.strip():
        return WorktreeInspection(state="not_linked_worktree")

    start_dir = _resolve_existing_start_dir(raw)
    if start_dir is None:
        return WorktreeInspection(state="not_linked_worktree")

    nearest_unclaimed: WorktreeInspection | None = None
    for cur in (start_dir, *start_dir.parents):
        dot_git = cur / ".git"
        if not dot_git.is_file():
            continue
        git_dir = _parse_gitdir_pointer(dot_git)
        if git_dir is None:
            continue
        resolved = _resolve_common_and_main(git_dir)
        if resolved is None:
            continue
        common_dir, main_checkout = resolved
        marker_path = git_dir / MARKER_FILENAME
        if marker_path.exists() or marker_path.is_symlink():
            marker, err = parse_claim_marker_file(
                marker_path,
                git_dir=git_dir,
                worktree_root=cur,
                main_checkout=main_checkout,
            )
            if marker is not None:
                return WorktreeInspection(
                    state="claimed_worktree",
                    worktree_root=str(cur),
                    git_dir=str(git_dir),
                    common_dir=str(common_dir),
                    main_checkout=main_checkout,
                    marker=marker,
                    marker_path=str(marker_path),
                )
            return WorktreeInspection(
                state="corrupt_claim_marker",
                worktree_root=str(cur),
                git_dir=str(git_dir),
                common_dir=str(common_dir),
                main_checkout=main_checkout,
                marker=None,
                marker_path=str(marker_path),
                error=err or f"认领标记无效: {marker_path}",
            )
        if nearest_unclaimed is None:
            nearest_unclaimed = WorktreeInspection(
                state="unclaimed_linked_worktree",
                worktree_root=str(cur),
                git_dir=str(git_dir),
                common_dir=str(common_dir),
                main_checkout=main_checkout,
            )

    if nearest_unclaimed is not None:
        return nearest_unclaimed
    return WorktreeInspection(state="not_linked_worktree")


def main_checkout_hint(main_checkout: str | None) -> str:
    """Return the main-checkout redirection hint for claimed-worktree role refusals."""
    if main_checkout:
        return f"请切回主检出目录 {main_checkout} 或搭档/调度角色目录"
    return "无法从独立或裸 Git 数据目录确定主检出路径，请手动切回仓库主检出目录或搭档/调度角色目录"


def format_worktree_refusal_message(
    insp: WorktreeInspection,
    *,
    action_label: str,
    fallback_path: str = "",
) -> str:
    """Format an actionable Chinese refusal message; always include `main_checkout` when known per D2.4."""
    wt_root = insp.worktree_root or fallback_path
    if insp.state == "corrupt_claim_marker":
        detail = insp.error or insp.marker_path or MARKER_FILENAME
        main_hint = (
            f"；请排查标记或在主检出目录 {insp.main_checkout} 执行管理操作"
            if insp.main_checkout
            else "；无法从独立或裸 Git 数据目录确定主检出路径，请排查标记并手动切回仓库主检出目录执行管理操作"
        )
        return f"当前目录存在损坏的认领标记（{detail}），fail-closed 拒绝执行 {action_label}{main_hint}（I5）"
    if insp.state == "claimed_worktree" and insp.marker is not None:
        m = insp.marker
        main_hint = main_checkout_hint(insp.main_checkout)
        return f"已认领的单元 worktree（角色={m.role}，认领={m.claim_id}，目录={wt_root}）禁止执行 {action_label}；{main_hint}（I5）"
    main_hint = (
        f"请切回主检出目录 {insp.main_checkout} 后重试"
        if insp.main_checkout
        else "无法从独立或裸 Git 数据目录确定主检出路径，请手动切回对应仓库主检出目录后重试"
    )
    return f"当前目录位于未认领的 Git linked worktree（{wt_root}），禁止执行 {action_label}；{main_hint}（I5）"
