"""Tooling commands (`loop where`, `loop doctor`) and backwards-compatible `loop guard` re-exports."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from .engine import (
    all_unstopped_briefs,
    current_stage_obj,
    issue_lifecycle,
    load_methods_for_unit,
    parse_session_limit,
)
from .guard import (
    GitContext,
    GuardDecision,
    GuardScope,
    _DESIGN_WRITE_FLAGS,
    _GH_WRITE_SUBCMDS,
    _GLAB_WRITE_SUBCMDS,
    _LOOP_READONLY_CMDS,
    _deescape_shell_text,
    _normalize_exe_name,
    _split_shell_segments,
    _tokenize_segment,
    cmd_guard,
    evaluate_guard_command,
    hook_script_paths,
    resolve_git_context,
    resolve_guard_scope,
)
from .schema import (
    active_loop_home,
    canonicalize_posix_path,
    is_windows_style_path,
    parse_loop_workdir,
    to_windows_extended_path,
)
from .write_log import WriteLogStore
from .write_ops import fold_issue_for_command, load_config

__all__ = [
    "GitContext",
    "GuardDecision",
    "GuardScope",
    "_DESIGN_WRITE_FLAGS",
    "_GH_WRITE_SUBCMDS",
    "_GLAB_WRITE_SUBCMDS",
    "_LOOP_READONLY_CMDS",
    "_split_shell_segments",
    "_deescape_shell_text",
    "_normalize_exe_name",
    "_tokenize_segment",
    "evaluate_guard_command",
    "hook_script_paths",
    "resolve_git_context",
    "resolve_guard_scope",
    "cmd_guard",
    "cmd_where",
    "cmd_doctor",
]


def cmd_where(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    """R5-P2: `loop where --issue <仓#号>` (只读，零写入)."""
    owner = config["owner"]
    cwd = os.getcwd()
    ctx = parse_loop_workdir(cwd)
    issue = forge.get_issue(args.issue)
    folded = fold_issue_for_command(issue, owner, write_log=write_log, forge=forge, ignore_corrupt_log=True)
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


def cmd_doctor(args: argparse.Namespace) -> int:
    """R5-P2 & R5-P4: `loop doctor` environment & path health check (只读，零写入)."""
    checks: list[dict[str, Any]] = []
    ok_all = True

    raw_env_home = os.environ.get("XXN_LOOP_HOME")
    resolved_home: str | None = None
    try:
        resolved_home = active_loop_home()
        case_normalized = False
        if raw_env_home and os.name != "nt" and not is_windows_style_path(raw_env_home):
            raw_real = os.path.realpath(os.path.expanduser(raw_env_home)).rstrip("/")
            case_normalized = raw_real != resolved_home
        checks.append(
            {
                "name": "loop_home",
                "ok": True,
                "raw": raw_env_home,
                "resolved": resolved_home,
                "case_normalized": case_normalized,
            }
        )
    except ValueError as exc:
        ok_all = False
        checks.append({"name": "loop_home", "ok": False, "error": str(exc)})

    cwd = os.getcwd()
    ctx = parse_loop_workdir(cwd)
    checks.append(
        {
            "name": "cwd",
            "ok": True,
            "cwd": cwd,
            "role": ctx.role if ctx else None,
            "unit_id": ctx.unit_id if ctx else None,
            "attempt": ctx.attempt if ctx else None,
        }
    )

    cfg_path = Path(args.config)
    if cfg_path.exists():
        try:
            cfg = load_config(cfg_path)
            parse_session_limit(cfg, "max_mainline_sessions")
            parse_session_limit(cfg, "max_follow_sessions")
            checks.append(
                {
                    "name": "config",
                    "ok": True,
                    "path": str(cfg_path),
                    "owner": cfg.get("owner"),
                    "repos": cfg.get("repos", []),
                    "models_configured": bool(cfg.get("models")),
                    "max_mainline_sessions": cfg.get("max_mainline_sessions"),
                    "max_follow_sessions": cfg.get("max_follow_sessions"),
                }
            )
        except Exception as exc:
            ok_all = False
            checks.append({"name": "config", "ok": False, "path": str(cfg_path), "error": str(exc)})
    else:
        checks.append({"name": "config", "ok": True, "path": str(cfg_path), "exists": False})

    methods = load_methods_for_unit("阶段", "1", loop_home=resolved_home)
    methods_ok = bool(methods["common_text"])
    if not methods_ok:
        ok_all = False
    checks.append(
        {
            "name": "methods",
            "ok": methods_ok,
            "common_source": methods["common_source"],
            "common_path": methods["common_path"],
        }
    )

    sample_long = to_windows_extended_path("C:\\Users\\demo\\.xxn-loop\\work\\team+api-1\\3.1#1\\team+api")
    checks.append(
        {
            "name": "windows_long_path_helper",
            "ok": sample_long.startswith("\\\\?\\"),
            "sample": sample_long,
        }
    )

    print(
        json.dumps(
            {
                "ok": ok_all,
                "platform": sys.platform,
                "loop_home": resolved_home,
                "raw_loop_home": raw_env_home,
                "checks": checks,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if ok_all else 1
