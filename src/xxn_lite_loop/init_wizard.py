from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse, urlunparse

from .repo_dot_loop import resolve_repo_dot_loop_file
from .doctor import run_doctor
from .forge import ForgeError
from .forge_factory import (
    _default_host_for, _normalize_host_key, _normalize_real_forge_kind, _repo_config_map, _repo_names,
    _scope_env_for_host,
)
from .forge_github import GitHubForge
from .forge_gitlab import GitLabForge
from .forge_http import CliHttpClient, _is_ghe_cloud_host, validate_repo_slug
from .forge_merge import normalize_merge_method
from .forge_remote import RealForgeKind, RemoteRepoInfo, _infer_forge_from_host, parse_git_remote_url as _parse_remote_url
from .hook_assets import sync_guard_hooks
from .init_merge import (
    _lookup_repo_entry,
    _merge_loop_config,
    build_confirm_argv,
    compute_needs_answers,
    compute_registration_summary,
    existing_targets,
    extract_known_repo_state,
    format_argv_for_platform,
)
from .onboarding import (
    REGISTRATION_LABELS,
    VERIFY_BEGIN as _VERIFY_BEGIN,
    VERIFY_END as _VERIFY_END,
    classify_repo_registration,
    detect_ci_files,
    read_verify_hint,
)
from .paths import (
    active_loop_home,
    is_windows_style_path,
)
from .schema import ValidationError
from .session_context import require_partner_or_outside_session
from .write_log import file_lock

__all__ = [
    "cmd_init",
    "parse_git_remote_url",
    "run_init",
    "sanitize_remote_url",
    "scan_repo_context",
]

_ROLE_SUBDIRS: tuple[str, ...] = ("搭档", "调度", "巡检")
_ANSWER_LABELS: Mapping[str, str] = {
    "owner": "请先登录目标平台 CLI，或传 --owner=<账号> 指定该仓库的登录账号",
    "mode": "单仓还是多仓（--mode single|multi）",
    "allow_no_ci": "无 CI 时是否放行合并（--allow-no-ci yes|no）",
    "allow_mainline_merge": "是否允许经确认后代合主干（--allow-mainline-merge yes|no）",
    "verify_cmd": "本地验证命令（--verify-cmd <命令>，不设置传空串）",
}


_CI_GUIDANCE = (
    "allow_no_ci 默认 false，合并要求有效 CI 结果。缺失时先等待宽限期，随后以“缺必需的 CI 结果”阻止合并，"
    "单仓直行的基线合并快速通道除外。--allow-no-ci=yes 仅在目标分支无保护和规则集、required_ci 为空且"
    "远端确实没有检查或流水线记录时放行。主干代合另需 allow_mainline_merge: true，"
    "复盘记为 allow_no_ci_without_pipeline。"
)
_PROBE_TIMEOUT = 2.0
_PROBE_ERRORS = (ForgeError, OSError, subprocess.SubprocessError, ValueError)


def _remote_ci_advice(client: CliHttpClient, repo: str) -> dict[str, Any] | None:
    def read(endpoint: str) -> Any:
        try:
            return client.get_json(endpoint)
        except _PROBE_ERRORS:
            return None

    reasons = []
    if client.platform == "github":
        prefix = f"repos/{repo}/actions"
        permissions = read(f"{prefix}/permissions")
        if isinstance(permissions, Mapping) and permissions.get("enabled") is False:
            reasons.append("远端已禁用 Actions")
        runs = read(f"{prefix}/runs?per_page=1")
        if isinstance(runs, Mapping) and (runs.get("total_count") == 0 or runs.get("workflow_runs") == []):
            reasons.append("未发现近期工作流运行记录")
        host = _normalize_host_key(client.host)
        if host != "github.com" and not _is_ghe_cloud_host(host):
            result = read(f"{prefix}/runners?per_page=1")
            if isinstance(result, Mapping):
                runners = result.get("runners")
                if result.get("total_count") == 0 or runners == []:
                    reasons.append("未发现已登记的执行器")
                elif (result.get("total_count") == 1 and isinstance(runners, list) and len(runners) == 1
                      and isinstance(runners[0], Mapping) and runners[0].get("status") == "offline"):
                    reasons.append("唯一的执行器离线")
    else:
        prefix = f"projects/{quote(repo, safe='')}"
        if read(f"{prefix}/pipelines?per_page=1") == []:
            reasons.append("未发现近期流水线")
        runners = read(f"{prefix}/runners")
        if isinstance(runners, list) and all(
            isinstance(r, Mapping) and (r.get("paused") or r.get("active") is False or r.get("online") is False
                                       or r.get("status") in ("offline", "stale", "never_contacted"))
            for r in runners
        ):
            reasons.append("未发现可用执行器")
    return {"reasons": reasons, "guidance": _CI_GUIDANCE} if reasons else None


