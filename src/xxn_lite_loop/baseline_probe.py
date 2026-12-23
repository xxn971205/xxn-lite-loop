"""Low-level read-only Forge baseline integrity probes (zero engine/store/write_log imports)."""

from __future__ import annotations

import base64
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
from typing import Any, Callable
from urllib.parse import quote

from .forge import ForgeError, ForgeNetworkError, ForgeNotFoundError, extract_pr_repo, is_full_commit_sha, is_valid_git_branch_name
from .forge_http import (
    CliHttpClient,
    DEFAULT_MAX_PAGES,
    classify_http_error,
    extract_next_page_path,
    read_branch_head,
    redact_secrets,
    run_readonly_bounded,
    validate_repo_slug,
)

__all__ = [
    "GITHUB_COMPARE_MAX_COMMITS",
    "GITHUB_COMPARE_MAX_FILES",
    "GITLAB_COMPARE_MAX_COMMITS",
    "INTERSECTION_MAX_FILES",
    "inspect_fake_baseline_integrity",
    "inspect_fake_mainline_landing",
    "inspect_github_baseline_integrity",
    "inspect_github_mainline_landing",
    "inspect_gitlab_baseline_integrity",
    "inspect_gitlab_mainline_landing",
]

GITHUB_COMPARE_MAX_COMMITS = 250
GITHUB_COMPARE_MAX_FILES = 300
GITLAB_COMPARE_MAX_COMMITS = 250
GITLAB_GRAPH_MAX_BACKFILL = 16
INTERSECTION_MAX_FILES = 20
_FULL_SHA_40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_REGULAR_FILE_MODES = frozenset({"100644", "100755"})
_ALLOWED_MERGE_ATTRS = frozenset({"unspecified", "set", "text"})
_ALLOWED_BINARY_ATTRS = frozenset({"unspecified", "unset"})
_GIT_ENV_STRIP_KEYS = frozenset({
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
})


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
        self._merge_base_ancestry: dict[tuple[str, str], tuple[bool, bool]] = {}
        self._merge_base_inflight: dict[tuple[str, str], threading.Event] = {}
        self._verified_commits: set[str] = set()
        self._commit_inflight: dict[str, threading.Event] = {}

    def peek_merge_base_ancestry(self, key: tuple[str, str]) -> tuple[bool, bool] | None:
        with self._lock:
            return self._merge_base_ancestry.get(key)

    def get_or_fetch_merge_base_ancestry(
        self,
        key: tuple[str, str],
        fetcher: Callable[[], tuple[tuple[bool, bool], tuple[bool, bool] | None, bool]],
    ) -> tuple[bool, bool]:
        while True:
            with self._lock:
                cached = self._merge_base_ancestry.get(key)
                if cached is not None:
                    return cached
                inflight = self._merge_base_inflight.get(key)
                if inflight is None:
                    evt = threading.Event()
                    self._merge_base_inflight[key] = evt
                    break
            inflight.wait()

        try:
            result, reverse_result, cacheable = fetcher()
            if cacheable:
                with self._lock:
                    self._merge_base_ancestry[key] = result
                    if reverse_result is not None:
                        self._merge_base_ancestry[(key[1], key[0])] = reverse_result
            return result
        finally:
            with self._lock:
                self._merge_base_inflight.pop(key, None)
            evt.set()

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
        fetcher: Callable[[], tuple[str, ForgeError | None, bool]],
    ) -> tuple[str, ForgeError | None]:
        while True:
            with self._lock:
                if sha_key in self._verified_commits:
                    return "exists", None
                inflight = self._commit_inflight.get(sha_key)
                if inflight is None:
                    evt = threading.Event()
                    self._commit_inflight[sha_key] = evt
                    break
            inflight.wait()

        try:
            status, err, cacheable = fetcher()
            if cacheable and status == "exists":
                with self._lock:
                    self._verified_commits.add(sha_key)
            return status, err
        finally:
            with self._lock:
                self._commit_inflight.pop(sha_key, None)
            evt.set()


def _github_is_ancestor(
    client: CliHttpClient,
    repo: str,
    ancestor_sha: str,
    desc_ref: str,
    *,
    cache: _ProbeCompareCache | None = None,
) -> tuple[bool, bool, bool]:
    """Return `(is_ancestor, compare_valid, truncated)` for GitHub `compare(desc_ref...ancestor_sha)`."""
    if cache is not None and _is_full_sha40(ancestor_sha) and _is_full_sha40(desc_ref) and ancestor_sha.strip().lower() == desc_ref.strip().lower():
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
) -> tuple[str, ForgeError | None]:
    """Verify commit exists on GitLab with exact SHA match. Returns `(status, error)`."""
    clean_sha = ancestor_sha.strip()

    def _fetch_commit() -> tuple[str, ForgeError | None, bool]:
        try:
            c_obj = client.get_json(f"projects/{enc_repo}/repository/commits/{_encode_ref(clean_sha)}")
        except ForgeNotFoundError:
            return "missing", None, False
        except ForgeError as exc:
            return "error", exc, False
        actual = _clean_sha(c_obj.get("id") or c_obj.get("sha")) if isinstance(c_obj, Mapping) else ""
        if not actual or actual.lower() != clean_sha.lower():
            return "missing", None, False
        return "exists", None, True

    if cache is not None and _is_full_sha40(clean_sha):
        return cache.get_or_verify_commit(clean_sha.lower(), _fetch_commit)
    status, err, _ = _fetch_commit()
    return status, err


def _gitlab_compare_is_truncated(data: Mapping[str, Any], *, max_commits: int | None = None) -> bool:
    if data.get("compare_timeout") is True or data.get("overflow") is True or data.get("truncated") is True:
        return True
    if max_commits is not None:
        raw_commits = data.get("commits")
        if isinstance(raw_commits, list) and len(raw_commits) >= max_commits:
            return True
    return False


def _gitlab_compare_should_fallback_timeout(data: Mapping[str, Any]) -> bool:
    return (
        data.get("compare_timeout") is True
        and data.get("overflow") is not True
        and data.get("truncated") is not True
    )


def _gitlab_resolve_ref_to_sha40(
    client: CliHttpClient,
    enc_repo: str,
    ref: str,
    cache: _ProbeCompareCache | None = None,
) -> tuple[str, str]:
    """Resolve and verify any GitLab ref (40-hex SHA, slash branch, tag, short SHA) to lowercase 40-hex SHA.

    Returns `("ok", sha40_lower)` | `("missing", "")` | `("error", "")`.
    """
    clean_ref = _clean_sha(ref)
    if not clean_ref:
        return "error", ""

    if _is_full_sha40(clean_ref):
        target_low = clean_ref.lower()

        def _fetch_sha40() -> tuple[str, ForgeError | None, bool]:
            try:
                c_obj = client.get_json(f"projects/{enc_repo}/repository/commits/{_encode_ref(clean_ref)}")
            except ForgeNotFoundError:
                return "missing", None, False
            except ForgeError as exc:
                return "error", exc, False
            if not isinstance(c_obj, Mapping):
                return "error", None, False
            actual = _clean_sha(c_obj.get("id") or c_obj.get("sha"))
            if not _is_full_sha40(actual) or actual.lower() != target_low:
                return "error", None, False
            return "exists", None, True

        if cache is not None:
            status, _ = cache.get_or_verify_commit(target_low, _fetch_sha40)
        else:
            status, _, _ = _fetch_sha40()
        if status == "exists":
            return "ok", target_low
        if status == "missing":
            return "missing", ""
        return "error", ""

    try:
        br_obj = client.get_json(f"projects/{enc_repo}/repository/branches/{_encode_ref(clean_ref)}")
    except ForgeNotFoundError:
        br_obj = None
    except ForgeError:
        return "error", ""

    if br_obj is not None:
        if not isinstance(br_obj, Mapping):
            return "error", ""
        c_obj = br_obj.get("commit")
        if not isinstance(c_obj, Mapping):
            return "error", ""
        sha = _clean_sha(c_obj.get("id") or c_obj.get("sha"))
        if not _is_full_sha40(sha):
            return "error", ""
        return "ok", sha.lower()

    try:
        c_obj = client.get_json(f"projects/{enc_repo}/repository/commits/{_encode_ref(clean_ref)}")
    except ForgeNotFoundError:
        return "missing", ""
    except ForgeError:
        return "error", ""
    if not isinstance(c_obj, Mapping):
        return "error", ""
    sha = _clean_sha(c_obj.get("id") or c_obj.get("sha"))
    if not _is_full_sha40(sha):
        return "error", ""
    return "ok", sha.lower()


def _gitlab_is_ancestor_via_merge_base(
    client: CliHttpClient,
    enc_repo: str,
    ancestor_ref: str,
    desc_ref: str,
    cache: _ProbeCompareCache | None = None,
) -> tuple[bool, bool]:
    """Return `(is_ancestor, valid)` using pure commit-graph `repository/merge_base` on resolved 40-char SHAs."""
    anc_status, anc40 = _gitlab_resolve_ref_to_sha40(client, enc_repo, ancestor_ref, cache=cache)
    if anc_status == "error":
        return False, False
    desc_status, desc40 = _gitlab_resolve_ref_to_sha40(client, enc_repo, desc_ref, cache=cache)
    if desc_status != "ok":
        return False, False
    if anc_status == "missing":
        return False, True
    if anc40 == desc40:
        return True, True

    def _fetch_mb() -> tuple[tuple[bool, bool], tuple[bool, bool] | None, bool]:
        ep = f"projects/{enc_repo}/repository/merge_base?refs[]={_encode_ref(anc40)}&refs[]={_encode_ref(desc40)}"
        try:
            mb_obj = client.get_json(ep)
        except ForgeNotFoundError:
            return (False, True), (False, True), True
        except ForgeError:
            return (False, False), None, False
        if not isinstance(mb_obj, Mapping):
            return (False, False), None, False
        mb_sha = _clean_sha(mb_obj.get("id") or mb_obj.get("sha"))
        if not _is_full_sha40(mb_sha):
            return (False, False), None, False
        mb_low = mb_sha.lower()
        return (mb_low == anc40, True), (mb_low == desc40, True), True

    if cache is not None:
        return cache.get_or_fetch_merge_base_ancestry((anc40, desc40), _fetch_mb)
    result, _, _ = _fetch_mb()
    return result


@dataclass(frozen=True)
class _GitLabGraphCommitsResult:
    ok: bool
    is_ancestor: bool = False
    head_sha: str = ""
    commits: tuple[dict[str, Any], ...] = ()
    truncated: bool = False
    error: str = ""


def _gitlab_list_commits_between_via_graph(
    client: CliHttpClient,
    enc_repo: str,
    base_sha: str,
    head_ref: str,
    max_pages: int = DEFAULT_MAX_PAGES,
    max_commits: int = GITLAB_COMPARE_MAX_COMMITS,
    cache: _ProbeCompareCache | None = None,
) -> _GitLabGraphCommitsResult:
    """Enumerate exact `base_sha..head_ref` commit set via pure commit-graph traversal (zero diff)."""
    if max_pages < 1 or max_commits < 1:
        return _GitLabGraphCommitsResult(ok=False, error="GitLab 纯提交图遍历参数非法")

    eff_cache = cache if cache is not None else _ProbeCompareCache()
    base_status, base40 = _gitlab_resolve_ref_to_sha40(client, enc_repo, base_sha, cache=eff_cache)
    if base_status != "ok":
        return _GitLabGraphCommitsResult(
            ok=False,
            error=f"GitLab 纯提交图回退解析基点 {base_sha!r} 失败（status={base_status}）",
        )
    head_status, head40 = _gitlab_resolve_ref_to_sha40(client, enc_repo, head_ref, cache=eff_cache)
    if head_status != "ok":
        return _GitLabGraphCommitsResult(
            ok=False,
            error=f"GitLab 纯提交图回退解析目标 {head_ref!r} 失败（status={head_status}）",
        )
    if base40 == head40:
        return _GitLabGraphCommitsResult(ok=True, is_ancestor=True, head_sha=head40, commits=())

    is_anc, anc_valid = _gitlab_is_ancestor_via_merge_base(client, enc_repo, base40, head40, cache=eff_cache)
    if not anc_valid:
        return _GitLabGraphCommitsResult(
            ok=False,
            head_sha=head40,
            truncated=True,
            error=f"GitLab 纯提交图回退校验祖先关系失败（{base40[:12]}..{head40[:12]}）",
        )
    if not is_anc:
        return _GitLabGraphCommitsResult(ok=True, is_ancestor=False, head_sha=head40, commits=())

    first_ep = f"projects/{enc_repo}/repository/commits?ref_name={_encode_ref(head40)}&per_page=100"
    path_part, _, query_part = first_ep.partition("?")
    clean_first = path_part.strip("/")
    seen_eps: set[str] = {f"{clean_first}?{query_part}" if query_part else clean_first}
    next_page_ep: str | None = first_ep
    pages_fetched = 0
    pages_truncated = False
    commit_map: dict[str, list[str] | None] = {}
    backfill_count = 0

    def _client_secrets() -> tuple[str, ...]:
        fn = getattr(client, "_secrets", None)
        return tuple(fn()) if callable(fn) else ()

    def _fetch_next_page() -> str:
        nonlocal next_page_ep, pages_fetched, pages_truncated
        ep = next_page_ep
        if ep is None:
            return ""
        secrets = _client_secrets()
        try:
            resp = client.request("GET", ep)
            if resp.status is None or not (200 <= resp.status < 300):
                raise classify_http_error(client.platform, resp, secrets=secrets)
            if resp.returncode != 0:
                raise ForgeNetworkError(
                    redact_secrets(f"{client.platform} GET HTTP {resp.status} exited {resp.returncode}: {resp.stderr.strip()}", secrets),
                    sent=True,
                )
            if not isinstance(resp.body_json, list):
                return f"GitLab commits 分页返回非列表载荷（page={pages_fetched + 1}）"
            for item in resp.body_json:
                if not isinstance(item, Mapping):
                    return "GitLab commits 分页包含非对象条目"
                sha = _clean_sha(item.get("id") or item.get("sha"))
                if not _is_full_sha40(sha):
                    return f"GitLab commits 分页包含非法 40 位提交号：{sha!r}"
                sha_low = sha.lower()
                parents = _extract_gitlab_commit_parents(item)
                commit_map.setdefault(sha_low, [p.lower() for p in parents] if parents is not None else None)
            next_ep = extract_next_page_path(
                client.platform,
                resp.headers,
                client.expected_api_host,
                ep,
                expected_scheme=client.scheme,
                seen_endpoints=seen_eps,
            )
        except ForgeError as exc:
            return f"GitLab 分页拉取提交图失败（{head40[:8]}）：{exc}"
        pages_fetched += 1
        if next_ep is not None and pages_fetched >= max_pages:
            pages_truncated = True
            next_page_ep = None
        else:
            next_page_ep = next_ep
        return ""

    first_err = _fetch_next_page()
    if first_err:
        return _GitLabGraphCommitsResult(ok=False, is_ancestor=True, head_sha=head40, error=first_err)

    def _ensure_commit_parents(sha_low: str) -> tuple[list[str] | None, bool, str]:
        nonlocal backfill_count
        while sha_low not in commit_map and next_page_ep is not None:
            page_err = _fetch_next_page()
            if page_err:
                return None, False, page_err
        if sha_low in commit_map:
            parents_low = commit_map[sha_low]
            if parents_low is None:
                return None, False, f"GitLab 提交 {sha_low[:12]} 缺少合法 parent_ids（fail-closed）"
            return parents_low, False, ""
        if backfill_count >= GITLAB_GRAPH_MAX_BACKFILL:
            return (
                None,
                True,
                f"GitLab 提交图边界补查超出上限 {GITLAB_GRAPH_MAX_BACKFILL}（分页截断={pages_truncated}，fail-closed）",
            )
        backfill_count += 1
        try:
            c_obj = client.get_json(f"projects/{enc_repo}/repository/commits/{_encode_ref(sha_low)}")
        except ForgeNotFoundError:
            return None, pages_truncated, f"GitLab 提交图边界提交 {sha_low[:12]} 不存在（404，fail-closed）"
        except ForgeError as exc:
            return None, False, f"GitLab 补查提交 {sha_low[:12]} 失败：{exc}"
        if not isinstance(c_obj, Mapping):
            return None, False, f"GitLab 补查提交 {sha_low[:12]} 返回非对象载荷"
        actual = _clean_sha(c_obj.get("id") or c_obj.get("sha"))
        if not _is_full_sha40(actual) or actual.lower() != sha_low:
            return None, False, f"GitLab 补查提交 {sha_low[:12]} 返回畸形或不匹配 SHA：{actual!r}"
        parents = _extract_gitlab_commit_parents(c_obj)
        if parents is None:
            return None, False, f"GitLab 补查提交 {sha_low[:12]} 缺少合法 parent_ids（fail-closed）"
        parents_low = [p.lower() for p in parents]
        commit_map[sha_low] = parents_low
        return parents_low, False, ""

    collected: dict[str, list[str]] = {}
    known_anc_of_base: set[str] = {base40}
    known_not_anc_of_base: set[str] = {head40}
    queued_or_done: set[str] = {head40}
    queue: deque[tuple[str, bool]] = deque([(head40, True)])
    reached_base = False

    while queue:
        cur, has_base_below = queue.popleft()
        if len(collected) >= max_commits:
            return _GitLabGraphCommitsResult(
                ok=False,
                is_ancestor=True,
                head_sha=head40,
                truncated=True,
                error=f"GitLab 纯提交图遍历提交数达到上限 {max_commits}（fail-closed）",
            )
        parents_low, p_trunc, p_err = _ensure_commit_parents(cur)
        if p_err or parents_low is None:
            return _GitLabGraphCommitsResult(
                ok=False,
                is_ancestor=True,
                head_sha=head40,
                truncated=p_trunc,
                error=p_err or f"GitLab 提交 {cur[:12]} 缺少合法 parent_ids（fail-closed）",
            )
        collected[cur] = parents_low
        if len(collected) >= max_commits:
            return _GitLabGraphCommitsResult(
                ok=False,
                is_ancestor=True,
                head_sha=head40,
                truncated=True,
                error=f"GitLab 纯提交图遍历提交数达到上限 {max_commits}（fail-closed）",
            )
        if has_base_below and not parents_low:
            return _GitLabGraphCommitsResult(
                ok=False,
                is_ancestor=True,
                head_sha=head40,
                error=f"GitLab 提交图不一致：节点 {cur[:12]} 无父提交且未到达基点 {base40[:12]}（fail-closed）",
            )
        if has_base_below and len(parents_low) == 1:
            p = parents_low[0]
            if p == base40:
                reached_base = True
            else:
                known_not_anc_of_base.add(p)
                if p not in queued_or_done:
                    queued_or_done.add(p)
                    queue.append((p, True))
        else:
            for p in parents_low:
                if p == base40:
                    reached_base = True
                    continue
                if p in known_anc_of_base or p in known_not_anc_of_base:
                    continue
                p_is_anc, p_valid = _gitlab_is_ancestor_via_merge_base(
                    client, enc_repo, p, base40, cache=eff_cache
                )
                if not p_valid:
                    return _GitLabGraphCommitsResult(
                        ok=False,
                        is_ancestor=True,
                        head_sha=head40,
                        truncated=True,
                        error=f"GitLab 提交图剪枝校验 {p[:12]} 相对基点 {base40[:12]} 失败（fail-closed）",
                    )
                if p_is_anc:
                    known_anc_of_base.add(p)
                    continue
                known_not_anc_of_base.add(p)
                rev_cached = eff_cache.peek_merge_base_ancestry((base40, p))
                child_has_base = bool(rev_cached is not None and rev_cached[1] and rev_cached[0])
                if p not in queued_or_done:
                    queued_or_done.add(p)
                    queue.append((p, child_has_base))

    if not reached_base:
        return _GitLabGraphCommitsResult(
            ok=False,
            is_ancestor=True,
            head_sha=head40,
            error=f"GitLab 提交图不一致：从 {head40[:12]} 未到达基点 {base40[:12]}（fail-closed）",
        )

    in_deg: dict[str, int] = {}
    children: dict[str, list[str]] = {sha: [] for sha in collected}
    for sha, plist in collected.items():
        in_range_parents = list(dict.fromkeys(p for p in plist if p in collected))
        in_deg[sha] = len(in_range_parents)
        for p in in_range_parents:
            children[p].append(sha)
    ready: deque[str] = deque(sha for sha, deg in in_deg.items() if deg == 0)
    ordered: list[dict[str, Any]] = []
    while ready:
        node = ready.popleft()
        ordered.append({"id": node, "parent_ids": list(collected[node])})
        for ch in children[node]:
            in_deg[ch] -= 1
            if in_deg[ch] == 0:
                ready.append(ch)
    if len(ordered) != len(collected):
        return _GitLabGraphCommitsResult(
            ok=False,
            is_ancestor=True,
            head_sha=head40,
            error=f"GitLab 提交图存在环路（{base40[:12]}..{head40[:12]}，fail-closed）",
        )
    return _GitLabGraphCommitsResult(
        ok=True,
        is_ancestor=True,
        head_sha=head40,
        commits=tuple(ordered),
    )


