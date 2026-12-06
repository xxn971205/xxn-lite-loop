"""5.8 Demand design document domain model: fenced-block parsing, deep validation, conversion, split, and template loading."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class ValidationError(ValueError):
    """Raised when a record, template, or design document violates 5.1/5.3/5.8 constraints."""


REQUIRED_DESIGN_SECTIONS: tuple[str, ...] = (
    "需求目标",
    "范围",
    "验收标准",
    "测试期望",
    "阶段拆分",
    "涉及仓库",
)

TEMPLATES_REPO_DIR = Path(__file__).resolve().parent / "templates"

_FENCE_OPEN_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
_H2_RE = re.compile(r"^##\s+(.+?)\s*$")
_H3_RE = re.compile(r"^###\s+(.+?)\s*$")
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+?)\s*$")
_PIPE_SEP_CELL_RE = re.compile(r"^:?-{2,}:?$")

_AC_ID_RE = re.compile(r"\bAC-([1-9]\d*)\b")
_AC_ZERO_RE = re.compile(r"\bAC-0\b")
_TE_ID_RE = re.compile(r"\bTE-([1-9]\d*)\b")
_TE_ZERO_RE = re.compile(r"\bTE-0\b")
_STAGE_ID_RE = re.compile(r"\bS-([1-9]\d*)\b")
_STAGE_ZERO_RE = re.compile(r"\bS-0\b")
_REPO_PATH_RE = re.compile(r"(?<![A-Za-z0-9_./:-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)(?![A-Za-z0-9_./-])")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

_PLACEHOLDER_RE = re.compile(
    r"^(?:tbd|todo|待补充|待定|待完善|待填写|暂无|none|n/a|na|\.{2,}|…+|_+|-+|/+|<[^>]+>)$",
    re.IGNORECASE,
)

_FORBIDDEN_HOST_TOKENS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("t3_thread_launch", re.compile(r"\bt3_thread_launch\b", re.IGNORECASE)),
    ("t3_thread_send", re.compile(r"\bt3_thread_send\b", re.IGNORECASE)),
    ("t3_thread_read", re.compile(r"\bt3_thread_read\b", re.IGNORECASE)),
    ("t3_thread_interrupt", re.compile(r"\bt3_thread_interrupt\b", re.IGNORECASE)),
    ("t3_thread_organize", re.compile(r"\bt3_thread_organize\b", re.IGNORECASE)),
    ("delegate_task", re.compile(r"\bdelegate_task\b", re.IGNORECASE)),
    ("spawn_agent", re.compile(r"\bspawn_agent\b", re.IGNORECASE)),
    ("invoke_subagent", re.compile(r"\binvoke_subagent\b", re.IGNORECASE)),
    ("pstack-t3", re.compile(r"\bpstack-t3\b", re.IGNORECASE)),
    ("acp-mcp-call", re.compile(r"\bacp-mcp-call\b", re.IGNORECASE)),
    ("宿主调用对照表", re.compile(r"宿主调用对照表|(?:claude\s+code|codex|t3(?:\s+code)?|antigravity)\s*(?:调用对照|工具对照|api\s*对照)", re.IGNORECASE)),
)

_HEADING_SYNONYM_GROUPS: dict[str, tuple[str, ...]] = {
    "需求目标": ("需求目标", "目标", "背景", "需求背景", "项目背景", "背景与目标", "目标与背景", "goal", "goals", "background", "objective", "objectives"),
    "范围": ("范围", "功能范围", "需求范围", "变更范围", "scope"),
    "验收标准": ("验收标准", "验收条件", "验收口径", "acceptance criteria", "ac"),
    "测试期望": ("测试期望", "测试方案", "测试用例", "验证方案", "测试计划", "test expectations", "test plan", "test cases"),
    "阶段拆分": ("阶段拆分", "实施计划", "开发拆分", "里程碑", "阶段规划", "拆解计划", "implementation plan", "milestones", "stages"),
    "涉及仓库": ("涉及仓库", "相关仓库", "代码仓库", "影响仓库", "仓库清单", "repositories", "repos"),
    "风险与待定问题": ("风险与待定问题", "风险", "待定问题", "开放问题", "风险与问题", "risks", "open questions"),
}
_HEADING_SYNONYMS: dict[str, str] = {
    alias: canonical for canonical, aliases in _HEADING_SYNONYM_GROUPS.items() for alias in aliases
}


@dataclass(frozen=True)
class DesignValidationReport:
    ok: bool
    missing: list[str]
    errors: list[str]
    ac_ids: list[str]
    te_ids: list[str]
    uncovered_acs: list[str]
    unknown_ac_refs: list[str]
    stage_ids: list[str]
    repos: list[str]
    missing_repos: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "missing": list(self.missing),
            "errors": list(self.errors),
            "ac_ids": list(self.ac_ids),
            "te_ids": list(self.te_ids),
            "uncovered_acs": list(self.uncovered_acs),
            "unknown_ac_refs": list(self.unknown_ac_refs),
            "stage_ids": list(self.stage_ids),
            "repos": list(self.repos),
            "missing_repos": list(self.missing_repos),
        }


@dataclass(frozen=True)
class MissingDesignPrompt:
    missing: list[str]
    errors: list[str]
    question: str
    options: list[str]
    loop_fill_note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "missing": list(self.missing),
            "errors": list(self.errors),
            "question": self.question,
            "options": list(self.options),
            "loop_fill_note": self.loop_fill_note,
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "was_split": self.was_split,
            "issue_body": self.issue_body,
            "companion_doc": self.companion_doc,
            "moved_sections": list(self.moved_sections),
            "detail_link": self.detail_link,
            "validation": self.validation.to_dict(),
        }


def check_no_host_call_table(text: str) -> list[str]:
    """Decision #18 guard: forbid host-specific call mapping tables or tool identifiers in templates/messages."""
    violations: list[str] = []
    if not text:
        return violations
    for label, pattern in _FORBIDDEN_HOST_TOKENS:
        if pattern.search(text):
            violations.append(f"禁止在模板或消息中硬编码特定宿主调用标识或对照表：{label}（决定清单第 18 条）")
    return violations


