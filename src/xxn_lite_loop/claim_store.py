"""Local claim index (`<loop_home>/claims/*.json`), `<gitdir>/xxn-loop.json` marker persistence,
EPERM Stage-A writability probes, and claim seq high-water helpers."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from .claim_marker import MARKER_FILENAME, inspect_linked_worktree, parse_claim_marker_file
from .design_validate import ValidationError
from .file_locks import atomic_write_json, resolve_compat_fallback_dir
from .forge import now_iso
from .schema_core import CLAIM_KEY_RE, parse_comment_record
from .write_log import (
    WriteLogStore,
    canonicalize_issue_ref,
    content_digest,
    issue_lock_path,
    iter_issue_entries,
    resolve_loop_storage_dir,
)

__all__ = [
    "CLAIMS_DIRNAME",
    "build_claim_index_payload",
    "build_claim_marker_payload",
    "claim_index_path",
    "claims_dir",
    "list_unreleased_claim_issue_refs",
    "compute_claim_high_water_seq",
    "find_claim_indices_for_brief",
    "find_brief_snapshot",
    "find_claim_indices_for_issue",
    "find_local_light_claims_for_issue_and_dir",
    "format_eperm_guidance",
    "is_claim_logged_in_entries",
    "is_claim_marker_owned_by",
    "is_permission_oserror",
    "load_claim_index",
    "parse_local_claim_key",
    "probe_claim_stage_a_writable",
    "probe_dir_writable",
    "purge_claim_indices_for_issue",
    "release_claim_local",
    "write_claim_index",
    "write_claim_marker",
]

CLAIMS_DIRNAME = "claims"


def is_permission_oserror(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError):
        if exc.errno in (errno.EPERM, errno.EACCES, errno.EROFS):
            return True
        if getattr(exc, "winerror", None) in (5, 19):
            return True
    return False


def format_eperm_guidance(path: Path | str, purpose: str, exc: BaseException) -> str:
    return (
        f"目录或文件不可写（{purpose}：{path}，原因：{exc}）。"
        "常见于沙箱只读限制或目录权限不足；请检查 XXN_LOOP_HOME / 目标 Git 目录写权限，"
        "或放开对应目录写入权限后重试"
    )


def _storage_dir(*, fallback_dir: Path | None = None, write_log: WriteLogStore | None = None, forge: Any | None = None) -> Path:
    wl_path = getattr(write_log, "path", None)
    if isinstance(wl_path, Path):
        return wl_path.parent
    fb = resolve_compat_fallback_dir(fallback_dir, forge=forge, write_log=write_log)
    return resolve_loop_storage_dir(fallback_dir=fb)


def claims_dir(
    *,
    fallback_dir: Path | None = None,
    write_log: WriteLogStore | None = None,
    forge: Any | None = None,
) -> Path:
    return _storage_dir(fallback_dir=fallback_dir, write_log=write_log, forge=forge) / CLAIMS_DIRNAME


def claim_index_path(
    issue_ref: str,
    local_claim_id: str,
    *,
    fallback_dir: Path | None = None,
    write_log: WriteLogStore | None = None,
    forge: Any | None = None,
) -> Path:
    canon = canonicalize_issue_ref(issue_ref).lower()
    raw_key = f"{canon}:{local_claim_id.strip()}"
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:24]
    return claims_dir(fallback_dir=fallback_dir, write_log=write_log, forge=forge) / f"{digest}.json"


def probe_dir_writable(dir_path: Path, *, purpose: str) -> None:
    """Verify `dir_path` can be created and accepts atomic temp-file writes; translate EPERM to Chinese ValidationError."""
    p = Path(dir_path)
    try:
        p.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".xxn-loop-probe.", suffix=".tmp", dir=str(p))
        try:
            os.close(fd)
        finally:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    except OSError as exc:
        if is_permission_oserror(exc):
            raise ValidationError(format_eperm_guidance(p, purpose, exc)) from exc
        raise ValidationError(f"预检目录可写性失败（{purpose}：{p}）：{exc}") from exc


def probe_claim_stage_a_writable(
    *,
    issue_ref: str,
    mode: str,
    git_dir: Path | None = None,
    write_log: WriteLogStore | None = None,
    fallback_dir: Path | None = None,
    forge: Any | None = None,
    check_write_log: bool = True,
) -> None:
    """Stage-A pre-write writability probe covering locks, write-log, claims index, and worktree gitdir."""
    fb = resolve_compat_fallback_dir(fallback_dir, forge=forge, write_log=write_log)
    lock_dir = issue_lock_path(issue_ref, fallback_dir=fb).parent
    probe_dir_writable(lock_dir, purpose="需求锁目录")
    probe_dir_writable(
        claims_dir(fallback_dir=fallback_dir, write_log=write_log, forge=forge),
        purpose="本机认领索引目录",
    )
    if check_write_log and write_log is not None:
        wl_target = getattr(write_log, "path", None)
        try:
            write_log.verify_writable()
        except OSError as exc:
            target_label = wl_target if wl_target is not None else "write-log.jsonl"
            if is_permission_oserror(exc):
                raise ValidationError(format_eperm_guidance(target_label, "本机写入日志", exc)) from exc
            raise ValidationError(f"本机写入日志不可写（{target_label}）：{exc}") from exc
    if mode == "worktree" and git_dir is not None:
        probe_dir_writable(git_dir, purpose="worktree Git 私有目录")


def parse_local_claim_key(raw_key: Any, issue_ref: str = "") -> tuple[str, int, int] | None:
    if not isinstance(raw_key, str) or not raw_key.strip():
        return None
    text = raw_key.strip()
    if issue_ref and text.startswith(f"{issue_ref}:"):
        local = text[len(issue_ref) + 1 :]
    elif ":claim:" in text and "#" in text.split(":", 1)[0]:
        local = text.split(":", 1)[1]
    else:
        local = text
    m = CLAIM_KEY_RE.fullmatch(local)
    if not m:
        return None
    return m.group(1), int(m.group(2)), int(m.group(3))


def compute_claim_high_water_seq(
    issue: Mapping[str, Any],
    owner: str,
    issue_ref: str,
    unit_id: str,
    attempt: int,
    write_log_entries: Iterable[Mapping[str, Any]],
) -> int:
    """D1.2: Monotonic seq high-water mark across ALL platform claim comments (incl. voided) and local write-log."""
    high = 0
    for comment in issue.get("comments") or ():
        if not isinstance(comment, Mapping) or comment.get("author") != owner:
            continue
        parsed = parse_comment_record(dict(comment))
        if isinstance(parsed, dict) and parsed.get("kind") == "claim":
            ck = parse_local_claim_key(parsed.get("key"), issue_ref)
            if ck is not None and ck[:2] == (unit_id, attempt):
                high = max(high, ck[2])
    for entry in iter_issue_entries(issue_ref, write_log_entries):
        ck = parse_local_claim_key(entry.get("key"), issue_ref)
        if ck is not None and ck[:2] == (unit_id, attempt):
            high = max(high, ck[2])
    return high


def is_claim_logged_in_entries(
    issue: Mapping[str, Any],
    issue_ref: str,
    claim_rec: Mapping[str, Any],
    comment_id: int,
    write_log_entries: Iterable[Mapping[str, Any]],
) -> bool:
    """Verify `write-log.jsonl` already has a matching non-duplicate, non-takeover_void digest for `claim_rec`."""
    target_comment: Mapping[str, Any] | None = None
    for c in issue.get("comments") or ():
        if isinstance(c, Mapping) and type(c.get("id")) is int and c["id"] == comment_id:
            target_comment = c
            break
    if target_comment is None:
        return False
    expected_digest = content_digest(str(target_comment.get("body", "")))
    expected_key = str(claim_rec.get("key") or "")
    for entry in iter_issue_entries(issue_ref, write_log_entries):
        if entry.get("duplicate_delivery") is True or entry.get("takeover_void") is True:
            continue
        if str(entry.get("comment_id")) != str(comment_id):
            continue
        if entry.get("kind") != "claim" or entry.get("key") != expected_key:
            continue
        if entry.get("digest") == expected_digest:
            return True
    return False


def _brief_snapshot(brief: Mapping[str, Any]) -> dict[str, Any]:
    snapshot = {k: brief.get(k) for k in ("key", "stage", "attempt", "done_when", "problems")}
    if "verification" in brief:
        snapshot["verification"] = brief["verification"]
    return snapshot


def build_claim_marker_payload(
    *,
    issue_ref: str,
    local_claim_id: str,
    local_brief_key: str,
    brief: Mapping[str, Any] | None = None,
    unit_id: str,
    attempt: int,
    seq: int,
    role: str,
    repo: str,
    parent_claim: str | None = None,
    claimed_at: str | None = None,
) -> dict[str, Any]:
    """Build `<gitdir>/xxn-loop.json` payload (D1.1: strictly no `gen` field, mode='worktree')."""
    payload: dict[str, Any] = {
        "v": 1,
        "claim_id": local_claim_id,
        "issue_ref": issue_ref,
        "brief_key": local_brief_key,
        "unit_id": unit_id,
        "attempt": attempt,
        "seq": seq,
        "role": role,
        "repo": repo,
        "mode": "worktree",
        "claimed_at": claimed_at or now_iso(),
    }
    if parent_claim is not None:
        payload["parent_claim"] = parent_claim
    if brief is not None:
        payload["brief_snapshot"] = _brief_snapshot(brief)
    return payload


def build_claim_index_payload(
    *,
    issue_ref: str,
    local_claim_id: str,
    local_brief_key: str,
    brief: Mapping[str, Any] | None = None,
    unit_id: str,
    attempt: int,
    seq: int,
    role: str,
    repo: str,
    mode: str,
    comment_id: int | None = None,
    parent_claim: str | None = None,
    worktree_root: str | None = None,
    git_dir: str | None = None,
    main_checkout: str | None = None,
    marker_path: str | None = None,
    cwd: str | None = None,
    claimed_at: str | None = None,
    released_at: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "v": 1,
        "claim_id": local_claim_id,
        "fq_claim_id": f"{issue_ref}:{local_claim_id}",
        "issue_ref": issue_ref,
        "brief_key": local_brief_key,
        "fq_brief_key": f"{issue_ref}:{local_brief_key}",
        "unit_id": unit_id,
        "attempt": attempt,
        "seq": seq,
        "role": role,
        "repo": repo,
        "mode": mode,
        "comment_id": comment_id,
        "parent_claim": parent_claim,
        "worktree_root": worktree_root,
        "git_dir": git_dir,
        "main_checkout": main_checkout,
        "marker_path": marker_path,
        "cwd": cwd,
        "claimed_at": claimed_at or now_iso(),
        "released_at": released_at,
    }
    if brief is not None:
        payload["brief_snapshot"] = _brief_snapshot(brief)
    return payload


def write_claim_index(index_path: Path, payload: Mapping[str, Any]) -> Path:
    return atomic_write_json(index_path, dict(payload), trailing_newline=True)


def write_claim_marker(git_dir: Path, payload: Mapping[str, Any]) -> Path:
    marker_path = Path(git_dir) / MARKER_FILENAME
    if marker_path.is_symlink():
        raise ValidationError(f"认领标记目标为符号链接，拒绝写入：{marker_path}")
    return atomic_write_json(marker_path, dict(payload), trailing_newline=True)


def load_claim_index(
    issue_ref: str,
    local_claim_id: str,
    *,
    fallback_dir: Path | None = None,
    write_log: WriteLogStore | None = None,
    forge: Any | None = None,
) -> dict[str, Any] | None:
    p = claim_index_path(issue_ref, local_claim_id, fallback_dir=fallback_dir, write_log=write_log, forge=forge)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def list_unreleased_claim_issue_refs(
    repos: Iterable[str], *, write_log: WriteLogStore, fallback_dir: Path | None = None,
) -> tuple[set[str], bool]:
    """Read both light and worktree claims, even when the brief has already stopped."""
    scope = {repo.casefold() for repo in repos}
    refs: set[str] = set()
    directory = claims_dir(write_log=write_log, fallback_dir=fallback_dir)
    try:
        paths = list(directory.iterdir())
    except FileNotFoundError:
        return refs, False
    except OSError as exc:
        print(f"WARNING: 认领目录读取失败 {directory}: {exc}", file=sys.stderr)
        return refs, True
    degraded = False
    for path in paths:
        if path.suffix != ".json":
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            ref = data.get("issue_ref") if isinstance(data, dict) else None
            if not isinstance(ref, str) or not ref.rpartition("#")[2].isdecimal():
                raise ValueError("缺少有效 issue_ref")
            if not data.get("released_at") and (
                ref.rpartition("#")[0].casefold() in scope or str(data.get("repo")).casefold() in scope
            ):
                refs.add(canonicalize_issue_ref(ref))
        except (OSError, ValueError) as exc:
            print(f"WARNING: 认领索引损坏 {path}: {exc}", file=sys.stderr)
            degraded = True
    return refs, degraded


def find_claim_indices_for_issue(
    issue_ref: str,
    *,
    fallback_dir: Path | None = None,
    write_log: WriteLogStore | None = None,
    forge: Any | None = None,
    loop_home: Path | None = None,
) -> list[tuple[Path, dict[str, Any]]]:
    """Return all local claim index `(path, payload)` entries belonging to `issue_ref`."""
    cdir = (
        Path(loop_home) / CLAIMS_DIRNAME
        if loop_home is not None
        else claims_dir(fallback_dir=fallback_dir, write_log=write_log, forge=forge)
    )
    if not cdir.is_dir():
        return []
    canon = canonicalize_issue_ref(issue_ref).lower()
    found: list[tuple[Path, dict[str, Any]]] = []
    for p in sorted(cdir.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        raw_iss = str(data.get("issue_ref") or "")
        if not raw_iss or canonicalize_issue_ref(raw_iss).lower() != canon:
            continue
        found.append((p, data))
    found.sort(key=lambda item: (str(item[1].get("brief_key") or ""), int(item[1].get("seq") or 0)))
    return found


def find_claim_indices_for_brief(
    issue_ref: str,
    local_brief_key: str,
    *,
    fallback_dir: Path | None = None,
    write_log: WriteLogStore | None = None,
    forge: Any | None = None,
) -> list[tuple[Path, dict[str, Any]]]:
    found: list[tuple[Path, dict[str, Any]]] = []
    for p, data in find_claim_indices_for_issue(
        issue_ref, fallback_dir=fallback_dir, write_log=write_log, forge=forge
    ):
        bk = str(data.get("brief_key") or "")
        if bk == local_brief_key or bk == f"{issue_ref}:{local_brief_key}":
            found.append((p, data))
    found.sort(key=lambda item: int(item[1].get("seq") or 0))
    return found


def find_brief_snapshot(issue_ref: str, key: str) -> dict[str, Any] | None:
    def snapshot(claim: dict[str, Any]) -> dict[str, Any] | None:
        brief = claim.get("brief_snapshot")
        if not claim.get("released_at") and isinstance(brief, dict) and brief.get("key") == key:
            if f"brief:{brief.get('stage')}#{brief.get('attempt')}" == key:
                return brief
        return None

    for _, claim in reversed(find_claim_indices_for_brief(issue_ref, key)):
        if brief := snapshot(claim):
            return brief
    marker = inspect_linked_worktree(os.getcwd()).marker
    if marker and marker.issue_ref == issue_ref and marker.brief_key == key:
        try:
            return snapshot(json.loads(Path(marker.marker_path).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return None
    return None


def is_claim_marker_owned_by(
    marker_path: Path,
    *,
    issue_ref: str,
    local_claim_id: str,
    worktree_root: str | Path | None = None,
    main_checkout: str | None = None,
) -> tuple[str, str | None]:
    """Inspect `marker_path` ownership relative to `(issue_ref, local_claim_id)`.

    Returns `(status, detail)` where `status` is one of:
    - `"missing"`: marker does not exist (nor symlink)
    - `"owned"`: valid marker owned by `(issue_ref, local_claim_id)`
    - `"other"`: valid marker owned by a different issue or claim_id
    - `"corrupt"`: marker exists/is symlink but fails validation
    """
    if not (marker_path.exists() or marker_path.is_symlink()):
        return "missing", None
    git_dir = marker_path.parent
    wt_root = Path(str(worktree_root or git_dir))
    parsed_m, err = parse_claim_marker_file(
        marker_path,
        git_dir=git_dir,
        worktree_root=wt_root,
        main_checkout=main_checkout,
    )
    if parsed_m is None:
        return "corrupt", err or f"认领标记无效: {marker_path}"
    m_local = (
        parsed_m.claim_id.split(":", 1)[1]
        if ":claim:" in parsed_m.claim_id and "#" in parsed_m.claim_id.split(":", 1)[0]
        else parsed_m.claim_id
    )
    same_issue = (
        not issue_ref
        or canonicalize_issue_ref(parsed_m.issue_ref).lower() == canonicalize_issue_ref(issue_ref).lower()
    )
    if same_issue and (not local_claim_id or m_local == local_claim_id):
        return "owned", None
    return "other", f"{parsed_m.issue_ref}:{m_local}"


def purge_claim_indices_for_issue(
    issue_ref: str,
    *,
    fallback_dir: Path | None = None,
    write_log: WriteLogStore | None = None,
    forge: Any | None = None,
    loop_home: Path | None = None,
) -> tuple[list[str], list[str]]:
    """D4.3: Remove claim index files after `loop:已结束`, keeping any index whose worktree marker still exists."""
    purged: list[str] = []
    errors: list[str] = []
    for idx_p, data in find_claim_indices_for_issue(
        issue_ref, fallback_dir=fallback_dir, write_log=write_log, forge=forge, loop_home=loop_home
    ):
        raw_mp = data.get("marker_path")
        if data.get("mode") == "worktree" and isinstance(raw_mp, str) and raw_mp.strip():
            m_status, _ = is_claim_marker_owned_by(
                Path(raw_mp),
                issue_ref=str(data.get("issue_ref") or issue_ref),
                local_claim_id=str(data.get("claim_id") or ""),
                worktree_root=data.get("worktree_root"),
                main_checkout=data.get("main_checkout") if isinstance(data.get("main_checkout"), str) else None,
            )
            if m_status in {"owned", "corrupt"}:
                continue
        try:
            idx_p.unlink()
            purged.append(str(idx_p))
        except FileNotFoundError:
            pass
        except OSError as exc:
            errors.append(f"{idx_p}: {exc}")
    return purged, errors


def find_local_light_claims_for_issue_and_dir(
    issue_ref: str,
    cwd: str | Path,
    *,
    checkout_root: str | Path | None = None,
    fallback_dir: Path | None = None,
    write_log: WriteLogStore | None = None,
    forge: Any | None = None,
) -> list[dict[str, Any]]:
    """D2.2: Return unreleased non-follow `mode='light'` claim index records for `issue_ref` in `cwd` (or `checkout_root`)."""
    cdir = claims_dir(fallback_dir=fallback_dir, write_log=write_log, forge=forge)
    if not cdir.is_dir():
        return []
    canon_issue = canonicalize_issue_ref(issue_ref).lower()

    def _canon_dir(raw: str | Path) -> str:
        try:
            resolved = os.path.realpath(str(raw))
        except OSError:
            resolved = os.path.abspath(str(raw))
        return os.path.normcase(resolved)

    def _is_within(path_str: str, root_str: str) -> bool:
        if path_str == root_str:
            return True
        sep = os.sep
        prefix = root_str if root_str.endswith(sep) else root_str + sep
        return path_str.startswith(prefix)

    target_cwd = _canon_dir(cwd)
    target_root = _canon_dir(checkout_root) if checkout_root else None

    matches: list[dict[str, Any]] = []
    for p in sorted(cdir.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if data.get("released_at"):
            continue
        if data.get("mode") != "light":
            continue
        if str(data.get("unit_id") or "") == "跟进" or str(data.get("role") or "") == "跟进":
            continue
        raw_iss = str(data.get("issue_ref") or "")
        if not raw_iss or canonicalize_issue_ref(raw_iss).lower() != canon_issue:
            continue
        raw_cwd = data.get("cwd")
        if not isinstance(raw_cwd, str) or not raw_cwd.strip():
            continue
        claim_cwd = _canon_dir(raw_cwd)
        same_dir = claim_cwd == target_cwd or (
            target_root is not None and _is_within(claim_cwd, target_root) and _is_within(target_cwd, target_root)
        )
        if same_dir:
            matches.append(data)
    matches.sort(key=lambda item: int(item.get("seq") or 0))
    return matches


def release_claim_local(
    index_path: Path,
    index_payload: Mapping[str, Any],
    *,
    marker_path: Path | None = None,
    released_at: str | None = None,
    allow_corrupt_marker: bool = True,
) -> dict[str, Any]:
    """D4.2/D4.3: Remove `<gitdir>/xxn-loop.json` marker if owned by this claim, and keep index with `released_at`."""
    expected_claim_id = str(index_payload.get("claim_id") or "")
    expected_issue_ref = str(index_payload.get("issue_ref") or "")
    target_marker = marker_path
    if target_marker is None and isinstance(index_payload.get("marker_path"), str) and index_payload["marker_path"]:
        target_marker = Path(index_payload["marker_path"])

    marker_removed = False
    if target_marker is not None and (target_marker.exists() or target_marker.is_symlink()):
        status, detail = is_claim_marker_owned_by(
            target_marker, issue_ref=expected_issue_ref, local_claim_id=expected_claim_id,
            worktree_root=index_payload.get("worktree_root"), main_checkout=index_payload.get("main_checkout"),
        )
        if status == "corrupt" and not allow_corrupt_marker:
            raise ValidationError(detail or "无法核验认领标记归属")
        if status in {"owned", "corrupt"}:
            try:
                target_marker.unlink()
                marker_removed = True
            except FileNotFoundError:
                pass
            except OSError as exc:
                if is_permission_oserror(exc):
                    raise ValidationError(format_eperm_guidance(target_marker, "移除认领标记", exc)) from exc
                raise ValidationError(f"移除认领标记失败（{target_marker}）：{exc}") from exc

    updated = dict(index_payload)
    updated["released_at"] = released_at or index_payload.get("released_at") or now_iso()
    try:
        write_claim_index(index_path, updated)
    except OSError as exc:
        if is_permission_oserror(exc):
            raise ValidationError(format_eperm_guidance(index_path, "更新认领索引 released_at", exc)) from exc
        raise ValidationError(f"更新认领索引失败（{index_path}）：{exc}") from exc
    return {
        "index_path": str(index_path),
        "marker_path": str(target_marker) if target_marker is not None else None,
        "marker_removed": marker_removed,
        "released_at": updated["released_at"],
    }
