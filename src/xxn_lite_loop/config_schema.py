"""5.7 Configuration schema, strict fail-closed validation, and dual-platform asset naming checks."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal
from urllib.parse import urlparse

from .forge import ForgeAuthError, parse_issue_ref
from .forge_remote import _infer_forge_from_host
from .paths import (
    ILLEGAL_FS_SEGMENT_CHARS,
    WINDOWS_RESERVED_NAMES,
    _is_valid_fs_segment,
    _is_windows_reserved_name,
    is_windows_style_path,
)
from .track_rules import parse_repo_tracks
from .schema import (
    VALID_CONFIRM_NODES,
    VALID_CONFIRM_SWITCH_VALUES,
    VALID_GATES,
    VALID_GATE_VALUES,
    ValidationError,
    parse_yaml_document,
)

__all__ = [
    "ASSET_SUBDIRS",
    "CONCURRENCY_FIELDS",
    "CONFIG_LOCATION_HINT",
    "DEFAULT_CONFIRM",
    "DEFAULT_GATES",
    "DEPRECATED_CONFIRM_NODES",
    "DEPRECATED_MODEL_ROLES",
    "EffectivePreferences",
    "FOLLOW_FIELDS",
    "FollowPreferences",
    "LEGACY_JSON_PREFERENCE_KEYS",
    "LegacyJsonPreferenceError",
    "MODEL_CANDIDATE_KEYS",
    "MODEL_ROLE_GUIDANCE",
    "MODEL_ROLE_KEYS",
    "ModelCandidate",
    "ModelSlotValue",
    "PATROL_FIELDS",
    "PERSONAL_TOP_LEVEL_KEYS",
    "PatrolPreferences",
    "REPO_TOP_LEVEL_KEYS",
    "STAGE_SUBSTAGE_MODEL_KEYS",
    "TIER_PLAN_PRESETS",
    "UNCLOSABLE_BASELINES",
    "VALID_MODEL_ROLES",
    "ConcurrencyPreferences",
    "copy_tier_plan_presets",
    "discover_mapped_repo_dirs",
    "find_legacy_json_preference_keys",
    "load_preferences_file",
    "parse_preferences_yaml",
    "reject_legacy_json_preferences",
    "resolve_repo_bool_flag",
    "resolve_runtime_model_slot",
    "serialize_model_slot_value",
    "validate_asset_rel_paths",
    "normalize_repo_groups",
    "resolve_repo_owner",
    "resolve_issue_owner",
    "validate_repos_config_flags",
    "validate_loop_home_layout",
    "validate_preferences_for_doctor",
    "validate_preferences_mapping",
    "validate_work_hours",
]

CONFIG_LOCATION_HINT = (
    "真实平台默认读 Loop 主目录的 .loop-config.json，离线测试默认读当前目录同名文件。"
    "指定 --config 或 LOOP_CONFIG 时以指定文件为准。"
)

STAGE_SUBSTAGE_MODEL_KEYS: tuple[str, ...] = (
    "intake",
    "planning",
    "delivery",
    "verification",
    "release",
)


def _role_guidance(duty: str, trigger: str, pairing_hint: str) -> dict[str, str]:
    return {"duty": duty, "trigger": trigger, "pairing_hint": pairing_hint}


MODEL_ROLE_GUIDANCE: Mapping[str, dict[str, str]] = MappingProxyType({
    "stage": _role_guidance("阶段 1 至 5 的通用模型", "子阶段未配时用 stage，仍未配则用宿主默认", "选通用模型，按用途排列候选"),
    "intake": _role_guidance("核对需求可行性和影响范围", "阶段 1 启动时整槽覆盖 stage，未配则回退", "选擅长读代码和梳理需求的模型"),
    "planning": _role_guidance("确定架构和测试期望", "阶段 2 启动时整槽覆盖 stage，未配则回退", "选推理能力强的模型"),
    "delivery": _role_guidance("实施代码并自测", "阶段 3 启动时整槽覆盖 stage，未配则回退", "主力编码模型与验收模型选不同厂商"),
    "verification": _role_guidance("独立执行黑盒验收", "阶段 4 启动时整槽覆盖 stage，未配则回退", "选与实施方不同厂商的模型交叉验证"),
    "release": _role_guidance("只读核对上线准备和审稿要求", "阶段 5 启动时整槽覆盖 stage，未配则回退", "选与实施方不同厂商的审稿模型"),
    "fix": _role_guidance("按批次修复缺陷", "启动修复会话时生效，不回退 stage", "选擅长定位故障的编码模型"),
    "ruling": _role_guidance("独立裁决争议和阻塞", "启动裁决会话时生效，不回退 stage", "选与作者不同厂商的强推理模型"),
    "follow": _role_guidance("轮询群消息并只读核对答复", "启动跟进会话时生效，不回退 stage", "选适合高频阅读的轻量模型"),
    "retro": _role_guidance("汇总指标并分析根因", "阶段 6 复盘时生效，不回退 stage", "选擅长分析长记录的模型"),
    "patrol": _role_guidance("定期分层巡检和对账", "唤醒巡检时生效，不回退 stage", "选适合高频检查的低成本模型"),
    "scheduler": _role_guidance("编排会话并执行全部待办动作", "唤醒调度时生效，不回退 stage", "选能稳定执行多步指令的轻量模型"),
    "subagent": _role_guidance(
        "阶段 1、2、交付和修复的内环子代理",
        "不回退 stage，未配时沿用当前会话默认模型，在独立上下文执行，可遵循工程或个人本地路由",
        "按 use 匹配用途，独立验收、审稿和设计对抗优先选与主会话不同厂商或模型的候选，不可用时按池内顺位降级",
    ),
})
MODEL_ROLE_KEYS: tuple[str, ...] = tuple(MODEL_ROLE_GUIDANCE)
VALID_MODEL_ROLES: frozenset[str] = frozenset(MODEL_ROLE_KEYS)
DEPRECATED_MODEL_ROLES: frozenset[str] = frozenset({"partner"})
MODEL_CANDIDATE_KEYS: frozenset[str] = frozenset({"model", "use"})
LEGACY_JSON_PREFERENCE_KEYS: frozenset[str] = frozenset(
    {
        "confirm",
        "gates",
        "retro",
        "prod_verify",
        "review_limit",
        "max_mainline_sessions",
        "max_follow_sessions",
        "max_group_mainline_sessions",
        "concurrency",
        "models",
        "patrol_grace_seconds",
        "patrol",
        "follow",
    }
)

DEPRECATED_CONFIRM_NODES: frozenset[str] = frozenset({"测试期望"})

DEFAULT_CONFIRM: dict[str, str] = {
    "承接": "开",
    "需求设计": "开",
    "确认开工": "开",
    "合并进基线": "关",
    "合并主分支": "开",
}

DEFAULT_GATES: dict[str, str] = {
    "进入需求规划": "自动",
    "进入阶段交付": "停",
    "进入环境验证": "停",
    "进入上线准备": "停",
}

TIER_PLAN_PRESETS: dict[str, dict[str, Any]] = {
    "直行": {
        "gates": {
            "进入需求规划": "自动",
            "进入阶段交付": "自动",
            "进入环境验证": "自动",
            "进入上线准备": "自动",
        },
        "confirm": {
            "承接": "关",
            "需求设计": "关",
            "确认开工": "关",
            "合并进基线": "关",
            "合并主分支": "开",
        },
        "retro": False,
        "prod_verify": False,
        "mainline_merge": True,
    },
    "定型": {
        "gates": {**DEFAULT_GATES, "进入阶段交付": "自动", "进入上线准备": "自动"},
        "confirm": {**DEFAULT_CONFIRM, "承接": "关", "确认开工": "关"},
        "retro": False,
        "review_limit": 2,
        "prod_verify": False,
    },
    "实证": {
        "gates": dict(DEFAULT_GATES),
        "confirm": dict(DEFAULT_CONFIRM),
        "retro": True,
        "prod_verify": False,
    },
}


def copy_tier_plan_presets() -> dict[str, dict[str, Any]]:
    """Return a fresh deep copy of built-in `TIER_PLAN_PRESETS` for safe mutation/serialization."""
    return deepcopy(TIER_PLAN_PRESETS)


PATROL_FIELDS: frozenset[str] = frozenset(
    {
        "grace_seconds",
        "ci_pending_grace_seconds",
        "context_pct",
        "unit_context_pct",
        "max_turns",
        "stale_minutes",
        "bell_reminder_minutes",
        "user_wait_reminder_hours",
        "interval_minutes",
    }
)

FOLLOW_FIELDS: frozenset[str] = frozenset(
    {
        "poll_interval_minutes",
        "work_hours",
        "workdays_only",
        "readonly_probe_hints",
    }
)

CONCURRENCY_FIELDS: frozenset[str] = frozenset(
    {
        "max_mainline_sessions",
        "max_follow_sessions",
        "max_group_mainline_sessions",
    }
)

REPO_TOP_LEVEL_KEYS: frozenset[str] = frozenset(
    {
        "confirm",
        "gates",
        "retro",
        "prod_verify",
        "review_limit",
        "patrol",
        "follow",
    }
)

PERSONAL_TOP_LEVEL_KEYS: frozenset[str] = REPO_TOP_LEVEL_KEYS | frozenset({"concurrency", "models"})

ASSET_SUBDIRS: tuple[str, ...] = ("templates", "handoff", "skills")

UNCLOSABLE_BASELINES: tuple[dict[str, str], ...] = (
    {
        "id": "baseline-1",
        "name": "无测试期望禁进阶段交付",
        "rule": "需求设计缺少测试期望或未覆盖全部验收标准时，一律禁止进入阶段交付（决定清单第 27 条）",
    },
    {
        "id": "baseline-2",
        "name": "Git 操作只走脚本",
        "rule": "需求单、评论、标签、PR 合并与关单等托管平台写操作必须经 loop 脚本校验落账，禁止绕过直调写接口",
    },
    {
        "id": "baseline-3",
        "name": "先记账再推进",
        "rule": "除合进基线与结束会话先执行并核实状态再记账外，其余推进动作一律先写入 Git 记录再执行",
    },
    {
        "id": "baseline-4",
        "name": "简报与回执验真门槛",
        "rule": "工作会话须按简报完成判定提供真实通过证据且经独立评审零阻塞方可交回完成，禁止自审自放行",
    },
    {
        "id": "baseline-5",
        "name": "设计或测试期望变更必须重新确认",
        "rule": "基准确认通过后，设计主体或测试期望摘要变更必须停旧会话并重新确认，未合入基线的原尝试一律作废",
    },
)

_WORK_HOURS_RE = re.compile(r"^(\d{2}):(\d{2})-(\d{2}):(\d{2})$")


@dataclass(frozen=True)
class PatrolPreferences:
    grace_seconds: int = 120
    context_pct: int = 70
    max_turns: int = 60
    stale_minutes: int = 60
    bell_reminder_minutes: int = 15
    user_wait_reminder_hours: int = 24
    ci_pending_grace_seconds: int = 300
    interval_minutes: int = 15
    unit_context_pct: int | None = None

    def to_dict(self) -> dict[str, int | None]:
        return {
            "grace_seconds": self.grace_seconds,
            "ci_pending_grace_seconds": self.ci_pending_grace_seconds,
            "context_pct": self.context_pct,
            "unit_context_pct": self.unit_context_pct,
            "max_turns": self.max_turns,
            "stale_minutes": self.stale_minutes,
            "bell_reminder_minutes": self.bell_reminder_minutes,
            "user_wait_reminder_hours": self.user_wait_reminder_hours,
            "interval_minutes": self.interval_minutes,
        }


@dataclass(frozen=True)
class FollowPreferences:
    poll_interval_minutes: int = 15
    work_hours: str = "09:00-20:00"
    workdays_only: bool = True
    readonly_probe_hints: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "poll_interval_minutes": self.poll_interval_minutes,
            "work_hours": self.work_hours,
            "workdays_only": self.workdays_only,
            "readonly_probe_hints": list(self.readonly_probe_hints),
        }


@dataclass(frozen=True)
class ConcurrencyPreferences:
    max_mainline_sessions: int | None = None
    max_follow_sessions: int | None = None
    max_group_mainline_sessions: int | None = None

    def to_dict(self) -> dict[str, int | None]:
        return {
            "max_mainline_sessions": self.max_mainline_sessions,
            "max_follow_sessions": self.max_follow_sessions,
            "max_group_mainline_sessions": self.max_group_mainline_sessions,
        }


@dataclass(frozen=True)
class ModelCandidate:
    model: str
    use: str | None = None

    def to_dict(self) -> dict[str, str]:
        out: dict[str, str] = {"model": self.model}
        if self.use is not None:
            out["use"] = self.use
        return out


ModelSlotValue = str | tuple[ModelCandidate, ...] | None


def serialize_model_slot_value(value: ModelSlotValue) -> str | list[dict[str, str]] | None:
    """Serialize a validated `ModelSlotValue` into JSON-safe form (`None` / `str` / `list[dict[str, str]]`)."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return [candidate.to_dict() for candidate in value]


