"""Offline read-only CLI subcommands for 5.3 message templates & 5.8 design document check/convert/split."""

from __future__ import annotations

import argparse
import json
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .config_schema import resolve_issue_owner
from .design_convert import (
    convert_existing_design_doc,
    expected_repos_for_issue,
    prepare_design_submission,
    split_oversized_design_doc,
    validate_converted_design,
    write_companion_file,
    write_text_file_atomic,
)
from .design_validate import (
    ValidationError,
    build_missing_design_prompt,
    check_no_host_call_table,
    compute_design_hashes,
    validate_design_doc,
)
from .follow_reply import check_follow_reply
from .messages import (
    infer_receipt_unit_from_context,
    load_template,
    parse_brief_unit_and_attempt,
    preflight_receipt_input,
    validate_bell_message,
    validate_brief_text,
    validate_confirm_input,
    validate_offline_receipt,
    validate_plan_input,
    validate_retro_input,
    validate_ruling_markdown,
)
from .redact_vocab import OutboundGuard, offline_guard
from .remote_path_guard import assert_rendered_records_no_local_path_leaks
from .schema import parse_markdown_frontmatter
from .session_context import format_worktree_refusal, resolve_session_context

__all__ = [
    "cmd_design_check",
    "cmd_design_convert",
    "cmd_design_split",
    "cmd_template",
]


