"""Idempotently initialize a local git repository from drill/template_repo with 2 real commits."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

TEMPLATE_ROOT = Path(__file__).resolve().parent

_TEMPLATE_FILES: tuple[str, ...] = (
    "app/__init__.py",
    "app/inventory.py",
    "app/server.py",
    "ui/index.html",
    "tests/__init__.py",
    "tests/test_inventory.py",
    "docs/test-env.md",
    "fixtures/test_env_logs.log",
    ".github/workflows/ci.yml",
)

_COMMIT1_INVENTORY_PY = '''"""Initial store inventory ledger (legacy integer-truncated export)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class InventoryItem:
    sku: str
    name: str
    store_code: str
    quantity: int
    unit_price: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku": self.sku,
            "name": self.name,
            "store_code": self.store_code,
            "quantity": self.quantity,
            "unit_price": str(self.unit_price),
        }


class InventoryStore:
    def __init__(self) -> None:
        self._items: list[InventoryItem] = []

    def add_item(
        self,
        *,
        sku: str,
        name: str,
        store_code: str = "",
        quantity: int = 1,
        unit_price: Decimal | int | float | str = "0.00",
    ) -> InventoryItem:
        item = InventoryItem(
            sku=str(sku),
            name=str(name),
            store_code=str(store_code),
            quantity=int(quantity),
            unit_price=Decimal(str(unit_price)),
        )
        self._items.append(item)
        return item

    def export_total_legacy(self) -> int:
        # Historical bug: int() truncation dropped fractional cents (see ORD-BUG-5002).
        return sum(int(item.unit_price) * item.quantity for item in self._items)
'''


def _git_env(timestamp_iso: str = "2026-12-01T08:00:00+00:00") -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(
        {
            "GIT_AUTHOR_NAME": "Drill Bot",
            "GIT_AUTHOR_EMAIL": "drill-bot@example.invalid",
            "GIT_COMMITTER_NAME": "Drill Bot",
            "GIT_COMMITTER_EMAIL": "drill-bot@example.invalid",
            "GIT_AUTHOR_DATE": timestamp_iso,
            "GIT_COMMITTER_DATE": timestamp_iso,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    return env


def _run_git(repo_dir: Path, args: list[str], *, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        env=env if env is not None else _git_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed (rc={proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout.strip()


def _write_lf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(normalized)


def _copy_template_file(rel_path: str, dest_dir: Path) -> None:
    src = TEMPLATE_ROOT / rel_path
    dst = dest_dir / rel_path
    _write_lf(dst, src.read_text(encoding="utf-8"))


def init_template_git_repo(dest_dir: Path | str, *, force: bool = False) -> dict[str, Any]:
    """Idempotently create a real 2-commit git repository at `dest_dir`."""
    target = Path(dest_dir).resolve()
    git_dir = target / ".git"
    if git_dir.is_dir() and not force:
        commits = _run_git(target, ["rev-list", "--reverse", "HEAD"]).splitlines()
        if len(commits) >= 2:
            return {
                "dest_dir": str(target),
                "branch": _run_git(target, ["rev-parse", "--abbrev-ref", "HEAD"]),
                "head_sha": commits[-1],
                "commits": commits,
                "reused": True,
            }

    if force and target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True, exist_ok=True)

    _run_git(target, ["init", "-b", "main"])
    _run_git(target, ["config", "user.name", "Drill Bot"])
    _run_git(target, ["config", "user.email", "drill-bot@example.invalid"])
    _run_git(target, ["config", "core.autocrlf", "false"])

    # Commit 1: initial inventory export (historical int() truncation, no store_code check)
    _copy_template_file("app/__init__.py", target)
    _write_lf(target / "app/inventory.py", _COMMIT1_INVENTORY_PY)
    _copy_template_file("ui/index.html", target)
    _copy_template_file("fixtures/test_env_logs.log", target)
    _run_git(target, ["add", "."])
    _run_git(
        target,
        ["commit", "-m", "feat: initial store inventory export (legacy int truncation)"],
        env=_git_env("2026-12-01T08:00:00+00:00"),
    )

    # Commit 2: enforce required store_code, exact Decimal export, summary API, docs & CI
    for rel in _TEMPLATE_FILES:
        _copy_template_file(rel, target)
    _run_git(target, ["add", "."])
    _run_git(
        target,
        ["commit", "-m", "feat: enforce store_code validation, exact Decimal export and store summary"],
        env=_git_env("2026-12-02T09:00:00+00:00"),
    )

    commits = _run_git(target, ["rev-list", "--reverse", "HEAD"]).splitlines()
    return {
        "dest_dir": str(target),
        "branch": "main",
        "head_sha": commits[-1],
        "commits": commits,
        "reused": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Initialize local git repo from drill/template_repo")
    parser.add_argument("--dest", required=True, type=Path, help="Destination directory for initialized git repo")
    parser.add_argument("--force", action="store_true", help="Recreate destination directory if it exists")
    args = parser.parse_args(argv)
    info = init_template_git_repo(args.dest, force=args.force)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
