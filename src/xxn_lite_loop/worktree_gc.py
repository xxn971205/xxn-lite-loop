from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

from .claim_marker import MARKER_FILENAME, inspect_linked_worktree
from .claim_store import claim_index_path, find_claim_indices_for_issue, parse_local_claim_key, write_claim_index
from .commands_claim import probe_worktree_git_origin_and_baseline
from .engine import FoldedIssue
from .forge import extract_pr_repo, now_iso
from .write_log import WriteLogStore


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True, timeout=15).stdout


def _recorded_head(folded: FoldedIssue, data: dict[str, Any]) -> str | None:
    unit, attempt = data["unit_id"], data["attempt"]
    att = folded.unit_attempts.get(unit, {}).get(attempt)
    bound = (att.receipt or {}).get("delivery_pr") if att and not att.late_delivery else None
    pr = (folded.issue.get("prs") or {}).get(f"{unit}#{attempt}") or {}
    if pr.get("state") == "merged" and pr.get("merged"):
        bound = pr
    if not bound:
        return None
    repo = bound.get("repo") or extract_pr_repo(bound["pr"]) or folded.issue["repo"]
    return bound.get("head") if repo == data["repo"] else None


def _delete_unused_branch(main: Path, full_ref: str, head_sha: str) -> None:
    if not full_ref.startswith("refs/heads/loopwork/"):
        return
    _git(main, "check-ref-format", full_ref)
    listing = _git(main, "worktree", "list", "--porcelain", "-z")
    if not listing.startswith(b"worktree ") or not listing.endswith(b"\0\0"):
        raise ValueError("工作树列表不完整")
    ignore_case = os.name == "nt" or sys.platform == "darwin"
    for field in listing.split(b"\0"):
        if not field.startswith(b"branch "):
            continue
        branch = field.removeprefix(b"branch ").decode()
        if branch == full_ref or (ignore_case and branch.casefold() == full_ref.casefold()):
            return
    try:
        _git(main, "update-ref", "--no-deref", "-d", full_ref, head_sha)
    except (OSError, subprocess.SubprocessError):
        try:
            _git(main, "show-ref", "--verify", "--quiet", full_ref)
        except subprocess.CalledProcessError as exc:
            if exc.returncode == 1:
                return
            raise
        raise


def _remove_if_safe(data: dict[str, Any], recorded_head: str | None) -> tuple[str, str] | None:
    root = Path(data["worktree_root"])
    main = Path(data["main_checkout"])
    git_dir = Path(data["git_dir"])
    marker = git_dir / MARKER_FILENAME
    if not root.is_absolute() or root == main or root.resolve() != root or main.resolve() != main:
        return "invalid_worktree", "认领路径非独立工作树或经过链接"
    if not git_dir.is_absolute() or data.get("marker_path") != str(marker):
        return "invalid_worktree", "认领标记路径与 Git 私有目录不符"
    try:
        info = root.lstat()
    except FileNotFoundError:
        try:
            marker.lstat()
        except FileNotFoundError:
            return None
        return "worktree_claimed", "存在认领标记"
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return "invalid_worktree", "工作树不是普通目录"
    inspected = inspect_linked_worktree(root)
    if (inspected.worktree_root != str(root) or inspected.git_dir != str(git_dir)
            or inspected.main_checkout != str(main)
            or (root / ".git").is_symlink() or not (git_dir / "gitdir").is_file()):
        return "invalid_worktree", "Git 工作树与认领索引不符"
    backref = (git_dir / "gitdir").read_text(encoding="utf-8").strip()
    if (git_dir / backref).resolve() != root / ".git":
        return "invalid_worktree", "Git 私有目录未指回认领工作树"
    if inspected.state != "unclaimed_linked_worktree" or os.path.lexists(marker):
        return "worktree_claimed", "存在认领标记"
    if Path.cwd().resolve().is_relative_to(root):
        return "worktree_in_use", "当前进程位于工作树内"
    probe_worktree_git_origin_and_baseline(root, expected_repo=data["repo"], case_insensitive=(os.name == "nt"))
    if _git(root, "status", "--porcelain", "--untracked-files=all"):
        return "dirty_worktree", "存在未提交或未跟踪文件"
    try:
        full_ref = _git(root, "symbolic-ref", "--quiet", "--no-recurse", "HEAD").decode().rstrip("\n")
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1:
            raise
        full_ref = ""
    head_sha = _git(root, "rev-parse", "--verify", "HEAD").decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40,64}", head_sha):
        return "invalid_worktree", "无法确认工作树提交"
    if head_sha != recorded_head and _git(root, "rev-list", "-1", head_sha, "--not", "--remotes"):
        return "unpushed_commits", "本地提交未推送且与交回或合入的提交不符"
    _git(main, "worktree", "remove", str(root))
    try:
        _delete_unused_branch(main, full_ref, head_sha)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        return "branch_delete_failed", f"工作树已回收，无法安全删除本地分支 {full_ref}（{type(exc).__name__}）"
    return None


def reclaim_worktrees(
    issue_ref: str, *, write_log: WriteLogStore, brief: str | None = None,
    folded: FoldedIssue | None = None, merged_repo: str | None = None, merged_head: str | None = None,
) -> list[dict[str, Any]]:
    warnings = []
    try:
        entries = find_claim_indices_for_issue(issue_ref, write_log=write_log)
    except (OSError, ValueError, TypeError) as exc:
        reason = f"无法读取工作树认领索引（{type(exc).__name__}）"
        print(f"WARNING: {issue_ref} {reason}", file=sys.stderr)
        return [dict(category="worktree_warning", code="worktree_gc_failed", target=issue_ref, reason=reason)]
    for path, data in entries:
        if data.get("mode") != "worktree" or not data.get("released_at") or data.get("worktree_reclaimed_at"):
            continue
        if brief and data.get("brief_key") != brief:
            continue
        if merged_repo and data.get("repo") != merged_repo:
            continue
        claim = data.get("claim_id")
        try:
            unit, attempt = data["unit_id"], data["attempt"]
            if (not isinstance(data.get("repo"), str) or not data["repo"]
                    or parse_local_claim_key(claim) != (unit, attempt, data["seq"])
                    or data["brief_key"] != f"brief:{unit}#{attempt}"
                    or path.is_symlink() or path != claim_index_path(issue_ref, claim, write_log=write_log)):
                raise ValueError("认领索引归属不符")
            head = _recorded_head(folded, data) if folded else merged_head
            warning = _remove_if_safe(data, head)
            if warning is None or warning[0] == "branch_delete_failed":
                write_claim_index(path, dict(data, worktree_reclaimed_at=now_iso()))
            if warning is None:
                continue
            code, reason = warning
        except (KeyError, TypeError, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            code, reason = "worktree_gc_failed", f"无法核验或回收工作树（{type(exc).__name__}）"
        warnings.append(dict(category="worktree_warning", code=code, reason=reason, claim_id=claim,
                             target=data.get("brief_key"), repo=data.get("repo"), path=data.get("worktree_root")))
        print(f"WARNING: {claim} {reason}", file=sys.stderr)
    return warnings
