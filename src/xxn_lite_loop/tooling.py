"""Read-only workspace inspection command (`loop where`)."""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from .config_schema import resolve_issue_owner
from .http_etag_cache import readonly_etag_cache_scope
from .engine import (
    all_unstopped_briefs,
    current_stage_obj,
    issue_lifecycle,
)
from .paths import (
    active_loop_home,
    canonicalize_posix_path,
    parse_loop_workdir,
)
from .write_log import WriteLogStore
from .write_ops import hydrate_and_fold_issue

__all__ = ["cmd_where"]


@readonly_etag_cache_scope()
def cmd_where(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    """R5-P2: `loop where --issue <仓#号>` (只读，零写入)."""
    owner = resolve_issue_owner(config, args.issue, forge=forge)
    cwd = os.getcwd()
    ctx = parse_loop_workdir(cwd)
    issue = forge.get_issue(args.issue)
    _, folded = hydrate_and_fold_issue(forge, issue, owner, write_log=write_log, ignore_corrupt_log=True)
    st = current_stage_obj(folded)
    unstopped = []
    for u_id, att in all_unstopped_briefs(folded):
        assert att.brief is not None
        unstopped.append(
            {
                "brief_key": att.brief["key"],
                "unit": u_id,
                "attempt": att.attempt,
                "workdir": att.brief.get("workdir"),
                "branch": att.brief.get("branch"),
            }
        )
    out = {
        "issue": folded.ref,
        "lifecycle": issue_lifecycle(folded),
        "current_stage": st["id"] if st else None,
        "plan_version": folded.plan["version"] if folded.plan else None,
        "plan_tier": folded.effective_plan_tier if folded.plan else None,
        "latest_design": folded.design["key"] if folded.design else None,
        "loop_home": active_loop_home(),
        "cwd": canonicalize_posix_path(cwd) if os.name != "nt" else cwd,
        "role": ctx.role if ctx else None,
        "unit_id": ctx.unit_id if ctx else None,
        "attempt": ctx.attempt if ctx else None,
        "unstopped_briefs": unstopped,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0
