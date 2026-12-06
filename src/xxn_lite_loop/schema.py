"""Schema validation, YAML frontmatter parsing, design check, workdir role inference, and loop:v1 codec."""

from __future__ import annotations

import hashlib
import json
import os  # Keep `os` on schema module for tests patching `xxn_lite_loop.schema.os.path.realpath`.
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .design_doc import (
    REQUIRED_DESIGN_SECTIONS,
    ValidationError,
    _strip_test_expectations_section,
    check_design_sections,
    compute_design_hashes,
    extract_test_expectations,
    parse_markdown_sections,
    resolve_design_hashes,
)
from .paths import (
    DELIVERY_SUBSTAGE_RE,
    FIX_BATCH_CI_RE,
    FIX_BATCH_RE,
    ILLEGAL_FS_SEGMENT_CHARS,
    WIN_DRIVE_RE,
    WIN_EXT_DRIVE_RE,
    WIN_EXT_UNC_RE,
    WIN_UNC_RE,
    WIN_USERPROFILE_RE,
    WINDOWS_RESERVED_NAMES,
    WorkdirClassification,
    WorkdirContext,
    _extract_loop_rel_with_platform,
    _is_valid_fs_segment,
    _is_windows_reserved_name,
    _normalize_userprofile_subpath,
    _resolve_loop_home,
    _strip_win_ext_prefix,
    active_loop_home,
    canonicalize_posix_path,
    classify_loop_workdir,
    decode_repo_path,
    decode_unit_dir_segment,
    encode_repo_path,
    encode_unit_dir_segment,
    extract_loop_rel_path,
    infer_role_from_workdir,
    is_cwd_within_brief_workdir,
    is_delivery_substage,
    is_fix_batch_unit,
    is_path_within_session_root,
    is_windows_style_path,
    normalize_windows_abs_path,
    parse_issue_workdir_slug,
    parse_loop_workdir,
    probe_dir_case_sensitive,
    resolve_ctx_unit_against_briefs,
    to_windows_extended_path,
    unit_to_session_role,
)

COMMON_FIELDS = {"v", "kind", "key", "by", "stage", "attempt", "refs", "at"}

VALID_BY = {
    "搭档",
    "调度",
    "阶段",
    "修复",
    "裁决",
    "巡检",
    "跟进",
    "复盘",
    "用户",
    "模拟用户",
    "偏好",
}

VALID_GATES = {"进入需求规划", "进入阶段交付", "进入环境验证", "进入上线准备"}
VALID_GATE_VALUES = {"停", "自动"}
VALID_CONFIRM_NODES = {"承接", "需求设计", "测试期望", "确认开工", "合并进基线", "合并主分支"}
VALID_CONFIRM_SWITCH_VALUES = {"开", "关"}
VALID_TIERS = {"直行", "定型", "实证"}
TIER_ORDER: dict[str, int] = {"直行": 1, "定型": 2, "实证": 3}
VALID_TRIAGE_VALUES = {"修", "改设计", "不修", "有争议"}
VALID_RULING_TRIAGE_VALUES = {"修", "不修", "改设计"}
VALID_FIX_VALUES = {"修好", "没修好"}
VALID_MERGE_REASONS = {
    "冲突",
    "CI 不过",
    "缺必需的 CI 结果",
    "找不到 PR",
    "评审仍有阻塞",
    "PR 状态被改",
    "其他",
}
ENTRY_ASK_KEY_RE = re.compile(r"^ask:入口:([^:]+):p(\d+):r(\d+)$")
DOWNGRADE_ASK_KEY_RE = re.compile(r"^ask:降档:(直行|定型|实证):(\d+)$")
DESIGN_RECONFIRM_ASK_KEY_RE = re.compile(r"^ask:(需求设计|测试期望):(design:v\d+)$")
DESIGN_RECONFIRM_AUTO_KEY_RE = re.compile(r"^confirm:自动:(需求设计|测试期望):(design:v\d+)$")
MERGE_ASK_KEY_RE = re.compile(r"^ask:合并进基线:(.+#\d+):([0-9a-fA-F]{8}):([0-9a-fA-F]{8})$")
MERGE_AUTO_CONFIRM_KEY_RE = re.compile(r"^confirm:自动:合并进基线:(.+#\d+):([0-9a-fA-F]{8}):([0-9a-fA-F]{8})$")


def pr_token(pr_id: str) -> str:
    """R5-R6: 8-char SHA-256 token for PR identifier."""
    return hashlib.sha256(str(pr_id).encode("utf-8")).hexdigest()[:8]
PID_RE = re.compile(r"^[A-Za-z0-9._-]+$")

KIND_SCHEMAS: dict[str, dict[str, set[str]]] = {
    "intake": {
        "required": {"owner", "source", "repos", "brought"},
        "optional": set(),
    },
    "design": {
        "required": {"version", "hash", "origin", "missing"},
        "optional": {"design_hash", "te_hash"},
    },
    "plan": {
        "required": {"version", "stages", "gates"},
        "optional": {
            "confirm",
            "retro",
            "prod_verify",
            "review_limit",
            "follow_group",
            "redo",
            "tier",
        },
    },
    "run": {
        "required": {"state"},
        "optional": set(),
    },
    "brief": {
        "required": {"title", "session", "done_when"},
        "optional": {"workdir", "problems", "branch"},
    },
    "receipt": {
        "required": {"status"},
        "optional": {
            "reason",
            "checks",
            "outputs",
            "result",
            "fixes",
            "question",
            "options",
            "after_confirm",
            "late",
        },
    },
    "review": {
        "required": {"round", "pass", "blocking"},
        "optional": set(),
    },
    "problem": {
        "required": {"pid", "triage", "state", "baseline"},
        "optional": {"repro"},
    },
    "ruling": {
        "required": {"outcome", "instructions"},
        "optional": {"triage", "recommendation", "late"},
    },
    "ask": {
        "required": {"topic"},
        "optional": {"options", "recommendation", "pr", "head"},
    },
    "confirm": {
        "required": set(),
        "optional": {"decision", "choice", "answer", "pr", "head", "reset"},
    },
    "follow": {
        "required": {"action", "group"},
        "optional": {"items", "cursor", "commitment"},
    },
    "patrol": {
        "required": {"finding", "target", "evidence"},
        "optional": set(),
    },
    "bell": {
        "required": {"to", "for"},
        "optional": set(),
    },
    "merge": {
        "required": {"unit", "pr", "reason"},
        "optional": set(),
    },
    "stopped": {
        "required": {"brief", "reason"},
        "optional": {"note"},
    },
    "void": {
        "required": {"comment", "reason"},
        "optional": set(),
    },
    "close": {
        "required": {"result", "reason"},
        "optional": {"at_stage"},
    },
    "ledger": {
        "required": set(),
        "optional": {"labels", "body_hash"},
    },
}

