"""Controlled PR/MR creation command (`loop pr create`) for delivery & fix sessions (Issue #102 Phase 2)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import stat
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .claim_auth import resolve_unit_caller_context, verify_active_claim_for_attempt
from .engine import (
    FoldedIssue,
    compute_branch_lineage,
    default_work_branch,
    design_reconfirm_needed,
    is_attempt_invalidated_by_design,
)
from .forge import (
    AMBIGUOUS_PR_ERROR,
    ForgeConflictError,
    ForgeError,
    ForgeNetworkError,
    ForgeRateLimitError,
    format_fq_key,
    is_valid_git_branch_name,
    parse_fq_key,
    validate_create_pr_args,
)
from .paths import (
    _extract_loop_rel_with_platform,
    _relative_path_segments,
    active_loop_home,
    brief_legacy_workdir,
    is_cwd_within_brief_workdir,
    is_merge_unit,
    workdir_matches_attempt,
)
from .pr_hydration import (
    check_test_ancestry,
    resolve_expected_base_branch,
    resolve_target_repo,
)
from .pr_ownership import (
    body_has_provenance as _body_has_provenance,
    provenance_line as _provenance_line,
    verify_pr_ownership,
)
from .redact_vocab import outbound_guard
from .remote_path_guard import assert_no_remote_local_path_leaks
from .schema import ValidationError
from .write_log import WriteLogStore
from .write_ops import (
    CommitStageError,
    _issue_lock_for,
    _require_workdir_ctx,
    _resolve_fq_record,
    _resolve_write_log,
    hydrate_and_fold_issue,
    require_issue_has_intake,
    require_issue_owner,
    require_issue_not_takeover_pending,
)

__all__ = [
    "FILE_ATTRIBUTE_REPARSE_POINT",
    "MAX_PR_BODY_BYTES",
    "cmd_pr",
    "cmd_pr_create",
]

MAX_PR_BODY_BYTES = 256 * 1024
FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_WIN_DRIVE_REL_RE = re.compile(r"^[A-Za-z]:(?![/\\])")


def _eq_str(a: str | None, b: str | None, *, case_insensitive: bool) -> bool:
    if a is None or b is None:
        return a is b
    return a.lower() == b.lower() if case_insensitive else a == b


def _has_control_chars(text: str, *, allow_newlines: bool = False) -> bool:
    for ch in text:
        code = ord(ch)
        if allow_newlines and ch in ("\n", "\r", "\t"):
            continue
        if code < 32 or code == 127:
            return True
    return False


def _is_reparse_or_symlink_stat(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return isinstance(attrs, int) and bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)


def _assert_safe_dir(path: Path, label: str) -> None:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise ValidationError(f"无法读取目录元数据（{label}: {path}）：{exc}") from exc
    if _is_reparse_or_symlink_stat(st):
        raise ValidationError(f"检测到符号链接或重解析点目录（{label}: {path}），拒绝访问")
    if not stat.S_ISDIR(st.st_mode):
        raise ValidationError(f"期望目录但发现非目录路径（{label}: {path}），拒绝访问")


def _resolve_allowed_brief_workdirs(
    cwd: str,
    brief_workdir: str | dict[str, str] | list[str] | None,
) -> tuple[Path, tuple[Path, ...]]:
    """Resolve physical brief workdir containing `cwd`, plus lexical raw aliases (e.g. macOS /var vs /private/var)."""
    cwd_extracted = _extract_loop_rel_with_platform(cwd, allow_tilde_logical=False)
    if cwd_extracted is None or not cwd_extracted[0] or not brief_workdir:
        raise ValidationError(f"无法将当前工作目录 {cwd!r} 映射到简报获准的物理工作目录")
    cwd_rel, cwd_is_win = cwd_extracted

    candidates: list[str] = []
    if isinstance(brief_workdir, str):
        candidates = [brief_workdir]
    elif isinstance(brief_workdir, dict):
        candidates = [str(v) for v in brief_workdir.values() if v]
    elif isinstance(brief_workdir, list):
        candidates = [str(v) for v in brief_workdir if v]

    loop_home_root = Path(active_loop_home())
    raw_home_env = os.environ.get("XXN_LOOP_HOME")
    raw_home_root: Path | None = None
    if raw_home_env:
        expanded = os.path.expanduser(raw_home_env)
        if os.path.isdir(expanded):
            raw_home_root = Path(expanded)

    for raw in candidates:
        w_extracted = _extract_loop_rel_with_platform(raw, allow_tilde_logical=True)
        if w_extracted is None or not w_extracted[0]:
            continue
        w_rel, w_is_win = w_extracted
        if _relative_path_segments(cwd_rel, w_rel, case_insensitive=bool(cwd_is_win or w_is_win)) is None:
            continue
        rel_parts = w_rel.split("/")
        physical = loop_home_root.joinpath(*rel_parts)
        if physical.is_dir():
            aliases: list[Path] = [physical, Path(os.path.realpath(physical))]
            if raw_home_root is not None:
                raw_cand = raw_home_root.joinpath(*rel_parts)
                if raw_cand.is_dir() and os.path.realpath(raw_cand) == os.path.realpath(physical):
                    aliases.append(raw_cand)
            raw_expanded = Path(os.path.expanduser(raw))
            if raw_expanded.is_absolute() and raw_expanded.is_dir() and os.path.realpath(raw_expanded) == os.path.realpath(physical):
                aliases.append(raw_expanded)
            dedup_aliases: list[Path] = []
            for a in aliases:
                if a not in dedup_aliases:
                    dedup_aliases.append(a)
            return physical, tuple(dedup_aliases)
    raise ValidationError(f"简报工作目录在本地不存在或不可访问，无法安全读取 --body-file（cwd={cwd!r}）")


def _body_path_error(root: Path, path: str | Path) -> ValidationError:
    return ValidationError(
        f"--body-file 越出当前简报工作目录边界，拒绝访问：{path}。允许目录为 {root}，"
        "也可用 --body-file - 从标准输入读取或用 --body=<正文> 直接传入"
    )


def _validate_lexical_walk_no_symlinks(
    raw_input: str,
    *,
    cwd_path: Path,
    allowed_aliases: tuple[Path, ...],
    resolved_base: Path,
) -> Path:
    """Validate that walking to `raw_input` never traverses a symlink or reparse point."""
    raw_path = Path(raw_input)
    if raw_path.is_absolute():
        target = raw_path
        matched_base: Path | None = None
        lex_rel: Path | None = None
        for base in allowed_aliases:
            try:
                lex_rel = target.relative_to(base)
                matched_base = base
                break
            except ValueError:
                continue
        if matched_base is None or lex_rel is None or not lex_rel.parts:
            raise _body_path_error(resolved_base, raw_input)
        cur = matched_base
        for seg in lex_rel.parts[:-1]:
            if seg in {".", ".."}:
                raise _body_path_error(resolved_base, raw_input)
            cur = cur / seg
            _assert_safe_dir(cur, seg)
        return cur / lex_rel.parts[-1]

    cur = cwd_path
    parts = raw_path.parts
    if not parts:
        raise ValidationError("--body-file 路径不能为空")
    for idx, seg in enumerate(parts):
        if seg == ".":
            continue
        if seg == "..":
            cur = cur.parent
            resolved_cur = Path(os.path.realpath(cur))
            if resolved_cur != resolved_base and not resolved_cur.is_relative_to(resolved_base):
                raise _body_path_error(resolved_base, raw_input)
            continue
        cur = cur / seg
        if idx < len(parts) - 1:
            _assert_safe_dir(cur, seg)
    return cur


def _read_safe_body_file(
    raw_path: str,
    *,
    cwd: str,
    allowed_dir: Path,
    allowed_aliases: tuple[Path, ...] | None = None,
    max_bytes: int = MAX_PR_BODY_BYTES,
) -> str:
    """Read `--body-file` safely within `allowed_dir` (C5: no symlink/reparse/hardlink, single fd, <= 256 KiB)."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValidationError("--body-file 路径不能为空")
    if _has_control_chars(raw_path):
        raise ValidationError("--body-file 路径包含非法控制字符")
    cleaned = raw_path.strip()
    if _WIN_DRIVE_REL_RE.match(cleaned):
        raise ValidationError(f"--body-file 不允许使用 Windows 盘符相对路径：{raw_path!r}")
    if cleaned.endswith(("/", "\\")):
        raise ValidationError(f"--body-file 不能指向目录：{raw_path!r}")

    resolved_base = Path(os.path.realpath(allowed_dir))
    aliases = allowed_aliases if allowed_aliases else (allowed_dir, resolved_base)
    target = _validate_lexical_walk_no_symlinks(
        cleaned,
        cwd_path=Path(cwd),
        allowed_aliases=aliases,
        resolved_base=resolved_base,
    )

    try:
        lst = os.lstat(target)
    except FileNotFoundError as exc:
        raise ValidationError(f"--body-file 文件不存在：{target}") from exc
    except OSError as exc:
        raise ValidationError(f"无法读取 --body-file 元数据（{target}）：{exc}") from exc

    if _is_reparse_or_symlink_stat(lst):
        raise ValidationError(f"--body-file 为符号链接或重解析点，拒绝访问：{target}")
    if not stat.S_ISREG(lst.st_mode):
        raise ValidationError(f"--body-file 不是普通文件，拒绝访问：{target}")
    if lst.st_nlink > 1 or (os.name != "nt" and lst.st_nlink != 1):
        raise ValidationError(f"--body-file 存在硬链接（st_nlink={lst.st_nlink}），拒绝访问：{target}")

    resolved_target = Path(os.path.realpath(target))
    if resolved_target == resolved_base or not resolved_target.is_relative_to(resolved_base):
        raise _body_path_error(resolved_base, target)

    rel_parts = resolved_target.relative_to(resolved_base).parts
    walk_dir = allowed_dir
    for seg in rel_parts[:-1]:
        walk_dir = walk_dir / seg
        _assert_safe_dir(walk_dir, seg)

    if lst.st_size > max_bytes:
        raise ValidationError(
            f"--body-file 大小（{lst.st_size} 字节）超过上限 {max_bytes} 字节（256 KiB），拒绝读取"
        )

    open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(target), open_flags)
    except OSError as exc:
        raise ValidationError(f"打开 --body-file 失败（{target}）：{exc}") from exc

    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_nlink > 1 or (os.name != "nt" and fst.st_nlink != 1):
            raise ValidationError("--body-file 在读取时文件类型或链接数异常，拒绝访问")
        if not os.path.samestat(lst, fst):
            raise ValidationError("--body-file 在校验与读取之间发生变化，拒绝访问")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValidationError(f"--body-file 大小超过上限 {max_bytes} 字节（256 KiB），拒绝读取")
            chunks.append(chunk)
    finally:
        os.close(fd)

    return _decode_pr_body(b"".join(chunks))


