"""Host-neutral read-only 0-token patrol capability probe and standard prescreen contract.

Strictly read-only: zero disk writes, zero network calls, zero external subprocess execution.
Zero host names, proprietary tool names, external script names, fixed model bindings, or
OS scheduler/daemon brand names (Decision #18).
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from .host_sessions import (
    ENV_HOST_SESSIONS, ENV_HOST_REFRESH_CMD, ENV_HOST_TERMINATE_CMD,
    _INCOMPLETE_SCAN_SCOPES, resolve_host_commands,
    FileHostSessionStore,
    _split_command_string,
    resolve_host_sessions_path,
)
from .wakeup import ENV_HOST_WAKEUP_CMD, resolve_host_wakeup_cmd

__all__ = [
    "ENV_PATROL_PRESCREEN_CMD",
    "PatrolCapabilityMode",
    "ZERO_TOKEN_PRESCREEN_CONTRACT",
    "format_patrol_prescreen_contract_text",
    "format_zero_token_patrol_lines",
    "probe_zero_token_patrol_capability",
    "summarize_patrol_capability",
]

ENV_PATROL_PRESCREEN_CMD = "XXN_LOOP_PATROL_PRESCREEN_CMD"
PatrolCapabilityMode = Literal["zero_token_ready", "snapshot_only", "standard_fallback"]

ZERO_TOKEN_PRESCREEN_CONTRACT: dict[str, Any] = {
    "version": 1,
    "env_vars": {
        "prescreen_cmd": ENV_PATROL_PRESCREEN_CMD,
        "host_sessions": ENV_HOST_SESSIONS,
        "host_refresh_cmd": ENV_HOST_REFRESH_CMD,
        "host_terminate_cmd": ENV_HOST_TERMINATE_CMD,
        "loop_home": "XXN_LOOP_HOME",
    },
    "exit_codes": {
        "1": "预筛异常，降级执行常规巡检",
        "0": "检测到待巡检的变化或待办，唤醒巡检会话执行 loop patrol",
        "10": "无变化且无待处理项，静默跳过本次唤醒（0-token）",
        "other_or_unexecutable": "fail-safe 降级为常规巡检，绝不吞错或据此记录失联",
    },
    "snapshot_v1_extensions": {
        "rejected_scan_scopes": sorted(_INCOMPLETE_SCAN_SCOPES),
        "probe_meta": ["scan_scope", "incomplete", "verified", "prescreen_mode"],
        "session_fields": [
            "background_active",
            "active_background_tasks",
            "transient_grace_seconds",
            "state_changed_at",
        ],
    },
    "degradation_policy": {
        "no_prescreen_cmd": "未配置可执行外部预筛命令时，按 patrol.interval_minutes 周期运行常规巡检",
        "no_valid_snapshot": "无有效会话快照时，直接运行 loop patrol 输出 unverified_session_stale 提醒，绝不落账无持证失联",
    },
}

_MODE_PLAIN_SUMMARY: dict[PatrolCapabilityMode, str] = {
    "zero_token_ready": "已就绪（外部 0-token 预筛与实时会话快照均可用，无变化时静默跳过）",
    "snapshot_only": "已接入实时会话快照（未配置可执行外部预筛，按配置周期运行常规巡检）",
    "standard_fallback": "标准降级模式（未检测到可信实时会话快照，直接运行巡检仅输出超期提醒，不记无持证失联）",
}


def _is_windows_platform() -> bool:
    return os.name == "nt"


def _windows_executable_exts(env: Mapping[str, str]) -> frozenset[str]:
    raw_exts = env.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
    exts = {item.strip().lower() for item in raw_exts.split(";") if item.strip()}
    return frozenset(ext if ext.startswith(".") else f".{ext}" for ext in exts)


def _is_windows_executable_file(path: Path, *, env: Mapping[str, str]) -> bool:
    try:
        return path.is_file() and path.suffix.lower() in _windows_executable_exts(env)
    except OSError:
        return False


def _probe_prescreen_command(
    raw_cmd: Any, *, env: Mapping[str, str], env_var: str = ENV_PATROL_PRESCREEN_CMD,
) -> dict[str, Any]:
    info = {"env_var": env_var, "configured": False, "executable": False, "error": None}
    if raw_cmd is None or (isinstance(raw_cmd, str) and not raw_cmd.strip()):
        return info
    info["configured"] = True
    is_win = _is_windows_platform()
    try:
        parts = _split_command_string(raw_cmd.strip(), is_windows=is_win) if isinstance(raw_cmd, str) else raw_cmd
        if (not isinstance(parts, (list, tuple)) or not parts or not all(isinstance(p, str) for p in parts)
                or not parts[0].strip() or any("\0" in p for p in parts)):
            raise ValueError
    except ValueError:
        info["error"] = f"{env_var} 命令语法无效（引号未闭合或格式非法）"
        return info

    exe_token = parts[0]
    has_sep = (
        ("/" in exe_token or "\\" in exe_token)
        if is_win
        else (os.sep in exe_token or (bool(os.altsep) and str(os.altsep) in exe_token))
    )
    executable = False
    try:
        if has_sep:
            cand = Path(os.path.expanduser(exe_token))
            if is_win:
                if _is_windows_executable_file(cand, env=env):
                    executable = True
                elif not cand.suffix:
                    found = shutil.which(str(cand), path=env.get("PATH"))
                    executable = bool(found and _is_windows_executable_file(Path(found), env=env))
            else:
                executable = cand.is_file() and os.access(cand, os.X_OK)
        else:
            found = shutil.which(exe_token, path=env.get("PATH"))
            if found:
                found_path = Path(found)
                if is_win:
                    executable = _is_windows_executable_file(found_path, env=env)
                else:
                    executable = found_path.is_file() and os.access(found_path, os.X_OK)
    except OSError:
        executable = False

    info["executable"] = executable
    if not executable:
        info["error"] = f"{env_var} 指向的命令不可执行或未找到"
    return info


def _build_mount_guidance(mode: PatrolCapabilityMode) -> list[str]:
    if mode == "zero_token_ready":
        return [
            "外部 0-token 预筛命令与实时会话快照均已就绪；定时触发入口返回 10 时静默跳过、返回 0 时唤醒巡检，非 0/10 按 fail-safe 降级常规巡检。",
        ]
    if mode == "snapshot_only":
        return [
            "当前已接入可信实时会话快照；如需在无变化周期实现 0-token 跳过，可设置环境变量 XXN_LOOP_PATROL_PRESCREEN_CMD 指向符合预筛契约的可执行入口。",
            "未配置外部预筛命令时，按 patrol.interval_minutes 周期运行常规巡检即可。",
        ]
    return [
        "当前未检测到可信实时会话快照，已优雅降级：直接运行 loop patrol 会按台账阈值输出 unverified_session_stale 提醒，绝不落账无持证失联。",
        "如需启用完整实时会话校验与 0-token 预筛，可通过全局 --host-sessions、XXN_LOOP_HOST_SESSIONS 或 <loop_home>/host-sessions.json 提供可信 v1 快照，并按需配置 XXN_LOOP_PATROL_PRESCREEN_CMD。",
    ]


def probe_zero_token_patrol_capability(
    *,
    host_sessions: str | None = None,
    host_terminate_cmd: str | None = None,
    config: Mapping[str, Any] | None = None,
    loop_home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    now_fn: Callable[[], datetime] | None = None,
    captured_snapshot: Any | None = None,
) -> dict[str, Any]:
    """Read-only probe returning 3-state mode (`zero_token_ready` / `snapshot_only` / `standard_fallback`)."""
    eff_env = os.environ if env is None else env

    refresh, terminate = resolve_host_commands(host_terminate_cmd, eff_env, config or {})
    wakeup_cmd = resolve_host_wakeup_cmd(eff_env, config or {})
    prescreen_info = _probe_prescreen_command(eff_env.get(ENV_PATROL_PRESCREEN_CMD), env=eff_env)
    snap_path, snap_source = resolve_host_sessions_path(
        cli_path=host_sessions,
        config=config,
        env=eff_env,
        home_dir=loop_home,
    )

    snapshot_info: dict[str, Any] = {
        "source": snap_source,
        "path": str(snap_path) if snap_path is not None else None,
        "exists": False,
        "trusted": False,
        "updated_at": None,
        "error": None,
    }
    if captured_snapshot is not None:
        raw_err = getattr(captured_snapshot, "error", None)
        err_text = str(raw_err).strip() if isinstance(raw_err, str) and raw_err.strip() else None
        raw_updated = getattr(captured_snapshot, "updated_at", None)
        updated_at = str(raw_updated).strip() if isinstance(raw_updated, str) and raw_updated.strip() else None
        trusted = bool(getattr(captured_snapshot, "trusted", False))
        snapshot_info["exists"] = trusted or (
            err_text is not None
            and not err_text.startswith("H6 宿主会话快照不存在：")
            and "未配置本机宿主会话注册表" not in err_text
        )
        snapshot_info["trusted"] = trusted
        snapshot_info["updated_at"] = updated_at
        snapshot_info["error"] = None if trusted else err_text
    elif snap_path is None:
        snapshot_info["error"] = "当前 Loop 根目录路径不可在本地直接探测"
    else:
        try:
            snap_is_file = snap_path.is_file()
        except OSError as exc:
            snapshot_info["error"] = f"无法访问会话快照文件：{exc}"
        else:
            if not snap_is_file:
                snapshot_info["error"] = f"未检测到会话快照文件：{snap_path}"
            else:
                snapshot_info["exists"] = True
                try:
                    store = FileHostSessionStore(snap_path, now_fn=now_fn)
                    snap = store.query_sessions()
                except OSError as exc:
                    snapshot_info["error"] = f"无法读取会话快照文件：{exc}"
                else:
                    snapshot_info["trusted"] = bool(snap.trusted)
                    snapshot_info["updated_at"] = snap.updated_at
                    snapshot_info["error"] = snap.error

    if prescreen_info["executable"] and snapshot_info["trusted"]:
        mode: PatrolCapabilityMode = "zero_token_ready"
    elif snapshot_info["trusted"]:
        mode = "snapshot_only"
    else:
        mode = "standard_fallback"

    return {
        "readonly": True,
        "mode": mode,
        "prescreen": prescreen_info,
        "host_wakeup_cmd": _probe_prescreen_command(wakeup_cmd, env=eff_env, env_var=ENV_HOST_WAKEUP_CMD),
        "host_refresh_cmd": _probe_prescreen_command(refresh, env=eff_env, env_var=ENV_HOST_REFRESH_CMD),
        "host_terminate_cmd": _probe_prescreen_command(terminate, env=eff_env, env_var=ENV_HOST_TERMINATE_CMD),
        "snapshot": snapshot_info,
        "mount_guidance": _build_mount_guidance(mode),
        "degradation_policy": dict(ZERO_TOKEN_PRESCREEN_CONTRACT["degradation_policy"]),
        "contract": ZERO_TOKEN_PRESCREEN_CONTRACT,
    }


def summarize_patrol_capability(probe_result: Mapping[str, Any]) -> dict[str, Any]:
    """Return a concise 3-state capability summary safe for `loop help` and `loop patrol --dry-run`."""
    raw_mode = str(probe_result.get("mode") or "standard_fallback")
    mode: PatrolCapabilityMode = (
        raw_mode
        if raw_mode in ("zero_token_ready", "snapshot_only", "standard_fallback")
        else "standard_fallback"
    )
    prescreen = probe_result.get("prescreen") if isinstance(probe_result.get("prescreen"), Mapping) else {}
    snapshot = probe_result.get("snapshot") if isinstance(probe_result.get("snapshot"), Mapping) else {}
    return {
        "mode": mode,
        "prescreen_configured": bool(prescreen.get("configured")),
        "prescreen_executable": bool(prescreen.get("executable")),
        "snapshot_trusted": bool(snapshot.get("trusted")),
        "snapshot_source": snapshot.get("source"),
        "summary": _MODE_PLAIN_SUMMARY[mode],
    }


def format_zero_token_patrol_lines(probe_result: Mapping[str, Any] | None) -> list[str]:
    """Render concise Chinese diagnostic lines for `loop doctor --format text`."""
    if not isinstance(probe_result, Mapping):
        return []
    mode = str(probe_result.get("mode") or "standard_fallback")
    prescreen = probe_result.get("prescreen") if isinstance(probe_result.get("prescreen"), Mapping) else {}
    snapshot = probe_result.get("snapshot") if isinstance(probe_result.get("snapshot"), Mapping) else {}

    if prescreen.get("executable"):
        pre_label = "可用"
    elif prescreen.get("configured"):
        pre_label = "已配置但不可执行（fail-safe 降级）"
    else:
        pre_label = "未配置（按周期巡检）"

    if snapshot.get("trusted"):
        snap_label = f"可信（来源={snapshot.get('source')}）"
    elif snapshot.get("exists"):
        snap_label = f"存在但不可信（来源={snapshot.get('source')}，已降级）"
    else:
        snap_label = f"未提供（来源={snapshot.get('source')}，已降级）"

    lines = [f"0-Token 巡检探测：mode={mode} | 外部预筛={pre_label} | 会话快照={snap_label}"]
    for field in ("host_refresh_cmd", "host_terminate_cmd", "host_wakeup_cmd"):
        cmd = probe_result.get(field) or {}
        status = "可执行" if cmd.get("executable") else "不可执行" if cmd.get("configured") else "未配置"
        lines.append(f"{field}（静态检查）：{status}")
    lines.append("快照拒收范围：scan_scope=first_line_only / partial")
    guidance = probe_result.get("mount_guidance")
    if isinstance(guidance, list) and guidance:
        lines.append(f"巡检挂载与降级：{guidance[0]}")
    return lines


def format_patrol_prescreen_contract_text() -> str:
    """Render host-neutral 0-token prescreen contract text for CLI help and doctor reuse."""
    return "\n".join(
        [
            "外部 0-Token 巡检预筛接口契约（宿主中立，零强制依赖）：",
            f"  环境变量：{ENV_PATROL_PRESCREEN_CMD}（预筛命令）、{ENV_HOST_SESSIONS}（会话快照路径）、XXN_LOOP_HOME（Loop 根目录）",
            "  停机刷新：XXN_LOOP_HOST_REFRESH_CMD > host_refresh_cmd，拒收 scan_scope=first_line_only/partial。",
            "  停机命令：--host-terminate-cmd > XXN_LOOP_HOST_TERMINATE_CMD > host_terminate_cmd。",
            "  标准退出码：0 = 需唤醒执行 loop patrol；10 = 无变化静默跳过（0-token）；其他/不可执行 = fail-safe 降级常规巡检（绝不吞错或记失联）",
            "  快照 v1 扩展：顶层 probe_meta（scan_scope/incomplete/verified/prescreen_mode）；会话项（background_active/active_background_tasks/transient_grace_seconds/state_changed_at）",
            "  优雅降级：未配预筛按 patrol.interval_minutes 常规巡检；无有效快照直接跑 loop patrol 仅输出 unverified_session_stale 提醒，绝不记无持证失联。",
        ]
    )
