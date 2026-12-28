"""Shared Git subprocess helper for claim, worktree, and reconcile unit tests."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from functools import cache
from pathlib import Path

GIT_COMMAND = ("git", "-c", "maintenance.auto=false", "-c", "gc.auto=0", "-c", "core.fsync=none")
IGNORE_GIT_MAINTENANCE = shutil.ignore_patterns("maintenance.lock", "gc.pid")
TEST_GIT_IDENTITY_ENV: dict[str, str] = {
    "GIT_AUTHOR_NAME": "Tester",
    "GIT_AUTHOR_EMAIL": "tester@example.com",
    "GIT_COMMITTER_NAME": "Tester",
    "GIT_COMMITTER_EMAIL": "tester@example.com",
}


def run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run real `git` in `cwd` with deterministic test author/committer identity."""
    env = {
        **os.environ,
        **TEST_GIT_IDENTITY_ENV,
    }
    return subprocess.run(
        [*GIT_COMMAND, *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )


def rewrite_pointer(path: Path, data: bytes) -> None:
    # Windows rejects opening Git's hidden .git file in truncate-on-open mode.
    with path.open("r+b") as pointer:
        pointer.write(data)
        pointer.truncate()


def disable_auto_maintenance(repo: Path) -> None:
    run_git(repo, "config", "--local", "maintenance.auto", "false")
    run_git(repo, "config", "--local", "gc.auto", "0")


@cache
def _main_template(label: str) -> Path:
    root = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory()))
    unittest.addModuleCleanup(_main_template.cache_clear)
    run_git(root, "init", "-b", "main", "--template=")
    disable_auto_maintenance(root)
    (root / "README.md").write_text(f"# {label}\n", encoding="utf-8")
    run_git(root, "add", "README.md")
    run_git(root, "commit", "-m", "init")
    return root


def init_main_checkout(path: Path, label: str, origin_url: str | None) -> Path:
    shutil.copytree(_main_template(label), path, ignore=IGNORE_GIT_MAINTENANCE)
    if origin_url:
        run_git(path, "remote", "add", "origin", origin_url)
    return path


@cache
def _offline_template(remote_url: str, baseline_branch: str | None, repair: bool = False) -> Path:
    root = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory()))
    unittest.addModuleCleanup(_offline_template.cache_clear)
    main = init_main_checkout(root / "main", remote_url, remote_url)
    bare = root / "bare.git"
    run_git(root, "init", "--bare", "-b", "main", "--template=", str(bare))
    disable_auto_maintenance(bare)
    branches = ["main"]
    if baseline_branch:
        run_git(main, "branch", baseline_branch, "main")
        branches.append(baseline_branch)
    run_git(main, "-c", f"url.{bare.as_uri()}.insteadOf={remote_url}", "push", "origin", *branches)
    if repair:
        run_git(main, "worktree", "add", "--detach", str(root / "fix"), "HEAD")
        run_git(main, "commit", "--allow-empty", "-m", "advance main")
    return root


def init_offline_repo(
    root: Path, name: str, *, remote_url: str, baseline_branch: str | None = None, repair: bool = False,
) -> tuple[Path, Path]:
    if repair:
        template = _offline_template(remote_url, baseline_branch, repair=True)
    else:
        template = _offline_template(remote_url, baseline_branch)
    main = root / f"{name}-main"
    bare = root / f"{name}.bare.git"
    shutil.copytree(template / "main", main, ignore=IGNORE_GIT_MAINTENANCE)
    shutil.copytree(template / "bare.git", bare, ignore=IGNORE_GIT_MAINTENANCE)
    with (main / ".git/config").open("a", encoding="utf-8") as config:
        config.write(f'\n[url "{bare.as_uri()}"]\n\tinsteadOf = {json.dumps(remote_url, ensure_ascii=False)}\n')
    if repair:
        # Relocate both ends of the linked worktree created by Git in the template.
        wt = root / "fix"
        shutil.copytree(template / "fix", wt, ignore=shutil.ignore_patterns(".git"))
        admin = main / ".git/worktrees/fix"
        (wt / ".git").write_text(f"gitdir: {admin.as_posix()}\n", encoding="utf-8", newline="\n")
        (admin / "gitdir").write_text(f"{wt.as_posix()}/.git\n", encoding="utf-8", newline="\n")
    return main, bare
