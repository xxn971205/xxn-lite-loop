"""Pure leaf mechanical validator for the 5-step scientific retrospective report standard.

Enforces the 4 mandatory structured sections (`problem_framing`, `baseline_comparison`,
`review_containment_balance`, `next_experiment`), strict enum whitelists, zero local path leaks,
and zero host/model/pricing-table bindings (Decision #18).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from .remote_path_guard import _mask_web_url_paths, find_local_machine_path_leaks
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

_STOP = r"\s\"'`<>)\]}*，。；：、）】》”’"
_POSIX_SEP = r"(?:\\/|/)"
_POSIX_SEG = rf"[^{_STOP}/\\]+"
_ANY_SEP = r"(?:\\\\|\\/|\\|/)"
_POSIX_LOCAL_ROOTS = (
    "Users|home|root|opt|var|etc|tmp|private|Volumes|mnt|srv|usr|"
    "Applications|Library|System|media|proc|sys|dev|run|boot|bin|sbin|lib|lib64|cygdrive|wsl"
)
_EXTRA_LOCAL_ABS_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        rf"(?<![A-Za-z0-9_])(?:(?:\\\\\\\\|\\\\)\?{_ANY_SEP})?[A-Za-z]:{_ANY_SEP}[^{_STOP}]+",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?<![A-Za-z0-9_])file:{_POSIX_SEP}{_POSIX_SEP}[^{_STOP}]+",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?<![A-Za-z0-9._/\-]){_POSIX_SEP}(?:{_POSIX_LOCAL_ROOTS}){_POSIX_SEP}[^{_STOP}]+",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?<![A-Za-z0-9._/\-+~%>}}\])\u4e00-\u9fff]){_POSIX_SEP}{_POSIX_SEG}{_POSIX_SEP}{_POSIX_SEG}(?:{_POSIX_SEP}{_POSIX_SEG})*",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?<![A-Za-z0-9._/\-])~{_POSIX_SEP}[^{_STOP}]+",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?<![A-Za-z0-9._/\-])(?:\\\\\\\\|\\\\)[A-Za-z0-9._-]+(?:\\\\|\\)[^{_STOP}]+",
        re.IGNORECASE,
    ),
)

_CJK_GLUED_POSIX_PATH_RE = re.compile(
    rf"(?<=[\u4e00-\u9fff]){_POSIX_SEP}{_POSIX_SEG}{_POSIX_SEP}{_POSIX_SEG}(?:{_POSIX_SEP}{_POSIX_SEG})*"
)
_ASCII_PATH_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_FILE_EXT_RE = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,7}$")

_PRICING_TABLE_RE = re.compile(
    r"(?:"
    r"(?:\$|USD|¥|￥|RMB|CNY)\s*\d+(?:\.\d+)?\s*(?:/|\bper\s+|每\s*)(?:1\s*[kKmM]\b|million\b|thousand\b|百万|千|token\b)|"
    r"\d+(?:\.\d+)?\s*(?:USD|美元|元|RMB|CNY)\s*(?:/|\bper\s+|每\s*)(?:1\s*[kKmM]\b|million\b|thousand\b|百万|千|token\b)|"
    r"\b(?:price_per_1[km]|usd_per_1[km]|cost_per_1[km]|pricing_table|token_price_table|model_pricing|price_table)\b|"
    r"(?:输入|输出|缓存|token)\s*(?:单价|价格)\s*(?:[:=：为是]\s*)?(?:\$|USD|¥|￥|RMB|CNY)?\s*\d+(?:\.\d+)?"
    r")",
    re.IGNORECASE,
)

_EXTRA_MODEL_TOKEN_RE = re.compile(
    r"(?:"
    r"\bqwen(?:\d+(?:\.\d+)?(?:[-_ ]?[a-z0-9.]+)*)?\b|"
    r"\bllama[-_ ]?\d+(?:\.\d+)?(?:[-_ ]?[a-z0-9.]+)?\b|"
    r"\b(?:mistral|mixtral)(?:[-_ ]?\d+(?:\.\d+)?[a-z]?)?\b|"
    r"\b(?:grok|glm|yi|internlm|baichuan|minimax)[-_ ]?\d+(?:\.\d+)?(?:[-_ ]?[a-z0-9.]+)?\b|"
    r"\b(?:kimi[-_ ]?k\d+|doubao[-_ ]?(?:pro|lite|\d+(?:\.\d+)?)|seed[-_ ]?\d+\.\d+)\b|"
    r"\b(?:pin_model|fixed_model|hardcoded_model)\b"
    r")",
    re.IGNORECASE,
)

_FIXED_MODEL_PHRASE_RE = re.compile(
    r"(?:模型固定使用|固定使用模型|强制指定模型|固定绑定模型|固定选用模型|锁定模型为|切换至指定模型)"
)

_NEGATION_PREFIX_RE = re.compile(
    r"(?:不应该|不应当|不允许|不得|不应|不能|不要|不可|禁止|严禁|绝不|决不|切勿|切忌|避免|杜绝|不|禁|零|无|非|勿)(?:再|将|把)?\s*$"
)
_DOUBLE_NEGATION_PREFIX_RE = re.compile(
    r"(?:不可|不能|不得|不应|并非|不是|绝非|无|非|未尝)\s*(?:不|无|非)\s*$"
)
_CLAUSE_BREAK_RE = re.compile(
    r"[，,。；;！？!?\n：:）】》”’)\]}]|(?:以防|以免|防止|否则|从而|导致|以便|用于|确保|保证)"
)
_REVERSING_SUFFIX_RE = re.compile(
    r"(?:被)?(?:遗漏|漏掉|遗失|缺失|缺少|跳过|忽略|绕过|失效|失败|不生效|没生效|未生效|未执行|未启用|未开启|未落地|无法生效|无法执行|落空|中断|取消|移除|关闭|删除|丢弃|禁用|弱化|放宽|破坏)"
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


def _is_cjk_glued_posix_path_leak(raw: str) -> bool:
    segs = [s for s in raw.replace(r"\/", "/").split("/") if s]
    if len(segs) < 2:
        return False
    if _FILE_EXT_RE.search(segs[-1]):
        return True
    return all(_ASCII_PATH_SEG_RE.match(s) for s in segs) and any(c.islower() for s in segs for c in s)


def _find_extra_local_abs_paths(text: str) -> list[str]:
    masked = _mask_web_url_paths(text)
    found: list[str] = []
    for pat in _EXTRA_LOCAL_ABS_PATH_PATTERNS:
        m = pat.search(masked)
        if m:
            found.append(text[m.start():m.end()])
    for m in _CJK_GLUED_POSIX_PATH_RE.finditer(masked):
        candidate = text[m.start():m.end()]
        if _is_cjk_glued_posix_path_leak(candidate):
            found.append(candidate)
            break
    return found


def _find_unnegated_model_binding_phrase(text: str) -> str | None:
    for m in _FIXED_MODEL_PHRASE_RE.finditer(text):
        prefix = text[:m.start()]
        if _NEGATION_PREFIX_RE.search(prefix) is None or _DOUBLE_NEGATION_PREFIX_RE.search(prefix) is not None:
            return m.group(0)
        clause_tail = _CLAUSE_BREAK_RE.split(text[m.end():], maxsplit=1)[0]
        if _REVERSING_SUFFIX_RE.search(clause_tail) is not None:
            return m.group(0)
    return None


def check_retro_text_hygiene(text: str, *, label: str = "") -> list[str]:
    """Check one text value against local machine path leaks and Decision #18 host/model/pricing bindings."""
    if not isinstance(text, str) or not text:
        return []
    errs: list[str] = []
    prefix = f"{label}: " if label else ""
    leaks = find_local_machine_path_leaks(text) or _find_extra_local_abs_paths(text)
    if leaks:
        errs.append(f"{prefix}包含未脱敏本机路径（{leaks[0]}）")
    binding_errs = check_no_host_or_model_binding(text, label=label)
    errs.extend(binding_errs)
    m_model = _EXTRA_MODEL_TOKEN_RE.search(text)
    if m_model:
        errs.append(f"{prefix}禁止写入固定模型绑定（命中 {m_model.group(0)!r}，决定清单第 18 条）")
    bad_phrase = _find_unnegated_model_binding_phrase(text)
    if bad_phrase:
        errs.append(f"{prefix}禁止写入固定模型绑定（命中 {bad_phrase!r}，决定清单第 18 条）")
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