@dataclass(frozen=True)
class EffectivePreferences:
    confirm: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_CONFIRM))
    gates: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_GATES))
    retro: bool = True
    prod_verify: bool = False
    review_limit: int | None = None
    concurrency: ConcurrencyPreferences = field(default_factory=ConcurrencyPreferences)
    models: dict[str, ModelSlotValue] = field(default_factory=lambda: {k: None for k in MODEL_ROLE_KEYS})
    patrol: PatrolPreferences = field(default_factory=PatrolPreferences)
    follow: FollowPreferences = field(default_factory=FollowPreferences)

    def to_dict(self) -> dict[str, Any]:
        return {
            "confirm": dict(self.confirm),
            "gates": dict(self.gates),
            "retro": self.retro,
            "prod_verify": self.prod_verify,
            "review_limit": self.review_limit,
            "concurrency": self.concurrency.to_dict(),
            "models": {k: serialize_model_slot_value(self.models.get(k)) for k in MODEL_ROLE_KEYS},
            "patrol": self.patrol.to_dict(),
            "follow": self.follow.to_dict(),
        }


def _is_empty_legacy_json_value(val: Any) -> bool:
    """Return True if a legacy JSON preference value is unset (`None`, blank string, `{}`, `[]`).

    `0` and `False` are non-empty values and return `False`.
    """
    if val is None:
        return True
    if isinstance(val, str):
        return not val.strip()
    if isinstance(val, (Mapping, list, tuple)):
        return len(val) == 0
    return False


