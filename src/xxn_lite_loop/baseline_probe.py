"""Low-level read-only Forge baseline integrity probes (zero engine/store/write_log imports)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import re
import threading
from typing import Any, Callable
from urllib.parse import quote

from .forge import ForgeError, ForgeNotFoundError, is_valid_git_branch_name
from .forge_http import CliHttpClient, DEFAULT_MAX_PAGES, run_readonly_bounded, validate_repo_slug

__all__ = [
    "GITHUB_COMPARE_MAX_COMMITS",
    "GITLAB_COMPARE_MAX_COMMITS",
    "inspect_fake_baseline_integrity",
    "inspect_fake_mainline_landing",
    "inspect_github_baseline_integrity",
    "inspect_github_mainline_landing",
    "inspect_gitlab_baseline_integrity",
    "inspect_gitlab_mainline_landing",
]

GITHUB_COMPARE_MAX_COMMITS = 250
GITLAB_COMPARE_MAX_COMMITS = 250
_FULL_SHA_40_RE = re.compile(r"^[0-9a-fA-F]{40}$")


def _encode_gitlab_project(repo: str) -> str:
    return quote(repo, safe="")


def _encode_ref(ref: str) -> str:
    return quote(ref, safe="")


def _clean_sha(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    s = value.strip()
    return s if s else ""


def _is_full_sha40(value: Any) -> bool:
    return isinstance(value, str) and _FULL_SHA_40_RE.fullmatch(value.strip()) is not None


def _parse_iso_tz(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.utcoffset() is None:
        return None
    return dt.astimezone(timezone.utc)


class _ProbeCompareCache:
    """Single-probe scoped cache with per-key single-flight for immutable 40-char SHA compares."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._compare: dict[tuple[str, str], tuple[bool, bool, bool]] = {}
        self._compare_inflight: dict[tuple[str, str], threading.Event] = {}
        self._verified_commits: set[str] = set()
        self._commit_inflight: dict[str, threading.Event] = {}

    def get_or_fetch_compare(
        self,
        key: tuple[str, str],
        fetcher: Callable[[], tuple[tuple[bool, bool, bool], bool]],
    ) -> tuple[bool, bool, bool]:
        while True:
            with self._lock:
                cached = self._compare.get(key)
                if cached is not None:
                    return cached
                inflight = self._compare_inflight.get(key)
                if inflight is None:
                    evt = threading.Event()
                    self._compare_inflight[key] = evt
                    break
            inflight.wait()

        try:
            result, cacheable = fetcher()
            if cacheable:
                with self._lock:
                    self._compare[key] = result
            return result
        finally:
            with self._lock:
                self._compare_inflight.pop(key, None)
            evt.set()

    def get_or_verify_commit(
        self,
        sha_key: str,
        fetcher: Callable[[], tuple[str, bool]],
    ) -> str:
        while True:
            with self._lock:
                if sha_key in self._verified_commits:
                    return "exists"
                inflight = self._commit_inflight.get(sha_key)
                if inflight is None:
                    evt = threading.Event()
                    self._commit_inflight[sha_key] = evt
                    break
            inflight.wait()

        try:
            status, cacheable = fetcher()
            if cacheable and status == "exists":
                with self._lock:
                    self._verified_commits.add(sha_key)
            return status
        finally:
            with self._lock:
                self._commit_inflight.pop(sha_key, None)
            evt.set()

    def is_commit_verified(self, sha: str) -> bool:
        if not _is_full_sha40(sha):
            return False
        with self._lock:
            return sha.strip().lower() in self._verified_commits

    def mark_commit_verified(self, sha: str) -> None:
        if _is_full_sha40(sha):
            with self._lock:
                self._verified_commits.add(sha.strip().lower())


def _github_is_ancestor(
    client: CliHttpClient,
    repo: str,
    ancestor_sha: str,
    desc_ref: str,
    *,
    cache: _ProbeCompareCache | None = None,
) -> tuple[bool, bool, bool]:
    """Return `(is_ancestor, compare_valid, truncated)` for GitHub `compare(desc_ref...ancestor_sha)`."""
    if _is_full_sha40(ancestor_sha) and _is_full_sha40(desc_ref) and ancestor_sha.strip().lower() == desc_ref.strip().lower():
        return True, True, False

    def _fetch() -> tuple[tuple[bool, bool, bool], bool]:
        ep = f"repos/{repo}/compare/{_encode_ref(desc_ref)}...{_encode_ref(ancestor_sha)}"
        try:
            data = client.get_json(ep)
        except ForgeNotFoundError:
            return (False, True, False), False
        except ForgeError:
            return (False, False, False), False
        if not isinstance(data, Mapping):
            return (False, False, False), False
        raw_commits = data.get("commits")
        if not isinstance(raw_commits, list):
            return (False, False, False), False
        total_commits = data.get("total_commits")
        truncated = (
            (isinstance(total_commits, int) and not isinstance(total_commits, bool) and total_commits > len(raw_commits))
            or len(raw_commits) >= GITHUB_COMPARE_MAX_COMMITS
        )
        if truncated:
            return (False, False, True), False
        status = str(data.get("status") or "").strip().lower()
        ahead_by = data.get("ahead_by")
        if isinstance(ahead_by, bool) or not isinstance(ahead_by, int):
            return (False, False, False), False
        is_anc = status in {"identical", "behind"} and ahead_by == 0
        cacheable = status in {"identical", "behind", "ahead", "diverged"}
        return (is_anc, True, False), cacheable

    if cache is not None and _is_full_sha40(ancestor_sha) and _is_full_sha40(desc_ref):
        return cache.get_or_fetch_compare((ancestor_sha.strip().lower(), desc_ref.strip().lower()), _fetch)
    result, _ = _fetch()
    return result


def _gitlab_verify_commit_exact(
    client: CliHttpClient,
    enc_repo: str,
    ancestor_sha: str,
    *,
    cache: _ProbeCompareCache | None = None,
) -> str:
    """Verify commit exists on GitLab with exact SHA match. Returns `'exists'`, `'missing'`, or `'error'`."""
    clean_sha = ancestor_sha.strip()

    def _fetch_commit() -> tuple[str, bool]:
        try:
            c_obj = client.get_json(f"projects/{enc_repo}/repository/commits/{_encode_ref(clean_sha)}")
        except ForgeNotFoundError:
            return "missing", False
        except ForgeError:
            return "error", False
        actual = _clean_sha(c_obj.get("id") or c_obj.get("sha")) if isinstance(c_obj, Mapping) else ""
        if not actual or actual.lower() != clean_sha.lower():
            return "missing", False
        return "exists", True

    if cache is not None and _is_full_sha40(clean_sha):
        return cache.get_or_verify_commit(clean_sha.lower(), _fetch_commit)
    status, _ = _fetch_commit()
    return status


