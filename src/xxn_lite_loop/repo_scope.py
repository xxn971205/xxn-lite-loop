from __future__ import annotations

import argparse
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from .config_schema import normalize_repo_groups
from .schema import ValidationError
from .session_context import classify_path_context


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

    registered = {r.strip().casefold(): r.strip() for r in config.get("repos", [])}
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

    def includes_session(self, session: Mapping[str, Any]) -> bool:
        refs = session.get("issue_scope")
        if not isinstance(refs, (str, list)) or not refs or refs == "*":
            return True
        return any(isinstance(ref, str) and self.contains(ref) for ref in ([refs] if isinstance(refs, str) else refs))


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
        registered = {r.casefold(): r for r in config.get("repos", [])}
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
    if args.issue and not scope.contains(args.issue):
        raise ValidationError("--issue 不在指定仓库范围内")
    return scope