def find_legacy_json_preference_keys(raw_config: Mapping[str, Any]) -> list[str]:
    """Return sorted non-empty legacy preference keys still present in `.loop-config.json`."""
    if not isinstance(raw_config, Mapping):
        return []
    return sorted(
        k
        for k in LEGACY_JSON_PREFERENCE_KEYS
        if k in raw_config and not _is_empty_legacy_json_value(raw_config[k])
    )


class LegacyJsonPreferenceError(ValidationError):
    """Raised when `.loop-config.json` still contains removed non-empty preference keys."""


def reject_legacy_json_preferences(
    raw_config: Mapping[str, Any],
    *,
    source_label: str = ".loop-config.json",
) -> None:
    """Fail closed when `.loop-config.json` still contains non-empty preference keys."""
    if not isinstance(raw_config, Mapping):
        raise ValidationError(f"{source_label} 根节点必须为对象")
    bad_keys = find_legacy_json_preference_keys(raw_config)
    if bad_keys:
        joined = ", ".join(bad_keys)
        raise LegacyJsonPreferenceError(
            f"{CONFIG_LOCATION_HINT}包含已移除的旧 JSON 偏好键：{joined}。"
            ".loop-config.json 仅保留基础设施字段，请将偏好配置迁往 "
            "<loop_home>/preferences.yaml（个人）或 <repo>/.xxn-loop/preferences.yaml（工程）"
        )


