from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

from .file_locks import atomic_write_text

BUNDLED_HOOKS = Path(__file__).resolve().parent / "hooks"
HOOK_NAMES = {"posix": "loop-guard.sh", "powershell": "loop-guard.ps1"}


def hook_matches(source: Path, target: Path) -> bool:
    try:
        return (
            target.is_file() and not target.is_symlink()
            and (os.name == "nt" or target.suffix != ".sh" or os.access(target, os.X_OK))
            and source.read_bytes() == target.read_bytes()
        )
    except OSError:
        return False


def sync_guard_hooks(home: Path) -> Iterator[str]:
    for name in HOOK_NAMES.values():
        source = BUNDLED_HOOKS / name
        target = home / "hooks" / name
        if not hook_matches(source, target):
            atomic_write_text(target, source.read_bytes().decode("utf-8"), newline="",
                              mode=0o755 if target.suffix == ".sh" else 0o644)
            yield str(target)
