"""Forge factory, zero-config cold start, and Ch5 §5.10 multi-repo owner routing (Phase 3 PR 3B)."""

from __future__ import annotations

import argparse
import os
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal, Mapping, Sequence

from .config_schema import (
    CONFIG_LOCATION_HINT, _normalize_host_key, _unique_config_repos, resolve_issue_owner, validate_repos_config_flags,
)
from .forge import (
    BaselineBranchResult, ForgeCompatibility, PrCiVerdict, issue_since,
    TestMerge,
    ClosePrResult,
    ForgeAuthError,
    HostSessionStore,
    MergeResult,
    extract_pr_repo,
    parse_issue_ref,
)
from .forge_http import (
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    SubprocessRunner,
    run_readonly_bounded,
    validate_repo_slug,
)
from .forge_merge import lookup_repo_config, normalize_merge_method
from .forge_remote import RealForgeKind, RemoteRepoInfo, _infer_forge_from_host, parse_git_remote_url
from .paths import active_loop_home
from .schema import ValidationError
from .store import FakeForge
from .write_log import JsonlWriteLogStore, WriteLogStore, resolve_loop_storage_dir
from .write_ops import load_config

if TYPE_CHECKING:
    from .forge_github import GitHubForge
    from .forge_gitlab import GitLabForge

ForgeMode = Literal["fake", "github", "gitlab"]
_VALID_FORGE_FLAGS = frozenset({"auto", "fake", "github", "gitlab"})
_VALID_REAL_FORGES = frozenset({"github", "gitlab"})


@dataclass(frozen=True)
class RepoTargetConfig:
    """Resolved platform/host/owner settings for a single repository."""

    repo: str
    forge: RealForgeKind
    host: str
    scheme: str
    owner: str | None
    repo_config: Mapping[str, Any]


@dataclass(frozen=True)
class CliRuntime:
    """Wired CLI runtime dependencies for a single `loop` invocation."""

    mode: ForgeMode
    forge: Any
    host_store: HostSessionStore
    config: dict[str, Any]
    write_log: WriteLogStore


def detect_origin_remote(
    cwd: str | Path | None = None,
    *,
    runner: SubprocessRunner | None = None,
) -> RemoteRepoInfo | None:
    """Inspect `git remote get-url origin` in `cwd` (read-only, returns None if unavailable)."""
    exec_fn = runner or subprocess.run
    cmd = ["git", "remote", "get-url", "origin"]
    if cwd is not None:
        cmd = ["git", "-C", str(cwd), "remote", "get-url", "origin"]
    try:
        proc = exec_fn(cmd, capture_output=True, timeout=5.0, check=False)
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    raw = proc.stdout.decode("utf-8", errors="replace").strip() if isinstance(proc.stdout, bytes) else str(proc.stdout or "").strip()
    return parse_git_remote_url(raw)


def _extract_repo_hint_from_args(args: argparse.Namespace) -> str | None:
    """Extract a repo slug hint from CLI flags (`--repo`, `--issue`, `--brief`, `--ask`, `--action`)."""
    cmd = getattr(args, "cmd", None)
    if cmd != "pr":
        raw_repo = getattr(args, "repo", None)
        if isinstance(raw_repo, str) and raw_repo.strip():
            return raw_repo.strip()

    for attr in ("issue", "brief", "ask"):
        val = getattr(args, attr, None)
        if not isinstance(val, str) or not val.strip():
            continue
        head = val.strip().split(":", 1)[0]
        if "#" in head:
            try:
                repo, _ = parse_issue_ref(head)
                return repo
            except ValueError:
                pass

    raw_action = getattr(args, "action", None)
    if isinstance(raw_action, str) and ":" in raw_action:
        parts = raw_action.strip().split(":")
        if len(parts) >= 2 and "#" in parts[1]:
            try:
                repo, _ = parse_issue_ref(parts[1])
                return repo
            except ValueError:
                pass
    return None


def _default_host_for(kind: RealForgeKind) -> str:
    return "github.com" if kind == "github" else "gitlab.com"


def _normalize_real_forge_kind(raw: Any, *, field_desc: str) -> RealForgeKind:
    val = str(raw or "").strip().lower()
    if val not in _VALID_REAL_FORGES:
        raise ValidationError(f"{field_desc} 必须是 'github' 或 'gitlab'，收到 {raw!r}")
    return val  # type: ignore[return-value]


