"""Pure-stdlib version comparison, changelog parsing, offline cache reading, and skill drift checks."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import total_ordering
from pathlib import Path
from typing import Any, Literal

from . import __version__
from .file_locks import atomic_write_text
from .paths import active_loop_home, is_windows_style_path

__all__ = [
    "DEFAULT_RELEASE_REPO", "ENV_NO_UPDATE_CHECK", "ENV_SKILL_ROOTS", "ENV_UPDATE_API_URL",
    "LEGACY_V2_SUBDIRS", "UPDATE_CACHE_FILENAME", "UPDATE_CACHE_TTL_SECONDS", "ReleaseEntry",
    "SemVer", "SkillDrift", "UpdateSummary", "bundled_asset_path", "default_skill_roots",
    "detect_installed_skill_version", "expand_user_path", "fetch_github_releases",
    "filter_releases_range", "format_install_target_command", "format_update_notice_lines", "inspect_skill_drifts",
    "is_newer_version", "load_bundled_changelog", "parse_changelog_md", "parse_version",
    "read_update_summary", "refresh_update_cache", "update_cache_path", "write_update_cache",
]

DEFAULT_RELEASE_REPO = "xxn971205/xxn-lite-loop"
ENV_NO_UPDATE_CHECK = "XXN_LOOP_NO_UPDATE_CHECK"
ENV_UPDATE_API_URL = "XXN_LOOP_UPDATE_API_URL"
ENV_SKILL_ROOTS = "XXN_LOOP_SKILL_ROOTS"
LEGACY_V2_SUBDIRS: tuple[str, ...] = ("references", "scripts", "hooks")
UPDATE_CACHE_FILENAME = "update-check.json"
UPDATE_CACHE_TTL_SECONDS = 86400
_COMPAT_SKILL_PARENT_DIRS: tuple[str, ...] = (".claude",)

_SEMVER_RE = re.compile(
    r"^[vV]?(\d+)\.(\d+)\.(\d+)"
    r"(?:(?:-([0-9A-Za-z][0-9A-Za-z.-]*))|((?:a|b|rc|alpha|beta|dev)[0-9A-Za-z.-]*))?"
    r"(?:\+[0-9A-Za-z.-]+)?$"
)
_CHANGELOG_H2_RE = re.compile(r"^##\s+\[(v?[^\]]+)\](?:\s*-\s*(\d{4}-\d{2}-\d{2}))?\s*$")
_H2_ANY_RE = re.compile(r"^##\s+")
_SKILL_TITLE_VER_RE = re.compile(r"^\s*#\s+xxn-lite-loop\s+\(\s*v([^)\s]+)\s*\)\s*$")
_DISABLED_ENV_VALUES = frozenset({"1", "true", "yes", "on"})


def _pre_sort_key(pre: str) -> tuple[tuple[int, int | str], ...]:
    return tuple(
        (0, int(seg)) if (seg.isascii() and seg.isdigit()) else (1, seg.lower())
        for seg in pre.split(".")
    )


@total_ordering
@dataclass(frozen=True)
class SemVer:
    major: int
    minor: int
    patch: int
    pre: str | None = None

    def _sort_key(self) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
        if self.pre is None:
            return (self.major, self.minor, self.patch, 1, ())
        return (self.major, self.minor, self.patch, 0, _pre_sort_key(self.pre))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._sort_key() == other._sort_key()

    def __hash__(self) -> int:
        return hash(self._sort_key())

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._sort_key() < other._sort_key()


def parse_version(raw: str) -> SemVer | None:
    if not isinstance(raw, str):
        return None
    match = _SEMVER_RE.match(raw.strip())
    if not match:
        return None
    pre_raw = match.group(4) or match.group(5)
    return SemVer(int(match.group(1)), int(match.group(2)), int(match.group(3)), pre_raw.lower() if pre_raw else None)


def _strip_v_prefix(raw: str) -> str:
    cleaned = raw.strip()
    return cleaned[1:] if cleaned[:1] in {"v", "V"} else cleaned


def is_newer_version(candidate: str, current: str) -> bool:
    cand, curr = parse_version(candidate), parse_version(current)
    return cand is not None and curr is not None and cand > curr


@dataclass(frozen=True)
class ReleaseEntry:
    version: str
    date: str | None
    summary_md: str
    url: str | None
    source: Literal["remote_release", "bundled_changelog"]

    def to_dict(self) -> dict[str, Any]:
        return {"version": self.version, "date": self.date, "summary_md": self.summary_md, "url": self.url, "source": self.source}


@dataclass(frozen=True)
class SkillDrift:
    root: str
    installed_version: str | None
    cli_version: str
    status: Literal["ok", "drift", "missing", "unknown", "legacy"]
    legacy_entries: tuple[str, ...] = ()
    manual_cleanup_reason: Literal["symlink", "git_checkout"] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "root": self.root,
            "installed_version": self.installed_version,
            "cli_version": self.cli_version,
            "status": self.status,
        }
        if self.legacy_entries:
            payload["legacy_entries"] = list(self.legacy_entries)
        if self.manual_cleanup_reason is not None:
            payload["manual_cleanup_reason"] = self.manual_cleanup_reason
        return payload


@dataclass(frozen=True)
class UpdateSummary:
    current_version: str
    latest_version: str | None
    update_available: bool
    checked_at: str | None
    cache_stale: bool
    release_url: str | None
    skill_drifts: tuple[SkillDrift, ...]
    releases_since_current: tuple[ReleaseEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "current_version": self.current_version, "latest_version": self.latest_version,
            "update_available": self.update_available, "checked_at": self.checked_at,
            "cache_stale": self.cache_stale, "release_url": self.release_url,
            "skill_drifts": [item.to_dict() for item in self.skill_drifts],
            "releases_since_current": [item.to_dict() for item in self.releases_since_current],
        }


def bundled_asset_path(filename: str) -> Path | None:
    if not filename or "/" in filename or "\\" in filename or filename in {".", ".."}:
        return None
    here = Path(__file__).resolve()
    packaged = here.parent / "assets" / filename
    if packaged.is_file():
        return packaged
    editable = here.parents[2] / filename
    return editable if editable.is_file() else None


def parse_changelog_md(text: str) -> tuple[ReleaseEntry, ...]:
    if not text:
        return ()
    entries: list[tuple[SemVer, ReleaseEntry]] = []
    cur_ver: str | None = None
    cur_sv: SemVer | None = None
    cur_date: str | None = None
    cur_lines: list[str] = []

    def _flush() -> None:
        if cur_ver is not None and cur_sv is not None:
            entries.append((cur_sv, ReleaseEntry(cur_ver, cur_date, "\n".join(cur_lines).strip(), None, "bundled_changelog")))

    for line in text.replace("\r\n", "\n").splitlines():
        m = _CHANGELOG_H2_RE.match(line)
        if m:
            _flush()
            raw_ver = m.group(1).strip()
            parsed = parse_version(raw_ver)
            cur_ver, cur_sv, cur_date, cur_lines = (
                (_strip_v_prefix(raw_ver), parsed, m.group(2), []) if parsed is not None else (None, None, None, [])
            )
            continue
        if _H2_ANY_RE.match(line):
            _flush()
            cur_ver, cur_sv, cur_date, cur_lines = None, None, None, []
            continue
        if cur_ver is not None:
            cur_lines.append(line)
    _flush()
    entries.sort(key=lambda pair: pair[0], reverse=True)
    return tuple(entry for _, entry in entries)


def load_bundled_changelog() -> tuple[ReleaseEntry, ...]:
    path = bundled_asset_path("CHANGELOG.md")
    if path is None:
        return ()
    try:
        return parse_changelog_md(path.read_text(encoding="utf-8"))
    except OSError:
        return ()


def filter_releases_range(
    entries: Sequence[ReleaseEntry],
    *,
    from_version: str | None = None,
    to_version: str | None = None,
) -> tuple[ReleaseEntry, ...]:
    from_sv = parse_version(from_version) if from_version is not None else None
    if from_version is not None and from_sv is None:
        raise ValueError(f"非法起始版本号: {from_version!r}")
    to_sv = parse_version(to_version) if to_version is not None else None
    if to_version is not None and to_sv is None:
        raise ValueError(f"非法目标版本号: {to_version!r}")

    ranked: list[tuple[SemVer, ReleaseEntry]] = []
    for item in entries:
        sv = parse_version(item.version)
        if sv is None:
            continue
        if (from_sv is not None and not (sv > from_sv)) or (to_sv is not None and not (sv <= to_sv)):
            continue
        ranked.append((sv, item))
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    return tuple(entry for _, entry in ranked)


def detect_installed_skill_version(skill_md_path: Path) -> str | None:
    if not skill_md_path.is_file():
        return None
    try:
        with skill_md_path.open("r", encoding="utf-8", errors="replace") as fh:
            for _ in range(20):
                line = fh.readline()
                if not line:
                    break
                m = _SKILL_TITLE_VER_RE.match(line)
                if m and parse_version(m.group(1).strip()) is not None:
                    return _strip_v_prefix(m.group(1))
    except OSError:
        return None
    return None


def _resolve_home_dir(env_map: Mapping[str, str]) -> Path:
    raw = (env_map.get("USERPROFILE") or env_map.get("HOME")) if os.name == "nt" else (env_map.get("HOME") or env_map.get("USERPROFILE"))
    return Path(raw) if raw else Path.home()


def expand_user_path(raw: str, env_map: Mapping[str, str]) -> Path:
    cleaned = raw.strip()
    if cleaned == "~":
        return _resolve_home_dir(env_map)
    if cleaned.startswith("~/") or cleaned.startswith("~\\"):
        return _resolve_home_dir(env_map) / cleaned[2:]
    return Path(cleaned)


def default_skill_roots(*, env: Mapping[str, str] | None = None) -> tuple[Path, ...]:
    env_map = os.environ if env is None else env
    raw_roots = (env_map.get(ENV_SKILL_ROOTS) or "").strip()
    if raw_roots:
        roots: list[Path] = []
        seen: set[str] = set()
        for part in raw_roots.split(os.pathsep):
            seg = part.strip()
            if not seg:
                continue
            resolved = expand_user_path(seg, env_map)
            if str(resolved) not in seen:
                seen.add(str(resolved))
                roots.append(resolved)
        if roots:
            return tuple(roots)
    home = _resolve_home_dir(env_map)
    default_roots: list[Path] = [home / ".agents" / "skills"]
    seen_default: set[str] = {str(default_roots[0])}
    for parent_name in _COMPAT_SKILL_PARENT_DIRS:
        parent_dir = home / parent_name
        if parent_dir.is_dir():
            candidate = parent_dir / "skills"
            if str(candidate) not in seen_default:
                seen_default.add(str(candidate))
                default_roots.append(candidate)
    return tuple(default_roots)


def _detect_protected_main_skill_reason(main_dir: Path) -> Literal["symlink", "git_checkout"] | None:
    if main_dir.is_symlink():
        return "symlink"
    if os.path.lexists(main_dir / ".git"):
        return "git_checkout"
    return None


def inspect_skill_drifts(skill_roots: Sequence[Path], *, cli_version: str = __version__) -> tuple[SkillDrift, ...]:
    cli_sv, cli_norm = parse_version(cli_version), _strip_v_prefix(cli_version)
    drifts: list[SkillDrift] = []
    for root in skill_roots:
        root_path = Path(root)
        main_dir = root_path / "xxn-lite-loop"
        skill_md = main_dir / "SKILL.md"
        legacy_entries = (
            tuple(sub for sub in LEGACY_V2_SUBDIRS if os.path.lexists(main_dir / sub))
            if main_dir.is_dir()
            else ()
        )
        if legacy_entries:
            installed = detect_installed_skill_version(skill_md) if skill_md.is_file() else None
            drifts.append(SkillDrift(
                str(root_path),
                installed,
                cli_norm,
                "legacy",
                legacy_entries=legacy_entries,
                manual_cleanup_reason=_detect_protected_main_skill_reason(main_dir),
            ))
            continue
        if not skill_md.is_file():
            drifts.append(SkillDrift(str(root_path), None, cli_norm, "missing"))
            continue
        installed = detect_installed_skill_version(skill_md)
        if installed is None:
            drifts.append(SkillDrift(str(root_path), None, cli_norm, "unknown"))
            continue
        inst_sv = parse_version(installed)
        same = (inst_sv == cli_sv) if (inst_sv is not None and cli_sv is not None) else (installed == cli_norm)
        drifts.append(SkillDrift(str(root_path), installed, cli_norm, "ok" if same else "drift"))
    return tuple(drifts)


def update_cache_path(loop_home: str | Path | None = None, *, env: Mapping[str, str] | None = None) -> Path | None:
    home_str: str | None = str(loop_home).strip() if loop_home is not None else None
    if home_str is None:
        try:
            home_str = active_loop_home(env=env)
        except ValueError:
            return None
    if not home_str or (os.name != "nt" and is_windows_style_path(home_str)):
        return None
    return Path(home_str) / UPDATE_CACHE_FILENAME


def _parse_iso_timestamp(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).timestamp()


def _parse_cached_entries(raw_items: Any) -> tuple[ReleaseEntry, ...]:
    if not isinstance(raw_items, list):
        return ()
    out: list[ReleaseEntry] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        raw_ver = item.get("version")
        if not isinstance(raw_ver, str) or parse_version(raw_ver) is None:
            continue
        source: Literal["remote_release", "bundled_changelog"] = (
            "bundled_changelog" if item.get("source") == "bundled_changelog" else "remote_release"
        )
        raw_date, raw_url = item.get("date"), item.get("url")
        out.append(ReleaseEntry(
            version=_strip_v_prefix(raw_ver),
            date=str(raw_date) if isinstance(raw_date, str) and raw_date else None,
            summary_md=str(item.get("summary_md") or ""),
            url=str(raw_url) if isinstance(raw_url, str) and raw_url else None,
            source=source,
        ))
    return tuple(out)


def _build_summary(
    *,
    cli_version: str,
    latest_version: str | None,
    checked_at: str | None,
    cache_stale: bool,
    release_url: str | None,
    entries: Sequence[ReleaseEntry],
    skill_roots: Sequence[Path],
) -> UpdateSummary:
    cli_norm = _strip_v_prefix(cli_version)
    drifts = inspect_skill_drifts(skill_roots, cli_version=cli_norm)
    since_current = filter_releases_range(entries, from_version=cli_norm) if parse_version(cli_norm) else ()
    return UpdateSummary(
        current_version=cli_norm,
        latest_version=latest_version,
        update_available=bool(latest_version and is_newer_version(latest_version, cli_norm)),
        checked_at=checked_at,
        cache_stale=cache_stale,
        release_url=release_url,
        skill_drifts=drifts,
        releases_since_current=since_current,
    )


def read_update_summary(
    *,
    loop_home: str | Path | None = None,
    skill_roots: Sequence[Path] | None = None,
    cli_version: str = __version__,
    env: Mapping[str, str] | None = None,
    now: float | None = None,
) -> UpdateSummary:
    eff_env = os.environ if env is None else env
    eff_now = time.time() if now is None else float(now)
    roots = tuple(skill_roots) if skill_roots is not None else default_skill_roots(env=eff_env)
    latest_version: str | None = None
    checked_at: str | None = None
    cache_stale = True
    release_url: str | None = None
    cached_entries: tuple[ReleaseEntry, ...] = ()

    cache_file = update_cache_path(loop_home=loop_home, env=eff_env)
    if cache_file is not None and cache_file.is_file():
        try:
            raw = json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raw = None
        if isinstance(raw, dict):
            raw_checked = raw.get("checked_at")
            checked_ts = _parse_iso_timestamp(raw_checked)
            if checked_ts is not None and isinstance(raw_checked, str):
                checked_at = raw_checked.strip()
                cache_stale = (eff_now - checked_ts) >= UPDATE_CACHE_TTL_SECONDS
            raw_latest = raw.get("latest_version")
            if isinstance(raw_latest, str) and parse_version(raw_latest) is not None:
                latest_version = _strip_v_prefix(raw_latest)
            raw_url = raw.get("release_url")
            if isinstance(raw_url, str) and raw_url.strip():
                release_url = raw_url.strip()
            cached_entries = _parse_cached_entries(raw.get("releases"))

    return _build_summary(
        cli_version=cli_version, latest_version=latest_version, checked_at=checked_at,
        cache_stale=cache_stale, release_url=release_url, entries=cached_entries, skill_roots=roots,
    )


def format_install_target_command(root: str) -> str:
    quoted = subprocess.list2cmdline([root]) if os.name == "nt" else shlex.quote(root)
    return f"loop-install --target {quoted}"


def format_update_notice_lines(summary: UpdateSummary | Mapping[str, Any] | None) -> list[str]:
    if summary is None:
        return []
    if isinstance(summary, UpdateSummary):
        update_avail, latest, current = summary.update_available, summary.latest_version, summary.current_version
        drifts: Sequence[Mapping[str, Any]] = tuple(d.to_dict() for d in summary.skill_drifts)
    else:
        update_avail = bool(summary.get("update_available"))
        latest = summary.get("latest_version")
        current = str(summary.get("current_version") or __version__)
        raw_drifts = summary.get("skill_drifts")
        drifts = [d for d in raw_drifts if isinstance(d, Mapping)] if isinstance(raw_drifts, list) else ()

    lines: list[str] = []
    if update_avail and latest:
        lines.append(
            f"提示：发现新版本 v{latest}（当前 v{current}），可运行 loop-install --changelog 查看更新，或 loop-install --upgrade --dry-run 预览升级。"
        )
    for drift in drifts:
        status = drift.get("status")
        root = str(drift.get("root") or "")
        if status == "drift":
            inst = str(drift.get("installed_version") or "")
            cli_v = str(drift.get("cli_version") or current)
            lines.append(
                f"提示：技能目录 {root} 中的主技能版本（v{inst}）与当前命令行版本（v{cli_v}）不一致，可运行 {format_install_target_command(root)} 同步技能。"
            )
        elif status == "legacy":
            raw_entries = drift.get("legacy_entries")
            entries_txt = (
                "、".join(str(x) for x in raw_entries if isinstance(x, str) and x)
                if isinstance(raw_entries, (list, tuple))
                else ""
            )
            entries_hint = f"（检测到 {entries_txt}）" if entries_txt else ""
            manual_reason = drift.get("manual_cleanup_reason")
            if manual_reason == "symlink":
                lines.append(
                    f"提示：技能目录 {root} 中的主技能仍含旧版 v2 残留目录{entries_hint}，且目标主技能目录是符号链接，安装器不会自动覆盖或清理，请手动清理旧目录并更新指向内容。"
                )
            elif manual_reason == "git_checkout":
                lines.append(
                    f"提示：技能目录 {root} 中的主技能仍含旧版 v2 残留目录{entries_hint}，且目标主技能目录是 Git 检出，安装器不会自动覆盖或清理，请手动清理旧目录或更新该仓库。"
                )
            else:
                lines.append(
                    f"提示：技能目录 {root} 中的主技能仍含旧版 v2 残留目录{entries_hint}，可运行 {format_install_target_command(root)} 清理旧目录并同步技能。"
                )
    return lines


def fetch_github_releases(
    *,
    repo: str = DEFAULT_RELEASE_REPO,
    timeout_s: float = 4.0,
    opener: Callable[..., Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[tuple[ReleaseEntry, ...], str | None]:
    eff_env = os.environ if env is None else env
    if (eff_env.get(ENV_NO_UPDATE_CHECK) or "").strip().lower() in _DISABLED_ENV_VALUES:
        return (), f"已通过 {ENV_NO_UPDATE_CHECK} 禁用联网检查"

    import urllib.error
    import urllib.parse
    import urllib.request

    api_url = (eff_env.get(ENV_UPDATE_API_URL) or "").strip() or f"https://api.github.com/repos/{repo}/releases?per_page=20"
    parsed_url = urllib.parse.urlparse(api_url)
    if parsed_url.scheme.lower() not in {"http", "https"} or not parsed_url.netloc:
        return (), f"更新检查接口地址无效: {api_url!r}"

    req = urllib.request.Request(
        api_url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": f"xxn-lite-loop/{__version__}"},
    )
    try:
        with (opener or urllib.request.urlopen)(req, timeout=timeout_s) as resp:
            raw_bytes = resp.read()
        payload = json.loads(raw_bytes.decode("utf-8", errors="replace") if isinstance(raw_bytes, bytes) else str(raw_bytes))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
        return (), f"检查远端更新失败（已跳过联网检查）：{exc}"

    if isinstance(payload, dict) and "tag_name" in payload:
        items: list[Any] = [payload]
    elif isinstance(payload, list):
        items = payload
    else:
        return (), "远端发布列表格式异常"

    ranked: list[tuple[SemVer, ReleaseEntry]] = []
    for item in items:
        if not isinstance(item, dict) or item.get("draft") or item.get("prerelease"):
            continue
        raw_tag = str(item.get("tag_name") or "").strip()
        sv = parse_version(raw_tag)
        if sv is None:
            continue
        pub_raw = str(item.get("published_at") or "").strip()
        ranked.append((sv, ReleaseEntry(
            version=_strip_v_prefix(raw_tag),
            date=pub_raw[:10] if len(pub_raw) >= 10 else None,
            summary_md=str(item.get("body") or "").strip(),
            url=str(item.get("html_url") or "").strip() or None,
            source="remote_release",
        )))
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    return tuple(entry for _, entry in ranked), None


def write_update_cache(
    entries: Sequence[ReleaseEntry],
    *,
    loop_home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    now: float | None = None,
    repo: str = DEFAULT_RELEASE_REPO,
) -> Path | None:
    cache_file = update_cache_path(loop_home=loop_home, env=env)
    if cache_file is None:
        return None
    ordered = filter_releases_range(entries)
    latest = ordered[0] if ordered else None
    checked_at = datetime.fromtimestamp(time.time() if now is None else float(now), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "schema_version": 1, "repo": repo, "checked_at": checked_at,
        "latest_version": latest.version if latest is not None else None,
        "release_url": latest.url if latest is not None else None,
        "releases": [entry.to_dict() for entry in ordered[:20]],
    }
    atomic_write_text(cache_file, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return cache_file


def refresh_update_cache(
    *,
    loop_home: str | Path | None = None,
    skill_roots: Sequence[Path] | None = None,
    cli_version: str = __version__,
    repo: str = DEFAULT_RELEASE_REPO,
    timeout_s: float = 4.0,
    opener: Callable[..., Any] | None = None,
    env: Mapping[str, str] | None = None,
    now: float | None = None,
    write_cache: bool = True,
) -> tuple[UpdateSummary, str | None]:
    eff_env = os.environ if env is None else env
    eff_now = time.time() if now is None else float(now)
    entries, warning = fetch_github_releases(repo=repo, timeout_s=timeout_s, opener=opener, env=eff_env)
    if warning is not None:
        return read_update_summary(loop_home=loop_home, skill_roots=skill_roots, cli_version=cli_version, env=eff_env, now=eff_now), warning

    write_warning: str | None = None
    if write_cache:
        try:
            write_update_cache(entries, loop_home=loop_home, env=eff_env, now=eff_now, repo=repo)
        except OSError as exc:
            write_warning = f"写入更新缓存失败（不影响本次检查结果）：{exc}"

    ordered = filter_releases_range(entries)
    latest = ordered[0] if ordered else None
    roots = tuple(skill_roots) if skill_roots is not None else default_skill_roots(env=eff_env)
    checked_at = datetime.fromtimestamp(eff_now, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    summary = _build_summary(
        cli_version=cli_version,
        latest_version=latest.version if latest is not None else None,
        checked_at=checked_at,
        cache_stale=False,
        release_url=latest.url if latest is not None else None,
        entries=ordered,
        skill_roots=roots,
    )
    return summary, write_warning
