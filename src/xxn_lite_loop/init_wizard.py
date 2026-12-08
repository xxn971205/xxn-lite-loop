"""Interactive and non-interactive `loop init` wizard."""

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
from urllib.parse import urlparse

from .doctor import run_doctor
from .paths import active_loop_home, is_windows_style_path
from .schema import ValidationError

__all__ = [
    "cmd_init",
    "parse_git_remote_url",
    "run_init",
    "scan_repo_context",
]

_SCP_REMOTE_RE = re.compile(r"^(?:[^@/\s]+@)?(?P<host>[A-Za-z0-9._-]+):(?P<path>[^\s]+)$")
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+$")
_ROLE_SUBDIRS: tuple[str, ...] = ("搭档", "调度", "巡检")
_VERIFY_BEGIN = "<!-- loop-init:verify-begin -->"
_VERIFY_END = "<!-- loop-init:verify-end -->"


def parse_git_remote_url(raw_url: str) -> dict[str, str] | None:
    """Parse HTTPS/HTTP/SSH git remote URL into forge kind, host, scheme, and repo slug."""
    url = raw_url.strip()
    if not url:
        return None
    host = ""
    path = ""
    scheme = "https"

    if "://" in url:
        parsed = urlparse(url)
        host = parsed.hostname or ""
        path = parsed.path or ""
        if parsed.scheme in {"http", "https"}:
            scheme = parsed.scheme
    else:
        m = _SCP_REMOTE_RE.match(url)
        if not m:
            return None
        host = m.group("host")
        path = m.group("path")

    repo = path.strip().lstrip("/").rstrip("/")
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not host or not _REPO_SLUG_RE.fullmatch(repo):
        return None
    forge = "github" if "github" in host.lower() else "gitlab"
    return {"forge": forge, "host": host, "scheme": scheme, "repo": repo}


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
    origin_url = _run_git(root, ["remote", "get-url", "origin"])
    parsed = parse_git_remote_url(origin_url) if origin_url else None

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
        "origin_url": origin_url,
        "forge": parsed["forge"] if parsed else None,
        "host": parsed["host"] if parsed else None,
        "scheme": parsed["scheme"] if parsed else "https",
        "repo": parsed["repo"] if parsed else None,
        "default_branch": default_branch,
        "ci_files": ci_files,
        "has_ci": bool(ci_files),
    }


def _atomic_write_text(path: Path, text: str) -> bool:
    """Write UTF-8 text atomically if content changed. Returns True when disk content changed."""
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
        updated = pattern.sub(block, existing, count=1)
    elif existing.strip():
        updated = existing.rstrip() + "\n\n" + block + "\n"
    else:
        updated = "# 仓库提示词（hints.md）\n\n" + block + "\n"
    return _atomic_write_text(hints_path, updated)