def _canonical_heading(raw_title: str) -> str:
    return re.sub(r"[（(].*?[）)]\s*$", "", raw_title).strip()


def _iter_fenced_lines(content: str) -> Iterator[tuple[str, bool]]:
    """Yield `(line, is_inside_fence)` for each line, honoring CommonMark ``` and ~~~ fences."""
    fence_char: str | None = None
    fence_len = 0
    for line in content.replace("\r\n", "\n").split("\n"):
        if fence_char is None:
            m = _FENCE_OPEN_RE.match(line)
            if m:
                marker = m.group(1)
                if marker[0] == "`" and "`" in m.group(2):
                    yield line, False
                else:
                    fence_char = marker[0]
                    fence_len = len(marker)
                    yield line, True
                continue
            yield line, False
        else:
            stripped = line.lstrip(" ")
            if (
                len(line) - len(stripped) <= 3
                and stripped.startswith(fence_char * fence_len)
                and stripped.rstrip() == fence_char * len(stripped.rstrip())
            ):
                fence_char = None
                fence_len = 0
            yield line, True


def parse_markdown_sections_ordered(content: str) -> tuple[str, list[tuple[str, str, str]]]:
    """Split markdown into `(preamble, [(raw_heading, canonical_heading, body), ...])`, ignoring fenced code blocks."""
    preamble_lines: list[str] = []
    sections: list[tuple[str, str, str]] = []
    cur_raw: str | None = None
    cur_canon: str | None = None
    buf: list[str] = []

    for line, in_fence in _iter_fenced_lines(content):
        if not in_fence:
            m = _H2_RE.match(line)
            if m:
                if cur_raw is not None and cur_canon is not None:
                    sections.append((cur_raw, cur_canon, "\n".join(buf).strip()))
                cur_raw = m.group(1).strip()
                cur_canon = _canonical_heading(cur_raw)
                buf = []
                continue
        if cur_raw is None:
            preamble_lines.append(line)
        else:
            buf.append(line)

    if cur_raw is not None and cur_canon is not None:
        sections.append((cur_raw, cur_canon, "\n".join(buf).strip()))

    return "\n".join(preamble_lines).strip(), sections