def _probe_target(
    *, forge: RealForgeKind, host: str, scheme: str, repo: str, multi_gitlab_hosts: bool,
    detect_owner: bool, has_ci: bool,
) -> tuple[str | None, dict[str, Any] | None]:
    env = _scope_env_for_host(None, kind=forge, host=host, multi_gitlab_hosts=multi_gitlab_hosts)
    try:
        token = CliHttpClient.resolve_pinned_token(forge, host, env=env, timeout=_PROBE_TIMEOUT)
        if not token:
            return None, None
        adapter = (GitHubForge if forge == "github" else GitLabForge)(
            host=host, scheme=scheme, pinned_token=token, base_env=env, timeout=_PROBE_TIMEOUT,
        )
    except _PROBE_ERRORS:
        return None, None
    detected = None
    if detect_owner:
        try:
            detected = adapter.authenticated_user()
        except _PROBE_ERRORS:
            pass
    return detected, _remote_ci_advice(adapter._client, repo) if has_ci else None


def sanitize_remote_url(raw_url: str | None) -> str | None:
    """Strip any embedded userinfo, query parameters, and fragments from a git remote URL."""
    if not raw_url:
        return None
    text = raw_url.strip()
    if not text:
        return None
    if "://" in text:
        parsed = urlparse(text)
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
        return urlunparse((parsed.scheme, netloc, parsed.path, "", "", ""))
    if "@" in text and ":" in text:
        return text.rsplit("@", 1)[-1]
    return text


def parse_git_remote_url(raw_url: str) -> dict[str, str | None] | None:
    """Keep origin coordinates for onboarding and strip SSH ports from HTTP hosts."""
    info = _parse_remote_url(raw_url, require_repo=False)
    if info is None:
        return None
    host = info.host
    stripped = raw_url.strip()
    if stripped.lower().startswith("ssh://"):
        parsed = urlparse(stripped)
        if parsed.hostname:
            host = parsed.hostname
    return {
        "forge": info.forge,
        "host": host,
        "scheme": info.scheme,
        "repo": info.repo,
    }