def _require_str_mapping(raw: Any, *, field_desc: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValidationError(f"{field_desc} 必须为映射对象")
    non_str = [k for k in raw.keys() if not isinstance(k, str)]
    if non_str:
        raise ValidationError(f"{field_desc} 包含非字符串键：{non_str!r}")
    return raw


def _require_int(
    val: Any,
    field_path: str,
    *,
    min_value: int,
    max_value: int | None = None,
) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValidationError(f"配置项 {field_path}={val!r} 非法：必须为整数（不允许布尔值）")
    if val < min_value:
        raise ValidationError(f"配置项 {field_path}={val!r} 非法：不能小于 {min_value}")
    if max_value is not None and val > max_value:
        raise ValidationError(f"配置项 {field_path}={val!r} 非法：必须在 {min_value}..{max_value} 之间")
    return val


def _require_optional_pos_int(val: Any, field_path: str) -> int | None:
    if val is None:
        return None
    return _require_int(val, field_path, min_value=1)


def _require_bool(val: Any, field_path: str) -> bool:
    if not isinstance(val, bool):
        raise ValidationError(f"配置项 {field_path}={val!r} 非法：必须为布尔值 true 或 false")
    return val


def validate_work_hours(val: Any, *, field_path: str = "follow.work_hours") -> str:
    """Validate strict `HH:MM-HH:MM` (00:00..23:59, start strictly before end)."""
    if not isinstance(val, str):
        raise ValidationError(f"配置项 {field_path}={val!r} 非法：必须为 HH:MM-HH:MM 格式字符串")
    m = _WORK_HOURS_RE.fullmatch(val)
    if not m:
        raise ValidationError(f"配置项 {field_path}={val!r} 非法：必须严格符合 HH:MM-HH:MM 格式")
    sh, sm, eh, em = (int(m.group(i)) for i in (1, 2, 3, 4))
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
        raise ValidationError(f"配置项 {field_path}={val!r} 非法：时间范围必须为 00:00..23:59")
    if (sh, sm) >= (eh, em):
        raise ValidationError(f"配置项 {field_path}={val!r} 非法：开始时间必须严格早于结束时间")
    return val


def _validate_confirm_map(raw: Any, *, source_label: str) -> dict[str, str]:
    mapping = _require_str_mapping(raw, field_desc=f"{source_label} 中的 confirm")
    unknown = set(mapping.keys()) - VALID_CONFIRM_NODES
    if unknown:
        raise ValidationError(
            f"{source_label} 中的 confirm 包含未知节点：{sorted(unknown)}（不允许伪造键绕过不可关闭底线）"
        )
    out: dict[str, str] = {}
    for k, v in mapping.items():
        if not isinstance(v, str) or v not in VALID_CONFIRM_SWITCH_VALUES:
            raise ValidationError(f"{source_label} 中的 confirm.{k}={v!r} 非法，仅允许 '开' 或 '关'")
        if k == "合并主分支" and v == "关":
            raise ValidationError(
                f"{source_label} 中的 confirm.合并主分支 不能为关（决定清单第 8 条：生产主分支合并与部署必须由人执行）"
            )
        out[k] = v
    return out


def _validate_gates_map(raw: Any, *, source_label: str) -> dict[str, str]:
    mapping = _require_str_mapping(raw, field_desc=f"{source_label} 中的 gates")
    unknown = set(mapping.keys()) - VALID_GATES
    if unknown:
        raise ValidationError(f"{source_label} 中的 gates 包含未知卡点：{sorted(unknown)}")
    out: dict[str, str] = {}
    for k, v in mapping.items():
        if not isinstance(v, str) or v not in VALID_GATE_VALUES:
            raise ValidationError(f"{source_label} 中的 gates.{k}={v!r} 非法，仅允许 '停' 或 '自动'")
        out[k] = v
    return out


def _validate_concurrency_map(raw: Any, *, source_label: str) -> dict[str, int | None]:
    mapping = _require_str_mapping(raw, field_desc=f"{source_label} 中的 concurrency")
    unknown = set(mapping.keys()) - CONCURRENCY_FIELDS
    if unknown:
        raise ValidationError(f"{source_label} 中的 concurrency 包含未知字段：{sorted(unknown)}")
    out: dict[str, int | None] = {}
    for k, v in mapping.items():
        out[k] = _require_optional_pos_int(v, f"{source_label}:concurrency.{k}")
    total = out.get("max_mainline_sessions")
    group = out.get("max_group_mainline_sessions")
    if total is not None and group is not None and group > total:
        raise ValidationError(
            f"{source_label}:concurrency 单工程组或单仓上限 max_group_mainline_sessions={group} "
            f"不能大于全机主线上限 max_mainline_sessions={total}"
        )
    return out


def resolve_repo_bool_flag(entry: Mapping[str, Any], flag: str, *, repo: str) -> bool:
    value = entry.get(flag, False)
    if not isinstance(value, bool):
        raise ValidationError(f"repos_config.{repo}.{flag} 必须是布尔值 true/false。{CONFIG_LOCATION_HINT}")
    return value


def normalize_repo_groups(config: Mapping[str, Any]) -> dict[str, list[str]]:
    groups = config.get("groups", {})
    if not isinstance(groups, Mapping):
        raise ValidationError("groups 必须是工程组名到仓库列表的映射")
    if not groups:
        return {}
    registered = {r.casefold(): r for r in _unique_config_repos(config)}
    result: dict[str, list[str]] = {}
    seen: set[str] = set()
    for name, members in groups.items():
        if not isinstance(name, str) or not name.strip() or name.strip().casefold() in seen:
            raise ValidationError(f"groups 工程组名为空或重复：{name!r}")
        seen.add(name.strip().casefold())
        if not isinstance(members, list) or not members:
            raise ValidationError(f"groups.{name} 必须是非空仓库列表")
        repos = []
        for member in members:
            if not isinstance(member, str) or member.strip().casefold() not in registered:
                raise ValidationError(f"groups.{name} 包含未登记仓库：{member!r}")
            repos.append(registered[member.strip().casefold()])
        result[name.strip()] = list(dict.fromkeys(repos))
    return result


def validate_repos_config_flags(config: Mapping[str, Any]) -> None:
    normalize_repo_groups(config)
    entries = config.get("repos_config", {})
    if not isinstance(entries, Mapping):
        raise ValidationError("repos_config 必须是仓库配置对象")
    seen: set[str] = set()
    for repo, entry in entries.items():
        if not isinstance(repo, str) or not repo.strip() or not isinstance(entry, Mapping):
            raise ValidationError("repos_config 必须以非空仓库名为键，每项必须是配置对象")
        key = repo.strip().lower()
        if key in seen:
            raise ValidationError(f"repos_config 中仓库名重复（忽略大小写）：{repo}")
        seen.add(key)
        parse_repo_tracks(entry, repo=repo)
        owner = entry.get("owner")
        if owner is not None and (not isinstance(owner, str) or not owner.strip()):
            raise ValidationError(f"repos_config.{repo}.owner 必须是非空字符串")
        for flag in ("allow_mainline_merge", "allow_no_ci"):
            resolve_repo_bool_flag(entry, flag, repo=repo)


def _validate_model_name(
    raw_name: Any,
    *,
    field_path: str,
    allow_blank_as_none: bool = False,
) -> str | None:
    if not isinstance(raw_name, str):
        raise ValidationError(f"{field_path}={raw_name!r} 非法：必须为非空字符串")
    if "\n" in raw_name or "\r" in raw_name:
        raise ValidationError(f"{field_path}={raw_name!r} 非法：模型名不能包含换行符")
    cleaned = raw_name.strip()
    if re.search(r":\s", raw_name) or cleaned.startswith(":") or cleaned.endswith(":"):
        raise ValidationError(
            f"{field_path}={raw_name!r} 非法：模型名包含疑似键值分隔符或首尾冒号，"
            "对象写法请补齐花括号 {model: ..., use: ...} 或改用多行块级映射"
        )
    if not cleaned:
        if allow_blank_as_none:
            return None
        raise ValidationError(f"{field_path}={raw_name!r} 非法：模型名不能为空或纯空白")
    return cleaned


def _validate_model_candidate(item: Any, *, field_path: str) -> ModelCandidate:
    if isinstance(item, ModelCandidate):
        model_name = _validate_model_name(item.model, field_path=f"{field_path}.model", allow_blank_as_none=False)
        assert model_name is not None
        if item.use is None:
            return ModelCandidate(model=model_name, use=None)
        if not isinstance(item.use, str) or not item.use.strip():
            raise ValidationError(f"{field_path} 的 use={item.use!r} 非法：非 null 时必须为非空字符串")
        return ModelCandidate(model=model_name, use=item.use.strip())
    if isinstance(item, str):
        model_name = _validate_model_name(item, field_path=field_path, allow_blank_as_none=False)
        assert model_name is not None
        return ModelCandidate(model=model_name, use=None)
    if isinstance(item, Mapping):
        non_str_keys = [k for k in item.keys() if not isinstance(k, str)]
        if non_str_keys:
            raise ValidationError(f"{field_path} 包含非字符串键：{non_str_keys!r}")
        unknown_keys = sorted(k for k in item.keys() if k not in MODEL_CANDIDATE_KEYS)
        if unknown_keys:
            raise ValidationError(
                f"{field_path} 包含未知字段：{unknown_keys}（仅允许 model / use）"
            )
        if "model" not in item:
            raise ValidationError(f"{field_path} 缺少必填字段 model")
        model_name = _validate_model_name(
            item["model"], field_path=f"{field_path}.model", allow_blank_as_none=False
        )
        assert model_name is not None
        if "use" not in item or item["use"] is None:
            use_val: str | None = None
        else:
            raw_use = item["use"]
            if not isinstance(raw_use, str) or not raw_use.strip():
                raise ValidationError(f"{field_path}.use={raw_use!r} 非法：非 null 时必须为非空字符串")
            use_val = raw_use.strip()
        return ModelCandidate(model=model_name, use=use_val)
    raise ValidationError(f"{field_path}={item!r} 非法：候选池项仅允许非空字符串或 {{model, use}} 对象")


def _validate_model_pool(raw_pool: list[Any] | tuple[Any, ...], *, field_path: str) -> tuple[ModelCandidate, ...]:
    if len(raw_pool) == 0:
        raise ValidationError(f"{field_path} 非法：模型候选池不能为空列表（请改为 null 或提供至少 1 个候选）")
    candidates: list[ModelCandidate] = []
    seen_models: set[str] = set()
    for idx, item in enumerate(raw_pool):
        candidate = _validate_model_candidate(item, field_path=f"{field_path}[{idx}]")
        if candidate.model in seen_models:
            raise ValidationError(f"{field_path} 存在重复模型名：{candidate.model!r}")
        seen_models.add(candidate.model)
        candidates.append(candidate)
    return tuple(candidates)


def resolve_runtime_model_slot(raw: Any) -> tuple[str | None, list[dict[str, str]] | None]:
    """Resolve a runtime model slot into `(primary_model, model_candidates)` without raising.

    Single non-blank string returns `(s, None)`; a valid non-empty deduplicated candidate sequence
    returns `(items[0]["model"], items)`; anything else or any dirty/duplicate item degrades the
    whole slot cleanly to `(None, None)`.
    """
    if raw is None:
        return None, None
    if isinstance(raw, str):
        try:
            cleaned = _validate_model_name(raw, field_path="models", allow_blank_as_none=True)
        except ValidationError:
            return None, None
        return (cleaned, None) if cleaned else (None, None)
    if isinstance(raw, (list, tuple)):
        try:
            pool = _validate_model_pool(raw, field_path="models")
        except (ValidationError, TypeError):
            return None, None
        items = [c.to_dict() for c in pool]
        return items[0]["model"], items
    return None, None


def _validate_models_map(raw: Any, *, source_label: str) -> dict[str, ModelSlotValue]:
    mapping = _require_str_mapping(raw, field_desc=f"{source_label} 中的 models")
    unknown = set(mapping.keys()) - VALID_MODEL_ROLES - DEPRECATED_MODEL_ROLES
    if unknown:
        raise ValidationError(
            f"{source_label} 中的 models 包含未知角色键：{sorted(unknown)}（允许值：{list(MODEL_ROLE_KEYS)}）"
        )
    out: dict[str, ModelSlotValue] = {}
    for k, v in mapping.items():
        if k in DEPRECATED_MODEL_ROLES:
            if v is None or (isinstance(v, str) and not v.strip()):
                continue
            raise ValidationError(
                f"{source_label} 中的 models.{k} 已废弃（搭档会话由用户自行打开，请移除该项）"
            )
        if v is None:
            out[k] = None
            continue
        if isinstance(v, str):
            out[k] = _validate_model_name(
                v, field_path=f"{source_label} 中的 models.{k}", allow_blank_as_none=True
            )
            continue
        if isinstance(v, (list, tuple)):
            out[k] = _validate_model_pool(v, field_path=f"{source_label} 中的 models.{k}")
            continue
        raise ValidationError(
            f"{source_label} 中的 models.{k}={v!r} 非法：必须为字符串、非空候选列表或 null"
        )
    return out


def _validate_patrol_map(raw: Any, *, source_label: str) -> dict[str, int | None]:
    mapping = _require_str_mapping(raw, field_desc=f"{source_label} 中的 patrol")
    unknown = set(mapping.keys()) - PATROL_FIELDS
    if unknown:
        raise ValidationError(f"{source_label} 中的 patrol 包含未知字段：{sorted(unknown)}")
    out: dict[str, int | None] = {}
    for k, v in mapping.items():
        fpath = f"{source_label}:patrol.{k}"
        if k == "grace_seconds":
            out[k] = _require_int(v, fpath, min_value=0)
        elif k == "ci_pending_grace_seconds":
            out[k] = _require_int(v, fpath, min_value=0, max_value=3600)
        elif k == "interval_minutes":
            out[k] = _require_int(v, fpath, min_value=5, max_value=120)
        elif k == "unit_context_pct" and v is None:
            out[k] = None
        elif k in {"context_pct", "unit_context_pct"}:
            out[k] = _require_int(v, fpath, min_value=1, max_value=100)
        else:
            out[k] = _require_int(v, fpath, min_value=1)
    return out


def _validate_follow_map(raw: Any, *, source_label: str) -> dict[str, Any]:
    mapping = _require_str_mapping(raw, field_desc=f"{source_label} 中的 follow")
    unknown = set(mapping.keys()) - FOLLOW_FIELDS
    if unknown:
        raise ValidationError(f"{source_label} 中的 follow 包含未知字段：{sorted(unknown)}")
    out: dict[str, Any] = {}
    for k, v in mapping.items():
        fpath = f"{source_label}:follow.{k}"
        if k == "poll_interval_minutes":
            out[k] = _require_int(v, fpath, min_value=1)
        elif k == "work_hours":
            out[k] = validate_work_hours(v, field_path=fpath)
        elif k == "workdays_only":
            out[k] = _require_bool(v, fpath)
        elif k == "readonly_probe_hints":
            if not isinstance(v, (list, tuple)):
                raise ValidationError(f"配置项 {fpath} 非法：必须为字符串列表")
            cleaned: list[str] = []
            for idx, item in enumerate(v):
                if not isinstance(item, str) or not item.strip():
                    raise ValidationError(f"配置项 {fpath}[{idx}]={item!r} 非法：必须为非空字符串")
                cleaned.append(item.strip())
            out[k] = tuple(cleaned)
    return out


def validate_preferences_mapping(
    data: Any,
    *,
    scope: Literal["personal", "repo"] = "personal",
    source_label: str = "preferences.yaml",
) -> dict[str, Any]:
    """Validate a personal or repo `preferences.yaml` mapping with strict fail-closed whitelists."""
    mapping = _require_str_mapping(data, field_desc=f"{source_label} 顶层")
    if not isinstance(scope, str) or scope not in {"personal", "repo"}:
        raise ValidationError(f"未知配置作用域：{scope!r}")

    if scope == "repo":
        if "concurrency" in mapping:
            raise ValidationError(
                f"{source_label} 不允许配置 concurrency（并发上限仅允许在本机个人层配置）"
            )
        if "models" in mapping:
            raise ValidationError(
                f"{source_label} 不允许配置 models（模型选择仅允许在本机个人层配置）"
            )
        allowed_top = REPO_TOP_LEVEL_KEYS
    else:
        allowed_top = PERSONAL_TOP_LEVEL_KEYS

    unknown_top = set(mapping.keys()) - allowed_top
    if unknown_top:
        raise ValidationError(
            f"{source_label} 包含未知配置项：{sorted(unknown_top)}（严格白名单校验，禁止未知键或企图关闭五条不可关闭底线）"
        )

    out: dict[str, Any] = {}
    if "confirm" in mapping:
        out["confirm"] = _validate_confirm_map(mapping["confirm"], source_label=source_label)
    if "gates" in mapping:
        out["gates"] = _validate_gates_map(mapping["gates"], source_label=source_label)
    if "retro" in mapping:
        out["retro"] = _require_bool(mapping["retro"], f"{source_label}:retro")
    if "prod_verify" in mapping:
        out["prod_verify"] = _require_bool(mapping["prod_verify"], f"{source_label}:prod_verify")
    if "review_limit" in mapping:
        out["review_limit"] = _require_optional_pos_int(mapping["review_limit"], f"{source_label}:review_limit")
    if "concurrency" in mapping:
        out["concurrency"] = _validate_concurrency_map(mapping["concurrency"], source_label=source_label)
    if "models" in mapping:
        out["models"] = _validate_models_map(mapping["models"], source_label=source_label)
    if "patrol" in mapping:
        out["patrol"] = _validate_patrol_map(mapping["patrol"], source_label=source_label)
    if "follow" in mapping:
        out["follow"] = _validate_follow_map(mapping["follow"], source_label=source_label)
    return out


def parse_preferences_yaml(
    text: str,
    *,
    scope: Literal["personal", "repo"] = "personal",
    source_label: str = "preferences.yaml",
) -> dict[str, Any]:
    """Parse and validate standalone `preferences.yaml` text (rejecting duplicate YAML keys)."""
    parsed = parse_yaml_document(text, reject_duplicate_keys=True)
    return validate_preferences_mapping(parsed, scope=scope, source_label=source_label)


def load_preferences_file(
    path: str | Path,
    *,
    scope: Literal["personal", "repo"] = "personal",
) -> dict[str, Any]:
    """Read, parse, and validate a `preferences.yaml` file (read-only)."""
    file_path = Path(path)
    try:
        raw_text = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValidationError(f"无法读取配置文件 {file_path}: {exc}") from exc
    return parse_preferences_yaml(raw_text, scope=scope, source_label=str(file_path))


_WINDOWS_EXTENDED_RESERVED_NAMES: frozenset[str] = WINDOWS_RESERVED_NAMES | frozenset(
    f"{prefix}{sup}" for prefix in ("COM", "LPT") for sup in ("\u00b9", "\u00b2", "\u00b3")
)


def _is_reserved_device_segment(seg: str) -> bool:
    if _is_windows_reserved_name(seg):
        return True
    base = seg.split(".", 1)[0].rstrip(" ").upper()
    return base in _WINDOWS_EXTENDED_RESERVED_NAMES


def _is_valid_asset_segment(seg: str) -> bool:
    return _is_valid_fs_segment(seg) and not _is_reserved_device_segment(seg)


def _segment_violation_reason(seg: str) -> str:
    if not seg or seg in {".", ".."}:
        return "空路径段或相对路径段 '.'/'..'"
    if seg.endswith(" ") or seg.endswith("."):
        return "包含末尾空格或末尾句点（Windows 不兼容）"
    for ch in seg:
        if ord(ch) < 32 or ord(ch) == 127:
            return "包含控制字符"
        if ch in ILLEGAL_FS_SEGMENT_CHARS:
            return f"包含双平台保留字符 {ch!r}"
    if _is_reserved_device_segment(seg):
        return "命中 Windows 保留设备名（CON/PRN/AUX/NUL/COM1-9/LPT1-9 及上标/基名尾空格带扩展名形式）"
    return "不符合双平台文件名规范"


def validate_asset_rel_paths(rel_paths: Sequence[str]) -> list[str]:
    """Pure dual-platform asset path validator checking every segment via `paths._is_valid_fs_segment()` and reserved device edge cases."""
    errors: list[str] = []
    for raw_rel in rel_paths:
        if not isinstance(raw_rel, str) or not raw_rel:
            errors.append(f"非法空资产路径：{raw_rel!r}")
            continue
        norm = raw_rel.replace("\\", "/")
        segments = norm.split("/")
        for seg in segments:
            if not _is_valid_asset_segment(seg):
                reason = _segment_violation_reason(seg)
                errors.append(f"资产路径 {raw_rel!r} 中的路径段 {seg!r} 非法：{reason}")
    return errors


def validate_loop_home_layout(loop_home: str | Path) -> list[str]:
    """Read-only scan of `<loop_home>` top-level entries and `templates/`/`handoff/`/`skills/` trees.

    Never creates directories and returns `[]` when `<loop_home>` does not exist or when POSIX runs
    with a simulated Windows-style path. Does not traverse runtime directories (`work/`, `locks/`,
    `state/`, `.git/`, `roles/`, etc.) and never follows symlinks (`followlinks=False`).
    """
    raw_home = str(loop_home)
    if not raw_home or (os.name != "nt" and is_windows_style_path(raw_home)):
        return []

    root = Path(raw_home)
    if not root.exists() or not root.is_dir():
        return []

    errors: list[str] = []
    try:
        top_entries = sorted(os.scandir(root), key=lambda e: e.name)
    except OSError as exc:
        return [f"无法扫描 Loop 根目录 {root}: {exc}"]

    for entry in top_entries:
        name = entry.name
        if not _is_valid_asset_segment(name):
            reason = _segment_violation_reason(name)
            errors.append(f"Loop 根目录项 {name!r} 非法：{reason}")

    for subdir_name in ASSET_SUBDIRS:
        sub_path = root / subdir_name
        if not sub_path.exists() or sub_path.is_symlink() or not sub_path.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(sub_path, followlinks=False):
            dirnames.sort()
            filenames.sort()
            rel_dir = Path(dirpath).relative_to(root).as_posix()
            for dname in dirnames:
                if not _is_valid_asset_segment(dname):
                    rel_item = f"{rel_dir}/{dname}"
                    reason = _segment_violation_reason(dname)
                    errors.append(f"资产路径 {rel_item!r} 中的路径段 {dname!r} 非法：{reason}")
            for fname in filenames:
                if not _is_valid_asset_segment(fname):
                    rel_item = f"{rel_dir}/{fname}"
                    reason = _segment_violation_reason(fname)
                    errors.append(f"资产路径 {rel_item!r} 中的路径段 {fname!r} 非法：{reason}")

    return errors


def _lookup_repo_dir_in_config(config: Mapping[str, Any], repo_name: str) -> Path | None:
    repo_dirs = config.get("repo_dirs")
    if isinstance(repo_dirs, Mapping):
        mapped = repo_dirs.get(repo_name)
        if isinstance(mapped, str) and mapped.strip():
            return Path(mapped.strip())
    repos_cfg = config.get("repos_config")
    if isinstance(repos_cfg, Mapping):
        rcfg = repos_cfg.get(repo_name)
        if isinstance(rcfg, Mapping):
            for key in ("local_path", "path", "dir"):
                val = rcfg.get(key)
                if isinstance(val, str) and val.strip():
                    return Path(val.strip())
    return None


def _unique_config_repos(config: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(config, Mapping):
        return []
    listed = config.get("repos")
    entries = config.get("repos_config")
    names: dict[str, str] = {}
    for source in (listed if isinstance(listed, list) else (), entries if isinstance(entries, Mapping) else ()):
        for name in source:
            if isinstance(name, str) and name.strip():
                names.setdefault(name.strip().casefold(), name.strip())
    return list(names.values())


def _normalize_host_key(raw_host: str) -> str:
    text = raw_host.strip().lower()
    if "://" in text:
        parsed = urlparse(text)
        if parsed.hostname:
            return parsed.hostname.lower() if parsed.port is None else f"{parsed.hostname.lower()}:{parsed.port}"
    return text.rstrip("/")


def resolve_repo_owner(
    config: Mapping[str, Any], repo: str, *, forge: Any = None, require_configured: bool = False,
) -> str | None:
    """Use the bound target when available. A login is local to one platform and host."""
    bound = getattr(forge, "repo_owner_for", None)
    if callable(bound):
        return bound(repo, require_configured=require_configured)

    entries = {k.strip().casefold(): v for k, v in config.get("repos_config", {}).items()}
    main_name = next(iter(_unique_config_repos(config)), "")
    main = entries.get(main_name.casefold(), {})
    entry = entries.get(repo.strip().casefold(), {})
    owner = _owner_for_entry(config, main, entry)
    if not owner and require_configured:
        raise ForgeAuthError(f"仓库 {repo!r} 未配置预期 owner，拒绝写入（B7）")
    return owner


def _owner_for_entry(
    config: Mapping[str, Any], main: Mapping[str, Any], entry: Mapping[str, Any],
) -> str | None:
    owner = (entry.get("owner") or "").strip()
    if owner:
        return owner

    top_host = str(config.get("host") or "").strip()
    default = str(config.get("forge") or "").strip().lower()
    if default in ("", "auto", "fake"):
        main_forge = str(main.get("forge") or "").strip().lower()
        default = main_forge or _infer_forge_from_host(top_host or main.get("host") or "") or "github"

    def identity(target: Mapping[str, Any]) -> tuple[str, str]:
        kind = str(target.get("forge") or default).strip().lower()
        host = target.get("host") or (top_host if kind == default else "") or f"{kind}.com"
        return kind, _normalize_host_key(str(host))

    if identity(entry) != identity(main):
        return None
    return str(main.get("owner") or config.get("owner") or "").strip() or None


def resolve_issue_owner(
    config: Mapping[str, Any], issue_or_ref: Mapping[str, Any] | str, *,
    forge: Any = None, require_configured: bool = False,
) -> str | None:
    if isinstance(issue_or_ref, str):
        repo, _ = parse_issue_ref(issue_or_ref)
    else:
        repo = issue_or_ref.get("repo") or parse_issue_ref(issue_or_ref["ref"])[0]
    return resolve_repo_owner(config, repo, forge=forge, require_configured=require_configured)


def _norm_path(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def _loop_worktree_root(cwd: Path, loop_home: Path) -> Path | None:
    if not cwd.is_relative_to(loop_home):
        return None
    rel = cwd.relative_to(loop_home).parts
    if len(rel) >= 4 and rel[0].lower() == "work":
        return loop_home.joinpath(*rel[:4])
    return None


def _discover_repo_dir_from_cwd(cwd: str | Path, loop_home: Path | None) -> Path | None:
    cur = _norm_path(Path(cwd))
    resolved_home = _norm_path(loop_home) if loop_home is not None else None
    stop_root = None
    if resolved_home is not None and cur.is_relative_to(resolved_home):
        stop_root = _loop_worktree_root(cur, resolved_home)
        if stop_root is None:
            return None
    while True:
        xxn_dir = cur / ".xxn-loop"
        if (xxn_dir / "preferences.yaml").is_file() or (xxn_dir / "hints.md").is_file():
            return cur
        if cur == stop_root or (cur / ".git").exists():
            return None
        parent = cur.parent
        if parent == cur:
            return None
        cur = parent


def _merge_repo_targets(
    cwd_repo: Path | None,
    mapped_repos: Sequence[tuple[str, Path]],
) -> list[tuple[str | None, Path]]:
    targets: list[tuple[str | None, Path]] = []
    seen: set[Path] = set()
    mapped_by_norm = {_norm_path(rp): rn for rn, rp in mapped_repos}
    if cwd_repo is not None:
        norm = _norm_path(cwd_repo)
        seen.add(norm)
        targets.append((mapped_by_norm.get(norm), cwd_repo))
    for repo_name, repo_path in mapped_repos:
        norm = _norm_path(repo_path)
        if norm in seen:
            continue
        seen.add(norm)
        targets.append((repo_name, repo_path))
    return targets


def discover_mapped_repo_dirs(config_data: Mapping[str, Any] | None) -> list[tuple[str, Path]]:
    """Collect mapped `(repo_name, Path)` entries from `repo_dirs` and `repos_config.*.(local_path|path|dir)` in deterministic order."""
    if not isinstance(config_data, Mapping):
        return []
    ordered_names = list(_unique_config_repos(config_data))
    for section_key in ("repo_dirs", "repos_config"):
        section = config_data.get(section_key)
        if isinstance(section, Mapping):
            for k in sorted(k for k in section.keys() if isinstance(k, str) and k.strip()):
                name = k.strip()
                if name not in ordered_names:
                    ordered_names.append(name)
    result: list[tuple[str, Path]] = []
    seen_paths: set[Path] = set()
    for name in ordered_names:
        mapped = _lookup_repo_dir_in_config(config_data, name)
        if mapped is None:
            continue
        norm_path = _norm_path(mapped)
        if norm_path in seen_paths:
            continue
        seen_paths.add(norm_path)
        result.append((name, mapped))
    return result


def validate_preferences_for_doctor(
    *,
    loop_home: str,
    config_data: Mapping[str, Any] | None = None,
    cwd: str | Path | None = None,
) -> dict[str, Any]:
    """Validate personal `<loop_home>/preferences.yaml` and repo `.xxn-loop/preferences.yaml` for `loop doctor`."""
    local_home = None if (not loop_home or (os.name != "nt" and is_windows_style_path(loop_home))) else Path(loop_home)
    pref_path = (local_home / "preferences.yaml") if local_home is not None else None
    personal_exists = bool(pref_path is not None and pref_path.is_file())
    errors: list[str] = []
    if personal_exists and pref_path is not None:
        try:
            load_preferences_file(pref_path, scope="personal")
        except (ValidationError, ValueError, OSError) as exc:
            errors.append(str(exc))

    cwd_repo = _discover_repo_dir_from_cwd(cwd, local_home) if cwd is not None else None
    checked_repos: list[dict[str, Any]] = []
    for repo_name, repo_path in _merge_repo_targets(cwd_repo, discover_mapped_repo_dirs(config_data)):
        repo_pref = repo_path / ".xxn-loop" / "preferences.yaml"
        if not repo_pref.is_file():
            continue
        label = repo_name or "cwd"
        try:
            load_preferences_file(repo_pref, scope="repo")
            checked_repos.append({"repo": label, "path": str(repo_pref), "ok": True})
        except (ValidationError, ValueError, OSError) as exc:
            errors.append(f"[{repo_name}] {exc}" if repo_name else str(exc))
            checked_repos.append({"repo": label, "path": str(repo_pref), "ok": False, "error": str(exc)})

    result: dict[str, Any] = {
        "name": "preferences",
        "ok": not errors,
        "path": str(pref_path) if pref_path is not None else None,
        "exists": personal_exists,
    }
    if checked_repos:
        result["repo_preferences"] = checked_repos
    if errors:
        result["errors"] = errors
        result["error"] = "；".join(errors)
    return result