def parse_markdown_sections(content: str) -> dict[str, str]:
    """Split markdown by level-2 headings `## <name>` -> section body, ignoring fenced code blocks."""
    _, ordered = parse_markdown_sections_ordered(content)
    out: dict[str, str] = {}
    for _, canon, body in ordered:
        out[canon] = body
    return out


def extract_test_expectations(content: str) -> str:
    """Extract the `## 测试期望` section for stage 4 brief (5.3 & 5.8)."""
    sections = parse_markdown_sections(content)
    return sections.get("测试期望", "").strip()


def _strip_test_expectations_section(content: str) -> str:
    """Return design markdown with the top-level `## 测试期望` section removed, ignoring fenced code blocks."""
    kept: list[str] = []
    in_te = False
    for line, in_fence in _iter_fenced_lines(content):
        if not in_fence:
            m = _H2_RE.match(line)
            if m:
                raw_title = _canonical_heading(m.group(1))
                in_te = raw_title == "测试期望"
                if not in_te:
                    kept.append(line)
                continue
        if not in_te:
            kept.append(line)
    return "\n".join(kept).strip()


def compute_design_hashes(content: str) -> tuple[str, str, str]:
    """R5-R11 / 5.8: Return `(full_hash, design_hash, te_hash)`, each 12-char SHA-256 hex."""
    full_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]
    non_te = _strip_test_expectations_section(content)
    design_hash = hashlib.sha256(non_te.encode("utf-8")).hexdigest()[:12]
    te_sec = extract_test_expectations(content)
    te_hash = hashlib.sha256(te_sec.encode("utf-8")).hexdigest()[:12]
    return full_hash, design_hash, te_hash


def _is_placeholder(text: str) -> bool:
    cleaned = re.sub(r"^[>\s*-+•·]+", "", text or "").strip()
    if not cleaned:
        return True
    return bool(_PLACEHOLDER_RE.fullmatch(cleaned))


def _split_pipe_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _is_pipe_separator(cells: list[str]) -> bool:
    return bool(cells) and all(bool(_PIPE_SEP_CELL_RE.fullmatch(c.strip())) for c in cells)


def _check_structured_labels(text: str, labels: Sequence[str], item_tag: str, errors: list[str]) -> bool:
    """If structured `标签：值` pairs appear in a list item, ensure none has an empty value."""
    pat = re.compile(
        r"(" + "|".join(re.escape(lb) for lb in labels) + r")\s*[:：]\s*(.*?)(?=(?:[。；;\n]|"
        + "|".join(re.escape(lb) for lb in labels)
        + r"\s*[:：]|\Z))"
    )
    ok = True
    for m in pat.finditer(text):
        val = m.group(2).strip(" ，,。；;")
        if not val or _is_placeholder(val):
            errors.append(f"{item_tag} 的字段「{m.group(1)}」不能为空或占位符")
            ok = False
    return ok