ENUM_RULES: dict[tuple[str, str], set[str]] = {
    ("intake", "source"): {"用户", "外部", "群跟进", "生产回流"},
    ("plan", "tier"): VALID_TIERS,
    ("run", "state"): {"on", "off"},
    ("brief", "session"): {"阶段", "修复", "裁决", "跟进", "复盘"},
    ("receipt", "status"): {"完成", "卡住", "待确认"},
    ("receipt", "reason"): {"卡住", "争议", "失败"},
    ("receipt", "result"): {"通过", "有问题"},
    ("receipt", "after_confirm"): {"继续", "完成"},
    ("problem", "triage"): VALID_TRIAGE_VALUES,
    ("problem", "state"): {"待修", "已修", "已复测", "关闭"},
    ("ruling", "outcome"): {"返工", "放行", "改计划", "问题分诊", "重开跟进", "超出授权"},
    ("confirm", "decision"): {"同意", "拒绝"},
    ("follow", "action"): {"开始", "停", "摘要", "新承诺"},
    ("patrol", "finding"): {"失联", "上下文过长", "轮数过多", "偏离", "对账不符"},
    ("merge", "reason"): VALID_MERGE_REASONS,
    ("close", "result"): {"完成", "暂停", "放弃"},
}

KIND_LABELS: dict[str, str] = {
    "intake": "需求登记",
    "design": "设计版本",
    "plan": "路线与阶段清单",
    "run": "状态切换",
    "brief": "简报",
    "receipt": "回执",
    "review": "评审一轮",
    "problem": "问题与分诊",
    "ruling": "裁决",
    "ask": "待您确认",
    "confirm": "您的确认",
    "follow": "群跟进",
    "patrol": "巡检发现",
    "bell": "门铃已敲",
    "merge": "合进基线失败",
    "stopped": "已结束会话",
    "void": "作废",
    "close": "收尾",
    "ledger": "台账",
}

AUTO_CLOSE_RE = re.compile(
    r"\b(?:close|closes|closed|fix|fixes|fixed|resolve|resolves|resolved)\s+(?:[\w.-]+/[\w.-]+)?#\d+",
    re.IGNORECASE,
)

LOOP_BLOCK_RE = re.compile(r"<!--\s*loop:v1\b(.*?)-->", re.DOTALL)


@dataclass
class CorruptedRecord:
    comment_id: int
    url: str
    error: str


def is_valid_stage_id(stage_id: str) -> bool:
    return stage_id in {"1", "2", "3", "4", "5"} or is_delivery_substage(stage_id)


def is_valid_pid(pid: Any) -> bool:
    """5.1 (rev 1154): pid must match ^[A-Za-z0-9._-]+$, no leading/trailing dot, and not a Windows reserved device name."""
    if not isinstance(pid, str) or not PID_RE.match(pid):
        return False
    if pid.startswith(".") or pid.endswith("."):
        return False
    if _is_windows_reserved_name(pid):
        return False
    return True


