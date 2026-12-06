#!/usr/bin/env python3
"""Thin CLI entrypoint & backwards-compatible re-exports for xxn-lite-loop (aligned to ch5-r5 / Blueprint §3.1)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from .commands_merge import (
    _base_branch_matches,
    _check_stale_merge_confirm_invalidated,
    cmd_merge,
)
from .commands_partner import (
    cmd_ask_downgrade,
    cmd_design,
    cmd_new,
    cmd_next,
    cmd_reask,
    cmd_record,
    cmd_status,
    cmd_sync,
    cmd_void,
)
from .commands_session import (
    _elapsed_seconds_since,
    cmd_brief,
    cmd_close,
    cmd_forbidden_session_cmd,
    cmd_patrol,
    cmd_ruling,
    cmd_stop,
)
from .commands_template import (
    cmd_design_check,
    cmd_design_convert,
    cmd_design_split,
    cmd_template,
)
from .engine import default_workdir
from .forge import (
    ForgeError,
    ForgeNetworkError,
    ForgeRateLimitError,
)
from .forge_factory import MultiRepoForge, build_cli_runtime, create_multi_repo_forge, resolve_forge_mode
from .receipt import cmd_receipt
from .reconcile import (
    ReconcileReport,
    cmd_reconcile,
    commit_pending_duplicates,
    reconcile_issue,
)
from .schema import ValidationError, parse_yaml_document
from .store import FakeForge
from .tooling import (
    GitContext,
    GuardDecision,
    GuardScope,
    _deescape_shell_text,
    _normalize_exe_name,
    _split_shell_segments,
    _tokenize_segment,
    cmd_doctor,
    cmd_guard,
    cmd_where,
    evaluate_guard_command,
    hook_script_paths,
    load_host_profile,
    resolve_git_context,
    resolve_guard_scope,
)
from .write_log import (
    JsonlWriteLogStore,
    WriteLogAnalysis,
    WriteLogCorruptedError,
    WriteLogStore,
    analyze_issue_write_log,
    comment_semantic_hash,
    content_digest as _content_digest,
    issue_lock,
    issue_lock_path,
    reconcile_issue_write_log,
    resolve_loop_storage_dir,
    resolve_trusted_voided_ids,
    write_log_path,
)
from .write_ops import (
    CommitStageError,
    MergePendingStore,
    _append_write_log,
    _deterministic_key,
    _expected_record_key_for_action,
    _extract_issue_from_action_key,
    _is_late_before_delivery,
    _issue_lock_for,
    _load_write_log,
    _recheck_action,
    _record_reconcile_mismatch_bell,
    _require_workdir_ctx,
    _resolve_action_or_issue_ref,
    _resolve_fallback_dir,
    _resolve_fq_record,
    _resolve_pending_store,
    _resolve_write_log,
    _sync_labels_and_ledger,
    _try_nonfatal_sync,
    _write_log_path,
    fold_issue_for_command,
    hydrate_and_fold_issue,
    hydrate_issue_prs,
    load_config,
    query_host_sessions_for_eval,
    record_entry,
    resolve_expected_base_branch,
    resolve_target_repo,
)

__all__ = [
    "CommitStageError",
    "FakeForge",
    "GitContext",
    "GuardDecision",
    "GuardScope",
    "JsonlWriteLogStore",
    "MergePendingStore",
    "MultiRepoForge",
    "ReconcileReport",
    "WriteLogAnalysis",
    "WriteLogCorruptedError",
    "WriteLogStore",
    "_append_write_log",
    "_base_branch_matches",
    "_check_stale_merge_confirm_invalidated",
    "_content_digest",
    "_deescape_shell_text",
    "_deterministic_key",
    "_elapsed_seconds_since",
    "_expected_record_key_for_action",
    "_extract_issue_from_action_key",
    "_is_late_before_delivery",
    "_issue_lock_for",
    "_load_write_log",
    "_normalize_exe_name",
    "_recheck_action",
    "_record_reconcile_mismatch_bell",
    "_require_workdir_ctx",
    "_resolve_action_or_issue_ref",
    "_resolve_fallback_dir",
    "_resolve_fq_record",
    "_resolve_pending_store",
    "_resolve_write_log",
    "_split_shell_segments",
    "_sync_labels_and_ledger",
    "_tokenize_segment",
    "_try_nonfatal_sync",
    "_write_log_path",
    "analyze_issue_write_log",
    "build_cli_runtime",
    "build_parser",
    "cmd_ask_downgrade",
    "cmd_brief",
    "cmd_close",
    "cmd_design",
    "cmd_design_check",
    "cmd_design_convert",
    "cmd_design_split",
    "cmd_doctor",
    "cmd_forbidden_session_cmd",
    "cmd_guard",
    "cmd_merge",
    "cmd_new",
    "cmd_next",
    "cmd_patrol",
    "cmd_reask",
    "cmd_receipt",
    "cmd_reconcile",
    "cmd_record",
    "cmd_ruling",
    "cmd_status",
    "cmd_stop",
    "cmd_sync",
    "cmd_template",
    "cmd_void",
    "cmd_where",
    "comment_semantic_hash",
    "commit_pending_duplicates",
    "create_multi_repo_forge",
    "default_workdir",
    "evaluate_guard_command",
    "fold_issue_for_command",
    "hook_script_paths",
    "hydrate_and_fold_issue",
    "hydrate_issue_prs",
    "issue_lock",
    "issue_lock_path",
    "load_config",
    "load_host_profile",
    "main",
    "parse_yaml_document",
    "query_host_sessions_for_eval",
    "reconcile_issue",
    "reconcile_issue_write_log",
    "record_entry",
    "resolve_expected_base_branch",
    "resolve_forge_mode",
    "resolve_git_context",
    "resolve_guard_scope",
    "resolve_loop_storage_dir",
    "resolve_target_repo",
    "resolve_trusted_voided_ids",
    "write_log_path",
]


class _TrackExplicitAction(argparse.Action):
    """Store option value while recording that the user explicitly passed the flag on argv."""

    def __init__(self, option_strings: list[str], dest: str, *, flag_attr: str, **kwargs: Any) -> None:
        self._flag_attr = flag_attr
        super().__init__(option_strings, dest, **kwargs)

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        del parser, option_string
        setattr(namespace, self.dest, values)
        setattr(namespace, self._flag_attr, True)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="loop", description="xxn-lite-loop CLI")
    p.set_defaults(_store_explicit=False, _config_explicit=False)
    p.add_argument(
        "--forge",
        default=None,
        choices=["auto", "fake", "github", "gitlab"],
        help="Forge backend mode (auto|fake|github|gitlab); overrides LOOP_FORGE and config.forge",
    )
    p.add_argument(
        "--store",
        action=_TrackExplicitAction,
        flag_attr="_store_explicit",
        default=os.environ.get("LOOP_STORE", ".fake-forge.json"),
    )
    p.add_argument(
        "--config",
        action=_TrackExplicitAction,
        flag_attr="_config_explicit",
        default=os.environ.get("LOOP_CONFIG", ".loop-config.json"),
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    p_new = sub.add_parser("new")
    p_new.add_argument("--repo", required=True)
    p_new.add_argument("--title", required=True)
    p_new.add_argument("--file", required=True)

    p_rec = sub.add_parser("record")
    p_rec.add_argument("kind")
    p_rec.add_argument("--issue")
    p_rec.add_argument("--action")
    p_rec.add_argument("--file")
    p_rec.add_argument("--body")
    p_rec.add_argument("--key")
    p_rec.add_argument("--stage")
    p_rec.add_argument("--attempt", type=int)
    p_rec.add_argument("--refs")

    p_rcpt = sub.add_parser("receipt")
    p_rcpt.add_argument("--brief", required=True, help="Fully-qualified brief key <repo>#<num>:brief:<unit>#<att>")
    p_rcpt.add_argument("--file", required=True)
    p_rcpt.add_argument("--design-file", dest="design_file")
    p_rcpt.add_argument("--max-chars", dest="max_chars", type=int)
    p_rcpt.add_argument("--detail-link", dest="detail_link")
    p_rcpt.add_argument("--companion-out", dest="companion_out")
    p_rcpt.add_argument("--refs")

    p_rul = sub.add_parser("ruling")
    p_rul.add_argument("--brief", required=True, help="Fully-qualified brief key <repo>#<num>:brief:裁决:...#<att>")
    p_rul.add_argument("--file", required=True)
    p_rul.add_argument("--refs")

    # R5-S1: Keep parsers for `problem` and `ask` so calling them produces clean rc=1 ValidationError
    for sub_kind in ("problem", "ask"):
        p_forb = sub.add_parser(sub_kind)
        p_forb.add_argument("--brief")
        p_forb.add_argument("--file")
        p_forb.add_argument("--refs")

    p_stop = sub.add_parser("stop")
    p_stop.add_argument("--action", required=True)
    p_stop.add_argument("--issue")

    p_pat = sub.add_parser("patrol")
    p_pat.add_argument("--issue")
    p_pat.add_argument("--ignore-grace", action="store_true")

    p_reask = sub.add_parser("reask")
    p_reask.add_argument("--ask", required=True, help="Fully-qualified ask key <repo>#<num>:ask:入口:...")

    p_dg = sub.add_parser("ask-downgrade")
    p_dg.add_argument("--issue", required=True)
    p_dg.add_argument("--to", required=True, choices=["直行", "定型", "实证"])

    p_void = sub.add_parser("void")
    p_void.add_argument("--issue", required=True)
    p_void.add_argument("--comment", required=True, type=int)
    p_void.add_argument("--reason", required=True)

    p_br = sub.add_parser("brief")
    p_br.add_argument("--action")
    p_br.add_argument("--issue")
    p_br.add_argument("--stage", default="")
    p_br.add_argument("--attempt", type=int, default=1)
    p_br.add_argument("--session", choices=["阶段", "修复", "裁决", "跟进", "复盘"])
    p_br.add_argument("--key")
    p_br.add_argument("--refs", default="")
    p_br.add_argument("--title")
    p_br.add_argument("--workdir")

    p_des = sub.add_parser("design")
    p_des.add_argument("--issue", required=True)
    p_des.add_argument("--file", required=True)
    p_des.add_argument("--origin")
    p_des.add_argument("--stage")
    p_des.add_argument("--max-chars", dest="max_chars", type=int)
    p_des.add_argument("--detail-link", dest="detail_link")
    p_des.add_argument("--companion-out", dest="companion_out")

    p_mg = sub.add_parser("merge")
    p_mg.add_argument("--action", required=True)
    p_mg.add_argument("--issue")

    p_cl = sub.add_parser("close")
    p_cl.add_argument("--action")
    p_cl.add_argument("--issue")
    p_cl.add_argument("--result", choices=["完成", "暂停", "放弃"])
    p_cl.add_argument("--reason")
    p_cl.add_argument("--at-stage")

    p_sy = sub.add_parser("sync", allow_abbrev=False)
    p_sy.add_argument("--issue")
    p_sy.add_argument("--cleanup-obsolete-prs", action="store_true")

    p_st = sub.add_parser("status")
    p_st.add_argument("--issue")
    p_st.add_argument("--json", action="store_true")
    p_st.add_argument("--include-ended", action="store_true")

    p_nx = sub.add_parser("next")
    p_nx.add_argument("--issue")
    p_nx.add_argument("--json", action="store_true")

    p_gd = sub.add_parser("guard", allow_abbrev=False)
    p_gd.add_argument("--shell", default="auto", choices=["auto", "posix", "powershell", "cmd"])
    p_gd.add_argument("--session-root", dest="session_root", default=None)
    p_gd.add_argument("--require-session-root", dest="require_session_root", action="store_true")
    p_gd.add_argument("--stdin-json", dest="stdin_json", action="store_true")
    p_gd.add_argument("--print-hook-paths", dest="print_hook_paths", action="store_true")
    p_gd.add_argument("command", nargs=argparse.REMAINDER)

    p_wh = sub.add_parser("where")
    p_wh.add_argument("--issue", required=True)

    p_rc = sub.add_parser("reconcile")
    p_rc.add_argument("--issue")

    p_doc = sub.add_parser("doctor", allow_abbrev=False)
    p_doc.add_argument("--capabilities", dest="capabilities", default=None)
    p_doc.add_argument("--cap", dest="cap", action="append", default=[])
    p_doc.add_argument("--strict-host", dest="strict_host", action="store_true")
    p_doc.add_argument("--write-host-yaml", dest="write_host_yaml", action="store_true")
    p_doc.add_argument("--format", dest="format", choices=["json", "text"], default="json")

    p_dc = sub.add_parser("design-check")
    p_dc.add_argument("--file", required=True)
    p_dc.add_argument("--repos")
    p_dc.add_argument("--json", action="store_true")

    p_dv = sub.add_parser("design-convert", allow_abbrev=False)
    p_dv.add_argument("--file", required=True)
    p_dv.add_argument("--source-link", dest="source_link", required=True)
    p_dv.add_argument("--title")
    p_dv.add_argument("--repo")
    p_dv.add_argument("--repos")
    p_dv.add_argument("--finalized")
    p_dv.add_argument("--out")
    p_dv.add_argument("--max-chars", dest="max_chars", type=int)
    p_dv.add_argument("--detail-link", dest="detail_link")
    p_dv.add_argument("--companion-out", dest="companion_out")
    p_dv.add_argument("--json", action="store_true")

    p_ds = sub.add_parser("design-split", allow_abbrev=False)
    p_ds.add_argument("--file", required=True)
    p_ds.add_argument("--max-chars", dest="max_chars", type=int, required=True)
    p_ds.add_argument("--detail-link", dest="detail_link", required=True)
    p_ds.add_argument("--out-body", dest="out_body")
    p_ds.add_argument("--out-companion", dest="out_companion")
    p_ds.add_argument("--json", action="store_true")

    p_tpl = sub.add_parser("template")
    p_tpl.add_argument("name", choices=["design", "brief", "receipt", "ruling", "bell"])
    p_tpl.add_argument("--repo-dir", dest="repo_dir")
    p_tpl.add_argument("--validate", action="store_true")
    p_tpl.add_argument("--file")
    p_tpl.add_argument("--session")
    p_tpl.add_argument("--unit")
    p_tpl.add_argument("--json", action="store_true")

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.cmd == "guard":
            return cmd_guard(args)
        if args.cmd == "doctor":
            return cmd_doctor(args)
        if args.cmd == "design-check":
            return cmd_design_check(args)
        if args.cmd == "design-convert":
            return cmd_design_convert(args)
        if args.cmd == "design-split":
            return cmd_design_split(args)
        if args.cmd == "template":
            return cmd_template(args)
        if args.cmd in {"problem", "ask"}:
            return cmd_forbidden_session_cmd(args.cmd)

        runtime = build_cli_runtime(args, fake_forge_cls=FakeForge, config_loader=load_config)
        config = runtime.config
        forge = runtime.forge
        host_store = runtime.host_store
        write_log = runtime.write_log

        if args.cmd == "new":
            return cmd_new(args, forge, config, write_log=write_log)
        if args.cmd == "record":
            return cmd_record(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "receipt":
            return cmd_receipt(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "ruling":
            return cmd_ruling(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "stop":
            return cmd_stop(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "patrol":
            return cmd_patrol(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "reask":
            return cmd_reask(args, forge, config, write_log=write_log)
        if args.cmd == "ask-downgrade":
            return cmd_ask_downgrade(args, forge, config, write_log=write_log)
        if args.cmd == "void":
            return cmd_void(args, forge, config, write_log=write_log)
        if args.cmd == "brief":
            return cmd_brief(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "design":
            return cmd_design(args, forge, config, write_log=write_log)
        if args.cmd == "merge":
            return cmd_merge(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "close":
            return cmd_close(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "sync":
            return cmd_sync(args, forge, config, write_log=write_log)
        if args.cmd == "status":
            return cmd_status(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "next":
            return cmd_next(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "where":
            return cmd_where(args, forge, config, write_log=write_log)
        if args.cmd == "reconcile":
            return cmd_reconcile(args, forge, config, write_log=write_log)
    except CommitStageError as exc:
        payload: dict[str, Any] = {
            "status": "待重试" if exc.exit_code == 3 else "部分提交失败",
            "exit_code": exc.exit_code,
            "stage": exc.stage,
            "issue": exc.issue_ref,
            "error": str(exc),
            "recovery": exc.recovery,
        }
        if exc.landed_comment_ids:
            payload["landed_comment_ids"] = exc.landed_comment_ids
            if len(exc.landed_comment_ids) == 1:
                payload["comment_id"] = exc.landed_comment_ids[0]
        if exc.details:
            payload.update(exc.details)
        payload_json = json.dumps(payload, ensure_ascii=False)
        print(f"ERROR: {exc}", file=sys.stderr)
        print(payload_json, file=sys.stderr)
        print(payload_json)
        return exc.exit_code
    except (ForgeNetworkError, ForgeRateLimitError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 3
    except (
        ForgeError,
        ValidationError,
        WriteLogCorruptedError,
        TimeoutError,
        KeyError,
        ValueError,
        OSError,
    ) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
