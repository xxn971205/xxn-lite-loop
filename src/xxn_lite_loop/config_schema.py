"""5.7 Configuration schema, strict fail-closed validation, and dual-platform asset naming checks."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .paths import (
    ILLEGAL_FS_SEGMENT_CHARS,
    WINDOWS_RESERVED_NAMES,
    _is_valid_fs_segment,
    _is_windows_reserved_name,
    is_windows_style_path,
)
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
    "DEFAULT_CONFIRM",
    "DEFAULT_GATES",
    "EffectivePreferences",
    "FOLLOW_FIELDS",
    "FollowPreferences",
    "MODEL_ROLE_KEYS",
    "PATROL_FIELDS",
    "PERSONAL_TOP_LEVEL_KEYS",
    "PatrolPreferences",
    "REPO_TOP_LEVEL_KEYS",
    "UNCLOSABLE_BASELINES",
    "VALID_MODEL_ROLES",
    "ConcurrencyPreferences",
    "discover_mapped_repo_dirs",
    "extract_legacy_json_preferences",
    "load_preferences_file",
    "parse_preferences_yaml",
    "validate_asset_rel_paths",
    "validate_loop_home_layout",
    "validate_preferences_for_doctor",
    "validate_preferences_mapping",
    "validate_work_hours",
]

MODEL_ROLE_KEYS: tuple[str, ...] = (
    "stage",
    "fix",
    "ruling",
    "follow",
    "retro",
    "patrol",
    "partner",
    "scheduler",
)
VALID_MODEL_ROLES: frozenset[str] = frozenset(MODEL_ROLE_KEYS)

DEFAULT_CONFIRM: dict[str, str] = {
    "承接": "开",
    "需求设计": "开",
    "测试期望": "开",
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

PATROL_FIELDS: frozenset[str] = frozenset(
    {
        "grace_seconds",
        "context_pct",
        "max_turns",
        "stale_minutes",
        "bell_reminder_minutes",
        "user_wait_reminder_hours",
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

ASSET_SUBDIRS: tuple[str, ...] = ("methods", "templates", "handoff", "skills")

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

    def to_dict(self) -> dict[str, int]:
        return {
            "grace_seconds": self.grace_seconds,
            "context_pct": self.context_pct,
            "max_turns": self.max_turns,
            "stale_minutes": self.stale_minutes,
            "bell_reminder_minutes": self.bell_reminder_minutes,
            "user_wait_reminder_hours": self.user_wait_reminder_hours,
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

    def to_dict(self) -> dict[str, int | None]:
        return {
            "max_mainline_sessions": self.max_mainline_sessions,
            "max_follow_sessions": self.max_follow_sessions,
        }


@dataclass(frozen=True)
class EffectivePreferences:
    confirm: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_CONFIRM))
    gates: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_GATES))
    retro: bool = True
    prod_verify: bool = False
    review_limit: int | None = None
    concurrency: ConcurrencyPreferences = field(default_factory=ConcurrencyPreferences)
    models: dict[str, str | None] = field(default_factory=lambda: {k: None for k in MODEL_ROLE_KEYS})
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
            "models": dict(self.models),
            "patrol": self.patrol.to_dict(),
            "follow": self.follow.to_dict(),
        }


def _is_empty_explicit_value(val: Any) -> bool:
    """Return True if an explicit `--config` preference value is empty/unset.

    Note: `0` and `False` are valid non-empty explicit values and return `False`.
    """
    if val is None:
        return True
    if isinstance(val, str):
        return not val.strip()
    if isinstance(val, (dict, list, tuple)):
        return len(val) == 0
    return False


def _is_empty_scalar_value(val: Any) -> bool:
    """Return True if an explicit scalar preference field is unset (`None` or blank string)."""
    return val is None or (isinstance(val, str) and not val.strip())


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


def _validate_confirm_map(raw: Any, *, source_label: str, skip_empty: bool = False) -> dict[str, str]:
    mapping = _require_str_mapping(raw, field_desc=f"{source_label} 中的 confirm")
    unknown = set(mapping.keys()) - VALID_CONFIRM_NODES
    if unknown:
        raise ValidationError(
            f"{source_label} 中的 confirm 包含未知节点：{sorted(unknown)}（不允许伪造键绕过不可关闭底线）"
        )
    out: dict[str, str] = {}
    for k, v in mapping.items():
        if skip_empty and _is_empty_scalar_value(v):
            continue
        if not isinstance(v, str) or v not in VALID_CONFIRM_SWITCH_VALUES:
            raise ValidationError(f"{source_label} 中的 confirm.{k}={v!r} 非法，仅允许 '开' 或 '关'")
        if k == "合并主分支" and v == "关":
            raise ValidationError(
                f"{source_label} 中的 confirm.合并主分支 不能为关（决定清单第 8 条：生产主分支合并与部署必须由人执行）"
            )
        out[k] = v
    return out


def _validate_gates_map(raw: Any, *, source_label: str, skip_empty: bool = False) -> dict[str, str]:
    mapping = _require_str_mapping(raw, field_desc=f"{source_label} 中的 gates")
    unknown = set(mapping.keys()) - VALID_GATES
    if unknown:
        raise ValidationError(f"{source_label} 中的 gates 包含未知卡点：{sorted(unknown)}")
    out: dict[str, str] = {}
    for k, v in mapping.items():
        if skip_empty and _is_empty_scalar_value(v):
            continue
        if not isinstance(v, str) or v not in VALID_GATE_VALUES:
            raise ValidationError(f"{source_label} 中的 gates.{k}={v!r} 非法，仅允许 '停' 或 '自动'")
        out[k] = v
    return out


def _validate_concurrency_map(raw: Any, *, source_label: str, skip_empty: bool = False) -> dict[str, int | None]:
    mapping = _require_str_mapping(raw, field_desc=f"{source_label} 中的 concurrency")
    unknown = set(mapping.keys()) - CONCURRENCY_FIELDS
    if unknown:
        raise ValidationError(f"{source_label} 中的 concurrency 包含未知字段：{sorted(unknown)}")
    out: dict[str, int | None] = {}
    for k, v in mapping.items():
        if skip_empty and _is_empty_scalar_value(v):
            continue
        out[k] = _require_optional_pos_int(v, f"{source_label}:concurrency.{k}")
    return out


def _validate_models_map(raw: Any, *, source_label: str, skip_empty: bool = False) -> dict[str, str | None]:
    mapping = _require_str_mapping(raw, field_desc=f"{source_label} 中的 models")
    unknown = set(mapping.keys()) - VALID_MODEL_ROLES
    if unknown:
        raise ValidationError(
            f"{source_label} 中的 models 包含未知角色键：{sorted(unknown)}（允许值：{list(MODEL_ROLE_KEYS)}）"
        )
    out: dict[str, str | None] = {}
    for k, v in mapping.items():
        if v is None:
            if not skip_empty:
                out[k] = None
            continue
        if not isinstance(v, str):
            raise ValidationError(f"{source_label} 中的 models.{k}={v!r} 非法：必须为字符串或 null")
        stripped = v.strip()
        if not stripped:
            if not skip_empty:
                out[k] = None
            continue
        out[k] = stripped
    return out


def _validate_patrol_map(raw: Any, *, source_label: str, skip_empty: bool = False) -> dict[str, int]:
    mapping = _require_str_mapping(raw, field_desc=f"{source_label} 中的 patrol")
    unknown = set(mapping.keys()) - PATROL_FIELDS
    if unknown:
        raise ValidationError(f"{source_label} 中的 patrol 包含未知字段：{sorted(unknown)}")
    out: dict[str, int] = {}
    for k, v in mapping.items():
        if skip_empty and _is_empty_scalar_value(v):
            continue
        fpath = f"{source_label}:patrol.{k}"
        if k == "grace_seconds":
            out[k] = _require_int(v, fpath, min_value=0)
        elif k == "context_pct":
            out[k] = _require_int(v, fpath, min_value=1, max_value=100)
        else:
            out[k] = _require_int(v, fpath, min_value=1)
    return out


def _validate_follow_map(raw: Any, *, source_label: str, skip_empty: bool = False) -> dict[str, Any]:
    mapping = _require_str_mapping(raw, field_desc=f"{source_label} 中的 follow")
    unknown = set(mapping.keys()) - FOLLOW_FIELDS
    if unknown:
        raise ValidationError(f"{source_label} 中的 follow 包含未知字段：{sorted(unknown)}")
    out: dict[str, Any] = {}
    for k, v in mapping.items():
        if skip_empty and (
            _is_empty_explicit_value(v) if k == "readonly_probe_hints" else _is_empty_scalar_value(v)
        ):
            continue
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
                f"{source_label} 不允许配置 concurrency（并发上限仅允许在本机个人层配置，跨全部需求共享全局并发池）"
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


def extract_legacy_json_preferences(
    raw_config: Mapping[str, Any],
    *,
    explicit: bool = False,
    source_label: str = ".loop-config.json",
) -> tuple[dict[str, Any], bool]:
    """Extract and validate known preference fields from legacy/explicit `.loop-config.json`.

    Infrastructure keys (`owner`, `repos`, `repos_config`, `forge`, `host`, `scheme`, `repo_dirs`, etc.)
    are ignored without raising unknown-key errors. Invalid values on declared preference fields still
    fail closed with `ValidationError`.

    When `explicit=True`, empty/unset values (`None`, blank strings, `{}`, `[]`) are skipped so they
    do not clobber personal/repo `preferences.yaml`; `0` and `False` are preserved as valid overrides.

    Returns `(normalized_patch, has_explicit_patrol_grace)`.
    """
    if not isinstance(raw_config, Mapping):
        raise ValidationError(f"{source_label} 根节点必须为对象")

    out: dict[str, Any] = {}
    has_explicit_grace = False

    if "confirm" in raw_config:
        val = raw_config["confirm"]
        if not (explicit and _is_empty_explicit_value(val)):
            if val is not None:
                parsed = _validate_confirm_map(val, source_label=source_label, skip_empty=explicit)
                if parsed or not explicit:
                    out["confirm"] = parsed

    if "gates" in raw_config:
        val = raw_config["gates"]
        if not (explicit and _is_empty_explicit_value(val)):
            if val is not None:
                parsed = _validate_gates_map(val, source_label=source_label, skip_empty=explicit)
                if parsed or not explicit:
                    out["gates"] = parsed

    if "retro" in raw_config:
        val = raw_config["retro"]
        if not (explicit and _is_empty_scalar_value(val)):
            if val is not None:
                out["retro"] = _require_bool(val, f"{source_label}:retro")

    if "prod_verify" in raw_config:
        val = raw_config["prod_verify"]
        if not (explicit and _is_empty_scalar_value(val)):
            if val is not None:
                out["prod_verify"] = _require_bool(val, f"{source_label}:prod_verify")

    if "review_limit" in raw_config:
        val = raw_config["review_limit"]
        if not (explicit and _is_empty_scalar_value(val)):
            out["review_limit"] = _require_optional_pos_int(val, f"{source_label}:review_limit")

    conc_patch: dict[str, int | None] = {}
    for flat_key in ("max_mainline_sessions", "max_follow_sessions"):
        if flat_key in raw_config:
            val = raw_config[flat_key]
            if explicit and _is_empty_scalar_value(val):
                continue
            conc_patch[flat_key] = _require_optional_pos_int(val, f"{source_label}:{flat_key}")
    if "concurrency" in raw_config:
        val = raw_config["concurrency"]
        if not (explicit and _is_empty_explicit_value(val)):
            if val is not None:
                conc_patch.update(
                    _validate_concurrency_map(val, source_label=source_label, skip_empty=explicit)
                )
    if conc_patch:
        out["concurrency"] = conc_patch

    if "models" in raw_config:
        val = raw_config["models"]
        if not (explicit and _is_empty_explicit_value(val)):
            if val is not None:
                parsed_models = _validate_models_map(val, source_label=source_label, skip_empty=explicit)
                if parsed_models or not explicit:
                    out["models"] = parsed_models

    patrol_patch: dict[str, int] = {}
    if "patrol_grace_seconds" in raw_config:
        val = raw_config["patrol_grace_seconds"]
        if val is not None and not (explicit and _is_empty_scalar_value(val)):
            patrol_patch["grace_seconds"] = _require_int(
                val, f"{source_label}:patrol_grace_seconds", min_value=0
            )
            has_explicit_grace = True
    if "patrol" in raw_config:
        val = raw_config["patrol"]
        if not (explicit and _is_empty_explicit_value(val)):
            if val is not None:
                nested_patrol = _validate_patrol_map(val, source_label=source_label, skip_empty=explicit)
                if "grace_seconds" in nested_patrol:
                    has_explicit_grace = True
                patrol_patch.update(nested_patrol)
    if patrol_patch:
        out["patrol"] = patrol_patch

    if "follow" in raw_config:
        val = raw_config["follow"]
        if not (explicit and _is_empty_explicit_value(val)):
            if val is not None:
                parsed_follow = _validate_follow_map(val, source_label=source_label, skip_empty=explicit)
                if parsed_follow or not explicit:
                    out["follow"] = parsed_follow

    return out, has_explicit_grace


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
    """Read-only scan of `<loop_home>` top-level entries and `methods/`/`templates/`/`handoff/` trees.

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
    raw_repos = config.get("repos")
    if not isinstance(raw_repos, list):
        return []
    seen: list[str] = []
    for r in raw_repos:
        if isinstance(r, str) and r.strip():
            name = r.strip()
            if name not in seen:
                seen.append(name)
    return seen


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