def check_record_role_authorization(
    record: dict[str, Any],
    by_key: dict[str, dict[str, Any]] | None = None,
) -> str | None:
    """5.1 '谁能写' matrix & I5 check. Returns error message if unauthorized, else None."""
    kind = record.get("kind")
    by = record.get("by")
    stage = record.get("stage") or ""
    attempt = record.get("attempt")
    key = record.get("key") or ""
    refs = record.get("refs") or []

    if kind == "intake":
        if by != "搭档":
            return f"intake 只能由搭档写入，收到 by={by!r}"
    elif kind == "design":
        if by == "搭档":
            pass
        elif by == "阶段" and stage in {"1", "2"}:
            pass
        else:
            return f"design 只能由搭档或阶段 1/2 会话写入，收到 by={by!r}, stage={stage!r}"
    elif kind == "plan":
        if by != "搭档":
            return f"plan 只能由搭档写入，收到 by={by!r}"
    elif kind == "run":
        if by != "搭档":
            return f"run 只能由搭档写入，收到 by={by!r}"
    elif kind == "brief":
        if by != "调度":
            return f"brief 只能由调度写入，收到 by={by!r}"
    elif kind == "receipt":
        if by not in {"阶段", "修复", "复盘"}:
            return f"receipt 只能由阶段/修复/复盘会话写入，收到 by={by!r}"
        if not stage or unit_to_session_role(stage) != by:
            return f"receipt 角色 {by!r} 与单元 {stage!r} 不匹配"
    elif kind == "review":
        if by not in {"阶段", "修复"}:
            return f"review 只能由交付小阶段或修复会话写入，收到 by={by!r}"
        if not (is_delivery_substage(stage) or is_fix_batch_unit(stage)):
            return f"review 只能由交付小阶段或修复批次（3.修-B<k>）会话写入，收到 stage={stage!r}"
        if unit_to_session_role(stage) != by:
            return f"review 角色 {by!r} 与单元 {stage!r} 不匹配"
    elif kind == "problem":
        if by == "阶段" and stage == "4":
            pass
        elif by == "搭档":
            if record.get("triage") != "修" or record.get("state") != "待修":
                return f"搭档代记 problem 必须固定为 triage='修' 且 state='待修'，收到 triage={record.get('triage')!r}, state={record.get('state')!r}（R5-R9）"
        else:
            return f"problem 只能由阶段 4 会话随回执提交或搭档代记，收到 by={by!r}, stage={stage!r}"
    elif kind == "ruling":
        if by != "裁决" or not stage.startswith("裁决:"):
            return f"ruling 只能由裁决会话写入，收到 by={by!r}, stage={stage!r}"
    elif kind == "ask":
        if by == "调度":
            pass
        elif by == "搭档":
            if not (ENTRY_ASK_KEY_RE.match(key) or DOWNGRADE_ASK_KEY_RE.match(key)):
                return f"搭档只能用 loop reask 重问入口卡点或用 loop ask-downgrade 发起降档确认，收到 key={key!r}"
        else:
            return f"ask 不能由 {by!r} 写入（R5-S1：裁决会话禁止自写 ask，待您裁决统一由调度代记）"
    elif kind == "confirm":
        if by in {"用户", "模拟用户"}:
            pass
        elif by == "偏好":
            if not key.startswith("confirm:自动:") or record.get("decision") != "同意" or record.get("choice"):
                return f"by=偏好 只能用于自动通过确认，收到 key={key!r}"
        else:
            return f"confirm 的 by 只能是 用户/模拟用户/偏好，收到 by={by!r}"
    elif kind == "follow":
        action = record.get("action")
        if by == "搭档":
            if action not in {"开始", "停"}:
                return f"搭档只能写 follow 开始/停，收到 action={action!r}"
        elif by == "调度":
            if action != "停":
                return f"调度只能写收尾时的 follow 停，收到 action={action!r}"
        elif by == "跟进":
            if action not in {"摘要", "新承诺"}:
                return f"跟进会话只能写 follow 摘要/新承诺，收到 action={action!r}"
            if stage and stage != "跟进":
                return f"跟进会话写 follow 时 stage 必须为 '跟进'，收到 stage={stage!r}"
        else:
            return f"follow 不能由 {by!r} 写入"
    elif kind == "patrol":
        if by != "巡检":
            return f"patrol 只能由巡检写入，收到 by={by!r}"
    elif kind == "bell":
        if by != "调度":
            return f"bell 只能由调度写入，收到 by={by!r}"
    elif kind == "merge":
        if by != "调度":
            return f"merge 失败记录只能由调度经 loop merge 写入，收到 by={by!r}"
    elif kind == "stopped":
        if by != "调度":
            return f"stopped 只能由调度经 loop stop 写入，收到 by={by!r}"
        if not stage or attempt is None or isinstance(attempt, bool) or attempt < 1:
            return f"stopped 必须包含非空 stage 与正整数 attempt，收到 stage={stage!r}, attempt={attempt!r}"
        expected_brief = f"brief:{stage}#{attempt}"
        if record.get("brief") != expected_brief:
            return f"stopped.brief={record.get('brief')!r} 必须等于 {expected_brief!r}"
        if expected_brief not in refs:
            return f"stopped.refs 必须包含 {expected_brief!r}，收到 refs={refs!r}"
    elif kind == "void":
        if by != "搭档":
            return f"void 只能由搭档写入，收到 by={by!r}"
    elif kind == "close":
        if by not in {"搭档", "调度"}:
            return f"close 只能由搭档或调度写入，收到 by={by!r}"
    elif kind == "ledger":
        pass
    else:
        return f"未知记录类型 kind={kind!r}"

    # Unit session brief-ownership cross-check (5.1 剩余风险 & I5 & R5-S1)
    is_unit_record = (
        kind in {"receipt", "review", "ruling"}
        or (kind == "problem" and by == "阶段")
        or (kind == "design" and by == "阶段")
        or (kind == "follow" and by == "跟进")
    )
    if is_unit_record and stage and attempt is not None:
        own_brief_key = f"brief:{stage}#{attempt}"
        for rk in refs:
            if isinstance(rk, str) and rk.startswith("brief:") and rk != own_brief_key:
                return f"单元会话记录 {key!r} 引用了他人简报 {rk!r}（自身简报应为 {own_brief_key!r}）"
        if by_key is not None and own_brief_key in by_key:
            b_rec = by_key[own_brief_key]
            if b_rec.get("session") and b_rec.get("session") != by:
                return f"记录 {key!r} 的角色 {by!r} 与简报 {own_brief_key!r} 的 session={b_rec.get('session')!r} 不符"

    return None


# ---------------------------------------------------------------------------
# 5.8 Design Document helpers are defined in design_doc.py and re-exported above.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Minimal stdlib YAML subset parser for Markdown frontmatter
# ---------------------------------------------------------------------------

def _strip_comment(line: str) -> str:
    in_quote: str | None = None
    escaped = False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote:
            escaped = True
            continue
        if in_quote:
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == "#" and (i == 0 or line[i - 1].isspace()):
                return line[:i].rstrip()
    return line.rstrip()


def _split_top_level(text: str, sep: str = ",") -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_quote: str | None = None
    escaped = False
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_quote:
            buf.append(ch)
            escaped = True
            continue
        if in_quote:
            buf.append(ch)
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
            buf.append(ch)
        elif ch in "[{":
            depth += 1
            buf.append(ch)
        elif ch in "]}":
            depth -= 1
            buf.append(ch)
        elif ch == sep and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _find_colon(text: str) -> int:
    in_quote: str | None = None
    depth = 0
    escaped = False
    for i, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote:
            escaped = True
            continue
        if in_quote:
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == ":" and depth == 0:
            if i + 1 == len(text) or text[i + 1].isspace():
                return i
    return -1


def _parse_scalar_or_flow(val: str, *, reject_duplicate_keys: bool = False) -> Any:
    s = val.strip()
    if not s:
        return ""
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        if s.startswith('"'):
            try:
                return json.loads(s)
            except json.JSONDecodeError as exc:
                raise ValidationError(f"invalid double-quoted YAML scalar: {s!r}") from exc
        return s[1:-1].replace("''", "'")
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar_or_flow(p, reject_duplicate_keys=reject_duplicate_keys) for p in _split_top_level(inner, ",")]
    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        if not inner:
            return {}
        out: dict[str, Any] = {}
        for item in _split_top_level(inner, ","):
            idx = _find_colon(item)
            if idx < 0:
                raise ValidationError(f"invalid inline mapping entry: {item!r}")
            k = str(_parse_scalar_or_flow(item[:idx].strip(), reject_duplicate_keys=reject_duplicate_keys))
            if reject_duplicate_keys and k in out:
                raise ValidationError(f"duplicate YAML key: {k!r}")
            v = _parse_scalar_or_flow(item[idx + 1 :].strip(), reject_duplicate_keys=reject_duplicate_keys)
            out[k] = v
        return out
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "~"):
        return None
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    return s


