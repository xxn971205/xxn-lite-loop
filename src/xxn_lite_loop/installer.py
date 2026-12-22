"""Zero-clone cross-platform skill installer, update checker, changelog viewer, and upgrader (`loop-install`)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from . import __version__
from .hook_assets import sync_guard_hooks
from .paths import active_loop_home, is_windows_style_path
from .skills_catalog import BUNDLED_MIT_SKILLS, NATIVE_SKILLS, RETIRED_SKILL_NAMES, SKILLS_REPO_DIR
from .update_check import (
    DEFAULT_RELEASE_REPO, LEGACY_V2_SUBDIRS as _LEGACY_V2_SUBDIRS, ReleaseEntry,
    bundled_asset_path, default_skill_roots, expand_user_path, fetch_github_releases,
    filter_releases_range, format_install_target_command, load_bundled_changelog,
    parse_version, refresh_update_cache, update_cache_path, write_update_cache,
)

__all__ = [
    "DEFAULT_UPGRADE_SOURCE", "HELP_SKILL_NAME", "LEGACY_HELP_SKILL_SHA256", "MAIN_SKILL_NAME",
    "InstallAction", "SyncReport", "build_parser", "main", "sync_skills",
]

MAIN_SKILL_NAME = "xxn-lite-loop"
HELP_SKILL_NAME = "xxn-lite-loop-help"
LEGACY_HELP_SKILL_SHA256 = "187e417108e7c7f2bb02c683216b448947dae8c615d35d413db5a91965299989"
DEFAULT_UPGRADE_SOURCE = f"git+https://github.com/{DEFAULT_RELEASE_REPO}.git"
_LEGACY_HELP_SKILL_NAME = next(old for old, new in RETIRED_SKILL_NAMES.items() if new == HELP_SKILL_NAME)


@dataclass(frozen=True)
class InstallAction:
    kind: str
    target: str
    status: Literal["installed", "cleaned", "skipped", "planned", "warning"]
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "target": self.target, "status": self.status, "detail": self.detail}


@dataclass(frozen=True)
class SyncReport:
    ok: bool
    dry_run: bool
    version: str
    targets: tuple[str, ...]
    actions: tuple[InstallAction, ...]
    warnings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "mode": "install", "dry_run": self.dry_run, "version": self.version,
            "targets": list(self.targets), "actions": [a.to_dict() for a in self.actions], "warnings": list(self.warnings),
        }


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, OSError, ValueError):
                pass


def _resolve_targets(raw_targets: Sequence[str], env_map: Mapping[str, str]) -> tuple[Path, ...]:
    if not raw_targets:
        return default_skill_roots(env=env_map)
    resolved: list[Path] = []
    seen: set[str] = set()
    for item in raw_targets:
        seg = item.strip()
        if not seg:
            raise ValueError("--target 不能为空")
        path = expand_user_path(seg, env_map)
        if str(path) not in seen:
            seen.add(str(path))
            resolved.append(path)
    return tuple(resolved)


def _is_same_path(path_a: Path, path_b: Path) -> bool:
    if not os.path.lexists(path_a) or not os.path.lexists(path_b):
        return False
    try:
        return os.path.samefile(path_a, path_b)
    except OSError:
        try:
            return path_a.resolve() == path_b.resolve()
        except OSError:
            return False


def _record_warning(kind: str, target: Path, msg: str, actions: list[InstallAction], warnings: list[str]) -> None:
    warnings.append(msg)
    actions.append(InstallAction(kind, str(target), "warning", msg))


def _atomic_copy_file(src: Path, dst: Path) -> None:
    data = src.read_bytes()
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.tmp.", dir=str(dst.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name != "nt":
            os.chmod(tmp_name, 0o644)
        try:
            os.replace(tmp_name, dst)
        except PermissionError:
            if os.name == "nt" and os.path.lexists(dst) and not dst.is_symlink():
                os.chmod(dst, 0o666)
                os.replace(tmp_name, dst)
            else:
                raise
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _lf_sha256(file_path: Path) -> str:
    return hashlib.sha256(file_path.read_bytes().replace(b"\r", b"")).hexdigest()


def _install_main_skill(
    root: Path, *, skill_src: Path, readme_src: Path | None,
    dry_run: bool, actions: list[InstallAction], warnings: list[str],
) -> None:
    dest = root / MAIN_SKILL_NAME
    if dest.is_symlink():
        _record_warning("main_skill", dest, f"目标主技能目录是符号链接，未覆盖: {dest}", actions, warnings)
        return
    if os.path.lexists(dest) and not dest.is_dir():
        _record_warning("main_skill", dest, f"目标主技能路径不是目录，未覆盖: {dest}", actions, warnings)
        return
    if _is_same_path(skill_src.parent, dest) or os.path.lexists(dest / ".git"):
        msg = f"目标主技能目录与源码目录相同或为 Git 检出，跳过未覆盖: {dest}"
        warnings.append(msg)
        actions.append(InstallAction("main_skill", str(dest), "skipped", msg))
        return

    file_pairs: list[tuple[Path, Path]] = [(skill_src, dest / "SKILL.md")]
    if readme_src is not None:
        file_pairs.append((readme_src, dest / "README.md"))
    for _, dst_file in file_pairs:
        if dst_file.is_symlink() or (os.path.lexists(dst_file) and not dst_file.is_file()):
            _record_warning("main_skill", dst_file, f"目标主技能文件是符号链接或非常规文件，未覆盖: {dst_file}", actions, warnings)
            return

    if dry_run:
        actions.append(InstallAction("main_skill", str(dest), "planned", f"将注册主技能 {MAIN_SKILL_NAME} -> {dest}"))
        for sub in _LEGACY_V2_SUBDIRS:
            legacy = dest / sub
            if os.path.lexists(legacy):
                actions.append(InstallAction("cleanup_v2", str(legacy), "planned", f"将清理旧版目录: {legacy}"))
        return

    try:
        dest.mkdir(parents=True, exist_ok=True)
        for sub in _LEGACY_V2_SUBDIRS:
            legacy = dest / sub
            if os.path.lexists(legacy):
                legacy.unlink() if (legacy.is_symlink() or not legacy.is_dir()) else shutil.rmtree(legacy)
                actions.append(InstallAction("cleanup_v2", str(legacy), "cleaned", f"已清理旧版目录: {legacy}"))
        for src_file, dst_file in file_pairs:
            _atomic_copy_file(src_file, dst_file)
    except OSError as exc:
        _record_warning("main_skill", dest, f"写入主技能失败，已跳过该根目录: {dest} ({exc})", actions, warnings)
        return
    actions.append(InstallAction("main_skill", str(dest), "installed", f"已注册 {MAIN_SKILL_NAME} -> {dest}"))


def _install_native_skill(root: Path, name: str, *, dry_run: bool, actions: list[InstallAction], warnings: list[str]) -> bool:
    kind = "help_skill" if name == HELP_SKILL_NAME else "retro_skill"
    src_dir = SKILLS_REPO_DIR / name
    src_file = src_dir / "SKILL.md"
    if not src_file.is_file():
        _record_warning(kind, src_file, f"随包缺少原生技能文件: {src_file}", actions, warnings)
        return False

    dest = root / name
    if dest.is_symlink():
        _record_warning(kind, dest, f"目标原生技能目录是符号链接，未覆盖: {dest}", actions, warnings)
        return False
    if os.path.lexists(dest) and not dest.is_dir():
        _record_warning(kind, dest, f"目标原生技能路径不是目录，未覆盖: {dest}", actions, warnings)
        return False
    if _is_same_path(src_dir, dest) or os.path.lexists(dest / ".git"):
        msg = f"目标原生技能目录与源码目录相同或为 Git 检出，跳过未覆盖: {dest}"
        warnings.append(msg)
        actions.append(InstallAction(kind, str(dest), "skipped", msg))
        return False

    dest_file = dest / "SKILL.md"
    if dest_file.is_symlink() or (os.path.lexists(dest_file) and not dest_file.is_file()):
        _record_warning(kind, dest_file, f"目标原生技能文件是符号链接或非常规文件，未覆盖: {dest_file}", actions, warnings)
        return False

    if dry_run:
        actions.append(InstallAction(kind, str(dest), "planned", f"将注册默认原生技能 {name} -> {dest}"))
        return True

    try:
        dest.mkdir(parents=True, exist_ok=True)
        _atomic_copy_file(src_file, dest_file)
    except OSError as exc:
        _record_warning(kind, dest, f"写入默认原生技能失败，已跳过该根目录: {dest} ({exc})", actions, warnings)
        return False
    actions.append(InstallAction(kind, str(dest), "installed", f"已注册 {name} -> {dest}"))
    return True


def _cleanup_legacy_help_skill(
    root: Path, *, dry_run: bool, env_map: Mapping[str, str],
    actions: list[InstallAction], warnings: list[str],
) -> None:
    legacy = root / _LEGACY_HELP_SKILL_NAME
    if not os.path.lexists(legacy):
        return
    if legacy.is_symlink():
        _record_warning("cleanup_legacy_help", legacy, f"旧名技能目录是符号链接，未处理: {legacy}", actions, warnings)
        return

    try:
        loop_home = active_loop_home(env=env_map)
    except ValueError:
        loop_home = None
    if loop_home and not (os.name != "nt" and is_windows_style_path(loop_home)):
        personal_root = Path(loop_home) / "skills"
        if _is_same_path(root, personal_root) or _is_same_path(legacy, personal_root / _LEGACY_HELP_SKILL_NAME):
            _record_warning("cleanup_legacy_help", legacy, f"检测到个人覆盖目录，不由安装器删除；请手动改名为 {HELP_SKILL_NAME}: {legacy}", actions, warnings)
            return

    if not legacy.is_dir():
        _record_warning("cleanup_legacy_help", legacy, f"检测到旧名技能目录含非托管内容，已保留；确认无用后可手动删除: {legacy}", actions, warnings)
        return
    if os.path.lexists(legacy / ".git"):
        _record_warning("cleanup_legacy_help", legacy, f"旧名目录是 Git 检出，未处理: {legacy}", actions, warnings)
        return

    try:
        with os.scandir(legacy) as it:
            entries = [entry.name for entry in it]
    except OSError:
        _record_warning("cleanup_legacy_help", legacy, f"无法读取旧名技能目录，已保留；确认无用后可手动删除: {legacy}", actions, warnings)
        return

    skill_file = legacy / "SKILL.md"
    matched = False
    if entries == ["SKILL.md"] and not skill_file.is_symlink() and skill_file.is_file():
        try:
            matched = _lf_sha256(skill_file) == LEGACY_HELP_SKILL_SHA256
        except OSError:
            matched = False
    if not matched:
        _record_warning("cleanup_legacy_help", legacy, f"检测到旧名技能目录含非托管内容，已保留；确认无用后可手动删除: {legacy}", actions, warnings)
        return

    if dry_run:
        actions.append(InstallAction("cleanup_legacy_help", str(legacy), "planned", f"将清理旧名托管技能目录: {legacy}"))
        return
    try:
        shutil.rmtree(legacy)
    except OSError:
        _record_warning("cleanup_legacy_help", legacy, f"无法清理旧名托管技能目录，已跳过并继续；请检查权限后手动删除: {legacy}", actions, warnings)
        return
    actions.append(InstallAction("cleanup_legacy_help", str(legacy), "cleaned", f"已清理旧名托管技能目录: {legacy}"))


def _install_helper_skills(root: Path, *, dry_run: bool, actions: list[InstallAction], warnings: list[str]) -> None:
    for name in BUNDLED_MIT_SKILLS:
        src = SKILLS_REPO_DIR / name
        if not (src / "SKILL.md").is_file():
            continue
        dest = root / name
        if os.path.lexists(dest):
            actions.append(InstallAction("helper_skill", str(dest), "skipped", f"辅助技能已存在，跳过不覆盖: {dest}"))
            continue
        if dry_run:
            actions.append(InstallAction("helper_skill", str(dest), "planned", f"将注册辅助技能 {name} -> {dest}"))
            continue
        try:
            root.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dest)
        except OSError as exc:
            _record_warning("helper_skill", dest, f"注册辅助技能 {name} 失败: {dest} ({exc})", actions, warnings)
            continue
        actions.append(InstallAction("helper_skill", str(dest), "installed", f"已注册辅助技能 {name} -> {dest}"))


def sync_skills(
    *, targets: Sequence[Path], with_helper_skills: bool = False,
    dry_run: bool = False, env: Mapping[str, str] | None = None,
) -> SyncReport:
    eff_env = os.environ if env is None else env
    skill_src = bundled_asset_path("SKILL.md")
    if skill_src is None:
        raise FileNotFoundError("随包未找到主技能文件 SKILL.md，无法执行技能安装")
    readme_src = bundled_asset_path("README.md")

    actions: list[InstallAction] = []
    warnings: list[str] = []
    home = Path(active_loop_home(env=eff_env))
    if not home.is_absolute():
        raise ValueError(f"当前平台不支持写入此 Loop 目录: {home}")
    if dry_run:
        actions.append(InstallAction("guard_hooks", str(home / "hooks"), "planned", f"将同步守门脚本到 {home / 'hooks'}"))
    else:
        for path in sync_guard_hooks(home):
            actions.append(InstallAction("guard_hooks", path, "installed", f"已同步守门脚本到 {path}"))
    for root in targets:
        _install_main_skill(root, skill_src=skill_src, readme_src=readme_src, dry_run=dry_run, actions=actions, warnings=warnings)
        for name in NATIVE_SKILLS:
            installed = _install_native_skill(root, name, dry_run=dry_run, actions=actions, warnings=warnings)
            if installed and name == HELP_SKILL_NAME:
                _cleanup_legacy_help_skill(root, dry_run=dry_run, env_map=eff_env, actions=actions, warnings=warnings)
        if with_helper_skills:
            _install_helper_skills(root, dry_run=dry_run, actions=actions, warnings=warnings)

    return SyncReport(
        ok=True, dry_run=dry_run, version=__version__,
        targets=tuple(str(t) for t in targets), actions=tuple(actions), warnings=tuple(warnings),
    )


def _format_sync_action_lines(actions: Sequence[Mapping[str, Any]]) -> list[str]:
    lines: list[str] = []
    for act in actions:
        status = act.get("status")
        detail = act.get("detail")
        if status == "warning" or not isinstance(detail, str) or not detail:
            continue
        prefix = "[dry-run] " if status == "planned" else ("[skip] " if status == "skipped" else "")
        lines.append(f"{prefix}{detail}")
    return lines


def _format_sync_text(report: SyncReport) -> str:
    lines = _format_sync_action_lines([act.to_dict() for act in report.actions])
    if report.dry_run:
        lines.append("预览完成（--dry-run 未做任何磁盘改动）。")
    else:
        lines.extend((
            f"技能同步完成（版本 v{report.version}）。",
            "下一步：在任意仓库目录运行 loop help 查看当前状态与推荐动作",
            "体检：loop doctor --format text",
        ))
    return "\n".join(lines)


def _run_check_mode(
    args: argparse.Namespace, *, targets: Sequence[Path],
    eff_env: Mapping[str, str], opener: Callable[..., Any] | None,
) -> int:
    summary, warning = refresh_update_cache(
        skill_roots=targets, write_cache=(not args.no_cache and not args.dry_run), opener=opener, env=eff_env,
    )
    if warning:
        print(f"WARNING: {warning}", file=sys.stderr)

    manual_labels = {"symlink": "符号链接", "git_checkout": "Git 检出"}
    next_steps: list[str] = []
    if summary.update_available:
        next_steps.extend(("loop-install --changelog", "loop-install --upgrade --dry-run"))
    for d in summary.skill_drifts:
        if d.status in {"drift", "missing"}:
            next_steps.append(format_install_target_command(d.root))
        elif d.status == "legacy":
            reason_label = manual_labels.get(d.manual_cleanup_reason or "")
            if reason_label:
                next_steps.append(
                    f"手动清理 {Path(d.root) / MAIN_SKILL_NAME} 内的旧版 v2 目录（目标主技能目录是{reason_label}，安装器不会自动清理）"
                )
            else:
                next_steps.append(format_install_target_command(d.root))
    next_steps = list(dict.fromkeys(next_steps))

    if args.json:
        print(json.dumps({
            "ok": True, "mode": "check", "dry_run": bool(args.dry_run),
            "warning": warning, "update_summary": summary.to_dict(), "next_steps": next_steps,
        }, ensure_ascii=False, indent=2))
        return 0

    lines = [
        f"当前版本：v{summary.current_version}",
        f"最新版本：{f'v{summary.latest_version}' if summary.latest_version else '未获取到远端版本'}",
        f"更新状态：{'发现新版本' if summary.update_available else '已是最新或未检测到更新'}",
    ]
    if summary.release_url:
        lines.append(f"发布地址：{summary.release_url}")
    if summary.skill_drifts:
        status_cn = {
            "ok": "一致",
            "drift": "版本不一致",
            "missing": "未安装",
            "unknown": "未标注版本",
            "legacy": "旧版 v2 残留",
        }
        lines.append("技能目录状态：")
        for d in summary.skill_drifts:
            ver_txt = f"v{d.installed_version}" if d.installed_version else "无"
            extra_parts: list[str] = []
            if d.legacy_entries:
                extra_parts.append(f"残留={'、'.join(d.legacy_entries)}")
            reason_label = manual_labels.get(d.manual_cleanup_reason or "")
            if reason_label:
                extra_parts.append(f"{reason_label}，安装器不会自动清理，需手动处理")
            extra_txt = f"，{'，'.join(extra_parts)}" if extra_parts else ""
            lines.append(f"  - {d.root}：{status_cn[d.status]}（技能={ver_txt}，命令行=v{d.cli_version}{extra_txt}）")
    if next_steps:
        lines.append("建议下一步：")
        lines.extend(f"  - {cmd}" for cmd in next_steps)
    print("\n".join(lines))
    return 0


def _select_changelog_entries(
    entries: Sequence[ReleaseEntry], *, from_version: str | None, to_version: str | None,
) -> tuple[ReleaseEntry, ...]:
    if from_version is not None or to_version is not None:
        return filter_releases_range(entries, from_version=from_version, to_version=to_version)
    newer = filter_releases_range(entries, from_version=__version__)
    if newer:
        return newer
    ordered = filter_releases_range(entries)
    cur_sv = parse_version(__version__)
    current_match = tuple(item for item in ordered if parse_version(item.version) == cur_sv)
    return current_match if current_match else ordered[:1]


def _run_changelog_mode(
    args: argparse.Namespace, *, eff_env: Mapping[str, str], opener: Callable[..., Any] | None,
) -> int:
    for label, raw_ver in (("--from", args.from_version), ("--to", args.to_version)):
        if raw_ver is not None and parse_version(raw_ver) is None:
            print(f"ERROR: {label} 参数不是合法版本号: {raw_ver!r}", file=sys.stderr)
            return 1

    warning: str | None = None
    source: Literal["remote_release", "bundled_changelog"] = "bundled_changelog"
    if args.offline:
        entries = load_bundled_changelog()
    else:
        remote_entries, warning = fetch_github_releases(opener=opener, env=eff_env)
        if warning is None and remote_entries:
            entries, source = remote_entries, "remote_release"
            if not args.no_cache and not args.dry_run:
                try:
                    write_update_cache(remote_entries, env=eff_env)
                except OSError:
                    pass
        else:
            if warning:
                print(f"WARNING: {warning}，已回退读取随包更新日志", file=sys.stderr)
            entries = load_bundled_changelog()

    selected = _select_changelog_entries(entries, from_version=args.from_version, to_version=args.to_version)
    if args.json:
        print(json.dumps({
            "ok": True, "mode": "changelog", "current_version": __version__,
            "source": source, "warning": warning, "releases": [entry.to_dict() for entry in selected],
        }, ensure_ascii=False, indent=2))
        return 0

    src_label = "远端发布说明" if source == "remote_release" else "随包更新日志 (CHANGELOG.md)"
    lines = [f"发布说明（当前版本 v{__version__}，来源：{src_label}）"]
    if not selected:
        lines.append("未找到匹配该版本区间的发布说明。")
    for entry in selected:
        lines.append(f"\n## v{entry.version}{f' - {entry.date}' if entry.date else ''}")
        if entry.url:
            lines.append(f"链接：{entry.url}")
        lines.append(entry.summary_md or "（无详细说明）")
    print("\n".join(lines))
    return 0


def _append_unique_warning(warnings: list[str], message: str) -> None:
    cleaned = message.strip()
    if cleaned and cleaned not in warnings:
        warnings.append(cleaned)


def _tool_bin_candidate(bin_dir: Path | None, name: str) -> Path | None:
    if bin_dir is None:
        return None
    names = (f"{name}.exe", name) if os.name == "nt" else (name,)
    for fname in names:
        cand = bin_dir / fname
        if cand.is_file():
            return cand
    return None


def _resolve_uv_tool_bin_dir(
    uv_bin: str, *, eff_env: Mapping[str, str], exec_fn: Callable[..., Any],
) -> Path | None:
    raw_env_dir = (eff_env.get("UV_TOOL_BIN_DIR") or "").strip()
    if raw_env_dir:
        return expand_user_path(raw_env_dir, eff_env)
    try:
        proc = exec_fn(
            [uv_bin, "tool", "dir", "--bin"], timeout=15,
            env=dict(eff_env), capture_output=True, text=True, encoding="utf-8", check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or "").strip()
    if not out:
        return None
    first_line = out.splitlines()[0].strip()
    return expand_user_path(first_line, eff_env) if first_line else None


def _resolve_refreshed_installer_cmd(
    which_fn: Callable[[str], str | None], *, uv_tool_bin_dir: Path | None = None,
) -> list[str]:
    tool_installer = _tool_bin_candidate(uv_tool_bin_dir, "loop-install")
    if tool_installer is not None:
        return [str(tool_installer)]
    found = which_fn("loop-install")
    if found:
        return [found]
    sibling = Path(sys.executable).parent / ("loop-install.exe" if os.name == "nt" else "loop-install")
    return [str(sibling)] if sibling.is_file() else [sys.executable, "-m", "xxn_lite_loop.installer"]


def _parse_sync_subprocess_output(
    stdout: str, stderr: str,
) -> tuple[dict[str, Any] | None, str | None, list[str]]:
    sync_report: dict[str, Any] | None = None
    upgraded_version: str | None = None
    sync_warnings: list[str] = []

    stripped_out = stdout.strip()
    if stripped_out:
        try:
            parsed = json.loads(stripped_out)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict) and (
            parsed.get("mode") == "install" or "version" in parsed or "warnings" in parsed or "actions" in parsed
        ):
            sync_report = parsed
            raw_ver = parsed.get("version")
            if isinstance(raw_ver, str) and raw_ver.strip():
                upgraded_version = raw_ver.strip()
            raw_warns = parsed.get("warnings")
            if isinstance(raw_warns, list):
                for item in raw_warns:
                    if isinstance(item, str):
                        _append_unique_warning(sync_warnings, item)

    for line in stderr.splitlines():
        cleaned = line.strip()
        if cleaned.startswith("WARNING:"):
            _append_unique_warning(sync_warnings, cleaned[len("WARNING:"):])

    return sync_report, upgraded_version, sync_warnings


def _run_upgrade_mode(
    args: argparse.Namespace, *, targets: Sequence[Path], eff_env: Mapping[str, str],
    runner: Callable[..., Any] | None, which_fn: Callable[[str], str | None] | None,
) -> int:
    if args.source is not None and not args.source.strip():
        print("ERROR: --source 不能为空", file=sys.stderr)
        return 1
    source = (args.source or DEFAULT_UPGRADE_SOURCE).strip()
    uv_cmd_display = ["uv", "tool", "install", "--force", "--reinstall", source]
    sync_flags = [arg for raw_t in args.target for arg in ("--target", raw_t)]
    if args.with_helper_skills:
        sync_flags.append("--with-helper-skills")

    if args.dry_run:
        preview = sync_skills(targets=targets, with_helper_skills=args.with_helper_skills, dry_run=True, env=eff_env)
        for warn in preview.warnings:
            print(f"WARNING: {warn}", file=sys.stderr)
        if args.json:
            print(json.dumps({
                "ok": True, "mode": "upgrade", "dry_run": True, "current_version": __version__,
                "source": source, "uv_command": uv_cmd_display,
                "sync_command": ["loop-install", *sync_flags], "sync_preview": preview.to_dict(),
                "warnings": list(preview.warnings),
            }, ensure_ascii=False, indent=2))
            return 0
        print("\n".join([
            f"[dry-run] 将执行: {' '.join(uv_cmd_display)}",
            f"[dry-run] 升级后将同步技能: loop-install {' '.join(sync_flags)}".rstrip(),
            _format_sync_text(preview),
        ]))
        return 0

    resolve_bin = which_fn or (lambda name: shutil.which(name, path=eff_env.get("PATH")))
    uv_bin = resolve_bin("uv")
    if not uv_bin:
        print("ERROR: 未找到 uv，请先安装 uv 后重试。", file=sys.stderr)
        return 1

    exec_fn = runner or subprocess.run
    uv_exec_cmd = [uv_bin, "tool", "install", "--force", "--reinstall", source]
    uv_proc = exec_fn(uv_exec_cmd, timeout=180, env=dict(eff_env), capture_output=True, text=True, encoding="utf-8", check=False)
    if uv_proc.returncode != 0:
        err_msg = (uv_proc.stderr or uv_proc.stdout or f"exit code {uv_proc.returncode}").strip()
        print(f"ERROR: uv 升级失败: {err_msg}", file=sys.stderr)
        return int(uv_proc.returncode) if uv_proc.returncode else 1

    uv_tool_bin_dir = _resolve_uv_tool_bin_dir(uv_bin, eff_env=eff_env, exec_fn=exec_fn)
    all_warnings: list[str] = []
    installed_loop = _tool_bin_candidate(uv_tool_bin_dir, "loop")
    if installed_loop is not None:
        active_loop = resolve_bin("loop")
        if active_loop and not _is_same_path(installed_loop, Path(active_loop)):
            _append_unique_warning(
                all_warnings,
                f"新版命令行已安装到 {uv_tool_bin_dir}，但当前环境 PATH 中的 {active_loop} 正在遮蔽它；请退出旧虚拟环境或调整 PATH 优先级后再运行 loop。",
            )

    refreshed_cmd = _resolve_refreshed_installer_cmd(resolve_bin, uv_tool_bin_dir=uv_tool_bin_dir)
    sync_cmd = [*refreshed_cmd, *sync_flags, "--json"]
    sync_proc = exec_fn(sync_cmd, timeout=180, env=dict(eff_env), capture_output=True, text=True, encoding="utf-8", check=False)
    if sync_proc.returncode != 0:
        err_msg = (sync_proc.stderr or sync_proc.stdout or f"exit code {sync_proc.returncode}").strip()
        print(f"ERROR: CLI 已升级，但技能同步失败: {err_msg}", file=sys.stderr)
        return int(sync_proc.returncode) if sync_proc.returncode else 1

    raw_sync_stdout = (sync_proc.stdout or "").strip()
    raw_sync_stderr = (sync_proc.stderr or "").strip()
    sync_report, upgraded_version, sync_warnings = _parse_sync_subprocess_output(raw_sync_stdout, raw_sync_stderr)
    for warn in sync_warnings:
        _append_unique_warning(all_warnings, warn)

    cache_cleared = False
    if not args.no_cache:
        cache_file = update_cache_path(env=eff_env)
        if cache_file is not None and cache_file.is_file():
            try:
                cache_file.unlink()
                cache_cleared = True
            except OSError:
                pass

    for warn in all_warnings:
        print(f"WARNING: {warn}", file=sys.stderr)

    if args.json:
        payload: dict[str, Any] = {
            "ok": True, "mode": "upgrade", "dry_run": False, "source": source,
            "upgraded_version": upgraded_version,
            "uv_command": uv_exec_cmd, "sync_command": sync_cmd,
            "cache_cleared": cache_cleared, "warnings": all_warnings,
            "sync_report": sync_report, "sync_stdout": raw_sync_stdout,
        }
        if raw_sync_stderr:
            payload["sync_stderr"] = raw_sync_stderr
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    ver_desc = f"版本 v{upgraded_version}，来源：{source}" if upgraded_version else f"来源：{source}"
    if sync_warnings:
        header = f"升级已完成（{ver_desc}），但技能同步存在告警，请检查上述 WARNING 并确认技能目录状态。"
    elif all_warnings:
        header = f"升级与技能同步完成（{ver_desc}），但存在环境告警，请检查上述 WARNING 并确认命令行路径。"
    else:
        header = f"升级与技能同步完成（{ver_desc}）。"
    lines = [header]
    if sync_report is not None:
        raw_actions = sync_report.get("actions")
        if isinstance(raw_actions, list):
            lines.extend(_format_sync_action_lines([a for a in raw_actions if isinstance(a, Mapping)]))
    elif raw_sync_stdout:
        lines.append(raw_sync_stdout)
    print("\n".join(lines))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="loop-install",
        description="xxn-lite-loop 跨平台技能安装、版本检查、发布说明与升级工具",
        allow_abbrev=False,
    )
    p.add_argument("--version", action="version", version=f"xxn-lite-loop {__version__}")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="联网检查最新版本与技能版本同步状态")
    mode.add_argument("--changelog", action="store_true", help="查看发布说明（断网或 --offline 时读取随包更新日志）")
    mode.add_argument("--upgrade", action="store_true", help="通过 uv 原地升级命令行工具并同步技能目录")

    p.add_argument("--target", action="append", default=[], help="指定技能安装根目录（可多次传入；默认 ~/.agents/skills，若检测到已有兼容技能父目录则一并同步，也可用 XXN_LOOP_SKILL_ROOTS 覆盖）")
    p.add_argument("--with-helper-skills", dest="with_helper_skills", action="store_true", help=f"额外注册随包 {len(BUNDLED_MIT_SKILLS)} 个辅助技能（不覆盖已有目录）")
    p.add_argument("--dry-run", dest="dry_run", action="store_true", help="仅预览计划动作，不写入磁盘、不调用升级命令")
    p.add_argument("--from", dest="from_version", default=None, help="配合 --changelog 指定起始版本（严格大于该版本）")
    p.add_argument("--to", dest="to_version", default=None, help="配合 --changelog 指定截止版本（小于等于该版本）")
    p.add_argument("--offline", action="store_true", help="配合 --changelog 强制离线读取随包更新日志")
    p.add_argument("--source", default=None, help="配合 --upgrade 指定安装来源（默认官方仓库地址）")
    p.add_argument("--no-cache", dest="no_cache", action="store_true", help="不写入或清理本地更新检查缓存")
    p.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    return p


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
    opener: Callable[..., Any] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> int:
    _configure_utf8_stdio()
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    eff_env = os.environ if env is None else env

    try:
        targets = _resolve_targets(args.target, eff_env)
        if args.check:
            return _run_check_mode(args, targets=targets, eff_env=eff_env, opener=opener)
        if args.changelog:
            return _run_changelog_mode(args, eff_env=eff_env, opener=opener)
        if args.upgrade:
            return _run_upgrade_mode(args, targets=targets, eff_env=eff_env, runner=runner, which_fn=which_fn)

        report = sync_skills(
            targets=targets, with_helper_skills=bool(args.with_helper_skills), dry_run=bool(args.dry_run), env=eff_env,
        )
        for warn in report.warnings:
            print(f"WARNING: {warn}", file=sys.stderr)
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) if args.json else _format_sync_text(report))
        return 0
    except subprocess.TimeoutExpired as exc:
        print(f"ERROR: 升级子进程超时（{exc.cmd[0]}，{exc.timeout} 秒）", file=sys.stderr)
        return 1
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
