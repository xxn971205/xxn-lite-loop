"""GitLab REST API v4 Forge adapter backed by `glab api -i` (non-merge Phase 2 PR 2B)."""

from __future__ import annotations

import fnmatch
import re
import threading
import time
from typing import Any, Callable, Literal, Mapping, Sequence
from urllib.parse import quote

from .http_etag_cache import current_etag_cache_scope
from .forge import (
    BaselineBranchResult, ForgeCompatibility, PrCiVerdict, ci_verdict, issue_since,
    TestMerge,
    is_valid_git_branch_name, resolve_mainline_branch,
    ALLOW_NO_CI_DETAIL_MARKER, AMBIGUOUS_PR_ERROR, CI_PENDING_REASON, ClosePrResult, ClosePrStatus, ForgeAuthError,
    ForgeAuthorMismatchError, ForgeConflictError, ForgeError, ForgeNetworkError, ForgeNotFoundError,
    MergeResult, MergeStatus, extract_pr_repo, find_pr_auto_close_match, is_owned_loop_issue,
    validate_baseline_branch, validate_create_mainline_pr_args, validate_create_pr_args,
)
from .forge_http import (
    DEFAULT_HTTP_TIMEOUT_SECONDS, DEFAULT_MAX_PAGES, CliHttpClient, SubprocessRunner,
    assert_authenticated_owner, classify_http_error, compute_loop_label_delta,
    bind_head_time, create_baseline_ref, parse_server_date_second, read_branch_head, read_default_branch_head,
    redact_secrets, run_readonly_bounded, validate_repo_slug,
)
from .forge_merge import (
    _make_merge_owner_recheck,
    assert_final_get_after_critical_second,
    classify_mainline_pr_merge_state,
    classify_merge_rejection,
    decode_get_json_response,
    extract_error_message,
    lookup_repo_config,
    make_merge_result,
    prepare_mainline_merge_server_date_window,
    prepare_merge_server_date_window,
    required_ci_names,
    resolve_merge_method_policy,
    run_stage1_read,
    validate_mainline_merge_local_invariants,
    validate_merge_local_invariants,
)
from .forge import format_issue_ref, issue_visible_to_owner, merge_issue_owner, parse_issue_ref

_CHECKING_MERGE_STATUSES: frozenset[str] = frozenset({"checking", "unchecked", "cannot_be_merged_recheck"})
_CHECKING_DETAILED_STATUSES: frozenset[str] = frozenset({"checking", "unchecked"})
_PENDING_STATUSES: frozenset[str] = frozenset(
    {"created", "waiting_for_resource", "preparing", "pending", "running", "scheduled"}
)
_FAILED_STATUSES: frozenset[str] = frozenset({"failed", "canceled"})
_VALID_SCHEMES: frozenset[str] = frozenset({"http", "https"})
_GL_STATE_MAP: dict[str, str] = {"open": "opened", "closed": "closed", "merged": "merged", "all": "all"}
_GITLAB_VERSION_RE = re.compile(r"^(\d+)\.(\d+)(?:$|[.\-+\s])", re.ASCII)
_FULL_SHA_40_RE = re.compile(r"^[0-9a-fA-F]{40}$")


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_full_sha40(value: Any) -> bool:
    return isinstance(value, str) and _FULL_SHA_40_RE.fullmatch(value.strip()) is not None


def _parse_gitlab_version(raw: Any) -> tuple[int, int] | None:
    if not isinstance(raw, str):
        return None
    match = _GITLAB_VERSION_RE.match(raw.strip())
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


def _merge_loop_labels_csv(
    current_labels: Sequence[str], *, to_add: Sequence[str], to_remove: Sequence[str]
) -> str:
    return ",".join(sorted((set(current_labels) - set(to_remove)) | set(to_add)))


def _resolve_gitlab_merged_landed_sha(
    *, is_squash: bool, squash_commit_sha: str, merge_commit_sha: str, head_sha: str
) -> str:
    if is_squash:
        if _is_full_sha40(squash_commit_sha):
            return squash_commit_sha
        if not squash_commit_sha and _is_full_sha40(merge_commit_sha):
            return merge_commit_sha
        return ""
    return merge_commit_sha or (head_sha if not squash_commit_sha else "")


