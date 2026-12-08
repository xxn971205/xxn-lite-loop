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
from urllib.parse import urlparse, urlunparse

from .doctor import check_write_host_yaml_permission, run_doctor
from .forge_factory import _infer_forge_from_host, parse_git_remote_url as _parse_factory_remote_url
from .forge_http import validate_repo_slug
from .paths import active_loop_home, is_windows_style_path
from .schema import ValidationError
from .write_log import file_lock

__all__ = [
    "cmd_init",
    "parse_git_remote_url",
    "run_init",
    "sanitize_remote_url",
    "scan_repo_context",
]

_ROLE_SUBDIRS: tuple[str, ...] = ("搭档", "调度", "巡检")
_VERIFY_BEGIN = "<!-- loop-init:verify-begin -->"
_VERIFY_END = "<!-- loop-init:verify-end -->"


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
        _, rest = text.split("@", 1)
        return rest
    return text


def parse_git_remote_url(raw_url: str) -> dict[str, str | None] | None:
    """Parse HTTPS/HTTP/SSH/SCP git remote URL via forge_factory without leaking SSH ports into HTTP hosts."""
    info = _parse_factory_remote_url(raw_url)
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

    ci_files: list[str] = []
    gh_workflows = root / ".github" / "workflows"
    if gh_workflows.is_dir():
        for ext in ("*.yml", "*.yaml"):
            for item in sorted(gh_workflows.glob(ext)):
                if item.is_file():
                    ci_files.append(item.relative_to(root).as_posix())
    for rel in (".gitlab-ci.yml", ".circleci/config.yml", "Jenkinsfile"):
        if (root / rel).is_file():
            ci_files.append(rel)
    ci_files = sorted(dict.fromkeys(ci_files))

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


def _normalize_host(host: str | None) -> str:
    return (host or "").strip().lower()


def _default_host_for(forge: str) -> str:
    return "github.com" if forge == "github" else "gitlab.com"


def _effective_existing_target(
    repo_name: str,
    repos_cfg: Mapping[str, Mapping[str, Any]],
    top_forge: str,
    top_host: str,
) -> tuple[str, str]:
    rc = repos_cfg.get(repo_name, {})
    eff_forge = str(rc.get("forge") or top_forge or "").strip().lower()
    same_forge = bool(eff_forge and top_forge and eff_forge == top_forge)
    eff_host = str(rc.get("host") or (top_host if same_forge else "") or (_default_host_for(eff_forge) if eff_forge else "")).strip()
    return eff_forge, eff_host


