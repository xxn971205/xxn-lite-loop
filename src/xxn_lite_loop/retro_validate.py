"""Pure leaf mechanical validator for the 5-step scientific retrospective report standard.

Enforces the 4 mandatory structured sections (`problem_framing`, `baseline_comparison`,
`review_containment_balance`, `next_experiment`), strict enum whitelists, zero local path leaks,
and zero host/model/pricing-table bindings (Decision #18).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from .remote_path_guard import find_local_machine_path_leaks
from .skills_catalog import check_no_host_or_model_binding

__all__ = [
    "BASELINE_COMPARISON_TYPES",
    "BASELINE_COMPARISON_TYPE_SET",
    "CONTAINMENT_CALIBRATION_DECISIONS",
    "CONTAINMENT_CALIBRATION_DECISION_SET",
    "SCIENTIFIC_RETRO_SECTIONS",
    "check_retro_text_hygiene",
    "validate_scientific_retro_sections",
]

BASELINE_COMPARISON_TYPES: tuple[str, ...] = (
    "离线固定集 A/B",
    "同档位前后对照",
    "首次建基线",
)
BASELINE_COMPARISON_TYPE_SET: frozenset[str] = frozenset(BASELINE_COMPARISON_TYPES)

CONTAINMENT_CALIBRATION_DECISIONS: tuple[str, ...] = (
    "保持",
    "收紧",
    "放松",
)
CONTAINMENT_CALIBRATION_DECISION_SET: frozenset[str] = frozenset(CONTAINMENT_CALIBRATION_DECISIONS)

SCIENTIFIC_RETRO_SECTIONS: tuple[str, ...] = (
    "problem_framing",
    "baseline_comparison",
    "review_containment_balance",
    "next_experiment",
)

_PRICING_TABLE_RE = re.compile(
    r"(?:\$\s*\d+(?:\.\d+)?\s*/\s*1[kKmM]\b|"
    r"\b(?:price_per_1[km]|usd_per_1[km]|pricing_table|token_price_table|model_pricing|price_table)\b)",
    re.IGNORECASE,
)


def _is_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _is_nonempty_str_or_str_list(val: Any) -> bool:
    if _is_nonempty_str(val):
        return True
    return isinstance(val, list) and bool(val) and all(_is_nonempty_str(x) for x in val)


def _is_nonempty_structured_evidence(val: Any) -> bool:
    if _is_nonempty_str_or_str_list(val):
        return True
    if isinstance(val, Mapping) and bool(val):
        return any(
            _is_nonempty_str(v)
            or (isinstance(v, (int, float)) and not isinstance(v, bool))
            or _is_nonempty_structured_evidence(v)
            for v in val.values()
        )
    return False


def _in_str_set(val: Any, allowed: frozenset[str]) -> bool:
    return isinstance(val, str) and val in allowed


def _iter_strings(obj: Any, prefix: str = "") -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(obj, str):
        found.append((prefix, obj))
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            child = f"{prefix}.{k}" if prefix else str(k)
            found.extend(_iter_strings(v, child))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            child = f"{prefix}[{idx}]"
            found.extend(_iter_strings(item, child))
    return found


def check_retro_text_hygiene(text: str, *, label: str = "") -> list[str]:
    """Check one text value against local machine path leaks and Decision #18 host/model/pricing bindings."""
    if not isinstance(text, str) or not text:
        return []
    errs: list[str] = []
    prefix = f"{label}: " if label else ""
    leaks = find_local_machine_path_leaks(text)
    if leaks:
        errs.append(f"{prefix}包含未脱敏本机路径（{leaks[0]}）")
    binding_errs = check_no_host_or_model_binding(text, label=label)
    errs.extend(binding_errs)
    m_price = _PRICING_TABLE_RE.search(text)
    if m_price:
        errs.append(f"{prefix}禁止写入模型/Token 价格表绑定（命中 {m_price.group(0)!r}，决定清单第 18 条）")
    return list(dict.fromkeys(errs))


