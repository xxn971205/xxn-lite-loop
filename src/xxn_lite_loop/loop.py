#!/usr/bin/env python3
"""Thin CLI entrypoint for xxn-lite-loop (aligned to ch5-r5 / Blueprint §3.1)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from . import __version__

__all__ = ["build_parser", "main"]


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
    p = argparse.ArgumentParser(
        prog="loop",
        description="xxn-lite-loop CLI",
        epilog="首次使用或不知道下一步：运行 loop help（只读向导）",
        allow_abbrev=False,
    )
    p.set_defaults(_store_explicit=False, _config_explicit=False)
    p.add_argument("--version", action="version", version=f"xxn-lite-loop {__version__}")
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
    p.add_argument(
        "--host-sessions",
        dest="host_sessions",
        default=None,
        help="Path to neutral H6 host sessions JSON snapshot (overrides XXN_LOOP_HOST_SESSIONS)",
    )
    p.add_argument(
        "--host-terminate-cmd",
        dest="host_terminate_cmd",
        default=None,
        help="Host-neutral H9 session termination command (overrides XXN_LOOP_HOST_TERMINATE_CMD)",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    def _add_sub(parent_sub: Any, name: str, **kwargs: Any) -> argparse.ArgumentParser:
        kwargs.setdefault("allow_abbrev", False)
        return parent_sub.add_parser(name, **kwargs)

    p_new = _add_sub(sub, "new")
    p_new.add_argument("--repo", required=True)
    p_new.add_argument("--title", required=True)
    p_new.add_argument("--file", required=True)
    p_new.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_rec = _add_sub(
        sub,
        "record",
        description="写入 Loop 结构化记录（--file 同时支持 YAML frontmatter 与纯 JSON 对象）",
        epilog="查看与离线校验模板：loop template <plan|confirm|receipt|ruling|retro> [--validate --file <路径>]",
    )
    p_rec.add_argument("kind")
    p_rec.add_argument("--issue")
    p_rec.add_argument("--action")
    p_rec.add_argument("--file", help="记录文件路径，支持 YAML frontmatter（---）或纯 JSON 对象（{...}）；可运行 loop template plan|confirm 获取示例")
    p_rec.add_argument("--body")
    p_rec.add_argument("--key")
    p_rec.add_argument("--stage")
    p_rec.add_argument("--attempt", type=int)
    p_rec.add_argument("--refs")
    p_rec.add_argument("--repo-dir", dest="repo_dir")
    p_rec.add_argument("--claim")
    p_rec.add_argument("--no-apply-preferences", dest="no_apply_preferences", action="store_true")
    p_rec.add_argument("--json", action="store_true", help="Output structured JSON including wakeup signals")

    p_rcpt = _add_sub(sub, "receipt")
    p_rcpt.add_argument("--brief", required=True, help="Fully-qualified brief key <repo>#<num>:brief:<unit>#<att>")
    p_rcpt.add_argument("--file", required=True)
    p_rcpt.add_argument("--design-file", dest="design_file")
    p_rcpt.add_argument("--max-chars", dest="max_chars", type=int)
    p_rcpt.add_argument("--detail-link", dest="detail_link")
    p_rcpt.add_argument("--companion-out", dest="companion_out")
    p_rcpt.add_argument("--refs")
    p_rcpt.add_argument("--claim")
    p_rcpt.add_argument("--json", action="store_true", help="Output structured JSON")

    p_rul = _add_sub(sub, "ruling")
    p_rul.add_argument("--brief", required=True, help="Fully-qualified brief key <repo>#<num>:brief:裁决:...#<att>")
    p_rul.add_argument("--file", required=True)
    p_rul.add_argument("--refs")
    p_rul.add_argument("--claim")
    p_rul.add_argument("--json", action="store_true", help="Output structured JSON")

    p_clm = _add_sub(sub, "claim")
    p_clm.add_argument("--brief", help="Fully-qualified brief key <repo>#<num>:brief:<unit>#<att>")
    p_clm.add_argument("--join", help="Active root claim ID for multi-repo secondary worktree join")
    p_clm.add_argument("--resume-claim", dest="resume_claim", help="Existing logged active claim ID to resume index/marker")
    p_clm.add_argument("--release", action="store_true", help="Release local claim marker for a stopped brief")
    p_clm.add_argument("--claim", help="Explicit claim ID (for --release)")
    p_clm.add_argument("--repo", help="Explicit repository slug")
    p_clm.add_argument("--mode", choices=["worktree", "light"], default=None)
    p_clm.add_argument("--json", action="store_true")

    # R5-S1: Keep parsers for `problem` and `ask` so calling them produces clean rc=1 ValidationError
    for sub_kind in ("problem", "ask"):
        p_forb = _add_sub(sub, sub_kind)
        p_forb.add_argument("--brief")
        p_forb.add_argument("--file")
        p_forb.add_argument("--refs")

    p_stop = _add_sub(sub, "stop")
    p_stop.add_argument("--action", required=True)
    p_stop.add_argument("--issue")
    p_stop.add_argument("--json", action="store_true", help="Output structured JSON")

    p_pat = _add_sub(sub, "patrol")
    p_pat.add_argument("--issue")
    p_pat.add_argument("--ignore-grace", action="store_true")
    p_pat.add_argument("--dry-run", dest="dry_run", action="store_true")
    p_pat.add_argument("--record-finding", dest="record_finding", choices=["失联", "偏离", "轮数过多"])
    p_pat.add_argument("--target")
    p_pat.add_argument("--obs-id", dest="obs_id")
    p_pat.add_argument("--observed-at", dest="observed_at")
    p_pat.add_argument("--evidence")
    p_pat.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_reask = _add_sub(sub, "reask")
    p_reask.add_argument("--ask", required=True, help="Fully-qualified ask key <repo>#<num>:ask:入口:... or ask:合并主分支:...")
    p_reask.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_dg = _add_sub(sub, "ask-downgrade")
    p_dg.add_argument("--issue", required=True)
    p_dg.add_argument("--to", required=True, choices=["直行", "定型", "实证"])
    p_dg.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_void = _add_sub(sub, "void")
    p_void.add_argument("--issue", required=True)
    p_void.add_argument("--comment", required=True, type=int)
    p_void.add_argument("--reason", required=True)
    p_void.add_argument("--json", action="store_true", help="Output structured JSON including wakeup signals")

    p_br = _add_sub(sub, "brief")
    p_br.add_argument("--action")
    p_br.add_argument("--issue")
    p_br.add_argument("--stage", default="")
    p_br.add_argument("--attempt", type=int, default=1)
    p_br.add_argument("--session", choices=["阶段", "修复", "裁决", "跟进", "复盘"])
    p_br.add_argument("--key")
    p_br.add_argument("--refs", default="")
    p_br.add_argument("--title")
    p_br.add_argument("--workdir")
    p_br.add_argument("--json", action="store_true", help="Output structured JSON")

    p_des = _add_sub(sub, "design")
    p_des.add_argument("--issue", required=True)
    p_des.add_argument("--file", required=True)
    p_des.add_argument("--origin")
    p_des.add_argument("--stage")
    p_des.add_argument("--refs")
    p_des.add_argument("--max-chars", dest="max_chars", type=int)
    p_des.add_argument("--detail-link", dest="detail_link")
    p_des.add_argument("--companion-out", dest="companion_out")
    p_des.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_mg = _add_sub(sub, "merge")
    p_mg.add_argument("--action")
    p_mg.add_argument("--mainline", action="store_true")
    p_mg.add_argument("--issue")
    p_mg.add_argument("--repo")
    p_mg.add_argument("--pr")
    p_mg.add_argument("--merge-method", dest="merge_method", choices=["merge", "squash", "rebase"], default=None)
    p_mg.add_argument("--json", action="store_true")

    p_pr = _add_sub(sub, "pr")
    pr_sub = p_pr.add_subparsers(dest="pr_action", required=True)
    p_prc = _add_sub(pr_sub, "create")
    p_prc.add_argument("--brief", required=True, help="Fully-qualified brief key <repo>#<num>:brief:<unit>#<att>")
    p_prc.add_argument("--title", required=True)
    pr_body_grp = p_prc.add_mutually_exclusive_group()
    pr_body_grp.add_argument("--body")
    pr_body_grp.add_argument("--body-file", dest="body_file")
    p_prc.add_argument("--claim")
    p_prc.add_argument("--json", action="store_true")

    p_cl = _add_sub(sub, "close")
    p_cl.add_argument("--action")
    p_cl.add_argument("--issue")
    p_cl.add_argument("--result", choices=["完成", "暂停", "放弃"])
    p_cl.add_argument("--reason")
    p_cl.add_argument("--at-stage")
    p_cl.add_argument("--all-steps", dest="all_steps", action="store_true", help="Single-lock stepwise close execution following Table A4")
    p_cl.add_argument("--json", action="store_true", help="Output structured JSON")

    p_sy = _add_sub(sub, "sync")
    p_sy.add_argument("--issue")
    p_sy.add_argument("--cleanup-obsolete-prs", action="store_true")
    p_sy.add_argument("--adopt-log", dest="adopt_log", action="store_true")
    p_sy.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_st = _add_sub(sub, "status")
    p_st.add_argument("--issue")
    p_st.add_argument("--json", action="store_true")
    p_st.add_argument("--include-ended", action="store_true")

    p_nx = _add_sub(sub, "next")
    p_nx.add_argument("--issue")
    p_nx.add_argument("--json", action="store_true")

    p_gd = _add_sub(sub, "guard")
    p_gd.add_argument("--shell", default="auto", choices=["auto", "posix", "powershell", "cmd"])
    p_gd.add_argument("--protocol", dest="protocol", default=None, choices=["auto", "cli", "exit-code", "decision-json"])
    p_gd.add_argument("--session-root", dest="session_root", default=None)
    p_gd.add_argument("--require-session-root", dest="require_session_root", action="store_true")
    p_gd.add_argument("--stdin-json", dest="stdin_json", action="store_true")
    p_gd.add_argument("--print-hook-paths", dest="print_hook_paths", action="store_true")
    p_gd.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    p_gd.add_argument("command", nargs=argparse.REMAINDER)

    p_wh = _add_sub(sub, "where")
    p_wh.add_argument("--issue", required=True)
    p_wh.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_rc = _add_sub(sub, "reconcile")
    p_rc.add_argument("--issue")
    p_rc.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_doc = _add_sub(sub, "doctor")
    p_doc.add_argument("--format", dest="format", choices=["json", "text"], default="json")
    p_doc.add_argument("--json", dest="json_flag", action="store_true")

    p_cfg = _add_sub(sub, "config")
    p_cfg.add_argument("action", choices=["show", "check", "plan-defaults", "template"])
    p_cfg.add_argument("--repo-dir", dest="repo_dir")
    p_cfg.add_argument("--scope", choices=["personal", "repo", "json"], default="personal")
    p_cfg.add_argument("--json", action="store_true")

    p_init = _add_sub(sub, "init")
    p_init.add_argument("--repo-dir", dest="repo_dir")
    p_init.add_argument("--env-only", dest="env_only", action="store_true")
    p_init.add_argument("--repo")
    p_init.add_argument("--forge", dest="init_forge", choices=["github", "gitlab"])
    p_init.add_argument("--host")
    p_init.add_argument("--owner")
    p_init.add_argument("--mode", choices=["single", "multi"])
    p_init.add_argument("--extra-repo", dest="extra_repo", action="append", default=[])
    p_init.add_argument("--allow-no-ci", dest="allow_no_ci", choices=["yes", "no"])
    p_init.add_argument("--merge-method", dest="merge_method", choices=["merge", "squash", "rebase"], default=None)
    p_init.add_argument("--verify-cmd", dest="verify_cmd")
    p_init.add_argument("--confirm", "--yes", dest="confirm", action="store_true")
    p_init.add_argument("--dry-run", dest="dry_run", action="store_true")
    p_init.add_argument("--json", action="store_true")

    p_fol = _add_sub(sub, "follow")
    fol_sub = p_fol.add_subparsers(dest="follow_action", required=True)
    p_fcur = _add_sub(fol_sub, "cursor")
    p_fcur.add_argument("--issue", required=True)
    p_fcur.add_argument("--group")
    p_fcur.add_argument("--expected-cursor", "--expected-git-cursor", dest="expected_cursor")
    p_fcur.add_argument("--save-poll-cursor", dest="save_poll_cursor")
    p_fcur.add_argument("--claim")
    p_fcur.add_argument("--json", action="store_true")
    p_fchk = _add_sub(fol_sub, "check-reply")
    p_fchk.add_argument("--issue", required=True)
    p_fchk.add_argument("--group")
    p_fchk.add_argument("--file", required=True)
    p_fchk.add_argument("--scenario", choices=["normal", "need-confirm", "defect-triage", "tech-sync"], default="normal")
    p_fchk.add_argument("--markdown", action="store_true")
    p_fchk.add_argument("--reply-to", dest="reply_to")
    p_fchk.add_argument("--reply-in-thread", dest="reply_in_thread", action="store_true")
    p_fchk.add_argument("--json", action="store_true")
    p_fsnd = _add_sub(fol_sub, "send")
    p_fsnd.add_argument("--issue", required=True)
    p_fsnd.add_argument("--group", required=True)
    p_fsnd.add_argument("--file", required=True)
    p_fsnd.add_argument("--scenario", choices=["normal", "need-confirm", "defect-triage", "tech-sync"], required=True)
    p_fsnd.add_argument("--expected-sha256", dest="expected_sha256", default=None)
    p_fsnd.add_argument("--idempotency-key", dest="idempotency_key", default=None)
    p_fsnd.add_argument("--dry-run", dest="dry_run", action="store_true")
    p_fsnd.add_argument("--markdown", action="store_true")
    p_fsnd.add_argument("--reply-to", dest="reply_to")
    p_fsnd.add_argument("--reply-in-thread", dest="reply_in_thread", action="store_true")
    p_fsnd.add_argument("--claim")
    p_fsnd.add_argument("--json", action="store_true")
    p_fpol = _add_sub(fol_sub, "poll")
    p_fpol.add_argument("--issue", required=True)
    p_fpol.add_argument("--group")
    p_fpol.add_argument("--limit", type=int, default=50)
    p_fpol.add_argument("--save-empty-cursor", dest="save_empty_cursor", action="store_true")
    p_fpol.add_argument("--quiet-if-empty", dest="quiet_if_empty", action="store_true")
    p_fpol.add_argument("--claim")
    p_fpol.add_argument("--json", action="store_true")
    p_fmed = _add_sub(fol_sub, "fetch-media")
    p_fmed.add_argument("--issue", required=True)
    p_fmed.add_argument("--group")
    p_fmed.add_argument("--message-id", dest="message_id", required=True)
    p_fmed.add_argument("--file-key", dest="file_key", required=True)
    p_fmed.add_argument("--type", dest="media_type", choices=["image"], default="image")
    p_fmed.add_argument("--max-bytes", dest="max_bytes", type=int, default=10_485_760)
    p_fmed.add_argument("--claim")
    p_fmed.add_argument("--json", action="store_true")

    p_dc = _add_sub(sub, "design-check")
    p_dc.add_argument("--file", required=True)
    p_dc.add_argument("--repos")
    p_dc.add_argument("--json", action="store_true")

    p_dv = _add_sub(sub, "design-convert")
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

    p_ds = _add_sub(sub, "design-split")
    p_ds.add_argument("--file", required=True)
    p_ds.add_argument("--max-chars", dest="max_chars", type=int, required=True)
    p_ds.add_argument("--detail-link", dest="detail_link", required=True)
    p_ds.add_argument("--out-body", dest="out_body")
    p_ds.add_argument("--out-companion", dest="out_companion")
    p_ds.add_argument("--json", action="store_true")

    p_tpl = _add_sub(sub, "template")
    p_tpl.add_argument("name", choices=["design", "brief", "receipt", "ruling", "bell", "plan", "confirm", "retro"])
    p_tpl.add_argument("--repo-dir", dest="repo_dir")
    p_tpl.add_argument("--validate", action="store_true")
    p_tpl.add_argument("--file")
    p_tpl.add_argument("--brief", help="Fully-qualified brief key <repo>#<num>:brief:<unit>#<att> for offline validation")
    p_tpl.add_argument("--session")
    p_tpl.add_argument("--unit")
    p_tpl.add_argument("--json", action="store_true")

    p_hlp = _add_sub(sub, "help")
    p_hlp.add_argument("--issue")
    p_hlp.add_argument("--include-ended", action="store_true")
    p_hlp.add_argument(
        "--topic",
        choices=["auto", "next", "stuck", "config", "partner", "skills"],
        default="auto",
    )
    p_hlp.add_argument("--question")
    p_hlp.add_argument("--skill")
    p_hlp.add_argument("--skills", action="store_true")
    p_hlp.add_argument("--repo-dir", dest="repo_dir")
    p_hlp.add_argument("--json", action="store_true")

    p_ret = _add_sub(sub, "retro")
    ret_sub = p_ret.add_subparsers(dest="retro_action", required=True)

    p_rmet = _add_sub(ret_sub, "metrics")
    p_rmet.add_argument("--issue", action="append", default=[])
    p_rmet.add_argument("--all-ended", dest="all_ended", action="store_true")
    p_rmet.add_argument("--repo-dir", dest="repo_dirs", action="append", default=[])
    p_rmet.add_argument("--json", action="store_true")

    p_rval = _add_sub(ret_sub, "validate")
    p_rval.add_argument("--file", required=True)
    p_rval.add_argument("--json", action="store_true")

    p_rred = _add_sub(ret_sub, "redact")
    p_rred.add_argument("--file", required=True)
    p_rred.add_argument("--issue", action="append", default=[])
    p_rred.add_argument("--redact-config", dest="redact_config", action="append", default=[])
    p_rred.add_argument("--repo-dir", dest="repo_dirs", action="append", default=[])
    p_rred.add_argument("--check", action="store_true")
    p_rred.add_argument("--out")
    p_rred.add_argument("--claim")
    p_rred.add_argument("--json", action="store_true")

    p_rapp = _add_sub(ret_sub, "apply")
    p_rapp.add_argument("--plan", required=True)
    p_rapp.add_argument("--approval", default=None)
    p_rapp.add_argument("--issue", action="append", default=[])
    p_rapp.add_argument("--redact-config", dest="redact_config", action="append", default=[])
    p_rapp.add_argument("--repo-dir", dest="repo_dirs", action="append", default=[])
    p_rapp.add_argument("--loop-repo", dest="loop_repo")
    p_rapp.add_argument("--out-dir", dest="out_dir")
    p_rapp.add_argument("--dry-run", dest="dry_run", action="store_true")
    p_rapp.add_argument("--json", action="store_true")

    return p


def _dispatch_offline_cmd(args: argparse.Namespace) -> int | None:
    if args.cmd == "guard":
        from .guard import cmd_guard

        return cmd_guard(args)
    if args.cmd == "doctor":
        from .doctor import cmd_doctor

        return cmd_doctor(args)
    if args.cmd == "config":
        if getattr(args, "action", None) == "template":
            from .config_template import cmd_config_template

            return cmd_config_template(args)
        from .config_layers import cmd_config

        return cmd_config(args)
    if args.cmd == "init":
        from .init_wizard import cmd_init

        return cmd_init(args)
    if args.cmd == "design-check":
        from .commands_template import cmd_design_check

        return cmd_design_check(args)
    if args.cmd == "design-convert":
        from .commands_template import cmd_design_convert

        return cmd_design_convert(args)
    if args.cmd == "design-split":
        from .commands_template import cmd_design_split

        return cmd_design_split(args)
    if args.cmd == "template":
        from .commands_template import cmd_template

        return cmd_template(args)
    if args.cmd == "help":
        from .loop_help import cmd_help

        return cmd_help(args)
    if args.cmd in {"problem", "ask"}:
        from .commands_session import cmd_forbidden_session_cmd

        return cmd_forbidden_session_cmd(args.cmd)
    return None


def _find_guard_subcmd_args(raw_argv: list[str]) -> list[str] | None:
    i = 0
    while i < len(raw_argv):
        tok = raw_argv[i]
        if tok in {"--store", "--config", "--forge", "--host-sessions", "--host-terminate-cmd"}:
            i += 2
            continue
        if any(tok.startswith(f"{f}=") for f in ("--store", "--config", "--forge", "--host-sessions", "--host-terminate-cmd")):
            i += 1
            continue
        if tok.startswith("-"):
            return None
        return raw_argv[i + 1 :] if tok == "guard" else None
    return None


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    guard_tail = _find_guard_subcmd_args(raw_argv)
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        if guard_tail is not None and exc.code not in (0, None):
            from .guard_hook import emit_guard_fail_closed, extract_guard_protocol_from_argv

            proto = extract_guard_protocol_from_argv(guard_tail)
            return emit_guard_fail_closed(proto, f"loop guard 参数解析失败（exit={exc.code}）")
        raise

    try:
        offline_rc = _dispatch_offline_cmd(args)
        if offline_rc is not None:
            return offline_rc
    except Exception as exc:
        if args.cmd == "guard":
            from .guard_hook import emit_guard_fail_closed, extract_guard_protocol_from_argv

            proto = extract_guard_protocol_from_argv(guard_tail or [])
            return emit_guard_fail_closed(proto, str(exc))
        if isinstance(exc, (TimeoutError, KeyError, ValueError, OSError)):
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        raise

    from .forge import ForgeError, ForgeNetworkError, ForgeRateLimitError
    from .forge_factory import build_cli_runtime
    from .retro_redact import RedactionBlockedError
    from .schema import ValidationError
    from .store import FakeForge
    from .write_log import WriteLogCorruptedError
    from .write_ops import CommitStageError, load_config

    try:
        if args.cmd == "retro":
            from .commands_retro import cmd_retro

            return cmd_retro(args)

        runtime = build_cli_runtime(args, fake_forge_cls=FakeForge, config_loader=load_config)
        config = runtime.config
        forge = runtime.forge
        host_store = runtime.host_store
        write_log = runtime.write_log

        if args.cmd in {"new", "record", "reask", "ask-downgrade", "void", "design", "sync", "status", "next"}:
            from . import commands_partner

            if args.cmd == "new":
                return commands_partner.cmd_new(args, forge, config, write_log=write_log)
            if args.cmd == "record":
                return commands_partner.cmd_record(args, forge, config, write_log=write_log, host_store=host_store)
            if args.cmd == "reask":
                return commands_partner.cmd_reask(args, forge, config, write_log=write_log)
            if args.cmd == "ask-downgrade":
                return commands_partner.cmd_ask_downgrade(args, forge, config, write_log=write_log)
            if args.cmd == "void":
                return commands_partner.cmd_void(args, forge, config, write_log=write_log)
            if args.cmd == "design":
                return commands_partner.cmd_design(args, forge, config, write_log=write_log)
            if args.cmd == "sync":
                return commands_partner.cmd_sync(args, forge, config, write_log=write_log)
            if args.cmd == "status":
                return commands_partner.cmd_status(args, forge, config, write_log=write_log, host_store=host_store)
            return commands_partner.cmd_next(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd in {"ruling", "stop", "brief", "close"}:
            from . import commands_session

            if args.cmd == "ruling":
                return commands_session.cmd_ruling(args, forge, config, write_log=write_log, host_store=host_store)
            if args.cmd == "stop":
                return commands_session.cmd_stop(args, forge, config, write_log=write_log, host_store=host_store)
            if args.cmd == "brief":
                return commands_session.cmd_brief(args, forge, config, write_log=write_log, host_store=host_store)
            return commands_session.cmd_close(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "patrol":
            from .patrol import cmd_patrol

            return cmd_patrol(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "receipt":
            from .receipt import cmd_receipt

            return cmd_receipt(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "claim":
            from .commands_claim import cmd_claim

            return cmd_claim(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "merge":
            from .commands_merge import cmd_merge

            return cmd_merge(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "pr":
            from .commands_pr import cmd_pr

            return cmd_pr(args, forge, config, write_log=write_log)
        if args.cmd == "where":
            from .tooling import cmd_where

            return cmd_where(args, forge, config, write_log=write_log)
        if args.cmd == "reconcile":
            from .reconcile import cmd_reconcile

            return cmd_reconcile(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "follow":
            from .action_recheck import fold_issue_for_command
            from .follow import cmd_follow
            from .write_log import file_lock

            return cmd_follow(
                args, forge, config, write_log=write_log, fold_issue_fn=fold_issue_for_command, file_lock_fn=file_lock,
            )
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
    except RedactionBlockedError as exc:
        payload = {
            "ok": False,
            "status": "脱敏阻断",
            "exit_code": 2,
            "error": str(exc),
            "violations": list(exc.violations),
        }
        print(f"ERROR: {exc}", file=sys.stderr)
        print(json.dumps(payload, ensure_ascii=False))
        return 2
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
