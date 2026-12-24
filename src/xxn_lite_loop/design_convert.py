"""5.8 Demand design document conversion, oversized split, and template loading (pure stdlib)."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .repo_dot_loop import resolve_repo_dot_loop_file
from .file_locks import atomic_write_text

from .design_validate import (
    REQUIRED_DESIGN_SECTIONS,
    TEMPLATES_REPO_DIR,
    DesignValidationReport,
    MissingDesignPrompt,
    ValidationError,
    _canonical_heading,
    _iter_fenced_lines,
    build_missing_design_prompt,
    check_no_host_call_table,
    compute_design_hashes,
    parse_markdown_sections,
    parse_markdown_sections_ordered,
    resolve_design_hashes,
    validate_design_doc,
)

_HEADING_SYNONYM_GROUPS: dict[str, tuple[str, ...]] = {
    "需求目标": ("需求目标", "目标", "背景", "需求背景", "项目背景", "背景与目标", "目标与背景", "goal", "goals", "background", "objective", "objectives"),
    "范围": ("范围", "功能范围", "需求范围", "变更范围", "scope"),
    "验收标准": ("验收标准", "验收条件", "验收口径", "acceptance criteria", "ac"),
    "测试期望": ("测试期望", "测试方案", "测试用例", "验证方案", "测试计划", "test expectations", "test plan", "test cases"),
    "阶段拆分": ("阶段拆分", "实施计划", "开发拆分", "里程碑", "阶段规划", "拆解计划", "implementation plan", "milestones", "stages"),
    "涉及仓库": ("涉及仓库", "相关仓库", "代码仓库", "影响仓库", "仓库清单", "repositories", "repos"),
    "风险与待定问题": ("风险与待定问题", "风险", "待定问题", "开放问题", "风险与问题", "risks", "open questions"),
    "__信任边界__": ("信任边界", "信任边界与明确不防", "安全边界", "trust boundary", "trust boundaries"),
}
_HEADING_SYNONYMS: dict[str, str] = {
    alias: canonical for canonical, aliases in _HEADING_SYNONYM_GROUPS.items() for alias in aliases
}


@dataclass(frozen=True)
class DesignConversionResult:
    markdown: str
    source_link: str
    mapped_sections: list[str]
    unmapped_headings: list[str]
    finalized_preserved: list[str]
    validation: DesignValidationReport
    missing_prompt: MissingDesignPrompt | None
    hashes: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "markdown": self.markdown,
            "source_link": self.source_link,
            "mapped_sections": list(self.mapped_sections),
            "unmapped_headings": list(self.unmapped_headings),
            "finalized_preserved": list(self.finalized_preserved),
            "validation": self.validation.to_dict(),
            "missing": list(self.validation.missing),
            "missing_prompt": self.missing_prompt.to_dict() if self.missing_prompt else None,
            "hashes": dict(self.hashes),
        }


@dataclass(frozen=True)
class OversizedDesignSplit:
    was_split: bool
    issue_body: str
    companion_doc: str
    moved_sections: list[str]
    detail_link: str
    validation: DesignValidationReport
    companion_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "was_split": self.was_split,
            "issue_body": self.issue_body,
            "companion_doc": self.companion_doc,
            "moved_sections": list(self.moved_sections),
            "detail_link": self.detail_link,
            "companion_sha256": self.companion_sha256,
            "validation": self.validation.to_dict(),
        }


@dataclass(frozen=True)
class PreparedDesignSubmission:
    content: str
    full_hash: str
    design_hash: str
    te_hash: str
    report: DesignValidationReport
    companion_doc: str | None
    oversized_split: dict[str, Any] | None


def _map_heading_to_canonical(raw_heading: str) -> str | None:
    cleaned = _canonical_heading(raw_heading)
    key = re.sub(r"^\d+(?:\.\d+)*\s*[、.)．]?\s*", "", cleaned).strip().lower()
    return _HEADING_SYNONYMS.get(key)


def convert_existing_design_doc(
    source_content: str,
    *,
    source_link: str,
    title: str = "",
    main_repo: str = "",
    repos: Sequence[str] | None = None,
    finalized_sections: Sequence[str] | None = None,
    tier: str | None = None,
) -> DesignConversionResult:
    """5.8: Convert an existing PRD/design doc to standard 6-section format with zero content loss."""
    link_clean = (source_link or "").strip()
    if not link_clean:
        raise ValidationError("转换现成设计文档必须提供非空原文链接 source_link（5.8）")

    preamble, ordered_sections = parse_markdown_sections_ordered(source_content)
    extracted_title = ""
    kept_preamble_lines: list[str] = []
    for ln, in_fence in _iter_fenced_lines(preamble):
        if not in_fence and not extracted_title:
            m_h1 = re.match(r"^#\s+(.+?)\s*$", ln)
            if m_h1:
                extracted_title = m_h1.group(1).strip()
                continue
        kept_preamble_lines.append(ln)
    resolved_title = (title or "").strip() or extracted_title or "需求设计文档"
    preamble_body = "\n".join(kept_preamble_lines).strip()

    finalized_set = {s.strip() for s in (finalized_sections or []) if s and s.strip()}
    finalized_lower = {s.lower() for s in finalized_set}

    buckets: dict[str, list[str]] = {sec: [] for sec in REQUIRED_DESIGN_SECTIONS}
    trust_boundary_parts: list[str] = []
    risk_parts: list[str] = []
    mapped_sections: list[str] = []
    unmapped_headings: list[str] = []
    finalized_preserved: list[str] = []

    if preamble_body:
        unmapped_headings.append("前导正文")
        risk_parts.append(f"### 原文归入：前导正文\n{preamble_body}")

    for raw_h, canon_h, body in ordered_sections:
        mapped = _map_heading_to_canonical(raw_h)
        is_finalized = (
            raw_h in finalized_set
            or canon_h in finalized_set
            or raw_h.lower() in finalized_lower
            or canon_h.lower() in finalized_lower
            or (mapped is not None and (mapped in finalized_set or mapped.lower() in finalized_lower))
        )
        formatted_body = f"> （已定稿原样引用）\n{body}" if is_finalized else body

        if mapped == "__信任边界__":
            if "范围" not in mapped_sections:
                mapped_sections.append("范围")
            if is_finalized and raw_h not in finalized_preserved:
                finalized_preserved.append(raw_h)
            if formatted_body:
                trust_boundary_parts.append(formatted_body)
        elif mapped in buckets:
            if mapped not in mapped_sections:
                mapped_sections.append(mapped)
            if is_finalized and raw_h not in finalized_preserved:
                finalized_preserved.append(raw_h)
            if formatted_body:
                buckets[mapped].append(formatted_body)
        elif mapped == "风险与待定问题":
            if is_finalized and raw_h not in finalized_preserved:
                finalized_preserved.append(raw_h)
            if formatted_body:
                risk_parts.append(formatted_body)
        else:
            unmapped_headings.append(raw_h)
            if is_finalized and raw_h not in finalized_preserved:
                finalized_preserved.append(raw_h)
            risk_parts.append(f"### 原文归入：{raw_h}\n{formatted_body}".strip())

    if trust_boundary_parts:
        combined_tb = "\n\n".join(trust_boundary_parts).strip()
        if any(re.search(r"(?m)^###\s+信任边界与明确不防\b", part) for part in buckets["范围"]):
            buckets["范围"].append(combined_tb)
        else:
            buckets["范围"].append(f"### 信任边界与明确不防\n{combined_tb}")

    # Fill `涉及仓库` from CLI args ONLY if source doc didn't provide it
    repo_list: list[str] = []
    if main_repo and main_repo.strip():
        repo_list.append(main_repo.strip())
    for r in repos or []:
        rc = r.strip()
        if rc and rc not in repo_list:
            repo_list.append(rc)
    if not buckets["涉及仓库"] and repo_list:
        lines_repo = [f"- 主仓：{repo_list[0]}"]
        for extra_r in repo_list[1:]:
            lines_repo.append(f"- 参与仓：{extra_r}")
        buckets["涉及仓库"].append("\n".join(lines_repo))

    md_parts: list[str] = [f"# {resolved_title}", f"> 原文链接：{link_clean}"]
    for sec in REQUIRED_DESIGN_SECTIONS:
        sec_body = "\n\n".join(p for p in buckets[sec] if p).strip()
        if sec_body:
            md_parts.append(f"## {sec}\n{sec_body}")
        else:
            md_parts.append(f"## {sec}\n")
    if risk_parts:
        md_parts.append("## 风险与待定问题\n" + "\n\n".join(risk_parts))

    converted_md = "\n\n".join(md_parts).rstrip() + "\n"
    expected_repos_arg = repo_list or None
    validation = validate_design_doc(converted_md, expected_repos=expected_repos_arg, tier=tier)
    missing_prompt = build_missing_design_prompt(validation)
    full_h, d_h, t_h = compute_design_hashes(converted_md)

    return DesignConversionResult(
        markdown=converted_md,
        source_link=link_clean,
        mapped_sections=mapped_sections,
        unmapped_headings=unmapped_headings,
        finalized_preserved=finalized_preserved,
        validation=validation,
        missing_prompt=missing_prompt,
        hashes={"hash": full_h, "design_hash": d_h, "te_hash": t_h},
    )


def validate_converted_design(
    converted_md: str,
    *,
    source_link: str,
    required_unmapped: Sequence[str] | None = None,
    finalized_snippets: Sequence[str] | None = None,
) -> list[str]:
    """Validate a converted design doc preserves source link, unmapped content in 风险与待定问题, and finalized snippets."""
    errors: list[str] = []
    link_clean = (source_link or "").strip()
    if not link_clean or link_clean not in converted_md or "原文链接" not in converted_md:
        errors.append(f"转换后的设计文档未保留原文链接：{link_clean!r}")

    errors.extend(check_no_host_call_table(converted_md))

    sections = parse_markdown_sections(converted_md)
    risk_sec = sections.get("风险与待定问题", "")
    for item in required_unmapped or []:
        if item and item not in risk_sec:
            errors.append(f"未映射原文内容未完整归入「风险与待定问题」：{item!r}")

    for snippet in finalized_snippets or []:
        if snippet and snippet not in converted_md:
            errors.append(f"已定稿片段未逐字原样保留：{snippet!r}")

    return errors


def split_oversized_design_doc(
    content: str,
    *,
    max_chars: int,
    detail_link: str,
    expected_repos: Sequence[str] | None = None,
    tier: str | None = None,
) -> OversizedDesignSplit:
    """5.8: When design exceeds platform length limit, keep 6 required sections + detail link in issue body
    and move optional/extra sections to a companion baseline-branch document."""
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or max_chars < 1:
        raise ValidationError(f"max_chars 必须为正整数，收到 {max_chars!r}")
    link_clean = (detail_link or "").strip()
    if not link_clean:
        raise ValidationError("分拆超长设计文档必须提供非空伴随文档链接 detail_link（5.8）")

    if len(content) <= max_chars:
        return OversizedDesignSplit(
            was_split=False,
            issue_body=content,
            companion_doc="",
            moved_sections=[],
            detail_link=link_clean,
            validation=validate_design_doc(content, expected_repos=expected_repos, tier=tier),
        )

    preamble, ordered_sections = parse_markdown_sections_ordered(content)
    required_set = set(REQUIRED_DESIGN_SECTIONS)
    companion_parts: list[str] = [f"# 详细设计补充文档（原文分拆）\n\n> 对应精简正文链接：{link_clean}"]
    moved_sections: list[str] = []
    required_blocks: list[str] = []
    for raw_h, canon_h, body in ordered_sections:
        block = f"## {raw_h}\n{body}".strip()
        if canon_h in required_set:
            required_blocks.append(block)
        else:
            moved_sections.append(canon_h)
            companion_parts.append(block)

    companion_doc = "\n\n".join(companion_parts).rstrip() + "\n" if moved_sections else ""
    companion_hash = hashlib.sha256(companion_doc.encode("utf-8")).hexdigest()[:12] if companion_doc else ""

    kept_parts: list[str] = []
    if preamble:
        kept_parts.append(preamble)
    if companion_hash:
        kept_parts.append(f"> 详细设计长文（基线分支伴随文档）：{link_clean}（companion_sha256={companion_hash}）")
    else:
        kept_parts.append(f"> 详细设计长文（基线分支伴随文档）：{link_clean}")
    kept_parts.extend(required_blocks)

    issue_body = "\n\n".join(kept_parts).rstrip() + "\n"
    validation = validate_design_doc(issue_body, expected_repos=expected_repos, tier=tier)
    if len(issue_body) > max_chars:
        raise ValidationError(
            f"迁出非必填章节（{moved_sections}）后精简正文仍为 {len(issue_body)} 字符，超过上限 {max_chars}"
        )

    return OversizedDesignSplit(
        was_split=True,
        issue_body=issue_body,
        companion_doc=companion_doc,
        moved_sections=moved_sections,
        detail_link=link_clean,
        validation=validation,
        companion_sha256=companion_hash,
    )


def expected_repos_for_issue(folded: Any, issue: dict[str, Any]) -> list[str]:
    """Derive expected repos for design validation from folded intake.repos, falling back to `[issue['repo']]`."""
    intake = getattr(folded, "intake", None)
    intake_repos = intake.get("repos") if isinstance(intake, dict) else None
    if isinstance(intake_repos, list):
        cleaned = [str(r).strip() for r in intake_repos if str(r).strip()]
        if cleaned:
            return cleaned
    repo = str(issue.get("repo") or "").strip()
    return [repo] if repo else []


def resolve_companion_path(raw_path: str | None, cwd: str | Path | None = None) -> Path | None:
    if not raw_path:
        return None
    p = Path(raw_path)
    if p.is_absolute() or cwd is None:
        return p
    return Path(cwd) / p


def write_text_file_atomic(
    content: str,
    raw_path: str | Path,
    *,
    cwd: str | Path | None = None,
    label: str = "输出文件",
) -> str:
    """Atomically write UTF-8 text to `raw_path` (temp file + fsync + os.replace); map dir/OSError to ValidationError."""
    out_p = resolve_companion_path(str(raw_path), cwd=cwd)
    assert out_p is not None
    try:
        if out_p.exists() and out_p.is_dir():
            raise ValidationError(f"{label}输出路径指向已有目录，无法写入：{out_p}")
        atomic_write_text(out_p, content)
    except OSError as exc:
        raise ValidationError(f"写入{label}失败（{out_p}）：{exc}") from exc
    return str(out_p)


def write_companion_file(companion_doc: str | None, companion_out: str | None, *, cwd: str | Path | None = None) -> str | None:
    if not companion_doc or not companion_out:
        return None
    return write_text_file_atomic(companion_doc, companion_out, cwd=cwd, label="伴随文档")


def prepare_design_submission(
    content: str,
    *,
    prev_design: dict[str, Any] | None = None,
    expected_repos: Sequence[str] | None = None,
    max_chars: int | None = None,
    detail_link: str | None = None,
    companion_out: str | None = None,
    cwd: str | Path | None = None,
    tier: str | None = None,
) -> PreparedDesignSubmission:
    """Apply optional oversized split, resolve upgrade-safe hashes, and validate design doc (pure, zero disk writes)."""
    final_content = content
    companion_doc: str | None = None
    oversized_meta: dict[str, Any] | None = None

    if max_chars is not None:
        link_clean = (detail_link or "").strip()
        if not link_clean:
            raise ValidationError("指定 --max-chars 时必须同时提供非空 --detail-link（5.8）")
        sp = split_oversized_design_doc(
            content,
            max_chars=max_chars,
            detail_link=link_clean,
            expected_repos=expected_repos,
            tier=tier,
        )
        if sp.was_split:
            final_content = sp.issue_body
            companion_doc = sp.companion_doc
            resolved_out = resolve_companion_path(companion_out, cwd=cwd) if companion_out else None
            oversized_meta = {
                "was_split": True,
                "detail_link": sp.detail_link,
                "moved_sections": list(sp.moved_sections),
                "companion_out": str(resolved_out) if resolved_out is not None else None,
                "companion_sha256": sp.companion_sha256,
                "original_chars": len(content),
                "issue_body_chars": len(sp.issue_body),
            }

    full_hash, d_hash, t_hash = resolve_design_hashes(final_content, prev_design=prev_design)
    report = validate_design_doc(final_content, expected_repos=expected_repos, tier=tier)
    return PreparedDesignSubmission(
        content=final_content,
        full_hash=full_hash,
        design_hash=d_hash,
        te_hash=t_hash,
        report=report,
        companion_doc=companion_doc,
        oversized_split=oversized_meta,
    )


def _resolve_optional_loop_home(loop_home: str | Path | None) -> Path | None:
    if loop_home is not None:
        return Path(loop_home)
    env_home = os.environ.get("XXN_LOOP_HOME")
    if env_home:
        if os.name != "nt" and re.match(r"^(?:[A-Za-z]:|\\\\|%USERPROFILE%)", env_home, re.IGNORECASE):
            return None
        expanded = os.path.expanduser(env_home)
        if not os.path.isabs(expanded):
            return None
        return Path(expanded)
    return Path.home() / ".xxn-loop"


def validate_design_template_text(content: str, *, source_path: str = "") -> None:
    """Ensure a design template preserves all 6 required `## ` headings and contains no host call table."""
    sections = parse_markdown_sections(content)
    missing_headings = [sec for sec in REQUIRED_DESIGN_SECTIONS if sec not in sections]
    if missing_headings:
        loc = f"（{source_path}）" if source_path else ""
        raise ValidationError(f"设计模板{loc}缺少 5.8 不可删减的必填章节：{missing_headings}")
    host_errs = check_no_host_call_table(content)
    if host_errs:
        raise ValidationError("；".join(host_errs))


def load_design_template(
    *,
    repo_dir: str | Path | None = None,
    loop_home: str | Path | None = None,
) -> dict[str, Any]:
    """5.8 / Decision #29: Resolve design template with priority repo > personal > built-in default."""
    candidates: list[tuple[str, Path]] = []
    resolved_home = _resolve_optional_loop_home(loop_home)
    if repo_dir is not None:
        template = resolve_repo_dot_loop_file(repo_dir, "templates/design.md", loop_home=resolved_home)
        if template is not None:
            candidates.append(("仓库", template))
    if resolved_home is not None:
        candidates.append(("个人", resolved_home / "templates" / "design.md"))
    candidates.append(("默认", TEMPLATES_REPO_DIR / "design.md"))

    for source, path in candidates:
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            validate_design_template_text(text, source_path=str(path))
            return {
                "name": "design",
                "source": source,
                "path": str(path),
                "content": text,
            }
    raise ValidationError(f"未找到默认设计模板：{TEMPLATES_REPO_DIR / 'design.md'}")
