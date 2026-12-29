"""GitHub REST Forge adapter backed by `gh api -i` with B4/B6/B7 invariants."""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Literal, Mapping, Sequence
from urllib.parse import quote

from .http_etag_cache import current_etag_cache_scope
from .forge import (
    BaselineBranchResult, ForgeCompatibility, PrCiVerdict, ci_verdict, issue_since,
    TestMerge,
    is_valid_git_branch_name, resolve_mainline_branch,
    ALLOW_NO_CI_DETAIL_MARKER, AMBIGUOUS_PR_ERROR, CI_PENDING_REASON, ClosePrResult, ForgeAuthError,
    ForgeAuthorMismatchError, ForgeConflictError, ForgeError, ForgeNetworkError, ForgeNotFoundError,
    ForgeRateLimitError, MergeResult, MergeStatus, extract_pr_repo, find_pr_auto_close_match,
    is_owned_loop_issue, pr_identity, validate_baseline_branch, validate_create_mainline_pr_args,
    validate_create_pr_args,
)
from .forge_http import (
    CliHttpClient, DEFAULT_HTTP_TIMEOUT_SECONDS, DEFAULT_MAX_PAGES, HttpApiResponse,
    SubprocessRunner, assert_authenticated_owner, classify_http_error,
    compute_loop_label_delta, extract_next_page_path, parse_server_date_second,
    bind_head_time, create_baseline_ref, read_branch_head, read_default_branch_head, redact_secrets,
    run_readonly_bounded, validate_cached_pagination_step, validate_repo_slug,
)
from .forge_merge import (
    _make_merge_owner_recheck,
    _QUEUE_OR_AUTO_RE,
    assert_final_get_after_critical_second,
    classify_mainline_pr_merge_state,
    classify_merge_rejection,
    decode_get_json_response,
    extract_error_message,
    format_merge_method_config_guidance,
    lookup_repo_config,
    make_merge_result,
    prepare_mainline_merge_server_date_window,
    prepare_merge_server_date_window,
    resolve_merge_method_policy,
    run_stage1_read,
    validate_mainline_merge_local_invariants,
    validate_merge_local_invariants,
)
from .http_etag_cache import bypass_etag_cache_scope, current_etag_cache_scope
from .forge import format_issue_ref, issue_visible_to_owner, merge_issue_owner, parse_issue_ref

_CHECK_RUN_PASS = frozenset({"success", "neutral", "skipped"})
_CHECK_RUN_FAIL = frozenset({"failure", "timed_out", "cancelled", "action_required", "stale", "startup_failure"})
_FREE_PRIVATE_RULES_403_MSG = "upgrade to github pro or make this repository public to enable this feature"


@dataclass(frozen=True)
class RequiredCheckSpec:
    """Single required GitHub check context with optional GitHub App ID pin."""

    context: str
    app_id: int | None = None


def _normalize_app_id(raw: Any) -> int | None:
    return raw if (isinstance(raw, int) and not isinstance(raw, bool) and raw > 0) else None


def _require_non_bool_int(obj: Mapping[str, Any], key: str, context: str) -> int:
    val = obj.get(key)
    if isinstance(val, bool) or not isinstance(val, int):
        raise ForgeNetworkError(f"github {context} returned invalid integer {key}={val!r} (delivery uncertain)", sent=True)
    return val


