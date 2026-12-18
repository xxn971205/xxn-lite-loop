"""Read-only environment diagnostics (`loop doctor`)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .config_layers import GENERIC_RULE_ISOLATION_GUIDANCE, _format_methods_and_hints_lines
from .config_schema import (
    _discover_repo_dir_from_cwd,
    _norm_path,
    reject_legacy_json_preferences,
    validate_repos_config_flags,
    validate_loop_home_layout,
    validate_preferences_for_doctor,
)
from .engine import load_methods_for_unit
from .forge import now_iso
from .guard import hook_script_paths
from .onboarding import machine_next_step_lines
from .patrol_probe import format_zero_token_patrol_lines, probe_zero_token_patrol_capability
from .paths import (
    active_loop_home,
    is_windows_style_path,
    parse_loop_workdir,
    to_windows_extended_path,
)
from .schema import ValidationError
from .skills_catalog import inspect_methods_overrides, summarize_hints_sources
from .write_ops import load_config

__all__ = [
    "cmd_doctor",
    "detect_default_shell",
    "detect_os_name",
    "format_doctor_text",
    "probe_cli_tools",
    "probe_windows_long_paths_enabled",
    "run_doctor",
]

_CLI_TOOL_NAMES: tuple[str, ...] = ("git", "uv", "gh", "glab")
_SAMPLE_WIN_LONG_PATH = "C:\\Users\\demo\\.xxn-loop\\work\\team+api-1\\3.1#1\\team+api"

_REAL_SUBPROCESS_RUN = subprocess.run
_TOOL_PROBE_CACHE: dict[tuple[str, str], bool] = {}


def detect_os_name() -> str:
    """Return canonical OS identifier (`macos`, `windows`, `linux`, or `sys.platform`)."""
    if sys.platform == "darwin":
        return "macos"
    if os.name == "nt" or sys.platform.startswith("win"):
        return "windows"
    if sys.platform.startswith("linux"):
        return "linux"
    return sys.platform


def detect_default_shell() -> str:
    """Return canonical default shell (`powershell` on Windows, `posix` elsewhere)."""
    return "powershell" if (os.name == "nt" or sys.platform.startswith("win")) else "posix"


def probe_windows_long_paths_enabled() -> bool | None:
    """Read Windows HKLM LongPathsEnabled registry value; returns None on non-Windows or error."""
    if os.name != "nt":
        return None
    try:
        import winreg  # type: ignore[import-not-found]

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem"
        ) as key:
            value, _ = winreg.QueryValueEx(key, "LongPathsEnabled")
        return bool(value == 1)
    except OSError:
        return None


def _default_tool_probe(name: str) -> bool:
    exe = shutil.which(name)
    if not exe:
        return False
    use_cache = subprocess.run is _REAL_SUBPROCESS_RUN
    cache_key = (name, os.path.abspath(exe))
    if use_cache and cache_key in _TOOL_PROBE_CACHE:
        return _TOOL_PROBE_CACHE[cache_key]
    probe_env = os.environ.copy()
    probe_env["GH_NO_UPDATE_NOTIFIER"] = "1"
    probe_env["GH_NO_EXTENSION_UPDATE_NOTIFIER"] = "1"
    probe_env["GH_PROMPT_DISABLED"] = "1"
    probe_env["GLAB_CHECK_UPDATE"] = "false"
    probe_env["GIT_TERMINAL_PROMPT"] = "0"
    timed_out = False
    try:
        with tempfile.TemporaryDirectory(prefix="xxn-loop-probe-", ignore_cleanup_errors=True) as probe_dir:
            for env_key in (
                "HOME",
                "USERPROFILE",
                "XDG_CONFIG_HOME",
                "XDG_STATE_HOME",
                "XDG_CACHE_HOME",
                "GH_CONFIG_DIR",
                "GLAB_CONFIG_DIR",
                "APPDATA",
                "LOCALAPPDATA",
            ):
                probe_env[env_key] = probe_dir
            proc = subprocess.run(
                [exe, "--version"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=probe_env,
                timeout=10,
                check=False,
            )
    except subprocess.TimeoutExpired:
        timed_out = True
        ok = False
    except OSError:
        ok = False
    else:
        ok = proc.returncode == 0
    if use_cache and not timed_out:
        _TOOL_PROBE_CACHE[cache_key] = ok
    return ok


def probe_cli_tools(tool_probe: Callable[[str], str | bool | None] | None = None) -> dict[str, bool]:
    """Probe availability of required/optional CLI tools in the active terminal PATH."""
    probe = _default_tool_probe if tool_probe is None else tool_probe
    return {tool: bool(probe(tool)) for tool in _CLI_TOOL_NAMES}


def format_doctor_text(report: Mapping[str, Any]) -> str:
    """Render a concise read-only Chinese diagnostic summary (zero host-specific brand names)."""
    wlp = report.get("windows_long_path") or {}
    wlp_cn = (
        ("已开启" if wlp.get("enabled") is True else ("未开启" if wlp.get("enabled") is False else "未知"))
        if wlp.get("applicable")
        else "不适用（非 Windows）"
    )
    tools = report.get("cli_tools") or {}
    tools_str = ", ".join(f"{name}={'可用' if tools.get(name) else '缺失'}" for name in _CLI_TOOL_NAMES)
    hooks = report.get("hooks") or {}
    lines: list[str] = [
        f"Loop 环境自检：{'通过' if report.get('ok') else '失败'}",
        f"系统与外壳：os={report.get('os')} | default_shell={report.get('default_shell')} | platform={report.get('platform')}",
        f"Loop 根目录：{report.get('loop_home') or '(非法)'}",
        f"Windows 长路径：{wlp_cn}（扩展路径 helper={'正常' if wlp.get('helper_ok') else '异常'}）",
        f"命令行工具：{tools_str}",
        f"守门 Hook 脚本：{'已就绪' if hooks.get('scripts_ready') else '缺失'}（POSIX: {hooks.get('posix_script')} | PowerShell: {hooks.get('powershell_script')}）",
        f"全局规则隔离：{report.get('rule_isolation') or GENERIC_RULE_ISOLATION_GUIDANCE}",
    ]
    lines.extend(_format_methods_and_hints_lines(report))
    lines.extend(format_zero_token_patrol_lines(report.get("zero_token_patrol")))
    failed_checks = [c for c in report.get("checks", []) if isinstance(c, dict) and not c.get("ok")]
    if failed_checks:
        lines.extend(["异常项：", *(f"  - {c.get('name')}: {c.get('error', '检查未通过')}" for c in failed_checks)])
    lines.extend(machine_next_step_lines(bool(report.get("ok"))))
    return "\n".join(lines)


def run_doctor(
    *,
    config_path: str | Path = ".loop-config.json",
    config_explicit: bool = False,
    tool_probe: Callable[[str], str | bool | None] | None = None,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    host_sessions: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run strictly read-only environment, CLI tool, config, preference, method, and hook diagnostics."""
    env_map = os.environ if env is None else env
    eff_cwd = os.getcwd() if cwd is None else cwd

    checks: list[dict[str, Any]] = []
    env_ok = True
    raw_env_home = env_map.get("XXN_LOOP_HOME")
    resolved_home: str | None = None
    case_normalized = False
    try:
        resolved_home = active_loop_home(env=env_map)
        if raw_env_home and os.name != "nt" and not is_windows_style_path(raw_env_home):
            raw_real = os.path.realpath(os.path.expanduser(raw_env_home)).rstrip("/")
            case_normalized = raw_real != resolved_home
        checks.append(
            {
                "name": "loop_home",
                "ok": True,
                "raw": raw_env_home,
                "resolved": resolved_home,
                "case_normalized": case_normalized,
            }
        )
    except ValueError as exc:
        env_ok = False
        checks.append({"name": "loop_home", "ok": False, "error": str(exc)})

    ctx = parse_loop_workdir(eff_cwd)
    checks.append(
        {
            "name": "cwd",
            "ok": True,
            "cwd": eff_cwd,
            "role": ctx.role if ctx else None,
            "unit_id": ctx.unit_id if ctx else None,
            "attempt": ctx.attempt if ctx else None,
        }
    )

    cfg_path = Path(config_path)
    if not cfg_path.is_absolute():
        cfg_path = Path(eff_cwd) / cfg_path
    local_home = (
        None
        if (resolved_home is None or (os.name != "nt" and is_windows_style_path(resolved_home)))
        else Path(resolved_home)
    )
    active_cfg_path: Path | None = cfg_path if cfg_path.is_file() else None
    if active_cfg_path is None and not config_explicit and local_home is not None:
        home_cfg = local_home / ".loop-config.json"
        if home_cfg.is_file():
            active_cfg_path = home_cfg

    loaded_cfg: dict[str, Any] | None = None
    if active_cfg_path is not None:
        try:
            cfg = load_config(active_cfg_path)
            if not isinstance(cfg, dict):
                raise ValidationError(f"配置文件 {active_cfg_path} 根节点必须是 JSON 对象")
            loaded_cfg = cfg
            validate_repos_config_flags(cfg)
            reject_legacy_json_preferences(cfg, source_label=str(active_cfg_path))
            checks.append(
                {
                    "name": "config",
                    "ok": True,
                    "path": str(active_cfg_path),
                    "owner": cfg.get("owner"),
                    "repos": cfg.get("repos", []),
                }
            )
        except Exception as exc:
            env_ok = False
            checks.append({"name": "config", "ok": False, "path": str(active_cfg_path), "error": str(exc)})
    else:
        checks.append({"name": "config", "ok": True, "path": str(cfg_path), "exists": False})

    if resolved_home is not None:
        layout_errors = validate_loop_home_layout(resolved_home)
        if layout_errors:
            env_ok = False
            checks.append({"name": "loop_home_layout", "ok": False, "errors": layout_errors, "error": "；".join(layout_errors)})
        else:
            checks.append({"name": "loop_home_layout", "ok": True, "errors": []})

        pref_check = validate_preferences_for_doctor(loop_home=resolved_home, config_data=loaded_cfg, cwd=eff_cwd)
        if not pref_check["ok"]:
            env_ok = False
        checks.append(pref_check)

    methods = load_methods_for_unit("阶段", "1", loop_home=resolved_home)
    methods_overrides = inspect_methods_overrides(loop_home=resolved_home, env=env_map)
    discovered_repo = _discover_repo_dir_from_cwd(eff_cwd, local_home)
    if discovered_repo is not None and local_home is not None:
        if _norm_path(discovered_repo / ".xxn-loop") == _norm_path(local_home):
            discovered_repo = None
    hints_summary = summarize_hints_sources(repo_dir=discovered_repo, loop_home=resolved_home, env=env_map)
    methods_ok = bool(methods["common_text"])
    env_ok = env_ok and methods_ok
    checks.append(
        {
            "name": "methods",
            "ok": methods_ok,
            "common_source": methods["common_source"],
            "common_path": methods["common_path"],
            "total": methods_overrides["total"],
            "override_count": methods_overrides["override_count"],
            "aligned_count": methods_overrides["aligned_count"],
            "drifted_count": methods_overrides["drifted_count"],
            "untracked_count": methods_overrides["untracked_count"],
        }
    )

    sample_long = to_windows_extended_path(_SAMPLE_WIN_LONG_PATH)
    helper_ok = sample_long.startswith("\\\\?\\")
    env_ok = env_ok and helper_ok
    checks.append({"name": "windows_long_path_helper", "ok": helper_ok, "sample": sample_long})

    cli_tools = probe_cli_tools(tool_probe=tool_probe)
    has_git = bool(cli_tools.get("git"))
    has_forge_cli = bool(cli_tools.get("gh") or cli_tools.get("glab"))
    if has_git and has_forge_cli:
        checks.append({"name": "cli_tools", "ok": True, "tools": cli_tools})
    else:
        env_ok = False
        missing_parts = [p for ok, p in ((has_git, "git"), (has_forge_cli, "gh/glab（至少需安装其一）")) if not ok]
        checks.append(
            {
                "name": "cli_tools",
                "ok": False,
                "tools": cli_tools,
                "error": f"当前终端 PATH 缺少或不可执行必要命令行工具：{' 与 '.join(missing_parts)}",
            }
        )

    patrol_probe = probe_zero_token_patrol_capability(
        host_sessions=host_sessions,
        config=loaded_cfg,
        loop_home=resolved_home,
        env=env_map,
    )
    checks.append(
        {
            "name": "zero_token_patrol",
            "ok": True,
            "mode": patrol_probe["mode"],
            "prescreen_configured": patrol_probe["prescreen"]["configured"],
            "prescreen_executable": patrol_probe["prescreen"]["executable"],
            "snapshot_trusted": patrol_probe["snapshot"]["trusted"],
            "snapshot_source": patrol_probe["snapshot"]["source"],
        }
    )

    windows_long_path = {"applicable": os.name == "nt", "enabled": probe_windows_long_paths_enabled(), "helper_ok": helper_ok}
    raw_hooks = hook_script_paths()
    hooks = {
        "posix_script": raw_hooks["posix"],
        "powershell_script": raw_hooks["powershell"],
        "scripts_ready": bool(raw_hooks["posix_exists"] and raw_hooks["powershell_exists"]),
    }

    report: dict[str, Any] = {
        "ok": env_ok,
        "readonly": True,
        "platform": sys.platform,
        "os": detect_os_name(),
        "default_shell": detect_default_shell(),
        "checked_at": now_iso(),
        "loop_home": resolved_home,
        "raw_loop_home": raw_env_home,
        "windows_long_path": windows_long_path,
        "cli_tools": cli_tools,
        "hooks": hooks,
        "rule_isolation": GENERIC_RULE_ISOLATION_GUIDANCE,
        "methods_overrides": methods_overrides,
        "drift_warnings": list(methods_overrides["drift_warnings"]),
        "hints_summary": hints_summary,
        "zero_token_patrol": patrol_probe,
        "checks": checks,
    }
    return (0 if env_ok else 1), report


def cmd_doctor(args: argparse.Namespace) -> int:
    """Read-only `loop doctor` CLI handler."""
    env_cfg = (os.environ.get("LOOP_CONFIG") or "").strip()
    explicit_flag = bool(getattr(args, "_config_explicit", False))
    config_explicit = explicit_flag or bool(env_cfg)
    cfg_arg = getattr(args, "config", ".loop-config.json") if (explicit_flag or not env_cfg) else env_cfg
    raw_hs = getattr(args, "host_sessions", None)
    rc, report = run_doctor(
        config_path=cfg_arg,
        config_explicit=config_explicit,
        host_sessions=raw_hs if isinstance(raw_hs, str) else None,
    )
    fmt = "json" if getattr(args, "json_flag", False) else (getattr(args, "format", "json") or "json")
    print(format_doctor_text(report) if fmt == "text" else json.dumps(report, ensure_ascii=False, indent=2))
    return rc