def _gitlab_is_ancestor(
    client: CliHttpClient,
    enc_repo: str,
    ancestor_sha: str,
    desc_ref: str,
    *,
    cache: _ProbeCompareCache | None = None,
) -> tuple[bool, bool, bool]:
    """Return `(is_ancestor, compare_valid, truncated)` for GitLab `compare?from=desc_ref&to=ancestor_sha`."""
    if _is_full_sha40(ancestor_sha) and _is_full_sha40(desc_ref) and ancestor_sha.strip().lower() == desc_ref.strip().lower():
        return True, True, False
    can_cache = cache is not None and _is_full_sha40(ancestor_sha) and _is_full_sha40(desc_ref)

    def _fetch() -> tuple[tuple[bool, bool, bool], bool]:
        ep = f"projects/{enc_repo}/repository/compare?from={_encode_ref(desc_ref)}&to={_encode_ref(ancestor_sha)}"
        try:
            data = client.get_json(ep)
        except ForgeNotFoundError:
            return (False, True, False), False
        except ForgeError:
            return (False, False, False), False
        if not isinstance(data, Mapping):
            return (False, False, False), False
        if data.get("compare_timeout") is True or data.get("truncated") is True:
            return (False, False, True), False
        raw_commits = data.get("commits")
        if not isinstance(raw_commits, list):
            return (False, False, False), False
        if len(raw_commits) >= GITLAB_COMPARE_MAX_COMMITS:
            return (False, False, True), False
        if raw_commits:
            return (False, True, False), True
        # Verify commit object exists on platform with exact SHA to rule out phantom refs returning empty commits.
        commit_status = _gitlab_verify_commit_exact(client, enc_repo, ancestor_sha, cache=cache if can_cache else None)
        if commit_status == "exists":
            return (True, True, False), True
        if commit_status == "missing":
            return (False, True, False), False
        return (False, False, False), False

    if can_cache and cache is not None:
        return cache.get_or_fetch_compare((ancestor_sha.strip().lower(), desc_ref.strip().lower()), _fetch)
    result, _ = _fetch()
    return result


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
    base_repo = base_obj.get("repo") if isinstance(base_obj.get("repo"), Mapping) else None
    base_full = str(base_repo.get("full_name") or "").strip() if isinstance(base_repo, Mapping) else ""
    if not base_full or base_full.lower() != repo.lower():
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
    expected_landed_commits: Sequence[str] = (),
    max_pages: int = DEFAULT_MAX_PAGES,
    require_anchor: bool = True,
    target_ref: str | None = None,
) -> dict[str, Any]:
    """Read-only GitHub baseline integrity inspection over `anchor_sha...(target_ref or baseline_branch)`."""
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
    effective_ref = baseline_branch
    if target_ref is not None:
        clean_target = _clean_sha(target_ref)
        if not _is_full_sha40(clean_target):
            return _make_integrity_result(
                repo=repo,
                baseline_branch=baseline_branch,
                anchor_sha=clean_anchor,
                status="unavailable",
                error=f"非法比较目标 SHA（须为 40 位完整 hex SHA）：{target_ref!r}",
            )
        effective_ref = clean_target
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
    compare_cache = _ProbeCompareCache()

    if clean_anchor:
        compare_ep = f"repos/{repo}/compare/{_encode_ref(clean_anchor)}...{_encode_ref(effective_ref)}"
        try:
            compare_data = client.get_json(compare_ep)
        except ForgeError as exc:
            return _make_integrity_result(
                repo=repo,
                baseline_branch=baseline_branch,
                anchor_sha=clean_anchor,
                status="unavailable",
                error=f"GitHub compare 查询失败（{repo} {clean_anchor[:8]}...{effective_ref}）：{exc}",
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
        if compare_status not in {"identical", "ahead", "behind", "diverged"}:
            return _make_integrity_result(
                repo=repo,
                baseline_branch=baseline_branch,
                anchor_sha=clean_anchor,
                status="unavailable",
                error=f"GitHub compare 缺少合法 status 字段（{repo} {clean_anchor[:8]}...{effective_ref}）：{compare_data.get('status')!r}",
            )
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
        def _fetch_commit_pulls(sha: str) -> tuple[str, Any]:
            try:
                pulls = client.paginate_list(
                    f"repos/{repo}/commits/{_encode_ref(sha)}/pulls?per_page=100",
                    max_pages=max_pages,
                )
                return "ok", pulls
            except ForgeError as exc:
                if _is_pagination_truncation_error(exc):
                    return "truncated", exc
                return "error", exc

        pull_outcomes = run_readonly_bounded(compare_shas, _fetch_commit_pulls)
        for sha, (kind, payload) in zip(compare_shas, pull_outcomes):
            if kind == "truncated":
                truncated = True
                unlinked.append({"sha": sha, "reason": f"提交关联 PR 分页截断：{payload}"})
                continue
            if kind == "error":
                return _make_integrity_result(
                    repo=repo,
                    baseline_branch=baseline_branch,
                    anchor_sha=clean_anchor,
                    status="unavailable",
                    truncated=truncated,
                    commits_checked=len(compare_shas),
                    unlinked_commits=unlinked,
                    pr_commits_verified=verified,
                    error=f"GitHub 查询提交 {sha[:8]} 关联 PR 失败：{payload}",
                )
            matched = any(_is_same_github_repo_pr(pr, repo, baseline_branch) for pr in payload if isinstance(pr, Mapping))
            if matched:
                verified.append(sha)
            else:
                unlinked.append({"sha": sha, "reason": f"基线提交 {sha[:12]} 未关联任何已合入 {baseline_branch} 的同仓 PR（疑似私推或跨 fork PR）"})

    compare_sha_set = set(compare_shas)
    missing_expected: list[str] = []
    landed_cache = compare_cache if target_ref is not None else None
    landed_candidates = [
        exp_sha
        for raw_landed in expected_landed_commits
        if (exp_sha := _clean_sha(raw_landed)) and not any(_sha_matches(s, exp_sha) for s in compare_sha_set)
    ]
    landed_results = run_readonly_bounded(
        landed_candidates,
        lambda exp_sha: _github_is_ancestor(client, repo, exp_sha, effective_ref, cache=landed_cache),
    )
    for exp_sha, (is_anc, cmp_valid, cmp_trunc) in zip(landed_candidates, landed_results):
        if exp_sha in missing_expected:
            continue
        if not cmp_valid:
            return _make_integrity_result(
                repo=repo,
                baseline_branch=baseline_branch,
                anchor_sha=clean_anchor,
                status="unavailable",
                truncated=truncated or cmp_trunc,
                commits_checked=len(compare_shas),
                unlinked_commits=unlinked,
                missing_expected_commits=missing_expected,
                pr_commits_verified=verified,
                error=f"GitHub 核验实际基线落点 {exp_sha[:8]} 可达性失败（compare 不可用或截断）",
            )
        if not is_anc:
            missing_expected.append(exp_sha)

    exp_candidates: list[str] = []
    seen_exp: set[str] = set()
    for raw_exp in expected_commits:
        exp_sha = _clean_sha(raw_exp)
        if (
            not exp_sha
            or exp_sha in missing_expected
            or exp_sha in seen_exp
            or any(_sha_matches(s, exp_sha) for s in compare_sha_set)
        ):
            continue
        seen_exp.add(exp_sha)
        exp_candidates.append(exp_sha)

    def _check_gh_expected_commit(exp_sha: str) -> tuple[str, ForgeError | None]:
        try:
            c_obj = client.get_json(f"repos/{repo}/commits/{_encode_ref(exp_sha)}")
            actual_sha = _clean_sha(c_obj.get("sha")) if isinstance(c_obj, Mapping) else ""
            return ("ok" if _sha_matches(actual_sha, exp_sha) else "missing"), None
        except ForgeNotFoundError:
            return "missing", None
        except ForgeError as exc:
            return "error", exc

    exp_outcomes = run_readonly_bounded(exp_candidates, _check_gh_expected_commit)
    for exp_sha, (kind, err) in zip(exp_candidates, exp_outcomes):
        if kind == "error":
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
                error=f"GitHub 核验期望提交 {exp_sha[:8]} 失败：{err}",
            )
        if kind == "missing":
            missing_expected.append(exp_sha)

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
    expected_landed_commits: Sequence[str] = (),
    max_pages: int = DEFAULT_MAX_PAGES,
    require_anchor: bool = True,
    target_ref: str | None = None,
) -> dict[str, Any]:
    """Read-only GitLab baseline integrity inspection over `from=anchor_sha&to=(target_ref or baseline_branch)`."""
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
    effective_ref = baseline_branch
    if target_ref is not None:
        clean_target = _clean_sha(target_ref)
        if not _is_full_sha40(clean_target):
            return _make_integrity_result(
                repo=repo,
                baseline_branch=baseline_branch,
                anchor_sha=clean_anchor,
                status="unavailable",
                error=f"非法比较目标 SHA（须为 40 位完整 hex SHA）：{target_ref!r}",
            )
        effective_ref = clean_target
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
    compare_cache = _ProbeCompareCache()

    if clean_anchor:
        compare_ep = f"projects/{enc}/repository/compare?from={_encode_ref(clean_anchor)}&to={_encode_ref(effective_ref)}"
        try:
            compare_data = client.get_json(compare_ep)
        except ForgeError as exc:
            return _make_integrity_result(
                repo=repo,
                baseline_branch=baseline_branch,
                anchor_sha=clean_anchor,
                status="unavailable",
                error=f"GitLab compare 查询失败（{repo} {clean_anchor[:8]}...{effective_ref}）：{exc}",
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

        # Verify ancestry: anchor_sha MUST still be an ancestor of effective_ref (reverse compare must have 0 commits).
        if compare_data.get("compare_same_ref") is not True:
            rev_ep = f"projects/{enc}/repository/compare?from={_encode_ref(effective_ref)}&to={_encode_ref(clean_anchor)}"
            try:
                rev_data = client.get_json(rev_ep)
            except ForgeError as exc:
                return _make_integrity_result(
                    repo=repo,
                    baseline_branch=baseline_branch,
                    anchor_sha=clean_anchor,
                    status="unavailable",
                    truncated=truncated,
                    error=f"GitLab 反向祖先校验失败（{repo} {effective_ref}...{clean_anchor[:8]}）：{exc}",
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

        def _fetch_commit_mrs(sha: str) -> tuple[str, Any]:
            try:
                mrs = client.paginate_list(
                    f"projects/{enc}/repository/commits/{_encode_ref(sha)}/merge_requests?per_page=100",
                    max_pages=max_pages,
                )
                return "ok", mrs
            except ForgeError as exc:
                if _is_pagination_truncation_error(exc):
                    return "truncated", exc
                return "error", exc

        mr_outcomes = run_readonly_bounded(compare_shas, _fetch_commit_mrs)
        for sha, (kind, payload) in zip(compare_shas, mr_outcomes):
            if kind == "truncated":
                truncated = True
                unlinked.append({"sha": sha, "reason": f"提交关联 MR 分页截断：{payload}"})
                continue
            if kind == "error":
                return _make_integrity_result(
                    repo=repo,
                    baseline_branch=baseline_branch,
                    anchor_sha=clean_anchor,
                    status="unavailable",
                    truncated=truncated,
                    commits_checked=len(compare_shas),
                    unlinked_commits=unlinked,
                    pr_commits_verified=verified,
                    error=f"GitLab 查询提交 {sha[:8]} 关联 MR 失败：{payload}",
                )
            matched = False
            for mr in payload:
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
    landed_cache = compare_cache if target_ref is not None else None
    landed_candidates = [
        exp_sha
        for raw_landed in expected_landed_commits
        if (exp_sha := _clean_sha(raw_landed)) and not any(_sha_matches(s, exp_sha) for s in compare_sha_set)
    ]
    landed_results = run_readonly_bounded(
        landed_candidates,
        lambda exp_sha: _gitlab_is_ancestor(client, enc, exp_sha, effective_ref, cache=landed_cache),
    )
    for exp_sha, (is_anc, cmp_valid, cmp_trunc) in zip(landed_candidates, landed_results):
        if exp_sha in missing_expected:
            continue
        if not cmp_valid:
            return _make_integrity_result(
                repo=repo,
                baseline_branch=baseline_branch,
                anchor_sha=clean_anchor,
                status="unavailable",
                truncated=truncated or cmp_trunc,
                commits_checked=len(compare_shas),
                unlinked_commits=unlinked,
                missing_expected_commits=missing_expected,
                pr_commits_verified=verified,
                error=f"GitLab 核验实际基线落点 {exp_sha[:8]} 可达性失败（compare 超时/截断或不可用）",
            )
        if not is_anc:
            missing_expected.append(exp_sha)

    exp_candidates: list[str] = []
    seen_exp: set[str] = set()
    for raw_exp in expected_commits:
        exp_sha = _clean_sha(raw_exp)
        if (
            not exp_sha
            or exp_sha in missing_expected
            or exp_sha in seen_exp
            or any(_sha_matches(s, exp_sha) for s in compare_sha_set)
        ):
            continue
        seen_exp.add(exp_sha)
        exp_candidates.append(exp_sha)

    def _check_gl_expected_commit(exp_sha: str) -> tuple[str, ForgeError | None]:
        if compare_cache.is_commit_verified(exp_sha):
            return "ok", None
        try:
            c_obj = client.get_json(f"projects/{enc}/repository/commits/{_encode_ref(exp_sha)}")
            actual_sha = _clean_sha(c_obj.get("id") or c_obj.get("sha")) if isinstance(c_obj, Mapping) else ""
            if _sha_matches(actual_sha, exp_sha):
                if _is_full_sha40(exp_sha) and actual_sha.lower() == exp_sha.lower():
                    compare_cache.mark_commit_verified(exp_sha)
                return "ok", None
            return "missing", None
        except ForgeNotFoundError:
            return "missing", None
        except ForgeError as exc:
            return "error", exc

    exp_outcomes = run_readonly_bounded(exp_candidates, _check_gl_expected_commit)
    for exp_sha, (kind, err) in zip(exp_candidates, exp_outcomes):
        if kind == "error":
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
                error=f"GitLab 核验期望提交 {exp_sha[:8]} 失败：{err}",
            )
        if kind == "missing":
            missing_expected.append(exp_sha)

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
    expected_landed_commits: Sequence[str] = (),
    require_anchor: bool = True,
    target_ref: str | None = None,
) -> dict[str, Any]:
    """Read-only FakeForge baseline integrity inspection supporting full test fixtures and legacy compat."""
    clean_anchor = _clean_sha(anchor_sha)
    if not baseline_branch or not baseline_branch.startswith("loop/"):
        return _make_integrity_result(
            repo=repo,
            baseline_branch=str(baseline_branch or ""),
            anchor_sha=clean_anchor,
            status="unavailable",
            error=f"非法需求基线分支名：{baseline_branch!r}",
        )
    clean_target = ""
    if target_ref is not None:
        clean_target = _clean_sha(target_ref)
        if not _is_full_sha40(clean_target):
            return _make_integrity_result(
                repo=repo,
                baseline_branch=baseline_branch,
                anchor_sha=clean_anchor,
                status="unavailable",
                error=f"非法比较目标 SHA（须为 40 位完整 hex SHA）：{target_ref!r}",
            )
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
                for fld in ("head", "merge_commit_sha", "squash_commit_sha", "landed_sha"):
                    if s := _clean_sha(pr.get(fld)):
                        known_pr_shas.add(s)
                pr_base = str(pr.get("base_branch") or "")
                if pr.get("state") == "merged" and pr.get("merged") is True and (not pr_base or pr_base == baseline_branch):
                    for fld in ("head", "merge_commit_sha", "squash_commit_sha", "landed_sha"):
                        if s := _clean_sha(pr.get(fld)):
                            merged_pr_shas_on_baseline.add(s)
    if isinstance(repo_obj, Mapping):
        for pr in repo_obj.get("extra_prs") or []:
            if not isinstance(pr, Mapping):
                continue
            for fld in ("head", "merge_commit_sha", "squash_commit_sha", "landed_sha"):
                if s := _clean_sha(pr.get(fld)):
                    known_pr_shas.add(s)
            if pr.get("state") == "merged" and pr.get("merged") is True and str(pr.get("base_branch") or "") == baseline_branch:
                for fld in ("head", "merge_commit_sha", "squash_commit_sha", "landed_sha"):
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
        if bl_entry.get("deleted") is True:
            if not clean_target:
                return _make_integrity_result(
                    repo=repo,
                    baseline_branch=baseline_branch,
                    anchor_sha=clean_anchor,
                    status="unavailable",
                    error=f"基线 {repo}:{baseline_branch} 已删除且无有效不可变目标 SHA（404 fail-closed）",
                )
            recorded_tip = _clean_sha(bl_entry.get("deleted_tip") or bl_entry.get("tip") or bl_entry.get("head"))
            if recorded_tip and recorded_tip.lower() != clean_target.lower():
                return _make_integrity_result(
                    repo=repo,
                    baseline_branch=baseline_branch,
                    anchor_sha=clean_anchor,
                    status="unavailable",
                    error=f"基线 {repo}:{baseline_branch} 目标 SHA {clean_target[:12]} 与已删基线快照 {recorded_tip[:12]} 不符",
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
        reachable_extra = {_clean_sha(s) for s in (bl_entry.get("reachable_commits") or []) if _clean_sha(s)}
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

        landed_reachable = seen_commit_shas | reachable_extra
        missing_expected: list[str] = []
        for raw_landed in expected_landed_commits:
            s = _clean_sha(raw_landed)
            if s and s not in missing_expected and not any(_sha_matches(k, s) for k in landed_reachable):
                missing_expected.append(s)

        all_known = known_pr_shas | extra_known | seen_commit_shas | reachable_extra
        for raw_exp in expected_commits:
            s = _clean_sha(raw_exp)
            if s and s not in missing_expected and not any(_sha_matches(k, s) for k in all_known):
                missing_expected.append(s)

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

    missing_expected = []
    for raw_landed in expected_landed_commits:
        s = _clean_sha(raw_landed)
        if s and s not in missing_expected and not any(_sha_matches(k, s) for k in merged_pr_shas_on_baseline):
            missing_expected.append(s)
    for raw_exp in expected_commits:
        s = _clean_sha(raw_exp)
        if s and s not in missing_expected and not any(_sha_matches(k, s) for k in known_pr_shas):
            missing_expected.append(s)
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


# ---------------------------------------------------------------------------
# D1-A Read-only Mainline Landing Probes (GitHub / GitLab / FakeForge)
# ---------------------------------------------------------------------------

def _normalize_required_shas(raw: Sequence[str]) -> tuple[list[str], bool]:
    """Deduplicate and validate required 40-char stage commits. Returns `(shas, all_valid)`."""
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        s = _clean_sha(item)
        if not s:
            return [], False
        if not _is_full_sha40(s):
            return [], False
        low = s.lower()
        if low not in seen:
            seen.add(low)
            out.append(s)
    return out, bool(out)


def _make_mainline_result(
    *,
    repo: str,
    default_branch: str,
    baseline_branch: str,
    baseline_deleted: bool,
    baseline_tip: str | None,
    anchor_sha: str | None,
    expected_baseline_tip: str | None,
    required_stage_commits: Sequence[str],
    latest_stage_merged_at: str | None,
    baseline_covers_required: bool,
    prs: Sequence[Mapping[str, Any]],
    direct_ancestry: Mapping[str, Any] | None,
    verified: bool,
    method: str | None = None,
    verified_baseline_tip: str | None = None,
    verified_pr: str | None = None,
    verified_landed_sha: str | None = None,
    legacy_exempt: bool = False,
    error: str = "",
) -> dict[str, Any]:
    return {
        "repo": repo,
        "default_branch": default_branch,
        "baseline_branch": baseline_branch,
        "baseline_deleted": bool(baseline_deleted),
        "baseline_tip": baseline_tip if (not baseline_deleted and baseline_tip) else None,
        "anchor_sha": anchor_sha or None,
        "expected_baseline_tip": expected_baseline_tip or None,
        "required_stage_commits": list(required_stage_commits),
        "latest_stage_merged_at": latest_stage_merged_at or None,
        "baseline_covers_required": bool(baseline_covers_required),
        "prs": [dict(p) for p in prs],
        "direct_ancestry": dict(direct_ancestry) if isinstance(direct_ancestry, Mapping) else None,
        "verified": bool(verified),
        "method": method,
        "verified_baseline_tip": verified_baseline_tip,
        "verified_pr": verified_pr,
        "verified_landed_sha": verified_landed_sha,
        "legacy_exempt": bool(legacy_exempt),
        "error": str(error),
    }


def _evaluate_mainline_landing_evidence(
    *,
    repo: str,
    default_branch: str,
    baseline_branch: str,
    baseline_deleted: bool,
    baseline_tip: str | None,
    anchor_sha: str | None,
    expected_baseline_tip: str | None,
    required_stage_commits: list[str],
    latest_stage_merged_at: str | None,
    baseline_covers_required: bool,
    prs: list[dict[str, Any]],
    direct_ancestry: dict[str, Any] | None,
) -> dict[str, Any]:
    """Shared deterministic Path 1 (PR/MR) + Path 2 (direct ancestry) verifier."""
    latest_dt = _parse_iso_tz(latest_stage_merged_at)
    for pr in prs:
        if (
            pr.get("pr") is None
            or pr.get("state") != "merged"
            or pr.get("merged") is not True
            or pr.get("same_repo") is not True
            or pr.get("head_branch") != baseline_branch
            or pr.get("base_branch") != default_branch
            or pr.get("covers_required_commits") is not True
            or pr.get("landed_on_default") is not True
            or pr.get("compare_valid") is not True
            or not _is_full_sha40(pr.get("head"))
            or not _is_full_sha40(pr.get("landed_sha"))
        ):
            continue
        pr_head = str(pr["head"])
        matched = False
        if not baseline_deleted:
            if (baseline_tip and pr_head.lower() == baseline_tip.lower()) or (
                pr.get("covers_baseline") is True and baseline_covers_required
            ):
                matched = True
        elif expected_baseline_tip is not None:
            if pr_head.lower() == expected_baseline_tip.lower():
                matched = True
        else:
            pr_dt = _parse_iso_tz(pr.get("merged_at"))
            if latest_dt is not None and pr_dt is not None and pr_dt >= latest_dt:
                matched = True
        if matched:
            return _make_mainline_result(
                repo=repo,
                default_branch=default_branch,
                baseline_branch=baseline_branch,
                baseline_deleted=baseline_deleted,
                baseline_tip=baseline_tip,
                anchor_sha=anchor_sha,
                expected_baseline_tip=expected_baseline_tip,
                required_stage_commits=required_stage_commits,
                latest_stage_merged_at=latest_stage_merged_at,
                baseline_covers_required=baseline_covers_required,
                prs=prs,
                direct_ancestry=direct_ancestry,
                verified=True,
                method="pr",
                verified_baseline_tip=pr_head,
                verified_pr=str(pr["pr"]),
                verified_landed_sha=str(pr["landed_sha"]),
            )

    if (
        not baseline_deleted
        and _is_full_sha40(anchor_sha)
        and _is_full_sha40(baseline_tip)
        and str(baseline_tip).lower() != str(anchor_sha).lower()
        and baseline_covers_required
        and isinstance(direct_ancestry, Mapping)
        and str(direct_ancestry.get("baseline_tip") or "").lower() == str(baseline_tip).lower()
        and all(
            direct_ancestry.get(fld) is True
            for fld in ("on_default", "non_empty_vs_anchor", "covers_required_commits", "compare_valid")
        )
    ):
        return _make_mainline_result(
            repo=repo,
            default_branch=default_branch,
            baseline_branch=baseline_branch,
            baseline_deleted=baseline_deleted,
            baseline_tip=baseline_tip,
            anchor_sha=anchor_sha,
            expected_baseline_tip=expected_baseline_tip,
            required_stage_commits=required_stage_commits,
            latest_stage_merged_at=latest_stage_merged_at,
            baseline_covers_required=baseline_covers_required,
            prs=prs,
            direct_ancestry=direct_ancestry,
            verified=True,
            method="direct_ancestry",
            verified_baseline_tip=str(baseline_tip),
            verified_landed_sha=str(baseline_tip),
        )

    if baseline_deleted:
        reason = (
            f"仓库 {repo} 基线分支 {baseline_branch} 已删除，且未找到精确匹配快照"
            f"（expected_baseline_tip={expected_baseline_tip or '无'}）并落盘默认分支 {default_branch} 的同仓已合 PR/MR"
        )
    else:
        reason = (
            f"仓库 {repo} 尚未核实基线 {baseline_branch}（tip={str(baseline_tip or '')[:12]}）"
            f"已真实合入默认分支 {default_branch}"
        )
    return _make_mainline_result(
        repo=repo,
        default_branch=default_branch,
        baseline_branch=baseline_branch,
        baseline_deleted=baseline_deleted,
        baseline_tip=baseline_tip,
        anchor_sha=anchor_sha,
        expected_baseline_tip=expected_baseline_tip,
        required_stage_commits=required_stage_commits,
        latest_stage_merged_at=latest_stage_merged_at,
        baseline_covers_required=baseline_covers_required,
        prs=prs,
        direct_ancestry=direct_ancestry,
        verified=False,
        error=reason,
    )


def inspect_github_mainline_landing(
    client: CliHttpClient,
    repo: str,
    baseline_branch: str,
    *,
    anchor_sha: str | None = None,
    required_stage_commits: Sequence[str] = (),
    latest_stage_merged_at: str | None = None,
    expected_baseline_tip: str | None = None,
    max_pages: int = DEFAULT_MAX_PAGES,
) -> dict[str, Any]:
    """Read-only GitHub verification of whether `baseline_branch` landed on `repo`'s default branch."""
    validate_repo_slug("github", repo)
    clean_anchor = _clean_sha(anchor_sha) if _is_full_sha40(anchor_sha) else None
    clean_expected_tip = _clean_sha(expected_baseline_tip) if _is_full_sha40(expected_baseline_tip) else None
    clean_latest_at = latest_stage_merged_at.strip() if isinstance(latest_stage_merged_at, str) and latest_stage_merged_at.strip() else None

    if not baseline_branch or not baseline_branch.startswith("loop/") or not is_valid_git_branch_name(baseline_branch):
        return _make_mainline_result(
            repo=repo, default_branch="", baseline_branch=str(baseline_branch or ""),
            baseline_deleted=False, baseline_tip=None, anchor_sha=clean_anchor,
            expected_baseline_tip=clean_expected_tip, required_stage_commits=(),
            latest_stage_merged_at=clean_latest_at, baseline_covers_required=False,
            prs=[], direct_ancestry=None, verified=False,
            error=f"非法需求基线分支名：{baseline_branch!r}",
        )

    req_shas, req_ok = _normalize_required_shas(required_stage_commits)
    if not req_ok:
        return _make_mainline_result(
            repo=repo, default_branch="", baseline_branch=baseline_branch,
            baseline_deleted=False, baseline_tip=None, anchor_sha=clean_anchor,
            expected_baseline_tip=clean_expected_tip, required_stage_commits=(),
            latest_stage_merged_at=clean_latest_at, baseline_covers_required=False,
            prs=[], direct_ancestry=None, verified=False,
            error=f"仓库 {repo} 缺少有效的必需阶段落盘提交 SHA（fail-closed）",
        )

    try:
        repo_meta = client.get_json(f"repos/{repo}")
    except ForgeError as exc:
        return _make_mainline_result(
            repo=repo, default_branch="", baseline_branch=baseline_branch,
            baseline_deleted=False, baseline_tip=None, anchor_sha=clean_anchor,
            expected_baseline_tip=clean_expected_tip, required_stage_commits=req_shas,
            latest_stage_merged_at=clean_latest_at, baseline_covers_required=False,
            prs=[], direct_ancestry=None, verified=False,
            error=f"GitHub 读取仓库 {repo} 默认分支失败：{exc}",
        )
    default_branch = str(repo_meta.get("default_branch") or "").strip() if isinstance(repo_meta, Mapping) else ""
    if not is_valid_git_branch_name(default_branch) or default_branch == baseline_branch:
        return _make_mainline_result(
            repo=repo, default_branch=default_branch, baseline_branch=baseline_branch,
            baseline_deleted=False, baseline_tip=None, anchor_sha=clean_anchor,
            expected_baseline_tip=clean_expected_tip, required_stage_commits=req_shas,
            latest_stage_merged_at=clean_latest_at, baseline_covers_required=False,
            prs=[], direct_ancestry=None, verified=False,
            error=f"GitHub 仓库 {repo} 返回非法默认分支：{default_branch!r}",
        )

    baseline_deleted = False
    baseline_tip: str | None = None
    try:
        br_data = client.get_json(f"repos/{repo}/branches/{_encode_ref(baseline_branch)}")
        commit_obj = br_data.get("commit") if isinstance(br_data, Mapping) else None
        raw_tip = _clean_sha(commit_obj.get("sha")) if isinstance(commit_obj, Mapping) else ""
        if not _is_full_sha40(raw_tip):
            return _make_mainline_result(
                repo=repo, default_branch=default_branch, baseline_branch=baseline_branch,
                baseline_deleted=False, baseline_tip=None, anchor_sha=clean_anchor,
                expected_baseline_tip=clean_expected_tip, required_stage_commits=req_shas,
                latest_stage_merged_at=clean_latest_at, baseline_covers_required=False,
                prs=[], direct_ancestry=None, verified=False,
                error=f"GitHub 基线分支 {repo}:{baseline_branch} 返回无效提交号",
            )
        baseline_tip = raw_tip
    except ForgeNotFoundError:
        baseline_deleted = True
        baseline_tip = None
    except ForgeError as exc:
        return _make_mainline_result(
            repo=repo, default_branch=default_branch, baseline_branch=baseline_branch,
            baseline_deleted=False, baseline_tip=None, anchor_sha=clean_anchor,
            expected_baseline_tip=clean_expected_tip, required_stage_commits=req_shas,
            latest_stage_merged_at=clean_latest_at, baseline_covers_required=False,
            prs=[], direct_ancestry=None, verified=False,
            error=f"GitHub 查询基线分支 {repo}:{baseline_branch} 失败：{exc}",
        )

    compare_cache = _ProbeCompareCache()
    baseline_covers_required = False
    if not baseline_deleted and baseline_tip is not None:
        cov_results = run_readonly_bounded(
            req_shas,
            lambda sha: _github_is_ancestor(client, repo, sha, baseline_tip, cache=compare_cache),
        )
        baseline_covers_required = all(cmp_valid and is_anc for is_anc, cmp_valid, _ in cov_results)

    repo_owner = repo.split("/", 1)[0]
    head_filter = f"{repo_owner}:{baseline_branch}"
    pulls_ep = (
        f"repos/{repo}/pulls?state=closed&base={_encode_ref(default_branch)}"
        f"&head={_encode_ref(head_filter)}&per_page=100"
    )
    try:
        raw_pulls = client.paginate_list(pulls_ep, max_pages=max_pages)
    except ForgeError as exc:
        return _make_mainline_result(
            repo=repo, default_branch=default_branch, baseline_branch=baseline_branch,
            baseline_deleted=baseline_deleted, baseline_tip=baseline_tip, anchor_sha=clean_anchor,
            expected_baseline_tip=clean_expected_tip, required_stage_commits=req_shas,
            latest_stage_merged_at=clean_latest_at, baseline_covers_required=baseline_covers_required,
            prs=[], direct_ancestry=None, verified=False,
            error=f"GitHub 查询主干 PR 失败（{repo} {baseline_branch}->{default_branch}）：{exc}",
        )

    eligible_pulls: list[tuple[Mapping[str, Any], int, bool, str, str]] = []
    for raw_pr in raw_pulls:
        if not isinstance(raw_pr, Mapping) or not raw_pr.get("merged_at"):
            continue
        base_obj = raw_pr.get("base") if isinstance(raw_pr.get("base"), Mapping) else {}
        head_obj = raw_pr.get("head") if isinstance(raw_pr.get("head"), Mapping) else {}
        if str(base_obj.get("ref") or "") != default_branch or str(head_obj.get("ref") or "") != baseline_branch:
            continue
        same_repo = _is_same_github_repo_pr(raw_pr, repo, default_branch)
        pr_num = raw_pr.get("number")
        if isinstance(pr_num, bool) or not isinstance(pr_num, int):
            continue
        pr_head = _clean_sha(head_obj.get("sha"))
        landed_sha = _clean_sha(raw_pr.get("merge_commit_sha"))
        eligible_pulls.append((raw_pr, pr_num, same_repo, pr_head, landed_sha))

    def _build_gh_pr_evidence(item: tuple[Mapping[str, Any], int, bool, str, str]) -> dict[str, Any]:
        raw_pr, pr_num, same_repo, pr_head, landed_sha = item
        compare_valid = True
        covers_required = False
        covers_baseline = False
        landed_on_default = False

        if same_repo and _is_full_sha40(pr_head):
            req_results = run_readonly_bounded(
                req_shas,
                lambda sha: _github_is_ancestor(client, repo, sha, pr_head, cache=compare_cache),
            )
            cov_ok = True
            for is_anc, c_ok, _ in req_results:
                if not c_ok:
                    compare_valid = False
                    cov_ok = False
                    break
                if not is_anc:
                    cov_ok = False
            covers_required = cov_ok and compare_valid
            if not baseline_deleted and baseline_tip is not None and compare_valid:
                if pr_head.lower() == baseline_tip.lower():
                    covers_baseline = True
                else:
                    b_anc, b_ok, _ = _github_is_ancestor(client, repo, baseline_tip, pr_head, cache=compare_cache)
                    if not b_ok:
                        compare_valid = False
                    covers_baseline = b_anc and b_ok
            if _is_full_sha40(landed_sha) and compare_valid:
                l_anc, l_ok, _ = _github_is_ancestor(client, repo, landed_sha, default_branch, cache=None)
                if not l_ok:
                    compare_valid = False
                landed_on_default = l_anc and l_ok

        return {
            "repo": repo,
            "pr": f"{repo}#{pr_num}",
            "head": pr_head or None,
            "head_branch": baseline_branch,
            "base_branch": default_branch,
            "same_repo": same_repo,
            "state": "merged",
            "merged": True,
            "landed_sha": landed_sha if _is_full_sha40(landed_sha) else None,
            "squash": bool(raw_pr.get("squash", False)),
            "merged_at": str(raw_pr.get("merged_at") or "") or None,
            "after_comment_id": None,
            "covers_baseline": covers_baseline,
            "covers_required_commits": covers_required,
            "landed_on_default": landed_on_default,
            "compare_valid": compare_valid,
        }

    prs_evidence = run_readonly_bounded(eligible_pulls, _build_gh_pr_evidence)

    # First check Path 1; only probe Path 2 (direct ancestry) if Path 1 did not verify.
    prelim = _evaluate_mainline_landing_evidence(
        repo=repo, default_branch=default_branch, baseline_branch=baseline_branch,
        baseline_deleted=baseline_deleted, baseline_tip=baseline_tip, anchor_sha=clean_anchor,
        expected_baseline_tip=clean_expected_tip, required_stage_commits=req_shas,
        latest_stage_merged_at=clean_latest_at, baseline_covers_required=baseline_covers_required,
        prs=prs_evidence, direct_ancestry=None,
    )
    if prelim["verified"]:
        return prelim

    direct_ancestry: dict[str, Any] | None = None
    if (
        not baseline_deleted
        and baseline_tip is not None
        and clean_anchor is not None
        and baseline_tip.lower() != clean_anchor.lower()
        and baseline_covers_required
    ):
        (on_def, def_ok, _), (anc_ok, anc_valid, _) = run_readonly_bounded(
            [
                (baseline_tip, default_branch, None),
                (clean_anchor, baseline_tip, compare_cache),
            ],
            lambda pair: _github_is_ancestor(client, repo, pair[0], pair[1], cache=pair[2]),
        )
        cmp_valid = def_ok and anc_valid
        direct_ancestry = {
            "baseline_tip": baseline_tip,
            "on_default": on_def and def_ok,
            "non_empty_vs_anchor": (baseline_tip.lower() != clean_anchor.lower()) and anc_ok and anc_valid,
            "covers_required_commits": baseline_covers_required,
            "compare_valid": cmp_valid,
            "observed_after_comment_id": None,
        }

    return _evaluate_mainline_landing_evidence(
        repo=repo, default_branch=default_branch, baseline_branch=baseline_branch,
        baseline_deleted=baseline_deleted, baseline_tip=baseline_tip, anchor_sha=clean_anchor,
        expected_baseline_tip=clean_expected_tip, required_stage_commits=req_shas,
        latest_stage_merged_at=clean_latest_at, baseline_covers_required=baseline_covers_required,
        prs=prs_evidence, direct_ancestry=direct_ancestry,
    )


def inspect_gitlab_mainline_landing(
    client: CliHttpClient,
    repo: str,
    baseline_branch: str,
    *,
    anchor_sha: str | None = None,
    required_stage_commits: Sequence[str] = (),
    latest_stage_merged_at: str | None = None,
    expected_baseline_tip: str | None = None,
    max_pages: int = DEFAULT_MAX_PAGES,
) -> dict[str, Any]:
    """Read-only GitLab verification of whether `baseline_branch` landed on `repo`'s default branch."""
    validate_repo_slug("gitlab", repo)
    clean_anchor = _clean_sha(anchor_sha) if _is_full_sha40(anchor_sha) else None
    clean_expected_tip = _clean_sha(expected_baseline_tip) if _is_full_sha40(expected_baseline_tip) else None
    clean_latest_at = latest_stage_merged_at.strip() if isinstance(latest_stage_merged_at, str) and latest_stage_merged_at.strip() else None

    if not baseline_branch or not baseline_branch.startswith("loop/") or not is_valid_git_branch_name(baseline_branch):
        return _make_mainline_result(
            repo=repo, default_branch="", baseline_branch=str(baseline_branch or ""),
            baseline_deleted=False, baseline_tip=None, anchor_sha=clean_anchor,
            expected_baseline_tip=clean_expected_tip, required_stage_commits=(),
            latest_stage_merged_at=clean_latest_at, baseline_covers_required=False,
            prs=[], direct_ancestry=None, verified=False,
            error=f"非法需求基线分支名：{baseline_branch!r}",
        )

    req_shas, req_ok = _normalize_required_shas(required_stage_commits)
    if not req_ok:
        return _make_mainline_result(
            repo=repo, default_branch="", baseline_branch=baseline_branch,
            baseline_deleted=False, baseline_tip=None, anchor_sha=clean_anchor,
            expected_baseline_tip=clean_expected_tip, required_stage_commits=(),
            latest_stage_merged_at=clean_latest_at, baseline_covers_required=False,
            prs=[], direct_ancestry=None, verified=False,
            error=f"仓库 {repo} 缺少有效的必需阶段落盘提交 SHA（fail-closed）",
        )

    enc = _encode_gitlab_project(repo)
    try:
        proj_meta = client.get_json(f"projects/{enc}")
    except ForgeError as exc:
        return _make_mainline_result(
            repo=repo, default_branch="", baseline_branch=baseline_branch,
            baseline_deleted=False, baseline_tip=None, anchor_sha=clean_anchor,
            expected_baseline_tip=clean_expected_tip, required_stage_commits=req_shas,
            latest_stage_merged_at=clean_latest_at, baseline_covers_required=False,
            prs=[], direct_ancestry=None, verified=False,
            error=f"GitLab 读取项目 {repo} 默认分支失败：{exc}",
        )
    default_branch = str(proj_meta.get("default_branch") or "").strip() if isinstance(proj_meta, Mapping) else ""
    project_id = proj_meta.get("id") if isinstance(proj_meta, Mapping) else None
    if not is_valid_git_branch_name(default_branch) or default_branch == baseline_branch:
        return _make_mainline_result(
            repo=repo, default_branch=default_branch, baseline_branch=baseline_branch,
            baseline_deleted=False, baseline_tip=None, anchor_sha=clean_anchor,
            expected_baseline_tip=clean_expected_tip, required_stage_commits=req_shas,
            latest_stage_merged_at=clean_latest_at, baseline_covers_required=False,
            prs=[], direct_ancestry=None, verified=False,
            error=f"GitLab 项目 {repo} 返回非法默认分支：{default_branch!r}",
        )

    baseline_deleted = False
    baseline_tip: str | None = None
    try:
        br_data = client.get_json(f"projects/{enc}/repository/branches/{_encode_ref(baseline_branch)}")
        commit_obj = br_data.get("commit") if isinstance(br_data, Mapping) else None
        raw_tip = _clean_sha(commit_obj.get("id") or commit_obj.get("sha")) if isinstance(commit_obj, Mapping) else ""
        if not _is_full_sha40(raw_tip):
            return _make_mainline_result(
                repo=repo, default_branch=default_branch, baseline_branch=baseline_branch,
                baseline_deleted=False, baseline_tip=None, anchor_sha=clean_anchor,
                expected_baseline_tip=clean_expected_tip, required_stage_commits=req_shas,
                latest_stage_merged_at=clean_latest_at, baseline_covers_required=False,
                prs=[], direct_ancestry=None, verified=False,
                error=f"GitLab 基线分支 {repo}:{baseline_branch} 返回无效提交号",
            )
        baseline_tip = raw_tip
    except ForgeNotFoundError:
        baseline_deleted = True
        baseline_tip = None
    except ForgeError as exc:
        return _make_mainline_result(
            repo=repo, default_branch=default_branch, baseline_branch=baseline_branch,
            baseline_deleted=False, baseline_tip=None, anchor_sha=clean_anchor,
            expected_baseline_tip=clean_expected_tip, required_stage_commits=req_shas,
            latest_stage_merged_at=clean_latest_at, baseline_covers_required=False,
            prs=[], direct_ancestry=None, verified=False,
            error=f"GitLab 查询基线分支 {repo}:{baseline_branch} 失败：{exc}",
        )

    compare_cache = _ProbeCompareCache()
    baseline_covers_required = False
    if not baseline_deleted and baseline_tip is not None:
        cov_results = run_readonly_bounded(
            req_shas,
            lambda sha: _gitlab_is_ancestor(client, enc, sha, baseline_tip, cache=compare_cache),
        )
        baseline_covers_required = all(cmp_valid and is_anc for is_anc, cmp_valid, _ in cov_results)

    mrs_ep = (
        f"projects/{enc}/merge_requests?state=merged"
        f"&source_branch={_encode_ref(baseline_branch)}"
        f"&target_branch={_encode_ref(default_branch)}&per_page=100"
    )
    try:
        raw_mrs = client.paginate_list(mrs_ep, max_pages=max_pages)
    except ForgeError as exc:
        return _make_mainline_result(
            repo=repo, default_branch=default_branch, baseline_branch=baseline_branch,
            baseline_deleted=baseline_deleted, baseline_tip=baseline_tip, anchor_sha=clean_anchor,
            expected_baseline_tip=clean_expected_tip, required_stage_commits=req_shas,
            latest_stage_merged_at=clean_latest_at, baseline_covers_required=baseline_covers_required,
            prs=[], direct_ancestry=None, verified=False,
            error=f"GitLab 查询主干 MR 失败（{repo} {baseline_branch}->{default_branch}）：{exc}",
        )

    eligible_mrs: list[tuple[Mapping[str, Any], int, bool, str, bool, str, str]] = []
    for raw_mr in raw_mrs:
        if not isinstance(raw_mr, Mapping):
            continue
        if str(raw_mr.get("state") or "").strip().lower() != "merged":
            continue
        if str(raw_mr.get("source_branch") or "") != baseline_branch or str(raw_mr.get("target_branch") or "") != default_branch:
            continue
        iid = raw_mr.get("iid")
        if isinstance(iid, bool) or not isinstance(iid, int):
            continue
        src_pid = raw_mr.get("source_project_id")
        tgt_pid = raw_mr.get("target_project_id")
        same_repo = (
            src_pid is not None
            and tgt_pid is not None
            and src_pid == tgt_pid
            and (project_id is None or tgt_pid == project_id)
        )
        diff_refs = raw_mr.get("diff_refs") if isinstance(raw_mr.get("diff_refs"), Mapping) else {}
        pr_head = _clean_sha(raw_mr.get("sha") or diff_refs.get("head_sha"))
        is_squash = bool(raw_mr.get("squash") is True)
        sq_sha = _clean_sha(raw_mr.get("squash_commit_sha"))
        mg_sha = _clean_sha(raw_mr.get("merge_commit_sha"))
        eligible_mrs.append((raw_mr, iid, same_repo, pr_head, is_squash, sq_sha, mg_sha))

    def _build_gl_mr_evidence(item: tuple[Mapping[str, Any], int, bool, str, bool, str, str]) -> dict[str, Any]:
        raw_mr, iid, same_repo, pr_head, is_squash, sq_sha, mg_sha = item
        compare_valid = True
        covers_required = False
        covers_baseline = False
        landed_on_default = False
        landed_sha: str | None = None

        if same_repo and _is_full_sha40(pr_head):
            req_results = run_readonly_bounded(
                req_shas,
                lambda sha: _gitlab_is_ancestor(client, enc, sha, pr_head, cache=compare_cache),
            )
            cov_ok = True
            for is_anc, c_ok, _ in req_results:
                if not c_ok:
                    compare_valid = False
                    cov_ok = False
                    break
                if not is_anc:
                    cov_ok = False
            covers_required = cov_ok and compare_valid
            if not baseline_deleted and baseline_tip is not None and compare_valid:
                if pr_head.lower() == baseline_tip.lower():
                    covers_baseline = True
                else:
                    b_anc, b_ok, _ = _gitlab_is_ancestor(client, enc, baseline_tip, pr_head, cache=compare_cache)
                    if not b_ok:
                        compare_valid = False
                    covers_baseline = b_anc and b_ok

            if compare_valid:
                if is_squash:
                    if _is_full_sha40(sq_sha):
                        landed_sha = sq_sha
                elif _is_full_sha40(mg_sha):
                    landed_sha = mg_sha
                elif not sq_sha and not mg_sha:
                    # Fast-forward MR: both merge_commit_sha and squash_commit_sha are empty.
                    ff_anc, ff_ok, _ = _gitlab_is_ancestor(client, enc, pr_head, default_branch, cache=None)
                    if not ff_ok:
                        compare_valid = False
                    elif ff_anc:
                        landed_sha = pr_head
                        landed_on_default = True

            if landed_sha and not landed_on_default and compare_valid:
                l_anc, l_ok, _ = _gitlab_is_ancestor(client, enc, landed_sha, default_branch, cache=None)
                if not l_ok:
                    compare_valid = False
                landed_on_default = l_anc and l_ok

        return {
            "repo": repo,
            "pr": f"{repo}!{iid}",
            "head": pr_head or None,
            "head_branch": baseline_branch,
            "base_branch": default_branch,
            "same_repo": same_repo,
            "state": "merged",
            "merged": True,
            "landed_sha": landed_sha,
            "squash": is_squash,
            "merged_at": str(raw_mr.get("merged_at") or "") or None,
            "after_comment_id": None,
            "covers_baseline": covers_baseline,
            "covers_required_commits": covers_required,
            "landed_on_default": landed_on_default,
            "compare_valid": compare_valid,
        }

    prs_evidence = run_readonly_bounded(eligible_mrs, _build_gl_mr_evidence)

    prelim = _evaluate_mainline_landing_evidence(
        repo=repo, default_branch=default_branch, baseline_branch=baseline_branch,
        baseline_deleted=baseline_deleted, baseline_tip=baseline_tip, anchor_sha=clean_anchor,
        expected_baseline_tip=clean_expected_tip, required_stage_commits=req_shas,
        latest_stage_merged_at=clean_latest_at, baseline_covers_required=baseline_covers_required,
        prs=prs_evidence, direct_ancestry=None,
    )
    if prelim["verified"]:
        return prelim

    direct_ancestry: dict[str, Any] | None = None
    if (
        not baseline_deleted
        and baseline_tip is not None
        and clean_anchor is not None
        and baseline_tip.lower() != clean_anchor.lower()
        and baseline_covers_required
    ):
        (on_def, def_ok, _), (anc_ok, anc_valid, _) = run_readonly_bounded(
            [
                (baseline_tip, default_branch, None),
                (clean_anchor, baseline_tip, compare_cache),
            ],
            lambda pair: _gitlab_is_ancestor(client, enc, pair[0], pair[1], cache=pair[2]),
        )
        cmp_valid = def_ok and anc_valid
        direct_ancestry = {
            "baseline_tip": baseline_tip,
            "on_default": on_def and def_ok,
            "non_empty_vs_anchor": (baseline_tip.lower() != clean_anchor.lower()) and anc_ok and anc_valid,
            "covers_required_commits": baseline_covers_required,
            "compare_valid": cmp_valid,
            "observed_after_comment_id": None,
        }

    return _evaluate_mainline_landing_evidence(
        repo=repo, default_branch=default_branch, baseline_branch=baseline_branch,
        baseline_deleted=baseline_deleted, baseline_tip=baseline_tip, anchor_sha=clean_anchor,
        expected_baseline_tip=clean_expected_tip, required_stage_commits=req_shas,
        latest_stage_merged_at=clean_latest_at, baseline_covers_required=baseline_covers_required,
        prs=prs_evidence, direct_ancestry=direct_ancestry,
    )


def _fake_ancestry_contains(
    ancestry_map: Mapping[str, Any],
    desc: str,
    ancestor: str,
    *,
    extra_sets: Mapping[str, set[str]] | None = None,
) -> bool:
    """Transitive ancestry lookup over FakeForge commit graph."""
    if not desc or not ancestor:
        return False
    d_low, a_low = desc.lower(), ancestor.lower()
    if d_low == a_low:
        return True
    visited: set[str] = set()
    stack: list[str] = [desc]
    norm_map = {str(k).lower(): v for k, v in ancestry_map.items()}
    norm_extra = {str(k).lower(): {x.lower() for x in v} for k, v in (extra_sets or {}).items()}
    while stack and len(visited) < 256:
        cur = stack.pop().lower()
        if cur in visited:
            continue
        visited.add(cur)
        if a_low in norm_extra.get(cur, ()):
            return True
        parents = norm_map.get(cur)
        if isinstance(parents, (list, tuple, set)):
            for p in parents:
                ps = _clean_sha(p)
                if not ps:
                    continue
                if ps.lower() == a_low:
                    return True
                if ps.lower() not in visited:
                    stack.append(ps)
    return False


def inspect_fake_mainline_landing(
    forge_data: Mapping[str, Any],
    repo: str,
    baseline_branch: str,
    *,
    anchor_sha: str | None = None,
    required_stage_commits: Sequence[str] = (),
    latest_stage_merged_at: str | None = None,
    expected_baseline_tip: str | None = None,
) -> dict[str, Any]:
    """Read-only FakeForge mainline landing probe with strict legacy-fixture exemption sealed inside FakeForge."""
    clean_anchor = _clean_sha(anchor_sha) if _is_full_sha40(anchor_sha) else None
    clean_expected_tip = _clean_sha(expected_baseline_tip) if _is_full_sha40(expected_baseline_tip) else None
    clean_latest_at = latest_stage_merged_at.strip() if isinstance(latest_stage_merged_at, str) and latest_stage_merged_at.strip() else None

    repos_map = forge_data.get("repos") if isinstance(forge_data.get("repos"), Mapping) else {}
    repo_obj = repos_map.get(repo) if isinstance(repos_map.get(repo), Mapping) else {}
    ml_cfg = repo_obj.get("mainline") if isinstance(repo_obj.get("mainline"), Mapping) else None
    default_branch = str((ml_cfg or {}).get("default_branch") or repo_obj.get("default_branch") or "main").strip() or "main"

    extra_prs = [p for p in (repo_obj.get("extra_prs") or []) if isinstance(p, Mapping)]
    has_mainline_prs = any(
        str(p.get("head_branch") or "") == baseline_branch and str(p.get("base_branch") or "") == default_branch
        for p in extra_prs
    )
    enforced = bool(
        repo_obj.get("mainline_enforced") is True
        or ml_cfg is not None
        or has_mainline_prs
        or isinstance(repo_obj.get("ancestry"), Mapping)
        or repo_obj.get("default_branch_head") is not None
        or repo_obj.get("default_branch_commits") is not None
    )
    if not enforced:
        return _make_mainline_result(
            repo=repo, default_branch=default_branch, baseline_branch=baseline_branch,
            baseline_deleted=False, baseline_tip=None, anchor_sha=clean_anchor,
            expected_baseline_tip=clean_expected_tip, required_stage_commits=(),
            latest_stage_merged_at=clean_latest_at, baseline_covers_required=True,
            prs=[], direct_ancestry=None, verified=True, method="legacy_exempt",
            legacy_exempt=True,
        )

    if not baseline_branch or not baseline_branch.startswith("loop/") or not is_valid_git_branch_name(baseline_branch):
        return _make_mainline_result(
            repo=repo, default_branch=default_branch, baseline_branch=str(baseline_branch or ""),
            baseline_deleted=False, baseline_tip=None, anchor_sha=clean_anchor,
            expected_baseline_tip=clean_expected_tip, required_stage_commits=(),
            latest_stage_merged_at=clean_latest_at, baseline_covers_required=False,
            prs=[], direct_ancestry=None, verified=False,
            error=f"非法需求基线分支名：{baseline_branch!r}",
        )

    req_shas, req_ok = _normalize_required_shas(required_stage_commits)
    if not req_ok:
        return _make_mainline_result(
            repo=repo, default_branch=default_branch, baseline_branch=baseline_branch,
            baseline_deleted=False, baseline_tip=None, anchor_sha=clean_anchor,
            expected_baseline_tip=clean_expected_tip, required_stage_commits=(),
            latest_stage_merged_at=clean_latest_at, baseline_covers_required=False,
            prs=[], direct_ancestry=None, verified=False,
            error=f"仓库 {repo} 缺少有效的必需阶段落盘提交 SHA（fail-closed）",
        )

    if isinstance(ml_cfg, Mapping) and ml_cfg.get("unavailable") is True:
        return _make_mainline_result(
            repo=repo, default_branch=default_branch, baseline_branch=baseline_branch,
            baseline_deleted=False, baseline_tip=None, anchor_sha=clean_anchor,
            expected_baseline_tip=clean_expected_tip, required_stage_commits=req_shas,
            latest_stage_merged_at=clean_latest_at, baseline_covers_required=False,
            prs=[], direct_ancestry=None, verified=False,
            error=str(ml_cfg.get("error") or f"仓库 {repo} 主干核验不可用（fail-closed）"),
        )

    branch_heads = repo_obj.get("branch_heads") if isinstance(repo_obj.get("branch_heads"), Mapping) else {}
    baselines = repo_obj.get("baselines") if isinstance(repo_obj.get("baselines"), Mapping) else {}
    bl_entry = baselines.get(baseline_branch) if isinstance(baselines.get(baseline_branch), Mapping) else {}

    explicit_deleted = (
        (isinstance(ml_cfg, Mapping) and ml_cfg.get("baseline_deleted") is True)
        or bl_entry.get("deleted") is True
    )
    raw_tip = _clean_sha(
        (ml_cfg.get("baseline_tip") if isinstance(ml_cfg, Mapping) else None)
        or branch_heads.get(baseline_branch)
        or bl_entry.get("tip")
    )
    if explicit_deleted:
        baseline_deleted = True
        baseline_tip = None
    elif _is_full_sha40(raw_tip):
        baseline_deleted = False
        baseline_tip = raw_tip
    else:
        baseline_deleted = True
        baseline_tip = None

    ancestry_map: dict[str, Any] = {}
    if isinstance(repo_obj.get("ancestry"), Mapping):
        ancestry_map.update(repo_obj["ancestry"])
    if isinstance(ml_cfg, Mapping) and isinstance(ml_cfg.get("ancestry"), Mapping):
        ancestry_map.update(ml_cfg["ancestry"])

    default_head = _clean_sha(
        (ml_cfg.get("default_branch_head") if isinstance(ml_cfg, Mapping) else None)
        or repo_obj.get("default_branch_head")
        or branch_heads.get(default_branch)
    )
    default_commits = {
        _clean_sha(x)
        for x in (
            list(repo_obj.get("default_branch_commits") or [])
            + list((ml_cfg or {}).get("default_branch_commits") or [])
        )
        if _clean_sha(x)
    }
    if default_head:
        default_commits.add(default_head)

    bl_commits: set[str] = set()
    for item in bl_entry.get("commits") or []:
        s = _clean_sha(item.get("sha") if isinstance(item, Mapping) else item)
        if s:
            bl_commits.add(s)
    for item in bl_entry.get("reachable_commits") or []:
        if s := _clean_sha(item):
            bl_commits.add(s)

    extra_sets: dict[str, set[str]] = {default_branch: set(default_commits)}
    if default_head:
        extra_sets[default_head] = set(default_commits)
    if baseline_tip:
        extra_sets[baseline_tip] = set(bl_commits)

    def _on_default(sha: str) -> bool:
        return (
            _fake_ancestry_contains(ancestry_map, default_branch, sha, extra_sets=extra_sets)
            or (bool(default_head) and _fake_ancestry_contains(ancestry_map, default_head, sha, extra_sets=extra_sets))
        )

    def _covers_all(tip_sha: str) -> bool:
        return all(_fake_ancestry_contains(ancestry_map, tip_sha, s, extra_sets=extra_sets) for s in req_shas)

    if isinstance(ml_cfg, Mapping) and isinstance(ml_cfg.get("baseline_covers_required"), bool):
        baseline_covers_required = ml_cfg["baseline_covers_required"]
    elif not baseline_deleted and baseline_tip is not None:
        baseline_covers_required = _covers_all(baseline_tip)
    else:
        baseline_covers_required = False

    raw_pr_list: list[Mapping[str, Any]] = []
    seen_pr_ids: set[str] = set()
    for candidate in list((ml_cfg or {}).get("prs") or []) + extra_prs:
        if not isinstance(candidate, Mapping):
            continue
        if str(candidate.get("head_branch") or "") != baseline_branch or str(candidate.get("base_branch") or "") != default_branch:
            continue
        if candidate.get("state") != "merged" or candidate.get("merged") is not True:
            continue
        pid = str(candidate.get("pr") or "")
        if pid and pid in seen_pr_ids:
            continue
        if pid:
            seen_pr_ids.add(pid)
        raw_pr_list.append(candidate)

    prs_evidence: list[dict[str, Any]] = []
    for raw_pr in raw_pr_list:
        same_repo = (
            raw_pr.get("same_repo")
            if isinstance(raw_pr.get("same_repo"), bool)
            else (raw_pr.get("is_fork") is not True)
        )
        pr_head = _clean_sha(raw_pr.get("head"))
        is_squash = bool(raw_pr.get("squash") is True)
        landed_sha = _clean_sha(
            raw_pr.get("landed_sha")
            or (raw_pr.get("squash_commit_sha") if is_squash else None)
            or raw_pr.get("merge_commit_sha")
            or raw_pr.get("squash_commit_sha")
        )
        compare_valid = raw_pr.get("compare_valid") if isinstance(raw_pr.get("compare_valid"), bool) else True
        covers_required = (
            raw_pr.get("covers_required_commits")
            if isinstance(raw_pr.get("covers_required_commits"), bool)
            else (same_repo and _is_full_sha40(pr_head) and _covers_all(pr_head))
        )
        if isinstance(raw_pr.get("covers_baseline"), bool):
            covers_baseline = raw_pr["covers_baseline"]
        elif not baseline_deleted and baseline_tip is not None and _is_full_sha40(pr_head):
            covers_baseline = _fake_ancestry_contains(ancestry_map, pr_head, baseline_tip, extra_sets=extra_sets)
        else:
            covers_baseline = False
        landed_on_default = (
            raw_pr.get("landed_on_default")
            if isinstance(raw_pr.get("landed_on_default"), bool)
            else (same_repo and _is_full_sha40(landed_sha) and _on_default(landed_sha))
        )
        after_cid = raw_pr.get("after_comment_id")
        prs_evidence.append(
            {
                "repo": repo,
                "pr": str(raw_pr.get("pr") or ""),
                "head": pr_head or None,
                "head_branch": baseline_branch,
                "base_branch": default_branch,
                "same_repo": same_repo,
                "state": "merged",
                "merged": True,
                "landed_sha": landed_sha if _is_full_sha40(landed_sha) else None,
                "squash": is_squash,
                "merged_at": str(raw_pr.get("merged_at") or "") or None,
                "after_comment_id": after_cid if (isinstance(after_cid, int) and not isinstance(after_cid, bool)) else None,
                "covers_baseline": covers_baseline,
                "covers_required_commits": covers_required,
                "landed_on_default": landed_on_default,
                "compare_valid": compare_valid,
            }
        )

    direct_ancestry: dict[str, Any] | None = None
    explicit_direct = (ml_cfg or {}).get("direct_ancestry") if isinstance(ml_cfg, Mapping) else None
    if isinstance(explicit_direct, Mapping):
        direct_ancestry = dict(explicit_direct)
    elif (
        not baseline_deleted
        and baseline_tip is not None
        and clean_anchor is not None
        and baseline_tip.lower() != clean_anchor.lower()
        and baseline_covers_required
    ):
        on_def = _on_default(baseline_tip)
        anc_ok = _fake_ancestry_contains(ancestry_map, baseline_tip, clean_anchor, extra_sets=extra_sets)
        obs_cid = (ml_cfg or {}).get("direct_observed_after_comment_id") if isinstance(ml_cfg, Mapping) else None
        direct_ancestry = {
            "baseline_tip": baseline_tip,
            "on_default": on_def,
            "non_empty_vs_anchor": (baseline_tip.lower() != clean_anchor.lower()) and anc_ok,
            "covers_required_commits": baseline_covers_required,
            "compare_valid": True,
            "observed_after_comment_id": obs_cid if (isinstance(obs_cid, int) and not isinstance(obs_cid, bool)) else None,
        }

    return _evaluate_mainline_landing_evidence(
        repo=repo, default_branch=default_branch, baseline_branch=baseline_branch,
        baseline_deleted=baseline_deleted, baseline_tip=baseline_tip, anchor_sha=clean_anchor,
        expected_baseline_tip=clean_expected_tip, required_stage_commits=req_shas,
        latest_stage_merged_at=clean_latest_at, baseline_covers_required=baseline_covers_required,
        prs=prs_evidence, direct_ancestry=direct_ancestry,
    )
