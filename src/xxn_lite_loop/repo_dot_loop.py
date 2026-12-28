"""Locate repository settings without copying them into linked worktrees."""
from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path, PureWindowsPath
from typing import Any

from .claim_marker import _inspect_common_dir_config
from .paths import canonicalize_posix_path


_CONFIG_PATH: ContextVar[str | None] = ContextVar("repo_config_path", default=None)


_FAKE_CLI: ContextVar[bool | None] = ContextVar("fake_cli", default=None)


def outbound_config_path(home: Path | None, cwd: Path, *, explicit: Path | None = None,
                         fake: bool = False) -> Path | None:
    if explicit:
        return explicit
    local = cwd / ".loop-config.json"
    personal = home / ".loop-config.json" if home else None
    if not fake and personal and (personal.exists() or personal.is_symlink()):
        return personal
    return local if local.exists() or local.is_symlink() else None


def cli_uses_default_config() -> bool:
    return _FAKE_CLI.get() is not None and not (_CONFIG_PATH.get() or os.environ.get("LOOP_CONFIG", "").strip())


def cli_outbound_path(home: Path, cwd: Path) -> Path | None:
    explicit = _CONFIG_PATH.get() or os.environ.get("LOOP_CONFIG", "").strip()
    return outbound_config_path(home, cwd, explicit=Path(explicit) if explicit else None, fake=bool(_FAKE_CLI.get()))


@contextmanager
def repo_config_path(explicit: str | None, *, fake: bool = False) -> Iterator[None]:
    """Scope --config to one CLI invocation, including offline commands."""
    fake_token = _FAKE_CLI.set(fake)
    token = _CONFIG_PATH.set(explicit)
    try:
        yield
    finally:
        _CONFIG_PATH.reset(token)
        _FAKE_CLI.reset(fake_token)


def _norm_path(path: Path, *, strict: bool = False) -> Path:
    try:
        resolved = path.resolve(strict=strict)
        if sys.platform == "darwin":
            return Path(canonicalize_posix_path(str(resolved)))
        return resolved
    except (OSError, RuntimeError):
        if strict:
            raise
        return path.absolute()


def _loop_worktree_root(cwd: Path, loop_home: Path) -> Path | None:
    if not cwd.is_relative_to(loop_home):
        return None
    rel = cwd.relative_to(loop_home).parts
    if len(rel) >= 4 and rel[0].lower() == "work":
        return loop_home.joinpath(*rel[:4])
    return None


def _is_home(root: Path, home: Path | None) -> bool:
    return home is not None and (root == home or _norm_path(root / ".xxn-loop") == home)


def _ancestors(start: Path, home: Path | None) -> Iterator[Path]:
    stop = None
    if home and start.is_relative_to(home):
        stop = _loop_worktree_root(start, home)
        if stop is None:
            return
    for root in (start, *start.parents):
        yield root
        if root == stop or _is_home(root, home):
            break


def find_git_checkout_root(repo_or_cwd: str | Path, *, loop_home: Path | None = None) -> Path | None:
    """Stop at the nearest Git marker, including a damaged pointer, or the Loop work boundary."""
    home = _norm_path(loop_home) if loop_home else None
    for root in _ancestors(_norm_path(Path(repo_or_cwd)), home):
        dot_git = root / ".git"
        if dot_git.exists() or dot_git.is_symlink():
            return root
    return None


def discover_repo_dir(cwd: str | Path, loop_home: Path | None) -> Path | None:
    """Also support local settings in non-Git folders, without crossing a checkout boundary."""
    home = _norm_path(loop_home) if loop_home else None
    for root in _ancestors(_norm_path(Path(cwd)), home):
        if _is_home(root, home):
            return None
        settings = root / ".xxn-loop"
        redact = settings / "redact.yaml"
        if redact.exists() or redact.is_symlink() or settings.is_symlink():
            return root
        if any((settings / name).is_file() for name in ("preferences.yaml", "hints.md", "hints.local.md")):
            return root
        marker = root / ".git"
        if marker.exists() or marker.is_symlink():
            return root if marker.is_file() or marker.is_symlink() else None
    return None


def _pointer(path: Path, prefix: str = "") -> Path:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"Git 指针不是普通文件：{path}")
    raw = path.read_text(encoding="utf-8-sig").strip()
    value = raw.removeprefix(prefix).strip()
    if not raw.startswith(prefix) or not value or "\n" in value:
        raise ValueError(f"Git 指针无效：{path}")
    if os.name != "nt" and PureWindowsPath(value).drive:
        raise ValueError(f"无法解析其他系统的 Git 路径：{path}")
    target = path.parent / value
    if os.name != "nt" and "\\" in value and not target.exists():
        target = path.parent / value.replace("\\", "/")
    return _norm_path(target, strict=True)


def _matches_common(root: Path, common: Path) -> bool:
    marker = root / ".git"
    if marker.is_dir():
        return _norm_path(marker, strict=True) == common
    return marker.is_file() and _pointer(marker, "gitdir:") == common


def _mapped_main(common: Path, home: Path | None) -> Path | None:
    """A separate Git directory has no implied parent checkout. Verify the mapped .git pointer."""
    config = _CONFIG_PATH.get() or os.environ.get("LOOP_CONFIG", "").strip()
    if config:
        path = Path(config)
    elif home:
        path = home / ".loop-config.json"
    else:
        return None
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    for _, root in discover_mapped_repo_dirs(data):
        try:
            if _matches_common(root, common):
                return _norm_path(root, strict=True)
        except (OSError, ValueError, RuntimeError):
            continue
    return None


