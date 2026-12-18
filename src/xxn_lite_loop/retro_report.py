"""5.11 deep retrospective 4-path root-cause diagnosis and repeated-noncompliance validator.

Enforces structure-first remediation (code/check/CI -> hard config -> doc/prompt with
mandatory `why_not_hardened`), strict destination/delivery-mode whitelists, and the
2026-12-07 AI repeated-noncompliance loop (prefer hardening; otherwise route to
`Loop 本身` `methods/*.md` with one redacted `counterexample_summary`).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .remote_path_guard import find_local_machine_path_leaks
from .retro_validate import (
    BASELINE_COMPARISON_TYPES,
    CONTAINMENT_CALIBRATION_DECISIONS,
    SCIENTIFIC_RETRO_SECTIONS,
    validate_scientific_retro_sections,
)

ROOT_CAUSE_CATEGORIES: tuple[str, ...] = (
    "工程规范与基建",
    "个人规范与偏好",
    "Loop 本身",
    "本次需求偶发因素",
)
ROOT_CAUSE_CATEGORY_SET: frozenset[str] = frozenset(ROOT_CAUSE_CATEGORIES)

FIX_LAYERS: tuple[str, ...] = (
    "工程结构/校验/CI",
    "硬配置",
    "文档/提示词",
)
FIX_LAYER_SET: frozenset[str] = frozenset(FIX_LAYERS)

DESTINATIONS: tuple[str, ...] = (
    "个人",
    "工程",
    "Loop",
    "无需改动",
)
DESTINATION_SET: frozenset[str] = frozenset(DESTINATIONS)

DELIVERY_MODES_BY_DEST: dict[str, frozenset[str]] = {
    "个人": frozenset({"update_personal_config", "clean_config_conflict"}),
    "工程": frozenset({"issue", "branch_pr", "new_loop_demand"}),
    "Loop": frozenset({"issue", "fork_pr"}),
    "无需改动": frozenset({"none"}),
}

ALLOWED_DEST_BY_ROOT_CAUSE: dict[str, frozenset[str]] = {
    "工程规范与基建": frozenset({"工程", "无需改动"}),
    "个人规范与偏好": frozenset({"个人", "无需改动"}),
    "Loop 本身": frozenset({"Loop", "无需改动"}),
    "本次需求偶发因素": frozenset({"无需改动"}),
}

BUNDLED_METHOD_FILES: frozenset[str] = frozenset(
    {
        "methods/common.md",
        "methods/intake.md",
        "methods/planning.md",
        "methods/delivery.md",
        "methods/fix.md",
        "methods/verification.md",
        "methods/release.md",
        "methods/retro.md",
        "methods/ruling.md",
        "methods/follow.md",
    }
)

ALLOWED_PERSONAL_TARGET_FILES: frozenset[str] = frozenset(
    {"preferences.yaml", "hints.md", "redact.yaml"}
)

_ISSUE_REF_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+#[1-9]\d*$")
_RETRO_HTML_BLOCK_RE = re.compile(r"<!--\s*retro:v1\s*(\{.*?\})\s*-->", re.DOTALL)
_JSON_FENCE_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)
_RAW_CREDENTIAL_OR_PATH_RE = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9_]{12,}|glpat-[A-Za-z0-9_\-]{12,}|sk-[A-Za-z0-9]{16,}|"
    r"AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"/Users/[^\s`\"']+/|/home/[^\s`\"']+/|[A-Za-z]:\\Users\\[^\s`\"']+\\|```)"
)


@dataclass(frozen=True)
class ReportValidationResult:
    ok: bool
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "summary": self.summary,
        }


def _is_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _in_str_set(val: Any, allowed: frozenset[str]) -> bool:
    return isinstance(val, str) and val in allowed


def parse_retro_report_text(text: str, *, suffix: str = ".json") -> dict[str, Any]:
    """Parse retrospective report from JSON text or Markdown containing `<!-- retro:v1 {...} -->` / json fence."""
    raw = text.strip()
    if not raw:
        raise ValueError("复盘报告内容为空")
    if suffix.lower() == ".json" or raw.startswith("{"):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"复盘报告 JSON 解析失败：{exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("复盘报告顶层必须是 JSON 对象")
        return parsed

    m_html = _RETRO_HTML_BLOCK_RE.search(raw)
    if m_html:
        try:
            parsed = json.loads(m_html.group(1))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Markdown 内嵌 retro:v1 JSON 解析失败：{exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("retro:v1 载荷必须是 JSON 对象")
        return parsed

    m_fence = _JSON_FENCE_RE.search(raw)
    if m_fence:
        try:
            parsed = json.loads(m_fence.group(1))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Markdown ```json 块解析失败：{exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("Markdown ```json 块顶层必须是 JSON 对象")
        return parsed

    raise ValueError("Markdown 复盘报告未找到合法的 `<!-- retro:v1 {...} -->` 或 ```json 块")


def load_retro_report(path: str | Path) -> dict[str, Any]:
    """Read and parse a retrospective report `.json` or `.md` file from disk."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"复盘报告文件不存在：{p}")
    text = p.read_text(encoding="utf-8")
    return parse_retro_report_text(text, suffix=p.suffix)