def validate_scientific_retro_sections(report: Mapping[str, Any]) -> tuple[list[str], dict[str, Any]]:
    """Mechanically validate the 4 mandatory 5-step scientific retrospective sections.

    Returns `(errors, section_summary)`.
    """
    errors: list[str] = []
    summary: dict[str, Any] = {
        "scientific_sections_checked": True,
        "comparison_type": None,
        "calibration": None,
    }

    pf = report.get("problem_framing")
    if not isinstance(pf, Mapping):
        errors.append("缺少必填段 problem_framing（须包含 essential_problem、hypotheses、excluded_confounders）")
    else:
        if not _is_nonempty_str(pf.get("essential_problem")):
            errors.append("problem_framing.essential_problem 必须是非空字符串（重述本质瓶颈）")
        if not _is_nonempty_str_or_str_list(pf.get("hypotheses")):
            errors.append("problem_framing.hypotheses 必须是非空字符串或非空字符串列表（待检验假设）")
        if not _is_nonempty_str_or_str_list(pf.get("excluded_confounders")):
            errors.append("problem_framing.excluded_confounders 必须是非空字符串或非空字符串列表（显式剔除混淆变量）")

    bc = report.get("baseline_comparison")
    if not isinstance(bc, Mapping):
        errors.append("缺少必填段 baseline_comparison（须包含 comparison_type、baseline_anchor、breakdown_comparison）")
    else:
        ctype = bc.get("comparison_type")
        if not _in_str_set(ctype, BASELINE_COMPARISON_TYPE_SET):
            errors.append(
                f"baseline_comparison.comparison_type={ctype!r} 非法，允许：{list(BASELINE_COMPARISON_TYPES)}"
            )
        else:
            summary["comparison_type"] = str(ctype)
        if not _is_nonempty_str(bc.get("baseline_anchor")):
            errors.append("baseline_comparison.baseline_anchor 必须是非空字符串（基线锚点）")
        if not _is_nonempty_structured_evidence(bc.get("breakdown_comparison")):
            errors.append("baseline_comparison.breakdown_comparison 必须提供非空四段耗时/三分账成本对比")

    rcb = report.get("review_containment_balance")
    if not isinstance(rcb, Mapping):
        errors.append(
            "缺少必填段 review_containment_balance（须包含 under_containment_signals、over_containment_signals、calibration）"
        )
    else:
        if not _is_nonempty_structured_evidence(rcb.get("under_containment_signals")):
            errors.append("review_containment_balance.under_containment_signals 必须提供非空遏制不足信号说明")
        if not _is_nonempty_structured_evidence(rcb.get("over_containment_signals")):
            errors.append("review_containment_balance.over_containment_signals 必须提供非空过度遏制信号说明")
        cal = rcb.get("calibration")
        if not _in_str_set(cal, CONTAINMENT_CALIBRATION_DECISION_SET):
            errors.append(
                f"review_containment_balance.calibration={cal!r} 非法，允许：{list(CONTAINMENT_CALIBRATION_DECISIONS)}"
            )
        else:
            summary["calibration"] = str(cal)

    ne = report.get("next_experiment")
    if not isinstance(ne, Mapping):
        errors.append("缺少必填段 next_experiment（须包含 metric、baseline_anchor、success_criteria、rollback_criteria）")
    else:
        if not _is_nonempty_str_or_str_list(ne.get("metric")):
            errors.append("next_experiment.metric 必须是非空字符串或非空字符串列表（验证指标）")
        if not _is_nonempty_str(ne.get("baseline_anchor")):
            errors.append("next_experiment.baseline_anchor 必须是非空字符串（基线锚点）")
        if not _is_nonempty_str(ne.get("success_criteria")):
            errors.append("next_experiment.success_criteria 必须是非空字符串（成功判据）")
        if not _is_nonempty_str(ne.get("rollback_criteria")):
            errors.append("next_experiment.rollback_criteria 必须是非空字符串（回退判据）")

    for field_path, text_val in _iter_strings(report):
        errors.extend(check_retro_text_hygiene(text_val, label=field_path or "report"))

    return list(dict.fromkeys(errors)), summary
