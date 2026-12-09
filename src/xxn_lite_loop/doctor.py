"""5.4 Host capability self-check (`loop doctor`) and `<loop_home>/host.yaml` contract."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .config_layers import GENERIC_RULE_ISOLATION_GUIDANCE
from .config_schema import (
    extract_legacy_json_preferences,
    validate_loop_home_layout,
    validate_preferences_for_doctor,
)
from .engine import load_methods_for_unit, parse_session_limit
from .file_locks import atomic_write_text
from .guard import hook_script_paths
from .paths import (
    _is_valid_abs_session_root_syntax,
    active_loop_home,
    classify_loop_workdir,
    is_path_within_session_root,
    is_windows_style_path,
    parse_loop_workdir,
    probe_dir_case_sensitive,
    to_windows_extended_path,
)
from .schema import ValidationError, parse_yaml_document
from .forge import now_iso
from .onboarding import machine_next_step_lines
from .write_log import resolve_loop_storage_dir
from .write_ops import load_config

__all__ = [
    "ALL_CAPABILITIES", "CAPABILITY_LABELS", "DEGRADATION_RULES",
    "OPTIONAL_CAPABILITIES", "REQUIRED_CAPABILITIES",
    "check_write_host_yaml_permission", "cmd_doctor",
    "detect_default_shell", "detect_os_name", "dump_host_yaml",
    "evaluate_host_capabilities", "format_doctor_text",
    "load_capabilities_file", "load_host_profile", "parse_cap_override",
    "probe_cli_tools", "probe_windows_long_paths_enabled", "run_doctor",
]

REQUIRED_CAPABILITIES: tuple[str, ...] = ("H1", "H2", "H3", "H6", "H9")
OPTIONAL_CAPABILITIES: tuple[str, ...] = ("H4", "H5", "H7", "H8")
ALL_CAPABILITIES: tuple[str, ...] = ("H1", "H2", "H3", "H4", "H5", "H6", "H7", "H8", "H9")

DEGRADATION_RULES: tuple[tuple[str, str, str], ...] = (
    ("A", "H4", "改为定时查 Git"),
    ("B", "H5", "调度顺带巡检，群手动拉"),
    ("C", "H7", "查偏离只看 Git 与 PR"),
    ("D", "H8", "脚本校验+分支保护+对账"),
)

CAPABILITY_LABELS: dict[str, str] = {
    "H1": "开顶层会话（标题/首条消息/可选模型/双平台目录/组员可见可插话）",
    "H2": "分清顶层会话与子代理（不以子代理顶替顶层会话）",
    "H3": "会话内可在当前系统终端运行本机命令（loop、git、gh/glab）",
    "H4": "给指定顶层会话发门铃消息并排队逐条处理",
    "H5": "定时任务（按间隔触发巡检或群跟进）",
    "H6": "查会话状态（运行中/已结束必有，空闲可唤醒视为运行中）",
    "H7": "读取会话对话内容（供巡检核实是否偏离）",
    "H8": "命令前拦截 Hook（仅挂在 Loop 开出的会话上）",
    "H9": "结束会话（按目标真正结束顶层会话并经 H6 核实退出）",
}

_VALID_CAP_SOURCES = frozenset({"declared", "measured", "unknown"})
_VALID_HOST_STATUSES = frozenset({"eligible", "ineligible", "unverified"})
_SIMPLE_YAML_IDENT_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_CLI_TOOL_NAMES: tuple[str, ...] = ("git", "uv", "gh", "glab")
_SAMPLE_WIN_LONG_PATH = "C:\\Users\\demo\\.xxn-loop\\work\\team+api-1\\3.1#1\\team+api"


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


_REAL_SUBPROCESS_RUN = subprocess.run
_TOOL_PROBE_CACHE: dict[tuple[str, str], bool] = {}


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


def parse_cap_override(spec: str) -> tuple[str, bool | None]:
    """Parse a single `--cap Hx=true|false|unknown|null` override (case-insensitive)."""
    if not isinstance(spec, str) or "=" not in spec:
        raise ValidationError(f"非法 --cap 参数 {spec!r}：格式必须为 Hx=true|false|unknown|null")
    key_raw, _, val_raw = spec.partition("=")
    key = key_raw.strip().upper()
    if key not in ALL_CAPABILITIES:
        raise ValidationError(f"未知宿主能力编号 {key_raw!r}（仅允许 {', '.join(ALL_CAPABILITIES)}）")
    val_low = val_raw.strip().lower()
    if val_low == "true":
        return key, True
    if val_low == "false":
        return key, False
    if val_low in {"unknown", "null"}:
        return key, None
    raise ValidationError(f"非法能力取值 {spec!r}：仅允许 true / false / unknown / null")


def _coerce_declared_cap_value(key: str, raw_val: Any) -> bool | None:
    if isinstance(raw_val, bool):
        return raw_val
    if raw_val is None or (isinstance(raw_val, str) and raw_val.strip().lower() in {"unknown", "null"}):
        return None
    if isinstance(raw_val, dict):
        if (set(raw_val.keys()) - {"supported", "source"}) or "supported" not in raw_val:
            raise ValidationError(f"能力 {key} 的对象结构非法（仅允许 supported 与可选 source），收到: {raw_val!r}")
        if "source" in raw_val and (
            not isinstance(raw_val["source"], str) or raw_val["source"] not in _VALID_CAP_SOURCES
        ):
            raise ValidationError(f"能力 {key} 的 source 非法：{raw_val['source']!r}")
        inner = raw_val["supported"]
        if isinstance(inner, dict):
            raise ValidationError(f"能力 {key} 的 supported 不能为嵌套对象")
        return _coerce_declared_cap_value(key, inner)
    raise ValidationError(f"能力 {key} 的取值非法：{raw_val!r}（仅允许布尔值 true/false 或 null/unknown）")


def _json_loads_no_duplicate_keys(raw: str) -> Any:
    def _pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValidationError(f"duplicate JSON key: {k!r}")
            out[k] = v
        return out

    return json.loads(raw, object_pairs_hook=_pairs_hook)


def load_capabilities_file(path: str | Path) -> dict[str, bool | None]:
    """Load declared capabilities from a JSON or standalone YAML file."""
    file_path = Path(path)
    try:
        raw_text = file_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValidationError(f"无法读取能力声明文件 {file_path}: {exc}") from exc

    stripped = raw_text.lstrip("\ufeff").strip()
    if not stripped:
        return {}

    parsed: Any
    if stripped.startswith(("{", "[")):
        try:
            parsed = _json_loads_no_duplicate_keys(stripped)
        except json.JSONDecodeError:
            parsed = parse_yaml_document(raw_text, reject_duplicate_keys=True)
    else:
        parsed = parse_yaml_document(raw_text, reject_duplicate_keys=True)

    if not isinstance(parsed, dict):
        raise ValidationError(f"能力声明文件 {file_path} 顶层必须为映射对象")

    if "capabilities" in parsed:
        extra_top = set(parsed.keys()) - {"capabilities"}
        if extra_top:
            raise ValidationError(f"能力声明文件 {file_path} 包含未知顶层字段：{sorted(extra_top)}")
        cap_map = parsed["capabilities"]
        if not isinstance(cap_map, dict):
            raise ValidationError(f"能力声明文件 {file_path} 的 capabilities 必须为映射对象")
    else:
        cap_map = parsed

    out: dict[str, bool | None] = {}
    for raw_key, raw_val in cap_map.items():
        if not isinstance(raw_key, str):
            raise ValidationError(f"能力声明键名必须为字符串，收到: {raw_key!r}")
        key = raw_key.strip().upper()
        if key not in ALL_CAPABILITIES:
            raise ValidationError(f"能力声明文件包含未知能力编号 {raw_key!r}（仅允许 {', '.join(ALL_CAPABILITIES)}）")
        if key in out:
            raise ValidationError(f"能力声明文件存在重复能力键（忽略大小写冲突）: {key}")
        out[key] = _coerce_declared_cap_value(key, raw_val)
    return out


def evaluate_host_capabilities(
    declared: Mapping[str, bool | None],
    cli_tools: Mapping[str, bool],
    *,
    strict_host: bool = False,
) -> dict[str, Any]:
    """Evaluate H1-H9 capability table, real H3 probe (B-8), 3-state status, and degradations A-D."""
    has_git = bool(cli_tools.get("git"))
    has_forge_cli = bool(cli_tools.get("gh") or cli_tools.get("glab"))
    h3_measured_ok = has_git and has_forge_cli

    capabilities: dict[str, dict[str, Any]] = {}
    for cap in ALL_CAPABILITIES:
        if cap == "H3":
            if declared.get("H3") is False:
                capabilities["H3"] = {"supported": False, "source": "declared"}
            elif not h3_measured_ok:
                capabilities["H3"] = {"supported": False, "source": "measured"}
            else:
                capabilities["H3"] = {"supported": True, "source": "measured"}
        else:
            val = declared.get(cap)
            capabilities[cap] = (
                {"supported": val, "source": "declared"}
                if isinstance(val, bool)
                else {"supported": None, "source": "unknown"}
            )

    degradations = [
        {"level": level, "missing": cap, "effect": effect}
        for level, cap, effect in DEGRADATION_RULES
        if capabilities[cap]["supported"] is False
    ]
    unverified_optional = [c for c in OPTIONAL_CAPABILITIES if capabilities[c]["supported"] is None]

    rejection_reasons: list[str] = []
    for cap in REQUIRED_CAPABILITIES:
        if capabilities[cap]["supported"] is False:
            if cap == "H3":
                if declared.get("H3") is False:
                    rejection_reasons.append("必须能力 H3 不可用（已声明不支持终端执行命令）")
                if not h3_measured_ok:
                    missing_parts = [p for ok, p in ((has_git, "git"), (has_forge_cli, "gh/glab（至少需安装其一）")) if not ok]
                    rejection_reasons.append(f"必须能力 H3 实测失败：当前终端 PATH 缺少或不可执行 {' 与 '.join(missing_parts)}")
            else:
                rejection_reasons.append(f"必须能力 {cap} 不可用：{CAPABILITY_LABELS[cap]}")

    if capabilities["H4"]["supported"] is False and capabilities["H5"]["supported"] is False:
        rejection_reasons.append("可选能力 H4（发门铃消息）与 H5（定时任务）不可同时缺失，至少须具备一项")

    all_req_true = all(capabilities[c]["supported"] is True for c in REQUIRED_CAPABILITIES)
    h4_or_h5_true = capabilities["H4"]["supported"] is True or capabilities["H5"]["supported"] is True

    if rejection_reasons:
        host_status, host_eligible = "ineligible", False
    elif all_req_true and h4_or_h5_true:
        host_status, host_eligible = "eligible", True
    elif strict_host:
        host_status, host_eligible = "ineligible", False
        missing_req = [c for c in REQUIRED_CAPABILITIES if capabilities[c]["supported"] is None]
        if missing_req:
            rejection_reasons.append(f"严格验收模式（--strict-host）下存在未确认的必须能力：{', '.join(missing_req)}")
        if not h4_or_h5_true:
            rejection_reasons.append("严格验收模式（--strict-host）要求 H4 与 H5 至少确认一项为支持，当前尚未确认")
    else:
        host_status, host_eligible = "unverified", None

    return {
        "capabilities": capabilities, "host_status": host_status, "host_eligible": host_eligible,
        "rejection_reasons": rejection_reasons, "unverified_optional_capabilities": unverified_optional,
        "degradations": degradations,
    }


def check_write_host_yaml_permission(
    *, cwd: str | None = None, env: Mapping[str, str] | None = None
) -> None:
    """Enforce Blueprint §5.3 B-9 double-layer write guard for `--write-host-yaml`."""
    try:
        active_loop_home()
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    env_map = os.environ if env is None else env
    eff_cwd = os.getcwd() if cwd is None else cwd

    if "XXN_LOOP_SESSION_ROOT" in env_map:
        if env_map.get("XXN_LOOP_HOME") == "":
            raise ValidationError("已设置 XXN_LOOP_SESSION_ROOT 时，XXN_LOOP_HOME 不得为空字符串，禁止写入 host.yaml")
        raw_sr = env_map["XXN_LOOP_SESSION_ROOT"]
        if not _is_valid_abs_session_root_syntax(raw_sr):
            raise ValidationError(
                f"XXN_LOOP_SESSION_ROOT 必须为合法规范绝对路径且不能留空或含首尾空白，禁止写入 host.yaml，收到: {raw_sr!r}"
            )
        sr_cls = classify_loop_workdir(raw_sr)
        if sr_cls.state != "outside_loop_home":
            if sr_cls.state != "valid_role" or sr_cls.context is None or sr_cls.context.role != "搭档":
                role_label = sr_cls.context.role if sr_cls.context is not None else "未识别角色"
                raise ValidationError(
                    f"受管会话（{role_label}）禁止执行 loop doctor --write-host-yaml，仅搭档会话或 Loop 根目录外终端允许写入 host.yaml"
                )
            cwd_cls = classify_loop_workdir(eff_cwd)
            if cwd_cls.state != "outside_loop_home":
                if cwd_cls.state != "valid_role" or cwd_cls.context is None or cwd_cls.context.role != "搭档":
                    cwd_role = cwd_cls.context.role if cwd_cls.context is not None else "未识别角色"
                    raise ValidationError(f"当前工作目录（{cwd_role}）不在搭档会话根目录下，禁止写入 host.yaml")
                ok_sub, _, _, err_msg = is_path_within_session_root(eff_cwd, raw_sr, cwd_ctx=cwd_cls.context)
                if not ok_sub:
                    raise ValidationError(err_msg)
            return

    cwd_cls = classify_loop_workdir(eff_cwd)
    if cwd_cls.state == "outside_loop_home":
        return
    if cwd_cls.state == "valid_role" and cwd_cls.context is not None and cwd_cls.context.role == "搭档":
        return
    role_label = cwd_cls.context.role if cwd_cls.context is not None else "未识别角色"
    raise ValidationError(
        f"{role_label}目录禁止执行 loop doctor --write-host-yaml，仅搭档会话或 Loop 根目录外终端允许写入 host.yaml"
    )


def _yaml_bool(val: bool | None) -> str:
    return "true" if val is True else ("false" if val is False else "null")


def _yaml_str(val: str | None) -> str:
    return "null" if val is None else json.dumps(val, ensure_ascii=False)


def _yaml_ident(val: str) -> str:
    return val if _SIMPLE_YAML_IDENT_RE.fullmatch(val) else json.dumps(val, ensure_ascii=False)


def _yaml_list(name: str, items: Sequence[Any], fmt: Callable[[Any], str]) -> list[str]:
    return [f"{name}:", *(f"  - {fmt(x)}" for x in items)] if items else [f"{name}: []"]


def dump_host_yaml(profile: Mapping[str, Any]) -> str:
    """Serialize a normalized host profile to deterministic pure-stdlib YAML (`v: 1`)."""
    lh, wlp, tools, hooks = profile["loop_home"], profile["windows_long_path"], profile["cli_tools"], profile["hooks"]
    caps = profile["capabilities"]
    lines: list[str] = [
        f"v: {int(profile.get('v', 1))}",
        f"checked_at: {_yaml_str(str(profile['checked_at']))}",
        f"os: {_yaml_ident(str(profile['os']))}",
        f"default_shell: {_yaml_ident(str(profile['default_shell']))}",
        "loop_home:",
        f"  raw: {_yaml_str(lh.get('raw'))}",
        f"  resolved: {_yaml_str(lh.get('resolved'))}",
        f"  case_normalized: {_yaml_bool(bool(lh.get('case_normalized')))}",
        f"  case_sensitive: {_yaml_bool(lh.get('case_sensitive'))}",
        "windows_long_path:",
        f"  applicable: {_yaml_bool(bool(wlp.get('applicable')))}",
        f"  enabled: {_yaml_bool(wlp.get('enabled'))}",
        f"  helper_ok: {_yaml_bool(bool(wlp.get('helper_ok')))}",
        "cli_tools:",
        *(f"  {t}: {_yaml_bool(bool(tools.get(t)))}" for t in _CLI_TOOL_NAMES),
        "hooks:",
        f"  posix_script: {_yaml_str(hooks.get('posix_script'))}",
        f"  powershell_script: {_yaml_str(hooks.get('powershell_script'))}",
        f"  scripts_ready: {_yaml_bool(bool(hooks.get('scripts_ready')))}",
        "capabilities:",
        *(
            f"  {cap}: {{ supported: {_yaml_bool((caps.get(cap) or {}).get('supported'))}, "
            f"source: {_yaml_ident(str((caps.get(cap) or {}).get('source', 'unknown')))} }}"
            for cap in ALL_CAPABILITIES
        ),
        f"host_status: {_yaml_ident(str(profile['host_status']))}",
        f"host_eligible: {_yaml_bool(profile.get('host_eligible'))}",
        *_yaml_list("rejection_reasons", list(profile.get("rejection_reasons") or []), lambda r: _yaml_str(str(r))),
        *_yaml_list("unverified_optional_capabilities", list(profile.get("unverified_optional_capabilities") or []), lambda c: _yaml_ident(str(c))),
    ]
    degradations = list(profile.get("degradations") or [])
    if degradations:
        lines.append("degradations:")
        for item in degradations:
            lines.extend([f"  - level: {_yaml_ident(str(item['level']))}", f"    missing: {_yaml_ident(str(item['missing']))}", f"    effect: {_yaml_str(str(item['effect']))}"])
    else:
        lines.append("degradations: []")
    return "\n".join(lines) + "\n"


def _atomic_write_text(target: Path, content: str) -> None:
    atomic_write_text(target, content, newline="\n")


def _validate_host_profile(data: dict[str, Any], path: Path) -> dict[str, Any]:
    ver = data.get("v")
    if isinstance(ver, bool) or ver != 1:
        raise ValidationError(f"{path} 格式非法：仅支持 v=1，收到 v={ver!r}")

    raw_caps = data.get("capabilities")
    if not isinstance(raw_caps, dict):
        raise ValidationError(f"{path} 格式非法：capabilities 必须为映射对象")
    unknown_caps = set(raw_caps.keys()) - set(ALL_CAPABILITIES)
    if unknown_caps:
        raise ValidationError(f"{path} 格式非法：capabilities 包含未知编号 {sorted(unknown_caps)}")

    norm_caps: dict[str, dict[str, Any]] = {}
    for cap in ALL_CAPABILITIES:
        if cap not in raw_caps:
            norm_caps[cap] = {"supported": None, "source": "unknown"}
            continue
        entry = raw_caps[cap]
        if not isinstance(entry, dict) or (set(entry.keys()) - {"supported", "source"}) or "supported" not in entry or "source" not in entry:
            raise ValidationError(f"{path} 格式非法：capabilities.{cap} 必须为仅含 supported/source 的映射对象")
        sup, src = entry["supported"], entry["source"]
        if sup is not None and not isinstance(sup, bool):
            raise ValidationError(f"{path} 格式非法：capabilities.{cap}.supported 必须为布尔值或 null")
        if not isinstance(src, str) or src not in _VALID_CAP_SOURCES:
            raise ValidationError(f"{path} 格式非法：capabilities.{cap}.source={src!r} 非法")
        if src == "unknown" and sup is not None:
            raise ValidationError(f"{path} 格式非法：capabilities.{cap} source=unknown 时 supported 必须为 null")
        if src in {"declared", "measured"} and sup is None:
            raise ValidationError(f"{path} 格式非法：capabilities.{cap} source={src} 时 supported 不能为 null")
        norm_caps[cap] = {"supported": sup, "source": src}

    host_status = data.get("host_status")
    if not isinstance(host_status, str) or host_status not in _VALID_HOST_STATUSES:
        raise ValidationError(f"{path} 格式非法：host_status={host_status!r} 非法")
    host_eligible = data.get("host_eligible")
    if host_eligible is not {"eligible": True, "ineligible": False, "unverified": None}[host_status]:
        raise ValidationError(f"{path} 格式非法：host_status={host_status!r} 与 host_eligible={host_eligible!r} 矛盾")

    has_req_false = any(norm_caps[c]["supported"] is False for c in REQUIRED_CAPABILITIES)
    both_h4_h5_false = norm_caps["H4"]["supported"] is False and norm_caps["H5"]["supported"] is False
    all_req_true = all(norm_caps[c]["supported"] is True for c in REQUIRED_CAPABILITIES)
    h4_or_h5_true = norm_caps["H4"]["supported"] is True or norm_caps["H5"]["supported"] is True

    if host_status == "eligible" and not (all_req_true and h4_or_h5_true):
        raise ValidationError(
            f"{path} 格式非法：host_status='eligible' 与 capabilities 矛盾（必须能力需全为 true 且 H4/H5 至少一项为 true）"
        )
    if host_status == "unverified" and (has_req_false or both_h4_h5_false or (all_req_true and h4_or_h5_true)):
        raise ValidationError(f"{path} 格式非法：host_status='unverified' 与 capabilities 矛盾")
    if host_status == "ineligible" and (all_req_true and h4_or_h5_true):
        raise ValidationError(f"{path} 格式非法：host_status='ineligible' 与 capabilities 矛盾（所有必须能力与 H4/H5 均已满足）")

    rejections = data.get("rejection_reasons", [])
    if not isinstance(rejections, list) or not all(isinstance(r, str) for r in rejections):
        raise ValidationError(f"{path} 格式非法：rejection_reasons 必须为字符串列表")

    unverified_opt = data.get("unverified_optional_capabilities", [])
    if not isinstance(unverified_opt, list) or not all(isinstance(c, str) and c in OPTIONAL_CAPABILITIES for c in unverified_opt):
        raise ValidationError(f"{path} 格式非法：unverified_optional_capabilities 必须为可选能力编号列表")

    degradations = data.get("degradations", [])
    if not isinstance(degradations, list):
        raise ValidationError(f"{path} 格式非法：degradations 必须为列表")
    norm_degradations: list[dict[str, str]] = []
    for item in degradations:
        if not isinstance(item, dict) or not {"level", "missing", "effect"}.issubset(item.keys()):
            raise ValidationError(f"{path} 格式非法：degradations 条目缺少 level/missing/effect")
        if not all(isinstance(item[k], str) and item[k] for k in ("level", "missing", "effect")):
            raise ValidationError(f"{path} 格式非法：degradations 条目字段必须为非空字符串")
        norm_degradations.append({"level": item["level"], "missing": item["missing"], "effect": item["effect"]})

    return {
        **data, "v": 1, "capabilities": norm_caps,
        "host_status": host_status, "host_eligible": host_eligible,
        "rejection_reasons": list(rejections),
        "unverified_optional_capabilities": list(unverified_opt),
        "degradations": norm_degradations,
    }


def _readonly_host_yaml_path(resolved_home: str, env: Mapping[str, str] | None = None) -> Path:
    """Resolve `<loop_home>/host.yaml` without calling `tempfile.gettempdir()` (`O_CREAT` probing).

    On POSIX when simulating a Windows-style `XXN_LOOP_HOME`, mirrors `resolve_loop_storage_dir()`
    using `tempfile.tempdir` (if already cached) and standard temp-dir env/default candidates via
    read-only `stat` checks only, so persisted profiles are loaded without any write side effects.
    """
    if os.name != "nt" and is_windows_style_path(resolved_home):
        tag = hashlib.sha256(resolved_home.lower().encode("utf-8")).hexdigest()[:12]
        env_map = os.environ if env is None else env
        candidates: list[str] = []
        if tempfile.tempdir is not None:
            candidates.append(os.fspath(tempfile.tempdir))
        for key in ("TMPDIR", "TEMP", "TMP"):
            val = env_map.get(key)
            if val and val not in candidates:
                candidates.append(val)
        for default_dir in ("/tmp", "/var/tmp", "/usr/tmp"):
            if default_dir not in candidates:
                candidates.append(default_dir)
        for d in candidates:
            cand = Path(os.path.abspath(d)) / f"xxn-loop-win-sim-{tag}" / "host.yaml"
            if cand.exists():
                return cand
        for d in candidates:
            if os.path.isdir(d):
                return Path(os.path.abspath(d)) / f"xxn-loop-win-sim-{tag}" / "host.yaml"
        return Path("/tmp") / f"xxn-loop-win-sim-{tag}" / "host.yaml"
    return Path(resolved_home) / "host.yaml"


def load_host_profile(loop_home: str | Path | None = None) -> dict[str, Any] | None:
    """Read-only loader for `<loop_home>/host.yaml`. Returns None if absent; raises ValidationError if malformed."""
    if loop_home is None:
        host_yaml = _readonly_host_yaml_path(active_loop_home())
    else:
        host_yaml = _readonly_host_yaml_path(str(loop_home))
    if not host_yaml.exists():
        return None
    try:
        text = host_yaml.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValidationError(f"无法读取 {host_yaml}: {exc}") from exc
    try:
        parsed = parse_yaml_document(text, reject_duplicate_keys=True)
    except ValidationError as exc:
        raise ValidationError(f"host.yaml 解析失败（{host_yaml}）: {exc}") from exc
    return _validate_host_profile(parsed, host_yaml)


def format_doctor_text(report: Mapping[str, Any]) -> str:
    """Render a concise Chinese diagnostic summary (zero host-specific brand names)."""
    status_cn = {"eligible": "符合宿主条件（eligible）", "ineligible": "不符合宿主条件（ineligible）", "unverified": "尚未完成宿主能力核验（unverified）"}.get(str(report.get("host_status")), str(report.get("host_status")))
    lh_check = next((c for c in report.get("checks", []) if isinstance(c, dict) and c.get("name") == "loop_home"), {})
    case_cn = "是" if lh_check.get("case_sensitive") is True else ("否" if lh_check.get("case_sensitive") is False else "未知")
    wlp = report.get("windows_long_path") or {}
    wlp_cn = ("已开启" if wlp.get("enabled") is True else ("未开启" if wlp.get("enabled") is False else "未知")) if wlp.get("applicable") else "不适用（非 Windows）"

    tools = report.get("cli_tools") or {}
    tools_str = ", ".join(f"{name}={'可用' if tools.get(name) else '缺失'}" for name in _CLI_TOOL_NAMES)
    hooks = report.get("hooks") or {}
    lines: list[str] = [
        f"Loop 宿主自检：{'通过' if report.get('ok') else '失败'}",
        f"宿主资格：{status_cn}",
        f"系统与外壳：os={report.get('os')} | default_shell={report.get('default_shell')} | platform={report.get('platform')}",
        f"Loop 根目录：{report.get('loop_home') or '(非法)'}（大小写敏感：{case_cn}）",
        f"Windows 长路径：{wlp_cn}（扩展路径 helper={'正常' if wlp.get('helper_ok') else '异常'}）",
        f"命令行工具：{tools_str}",
        f"守门 Hook 脚本：{'已就绪' if hooks.get('scripts_ready') else '缺失'}（POSIX: {hooks.get('posix_script')} | PowerShell: {hooks.get('powershell_script')}）",
        "宿主能力（H1–H9）：",
    ]
    caps = report.get("capabilities") or {}
    src_cn = {"measured": "实测", "declared": "声明", "unknown": "未知"}
    for cap in ALL_CAPABILITIES:
        entry = caps.get(cap) or {"supported": None, "source": "unknown"}
        sup = entry.get("supported")
        sup_cn = "支持" if sup is True else ("不支持" if sup is False else "未确认")
        level_tag = "必须" if cap in REQUIRED_CAPABILITIES else "最好有"
        lines.append(f"  - {cap} [{level_tag}] {CAPABILITY_LABELS[cap]}：{sup_cn}（来源：{src_cn.get(str(entry.get('source')), str(entry.get('source')))}）")

    rejections = list(report.get("rejection_reasons") or [])
    if rejections:
        lines.extend(["不可用原因：", *(f"  - {r}" for r in rejections)])
    degradations = list(report.get("degradations") or [])
    lines.extend(["生效降级：", *(f"  - 降级 {d['level']}（缺 {d['missing']}）：{d['effect']}" for d in degradations)] if degradations else ["生效降级：无"])
    unverified_opt = list(report.get("unverified_optional_capabilities") or [])
    if unverified_opt:
        lines.append(f"未确认可选能力：{', '.join(unverified_opt)}")

    yaml_state = "已原子写入" if report.get("host_yaml_written") else "只读未写入"
    lines.append(f"host.yaml：{yaml_state}（{report.get('host_yaml_path') or '(不可用)'}）")
    lines.append(f"全局规则隔离：{report.get('rule_isolation') or GENERIC_RULE_ISOLATION_GUIDANCE}")

    failed_checks = [c for c in report.get("checks", []) if isinstance(c, dict) and not c.get("ok")]
    if failed_checks:
        lines.extend(["基础环境异常项：", *(f"  - {c.get('name')}: {c.get('error', '检查未通过')}" for c in failed_checks)])
    host_yaml_path = report.get("host_yaml_path")
    profiled = bool(report.get("host_yaml_written")) or bool(host_yaml_path and Path(str(host_yaml_path)).is_file())
    lines.extend(machine_next_step_lines(bool(report.get("ok")), profiled))
    return "\n".join(lines)


def run_doctor(
    *, config_path: str | Path = ".loop-config.json", config_explicit: bool = False,
    capabilities_file: str | Path | None = None,
    cap_overrides: Sequence[str] = (), strict_host: bool = False, write_host_yaml: bool = False,
    tool_probe: Callable[[str], str | bool | None] | None = None, cwd: str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run full 5.4 host & environment diagnostics. Read-only unless `write_host_yaml=True`."""
    env_map = os.environ if env is None else env
    eff_cwd = os.getcwd() if cwd is None else cwd
    if write_host_yaml:
        check_write_host_yaml_permission(cwd=eff_cwd, env=env_map)

    checks: list[dict[str, Any]] = []
    env_ok = True
    raw_env_home = env_map.get("XXN_LOOP_HOME")
    resolved_home: str | None = None
    storage_dir: Path | None = None
    host_yaml_target: Path | None = None
    case_normalized = False
    case_sensitive: bool | None = None
    try:
        resolved_home = active_loop_home()
        if write_host_yaml:
            storage_dir = resolve_loop_storage_dir()
            host_yaml_target = storage_dir / "host.yaml"
        else:
            host_yaml_target = _readonly_host_yaml_path(resolved_home, env=env_map)
            storage_dir = host_yaml_target.parent
        if raw_env_home and os.name != "nt" and not is_windows_style_path(raw_env_home):
            raw_real = os.path.realpath(os.path.expanduser(raw_env_home)).rstrip("/")
            case_normalized = raw_real != resolved_home
        if not (os.name != "nt" and is_windows_style_path(resolved_home)):
            case_sensitive = probe_dir_case_sensitive(Path(resolved_home))
        checks.append({
            "name": "loop_home", "ok": True, "raw": raw_env_home, "resolved": resolved_home,
            "case_normalized": case_normalized, "case_sensitive": case_sensitive,
        })
    except ValueError as exc:
        env_ok = False
        checks.append({"name": "loop_home", "ok": False, "error": str(exc)})

    ctx = parse_loop_workdir(eff_cwd)
    checks.append({"name": "cwd", "ok": True, "cwd": eff_cwd, "role": ctx.role if ctx else None, "unit_id": ctx.unit_id if ctx else None, "attempt": ctx.attempt if ctx else None})

    cfg_path = Path(config_path)
    local_home = None if (resolved_home is None or (os.name != "nt" and is_windows_style_path(resolved_home))) else Path(resolved_home)
    active_cfg_path: Path | None = cfg_path if cfg_path.exists() else None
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
            parse_session_limit(cfg, "max_mainline_sessions")
            parse_session_limit(cfg, "max_follow_sessions")
            extract_legacy_json_preferences(
                cfg,
                explicit=(config_explicit if active_cfg_path == cfg_path else False),
                source_label=str(active_cfg_path),
            )
            checks.append({"name": "config", "ok": True, "path": str(active_cfg_path), "owner": cfg.get("owner"), "repos": cfg.get("repos", []), "models_configured": bool(cfg.get("models")), "max_mainline_sessions": cfg.get("max_mainline_sessions"), "max_follow_sessions": cfg.get("max_follow_sessions")})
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
    methods_ok = bool(methods["common_text"])
    env_ok = env_ok and methods_ok
    checks.append({"name": "methods", "ok": methods_ok, "common_source": methods["common_source"], "common_path": methods["common_path"]})

    sample_long = to_windows_extended_path(_SAMPLE_WIN_LONG_PATH)
    helper_ok = sample_long.startswith("\\\\?\\")
    env_ok = env_ok and helper_ok
    checks.append({"name": "windows_long_path_helper", "ok": helper_ok, "sample": sample_long})

    windows_long_path = {"applicable": os.name == "nt", "enabled": probe_windows_long_paths_enabled(), "helper_ok": helper_ok}
    cli_tools = probe_cli_tools(tool_probe=tool_probe)
    raw_hooks = hook_script_paths()
    hooks = {"posix_script": raw_hooks["posix"], "powershell_script": raw_hooks["powershell"], "scripts_ready": bool(raw_hooks["posix_exists"] and raw_hooks["powershell_exists"])}

    declared: dict[str, bool | None] = {}
    if host_yaml_target is not None and host_yaml_target.exists():
        existing_profile = load_host_profile(storage_dir)
        assert existing_profile is not None
        for cap, entry in existing_profile["capabilities"].items():
            if entry.get("source") == "declared" and isinstance(entry.get("supported"), bool):
                declared[cap] = entry["supported"]
    if capabilities_file is not None:
        declared.update(load_capabilities_file(capabilities_file))
    for raw_spec in cap_overrides:
        cap_key, cap_val = parse_cap_override(raw_spec)
        declared[cap_key] = cap_val

    eval_result = evaluate_host_capabilities(declared, cli_tools, strict_host=strict_host)
    checked_at = now_iso()
    os_name = detect_os_name()
    default_shell = detect_default_shell()

    host_yaml_written = False
    if write_host_yaml:
        assert storage_dir is not None and host_yaml_target is not None and resolved_home is not None
        storage_dir.mkdir(parents=True, exist_ok=True)
        if case_sensitive is None and not (os.name != "nt" and is_windows_style_path(resolved_home)):
            case_sensitive = probe_dir_case_sensitive(storage_dir)
            checks[0]["case_sensitive"] = case_sensitive
        profile = {
            "v": 1, "checked_at": checked_at, "os": os_name, "default_shell": default_shell,
            "loop_home": {"raw": raw_env_home, "resolved": resolved_home, "case_normalized": case_normalized, "case_sensitive": case_sensitive},
            "windows_long_path": windows_long_path, "cli_tools": cli_tools, "hooks": hooks, **eval_result,
        }
        _atomic_write_text(host_yaml_target, dump_host_yaml(profile))
        host_yaml_written = True

    ok_all = env_ok and eval_result["host_status"] != "ineligible"
    report: dict[str, Any] = {
        "ok": ok_all, "platform": sys.platform, "os": os_name, "default_shell": default_shell,
        "checked_at": checked_at, "loop_home": resolved_home, "raw_loop_home": raw_env_home,
        "windows_long_path": windows_long_path, "cli_tools": cli_tools, "hooks": hooks, **eval_result,
        "host_yaml_path": str(host_yaml_target) if host_yaml_target is not None else None,
        "host_yaml_written": host_yaml_written,
        "rule_isolation": GENERIC_RULE_ISOLATION_GUIDANCE,
        "checks": checks,
    }
    return (0 if ok_all else 1), report


def cmd_doctor(args: argparse.Namespace) -> int:
    """5.4 `loop doctor` CLI handler (read-only by default; atomic `<loop_home>/host.yaml` with `--write-host-yaml`)."""
    env_cfg = (os.environ.get("LOOP_CONFIG") or "").strip()
    explicit_flag = bool(getattr(args, "_config_explicit", False))
    config_explicit = explicit_flag or bool(env_cfg)
    cfg_arg = getattr(args, "config", ".loop-config.json") if (explicit_flag or not env_cfg) else env_cfg
    rc, report = run_doctor(
        config_path=cfg_arg,
        config_explicit=config_explicit,
        capabilities_file=getattr(args, "capabilities", None),
        cap_overrides=list(getattr(args, "cap", None) or []),
        strict_host=bool(getattr(args, "strict_host", False)),
        write_host_yaml=bool(getattr(args, "write_host_yaml", False)),
    )
    fmt = "json" if getattr(args, "json_flag", False) else (getattr(args, "format", "json") or "json")
    print(format_doctor_text(report) if fmt == "text" else json.dumps(report, ensure_ascii=False, indent=2))
    return rc