def _merge_loop_config(
    existing: Mapping[str, Any],
    *,
    repo: str,
    extra_repos: Sequence[str],
    forge: str,
    host: str,
    scheme: str,
    explicit_owner: str | None,
    allow_no_ci: bool,
    repo_root: str | None,
) -> dict[str, Any]:
    merged: dict[str, Any] = dict(existing)
    raw_rcfg = merged.get("repos_config")
    repos_cfg: dict[str, dict[str, Any]] = (
        {str(k): dict(v) for k, v in raw_rcfg.items() if isinstance(v, Mapping)}
        if isinstance(raw_rcfg, Mapping)
        else {}
    )
    existing_repos_list = [str(r) for r in merged.get("repos", []) if isinstance(r, str) and r.strip()]
    prior_known_repos = list(dict.fromkeys([*existing_repos_list, *repos_cfg.keys()]))
    had_top_config = bool(prior_known_repos or merged.get("owner") or merged.get("forge") or merged.get("host"))

    top_forge = str(merged.get("forge") or "").strip().lower()
    top_host = str(merged.get("host") or "").strip()
    top_scheme = str(merged.get("scheme") or "").strip().lower()

    for candidate in (repo, *[r.strip() for r in extra_repos if r.strip()]):
        if candidate in prior_known_repos:
            prev_forge, prev_host = _effective_existing_target(candidate, repos_cfg, top_forge, top_host)
            if (prev_forge and prev_forge != forge) or (prev_host and _normalize_host(prev_host) != _normalize_host(host)):
                raise ValidationError(
                    f"仓库 {candidate!r} 已在配置中绑定到 {prev_forge or '(未知平台)'} ({prev_host or '(默认主机)'})，"
                    f"拒绝跨平台/跨主机覆盖为 {forge} ({host})"
                )

    merged.setdefault("forge", forge)
    merged.setdefault("host", host)
    eff_top_forge = str(merged.get("forge") or "").strip().lower()
    eff_top_host = str(merged.get("host") or "").strip()

    all_repos = list(dict.fromkeys([*prior_known_repos, repo, *[r.strip() for r in extra_repos if r.strip()]]))
    merged["repos"] = all_repos

    is_sole_main_repo = len(all_repos) == 1 and all_repos[0] == repo
    same_top_platform_host = eff_top_forge == forge and _normalize_host(eff_top_host) == _normalize_host(host)
    if explicit_owner:
        if (not had_top_config) or (not merged.get("owner") and same_top_platform_host) or (is_sole_main_repo and same_top_platform_host):
            merged["owner"] = explicit_owner

    entry = dict(repos_cfg.get(repo, {}))
    entry["forge"] = forge
    entry["host"] = host
    if scheme == "http":
        entry["scheme"] = "http"
    elif top_scheme == "http" and eff_top_forge == forge:
        entry["scheme"] = "https"
    else:
        entry.pop("scheme", None)
    if explicit_owner:
        entry["owner"] = explicit_owner
    entry["allow_no_ci"] = bool(allow_no_ci)
    if repo_root:
        entry["local_path"] = repo_root
    repos_cfg[repo] = entry

    for extra in extra_repos:
        extra_clean = extra.strip()
        if extra_clean and extra_clean not in repos_cfg:
            extra_entry: dict[str, Any] = {"forge": forge, "host": host, "allow_no_ci": False}
            if scheme == "http":
                extra_entry["scheme"] = "http"
            elif top_scheme == "http" and eff_top_forge == forge:
                extra_entry["scheme"] = "https"
            if explicit_owner:
                extra_entry["owner"] = explicit_owner
            repos_cfg[extra_clean] = extra_entry

    merged["repos_config"] = repos_cfg
    return merged


def _parse_yes_no(raw: str, *, default: bool) -> bool:
    val = raw.strip().lower()
    if not val:
        return default
    if val in {"y", "yes", "true", "1", "是", "开"}:
        return True
    if val in {"n", "no", "false", "0", "否", "关"}:
        return False
    raise ValidationError(f"无法识别的布尔回答: {raw!r}（请使用 yes / no）")


