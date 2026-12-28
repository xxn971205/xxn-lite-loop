"""5.7 Layered YAML config resolution, conflict tracking, runtime hydration, plan auto-transcription, and `loop config`."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .redact_vocab import load_redact_yaml_union, read_outbound_config
from .repo_dot_loop import (
    outbound_config_path,
    lookup_repo_dir_in_config, _loop_worktree_root, _norm_path, _unique_config_repos,
    discover_mapped_repo_dirs, discover_repo_dir, hints_sources, resolve_repo_dot_loop_file,
)
from .config_schema import (
    DEFAULT_CONFIRM,
    DEFAULT_GATES,
    DEPRECATED_CONFIRM_NODES,
    MODEL_ROLE_GUIDANCE,
    MODEL_ROLE_KEYS,
    TIER_PLAN_PRESETS,
    UNCLOSABLE_BASELINES,
    ConcurrencyPreferences,
    EffectivePreferences,
    FollowPreferences,
    ModelCandidate,
    PatrolPreferences,
    _merge_repo_targets,
    copy_tier_plan_presets,
    load_preferences_file,
    reject_legacy_json_preferences,
    validate_repos_config_flags,
    serialize_model_slot_value,
    validate_loop_home_layout,
)
from .design_validate import ValidationError, check_no_host_call_table
from .paths import active_loop_home, decode_repo_path, is_windows_style_path
from .skills_catalog import inspect_methods_overrides, summarize_hints_sources

__all__ = [
    "ConfigConflict",
    "GENERIC_RULE_ISOLATION_GUIDANCE",
    "HINTS_ADVISORY_NOTICE",
    "LayeredConfigResult",
    "apply_plan_defaults",
    "cmd_config",
    "discover_mapped_repo_dirs",
    "format_config_check_text",
    "format_config_plan_defaults_text",
    "format_config_show_text",
    "hydrate_runtime_config",
    "maybe_apply_plan_preferences",
    "resolve_ci_pending_grace_seconds_for_issue",
    "resolve_layered_config",
    "resolve_patrol_grace_seconds_for_issue",
    "resolve_patrol_grace_seconds_map",
    "resolve_repo_dir_for_issue",
]

HINTS_ADVISORY_NOTICE: str = "提示词（hints.md）仅作提醒，可能会漏；与 Loop 规范或工程规范冲突时一律让位。"

GENERIC_RULE_ISOLATION_GUIDANCE: str = (
    "建议将 Loop 本机根目录（默认 ~/.xxn-loop 或 %USERPROFILE%\\.xxn-loop，或自定义 XXN_LOOP_HOME）"
    "加入宿主全局个人规则排除名单；在 Loop 会话内，凡宿主全局个人规则与 Loop 规范或工程规范冲突处，"
    "一律让位于 Loop 规范与工程规范。"
)


def _json_safe(val: Any) -> Any:
    if isinstance(val, ModelCandidate):
        return val.to_dict()
    if isinstance(val, tuple):
        return [_json_safe(x) for x in val]
    if isinstance(val, list):
        return [_json_safe(x) for x in val]
    if isinstance(val, dict):
        return {k: _json_safe(v) for k, v in val.items()}
    return val


@dataclass(frozen=True)
class ConfigConflict:
    key: str
    personal: Any
    repo: Any
    effective: Any
    winner: str = "repo"

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "personal": _json_safe(self.personal),
            "repo": _json_safe(self.repo),
            "effective": _json_safe(self.effective),
            "winner": self.winner,
        }


@dataclass(frozen=True)
class LayeredConfigResult:
    effective: EffectivePreferences
    conflicts: tuple[ConfigConflict, ...]
    sources: dict[str, dict[str, Any]]
    has_personal_preferences: bool
    has_repo_preferences: bool
    explicit_patrol_grace_seconds: int | None
    hints: list[dict[str, str]]
    hints_errors: tuple[str, ...]
    hints_notice: str = HINTS_ADVISORY_NOTICE
    rule_isolation: str = GENERIC_RULE_ISOLATION_GUIDANCE
    loop_home: str | None = None
    repo_dir: str | None = None
    explicit_patrol_ci_pending_grace_seconds: int | None = None
    personal_patch: dict[str, Any] = field(default_factory=dict)
    repo_patch: dict[str, Any] = field(default_factory=dict)
    deprecation_notices: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "loop_home": self.loop_home,
            "repo_dir": self.repo_dir,
            "effective": self.effective.to_dict(),
            "conflicts": [c.to_dict() for c in self.conflicts],
            "sources": {k: dict(v) for k, v in self.sources.items()},
            "has_personal_preferences": self.has_personal_preferences,
            "has_repo_preferences": self.has_repo_preferences,
            "explicit_patrol_grace_seconds": self.explicit_patrol_grace_seconds,
            "explicit_patrol_ci_pending_grace_seconds": self.explicit_patrol_ci_pending_grace_seconds,
            "hints": [dict(h) for h in self.hints],
            "hints_errors": list(self.hints_errors),
            "hints_notice": self.hints_notice,
            "rule_isolation": self.rule_isolation,
            "unclosable_baselines": [dict(b) for b in UNCLOSABLE_BASELINES],
            "tier_presets": copy_tier_plan_presets(),
            "deprecation_notices": list(self.deprecation_notices),
        }


def _local_home_path(resolved_home: str | None) -> Path | None:
    if not resolved_home:
        return None
    if os.name != "nt" and is_windows_style_path(resolved_home):
        return None
    return Path(resolved_home)


def _load_json_dict(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValidationError(f"无法读取配置文件 {path}: {exc}") from exc
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"配置文件 {path} JSON 解析失败: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValidationError(f"配置文件 {path} 根节点必须是 JSON 对象")
    return parsed


def _flatten_patch(patch: Mapping[str, Any]) -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for k, v in patch.items():
        if isinstance(v, Mapping):
            for sub_k, sub_v in v.items():
                flat[f"{k}.{sub_k}"] = sub_v
        else:
            flat[k] = v
    return flat


def _strip_deprecated_confirm_nodes(
    patch: Mapping[str, Any],
    *,
    scope_label: str,
) -> tuple[dict[str, Any], list[str]]:
    notices: list[str] = []
    cleaned: dict[str, Any] = dict(patch)
    raw_confirm = patch.get("confirm")
    if isinstance(raw_confirm, Mapping):
        kept_confirm: dict[str, str] = {}
        for node, val in raw_confirm.items():
            if node in DEPRECATED_CONFIRM_NODES:
                notices.append(
                    f"{scope_label}中的 confirm.{node} 已并入单一开关「需求设计」"
                    "（当前静默兼容保留校验通过，不再写入生效默认确认节点；请按需移除旧键，若需关闭阶段 2 确认请配置 confirm.需求设计）"
                )
            else:
                kept_confirm[node] = val
        if kept_confirm:
            cleaned["confirm"] = kept_confirm
        else:
            cleaned.pop("confirm", None)
    return cleaned, notices


def _apply_patch(state: dict[str, Any], patch: Mapping[str, Any]) -> None:
    for section in ("confirm", "gates", "concurrency", "models", "patrol", "follow"):
        if section in patch and isinstance(patch[section], Mapping):
            if section == "confirm":
                state[section].update(
                    {k: v for k, v in patch[section].items() if k not in DEPRECATED_CONFIRM_NODES}
                )
            else:
                state[section].update(patch[section])
    for scalar in ("retro", "prod_verify", "review_limit"):
        if scalar in patch:
            state[scalar] = patch[scalar]


def _get_effective_leaf(eff: EffectivePreferences, dotted_key: str) -> Any:
    if "." not in dotted_key:
        return getattr(eff, dotted_key)
    section, sub = dotted_key.split(".", 1)
    if section == "confirm":
        return eff.confirm.get(sub)
    if section == "gates":
        return eff.gates.get(sub)
    if section == "models":
        return eff.models.get(sub)
    if section == "concurrency":
        return getattr(eff.concurrency, sub)
    if section == "patrol":
        return getattr(eff.patrol, sub)
    if section == "follow":
        return getattr(eff.follow, sub)
    return None


def _append_unique(items: list[str], value: str) -> None:
    if value not in items:
        items.append(value)


def _load_hints_safely(
    *,
    repo_dir: Path | None = None,
    loop_home: Path | None = None,
) -> tuple[list[dict[str, str]], list[str]]:
    """Fault-tolerant reader & validator for repo/personal `hints.md` (never raises on bad UTF-8 or IO error)."""
    entries: list[dict[str, str]] = []
    errors: list[str] = []
    seen: set[Path] = set()
    for _, source, _, path in hints_sources(repo_dir, loop_home):
        if path is None:
            continue
        resolved = _norm_path(path)
        if resolved in seen:
            continue
        try:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8").strip()
        except (UnicodeDecodeError, OSError) as exc:
            seen.add(resolved)
            errors.append(f"提示词文件 {path} 无法按 UTF-8 读取：{exc}")
            continue
        seen.add(resolved)
        if not text:
            continue
        entries.append({"source": source, "path": str(path), "content": text})
        for msg in check_no_host_call_table(text):
            errors.append(f"提示词文件 {path} 未通过校验：{msg}")
    return entries, errors


def resolve_repo_dir_for_issue(
    config: Mapping[str, Any] | None,
    issue_ref: str | None = None,
    *,
    target_repo: str | None = None,
    explicit_repo_dir: str | Path | None = None,
    cwd: str | Path | None = None,
    loop_home: str | Path | None = None,
    discover_from_cwd: bool = False,
) -> Path | None:
    """Locate the repo via an explicit path, the target repo, or optional cwd discovery."""
    if explicit_repo_dir is not None and str(explicit_repo_dir).strip():
        return Path(str(explicit_repo_dir).strip())

    unique_repos = _unique_config_repos(config)
    main_repo: str | None = None
    if isinstance(target_repo, str) and target_repo.strip():
        main_repo = target_repo.strip()
    elif isinstance(issue_ref, str) and "#" in issue_ref:
        main_repo = issue_ref.rsplit("#", 1)[0].strip() or None
    elif len(unique_repos) == 1:
        main_repo = unique_repos[0]
    elif len(unique_repos) >= 2:
        return None

    mapped = lookup_repo_dir_in_config(config, main_repo) if isinstance(config, Mapping) and main_repo else None
    if not discover_from_cwd or cwd is None:
        return mapped

    home_path = _local_home_path(str(loop_home) if loop_home is not None else None)
    if home_path is not None:
        worktree = _loop_worktree_root(_norm_path(Path(cwd)), _norm_path(home_path))
        if worktree is not None:
            if main_repo is None or decode_repo_path(worktree.name) == main_repo:
                return discover_repo_dir(cwd, home_path) or mapped
            return mapped
    if mapped is not None or len(unique_repos) > 1:
        return mapped
    return discover_repo_dir(cwd, home_path)


def resolve_layered_config(
    *,
    loop_home: str | Path | None = None,
    repo_dir: str | Path | None = None,
    include_hints: bool = False,
    env: Mapping[str, str] | None = None,
) -> LayeredConfigResult:
    """Resolve 5.7 preferences across YAML layers (low -> high):

    1. Built-in 5.7 defaults
    2. Personal `<loop_home>/preferences.yaml`
    3. Repo `<repo_dir>/.xxn-loop/preferences.yaml` (beats personal; conflicts recorded)
    """
    resolved_home = str(loop_home) if loop_home is not None else active_loop_home(env=env)
    home_path = _local_home_path(resolved_home)
    resolved_repo_dir = Path(repo_dir) if repo_dir is not None else None

    state: dict[str, Any] = {
        "confirm": dict(DEFAULT_CONFIRM),
        "gates": dict(DEFAULT_GATES),
        "retro": True,
        "prod_verify": False,
        "review_limit": None,
        "concurrency": ConcurrencyPreferences().to_dict(),
        "models": {k: None for k in MODEL_ROLE_KEYS},
        "patrol": PatrolPreferences().to_dict(),
        "follow": {
            "poll_interval_minutes": 15,
            "work_hours": "09:00-20:00",
            "workdays_only": True,
            "readonly_probe_hints": (),
        },
    }

    has_explicit_grace = False
    has_explicit_ci_grace = False
    sources: dict[str, dict[str, Any]] = {
        "defaults": {"path": None, "exists": True, "applied": True},
        "personal_yaml": {"path": None, "exists": False, "applied": False},
        "repo_yaml": {"path": None, "exists": False, "applied": False},
    }

    # Tier 2: Personal `<loop_home>/preferences.yaml`
    personal_patch: dict[str, Any] = {}
    personal_declared: dict[str, Any] = {}
    deprecation_notices: list[str] = []
    has_personal = False
    if home_path is not None:
        personal_path = home_path / "preferences.yaml"
        has_personal = personal_path.is_file()
        sources["personal_yaml"] = {"path": str(personal_path), "exists": has_personal, "applied": has_personal}
        if has_personal:
            raw_personal = load_preferences_file(personal_path, scope="personal")
            personal_patch, p_notices = _strip_deprecated_confirm_nodes(raw_personal, scope_label="个人偏好")
            for n in p_notices:
                _append_unique(deprecation_notices, n)
            personal_declared = _flatten_patch(personal_patch)
            _apply_patch(state, personal_patch)
            if "patrol" in personal_patch:
                if "grace_seconds" in personal_patch["patrol"]:
                    has_explicit_grace = True
                if "ci_pending_grace_seconds" in personal_patch["patrol"]:
                    has_explicit_ci_grace = True

    # Tier 3: Repo `<repo_dir>/.xxn-loop/preferences.yaml` (repo beats personal)
    repo_patch: dict[str, Any] = {}
    repo_declared: dict[str, Any] = {}
    has_repo = False
    repo_path = resolve_repo_dot_loop_file(resolved_repo_dir, "preferences.yaml", loop_home=home_path)
    if repo_path is not None:
        has_repo = repo_path.is_file()
        sources["repo_yaml"] = {"path": str(repo_path), "exists": has_repo, "applied": has_repo}
        if has_repo:
            raw_repo = load_preferences_file(repo_path, scope="repo")
            repo_patch, r_notices = _strip_deprecated_confirm_nodes(raw_repo, scope_label="工程偏好")
            for n in r_notices:
                _append_unique(deprecation_notices, n)
            repo_declared = _flatten_patch(repo_patch)
            _apply_patch(state, repo_patch)
            if "patrol" in repo_patch:
                if "grace_seconds" in repo_patch["patrol"]:
                    has_explicit_grace = True
                if "ci_pending_grace_seconds" in repo_patch["patrol"]:
                    has_explicit_ci_grace = True

    effective = EffectivePreferences(
        confirm=dict(state["confirm"]),
        gates=dict(state["gates"]),
        retro=bool(state["retro"]),
        prod_verify=bool(state["prod_verify"]),
        review_limit=state["review_limit"],
        concurrency=ConcurrencyPreferences(**state["concurrency"]),
        models={k: state["models"].get(k) for k in MODEL_ROLE_KEYS},
        patrol=PatrolPreferences(**state["patrol"]),
        follow=FollowPreferences(
            poll_interval_minutes=state["follow"]["poll_interval_minutes"],
            work_hours=state["follow"]["work_hours"],
            workdays_only=state["follow"]["workdays_only"],
            readonly_probe_hints=tuple(state["follow"]["readonly_probe_hints"]),
        ),
    )

    conflicts: list[ConfigConflict] = []
    for dotted_key in sorted(set(personal_declared) & set(repo_declared)):
        p_val = personal_declared[dotted_key]
        r_val = repo_declared[dotted_key]
        if p_val != r_val:
            conflicts.append(
                ConfigConflict(
                    key=dotted_key,
                    personal=p_val,
                    repo=r_val,
                    effective=_get_effective_leaf(effective, dotted_key),
                    winner="repo",
                )
            )

    if include_hints:
        hints, hints_err_list = _load_hints_safely(repo_dir=resolved_repo_dir, loop_home=home_path)
        hints_errors = tuple(hints_err_list)
    else:
        hints = []
        hints_errors = ()

    return LayeredConfigResult(
        effective=effective,
        conflicts=tuple(conflicts),
        sources=sources,
        has_personal_preferences=has_personal,
        has_repo_preferences=has_repo,
        explicit_patrol_grace_seconds=(effective.patrol.grace_seconds if has_explicit_grace else None),
        explicit_patrol_ci_pending_grace_seconds=(
            effective.patrol.ci_pending_grace_seconds if has_explicit_ci_grace else None
        ),
        hints=hints,
        hints_errors=hints_errors,
        hints_notice=HINTS_ADVISORY_NOTICE,
        rule_isolation=GENERIC_RULE_ISOLATION_GUIDANCE,
        loop_home=resolved_home,
        repo_dir=str(resolved_repo_dir) if resolved_repo_dir is not None else None,
        personal_patch=personal_patch,
        repo_patch=repo_patch,
        deprecation_notices=tuple(deprecation_notices),
    )


def hydrate_runtime_config(
    config: dict[str, Any],
    *,
    config_explicit: bool,
    config_path: str | Path | None = None,
    repo_dir: str | Path | None = None,
    target_repo: str | None = None,
    issue_ref: str | None = None,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> LayeredConfigResult:
    """Validate infrastructure-only `.loop-config.json` and hydrate runtime `config` dict in place from YAML layers."""
    del config_explicit
    source_label = str(config_path) if config_path is not None else ".loop-config.json"
    validate_repos_config_flags(config)
    reject_legacy_json_preferences(config, source_label=source_label)

    resolved_home = active_loop_home(env=env)
    resolved_repo = resolve_repo_dir_for_issue(
        config, issue_ref, target_repo=target_repo, explicit_repo_dir=repo_dir,
        cwd=cwd, loop_home=resolved_home, discover_from_cwd=True,
    )
    result = resolve_layered_config(
        loop_home=resolved_home, repo_dir=resolved_repo, include_hints=False, env=env,
    )

    eff = result.effective
    non_empty_models = {k: serialize_model_slot_value(v) for k, v in eff.models.items() if k != "subagent" and v is not None}
    if non_empty_models or "models" in config:
        config["models"] = non_empty_models

    concurrency = eff.concurrency.to_dict()
    for key, limit in concurrency.items():
        if limit is not None or key in config:
            config[key] = limit
    if "concurrency" in config:
        config["concurrency"] = concurrency

    config["patrol"] = eff.patrol.to_dict()
    config["follow"] = eff.follow.to_dict()
    if result.explicit_patrol_grace_seconds is not None:
        config["patrol_grace_seconds"] = result.explicit_patrol_grace_seconds

    config["preferences"] = eff.to_dict()
    config["config_conflicts"] = [c.to_dict() for c in result.conflicts]
    config["config_sources"] = {k: dict(v) for k, v in result.sources.items()}
    return result


def resolve_ci_pending_grace_seconds_for_issue(
    config: Mapping[str, Any],
    issue_ref: str,
    *,
    loop_home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Resolve effective `patrol.ci_pending_grace_seconds` for a specific issue's repository."""
    patrol_cfg = config.get("patrol") if isinstance(config.get("patrol"), Mapping) else {}
    raw_grace = patrol_cfg.get("ci_pending_grace_seconds")
    fallback = (
        int(raw_grace)
        if isinstance(raw_grace, int) and not isinstance(raw_grace, bool) and 0 <= raw_grace <= 3600
        else PatrolPreferences.ci_pending_grace_seconds
    )
    resolved_home = str(loop_home) if loop_home is not None else active_loop_home(env=env)
    resolved_repo = resolve_repo_dir_for_issue(config, issue_ref, loop_home=resolved_home, discover_from_cwd=False)
    layered = resolve_layered_config(
        loop_home=resolved_home, repo_dir=resolved_repo, include_hints=False, env=env,
    )
    if layered.explicit_patrol_ci_pending_grace_seconds is not None:
        return layered.explicit_patrol_ci_pending_grace_seconds
    return fallback