def _parse_yaml_block(
    lines: list[tuple[int, str]],
    idx: int,
    base_indent: int,
    *,
    reject_duplicate_keys: bool = False,
) -> tuple[Any, int]:
    if idx >= len(lines):
        return {}, idx
    indent, content = lines[idx]
    if content.startswith("- ") or content == "-":
        arr: list[Any] = []
        while idx < len(lines):
            cur_indent, cur_text = lines[idx]
            if cur_indent < base_indent:
                break
            if cur_indent != base_indent or not (cur_text.startswith("- ") or cur_text == "-"):
                break
            rest = cur_text[2:].strip() if cur_text.startswith("- ") else ""
            idx += 1
            if not rest:
                if idx < len(lines) and lines[idx][0] > cur_indent:
                    child, idx = _parse_yaml_block(
                        lines, idx, lines[idx][0], reject_duplicate_keys=reject_duplicate_keys
                    )
                    arr.append(child)
                else:
                    arr.append(None)
            else:
                colon = _find_colon(rest)
                if colon >= 0 and not rest.startswith("{") and not rest.startswith("["):
                    item_dict: dict[str, Any] = {}
                    key_col = cur_indent + (len(cur_text) - len(cur_text[1:].lstrip(" ")))
                    k = str(_parse_scalar_or_flow(rest[:colon].strip(), reject_duplicate_keys=reject_duplicate_keys))
                    v_str = rest[colon + 1 :].strip()
                    if v_str:
                        item_dict[k] = _parse_scalar_or_flow(v_str, reject_duplicate_keys=reject_duplicate_keys)
                    elif idx < len(lines) and (
                        lines[idx][0] > key_col
                        or (
                            lines[idx][0] == key_col
                            and (lines[idx][1].startswith("- ") or lines[idx][1] == "-")
                        )
                    ):
                        item_dict[k], idx = _parse_yaml_block(
                            lines, idx, lines[idx][0], reject_duplicate_keys=reject_duplicate_keys
                        )
                    else:
                        item_dict[k] = None
                    if idx < len(lines) and lines[idx][0] > cur_indent:
                        sub_indent = lines[idx][0]
                        if sub_indent != key_col:
                            raise ValidationError(f"unexpected indentation in YAML: {lines[idx][1]!r}")
                        sub_map, idx = _parse_yaml_block(
                            lines, idx, sub_indent, reject_duplicate_keys=reject_duplicate_keys
                        )
                        if isinstance(sub_map, dict):
                            if reject_duplicate_keys:
                                for sk in sub_map:
                                    if sk in item_dict:
                                        raise ValidationError(f"duplicate YAML key: {sk!r}")
                            item_dict.update(sub_map)
                    arr.append(item_dict)
                else:
                    arr.append(_parse_scalar_or_flow(rest, reject_duplicate_keys=reject_duplicate_keys))
        return arr, idx

    mapping: dict[str, Any] = {}
    while idx < len(lines):
        cur_indent, cur_text = lines[idx]
        if cur_indent < base_indent:
            break
        if cur_indent > base_indent:
            raise ValidationError(f"unexpected indentation in YAML: {cur_text!r}")
        if cur_text.startswith("- "):
            break
        colon = _find_colon(cur_text)
        if colon < 0:
            raise ValidationError(f"expected 'key: value' in YAML: {cur_text!r}")
        key = str(_parse_scalar_or_flow(cur_text[:colon].strip(), reject_duplicate_keys=reject_duplicate_keys))
        if reject_duplicate_keys and key in mapping:
            raise ValidationError(f"duplicate YAML key: {key!r}")
        val_str = cur_text[colon + 1 :].strip()
        idx += 1
        if val_str:
            mapping[key] = _parse_scalar_or_flow(val_str, reject_duplicate_keys=reject_duplicate_keys)
        elif idx < len(lines) and lines[idx][0] > cur_indent:
            child, idx = _parse_yaml_block(
                lines, idx, lines[idx][0], reject_duplicate_keys=reject_duplicate_keys
            )
            mapping[key] = child
        else:
            mapping[key] = ""
    return mapping, idx


def parse_yaml_document(text: str, *, reject_duplicate_keys: bool = False) -> dict[str, Any]:
    """Parse a standalone YAML mapping document without requiring Markdown --- fences.

    Handles UTF-8 BOM, CRLF/CR newlines, optional leading `---` and trailing `...`,
    and comments/blank lines. Returns `{}` for empty or comment-only documents.
    Raises ValidationError for non-mapping top-level values or malformed YAML.
    """
    normalized = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    stripped_lines: list[tuple[int, str]] = []
    for raw in normalized.split("\n"):
        cleaned = _strip_comment(raw)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped_lines.append((indent, cleaned.lstrip(" ")))

    if stripped_lines and stripped_lines[0] == (0, "---"):
        stripped_lines.pop(0)
    if stripped_lines and stripped_lines[-1] == (0, "..."):
        stripped_lines.pop()

    if not stripped_lines:
        return {}

    if (
        len(stripped_lines) == 1
        and stripped_lines[0][1].startswith("{")
        and stripped_lines[0][1].endswith("}")
    ):
        parsed = _parse_scalar_or_flow(stripped_lines[0][1], reject_duplicate_keys=reject_duplicate_keys)
        if not isinstance(parsed, dict):
            raise ValidationError("YAML document must be a mapping")
        return parsed

    parsed, next_idx = _parse_yaml_block(
        stripped_lines, 0, stripped_lines[0][0], reject_duplicate_keys=reject_duplicate_keys
    )
    if next_idx < len(stripped_lines):
        raise ValidationError(f"unexpected trailing YAML content: {stripped_lines[next_idx][1]!r}")
    if not isinstance(parsed, dict):
        raise ValidationError("YAML document must be a mapping")
    return parsed


