"""Low-level read-only Forge baseline integrity probes (zero engine/store/write_log imports)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import quote

from .forge import ForgeError, ForgeNotFoundError
from .forge_http import CliHttpClient, DEFAULT_MAX_PAGES, validate_repo_slug

__all__ = [
    "GITHUB_COMPARE_MAX_COMMITS",
    "GITLAB_COMPARE_MAX_COMMITS",
    "inspect_fake_baseline_integrity",
    "inspect_github_baseline_integrity",
    "inspect_gitlab_baseline_integrity",
]

GITHUB_COMPARE_MAX_COMMITS = 250
GITLAB_COMPARE_MAX_COMMITS = 250


def _encode_gitlab_project(repo: str) -> str:
    return quote(repo, safe="")


def _encode_ref(ref: str) -> str:
    return quote(ref, safe="")


def _clean_sha(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    s = value.strip()
    return s if s else ""


def _make_integrity_result(
    *,
    repo: str,
    baseline_branch: str,
    anchor_sha: str,
    status: str,
    truncated: bool = False,
    commits_checked: int = 0,
    unlinked_commits: Sequence[dict[str, Any]] = (),
    missing_expected_commits: Sequence[str] = (),
    pr_commits_verified: Sequence[str] = (),
    error: str = "",
) -> dict[str, Any]:
    return {
        "repo": repo,
        "baseline_branch": baseline_branch,
        "anchor_sha": anchor_sha,
        "status": status,
        "truncated": bool(truncated),
        "commits_checked": int(commits_checked),
        "unlinked_commits": [dict(c) for c in unlinked_commits],
        "missing_expected_commits": list(missing_expected_commits),
        "pr_commits_verified": list(pr_commits_verified),
        "error": str(error),
    }


def _sha_matches(actual: str, expected: str) -> bool:
    a, e = actual.strip().lower(), expected.strip().lower()
    return bool(a and e and (a == e or (len(e) >= 7 and a.startswith(e))))


def _is_same_github_repo_pr(pr: Mapping[str, Any], repo: str, baseline_branch: str) -> bool:
    """Require merged PR targeting `baseline_branch` where BOTH base.repo and head.repo match `repo` (anti-fork)."""
    if not pr.get("merged_at"):
        return False
    base_obj = pr.get("base") if isinstance(pr.get("base"), Mapping) else {}
    if str(base_obj.get("ref") or "") != baseline_branch:
        return False
    base_repo = base_obj.get("repo") if isinstance(base_obj.get("repo"), Mapping) else {}
    base_full = str(base_repo.get("full_name") or "").strip()
    if base_full and base_full.lower() != repo.lower():
        return False
    head_obj = pr.get("head") if isinstance(pr.get("head"), Mapping) else {}
    head_repo = head_obj.get("repo") if isinstance(head_obj.get("repo"), Mapping) else None
    head_full = str(head_repo.get("full_name") or "").strip() if isinstance(head_repo, Mapping) else ""
    return bool(head_full) and head_full.lower() == repo.lower()


def _is_pagination_truncation_error(exc: ForgeError) -> bool:
    text = str(exc).lower()
    return "max_pages" in text or "exceeded" in text or "truncat" in text


def inspect_github_baseline_integrity(
    client: CliHttpClient,
    repo: str,
    baseline_branch: str,
    *,
    anchor_sha: str | None = None,
    expected_commits: Sequence[str] = (),
    max_pages: int = DEFAULT_MAX_PAGES,
    require_anchor: bool = True,
) -> dict[str, Any]:
    """Read-only GitHub baseline integrity inspection over `anchor_sha...baseline_branch`."""
    validate_repo_slug("github", repo)
    clean_anchor = _clean_sha(anchor_sha)
    if not baseline_branch or not baseline_branch.startswith("loop/"):
        return _make_integrity_result(
            repo=repo,
            baseline_branch=str(baseline_branch or ""),
            anchor_sha=clean_anchor,
            status="unavailable",
            error=f"非法需求基线分支名：{baseline_branch!r}",
        )
    if not clean_anchor and require_anchor:
        return _make_integrity_result(
            repo=repo,
            baseline_branch=baseline_branch,
            anchor_sha="",
            status="unavailable",
            error=f"仓库 {repo} 基线 {baseline_branch} 缺少不可变起点锚点 baseline_anchor_sha（禁止用移动中的默认分支充当起点）",
        )

    truncated = False
    compare_shas: list[str] = []
    unlinked: list[dict[str, Any]] = []
    verified: list[str] = []

    if clean_anchor:
        compare_ep = f"repos/{repo}/compare/{_encode_ref(clean_anchor)}...{_encode_ref(baseline_branch)}"
        try:
            compare_data = client.get_json(compare_ep)
        except ForgeError as exc:
            return _make_integrity_result(
                repo=repo,
                baseline_branch=baseline_branch,
                anchor_sha=clean_anchor,
                status="unavailable",
                error=f"GitHub compare 查询失败（{repo} {clean_anchor[:8]}...{baseline_branch}）：{exc}",
            )
        if not isinstance(compare_data, Mapping):
            return _make_integrity_result(
                repo=repo,
                baseline_branch=baseline_branch,
                anchor_sha=clean_anchor,
                status="unavailable",
                error=f"GitHub compare 返回非对象载荷（{repo}）",
            )

        raw_commits = compare_data.get("commits")
        if not isinstance(raw_commits, list):
            return _make_integrity_result(
                repo=repo,
                baseline_branch=baseline_branch,
                anchor_sha=clean_anchor,
                status="unavailable",
                error=f"GitHub compare 缺少 commits 列表（{repo}）",
            )
        compare_status = str(compare_data.get("status") or "").strip().lower()
        total_commits = compare_data.get("total_commits")
        if isinstance(total_commits, int) and not isinstance(total_commits, bool) and total_commits > len(raw_commits):
            truncated = True
        if len(raw_commits) >= GITHUB_COMPARE_MAX_COMMITS:
            truncated = True

        for item in raw_commits:
            if isinstance(item, Mapping):
                sha = _clean_sha(item.get("sha"))
                if sha:
                    compare_shas.append(sha)

        if compare_status in {"diverged", "behind"}:
            unlinked.append(
                {
                    "sha": clean_anchor,
                    "reason": f"基线 {baseline_branch} 相对不可变锚点 {clean_anchor[:12]} 状态为 {compare_status}（疑似强推改写基线历史）",
                }
            )
        for sha in compare_shas:
            try:
                pulls = client.paginate_list(
                    f"repos/{repo}/commits/{_encode_ref(sha)}/pulls?per_page=100",
                    max_pages=max_pages,
                )
            except ForgeError as exc:
                if _is_pagination_truncation_error(exc):
                    truncated = True
                    unlinked.append({"sha": sha, "reason": f"提交关联 PR 分页截断：{exc}"})
                    continue
                return _make_integrity_result(
                    repo=repo,
                    baseline_branch=baseline_branch,
                    anchor_sha=clean_anchor,
                    status="unavailable",
                    truncated=truncated,
                    commits_checked=len(compare_shas),
                    unlinked_commits=unlinked,
                    pr_commits_verified=verified,
                    error=f"GitHub 查询提交 {sha[:8]} 关联 PR 失败：{exc}",
                )
            matched = any(_is_same_github_repo_pr(pr, repo, baseline_branch) for pr in pulls if isinstance(pr, Mapping))
            if matched:
                verified.append(sha)
            else:
                unlinked.append({"sha": sha, "reason": f"基线提交 {sha[:12]} 未关联任何已合入 {baseline_branch} 的同仓 PR（疑似私推或跨 fork PR）"})

    compare_sha_set = set(compare_shas)
    missing_expected: list[str] = []
    for raw_exp in expected_commits:
        exp_sha = _clean_sha(raw_exp)
        if not exp_sha or any(_sha_matches(s, exp_sha) for s in compare_sha_set):
            continue
        try:
            c_obj = client.get_json(f"repos/{repo}/commits/{_encode_ref(exp_sha)}")
            actual_sha = _clean_sha(c_obj.get("sha")) if isinstance(c_obj, Mapping) else ""
            if not _sha_matches(actual_sha, exp_sha):
                missing_expected.append(exp_sha)
        except ForgeNotFoundError:
            missing_expected.append(exp_sha)
        except ForgeError as exc:
            return _make_integrity_result(
                repo=repo,
                baseline_branch=baseline_branch,
                anchor_sha=clean_anchor,
                status="unavailable",
                truncated=truncated,
                commits_checked=len(compare_shas),
                unlinked_commits=unlinked,
                missing_expected_commits=missing_expected,
                pr_commits_verified=verified,
                error=f"GitHub 核验期望提交 {exp_sha[:8]} 失败：{exc}",
            )

    status = "mismatch" if (truncated or unlinked or missing_expected) else "ok"
    return _make_integrity_result(
        repo=repo,
        baseline_branch=baseline_branch,
        anchor_sha=clean_anchor,
        status=status,
        truncated=truncated,
        commits_checked=len(compare_shas),
        unlinked_commits=unlinked,
        missing_expected_commits=missing_expected,
        pr_commits_verified=verified,
    )


def inspect_gitlab_baseline_integrity(
    client: CliHttpClient,
    repo: str,
    baseline_branch: str,
    *,
    anchor_sha: str | None = None,
    expected_commits: Sequence[str] = (),
    max_pages: int = DEFAULT_MAX_PAGES,
    require_anchor: bool = True,
) -> dict[str, Any]:
    """Read-only GitLab baseline integrity inspection over `from=anchor_sha&to=baseline_branch`."""
    validate_repo_slug("gitlab", repo)
    clean_anchor = _clean_sha(anchor_sha)
    if not baseline_branch or not baseline_branch.startswith("loop/"):
        return _make_integrity_result(
            repo=repo,
            baseline_branch=str(baseline_branch or ""),
            anchor_sha=clean_anchor,
            status="unavailable",
            error=f"非法需求基线分支名：{baseline_branch!r}",
        )
    if not clean_anchor and require_anchor:
        return _make_integrity_result(
            repo=repo,
            baseline_branch=baseline_branch,
            anchor_sha="",
            status="unavailable",
            error=f"仓库 {repo} 基线 {baseline_branch} 缺少不可变起点锚点 baseline_anchor_sha（禁止用移动中的默认分支充当起点）",
        )

    enc = _encode_gitlab_project(repo)
    truncated = False
    compare_shas: list[str] = []
    unlinked: list[dict[str, Any]] = []
    verified: list[str] = []

    if clean_anchor:
        compare_ep = f"projects/{enc}/repository/compare?from={_encode_ref(clean_anchor)}&to={_encode_ref(baseline_branch)}"
        try:
            compare_data = client.get_json(compare_ep)
        except ForgeError as exc:
            return _make_integrity_result(
                repo=repo,
                baseline_branch=baseline_branch,
                anchor_sha=clean_anchor,
                status="unavailable",
                error=f"GitLab compare 查询失败（{repo} {clean_anchor[:8]}...{baseline_branch}）：{exc}",
            )
        if not isinstance(compare_data, Mapping):
            return _make_integrity_result(
                repo=repo,
                baseline_branch=baseline_branch,
                anchor_sha=clean_anchor,
                status="unavailable",
                error=f"GitLab compare 返回非对象载荷（{repo}）",
            )
        if compare_data.get("compare_timeout") is True:
            return _make_integrity_result(
                repo=repo,
                baseline_branch=baseline_branch,
                anchor_sha=clean_anchor,
                status="unavailable",
                truncated=True,
                error=f"GitLab compare 超时截断（{repo} {baseline_branch}）",
            )

        raw_commits = compare_data.get("commits")
        if not isinstance(raw_commits, list):
            return _make_integrity_result(
                repo=repo,
                baseline_branch=baseline_branch,
                anchor_sha=clean_anchor,
                status="unavailable",
                error=f"GitLab compare 缺少 commits 列表（{repo}）",
            )
        truncated = bool(compare_data.get("truncated") is True or len(raw_commits) >= GITLAB_COMPARE_MAX_COMMITS)

        for item in raw_commits:
            if isinstance(item, Mapping):
                sha = _clean_sha(item.get("id") or item.get("sha"))
                if sha:
                    compare_shas.append(sha)

        # Verify ancestry: anchor_sha MUST still be an ancestor of baseline_branch (reverse compare must have 0 commits).
        if compare_data.get("compare_same_ref") is not True:
            rev_ep = f"projects/{enc}/repository/compare?from={_encode_ref(baseline_branch)}&to={_encode_ref(clean_anchor)}"
            try:
                rev_data = client.get_json(rev_ep)
            except ForgeError as exc:
                return _make_integrity_result(
                    repo=repo,
                    baseline_branch=baseline_branch,
                    anchor_sha=clean_anchor,
                    status="unavailable",
                    truncated=truncated,
                    error=f"GitLab 反向祖先校验失败（{repo} {baseline_branch}...{clean_anchor[:8]}）：{exc}",
                )
            if not isinstance(rev_data, Mapping) or not isinstance(rev_data.get("commits"), list):
                return _make_integrity_result(
                    repo=repo,
                    baseline_branch=baseline_branch,
                    anchor_sha=clean_anchor,
                    status="unavailable",
                    truncated=truncated,
                    error=f"GitLab 反向祖先校验返回非法载荷（{repo}）",
                )
            if rev_data.get("compare_timeout") is True:
                return _make_integrity_result(
                    repo=repo,
                    baseline_branch=baseline_branch,
                    anchor_sha=clean_anchor,
                    status="unavailable",
                    truncated=True,
                    error=f"GitLab 反向祖先校验超时截断（{repo} {baseline_branch}）",
                )
            if rev_data["commits"]:
                unlinked.append(
                    {
                        "sha": clean_anchor,
                        "reason": f"GitLab 基线 {baseline_branch} 已回退到不可变锚点 {clean_anchor[:12]} 之前或发生强推分叉（反向多出 {len(rev_data['commits'])} 个提交）",
                    }
                )

        for sha in compare_shas:
            try:
                mrs = client.paginate_list(
                    f"projects/{enc}/repository/commits/{_encode_ref(sha)}/merge_requests?per_page=100",
                    max_pages=max_pages,
                )
            except ForgeError as exc:
                if _is_pagination_truncation_error(exc):
                    truncated = True
                    unlinked.append({"sha": sha, "reason": f"提交关联 MR 分页截断：{exc}"})
                    continue
                return _make_integrity_result(
                    repo=repo,
                    baseline_branch=baseline_branch,
                    anchor_sha=clean_anchor,
                    status="unavailable",
                    truncated=truncated,
                    commits_checked=len(compare_shas),
                    unlinked_commits=unlinked,
                    pr_commits_verified=verified,
                    error=f"GitLab 查询提交 {sha[:8]} 关联 MR 失败：{exc}",
                )
            matched = False
            for mr in mrs:
                if not isinstance(mr, Mapping):
                    continue
                if str(mr.get("state") or "").strip().lower() != "merged":
                    continue
                if str(mr.get("target_branch") or "") != baseline_branch:
                    continue
                src_pid = mr.get("source_project_id")
                tgt_pid = mr.get("target_project_id")
                if src_pid is not None and tgt_pid is not None and src_pid != tgt_pid:
                    continue
                matched = True
                break
            if matched:
                verified.append(sha)
            else:
                unlinked.append({"sha": sha, "reason": f"基线提交 {sha[:12]} 未关联任何已合入 {baseline_branch} 的同仓 MR（疑似私推）"})

    compare_sha_set = set(compare_shas)
    missing_expected: list[str] = []
    for raw_exp in expected_commits:
        exp_sha = _clean_sha(raw_exp)
        if not exp_sha or any(_sha_matches(s, exp_sha) for s in compare_sha_set):
            continue
        try:
            c_obj = client.get_json(f"projects/{enc}/repository/commits/{_encode_ref(exp_sha)}")
            actual_sha = _clean_sha(c_obj.get("id") or c_obj.get("sha")) if isinstance(c_obj, Mapping) else ""
            if not _sha_matches(actual_sha, exp_sha):
                missing_expected.append(exp_sha)
        except ForgeNotFoundError:
            missing_expected.append(exp_sha)
        except ForgeError as exc:
            return _make_integrity_result(
                repo=repo,
                baseline_branch=baseline_branch,
                anchor_sha=clean_anchor,
                status="unavailable",
                truncated=truncated,
                commits_checked=len(compare_shas),
                unlinked_commits=unlinked,
                missing_expected_commits=missing_expected,
                pr_commits_verified=verified,
                error=f"GitLab 核验期望提交 {exp_sha[:8]} 失败：{exc}",
            )

    status = "mismatch" if (truncated or unlinked or missing_expected) else "ok"
    return _make_integrity_result(
        repo=repo,
        baseline_branch=baseline_branch,
        anchor_sha=clean_anchor,
        status=status,
        truncated=truncated,
        commits_checked=len(compare_shas),
        unlinked_commits=unlinked,
        missing_expected_commits=missing_expected,
        pr_commits_verified=verified,
    )


def inspect_fake_baseline_integrity(
    forge_data: Mapping[str, Any],
    repo: str,
    baseline_branch: str,
    *,
    anchor_sha: str | None = None,
    expected_commits: Sequence[str] = (),
    require_anchor: bool = True,
) -> dict[str, Any]:
    """Read-only FakeForge baseline integrity inspection supporting full test fixtures and legacy compat."""
    clean_anchor = _clean_sha(anchor_sha)
    repo_obj = (forge_data.get("repos") or {}).get(repo) if isinstance(forge_data.get("repos"), Mapping) else None
    baselines = repo_obj.get("baselines") if isinstance(repo_obj, Mapping) and isinstance(repo_obj.get("baselines"), Mapping) else {}
    bl_entry = baselines.get(baseline_branch) if isinstance(baselines, Mapping) else None

    known_pr_shas: set[str] = set()
    merged_pr_shas_on_baseline: set[str] = set()
    all_repos = forge_data.get("repos") if isinstance(forge_data.get("repos"), Mapping) else {}
    for _, r_data in all_repos.items():
        if not isinstance(r_data, Mapping):
            continue
        for iss in (r_data.get("issues") or {}).values():
            if not isinstance(iss, Mapping):
                continue
            for pr in (iss.get("prs") or {}).values():
                if not isinstance(pr, Mapping):
                    continue
                if str(pr.get("repo") or iss.get("repo") or "") != repo:
                    continue
                for fld in ("head", "merge_commit_sha", "squash_commit_sha"):
                    if s := _clean_sha(pr.get(fld)):
                        known_pr_shas.add(s)
                pr_base = str(pr.get("base_branch") or "")
                if pr.get("state") == "merged" and pr.get("merged") is True and (not pr_base or pr_base == baseline_branch):
                    for fld in ("head", "merge_commit_sha", "squash_commit_sha"):
                        if s := _clean_sha(pr.get(fld)):
                            merged_pr_shas_on_baseline.add(s)
    if isinstance(repo_obj, Mapping):
        for pr in repo_obj.get("extra_prs") or []:
            if not isinstance(pr, Mapping):
                continue
            for fld in ("head", "merge_commit_sha", "squash_commit_sha"):
                if s := _clean_sha(pr.get(fld)):
                    known_pr_shas.add(s)
            if pr.get("state") == "merged" and pr.get("merged") is True and str(pr.get("base_branch") or "") == baseline_branch:
                for fld in ("head", "merge_commit_sha", "squash_commit_sha"):
                    if s := _clean_sha(pr.get(fld)):
                        merged_pr_shas_on_baseline.add(s)

    if isinstance(bl_entry, Mapping):
        if bl_entry.get("unavailable") is True:
            return _make_integrity_result(
                repo=repo,
                baseline_branch=baseline_branch,
                anchor_sha=clean_anchor,
                status="unavailable",
                error=str(bl_entry.get("error") or f"基线 {repo}:{baseline_branch} 完整性查询不可用"),
            )
        if require_anchor and bl_entry.get("require_anchor") is True and not clean_anchor:
            return _make_integrity_result(
                repo=repo,
                baseline_branch=baseline_branch,
                anchor_sha="",
                status="unavailable",
                error=f"仓库 {repo} 基线 {baseline_branch} 缺少不可变起点锚点 baseline_anchor_sha",
            )
        truncated = bool(bl_entry.get("truncated") is True)
        extra_known = {_clean_sha(s) for s in (bl_entry.get("known_commits") or []) if _clean_sha(s)}
        raw_commits = bl_entry.get("commits") or []
        unlinked: list[dict[str, Any]] = []
        verified: list[str] = []
        seen_commit_shas: set[str] = set()
        for item in raw_commits:
            if isinstance(item, Mapping):
                sha = _clean_sha(item.get("sha"))
                if not sha:
                    continue
                seen_commit_shas.add(sha)
                if clean_anchor and sha == clean_anchor:
                    continue
                linked_pr = str(item.get("merged_pr") or "")
                linked_base = str(item.get("base_branch") or baseline_branch)
                is_linked = (
                    (bool(linked_pr) and linked_base == baseline_branch)
                    or (item.get("via_pr") is True and linked_base == baseline_branch)
                    or (sha in merged_pr_shas_on_baseline)
                )
                if is_linked:
                    verified.append(sha)
                else:
                    unlinked.append({"sha": sha, "reason": f"基线提交 {sha[:12]} 未关联已合入 {baseline_branch} 的 PR（疑似私推）"})
            elif isinstance(item, str) and item.strip():
                sha = item.strip()
                seen_commit_shas.add(sha)
                if clean_anchor and sha == clean_anchor:
                    continue
                if sha in merged_pr_shas_on_baseline:
                    verified.append(sha)
                else:
                    unlinked.append({"sha": sha, "reason": f"基线提交 {sha[:12]} 未关联已合入 {baseline_branch} 的 PR（疑似私推）"})

        all_known = known_pr_shas | extra_known | seen_commit_shas
        missing_expected = [
            s for s in (_clean_sha(x) for x in expected_commits)
            if s and not any(_sha_matches(k, s) for k in all_known)
        ]
        status = "mismatch" if (truncated or unlinked or missing_expected) else "ok"
        return _make_integrity_result(
            repo=repo,
            baseline_branch=baseline_branch,
            anchor_sha=clean_anchor,
            status=status,
            truncated=truncated,
            commits_checked=len(seen_commit_shas),
            unlinked_commits=unlinked,
            missing_expected_commits=missing_expected,
            pr_commits_verified=verified,
        )

    missing_expected = [
        s for s in (_clean_sha(x) for x in expected_commits)
        if s and not any(_sha_matches(k, s) for k in known_pr_shas)
    ]
    status = "mismatch" if missing_expected else "ok"
    return _make_integrity_result(
        repo=repo,
        baseline_branch=baseline_branch,
        anchor_sha=clean_anchor,
        status=status,
        truncated=False,
        commits_checked=len(merged_pr_shas_on_baseline),
        missing_expected_commits=missing_expected,
        pr_commits_verified=sorted(merged_pr_shas_on_baseline),
    )