def resolve_main_checkout_dir(root: str | Path, *, loop_home: Path | None = None) -> Path | None:
    """Validate both ends of the worktree link before trusting the shared Git directory."""
    root = _norm_path(Path(root))
    marker = root / ".git"
    try:
        mode = marker.lstat().st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISDIR(mode):
        return None
    admin = _pointer(marker, "gitdir:")
    if not (admin / "HEAD").is_file():
        raise ValueError(f"Git 管理目录无效：{admin}")
    link = admin / "commondir"
    if admin.parent.name != "worktrees" and not link.exists() and not link.is_symlink():
        if not (admin / "config").is_file():
            raise ValueError(f"Git 管理目录缺少配置：{admin}")
        return None  # submodule or main checkout using --separate-git-dir
    common = _pointer(link)
    if admin.parent != common / "worktrees" or _pointer(admin / "gitdir") != marker:
        raise ValueError(f"Git 工作树与主检出不匹配：{root}")
    worktree, bare = _inspect_common_dir_config(common, strict=True)
    if bare:
        return None
    if worktree:
        main = _norm_path(Path(worktree), strict=True)
    elif common.name.lower() == ".git":
        main = common.parent
    else:
        main = _mapped_main(common, loop_home)
    home = _norm_path(loop_home) if loop_home else None
    if not main or not _matches_common(main, common) or _is_home(main, home):
        raise ValueError(f"无法确认工作树的主检出：{root}")
    return main


def resolve_repo_dot_loop_files(
    repo_or_cwd: str | Path, rel_path: str | Path, *, loop_home: Path | None = None, strict: bool = True,
) -> list[Path]:
    """Ordered candidates, including absent files. Leave final symlinks intact for strict readers."""
    rel = PureWindowsPath(rel_path)
    if rel.anchor or not rel.parts or ".." in rel.parts:
        raise ValueError(f"仓内配置必须使用相对路径：{rel_path}")
    home = _norm_path(loop_home) if loop_home else None
    start = _norm_path(Path(repo_or_cwd))
    root = find_git_checkout_root(start, loop_home=home) or start
    paths = [] if _is_home(root, home) else [root / ".xxn-loop" / rel_path]
    try:
        main = resolve_main_checkout_dir(root, loop_home=home)
    except (OSError, ValueError, RuntimeError):
        if strict:
            raise
        main = None
    if main and main != root:
        paths.append(main / ".xxn-loop" / rel_path)
    return paths


def resolve_repo_dot_loop_file(
    repo_or_cwd: str | Path | None, rel_path: str | Path, *, loop_home: Path | None = None,
) -> Path | None:
    """Prefer a local file. Keep the local diagnostic path if neither checkout has it."""
    if repo_or_cwd is None:
        return None
    paths = resolve_repo_dot_loop_files(repo_or_cwd, rel_path, loop_home=loop_home, strict=False)
    return next((p for p in paths if p.is_file()), paths[0] if paths else None)


def hints_sources(repo: Path | None, home: Path | None) -> list[tuple[str, str, str, Path | None]]:
    """Stable JSON key, display name, logical path and actual file in bundle order."""
    result = []
    for key, label, name in (("repo", "仓库", "hints.md"), ("repo_local", "本机分仓", "hints.local.md")):
        path = resolve_repo_dot_loop_file(repo, name, loop_home=home)
        result.append((key, label, f".xxn-loop/{name}", path))
    result.append(("personal", "个人", "<loop_home>/hints.md", home / "hints.md" if home else None))
    return result


def repo_value(entries: Mapping[str, Any], name: str) -> Any:
    if name in entries:
        return entries[name]
    return next((v for k, v in entries.items() if str(k).strip().casefold() == name.casefold()), None)


def lookup_repo_dir_in_config(config: Mapping[str, Any], repo_name: str) -> Path | None:
    repo_dirs = config.get("repo_dirs")
    if isinstance(repo_dirs, Mapping):
        mapped = repo_value(repo_dirs, repo_name)
        if isinstance(mapped, str) and mapped.strip():
            return Path(mapped.strip())
    repos_cfg = config.get("repos_config")
    if isinstance(repos_cfg, Mapping):
        rcfg = repo_value(repos_cfg, repo_name)
        if isinstance(rcfg, Mapping):
            for key in ("local_path", "path", "dir"):
                val = rcfg.get(key)
                if isinstance(val, str) and val.strip():
                    return Path(val.strip())
    return None


def _unique_config_repos(config: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(config, Mapping):
        return []
    listed = config.get("repos")
    entries = config.get("repos_config")
    names: dict[str, str] = {}
    for source in (listed if isinstance(listed, list) else (), entries if isinstance(entries, Mapping) else ()):
        for name in source:
            if isinstance(name, str) and name.strip():
                names.setdefault(name.strip().casefold(), name.strip())
    return list(names.values())


def discover_mapped_repo_dirs(config_data: Mapping[str, Any] | None) -> list[tuple[str, Path]]:
    """Collect mapped `(repo_name, Path)` entries from `repo_dirs` and `repos_config.*.(local_path|path|dir)` in deterministic order."""
    if not isinstance(config_data, Mapping):
        return []
    ordered_names = list(_unique_config_repos(config_data))
    for section_key in ("repo_dirs", "repos_config"):
        section = config_data.get(section_key)
        if isinstance(section, Mapping):
            for k in sorted(k for k in section.keys() if isinstance(k, str) and k.strip()):
                name = k.strip()
                if name not in ordered_names:
                    ordered_names.append(name)
    result: list[tuple[str, Path]] = []
    seen_paths: set[Path] = set()
    for name in ordered_names:
        mapped = lookup_repo_dir_in_config(config_data, name)
        if mapped is None:
            continue
        norm_path = _norm_path(mapped)
        if norm_path in seen_paths:
            continue
        seen_paths.add(norm_path)
        result.append((name, mapped))
    return result