def _prompt_three_questions(
    scan: Mapping[str, Any],
    *,
    mode: str | None,
    extra_repos: Sequence[str],
    allow_no_ci: str | None,
    verify_cmd: str | None,
    input_fn: Callable[[str], str],
    out_stream: Any,
) -> tuple[str, list[str], bool, str]:
    resolved_mode = mode
    resolved_extras = [r.strip() for r in extra_repos if r.strip()]
    if resolved_mode is None:
        ans1 = input_fn("1/3 本需求仓库是单仓还是多仓？[single/multi，默认 single]: ").strip().lower()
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
        print(f"2/3 {ci_note}。", file=out_stream)
        if scan["has_ci"]:
            resolved_allow_no_ci = False
        else:
            ans2 = input_fn("    无 CI 仓库是否明确开启 allow_no_ci: true？（仅无分支保护时生效）[y/N]: ")
            resolved_allow_no_ci = _parse_yes_no(ans2, default=False)
    else:
        resolved_allow_no_ci = _parse_yes_no(allow_no_ci, default=False)

    if verify_cmd is None:
        resolved_verify = input_fn("3/3 本地验证命令是什么？（例如 uv run pytest 或 npm test，留空跳过写入）: ").strip()
    else:
        resolved_verify = verify_cmd.strip()

    return resolved_mode, resolved_extras, resolved_allow_no_ci, resolved_verify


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
) -> tuple[str, str]:
    raw_host = (host_override or (scan["host"] if scan else None) or "").strip()
    if forge_override:
        forge_kind = forge_override.strip().lower()
        if forge_kind not in {"github", "gitlab"}:
            raise ValidationError(f"--forge 仅支持 github 或 gitlab，收到: {forge_kind!r}")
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
    verify_cmd: str | None = None,
    confirm: bool = False,
    dry_run: bool = False,
    config_path: str | Path | None = None,
    config_explicit: bool = False,
    interactive: bool | None = None,
    input_fn: Callable[[str], str] = input,
    out_stream: Any = None,
) -> tuple[int, dict[str, Any]]:
    """Run local environment checkup and optional 3-question confirmed repo onboarding."""
    stream = sys.stderr if out_stream is None else out_stream
    resolved_home = active_loop_home()
    if os.name != "nt" and is_windows_style_path(resolved_home):
        raise ValidationError(f"当前平台不支持直接写入 Windows 风格 Loop 目录: {resolved_home!r}")
    home_path = Path(resolved_home)
    target_cfg_path = Path(config_path) if (config_explicit and config_path is not None) else (home_path / ".loop-config.json")

    is_tty = sys.stdin.isatty() if interactive is None else interactive
    target_repo_dir = Path(repo_dir).resolve() if repo_dir is not None else Path.cwd().resolve()
    scan = None if env_only else scan_repo_context(target_repo_dir)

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

    resolved_mode = mode or "single"
    resolved_extras = [r.strip() for r in extra_repos if r.strip()]
    resolved_allow_no_ci = _parse_yes_no(allow_no_ci, default=False) if allow_no_ci is not None else False
    resolved_verify = verify_cmd.strip() if verify_cmd is not None else ""

    if not env_only and scan is not None and scan["is_git_repo"] and repo_slug:
        all_answered = mode is not None and allow_no_ci is not None and verify_cmd is not None
        if is_tty and not dry_run and not (confirm and all_answered):
            resolved_mode, resolved_extras, resolved_allow_no_ci, resolved_verify = _prompt_three_questions(
                scan,
                mode=mode,
                extra_repos=extra_repos,
                allow_no_ci=allow_no_ci,
                verify_cmd=verify_cmd,
                input_fn=input_fn,
                out_stream=stream,
            )
            if not confirm:
                print(
                    f"即将接入仓库 {repo_slug}（模式={resolved_mode}, forge={forge_kind}, host={host_name}, "
                    f"allow_no_ci={resolved_allow_no_ci}, 目标配置={target_cfg_path}）",
                    file=stream,
                )
                confirm = _parse_yes_no(input_fn("确认写入以上配置？[y/N]: "), default=False)

    for extra in resolved_extras:
        validate_repo_slug(forge_kind, extra)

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
            allow_no_ci=resolved_allow_no_ci,
            repo_root=scan["repo_root"] if (scan and scan["is_git_repo"]) else None,
        )

    if dry_run:
        preview_cfg = _build_planned(_load_existing_config(target_cfg_path))
        doc_rc, doc_report = run_doctor(config_path=target_cfg_path, config_explicit=config_explicit, write_host_yaml=False)
        return 0, {
            "ok": True,
            "dry_run": True,
            "confirmed": bool(confirm),
            "loop_home": str(home_path),
            "config_path": str(target_cfg_path),
            "scan": scan,
            "answers": {
                "mode": resolved_mode,
                "extra_repos": resolved_extras if resolved_mode == "multi" else [],
                "allow_no_ci": resolved_allow_no_ci,
                "verify_cmd": resolved_verify,
            },
            "planned_config": preview_cfg,
            "hints_target": str(hints_target) if hints_target else None,
            "doctor_ok": doc_rc == 0,
            "doctor": doc_report,
            "wrote_files": [],
        }

    if not confirm:
        preview_cfg = _build_planned(_load_existing_config(target_cfg_path))
        doc_rc, doc_report = run_doctor(config_path=target_cfg_path, config_explicit=config_explicit, write_host_yaml=False)
        return 1, {
            "ok": False,
            "dry_run": False,
            "confirmed": False,
            "error": "未收到明确确认，已拒绝静默写入配置；交互终端请确认写入，非交互调用请显式传入 --confirm（或 --dry-run 预览）",
            "loop_home": str(home_path),
            "config_path": str(target_cfg_path),
            "scan": scan,
            "answers": {
                "mode": resolved_mode,
                "extra_repos": resolved_extras if resolved_mode == "multi" else [],
                "allow_no_ci": resolved_allow_no_ci,
                "verify_cmd": resolved_verify,
            },
            "planned_config": preview_cfg,
            "doctor_ok": doc_rc == 0,
            "wrote_files": [],
        }

    check_write_host_yaml_permission(cwd=os.getcwd())

    if hints_target is not None:
        dot_loop_dir = hints_target.parent
        if dot_loop_dir.exists() and not dot_loop_dir.is_dir():
            raise ValidationError(f"仓库提示目录路径不是目录，无法写入 hints.md: {dot_loop_dir}")
        if hints_target.exists() and hints_target.is_dir():
            raise ValidationError(f"提示文件路径是目录，无法写入: {hints_target}")

    pre_doc_rc, pre_doc_report = run_doctor(config_path=target_cfg_path, config_explicit=config_explicit, write_host_yaml=False)
    if pre_doc_rc != 0:
        failed_names = [
            f"{c.get('name')}: {c.get('error', '未通过')}"
            for c in pre_doc_report.get("checks", [])
            if isinstance(c, Mapping) and not c.get("ok")
        ]
        detail = "；".join(failed_names) or "环境体检未通过"
        return 1, {
            "ok": False,
            "dry_run": False,
            "confirmed": True,
            "error": f"写盘前环境体检未通过，已拒绝写入（零落盘）：{detail}",
            "loop_home": str(home_path),
            "config_path": str(target_cfg_path),
            "scan": scan,
            "doctor_ok": False,
            "doctor": pre_doc_report,
            "wrote_files": [],
        }

    wrote_files: list[str] = []
    home_path.mkdir(parents=True, exist_ok=True)
    for role_dir in _ROLE_SUBDIRS:
        (home_path / "roles" / role_dir).mkdir(parents=True, exist_ok=True)

    lock_path = target_cfg_path.parent / f".{target_cfg_path.name}.lock"
    planned_config: dict[str, Any] | None = None
    try:
        if will_write_repo:
            with file_lock(lock_path, timeout_seconds=10.0):
                fresh_cfg = _load_existing_config(target_cfg_path)
                planned_config = _build_planned(fresh_cfg)
                if planned_config is not None:
                    rendered_json = json.dumps(planned_config, ensure_ascii=False, indent=2) + "\n"
                    if _write_text_atomically_if_changed(target_cfg_path, rendered_json):
                        wrote_files.append(str(target_cfg_path))

        if hints_target is not None and resolved_verify:
            if _upsert_verify_hint(hints_target, resolved_verify):
                wrote_files.append(str(hints_target))

        doc_rc, doc_report = run_doctor(config_path=target_cfg_path, config_explicit=config_explicit, write_host_yaml=True)
        if doc_report.get("host_yaml_written") and doc_report.get("host_yaml_path"):
            wrote_files.append(str(doc_report["host_yaml_path"]))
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
            "dry_run": False,
            "confirmed": True,
            "error": detail,
            "loop_home": str(home_path),
            "config_path": str(target_cfg_path),
            "doctor_ok": False,
            "doctor": doc_report,
            "wrote_files": [],
        }

    return 0, {
        "ok": True,
        "dry_run": False,
        "confirmed": True,
        "loop_home": str(home_path),
        "config_path": str(target_cfg_path),
        "scan": scan,
        "answers": {
            "mode": resolved_mode,
            "extra_repos": resolved_extras if resolved_mode == "multi" else [],
            "allow_no_ci": resolved_allow_no_ci,
            "verify_cmd": resolved_verify,
        },
        "planned_config": planned_config,
        "hints_target": str(hints_target) if hints_target else None,
        "doctor_ok": True,
        "doctor": doc_report,
        "wrote_files": wrote_files,
    }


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
    ans = payload.get("answers") or {}
    lines.append(
        f"接入确认：mode={ans.get('mode')} | allow_no_ci={ans.get('allow_no_ci')} | verify_cmd={ans.get('verify_cmd') or '(未设置)'}"
    )
    if payload.get("error"):
        lines.append(f"提示：{payload['error']}")
    wrote = payload.get("wrote_files") or []
    lines.append(f"本次写入：{', '.join(wrote) if wrote else '无（已最新或只读预览）'}")
    lines.append(f"环境体检（loop doctor）：{'通过' if payload.get('doctor_ok') else '存在异常'}")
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