def _validate_target(item_id: str, dest: str, mode: str, target: Any, errors: list[str]) -> None:
    if not isinstance(target, Mapping):
        errors.append(f"建议项 {item_id!r} 缺少合法对象字段 target")
        return

    if dest == "个人":
        fname = target.get("file")
        if not _in_str_set(fname, ALLOWED_PERSONAL_TARGET_FILES):
            errors.append(
                f"建议项 {item_id!r}（个人去向）target.file 必须为 {sorted(ALLOWED_PERSONAL_TARGET_FILES)} 之一，收到 {fname!r}"
            )
    elif dest == "工程":
        if not _is_nonempty_str(target.get("forge_kind")):
            errors.append(f"建议项 {item_id!r}（工程去向）target.forge_kind 不能为空")
        if not _is_nonempty_str(target.get("host")):
            errors.append(f"建议项 {item_id!r}（工程去向）target.host 不能为空")
        if not _is_nonempty_str(target.get("repo")):
            errors.append(f"建议项 {item_id!r}（工程去向）target.repo 不能为空")
        if mode == "branch_pr" and not _is_nonempty_str(target.get("target_branch")):
            errors.append(f"建议项 {item_id!r}（工程 branch_pr）target.target_branch 不能为空")
    elif dest == "Loop":
        if not _is_nonempty_str(target.get("forge_kind")):
            errors.append(f"建议项 {item_id!r}（Loop 去向）target.forge_kind 不能为空")
        if not _is_nonempty_str(target.get("host")):
            errors.append(f"建议项 {item_id!r}（Loop 去向）target.host 不能为空")
        if not _is_nonempty_str(target.get("loop_repo")):
            errors.append(f"建议项 {item_id!r}（Loop 去向）target.loop_repo 不能为空")
        if mode == "fork_pr":
            if not _is_nonempty_str(target.get("fork_repo")):
                errors.append(f"建议项 {item_id!r}（Loop fork_pr）target.fork_repo 不能为空")
            if not _is_nonempty_str(target.get("head_branch")):
                errors.append(f"建议项 {item_id!r}（Loop fork_pr）target.head_branch 不能为空")