def _decode_pr_body(raw_bytes: bytes) -> str:
    if len(raw_bytes) > MAX_PR_BODY_BYTES:
        raise ValidationError("--body-file 大小超过上限 256 KiB")
    if b"\x00" in raw_bytes:
        raise ValidationError("--body-file 包含 NUL 字节，仅允许 UTF-8 文本文件")
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(f"--body-file 不是合法 UTF-8 文本：{exc}") from exc


def _assemble_pr_body(raw_body: str | None, issue_ref: str) -> str:
    prov = _provenance_line(issue_ref)
    if raw_body is None:
        return prov
    if not raw_body.strip():
        raise ValidationError("--body 或 --body-file 正文不能为空或纯空白")
    if _body_has_provenance(raw_body, issue_ref):
        return raw_body
    return f"{raw_body.rstrip()}\n\n{prov}"


def _pr_state_error(
    pr: Mapping[str, Any],
    *,
    expected_repo: str,
    expected_head_branch: str,
    expected_base_branch: str,
    case_insensitive_repo: bool = False,
) -> str | None:
    actual_repo = str(pr.get("repo") or "")
    if actual_repo and not _eq_str(actual_repo, expected_repo, case_insensitive=case_insensitive_repo):
        return f"PR 所属仓 {actual_repo!r} 与目标仓 {expected_repo!r} 不符"
    actual_head = str(pr.get("head_branch") or "")
    if actual_head and actual_head != expected_head_branch:
        return f"PR 源分支 {actual_head!r} 与期望 {expected_head_branch!r} 不符"
    actual_base = str(pr.get("base_branch") or "")
    if actual_base and actual_base != expected_base_branch:
        return f"PR 目标基线 {actual_base!r} 与期望 {expected_base_branch!r} 不符"
    if str(pr.get("state") or "").lower() != "open" or pr.get("merged") is True:
        return f"PR 当前状态为 {pr.get('state')!r}，不是 open"
    if pr.get("draft") is True:
        return "PR 为草稿状态（draft），交付下限要求非草稿可合 PR"
    if pr.get("auto_merge") is True:
        return "PR 已开启 auto-merge，违反 Loop 原子合并约束"
    if pr.get("queued") is True:
        return "PR 已进入合并队列（queued），违反 Loop 原子合并约束"
    return None


