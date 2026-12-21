from __future__ import annotations

import argparse
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from .config_schema import _unique_config_repos, normalize_repo_groups
from .schema import ValidationError
from .session_context import classify_path_context
from .telemetry_metrics import sanitize_session_telemetry, session_repos


@dataclass(frozen=True)
class QuotaBucket:
    kind: Literal["group", "repo"]
    key: str
    label: str = field(compare=False)

    @property
    def display_name(self) -> str:
        return f"工程组 {self.label}" if self.kind == "group" else f"单仓 {self.label}"


def resolve_quota_buckets(repos: Iterable[str], config: Mapping[str, Any]) -> tuple[QuotaBucket, ...]:
    by_repo: dict[str, list[QuotaBucket]] = {}
    for name, members in normalize_repo_groups(config).items():
        bucket = QuotaBucket("group", name.casefold(), name)
        for member in members:
            by_repo.setdefault(member.casefold(), []).append(bucket)

    registered = {r.casefold(): r for r in _unique_config_repos(config)}
    buckets = []
    for repo in repos:
        slug = repo.strip()
        key = slug.casefold()
        if key in by_repo:
            buckets.extend(by_repo[key])
        else:
            buckets.append(QuotaBucket("repo", key, registered.get(key, slug)))
    return tuple(dict.fromkeys(buckets))


@dataclass(frozen=True)
class RepoScope:
    repos: tuple[str, ...] = ()
    group: str | None = None

    def contains(self, ref: str) -> bool:
        return not self.repos or ref.partition("#")[0].casefold() in (r.casefold() for r in self.repos)

    def key(self, issue: str | None) -> str:
        if issue:
            return "issue:" + issue.casefold()
        if self.group:
            return "group:" + self.group.casefold()
        if self.repos:
            return "repos:" + ",".join(sorted(r.casefold() for r in self.repos))
        return "global"

    def includes_session(
        self, session: Mapping[str, Any], repo_groups: Mapping[str, Iterable[str]] | None = None,
    ) -> bool:
        if self.group and repo_groups is None:
            repo_groups = {self.group: self.repos}
        repos = session_repos(sanitize_session_telemetry(session), repo_groups)
        return repos is not None and (not repos or any(self.contains(repo) for repo in repos))


def resolve_repo_scope(args: argparse.Namespace, config: Mapping[str, Any]) -> RepoScope:
    group = getattr(args, "group", None)
    raw = getattr(args, "scope_repos", None)
    if group is not None:
        groups = normalize_repo_groups(config)
        name = next((g for g in groups if g.casefold() == group.strip().casefold()), None)
        if name is None:
            raise ValidationError(f"未登记的工程组：{group!r}")
        scope = RepoScope(tuple(groups[name]), name)
    elif raw:
        registered = {r.casefold(): r for r in _unique_config_repos(config)}
        selected = []
        for arg in raw:
            for part in arg.split(","):
                slug = part.strip()
                if slug == ".":
                    ctx = classify_path_context(os.getcwd(), config=config)
                    slug = ctx.part_repo or (ctx.issue_ref or "").partition("#")[0]
                    if not slug:
                        raise ValidationError("--repo . 无法识别当前仓库，请在已登记主检出或已认领工作目录运行")
                if slug.casefold() not in registered:
                    raise ValidationError(f"--repo 仓库未登记：{slug!r}")
                selected.append(registered[slug.casefold()])
        scope = RepoScope(tuple(dict.fromkeys(selected)))
    else:
        return RepoScope()
    issues = getattr(args, "issue", None) or ()
    if any(not scope.contains(ref.strip()) for ref in ([issues] if isinstance(issues, str) else issues)):
        raise ValidationError("--issue 不在指定仓库范围内")
    return scope