def _validate_item(
    idx: int,
    item: Any,
    seen_ids: set[str],
    errors: list[str],
    warnings: list[str],
    *,
    check_loop_outbound_paths: bool = True,
) -> None:
    prefix = f"items[{idx}]"
    if not isinstance(item, Mapping):
        errors.append(f"{prefix} 必须是对象")
        return

    item_id = item.get("id")
    if not _is_nonempty_str(item_id):
        errors.append(f"{prefix}.id 必须是非空字符串")
        item_id_label = f"#{idx}"
    else:
        item_id_label = str(item_id).strip()
        if item_id_label in seen_ids:
            errors.append(f"建议项 id {item_id_label!r} 重复")
        seen_ids.add(item_id_label)

    evidence = item.get("metric_evidence")
    evidence_ok = _is_nonempty_str(evidence) or (
        isinstance(evidence, list) and bool(evidence) and all(_is_nonempty_str(e) for e in evidence)
    )
    if not evidence_ok:
        errors.append(f"建议项 {item_id_label!r} 缺少非空 metric_evidence（不得凭印象空谈）")

    root_cause = item.get("root_cause_category")
    root_cause_valid = _in_str_set(root_cause, ROOT_CAUSE_CATEGORY_SET)
    if not root_cause_valid:
        errors.append(
            f"建议项 {item_id_label!r} root_cause_category={root_cause!r} 非法，允许：{list(ROOT_CAUSE_CATEGORIES)}"
        )

    fix_layer = item.get("fix_layer")
    if not _in_str_set(fix_layer, FIX_LAYER_SET):
        errors.append(
            f"建议项 {item_id_label!r} fix_layer={fix_layer!r} 非法，允许：{list(FIX_LAYERS)}"
        )

    dest = item.get("destination")
    dest_valid = _in_str_set(dest, DESTINATION_SET)
    if not dest_valid:
        errors.append(
            f"建议项 {item_id_label!r} destination={dest!r} 非法，允许：{list(DESTINATIONS)}"
        )

    mode = item.get("delivery_mode")
    mode_valid = False
    if dest_valid and dest in DELIVERY_MODES_BY_DEST:
        mode_valid = _in_str_set(mode, DELIVERY_MODES_BY_DEST[dest])
        if not mode_valid:
            errors.append(
                f"建议项 {item_id_label!r} destination={dest!r} 不允许 delivery_mode={mode!r}，"
                f"允许：{sorted(DELIVERY_MODES_BY_DEST[dest])}"
            )

    if root_cause_valid and dest_valid and root_cause in ALLOWED_DEST_BY_ROOT_CAUSE:
        if dest not in ALLOWED_DEST_BY_ROOT_CAUSE[root_cause]:
            errors.append(
                f"建议项 {item_id_label!r} 根因 {root_cause!r} 与去向 {dest!r} 不一致，"
                f"允许去向：{sorted(ALLOWED_DEST_BY_ROOT_CAUSE[root_cause])}"
            )

    if not _is_nonempty_str(item.get("proposal")):
        errors.append(f"建议项 {item_id_label!r} 缺少非空 proposal")

    # Structure-first hard gate: ALL doc/prompt items MUST justify why not hardened
    if fix_layer == "文档/提示词":
        if not _is_nonempty_str(item.get("why_not_hardened")):
            errors.append(
                f"建议项 {item_id_label!r} fix_layer='文档/提示词' 时必须填写非空 why_not_hardened（先结构/校验/CI → 再硬配置 → 最后改文档/提示词）"
            )

    if dest_valid and mode_valid:
        _validate_target(item_id_label, dest, mode, item.get("target"), errors)

    if dest == "Loop" and not (
        _is_nonempty_str(item.get("outbound_title")) and _is_nonempty_str(item.get("outbound_body"))
    ):
        warnings.append(
            f"建议项 {item_id_label!r} 为 Loop 去向，落地前须补齐已脱敏的 outbound_title 与 outbound_body"
        )

    if dest_valid and dest in {"工程", "Loop"}:
        check_fields = (
            ("title", "body", "labels", "proposal", "why_not_hardened", "metric_evidence")
            if dest == "工程"
            else (
                ("outbound_title", "outbound_body", "counterexample_summary", "proposal", "why_not_hardened", "metric_evidence")
                if check_loop_outbound_paths
                else ("proposal", "why_not_hardened", "metric_evidence")
            )
        )
        for fname in check_fields:
            fval = item.get(fname)
            texts = fval if isinstance(fval, list) else ([fval] if isinstance(fval, str) else [])
            for text_val in texts:
                if not isinstance(text_val, str):
                    continue
                leaks = find_local_machine_path_leaks(text_val)
                if leaks:
                    errors.append(
                        f"建议项 {item_id_label!r} 字段 {fname} 包含未脱敏本机路径（{leaks[0]}），禁止外发到远端"
                    )
                    break