def _gitlab_is_ancestor(
    client: CliHttpClient,
    enc_repo: str,
    ancestor_sha: str,
    desc_ref: str,
    *,
    cache: _ProbeCompareCache | None = None,
) -> tuple[bool, bool, bool]:
    """Return `(is_ancestor, compare_valid, truncated)` for GitLab `compare?from=desc_ref&to=ancestor_sha`."""
    can_cache = cache is not None and _is_full_sha40(ancestor_sha) and _is_full_sha40(desc_ref)
    if can_cache and ancestor_sha.strip().lower() == desc_ref.strip().lower():
        return True, True, False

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
        if _gitlab_compare_should_fallback_timeout(data):
            is_anc, valid = _gitlab_is_ancestor_via_merge_base(
                client, enc_repo, ancestor_sha, desc_ref, cache=cache
            )
            if not valid:
                return (False, False, True), False
            return (is_anc, True, False), True
        if _gitlab_compare_is_truncated(data, max_commits=GITLAB_COMPARE_MAX_COMMITS):
            return (False, False, True), False
        raw_commits = data.get("commits")
        if not isinstance(raw_commits, list):
            return (False, False, False), False
        if raw_commits:
            return (False, True, False), True
        # Verify commit object exists on platform with exact SHA to rule out phantom refs returning empty commits.
        commit_status, _ = _gitlab_verify_commit_exact(client, enc_repo, ancestor_sha, cache=cache if can_cache else None)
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
    sync_merges: Mapping[str, Mapping[str, str]] | None = None,
    default_branch: str = "",
    error: str = "",
) -> dict[str, Any]:
    out: dict[str, Any] = {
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
    if sync_merges:
        out["sync_merges"] = {str(k): dict(v) for k, v in sync_merges.items()}
    if default_branch:
        out["default_branch"] = str(default_branch)
    return out


# ---------------------------------------------------------------------------
# Anti-evil-merge 3-way proof primitives (shared by GitHub, GitLab & FakeForge)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _TreeFileEntry:
    exists: bool
    mode: str = ""
    entry_type: str = ""
    blob_sha: str = ""
    content: bytes | None = None


@dataclass(frozen=True)
class _DiffSummary:
    changed: frozenset[str]
    renames: tuple[tuple[str, str], ...]
    entries: Mapping[str, Mapping[str, Any]]
    renamed_from_to: Mapping[str, tuple[str, str]]


@dataclass(frozen=True)
class _SyncVerifyOutcome:
    ok: bool
    upstream_shas_lower: frozenset[str] = frozenset()
    reason: str = ""
    truncated: bool = False
    unavailable_error: str = ""


def _git_blob_sha1(content: bytes) -> str:
    header = f"blob {len(content)}\x00".encode("ascii")
    return hashlib.sha1(header + content).hexdigest()


def _normalize_git_mode(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    s = raw.strip()
    if not s or set(s) == {"0"}:
        return "0"
    if len(s) == 7 and s.startswith("0"):
        s = s[1:]
    return s


def _entry_type_from_mode(mode: str) -> str:
    if mode in _REGULAR_FILE_MODES:
        return "blob"
    if mode == "120000":
        return "symlink"
    if mode == "160000":
        return "commit"
    if mode == "040000" or mode == "40000":
        return "tree"
    return ""


def _normalize_repo_path(path: Any) -> str:
    if not isinstance(path, str):
        return ""
    return path


def _is_safe_rel_repo_path(path: str) -> bool:
    if not path or "\x00" in path or "\\" in path or path.startswith("/") or path.endswith("/"):
        return False
    parts = path.split("/")
    if any(p in {"", ".", ".."} for p in parts):
        return False
    if ":" in parts[0]:
        return False
    return True


def _ancestor_dir_prefixes(paths: Iterable[str]) -> set[str]:
    prefixes: set[str] = set()
    for p in paths:
        parts = p.split("/")
        for idx in range(1, len(parts)):
            prefixes.add("/".join(parts[:idx]))
    return prefixes


def _has_rename_or_prefix_conflict(
    d1: set[str] | frozenset[str],
    r1: Sequence[tuple[str, str]],
    d2: set[str] | frozenset[str],
    r2: Sequence[tuple[str, str]],
) -> str | None:
    for src, dst in r1:
        if src in d2 or dst in d2:
            return f"双边重命名冲突（B..P1 重命名 {src} -> {dst} 与 B..P2 变更路径相交）"
    for src, dst in r2:
        if src in d1 or dst in d1:
            return f"双边重命名冲突（B..P2 重命名 {src} -> {dst} 与 B..P1 变更路径相交）"
    pref1 = _ancestor_dir_prefixes(d1)
    pref2 = _ancestor_dir_prefixes(d2)
    conflict1 = d1 & pref2
    if conflict1:
        return f"文件/目录路径前缀冲突：{sorted(conflict1)[0]}"
    conflict2 = d2 & pref1
    if conflict2:
        return f"文件/目录路径前缀冲突：{sorted(conflict2)[0]}"
    return None


def _verify_non_intersection_paths(
    d1: set[str] | frozenset[str],
    d2: set[str] | frozenset[str],
    e1: set[str] | frozenset[str],
    e2: set[str] | frozenset[str],
) -> str | None:
    inter = d1 & d2
    d1_only = d1 - inter
    d2_only = d2 - inter
    e1_non = e1 - inter
    e2_non = e2 - inter
    if e1_non != d2_only or (d2_only & e2):
        return "非交集路径校验失败（P1..H 或 P2..H 与 B..P2 单边变更不一致，疑似恶魔合并）"
    if e2_non != d1_only or (d1_only & e1):
        return "非交集路径校验失败（P2..H 或 P1..H 与 B..P1 单边变更不一致，疑似恶魔合并）"
    return None


def _github_status_category(status: str) -> str:
    if status in {"added", "copied"}:
        return "added"
    if status == "removed":
        return "removed"
    if status in {"modified", "changed"}:
        return "modified"
    if status == "renamed":
        return "renamed"
    return ""


def _parse_github_compare_files(raw_files: Sequence[Any]) -> tuple[_DiffSummary | None, str]:
    changed: set[str] = set()
    renames: list[tuple[str, str]] = []
    entries: dict[str, dict[str, Any]] = {}
    renamed_from_to: dict[str, tuple[str, str]] = {}
    for item in raw_files:
        if not isinstance(item, Mapping):
            return None, "GitHub compare files 包含非对象条目"
        status = str(item.get("status") or "").strip().lower()
        cat = _github_status_category(status)
        fname = _normalize_repo_path(item.get("filename"))
        sha = _clean_sha(item.get("sha")).lower()
        if not cat or not fname or not _is_safe_rel_repo_path(fname):
            return None, f"GitHub compare files 包含非法条目（status={status!r}, filename={fname!r}）"
        if not _is_full_sha40(sha):
            return None, f"GitHub compare files 缺少合法 40 位 blob sha（path={fname!r}）"
        if status == "renamed":
            prev = _normalize_repo_path(item.get("previous_filename"))
            if not prev or not _is_safe_rel_repo_path(prev):
                return None, f"GitHub compare renamed 条目缺少合法 previous_filename（filename={fname!r}）"
            changed.add(prev)
            changed.add(fname)
            renames.append((prev, fname))
            renamed_from_to[fname] = (prev, sha)
            entries[fname] = {"status": "renamed", "category": "renamed", "sha": sha, "previous_filename": prev}
            entries.setdefault(prev, {"status": "renamed_source", "category": "removed", "sha": "", "target": fname})
        else:
            changed.add(fname)
            entries[fname] = {"status": status, "category": cat, "sha": sha}
    return _DiffSummary(frozenset(changed), tuple(renames), entries, renamed_from_to), ""


def _verify_github_non_intersection_metadata(
    src_diff: _DiffSummary,
    tgt_diff: _DiffSummary,
    only_paths: set[str] | frozenset[str],
    label: str,
) -> str | None:
    covered_paths: set[str] = set()
    for dst, (src, expected_sha) in src_diff.renamed_from_to.items():
        if dst not in only_paths or src not in only_paths:
            continue
        covered_paths.add(src)
        covered_paths.add(dst)
        tgt_dst = tgt_diff.entries.get(dst)
        if not isinstance(tgt_dst, Mapping):
            return f"GitHub 非交集重命名目标缺失（{label}: {dst}）"
        tgt_cat = str(tgt_dst.get("category") or "")
        tgt_sha = str(tgt_dst.get("sha") or "")
        if tgt_cat == "renamed":
            if tgt_dst.get("previous_filename") != src or tgt_sha != expected_sha:
                return f"GitHub 非交集重命名元数据失配（{label}: {src}->{dst}）"
        elif tgt_cat == "added":
            tgt_src = tgt_diff.entries.get(src)
            if not isinstance(tgt_src, Mapping) or tgt_src.get("category") != "removed" or tgt_sha != expected_sha:
                return f"GitHub 非交集重命名拆解条目失配（{label}: {src}->{dst}）"
        else:
            return f"GitHub 非交集重命名状态类别失配（{label}: {dst}）"

    for dst, (src, tgt_sha) in tgt_diff.renamed_from_to.items():
        if dst in covered_paths or src in covered_paths or dst not in only_paths or src not in only_paths:
            continue
        src_src = src_diff.entries.get(src)
        src_dst = src_diff.entries.get(dst)
        if (
            isinstance(src_src, Mapping)
            and isinstance(src_dst, Mapping)
            and src_src.get("category") == "removed"
            and src_dst.get("category") == "added"
            and src_dst.get("sha") == tgt_sha
        ):
            covered_paths.add(src)
            covered_paths.add(dst)
        else:
            return f"GitHub 非交集反向重命名拆解条目失配（{label}: {src}->{dst}）"

    for q in only_paths:
        if q in covered_paths:
            continue
        src_entry = src_diff.entries.get(q)
        tgt_entry = tgt_diff.entries.get(q)
        if not isinstance(src_entry, Mapping) or not isinstance(tgt_entry, Mapping):
            return f"GitHub 非交集路径条目缺失（{label}: {q}）"
        if src_entry.get("category") != tgt_entry.get("category") or src_entry.get("sha") != tgt_entry.get("sha"):
            return f"GitHub 非交集路径 {q} 的 sha 或状态类别失配（{label}）"
    return None


def _parse_gitlab_compare_diffs(raw_diffs: Sequence[Any]) -> tuple[_DiffSummary | None, str]:
    changed: set[str] = set()
    renames: list[tuple[str, str]] = []
    entries: dict[str, dict[str, Any]] = {}
    renamed_from_to: dict[str, tuple[str, str]] = {}
    for item in raw_diffs:
        if not isinstance(item, Mapping):
            return None, "GitLab compare diffs 包含非对象条目"
        old_p = _normalize_repo_path(item.get("old_path"))
        new_p = _normalize_repo_path(item.get("new_path"))
        is_ren = bool(item.get("renamed_file") is True)
        is_new = bool(item.get("new_file") is True)
        is_del = bool(item.get("deleted_file") is True)
        a_mode = _normalize_git_mode(item.get("a_mode"))
        b_mode = _normalize_git_mode(item.get("b_mode"))
        if is_ren or (old_p and new_p and old_p != new_p and not is_new and not is_del):
            if not old_p or not new_p or not _is_safe_rel_repo_path(old_p) or not _is_safe_rel_repo_path(new_p):
                return None, f"GitLab renamed diff 路径非法（{old_p!r} -> {new_p!r}）"
            changed.add(old_p)
            changed.add(new_p)
            renames.append((old_p, new_p))
            renamed_from_to[new_p] = (old_p, "")
            entries[new_p] = {"a_mode": a_mode, "b_mode": b_mode, "new_file": False, "deleted_file": False, "renamed_file": True}
            entries.setdefault(old_p, {"a_mode": a_mode, "b_mode": "0", "new_file": False, "deleted_file": True, "renamed_file": True})
        elif is_del:
            path = old_p or new_p
            if not path or not _is_safe_rel_repo_path(path):
                return None, f"GitLab deleted diff 路径非法：{path!r}"
            changed.add(path)
            entries[path] = {"a_mode": a_mode, "b_mode": "0", "new_file": False, "deleted_file": True, "renamed_file": False}
        else:
            path = new_p or old_p
            if not path or not _is_safe_rel_repo_path(path):
                return None, f"GitLab diff 路径非法：{path!r}"
            changed.add(path)
            entries[path] = {"a_mode": "0" if is_new else a_mode, "b_mode": b_mode, "new_file": is_new, "deleted_file": False, "renamed_file": False}
    return _DiffSummary(frozenset(changed), tuple(renames), entries, renamed_from_to), ""


def _gitattributes_paths_for(file_path: str) -> list[str]:
    parts = file_path.split("/")
    paths = [".gitattributes"]
    for idx in range(1, len(parts)):
        paths.append("/".join(parts[:idx]) + "/.gitattributes")
    return paths


def _clean_git_env(empty_config_path: Path | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_STRIP_KEYS}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = str(empty_config_path) if empty_config_path is not None else os.devnull
    env["GIT_ATTR_NOSYSTEM"] = "1"
    return env


def _check_gitattributes_for_path(
    file_path: str,
    attrs_by_snapshot: Sequence[Mapping[str, bytes]],
) -> str | None:
    if not _is_safe_rel_repo_path(file_path):
        return f"非法文件路径：{file_path!r}"
    if all(not snap for snap in attrs_by_snapshot):
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="xxn-loop-attr-") as tmp:
            root = Path(tmp)
            empty_cfg = root / ".loop_empty_gitconfig"
            empty_cfg.write_bytes(b"")
            env = _clean_git_env(empty_cfg)
            init_proc = subprocess.run(
                ["git", "init", "-q"],
                cwd=root,
                env=env,
                capture_output=True,
                timeout=15.0,
                check=False,
            )
            if init_proc.returncode != 0:
                return f"初始化临时 Git 仓库失败（rc={init_proc.returncode}）"
            attr_paths = _gitattributes_paths_for(file_path)
            for snap_idx, snap_attrs in enumerate(attrs_by_snapshot):
                for rel_attr in attr_paths:
                    if not _is_safe_rel_repo_path(rel_attr):
                        return f"非法 .gitattributes 路径：{rel_attr!r}"
                    target = root / Path(*rel_attr.split("/"))
                    if rel_attr in snap_attrs:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(snap_attrs[rel_attr])
                    elif target.exists():
                        target.unlink()
                proc = subprocess.run(
                    ["git", "-c", "core.attributesfile=", "check-attr", "-z", "merge", "binary", "filter", "--", file_path],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    timeout=15.0,
                    check=False,
                )
                if proc.returncode != 0:
                    return f"git check-attr 执行失败（snapshot={snap_idx}, rc={proc.returncode}）"
                tokens = proc.stdout.split(b"\x00")
                if tokens and tokens[-1] == b"":
                    tokens.pop()
                if len(tokens) != 9:
                    return f"git check-attr 返回格式异常（snapshot={snap_idx}, tokens={len(tokens)}）"
                parsed: dict[str, str] = {}
                for i in range(0, 9, 3):
                    attr_name = tokens[i + 1].decode("utf-8", errors="replace")
                    attr_val = tokens[i + 2].decode("utf-8", errors="replace")
                    parsed[attr_name] = attr_val
                if parsed.get("merge") not in _ALLOWED_MERGE_ATTRS:
                    return f"路径 {file_path} 在快照 {snap_idx} 命中非标准 merge 属性：{parsed.get('merge')!r}"
                if parsed.get("binary") not in _ALLOWED_BINARY_ATTRS:
                    return f"路径 {file_path} 在快照 {snap_idx} 命中 binary 属性：{parsed.get('binary')!r}"
                if parsed.get("filter") != "unspecified":
                    return f"路径 {file_path} 在快照 {snap_idx} 命中 filter 属性：{parsed.get('filter')!r}"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"执行 git check-attr 异常：{exc}"
    return None


def _run_git_merge_file(ours: bytes, base: bytes, theirs: bytes) -> tuple[bool, bytes, str]:
    try:
        with tempfile.TemporaryDirectory(prefix="xxn-loop-mfile-") as tmp:
            root = Path(tmp)
            empty_cfg = root / ".loop_empty_gitconfig"
            empty_cfg.write_bytes(b"")
            env = _clean_git_env(empty_cfg)
            p_ours = root / "ours"
            p_base = root / "base"
            p_theirs = root / "theirs"
            p_ours.write_bytes(ours)
            p_base.write_bytes(base)
            p_theirs.write_bytes(theirs)
            proc = subprocess.run(
                ["git", "merge-file", "-p", str(p_ours), str(p_base), str(p_theirs)],
                cwd=root,
                env=env,
                capture_output=True,
                timeout=15.0,
                check=False,
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, b"", f"执行 git merge-file 异常：{exc}"
    if proc.returncode != 0:
        return False, b"", f"git merge-file 存在冲突或失败（rc={proc.returncode}）"
    return True, proc.stdout, ""


def _entries_equal(a: _TreeFileEntry, b: _TreeFileEntry) -> bool:
    if a.exists != b.exists:
        return False
    if not a.exists:
        return True
    if a.mode != b.mode or a.entry_type != b.entry_type or a.blob_sha.lower() != b.blob_sha.lower():
        return False
    if a.content is not None and b.content is not None:
        return a.content == b.content
    return True


def _verify_intersection_entries(
    file_path: str,
    e_b: _TreeFileEntry,
    e_p1: _TreeFileEntry,
    e_p2: _TreeFileEntry,
    e_h: _TreeFileEntry,
    attrs_by_snapshot: Sequence[Mapping[str, bytes]],
) -> str | None:
    if _entries_equal(e_p1, e_p2):
        if _entries_equal(e_h, e_p1):
            return None
        return f"交集路径 {file_path} 双边一致但 H 条目不匹配（疑似恶魔合并）"

    for lbl, ent in (("B", e_b), ("P1", e_p1), ("P2", e_p2), ("H", e_h)):
        if not ent.exists:
            return f"交集路径 {file_path} 在 {lbl} 处缺失（双边新增/删改冲突拒绝）"
        if ent.entry_type != "blob" or ent.mode not in _REGULAR_FILE_MODES:
            return f"交集路径 {file_path} 在 {lbl} 处非普通文件 blob（type={ent.entry_type!r}, mode={ent.mode!r}）"
        if ent.content is None or not _is_full_sha40(ent.blob_sha):
            return f"交集路径 {file_path} 在 {lbl} 处缺少完整 blob 内容或 SHA"
        if _git_blob_sha1(ent.content) != ent.blob_sha.lower():
            return f"交集路径 {file_path} 在 {lbl} 处内容与 Git blob SHA-1 不符"

    if e_p1.mode == e_p2.mode:
        expected_mode = e_p1.mode
    elif e_p1.mode == e_b.mode:
        expected_mode = e_p2.mode
    elif e_p2.mode == e_b.mode:
        expected_mode = e_p1.mode
    else:
        return f"交集路径 {file_path} 存在文件权限模式冲突"
    if e_h.mode != expected_mode:
        return f"交集路径 {file_path} 的 H 文件权限模式 {e_h.mode!r} != 期望 {expected_mode!r}"

    attr_err = _check_gitattributes_for_path(file_path, attrs_by_snapshot)
    if attr_err is not None:
        return attr_err

    assert e_b.content is not None and e_p1.content is not None and e_p2.content is not None and e_h.content is not None
    ok_merge, merged_bytes, merge_err = _run_git_merge_file(e_p1.content, e_b.content, e_p2.content)
    if not ok_merge:
        return f"交集路径 {file_path} 三路合并失败：{merge_err}"
    merged_sha = _git_blob_sha1(merged_bytes)
    if merged_sha != e_h.blob_sha.lower() or merged_bytes != e_h.content:
        return f"交集路径 {file_path} 三路合并结果与 H 内容不符（疑似手工改树/恶魔合并）"
    return None


def _tree_diff_paths_and_exact_renames(
    base_tree: Mapping[str, _TreeFileEntry],
    head_tree: Mapping[str, _TreeFileEntry],
) -> tuple[frozenset[str], tuple[tuple[str, str], ...], frozenset[str], frozenset[str]]:
    changed: set[str] = set()
    deleted_paths: set[str] = set()
    added_paths: set[str] = set()
    deleted_by_sha: dict[str, list[str]] = {}
    added_by_sha: dict[str, list[str]] = {}
    for path in set(base_tree.keys()) | set(head_tree.keys()):
        b_ent = base_tree.get(path)
        h_ent = head_tree.get(path)
        if b_ent is None and h_ent is not None:
            changed.add(path)
            added_paths.add(path)
            if h_ent.blob_sha:
                added_by_sha.setdefault(h_ent.blob_sha.lower(), []).append(path)
        elif b_ent is not None and h_ent is None:
            changed.add(path)
            deleted_paths.add(path)
            if b_ent.blob_sha:
                deleted_by_sha.setdefault(b_ent.blob_sha.lower(), []).append(path)
        elif b_ent is not None and h_ent is not None:
            if b_ent.mode != h_ent.mode or b_ent.entry_type != h_ent.entry_type or b_ent.blob_sha.lower() != h_ent.blob_sha.lower():
                changed.add(path)
    renames: list[tuple[str, str]] = []
    for sha, del_paths in deleted_by_sha.items():
        add_paths = added_by_sha.get(sha)
        if not add_paths:
            continue
        for src in del_paths:
            for dst in add_paths:
                if src != dst:
                    renames.append((src, dst))
    return frozenset(changed), tuple(renames), frozenset(deleted_paths), frozenset(added_paths)


def _extract_github_compare_renames(raw_files: Sequence[Any]) -> tuple[list[tuple[str, str]] | None, str]:
    renames: list[tuple[str, str]] = []
    for item in raw_files:
        if not isinstance(item, Mapping):
            return None, "GitHub compare files 包含非对象条目"
        if str(item.get("status") or "").strip().lower() != "renamed":
            continue
        fname = _normalize_repo_path(item.get("filename"))
        prev = _normalize_repo_path(item.get("previous_filename"))
        if not _is_safe_rel_repo_path(fname) or not _is_safe_rel_repo_path(prev):
            return None, f"GitHub compare renamed 条目路径非法（{prev!r} -> {fname!r}）"
        renames.append((prev, fname))
    return renames, ""


def _verify_three_way_merge_from_full_trees(
    t_b: Mapping[str, _TreeFileEntry],
    t_p1: Mapping[str, _TreeFileEntry],
    t_p2: Mapping[str, _TreeFileEntry],
    t_h: Mapping[str, _TreeFileEntry],
    load_content: Callable[[_TreeFileEntry], tuple[bytes | None, str]],
    *,
    r1_extra: Sequence[tuple[str, str]] = (),
    r2_extra: Sequence[tuple[str, str]] = (),
    p1_renames_incomplete: bool = False,
    p2_renames_incomplete: bool = False,
) -> tuple[bool, str, str]:
    """Verify full 3-way merge equality from 4 complete tree maps. Returns `(ok, reject_reason, unavailable_error)`."""
    d1, r1_auto, del1, add1 = _tree_diff_paths_and_exact_renames(t_b, t_p1)
    d2, r2_auto, del2, add2 = _tree_diff_paths_and_exact_renames(t_b, t_p2)
    e1, _, _, _ = _tree_diff_paths_and_exact_renames(t_p1, t_h)
    e2, _, _, _ = _tree_diff_paths_and_exact_renames(t_p2, t_h)

    r1 = tuple(dict.fromkeys((*r1_auto, *r1_extra)))
    r2 = tuple(dict.fromkeys((*r2_auto, *r2_extra)))
    d1_all = set(d1)
    d2_all = set(d2)
    for s, t in r1:
        d1_all.add(s)
        d1_all.add(t)
    for s, t in r2:
        d2_all.add(s)
        d2_all.add(t)

    conflict_err = _has_rename_or_prefix_conflict(d1_all, r1, d2_all, r2)
    if conflict_err is not None:
        return False, conflict_err, ""

    if p1_renames_incomplete and ((del1 & d2_all and add1) or (add1 & d2_all and del1)):
        return False, "B..P1 重命名证据不完整且存在与 B..P2 相交的删增路径，无法排除双边重命名冲突（fail-closed）", ""
    if p2_renames_incomplete and ((del2 & d1_all and add2) or (add2 & d1_all and del2)):
        return False, "B..P2 重命名证据不完整且存在与 B..P1 相交的删增路径，无法排除双边重命名冲突（fail-closed）", ""

    non_inter_err = _verify_non_intersection_paths(d1_all, d2_all, e1, e2)
    if non_inter_err is not None:
        return False, non_inter_err, ""

    inter = sorted(d1_all & d2_all)
    if len(inter) > INTERSECTION_MAX_FILES:
        return False, f"双边交集文件数 {len(inter)} 超出上限 {INTERSECTION_MAX_FILES}（fail-closed）", ""

    absent = _TreeFileEntry(exists=False)
    for path in inter:
        raw_four = [t_b.get(path, absent), t_p1.get(path, absent), t_p2.get(path, absent), t_h.get(path, absent)]
        if _entries_equal(raw_four[1], raw_four[2]):
            if not _entries_equal(raw_four[3], raw_four[1]):
                return False, f"交集路径 {path} 双边一致但 H 条目不匹配（疑似恶魔合并）", ""
            continue
        hydrated_four: list[_TreeFileEntry] = []
        for ent in raw_four:
            if not ent.exists or ent.entry_type != "blob" or ent.mode not in _REGULAR_FILE_MODES:
                hydrated_four.append(ent)
                continue
            if ent.content is not None:
                hydrated_four.append(ent)
                continue
            blob_bytes, unavail = load_content(ent)
            if unavail:
                return False, "", unavail
            if blob_bytes is None:
                return False, f"无法读取交集路径 {path} 的 blob 内容", ""
            hydrated_four.append(
                _TreeFileEntry(
                    exists=True,
                    mode=ent.mode,
                    entry_type=ent.entry_type,
                    blob_sha=ent.blob_sha,
                    content=blob_bytes,
                )
            )
        attrs_by_snapshot: list[dict[str, bytes]] = []
        for snap_tree in (t_b, t_p1, t_p2, t_h):
            snap_attrs: dict[str, bytes] = {}
            for attr_p in _gitattributes_paths_for(path):
                a_ent = snap_tree.get(attr_p)
                if a_ent is None or not a_ent.exists:
                    continue
                if a_ent.entry_type != "blob" or a_ent.mode not in _REGULAR_FILE_MODES:
                    return False, f"快照中 {attr_p} 非普通文件 blob（fail-closed）", ""
                if a_ent.content is not None:
                    snap_attrs[attr_p] = a_ent.content
                else:
                    a_bytes, unavail = load_content(a_ent)
                    if unavail:
                        return False, "", unavail
                    if a_bytes is None:
                        return False, f"无法读取 {attr_p} blob 内容", ""
                    snap_attrs[attr_p] = a_bytes
            attrs_by_snapshot.append(snap_attrs)
        inter_err = _verify_intersection_entries(
            path,
            hydrated_four[0],
            hydrated_four[1],
            hydrated_four[2],
            hydrated_four[3],
            attrs_by_snapshot,
        )
        if inter_err is not None:
            return False, inter_err, ""
    return True, "", ""


def _extract_github_commit_parents(item: Mapping[str, Any]) -> list[str] | None:
    raw_parents = item.get("parents")
    if not isinstance(raw_parents, list):
        return None
    out: list[str] = []
    for p in raw_parents:
        if not isinstance(p, Mapping):
            return None
        sha = _clean_sha(p.get("sha"))
        if not _is_full_sha40(sha):
            return None
        out.append(sha)
    return out


def _extract_gitlab_commit_parents(item: Mapping[str, Any]) -> list[str] | None:
    raw_parents = item.get("parent_ids")
    if not isinstance(raw_parents, list):
        return None
    out: list[str] = []
    for p in raw_parents:
        sha = _clean_sha(p)
        if not _is_full_sha40(sha):
            return None
        out.append(sha)
    return out


def _find_pr_ancestor_witnesses(
    compare_shas: Sequence[str],
    pr_verified_lower: set[str],
    parents_by_sha: Mapping[str, list[str] | None],
) -> dict[str, str]:
    """Return `{unlinked_sha_lower: witness_pr_sha_lower}` for commits in `compare_shas` that are
    provable ancestors (via immutable commit parent pointers inside `compare_shas`) of at least
    one verified same-repo baseline PR commit `V in pr_verified_lower`."""
    if not pr_verified_lower:
        return {}
    compare_low = {s.lower() for s in compare_shas}
    witness_by_u: dict[str, str] = {}
    for v_low in sorted(pr_verified_lower & compare_low):
        visited: set[str] = {v_low}
        stack: list[str] = [v_low]
        while stack:
            cur = stack.pop()
            for raw_p in parents_by_sha.get(cur) or ():
                p_low = _clean_sha(raw_p).lower()
                if not p_low or p_low in visited or p_low not in compare_low:
                    continue
                visited.add(p_low)
                if p_low not in pr_verified_lower:
                    witness_by_u.setdefault(p_low, v_low)
                stack.append(p_low)
    return witness_by_u


def _verify_sync_upstream(
    head: str, parent: str, base_branch: str | None, release_branch: str,
    on_base: Callable[[str, str], tuple[bool, bool, bool]],
    verify_release: Callable[[str, str], tuple[bool, bool, str, str]],
) -> tuple[bool, bool, str, str]:
    if not base_branch or base_branch == release_branch:
        return verify_release(head, parent)

    on_source, valid, truncated = on_base(parent, base_branch)
    if valid and on_source:
        self_ref, valid, truncated = on_base(head, base_branch)
        if valid and not self_ref:
            return True, False, "", ""

    release = verify_release(head, parent)
    if valid or release[0]:
        return release
    if truncated:
        return False, True, f"校验同步提交 {head[:12]} 与起点分支 {base_branch} 的祖先关系发生截断", ""
    return False, False, "", f"无法核实同步提交 {head[:12]} 与起点分支 {base_branch} 的祖先关系"


def _resolve_github_forward_sync(
    client: CliHttpClient,
    repo: str,
    baseline_branch: str,
    *,
    clean_anchor: str,
    target_ref: str | None,
    compare_data: Mapping[str, Any],
    compare_shas: Sequence[str],
    pr_verified_lower: set[str],
    max_pages: int,
    compare_cache: _ProbeCompareCache,
    base_branch: str | None = None, release_branch: str | None = None,
) -> tuple[list[dict[str, Any]], bool, dict[str, dict[str, str]], str, str]:
    """Identify and prove legitimate GitHub default_branch -> baseline_branch forward-sync merges.

    Returns `(remaining_unlinked, truncated, sync_merges, default_branch, unavailable_error)`.
    """
    raw_commits = compare_data.get("commits")
    parents_by_sha: dict[str, list[str] | None] = {}
    if isinstance(raw_commits, list):
        for item in raw_commits:
            if not isinstance(item, Mapping):
                continue
            sha = _clean_sha(item.get("sha"))
            if sha:
                p_list = _extract_github_commit_parents(item)
                if p_list is not None:
                    parents_by_sha[sha.lower()] = p_list

    unlinked_shas = [s for s in compare_shas if s.lower() not in pr_verified_lower]
    missing_parent_shas = [s for s in compare_shas if s.lower() not in parents_by_sha]

    def _fetch_gh_parents(sha: str) -> tuple[str, Any]:
        try:
            obj = client.get_json(f"repos/{repo}/commits/{_encode_ref(sha)}")
            if isinstance(obj, Mapping):
                return "ok", _extract_github_commit_parents(obj)
            return "ok", None
        except ForgeNotFoundError:
            return "not_found", None
        except ForgeError as exc:
            return "error", exc

    if missing_parent_shas:
        parent_outcomes = run_readonly_bounded(missing_parent_shas, _fetch_gh_parents)
        for sha, (kind, payload) in zip(missing_parent_shas, parent_outcomes):
            if kind == "error":
                return [], False, {}, "", f"GitHub 查询提交 {sha[:8]} 父节点失败：{payload}"
            parents_by_sha[sha.lower()] = payload if kind == "ok" else None

    has_two_parent = any(
        isinstance(parents_by_sha.get(s.lower()), list) and len(parents_by_sha[s.lower()] or ()) == 2
        for s in unlinked_shas
    )
    fix_pr_witnesses = _find_pr_ancestor_witnesses(compare_shas, pr_verified_lower, parents_by_sha)
    if not has_two_parent and not fix_pr_witnesses:
        fallback_unlinked = [
            {"sha": s, "reason": f"基线提交 {s[:12]} 未关联任何已合入 {baseline_branch} 的同仓 PR（疑似私推或跨 fork PR）"}
            for s in unlinked_shas
        ]
        return fallback_unlinked, False, {}, "", ""

    try:
        repo_meta = client.get_json(f"repos/{repo}")
    except ForgeNotFoundError:
        repo_meta = None
    except ForgeError as exc:
        return [], False, {}, "", f"GitHub 读取仓库 {repo} 默认分支失败：{exc}"
    platform_default = str(repo_meta.get("default_branch") or "").strip() if isinstance(repo_meta, Mapping) else ""
    default_branch = release_branch if release_branch is not None else platform_default
    if not is_valid_git_branch_name(default_branch) or default_branch == baseline_branch:
        fallback_unlinked = [
            {"sha": s, "reason": f"无法确认仓库 {repo} 合法默认分支（{default_branch!r}），拒绝正向同步豁免"}
            for s in unlinked_shas
        ]
        return fallback_unlinked, False, {}, "", ""

    compare_sha_lower = {s.lower() for s in compare_shas}
    effective_tip_sha = ""
    if target_ref is not None:
        effective_tip_sha = _clean_sha(target_ref)
    else:
        try:
            br_obj = client.get_json(f"repos/{repo}/branches/{_encode_ref(baseline_branch)}")
            c_obj = br_obj.get("commit") if isinstance(br_obj, Mapping) else None
            br_sha = _clean_sha(c_obj.get("sha")) if isinstance(c_obj, Mapping) else ""
            if _is_full_sha40(br_sha):
                if br_sha.lower() not in compare_sha_lower:
                    return [], False, {}, default_branch, f"GitHub 基线 {baseline_branch} 在检查期间发生并发变更（tip={br_sha[:12]}）"
                effective_tip_sha = br_sha
        except ForgeNotFoundError:
            parent_refs = {p.lower() for plist in parents_by_sha.values() if plist for p in plist}
            if compare_shas and compare_shas[-1].lower() not in parent_refs:
                effective_tip_sha = compare_shas[-1]
        except ForgeError as exc:
            return [], False, {}, default_branch, f"GitHub 查询基线分支 {baseline_branch} 顶点失败：{exc}"

    tree_cache: dict[str, dict[str, _TreeFileEntry]] = {}
    tree_truncated_commits: set[str] = set()
    dir_tree_cache: dict[str, list[Mapping[str, Any]]] = {}
    blob_cache: dict[str, bytes] = {}
    mainline_prs_cache: list[Mapping[str, Any]] | None = None

    def _get_gh_blob(blob_sha: str) -> tuple[bytes | None, str]:
        key = blob_sha.lower()
        if key in blob_cache:
            return blob_cache[key], ""
        try:
            b_obj = client.get_json(f"repos/{repo}/git/blobs/{_encode_ref(blob_sha)}")
        except ForgeNotFoundError:
            return None, ""
        except ForgeError as exc:
            return None, f"GitHub 读取 blob {blob_sha[:8]} 失败：{exc}"
        if not isinstance(b_obj, Mapping) or str(b_obj.get("encoding") or "").lower() != "base64":
            return None, ""
        raw_b64 = b_obj.get("content")
        if not isinstance(raw_b64, str):
            return None, ""
        try:
            decoded = base64.b64decode(raw_b64, validate=False)
        except Exception:
            return None, ""
        if _git_blob_sha1(decoded) != key:
            return None, ""
        blob_cache[key] = decoded
        return decoded, ""

    def _get_gh_recursive_tree(commit_sha: str) -> tuple[dict[str, _TreeFileEntry] | None, bool, str]:
        key = commit_sha.lower()
        if key in tree_cache:
            return tree_cache[key], False, ""
        if key in tree_truncated_commits:
            return None, True, ""
        try:
            t_obj = client.get_json(f"repos/{repo}/git/trees/{_encode_ref(commit_sha)}?recursive=1")
        except ForgeNotFoundError:
            return None, False, ""
        except ForgeError as exc:
            return None, False, f"GitHub 读取提交 {commit_sha[:8]} 树对象失败：{exc}"
        if not isinstance(t_obj, Mapping) or not isinstance(t_obj.get("tree"), list):
            return None, False, ""
        if t_obj.get("truncated") is True:
            tree_truncated_commits.add(key)
            return None, True, ""
        out: dict[str, _TreeFileEntry] = {}
        for node in t_obj["tree"]:
            if not isinstance(node, Mapping):
                continue
            ntype = str(node.get("type") or "").strip().lower()
            if ntype == "tree":
                continue
            npath = _normalize_repo_path(node.get("path"))
            nmode = _normalize_git_mode(node.get("mode"))
            nsha = _clean_sha(node.get("sha")).lower()
            if not _is_safe_rel_repo_path(npath) or not _is_full_sha40(nsha):
                return None, False, ""
            eff_type = "symlink" if nmode == "120000" else ntype
            out[npath] = _TreeFileEntry(exists=True, mode=nmode, entry_type=eff_type, blob_sha=nsha)
        tree_cache[key] = out
        return out, False, ""

    def _get_gh_dir_tree(tree_ref: str) -> tuple[list[Mapping[str, Any]] | None, bool, str]:
        key = tree_ref.lower()
        if key in dir_tree_cache:
            return dir_tree_cache[key], False, ""
        try:
            t_obj = client.get_json(f"repos/{repo}/git/trees/{_encode_ref(tree_ref)}")
        except ForgeNotFoundError:
            return None, False, ""
        except ForgeError as exc:
            return None, False, f"GitHub 读取目录树 {tree_ref[:8]} 失败：{exc}"
        if not isinstance(t_obj, Mapping) or not isinstance(t_obj.get("tree"), list):
            return None, False, ""
        if t_obj.get("truncated") is True:
            return None, True, ""
        items = [n for n in t_obj["tree"] if isinstance(n, Mapping)]
        dir_tree_cache[key] = items
        return items, False, ""

    def _lookup_gh_path_entry(commit_sha: str, file_path: str) -> tuple[_TreeFileEntry | None, bool, str]:
        rec_tree, is_trunc, unavail = _get_gh_recursive_tree(commit_sha)
        if unavail:
            return None, False, unavail
        if rec_tree is not None:
            return rec_tree.get(file_path, _TreeFileEntry(exists=False)), False, ""
        if not is_trunc:
            return None, False, ""
        # Fallback for huge repos whose recursive tree truncated: walk non-recursive directory levels.
        parts = file_path.split("/")
        cur_ref = commit_sha
        for idx, seg in enumerate(parts):
            entries_list, d_trunc, d_unavail = _get_gh_dir_tree(cur_ref)
            if d_unavail:
                return None, False, d_unavail
            if d_trunc or entries_list is None:
                return None, True, ""
            matched_node = next((n for n in entries_list if str(n.get("path") or "") == seg), None)
            if matched_node is None:
                return _TreeFileEntry(exists=False), False, ""
            ntype = str(matched_node.get("type") or "").strip().lower()
            nmode = _normalize_git_mode(matched_node.get("mode"))
            nsha = _clean_sha(matched_node.get("sha")).lower()
            if idx < len(parts) - 1:
                if ntype != "tree" or not _is_full_sha40(nsha):
                    return _TreeFileEntry(exists=False), False, ""
                cur_ref = nsha
            else:
                if not _is_full_sha40(nsha):
                    return None, False, ""
                eff_type = "symlink" if nmode == "120000" else ntype
                return _TreeFileEntry(exists=True, mode=nmode, entry_type=eff_type, blob_sha=nsha), False, ""
        return _TreeFileEntry(exists=False), False, ""

    def _load_gh_mainline_prs() -> tuple[list[Mapping[str, Any]] | None, str]:
        nonlocal mainline_prs_cache
        if mainline_prs_cache is not None:
            return mainline_prs_cache, ""
        repo_owner = repo.split("/", 1)[0]
        head_filter = f"{repo_owner}:{baseline_branch}"
        ep = (
            f"repos/{repo}/pulls?state=closed&base={_encode_ref(default_branch)}"
            f"&head={_encode_ref(head_filter)}&per_page=100"
        )
        try:
            raw_prs = client.paginate_list(ep, max_pages=max_pages)
        except ForgeError as exc:
            return None, f"GitHub 查询已合主干 PR 失败：{exc}"
        mainline_prs_cache = [
            pr for pr in raw_prs
            if isinstance(pr, Mapping)
            and _is_same_github_repo_pr(pr, repo, default_branch)
            and str((pr.get("head") or {}).get("ref") if isinstance(pr.get("head"), Mapping) else "") == baseline_branch
        ]
        return mainline_prs_cache, ""

    def _verify_upstream(h_sha: str, p2_sha: str) -> tuple[bool, bool, str, str]:
        return _verify_sync_upstream(
            h_sha, p2_sha, base_branch, default_branch,
            lambda sha, ref: _github_is_ancestor(client, repo, sha, ref, cache=None),
            _verify_release,
        )

    def _verify_release(h_sha: str, p2_sha: str) -> tuple[bool, bool, str, str]:
        h_on_def, h_valid, h_trunc = _github_is_ancestor(client, repo, h_sha, default_branch, cache=None)
        if not h_valid:
            if h_trunc:
                return False, True, f"校验 {h_sha[:12]} 相对 {default_branch} 祖先关系发生截断", ""
            return False, False, "", f"GitHub 校验 {h_sha[:8]} 是否已在 {default_branch} 失败"

        if not h_on_def:
            p2_on_def, p2_valid, p2_trunc = _github_is_ancestor(client, repo, p2_sha, default_branch, cache=None)
            if not p2_valid:
                if p2_trunc:
                    return False, True, f"校验第二父 {p2_sha[:12]} 相对 {default_branch} 祖先关系发生截断", ""
                return False, False, "", f"GitHub 校验第二父 {p2_sha[:8]} 是否在 {default_branch} 失败"
            if not p2_on_def:
                return False, False, f"同步合并提交 {h_sha[:12]} 的第二父 {p2_sha[:12]} 非默认分支 {default_branch} 祖先", ""
            return True, False, "", ""

        # H is already an ancestor of default_branch: strip demand's own mainline merge subtree (anti-self-reference).
        ml_prs, ml_err = _load_gh_mainline_prs()
        if ml_err:
            return False, False, "", ml_err
        for pr in ml_prs or ():
            l_main = _clean_sha(pr.get("merge_commit_sha"))
            pr_head = _clean_sha((pr.get("head") or {}).get("sha") if isinstance(pr.get("head"), Mapping) else "")
            if not _is_full_sha40(l_main):
                continue
            try:
                l_obj = client.get_json(f"repos/{repo}/commits/{_encode_ref(l_main)}")
            except ForgeNotFoundError:
                continue
            except ForgeError as exc:
                return False, False, "", f"GitHub 查询主干合并提交 {l_main[:8]} 失败：{exc}"
            l_parents = _extract_github_commit_parents(l_obj) if isinstance(l_obj, Mapping) else None
            if not l_parents or len(l_parents) != 2:
                continue
            m_prev, second_p = l_parents[0], l_parents[1]
            if _is_full_sha40(pr_head) and second_p.lower() != pr_head.lower():
                continue
            l_on_def, l_valid, l_trunc = _github_is_ancestor(client, repo, l_main, default_branch, cache=None)
            if not l_valid:
                if l_trunc:
                    return False, True, "校验主干合并提交落盘关系发生截断", ""
                return False, False, "", f"GitHub 校验主干合并提交 {l_main[:8]} 落盘失败"
            if not l_on_def:
                continue
            h_in_second, hs_valid, hs_trunc = _github_is_ancestor(client, repo, h_sha, second_p, cache=compare_cache)
            if not hs_valid:
                if hs_trunc:
                    return False, True, "校验主干合并提交子树关系发生截断", ""
                return False, False, "", f"GitHub 校验 {h_sha[:8]} 归属主干合并子树失败"
            if not h_in_second:
                continue
            h_in_mprev, hm_valid, hm_trunc = _github_is_ancestor(client, repo, h_sha, m_prev, cache=compare_cache)
            if not hm_valid:
                if hm_trunc:
                    return False, True, "校验主干合入前参考点 M_prev 发生截断", ""
                return False, False, "", f"GitHub 校验 {h_sha[:8]} 相对 M_prev 失败"
            if not h_in_mprev:
                p2_in_mprev, pm_valid, pm_trunc = _github_is_ancestor(client, repo, p2_sha, m_prev, cache=compare_cache)
                if not pm_valid:
                    if pm_trunc:
                        return False, True, f"校验第二父 {p2_sha[:12]} 相对 M_prev 发生截断", ""
                    return False, False, "", f"GitHub 校验第二父 {p2_sha[:8]} 相对 M_prev 失败"
                if p2_in_mprev:
                    return True, False, "", ""
                return False, False, f"主干合入后自引用防护拦截：第二父 {p2_sha[:12]} 非主干合入前基点 {m_prev[:12]} 祖先", ""

        # Fallback (e.g. fast-forward mainline landing without 2-parent L_main): P2 must be anchor_sha or linked to a merged same-repo PR targeting default_branch (excluding baseline_branch itself).
        if p2_sha.lower() == clean_anchor.lower():
            return True, False, "", ""
        try:
            p2_pulls = client.paginate_list(
                f"repos/{repo}/commits/{_encode_ref(p2_sha)}/pulls?per_page=100",
                max_pages=max_pages,
            )
        except ForgeError as exc:
            if _is_pagination_truncation_error(exc):
                return False, True, f"查询第二父 {p2_sha[:12]} 关联主干 PR 分页截断", ""
            return False, False, "", f"GitHub 查询第二父 {p2_sha[:8]} 关联主干 PR 失败：{exc}"
        for pr in p2_pulls:
            if not isinstance(pr, Mapping):
                continue
            head_ref = str((pr.get("head") or {}).get("ref") if isinstance(pr.get("head"), Mapping) else "")
            if head_ref == baseline_branch:
                continue
            if _is_same_github_repo_pr(pr, repo, default_branch):
                return True, False, "", ""
        return False, False, f"主干合入后自引用防护拦截：第二父 {p2_sha[:12]} 未关联非本基线已合主干 PR", ""

    def _fetch_gh_compare(base_sha: str, head_sha: str) -> tuple[Mapping[str, Any] | None, bool, str]:
        try:
            data = client.get_json(f"repos/{repo}/compare/{_encode_ref(base_sha)}...{_encode_ref(head_sha)}")
        except ForgeNotFoundError:
            return None, False, ""
        except ForgeError as exc:
            return None, False, f"GitHub compare({base_sha[:8]}...{head_sha[:8]}) 失败：{exc}"
        if not isinstance(data, Mapping):
            return None, False, ""
        raw_c = data.get("commits")
        if not isinstance(raw_c, list):
            return None, False, ""
        tc = data.get("total_commits")
        is_trunc = (isinstance(tc, int) and not isinstance(tc, bool) and tc > len(raw_c)) or len(raw_c) >= GITHUB_COMPARE_MAX_COMMITS
        return data, is_trunc, ""

    def _verify_gh_sync_merge(h_sha: str, p1_sha: str, p2_sha: str) -> _SyncVerifyOutcome:
        if p1_sha.lower() == p2_sha.lower() or h_sha.lower() in {p1_sha.lower(), p2_sha.lower()}:
            return _SyncVerifyOutcome(ok=False, reason=f"同步合并提交 {h_sha[:12]} 父提交非法")

        p2_ok, p2_trunc, p2_reason, p2_unavail = _verify_upstream(h_sha, p2_sha)
        if p2_unavail:
            return _SyncVerifyOutcome(ok=False, unavailable_error=p2_unavail)
        if not p2_ok:
            return _SyncVerifyOutcome(ok=False, reason=p2_reason, truncated=p2_trunc)

        cmp_12, trunc_12, err_12 = _fetch_gh_compare(p1_sha, p2_sha)
        if err_12:
            return _SyncVerifyOutcome(ok=False, unavailable_error=err_12)
        if trunc_12:
            return _SyncVerifyOutcome(ok=False, reason=f"compare({p1_sha[:12]}...{p2_sha[:12]}) 发生提交截断", truncated=True)
        if cmp_12 is None:
            return _SyncVerifyOutcome(ok=False, reason=f"compare({p1_sha[:12]}...{p2_sha[:12]}) 不可用")
        upstream_shas = [
            s.lower()
            for item in cmp_12["commits"]
            if isinstance(item, Mapping) and (s := _clean_sha(item.get("sha"))) and _is_full_sha40(s)
        ]
        if len(upstream_shas) != len(cmp_12["commits"]):
            return _SyncVerifyOutcome(ok=False, reason=f"compare({p1_sha[:12]}...{p2_sha[:12]}) 包含无效提交条目")
        if not upstream_shas:
            return _SyncVerifyOutcome(ok=False, reason=f"同步合并提交 {h_sha[:12]} 无上游演进提交（空转合并拒绝）")

        cmp_21, trunc_21, err_21 = _fetch_gh_compare(p2_sha, p1_sha)
        if err_21:
            return _SyncVerifyOutcome(ok=False, unavailable_error=err_21)
        if trunc_21:
            return _SyncVerifyOutcome(ok=False, reason=f"compare({p2_sha[:12]}...{p1_sha[:12]}) 发生提交截断", truncated=True)
        if cmp_21 is None:
            return _SyncVerifyOutcome(ok=False, reason=f"compare({p2_sha[:12]}...{p1_sha[:12]}) 不可用")

        mb_12 = _clean_sha((cmp_12.get("merge_base_commit") or {}).get("sha") if isinstance(cmp_12.get("merge_base_commit"), Mapping) else "")
        mb_21 = _clean_sha((cmp_21.get("merge_base_commit") or {}).get("sha") if isinstance(cmp_21.get("merge_base_commit"), Mapping) else "")
        if not _is_full_sha40(mb_12) or not _is_full_sha40(mb_21) or mb_12.lower() != mb_21.lower():
            return _SyncVerifyOutcome(ok=False, reason=f"同步合并提交 {h_sha[:12]} 无法锁定唯一 40 位 merge_base")
        b_sha = mb_12

        cmp_1h, trunc_1h, err_1h = _fetch_gh_compare(p1_sha, h_sha)
        if err_1h:
            return _SyncVerifyOutcome(ok=False, unavailable_error=err_1h)
        if trunc_1h:
            return _SyncVerifyOutcome(ok=False, reason=f"compare({p1_sha[:12]}...{h_sha[:12]}) 发生提交截断", truncated=True)
        if cmp_1h is None:
            return _SyncVerifyOutcome(ok=False, reason=f"compare({p1_sha[:12]}...{h_sha[:12]}) 不可用")
        mb_1h = _clean_sha((cmp_1h.get("merge_base_commit") or {}).get("sha") if isinstance(cmp_1h.get("merge_base_commit"), Mapping) else "")
        if mb_1h.lower() != p1_sha.lower():
            return _SyncVerifyOutcome(ok=False, reason=f"compare(P1...H) 共同祖先 {mb_1h[:12]} != P1")

        cmp_2h, trunc_2h, err_2h = _fetch_gh_compare(p2_sha, h_sha)
        if err_2h:
            return _SyncVerifyOutcome(ok=False, unavailable_error=err_2h)
        if trunc_2h:
            return _SyncVerifyOutcome(ok=False, reason=f"compare({p2_sha[:12]}...{h_sha[:12]}) 发生提交截断", truncated=True)
        if cmp_2h is None:
            return _SyncVerifyOutcome(ok=False, reason=f"compare({p2_sha[:12]}...{h_sha[:12]}) 不可用")
        mb_2h = _clean_sha((cmp_2h.get("merge_base_commit") or {}).get("sha") if isinstance(cmp_2h.get("merge_base_commit"), Mapping) else "")
        if mb_2h.lower() != p2_sha.lower():
            return _SyncVerifyOutcome(ok=False, reason=f"compare(P2...H) 共同祖先 {mb_2h[:12]} != P2")

        files_lists = [cmp_21.get("files"), cmp_12.get("files"), cmp_1h.get("files"), cmp_2h.get("files")]
        if any(not isinstance(fl, list) for fl in files_lists):
            return _SyncVerifyOutcome(ok=False, reason=f"GitHub compare 缺少 files 列表，无法证明 {h_sha[:12]} 内容完整性")

        if any(len(fl) >= GITHUB_COMPARE_MAX_FILES for fl in files_lists):
            r1_extra, r1_err = _extract_github_compare_renames(files_lists[0])
            if r1_extra is None:
                return _SyncVerifyOutcome(ok=False, reason=r1_err)
            r2_extra, r2_err = _extract_github_compare_renames(files_lists[1])
            if r2_extra is None:
                return _SyncVerifyOutcome(ok=False, reason=r2_err)
            full_trees: list[dict[str, _TreeFileEntry]] = []
            for c_sha in (b_sha, p1_sha, p2_sha, h_sha):
                ft, ft_trunc, ft_unavail = _get_gh_recursive_tree(c_sha)
                if ft_unavail:
                    return _SyncVerifyOutcome(ok=False, unavailable_error=ft_unavail)
                if ft_trunc:
                    return _SyncVerifyOutcome(ok=False, reason=f"GitHub 递归树 git/trees/{c_sha[:12]} 截断（fail-closed）", truncated=True)
                if ft is None:
                    return _SyncVerifyOutcome(ok=False, reason=f"无法读取提交 {c_sha[:12]} 递归树对象")
                full_trees.append(ft)
            ok_t, rej_t, unavail_t = _verify_three_way_merge_from_full_trees(
                full_trees[0],
                full_trees[1],
                full_trees[2],
                full_trees[3],
                lambda ent: _get_gh_blob(ent.blob_sha),
                r1_extra=r1_extra,
                r2_extra=r2_extra,
                p1_renames_incomplete=len(files_lists[0]) >= GITHUB_COMPARE_MAX_FILES,
                p2_renames_incomplete=len(files_lists[1]) >= GITHUB_COMPARE_MAX_FILES,
            )
            if unavail_t:
                return _SyncVerifyOutcome(ok=False, unavailable_error=unavail_t)
            if not ok_t:
                return _SyncVerifyOutcome(ok=False, reason=f"同步合并提交 {h_sha[:12]} 防恶魔合并校验失败：{rej_t}")
            return _SyncVerifyOutcome(ok=True, upstream_shas_lower=frozenset(upstream_shas))

        d1_sum, d1_err = _parse_github_compare_files(files_lists[0])
        d2_sum, d2_err = _parse_github_compare_files(files_lists[1])
        e1_sum, e1_err = _parse_github_compare_files(files_lists[2])
        e2_sum, e2_err = _parse_github_compare_files(files_lists[3])
        for err_msg in (d1_err, d2_err, e1_err, e2_err):
            if err_msg:
                return _SyncVerifyOutcome(ok=False, reason=err_msg)
        assert d1_sum is not None and d2_sum is not None and e1_sum is not None and e2_sum is not None

        conflict_err = _has_rename_or_prefix_conflict(d1_sum.changed, d1_sum.renames, d2_sum.changed, d2_sum.renames)
        if conflict_err is not None:
            return _SyncVerifyOutcome(ok=False, reason=f"同步合并提交 {h_sha[:12]} {conflict_err}")

        non_inter_err = _verify_non_intersection_paths(d1_sum.changed, d2_sum.changed, e1_sum.changed, e2_sum.changed)
        if non_inter_err is not None:
            return _SyncVerifyOutcome(ok=False, reason=f"同步合并提交 {h_sha[:12]} {non_inter_err}")

        inter = d1_sum.changed & d2_sum.changed
        d2_only = d2_sum.changed - inter
        d1_only = d1_sum.changed - inter
        meta_err = _verify_github_non_intersection_metadata(d2_sum, e1_sum, d2_only, "B..P2 vs P1..H")
        if meta_err is None:
            meta_err = _verify_github_non_intersection_metadata(d1_sum, e2_sum, d1_only, "B..P1 vs P2..H")
        if meta_err is not None:
            return _SyncVerifyOutcome(ok=False, reason=f"同步合并提交 {h_sha[:12]} {meta_err}")

        if len(inter) > INTERSECTION_MAX_FILES:
            return _SyncVerifyOutcome(ok=False, reason=f"双边交集文件数 {len(inter)} 超出上限 {INTERSECTION_MAX_FILES}（fail-closed）")

        for path in sorted(inter):
            four_commits = (b_sha, p1_sha, p2_sha, h_sha)
            raw_four: list[_TreeFileEntry] = []
            for c_sha in four_commits:
                ent, e_trunc, e_unavail = _lookup_gh_path_entry(c_sha, path)
                if e_unavail:
                    return _SyncVerifyOutcome(ok=False, unavailable_error=e_unavail)
                if e_trunc:
                    return _SyncVerifyOutcome(ok=False, reason=f"读取交集路径 {path} 树对象截断", truncated=True)
                if ent is None:
                    return _SyncVerifyOutcome(ok=False, reason=f"无法定位提交 {c_sha[:12]} 的树对象")
                raw_four.append(ent)

            if _entries_equal(raw_four[1], raw_four[2]):
                if not _entries_equal(raw_four[3], raw_four[1]):
                    return _SyncVerifyOutcome(ok=False, reason=f"交集路径 {path} 双边一致但 H 条目不匹配（疑似恶魔合并）")
                continue

            hydrated_four: list[_TreeFileEntry] = []
            for ent in raw_four:
                if not ent.exists or ent.entry_type != "blob" or ent.mode not in _REGULAR_FILE_MODES:
                    hydrated_four.append(ent)
                    continue
                b_bytes, b_unavail = _get_gh_blob(ent.blob_sha)
                if b_unavail:
                    return _SyncVerifyOutcome(ok=False, unavailable_error=b_unavail)
                if b_bytes is None:
                    return _SyncVerifyOutcome(ok=False, reason=f"无法读取交集路径 {path} 的 blob 内容")
                hydrated_four.append(
                    _TreeFileEntry(exists=True, mode=ent.mode, entry_type=ent.entry_type, blob_sha=ent.blob_sha, content=b_bytes)
                )

            attrs_by_snapshot: list[dict[str, bytes]] = []
            for c_sha in four_commits:
                snap_attrs: dict[str, bytes] = {}
                for attr_p in _gitattributes_paths_for(path):
                    a_ent, a_trunc, a_unavail = _lookup_gh_path_entry(c_sha, attr_p)
                    if a_unavail:
                        return _SyncVerifyOutcome(ok=False, unavailable_error=a_unavail)
                    if a_trunc:
                        return _SyncVerifyOutcome(ok=False, reason=f"读取 {attr_p} 树对象截断", truncated=True)
                    if a_ent is None:
                        return _SyncVerifyOutcome(ok=False, reason=f"无法定位提交 {c_sha[:12]} 的 {attr_p}")
                    if not a_ent.exists:
                        continue
                    if a_ent.entry_type != "blob" or a_ent.mode not in _REGULAR_FILE_MODES:
                        return _SyncVerifyOutcome(ok=False, reason=f"提交 {c_sha[:12]} 中 {attr_p} 非普通文件 blob（fail-closed）")
                    a_bytes, ab_unavail = _get_gh_blob(a_ent.blob_sha)
                    if ab_unavail:
                        return _SyncVerifyOutcome(ok=False, unavailable_error=ab_unavail)
                    if a_bytes is None:
                        return _SyncVerifyOutcome(ok=False, reason=f"无法读取提交 {c_sha[:12]} 的 {attr_p} 内容")
                    snap_attrs[attr_p] = a_bytes
                attrs_by_snapshot.append(snap_attrs)

            inter_err = _verify_intersection_entries(
                path,
                hydrated_four[0],
                hydrated_four[1],
                hydrated_four[2],
                hydrated_four[3],
                attrs_by_snapshot,
            )
            if inter_err is not None:
                return _SyncVerifyOutcome(ok=False, reason=f"同步合并提交 {h_sha[:12]} {inter_err}")

        return _SyncVerifyOutcome(ok=True, upstream_shas_lower=frozenset(upstream_shas))

    verified_first_parent_bases: set[str] = {clean_anchor.lower()} | set(pr_verified_lower)
    sync_merge_verified_set: set[str] = set()
    sync_merges: dict[str, dict[str, str]] = {}
    sync_upstream_exempted: set[str] = set()
    rejection_reasons: dict[str, str] = {}
    attempted_candidates: set[str] = set()
    sync_truncated = False

    while True:
        progressed = False
        for sha in compare_shas:
            sha_low = sha.lower()
            if sha_low in pr_verified_lower or sha_low in sync_merge_verified_set or sha_low in attempted_candidates:
                continue
            parents = parents_by_sha.get(sha_low)
            if not parents or len(parents) != 2:
                continue
            p1, p2 = parents[0], parents[1]
            if p1.lower() not in verified_first_parent_bases:
                continue
            attempted_candidates.add(sha_low)
            outcome = _verify_gh_sync_merge(sha, p1, p2)
            if outcome.unavailable_error:
                return [], sync_truncated, sync_merges, default_branch, outcome.unavailable_error
            if outcome.truncated:
                sync_truncated = True
            if outcome.ok:
                sync_merge_verified_set.add(sha_low)
                verified_first_parent_bases.add(sha_low)
                sync_merges[sha_low] = {"first_parent": p1.lower(), "second_parent": p2.lower()}
                sync_upstream_exempted.update(outcome.upstream_shas_lower)
                progressed = True
            else:
                rejection_reasons[sha_low] = outcome.reason
        if not progressed:
            break

    # Controlled conflict-fix PR upstream-ancestor exemption:
    # A commit U in compare(anchor_sha...loop/*) is exempted iff U is BOTH an ancestor of a
    # verified same-repo baseline PR commit V (in pr_verified_lower) AND a verified upstream
    # default_branch ancestor (subject to the same post-mainline anti-self-reference guard).
    for sha in compare_shas:
        sha_low = sha.lower()
        if sha_low in pr_verified_lower or sha_low in sync_merge_verified_set or sha_low in sync_upstream_exempted:
            continue
        witness_v = fix_pr_witnesses.get(sha_low)
        if not witness_v:
            continue
        ok_up, up_trunc, up_rej, up_unavail = _verify_upstream(witness_v, sha)
        if up_unavail:
            return [], sync_truncated, sync_merges, default_branch, up_unavail
        if up_trunc:
            sync_truncated = True
        if ok_up:
            sync_upstream_exempted.add(sha_low)
        elif up_rej:
            rejection_reasons.setdefault(sha_low, up_rej)

    remaining_unlinked: list[dict[str, Any]] = []
    unlinked_low_set: set[str] = set()
    for sha in compare_shas:
        sha_low = sha.lower()
        if sha_low in pr_verified_lower or sha_low in sync_merge_verified_set or sha_low in sync_upstream_exempted:
            continue
        unlinked_low_set.add(sha_low)
        reason = rejection_reasons.get(sha_low) or (
            f"基线提交 {sha[:12]} 未关联任何已合入 {baseline_branch} 的同仓 PR（疑似私推或跨 fork PR）"
        )
        remaining_unlinked.append({"sha": sha, "reason": reason})

    if compare_shas:
        tip_low = effective_tip_sha.lower() if _is_full_sha40(effective_tip_sha) else ""
        if not tip_low or tip_low not in (pr_verified_lower | sync_merge_verified_set):
            if not tip_low or tip_low not in unlinked_low_set:
                remaining_unlinked.append(
                    {
                        "sha": effective_tip_sha or compare_shas[-1],
                        "reason": f"基线比较终点 {(effective_tip_sha or compare_shas[-1])[:12]} 不属于已验真基线 PR 提交或正向同步合并提交",
                    }
                )

    return remaining_unlinked, sync_truncated, sync_merges, default_branch, ""


def _resolve_gitlab_forward_sync(
    client: CliHttpClient,
    enc: str,
    repo: str,
    baseline_branch: str,
    *,
    clean_anchor: str,
    target_ref: str | None,
    compare_data: Mapping[str, Any],
    compare_shas: Sequence[str],
    pr_verified_lower: set[str],
    max_pages: int,
    compare_cache: _ProbeCompareCache,
    base_branch: str | None = None, release_branch: str | None = None,
) -> tuple[list[dict[str, Any]], bool, dict[str, dict[str, str]], str, str]:
    """Identify and prove legitimate GitLab default_branch -> baseline_branch forward-sync merges.

    Returns `(remaining_unlinked, truncated, sync_merges, default_branch, unavailable_error)`.
    """
    raw_commits = compare_data.get("commits")
    parents_by_sha: dict[str, list[str] | None] = {}
    if isinstance(raw_commits, list):
        for item in raw_commits:
            if not isinstance(item, Mapping):
                continue
            sha = _clean_sha(item.get("id") or item.get("sha"))
            if sha:
                p_list = _extract_gitlab_commit_parents(item)
                if p_list is not None:
                    parents_by_sha[sha.lower()] = p_list

    unlinked_shas = [s for s in compare_shas if s.lower() not in pr_verified_lower]
    missing_parent_shas = [s for s in compare_shas if s.lower() not in parents_by_sha]

    def _fetch_gl_parents(sha: str) -> tuple[str, Any]:
        try:
            obj = client.get_json(f"projects/{enc}/repository/commits/{_encode_ref(sha)}")
            if isinstance(obj, Mapping):
                return "ok", _extract_gitlab_commit_parents(obj)
            return "ok", None
        except ForgeNotFoundError:
            return "not_found", None
        except ForgeError as exc:
            return "error", exc

    if missing_parent_shas:
        parent_outcomes = run_readonly_bounded(missing_parent_shas, _fetch_gl_parents)
        for sha, (kind, payload) in zip(missing_parent_shas, parent_outcomes):
            if kind == "error":
                return [], False, {}, "", f"GitLab 查询提交 {sha[:8]} 父节点失败：{payload}"
            parents_by_sha[sha.lower()] = payload if kind == "ok" else None

    has_two_parent = any(
        isinstance(parents_by_sha.get(s.lower()), list) and len(parents_by_sha[s.lower()] or ()) == 2
        for s in unlinked_shas
    )
    fix_pr_witnesses = _find_pr_ancestor_witnesses(compare_shas, pr_verified_lower, parents_by_sha)
    if not has_two_parent and not fix_pr_witnesses:
        fallback_unlinked = [
            {"sha": s, "reason": f"基线提交 {s[:12]} 未关联任何已合入 {baseline_branch} 的同仓 MR（疑似私推）"}
            for s in unlinked_shas
        ]
        return fallback_unlinked, False, {}, "", ""

    try:
        proj_meta = client.get_json(f"projects/{enc}")
    except ForgeNotFoundError:
        proj_meta = None
    except ForgeError as exc:
        return [], False, {}, "", f"GitLab 读取项目 {repo} 默认分支失败：{exc}"
    platform_default = str(proj_meta.get("default_branch") or "").strip() if isinstance(proj_meta, Mapping) else ""
    default_branch = release_branch if release_branch is not None else platform_default
    project_id = proj_meta.get("id") if isinstance(proj_meta, Mapping) else None
    if not is_valid_git_branch_name(default_branch) or default_branch == baseline_branch:
        fallback_unlinked = [
            {"sha": s, "reason": f"无法确认项目 {repo} 合法默认分支（{default_branch!r}），拒绝正向同步豁免"}
            for s in unlinked_shas
        ]
        return fallback_unlinked, False, {}, "", ""

    compare_sha_lower = {s.lower() for s in compare_shas}
    effective_tip_sha = ""
    if target_ref is not None:
        effective_tip_sha = _clean_sha(target_ref)
    else:
        cmp_tip_obj = compare_data.get("commit")
        cmp_tip = _clean_sha(cmp_tip_obj.get("id") or cmp_tip_obj.get("sha")) if isinstance(cmp_tip_obj, Mapping) else ""
        if _is_full_sha40(cmp_tip) and cmp_tip.lower() in compare_sha_lower:
            effective_tip_sha = cmp_tip
        else:
            try:
                br_obj = client.get_json(f"projects/{enc}/repository/branches/{_encode_ref(baseline_branch)}")
                c_obj = br_obj.get("commit") if isinstance(br_obj, Mapping) else None
                br_sha = _clean_sha(c_obj.get("id") or c_obj.get("sha")) if isinstance(c_obj, Mapping) else ""
                if _is_full_sha40(br_sha):
                    if br_sha.lower() not in compare_sha_lower:
                        return [], False, {}, default_branch, f"GitLab 基线 {baseline_branch} 在检查期间发生并发变更（tip={br_sha[:12]}）"
                    effective_tip_sha = br_sha
            except ForgeNotFoundError:
                parent_refs = {p.lower() for plist in parents_by_sha.values() if plist for p in plist}
                if compare_shas and compare_shas[-1].lower() not in parent_refs:
                    effective_tip_sha = compare_shas[-1]
            except ForgeError as exc:
                return [], False, {}, default_branch, f"GitLab 查询基线分支 {baseline_branch} 顶点失败：{exc}"

    file_cache: dict[tuple[str, str], tuple[bool, bytes | None, str, bool | None]] = {}
    mainline_mrs_cache: list[Mapping[str, Any]] | None = None

    def _fetch_gl_file(commit_sha: str, file_path: str) -> tuple[bool, bytes | None, str, bool | None, str]:
        """Return `(exists, content_bytes, blob_sha, execute_filemode, unavailable_error)`."""
        key = (commit_sha.lower(), file_path)
        if key in file_cache:
            ex, content, bsha, exec_flag = file_cache[key]
            return ex, content, bsha, exec_flag, ""
        ep = f"projects/{enc}/repository/files/{quote(file_path, safe='')}?ref={_encode_ref(commit_sha)}"
        try:
            f_obj = client.get_json(ep)
        except ForgeNotFoundError:
            file_cache[key] = (False, None, "", None)
            return False, None, "", None, ""
        except ForgeError as exc:
            return False, None, "", None, f"GitLab 读取文件 {file_path}@{commit_sha[:8]} 失败：{exc}"
        if not isinstance(f_obj, Mapping) or str(f_obj.get("encoding") or "").lower() != "base64":
            return False, None, "", None, f"GitLab 文件 {file_path}@{commit_sha[:8]} 返回非法编码载荷"
        raw_b64 = f_obj.get("content")
        if not isinstance(raw_b64, str):
            return False, None, "", None, f"GitLab 文件 {file_path}@{commit_sha[:8]} 缺少 content"
        try:
            decoded = base64.b64decode(raw_b64, validate=False)
        except Exception:
            return False, None, "", None, f"GitLab 文件 {file_path}@{commit_sha[:8]} base64 解码失败"
        computed_sha = _git_blob_sha1(decoded)
        reported_blob_id = _clean_sha(f_obj.get("blob_id")).lower()
        if reported_blob_id and reported_blob_id != computed_sha:
            return False, None, "", None, f"GitLab 文件 {file_path}@{commit_sha[:8]} blob_id 与内容 SHA-1 不符"
        exec_flag = f_obj.get("execute_filemode") if isinstance(f_obj.get("execute_filemode"), bool) else None
        file_cache[key] = (True, decoded, computed_sha, exec_flag)
        return True, decoded, computed_sha, exec_flag, ""

    def _is_valid_gl_pid(val: Any) -> bool:
        return isinstance(val, int) and not isinstance(val, bool) and val > 0

    def _is_same_gl_mr(mr: Mapping[str, Any], target_branch: str) -> bool:
        if str(mr.get("state") or "").strip().lower() != "merged":
            return False
        if str(mr.get("target_branch") or "") != target_branch:
            return False
        src_pid = mr.get("source_project_id")
        tgt_pid = mr.get("target_project_id")
        if not (_is_valid_gl_pid(src_pid) and _is_valid_gl_pid(tgt_pid) and _is_valid_gl_pid(project_id)):
            return False
        return src_pid == tgt_pid == project_id

    def _load_gl_mainline_mrs() -> tuple[list[Mapping[str, Any]] | None, str]:
        nonlocal mainline_mrs_cache
        if mainline_mrs_cache is not None:
            return mainline_mrs_cache, ""
        ep = (
            f"projects/{enc}/merge_requests?state=merged"
            f"&source_branch={_encode_ref(baseline_branch)}"
            f"&target_branch={_encode_ref(default_branch)}&per_page=100"
        )
        try:
            raw_mrs = client.paginate_list(ep, max_pages=max_pages)
        except ForgeError as exc:
            return None, f"GitLab 查询已合主干 MR 失败：{exc}"
        mainline_mrs_cache = [
            mr for mr in raw_mrs
            if isinstance(mr, Mapping)
            and _is_same_gl_mr(mr, default_branch)
            and str(mr.get("source_branch") or "") == baseline_branch
        ]
        return mainline_mrs_cache, ""

    def _verify_upstream(h_sha: str, p2_sha: str) -> tuple[bool, bool, str, str]:
        return _verify_sync_upstream(
            h_sha, p2_sha, base_branch, default_branch,
            lambda sha, ref: _gitlab_is_ancestor(client, enc, sha, ref, cache=None),
            _verify_release,
        )

    def _verify_release(h_sha: str, p2_sha: str) -> tuple[bool, bool, str, str]:
        h_on_def, h_valid, h_trunc = _gitlab_is_ancestor(client, enc, h_sha, default_branch, cache=None)
        if not h_valid:
            if h_trunc:
                return False, True, f"校验 {h_sha[:12]} 相对 {default_branch} 祖先关系发生截断", ""
            return False, False, "", f"GitLab 校验 {h_sha[:8]} 是否已在 {default_branch} 失败"

        if not h_on_def:
            p2_on_def, p2_valid, p2_trunc = _gitlab_is_ancestor(client, enc, p2_sha, default_branch, cache=None)
            if not p2_valid:
                if p2_trunc:
                    return False, True, f"校验第二父 {p2_sha[:12]} 相对 {default_branch} 祖先关系发生截断", ""
                return False, False, "", f"GitLab 校验第二父 {p2_sha[:8]} 是否在 {default_branch} 失败"
            if not p2_on_def:
                return False, False, f"同步合并提交 {h_sha[:12]} 的第二父 {p2_sha[:12]} 非默认分支 {default_branch} 祖先", ""
            return True, False, "", ""

        ml_mrs, ml_err = _load_gl_mainline_mrs()
        if ml_err:
            return False, False, "", ml_err
        for mr in ml_mrs or ():
            l_main = _clean_sha(mr.get("merge_commit_sha"))
            diff_refs = mr.get("diff_refs") if isinstance(mr.get("diff_refs"), Mapping) else {}
            pr_head = _clean_sha(mr.get("sha") or diff_refs.get("head_sha"))
            if not _is_full_sha40(l_main):
                continue
            try:
                l_obj = client.get_json(f"projects/{enc}/repository/commits/{_encode_ref(l_main)}")
            except ForgeNotFoundError:
                continue
            except ForgeError as exc:
                return False, False, "", f"GitLab 查询主干合并提交 {l_main[:8]} 失败：{exc}"
            l_parents = _extract_gitlab_commit_parents(l_obj) if isinstance(l_obj, Mapping) else None
            if not l_parents or len(l_parents) != 2:
                continue
            m_prev, second_p = l_parents[0], l_parents[1]
            if _is_full_sha40(pr_head) and second_p.lower() != pr_head.lower():
                continue
            l_on_def, l_valid, l_trunc = _gitlab_is_ancestor(client, enc, l_main, default_branch, cache=None)
            if not l_valid:
                if l_trunc:
                    return False, True, "校验主干合并提交落盘关系发生截断", ""
                return False, False, "", f"GitLab 校验主干合并提交 {l_main[:8]} 落盘失败"
            if not l_on_def:
                continue
            h_in_second, hs_valid, hs_trunc = _gitlab_is_ancestor(client, enc, h_sha, second_p, cache=compare_cache)
            if not hs_valid:
                if hs_trunc:
                    return False, True, "校验主干合并提交子树关系发生截断", ""
                return False, False, "", f"GitLab 校验 {h_sha[:8]} 归属主干合并子树失败"
            if not h_in_second:
                continue
            h_in_mprev, hm_valid, hm_trunc = _gitlab_is_ancestor(client, enc, h_sha, m_prev, cache=compare_cache)
            if not hm_valid:
                if hm_trunc:
                    return False, True, "校验主干合入前参考点 M_prev 发生截断", ""
                return False, False, "", f"GitLab 校验 {h_sha[:8]} 相对 M_prev 失败"
            if not h_in_mprev:
                p2_in_mprev, pm_valid, pm_trunc = _gitlab_is_ancestor(client, enc, p2_sha, m_prev, cache=compare_cache)
                if not pm_valid:
                    if pm_trunc:
                        return False, True, f"校验第二父 {p2_sha[:12]} 相对 M_prev 发生截断", ""
                    return False, False, "", f"GitLab 校验第二父 {p2_sha[:8]} 相对 M_prev 失败"
                if p2_in_mprev:
                    return True, False, "", ""
                return False, False, f"主干合入后自引用防护拦截：第二父 {p2_sha[:12]} 非主干合入前基点 {m_prev[:12]} 祖先", ""

        if p2_sha.lower() == clean_anchor.lower():
            return True, False, "", ""
        try:
            p2_mrs = client.paginate_list(
                f"projects/{enc}/repository/commits/{_encode_ref(p2_sha)}/merge_requests?per_page=100",
                max_pages=max_pages,
            )
        except ForgeError as exc:
            if _is_pagination_truncation_error(exc):
                return False, True, f"查询第二父 {p2_sha[:12]} 关联主干 MR 分页截断", ""
            return False, False, "", f"GitLab 查询第二父 {p2_sha[:8]} 关联主干 MR 失败：{exc}"
        for mr in p2_mrs:
            if not isinstance(mr, Mapping):
                continue
            if str(mr.get("source_branch") or "") == baseline_branch:
                continue
            if _is_same_gl_mr(mr, default_branch):
                return True, False, "", ""
        return False, False, f"主干合入后自引用防护拦截：第二父 {p2_sha[:12]} 未关联非本基线已合主干 MR", ""

    def _fetch_gl_straight_compare(from_sha: str, to_sha: str) -> tuple[_DiffSummary | None, bool, str, str]:
        if from_sha.lower() == to_sha.lower():
            return _DiffSummary(frozenset(), (), {}, {}), False, "", ""
        ep = f"projects/{enc}/repository/compare?from={_encode_ref(from_sha)}&to={_encode_ref(to_sha)}&straight=true"
        try:
            data = client.get_json(ep)
        except ForgeNotFoundError:
            return None, False, f"GitLab straight compare({from_sha[:12]}..{to_sha[:12]}) 404", ""
        except ForgeError as exc:
            return None, False, "", f"GitLab straight compare({from_sha[:8]}..{to_sha[:8]}) 失败：{exc}"
        if not isinstance(data, Mapping):
            return None, False, "GitLab straight compare 返回非对象载荷", ""
        if _gitlab_compare_is_truncated(data):
            return None, True, f"GitLab straight compare({from_sha[:12]}..{to_sha[:12]}) 超时或溢出截断（fail-closed）", ""
        raw_diffs = data.get("diffs")
        if not isinstance(raw_diffs, list):
            return None, False, "GitLab straight compare 缺少 diffs 列表", ""
        summary, parse_err = _parse_gitlab_compare_diffs(raw_diffs)
        if summary is None:
            return None, False, parse_err, ""
        return summary, False, "", ""

    def _verify_gl_sync_merge(h_sha: str, p1_sha: str, p2_sha: str) -> _SyncVerifyOutcome:
        if p1_sha.lower() == p2_sha.lower() or h_sha.lower() in {p1_sha.lower(), p2_sha.lower()}:
            return _SyncVerifyOutcome(ok=False, reason=f"同步合并提交 {h_sha[:12]} 父提交非法")

        p2_ok, p2_trunc, p2_reason, p2_unavail = _verify_upstream(h_sha, p2_sha)
        if p2_unavail:
            return _SyncVerifyOutcome(ok=False, unavailable_error=p2_unavail)
        if not p2_ok:
            return _SyncVerifyOutcome(ok=False, reason=p2_reason, truncated=p2_trunc)

        # 3-dot compare(P1...P2) to collect upstream commits and enforce non-empty upstream evolution.
        ep_12 = f"projects/{enc}/repository/compare?from={_encode_ref(p1_sha)}&to={_encode_ref(p2_sha)}"
        try:
            cmp_12 = client.get_json(ep_12)
        except ForgeNotFoundError:
            return _SyncVerifyOutcome(ok=False, reason=f"GitLab compare({p1_sha[:12]}...{p2_sha[:12]}) 404")
        except ForgeError as exc:
            return _SyncVerifyOutcome(ok=False, unavailable_error=f"GitLab compare({p1_sha[:8]}...{p2_sha[:8]}) 失败：{exc}")
        if not isinstance(cmp_12, Mapping):
            return _SyncVerifyOutcome(ok=False, reason="GitLab compare(P1...P2) 返回非法载荷")

        def _fetch_sync_merge_base() -> tuple[str, _SyncVerifyOutcome | None]:
            mb_ep = f"projects/{enc}/repository/merge_base?refs[]={_encode_ref(p1_sha)}&refs[]={_encode_ref(p2_sha)}"
            try:
                mb_obj = client.get_json(mb_ep)
            except ForgeNotFoundError:
                return "", _SyncVerifyOutcome(ok=False, reason=f"GitLab merge_base({p1_sha[:12]}, {p2_sha[:12]}) 未找到共同祖先")
            except ForgeError as exc:
                return "", _SyncVerifyOutcome(ok=False, unavailable_error=f"GitLab merge_base 查询失败：{exc}")
            mb_val = _clean_sha(mb_obj.get("id") or mb_obj.get("sha")) if isinstance(mb_obj, Mapping) else ""
            if not _is_full_sha40(mb_val):
                return "", _SyncVerifyOutcome(ok=False, reason=f"GitLab merge_base 返回无效 40 位提交号：{mb_val!r}")
            return mb_val, None

        b_sha = ""
        if _gitlab_compare_should_fallback_timeout(cmp_12):
            b_sha, mb_fail = _fetch_sync_merge_base()
            if mb_fail is not None:
                return mb_fail
            graph_res = _gitlab_list_commits_between_via_graph(
                client,
                enc,
                b_sha,
                p2_sha,
                max_pages=max_pages,
                max_commits=GITLAB_COMPARE_MAX_COMMITS,
                cache=compare_cache,
            )
            if not graph_res.ok:
                if graph_res.truncated:
                    return _SyncVerifyOutcome(
                        ok=False,
                        reason=graph_res.error or f"GitLab compare({p1_sha[:12]}...{p2_sha[:12]}) 纯提交图回退截断",
                        truncated=True,
                    )
                return _SyncVerifyOutcome(
                    ok=False,
                    unavailable_error=graph_res.error or f"GitLab compare({p1_sha[:8]}...{p2_sha[:8]}) 纯提交图回退失败",
                )
            if not graph_res.is_ancestor:
                return _SyncVerifyOutcome(
                    ok=False,
                    reason=f"GitLab merge_base {b_sha[:12]} 非第二父 {p2_sha[:12]} 祖先（图校验不一致）",
                )
            upstream_shas = [
                s.lower()
                for item in graph_res.commits
                if (s := _clean_sha(item.get("id") or item.get("sha"))) and _is_full_sha40(s)
            ]
        else:
            if _gitlab_compare_is_truncated(cmp_12, max_commits=GITLAB_COMPARE_MAX_COMMITS):
                return _SyncVerifyOutcome(ok=False, reason=f"GitLab compare({p1_sha[:12]}...{p2_sha[:12]}) 截断、溢出或超时", truncated=True)
            if not isinstance(cmp_12.get("commits"), list):
                return _SyncVerifyOutcome(ok=False, reason="GitLab compare(P1...P2) 返回非法载荷")
            upstream_shas = [
                s.lower()
                for item in cmp_12["commits"]
                if isinstance(item, Mapping) and (s := _clean_sha(item.get("id") or item.get("sha"))) and _is_full_sha40(s)
            ]
            if len(upstream_shas) != len(cmp_12["commits"]):
                return _SyncVerifyOutcome(ok=False, reason=f"GitLab compare({p1_sha[:12]}...{p2_sha[:12]}) 包含无效提交条目")
        if not upstream_shas:
            return _SyncVerifyOutcome(ok=False, reason=f"同步合并提交 {h_sha[:12]} 无上游演进提交（空转合并拒绝）")

        # Lock unique 40-char B via repository/merge_base.
        if not b_sha:
            b_sha, mb_fail = _fetch_sync_merge_base()
            if mb_fail is not None:
                return mb_fail

        d1_sum, d1_trunc, d1_rej, d1_unavail = _fetch_gl_straight_compare(b_sha, p1_sha)
        if d1_unavail:
            return _SyncVerifyOutcome(ok=False, unavailable_error=d1_unavail)
        if d1_sum is None:
            return _SyncVerifyOutcome(ok=False, reason=d1_rej, truncated=d1_trunc)

        d2_sum, d2_trunc, d2_rej, d2_unavail = _fetch_gl_straight_compare(b_sha, p2_sha)
        if d2_unavail:
            return _SyncVerifyOutcome(ok=False, unavailable_error=d2_unavail)
        if d2_sum is None:
            return _SyncVerifyOutcome(ok=False, reason=d2_rej, truncated=d2_trunc)

        e1_sum, e1_trunc, e1_rej, e1_unavail = _fetch_gl_straight_compare(p1_sha, h_sha)
        if e1_unavail:
            return _SyncVerifyOutcome(ok=False, unavailable_error=e1_unavail)
        if e1_sum is None:
            return _SyncVerifyOutcome(ok=False, reason=e1_rej, truncated=e1_trunc)

        e2_sum, e2_trunc, e2_rej, e2_unavail = _fetch_gl_straight_compare(p2_sha, h_sha)
        if e2_unavail:
            return _SyncVerifyOutcome(ok=False, unavailable_error=e2_unavail)
        if e2_sum is None:
            return _SyncVerifyOutcome(ok=False, reason=e2_rej, truncated=e2_trunc)

        conflict_err = _has_rename_or_prefix_conflict(d1_sum.changed, d1_sum.renames, d2_sum.changed, d2_sum.renames)
        if conflict_err is not None:
            return _SyncVerifyOutcome(ok=False, reason=f"同步合并提交 {h_sha[:12]} {conflict_err}")

        non_inter_err = _verify_non_intersection_paths(d1_sum.changed, d2_sum.changed, e1_sum.changed, e2_sum.changed)
        if non_inter_err is not None:
            return _SyncVerifyOutcome(ok=False, reason=f"同步合并提交 {h_sha[:12]} {non_inter_err}")

        inter = sorted(d1_sum.changed & d2_sum.changed)
        if len(inter) > INTERSECTION_MAX_FILES:
            return _SyncVerifyOutcome(ok=False, reason=f"双边交集文件数 {len(inter)} 超出上限 {INTERSECTION_MAX_FILES}（fail-closed）")

        for path in inter:
            d1_ent = d1_sum.entries.get(path) or {}
            d2_ent = d2_sum.entries.get(path) or {}
            e1_ent = e1_sum.entries.get(path)
            e2_ent = e2_sum.entries.get(path)

            mode_b = _normalize_git_mode(d1_ent.get("a_mode") or d2_ent.get("a_mode"))
            mode_p1 = _normalize_git_mode(d1_ent.get("b_mode"))
            mode_p2 = _normalize_git_mode(d2_ent.get("b_mode"))
            mode_h = _normalize_git_mode(e1_ent.get("b_mode")) if isinstance(e1_ent, Mapping) else mode_p1
            mode_h_from_p2 = _normalize_git_mode(e2_ent.get("b_mode")) if isinstance(e2_ent, Mapping) else mode_p2
            if mode_h and mode_h_from_p2 and mode_h != mode_h_from_p2:
                return _SyncVerifyOutcome(ok=False, reason=f"交集路径 {path} 在 GitLab 双向 diff 中 H 权限模式不一致")
            if not mode_h:
                mode_h = mode_h_from_p2

            four_specs = ((b_sha, mode_b), (p1_sha, mode_p1), (p2_sha, mode_p2), (h_sha, mode_h))
            hydrated_four: list[_TreeFileEntry] = []
            for c_sha, diff_mode in four_specs:
                if diff_mode == "0":
                    ex, _, _, _, f_unavail = _fetch_gl_file(c_sha, path)
                    if f_unavail:
                        return _SyncVerifyOutcome(ok=False, unavailable_error=f_unavail)
                    if ex:
                        return _SyncVerifyOutcome(ok=False, reason=f"交集路径 {path}@{c_sha[:12]} diff 标记删除但文件仍存在")
                    hydrated_four.append(_TreeFileEntry(exists=False))
                    continue
                if diff_mode and diff_mode not in _REGULAR_FILE_MODES:
                    # Non-regular mode (symlink 120000 / submodule 160000 / tree): fail-closed on non-blob.
                    hydrated_four.append(
                        _TreeFileEntry(exists=True, mode=diff_mode, entry_type=_entry_type_from_mode(diff_mode), blob_sha="")
                    )
                    continue
                ex, f_bytes, b_sha_val, exec_flag, f_unavail = _fetch_gl_file(c_sha, path)
                if f_unavail:
                    return _SyncVerifyOutcome(ok=False, unavailable_error=f_unavail)
                if not ex:
                    hydrated_four.append(_TreeFileEntry(exists=False))
                    continue
                eff_mode = diff_mode or ("100755" if exec_flag is True else "100644")
                if exec_flag is not None and eff_mode in _REGULAR_FILE_MODES:
                    expected_exec = eff_mode == "100755"
                    if exec_flag != expected_exec:
                        return _SyncVerifyOutcome(ok=False, reason=f"交集路径 {path}@{c_sha[:12]} execute_filemode 与 diff mode 不符")
                hydrated_four.append(
                    _TreeFileEntry(exists=True, mode=eff_mode, entry_type="blob", blob_sha=b_sha_val, content=f_bytes)
                )

            # Submodule/symlink in intersection without verifiable blob_sha: fail-closed.
            if any(ent.exists and (ent.entry_type != "blob" or not ent.blob_sha) for ent in hydrated_four):
                return _SyncVerifyOutcome(ok=False, reason=f"交集路径 {path} 包含非普通文件 blob（符号链接或子模块冲突拒绝）")

            if _entries_equal(hydrated_four[1], hydrated_four[2]):
                if not _entries_equal(hydrated_four[3], hydrated_four[1]):
                    return _SyncVerifyOutcome(ok=False, reason=f"交集路径 {path} 双边一致但 H 条目不匹配（疑似恶魔合并）")
                continue

            attrs_by_snapshot: list[dict[str, bytes]] = []
            for c_sha in (b_sha, p1_sha, p2_sha, h_sha):
                snap_attrs: dict[str, bytes] = {}
                for attr_p in _gitattributes_paths_for(path):
                    ex, a_bytes, _, _, a_unavail = _fetch_gl_file(c_sha, attr_p)
                    if a_unavail:
                        return _SyncVerifyOutcome(ok=False, unavailable_error=a_unavail)
                    if ex and a_bytes is not None:
                        snap_attrs[attr_p] = a_bytes
                attrs_by_snapshot.append(snap_attrs)

            inter_err = _verify_intersection_entries(
                path,
                hydrated_four[0],
                hydrated_four[1],
                hydrated_four[2],
                hydrated_four[3],
                attrs_by_snapshot,
            )
            if inter_err is not None:
                return _SyncVerifyOutcome(ok=False, reason=f"同步合并提交 {h_sha[:12]} {inter_err}")

        return _SyncVerifyOutcome(ok=True, upstream_shas_lower=frozenset(upstream_shas))

    verified_first_parent_bases: set[str] = {clean_anchor.lower()} | set(pr_verified_lower)
    sync_merge_verified_set: set[str] = set()
    sync_merges: dict[str, dict[str, str]] = {}
    sync_upstream_exempted: set[str] = set()
    rejection_reasons: dict[str, str] = {}
    attempted_candidates: set[str] = set()
    sync_truncated = False

    while True:
        progressed = False
        for sha in compare_shas:
            sha_low = sha.lower()
            if sha_low in pr_verified_lower or sha_low in sync_merge_verified_set or sha_low in attempted_candidates:
                continue
            parents = parents_by_sha.get(sha_low)
            if not parents or len(parents) != 2:
                continue
            p1, p2 = parents[0], parents[1]
            if p1.lower() not in verified_first_parent_bases:
                continue
            attempted_candidates.add(sha_low)
            outcome = _verify_gl_sync_merge(sha, p1, p2)
            if outcome.unavailable_error:
                return [], sync_truncated, sync_merges, default_branch, outcome.unavailable_error
            if outcome.truncated:
                sync_truncated = True
            if outcome.ok:
                sync_merge_verified_set.add(sha_low)
                verified_first_parent_bases.add(sha_low)
                sync_merges[sha_low] = {"first_parent": p1.lower(), "second_parent": p2.lower()}
                sync_upstream_exempted.update(outcome.upstream_shas_lower)
                progressed = True
            else:
                rejection_reasons[sha_low] = outcome.reason
        if not progressed:
            break

    # Controlled conflict-fix MR upstream-ancestor exemption (symmetric with GitHub).
    for sha in compare_shas:
        sha_low = sha.lower()
        if sha_low in pr_verified_lower or sha_low in sync_merge_verified_set or sha_low in sync_upstream_exempted:
            continue
        witness_v = fix_pr_witnesses.get(sha_low)
        if not witness_v:
            continue
        ok_up, up_trunc, up_rej, up_unavail = _verify_upstream(witness_v, sha)
        if up_unavail:
            return [], sync_truncated, sync_merges, default_branch, up_unavail
        if up_trunc:
            sync_truncated = True
        if ok_up:
            sync_upstream_exempted.add(sha_low)
        elif up_rej:
            rejection_reasons.setdefault(sha_low, up_rej)

    remaining_unlinked: list[dict[str, Any]] = []
    unlinked_low_set: set[str] = set()
    for sha in compare_shas:
        sha_low = sha.lower()
        if sha_low in pr_verified_lower or sha_low in sync_merge_verified_set or sha_low in sync_upstream_exempted:
            continue
        unlinked_low_set.add(sha_low)
        reason = rejection_reasons.get(sha_low) or (
            f"基线提交 {sha[:12]} 未关联任何已合入 {baseline_branch} 的同仓 MR（疑似私推）"
        )
        remaining_unlinked.append({"sha": sha, "reason": reason})

    if compare_shas:
        tip_low = effective_tip_sha.lower() if _is_full_sha40(effective_tip_sha) else ""
        if not tip_low or tip_low not in (pr_verified_lower | sync_merge_verified_set):
            if not tip_low or tip_low not in unlinked_low_set:
                remaining_unlinked.append(
                    {
                        "sha": effective_tip_sha or compare_shas[-1],
                        "reason": f"基线比较终点 {(effective_tip_sha or compare_shas[-1])[:12]} 不属于已验真基线 MR 提交或正向同步合并提交",
                    }
                )

    return remaining_unlinked, sync_truncated, sync_merges, default_branch, ""


def _fake_ancestors_set(ancestry_map: Mapping[str, Any], start: str) -> set[str]:
    norm_map = {str(k).lower(): v for k, v in ancestry_map.items()}
    visited: set[str] = set()
    stack: list[str] = [start.lower()]
    while stack and len(visited) < 512:
        cur = stack.pop()
        if cur in visited:
            continue
        visited.add(cur)
        parents = norm_map.get(cur)
        if isinstance(parents, (list, tuple)):
            for p in parents:
                ps = _clean_sha(p).lower()
                if ps and ps not in visited:
                    stack.append(ps)
    return visited


def _fake_unique_merge_base(ancestry_map: Mapping[str, Any], p1: str, p2: str) -> str | None:
    anc1 = _fake_ancestors_set(ancestry_map, p1)
    anc2 = _fake_ancestors_set(ancestry_map, p2)
    common = anc1 & anc2
    if not common:
        return None
    strict_anc_of_common: set[str] = set()
    for c in common:
        strict_anc_of_common.update(_fake_ancestors_set(ancestry_map, c) - {c})
    lcas = [c for c in common if c not in strict_anc_of_common]
    if len(lcas) != 1 or not _is_full_sha40(lcas[0]):
        return None
    return lcas[0]


def inspect_remote_default_ancestor(
    client: CliHttpClient, repo: str, head_sha: str, base_branch: str, *, gitlab: bool,
    upstream_branches: Sequence[str] | None = None, accepted_branches: Sequence[str] | None = None,
) -> dict[str, Any]:
    enc_gl_repo = _encode_gitlab_project(repo) if gitlab else ""
    project = f"projects/{enc_gl_repo}" if gitlab else f"repos/{repo}"
    unknown = {"status": "inconclusive", "ancestor_sha": ""}
    gl_cache = _ProbeCompareCache() if gitlab else None

    def read(endpoint: str) -> Mapping[str, Any]:
        value = client.get_json(endpoint)
        if not isinstance(value, Mapping):
            raise ValueError("invalid topology response")
        return value

    def github_compare(ref: str, sha: str) -> Mapping[str, Any]:
        result = read(f"{project}/compare/{_encode_ref(ref)}...{sha}")
        status = result.get("status")
        ahead = result.get("ahead_by")
        commits = result.get("commits")
        if (result.get("truncated") or result.get("overflow")
                or status not in {"ahead", "behind", "diverged", "identical"}
                or type(ahead) is not int or ahead < 0 or result.get("total_commits") != ahead
                or (status in {"behind", "identical"}) != (ahead == 0)
                or not isinstance(commits, list) or len(commits) != min(ahead, GITHUB_COMPARE_MAX_COMMITS)):
            raise ValueError("inconsistent comparison")
        return result

    def in_base(sha: str, branch: str = base_branch) -> bool:
        if not gitlab:
            return github_compare(branch, sha)["ahead_by"] == 0
        result = read(f"{project}/repository/compare?from={_encode_ref(branch)}&to={sha}")
        if _gitlab_compare_should_fallback_timeout(result):
            is_anc, valid = _gitlab_is_ancestor_via_merge_base(client, enc_gl_repo, sha, branch, cache=gl_cache)
            if not valid:
                raise ValueError("incomplete comparison")
            return is_anc
        commits = result.get("commits")
        if _gitlab_compare_is_truncated(result) or not isinstance(commits, list):
            raise ValueError("incomplete comparison")
        if commits:
            if not all(isinstance(c, Mapping) and is_full_commit_sha(c.get("id")) for c in commits):
                raise ValueError("invalid commit list")
            return False
        if read(f"{project}/repository/commits/{sha}").get("id") != sha:
            raise ValueError("unknown commit")
        return True

    def distinct_release(branch: str, branches: Sequence[str]) -> bool:
        return len(branches) == 2 and branch == branches[0] and branch != branches[1]

    def branch_tip(branch: str) -> str | None:
        path = "repository/branches" if gitlab else "branches"
        return read_branch_head(client, f"{project}/{path}/{_encode_ref(branch)}", "id" if gitlab else "sha")

    def accepted(sha: str) -> bool:
        if in_base(sha):
            return True
        uncertain = False
        branches = accepted_branches or ()
        for branch in reversed(branches):
            try:
                optional = distinct_release(branch, branches)
                ref = branch_tip(branch) if gitlab or optional else branch
                if ref is None:
                    if not optional:
                        uncertain = True
                    continue
                if in_base(sha, ref if gitlab else branch):
                    return True
            except (ForgeError, ValueError, TypeError, OSError):
                uncertain = True
        if uncertain:
            raise ValueError("incomplete upstream evidence")
        return False

    if not is_full_commit_sha(head_sha) or not is_valid_git_branch_name(base_branch):
        return unknown
    try:
        validate_repo_slug("gitlab" if gitlab else "github", repo)
        if in_base(head_sha):
            return {"status": "absent", "ancestor_sha": "", "head_in_base": True}
        sources = upstream_branches or (read(project).get("default_branch"),)
        for source in dict.fromkeys(sources):
            if not is_valid_git_branch_name(source):
                return unknown
            if distinct_release(source, sources) and branch_tip(source) is None:
                continue
            if gitlab:
                mb = read(f"{project}/repository/merge_base?refs[]={_encode_ref(source)}&refs[]={head_sha}")
                ancestor = mb.get("id")
            else:
                mb = github_compare(source, head_sha).get("merge_base_commit")
                ancestor = mb.get("sha") if isinstance(mb, Mapping) else None
            if not is_full_commit_sha(ancestor):
                return unknown
            if not accepted(ancestor):
                return {"status": "confirmed", "ancestor_sha": ancestor}
        return {"status": "absent", "ancestor_sha": ""}
    except (ForgeError, ValueError, TypeError, OSError):
        return unknown


def inspect_fake_default_ancestor(
    project: Mapping[str, Any], head_sha: str, base_branch: str, *,
    upstream_branches: Sequence[str] | None = None, accepted_branches: Sequence[str] | None = None,
) -> dict[str, Any]:
    graph = project.get("ancestry") or {}
    heads = project.get("branch_heads") or {}
    absent = {"status": "absent", "ancestor_sha": ""}
    unknown = {"status": "inconclusive", "ancestor_sha": ""}
    if not graph and not upstream_branches:
        return absent
    base = heads.get(base_branch)
    if base and head_sha in _fake_ancestors_set(graph, base):
        return {**absent, "head_in_base": True}
    if head_sha not in graph and not upstream_branches:
        return absent
    mainline = project.get("mainline") or {}
    default_name = mainline.get("default_branch") or project.get("default_branch")
    default = mainline.get("default_branch_head") or project.get("default_branch_head") or heads.get(default_name)
    sources = [heads.get(ref) for ref in upstream_branches] if upstream_branches else [default]
    accepted = [base, *(heads.get(ref) for ref in accepted_branches or ())]
    if len(sources) > 1 and sources[0] is None:
        sources = sources[1:]
    for source in sources:
        common = _fake_unique_merge_base(graph, head_sha, source) if source else None
        if not common or not base:
            return unknown
        if not any(tip and common in _fake_ancestors_set(graph, tip) for tip in accepted):
            return {"status": "confirmed", "ancestor_sha": common}
    return absent


def _normalize_fake_tree(raw_tree: Mapping[str, Any]) -> dict[str, _TreeFileEntry] | None:
    out: dict[str, _TreeFileEntry] = {}
    for raw_path, val in raw_tree.items():
        path = _normalize_repo_path(raw_path)
        if not path or not _is_safe_rel_repo_path(path):
            return None
        if isinstance(val, str):
            raw_b = val.encode("utf-8")
            out[path] = _TreeFileEntry(exists=True, mode="100644", entry_type="blob", blob_sha=_git_blob_sha1(raw_b), content=raw_b)
        elif isinstance(val, (bytes, bytearray)):
            raw_b = bytes(val)
            out[path] = _TreeFileEntry(exists=True, mode="100644", entry_type="blob", blob_sha=_git_blob_sha1(raw_b), content=raw_b)
        elif isinstance(val, Mapping):
            if val.get("exists") is False:
                continue
            mode = _normalize_git_mode(val.get("mode") or "100644")
            etype = str(val.get("type") or _entry_type_from_mode(mode) or "blob").strip().lower()
            raw_c = val.get("content")
            if isinstance(raw_c, str):
                c_bytes: bytes | None = raw_c.encode("utf-8")
            elif isinstance(raw_c, (bytes, bytearray)):
                c_bytes = bytes(raw_c)
            else:
                c_bytes = None
            bsha = _clean_sha(val.get("sha") or val.get("blob_sha")).lower()
            if not bsha and c_bytes is not None and etype == "blob":
                bsha = _git_blob_sha1(c_bytes)
            if not _is_full_sha40(bsha):
                return None
            out[path] = _TreeFileEntry(exists=True, mode=mode, entry_type=etype, blob_sha=bsha, content=c_bytes)
        else:
            return None
    return out


def _resolve_fake_forward_sync(
    repo_obj: Mapping[str, Any],
    bl_entry: Mapping[str, Any],
    baseline_branch: str,
    *,
    clean_anchor: str,
    clean_target: str,
    compare_shas: Sequence[str],
    raw_commits: Sequence[Any],
    pr_verified_lower: set[str],
    base_branch: str | None = None, release_branch: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]], str]:
    """Symmetric FakeForge forward-sync verifier using identical parent-chain, default-ancestry, rename, .gitattributes & 3-way merge rules."""
    ml_cfg = repo_obj.get("mainline") if isinstance(repo_obj.get("mainline"), Mapping) else {}
    platform_default = str((ml_cfg or {}).get("default_branch") or repo_obj.get("default_branch") or "main").strip() or "main"
    default_branch = release_branch if release_branch is not None else platform_default

    ancestry_map: dict[str, list[str]] = {}
    for src_map in (repo_obj.get("ancestry"), (ml_cfg or {}).get("ancestry"), bl_entry.get("commit_parents")):
        if isinstance(src_map, Mapping):
            for k, v in src_map.items():
                if isinstance(v, (list, tuple)):
                    ancestry_map[str(k).lower()] = [_clean_sha(p) for p in v if _clean_sha(p)]
    for item in raw_commits:
        if isinstance(item, Mapping):
            sha = _clean_sha(item.get("sha"))
            raw_p = item.get("parents")
            if sha and isinstance(raw_p, (list, tuple)):
                p_clean = [_clean_sha(p.get("sha") if isinstance(p, Mapping) else p) for p in raw_p]
                if all(_is_full_sha40(x) for x in p_clean):
                    ancestry_map[sha.lower()] = p_clean

    branch_heads = repo_obj.get("branch_heads") if isinstance(repo_obj.get("branch_heads"), Mapping) else {}
    eff_tip_pre = (
        clean_target
        or _clean_sha(bl_entry.get("deleted_tip") or bl_entry.get("tip") or bl_entry.get("head") or branch_heads.get(baseline_branch))
        or (compare_shas[-1] if compare_shas else "")
    )
    unlinked_shas = [s for s in compare_shas if s.lower() not in pr_verified_lower]
    has_two_parent = any(len(ancestry_map.get(s.lower()) or ()) == 2 for s in unlinked_shas)
    fix_pr_witnesses: dict[str, str] = {}
    if pr_verified_lower and ancestry_map:
        unlinked_low_lookup = {s.lower() for s in unlinked_shas}
        for v_low in sorted(pr_verified_lower):
            anc_v = _fake_ancestors_set(ancestry_map, v_low) - {v_low}
            for u_low in sorted(anc_v & unlinked_low_lookup):
                fix_pr_witnesses.setdefault(u_low, v_low)
    if (not has_two_parent and not fix_pr_witnesses) or not _is_full_sha40(clean_anchor):
        return (
            [{"sha": s, "reason": f"基线提交 {s[:12]} 未关联已合入 {baseline_branch} 的 PR（疑似私推）"} for s in unlinked_shas],
            {},
            "",
        )
    if not _is_full_sha40(eff_tip_pre) or not _fake_ancestry_contains(ancestry_map, eff_tip_pre, clean_anchor):
        return (
            [
                {
                    "sha": clean_anchor,
                    "reason": f"模拟账本基线 {baseline_branch} 无法从 {(eff_tip_pre or '?')[:12]} 回溯到不可变锚点 {clean_anchor[:12]}",
                }
            ]
            + [{"sha": s, "reason": f"基线提交 {s[:12]} 未关联已合入 {baseline_branch} 的 PR（疑似私推）"} for s in unlinked_shas],
            {},
            "",
        )
    default_head = _clean_sha(
        (ml_cfg or {}).get("default_branch_head")
        or repo_obj.get("default_branch_head")
        or branch_heads.get(default_branch)
    )
    default_commits = {
        _clean_sha(x).lower()
        for x in (
            list(repo_obj.get("default_branch_commits") or [])
            + list((ml_cfg or {}).get("default_branch_commits") or [])
        )
        if _clean_sha(x)
    }
    if default_branch != platform_default:
        default_head = _clean_sha(branch_heads.get(default_branch))
        default_commits.clear()
    if default_head:
        default_commits.add(default_head.lower())
    extra_sets: dict[str, set[str]] = {default_branch: set(default_commits)}
    if default_head:
        extra_sets[default_head] = set(default_commits)

    def _fake_on_default(sha: str) -> bool:
        return (
            _fake_ancestry_contains(ancestry_map, default_branch, sha, extra_sets=extra_sets)
            or (bool(default_head) and _fake_ancestry_contains(ancestry_map, default_head, sha, extra_sets=extra_sets))
        )

    raw_trees_map: dict[str, Mapping[str, Any]] = {}
    for src_t in (repo_obj.get("trees"), bl_entry.get("trees")):
        if isinstance(src_t, Mapping):
            for k, v in src_t.items():
                if isinstance(v, Mapping):
                    raw_trees_map[str(k).lower()] = v

    raw_renames_map: dict[str, list[tuple[str, str]]] = {}
    for src_r in (repo_obj.get("renames"), bl_entry.get("renames")):
        if isinstance(src_r, Mapping):
            for k, v in src_r.items():
                if isinstance(k, str) and isinstance(v, Sequence) and not isinstance(v, (str, bytes)):
                    pairs = [
                        (_normalize_repo_path(pair[0]), _normalize_repo_path(pair[1]))
                        for pair in v
                        if isinstance(pair, (list, tuple)) and len(pair) == 2
                    ]
                    raw_renames_map[k.lower()] = pairs

    all_extra_prs = [
        p for p in (list((ml_cfg or {}).get("prs") or []) + list(repo_obj.get("extra_prs") or []))
        if isinstance(p, Mapping)
        and p.get("state") == "merged"
        and p.get("merged") is True
        and p.get("is_fork") is not True
        and p.get("same_repo") is not False
    ]

    def _verify_fake_p2_on_default(h_sha: str, p2_sha: str) -> tuple[bool, str]:
        if base_branch and base_branch != default_branch and (base_tip := branch_heads.get(base_branch)):
            upstream = _fake_ancestors_set(ancestry_map, base_tip)
            if p2_sha.lower() in upstream and h_sha.lower() not in upstream:
                return True, ""
        if not _fake_on_default(h_sha):
            if _fake_on_default(p2_sha):
                return True, ""
            return False, f"同步合并提交 {h_sha[:12]} 的第二父 {p2_sha[:12]} 非默认分支 {default_branch} 祖先"

        for pr in all_extra_prs:
            if str(pr.get("head_branch") or "") != baseline_branch or str(pr.get("base_branch") or "") != default_branch:
                continue
            l_main = _clean_sha(pr.get("merge_commit_sha") or pr.get("landed_sha"))
            pr_head = _clean_sha(pr.get("head"))
            l_parents = ancestry_map.get(l_main.lower()) if _is_full_sha40(l_main) else None
            if not l_parents or len(l_parents) != 2:
                continue
            m_prev, second_p = l_parents[0], l_parents[1]
            if _is_full_sha40(pr_head) and second_p.lower() != pr_head.lower():
                continue
            if not _fake_on_default(l_main):
                continue
            if not _fake_ancestry_contains(ancestry_map, second_p, h_sha):
                continue
            if not _fake_ancestry_contains(ancestry_map, m_prev, h_sha):
                if _fake_ancestry_contains(ancestry_map, m_prev, p2_sha):
                    return True, ""
                return False, f"主干合入后自引用防护拦截：第二父 {p2_sha[:12]} 非主干合入前基点 {m_prev[:12]} 祖先"

        if p2_sha.lower() == clean_anchor.lower():
            return True, ""
        for pr in all_extra_prs:
            if str(pr.get("base_branch") or "") != default_branch or str(pr.get("head_branch") or "") == baseline_branch:
                continue
            for fld in ("head", "merge_commit_sha", "squash_commit_sha", "landed_sha"):
                if _clean_sha(pr.get(fld)).lower() == p2_sha.lower():
                    return True, ""
        return False, f"主干合入后自引用防护拦截：第二父 {p2_sha[:12]} 未关联非本基线已合主干 PR"

    def _verify_fake_sync_merge(h_sha: str, p1_sha: str, p2_sha: str) -> _SyncVerifyOutcome:
        if p1_sha.lower() == p2_sha.lower() or h_sha.lower() in {p1_sha.lower(), p2_sha.lower()}:
            return _SyncVerifyOutcome(ok=False, reason=f"同步合并提交 {h_sha[:12]} 父提交非法")
        p2_ok, p2_reason = _verify_fake_p2_on_default(h_sha, p2_sha)
        if not p2_ok:
            return _SyncVerifyOutcome(ok=False, reason=p2_reason)
        anc_p1 = _fake_ancestors_set(ancestry_map, p1_sha)
        anc_p2 = _fake_ancestors_set(ancestry_map, p2_sha)
        upstream = anc_p2 - anc_p1
        if not upstream:
            return _SyncVerifyOutcome(ok=False, reason=f"同步合并提交 {h_sha[:12]} 无上游演进提交（空转合并拒绝）")
        b_sha = _fake_unique_merge_base(ancestry_map, p1_sha, p2_sha)
        if b_sha is None:
            return _SyncVerifyOutcome(ok=False, reason=f"同步合并提交 {h_sha[:12]} 无法锁定唯一 40 位 merge_base")
        trees_four: list[dict[str, _TreeFileEntry]] = []
        for c_sha in (b_sha, p1_sha, p2_sha, h_sha):
            raw_t = raw_trees_map.get(c_sha.lower())
            if raw_t is None:
                return _SyncVerifyOutcome(ok=False, reason=f"模拟账本缺少提交 {c_sha[:12]} 的 trees 快照（禁止无内容证明放行）")
            norm_t = _normalize_fake_tree(raw_t)
            if norm_t is None:
                return _SyncVerifyOutcome(ok=False, reason=f"模拟账本提交 {c_sha[:12]} 的 trees 快照格式非法")
            trees_four.append(norm_t)
        r1_extra = raw_renames_map.get(f"{b_sha.lower()}..{p1_sha.lower()}", [])
        r2_extra = raw_renames_map.get(f"{b_sha.lower()}..{p2_sha.lower()}", [])
        ok_t, rej_t, _ = _verify_three_way_merge_from_full_trees(
            trees_four[0],
            trees_four[1],
            trees_four[2],
            trees_four[3],
            lambda ent: (ent.content, ""),
            r1_extra=r1_extra,
            r2_extra=r2_extra,
            p1_renames_incomplete=True,
            p2_renames_incomplete=True,
        )
        if not ok_t:
            return _SyncVerifyOutcome(ok=False, reason=f"同步合并提交 {h_sha[:12]} 防恶魔合并校验失败：{rej_t}")
        return _SyncVerifyOutcome(ok=True, upstream_shas_lower=frozenset(upstream))

    verified_first_parent_bases: set[str] = {clean_anchor.lower()} | set(pr_verified_lower)
    sync_merge_verified_set: set[str] = set()
    sync_merges: dict[str, dict[str, str]] = {}
    sync_upstream_exempted: set[str] = set()
    rejection_reasons: dict[str, str] = {}
    attempted: set[str] = set()

    while True:
        progressed = False
        for sha in compare_shas:
            sha_low = sha.lower()
            if sha_low in pr_verified_lower or sha_low in sync_merge_verified_set or sha_low in attempted:
                continue
            parents = ancestry_map.get(sha_low)
            if not parents or len(parents) != 2:
                continue
            p1, p2 = parents[0], parents[1]
            if p1.lower() not in verified_first_parent_bases:
                continue
            attempted.add(sha_low)
            outcome = _verify_fake_sync_merge(sha, p1, p2)
            if outcome.ok:
                sync_merge_verified_set.add(sha_low)
                verified_first_parent_bases.add(sha_low)
                sync_merges[sha_low] = {"first_parent": p1.lower(), "second_parent": p2.lower()}
                sync_upstream_exempted.update(outcome.upstream_shas_lower)
                progressed = True
            else:
                rejection_reasons[sha_low] = outcome.reason
        if not progressed:
            break

    for sha in compare_shas:
        sha_low = sha.lower()
        if sha_low in pr_verified_lower or sha_low in sync_merge_verified_set or sha_low in sync_upstream_exempted:
            continue
        witness_v = fix_pr_witnesses.get(sha_low)
        if not witness_v:
            continue
        ok_up, up_rej = _verify_fake_p2_on_default(witness_v, sha)
        if ok_up:
            sync_upstream_exempted.add(sha_low)
        elif up_rej:
            rejection_reasons.setdefault(sha_low, up_rej)

    remaining_unlinked: list[dict[str, Any]] = []
    unlinked_low: set[str] = set()
    for sha in compare_shas:
        sha_low = sha.lower()
        if sha_low in pr_verified_lower or sha_low in sync_merge_verified_set or sha_low in sync_upstream_exempted:
            continue
        unlinked_low.add(sha_low)
        reason = rejection_reasons.get(sha_low) or f"基线提交 {sha[:12]} 未关联已合入 {baseline_branch} 的 PR（疑似私推）"
        remaining_unlinked.append({"sha": sha, "reason": reason})

    eff_tip = (
        clean_target
        or _clean_sha(bl_entry.get("deleted_tip") or bl_entry.get("tip") or bl_entry.get("head") or branch_heads.get(baseline_branch))
        or (compare_shas[-1] if compare_shas else "")
    )
    if compare_shas:
        tip_low = eff_tip.lower() if _is_full_sha40(eff_tip) else ""
        if not tip_low or tip_low not in (pr_verified_lower | sync_merge_verified_set):
            if not tip_low or tip_low not in unlinked_low:
                remaining_unlinked.append(
                    {
                        "sha": eff_tip or compare_shas[-1],
                        "reason": f"基线比较终点 {(eff_tip or compare_shas[-1])[:12]} 不属于已验真基线 PR 提交或正向同步合并提交",
                    }
                )
    return remaining_unlinked, sync_merges, default_branch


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


