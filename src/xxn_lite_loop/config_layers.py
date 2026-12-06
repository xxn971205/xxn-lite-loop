"""5.7 Five-tier config resolution, conflict tracking, runtime hydration, plan auto-transcription, and `loop config`."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config_schema import (
    DEFAULT_CONFIRM,
    DEFAULT_GATES,
    MODEL_ROLE_KEYS,
    UNCLOSABLE_BASELINES,
    ConcurrencyPreferences,
    EffectivePreferences,
    FollowPreferences,
    PatrolPreferences,
    extract_legacy_json_preferences,
    load_preferences_file,
    validate_loop_home_layout,
)
from .design_validate import ValidationError, check_no_host_call_table
from .messages import load_hints
from .paths import active_loop_home, is_windows_style_path

__all__ = [
    "ConfigConflict",
    "GENERIC_RULE_ISOLATION_GUIDANCE",
    "HINTS_ADVISORY_NOTICE",
    "LayeredConfigResult",
    "apply_plan_defaults",
    "cmd_config",
    "format_config_check_text",
    "format_config_plan_defaults_text",
    "format_config_show_text",
    "hydrate_runtime_config",
    "maybe_apply_plan_preferences",
    "resolve_layered_config",
    "resolve_repo_dir_for_issue",
]

HINTS_ADVISORY_NOTICE: str = "提示词（hints.md）仅作提醒，可能会漏；与 Loop 规范或工程规范冲突时一律让位。"

GENERIC_RULE_ISOLATION_GUIDANCE: str = (
    "建议将 Loop 本机根目录（默认 ~/.xxn-loop 或 %USERPROFILE%\\.xxn-loop，或自定义 XXN_LOOP_HOME）"
    "加入宿主全局个人规则排除名单；在 Loop 会话内，凡宿主全局个人规则与 Loop 规范或工程规范冲突处，"
    "一律让位于 Loop 规范与工程规范。"
)


def _json_safe(val: Any) -> Any:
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
            "hints": [dict(h) for h in self.hints],
            "hints_errors": list(self.hints_errors),
            "hints_notice": self.hints_notice,
            "rule_isolation": self.rule_isolation,
            "unclosable_baselines": [dict(b) for b in UNCLOSABLE_BASELINES],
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
    except OSError as exc:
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


def _apply_patch(state: dict[str, Any], patch: Mapping[str, Any]) -> None:
    for section in ("confirm", "gates", "concurrency", "models", "patrol", "follow"):
        if section in patch and isinstance(patch[section], Mapping):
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


def _check_hints_entries(hints: list[dict[str, str]]) -> tuple[str, ...]:
    errors: list[str] = []
    for entry in hints:
        violations = check_no_host_call_table(entry.get("content", ""))
        for msg in violations:
            errors.append(f"提示词文件 {entry.get('path', '')} 未通过校验：{msg}")
    return tuple(errors)


def _discover_repo_dir_from_cwd(cwd: str | Path, loop_home: Path | None) -> Path | None:
    try:
        cur = Path(cwd).resolve()
    except OSError:
        cur = Path(cwd)
    resolved_home: Path | None = None
    if loop_home is not None:
        try:
            resolved_home = loop_home.resolve()
        except OSError:
            resolved_home = loop_home

    while True:
        if resolved_home is not None and cur == resolved_home:
            return None
        xxn_dir = cur / ".xxn-loop"
        if (xxn_dir / "preferences.yaml").is_file() or (xxn_dir / "hints.md").is_file():
            return cur
        if (cur / ".git").exists():
            return None
        parent = cur.parent
        if parent == cur:
            return None
        cur = parent


def resolve_repo_dir_for_issue(
    config: Mapping[str, Any] | None,
    issue_ref: str | None = None,
    *,
    explicit_repo_dir: str | Path | None = None,
    cwd: str | Path | None = None,
    loop_home: str | Path | None = None,
    discover_from_cwd: bool = False,
) -> Path | None:
    """Locate business repository directory via explicit flag, config mappings, or optional cwd discovery."""
    if explicit_repo_dir is not None and str(explicit_repo_dir).strip():
        return Path(str(explicit_repo_dir).strip())

    main_repo: str | None = None
    if isinstance(issue_ref, str) and "#" in issue_ref:
        main_repo = issue_ref.rsplit("#", 1)[0].strip() or None
    elif isinstance(config, Mapping):
        raw_repos = config.get("repos")
        if isinstance(raw_repos, list):
            for r in raw_repos:
                if isinstance(r, str) and r.strip():
                    main_repo = r.strip()
                    break

    if isinstance(config, Mapping) and main_repo:
        repo_dirs = config.get("repo_dirs")
        if isinstance(repo_dirs, Mapping):
            mapped = repo_dirs.get(main_repo)
            if isinstance(mapped, str) and mapped.strip():
                return Path(mapped.strip())
        repos_cfg = config.get("repos_config")
        if isinstance(repos_cfg, Mapping):
            rcfg = repos_cfg.get(main_repo)
            if isinstance(rcfg, Mapping):
                for key in ("local_path", "path", "dir"):
                    val = rcfg.get(key)
                    if isinstance(val, str) and val.strip():
                        return Path(val.strip())

    if discover_from_cwd and cwd is not None:
        home_path = _local_home_path(str(loop_home) if loop_home is not None else None)
        return _discover_repo_dir_from_cwd(cwd, home_path)
    return None


def resolve_layered_config(
    *,
    loop_home: str | Path | None = None,
    repo_dir: str | Path | None = None,
    legacy_auto_config: Mapping[str, Any] | None = None,
    legacy_auto_path: str | Path | None = None,
    discover_legacy_home_json: bool = True,
    explicit_config: Mapping[str, Any] | None = None,
    explicit_config_path: str | Path | None = None,
    cli_overrides: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> LayeredConfigResult:
    """Resolve 5.7 preferences across 5 priority tiers (low -> high):

    1. Built-in 5.7 defaults
    2. Auto-discovered legacy `.loop-config.json` (only when no explicit `--config` / `LOOP_CONFIG`)
    3. Personal `<loop_home>/preferences.yaml`
    4. Repo `<repo_dir>/.xxn-loop/preferences.yaml` (beats personal; conflicts recorded)
    5. Explicit `--config` / `LOOP_CONFIG` non-empty preference fields and CLI overrides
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
        "concurrency": {"max_mainline_sessions": None, "max_follow_sessions": None},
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
    is_explicit_mode = explicit_config is not None or explicit_config_path is not None

    sources: dict[str, dict[str, Any]] = {
        "defaults": {"path": None, "exists": True, "applied": True},
        "legacy_auto_json": {"path": None, "exists": False, "applied": False},
        "personal_yaml": {"path": None, "exists": False, "applied": False},
        "repo_yaml": {"path": None, "exists": False, "applied": False},
        "explicit_config": {"path": None, "exists": False, "applied": False},
    }

    # Tier 2: Auto-discovered legacy `.loop-config.json` (never active when explicit `--config` is passed)
    if not is_explicit_mode:
        legacy_dict: Mapping[str, Any] | None = None
        legacy_src_path: Path | None = Path(legacy_auto_path) if legacy_auto_path is not None else None
        if legacy_auto_config is not None:
            legacy_dict = legacy_auto_config
            sources["legacy_auto_json"] = {
                "path": str(legacy_src_path) if legacy_src_path is not None else None,
                "exists": True,
                "applied": True,
            }
        elif legacy_src_path is not None:
            exists = legacy_src_path.is_file()
            sources["legacy_auto_json"] = {"path": str(legacy_src_path), "exists": exists, "applied": exists}
            if exists:
                legacy_dict = _load_json_dict(legacy_src_path)
        elif discover_legacy_home_json and home_path is not None:
            cand = home_path / ".loop-config.json"
            exists = cand.is_file()
            sources["legacy_auto_json"] = {"path": str(cand), "exists": exists, "applied": exists}
            if exists:
                legacy_dict = _load_json_dict(cand)
                legacy_src_path = cand

        if legacy_dict is not None:
            patch2, grace2 = extract_legacy_json_preferences(
                legacy_dict,
                explicit=False,
                source_label=str(legacy_src_path) if legacy_src_path is not None else ".loop-config.json",
            )
            _apply_patch(state, patch2)
            has_explicit_grace = has_explicit_grace or grace2

    # Tier 3: Personal `<loop_home>/preferences.yaml`
    personal_declared: dict[str, Any] = {}
    has_personal = False
    if home_path is not None:
        personal_path = home_path / "preferences.yaml"
        has_personal = personal_path.is_file()
        sources["personal_yaml"] = {"path": str(personal_path), "exists": has_personal, "applied": has_personal}
        if has_personal:
            patch3 = load_preferences_file(personal_path, scope="personal")
            personal_declared = _flatten_patch(patch3)
            _apply_patch(state, patch3)
            if "patrol" in patch3 and "grace_seconds" in patch3["patrol"]:
                has_explicit_grace = True

    # Tier 4: Repo `<repo_dir>/.xxn-loop/preferences.yaml` (repo beats personal)
    repo_declared: dict[str, Any] = {}
    has_repo = False
    if resolved_repo_dir is not None:
        repo_path = resolved_repo_dir / ".xxn-loop" / "preferences.yaml"
        has_repo = repo_path.is_file()
        sources["repo_yaml"] = {"path": str(repo_path), "exists": has_repo, "applied": has_repo}
        if has_repo:
            patch4 = load_preferences_file(repo_path, scope="repo")
            repo_declared = _flatten_patch(patch4)
            _apply_patch(state, patch4)
            if "patrol" in patch4 and "grace_seconds" in patch4["patrol"]:
                has_explicit_grace = True

    # Tier 5: Explicit `--config` / `LOOP_CONFIG` non-empty preference fields + CLI overrides
    if is_explicit_mode:
        exp_path = Path(explicit_config_path) if explicit_config_path is not None else None
        exp_dict: Mapping[str, Any] | None = explicit_config
        if exp_dict is None and exp_path is not None:
            if not exp_path.is_file():
                raise FileNotFoundError(f"config file not found: {exp_path}")
            exp_dict = _load_json_dict(exp_path)
        sources["explicit_config"] = {
            "path": str(exp_path) if exp_path is not None else None,
            "exists": exp_dict is not None,
            "applied": exp_dict is not None,
        }
        if exp_dict is not None:
            patch5, grace5 = extract_legacy_json_preferences(
                exp_dict,
                explicit=True,
                source_label=str(exp_path) if exp_path is not None else "--config",
            )
            _apply_patch(state, patch5)
            has_explicit_grace = has_explicit_grace or grace5

    if cli_overrides:
        patch_cli, grace_cli = extract_legacy_json_preferences(
            cli_overrides,
            explicit=True,
            source_label="CLI",
        )
        _apply_patch(state, patch_cli)
        has_explicit_grace = has_explicit_grace or grace_cli

    effective = EffectivePreferences(
        confirm=dict(state["confirm"]),
        gates=dict(state["gates"]),
        retro=bool(state["retro"]),
        prod_verify=bool(state["prod_verify"]),
        review_limit=state["review_limit"],
        concurrency=ConcurrencyPreferences(
            max_mainline_sessions=state["concurrency"]["max_mainline_sessions"],
            max_follow_sessions=state["concurrency"]["max_follow_sessions"],
        ),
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

    hints = load_hints(repo_dir=resolved_repo_dir, loop_home=home_path)
    hints_errors = _check_hints_entries(hints)

    return LayeredConfigResult(
        effective=effective,
        conflicts=tuple(conflicts),
        sources=sources,
        has_personal_preferences=has_personal,
        has_repo_preferences=has_repo,
        explicit_patrol_grace_seconds=(effective.patrol.grace_seconds if has_explicit_grace else None),
        hints=hints,
        hints_errors=hints_errors,
        hints_notice=HINTS_ADVISORY_NOTICE,
        rule_isolation=GENERIC_RULE_ISOLATION_GUIDANCE,
        loop_home=resolved_home,
        repo_dir=str(resolved_repo_dir) if resolved_repo_dir is not None else None,
    )


def hydrate_runtime_config(
    config: dict[str, Any],
    *,
    config_explicit: bool,
    config_path: str | Path | None = None,
    repo_dir: str | Path | None = None,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> LayeredConfigResult:
    """Resolve 5-tier preferences and hydrate runtime `config` dict in place for `build_cli_runtime()`."""
    resolved_home = active_loop_home(env=env)
    resolved_repo = resolve_repo_dir_for_issue(
        config,
        explicit_repo_dir=repo_dir,
        cwd=cwd,
        loop_home=resolved_home,
        discover_from_cwd=True,
    )
    if config_explicit:
        result = resolve_layered_config(
            loop_home=resolved_home,
            repo_dir=resolved_repo,
            explicit_config=config,
            explicit_config_path=config_path,
            env=env,
        )
    else:
        result = resolve_layered_config(
            loop_home=resolved_home,
            repo_dir=resolved_repo,
            legacy_auto_config=config,
            legacy_auto_path=config_path,
            discover_legacy_home_json=False,
            env=env,
        )

    eff = result.effective
    non_empty_models = {k: v for k, v in eff.models.items() if v is not None}
    if non_empty_models or "models" in config:
        config["models"] = non_empty_models

    if eff.concurrency.max_mainline_sessions is not None:
        config["max_mainline_sessions"] = eff.concurrency.max_mainline_sessions
    if eff.concurrency.max_follow_sessions is not None:
        config["max_follow_sessions"] = eff.concurrency.max_follow_sessions

    config["patrol"] = eff.patrol.to_dict()
    config["follow"] = eff.follow.to_dict()
    if result.explicit_patrol_grace_seconds is not None:
        config["patrol_grace_seconds"] = result.explicit_patrol_grace_seconds

    config["preferences"] = eff.to_dict()
    config["config_conflicts"] = [c.to_dict() for c in result.conflicts]
    config["config_sources"] = {k: dict(v) for k, v in result.sources.items()}
    return result


def apply_plan_defaults(
    meta: Mapping[str, Any],
    *,
    effective: EffectivePreferences | None = None,
    repo_dir: str | Path | None = None,
    loop_home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Fill undeclared `plan` fields (`gates`, `confirm`, `retro`, `prod_verify`, `review_limit`) from preferences.

    Never overwrites keys explicitly declared in `meta`.
    """
    eff = (
        effective
        if effective is not None
        else resolve_layered_config(loop_home=loop_home, repo_dir=repo_dir, env=env).effective
    )
    out = dict(meta)

    if "gates" not in out or out["gates"] is None:
        out["gates"] = dict(eff.gates)
    elif isinstance(out["gates"], dict):
        merged_gates = dict(eff.gates)
        merged_gates.update(out["gates"])
        out["gates"] = merged_gates

    if "confirm" not in out or out["confirm"] is None:
        out["confirm"] = dict(eff.confirm)
    elif isinstance(out["confirm"], dict):
        merged_confirm = dict(eff.confirm)
        merged_confirm.update(out["confirm"])
        out["confirm"] = merged_confirm

    if "retro" not in out:
        out["retro"] = eff.retro
    if "prod_verify" not in out:
        out["prod_verify"] = eff.prod_verify
    if "review_limit" not in out and eff.review_limit is not None:
        out["review_limit"] = eff.review_limit
    return out


def maybe_apply_plan_preferences(
    meta: dict[str, Any],
    *,
    config: Mapping[str, Any],
    issue_ref: str | None = None,
    repo_dir: str | Path | None = None,
    no_apply_preferences: bool = False,
    loop_home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    stderr: Any = None,
) -> tuple[dict[str, Any], LayeredConfigResult | None]:
    """Auto-transcribe preferences into `plan` metadata when personal or repo `preferences.yaml` exists.

    Returns `(meta, None)` unchanged when neither `preferences.yaml` exists or `--no-apply-preferences` is set,
    preserving 100% backward compatibility under zero personal/repo config.
    """
    if no_apply_preferences:
        return meta, None

    resolved_home = str(loop_home) if loop_home is not None else active_loop_home(env=env)
    resolved_repo = resolve_repo_dir_for_issue(
        config,
        issue_ref,
        explicit_repo_dir=repo_dir,
        loop_home=resolved_home,
        discover_from_cwd=False,
    )

    cfg_sources = config.get("config_sources") if isinstance(config.get("config_sources"), Mapping) else None
    explicit_path: Path | None = None
    legacy_path: Path | None = None
    if cfg_sources is not None:
        exp_src = cfg_sources.get("explicit_config")
        if isinstance(exp_src, Mapping) and exp_src.get("applied") and exp_src.get("path"):
            cand = Path(str(exp_src["path"]))
            if cand.is_file():
                explicit_path = cand
        else:
            leg_src = cfg_sources.get("legacy_auto_json")
            if isinstance(leg_src, Mapping) and leg_src.get("applied") and leg_src.get("path"):
                cand = Path(str(leg_src["path"]))
                if cand.is_file():
                    legacy_path = cand

    layered = resolve_layered_config(
        loop_home=resolved_home,
        repo_dir=resolved_repo,
        legacy_auto_path=legacy_path,
        discover_legacy_home_json=(explicit_path is None and legacy_path is None),
        explicit_config_path=explicit_path,
        env=env,
    )
    if not (layered.has_personal_preferences or layered.has_repo_preferences):
        return meta, None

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
        ("defaults", "1. 内置 5.7 默认基线"),
        ("legacy_auto_json", "2. 遗留自动配置 (.loop-config.json)"),
        ("personal_yaml", "3. 个人偏好 (preferences.yaml)"),
        ("repo_yaml", "4. 工程偏好 (.xxn-loop/preferences.yaml)"),
        ("explicit_config", "5. 显式配置 (--config / LOOP_CONFIG)"),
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


def format_config_show_text(payload: Mapping[str, Any]) -> str:
    eff = payload["effective"]
    lines: list[str] = [
        f"Loop 生效配置（loop_home={payload.get('loop_home') or '(未解析)'} | repo_dir={payload.get('repo_dir') or '(未指定)'}）",
        *_format_sources_lines(payload.get("sources") or {}),
        f"确认节点（confirm）：{json.dumps(eff['confirm'], ensure_ascii=False)}",
        f"入口卡点（gates）：{json.dumps(eff['gates'], ensure_ascii=False)}",
        f"复盘/生产验证/评审上限：retro={eff['retro']} | prod_verify={eff['prod_verify']} | review_limit={eff['review_limit']}",
        f"并发上限（concurrency）：{json.dumps(eff['concurrency'], ensure_ascii=False)}",
        f"角色模型（models）：{json.dumps(eff['models'], ensure_ascii=False)}",
        f"巡检阈值（patrol）：{json.dumps(eff['patrol'], ensure_ascii=False)}",
        f"跟进偏好（follow）：{json.dumps(eff['follow'], ensure_ascii=False)}",
        *_format_conflicts_lines(list(payload.get("conflicts") or [])),
        f"提示词说明：{payload.get('hints_notice', HINTS_ADVISORY_NOTICE)}",
        f"全局规则隔离：{payload.get('rule_isolation', GENERIC_RULE_ISOLATION_GUIDANCE)}",
        "五条不可关闭底线：",
        *(f"  - {b['name']}：{b['rule']}" for b in payload.get("unclosable_baselines") or UNCLOSABLE_BASELINES),
    ]
    return "\n".join(lines)


def format_config_plan_defaults_text(payload: Mapping[str, Any]) -> str:
    pd = payload["plan_defaults"]
    auto_cn = "已开启（检测到个人或工程 preferences.yaml）" if payload.get("auto_apply_active") else "未触发（零 preferences.yaml，保持裸 plan 行为）"
    lines: list[str] = [
        f"Loop 路线默认抄录预览（自动抄录：{auto_cn}）",
        f"入口卡点（gates）：{json.dumps(pd['gates'], ensure_ascii=False)}",
        f"确认节点（confirm）：{json.dumps(pd['confirm'], ensure_ascii=False)}",
        f"复盘/生产验证/评审上限：retro={pd['retro']} | prod_verify={pd['prod_verify']} | review_limit={pd['review_limit']}",
        *_format_conflicts_lines(list(payload.get("conflicts") or [])),
        f"全局规则隔离：{payload.get('rule_isolation', GENERIC_RULE_ISOLATION_GUIDANCE)}",
    ]
    return "\n".join(lines)


def format_config_check_text(payload: Mapping[str, Any]) -> str:
    lines: list[str] = [
        f"Loop 配置与目录校验：{'通过' if payload.get('ok') else '失败'}",
        f"Loop 根目录：{payload.get('loop_home') or '(非法)'}",
        f"工程目录：{payload.get('repo_dir') or '(未指定)'}",
    ]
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
    lines.append(f"提示词说明：{payload.get('hints_notice', HINTS_ADVISORY_NOTICE)}")
    lines.append(f"全局规则隔离：{payload.get('rule_isolation', GENERIC_RULE_ISOLATION_GUIDANCE)}")
    lines.append("五条不可关闭底线：")
    lines.extend(f"  - {b['name']}：{b['rule']}" for b in payload.get("unclosable_baselines") or UNCLOSABLE_BASELINES)
    return "\n".join(lines)


def cmd_config(args: argparse.Namespace) -> int:
    """5.7 Read-only offline CLI handler for `loop config show|check|plan-defaults`."""
    action = str(getattr(args, "action", "show"))
    as_json = bool(getattr(args, "json", False))
    config_explicit = bool(
        getattr(args, "_config_explicit", False) or (os.environ.get("LOOP_CONFIG") or "").strip()
    )
    explicit_cfg_path: Path | None = Path(getattr(args, "config", ".loop-config.json")) if config_explicit else None
    explicit_repo_arg = getattr(args, "repo_dir", None)
    cwd = Path.cwd()

    if action == "check":
        layout_errors: list[str] = []
        config_errors: list[str] = []
        hints_errors: list[str] = []
        resolved_home: str | None = None
        resolved_repo: Path | None = None
        layered: LayeredConfigResult | None = None

        try:
            resolved_home = active_loop_home()
        except ValueError as exc:
            config_errors.append(str(exc))

        resolved_repo = resolve_repo_dir_for_issue(
            None,
            explicit_repo_dir=explicit_repo_arg,
            cwd=cwd,
            loop_home=resolved_home,
            discover_from_cwd=True,
        )

        if resolved_home is not None:
            layout_errors.extend(validate_loop_home_layout(resolved_home))

        if resolved_home is not None:
            try:
                layered = resolve_layered_config(
                    loop_home=resolved_home,
                    repo_dir=resolved_repo,
                    explicit_config_path=explicit_cfg_path,
                )
                hints_errors.extend(layered.hints_errors)
            except (ValidationError, ValueError, OSError) as exc:
                config_errors.append(str(exc))
                # Still inspect hints.md independently when preferences fail validation.
                home_path = _local_home_path(resolved_home)
                hints_errors.extend(_check_hints_entries(load_hints(repo_dir=resolved_repo, loop_home=home_path)))

        ok = not (layout_errors or config_errors or hints_errors)
        payload: dict[str, Any] = {
            "ok": ok,
            "action": "check",
            "loop_home": resolved_home,
            "repo_dir": str(resolved_repo) if resolved_repo is not None else None,
            "layout_errors": layout_errors,
            "config_errors": config_errors,
            "hints_errors": hints_errors,
            "conflicts": [c.to_dict() for c in layered.conflicts] if layered is not None else [],
            "unclosable_baselines": [dict(b) for b in UNCLOSABLE_BASELINES],
            "hints_notice": HINTS_ADVISORY_NOTICE,
            "rule_isolation": GENERIC_RULE_ISOLATION_GUIDANCE,
            "effective": layered.effective.to_dict() if layered is not None else None,
            "sources": {k: dict(v) for k, v in layered.sources.items()} if layered is not None else {},
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2) if as_json else format_config_check_text(payload))
        return 0 if ok else 1

    resolved_home = active_loop_home()
    resolved_repo = resolve_repo_dir_for_issue(
        None,
        explicit_repo_dir=explicit_repo_arg,
        cwd=cwd,
        loop_home=resolved_home,
        discover_from_cwd=True,
    )
    layered = resolve_layered_config(
        loop_home=resolved_home,
        repo_dir=resolved_repo,
        explicit_config_path=explicit_cfg_path,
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
            "sources": {k: dict(v) for k, v in layered.sources.items()},
            "hints_notice": layered.hints_notice,
            "rule_isolation": layered.rule_isolation,
            "unclosable_baselines": [dict(b) for b in UNCLOSABLE_BASELINES],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2) if as_json else format_config_plan_defaults_text(payload))
        return 0

    payload = {
        "ok": True,
        "action": "show",
        **layered.to_dict(),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2) if as_json else format_config_show_text(payload))
    return 0
