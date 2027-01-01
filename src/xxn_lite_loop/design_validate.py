"""5.8 Demand design document validation, fenced-block parsing, and split-hash helpers (pure stdlib)."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .body_hash import (
    canonicalize_issue_body,
    issue_body_matches_hash,
)


class ValidationError(ValueError):
    """Raised when a record, template, or design document violates 5.1/5.3/5.8 constraints."""


REQUIRED_DESIGN_SECTIONS: tuple[str, ...] = ("需求目标", "范围", "验收标准", "测试期望", "阶段拆分", "涉及仓库")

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
_REPO_PATH_CORE = r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+"
_REPO_PATH_RE = re.compile(rf"(?<![A-Za-z0-9_./:-])({_REPO_PATH_CORE})(?![A-Za-z0-9_./-])")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_MAIN_REPO_TERM = r"(?:主仓库|主仓|main(?:\s*repo(?:sitory)?)?|primary(?:\s*repo(?:sitory)?)?)"
_MAIN_REPO_ROLE_CELL_RE = re.compile(rf"^{_MAIN_REPO_TERM}$", re.IGNORECASE)
_NON_MAIN_REPO_ROLE_RE = re.compile(
    r"^(?:参与仓库|参与仓|辅仓库|辅仓|从仓库|从仓|副仓库|副仓|关联仓库|关联仓)(?:\b|[\s:：，,（(]|$)"
)
_MAIN_REPO_KV_RE = re.compile(
    rf"(?<![A-Za-z0-9_非]){_MAIN_REPO_TERM}[\s*_`~]*[:：][\s*_`~]*({_REPO_PATH_CORE})(?![A-Za-z0-9_./-])",
    re.IGNORECASE,
)
_MAIN_REPO_PAREN_SUFFIX_RE = re.compile(
    rf"^[\s*_`~]*[（(]\s*[*_`~]*{_MAIN_REPO_TERM}(?![A-Za-z0-9_])[*_`~]*"
    r"(?!\s*(?:待定|未定|待确认|调用|触发|tbd|todo))"
    r"(?:\s*[）)]|\s*[，,、;；/](?!\s*(?:待定|未定|待确认|tbd|todo)))",
    re.IGNORECASE,
)
_MAIN_REPO_SEP_SUFFIX_RE = re.compile(
    rf"^[\s*_`~]*(?:\s*[:：]\s*|\s+[-—–]+\s+|\s*[-—–]\s+)[*_`~]*{_MAIN_REPO_TERM}(?![A-Za-z0-9_])[*_`~]*"
    r"(?!\s*[:：]?\s*(?:待定|未定|待确认|调用|触发|tbd|todo))(?:\s*$|\s*[，,。；;、|（(])",
    re.IGNORECASE,
)
_TE_ENV_WORD_RE = re.compile(
    r"(?:单元测试|单测|测试环境|集成测试|端到端|回归测试|联调环境|开发环境|沙箱|灰度环境|灰度|预发环境|预发|线上|本地测试|本地环境|"
    r"(?<![A-Za-z0-9_])(?:e2e|ci|cd|staging|prod|production|test|unit|local|integration)(?![A-Za-z0-9_]))",
    re.IGNORECASE,
)

_PLACEHOLDER_RE = re.compile(
    r"^(?:tbd|todo|待补充|待定|待完善|待填写|暂无|none|n/a|na|\.{2,}|…+|_+|-+|/+|<[^>]+>)$",
    re.IGNORECASE,
)
_TEMPLATE_PLACEHOLDER_SENTENCES: frozenset[str] = frozenset({
    "一句话说明本需求要解决什么问题、面向谁使用以及核心价值。", "明确列出本次纳入交付的核心改动与能力",
    "明确列出本次不包含的范围与边界，防止蔓延", "写出可客观验证的第一条业务或技术验收标准",
    "执行关键操作或输入典型数据", "输出符合预期且无报错",
    "外部不可信或易变输入（必须校验与隔离）：明确列出外部用户输入、接口回调或并发争用等需防御的边界",
    "受信任本地环境（明确不防）：明确列出单用户本机运行态等无需过度防御的假设边界",
})
_TEMPLATE_TE_EXAMPLE = ("核心主路径", "执行关键操作或输入典型数据", "输出符合预期且无报错")
_TEMPLATE_STAGE_EXAMPLE = ("完成核心实现与自测", "单测通过、独立评审无阻塞")
VALID_DESIGN_TIERS: tuple[str, ...] = ("直行", "定型", "实证")
_STRICT_DESIGN_TIERS: frozenset[str] = frozenset({"定型", "实证"})
_REVIEW_DEPTH_PLACEHOLDERS: frozenset[str] = frozenset({
    "写明命中的高危面", "命中的高危面", "高危面说明", "非空高危面说明", "写明高危面",
})
_TE_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "编号": ("编号", "id", "te"), "场景": ("场景", "测试场景", "scenario"),
    "输入或步骤": ("输入或步骤", "输入", "步骤", "前置条件", "input", "steps"),
    "期望结果": ("期望结果", "预期结果", "期望", "预期", "expected"),
    "在哪测": ("在哪测", "层级", "测试层级", "测试环境", "环境", "where", "layer", "level"),
    "对应 AC": ("对应ac", "对应", "覆盖验收", "关联ac", "关联", "验收标准", "ac"),
}
_STAGE_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "编号": ("编号", "id", "阶段", "stage"), "任务": ("任务", "工作内容", "task"),
    "完成判定": ("完成判定", "判定", "验收", "donewhen"), "仓库": ("仓库", "涉及仓库", "repo", "repos"),
    "评审深度": ("评审深度", "评审级别", "reviewdepth"),
}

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

_TE_LABELS: tuple[str, ...] = (
    "场景", "输入或步骤", "输入", "步骤", "期望结果", "期望", "预期结果", "预期",
    "在哪测", "测试环境", "环境", "对应 AC", "对应",
)

_STAGE_LABELS: tuple[str, ...] = ("任务", "完成判定", "判定", "涉及仓库", "仓库", "评审深度")


@dataclass(frozen=True)
class DesignValidationReport:
    ok: bool
    missing: list[str]
    errors: list[str]
    ac_ids: list[str]
    te_ids: list[str]
    te_titles: dict[str, str]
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
    for line in content.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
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
    canonical = canonicalize_issue_body(content)
    full_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    non_te = _strip_test_expectations_section(canonical)
    design_hash = hashlib.sha256(non_te.encode("utf-8")).hexdigest()[:12]
    te_sec = extract_test_expectations(canonical)
    te_hash = hashlib.sha256(te_sec.encode("utf-8")).hexdigest()[:12]
    return full_hash, design_hash, te_hash


def resolve_design_hashes(
    content: str,
    prev_design: dict[str, Any] | None = None,
) -> tuple[str, str, str]:
    """Return `(full_hash, design_hash, te_hash)`, preserving `prev_design`'s split hashes when
    canonical or legacy `full_hash` matches so identical re-records after upgrade never trigger spurious re-reviews."""
    full_hash, d_hash, t_hash = compute_design_hashes(content)
    if prev_design is not None and issue_body_matches_hash(content, prev_design.get("hash")):
        return (
            full_hash,
            str(prev_design.get("design_hash") or d_hash),
            str(prev_design.get("te_hash") or t_hash),
        )
    return full_hash, d_hash, t_hash


def _is_placeholder(text: str, *, allow_template_placeholders: bool = False) -> bool:
    cleaned = re.sub(r"^[>\s*+•·-]+", "", text or "").strip()
    if not cleaned:
        return True
    plain = re.sub(r"[*_`~]+", "", cleaned).strip()
    if not plain or _PLACEHOLDER_RE.fullmatch(cleaned) or _PLACEHOLDER_RE.fullmatch(plain):
        return True
    if not allow_template_placeholders and (
        cleaned in _TEMPLATE_PLACEHOLDER_SENTENCES or plain in _TEMPLATE_PLACEHOLDER_SENTENCES
    ):
        return True
    return False


_FINALIZED_QUOTE_MARKER_RE = re.compile(r"^[>\s]*[（(]已定稿原样引用[）)]\s*$")


def _map_pipe_columns(
    cells: list[str], aliases: dict[str, tuple[str, ...]], default_order: tuple[str, ...], section_name: str
) -> tuple[dict[str, int], str | None]:
    default_map = {name: i for i, name in enumerate(default_order)}
    if len(cells) != len(default_order):
        return default_map, f"「{section_name}」表头必须为 {len(default_order)} 列（{'/'.join(default_order)}），收到 {len(cells)} 列"
    allowed_roles = set(default_order)
    matched: dict[str, int] = {}
    for idx, raw in enumerate(cells):
        norm = re.sub(r"[\s*_`~：:]+", "", raw).lower()
        role = next((r for r, keys in aliases.items() if r in allowed_roles and norm in keys), None)
        if role is None:
            continue
        if role in matched:
            return default_map, f"「{section_name}」表头存在重复语义列「{role}」（{raw}）"
        matched[role] = idx
    if not matched:
        return default_map, None
    miss = [r for r in default_order if r not in matched]
    if miss:
        return default_map, f"「{section_name}」表头缺少或无法识别必需列：{miss}"
    return matched, None


def _is_pipe_table_line(raw_line: str) -> bool:
    """Detect both bordered (`| a | b |`) and borderless (`a | b`) GFM pipe table lines."""
    s = raw_line.strip()
    if not s or "|" not in s:
        return False
    if s.startswith("|"):
        return True
    if _LIST_ITEM_RE.match(raw_line) or s.startswith("#"):
        return False
    return True


def _split_pipe_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith(r"\|"):
        s = s[:-1]
    return [c.replace(r"\|", "|").strip() for c in re.split(r"(?<!\\)\|", s)]


def _is_pipe_separator(cells: list[str]) -> bool:
    return bool(cells) and all(bool(_PIPE_SEP_CELL_RE.fullmatch(c.strip())) for c in cells)


def _find_structured_label_spans(text: str, labels: Sequence[str]) -> list[tuple[int, int, str, str]]:
    """Find ordered `(start, end, label, value)` spans, respecting `(...)`/`（...）` when scanning terminators."""
    ordered = sorted(labels, key=len, reverse=True)
    joined = "|".join(re.escape(lb) for lb in ordered)
    start_re = re.compile(rf"({joined})\s*[:：]\s*")
    spans: list[tuple[int, int, str, str]] = []
    n = len(text)
    pos = 0
    while pos < n:
        m = start_re.search(text, pos)
        if not m:
            break
        label = m.group(1)
        val_start = m.end()
        i = val_start
        paren_depth = 0
        while i < n:
            ch = text[i]
            if ch == "\n":
                break
            if ch in "（(":
                paren_depth += 1
                i += 1
                continue
            if ch in "）)":
                if paren_depth > 0:
                    paren_depth -= 1
                i += 1
                continue
            if paren_depth == 0:
                if ch in "。；;":
                    break
                if start_re.match(text, i) is not None:
                    break
            i += 1
        val = text[val_start:i].strip(" ，,。；;")
        spans.append((m.start(), i, label, val))
        pos = i
    return spans


def _extract_structured_labels(text: str, labels: Sequence[str]) -> list[tuple[str, str]]:
    """Extract ordered `(label, value)` pairs for `标签：值` patterns in a list item."""
    return [(label, val) for _, _, label, val in _find_structured_label_spans(text, labels)]


def _strip_structured_labels(text: str, labels: Sequence[str]) -> str:
    """Remove all matched `标签：值` spans (including empty/placeholder ones) so fallback checks only inspect unlabeled clauses."""
    spans = _find_structured_label_spans(text, labels)
    if not spans:
        return text
    parts: list[str] = []
    pos = 0
    for start, end, _, _ in spans:
        if start > pos:
            parts.append(text[pos:start])
        parts.append(" ")
        pos = max(pos, end)
    if pos < len(text):
        parts.append(text[pos:])
    return "".join(parts)


def _check_structured_labels(text: str, labels: Sequence[str], item_tag: str, errors: list[str]) -> tuple[bool, dict[str, str]]:
    """Validate any `标签：值` pairs present are non-empty and non-placeholder; return `(ok, valid_map)`."""
    ok = True
    valid_map: dict[str, str] = {}
    for label, val in _extract_structured_labels(text, labels):
        if not val or _is_placeholder(val):
            errors.append(f"{item_tag} 的字段「{label}」不能为空或占位符")
            ok = False
        else:
            valid_map[label] = val
    return ok, valid_map


def _validate_review_depth(raw_val: str, *, allow_template_placeholders: bool = False) -> str | None:
    val = re.sub(r"[*_`~]", "", (raw_val or "")).strip()
    if not val:
        return "缺少「评审深度」（仅允许「标准独立实证」或「高危追加深审（<非空高危面说明>）」）"
    if val == "标准独立实证":
        return None
    if val.startswith("高危追加深审"):
        rest = val[len("高危追加深审") :].strip()
        if len(rest) >= 2 and rest[0] in "（(" and rest[-1] in "）)":
            depth = 0
            balanced_outer = True
            for idx, ch in enumerate(rest):
                if ch in "（(":
                    depth += 1
                elif ch in "）)":
                    depth -= 1
                    if depth < 0 or (depth == 0 and idx != len(rest) - 1):
                        balanced_outer = False
                        break
            if balanced_outer and depth == 0:
                inner = rest[1:-1].strip()
                if (
                    not inner
                    or _is_placeholder(inner, allow_template_placeholders=allow_template_placeholders)
                    or (not allow_template_placeholders and inner in _REVIEW_DEPTH_PLACEHOLDERS)
                ):
                    return f"「评审深度」高危追加深审缺少具体高危面说明：{raw_val!r}"
                return None
    return f"「评审深度」取值非法：{raw_val!r}（仅允许「标准独立实证」或「高危追加深审（<非空高危面说明>）」）"


def _stage_list_item_has_task(rest: str, valid_labels: dict[str, str]) -> bool:
    """Return True if a `阶段拆分` list item provides a non-empty, non-placeholder task description."""
    if "任务" in valid_labels:
        return True
    if re.search(r"任务\s*[:：]", rest):
        return False
    rem = _strip_structured_labels(rest, ("完成判定", "判定", "涉及仓库", "仓库", "评审深度"))
    rem = re.sub(r"^\s*(?:阶段\s*)?\d+(?:\.\d+)?(?:\s*[。，,、；;：:|\-]\s*|\s+|$)", "", rem)
    rem = _REPO_PATH_RE.sub("", _URL_RE.sub("", rem))
    rem = rem.strip(" ，,。；;：:|\t-/")
    return bool(rem) and not _is_placeholder(rem)


def _line_declares_main_repo(cleaned_ln: str, line_repos: list[str]) -> bool:
    """Return True only when a line explicitly binds a valid repo path to the main/primary repo role."""
    if not line_repos:
        return False
    repo_set = set(line_repos)

    if _is_pipe_table_line(cleaned_ln):
        cells = _split_pipe_row(cleaned_ln)
        if _is_pipe_separator(cells):
            return False
        plain_cells = [re.sub(r"[*_`~]", "", c).strip() for c in cells]
        if any(_NON_MAIN_REPO_ROLE_RE.match(pc) for pc in plain_cells):
            return False
        repo_col_idxs = [i for i, c in enumerate(cells) if _REPO_PATH_RE.search(c)]
        role_col_idxs = [i for i, pc in enumerate(plain_cells) if _MAIN_REPO_ROLE_CELL_RE.fullmatch(pc)]
        if any(ri != ci for ri in repo_col_idxs for ci in role_col_idxs):
            return True
        targets = cells
    else:
        targets = [cleaned_ln]

    for seg in targets:
        for m_kv in _MAIN_REPO_KV_RE.finditer(seg):
            if m_kv.group(1).strip(".") in repo_set:
                return True

        lead = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s*", "", seg)
        lead_plain = re.sub(r"[*_`~]", "", lead).strip()
        if _NON_MAIN_REPO_ROLE_RE.match(lead_plain):
            continue
        for m_rp in _REPO_PATH_RE.finditer(seg):
            if m_rp.group(1).strip(".") not in repo_set:
                continue
            tail = seg[m_rp.end() :]
            if _MAIN_REPO_PAREN_SUFFIX_RE.match(tail) or _MAIN_REPO_SEP_SUFFIX_RE.match(tail):
                return True
    return False


def validate_design_doc(
    content: str,
    *,
    expected_repos: Sequence[str] | None = None,
    allow_template_placeholders: bool = False,
    tier: str | None = None,
) -> DesignValidationReport:
    """Deeply validate 5.8's 6 required sections, bidirectional AC<->TE coverage, IDs, tables, and repos."""
    if tier is not None and tier not in VALID_DESIGN_TIERS:
        raise ValidationError(f"非法设计档位 tier={tier!r}（仅允许 None / 直行 / 定型 / 实证）")
    strict_tier = tier in _STRICT_DESIGN_TIERS

    def _is_ph(val: str) -> bool:
        return _is_placeholder(val, allow_template_placeholders=allow_template_placeholders)

    sections = parse_markdown_sections(content)
    missing: list[str] = []
    errors: list[str] = []

    # 1. 需求目标
    goal = sections.get("需求目标", "").strip()
    goal_lines = [
        ln.strip()
        for ln, inf in _iter_fenced_lines(goal)
        if not inf and ln.strip() and not _FINALIZED_QUOTE_MARKER_RE.fullmatch(ln.strip())
    ]
    if not goal_lines or all(_is_ph(ln) for ln in goal_lines):
        missing.append("需求目标")
        errors.append("缺少有效的「需求目标」（不能为空或纯占位符）")

    # 2. 范围
    scope = sections.get("范围", "")
    sub_blocks: dict[str, list[tuple[str, bool]]] = {}
    cur_sub: str | None = None
    for ln, inf in _iter_fenced_lines(scope):
        if not inf:
            m3 = _H3_RE.match(ln)
            if m3:
                cur_sub = _canonical_heading(m3.group(1))
                sub_blocks.setdefault(cur_sub, [])
                continue
        if cur_sub is not None:
            sub_blocks[cur_sub].append((ln, inf))

    has_do = "做" in sub_blocks
    has_dont = "不做" in sub_blocks
    has_trust_boundary = "信任边界与明确不防" in sub_blocks
    do_items: list[str] = []
    if has_do:
        for ln, inf in sub_blocks["做"]:
            if inf:
                continue
            lm = _LIST_ITEM_RE.match(ln)
            if lm and not _is_ph(lm.group(1)):
                do_items.append(lm.group(1).strip())
    trust_items: list[str] = []
    if has_trust_boundary:
        for ln, inf in sub_blocks["信任边界与明确不防"]:
            if inf or not ln.strip() or _FINALIZED_QUOTE_MARKER_RE.fullmatch(ln.strip()):
                continue
            lm = _LIST_ITEM_RE.match(ln)
            candidate = lm.group(1).strip() if lm else ln.strip()
            if candidate and not _is_ph(candidate):
                trust_items.append(candidate)
    scope_ok = bool(scope) and has_do and has_dont and len(do_items) >= 1
    if strict_tier and (not has_trust_boundary or len(trust_items) < 1):
        scope_ok = False
    if not scope_ok:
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
            if strict_tier:
                if not has_trust_boundary:
                    errors.append("「范围」缺少「### 信任边界与明确不防」子章节（定型/实证档必填）")
                elif len(trust_items) < 1:
                    errors.append("「范围 / ### 信任边界与明确不防」至少需要 1 条非空非占位说明（定型/实证档必填）")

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
            if _is_pipe_table_line(ln):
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
                desc_cells = [c for c in cells[1:] if c and not _is_ph(c)]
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
            if not tail or _is_ph(tail):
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
    te_titles = {}
    referenced_acs_all: list[str] = []
    te_ok = True
    if not te_sec.strip():
        te_ok = False
        errors.append("缺少「测试期望」章节")
    else:
        te_default_cols = ("编号", "场景", "输入或步骤", "期望结果", "在哪测", "对应 AC")
        te_col_map = {name: i for i, name in enumerate(te_default_cols)}
        seen_pipe_header = False
        for ln, inf in _iter_fenced_lines(te_sec):
            if inf or not ln.strip():
                continue
            s = ln.strip()
            if _TE_ZERO_RE.search(s):
                te_ok = False
                errors.append("「测试期望」禁止使用 TE-0，必须从 TE-1 起编号")
            if _is_pipe_table_line(ln):
                cells = _split_pipe_row(s)
                if _is_pipe_separator(cells):
                    continue
                first_has_te = bool(_TE_ID_RE.search(cells[0])) if cells else False
                if not first_has_te and not seen_pipe_header:
                    seen_pipe_header = True
                    te_col_map, hdr_err = _map_pipe_columns(cells, _TE_HEADER_ALIASES, te_default_cols, "测试期望")
                    if hdr_err:
                        te_ok = False
                        errors.append(hdr_err)
                    continue
                if len(cells) != 6:
                    te_ok = False
                    errors.append(
                        f"「测试期望」表格行必须为 6 列（编号/场景/输入或步骤/期望结果/在哪测/对应 AC），收到 {len(cells)} 列：{s}"
                    )
                    continue
                id_col = te_col_map["编号"]
                m_te = _TE_ID_RE.search(cells[id_col])
                if not m_te:
                    te_ok = False
                    errors.append(f"「测试期望」表格行第 {id_col + 1} 列缺少 TE-n 编号：{s}")
                    continue
                te_id = f"TE-{m_te.group(1)}"
                te_ids_all.append(te_id)
                te_titles[te_id] = cells[te_col_map["场景"]]
                if not allow_template_placeholders and (cells[te_col_map["场景"]], cells[te_col_map["输入或步骤"]], cells[te_col_map["期望结果"]]) == _TEMPLATE_TE_EXAMPLE:
                    te_ok = False
                    errors.append(f"测试期望 {te_id} 仍为模板示例占位内容，请替换为具体测试期望")
                for col_name in te_default_cols:
                    idx_c = te_col_map[col_name]
                    if not cells[idx_c] or _is_ph(cells[idx_c]):
                        te_ok = False
                        errors.append(f"测试期望 {te_id} 缺少「{col_name}」列内容")
                ac_col = te_col_map["对应 AC"]
                if _AC_ZERO_RE.search(cells[ac_col]):
                    referenced_acs_all.append("AC-0")
                row_acs = [f"AC-{m.group(1)}" for m in _AC_ID_RE.finditer(cells[ac_col])]
                if not row_acs:
                    te_ok = False
                    errors.append(
                        f"测试期望 {te_id} 的「对应 AC」列必须引用至少 1 个 AC-k（当前按第 {ac_col + 1} 列读取；标准表头：编号/场景/输入或步骤/期望结果/在哪测/对应 AC）"
                    )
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
                te_titles[te_id] = rest.split("输入", 1)[0].strip("场景 ：:，,；;")
                if not rest or _is_placeholder(rest):
                    te_ok = False
                    errors.append(f"测试期望 {te_id} 缺少非空内容")
                lbl_ok, valid_labels = _check_structured_labels(rest, _TE_LABELS, f"测试期望 {te_id}", errors)
                if not lbl_ok:
                    te_ok = False
                missing_elems: list[str] = []
                if "场景" not in valid_labels:
                    missing_elems.append("场景")
                if not any(k in valid_labels for k in ("输入或步骤", "输入", "步骤")):
                    missing_elems.append("输入或步骤")
                if not any(k in valid_labels for k in ("期望结果", "期望", "预期结果", "预期")):
                    missing_elems.append("期望结果")
                has_where_label = any(k in valid_labels for k in ("在哪测", "测试环境", "环境"))
                explicit_where_label = bool(re.search(r"(?:在哪测|测试环境|环境)\s*[:：]", rest))
                if not has_where_label:
                    if explicit_where_label:
                        missing_elems.append("在哪测")
                    else:
                        unlabeled_te = _strip_structured_labels(rest, _TE_LABELS)
                        unlabeled_te = re.sub(r"关联\s*(?:AC-\d+(?:\s*[,，、/]\s*AC-\d+)*)", " ", unlabeled_te)
                        unlabeled_te = _AC_ID_RE.sub(" ", _AC_ZERO_RE.sub(" ", unlabeled_te))
                        if not _TE_ENV_WORD_RE.search(unlabeled_te):
                            missing_elems.append("在哪测")
                if missing_elems:
                    te_ok = False
                    errors.append(f"测试期望 {te_id} 列表项缺少语义要素：{missing_elems}")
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
        s_cols_4 = ("编号", "任务", "完成判定", "仓库")
        s_cols_5 = ("编号", "任务", "完成判定", "仓库", "评审深度")
        s_active_cols: tuple[str, ...] = s_cols_5 if strict_tier else s_cols_4
        s_col_map = {name: i for i, name in enumerate(s_active_cols)}
        seen_s_header = False
        for ln, inf in _iter_fenced_lines(split_sec):
            if inf or not ln.strip():
                continue
            s = ln.strip()
            if _STAGE_ZERO_RE.search(s):
                stage_ok = False
                errors.append("「阶段拆分」禁止使用 S-0，必须从 S-1 起编号")
            if _is_pipe_table_line(ln):
                cells = _split_pipe_row(s)
                if _is_pipe_separator(cells):
                    continue
                first_has_s = bool(_STAGE_ID_RE.search(cells[0])) if cells else False
                if not first_has_s and not seen_s_header:
                    seen_s_header = True
                    if strict_tier:
                        s_active_cols = s_cols_5
                        s_col_map, hdr_err = _map_pipe_columns(cells, _STAGE_HEADER_ALIASES, s_cols_5, "阶段拆分")
                    elif len(cells) == 5:
                        s_active_cols = s_cols_5
                        s_col_map, hdr_err = _map_pipe_columns(cells, _STAGE_HEADER_ALIASES, s_cols_5, "阶段拆分")
                    elif len(cells) == 4:
                        s_active_cols = s_cols_4
                        s_col_map, hdr_err = _map_pipe_columns(cells, _STAGE_HEADER_ALIASES, s_cols_4, "阶段拆分")
                    else:
                        s_active_cols = s_cols_4
                        s_col_map = {name: i for i, name in enumerate(s_cols_4)}
                        hdr_err = f"「阶段拆分」表头必须为 4 列或 5 列（编号/任务/完成判定/仓库[/评审深度]），收到 {len(cells)} 列"
                    if hdr_err:
                        stage_ok = False
                        errors.append(hdr_err)
                    continue
                if not seen_s_header:
                    if strict_tier:
                        s_active_cols = s_cols_5
                    elif len(cells) == 5:
                        s_active_cols = s_cols_5
                    else:
                        s_active_cols = s_cols_4
                    s_col_map = {name: i for i, name in enumerate(s_active_cols)}
                if len(cells) != len(s_active_cols):
                    stage_ok = False
                    errors.append(
                        f"「阶段拆分」表格行必须为 {len(s_active_cols)} 列（{'/'.join(s_active_cols)}），收到 {len(cells)} 列：{s}"
                    )
                    continue
                s_id_col = s_col_map["编号"]
                m_s = _STAGE_ID_RE.search(cells[s_id_col])
                if not m_s:
                    stage_ok = False
                    errors.append(f"「阶段拆分」表格行第 {s_id_col + 1} 列缺少 S-n 编号：{s}")
                    continue
                sid = f"S-{m_s.group(1)}"
                stage_ids_all.append(sid)
                if not allow_template_placeholders and (cells[s_col_map["任务"]], cells[s_col_map["完成判定"]]) == _TEMPLATE_STAGE_EXAMPLE:
                    stage_ok = False
                    errors.append(f"阶段拆分 {sid} 仍为模板示例占位内容，请替换为具体任务与完成判定")
                for col_name in s_active_cols:
                    idx_c = s_col_map[col_name]
                    if not cells[idx_c] or _is_ph(cells[idx_c]):
                        stage_ok = False
                        errors.append(f"阶段拆分 {sid} 缺少「{col_name}」列内容")
                if "评审深度" in s_col_map:
                    rd_err = _validate_review_depth(
                        cells[s_col_map["评审深度"]],
                        allow_template_placeholders=allow_template_placeholders,
                    )
                    if rd_err:
                        stage_ok = False
                        errors.append(f"阶段拆分 {sid} {rd_err}")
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
                lbl_ok, valid_labels = _check_structured_labels(rest, _STAGE_LABELS, f"阶段拆分 {sid}", errors)
                if not lbl_ok:
                    stage_ok = False
                if not _stage_list_item_has_task(rest, valid_labels):
                    stage_ok = False
                    errors.append(f"阶段拆分 {sid} 列表项缺少非空任务描述")
                has_done_when = any(k in valid_labels for k in ("完成判定", "判定"))
                explicit_repo_label = bool(re.search(r"(?:涉及仓库|仓库)\s*[:：]", rest))
                if any(k in valid_labels for k in ("涉及仓库", "仓库")):
                    has_repo = True
                elif explicit_repo_label:
                    has_repo = False
                else:
                    unlabeled_stage = _URL_RE.sub(" ", _strip_structured_labels(rest, _STAGE_LABELS))
                    has_repo = bool(_REPO_PATH_RE.search(unlabeled_stage))
                if not has_done_when or not has_repo:
                    stage_ok = False
                    errors.append(f"阶段拆分 {sid} 列表项必须写明完成判定及涉及仓库")
                review_depth_vals = [
                    val for lbl, val in _extract_structured_labels(rest, _STAGE_LABELS)
                    if lbl == "评审深度" and val and not _is_placeholder(val)
                ]
                if review_depth_vals:
                    for rd_val in review_depth_vals:
                        rd_err = _validate_review_depth(
                            rd_val,
                            allow_template_placeholders=allow_template_placeholders,
                        )
                        if rd_err:
                            stage_ok = False
                            errors.append(f"阶段拆分 {sid} {rd_err}")
                elif strict_tier and not re.search(r"评审深度\s*[:：]", rest):
                    stage_ok = False
                    errors.append(f"阶段拆分 {sid} 列表项缺少「评审深度」（定型/实证档必填）")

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
    has_main_repo_mark = False
    repos_ok = True
    if not repos_sec or _is_ph(repos_sec):
        repos_ok = False
        errors.append("缺少有效的「涉及仓库」章节")
    else:
        for ln, inf in _iter_fenced_lines(repos_sec):
            if inf or not ln.strip():
                continue
            cleaned_ln = _URL_RE.sub("", ln)
            line_repos: list[str] = []
            for m in _REPO_PATH_RE.finditer(cleaned_ln):
                rp = m.group(1).strip(".")
                if rp:
                    line_repos.append(rp)
                    if rp not in extracted_repos:
                        extracted_repos.append(rp)
            if _line_declares_main_repo(cleaned_ln, line_repos):
                has_main_repo_mark = True
        if not extracted_repos:
            repos_ok = False
            errors.append("「涉及仓库」未识别到合法仓路径（如 owner/repo 或 group/sub/repo）")
        elif not has_main_repo_mark:
            repos_ok = False
            errors.append("「涉及仓库」必须明确标明主仓库（如「主仓：owner/repo」或 main/primary 标记）")
        if expected_repos:
            expected_clean = [r.strip() for r in expected_repos if r and r.strip()]
            missing_repos = [r for r in expected_clean if r not in extracted_repos]
            if missing_repos:
                repos_ok = False
                errors.append(f"「涉及仓库」漏列参与仓库：{missing_repos}（已列出：{extracted_repos}）")
    if not repos_ok:
        missing.append("涉及仓库")

    return DesignValidationReport(
        ok=not missing and not errors, missing=missing, errors=errors,
        ac_ids=unique_ac_ids, te_ids=list(dict.fromkeys(te_ids_all)), te_titles=te_titles,
        uncovered_acs=uncovered_acs, unknown_ac_refs=unknown_ac_refs,
        stage_ids=list(dict.fromkeys(stage_ids_all)), repos=extracted_repos, missing_repos=missing_repos,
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
    val_dict = report.to_dict()
    val_dict.pop("missing", None)
    summary: dict[str, Any] = {"validation": val_dict}
    prompt = build_missing_design_prompt(report)
    if prompt is not None:
        summary["missing_prompt"] = prompt.to_dict()
    return summary
