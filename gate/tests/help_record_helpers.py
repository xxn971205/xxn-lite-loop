"""Shared structured-record seeding helper for `loop help` unit tests."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop.schema import render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore, content_digest  # noqa: E402

DEFAULT_RECORD_AT = "2026-12-01T10:00:00+08:00"


def seed_record(
    forge: FakeForge,
    issue_ref: str,
    owner: str,
    rec: dict[str, Any],
    human: str = "说明",
    *,
    write_log_home: Path | None = None,
) -> dict[str, Any]:
    """Append a structured record comment to `forge` and optionally mirror it to write-log."""
    body = render_record_comment(human, rec, rec["kind"])
    comment = forge.add_comment(issue_ref, owner, body)
    if write_log_home is not None:
        write_log_home.mkdir(parents=True, exist_ok=True)
        JsonlWriteLogStore(path=write_log_home / "write-log.jsonl").append_entry(
            {
                "v": 1,
                "issue": issue_ref,
                "comment_id": comment["id"],
                "key": rec["key"],
                "kind": rec["kind"],
                "digest": content_digest(body),
                "at": rec.get("at") or DEFAULT_RECORD_AT,
            }
        )
    return comment