def resolve_patrol_grace_seconds_for_issue(
    config: Mapping[str, Any],
    issue_ref: str,
    *,
    ignore_grace: bool = False,
    loop_home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Resolve effective `patrol.grace_seconds` for a specific issue's repository without cross-repo leakage."""
    if ignore_grace:
        return 0
    if "patrol_grace_seconds" in config and config["patrol_grace_seconds"] is not None:
        fallback = int(config["patrol_grace_seconds"])
    else:
        patrol_cfg = config.get("patrol") if isinstance(config.get("patrol"), Mapping) else {}
        raw_grace = patrol_cfg.get("grace_seconds")
        fallback = int(raw_grace) if isinstance(raw_grace, int) and not isinstance(raw_grace, bool) else 120
    resolved_home = str(loop_home) if loop_home is not None else active_loop_home(env=env)
    resolved_repo = resolve_repo_dir_for_issue(config, issue_ref, loop_home=resolved_home, discover_from_cwd=False)
    layered = resolve_layered_config(
        loop_home=resolved_home, repo_dir=resolved_repo, include_hints=False, env=env,
    )
    return layered.explicit_patrol_grace_seconds if layered.explicit_patrol_grace_seconds is not None else fallback


def resolve_patrol_grace_seconds_map(
    config: Mapping[str, Any],
    issue_refs: Sequence[str],
    *,
    ignore_grace: bool = False,
    loop_home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, int]:
    """Pre-resolve and validate `patrol.grace_seconds` for all target issues (deduped by repo) before patrol writes."""
    by_repo: dict[str, int] = {}
    out: dict[str, int] = {}
    for ref in issue_refs:
        repo_key = ref.rsplit("#", 1)[0].strip() if "#" in ref else ""
        if repo_key not in by_repo:
            by_repo[repo_key] = resolve_patrol_grace_seconds_for_issue(
                config, ref, loop_home=loop_home, env=env
            )
        out[ref] = 0 if ignore_grace else by_repo[repo_key]
    return out


def _overlay_plan_patch(base: dict[str, Any], patch: Mapping[str, Any] | None) -> None:
    if not isinstance(patch, Mapping):
        return
    for dict_key in ("gates", "confirm"):
        sub = patch.get(dict_key)
        if isinstance(sub, Mapping):
            if dict_key == "confirm":
                filtered = {k: v for k, v in sub.items() if k not in DEPRECATED_CONFIRM_NODES}
                base[dict_key] = {**base.get(dict_key, {}), **filtered}
            else:
                base[dict_key] = {**base.get(dict_key, {}), **sub}
    for scalar_key in ("retro", "prod_verify", "review_limit", "mainline_merge"):
        if scalar_key in patch:
            base[scalar_key] = patch[scalar_key]


def apply_plan_defaults(
    meta: Mapping[str, Any],
    *,
    effective: EffectivePreferences | None = None,
    tier: str | None = None,
    personal_patch: Mapping[str, Any] | None = None,
    repo_patch: Mapping[str, Any] | None = None,
    repo_dir: str | Path | None = None,
    loop_home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Fill undeclared `plan` fields from tier presets and/or layered preferences.

    When `tier` is a valid preset tier (`直行`/`定型`/`实证`), layers strictly per D4.1:
    `TIER_PLAN_PRESETS[tier]` < explicit personal YAML keys < explicit repo YAML keys < explicit `meta` keys.
    Never overwrites keys explicitly declared in `meta` (including explicit `None`).
    """
    out = dict(meta)
    if isinstance(tier, str) and tier in TIER_PLAN_PRESETS:
        preset = TIER_PLAN_PRESETS[tier]
        base: dict[str, Any] = {
            "gates": dict(preset["gates"]),
            "confirm": dict(preset["confirm"]),
            "retro": bool(preset["retro"]),
            "prod_verify": bool(preset["prod_verify"]),
            "review_limit": preset.get("review_limit"),
        }
        if "mainline_merge" in preset:
            base["mainline_merge"] = bool(preset["mainline_merge"])
        if personal_patch is None and repo_patch is None and effective is None and (loop_home is not None or repo_dir is not None):
            layered_tmp = resolve_layered_config(loop_home=loop_home, repo_dir=repo_dir, include_hints=False, env=env)
            _overlay_plan_patch(base, layered_tmp.personal_patch)
            _overlay_plan_patch(base, layered_tmp.repo_patch)
        else:
            _overlay_plan_patch(base, personal_patch)
            _overlay_plan_patch(base, repo_patch)
        if base["review_limit"] is None:
            base["review_limit"] = preset.get("review_limit")
    else:
        eff = (
            effective
            if effective is not None
            else resolve_layered_config(loop_home=loop_home, repo_dir=repo_dir, include_hints=False, env=env).effective
        )
        base = {
            "gates": dict(eff.gates),
            "confirm": dict(eff.confirm),
            "retro": eff.retro,
            "prod_verify": eff.prod_verify,
            "review_limit": eff.review_limit,
        }

    if "gates" not in out:
        out["gates"] = dict(base["gates"])
    elif isinstance(out["gates"], dict):
        merged_gates = dict(base["gates"])
        merged_gates.update(out["gates"])
        out["gates"] = merged_gates

    if "confirm" not in out:
        out["confirm"] = dict(base["confirm"])
    elif isinstance(out["confirm"], dict):
        merged_confirm = dict(base["confirm"])
        merged_confirm.update(out["confirm"])
        out["confirm"] = merged_confirm

    if "retro" not in out:
        out["retro"] = base["retro"]
    if "prod_verify" not in out:
        out["prod_verify"] = base["prod_verify"]
    if "review_limit" not in out and base.get("review_limit") is not None:
        out["review_limit"] = base["review_limit"]
    if "mainline_merge" not in out and "mainline_merge" in base:
        out["mainline_merge"] = base["mainline_merge"]
    return out


def maybe_apply_plan_preferences(
    meta: dict[str, Any],
    *,
    config: Mapping[str, Any],
    issue_ref: str | None = None,
    repo_dir: str | Path | None = None,
    no_apply_preferences: bool = False,
    inherited_tier: str | None = None,
    loop_home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    stderr: Any = None,
) -> tuple[dict[str, Any], LayeredConfigResult | None]:
    """Auto-transcribe tier presets and/or layered YAML preferences into `plan` metadata.

    Layering order when an effective/inherited `tier` is present (D4.1 / P1-04):
    `TIER_PLAN_PRESETS[tier]` < explicit personal YAML keys < explicit repo YAML keys < explicit `plan` keys.
    Returns `(meta, None)` unchanged when `--no-apply-preferences` is set, OR when first plan has no `tier`
    and neither personal nor repo `preferences.yaml` exists.
    """
    if no_apply_preferences:
        return meta, None

    raw_tier = meta.get("tier")
    effective_tier: str | None = None
    if isinstance(raw_tier, str) and raw_tier in TIER_PLAN_PRESETS:
        effective_tier = raw_tier
    elif raw_tier is None and isinstance(inherited_tier, str) and inherited_tier in TIER_PLAN_PRESETS:
        effective_tier = inherited_tier

    resolved_home = str(loop_home) if loop_home is not None else active_loop_home(env=env)
    resolved_repo = resolve_repo_dir_for_issue(
        config,
        issue_ref,
        explicit_repo_dir=repo_dir,
        loop_home=resolved_home,
        discover_from_cwd=False,
    )

    layered = resolve_layered_config(
        loop_home=resolved_home,
        repo_dir=resolved_repo,
        include_hints=False,
        env=env,
    )
    has_yaml = bool(layered.has_personal_preferences or layered.has_repo_preferences)
    if effective_tier is None and not has_yaml:
        return meta, None

    if effective_tier is not None:
        updated = apply_plan_defaults(
            meta,
            tier=effective_tier,
            personal_patch=layered.personal_patch,
            repo_patch=layered.repo_patch,
        )
    else:
        updated = apply_plan_defaults(meta, effective=layered.effective)
    if layered.conflicts:
        err_stream = sys.stderr if stderr is None else stderr
        print(
            "[Loop 配置冲突提示] 以下偏好同时在个人配置与工程配置中声明，按规则以工程配置为准：",
            file=err_stream,
        )
        for item in layered.conflicts:
            print(
                f"  - {item.key}：个人={item.personal!r} -> 工程={item.repo!r}（生效={item.effective!r}）",
                file=err_stream,
            )
    return updated, layered


def _format_sources_lines(sources: Mapping[str, Mapping[str, Any]]) -> list[str]:
    labels = (
        ("defaults", "1. 内置默认基线"),
        ("personal_yaml", "2. 个人偏好 (preferences.yaml)"),
        ("repo_yaml", "3. 工程偏好 (.xxn-loop/preferences.yaml)"),
    )
    lines = ["配置来源（低 -> 高）："]
    for key, title in labels:
        info = sources.get(key) or {}
        state = "已生效" if info.get("applied") else ("存在未启用" if info.get("exists") else "未配置")
        path_note = f"（{info['path']}）" if info.get("path") else ""
        lines.append(f"  - {title}：{state}{path_note}")
    return lines


def _format_conflicts_lines(conflicts: list[dict[str, Any]]) -> list[str]:
    if not conflicts:
        return ["个人与工程配置冲突：无"]
    lines = ["个人与工程配置冲突（工程优先）："]
    for c in conflicts:
        lines.append(f"  - {c['key']}：个人={c['personal']!r} -> 工程={c['repo']!r}（生效={c['effective']!r}）")
    return lines


def _format_deprecation_notices_lines(notices: Sequence[str]) -> list[str]:
    items = [str(n) for n in notices if n]
    if not items:
        return []
    return ["已合并/废弃配置提示（非阻塞，静默兼容）：", *(f"  - {n}" for n in items)]


def _format_concurrency(effective: Mapping[str, Any]) -> str:
    return f"并发上限（concurrency）：{json.dumps(effective['concurrency'], ensure_ascii=False)}"


def format_config_show_text(payload: Mapping[str, Any]) -> str:
    eff = payload["effective"]
    lines: list[str] = [
        f"Loop 生效配置（loop_home={payload.get('loop_home') or '(未解析)'} | repo_dir={payload.get('repo_dir') or '(未指定)'}）",
        *_format_sources_lines(payload.get("sources") or {}),
        f"确认节点（confirm）：{json.dumps(eff['confirm'], ensure_ascii=False)}",
        f"入口卡点（gates）：{json.dumps(eff['gates'], ensure_ascii=False)}",
        f"复盘/生产验证/评审上限：retro={eff['retro']} | prod_verify={eff['prod_verify']} | review_limit={eff['review_limit']}",
        _format_concurrency(eff),
        f"角色模型（models）：{json.dumps(eff['models'], ensure_ascii=False)}",
        MODEL_ROLE_GUIDANCE["subagent"]["pairing_hint"],
        f"巡检阈值（patrol）：{json.dumps(eff['patrol'], ensure_ascii=False)}",
        f"跟进偏好（follow）：{json.dumps(eff['follow'], ensure_ascii=False)}",
        *_format_conflicts_lines(list(payload.get("conflicts") or [])),
        *_format_deprecation_notices_lines(list(payload.get("deprecation_notices") or [])),
        f"提示词说明：{payload.get('hints_notice', HINTS_ADVISORY_NOTICE)}",
        f"全局规则隔离：{payload.get('rule_isolation', GENERIC_RULE_ISOLATION_GUIDANCE)}",
        "五条不可关闭底线：",
        *(f"  - {b['name']}：{b['rule']}" for b in payload.get("unclosable_baselines") or UNCLOSABLE_BASELINES),
    ]
    tier_presets = payload.get("tier_presets")
    if isinstance(tier_presets, Mapping) and tier_presets:
        lines.append("按档位内置路线预设（只读，叠加顺序：档位预设 < 个人显式键 < 工程显式键 < 路线显式键）：")
        for t_name, t_cfg in tier_presets.items():
            lines.append(f"  - {t_name}：{json.dumps(t_cfg, ensure_ascii=False)}")
    return "\n".join(lines)


def format_config_plan_defaults_text(payload: Mapping[str, Any]) -> str:
    pd = payload["plan_defaults"]
    auto_cn = "已开启（检测到个人或工程 preferences.yaml）" if payload.get("auto_apply_active") else "未触发（零 preferences.yaml，含有效 tier 时按档位预设填充）"
    lines: list[str] = [
        f"Loop 路线默认抄录预览（自动抄录：{auto_cn}）",
        f"入口卡点（gates）：{json.dumps(pd['gates'], ensure_ascii=False)}",
        f"确认节点（confirm）：{json.dumps(pd['confirm'], ensure_ascii=False)}",
        f"复盘/生产验证/评审上限：retro={pd['retro']} | prod_verify={pd['prod_verify']} | review_limit={pd['review_limit']}",
        *_format_conflicts_lines(list(payload.get("conflicts") or [])),
        *_format_deprecation_notices_lines(list(payload.get("deprecation_notices") or [])),
        f"全局规则隔离：{payload.get('rule_isolation', GENERIC_RULE_ISOLATION_GUIDANCE)}",
    ]
    tier_presets = payload.get("tier_presets")
    if isinstance(tier_presets, Mapping) and tier_presets:
        lines.append("按档位内置路线预设（只读）：")
        for t_name, t_cfg in tier_presets.items():
            lines.append(f"  - {t_name}：{json.dumps(t_cfg, ensure_ascii=False)}")
    return "\n".join(lines)


def _format_methods_and_hints_lines(payload: Mapping[str, Any]) -> list[str]:
    lines: list[str] = []
    methods_ov = payload.get("methods_overrides")
    if isinstance(methods_ov, Mapping):
        total = int(methods_ov.get("total", 0))
        lines.append(f"随包方法论共 {total} 份，仅使用内置文件。")
    drift_warnings = list(payload.get("drift_warnings") or [])
    if drift_warnings:
        lines.append("方法论迁移提醒（只读非阻塞）：")
        lines.extend(f"  - {w}" for w in drift_warnings)
    hints_summary = payload.get("hints_summary")
    if isinstance(hints_summary, Mapping):
        states = []
        for key in ("repo", "repo_local", "personal"):
            entry = hints_summary.get(key)
            if not entry:
                continue
            state = "命中" if entry["active"] else ("空文件/不可读" if entry["exists"] else "未命中")
            states.append(f"{entry['source']}({entry['logical_path']})={state}")
        lines.append("提示词来源：" + " | ".join(states))
        if hints_summary.get("boundary"):
            lines.append(f"提示词边界：{hints_summary['boundary']}")
    return lines


def format_config_check_text(payload: Mapping[str, Any]) -> str:
    lines: list[str] = [
        f"Loop 配置与目录校验：{'通过' if payload.get('ok') else '失败'}",
        f"Loop 根目录：{payload.get('loop_home') or '(非法)'}",
        f"工程目录：{payload.get('repo_dir') or '(未指定)'}",
    ]
    if payload.get("effective"):
        lines.append(_format_concurrency(payload["effective"]))
        models = payload["effective"]["models"]
        lines.append(f"内环子代理（models.subagent）：{json.dumps(models['subagent'], ensure_ascii=False)}")
    layout_errs = list(payload.get("layout_errors") or [])
    config_errs = list(payload.get("config_errors") or [])
    hints_errs = list(payload.get("hints_errors") or [])
    if layout_errs:
        lines.extend(["目录命名异常：", *(f"  - {e}" for e in layout_errs)])
    if config_errs:
        lines.extend(["配置校验异常：", *(f"  - {e}" for e in config_errs)])
    if hints_errs:
        lines.extend(["提示词校验异常：", *(f"  - {e}" for e in hints_errs)])
    lines.extend(_format_conflicts_lines(list(payload.get("conflicts") or [])))
    lines.extend(_format_deprecation_notices_lines(list(payload.get("deprecation_notices") or [])))
    lines.extend(_format_methods_and_hints_lines(payload))
    lines.append(f"提示词说明：{payload.get('hints_notice', HINTS_ADVISORY_NOTICE)}")
    lines.append(f"全局规则隔离：{payload.get('rule_isolation', GENERIC_RULE_ISOLATION_GUIDANCE)}")
    lines.append(MODEL_ROLE_GUIDANCE["subagent"]["pairing_hint"])
    lines.append("五条不可关闭底线：")
    lines.extend(f"  - {b['name']}：{b['rule']}" for b in payload.get("unclosable_baselines") or UNCLOSABLE_BASELINES)
    return "\n".join(lines)


def diagnose_outbound(
    home: Path | None, cwd: Path, path: Path | None, *, explicit: bool, repo_dir: str | Path | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {"name": "outbound_redact", "ok": True, "drift_warnings": []}
    try:
        cfg = read_outbound_config(path)
        mapped = [p for _, p in discover_mapped_repo_dirs(cfg) if p.exists() or p.is_symlink()]
        current = Path(repo_dir) if repo_dir else discover_repo_dir(cwd, home)
        if current and (current.exists() or current.is_symlink()):
            mapped.append(current)
        load_redact_yaml_union(loop_home=home, repo_dirs=mapped)
        default = cfg.get("outbound_redact", "public")
        result["default"] = default
        result["repos"] = {k: v.get("outbound_redact", default) for k, v in cfg.get("repos_config", {}).items()}
        local = cwd / ".loop-config.json"
        personal = home / ".loop-config.json" if home else None
        if not explicit and personal and personal.is_file() and local.is_file() and local != personal:
            other = local if path == personal else personal
            try:
                alt = read_outbound_config(other)
                alt_default = alt.get("outbound_redact", "public")
                different = default != alt_default or {
                    k.casefold(): v for k, v in result["repos"].items() if v != default
                } != {
                    k.casefold(): v["outbound_redact"] for k, v in alt.get("repos_config", {}).items()
                    if v.get("outbound_redact", alt_default) != alt_default
                }
            except ValidationError:
                different = True
            if different:
                source = "<loop_home>" if path == personal else "cwd"
                result["drift_warnings"].append(f"outbound_redact 配置漂移，运行态以 {source}/.loop-config.json 为准")
    except (ValueError, OSError) as exc:
        result.update(ok=False, error=str(exc))
    return result


def _resolve_cli_json_paths(args: argparse.Namespace, home_path: Path | None) -> tuple[bool, Path | None, Path | None]:
    env_cfg = (os.environ.get("LOOP_CONFIG") or "").strip()
    explicit_flag = bool(getattr(args, "_config_explicit", False))
    config_explicit = explicit_flag or bool(env_cfg)
    if explicit_flag:
        explicit_cfg_path: Path | None = Path(getattr(args, "config", ".loop-config.json"))
    elif env_cfg:
        explicit_cfg_path = Path(env_cfg)
    else:
        explicit_cfg_path = None
    if config_explicit:
        return True, explicit_cfg_path, explicit_cfg_path
    return False, None, outbound_config_path(home_path, Path.cwd(), fake=getattr(args, "forge", None) == "fake")


def cmd_config(args: argparse.Namespace) -> int:
    """5.7 Read-only offline CLI handler for `loop config show|check|plan-defaults`."""
    action = str(getattr(args, "action", "show"))
    as_json = bool(getattr(args, "json", False))
    explicit_repo_arg = getattr(args, "repo_dir", None)
    cwd = Path.cwd()

    if action == "check":
        layout_errors: list[str] = []
        config_errors: list[str] = []
        hints_errors: list[str] = []
        deprecation_notices: list[str] = []
        conflicts_out: list[dict[str, Any]] = []
        seen_conflict_keys: set[tuple[Any, ...]] = set()
        resolved_home: str | None = None
        resolved_repo: Path | None = None
        layered: LayeredConfigResult | None = None

        try:
            resolved_home = active_loop_home()
        except ValueError as exc:
            config_errors.append(str(exc))

        home_path = _local_home_path(resolved_home)
        config_explicit, explicit_cfg_path, active_json_path = _resolve_cli_json_paths(args, home_path)
        active_json_data: dict[str, Any] | None = None

        if resolved_home is not None:
            layout_errors.extend(validate_loop_home_layout(resolved_home))
            if active_json_path is not None:
                if active_json_path.is_file():
                    try:
                        active_json_data = _load_json_dict(active_json_path)
                        validate_repos_config_flags(active_json_data)
                        reject_legacy_json_preferences(active_json_data, source_label=str(active_json_path))
                    except (ValidationError, ValueError, OSError) as exc:
                        _append_unique(config_errors, str(exc))
                else:
                    _append_unique(config_errors, f"config file not found: {active_json_path}")

            if isinstance(explicit_repo_arg, str) and explicit_repo_arg.strip():
                resolved_repo = Path(explicit_repo_arg.strip())
                check_targets: list[tuple[str | None, Path | None]] = [(None, resolved_repo)]
            else:
                cwd_repo = discover_repo_dir(cwd, home_path)
                mapped_repos = discover_mapped_repo_dirs(active_json_data)
                merged = _merge_repo_targets(cwd_repo, mapped_repos)
                check_targets = [(rn, rp) for rn, rp in merged] if merged else [(None, None)]
                resolved_repo = cwd_repo if cwd_repo is not None else (mapped_repos[0][1] if len(mapped_repos) == 1 else None)

            for rname, rpath in check_targets:
                try:
                    res = resolve_layered_config(
                        loop_home=resolved_home,
                        repo_dir=rpath,
                        include_hints=True,
                    )
                    if layered is None:
                        layered = res
                    for he in res.hints_errors:
                        _append_unique(hints_errors, he)
                    for dn in res.deprecation_notices:
                        _append_unique(deprecation_notices, dn)
                    for c in res.conflicts:
                        cd = c.to_dict()
                        sig = (cd["key"], json.dumps(cd["personal"], sort_keys=True, ensure_ascii=False), json.dumps(cd["repo"], sort_keys=True, ensure_ascii=False))
                        if sig not in seen_conflict_keys:
                            seen_conflict_keys.add(sig)
                            conflicts_out.append(cd)
                except (ValidationError, ValueError, OSError) as exc:
                    msg = str(exc)
                    if rname and rpath is not None and str(rpath) in msg:
                        msg = f"[{rname}] {msg}"
                    _append_unique(config_errors, msg)
                    _, h_errs = _load_hints_safely(repo_dir=rpath, loop_home=home_path)
                    for he in h_errs:
                        _append_unique(hints_errors, he)

        outbound = diagnose_outbound(home_path, cwd, active_json_path, explicit=config_explicit, repo_dir=explicit_repo_arg)
        if not outbound["ok"]:
            _append_unique(config_errors, outbound["error"])
        ok = not (layout_errors or config_errors or hints_errors)
        if config_errors:
            layered = None
        methods_overrides = inspect_methods_overrides(loop_home=resolved_home)
        hints_summary = summarize_hints_sources(repo_dir=resolved_repo, loop_home=resolved_home)
        payload: dict[str, Any] = {
            "ok": ok,
            "action": "check",
            "subagent_guidance": MODEL_ROLE_GUIDANCE["subagent"]["pairing_hint"],
            "loop_home": resolved_home,
            "repo_dir": str(resolved_repo) if resolved_repo is not None else None,
            "layout_errors": layout_errors,
            "config_errors": config_errors,
            "hints_errors": hints_errors,
            "conflicts": conflicts_out,
            "deprecation_notices": deprecation_notices,
            "unclosable_baselines": [dict(b) for b in UNCLOSABLE_BASELINES],
            "hints_notice": HINTS_ADVISORY_NOTICE,
            "rule_isolation": GENERIC_RULE_ISOLATION_GUIDANCE,
            "effective": layered.effective.to_dict() if layered is not None else None,
            "sources": {k: dict(v) for k, v in layered.sources.items()} if layered is not None else {},
            "methods_overrides": methods_overrides,
            "outbound_redact": outbound,
            "drift_warnings": [*methods_overrides["drift_warnings"], *outbound["drift_warnings"]],
            "hints_summary": hints_summary,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2) if as_json else format_config_check_text(payload))
        return 0 if ok else 1

    resolved_home = active_loop_home()
    home_path = _local_home_path(resolved_home)
    config_explicit, explicit_cfg_path, active_json_path = _resolve_cli_json_paths(args, home_path)
    if config_explicit and (explicit_cfg_path is None or not explicit_cfg_path.is_file()):
        raise FileNotFoundError(f"config file not found: {explicit_cfg_path}")
    active_json_data = _load_json_dict(active_json_path) if (active_json_path is not None and active_json_path.is_file()) else None
    if active_json_data is not None and active_json_path is not None:
        validate_repos_config_flags(active_json_data)
        reject_legacy_json_preferences(active_json_data, source_label=str(active_json_path))
    if isinstance(explicit_repo_arg, str) and explicit_repo_arg.strip():
        resolved_repo = Path(explicit_repo_arg.strip())
    else:
        cwd_repo = discover_repo_dir(cwd, home_path)
        mapped_repos = discover_mapped_repo_dirs(active_json_data)
        resolved_repo = cwd_repo if cwd_repo is not None else (mapped_repos[0][1] if len(mapped_repos) == 1 else None)
    layered = resolve_layered_config(
        loop_home=resolved_home,
        repo_dir=resolved_repo,
        include_hints=(action == "show"),
    )

    if action == "plan-defaults":
        eff = layered.effective
        payload = {
            "ok": True,
            "action": "plan-defaults",
            "loop_home": layered.loop_home,
            "repo_dir": layered.repo_dir,
            "has_personal_preferences": layered.has_personal_preferences,
            "has_repo_preferences": layered.has_repo_preferences,
            "auto_apply_active": bool(layered.has_personal_preferences or layered.has_repo_preferences),
            "plan_defaults": {
                "gates": dict(eff.gates),
                "confirm": dict(eff.confirm),
                "retro": eff.retro,
                "prod_verify": eff.prod_verify,
                "review_limit": eff.review_limit,
            },
            "conflicts": [c.to_dict() for c in layered.conflicts],
            "deprecation_notices": list(layered.deprecation_notices),
            "sources": {k: dict(v) for k, v in layered.sources.items()},
            "hints_notice": layered.hints_notice,
            "rule_isolation": layered.rule_isolation,
            "unclosable_baselines": [dict(b) for b in UNCLOSABLE_BASELINES],
            "tier_presets": copy_tier_plan_presets(),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2) if as_json else format_config_plan_defaults_text(payload))
        return 0

    payload = {
        "ok": True,
        "action": "show",
        "subagent_guidance": MODEL_ROLE_GUIDANCE["subagent"]["pairing_hint"],
        **layered.to_dict(),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2) if as_json else format_config_show_text(payload))
    return 0