def _split_csv(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def _forbid_follow_role_file_write(subcmd: str, write_paths: Sequence[str | None]) -> None:
    """Defense-in-depth (Blocker 1 / PR-1.1a): reject local file writes from linked worktrees, 跟进 role, or conflicting session roots."""
    if not any(bool(p) for p in write_paths):
        return
    try:
        ctx = resolve_session_context(cwd=os.getcwd(), require_cwd_in_session_root=False)
    except ValueError as exc:
        raise ValidationError(f"{exc}，禁止通过 loop {subcmd} 写本地文件（I5）") from exc
    if ctx.kind in {"unclaimed_linked_worktree", "claimed_worktree", "corrupt_claim_marker"}:
        raise ValidationError(format_worktree_refusal(ctx, action_label=f"loop {subcmd} 写本地文件"))
    if ctx.kind == "in_loop_home_invalid_role":
        raise ValidationError(f"当前目录位于 Loop 根目录内但非合法角色目录，禁止通过 loop {subcmd} 写本地文件（I5）")
    if ctx.role == "跟进":
        raise ValidationError(f"跟进会话禁止通过 loop {subcmd} 写本地文件（I5）")


def cmd_design_check(args: argparse.Namespace) -> int:
    """Offline zero-config 5.8 design document validator (`loop design-check`)."""
    file_path = Path(args.file)
    content = file_path.read_text(encoding="utf-8")
    expected_repos = _split_csv(getattr(args, "repos", None)) or None
    tier = getattr(args, "tier", "定型")
    report = validate_design_doc(content, expected_repos=expected_repos, tier=tier)
    repos = expected_repos or report.repos
    offline_guard(repos[0] if repos else "", participants=repos).check({"design_body": content})
    full_h, d_h, t_h = compute_design_hashes(content)
    prompt = build_missing_design_prompt(report)

    payload: dict[str, Any] = {
        "ok": report.ok,
        "file": str(file_path),
        "tier": tier,
        "missing": list(report.missing),
        "hashes": {"hash": full_h, "design_hash": d_h, "te_hash": t_h},
        "validation": report.to_dict(),
        "missing_prompt": prompt.to_dict() if prompt is not None else None,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if report.ok else 1


def cmd_design_convert(args: argparse.Namespace) -> int:
    """Offline zero-config 5.8 existing design doc converter (`loop design-convert`)."""
    out_arg = getattr(args, "out", None)
    companion_out_arg = getattr(args, "companion_out", None)
    _forbid_follow_role_file_write("design-convert", [out_arg, companion_out_arg])

    max_chars = getattr(args, "max_chars", None)
    detail_link = getattr(args, "detail_link", None)
    if max_chars is not None and not (detail_link or "").strip():
        raise ValidationError("指定 --max-chars 时必须同时提供非空 --detail-link（5.8）")

    file_path = Path(args.file)
    source_content = file_path.read_text(encoding="utf-8")
    repos = _split_csv(getattr(args, "repos", None))
    finalized = _split_csv(getattr(args, "finalized", None))

    result = convert_existing_design_doc(
        source_content,
        source_link=args.source_link,
        title=getattr(args, "title", None) or "",
        main_repo=getattr(args, "repo", None) or "",
        repos=repos or None,
        finalized_sections=finalized or None,
    )
    conv_errors = validate_converted_design(
        result.markdown,
        source_link=args.source_link,
        required_unmapped=result.unmapped_headings,
    )

    repo_expected: list[str] = []
    if getattr(args, "repo", None):
        repo_expected.append(str(args.repo).strip())
    for r in repos:
        if r not in repo_expected:
            repo_expected.append(r)

    final_md = result.markdown
    final_validation = result.validation
    final_prompt = result.missing_prompt
    final_hashes = dict(result.hashes)
    oversized_split: dict[str, Any] | None = None

    if max_chars is not None:
        prep = prepare_design_submission(
            result.markdown,
            expected_repos=repo_expected or None,
            max_chars=max_chars,
            detail_link=detail_link,
            companion_out=companion_out_arg,
        )
        if prep.oversized_split is not None:
            final_md = prep.content
            final_validation = prep.report
            final_prompt = build_missing_design_prompt(final_validation)
            final_hashes = {
                "hash": prep.full_hash,
                "design_hash": prep.design_hash,
                "te_hash": prep.te_hash,
            }
            written_comp = write_companion_file(prep.companion_doc, companion_out_arg)
            oversized_split = {**prep.oversized_split, "companion_out": written_comp}

    out_path_str: str | None = None
    if out_arg:
        out_path_str = write_text_file_atomic(final_md, out_arg, label="转换后的设计文档")

    payload: dict[str, Any] = {
        "ok": final_validation.ok and not conv_errors,
        "source_link": result.source_link,
        "out": out_path_str,
        "mapped_sections": list(result.mapped_sections),
        "unmapped_headings": list(result.unmapped_headings),
        "finalized_preserved": list(result.finalized_preserved),
        "hashes": final_hashes,
        "missing": list(final_validation.missing),
        "validation": final_validation.to_dict(),
        "conversion_errors": conv_errors,
        "missing_prompt": final_prompt.to_dict() if final_prompt is not None else None,
        "markdown": final_md,
    }
    if oversized_split is not None:
        payload["oversized_split"] = oversized_split
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if not conv_errors else 1


def cmd_design_split(args: argparse.Namespace) -> int:
    """Offline zero-config 5.8 oversized design doc splitter (`loop design-split`)."""
    out_body_arg = getattr(args, "out_body", None)
    out_companion_arg = getattr(args, "out_companion", None)
    _forbid_follow_role_file_write("design-split", [out_body_arg, out_companion_arg])

    file_path = Path(args.file)
    content = file_path.read_text(encoding="utf-8")
    split = split_oversized_design_doc(
        content,
        max_chars=args.max_chars,
        detail_link=args.detail_link,
    )

    out_body_str: str | None = None
    if out_body_arg:
        out_body_str = write_text_file_atomic(split.issue_body, out_body_arg, label="分拆正文文档")

    out_companion_str: str | None = None
    if out_companion_arg and split.was_split and split.companion_doc:
        out_companion_str = write_companion_file(split.companion_doc, out_companion_arg)

    full_h, d_h, t_h = compute_design_hashes(split.issue_body)
    payload: dict[str, Any] = {
        "ok": split.validation.ok,
        "file": str(file_path),
        "was_split": split.was_split,
        "detail_link": split.detail_link,
        "companion_sha256": split.companion_sha256,
        "moved_sections": list(split.moved_sections),
        "out_body": out_body_str,
        "out_companion": out_companion_str,
        "hashes": {"hash": full_h, "design_hash": d_h, "te_hash": t_h},
        "validation": split.validation.to_dict(),
        "issue_body": split.issue_body,
        "companion_doc": split.companion_doc,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if split.validation.ok else 1


def _follow_errors(text: str, args: argparse.Namespace) -> list[str]:
    title = args.title
    if title is None:
        prefix = re.match(r"【([^】\r\n]+)】", text.lstrip("\ufeff").strip())
        title = prefix[1] if prefix else ""
    return check_follow_reply(
        text, issue_title=title, scenario=args.scenario, markdown=args.markdown,
    )["errors"]


def _receipt_context(args: argparse.Namespace) -> tuple[dict[str, Any] | None, Any, str]:
    from .action_recheck import _bound_owner_forge, hydrate_and_fold_issue
    from .claim_store import find_brief_snapshot
    from .forge import parse_fq_key
    from .forge_factory import build_cli_runtime
    from .store import FakeForge

    unavailable = (None, None, "无简报上下文，未验 done_when 和 fixes 清单、影响范围、来源和基线")
    raw = (args.brief or "").strip()
    parsed = parse_brief_unit_and_attempt(raw)
    if not parsed or (args.unit and args.unit.strip() != parsed[0]) or raw.startswith("brief:"):
        return unavailable
    try:
        ref, key = parse_fq_key(raw)
    except ValueError:
        return unavailable

    def from_issue(forge: Any, source: str, owner: str | None = None):
        issue = forge.get_issue(ref)
        _, folded = hydrate_and_fold_issue(forge, issue, owner or issue.get("assignee"))
        brief = folded.by_key.get(key)
        if brief and brief.get("kind") == "brief":
            return brief, folded, source
        return None

    if args._store_explicit:
        try:
            found = from_issue(FakeForge(args.store, read_only=True), "--store")
            if found:
                return found
        except (OSError, ValueError, KeyError, RuntimeError):
            pass

    if snapshot := find_brief_snapshot(ref, key):
        return snapshot, None, "本地认领 brief_snapshot"

    if not args._store_explicit:
        try:
            runtime = build_cli_runtime(args, fake_forge_cls=lambda path: FakeForge(path, read_only=True))
            owner = resolve_issue_owner(runtime.config, ref, forge=_bound_owner_forge(runtime.forge))
            if owner:
                return from_issue(runtime.forge, "只读 Forge", owner) or unavailable
        except (OSError, ValueError, KeyError, RuntimeError):
            pass
    return unavailable


def _validate_receipt_file(text: str, args: argparse.Namespace, meta: dict[str, Any], guard: OutboundGuard) -> list[str]:
    brief, folded, source = _receipt_context(args)
    meta["note"] = (
        f"{source}。检查 blocking_items 和轮次限域。review_limit、沿用原分支返工和迟到判定以在线 loop receipt 为准"
    )
    try:
        fields, _ = parse_markdown_frontmatter(text)
    except ValidationError:
        fields = {}
    unit, attempt, _, _ = infer_receipt_unit_from_context(
        fields, brief_rec=brief, unit_id=args.unit, brief_key=args.brief,
    )
    if unit:
        meta["unit"] = unit
    if unit in ("1", "2"):
        meta["note"] += "。附设计时优先用 loop receipt --design-file <设计文件>，避免 YAML 多行缩进错误"
    try:
        parsed = preflight_receipt_input(
            text, brief_rec=brief, unit_id=args.unit, brief_key=args.brief, file_path=args.file,
            design_file=args.design_file, max_chars=args.max_chars, detail_link=args.detail_link,
        )
        if parsed.design_content is not None:
            prep = prepare_design_submission(
                parsed.design_content, prev_design=folded.design if folded else None,
                expected_repos=expected_repos_for_issue(folded, folded.issue) if folded else None,
                max_chars=args.max_chars, detail_link=args.detail_link,
                companion_out=args.companion_out, cwd=os.getcwd(),
            )
            if prep.oversized_split:
                assert_rendered_records_no_local_path_leaks([], design_content=prep.content, context="回执", guard=guard)
                if args.companion_out:
                    path = Path(args.companion_out)
                    if path.is_dir():
                        raise ValidationError(f"伴随文档输出路径指向已有目录，无法写入：{path}")
                    if any(parent.exists() and not parent.is_dir() for parent in path.parents):
                        raise ValidationError(f"伴随文档输出路径的父路径不是目录：{path}")
        prior = folded.unit_attempts.get(unit, {}).get(attempt) if folded else None
        validate_offline_receipt(
            parsed, brief_rec=brief, guard=guard,
            pending_problems=[{"pid": pid, "triage": p.triage, "state": p.state}
                              for pid, p in folded.problems.items()] if folded else None,
            latest_review=prior.reviews[-1] if prior and prior.reviews else None,
        )
    except (ValidationError, OSError) as exc:
        return str(exc).splitlines()
    return []


def cmd_template(args: argparse.Namespace) -> int:
    """Offline zero-config template resolver & validator (`loop template <name>`)."""
    name = args.name
    repo_dir = getattr(args, "repo_dir", None)
    as_json = bool(getattr(args, "json", False))

    if getattr(args, "validate", False):
        file_arg = getattr(args, "file", None)
        errors: list[str] = []
        meta: dict[str, Any] = {"name": name}
        if file_arg:
            file_path = Path(file_arg)
            text = file_path.read_text(encoding="utf-8")
            meta["file"] = str(file_path)
            brief = getattr(args, "brief", None) or ""
            repo = brief.partition("#")[0] if ":brief:" in brief else ""
            guard = offline_guard(repo, repo_dir=repo_dir)
            if name not in {"receipt", "ruling", "design", "follow"}:
                guard.check({name: text})
            if name == "design":
                report = validate_design_doc(text, allow_template_placeholders=True, tier="定型")
                if report.repos:
                    guard = offline_guard(report.repos[0], participants=report.repos, repo_dir=repo_dir)
                guard.check({"design_body": text})
                errors.extend(report.errors)
                errors.extend(check_no_host_call_table(text))
            elif name == "follow":
                errors.extend(_follow_errors(text, args))
            elif name == "brief":
                errors.extend(
                    validate_brief_text(
                        text,
                        session=getattr(args, "session", None) or "阶段",
                        unit_id=getattr(args, "unit", None) or "3.1",
                    )
                )
            elif name == "receipt":
                errors.extend(_validate_receipt_file(text, args, meta, guard))
            elif name == "ruling":
                ruling_unit = getattr(args, "unit", None)
                if not ruling_unit and getattr(args, "brief", None):
                    parsed_br = parse_brief_unit_and_attempt(getattr(args, "brief", None))
                    if parsed_br is None:
                        errors.append(
                            f"--brief 参数格式非法：{getattr(args, 'brief', None)!r}（应为 <主仓>#<号>:brief:<单元>#<次> 或 brief:<单元>#<次>）"
                        )
                    else:
                        ruling_unit = parsed_br[0]
                if not errors:
                    errors.extend(
                        validate_ruling_markdown(
                            text,
                            ruling_unit_id=ruling_unit or "裁决:demo", guard=guard,
                        )
                    )
            elif name == "bell":
                errors.extend(validate_bell_message(text.strip()))
            elif name == "plan":
                errors.extend(validate_plan_input(text))
            elif name == "confirm":
                errors.extend(validate_confirm_input(text))
            elif name == "retro":
                errors.extend(validate_retro_input(text, suffix=file_path.suffix or ".json"))
            else:
                raise ValidationError(f"未知模板名称 {name!r}")
        else:
            raw_brief_arg = getattr(args, "brief", None)
            raw_unit_arg = getattr(args, "unit", None)
            if raw_brief_arg is not None and str(raw_brief_arg).strip():
                if parse_brief_unit_and_attempt(str(raw_brief_arg)) is None:
                    errors.append(
                        f"--brief 参数格式非法：{raw_brief_arg!r}（应为 <主仓>#<号>:brief:<单元>#<次> 或 brief:<单元>#<次>）"
                    )
            if name in {"receipt", "ruling"} and (raw_brief_arg or raw_unit_arg):
                errors.append(f"使用 --brief / --unit 校验 {name} 内容时必须同时提供 --file <路径>")
            if not errors:
                try:
                    tpl = load_template(name, repo_dir=repo_dir)
                    meta["source"] = tpl["source"]
                    meta["path"] = tpl["path"]
                    meta["mode"] = "template_check"
                    if name == "design":
                        report = validate_design_doc(tpl["content"], allow_template_placeholders=True, tier="定型")
                        errors.extend(report.errors)
                        errors.extend(check_no_host_call_table(tpl["content"]))
                    elif name == "follow":
                        errors.extend(_follow_errors(tpl["content"], args))
                    elif name == "bell":
                        errors.extend(validate_bell_message(tpl["content"].strip()))
                    elif name == "plan":
                        errors.extend(validate_plan_input(tpl["content"]))
                    elif name == "confirm":
                        errors.extend(validate_confirm_input(tpl["content"]))
                    elif name == "retro":
                        errors.extend(validate_retro_input(tpl["content"], suffix=Path(tpl["path"]).suffix or ".json"))
                    elif name in {"receipt", "ruling"}:
                        meta["note"] = f"仅校验内置 {name} 模板文件存在性与零宿主绑定；校验实际文件内容请传入 --file <路径> 并配合 --brief 或 --unit"
                except ValidationError as exc:
                    errors.append(str(exc))

        ok = len(errors) == 0
        out = {"ok": ok, **meta, "errors": errors}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if ok else 1

    tpl = load_template(name, repo_dir=repo_dir)
    if as_json:
        print(json.dumps(tpl, ensure_ascii=False, indent=2))
    else:
        print(tpl["content"], end="")
    return 0
