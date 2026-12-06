"""Offline read-only CLI subcommands for 5.3 message templates & 5.8 design document check/convert."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .design_doc import (
    ValidationError,
    build_missing_design_prompt,
    check_no_host_call_table,
    compute_design_hashes,
    convert_existing_design_doc,
    validate_converted_design,
    validate_design_doc,
)
from .messages import (
    load_template,
    validate_bell_message,
    validate_brief_text,
    validate_receipt_markdown,
    validate_ruling_markdown,
)

__all__ = [
    "cmd_design_check",
    "cmd_design_convert",
    "cmd_template",
]


def _split_csv(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def cmd_design_check(args: argparse.Namespace) -> int:
    """Offline zero-config 5.8 design document validator (`loop design-check`)."""
    file_path = Path(args.file)
    content = file_path.read_text(encoding="utf-8")
    expected_repos = _split_csv(getattr(args, "repos", None)) or None
    report = validate_design_doc(content, expected_repos=expected_repos)
    full_h, d_h, t_h = compute_design_hashes(content)
    prompt = build_missing_design_prompt(report)

    payload: dict[str, Any] = {
        "ok": report.ok,
        "file": str(file_path),
        "missing": list(report.missing),
        "hashes": {"hash": full_h, "design_hash": d_h, "te_hash": t_h},
        "validation": report.to_dict(),
        "missing_prompt": prompt.to_dict() if prompt is not None else None,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if report.ok else 1


def cmd_design_convert(args: argparse.Namespace) -> int:
    """Offline zero-config 5.8 existing design doc converter (`loop design-convert`)."""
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

    out_path_str: str | None = None
    if getattr(args, "out", None):
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(result.markdown, encoding="utf-8")
        out_path_str = str(out_path)

    payload: dict[str, Any] = {
        "ok": result.validation.ok and not conv_errors,
        "source_link": result.source_link,
        "out": out_path_str,
        "mapped_sections": list(result.mapped_sections),
        "unmapped_headings": list(result.unmapped_headings),
        "finalized_preserved": list(result.finalized_preserved),
        "hashes": dict(result.hashes),
        "missing": list(result.validation.missing),
        "validation": result.validation.to_dict(),
        "conversion_errors": conv_errors,
        "missing_prompt": result.missing_prompt.to_dict() if result.missing_prompt is not None else None,
        "markdown": result.markdown,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if not conv_errors else 1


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
            if name == "design":
                report = validate_design_doc(text)
                errors.extend(report.errors)
                errors.extend(check_no_host_call_table(text))
            elif name == "brief":
                errors.extend(
                    validate_brief_text(
                        text,
                        session=getattr(args, "session", None) or "阶段",
                        unit_id=getattr(args, "unit", None) or "3.1",
                    )
                )
            elif name == "receipt":
                errors.extend(
                    validate_receipt_markdown(
                        text,
                        unit_id=getattr(args, "unit", None) or "3.1",
                    )
                )
            elif name == "ruling":
                errors.extend(
                    validate_ruling_markdown(
                        text,
                        ruling_unit_id=getattr(args, "unit", None) or "裁决:demo",
                    )
                )
            elif name == "bell":
                errors.extend(validate_bell_message(text.strip()))
            else:
                raise ValidationError(f"未知模板名称 {name!r}")
        else:
            try:
                tpl = load_template(name, repo_dir=repo_dir)
                meta["source"] = tpl["source"]
                meta["path"] = tpl["path"]
                if name == "bell":
                    errors.extend(validate_bell_message(tpl["content"].strip()))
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
