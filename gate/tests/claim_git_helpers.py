"""Shared Git subprocess helper for claim, worktree, and reconcile unit tests."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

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
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