def parse_markdown_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse Markdown with optional leading --- YAML --- frontmatter."""
    normalized = text.lstrip("\ufeff").replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return {}, normalized.strip()
    end_idx = normalized.find("\n---", 4)
    if end_idx < 0:
        raise ValidationError("unclosed YAML frontmatter (missing closing ---)")
    yaml_text = normalized[4:end_idx]
    body_start = end_idx + 4
    if body_start < len(normalized) and normalized[body_start] == "\n":
        body_start += 1
    body = normalized[body_start:].strip()
    return parse_yaml_document(yaml_text), body


# ---------------------------------------------------------------------------
# Validation (5.1 & 5.3)
# ---------------------------------------------------------------------------

def _check_auto_close_keywords(record: dict[str, Any], body: str) -> None:
    if AUTO_CLOSE_RE.search(body or ""):
        raise ValidationError("正文包含自动关单关键词（Close/Fix/Resolve #<num>），请改用 Loop: <主仓>#<号>")
    for item in record.get("outputs") or []:
        if isinstance(item, str) and AUTO_CLOSE_RE.search(item):
            raise ValidationError("outputs 包含自动关单关键词（Close/Fix/Resolve #<num>），已拒绝")


def validate_record(record: dict[str, Any], body: str = "") -> dict[str, Any]:
    """Validate a record payload strictly against 5.1 / 5.3 rules."""
    kind = record.get("kind")
    if kind not in KIND_SCHEMAS:
        raise ValidationError(f"未知的记录类型 kind={kind!r}")

    if record.get("v") != 1:
        raise ValidationError(f"不支持的版本 v={record.get('v')!r}")

    key = record.get("key")
    if not isinstance(key, str) or not key.strip():
        raise ValidationError("缺少必填公共字段 key")

    by = record.get("by")
    if by not in VALID_BY:
        raise ValidationError(f"非法的公共字段 by={by!r}，允许值：{sorted(VALID_BY)}")

    stage = record.get("stage", "")
    if not isinstance(stage, str):
        raise ValidationError(f"stage 必须为字符串，收到 {stage!r}")
    if stage and ("/" in stage or "+" in stage):
        raise ValidationError(f"逻辑单元 ID（stage）禁止包含 '/' 或 '+'，收到 {stage!r}")

    attempt = record.get("attempt")
    if attempt is not None and (not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 0):
        raise ValidationError(f"attempt 必须为非负整数，收到 {attempt!r}")

    refs = record.get("refs", [])
    if not isinstance(refs, list) or not all(isinstance(r, str) for r in refs):
        raise ValidationError("refs 必须为字符串列表")

    schema = KIND_SCHEMAS[kind]
    allowed_fields = COMMON_FIELDS | schema["required"] | schema["optional"]
    unknown = set(record.keys()) - allowed_fields
    if unknown:
        raise ValidationError(f"kind={kind} 包含定稿未定义的未知字段：{sorted(unknown)}")

    missing = [
        f
        for f in sorted(schema["required"])
        if f not in record or record[f] is None or (record[f] == "" and f != "missing")
    ]
    if missing:
        raise ValidationError(f"kind={kind} 缺少必填字段：{missing}")

    # Enum checks
    for (ekind, efield), valid_vals in ENUM_RULES.items():
        if kind == ekind and efield in record and record[efield] is not None:
            if record[efield] not in valid_vals:
                raise ValidationError(
                    f"kind={kind} 字段 {efield}={record[efield]!r} 非法，允许值：{sorted(valid_vals)}"
                )

    # Kind-specific deep checks
    if kind == "confirm":
        if by not in {"用户", "模拟用户", "偏好"}:
            raise ValidationError(f"confirm 记录的 by 必须为 '用户'、'模拟用户' 或 '偏好'，收到 {by!r}")
        if not record.get("decision") and not record.get("choice"):
            raise ValidationError("confirm 记录必须填写 decision（同意/拒绝）或 choice（ask 选项）")
        if by == "偏好":
            if record.get("decision") != "同意" or record.get("choice"):
                raise ValidationError("by=偏好 的自动确认记录必须固定为 decision=同意 且不能填 choice")
        is_merge_confirm = key.startswith("confirm:ask:合并进基线:") or key.startswith("confirm:自动:合并进基线:")
        if is_merge_confirm and record.get("decision") == "同意":
            if not isinstance(record.get("pr"), str) or not record["pr"].strip():
                raise ValidationError("合并进基线的确认记录（含自动通过）必须绑定 pr（R4-I2/R5-R6）")
            if not isinstance(record.get("head"), str) or len(record["head"].strip()) < 8:
                raise ValidationError("合并进基线的确认记录（含自动通过）必须绑定 head SHA（至少 8 位）（R4-I2/R5-R6）")
        if "reset" in record and record["reset"] is not None:
            if not isinstance(record["reset"], bool):
                raise ValidationError("confirm.reset 必须为布尔值（R5-R8）")

    elif kind == "plan":
        stages = record["stages"]
        if not isinstance(stages, list) or not stages:
            raise ValidationError("plan.stages 必须为非空列表")
        seen_ids: set[str] = set()
        delivery_nums: list[int] = []
        has_placeholder_3 = False
        for s in stages:
            if not isinstance(s, dict):
                raise ValidationError("plan.stages 元素必须为对象")
            for req in ("id", "name", "task", "done_when"):
                if req not in s:
                    raise ValidationError(f"plan.stages 项缺少字段 {req}")
            sid = str(s["id"])
            if sid == "6":
                raise ValidationError("plan.stages 不能含 6（复盘由 retro 开关决定，收尾后才注入）")
            if not is_valid_stage_id(sid):
                raise ValidationError(f"plan.stages[].id={sid!r} 非法，只能是 1、2、3、3.1…3.N、4、5")
            if sid in seen_ids:
                raise ValidationError(f"plan.stages 包含重复阶段 id={sid!r}")
            seen_ids.add(sid)
            if sid == "3":
                has_placeholder_3 = True
            else:
                m_sub = DELIVERY_SUBSTAGE_RE.match(sid)
                if m_sub:
                    delivery_nums.append(int(m_sub.group(1)))
            if not isinstance(s["done_when"], list):
                raise ValidationError("plan.stages[].done_when 必须为列表")
        if has_placeholder_3 and delivery_nums:
            raise ValidationError("plan.stages 中占位 3 不能和 3.k 同时出现")
        if delivery_nums:
            expected_nums = list(range(1, len(delivery_nums) + 1))
            if delivery_nums != expected_nums:
                raise ValidationError(
                    f"plan.stages 交付小阶段必须从 3.1 起连续编号，不能跳号（收到 {[f'3.{n}' for n in delivery_nums]}）"
                )
        gates = record["gates"]
        if not isinstance(gates, dict):
            raise ValidationError("plan.gates 必须为对象")
        unknown_gates = set(gates.keys()) - VALID_GATES
        if unknown_gates:
            raise ValidationError(f"plan.gates 包含未知卡点：{sorted(unknown_gates)}")
        for gk, gv in gates.items():
            if gv not in VALID_GATE_VALUES:
                raise ValidationError(f"plan.gates[{gk}]={gv!r} 非法，应为 停 或 自动")
        if "confirm" in record and record["confirm"] is not None:
            confirm_cfg = record["confirm"]
            if not isinstance(confirm_cfg, dict):
                raise ValidationError("plan.confirm 必须为对象")
            unknown_nodes = set(confirm_cfg.keys()) - VALID_CONFIRM_NODES
            if unknown_nodes:
                raise ValidationError(f"plan.confirm 包含未知确认节点：{sorted(unknown_nodes)}")
            for ck, cv in confirm_cfg.items():
                if cv not in VALID_CONFIRM_SWITCH_VALUES:
                    raise ValidationError(f"plan.confirm[{ck}]={cv!r} 非法，应为 开 或 关")
            if confirm_cfg.get("合并主分支") == "关":
                raise ValidationError("plan.confirm.合并主分支 不能为关（第 8 条：合并主分支由人执行）")
        for bfield in ("retro", "prod_verify"):
            if bfield in record and record[bfield] is not None:
                if not isinstance(record[bfield], bool):
                    raise ValidationError(f"plan.{bfield} 必须为布尔值")
        if "review_limit" in record and record["review_limit"] is not None:
            if (
                not isinstance(record["review_limit"], int)
                or isinstance(record["review_limit"], bool)
                or record["review_limit"] < 1
            ):
                raise ValidationError("plan.review_limit 必须为正整数")
        if "redo" in record and record["redo"] is not None:
            if not isinstance(record["redo"], list) or not all(isinstance(x, str) for x in record["redo"]):
                raise ValidationError("plan.redo 必须为阶段 id 字符串列表")

    elif kind == "brief":
        dw = record["done_when"]
        if not isinstance(dw, list) or not dw:
            raise ValidationError("brief.done_when 必须为非空列表")
        wd = record.get("workdir")
        if wd is not None and not isinstance(wd, (str, dict, list)):
            raise ValidationError("brief.workdir 必须为字符串、列表或跨仓映射")
        probs = record.get("problems")
        if probs is not None:
            if not isinstance(probs, list) or not probs or not all(isinstance(p, str) and p.strip() for p in probs):
                raise ValidationError("brief.problems 必须为非空问题 pid 字符串列表")
        if is_fix_batch_unit(stage) and not probs:
            raise ValidationError("修复批次（3.修-B<k>）简报必须包含冻结的问题清单 problems（R4-S2）")

    elif kind == "receipt":
        if "late" in record and record["late"] is not None:
            if not isinstance(record["late"], bool):
                raise ValidationError("receipt.late 必须为布尔值（P-1）")
        status = record["status"]
        checks = record.get("checks")
        if checks is not None:
            if not isinstance(checks, list):
                raise ValidationError("receipt.checks 必须为列表")
            for idx, chk in enumerate(checks):
                if not isinstance(chk, dict):
                    raise ValidationError(f"receipt.checks[{idx}] 必须为对象")
                if set(chk.keys()) - {"id", "ok", "evidence"}:
                    raise ValidationError(f"receipt.checks[{idx}] 包含未知字段")
                if "id" not in chk or "ok" not in chk or "evidence" not in chk:
                    raise ValidationError(f"receipt.checks[{idx}] 缺少 id/ok/evidence")
                if not isinstance(chk["ok"], bool):
                    raise ValidationError(f"receipt.checks[{idx}].ok 必须为布尔值")

        fixes = record.get("fixes")
        if is_fix_batch_unit(stage):
            if not isinstance(fixes, dict) or not fixes:
                raise ValidationError("修复批次（3.修-B<k>）回执必填 fixes（清单里每个问题写 修好/没修好）（5.1/5.3 R4）")
            for pid, fv in fixes.items():
                if not isinstance(pid, str) or not pid.strip() or fv not in VALID_FIX_VALUES:
                    raise ValidationError(
                        f"receipt.fixes[{pid!r}]={fv!r} 非法，修复结果只能是 {sorted(VALID_FIX_VALUES)}"
                    )
            if status == "完成" or (status == "待确认" and record.get("after_confirm") == "完成"):
                if not any(v == "修好" for v in fixes.values()):
                    raise ValidationError("修复批次交完成至少要修好一个问题，一个都没修好请交卡住（reason: 失败）（5.1/5.3 R4）")
        else:
            if fixes is not None:
                raise ValidationError("fixes 字段只能在修复批次（3.修-B<k>）回执中填写")

        if status == "完成":
            if not checks:
                raise ValidationError("status=完成 时必须提供 checks 且全部 ok=true")
            failed = [c["id"] for c in checks if c["ok"] is not True]
            if failed:
                raise ValidationError(
                    f"status=完成 时存在 ok=false 的检查项 {failed}，不能自放行，请改成 status=卡住"
                )
            for forbidden in ("reason", "question", "options", "after_confirm"):
                if record.get(forbidden):
                    raise ValidationError(f"status=完成 时不能填写 {forbidden}")
            if stage == "4":
                if record.get("result") not in {"通过", "有问题"}:
                    raise ValidationError("环境验证（阶段 4）完成回执必须填写 result（通过/有问题）")
            else:
                if record.get("result"):
                    raise ValidationError("result 字段只能在环境验证（阶段 4）填写")

        elif status == "卡住":
            if not record.get("reason"):
                raise ValidationError("status=卡住 时必须填写 reason（卡住/争议/失败）")
            if not (body or "").strip():
                raise ValidationError("status=卡住 时正文必须写明尝试过什么")
            for forbidden in ("question", "options", "after_confirm"):
                if record.get(forbidden):
                    raise ValidationError(f"status=卡住 时不能填写 {forbidden}")

        elif status == "待确认":
            if not record.get("question"):
                raise ValidationError("status=待确认 时必须填写 question")
            opts = record.get("options")
            if not isinstance(opts, list) or not opts or not all(isinstance(o, str) and o for o in opts):
                raise ValidationError("status=待确认 时必须填写非空字符串列表 options")
            if not record.get("after_confirm"):
                raise ValidationError("status=待确认 时必须填写 after_confirm（继续/完成）")
            if record.get("reason"):
                raise ValidationError("status=待确认 时不能填写 reason")
            if record.get("after_confirm") == "完成":
                if not checks:
                    raise ValidationError("status=待确认 且 after_confirm=完成 时必须提供 checks 且全部 ok=true")
                failed = [c["id"] for c in checks if c["ok"] is not True]
                if failed:
                    raise ValidationError(
                        f"status=待确认 且 after_confirm=完成 时存在 ok=false 的检查项 {failed}，不能自放行，请改成 status=卡住"
                    )
                if stage == "4":
                    if record.get("result") not in {"通过", "有问题"}:
                        raise ValidationError("环境验证（阶段 4）交待确认且 after_confirm=完成 时必须填写 result（通过/有问题）")
                else:
                    if record.get("result"):
                        raise ValidationError("result 字段只能在环境验证（阶段 4）填写")

    elif kind == "problem":
        pid = record.get("pid")
        if not is_valid_pid(pid):
            raise ValidationError(
                f"problem.pid={pid!r} 非法：必须匹配 ^[A-Za-z0-9._-]+$，禁止首尾句点、保留字符及 Windows 保留设备名（5.1 rev 1154）"
            )

    elif kind == "ruling":
        if "late" in record and record["late"] is not None:
            if not isinstance(record["late"], bool):
                raise ValidationError("ruling.late 必须为布尔值（P-1）")
        if record["outcome"] == "问题分诊":
            triage = record.get("triage")
            if not isinstance(triage, dict) or not triage:
                raise ValidationError("ruling outcome=问题分诊 时必须提供 triage 映射")
            for pid, tv in triage.items():
                if tv not in VALID_RULING_TRIAGE_VALUES:
                    raise ValidationError(
                        f"ruling.triage[{pid}]={tv!r} 非法，问题分诊只能是 {sorted(VALID_RULING_TRIAGE_VALUES)}"
                    )

    elif kind == "merge":
        if not isinstance(record["unit"], str) or not record["unit"].strip():
            raise ValidationError("merge.unit 必须为非空字符串")
        if attempt is None or attempt < 1:
            raise ValidationError("merge.attempt 必须为正整数")
        if not isinstance(record["pr"], str) or not record["pr"].strip():
            raise ValidationError("merge.pr 必须为非空字符串")

    elif kind == "stopped":
        if not stage or attempt is None or isinstance(attempt, bool) or attempt < 1:
            raise ValidationError("stopped 必须提供非空 stage 和正整数 attempt")
        expected_brief = f"brief:{stage}#{attempt}"
        if record.get("brief") != expected_brief:
            raise ValidationError(f"stopped.brief={record.get('brief')!r} 必须等于 {expected_brief!r}")
        reason = record.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ValidationError("stopped.reason 必须为非空字符串")
        note = record.get("note")
        if note is not None and not isinstance(note, str):
            raise ValidationError("stopped.note 必须为字符串")

    elif kind == "ask":
        opts = record.get("options")
        if opts is not None:
            if not isinstance(opts, list) or not all(isinstance(o, str) and o for o in opts):
                raise ValidationError("ask.options 必须为字符串列表")

    elif kind == "bell":
        if not isinstance(record["to"], str) or not record["to"].strip():
            raise ValidationError("bell.to 必须为非空字符串")
        if not isinstance(record["for"], str) or not record["for"].strip():
            raise ValidationError("bell.for 必须为非空字符串")

    elif kind == "void":
        cid = record["comment"]
        if not isinstance(cid, int) or isinstance(cid, bool) or cid < 1:
            raise ValidationError("void.comment 必须为正整数评论 ID")
        if not isinstance(record["reason"], str) or not record["reason"].strip():
            raise ValidationError("void.reason 必须为非空字符串")

    elif kind == "review":
        if not isinstance(record["round"], int) or isinstance(record["round"], bool) or record["round"] < 1:
            raise ValidationError("review.round 必须为正整数")
        if not isinstance(record["pass"], bool):
            raise ValidationError("review.pass 必须为布尔值")
        if not isinstance(record["blocking"], int) or isinstance(record["blocking"], bool) or record["blocking"] < 0:
            raise ValidationError("review.blocking 必须为非负整数")
        if record["pass"] is True and record["blocking"] > 0:
            raise ValidationError("review.pass 为 true 时 blocking 必须为 0（R5-S1）")

    elif kind == "intake":
        if not isinstance(record["repos"], list) or not record["repos"]:
            raise ValidationError("intake.repos 必须为非空列表")

    role_err = check_record_role_authorization(record)
    if role_err:
        raise ValidationError(role_err)

    _check_auto_close_keywords(record, body)
    return record


def validate_confirm_against_ask(record: dict[str, Any], target_ask: dict[str, Any] | None) -> None:
    """5.1 confirm validation:
    - decision（同意 / 拒绝）：ask 没有 options 时必填
    - choice：ask 有 options 时必填，且必须是其中一项
    - by=偏好 时固定为 decision=同意
    """
    if record.get("by") == "偏好":
        if record.get("decision") != "同意" or record.get("choice"):
            raise ValidationError("by=偏好 时固定为 decision=同意")
        return
    if target_ask is None:
        return
    opts = target_ask.get("options") or []
    if opts:
        choice = record.get("choice")
        if not choice:
            raise ValidationError(f"ask({target_ask['key']}) 有 options={opts}，confirm 必须填写 choice")
        if choice not in opts:
            raise ValidationError(f"confirm.choice={choice!r} 不在 ask({target_ask['key']}) 的 options={opts} 中")
        if record.get("decision"):
            raise ValidationError(f"ask({target_ask['key']}) 有 options，confirm 应填 choice 而非 decision")
    else:
        decision = record.get("decision")
        if decision not in {"同意", "拒绝"}:
            raise ValidationError(f"ask({target_ask['key']}) 没有 options，confirm 必须填写 decision（同意/拒绝）")
        if record.get("choice"):
            raise ValidationError(f"ask({target_ask['key']}) 没有 options，confirm 应填 decision 而非 choice")


def validate_receipt_against_context(
    record: dict[str, Any],
    brief: dict[str, Any] | None,
    pending_problems: list[dict[str, Any]],
    *,
    latest_review: dict[str, Any] | None = None,
    review_limit_hit: bool = False,
) -> None:
    """5.1 & 5.3 contextual checks on receipt:
    - checks 必须覆盖简报里的全部完成判定，缺一条就拒绝。
    - 阶段 4 交“完成”且 result=有问题 时，至少要有一个待处理的问题记录（待修、有争议或改设计）。
    - 修复批次回执 fixes 必须覆盖简报 problems 清单中的全部问题（R4-S2）。
    - 这次 attempt 最新一轮评审还有阻塞项（或已达评审上限未通过）时，拒收“完成”（R4-N5）。
    """
    if brief is not None:
        dw = brief.get("done_when") or []
        expected_ids: list[str] = []
        for idx, item in enumerate(dw):
            if isinstance(item, dict) and item.get("id"):
                expected_ids.append(str(item["id"]))
            else:
                expected_ids.append(f"C{idx + 1}")
        if expected_ids:
            checks = record.get("checks") or []
            present = {c["id"] for c in checks if isinstance(c, dict) and "id" in c}
            missing = [cid for cid in expected_ids if cid not in present]
            if missing:
                raise ValidationError(f"receipt.checks 缺少简报完成判定：{missing}（简报要求 {expected_ids}）")

        if is_fix_batch_unit(record.get("stage") or ""):
            batch_probs = brief.get("problems") or []
            if batch_probs:
                fixes = record.get("fixes") or {}
                missing_pids = [p for p in batch_probs if p not in fixes]
                extra_pids = [p for p in fixes if p not in batch_probs]
                if missing_pids:
                    raise ValidationError(f"修复批次 receipt.fixes 缺少本批清单中的问题：{missing_pids}（清单：{batch_probs}）")
                if extra_pids:
                    raise ValidationError(f"修复批次 receipt.fixes 包含不在本批清单中的问题：{extra_pids}（清单：{batch_probs}）")

    is_completing = record.get("status") == "完成" or (
        record.get("status") == "待确认" and record.get("after_confirm") == "完成"
    )
    if review_limit_hit and record.get("status") in {"完成", "待确认"}:
        raise ValidationError(
            f"本次 attempt 评审已达或超过上限，拒收 status={record.get('status')!r} 回执，仅允许提交 status='卡住'（R5-R3/P-6）"
        )
    if is_completing:
        if latest_review is not None:
            if int(latest_review.get("blocking", 0)) > 0 or not latest_review.get("pass"):
                raise ValidationError(
                    f"本次 attempt 最新一轮评审（r{latest_review.get('round')}）仍有阻塞项或未通过，拒收「完成」回执（5.1/5.3 R4-N5）"
                )

    if record.get("stage") == "4" and is_completing:
        if record.get("result") == "有问题" and not pending_problems:
            raise ValidationError("阶段 4 交完成（含待确认 after_confirm=完成）且 result=有问题 时，至少要有一个待处理的问题记录（待修、有争议或改设计）")
        if record.get("result") == "通过" and pending_problems:
            pids = [
                (p.pid if hasattr(p, "pid") else str(p.get("pid", "?")))
                for p in pending_problems
            ]
            raise ValidationError(
                f"阶段 4 有效问题台账中仍有未结待处理问题 {pids}，拒收 result=通过（R5-R4）"
            )


# ---------------------------------------------------------------------------
# Comment encoding / decoding
# ---------------------------------------------------------------------------

def render_record_comment(issue_title: str, record: dict[str, Any], body: str) -> str:
    kind = record["kind"]
    kind_cn = KIND_LABELS.get(kind, kind)
    stage = record.get("stage") or ""
    suffix_parts: list[str] = []
    if stage:
        suffix_parts.append(stage)
    if kind == "receipt":
        st = record["status"]
        if st == "卡住" and record.get("reason"):
            st = f"卡住（{record['reason']}）"
        elif st == "完成" and record.get("result"):
            st = f"完成（{record['result']}）"
        suffix_parts.append(st)
    elif kind == "ruling":
        suffix_parts.append(record["outcome"])
    elif kind == "ask":
        suffix_parts.append(record["topic"])
    elif kind == "run":
        suffix_parts.append("开工" if record["state"] == "on" else "停")
    elif kind == "close":
        suffix_parts.append(record["result"])
    elif kind == "patrol":
        suffix_parts.append(record["finding"])
    elif kind == "problem":
        suffix_parts.append(f"{record['pid']} {record['triage']}/{record['state']}")
    elif kind == "bell":
        suffix_parts.append(f"敲 {record['to']}")
    elif kind == "merge":
        suffix_parts.append(f"失败（{record['reason']}）")
    elif kind == "stopped":
        suffix_parts.append(record["brief"])
    elif kind == "void":
        suffix_parts.append(f"作废评论 #{record['comment']}")
    elif kind == "confirm":
        label = record.get("choice") or record.get("decision") or ""
        if label:
            suffix_parts.append(label)

    head = f"**【Loop】{kind_cn} · {issue_title}"
    if suffix_parts:
        head += " · " + " · ".join(suffix_parts)
    head += "**"

    payload_json = json.dumps(record, ensure_ascii=False, separators=(",", ":")).replace("-->", r"--\u003e")
    parts = [head]
    if body.strip():
        parts.append(body.strip())
    parts.append(f"<!-- loop:v1\n{payload_json}\n-->")
    return "\n\n".join(parts)


def parse_comment_record(comment: dict[str, Any]) -> dict[str, Any] | CorruptedRecord | None:
    """Extract loop:v1 JSON from a comment.
    Returns None if not a loop comment, CorruptedRecord if malformed."""
    body = comment.get("body", "")
    m = LOOP_BLOCK_RE.search(body)
    if not m:
        return None
    raw_json = m.group(1).strip()
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        return CorruptedRecord(
            comment_id=comment.get("id", -1),
            url=comment.get("url", ""),
            error=f"invalid JSON in loop:v1 block: {exc}",
        )
    if not isinstance(data, dict) or data.get("v") != 1 or not data.get("kind") or not data.get("key"):
        return CorruptedRecord(
            comment_id=comment.get("id", -1),
            url=comment.get("url", ""),
            error="loop:v1 payload missing required v/kind/key",
        )
    return data


def evaluate_void_chain(
    void_pairs: Sequence[tuple[int, int]],
) -> tuple[set[int], dict[int, int]]:
    """Evaluate a collection of `(void_comment_id, target_comment_id)` edges in reverse chronological order.

    Single-pass scan from newest `v_cid` to oldest:
    - If `v_cid` is already in `active_voided`, this void was itself voided by a newer active void -> skip.
    - Self-referential edges (`target_cid == v_cid`) are ignored.
    - Otherwise mark `target_cid` voided and keep its earliest active `v_cid` in `voided_at_cid`
      for `voided_corrupted` historical replay.
    """
    active_voided: set[int] = set()
    voided_at_cid: dict[int, int] = {}
    for v_cid, target_cid in sorted(void_pairs, key=lambda pair: pair[0], reverse=True):
        if v_cid in active_voided:
            continue
        if target_cid == v_cid:
            continue
        active_voided.add(target_cid)
        prev = voided_at_cid.get(target_cid)
        if prev is None or v_cid < prev:
            voided_at_cid[target_cid] = v_cid
    return active_voided, voided_at_cid
