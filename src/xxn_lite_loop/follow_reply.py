"""Outbound group-follow reply format, mention, markdown-image, and scenario fallback validation (5.6)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from .design_validate import ValidationError

__all__ = [
    "SCENARIO_FALLBACK_PHRASES",
    "VALID_REPLY_SCENARIOS",
    "_check_large_source_code",
    "check_follow_reply",
]

VALID_REPLY_SCENARIOS: frozenset[str] = frozenset({"normal", "need-confirm", "defect-triage", "tech-sync"})

SCENARIO_FALLBACK_PHRASES: Mapping[str, str] = {
    "need-confirm": "收到，这件事需要负责人确认，确认后在群里回复。",
    "defect-triage": "已初步定位原因，待负责人确认处理方式后回复。",
}

_DATE_AND_MERIDIEM_RE = re.compile(
    r"(?:(?:\d{4}[-/年])?\d{1,2}[-/月]\d{1,2}日?\s*(?:上午|下午)|(?:上午|下午)\s*(?:\d{4}[-/年])?\d{1,2}[-/月]\d{1,2}日?)"
)
_FENCED_BLOCK_RE = re.compile(r"(^|\n)([`~]{3,})([^\n]*)\n(.*?)\n\2(?=\n|$)", re.DOTALL)
_SOURCE_CODE_LANGS: frozenset[str] = frozenset({
    "python", "py", "java", "javascript", "js", "typescript", "ts", "tsx", "jsx",
    "go", "golang", "rust", "rs", "c", "cpp", "cxx", "cc", "h", "hpp", "csharp", "cs",
    "php", "ruby", "rb", "kotlin", "kt", "swift", "scala", "sql",
    "bash", "sh", "shell", "zsh", "powershell", "ps1", "bat", "cmd",
})
_CODE_DEF_LINE_RE = re.compile(
    r"^\s*(?:def\s+\w+\s*\(|async\s+def\s+\w+\s*\(|class\s+\w+[\s(:]|function\s+\w+\s*\(|func\s+\w+\s*\(|"
    r"(?:public|private|protected)\s+(?:static\s+)?(?:class|interface|enum|void|int|long|double|boolean|String|final)\s+\w+)"
)
_SIGNATURE_TOKEN_RE = re.compile(r""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[()[\]]|#|//""")
_UNFENCED_CODE_LINE_RE = re.compile(
    r"^\s*(?:def\s+\w+\s*\(|async\s+def\s+\w+\s*\(|class\s+\w+[\s(:]|function\s+\w+\s*\(|"
    r"(?:const|let|var)\s+\w+\s*=|(?:public|private|protected)\s+(?:static\s+)?(?:class|interface|enum|void|int|long|double|boolean|String|final)\b|"
    r"import\s+[A-Za-z0-9_.*]+|from\s+[A-Za-z0-9_.]+\s+import\s+|package\s+[A-Za-z0-9_.]+|"
    r"func\s+\w+\s*\(|return\b(?:\s+\S|$)|(?:if|elif|for|while)\s+[^:\n]+:\s*$|(?:else|try|finally):\s*$|"
    r"except\b[^:\n]*:\s*$|(?:if|for|while|switch)\s*\([^)]+\)\s*\{|"
    r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\s*=\s*(?:\[|\{|\w+\s*\())|"
    r"^\s{2,}[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\s*(?:=\s*\S|\([^)]*\)\s*;?$)"
)
_INTERNAL_PROTOCOL_RE = re.compile(
    r"(?:<!--\s*loop:v1\b|"
    r"\bloop:v1\b|"
    r"loop:(?:需求承接|需求规划|阶段交付|环境验证|上线准备|采集分析复盘|等您|卡住|已停|待复盘|已结束)|"
    r"\b(?:brief|receipt|review|problem|ruling|ask|confirm|follow|patrol|bell|merge|stopped|void|close|intake):[^\s，。；、）】]+|"
    r"\b(?:plan|design):v\d+\b|"
    r"(?<![A-Za-z0-9_/-])loopwork/[^\s，。；、）】]+|"
    r"(?<![A-Za-z0-9_/-])loop/[^\s，。；、）】]+|"
    r"\b3\.修-B\d+\b|"
    r"\b3\.\d+#\d+\b|"
    r"(?:阶段|小阶段)\s*[1-6](?:\.\d+)?|"
    r"修复批次\s*B\d+|"
    r"\battempt\s*#?\d+\b|"
    r"\bloop\s+(?:record|next|status|brief|receipt|ruling|patrol|follow|merge|stop|close|void|sync|guard)\b)",
    re.IGNORECASE,
)

_VALID_AT_TAG_RE = re.compile(r'<at[ \t]+user_id="(ou_[A-Za-z0-9_-]{1,64})">([^<>\r\n]*)</at>')
_AT_ALL_RE = re.compile(r"""<at\b[^>]*\buser_id\s*=\s*["']?all["']?""", re.IGNORECASE)
_ANY_AT_TAG_RE = re.compile(r"<at(?=\s|>|/|$)|</at\s*>", re.IGNORECASE)

_FEISHU_IMG_KEY_RE = re.compile(r"^img_[A-Za-z0-9_-]{1,128}$")
_REMOTE_IMG_SCHEME_RE = re.compile(r"^(?:https?:|//|ftp:|file:|data:)", re.IGNORECASE)
_MD_INLINE_IMAGE_RE = re.compile(r"(?<!\\)!\[[^\]]*\]\(\s*([^)\r\n]*)\)")
_MD_REF_IMAGE_RE = re.compile(r"(?<!\\)!\[[^\]]*\]\s*\[([^\]]*)\]")
_MD_REF_DEF_RE = re.compile(r"(?m)^[ \t]{0,3}\[([^\]]+)\]:[ \t]*(\S+)")
_HTML_IMG_TAG_RE = re.compile(r"<img\b", re.IGNORECASE)

_MAX_SHORT_FENCE_NONEMPTY_LINES = 6
_MAX_SHORT_FENCE_CHARS = 400
_FALLBACK_EDGE_CHARS = " \t\r\n：:，,。.;；-—|"


def _strip_fenced_blocks(text: str) -> str:
    spans = [(m.start(), m.end()) for m in _FENCED_BLOCK_RE.finditer(text)]
    if not spans:
        return text
    parts: list[str] = []
    pos = 0
    for start, end in spans:
        parts.append(text[pos:start])
        pos = end
    parts.append(text[pos:])
    return "\n".join(parts)


def _definition_body_start(lines: Sequence[str], start: int) -> int | None:
    """Find the first line after a definition, skipping any open signature brackets."""
    keyword = lines[start].lstrip().split(maxsplit=1)[0]
    comment = "#" if keyword in {"def", "async", "class"} else "//"
    closers: list[str] = []
    for idx in range(start, len(lines)):
        line = lines[idx]
        for match in _SIGNATURE_TOKEN_RE.finditer(line):
            token = match.group()
            if token == comment:
                line = line[: match.start()]
                break
            if token in {"(", "["}:
                closers.append(")" if token == "(" else "]")
            elif token in {")", "]"} and (not closers or closers.pop() != token):
                return None
        if not closers:
            return idx + 1 if idx == start or line.rstrip().endswith((":", "{")) else None
    return None


def _check_large_source_code(reply_text: str) -> list[str]:
    errors: list[str] = []
    fenced_spans: list[tuple[int, int]] = []
    for m in _FENCED_BLOCK_RE.finditer(reply_text):
        fenced_spans.append((m.start(), m.end()))
        lang = m.group(3).strip().split()[0].lower() if m.group(3).strip() else ""
        body = m.group(4)
        non_empty_lines = [ln for ln in body.splitlines() if ln.strip()]
        if lang in _SOURCE_CODE_LANGS:
            errors.append(f"禁止在对外群回复中贴源码代码块（语言标记 `{lang}`），请改用业务大白话描述")
            continue
        if len(non_empty_lines) > _MAX_SHORT_FENCE_NONEMPTY_LINES or len(body.strip()) > _MAX_SHORT_FENCE_CHARS:
            errors.append(
                f"代码块过长（{len(non_empty_lines)} 行 / {len(body.strip())} 字），仅允许短围栏包单号或简短日志"
            )
            continue
        code_hits = sum(1 for ln in non_empty_lines if _UNFENCED_CODE_LINE_RE.search(ln))
        if code_hits >= 2:
            errors.append("围栏代码块包含源码片段，请改用业务大白话或仅保留单号/简短日志")

    if fenced_spans:
        parts: list[str] = []
        pos = 0
        for s, e in fenced_spans:
            parts.append(reply_text[pos:s])
            pos = e
        parts.append(reply_text[pos:])
        outside_text = "\n".join(parts)
    else:
        outside_text = reply_text

    outside_lines = outside_text.splitlines()
    unfenced_hits = sum(1 for ln in outside_lines if _UNFENCED_CODE_LINE_RE.search(ln))
    has_unfenced_def_block = False
    for idx, ln in enumerate(outside_lines):
        if not _CODE_DEF_LINE_RE.search(ln):
            continue
        body_start = _definition_body_start(outside_lines, idx)
        if body_start is None:
            continue
        header_indent = len(ln) - len(ln.lstrip(" \t"))
        body_lines = 0
        for follow_idx in range(body_start, len(outside_lines)):
            follow_ln = outside_lines[follow_idx]
            stripped = follow_ln.strip()
            if not stripped:
                continue
            indent = len(follow_ln) - len(follow_ln.lstrip(" \t"))
            if indent <= header_indent and stripped not in {"}", "]", ")", ");", "};"}:
                break
            body_lines += 1
            if body_lines >= 2:
                has_unfenced_def_block = True
                break
        if has_unfenced_def_block:
            break
    if unfenced_hits >= 3 or has_unfenced_def_block:
        errors.append("正文包含大段未围栏源码，请改用业务大白话")
    if not errors:
        for ln in outside_text.splitlines():
            stripped = ln.strip()
            if stripped.startswith(("```", "~~~")):
                tag = stripped.lstrip("`~").strip().split()[0].lower() if stripped.lstrip("`~").strip() else ""
                if tag in _SOURCE_CODE_LANGS:
                    errors.append(f"禁止在对外群回复中贴源码代码块（语言标记 `{tag}`），请改用业务大白话描述")
                    break
    return errors


def _check_mentions(text: str) -> list[str]:
    """Allow `<at user_id="ou_xxx">姓名</at>`, forbid `@all` and malformed/unclosed `<at>` tags."""
    errors: list[str] = []
    if _AT_ALL_RE.search(text):
        errors.append('回复禁止使用 <at user_id="all"> @全体成员，请改用具体成员 <at user_id="ou_xxx">姓名</at>')
    remainder = _VALID_AT_TAG_RE.sub("", text)
    if _ANY_AT_TAG_RE.search(remainder):
        if not errors:
            errors.append('回复包含格式非法的 <at> 标签（仅允许闭合的 <at user_id="ou_xxx">姓名</at>，禁止半闭合或非 ou_ ID）')
    return errors


def _extract_md_image_target(raw_inside: str) -> str:
    cleaned = raw_inside.strip()
    if not cleaned:
        return ""
    if cleaned.startswith("<"):
        end_angle = cleaned.find(">")
        if end_angle != -1:
            return cleaned[1:end_angle].strip()
    return cleaned.split(maxsplit=1)[0].strip()


def _check_markdown_images(text: str) -> list[str]:
    """Block remote URLs and unuploaded local paths in `--markdown` image syntax (SSRF / implicit upload guard)."""
    outside = _strip_fenced_blocks(text)
    errors: list[str] = []

    def _validate_target(target: str) -> None:
        if not target:
            errors.append("--markdown 模式禁止空目标图片语法 `![](...)`")
            return
        if _REMOTE_IMG_SCHEME_RE.match(target):
            errors.append(f"--markdown 模式禁止远程图片 URL（防隐式外联 SSRF）：{target!r}")
            return
        if not _FEISHU_IMG_KEY_RE.match(target):
            errors.append(f"--markdown 模式禁止未上传的本地图片路径或非法图片引用：{target!r}")

    for m in _MD_INLINE_IMAGE_RE.finditer(outside):
        _validate_target(_extract_md_image_target(m.group(1)))

    ref_defs = {m.group(1).strip().lower(): m.group(2).strip().strip("<>") for m in _MD_REF_DEF_RE.finditer(outside)}
    for m in _MD_REF_IMAGE_RE.finditer(outside):
        label = m.group(1).strip().lower()
        target = ref_defs.get(label, "")
        _validate_target(target)

    if _HTML_IMG_TAG_RE.search(outside):
        errors.append("--markdown 模式禁止 HTML `<img>` 标签")

    return list(dict.fromkeys(errors))


def check_follow_reply(
    reply_text: str,
    *,
    issue_title: str,
    issue_ref: str = "",
    scenario: str = "normal",
    markdown: bool = False,
) -> dict[str, Any]:
    """Validate an outbound group reply against 5.6 prose, mention, markdown-image, and scenario fallback rules."""
    if scenario not in VALID_REPLY_SCENARIOS:
        raise ValidationError(f"非法的回复场景 scenario={scenario!r}，允许值：{sorted(VALID_REPLY_SCENARIOS)}")

    text = (reply_text or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    errors: list[str] = []
    non_empty = bool(text)
    if not non_empty:
        errors.append("回复正文不能为空")

    expected_prefix = f"【{issue_title.strip()}】"
    if scenario == "tech-sync":
        has_prefix = True
        has_date_meridiem = True
    else:
        has_prefix = bool(issue_title.strip()) and text.startswith(expected_prefix)
        if not has_prefix:
            errors.append(f"回复开头必须带需求名称前缀 {expected_prefix}")

        has_date_meridiem = bool(_DATE_AND_MERIDIEM_RE.search(text))
        if not has_date_meridiem:
            errors.append("回复必须写清日期和上下午（例如：12月7日上午 或 2026-12-07 下午）")

    code_errors = _check_large_source_code(text)
    errors.extend(code_errors)

    jargon_matches = sorted({m.group(0) for m in _INTERNAL_PROTOCOL_RE.finditer(text)})
    if jargon_matches:
        errors.append(f"回复禁止泄露内部阶段号、分支名或协议键名：{', '.join(jargon_matches)}")

    mention_errors = _check_mentions(text)
    errors.extend(mention_errors)

    image_errors = _check_markdown_images(text) if markdown else []
    errors.extend(image_errors)

    required_phrase = SCENARIO_FALLBACK_PHRASES.get(scenario)
    has_scenario_fallback = True
    if required_phrase is not None:
        if required_phrase not in text:
            has_scenario_fallback = False
            errors.append(f"场景 {scenario!r} 必须包含规定兜底话术：「{required_phrase}」")
        else:
            body = text[len(expected_prefix) :] if has_prefix else text
            body = _DATE_AND_MERIDIEM_RE.sub("", body, count=1).lstrip(_FALLBACK_EDGE_CHARS)
            while True:
                m_at = _VALID_AT_TAG_RE.match(body)
                if not m_at:
                    break
                body = body[m_at.end() :].lstrip(_FALLBACK_EDGE_CHARS)
            if not (body.startswith(required_phrase) and body[len(required_phrase) :].strip(_FALLBACK_EDGE_CHARS) == ""):
                has_scenario_fallback = False
                errors.append(
                    f"场景 {scenario!r} 禁止在兜底话术前后夹带额外内容或未确认承诺，"
                    f"剥离前缀、日期上下午与前导 @人 后正文必须严格等于：「{required_phrase}」"
                )

    return {
        "ok": not errors,
        "issue": issue_ref,
        "title": issue_title,
        "scenario": scenario,
        "format": "markdown" if markdown else "text",
        "errors": errors,
        "checks": {
            "non_empty": non_empty,
            "title_prefix": has_prefix,
            "date_meridiem": has_date_meridiem,
            "no_large_source_code": not code_errors,
            "no_internal_jargon": not jargon_matches,
            "valid_mentions": not mention_errors,
            "safe_markdown_images": not image_errors,
            "scenario_fallback": has_scenario_fallback,
        },
    }