def _run_git(repo_dir: Path, args: Sequence[str]) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def scan_repo_context(repo_dir: Path) -> dict[str, Any]:
    """Inspect a local directory for git origin remote, default branch, and CI workflow files."""
    resolved = repo_dir.resolve()
    top = _run_git(resolved, ["rev-parse", "--show-toplevel"])
    if not top:
        return {
            "is_git_repo": False,
            "repo_root": str(resolved),
            "origin_url": None,
            "forge": None,
            "host": None,
            "scheme": "https",
            "repo": None,
            "default_branch": None,
            "ci_files": [],
            "has_ci": False,
        }

    root = Path(top).resolve()
    origin_raw = _run_git(root, ["remote", "get-url", "origin"])
    parsed = parse_git_remote_url(origin_raw) if origin_raw else None

    default_branch = None
    sym = _run_git(root, ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"])
    if sym:
        default_branch = sym.removeprefix("origin/")
    if not default_branch:
        default_branch = _run_git(root, ["branch", "--show-current"]) or "main"

    ci_files = detect_ci_files(root)

    return {
        "is_git_repo": True,
        "repo_root": str(root),
        "origin_url": sanitize_remote_url(origin_raw),
        "forge": parsed["forge"] if parsed else None,
        "host": parsed["host"] if parsed else None,
        "scheme": parsed["scheme"] if parsed else "https",
        "repo": parsed["repo"] if parsed else None,
        "default_branch": default_branch,
        "ci_files": ci_files,
        "has_ci": bool(ci_files),
    }


def _write_text_atomically_if_changed(path: Path, text: str) -> bool:
    if path.is_file():
        try:
            if path.read_text(encoding="utf-8") == text:
                return False
        except OSError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return True


def _upsert_verify_hint(hints_path: Path, verify_cmd: str) -> bool:
    block = f"{_VERIFY_BEGIN}\n- 本地验证命令：`{verify_cmd}`\n{_VERIFY_END}"
    existing = hints_path.read_text(encoding="utf-8") if hints_path.is_file() else ""
    pattern = re.compile(rf"{re.escape(_VERIFY_BEGIN)}.*?{re.escape(_VERIFY_END)}", re.DOTALL)
    if pattern.search(existing):
        updated = pattern.sub(lambda _m: block, existing, count=1)
    elif existing.strip():
        updated = existing.rstrip() + "\n\n" + block + "\n"
    else:
        updated = "# 仓库提示词（hints.md）\n\n" + block + "\n"
    return _write_text_atomically_if_changed(hints_path, updated)


def _load_existing_config(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValidationError(f"配置文件 {path} 根节点必须是 JSON 对象")
    return loaded


def _parse_yes_no(raw: str, *, default: bool) -> bool:
    val = raw.strip().lower()
    if not val:
        return default
    if val in {"y", "yes", "true", "1", "是", "开"}:
        return True
    if val in {"n", "no", "false", "0", "否", "关"}:
        return False
    raise ValidationError(f"无法识别的布尔回答: {raw!r}（请使用 yes / no）")


def _prompt_onboarding(
    scan: Mapping[str, Any],
    *,
    mode: str | None,
    extra_repos: Sequence[str],
    allow_no_ci: str | None,
    verify_cmd: str | None,
    allow_mainline_merge: bool | None,
    merge_method: str | None,
    known: Mapping[str, Any],
    input_fn: Callable[[str], str],
    out_stream: Any,
) -> tuple[str, list[str], bool, bool, bool | None, str | None, str]:
    known_allow_no_ci = known["allow_no_ci"]
    known_verify_cmd = known["verify_cmd"]
    resolved_mode = mode
    resolved_extras = [r.strip() for r in extra_repos if r.strip()]
    if resolved_mode is None:
        ans1 = input_fn("本需求仓库是单仓还是多仓？[single/multi，默认 single]: ").strip().lower()
        resolved_mode = "multi" if ans1 in {"multi", "m", "多仓"} else "single"
        if resolved_mode == "multi" and not resolved_extras:
            raw_extras = input_fn("    请输入附加参与仓库（逗号分隔 owner/repo，可留空稍后补充）: ").strip()
            resolved_extras = [s.strip() for s in raw_extras.split(",") if s.strip()]

    if allow_no_ci is None:
        ci_note = (
            f"检测到 CI 文件：{', '.join(scan['ci_files'])}"
            if scan["has_ci"]
            else "未检测到 CI 配置文件"
        )
        print(f"{ci_note}。", file=out_stream)
        if scan["has_ci"]:
            resolved_allow_no_ci = False
            allow_explicit = False
        else:
            default_allow = bool(known_allow_no_ci) if known_allow_no_ci is not None else False
            prompt_hint = "[Y/n]" if default_allow else "[y/N]"
            ans2 = input_fn(f"    无 CI 仓库是否明确开启 allow_no_ci: true？（仅无保护且无必需检查时生效，主干代合另需 allow_mainline_merge: true）{prompt_hint}: ")
            resolved_allow_no_ci = _parse_yes_no(ans2, default=default_allow)
            allow_explicit = True
    else:
        resolved_allow_no_ci = _parse_yes_no(allow_no_ci, default=False)
        allow_explicit = True

    if allow_mainline_merge is None:
        current = bool(known["allow_mainline_merge"])
        hint = "[Y/n]" if current else "[y/N]"
        answer = input_fn(f"允许经确认后代合主干吗？{hint}: ").strip()
        if answer:
            allow_mainline_merge = _parse_yes_no(answer, default=current)
    if merge_method is None:
        current_method = known["merge_method"] or "平台默认"
        merge_method = input_fn(f"合并方式（merge/squash/rebase，回车沿用{current_method}）: ").strip() or None

    if verify_cmd is None:
        if known_verify_cmd:
            resolved_verify = input_fn(f"本地验证命令是什么？（回车沿用：{known_verify_cmd}）: ").strip()
        else:
            resolved_verify = input_fn("本地验证命令是什么？（例如 uv run pytest 或 npm test，留空跳过写入）: ").strip()
    else:
        resolved_verify = verify_cmd.strip()

    return (resolved_mode, resolved_extras, resolved_allow_no_ci, allow_explicit,
            allow_mainline_merge, merge_method, resolved_verify)


def _partial_failure_payload(
    *,
    error: str,
    wrote_files: Sequence[str],
    loop_home: str,
    config_path: str,
) -> dict[str, Any]:
    recovery = (
        f"请先检查已写入文件 ({', '.join(wrote_files)}) 并修复异常路径或配置后，重新执行 `loop init --confirm` 或 `loop config check` 完成收敛。"
    )
    return {
        "ok": False,
        "status": "部分提交失败",
        "exit_code": 4,
        "stage": "B",
        "error": error,
        "recovery": recovery,
        "loop_home": loop_home,
        "config_path": config_path,
        "wrote_files": list(wrote_files),
    }


def _resolve_forge_and_host(
    *,
    forge_override: str | None,
    host_override: str | None,
    scan: Mapping[str, Any] | None,
    will_write_repo: bool,
) -> tuple[RealForgeKind, str]:
    raw_host = (host_override or (scan["host"] if scan else None) or "").strip()
    if forge_override:
        forge_kind = _normalize_real_forge_kind(forge_override, field_desc="--forge")
    else:
        inferred = _infer_forge_from_host(raw_host) if raw_host else (scan["forge"] if scan else None)
        if inferred is None:
            if will_write_repo and raw_host:
                raise ValidationError(
                    f"无法从主机名 {raw_host!r} 自动识别平台类型，请显式传入 --forge github 或 --forge gitlab"
                )
            forge_kind = "github"
        else:
            forge_kind = inferred
    host_name = raw_host or _default_host_for(forge_kind)
    return forge_kind, host_name


def _is_init_onboarding_ready(payload: Mapping[str, Any]) -> bool:
    reg = payload.get("registration")
    return bool(
        payload.get("ok") and payload.get("doctor_ok") and not payload.get("needs_answers")
        and (not payload.get("dry_run") or not payload.get("confirm_argv")
             or (isinstance(reg, Mapping) and reg.get("noop")))
    )


def _build_optional_init_guidance(*, loop_home: Path, doctor_report: Mapping[str, Any]) -> list[dict[str, Any]]:
    has_prefs = (loop_home / "preferences.yaml").is_file()
    ready = (doctor_report.get("zero_token_patrol") or {}).get("mode") == "zero_token_ready"
    return [
        {
            "id": "personal_preferences", "writes": False,
            "cmd": "loop config show" if has_prefs else "loop config template --scope personal",
            "why": ("已有 preferences.yaml，可核对当前偏好。" if has_prefs else
                    "无需个人配置即可使用。要定制 12 个外环模型和 1 个可选内环子代理模型或确认节点，可将模板保存到 "
                    "<loop_home>/preferences.yaml，再运行 loop config check --json。"),
        },
        {
            "id": "zero_token_patrol", "writes": False, "cmd": "loop doctor --format text",
            "why": ("0-token 巡检预筛已就绪，无变化时静默跳过。" if ready else
                    "按 patrol.interval_minutes 常规巡检。可配置 XXN_LOOP_HOST_SESSIONS 和 "
                    "XXN_LOOP_PATROL_PRESCREEN_CMD 启用 0-token 预筛，无变化时静默跳过。详见 loop patrol --help。"),
        },
        {
            "id": "guard_hook", "writes": False, "cmd": "loop guard --print-hook-paths",
            "why": "查看守门脚本路径，按需挂载到宿主的命令执行前检查。",
        },
    ]


def run_init(
    *,
    repo_dir: Path | None = None,
    env_only: bool = False,
    repo_override: str | None = None,
    forge_override: str | None = None,
    host_override: str | None = None,
    owner_override: str | None = None,
    mode: str | None = None,
    extra_repos: Sequence[str] = (),
    allow_no_ci: str | None = None,
    allow_mainline_merge: str | None = None,
    merge_method: str | None = None,
    verify_cmd: str | None = None,
    confirm: bool = False,
    dry_run: bool = False,
    config_path: str | Path | None = None,
    config_explicit: bool = False,
    interactive: bool | None = None,
    input_fn: Callable[[str], str] = input,
    out_stream: Any = None,
    cwd: str | Path | None = None,
) -> tuple[int, dict[str, Any]]:
    stream = sys.stderr if out_stream is None else out_stream
    resolved_home = active_loop_home()
    if os.name != "nt" and is_windows_style_path(resolved_home):
        raise ValidationError(f"当前平台不支持直接写入 Windows 风格 Loop 目录: {resolved_home!r}")
    home_path = Path(resolved_home)
    target_cfg_path = Path(config_path) if (config_explicit and config_path is not None) else (home_path / ".loop-config.json")

    is_tty = sys.stdin.isatty() if interactive is None else interactive
    target_repo_dir = Path(repo_dir).resolve() if repo_dir is not None else Path.cwd().resolve()
    scan = None if env_only else scan_repo_context(target_repo_dir)
    origin_remote = (
        RemoteRepoInfo(forge=scan["forge"], host=scan["host"], scheme=scan["scheme"], repo=scan["repo"])
        if scan and scan["repo"] else None
    )

    repo_slug = (repo_override or (scan["repo"] if scan else None) or "").strip() or None
    will_write_repo = bool((not env_only) and repo_slug)
    forge_kind, host_name = _resolve_forge_and_host(
        forge_override=forge_override,
        host_override=host_override,
        scan=scan,
        will_write_repo=will_write_repo,
    )
    scheme = (scan["scheme"] if scan else "https") or "https"
    explicit_owner = owner_override.strip() if isinstance(owner_override, str) and owner_override.strip() else None

    if will_write_repo and repo_slug:
        validate_repo_slug(forge_kind, repo_slug)
    mainline_opt = _parse_yes_no(allow_mainline_merge, default=False) if allow_mainline_merge is not None else None

    resolved_extras = [r.strip() for r in extra_repos if r.strip()]
    if mode == "single" and resolved_extras:
        raise ValidationError("`--extra-repo` 需要 `--mode multi`，不能与 `--mode single` 同时使用")
    resolved_mode = mode if mode is not None else ("multi" if resolved_extras else "single")

    repo_root_str = scan["repo_root"] if (scan and scan["is_git_repo"]) else None
    known_verify_cmd = (
        read_verify_hint(resolve_repo_dot_loop_file(repo_root_str, "hints.md", loop_home=home_path))
        if (not env_only and repo_root_str is not None)
        else None
    )
    existing_cfg = _load_existing_config(target_cfg_path)
    initial_status = (
        classify_repo_registration(
            repo_slug,
            repo_dir=repo_root_str,
            registered_repos=_repo_names(existing_cfg),
            repos_config=_repo_config_map(existing_cfg),
        )
        if (will_write_repo and repo_slug is not None)
        else "not_applicable"
    )
    initial_known = extract_known_repo_state(
        existing_cfg, repo=repo_slug, status=initial_status, known_verify_cmd=known_verify_cmd
    )
    has_ci = bool(scan and scan.get("has_ci"))
    detect_owner = False
    detected_owner = None
    remote_ci = None
    if will_write_repo and repo_slug:
        _, prior = existing_targets(existing_cfg, repo=repo_slug, forge=forge_kind, origin_remote=origin_remote)
        main = next(iter(prior.values()), None)
        is_cross_target = main is not None and (
            main.forge != forge_kind or _normalize_host_key(main.host) != _normalize_host_key(host_name)
        )
        entry = _lookup_repo_entry(_repo_config_map(existing_cfg), repo_slug) or {}
        detect_owner = is_cross_target and not explicit_owner and not entry.get("owner")
        if detect_owner or has_ci:
            gitlab_hosts = {_normalize_host_key(t.host) for t in prior.values() if t.forge == "gitlab"}
            detected_owner, remote_ci = _probe_target(
                forge=forge_kind, host=host_name, scheme=scheme, repo=repo_slug,
                multi_gitlab_hosts=bool(gitlab_hosts - {_normalize_host_key(host_name)}),
                detect_owner=detect_owner, has_ci=has_ci,
            )
            explicit_owner = explicit_owner or detected_owner

    initial_needs = compute_needs_answers(
        will_write_repo=will_write_repo,
        status=initial_status,
        has_ci=has_ci, needs_owner=detect_owner and not explicit_owner,
        mode=mode,
        extra_repos=resolved_extras,
        allow_no_ci=allow_no_ci,
        verify_cmd=verify_cmd,
        known=initial_known,
        allow_mainline_merge=allow_mainline_merge,
    )

    allow_no_ci_opt: bool | None = _parse_yes_no(allow_no_ci, default=False) if allow_no_ci is not None else None
    allow_no_ci_explicit = allow_no_ci is not None
    resolved_verify = verify_cmd.strip() if verify_cmd is not None else ""

    prompt = (will_write_repo and scan and scan["is_git_repo"] and is_tty
              and not dry_run and not (confirm and not initial_needs))
    if prompt:
        if detect_owner:
            hint = f"回车使用探测到的 {detected_owner}" if detected_owner else _ANSWER_LABELS["owner"]
            explicit_owner = input_fn(f"{host_name} 的登录账号（{hint}）: ").strip() or detected_owner
        if remote_ci:
            print("，".join(remote_ci["reasons"]) + "。" + _CI_GUIDANCE, file=stream)
        elif not has_ci and allow_no_ci is None:
            print(_CI_GUIDANCE, file=stream)
        (resolved_mode, resolved_extras, allow_no_ci_opt, allow_no_ci_explicit,
         mainline_opt, merge_method, resolved_verify) = _prompt_onboarding(
            scan,
            mode=(resolved_mode if (mode is not None or resolved_extras) else None),
            extra_repos=resolved_extras,
            allow_no_ci=allow_no_ci,
            verify_cmd=verify_cmd,
            allow_mainline_merge=mainline_opt,
            merge_method=merge_method,
            known=initial_known,
            input_fn=input_fn,
            out_stream=stream,
        )

    normalized_merge_method = (
        normalize_merge_method(merge_method, platform=forge_kind, field_desc="--merge-method")
        if merge_method is not None else None
    )
    effective_mainline = mainline_opt if mainline_opt is not None else bool(initial_known["allow_mainline_merge"])
    effective_method = normalized_merge_method or initial_known["merge_method"]
    for extra in resolved_extras:
        validate_repo_slug(forge_kind, extra)

    effective_allow_no_ci = (
        allow_no_ci_opt
        if allow_no_ci_opt is not None
        else (initial_known["allow_no_ci"] if initial_known["allow_no_ci"] is not None else False)
    )
    if prompt and not confirm:
        owner_summary = explicit_owner or ("未配置，写入将被阻止" if detect_owner else "沿用配置")
        print(
            f"即将接入仓库 {repo_slug}（模式={resolved_mode}, forge={forge_kind}, host={host_name}, "
            f"owner={owner_summary}, allow_no_ci={effective_allow_no_ci}, allow_mainline_merge={effective_mainline}, "
            f"merge_method={effective_method or '平台默认'}, 目标配置={target_cfg_path}）",
            file=stream,
        )
        confirm = _parse_yes_no(input_fn("确认写入以上配置？[y/N]: "), default=False)

    hints_target = (
        (Path(scan["repo_root"]) / ".xxn-loop" / "hints.md")
        if (will_write_repo and scan and scan["is_git_repo"] and resolved_verify)
        else None
    )

    def _build_planned(current_cfg: Mapping[str, Any]) -> dict[str, Any] | None:
        if not (will_write_repo and repo_slug is not None):
            return None
        return _merge_loop_config(
            current_cfg,
            repo=repo_slug,
            extra_repos=resolved_extras if resolved_mode == "multi" else (),
            forge=forge_kind,
            host=host_name,
            scheme=scheme,
            explicit_owner=explicit_owner,
            allow_no_ci=allow_no_ci_opt,
            allow_no_ci_explicit=allow_no_ci_explicit,
            allow_mainline_merge=mainline_opt,
            merge_method=normalized_merge_method,
            repo_root=repo_root_str,
            origin_remote=origin_remote,
        )

    def _build_onboarding_meta(
        current_cfg: Mapping[str, Any], planned_cfg: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        if env_only or not will_write_repo or repo_slug is None or planned_cfg is None:
            return {
                "registration": None,
                "known": initial_known,
                "needs_answers": [],
                "confirm_argv": build_confirm_argv(
                    env_only=env_only, will_write_repo=False, needs_answers=[],
                    config_path=target_cfg_path if config_explicit else None,
                    repo_dir=str(target_repo_dir), status="not_applicable", repos_before=[],
                    repo_override=repo_override, forge_override=forge_override,
                    host_override=host_override, owner_override=explicit_owner,
                    mode=mode, resolved_mode=resolved_mode, resolved_extras=resolved_extras,
                    allow_no_ci_arg=allow_no_ci, effective_allow_no_ci=effective_allow_no_ci,
                    merge_method_arg=normalized_merge_method,
                    verify_cmd_arg=verify_cmd, resolved_verify=resolved_verify,
                    known=initial_known,
                ),
            }
        reg = compute_registration_summary(
            current_cfg, planned_cfg, repo=repo_slug, repo_root=repo_root_str,
            known_verify_cmd=known_verify_cmd, hints_verify_cmd=(resolved_verify if hints_target else None),
        )
        known_now = extract_known_repo_state(
            current_cfg, repo=repo_slug, status=reg["status"], known_verify_cmd=known_verify_cmd
        )
        needs = compute_needs_answers(
            will_write_repo=True, status=reg["status"], has_ci=has_ci,
            needs_owner=detect_owner and not explicit_owner,
            mode=mode, extra_repos=resolved_extras, allow_no_ci=allow_no_ci, verify_cmd=verify_cmd,
            known=known_now, allow_mainline_merge=allow_mainline_merge,
        )
        confirm_cmd = build_confirm_argv(
            env_only=False, will_write_repo=True, needs_answers=needs,
            config_path=target_cfg_path if config_explicit else None,
            repo_dir=(repo_root_str or str(target_repo_dir)), status=reg["status"],
            repos_before=reg["repos_before"], repo_override=repo_override,
            forge_override=forge_override, host_override=host_override, owner_override=explicit_owner,
            mode=mode, resolved_mode=resolved_mode, resolved_extras=resolved_extras,
            allow_no_ci_arg=allow_no_ci, effective_allow_no_ci=effective_allow_no_ci,
            merge_method_arg=normalized_merge_method, allow_mainline_merge=mainline_opt,
            verify_cmd_arg=verify_cmd, resolved_verify=resolved_verify, known=known_now,
        )
        return {
            "registration": reg, "known": known_now, "needs_answers": needs, "confirm_argv": confirm_cmd,
            "detected_owner": detected_owner, "remote_ci": remote_ci,
            "owner_hint": _ANSWER_LABELS["owner"] if "owner" in needs else None,
            "ci_guidance": _CI_GUIDANCE if not has_ci and "allow_no_ci" in needs else None,
        }

    def _success(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        payload["optional_guidance"] = (
            _build_optional_init_guidance(loop_home=home_path, doctor_report=payload["doctor"])
            if _is_init_onboarding_ready(payload) else []
        )
        return 0, payload

    if dry_run:
        preview_cfg = _build_planned(existing_cfg)
        meta = _build_onboarding_meta(existing_cfg, preview_cfg)
        doc_rc, doc_report = run_doctor(config_path=target_cfg_path, config_explicit=config_explicit)
        return _success({
            "ok": True,
            "dry_run": True,
            "confirmed": bool(confirm),
            "loop_home": str(home_path),
            "config_path": str(target_cfg_path),
            "scan": scan,
            "answers": {
                "mode": resolved_mode,
                "extra_repos": resolved_extras if resolved_mode == "multi" else [],
                "allow_no_ci": effective_allow_no_ci,
                "allow_mainline_merge": effective_mainline,
                "merge_method": effective_method,
                "verify_cmd": resolved_verify,
            },
            "planned_config": preview_cfg,
            "hints_target": str(hints_target) if hints_target else None,
            **meta,
            "doctor_ok": doc_rc == 0,
            "doctor": doc_report,
            "wrote_files": [],
        })

    if not confirm:
        preview_cfg = _build_planned(existing_cfg)
        meta = _build_onboarding_meta(existing_cfg, preview_cfg)
        doc_rc, doc_report = run_doctor(config_path=target_cfg_path, config_explicit=config_explicit)
        return 1, {
            "ok": False,
            "optional_guidance": [],
            "dry_run": False,
            "confirmed": False,
            "error": "未收到明确确认，已拒绝静默写入配置；交互终端请确认写入，非交互调用请显式传入 --confirm（或 --dry-run 预览）",
            "loop_home": str(home_path),
            "config_path": str(target_cfg_path),
            "scan": scan,
            "answers": {
                "mode": resolved_mode,
                "extra_repos": resolved_extras if resolved_mode == "multi" else [],
                "allow_no_ci": effective_allow_no_ci,
                "allow_mainline_merge": effective_mainline,
                "merge_method": effective_method,
                "verify_cmd": resolved_verify,
            },
            "planned_config": preview_cfg,
            **meta,
            "doctor_ok": doc_rc == 0,
            "wrote_files": [],
        }

    _check_init_write_permission(cwd=os.fspath(cwd) if cwd is not None else os.getcwd())
    preflight_planned = _build_planned(existing_cfg) if will_write_repo else None
    preflight_meta = _build_onboarding_meta(existing_cfg, preflight_planned)

    if hints_target is not None:
        dot_loop_dir = hints_target.parent
        if dot_loop_dir.exists() and not dot_loop_dir.is_dir():
            raise ValidationError(f"仓库提示目录路径不是目录，无法写入 hints.md: {dot_loop_dir}")
        if hints_target.exists() and hints_target.is_dir():
            raise ValidationError(f"提示文件路径是目录，无法写入: {hints_target}")

    pre_doc_rc, pre_doc_report = run_doctor(config_path=target_cfg_path, config_explicit=config_explicit)
    if pre_doc_rc != 0:
        failed_names = [
            f"{c.get('name')}: {c.get('error', '未通过')}"
            for c in pre_doc_report.get("checks", [])
            if isinstance(c, Mapping) and not c.get("ok")
        ]
        detail = "；".join(failed_names) or "环境体检未通过"
        return 1, {
            "ok": False,
            "optional_guidance": [],
            "dry_run": False,
            "confirmed": True,
            "error": f"写盘前环境体检未通过，已拒绝写入（零落盘）：{detail}",
            "loop_home": str(home_path),
            "config_path": str(target_cfg_path),
            "scan": scan,
            **preflight_meta,
            "doctor_ok": False,
            "doctor": pre_doc_report,
            "wrote_files": [],
        }

    wrote_files: list[str] = []
    lock_path = target_cfg_path.parent / f".{target_cfg_path.name}.lock"
    planned_config: dict[str, Any] | None = None
    locked_before_cfg: Mapping[str, Any] = existing_cfg
    try:
        if will_write_repo:
            with file_lock(lock_path, timeout_seconds=10.0):
                fresh_cfg = _load_existing_config(target_cfg_path)
                locked_before_cfg = fresh_cfg
                planned_config = _build_planned(fresh_cfg)
                if planned_config is not None:
                    rendered_json = json.dumps(planned_config, ensure_ascii=False, indent=2) + "\n"
                    if _write_text_atomically_if_changed(target_cfg_path, rendered_json):
                        wrote_files.append(str(target_cfg_path))

        for written in sync_guard_hooks(home_path):
            wrote_files.append(written)
        for role_dir in _ROLE_SUBDIRS:
            (home_path / "roles" / role_dir).mkdir(parents=True, exist_ok=True)

        if hints_target is not None and resolved_verify:
            if _upsert_verify_hint(hints_target, resolved_verify):
                wrote_files.append(str(hints_target))

        doc_rc, doc_report = run_doctor(config_path=target_cfg_path, config_explicit=config_explicit)
    except TimeoutError as exc:
        if wrote_files:
            return 4, _partial_failure_payload(
                error=str(exc),
                wrote_files=wrote_files,
                loop_home=str(home_path),
                config_path=str(target_cfg_path),
            )
        return 3, {
            "ok": False,
            "status": "待重试",
            "exit_code": 3,
            "stage": "B",
            "error": str(exc),
            "loop_home": str(home_path),
            "config_path": str(target_cfg_path),
            "wrote_files": [],
        }
    except (OSError, ValidationError, ValueError) as exc:
        if wrote_files:
            return 4, _partial_failure_payload(
                error=str(exc),
                wrote_files=wrote_files,
                loop_home=str(home_path),
                config_path=str(target_cfg_path),
            )
        raise

    if doc_rc != 0:
        failed_names = [
            f"{c.get('name')}: {c.get('error', '未通过')}"
            for c in doc_report.get("checks", [])
            if isinstance(c, Mapping) and not c.get("ok")
        ]
        detail = "；".join(failed_names) or "写盘后环境体检未通过"
        if wrote_files:
            return 4, _partial_failure_payload(
                error=detail,
                wrote_files=wrote_files,
                loop_home=str(home_path),
                config_path=str(target_cfg_path),
            )
        return 1, {
            "ok": False,
            "optional_guidance": [],
            "dry_run": False,
            "confirmed": True,
            "error": detail,
            "loop_home": str(home_path),
            "config_path": str(target_cfg_path),
            "doctor_ok": False,
            "doctor": doc_report,
            "wrote_files": [],
        }

    final_meta = _build_onboarding_meta(locked_before_cfg, planned_config)
    final_entry = (
        _lookup_repo_entry(planned_config.get("repos_config") or {}, repo_slug)
        if (planned_config is not None and repo_slug is not None)
        else None
    )
    final_allow_no_ci = (
        final_entry.get("allow_no_ci", effective_allow_no_ci) if final_entry is not None else effective_allow_no_ci
    )
    return _success({
        "ok": True,
        "dry_run": False,
        "confirmed": True,
        "loop_home": str(home_path),
        "config_path": str(target_cfg_path),
        "scan": scan,
        "answers": {
            "mode": resolved_mode,
            "extra_repos": resolved_extras if resolved_mode == "multi" else [],
            "allow_no_ci": final_allow_no_ci,
            "allow_mainline_merge": (final_entry or {}).get("allow_mainline_merge", False),
            "merge_method": (final_entry or {}).get("merge_method"),
            "verify_cmd": resolved_verify,
        },
        "planned_config": planned_config,
        "hints_target": str(hints_target) if hints_target else None,
        **final_meta,
        "needs_answers": ["owner"] if final_meta.get("owner_hint") else [],
        "doctor_ok": True,
        "doctor": doc_report,
        "wrote_files": wrote_files,
    })


def _check_init_write_permission(
    *, cwd: str | None = None, env: Mapping[str, str] | None = None
) -> None:
    """Enforce partner-or-outside-loop-home write permission for `loop init --confirm`."""
    require_partner_or_outside_session(
        action_label="loop init 写入配置", cwd=cwd, env=env, error_cls=ValidationError
    )


def _format_init_text(payload: Mapping[str, Any]) -> str:
    if payload.get("exit_code") == 4:
        return f"Loop 初始化部分失败 (rc=4)：{payload.get('error')}\n恢复建议：{payload.get('recovery')}"
    if payload.get("exit_code") == 3:
        return f"Loop 初始化暂不可用，请重试 (rc=3)：{payload.get('error')}"
    lines: list[str] = [
        f"Loop 初始化{'预览（--dry-run）' if payload.get('dry_run') else '结果'}：{'通过' if payload.get('ok') else '未写入/待处理'}",
        f"Loop 根目录：{payload.get('loop_home')}",
        f"目标配置文件：{payload.get('config_path')}",
    ]
    scan = payload.get("scan")
    if isinstance(scan, Mapping) and scan.get("is_git_repo"):
        ci_desc = ", ".join(scan.get("ci_files") or []) or "无"
        lines.append(
            f"仓库扫描：{scan.get('repo') or '(未识别 origin)'} | 默认分支={scan.get('default_branch')} | CI={ci_desc}"
        )
    reg = payload.get("registration")
    if isinstance(reg, Mapping):
        st = str(reg.get("status") or "")
        st_cn = REGISTRATION_LABELS.get(st, st)
        if reg.get("noop"):
            lines.append(f"登记状态：{st_cn}（本次无变化）")
        else:
            changes = list(reg.get("changes") or [])
            lines.append(f"登记状态：{st_cn}（变更 {len(changes)} 项）")
            lines.extend(f"  - {item}" for item in changes)
    ans = payload.get("answers") or {}
    known = payload.get("known") or {}
    verify_disp = ans.get("verify_cmd") or known.get("verify_cmd") or "(未设置)"
    lines.append(
        f"接入确认：mode={ans.get('mode')} | allow_no_ci={ans.get('allow_no_ci')} | "
        f"allow_mainline_merge={ans.get('allow_mainline_merge')} | "
        f"merge_method={ans.get('merge_method') or '平台默认'} | verify_cmd={verify_disp}"
    )
    needs = list(payload.get("needs_answers") or [])
    if payload.get("detected_owner"):
        lines.append(f"探测到目标平台登录账号 {payload['detected_owner']}，请核对登记账号。")
    if payload.get("owner_hint"):
        lines.append("该仓库尚缺 owner，写入将被阻止。" + payload["owner_hint"])
    if remote_ci := payload.get("remote_ci"):
        lines.append("，".join(remote_ci["reasons"]) + "。" + remote_ci["guidance"])
    elif payload.get("ci_guidance"):
        lines.append(payload["ci_guidance"])
    remaining = [key for key in needs if key != "owner"]
    if remaining and payload.get("dry_run"):
        lines.append("还需回答：" + "；".join(_ANSWER_LABELS.get(k, k) for k in remaining))
    if payload.get("error"):
        lines.append(f"提示：{payload['error']}")
    wrote = payload.get("wrote_files") or []
    lines.append(f"本次写入：{', '.join(wrote) if wrote else '无（已最新或只读预览）'}")
    lines.append(f"环境体检（loop doctor）：{'通过' if payload.get('doctor_ok') else '存在异常'}")

    confirm_argv = payload.get("confirm_argv")
    if not payload.get("doctor_ok"):
        lines.append("下一步：loop doctor --format text")
    elif payload.get("optional_guidance"):
        lines.append("可选进阶（不阻塞开箱使用）：")
        lines.extend(f"  - {item['cmd']}  {item['why']}" for item in payload["optional_guidance"])
        lines.append("下一步：直接用一句话说需求；不确定时运行 loop help")
    elif payload.get("dry_run") and needs:
        lines.append("下一步：补齐上方待答项后重新运行 loop init --dry-run 预览")
    elif isinstance(confirm_argv, list) and confirm_argv:
        lines.append(f"下一步：确认无误后运行：{format_argv_for_platform(confirm_argv)}（会写入本机配置）")
    else:
        lines.append("下一步：先运行 loop init --dry-run 预览并补齐待答项")
    return "\n".join(lines)


def cmd_init(args: argparse.Namespace) -> int:
    env_cfg = (os.environ.get("LOOP_CONFIG") or "").strip()
    explicit_flag = bool(getattr(args, "_config_explicit", False))
    config_explicit = explicit_flag or bool(env_cfg)
    cfg_arg = getattr(args, "config", ".loop-config.json") if (explicit_flag or not env_cfg) else env_cfg

    rc, payload = run_init(
        repo_dir=Path(args.repo_dir) if getattr(args, "repo_dir", None) else None,
        env_only=bool(getattr(args, "env_only", False)),
        repo_override=getattr(args, "repo", None),
        forge_override=getattr(args, "init_forge", None),
        host_override=getattr(args, "host", None),
        owner_override=getattr(args, "owner", None),
        mode=getattr(args, "mode", None),
        extra_repos=list(getattr(args, "extra_repo", None) or []),
        allow_no_ci=getattr(args, "allow_no_ci", None),
        allow_mainline_merge=getattr(args, "allow_mainline_merge", None),
        merge_method=getattr(args, "merge_method", None),
        verify_cmd=getattr(args, "verify_cmd", None),
        confirm=bool(getattr(args, "confirm", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
        config_path=cfg_arg,
        config_explicit=config_explicit,
        interactive=(False if getattr(args, "json", False) else None),
    )
    if rc == 4:
        payload_json = json.dumps(payload, ensure_ascii=False)
        print(f"ERROR: {payload['error']}", file=sys.stderr)
        print(payload_json, file=sys.stderr)
        print(payload_json)
        return 4
    if rc == 3:
        print(f"ERROR: {payload['error']}", file=sys.stderr)
        if getattr(args, "json", False):
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 3
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(_format_init_text(payload))
    return rc