def validate_design_doc(
    content: str,
    *,
    expected_repos: Sequence[str] | None = None,
) -> DesignValidationReport:
    """Deeply validate 5.8's 6 required sections, bidirectional AC<->TE coverage, IDs, tables, and repos."""
    sections = parse_markdown_sections(content)
    missing: list[str] = []
    errors: list[str] = []

    # 1. 需求目标
    goal = sections.get("需求目标", "").strip()
    goal_lines = [ln.strip() for ln, inf in _iter_fenced_lines(goal) if not inf and ln.strip()]
    if not goal_lines or all(_is_placeholder(ln) for ln in goal_lines):
        missing.append("需求目标")
        errors.append("缺少有效的「需求目标」（不能为空或纯占位符）")

    # 2. 范围
    scope = sections.get("范围", "")
    sub_blocks: dict[str, list[str]] = {}
    cur_sub: str | None = None
    for ln, inf in _iter_fenced_lines(scope):
        if not inf:
            m3 = _H3_RE.match(ln)
            if m3:
                cur_sub = _canonical_heading(m3.group(1))
                sub_blocks.setdefault(cur_sub, [])
                continue
        if cur_sub is not None:
            sub_blocks[cur_sub].append(ln)

    has_do = "做" in sub_blocks
    has_dont = "不做" in sub_blocks
    do_items = []
    if has_do:
        for ln in sub_blocks["做"]:
            lm = _LIST_ITEM_RE.match(ln)
            if lm and not _is_placeholder(lm.group(1)):
                do_items.append(lm.group(1).strip())
    if not scope or not has_do or not has_dont or len(do_items) < 1:
        missing.append("范围")
        if not scope:
            errors.append("缺少「范围」章节")
        else:
            if not has_do:
                errors.append("「范围」缺少「### 做」子章节")
            elif len(do_items) < 1:
                errors.append("「范围 / ### 做」至少需要 1 条非空列表项")
            if not has_dont:
                errors.append("「范围」缺少「### 不做」子章节")

    # 3. 验收标准
    ac_sec = sections.get("验收标准", "")
    ac_ids_all: list[str] = []
    ac_ok = True
    if not ac_sec.strip():
        ac_ok = False
        errors.append("缺少「验收标准」章节")
    else:
        seen_ac_header = False
        for ln, inf in _iter_fenced_lines(ac_sec):
            if inf or not ln.strip():
                continue
            s = ln.strip()
            if s.startswith("|"):
                cells = _split_pipe_row(s)
                if _is_pipe_separator(cells):
                    continue
                if cells and _AC_ZERO_RE.search(cells[0]):
                    ac_ok = False
                    errors.append("「验收标准」禁止使用 AC-0，必须从 AC-1 起编号")
                    continue
                m_cell = _AC_ID_RE.search(cells[0]) if cells else None
                if not m_cell:
                    if not seen_ac_header:
                        seen_ac_header = True
                    continue
                ac_id = f"AC-{m_cell.group(1)}"
                ac_ids_all.append(ac_id)
                desc_cells = [c for c in cells[1:] if c and not _is_placeholder(c)]
                if not desc_cells:
                    ac_ok = False
                    errors.append(f"验收标准 {ac_id} 缺少非空描述")
                continue

            lead = re.sub(r"^(?:[-*+]|\d+[.)]|#{1,6})\s+", "", s).lstrip("*_` ")
            if re.match(r"^AC-0\b", lead):
                ac_ok = False
                errors.append("「验收标准」禁止使用 AC-0，必须从 AC-1 起编号")
                continue
            m_lead = re.match(r"^AC-([1-9]\d*)\b", lead)
            if not m_lead:
                if _AC_ZERO_RE.search(s):
                    ac_ok = False
                    errors.append("「验收标准」禁止使用 AC-0，必须从 AC-1 起编号")
                continue
            ac_id = f"AC-{m_lead.group(1)}"
            ac_ids_all.append(ac_id)
            tail = lead[m_lead.end() :].strip("*_` ：:|-\t")
            if not tail or _is_placeholder(tail):
                ac_ok = False
                errors.append(f"验收标准 {ac_id} 缺少非空描述")
        if not ac_ids_all:
            ac_ok = False
            errors.append("「验收标准」至少需要 1 条 AC-1 起的编号项")
        elif len(ac_ids_all) != len(set(ac_ids_all)):
            dups = sorted({x for x in ac_ids_all if ac_ids_all.count(x) > 1})
            ac_ok = False
            errors.append(f"「验收标准」存在重复编号：{dups}")
    if not ac_ok:
        missing.append("验收标准")

    unique_ac_ids = list(dict.fromkeys(ac_ids_all))
    ac_set = set(unique_ac_ids)

    # 4. 测试期望
    te_sec = sections.get("测试期望", "")
    te_ids_all: list[str] = []
    referenced_acs_all: list[str] = []
    te_ok = True
    if not te_sec.strip():
        te_ok = False
        errors.append("缺少「测试期望」章节")
    else:
        seen_pipe_header = False
        for ln, inf in _iter_fenced_lines(te_sec):
            if inf or not ln.strip():
                continue
            s = ln.strip()
            if _TE_ZERO_RE.search(s):
                te_ok = False
                errors.append("「测试期望」禁止使用 TE-0，必须从 TE-1 起编号")
            if s.startswith("|"):
                cells = _split_pipe_row(s)
                if _is_pipe_separator(cells):
                    continue
                first_has_te = bool(_TE_ID_RE.search(cells[0])) if cells else False
                if not first_has_te and not seen_pipe_header:
                    seen_pipe_header = True
                    continue
                if len(cells) != 6:
                    te_ok = False
                    errors.append(f"「测试期望」表格行必须为 6 列（编号/场景/输入或步骤/期望结果/在哪测/对应 AC），收到 {len(cells)} 列：{s}")
                    continue
                m_te = _TE_ID_RE.search(cells[0])
                if not m_te:
                    te_ok = False
                    errors.append(f"「测试期望」表格行第 1 列缺少 TE-n 编号：{s}")
                    continue
                te_id = f"TE-{m_te.group(1)}"
                te_ids_all.append(te_id)
                for idx_c, col_name in enumerate(("编号", "场景", "输入或步骤", "期望结果", "在哪测", "对应 AC")):
                    if not cells[idx_c] or _is_placeholder(cells[idx_c]):
                        te_ok = False
                        errors.append(f"测试期望 {te_id} 缺少「{col_name}」列内容")
                if _AC_ZERO_RE.search(cells[5]):
                    referenced_acs_all.append("AC-0")
                row_acs = [f"AC-{m.group(1)}" for m in _AC_ID_RE.finditer(cells[5])]
                if not row_acs:
                    te_ok = False
                    errors.append(f"测试期望 {te_id} 的「对应 AC」列必须引用至少 1 个 AC-k")
                referenced_acs_all.extend(row_acs)
            else:
                lm = _LIST_ITEM_RE.match(ln)
                if not lm:
                    continue
                item_body = lm.group(1)
                m_te = _TE_ID_RE.search(item_body)
                if not m_te:
                    continue
                te_id = f"TE-{m_te.group(1)}"
                te_ids_all.append(te_id)
                rest = item_body[m_te.end() :].strip(" ：:-\t")
                if not rest or _is_placeholder(rest):
                    te_ok = False
                    errors.append(f"测试期望 {te_id} 缺少非空内容")
                if not _check_structured_labels(
                    rest, ("场景", "输入或步骤", "步骤", "期望结果", "期望", "在哪测"), f"测试期望 {te_id}", errors
                ):
                    te_ok = False
                if _AC_ZERO_RE.search(rest):
                    referenced_acs_all.append("AC-0")
                item_acs = [f"AC-{m.group(1)}" for m in _AC_ID_RE.finditer(rest)]
                if not item_acs:
                    te_ok = False
                    errors.append(f"测试期望 {te_id} 必须关联至少 1 个 AC-k")
                referenced_acs_all.extend(item_acs)

        if not te_ids_all:
            te_ok = False
            errors.append("「测试期望」至少需要 1 条 TE-1 起的测试期望")
        elif len(te_ids_all) != len(set(te_ids_all)):
            dups = sorted({x for x in te_ids_all if te_ids_all.count(x) > 1})
            te_ok = False
            errors.append(f"「测试期望」存在重复编号：{dups}")

    covered_acs = set(referenced_acs_all)
    uncovered_acs = [ac for ac in unique_ac_ids if ac not in covered_acs]
    unknown_ac_refs = sorted({ref for ref in referenced_acs_all if ref not in ac_set})
    if uncovered_acs:
        te_ok = False
        errors.append(f"存在未被任何测试期望覆盖的验收标准：{uncovered_acs}")
    if unknown_ac_refs:
        te_ok = False
        errors.append(f"测试期望引用了验收标准中不存在的编号：{unknown_ac_refs}")
    if not te_ok:
        missing.append("测试期望")

    # 5. 阶段拆分
    split_sec = sections.get("阶段拆分", "")
    stage_ids_all: list[str] = []
    stage_ok = True
    if not split_sec.strip():
        stage_ok = False
        errors.append("缺少「阶段拆分」章节")
    else:
        seen_s_header = False
        for ln, inf in _iter_fenced_lines(split_sec):
            if inf or not ln.strip():
                continue
            s = ln.strip()
            if _STAGE_ZERO_RE.search(s):
                stage_ok = False
                errors.append("「阶段拆分」禁止使用 S-0，必须从 S-1 起编号")
            if s.startswith("|"):
                cells = _split_pipe_row(s)
                if _is_pipe_separator(cells):
                    continue
                first_has_s = bool(_STAGE_ID_RE.search(cells[0])) if cells else False
                if not first_has_s and not seen_s_header:
                    seen_s_header = True
                    continue
                if len(cells) != 4:
                    stage_ok = False
                    errors.append(f"「阶段拆分」表格行必须为 4 列（编号/任务/完成判定/仓库），收到 {len(cells)} 列：{s}")
                    continue
                m_s = _STAGE_ID_RE.search(cells[0])
                if not m_s:
                    stage_ok = False
                    errors.append(f"「阶段拆分」表格行第 1 列缺少 S-n 编号：{s}")
                    continue
                sid = f"S-{m_s.group(1)}"
                stage_ids_all.append(sid)
                for idx_c, col_name in enumerate(("编号", "任务", "完成判定", "仓库")):
                    if not cells[idx_c] or _is_placeholder(cells[idx_c]):
                        stage_ok = False
                        errors.append(f"阶段拆分 {sid} 缺少「{col_name}」列内容")
            else:
                lm = _LIST_ITEM_RE.match(ln)
                if not lm:
                    continue
                item_body = lm.group(1)
                m_s = _STAGE_ID_RE.search(item_body)
                if not m_s:
                    continue
                sid = f"S-{m_s.group(1)}"
                stage_ids_all.append(sid)
                rest = item_body[m_s.end() :].strip(" ：:-\t")
                if not rest or _is_placeholder(rest):
                    stage_ok = False
                    errors.append(f"阶段拆分 {sid} 缺少任务、完成判定与仓库说明")
                    continue
                if not _check_structured_labels(rest, ("任务", "完成判定", "仓库"), f"阶段拆分 {sid}", errors):
                    stage_ok = False
                has_done_when = "完成判定" in rest or "判定" in rest
                has_repo = "仓库" in rest or bool(_REPO_PATH_RE.search(_URL_RE.sub("", rest)))
                if not has_done_when or not has_repo:
                    stage_ok = False
                    errors.append(f"阶段拆分 {sid} 列表项必须写明完成判定及涉及仓库")

        if not stage_ids_all:
            stage_ok = False
            errors.append("「阶段拆分」至少需要 1 条 S-1 起的拆分项")
        elif len(stage_ids_all) != len(set(stage_ids_all)):
            dups = sorted({x for x in stage_ids_all if stage_ids_all.count(x) > 1})
            stage_ok = False
            errors.append(f"「阶段拆分」存在重复编号：{dups}")
    if not stage_ok:
        missing.append("阶段拆分")

    # 6. 涉及仓库
    repos_sec = sections.get("涉及仓库", "").strip()
    extracted_repos: list[str] = []
    missing_repos: list[str] = []
    repos_ok = True
    if not repos_sec or _is_placeholder(repos_sec):
        repos_ok = False
        errors.append("缺少有效的「涉及仓库」章节")
    else:
        for ln, inf in _iter_fenced_lines(repos_sec):
            if inf or not ln.strip():
                continue
            cleaned_ln = _URL_RE.sub("", ln)
            for m in _REPO_PATH_RE.finditer(cleaned_ln):
                rp = m.group(1).strip(".")
                if rp and rp not in extracted_repos:
                    extracted_repos.append(rp)
        if not extracted_repos:
            repos_ok = False
            errors.append("「涉及仓库」未识别到合法仓路径（如 owner/repo 或 group/sub/repo）")
        if expected_repos:
            expected_clean = [r.strip() for r in expected_repos if r and r.strip()]
            missing_repos = [r for r in expected_clean if r not in extracted_repos]
            if missing_repos:
                repos_ok = False
                errors.append(f"「涉及仓库」漏列参与仓库：{missing_repos}（已列出：{extracted_repos}）")
    if not repos_ok:
        missing.append("涉及仓库")

    return DesignValidationReport(
        ok=len(missing) == 0 and len(errors) == 0,
        missing=missing,
        errors=errors,
        ac_ids=unique_ac_ids,
        te_ids=list(dict.fromkeys(te_ids_all)),
        uncovered_acs=uncovered_acs,
        unknown_ac_refs=unknown_ac_refs,
        stage_ids=list(dict.fromkeys(stage_ids_all)),
        repos=extracted_repos,
        missing_repos=missing_repos,
    )


