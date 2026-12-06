"""Mechanical extraction of `loop guard`, `loop where`, and `loop doctor` (zero logic changes; reserved for #7)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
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
from .schema import (
    AUTO_CLOSE_RE,
    active_loop_home,
    canonicalize_posix_path,
    extract_loop_rel_path,
    is_windows_style_path,
    parse_loop_workdir,
    to_windows_extended_path,
)
from .write_log import WriteLogStore
from .write_ops import fold_issue_for_command, load_config

__all__ = [
    "_GH_WRITE_SUBCMDS",
    "_GLAB_WRITE_SUBCMDS",
    "_LOOP_READONLY_CMDS",
    "_split_shell_segments",
    "_deescape_shell_text",
    "_normalize_exe_name",
    "_tokenize_segment",
    "evaluate_guard_command",
    "cmd_guard",
    "cmd_where",
    "cmd_doctor",
]

# ---------------------------------------------------------------------------
# R5-P2: `loop guard`, `loop where`, `loop doctor`
# ---------------------------------------------------------------------------

_GH_WRITE_SUBCMDS = {
    ("issue", "comment"), ("issue", "close"), ("issue", "create"), ("issue", "edit"), ("issue", "reopen"), ("issue", "delete"),
    ("pr", "merge"), ("pr", "close"), ("pr", "create"), ("pr", "edit"), ("pr", "comment"), ("pr", "review"), ("pr", "reopen"),
    ("release", "create"), ("release", "delete"),
}
_GLAB_WRITE_SUBCMDS = {
    ("issue", "note"), ("issue", "close"), ("issue", "create"), ("issue", "update"), ("issue", "reopen"), ("issue", "delete"),
    ("mr", "merge"), ("mr", "close"), ("mr", "create"), ("mr", "note"), ("mr", "update"), ("mr", "approve"), ("mr", "reopen"),
}
_LOOP_READONLY_CMDS = {
    "next",
    "status",
    "where",
    "reconcile",
    "doctor",
    "guard",
    "design-check",
    "design-convert",
    "design-split",
    "template",
    "--help",
    "-h",
    "help",
}
_DESIGN_WRITE_FLAGS = ("--out", "--out-body", "--out-companion", "--companion-out")


def _has_design_write_flag(cmd_tokens: list[str]) -> bool:
    for tok in cmd_tokens:
        if tok in _DESIGN_WRITE_FLAGS:
            return True
        if any(tok.startswith(f"{flag}=") for flag in _DESIGN_WRITE_FLAGS):
            return True
    return False


def _split_shell_segments(cmd_text: str) -> list[str]:
    """Split a command string on unquoted `;`, `&&`, `||`, `|`, and newlines."""
    segments: list[str] = []
    buf: list[str] = []
    in_quote: str | None = None
    i = 0
    n = len(cmd_text)
    while i < n:
        ch = cmd_text[i]
        if in_quote:
            buf.append(ch)
            if ch == in_quote:
                in_quote = None
            elif ch in ("\\", "`") and i + 1 < n:
                buf.append(cmd_text[i + 1])
                i += 1
            i += 1
            continue
        if ch in ('"', "'"):
            in_quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in (";", "\n"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue
        if ch == "&" and i + 1 < n and cmd_text[i + 1] == "&":
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 2
            continue
        if ch == "|":
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 2 if (i + 1 < n and cmd_text[i + 1] == "|") else 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _deescape_shell_text(seg: str, shell: str) -> str:
    s = seg.strip()
    if shell in ("cmd", "auto"):
        # Remove cmd caret escapes like g^h -> gh, g^i^t -> git
        s = re.sub(r"\^([A-Za-z0-9._:/\\-])", r"\1", s)
    if shell in ("powershell", "auto"):
        # Remove PowerShell backtick escapes like g`h -> gh, I`nvoke-RestMethod -> Invoke-RestMethod
        s = re.sub(r"`([A-Za-z0-9._:/\\-])", r"\1", s)
    return s


def _normalize_exe_name(token: str) -> str:
    t = token.strip().strip('"').strip("'")
    base = re.split(r"[\\/]", t)[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".ps1"):
        if base.endswith(ext):
            base = base[: -len(ext)]
            break
    return base


def _tokenize_segment(seg: str) -> list[str]:
    try:
        return shlex.split(seg, posix=True)
    except ValueError:
        return seg.split()


def evaluate_guard_command(
    cmd_text: str,
    role: str | None,
    unit_id: str | None = None,
    shell: str = "auto",
) -> tuple[bool, str, str]:
    """R5-P2: Pure string-level guard evaluator for POSIX, PowerShell, and cmd.
    Returns (allowed, reason, hint)."""
    if not cmd_text or not cmd_text.strip():
        return True, "空命令放行", ""

    for raw_seg in _split_shell_segments(cmd_text):
        seg = _deescape_shell_text(raw_seg, shell)
        if not seg:
            continue

        # Detect PowerShell dynamic call `& $var` or `iex` / `Invoke-Expression`
        if re.match(r"^&\s*\$", seg):
            return False, "拦截 PowerShell 变量间接调用（& $var）", "请直接执行明确的只读或授权 loop 命令"
        if re.match(r"^(?:invoke-expression|iex)\b", seg, re.IGNORECASE):
            return False, "拦截 PowerShell 动态执行（Invoke-Expression/iex）", "禁止绕过守门动态拼接执行，请直接调用授权 loop 命令"

        # Unwrap PowerShell `& <cmd> ...`
        if re.match(r"^&\s+", seg):
            inner = re.sub(r"^&\s+", "", seg, count=1).strip()
            ok, reason, hint = evaluate_guard_command(inner, role, unit_id, shell=shell)
            if not ok:
                return False, reason, hint
            continue

        tokens = _tokenize_segment(seg)
        if not tokens:
            continue

        # Skip leading POSIX env assignments (FOO=bar)
        idx = 0
        while idx < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[idx]):
            idx += 1
        if idx >= len(tokens):
            continue
        tokens = tokens[idx:]
        exe = _normalize_exe_name(tokens[0])

        # Block POSIX eval
        if exe == "eval":
            return False, "拦截 eval 动态执行", "禁止使用 eval 绕过守门，请直接调用授权 loop 命令"

        # Unwrap `cmd /c ...`, `sh -c ...`, `bash -c ...`, `zsh -c ...`, `powershell -Command ...`
        if exe == "cmd":
            for i, tok in enumerate(tokens[1:], start=1):
                if tok.lower() in ("/c", "/k"):
                    inner = " ".join(tokens[i + 1 :])
                    if inner:
                        ok, reason, hint = evaluate_guard_command(inner, role, unit_id, shell="cmd")
                        if not ok:
                            return False, reason, hint
                    break
            continue
        if exe in ("sh", "bash", "zsh"):
            for i, tok in enumerate(tokens[1:], start=1):
                if tok == "-c" and i + 1 < len(tokens):
                    ok, reason, hint = evaluate_guard_command(tokens[i + 1], role, unit_id, shell="posix")
                    if not ok:
                        return False, reason, hint
                    break
            continue
        if exe in ("powershell", "pwsh"):
            for i, tok in enumerate(tokens[1:], start=1):
                if tok.lower() in ("-c", "-command"):
                    inner = " ".join(tokens[i + 1 :])
                    if inner:
                        ok, reason, hint = evaluate_guard_command(inner, role, unit_id, shell="powershell")
                        if not ok:
                            return False, reason, hint
                    break
            continue
        if exe in ("start-process", "saps"):
            # Extract program + ArgumentList for Start-Process
            prog = ""
            arg_str = ""
            i = 1
            while i < len(tokens):
                tl = tokens[i].lower()
                if tl in ("-filepath", "-file") and i + 1 < len(tokens):
                    prog = tokens[i + 1]
                    i += 2
                elif tl in ("-argumentlist", "-args") and i + 1 < len(tokens):
                    arg_str = " ".join(tokens[i + 1 :])
                    break
                elif not prog and not tokens[i].startswith("-"):
                    prog = tokens[i]
                    i += 1
                else:
                    i += 1
            if prog.startswith("$"):
                return False, "拦截 Start-Process 变量目标", "禁止动态目标执行"
            if prog:
                ok, reason, hint = evaluate_guard_command(f"{prog} {arg_str}".strip(), role, unit_id, shell="powershell")
                if not ok:
                    return False, reason, hint
            continue

        # 1. Direct platform API calls via curl / Invoke-RestMethod / Invoke-WebRequest
        if exe in ("curl", "wget", "http", "invoke-restmethod", "irm", "invoke-webrequest", "iwr"):
            joined_low = seg.lower()
            is_platform_api = any(
                k in joined_low
                for k in ("api.github.com", "/api/v4/", "github.com/", "gitlab.com/", "/issues/", "/merge_requests", "/pulls")
            )
            is_write_http = bool(
                re.search(r"(?:-x|--request|-method)\s+(?:post|put|patch|delete)\b", joined_low)
                or re.search(r"(?:\s|^)(?:-d|--data|--data-raw|-body)\b", joined_low)
            )
            if is_platform_api or is_write_http:
                return (
                    False,
                    f"拦截直连平台/写 HTTP 请求（{exe}）",
                    "请勿直连托管平台 API，改用对应 loop 命令",
                )
            continue

        # 2. gh / glab write commands
        if exe == "gh":
            sub1 = tokens[1].lower() if len(tokens) > 1 else ""
            sub2 = tokens[2].lower() if len(tokens) > 2 else ""
            if AUTO_CLOSE_RE.search(seg):
                return False, "拦截自动关单关键词（Closes/Fixes/Resolves #n）", "请改用 Loop: <仓>#<号>"
            if sub1 == "api":
                joined_low = seg.lower()
                if re.search(r"(?:-x|--method)\s+(?:post|put|patch|delete)\b", joined_low) or re.search(
                    r"(?:\s|^)(?:-f|-F|--field|--raw-field|--input)\b", seg
                ):
                    return False, "拦截 gh api 写操作", "请改用对应 loop 命令"
            elif (sub1, sub2) in _GH_WRITE_SUBCMDS:
                return False, f"拦截 gh 写平台命令（gh {sub1} {sub2}）", "Git 平台写入只允许走 loop 命令"
            continue

        if exe == "glab":
            sub1 = tokens[1].lower() if len(tokens) > 1 else ""
            sub2 = tokens[2].lower() if len(tokens) > 2 else ""
            if AUTO_CLOSE_RE.search(seg):
                return False, "拦截自动关单关键词（Closes/Fixes/Resolves #n）", "请改用 Loop: <仓>#<号>"
            if sub1 == "api":
                joined_low = seg.lower()
                if re.search(r"(?:-x|--method)\s+(?:post|put|patch|delete)\b", joined_low) or re.search(
                    r"(?:\s|^)(?:-f|-F|--field|--raw-field)\b", seg
                ):
                    return False, "拦截 glab api 写操作", "请改用对应 loop 命令"
            elif (sub1, sub2) in _GLAB_WRITE_SUBCMDS:
                return False, f"拦截 glab 写平台命令（glab {sub1} {sub2}）", "Git 平台写入只允许走 loop 命令"
            continue

        # 3. git dangerous commands (force push, direct push to main/master/loop/*, auto-close keywords)
        if exe == "git":
            sub1 = tokens[1].lower() if len(tokens) > 1 else ""
            if sub1 in ("commit", "tag", "push") and AUTO_CLOSE_RE.search(seg):
                return False, "拦截自动关单关键词（Closes/Fixes/Resolves #n）", "请改用 Loop: <仓>#<号>"
            if sub1 == "push":
                for tok in tokens[2:]:
                    tl = tok.lower()
                    if tl in ("-f", "--force", "--force-with-lease") or tl.startswith("--force-with-lease="):
                        return False, "拦截 git 强推（--force/-f）", "禁止强推，请正常提交推送到干活分支 loopwork/*"
                    target_ref = tok.split(":", 1)[-1] if ":" in tok else tok
                    if target_ref in ("main", "master") or target_ref.startswith("loop/"):
                        return (
                            False,
                            f"拦截直推保护分支/基线分支（{target_ref}）",
                            "禁止直推默认分支或 loop/* 基线分支，请推送到干活分支 loopwork/*",
                        )
            continue

        # 4. loop CLI role subcommand checks (R5-S1 & I5)
        loop_sub_idx: int | None = None
        if exe == "loop":
            loop_sub_idx = 1
        elif exe in ("python", "python3") and len(tokens) >= 2 and _normalize_exe_name(tokens[1]) in ("loop.py", "loop"):
            loop_sub_idx = 2

        if loop_sub_idx is not None:
            # Skip global --store / --config flags
            j = loop_sub_idx
            while j < len(tokens):
                if tokens[j] in ("--store", "--config"):
                    j += 2
                elif tokens[j].startswith("--store=") or tokens[j].startswith("--config="):
                    j += 1
                else:
                    break
            if j >= len(tokens):
                continue
            subcmd = tokens[j]
            subarg = tokens[j + 1] if j + 1 < len(tokens) else ""
            if subcmd in {"design-convert", "design-split"} and _has_design_write_flag(tokens[j + 1 :]):
                if role == "跟进":
                    return (
                        False,
                        f"跟进会话禁止执行带写文件参数的 loop {subcmd}",
                        f"跟进会话只允许只读预览 `loop {subcmd}` 或调用 `loop record follow --issue <仓#号>`",
                    )
            if subcmd in _LOOP_READONLY_CMDS:
                continue
            if role in {"阶段", "修复", "复盘"}:
                if subcmd != "receipt":
                    return (
                        False,
                        f"{role}会话禁止执行 loop {subcmd}（R5-S1/I5）",
                        "工作会话全周期只允许调用一次 loop receipt --brief <全限定key> --file <文件>",
                    )
            elif role == "裁决":
                if subcmd != "ruling":
                    return (
                        False,
                        f"裁决会话禁止执行 loop {subcmd}（R5-S1/I5）",
                        "裁决会话全周期只允许调用一次 loop ruling --brief <全限定key> --file <文件>",
                    )
            elif role == "跟进":
                if not (subcmd == "record" and subarg == "follow"):
                    return (
                        False,
                        f"跟进会话禁止执行 loop {subcmd} {subarg}".strip(),
                        "跟进会话只允许调用 loop record follow --issue <仓#号>",
                    )
            elif role == "巡检":
                if not (subcmd == "patrol" or (subcmd == "record" and subarg == "patrol")):
                    return (
                        False,
                        f"巡检禁止执行 loop {subcmd}",
                        "巡检只允许调用 loop patrol 或 loop record patrol",
                    )
            elif role == "调度":
                if subcmd not in ("brief", "stop", "merge", "close", "sync", "record"):
                    return False, f"调度禁止执行 loop {subcmd}", "请由对应角色执行该命令"
                if subcmd == "record" and subarg not in ("ask", "confirm", "bell", "follow"):
                    return False, f"调度禁止执行 loop record {subarg}", "调度只允许记 ask/confirm/bell/follow"
            elif role == "搭档":
                if subcmd not in ("new", "design", "reask", "ask-downgrade", "void", "close", "sync", "record"):
                    return False, f"搭档禁止执行 loop {subcmd}", "请由调度或对应工作会话执行该命令"
                if subcmd == "sync" and any(
                    tok == "--cleanup-obsolete-prs" or tok.startswith("--cleanup-obsolete-prs=")
                    for tok in tokens[j + 1 :]
                ):
                    return False, "搭档禁止执行 loop sync --cleanup-obsolete-prs（I5）", "废弃旧 PR 清理补偿仅允许由调度执行"
                if subcmd == "record" and subarg not in ("plan", "run", "confirm", "follow", "problem"):
                    return False, f"搭档禁止执行 loop record {subarg}", "搭档只允许记 plan/run/confirm/follow/problem"
            else:
                return False, f"未识别的 Loop 角色目录，禁止执行 loop {subcmd}", "请在合法角色或工作目录下运行"

    return True, "放行", ""


def cmd_guard(args: argparse.Namespace) -> int:
    """R5-P2: `loop guard [--shell auto|posix|powershell|cmd] [--] <command...>` (只读，零写入)."""
    cwd = os.getcwd()
    rel = extract_loop_rel_path(cwd)
    if rel is None:
        print(json.dumps({"allowed": True, "outside_loop_home": True, "reason": "工作目录在 Loop 根目录外，直接放行"}, ensure_ascii=False))
        return 0

    ctx = parse_loop_workdir(cwd)
    role = ctx.role if ctx else None
    unit_id = ctx.unit_id if ctx else None

    cmd_parts = list(args.command or [])
    if cmd_parts and cmd_parts[0] == "--":
        cmd_parts = cmd_parts[1:]
    cmd_text = " ".join(cmd_parts) if len(cmd_parts) > 1 else (cmd_parts[0] if cmd_parts else "")

    allowed, reason, hint = evaluate_guard_command(cmd_text, role, unit_id, shell=args.shell)
    out = {
        "allowed": allowed,
        "role": role,
        "unit": unit_id,
        "shell": args.shell,
        "reason": reason,
        "hint": hint,
    }
    print(json.dumps(out, ensure_ascii=False))
    if not allowed:
        print(f"GUARD BLOCKED: {reason}（{hint}）", file=sys.stderr)
        return 2
    return 0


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