def _validate_repeated_noncompliance(
    entries: Any, items_by_id: Mapping[str, Mapping[str, Any]], errors: list[str]
) -> dict[str, int]:
    counts = {"total": 0, "can_harden": 0, "route_to_loop_methods": 0}
    if entries is None:
        return counts
    if not isinstance(entries, list):
        errors.append("repeated_noncompliance 必须是列表")
        return counts

    for idx, entry in enumerate(entries):
        prefix = f"repeated_noncompliance[{idx}]"
        if not isinstance(entry, Mapping):
            errors.append(f"{prefix} 必须是对象")
            continue
        counts["total"] += 1

        if not _is_nonempty_str(entry.get("rule_name")):
            errors.append(f"{prefix}.rule_name 必须是非空字符串")

        occ = entry.get("occurrences")
        if not _is_strict_int(occ) or occ < 1:
            errors.append(f"{prefix}.occurrences 必须是 >= 1 的整数")

        summary = entry.get("counterexample_summary")
        if not _is_nonempty_str(summary):
            errors.append(f"{prefix}.counterexample_summary 必须填写 1 条脱敏后的触发反例摘要")
        elif _RAW_CREDENTIAL_OR_PATH_RE.search(str(summary)) or find_local_machine_path_leaks(str(summary)):
            errors.append(
                f"{prefix}.counterexample_summary 疑似包含未脱敏凭据、本机绝对路径或代码块，请先脱敏"
            )

        linked_id = entry.get("item_id")
        linked_item: Mapping[str, Any] | None = None
        if not _is_nonempty_str(linked_id):
            errors.append(f"{prefix}.item_id 必须绑定 items 中可逐项审批的建议项 id")
        else:
            linked_item = items_by_id.get(str(linked_id).strip())
            if linked_item is None:
                errors.append(f"{prefix}.item_id={linked_id!r} 未在 items 中找到对应可审批建议项")
            elif linked_item.get("destination") == "无需改动":
                errors.append(f"{prefix}.item_id={linked_id!r} 绑定建议项不能为 '无需改动'")

        can_harden = entry.get("can_harden")
        if not isinstance(can_harden, bool):
            errors.append(f"{prefix}.can_harden 必须是布尔值 true/false")
        elif can_harden is True:
            counts["can_harden"] += 1
            if not _is_nonempty_str(entry.get("harden_proposal")):
                errors.append(f"{prefix} can_harden=true 时必须填写非空 harden_proposal（优先硬化为代码/校验/CI）")
            if linked_item is not None and not _in_str_set(
                linked_item.get("fix_layer"), frozenset({"工程结构/校验/CI", "硬配置"})
            ):
                errors.append(
                    f"{prefix} can_harden=true 时绑定建议项 {linked_id!r} 的 fix_layer 必须为 '工程结构/校验/CI' 或 '硬配置'"
                )
        else:
            counts["route_to_loop_methods"] += 1
            if not _is_nonempty_str(entry.get("reason_cannot_harden")):
                errors.append(f"{prefix} can_harden=false 时必须填写非空 reason_cannot_harden")
            tmf = entry.get("target_method_file")
            if not _in_str_set(tmf, BUNDLED_METHOD_FILES):
                errors.append(
                    f"{prefix}.target_method_file={tmf!r} 非法，必须指向内置 methods/*.md 之一"
                )
            if linked_item is not None:
                if linked_item.get("root_cause_category") != "Loop 本身" or linked_item.get("destination") != "Loop":
                    errors.append(
                        f"{prefix} can_harden=false 时绑定建议项 {linked_id!r} 必须归属 'Loop 本身' 且 destination='Loop'"
                    )
                tgt = linked_item.get("target")
                if not isinstance(tgt, Mapping) or tgt.get("method_file") != tmf:
                    errors.append(
                        f"{prefix} can_harden=false 时绑定建议项 {linked_id!r} target.method_file 必须与 {tmf!r} 一致"
                    )
                item_ce = linked_item.get("counterexample_summary")
                if not _is_nonempty_str(item_ce) or (
                    _is_nonempty_str(summary) and str(item_ce).strip() != str(summary).strip()
                ):
                    errors.append(
                        f"{prefix} can_harden=false 时绑定建议项 {linked_id!r} 必须携带一致的脱敏 counterexample_summary"
                    )

    return counts


