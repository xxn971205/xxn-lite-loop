from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .design_validate import ValidationError
from .forge import is_valid_git_branch_name

_FIELDS = {"base", "default_base", "test", "default_test", "release", "default_release"}
Rules = tuple[str, ...]


def _pattern(rule: str) -> str:
    return re.escape(rule).replace(r"\*", "[^/]*").replace(r"\?", "[^/]")


def matches_branch(rules: Rules, branch: str) -> bool:
    if branch.lower().startswith(("loop/", "loopwork/")) or not is_valid_git_branch_name(branch):
        return False
    return any(re.fullmatch(_pattern(rule), branch) for rule in rules)


@dataclass(frozen=True)
class TrackSpec:
    base: Rules
    test: Rules
    release: Rules
    default_base: str | None
    default_test: str | None
    default_release: str | None


@dataclass(frozen=True)
class RepoTracks:
    tracks: Mapping[str, TrackSpec]
    default_track: str | None

    def protects(self, branch: str) -> bool:
        return any(matches_branch(t.base + t.release + t.test, branch) for t in self.tracks.values())

    def is_test(self, branch: str) -> bool:
        return any(matches_branch(t.test, branch) for t in self.tracks.values())


def _rules(value: Any, path: str) -> Rules:
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list) or not items:
        raise ValidationError(f"{path} 必须为分支规则或非空规则列表")
    for rule in items:
        if (not isinstance(rule, str) or "**" in rule or "[" in rule or "]" in rule
                or not is_valid_git_branch_name(rule.replace("*", "x").replace("?", "x"))):
            raise ValidationError(f"{path} 非法分支规则 {rule!r}")
        seg0_re = re.compile(_pattern(rule.split("/", 1)[0]), re.IGNORECASE)
        if seg0_re.fullmatch("loop") or seg0_re.fullmatch("loopwork"):
            raise ValidationError(f"{path} 规则 {rule!r} 与 loop 或 loopwork 保留命名空间相交")
    return tuple(items)


def _spec(raw: Any, path: str) -> TrackSpec:
    if not isinstance(raw, Mapping):
        raise ValidationError(f"{path} 必须为轨道配置对象")
    unknown = raw.keys() - _FIELDS
    if unknown:
        raise ValidationError(f"{path} 未知字段 {unknown}")
    base = _rules(raw.get("base"), f"{path}.base")
    test = _rules(raw["test"], f"{path}.test") if raw.get("test") is not None else ()
    release = _rules(raw["release"], f"{path}.release") if "release" in raw else base

    def default(key: str, rules: Rules) -> str | None:
        if key not in raw:
            if key == "default_base" and len(base) == 1 and is_valid_git_branch_name(base[0]):
                return base[0]
            return None
        branch = raw[key]
        if not isinstance(branch, str) or not matches_branch(rules, branch):
            raise ValidationError(f"{path}.{key} 必须为命中对应规则的确定分支名")
        return branch

    return TrackSpec(base, test, release, default("default_base", base),
                     default("default_test", test), default("default_release", release))


def parse_repo_tracks(entry: Mapping[str, Any], *, repo: str = "") -> RepoTracks:
    path = f"repos_config.{repo}" if repo else "repos_config"
    if "tracks" not in entry and "default_track" not in entry:
        return RepoTracks({}, None)
    raw = entry.get("tracks")
    if not isinstance(raw, Mapping) or not raw:
        raise ValidationError(f"{path}.tracks 必须是非空对象，default_track 需要先声明 tracks")
    tracks: dict[str, TrackSpec] = {}
    seen: set[str] = set()
    for name, spec in raw.items():
        if not isinstance(name, str) or not name.strip() or name.strip().casefold() in seen:
            raise ValidationError(f"{path}.tracks 轨道名须非空且忽略大小写唯一，收到 {name!r}")
        seen.add(name.strip().casefold())
        tracks[name] = _spec(spec, f"{path}.tracks.{name}")
    if "default_track" in entry:
        default = entry["default_track"]
        if not isinstance(default, str) or default not in tracks:
            raise ValidationError(f"{path}.default_track 必须指定已声明的轨道")
    else:
        default = next(iter(tracks)) if len(tracks) == 1 else None
    return RepoTracks(tracks, default)
