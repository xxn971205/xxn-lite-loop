"""Partner-command wakeup signal builder for the v4.0.0 three-layer self-bootstrap loop (D5)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .claim_marker import inspect_linked_worktree
from .paths import parse_loop_workdir
from .session_context import classify_path_context

__all__ = [
    "WAKEUP_ROLES",
    "build_wakeup_signals",
    "resolve_wakeup_model",
    "resolve_wakeup_run_dir",
]

WAKEUP_ROLES: tuple[str, str] = ("scheduler", "patrol")
_LEGACY_ROLE_DIR_NAME: dict[str, str] = {
    "scheduler": "调度",
    "patrol": "巡检",
}


def resolve_wakeup_model(
    role: str,
    *,
    config: Mapping[str, Any] | None = None,
    models: Mapping[str, Any] | None = None,
) -> str | None:
    """Resolve `models.<role>` strictly without fallback to `models.stage` or placeholders."""
    source: Mapping[str, Any] | None = models
    if source is None and isinstance(config, Mapping):
        raw_models = config.get("models")
        if isinstance(raw_models, Mapping):
            source = raw_models
        else:
            prefs = config.get("preferences")
            if isinstance(prefs, Mapping) and isinstance(prefs.get("models"), Mapping):
                source = prefs["models"]
    if not isinstance(source, Mapping):
        return None
    raw = source.get(role)
    if isinstance(raw, str):
        cleaned = raw.strip()
        return cleaned if cleaned else None
    return None


def _iter_registered_repo_dirs(config: Mapping[str, Any] | None) -> list[Path]:
    if not isinstance(config, Mapping):
        return []
    candidates: list[Path] = []
    seen: set[str] = set()
    repo_dirs = config.get("repo_dirs")
    if isinstance(repo_dirs, Mapping):
        for raw in repo_dirs.values():
            if isinstance(raw, str) and raw.strip():
                key = raw.strip()
                if key not in seen:
                    seen.add(key)
                    candidates.append(Path(key))
    repos_cfg = config.get("repos_config")
    if isinstance(repos_cfg, Mapping):
        for entry in repos_cfg.values():
            if isinstance(entry, Mapping):
                for key_name in ("local_path", "path", "dir"):
                    raw = entry.get(key_name)
                    if isinstance(raw, str) and raw.strip():
                        key = raw.strip()
                        if key not in seen:
                            seen.add(key)
                            candidates.append(Path(key))
    return candidates


def _is_registered_main_checkout(path: str | Path, config: Mapping[str, Any] | None) -> bool:
    if not isinstance(config, Mapping):
        return False
    return classify_path_context(str(path), config=config).kind == "registered_main_checkout"


def _find_registered_main_checkout(
    config: Mapping[str, Any] | None,
    *,
    preferred: str | Path | None = None,
) -> str | None:
    if not isinstance(config, Mapping):
        return None
    if preferred is not None:
        p = Path(preferred)
        insp = inspect_linked_worktree(p)
        cand = Path(insp.main_checkout) if insp.main_checkout else p
        if cand.is_dir() and _is_registered_main_checkout(cand, config):
            return str(cand)
    for cand in _iter_registered_repo_dirs(config):
        if cand.is_dir() and _is_registered_main_checkout(cand, config):
            return str(cand)
    return None


def resolve_wakeup_run_dir(
    role: str,
    *,
    config: Mapping[str, Any] | None = None,
    cwd: str | Path | None = None,
    repo_dir: str | Path | None = None,
) -> str:
    """Return a legal directory for launching or resuming `scheduler`/`patrol` (never an unregistered repo or `roles/搭档`)."""
    raw_cwd = str(cwd) if cwd is not None else os.getcwd()
    wctx = parse_loop_workdir(raw_cwd)
    target_role_name = _LEGACY_ROLE_DIR_NAME.get(role)
    if target_role_name:
        cwd_path = Path(raw_cwd)
        partner_dir: Path | None = None
        if wctx is not None and wctx.role == "搭档":
            for cand in (cwd_path, *cwd_path.parents):
                if cand.name == "搭档" and cand.parent.name == "roles":
                    partner_dir = cand
                    break
        elif cwd_path.name == "搭档" and cwd_path.parent.name == "roles":
            partner_dir = cwd_path
        if partner_dir is not None:
            sibling = partner_dir.parent / target_role_name
            if sibling.is_dir():
                return str(sibling)
            reg_dir = _find_registered_main_checkout(config, preferred=repo_dir)
            if reg_dir is not None:
                return reg_dir
            return str(sibling)

    insp = inspect_linked_worktree(raw_cwd)
    if insp.state in {"unclaimed_linked_worktree", "claimed_worktree", "corrupt_claim_marker"}:
        if insp.main_checkout:
            if not isinstance(config, Mapping) or _is_registered_main_checkout(insp.main_checkout, config):
                return insp.main_checkout

    if isinstance(config, Mapping):
        if _is_registered_main_checkout(raw_cwd, config):
            return raw_cwd
        reg_dir = _find_registered_main_checkout(config, preferred=repo_dir)
        if reg_dir is not None:
            return reg_dir
        return raw_cwd

    if repo_dir is not None:
        rpath = Path(repo_dir)
        r_insp = inspect_linked_worktree(rpath)
        if r_insp.state in {"unclaimed_linked_worktree", "claimed_worktree", "corrupt_claim_marker"}:
            if r_insp.main_checkout:
                return r_insp.main_checkout
        elif rpath.is_dir():
            return str(rpath)

    return raw_cwd


def _resolve_patrol_interval_minutes(config: Mapping[str, Any] | None) -> int:
    if isinstance(config, Mapping):
        for candidate in (
            config.get("patrol"),
            (config.get("preferences") or {}).get("patrol") if isinstance(config.get("preferences"), Mapping) else None,
        ):
            if isinstance(candidate, Mapping):
                raw = candidate.get("interval_minutes")
                if isinstance(raw, int) and not isinstance(raw, bool) and 5 <= raw <= 120:
                    return raw
    return 15


def _build_role_signal(
    role: str,
    *,
    needed: bool,
    reason: str,
    model: str | None,
    config: Mapping[str, Any] | None,
    cwd: str | Path | None,
    repo_dir: str | Path | None,
    issue_ref: str | None,
    record_key: str | None = None,
) -> dict[str, Any]:
    if not needed:
        return {
            "needed": False,
            "reason": "",
            "model": model,
            "title": None,
            "run_dir": None,
            "first_message": None,
        }
    clean_reason = reason.strip() or ("需要推进需求状态机" if role == "scheduler" else "需要执行全局巡检")
    run_dir = resolve_wakeup_run_dir(role, config=config, cwd=cwd, repo_dir=repo_dir)
    clean_rkey = record_key.strip() if isinstance(record_key, str) and record_key.strip() else None
    event_anchor = f"{issue_ref}:{clean_rkey}" if (issue_ref and clean_rkey) else (issue_ref or "")
    focus = f"（事件锚点：{event_anchor}）" if event_anchor else ""
    if role == "scheduler":
        title = f"【Loop 调度】推进 {issue_ref}" if issue_ref else "【Loop 调度】全局推进"
        first_message = (
            f"你是 Loop 调度会话{focus}。请遵循 `methods/scheduler.md`，先运行全仓 `loop next --json` 排干全部即时可做动作；"
            "开新单元会话时按动作中的标题、仓库与简报开顶层会话，启动后休眠等待异步完成回调与门铃事件，禁止短超时循环死等；"
            "仅当全仓 `loop next --json` 返回 `idle=true` 且复查一次仍无待办与在途会话时，向搭档发送单次结构化业务汇总并自行退场。"
        )
    else:
        interval_minutes = _resolve_patrol_interval_minutes(config)
        title = f"【Loop 巡检】巡检 {issue_ref}" if issue_ref else "【Loop 巡检】全局巡检"
        first_message = (
            f"你是 Loop 巡检会话{focus}。请遵循 `methods/patrol.md`，按每 {interval_minutes} 分钟周期"
            f"（patrol.interval_minutes={interval_minutes}）对全部已登记仓库做分层只读筛查与异常复核"
            "（优先 0-token 预筛，有脚本跑脚本、有数据源读数据源、有会话读会话生成标准快照，无数据源则直接跑 `loop patrol` 兜底）；"
            "仅当全仓扫描返回 `patrol_should_stop=true` 且复查一次仍无活跃会话与待办时，移交剩余等待项并自行退场。"
        )
    return {
        "needed": True,
        "reason": clean_reason,
        "model": model,
        "title": title,
        "run_dir": run_dir,
        "first_message": first_message,
    }


def build_wakeup_signals(
    *,
    config: Mapping[str, Any] | None = None,
    models: Mapping[str, Any] | None = None,
    cwd: str | Path | None = None,
    repo_dir: str | Path | None = None,
    scheduler_needed: bool = True,
    scheduler_reason: str = "",
    patrol_needed: bool | None = None,
    patrol_reason: str | None = None,
    issue_ref: str | None = None,
    record_key: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Build exact 6-field `wakeup.scheduler` and `wakeup.patrol` signals (zero model fallback)."""
    eff_patrol_needed = scheduler_needed if patrol_needed is None else patrol_needed
    eff_patrol_reason = scheduler_reason if patrol_reason is None else patrol_reason
    return {
        "scheduler": _build_role_signal(
            "scheduler",
            needed=bool(scheduler_needed),
            reason=scheduler_reason,
            model=resolve_wakeup_model("scheduler", config=config, models=models),
            config=config,
            cwd=cwd,
            repo_dir=repo_dir,
            issue_ref=issue_ref,
            record_key=record_key,
        ),
        "patrol": _build_role_signal(
            "patrol",
            needed=bool(eff_patrol_needed),
            reason=eff_patrol_reason,
            model=resolve_wakeup_model("patrol", config=config, models=models),
            config=config,
            cwd=cwd,
            repo_dir=repo_dir,
            issue_ref=issue_ref,
            record_key=record_key,
        ),
    }