def _merge_loop_config(
    existing: Mapping[str, Any],
    *,
    repo: str,
    extra_repos: Sequence[str],
    forge: str,
    host: str,
    scheme: str,
    owner: str | None,
    allow_no_ci: bool,
    repo_root: str | None,
) -> dict[str, Any]:
    merged: dict[str, Any] = dict(existing)
    if owner:
        merged["owner"] = owner
    merged.setdefault("forge", forge)
    merged.setdefault("host", host)

    existing_repos = [str(r) for r in merged.get("repos", []) if isinstance(r, str) and r.strip()]
    all_repos = list(dict.fromkeys([*existing_repos, repo, *[r for r in extra_repos if r.strip()]]))
    merged["repos"] = all_repos

    raw_rcfg = merged.get("repos_config")
    repos_cfg: dict[str, dict[str, Any]] = (
        {str(k): dict(v) for k, v in raw_rcfg.items() if isinstance(v, Mapping)}
        if isinstance(raw_rcfg, Mapping)
        else {}
    )
    entry = dict(repos_cfg.get(repo, {}))
    entry["forge"] = forge
    entry["host"] = host
    if scheme == "http":
        entry["scheme"] = "http"
    elif "scheme" in entry and entry["scheme"] == "https":
        entry.pop("scheme", None)
    if owner:
        entry.setdefault("owner", owner)
    entry["allow_no_ci"] = bool(allow_no_ci)
    if repo_root:
        entry["local_path"] = repo_root
    repos_cfg[repo] = entry

    for extra in extra_repos:
        extra_clean = extra.strip()
        if extra_clean and extra_clean not in repos_cfg:
            repos_cfg[extra_clean] = {"forge": forge, "host": host, "allow_no_ci": False}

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
    forge_kind = (forge_override or (scan["forge"] if scan else None) or "github").strip().lower()
    if forge_kind not in {"github", "gitlab"}:
        raise ValidationError(f"--forge 仅支持 github 或 gitlab，收到: {forge_kind!r}")
    host_name = (host_override or (scan["host"] if scan else None) or ("github.com" if forge_kind == "github" else "gitlab.com")).strip()
    scheme = scan["scheme"] if scan else "https"

    existing_cfg: dict[str, Any] = {}
    if target_cfg_path.is_file():
        loaded = json.loads(target_cfg_path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValidationError(f"配置文件 {target_cfg_path} 根节点必须是 JSON 对象")
        existing_cfg = loaded

    if not env_only and repo_slug:
        if not _REPO_SLUG_RE.fullmatch(repo_slug):
            raise ValidationError(f"仓库名格式非法: {repo_slug!r}（应为 owner/repo 或 group/sub/repo）")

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
        if not _REPO_SLUG_RE.fullmatch(extra):
            raise ValidationError(f"附加仓库名格式非法: {extra!r}")

    will_write_repo = bool((not env_only) and repo_slug)
    planned_config = (
        _merge_loop_config(
            existing_cfg,
            repo=repo_slug,
            extra_repos=resolved_extras if resolved_mode == "multi" else (),
            forge=forge_kind,
            host=host_name,
            scheme=scheme,
            owner=owner_override.strip() if isinstance(owner_override, str) and owner_override.strip() else existing_cfg.get("owner"),
            allow_no_ci=resolved_allow_no_ci,
            repo_root=scan["repo_root"] if (scan and scan["is_git_repo"]) else None,
        )
        if will_write_repo and repo_slug is not None
        else None
    )

    hints_target = (Path(scan["repo_root"]) / ".xxn-loop" / "hints.md") if (will_write_repo and scan and scan["is_git_repo"] and resolved_verify) else None

    if dry_run:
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
            "planned_config": planned_config,
            "hints_target": str(hints_target) if hints_target else None,
            "doctor_ok": doc_rc == 0,
            "doctor": doc_report,
            "wrote_files": [],
        }

    if not confirm:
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
            "planned_config": planned_config,
            "doctor_ok": doc_rc == 0,
            "wrote_files": [],
        }

    wrote_files: list[str] = []
    home_path.mkdir(parents=True, exist_ok=True)
    for role_dir in _ROLE_SUBDIRS:
        (home_path / "roles" / role_dir).mkdir(parents=True, exist_ok=True)

    if planned_config is not None:
        rendered_json = json.dumps(planned_config, ensure_ascii=False, indent=2) + "\n"
        if _atomic_write_text(target_cfg_path, rendered_json):
            wrote_files.append(str(target_cfg_path))

    if hints_target is not None and resolved_verify:
        if _upsert_verify_hint(hints_target, resolved_verify):
            wrote_files.append(str(hints_target))

    doc_rc, doc_report = run_doctor(config_path=target_cfg_path, config_explicit=config_explicit, write_host_yaml=True)
    if doc_report.get("host_yaml_written") and doc_report.get("host_yaml_path"):
        wrote_files.append(str(doc_report["host_yaml_path"]))

    return (0 if doc_rc == 0 else 1), {
        "ok": doc_rc == 0,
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
        "doctor_ok": doc_rc == 0,
        "doctor": doc_report,
        "wrote_files": wrote_files,
    }


def _format_init_text(payload: Mapping[str, Any]) -> str:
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
    """CLI handler for `loop init`."""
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
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(_format_init_text(payload))
    return rc