def check_design_sections(content: str) -> list[str]:
    """Check 5.8's 6 required sections; returns list of missing/invalid section names."""
    return list(validate_design_doc(content).missing)


def build_missing_design_prompt(report: DesignValidationReport) -> MissingDesignPrompt | None:
    """5.8 / Decision #28: Build structured prompt asking user '自己补还是让 Loop 补' when required items are missing."""
    if not report.missing:
        return None
    missing_str = "、".join(report.missing)
    return MissingDesignPrompt(
        missing=list(report.missing),
        errors=list(report.errors),
        question=f"需求设计文档缺少或不合规的必填项：{missing_str}。请问您希望自己补还是让 Loop 补？",
        options=["自己补", "让 Loop 补"],
        loop_fill_note="若选择「让 Loop 补」，Loop 在补写缺项时会一并列出需求模糊处和明显设计缺陷，请您拍板确认后再推进。",
    )


def build_design_cli_summary(report: DesignValidationReport) -> dict[str, Any]:
    """Build compact structured validation + optional missing_prompt dict for `loop design` stdout JSON."""
    summary: dict[str, Any] = {
        "validation": {
            "ok": report.ok,
            "errors": list(report.errors),
            "ac_ids": list(report.ac_ids),
            "te_ids": list(report.te_ids),
            "uncovered_acs": list(report.uncovered_acs),
            "unknown_ac_refs": list(report.unknown_ac_refs),
            "stage_ids": list(report.stage_ids),
            "repos": list(report.repos),
        }
    }
    prompt = build_missing_design_prompt(report)
    if prompt is not None:
        summary["missing_prompt"] = prompt.to_dict()
    return summary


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
) -> DesignConversionResult:
    """5.8: Convert an existing PRD/design doc to standard 6-section format with zero content loss."""
    link_clean = (source_link or "").strip()
    if not link_clean:
        raise ValidationError("转换现成设计文档必须提供非空原文链接 source_link（5.8）")

    preamble, ordered_sections = parse_markdown_sections_ordered(source_content)
    extracted_title = ""
    kept_preamble_lines: list[str] = []
    for ln in preamble.splitlines():
        m_h1 = re.match(r"^#\s+(.+?)\s*$", ln)
        if m_h1 and not extracted_title:
            extracted_title = m_h1.group(1).strip()
            continue
        kept_preamble_lines.append(ln)
    resolved_title = (title or "").strip() or extracted_title or "需求设计文档"
    preamble_body = "\n".join(kept_preamble_lines).strip()

    finalized_set = {s.strip() for s in (finalized_sections or []) if s and s.strip()}
    finalized_lower = {s.lower() for s in finalized_set}

    buckets: dict[str, list[str]] = {sec: [] for sec in REQUIRED_DESIGN_SECTIONS}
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

        if mapped in buckets:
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
    validation = validate_design_doc(converted_md, expected_repos=expected_repos_arg)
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
            validation=validate_design_doc(content),
        )

    preamble, ordered_sections = parse_markdown_sections_ordered(content)
    required_set = set(REQUIRED_DESIGN_SECTIONS)
    kept_parts: list[str] = []
    if preamble:
        kept_parts.append(preamble)
    kept_parts.append(f"> 详细设计长文（基线分支伴随文档）：{link_clean}")

    companion_parts: list[str] = [f"# 详细设计补充文档（原文分拆）\n\n> 对应精简正文链接：{link_clean}"]
    moved_sections: list[str] = []
    for raw_h, canon_h, body in ordered_sections:
        block = f"## {raw_h}\n{body}".strip()
        if canon_h in required_set:
            kept_parts.append(block)
        else:
            moved_sections.append(canon_h)
            companion_parts.append(block)

    issue_body = "\n\n".join(kept_parts).rstrip() + "\n"
    companion_doc = "\n\n".join(companion_parts).rstrip() + "\n" if moved_sections else ""
    validation = validate_design_doc(issue_body)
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
    if repo_dir is not None:
        candidates.append(("仓库", Path(repo_dir) / ".xxn-loop" / "templates" / "design.md"))
    resolved_home = _resolve_optional_loop_home(loop_home)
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
