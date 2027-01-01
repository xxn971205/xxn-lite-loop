"""Core loop:v1 record schema constants, helpers, comment codec, and void-chain evaluation."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from .forge import is_valid_git_branch_name
from .paths import (
    _is_windows_reserved_name,
    is_delivery_substage,
    is_merge_unit,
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
MERGE_ASK_KEY_RE = re.compile(
    r"^ask:合并进基线:(?:p\d+:b\d+:)?(.+#\d+):([0-9a-fA-F]{8}):([0-9a-fA-F]{8})$"
)
MERGE_AUTO_CONFIRM_KEY_RE = re.compile(
    r"^confirm:自动:合并进基线:(?:b\d+:)?(.+#\d+):([0-9a-fA-F]{8}):([0-9a-fA-F]{8})$"
)
MAINLINE_ASK_KEY_RE = re.compile(
    r"^ask:合并主分支:(?:(5#\d+)(?::p(\d+):r([1-9]\d*))?|mainline:p(\d+):r([1-9]\d*))$"
)
_MAINLINE_TARGET_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")


def is_valid_mainline_targets(targets: Any) -> bool:
    """Validate mainline ask/confirm `targets` snapshot: non-empty `{repo: {base_branch, head}}`."""
    if not isinstance(targets, dict) or not targets:
        return False
    for repo, target in targets.items():
        if not isinstance(repo, str) or not repo.strip() or not isinstance(target, dict):
            return False
        if set(target.keys()) != {"base_branch", "head"}:
            return False
        base_branch = target.get("base_branch")
        head = target.get("head")
        if not isinstance(base_branch, str) or not base_branch.strip():
            return False
        if not isinstance(head, str) or not _MAINLINE_TARGET_SHA40_RE.fullmatch(head):
            return False
    return True


def pr_token(pr_id: str) -> str:
    """R5-R6: 8-char SHA-256 token for PR identifier."""
    return hashlib.sha256(str(pr_id).encode("utf-8")).hexdigest()[:8]


VALID_CLAIM_MODES = {"worktree", "light"}
CLAIM_KEY_RE = re.compile(r"^claim:(.+)#([1-9]\d*):([1-9]\d*)$")
PID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
REVIEW_BLOCKING_ANCHOR_RE = re.compile(
    r"^(?:[A-Z][A-Z0-9_]*-[1-9]\d*|C[1-9]\d*|I[1-9]\d*|高危面#[1-9]\d*)$"
)
VALID_REVIEW_TRIGGER_SURFACES: frozenset[str] = frozenset(
    {"public_cli_or_api", "external_untrusted_payload", "normal_repo_workflow"}
)
VALID_REVIEW_SCOPE_ORIGINS: frozenset[str] = frozenset(
    {"r1_initial", "r1_unfixed", "r1_fix_regression", "normal_entry_contract_miss"}
)
RESTRICTED_REVIEW_SCOPE_ORIGINS: frozenset[str] = frozenset(
    {"r1_unfixed", "r1_fix_regression", "normal_entry_contract_miss"}
)
_REVIEW_BLOCKING_ITEM_REQUIRED_KEYS: frozenset[str] = frozenset(
    {"anchor", "trigger_surface", "scope_origin"}
)
_REVIEW_BLOCKING_ITEM_ALLOWED_KEYS: frozenset[str] = frozenset(
    {"anchor", "trigger_surface", "scope_origin", "summary"}
)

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
            "mainline_merge",
            "repo_tracks",
        },
    },
    "run": {
        "required": {"state"},
        "optional": set(),
    },
    "brief": {
        "required": {"title", "session", "done_when"},
        "optional": {"workdir", "problems", "branch", "repos", "repo", "follow_mode", "verification"},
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
            "mainline_conflict",
            "conflict_repo",
            "conflict_files",
        },
    },
    "review": {
        "required": {"round", "pass", "blocking"},
        "optional": {"blocking_items"},
    },
    "problem": {
        "required": {"pid", "triage", "state", "baseline"},
        "optional": {"repro", "smoke_repro", "repo"},
    },
    "ruling": {
        "required": {"outcome", "instructions"},
        "optional": {"triage", "recommendation", "late"},
    },
    "ask": {
        "required": {"topic"},
        "optional": {"options", "recommendation", "pr", "head", "targets", "repo"},
    },
    "confirm": {
        "required": set(),
        "optional": {"decision", "choice", "answer", "pr", "head", "reset", "delegate_merge", "targets"},
    },
    "follow": {
        "required": {"action", "group"},
        "optional": {"items", "cursor", "commitment", "priority", "msg_id", "interval_minutes", "mode"},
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
    "claim": {
        "required": {"brief", "mode", "repo", "seq"},
        "optional": {"parent_claim"},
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
    ("follow", "mode"): {"native", "external"},
    ("brief", "follow_mode"): {"native", "external"},
    ("follow", "priority"): {"normal", "high"},
    ("patrol", "finding"): {"失联", "上下文过长", "轮数过多", "偏离", "对账不符"},
    ("merge", "reason"): VALID_MERGE_REASONS,
    ("close", "result"): {"完成", "暂停", "放弃"},
    ("claim", "mode"): VALID_CLAIM_MODES,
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
    "claim": "认领",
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
    elif kind == "claim":
        mode_lbl = record.get("mode") or ""
        repo_lbl = record.get("repo") or ""
        if mode_lbl and repo_lbl:
            suffix_parts.append(f"{mode_lbl} · {repo_lbl}")
        elif mode_lbl or repo_lbl:
            suffix_parts.append(mode_lbl or repo_lbl)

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


def _clone_json(value: Any) -> Any:
    if type(value) is dict:
        return {k: _clone_json(v) for k, v in value.items()}
    if type(value) is list:
        return [_clone_json(v) for v in value]
    return value


def parse_comment_record(comment: dict[str, Any]) -> dict[str, Any] | CorruptedRecord | None:
    """Return an independently mutable loop record, an error, or None."""
    return _clone_json(parse_comment_record_readonly(comment))


def parse_comment_record_readonly(comment: dict[str, Any]) -> dict[str, Any] | CorruptedRecord | None:
    """Borrow cached JSON for inspection only. Clone before exposing any mutable part."""
    body = comment.get("body", "")
    if not isinstance(body, str):
        return None
    parsed = _parse_comment_body(body)
    if isinstance(parsed, str):
        return CorruptedRecord(comment_id=comment.get("id", -1), url=comment.get("url", ""), error=parsed)
    return parsed


@lru_cache(maxsize=4096)
def _parse_comment_body(body: str) -> dict[str, Any] | str | None:
    """Cache only body-derived data or error text, never the comment identity."""
    m = LOOP_BLOCK_RE.search(body)
    if not m:
        if LOOP_BLOCK_OPEN_RE.search(body):
            return "unclosed loop:v1 block (missing closing -->)"
        return None
    raw_json = m.group(1).strip()
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        return f"invalid JSON in loop:v1 block: {exc}"
    v_val = data.get("v") if isinstance(data, dict) else None
    kind_val = data.get("kind") if isinstance(data, dict) else None
    key_val = data.get("key") if isinstance(data, dict) else None
    if (
        not isinstance(data, dict)
        or type(v_val) is not int
        or v_val != 1
        or not isinstance(kind_val, str)
        or not kind_val.strip()
        or not isinstance(key_val, str)
        or not key_val.strip()
    ):
        return "loop:v1 payload missing required v/kind/key"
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


_UNIT_ROLES_WITH_BRIEF_REFS = {"阶段", "修复", "裁决", "跟进", "复盘"}
_INVALID_UNIT_CHARS_RE = re.compile(r'[/+\\*?"<>|]')
_FQ_REF_RE = re.compile(r"^[^\s:#]+#\d+:.+$", re.DOTALL)
_KEY_ATTEMPT_RE = re.compile(r"^(?:brief|receipt|ruling|review):(.+)#(\d+)(?:-r\d+)?$")


def _normalize_issue_ref_simple(ref: str) -> str:
    text = re.sub(r"\s+", "", ref.strip()).lower()
    if "#" in text:
        repo, _, num = text.rpartition("#")
        if repo and num.isdecimal():
            return f"{repo}#{int(num)}"
    return text


def _is_strict_int(val: Any) -> bool:
    return type(val) is int


def _is_str_list(val: Any) -> bool:
    return isinstance(val, list) and all(isinstance(x, str) for x in val)


def validate_review_blocking_items(
    blocking_items: Any,
    *,
    blocking: int,
    round_num: int,
    carry_over_rework: bool = False,
    require_when_blocking: bool = True,
) -> str | None:
    """Validate structured 3-element `review.blocking_items` and scope-origin lock."""
    if not _is_strict_int(blocking) or blocking < 0:
        return f"review.blocking 必须为非负整数，收到 {blocking!r}"
    if not _is_strict_int(round_num) or round_num < 1:
        return f"review.round 必须为正整数，收到 {round_num!r}"
    if blocking_items is None:
        if blocking > 0 and require_when_blocking:
            return (
                f"review.blocking={blocking} 时必须提供 blocking_items 列表"
                "（每项须含 anchor、trigger_surface、scope_origin）"
            )
        return None
    if not isinstance(blocking_items, list):
        return f"review.blocking_items 必须为列表，收到 {type(blocking_items).__name__}"
    if blocking == 0:
        if blocking_items:
            return f"review.blocking=0 时 blocking_items 必须为空列表 []，收到 {len(blocking_items)} 项"
        return None
    if len(blocking_items) != blocking:
        return f"review.blocking_items 长度（{len(blocking_items)}）必须等于 blocking（{blocking}）"

    restricted = round_num >= 2 or bool(carry_over_rework)
    for idx, item in enumerate(blocking_items):
        if not isinstance(item, dict):
            return f"review.blocking_items[{idx}] 必须为对象"
        unknown = set(item.keys()) - _REVIEW_BLOCKING_ITEM_ALLOWED_KEYS
        if unknown:
            return f"review.blocking_items[{idx}] 包含未知字段：{sorted(unknown)}"
        missing = _REVIEW_BLOCKING_ITEM_REQUIRED_KEYS - set(item.keys())
        if missing:
            return f"review.blocking_items[{idx}] 缺少必填字段：{sorted(missing)}"

        anchor = item.get("anchor")
        if (
            not isinstance(anchor, str)
            or "\n" in anchor
            or "\r" in anchor
            or not REVIEW_BLOCKING_ANCHOR_RE.fullmatch(anchor)
        ):
            return (
                f"review.blocking_items[{idx}].anchor={anchor!r} 非法，"
                "须绑定合法契约或高危面标识（如 AC-1、TE-2、SEC-1、ARCH_BOUNDARY-2、C1、HR-6、高危面#6、I9，编号为正整数）"
            )

        trigger_surface = item.get("trigger_surface")
        if not isinstance(trigger_surface, str) or trigger_surface not in VALID_REVIEW_TRIGGER_SURFACES:
            return (
                f"review.blocking_items[{idx}].trigger_surface={trigger_surface!r} 非法，"
                f"仅允许 {sorted(VALID_REVIEW_TRIGGER_SURFACES)}（排除面禁入 blocking）"
            )

        scope_origin = item.get("scope_origin")
        if not isinstance(scope_origin, str) or scope_origin not in VALID_REVIEW_SCOPE_ORIGINS:
            return (
                f"review.blocking_items[{idx}].scope_origin={scope_origin!r} 非法，"
                f"允许值：{sorted(VALID_REVIEW_SCOPE_ORIGINS)}"
            )
        if restricted and scope_origin not in RESTRICTED_REVIEW_SCOPE_ORIGINS:
            lock_reason = "round>=2" if round_num >= 2 else "沿用原分支返工（attempt>=2）"
            return (
                f"review.blocking_items[{idx}].scope_origin={scope_origin!r} "
                f"在{lock_reason}限域锁下被禁止，仅允许 {sorted(RESTRICTED_REVIEW_SCOPE_ORIGINS)}"
            )

        if "summary" in item:
            summary = item["summary"]
            if not isinstance(summary, str) or not summary.strip() or "\n" in summary or "\r" in summary:
                return f"review.blocking_items[{idx}].summary 必须为非空单行字符串，收到 {summary!r}"
    return None


def validate_repair_fields(record: Mapping[str, Any]) -> str | None:
    kind = record.get("kind")
    if kind in ("brief", "problem", "ask") and "repo" in record:
        if not isinstance(record["repo"], str) or not record["repo"].strip():
            return f"{kind}.repo 必须为非空字符串"
    if kind == "problem" and "smoke_repro" in record and not isinstance(record["smoke_repro"], str):
        return "problem.smoke_repro 必须为字符串"
    if kind != "receipt" or not any(k in record for k in ("mainline_conflict", "conflict_repo", "conflict_files")):
        return None
    if record.get("stage") not in ("4", "5"):
        return "仅阶段 4/5 回执允许填写 mainline_conflict、conflict_repo 或 conflict_files"
    if "mainline_conflict" in record and not isinstance(record["mainline_conflict"], bool):
        return "receipt.mainline_conflict 必须为布尔值"
    if record.get("stage") == "5" and record.get("mainline_conflict") is True:
        if record.get("status") != "卡住" or record.get("reason") != "卡住":
            return "阶段 5 声明 mainline_conflict 必须同时填写 status=卡住 和 reason=卡住"
    if "conflict_repo" in record and not isinstance(record["conflict_repo"], str):
        return "receipt.conflict_repo 必须为字符串"
    if "conflict_files" in record and not _is_str_list(record["conflict_files"]):
        return "receipt.conflict_files 必须为字符串列表"
    return None


def plan_tracks_error(bindings: Any, *, snapshot: bool = False) -> str | None:
    if not isinstance(bindings, dict):
        return "plan.repo_tracks 必须为按参与仓绑定的对象"
    fields = {"track", "base_branch", "test_branch", "release_branch"}
    seen: set[str] = set()
    for repo, binding in bindings.items():
        path = f"plan.repo_tracks[{repo!r}]"
        if not isinstance(repo, str) or not repo.strip() or not isinstance(binding, dict):
            return f"{path} 必须使用非空仓库名和轨道绑定对象"
        if repo != repo.strip() or repo.casefold() in seen:
            return f"{path} 仓库名不能含首尾空白或忽略大小写后重复"
        seen.add(repo.casefold())
        if unknown := binding.keys() - fields:
            return f"{path} 包含未知字段 {unknown}"
        if snapshot and binding.keys() != fields:
            return f"{path} 缺少完整轨道快照"
        for key, value in binding.items():
            if key == "track":
                if not isinstance(value, str) or not value.strip():
                    return f"{path}.track 必须为非空字符串"
            elif key == "test_branch" and value is None:
                continue
            elif not is_valid_git_branch_name(value) or value.lower().startswith(("loop/", "loopwork/")):
                return f"{path}.{key} 必须为非保留的确定分支名"
        test = binding.get("test_branch")
        if test and test in (binding.get("base_branch"), binding.get("release_branch")):
            return f"{path}.test_branch 不能与 base_branch 或 release_branch 同名"
    return None


def validate_record_core_schema(record: Mapping[str, Any], *, strict: bool = False) -> str | None:
    """Validate structural load-bearing fields and types without raising on any JSON input.

    - Fold path (`strict=False`): rejects type errors and structurally broken fields without misclassifying
      legacy records missing historical fields (`plan.stages[*].task/done_when`, `brief.done_when`).
    - Adopt path (`strict=True`): additionally enforces required fields and enum values.
    """
    if not isinstance(record, Mapping):
        return "记录载荷必须为对象"
    kind = record.get("kind")
    if not isinstance(kind, str) or kind not in KIND_SCHEMAS:
        return f"未知的记录类型 kind={kind!r}"
    if kind == "ledger":
        return None
    key = record.get("key")
    if not isinstance(key, str) or not key.strip():
        return "缺少合法公共字段 key"
    by = record.get("by")
    if not isinstance(by, str) or by not in VALID_BY:
        return f"非法的公共字段 by={by!r}"
    stage = record.get("stage", "")
    if stage is not None and not isinstance(stage, str):
        return f"stage 必须为字符串，收到 {stage!r}"
    if isinstance(stage, str) and stage:
        if _INVALID_UNIT_CHARS_RE.search(stage) or (":" in stage and not stage.startswith("裁决:")):
            return f"非法的逻辑单元 ID stage={stage!r}"
    attempt = record.get("attempt")
    if attempt is not None and (not _is_strict_int(attempt) or attempt < 0):
        return f"attempt 必须为非负整数，收到 {attempt!r}"
    refs = record.get("refs")
    if refs is not None and not _is_str_list(refs):
        return "refs 必须为字符串列表"

    if error := validate_repair_fields(record):
        return error

    if kind == "intake":
        repos = record.get("repos")
        if repos is not None and not _is_str_list(repos):
            return "intake.repos 必须为字符串列表"
        if strict and (not _is_str_list(repos) or not repos or not all(r.strip() for r in repos)):
            return "intake 缺少非空字符串列表 repos"
    elif kind == "run":
        st_val = record.get("state")
        if not isinstance(st_val, str):
            return f"run.state 必须为字符串，收到 {st_val!r}"
    elif kind == "plan":
        if error := plan_tracks_error(record.get("repo_tracks", {}), snapshot=True):
            return error
        if not _is_strict_int(record.get("version")):
            return f"plan.version 必须为整数，收到 {record.get('version')!r}"
        stages = record.get("stages")
        if not isinstance(stages, list) or not stages:
            return "plan.stages 必须为非空列表"
        seen_sids: set[str] = set()
        for idx, st in enumerate(stages):
            if not isinstance(st, dict):
                return f"plan.stages[{idx}] 必须为对象"
            sid = st.get("id")
            if not isinstance(sid, str) or not sid or not is_valid_stage_id(sid):
                return f"plan.stages[{idx}].id 非法：{sid!r}"
            if sid in seen_sids:
                return f"plan.stages 包含重复阶段 id={sid!r}"
            seen_sids.add(sid)
            if "full_retest" in st and (st.get("id") != "4" or type(st["full_retest"]) is not bool):
                return "full_retest 仅允许阶段 4 的布尔值"
            if "done_when" in st and st["done_when"] is not None and not isinstance(st["done_when"], list):
                return f"plan.stages[{idx}].done_when 必须为列表"
            if "name" in st and st["name"] is not None and not isinstance(st["name"], str):
                return f"plan.stages[{idx}].name 必须为字符串"
            if "task" in st and st["task"] is not None and not isinstance(st["task"], str):
                return f"plan.stages[{idx}].task 必须为字符串"
            if strict:
                if not isinstance(st.get("name"), str) or not st["name"].strip():
                    return f"plan.stages[{idx}] 缺少非空字符串 name"
                if not isinstance(st.get("task"), str) or not st["task"].strip():
                    return f"plan.stages[{idx}] 缺少非空字符串 task"
                if not isinstance(st.get("done_when"), list):
                    return f"plan.stages[{idx}] 缺少列表 done_when"
        if "gates" in record and not isinstance(record["gates"], dict):
            return "plan.gates 必须为对象"
        confirm_val = record.get("confirm")
        if confirm_val is not None and not isinstance(confirm_val, dict):
            return "plan.confirm 必须为对象"
        rl = record.get("review_limit")
        if rl is not None and (not _is_strict_int(rl) or rl < 1):
            return f"plan.review_limit 必须为正整数，收到 {rl!r}"
        redo = record.get("redo")
        if redo is not None and not _is_str_list(redo):
            return "plan.redo 必须为字符串列表"
        tier = record.get("tier")
        if tier is not None:
            if not isinstance(tier, str):
                return f"plan.tier 必须为字符串，收到 {tier!r}"
            if strict and tier not in ENUM_RULES[("plan", "tier")]:
                return f"plan.tier 非法：{tier!r}"
        if "mainline_merge" in record and type(record["mainline_merge"]) is not bool:
            return f"plan.mainline_merge 必须为布尔值，收到 {record['mainline_merge']!r}"
    elif kind == "design":
        if not _is_strict_int(record.get("version")):
            return f"design.version 必须为整数，收到 {record.get('version')!r}"
        if not isinstance(record.get("hash"), str) or not record["hash"]:
            return "design.hash 必须为非空字符串"
        if "missing" in record and record["missing"] is not None and not isinstance(record["missing"], list):
            return "design.missing 必须为列表"
    elif kind == "brief":
        sess = record.get("session")
        if sess is not None and not isinstance(sess, str):
            return f"brief.session 必须为字符串，收到 {sess!r}"
        if strict and (not isinstance(sess, str) or sess not in ENUM_RULES[("brief", "session")]):
            return f"brief 缺少合法必填字段 session={sess!r}"
        probs = record.get("problems")
        if probs is not None and not _is_str_list(probs):
            return "brief.problems 必须为字符串列表"
        if "repos" in record:
            b_repos = record["repos"]
            if not _is_str_list(b_repos) or not b_repos or not all(r.strip() for r in b_repos):
                return "brief.repos 必须为非空字符串列表"
        if "verification" in record:
            snapshot = record["verification"]
            if (not isinstance(snapshot, dict) or not _is_str_list(snapshot.get("ids"))
                    or not snapshot["ids"] or len(snapshot["ids"]) != len(set(snapshot["ids"]))
                    or (record.get("stage") == "4") != ("merges" in snapshot)
                    or not isinstance(snapshot.get("merges", []), list)
                    or any(not isinstance(m, dict) or any(not isinstance(m.get(k), str)
                                                         for k in ("unit", "repo", "sha", "receipt"))
                           for m in snapshot.get("merges", []))):
                return "brief.verification 必须包含有效的测试期望与合入清单"
        dw = record.get("done_when")
        if dw is not None and not isinstance(dw, (list, str)):
            return "brief.done_when 必须为列表或字符串"
        if strict and not isinstance(dw, list):
            return "brief 缺少列表字段 done_when"
    elif kind == "receipt":
        r_status = record.get("status")
        if not isinstance(r_status, str) or not r_status.strip():
            return "receipt 缺少必填字段 status"
        if strict and r_status not in ENUM_RULES[("receipt", "status")]:
            return f"receipt.status 非法：{r_status!r}"
        for opt_s in ("reason", "result", "after_confirm"):
            ov = record.get(opt_s)
            if ov is not None:
                if not isinstance(ov, str):
                    return f"receipt.{opt_s} 必须为字符串"
                if strict and ov not in ENUM_RULES[("receipt", opt_s)]:
                    return f"receipt.{opt_s} 非法：{ov!r}"
        checks = record.get("checks")
        if checks is not None:
            if not isinstance(checks, list):
                return "receipt.checks 必须为列表"
            for idx, item in enumerate(checks):
                if isinstance(item, dict) and "id" in item:
                    cid_val = item["id"]
                    if not (isinstance(cid_val, str) or _is_strict_int(cid_val)):
                        return f"receipt.checks[{idx}].id 必须为字符串或整数"
        fixes = record.get("fixes")
        if fixes is not None and not isinstance(fixes, dict):
            return "receipt.fixes 必须为对象"
    elif kind == "review":
        if (
            not _is_strict_int(record.get("round"))
            or not isinstance(record.get("pass"), bool)
            or not _is_strict_int(record.get("blocking"))
        ):
            return "review 必填字段 round/pass/blocking 缺失或类型非法"
        if "blocking_items" in record:
            if record["blocking_items"] is None:
                return "review.blocking_items 必须为列表，收到 None"
            bi_err = validate_review_blocking_items(
                record["blocking_items"],
                blocking=record["blocking"],
                round_num=record["round"],
                carry_over_rework=False,
                require_when_blocking=False,
            )
            if bi_err:
                return bi_err
    elif kind == "problem":
        if not is_valid_pid(record.get("pid")):
            return f"problem.pid 非法：{record.get('pid')!r}"
        triage = record.get("triage")
        if not isinstance(triage, str):
            return f"problem.triage 必须为字符串，收到 {triage!r}"
        p_state = record.get("state")
        if not isinstance(p_state, str):
            return f"problem.state 必须为字符串，收到 {p_state!r}"
        if not isinstance(record.get("baseline"), str) or not record["baseline"]:
            return "problem.baseline 必须为非空字符串"
    elif kind == "ruling":
        outcome = record.get("outcome")
        if not isinstance(outcome, str) or not outcome.strip():
            return f"ruling 缺少必填字段 outcome={outcome!r}"
        if strict and outcome not in ENUM_RULES[("ruling", "outcome")]:
            return f"ruling.outcome 非法：{outcome!r}"
        triage = record.get("triage")
        if triage is not None and not isinstance(triage, dict):
            return "ruling.triage 必须为对象"
    elif kind == "ask":
        topic = record.get("topic")
        if topic is not None and not isinstance(topic, str):
            return "ask.topic 必须为字符串"
        if strict and (not isinstance(topic, str) or not topic.strip()):
            return "ask 缺少非空字符串 topic"
        options = record.get("options")
        if options is not None and not isinstance(options, list):
            return "ask.options 必须为列表"
    elif kind == "follow":
        f_act = record.get("action")
        if f_act is not None and not isinstance(f_act, str):
            return f"follow.action 必须为字符串，收到 {f_act!r}"
        f_group = record.get("group")
        if f_group is not None and not isinstance(f_group, str):
            return f"follow.group 必须为字符串，收到 {f_group!r}"
        f_prio = record.get("priority")
        if f_prio is not None and not isinstance(f_prio, str):
            return f"follow.priority 必须为字符串，收到 {f_prio!r}"
        if strict and (not isinstance(f_group, str) or not f_group.strip()):
            return "follow 缺少非空字符串 group"
    elif kind == "patrol":
        finding = record.get("finding")
        if not isinstance(finding, str) or not finding.strip():
            return f"patrol 缺少必填字段 finding={finding!r}"
        if strict and finding not in ENUM_RULES[("patrol", "finding")]:
            return f"patrol.finding 非法：{finding!r}"
        target = record.get("target")
        if target is not None and not isinstance(target, str):
            return "patrol.target 必须为字符串"
    elif kind == "merge":
        for opt_s in ("unit", "reason", "pr"):
            ov = record.get(opt_s)
            if ov is not None and not isinstance(ov, str):
                return f"merge.{opt_s} 必须为字符串"
        if strict:
            if not isinstance(record.get("unit"), str) or not record["unit"].strip():
                return "merge 缺少必填字段 unit"
            m_reason = record.get("reason")
            if not isinstance(m_reason, str) or m_reason not in ENUM_RULES[("merge", "reason")]:
                return f"merge 缺少合法必填字段 reason={m_reason!r}"
    elif kind == "close":
        c_res = record.get("result")
        if not isinstance(c_res, str) or not c_res.strip():
            return "close 缺少必填字段 result"
        if strict and c_res not in ENUM_RULES[("close", "result")]:
            return f"close.result 非法：{c_res!r}"
    elif kind == "void":
        if not _is_strict_int(record.get("comment")):
            return f"void.comment 必须为整数，收到 {record.get('comment')!r}"
    elif kind == "stopped":
        if not isinstance(record.get("brief"), str) or not record["brief"].strip():
            return "stopped.brief 必须为非空字符串"
        s_reason = record.get("reason")
        if s_reason is not None and not isinstance(s_reason, str):
            return "stopped.reason 必须为字符串"
        if strict and (not isinstance(s_reason, str) or not s_reason.strip()):
            return "stopped.reason 必须为非空字符串"
        if "host_verified" in record and record["host_verified"] is not False:
            return f"stopped.host_verified 只能为 False，收到 {record['host_verified']!r}"
    elif kind == "bell":
        if not isinstance(record.get("for"), str) or not record["for"].strip():
            return "bell.for 必须为非空字符串"
    elif kind == "claim":
        if "gen" in record:
            return "claim 已移除废弃字段 gen"
        m_ck = CLAIM_KEY_RE.fullmatch(key)
        if not m_ck:
            return f"claim.key 格式非法：{key!r}（应为 claim:<单元>#<尝试>:<序号>）"
        c_unit, c_att_s, c_seq_s = m_ck.groups()
        c_att, c_seq = int(c_att_s), int(c_seq_s)
        if _INVALID_UNIT_CHARS_RE.search(c_unit) or (":" in c_unit and not c_unit.startswith("裁决:")):
            return f"claim.key 包含非法单元 ID：{c_unit!r}"
        if stage != c_unit:
            return f"claim.stage={stage!r} 必须与 key 中单元 {c_unit!r} 一致"
        if not _is_strict_int(attempt) or attempt != c_att:
            return f"claim.attempt={attempt!r} 必须与 key 中尝试号 {c_att} 一致"
        c_seq_val = record.get("seq")
        if not _is_strict_int(c_seq_val) or c_seq_val != c_seq or c_seq_val < 1:
            return f"claim.seq={c_seq_val!r} 必须为正整数且与 key 中序号 {c_seq} 一致"
        c_brief = record.get("brief")
        if not isinstance(c_brief, str) or not c_brief.strip():
            return "claim.brief 必须为非空字符串"
        expected_local_brief = f"brief:{c_unit}#{c_att}"
        brief_local = c_brief.split(":", 1)[1] if _FQ_REF_RE.fullmatch(c_brief.strip()) else c_brief.strip()
        if brief_local != expected_local_brief:
            return f"claim.brief={c_brief!r} 必须指向 {expected_local_brief!r}"
        c_mode = record.get("mode")
        if not isinstance(c_mode, str) or c_mode not in VALID_CLAIM_MODES:
            return f"claim.mode 非法：{c_mode!r}（允许值：{sorted(VALID_CLAIM_MODES)}）"
        if is_merge_unit(c_unit) and c_mode != "worktree":
            return f"交付/修复单元 {c_unit!r} 的 claim.mode 必须为 'worktree'，收到 {c_mode!r}"
        c_repo = record.get("repo")
        if not isinstance(c_repo, str) or not c_repo.strip() or c_repo != c_repo.strip() or "/" not in c_repo:
            return f"claim.repo 非法：{c_repo!r}"
        repo_parts = c_repo.split("/")
        if len(repo_parts) < 2 or any(not p or p in {".", ".."} for p in repo_parts):
            return f"claim.repo 格式非法：{c_repo!r}"
        parent_claim = record.get("parent_claim")
        if parent_claim is not None:
            if not isinstance(parent_claim, str) or not parent_claim.strip() or parent_claim != parent_claim.strip():
                return f"claim.parent_claim 非法：{parent_claim!r}"
            parent_local = parent_claim.split(":", 1)[1] if _FQ_REF_RE.fullmatch(parent_claim) else parent_claim
            m_pk = CLAIM_KEY_RE.fullmatch(parent_local)
            if not m_pk:
                return f"claim.parent_claim 格式非法：{parent_claim!r}"
            p_unit, p_att_s, p_seq_s = m_pk.groups()
            if p_unit != c_unit or int(p_att_s) != c_att:
                return f"claim.parent_claim={parent_claim!r} 与当前单元 {c_unit}#{c_att} 不一致"
            if int(p_seq_s) >= c_seq:
                return f"claim.parent_claim 序号（{p_seq_s}）必须小于当前 claim.seq（{c_seq}）"
        if refs is None or not any(
            (r.split(":", 1)[1] if _FQ_REF_RE.fullmatch(r.strip()) else r.strip()) == expected_local_brief
            for r in refs
            if isinstance(r, str)
        ):
            return f"claim.refs 必须包含 {expected_local_brief!r}"

    if strict:
        schema = KIND_SCHEMAS[kind]
        for req_f in sorted(schema["required"]):
            if kind == "plan" and req_f == "gates":
                continue
            val = record.get(req_f)
            if req_f not in record or val is None or (val == "" and req_f != "missing"):
                return f"{kind} 缺少必填字段 {req_f}"
        for (ekind, efield), valid_vals in ENUM_RULES.items():
            if kind == ekind and efield in record and record[efield] is not None:
                val = record[efield]
                if not isinstance(val, str) or val not in valid_vals:
                    return f"{kind}.{efield} 非法：{val!r}"
    return None


def validate_unit_brief_refs(
    record: Mapping[str, Any],
    issue_ref: str,
    briefs_by_key: Mapping[str, Any] | None = None,
) -> str | None:
    """Reject cross-issue or mismatched `brief:` references on unit-session records."""
    if record.get("by") not in _UNIT_ROLES_WITH_BRIEF_REFS:
        return None
    raw_refs: list[Any] = []
    if isinstance(record.get("refs"), list):
        raw_refs.extend(record["refs"])
    if isinstance(record.get("brief"), str):
        raw_refs.append(record["brief"])
    if not raw_refs:
        return None

    norm_self = _normalize_issue_ref_simple(issue_ref)
    unit = str(record.get("stage") or "")
    attempt = record.get("attempt")
    if (not unit or attempt is None) and isinstance(record.get("key"), str):
        m_ka = _KEY_ATTEMPT_RE.fullmatch(record["key"])
        if m_ka:
            if not unit:
                unit = m_ka.group(1)
            if attempt is None:
                attempt = int(m_ka.group(2))
    expected_bkey = (
        f"brief:{unit}#{attempt}"
        if (unit and isinstance(attempt, int) and not isinstance(attempt, bool) and attempt >= 1)
        else ""
    )

    for raw in raw_refs:
        if not isinstance(raw, str):
            continue
        text = raw.strip()
        if _FQ_REF_RE.fullmatch(text):
            ref_issue, rest = text.split(":", 1)
            if _normalize_issue_ref_simple(ref_issue) == norm_self:
                local_key = rest
            else:
                if rest.startswith("brief:") or ":brief:" in text:
                    return f"禁止跨需求引用简报 {text!r}（当前需求 {issue_ref}）"
                continue
        else:
            local_key = text
        if not local_key.startswith("brief:"):
            continue
        if not expected_bkey or local_key != expected_bkey:
            return f"简报引用 {text!r} 与当前记录单元 {unit}#{attempt} 不匹配"
        if briefs_by_key is not None and local_key not in briefs_by_key:
            return f"引用的简报 {local_key!r} 不存在"
    return None