def validate_retro_report(
    report: Mapping[str, Any],
    *,
    check_loop_outbound_paths: bool = True,
    require_scientific_sections: bool = True,
) -> ReportValidationResult:
    """Validate a 5.11 deep retrospective report structure and remediation discipline.

    When `require_scientific_sections=True` (default for `loop retro validate` and
    `loop template retro --validate`), enforces the 5-step scientific retrospective
    mandatory sections (`problem_framing`, `baseline_comparison`,
    `review_containment_balance`, `next_experiment`) and Decision #18 hygiene checks.
    Pass `require_scientific_sections=False` for read-only historical `v: 1` report
    validation and legacy `retro_apply` execution plans.
    """
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(report, Mapping):
        return ReportValidationResult(
            ok=False,
            errors=("复盘报告顶层必须是对象",),
            warnings=(),
            summary={},
        )

    if report.get("v") != 1 or isinstance(report.get("v"), bool):
        errors.append(f"复盘报告顶层字段 v 必须为整数 1，收到 {report.get('v')!r}")

    plan_id = report.get("plan_id")
    if not _is_nonempty_str(plan_id):
        errors.append("复盘报告顶层字段 plan_id 必须是非空字符串")

    source_issues = report.get("source_issues")
    if not isinstance(source_issues, list) or not source_issues:
        errors.append("复盘报告顶层字段 source_issues 必须是非空需求引用列表")
    else:
        for idx, ref in enumerate(source_issues):
            if not isinstance(ref, str) or not _ISSUE_REF_RE.match(ref):
                errors.append(f"source_issues[{idx}]={ref!r} 不是合法的需求引用（格式：仓库#号）")

    items = report.get("items")
    seen_ids: set[str] = set()
    items_by_id: dict[str, Mapping[str, Any]] = {}
    by_root_cause: dict[str, int] = {}
    by_destination: dict[str, int] = {}
    by_fix_layer: dict[str, int] = {}

    if not isinstance(items, list):
        errors.append("复盘报告顶层字段 items 必须是列表")
    else:
        for idx, item in enumerate(items):
            _validate_item(
                idx,
                item,
                seen_ids,
                errors,
                warnings,
                check_loop_outbound_paths=check_loop_outbound_paths,
            )
            if isinstance(item, Mapping):
                iid = item.get("id")
                if _is_nonempty_str(iid) and str(iid).strip() not in items_by_id:
                    items_by_id[str(iid).strip()] = item
                rc = item.get("root_cause_category")
                dst = item.get("destination")
                fl = item.get("fix_layer")
                if _in_str_set(rc, ROOT_CAUSE_CATEGORY_SET):
                    by_root_cause[rc] = by_root_cause.get(rc, 0) + 1
                if _in_str_set(dst, DESTINATION_SET):
                    by_destination[dst] = by_destination.get(dst, 0) + 1
                if _in_str_set(fl, FIX_LAYER_SET):
                    by_fix_layer[fl] = by_fix_layer.get(fl, 0) + 1

    rnc_counts = _validate_repeated_noncompliance(report.get("repeated_noncompliance"), items_by_id, errors)

    scientific_summary: dict[str, Any] = {
        "scientific_sections_checked": False,
        "comparison_type": None,
        "calibration": None,
    }
    if require_scientific_sections:
        sci_errors, scientific_summary = validate_scientific_retro_sections(report)
        errors.extend(sci_errors)

    summary = {
        "plan_id": str(plan_id) if _is_nonempty_str(plan_id) else "",
        "source_issue_count": len(source_issues) if isinstance(source_issues, list) else 0,
        "item_count": len(items) if isinstance(items, list) else 0,
        "by_root_cause": by_root_cause,
        "by_destination": by_destination,
        "by_fix_layer": by_fix_layer,
        "repeated_noncompliance": rnc_counts,
        **scientific_summary,
    }
    return ReportValidationResult(
        ok=not errors,
        errors=tuple(errors),
        warnings=tuple(warnings),
        summary=summary,
    )
