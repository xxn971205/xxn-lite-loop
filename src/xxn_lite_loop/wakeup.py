"""Partner-command wakeup signal builder for the v4.0.0 three-layer self-bootstrap loop (D5)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .claim_marker import inspect_linked_worktree
from .paths import parse_loop_workdir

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


def resolve_wakeup_run_dir(
    role: str,
    *,
    cwd: str | Path | None = None,
    repo_dir: str | Path | None = None,
) -> str:
    """Return a legal directory for launching or resuming `scheduler`/`patrol` (never a linked worktree)."""
    raw_cwd = str(cwd) if cwd is not None else os.getcwd()
    wctx = parse_loop_workdir(raw_cwd)
    target_role_name = _LEGACY_ROLE_DIR_NAME.get(role)
    if target_role_name:
        cwd_path = Path(raw_cwd)
        if wctx is not None and wctx.role == "搭档":
            for cand in (cwd_path, *cwd_path.parents):
                if cand.name == "搭档" and cand.parent.name == "roles":
                    sibling = cand.parent / target_role_name
                    if sibling.is_dir():
                        return str(sibling)
                    break
            return raw_cwd
        if cwd_path.name == "搭档" and cwd_path.parent.name == "roles":
            sibling = cwd_path.parent / target_role_name
            if sibling.is_dir():
                return str(sibling)
            return raw_cwd

    insp = inspect_linked_worktree(raw_cwd)
    if insp.state in {"unclaimed_linked_worktree", "claimed_worktree", "corrupt_claim_marker"}:
        if insp.main_checkout:
            return insp.main_checkout

    if repo_dir is not None:
        rpath = Path(repo_dir)
        r_insp = inspect_linked_worktree(rpath)
        if r_insp.state in {"unclaimed_linked_worktree", "claimed_worktree", "corrupt_claim_marker"}:
            if r_insp.main_checkout:
                return r_insp.main_checkout
        elif rpath.is_dir():
            return str(rpath)

    return raw_cwd


def _build_role_signal(
    role: str,
    *,
    needed: bool,
    reason: str,
    model: str | None,
    cwd: str | Path | None,
    repo_dir: str | Path | None,
    issue_ref: str | None,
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
    run_dir = resolve_wakeup_run_dir(role, cwd=cwd, repo_dir=repo_dir)
    focus = f"（刚更新 {issue_ref}）" if issue_ref else ""
    if role == "scheduler":
        title = f"【Loop 调度】推进 {issue_ref}" if issue_ref else "【Loop 调度】全局推进"
        first_message = (
            f"你是 Loop 调度会话{focus}。请先运行 `loop next --json` 推进全部待执行动作；"
            "需要开新单元会话时按动作中的标题、仓库与简报开顶层会话；"
            "仅当全仓 `loop next --json` 返回 `idle=true` 且复查一次仍无待办与在途会话时，将等待项移交搭档并自行退场。"
        )
    else:
        title = f"【Loop 巡检】巡检 {issue_ref}" if issue_ref else "【Loop 巡检】全局巡检"
        first_message = (
            f"你是 Loop 巡检会话{focus}。请按周期运行 `loop patrol` 对全部已登记仓库做只读筛查与异常复核；"
            "仅当全仓扫描返回 `patrol_should_stop=true` 且复查一次仍无活跃会话与待办时，移交剩余提醒并自行退场。"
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
            cwd=cwd,
            repo_dir=repo_dir,
            issue_ref=issue_ref,
        ),
        "patrol": _build_role_signal(
            "patrol",
            needed=bool(eff_patrol_needed),
            reason=eff_patrol_reason,
            model=resolve_wakeup_model("patrol", config=config, models=models),
            cwd=cwd,
            repo_dir=repo_dir,
            issue_ref=issue_ref,
        ),
    }
