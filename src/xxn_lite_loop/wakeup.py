"""Host-neutral wakeup signals and optional handoff hook."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .claim_marker import inspect_linked_worktree
from .config_schema import resolve_runtime_model_slot
from .host_sessions import _split_command_string
from .messages import PRIORITY_DECLARATION
from .paths import active_loop_home, parse_loop_workdir
from .session_context import classify_path_context

__all__ = [
    "ENV_HOST_WAKEUP_CMD",
    "WAKEUP_ROLES",
    "handoff_wakeup",
    "resolve_host_wakeup_cmd",
    "trigger_host_wakeup_hook",
    "build_wakeup_signals",
    "resolve_wakeup_model",
    "resolve_wakeup_model_spec",
    "resolve_wakeup_run_dir",
]

ENV_HOST_WAKEUP_CMD = "XXN_LOOP_HOST_WAKEUP_CMD"
WAKEUP_ROLES: tuple[str, str] = ("scheduler", "patrol")
_LEGACY_ROLE_DIR_NAME: dict[str, str] = {
    "scheduler": "调度",
    "patrol": "巡检",
}


def resolve_wakeup_model_spec(
    role: str,
    *,
    config: Mapping[str, Any] | None = None,
    models: Mapping[str, Any] | None = None,
) -> tuple[str | None, list[dict[str, str]] | None]:
    """Resolve `(primary_model, model_candidates)` for `models.<role>` with zero fallback to `stage` or substages."""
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
        return None, None
    return resolve_runtime_model_slot(source.get(role))


def resolve_wakeup_model(
    role: str,
    *,
    config: Mapping[str, Any] | None = None,
    models: Mapping[str, Any] | None = None,
) -> str | None:
    """Resolve `models.<role>` primary model strictly without fallback to `models.stage` or substages."""
    primary, _ = resolve_wakeup_model_spec(role, config=config, models=models)
    return primary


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
    cwd_path = Path(raw_cwd)
    role_dir = None
    if target_role_name:
        if wctx is not None and wctx.role not in {"调度", "巡检"}:
            role_dir = Path(active_loop_home()) / "roles" / target_role_name
        elif cwd_path.name == "搭档" and cwd_path.parent.name == "roles":
            role_dir = cwd_path.parent / target_role_name
    if role_dir is not None:
        if role_dir.is_dir():
            return str(role_dir)
        return _find_registered_main_checkout(config, preferred=repo_dir) or str(role_dir)

    insp = inspect_linked_worktree(raw_cwd)
    if insp.state in {"unclaimed_linked_worktree", "claimed_worktree", "corrupt_claim_marker"}:
        if insp.main_checkout and _is_registered_main_checkout(insp.main_checkout, config):
            return insp.main_checkout
        registered = _find_registered_main_checkout(config, preferred=repo_dir)
        if registered:
            return registered
        role_dir = Path(active_loop_home()) / "roles" / (target_role_name or role)
        if role_dir.is_dir() or not insp.main_checkout:
            return str(role_dir)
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
    model_candidates: list[dict[str, str]] | None = None,
    config: Mapping[str, Any] | None,
    cwd: str | Path | None,
    repo_dir: str | Path | None,
    issue_ref: str | None,
    record_key: str | None = None,
) -> dict[str, Any]:
    if not needed:
        sig: dict[str, Any] = {
            "needed": False,
            "reason": "",
            "model": model,
            "title": None,
            "run_dir": None,
            "first_message": None,
        }
        if model_candidates is not None:
            sig["model_candidates"] = model_candidates
        return sig
    clean_reason = reason.strip() or ("需要推进需求状态机" if role == "scheduler" else "需要执行全局巡检")
    run_dir = resolve_wakeup_run_dir(role, config=config, cwd=cwd, repo_dir=repo_dir)
    clean_rkey = record_key.strip() if isinstance(record_key, str) and record_key.strip() else None
    event_anchor = f"{issue_ref}:{clean_rkey}" if (issue_ref and clean_rkey) else (issue_ref or "")
    focus = f"（事件锚点：{event_anchor}）" if event_anchor else ""
    if role == "scheduler":
        title = f"【Loop 调度】推进 {issue_ref}" if issue_ref else "【Loop 调度】全局推进"
        first_message = (
            f"你是 Loop 调度会话{focus}。开工先运行 `loop help --method scheduler --bundle` 加载生效方法论与提示词"
            "（只读随包方法论，自动并入存在的仓库 `.xxn-loop/hints.md`、本机分仓 `.xxn-loop/hints.local.md` 与个人 `<loop_home>/hints.md`；"
            "单查可用 `loop help --method scheduler`），再运行 `loop next --json` 排干即时动作，专职组/仓查询带原范围，执行单需求动作去掉 `--group`；"
            "开新单元会话时按动作中的标题、仓库、简报与模型规则开顶层会话：无候选池时应用动作返回的 `model`（非空选用、空值沿用当前默认）；"
            "提供候选池 `model_candidates` 时，若有带用途说明（use）且与当前卡点/阶段/任务语义明显匹配的候选则优先选用，否则按列表顺位取首选（即 `model`）；"
            "所选不可用或额度耗尽按池内剩余顺位降级，严禁越权调用池外模型，全池不可用则停止启动并告知搭档；"
            "启动后休眠等待异步完成回调与门铃事件，禁止短超时循环死等；"
            f"{PRIORITY_DECLARATION}"
            "仅当全仓（或专职 `--group`/`--repo` 同范围）`loop next --json` 返回 `idle=true` 且复查一次仍无本范围待办与在途会话时，若本轮 0 条状态变更且待用户确认项无变化则静默退场，否则向搭档发送单次结构化业务汇总并自行退场；"
            "按 `--issue` 过滤不得退场，过滤结果不得触发全仓退场或影响其他组（专职组/仓不动其他组）。"
        )
    else:
        interval_minutes = _resolve_patrol_interval_minutes(config)
        title = f"【Loop 巡检】巡检 {issue_ref}" if issue_ref else "【Loop 巡检】全局巡检"
        first_message = (
            f"你是 Loop 巡检会话{focus}。开工先运行 `loop help --method patrol --bundle` 加载生效方法论与提示词"
            "（只读随包方法论，自动并入存在的仓库 `.xxn-loop/hints.md`、本机分仓 `.xxn-loop/hints.local.md` 与个人 `<loop_home>/hints.md`；"
            f"单查可用 `loop help --method patrol`），按每 {interval_minutes} 分钟周期"
            f"（patrol.interval_minutes={interval_minutes}）对指定范围（默认全部已登记仓库）做分层只读筛查与异常复核"
            "（优先 0-token 预筛，有脚本跑脚本、有数据源读数据源、有会话读会话生成标准快照，无数据源则直接跑 `loop patrol` 兜底）；"
            f"{PRIORITY_DECLARATION}"
            "全仓扫描返回 `patrol_should_stop=true` 且复查一次仍无活跃会话与待办时，移交剩余等待项、卸载全局预筛并停用自身定时唤醒后退场；"
            "专职 `--group`/`--repo` 巡检在同范围扫描返回 `patrol_should_stop=true` 且复查一次仍无本范围活跃会话、待办与 `incomplete_repos` 时，移交剩余等待项（或汇报空闲）、仅卸载本范围预筛并停用/删除绑定自身窗口的定时唤醒后自行退场（不动全局或其他组定时器）；"
            "按 `--issue` 过滤不得退场，过滤结果不得用于全仓退场或影响其他组。"
            "换窗交接或退场前先卸载旧窗预筛并停用/删除旧窗定时唤醒，新窗须新建自身定时（严禁复用旧窗定时或 Webhook）；已冻结或已退场的旧窗再被唤醒时必须当场主动停用/删除自身定时唤醒并确认卸载对应预筛彻底下线，严禁仅口头回复后继续空转。"
        )
    sig = {
        "needed": True,
        "reason": clean_reason,
        "model": model,
        "title": title,
        "run_dir": run_dir,
        "first_message": first_message,
    }
    if model_candidates is not None:
        sig["model_candidates"] = model_candidates
    return sig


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
    """Build `wakeup.scheduler` and `wakeup.patrol` signals (6 fields normally; additive 7th `model_candidates` for pools)."""
    eff_patrol_needed = scheduler_needed if patrol_needed is None else patrol_needed
    eff_patrol_reason = scheduler_reason if patrol_reason is None else patrol_reason
    sched_model, sched_candidates = resolve_wakeup_model_spec("scheduler", config=config, models=models)
    patrol_model, patrol_candidates = resolve_wakeup_model_spec("patrol", config=config, models=models)
    return {
        "scheduler": _build_role_signal(
            "scheduler",
            needed=bool(scheduler_needed),
            reason=scheduler_reason,
            model=sched_model,
            model_candidates=sched_candidates,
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
            model=patrol_model,
            model_candidates=patrol_candidates,
            config=config,
            cwd=cwd,
            repo_dir=repo_dir,
            issue_ref=issue_ref,
            record_key=record_key,
        ),
    }


def resolve_host_wakeup_cmd(env: Mapping[str, str], config: Mapping[str, Any]) -> Any:
    override = env.get(ENV_HOST_WAKEUP_CMD, "").strip()
    return override or config.get("host_wakeup_cmd")


def trigger_host_wakeup_hook(
    *, event: str, issue_ref: str, brief_key: str, record_key: str, url: str,
    wakeup: Mapping[str, Any], config: Mapping[str, Any], env: Mapping[str, str] | None = None,
    timeout_seconds: float = 5.0, runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str | None:
    if wakeup.get("scheduler", {}).get("needed") is not True:
        return None
    raw = resolve_host_wakeup_cmd(os.environ if env is None else env, config)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    try:
        cmd = _split_command_string(raw.strip()) if isinstance(raw, str) else raw
        if (not isinstance(cmd, (list, tuple)) or not cmd
                or not all(isinstance(arg, str) and "\0" not in arg for arg in cmd) or not cmd[0].strip()):
            raise ValueError
    except ValueError:
        return "唤醒命令格式无效"

    payload = {"v": 1, "op": "wakeup", "event": event, "issue": issue_ref, "brief_key": brief_key,
               "record_key": record_key, "url": url, "wakeup": wakeup}
    try:
        result = (runner or subprocess.run)(
            [os.path.expanduser(cmd[0]), *cmd[1:]],
            input=json.dumps(payload, ensure_ascii=False) + "\n", shell=False, timeout=timeout_seconds,
            text=True, encoding="utf-8", capture_output=True, check=False,
        )
    except subprocess.TimeoutExpired:
        return "唤醒命令执行超时"
    except (OSError, ValueError, subprocess.SubprocessError):
        return "唤醒命令执行失败"
    if result.returncode != 0:
        return f"唤醒命令退出码 {result.returncode}"
    return None


def handoff_wakeup(
    *, event: str, issue_ref: str, brief_key: str, record_key: str, url: str,
    late: bool, config: Mapping[str, Any],
) -> dict[str, Any]:
    """Run the optional Stage C hook and return the fields for JSON output."""
    wakeup = build_wakeup_signals(
        config=config, issue_ref=issue_ref, record_key=record_key, scheduler_needed=not late,
        scheduler_reason="已交回，需调度读取台账并继续推进", patrol_needed=False,
    )
    warning = trigger_host_wakeup_hook(
        event=event, issue_ref=issue_ref, brief_key=brief_key, record_key=record_key,
        url=url, wakeup=wakeup, config=config,
    )
    if warning:
        print(f"WARNING: {warning}", file=sys.stderr)
        return {"wakeup": wakeup, "wakeup_warning": warning}
    return {"wakeup": wakeup}