def _require_dicts(items: Sequence[Any], desc: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            raise ForgeNetworkError(f"github {desc} contained non-object item", sent=True)
        out.append(dict(item))
    return out


def _parse_github_issue_ref(issue_ref: str) -> tuple[str, int]:
    repo, number = parse_issue_ref(issue_ref)
    validate_repo_slug("github", repo)
    if number <= 0:
        raise ValueError(f"invalid github issue number in {issue_ref!r}")
    return repo, number


def _try_parse_github_pr_id(pr_id: str) -> tuple[str, int] | None:
    if not isinstance(pr_id, str):
        return None
    try:
        repo, number = parse_issue_ref(pr_id)
        validate_repo_slug("github", repo)
    except ValueError:
        return None
    return (repo, number) if number > 0 else None


def _extract_label_names(raw_labels: Any) -> list[str]:
    if not isinstance(raw_labels, list):
        return []
    return sorted({
        name for item in raw_labels
        if isinstance(name := (item.get("name") if isinstance(item, Mapping) else item), str) and name
    })


def _extract_assignees(raw: Mapping[str, Any]) -> list[str]:
    entries = raw["assignees"] if isinstance(raw.get("assignees"), list) and raw["assignees"] else (
        [raw["assignee"]] if raw.get("assignee") is not None else []
    )
    logins: list[str] = []
    for item in entries:
        login = item.get("login") if isinstance(item, Mapping) else item
        if isinstance(login, str) and login and login not in logins:
            logins.append(login)
    return logins


def _normalize_comment(raw: Mapping[str, Any]) -> dict[str, Any]:
    cid = _require_non_bool_int(raw, "id", "comment")
    user = raw.get("user") if isinstance(raw.get("user"), Mapping) else {}
    created_at = str(raw.get("created_at") or "")
    return {
        "id": cid, "author": str(user.get("login") or ""),
        "body": "" if raw.get("body") is None else str(raw["body"]),
        "created_at": created_at, "updated_at": str(raw.get("updated_at") or created_at),
        "url": str(raw.get("html_url") or raw.get("url") or ""),
    }


def _normalize_issue(
    repo: str, raw: Mapping[str, Any], *, comments: Sequence[dict[str, Any]] | None = ()
) -> dict[str, Any]:
    number = _require_non_bool_int(raw, "number", "issue")
    assignees = _extract_assignees(raw)
    raw_cc = raw.get("comments")
    if isinstance(raw_cc, int) and not isinstance(raw_cc, bool):
        comments_count: int | None = raw_cc
    elif comments is not None:
        comments_count = len(comments)
    else:
        comments_count = None
    updated_at = str(raw.get("updated_at") or "") or None
    return {
        "repo": repo, "number": number, "ref": format_issue_ref(repo, number),
        "title": str(raw.get("title") or ""), "body": "" if raw.get("body") is None else str(raw["body"]),
        "assignee": assignees[0] if assignees else "", "assignees": assignees,
        "labels": _extract_label_names(raw.get("labels")),
        "state": str(raw.get("state") or "open"), "closed_at": raw.get("closed_at"),
        "updated_at": updated_at, "comments_count": comments_count,
        "merged_prs": {}, "prs": {}, "comments": list(comments) if comments is not None else [],
    }


def _is_same_repo_pr(raw_pr: Mapping[str, Any], repo: str) -> bool:
    """Anti-fork guard: head.repo.full_name must exist and match `repo` case-insensitively."""
    head = raw_pr.get("head")
    head_repo = head.get("repo") if isinstance(head, Mapping) else None
    full_name = head_repo.get("full_name") if isinstance(head_repo, Mapping) else None
    return isinstance(full_name, str) and bool(full_name.strip()) and full_name.strip().lower() == repo.lower()


def _extract_raw_queued(raw: Mapping[str, Any]) -> bool:
    if raw.get("queued") is True:
        return True
    mqe = raw.get("merge_queue_entry")
    if mqe is None:
        mqe = raw.get("mergeQueueEntry")
    return isinstance(mqe, Mapping) or bool(mqe)


def _is_unsupported_merge_queue_field_error(err: Any) -> bool:
    if not isinstance(err, Mapping):
        return False
    ext = err.get("extensions")
    code = str(ext.get("code") or "") if isinstance(ext, Mapping) else ""
    msg = str(err.get("message") or "")
    return "mergeQueueEntry" in msg and (
        code == "undefinedField" or "doesn't exist" in msg or "Cannot query field" in msg
    )


def _normalize_pr(repo: str, raw: Mapping[str, Any]) -> dict[str, Any]:
    number = _require_non_bool_int(raw, "number", "pull_request")
    head_obj = raw.get("head") if isinstance(raw.get("head"), Mapping) else {}
    base_obj = raw.get("base") if isinstance(raw.get("base"), Mapping) else {}
    merged = bool(raw.get("merged") is True or bool(raw.get("merged_at")))
    state = "merged" if merged else ("open" if str(raw.get("state") or "").lower() == "open" else "closed")
    has_mergeable_key = "mergeable" in raw
    raw_mergeable = raw.get("mergeable")
    mergeable_state = str(raw.get("mergeable_state") or "").strip().lower()
    conflict = bool(raw_mergeable is False or mergeable_state == "dirty")
    is_unknown = bool(
        state == "open"
        and not conflict
        and (
            (has_mergeable_key and raw_mergeable is None)
            or mergeable_state == "unknown"
            or (not has_mergeable_key and not mergeable_state)
        )
    )
    behind = bool((not conflict) and (not is_unknown) and mergeable_state == "behind")
    if conflict:
        merge_state = "conflict"
    elif is_unknown:
        merge_state = "unknown"
    elif behind:
        merge_state = "behind"
    else:
        merge_state = "clean"
    out: dict[str, Any] = {
        "repo": repo, "pr": format_issue_ref(repo, number),
        "head": str(head_obj.get("sha") or ""), "head_branch": str(head_obj.get("ref") or ""),
        "base_branch": str(base_obj.get("ref") or ""), "base_sha": str(base_obj.get("sha") or "") or None,
        "state": state, "merged": merged, "merged_at": raw.get("merged_at") if merged else None,
        "merge_commit_sha": str(raw.get("merge_commit_sha") or "") or None,
        "conflict": conflict, "behind": behind, "merge_state": merge_state,
        "mergeable": raw_mergeable if has_mergeable_key else None,
        "mergeable_state": mergeable_state,
        "draft": bool(raw.get("draft")), "altered": False,
        "auto_merge": raw.get("auto_merge") is not None, "queued": _extract_raw_queued(raw),
        "url": str(raw.get("html_url") or raw.get("url") or ""),
        "title": str(raw.get("title") or ""),
        "body": "" if raw.get("body") is None else str(raw["body"]),
    }
    out["created_at"] = raw.get("created_at")
    out["head_event_sha"] = out["head"]
    out["head_event_at"] = out["created_at"] if raw.get("commits") == 1 else None
    raw_cf = raw.get("conflict_files")
    if isinstance(raw_cf, list):
        out["conflict_files"] = [str(f) for f in raw_cf if isinstance(f, str) and f.strip()]
    return out


def _pr_matches_filters(
    pr: Mapping[str, Any], *, head_branch: str | None = None, base_branch: str | None = None, state: str = "all"
) -> bool:
    return (
        (head_branch is None or pr.get("head_branch") == head_branch)
        and (base_branch is None or pr.get("base_branch") == base_branch)
        and (state == "all" or pr.get("state") == state)
    )


def _wrap_partial_failure(exc: ForgeError, completed_steps: Sequence[str]) -> ForgeError:
    """Attach completed sub-step progress without altering ForgeError subclass, sent, or retryable."""
    if not completed_steps:
        return exc
    msg = f"{exc} [partial update_issue failure; completed_steps={list(completed_steps)}]"
    if isinstance(exc, ForgeAuthorMismatchError):
        return ForgeAuthorMismatchError(
            msg, landed_comment_id=exc.landed_comment_id,
            expected_author=exc.expected_author, actual_author=exc.actual_author, cause=exc,
        )
    if isinstance(exc, (ForgeNetworkError, ForgeRateLimitError)):
        return type(exc)(msg, sent=exc.sent, cause=exc)
    if isinstance(exc, (ForgeNotFoundError, ForgeAuthError, ForgeConflictError)):
        return type(exc)(msg, cause=exc)
    return ForgeError(msg, code=exc.code, retryable=exc.retryable, cause=exc)


def _classify_check_run_state(raw: Mapping[str, Any]) -> tuple[str, bool]:
    if str(raw.get("status") or "").lower() != "completed":
        return "pending", False
    conclusion = str(raw.get("conclusion") or "").lower()
    if conclusion in _CHECK_RUN_PASS:
        return "pass", conclusion == "skipped"
    return ("fail" if conclusion in _CHECK_RUN_FAIL else "pending"), False


def _classify_commit_status_state(raw: Mapping[str, Any]) -> str:
    state = str(raw.get("state") or "").lower()
    return "pass" if state == "success" else ("fail" if state in ("failure", "error") else "pending")


def _parse_required_specs_from_protection(protection: Mapping[str, Any]) -> list[RequiredCheckSpec]:
    rsc = protection.get("required_status_checks")
    if not isinstance(rsc, Mapping):
        return []
    specs = [
        RequiredCheckSpec(context=ctx, app_id=_normalize_app_id(entry.get("app_id")))
        for entry in (rsc.get("checks") if isinstance(rsc.get("checks"), list) else ())
        if isinstance(entry, Mapping) and (ctx := str(entry.get("context") or "").strip())
    ]
    seen_ctx = {s.context for s in specs}
    for item in rsc.get("contexts") if isinstance(rsc.get("contexts"), list) else ():
        if (ctx := str(item or "").strip()) and ctx not in seen_ctx:
            specs.append(RequiredCheckSpec(context=ctx, app_id=None))
    return specs


def _parse_required_specs_from_rules(rules: Sequence[Any]) -> list[RequiredCheckSpec]:
    specs: list[RequiredCheckSpec] = []
    for rule in rules:
        if not isinstance(rule, Mapping) or rule.get("type") != "required_status_checks":
            continue
        params = rule.get("parameters")
        checks = params.get("required_status_checks") if isinstance(params, Mapping) else None
        for entry in checks if isinstance(checks, list) else ():
            if isinstance(entry, Mapping) and (ctx := str(entry.get("context") or "").strip()):
                specs.append(RequiredCheckSpec(ctx, _normalize_app_id(entry.get("integration_id")) or _normalize_app_id(entry.get("app_id"))))
    return specs


def _parse_required_specs_from_config(repo_cfg: Mapping[str, Any]) -> list[RequiredCheckSpec]:
    raw_req = repo_cfg.get("required_ci")
    if not isinstance(raw_req, (list, tuple)):
        return []
    specs: list[RequiredCheckSpec] = []
    for item in raw_req:
        if isinstance(item, str) and item.strip():
            specs.append(RequiredCheckSpec(item.strip(), None))
        elif isinstance(item, Mapping) and (ctx := str(item.get("context") or item.get("name") or "").strip()):
            specs.append(RequiredCheckSpec(ctx, _normalize_app_id(item.get("app_id")) or _normalize_app_id(item.get("integration_id"))))
    return specs


def evaluate_github_ci(
    pr_id: str,
    check_runs: Sequence[Mapping[str, Any]],
    commit_statuses: Sequence[Mapping[str, Any]],
    *,
    required_checks: Sequence[RequiredCheckSpec] = (),
    allow_no_ci: bool = False,
    head_sha: str | None = None,
    require_non_skipped: bool = False,
) -> tuple[bool, str | None, str]:
    """Evaluate GitHub PR CI with strict source (check_run vs commit_status) & App ID isolation (B4 + D1=A)."""
    target_sha = head_sha.strip() if isinstance(head_sha, str) and head_sha.strip() else ""
    latest_cr: dict[tuple[str, int | None], tuple[int, str, bool]] = {}
    for cr in check_runs:
        if not isinstance(cr, Mapping) or not (name := str(cr.get("name") or "").strip()):
            continue
        cr_sha = str(cr.get("head_sha") or "").strip()
        if target_sha and cr_sha and cr_sha != target_sha:
            continue
        app_id = _normalize_app_id(cr["app"].get("id") if isinstance(cr.get("app"), Mapping) else None)
        cr_id = cr["id"] if (isinstance(cr.get("id"), int) and not isinstance(cr.get("id"), bool)) else 0
        key = (name, app_id)
        if key not in latest_cr or cr_id >= latest_cr[key][0]:
            st, is_skipped = _classify_check_run_state(cr)
            latest_cr[key] = (cr_id, st, is_skipped)

    latest_cs: dict[str, tuple[int, str]] = {}
    for cs in commit_statuses:
        if not isinstance(cs, Mapping) or not (ctx := str(cs.get("context") or "").strip()):
            continue
        cs_sha = str(cs.get("head_sha") or cs.get("sha") or "").strip()
        if target_sha and cs_sha and cs_sha != target_sha:
            continue
        cs_id = cs["id"] if (isinstance(cs.get("id"), int) and not isinstance(cs.get("id"), bool)) else 0
        if ctx not in latest_cs or cs_id >= latest_cs[ctx][0]:
            latest_cs[ctx] = (cs_id, _classify_commit_status_state(cs))

    all_pending = [
        f"check_run({n}, app_id={aid})=pending"
        for (n, aid), (_, st, _) in latest_cr.items()
        if st == "pending"
    ]
    all_pending.extend(
        f"commit_status({ctx})=pending"
        for ctx, (_, st) in latest_cs.items()
        if st == "pending"
    )

    if dedup_specs := list(dict.fromkeys(required_checks)):
        failed: list[str] = []
        pending: list[str] = []
        missing: list[str] = []
        non_skipped_req_passes = 0
        for spec in dedup_specs:
            same_cs = latest_cs.get(spec.context)
            if spec.app_id is None:
                signals = [(f"check_run({spec.context}, app_id={aid})", st, sk) for (n, aid), (_, st, sk) in latest_cr.items() if n == spec.context]
                if same_cs is not None:
                    signals.append((f"commit_status({spec.context})", same_cs[1], False))
                if not signals:
                    missing.append(f"{spec.context}=missing")
                for lbl, st, sk in signals:
                    if st == "fail":
                        failed.append(f"{lbl}={st}")
                    elif st == "pending":
                        pending.append(f"{lbl}={st}")
                    elif st != "pass":
                        missing.append(f"{lbl}={st}")
                    elif not sk:
                        non_skipped_req_passes += 1
            else:
                if same_cs is not None:
                    if same_cs[1] == "fail":
                        failed.append(f"commit_status({spec.context})=fail")
                    elif same_cs[1] == "pending":
                        pending.append(f"commit_status({spec.context})=pending")
                matched_cr = latest_cr.get((spec.context, spec.app_id))
                if matched_cr is None:
                    suffix = "missing(commit_status_only)" if same_cs is not None else "missing"
                    missing.append(f"check_run({spec.context}, app_id={spec.app_id})={suffix}")
                elif matched_cr[1] == "fail":
                    failed.append(f"check_run({spec.context}, app_id={spec.app_id})=fail")
                elif matched_cr[1] == "pending":
                    pending.append(f"check_run({spec.context}, app_id={spec.app_id})=pending")
                elif matched_cr[1] != "pass":
                    missing.append(f"check_run({spec.context}, app_id={spec.app_id})={matched_cr[1]}")
                elif not matched_cr[2]:
                    non_skipped_req_passes += 1
        if failed:
            return False, "CI 不过", f"{pr_id} 必需 CI 未通过：{failed}"
        if pending:
            return False, CI_PENDING_REASON, f"{pr_id} 必需 CI 运行中：{pending}"
        if missing and all_pending:
            return False, CI_PENDING_REASON, f"{pr_id} 必需 CI 尚未上报（{missing}），当前提交仍有检查运行中：{all_pending}"
        if missing:
            return False, "缺必需的 CI 结果", f"{pr_id} 缺少必需的 CI 结果：{missing}"
        if require_non_skipped and non_skipped_req_passes < 1:
            return False, "缺必需的 CI 结果", f"{pr_id} 所有必需 CI 检查均为 skipped，主干合并需要至少一项有效非 skipped 通过检查"
        return True, None, ""

    all_signals = [(f"check_run({n}, app_id={aid})", st, sk) for (n, aid), (_, st, sk) in latest_cr.items()]
    all_signals.extend((f"commit_status({ctx})", st, False) for ctx, (_, st) in latest_cs.items())
    if not all_signals:
        if allow_no_ci and not check_runs and not commit_statuses:
            return True, None, f"{pr_id} 无 CI 检查（已显式允许 {ALLOW_NO_CI_DETAIL_MARKER}）"
        return False, "缺必需的 CI 结果", f"{pr_id} 未上报任何 CI 检查结果"
    if failed := [f"{lbl}=fail" for lbl, st, _ in all_signals if st == "fail"]:
        return False, "CI 不过", f"{pr_id} CI 检查未通过：{failed}"
    if pending := [f"{lbl}=pending" for lbl, st, _ in all_signals if st == "pending"]:
        return False, CI_PENDING_REASON, f"{pr_id} 仍有未完成的 CI 检查：{pending}"
    if not any(st == "pass" and not sk for _, st, sk in all_signals):
        return False, "缺必需的 CI 结果", f"{pr_id} 所有 CI 检查均为 skipped，无有效通过结果"
    return True, None, ""


class GitHubForge(ForgeCompatibility):
    """Real GitHub Forge adapter via `gh api -i` (full 14-member Forge contract including atomic merge_pr)."""

    self_hydrated_prs: bool = False
    _get_pr_checks_ambiguity: bool = True

    def __init__(
        self, host: str = "github.com", owner: str | None = None,
        repos_config: Mapping[str, Mapping[str, Any]] | None = None,
        pinned_token: str | None = None, resolve_token: bool = True,
        timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS, runner: SubprocessRunner | None = None,
        base_env: Mapping[str, str] | None = None, scheme: str = "https",
        max_pages: int = DEFAULT_MAX_PAGES, mergeable_retries: int = 2,
        retry_sleep: Callable[[float], None] | None = None,
        issue_fetcher: Callable[[str], Mapping[str, Any]] | None = None,
        issue_owner: str | None = None,
        issue_owner_resolver: Callable[[str], str | None] | None = None,
    ) -> None:
        if max_pages < 1:
            raise ValueError(f"max_pages must be >= 1, got {max_pages}")
        if mergeable_retries < 0:
            raise ValueError(f"mergeable_retries must be >= 0, got {mergeable_retries}")
        self._explicit_pinned_token, self._resolve_token, self._runner = pinned_token, bool(resolve_token), runner
        self._base_env = dict(base_env) if base_env is not None else None
        self._retry_sleep: Callable[[float], None] = retry_sleep if retry_sleep is not None else time.sleep
        effective_token = pinned_token if (pinned_token is not None or not self._resolve_token) else CliHttpClient.resolve_pinned_token(
            "github", host, runner=runner, env=self._base_env,
        )
        self._client = CliHttpClient(
            "github", host, pinned_token=effective_token, timeout=timeout,
            runner=runner, base_env=self._base_env, scheme=scheme, retry_sleep=self._retry_sleep,
        )
        self._owner: str | None = owner.strip() if isinstance(owner, str) and owner.strip() else None
        self._issue_owner: str | None = issue_owner.strip() if isinstance(issue_owner, str) and issue_owner.strip() else None
        self._repos_config = {str(k): dict(v) for k, v in (repos_config or {}).items() if isinstance(v, Mapping)}
        self._max_pages, self._mergeable_retries = int(max_pages), int(mergeable_retries)
        self._issue_fetcher = issue_fetcher
        self._issue_owner_resolver = issue_owner_resolver
        self._auth_lock = threading.RLock()
        self._refresh_gen: int = 0
        self._auth_user: str | None = None
        self._repo_merge_methods: dict[str, str] = {}

    @property
    def host(self) -> str:
        return self._client.host

    @property
    def owner(self) -> str | None:
        return self._owner

    def _is_token_pinned(self) -> bool:
        with self._auth_lock:
            return bool(self._client.pinned_token)

    def _authenticated_user_with_token(self) -> tuple[str, str | None]:
        with self._auth_lock:
            pinned_before = self._client.pinned_token
            if pinned_before and self._auth_user:
                return self._auth_user, pinned_before
        data = self._client.get_json("user", pinned_token_override=pinned_before)
        if not isinstance(data, Mapping):
            raise ForgeNetworkError("github GET user returned non-object JSON", sent=True)
        login = str(data.get("login") or "").strip()
        if not login:
            raise ForgeAuthError("无法从 GitHub GET user 获取有效 login（B7）")
        with self._auth_lock:
            if pinned_before and self._client.pinned_token == pinned_before:
                self._auth_user = login
            elif not self._client.pinned_token:
                self._auth_user = None
        return login, pinned_before

    def authenticated_user(self) -> str:
        """Fetch authenticated GitHub login; cached across unchanged pinned tokens until token changes or clears."""
        login, _ = self._authenticated_user_with_token()
        return login

    def refresh(self) -> None:
        scope = current_etag_cache_scope()
        if scope is not None:
            scope.clear_dedup()
        with self._auth_lock:
            prev_token = self._client.pinned_token
            self._refresh_gen += 1
            self._repo_merge_methods.clear()
            if self._explicit_pinned_token is None and self._resolve_token:
                self._client.pinned_token = CliHttpClient.resolve_pinned_token(
                    "github", self._client.host, runner=self._runner, env=self._base_env,
                )
            new_token = self._client.pinned_token
            if not (new_token and new_token == prev_token):
                self._auth_user = None

    def _ensure_write_owner_with_token(self, expected_owner: str | None = None) -> tuple[str, str | None]:
        actual, verified_token = self._authenticated_user_with_token()
        assert_authenticated_owner(actual, self._owner)
        if expected_owner is not None and expected_owner.strip():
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

    # ------------------------------------------------------------------
    # Issue & comment operations
    # ------------------------------------------------------------------

    def _fetch_issue_raw(self, repo: str, number: int, issue_ref: str) -> dict[str, Any]:
        raw = self._client.get_json(f"repos/{repo}/issues/{number}")
        if not isinstance(raw, Mapping):
            raise ForgeNetworkError("github get_issue returned non-object JSON", sent=True)
        if "pull_request" in raw:
            raise ForgeNotFoundError(f"issue not found (number refers to a pull request): {issue_ref}")
        _require_non_bool_int(raw, "number", "get_issue")
        return dict(raw)

    def _fetch_issue_comments(self, repo: str, number: int) -> list[dict[str, Any]]:
        raw_items = _require_dicts(
            self._client.paginate_list(f"repos/{repo}/issues/{number}/comments?per_page=100", max_pages=self._max_pages),
            "issue comments",
        )
        comments = [_normalize_comment(item) for item in raw_items]
        comments.sort(key=lambda c: c["id"])
        return comments

    def create_issue(
        self, repo: str, title: str, body: str, assignee: str, labels: Sequence[str] | None = None
    ) -> dict[str, Any]:
        validate_repo_slug("github", repo)
        _, write_tok = self._ensure_write_owner_with_token()
        payload = {"title": title, "body": body, "assignees": [assignee] if assignee else [], "labels": sorted(set(labels or []))}
        raw = self._client.write_json(
            "POST", f"repos/{repo}/issues", json_body=payload, required_keys=("number",),
            pinned_token_override=write_tok,
        )
        assert raw is not None
        return _normalize_issue(repo, raw, comments=[])

    def get_issue(self, issue_ref: str) -> dict[str, Any]:
        repo, number = _parse_github_issue_ref(issue_ref)
        raw = self._fetch_issue_raw(repo, number, issue_ref)
        return _normalize_issue(repo, raw, comments=self._fetch_issue_comments(repo, number))

    def list_loop_issues_by_state(
        self, repos: Sequence[str], owner: str, *, state: str = "all", updated_since: str | None = None,
        include_ended: bool = False, include_comments: bool = True,
    ) -> list[dict[str, Any]]:
        since = issue_since(state, updated_since)
        after = f"&since={quote(since, safe='')}" if since else ""
        enc_owner = quote(owner, safe="")
        concurrent = not getattr(self, "self_hydrated_prs", False)

        def _list_repo(repo: str) -> list[dict[str, Any]]:
            validate_repo_slug("github", repo)
            raw_list = _require_dicts(
                self._client.paginate_list(
                    f"repos/{repo}/issues?state={state}&labels=loop&assignee={enc_owner}&per_page=100{after}",
                    max_pages=self._max_pages,
                ),
                "list_loop_issues",
            )
            matched: list[dict[str, Any]] = []
            parse_error: Exception | None = None
            for raw in raw_list:
                if "pull_request" in raw:
                    continue
                try:
                    issue = _normalize_issue(repo, raw, comments=None)
                except Exception as exc:
                    parse_error = exc
                    break
                if is_owned_loop_issue(issue, owner) if include_ended else issue_visible_to_owner(issue, owner):
                    matched.append(issue)
            if include_comments and matched:
                comment_lists = run_readonly_bounded(
                    matched,
                    lambda iss: self._fetch_issue_comments(repo, iss["number"]),
                    enabled=concurrent,
                )
                for issue, fetched in zip(matched, comment_lists):
                    issue["comments"] = fetched
                    if issue["comments_count"] is None:
                        issue["comments_count"] = len(fetched)
            if parse_error is not None:
                raise parse_error
            return matched

        repo_chunks = run_readonly_bounded(list(repos), _list_repo, enabled=concurrent)
        return [issue for chunk in repo_chunks for issue in chunk]

    def add_comment(
        self, issue_ref: str, body: str, *, author: str | None = None, created_at: str | None = None
    ) -> dict[str, Any]:
        del created_at
        repo, number = _parse_github_issue_ref(issue_ref)
        expected_owner, write_tok = self._ensure_write_owner_with_token(expected_owner=author)
        raw = self._client.write_json(
            "POST", f"repos/{repo}/issues/{number}/comments", json_body={"body": body},
            required_keys=("id",), pinned_token_override=write_tok,
        )
        assert raw is not None
        comment = _normalize_comment(raw)
        actual_author = comment["author"].strip()
        if actual_author != expected_owner:
            raise ForgeAuthorMismatchError(
                f"评论 #{comment['id']} 写后返回作者 {actual_author!r} 与期望负责人 {expected_owner!r} 不一致（B7）",
                landed_comment_id=comment["id"], expected_author=expected_owner, actual_author=actual_author,
            )
        return comment

    def update_comment(self, issue_ref: str, comment_id: int, body: str) -> dict[str, Any]:
        repo, _ = _parse_github_issue_ref(issue_ref)
        if isinstance(comment_id, bool) or not isinstance(comment_id, int) or comment_id <= 0:
            raise ValueError(f"invalid github comment_id: {comment_id!r}")
        _, write_tok = self._ensure_write_owner_with_token()
        raw = self._client.write_json(
            "PATCH", f"repos/{repo}/issues/comments/{comment_id}", json_body={"body": body},
            required_keys=("id",), pinned_token_override=write_tok,
        )
        assert raw is not None
        return _normalize_comment(raw)

    def _validate_label_list_response(
        self, resp: HttpApiResponse, op_desc: str, *, secrets: Sequence[str] | None = None
    ) -> list[Any]:
        eff_secrets = self._client._secrets() if secrets is None else secrets
        if resp.status is None or not (200 <= resp.status < 300):
            raise classify_http_error("github", resp, secrets=eff_secrets)
        if resp.returncode != 0:
            raise ForgeNetworkError(redact_secrets(f"github {op_desc} HTTP {resp.status} exited {resp.returncode}: {resp.stderr.strip()}", eff_secrets), sent=True)
        if not isinstance(resp.body_json, list):
            raise ForgeNetworkError(redact_secrets(f"github {op_desc} HTTP {resp.status} returned truncated or non-list JSON (delivery uncertain)", eff_secrets), sent=True)
        return resp.body_json

    def update_issue(
        self, issue_ref: str, *, body: str | None = None, labels: Sequence[str] | None = None,
        state: str | None = None, closed_at: str | None = None, assignees: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        del closed_at
        repo, number = _parse_github_issue_ref(issue_ref)
        if state is not None and state not in ("open", "closed"):
            raise ValueError(f"invalid issue state: {state!r}")
        _, write_tok = self._ensure_write_owner_with_token()

        completed: list[str] = []
        patch_payload = {
            k: v for k, v in (("body", body), ("state", state), ("assignees", list(assignees) if assignees is not None else None))
            if v is not None
        }
        latest_raw: dict[str, Any] | None = None
        if patch_payload:
            patched = self._client.write_json(
                "PATCH", f"repos/{repo}/issues/{number}", json_body=patch_payload,
                required_keys=("number",), pinned_token_override=write_tok,
            )
            assert patched is not None
            _require_non_bool_int(patched, "number", "update_issue")
            latest_raw = dict(patched)
            completed.append("patch_issue:" + ",".join(sorted(patch_payload)))

        if labels is not None:
            latest_raw = latest_raw if latest_raw is not None else self._fetch_issue_raw(repo, number, issue_ref)
            to_add, to_remove = compute_loop_label_delta(_extract_label_names(latest_raw.get("labels")), labels)
            if to_add:
                try:
                    _, add_tok = self._ensure_write_owner_with_token()
                    add_secrets = self._client._secrets(add_tok)
                    resp = self._client.request(
                        "POST", f"repos/{repo}/issues/{number}/labels",
                        json_body={"labels": to_add}, pinned_token_override=add_tok,
                    )
                    latest_raw["labels"] = self._validate_label_list_response(resp, "add_labels", secrets=add_secrets)
                    completed.append("add_labels:" + ",".join(to_add))
                except ForgeError as exc:
                    raise _wrap_partial_failure(exc, completed) from exc
            for lb in to_remove:
                try:
                    _, rm_tok = self._ensure_write_owner_with_token()
                    rm_secrets = self._client._secrets(rm_tok)
                    resp = self._client.request(
                        "DELETE", f"repos/{repo}/issues/{number}/labels/{quote(lb, safe='')}",
                        pinned_token_override=rm_tok,
                    )
                    if resp.status == 404 or (resp.status == 204 and resp.returncode == 0 and not resp.body_text.strip()):
                        latest_raw["labels"] = [x for x in _extract_label_names(latest_raw.get("labels")) if x != lb]
                    elif resp.status == 200:
                        latest_raw["labels"] = self._validate_label_list_response(resp, "remove_label", secrets=rm_secrets)
                    elif resp.status is not None and 200 <= resp.status < 300:
                        raise ForgeNetworkError(redact_secrets(f"github remove_label HTTP {resp.status} unexpected status/body/exit={resp.returncode}", rm_secrets), sent=True)
                    else:
                        raise classify_http_error("github", resp, secrets=rm_secrets)
                    completed.append(f"remove_label:{lb}")
                except ForgeError as exc:
                    raise _wrap_partial_failure(exc, completed) from exc

        latest_raw = latest_raw if latest_raw is not None else self._fetch_issue_raw(repo, number, issue_ref)
        return _normalize_issue(repo, latest_raw, comments=[])

    # ------------------------------------------------------------------
    # PR operations (anti-fork, detail hydration, CI evaluation, close)
    # ------------------------------------------------------------------

    def _fetch_pr_detail_with_headers(
        self, repo: str, number: int, *, retry_mergeable: bool = True,
        before_retry: Callable[[], Any] | None = None,
        token_provider: Callable[[], str | None] | None = None,
    ) -> tuple[dict[str, Any] | None, Mapping[str, str]]:
        endpoint = f"repos/{repo}/pulls/{number}"
        result: dict[str, Any] | None = None
        last_headers: Mapping[str, str] = {}
        for idx in range((self._mergeable_retries + 1) if retry_mergeable else 1):
            if idx > 0:
                self._retry_sleep(0.25 * idx)
                if before_retry is not None:
                    before_retry()
            token_args = {"pinned_token_override": token_provider} if token_provider is not None else {}
            resp = self._client.request(
                "GET", endpoint, before_retry=before_retry, expected_json_type=Mapping,
                refresh_dedup=idx > 0, skip_if_none_match=idx > 0, **token_args,
            )
            if resp.status == 404:
                return None, resp.headers
            raw, last_headers = decode_get_json_response(
                "github", resp, desc="get_pr",
                secrets=self._client._secrets(token_provider) if token_provider is not None else self._client._secrets(),
            )
            if not isinstance(raw, Mapping):
                raise ForgeNetworkError("github get_pr detail returned non-object JSON", sent=True)
            _require_non_bool_int(raw, "number", "get_pr")
            result = dict(raw)
            if str(result.get("state") or "").lower() != "open" or result.get("mergeable") is not None:
                break
        return result, last_headers

    def _fetch_pr_detail(self, repo: str, number: int, *, retry_mergeable: bool = True) -> dict[str, Any] | None:
        raw, _ = self._fetch_pr_detail_with_headers(repo, number, retry_mergeable=retry_mergeable)
        return raw

    def _hydrate_open_prs_queued(
        self, repo: str, prs: Sequence[dict[str, Any]], *, pinned_token_override: Any = None,
    ) -> None:
        """Hydrate GitHub merge-queue membership for open PRs via read-only GraphQL `mergeQueueEntry`.

        GitHub REST `/pulls` omits merge-queue state (and `auto_merge` can be null while queued).
        Only older GHES schemas lacking `mergeQueueEntry` gracefully degrade to `queued=False`;
        transport, rate-limit, auth, and unexpected GraphQL errors fail closed.
        """
        targets: list[tuple[int, dict[str, Any]]] = []
        for pr in prs:
            if pr.get("state") != "open" or pr.get("queued") is True:
                continue
            parsed = _try_parse_github_pr_id(str(pr.get("pr") or ""))
            if parsed is not None and parsed[0] == repo:
                targets.append((parsed[1], pr))
        if not targets:
            return

        owner_name, repo_name = repo.split("/", 1)
        secrets = (
            self._client._secrets(pinned_token_override)
            if pinned_token_override is not None
            else self._client._secrets()
        )
        batch_size = 50
        for start in range(0, len(targets), batch_size):
            chunk = targets[start : start + batch_size]
            fields = "\n".join(
                f"    pr_{num}: pullRequest(number: {num}) {{ number mergeQueueEntry {{ state }} }}"
                for num, _ in chunk
            )
            query = (
                "query($owner: String!, $name: String!) {\n"
                "  repository(owner: $owner, name: $name) {\n"
                f"{fields}\n"
                "  }\n"
                "}"
            )
            if pinned_token_override is not None:
                resp = self._client.request(
                    "POST",
                    "graphql", readonly_request=True,
                    json_body={"query": query, "variables": {"owner": owner_name, "name": repo_name}},
                    pinned_token_override=pinned_token_override,
                )
            else:
                resp = self._client.request(
                    "POST",
                    "graphql", readonly_request=True,
                    json_body={"query": query, "variables": {"owner": owner_name, "name": repo_name}},
                )
            if resp.status is None or not (200 <= resp.status < 300):
                err = classify_http_error("github", resp, secrets=secrets)
                if isinstance(err, ForgeRateLimitError):
                    raise ForgeRateLimitError(str(err), sent=False, cause=err) from err
                if isinstance(err, ForgeNetworkError):
                    raise ForgeNetworkError(str(err), sent=False, cause=err) from err
                raise err
            if resp.returncode != 0 or not isinstance(resp.body_json, Mapping):
                raise ForgeNetworkError(
                    redact_secrets(
                        f"github GraphQL mergeQueueEntry query returned invalid response (exit={resp.returncode})",
                        secrets,
                    ),
                    sent=False,
                )
            errors = resp.body_json.get("errors")
            if isinstance(errors, list) and errors:
                if all(_is_unsupported_merge_queue_field_error(item) for item in errors):
                    return
                err_texts = [
                    str(item.get("message") or item) if isinstance(item, Mapping) else str(item)
                    for item in errors
                ]
                joined = "; ".join(err_texts)
                if any(
                    (isinstance(item, Mapping) and str(item.get("type") or "").upper() == "RATE_LIMITED")
                    or "rate limit" in txt.lower()
                    for item, txt in zip(errors, err_texts)
                ):
                    raise ForgeRateLimitError(
                        redact_secrets(f"github GraphQL mergeQueueEntry rate-limited: {joined}", secrets),
                        sent=False,
                    )
                raise ForgeNetworkError(
                    redact_secrets(f"github GraphQL mergeQueueEntry error: {joined}", secrets),
                    sent=False,
                )
            data = resp.body_json.get("data")
            repo_node = data.get("repository") if isinstance(data, Mapping) else None
            if not isinstance(repo_node, Mapping):
                raise ForgeNetworkError(
                    "github GraphQL mergeQueueEntry response missing data.repository",
                    sent=False,
                )
            for num, pr in chunk:
                node = repo_node.get(f"pr_{num}")
                if isinstance(node, Mapping):
                    mqe = node.get("mergeQueueEntry")
                    pr["queued"] = isinstance(mqe, Mapping) or bool(mqe)

    def _find_prs_internal(
        self, repo: str, *, head_branch: str | None = None, base_branch: str | None = None,
        pr_id: str | None = None, state: Literal["open", "closed", "merged", "all"] = "all",
        hydrate_queued: bool = True,
    ) -> list[dict[str, Any]]:
        validate_repo_slug("github", repo)
        if state not in ("open", "closed", "merged", "all"):
            raise ValueError(f"invalid PR state filter: {state!r}")

        if pr_id is not None:
            parsed = _try_parse_github_pr_id(pr_id)
            if parsed is None or parsed[0] != repo:
                return []
            raw = self._fetch_pr_detail(repo, parsed[1], retry_mergeable=False)
            if raw is None or not _is_same_repo_pr(raw, repo):
                return []
            pr = _normalize_pr(repo, raw)
            if not _pr_matches_filters(pr, head_branch=head_branch, base_branch=base_branch, state=state):
                return []
            if hydrate_queued:
                self._hydrate_open_prs_queued(repo, [pr])
            return [pr]

        params = [f"state={'closed' if state == 'merged' else state}", "per_page=100"]
        if head_branch is not None:
            owner_seg = repo.split("/", 1)[0]
            params.append(f"head={quote(f'{owner_seg}:{head_branch}', safe='')}")
        if base_branch is not None:
            params.append(f"base={quote(base_branch, safe='')}")
        raw_items = _require_dicts(
            self._client.paginate_list(f"repos/{repo}/pulls?{'&'.join(params)}", max_pages=self._max_pages),
            "find_prs",
        )
        seen: dict[tuple[str, str], dict[str, Any]] = {}
        for raw in raw_items:
            if not _is_same_repo_pr(raw, repo):
                continue
            pr = _normalize_pr(repo, raw)
            if _pr_matches_filters(pr, head_branch=head_branch, base_branch=base_branch, state=state):
                seen.setdefault(pr_identity(repo, pr["pr"]), pr)
        results = list(seen.values())
        if hydrate_queued:
            self._hydrate_open_prs_queued(repo, results)
        return results

    def find_prs(
        self, repo: str, *, head_branch: str | None = None, base_branch: str | None = None,
        pr_id: str | None = None, state: Literal["open", "closed", "merged", "all"] = "all",
    ) -> list[dict[str, Any]]:
        return self._find_prs_internal(
            repo, head_branch=head_branch, base_branch=base_branch, pr_id=pr_id, state=state, hydrate_queued=True,
        )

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
        validate_repo_slug("github", repo)
        return read_branch_head(self._client, f"repos/{repo}/branches/{quote(branch, safe='')}", "sha")

    def ensure_baseline_branch_result(
        self, repo: str, branch: str, *, base_branch: str | None = None,
    ) -> BaselineBranchResult:
        validate_repo_slug("github", repo)
        validate_baseline_branch(branch)
        project = f"repos/{repo}"
        branches = f"{project}/branches"
        lookup = f"{branches}/{quote(branch, safe='')}"
        existing = read_branch_head(self._client, lookup, "sha")
        if existing is not None:
            return BaselineBranchResult(f"refs/heads/{branch}", existing, False)
        if base_branch is None:
            sha = read_default_branch_head(self._client, project, branches, "sha")
        else:
            sha = self.get_branch_head(repo, base_branch)
            if sha is None:
                raise ForgeNotFoundError(f"仓库 {repo} 起点分支 {base_branch!r} 不存在")
        _, write_tok = self._ensure_write_owner_with_token()
        ref = f"refs/heads/{branch}"
        return create_baseline_ref(
            self._client, f"{project}/git/refs", {"ref": ref, "sha": sha},
            lookup=lookup, sha_key="sha", response_field="ref", expected=ref,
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
        validate_repo_slug("github", repo)
        validate_create_pr_args(head_branch=head_branch, base_branch=base_branch, title=title, body=body)
        _, write_tok = self._ensure_write_owner_with_token()
        payload = {
            "title": title.strip(),
            "head": head_branch,
            "base": base_branch,
            "body": body,
            "draft": False,
        }
        raw = self._client.write_json(
            "POST", f"repos/{repo}/pulls", json_body=payload, required_keys=("number",),
            pinned_token_override=write_tok,
        )
        assert raw is not None
        _require_non_bool_int(raw, "number", "create_pr")
        if not _is_same_repo_pr(raw, repo):
            raise ForgeConflictError(f"GitHub create_pr 返回跨仓或 fork PR，拒绝接受（expected repo={repo!r}）")
        pr = _normalize_pr(repo, raw)
        if pr["head_branch"] != head_branch or pr["base_branch"] != base_branch:
            raise ForgeConflictError(
                f"GitHub create_pr 返回分支不符（got {pr['head_branch']!r}->{pr['base_branch']!r}, "
                f"expected {head_branch!r}->{base_branch!r}）"
            )
        if pr["state"] != "open" or pr["draft"] is True:
            raise ForgeConflictError(
                f"GitHub create_pr 返回非预期状态（state={pr['state']!r}, draft={pr['draft']!r}）"
            )
        return pr

    def get_pr(
        self, issue_ref: str, unit_attempt_key: str, *, repo: str | None = None,
        branch: str | None = None, base_branch: str | None = None, pr_id: str | None = None,
    ) -> dict[str, Any] | None:
        del unit_attempt_key
        issue_repo, _ = _parse_github_issue_ref(issue_ref)
        target_repo = repo or (extract_pr_repo(pr_id) if pr_id else "") or issue_repo
        validate_repo_slug("github", target_repo)

        if pr_id is not None:
            parsed = _try_parse_github_pr_id(pr_id)
            if parsed is None or parsed[0] != target_repo:
                return None
            pr_num = parsed[1]
        else:
            matches = self._find_prs_internal(
                target_repo, head_branch=branch, base_branch=base_branch, state="all", hydrate_queued=False,
            )
            if not matches:
                return None
            if len(matches) > 1:
                return {"error": AMBIGUOUS_PR_ERROR, "candidates": matches}
            parsed_match = _try_parse_github_pr_id(str(matches[0].get("pr") or ""))
            if parsed_match is None:
                return None
            pr_num = parsed_match[1]

        raw = self._fetch_pr_detail(target_repo, pr_num, retry_mergeable=True)
        if raw is None or not _is_same_repo_pr(raw, target_repo):
            return None
        pr = _normalize_pr(target_repo, raw)
        if not _pr_matches_filters(pr, head_branch=branch, base_branch=base_branch):
            return None
        self._enrich_blocked_behind_state(target_repo, pr)
        self._hydrate_open_prs_queued(target_repo, [pr])
        return pr

    def _enrich_blocked_behind_state(
        self, repo: str, pr: dict[str, Any], *, pinned_token_override: Any = None,
    ) -> None:
        """When GitHub reports `mergeable_state == 'blocked'` on a definitively mergeable (`mergeable is True`)
        open PR, compare `base_branch...head` to detect whether the PR is also behind the base branch."""
        if (
            pr.get("state") != "open"
            or pr.get("conflict") is True
            or pr.get("behind") is True
            or pr.get("mergeable") is not True
            or str(pr.get("mergeable_state") or "").lower() != "blocked"
        ):
            return
        base_ref = str(pr.get("base_branch") or "").strip()
        head_sha = str(pr.get("head") or "").strip()
        if not base_ref or not head_sha:
            return
        ep = f"repos/{repo}/compare/{quote(base_ref, safe='')}...{quote(head_sha, safe='')}"
        try:
            if pinned_token_override is not None:
                cmp_data = self._client.get_json(ep, pinned_token_override=pinned_token_override)
            else:
                cmp_data = self._client.get_json(ep)
        except ForgeNotFoundError:
            return
        if not isinstance(cmp_data, Mapping):
            return
        behind_by = cmp_data.get("behind_by")
        if isinstance(behind_by, int) and not isinstance(behind_by, bool) and behind_by > 0:
            pr["behind"] = True
            pr["conflict"] = False
            pr["merge_state"] = "behind"

    def _paginate_pages(
        self, endpoint: str, extract_items: Callable[[Any], list[Any] | None], desc: str, *, optional_first_page: bool = False,
    ) -> tuple[list[Any] | None, HttpApiResponse | None]:
        scope = current_etag_cache_scope()
        touched_keys: list[str] = []
        used_cache = False

        def _run_once(*, validate_cache_chain: bool) -> tuple[list[Any] | None, HttpApiResponse | None]:
            nonlocal used_cache
            seen, collected, current, secrets = {endpoint.strip("/")}, [], endpoint, self._client._secrets()
            prev_cached = False
            prev_ep: str | None = None
            for page_idx in range(1, self._max_pages + 1):
                if validate_cache_chain and page_idx > 1 and prev_cached and prev_ep is not None:
                    validate_cached_pagination_step(
                        "github",
                        prev_ep,
                        current,
                        page_index=page_idx,
                        verified_github_repo_id=self._client.verified_github_repo_id_for_endpoint(prev_ep),
                    )
                if scope is not None and validate_cache_chain:
                    target = self._client._resolve_etag_cache_target(current)
                    if target is not None:
                        touched_keys.append(target[1])
                resp = self._client.request("GET", current)
                if resp.from_etag_cache:
                    used_cache = True
                if resp.status is None or not (200 <= resp.status < 300):
                    err = classify_http_error("github", resp, secrets=secrets)
                    if optional_first_page and page_idx == 1 and resp.status in (403, 404) and isinstance(err, (ForgeAuthError, ForgeNotFoundError)):
                        return None, resp
                    raise err
                if resp.returncode != 0:
                    raise ForgeNetworkError(redact_secrets(f"github {desc} HTTP {resp.status} exited {resp.returncode}: {resp.stderr.strip()}", secrets), sent=True)
                page_items = extract_items(resp.body_json)
                if page_items is None:
                    raise ForgeNetworkError(redact_secrets(f"github {desc} HTTP {resp.status} returned invalid payload on page {page_idx}", secrets), sent=True)
                collected.extend(page_items)
                next_ep = extract_next_page_path(
                    "github", resp.headers, self._client.expected_api_host, current,
                    expected_scheme=self._client.scheme, seen_endpoints=seen,
                )
                if next_ep is None:
                    return collected, None
                if page_idx >= self._max_pages:
                    raise ForgeError(f"github {desc} pagination exceeded max_pages={self._max_pages} at {redact_secrets(next_ep, secrets)!r}", code="pagination_limit", retryable=False)
                prev_cached = resp.from_etag_cache
                prev_ep = current
                current = next_ep
            return collected, None

        if scope is None:
            return _run_once(validate_cache_chain=False)
        try:
            return _run_once(validate_cache_chain=True)
        except ForgeError:
            if not used_cache:
                raise
            for ckey in dict.fromkeys(touched_keys):
                scope.evict(ckey)
            with bypass_etag_cache_scope():
                return _run_once(validate_cache_chain=False)

    def _is_free_private_rules_403(self, repo: str, resp: HttpApiResponse | None) -> bool:
        if resp is None or resp.status != 403 or not isinstance(resp.body_json, Mapping):
            return False
        msg = resp.body_json.get("message")
        if not isinstance(msg, str) or msg.strip().lower().removesuffix(".") != _FREE_PRIVATE_RULES_403_MSG:
            return False
        repo_obj, repo_unreadable = self._optional_get_dict(f"repos/{repo}", "repo metadata")
        return not repo_unreadable and isinstance(repo_obj, Mapping) and repo_obj.get("private") is True

    def _optional_get_dict(self, endpoint: str, desc: str) -> tuple[Mapping[str, Any] | None, bool]:
        resp = self._client.request("GET", endpoint, expected_json_type=Mapping)
        if resp.status is not None and 200 <= resp.status < 300:
            if resp.returncode != 0 or not isinstance(resp.body_json, Mapping):
                raise ForgeNetworkError(f"github {desc} returned invalid JSON", sent=True)
            return resp.body_json, False
        err = classify_http_error("github", resp, secrets=self._client._secrets())
        if resp.status in (403, 404) and isinstance(err, (ForgeAuthError, ForgeNotFoundError)):
            return None, True
        raise err

    def _query_branch_ci_policy(self, repo: str, base_branch: str) -> tuple[list[RequiredCheckSpec], bool, bool | None, bool]:
        repo_cfg = lookup_repo_config(self._repos_config, repo)
        required_specs: list[RequiredCheckSpec] = []
        branch_protected: bool | None = None
        rules_empty, protection_unverifiable = False, not base_branch

        if base_branch:
            enc_base = quote(base_branch, safe="")
            br_obj, br_unreadable = self._optional_get_dict(f"repos/{repo}/branches/{enc_base}", "branch metadata")
            if br_unreadable or br_obj is None or not isinstance(br_obj.get("protected"), bool):
                protection_unverifiable = True
            else:
                branch_protected = br_obj["protected"]
            if branch_protected is True:
                prot_obj, prot_unreadable = self._optional_get_dict(f"repos/{repo}/branches/{enc_base}/protection", "branch protection")
                if not prot_unreadable and prot_obj is not None:
                    required_specs.extend(_parse_required_specs_from_protection(prot_obj))
                else:
                    emb_prot = br_obj.get("protection") if isinstance(br_obj, Mapping) else None
                    emb_rsc = emb_prot.get("required_status_checks") if isinstance(emb_prot, Mapping) else None
                    if isinstance(emb_rsc, Mapping) and (isinstance(emb_rsc.get("checks"), list) or isinstance(emb_rsc.get("contexts"), list)):
                        required_specs.extend(_parse_required_specs_from_protection(emb_prot))
                    else:
                        protection_unverifiable = True
            rules_list, rules_err = self._paginate_pages(
                f"repos/{repo}/rules/branches/{enc_base}",
                lambda body: body if isinstance(body, list) else None, "branch rules", optional_first_page=True,
            )
            if rules_err is not None or rules_list is None:
                if branch_protected is False and self._is_free_private_rules_403(repo, rules_err):
                    rules_empty = True
                else:
                    protection_unverifiable = True
            else:
                rules_empty = len(rules_list) == 0
                if not rules_empty:
                    branch_protected = True
                required_specs.extend(_parse_required_specs_from_rules(rules_list))

        required_specs.extend(_parse_required_specs_from_config(repo_cfg))
        dedup_specs = list(dict.fromkeys(required_specs))
        effective_allow_no_ci = bool(
            repo_cfg.get("allow_no_ci") is True and branch_protected is False and rules_empty
            and not repo_cfg.get("required_ci") and not dedup_specs and not protection_unverifiable
        )
        return dedup_specs, effective_allow_no_ci, branch_protected, protection_unverifiable

    def check_pr_required_ci_verdict(
        self, issue_ref: str, unit_attempt_key: str, *, repo: str | None = None, branch: str | None = None, pr_id: str | None = None,
        allow_no_ci: bool | None = None,
    ) -> PrCiVerdict:
        pr = self.get_pr(issue_ref, unit_attempt_key, repo=repo, branch=branch, pr_id=pr_id)
        if pr is None:
            return PrCiVerdict(False, "找不到 PR", f"平台上找不到 {unit_attempt_key} 对应的目标 PR", "deterministic_non_pass")
        if pr.get("error"):
            return PrCiVerdict(False, "找不到 PR", str(pr["error"]), "deterministic_non_pass")
        target_repo, resolved_pr_id = str(pr.get("repo") or repo or ""), str(pr.get("pr") or f"PR #{unit_attempt_key}")
        head_sha = str(pr.get("head") or "")
        if not head_sha:
            return PrCiVerdict(False, "缺必需的 CI 结果", f"{resolved_pr_id} 缺少 head SHA", "status_unverifiable")
        required_specs, effective_allow_no_ci, protected, protection_unverifiable = self._query_branch_ci_policy(
            target_repo, str(pr.get("base_branch") or ""),
        )
        if allow_no_ci is False:
            effective_allow_no_ci = False
        if protection_unverifiable:
            return ci_verdict(
                pr, (False, "缺必需的 CI 结果", f"{resolved_pr_id} 分支保护/规则集策略不可验证，无法确认必需 CI"),
                protected=protected, required=bool(required_specs), unverifiable=True,
            )
        enc_sha = quote(head_sha, safe="")
        raw_runs, _ = self._paginate_pages(
            f"repos/{target_repo}/commits/{enc_sha}/check-runs?per_page=100",
            lambda body: body["check_runs"] if (isinstance(body, Mapping) and isinstance(body.get("check_runs"), list)) else None,
            "check-runs",
        )
        check_runs = _require_dicts(raw_runs or (), "check-runs")
        commit_statuses = _require_dicts(
            self._client.paginate_list(f"repos/{target_repo}/commits/{enc_sha}/statuses?per_page=100", max_pages=self._max_pages),
            "commit statuses",
        )
        empty = not check_runs and not commit_statuses
        if empty and required_specs and unit_attempt_key.startswith("mainline:"):
            bind_head_time(self._client, pr, f"repos/{target_repo}/commits/{enc_sha}", gitlab=False)
        result = evaluate_github_ci(
            resolved_pr_id, check_runs, commit_statuses,
            required_checks=required_specs, allow_no_ci=effective_allow_no_ci, head_sha=head_sha,
            require_non_skipped=unit_attempt_key.startswith("mainline:") or allow_no_ci is False,
        )
        return ci_verdict(pr, result, protected=protected, required=bool(required_specs), no_pipeline=empty)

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
        validate_repo_slug("github", repo)
        validate_create_mainline_pr_args(head_branch=head_branch, base_branch=base_branch, title=title, body=body)
        self._ensure_write_owner()
        repo_meta = self._client.get_json(f"repos/{repo}")
        platform_default = str(repo_meta.get("default_branch") or "").strip() if isinstance(repo_meta, Mapping) else ""
        default_branch = run_stage1_read(
            lambda: resolve_mainline_branch(self, repo, platform_default, allowed_base_branch)
        )
        if not default_branch or base_branch != default_branch:
            raise ForgeConflictError(
                f"GitHub create_mainline_pr 目标分支 {base_branch!r} 必须等于仓库默认分支 {default_branch!r}"
            )
        _, write_tok = self._ensure_write_owner_with_token()
        payload = {
            "title": title.strip(),
            "head": head_branch,
            "base": base_branch,
            "body": body,
            "draft": False,
        }
        raw = self._client.write_json(
            "POST", f"repos/{repo}/pulls", json_body=payload, required_keys=("number",),
            pinned_token_override=write_tok,
        )
        assert raw is not None
        _require_non_bool_int(raw, "number", "create_mainline_pr")
        if not _is_same_repo_pr(raw, repo):
            raise ForgeConflictError(f"GitHub create_mainline_pr 返回跨仓或 fork PR，拒绝接受（expected repo={repo!r}）")
        pr = _normalize_pr(repo, raw)
        if pr["head_branch"] != head_branch or pr["base_branch"] != base_branch:
            raise ForgeConflictError(
                f"GitHub create_mainline_pr 分支不匹配：期望 {head_branch!r} -> {base_branch!r}，"
                f"实际 {pr['head_branch']!r} -> {pr['base_branch']!r}"
            )
        return pr

    def update_mainline_pr_branch(
        self,
        repo: str,
        pr_id: str,
        *,
        expected_head: str,
        expected_base_branch: str,
        allowed_base_branch: str | None = None,
    ) -> dict[str, Any]:
        validate_repo_slug("github", repo)
        parsed = _try_parse_github_pr_id(pr_id)
        if parsed is None or parsed[0] != repo:
            raise ForgeConflictError(f"GitHub update_mainline_pr_branch PR 标识非法或跨仓：{pr_id!r} (repo={repo!r})")
        pr_num = parsed[1]
        clean_head = (expected_head or "").strip()
        if not re.fullmatch(r"[0-9a-fA-F]{40}", clean_head):
            raise ValueError(f"expected_head 必须为 40 位完整提交号，收到 {expected_head!r}")
        clean_base = (expected_base_branch or "").strip()
        if not clean_base or clean_base.startswith("loop/"):
            raise ValueError(f"expected_base_branch 必须为非 loop/* 默认主干分支，收到 {expected_base_branch!r}")

        owner, verified_tok = run_stage1_read(self._ensure_write_owner_with_token)
        active_token: list[str | None] = [verified_tok]
        recheck_owner = _make_merge_owner_recheck(self, owner, active_token)
        repo_meta = run_stage1_read(lambda: self._client.get_json(f"repos/{repo}", pinned_token_override=active_token[0]))
        platform_default = str(repo_meta.get("default_branch") or "").strip() if isinstance(repo_meta, Mapping) else ""
        default_branch = run_stage1_read(
            lambda: resolve_mainline_branch(self, repo, platform_default, allowed_base_branch)
        )
        if not default_branch or clean_base != default_branch:
            raise ForgeConflictError(
                f"GitHub update_mainline_pr_branch 目标分支 {clean_base!r} != 默认分支 {default_branch!r}"
            )

        raw_pr, _ = run_stage1_read(
            lambda: self._fetch_pr_detail_with_headers(
                repo, pr_num, retry_mergeable=True, before_retry=recheck_owner,
                token_provider=lambda: active_token[0],
            )
        )
        if raw_pr is None or not _is_same_repo_pr(raw_pr, repo):
            raise ForgeNotFoundError(f"GitHub 未找到同仓主干 PR：{pr_id}")
        pr = _normalize_pr(repo, raw_pr)
        if pr["state"] != "open" or pr["merged"] is True:
            raise ForgeConflictError(f"主干 PR {pr_id} 当前状态为 {pr['state']!r}，无法更新分支")
        if not str(pr.get("head_branch") or "").startswith("loop/"):
            raise ForgeConflictError(f"主干 PR {pr_id} 源分支必须以 loop/ 开头，收到 {pr.get('head_branch')!r}")
        if str(pr.get("base_branch") or "") != clean_base:
            raise ForgeConflictError(
                f"主干 PR {pr_id} 目标分支 {pr.get('base_branch')!r} != {clean_base!r}"
            )
        if str(pr.get("head") or "") != clean_head:
            raise ForgeConflictError(
                f"主干 PR {pr_id} 当前 head {pr.get('head')!r} != expected_head {clean_head!r}"
            )
        if pr.get("draft") is True:
            raise ForgeConflictError(f"主干 PR {pr_id} 处于草稿状态（draft=true），禁止执行 update-branch")
        if pr.get("auto_merge") is True:
            raise ForgeConflictError(
                f"主干 PR {pr_id} 已启用自动合并（auto_merge），禁止执行 update-branch（防平台在新 head 未重确认前自动合入）"
            )
        run_stage1_read(lambda: self._hydrate_open_prs_queued(repo, [pr], pinned_token_override=active_token[0]))
        if pr.get("queued") is True:
            raise ForgeConflictError(f"主干 PR {pr_id} 已进入合并队列（queued=true），禁止执行 update-branch")
        hit_ac = find_pr_auto_close_match(str(pr.get("title") or "")) or find_pr_auto_close_match(str(pr.get("body") or ""))
        if hit_ac is not None:
            raise ForgeConflictError(f"主干 PR {pr_id} 标题/正文包含自动关单关键词 {hit_ac!r}，禁止执行 update-branch")

        run_stage1_read(lambda: self._enrich_blocked_behind_state(repo, pr, pinned_token_override=active_token[0]))
        merge_state, _ = classify_mainline_pr_merge_state(pr)
        if merge_state == "conflict":
            raise ForgeConflictError(f"主干 PR {pr_id} 存在代码冲突，禁止执行 update-branch")
        if merge_state == "unknown":
            return {
                "updated": False,
                "accepted": False,
                "merge_state": "unknown",
                "repo": repo,
                "pr": pr_id,
                "previous_head": clean_head,
                "new_head": "",
                "base_branch": clean_base,
                "message": f"主干 PR {pr_id} 写前可合并状态仍在平台异步计算中（merge_state=unknown），未发送 update-branch，请稍后重试",
            }
        if merge_state != "behind":
            raise ForgeConflictError(
                f"主干 PR {pr_id} 写前状态为 merge_state={merge_state!r}（非 behind），禁止执行 update-branch"
            )

        put_token = run_stage1_read(lambda: self._acquire_verified_merge_put_token(active_token))
        secrets = self._client._secrets(put_token)
        resp = self._client.request(
            "PUT",
            f"repos/{repo}/pulls/{pr_num}/update-branch",
            json_body={"expected_head_sha": clean_head},
            pinned_token_override=put_token,
        )
        if resp.status not in (200, 202):
            raise classify_http_error("github", resp, secrets=secrets)
        if resp.returncode != 0:
            raise ForgeNetworkError(
                redact_secrets(
                    f"github update_mainline_pr_branch HTTP {resp.status} exited {resp.returncode}: {resp.stderr.strip()}",
                    secrets,
                ),
                sent=True,
            )
        message = str(resp.body_json.get("message") or "") if isinstance(resp.body_json, Mapping) else ""
        cand_head = ""
        if isinstance(resp.body_json, Mapping):
            raw_sha = str(resp.body_json.get("sha") or resp.body_json.get("head_sha") or "").strip()
            if re.fullmatch(r"[0-9a-fA-F]{40}", raw_sha) and raw_sha.lower() != clean_head.lower():
                cand_head = raw_sha
        if not cand_head:
            for idx in range(3):
                if idx > 0:
                    self._retry_sleep(0.25 * idx)
                try:
                    post_raw, _ = self._fetch_pr_detail_with_headers(
                        repo, pr_num, retry_mergeable=False, token_provider=lambda: put_token,
                    )
                except ForgeError:
                    break
                if isinstance(post_raw, Mapping) and _is_same_repo_pr(post_raw, repo):
                    post_pr = _normalize_pr(repo, post_raw)
                    post_head = str(post_pr.get("head") or "").strip()
                    if re.fullmatch(r"[0-9a-fA-F]{40}", post_head) and post_head.lower() != clean_head.lower():
                        cand_head = post_head
                        break

        if not cand_head:
            return {
                "updated": False,
                "accepted": True,
                "merge_state": "behind",
                "repo": repo,
                "pr": pr_id,
                "previous_head": clean_head,
                "new_head": "",
                "base_branch": clean_base,
                "message": message or "GitHub 已受理 update-branch（HTTP 202），新 head 尚未观测到，请稍后回读确认",
            }

        try:
            commit_obj = self._client.get_json(
                f"repos/{repo}/commits/{quote(cand_head, safe='')}",
                pinned_token_override=put_token,
            )
        except (ForgeNotFoundError, ForgeNetworkError, ForgeRateLimitError):
            return {
                "updated": False,
                "accepted": True,
                "merge_state": "behind",
                "repo": repo,
                "pr": pr_id,
                "previous_head": clean_head,
                "new_head": "",
                "base_branch": clean_base,
                "message": message or f"GitHub 已受理 update-branch，新 head {cand_head[:12]} 提交对象尚未可读，请稍后回读核验",
            }
        raw_parents = commit_obj.get("parents") if isinstance(commit_obj, Mapping) else None
        parents = [
            str(p.get("sha") or "").strip()
            for p in (raw_parents if isinstance(raw_parents, list) else [])
            if isinstance(p, Mapping) and re.fullmatch(r"[0-9a-fA-F]{40}", str(p.get("sha") or "").strip())
        ]
        if len(parents) != 2 or parents[0].lower() != clean_head.lower() or parents[1].lower() == clean_head.lower():
            raise ForgeConflictError(
                f"主干 PR {pr_id} 更新后观测到非预期新 head {cand_head[:12]}（parents={[p[:12] for p in parents]}，"
                f"期望以原授权 head {clean_head[:12]} 为第一父的双亲正向同步提交），拒绝视为同步结果"
            )
        return {
            "updated": True,
            "accepted": True,
            "merge_state": "behind",
            "repo": repo,
            "pr": pr_id,
            "previous_head": clean_head,
            "new_head": cand_head,
            "sync_parents": parents,
            "base_branch": clean_base,
            "message": message or "GitHub update-branch confirmed",
        }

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
        pr_num, local_err = validate_mainline_merge_local_invariants(
            "github", repo=repo, pr_id=pr_id, expected_head=expected_head,
            expected_base_branch=expected_base_branch, allow_auto_merge=allow_auto_merge,
            allow_merge_queue=allow_merge_queue, parse_pr_id=_try_parse_github_pr_id,
        )
        if local_err is not None:
            return local_err
        assert pr_num is not None
        resolve_merge_method_policy("github", repo, self._repos_config, cli_merge_method=merge_method)

        def _res(status: MergeStatus, detail: str = "", *, merged: bool = False, head: str = expected_head, base: str = expected_base_branch) -> MergeResult:
            return make_merge_result(status, pr_id=pr_id, repo=repo, head=head, base_branch=base, detail=detail, merged=merged)

        owner, verified_token = run_stage1_read(self._ensure_write_owner_with_token)
        active_token: list[str | None] = [verified_token]
        recheck_merge_owner = _make_merge_owner_recheck(self, owner, active_token)
        resolved_merge_method = run_stage1_read(
            lambda: self._resolve_merge_method(repo, requested_merge_method=merge_method)
        )
        repo_meta = run_stage1_read(lambda: self._client.get_json(f"repos/{repo}"))
        platform_default = str(repo_meta.get("default_branch") or "").strip() if isinstance(repo_meta, Mapping) else ""
        default_branch = run_stage1_read(
            lambda: resolve_mainline_branch(self, repo, platform_default, allowed_base_branch)
        )
        if not default_branch or expected_base_branch != default_branch:
            return _res("base_mismatch", f"主干目标分支 {expected_base_branch!r} != 默认分支 {default_branch!r}")
        switches = {"merge": "allow_merge_commit", "squash": "allow_squash_merge", "rebase": "allow_rebase_merge"}
        if repo_meta.get(switches[resolved_merge_method]) is False:
            allowed = [name for name, flag in switches.items() if repo_meta.get(flag) is True]
            return _res(
                "failed",
                f"仓库 {repo} 已禁用 {resolved_merge_method}，明确允许的方式为 {'、'.join(allowed) or '无'}。"
                + format_merge_method_config_guidance(repo, "github"),
            )
        max_critical_sec, exists = prepare_mainline_merge_server_date_window(
            issue_ref=issue_ref,
            confirm_cid=confirm_cid,
            issue_owner=merge_issue_owner(issue_ref, self._issue_owner_resolver, self._issue_owner or owner),
            forge=self,
            fetch_issue=self._issue_fetcher if self._issue_fetcher is not None else self.get_issue,
            probe_target=lambda: self._probe_server_date_for_pr(repo, pr_num),
            sleep_fn=self._retry_sleep,
            recheck_unpinned_owner=recheck_merge_owner,
        )
        if not exists:
            return _res("not_found", f"PR not found: {pr_id}")

        raw_pr, final_headers = run_stage1_read(
            lambda: self._fetch_pr_detail_with_headers(
                repo, pr_num, retry_mergeable=True, before_retry=recheck_merge_owner,
                token_provider=lambda: active_token[0],
            )
        )
        if raw_pr is None or not _is_same_repo_pr(raw_pr, repo):
            return _res("not_found", f"PR not found: {pr_id}")
        assert_final_get_after_critical_second(final_headers, max_critical_sec)

        pr = _normalize_pr(repo, raw_pr)
        actual_head, actual_base = str(pr["head"]), str(pr["base_branch"])
        if pr["pr"] != pr_id:
            return _res("pr_mismatch", f"fetched PR {pr['pr']!r} != {pr_id!r}", head=actual_head, base=actual_base)
        if pr["state"] != "open":
            return _res("not_open", f"PR state is {pr['state']!r}", head=actual_head, base=actual_base)
        if not str(pr.get("head_branch") or "").startswith("loop/"):
            return _res("failed", f"主干 PR 源分支必须以 loop/ 开头，收到 {pr.get('head_branch')!r}", head=actual_head, base=actual_base)
        if actual_base != expected_base_branch or actual_base.startswith("loop/"):
            return _res("base_mismatch", f"PR base_branch {actual_base!r} != {expected_base_branch!r}", head=actual_head, base=actual_base)
        if actual_head != expected_head:
            return _res("head_mismatch", f"PR head {actual_head!r} != {expected_head!r}", head=actual_head, base=actual_base)
        if pr["draft"]:
            return _res("failed", "PR is draft", head=actual_head, base=actual_base)
        if pr["auto_merge"] or pr["queued"]:
            return _res("queued_or_deferred", "PR already has auto-merge or merge queue enabled", head=actual_head, base=actual_base)
        hit_ac = find_pr_auto_close_match(str(pr.get("title") or "")) or find_pr_auto_close_match(str(pr.get("body") or ""))
        if hit_ac is not None:
            return _res("failed", f"PR 标题/正文包含自动关单关键词 {hit_ac!r}，拒绝合入主干", head=actual_head, base=actual_base)
        run_stage1_read(lambda: self._enrich_blocked_behind_state(repo, pr, pinned_token_override=active_token[0]))
        final_merge_state, final_conflict_files = classify_mainline_pr_merge_state(pr)
        if final_merge_state == "conflict":
            return make_merge_result(
                "conflict", pr_id=pr_id, repo=repo, head=actual_head, base_branch=actual_base,
                detail="PR has merge conflicts", merge_state="conflict", conflict_files=final_conflict_files,
            )
        if final_merge_state == "behind":
            return make_merge_result(
                "failed", pr_id=pr_id, repo=repo, head=actual_head, base_branch=actual_base,
                detail=f"主干 PR {pr_id} 落后于默认主干 {expected_base_branch}（merge_state=behind），禁止发送合并请求",
                merge_state="behind",
            )
        if final_merge_state == "unknown":
            return make_merge_result(
                "failed", pr_id=pr_id, repo=repo, head=actual_head, base_branch=actual_base,
                detail=f"主干 PR {pr_id} 可合并状态仍在平台异步计算中（merge_state=unknown），禁止发送合并请求",
                merge_state="unknown",
            )

        put_token = run_stage1_read(lambda: self._acquire_verified_merge_put_token(active_token))
        secrets = self._client._secrets(put_token)
        resp = self._client.request(
            "PUT", f"repos/{repo}/pulls/{pr_num}/merge",
            json_body={"sha": expected_head, "merge_method": resolved_merge_method},
            pinned_token_override=put_token,
        )
        if resp.status is None or resp.status == 401 or resp.status == 429 or (500 <= resp.status <= 599):
            raise classify_http_error("github", resp, secrets=secrets)
        if resp.status == 403:
            err = classify_http_error("github", resp, secrets=secrets)
            if isinstance(err, ForgeRateLimitError):
                raise err
            err_msg = extract_error_message(resp, secrets)
            if _QUEUE_OR_AUTO_RE.search(err_msg):
                return _res("rejected_auto_merge_or_queue", err_msg, head=actual_head, base=actual_base)
            raise err
        if resp.status == 404:
            return _res("not_found", extract_error_message(resp, secrets) or f"PR not found: {pr_id}", head=actual_head, base=actual_base)
        if resp.status == 202:
            if resp.returncode != 0:
                raise ForgeNetworkError(redact_secrets(f"github merge_mainline_pr HTTP 202 exited {resp.returncode}: {resp.stderr.strip()}", secrets), sent=True)
            return _res("queued_or_deferred", extract_error_message(resp, secrets) or "merge queued (HTTP 202)", head=actual_head, base=actual_base)
        if 200 <= resp.status < 300:
            if resp.returncode != 0:
                raise ForgeNetworkError(redact_secrets(f"github merge_mainline_pr HTTP {resp.status} exited {resp.returncode}: {resp.stderr.strip()}", secrets), sent=True)
            if not isinstance(resp.body_json, Mapping) or not isinstance(resp.body_json.get("merged"), bool):
                raise ForgeNetworkError(redact_secrets(f"github merge_mainline_pr HTTP {resp.status} missing boolean 'merged' key (delivery uncertain)", secrets), sent=True)
            msg = str(resp.body_json.get("message") or "")
            if resp.body_json["merged"] is True:
                landed = str(resp.body_json.get("sha") or "").strip()
                merged_at = ""
                try:
                    post_raw = self._fetch_pr_detail(repo, pr_num, retry_mergeable=False)
                    if isinstance(post_raw, Mapping) and post_raw.get("merged_at"):
                        merged_at = str(post_raw["merged_at"])
                except ForgeError:
                    pass
                if not merged_at:
                    srv_sec = parse_server_date_second(resp.headers)
                    if srv_sec is not None:
                        from datetime import datetime, timezone
                        merged_at = datetime.fromtimestamp(srv_sec, tz=timezone.utc).isoformat().replace("+00:00", "Z")
                return make_merge_result(
                    "merged",
                    pr_id=pr_id,
                    repo=repo,
                    head=actual_head,
                    base_branch=actual_base,
                    detail=msg,
                    merged=True,
                    landed_sha=landed,
                    baseline_tip_sha=actual_head,
                    merge_method=resolved_merge_method,
                    merged_at=merged_at,
                )
            return _res("unknown_outcome", msg or "GitHub merge_mainline_pr returned merged=false", head=actual_head, base=actual_base)

        if resp.status in (405, 406, 409, 422):
            err_msg = extract_error_message(resp, secrets)
            reread_pr: dict[str, Any] | None = None
            reread_raw: dict[str, Any] | None = None
            try:
                reread_raw = self._fetch_pr_detail(repo, pr_num, retry_mergeable=False)
                if reread_raw is not None and _is_same_repo_pr(reread_raw, repo):
                    reread_pr = _normalize_pr(repo, reread_raw)
            except ForgeError:
                reread_pr, reread_raw = None, None
            return classify_merge_rejection(
                "github", http_status=resp.status, err_msg=err_msg, repo=repo, pr_id=pr_id,
                expected_head=expected_head, expected_base_branch=expected_base_branch,
                reread_pr=reread_pr, reread_raw=reread_raw,
            )

        raise classify_http_error("github", resp, secrets=secrets)

    def _resolve_merge_method(
        self, repo: str, *, requested_merge_method: str | None = None, preserve_dual_parent: bool = False,
    ) -> str:
        policy = resolve_merge_method_policy(
            "github", repo, self._repos_config, cli_merge_method=requested_merge_method,
            preserve_dual_parent=preserve_dual_parent,
        )
        if policy is not None:
            return policy
        with self._auth_lock:
            gen_before = self._refresh_gen
            cached_method = self._repo_merge_methods.get(repo)
        if cached_method is not None:
            return cached_method
        obj, unreadable = self._optional_get_dict(f"repos/{repo}", "repo merge settings")
        method = "merge"
        if not unreadable and isinstance(obj, Mapping):
            if obj.get("allow_merge_commit") is True:
                method = "merge"
            elif obj.get("allow_squash_merge") is True:
                method = "squash"
            elif obj.get("allow_rebase_merge") is True:
                method = "rebase"
            with self._auth_lock:
                if self._refresh_gen == gen_before:
                    self._repo_merge_methods[repo] = method
        return method

    def _probe_server_date_for_pr(self, repo: str, pr_num: int) -> tuple[int | None, bool]:
        """Return `(server_date_sec, pr_exists)` via a single GET before the final pre-merge GET."""
        resp = self._client.request("GET", f"repos/{repo}/pulls/{pr_num}", expected_json_type=Mapping)
        if resp.status == 404:
            return parse_server_date_second(resp.headers), False
        raw, headers = decode_get_json_response(
            "github", resp, desc="merge date probe", secrets=self._client._secrets()
        )
        if not isinstance(raw, Mapping) or not _is_same_repo_pr(raw, repo):
            return parse_server_date_second(headers), False
        return parse_server_date_second(headers), True

    def inspect_unmerged_default_branch_ancestor(
        self, repo: str, *, head_sha: str, base_branch: str,
        upstream_branches: Sequence[str] | None = None, accepted_branches: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        from .baseline_probe import inspect_remote_default_ancestor
        return inspect_remote_default_ancestor(
            self._client, repo, head_sha, base_branch, gitlab=False,
            upstream_branches=upstream_branches, accepted_branches=accepted_branches,
        )

    def merge_pr(
        self, issue_ref: str, unit_attempt_key: str, *, repo: str, pr_id: str,
        expected_head: str, expected_base_branch: str, allow_auto_merge: bool = False, allow_merge_queue: bool = False,
        merge_method: str | None = None,
        preserve_dual_parent: bool = False,
    ) -> MergeResult:
        pr_num, local_err = validate_merge_local_invariants(
            "github", repo=repo, pr_id=pr_id, expected_head=expected_head,
            expected_base_branch=expected_base_branch, allow_auto_merge=allow_auto_merge,
            allow_merge_queue=allow_merge_queue, parse_pr_id=_try_parse_github_pr_id,
        )
        if local_err is not None:
            return local_err
        assert pr_num is not None
        # Validate local repo lock vs CLI override before any remote request.
        resolve_merge_method_policy("github", repo, self._repos_config, cli_merge_method=merge_method, preserve_dual_parent=preserve_dual_parent)

        def _res(status: MergeStatus, detail: str = "", *, merged: bool = False, head: str = expected_head, base: str = expected_base_branch) -> MergeResult:
            return make_merge_result(status, pr_id=pr_id, repo=repo, head=head, base_branch=base, detail=detail, merged=merged)

        # Stage-1: B7 identity, merge_method, B1 critical-comment server-Date boundary wait, then final pre-merge GET.
        # Every Stage-1 network/rate-limit error is normalized to sent=False (0 PUTs, 0 pending locks).
        owner, verified_token = run_stage1_read(self._ensure_write_owner_with_token)
        active_token: list[str | None] = [verified_token]
        recheck_merge_owner = _make_merge_owner_recheck(self, owner, active_token)
        resolved_merge_method = run_stage1_read(
            lambda: self._resolve_merge_method(repo, requested_merge_method=merge_method, preserve_dual_parent=preserve_dual_parent)
        )
        max_critical_sec, exists = prepare_merge_server_date_window(
            issue_ref=issue_ref,
            unit_attempt_key=unit_attempt_key,
            issue_owner=merge_issue_owner(issue_ref, self._issue_owner_resolver, self._issue_owner or owner),
            forge=self,
            fetch_issue=self._issue_fetcher if self._issue_fetcher is not None else self.get_issue,
            probe_target=lambda: self._probe_server_date_for_pr(repo, pr_num),
            sleep_fn=self._retry_sleep,
            recheck_unpinned_owner=recheck_merge_owner,
        )
        if not exists:
            return _res("not_found", f"PR not found: {pr_id}")

        # Final pre-merge GET (zero wait between final GET and Stage-2 PUT; rechecks on unpinned or concurrent refresh)
        raw_pr, final_headers = run_stage1_read(
            lambda: self._fetch_pr_detail_with_headers(
                repo, pr_num, retry_mergeable=True, before_retry=recheck_merge_owner,
                token_provider=lambda: active_token[0],
            )
        )
        if raw_pr is None or not _is_same_repo_pr(raw_pr, repo):
            return _res("not_found", f"PR not found: {pr_id}")
        assert_final_get_after_critical_second(final_headers, max_critical_sec)

        pr = _normalize_pr(repo, raw_pr)
        actual_head, actual_base = str(pr["head"]), str(pr["base_branch"])
        if pr["pr"] != pr_id:
            return _res("pr_mismatch", f"fetched PR {pr['pr']!r} != {pr_id!r}", head=actual_head, base=actual_base)
        if pr["state"] != "open":
            return _res("not_open", f"PR state is {pr['state']!r}", head=actual_head, base=actual_base)
        if actual_base != expected_base_branch or not actual_base.startswith("loop/"):
            return _res("base_mismatch", f"PR base_branch {actual_base!r} != {expected_base_branch!r}", head=actual_head, base=actual_base)
        if actual_head != expected_head:
            return _res("head_mismatch", f"PR head {actual_head!r} != {expected_head!r}", head=actual_head, base=actual_base)
        if pr["conflict"]:
            return _res("conflict", "PR has merge conflicts", head=actual_head, base=actual_base)
        if pr["draft"]:
            return _res("failed", "PR is draft", head=actual_head, base=actual_base)
        if pr["auto_merge"] or pr["queued"]:
            return _res("queued_or_deferred", "PR already has auto-merge or merge queue enabled", head=actual_head, base=actual_base)

        # Stage-2: Direct REST PUT repos/{repo}/pulls/{num}/merge (NEVER `gh pr merge`)
        put_token = run_stage1_read(lambda: self._acquire_verified_merge_put_token(active_token))
        secrets = self._client._secrets(put_token)
        resp = self._client.request(
            "PUT", f"repos/{repo}/pulls/{pr_num}/merge",
            json_body={"sha": expected_head, "merge_method": resolved_merge_method},
            pinned_token_override=put_token,
        )
        if resp.status is None or resp.status == 401 or resp.status == 429 or (500 <= resp.status <= 599):
            raise classify_http_error("github", resp, secrets=secrets)
        if resp.status == 403:
            err = classify_http_error("github", resp, secrets=secrets)
            if isinstance(err, ForgeRateLimitError):
                raise err
            err_msg = extract_error_message(resp, secrets)
            if _QUEUE_OR_AUTO_RE.search(err_msg):
                return _res("rejected_auto_merge_or_queue", err_msg, head=actual_head, base=actual_base)
            raise err
        if resp.status == 404:
            return _res("not_found", extract_error_message(resp, secrets) or f"PR not found: {pr_id}", head=actual_head, base=actual_base)
        if resp.status == 202:
            if resp.returncode != 0:
                raise ForgeNetworkError(redact_secrets(f"github merge_pr HTTP 202 exited {resp.returncode}: {resp.stderr.strip()}", secrets), sent=True)
            return _res("queued_or_deferred", extract_error_message(resp, secrets) or "merge queued (HTTP 202)", head=actual_head, base=actual_base)
        if 200 <= resp.status < 300:
            if resp.returncode != 0:
                raise ForgeNetworkError(redact_secrets(f"github merge_pr HTTP {resp.status} exited {resp.returncode}: {resp.stderr.strip()}", secrets), sent=True)
            if not isinstance(resp.body_json, Mapping) or not isinstance(resp.body_json.get("merged"), bool):
                raise ForgeNetworkError(redact_secrets(f"github merge_pr HTTP {resp.status} missing boolean 'merged' key (delivery uncertain)", secrets), sent=True)
            msg = str(resp.body_json.get("message") or "")
            if resp.body_json["merged"] is True:
                landed = str(resp.body_json.get("sha") or "").strip()
                return make_merge_result(
                    "merged",
                    pr_id=pr_id,
                    repo=repo,
                    head=actual_head,
                    base_branch=actual_base,
                    detail=msg,
                    merged=True,
                    landed_sha=landed,
                    baseline_tip_sha=landed,
                    merge_method=resolved_merge_method,
                )
            return _res("unknown_outcome", msg or "GitHub merge_pr returned merged=false", head=actual_head, base=actual_base)

        if resp.status in (405, 406, 409, 422):
            # Stage-3: Wrapped diagnostic re-read (timeout never erases definitive rejection)
            err_msg = extract_error_message(resp, secrets)
            reread_pr: dict[str, Any] | None = None
            reread_raw: dict[str, Any] | None = None
            try:
                reread_raw = self._fetch_pr_detail(repo, pr_num, retry_mergeable=False)
                if reread_raw is not None and _is_same_repo_pr(reread_raw, repo):
                    reread_pr = _normalize_pr(repo, reread_raw)
            except ForgeError:
                reread_pr, reread_raw = None, None
            return classify_merge_rejection(
                "github", http_status=resp.status, err_msg=err_msg, repo=repo, pr_id=pr_id,
                expected_head=expected_head, expected_base_branch=expected_base_branch,
                reread_pr=reread_pr, reread_raw=reread_raw, preserve_dual_parent=preserve_dual_parent,
            )

        raise classify_http_error("github", resp, secrets=secrets)

    def is_pr_merged(
        self, issue_ref: str, unit_attempt_key: str, *, repo: str | None = None, branch: str | None = None, pr_id: str | None = None
    ) -> bool:
        pr = self.get_pr(issue_ref, unit_attempt_key, repo=repo, branch=branch, pr_id=pr_id)
        return bool(isinstance(pr, dict) and not pr.get("error") and pr.get("state") == "merged" and pr.get("merged"))

    @staticmethod
    def _terminal_close_result(pr: Mapping[str, Any], pr_id: str, repo: str, suffix: str = "") -> ClosePrResult | None:
        if pr.get("state") == "merged" or pr.get("merged") is True or bool(pr.get("merged_at")):
            return ClosePrResult(closed=False, status="already_merged", pr_id=pr_id, repo=repo, detail=f"PR already merged{suffix}")
        if str(pr.get("state") or "").lower() == "closed":
            return ClosePrResult(closed=False, status="already_closed", pr_id=pr_id, repo=repo, detail=f"PR already closed{suffix}")
        return None

    def close_pr(
        self, issue_ref: str, unit_attempt_key: str, *, repo: str | None = None,
        pr_id: str | None = None, branch: str | None = None, reason: str = "",
    ) -> ClosePrResult:
        issue_repo, _ = _parse_github_issue_ref(issue_ref)
        pr = self.get_pr(issue_ref, unit_attempt_key, repo=repo, branch=branch, pr_id=pr_id)
        fallback_repo = repo or (extract_pr_repo(pr_id) if pr_id else "") or issue_repo
        if pr is None:
            return ClosePrResult(closed=False, status="not_found", pr_id=pr_id or "", repo=fallback_repo, detail="PR not found")
        if pr.get("error"):
            raise ForgeConflictError(str(pr["error"]))

        resolved_repo, resolved_pr_id = str(pr.get("repo") or fallback_repo), str(pr.get("pr") or pr_id or "")
        if term := self._terminal_close_result(pr, resolved_pr_id, resolved_repo):
            return term
        parsed = _try_parse_github_pr_id(resolved_pr_id)
        if parsed is None:
            return ClosePrResult(closed=False, status="not_found", pr_id=resolved_pr_id, repo=resolved_repo, detail="invalid PR id")
        _, write_tok = self._ensure_write_owner_with_token()
        try:
            patched = self._client.write_json(
                "PATCH", f"repos/{resolved_repo}/pulls/{parsed[1]}",
                json_body={"state": "closed"}, required_keys=("number", "state"),
                pinned_token_override=write_tok,
            )
            assert patched is not None
            _require_non_bool_int(patched, "number", "close_pr")
            if patched.get("merged") is True or bool(patched.get("merged_at")):
                return ClosePrResult(closed=False, status="already_merged", pr_id=resolved_pr_id, repo=resolved_repo, detail="PR already merged")
            if str(patched.get("state") or "").lower() != "closed":
                raise ForgeNetworkError(f"github close_pr HTTP 200 returned unexpected state={patched.get('state')!r} (delivery uncertain)", sent=True)
            return ClosePrResult(closed=True, status="closed", pr_id=resolved_pr_id, repo=resolved_repo, detail=reason)
        except ForgeNotFoundError:
            return ClosePrResult(closed=False, status="not_found", pr_id=resolved_pr_id, repo=resolved_repo, detail="PR not found")
        except ForgeConflictError as exc:
            try:
                reread = self.get_pr(issue_ref, unit_attempt_key, repo=resolved_repo, pr_id=resolved_pr_id)
            except ForgeError:
                raise exc
            if reread is None:
                return ClosePrResult(closed=False, status="not_found", pr_id=resolved_pr_id, repo=resolved_repo, detail="PR not found after close conflict")
            if isinstance(reread, dict) and not reread.get("error"):
                if term := self._terminal_close_result(reread, resolved_pr_id, resolved_repo, " (race)"):
                    return term
            raise

    def carry_over_pr(
        self, issue_ref: str, from_ua_key: str, to_ua_key: str, *, repo: str | None = None, branch: str | None = None
    ) -> dict[str, Any] | None:
        del to_ua_key
        _parse_github_issue_ref(issue_ref)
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
        from .baseline_probe import inspect_github_baseline_integrity
        return inspect_github_baseline_integrity(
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
        from .baseline_probe import inspect_github_mainline_landing
        return inspect_github_mainline_landing(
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