class MultiRepoForge(ForgeCompatibility):
    """Route issues and critical comments by issue repository, and PR/MR writes by code repository."""

    self_hydrated_prs: bool = False

    @property
    def _get_pr_checks_ambiguity(self) -> bool:
        return bool(self._unique_adapters) and all(
            getattr(a, "_get_pr_checks_ambiguity", False) for a in self._unique_adapters
        )

    def __init__(
        self,
        *,
        main_repo: str,
        default_adapter: GitHubForge | GitLabForge,
        repo_adapters: Mapping[str, GitHubForge | GitLabForge],
        repo_targets: Mapping[str, RepoTargetConfig],
        unowned_cross_repos: Sequence[str] = (),
    ) -> None:
        self.main_repo = main_repo
        self._default_adapter = default_adapter
        self._repo_adapters: dict[str, GitHubForge | GitLabForge] = dict(repo_adapters)
        self._repo_targets: dict[str, RepoTargetConfig] = dict(repo_targets)
        self._canonical = {name.casefold(): name for name in repo_adapters}
        self._unowned_cross_repos = frozenset(
            name.casefold() for name in unowned_cross_repos
        ) | frozenset(name.casefold() for name, target in repo_targets.items() if target.owner is None)
        self._unique_adapters: list[GitHubForge | GitLabForge] = []
        seen_ids: set[int] = set()
        for adapter in (default_adapter, *repo_adapters.values()):
            if id(adapter) not in seen_ids:
                seen_ids.add(id(adapter))
                self._unique_adapters.append(adapter)

    def _assert_write_owner_configured(self, repo: str, op: str) -> None:
        clean = repo.strip()
        if clean.casefold() in self._unowned_cross_repos:
            raise ForgeAuthError(
                f"跨平台/跨主机子仓 {clean!r} 未配置预期 owner，拒绝执行写入操作 {op}（B7）"
            )

    @property
    def main_adapter(self) -> GitHubForge | GitLabForge:
        return self._repo_adapters.get(self.main_repo, self._default_adapter)

    def adapter_for_repo(self, repo: str) -> GitHubForge | GitLabForge:
        name = self._canonical.get(repo.strip().casefold(), repo)
        return self._repo_adapters.get(name, self._default_adapter)

    @property
    def repo_targets(self) -> Mapping[str, RepoTargetConfig]:
        """Coordinates bound to the actual adapters, including unresolved owners."""
        return dict(self._repo_targets)

    def repo_owner_for(self, repo: str, *, require_configured: bool = False) -> str | None:
        name = self._canonical.get(repo.strip().casefold())
        target = self._repo_targets.get(name) if name else None
        if require_configured and (not target or not target.owner):
            raise ForgeAuthError(f"仓库 {repo!r} 未登记或未配置预期 owner，拒绝写入（B7）")
        return target.owner if target else None

    def resolve_configured_repo(self, repo: str, *, case_insensitive: bool = True) -> str:
        """Resolve `repo` strictly against configured adapters (never falls back to `_default_adapter`)."""
        clean = repo.strip()
        if not clean:
            raise ForgeAuthError("目标仓库不能为空，拒绝执行多仓写入操作")
        if clean in self._repo_adapters:
            return clean
        if case_insensitive:
            low = clean.lower()
            matches = [name for name in self._repo_adapters if name.lower() == low]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise ForgeAuthError(
                    f"目标仓库 {clean!r} 在多仓配置中匹配多个大小写等价项 {matches!r}，无法唯一确定写入目标"
                )
        raise ForgeAuthError(
            f"仓库 {clean!r} 未在多仓配置中登记，拒绝回落默认适配器执行写入操作"
        )

    def assert_configured_write_repo(self, repo: str, op: str, *, case_insensitive: bool = True) -> str:
        """Verify `repo` is registered and has a configured write owner (B7), returning canonical repo slug."""
        canonical_repo = self.resolve_configured_repo(repo, case_insensitive=case_insensitive)
        self._assert_write_owner_configured(canonical_repo, op)
        return canonical_repo

    def _adapter_for_issue(self, issue_ref: str) -> GitHubForge | GitLabForge:
        repo, _ = parse_issue_ref(issue_ref)
        return self.adapter_for_repo(repo)

    def _adapter_for_pr_call(
        self,
        issue_ref: str,
        *,
        repo: str | None = None,
        pr_id: str | None = None,
    ) -> GitHubForge | GitLabForge:
        target_repo = (repo or "").strip()
        if not target_repo and pr_id:
            target_repo = extract_pr_repo(pr_id)
        if not target_repo:
            target_repo, _ = parse_issue_ref(issue_ref)
        return self.adapter_for_repo(target_repo)

    def authenticated_user(self, repo: str | None = None) -> str:
        adapter = self.adapter_for_repo(repo) if (repo and repo.strip()) else self.main_adapter
        return adapter.authenticated_user()

    def refresh(self) -> None:
        for adapter in self._unique_adapters:
            adapter.refresh()

    # Issue & comment operations (routed by issue's repo, defaulting to main repo)

    def create_issue(
        self,
        repo: str,
        title: str,
        body: str,
        assignee: str,
        labels: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        self._assert_write_owner_configured(repo, "create_issue")
        return self.adapter_for_repo(repo).create_issue(repo, title, body, assignee, labels=labels)

    def get_issue(self, issue_ref: str) -> dict[str, Any]:
        return self._adapter_for_issue(issue_ref).get_issue(issue_ref)

    def list_loop_issues_by_state(
        self, repos: Sequence[str], owner: str, *, state: str = "all", updated_since: str | None = None,
        include_ended: bool = False, include_comments: bool = True,
    ) -> list[dict[str, Any]]:
        since = issue_since(state, updated_since)

        def scan(repo: str) -> list[dict[str, Any]]:
            name = self._canonical.get(repo.strip().casefold(), repo)
            if name.casefold() in self._unowned_cross_repos:
                return []
            target_owner = self.repo_owner_for(name) if self._repo_targets else owner
            if not target_owner:
                return []
            return self.adapter_for_repo(name).list_loop_issues_by_state(
                [name], target_owner, state=state, updated_since=since,
                include_ended=include_ended, include_comments=include_comments
            )

        chunks = run_readonly_bounded(
            list(repos), scan,
            enabled=not getattr(self, "self_hydrated_prs", False),
        )
        results: list[dict[str, Any]] = []
        for chunk in chunks:
            results.extend(chunk)
        return results

    def add_comment(
        self,
        issue_ref: str,
        body: str,
        *,
        author: str | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        repo, _ = parse_issue_ref(issue_ref)
        self._assert_write_owner_configured(repo, "add_comment")
        return self._adapter_for_issue(issue_ref).add_comment(
            issue_ref, body, author=author, created_at=created_at
        )

    def update_comment(self, issue_ref: str, comment_id: int, body: str) -> dict[str, Any]:
        repo, _ = parse_issue_ref(issue_ref)
        self._assert_write_owner_configured(repo, "update_comment")
        return self._adapter_for_issue(issue_ref).update_comment(issue_ref, comment_id, body)

    def update_issue(
        self,
        issue_ref: str,
        *,
        body: str | None = None,
        labels: Sequence[str] | None = None,
        state: str | None = None,
        closed_at: str | None = None,
        assignees: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        repo, _ = parse_issue_ref(issue_ref)
        self._assert_write_owner_configured(repo, "update_issue")
        return self._adapter_for_issue(issue_ref).update_issue(
            issue_ref, body=body, labels=labels, state=state, closed_at=closed_at, assignees=assignees
        )

    # PR / MR operations (routed to participating sub-repo's forge/host/owner per Ch5 §5.10)

    def find_prs(
        self,
        repo: str,
        *,
        head_branch: str | None = None,
        base_branch: str | None = None,
        pr_id: str | None = None,
        state: Literal["open", "closed", "merged", "all"] = "all",
    ) -> list[dict[str, Any]]:
        return self.adapter_for_repo(repo).find_prs(
            repo, head_branch=head_branch, base_branch=base_branch, pr_id=pr_id, state=state
        )

    def merge_branch_to_test(
        self, repo: str, *, source_branch: str, test_branch: str, expected_source_sha: str,
    ) -> TestMerge:
        canonical = self.assert_configured_write_repo(repo, "merge_branch_to_test")
        return self._repo_adapters[canonical].merge_branch_to_test(
            canonical, source_branch=source_branch, test_branch=test_branch, expected_source_sha=expected_source_sha,
        )

    def get_branch_head(self, repo: str, branch: str) -> str | None:
        return self.adapter_for_repo(repo).get_branch_head(repo, branch)

    def ensure_baseline_branch_result(
        self, repo: str, branch: str, *, base_branch: str | None = None,
    ) -> BaselineBranchResult:
        canonical_repo = self.assert_configured_write_repo(repo, "ensure_baseline_branch")
        return self._repo_adapters[canonical_repo].ensure_baseline_branch_result(canonical_repo, branch, base_branch=base_branch)

    def create_pr(
        self,
        repo: str,
        *,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str = "",
    ) -> dict[str, Any]:
        canonical_repo = self.assert_configured_write_repo(repo, "create_pr")
        return self._repo_adapters[canonical_repo].create_pr(
            canonical_repo,
            head_branch=head_branch,
            base_branch=base_branch,
            title=title,
            body=body,
        )

    def get_pr(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        repo: str | None = None,
        branch: str | None = None,
        base_branch: str | None = None,
        pr_id: str | None = None,
    ) -> dict[str, Any] | None:
        return self._adapter_for_pr_call(issue_ref, repo=repo, pr_id=pr_id).get_pr(
            issue_ref, unit_attempt_key, repo=repo, branch=branch, base_branch=base_branch, pr_id=pr_id
        )

    def check_pr_required_ci_verdict(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        repo: str | None = None,
        branch: str | None = None,
        pr_id: str | None = None,
        allow_no_ci: bool | None = None,
    ) -> PrCiVerdict:
        return self._adapter_for_pr_call(issue_ref, repo=repo, pr_id=pr_id).check_pr_required_ci_verdict(
            issue_ref, unit_attempt_key, repo=repo, branch=branch, pr_id=pr_id, allow_no_ci=allow_no_ci
        )

    def create_mainline_pr(
        self,
        repo: str,
        *,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str = "",
        allowed_base_branch: str | None = None,
    ) -> dict[str, Any]:
        canonical_repo = self.assert_configured_write_repo(repo, "create_mainline_pr")
        return self._repo_adapters[canonical_repo].create_mainline_pr(
            canonical_repo,
            head_branch=head_branch,
            base_branch=base_branch,
            title=title,
            body=body,
            allowed_base_branch=allowed_base_branch,
        )

    def update_mainline_pr_branch(
        self,
        repo: str,
        pr_id: str,
        *,
        expected_head: str,
        expected_base_branch: str,
        allowed_base_branch: str | None = None,
    ) -> dict[str, Any]:
        canonical_repo = self.assert_configured_write_repo(
            repo, "update_mainline_pr_branch"
        )
        return self._repo_adapters[canonical_repo].update_mainline_pr_branch(
            canonical_repo,
            pr_id,
            expected_head=expected_head,
            expected_base_branch=expected_base_branch,
            allowed_base_branch=allowed_base_branch,
        )

    def merge_mainline_pr(
        self,
        issue_ref: str,
        *,
        repo: str,
        pr_id: str,
        expected_head: str,
        expected_base_branch: str,
        allow_auto_merge: bool = False,
        allow_merge_queue: bool = False,
        merge_method: str | None = None,
        confirm_cid: int | None = None,
        allowed_base_branch: str | None = None,
    ) -> MergeResult:
        self._assert_write_owner_configured(repo, "merge_mainline_pr")
        return self._adapter_for_pr_call(issue_ref, repo=repo, pr_id=pr_id).merge_mainline_pr(
            issue_ref,
            repo=repo,
            pr_id=pr_id,
            expected_head=expected_head,
            expected_base_branch=expected_base_branch,
            allow_auto_merge=allow_auto_merge,
            allow_merge_queue=allow_merge_queue,
            merge_method=merge_method,
            confirm_cid=confirm_cid,
            allowed_base_branch=allowed_base_branch,
        )

    def inspect_unmerged_default_branch_ancestor(
        self, repo: str, *, head_sha: str, base_branch: str,
        upstream_branches: Sequence[str] | None = None, accepted_branches: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        return self.adapter_for_repo(repo).inspect_unmerged_default_branch_ancestor(
            repo, head_sha=head_sha, base_branch=base_branch,
            upstream_branches=upstream_branches, accepted_branches=accepted_branches,
        )

    def merge_pr(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        repo: str,
        pr_id: str,
        expected_head: str,
        expected_base_branch: str,
        allow_auto_merge: bool = False,
        allow_merge_queue: bool = False,
        merge_method: str | None = None,
        preserve_dual_parent: bool = False,
    ) -> MergeResult:
        self._assert_write_owner_configured(repo, "merge_pr")
        return self._adapter_for_pr_call(issue_ref, repo=repo, pr_id=pr_id).merge_pr(
            issue_ref,
            unit_attempt_key,
            repo=repo,
            pr_id=pr_id,
            expected_head=expected_head,
            expected_base_branch=expected_base_branch,
            allow_auto_merge=allow_auto_merge,
            allow_merge_queue=allow_merge_queue,
            merge_method=merge_method,
            preserve_dual_parent=preserve_dual_parent,
        )

    def is_pr_merged(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        repo: str | None = None,
        branch: str | None = None,
        pr_id: str | None = None,
    ) -> bool:
        return self._adapter_for_pr_call(issue_ref, repo=repo, pr_id=pr_id).is_pr_merged(
            issue_ref, unit_attempt_key, repo=repo, branch=branch, pr_id=pr_id
        )

    def close_pr(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        repo: str | None = None,
        pr_id: str | None = None,
        branch: str | None = None,
        reason: str = "",
    ) -> ClosePrResult:
        target_repo = (repo or "").strip() or (extract_pr_repo(pr_id) if pr_id else "") or parse_issue_ref(issue_ref)[0]
        self._assert_write_owner_configured(target_repo, "close_pr")
        return self._adapter_for_pr_call(issue_ref, repo=repo, pr_id=pr_id).close_pr(
            issue_ref, unit_attempt_key, repo=repo, pr_id=pr_id, branch=branch, reason=reason
        )

    def carry_over_pr(
        self,
        issue_ref: str,
        from_ua_key: str,
        to_ua_key: str,
        *,
        repo: str | None = None,
        branch: str | None = None,
    ) -> dict[str, Any] | None:
        return self._adapter_for_pr_call(issue_ref, repo=repo).carry_over_pr(
            issue_ref, from_ua_key, to_ua_key, repo=repo, branch=branch
        )

    def inspect_baseline_integrity(
        self,
        repo: str,
        baseline_branch: str,
        *,
        anchor_sha: str | None = None,
        expected_commits: Sequence[str] = (),
        expected_landed_commits: Sequence[str] = (),
        known_merged_prs: Sequence[str] = (),
        require_anchor: bool = True,
        target_ref: str | None = None,
        base_branch: str | None = None, release_branch: str | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "anchor_sha": anchor_sha,
            "expected_commits": expected_commits,
            "expected_landed_commits": expected_landed_commits,
            "require_anchor": require_anchor,
            "target_ref": target_ref,
            "base_branch": base_branch,
            "release_branch": release_branch,
        }
        if known_merged_prs:
            kwargs["known_merged_prs"] = known_merged_prs
        return self.adapter_for_repo(repo).inspect_baseline_integrity(repo, baseline_branch, **kwargs)

    def inspect_mainline_landing(
        self,
        repo: str,
        baseline_branch: str,
        *,
        anchor_sha: str | None = None,
        required_stage_commits: Sequence[str] = (),
        latest_stage_merged_at: str | None = None,
        expected_baseline_tip: str | None = None,
        target_branch: str | None = None,
    ) -> dict[str, Any]:
        return self.adapter_for_repo(repo).inspect_mainline_landing(
            repo,
            baseline_branch,
            anchor_sha=anchor_sha,
            required_stage_commits=required_stage_commits,
            latest_stage_merged_at=latest_stage_merged_at,
            expected_baseline_tip=expected_baseline_tip,
            target_branch=target_branch,
        )


def _scope_env_for_host(
    base_env: Mapping[str, str] | None,
    *,
    kind: RealForgeKind,
    host: str,
    multi_gitlab_hosts: bool = False,
) -> dict[str, str]:
    """Bind host-scoped env tokens so one host's GITLAB_TOKEN / GH_ENTERPRISE_TOKEN never leaks to another host (B1)."""
    scoped = dict(os.environ if base_env is None else base_env)
    target = _normalize_host_key(host)
    if kind == "gitlab":
        raw_gl_host = (scoped.get("GITLAB_HOST") or "").strip()
        bound_host = _normalize_host_key(raw_gl_host) if raw_gl_host else ""
        # Strip ambient GITLAB_TOKEN/GITLAB_ACCESS_TOKEN unless explicitly bound to this host via GITLAB_HOST,
        # or targeting gitlab.com when single-host GITLAB_HOST is unset.
        allow_env_token = (bool(bound_host) and bound_host == target) or (
            not bound_host and not multi_gitlab_hosts and target == "gitlab.com"
        )
        if not allow_env_token:
            scoped.pop("GITLAB_TOKEN", None)
            scoped.pop("GITLAB_ACCESS_TOKEN", None)
    else:
        raw_gh_host = (scoped.get("GH_HOST") or "").strip()
        bound_gh = _normalize_host_key(raw_gh_host) if raw_gh_host else ""
        if target != "github.com":
            scoped.pop("GH_TOKEN", None)
            scoped.pop("GITHUB_TOKEN", None)
            # B1: Enterprise GitHub tokens require explicit matching GH_HOST (never forward ambient token to an inferred host)
            allow_ghe_env = bool(bound_gh) and bound_gh == target
            if not allow_ghe_env:
                scoped.pop("GH_ENTERPRISE_TOKEN", None)
                scoped.pop("GITHUB_ENTERPRISE_TOKEN", None)
    return scoped


def _build_single_adapter(
    *,
    kind: RealForgeKind,
    host: str,
    scheme: str,
    owner: str | None,
    repos_config: Mapping[str, Mapping[str, Any]],
    runner: SubprocessRunner | None = None,
    base_env: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    retry_sleep: Callable[[float], None] | None = None,
    issue_fetcher: Callable[[str], Mapping[str, Any]] | None = None,
    issue_owner: str | None = None,
    issue_owner_resolver: Callable[[str], str | None] | None = None,
    multi_gitlab_hosts: bool = False,
) -> GitHubForge | GitLabForge:
    scoped_env = _scope_env_for_host(
        base_env,
        kind=kind,
        host=host,
        multi_gitlab_hosts=multi_gitlab_hosts,
    )
    if kind == "github":
        from .forge_github import GitHubForge

        return GitHubForge(
            host=host,
            owner=owner,
            repos_config=repos_config,
            timeout=timeout,
            runner=runner,
            base_env=scoped_env,
            scheme=scheme,
            retry_sleep=retry_sleep,
            issue_fetcher=issue_fetcher,
            issue_owner=issue_owner,
            issue_owner_resolver=issue_owner_resolver,
        )
    from .forge_gitlab import GitLabForge

    return GitLabForge(
        host=host,
        scheme=scheme,
        owner=owner,
        repos_config=repos_config,
        timeout=timeout,
        runner=runner,
        base_env=scoped_env,
        retry_sleep=retry_sleep,
        issue_fetcher=issue_fetcher,
        issue_owner=issue_owner,
        issue_owner_resolver=issue_owner_resolver,
    )


def _repo_config_map(config: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    raw = config.get("repos_config")
    if not isinstance(raw, Mapping):
        return {}
    return {
        name.strip(): dict(repo_config)
        for name, repo_config in raw.items()
        if isinstance(name, str) and name.strip() and isinstance(repo_config, Mapping)
    }


def _dedupe_slugs_ci(slugs: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for slug in slugs:
        key = slug.lower()
        if key not in seen:
            seen.add(key)
            result.append(slug)
    return result


def _repo_names(config: Mapping[str, Any]) -> list[str]:
    if config.get("repos") is not None and not isinstance(config["repos"], list):
        raise ValidationError("配置字段 repos 必须为列表")
    validate_repos_config_flags(config)
    return _unique_config_repos(config)


def infer_config_forge(config: Mapping[str, Any]) -> RealForgeKind | None:
    main_name = next(iter(_repo_names(config)), "")
    main_config = lookup_repo_config(_repo_config_map(config), main_name)
    if main_config.get("forge"):
        return _normalize_real_forge_kind(main_config["forge"], field_desc=f"repos_config.{main_name}.forge")
    return _infer_forge_from_host(str(config.get("host") or main_config.get("host") or ""))


def origin_target_defaults(
    config: Mapping[str, Any], mode: RealForgeKind, origin: RemoteRepoInfo | None,
) -> tuple[str | None, str | None]:
    main_name = next(iter(_repo_names(config)), "")
    if origin and origin.repo == main_name and origin.forge in (None, mode) and not config.get("host"):
        main_config = lookup_repo_config(_repo_config_map(config), main_name)
        if not main_config.get("host") and str(main_config.get("forge") or mode).strip().lower() == mode:
            return origin.host, origin.scheme
    return None, None


def resolve_repo_targets(
    config: Mapping[str, Any],
    *,
    default_forge: RealForgeKind,
    default_host: str | None = None,
    default_scheme: str | None = None,
) -> dict[str, RepoTargetConfig]:
    """Resolve targets in main-repo order without contacting the forge."""
    repos_config_map = _repo_config_map(config)
    top_host = str(config.get("host") or default_host or "").strip()
    top_scheme = str(config.get("scheme") or "").strip().lower()
    fallback_scheme = str(default_scheme or "https").strip().lower() or "https"

    targets: dict[str, RepoTargetConfig] = {}
    for rname in _repo_names(config):
        rc = dict(lookup_repo_config(repos_config_map, rname))
        r_forge = _normalize_real_forge_kind(rc.get("forge") or default_forge, field_desc=f"repos_config.{rname}.forge")
        if "merge_method" in rc and rc["merge_method"] is not None:
            normalize_merge_method(
                rc["merge_method"], platform=r_forge, field_desc=f"repos_config.{rname}.merge_method"
            )
        validate_repo_slug(r_forge, rname)
        same_forge = r_forge == default_forge
        repo_host = rc.get("host")
        r_host = str(repo_host or (top_host if same_forge else "") or _default_host_for(r_forge)).strip()
        r_scheme = str(
            rc.get("scheme")
            or (top_scheme if same_forge else "")
            or (fallback_scheme if same_forge and not repo_host else "https")
        ).strip().lower() or "https"
        explicit_r_owner = str(rc.get("owner") or "").strip() or None
        targets[rname] = RepoTargetConfig(
            repo=rname, forge=r_forge, host=r_host, scheme=r_scheme, owner=explicit_r_owner, repo_config=rc
        )
    return targets


def configured_main_owner(config: Mapping[str, Any], main_target: RepoTargetConfig | None) -> str | None:
    return (main_target.owner if main_target else None) or str(config.get("owner") or "").strip() or None


def bind_repo_owners(
    targets: Mapping[str, RepoTargetConfig], main_owner: str | None,
) -> dict[str, RepoTargetConfig]:
    if not targets:
        return {}
    main = next(iter(targets.values()))
    main_host = _normalize_host_key(main.host)
    return {
        name: replace(target, owner=main_owner)
        if target.owner is None and target.forge == main.forge and _normalize_host_key(target.host) == main_host
        else target
        for name, target in targets.items()
    }


def create_multi_repo_forge(
    config: Mapping[str, Any],
    *,
    default_forge: RealForgeKind,
    default_host: str | None = None,
    default_scheme: str | None = None,
    runner: SubprocessRunner | None = None,
    base_env: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    retry_sleep: Callable[[float], None] | None = None,
) -> tuple[MultiRepoForge, str]:
    """Build the forge router and bind the main owner, resolving login on cold start."""
    targets = resolve_repo_targets(
        config, default_forge=default_forge, default_host=default_host, default_scheme=default_scheme,
    )
    main_repo = next(iter(targets), "")
    main_target = targets.get(main_repo)
    main_kind: RealForgeKind = main_target.forge if main_target else default_forge
    main_host = main_target.host if main_target else (
        str(config.get("host") or default_host or "").strip() or _default_host_for(main_kind)
    )
    main_scheme = main_target.scheme if main_target else (
        str(config.get("scheme") or default_scheme or "https").strip().lower() or "https"
    )
    main_owner = configured_main_owner(config, main_target)
    gitlab_hosts = {_normalize_host_key(t.host) for t in targets.values() if t.forge == "gitlab"}
    if main_kind == "gitlab":
        gitlab_hosts.add(_normalize_host_key(main_host))
    multi_gitlab_hosts = len(gitlab_hosts) > 1

    def fetch_issue(ref: str) -> Mapping[str, Any]:
        return router.get_issue(ref)

    def issue_owner(ref: str) -> str | None:
        return resolve_issue_owner(config, ref, forge=router, require_configured=True)

    # Step 1: Build main repo adapter and resolve owner on zero-config cold start (Ch5 §5.7)
    main_host_key = _normalize_host_key(main_host)
    main_group_rcfg = {
        r: dict(t.repo_config)
        for r, t in targets.items()
        if (
            t.forge == main_kind
            and _normalize_host_key(t.host) == main_host_key
            and t.scheme == main_scheme
            and (t.owner or main_owner) == main_owner
        )
    }
    main_adapter = _build_single_adapter(
        kind=main_kind,
        host=main_host,
        scheme=main_scheme,
        owner=main_owner,
        repos_config=main_group_rcfg,
        issue_fetcher=fetch_issue,
        issue_owner_resolver=issue_owner,
        runner=runner,
        base_env=base_env,
        timeout=timeout,
        retry_sleep=retry_sleep,
        multi_gitlab_hosts=multi_gitlab_hosts,
    )
    resolved_main_owner = main_owner
    if not resolved_main_owner:
        resolved_main_owner = main_adapter.authenticated_user().strip()
        if not resolved_main_owner:
            raise ForgeAuthError("冷启动无法从平台 CLI 获取当前登录用户名，请先登录 gh/glab 或在配置中指定 owner")
        main_adapter._owner = resolved_main_owner  # Bind resolved owner so B7 guards cannot drift

    targets = bind_repo_owners(targets, resolved_main_owner)
    main_key = (main_kind, main_host, main_scheme, resolved_main_owner)
    grouped_rcfg: dict[tuple[RealForgeKind, str, str, str | None], dict[str, dict[str, Any]]] = {
        main_key: dict(main_group_rcfg)
    }
    for rname, t in targets.items():
        gkey = (t.forge, t.host, t.scheme, t.owner)
        grouped_rcfg.setdefault(gkey, {})[rname] = dict(t.repo_config)

    # Ensure main_adapter holds full repos_config for its group
    main_adapter._repos_config = {k: dict(v) for k, v in grouped_rcfg[main_key].items()}

    adapters_by_group: dict[tuple[RealForgeKind, str, str, str | None], GitHubForge | GitLabForge] = {
        main_key: main_adapter
    }
    for gkey, g_rcfg in grouped_rcfg.items():
        if gkey in adapters_by_group:
            continue
        g_kind, g_host, g_scheme, g_owner = gkey
        sub_adapter = _build_single_adapter(
            kind=g_kind,
            host=g_host,
            scheme=g_scheme,
            owner=g_owner,
            repos_config=g_rcfg,
            runner=runner,
            base_env=base_env,
            timeout=timeout,
            retry_sleep=retry_sleep,
            issue_fetcher=fetch_issue,
            issue_owner_resolver=issue_owner,
            multi_gitlab_hosts=multi_gitlab_hosts,
        )
        adapters_by_group[gkey] = sub_adapter

    repo_adapters: dict[str, GitHubForge | GitLabForge] = {}
    for rname, t in targets.items():
        gkey = (t.forge, t.host, t.scheme, t.owner)
        repo_adapters[rname] = adapters_by_group[gkey]

    router = MultiRepoForge(
        main_repo=main_repo,
        default_adapter=main_adapter,
        repo_adapters=repo_adapters,
        repo_targets=targets,
    )
    return router, resolved_main_owner


def resolve_forge_mode(
    *,
    cli_forge: str | None,
    env: Mapping[str, str],
    config: Mapping[str, Any],
    store_explicit: bool,
    store_path: str | Path,
    origin_remote: RemoteRepoInfo | None,
    fallback: RealForgeKind | None = None,
) -> ForgeMode:
    """Resolve effective forge mode (`fake`, `github`, or `gitlab`) preserving `--store` backward compatibility.

    Precedence:
      1. Explicit CLI `--forge` (non-auto)
      2. Environment `LOOP_FORGE` (non-auto)
      3. Explicit CLI `--store` / `LOOP_STORE` -> `fake` (beats `config.forge` for test/CLI compat)
      4. `config.forge` (non-auto)
      5. Auto-detection: existing `.fake-forge.json` -> `fake`, else repo config, host, or git `origin`
    """
    env_forge = (env.get("LOOP_FORGE") or "").strip()
    if cli_forge is not None:
        cli_choice = str(cli_forge).strip().lower()
        if cli_choice not in _VALID_FORGE_FLAGS:
            raise ValidationError(f"不支持的 --forge 取值 {cli_forge!r}，可选 auto|fake|github|gitlab")
        if cli_choice != "auto":
            return cli_choice  # type: ignore[return-value]
    elif env_forge:
        env_choice = env_forge.lower()
        if env_choice not in _VALID_FORGE_FLAGS:
            raise ValidationError(f"不支持的 LOOP_FORGE 取值 {env_forge!r}，可选 auto|fake|github|gitlab")
        if env_choice != "auto":
            return env_choice  # type: ignore[return-value]

    if store_explicit:
        return "fake"

    cfg_forge = str(config.get("forge") or "").strip().lower()
    if cfg_forge:
        if cfg_forge not in _VALID_FORGE_FLAGS:
            raise ValidationError(f"不支持的 config.forge 取值 {config.get('forge')!r}，可选 auto|fake|github|gitlab")
        if cfg_forge != "auto":
            return cfg_forge  # type: ignore[return-value]

    if Path(store_path).is_file():
        return "fake"

    inferred = infer_config_forge(config)
    if inferred is not None:
        return inferred

    if origin_remote is not None and origin_remote.forge is not None:
        return origin_remote.forge
    if fallback is not None:
        return fallback

    raise ValidationError(
        "无法在 --forge auto 模式下自动识别平台：未检测到 --store / .fake-forge.json，"
        "也无法从当前目录 git origin remote 推断 GitHub/GitLab；请显式指定 --forge github|gitlab|fake 或提供配置文件。"
        + CONFIG_LOCATION_HINT
    )


@dataclass(frozen=True)
class CliRegistry:
    mode: ForgeMode
    config: dict[str, Any]
    config_path: Path | None
    config_explicit: bool
    store_path: Path
    origin: RemoteRepoInfo | None


def load_cli_registry(
    args: argparse.Namespace,
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | Path | None = None,
    runner: SubprocessRunner | None = None,
    config_loader: Callable[[str | Path], dict[str, Any]] = load_config,
    offline_default: RealForgeKind | None = None,
) -> CliRegistry:
    """Select the registry and platform without loading preferences or contacting the forge."""
    eff_env = env if env is not None else os.environ
    eff_cwd = Path(cwd) if cwd is not None else Path.cwd()

    cli_forge: str | None = getattr(args, "forge", None)
    store_explicit = bool(getattr(args, "_store_explicit", False) or (eff_env.get("LOOP_STORE") or "").strip())
    config_explicit = bool(getattr(args, "_config_explicit", False) or (eff_env.get("LOOP_CONFIG") or "").strip())
    raw_config_path = Path(getattr(args, "config", ".loop-config.json"))
    raw_store_path = Path(getattr(args, "store", ".fake-forge.json"))
    config_path = raw_config_path if (cwd is None or raw_config_path.is_absolute()) else (eff_cwd / raw_config_path)
    store_path = raw_store_path if (cwd is None or raw_store_path.is_absolute()) else (eff_cwd / raw_store_path)

    env_forge = eff_env.get("LOOP_FORGE") or ""
    forge_override = (cli_forge if cli_forge is not None else env_forge).strip().lower()
    fake_selected = forge_override == "fake" or (store_explicit and forge_override in {"", "auto"})

    # Only an explicit path or Loop-home config can influence backend selection.
    trusted_config_path: Path | None = None
    if config_explicit:
        trusted_config_path = config_path
    elif not fake_selected or getattr(args, "prescreen", False):
        home_dir = (
            resolve_loop_storage_dir()
            if (env is None or env is os.environ)
            else Path(active_loop_home(env=eff_env))
        )
        trusted_config_path = home_dir / ".loop-config.json"

    config: dict[str, Any] | None = None
    loaded_config_path: Path | None = None
    if trusted_config_path is not None and trusted_config_path.exists():
        loaded = config_loader(trusted_config_path)
        if not isinstance(loaded, dict):
            raise ValidationError(f"配置文件 {trusted_config_path} 根节点必须是 JSON 对象")
        config = dict(loaded)
        loaded_config_path = trusted_config_path

    origin_remote: RemoteRepoInfo | None = None
    trusted_config = config if config is not None else {}
    prelim_choice = forge_override or str(trusted_config.get("forge") or "auto").strip().lower()
    # B3: Always inspect origin remote when auto-detecting OR when real-forge mode lacks repos/host coordinates
    need_origin = (prelim_choice == "auto" and not (store_explicit or store_path.is_file())) or (
        prelim_choice in _VALID_REAL_FORGES
        and not store_explicit
        and (not trusted_config.get("repos") or not trusted_config.get("host"))
    )
    if need_origin:
        origin_remote = detect_origin_remote(cwd=eff_cwd, runner=runner)

    mode = resolve_forge_mode(
        cli_forge=cli_forge,
        env=eff_env,
        config=trusted_config,
        store_explicit=store_explicit,
        store_path=store_path,
        origin_remote=origin_remote,
        fallback=offline_default,
    )

    if mode == "fake":
        if config is None or (not config_explicit and config_path.exists()):
            # Read the working-directory config only after FakeForge has been selected.
            loaded_fake = config_loader(config_path)
            if not isinstance(loaded_fake, dict):
                raise ValidationError(f"配置文件 {config_path} 根节点必须是 JSON 对象")
            config = dict(loaded_fake)
            loaded_config_path = config_path
        return CliRegistry(mode, config, loaded_config_path, config_explicit, store_path, origin_remote)

    # Real forge mode (`github` or `gitlab`)
    if config_explicit and config is None:
        raise FileNotFoundError(
            f"config file not found: {config_path}（请检查 --config / LOOP_CONFIG 路径，"
            '或提供最小配置 {"owner": "<账号>", "repos": ["<owner>/<repo>"]}）'
        )
    config = trusted_config

    # B3: Ensure origin remote coordinates are probed even if `mode` came from `config.forge`
    if origin_remote is None and (not config.get("repos") or not config.get("host")):
        origin_remote = detect_origin_remote(cwd=eff_cwd, runner=runner)

    return CliRegistry(mode, config, loaded_config_path, config_explicit, store_path, origin_remote)


def build_cli_runtime(
    args: argparse.Namespace,
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | Path | None = None,
    runner: SubprocessRunner | None = None,
    fake_forge_cls: Callable[[Any], Any] = FakeForge,
    config_loader: Callable[[str | Path], dict[str, Any]] = load_config,
    discover_repo_from_cwd: bool = True,
) -> CliRuntime:
    """Resolve config, forge backend, host session store, and write log for CLI commands."""
    eff_env = env if env is not None else os.environ
    eff_cwd = Path(cwd) if cwd is not None else Path.cwd()

    registry = load_cli_registry(args, env=env, cwd=cwd, runner=runner, config_loader=config_loader)
    mode, config = registry.mode, registry.config
    store_path, origin_remote = registry.store_path, registry.origin
    preference_cwd = eff_cwd if discover_repo_from_cwd else None

    if mode == "fake":
        config["repos"] = _repo_names(config)
        if config["repos"]:
            config.setdefault("_repos_source", "explicit")
        else:
            config.setdefault("_repos_source", "empty")
        from .config_layers import hydrate_runtime_config

        hydrate_runtime_config(
            config,
            config_explicit=registry.config_explicit,
            config_path=registry.config_path,
            repo_dir=getattr(args, "repo_dir", None),
            target_repo=_extract_repo_hint_from_args(args),
            cwd=preference_cwd,
            env=eff_env,
        )
        forge_store_arg = str(store_path) if cwd is not None else getattr(args, "store", str(store_path))
        forge = fake_forge_cls(forge_store_arg)
        forge.repos_config = _repo_config_map(config)
        forge.owner_config = config
        write_log: WriteLogStore = JsonlWriteLogStore(fallback_dir=store_path.parent)
        return CliRuntime(mode="fake", forge=forge, host_store=forge, config=config, write_log=write_log)

    # Cold-start repo inference when config omits `repos` (track provenance for patrol global stop-check completeness)
    config["repos"] = _repo_names(config)
    if config["repos"]:
        config.setdefault("_repos_source", "explicit")
    else:
        hint_repo = _extract_repo_hint_from_args(args)
        if hint_repo:
            config["repos"] = [hint_repo]
            config["_repos_source"] = "inferred_arg"
        elif origin_remote is not None and origin_remote.repo:
            config["repos"] = [origin_remote.repo]
            config["_repos_source"] = "inferred_cwd"
        else:
            config["repos"] = []
            config["_repos_source"] = "empty"

    default_host, default_scheme = origin_target_defaults(config, mode, origin_remote)

    router, resolved_owner = create_multi_repo_forge(
        config,
        default_forge=mode,
        default_host=default_host,
        default_scheme=default_scheme,
        runner=runner,
        base_env=eff_env,
    )
    config["owner"] = resolved_owner
    from .config_layers import hydrate_runtime_config

    hydrate_runtime_config(
        config,
        config_explicit=registry.config_explicit,
        config_path=registry.config_path,
        repo_dir=getattr(args, "repo_dir", None),
        target_repo=_extract_repo_hint_from_args(args),
        cwd=preference_cwd,
        env=eff_env,
    )
    from .host_sessions import resolve_host_session_store

    host_store: HostSessionStore = resolve_host_session_store(args, config, env=eff_env)
    return CliRuntime(
        mode=mode,
        forge=router,
        host_store=host_store,
        config=config,
        write_log=JsonlWriteLogStore(),
    )