def _format_pr_result(
    pr: Mapping[str, Any],
    *,
    status: str,
    created: bool,
    issue_ref: str,
    fq_brief: str,
    unit_id: str,
    attempt: int,
    repo: str,
    head_branch: str,
    base_branch: str,
) -> dict[str, Any]:
    return {
        "status": status,
        "created": created,
        "issue": issue_ref,
        "brief": fq_brief,
        "unit": unit_id,
        "attempt": attempt,
        "repo": repo,
        "pr": str(pr.get("pr") or ""),
        "head": str(pr.get("head") or ""),
        "head_branch": str(pr.get("head_branch") or head_branch),
        "base_branch": str(pr.get("base_branch") or base_branch),
        "url": str(pr.get("url") or ""),
    }


def _emit_pr_result(result: Mapping[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(dict(result), ensure_ascii=False, indent=2))
    else:
        print(
            f"{result['url'] or result['pr']}\t{result['status']}\t"
            f"repo={result['repo']}\thead={result['head_branch']}\tbase={result['base_branch']}\tpr={result['pr']}"
        )


def _format_pr_recovery_cmd(
    fq_brief: str,
    title: str,
    *,
    body: str | None = None,
    body_file: str | None = None,
) -> str:
    parts = ["loop", "pr", "create", "--brief", fq_brief, "--title", title]
    if body is not None and (body_file == "-" or (body_file is None and body.startswith("-"))):
        return f"{shlex.join(parts)} --body={shlex.quote(body)}"
    if body_file is not None:
        parts.extend(["--body-file", body_file])
    elif body is not None:
        parts.extend(["--body", body])
    return shlex.join(parts)


def _summarize_candidates(prs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "pr": str(p.get("pr") or ""),
            "repo": str(p.get("repo") or ""),
            "state": str(p.get("state") or ""),
            "draft": bool(p.get("draft")),
            "head_branch": str(p.get("head_branch") or ""),
            "base_branch": str(p.get("base_branch") or ""),
            "url": str(p.get("url") or ""),
        }
        for p in prs
    ]