def _github_known_pr_number(value: Any, repo: str) -> str | None:
    """Normalize a ledger PR identifier to a positive GitHub PR number for ``repo``."""
    text = str(value).strip() if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
    if not text:
        return None
    if "#" in text:
        prefix, number = text.rsplit("#", 1)
        if prefix.strip().lower() != repo.lower():
            return None
        text = number.strip()
    if not text.isascii() or not text.isdigit() or int(text) <= 0:
        return None
    return str(int(text))


def _gitlab_known_mr_iid(value: Any, repo: str) -> str | None:
    """Normalize a ledger MR identifier (`<repo>!<iid>`, `!<iid>`, or `<repo>#!<iid>`) to a positive GitLab MR iid."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or "!" not in text:
        return None
    prefix, iid_str = text.rsplit("!", 1)
    prefix = prefix.strip()
    if prefix:
        if prefix.endswith("#"):
            prefix = prefix[:-1].strip()
        if prefix.lower() != repo.lower():
            return None
    if not iid_str.isascii() or not iid_str.isdigit() or int(iid_str) <= 0:
        return None
    return str(int(iid_str))


def _is_same_gitlab_repo_merged_mr(mr: Mapping[str, Any], baseline_branch: str) -> bool:
    """Require merged same-project non-fork MR targeting ``baseline_branch``."""
    if not isinstance(mr, Mapping):
        return False
    if str(mr.get("state") or "").strip().lower() != "merged":
        return False
    if str(mr.get("target_branch") or "") != baseline_branch:
        return False
    if mr.get("is_fork") is True or mr.get("same_repo") is False:
        return False
    src_pid = mr.get("source_project_id")
    tgt_pid = mr.get("target_project_id")
    if (
        isinstance(src_pid, bool)
        or not isinstance(src_pid, int)
        or src_pid <= 0
        or isinstance(tgt_pid, bool)
        or not isinstance(tgt_pid, int)
        or tgt_pid <= 0
        or src_pid != tgt_pid
    ):
        return False
    proj_id = mr.get("project_id")
    if proj_id is not None and (isinstance(proj_id, bool) or not isinstance(proj_id, int) or proj_id != tgt_pid):
        return False
    return True


def _gitlab_mr_matches_commit_sha(mr: Mapping[str, Any], baseline_branch: str, sha: str) -> bool:
    """Strict fallback matcher: same-project merged MR targeting ``baseline_branch`` with exact 40-hex commit SHA."""
    clean_sha = _clean_sha(sha)
    if not _is_full_sha40(clean_sha) or not _is_same_gitlab_repo_merged_mr(mr, baseline_branch):
        return False
    target_low = clean_sha.lower()
    for field in ("merge_commit_sha", "squash_commit_sha"):
        cand = _clean_sha(mr.get(field))
        if _is_full_sha40(cand) and cand.lower() == target_low:
            return True
    return False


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
    known_merged_prs: Sequence[str] = (),
    max_pages: int = DEFAULT_MAX_PAGES,
    require_anchor: bool = True,
    target_ref: str | None = None,
    base_branch: str | None = None, release_branch: str | None = None,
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
    sync_merges: dict[str, dict[str, str]] = {}
    resolved_default_branch = ""
    compare_cache = _ProbeCompareCache()
    known_pr_numbers = list(dict.fromkeys(
        number for raw in known_merged_prs
        if (number := _github_known_pr_number(raw, repo)) is not None
    ))
    known_pr_cache: dict[str, tuple[str, Mapping[str, Any] | ForgeError | None]] = {}

    def _load_known_prs() -> ForgeError | None:
        pending = [number for number in known_pr_numbers if number not in known_pr_cache]
        if not pending:
            return next((value for kind, value in known_pr_cache.values() if kind == "error" and isinstance(value, ForgeError)), None)

        def _fetch(number: str) -> tuple[str, Mapping[str, Any] | ForgeError | None]:
            try:
                raw = client.get_json(f"repos/{repo}/pulls/{number}")
            except ForgeNotFoundError:
                return "not_found", None
            except ForgeError as exc:
                return "error", exc
            return "ok", raw if isinstance(raw, Mapping) else None

        for number, (kind, value) in zip(pending, run_readonly_bounded(pending, _fetch)):
            known_pr_cache[number] = (kind, value)
        return next((value for kind, value in known_pr_cache.values() if kind == "error" and isinstance(value, ForgeError)), None)

    def _known_pr_matches(sha: str) -> tuple[bool, ForgeError | None]:
        if not known_pr_numbers:
            return False, None
        clean_sha = _clean_sha(sha)
        if not _is_full_sha40(clean_sha):
            return False, None
        if (error := _load_known_prs()) is not None:
            return False, error
        for kind, value in known_pr_cache.values():
            if kind != "ok" or not isinstance(value, Mapping):
                continue
            merge_sha = _clean_sha(value.get("merge_commit_sha"))
            if (
                _is_full_sha40(merge_sha)
                and _is_same_github_repo_pr(value, repo, baseline_branch)
                and merge_sha.lower() == clean_sha.lower()
            ):
                return True, None
        return False, None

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

        anchor_ok = compare_status not in {"diverged", "behind"}
        if not anchor_ok:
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
            matched = any(
                _is_same_github_repo_pr(pr, repo, baseline_branch)
                for pr in payload
                if isinstance(pr, Mapping)
            )
            if not matched:
                matched, fallback_error = _known_pr_matches(sha)
                if fallback_error is not None:
                    return _make_integrity_result(
                        repo=repo,
                        baseline_branch=baseline_branch,
                        anchor_sha=clean_anchor,
                        status="unavailable",
                        truncated=truncated,
                        commits_checked=len(compare_shas),
                        unlinked_commits=unlinked,
                        pr_commits_verified=verified,
                        error=f"GitHub 直查已知 PR 失败（提交 {sha[:8]}）：{fallback_error}",
                    )
            if matched:
                verified.append(sha)
            else:
                unlinked.append({"sha": sha, "reason": f"基线提交 {sha[:12]} 未关联任何已合入 {baseline_branch} 的同仓 PR（疑似私推或跨 fork PR）"})

        if anchor_ok and not truncated and unlinked and _is_full_sha40(clean_anchor):
            pr_verified_lower = {s.lower() for s in verified}
            rem_unlinked, sync_trunc, sync_merges, resolved_default_branch, unavail_err = _resolve_github_forward_sync(
                client,
                repo,
                baseline_branch,
                base_branch=base_branch, release_branch=release_branch,
                clean_anchor=clean_anchor,
                target_ref=target_ref,
                compare_data=compare_data,
                compare_shas=compare_shas,
                pr_verified_lower=pr_verified_lower,
                max_pages=max_pages,
                compare_cache=compare_cache,
            )
            if unavail_err:
                return _make_integrity_result(
                    repo=repo,
                    baseline_branch=baseline_branch,
                    anchor_sha=clean_anchor,
                    status="unavailable",
                    truncated=truncated or sync_trunc,
                    commits_checked=len(compare_shas),
                    unlinked_commits=rem_unlinked,
                    pr_commits_verified=verified,
                    sync_merges=sync_merges,
                    default_branch=resolved_default_branch,
                    error=unavail_err,
                )
            truncated = truncated or sync_trunc
            unlinked = rem_unlinked

    compare_sha_set = set(compare_shas)
    pr_verified_set = set(verified)
    missing_expected: list[str] = []
    landed_cache = compare_cache if target_ref is not None else None
    landed_candidates: list[str] = []
    for raw_landed in expected_landed_commits:
        exp_sha = _clean_sha(raw_landed)
        if not exp_sha or exp_sha in missing_expected:
            continue
        if any(_sha_matches(s, exp_sha) for s in pr_verified_set):
            continue
        if any(_sha_matches(s, exp_sha) for s in compare_sha_set):
            missing_expected.append(exp_sha)
            continue
        landed_candidates.append(exp_sha)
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
                sync_merges=sync_merges,
                default_branch=resolved_default_branch,
                error=f"GitHub 核验实际基线落点 {exp_sha[:8]} 可达性失败（compare 不可用或截断）",
            )
        if not is_anc:
            missing_expected.append(exp_sha)
            continue
        if sync_merges:
            try:
                exp_pulls = client.paginate_list(
                    f"repos/{repo}/commits/{_encode_ref(exp_sha)}/pulls?per_page=100",
                    max_pages=max_pages,
                )
            except ForgeError as exc:
                if _is_pagination_truncation_error(exc):
                    truncated = True
                    missing_expected.append(exp_sha)
                    continue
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
                    sync_merges=sync_merges,
                    default_branch=resolved_default_branch,
                    error=f"GitHub 核验区间外基线落点 {exp_sha[:8]} 关联 PR 失败：{exc}",
                )
            landed_matched = any(
                isinstance(pr, Mapping)
                and _is_same_github_repo_pr(pr, repo, baseline_branch)
                for pr in exp_pulls
            )
            if not landed_matched:
                landed_matched, fallback_error = _known_pr_matches(exp_sha)
                if fallback_error is not None:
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
                        sync_merges=sync_merges,
                        default_branch=resolved_default_branch,
                        error=f"GitHub 直查已知 PR 失败（落点 {exp_sha[:8]}）：{fallback_error}",
                    )
            if not landed_matched:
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
                sync_merges=sync_merges,
                default_branch=resolved_default_branch,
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
        sync_merges=sync_merges,
        default_branch=resolved_default_branch,
    )


def inspect_gitlab_baseline_integrity(
    client: CliHttpClient,
    repo: str,
    baseline_branch: str,
    *,
    anchor_sha: str | None = None,
    expected_commits: Sequence[str] = (),
    expected_landed_commits: Sequence[str] = (),
    known_merged_prs: Sequence[str] = (),
    max_pages: int = DEFAULT_MAX_PAGES,
    require_anchor: bool = True,
    target_ref: str | None = None,
    base_branch: str | None = None, release_branch: str | None = None,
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
    sync_merges: dict[str, dict[str, str]] = {}
    resolved_default_branch = ""
    compare_cache = _ProbeCompareCache()
    known_mr_iids = list(dict.fromkeys(
        iid for raw in known_merged_prs
        if (iid := _gitlab_known_mr_iid(raw, repo)) is not None
    ))
    known_mr_cache: dict[str, tuple[str, Mapping[str, Any] | ForgeError | None]] = {}
    merged_mrs_cache: list[tuple[str, Any]] = []

    def _load_known_mrs() -> ForgeError | None:
        pending = [iid for iid in known_mr_iids if iid not in known_mr_cache]
        if not pending:
            return next((value for kind, value in known_mr_cache.values() if kind == "error" and isinstance(value, ForgeError)), None)

        def _fetch(iid: str) -> tuple[str, Mapping[str, Any] | ForgeError | None]:
            try:
                raw = client.get_json(f"projects/{enc}/merge_requests/{iid}")
            except ForgeNotFoundError:
                return "not_found", None
            except ForgeError as exc:
                return "error", exc
            return "ok", raw if isinstance(raw, Mapping) else None

        for iid, (kind, value) in zip(pending, run_readonly_bounded(pending, _fetch)):
            known_mr_cache[iid] = (kind, value)
        return next((value for kind, value in known_mr_cache.values() if kind == "error" and isinstance(value, ForgeError)), None)

    def _load_merged_mrs() -> tuple[str, Any]:
        if merged_mrs_cache:
            return merged_mrs_cache[0]
        ep = f"projects/{enc}/merge_requests?state=merged&target_branch={_encode_ref(baseline_branch)}&per_page=100"
        try:
            raw_list = client.paginate_list(ep, max_pages=max_pages)
            outcome: tuple[str, Any] = ("ok", [item for item in raw_list if isinstance(item, Mapping)])
        except ForgeNotFoundError:
            outcome = ("ok", [])
        except ForgeError as exc:
            outcome = ("truncated", exc) if _is_pagination_truncation_error(exc) else ("error", exc)
        merged_mrs_cache.append(outcome)
        return outcome

    def _fallback_mr_matches(sha: str) -> tuple[bool, bool, ForgeError | None]:
        clean_sha = _clean_sha(sha)
        if not _is_full_sha40(clean_sha):
            return False, False, None
        if known_mr_iids:
            if (err := _load_known_mrs()) is not None:
                return False, False, err
            for kind, value in known_mr_cache.values():
                if kind == "ok" and isinstance(value, Mapping) and _gitlab_mr_matches_commit_sha(value, baseline_branch, clean_sha):
                    return True, False, None
        list_kind, list_val = _load_merged_mrs()
        if list_kind == "error":
            return False, False, list_val
        if list_kind == "truncated":
            return False, True, None
        for mr in list_val:
            if _gitlab_mr_matches_commit_sha(mr, baseline_branch, clean_sha):
                return True, False, None
        return False, False, None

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
        anchor_ok = True
        reverse_verified_by_fallback = False

        if _gitlab_compare_should_fallback_timeout(compare_data):
            graph_res = _gitlab_list_commits_between_via_graph(
                client,
                enc,
                clean_anchor,
                effective_ref,
                max_pages=max_pages,
                max_commits=GITLAB_COMPARE_MAX_COMMITS,
                cache=compare_cache,
            )
            if not graph_res.ok:
                return _make_integrity_result(
                    repo=repo,
                    baseline_branch=baseline_branch,
                    anchor_sha=clean_anchor,
                    status="unavailable",
                    truncated=graph_res.truncated,
                    error=graph_res.error or f"GitLab compare 超时且纯提交图回退失败（{repo} {baseline_branch}）",
                )
            reverse_verified_by_fallback = True
            if not graph_res.is_ancestor:
                anchor_ok = False
                unlinked.append(
                    {
                        "sha": clean_anchor,
                        "reason": f"GitLab 基线 {baseline_branch} 已回退到不可变锚点 {clean_anchor[:12]} 之前或发生强推分叉（纯提交图回退确认锚点非祖先）",
                    }
                )
            else:
                for item in graph_res.commits:
                    sha = _clean_sha(item.get("id") or item.get("sha"))
                    if sha:
                        compare_shas.append(sha)
                tip_item = graph_res.commits[-1] if graph_res.commits else {"id": graph_res.head_sha}
                compare_data = {
                    "commit": tip_item,
                    "commits": list(graph_res.commits),
                    "compare_same_ref": not graph_res.commits,
                    "compare_timeout": False,
                    "overflow": False,
                    "truncated": False,
                }
        else:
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
            truncated = _gitlab_compare_is_truncated(compare_data, max_commits=GITLAB_COMPARE_MAX_COMMITS)

            for item in raw_commits:
                if isinstance(item, Mapping):
                    sha = _clean_sha(item.get("id") or item.get("sha"))
                    if sha:
                        compare_shas.append(sha)

        # Verify ancestry: anchor_sha MUST still be an ancestor of effective_ref (reverse compare must have 0 commits).
        if not reverse_verified_by_fallback and compare_data.get("compare_same_ref") is not True:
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
            if not isinstance(rev_data, Mapping):
                return _make_integrity_result(
                    repo=repo,
                    baseline_branch=baseline_branch,
                    anchor_sha=clean_anchor,
                    status="unavailable",
                    truncated=truncated,
                    error=f"GitLab 反向祖先校验返回非法载荷（{repo}）",
                )
            if _gitlab_compare_should_fallback_timeout(rev_data):
                rev_is_anc, rev_valid = _gitlab_is_ancestor_via_merge_base(
                    client, enc, clean_anchor, effective_ref, cache=compare_cache
                )
                if not rev_valid:
                    return _make_integrity_result(
                        repo=repo,
                        baseline_branch=baseline_branch,
                        anchor_sha=clean_anchor,
                        status="unavailable",
                        truncated=True,
                        error=f"GitLab 反向祖先校验超时且纯提交图回退失败（{repo} {baseline_branch}）",
                    )
                if not rev_is_anc:
                    anchor_ok = False
                    unlinked.append(
                        {
                            "sha": clean_anchor,
                            "reason": f"GitLab 基线 {baseline_branch} 已回退到不可变锚点 {clean_anchor[:12]} 之前或发生强推分叉（纯提交图回退确认锚点非祖先）",
                        }
                    )
            else:
                if _gitlab_compare_is_truncated(rev_data):
                    return _make_integrity_result(
                        repo=repo,
                        baseline_branch=baseline_branch,
                        anchor_sha=clean_anchor,
                        status="unavailable",
                        truncated=True,
                        error=f"GitLab 反向祖先校验超时、溢出或截断（{repo} {baseline_branch}）",
                    )
                if not isinstance(rev_data.get("commits"), list):
                    return _make_integrity_result(
                        repo=repo,
                        baseline_branch=baseline_branch,
                        anchor_sha=clean_anchor,
                        status="unavailable",
                        truncated=truncated,
                        error=f"GitLab 反向祖先校验返回非法载荷（{repo}）",
                    )
                if rev_data["commits"]:
                    anchor_ok = False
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
                if mr.get("is_fork") is True or mr.get("same_repo") is False:
                    continue
                src_pid = mr.get("source_project_id")
                tgt_pid = mr.get("target_project_id")
                if src_pid is not None and tgt_pid is not None and src_pid != tgt_pid:
                    continue
                matched = True
                break
            if not matched:
                matched, fb_trunc, fb_err = _fallback_mr_matches(sha)
                if fb_err is not None:
                    return _make_integrity_result(
                        repo=repo,
                        baseline_branch=baseline_branch,
                        anchor_sha=clean_anchor,
                        status="unavailable",
                        truncated=truncated,
                        commits_checked=len(compare_shas),
                        unlinked_commits=unlinked,
                        pr_commits_verified=verified,
                        error=f"GitLab 兜底反查已合 MR 失败（提交 {sha[:8]}）：{fb_err}",
                    )
                if fb_trunc:
                    truncated = True
                    unlinked.append({"sha": sha, "reason": f"GitLab 已合 MR 列表兜底反查分页截断（提交 {sha[:12]}）"})
                    continue
            if matched:
                verified.append(sha)
            else:
                unlinked.append({"sha": sha, "reason": f"基线提交 {sha[:12]} 未关联任何已合入 {baseline_branch} 的同仓 MR（疑似私推）"})

        if anchor_ok and not truncated and unlinked and _is_full_sha40(clean_anchor):
            pr_verified_lower = {s.lower() for s in verified}
            rem_unlinked, sync_trunc, sync_merges, resolved_default_branch, unavail_err = _resolve_gitlab_forward_sync(
                client,
                enc,
                repo,
                baseline_branch,
                base_branch=base_branch, release_branch=release_branch,
                clean_anchor=clean_anchor,
                target_ref=target_ref,
                compare_data=compare_data,
                compare_shas=compare_shas,
                pr_verified_lower=pr_verified_lower,
                max_pages=max_pages,
                compare_cache=compare_cache,
            )
            if unavail_err:
                return _make_integrity_result(
                    repo=repo,
                    baseline_branch=baseline_branch,
                    anchor_sha=clean_anchor,
                    status="unavailable",
                    truncated=truncated or sync_trunc,
                    commits_checked=len(compare_shas),
                    unlinked_commits=rem_unlinked,
                    pr_commits_verified=verified,
                    sync_merges=sync_merges,
                    default_branch=resolved_default_branch,
                    error=unavail_err,
                )
            truncated = truncated or sync_trunc
            unlinked = rem_unlinked

    compare_sha_set = set(compare_shas)
    pr_verified_set = set(verified)
    missing_expected: list[str] = []
    landed_cache = compare_cache if target_ref is not None else None
    landed_candidates: list[str] = []
    for raw_landed in expected_landed_commits:
        exp_sha = _clean_sha(raw_landed)
        if not exp_sha or exp_sha in missing_expected:
            continue
        if any(_sha_matches(s, exp_sha) for s in pr_verified_set):
            continue
        if any(_sha_matches(s, exp_sha) for s in compare_sha_set):
            missing_expected.append(exp_sha)
            continue
        landed_candidates.append(exp_sha)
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
                sync_merges=sync_merges,
                default_branch=resolved_default_branch,
                error=f"GitLab 核验实际基线落点 {exp_sha[:8]} 可达性失败（compare 超时/截断或不可用）",
            )
        if not is_anc:
            missing_expected.append(exp_sha)
            continue
        if sync_merges:
            try:
                exp_mrs = client.paginate_list(
                    f"projects/{enc}/repository/commits/{_encode_ref(exp_sha)}/merge_requests?per_page=100",
                    max_pages=max_pages,
                )
            except ForgeError as exc:
                if _is_pagination_truncation_error(exc):
                    truncated = True
                    missing_expected.append(exp_sha)
                    continue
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
                    sync_merges=sync_merges,
                    default_branch=resolved_default_branch,
                    error=f"GitLab 核验区间外基线落点 {exp_sha[:8]} 关联 MR 失败：{exc}",
                )
            exp_matched = any(_is_same_gitlab_repo_merged_mr(mr, baseline_branch) for mr in exp_mrs)
            if not exp_matched:
                exp_matched, fb_trunc, fb_err = _fallback_mr_matches(exp_sha)
                if fb_err is not None:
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
                        sync_merges=sync_merges,
                        default_branch=resolved_default_branch,
                        error=f"GitLab 兜底反查已合 MR 失败（落点 {exp_sha[:8]}）：{fb_err}",
                    )
                if fb_trunc:
                    truncated = True
            if not exp_matched:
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
        if _is_full_sha40(exp_sha):
            status, err = _gitlab_verify_commit_exact(client, enc, exp_sha, cache=compare_cache)
            return ("ok" if status == "exists" else status), err
        try:
            c_obj = client.get_json(f"projects/{enc}/repository/commits/{_encode_ref(exp_sha)}")
            actual_sha = _clean_sha(c_obj.get("id") or c_obj.get("sha")) if isinstance(c_obj, Mapping) else ""
            return ("ok" if _sha_matches(actual_sha, exp_sha) else "missing"), None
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
                sync_merges=sync_merges,
                default_branch=resolved_default_branch,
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
        sync_merges=sync_merges,
        default_branch=resolved_default_branch,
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
    base_branch: str | None = None, release_branch: str | None = None,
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

    def _is_same_repo_pr(pr: Mapping[str, Any], *, fallback_repo: str) -> bool:
        pid_repo = extract_pr_repo(str(pr.get("pr") or "").strip())
        pr_repo = str(pr.get("repo") or pid_repo or fallback_repo or "").strip()
        return (
            (not pr_repo or pr_repo == repo)
            and (not pid_repo or pid_repo == repo)
            and pr.get("is_fork") is not True
            and pr.get("same_repo") is not False
        )

    def _is_valid_same_repo_merged_pr(pr: Mapping[str, Any], *, fallback_repo: str) -> bool:
        if not _is_same_repo_pr(pr, fallback_repo=fallback_repo):
            return False
        if pr.get("state") != "merged" or pr.get("merged") is not True:
            return False
        pr_base = str(pr.get("base_branch") or "").strip()
        return not pr_base or pr_base == baseline_branch

    def _contradicts_same_repo_merged_baseline(pr: Mapping[str, Any], *, fallback_repo: str) -> bool:
        if not _is_same_repo_pr(pr, fallback_repo=fallback_repo):
            return True
        pr_base = str(pr.get("base_branch") or "").strip()
        if (not pr_base or pr_base == baseline_branch) and pr.get("state") != "open":
            return not _is_valid_same_repo_merged_pr(pr, fallback_repo=fallback_repo)
        return False

    known_pr_shas: set[str] = set()
    merged_pr_shas_on_baseline: set[str] = set()
    pr_records_by_id: dict[str, list[tuple[Mapping[str, Any], str]]] = {}
    pr_records_by_sha: dict[str, list[tuple[Mapping[str, Any], str]]] = {}

    def _index_fake_pr(pr: Mapping[str, Any], *, fallback_repo: str) -> None:
        pid = str(pr.get("pr") or "").strip()
        if pid:
            pr_records_by_id.setdefault(pid, []).append((pr, fallback_repo))
        valid_merged = _is_valid_same_repo_merged_pr(pr, fallback_repo=fallback_repo)
        same_repo_match = _is_same_repo_pr(pr, fallback_repo=fallback_repo)
        for fld in ("head", "merge_commit_sha", "squash_commit_sha", "landed_sha"):
            if s := _clean_sha(pr.get(fld)):
                pr_records_by_sha.setdefault(s.lower(), []).append((pr, fallback_repo))
                if same_repo_match:
                    known_pr_shas.add(s)
                if valid_merged:
                    merged_pr_shas_on_baseline.add(s)

    all_repos = forge_data.get("repos") if isinstance(forge_data.get("repos"), Mapping) else {}
    for r_name, r_data in all_repos.items():
        if not isinstance(r_data, Mapping):
            continue
        r_slug = str(r_name or "").strip()
        for iss in (r_data.get("issues") or {}).values():
            if not isinstance(iss, Mapping):
                continue
            iss_repo = str(iss.get("repo") or r_slug or "").strip()
            for pr in (iss.get("prs") or {}).values():
                if not isinstance(pr, Mapping):
                    continue
                _index_fake_pr(pr, fallback_repo=iss_repo)
        for pr in r_data.get("extra_prs") or []:
            if not isinstance(pr, Mapping):
                continue
            _index_fake_pr(pr, fallback_repo=r_slug)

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
        commits_by_ref = bl_entry.get("commits_by_ref") if isinstance(bl_entry.get("commits_by_ref"), Mapping) else {}
        if clean_target and clean_target in commits_by_ref:
            raw_commits = commits_by_ref[clean_target] or []
        else:
            raw_commits = bl_entry.get("commits") or []
        unlinked: list[dict[str, Any]] = []
        verified: list[str] = []
        compare_shas_ordered: list[str] = []
        seen_commit_shas: set[str] = set()
        for item in raw_commits:
            if isinstance(item, Mapping):
                sha = _clean_sha(item.get("sha"))
                if not sha:
                    continue
                seen_commit_shas.add(sha)
                if clean_anchor and sha == clean_anchor:
                    continue
                compare_shas_ordered.append(sha)
                linked_pr = str(item.get("merged_pr") or "").strip()
                linked_pr_repo = extract_pr_repo(linked_pr) if linked_pr else ""
                linked_base = str(item.get("base_branch") or baseline_branch)
                item_fork_or_cross = (
                    item.get("is_fork") is True
                    or item.get("same_repo") is False
                    or (bool(linked_pr_repo) and linked_pr_repo != repo)
                )
                matched_by_sha = pr_records_by_sha.get(sha.lower())
                sha_has_valid_merged = bool(
                    matched_by_sha
                    and any(_is_valid_same_repo_merged_pr(p, fallback_repo=fb) for p, fb in matched_by_sha)
                )
                sha_contradicted = bool(
                    matched_by_sha
                    and not sha_has_valid_merged
                    and any(_contradicts_same_repo_merged_baseline(p, fallback_repo=fb) for p, fb in matched_by_sha)
                )
                linked_pr_ok = False
                if linked_pr and linked_base == baseline_branch and not item_fork_or_cross:
                    matched_by_id = pr_records_by_id.get(linked_pr)
                    if matched_by_id:
                        linked_pr_ok = (
                            any(_is_valid_same_repo_merged_pr(p, fallback_repo=fb) for p, fb in matched_by_id)
                            and not sha_contradicted
                        )
                    else:
                        linked_pr_ok = not sha_contradicted
                via_pr_ok = False
                if (
                    not linked_pr
                    and item.get("via_pr") is True
                    and linked_base == baseline_branch
                    and not item_fork_or_cross
                ):
                    if matched_by_sha:
                        def _is_same_repo_open_preseed(p: Mapping[str, Any], fb: str) -> bool:
                            pr_base = str(p.get("base_branch") or "").strip()
                            return (
                                _is_same_repo_pr(p, fallback_repo=fb)
                                and (not pr_base or pr_base == baseline_branch)
                                and p.get("state") == "open"
                            )

                        via_pr_ok = sha_has_valid_merged or all(
                            _is_same_repo_open_preseed(p, fb) for p, fb in matched_by_sha
                        )
                    else:
                        via_pr_ok = True
                is_linked = (not item_fork_or_cross) and (
                    linked_pr_ok or via_pr_ok or (sha in merged_pr_shas_on_baseline)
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
                compare_shas_ordered.append(sha)
                if sha in merged_pr_shas_on_baseline:
                    verified.append(sha)
                else:
                    unlinked.append({"sha": sha, "reason": f"基线提交 {sha[:12]} 未关联已合入 {baseline_branch} 的 PR（疑似私推）"})

        sync_merges: dict[str, dict[str, str]] = {}
        resolved_default_branch = ""
        if not truncated and unlinked and isinstance(repo_obj, Mapping):
            unlinked, sync_merges, resolved_default_branch = _resolve_fake_forward_sync(
                repo_obj,
                bl_entry,
                baseline_branch,
                base_branch=base_branch, release_branch=release_branch,
                clean_anchor=clean_anchor,
                clean_target=clean_target,
                compare_shas=compare_shas_ordered,
                raw_commits=raw_commits,
                pr_verified_lower={s.lower() for s in verified},
            )

        pr_verified_set = set(verified)
        missing_expected: list[str] = []
        for raw_landed in expected_landed_commits:
            s = _clean_sha(raw_landed)
            if not s or s in missing_expected:
                continue
            if any(_sha_matches(k, s) for k in pr_verified_set):
                continue
            if any(_sha_matches(k, s) for k in seen_commit_shas):
                missing_expected.append(s)
                continue
            if not any(_sha_matches(k, s) for k in reachable_extra):
                missing_expected.append(s)
                continue
            if sync_merges and not any(_sha_matches(k, s) for k in merged_pr_shas_on_baseline):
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
            sync_merges=sync_merges,
            default_branch=resolved_default_branch,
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
        "target_branch": default_branch,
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
    target_branch: str | None = None,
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
    platform_default = str(repo_meta.get("default_branch") or "").strip() if isinstance(repo_meta, Mapping) else ""
    default_branch = target_branch if target_branch is not None else platform_default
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
    target_branch: str | None = None,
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
    platform_default = str(proj_meta.get("default_branch") or "").strip() if isinstance(proj_meta, Mapping) else ""
    default_branch = target_branch if target_branch is not None else platform_default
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
    target_ref = default_branch
    operation = "发布目标"
    try:
        if default_branch != platform_default:
            tip = read_branch_head(client, f"projects/{enc}/repository/branches/{_encode_ref(default_branch)}", "id")
            if tip is None:
                raise ForgeNotFoundError(f"发布分支 {default_branch} 不存在")
            target_ref = tip
        operation = "主干 MR"
        raw_mrs = client.paginate_list(mrs_ep, max_pages=max_pages)
    except ForgeError as exc:
        return _make_mainline_result(
            repo=repo, default_branch=default_branch, baseline_branch=baseline_branch,
            baseline_deleted=baseline_deleted, baseline_tip=baseline_tip, anchor_sha=clean_anchor,
            expected_baseline_tip=clean_expected_tip, required_stage_commits=req_shas,
            latest_stage_merged_at=clean_latest_at, baseline_covers_required=baseline_covers_required,
            prs=[], direct_ancestry=None, verified=False,
            error=f"GitLab 查询{operation}失败（{repo} {baseline_branch}->{default_branch}）：{exc}",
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
                if is_squash and _is_full_sha40(sq_sha):
                    landed_sha = sq_sha
                elif (not is_squash or not sq_sha) and _is_full_sha40(mg_sha):
                    landed_sha = mg_sha
                elif not sq_sha and not mg_sha:
                    # Fast-forward MR: both merge_commit_sha and squash_commit_sha are empty.
                    ff_anc, ff_ok, _ = _gitlab_is_ancestor(client, enc, pr_head, target_ref, cache=None)
                    if not ff_ok:
                        compare_valid = False
                    elif ff_anc:
                        landed_sha = pr_head
                        landed_on_default = True

            if landed_sha and not landed_on_default and compare_valid:
                l_anc, l_ok, _ = _gitlab_is_ancestor(client, enc, landed_sha, target_ref, cache=None)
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
                (baseline_tip, target_ref, None),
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
    target_branch: str | None = None,
) -> dict[str, Any]:
    """Read-only FakeForge mainline landing probe with strict legacy-fixture exemption sealed inside FakeForge."""
    clean_anchor = _clean_sha(anchor_sha) if _is_full_sha40(anchor_sha) else None
    clean_expected_tip = _clean_sha(expected_baseline_tip) if _is_full_sha40(expected_baseline_tip) else None
    clean_latest_at = latest_stage_merged_at.strip() if isinstance(latest_stage_merged_at, str) and latest_stage_merged_at.strip() else None

    repos_map = forge_data.get("repos") if isinstance(forge_data.get("repos"), Mapping) else {}
    repo_obj = repos_map.get(repo) if isinstance(repos_map.get(repo), Mapping) else {}
    ml_cfg = repo_obj.get("mainline") if isinstance(repo_obj.get("mainline"), Mapping) else None
    platform_default = str((ml_cfg or {}).get("default_branch") or repo_obj.get("default_branch") or "main").strip() or "main"
    default_branch = target_branch if target_branch is not None else platform_default

    extra_prs = [p for p in (repo_obj.get("extra_prs") or []) if isinstance(p, Mapping)]
    has_mainline_prs = any(
        str(p.get("head_branch") or "") == baseline_branch and str(p.get("base_branch") or "") == default_branch
        for p in extra_prs
    )
    enforced = bool(
        target_branch is not None
        or repo_obj.get("mainline_enforced") is True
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
    if default_branch != platform_default:
        default_head = _clean_sha(branch_heads.get(default_branch))
        default_commits.clear()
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
