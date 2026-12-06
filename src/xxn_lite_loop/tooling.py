"""Tooling commands (`loop where`) and backwards-compatible `loop guard` / `loop doctor` re-exports."""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from .doctor import (
    ALL_CAPABILITIES,
    CAPABILITY_LABELS,
    DEGRADATION_RULES,
    OPTIONAL_CAPABILITIES,
    REQUIRED_CAPABILITIES,
    check_write_host_yaml_permission,
    cmd_doctor,
    detect_default_shell,
    detect_os_name,
    dump_host_yaml,
    evaluate_host_capabilities,
    format_doctor_text,
    load_capabilities_file,
    load_host_profile,
    parse_cap_override,
    probe_cli_tools,
    probe_windows_long_paths_enabled,
    run_doctor,
)
from .engine import (
    all_unstopped_briefs,
    current_stage_obj,
    issue_lifecycle,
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
    parse_loop_workdir,
)
from .write_log import WriteLogStore
from .write_ops import fold_issue_for_command

__all__ = [
    "ALL_CAPABILITIES",
    "CAPABILITY_LABELS",
    "DEGRADATION_RULES",
    "GitContext",
    "GuardDecision",
    "GuardScope",
    "OPTIONAL_CAPABILITIES",
    "REQUIRED_CAPABILITIES",
    "_DESIGN_WRITE_FLAGS",
    "_GH_WRITE_SUBCMDS",
    "_GLAB_WRITE_SUBCMDS",
    "_LOOP_READONLY_CMDS",
    "_deescape_shell_text",
    "_normalize_exe_name",
    "_split_shell_segments",
    "_tokenize_segment",
    "check_write_host_yaml_permission",
    "cmd_doctor",
    "cmd_guard",
    "cmd_where",
    "detect_default_shell",
    "detect_os_name",
    "dump_host_yaml",
    "evaluate_guard_command",
    "evaluate_host_capabilities",
    "format_doctor_text",
    "hook_script_paths",
    "load_capabilities_file",
    "load_host_profile",
    "parse_cap_override",
    "probe_cli_tools",
    "probe_windows_long_paths_enabled",
    "resolve_git_context",
    "resolve_guard_scope",
    "run_doctor",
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