def cmd_pr(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    action = getattr(args, "pr_action", None)
    if action == "create":
        return cmd_pr_create(args, forge, config, write_log=write_log)
    raise ValidationError(f"不支持的 loop pr 子命令：{action!r}")


def cmd_pr_create(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    """Controlled PR/MR creation (`loop pr create`): locked Stage A validation, idempotent reuse, Stage B reread.

    Never writes Issue comments, never edits Issue body, never appends write-log.jsonl.
    Exit codes (C3):
      - rc=0: newly created or idempotently reused open PR
      - rc=1: Stage A pre-write rejection (zero write requests issued)
      - rc=3: retryable transport/rate-limit failure or post-send reread saw no PR yet
      - rc=4: Stage B write request sent but outcome is ambiguous, draft/abnormal, or non-owned
    """
    cwd = os.getcwd()
    claim_arg = getattr(args, "claim", None)
    sess_ctx, eff_claim_id = resolve_unit_caller_context(cwd, claim_arg=claim_arg, action_label="loop pr create")
    using_claim_ctx = sess_ctx.kind == "claimed_worktree" or (
        sess_ctx.kind == "unclaimed_outside" and eff_claim_id is not None
    )
    legacy_ctx = sess_ctx.workdir_ctx if sess_ctx.kind in {"legacy_role", "legacy_unit"} else None
    if not using_claim_ctx and legacy_ctx is None:
        legacy_ctx = _require_workdir_ctx(cwd)
    if legacy_ctx is not None:
        if legacy_ctx.role not in {"阶段", "修复"}:
            raise ValidationError(
                f"loop pr create 仅允许交付子阶段（3.<n>）与修复批次（3.修-B<k>）会话执行，当前目录角色为 {legacy_ctx.role!r}（I5）"
            )
        if not legacy_ctx.unit_id or not is_merge_unit(legacy_ctx.unit_id, case_insensitive=legacy_ctx.is_windows):
            raise ValidationError(
                f"loop pr create 仅允许交付子阶段（3.<n>）与修复批次（3.修-B<k>）执行，当前单元为 {legacy_ctx.unit_id!r}（I5）"
            )
    elif sess_ctx.kind == "claimed_worktree":
        if sess_ctx.role not in {"阶段", "修复"}:
            raise ValidationError(
                f"loop pr create 仅允许交付子阶段（3.<n>）与修复批次（3.修-B<k>）会话执行，当前认领角色为 {sess_ctx.role!r}（I5）"
            )
        if not sess_ctx.unit_id or not is_merge_unit(sess_ctx.unit_id, case_insensitive=sess_ctx.is_windows):
            raise ValidationError(
                f"loop pr create 仅允许交付子阶段（3.<n>）与修复批次（3.修-B<k>）执行，当前单元为 {sess_ctx.unit_id!r}（I5）"
            )

    try:
        lock_issue_ref, _ = parse_fq_key(args.brief)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    raw_title = getattr(args, "title", "")
    if not isinstance(raw_title, str) or not raw_title.strip():
        raise ValidationError("--title 不能为空")
    if _has_control_chars(raw_title, allow_newlines=False):
        raise ValidationError("--title 不能包含换行或控制字符")
    clean_title = raw_title.strip()

    raw_body_arg: str | None = getattr(args, "body", None)
    raw_body_file: str | None = getattr(args, "body_file", None)
    if raw_body_arg is not None and raw_body_file is not None:
        raise ValidationError("--body 与 --body-file 互斥，不能同时指定")
    if raw_body_arg is not None:
        if "\x00" in raw_body_arg:
            raise ValidationError("--body 不能包含 NUL 控制字符")
        if len(raw_body_arg.encode("utf-8")) > MAX_PR_BODY_BYTES:
            raise ValidationError(f"--body 大小超过上限 {MAX_PR_BODY_BYTES} 字节（256 KiB）")

    wl_store = _resolve_write_log(write_log, forge=forge)
    as_json = bool(getattr(args, "json", False))

    with _issue_lock_for(lock_issue_ref, write_log=wl_store, forge=forge):
        forge.refresh()
        all_entries = wl_store.load_all_entries()
        issue_ref, brief_rec = _resolve_fq_record(
            forge, config, args.brief, write_log=wl_store, write_log_entries=all_entries
        )
        if brief_rec.get("kind") != "brief":
            raise ValidationError(f"--brief 指向的 {args.brief!r} 不是 brief 记录")

        unit_id = str(brief_rec.get("stage") or "")
        attempt = brief_rec.get("attempt")
        bkey = str(brief_rec.get("key") or "")
        if not unit_id or not is_merge_unit(unit_id):
            raise ValidationError(f"简报 {args.brief!r} 对应单元 {unit_id!r} 不是可建 PR 的交付/修复单元")
        owner = require_issue_owner(config, issue_ref, forge)
        raw_issue = forge.get_issue(issue_ref)
        if legacy_ctx is not None:
            if not workdir_matches_attempt(legacy_ctx, unit_id, attempt, issue_ref=issue_ref):
                raise ValidationError(
                    f"当前工作目录需求和单元/尝试（{legacy_ctx.issue_ref}:{legacy_ctx.unit_id}#{legacy_ctx.attempt}）"
                    f"与简报（{issue_ref}:{unit_id}#{attempt}）不一致（I5）"
                )
            expected_workdir = brief_legacy_workdir(raw_issue, brief_rec)
            if not is_cwd_within_brief_workdir(cwd, expected_workdir):
                raise ValidationError(
                    f"当前工作目录 {cwd!r} 不在简报 {args.brief} 的 workdir {expected_workdir!r} 内（I5）"
                )

        require_issue_not_takeover_pending(
            raw_issue, owner, issue_ref=issue_ref, write_log=wl_store, forge=forge, action_label="创建 PR"
        )
        issue, folded = hydrate_and_fold_issue(
            forge, raw_issue, owner, write_log=wl_store, write_log_entries=all_entries
        )
        require_issue_has_intake(issue_ref, folded, action_label="创建 PR")

        if str(issue.get("state") or "").lower() != "open":
            raise ValidationError(f"需求 {issue_ref} 当前状态为 {issue.get('state')!r}（非 open），禁止创建 PR")
        if "loop:已结束" in set(issue.get("labels") or ()):
            raise ValidationError(f"需求 {issue_ref} 已打 loop:已结束 标签，禁止创建 PR")
        if folded.close is not None:
            raise ValidationError(f"需求 {issue_ref} 已记 close，禁止创建 PR")

        att = (folded.unit_attempts.get(unit_id) or {}).get(int(attempt))
        if att is None:
            raise ValidationError(f"台账中找不到有效尝试 {unit_id}#{attempt}，拒绝创建 PR")
        latest_att = folded.effective_latest_attempt(unit_id)
        if latest_att is None or latest_att.attempt != int(attempt):
            raise ValidationError(
                f"简报 {bkey} 不是单元 {unit_id} 当前有效最新尝试（可能已被 redo 或新尝试替代），拒绝创建 PR"
            )
        if is_attempt_invalidated_by_design(folded, unit_id, att) or design_reconfirm_needed(folded):
            raise ValidationError(f"单元 {unit_id}#{attempt} 已被改设计作废或正待设计重确认，拒绝创建 PR")
        if f"stopped:{bkey}" in folded.by_key:
            raise ValidationError(f"简报 {bkey} 已记 stopped，禁止创建 PR（I4/I5）")
        if f"receipt:{unit_id}#{attempt}" in folded.by_key:
            raise ValidationError(f"简报 {bkey} 已提交过回执，写权限已冻结，禁止创建 PR（I5）")

        eff_is_windows = legacy_ctx.is_windows if legacy_ctx is not None else sess_ctx.is_windows
        eff_part_repo: str | None = legacy_ctx.part_repo if legacy_ctx is not None else None
        if using_claim_ctx:
            assert eff_claim_id is not None
            claim_rec = verify_active_claim_for_attempt(
                folded,
                issue_ref=issue_ref,
                unit_id=unit_id,
                attempt=int(attempt),
                claim_id=eff_claim_id,
                ctx=sess_ctx,
                require_root=True,
                require_mode="worktree",
                write_log=wl_store,
                forge=forge,
            )
            eff_part_repo = str(claim_rec["repo"])
        elif eff_claim_id is not None:
            claim_rec = verify_active_claim_for_attempt(
                folded,
                issue_ref=issue_ref,
                unit_id=unit_id,
                attempt=int(attempt),
                claim_id=eff_claim_id,
                ctx=sess_ctx,
                require_root=True,
                write_log=wl_store,
                forge=forge,
            )
            eff_part_repo = str(claim_rec["repo"])
        elif getattr(att, "had_any_claim", False):
            raise ValidationError(
                f"简报 {bkey} 已有认领记录，必须通过当前有效根认领（已标记 worktree）创建 PR（I5）"
            )

        target_repo = resolve_target_repo(folded, unit_id, att)
        if eff_part_repo and not _eq_str(eff_part_repo, target_repo, case_insensitive=eff_is_windows):
            raise ValidationError(
                f"当前工作目录参与仓 {eff_part_repo!r} 与台账目标仓 {target_repo!r} 不一致，拒绝跨仓开 PR"
            )
        if hasattr(forge, "assert_configured_write_repo"):
            target_repo = forge.assert_configured_write_repo(
                target_repo, "create_pr", case_insensitive=eff_is_windows
            )

        raw_head_branch = str(brief_rec.get("branch") or "").strip()
        if not raw_head_branch:
            lineage_round, _, _ = compute_branch_lineage(folded, unit_id, int(attempt))
            raw_head_branch = str(default_work_branch(issue, unit_id, lineage_round) or "").strip()
        head_branch = raw_head_branch
        if not is_valid_git_branch_name(head_branch) or not head_branch.startswith("loopwork/"):
            raise ValidationError(f"台账推导的干活分支非法（须以 loopwork/ 开头）：{head_branch!r}")

        base_branch = resolve_expected_base_branch(issue)
        if (
            not is_valid_git_branch_name(base_branch)
            or not base_branch.startswith("loop/")
            or base_branch in {"main", "master"}
        ):
            raise ValidationError(f"需求基线分支非法（须以 loop/ 开头且非默认分支）：{base_branch!r}")

        if raw_body_file == "-":
            data = getattr(sys.stdin, "buffer", sys.stdin).read(MAX_PR_BODY_BYTES + 1)
            body_text = _decode_pr_body(data.encode("utf-8") if isinstance(data, str) else data)
        elif raw_body_file is not None:
            if using_claim_ctx and sess_ctx.worktree and sess_ctx.worktree.worktree_root:
                wt_root_p = Path(sess_ctx.worktree.worktree_root)
                wt_real_p = Path(os.path.realpath(wt_root_p))
                allowed_dir = wt_root_p
                allowed_aliases = (wt_root_p,) if wt_root_p == wt_real_p else (wt_root_p, wt_real_p)
            else:
                allowed_dir, allowed_aliases = _resolve_allowed_brief_workdirs(
                    cwd, brief_legacy_workdir(issue, brief_rec)
                )
            body_text = _read_safe_body_file(
                raw_body_file, cwd=cwd, allowed_dir=allowed_dir, allowed_aliases=allowed_aliases
            )
        else:
            body_text = raw_body_arg

        final_body = _assemble_pr_body(body_text, issue_ref)
        if len(final_body.encode("utf-8")) > MAX_PR_BODY_BYTES:
            raise ValidationError("PR 正文含 Loop: 关联行后超过上限 256 KiB")
        try:
            validate_create_pr_args(
                head_branch=head_branch,
                base_branch=base_branch,
                title=clean_title,
                body=final_body,
            )
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        assert_no_remote_local_path_leaks(
            {"pr_title": clean_title, "pr_body": final_body},
            guard=outbound_guard(config, target_repo),
            context=f"创建 PR ({target_repo}: {head_branch} -> {base_branch})",
        )

        fq_brief = format_fq_key(issue_ref, bkey)
        recovery_cmd = _format_pr_recovery_cmd(
            fq_brief,
            clean_title,
            body=body_text,
            body_file=raw_body_file,
        )

        # Stage A pre-create idempotency lookup (C3: any anomaly BEFORE create request -> rc=1)
        existing = forge.find_prs(target_repo, head_branch=head_branch, base_branch=base_branch, state="open")
        if len(existing) > 1:
            raise ValidationError(
                f"{AMBIGUOUS_PR_ERROR}（repo={target_repo}, {head_branch} -> {base_branch}，"
                f"命中 {[p.get('pr') for p in existing]}），请先人工消歧后再执行"
            )
        if len(existing) == 1:
            cand = existing[0]
            state_err = _pr_state_error(
                cand,
                expected_repo=target_repo,
                expected_head_branch=head_branch,
                expected_base_branch=base_branch,
                case_insensitive_repo=eff_is_windows,
            )
            if state_err is not None:
                raise ValidationError(f"已存在的 open PR {cand.get('pr')!r} 状态不合规，拒绝复用：{state_err}")
            own = verify_pr_ownership(
                cand,
                issue=issue,
                issue_ref=issue_ref,
                folded=folded,
                unit_id=unit_id,
                attempt=int(attempt),
                expected_repo=target_repo,
                expected_head_branch=head_branch,
                expected_base_branch=base_branch,
                require_exact_head=False,
                case_insensitive_repo=eff_is_windows,
            )
            if not own.ok:
                raise ValidationError(f"已存在的 open PR {cand.get('pr')!r} 归属核验失败，拒绝复用：{own.reason}")
            check_test_ancestry(forge, folded, target_repo, base_branch, head=cand.get("head"))
            res = _format_pr_result(
                cand,
                status="已存在",
                created=False,
                issue_ref=issue_ref,
                fq_brief=fq_brief,
                unit_id=unit_id,
                attempt=int(attempt),
                repo=target_repo,
                head_branch=head_branch,
                base_branch=base_branch,
            )
            _emit_pr_result(res, as_json=as_json)
            return 0

        check_test_ancestry(forge, folded, target_repo, base_branch, branch=head_branch)

        # Stage B: Issue create_pr request with conflict / lost-response reread convergence (C3)
        try:
            created_pr = forge.create_pr(
                target_repo,
                head_branch=head_branch,
                base_branch=base_branch,
                title=clean_title,
                body=final_body,
            )
        except (ForgeConflictError, ForgeNetworkError, ForgeRateLimitError) as exc:
            if isinstance(exc, (ForgeNetworkError, ForgeRateLimitError)) and exc.sent is False:
                raise
            try:
                forge.refresh()
                reread = forge.find_prs(target_repo, head_branch=head_branch, base_branch=base_branch, state="open")
            except (ForgeNetworkError, ForgeRateLimitError) as reread_exc:
                raise ForgeNetworkError(
                    f"创建 PR 请求后回读失败（可稍后重试）：{reread_exc}；原错误：{exc}",
                    sent=True,
                    cause=reread_exc,
                ) from reread_exc
            except ForgeError as reread_exc:
                raise CommitStageError(
                    f"创建 PR 请求已发出，但回读确认失败（{reread_exc}）；原错误：{exc}",
                    exit_code=4,
                    stage="B",
                    issue_ref=issue_ref,
                    recovery=f"请在平台上核查 {target_repo} ({head_branch} -> {base_branch}) 的 PR 状态后按需重跑 `{recovery_cmd}`",
                    details={
                        "repo": target_repo,
                        "head_branch": head_branch,
                        "base_branch": base_branch,
                        "brief": fq_brief,
                    },
                    cause=reread_exc,
                ) from reread_exc

            if not reread:
                raise ForgeNetworkError(
                    f"创建 PR 请求失败且回读未发现 open PR（可重试）：{exc}",
                    sent=True,
                    cause=exc,
                ) from exc
            if len(reread) > 1:
                raise CommitStageError(
                    f"创建 PR 后回读发现多条 open PR（{AMBIGUOUS_PR_ERROR}），需人工核查消歧",
                    exit_code=4,
                    stage="B",
                    issue_ref=issue_ref,
                    recovery=f"请在平台上核查并关闭多余 PR 后重跑 `{recovery_cmd}`",
                    details={
                        "repo": target_repo,
                        "head_branch": head_branch,
                        "base_branch": base_branch,
                        "brief": fq_brief,
                        "candidates": _summarize_candidates(reread),
                    },
                    cause=exc,
                ) from exc

            cand = reread[0]
            state_err = _pr_state_error(
                cand,
                expected_repo=target_repo,
                expected_head_branch=head_branch,
                expected_base_branch=base_branch,
                case_insensitive_repo=eff_is_windows,
            )
            own = verify_pr_ownership(
                cand,
                issue=issue,
                issue_ref=issue_ref,
                folded=folded,
                unit_id=unit_id,
                attempt=int(attempt),
                expected_repo=target_repo,
                expected_head_branch=head_branch,
                expected_base_branch=base_branch,
                require_exact_head=False,
                case_insensitive_repo=eff_is_windows,
            )
            if state_err is not None or not own.ok:
                reason = state_err or own.reason
                raise CommitStageError(
                    f"创建 PR 请求已发出，但回读到的 PR {cand.get('pr')!r} 状态或归属异常：{reason}",
                    exit_code=4,
                    stage="B",
                    issue_ref=issue_ref,
                    recovery=f"请在平台上人工核查 PR {cand.get('pr') or ''}（{cand.get('url') or target_repo}）并修正后再重跑 `{recovery_cmd}`",
                    details={
                        "repo": target_repo,
                        "head_branch": head_branch,
                        "base_branch": base_branch,
                        "brief": fq_brief,
                        "pr": str(cand.get("pr") or ""),
                        "url": str(cand.get("url") or ""),
                        "candidates": _summarize_candidates(reread),
                    },
                    cause=exc,
                ) from exc

            res = _format_pr_result(
                cand,
                status="已存在",
                created=False,
                issue_ref=issue_ref,
                fq_brief=fq_brief,
                unit_id=unit_id,
                attempt=int(attempt),
                repo=target_repo,
                head_branch=head_branch,
                base_branch=base_branch,
            )
            _emit_pr_result(res, as_json=as_json)
            return 0

        post_err = _pr_state_error(
            created_pr,
            expected_repo=target_repo,
            expected_head_branch=head_branch,
            expected_base_branch=base_branch,
            case_insensitive_repo=eff_is_windows,
        )
        if post_err is not None:
            raise CommitStageError(
                f"创建 PR 请求已发出，但平台返回 PR {created_pr.get('pr')!r} 状态异常：{post_err}",
                exit_code=4,
                stage="B",
                issue_ref=issue_ref,
                recovery=f"请在平台上人工核查 PR {created_pr.get('pr') or ''}（{created_pr.get('url') or target_repo}）并修正后再重跑 `{recovery_cmd}`",
                details={
                    "repo": target_repo,
                    "head_branch": head_branch,
                    "base_branch": base_branch,
                    "brief": fq_brief,
                    "pr": str(created_pr.get("pr") or ""),
                    "url": str(created_pr.get("url") or ""),
                },
            )

        res = _format_pr_result(
            created_pr,
            status="新创建",
            created=True,
            issue_ref=issue_ref,
            fq_brief=fq_brief,
            unit_id=unit_id,
            attempt=int(attempt),
            repo=target_repo,
            head_branch=head_branch,
            base_branch=base_branch,
        )
        _emit_pr_result(res, as_json=as_json)
        return 0