def _require_mapping(value: Any, ctx: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ForgeNetworkError(f"GitLab {ctx} returned non-object payload", sent=True)
    return value


def _encode_project(repo: str) -> str:
    validate_repo_slug("gitlab", repo)
    return quote(repo, safe="")


def _parse_mr_id(pr_id: str) -> tuple[str, int]:
    if not isinstance(pr_id, str) or "!" not in pr_id:
        raise ValueError(f"invalid GitLab MR id (expected <group>/<project>!<iid>): {pr_id!r}")
    repo, iid_str = pr_id.rsplit("!", 1)
    validate_repo_slug("gitlab", repo)
    if not iid_str.isascii() or not iid_str.isdigit() or int(iid_str) <= 0:
        raise ValueError(f"invalid GitLab MR iid in {pr_id!r}")
    return repo, int(iid_str)


def _try_parse_mr_id(pr_id: str) -> tuple[str, int] | None:
    try:
        return _parse_mr_id(pr_id)
    except ValueError:
        return None


def _extract_username(obj: Any) -> str:
    return str(obj.get("username") or "").strip() if isinstance(obj, Mapping) else ""


def _find_user_id_in_list(entries: Any, username: str) -> int | None:
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if isinstance(entry, Mapping) and entry.get("username") == username and _is_strict_int(entry.get("id")):
            return int(entry["id"])
    return None


def _extract_labels(raw_labels: Any) -> list[str]:
    if not isinstance(raw_labels, list):
        return []
    return sorted({
        item if isinstance(item, str) else str(item.get("name") or "")
        for item in raw_labels
        if (isinstance(item, str) and item) or (isinstance(item, Mapping) and isinstance(item.get("name"), str) and item["name"])
    })


def _is_same_project_mr(raw_mr: Mapping[str, Any]) -> bool:
    src, tgt = raw_mr.get("source_project_id"), raw_mr.get("target_project_id")
    return _is_strict_int(src) and _is_strict_int(tgt) and int(src) == int(tgt)


def _matches_mr_filters(
    norm: Mapping[str, Any], *, head_branch: str | None = None, base_branch: str | None = None, state: str = "all"
) -> bool:
    if head_branch is not None and norm["head_branch"] != head_branch:
        return False
    if base_branch is not None and norm["base_branch"] != base_branch:
        return False
    return state == "all" or norm["state"] == state


def _normalize_gitlab_note(raw_note: Mapping[str, Any], *, issue_web_url: str = "", fallback_url: str = "") -> dict[str, Any]:
    nid = raw_note.get("id")
    if not _is_strict_int(nid):
        raise ForgeNetworkError(f"GitLab note missing integer id: {nid!r}", sent=True)
    nid_int = int(nid)
    body = raw_note.get("body")
    created_at = str(raw_note.get("created_at") or "")
    url = str(raw_note.get("web_url") or "") or (f"{issue_web_url}#note_{nid_int}" if issue_web_url else fallback_url)
    return {
        "id": nid_int, "author": _extract_username(raw_note.get("author")),
        "body": "" if body is None else str(body),
        "created_at": created_at, "updated_at": str(raw_note.get("updated_at") or created_at), "url": url,
    }


def _normalize_gitlab_issue(
    repo: str, raw_issue: Mapping[str, Any], *, comments: Sequence[dict[str, Any]] | None = None
) -> dict[str, Any]:
    iid = raw_issue.get("iid")
    if not _is_strict_int(iid):
        raise ForgeNetworkError(f"GitLab issue missing integer iid: {iid!r}", sent=True)
    iid_int = int(iid)
    raw_assignees = raw_issue.get("assignees")
    if isinstance(raw_assignees, list):
        assignees = [u for u in (_extract_username(a) for a in raw_assignees) if u]
    else:
        single = _extract_username(raw_issue.get("assignee"))
        assignees = [single] if single else []
    state = "closed" if str(raw_issue.get("state") or "").strip().lower() == "closed" else "open"
    raw_closed_at, raw_desc = raw_issue.get("closed_at"), raw_issue.get("description")
    raw_cc = raw_issue.get("user_notes_count")
    if isinstance(raw_cc, int) and not isinstance(raw_cc, bool):
        comments_count: int | None = raw_cc
    elif comments is not None:
        comments_count = len(comments)
    else:
        comments_count = None
    updated_at = str(raw_issue.get("updated_at") or "") or None
    return {
        "repo": repo, "number": iid_int, "ref": format_issue_ref(repo, iid_int),
        "title": str(raw_issue.get("title") or ""), "body": "" if raw_desc is None else str(raw_desc),
        "assignee": assignees[0] if assignees else "", "assignees": assignees,
        "labels": _extract_labels(raw_issue.get("labels")), "state": state,
        "closed_at": str(raw_closed_at) if (state == "closed" and raw_closed_at) else None,
        "updated_at": updated_at, "comments_count": comments_count,
        "merged_prs": {}, "prs": {}, "comments": list(comments) if comments is not None else [],
    }


def normalize_gitlab_mr(repo: str, raw_mr: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a GitLab MR payload (12.6+, 14.x, and 16/17 compatible) into canonical Loop PR snapshot."""
    iid = raw_mr.get("iid")
    if not _is_strict_int(iid):
        raise ForgeNetworkError(f"GitLab MR missing integer iid: {iid!r}", sent=True)
    iid_int = int(iid)
    raw_state = str(raw_mr.get("state") or "").strip().lower()
    state = "merged" if raw_state == "merged" else ("closed" if raw_state == "closed" else "open")
    diff_refs = raw_mr.get("diff_refs")
    diff_head = str(diff_refs.get("head_sha") or "") if isinstance(diff_refs, Mapping) else ""
    diff_start = str(diff_refs.get("start_sha") or "") if isinstance(diff_refs, Mapping) else ""
    dms = str(raw_mr.get("detailed_merge_status") or "").strip().lower()
    ms = str(raw_mr.get("merge_status") or "").strip().lower()
    merged_at = raw_mr.get("merged_at")
    raw_div = raw_mr.get("diverged_commits_count")
    diverged_count = raw_div if (isinstance(raw_div, int) and not isinstance(raw_div, bool) and raw_div >= 0) else 0
    conflict = bool(raw_mr.get("has_conflicts") is True or dms == "conflict")
    is_checking = (
        state == "open"
        and not conflict
        and (ms in _CHECKING_MERGE_STATUSES or dms in _CHECKING_DETAILED_STATUSES)
    )
    behind = bool((not conflict) and (not is_checking) and (dms == "need_rebase" or diverged_count > 0))
    merge_state = "conflict" if conflict else ("unknown" if is_checking else ("behind" if behind else "clean"))
    out: dict[str, Any] = {
        "repo": repo, "pr": f"{repo}!{iid_int}", "head": str(raw_mr.get("sha") or "") or diff_head,
        "head_branch": str(raw_mr.get("source_branch") or ""), "base_branch": str(raw_mr.get("target_branch") or ""),
        "base_sha": diff_start or None,
        "state": state, "merged": state == "merged", "merged_at": str(merged_at) if merged_at else None,
        "merge_commit_sha": str(raw_mr.get("merge_commit_sha") or "") or None,
        "squash_commit_sha": str(raw_mr.get("squash_commit_sha") or "") or None,
        "squash": bool(raw_mr.get("squash") is True),
        "conflict": conflict, "behind": behind, "merge_state": merge_state,
        "diverged_commits_count": diverged_count,
        "draft": bool(raw_mr.get("draft") or raw_mr.get("work_in_progress")), "altered": False,
        "auto_merge": bool(
            raw_mr.get("auto_merge_enabled") or raw_mr.get("auto_merge") or raw_mr.get("merge_when_pipeline_succeeds")
        ),
        "queued": bool(dms == "merge_train_waiting" or raw_state == "locked"),
        "url": str(raw_mr.get("web_url") or ""),
        "title": str(raw_mr.get("title") or ""),
        "body": "" if raw_mr.get("description") is None else str(raw_mr["description"]),
        "_gitlab_raw_state": raw_state, "_gitlab_detailed_merge_status": dms, "_gitlab_merge_status": ms,
    }
    out["created_at"] = raw_mr.get("created_at")
    out["head_event_sha"] = out["head"]
    out["head_event_at"] = out["created_at"]
    raw_cf = raw_mr.get("conflict_files")
    if isinstance(raw_cf, list):
        out["conflict_files"] = [str(f) for f in raw_cf if isinstance(f, str) and f.strip()]
    return out


def _resolve_mr_iid(pr_id: str, mr_iid: int | None) -> int | None:
    if _is_strict_int(mr_iid) and int(mr_iid) > 0:
        return int(mr_iid)
    try:
        return _parse_mr_id(pr_id)[1]
    except ValueError:
        return None


def _is_gitlab14_merged_results_ref(pipeline_ref: str, mr_iid: int | None) -> bool:
    return bool(mr_iid is not None and pipeline_ref == f"refs/merge-requests/{mr_iid}/merge")


def _pipeline_sha_matches(
    head_sha: str, pipeline_sha: str, pipeline_source: str, pipeline_commit_parents: Sequence[str] | None,
    *, pipeline_ref: str = "", mr_iid: int | None = None,
) -> bool:
    if not head_sha or not pipeline_sha:
        return False
    if pipeline_sha == head_sha:
        return True
    if not pipeline_commit_parents or head_sha not in pipeline_commit_parents:
        return False
    return pipeline_source == "merge_request_event" or (
        pipeline_source == "" and _is_gitlab14_merged_results_ref(pipeline_ref, mr_iid) and len(pipeline_commit_parents) >= 2
    )


def _dedup_latest_by_name(
    jobs: Sequence[Mapping[str, Any]], bridges: Sequence[Mapping[str, Any]]
) -> dict[str, Mapping[str, Any]]:
    latest: dict[str, tuple[int, int, Mapping[str, Any]]] = {}
    for idx, entry in enumerate((*jobs, *bridges)):
        if not isinstance(entry, Mapping):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        jid = int(entry["id"]) if _is_strict_int(entry.get("id")) else -1
        prev = latest.get(name)
        if prev is None or (jid, idx) > (prev[0], prev[1]):
            latest[name] = (jid, idx, entry)
    return {name: triple[2] for name, triple in latest.items()}


def evaluate_gitlab_ci(
    *, pr_id: str, head_sha: str, head_pipeline: Mapping[str, Any] | None, jobs: Sequence[Mapping[str, Any]],
    bridges: Sequence[Mapping[str, Any]] = (), required_ci: Sequence[str] = (), allow_no_ci: bool = False,
    base_branch_protected: bool | None = None, pipeline_commit_parents: Sequence[str] | None = None,
    mr_iid: int | None = None,
) -> tuple[bool, str | None, str]:
    """Pure 3-layer GitLab CI evaluator enforcing R2 B5 + D1=A fail-closed invariants."""
    req_names = required_ci_names(required_ci)

    # Layer 1A: No pipeline -> D1=A opt-in only when allow_no_ci=True, unprotected, and no required_ci
    if head_pipeline is None:
        if allow_no_ci is True and not req_names and base_branch_protected is False:
            return True, None, f"{pr_id} 无 CI 流水线（已显式允许 {ALLOW_NO_CI_DETAIL_MARKER}）"
        return False, "缺必需的 CI 结果", f"{pr_id} 缺少关联流水线且不满足无 CI 放行条件"

    # Layer 1B & 1C: Pipeline SHA association and overall pipeline status (never bypassed by required_ci)
    p_id = head_pipeline.get("id")
    p_sha = str(head_pipeline.get("sha") or "")
    p_source = str(head_pipeline.get("source") or "").strip().lower()
    p_ref = str(head_pipeline.get("ref") or "").strip()
    p_status = str(head_pipeline.get("status") or "").strip().lower()
    resolved_iid = _resolve_mr_iid(pr_id, mr_iid)
    if not _pipeline_sha_matches(head_sha, p_sha, p_source, pipeline_commit_parents, pipeline_ref=p_ref, mr_iid=resolved_iid):
        return False, "缺必需的 CI 结果", f"{pr_id} 流水线 #{p_id} SHA {p_sha!r} 与 MR HEAD {head_sha!r} 不匹配（source={p_source!r}）"
    if p_status in _FAILED_STATUSES:
        return False, "CI 不过", f"{pr_id} 流水线 #{p_id} 整体未通过（status={p_status!r}）"

    latest_jobs = _dedup_latest_by_name(jobs, bridges)
    req_set = set(req_names)
    failed: list[str] = []
    any_pending_jobs: list[str] = []
    missing_or_blocked: list[str] = []
    success_count = 0

    for name in req_names:
        job = latest_jobs.get(name)
        if job is None:
            missing_or_blocked.append(f"{name}=missing")
            continue
        st = str(job.get("status") or "").strip().lower()
        if st == "success":
            continue
        if st in _FAILED_STATUSES:
            failed.append(f"{name}={st}")
        elif st in _PENDING_STATUSES:
            any_pending_jobs.append(f"{name}={st}")
        else:
            missing_or_blocked.append(f"{name}={st or 'unknown'}")

    for name, job in latest_jobs.items():
        st = str(job.get("status") or "").strip().lower()
        if st == "success":
            success_count += 1
            continue
        if name in req_set or st == "skipped":
            continue
        allow_fail = job.get("allow_failure") is True
        if st in _FAILED_STATUSES:
            if not allow_fail:
                failed.append(f"{name}={st}")
        elif st in _PENDING_STATUSES:
            any_pending_jobs.append(f"{name}={st}")
        elif st == "manual":
            if not allow_fail:
                missing_or_blocked.append(f"{name}=manual")
        elif not allow_fail:
            missing_or_blocked.append(f"{name}={st or 'unknown'}")

    if failed:
        return False, "CI 不过", f"{pr_id} 流水线作业未通过：{failed}"
    if any_pending_jobs:
        return False, CI_PENDING_REASON, f"{pr_id} 流水线 #{p_id} 仍有运行中作业：{any_pending_jobs}"
    has_blocked_manual = any(item.endswith("=manual") for item in missing_or_blocked)
    if p_status in _PENDING_STATUSES and not has_blocked_manual:
        return False, CI_PENDING_REASON, f"{pr_id} 流水线 #{p_id} 仍在执行（status={p_status!r}）"
    if p_status != "success":
        return False, "缺必需的 CI 结果", f"{pr_id} 流水线 #{p_id} 未达到成功状态（status={p_status!r}）"
    if missing_or_blocked:
        return False, "缺必需的 CI 结果", f"{pr_id} 缺少必需或存在阻塞性 CI 结果：{missing_or_blocked}"
    if not latest_jobs:
        return False, "缺必需的 CI 结果", f"{pr_id} 流水线 #{p_id} 作业列表为空，拒绝空 jobs 放行"
    if success_count < 1:
        return False, "缺必需的 CI 结果", f"{pr_id} 流水线 #{p_id} 无任何成功作业（status=success）"
    return True, None, ""


class GitLabForge(ForgeCompatibility):
    """GitLab REST API v4 Forge implementation (full 14-member contract including atomic merge_pr)."""

    self_hydrated_prs: bool = False
    _get_pr_checks_ambiguity: bool = True

    def __init__(
        self, host: str = "gitlab.com", scheme: str = "https", owner: str | None = None,
        repos_config: Mapping[str, Mapping[str, Any]] | None = None, pinned_token: str | None = None,
        resolve_token: bool = True, timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
        runner: SubprocessRunner | None = None, base_env: Mapping[str, str] | None = None,
        max_pages: int = DEFAULT_MAX_PAGES, checking_retries: int = 2,
        retry_sleep: Callable[[float], None] | None = None,
        issue_fetcher: Callable[[str], Mapping[str, Any]] | None = None,
        issue_owner: str | None = None,
        issue_owner_resolver: Callable[[str], str | None] | None = None,
    ) -> None:
        clean_scheme = scheme.strip().lower()
        if clean_scheme not in _VALID_SCHEMES:
            raise ValueError(f"unsupported GitLab scheme {scheme!r}; expected 'http' or 'https'")
        if max_pages < 1:
            raise ValueError(f"max_pages must be >= 1, got {max_pages}")
        if checking_retries < 0:
            raise ValueError(f"checking_retries must be >= 0, got {checking_retries}")

        self._explicit_pinned_token = pinned_token
        self._resolve_token = bool(resolve_token)
        self._runner = runner
        self._base_env = dict(base_env) if base_env is not None else None
        self._owner = owner.strip() if isinstance(owner, str) and owner.strip() else None
        self._issue_owner = issue_owner.strip() if isinstance(issue_owner, str) and issue_owner.strip() else None
        self._repos_config: dict[str, dict[str, Any]] = {
            str(k): dict(v) for k, v in (repos_config or {}).items() if isinstance(v, Mapping)
        }
        self._max_pages, self._checking_retries = int(max_pages), int(checking_retries)
        self._retry_sleep = retry_sleep if retry_sleep is not None else time.sleep
        self._issue_fetcher = issue_fetcher
        self._issue_owner_resolver = issue_owner_resolver
        self._auth_lock = threading.RLock()
        self._refresh_gen: int = 0
        self._auth_user: str | None = None
        self._user_id_cache: dict[str, int] = {}
        self._server_version_known: bool = False
        self._server_version: tuple[int, int] | None = None
        self._supports_delta_labels: bool | None = None

        effective_token = (
            pinned_token if pinned_token is not None else (
                CliHttpClient.resolve_pinned_token("gitlab", host, runner=runner, env=self._base_env)
                if self._resolve_token else None
            )
        )
        self._client = CliHttpClient(
            "gitlab", host, scheme=clean_scheme, pinned_token=effective_token,
            timeout=timeout, runner=runner, base_env=self._base_env, retry_sleep=self._retry_sleep,
        )

    @property
    def host(self) -> str:
        return self._client.host

    @property
    def scheme(self) -> str:
        return self._client.scheme

    def _is_token_pinned(self) -> bool:
        with self._auth_lock:
            return bool(self._client.pinned_token)

    def _get_server_version(
        self,
        *,
        before_retry: Callable[[], Any] | None = None,
        token_provider: Callable[[], str | None] | None = None,
    ) -> tuple[int, int] | None:
        with self._auth_lock:
            if self._server_version_known:
                return self._server_version
        token_args: dict[str, Any] = {"pinned_token_override": token_provider} if token_provider is not None else {}
        parsed: tuple[int, int] | None = None
        try:
            resp = self._client.request(
                "GET", "version", before_retry=before_retry, expected_json_type=Mapping, **token_args,
            )
        except ForgeAuthError:
            raise
        except ForgeError:
            resp = None
        if (
            resp is not None
            and not resp.timed_out
            and not resp.cli_not_found
            and resp.returncode == 0
            and resp.status == 200
            and isinstance(resp.body_json, Mapping)
        ):
            parsed = _parse_gitlab_version(resp.body_json.get("version"))
        with self._auth_lock:
            if not self._server_version_known:
                self._server_version = parsed
                self._server_version_known = True
            return self._server_version

    @staticmethod
    def _build_merge_request_body(
        expected_head: str,
        resolved_merge_method: str | None,
        server_version: tuple[int, int] | None,
    ) -> dict[str, Any]:
        merge_body: dict[str, Any] = {
            "sha": expected_head,
            "merge_when_pipeline_succeeds": False,
        }
        if server_version is None or server_version >= (16, 0):
            merge_body["auto_merge"] = False
        if resolved_merge_method == "squash":
            merge_body["squash"] = True
        elif resolved_merge_method == "merge":
            merge_body["squash"] = False
        return merge_body

    def refresh(self) -> None:
        scope = current_etag_cache_scope()
        if scope is not None:
            scope.clear_dedup()
        with self._auth_lock:
            prev_token = self._client.pinned_token
            self._refresh_gen += 1
            self._user_id_cache.clear()
            if self._explicit_pinned_token is None and self._resolve_token:
                self._client.pinned_token = CliHttpClient.resolve_pinned_token(
                    "gitlab", self._client.host, runner=self._runner, env=self._base_env
                )
            new_token = self._client.pinned_token
            if not (new_token and new_token == prev_token):
                self._auth_user = None

    def _authenticated_user_with_token(self, *, force_refresh: bool = False) -> tuple[str, str | None]:
        with self._auth_lock:
            pinned_before = self._client.pinned_token
            if not force_refresh and pinned_before and self._auth_user:
                return self._auth_user, pinned_before
        data = self._client.get_json("user", pinned_token_override=pinned_before)
        if not isinstance(data, Mapping):
            raise ForgeAuthError("GitLab GET user 返回非对象响应，无法确认当前登录账号（B7）")
        username = str(data.get("username") or "").strip()
        if not username:
            raise ForgeAuthError("GitLab GET user 缺少 username 字段，无法确认当前登录账号（B7）")
        with self._auth_lock:
            if pinned_before and self._client.pinned_token == pinned_before:
                self._auth_user = username
            elif not self._client.pinned_token:
                self._auth_user = None
        return username, pinned_before

    def authenticated_user(self, *, force_refresh: bool = False) -> str:
        username, _ = self._authenticated_user_with_token(force_refresh=force_refresh)
        return username

    def _ensure_write_owner_with_token(self, expected_owner: str | None = None) -> tuple[str, str | None]:
        actual, verified_token = self._authenticated_user_with_token(force_refresh=not self._is_token_pinned())
        assert_authenticated_owner(actual, self._owner)
        assert_authenticated_owner(actual, expected_owner)
        return actual, verified_token

    def _ensure_write_owner(self, expected_owner: str | None = None) -> str:
        actual, _ = self._ensure_write_owner_with_token(expected_owner=expected_owner)
        return actual

    def _acquire_verified_merge_put_token(self, active_token: list[str | None]) -> str | None:
        with self._auth_lock:
            cur_token = self._client.pinned_token
            expected = active_token[0]
        if cur_token != expected:
            raise ForgeAuthError("合并前凭据已并发变更，拒绝使用未核验凭据执行合并（B7）")
        if expected:
            return expected
        _, fresh_token = self._ensure_write_owner_with_token()
        if fresh_token != expected:
            raise ForgeAuthError("合并前凭据已并发变更，拒绝使用未核验凭据执行合并（B7）")
        return fresh_token

    def _resolve_user_id(self, username: str, *, repo: str | None = None) -> int:
        clean = username.strip()
        if not clean:
            raise ForgeNotFoundError("GitLab username must be non-empty")
        with self._auth_lock:
            gen_before = self._refresh_gen
            cached_uid = self._user_id_cache.get(clean)
        if cached_uid is not None:
            return cached_uid

        enc_user = quote(clean, safe="")
        global_auth_err: ForgeAuthError | None = None
        try:
            raw_users = self._client.get_json(f"users?username={enc_user}")
        except ForgeAuthError as exc:
            raw_users, global_auth_err = None, exc

        matched_id = _find_user_id_in_list(raw_users, clean)
        if matched_id is None and repo:
            matched_id = _find_user_id_in_list(
                self._client.get_json(f"projects/{_encode_project(repo)}/users?username={enc_user}"), clean
            )
        elif matched_id is None and global_auth_err is not None:
            raise global_auth_err

        if matched_id is None:
            raise ForgeNotFoundError(f"GitLab user not found: {clean!r}")
        with self._auth_lock:
            if self._refresh_gen == gen_before:
                self._user_id_cache[clean] = matched_id
        return matched_id

    def _fetch_notes(self, repo: str, iid: int, *, issue_web_url: str = "") -> list[dict[str, Any]]:
        enc = _encode_project(repo)
        raw_notes = self._client.paginate_list(
            f"projects/{enc}/issues/{iid}/notes?sort=asc&order_by=created_at&per_page=100", max_pages=self._max_pages
        )
        notes = [
            _normalize_gitlab_note(_require_mapping(item, "notes list entry"), issue_web_url=issue_web_url)
            for item in raw_notes
            if not (isinstance(item, Mapping) and item.get("system") is True)
        ]
        notes.sort(key=lambda c: int(c["id"]))
        return notes

    def create_issue(
        self, repo: str, title: str, body: str, assignee: str, labels: Sequence[str] | None = None
    ) -> dict[str, Any]:
        enc = _encode_project(repo)
        _, write_tok = self._ensure_write_owner_with_token()
        has_assignee = bool(assignee and assignee.strip())
        assignee_ids = [self._resolve_user_id(assignee, repo=repo)] if has_assignee else []
        if has_assignee:
            _, write_tok = self._ensure_write_owner_with_token()
        payload = {
            "title": title, "description": body, "assignee_ids": assignee_ids,
            "labels": ",".join(sorted({lb for lb in (labels or []) if lb})),
        }
        raw = self._client.write_json(
            "POST", f"projects/{enc}/issues", json_body=payload, required_keys=("iid",),
            pinned_token_override=write_tok,
        )
        assert raw is not None
        return _normalize_gitlab_issue(repo, raw, comments=[])

    def get_issue(self, issue_ref: str) -> dict[str, Any]:
        repo, iid = parse_issue_ref(issue_ref)
        raw = _require_mapping(self._client.get_json(f"projects/{_encode_project(repo)}/issues/{iid}"), f"get_issue({issue_ref})")
        comments = self._fetch_notes(repo, iid, issue_web_url=str(raw.get("web_url") or ""))
        return _normalize_gitlab_issue(repo, raw, comments=comments)

    def list_loop_issues_by_state(
        self, repos: Sequence[str], owner: str, *, state: str = "all", updated_since: str | None = None,
        include_ended: bool = False, include_comments: bool = True,
    ) -> list[dict[str, Any]]:
        since = issue_since(state, updated_since)
        state = _GL_STATE_MAP[state]
        after = f"&updated_after={quote(since, safe='')}" if since else ""
        enc_owner = quote(owner, safe="")
        concurrent = not getattr(self, "self_hydrated_prs", False)

        def _list_repo(repo: str) -> list[dict[str, Any]]:
            endpoint = f"projects/{_encode_project(repo)}/issues?state={state}&labels=loop&assignee_username={enc_owner}&per_page=100{after}"
            raw_items = self._client.paginate_list(endpoint, max_pages=self._max_pages)
            matched: list[tuple[dict[str, Any], str]] = []
            parse_error: Exception | None = None
            for item in raw_items:
                try:
                    raw = _require_mapping(item, f"list_loop_issues({repo})")
                    norm = _normalize_gitlab_issue(repo, raw, comments=None)
                except Exception as exc:
                    parse_error = exc
                    break
                if is_owned_loop_issue(norm, owner) if include_ended else issue_visible_to_owner(norm, owner):
                    matched.append((norm, str(raw.get("web_url") or "")))
            if include_comments and matched:
                notes_lists = run_readonly_bounded(
                    matched,
                    lambda pair: self._fetch_notes(repo, pair[0]["number"], issue_web_url=pair[1]),
                    enabled=concurrent,
                )
                for (norm, _), fetched in zip(matched, notes_lists):
                    norm["comments"] = fetched
                    if norm["comments_count"] is None:
                        norm["comments_count"] = len(fetched)
            if parse_error is not None:
                raise parse_error
            return [norm for norm, _ in matched]

        repo_chunks = run_readonly_bounded(list(repos), _list_repo, enabled=concurrent)
        return [norm for chunk in repo_chunks for norm in chunk]

    def add_comment(
        self, issue_ref: str, body: str, *, author: str | None = None, created_at: str | None = None
    ) -> dict[str, Any]:
        del created_at
        repo, iid = parse_issue_ref(issue_ref)
        expected_owner, write_tok = self._ensure_write_owner_with_token(expected_owner=author)
        raw = self._client.write_json(
            "POST", f"projects/{_encode_project(repo)}/issues/{iid}/notes", json_body={"body": body},
            required_keys=("id",), pinned_token_override=write_tok,
        )
        assert raw is not None
        raw_id = raw.get("id")
        if not _is_strict_int(raw_id):
            raise ForgeNetworkError(f"GitLab add_comment returned non-integer note id: {raw_id!r}", sent=True)
        cid = int(raw_id)
        actual_author = _extract_username(raw.get("author"))
        if actual_author != expected_owner:
            raise ForgeAuthorMismatchError(
                f"GitLab 评论 #{cid} 落库作者 {actual_author!r} 与预期负责人 {expected_owner!r} 不一致（B7）",
                landed_comment_id=cid, expected_author=expected_owner, actual_author=actual_author,
            )
        return _normalize_gitlab_note(raw, fallback_url=f"{self.scheme}://{self.host}/{repo}/-/issues/{iid}#note_{cid}")

    def update_comment(self, issue_ref: str, comment_id: int, body: str) -> dict[str, Any]:
        repo, iid = parse_issue_ref(issue_ref)
        if not _is_strict_int(comment_id) or comment_id <= 0:
            raise ValueError(f"invalid comment_id: {comment_id!r}")
        _, write_tok = self._ensure_write_owner_with_token()
        raw = self._client.write_json(
            "PUT", f"projects/{_encode_project(repo)}/issues/{iid}/notes/{comment_id}",
            json_body={"body": body}, required_keys=("id",), pinned_token_override=write_tok,
        )
        assert raw is not None
        return _normalize_gitlab_note(raw, fallback_url=f"{self.scheme}://{self.host}/{repo}/-/issues/{iid}#note_{comment_id}")

    def update_issue(
        self, issue_ref: str, *, body: str | None = None, labels: Sequence[str] | None = None,
        state: str | None = None, closed_at: str | None = None, assignees: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        del closed_at
        repo, iid = parse_issue_ref(issue_ref)
        enc = _encode_project(repo)
        if state is not None and state not in ("open", "closed"):
            raise ValueError(f"invalid issue state: {state!r}")
        _, write_tok = self._ensure_write_owner_with_token()

        payload: dict[str, Any] = {}
        current_raw: Mapping[str, Any] | None = None
        did_intermediate_get = False
        if body is not None:
            payload["description"] = body
        if state is not None:
            payload["state_event"] = "close" if state == "closed" else "reopen"
        if assignees is not None:
            assignee_list = [u for u in assignees if isinstance(u, str) and u.strip()]
            payload["assignee_ids"] = [self._resolve_user_id(u, repo=repo) for u in assignee_list]
            if assignee_list:
                did_intermediate_get = True
        full_labels_csv: str | None = None
        used_delta_labels = False
        server_version: tuple[int, int] | None = None
        if labels is not None:
            current_raw = _require_mapping(self._client.get_json(f"projects/{enc}/issues/{iid}"), f"update_issue({issue_ref})")
            did_intermediate_get = True
            current_labels = _extract_labels(current_raw.get("labels"))
            to_add, to_remove = compute_loop_label_delta(current_labels, list(labels))
            if to_add or to_remove:
                full_labels_csv = _merge_loop_labels_csv(current_labels, to_add=to_add, to_remove=to_remove)
                with self._auth_lock:
                    supports_delta = self._supports_delta_labels
                if supports_delta is False:
                    payload["labels"] = full_labels_csv
                else:
                    server_version = self._get_server_version()
                    if server_version is not None and server_version < (12, 8):
                        payload["labels"] = full_labels_csv
                    else:
                        used_delta_labels = True
                        if to_add:
                            payload["add_labels"] = ",".join(to_add)
                        if to_remove:
                            payload["remove_labels"] = ",".join(to_remove)

        if payload:
            if did_intermediate_get:
                _, write_tok = self._ensure_write_owner_with_token()
            try:
                updated = self._client.write_json(
                    "PUT", f"projects/{enc}/issues/{iid}", json_body=payload, required_keys=("iid",),
                    pinned_token_override=write_tok,
                )
            except ForgeError as exc:
                is_pure_label_update = set(payload.keys()).issubset({"add_labels", "remove_labels"})
                if (
                    exc.code == "http_400"
                    and used_delta_labels
                    and server_version is None
                    and is_pure_label_update
                    and full_labels_csv is not None
                ):
                    _, write_tok = self._ensure_write_owner_with_token()
                    updated = self._client.write_json(
                        "PUT", f"projects/{enc}/issues/{iid}", json_body={"labels": full_labels_csv},
                        required_keys=("iid",), pinned_token_override=write_tok,
                    )
                    with self._auth_lock:
                        self._supports_delta_labels = False
                else:
                    raise
            assert updated is not None
            return _normalize_gitlab_issue(repo, updated, comments=[])
        if current_raw is None:
            current_raw = _require_mapping(self._client.get_json(f"projects/{enc}/issues/{iid}"), f"update_issue({issue_ref})")
        return _normalize_gitlab_issue(repo, current_raw, comments=[])

    def _get_raw_mr_with_headers(
        self, repo: str, iid: int, *, wait_checking: bool = False,
        before_retry: Callable[[], Any] | None = None,
        token_provider: Callable[[], str | None] | None = None,
    ) -> tuple[dict[str, Any] | None, Mapping[str, str]]:
        enc = _encode_project(repo)
        last_headers: Mapping[str, str] = {}
        for attempt in range(self._checking_retries + 1):
            mr_ep = f"projects/{enc}/merge_requests/{iid}?include_diverged_commits_count=true"
            token_args = {"pinned_token_override": token_provider} if token_provider is not None else {}
            resp = self._client.request(
                "GET", mr_ep, before_retry=before_retry, expected_json_type=Mapping,
                refresh_dedup=attempt > 0, skip_if_none_match=attempt > 0, **token_args,
            )
            if resp.status == 404:
                return None, resp.headers
            raw, last_headers = decode_get_json_response(
                "gitlab", resp, desc=f"get_mr({repo}!{iid})",
                secrets=self._client._secrets(token_provider) if token_provider is not None else self._client._secrets(),
            )
            if not isinstance(raw, Mapping) or not _is_strict_int(raw.get("iid")):
                raise ForgeNetworkError(f"GitLab MR detail invalid for {repo}!{iid}", sent=True)
            if not _is_same_project_mr(raw):
                return None, last_headers
            raw_state = str(raw.get("state") or "").strip().lower()
            ms = str(raw.get("merge_status") or "").strip().lower()
            dms = str(raw.get("detailed_merge_status") or "").strip().lower()
            if (
                wait_checking and attempt < self._checking_retries and raw_state in {"opened", "locked"}
                and (ms in _CHECKING_MERGE_STATUSES or dms in _CHECKING_DETAILED_STATUSES)
            ):
                self._retry_sleep(0.5)
                if before_retry is not None:
                    before_retry()
                continue
            return dict(raw), last_headers
        return None, last_headers  # pragma: no cover

    def _get_raw_mr(self, repo: str, iid: int, *, wait_checking: bool = False) -> dict[str, Any] | None:
        raw, _ = self._get_raw_mr_with_headers(repo, iid, wait_checking=wait_checking)
        return raw

    def find_prs(
        self, repo: str, *, head_branch: str | None = None, base_branch: str | None = None,
        pr_id: str | None = None, state: Literal["open", "closed", "merged", "all"] = "all",
    ) -> list[dict[str, Any]]:
        enc = _encode_project(repo)
        if state not in _GL_STATE_MAP:
            raise ValueError(f"invalid PR state filter: {state!r}")
        if pr_id is not None:
            try:
                pr_repo, iid = _parse_mr_id(pr_id)
            except ValueError:
                return []
            if pr_repo != repo:
                return []
            raw = self._get_raw_mr(repo, iid, wait_checking=False)
            if raw is None:
                return []
            norm = normalize_gitlab_mr(repo, raw)
            return [norm] if _matches_mr_filters(norm, head_branch=head_branch, base_branch=base_branch, state=state) else []

        gl_states = ("opened", "locked") if state == "open" else (_GL_STATE_MAP[state],)
        base_params = ["per_page=100"]
        if head_branch is not None:
            base_params.append(f"source_branch={quote(head_branch, safe='')}")
        if base_branch is not None:
            base_params.append(f"target_branch={quote(base_branch, safe='')}")
        matches: list[dict[str, Any]] = []
        seen_prs: set[str] = set()
        for gl_state in gl_states:
            query = "&".join([f"state={gl_state}", *base_params])
            for item in self._client.paginate_list(f"projects/{enc}/merge_requests?{query}", max_pages=self._max_pages):
                raw_item = _require_mapping(item, f"find_prs({repo})")
                if not _is_same_project_mr(raw_item):
                    continue
                norm = normalize_gitlab_mr(repo, raw_item)
                pr_key = str(norm["pr"])
                if pr_key in seen_prs:
                    continue
                if _matches_mr_filters(norm, head_branch=head_branch, base_branch=base_branch, state=state):
                    seen_prs.add(pr_key)
                    matches.append(norm)
        return matches

    def merge_branch_to_test(
        self, repo: str, *, source_branch: str, test_branch: str, expected_source_sha: str,
    ) -> TestMerge:
        from .forge_test_merge import prepare_remote_merge

        return prepare_remote_merge(
            self._client, self._repos_config, self._ensure_write_owner_with_token, repo,
            source_branch=source_branch, test_branch=test_branch, expected_source_sha=expected_source_sha,
        )

    def get_branch_head(self, repo: str, branch: str) -> str | None:
        if not is_valid_git_branch_name(branch):
            raise ValueError(f"非法分支 {branch!r}")
        validate_repo_slug("gitlab", repo)
        return read_branch_head(self._client, f"projects/{_encode_project(repo)}/repository/branches/{quote(branch, safe='')}", "id")

    def ensure_baseline_branch_result(
        self, repo: str, branch: str, *, base_branch: str | None = None,
    ) -> BaselineBranchResult:
        validate_baseline_branch(branch)
        project = f"projects/{_encode_project(repo)}"
        branches = f"{project}/repository/branches"
        lookup = f"{branches}/{quote(branch, safe='')}"
        existing = read_branch_head(self._client, lookup, "id")
        if existing is not None:
            return BaselineBranchResult(f"refs/heads/{branch}", existing, False)
        if base_branch is None:
            sha = read_default_branch_head(self._client, project, branches, "id")
        else:
            sha = self.get_branch_head(repo, base_branch)
            if sha is None:
                raise ForgeNotFoundError(f"仓库 {repo} 起点分支 {base_branch!r} 不存在")
        _, write_tok = self._ensure_write_owner_with_token()
        return create_baseline_ref(
            self._client, branches, {"branch": branch, "ref": sha},
            lookup=lookup, sha_key="id", response_field="name", expected=branch,
            pinned_token_override=write_tok,
        )

    def create_pr(
        self,
        repo: str,
        *,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str = "",
    ) -> dict[str, Any]:
        enc = _encode_project(repo)
        validate_create_pr_args(head_branch=head_branch, base_branch=base_branch, title=title, body=body)
        _, write_tok = self._ensure_write_owner_with_token()
        payload = {
            "source_branch": head_branch,
            "target_branch": base_branch,
            "title": title.strip(),
            "description": body,
        }
        raw = self._client.write_json(
            "POST", f"projects/{enc}/merge_requests", json_body=payload, required_keys=("iid",),
            pinned_token_override=write_tok,
        )
        assert raw is not None
        iid = raw.get("iid")
        if not _is_strict_int(iid) or int(iid) <= 0:
            raise ForgeNetworkError(f"GitLab create_pr returned invalid iid={iid!r} (delivery uncertain)", sent=True)
        iid_int = int(iid)
        if not _is_same_project_mr(raw):
            raise ForgeConflictError(f"GitLab create_pr 返回跨项目 MR，拒绝接受（expected repo={repo!r}）")
        pr = normalize_gitlab_mr(repo, raw)
        # GitLab 14.x may omit sha/diff_refs immediately after MR creation; run bounded reread via _get_raw_mr.
        if not pr["head"]:
            reread_attempts = max(1, self._checking_retries)
            for idx in range(reread_attempts):
                self._retry_sleep(0.25 * (idx + 1))
                try:
                    refreshed_raw = self._get_raw_mr(repo, iid_int, wait_checking=False)
                except ForgeError:
                    break
                if refreshed_raw is not None:
                    pr = normalize_gitlab_mr(repo, refreshed_raw)
                    if pr["head"]:
                        break
        if pr["head_branch"] != head_branch or pr["base_branch"] != base_branch:
            raise ForgeConflictError(
                f"GitLab create_pr 返回分支不符（got {pr['head_branch']!r}->{pr['base_branch']!r}, "
                f"expected {head_branch!r}->{base_branch!r}）"
            )
        if pr["state"] != "open" or pr["draft"] is True:
            raise ForgeConflictError(
                f"GitLab create_pr 返回非预期状态（state={pr['state']!r}, draft={pr['draft']!r}）"
            )
        return pr

    def _resolve_mr_detail(
        self, issue_ref: str, unit_attempt_key: str, *, repo: str | None = None,
        branch: str | None = None, base_branch: str | None = None, pr_id: str | None = None,
    ) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None]:
        del unit_attempt_key
        issue_repo, _ = parse_issue_ref(issue_ref)
        target_repo = repo or (extract_pr_repo(pr_id) if pr_id else "") or issue_repo
        validate_repo_slug("gitlab", target_repo)

        if pr_id is not None:
            try:
                pr_repo, iid = _parse_mr_id(pr_id)
            except ValueError:
                return target_repo, None, None
            if pr_repo != target_repo:
                return target_repo, None, None
        else:
            if branch is None:
                return target_repo, None, None
            matches = self.find_prs(target_repo, head_branch=branch, base_branch=base_branch, state="all")
            if not matches:
                return target_repo, None, None
            if len(matches) > 1:
                return target_repo, {"error": AMBIGUOUS_PR_ERROR, "candidates": matches}, None
            _, iid = _parse_mr_id(str(matches[0]["pr"]))

        raw = self._get_raw_mr(target_repo, iid, wait_checking=True)
        if raw is None:
            return target_repo, None, None
        norm = normalize_gitlab_mr(target_repo, raw)
        if not _matches_mr_filters(norm, head_branch=branch, base_branch=base_branch):
            return target_repo, None, None
        return target_repo, norm, raw

    def get_pr(
        self, issue_ref: str, unit_attempt_key: str, *, repo: str | None = None,
        branch: str | None = None, base_branch: str | None = None, pr_id: str | None = None,
    ) -> dict[str, Any] | None:
        _, norm, _ = self._resolve_mr_detail(
            issue_ref, unit_attempt_key, repo=repo, branch=branch, base_branch=base_branch, pr_id=pr_id
        )
        return norm

    def _is_branch_protected(self, repo: str, branch_name: str) -> bool | None:
        if not branch_name:
            return None
        try:
            rules = self._client.paginate_list(
                f"projects/{_encode_project(repo)}/protected_branches?per_page=100", max_pages=self._max_pages
            )
        except ForgeAuthError:
            try:
                branch = self._client.get_json(
                    f"projects/{_encode_project(repo)}/repository/branches/{quote(branch_name, safe='')}",
                    expected_status=200,
                )
            except (ForgeAuthError, ForgeNotFoundError):
                return None
            if not isinstance(branch, Mapping) or branch.get("name") != branch_name:
                return None
            protected = branch.get("protected")
            return protected if isinstance(protected, bool) else None
        except ForgeNotFoundError:
            return None
        for rule in rules:
            if not isinstance(rule, Mapping):
                return None
            pattern = rule.get("name")
            if not isinstance(pattern, str) or not pattern:
                return None
            if branch_name == pattern or fnmatch.fnmatchcase(branch_name, pattern):
                return True
        return False

    def _hydrate_pipeline(self, enc: str, iid: int, raw_mr: Mapping[str, Any]) -> dict[str, Any] | None:
        raw_hp = raw_mr.get("head_pipeline")
        if isinstance(raw_hp, Mapping):
            return dict(raw_hp)
        mr_pipes = self._client.paginate_list(f"projects/{enc}/merge_requests/{iid}/pipelines?per_page=100", max_pages=self._max_pages)
        valid = [dict(p) for p in mr_pipes if isinstance(p, Mapping) and _is_strict_int(p.get("id"))]
        return max(valid, key=lambda p: int(p["id"])) if valid else None

    def check_pr_required_ci_verdict(
        self, issue_ref: str, unit_attempt_key: str, *, repo: str | None = None,
        branch: str | None = None, pr_id: str | None = None, allow_no_ci: bool | None = None,
    ) -> PrCiVerdict:
        resolved_repo, mr_norm, raw_mr = self._resolve_mr_detail(
            issue_ref, unit_attempt_key, repo=repo, branch=branch, pr_id=pr_id
        )
        if mr_norm is None:
            return PrCiVerdict(False, "找不到 PR", f"平台上找不到 {unit_attempt_key} 对应的目标 PR", "deterministic_non_pass")
        if mr_norm.get("error"):
            return PrCiVerdict(False, "找不到 PR", str(mr_norm["error"]), "deterministic_non_pass")
        assert raw_mr is not None

        resolved_pr_id = str(mr_norm["pr"])
        _, iid = _parse_mr_id(resolved_pr_id)
        enc = _encode_project(resolved_repo)
        head_sha, base_branch = str(mr_norm.get("head") or ""), str(mr_norm.get("base_branch") or "")
        if not head_sha:
            return PrCiVerdict(False, "缺必需的 CI 结果", f"{resolved_pr_id} 缺少 head SHA", "status_unverifiable")
        repo_cfg = lookup_repo_config(self._repos_config, resolved_repo)
        eff_allow_no_ci = allow_no_ci is not False and repo_cfg.get("allow_no_ci") is True and not repo_cfg.get("required_ci")
        req_ci = required_ci_names(repo_cfg.get("required_ci"))

        dms = mr_norm.get("_gitlab_detailed_merge_status")
        required = bool(req_ci or dms == "ci_must_pass")
        protected = self._is_branch_protected(resolved_repo, base_branch)
        if protected is None:
            return ci_verdict(
                mr_norm, (False, "缺必需的 CI 结果", f"{resolved_pr_id} 分支保护策略不可验证"),
                protected=None, required=required, unverifiable=True,
            )
        head_pipeline = self._hydrate_pipeline(enc, iid, raw_mr)
        if head_pipeline is None:
            if dms == "ci_still_running":
                result = False, CI_PENDING_REASON, f"{resolved_pr_id} CI 运行中（{dms}）"
            elif dms == "ci_must_pass":
                result = False, "缺必需的 CI 结果", f"{resolved_pr_id} 要求流水线通过（{dms}）"
            else:
                result = evaluate_gitlab_ci(
                    pr_id=resolved_pr_id, head_sha=head_sha, head_pipeline=None, jobs=(),
                    required_ci=req_ci, allow_no_ci=eff_allow_no_ci, base_branch_protected=protected,
                )
            verdict = ci_verdict(mr_norm, result, protected=protected, required=required, no_pipeline=True)
            if unit_attempt_key.startswith("mainline:"):
                return bind_head_time(self._client, verdict, f"projects/{enc}/repository/commits/{quote(head_sha, safe='')}")
            return verdict

        pid = head_pipeline.get("id")
        if not _is_strict_int(pid):
            return ci_verdict(
                mr_norm, (False, "缺必需的 CI 结果", f"{resolved_pr_id} 流水线缺少整数 id"),
                protected=protected, required=required, unverifiable=True,
            )
        pid_int = int(pid)
        if not str(head_pipeline.get("source") or "").strip():
            detail = self._client.get_json(f"projects/{enc}/pipelines/{pid_int}")
            if isinstance(detail, Mapping):
                head_pipeline = {**head_pipeline, **detail}

        p_sha, p_ref = str(head_pipeline.get("sha") or ""), str(head_pipeline.get("ref") or "").strip()
        p_source = str(head_pipeline.get("source") or "").strip().lower()
        p_status = str(head_pipeline.get("status") or "").strip().lower()
        commit_parents: list[str] | None = None
        allow_parent_lookup = p_source == "merge_request_event" or (
            p_source == "" and _is_gitlab14_merged_results_ref(p_ref, iid)
        )
        if head_sha and p_sha and p_sha != head_sha and allow_parent_lookup:
            try:
                commit_obj = self._client.get_json(f"projects/{enc}/repository/commits/{quote(p_sha, safe='')}")
            except ForgeNotFoundError:
                commit_obj = None
            if isinstance(commit_obj, Mapping) and isinstance(commit_obj.get("parent_ids"), list):
                commit_parents = [str(x) for x in commit_obj["parent_ids"] if isinstance(x, str)]

        jobs, bridges = [], []
        if _pipeline_sha_matches(head_sha, p_sha, p_source, commit_parents, pipeline_ref=p_ref, mr_iid=iid) and p_status not in _FAILED_STATUSES:
            jobs = self._client.paginate_list(f"projects/{enc}/pipelines/{pid_int}/jobs?per_page=100", max_pages=self._max_pages)
            try:
                bridges = self._client.paginate_list(f"projects/{enc}/pipelines/{pid_int}/bridges?per_page=100", max_pages=self._max_pages)
            except ForgeNotFoundError:
                bridges = []

        result = evaluate_gitlab_ci(
            pr_id=resolved_pr_id, head_sha=head_sha, head_pipeline=head_pipeline, jobs=jobs, bridges=bridges,
            required_ci=req_ci, allow_no_ci=eff_allow_no_ci, pipeline_commit_parents=commit_parents, mr_iid=iid,
        )
        return ci_verdict(mr_norm, result, protected=protected, required=required)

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
        enc = _encode_project(repo)
        validate_create_mainline_pr_args(head_branch=head_branch, base_branch=base_branch, title=title, body=body)
        self._ensure_write_owner()
        proj_meta = self._client.get_json(f"projects/{enc}")
        platform_default = str(proj_meta.get("default_branch") or "").strip() if isinstance(proj_meta, Mapping) else ""
        default_branch = run_stage1_read(
            lambda: resolve_mainline_branch(self, repo, platform_default, allowed_base_branch)
        )
        if not default_branch or base_branch != default_branch:
            raise ForgeConflictError(
                f"GitLab create_mainline_pr 目标分支 {base_branch!r} 必须等于仓库默认分支 {default_branch!r}"
            )
        _, write_tok = self._ensure_write_owner_with_token()
        payload = {
            "source_branch": head_branch,
            "target_branch": base_branch,
            "title": title.strip(),
            "description": body,
        }
        raw = self._client.write_json(
            "POST", f"projects/{enc}/merge_requests", json_body=payload, required_keys=("iid",),
            pinned_token_override=write_tok,
        )
        assert raw is not None
        iid = raw.get("iid")
        if not _is_strict_int(iid) or int(iid) <= 0:
            raise ForgeNetworkError(f"GitLab create_mainline_pr returned invalid iid={iid!r} (delivery uncertain)", sent=True)
        iid_int = int(iid)
        if not _is_same_project_mr(raw):
            raise ForgeConflictError(f"GitLab create_mainline_pr 返回跨项目 MR，拒绝接受（expected repo={repo!r}）")
        if not str(raw.get("sha") or "").strip():
            reread = self._get_raw_mr(repo, iid_int, wait_checking=False)
            if isinstance(reread, Mapping) and _is_same_project_mr(reread):
                raw = dict(reread)
        mr = normalize_gitlab_mr(repo, raw)
        if mr["head_branch"] != head_branch or mr["base_branch"] != base_branch:
            raise ForgeConflictError(
                f"GitLab create_mainline_pr 分支不匹配：期望 {head_branch!r} -> {base_branch!r}，"
                f"实际 {mr['head_branch']!r} -> {mr['base_branch']!r}"
            )
        return mr

    def is_pr_merged(
        self, issue_ref: str, unit_attempt_key: str, *, repo: str | None = None,
        branch: str | None = None, pr_id: str | None = None,
    ) -> bool:
        pr = self.get_pr(issue_ref, unit_attempt_key, repo=repo, branch=branch, pr_id=pr_id)
        return bool(isinstance(pr, dict) and not pr.get("error") and pr.get("state") == "merged" and pr.get("merged"))

    def close_pr(
        self, issue_ref: str, unit_attempt_key: str, *, repo: str | None = None,
        pr_id: str | None = None, branch: str | None = None, reason: str = "",
    ) -> ClosePrResult:
        self._ensure_write_owner()
        issue_repo, _ = parse_issue_ref(issue_ref)
        fallback_repo = repo or (extract_pr_repo(pr_id) if pr_id else "") or issue_repo

        def _res(status: ClosePrStatus, pid_str: str, repo_str: str, detail: str, *, closed: bool = False) -> ClosePrResult:
            return ClosePrResult(closed=closed, status=status, pr_id=pid_str, repo=repo_str, detail=detail)

        pr = self.get_pr(issue_ref, unit_attempt_key, repo=repo, branch=branch, pr_id=pr_id)
        if pr is None:
            return _res("not_found", pr_id or "", fallback_repo, "MR not found")
        if pr.get("error"):
            raise ForgeConflictError(str(pr["error"]))

        resolved_repo, resolved_pr_id = str(pr.get("repo") or fallback_repo), str(pr.get("pr") or pr_id or "")
        if pr.get("state") == "merged" or pr.get("merged") is True:
            return _res("already_merged", resolved_pr_id, resolved_repo, "MR already merged")
        if pr.get("state") == "closed":
            return _res("already_closed", resolved_pr_id, resolved_repo, "MR already closed")

        _, iid = _parse_mr_id(resolved_pr_id)
        enc = _encode_project(resolved_repo)
        _, write_tok = self._ensure_write_owner_with_token()
        try:
            updated_raw = self._client.write_json(
                "PUT", f"projects/{enc}/merge_requests/{iid}", json_body={"state_event": "close"},
                required_keys=("iid", "state"), pinned_token_override=write_tok,
            )
        except ForgeConflictError:
            reread = self._get_raw_mr(resolved_repo, iid, wait_checking=False)
            if reread is None:
                return _res("not_found", resolved_pr_id, resolved_repo, "MR not found on reread")
            reread_state = normalize_gitlab_mr(resolved_repo, reread)["state"]
            if reread_state == "merged":
                return _res("already_merged", resolved_pr_id, resolved_repo, "MR merged concurrently")
            if reread_state == "closed":
                return _res("already_closed", resolved_pr_id, resolved_repo, "MR closed concurrently")
            raise

        assert updated_raw is not None
        updated_state = normalize_gitlab_mr(resolved_repo, updated_raw)["state"]
        if updated_state == "merged":
            return _res("already_merged", resolved_pr_id, resolved_repo, "MR already merged")
        if updated_state != "closed":
            raise ForgeConflictError(f"GitLab close_pr expected state='closed', got {updated_state!r}")
        return _res("closed", resolved_pr_id, resolved_repo, reason, closed=True)

    def carry_over_pr(
        self, issue_ref: str, from_ua_key: str, to_ua_key: str, *, repo: str | None = None, branch: str | None = None
    ) -> dict[str, Any] | None:
        del to_ua_key
        if not repo or not branch:
            return None
        pr = self.get_pr(issue_ref, from_ua_key, repo=repo, branch=branch)
        return pr if (isinstance(pr, dict) and not pr.get("error") and pr.get("state") == "open") else None

    def inspect_baseline_integrity(
        self, repo: str, baseline_branch: str, *, anchor_sha: str | None = None,
        expected_commits: Sequence[str] = (), expected_landed_commits: Sequence[str] = (),
        known_merged_prs: Sequence[str] = (),
        require_anchor: bool = True, target_ref: str | None = None,
        base_branch: str | None = None, release_branch: str | None = None,
    ) -> dict[str, Any]:
        from .baseline_probe import inspect_gitlab_baseline_integrity
        return inspect_gitlab_baseline_integrity(
            self._client, repo, baseline_branch, anchor_sha=anchor_sha,
            expected_commits=expected_commits, expected_landed_commits=expected_landed_commits,
            known_merged_prs=known_merged_prs,
            max_pages=self._max_pages, require_anchor=require_anchor, target_ref=target_ref,
            base_branch=base_branch, release_branch=release_branch,
        )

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
        from .baseline_probe import inspect_gitlab_mainline_landing
        return inspect_gitlab_mainline_landing(
            self._client,
            repo,
            baseline_branch,
            anchor_sha=anchor_sha,
            required_stage_commits=required_stage_commits,
            latest_stage_merged_at=latest_stage_merged_at,
            expected_baseline_tip=expected_baseline_tip,
            max_pages=self._max_pages,
            target_branch=target_branch,
        )

    def _probe_server_date_for_mr(self, repo: str, iid: int) -> tuple[int | None, bool]:
        enc = _encode_project(repo)
        resp = self._client.request("GET", f"projects/{enc}/merge_requests/{iid}", expected_json_type=Mapping)
        if resp.status == 404:
            return parse_server_date_second(resp.headers), False
        raw, headers = decode_get_json_response(
            "gitlab", resp, desc="merge date probe", secrets=self._client._secrets()
        )
        if not isinstance(raw, Mapping) or not _is_same_project_mr(raw):
            return parse_server_date_second(headers), False
        return parse_server_date_second(headers), True

    def _resolve_merge_method(
        self, repo: str, *, requested_merge_method: str | None = None, preserve_dual_parent: bool = False,
    ) -> str | None:
        return resolve_merge_method_policy(
            "gitlab", repo, self._repos_config, cli_merge_method=requested_merge_method,
            preserve_dual_parent=preserve_dual_parent,
        )

    def inspect_unmerged_default_branch_ancestor(
        self, repo: str, *, head_sha: str, base_branch: str,
        upstream_branches: Sequence[str] | None = None, accepted_branches: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        from .baseline_probe import inspect_remote_default_ancestor
        return inspect_remote_default_ancestor(
            self._client, repo, head_sha, base_branch, gitlab=True,
            upstream_branches=upstream_branches, accepted_branches=accepted_branches,
        )

    def merge_pr(
        self, issue_ref: str, unit_attempt_key: str, *, repo: str, pr_id: str,
        expected_head: str, expected_base_branch: str, allow_auto_merge: bool = False, allow_merge_queue: bool = False,
        merge_method: str | None = None,
        preserve_dual_parent: bool = False,
    ) -> MergeResult:
        iid, local_err = validate_merge_local_invariants(
            "gitlab", repo=repo, pr_id=pr_id, expected_head=expected_head,
            expected_base_branch=expected_base_branch, allow_auto_merge=allow_auto_merge,
            allow_merge_queue=allow_merge_queue, parse_pr_id=_try_parse_mr_id,
        )
        if local_err is not None:
            return local_err
        assert iid is not None
        # Validate local repo lock / CLI override / GitLab rebase rejection before any remote request.
        resolved_merge_method = self._resolve_merge_method(repo, requested_merge_method=merge_method, preserve_dual_parent=preserve_dual_parent)

        def _res(status: MergeStatus, detail: str = "", *, merged: bool = False, head: str = expected_head, base: str = expected_base_branch) -> MergeResult:
            return make_merge_result(status, pr_id=pr_id, repo=repo, head=head, base_branch=base, detail=detail, merged=merged)

        # Stage-1: B7 identity, version probe, B1 critical-comment server-Date boundary wait, then final pre-merge GET.
        owner, verified_token = run_stage1_read(self._ensure_write_owner_with_token)
        active_token: list[str | None] = [verified_token]
        recheck_merge_owner = _make_merge_owner_recheck(self, owner, active_token)
        server_version = run_stage1_read(
            lambda: self._get_server_version(
                before_retry=recheck_merge_owner, token_provider=lambda: active_token[0]
            )
        )
        max_critical_sec, exists = prepare_merge_server_date_window(
            issue_ref=issue_ref,
            unit_attempt_key=unit_attempt_key,
            issue_owner=merge_issue_owner(issue_ref, self._issue_owner_resolver, self._issue_owner or owner),
            forge=self,
            fetch_issue=self._issue_fetcher if self._issue_fetcher is not None else self.get_issue,
            probe_target=lambda: self._probe_server_date_for_mr(repo, iid),
            sleep_fn=self._retry_sleep,
            recheck_unpinned_owner=recheck_merge_owner,
        )
        if not exists:
            return _res("not_found", f"MR not found: {pr_id}")

        # Final pre-merge GET (zero wait between final GET and Stage-2 PUT; rechecks on unpinned or concurrent refresh)
        raw_mr, final_headers = run_stage1_read(
            lambda: self._get_raw_mr_with_headers(
                repo, iid, wait_checking=True, before_retry=recheck_merge_owner,
                token_provider=lambda: active_token[0],
            )
        )
        if raw_mr is None:
            return _res("not_found", f"MR not found: {pr_id}")
        assert_final_get_after_critical_second(final_headers, max_critical_sec)

        pr = normalize_gitlab_mr(repo, raw_mr)
        actual_head, actual_base = str(pr["head"]), str(pr["base_branch"])
        raw_state = str(pr.get("_gitlab_raw_state") or "")
        dms = str(pr.get("_gitlab_detailed_merge_status") or "").strip().lower()
        if pr["pr"] != pr_id:
            return _res("pr_mismatch", f"fetched MR {pr['pr']!r} != {pr_id!r}", head=actual_head, base=actual_base)
        if raw_state not in {"opened", "locked"}:
            return _res("not_open", f"MR state is {raw_state or pr['state']!r}", head=actual_head, base=actual_base)
        if raw_state == "locked":
            return _res("queued_or_deferred", "MR is currently locked for merge", head=actual_head, base=actual_base)
        if actual_base != expected_base_branch or not actual_base.startswith("loop/"):
            return _res("base_mismatch", f"MR target_branch {actual_base!r} != {expected_base_branch!r}", head=actual_head, base=actual_base)
        if actual_head != expected_head:
            return _res("head_mismatch", f"MR sha {actual_head!r} != {expected_head!r}", head=actual_head, base=actual_base)
        if pr["conflict"]:
            return _res("conflict", "MR has merge conflicts", head=actual_head, base=actual_base)
        if pr["draft"]:
            return _res("failed", "MR is draft/WIP", head=actual_head, base=actual_base)
        if dms == "merge_train_must_be_used":
            return _res("rejected_auto_merge_or_queue", "GitLab MR requires merge train", head=actual_head, base=actual_base)
        if pr["auto_merge"] or pr["queued"]:
            return _res("queued_or_deferred", "MR has auto-merge/MWPS or merge train active", head=actual_head, base=actual_base)

        # Stage-2: Direct REST PUT projects/{enc}/merge_requests/{iid}/merge (NEVER `glab mr merge`)
        enc = _encode_project(repo)
        put_token = run_stage1_read(lambda: self._acquire_verified_merge_put_token(active_token))
        secrets = self._client._secrets(put_token)
        merge_body = self._build_merge_request_body(expected_head, resolved_merge_method, server_version)
        resp = self._client.request(
            "PUT", f"projects/{enc}/merge_requests/{iid}/merge",
            json_body=merge_body,
            pinned_token_override=put_token,
        )
        if resp.status is None or resp.status in (401, 403, 429) or (500 <= resp.status <= 599):
            raise classify_http_error("gitlab", resp, secrets=secrets)
        if resp.status == 404:
            return _res("not_found", extract_error_message(resp, secrets) or f"MR not found: {pr_id}", head=actual_head, base=actual_base)
        if resp.status == 202:
            if resp.returncode != 0:
                raise ForgeNetworkError(redact_secrets(f"gitlab merge_pr HTTP 202 exited {resp.returncode}: {resp.stderr.strip()}", secrets), sent=True)
            return _res("queued_or_deferred", extract_error_message(resp, secrets) or "merge queued (HTTP 202)", head=actual_head, base=actual_base)
        if 200 <= resp.status < 300:
            if resp.returncode != 0:
                raise ForgeNetworkError(redact_secrets(f"gitlab merge_pr HTTP {resp.status} exited {resp.returncode}: {resp.stderr.strip()}", secrets), sent=True)
            body = resp.body_json
            raw_resp_state = body.get("state") if isinstance(body, Mapping) else None
            if not isinstance(body, Mapping) or not isinstance(raw_resp_state, str) or not raw_resp_state.strip():
                raise ForgeNetworkError(redact_secrets(f"gitlab merge_pr HTTP {resp.status} missing 'state' key (delivery uncertain)", secrets), sent=True)
            r_state = raw_resp_state.strip().lower()
            r_head = str(body.get("sha") or actual_head)
            r_base = str(body.get("target_branch") or actual_base)
            if r_state == "merged":
                is_sq = bool(body.get("squash") is True) or resolved_merge_method == "squash"
                raw_sq = body.get("squash_commit_sha")
                raw_mg = body.get("merge_commit_sha")
                sq_sha = str(raw_sq).strip() if raw_sq is not None else ""
                mg_sha = str(raw_mg).strip() if raw_mg is not None else ""
                landed = _resolve_gitlab_merged_landed_sha(
                    is_squash=is_sq, squash_commit_sha=sq_sha, merge_commit_sha=mg_sha, head_sha=r_head
                )
                tip = mg_sha or sq_sha or landed
                return make_merge_result(
                    "merged",
                    pr_id=pr_id,
                    repo=repo,
                    head=r_head,
                    base_branch=r_base,
                    detail="merged",
                    merged=True,
                    landed_sha=landed,
                    baseline_tip_sha=tip,
                    merge_method=resolved_merge_method or ("squash" if is_sq else ""),
                )
            if r_state == "opened" and (body.get("auto_merge_enabled") or body.get("auto_merge") or body.get("merge_when_pipeline_succeeds")):
                return _res("queued_or_deferred", "GitLab MR deferred with auto_merge/MWPS", head=r_head, base=r_base)
            if r_state == "locked":
                return _res("unknown_outcome", "GitLab MR entered transitional locked state", head=r_head, base=r_base)
            return _res("unknown_outcome", f"GitLab merge_pr returned unexpected state={r_state!r}", head=r_head, base=r_base)

        if resp.status in (405, 406, 409, 422):
            # Stage-3: Wrapped diagnostic re-read (timeout never erases definitive rejection)
            err_msg = extract_error_message(resp, secrets)
            reread_pr: dict[str, Any] | None = None
            reread_raw: dict[str, Any] | None = None
            try:
                reread_raw = self._get_raw_mr(repo, iid, wait_checking=False)
                if reread_raw is not None:
                    reread_pr = normalize_gitlab_mr(repo, reread_raw)
            except ForgeError:
                reread_pr, reread_raw = None, None
            return classify_merge_rejection(
                "gitlab", http_status=resp.status, err_msg=err_msg, repo=repo, pr_id=pr_id,
                expected_head=expected_head, expected_base_branch=expected_base_branch,
                reread_pr=reread_pr, reread_raw=reread_raw, preserve_dual_parent=preserve_dual_parent,
            )

        raise classify_http_error("gitlab", resp, secrets=secrets)

    def update_mainline_pr_branch(
        self,
        repo: str,
        pr_id: str,
        *,
        expected_head: str,
        expected_base_branch: str,
        allowed_base_branch: str | None = None,
    ) -> dict[str, Any]:
        validate_repo_slug("gitlab", repo)
        clean_head = (expected_head or "").strip()
        if not re.fullmatch(r"[0-9a-fA-F]{40}", clean_head):
            raise ValueError(f"expected_head 必须为 40 位完整提交号，收到 {expected_head!r}")
        clean_base = (expected_base_branch or "").strip()
        if not clean_base or clean_base.startswith("loop/"):
            raise ValueError(f"expected_base_branch 必须为非 loop/* 默认主干分支，收到 {expected_base_branch!r}")
        if allowed_base_branch is not None and clean_base != resolve_mainline_branch(self, repo, "", allowed_base_branch):
            raise ForgeConflictError(f"目标分支 {clean_base!r} 与授权发布分支不一致")
        raise ForgeError(
            f"GitLab REST API 无非变基双亲 MR update-branch 接口（严禁调用改写 loop/* 历史的 /rebase，{pr_id}）；"
            "请由搭档记问题（triage: 修）转入 3.修 独立工作树正向合并最新默认主干，并以 --merge-method merge 合回 loop/*",
            code="unsupported_update_branch",
            retryable=False,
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
        iid, local_err = validate_mainline_merge_local_invariants(
            "gitlab", repo=repo, pr_id=pr_id, expected_head=expected_head,
            expected_base_branch=expected_base_branch, allow_auto_merge=allow_auto_merge,
            allow_merge_queue=allow_merge_queue, parse_pr_id=_try_parse_mr_id,
        )
        if local_err is not None:
            return local_err
        assert iid is not None
        resolved_merge_method = self._resolve_merge_method(repo, requested_merge_method=merge_method)

        def _res(status: MergeStatus, detail: str = "", *, merged: bool = False, head: str = expected_head, base: str = expected_base_branch) -> MergeResult:
            return make_merge_result(status, pr_id=pr_id, repo=repo, head=head, base_branch=base, detail=detail, merged=merged)

        owner, verified_token = run_stage1_read(self._ensure_write_owner_with_token)
        active_token: list[str | None] = [verified_token]
        recheck_merge_owner = _make_merge_owner_recheck(self, owner, active_token)
        server_version = run_stage1_read(
            lambda: self._get_server_version(
                before_retry=recheck_merge_owner, token_provider=lambda: active_token[0]
            )
        )
        enc_proj = _encode_project(repo)
        proj_meta = run_stage1_read(lambda: self._client.get_json(f"projects/{enc_proj}"))
        platform_default = str(proj_meta.get("default_branch") or "").strip() if isinstance(proj_meta, Mapping) else ""
        default_branch = run_stage1_read(
            lambda: resolve_mainline_branch(self, repo, platform_default, allowed_base_branch)
        )
        if not default_branch or expected_base_branch != default_branch:
            return _res("base_mismatch", f"主干目标分支 {expected_base_branch!r} != 默认分支 {default_branch!r}")
        max_critical_sec, exists = prepare_mainline_merge_server_date_window(
            issue_ref=issue_ref,
            confirm_cid=confirm_cid,
            issue_owner=merge_issue_owner(issue_ref, self._issue_owner_resolver, self._issue_owner or owner),
            forge=self,
            fetch_issue=self._issue_fetcher if self._issue_fetcher is not None else self.get_issue,
            probe_target=lambda: self._probe_server_date_for_mr(repo, iid),
            sleep_fn=self._retry_sleep,
            recheck_unpinned_owner=recheck_merge_owner,
        )
        if not exists:
            return _res("not_found", f"MR not found: {pr_id}")

        raw_mr, final_headers = run_stage1_read(
            lambda: self._get_raw_mr_with_headers(
                repo, iid, wait_checking=True, before_retry=recheck_merge_owner,
                token_provider=lambda: active_token[0],
            )
        )
        if raw_mr is None:
            return _res("not_found", f"MR not found: {pr_id}")
        assert_final_get_after_critical_second(final_headers, max_critical_sec)

        pr = normalize_gitlab_mr(repo, raw_mr)
        actual_head, actual_base = str(pr["head"]), str(pr["base_branch"])
        raw_state = str(pr.get("_gitlab_raw_state") or "")
        dms = str(pr.get("_gitlab_detailed_merge_status") or "").strip().lower()
        if pr["pr"] != pr_id:
            return _res("pr_mismatch", f"fetched MR {pr['pr']!r} != {pr_id!r}", head=actual_head, base=actual_base)
        if raw_state not in {"opened", "locked"}:
            return _res("not_open", f"MR state is {raw_state or pr['state']!r}", head=actual_head, base=actual_base)
        if raw_state == "locked":
            return _res("queued_or_deferred", "MR is currently locked for merge", head=actual_head, base=actual_base)
        if not str(pr.get("head_branch") or "").startswith("loop/"):
            return _res("failed", f"主干 MR 源分支必须以 loop/ 开头，收到 {pr.get('head_branch')!r}", head=actual_head, base=actual_base)
        if actual_base != expected_base_branch or actual_base.startswith("loop/"):
            return _res("base_mismatch", f"MR target_branch {actual_base!r} != {expected_base_branch!r}", head=actual_head, base=actual_base)
        if actual_head != expected_head:
            return _res("head_mismatch", f"MR sha {actual_head!r} != {expected_head!r}", head=actual_head, base=actual_base)
        if pr["draft"]:
            return _res("failed", "MR is draft/WIP", head=actual_head, base=actual_base)
        if dms == "merge_train_must_be_used":
            return _res("rejected_auto_merge_or_queue", "GitLab MR requires merge train", head=actual_head, base=actual_base)
        if pr["auto_merge"] or pr["queued"]:
            return _res("queued_or_deferred", "MR has auto-merge/MWPS or merge train active", head=actual_head, base=actual_base)
        hit_ac = find_pr_auto_close_match(str(pr.get("title") or "")) or find_pr_auto_close_match(str(pr.get("body") or ""))
        if hit_ac is not None:
            return _res("failed", f"MR 标题/正文包含自动关单关键词 {hit_ac!r}，拒绝合入主干", head=actual_head, base=actual_base)
        if dms in {"ci_still_running", "ci_must_pass"}:
            return make_merge_result(
                "failed", pr_id=pr_id, repo=repo, head=actual_head, base_branch=actual_base,
                detail=f"主干 MR {pr_id} 写前 CI 未通过（{dms}），未发送合并请求",
                merge_state=dms,
            )
        final_merge_state, final_conflict_files = classify_mainline_pr_merge_state(pr)
        if final_merge_state == "conflict":
            return make_merge_result(
                "conflict", pr_id=pr_id, repo=repo, head=actual_head, base_branch=actual_base,
                detail="MR has merge conflicts", merge_state="conflict", conflict_files=final_conflict_files,
            )
        if final_merge_state == "behind":
            return make_merge_result(
                "failed", pr_id=pr_id, repo=repo, head=actual_head, base_branch=actual_base,
                detail=f"主干 MR {pr_id} 落后于默认主干 {expected_base_branch}（merge_state=behind），禁止发送合并请求",
                merge_state="behind",
            )
        if final_merge_state == "unknown":
            return make_merge_result(
                "failed", pr_id=pr_id, repo=repo, head=actual_head, base_branch=actual_base,
                detail=f"主干 MR {pr_id} 可合并状态仍在平台异步计算中（merge_state=unknown），禁止发送合并请求",
                merge_state="unknown",
            )

        enc = _encode_project(repo)
        put_token = run_stage1_read(lambda: self._acquire_verified_merge_put_token(active_token))
        secrets = self._client._secrets(put_token)
        merge_body = self._build_merge_request_body(expected_head, resolved_merge_method, server_version)
        resp = self._client.request(
            "PUT", f"projects/{enc}/merge_requests/{iid}/merge",
            json_body=merge_body,
            pinned_token_override=put_token,
        )
        if resp.status is None or resp.status in (401, 403, 429) or (500 <= resp.status <= 599):
            raise classify_http_error("gitlab", resp, secrets=secrets)
        if resp.status == 404:
            return _res("not_found", extract_error_message(resp, secrets) or f"MR not found: {pr_id}", head=actual_head, base=actual_base)
        if resp.status == 202:
            if resp.returncode != 0:
                raise ForgeNetworkError(redact_secrets(f"gitlab merge_mainline_pr HTTP 202 exited {resp.returncode}: {resp.stderr.strip()}", secrets), sent=True)
            return _res("queued_or_deferred", extract_error_message(resp, secrets) or "merge queued (HTTP 202)", head=actual_head, base=actual_base)
        if 200 <= resp.status < 300:
            if resp.returncode != 0:
                raise ForgeNetworkError(redact_secrets(f"gitlab merge_mainline_pr HTTP {resp.status} exited {resp.returncode}: {resp.stderr.strip()}", secrets), sent=True)
            body = resp.body_json
            raw_resp_state = body.get("state") if isinstance(body, Mapping) else None
            if not isinstance(body, Mapping) or not isinstance(raw_resp_state, str) or not raw_resp_state.strip():
                raise ForgeNetworkError(redact_secrets(f"gitlab merge_mainline_pr HTTP {resp.status} missing 'state' key (delivery uncertain)", secrets), sent=True)
            r_state = raw_resp_state.strip().lower()
            r_head = str(body.get("sha") or actual_head)
            r_base = str(body.get("target_branch") or actual_base)
            if r_state == "merged":
                is_sq = bool(body.get("squash") is True) or resolved_merge_method == "squash"
                raw_sq = body.get("squash_commit_sha")
                raw_mg = body.get("merge_commit_sha")
                sq_sha = str(raw_sq).strip() if raw_sq is not None else ""
                mg_sha = str(raw_mg).strip() if raw_mg is not None else ""
                landed = _resolve_gitlab_merged_landed_sha(
                    is_squash=is_sq, squash_commit_sha=sq_sha, merge_commit_sha=mg_sha, head_sha=r_head
                )
                merged_at = str(body.get("merged_at") or "").strip()
                if not merged_at:
                    srv_sec = parse_server_date_second(resp.headers)
                    if srv_sec is not None:
                        from datetime import datetime, timezone
                        merged_at = datetime.fromtimestamp(srv_sec, tz=timezone.utc).isoformat().replace("+00:00", "Z")
                return make_merge_result(
                    "merged",
                    pr_id=pr_id,
                    repo=repo,
                    head=r_head,
                    base_branch=r_base,
                    detail="merged",
                    merged=True,
                    landed_sha=landed,
                    baseline_tip_sha=r_head,
                    merge_method=resolved_merge_method or ("squash" if is_sq else "merge"),
                    merged_at=merged_at,
                )
            if r_state == "opened" and (body.get("auto_merge_enabled") or body.get("auto_merge") or body.get("merge_when_pipeline_succeeds")):
                return _res("queued_or_deferred", "GitLab MR deferred with auto_merge/MWPS", head=r_head, base=r_base)
            if r_state == "locked":
                return _res("unknown_outcome", "GitLab MR entered transitional locked state", head=r_head, base=r_base)
            return _res("unknown_outcome", f"GitLab merge_mainline_pr returned unexpected state={r_state!r}", head=r_head, base=r_base)

        if resp.status in (405, 406, 409, 422):
            err_msg = extract_error_message(resp, secrets)
            reread_pr: dict[str, Any] | None = None
            reread_raw: dict[str, Any] | None = None
            try:
                reread_raw = self._get_raw_mr(repo, iid, wait_checking=False)
                if reread_raw is not None:
                    reread_pr = normalize_gitlab_mr(repo, reread_raw)
            except ForgeError:
                reread_pr, reread_raw = None, None
            return classify_merge_rejection(
                "gitlab", http_status=resp.status, err_msg=err_msg, repo=repo, pr_id=pr_id,
                expected_head=expected_head, expected_base_branch=expected_base_branch,
                reread_pr=reread_pr, reread_raw=reread_raw,
            )

        raise classify_http_error("gitlab", resp, secrets=secrets)
