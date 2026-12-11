"""Core loop:v1 record schema constants, helpers, comment codec, and void-chain evaluation."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .paths import (
    _is_windows_reserved_name,
    is_delivery_substage,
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
            "follow_interval_minutes",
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
            "delivery_pr",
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
        "optional": {"items", "cursor", "commitment", "priority", "msg_id", "interval_minutes"},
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
        "optional": {"note", "host_verified"},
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
    ("follow", "priority"): {"normal", "high"},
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
LOOP_BLOCK_OPEN_RE = re.compile(r"<!--\s*loop:v1\b")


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


def expected_done_when_ids(brief: dict[str, Any] | None) -> list[str]:
    """Derive canonical `done_when` check IDs (`item.id` or `C1..Cn`) from a brief record."""
    if brief is None:
        return []
    dw = brief.get("done_when") or []
    ids: list[str] = []
    for idx, item in enumerate(dw):
        if isinstance(item, dict) and item.get("id"):
            ids.append(str(item["id"]))
        else:
            ids.append(f"C{idx + 1}")
    return ids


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
    if not isinstance(body, str):
        return None
    m = LOOP_BLOCK_RE.search(body)
    if not m:
        if LOOP_BLOCK_OPEN_RE.search(body):
            return CorruptedRecord(
                comment_id=comment.get("id", -1),
                url=comment.get("url", ""),
                error="unclosed loop:v1 block (missing closing -->)",
            )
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
